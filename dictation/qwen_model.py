"""Check and prepare Dictate's local Qwen3-ASR model."""
import stat
import sys
from pathlib import Path

MODEL_ID = "Qwen/Qwen3-ASR-0.6B"
REVISION = "5eb144179a02acc5e5ba31e748d22b0cf3e303b0"
MODEL_DIR = Path.home() / "Library" / "Application Support" / "Dictate" / "models" / "Qwen3-ASR-0.6B"
FILES = {
    "chat_template.json": 1161,
    "config.json": 6193,
    "generation_config.json": 142,
    "merges.txt": 1671853,
    "model.safetensors": 1876091704,
    "preprocessor_config.json": 330,
    "tokenizer_config.json": 12487,
    "vocab.json": 2776833,
}


def model_ready() -> bool:
    try:
        for filename, size in FILES.items():
            info = (MODEL_DIR / filename).stat()
            if not stat.S_ISREG(info.st_mode) or info.st_size != size:
                return False
    except OSError:
        return False
    return True


def prepare_model() -> None:
    if not model_ready():
        from huggingface_hub import snapshot_download

        print(f"==> Downloading {MODEL_ID} to {MODEL_DIR}", flush=True)
        snapshot_download(repo_id=MODEL_ID, revision=REVISION, local_dir=MODEL_DIR, allow_patterns=list(FILES))
        if not model_ready():
            sys.exit(f"Qwen model is incomplete: {MODEL_DIR}")
    print(f"==> Qwen model ready: {MODEL_DIR}", flush=True)


if __name__ == "__main__":
    prepare_model()
