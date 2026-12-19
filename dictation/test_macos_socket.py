"""Run socket and model setup checks without audio dependencies."""
import io
import os
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, call, patch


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

    with patch.dict("os.environ", {"DICTATE_API_KEY": "unused", "DICTATE_ASR": ""}), \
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


def test_qwen_model_cache():
    import qwen_model

    hub = ModuleType("huggingface_hub")

    def download(*, repo_id, revision, local_dir, allow_patterns):
        assert repo_id == qwen_model.MODEL_ID and revision == qwen_model.REVISION
        assert set(allow_patterns) == qwen_model.FILES.keys()
        weights = local_dir / "model.safetensors"
        weights.write_bytes(b"weights")

    hub.snapshot_download = Mock(side_effect=download)
    with tempfile.TemporaryDirectory() as directory, \
            patch.object(qwen_model, "MODEL_DIR", Path(directory)), \
            patch.object(qwen_model, "FILES", {"model.safetensors": 7}), \
            patch.dict(sys.modules, {hub.__name__: hub}):
        (Path(directory) / "model.safetensors").write_bytes(b"partial file")
        assert not qwen_model.model_ready()
        qwen_model.prepare_model()
        assert qwen_model.model_ready()
        qwen_model.prepare_model()
        hub.snapshot_download.assert_called_once()


def test_qwen_worker():
    import qwen_model

    dictate = load_dictate()
    threads = []
    audio = object()
    mlx = ModuleType("mlx_qwen3_asr")

    class Session:
        def __init__(self, *, model):
            assert (Path(model) / "config.json").is_file()
            assert os.environ["HF_HUB_OFFLINE"] == "1"
            threads.append(threading.get_ident())

        def transcribe(self, samples):
            assert samples == (audio, 16000)
            threads.append(threading.get_ident())
            return SimpleNamespace(text=" PR 去 GitHub ")

    mlx.Session = Session
    with tempfile.TemporaryDirectory() as directory:
        Path(directory, "config.json").write_text("{}")
        with patch.dict("os.environ", {"DICTATE_ASR": "qwen", "DICTATE_API_KEY": "unused"}), \
                patch.dict(sys.modules, {mlx.__name__: mlx}), \
                patch.object(qwen_model, "MODEL_DIR", Path(directory)), \
                patch.object(qwen_model, "FILES", {"config.json": 2}), \
                patch.object(dictate, "IS_MACOS", True), \
                patch.object(dictate, "build_recognizer") as sensevoice:
            instance = dictate.Dictation()
            assert instance.api_key is None
            sensevoice.assert_not_called()
            for _ in range(2):
                assert instance.qwen.transcribe(audio) == "PR 去 GitHub"
    assert len(threads) == 3 and len(set(threads)) == 1 and threads[0] != threading.get_ident()


def test_linux_engine_selection():
    dictate = load_dictate()
    recognizer = Mock()
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory)
        cache = home / ".local/share/dictate/models"
        cache.mkdir(parents=True)
        archive = cache / f"{dictate.QWEN_ONNX_NAME}.tar.bz2"
        with tarfile.open(archive, "w:bz2") as tar:
            for name in dictate.QWEN_ONNX_FILES:
                member = tarfile.TarInfo(f"{dictate.QWEN_ONNX_NAME}/{name}")
                member.size = 1
                tar.addfile(member, io.BytesIO(b"x"))
        with patch.object(Path, "home", return_value=home), \
                patch.object(dictate, "IS_MACOS", False), \
                patch.object(dictate.sherpa_onnx, "OfflineRecognizer", recognizer), \
                patch.object(dictate, "build_recognizer") as sensevoice, \
                patch.dict("os.environ", {"DICTATE_ASR": "qwen", "DICTATE_API_KEY": "unused"}):
            qwen = dictate.Dictation()
            assert qwen.api_key is None and qwen.recognizer is recognizer.from_qwen3_asr.return_value
            args = recognizer.from_qwen3_asr.call_args.kwargs
            assert Path(args["decoder"]).is_file() and (Path(args["tokenizer"]) / "vocab.json").is_file()
            assert dictate.Dictation("sensevoice").recognizer is sensevoice.return_value
            assert dictate.Dictation("auto").api_key == "unused"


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

            archive = root / f"{dictate.MODEL_NAME}.tar.bz2"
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


def test_linux_recording_checks_original_window():
    dictate = load_dictate()
    original = ("0x100", 42)
    active = original

    def transcribe(_):
        nonlocal active
        active = ("0x200", 42)
        return "dictation"

    def worker(*, target, args, daemon):
        return SimpleNamespace(start=lambda: target(*args))

    with patch.object(dictate, "IS_MACOS", False), \
            patch.dict("os.environ", {"DICTATE_ASR": "sensevoice"}), \
            patch.object(dictate, "build_recognizer"), \
            patch.object(dictate, "notify") as notifications, \
            patch.object(dictate, "_active_hyprland_window", side_effect=lambda: active), \
            patch.object(dictate.sd, "InputStream", return_value=Mock(), create=True) as microphone, \
            patch.object(dictate.threading, "Thread", side_effect=worker), \
            patch.object(dictate, "_commit_fcitx", return_value=True) as commit:
        instance = dictate.Dictation()
        active = None
        instance.start("kbd")
        microphone.assert_not_called()

        active = original
        instance.start("kbd")
        with patch.object(instance, "_transcribe", side_effect=transcribe):
            instance.stop("kbd")
        commit.assert_not_called()
        notifications.assert_any_call(dictate.status_text("paste_skipped"), tag="dictate_status")

        active = original
        instance.start("kbd")
        with patch.object(instance, "_transcribe", return_value="dictation"):
            instance.stop("kbd")
        commit.assert_called_once_with("dictation")


def test_clipboard_cancels_if_window_changes_before_paste():
    dictate = load_dictate()
    target = ("0x100", 42)
    with patch.object(dictate, "_active_hyprland_window", side_effect=[target, ("0x200", 42)]), \
            patch.object(dictate, "notify"), \
            patch.object(dictate, "_backup_selection", side_effect=[(b"previous", "text/plain"), None]), \
            patch.object(dictate, "_wl_paste", return_value=b"dictation"), \
            patch.object(dictate, "_wl_copy", return_value=subprocess.CompletedProcess("wl-copy", 0)) as copy, \
            patch.object(dictate.time, "sleep"), \
            patch.object(dictate, "_timed_run") as paste:
        assert not dictate._type_text_clipboard("dictation", target)
        paste.assert_not_called()
        assert [call.args[0] for call in copy.call_args_list] == [b"dictation", b"dictation", b"previous", None]


def test_clipboard_restored_on_paste_failure():
    dictate = load_dictate()
    target = ("0x100", 42)
    with patch.object(dictate, "_active_hyprland_window", return_value=target), \
            patch.object(dictate, "_backup_selection", return_value=(b"previous", "text/plain")), \
            patch.object(dictate, "_wl_paste", return_value=b"dictation"), \
            patch.object(dictate, "_wl_copy", return_value=subprocess.CompletedProcess("wl-copy", 0)) as copy, \
            patch.object(dictate.time, "sleep"), \
            patch.object(dictate, "_timed_run", side_effect=FileNotFoundError):
        with TestCase().assertRaises(FileNotFoundError):
            dictate._type_text_clipboard("dictation", target)
        assert copy.call_args_list == [
            call(b"dictation", primary=False), call(b"dictation", primary=True),
            call(b"previous", primary=False, mime="text/plain"),
            call(b"previous", primary=True, mime="text/plain"),
        ]


def test_clipboard_keeps_new_copy():
    dictate = load_dictate()
    target = ("0x100", 42)
    selections = {False: b"old clipboard", True: b"old primary"}

    def copy(data, *, primary, mime=None):
        selections[primary] = data
        return subprocess.CompletedProcess("wl-copy", 0)

    def user_copy(delay):
        if delay == dictate.CLIPBOARD_RESTORE_DELAY:
            selections[False] = b"new user copy"

    with patch.object(dictate, "_active_hyprland_window", return_value=target), \
            patch.object(dictate, "_backup_selection", side_effect=lambda *, primary: (selections[primary], "text/plain")), \
            patch.object(dictate, "_wl_paste", side_effect=lambda *, primary, timeout: selections[primary]), \
            patch.object(dictate, "_wl_copy", side_effect=copy), \
            patch.object(dictate, "_timed_run", return_value=subprocess.CompletedProcess("wtype", 0)), \
            patch.object(dictate.time, "sleep", side_effect=user_copy):
        dictate._type_text_clipboard("dictation", target)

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
        partial = root / f"{archive.name}.part"
        partial.write_bytes(b"saved progress")

        def download(args, **kwargs):
            assert "--split=16" in args and "--max-connection-per-server=16" in args
            assert "--continue=true" in args and args[args.index("--out") + 1] == partial.name
            assert partial.read_bytes() == b"saved progress"
            partial.write_bytes(b"completed archive")

        with patch.object(dictate.shutil, "which", return_value="/usr/bin/aria2c"), \
                patch.object(dictate.subprocess, "run", side_effect=download):
            dictate.download_model(archive, root, "https://example.test/model.tar.bz2", "test model")
        assert archive.read_bytes() == b"completed archive" and not partial.exists()


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--serve":
        serve(sys.argv[2])
    else:
        test_socket()
        test_qwen_model_cache()
        test_qwen_worker()
        test_linux_engine_selection()
        test_instance_lock()
        test_model_setup()
        test_parallel_download()
        test_linux_recording_checks_original_window()
        test_clipboard_cancels_if_window_changes_before_paste()
        test_clipboard_restored_on_paste_failure()
        test_clipboard_keeps_new_copy()
        test_clipboard_probe_times_out()
