from __future__ import annotations

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models

from accounts.models import College

MIN_OPTIONS = 4
MAX_OPTIONS = 6


class Department(models.Model):
    """An academic department, e.g. "Computer Science"."""

    college = models.ForeignKey(College, on_delete=models.CASCADE, related_name="departments")
    name = models.CharField(max_length=120)
    code = models.CharField(max_length=20, blank=True, help_text="Short code, e.g. CS")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]
        constraints = [models.UniqueConstraint(fields=["college", "name"], name="uniq_department_per_college")]

    def __str__(self) -> str:
        return self.name


class Subject(models.Model):
    """A subject / course, e.g. "Database Management Systems", optionally in a department."""

    college = models.ForeignKey(College, on_delete=models.CASCADE, related_name="subjects")
    department = models.ForeignKey(Department, null=True, blank=True, on_delete=models.SET_NULL, related_name="subjects")
    name = models.CharField(max_length=160)
    code = models.CharField(max_length=30, blank=True, help_text="Course code, e.g. CS-204")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]
        constraints = [models.UniqueConstraint(fields=["college", "name"], name="uniq_subject_per_college")]

    def __str__(self) -> str:
        return f"{self.code} {self.name}".strip() if self.code else self.name


class ClassGroup(models.Model):
    """A class or batch, e.g. "BSc CS 2nd year A"."""

    college = models.ForeignKey(College, on_delete=models.CASCADE, related_name="classes")
    name = models.CharField(max_length=120)
    department = models.ForeignKey(Department, null=True, blank=True, on_delete=models.SET_NULL, related_name="classes")

    class Meta:
        ordering = ["name"]
        constraints = [models.UniqueConstraint(fields=["college", "name"], name="uniq_class_per_college")]

    def __str__(self) -> str:
        return self.name


class Student(models.Model):
    college = models.ForeignKey(College, on_delete=models.CASCADE, related_name="students")
    roll_no = models.CharField(max_length=40)
    name = models.CharField(max_length=200)
    class_group = models.ForeignKey(ClassGroup, null=True, blank=True, on_delete=models.SET_NULL, related_name="students")
    # College-issued id. When set, it is a second factor at exam sign-in.
    student_id = models.CharField(max_length=60, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["roll_no"]
        constraints = [models.UniqueConstraint(fields=["college", "roll_no"], name="uniq_roll_per_college")]

    def __str__(self) -> str:
        return f"{self.roll_no} {self.name}"


class Topic(models.Model):
    college = models.ForeignKey(College, on_delete=models.CASCADE, related_name="topics")
    name = models.CharField(max_length=80)

    class Meta:
        ordering = ["name"]
        constraints = [models.UniqueConstraint(fields=["college", "name"], name="uniq_topic_per_college")]

    def __str__(self) -> str:
        return self.name


class Question(models.Model):
    """MCQ, exactly one correct option, one mark."""

    college = models.ForeignKey(College, on_delete=models.CASCADE, related_name="questions")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    text = models.TextField()
    subject = models.ForeignKey(Subject, null=True, blank=True, on_delete=models.SET_NULL, related_name="questions")
    topics = models.ManyToManyField(Topic, blank=True, related_name="questions")
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    MARKS = 1

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return self.text[:80]

    def validate_options(self):
        opts = list(self.options.all())
        if not MIN_OPTIONS <= len(opts) <= MAX_OPTIONS:
            raise ValidationError(f"A question needs {MIN_OPTIONS} to {MAX_OPTIONS} options.")
        if sum(1 for o in opts if o.is_correct) != 1:
            raise ValidationError("Exactly one option must be correct.")


class Option(models.Model):
    question = models.ForeignKey(Question, on_delete=models.CASCADE, related_name="options")
    text = models.CharField(max_length=1000)
    is_correct = models.BooleanField(default=False)
    position = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["position", "id"]

    def __str__(self) -> str:
        return self.text[:60]
