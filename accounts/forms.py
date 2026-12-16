from django import forms
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError

from .models import College, Role, User, ViolationPolicy, parse_networks, parse_uuid_list


class LoginForm(AuthenticationForm):
    def confirm_login_allowed(self, user):
        super().confirm_login_allowed(user)
        if not (user.is_superuser or user.is_staff_member):
            raise ValidationError("This account has no access.", code="inactive")


class CollegeSettingsForm(forms.ModelForm):
    class Meta:
        model = College
        fields = ["allowed_networks", "axondesk_tenant_ids", "require_authorised_pcs", "violation_policy", "enforce_exam_permissions"]
        widgets = {
            "allowed_networks": forms.Textarea(attrs={"rows": 4, "placeholder": "10.20.0.0/16\n192.168.10.0/24"}),
            "axondesk_tenant_ids": forms.Textarea(attrs={"rows": 3, "placeholder": "AxonDesk tenant UUID"}),
            "violation_policy": forms.RadioSelect,
        }
        labels = {
            "allowed_networks": "Allowed networks",
            "axondesk_tenant_ids": "Trusted AxonDesk tenants",
            "violation_policy": "Violation policy",
            "require_authorised_pcs": "Only authorised lab PCs may sit exams",
            "enforce_exam_permissions": "Enforce examination permissions",
        }

    def clean_allowed_networks(self):
        value = self.cleaned_data["allowed_networks"]
        nets = parse_networks(value)
        return "\n".join(str(n) for n in nets)

    def clean_axondesk_tenant_ids(self):
        return "\n".join(parse_uuid_list(self.cleaned_data["axondesk_tenant_ids"]))

    def clean_violation_policy(self):
        value = self.cleaned_data["violation_policy"]
        if value not in ViolationPolicy.values:
            raise ValidationError("Unknown policy.")
        return value


class StaffCreateForm(forms.Form):
    username = forms.CharField(max_length=150, widget=forms.TextInput(attrs={"autocomplete": "off", "autocapitalize": "none", "spellcheck": "false"}))
    first_name = forms.CharField(max_length=150, label="First name", widget=forms.TextInput(attrs={"autocomplete": "off"}))
    last_name = forms.CharField(max_length=150, required=False, label="Last name", widget=forms.TextInput(attrs={"autocomplete": "off"}))
    email = forms.EmailField(required=False, widget=forms.EmailInput(attrs={"autocomplete": "off"}))
    role = forms.ChoiceField(choices=Role.choices, initial=Role.FACULTY)
    password = forms.CharField(widget=forms.PasswordInput(render_value=False, attrs={"autocomplete": "new-password"}), help_text="At least 10 characters.")

    def clean_username(self):
        username = self.cleaned_data["username"].strip()
        if User.objects.filter(username__iexact=username).exists():
            raise ValidationError("That username is taken.")
        return username

    def clean(self):
        data = super().clean()
        if data.get("password"):
            validate_password(data["password"], User(username=data.get("username", ""), first_name=data.get("first_name", "")))
        return data


class SetPasswordSimpleForm(forms.Form):
    password = forms.CharField(widget=forms.PasswordInput(render_value=False, attrs={"autocomplete": "new-password", "autofocus": True}), label="New password")

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user

    def clean_password(self):
        value = self.cleaned_data["password"]
        validate_password(value, self.user)
        return value
