from __future__ import annotations

import ipaddress
import logging
from functools import wraps

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import PermissionDenied

from .models import AuditLog, Role

logger = logging.getLogger("examdesk")


def client_ip(request) -> str | None:
    """The real client address.

    Behind Caddy (EXAMDESK_TRUST_PROXY=true) the rightmost X-Forwarded-For
    entry is the one Caddy itself appended: the address of the peer that
    connected to Caddy. Anything to its left was supplied by the client and is
    ignored. Without the proxy flag, X-Forwarded-For is never read.
    """
    if settings.TRUST_PROXY:
        forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
        if forwarded:
            return _normalise_ip(forwarded.split(",")[-1].strip())
    remote = request.META.get("REMOTE_ADDR")
    return _normalise_ip(remote) if remote else None


def _normalise_ip(value: str) -> str | None:
    """Canonical text form; an IPv4-mapped IPv6 peer (::ffff:a.b.c.d) is its IPv4 address."""
    try:
        addr = ipaddress.ip_address(value)
    except ValueError:
        return None
    if addr.version == 6 and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return str(addr)


def rate_limited(key: str, limit: tuple[int, int]) -> bool:
    """Fixed-window counter. Returns True when the caller is over the limit."""
    count, window = limit
    cache_key = f"rl:{key}"
    added = cache.add(cache_key, 1, timeout=window)
    if added:
        return False
    try:
        current = cache.incr(cache_key)
    except ValueError:
        cache.set(cache_key, 1, timeout=window)
        return False
    return current > count


def rate_exceeded(key: str, limit: tuple[int, int]) -> bool:
    """Peek: has this key already used its budget? (Does not count a hit.)"""
    count, _window = limit
    return (cache.get(f"rl:{key}") or 0) >= count


def rate_hit(key: str, limit: tuple[int, int]) -> None:
    """Count one hit (e.g. one failed attempt) against the key's budget."""
    rate_limited(key, limit)


def audit(request_or_none, action: str, *, college=None, target: str = "", actor=None, **detail) -> AuditLog:
    ip = None
    if request_or_none is not None:
        ip = client_ip(request_or_none)
        if actor is None and getattr(request_or_none, "user", None) is not None and request_or_none.user.is_authenticated:
            actor = request_or_none.user
        if college is None and actor is not None:
            college = actor.college
    entry = AuditLog.objects.create(college=college, actor=actor, action=action, target=target[:200], detail=detail, ip=ip)
    logger.info("audit %s %s by %s", action, target, getattr(actor, "username", "-"))
    return entry


def csv_safe(value) -> str:
    """Stop spreadsheet formula injection from student names, roll numbers, PC names or free text."""
    text = "" if value is None else str(value)
    if text[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def staff_required(view):
    """Faculty or college admin; attaches request.college."""

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        user = request.user
        if not user.is_authenticated:
            from django.contrib.auth.views import redirect_to_login

            return redirect_to_login(request.get_full_path())
        if not user.is_staff_member:
            raise PermissionDenied
        request.college = user.college
        return view(request, *args, **kwargs)

    return wrapper


def college_admin_required(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        user = request.user
        if not user.is_authenticated:
            from django.contrib.auth.views import redirect_to_login

            return redirect_to_login(request.get_full_path())
        if not (user.is_staff_member and user.role == Role.ADMIN):
            raise PermissionDenied
        request.college = user.college
        return view(request, *args, **kwargs)

    return wrapper
