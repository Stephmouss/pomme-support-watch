"""Content scheduling and freshness metrics; legacy last_checked is a success date."""
from __future__ import annotations

import math
import re
from datetime import datetime, timedelta, timezone
from typing import Any

HOT_TITLE = re.compile(
    r"apple pay|\bwallet\b|\bcartes\b|transport express|\besim\b|"
    r"disponibilit[eé].+fonction|feature availability|live activit|activit[eé]s en direct|"
    r"apple intelligence|airpods|release notes|notes de version|"
    r"ecg|atrial fibrillation|fibrillation auriculaire|notifications? de rythme|"
    r"call context|contexte d.appel", re.I
)


def parse_timestamp(value: str | None) -> datetime | None:
    try:
        dt = datetime.fromisoformat((value or "").replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None


def last_content_success(record: dict[str, Any]) -> str:
    return record.get("last_content_success") or record.get("last_checked") or ""


def age_hours(value: str | None, timestamp: str) -> float | None:
    dt, now = parse_timestamp(value), parse_timestamp(timestamp)
    return round(max(0, (now - dt).total_seconds() / 3600), 2) if dt and now else None


def retry_due(record: dict[str, Any], timestamp: str) -> bool:
    retry, now = parse_timestamp(record.get("retry_after")), parse_timestamp(timestamp)
    return not retry or bool(now and retry <= now)


def record_failure(record: dict[str, Any], timestamp: str, exc: Exception) -> None:
    failures = min(int(record.get("consecutive_errors", 0)) + 1, 16)
    # Retry after six hours, then 12, 24, 48, etc., capped at seven days.
    # A missing article never advances a successful content timestamp.
    delay = min(6 * 2 ** (failures - 1), 168)
    now = parse_timestamp(timestamp)
    record.update(last_attempt=timestamp, last_error=str(exc), consecutive_errors=failures,
                  retry_after=(now + timedelta(hours=delay)).isoformat().replace("+00:00", "Z"))


def record_success(record: dict[str, Any], timestamp: str) -> None:
    record.update(last_attempt=timestamp, last_checked=timestamp, last_content_success=timestamp,
                  consecutive_errors=0, last_error=None)
    record.pop("retry_after", None)


def select_content_audit(records: list[dict], timestamp: str, budget: int,
                         hot_budget: int = 0) -> list[dict]:
    """Oldest first; reserve a small fixed share for high-interest articles stale >= 7d."""
    if budget <= 0:
        return []
    records = sorted((r for r in records if retry_due(r, timestamp)), key=last_content_success)
    priority = [
        r for r in records
        if HOT_TITLE.search(r.get("title") or "") and
        (age_hours(last_content_success(r), timestamp) or 0) >= 7 * 24
    ][:min(hot_budget, budget)]
    chosen = {r["url"] for r in priority}
    return priority + [r for r in records if r["url"] not in chosen][:budget-len(priority)]


def freshness(records: list[dict], timestamp: str) -> dict:
    ages = [age_hours(last_content_success(r), timestamp) for r in records]
    known = sorted(a for a in ages if a is not None)
    def percentile(p):
        return known[max(0, math.ceil(len(known) * p) - 1)] if known else None
    return {
        "content_age_p50_hours": percentile(0.5),
        "content_age_p95_hours": percentile(0.95),
        "oldest_content_hours": known[-1] if known else None,
        "stale_over_30_days": sum(age is None or age > 30 * 24 for age in ages),
        "never_successfully_checked": len(ages) - len(known),
        "content_errors": sum(bool(r.get("last_error")) for r in records),
        "retry_deferred": sum(not retry_due(r, timestamp) for r in records),
        "checked_this_run": sum(last_content_success(r) == timestamp for r in records),
    }
