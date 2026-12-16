from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from accounts.utils import audit, college_admin_required, staff_required

from . import imports
from .forms import ClassForm, DepartmentForm, ImportForm, QuestionForm, StudentForm, SubjectForm
from .models import ClassGroup, Department, Option, Question, Student, Subject, Topic


# ------------------------------------------------------------------ departments and subjects
def _catalogue_list(request, *, model, form_class, kind, template, annotate):
    items = model.objects.filter(college=request.college).annotate(**annotate)
    if model is Subject:
        items = items.select_related("department")
    q = (request.GET.get("q") or "").strip()[:80]
    if q:
        items = items.filter(Q(name__icontains=q) | Q(code__icontains=q))
    form = form_class(request.POST or None, college=request.college)
    if request.method == "POST" and form.is_valid():
        obj = form.save(commit=False)
        obj.college = request.college
        obj.save()
        audit(request, f"{kind}.create", target=obj.name)
        messages.success(request, f"{obj.name} added.")
        return redirect(f"{kind}_list")
    return render(request, template, {"items": items, "form": form, "q": q})


def _catalogue_edit(request, pk, *, model, form_class, kind, template, delete_note):
    obj = get_object_or_404(model, pk=pk, college=request.college)
    form = form_class(request.POST or None, instance=obj, college=request.college)
    if request.method == "POST":
        if request.POST.get("delete") == "1":
            audit(request, f"{kind}.delete", target=obj.name)
            obj.delete()
            messages.success(request, f"{obj.name} deleted. {delete_note}")
            return redirect(f"{kind}_list")
        if form.is_valid():
            form.save()
            audit(request, f"{kind}.update", target=obj.name)
            messages.success(request, f"{obj.name} saved.")
            return redirect(f"{kind}_list")
    return render(request, template, {
        "form": form, "obj": obj, "delete_note": delete_note,
        "back": reverse(f"{kind}_list"), "kind_label": "Departments" if model is Department else "Subjects",
    })


@college_admin_required
def department_list(request):
    return _catalogue_list(
        request, model=Department, form_class=DepartmentForm, kind="department", template="academics/department_list.html",
        annotate={"n_subjects": Count("subjects", distinct=True), "n_classes": Count("classes", distinct=True)},
    )


@college_admin_required
def department_edit(request, pk):
    return _catalogue_edit(
        request, pk, model=Department, form_class=DepartmentForm, kind="department", template="academics/catalogue_edit.html",
        delete_note="Its subjects and classes are kept, without a department.",
    )


@college_admin_required
def subject_list(request):
    return _catalogue_list(
        request, model=Subject, form_class=SubjectForm, kind="subject", template="academics/subject_list.html",
        annotate={"n_questions": Count("questions", filter=Q(questions__is_active=True), distinct=True), "n_exams": Count("exams", distinct=True)},
    )


@college_admin_required
def subject_edit(request, pk):
    return _catalogue_edit(
        request, pk, model=Subject, form_class=SubjectForm, kind="subject", template="academics/catalogue_edit.html",
        delete_note="Its questions and exams are kept, without a subject.",
    )


# ------------------------------------------------------------------ classes
@college_admin_required
def class_list(request):
    classes = ClassGroup.objects.filter(college=request.college).select_related("department").annotate(n=Count("students"))
    form = ClassForm(request.POST or None, college=request.college)
    if request.method == "POST" and form.is_valid():
        group = form.save(commit=False)
        group.college = request.college
        group.save()
        audit(request, "class.create", target=group.name)
        messages.success(request, f"Class {group.name} added.")
        return redirect("class_list")
    return render(request, "academics/class_list.html", {"classes": classes, "form": form})


@college_admin_required
def class_edit(request, pk):
    group = get_object_or_404(ClassGroup, pk=pk, college=request.college)
    form = ClassForm(request.POST or None, instance=group, college=request.college)
    if request.method == "POST":
        if request.POST.get("delete") == "1":
            audit(request, "class.delete", target=group.name)
            group.delete()
            messages.success(request, "Class deleted. Its students are kept, without a class.")
            return redirect("class_list")
        if form.is_valid():
            form.save()
            audit(request, "class.update", target=group.name)
            return redirect("class_list")
    return render(request, "academics/class_edit.html", {"form": form, "group": group})


# ------------------------------------------------------------------ students
@college_admin_required
def student_list(request):
    students = Student.objects.filter(college=request.college).select_related("class_group")
    classes = ClassGroup.objects.filter(college=request.college)
    selected = request.GET.get("class")
    if selected and selected.isdigit():
        students = students.filter(class_group_id=int(selected))
    q = (request.GET.get("q") or "").strip()[:80]
    if q:
        students = students.filter(Q(roll_no__icontains=q) | Q(name__icontains=q))
    state = request.GET.get("state") or ""
    if state == "active":
        students = students.filter(is_active=True)
    elif state == "inactive":
        students = students.filter(is_active=False)
    page = Paginator(students, 100).get_page(request.GET.get("page"))
    query = request.GET.copy()
    query.pop("page", None)
    return render(request, "academics/student_list.html", {"page": page, "classes": classes, "selected": selected, "q": q, "state": state, "qs": query.urlencode()})


@college_admin_required
def student_edit(request, pk=None):
    student = get_object_or_404(Student, pk=pk, college=request.college) if pk else None
    form = StudentForm(request.POST or None, instance=student, college=request.college)
    if request.method == "POST" and form.is_valid():
        obj = form.save(commit=False)
        obj.college = request.college
        obj.save()
        audit(request, "student.update" if pk else "student.create", target=obj.roll_no)
        messages.success(request, f"Saved {obj.roll_no}.")
        return redirect("student_list")
    return render(request, "academics/student_edit.html", {"form": form, "student": student})


def _load_rows(request, form):
    if form.cleaned_data.get("file"):
        upload = form.cleaned_data["file"]
        if upload.size > 2 * 1024 * 1024:
            raise imports.ImportProblem("The file is larger than 2 MB.")
        return imports.read_table(upload.read(), upload.name), upload.name
    url = form.cleaned_data["sheet_url"]
    data = imports.fetch_google_sheet(url)
    return imports.read_table(data, "sheet.csv"), "Google Sheet"


def _import_view(request, *, kind, template, parse, commit, redirect_to):
    session_key = f"import:{kind}"
    form = ImportForm(request.POST or None, request.FILES or None)
    preview = None
    if request.method == "POST" and request.POST.get("action") == "commit":
        parsed = request.session.pop(session_key, None)
        if not parsed:
            messages.error(request, "The preview expired. Upload the file again.")
            return redirect(redirect_to)
        result = commit(parsed["rows"])
        audit(request, f"{kind}.import", target=parsed["source"], **result)
        messages.success(request, ", ".join(f"{v} {k}" for k, v in result.items()))
        return redirect(redirect_to)
    if request.method == "POST" and form.is_valid():
        try:
            rows, source = _load_rows(request, form)
            parsed = parse(rows)
        except imports.ImportProblem as exc:
            form.add_error(None, str(exc))
        else:
            request.session[session_key] = {"rows": parsed, "source": source}
            preview = {
                "rows": parsed,
                "source": source,
                "valid": sum(1 for r in parsed if not r["errors"]),
                "invalid": sum(1 for r in parsed if r["errors"]),
            }
    return render(request, template, {"form": form, "preview": preview})


@college_admin_required
def student_import(request):
    college = request.college
    return _import_view(
        request,
        kind="students",
        template="academics/student_import.html",
        parse=lambda rows: imports.parse_students(rows, college),
        commit=lambda rows: imports.commit_students(college, rows),
        redirect_to="student_list",
    )


# ------------------------------------------------------------------ questions
@staff_required
def question_list(request):
    questions = Question.objects.filter(college=request.college, is_active=True).select_related("subject").prefetch_related("topics", "options")
    topics = Topic.objects.filter(college=request.college).annotate(n=Count("questions", filter=Q(questions__is_active=True)))
    subjects = Subject.objects.filter(college=request.college)
    selected = request.GET.get("topic")
    if selected and selected.isdigit():
        questions = questions.filter(topics__id=int(selected))
    subject = request.GET.get("subject") or ""
    if subject.isdigit():
        questions = questions.filter(subject_id=int(subject))
    elif subject == "none":
        questions = questions.filter(subject__isnull=True)
    q = (request.GET.get("q") or "").strip()[:100]
    if q:
        questions = questions.filter(Q(text__icontains=q) | Q(options__text__icontains=q)).distinct()
    page = Paginator(questions, 50).get_page(request.GET.get("page"))
    query = request.GET.copy()
    query.pop("page", None)
    return render(
        request, "academics/question_list.html",
        {"page": page, "topics": topics, "subjects": subjects, "selected": selected, "subject": subject, "q": q, "qs": query.urlencode()},
    )


def _save_question(request, form, question=None):
    d = form.cleaned_data
    with transaction.atomic():
        if question is None:
            question = Question.objects.create(college=request.college, created_by=request.user, text=d["text"], subject=d.get("subject"))
        else:
            question.text = d["text"]
            question.subject = d.get("subject")
            question.save(update_fields=["text", "subject"])
            question.options.all().delete()
        for pos, (i, text) in enumerate(d["options"]):
            Option.objects.create(question=question, text=text, is_correct=(i == d["correct"]), position=pos)
        topics = list(d["topics"])
        for name in [n.strip()[:80] for n in d["new_topics"].split(",") if n.strip()]:
            topic, _ = Topic.objects.get_or_create(college=request.college, name=name)
            topics.append(topic)
        question.topics.set(topics)
    return question


@staff_required
def question_edit(request, pk=None):
    question = get_object_or_404(Question, pk=pk, college=request.college, is_active=True) if pk else None
    if question is not None and request.method != "POST":
        initial = {"text": question.text, "topics": question.topics.all(), "subject": question.subject_id}
        for i, opt in enumerate(question.options.all(), start=1):
            initial[f"option_{i}"] = opt.text
            if opt.is_correct:
                initial["correct"] = i
        form = QuestionForm(initial=initial, college=request.college)
    else:
        form = QuestionForm(request.POST or None, college=request.college)
    if request.method == "POST" and form.is_valid():
        if question is not None and _question_in_use(question):
            # Attempts reference the old options; keep them and save a new version.
            question.is_active = False
            question.save(update_fields=["is_active"])
            question = None
        saved = _save_question(request, form, question)
        audit(request, "question.update" if pk else "question.create", target=f"question {saved.pk}")
        messages.success(request, "Question saved.")
        return redirect("question_list")
    return render(request, "academics/question_edit.html", {"form": form, "question": question})


def _question_in_use(question) -> bool:
    from exams.models import AttemptQuestion

    return AttemptQuestion.objects.filter(question=question).exists()


@staff_required
@require_POST
def question_delete(request, pk):
    question = get_object_or_404(Question, pk=pk, college=request.college)
    question.is_active = False
    question.save(update_fields=["is_active"])
    audit(request, "question.delete", target=f"question {question.pk}")
    messages.success(request, "Question removed from the bank.")
    return redirect("question_list")


@staff_required
def question_import(request):
    college, user = request.college, request.user
    return _import_view(
        request,
        kind="questions",
        template="academics/question_import.html",
        parse=lambda rows: imports.parse_questions(rows, college),
        commit=lambda rows: imports.commit_questions(college, user, rows),
        redirect_to="question_list",
    )
