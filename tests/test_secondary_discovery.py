from datetime import date
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from apple_support_watch.secondary_discovery import NEWSROOM_FEEDS, newsroom_candidates, web_audit_urls
from apple_support_watch.watcher import Watcher
from test_watcher import make_article


class SecondaryDiscoveryTests(unittest.TestCase):
    def test_atom_links_include_unlocalized_support_urls(self):
        story = "https://www.apple.com/newsroom/2026/11/replay/"
        atom = f"""<feed xmlns="http://www.w3.org/2005/Atom"><entry>
          <published>2026-11-30T12:00:00Z</published><link href="{story}"/>
          <link href="https://example.test/newsroom/2026/11/replay/"/>
          </entry></feed>"""
        html = """<main><a href="https://support.apple.com/149167/">Replay</a>
          <a href="https://support.apple.com/en-us/149167">same ID</a>
          <a href="https://support.apple.com.example.test/222222">wrong site</a></main>
          <footer><a href="https://support.apple.com/333333">navigation</a></footer>"""
        with patch("apple_support_watch.http.HttpClient.get_text",
                   side_effect={**dict.fromkeys(NEWSROOM_FEEDS, atom), story: html}.__getitem__) as get:
            from apple_support_watch.http import HttpClient
            client = HttpClient("Test")
            cache = {}
            self.assertEqual(newsroom_candidates(client, cache, date(2026, 12, 4)), (["149167"], {}))
            self.assertEqual(get.call_count, 4)
            self.assertEqual(newsroom_candidates(client, cache, date(2026, 12, 4)), (["149167"], {}))
            self.assertEqual(get.call_count, 4)

    def test_weekly_input_is_bounded_and_validated(self):
        valid = "https://support.apple.com/en-us/149167"
        entries = [
            {"url": valid, "observed_on": "2026-12-01"},
            {"url": valid, "observed_on": "2026-12-01"},
            {"url": "https://support.apple.com/fr-fr/149167", "observed_on": "2026-11-20"},
            {"url": "https://support.apple.com/en-gb/149167", "observed_on": "2026-12-01"},
            {"url": "https://example.test/en-us/149167", "observed_on": "2026-12-01"},
        ]
        self.assertEqual(web_audit_urls(entries, date(2026, 12, 4)), [valid])

    def test_secondary_signals_use_existing_new_and_updated_feeds(self):
        locale = "en-us"
        known = "https://support.apple.com/en-us/123456"
        new = "https://support.apple.com/en-us/149167"
        redirect = "https://support.apple.com/en-us/149168"
        date_key = "2026-12-04"
        config = {
            "site_title": "Watcher", "user_agent": "Test", "request_timeout_seconds": 2,
            "request_delay_seconds": 0, "bootstrap_batch_size": 5, "audit_batch_size": 0,
            "removal_confirmations": 2, "feed_item_limit": 20, "feed_diff_line_limit": 10,
            "newsroom_discovery": True,
            "sources": [{"locale": locale, "label": "English", "index": "https://example.test/index.xml"}],
        }

        def page(canonical, title):
            return (f'<link rel="canonical" href="{canonical}"><meta property="og:title" content="{title}">'
                    '<article><p>Real content with enough material to save a useful Apple Support snapshot.</p>'
                    '</article><time itemprop="datePublished">November 30, 2026</time>')

        with tempfile.TemporaryDirectory() as tmp, patch(
            "apple_support_watch.watcher.fetch_articles", return_value={known: "2026-10-19"}
        ):
            root = Path(tmp)
            with patch("apple_support_watch.watcher.now_iso", return_value="2026-12-03T08:00:00Z"), patch(
                "apple_support_watch.watcher.newsroom_candidates", return_value=([], {})
            ), patch.object(Watcher, "_fetch_article", return_value=make_article("Previously seen.")):
                Watcher(root, config).run()

            (root / "config").mkdir()
            (root / "config/web-audit.json").write_text(json.dumps([
                {"url": u, "observed_on": date_key} for u in (known, new, redirect)
            ]))
            responses = {known: page(known, "Known article"), new: page(new, "Podcasts Replay"),
                         redirect: page(new, "Redirect")}
            with patch("apple_support_watch.watcher.now_iso", side_effect=[
                "2026-12-04T08:00:00Z", "2026-12-04T10:00:00Z", "2026-12-05T08:00:00Z"
            ]), patch("apple_support_watch.watcher.newsroom_candidates", return_value=(["149167"], {})), patch(
                "apple_support_watch.http.HttpClient.get_text", side_effect=responses.__getitem__
            ) as get:
                first = Watcher(root, config)
                first.run()
                second = Watcher(root, config)
                second.run()
                self.assertEqual(get.call_count, 3)  # Newsroom + web overlap is fetched once.
                third = Watcher(root, config)
                third.run()

            self.assertEqual({(event.kind, event.url) for event in first.created_events},
                             {("new", new), ("updated", known)})
            self.assertEqual(second.created_events + third.created_events, [])
            self.assertIn("Podcasts Replay", (root / "public/feeds/en-us-new.xml").read_text())
            self.assertIn("Known article", (root / "public/feeds/en-us-updated.xml").read_text())
            self.assertTrue(list((root / "public/diffs/en-us/123456").glob("*.html")))
