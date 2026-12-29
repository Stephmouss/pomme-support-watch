from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .audit import age_hours, freshness, retry_due, record_failure, record_success, select_content_audit
from .diffing import unified_changes, write_html_diff
from .discovery import linked_candidates, merge_candidates, publication_date, search_candidates
from .editorial import classify_new, classify_update, write_editorial_feed
from .extract import article_id_from_url, extract_article
from .feeds import write_feed
from .http import HttpClient
from .models import Article, Event, Source
from .site import write_index
from .secondary_discovery import newsroom_candidates, web_audit_urls
from .sitemaps import canonical_article_url, fetch_articles
from .thematic import ThematicWatcher


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(path)


class Watcher:
    def __init__(self, root: Path, config: dict[str, Any], dry_run: bool = False) -> None:
        self.root = root
        self.config = config
        self.dry_run = dry_run
        self.state_dir = root / "state"
        self.snapshot_dir = root / "snapshots"
        self.event_dir = root / "events"
        self.public_dir = root / "public"
        self.site_url = os.getenv("SITE_URL", "").rstrip("/")
        self.client = HttpClient(
            config["user_agent"], config["request_timeout_seconds"], config["request_delay_seconds"]
        )
        self.created_events: list[Event] = []
        self.attempted_urls: set[str] = set()

    def _state_path(self, locale: str) -> Path:
        return self.state_dir / f"{locale}.json"

    def _snapshot_path(self, locale: str, article_id: str) -> Path:
        return self.snapshot_dir / locale / f"{article_id}.md"

    def _events_path(self, locale: str) -> Path:
        return self.event_dir / f"{locale}.json"

    def _load_events(self, locale: str) -> list[Event]:
        events = [Event.from_dict(item) for item in load_json(self._events_path(locale), [])]
        return self._deduplicate_events(
            [event for event in events if event.kind in {"new", "updated"}]
        )

    @staticmethod
    def _event_preference(event: Event) -> tuple[int, int]:
        canonical = canonical_article_url(event.url)
        return (int(event.url == canonical), event.added + event.removed)

    @classmethod
    def _deduplicate_events(cls, events: list[Event]) -> list[Event]:
        result: list[Event] = []
        indexes: dict[tuple[str, ...], int] = {}
        event_ids: set[str] = set()
        for event in events:
            if event.event_id in event_ids:
                continue
            key = (event.kind, event.locale, event.article_id, event.detected_at)
            if key not in indexes:
                indexes[key] = len(result)
                result.append(event)
                event_ids.add(event.event_id)
                continue
            index = indexes[key]
            existing = result[index]
            if cls._event_preference(event) > cls._event_preference(existing):
                event_ids.discard(existing.event_id)
                result[index] = event
                event_ids.add(event.event_id)
        for event in result:
            event.url = canonical_article_url(event.url)
        return result

    @staticmethod
    def _normalize_state(state: dict[str, Any]) -> bool:
        records = state.setdefault("articles", {})
        grouped: dict[str, list[tuple[str, dict[str, Any]]]] = {}
        for key, original in records.items():
            record = dict(original)
            source_url = record.get("url") or key
            canonical = canonical_article_url(source_url)
            grouped.setdefault(canonical, []).append((source_url, record))

        normalized: dict[str, dict[str, Any]] = {}
        migrated = False
        for canonical, candidates in grouped.items():
            if len(candidates) > 1 or candidates[0][0] != canonical or canonical not in records:
                migrated = True
            source_url, record = max(
                candidates,
                key=lambda item: (
                    item[0] == canonical,
                    bool(item[1].get("baselined")),
                    item[1].get("last_checked") or "",
                ),
            )
            record["url"] = canonical
            record["article_id"] = article_id_from_url(canonical)
            if len(candidates) > 1:
                # All variants share one snapshot path. Rebuild it from the
                # canonical page without emitting a synthetic update.
                record["baselined"] = False
                record["new_pending"] = False
                record["last_checked"] = ""
                record.pop("last_content_success", None)
                record.pop("retry_after", None)
            normalized[canonical] = record

        if migrated:
            state["articles"] = normalized
            state["canonical_urls"] = True
        return migrated

    def _save_events(self, locale: str, events: list[Event]) -> None:
        save_json(self._events_path(locale), [event.as_dict() for event in events[:1000]])

    def _fetch_article(self, url: str, locale: str):
        return extract_article(self.client.get_text(url), url, locale)

    def _event_id(self, kind: str, locale: str, article_id: str, marker: str) -> str:
        digest = hashlib.sha256(f"{kind}|{locale}|{article_id}|{marker}".encode()).hexdigest()[:16]
        return f"apple-support-watch:{locale}:{article_id}:{kind}:{digest}"

    def _counterpart(self, states: dict[str, dict], locale: str, article_id: str) -> str | None:
        other = "fr-fr" if locale == "en-us" else "en-us"
        for url, record in states.get(other, {}).get("articles", {}).items():
            if record.get("article_id") == article_id and record.get("active", True):
                return url
        return None

    def _content_due(self, record: dict, timestamp: str) -> bool:
        return record["url"] not in self.attempted_urls and retry_due(record, timestamp)

    def _record_new(self, source: Source, record: dict, lastmod: str | None, timestamp: str,
                    article: Article | None = None) -> Event | None:
        self.attempted_urls.add(record["url"])
        try:
            article = article or self._fetch_article(record["url"], source.locale)
        except Exception as exc:
            record_failure(record, timestamp, exc)
            return None
        record_success(record, timestamp)
        snapshot = self._snapshot_path(source.locale, article.article_id)
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        if not self.dry_run:
            snapshot.write_text(article.markdown, encoding="utf-8")
        record.update(
            {
                "article_id": article.article_id,
                "title": article.title,
                "description": article.description,
                "hash": article.content_hash,
                "baselined": True,
                "last_checked": timestamp,
                "published_date": article.published_date,
                "last_error": None,
                "new_pending": False,
            }
        )
        return Event(
            event_id=self._event_id("new", source.locale, article.article_id, article.content_hash),
            kind="new",
            locale=source.locale,
            article_id=article.article_id,
            title=article.title,
            url=article.url,
            detected_at=timestamp,
            sitemap_lastmod=lastmod,
            published_date=article.published_date,
            description=article.description,
            support_signal=classify_new(article.published_date, timestamp),
        )

    def _discover_recent(self, source: Source, state: dict, ids: list[str], timestamp: str,
                         events: list[Event], *, days: int = 14, batch_size: int | None = None) -> None:
        today = date.fromisoformat(timestamp[:10])
        cutoff = today - timedelta(days=days)
        records = state["articles"]
        deferred = state.setdefault("discovery_retry_after", {})
        for url in list(deferred):
            if deferred[url] <= today.isoformat():
                del deferred[url]

        urls = [f"https://support.apple.com/{source.locale}/{article_id}" for article_id in ids]
        secondary_retries = state.get("secondary_retries", {})
        unseen = [url for url in urls if url not in records and url not in deferred
                  and retry_due(secondary_retries.get(url, {}), timestamp)]
        limit = int(self.config.get("discovery_batch_size", 30)) if batch_size is None else batch_size
        for url in [u for u in unseen if u not in self.attempted_urls][:limit]:
            self.attempted_urls.add(url)
            try:
                article = extract_article(self.client.get_text(url), url, source.locale, verify_canonical=True)
            except Exception:
                deferred[url] = (today + timedelta(days=1)).isoformat()
                continue
            published = publication_date(article.published_date)
            if published is None or not cutoff <= published <= today + timedelta(days=1):
                deferred[url] = (today + timedelta(days=7)).isoformat()
                continue
            record = {"url": url, "first_seen": timestamp, "active": True, "missing_count": 0,
                      "outside_sitemap": True}
            event = self._record_new(source, record, None, timestamp, article=article)
            if event:
                records[url] = record
                events.insert(0, event)
                self.created_events.append(event)

    def _check_secondary(self, source: Source, state: dict, urls: list[str], timestamp: str,
                         events: list[Event], initial: bool) -> None:
        today = date.fromisoformat(timestamp[:10])
        checked = state.setdefault("secondary_checked", {})
        retries = state.setdefault("secondary_retries", {})
        for url, day in list(checked.items()):
            if day != today.isoformat():
                del checked[url]
        # Unknown candidate failures need retry state too. Bound their lifetime.
        for url, record in list(retries.items()):
            attempted = age_hours(record.get("last_attempt"), timestamp)
            if attempted is not None and attempted > 35 * 24:
                del retries[url]

        records = state["articles"]
        budget = 12
        for url in urls:
            record = records.get(url)
            retry_record = record if record is not None else retries.get(url, {})
            if url in checked or url in self.attempted_urls or not retry_due(retry_record, timestamp):
                continue
            if budget == 0:
                break
            budget -= 1
            self.attempted_urls.add(url)
            try:
                article = extract_article(self.client.get_text(url), url, source.locale, verify_canonical=True)
            except Exception as exc:
                record_failure(retry_record, timestamp, exc)
                if record is None:
                    retries[url] = retry_record
                continue
            checked[url] = today.isoformat()
            retries.pop(url, None)
            published = publication_date(article.published_date)
            # Known pages may have changed without a recent publisher date.
            if record and not record.get("new_pending"):
                if not record.get("active", True):
                    record.update(active=True, missing_count=0, outside_sitemap=True)
                event = self._check_content(source, record, timestamp, emit=not initial, article=article)
            else:
                if record is None and (published is None or not today - timedelta(days=14) <= published <= today + timedelta(days=1)):
                    continue
                record = record or {"url": url, "first_seen": timestamp, "active": True,
                                    "missing_count": 0, "outside_sitemap": True}
                event = self._record_new(source, record, record.get("sitemap_lastmod"), timestamp, article=article)
                records[url] = record
            if event:
                events.insert(0, event)
                self.created_events.append(event)

    def _check_content(self, source: Source, record: dict, timestamp: str, emit: bool = True,
                       *, article: Article | None = None) -> Event | None:
        self.attempted_urls.add(record["url"])
        try:
            article = article or self._fetch_article(record["url"], source.locale)
        except Exception as exc:
            record_failure(record, timestamp, exc)
            return None
        record_success(record, timestamp)
        snapshot = self._snapshot_path(source.locale, article.article_id)
        old = snapshot.read_text(encoding="utf-8") if snapshot.exists() else ""
        old_hash = record.get("hash")
        changed = bool(old and old_hash and article.content_hash != old_hash)
        record.update(
            {
                "article_id": article.article_id,
                "title": article.title,
                "description": article.description,
                "hash": article.content_hash,
                "baselined": True,
                "last_checked": timestamp,
                "published_date": article.published_date,
                "last_error": None,
            }
        )
        if not self.dry_run:
            snapshot.parent.mkdir(parents=True, exist_ok=True)
            snapshot.write_text(article.markdown, encoding="utf-8")
        if not changed or not emit:
            return None
        excerpt, added, removed = unified_changes(
            old, article.markdown, int(self.config["feed_diff_line_limit"])
        )
        stamp = timestamp.replace(":", "-")
        relative = f"diffs/{source.locale}/{article.article_id}/{stamp}.html"
        if not self.dry_run:
            write_html_diff(self.public_dir / relative, old, article.markdown, article.title, article.url)
        return Event(
            event_id=self._event_id("updated", source.locale, article.article_id, article.content_hash),
            kind="updated",
            locale=source.locale,
            article_id=article.article_id,
            title=article.title,
            url=article.url,
            detected_at=timestamp,
            sitemap_lastmod=record.get("sitemap_lastmod"),
            published_date=article.published_date,
            description=article.description,
            added=added,
            removed=removed,
            diff_excerpt=excerpt,
            diff_page=relative,
            support_signal=classify_update(old, article.markdown),
        )

    def run(self) -> dict[str, Any]:
        timestamp = now_iso()
        self.attempted_urls.clear()
        sources = [Source(**item) for item in self.config["sources"]]
        states = {source.locale: load_json(self._state_path(source.locale), {}) for source in sources}
        fetched_maps: dict[str, dict[str, str | None]] = {}
        sitemap_errors: dict[str, str] = {}

        for source in sources:
            # One failed locale must not erase the other locale's progress
            # or count as evidence that articles were removed.
            try:
                fetched_maps[source.locale] = fetch_articles(self.client, source.index, source.locale)
            except Exception as exc:
                sitemap_errors[source.locale] = str(exc)

        candidate_ids, discovery_errors = search_candidates(self.client, self.config.get("discovery_queries", []))
        localized: dict[str, list[str]] = {}
        for source in sources:
            queries = self.config.get("localized_discovery_queries", {}).get(source.locale, [])
            if queries:
                ids, errors = search_candidates(self.client, queries, source.locale)
                localized[source.locale] = ids
                discovery_errors.update({f"{source.locale}: {query}": error for query, error in errors.items()})
        linked_ids, hub_errors = linked_candidates(self.client, self.config.get("discovery_hubs", []))
        discovery_errors.update(hub_errors)
        today = date.fromisoformat(timestamp[:10])
        newsroom_ids = []
        if self.config.get("newsroom_discovery"):
            cache_path = self.state_dir / "newsroom-discovery.json"
            cache = load_json(cache_path, {})
            newsroom_ids, newsroom_errors = newsroom_candidates(self.client, cache, today)
            discovery_errors.update(newsroom_errors)
            if not self.dry_run:
                save_json(cache_path, cache)
        audit_file = self.root / "config" / "web-audit.json"
        try:
            audit_urls = web_audit_urls(load_json(audit_file, []), today)
        except (ValueError, OSError) as exc:
            audit_urls = []
            discovery_errors["web-audit"] = str(exc)

        for source in sources:
            current = fetched_maps.get(source.locale)
            state = states[source.locale]
            state["last_sitemap_attempt"] = timestamp
            migrated = self._normalize_state(state)
            initial = not bool(state.get("initialized"))
            previous_count = int(state.get("sitemap_count", 0))
            if migrated:
                # The old count included several device-type variants of the
                # same article and cannot be compared with the canonical count.
                previous_count = 0
            if current is not None and previous_count and len(current) < previous_count * 0.8:
                sitemap_errors[source.locale] = (
                    f"Refusing unusually large sitemap shrink for {source.locale}: "
                    f"{previous_count} to {len(current)}"
                )
                current = None
            if current is None:
                state["last_sitemap_error"] = sitemap_errors[source.locale]
            else:
                state["last_sitemap_error"] = None
                state["last_success"] = timestamp
                state["last_sitemap_success"] = timestamp
                state["sitemap_count"] = len(current)
            records = state.setdefault("articles", {})
            events = self._load_events(source.locale)

            if current is None:
                # A failed sitemap does not create, reactivate or retire records.
                pass
            elif initial:
                for url, lastmod in current.items():
                    records[url] = {
                        "url": url,
                        "article_id": article_id_from_url(url),
                        "sitemap_lastmod": lastmod,
                        "first_seen": timestamp,
                        "active": True,
                        "missing_count": 0,
                        "baselined": False,
                        "new_pending": False,
                    }
                state["initialized"] = timestamp
            else:
                for url, lastmod in current.items():
                    if url not in records:
                        record = {
                            "url": url,
                            "article_id": article_id_from_url(url),
                            "sitemap_lastmod": lastmod,
                            "first_seen": timestamp,
                            "active": True,
                            "missing_count": 0,
                            "baselined": False,
                            "new_pending": True,
                        }
                        records[url] = record
                        event = self._record_new(source, record, lastmod, timestamp)
                        if event:
                            events.insert(0, event)
                            self.created_events.append(event)
                    else:
                        record = records[url]
                        prior_lastmod = record.get("sitemap_lastmod")
                        record["active"] = True
                        record.pop("outside_sitemap", None)
                        record["missing_count"] = 0
                        record["sitemap_lastmod"] = lastmod
                        if record.get("new_pending") and self._content_due(record, timestamp):
                            event = self._record_new(source, record, lastmod, timestamp)
                            if event:
                                events.insert(0, event)
                                self.created_events.append(event)
                        elif record.get("new_pending"):
                            continue
                        elif lastmod != prior_lastmod:
                            if not self._content_due(record, timestamp):
                                record["sitemap_lastmod"] = prior_lastmod
                                continue
                            event = self._check_content(source, record, timestamp, emit=True)
                            if record.get("last_error"):
                                record["sitemap_lastmod"] = prior_lastmod
                            if event:
                                events.insert(0, event)
                                self.created_events.append(event)

                confirmations = int(self.config["removal_confirmations"])
                for url, record in records.items():
                    if url in current or record.get("outside_sitemap") or not record.get("active", True):
                        continue
                    record["missing_count"] = int(record.get("missing_count", 0)) + 1
                    if record["missing_count"] >= confirmations:
                        record["active"] = False

            # Build initial snapshots progressively, newest sitemap dates first.
            pending = [
                record
                for record in records.values()
                if record.get("active", True)
                and not record.get("baselined")
                and not record.get("new_pending")
                and self._content_due(record, timestamp)
            ]
            pending.sort(key=lambda item: item.get("sitemap_lastmod") or "", reverse=True)
            for record in pending[: int(self.config["bootstrap_batch_size"])]:
                self._check_content(source, record, timestamp, emit=False)

            prefix = f"https://support.apple.com/{source.locale}/"
            signal_urls = merge_candidates([url for url in audit_urls if url.startswith(prefix)],
                                           [prefix + article_id for article_id in newsroom_ids])
            if signal_urls or state.get("secondary_checked"):
                self._check_secondary(source, state, signal_urls, timestamp, events, initial)

            # Rotate a small content audit independently of sitemap lastmod.
            audited = [
                record
                for record in records.values()
                if record.get("active", True)
                and record.get("baselined")
                and self._content_due(record, timestamp)
            ]
            audit_budget = int(self.config["audit_batch_size"])
            hot_budget = int(self.config.get("audit_hot_batch_size", 0))
            for record in select_content_audit(audited, timestamp, audit_budget, hot_budget):
                event = self._check_content(source, record, timestamp, emit=not initial)
                if event:
                    events.insert(0, event)
                    self.created_events.append(event)

            # Official indexes have their own budget and a longer recovery window.
            if linked_ids:
                self._discover_recent(source, state, linked_ids, timestamp, events, days=35, batch_size=12)
            ids = merge_candidates(localized.get(source.locale, []), candidate_ids)
            if ids:
                self._discover_recent(source, state, ids, timestamp, events)
            if not self.dry_run:
                save_json(self._state_path(source.locale), state)
                self._save_events(source.locale, events)

        # Add cross-language links after both states are current.
        for locale in states:
            events = self._load_events(locale) if not self.dry_run else []
            for event in events:
                event.counterpart_url = self._counterpart(states, locale, event.article_id)
            if not self.dry_run:
                self._save_events(locale, events)

        # Keep the last complete sitemap collection distinct from today's attempt.
        previous_status = load_json(self.public_dir / "status.json", {})
        status = {"last_success": timestamp if not sitemap_errors else previous_status.get("last_success"),
                  "last_attempt": timestamp, "sitemap_complete": not sitemap_errors, "sources": {},
                  "discovery": {"candidates": len(candidate_ids),
                                "localized_candidates": {locale: len(ids) for locale, ids in localized.items()},
                                "index_candidates": len(linked_ids),
                                "newsroom_candidates": len(newsroom_ids),
                                "web_audit_candidates": len(audit_urls), "errors": discovery_errors}}
        for source in sources:
            records = states[source.locale].get("articles", {})
            state = states[source.locale]
            active = [r for r in records.values() if r.get("active", True)]
            last_sitemap_success = state.get("last_sitemap_success") or state.get("last_success")
            status["sources"][source.locale] = {
                "last_sitemap_attempt": timestamp,
                "last_sitemap_success": last_sitemap_success,
                "sitemap_lag_hours": age_hours(last_sitemap_success, timestamp),
                "sitemap_error": sitemap_errors.get(source.locale),
                "secondary_errors": len(state.get("secondary_retries", {})),
                **freshness(active, timestamp),
                "active": sum(1 for record in records.values() if record.get("active", True)),
                "baselined": sum(1 for record in records.values() if record.get("baselined")),
                "pending": sum(1 for record in records.values() if record.get("active", True) and not record.get("baselined")),
            }
            if not self.dry_run:
                events = self._load_events(source.locale)
                new_events = [event for event in events if event.kind == "new"]
                updated_events = [event for event in events if event.kind == "updated"]
                label = "FR" if source.locale == "fr-fr" else "EN"
                write_feed(
                    self.public_dir / "feeds" / f"{source.locale}-new.xml",
                    new_events,
                    f"Apple Support {label} — New articles",
                    self.site_url,
                    int(self.config["feed_item_limit"]),
                )
                write_feed(
                    self.public_dir / "feeds" / f"{source.locale}-updated.xml",
                    updated_events,
                    f"Apple Support {label} — Updated articles",
                    self.site_url,
                    int(self.config["feed_item_limit"]),
                )
        if not self.dry_run:
            editorial_events = [event for source in sources for event in self._load_events(source.locale)]
            write_editorial_feed(self.public_dir / "feeds" / "support-editorial.xml", editorial_events,
                                 self.site_url, int(self.config["feed_item_limit"]))
        thematic = ThematicWatcher(
            self.root, self.config, self.client, self.site_url, dry_run=self.dry_run
        )
        status["themes"] = thematic.run(timestamp)
        self.created_events.extend(thematic.created_events)
        if not self.dry_run:
            write_index(self.public_dir, status, self.config["site_title"])
        return status
