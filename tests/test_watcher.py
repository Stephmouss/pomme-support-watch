import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from apple_support_watch.models import Article, Event
from apple_support_watch.watcher import Watcher


def make_article(text: str) -> Article:
    import hashlib

    markdown = f"# Test article\n\n{text}\n"
    return Article(
        url="https://support.apple.com/en-us/123456",
        article_id="123456",
        locale="en-us",
        title="Test article",
        description="Test description",
        markdown=markdown,
        content_hash=hashlib.sha256(markdown.encode()).hexdigest(),
    )


class WatcherTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.config = {
            "site_title": "Test Watch",
            "user_agent": "Test/1.0",
            "request_timeout_seconds": 2,
            "request_delay_seconds": 0,
            "bootstrap_batch_size": 10,
            "audit_batch_size": 0,
            "removal_confirmations": 2,
            "feed_item_limit": 10,
            "feed_diff_line_limit": 10,
            "sources": [
                {"locale": "en-us", "label": "English", "index": "https://example.test/index.xml"}
            ],
        }
        self.url = "https://support.apple.com/en-us/123456"

    def tearDown(self):
        self.temp.cleanup()

    def test_initializes_silently_then_emits_update(self):
        with patch("apple_support_watch.watcher.fetch_articles", return_value={self.url: "2026-01-01"}), patch.object(
            Watcher, "_fetch_article", return_value=make_article("First version")
        ):
            first = Watcher(self.root, self.config)
            first.run()
        self.assertEqual(first.created_events, [])
        self.assertTrue((self.root / "snapshots/en-us/123456.md").exists())

        with patch("apple_support_watch.watcher.fetch_articles", return_value={self.url: "2026-01-02"}), patch.object(
            Watcher, "_fetch_article", return_value=make_article("Second version")
        ):
            second = Watcher(self.root, self.config)
            second.run()
        self.assertEqual(len(second.created_events), 1)
        self.assertEqual(second.created_events[0].kind, "updated")
        self.assertEqual((second.created_events[0].added, second.created_events[0].removed), (1, 1))
        events = json.loads((self.root / "events/en-us.json").read_text())
        self.assertEqual(events[0]["kind"], "updated")
        feed = (self.root / "public/feeds/en-us-updated.xml").read_text()
        self.assertIn("[UPDATED] Test article", feed)
        self.assertIn("Second version", feed)
        self.assertTrue(any((self.root / "public/diffs/en-us/123456").glob("*.html")))

    def test_disappearance_is_tracked_without_an_event(self):
        with patch("apple_support_watch.watcher.fetch_articles", return_value={self.url: "2026-01-01"}), patch.object(
            Watcher, "_fetch_article", return_value=make_article("First version")
        ):
            Watcher(self.root, self.config).run()

        state_path = self.root / "state/en-us.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["sitemap_count"] = 0
        state_path.write_text(json.dumps(state), encoding="utf-8")

        for _ in range(2):
            with patch("apple_support_watch.watcher.fetch_articles", return_value={}):
                watcher = Watcher(self.root, self.config)
                watcher.run()

        self.assertEqual(watcher.created_events, [])
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertFalse(state["articles"][self.url]["active"])
        events = json.loads((self.root / "events/en-us.json").read_text(encoding="utf-8"))
        self.assertEqual(events, [])
        feed = (self.root / "public/feeds/en-us-updated.xml").read_text(encoding="utf-8")
        self.assertNotIn("REMOVED", feed)

    def test_search_recovers_recent_article_without_sitemap_or_duplicate(self):
        recent = "https://support.apple.com/en-us/149699"
        old = "https://support.apple.com/en-us/149168"
        wrong_locale = "https://support.apple.com/fr-fr/149699"
        def page(url, published):
            return (f'<link rel="canonical" href="{url}"><meta property="og:title" content="Example">'
                    '<article><p>A complete Support article about controlling access to specific folders on Mac.</p>'
                    f'</article><time itemprop="datePublished">{published}</time>')

        self.config["sources"].append(
            {"locale": "fr-fr", "label": "French", "index": "https://example.test/fr.xml"}
        )
        self.config["discovery_queries"] = ["Full Disk Access"]
        search = '<a class="rf-serp-support-title-link" href="' + recent + '">Recent</a>' + (
            '<a class="rf-serp-support-title-link" href="' + old + '">Old</a>')
        responses = {
            recent: page(recent, "November 16, 2026"),
            old: page(old, "November 1, 2026"),
            wrong_locale: page(recent, "November 16, 2026"),
            "https://support.apple.com/fr-fr/149168": page(old, "November 1, 2026"),
        }
        with patch("apple_support_watch.watcher.now_iso", return_value="2026-11-18T20:00:00Z"), patch(
            "apple_support_watch.watcher.fetch_articles", return_value={}
        ), patch("apple_support_watch.http.HttpClient.get_text",
                 side_effect=lambda url: search if "www.apple.com" in url else responses[url]):
            first = Watcher(self.root, self.config)
            first.run()
            second = Watcher(self.root, self.config)
            second.run()
            with patch("apple_support_watch.watcher.fetch_articles",
                       side_effect=[{recent: "2026-11-18"}, {}]):
                third = Watcher(self.root, self.config)
                third.run()

        self.assertEqual([(event.kind, event.url) for event in first.created_events], [("new", recent)])
        self.assertEqual(second.created_events + third.created_events, [])
        self.assertEqual((self.root / "public/feeds/en-us-new.xml").read_text().count("[NEW]"), 1)
        self.assertNotIn("[NEW]", (self.root / "public/feeds/fr-fr-new.xml").read_text())

    def test_recovers_index_links_and_french_search_without_duplicate(self):
        hub = "https://support.apple.com/en-us/100100"
        tvos = "https://support.apple.com/en-us/149721"
        stale = "https://support.apple.com/en-us/149524"
        french = "https://support.apple.com/fr-fr/149999"
        search_url = "https://www.apple.com/fr/search/Cartes?src=globalnav&tab=support"
        self.config["sources"].append(
            {"locale": "fr-fr", "label": "French", "index": "https://example.test/fr.xml"}
        )
        self.config.update(discovery_hubs=[hub], localized_discovery_queries={"fr-fr": ["Cartes"]})

        def page(url, published):
            return (f'<link rel="canonical" href="{url}"><meta property="og:title" content="Example">'
                    '<article><p>A complete Support article with enough text to store and emit a snapshot.</p>'
                    f'</article><time itemprop="datePublished">{published}</time>')

        responses = {
            hub: '<main><a href="/en-us/149721?device-type=appletv">tvOS</a>'
                 '<a href="/en-us/149524">Old update</a></main>',
            search_url: f'<a class="rf-serp-support-title-link" href="{french}">Cartes</a>',
            tvos: page(tvos, "November 13, 2026"),
            stale: page(stale, "October 26, 2026"),
            french: page(french, "1er décembre 2026"),
            # Missing translated pages can redirect to the original.
            tvos.replace("en-us", "fr-fr"): page(tvos, "November 13, 2026"),
        }
        with patch("apple_support_watch.watcher.now_iso", return_value="2026-12-04T18:00:00Z"), patch(
            "apple_support_watch.watcher.fetch_articles", return_value={}
        ), patch("apple_support_watch.http.HttpClient.get_text", side_effect=responses.__getitem__):
            first = Watcher(self.root, self.config)
            first.run()
            second = Watcher(self.root, self.config)
            second.run()
            with patch("apple_support_watch.watcher.fetch_articles",
                       side_effect=[{tvos: "2026-12-04"}, {}]):
                third = Watcher(self.root, self.config)
                third.run()

        self.assertEqual([(event.kind, event.url) for event in first.created_events],
                         [("new", tvos), ("new", french)])
        self.assertEqual(second.created_events + third.created_events, [])
        self.assertEqual((self.root / "public/feeds/en-us-new.xml").read_text().count("[NEW]"), 1)
        self.assertEqual((self.root / "public/feeds/fr-fr-new.xml").read_text().count("[NEW]"), 1)
        self.assertNotIn("[UPDATED]", (self.root / "public/feeds/en-us-updated.xml").read_text())

    def test_migrates_device_variants_and_keeps_one_canonical_event(self):
        variant_urls = [
            self.url,
            f"{self.url}?device-type=iphone",
            f"{self.url}?device-type=ipad",
            f"{self.url}?device-type=mac",
        ]
        state = {
            "initialized": "2026-01-01T00:00:00Z",
            "sitemap_count": len(variant_urls),
            "articles": {
                url: {
                    "url": url,
                    "article_id": "123456",
                    "active": True,
                    "baselined": True,
                    "new_pending": False,
                    "hash": "old-hash",
                    "last_checked": "2026-01-01T00:00:00Z",
                    "sitemap_lastmod": "2026-01-01",
                }
                for url in variant_urls
            },
        }
        (self.root / "state").mkdir()
        (self.root / "state/en-us.json").write_text(json.dumps(state), encoding="utf-8")
        (self.root / "events").mkdir()
        events = [
            Event(
                event_id=f"event-{index}",
                kind="updated",
                locale="en-us",
                article_id="123456",
                title="Test article",
                url=url,
                detected_at="2026-01-02T00:00:00Z",
                added=10 if url == self.url else 1,
                removed=8 if url == self.url else 1,
            ).as_dict()
            for index, url in enumerate(variant_urls)
        ]
        (self.root / "events/en-us.json").write_text(json.dumps(events), encoding="utf-8")

        with patch("apple_support_watch.watcher.fetch_articles", return_value={self.url: "2026-01-01"}), patch.object(
            Watcher, "_fetch_article", return_value=make_article("Canonical version")
        ):
            Watcher(self.root, self.config).run()

        migrated_state = json.loads((self.root / "state/en-us.json").read_text(encoding="utf-8"))
        self.assertEqual(list(migrated_state["articles"]), [self.url])
        self.assertTrue(migrated_state["articles"][self.url]["baselined"])
        migrated_events = json.loads((self.root / "events/en-us.json").read_text(encoding="utf-8"))
        self.assertEqual(len(migrated_events), 1)
        self.assertEqual(migrated_events[0]["url"], self.url)
        feed = (self.root / "public/feeds/en-us-updated.xml").read_text(encoding="utf-8")
        self.assertEqual(feed.count("[UPDATED] Test article"), 1)

    def test_normalizes_url_of_a_retained_historical_event(self):
        variant = Event(
            event_id="variant-only",
            kind="updated",
            locale="en-us",
            article_id="123456",
            title="Test article",
            url=f"{self.url}?device-type=windows-pc",
            detected_at="2026-01-02T00:00:00Z",
        )
        events = Watcher._deduplicate_events([variant])
        self.assertEqual(events[0].url, self.url)


if __name__ == "__main__":
    unittest.main()
