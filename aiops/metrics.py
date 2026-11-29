"""Aggregations for the AI operations dashboard.

Everything here works on a queryset of ``AIInteraction`` rows, so the views stay
thin and the numbers can be unit-tested directly.
"""

import datetime
import os
from collections import Counter, defaultdict

from django.utils import timezone

from .features import feature_info
from .models import AIInteraction

RANGES = {"24h": 1, "7d": 7, "30d": 30, "90d": 90}
DEFAULT_RANGE = "7d"

# Alert thresholds. Tune them here; the dashboard shows the values it uses.
THRESHOLDS = {
    "error_rate": 0.05,  # more than 5% of calls fail
    "p95_latency_ms": 6000,  # slowest 5% take over 6 seconds
    "negative_feedback_rate": 0.30,  # over 30% of rated answers are thumbs-down
    "blocked_rate": 0.20,  # over 20% of requests hit a guardrail
    "min_calls": 5,  # do not alert on tiny samples
}

STATUS_ORDER = [
    AIInteraction.Status.SUCCESS,
    AIInteraction.Status.RULE_BASED,
    AIInteraction.Status.BLOCKED,
    AIInteraction.Status.ERROR,
]


def cost_rates():
    """Estimated USD per 1M tokens. Override with env vars to match your model's price list."""

    def rate(name, default):
        try:
            return float(os.environ.get(name, default))
        except ValueError:
            return default

    return rate("AI_COST_INPUT_PER_M", 0.10), rate("AI_COST_OUTPUT_PER_M", 0.40)


def percentile(values, pct):
    """Nearest-rank percentile of a list of numbers; None if empty."""
    values = sorted(v for v in values if v is not None)
    if not values:
        return None
    rank = max(1, -(-len(values) * pct // 100))  # ceil without math import
    return values[int(rank) - 1]


def rate(part, whole):
    return (part / whole) if whole else None


def filter_interactions(range_key=DEFAULT_RANGE, feature="", source="all", now=None):
    now = now or timezone.now()
    days = RANGES.get(range_key, RANGES[DEFAULT_RANGE])
    qs = AIInteraction.objects.filter(created_at__gte=now - datetime.timedelta(days=days))
    if feature:
        qs = qs.filter(feature=feature)
    if source == "live":
        qs = qs.filter(is_synthetic=False)
    elif source == "demo":
        qs = qs.filter(is_synthetic=True)
    return qs


def summarize(rows):
    """KPIs for a list of interaction rows (dicts or model instances)."""
    rows = list(rows)
    get = (lambda r, k: r[k]) if rows and isinstance(rows[0], dict) else getattr
    total = len(rows)
    status = Counter(get(r, "status") for r in rows)
    gemini_rows = [r for r in rows if get(r, "status") in ("success", "error")]
    latencies = [get(r, "latency_ms") for r in rows if get(r, "status") == "success" and get(r, "latency_ms") is not None]
    tin = sum(get(r, "input_tokens") or 0 for r in rows)
    tout = sum(get(r, "output_tokens") or 0 for r in rows)
    in_rate, out_rate = cost_rates()
    rated = [get(r, "feedback") for r in rows if get(r, "feedback") is not None]
    helpful = sum(1 for f in rated if f > 0)
    users = {get(r, "user_id") for r in rows if get(r, "user_id")}
    sessions = {get(r, "session_hash") for r in rows if get(r, "session_hash")}
    return {
        "total": total,
        "status": {s.value: status.get(s.value, 0) for s in STATUS_ORDER},
        "gemini_calls": len(gemini_rows),
        "success_rate": rate(status.get("success", 0), len(gemini_rows)),
        "error_rate": rate(status.get("error", 0), len(gemini_rows)),
        "blocked_rate": rate(status.get("blocked", 0), total),
        "rule_based_rate": rate(status.get("rule_based", 0), total),
        "avg_latency_ms": (sum(latencies) / len(latencies)) if latencies else None,
        "p50_latency_ms": percentile(latencies, 50),
        "p95_latency_ms": percentile(latencies, 95),
        "input_tokens": tin,
        "output_tokens": tout,
        "total_tokens": tin + tout,
        "est_cost": tin / 1_000_000 * in_rate + tout / 1_000_000 * out_rate,
        "rated": len(rated),
        "helpful": helpful,
        "helpful_rate": rate(helpful, len(rated)),
        "negative_rate": rate(len(rated) - helpful, len(rated)),
        "unique_users": len(users),
        "unique_sessions": len(sessions),
    }


FIELDS = [
    "feature", "status", "role", "latency_ms", "input_tokens", "output_tokens", "feedback",
    "user_id", "session_hash", "guardrail", "data_scope", "error_type", "created_at",
]


def dashboard(qs, range_key=DEFAULT_RANGE, now=None):
    """Everything the dashboard template needs, from one pass over the rows."""
    now = now or timezone.now()
    rows = list(qs.values(*FIELDS))
    overall = summarize(rows)

    by_feature = defaultdict(list)
    by_role = defaultdict(list)
    for r in rows:
        by_feature[r["feature"]].append(r)
        by_role[r["role"] or "anonymous"].append(r)

    features = []
    for slug, items in by_feature.items():
        features.append({**feature_info(slug), **summarize(items)})
    features.sort(key=lambda f: -f["total"])

    roles = [{"role": role, "label": role.replace("_", " ").title(), **summarize(items)} for role, items in by_role.items()]
    roles.sort(key=lambda r: -r["total"])

    customer = [r for r in rows if r["role"] in ("patient", "anonymous", "")]
    employee = [r for r in rows if r["role"] not in ("patient", "anonymous", "")]

    return {
        "overall": overall,
        "features": features,
        "roles": roles,
        "audience": {"customer": summarize(customer), "employee": summarize(employee)},
        "timeline": timeline(rows, range_key, now),
        "guardrails": Counter(r["guardrail"] for r in rows if r["guardrail"]).most_common(),
        "scopes": Counter(r["data_scope"] or "unspecified" for r in rows).most_common(),
        "errors": Counter(r["error_type"] or "Unknown" for r in rows if r["status"] == "error").most_common(),
        "alerts": alerts(overall, features),
        "latency_buckets": latency_buckets([r["latency_ms"] for r in rows if r["status"] == "success"]),
    }


def timeline(rows, range_key, now):
    """Counts per time bucket (hours for 24h, days otherwise), stacked by status."""
    hourly = range_key == "24h"
    local_now = timezone.localtime(now)
    if hourly:
        start = local_now.replace(minute=0, second=0, microsecond=0) - datetime.timedelta(hours=23)
        keys = [start + datetime.timedelta(hours=i) for i in range(24)]
        key_of = lambda dt: timezone.localtime(dt).replace(minute=0, second=0, microsecond=0)
        label_of = lambda k: k.strftime("%I%p").lstrip("0").lower()
    else:
        days = RANGES.get(range_key, 7)
        today = local_now.date()
        keys = [today - datetime.timedelta(days=days - 1 - i) for i in range(days)]
        key_of = lambda dt: timezone.localtime(dt).date()
        label_of = lambda k: f"{k:%b} {k.day}"

    buckets = {k: Counter() for k in keys}
    for r in rows:
        k = key_of(r["created_at"])
        if k in buckets:
            buckets[k][r["status"]] += 1
    peak = max((sum(c.values()) for c in buckets.values()), default=0) or 1
    label_every = max(1, len(keys) // 10)
    out = []
    for i, k in enumerate(keys):
        c = buckets[k]
        total = sum(c.values())
        segments = [
            {"status": s.value, "label": s.label, "count": c.get(s.value, 0), "pct": c.get(s.value, 0) / peak * 100}
            for s in STATUS_ORDER
            if c.get(s.value, 0)
        ]
        out.append({"label": label_of(k), "show_label": i % label_every == 0 or i == len(keys) - 1,
                    "total": total, "height": total / peak * 100, "segments": segments})
    return {"bars": out, "peak": peak if peak > 1 or any(b["total"] for b in out) else 0, "unit": "hour" if hourly else "day"}


LATENCY_EDGES = [500, 1000, 2000, 4000, 8000]


def latency_buckets(latencies):
    labels = ["< 0.5s", "0.5–1s", "1–2s", "2–4s", "4–8s", "8s +"]
    counts = [0] * len(labels)
    for v in latencies:
        if v is None:
            continue
        idx = next((i for i, edge in enumerate(LATENCY_EDGES) if v < edge), len(LATENCY_EDGES))
        counts[idx] += 1
    peak = max(counts) or 1
    return [{"label": l, "count": c, "pct": c / peak * 100} for l, c in zip(labels, counts)]


def alerts(overall, features):
    """Rule-based health checks. Returns a list of {level, title, detail}."""
    t = THRESHOLDS
    found = []
    scopes = [("All AI features", overall)] + [(f["name"], f) for f in features]
    for name, s in scopes:
        if s["gemini_calls"] >= t["min_calls"] and (s["error_rate"] or 0) > t["error_rate"]:
            found.append({"level": "danger", "title": f"{name}: error rate {s['error_rate']:.0%}",
                          "detail": f"Above the {t['error_rate']:.0%} threshold. Check the error breakdown and Gemini configuration."})
        if s["p95_latency_ms"] and s["total"] >= t["min_calls"] and s["p95_latency_ms"] > t["p95_latency_ms"]:
            found.append({"level": "warning", "title": f"{name}: slow responses (p95 {s['p95_latency_ms'] / 1000:.1f}s)",
                          "detail": f"The slowest 5% of answers take longer than {t['p95_latency_ms'] / 1000:.0f}s."})
        if s["rated"] >= t["min_calls"] and (s["negative_rate"] or 0) > t["negative_feedback_rate"]:
            found.append({"level": "warning", "title": f"{name}: {s['negative_rate']:.0%} of rated answers unhelpful",
                          "detail": "Review recent thumbs-down interactions for prompt or retrieval problems."})
        if s["total"] >= t["min_calls"] and (s["blocked_rate"] or 0) > t["blocked_rate"]:
            found.append({"level": "info", "title": f"{name}: {s['blocked_rate']:.0%} of requests hit a guardrail",
                          "detail": "Users may be asking for things this feature cannot do, or a guardrail may be too strict."})
    return found


def top_features_choices():
    """(slug, name) pairs for the feature filter, from features that have data."""
    slugs = AIInteraction.objects.values_list("feature", flat=True).distinct()
    return sorted(((s, feature_info(s)["name"]) for s in slugs), key=lambda x: x[1])

