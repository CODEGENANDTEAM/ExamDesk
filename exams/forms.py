from django import forms
from django.core.exceptions import ValidationError

from academics.models import ClassGroup, Subject, Topic

from . import permissions
from .models import ALLOWED_QUESTION_COUNTS, Exam


class DateTimeLocalInput(forms.DateTimeInput):
    input_type = "datetime-local"

    def __init__(self, **kwargs):
        super().__init__(format="%Y-%m-%dT%H:%M", **kwargs)


class ExamForm(forms.ModelForm):
    class Meta:
        model = Exam
        fields = [
            "title", "subject", "classes", "topics", "num_questions", "marks_per_question", "duration_minutes", "starts_at", "ends_at",
            "mobile_proctored", "mobile_any_network", "snapshot_retention_days",
        ]
        widgets = {
            "classes": forms.CheckboxSelectMultiple,
            "topics": forms.CheckboxSelectMultiple,
            "starts_at": DateTimeLocalInput(),
            "ends_at": DateTimeLocalInput(),
            "title": forms.TextInput(attrs={"autocomplete": "off"}),
            "num_questions": forms.NumberInput(attrs={"min": 1, "list": "question-counts", "inputmode": "numeric", "data-marks-n": ""}),
            "marks_per_question": forms.NumberInput(attrs={"min": 1, "max": 10, "inputmode": "numeric", "data-marks-each": ""}),
            "duration_minutes": forms.NumberInput(attrs={"min": 1, "max": 600, "inputmode": "numeric"}),
            "mobile_proctored": forms.CheckboxInput(attrs={"class": "switch", "data-mobile-toggle": ""}),
            "mobile_any_network": forms.CheckboxInput(attrs={"class": "switch"}),
        }
        labels = {
            "num_questions": "Questions per student",
            "marks_per_question": "Marks per question",
            "duration_minutes": "Duration (minutes)",
            "starts_at": "Opens at (IST)",
            "ends_at": "Closes at (IST)",
        }
        help_texts = {
            "num_questions": "Total marks are questions × marks per question: usually " + ", ".join(map(str, ALLOWED_QUESTION_COUNTS)) + " at 1 mark each. Any number up to the pool size.",
            "marks_per_question": "1 mark per MCQ by default.",
            "subject": "Optional. Draws only from questions of this subject when set.",
        }

    def __init__(self, *args, college=None, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.college = college
        self.user = user
        self.fields["classes"].queryset = permissions.permitted_classes(user, college).order_by("name").distinct() if user else ClassGroup.objects.filter(college=college)
        self.fields["subject"].queryset = permissions.permitted_subjects(user, college).order_by("name").distinct() if user else Subject.objects.filter(college=college)
        self.fields["subject"].required = False
        self.fields["subject"].empty_label = "No subject (whole bank)"
        self.fields["marks_per_question"].required = False
        self.fields["marks_per_question"].initial = 1
        # Older forms (and API clients) post no retention: keep the model default.
        self.fields["snapshot_retention_days"].required = False
        self.fields["topics"].queryset = Topic.objects.filter(college=college)
        self.fields["starts_at"].input_formats = ["%Y-%m-%dT%H:%M"]
        self.fields["ends_at"].input_formats = ["%Y-%m-%dT%H:%M"]

    def clean(self):
        data = super().clean()
        start, end = data.get("starts_at"), data.get("ends_at")
        if start and end and end <= start:
            raise ValidationError("The exam must close after it opens.")
        n = data.get("num_questions")
        if n is not None and n < 1:
            raise ValidationError("At least one question.")
        mpq = data.get("marks_per_question")
        if mpq is None:
            data["marks_per_question"] = mpq = 1
        if mpq is not None and not 1 <= mpq <= 10:
            self.add_error("marks_per_question", "1 to 10 marks per question.")
        if not data.get("snapshot_retention_days"):
            data["snapshot_retention_days"] = Exam._meta.get_field("snapshot_retention_days").default
        duration = data.get("duration_minutes")
        if duration is not None and not 1 <= duration <= 600:
            raise ValidationError("Duration must be 1 to 600 minutes.")
        if n and self.college is not None:
            from academics.models import Question

            pool = Question.objects.filter(college=self.college, is_active=True)
            if data.get("subject"):
                pool = pool.filter(subject=data["subject"])
            topics = data.get("topics")
            if topics:
                pool = pool.filter(topics__in=topics)
            size = pool.distinct().count()
            if n > size:
                self.add_error("num_questions", f"Only {size} questions match the selected subject and topics.")
        if self.user is not None and data.get("classes") is not None and not permissions.scope_allowed(
            self.user, permissions.CREATE, subject=data.get("subject"), classes=list(data["classes"])
        ):
            raise ValidationError("You do not have permission to create exams for this subject or these classes. Ask your college admin.")
        return data
