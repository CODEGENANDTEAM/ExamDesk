"""Upload validation (magic bytes, macros, encryption, size, zip bombs) and text extraction."""
import io
import os
import zipfile

from django.test import SimpleTestCase, override_settings

from uploaddesk import files, services
from uploaddesk.files import FileRejected

from .helpers import DOCM_TYPE, ESSAY_A, make_docx, make_encrypted_pdf, make_pdf, make_scanned_pdf, upload


class ExtractionTests(SimpleTestCase):
    def test_docx_paragraphs_tables_and_text_boxes(self):
        data = make_docx(
            ["First paragraph of the answer.", "Second paragraph."],
            table=[["Cell one", "Cell two"], ["Cell three", "Cell four"]],
            textbox=["Text inside a text box."],
        )
        ex = files.parse_bytes(data, "answer.docx")
        self.assertEqual(ex.kind, "docx")
        self.assertEqual(ex.status, "ok")
        for piece in ("First paragraph of the answer.", "Second paragraph.", "Cell one", "Cell four", "Text inside a text box."):
            self.assertIn(piece, ex.text)
        self.assertEqual(ex.text.count("Text inside a text box."), 1)  # mc:Fallback copy skipped

    def test_docx_monospaced_lines_are_marked(self):
        ex = files.parse_bytes(make_docx(["Program:"], code=["int x = 1;", "x++;"]), "a.docx")
        lines = ex.text.split("\n")
        self.assertEqual([lines[i] for i in ex.mono_lines], ["int x = 1;", "x++;"])

    def test_pdf_text(self):
        ex = files.parse_bytes(make_pdf(ESSAY_A), "essay.pdf")
        self.assertEqual((ex.kind, ex.status, ex.pages), ("pdf", "ok", 1))
        self.assertIn("chloroplasts", ex.text)

    def test_scanned_pdf_needs_manual_review(self):
        ex = files.parse_bytes(make_scanned_pdf(), "scan.pdf")
        self.assertEqual(ex.status, "scanned")

    def test_empty_pdf_needs_manual_review(self):
        self.assertEqual(files.parse_bytes(make_pdf([]), "blank.pdf").status, "empty")


class ValidationTests(SimpleTestCase):
    def rejected(self, data, name, code=None):
        with self.assertRaises(FileRejected) as cm:
            files.parse_bytes(data, name)
        if code:
            self.assertEqual(cm.exception.code, code, cm.exception.message)
        return cm.exception

    def test_type_decided_by_bytes_not_extension(self):
        self.rejected(b"MZ\x90\x00" + b"\x00" * 200, "homework.pdf", "type")  # an .exe renamed
        self.rejected(b"plain text pretending" * 10, "homework.docx", "type")
        self.rejected(make_docx(ESSAY_A), "homework.pdf", "mismatch")  # docx bytes named .pdf
        self.rejected(make_pdf(ESSAY_A), "homework.docx", "mismatch")

    def test_old_doc_and_encrypted_word_refused(self):
        ole = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 504
        self.assertIn(".docx", self.rejected(ole, "essay.doc", "ole").message)
        self.rejected(ole, "essay.docx", "ole")  # password-protected .docx is an OLE container

    def test_macros_refused(self):
        self.rejected(make_docx(ESSAY_A, content_type=DOCM_TYPE), "essay.docx", "macro")
        self.rejected(make_docx(ESSAY_A, extra_parts={"word/vbaProject.bin": b"\x00" * 64}), "essay.docx", "macro")
        self.rejected(make_docx(ESSAY_A), "essay.docm", "type")

    def test_plain_zip_and_template_refused(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("notes.txt", "hello")
        self.rejected(buf.getvalue(), "essay.docx", "type")
        template = "application/vnd.openxmlformats-officedocument.wordprocessingml.template.main+xml"
        self.rejected(make_docx(ESSAY_A, content_type=template), "essay.docx", "type")

    def test_encrypted_pdf_refused(self):
        self.rejected(make_encrypted_pdf(ESSAY_A), "essay.pdf", "encrypted")

    def test_zip_bomb_refused_before_decompression(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", "<Types/>")
            zf.writestr("word/document.xml", "<w:document/>")
            zf.writestr("word/media/padding.xml", b"\x00" * (60 * 1024 * 1024))  # ~60 KB compressed
        self.rejected(buf.getvalue(), "essay.docx", "bomb")

    def test_doctype_and_entities_refused(self):
        evil = ('<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;">]>'
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>&lol2;</w:t></w:r></w:p></w:body></w:document>')
        self.rejected(make_docx(document_xml=evil), "essay.docx", "type")

    def test_corrupt_files_refused(self):
        self.rejected(b"PK\x03\x04" + b"\x00" * 100, "essay.docx", "corrupt")
        self.rejected(b"%PDF-1.4\n garbage without objects", "essay.pdf")

    @override_settings(UPLOADDESK_MAX_BYTES=50_000)
    def test_size_limit(self):
        big = make_docx(ESSAY_A, extra_parts={"word/media/image1.png": os.urandom(80_000)})
        with self.assertRaises(FileRejected) as cm:
            services.read_upload(upload(big, "essay.docx"), ["docx", "pdf"])
        self.assertEqual(cm.exception.code, "size")

    def test_type_not_allowed_for_assignment(self):
        with self.assertRaises(FileRejected) as cm:
            services.read_upload(upload(make_pdf(ESSAY_A), "essay.pdf"), ["docx"])
        self.assertEqual(cm.exception.code, "not_allowed")

    def test_sha256_receipt_hash(self):
        import hashlib

        data = make_docx(ESSAY_A)
        _, _, sha = services.read_upload(upload(data, "essay.docx"), ["docx"])
        self.assertEqual(sha, hashlib.sha256(data).hexdigest())


class IsolatedParsingTests(SimpleTestCase):
    """The production path: a child process with a time limit."""

    def test_child_process_parses(self):
        ex = files.parse(make_docx(ESSAY_A), "essay.docx", timeout=120, isolate=True)
        self.assertIn("chloroplasts", ex.text)

    def test_child_process_rejection_crosses_the_boundary(self):
        with self.assertRaises(FileRejected) as cm:
            files.parse(make_docx(ESSAY_A, content_type=DOCM_TYPE), "essay.docx", timeout=120, isolate=True)
        self.assertEqual(cm.exception.code, "macro")

    def test_timeout(self):
        with self.assertRaises(FileRejected) as cm:
            files.parse(make_pdf(ESSAY_A), "essay.pdf", timeout=0.001, isolate=True)
        self.assertEqual(cm.exception.code, "timeout")
