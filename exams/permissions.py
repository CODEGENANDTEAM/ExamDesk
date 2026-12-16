"""Examination permissions: which faculty may create and run exams for which
departments, subjects and classes. Enforced server-side on every faculty view
and on the monitor websocket.

Rules
-----
* College admins are never restricted.
* When the college has not turned on ``enforce_exam_permissions`` every faculty
  member keeps the previous behaviour (any exam of their college).
* Otherwise a faculty member may perform ``action`` ("create" or "run") on an
  exam only if every class of the exam is covered (a class grant, or a grant for
  the class's department) and the exam's subject, when set, is covered (a subject
  grant, or a grant for the subject's department). A faculty member without any
  grant for the action may do nothing.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from academics.models import ClassGroup, Subject

from .models import ExamPermission

CREATE, RUN = "create", "run"


@dataclass
class Grants:
    unrestricted: bool = False
    departments: set = field(default_factory=set)
    subjects: set = field(default_factory=set)
    classes: set = field(default_factory=set)

    @property
    def empty(self) -> bool:
        return not (self.departments or self.subjects or self.classes)

    def covers_class(self, group) -> bool:
        return group.pk in self.classes or (group.department_id is not None and group.department_id in self.departments)

    def covers_subject(self, subject) -> bool:
        return subject.pk in self.subjects or (subject.department_id is not None and subject.department_id in self.departments)


def is_enforced(user) -> bool:
    college = getattr(user, "college", None)
    return bool(college and college.enforce_exam_permissions and not user.is_college_admin)


def grants_for(user, action: str) -> Grants:
    if not is_enforced(user):
        return Grants(unrestricted=True)
    flag = "can_create" if action == CREATE else "can_run"
    g = Grants()
    for dept, subj, group in ExamPermission.objects.filter(user=user, college_id=user.college_id, **{flag: True}).values_list(
        "department_id", "subject_id", "class_group_id"
    ):
        if dept:
            g.departments.add(dept)
        if subj:
            g.subjects.add(subj)
        if group:
            g.classes.add(group)
    return g


def scope_allowed(user, action: str, *, subject, classes) -> bool:
    g = grants_for(user, action)
    if g.unrestricted:
        return True
    if g.empty:
        return False
    if subject is not None and not g.covers_subject(subject):
        return False
    return all(g.covers_class(c) for c in classes)


def exam_allowed(user, exam, action: str) -> bool:
    if not is_enforced(user):
        return True
    return scope_allowed(user, action, subject=exam.subject, classes=list(exam.classes.select_related(None).all()))


def exam_visible(user, exam) -> bool:
    return exam_allowed(user, exam, CREATE) or exam_allowed(user, exam, RUN)


def permitted_classes(user, college, action: str = CREATE):
    qs = ClassGroup.objects.filter(college=college)
    g = grants_for(user, action)
    if g.unrestricted:
        return qs
    return qs.filter(pk__in=g.classes) | qs.filter(department_id__in=g.departments)


def permitted_subjects(user, college, action: str = CREATE):
    qs = Subject.objects.filter(college=college)
    g = grants_for(user, action)
    if g.unrestricted:
        return qs
    return qs.filter(pk__in=g.subjects) | qs.filter(department_id__in=g.departments)
