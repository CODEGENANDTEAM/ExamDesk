"""CSV / XLSX / Google Sheets import for students and questions.

Everything is parsed into plain rows with per-row errors first (the preview);
nothing is written until commit_*() is called with the previewed rows.
"""
from __future__ import annotations

import csv
import io
import re
from urllib.parse import parse_qs, urlparse

import requests
from django.conf import settings
from django.db import transaction

from .models import MAX_OPTIONS, MIN_OPTIONS, ClassGroup, Option, Question, Student, Subject, Topic


class ImportProblem(Exception):
    pass


def _norm_header(value) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(value or "").strip().lower()).strip("_")


STUDENT_ALIASES = {
    "roll_no": {"roll_no", "roll", "rollno", "roll_number", "roll_num"},
    "name": {"name", "student_name", "full_name"},
    "class": {"class", "batch", "class_batch", "class_or_batch", "section", "class_name"},
    "student_id": {"student_id", "studentid", "college_id", "id_no", "enrollment_no", "enrolment_no"},
}

QUESTION_ALIASES = {
    "text": {"question", "text", "question_text"},
    "correct": {"correct", "answer", "correct_option", "correct_answer"},
    "topics": {"topics", "topic", "tags", "tag"},
    "subject": {"subject", "subject_code", "course", "course_code"},
}
OPTION_LETTERS = "abcdef"


def _option_key(header: str) -> int | None:
    m = re.fullmatch(r"(?:option_?)?([a-f])", header) or re.fullmatch(r"option_?([1-6])", header)
    if not m:
        return None
    token = m.group(1)
    return OPTION_LETTERS.index(token) if token in OPTION_LETTERS else int(token) - 1


# ------------------------------------------------------------------ reading
def _cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).strip()


def read_table(data: bytes, filename: str) -> list[list[str]]:
    if len(data) > settings.IMPORT_MAX_BYTES:
        raise ImportProblem("The file is larger than 2 MB.")
    name = (filename or "").lower()
    if name.endswith(".xlsx"):
        return _read_xlsx(data)
    if name.endswith(".csv") or name.endswith(".txt") or not name:
        return _read_csv(data)
    raise ImportProblem("Upload a .csv or .xlsx file.")


def _read_csv(data: bytes) -> list[list[str]]:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252", errors="replace")
    rows = [[_cell(c) for c in row] for row in csv.reader(io.StringIO(text))]
    return _limit(rows)


def _read_xlsx(data: bytes) -> list[list[str]]:
    from openpyxl import load_workbook

    try:
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:  # openpyxl raises many types for corrupt files
        raise ImportProblem("Could not read the Excel file.") from exc
    ws = wb.worksheets[0]
    rows = []
    for row in ws.iter_rows(values_only=True):
        rows.append([_cell(c) for c in row])
        if len(rows) > settings.IMPORT_MAX_ROWS + 1:
            break
    wb.close()
    return _limit(rows)


def _limit(rows: list[list[str]]) -> list[list[str]]:
    rows = [r for r in rows if any(c for c in r)]
    if len(rows) > settings.IMPORT_MAX_ROWS + 1:
        raise ImportProblem(f"At most {settings.IMPORT_MAX_ROWS} rows per import.")
    if not rows:
        raise ImportProblem("The sheet is empty.")
    return rows


# ------------------------------------------------------------------ Google Sheets
SHEET_PATH = re.compile(r"^/spreadsheets/d/([A-Za-z0-9_-]{20,})")


def google_sheet_csv_url(url: str) -> str:
    """Turn a Google Sheets share link into its CSV export URL (docs.google.com only)."""
    parsed = urlparse((url or "").strip())
    if parsed.scheme != "https" or parsed.hostname != "docs.google.com" or parsed.port not in (None, 443):
        raise ImportProblem("Paste a Google Sheets link that starts with https://docs.google.com/spreadsheets/")
    m = SHEET_PATH.match(parsed.path)
    if not m:
        raise ImportProblem("That is not a Google Sheets link.")
    gid = None
    for source in (parsed.query, parsed.fragment):
        values = parse_qs(source).get("gid")
        if values and values[0].isdigit():
            gid = values[0]
            break
    export = f"https://docs.google.com/spreadsheets/d/{m.group(1)}/export?format=csv"
    if gid:
        export += f"&gid={gid}"
    return export


def _allowed_fetch_host(host: str | None) -> bool:
    # Google answers the export with a redirect to a googleusercontent.com host.
    return host == "docs.google.com" or bool(host and host.endswith(".googleusercontent.com"))


def fetch_google_sheet(url: str, *, timeout: float = 10.0) -> bytes:
    target = google_sheet_csv_url(url)
    for _ in range(4):
        parsed = urlparse(target)
        if parsed.scheme != "https" or not _allowed_fetch_host(parsed.hostname):
            raise ImportProblem("Google redirected to an unexpected address; import refused.")
        try:
            response = requests.get(target, timeout=timeout, stream=True, allow_redirects=False, headers={"User-Agent": "ExamDesk-import"})
        except requests.RequestException as exc:
            raise ImportProblem("Could not reach Google Sheets. Try again, or download the sheet as CSV.") from exc
        if response.status_code in (301, 302, 303, 307, 308):
            target = response.headers.get("Location", "")
            response.close()
            continue
        if response.status_code in (401, 403, 404) or "accounts.google.com" in response.headers.get("Location", ""):
            raise ImportProblem("The sheet is not public. Share it as 'Anyone with the link can view'.")
        if response.status_code != 200:
            raise ImportProblem(f"Google Sheets answered with HTTP {response.status_code}.")
        ctype = response.headers.get("Content-Type", "")
        if "text/html" in ctype:
            raise ImportProblem("The sheet is not public. Share it as 'Anyone with the link can view'.")
        chunks, size = [], 0
        for chunk in response.iter_content(65536):
            size += len(chunk)
            if size > settings.IMPORT_MAX_BYTES:
                response.close()
                raise ImportProblem("The sheet is larger than 2 MB.")
            chunks.append(chunk)
        return b"".join(chunks)
    raise ImportProblem("Too many redirects from Google Sheets.")


# ------------------------------------------------------------------ students
def parse_students(rows: list[list[str]], college) -> list[dict]:
    header = [_norm_header(h) for h in rows[0]]
    index = {}
    for field, aliases in STUDENT_ALIASES.items():
        for i, h in enumerate(header):
            if h in aliases and field not in index:
                index[field] = i
    missing = [f for f in ("roll_no", "name") if f not in index]
    if missing:
        raise ImportProblem("Missing required column(s): " + ", ".join(missing) + ". The first row must be the header.")
    existing = {s.roll_no.lower(): s for s in Student.objects.filter(college=college)}
    seen = set()
    out = []
    for n, raw in enumerate(rows[1:], start=2):
        def get(field):
            i = index.get(field)
            return raw[i].strip() if i is not None and i < len(raw) else ""

        item = {
            "row": n,
            "roll_no": get("roll_no")[:40],
            "name": get("name")[:200],
            "class": get("class")[:120],
            "student_id": get("student_id")[:60],
            "errors": [],
        }
        if not item["roll_no"]:
            item["errors"].append("roll_no is empty")
        elif not re.fullmatch(r"[A-Za-z0-9/_.\-]+", item["roll_no"]):
            item["errors"].append("roll_no has invalid characters")
        if not item["name"]:
            item["errors"].append("name is empty")
        key = item["roll_no"].lower()
        if key and key in seen:
            item["errors"].append("duplicate roll_no in this file")
        seen.add(key)
        item["action"] = "update" if key in existing else "create"
        out.append(item)
    return out


@transaction.atomic
def commit_students(college, parsed: list[dict]) -> dict:
    classes = {c.name.lower(): c for c in ClassGroup.objects.filter(college=college)}
    created = updated = skipped = 0
    for item in parsed:
        if item.get("errors"):
            skipped += 1
            continue
        group = None
        if item["class"]:
            group = classes.get(item["class"].lower())
            if group is None:
                group = ClassGroup.objects.create(college=college, name=item["class"])
                classes[group.name.lower()] = group
        student = Student.objects.filter(college=college, roll_no__iexact=item["roll_no"]).first()
        if student is None:
            Student.objects.create(college=college, roll_no=item["roll_no"], name=item["name"], class_group=group, student_id=item["student_id"])
            created += 1
        else:
            student.name = item["name"]
            if group is not None:
                student.class_group = group
            if item["student_id"]:
                student.student_id = item["student_id"]
            student.is_active = True
            student.save()
            updated += 1
    return {"created": created, "updated": updated, "skipped": skipped}


# ------------------------------------------------------------------ questions
def parse_questions(rows: list[list[str]], college) -> list[dict]:
    header = [_norm_header(h) for h in rows[0]]
    index, option_cols = {}, {}
    for i, h in enumerate(header):
        for field, aliases in QUESTION_ALIASES.items():
            if h in aliases and field not in index:
                index[field] = i
        k = _option_key(h)
        if k is not None and k not in option_cols:
            option_cols[k] = i
    if "text" not in index or "correct" not in index or len(option_cols) < MIN_OPTIONS:
        raise ImportProblem("Columns needed: question, option_a … option_d (up to option_f), correct, and optionally topics and subject.")
    subjects = {}
    for subj in Subject.objects.filter(college=college):
        subjects[subj.name.lower()] = subj
        if subj.code:
            subjects[subj.code.lower()] = subj
    out = []
    for n, raw in enumerate(rows[1:], start=2):
        def cell(i):
            return raw[i].strip() if i is not None and i < len(raw) else ""

        options = [cell(option_cols[k]) for k in sorted(option_cols)]
        options = [o[:1000] for o in options if o]
        correct_raw = cell(index["correct"])
        item = {
            "row": n,
            "text": cell(index["text"])[:5000],
            "options": options,
            "correct": None,
            "topics": [t.strip()[:80] for t in re.split(r"[;,|]", cell(index.get("topics"))) if t.strip()],
            "subject": None,
            "subject_name": cell(index.get("subject"))[:160],
            "errors": [],
        }
        if item["subject_name"]:
            subj = subjects.get(item["subject_name"].lower())
            if subj is None:
                item["errors"].append(f"unknown subject '{item['subject_name']}' (add it under Subjects first)")
            else:
                item["subject"] = subj.pk
                item["subject_name"] = str(subj)
        if not item["text"]:
            item["errors"].append("question text is empty")
        if not MIN_OPTIONS <= len(options) <= MAX_OPTIONS:
            item["errors"].append(f"needs {MIN_OPTIONS} to {MAX_OPTIONS} options (found {len(options)})")
        if len(set(o.lower() for o in options)) != len(options):
            item["errors"].append("two options are identical")
        c = correct_raw.strip().lower()
        if len(c) == 1 and c in OPTION_LETTERS:
            item["correct"] = OPTION_LETTERS.index(c)
        elif c.isdigit():
            item["correct"] = int(c) - 1
        else:
            matches = [i for i, o in enumerate(options) if o.lower() == c]
            item["correct"] = matches[0] if len(matches) == 1 else None
        if item["correct"] is None or not 0 <= item["correct"] < len(options):
            item["errors"].append("correct must be A-F, 1-6 or the exact text of one option")
            item["correct"] = None
        out.append(item)
    return out


@transaction.atomic
def commit_questions(college, user, parsed: list[dict]) -> dict:
    topics = {t.name.lower(): t for t in Topic.objects.filter(college=college)}
    created = skipped = 0
    for item in parsed:
        if item.get("errors"):
            skipped += 1
            continue
        subject_id = item.get("subject")
        if subject_id and not Subject.objects.filter(pk=subject_id, college=college).exists():
            subject_id = None
        q = Question.objects.create(college=college, created_by=user, text=item["text"], subject_id=subject_id)
        Option.objects.bulk_create(
            Option(question=q, text=text, is_correct=(i == item["correct"]), position=i) for i, text in enumerate(item["options"])
        )
        for name in item["topics"]:
            topic = topics.get(name.lower())
            if topic is None:
                topic = Topic.objects.create(college=college, name=name)
                topics[name.lower()] = topic
            q.topics.add(topic)
        created += 1
    return {"created": created, "skipped": skipped}
