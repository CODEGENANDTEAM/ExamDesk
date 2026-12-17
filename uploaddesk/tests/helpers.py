"""Builders for real .docx and PDF files (no fixtures on disk) and shared test data."""
from __future__ import annotations

import io
import os
import shutil
import tempfile
import unittest
import zipfile
from datetime import timedelta
from xml.sax.saxutils import escape

from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone

from academics.models import ClassGroup, Student
from accounts.models import College, Role, User
from uploaddesk import embeddings
from uploaddesk.models import Assignment

TEST_PASSWORD = "correct-horse-battery-staple"  # noqa: S105 (test fixture)

DOCX_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
DOCM_TYPE = "application/vnd.ms-word.document.macroEnabled.main+xml"
W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _p(text: str, mono: bool = False) -> str:
    rpr = '<w:rPr><w:rFonts w:ascii="Consolas" w:hAnsi="Consolas"/></w:rPr>' if mono else ""
    return f'<w:p><w:r>{rpr}<w:t xml:space="preserve">{escape(text)}</w:t></w:r></w:p>'


def make_docx(paragraphs=(), *, table=None, textbox=None, code=None, content_type=DOCX_TYPE, extra_parts=None,
              document_xml=None, author="Same Author") -> bytes:
    body = "".join(_p(t) for t in paragraphs)
    if code:
        body += "".join(_p(line, mono=True) for line in code)
    if table:
        rows = "".join("<w:tr>" + "".join(f"<w:tc>{_p(c)}</w:tc>" for c in row) + "</w:tr>" for row in table)
        body += f"<w:tbl>{rows}</w:tbl>"
    if textbox:
        inner = "".join(_p(t) for t in textbox)
        body += (
            '<w:p><w:r><mc:AlternateContent><mc:Choice Requires="wps"><w:drawing><wps:txbx><w:txbxContent>'
            f"{inner}</w:txbxContent></wps:txbx></w:drawing></mc:Choice><mc:Fallback><w:pict><v:textbox><w:txbxContent>"
            f"{inner}</w:txbxContent></v:textbox></w:pict></mc:Fallback></mc:AlternateContent></w:r></w:p>"
        )
    doc = document_xml or (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:document xmlns:w="{W_NS}" '
        'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
        'xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape" '
        f'xmlns:v="urn:schemas-microsoft-com:vml"><w:body>{body}</w:body></w:document>'
    )
    types = (
        '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        f'<Override PartName="/word/document.xml" ContentType="{content_type}"/></Types>'
    )
    core = f'<?xml version="1.0"?><cp:coreProperties xmlns:cp="x" xmlns:dc="y"><dc:creator>{escape(author)}</dc:creator></cp:coreProperties>'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", types)
        zf.writestr("_rels/.rels", '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>')
        zf.writestr("docProps/core.xml", core)
        zf.writestr("word/document.xml", doc)
        for name, data in (extra_parts or {}).items():
            zf.writestr(name, data)
    return buf.getvalue()


def _pdf(objects: list[bytes]) -> bytes:
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for i, obj in enumerate(objects, start=1):
        offsets.append(out.tell())
        out.write(f"{i} 0 obj\n".encode() + obj + b"\nendobj\n")
    xref = out.tell()
    out.write(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for off in offsets:
        out.write(f"{off:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return out.getvalue()


def make_pdf(lines) -> bytes:
    ops = ["BT", "/F1 11 Tf", "14 TL", "50 790 Td"]
    for line in lines:
        safe = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        ops.append(f"({safe}) Tj T*")
    ops.append("ET")
    stream = "\n".join(ops).encode("latin-1", "replace")
    return _pdf([
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ])


def make_scanned_pdf() -> bytes:
    pixels = b"\x80" * (8 * 8 * 3)
    draw = b"q 500 0 0 700 40 80 cm /Im1 Do Q"
    return _pdf([
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /XObject << /Im1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length %d >>\nstream\n" % len(draw) + draw + b"\nendstream",
        b"<< /Type /XObject /Subtype /Image /Width 8 /Height 8 /ColorSpace /DeviceRGB /BitsPerComponent 8 /Length %d >>\nstream\n" % len(pixels)
        + pixels + b"\nendstream",
    ])


def make_encrypted_pdf(lines) -> bytes:
    from pypdf import PdfReader, PdfWriter

    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(make_pdf(lines))))
    writer.encrypt(user_password="", owner_password="owner-secret", algorithm="AES-128")
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def upload(data: bytes, name: str) -> SimpleUploadedFile:
    return SimpleUploadedFile(name, data, content_type="application/octet-stream")


# ------------------------------------------------------------------ texts
ESSAY_A = [
    "Photosynthesis is the process by which green plants use sunlight to synthesise food from carbon dioxide and water.",
    "It takes place mainly in the leaves, inside chloroplasts that contain the green pigment chlorophyll.",
    "The light dependent reactions split water molecules, release oxygen and produce ATP and NADPH for the next stage.",
    "In the Calvin cycle the plant fixes carbon dioxide into sugars using the energy stored in ATP and NADPH.",
    "Factors such as light intensity, temperature and the concentration of carbon dioxide limit the rate of photosynthesis.",
    "Without photosynthesis there would be no oxygen in the atmosphere and no food for animals and human beings.",
]
ESSAY_A_REWORDED = [
    "Green plants make their own food from water and carbon dioxide using the energy of sunlight; this is called photosynthesis.",
    "Most of it happens in leaves, within chloroplasts, which hold chlorophyll, the pigment that makes plants green.",
    "During the reactions that need light, water is broken apart, oxygen is given off, and ATP and NADPH are made for later use.",
    "In the Calvin cycle, carbon dioxide is turned into sugar by the plant, powered by the energy kept in ATP and NADPH.",
    "How fast photosynthesis goes is limited by things like the brightness of light, the temperature and how much carbon dioxide is present.",
    "If photosynthesis did not exist, the air would have no oxygen and animals and people would have nothing to eat.",
]
ESSAY_B = [
    "The French Revolution began in 1789 and transformed the political landscape of Europe within a decade.",
    "Financial crisis, food shortages and resentment of aristocratic privilege drove ordinary citizens to revolt.",
    "The storming of the Bastille on 14 July became the enduring symbol of popular resistance to royal authority.",
    "The National Assembly abolished feudal dues and issued the Declaration of the Rights of Man and of the Citizen.",
    "Radical Jacobins later seized power, and the Reign of Terror executed thousands of suspected enemies of the republic.",
    "Napoleon Bonaparte eventually ended the revolutionary decade by taking power in a coup in November 1799.",
]
ESSAY_C = [
    "Machine learning systems learn patterns from examples instead of following rules written by a programmer.",
    "Supervised learning uses labelled data, such as photographs tagged with the names of the objects they show.",
    "A model is trained by adjusting its parameters to reduce the error between its predictions and the true labels.",
    "Overfitting happens when a model memorises the training data and then performs badly on new, unseen examples.",
    "Techniques such as cross validation, regularisation and larger datasets help a model generalise better.",
    "Today machine learning powers speech recognition, translation, recommendation engines and medical imaging tools.",
]
ESSAY_D = [
    "The water cycle describes how water moves continuously between the oceans, the atmosphere and the land.",
    "Heat from the sun evaporates water from seas and lakes, and plants release vapour through transpiration.",
    "As moist air rises it cools, and the vapour condenses into tiny droplets that gather to form clouds.",
    "When droplets grow heavy they fall as rain, snow or hail, a stage that geographers call precipitation.",
    "Rivers and groundwater carry the water back towards the sea, where the cycle begins once again.",
    "The cycle shapes weather and climate and supplies the fresh water that every living thing depends on.",
]
ESSAY_E = [
    "Mughal architecture blended Persian, Central Asian and Indian traditions into a distinctive imperial style.",
    "Akbar built Fatehpur Sikri with red sandstone palaces, courtyards and a grand congregational mosque.",
    "Shah Jahan commissioned the Taj Mahal in Agra as a mausoleum for his wife Mumtaz Mahal.",
    "Its white marble dome, symmetrical gardens and inlaid semi precious stones made it famous across the world.",
    "The Red Fort in Delhi served as the main residence of the emperors for nearly two centuries.",
    "Mughal buildings influenced later Rajput, colonial and even modern architecture throughout the subcontinent.",
]

# Practical: the same program written by two students; B renamed every variable and reformatted it.
CODE_A = """#include <stdio.h>
int is_prime(int number) {
    if (number < 2) return 0;
    for (int divisor = 2; divisor * divisor <= number; divisor++) {
        if (number % divisor == 0) return 0;
    }
    return 1;
}
int main() {
    int limit, count = 0, total = 0;
    scanf("%d", &limit);
    for (int value = 2; value <= limit; value++) {
        if (is_prime(value)) {
            count = count + 1;
            total = total + value;
            printf("%d is prime\\n", value);
        }
    }
    printf("count=%d sum=%d\\n", count, total);
    return 0;
}""".split("\n")
CODE_B_RENAMED = """#include<stdio.h>
// checks primality
int chk(int n){
  if(n<2) return 0;
  for(int d=2;d*d<=n;d++){ if(n%d==0) return 0; }
  return 1;
}
int main(){
  int lim,c=0,s=0;
  scanf("%d",&lim);
  for(int x=2;x<=lim;x++){
    if(chk(x)){
      c=c+1;
      s=s+x;
      printf("%d prime number found\\n",x);
    }
  }
  printf("primes=%d total=%d\\n",c,s);
  return 0;
}""".split("\n")
CODE_OTHER = """#include <stdio.h>
int main() {
    int rows;
    scanf("%d", &rows);
    for (int i = 1; i <= rows; i++) {
        for (int space = i; space < rows; space++) printf(" ");
        for (int star = 1; star <= 2 * i - 1; star++) printf("*");
        printf("\\n");
    }
    long long fact = 1;
    int k = rows;
    while (k > 1) { fact *= k; k--; }
    printf("factorial %lld\\n", fact);
    return 0;
}""".split("\n")
CODE_THIRD = """#include <stdio.h>
#include <string.h>
int main() {
    char word[100];
    scanf("%s", word);
    int length = strlen(word), palindrome = 1;
    for (int left = 0, right = length - 1; left < right; left++, right--) {
        if (word[left] != word[right]) { palindrome = 0; break; }
    }
    if (palindrome) printf("palindrome\\n"); else printf("not a palindrome\\n");
    int vowels = 0;
    for (int i = 0; i < length; i++) if (strchr("aeiouAEIOU", word[i])) vowels++;
    printf("vowels %d\\n", vowels);
    return 0;
}""".split("\n")
# A helper everybody writes the same way (expected/common code).
CODE_COMMON = """void swap(int *first, int *second) {
    int temporary = *first;
    *first = *second;
    *second = temporary;
}
void bubble_sort(int values[], int size) {
    for (int pass = 0; pass < size - 1; pass++)
        for (int j = 0; j < size - pass - 1; j++)
            if (values[j] > values[j + 1]) swap(&values[j], &values[j + 1]);
}""".split("\n")


def model_or_skip(testcase):
    """Reworded-copy tests need the ONNX model; CI fetches it and sets UPLOADDESK_REQUIRE_MODEL=1."""
    if embeddings.model_available():
        return
    if os.getenv("UPLOADDESK_REQUIRE_MODEL") == "1":
        raise AssertionError(f"Embedding model missing in {settings.UPLOADDESK_MODEL_DIR}: run manage.py uploaddesk_fetch_model")
    raise unittest.SkipTest("embedding model not downloaded (manage.py uploaddesk_fetch_model)")


@override_settings(UPLOADDESK_HOSTS=[], AXONDESK_INTEGRITY_TOKEN="")
class UploadDeskTestCase(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._media = tempfile.mkdtemp(prefix="uploaddesk-test-")
        cls._media_override = override_settings(MEDIA_ROOT=cls._media)
        cls._media_override.enable()

    @classmethod
    def tearDownClass(cls):
        cls._media_override.disable()
        shutil.rmtree(cls._media, ignore_errors=True)
        super().tearDownClass()

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        embeddings.reset_engine()
        self.college = College.objects.create(name="Alpha College")
        self.admin = User.objects.create_user("alpha_admin", password=TEST_PASSWORD, college=self.college, role=Role.ADMIN)
        self.faculty = User.objects.create_user("alpha_fac", password=TEST_PASSWORD, college=self.college, role=Role.FACULTY)
        self.group = ClassGroup.objects.create(college=self.college, name="CS-A")
        self.students = [
            Student.objects.create(college=self.college, roll_no=f"R{i:03d}", name=f"Student {i}", class_group=self.group, student_id=f"SID{i}")
            for i in range(1, 9)
        ]

    def tearDown(self):
        embeddings.reset_engine()

    def make_assignment(self, **kw) -> Assignment:
        now = timezone.now()
        defaults = dict(
            college=self.college, created_by=self.faculty, title="Biology essay", opens_at=now - timedelta(hours=1),
            closes_at=now + timedelta(hours=2), status=Assignment.Status.PUBLISHED, code="ACDEFG",
        )
        defaults.update(kw)
        a = Assignment.objects.create(**defaults)
        a.classes.add(self.group)
        return a
