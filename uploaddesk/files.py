"""Upload validation and text extraction for Word (.docx) and PDF files.

* The type is decided by the file's bytes (magic number and structure), never
  by its name alone; a name whose extension disagrees with the content is refused.
* Refused: old .doc and anything in the OLE container (which is also how
  password-protected .docx files are stored), macro-enabled Word files
  (.docm, vbaProject.bin), Word templates, encrypted PDFs, files over the size limit.
* .docx is a zip: the member count, declared sizes and compression ratios are
  checked before anything is decompressed, and every read is capped (zip-bomb
  protection). XML with a DOCTYPE is refused (no entity expansion).
* Parsing runs in a separate process with a time limit (and, on Linux, a memory
  limit), so a hostile file cannot hang or exhaust the web worker.

Only text is extracted: paragraphs, tables and text boxes from .docx (headers,
footers and comments are skipped), page text from PDF. Image-only (scanned)
PDFs are detected and marked for manual review; there is no OCR.
"""
from __future__ import annotations

import io
import logging
import multiprocessing
import re
import zipfile
from dataclasses import dataclass
from xml.etree.ElementTree import ParseError

from defusedxml import DefusedXmlException
from defusedxml.ElementTree import fromstring as safe_fromstring

logging.getLogger("pypdf").setLevel(logging.ERROR)  # malformed student PDFs are expected, not log-worthy

DOCX = "docx"
PDF = "pdf"
EXTENSIONS = {DOCX: ".docx", PDF: ".pdf"}

MAX_ZIP_MEMBERS = 2000
MAX_ZIP_TOTAL = 200 * 1024 * 1024  # declared uncompressed bytes, all members
MAX_XML_PART = 40 * 1024 * 1024  # any single part we read
MAX_RATIO = 150  # uncompressed / compressed, for members over 1 MB
MAX_PDF_PAGES = 600
MAX_TEXT_CHARS = 2_000_000

DOCX_MAIN = "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
MACRO_TYPES = ("macroEnabled", "vbaProject", "vbaData", "ms-office.activeX")

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
MONO_FONTS = ("courier", "consolas", "mono", "menlo", "monaco", "lucida console", "source code", "fira code", "inconsolata")
CODE_STYLES = ("code", "preformatted", "macro", "source")


class FileRejected(Exception):
    """The upload is not acceptable; ``message`` is shown to the student."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class Extracted:
    kind: str
    text: str
    mono_lines: list[int]
    status: str  # ok | scanned | empty
    pages: int = 0

    @property
    def word_count(self) -> int:
        return len(self.text.split())


# ------------------------------------------------------------------ sniffing
def sniff(head: bytes) -> str:
    if head.startswith(b"%PDF-"):
        return PDF
    if head.startswith(b"PK\x03\x04"):
        return DOCX  # confirmed by inspect_docx
    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        raise FileRejected(
            "ole", "This is an old Word .doc file or a password-protected Word file. Open it in Word, remove any password and save it as .docx (Word Document)."
        )
    if head[:4] in (b"{\\rt",):
        raise FileRejected("rtf", "Rich Text (.rtf) files are not accepted. Save it as .docx or PDF.")
    raise FileRejected("type", "Only Word (.docx) and PDF files are accepted. This file is neither.")


def check_name(name: str, kind: str) -> None:
    lower = (name or "").lower().strip()
    if lower.endswith((".docm", ".dotm", ".dotx", ".doc")):
        raise FileRejected("type", "Only .docx and .pdf files are accepted (not .doc, .docm or Word templates).")
    if not lower.endswith(EXTENSIONS[kind]):
        raise FileRejected("mismatch", f"The file's name does not match its content: it is a {EXTENSIONS[kind]} file. Rename or re-save it and upload again.")


# ------------------------------------------------------------------ docx
def inspect_docx(zf: zipfile.ZipFile) -> None:
    infos = zf.infolist()
    if len(infos) > MAX_ZIP_MEMBERS:
        raise FileRejected("bomb", "This Word file has an unusual structure and cannot be accepted.")
    total = 0
    names = set()
    for info in infos:
        total += info.file_size
        names.add(info.filename)
        if info.flag_bits & 0x1:
            raise FileRejected("encrypted", "This Word file is encrypted. Remove the password and upload it again.")
        if info.file_size > 1024 * 1024 and info.compress_size and info.file_size / info.compress_size > MAX_RATIO:
            raise FileRejected("bomb", "This Word file has an unusual structure and cannot be accepted.")
        low = info.filename.lower()
        if "vbaproject" in low or "vbadata" in low or "/activex/" in low:
            raise FileRejected("macro", "Word files with macros are not accepted. Save it as a plain .docx (Word Document) without macros.")
    if total > MAX_ZIP_TOTAL:
        raise FileRejected("bomb", "This Word file is too large once unpacked and cannot be accepted.")
    if "[Content_Types].xml" not in names or "word/document.xml" not in names:
        raise FileRejected("type", "This is a zip file, not a Word document. Only .docx and PDF are accepted.")
    types = _read_part(zf, "[Content_Types].xml").decode("utf-8", "replace")
    if any(marker in types for marker in MACRO_TYPES):
        raise FileRejected("macro", "Word files with macros are not accepted. Save it as a plain .docx (Word Document) without macros.")
    if DOCX_MAIN not in types:
        raise FileRejected("type", "Only Word documents (.docx) are accepted, not templates or other Office files.")


def _read_part(zf: zipfile.ZipFile, name: str) -> bytes:
    with zf.open(name) as fh:
        data = fh.read(MAX_XML_PART + 1)
    if len(data) > MAX_XML_PART:
        raise FileRejected("bomb", "This Word file is too large once unpacked and cannot be accepted.")
    return data


def _parse_xml(data: bytes):
    if b"<!DOCTYPE" in data[:4096] or b"<!ENTITY" in data:
        raise FileRejected("type", "This Word file contains unsupported XML and cannot be accepted.")
    try:
        return safe_fromstring(data, forbid_dtd=True, forbid_entities=True, forbid_external=True)
    except (ParseError, DefusedXmlException) as exc:
        raise FileRejected("corrupt", "This Word file is damaged and could not be read. Re-save it and try again.") from exc


def _style_names(zf: zipfile.ZipFile) -> dict[str, str]:
    if "word/styles.xml" not in zf.namelist():
        return {}
    root = _parse_xml(_read_part(zf, "word/styles.xml"))
    out = {}
    for style in root.iter(W + "style"):
        sid = style.get(W + "styleId", "")
        name = style.find(W + "name")
        label = (name.get(W + "val", "") if name is not None else "") + " " + sid
        fonts = style.find(f"{W}rPr/{W}rFonts")
        if fonts is not None:
            label += " " + " ".join(v for v in fonts.attrib.values())
        out[sid] = label.lower()
    return out


def _docx_paragraphs(root, styles: dict[str, str]) -> list[tuple[str, bool]]:
    """(text, monospaced) for every paragraph in document order, including tables
    and text boxes; a text box's paragraphs follow the paragraph that anchors it."""
    out: list[tuple[str, bool]] = []

    def walk(el, buf, mono_flags):
        for child in el:
            tag = child.tag
            if tag == MC + "Fallback":
                continue  # the same text box again in legacy VML
            if tag == W + "p":
                inner_buf, inner_mono, deferred = [], [], []
                style = child.find(f"{W}pPr/{W}pStyle")
                style_label = styles.get(style.get(W + "val", ""), "") if style is not None else ""
                para_mono = any(s in style_label for s in CODE_STYLES + MONO_FONTS)
                walk_para(child, inner_buf, inner_mono, deferred)
                text = "".join(inner_buf)
                runs = [m for m in inner_mono if m is not None]
                mono = para_mono or (bool(runs) and all(runs))
                out.append((text, mono))
                for box in deferred:
                    walk(box, None, None)
            else:
                walk(child, buf, mono_flags)

    def walk_para(el, buf, mono_flags, deferred):
        for child in el:
            tag = child.tag
            if tag == MC + "Fallback":
                continue
            if tag == W + "txbxContent":
                deferred.append(child)
                continue
            if tag == W + "r":
                fonts = child.find(f"{W}rPr/{W}rFonts")
                run_mono = None
                text_in_run = any(t.text for t in child.iter(W + "t"))
                if text_in_run:
                    names = " ".join(fonts.attrib.values()).lower() if fonts is not None else ""
                    run_mono = any(f in names for f in MONO_FONTS)
                    mono_flags.append(run_mono)
                walk_para(child, buf, mono_flags, deferred)
                continue
            if tag == W + "t" and child.text:
                buf.append(child.text)
            elif tag == W + "tab":
                buf.append("\t")
            elif tag in (W + "br", W + "cr"):
                buf.append("\n")
            walk_para(child, buf, mono_flags, deferred)

    walk(root, None, None)
    return out


def extract_docx(data: bytes) -> Extracted:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise FileRejected("corrupt", "This Word file is damaged and could not be read. Re-save it and try again.") from exc
    with zf:
        inspect_docx(zf)
        styles = _style_names(zf)
        parts = ["word/document.xml"] + [n for n in ("word/footnotes.xml", "word/endnotes.xml") if n in zf.namelist()]
        paragraphs: list[tuple[str, bool]] = []
        for part in parts:
            paragraphs += _docx_paragraphs(_parse_xml(_read_part(zf, part)), styles)
    lines, mono_lines = [], []
    for text, mono in paragraphs:
        for piece in text.split("\n"):
            if mono and piece.strip():
                mono_lines.append(len(lines))
            lines.append(piece.rstrip())
    text = _tidy("\n".join(lines))
    return Extracted(DOCX, text, mono_lines, "ok" if text.strip() else "empty")


# ------------------------------------------------------------------ pdf
def extract_pdf(data: bytes) -> Extracted:
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(io.BytesIO(data), strict=False)
        if reader.is_encrypted:
            raise FileRejected("encrypted", "This PDF is password-protected or encrypted. Save or print it to a PDF without a password and upload it again.")
        n_pages = len(reader.pages)
    except FileRejected:
        raise
    except (PdfReadError, ValueError, KeyError, TypeError, OSError) as exc:
        raise FileRejected("corrupt", "This PDF is damaged and could not be read. Re-save it and try again.") from exc
    if n_pages > MAX_PDF_PAGES:
        raise FileRejected("pages", f"This PDF has {n_pages} pages; the limit is {MAX_PDF_PAGES}.")
    texts, image_pages, total = [], 0, 0
    for page in reader.pages:
        try:
            t = page.extract_text() or ""
        except Exception:  # noqa: BLE001 - one bad page must not lose the rest
            t = ""
        total += len(t)
        texts.append(t)
        if total > MAX_TEXT_CHARS:
            break
        if _page_has_images(page):
            image_pages += 1
    text = _tidy("\n".join(texts))
    chars = len(re.sub(r"\s+", "", text))
    if chars < 40 * max(n_pages, 1) and chars < 400:
        status = "scanned" if image_pages else "empty"
    else:
        status = "ok"
    return Extracted(PDF, text, [], status, pages=n_pages)


def _page_has_images(page) -> bool:
    try:
        resources = page.get("/Resources") or {}
        xobjects = resources.get_object().get("/XObject") if hasattr(resources, "get_object") else resources.get("/XObject")
        if not xobjects:
            return False
        xobjects = xobjects.get_object()
        return any(xobjects[k].get_object().get("/Subtype") == "/Image" for k in xobjects)
    except Exception:  # noqa: BLE001
        return False


def _tidy(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    text = re.sub(r"[ \t ]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()[:MAX_TEXT_CHARS]


# ------------------------------------------------------------------ entry points
def parse_bytes(data: bytes, name: str) -> Extracted:
    """Sniff, validate and extract in this process (call through ``parse`` in servers)."""
    kind = sniff(data[:16])
    check_name(name, kind)
    return extract_docx(data) if kind == DOCX else extract_pdf(data)


def _child(conn, data: bytes, name: str, memory_limit: int) -> None:  # pragma: no cover - runs in the child
    try:
        if memory_limit:
            try:
                import resource

                resource.setrlimit(resource.RLIMIT_AS, (memory_limit, memory_limit))
            except (ImportError, ValueError, OSError):
                pass
        conn.send(("ok", parse_bytes(data, name)))
    except FileRejected as exc:
        conn.send(("rejected", (exc.code, exc.message)))
    except MemoryError:
        conn.send(("rejected", ("bomb", "This file needs too much memory to read and cannot be accepted.")))
    except Exception:  # noqa: BLE001
        conn.send(("rejected", ("corrupt", "This file could not be read. Re-save it and try again.")))
    finally:
        conn.close()


def parse(data: bytes, name: str, *, timeout: float = 30, isolate: bool = True, memory_limit: int = 768 * 1024 * 1024) -> Extracted:
    """Validate and extract, in a child process with a time (and memory) limit."""
    kind = sniff(data[:16])  # cheap refusals without starting a process
    check_name(name, kind)
    if not isolate:
        return parse_bytes(data, name)
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe(duplex=False)
    proc = ctx.Process(target=_child, args=(child, data, name, memory_limit), daemon=True)
    proc.start()
    child.close()
    try:
        if not parent.poll(timeout):
            raise FileRejected("timeout", "This file took too long to read and cannot be accepted. Re-save it (or export it to PDF) and try again.")
        try:
            status, payload = parent.recv()
        except EOFError as exc:
            raise FileRejected("corrupt", "This file could not be read. Re-save it and try again.") from exc
    finally:
        if proc.is_alive():
            proc.kill()
        proc.join(5)
        parent.close()
    if status == "rejected":
        raise FileRejected(*payload)
    return payload
