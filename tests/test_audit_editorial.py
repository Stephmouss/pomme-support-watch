import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

from apple_support_watch.audit import freshness, select_content_audit
from apple_support_watch.editorial import classify_new, classify_update, write_editorial_feed
from apple_support_watch.models import Event
from apple_support_watch.watcher import Watcher
from test_watcher import make_article


class ContentAuditTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.config = {
            "site_title": "Test Watch", "user_agent": "Test/1.0", "request_timeout_seconds": 2,
            "request_delay_seconds": 0, "bootstrap_batch_size": 5, "audit_batch_size": 1,
            "removal_confirmations": 2, "feed_item_limit": 40, "feed_diff_line_limit": 80,
            "sources": [
                {"locale": "en-us", "label": "English", "index": "https://example.test/index.xml"},
            ],
        }
        self.url = "https://support.apple.com/en-us/123456"

    def tearDown(self):
        self.temp.cleanup()

    def run_at(self, timestamp, sitemap, article=None, error=None):
        with patch("apple_support_watch.watcher.now_iso", return_value=timestamp), patch(
            "apple_support_watch.watcher.fetch_articles",
            side_effect=sitemap if isinstance(sitemap, Exception) else None,
            return_value=None if isinstance(sitemap, Exception) else sitemap,
        ), patch.object(Watcher, "_fetch_article", return_value=article, side_effect=error) as fetch:
            watcher = Watcher(self.root, self.config)
            result = watcher.run()
            return watcher, result, fetch.call_count

    def state(self):
        return json.loads((self.root / "state/en-us.json").read_text())

    def test_failure_retains_last_success_and_backoff_does_not_starve_queue(self):
        sitemap = {self.url: "2026-01-01"}
        self.run_at("2026-12-01T04:00:00Z", sitemap, make_article("Original content"))
        _, result, calls = self.run_at("2026-12-29T04:00:00Z", sitemap, error=RuntimeError("404"))
        self.assertEqual(calls, 1)
        record = self.state()["articles"][self.url]
        self.assertEqual(record["last_checked"], "2026-12-01T04:00:00Z")
        self.assertEqual(record["last_attempt"], "2026-12-29T04:00:00Z")
        self.assertEqual(result["sources"]["en-us"]["content_errors"], 1)
        self.assertEqual(result["sources"]["en-us"]["retry_deferred"], 1)
        _, _, calls = self.run_at("2026-12-29T06:00:00Z", sitemap, error=RuntimeError("404"))
        self.assertEqual(calls, 0)
        _, _, calls = self.run_at("2026-12-29T10:00:00Z", sitemap, error=RuntimeError("404"))
        self.assertEqual(calls, 1)
        self.assertEqual(self.state()["articles"][self.url]["retry_after"], "2026-12-29T22:00:00Z")
        watcher, result, calls = self.run_at("2026-12-29T22:00:00Z", sitemap, make_article("Changed content"))
        self.assertEqual(calls, 1)
        event = watcher.created_events[0]
        self.assertEqual(event.support_signal, "content")
        self.assertEqual(result["sources"]["en-us"]["content_errors"], 0)
        self.assertEqual(self.state()["articles"][self.url]["last_content_success"], "2026-12-29T22:00:00Z")
        self.assertNotIn("retry_after", self.state()["articles"][self.url])

    def test_sitemap_failure_keeps_records_and_last_complete_timestamp(self):
        sitemap = {self.url: "2026-01-01"}
        self.run_at("2026-12-28T04:00:00Z", sitemap, make_article("Original content"))
        # Disable the periodic content audit so this test isolates a failed sitemap.
        self.config["audit_batch_size"] = 0
        watcher, result, calls = self.run_at("2026-12-29T04:00:00Z", RuntimeError("sitemap 503"))
        state = self.state()
        self.assertEqual(calls, 0)
        self.assertEqual(watcher.created_events, [])
        self.assertTrue(state["articles"][self.url]["active"])
        self.assertEqual(state["articles"][self.url]["missing_count"], 0)
        self.assertFalse(result["sitemap_complete"])
        self.assertEqual(result["last_success"], "2026-12-28T04:00:00Z")
        self.assertEqual(result["last_attempt"], "2026-12-29T04:00:00Z")
        self.assertEqual(result["sources"]["en-us"]["sitemap_lag_hours"], 24)
        self.assertEqual(result["sources"]["en-us"]["sitemap_error"], "sitemap 503")

    def test_prioritize_hot_and_old_without_retrying_deferred(self):
        when = "2026-12-29T00:00:00Z"
        records = [
            {"url": "a", "title": "Failed", "last_checked": "2026-08-01T00:00:00Z",
             "retry_after": "2026-12-30T00:00:00Z"},
            {"url": "b", "title": "Ordinary article", "last_checked": "2026-10-01T00:00:00Z"},
            {"url": "c", "title": "Apple Pay", "last_checked": "2026-12-20T00:00:00Z"},
        ]
        self.assertEqual([r["url"] for r in select_content_audit(records, when, 2, 1)], ["c", "b"])
        self.assertEqual(freshness(records, when)["stale_over_30_days"], 2)

    def test_known_secondary_updates_even_if_apple_date_is_old(self):
        sitemap = {self.url: "2026-01-01"}
        self.run_at("2026-12-28T04:00:00Z", sitemap, make_article("Original content"))
        self.config["audit_batch_size"] = 0
        (self.root / "config").mkdir()
        (self.root / "config/web-audit.json").write_text(json.dumps([{"url":self.url, "observed_on":"2026-12-29"}]))
        page = (f'<link rel="canonical" href="{self.url}"><meta property="og:title" content="Test article">'
                '<article><p>Real updated content with enough material to save a useful Apple Support snapshot.</p>'
                '</article><time itemprop="datePublished">November 16, 2026</time>')
        with patch("apple_support_watch.watcher.now_iso", return_value="2026-12-29T04:00:00Z"), patch(
            "apple_support_watch.watcher.fetch_articles", return_value=sitemap
        ), patch("apple_support_watch.http.HttpClient.get_text", return_value=page):
            watcher = Watcher(self.root,self.config); watcher.run()
        self.assertEqual([e.kind for e in watcher.created_events], ["updated"])


class EditorialTests(unittest.TestCase):
    def test_actual_bootcamp_and_multipath_diff_noise(self):
        # Actual FR diffs for 102141 (Dec 29) and 101905 (Dec 28):
        # only link insertion/removal in the third-party disclaimer.
        disclaimer = (
            "Les informations se rapportant à des produits non fabriqués par Apple, ou à des sites Web indépendants "
            "qui ne sont ni contrôlés ni testés par Apple, sont fournies uniquement à titre indicatif et ne constituent "
            "aucune recommandation. Apple ne saurait être tenu responsable de problèmes liés à l’utilisation de tels sites "
            "ou produits tiers, ou à leurs performances. Apple ne garantit en aucune façon la fiabilité d’un site Web tiers "
            "ni l’exactitude des informations que ce dernier propose. "
        )
        old = "# Fiche\n" + disclaimer + "pour plus d’informations.\n"
        new = "# Fiche\n" + disclaimer + "[Contactez le fournisseur](https://support.apple.com/fr-fr/103190) pour plus d’informations.\n"
        self.assertEqual(classify_update(old, new), "minor")
        self.assertEqual(classify_update(new, old), "minor")
        self.assertEqual(classify_update(old, new + "La fonction est maintenant disponible en France.\n"), "content")
        self.assertEqual(classify_update("# Santé\n[Image: null]\n", "# Santé\n"), "minor")
        self.assertEqual(classify_update("# Santé\nCœur\n", "# Santé\nCœur et poumons\n"), "content")

    def test_optional_feed_classifies_rattrapage_and_groups_security_batches(self):
        timestamp = "2026-12-29T04:00:00Z"
        self.assertEqual(classify_new("November 16, 2026", timestamp), "catchup")
        self.assertEqual(classify_new("28 décembre 2026", timestamp), "discovered_recent")
        events = [
            Event(f"id-{i}", kind, locale, str(i), title, f"https://support.apple.com/{locale}/{i}", timestamp,
                  published_date="December 29, 2026", support_signal=signal)
            for i, (kind, locale, title, signal) in enumerate([
                ("new", "en-us", "About the security content of iOS", "discovered_recent"),
                ("new", "fr-fr", "À propos du contenu de sécurité d’iOS", "discovered_recent"),
                ("new", "fr-fr", "Fiche rattrapée", "catchup"),
                ("updated", "fr-fr", "Simple changement de pied de page", "minor"),
                ("updated", "fr-fr", "Ancienne fiche", ""),
                ("updated", "en-us", "Important change", "content"),
            ])
        ]
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)/"editorial.xml"
            write_editorial_feed(out,events,"https://example.test",40)
            items = ET.parse(out).findall("./channel/item")
            self.assertEqual(len(items), 3)
            self.assertTrue(any("2 fiches repérées" in i.findtext("title") for i in items))
            self.assertTrue(any("[FR · RATTRAPAGE]" in i.findtext("title") for i in items))
            self.assertTrue(any(i.findtext("guid") == "id-5" for i in items))

class CollectorEntryPointTests(unittest.TestCase):
    def test_cli_builds_existing_and_new_feed_without_rewriting_history(self):
        from apple_support_watch.cli import main
        import os
        from io import StringIO

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/"config").mkdir()
            cfg = {
                "site_title":"Test Watch", "user_agent":"Test", "request_timeout_seconds":2,
                "request_delay_seconds":0, "bootstrap_batch_size":20, "audit_batch_size":0,
                "removal_confirmations":2, "feed_item_limit":150, "feed_diff_line_limit":80,
                "sources":[{"locale":"en-us","label":"English","index":"https://example.test/index.xml"}],
            }
            (root/"config/sources.json").write_text(json.dumps(cfg))
            # Simulate the real sitemap-index/URLset shape and page extraction,
            # including the collector's 100-URL minimum safety check.
            sitemap_url = "https://example.test/articles-ac-1.xml"
            index = '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><sitemap><loc>' + sitemap_url + '</loc></sitemap></sitemapindex>'
            calls = {"run": 1}
            def page(url):
                return (f'<link rel="canonical" href="{url}"><meta property="og:title" content="Article {url[-6:]}">'
                        '<article><p>Real useful content for this Support fixture with sufficient text for extraction.</p>'
                        '</article><time itemprop="datePublished">December 28, 2026</time>')
            def get(url):
                if url == "https://example.test/index.xml":
                    return index
                if url == sitemap_url:
                    return '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' + "".join(
                        f"<url><loc>https://support.apple.com/en-us/{123456+i}</loc><lastmod>2026-12-29</lastmod></url>"
                        for i in range(99+calls["run"])) + "</urlset>"
                return page(url)
            previous = os.getcwd()
            try:
                os.chdir(root)
                with patch("apple_support_watch.http.HttpClient.get_text", side_effect=get), patch("sys.stdout", new=StringIO()), patch(
                    "apple_support_watch.watcher.now_iso", side_effect=["2026-12-29T04:00:00Z","2026-12-29T06:00:00Z","2026-12-29T08:00:00Z"]
                ):
                    self.assertEqual(main(["run"]), 0)
                    self.assertEqual(ET.parse(root/"public/feeds/en-us-new.xml").findall("channel/item"), [])
                    calls["run"] = 2
                    self.assertEqual(main(["run"]), 0)
                    ids = [i.findtext("guid") for i in ET.parse(root/"public/feeds/en-us-new.xml").findall("channel/item")]
                    self.assertEqual(len(ids), 1)
                    self.assertEqual([i.findtext("guid") for i in ET.parse(root/"public/feeds/support-editorial.xml").findall("channel/item")], ids)
                    self.assertEqual(main(["run"]), 0)
                    self.assertEqual([i.findtext("guid") for i in ET.parse(root/"public/feeds/en-us-new.xml").findall("channel/item")], ids)
            finally:
                os.chdir(previous)
