from django import forms
from django.core.exceptions import ValidationError

from academics.models import ClassGroup, Subject
from exams import permissions
from exams.forms import DateTimeLocalInput

from .models import Assignment, Match

PERCENT = {"min": 1, "max": 100, "inputmode": "numeric"}


class AssignmentForm(forms.ModelForm):
    class Meta:
        model = Assignment
        fields = [
            "title", "kind", "subject", "classes", "instructions", "opens_at", "closes_at",
            "accept_docx", "accept_pdf", "allow_resubmission", "contains_code",
            "exact_threshold", "reworded_threshold", "passage_similarity", "code_threshold", "common_share",
            "compare_earlier_batches", "check_axondesk", "refuse_examdesk_cheaters",
        ]
        widgets = {
            "title": forms.TextInput(attrs={"autocomplete": "off"}),
            "classes": forms.CheckboxSelectMultiple,
            "instructions": forms.Textarea(attrs={"rows": 5}),
            "opens_at": DateTimeLocalInput(),
            "closes_at": DateTimeLocalInput(),
            "exact_threshold": forms.NumberInput(attrs=PERCENT),
            "reworded_threshold": forms.NumberInput(attrs=PERCENT),
            "passage_similarity": forms.NumberInput(attrs={"min": 50, "max": 99, "inputmode": "numeric"}),
            "code_threshold": forms.NumberInput(attrs=PERCENT),
            "common_share": forms.NumberInput(attrs={"min": 10, "max": 100, "inputmode": "numeric"}),
        }
        labels = {"opens_at": "Opens at (IST)", "closes_at": "Closes at (IST)", "kind": "Type"}
        help_texts = {
            "instructions": "Shown to students above the upload form.",
            "subject": "Optional. Needed to compare with earlier batches.",
        }

    def __init__(self, *args, college=None, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.college, self.user = college, user
        self.fields["classes"].queryset = (
            permissions.permitted_classes(user, college).order_by("name").distinct() if user else ClassGroup.objects.filter(college=college)
        )
        self.fields["subject"].queryset = (
            permissions.permitted_subjects(user, college).order_by("name").distinct() if user else Subject.objects.filter(college=college)
        )
        self.fields["subject"].required = False
        self.fields["subject"].empty_label = "No subject"
        for name in ("opens_at", "closes_at"):
            self.fields[name].input_formats = ["%Y-%m-%dT%H:%M"]

    def clean(self):
        data = super().clean()
        if data.get("opens_at") and data.get("closes_at") and data["closes_at"] <= data["opens_at"]:
            raise ValidationError("Submissions must close after they open.")
        if not (data.get("accept_docx") or data.get("accept_pdf")):
            raise ValidationError("Accept at least one file type (Word or PDF).")
        for name, lo, hi in (("exact_threshold", 1, 100), ("reworded_threshold", 1, 100), ("passage_similarity", 50, 99),
                             ("code_threshold", 1, 100), ("common_share", 10, 100)):
            v = data.get(name)
            if v is not None and not lo <= v <= hi:
                self.add_error(name, f"Between {lo} and {hi}.")
        if data.get("compare_earlier_batches") and not data.get("subject"):
            self.add_error("compare_earlier_batches", "Choose a subject to compare with earlier batches of it.")
        if self.user is not None and data.get("classes") is not None and not permissions.scope_allowed(
            self.user, permissions.CREATE, subject=data.get("subject"), classes=list(data["classes"])
        ):
            raise ValidationError("You do not have permission for this subject or these classes. Ask your college admin.")
        return data


class TemplateForm(forms.Form):
    file = forms.FileField(label="Starter or template file", help_text="Word (.docx) or PDF. Its content is never counted as copying.")


class SignInForm(forms.Form):
    code = forms.CharField(label="Submission code", max_length=16)
    roll_no = forms.CharField(label="Roll number", max_length=40)
    student_id = forms.CharField(label="Student ID", max_length=60, required=False)


class ReviewForm(forms.Form):
    review = forms.ChoiceField(choices=Match.Review.choices)
    note = forms.CharField(max_length=500, required=False)
