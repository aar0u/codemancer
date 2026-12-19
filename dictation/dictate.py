#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["sherpa-onnx", "sounddevice", "numpy"]
# ///
"""Push-to-talk dictation daemon for Hyprland and macOS."""
import argparse
import fcntl
import io
import json
import os
import queue
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
import wave
from concurrent.futures import Future
from datetime import datetime, timezone
from functools import cache
from pathlib import Path

import numpy as np
import sherpa_onnx
import sounddevice as sd

from toggle import SOCK_PATH

IS_MACOS = sys.platform == "darwin"
LinuxWindow = tuple[str, int]
MODEL_ROOT = Path(os.environ.get("SENSEVOICE_MODEL_DIR", str(Path.home() / ".local/share/sensevoice")))
MODEL_NAME = "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17"
LEGACY_MODEL_NAME = "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17"
MODEL_RELEASE_URL = "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models"
MODEL_FILES = ("tokens.txt", "model.int8.onnx")
QWEN_ONNX_NAME = "sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25"
QWEN_ONNX_FILES = (
    "conv_frontend.onnx", "encoder.int8.onnx", "decoder.int8.onnx",
    "tokenizer/vocab.json", "tokenizer/merges.txt", "tokenizer/tokenizer_config.json",
)
SAMPLE_RATE = 16000
SILENCE_RMS_THRESHOLD = 0.01
MIN_SPEECH_DURATION = 0.15
CLIPBOARD_RESTORE_DELAY = 0.5
CLIPBOARD_PROBE_TIMEOUT = 0.2
DEFAULT_API_BASE = "https://api.groq.com/openai/v1"
DEFAULT_API_MODEL = "whisper-large-v3-turbo"
DEFAULT_API_LANGUAGE = "auto"


def log(msg: str) -> None:
    if IS_MACOS:
        timestamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        msg = f"{timestamp} [backend {os.getpid()}] {msg}"
    print(msg, file=sys.stderr, flush=True)


@cache
def _status_messages() -> dict[str, str]:
    try:
        messages = json.loads(Path(__file__).with_name("status-text.json").read_text(encoding="utf-8"))
        if isinstance(messages, dict):
            return {key: value for key, value in messages.items() if isinstance(value, str)}
    except (OSError, ValueError):
        pass
    log("[status] shared status text unavailable")
    return {}


def status_text(key: str) -> str:
    return _status_messages().get(key, key.replace("_", " "))


def notify(msg: str, title: str = "Dictate", timeout_ms: int = 2000, tag: str | None = None) -> None:
    if IS_MACOS:
        if msg.strip():
            log(f"[{title}] {msg}")
        return
    args = ["notify-send", "-t", str(timeout_ms), title, msg]
    if tag:
        args += ["-h", f"string:x-canonical-private-synchronous:{tag}"]
    subprocess.run(args, check=False)


def _timed_run(label: str, *args, **kwargs) -> subprocess.CompletedProcess:
    start = time.monotonic()
    result = subprocess.run(*args, **kwargs)
    log(f"[timing] {label} took {time.monotonic() - start:.3f}s (exit {result.returncode})")
    return result


def _wl_copy(data: bytes | None, *, primary: bool, mime: str | None = None) -> subprocess.CompletedProcess:
    args = ["wl-copy"]
    if primary:
        args.append("--primary")
    if data is None:
        args.append("--clear")
    elif mime:
        args += ["--type", mime]
    # wl-copy stays running in the background to serve the selection; piping
    # its stdout/stderr makes subprocess.run() hang waiting for a pipe EOF
    # that only comes when that background process exits. -> /dev/null.
    return _timed_run(
        " ".join(args), args, input=data, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False
    )


def _wl_paste(*, primary: bool, mime: str | None = None, timeout: float | None = None) -> bytes | None:
    args = ["wl-paste"]
    if primary:
        args.append("--primary")
    if mime:
        args += ["--type", mime]
    args.append("-n")
    try:
        result = _timed_run(" ".join(args), args, capture_output=True, check=False, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None
    return result.stdout if result.returncode == 0 else None


def _backup_selection(*, primary: bool) -> tuple[bytes, str] | None:
    """Snapshot a selection as whatever MIME type it actually holds (not
    just text/plain), so restoring afterward doesn't clobber e.g. a copied
    image with an empty string."""
    args = ["wl-paste", "--list-types"]
    if primary:
        args.insert(1, "--primary")
    result = subprocess.run(args, capture_output=True, check=False)
    types = [t.strip() for t in result.stdout.decode(errors="replace").splitlines() if t.strip()]
    if not types:
        return None
    mime = types[0]
    data = _wl_paste(primary=primary, mime=mime)
    return (data, mime) if data is not None else None


def _commit_fcitx(text: str) -> bool:
    """Commit text natively via fcitx5-commit D-Bus addon (Vendetta1871/fcitx5-commit)."""
    try:
        res = subprocess.run(
            [
                "busctl",
                "--user",
                "--timeout=1",
                "call",
                "org.fcitx.Fcitx5",
                "/commit",
                "io.github.vendetta1871.Commit1",
                "CommitString",
                "s",
                text,
            ],
            capture_output=True,
            check=False,
            text=True,
            timeout=1.0,
        )
        if res.returncode == 0 and "true" in res.stdout:
            log("[type] committed via fcitx5 D-Bus")
            return True
    except (subprocess.TimeoutExpired, OSError):
        pass
    return False


def _active_hyprland_window() -> LinuxWindow | None:
    try:
        result = subprocess.run(["hyprctl", "-j", "activewindow"], capture_output=True, check=True, timeout=0.3)
        window = json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if isinstance(window, dict):
        address, pid = window.get("address"), window.get("pid")
        if isinstance(address, str) and address and address != "0x0" and type(pid) is int and pid > 0:
            return address, pid
    return None


def _can_paste_to(target: LinuxWindow) -> bool:
    if _active_hyprland_window() == target:
        return True
    log("[type] skipped: original Hyprland window is no longer confirmed")
    notify(status_text("paste_skipped"), tag="dictate_status")
    return False


def _type_text_clipboard(text: str, target: LinuxWindow) -> bool:
    """Paste via clipboard + Shift+Insert (not Ctrl+V — see README).

    Sets both CLIPBOARD and PRIMARY selection: some terminals (WezTerm)
    bind Shift+Insert to PRIMARY (the mouse-selection buffer) rather than
    CLIPBOARD, a separate buffer wl-copy doesn't touch by default.
    """
    data = text.encode()
    saved = {primary: _backup_selection(primary=primary) for primary in (False, True)}
    if not _can_paste_to(target):
        return False
    changed = []
    paste_sent = False
    try:
        for primary in saved:
            result = _wl_copy(data, primary=primary)
            if result.returncode == 0:
                changed.append(primary)
            elif not primary:
                log(f"[wl-copy] exited {result.returncode}")
                return False
        time.sleep(0.05)
        if not _can_paste_to(target):
            return False
        paste = _timed_run(
            "wtype (Shift+Insert)",
            ["wtype", "-M", "shift", "-k", "Insert", "-m", "shift"],
            capture_output=True,
            check=False,
        )
        paste_sent = paste.returncode == 0
        if not paste_sent:
            log(f"[wtype] exited {paste.returncode}: {paste.stderr.decode(errors='replace').strip()}")
        return paste_sent
    finally:
        if paste_sent and any(saved[primary] is not None for primary in changed):
            time.sleep(CLIPBOARD_RESTORE_DELAY)
        for primary in changed:
            snapshot = saved[primary]
            # Wayland has no atomic compare-and-restore operation for a selection.
            if snapshot is None and paste_sent:
                continue
            if _wl_paste(primary=primary, timeout=CLIPBOARD_PROBE_TIMEOUT) == data:
                previous, mime = snapshot if snapshot is not None else (None, None)
                _wl_copy(previous, primary=primary, mime=mime)


def type_text(text: str, target: LinuxWindow) -> bool:
    if not _can_paste_to(target):
        return False
    return _commit_fcitx(text) or _type_text_clipboard(text, target)


def download_model(archive: Path, cache: Path, url: str, description: str) -> None:
    if aria2 := shutil.which("aria2c"):
        partial = cache / f"{archive.name}.part"
        log(f"[model] downloading {description} with up to 16 connections...")
        subprocess.run(
            [aria2, "--no-conf", "--split=16", "--max-connection-per-server=16", "--min-split-size=1M",
             "--continue=true", "--auto-file-renaming=false", "--connect-timeout=15", "--timeout=30",
             "--max-tries=4", "--retry-wait=2", "--auto-save-interval=5",
             "--dir", str(partial.parent), "--out", partial.name, url],
            check=True, timeout=1800,
        )
        partial.replace(archive)
        return

    log(f"[model] downloading {description} with curl; install aria2 for parallel downloads")
    subprocess.run(
        ["curl", "--fail", "--location", "--retry", "3", "--retry-all-errors",
         "--connect-timeout", "15", "--speed-limit", "1", "--speed-time", "30",
         "--max-time", "900", "--retry-max-time", "900", "--output", str(archive), url],
        check=True, timeout=900,
    )


def prepare_onnx_model(cache: Path, model_name: str, files: tuple[str, ...], description: str,
                       *, legacy: str | None = None) -> Path:
    model_dir = cache / model_name
    for candidate in (model_dir, cache / legacy) if legacy else (model_dir,):
        if all((candidate / name).is_file() for name in files):
            return candidate

    cache.mkdir(parents=True, exist_ok=True)
    cached_archive = cache / f"{model_name}.tar.bz2"
    url = f"{MODEL_RELEASE_URL}/{cached_archive.name}"
    with tempfile.TemporaryDirectory(dir=cache) as staging:
        stage = Path(staging)
        archive = cached_archive
        if not archive.is_file():
            archive = stage / cached_archive.name
            try:
                download_model(archive, cache, url, description)
            except (OSError, subprocess.SubprocessError) as exc:
                sys.exit(f"Model download failed ({exc}). Retry, or download {url}\n"
                         f"to {cached_archive}, then restart Dictate.")
        try:
            pending = {f"{model_name}/{name}": name for name in files}
            with tarfile.open(archive, "r|bz2") as tar:
                for member in tar:
                    if (name := pending.pop(member.name, None)) is None:
                        continue
                    if not member.isfile() or member.size == 0:
                        raise tarfile.TarError(f"expected a nonempty regular file: {name}")
                    output = stage / name
                    output.parent.mkdir(parents=True, exist_ok=True)
                    with tar.extractfile(member) as source, output.open("wb") as target:
                        shutil.copyfileobj(source, target)
                    if not pending:
                        break
            if pending:
                raise tarfile.TarError(f"missing {', '.join(pending.values())}")
        except (tarfile.TarError, OSError, EOFError, KeyError) as exc:
            sys.exit(f"Could not extract the {description} model ({exc}). Replace {cached_archive} "
                     f"with a complete download from {url}, then restart Dictate.")
        for name in files:
            output = model_dir / name
            output.parent.mkdir(parents=True, exist_ok=True)
            (stage / name).replace(output)
    log(f"[model] extracted to {model_dir}")
    return model_dir


def ensure_model() -> Path:
    return prepare_onnx_model(MODEL_ROOT, MODEL_NAME, MODEL_FILES, "SenseVoice int8 (~163 MB)", legacy=LEGACY_MODEL_NAME)


def build_qwen_onnx() -> sherpa_onnx.OfflineRecognizer:
    build = getattr(sherpa_onnx.OfflineRecognizer, "from_qwen3_asr", None)
    if build is None:
        sys.exit("[asr] Qwen needs a newer sherpa-onnx. Upgrade it with uv before retrying.")
    cache = Path.home() / ".local" / "share" / "dictate" / "models"
    path = prepare_onnx_model(cache, QWEN_ONNX_NAME, QWEN_ONNX_FILES, "Qwen3-ASR int8 (~879 MB)")
    return build(
        conv_frontend=str(path / "conv_frontend.onnx"),
        encoder=str(path / "encoder.int8.onnx"),
        decoder=str(path / "decoder.int8.onnx"),
        tokenizer=str(path / "tokenizer"),
        num_threads=4,
        sample_rate=SAMPLE_RATE,
        max_new_tokens=256,
    )


def build_recognizer() -> sherpa_onnx.OfflineRecognizer:
    model_dir = ensure_model()
    return sherpa_onnx.OfflineRecognizer.from_sense_voice(
        model=str(model_dir / "model.int8.onnx"),
        tokens=str(model_dir / "tokens.txt"),
        num_threads=4,
        use_itn=True,
        language="auto",
    )


def transcribe_api(
    samples: np.ndarray,
    api_key: str,
    api_base: str = DEFAULT_API_BASE,
    model: str = DEFAULT_API_MODEL,
    language: str = DEFAULT_API_LANGUAGE,
) -> str:
    """Send audio to any OpenAI-compatible transcription endpoint (Groq, SiliconFlow, OpenAI, etc.).
    Does NOT fallback to local on failure — reports errors explicitly so the user is immediately aware."""
    # Prevent int16 overflow / wraparound distortion if volume exceeds 1.0
    peak = float(np.abs(samples).max()) if len(samples) else 0.0
    if peak > 1.0:
        samples = samples / peak * 0.95
    pcm = (np.clip(samples, -1.0, 1.0) * 32767).astype(np.int16)

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm.tobytes())

    boundary = "----WebKitFormBoundary7MA4YWxkTrZu0gW"
    parts = [
        (f"--{boundary}\r\n"
         f'Content-Disposition: form-data; name="file"; filename="audio.wav"\r\n'
         f"Content-Type: audio/wav\r\n\r\n").encode() + buf.getvalue(),
        (f"\r\n--{boundary}\r\n"
         f'Content-Disposition: form-data; name="model"\r\n\r\n'
         f"{model}\r\n").encode(),
    ]
    if language and language != "auto":
        parts.append(
            (f"--{boundary}\r\n"
             f'Content-Disposition: form-data; name="language"\r\n\r\n'
             f"{language}\r\n").encode()
        )
    parts.append(f"--{boundary}--\r\n".encode())
    body = b"".join(parts)

    url = f"{api_base}/audio/transcriptions"
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "User-Agent": "curl/8.7.1",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            data = json.loads(resp.read().decode())
            return data.get("text", "").strip()
    except urllib.error.HTTPError as e:
        err_msg = e.read().decode(errors="replace").strip()
        log(f"[api] HTTP {e.code}: {err_msg}")
        notify(f"API error ({e.code}): {err_msg[:60]}")
        return ""
    except urllib.error.URLError as e:
        log(f"[api] network error: {e.reason}")
        notify(f"API connection failed: {e.reason}")
        return ""
    except Exception as e:
        log(f"[api] error: {e}")
        notify(f"API request failed: {e}")
        return ""


def transcribe_local(recognizer: sherpa_onnx.OfflineRecognizer, samples: np.ndarray) -> str:
    """Decode audio locally via sherpa-onnx SenseVoice-Small int8."""
    stream = recognizer.create_stream()
    stream.accept_waveform(SAMPLE_RATE, samples)
    recognizer.decode_stream(stream)
    return stream.result.text.strip()


class QwenRecognizer:
    def __init__(self, model_dir: Path) -> None:
        self.requests: queue.SimpleQueue[tuple[np.ndarray, Future[str]]] = queue.SimpleQueue()
        ready: Future[None] = Future()
        threading.Thread(target=self._run, args=(model_dir, ready), name="qwen-asr", daemon=True).start()
        ready.result()

    def _run(self, model_dir: Path, ready: Future[None]) -> None:
        try:
            # MLX model loading and inference must stay on the same thread.
            os.environ["HF_HUB_OFFLINE"] = "1"
            os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
            from mlx_qwen3_asr import Session

            session = Session(model=str(model_dir))
        except Exception as exc:
            ready.set_exception(exc)
            return
        ready.set_result(None)
        while True:
            samples, result = self.requests.get()
            try:
                result.set_result(session.transcribe((samples, SAMPLE_RATE)).text.strip())
            except Exception as exc:
                result.set_exception(exc)

    def transcribe(self, samples: np.ndarray) -> str:
        result: Future[str] = Future()
        self.requests.put((samples, result))
        return result.result()


class Dictation:
    def __init__(self, engine: str | None = None) -> None:
        engine = engine or os.environ.get("DICTATE_ASR") or "auto"
        if engine not in {"auto", "sensevoice", "qwen"}:
            sys.exit("[asr] DICTATE_ASR must be auto, sensevoice or qwen")
        self.api_key = None if IS_MACOS or engine != "auto" else (
            os.environ.get("DICTATE_API_KEY")
            or os.environ.get("OPENAI_API_KEY")
            or os.environ.get("GROQ_API_KEY")
        )
        self.api_base = os.environ.get("DICTATE_API_BASE", DEFAULT_API_BASE).rstrip("/")
        self.api_model = os.environ.get("DICTATE_API_MODEL", DEFAULT_API_MODEL)
        self.api_language = os.environ.get("DICTATE_API_LANGUAGE", DEFAULT_API_LANGUAGE)
        self.qwen = None
        self.recognizer = None
        self.local_model = "SenseVoice-Small int8"
        if engine == "qwen" and IS_MACOS:
            from qwen_model import MODEL_DIR, model_ready

            if not model_ready():
                sys.exit(f"[asr] Qwen model missing or incomplete in {MODEL_DIR}; run the macOS installer")
            log(f"[asr] loading local Qwen model: {MODEL_DIR}")
            try:
                self.qwen = QwenRecognizer(MODEL_DIR)
            except Exception as exc:
                sys.exit(f"[asr] Could not load Qwen: {exc}")
            self.local_model = "Qwen3-ASR (MLX)"
        elif engine == "qwen":
            self.recognizer = build_qwen_onnx()
            self.local_model = "Qwen3-ASR int8 (ONNX)"
        elif not self.api_key:
            self.recognizer = build_recognizer()
        self.frames: list[np.ndarray] = []
        self.stream: sd.InputStream | None = None
        self.lock = threading.Lock()
        self.finish_lock = threading.Lock()
        self.active_source: str | None = None
        self.active_target: LinuxWindow | None = None

        if self.api_key:
            log(f"[asr] mode=cloud API endpoint={self.api_base} model={self.api_model} lang={self.api_language}")
        else:
            log(f"[asr] mode=local {self.local_model}")

    def _callback(self, indata, frames, time_info, status) -> None:
        self.frames.append(indata.copy())

    def start(self, source: str = "socket") -> None:
        with self.lock:
            if self.stream is not None:
                return
            target = None if IS_MACOS else _active_hyprland_window()
            if not IS_MACOS and target is None:
                log("[audio] skipped: hyprctl could not confirm an active window")
                notify(status_text("no_target"), tag="dictate_status")
                return
            self.active_target = target
            self.frames = []
            self.active_source = source
            log("[audio] opening input stream")
            self.stream = sd.InputStream(
                samplerate=SAMPLE_RATE,
                channels=1,
                dtype="float32",
                callback=self._callback,
            )
            log("[audio] starting input stream")
            self.stream.start()
            if not IS_MACOS:
                notify(status_text("recording"), tag="dictate_status", timeout_ms=5000)

    def stop(self, source: str = "socket", reply: socket.socket | None = None, *, discard: bool = False) -> None:
        # Releasing a different hotkey must not stop the active recording.
        with self.lock:
            if self.stream is None or self.active_source != source:
                return
            log("[audio] stopping input stream")
            self.stream.stop()
            log("[audio] closing input stream")
            self.stream.close()
            self.stream = None
            self.active_source = None
            target, self.active_target = self.active_target, None
            frames = self.frames
            self.frames = []

        if discard:
            return
        threading.Thread(
            target=self._deliver, args=(frames, reply.dup() if reply is not None else None, target), daemon=True
        ).start()

    def _deliver(self, frames: list[np.ndarray], reply: socket.socket | None, target: LinuxWindow | None) -> None:
        # Overlapping recordings must not interleave clipboard operations.
        with self.finish_lock:
            try:
                text = self._transcribe(frames)
                if text and reply is not None:
                    reply.settimeout(1)
                    reply.sendall(text.encode())
                elif text and target is not None:
                    type_text(text, target)
            except OSError as exc:
                log(f"[delivery] {exc}")
            finally:
                if reply is not None:
                    reply.close()

    def _transcribe(self, frames: list[np.ndarray]) -> str:
        samples = np.concatenate(frames)[:, 0] if frames else np.empty(0, dtype=np.float32)
        duration = len(samples) / SAMPLE_RATE
        peak = float(np.abs(samples).max()) if len(samples) else 0.0
        rms = float(np.sqrt(np.mean(np.square(samples)))) if len(samples) else 0.0
        log(f"[audio] captured {duration:.2f}s ({len(samples)} samples) peak={peak:.4f} rms={rms:.4f}")

        if len(samples) and peak == 0.0:
            with self.lock:
                if self.stream is not None:
                    return ""
                log("[audio] all-zero input; reinitializing PortAudio")
                sd._terminate()
                sd._initialize()
            notify("Audio device reset", tag="dictate_status", timeout_ms=2000)
            return ""

        if duration < MIN_SPEECH_DURATION or rms < SILENCE_RMS_THRESHOLD:
            log("[audio] too short or below silence threshold, skipping decode")
            notify(status_text("no_text"), tag="dictate_status", timeout_ms=1200)
            return ""

        progress_timer = None
        if not IS_MACOS:
            progress_timer = threading.Timer(
                0.4, lambda: notify(status_text("recognizing"), timeout_ms=1000, tag="dictate_status")
            )
            progress_timer.start()

        start = time.monotonic()
        try:
            if self.api_key:
                text = transcribe_api(
                    samples,
                    self.api_key,
                    self.api_base,
                    self.api_model,
                    language=self.api_language,
                )
            elif self.qwen is not None:
                try:
                    text = self.qwen.transcribe(samples)
                except Exception as exc:
                    log(f"[asr] Qwen inference failed: {type(exc).__name__}")
                    return ""
            else:
                text = transcribe_local(self.recognizer, samples)
            if text:
                detail = "" if IS_MACOS else f": {text!r}"
                log(f"[asr] took {time.monotonic() - start:.3f}s{detail}")
            return text
        finally:
            if progress_timer is not None:
                progress_timer.cancel()

    def toggle(self) -> None:
        if self.stream is None:
            self.start()
        else:
            self.stop(self.active_source)


def _run_socket_server(dictation: Dictation) -> None:
    """macOS ping returns the daemon PID; stop returns UTF-8 text. Both end at EOF."""
    SOCK_PATH.unlink(missing_ok=True)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(SOCK_PATH))
    os.chmod(SOCK_PATH, 0o600)  # the /tmp fallback is world-traversable
    server.listen(4)
    log(f"[socket] listening on {SOCK_PATH}")
    try:
        while True:
            conn, _ = server.accept()
            with conn:
                conn.settimeout(1)
                try:
                    with conn.makefile("rb") as reader:
                        parts = reader.readline(64).decode(errors="replace").split()
                except OSError:
                    continue
                if not parts:
                    continue
                action = parts[0]
                source = parts[1] if len(parts) > 1 else "socket"
                if IS_MACOS and source != "mac":
                    continue
                if action == "start":
                    dictation.start(source)
                elif action == "stop":
                    dictation.stop(source, reply=conn if IS_MACOS else None)
                elif action == "cancel" and IS_MACOS:
                    dictation.stop(source, discard=True)
                elif action == "ping" and IS_MACOS:
                    try:
                        conn.sendall(str(os.getpid()).encode("ascii"))
                    except OSError:
                        continue
                elif action == "toggle" and not IS_MACOS:
                    dictation.toggle()
                else:
                    log(f"[socket] unknown action {action!r}")
    finally:
        SOCK_PATH.unlink(missing_ok=True)


def _acquire_lock(path: Path) -> int:
    # The Linux fallback can put this lock in a shared /tmp directory.
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise OSError("lock file must be a regular file owned by the current user")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _check_portaudio_library() -> None:
    library = getattr(sd, "_libname", "")
    requested = os.environ.get("DICTATE_PORTAUDIO_DIR")
    if requested:
        expected = Path(requested) / "libportaudio.dylib"
        if not library or Path(library).resolve() != expected.resolve():
            sys.exit(f"[audio] expected {expected}, but sounddevice loaded {library or 'an unknown library'}")
    if library:
        log(f"[audio] PortAudio library: {library}")


def _watch_app(pid: int) -> None:
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            # CoreAudio can hang during cleanup; the OS releases the instance lock on exit.
            os._exit(0)
        time.sleep(1)


def main(engine: str | None = None) -> None:
    runtime_dir = SOCK_PATH.parent
    if IS_MACOS:
        runtime_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = runtime_dir.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            sys.exit(f"Runtime directory must be owned by you and private (chmod 700): {runtime_dir}")
    lock_file = runtime_dir / "dictate.lock"
    try:
        lock_fd = _acquire_lock(lock_file)
    except BlockingIOError:
        sys.exit(f"[lock] Another Dictate instance is running (lock file: {lock_file}).")
    except OSError as exc:
        sys.exit(f"[lock] {lock_file}: {exc}")

    with os.fdopen(lock_fd, "r+"):
        if IS_MACOS:
            _check_portaudio_library()
            if owner := os.environ.get("DICTATE_OWNER_PID"):
                if not owner.isascii() or not owner.isdecimal() or (pid := int(owner)) <= 1:
                    sys.exit("[app] Invalid DICTATE_OWNER_PID")
                threading.Thread(target=_watch_app, args=(pid,), daemon=True).start()
        try:
            log(f"[audio] default input device: {sd.query_devices(kind='input')}")
        except Exception as e:  # PortAudio raises its own exception types
            log(f"[audio] failed to query default input device: {e}")

        dictation = Dictation(engine)
        if not IS_MACOS:
            mode = f"Cloud API ({dictation.api_model})" if dictation.api_key else f"Local {dictation.local_model}"
            notify(status_text("ready").replace("{engine}", mode), timeout_ms=3000)
        _run_socket_server(dictation)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    engines = parser.add_mutually_exclusive_group()
    engines.add_argument("--qwen", dest="engine", action="store_const", const="qwen", help="use local Qwen3-ASR")
    engines.add_argument("--sensevoice", dest="engine", action="store_const", const="sensevoice", help="use local SenseVoice")
    try:
        main(parser.parse_args().engine)
    except KeyboardInterrupt:
        pass
