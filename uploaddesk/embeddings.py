"""Sentence embeddings for reworded-copy detection, computed on this server only.

Engine "onnx" (production): all-MiniLM-L6-v2, int8-quantised ONNX export
(Xenova/all-MiniLM-L6-v2, ~23 MB) run by onnxruntime on the CPU. The BERT
WordPiece tokenizer is implemented here in plain Python from the model's
vocab.txt, so neither torch nor the Hugging Face tokenizers package is needed.
The files are downloaded and SHA-256 checked at image build time
(uploaddesk/model_manifest.py; see Dockerfile.production).

Engine "lexical" (fallback when the model files are missing, and for quick
local runs): a hashed bag of stemmed content words and word pairs. It catches
reordered and lightly edited text, not synonyms. The engine used is recorded
on every submission and shown on the results page.

Student text never leaves the process: nothing here makes a network call.
"""
from __future__ import annotations

import hashlib
import logging
import re
import threading
import unicodedata
from pathlib import Path

import numpy as np
from django.conf import settings

from .model_manifest import MODEL_FILES, MODEL_REPO, MODEL_REVISION  # noqa: F401 - re-exported

logger = logging.getLogger("examdesk")

DIM_ONNX = 384
DIM_LEXICAL = 1024

MAX_TOKENS = 256  # the model's trained sequence length


# ------------------------------------------------------------------ WordPiece (BERT uncased)
def _is_punct(ch: str) -> bool:
    cp = ord(ch)
    if 33 <= cp <= 47 or 58 <= cp <= 64 or 91 <= cp <= 96 or 123 <= cp <= 126:
        return True
    return unicodedata.category(ch).startswith("P")


def _is_cjk(cp: int) -> bool:
    return (
        0x4E00 <= cp <= 0x9FFF or 0x3400 <= cp <= 0x4DBF or 0x20000 <= cp <= 0x2A6DF or 0x2A700 <= cp <= 0x2B73F
        or 0x2B740 <= cp <= 0x2B81F or 0x2B820 <= cp <= 0x2CEAF or 0xF900 <= cp <= 0xFAFF or 0x2F800 <= cp <= 0x2FA1F
    )


class WordPiece:
    def __init__(self, vocab_path: Path):
        tokens = vocab_path.read_text(encoding="utf-8").splitlines()
        self.vocab = {t: i for i, t in enumerate(tokens)}
        self.cls, self.sep, self.pad, self.unk = (self.vocab[t] for t in ("[CLS]", "[SEP]", "[PAD]", "[UNK]"))

    def _basic(self, text: str) -> list[str]:
        out = []
        for ch in text:
            cp = ord(ch)
            if cp == 0 or cp == 0xFFFD or (unicodedata.category(ch).startswith("C") and ch not in "\t\n\r"):
                continue
            if _is_cjk(cp):
                out.append(f" {ch} ")
            elif ch.isspace():
                out.append(" ")
            else:
                out.append(ch)
        words = []
        for word in "".join(out).lower().split():
            word = "".join(c for c in unicodedata.normalize("NFD", word) if unicodedata.category(c) != "Mn")
            cur = ""
            for ch in word:
                if _is_punct(ch):
                    if cur:
                        words.append(cur)
                        cur = ""
                    words.append(ch)
                else:
                    cur += ch
            if cur:
                words.append(cur)
        return words

    def ids(self, text: str, limit: int = MAX_TOKENS) -> list[int]:
        body: list[int] = []
        room = limit - 2
        for word in self._basic(text):
            if len(body) >= room:
                break
            if len(word) > 100:
                body.append(self.unk)
                continue
            pieces, start = [], 0
            while start < len(word):
                end, found = len(word), None
                while start < end:
                    sub = word[start:end] if start == 0 else "##" + word[start:end]
                    if sub in self.vocab:
                        found = self.vocab[sub]
                        break
                    end -= 1
                if found is None:
                    pieces = [self.unk]
                    break
                pieces.append(found)
                start = end
            body.extend(pieces)
        return [self.cls] + body[:room] + [self.sep]


# ------------------------------------------------------------------ engines
class OnnxEngine:
    name = "onnx"
    dim = DIM_ONNX

    def __init__(self, model_dir: Path):
        import onnxruntime as ort

        self.tokenizer = WordPiece(model_dir / "vocab.txt")
        options = ort.SessionOptions()
        options.intra_op_num_threads = int(getattr(settings, "UPLOADDESK_EMBED_THREADS", 2))
        options.inter_op_num_threads = 1
        options.log_severity_level = 3
        self.session = ort.InferenceSession(str(model_dir / "model_quantized.onnx"), options, providers=["CPUExecutionProvider"])
        self.inputs = {i.name for i in self.session.get_inputs()}

    def embed(self, texts: list[str], batch: int = 16) -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dim), dtype=np.float32)
        out = []
        for i in range(0, len(texts), batch):
            rows = [self.tokenizer.ids(t) for t in texts[i:i + batch]]
            width = max(len(r) for r in rows)
            ids = np.full((len(rows), width), self.tokenizer.pad, dtype=np.int64)
            mask = np.zeros((len(rows), width), dtype=np.int64)
            for j, r in enumerate(rows):
                ids[j, :len(r)] = r
                mask[j, :len(r)] = 1
            feeds = {"input_ids": ids, "attention_mask": mask}
            if "token_type_ids" in self.inputs:
                feeds["token_type_ids"] = np.zeros_like(ids)
            hidden = self.session.run(None, feeds)[0]
            summed = (hidden * mask[..., None]).sum(axis=1)
            vectors = summed / np.maximum(mask.sum(axis=1, keepdims=True), 1)
            out.append(vectors)
        return _normalise(np.vstack(out).astype(np.float32))


_STOP = frozenset(
    "a an the and or but if then else of to in on at by for with from as is are was were be been being this that these those "
    "it its into than so such can could may might will would shall should do does did done has have had not no nor "
    "which who whom whose what when where why how all any each every both few more most other some own same very also "
    "there their them they we our you your he she his her i me my us".split()
)
_WORD = re.compile(r"[^\W\d_]+", re.UNICODE)


def _stem(word: str) -> str:
    for suffix in ("ational", "ization", "fulness", "iveness", "ations", "ation", "ments", "ment", "ities", "ity",
                   "ings", "ing", "ness", "ies", "ied", "ers", "er", "ed", "ly", "es", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            return word[: -len(suffix)]
    return word


def _hash_index(token: str, dim: int) -> tuple[int, float]:
    h = int.from_bytes(hashlib.blake2b(token.encode(), digest_size=8).digest(), "big")
    return h % dim, (1.0 if (h >> 63) & 1 else -1.0)


class LexicalEngine:
    name = "lexical"
    dim = DIM_LEXICAL

    def embed(self, texts: list[str]) -> np.ndarray:
        out = np.zeros((len(texts), self.dim), dtype=np.float32)
        for row, text in enumerate(texts):
            stems = [_stem(w) for w in (m.group(0).casefold() for m in _WORD.finditer(text)) if w not in _STOP and len(w) > 2]
            feats = stems + [f"{a}_{b}" for a, b in zip(stems, stems[1:])]
            for f in feats:
                idx, sign = _hash_index(f, self.dim)
                out[row, idx] += sign
        return _normalise(out)


def _normalise(m: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(m, axis=1, keepdims=True)
    return m / np.where(norms == 0, 1, norms)


_engine = None
_lock = threading.Lock()


def model_dir() -> Path:
    return Path(settings.UPLOADDESK_MODEL_DIR)


def model_available() -> bool:
    d = model_dir()
    return all((d / name).is_file() for name in MODEL_FILES)


def get_engine():
    """The configured engine (cached per process). "auto" = ONNX when the model files exist."""
    global _engine
    with _lock:
        wanted = settings.UPLOADDESK_EMBEDDING
        if _engine is not None and (wanted == "auto" or _engine.name == wanted):
            return _engine
        if wanted in ("onnx", "auto") and model_available():
            try:
                _engine = OnnxEngine(model_dir())
                return _engine
            except Exception:  # noqa: BLE001 - fall back, but loudly
                if wanted == "onnx":
                    raise
                logger.exception("uploaddesk: could not load the ONNX model; using the lexical engine")
        elif wanted == "onnx":
            raise RuntimeError(f"UploadDesk embedding model not found in {model_dir()} (run manage.py uploaddesk_fetch_model)")
        _engine = LexicalEngine()
        return _engine


def reset_engine():
    global _engine
    with _lock:
        _engine = None


def to_bytes(m: np.ndarray) -> bytes:
    return np.ascontiguousarray(m, dtype=np.float16).tobytes()


def from_bytes(data: bytes, dim: int) -> np.ndarray:
    if not data:
        return np.zeros((0, dim), dtype=np.float32)
    return np.frombuffer(bytes(data), dtype=np.float16).astype(np.float32).reshape(-1, dim)
