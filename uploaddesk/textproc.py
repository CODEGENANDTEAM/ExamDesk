"""Text and code processing for copy detection: normalisation, winnowing
fingerprints (Schleimer, Wilkerson & Aiken 2003, as used by MOSS), code-block
detection, a language-agnostic code tokenizer, and chunking for embeddings.

Everything works on the extracted CONTENT only: file names and document
metadata never reach this module.

Fingerprints are (hash, position) pairs. Hashes are 63-bit integers from
BLAKE2b, so they are stable across processes and machines (Python's own hash()
is randomised per process).
"""
from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass, field

# ------------------------------------------------------------------ parameters
TEXT_K = 5  # words per shingle
TEXT_W = 4  # winnowing window: any shared run of TEXT_K + TEXT_W - 1 = 8 words is always caught
CODE_K = 12  # normalised tokens per shingle
CODE_W = 6  # any shared run of 17 normalised tokens is always caught

_WORD = re.compile(r"\w+", re.UNICODE)


def h63(text: str) -> int:
    return int.from_bytes(hashlib.blake2b(text.encode("utf-8"), digest_size=8).digest(), "big") >> 1


def normalise_for_display(text: str) -> str:
    return unicodedata.normalize("NFKC", text)


@dataclass
class Tokens:
    """A token stream with each token's character span in the source text."""

    values: list[str] = field(default_factory=list)
    spans: list[tuple[int, int]] = field(default_factory=list)

    def __len__(self) -> int:
        return len(self.values)


def words(text: str, spans: list[tuple[int, int]] | None = None) -> Tokens:
    """Case-folded, NFKC-normalised words (punctuation and spacing dropped).

    ``spans`` restricts the scan to those character ranges of ``text`` (e.g. the
    prose outside code blocks); token spans always refer to ``text``.
    """
    out = Tokens()
    ranges = spans if spans is not None else [(0, len(text))]
    for start, end in ranges:
        for m in _WORD.finditer(text, start, end):
            w = unicodedata.normalize("NFKC", m.group(0)).casefold()
            out.values.append(w)
            out.spans.append((m.start(), m.end()))
    return out


def winnow(values: list[str], k: int, w: int) -> list[tuple[int, int]]:
    """Robust winnowing: the minimum k-gram hash of every window of w hashes
    (rightmost on ties), each selected (hash, k-gram index) recorded once."""
    if len(values) < k:
        return []
    hashes = [h63("\x1f".join(values[i:i + k])) for i in range(len(values) - k + 1)]
    if len(hashes) <= w:
        i = min(range(len(hashes)), key=lambda j: (hashes[j], -j))
        return [(hashes[i], i)]
    picked: list[tuple[int, int]] = []
    last = -1
    for start in range(len(hashes) - w + 1):
        window = range(start, start + w)
        i = min(window, key=lambda j: (hashes[j], -j))
        if i != last:
            picked.append((hashes[i], i))
            last = i
    return picked


# ------------------------------------------------------------------ code detection
_CODE_START = re.compile(
    r"^\s*(def |class |import |from \S+ import |#include|#define|public |private |protected |static |void |int |float |"
    r"double |char |long |bool |boolean |string |String |for\s*\(|for \w+ in |while\s*\(|while |if\s*\(|elif |else\b|"
    r"switch\s*\(|case .*:|return\b|printf\s*\(|scanf\s*\(|print\s*\(|cout\s*<<|cin\s*>>|System\.out|console\.log|"
    r"function |var |let |const |try\s*[:{]|except\b|catch\s*\(|finally\b|struct |using namespace|package |}\s*$|{\s*$)"
)
_CODE_END = re.compile(r"(;|\{|\}|\)\s*:|:\s*$|\*/)\s*$")
_CODE_OPS = re.compile(r"(==|!=|<=|>=|\+\+|--|\+=|-=|\*=|/=|->|::|&&|\|\||<<|>>|\w\s*=\s*[\w\"'(\[-]|\w\(.*\))")
_PROSE_END = re.compile(r"[.!?]['\")\]]?\s*$")


def _line_is_code(line: str, mono: bool) -> bool:
    s = line.strip()
    if not s:
        return False
    n_words = len(s.split())
    symbols = sum(1 for c in s if c in "{}()[];=<>+-*/%&|!:#\"'")
    if _PROSE_END.search(s) and n_words >= 6 and symbols <= 2 and not s.rstrip().endswith((");", "};")):
        return False  # an ordinary sentence
    if mono:
        return True
    if _CODE_START.search(line) or _CODE_END.search(s):
        return True
    return bool(_CODE_OPS.search(s)) and symbols >= 2 and n_words <= 14


def code_blocks(text: str, mono_lines: set[int] | None = None, min_lines: int = 3) -> list[tuple[int, int]]:
    """Character spans of code blocks: runs of code-like lines (a single blank or
    unclear line inside a run is kept). ``mono_lines`` are line numbers set in a
    monospaced font in the source document (a strong signal from .docx)."""
    mono_lines = mono_lines or set()
    lines = text.split("\n")
    offsets, pos = [], 0
    for line in lines:
        offsets.append(pos)
        pos += len(line) + 1
    flags = [_line_is_code(line, i in mono_lines) for i, line in enumerate(lines)]
    blocks, i = [], 0
    while i < len(lines):
        if not flags[i]:
            i += 1
            continue
        j, last_code, n_code = i, i, 0
        while j < len(lines):
            if flags[j]:
                last_code, n_code = j, n_code + 1
            elif j - last_code > 1:
                break
            j += 1
        if n_code >= min_lines or (n_code >= 2 and any(k in mono_lines for k in range(i, last_code + 1))):
            blocks.append((offsets[i], offsets[last_code] + len(lines[last_code])))
        i = last_code + 1
    return blocks


def outside(spans: list[tuple[int, int]], length: int) -> list[tuple[int, int]]:
    """The complement of sorted, non-overlapping spans within [0, length)."""
    out, pos = [], 0
    for s, e in sorted(spans):
        if s > pos:
            out.append((pos, s))
        pos = max(pos, e)
    if pos < length:
        out.append((pos, length))
    return out


# ------------------------------------------------------------------ code tokenizer
KEYWORDS = frozenset(
    """
    auto break case char const continue default do double else enum extern float for goto if inline int long register
    restrict return short signed sizeof static struct switch typedef union unsigned void volatile while bool true false
    class public private protected new delete this virtual override template typename namespace using try catch throw
    final abstract interface extends implements import package super instanceof boolean byte synchronized throws
    def elif except finally from global in is lambda nonlocal not or and pass raise with yield async await None True False
    function var let const of null undefined typeof
    """.split()
)
# Standard-library names kept as themselves (renaming them is not possible, and
# keeping them makes fingerprints of unrelated code less alike).
BUILTINS = frozenset(
    """
    printf scanf puts gets getchar putchar malloc calloc realloc free strlen strcpy strcmp strcat memset memcpy
    cout cin endl std string vector map set push_back size main
    System out println print input range len int str float list dict append sorted sum min max abs open
    console log Math Scanner nextInt nextLine length
    """.split()
)
_SKIP_LINE = re.compile(r"^\s*(#\s*(include|import|pragma)\b|import\s|from\s+\S+\s+import\s|using\s+namespace\s|package\s)")
_CODE_TOKEN = re.compile(
    r"""
    (?P<comment>//[^\n]*|/\*.*?(?:\*/|\Z)|\#(?!\s*(?:define|if|ifdef|ifndef|else|elif|endif|undef)\b)[^\n]*)
  | (?P<string>\"\"\".*?(?:\"\"\"|\Z)|'''.*?(?:'''|\Z)|"(?:\\.|[^"\\\n])*"?|'(?:\\.|[^'\\\n])*'?|`[^`]*`?)
  | (?P<number>0[xX][0-9a-fA-F]+|\d[\d_]*(?:\.\d+)?(?:[eE][+-]?\d+)?[lLfFuU]*|\.\d+)
  | (?P<ident>[^\W\d]\w*)
  | (?P<op>==|!=|<=|>=|\+\+|--|\+=|-=|\*=|/=|%=|&&|\|\||->|::|<<|>>|\*\*|[{}()\[\];,.:+\-*/%<>=!&|^~?@\#])
  | (?P<ws>\s+)
  | (?P<other>.)
    """,
    re.VERBOSE | re.DOTALL,
)


def code_tokens(text: str, spans: list[tuple[int, int]]) -> Tokens:
    """Normalised tokens of the code inside ``spans``: identifiers -> V (keywords
    and standard names kept), string literals -> S, numbers -> N; comments,
    whitespace, include/import lines dropped."""
    out = Tokens()
    for start, end in spans:
        pos = start
        for line in text[start:end].split("\n"):
            line_start = pos
            pos += len(line) + 1
            if _SKIP_LINE.match(line):
                continue
            for m in _CODE_TOKEN.finditer(line):
                kind = m.lastgroup
                if kind in ("comment", "ws", "other"):
                    continue
                v = m.group(0)
                if kind == "string":
                    v = "S"
                elif kind == "number":
                    v = "N"
                elif kind == "ident":
                    v = v if (v in KEYWORDS or v in BUILTINS) else "V"
                out.values.append(v)
                out.spans.append((line_start + m.start(), line_start + m.end()))
    return out


# ------------------------------------------------------------------ chunks for embeddings
_SENTENCE = re.compile(r"[^.!?\n]+(?:[.!?]+|\n|$)")


def chunks(text: str, spans: list[tuple[int, int]], min_words: int = 25, max_words: int = 90) -> list[tuple[int, int]]:
    """Sentence windows of roughly min..max words (paragraph breaks end a chunk),
    as character spans. Fragments under 8 words are dropped."""
    out: list[tuple[int, int]] = []
    for start, end in spans:
        cur_s, cur_e, n = None, None, 0
        for m in _SENTENCE.finditer(text, start, end):
            sent = m.group(0)
            wc = len(sent.split())
            if wc == 0:
                if sent.endswith("\n") and cur_s is not None and n >= 8:
                    out.append((cur_s, cur_e))
                    cur_s, n = None, 0
                continue
            if cur_s is None:
                cur_s = m.start() + (len(sent) - len(sent.lstrip()))
            cur_e = m.start() + len(sent.rstrip())
            n += wc
            if n >= min_words or n >= max_words:
                out.append((cur_s, cur_e))
                cur_s, n = None, 0
        if cur_s is not None and n >= 8:
            out.append((cur_s, cur_e))
    return out
