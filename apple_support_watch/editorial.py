"""Conservative optional editorial RSS; the complete per-locale feeds are untouched."""
from __future__ import annotations

import hashlib
import html
import re
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from xml.etree import ElementTree as ET

from .diffing import unified_changes
from .discovery import publication_date
from .feeds import _event_html
from .models import Event

BOILERPLATE = (
    "les informations se rapportant à des produits non fabriqués par apple",
    "les informations concernant les produits non fabriqués par apple",
    "information about products not manufactured by apple",
)
SECURITY = re.compile(r"^(about the security content of\b|à propos (du contenu|des correctifs) de sécurité\b)", re.I)


def classify_new(published_date: str | None, timestamp: str) -> str:
    """The displayed date can be an update date, so avoid asserting first publication."""
    published, today = publication_date(published_date), date.fromisoformat(timestamp[:10])
    if not published:
        return "discovered_undated"
    if today - timedelta(days=7) <= published <= today + timedelta(days=1):
        return "discovered_recent"
    return "catchup"


def _noise(line: str) -> bool:
    line = line.strip().lower()
    return not line or line in {"[image: null]", "[image: none]"} or line.startswith(BOILERPLATE)


def classify_update(old: str, new: str) -> str:
    # Full content, never the truncated RSS excerpt. A one-line change can matter.
    changes, _, _ = unified_changes(old, new, len(old.splitlines()) + len(new.splitlines()))
    return "minor" if changes and all(_noise(line[1:]) for line in changes) else "content"


def write_editorial_feed(path: Path, events: list[Event], base_url: str, limit: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rss = ET.Element("rss", {"version": "2.0"})
    channel = ET.SubElement(rss, "channel")
    for key, text in {
        "title": "Apple Support — Veille éditoriale",
        "link": base_url or "https://support.apple.com/",
        "description": "Sélection FR/EN des fiches repérées et modifications substantielles. Les quatre flux exhaustifs restent disponibles.",
        "language": "fr-FR",
        "lastBuildDate": format_datetime(datetime.now(timezone.utc), usegmt=True),
    }.items():
        ET.SubElement(channel, key).text = text

    entries = []
    security: dict[tuple[str, str], list[Event]] = defaultdict(list)
    for event in events:
        # Start from activation, rather than relabelling or replaying historical events.
        signal = event.support_signal
        if not signal or signal == "minor":
            continue
        if event.kind == "new" and SECURITY.match(event.title):
            date_key = (publication_date(event.published_date) or date.fromisoformat(event.detected_at[:10])).isoformat()
            security[(event.detected_at, date_key)].append(event)
            continue
        locale = "FR" if event.locale == "fr-fr" else "EN"
        prefix = {"content": "MAJ", "discovered_undated": "REPÉRÉE", "discovered_recent": "REPÉRÉE RÉCENTE",
                  "catchup": "RATTRAPAGE"}.get(signal, "REPÉRÉE")
        date_line = f"<p>Date affichée par Apple : {html.escape(event.published_date)} (publication ou révision).</p>" if event.published_date else ""
        entries.append((event.detected_at, event.event_id, f"[{locale} · {prefix}] {event.title}",
                        event.url, date_line + _event_html(event, base_url)))
    for (detected_at, wave), group in security.items():
        # One item per newly collected batch, not a repeatedly rewritten daily GUID.
        links = "".join(f'<li>{html.escape(e.locale)} · <a href="{html.escape(e.url, quote=True)}">{html.escape(e.title)}</a></li>'
                        for e in sorted(group, key=lambda e: (e.locale, e.article_id)))
        identity = hashlib.sha256("|".join(sorted(e.event_id for e in group)).encode()).hexdigest()[:20]
        entries.append((detected_at, f"apple-support-editorial:security:{identity}",
                        f"[SÉCURITÉ] {len(group)} fiches repérées · date Apple {wave}",
                        "https://support.apple.com/fr-fr/100100", f"<ul>{links}</ul>"))
    for detected_at, guid, title, url, description in sorted(entries, reverse=True)[:limit]:
        item = ET.SubElement(channel, "item")
        ET.SubElement(item, "title").text = title
        ET.SubElement(item, "link").text = url
        ET.SubElement(item, "guid", {"isPermaLink": "false"}).text = guid
        ET.SubElement(item, "pubDate").text = format_datetime(datetime.fromisoformat(detected_at.replace("Z", "+00:00")))
        ET.SubElement(item, "description").text = description
    ET.indent(rss)
    path.write_bytes(ET.tostring(rss, encoding="utf-8", xml_declaration=True))
