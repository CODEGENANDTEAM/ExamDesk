def examdesk(request):
    user = getattr(request, "user", None)
    return {
        "college": getattr(user, "college", None) if user is not None and user.is_authenticated else None,
    }
