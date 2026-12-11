#!/usr/bin/env python3
"""Download exact PyPI wheel filenames into Dictate's local wheel cache."""
import json
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

WHEELHOUSE = Path.home() / "Library" / "Caches" / "Dictate" / "wheels"


def fetch(filename: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.+-]*\.whl", filename):
        raise ValueError(f"Invalid wheel filename: {filename}")
    package, version, *_ = filename[:-4].split("-")
    wheel = WHEELHOUSE / filename
    if wheel.is_file():
        return

    metadata = subprocess.check_output(
        ["curl", "-fsSL", "--max-time", "20", f"https://pypi.org/pypi/{package}/{version}/json"],
        timeout=22,
    )
    release = next((item for item in json.loads(metadata)["urls"] if item["filename"] == filename), None)
    if release is None:
        raise ValueError(f"PyPI has no wheel named {filename}")
    url = urlsplit(release["url"])
    digest = release["digests"]["sha256"]
    if url.scheme != "https" or url.netloc != "files.pythonhosted.org" or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError(f"Unexpected PyPI download metadata for {filename}")

    partial = WHEELHOUSE / ".partial"
    partial.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["aria2c", "--no-conf", "--split=16", "--max-connection-per-server=16", "--min-split-size=1M",
         "--continue=true", "--auto-file-renaming=false", "--connect-timeout=15", "--timeout=30",
         "--max-tries=4", "--retry-wait=2", "--check-integrity=true", f"--checksum=sha-256={digest}",
         "--dir", str(partial), "--out", filename, release["url"]],
        check=True, timeout=1800,
    )
    (partial / filename).replace(wheel)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("Usage: python3 dictation/macos/fetch-wheels.py wheel.whl [wheel.whl ...]")
    try:
        for filename in sys.argv[1:]:
            fetch(filename)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        sys.exit(f"Wheel download failed: {exc}")
