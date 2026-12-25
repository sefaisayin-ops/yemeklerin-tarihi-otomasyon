#!/usr/bin/env python3
"""Yemeklerin Tarihi - bounded historical research and claim verification.

Discovery: Gemini candidate URLs, OpenAlex, Crossref, Internet Archive, and
optional Europeana. Search-engine/Google Scholar scraping is intentionally not used.
"""
from __future__ import annotations

import json
import re
import time
from io import BytesIO
from html.parser import HTMLParser
from urllib.parse import quote, urlparse

try:
    from pypdf import PdfReader
except ImportError:  # The workflow installs pypdf; keep a clear runtime fallback.
    PdfReader = None

import requests

def _fix_mojibake(value):
    """Yanlış kodlanmış UTF-8 metinlerini güvenli biçimde düzelt."""
    if not isinstance(value, str):
        return value

    for _ in range(2):
        try:
            fixed = value.encode("latin1").decode("utf-8")
            if fixed == value:
                break
            value = fixed
        except (UnicodeEncodeError, UnicodeDecodeError):
            break

    return value

OPENALEX = "https://api.openalex.org/works"
CROSSREF = "https://api.crossref.org/works"
INTERNET_ARCHIVE = "https://archive.org/advancedsearch.php"
EUROPEANA = "https://api.europeana.eu/record/v2/search.json"
TIMEOUT = (12, 35)
MAX_PAGE_BYTES = 8_000_000
MAX_PAGE_CHARS = 14_000
MAX_CANDIDATES = 40
MAX_SEARCH_QUERIES = 12
MAX_VERIFIED_SOURCES = 6
# Keep the original minimum source requirement and all claim thresholds unchanged.
MIN_VERIFIED_SOURCES = 2
MIN_SCENES = 5
MAX_SCENES = 10
MAX_PAGES_TO_SCREEN = 18
SOURCE_SCREEN_BATCH_SIZE = 5

MIN_GEMINI_RELEVANCE = 55
MIN_GEMINI_RELIABILITY = 45
MIN_SOURCE_QUOTE_LENGTH = 30

TRUSTED_HINTS = (
    ".edu", ".gov", ".ac.", "museum", "musee", "metmuseum", "britishmuseum",
    "smithsonian", "ox.ac.uk", "cam.ac.uk", "harvard.edu", "jstor.org",
    "britannica.com", "nationalgeographic.com", "who.int", "unesco.org",
    "loc.gov", "bl.uk", "gallica.bnf.fr", "wellcomecollection.org",
)
PRIMARY_HINTS = (
    "archive.org", "museum", "library", "manuscript", "collection",
    "catalog", "loc.gov", "bl.uk", "gallica", "europeana.eu",
)


class TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "nav", "footer", "header", "noscript", "svg", "form"):
            self.skip_depth += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style", "nav", "footer", "header", "noscript", "svg", "form") and self.skip_depth:
            self.skip_depth -= 1

    def handle_data(self, data):
        if not self.skip_depth:
            value = re.sub(r"\s+", " ", data).strip()
            if value:
                self.parts.append(value)


def _clean_url(url):
    url = str(url or "").strip()
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        return ""
    host = parsed.hostname.lower()
    if host in {"localhost", "127.0.0.1", "0.0.0.0", "::1"} or host.endswith((".local", ".internal")):
        return ""
    return url


def _host(url):
    return (urlparse(url).hostname or "").lower().removeprefix("www.")


def _registrable_domain(url):
    host = _host(url)
    parts = host.split(".")
    if len(parts) <= 2:
        return host
    # Multi-label public suffixes. In particular, edu.tr/gov.tr must not
    # collapse every Turkish university or public institution into one domain.
    multi_label_suffixes = {
        "co.uk", "org.uk", "ac.uk", "gov.uk", "com.au", "edu.au", "co.nz",
        "com.br", "co.jp", "edu.tr", "gov.tr", "com.tr", "org.tr", "net.tr",
        "bel.tr", "k12.tr", "pol.tr", "mil.tr", "av.tr", "dr.tr", "web.tr", "gen.tr",
    }
    if ".".join(parts[-2:]) in multi_label_suffixes:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _domain_trust(url):
    host = _host(url)
    if not host:
        return 0
    if host.endswith((".edu", ".gov", ".ac.uk", ".gov.uk")):
        return 25
    if any(hint in host for hint in TRUSTED_HINTS):
        return 25
    if host in ("doi.org", "crossref.org", "openalex.org"):
        return 18
    return 8


def _request_json(session, url, params, headers=None):
    """Small bounded retry for transient API limits/outages; never loop indefinitely."""
    request_headers = headers or {"Accept": "application/json"}
    for attempt in range(2):
        response = session.get(url, params=params, timeout=TIMEOUT, headers=request_headers)
        if response.status_code == 429 and attempt == 0:
            retry_after = response.headers.get("Retry-After", "")
            try:
                delay = max(2, min(12, int(float(retry_after)))) if retry_after else 5
            except (TypeError, ValueError):
                delay = 5
            print(f"API 429 hÄ±z sÄ±nÄ±rÄ±; {delay} saniye bekleyip bir kez daha denenecek: {urlparse(url).netloc}")
            response.close()
            time.sleep(delay)
            continue
        if response.status_code in (500, 502, 503, 504) and attempt == 0:
            response.close()
            time.sleep(2)
            continue
        response.raise_for_status()
        return response.json()
    response.raise_for_status()
    return response.json()


def _search_queries(story):
    """Use topic-specific English research phrases supplied with the story, plus fallbacks."""
    title = re.sub(r"\s+", " ", str(story.get("title", "")).strip())
    if not title:
        return []

    supplied = story.get("research_queries", [])
    if isinstance(supplied, str):
        supplied = [supplied]
    queries = []
    for item in supplied if isinstance(supplied, list) else []:
        query = re.sub(r"\s+", " ", str(item or "")).strip()
        if query and len(query) <= 180:
            queries.append(query)

    # Always retain the exact topic and a broad history fallback. The generated
    # English queries improve discovery without relaxing the title/page relevance gate.
    queries.extend([title, f"{title} origin history"])
    unique = []
    seen = set()
    for query in queries:
        key = query.casefold()
        if key not in seen:
            seen.add(key)
            unique.append(query)
        if len(unique) >= MAX_SEARCH_QUERIES:
            break
    return unique


_TOPIC_STOPWORDS = {
    "the", "and", "for", "with", "from", "that", "this", "into", "was", "were",
    "history", "story", "world", "food", "foods", "yemek", "yemekler", "tarih",
    "tarihi", "dÃ¼nya", "dÃ¼nyaya", "nasÄ±l", "neden", "gerÃ§ek", "gizem", "bir", "ile",
    "olan", "olarak", "kadar", "sonra", "Ã¶nce", "Ã§ok", "daha", "origin", "development",
    "yolculuk", "yolculuÄu", "serÃ¼ven", "serÃ¼veni", "keÅif", "keÅfi", "yÃ¼kseliÅ",
    "yÃ¼kseliÅi", "geÃ§miÅ", "geÃ§miÅi", "kÃ¶ken", "kÃ¶keni", "yayÄ±ldÄ±", "yayÄ±lÄ±ÅÄ±",
    # Generic clickbait/title words must never count as the food/topic anchor.
    "gizli", "gizemli", "gizem", "doÄuÅu", "doÄuÅ", "sÄ±r", "sÄ±rlarÄ±", "efsane", "efsaneleri", "unutulmuÅ", "kayÄ±p",
    "bilinmeyen", "ÅaÅÄ±rtÄ±cÄ±", "inanÄ±lmaz", "lezzet", "lezzetin", "sofra",
    "sofranÄ±n", "sofralar", "yemek", "yemeÄin", "yemeÄi", "mutfak", "mutfaÄÄ±n",
    "secret", "hidden", "lost",
    "forgotten", "unknown", "surprising", "mystery", "mysterious", "untold",
}
_TOPIC_ALIASES = {
    "vanilya": {"vanilla"}, "vanilla": {"vanilya"},
    "kahve": {"coffee", "coffeehouse", "coffeehouses", "coffea"},
    "coffee": {"kahve", "coffeehouse", "coffeehouses", "coffea"},
    "coffeehouse": {"kahve", "coffee", "coffeehouses"},
    "coffeehouses": {"kahve", "coffee", "coffeehouse"},
    "coffea": {"kahve", "coffee"},
    "Ã§ikolata": {"chocolate"}, "chocolate": {"Ã§ikolata"},
    "domates": {"tomato", "tomatoes"}, "tomato": {"domates"}, "tomatoes": {"domates"},
    "patates": {"potato", "potatoes"}, "potato": {"patates"}, "potatoes": {"patates"},
    "pirinÃ§": {"rice"}, "rice": {"pirinÃ§"},
    "makarna": {"pasta"}, "pasta": {"makarna"},
    "Ã§ay": {"tea"}, "tea": {"Ã§ay"},
    "pizza": {"pizza"},
    "dondurma": {"ice", "cream", "ice cream"}, "ice": {"dondurma"},
    "zeytinyaÄÄ±": {"olive", "oil", "olive oil"}, "zeytinyaÄ": {"olive", "oil", "olive oil"}, "olive": {"zeytinyaÄÄ±", "zeytinyaÄ"},
    "ekmek": {"bread"}, "bread": {"ekmek"},
    "yoÄurt": {"yogurt", "yoghurt"}, "yogurt": {"yoÄurt"}, "yoghurt": {"yoÄurt"},
}


def _tokens(value):
    """Unicode-safe words; Python 3's default Unicode regex handles Turkish letters."""
    return re.findall(r"[^\W_]+", str(value or "").casefold(), flags=re.UNICODE)


def _strip_turkish_suffix(token):
    """Remove only common Turkish inflections, without broad six-letter stemming."""
    suffixes = (
        "larÄ±ndan", "lerinden", "larÄ±nÄ±n", "lerinin", "larÄ±na", "lerine",
        "larÄ±ndan", "lerinden", "larÄ±nÄ±n", "lerinin", "larÄ±nÄ±n", "lerinin",
        "larÄ±mÄ±z", "lerimiz", "larÄ±mÄ±z", "lerimiz", "larÄ±nÄ±n", "lerinin",
        "lardan", "lerden", "larÄ±n", "lerin", "larÄ±", "leri", "dan", "den",
        "tan", "ten", "Ä±nÄ±n", "inin", "unun", "Ã¼nÃ¼n", "nÄ±n", "nin", "nun", "nÃ¼n",
        "Ä±na", "ine", "una", "Ã¼ne", "in", "Ä±n", "un", "Ã¼n",
    )
    for suffix in sorted(set(suffixes), key=len, reverse=True):
        if len(token) - len(suffix) >= 4 and token.endswith(suffix):
            return token[:-len(suffix)]
    return token


_HISTORICAL_CONTEXT_TERMS = {
    "history", "historical", "historic", "origin", "origins", "ancient", "antiquity",
    "medieval", "middle", "ages", "early", "trade", "trading", "culinary", "cuisine",
    "gastronomy", "tradition", "traditional", "archaeology", "archaeological",
    "manuscript", "archive", "archives", "record", "records", "century", "centuries",
    "tarih", "tarihi", "tarihsel", "kÃ¶ken", "kÃ¶keni", "antik", "antikÃ§aÄ", "ortaÃ§aÄ",
    "osmanlÄ±", "gelenek", "geleneksel", "kÃ¼ltÃ¼r", "kÃ¼ltÃ¼rel", "ticaret", "arÅiv",
    "kayÄ±t", "kayÄ±tlarÄ±", "el yazmasÄ±", "yÃ¼zyÄ±l", "yÃ¼zyÄ±lda", "arkeoloji", "arkeolojik",
    # Bozulmuş Türkçe kelimeleri ve eş anlamlıları düzelt.
    }
    
_TOPIC_STOPWORDS = {
    _fix_mojibake(x) for x in _TOPIC_STOPWORDS
}

_TOPIC_ALIASES = {
    _fix_mojibake(key): {
        _fix_mojibake(value) for value in values
    }
    for key, values in _TOPIC_ALIASES.items()
}

_HISTORICAL_CONTEXT_TERMS = {
    _fix_mojibake(x) for x in _HISTORICAL_CONTEXT_TERMS
}


def _topic_base_token(token):
    """Apply Turkish suffix stripping only when the token plausibly is Turkish."""
    stripped = _strip_turkish_suffix(token)
    if stripped == token:
        return token
    if any(char in token for char in "çğıöşü") or stripped in _TOPIC_ALIASES:
        return stripped
    return token


def _topic_terms(story):
    """Return only the food/topic anchors from the title.

    Research-query words such as geography, people, or historical themes must
    never become topic anchors: doing so lets an unrelated page pass merely
    because it mentions one incidental word from a generated search query.
    """
    title = str(story.get("title", ""))
    terms = set()
    for word in _tokens(title):
        base = _topic_base_token(word)
        if len(base) >= 4 and base not in _TOPIC_STOPWORDS:
            terms.add(base)
            terms.update(_TOPIC_ALIASES.get(base, ()))
    return terms


def _matches_topic(text, story_terms):
    if not story_terms:
        return False
    words = set(_tokens(text))
    normalized = {_strip_turkish_suffix(word) for word in words}
    for term in story_terms:
        if term in words or term in normalized:
            return True
        for alias in _TOPIC_ALIASES.get(term, ()):
            if alias in words or alias in normalized:
                return True
    return False


def _candidate_is_relevant(item, story_terms):
    """Reject clearly unrelated titles before downloading page text."""
    return _matches_topic(item.get("title", ""), story_terms)



def _has_historical_context(text):
    words = set(_tokens(text))
    return bool(words & _HISTORICAL_CONTEXT_TERMS)


def _page_is_relevant(page_text, story_terms, candidate_title=""):
    """Require topic-specific evidence and a historical signal.

    If the candidate title itself does not identify the food, require at least
    two topic mentions in the retrieved text to avoid incidental references.
    """
    if not _matches_topic(page_text, story_terms):
        return False
    title_matches = _matches_topic(candidate_title, story_terms)
    topic_mentions = sum(1 for token in _tokens(page_text) if token in story_terms)
    if not title_matches and topic_mentions < 2:
        return False
    return _has_historical_context(page_text) or _has_historical_context(candidate_title)


def _http_status_from_exception(exc):
    response = getattr(exc, "response", None)
    return getattr(response, "status_code", None)


def discover_academic_sources(topic, session=None, mailto=""):
    """Discover candidates; stop querying OpenAlex after a rate-limit response."""
    session = session or requests.Session()
    found = []
    ua = f"YemeklerinTarihiResearch/2.0 (mailto:{mailto})" if mailto else "YemeklerinTarihiResearch/2.0"
    headers = {"User-Agent": ua, "Accept": "application/json"}
    openalex_rate_limited = False
    for query in (topic if isinstance(topic, list) else [topic]):
        if not query:
            continue
        if not openalex_rate_limited:
            try:
                data = _request_json(session, OPENALEX, {
                    "search": query, "per-page": 12,
                    "select": "id,doi,title,publication_year,authorships,primary_location,type,cited_by_count",
                }, headers)
                for work in data.get("results", []):
                    loc = work.get("primary_location") or {}
                    landing = loc.get("landing_page_url") or (loc.get("source") or {}).get("homepage_url")
                    doi = work.get("doi") or ""
                    url = _clean_url(landing or doi)
                    if not url and doi:
                        url = _clean_url("https://doi.org/" + doi.removeprefix("https://doi.org/"))
                    if url:
                        found.append({
                            "title": work.get("title") or "Academic work", "url": url,
                            "provider": "OpenAlex", "year": work.get("publication_year"),
                            "authors": len(work.get("authorships") or []),
                            "cited_by": work.get("cited_by_count", 0), "type": work.get("type", ""),
                        })
            except Exception as exc:
                print(f"OpenAlex aramasÄ± baÅarÄ±sÄ±z ({query[:70]}): {exc}")
                if _http_status_from_exception(exc) == 429:
                    openalex_rate_limited = True
                    print("OpenAlex 429 hÄ±z sÄ±nÄ±rÄ± verdi; bu Ã§alÄ±Åmada kalan OpenAlex sorgularÄ± atlanacak, diÄer saÄlayÄ±cÄ±lar devam edecek.")
        else:
            print(f"OpenAlex atlandÄ± (Ã¶nceki 429 yanÄ±tÄ±): {query[:70]}")

        # Crossref is an independent provider; continue even if OpenAlex throttles us.
        try:
            data = _request_json(session, CROSSREF, {
                "query.bibliographic": query, "rows": 12,
                "select": "title,URL,DOI,published,author,type,publisher,is-referenced-by-count",
            }, headers)
            for item in data.get("message", {}).get("items", []):
                url = _clean_url(item.get("URL"))
                title = (item.get("title") or [""])[0]
                if url and title:
                    date_parts = (item.get("published") or {}).get("date-parts") or [[]]
                    year = date_parts[0][0] if date_parts and date_parts[0] else None
                    found.append({
                        "title": title, "url": url, "provider": "Crossref", "year": year,
                        "authors": len(item.get("author") or []),
                        "cited_by": item.get("is-referenced-by-count", 0),
                        "publisher": item.get("publisher", ""), "type": item.get("type", ""),
                    })
        except Exception as exc:
            print(f"Crossref aramasÄ± baÅarÄ±sÄ±z ({query[:70]}): {exc}")
        time.sleep(1.0)
    return _unique_candidates(found)


def discover_internet_archive_sources(topic, session=None):
    session = session or requests.Session()
    found = []
    for query in (topic if isinstance(topic, list) else [topic]):
        try:
            data = _request_json(session, INTERNET_ARCHIVE, {
                "q": f"({query}) AND mediatype:(texts)", "fl[]": ["identifier", "title", "year", "creator", "mediatype"],
                "rows": 8, "page": 1, "output": "json",
            })
            for doc in data.get("response", {}).get("docs", []):
                identifier = doc.get("identifier")
                if identifier:
                    found.append({
                        "title": doc.get("title") or identifier,
                        "url": f"https://archive.org/details/{quote(identifier, safe='')}",
                        "provider": "Internet Archive", "year": doc.get("year"),
                        "authors": 1 if doc.get("creator") else 0,
                        "publisher": "Internet Archive", "type": doc.get("mediatype", "text"),
                    })
        except Exception as exc:
            print(f"Internet Archive aramasÄ± baÅarÄ±sÄ±z ({query[:70]}): {exc}")
    return _unique_candidates(found)


def discover_europeana_sources(topic, session=None, api_key=""):
    """Europeana discovery is enabled only when the user supplies an API key."""
    if not api_key:
        return []
    session = session or requests.Session()
    found = []
    for query in (topic if isinstance(topic, list) else [topic]):
        try:
            data = _request_json(session, EUROPEANA, {"wskey": api_key, "query": query, "rows": 8, "profile": "rich"})
            for item in data.get("items", []):
                item_id = str(item.get("id", "")).strip()
                if item_id:
                    found.append({
                        "title": (item.get("title") or [item_id])[0],
                        "url": "https://www.europeana.eu/item" + item_id,
                        "provider": "Europeana", "year": (item.get("year") or [None])[0],
                        "authors": len(item.get("dcCreator") or []),
                        "publisher": "Europeana", "type": "collection item",
                    })
        except Exception as exc:
            print(f"Europeana aramasÄ± baÅarÄ±sÄ±z ({query[:70]}): {exc}")
    return _unique_candidates(found)


def _unique_candidates(items):
    unique, seen = [], set()
    for item in items:
        url = _clean_url(item.get("url"))
        key = url.rstrip("/").lower()
        if url and key not in seen:
            seen.add(key)
            unique.append({**item, "url": url})
    return unique



def _diverse_candidates(items, limit=MAX_CANDIDATES):
    """Round-robin providers so one API cannot crowd out all other discovery sources."""
    unique = _unique_candidates(items)
    order = ("Gemini", "OpenAlex", "Crossref", "Internet Archive", "Europeana")
    groups = {provider: [] for provider in order}
    for item in unique:
        groups.setdefault(item.get("provider", "Other"), []).append(item)
    # Within each provider, prefer institutional/academic hosts before generic pages.
    for provider_items in groups.values():
        provider_items.sort(key=lambda item: _domain_trust(item.get("url", "")), reverse=True)
    selected = []
    while len(selected) < limit:
        added = False
        for provider in list(order) + [p for p in groups if p not in order]:
            if groups.get(provider):
                selected.append(groups[provider].pop(0))
                added = True
                if len(selected) >= limit:
                    break
        if not added:
            break
    return selected

def fetch_page_text(url, session=None):
    """Fetch bounded HTML or text-based PDF; scanned PDFs without text are rejected."""
    session = session or requests.Session()
    response = session.get(url, timeout=TIMEOUT, allow_redirects=True, stream=True, headers={
        "User-Agent": "Mozilla/5.0 (compatible; YemeklerinTarihiResearch/2.1)",
        "Accept": "text/html,application/xhtml+xml,application/pdf;q=0.9,*/*;q=0.5",
    })
    try:
        response.raise_for_status()
        final_url = _clean_url(response.url)
        if not final_url:
            raise ValueError("Kaynak HTTPS dÄ±ÅÄ±na yÃ¶nlendirildi veya gÃ¼venli URL deÄil")
        ctype = response.headers.get("Content-Type", "").lower()
        chunks, total = [], 0
        for chunk in response.iter_content(65536):
            if not chunk:
                continue
            total += len(chunk)
            if total > MAX_PAGE_BYTES:
                raise ValueError(f"Kaynak {MAX_PAGE_BYTES // 1_000_000} MB sÄ±nÄ±rÄ±nÄ± aÅÄ±yor")
            chunks.append(chunk)
        raw = b"".join(chunks)
        is_pdf = "application/pdf" in ctype or urlparse(final_url).path.lower().endswith(".pdf") or raw.startswith(b"%PDF-")

        if is_pdf:
            if PdfReader is None:
                raise ValueError("PDF okumak iÃ§in pypdf kurulu deÄil; workflow baÄÄ±mlÄ±lÄ±ÄÄ± kontrol edilmeli")
            try:
                reader = PdfReader(BytesIO(raw), strict=False)
                if reader.is_encrypted:
                    try:
                        reader.decrypt("")
                    except Exception:
                        raise ValueError("Åifreli PDF okunamadÄ±")
                pages = []
                for page in reader.pages[:12]:
                    page_text = page.extract_text() or ""
                    if page_text.strip():
                        pages.append(page_text)
                    if sum(len(x) for x in pages) >= MAX_PAGE_CHARS:
                        break
                text = re.sub(r"\s+", " ", " ".join(pages)).strip()
            except ValueError:
                raise
            except Exception as exc:
                raise ValueError(f"PDF metni Ã§Ä±karÄ±lamadÄ±: {exc}") from exc
            if len(text) < 400:
                raise ValueError("PDF taranmÄ±Å/gÃ¶rÃ¼ntÃ¼ tabanlÄ± veya yeterli seÃ§ilebilir metin iÃ§ermiyor")
            return final_url, text[:MAX_PAGE_CHARS]

        if "text/html" not in ctype and "xhtml" not in ctype:
            raise ValueError(f"HTML/PDF olmayan kaynak: {ctype or 'content-type yok'}")
        encoding = response.encoding or "utf-8"
        html = raw.decode(encoding, errors="replace")
        parser = TextExtractor()
        parser.feed(html)
        text = re.sub(r"\s+", " ", " ".join(parser.parts)).strip()
        if len(text) < 400:
            raise ValueError("Sayfadan yeterli okunabilir metin alÃÂ±namadÃÂ±")
        return final_url, text[:MAX_PAGE_CHARS]
    finally:
        response.close()


def _source_base_score(source, text):
    url = source.get("url", "")
    score = _domain_trust(url)  # 0-25 publisher/institution signal
    provider = source.get("provider")
    if provider in ("OpenAlex", "Crossref"):
        score += 10
    elif provider in ("Internet Archive", "Europeana"):
        score += 8
    if source.get("year"):
        score += 4
    if source.get("authors"):
        score += 3
    if source.get("cited_by", 0) >= 10:
        score += 5
    if any(hint in _host(url) for hint in PRIMARY_HINTS):
        score += 8
    if len(text) > 2500:
        score += 5
    return min(50, score)
    
    
    
def _gemini_screen_sources(candidates, story, gemini_json):
    """
    Kaynakların gerçek metnini Gemini'ye inceletir.
    Dengeli eleme: konu ilgisi, tarihsel içerik, güvenilirlik
    ve birebir kaynak alıntısı birlikte değerlendirilir.
    """

    if not candidates:
        return []

    accepted = []
    topic = str(story.get("title", "")).strip()

    for start in range(0, len(candidates), SOURCE_SCREEN_BATCH_SIZE):
        batch = candidates[start:start + SOURCE_SCREEN_BATCH_SIZE]

        compact = []

        for source in batch:
            compact.append({
                "id": source["id"],
                "title": source.get("title", ""),
                "url": source.get("url", ""),
                "provider": source.get("provider", ""),
                "publisher": source.get("publisher", ""),
                "year": source.get("year"),
                "base_score": source.get("base_score", 0),
                "text": source.get("text", "")[:3000],
            })

        prompt = f"""
Sen tarih araştırması yapan dikkatli bir kaynak değerlendirme uzmanısın.

KONU:
{topic}

Aşağıdaki kaynakların GERÇEK METİNLERİNİ incele.
Yalnızca başlığa veya internet sitesinin adına bakarak karar verme.

Her kaynak için şu değerlendirmeleri yap:

1. relevance:
Kaynak, belirtilen yemek veya konu hakkında gerçekten bilgi veriyor mu?
0-100 arasında puanla.

2. historical:
Kaynakta konuyla ilgili tarihsel bilgi, kayıt, belge,
araştırma veya geçmişe ilişkin somut bilgi var mı?
true veya false.

3. reliability:
Kaynağın yayıncısı, yazarı, kurumsal niteliği,
araştırma yöntemi ve kaynak gösterme durumu ne kadar güvenilir?
0-100 arasında puanla.

4. quote:
Kaynağın konuyla ilgisini gösteren, metinden
BİREBİR alınmış en az 30 karakterlik bir alıntı ver.
Uygun alıntı yoksa boş bırak.

5. reason:
Kararını kısa ve somut biçimde açıkla.

DENGELİ ELEME KURALLARI:
- Üniversite, müze, kütüphane, arşiv ve akademik yayınlar
  güvenilirlik açısından olumlu değerlendirilmelidir.
- Birincil tarihî belgeler değerlidir.
- Güvenilir bir kurumun sayfası sırf akademik makale
  olmadığı için elenmemelidir.
- Genel bloglar, kaynaksız iddialar ve reklam içerikleri
  düşük güvenilirlik almalıdır.
- Yalnızca konu adının geçmesi yeterli değildir.
- Kaynakta bulunmayan bilgiyi varmış gibi gösterme.
- Emin değilsen yüksek puan verme.
- Kaynak metnini değiştirme veya alıntı uydurma.

Yalnızca geçerli JSON döndür:

{{
  "evaluations": [
    {{
      "source_id": "P1",
      "relevance": 80,
      "historical": true,
      "reliability": 75,
      "quote": "Kaynak metninden birebir alıntı...",
      "reason": "Kısa değerlendirme"
    }}
  ]
}}

KAYNAKLAR:
{json.dumps(compact, ensure_ascii=False)}
"""

        try:
            result = gemini_json(prompt)
        except Exception as exc:
            print(f"Gemini kaynak eleme hatası: {exc}")
            continue

        evaluations = (
            result.get("evaluations", [])
            if isinstance(result, dict)
            else []
        )

        evaluation_map = {}

        for row in evaluations:
            if not isinstance(row, dict):
                continue

            source_id = str(row.get("source_id", "")).strip()

            if source_id:
                evaluation_map[source_id] = row

        for source in batch:
            evaluation = evaluation_map.get(source["id"])

            if not evaluation:
                print(
                    f"Gemini değerlendirme üretmedi; kaynak elendi: "
                    f"{source.get('title', '')[:80]}"
                )
                continue

            try:
                relevance = max(
                    0, min(100, int(evaluation.get("relevance", 0)))
                )
                reliability = max(
                    0, min(100, int(evaluation.get("reliability", 0)))
                )
            except (TypeError, ValueError):
                continue

            historical = evaluation.get("historical") is True
            quote = str(evaluation.get("quote", "")).strip()

            normalized_quote = _normal_text(quote)
            normalized_text = _normal_text(source.get("text", ""))

            quote_valid = (
                len(quote) >= MIN_SOURCE_QUOTE_LENGTH
                and normalized_quote in normalized_text
            )

            if relevance < MIN_GEMINI_RELEVANCE:
                print(f"Konu ilgisi düşük; kaynak elendi: {source['title'][:80]}")
                continue

            if not historical:
                print(f"Tarihsel içerik yetersiz; kaynak elendi: {source['title'][:80]}")
                continue

            if reliability < MIN_GEMINI_RELIABILITY:
                print(f"Güvenilirlik puanı düşük; kaynak elendi: {source['title'][:80]}")
                continue

            if not quote_valid:
                print(f"Birebir kanıt alıntısı doğrulanamadı; kaynak elendi: {source['title'][:80]}")
                continue

            # Üç ölçütü birlikte puanla.
            base_score = source.get("base_score", 0)

            final_score = (
                relevance * 0.45
                + reliability * 0.35
                + min(100, base_score * 2) * 0.20
            )

            source["gemini_relevance"] = relevance
            source["gemini_reliability"] = reliability
            source["gemini_quote"] = quote
            source["gemini_reason"] = str(
                evaluation.get("reason", "")
            )[:500]
            source["screen_score"] = round(final_score, 2)

            accepted.append(source)

            print(
                f"Kaynak elemeden geçti: {source['title'][:70]} "
                f"| İlgi: {relevance} "
                f"| Güvenilirlik: {reliability} "
                f"| Toplam: {final_score:.1f}"
            )

    accepted.sort(
        key=lambda item: item.get("screen_score", 0),
        reverse=True
    )

    return accepted


def _split_narration_sentences(story):
    rows = []
    for scene_index, scene in enumerate(story.get("scenes", []) or []):
        narration = str(scene.get("narration", "") or "").strip()
        sentences = [x.strip() for x in re.split(r"(?<=[.!?])\s+", narration) if x.strip()]
        for sentence_index, sentence in enumerate(sentences):
            rows.append({
                "sentence_id": f"S{len(rows) + 1}",
                "scene_index": scene_index,
                "sentence_index": sentence_index,
                "sentence": sentence,
            })
    return rows


def _normal_text(value):
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()


def _extract_claims(story, gemini_json):
    sentence_rows = _split_narration_sentences(story)
    if not sentence_rows:
        raise RuntimeError("Senaryoda doÄrulanabilir anlatÄ±m cÃ¼mlesi bulunamadÄ±.")
    prompt = f"""AÅaÄÄ±daki numaralÄ± TÃ¼rkÃ§e anlatÄ±m cÃ¼mlelerindeki somut, tarihsel olarak sÄ±nanabilir iddialarÄ± Ã§Ä±kar.
Her iddia iÃ§in iddianÄ±n bulunduÄu cÃ¼mlenin sentence_id deÄerini aynen ver. Bir cÃ¼mlede birden fazla ayrÄ± olgu varsa ayrÄ± iddialar oluÅtur; aynÄ± cÃ¼mle iÃ§in aynÄ± sentence_id kullan.
YalnÄ±zca listelenen cÃ¼mlelerde gerÃ§ekten anlatÄ±lan olgularÄ± yaz; yeni bilgi ekleme. Yorum ve retorik sorularÄ± iddia sayma. En fazla 12 iddia.
YalnÄ±zca JSON: {{"claims":[{{"sentence_id":"S1","claim":"...","importance":"high|medium|low"}}]}}
CÃMLELER:
{json.dumps(sentence_rows, ensure_ascii=False)}"""
    result = gemini_json(prompt)
    claims = result.get("claims", []) if isinstance(result, dict) else []
    sentence_map = {row["sentence_id"]: row for row in sentence_rows}
    cleaned = []
    for item in claims[:12]:
        if not isinstance(item, dict):
            continue
        claim = str(item.get("claim", "")).strip()
        source = sentence_map.get(str(item.get("sentence_id", "")).strip())
        if not claim or not source:
            continue
        cleaned.append({
            "id": f"C{len(cleaned)+1}",
            "claim": claim,
            "importance": item.get("importance", "medium") if item.get("importance") in ("high", "medium", "low") else "medium",
            "sentence_id": source["sentence_id"],
            "source_scene_index": source["scene_index"],
            "source_sentence_index": source["sentence_index"],
            "source_sentence": source["sentence"],
        })
    if not cleaned:
        raise RuntimeError("Gemini iddialarÄ± orijinal anlatÄ±m cÃ¼mleleriyle eÅleÅtiremedi; doÄrulama durduruldu.")
    return cleaned


def _evaluate_claims(claims, sources, gemini_json):
    # Keep each source excerpt bounded to control prompt size.
    compact_sources = [{"id": s["id"], "title": s["title"], "url": s["url"], "publisher": s.get("publisher", ""), "text": s["text"][:5000]} for s in sources]
    prompt = f"""YalnÄ±zca aÅaÄÄ±daki kaynak metinlerini kullanarak tarihsel iddialarÄ± denetle. Her iddia-kaynak Ã§ifti iÃ§in supported, contradicted veya not_enough ver. Sadece konu benzerliÄi destek deÄildir. supported veya contradicted diyebilmek iÃ§in kaynak metninden kÄ±sa ve BÄ°REBÄ°R alÄ±ntÄ± quote alanÄ±na kopyala. AlÄ±ntÄ± kaynak metninde aynen bulunmuyorsa not_enough seÃ§. Kaynakta olmayan tarih/kiÅi/olay ekleme. AynÄ± yayÄ±ncÄ±ya ait kaynaklarÄ± baÄÄ±msÄ±z sayma. Her iddia iÃ§in mÃ¼mkÃ¼nse bÃ¼tÃ¼n kaynaklarÄ± deÄerlendir.
YalnÄ±zca JSON: {{\"assessments\":[{{\"claim_id\":\"C1\",\"source_id\":\"S1\",\"status\":\"supported|contradicted|not_enough\",\"quote\":\"kaynak metninden birebir kÄ±sa alÄ±ntÄ± veya boÅ\",\"reason\":\"kÄ±sa aÃ§Ä±klama\"}}]}}
Ä°DDÄ°ALAR:\n{json.dumps(claims, ensure_ascii=False)}
KAYNAKLAR:\n{json.dumps(compact_sources, ensure_ascii=False)}"""
    result = gemini_json(prompt)
    raw = result.get("assessments", []) if isinstance(result, dict) else []
    source_map = {s["id"]: s for s in sources}
    valid_claims = {c["id"] for c in claims}
    cleaned = []
    for row in raw:
        if not isinstance(row, dict):
            continue
        claim_id, source_id = row.get("claim_id"), row.get("source_id")
        if claim_id not in valid_claims or source_id not in source_map:
            continue
        status = row.get("status")
        quote_text = str(row.get("quote", "")).strip()
        source_text = source_map[source_id]["text"]
        # Exact normalized quote check prevents unsupported model-generated evidence from counting.
        norm = lambda value: re.sub(r"\s+", " ", str(value or "")).strip().casefold()
        quote_valid = bool(quote_text) and norm(quote_text) in norm(source_text)
        if status in ("supported", "contradicted") and not quote_valid:
            status = "not_enough"
        if status not in ("supported", "contradicted", "not_enough"):
            status = "not_enough"
        cleaned.append({
            "claim_id": claim_id, "source_id": source_id, "status": status,
            "quote": quote_text if quote_valid else "",
            "reason": str(row.get("reason", ""))[:500],
        })
    return cleaned


def _claim_results(claims, sources, assessments):
    by_claim = {}
    for row in assessments:
        by_claim.setdefault(row["claim_id"], []).append(row)
    results = []
    for claim in claims:
        rows = by_claim.get(claim["id"], [])
        supported_ids = {r["source_id"] for r in rows if r["status"] == "supported"}
        contradicted = [r for r in rows if r["status"] == "contradicted"]
        supporting = [s for s in sources if s["id"] in supported_ids]
        independent = {_registrable_domain(s["url"]) for s in supporting}
        primary_signal = any(_looks_like_primary_source(s) for s in supporting)
        institutional = any(_domain_trust(s["url"]) >= 25 for s in supporting)
        # High-impact claims need two independent domains; other claims need one.
        # Institutional support and the absence of verified counter-evidence remain mandatory.
        required_sources = 2 if claim.get("importance") == "high" else 1
        passed = len(independent) >= required_sources and institutional and not contradicted
        results.append({
            **claim, "required_independent_sources": required_sources,
            "supported_source_count": len(independent),
            "institutional_support": institutional,
            "primary_source_signal": primary_signal,
            "contradictions": len(contradicted), "passed": passed,
            "evidence": [{"source_id": r["source_id"], "quote": r["quote"], "reason": r["reason"]}
                         for r in rows if r["status"] == "supported"],
            "counter_evidence": [{"source_id": r["source_id"], "quote": r["quote"], "reason": r["reason"]}
                                 for r in contradicted],
        })
    return results


def _looks_like_primary_source(source):
    """Heuristic repository/catalog signal; it is not proof that an item is primary."""
    host = _host(source.get("url", ""))
    title = str(source.get("title", "")).lower()
    provider = source.get("provider", "")
    return (
        provider in ("Internet Archive", "Europeana")
        or any(hint in host for hint in PRIMARY_HINTS)
        or any(word in title for word in ("manuscript", "catalogue", "catalog", "archive", "collection", "record"))
    )


def _score_sources(sources, assessments):
    """Transparent heuristic: institution 25, direct support 30, primary signal 20,
    metadata 10, independent corroboration 15. Not a probability of truth.
    """
    by_claim = {}
    for row in assessments:
        by_claim.setdefault(row["claim_id"], []).append(row)

    for source in sources:
        rows = [r for r in assessments if r["source_id"] == source["id"]]
        supported = sum(r["status"] == "supported" for r in rows)
        contradicted = sum(r["status"] == "contradicted" for r in rows)
        institution_points = _domain_trust(source["url"])  # 0-25
        direct_points = min(30, supported * 10)
        primary_signal = _looks_like_primary_source(source)
        primary_points = 20 if primary_signal else 0
        metadata_points = min(10, (5 if source.get("year") else 0) + (5 if source.get("authors") else 0))
        corroboration_points = 0
        for claim_rows in by_claim.values():
            this_supported = any(r["source_id"] == source["id"] and r["status"] == "supported" for r in claim_rows)
            other_domains = {
                _registrable_domain(next(s["url"] for s in sources if s["id"] == r["source_id"]))
                for r in claim_rows
                if r["status"] == "supported" and r["source_id"] != source["id"]
            }
            if this_supported and other_domains:
                corroboration_points += 5
        corroboration_points = min(15, corroboration_points)
        # Verified counter-evidence reduces, but does not erase, a source's score.
        penalty = min(20, contradicted * 10)
        breakdown = {
            "institutional_reputation": institution_points,
            "direct_claim_support": direct_points,
            "primary_source_signal": primary_points,
            "author_publication_metadata": metadata_points,
            "independent_corroboration": corroboration_points,
            "counter_evidence_penalty": -penalty,
        }
        source["score"] = max(0, min(100, sum(breakdown.values())))
        source["score_breakdown"] = breakdown
        source["support_count"] = supported
        source["contradiction_count"] = contradicted
        source["primary_source_signal"] = primary_signal



def _local_remove_unsupported_claims(story, claim_report):
    """Remove only the exact source sentence attached during claim extraction."""
    revised = json.loads(json.dumps(story, ensure_ascii=False))
    failed = [c for c in claim_report if not c.get("passed")]
    if not failed:
        return revised, []

    remove_map = {}
    removed_claims = []
    for claim in failed:
        try:
            scene_index = int(claim["source_scene_index"])
            sentence_index = int(claim["source_sentence_index"])
            expected_sentence = str(claim["source_sentence"]).strip()
            sentence_id = str(claim["sentence_id"])
        except (KeyError, TypeError, ValueError):
            raise RuntimeError("Desteklenmeyen iddia iÃ§in gÃ¼venilir cÃ¼mle konumu bulunamadÄ±; video durduruldu.")

        scenes = revised.get("scenes", [])
        if scene_index < 0 or scene_index >= len(scenes):
            raise RuntimeError("Desteklenmeyen iddianÄ±n sahne konumu geÃ§ersiz; video durduruldu.")
        sentences = [x.strip() for x in re.split(r"(?<=[.!?])\s+", str(scenes[scene_index].get("narration", "")).strip()) if x.strip()]
        if sentence_index < 0 or sentence_index >= len(sentences) or _normal_text(sentences[sentence_index]) != _normal_text(expected_sentence):
            raise RuntimeError("Ä°ddia ile orijinal anlatÄ±m cÃ¼mlesi birebir eÅleÅmedi; video durduruldu.")

        remove_map.setdefault(scene_index, set()).add(sentence_index)
        removed_claims.append({
            "claim": claim.get("claim", ""),
            "sentence_id": sentence_id,
            "removed_sentence": sentences[sentence_index],
            "reason": "DoÄrulanmayan iddiaya baÄlÄ± orijinal cÃ¼mle, konum bilgisiyle tamamen Ã§Ä±karÄ±ldÄ±.",
        })

    kept_scenes = []
    for scene_index, scene in enumerate(revised.get("scenes", [])):
        sentences = [x.strip() for x in re.split(r"(?<=[.!?])\s+", str(scene.get("narration", "")).strip()) if x.strip()]
        removed_indices = remove_map.get(scene_index, set())
        kept = [sentence for idx, sentence in enumerate(sentences) if idx not in removed_indices]
        new_narration = " ".join(kept).strip()
        if new_narration:
            scene["narration"] = new_narration
            scene.setdefault("video_query", scene.get("image_query", ""))
            scene.setdefault("camera", "push-in")
            kept_scenes.append(scene)

    if not MIN_SCENES <= len(kept_scenes) <= MAX_SCENES:
        raise RuntimeError(
            f"GÃ¼venli yerel dÃ¼zeltme sonrasÄ±nda {len(kept_scenes)} sahne kaldÄ±; "
            f"video iÃ§in {MIN_SCENES}-{MAX_SCENES} sahne gerekiyor. Yeni bilgi uydurulmadÄ±."
        )
    revised["scenes"] = kept_scenes
    return revised, removed_claims

def _story_word_count(story):
    narration = " ".join(
        str(scene.get("narration", ""))
        for scene in (story.get("scenes", []) or [])
        if isinstance(scene, dict)
    )
    return len(_tokens(narration))


def _repair_candidate_length(candidate, evidence_sources, gemini_json):
    """Senaryoyu yalnızca doğrulanmış kaynaklara dayanarak hedef uzunluğa getir."""

    if not isinstance(candidate, dict):
        raise RuntimeError("Gemini geçerli bir senaryo nesnesi üretmedi.")

    scenes = candidate.get("scenes", [])

    if not isinstance(scenes, list):
        scenes = []

    # Sahne sayısı geçersizse güvenli biçimde 5 sahne hedefle.
    scene_count = len(scenes) if MIN_SCENES <= len(scenes) <= MAX_SCENES else 5

    per_scene = 16 if scene_count == 5 else 14

    for attempt in range(1, 4):
        word_count = _story_word_count(candidate)

        if (
            len(candidate.get("scenes", [])) == scene_count
            and 75 <= word_count <= 95
        ):
            print(f"Senaryo uzunluğu uygun: {word_count} kelime.")
            return candidate

        prompt = f"""
Sen Türkçe tarih videosu editörüsün.

Görevin aşağıdaki senaryoyu SADECE verilen kaynak metinlerine dayanarak
yeniden düzenlemektir.

ZORUNLU KURALLAR:
- Tam olarak {scene_count} sahne üret.
- Toplam anlatım 75-95 Türkçe kelime olsun.
- Her sahne yaklaşık {per_scene} kelime olsun.
- Her sahnede tek ana tarihsel olgu anlat.
- Kaynakta bulunmayan hiçbir tarih, kişi, yer, sayı veya olay ekleme.
- Aynı bilgiyi tekrar ederek kelime sayısını doldurma.
- Kaynakta olmayan nedensellik veya köken iddiası üretme.
- Sahne sayısını kesinlikle değiştirme.
- Görsel arama ifadeleri somut İngilizce olsun.

Her sahnede şu alanlar zorunlu:
narration
video_query
image_query
camera

Yalnızca geçerli JSON döndür:
{{
  "title": "...",
  "description": "...",
  "scenes": [...]
}}

Mevcut senaryo:
{json.dumps(candidate, ensure_ascii=False)}

Gerçek kaynak metinleri:
{json.dumps(evidence_sources, ensure_ascii=False)}
"""

        print(
            f"Senaryo uzunluk düzeltmesi "
            f"({attempt}/3): mevcut {word_count} kelime."
        )

        repaired = gemini_json(prompt)

        if not isinstance(repaired, dict):
            continue

        repaired_scenes = repaired.get("scenes", [])

        if not isinstance(repaired_scenes, list):
            continue

        if len(repaired_scenes) != scene_count:
            print(
                f"Gemini {len(repaired_scenes)} sahne üretti; "
                f"{scene_count} sahne gerekiyordu."
            )
            continue

        valid = True

        for index, scene in enumerate(repaired_scenes, 1):
            if not isinstance(scene, dict):
                valid = False
                break

            if not str(scene.get("narration", "")).strip():
                valid = False
                break

            if not str(scene.get("image_query", "")).strip():
                valid = False
                break

            scene.setdefault("video_query", scene["image_query"])
            scene.setdefault("camera", "push-in")

        if not valid:
            continue

        repaired_count = _story_word_count(repaired)

        print(
            f"Yeni senaryo: {repaired_count} kelime, "
            f"{len(repaired_scenes)} sahne."
        )

        if 75 <= repaired_count <= 95:
            return repaired

        candidate = repaired

    raise RuntimeError(
        "Gemini üç denemede de 5-6 sahne ve 75-95 kelime "
        "şartlarını birlikte sağlayamadı. Güvenli olmayan "
        "senaryo kabul edilmedi."
    )


def _prepare_rewrite_candidate(candidate, verified_sources):
    if not isinstance(candidate, dict):
        raise RuntimeError("Gemini geÃ§erli bir senaryo nesnesi dÃ¶ndÃ¼rmedi.")
    scenes = candidate.get("scenes")
    if not isinstance(scenes, list) or not MIN_SCENES <= len(scenes) <= MAX_SCENES:
        raise RuntimeError(f"Gemini {MIN_SCENES}-{MAX_SCENES} arasÄ± sahne Ã¼retmedi.")
    for index, scene in enumerate(scenes, 1):
        if not isinstance(scene, dict) or not str(scene.get("narration", "")).strip() or not str(scene.get("image_query", "")).strip():
            raise RuntimeError(f"{index}. sahnede anlatÄ±m veya image_query eksik.")
        scene.setdefault("video_query", scene["image_query"])
        scene.setdefault("camera", "push-in")
    word_count = _story_word_count(candidate)
    if not 75 <= word_count <= 95:
        raise RuntimeError(f"DÃ¼zeltilmiÅ senaryo {word_count} kelime; 75-95 kelime gerekiyor.")
    # Never accept model-invented source URLs in a rewritten script.
    candidate["sources"] = [{"title": source["title"], "url": source["url"]} for source in verified_sources]
    return candidate


def _verify_rewrite_candidate(candidate, fetched, gemini_json):
    revised_claims = _extract_claims(candidate, gemini_json)
    revised_assessments = _evaluate_claims(
        revised_claims, fetched, gemini_json
    )
    revised_report = _claim_results(
        revised_claims, fetched, revised_assessments
    )

    _score_sources(fetched, revised_assessments)

    failed = [
        claim for claim in revised_report
        if not claim.get("passed")
    ]

    if failed:
        raise RuntimeError(
            f"Yeniden yazılan senaryoda {len(failed)} "
            "doğrulanmamış iddia kaldı."
        )

    return revised_claims, revised_assessments, revised_report


def research_and_verify(story, gemini_json, session=None, mailto="", europeana_key=""):
    """Discover sources, retrieve evidence, map claims, then rewrite/rebuild with re-verification."""
    session = session or requests.Session()
    original_gemini_json = gemini_json

    def gemini_json(prompt):
        return original_gemini_json(_fix_mojibake(prompt))
    queries = _search_queries(story)
    print("AraÅtÄ±rma: kaynak keÅfi (OpenAlex, Crossref, Internet Archive)...")
    candidates = []
    for item in story.get("sources", []) or []:
        if isinstance(item, str):
            item = {"title": item, "url": item}
        if isinstance(item, dict):
            url = _clean_url(item.get("url"))
            if url:
                candidates.append({"title": str(item.get("title") or url), "url": url, "provider": "Gemini"})
    candidates.extend(discover_academic_sources(queries, session, mailto))
    candidates.extend(discover_internet_archive_sources(queries, session))
    candidates.extend(discover_europeana_sources(queries, session, europeana_key))
    before_filter = len(candidates)
    relevant_candidate_count = len(candidates)
          # Başlık filtresi bilerek yumuşatıldı.
    # Başlıkta yemek adı geçmese bile sayfanın metni değerli olabilir.
    candidates = _diverse_candidates(candidates, MAX_CANDIDATES)
    candidate_count = len(candidates)

    print(
        f"Kaynak adayları: {candidate_count}. "
        f"Gemini öncesi sayfa inceleme sınırı: {MAX_PAGES_TO_SCREEN}."
    )

    fetched_pool = []
    seen_domains = set()

    for item in candidates:
        if len(fetched_pool) >= MAX_PAGES_TO_SCREEN:
            break

        try:
            final_url, page_text = fetch_page_text(
                item["url"],
                session
            )

            final_domain = _registrable_domain(final_url)

            if not final_domain or final_domain in seen_domains:
                print(
                    f"Aynı yayıncı veya alan adı; aday atlandı: "
                    f"{final_domain}"
                )
                continue

            seen_domains.add(final_domain)

            entry = {
                **item,
                "url": final_url,
                "text": page_text,
                "id": f"P{len(fetched_pool) + 1}",
            }

            entry["base_score"] = _source_base_score(
                entry,
                page_text
            )

            fetched_pool.append(entry)

            print(
                f"Sayfa incelendi "
                f"({len(fetched_pool)}/{MAX_PAGES_TO_SCREEN}): "
                f"{entry['title'][:90]}"
            )

        except Exception as exc:
            print(
                f"Kaynak metni alınamadı: "
                f"{item.get('url', '')} ({exc})"
            )

        time.sleep(0.2)

    print(
        f"Gemini kaynak elemesine gönderilecek sayfa: "
        f"{len(fetched_pool)}"
    )

    # İkinci eleme: Gemini gerçek sayfa metnini değerlendirir.
    screened_sources = _gemini_screen_sources(
        fetched_pool,
        story,
        gemini_json
    )
        relevant_candidate_count = len(screened_sources)

    # En yüksek puanlı, birbirinden bağımsız en fazla 10 kaynağı tut.
    fetched = screened_sources[:MAX_VERIFIED_SOURCES]

    for index, source in enumerate(fetched, 1):
        source["id"] = f"S{index}"

    print(
        f"Gemini kaynak elemesi tamamlandı: "
        f"{len(screened_sources)} kaynak geçti; "
        f"{len(fetched)} kaynak doğrulama aşamasına alındı."
    )

    if len(fetched) < MIN_VERIFIED_SOURCES:
        raise RuntimeError(
            f"Ä°Ã§eriÄi incelenebilen ilgili kaynak sayÄ±sÄ± yetersiz: {len(fetched)}; "
            f"en az {MIN_VERIFIED_SOURCES} kaynak gerekiyor."
        )
    print(f"Kaynak incelemesi tamamlandÄ±: {len(fetched)}/{MAX_VERIFIED_SOURCES} kaynak.")

    claims = _extract_claims(story, gemini_json)
    assessments = _evaluate_claims(claims, fetched, gemini_json)
    claim_report = _claim_results(claims, fetched, assessments)
    _score_sources(fetched, assessments)

    removed_claims = []
    rewrite_method = "not_needed"
    rewrite_attempt_errors = []

    if any(not c["passed"] for c in claim_report):
        print("Desteklenmeyen/Ã§eliÅkili iddialar iÃ§in kaynak metinlerine dayalÄ± senaryo dÃ¼zeltmesi deneniyor...")
        original_story = json.loads(json.dumps(story, ensure_ascii=False))
        evidence_sources = [{
            "id": source["id"],
            "title": source["title"],
            "url": source["url"],
            "text": source["text"][:4200],
        } for source in fetched]
        rewrite_prompt = f"""Sen tarih araÅtÄ±rmasÄ± editÃ¶rÃ¼sÃ¼n. AÅaÄÄ±daki senaryoyu yalnÄ±zca verilen kaynak metinlerine dayanarak yeniden dÃ¼zenle.
Her sahnedeki her tarihsel olgu, en az bir kaynak metninde aÃ§Ä±kÃ§a bulunmalÄ±. Kaynaklarda olmayan tarih, kiÅi, yer, sayÄ±, kÃ¶ken iddiasÄ±, alÄ±ntÄ± veya olay ekleme. KaynaklarÄ±n desteklemediÄi iddiayÄ± tamamen Ã§Ä±kar; daha temkinli yazmak iÃ§in bile kaynakta bulunmayan bilgi ekleme.
Tam 5 veya 6 sahne Ã¼ret. Toplam anlatÄ±m 75-95 TÃ¼rkÃ§e kelime olmalÄ±. 5 sahnede her anlatÄ±m 15-18, 6 sahnede 13-15 kelime hedeflesin. Her sahne kÄ±sa ve tek ana olguya odaklÄ± olsun. Her sahnede narration, video_query, image_query ve camera alanlarÄ± zorunlu. image_query ve video_query somut Ä°ngilizce gÃ¶rsel arama ifadeleri olsun. YalnÄ±zca JSON dÃ¶ndÃ¼r: title, description, scenes. Kaynak URL'si Ã¼retme.
DOÄRULAMA RAPORU:
{json.dumps(claim_report, ensure_ascii=False)}
GERÃEK KAYNAK METÄ°NLERÄ°:
{json.dumps(evidence_sources, ensure_ascii=False)}
MEVCUT SENARYO:
{json.dumps(original_story, ensure_ascii=False)}"""

        accepted = False
        try:
            candidate = gemini_json(rewrite_prompt)
            candidate = _repair_candidate_length(candidate, evidence_sources, gemini_json)
            candidate = _prepare_rewrite_candidate(candidate, fetched)
            candidate["title"] = original_story.get("title", candidate.get("title", ""))
            revised_claims, revised_assessments, revised_report = _verify_rewrite_candidate(candidate, fetched, gemini_json)
            story = candidate
            claims, assessments, claim_report = revised_claims, revised_assessments, revised_report
            rewrite_method = "evidence_based_rewrite_and_reverified"
            accepted = True
            print("Kaynak metinlerine dayalÄ± senaryo dÃ¼zeltmesi doÄrulamadan geÃ§ti.")
        except Exception as exc:
            rewrite_attempt_errors.append(f"Kaynak temelli dÃ¼zeltme: {exc}")
            print(f"Kaynak temelli senaryo dÃ¼zeltmesi kabul edilmedi: {exc}")

        # A second, bounded rebuild is attempted only if the first rewrite failed.
        # It starts from evidence rather than trying to patch unsupported sentences.
        if not accepted:
            print("DoÄrulanmÄ±Å kaynaklardan yeni 5-6 sahnelik senaryo oluÅturma deneniyor...")
            rebuild_prompt = f"""SÄ±fÄ±rdan kÄ±sa bir TÃ¼rkÃ§e tarih videosu senaryosu oluÅtur. YalnÄ±zca aÅaÄÄ±daki kaynak metinlerinde aÃ§Ä±kÃ§a yazan bilgileri kullan. Kaynaklarda olmayan hiÃ§bir tarih, kiÅi, yer, sayÄ±, olay, kÃ¶ken veya nedensellik iddiasÄ± ekleme. Kaynaklar 5-6 ayrÄ± sahne iÃ§in yeterli olgu saÄlamÄ±yorsa tahmin yÃ¼rÃ¼tme; mevcut kanÄ±tla sÄ±nÄ±rlÄ± kal ve desteklenmeyen iddia Ã¼retme.
Tam 5 veya 6 sahne, toplam 75-95 TÃ¼rkÃ§e kelime. 5 sahnede sahne baÅÄ±na 15-18, 6 sahnede 13-15 kelime hedefle. Her sahnede yalnÄ±zca bir ana olgu olsun ve her olgu kaynak metninde doÄrudan bulunabilsin. Her sahne narration, video_query, image_query, camera alanlarÄ±nÄ± iÃ§ersin. YalnÄ±zca JSON: title, description, scenes. Kaynak URL'si uydurma.
KONU: {story.get('title', '')}
Ä°LK SENARYODAKÄ° BAÅARISIZ Ä°DDÄ°ALAR:
{json.dumps([c for c in claim_report if not c.get('passed')], ensure_ascii=False)}
KAYNAK METÄ°NLERÄ°:
{json.dumps(evidence_sources, ensure_ascii=False)}"""
            try:
                candidate = gemini_json(rebuild_prompt)
                candidate = _repair_candidate_length(candidate, evidence_sources, gemini_json)
                candidate = _prepare_rewrite_candidate(candidate, fetched)
                candidate["title"] = original_story.get("title", candidate.get("title", ""))
                revised_claims, revised_assessments, revised_report = _verify_rewrite_candidate(candidate, fetched, gemini_json)
                story = candidate
                claims, assessments, claim_report = revised_claims, revised_assessments, revised_report
                rewrite_method = "evidence_rebuild_and_reverified"
                accepted = True
                print("Kaynaklardan yeniden oluÅturulan senaryo doÄrulamadan geÃ§ti.")
            except Exception as exc:
                rewrite_attempt_errors.append(f"Kaynaklardan yeniden oluÅturma: {exc}")
                print(f"Kaynaklardan yeniden oluÅturulan senaryo kabul edilmedi: {exc}")

                
    if not accepted:
        details = " | ".join(rewrite_attempt_errors[-4:])

        raise RuntimeError(
            "Kaynaklara dayalı senaryo yeniden oluşturulamadı. "
            "Doğrulanmamış iddialar içeren cümleler silinerek "
            "eksik veya hatalı bir video üretilmeyecek. "
            f"Deneme sonuçları: {details}"
        )


    final_word_count = _story_word_count(story)
    if not MIN_SCENES <= len(story.get("scenes", [])) <= MAX_SCENES:
        raise RuntimeError(f"Son kontrolde sahne sayÄ±sÄ± {len(story.get('scenes', []))}; {MIN_SCENES}-{MAX_SCENES} gerekiyor.")
    if not 75 <= final_word_count <= 95:
        raise RuntimeError(f"Son kontrolde anlatÄ±m {final_word_count} kelime; 75-95 kelime gerekiyor. DoÄrulanmamÄ±Å iÃ§erik eklenmedi.")

    verified = [{
        "title": s["title"], "url": s["url"], "score": s["score"],
        "provider": s.get("provider", ""), "support_count": s["support_count"],
        "contradiction_count": s["contradiction_count"],
        "primary_source_signal": s["primary_source_signal"],
        "score_breakdown": s["score_breakdown"],
    } for s in fetched]
    verified.sort(key=lambda x: x["score"], reverse=True)
    passed_claims = sum(1 for claim in claim_report if claim.get("passed"))
    report = {
        "summary": {
            "search_queries": queries,
            "candidates_found": before_filter,
            "candidates_relevant": relevant_candidate_count,
            "candidate_limit": MAX_CANDIDATES,
            "candidates_selected": candidate_count,
            "source_limit": MAX_VERIFIED_SOURCES,
            "sources_read": len(fetched),
            "unique_source_domains": len({_registrable_domain(s["url"]) for s in fetched}),
            "source_providers": {provider: sum(1 for source in fetched if source.get("provider", "") == provider)
                                 for provider in sorted({source.get("provider", "") for source in fetched})},
            "claims_total": len(claim_report),
            "claims_passed": passed_claims,
            "claims_not_passed": len(claim_report) - passed_claims,
            "scenes_final": len(story.get("scenes", [])),
            "narration_word_count": final_word_count,
                "base_score": s.get("base_score", 0),
        "gemini_relevance": s.get("gemini_relevance", 0),
        "gemini_reliability": s.get("gemini_reliability", 0),
        "screen_score": s.get("screen_score", 0),
        "gemini_quote": s.get("gemini_quote", ""),
        "gemini_reason": s.get("gemini_reason", ""),
        },
        
        "method": "Topic-specific multi-query discovery; food-topic plus historical-context filtering; OpenAlex rate-limit circuit-breaker; HTML/text-PDF extraction; up to six independent publisher domains; exact-quote-checked claim/source assessment; evidence-based rewrite/rebuild with full re-verification",
        "score_note": "0-100 heuristic: institutional reputation 25, direct claim support 30, primary-source signal 20, author/publication metadata 10, independent corroboration 15; counter-evidence is penalized. Not a scientific truth probability.",
        "threshold": "High-importance claims require two independent supporting domains; medium/low claims require one. Every claim also requires at least one institutional/academic domain and no verified counter-evidence.",
        "claims": claim_report,
        "rewrite_method": rewrite_method,
        "rewrite_attempt_errors": rewrite_attempt_errors,
        "removed_unsupported_claims": removed_claims,
        "sources": verified,
        "limitations": [
            "Google Scholar is not scraped. Search-engine results are not treated as evidence.",
            "OpenAlex is skipped for the remainder of a run after HTTP 429; Crossref and other providers continue.",
            "Readable HTML and text-based PDF pages are evaluated; scanned PDFs without selectable text and paywalled full text may be excluded.",
            "Exact quotation matching reduces unsupported evidence but does not replace expert review.",
        ],
    }
    return story, verified, report
