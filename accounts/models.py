from __future__ import annotations

import ipaddress
import uuid

from django.contrib.auth.models import AbstractUser
from django.core.exceptions import ValidationError
from django.db import models


class ViolationPolicy(models.TextChoices):
    LOCK_THEN_SUBMIT = "lock_then_submit", "Lock on 1st, submit on 2nd (default)"
    LOCK_LOCK_SUBMIT = "lock_lock_submit", "Lock on 1st and 2nd, submit on 3rd"


def parse_networks(text: str) -> list[ipaddress._BaseNetwork]:
    """Parse a newline/comma separated CIDR list. Raises ValidationError."""
    networks = []
    for raw in text.replace(",", "\n").splitlines():
        item = raw.strip()
        if not item or item.startswith("#"):
            continue
        try:
            networks.append(ipaddress.ip_network(item, strict=False))
        except ValueError as exc:
            raise ValidationError(f"'{item}' is not a valid IP range (use CIDR, e.g. 10.20.0.0/16)") from exc
    return networks


def parse_uuid_list(text: str) -> list[str]:
    out = []
    for raw in text.replace(",", "\n").splitlines():
        item = raw.strip()
        if not item:
            continue
        try:
            out.append(str(uuid.UUID(item)))
        except ValueError as exc:
            raise ValidationError(f"'{item}' is not an AxonDesk tenant id (UUID)") from exc
    return out


class College(models.Model):
    """A tenant. Every college-owned row carries a FK to this."""

    name = models.CharField(max_length=200, unique=True)
    allowed_networks = models.TextField(
        blank=True,
        help_text="One CIDR range per line. Empty allows every network.",
    )
    axondesk_tenant_ids = models.TextField(
        blank=True,
        help_text="AxonDesk tenant ids (UUID), one per line, whose lab PCs are trusted. Empty disables lab-PC verification.",
    )
    violation_policy = models.CharField(
        max_length=32, choices=ViolationPolicy.choices, default=ViolationPolicy.LOCK_THEN_SUBMIT
    )
    require_authorised_pcs = models.BooleanField(
        default=False,
        help_text="Only lab PCs an admin has authorised (from the lab-PC registry) may sit exams. Needs AxonDesk verification.",
    )
    enforce_exam_permissions = models.BooleanField(
        default=False,
        help_text="Faculty may only create and run exams for the departments, subjects and classes granted to them.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name

    def clean(self):
        parse_networks(self.allowed_networks)
        parse_uuid_list(self.axondesk_tenant_ids)

    @property
    def networks(self):
        return parse_networks(self.allowed_networks)

    @property
    def tenant_ids(self) -> list[str]:
        return parse_uuid_list(self.axondesk_tenant_ids)

    @property
    def requires_attestation(self) -> bool:
        return bool(self.tenant_ids)

    def ip_allowed(self, ip: str | None) -> bool:
        networks = self.networks
        if not networks:
            return True
        if not ip:
            return False
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return False
        if addr.version == 6 and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        return any(addr.version == net.version and addr in net for net in networks)


class Role(models.TextChoices):
    ADMIN = "admin", "College admin"
    FACULTY = "faculty", "Faculty"


class User(AbstractUser):
    """Staff accounts. Students have no passwords and are not users."""

    college = models.ForeignKey(College, null=True, blank=True, on_delete=models.CASCADE, related_name="users")
    role = models.CharField(max_length=16, choices=Role.choices, default=Role.FACULTY)

    @property
    def is_college_admin(self) -> bool:
        return self.is_active and self.college_id is not None and self.role == Role.ADMIN

    @property
    def is_staff_member(self) -> bool:
        """Faculty or college admin of some college."""
        return self.is_active and self.college_id is not None and self.role in (Role.ADMIN, Role.FACULTY)

    @property
    def display_name(self) -> str:
        return self.get_full_name() or self.username


class AuditLog(models.Model):
    college = models.ForeignKey(College, null=True, on_delete=models.CASCADE, related_name="audit_logs")
    actor = models.ForeignKey(User, null=True, on_delete=models.SET_NULL, related_name="+")
    action = models.CharField(max_length=64)
    target = models.CharField(max_length=200, blank=True)
    detail = models.JSONField(default=dict, blank=True)
    ip = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["college", "-created_at"])]

    def __str__(self) -> str:
        return f"{self.created_at:%Y-%m-%d %H:%M} {self.action} {self.target}"
