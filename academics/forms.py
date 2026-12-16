import re

from django import forms
from django.core.exceptions import ValidationError

from .models import MAX_OPTIONS, MIN_OPTIONS, ClassGroup, Department, Student, Subject, Topic


class _CollegeUniqueName:
    """Case-insensitive unique name within the college."""

    model = None
    taken_message = "That name exists."

    def clean_name(self):
        name = " ".join(self.cleaned_data["name"].split())
        if not name:
            raise ValidationError("Enter a name.")
        qs = self._meta.model.objects.filter(college=self.college, name__iexact=name)
        if self.instance.pk:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise ValidationError(self.taken_message)
        return name


class DepartmentForm(_CollegeUniqueName, forms.ModelForm):
    taken_message = "A department with that name exists."

    class Meta:
        model = Department
        fields = ["name", "code"]
        widgets = {"name": forms.TextInput(attrs={"autocomplete": "off", "placeholder": "Computer Science"}),
                   "code": forms.TextInput(attrs={"autocomplete": "off", "placeholder": "CS"})}

    def __init__(self, *args, college=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.college = college

    def clean_code(self):
        return self.cleaned_data["code"].strip().upper()


class SubjectForm(_CollegeUniqueName, forms.ModelForm):
    taken_message = "A subject with that name exists."

    class Meta:
        model = Subject
        fields = ["name", "code", "department"]
        widgets = {"name": forms.TextInput(attrs={"autocomplete": "off", "placeholder": "Database Management Systems"}),
                   "code": forms.TextInput(attrs={"autocomplete": "off", "placeholder": "CS-204"})}

    def __init__(self, *args, college=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.college = college
        self.fields["department"].queryset = Department.objects.filter(college=college)
        self.fields["department"].empty_label = "No department"

    def clean_code(self):
        code = self.cleaned_data["code"].strip().upper()
        if code:
            qs = Subject.objects.filter(college=self.college, code__iexact=code)
            if self.instance.pk:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise ValidationError("Another subject has that code.")
        return code


class ClassForm(forms.ModelForm):
    class Meta:
        model = ClassGroup
        fields = ["name", "department"]
        labels = {"name": "Class / batch"}
        widgets = {"name": forms.TextInput(attrs={"autocomplete": "off", "placeholder": "BSc CS 2A"})}

    def __init__(self, *args, college=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.college = college
        self.fields["department"].queryset = Department.objects.filter(college=college)
        self.fields["department"].empty_label = "No department"

    def clean_name(self):
        name = self.cleaned_data["name"].strip()
        qs = ClassGroup.objects.filter(college=self.college, name__iexact=name)
        if self.instance.pk:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise ValidationError("A class with that name exists.")
        return name


class StudentForm(forms.ModelForm):
    class Meta:
        model = Student
        fields = ["roll_no", "name", "class_group", "student_id", "is_active"]
        labels = {"class_group": "Class / batch", "student_id": "Student ID (optional, college-issued)"}
        widgets = {
            "roll_no": forms.TextInput(attrs={"autocomplete": "off", "autocapitalize": "characters", "spellcheck": "false"}),
            "name": forms.TextInput(attrs={"autocomplete": "off"}),
            "student_id": forms.TextInput(attrs={"autocomplete": "off", "autocapitalize": "characters", "spellcheck": "false"}),
        }

    def __init__(self, *args, college=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.college = college
        self.fields["class_group"].queryset = ClassGroup.objects.filter(college=college)

    def clean_roll_no(self):
        roll = self.cleaned_data["roll_no"].strip()
        if not re.fullmatch(r"[A-Za-z0-9/_.\-]+", roll):
            raise ValidationError("Letters, digits and / _ . - only.")
        qs = Student.objects.filter(college=self.college, roll_no__iexact=roll)
        if self.instance.pk:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise ValidationError("That roll number exists.")
        return roll


class ImportForm(forms.Form):
    file = forms.FileField(required=False, help_text=".csv or .xlsx, up to 2 MB")
    sheet_url = forms.URLField(
        required=False, label="or Google Sheets link", assume_scheme="https",
        widget=forms.URLInput(attrs={"inputmode": "url", "autocomplete": "off", "placeholder": "https://docs.google.com/spreadsheets/d/…"}),
    )

    def clean(self):
        data = super().clean()
        if bool(data.get("file")) == bool(data.get("sheet_url")):
            raise ValidationError("Upload a file or paste a Google Sheets link (one of the two).")
        return data


class QuestionForm(forms.Form):
    text = forms.CharField(widget=forms.Textarea(attrs={"rows": 4}), max_length=5000, label="Question")
    subject = forms.ModelChoiceField(queryset=Subject.objects.none(), required=False, empty_label="No subject")
    topics = forms.ModelMultipleChoiceField(queryset=Topic.objects.none(), required=False, widget=forms.CheckboxSelectMultiple)
    new_topics = forms.CharField(required=False, label="New topics", help_text="Comma separated", max_length=300)
    correct = forms.TypedChoiceField(choices=[(i, chr(64 + i)) for i in range(1, MAX_OPTIONS + 1)], coerce=int, widget=forms.RadioSelect, label="Correct option")

    def __init__(self, *args, college=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.college = college
        self.fields["topics"].queryset = Topic.objects.filter(college=college)
        self.fields["subject"].queryset = Subject.objects.filter(college=college)
        for i in range(1, MAX_OPTIONS + 1):
            self.fields[f"option_{i}"] = forms.CharField(
                required=i <= MIN_OPTIONS, max_length=1000, label=f"Option {chr(64 + i)}",
                widget=forms.TextInput(attrs={"placeholder": f"Option {chr(64 + i)}" + ("" if i <= MIN_OPTIONS else " (optional)")}),
            )

    def option_fields(self):
        return [self[f"option_{i}"] for i in range(1, MAX_OPTIONS + 1)]

    def clean(self):
        data = super().clean()
        options = [(i, (data.get(f"option_{i}") or "").strip()) for i in range(1, MAX_OPTIONS + 1)]
        filled = [(i, t) for i, t in options if t]
        if not MIN_OPTIONS <= len(filled) <= MAX_OPTIONS:
            raise ValidationError(f"Give {MIN_OPTIONS} to {MAX_OPTIONS} options.")
        if len({t.lower() for _, t in filled}) != len(filled):
            raise ValidationError("Two options are identical.")
        correct = data.get("correct")
        if correct and not (data.get(f"option_{correct}") or "").strip():
            raise ValidationError("The correct option is empty.")
        data["options"] = filled
        return data
