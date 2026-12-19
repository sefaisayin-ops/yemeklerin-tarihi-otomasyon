#!/usr/bin/env python3
"""Yemeklerin Tarihi - bounded historical research and claim verification.

Discovery: Gemini candidate URLs, OpenAlex, Crossref, Internet Archive, and
optional Europeana. Search-engine/Google Scholar scraping is intentionally not used.
"""
from __future__ import annotations

import json
import re
import time
from html.parser import HTMLParser
from urllib.parse import quote, urlparse

import requests

OPENALEX = "https://api.openalex.org/works"
CROSSREF = "https://api.crossref.org/works"
INTERNET_ARCHIVE = "https://archive.org/advancedsearch.php"
EUROPEANA = "https://api.europeana.eu/record/v2/search.json"
TIMEOUT = (12, 35)
MAX_PAGE_BYTES = 1_500_000
MAX_PAGE_CHARS = 10_000
MAX_CANDIDATES = 24
MAX_SEARCH_QUERIES = 3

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
    # Common multi-label public suffixes; avoids treating every UK university as one publisher.
    if ".".join(parts[-2:]) in {"co.uk", "org.uk", "ac.uk", "gov.uk", "com.au", "edu.au", "co.nz", "com.br", "co.jp"}:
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
    response = session.get(url, params=params, timeout=TIMEOUT, headers=headers or {"Accept": "application/json"})
    response.raise_for_status()
    return response.json()


def _search_queries(story):
    title = str(story.get("title", "")).strip()
    narration = " ".join(str(s.get("narration", "")) for s in story.get("scenes", []))
    # Keep queries focused: title plus a short narration context, no invented topic.
    words = re.findall(r"[\wÃ§ÄÄ±Ã¶ÅÃ¼ÃÄÄ°ÃÅÃ'-]+", narration, flags=re.UNICODE)
    context = " ".join(words[:12])
    queries = [title, f"{title} {context}".strip()]
    result, seen = [], set()
    for query in queries:
        query = re.sub(r"\s+", " ", query).strip()
        if query and query.lower() not in seen:
            seen.add(query.lower())
            result.append(query)
    return result[:MAX_SEARCH_QUERIES]


def discover_academic_sources(topic, session=None, mailto=""):
    """Discover source candidates using public bibliographic APIs."""
    session = session or requests.Session()
    found = []
    ua = f"YemeklerinTarihiResearch/2.0 (mailto:{mailto})" if mailto else "YemeklerinTarihiResearch/2.0"
    headers = {"User-Agent": ua, "Accept": "application/json"}
    for query in (topic if isinstance(topic, list) else [topic]):
        if not query:
            continue
        try:
            data = _request_json(session, OPENALEX, {
                "search": query, "per-page": 8,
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
        try:
            data = _request_json(session, CROSSREF, {
                "query.bibliographic": query, "rows": 8,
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
    return _unique_candidates(found)


def discover_internet_archive_sources(topic, session=None):
    session = session or requests.Session()
    found = []
    for query in (topic if isinstance(topic, list) else [topic]):
        try:
            data = _request_json(session, INTERNET_ARCHIVE, {
                "q": f"({query}) AND mediatype:(texts)", "fl[]": ["identifier", "title", "year", "creator", "mediatype"],
                "rows": 6, "page": 1, "output": "json",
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
            data = _request_json(session, EUROPEANA, {"wskey": api_key, "query": query, "rows": 6, "profile": "rich"})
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
    """Fetch a bounded amount of HTML text; reject PDFs/non-HTML instead of misreading them."""
    session = session or requests.Session()
    response = session.get(url, timeout=TIMEOUT, allow_redirects=True, stream=True, headers={
        "User-Agent": "Mozilla/5.0 (compatible; YemeklerinTarihiResearch/2.0)",
        "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5",
    })
    try:
        response.raise_for_status()
        final_url = _clean_url(response.url)
        if not final_url:
            raise ValueError("Kaynak HTTPS dÄ±ÅÄ±na yÃ¶nlendirildi veya gÃ¼venli URL deÄil")
        ctype = response.headers.get("Content-Type", "").lower()
        if "text/html" not in ctype and "xhtml" not in ctype:
            raise ValueError(f"HTML olmayan kaynak: {ctype or 'content-type yok'}")
        chunks, total = [], 0
        for chunk in response.iter_content(65536):
            if not chunk:
                continue
            total += len(chunk)
            if total > MAX_PAGE_BYTES:
                break
            chunks.append(chunk)
        raw = b"".join(chunks)
        encoding = response.encoding or "utf-8"
        html = raw.decode(encoding, errors="replace")
        parser = TextExtractor()
        parser.feed(html)
        text = re.sub(r"\s+", " ", " ".join(parser.parts)).strip()
        if len(text) < 400:
            raise ValueError("Sayfadan yeterli okunabilir metin alÄ±namadÄ±")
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


def _extract_claims(story, gemini_json):
    narration = "\n".join(str(s.get("narration", "")) for s in story.get("scenes", []))
    prompt = f"""AÅaÄÄ±daki TÃ¼rkÃ§e yemek tarihi anlatÄ±mÄ±ndaki somut, tarihsel olarak sÄ±nanabilir iddialarÄ± Ã§Ä±kar. Birden fazla ayrÄ± olgu varsa ayrÄ± iddia yap. Yorum ve retorik sorularÄ± iddia sayma. En fazla 8 iddia. Ä°ddialarÄ± senaryodaki anlamÄ± deÄiÅtirmeden yaz. JSON: {{\"claims\":[{{\"id\":\"C1\",\"claim\":\"...\",\"importance\":\"high|medium|low\"}}]}}
ANLATIM:\n{narration}"""
    result = gemini_json(prompt)
    claims = result.get("claims", []) if isinstance(result, dict) else []
    cleaned = []
    for item in claims[:8]:
        if not isinstance(item, dict):
            continue
        claim = str(item.get("claim", "")).strip()
        if claim:
            cleaned.append({"id": f"C{len(cleaned)+1}", "claim": claim, "importance": item.get("importance", "medium")})
    if not cleaned:
        raise RuntimeError("Senaryodan doÄrulanabilir tarihÃ® iddia Ã§Ä±karÄ±lamadÄ±.")
    return cleaned


def _evaluate_claims(claims, sources, gemini_json):
    # Keep each source excerpt bounded to control prompt size.
    compact_sources = [{"id": s["id"], "title": s["title"], "url": s["url"], "publisher": s.get("publisher", ""), "text": s["text"][:3500]} for s in sources]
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
        # Two independent domains, at least one institutional source, and no verified contradiction.
        required_sources = 3 if claim.get("importance") == "high" else 2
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



def _claim_word_set(value):
    """Tokenize Turkish/English claim text for conservative scene matching."""
    words = re.findall(r"[a-zA-ZÃ-Å¾0-9]+", str(value or "").casefold())
    stop = {
        "ve", "veya", "ile", "bir", "bu", "Åu", "o", "da", "de", "ki",
        "iÃ§in", "olarak", "ise", "olan", "oldu", "olmuÅtur", "the", "a",
        "an", "of", "in", "on", "to", "from", "was", "were", "is", "are",
    }
    return {w for w in words if len(w) > 2 and w not in stop}


def _local_remove_unsupported_claims(story, claim_report):
    """Remove narration sentences tied to failed claims; never invent replacement facts."""
    revised = json.loads(json.dumps(story, ensure_ascii=False))
    failed = [c for c in claim_report if not c.get("passed")]
    if not failed:
        return revised, []

    scenes = revised.get("scenes")
    if not isinstance(scenes, list):
        raise RuntimeError("Yerel gÃ¼venli dÃ¼zeltme: sahne listesi bulunamadÄ±.")

    sentence_rows = []
    for scene_index, scene in enumerate(scenes):
        narration = str(scene.get("narration", "") or "").strip()
        # Keep sentence boundaries; each candidate is removed whole, never paraphrased.
        sentences = [x.strip() for x in re.split(r"(?<=[.!?])\s+", narration) if x.strip()]
        for sentence_index, sentence in enumerate(sentences):
            sentence_rows.append((scene_index, sentence_index, sentence, _claim_word_set(sentence)))

    remove_map = {}
    removed_claims = []
    for claim in failed:
        claim_words = _claim_word_set(claim.get("claim", ""))
        if len(claim_words) < 2:
            raise RuntimeError(
                "Yerel gÃ¼venli dÃ¼zeltme iddiayÄ± gÃ¼venilir biÃ§imde eÅleÅtiremedi; video durduruldu."
            )
        best = None
        for scene_index, sentence_index, sentence, sentence_words in sentence_rows:
            if not sentence_words:
                continue
            coverage = len(claim_words & sentence_words) / len(claim_words)
            # Exact/near-exact wording or strong token coverage is required.
            if best is None or coverage > best[0]:
                best = (coverage, scene_index, sentence_index, sentence)
        if best is None or best[0] < 0.45:
            raise RuntimeError(
                "Yerel gÃ¼venli dÃ¼zeltme desteklenmeyen iddiayÄ± anlatÄ±mdan gÃ¼venle ayÄ±ramadÄ±; "
                "doÄrulanmamÄ±Å iÃ§erik yayÄ±mlanmamasÄ± iÃ§in video durduruldu."
            )
        _, scene_index, sentence_index, sentence = best
        remove_map.setdefault(scene_index, set()).add(sentence_index)
        removed_claims.append({
            "claim": claim.get("claim", ""),
            "removed_sentence": sentence,
            "reason": "Gemini dÃ¼zeltmesi kullanÄ±lamadÄ±ÄÄ± iÃ§in desteklenmeyen iddiayÄ± iÃ§eren cÃ¼mle Ã§Ä±karÄ±ldÄ±.",
        })

    kept_scenes = []
    for scene_index, scene in enumerate(scenes):
        narration = str(scene.get("narration", "") or "").strip()
        sentences = [x.strip() for x in re.split(r"(?<=[.!?])\s+", narration) if x.strip()]
        removed_indices = remove_map.get(scene_index, set())
        kept = [sentence for idx, sentence in enumerate(sentences) if idx not in removed_indices]
        new_narration = " ".join(kept).strip()
        if new_narration:
            scene["narration"] = new_narration
            scene.setdefault("video_query", scene.get("image_query", ""))
            scene.setdefault("camera", "push-in")
            kept_scenes.append(scene)

    if not 5 <= len(kept_scenes) <= 9:
        raise RuntimeError(
            f"GÃ¼venli yerel dÃ¼zeltme sonrasÄ±nda {len(kept_scenes)} sahne kaldÄ±; "
            "en az 5 sahne gerektiÄinden video durduruldu."
        )
    revised["scenes"] = kept_scenes
    return revised, removed_claims

def research_and_verify(story, gemini_json, session=None, mailto="", europeana_key=""):
    """Discover sources, retrieve evidence, map claims, score, and boundedly rewrite once."""
    session = session or requests.Session()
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
    candidates = _diverse_candidates(candidates, MAX_CANDIDATES)

    fetched = []
    for item in candidates:
        try:
            final_url, text = fetch_page_text(item["url"], session)
            # Redirect duplicates are removed after resolving final URLs.
            if any(_registrable_domain(x["url"]) == _registrable_domain(final_url) and x["url"] == final_url for x in fetched):
                continue
            entry = {**item, "url": final_url, "text": text, "id": f"S{len(fetched)+1}"}
            entry["base_score"] = _source_base_score(entry, text)
            fetched.append(entry)
            print(f"Kaynak metni alÄ±ndÄ± ({len(fetched)}): {entry['title'][:90]}")
        except Exception as exc:
            print(f"Kaynak metni alÄ±namadÄ±: {item['url']} ({exc})")
        time.sleep(0.2)

    if len(fetched) < 2:
        raise RuntimeError(f"Ä°Ã§eriÄi incelenebilen kaynak sayÄ±sÄ± yetersiz: {len(fetched)}. AraÅtÄ±rma eÅiÄi geÃ§ilemedi.")

    claims = _extract_claims(story, gemini_json)
    assessments = _evaluate_claims(claims, fetched, gemini_json)
    claim_report = _claim_results(claims, fetched, assessments)
    _score_sources(fetched, assessments)

    removed_claims = []
    rewrite_method = "not_needed"

    if any(not c["passed"] for c in claim_report):
        print("Desteklenmeyen/Ã§eliÅkili iddialar iÃ§in senaryo dÃ¼zeltmesi deneniyor...")
        rewrite_prompt = f"""Senaryoyu aÅaÄÄ±daki doÄrulama raporuna gÃ¶re dÃ¼zelt. YalnÄ±zca kaynak alÄ±ntÄ±larÄ±yla desteklenen olgularÄ± koru. passed=false olan iddialarÄ±, rapordaki kanÄ±tlarÄ±n desteklediÄi daha temkinli ifadeye Ã§evir veya tamamen Ã§Ä±kar. Yeni tarih, kiÅi, sayÄ±, alÄ±ntÄ± ya da olay ekleme. passed=true olan iddialarÄ± koru. 6-8 sahne ve toplam 75-95 TÃ¼rkÃ§e kelime hedefle. Kaynak listesini aÅaÄÄ±daki incelenmiÅ kaynaklarla sÄ±nÄ±rla. Her sahne narration,video_query,image_query,camera alanlarÄ±nÄ± iÃ§ersin. YalnÄ±zca JSON: title,description,scenes,sources.
RAPOR:\n{json.dumps(claim_report, ensure_ascii=False)}
Ä°NCELENMÄ°Å KAYNAKLAR:\n{json.dumps([{k:s.get(k) for k in ('title','url','score')} for s in fetched], ensure_ascii=False)}
MEVCUT SENARYO:\n{json.dumps(story, ensure_ascii=False)}"""

        original_story = json.loads(json.dumps(story, ensure_ascii=False))
        revised = None
        rewrite_error = None
        try:
            candidate = gemini_json(rewrite_prompt)
            candidate_scenes = candidate.get("scenes") if isinstance(candidate, dict) else None
            if isinstance(candidate_scenes, list) and 5 <= len(candidate_scenes) <= 9:
                valid = True
                for scene in candidate_scenes:
                    if not isinstance(scene, dict) or not scene.get("narration") or not scene.get("image_query"):
                        valid = False
                        break
                    scene.setdefault("video_query", scene["image_query"])
                    scene.setdefault("camera", "push-in")
                if valid:
                    revised = candidate
                else:
                    rewrite_error = "Gemini dÃ¼zeltmesinde zorunlu sahne alanlarÄ± eksik."
            else:
                rewrite_error = "Gemini dÃ¼zeltmesinde 5-9 arasÄ± geÃ§erli scenes listesi yok."
        except Exception as exc:
            rewrite_error = str(exc)
            print(f"Gemini ile dÃ¼zeltme yapÄ±lamadÄ±: {exc}")

        if revised is not None:
            # Keep the second verification pass. If quota blocks it, revert to
            # the original and use the deterministic removal fallback below.
            try:
                revised_claims = _extract_claims(revised, gemini_json)
                revised_assessments = _evaluate_claims(revised_claims, fetched, gemini_json)
                revised_report = _claim_results(revised_claims, fetched, revised_assessments)
                _score_sources(fetched, revised_assessments)
                if any(not c["passed"] for c in revised_report):
                    raise RuntimeError("Gemini dÃ¼zeltmesinden sonra da desteklenmeyen iddialar kaldÄ±.")
                story = revised
                claims = revised_claims
                assessments = revised_assessments
                claim_report = revised_report
                rewrite_method = "gemini_rewrite_and_reverified"
            except Exception as exc:
                rewrite_error = f"Gemini dÃ¼zeltmesi yeniden doÄrulanamadÄ±: {exc}"
                print(rewrite_error)
                revised = None

        if revised is None:
            print("GÃ¼venli yerel dÃ¼zeltme: doÄrulanmamÄ±Å iddialarÄ± iÃ§eren cÃ¼mleler Ã§Ä±karÄ±lÄ±yor...")
            story, removed_claims = _local_remove_unsupported_claims(original_story, claim_report)
            rewrite_method = "local_removal_no_new_facts"
            for item in claim_report:
                if not item.get("passed"):
                    item["removed_from_script"] = True
            if rewrite_error:
                print(f"Yerel dÃ¼zeltmeye geÃ§iÅ nedeni: {rewrite_error}")

    verified = [{
        "title": s["title"], "url": s["url"], "score": s["score"],
        "provider": s.get("provider", ""), "support_count": s["support_count"],
        "contradiction_count": s["contradiction_count"],
        "primary_source_signal": s["primary_source_signal"],
        "score_breakdown": s["score_breakdown"],
    } for s in fetched]
    verified.sort(key=lambda x: x["score"], reverse=True)
    report = {
        "method": "Gemini source candidates + OpenAlex + Crossref + Internet Archive + optional Europeana; fetched page-text; exact-quote-checked claim/source assessment",
        "score_note": "0-100 heuristic: institutional reputation 25, direct claim support 30, primary-source signal 20, author/publication metadata 10, independent corroboration 15; counter-evidence is penalized. Not a scientific truth probability.",
        "threshold": "High-importance claims require three independent supporting domains; other claims require two. Every claim also requires at least one institutional/academic domain and no verified counter-evidence.",
        "claims": claim_report,
        "rewrite_method": rewrite_method,
        "removed_unsupported_claims": removed_claims,
        "sources": verified,
        "limitations": [
            "Google Scholar is not scraped. Search-engine results are not treated as evidence.",
            "Only readable HTML pages are evaluated; PDF-only pages and paywalled full text may be excluded.",
            "Exact quotation matching reduces unsupported evidence but does not replace expert review.",
        ],
    }
    return story, verified, report
