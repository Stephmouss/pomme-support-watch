"""Find recent Support articles missing from Apple's XML sitemaps."""
from datetime import date
import re
from urllib.parse import quote, urljoin

from bs4 import BeautifulSoup

from .sitemaps import canonical_article_url


MARKETS = {"en-us": "us", "fr-fr": "fr"}


def _article_ids(links, base_url: str, locales: tuple[str, ...]) -> list[str]:
    ids = {}
    for link in links:
        url = canonical_article_url(urljoin(base_url, link["href"]))
        if match := re.fullmatch(r"https://support\.apple\.com/([a-z]{2}-[a-z]{2})/(\d{6})/?", url):
            if match[1] in locales:
                ids[match[2]] = None
    return list(ids)


def merge_candidates(*groups: list[str]) -> list[str]:
    """Interleave groups so a broad source cannot monopolize the request budget."""
    return list(dict.fromkeys(
        group[i] for i in range(max(map(len, groups), default=0))
        for group in groups if i < len(group)
    ))


def search_candidates(client, queries: list[str], locale: str = "en-us") -> tuple[list[str], dict[str, str]]:
    results = []
    errors = {}
    for query in queries:
        try:
            slug = quote(query.replace(" ", "-"), safe="")
            url = f"https://www.apple.com/{MARKETS[locale]}/search/{slug}?src=globalnav&tab=support"
            soup = BeautifulSoup(client.get_text(url), "html.parser")
            ids = _article_ids(soup.select("a.rf-serp-support-title-link[href]"), url, (locale,))
            if not ids:
                raise ValueError("Aucun résultat Support exploitable")
            results.append(ids[:12])
        except Exception as exc:
            errors[query] = str(exc)
    return merge_candidates(*results), errors


def linked_candidates(client, hubs: list[str]) -> tuple[list[str], dict[str, str]]:
    """Read the newest linked article IDs from official Support indexes."""
    results = []
    errors = {}
    for url in hubs:
        try:
            soup = BeautifulSoup(client.get_text(url), "html.parser")
            article = soup.select_one("#sections") or soup.select_one("article, main")
            ids = _article_ids(article.select("a[href]"), url, tuple(MARKETS)) if article else []
            if not ids:
                raise ValueError("Aucune fiche Support liée dans l’index")
            results.append(ids[:30])
        except Exception as exc:
            errors[url] = str(exc)
    return merge_candidates(*results), errors


def publication_date(value: str | None) -> date | None:
    if not value:
        return None
    months = (
        "january february march april may june july august september october november december".split(),
        "janvier février mars avril mai juin juillet août septembre octobre novembre décembre".split(),
    )
    value = " ".join(value.lower().split())
    try:
        if match := re.fullmatch(r"([a-z]+) (\d{1,2}), (\d{4})", value):
            return date(int(match[3]), months[0].index(match[1]) + 1, int(match[2]))
        if match := re.fullmatch(r"(\d{1,2})(?:er)? (\w+) (\d{4})", value):
            return date(int(match[3]), months[1].index(match[2]) + 1, int(match[1]))
        return date.fromisoformat(value)
    except ValueError:
        return None
