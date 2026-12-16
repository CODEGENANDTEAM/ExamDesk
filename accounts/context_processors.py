def examdesk(request):
    user = getattr(request, "user", None)
    ctx = {"college": getattr(user, "college", None) if user is not None and user.is_authenticated else None}
    if user is not None and user.is_authenticated and getattr(user, "is_staff_member", False):
        from django.utils import timezone

        from exams.models import Exam

        now = timezone.now()
        ctx["live_exam_count"] = Exam.objects.filter(
            college_id=user.college_id, status=Exam.Status.PUBLISHED, starts_at__lte=now, ends_at__gt=now
        ).count()
    return ctx
