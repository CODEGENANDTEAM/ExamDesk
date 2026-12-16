"""Small template helpers for the design system: icons from the SVG sprite, initials, field widgets."""
from django import template
from django.templatetags.static import static
from django.utils.html import format_html

register = template.Library()


@register.simple_tag
def icon(name, cls=""):
    """<svg class="icon"> referencing static/img/icons.svg#name (decorative: aria-hidden)."""
    return format_html(
        '<svg class="icon{}" aria-hidden="true" focusable="false"><use href="{}#{}"></use></svg>',
        f" {cls}" if cls else "", static("img/icons.svg"), name,
    )


@register.filter
def initials(user):
    name = (getattr(user, "get_full_name", lambda: "")() or getattr(user, "username", "") or "?").strip()
    parts = [p for p in name.replace("_", " ").split() if p]
    letters = "".join(p[0] for p in parts[:2]) if len(parts) > 1 else name[:2]
    return letters.upper()


@register.filter
def widget_kind(field):
    """select | multiselect | checkbox | checkboxes | radios | date | datetime | number | file | textarea | text"""
    w = field.field.widget
    name = type(w).__name__
    input_type = getattr(w, "input_type", "")
    if name in ("CheckboxSelectMultiple",):
        return "checkboxes"
    if name == "RadioSelect":
        return "radios"
    if name == "CheckboxInput":
        return "checkbox"
    if name in ("SelectMultiple",):
        return "multiselect"
    if name in ("Select", "NullBooleanSelect"):
        return "select"
    if input_type == "datetime-local":
        return "datetime"
    if input_type == "date":
        return "date"
    if input_type == "number":
        return "number"
    if input_type == "file" or name in ("FileInput", "ClearableFileInput"):
        return "file"
    if name == "Textarea":
        return "textarea"
    return "text"


@register.filter
def pct(value, total):
    try:
        return round(100 * float(value) / float(total)) if total else 0
    except (TypeError, ValueError):
        return 0
