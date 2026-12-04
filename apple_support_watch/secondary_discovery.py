"""Small first-party and externally discovered Apple Support candidate sets."""
from datetime import date, timedelta
import re
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree as ET

from bs4 import BeautifulSoup

from .discovery import merge_candidates

NEWSROOM_FEEDS = (
    "https://www.apple.com/newsroom/rss-feed.rss",
    "https://www.apple.com/fr/newsroom/rss-feed.rss",
)
ATOM = {"a": "http://www.w3.org/2005/Atom"}
SUPPORT_PATH = re.compile(r"/(?:[a-z]{2}-[a-z]{2}/)?([0-9]{6})/?")
AUDIT_URL = re.compile(r"https://support\.apple\.com/(?:en-us|fr-fr)/[0-9]{6}")
STORY_URL = re.compile(r"https://www\.apple\.com/(?:fr/)?newsroom/[0-9]{4}/[0-9]{2}/[a-z0-9-]+/?")


def iso_day(value) -> date | None:
    try:
        return date.fromisoformat(value)
    except (ValueError, TypeError):
        return None


def newsroom_candidates(client, cache: dict, today: date) -> tuple[list[str], dict[str, str]]:
    errors = {}
    groups = []
    for feed in NEWSROOM_FEEDS:
        previous = cache.get(feed, {})
        if previous.get("checked_on") == today.isoformat():
            groups.append(previous["ids"])
            errors.update(previous.get("errors", {}))
            continue
        try:
            root = ET.fromstring(client.get_text(feed))
            if root.tag != f"{{{ATOM['a']}}}feed":
                raise ValueError("Format Atom inattendu")
            stories = {}
            for entry in root.findall("a:entry", ATOM):
                stamp = entry.findtext("a:published", namespaces=ATOM) or entry.findtext("a:updated", "", ATOM)
                published = iso_day(stamp[:10])
                if not published or not today - timedelta(days=14) <= published <= today + timedelta(days=1):
                    continue
                for item in entry.findall("a:link", ATOM):
                    url = item.get("href", "")
                    if STORY_URL.fullmatch(url):
                        stories[url] = published
        except Exception as exc:
            errors[feed] = str(exc)
            # Do not mark the day complete when the feed could not be read.
            continue
        ids = {}
        story_errors = {}
        for url in sorted(stories, key=stories.__getitem__, reverse=True)[:10]:
            try:
                soup = BeautifulSoup(client.get_text(url), "html.parser")
                for link in soup.select("main a[href], article a[href]"):
                    parsed = urlsplit(urljoin(url, link["href"]))
                    match = SUPPORT_PATH.fullmatch(parsed.path)
                    if parsed.scheme == "https" and parsed.netloc == "support.apple.com" and match:
                        ids[match[1]] = None
            except Exception as exc:
                story_errors[url] = str(exc)
        cache[feed] = {"checked_on": today.isoformat(), "ids": list(ids), "errors": story_errors}
        errors.update(story_errors)
        groups.append(list(ids))
    return merge_candidates(*groups), errors


def web_audit_urls(entries, today: date) -> list[str]:
    """Accept only dated direct links to the two canonical markets, with a short TTL."""
    if not isinstance(entries, list):
        return []
    urls = {}
    for entry in entries[:40]:
        if not isinstance(entry, dict):
            continue
        url = entry.get("url")
        observed = iso_day(entry.get("observed_on"))
        if isinstance(url, str) and AUDIT_URL.fullmatch(url) and observed:
            if today - timedelta(days=10) <= observed <= today:
                urls[url] = None
    return list(urls)
