#!/usr/bin/env python3
"""
Feed cache generator: builds structured JSON from RSS feeds and archive sources.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html import unescape

try:
    from curl_cffi import requests
    HAS_CURL_CFFI = True
except ImportError:
    import requests
    HAS_CURL_CFFI = False

from bs4 import BeautifulSoup

try:
    from playwright.sync_api import sync_playwright
    HAS_PLAYWRIGHT = True
except ImportError:
    HAS_PLAYWRIGHT = False

SOURCES = {
    "lesechos": {
        "feeds": [
            ("Économie", "https://services.lesechos.fr/rss/les-echos-economie.xml"),
            ("Finance & Marchés", "https://services.lesechos.fr/rss/les-echos-finance-marches.xml"),
            ("Politique", "https://services.lesechos.fr/rss/les-echos-politique.xml"),
            ("Monde", "https://services.lesechos.fr/rss/les-echos-monde.xml"),
            ("Tech & Médias", "https://services.lesechos.fr/rss/les-echos-tech-medias.xml"),
        ],
        "archive_selector": 'a.docList-links[href*="%C2%B7EC"]',
    },
    "lexpress": {
        "feeds": [
            ("Économie", "https://www.lexpress.fr/arc/outboundfeeds/rss/economie.xml"),
            ("Monde", "https://www.lexpress.fr/arc/outboundfeeds/rss/monde.xml"),
            ("Société", "https://www.lexpress.fr/arc/outboundfeeds/rss/societe.xml"),
            ("Idées & Débats", "https://www.lexpress.fr/arc/outboundfeeds/rss/idees-et-debats.xml"),
            ("Tech", "https://www.lexpress.fr/arc/outboundfeeds/rss/high-tech.xml"),
            ("Culture", "https://www.lexpress.fr/arc/outboundfeeds/rss/culture.xml"),
        ],
        "archive_selector": 'a.docList-links[href*="%C2%B7EWL"], a.docList-links[href*="%C2%B7EX"]',
    },
    "lepoint": {
        "feeds": [
            ("Politique", "https://news.google.com/rss/search?q=site:lepoint.fr/politique+when:7d&hl=fr&gl=FR&ceid=FR:fr"),
            ("Économie", "https://news.google.com/rss/search?q=site:lepoint.fr/economie+when:7d&hl=fr&gl=FR&ceid=FR:fr"),
            ("Monde", "https://news.google.com/rss/search?q=site:lepoint.fr/monde+when:7d&hl=fr&gl=FR&ceid=FR:fr"),
            ("Société", "https://news.google.com/rss/search?q=site:lepoint.fr/societe+when:7d&hl=fr&gl=FR&ceid=FR:fr"),
            ("Tech", "https://news.google.com/rss/search?q=site:lepoint.fr/high-tech-internet+when:7d&hl=fr&gl=FR&ceid=FR:fr"),
            ("Culture", "https://news.google.com/rss/search?q=site:lepoint.fr/culture+when:7d&hl=fr&gl=FR&ceid=FR:fr"),
        ],
        "archive_selector": 'a.docList-links[href*="%C2%B7LP"], a.docList-links[href*="%C2%B7PO"], a.docList-links[href*="%C2%B7PT"]',
        "archive_text_match": ["le point", "lepoint.fr"],
        "skip_direct_fetch": True,
    },
}
FEEDS = SOURCES["lesechos"]["feeds"]

MAX_ARTICLES_PER_FEED = 30
OLDEST_ARTICLE_DAYS = 7
REQUEST_DELAY = 1.5
HEADERS = {
    "Referer": "https://www.google.com/",
}
FALLBACK_HEADERS = {
    "Referer": "https://www.google.com/",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
}

PORTAL_HOME_URL = "https://revodoc.valdoise.fr/presse-en-ligne.php"
ARCHIVE_AUTH_URL = "https://nouveau.europresse.com/access/httpref/default.aspx?un=VALDOISEU_2"
ARCHIVE_STOPWORDS = {
    "d", "l", "et", "sans", "or", "par", "pour", "dans", "avec", "sous", "vers",
    "chez", "entre", "apres", "après", "avant", "cette", "sont", "nous", "vous",
    "leur", "leurs", "plus", "mais", "dont", "elle", "elles", "tout", "tous",
    "fait", "etre", "être", "avoir", "comme", "face", "contre", "selon", "aussi",
}

BAD_KEYWORDS = [
    "read-also", "lire-aussi", "lire-egalement", "related", "relations",
    "share", "social", "newsletter", "pub", "ad-", "advertisement",
    "promo", "widget", "reactions", "comment", "sidebar", "footer",
    "header", "menu", "banner", "nav", "recom", "paywall-block",
]


def http_get(url: str, timeout: int = 15):
    if HAS_CURL_CFFI:
        r = requests.get(url, impersonate="safari15_5", headers=HEADERS, timeout=timeout)
        if r.status_code == 403:
            r = requests.get(url, impersonate="chrome120", headers=HEADERS, timeout=timeout)
        return r
    return requests.get(url, headers=FALLBACK_HEADERS, timeout=timeout)


def normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", unescape(text or "")).strip()


def format_datetime_str(raw_date: str) -> str:
    if not raw_date:
        return ""
    raw_date = raw_date.strip()
    try:
        dt = datetime.fromisoformat(raw_date.replace("Z", "+00:00"))
        return dt.strftime("%Y-%m-%d %H:%M")
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw_date)
        return dt.strftime("%Y-%m-%d %H:%M")
    except Exception:
        return raw_date[:16]


def is_too_old(raw_date: str, max_days: int = OLDEST_ARTICLE_DAYS) -> bool:
    if not raw_date:
        return False
    try:
        dt = parsedate_to_datetime(raw_date)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        cutoff = datetime.now(timezone.utc) - timedelta(days=max_days)
        return dt < cutoff
    except Exception:
        return False


def is_live_article(title: str, url: str) -> bool:
    u_lower = url.lower()
    t_upper = title.upper()
    return (
        t_upper.startswith(("EN DIRECT", "DIRECT", "[EN DIRECT]", "LIVE", "EN DIRECT :", "DIRECT :"))
        or "EN DIRECT" in t_upper
        or "DIRECT :" in t_upper
        or "EN-DIRECT" in t_upper
        or "/live/" in u_lower
        or "/en-direct/" in u_lower
        or "direct-" in u_lower
        or "en-direct-" in u_lower
    )


def make_article_id(url: str, guid: str = "", react_id: str = "", title: str = "") -> str:
    if react_id:
        rid = str(react_id).strip()
        return rid if rid.startswith("article-") else f"article-{rid}"
    if url.startswith("https://news.google.com/") and title:
        digest = hashlib.md5(title.lower().encode("utf-8")).hexdigest()[:12]
        return f"article-{digest}"
    m = re.search(r"-(\d+)/?(?:\?.*)?$", url)
    if m:
        return f"article-{m.group(1)}"
    m_arc = re.search(r"-([A-Z0-9]{10,})/?(?:\?.*)?$", url)
    if m_arc:
        return f"article-{m_arc.group(1).lower()}"
    if guid:
        m_guid = re.search(r"(\d+)$", guid.strip())
        if m_guid:
            return f"article-{m_guid.group(1)}"
    digest = hashlib.md5(url.encode("utf-8")).hexdigest()[:12]
    return f"article-{digest}"


def parse_rss_feed(feed_title: str, feed_url: str) -> list[dict]:
    print(f"Fetching feed: {feed_title} ({feed_url})...", flush=True)
    try:
        r = http_get(feed_url, timeout=15)
        if r.status_code != 200:
            print(f"Failed to fetch feed {feed_title}: HTTP {r.status_code}", flush=True)
            return []

        root = ET.fromstring(r.content)
        ns = {"dc": "http://purl.org/dc/elements/1.1/"}
        items = []

        for item in root.findall(".//item"):
            title_tag = item.find("title")
            link_tag = item.find("link")
            if title_tag is None or link_tag is None:
                continue

            title = normalize_text(title_tag.text or "")
            title = re.sub(r"\s*-\s*Le Point\s*$", "", title)
            url = (link_tag.text or "").strip()
            if not url or is_live_article(title, url):
                continue

            desc_tag = item.find("description")
            pub_tag = item.find("pubDate")
            guid_tag = item.find("guid")
            creator_tag = item.find("dc:creator", ns) or item.find("author")

            raw_pub = (pub_tag.text or "").strip() if pub_tag is not None else ""
            if is_too_old(raw_pub):
                continue

            raw_desc = (desc_tag.text or "").strip() if desc_tag is not None else ""
            summary = normalize_text(BeautifulSoup(raw_desc, "html.parser").get_text()) if raw_desc else ""
            rss_image = ""
            for img_tag_name in ("enclosure", "media:content", "media:thumbnail"):
                img_tag = item.find(img_tag_name)
                if img_tag is not None and img_tag.get("url"):
                    rss_image = img_tag["url"].strip()
                    break

            items.append({
                "url": url,
                "guid": (guid_tag.text or "").strip() if guid_tag is not None else "",
                "title": title,
                "author": normalize_text(creator_tag.text or "") if creator_tag is not None else "",
                "published": format_datetime_str(raw_pub),
                "summary": summary,
                "image": rss_image,
            })

            if len(items) >= MAX_ARTICLES_PER_FEED:
                break

        print(f"Found {len(items)} valid articles in {feed_title}", flush=True)
        return items
    except Exception as e:
        print(f"Error parsing feed {feed_title}: {e}", flush=True)
        return []


def clean_content_soup(soup: BeautifulSoup) -> BeautifulSoup:
    for tag in list(soup.find_all(["script", "style", "noscript", "iframe", "figure"])):
        tag.decompose()

    for tag in list(soup.find_all(True)):
        if not tag.parent:
            continue
        classes = tag.get("class", [])
        tag_id = tag.get("id", "") or ""
        if isinstance(classes, str):
            classes = [classes]
        if any(any(kw in c.lower() for kw in BAD_KEYWORDS) for c in classes) or any(
            kw in tag_id.lower() for kw in BAD_KEYWORDS
        ):
            tag.decompose()

    for p in list(soup.find_all(["p", "div", "span", "strong", "h2", "h3", "h4", "li"])):
        if not p.parent:
            continue
        text = p.get_text().strip().lower()
        if (
            text.startswith((
                "lire aussi", "lire également", "lire sur le même sujet",
                "a lire aussi", "sur le même sujet", "voir aussi", "lire en continu",
                "édito -", "edito -",
            ))
            or text == "lire aussi :"
            or "lire aussi" in text
            or "lire également" in text
        ):
            sibling = p.next_sibling
            siblings_to_delete = []
            while sibling:
                if not getattr(sibling, "name", None):
                    sibling = sibling.next_sibling
                    continue
                if sibling.name in ["p", "div", "span", "ul", "li", "a"]:
                    has_link = sibling.find("a") or sibling.name == "a"
                    if has_link or sibling.get_text().strip().lower().startswith(("edito -", "édito -")):
                        sibling_text = sibling.get_text().strip()
                        links_text = (
                            "".join(a.get_text().strip() for a in sibling.find_all("a"))
                            if sibling.name != "a"
                            else sibling_text
                        )
                        if not has_link or len(sibling_text) - len(links_text) < 25:
                            siblings_to_delete.append(sibling)
                            sibling = sibling.next_sibling
                            continue
                break
            for s in siblings_to_delete:
                s.decompose()
            p.decompose()

    for p in list(soup.find_all(["p", "div", "span", "strong", "h2", "h3", "h4", "li"])):
        if p.parent:
            text = p.get_text().strip().lower()
            if (
                text.startswith(("edito -", "édito -", "lire aussi", "lire également"))
                or text == "lire aussi :"
                or text.startswith("lire aussi")
            ):
                p.decompose()

    for a in list(soup.find_all("a")):
        a.unwrap()

    return soup


def extract_paragraphs(content_soup: BeautifulSoup) -> list[str]:
    clean_content_soup(content_soup)
    paragraphs = []
    seen = set()

    for elem in content_soup.find_all(["p", "h2", "h3", "h4", "li"]):
        if elem.name == "li" and elem.find("p"):
            continue
        text = normalize_text(elem.get_text(" ", strip=True))
        if not text:
            continue
        if text not in seen:
            seen.add(text)
            paragraphs.append(text)

    if not paragraphs:
        fallback_text = normalize_text(content_soup.get_text(" ", strip=True))
        if fallback_text:
            paragraphs.append(fallback_text)

    return paragraphs


def extract_archive_paragraphs(article_soup: BeautifulSoup) -> list[str]:
    for tag in list(article_soup.find_all(["header", "footer", "script", "style", "noscript"])):
        tag.decompose()
    for tag in list(article_soup.find_all(class_=re.compile(r"docHeader|titreArticle|copyright", re.I))):
        tag.decompose()

    paragraphs = []
    seen = set()
    for elem in article_soup.find_all(["p", "h2", "h3", "h4"]):
        text = normalize_text(elem.get_text(" ", strip=True))
        if not text or text in seen:
            continue
        seen.add(text)
        paragraphs.append(text)
    return paragraphs


def extract_json_ld_metadata(soup: BeautifulSoup) -> dict:
    meta = {}
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        if not script.string:
            continue
        try:
            data = json.loads(script.string)
            items = data if isinstance(data, list) else [data]
            for obj in items:
                if not isinstance(obj, dict):
                    continue
                if "headline" in obj and not meta.get("title"):
                    meta["title"] = normalize_text(str(obj["headline"]))
                if "description" in obj and not meta.get("summary"):
                    meta["summary"] = normalize_text(str(obj["description"]))
                if "datePublished" in obj and not meta.get("published"):
                    meta["published"] = format_datetime_str(str(obj["datePublished"]))
                if "isAccessibleForFree" in obj and "is_accessible_for_free" not in meta:
                    val = obj["isAccessibleForFree"]
                    if isinstance(val, bool):
                        meta["is_accessible_for_free"] = val
                    elif isinstance(val, str):
                        meta["is_accessible_for_free"] = val.strip().lower() == "true"
                if "image" in obj and not meta.get("image"):
                    img = obj["image"]
                    if isinstance(img, list) and img:
                        img = img[0]
                    if isinstance(img, dict):
                        img = img.get("url", "")
                    if isinstance(img, str) and img.strip().startswith("http"):
                        meta["image"] = img.strip()
                if "author" in obj and not meta.get("author"):
                    auth = obj["author"]
                    if isinstance(auth, list):
                        names = [a.get("name", "") for a in auth if isinstance(a, dict) and a.get("name")]
                        meta["author"] = normalize_text(", ".join(names))
                    elif isinstance(auth, dict) and auth.get("name"):
                        meta["author"] = normalize_text(str(auth["name"]))
                    elif isinstance(auth, str):
                        meta["author"] = normalize_text(auth)
        except Exception:
            continue
    return meta


def parse_react_query_state(soup: BeautifulSoup) -> tuple[str | None, dict]:
    extracted_html = None
    extra_meta = {}

    for script in soup.find_all("script"):
        if not script.string or "window.__REACT_QUERY_STATE__" not in script.string:
            continue

        parts = re.split(r"window\.__REACT_QUERY_STATE__\s*=\s*", script.string, maxsplit=1)
        if len(parts) < 2:
            continue

        raw_tail = parts[1].lstrip()
        data = None
        try:
            data, _ = json.JSONDecoder().raw_decode(raw_tail)
        except Exception:
            json_str = raw_tail.split("};")[0].strip()
            if not json_str.endswith("}"):
                json_str += "}"
            try:
                data = json.loads(json_str)
            except Exception:
                data = None

        if not isinstance(data, dict):
            continue

        for query in data.get("queries", []):
            state = query.get("state") or {}
            qdata = state.get("data") or {}
            if not isinstance(qdata, dict):
                continue

            if qdata.get("id") and not extra_meta.get("id"):
                extra_meta["id"] = str(qdata["id"])
            if qdata.get("title") and not extra_meta.get("title"):
                extra_meta["title"] = normalize_text(str(qdata["title"]))
            if qdata.get("description") and not extra_meta.get("summary"):
                extra_meta["summary"] = normalize_text(str(qdata["description"]))

            stripes = qdata.get("stripes")
            if stripes:
                text_blocks = []
                for stripe in stripes:
                    for block in stripe.get("mainContent", []):
                        block_data = block.get("data") or {}
                        val = block_data.get("description") or block_data.get("text") or block_data.get("content")
                        if val and isinstance(val, str):
                            text_blocks.append(val)
                    if text_blocks:
                        break
                if text_blocks:
                    extracted_html = "".join(text_blocks)
                    break

        if extracted_html:
            break

    return extracted_html, extra_meta


def build_title_keywords(title: str, max_words: int = 5) -> str:
    cleaned = title.replace("œ", "oe").replace("Œ", "OE")
    words = [
        w for w in re.split(r"[^\w]+", cleaned, flags=re.UNICODE)
        if len(w) > 3 and not re.search(r"\d", w) and w.lower() not in ARCHIVE_STOPWORDS
    ]
    return " ".join(words[:max_words])


def build_best_keywords(title: str, max_words: int = 3) -> str:
    cleaned = title.replace("œ", "oe").replace("Œ", "OE")
    words = [
        w for w in re.split(r"[^\w]+", cleaned, flags=re.UNICODE)
        if len(w) > 3 and not re.search(r"\d", w) and w.lower() not in ARCHIVE_STOPWORDS
    ]
    if not words:
        return ""
    # Prioriser les noms propres / mots avec majuscule (hors 1er mot) puis la longueur
    ranked = sorted(
        enumerate(words),
        key=lambda item: (1 if (item[0] > 0 and item[1][0].isupper()) else 0, len(item[1])),
        reverse=True,
    )
    chosen = []
    seen = set()
    for _, w in ranked:
        if w.lower() not in seen:
            seen.add(w.lower())
            chosen.append(w)
        if len(chosen) >= max_words:
            break
    return " ".join(chosen)


def build_url_keywords(url: str) -> str:
    slug = (url or "").split("?")[0].split("#")[0].rstrip("/").split("/")[-1]
    slug = re.sub(r"\.html?$", "", slug)
    parts = [w for w in re.split(r"[-_]", slug) if len(w) > 3 and not re.search(r"\d", w)][:5]
    formatted = [f"({w} OU {w[1:]})" if re.match(r"^[ld][aeiouy]", w) else w for w in parts]
    return " ".join(formatted) if len(formatted) >= 3 else ""


class ArchiveClient:
    """Headless browser client for archive lookup."""

    def __init__(self, revodoc_user: str = "", revodoc_pass: str = ""):
        self.revodoc_user = revodoc_user
        self.revodoc_pass = revodoc_pass
        self._pw = None
        self._browser = None
        self._context = None
        self._page = None
        self.ready = False

    def __enter__(self):
        if not HAS_PLAYWRIGHT:
            print("Playwright non installé : archive mode disabled.", flush=True)
            return self

        self._pw = sync_playwright().start()
        exe = os.environ.get("CHROME_EXECUTABLE_PATH") or shutil.which("google-chrome") or shutil.which("chromium")
        if exe:
            self._browser = self._pw.chromium.launch(executable_path=exe, headless=True)
        else:
            try:
                self._browser = self._pw.chromium.launch(channel="chrome", headless=True)
            except Exception:
                self._browser = self._pw.chromium.launch(headless=True)
        self._context = self._browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            ),
            locale="fr-FR",
        )
        self._page = self._context.new_page()
        self._login_and_connect()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            if self._browser:
                self._browser.close()
        finally:
            if self._pw:
                self._pw.stop()

    def _login_and_connect(self):
        page = self._page
        if self.revodoc_user and self.revodoc_pass:
            try:
                print("Connecting to portal...", flush=True)
                page.goto(PORTAL_HOME_URL, wait_until="domcontentloaded", timeout=20000)
                if page.locator("#sid-formConnection").count() > 0:
                    page.evaluate(
                        """([u, p]) => {
                            const form = document.querySelector('#sid-formConnection');
                            if (!form) return;
                            form.querySelector('#eduPersonPrincipalName').value = u;
                            form.querySelector('#pwd').value = p;
                            form.submit();
                        }""",
                        [self.revodoc_user, self.revodoc_pass],
                    )
                    page.wait_for_load_state("domcontentloaded", timeout=15000)
                    print("Portal session initialized.", flush=True)
            except Exception as e:
                print(f"⚠️ Portal connection failed ({e}), tentative directe via Referer...", flush=True)

        for attempt in range(1, 4):
            try:
                alerts = []

                def on_dialog(dialog):
                    alerts.append(dialog.message)
                    dialog.dismiss()

                page.on("dialog", on_dialog)
                page.set_extra_http_headers({"Referer": "https://revodoc.valdoise.fr/"})
                page.goto(ARCHIVE_AUTH_URL, wait_until="domcontentloaded", timeout=20000)
                page.wait_for_timeout(1500)
                page.remove_listener("dialog", on_dialog)

                if "/Search/" in page.url and page.locator("#Keywords").count() > 0:
                    print("✅ Archive session ready.", flush=True)
                    self.ready = True
                    return

                if alerts:
                    print(f"⚠️ Archive attempt {attempt}/3 : {alerts[0]}", flush=True)
                else:
                    print(f"⚠️ Archive attempt {attempt}/3 : URL={page.url}", flush=True)
            except Exception as e:
                print(f"⚠️ Erreur connexion Archive attempt {attempt}/3 : {e}", flush=True)

            if attempt < 3:
                time.sleep(5)

        print("⚠️ Archive unavailable on this run, using direct source.", flush=True)

    def fetch_article_paragraphs(
        self,
        title: str,
        url: str,
        archive_selector: str = 'a.docList-links[href*="%C2%B7EC"]',
        archive_text_match: list[str] | None = None,
    ) -> list[str]:
        if not self.ready:
            return []

        page = self._page
        try:
            kw = build_title_keywords(title, max_words=4)
            best_kw = build_best_keywords(title, max_words=3)
            if not kw and not best_kw:
                return []

            queries = []
            for q_kw in [best_kw, kw]:
                if q_kw and f"TIT_HEAD={q_kw}" not in queries:
                    queries.append(f"TIT_HEAD={q_kw}")
            url_kw = build_url_keywords(url)
            if url_kw and f"TIT_HEAD={url_kw}" not in queries:
                queries.append(f"TIT_HEAD={url_kw}")
            if best_kw:
                queries.append(f"TEXT={best_kw}")

            for idx, q in enumerate(queries):
                if "/Search/Reading" not in page.url:
                    page.goto(
                        "https://nouveau.europresse.com/Search/Reading",
                        wait_until="domcontentloaded",
                        timeout=10000,
                    )

                with page.expect_navigation(wait_until="domcontentloaded", timeout=10000):
                    submitted = page.evaluate(
                        """(query) => {
                            const el = document.getElementById('Keywords');
                            if (!el || !el.form) return false;
                            el.value = query;
                            el.dispatchEvent(new Event('input', { bubbles: true }));
                            el.dispatchEvent(new Event('change', { bubbles: true }));
                            const df = document.getElementById('DateFilter_DateRange');
                            if (df) df.value = '3';
                            const btn = document.getElementById('btnSearch');
                            if (btn && btn.offsetParent !== null) {
                                btn.click();
                            } else {
                                el.form.submit();
                            }
                            return true;
                        }""",
                        q,
                    )
                    if not submitted:
                        return []

                try:
                    page.wait_for_selector(".resultOperations-count", timeout=6000)
                except Exception:
                    print(f"    [Archive] pas de .resultOperations-count (q='{q}', url={page.url})", flush=True)
                    continue

                count_text = (page.locator(".resultOperations-count").first.text_content() or "").strip()
                print(f"    [Archive] q='{q}' -> count={count_text} (url={page.url})", flush=True)
                if count_text == "0":
                    continue

                try:
                    page.wait_for_selector("a.docList-links", timeout=5000)
                except Exception:
                    print(f"    [Archive] count={count_text} mais aucun lien a.docList-links", flush=True)
                    continue

                ec_links = page.locator(archive_selector)
                if ec_links.count() > 0:
                    ec_links.first.click(timeout=5000)
                elif archive_text_match:
                    clicked = page.evaluate(
                        """(terms) => {
                            const links = Array.from(document.querySelectorAll('a.docList-links'));
                            for (const a of links) {
                                const card = a.closest('li, .docListItem, div') || a.parentElement?.parentElement;
                                const txt = ((card ? card.textContent : a.textContent) || '').toLowerCase();
                                if (terms.some(t => txt.includes(t))) {
                                    a.click();
                                    return true;
                                }
                            }
                            return false;
                        }""",
                        archive_text_match,
                    )
                    if not clicked:
                        print(f"    [Archive] {page.locator('a.docList-links').count()} résultat(s) mais no matching source", flush=True)
                        continue
                else:
                    print(f"    [Archive] {page.locator('a.docList-links').count()} résultat(s) mais no matching source", flush=True)
                    continue
                try:
                    page.wait_for_selector("article", timeout=6000)
                except Exception:
                    continue

                article_html = page.locator("article").first.inner_html(timeout=5000)
                soup = BeautifulSoup(article_html, "html.parser")
                paragraphs = extract_archive_paragraphs(soup)
                if paragraphs:
                    return paragraphs

            return []
        except Exception as e:
            print(f"  ⚠️ Archive error for {url}: {e}", flush=True)
            if "ErrorCode=4000112" in page.url or "/Login" in page.url:
                self.ready = False
            return []


def fetch_article_details(
    rss_item: dict,
    archive_client: ArchiveClient | None = None,
    archive_selector: str = 'a.docList-links[href*="%C2%B7EC"]',
    archive_text_match: list[str] | None = None,
    skip_direct_fetch: bool = False,
) -> dict | None:
    url = rss_item["url"]
    print(f"  Downloading article: {url}", flush=True)

    title = rss_item["title"]
    author = rss_item["author"]
    published = rss_item["published"]
    summary = rss_item["summary"]
    image = rss_item.get("image", "")
    react_id = ""
    paragraphs = []
    is_subscriber_only = True
    archive_enriched = False

    if not skip_direct_fetch:
        try:
            r = http_get(url, timeout=15)
            if r.status_code == 200:
                soup = BeautifulSoup(r.content, "html.parser")
                ld_meta = extract_json_ld_metadata(soup)
                meta_access = soup.find("meta", attrs={"name": "ad:postAccess"})
                if meta_access and meta_access.get("content"):
                    is_subscriber_only = meta_access["content"].strip().lower() == "subscribers"
                elif soup.select(".article__premium--icon"):
                    is_subscriber_only = True
                elif "is_accessible_for_free" in ld_meta:
                    is_subscriber_only = not ld_meta["is_accessible_for_free"]
                else:
                    is_subscriber_only = False
                extracted_html, rq_meta = parse_react_query_state(soup)

                react_id = rq_meta.get("id", "")
                title = rq_meta.get("title") or ld_meta.get("title") or title
                if not title:
                    h1 = soup.find("h1")
                    if h1:
                        title = normalize_text(h1.get_text())

                author = ld_meta.get("author") or author
                if not author:
                    meta_author = soup.find("meta", attrs={"name": "author"})
                    if meta_author and meta_author.get("content"):
                        author = normalize_text(meta_author["content"])

                published = ld_meta.get("published") or published
                if not published:
                    meta_pub = soup.find("meta", attrs={"property": "article:published_time"})
                    if meta_pub and meta_pub.get("content"):
                        published = format_datetime_str(meta_pub["content"])

                summary = rq_meta.get("summary") or ld_meta.get("summary") or summary
                if not summary:
                    meta_desc = soup.find("meta", attrs={"name": "description"}) or soup.find(
                        "meta", attrs={"property": "og:description"}
                    )
                    if meta_desc and meta_desc.get("content"):
                        summary = normalize_text(meta_desc["content"])

                image = ld_meta.get("image") or image
                if not image:
                    meta_img = soup.find("meta", attrs={"property": "og:image"}) or soup.find(
                        "meta", attrs={"name": "twitter:image"}
                    )
                    if meta_img and meta_img.get("content"):
                        cand = meta_img["content"].strip()
                        if cand.startswith("http"):
                            image = cand

                if extracted_html:
                    content_soup = BeautifulSoup(extracted_html, "html.parser")
                    paragraphs = extract_paragraphs(content_soup)
                else:
                    fallback_node = (
                        soup.find("article")
                        or soup.find("div", attrs={"class": "post-content"})
                        or soup.find("div", attrs={"id": "post-body"})
                    )
                    if fallback_node:
                        paragraphs = extract_paragraphs(fallback_node)
            else:
                print(f"  HTTP {r.status_code} for {url}", flush=True)
        except Exception as e:
            print(f"  Error downloading {url}: {e}", flush=True)

    if (is_subscriber_only or len(paragraphs) <= 4) and archive_client and archive_client.ready:
        archive_paragraphs = archive_client.fetch_article_paragraphs(
            title,
            url,
            archive_selector=archive_selector,
            archive_text_match=archive_text_match,
        )
        if archive_paragraphs and (len(archive_paragraphs) > len(paragraphs) or len(archive_paragraphs) > 4):
            paragraphs = archive_paragraphs
            archive_enriched = True
            print(f"    -> Archive OK ({len(paragraphs)} paragraphes)", flush=True)

    if (is_subscriber_only or len(paragraphs) <= 4) and not archive_enriched:
        print("    -> Ignoré (skipped (incomplete))", flush=True)
        return None

    if not paragraphs and summary:
        paragraphs = [summary]

    return {
        "id": make_article_id(url, rss_item.get("guid", ""), react_id, title=title),
        "title": title,
        "author": author,
        "published": published,
        "summary": summary,
        "image": image,
        "paragraphs": paragraphs,
    }


def load_article_cache(cache_path: str | None) -> dict[str, dict]:
    if not cache_path or not os.path.exists(cache_path):
        return {}
    try:
        with open(cache_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        cache = {}
        for section in data.get("sections", []):
            for art in section.get("articles", []):
                art_id = art.get("id")
                if art_id and len(art.get("paragraphs", [])) > 4:
                    cache[art_id] = art
        print(f"Cache chargé : {len(cache)} articles complets depuis {cache_path}", flush=True)
        return cache
    except Exception as e:
        print(f"⚠️ Impossible de lire le cache {cache_path}: {e}", flush=True)
        return {}


def build_json_payload(
    max_articles: int = MAX_ARTICLES_PER_FEED,
    cache_path: str | None = None,
    source: str = "lesechos",
) -> dict:
    source_cfg = SOURCES[source]
    feeds = source_cfg["feeds"]
    archive_selector = source_cfg["archive_selector"]
    archive_text_match = source_cfg.get("archive_text_match")
    skip_direct_fetch = source_cfg.get("skip_direct_fetch", False)
    sections = []
    cache = load_article_cache(cache_path)
    revodoc_user = os.environ.get("REVODOC_USER", "")
    revodoc_pass = os.environ.get("REVODOC_PASS", "")

    with ArchiveClient(revodoc_user, revodoc_pass) as archive_client:
        for feed_title, feed_url in feeds:
            rss_items = parse_rss_feed(feed_title, feed_url)[:max_articles]
            articles = []
            for idx, item in enumerate(rss_items):
                art_id = make_article_id(item["url"], item.get("guid", ""), title=item.get("title", ""))
                if art_id in cache:
                    print(f"  [Cache] {art_id} réutilisé", flush=True)
                    articles.append(cache[art_id])
                    continue

                article = fetch_article_details(
                    item,
                    archive_client=archive_client,
                    archive_selector=archive_selector,
                    archive_text_match=archive_text_match,
                    skip_direct_fetch=skip_direct_fetch,
                )
                if article is not None:
                    articles.append(article)
                if idx < len(rss_items) - 1:
                    time.sleep(REQUEST_DELAY)

            if articles:
                sections.append({
                    "name": feed_title,
                    "articles": articles,
                })
            if max_articles <= 1:
                break

    return {
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sections": sections,
    }


def main():
    parser = argparse.ArgumentParser(description="Generates feed cache JSON.")
    parser.add_argument(
        "-o", "--output",
        default="feed_cache.json",
        help="Chemin du fichier JSON de sortie (défaut: feed_cache.json)",
    )
    parser.add_argument(
        "--max-articles",
        type=int,
        default=MAX_ARTICLES_PER_FEED,
        help="Nombre max d'articles par section (défaut: 30)",
    )
    parser.add_argument(
        "--cache",
        default="",
        help="Chemin vers un feed_cache.json précédent pour réutiliser les articles déjà récupérés",
    )
    parser.add_argument(
        "--source",
        choices=list(SOURCES.keys()),
        default="lesechos",
        help="Source à synchroniser (défaut: lesechos)",
    )
    args = parser.parse_args()

    payload = build_json_payload(
        max_articles=args.max_articles,
        cache_path=args.cache or None,
        source=args.source,
    )
    output_dir = os.path.dirname(os.path.abspath(args.output))
    if output_dir:
        os.makedirs(output_dir, exist_ok=True)

    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    total_articles = sum(len(s["articles"]) for s in payload["sections"])
    print(f"Done! Wrote {total_articles} articles across {len(payload['sections'])} sections to {args.output}", flush=True)


if __name__ == "__main__":
    main()
