from django import template

register = template.Library()

DASH = "—"


@register.filter
def pct(value, digits=0):
    if value is None:
        return DASH
    return f"{value * 100:.{int(digits)}f}%"


@register.filter
def seconds(ms):
    if ms is None:
        return DASH
    return f"{ms / 1000:.2f}s" if ms < 10000 else f"{ms / 1000:.1f}s"


@register.filter
def usd(value):
    if value is None:
        return DASH
    if value < 0.01:
        return f"${value:.4f}"
    return f"${value:,.2f}"


@register.filter
def compact(n):
    if n is None:
        return DASH
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 10_000:
        return f"{n / 1000:.0f}k"
    if n >= 1000:
        return f"{n / 1000:.1f}k"
    return str(n)


@register.filter
def humanize_slug(value):
    return str(value or "").replace("_", " ").capitalize()


STATUS_BADGES = {"success": "success", "rule_based": "info", "blocked": "warning", "error": "danger"}


@register.simple_tag
def ai_status_badge(status, label=None):
    from django.utils.html import format_html

    return format_html('<span class="badge badge-{}">{}</span>', STATUS_BADGES.get(status, "muted"), label or status)
