"""The pinned embedding model for UploadDesk's reworded-copy detection.

all-MiniLM-L6-v2 (sentence-transformers, Apache-2.0), the int8-quantised ONNX
export published as Xenova/all-MiniLM-L6-v2, at a fixed revision; every file is
SHA-256 checked. About 23 MB on disk, runs on the CPU with onnxruntime.

Standalone on purpose (standard library only, no Django), so the Dockerfile can
download the model in an early, cached layer:

    python uploaddesk/model_manifest.py /opt/uploaddesk-model
"""
from __future__ import annotations

import hashlib
import os
import sys
import tempfile
import urllib.request
from pathlib import Path

MODEL_REPO = "Xenova/all-MiniLM-L6-v2"
MODEL_REVISION = "751bff37182d3f1213fa05d7196b954e230abad9"
# local name -> (path in the repository at MODEL_REVISION, sha256)
MODEL_FILES = {
    "model_quantized.onnx": ("onnx/model_quantized.onnx", "afdb6f1a0e45b715d0bb9b11772f032c399babd23bfc31fed1c170afc848bdb1"),
    "vocab.txt": ("vocab.txt", "07eced375cec144d27c900241f3e339478dec958f92fddbc551f295c992038a3"),
}


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def fetch(target, log=print) -> None:
    target = Path(target)
    target.mkdir(parents=True, exist_ok=True)
    for name, (remote, expected) in MODEL_FILES.items():
        dest = target / name
        if dest.is_file() and sha256_of(dest) == expected:
            log(f"{name}: present")
            continue
        url = f"https://huggingface.co/{MODEL_REPO}/resolve/{MODEL_REVISION}/{remote}"
        log(f"{name}: downloading {url}")
        fd, tmp = tempfile.mkstemp(dir=target, prefix=".dl-")
        digest = hashlib.sha256()
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "uploaddesk-model-fetch"})
            with os.fdopen(fd, "wb") as fh, urllib.request.urlopen(request, timeout=120) as resp:  # noqa: S310 - fixed https URL
                for block in iter(lambda: resp.read(1 << 20), b""):
                    fh.write(block)
                    digest.update(block)
            if digest.hexdigest() != expected:
                raise RuntimeError(f"{name}: checksum mismatch ({digest.hexdigest()} != {expected})")
            os.replace(tmp, dest)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        log(f"{name}: ok")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(f"usage: {sys.argv[0]} <target directory>")
    fetch(sys.argv[1])
