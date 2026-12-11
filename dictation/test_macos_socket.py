"""Run socket and model setup checks without audio dependencies."""
import io
import os
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from types import ModuleType
from unittest import TestCase
from unittest.mock import Mock, patch


def load_dictate():
    modules = {name: ModuleType(name) for name in ("numpy", "sherpa_onnx", "sounddevice")}
    modules["numpy"].ndarray = object
    modules["sherpa_onnx"].OfflineRecognizer = object
    with patch.dict(sys.modules, modules):
        import dictate
    return dictate


def serve(path):
    dictate = load_dictate()
    dictate.IS_MACOS = True
    dictate.SOCK_PATH = Path(path)

    with patch.dict("os.environ", {"DICTATE_API_KEY": "unused"}), \
            patch.object(dictate, "build_recognizer", return_value=None), \
            patch.object(dictate.sd, "InputStream", return_value=Mock(), create=True), \
            patch.object(dictate.Dictation, "_transcribe", side_effect=["中文 with English", ""]):
        instance = dictate.Dictation()
        assert instance.api_key is None
        dictate._run_socket_server(instance)


def exchange(path, *parts):
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(2)
        sock.connect(str(path))
        for part in parts:
            sock.sendall(part)
        sock.shutdown(socket.SHUT_WR)
        with sock.makefile("rb") as reader:
            return reader.read().decode()


def test_socket():
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        path = Path(directory) / "dictate.sock"
        server = subprocess.Popen([sys.executable, __file__, "--serve", str(path)])
        try:
            deadline = time.monotonic() + 5
            while not path.is_socket() and time.monotonic() < deadline and server.poll() is None:
                time.sleep(0.01)
            assert path.is_socket(), "daemon did not bind its socket"
            assert exchange(path, b"\n") == ""
            assert exchange(path, b"ping mac\n") == str(server.pid)
            assert exchange(path, b"start mac\n") == ""
            assert exchange(path, b"cancel mac\n") == ""
            assert exchange(path, b"stop mac\n") == ""
            assert exchange(path, b"start ", b"mac\n") == ""
            assert exchange(path, b"stop kbd\n") == ""
            assert exchange(path, b"stop mac\n") == "中文 with English"
            assert exchange(path, b"start mac") == ""
            assert exchange(path, b"stop mac\n") == ""
        finally:
            server.terminate()
            server.wait(timeout=5)


def test_instance_lock():
    dictate = load_dictate()
    with tempfile.TemporaryDirectory() as directory:
        lock = Path(directory) / "dictate.lock"
        data = Path(directory) / "user-data"
        data.write_text("keep me")
        lock.symlink_to(data)
        with TestCase().assertRaises(OSError):
            dictate._acquire_lock(lock)
        assert data.read_text() == "keep me"
        lock.unlink()

        fd = dictate._acquire_lock(lock)
        try:
            with TestCase().assertRaises(BlockingIOError):
                dictate._acquire_lock(lock)
        finally:
            os.close(fd)
        os.close(dictate._acquire_lock(lock))


def test_model_setup():
    dictate = load_dictate()
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        with patch.object(dictate, "MODEL_ROOT", root), patch.object(dictate, "download_model") as download:
            legacy = root / dictate.LEGACY_MODEL_NAME
            legacy.mkdir()
            for name in dictate.MODEL_FILES:
                (legacy / name).write_bytes(b"legacy")
            assert dictate.ensure_model() == legacy
            (legacy / "tokens.txt").unlink()

            archive = root / dictate.MODEL_ARCHIVE
            with tarfile.open(archive, "w:bz2"):
                pass
            with TestCase().assertRaisesRegex(SystemExit, "missing tokens.txt"):
                dictate.ensure_model()
            assert not (root / dictate.MODEL_NAME).exists()

            with tarfile.open(archive, "w:bz2") as tar:
                for name in dictate.MODEL_FILES:
                    member = tarfile.TarInfo(f"{dictate.MODEL_NAME}/{name}")
                    member.size = len(name)
                    tar.addfile(member, io.BytesIO(name.encode()))
            installed = dictate.ensure_model()
            assert installed == root / dictate.MODEL_NAME
            for name in dictate.MODEL_FILES:
                assert (installed / name).read_text() == name
            download.assert_not_called()


def test_clipboard_restored_on_paste_failure():
    dictate = load_dictate()
    commands = []

    def copy(data, *, primary, mime=None):
        commands.append((data, primary, mime))
        return subprocess.CompletedProcess("wl-copy", 0)

    with patch.object(dictate, "_backup_selection", return_value=(b"previous", "text/plain")), \
            patch.object(dictate, "_wl_paste", return_value=b"dictation"), \
            patch.object(dictate, "_wl_copy", side_effect=copy), \
            patch.object(dictate.time, "sleep"), \
            patch.object(dictate, "_timed_run", side_effect=FileNotFoundError):
        with TestCase().assertRaises(FileNotFoundError):
            dictate._type_text_clipboard("dictation")
        assert commands == [
            (b"dictation", False, None), (b"dictation", True, None),
            (b"previous", False, "text/plain"), (b"previous", True, "text/plain"),
        ]


def test_clipboard_keeps_new_copy():
    dictate = load_dictate()
    selections = {False: b"old clipboard", True: b"old primary"}

    def copy(data, *, primary, mime=None):
        selections[primary] = data
        return subprocess.CompletedProcess("wl-copy", 0)

    def user_copy(delay):
        if delay == dictate.CLIPBOARD_RESTORE_DELAY:
            selections[False] = b"new user copy"

    with patch.object(dictate, "_backup_selection", side_effect=lambda *, primary: (selections[primary], "text/plain")), \
            patch.object(dictate, "_wl_paste", side_effect=lambda *, primary, timeout: selections[primary]), \
            patch.object(dictate, "_wl_copy", side_effect=copy), \
            patch.object(dictate, "_timed_run", return_value=subprocess.CompletedProcess("wtype", 0)), \
            patch.object(dictate.time, "sleep", side_effect=user_copy):
        dictate._type_text_clipboard("dictation")

    assert selections == {False: b"new user copy", True: b"old primary"}


def test_clipboard_probe_times_out():
    dictate = load_dictate()
    timeout = dictate.CLIPBOARD_PROBE_TIMEOUT
    with patch.object(dictate, "_timed_run", side_effect=subprocess.TimeoutExpired("wl-paste", timeout)) as run:
        assert dictate._wl_paste(primary=False, timeout=timeout) is None
        assert run.call_args.kwargs["timeout"] == timeout


def test_parallel_download():
    dictate = load_dictate()
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        archive = root / "result.tar.bz2"
        partial = root / f"{dictate.MODEL_ARCHIVE}.part"
        partial.write_bytes(b"saved progress")

        def download(args, **kwargs):
            assert "--split=16" in args and "--max-connection-per-server=16" in args
            assert "--continue=true" in args and args[args.index("--out") + 1] == partial.name
            assert partial.read_bytes() == b"saved progress"
            partial.write_bytes(b"completed archive")

        with patch.object(dictate, "MODEL_ROOT", root), \
                patch.object(dictate.shutil, "which", return_value="/usr/bin/aria2c"), \
                patch.object(dictate.subprocess, "run", side_effect=download):
            dictate.download_model(archive)
        assert archive.read_bytes() == b"completed archive" and not partial.exists()


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--serve":
        serve(sys.argv[2])
    else:
        test_socket()
        test_instance_lock()
        test_model_setup()
        test_parallel_download()
        test_clipboard_restored_on_paste_failure()
        test_clipboard_keeps_new_copy()
        test_clipboard_probe_times_out()
