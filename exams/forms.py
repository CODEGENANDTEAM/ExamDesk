from django import forms
from django.core.exceptions import ValidationError

from academics.models import ClassGroup, Topic

from .models import ALLOWED_QUESTION_COUNTS, Exam


class DateTimeLocalInput(forms.DateTimeInput):
    input_type = "datetime-local"

    def __init__(self, **kwargs):
        super().__init__(format="%Y-%m-%dT%H:%M", **kwargs)


class ExamForm(forms.ModelForm):
    class Meta:
        model = Exam
        fields = ["title", "classes", "topics", "num_questions", "duration_minutes", "starts_at", "ends_at"]
        widgets = {
            "classes": forms.CheckboxSelectMultiple,
            "topics": forms.CheckboxSelectMultiple,
            "starts_at": DateTimeLocalInput(),
            "ends_at": DateTimeLocalInput(),
            "title": forms.TextInput(attrs={"autocomplete": "off"}),
            "num_questions": forms.NumberInput(attrs={"min": 1, "list": "question-counts", "inputmode": "numeric"}),
            "duration_minutes": forms.NumberInput(attrs={"min": 1, "max": 600, "inputmode": "numeric"}),
        }
        labels = {
            "num_questions": "Questions per student",
            "duration_minutes": "Duration (minutes)",
            "starts_at": "Opens at (IST)",
            "ends_at": "Closes at (IST)",
        }
        help_texts = {"num_questions": "Usually " + ", ".join(map(str, ALLOWED_QUESTION_COUNTS)) + "; any number up to the pool size."}

    def __init__(self, *args, college=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.college = college
        self.fields["classes"].queryset = ClassGroup.objects.filter(college=college)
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
        duration = data.get("duration_minutes")
        if duration is not None and not 1 <= duration <= 600:
            raise ValidationError("Duration must be 1 to 600 minutes.")
        if n and self.college is not None:
            from academics.models import Question

            pool = Question.objects.filter(college=self.college, is_active=True)
            topics = data.get("topics")
            if topics:
                pool = pool.filter(topics__in=topics)
            size = pool.distinct().count()
            if n > size:
                self.add_error("num_questions", f"Only {size} questions match the selected topics.")
        return data
