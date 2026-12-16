"""Local development data: one college, an admin, a faculty member, two classes,
40 students and 60 questions across 4 topics (one subject each, in a
Computer Science department), plus a draft exam.

    python manage.py seed_demo --password 'choose-a-dev-password'
"""
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from academics.models import ClassGroup, Department, Option, Question, Student, Subject, Topic
from accounts.models import College, Role, User
from exams.models import Exam


class Command(BaseCommand):
    help = "Create demo data for local development (never run in production)."

    def add_arguments(self, parser):
        parser.add_argument("--password", required=True, help="Password for demo_admin and demo_faculty (10+ chars)")

    def handle(self, *args, password, **options):
        if len(password) < 10:
            raise CommandError("Use a password of at least 10 characters.")
        college, _ = College.objects.get_or_create(name="Demo College of Science")
        for username, role in (("demo_admin", Role.ADMIN), ("demo_faculty", Role.FACULTY)):
            user, created = User.objects.get_or_create(username=username, defaults={"college": college, "role": role, "first_name": username.split("_")[1].title()})
            user.set_password(password)
            user.save()
        faculty = User.objects.get(username="demo_faculty")
        dept, _ = Department.objects.get_or_create(college=college, name="Computer Science", defaults={"code": "CS"})
        classes = [ClassGroup.objects.get_or_create(college=college, name=n)[0] for n in ("BSc CS 2A", "BSc CS 2B")]
        ClassGroup.objects.filter(pk__in=[c.pk for c in classes], department__isnull=True).update(department=dept)
        for i in range(1, 41):
            Student.objects.get_or_create(
                college=college, roll_no=f"CS2{i:03d}",
                defaults={"name": f"Student {i}", "class_group": classes[i % 2], "student_id": f"S{i:04d}" if i % 4 == 0 else ""},
            )
        topics = [Topic.objects.get_or_create(college=college, name=n)[0] for n in ("Python", "Data structures", "Networks", "DBMS")]
        if not Question.objects.filter(college=college).exists():
            for t_index, topic in enumerate(topics):
                for n in range(1, 16):
                    q = Question.objects.create(college=college, created_by=faculty, text=f"[{topic.name}] Sample question {n}: which option is correct?")
                    correct = (n + t_index) % 4
                    for k in range(4):
                        Option.objects.create(question=q, text=f"Option {k + 1} for {topic.name} Q{n}", is_correct=(k == correct), position=k)
                    q.topics.add(topic)
        codes = {"Python": "CS-201", "Data structures": "CS-202", "Networks": "CS-203", "DBMS": "CS-204"}
        for topic in topics:
            subject, _ = Subject.objects.get_or_create(college=college, name=topic.name, defaults={"code": codes.get(topic.name, ""), "department": dept})
            Question.objects.filter(college=college, topics=topic, subject__isnull=True).update(subject=subject)
        now = timezone.now()
        exam, created = Exam.objects.get_or_create(
            college=college, title="Demo mid-term",
            defaults={"created_by": faculty, "num_questions": 10, "duration_minutes": 20, "starts_at": now, "ends_at": now + timedelta(hours=3)},
        )
        if created:
            exam.classes.set(classes)
        self.stdout.write(self.style.SUCCESS("Demo data ready: sign in as demo_admin or demo_faculty with the password you gave."))
