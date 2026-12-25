#!/usr/bin/env python3
# Yemeklerin Tarihi - video üretim otomasyonu
# YouTube OAuth/yükleme kodu içermez. Hikâye kalıcı olarak kaydedilmez.

import asyncio
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

import requests
import edge_tts
from research import research_story

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "output"
WORK = ROOT / "work"
CACHE_DIR = ROOT / "api_cache"
for folder in (OUT, WORK, CACHE_DIR):
    folder.mkdir(parents=True, exist_ok=True)

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-flash-lite-latest").strip()
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
GEMINI_RETRY_DELAYS = [3, 10, 25]
VOICE = os.getenv("TTS_VOICE", "tr-TR-AhmetNeural")
WIKIMEDIA_API = "https://commons.wikimedia.org/w/api.php"
USER_AGENT = "YemeklerinTarihiVideoBot/2.0 (educational video project)"
HEADERS = {"User-Agent": USER_AGENT}
WIDTH, HEIGHT, FPS = 1080, 1920, 30
MIN_SECONDS, MAX_SECONDS = 30, 55
MAX_CLIP_BYTES = 120 * 1024 * 1024
PEXELS_API_KEY = os.getenv("PEXELS_API_KEY", "").strip()
PIXABAY_API_KEY = os.getenv("PIXABAY_API_KEY", "").strip()
SESSION = requests.Session()
SESSION.headers.update(HEADERS)


def run(cmd):
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if p.returncode:
        raise RuntimeError("Komut başarısız:\n" + " ".join(map(str, cmd)) + "\n" + p.stderr[-3500:])
    return p.stdout.strip()


def check_tools():
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            raise RuntimeError(f"{tool} bulunamadı. GitHub Actions workflow dosyasında kurulmalı.")
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY tanımlı değil.")


# ---------------- Gemini ----------------
def list_available_models():
    models, token = [], None
    try:
        for _ in range(5):
            params = {"key": GEMINI_API_KEY}
            if token:
                params["pageToken"] = token
            response = SESSION.get(f"{GEMINI_API_BASE}/models", params=params, timeout=25)
            response.raise_for_status()
            data = response.json()
            for item in data.get("models", []):
                name = item.get("name", "")
                methods = item.get("supportedGenerationMethods", [])
                if name.startswith("models/") and "generateContent" in methods:
                    if not any(x in name.lower() for x in ("embedding", "aqa", "tts")):
                        models.append(name.removeprefix("models/"))
            token = data.get("nextPageToken")
            if not token:
                break
    except Exception as exc:
        print(f"Gemini model listesi alınamadı; tanımlı model denenecek: {exc}")
    return list(dict.fromkeys(models))


def get_model_candidates():
    preferred = os.getenv("GEMINI_MODEL", GEMINI_MODEL).strip()
    extras = [x.strip() for x in os.getenv("GEMINI_FALLBACK_MODELS", "").split(",") if x.strip()]
    # API listesindeki modeller sadece yedek adaydır; generateContent yeteneği kontrol edilir.
    available = [m for m in list_available_models() if "flash" in m.lower()][:5]
    return list(dict.fromkeys(([preferred] if preferred else []) + extras + available))


def extract_json(value):
    value = str(value or "").strip()
    value = re.sub(r"^```(?:json)?\s*", "", value, flags=re.I)
    value = re.sub(r"\s*```$", "", value)
    try:
        result = json.loads(value)
        if isinstance(result, dict):
            return result
    except json.JSONDecodeError:
        pass
    start, end = value.find("{"), value.rfind("}")
    if start >= 0 and end > start:
        result = json.loads(value[start:end + 1])
        if isinstance(result, dict):
            return result
    raise ValueError("Gemini geçerli JSON üretmedi.")


def gemini_json(prompt):
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY bulunamadı.")
    models = get_model_candidates()
    if not models:
        raise RuntimeError("Gemini API erişilebilir model döndürmedi.")
    errors = []
    for mi, model in enumerate(models, 1):
        print(f"Gemini modeli deneniyor ({mi}/{len(models)}): {model}")
        url = f"{GEMINI_API_BASE}/models/{model}:generateContent"
        payload = {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"temperature": 0.55, "responseMimeType": "application/json"}}
        for attempt, delay in enumerate(GEMINI_RETRY_DELAYS, 1):
            try:
                response = SESSION.post(url, params={"key": GEMINI_API_KEY}, json=payload, timeout=(20, 150))
                if response.status_code in (401, 403):
                    raise RuntimeError(f"Gemini kimlik/erişim hatası {response.status_code}: {response.text[:500]}")
                if response.status_code == 400:
                    raise RuntimeError(f"Gemini istek hatası 400: {response.text[:700]}")
                if response.status_code == 404:
                    raise LookupError(f"Model bulunamadı veya kullanılamıyor: {model}")
                if response.status_code == 429 or response.status_code >= 500:
                    raise requests.exceptions.HTTPError(f"HTTP {response.status_code}: {response.text[:400]}")
                response.raise_for_status()
                data = response.json()
                candidates = data.get("candidates", [])
                if not candidates:
                    raise ValueError("Gemini boş cevap döndürdü; safety/finishReason kontrol edilmeli.")
                parts = candidates[0].get("content", {}).get("parts", [])
                answer = "".join(p.get("text", "") for p in parts if p.get("text"))
                result = extract_json(answer)
                print(f"Gemini başarılı: {model}")
                return result
            except LookupError as exc:
                errors.append(f"{model}: {exc}")
                print(exc)
                break
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError, requests.exceptions.HTTPError) as exc:
                errors.append(f"{model}: {exc}")
                print(f"Geçici hata {attempt}/{len(GEMINI_RETRY_DELAYS)}: {exc}")
                if attempt < len(GEMINI_RETRY_DELAYS):
                    time.sleep(delay)
            except (ValueError, RuntimeError) as exc:
                errors.append(f"{model}: {exc}")
                print(f"Model yanıtı kullanılamadı: {exc}")
                break
        if mi < len(models):
            time.sleep(2)
    raise RuntimeError("Hiçbir Gemini modeli başarılı olmadı:\n" + "\n".join(errors[-12:]))


def create_story():
    prompt = """Sen Yemeklerin Tarihi adlı Türkçe kısa video kanalının eğlenceli, merak uyandıran senaristisin.
Yemek, malzeme, içecek veya mutfak tekniği tarihinden ilgi çekici bir konu seç. Anlatım, izleyiciye sohbet ediyormuş gibi sıcak, akıcı, esprili ve şaşırtıcı olsun; ansiklopedi, ders kitabı veya belgesel spikeri gibi kuru anlatma.
ÜSLUP: Eski makarna ve pizza hikâyelerimizdeki gibi hikâye anlat. İlk cümlede güçlü bir merak kancası kur; mümkünse şaşırtıcı bir soru, küçük bir mizah veya ters köşe kullan. Sonra olayları doğal bir akışla anlat; kısa, konuşma diline yakın cümleler kur. Uygun yerlerde hafif ve zekice espri ekle ama tarihi bilgiyi komedi uğruna çarpıtma. İzleyiciye doğrudan seslenebilirsin. Son cümle akılda kalıcı, eğlenceli veya şaşırtıcı bir kapanış olsun. Yapay, klişe ve sürekli "Peki, hiç düşündünüz mü?" gibi tekrar eden girişlerden kaçın.
DOĞRULUK: Uydurma tarih, kişi, alıntı, olay veya URL üretme. Emin olunmayan bilgiyi kesin yazma; efsane ile tarihsel kanıtı birbirinden ayır. Birden fazla görüş varsa bunu kısa ve doğal biçimde belirt.
Yalnızca JSON ver. Şema:
{"title":"...","description":"...","research_queries":["specific English query 1","specific English query 2","specific English query 3","specific English query 4"],"scenes":[{"narration":"...","video_query":"3-6 concrete English keywords for the exact scene subject and action","image_query":"specific English image phrase","visual_keywords":["specific subject","specific action","historical setting"],"sticker_icon":"one icon category: pasta,pizza,tomato,wheat,bread,pot,fire,ship,map,spice,cheese,fish,egg,coffee,generic","camera":"push-in|pan-left|pan-right|pull-out"}],"sources":[{"title":"...","url":"https://..."}]}
Kurallar: Tam 5 veya 6 sahne; toplam anlatım 75-95 Türkçe kelime. 5 sahnede sahne başına 15-18, 6 sahnede 13-15 kelime hedefle. Her sahne bir öncekinin devamı gibi aksın; kopuk bilgi listesi oluşturma. İlk sahne merak uyandırsın, son sahne akılda kalıcı bitsin. Her sahne tek bir tarihsel olguya odaklansın; emin olunmayan ayrıntıları kesin bilgi gibi sunma. research_queries alanında köken/erken tarih, tarihsel kayıtlar, yayılma-kültür ve müze/üniversite/arşiv odaklı dört özgül İngilizce arama sorgusu üret. Sahne başına tek, anlatımla doğrudan ilgili görsel fikir. video_query ve visual_keywords için yalnızca o sahnede anlatılan somut nesneyi, kişiyi, yeri ve eylemi tarif et. Genel kelimeler (food, cooking, history, culture, kitchen, delicious, video) tek başına yeterli değildir. Örneğin konu 18. yüzyıl Napoli pizzacısıysa modern pizza yakın planı değil, Naples street bakery, wood fired oven, historical pizza maker gibi sahneye özgü terimler kullan. Dikey 9:16 portre çekim, geniş veya orta plan, konuyu çevresiyle gösteren doğal kadraj ara; aşırı yakın plan, makro, yalnızca yemek dokusu, kadrajı dolduran yakın çekim ve kesilmiş nesne isteme. Her sahne için 3-6 anahtar kelime üret ve sahnenin konusunu temsil eden sticker_icon kategorisini seç (pasta,pizza,tomato,wheat,bread,pot,fire,ship,map,spice,cheese,fish,egg,coffee,generic). Ekranda hiçbir yazılı etiket, başlık veya metinli sticker gösterme; yalnızca şeffaf arka planlı küçük resim/simge kullanılacak. En az 10 muhtemel kurumsal/akademik/müze/ansiklopedi kaynağı öner; URL uydurma. Kaynaklar yalnızca araştırma adayıdır; otomatik içerik doğrulaması yapılmayacak ve doğrulanmış kaynak gibi sunulmayacaktır. Görsel lisansı kaynaklardan ayrı kontrol edilir."""
    story = gemini_json(prompt)
    scenes = story.get("scenes") if isinstance(story, dict) else None
    if not isinstance(scenes, list) or not 5 <= len(scenes) <= 6:
        raise RuntimeError("Gemini 5-6 arası sahne üretmedi.")
    for i, scene in enumerate(scenes, 1):
        if not scene.get("narration") or not scene.get("image_query"):
            raise RuntimeError(f"{i}. sahnede anlatım veya image_query eksik.")
        scene.setdefault("video_query", scene["image_query"])
        scene.setdefault("visual_keywords", [])
        scene.setdefault("sticker_icon", "generic")
        if scene.get("sticker_icon") not in {"pasta", "pizza", "tomato", "wheat", "bread", "pot", "fire", "ship", "map", "spice", "cheese", "fish", "egg", "coffee", "generic"}:
            scene["sticker_icon"] = "generic"
        scene.setdefault("camera", "push-in")
    return story


# ---------------- Wikimedia license and media ----------------
def clean_html(value):
    value = re.sub(r"<[^>]+>", " ", str(value or ""))
    return re.sub(r"\s+", " ", value).strip()


def metadata_value(metadata, key):
    value = metadata.get(key, {})
    if isinstance(value, dict):
        value = value.get("value", "")
    return clean_html(value)


def license_kind(metadata):
    short = metadata_value(metadata, "LicenseShortName")
    terms = metadata_value(metadata, "UsageTerms")
    raw = re.sub(r"\s+", " ", f"{short} {terms}".lower())
    if any(x in raw for x in ("by-sa", "share alike", "sharealike", "noncommercial", "non-commercial", "by-nc", "by-nd", "no derivatives")):
        return None
    if "cc0" in raw or "creative commons zero" in raw:
        return "CC0"
    if "public domain" in raw:
        return "Public Domain"
    match = re.search(r"(?:cc\s*by|creative commons attribution)[ -]*(1\.0|2\.0|2\.5|3\.0|4\.0)", raw)
    return f"CC BY {match.group(1)}" if match else None


def commons_search(query, limit=20):
    params = {"action": "query", "format": "json", "generator": "search", "gsrsearch": query,
              "gsrnamespace": 6, "gsrlimit": limit, "prop": "imageinfo", "iiprop": "url|extmetadata|mime", "iiurlwidth": 1400}
    r = SESSION.get(WIKIMEDIA_API, params=params, timeout=45)
    r.raise_for_status()
    return list(r.json().get("query", {}).get("pages", {}).values())


SEARCH_STOPWORDS = {
    "the", "and", "for", "with", "from", "into", "during", "historical", "history",
    "traditional", "food", "video", "footage", "4k", "vertical", "portrait", "wide", "shot",
    "scene", "old", "ancient", "famous", "delicious", "close", "up", "macro"
}


def search_tokens(value):
    words = re.findall(r"[a-z0-9]+", str(value or "").lower())
    return {w for w in words if len(w) >= 3 and w not in SEARCH_STOPWORDS}


def scene_search_queries(scene):
    query = str(scene.get("video_query") or scene.get("image_query") or "").strip()
    keywords = scene.get("visual_keywords") or []
    if isinstance(keywords, str):
        keywords = re.split(r"[,;|]", keywords)
    keywords = [re.sub(r"\s+", " ", str(x)).strip() for x in keywords if str(x).strip()]
    candidates = [query]
    if keywords:
        candidates.append(" ".join(keywords[:4]))
        candidates.extend(keywords[:3])
    # Remove generic production words but preserve the exact subject/action phrase.
    compact = re.sub(r"\b(4k|vertical|portrait|wide shot|video footage|historical footage)\b", " ", query, flags=re.I)
    compact = re.sub(r"\s+", " ", compact).strip(" ,-")
    if compact and compact.casefold() != query.casefold():
        candidates.append(compact)
    out, seen = [], set()
    for item in candidates:
        item = item.strip(" ,-")
        key = item.casefold()
        if item and key not in seen:
            seen.add(key)
            out.append(item[:140])
    return out[:5]


def relevance_score(metadata_text, queries):
    haystack = search_tokens(metadata_text)
    if not haystack:
        return 0.0
    best = 0.0
    for query in queries:
        tokens = search_tokens(query)
        if len(tokens) < 2:
            continue
        overlap = tokens & haystack
        # En az iki konu kelimesi eşleşmeli; tek kelimelik genel eşleşmeler reddedilir.
        ratio = len(overlap) / len(tokens)
        score = ratio * 100 + min(len(overlap), 4) * 5
        if len(overlap) < 2:
            score = 0
        best = max(best, score)
    return best


def search_variants(query):
    query = str(query or "").strip()
    if not query:
        return []
    # Avoid broad suffixes such as "food" that return unrelated clips.
    return [query]


def download_stream(url, path, max_bytes, expected_prefix=None):
    response = SESSION.get(url, stream=True, timeout=(20, 120), allow_redirects=True)
    response.raise_for_status()
    ctype = response.headers.get("Content-Type", "").lower()
    if expected_prefix and not ctype.startswith(expected_prefix):
        response.close()
        raise ValueError(f"Beklenmeyen içerik türü: {ctype}")
    length = int(response.headers.get("Content-Length", "0") or 0)
    if length and length > max_bytes:
        response.close()
        raise ValueError("Dosya boyut sınırını aşıyor.")
    tmp = Path(str(path) + ".part")
    total = 0
    try:
        with tmp.open("wb") as f:
            for chunk in response.iter_content(1024 * 128):
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError("İndirme boyut sınırını aştı.")
                f.write(chunk)
        if total < 10000:
            raise ValueError("Dosya çok küçük veya bozuk.")
        os.replace(tmp, path)
        return total
    finally:
        response.close()
        tmp.unlink(missing_ok=True)


def choose_commons_image(query, index):
    candidates, seen = [], set()
    for q in search_variants(query):
        try:
            for page in commons_search(q):
                title = page.get("title", "")
                if title and title not in seen:
                    seen.add(title)
                    candidates.append(page)
        except Exception as exc:
            print(f"Commons görsel araması başarısız: {exc}")
    random.shuffle(candidates)
    for candidate in candidates:
        try:
            info = (candidate.get("imageinfo") or [{}])[0]
            metadata = info.get("extmetadata", {})
            license_name = license_kind(metadata)
            url = info.get("url", "")
            if not license_name or not url.startswith("https://") or not info.get("mime", "").startswith("image/"):
                continue
            artist = metadata_value(metadata, "Artist") or metadata_value(metadata, "Credit")
            if license_name.startswith("CC BY") and not artist:
                continue
            ext = Path(urlparse(url).path).suffix.lower()
            if ext not in (".jpg", ".jpeg", ".png", ".webp"):
                ext = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}.get(info.get("mime"), "")
            if not ext:
                continue
            path = WORK / f"image_{index}{ext}"
            download_stream(url, path, 25 * 1024 * 1024, "image/")
            title = candidate.get("title", "Wikimedia image")
            page_url = "https://commons.wikimedia.org/wiki/" + title.replace(" ", "_")
            credit = {"title": title, "author": artist or "Belirtilmemiş", "license": license_name,
                      "file_page": page_url, "credit": metadata_value(metadata, "Credit")}
            return path, credit
        except Exception as exc:
            print(f"Commons görsel adayı atlandı: {exc}")
    raise RuntimeError(f"Uygun lisanslı Wikimedia görseli bulunamadı: {query}")


def download_commons_video(scene, index):
    queries = scene_search_queries(scene)
    seen = set()
    for q in queries:
        try:
            for candidate in commons_search(q):
                title = candidate.get("title", "")
                if not title or title in seen:
                    continue
                seen.add(title)
                if relevance_score(title, queries) < 40:
                    continue
                try:
                    info = (candidate.get("imageinfo") or [{}])[0]
                    metadata = info.get("extmetadata", {})
                    license_name = license_kind(metadata)
                    url = info.get("url", "")
                    mime = info.get("mime", "").lower()
                    if not license_name or not url.startswith("https://") or not mime.startswith("video/"):
                        continue
                    artist = metadata_value(metadata, "Artist") or metadata_value(metadata, "Credit")
                    if license_name.startswith("CC BY") and not artist:
                        continue
                    ext = Path(urlparse(url).path).suffix.lower()
                    if ext not in (".mp4", ".webm", ".ogv", ".ogg"):
                        ext = ".webm" if "webm" in mime else ".mp4"
                    path = WORK / f"commons_{index}_{len(seen)}{ext}"
                    download_stream(url, path, MAX_CLIP_BYTES)
                    probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=width,height:format=duration", "-of", "json", str(path)], capture_output=True, text=True, timeout=30)
                    probe_data = json.loads(probe.stdout) if probe.returncode == 0 else {}
                    video_stream = next((x for x in probe_data.get("streams", []) if x.get("width") and x.get("height")), None)
                    if not video_stream:
                        path.unlink(missing_ok=True)
                        continue
                    clip_w, clip_h = int(video_stream["width"]), int(video_stream["height"])
                    clip_duration = float(probe_data.get("format", {}).get("duration", 0) or 0)
                    if clip_duration <= 0 or min(clip_w, clip_h) < 240 or max(clip_w, clip_h) < 320:
                        path.unlink(missing_ok=True)
                        continue
                    page_url = "https://commons.wikimedia.org/wiki/" + title.replace(" ", "_")
                    credit = f"Wikimedia Commons | {title} | {artist or 'Yükleyen belirtilmemiş'} | {license_name} | {page_url}"
                    return path, credit
                except Exception as exc:
                    print(f"Commons video adayı atlandı: {exc}")
        except Exception as exc:
            print(f"Commons video arama hatası: {exc}")
    return None


# ---------------- Stock video ----------------
def video_quality_score(width, height, duration=0, allow_any_orientation=False):
    width, height = int(width or 0), int(height or 0)
    duration = float(duration or 0)
    if allow_any_orientation:
        if width <= 0 or height <= 0:
            return -1
        resolution_score = min(width * height / (1080 * 1080) * 100, 100)
        duration_score = 40 if 5 <= duration <= 60 else 20 if 2 <= duration <= 120 else 0
        return resolution_score * .70 + duration_score * .30
    if width < 480 or height < 800:
        return -1
    ratio = width / max(height, 1)
    # Yatay ve aşırı dar videoları ele; dikey kadrajı olmayan klipleri seçme.
    if not 0.45 <= ratio <= 0.85:
        return -1
    ratio_score = max(0, 100 - abs(ratio - 9 / 16) * 180)
    resolution_score = min(width * height / (1080 * 1920) * 100, 100)
    duration_score = 40 if 5 <= duration <= 60 else 20 if 2 <= duration <= 120 else 0
    return ratio_score * .35 + resolution_score * .45 + duration_score * .20


def download_video_file(url, output_path):
    try:
        download_stream(url, output_path, MAX_CLIP_BYTES)
        probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type", "-of", "json", str(output_path)], capture_output=True, text=True, timeout=30)
        data = json.loads(probe.stdout) if probe.returncode == 0 else {}
        if not any(s.get("codec_type") == "video" for s in data.get("streams", [])):
            Path(output_path).unlink(missing_ok=True)
            return False
        return True
    except Exception as exc:
        print(f"Video indirme/denetleme hatası: {exc}")
        Path(output_path).unlink(missing_ok=True)
        Path(str(output_path) + ".part").unlink(missing_ok=True)
        return False


def search_pexels_video(scene, index):
    if not PEXELS_API_KEY:
        return None
    queries = scene_search_queries(scene)
    ranked = []
    for q in queries:
        try:
            r = SESSION.get("https://api.pexels.com/v1/videos/search", headers={"Authorization": PEXELS_API_KEY}, params={"query": q, "orientation": "portrait", "size": "medium", "per_page": 20}, timeout=(20, 45))
            r.raise_for_status()
            for video in r.json().get("videos", []):
                metadata = " ".join([str(video.get("url", "")), str(video.get("user", {}).get("name", "")), str(video.get("id", ""))])
                rel = relevance_score(metadata, queries)
                if rel < 40:
                    continue
                for f in video.get("video_files", []):
                    quality = video_quality_score(f.get("width"), f.get("height"), video.get("duration"))
                    if quality >= 30 and f.get("link") and f.get("file_type") == "video/mp4":
                        ranked.append((rel * 0.65 + quality * 0.35, video, f))
        except Exception as exc:
            print(f"Pexels araması başarısız ({q}): {exc}")
    seen, ordered = set(), []
    for score, video, f in sorted(ranked, key=lambda x: x[0], reverse=True):
        vid = video.get("id")
        if vid in seen:
            continue
        seen.add(vid)
        ordered.append((score, video, f))
    for score, video, f in ordered[:8]:
        path = WORK / f"pexels_{index}_{video.get('id')}.mp4"
        if download_video_file(f["link"], path):
            user = video.get("user", {}).get("name", "Belirtilmemiş")
            credit = f"Pexels | Katkı sağlayan: {user} | Video: {video.get('url', '')} | https://www.pexels.com"
            print(f"Pexels aday alaka puanı: {score:.1f}")
            return path, credit
    return None


def pixabay_cache_path(query):
    import hashlib
    key = hashlib.sha256(query.lower().encode("utf-8")).hexdigest()
    return CACHE_DIR / f"pixabay_{key}.json"


def search_pixabay_cached(query):
    path = pixabay_cache_path(query)
    if path.exists():
        try:
            cached = json.loads(path.read_text(encoding="utf-8"))
            if time.time() - cached.get("saved_at", 0) < 86400:
                return cached.get("data", {})
        except Exception:
            pass
    r = SESSION.get("https://pixabay.com/api/videos/", params={"key": PIXABAY_API_KEY, "q": query, "lang": "en", "video_type": "film", "per_page": 15, "safesearch": "true"}, timeout=(20, 45))
    r.raise_for_status()
    data = r.json()
    path.write_text(json.dumps({"saved_at": time.time(), "data": data}, ensure_ascii=False), encoding="utf-8")
    return data


def search_pixabay_video(scene, index):
    if not PIXABAY_API_KEY:
        return None
    queries = scene_search_queries(scene)
    ranked, found_count = [], 0
    for q in queries:
        try:
            data = search_pixabay_cached(q)
            hits = data.get("hits", [])
            found_count += len(hits)
            for video in hits:
                tags = str(video.get("tags", ""))
                rel, matched_tags = pixabay_relevance_score(tags, scene, queries)
                if rel < 30:
                    continue
                for quality, f in video.get("videos", {}).items():
                    qscore = video_quality_score(f.get("width"), f.get("height"), video.get("duration"), allow_any_orientation=True)
                    if qscore >= 30 and f.get("url"):
                        ranked.append((rel * 0.75 + qscore * 0.25, rel, qscore, matched_tags, video, quality, f))
        except Exception as exc:
            print(f"Pixabay araması başarısız ({q}): {exc}")
    seen, ordered = set(), []
    for candidate in sorted(ranked, key=lambda x: x[0], reverse=True):
        score, rel, qscore, matched_tags, video, quality, f = candidate
        vid = video.get("id")
        if vid in seen:
            continue
        seen.add(vid)
        ordered.append(candidate)
    print(f"Pixabay: {found_count} sonuç bulundu; {len(ordered)} uygun, farklı video adayı puanlandı.")
    for score, rel, qscore, matched_tags, video, quality, f in ordered[:10]:
        path = WORK / f"pixabay_{index}_{video.get('id')}.mp4"
        if download_video_file(f["url"], path):
            credit = f"Pixabay | Katkı sağlayan: {video.get('user', 'Belirtilmemiş')} | Video: {video.get('pageURL', '')} | https://pixabay.com"
            reason = ", ".join(matched_tags) if matched_tags else "sahne sorgusuyla eşleşme"
            print(f"Pixabay seçimi: etiket eşleşmeleri [{reason}] | alaka {rel:.1f}, kalite {qscore:.1f}, toplam {score:.1f}.")
            return path, credit
    return None


def pixabay_relevance_score(tags, scene, queries):
    tag_tokens = search_tokens(tags)
    keywords = scene.get("visual_keywords") or []
    if isinstance(keywords, str):
        keywords = re.split(r"[,;|]", keywords)
    scene_tokens = set().union(*(search_tokens(keyword) for keyword in keywords)) if keywords else set()
    matched_tags = sorted(scene_tokens & tag_tokens)
    if scene_tokens:
        tag_score = min(100, 100 * len(matched_tags) / len(scene_tokens) + min(len(matched_tags), 4) * 5)
        query_score = relevance_score(tags, queries)
        score = tag_score * .75 + query_score * .25
    else:
        score = relevance_score(tags, queries)
    return score, matched_tags


def download_stock_video(scene, index):
    for name, func in (("Pexels", search_pexels_video), ("Pixabay", search_pixabay_video)):
        print(f"{name} stok video kaynağı deneniyor; sahneye uygunluk puanlanacak...")
        result = func(scene, index)
        if result:
            return result
    return None


# ---------------- Video/audio assembly ----------------
def make_scene_from_clip(clip_path, output_path, duration):
    fade_out_start = max(0, duration - .28)
    vf = (f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease,"
          f"pad={WIDTH}:{HEIGHT}:(ow-iw)/2:(oh-ih)/2:color=black,fps={FPS},"
          f"trim=duration={duration:.3f},setpts=PTS-STARTPTS,"
          f"fade=t=in:st=0:d=0.22,fade=t=out:st={fade_out_start:.3f}:d=0.25,"
          "format=yuv420p")
    run(["ffmpeg", "-y", "-stream_loop", "-1", "-i", str(clip_path), "-vf", vf,
         "-t", f"{duration:.3f}", "-an", "-c:v", "libx264", "-preset", "veryfast",
         "-crf", "23", "-pix_fmt", "yuv420p", str(output_path)])


def make_voice(text, output_path):
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    text = str(text or "").strip()
    if not text:
        raise RuntimeError("Seslendirme metni boş.")
    output_path.unlink(missing_ok=True)
    async def generate():
        await edge_tts.Communicate(str(text), VOICE).save(str(output_path))
    for attempt in range(1, 4):
        try:
            print(f"Edge TTS deneniyor ({attempt}/3)...")
            asyncio.run(generate())
            if output_path.exists() and output_path.stat().st_size > 1000:
                return output_path
        except Exception as exc:
            print(f"Edge TTS hatası: {exc}")
        output_path.unlink(missing_ok=True)
        if attempt < 3:
            time.sleep(attempt * 2)
    engine = shutil.which("espeak-ng") or shutil.which("espeak")
    if engine:
        wav = WORK / (output_path.stem + "_fallback.wav")
        try:
            p = subprocess.run([engine, "-v", "tr", "-s", "155", "-w", str(wav), str(text)], capture_output=True, text=True, timeout=120)
            if p.returncode == 0 and wav.exists() and wav.stat().st_size > 1000:
                run(["ffmpeg", "-y", "-i", str(wav), str(output_path)])
                if output_path.exists() and output_path.stat().st_size > 1000:
                    return output_path
        finally:
            wav.unlink(missing_ok=True)
    raise RuntimeError("Edge TTS ve yerel espeak ses üretimi başarısız oldu.")


def media_duration(path):
    value = run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(path)])
    return float(value)


def make_scene_video(image_path, output_path, duration, camera="push-in"):
    fade_out_start = max(0, duration - .28)
    vf = (f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease,"
          f"pad={WIDTH}:{HEIGHT}:(ow-iw)/2:(oh-ih)/2:color=black,fps={FPS},"
          f"trim=duration={duration:.3f},setpts=PTS-STARTPTS,fade=t=in:st=0:d=0.22,"
          f"fade=t=out:st={fade_out_start:.3f}:d=0.25,format=yuv420p")
    run(["ffmpeg", "-y", "-loop", "1", "-framerate", str(FPS), "-i", str(image_path), "-vf", vf, "-t", f"{duration:.3f}", "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p", str(output_path)])


def srt_time(seconds):
    ms = int(round(seconds * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


def write_subtitles(scene_texts, durations, path):
    entries, cursor, number = [], 0.0, 1
    for text, duration in zip(scene_texts, durations):
        words = str(text).strip().split()
        groups = [" ".join(words[i:i + 4]) for i in range(0, len(words), 4)]
        weights = [max(1, len(g.replace(" ", ""))) for g in groups]
        total = sum(weights) or 1
        local = 0.0
        for group, weight in zip(groups, weights):
            span = duration * weight / total
            entries.append(f"{number}\n{srt_time(cursor + local)} --> {srt_time(cursor + local + span)}\n{group}\n")
            local += span
            number += 1
        cursor += duration
    path.write_text("\n".join(entries), encoding="utf-8")


def make_description(story, credits, sources, research_report):
    lines = [str(story.get("description", "")).strip(), "",
             "BİLGİLENDİRME:",
             "Bu videodaki bilgiler, çeşitli tarihsel anlatılar ve mevcut araştırmalardan yararlanılarak hazırlanmıştır. Tarihsel bilgiler zaman içinde değişebilir ve bazı konularda farklı görüşler bulunabilir. İçerik genel bilgilendirme amacı taşır; tüm bilgilerin kesin olarak doğrulandığı veya bilimsel kesinlik taşıdığı iddia edilmemektedir.",
             "Görseller temsilî amaçla kullanılmıştır. Görsel kaynakları ve lisans bilgileri aşağıda belirtilmiştir.",
             "", "GÖRSEL/VİDEO KAYNAKLARI:"]
    for i, credit in enumerate(credits, 1):
        if isinstance(credit, dict):
            lines.append(f"{i}. {credit.get('title', 'Görsel')} — {credit.get('author', 'Belirtilmemiş')} — {credit.get('license', 'Belirtilmemiş')} — {credit.get('file_page', '')}")
        else:
            lines.append(f"{i}. {credit}")
    lines += ["", "ARAŞTIRMA İÇİN BULUNAN KAYNAK ADAYLARI (DOĞRULANMAMIŞ):"]
    if sources:
        for source in sources:
            provider = source.get("provider", "Araştırma")
            year = f" | Yıl: {source['year']}" if source.get("year") else ""
            lines.append(f"- {source.get('title', 'Başlıksız kaynak')} | {provider}{year} | {source.get('url', '')}")
    else:
        lines.append("- Bu video için otomatik kaynak adayı bulunamadı.")
    lines += ["", "ARAŞTIRMA NOTU:",
              "Yukarıdaki bağlantılar araştırma sırasında bulunan kaynak adaylarıdır; sayfa içerikleri ve videodaki iddialar otomatik olarak doğrulanmamıştır.",
              "Altyazı zamanlaması kelime uzunluğuna göre yaklaşık dağıtılmıştır."]
    return "\n".join(lines).strip() + "\n"



def create_sticker_png(icon_name, output_path):
    """Create an original small transparent PNG icon. No text, no external assets."""
    from PIL import Image, ImageDraw, ImageFilter

    image = Image.new("RGBA", (256, 256), (0, 0, 0, 0))

    # Yumuşak gölge
    shadow = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
    sd = ImageDraw.Draw(shadow)
    sd.rounded_rectangle(
    (24, 31, 232, 229),
    radius=48,
    fill=(0, 0, 0, 105)
    )
    shadow = shadow.filter(ImageFilter.GaussianBlur(9))
    image.alpha_composite(shadow)

    d = ImageDraw.Draw(image)

    # Beyaz sticker konturu
    d.rounded_rectangle(
    (17, 20, 239, 225),
    radius=48,
    fill=(255, 255, 255, 255)
    )

    # Renkli tasarım zemini
    d.rounded_rectangle(
    (29, 32, 227, 213),
    radius=39,
    fill=(255, 237, 202, 255)
    )

    # Dekoratif renk parçaları
    d.ellipse((35, 42, 91, 98), fill=(255, 205, 104, 255))
    d.ellipse((174, 148, 224, 198), fill=(255, 185, 175, 255))
    d.ellipse((177, 38, 202, 63), fill=(135, 195, 157, 255))
    name = str(icon_name or "generic").lower().strip()
    gold=(248,188,67,255); red=(220,70,60,255); green=(83,165,99,255)
    cream=(255,229,174,255); brown=(135,83,49,255); blue=(83,157,215,255)
    white=(255,255,255,255); dark=(58,43,35,255)
    def line(points, fill=white, width=9): d.line(points, fill=fill, width=width, joint="curve")
    if name == "pizza":
        d.polygon([(128,54),(207,194),(49,194)], fill=gold, outline=white)
        d.polygon([(128,76),(188,181),(68,181)], fill=cream, outline=red)
        for x,y in [(119,128),(151,151),(103,163),(148,105)]: d.ellipse((x-9,y-9,x+9,y+9), fill=red)
        line([(49,194),(207,194)], brown, 12)
    elif name == "pasta":
        d.ellipse((48,79,208,194), fill=cream, outline=white, width=8)
        for j in range(5): line([(82,105+j*13),(174,92+j*13)], gold, 7)
        d.ellipse((116,111,143,138), fill=red); d.ellipse((92,144,110,162), fill=green)
    elif name == "tomato":
        d.ellipse((60,72,196,208), fill=red, outline=white, width=7)
        d.polygon([(128,86),(110,54),(130,72),(150,52),(143,85),(175,78),(146,101)], fill=green)
    elif name == "wheat":
        line([(128,210),(128,54)], gold, 9)
        for y in (83,113,143,173):
            d.ellipse((88,y-15,130,y+6), fill=gold, outline=white, width=3)
            d.ellipse((126,y-27,168,y-6), fill=gold, outline=white, width=3)
    elif name == "bread":
        d.rounded_rectangle((49,91,207,190), radius=40, fill=gold, outline=white, width=8)
        for x in (96,130,164): line([(x-8,112),(x+7,148)], brown, 7)
    elif name in ("pot","coffee"):
        d.rounded_rectangle((61,100,195,194), radius=24, fill=blue if name=="coffee" else red, outline=white, width=8)
        line([(51,116),(205,116)], white, 9); line([(98,85),(158,85)], gold, 9); line([(128,59),(128,82)], white, 7)
    elif name == "fire":
        d.polygon([(128,43),(174,119),(158,185),(128,214),(85,182),(78,132)], fill=red, outline=white)
        d.polygon([(128,110),(153,157),(128,189),(103,158)], fill=gold)
    elif name == "ship":
        d.polygon([(48,157),(208,157),(177,199),(79,199)], fill=brown, outline=white)
        line([(128,54),(128,157)], white, 8)
        d.polygon([(119,66),(119,143),(66,143)], fill=cream, outline=white)
        d.polygon([(138,72),(138,145),(190,145)], fill=red, outline=white)
    elif name == "map":
        d.polygon([(49,76),(106,57),(154,78),(207,57),(207,188),(154,210),(106,188),(49,210)], fill=green, outline=white)
        line([(106,59),(106,188)], white, 6); line([(154,78),(154,210)], white, 6)
        d.ellipse((117,105,143,132), fill=red, outline=white, width=4)
    elif name == "spice":
        d.polygon([(72,101),(184,101),(165,194),(91,194)], fill=gold, outline=white)
        d.ellipse((72,82,184,116), fill=red, outline=white, width=6)
        for x,y in [(103,139),(132,157),(153,132)]: d.ellipse((x-7,y-7,x+7,y+7), fill=green)
    elif name == "cheese":
        d.polygon([(48,179),(77,87),(207,130),(207,190)], fill=gold, outline=white)
        for x,y,r in [(110,136,10),(160,155,12),(87,164,7)]: d.ellipse((x-r,y-r,x+r,y+r), fill=cream)
    elif name == "fish":
        d.ellipse((60,91,188,178), fill=blue, outline=white, width=7)
        d.polygon([(179,135),(218,91),(218,179)], fill=blue, outline=white)
        d.ellipse((91,115,108,132), fill=white); d.ellipse((97,120,104,127), fill=dark)
    elif name == "egg":
        d.ellipse((80,53,176,207), fill=white, outline=white, width=7)
        d.ellipse((105,112,151,160), fill=gold)
    else:
        d.ellipse((81,81,175,175), fill=gold, outline=white, width=8)
        for x,y in [(128,48),(128,208),(48,128),(208,128)]: d.ellipse((x-7,y-7,x+7,y+7), fill=white)
    image.save(output_path, "PNG", optimize=True)
    return output_path


def detect_sticker_icon(sentence, fallback="generic"):
    text = str(sentence or "").lower()

    replacements = {
        "ı": "i", "ğ": "g", "ü": "u",
        "ş": "s", "ö": "o", "ç": "c"
    }
    for old, new in replacements.items():
        text = text.replace(old, new)

    keywords = [
        (("domates", "salca"), "tomato"),
        (("pizza", "piza"), "pizza"),
        (("makarna", "spagetti", "penne"), "pasta"),
        (("bugday", "tahil", "arpa"), "wheat"),
        (("ekmek", "firin", "hamur"), "bread"),
        (("ates", "odun", "pisirme", "pisir"), "fire"),
        (("gemi", "liman", "denizci"), "ship"),
        (("harita", "rota", "ulke", "ticaret yolu"), "map"),
        (("baharat", "karabiber", "tarçin"), "spice"),
        (("peynir", "sut", "yogurt"), "cheese"),
        (("balik", "deniz urunu"), "fish"),
        (("yumurta",), "egg"),
        (("kahve", "kahvehane"), "coffee"),
        (("corba", "tencere", "yemek"), "pot"),
    ]

    for words, icon in keywords:
        if any(word in text for word in words):
            return icon

    return fallback if fallback else "generic"


def build_sticker_inputs(story, durations):
    overlays = []
    cursor = 0.0
    sticker_number = 0

    for scene_index, scene in enumerate(story.get("scenes", [])):
        duration = durations[scene_index]
        narration = str(scene.get("narration", "")).strip()

        sentences = [
            part.strip()
            for part in re.split(r"(?<=[.!?])\s+", narration)
            if part.strip()
        ]

        if not sentences:
            sentences = [narration or ""]

        word_counts = [max(1, len(sentence.split())) for sentence in sentences]
        total_words = sum(word_counts)
        scene_start = cursor

        for sentence, word_count in zip(sentences, word_counts):
            sticker_number += 1

            sentence_duration = duration * word_count / total_words
            start = cursor
            end = cursor + sentence_duration

            icon = detect_sticker_icon(
                sentence,
                scene.get("sticker_icon", "generic")
            )

            path = WORK / f"sticker_{sticker_number:03d}.png"
            create_sticker_png(icon, path)

            overlays.append({
                "path": path,
                "start": start,
                "end": end
            })

            cursor = end

        cursor = scene_start + duration

    return overlays


def build_final_filter(overlays, srt_path):
    chains = []
    current = "0:v"

    for i, sticker in enumerate(overlays, 1):
        nxt = f"ov{i}"
        scaled = f"sticker{i}"

        chains.append(
            f"[{i+1}:v]scale=222:222[{scaled}]"
        )

        chains.append(
            f"[{current}][{scaled}]"
            f"overlay=x=(W-w)/2:y=(H-h)/2:"
            f"enable='between(t,{sticker['start']:.3f},{sticker['end']:.3f})'"
            f"[{nxt}]"
        )

        current = nxt

    safe_srt = str(srt_path).replace("\\", "/").replace(":", r"\\:")

    chains.append(
        f"[{current}]subtitles='{safe_srt}':"
        "force_style='FontName=DejaVu Sans,FontSize=18,"
        "PrimaryColour=&H00FFFFFF,OutlineColour=&H00101010,"
        "BorderStyle=1,Outline=3,Shadow=1,Alignment=2,"
        "MarginV=100,Bold=1'[vout]"
    )

    return ";".join(chains)

def main():
    check_tools()
    for folder in (OUT, WORK):
        for item in folder.iterdir():
            if item.is_file() or item.is_symlink():
                item.unlink()
            elif item.is_dir():
                shutil.rmtree(item)

    print("1/7 Gemini ile ilk senaryo hazırlanıyor...")
    story = create_story()

    print("2/7 Gemini araştırması ve kaynak keşfi yapılıyor (iddia doğrulaması uygulanmıyor)...")
    story, sources, research_report = research_story(
        story, gemini_json, SESSION,
        os.getenv("RESEARCH_EMAIL", "").strip(),
        os.getenv("EUROPEANA_API_KEY", "").strip(),
    )
    (OUT / "research_report.json").write_text(json.dumps(research_report, ensure_ascii=False, indent=2), encoding="utf-8")

    scene_audios, scene_videos, credits, scene_texts, durations = [], [], [], [], []
    print("3/7 Ses ve sahne medyaları hazırlanıyor...")
    for i, scene in enumerate(story["scenes"], 1):
        audio_path = WORK / f"voice_{i:02d}.mp3"
        make_voice(scene["narration"], audio_path)
        duration = media_duration(audio_path)
        scene_audios.append(audio_path)
        scene_texts.append(scene["narration"])
        durations.append(duration)
        video_path = WORK / f"scene_{i:02d}.mp4"

        clip_result = download_commons_video(scene, i)
        if not clip_result:
            clip_result = download_stock_video(scene, i)
        if clip_result:
            clip_path, credit = clip_result
            make_scene_from_clip(clip_path, video_path, duration)
            credits.append(credit)
            Path(clip_path).unlink(missing_ok=True)
            media_label = "hareketli klip"
        else:
            image_path, credit = choose_commons_image(scene["image_query"], i)
            make_scene_video(image_path, video_path, duration, scene.get("camera", "push-in"))
            credits.append(credit)
            Path(image_path).unlink(missing_ok=True)
            media_label = "lisanslı fotoğraf"
        scene_videos.append(video_path)
        print(f"Sahne {i}: {media_label} | {duration:.1f} sn")

    total = sum(durations)
    if not MIN_SECONDS <= total <= MAX_SECONDS:
        raise RuntimeError(f"Seslendirme {total:.1f} saniye; hedef {MIN_SECONDS}-{MAX_SECONDS} saniye. Video üretilmedi.")

    print("4/7 Sahne videoları birleştiriliyor...")
    concat_video = WORK / "videos.txt"
    concat_video.write_text("".join(f"file '{p.as_posix()}'\n" for p in scene_videos), encoding="utf-8")
    silent_video = WORK / "joined_video.mp4"
    run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_video), "-c", "copy", str(silent_video)])

    concat_audio = WORK / "audios.txt"
    concat_audio.write_text("".join(f"file '{p.as_posix()}'\n" for p in scene_audios), encoding="utf-8")
    narration = WORK / "narration.mp3"
    run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_audio), "-c", "copy", str(narration)])

    print("5/7 Altyazı hazırlanıyor...")
    srt_path = WORK / "subtitles.srt"
    write_subtitles(scene_texts, durations, srt_path)
    sticker_overlays = build_sticker_inputs(story, durations)
    final_filter = build_final_filter(sticker_overlays, srt_path)
    final_video = OUT / "video.mp4"
    print("6/7 Final video oluşturuluyor (şeffaf PNG simgeleri ve altyazı eşzamanlı)...")
    cmd = ["ffmpeg", "-y", "-i", str(silent_video), "-i", str(narration)]
    
    for sticker in sticker_overlays:
        cmd += [
        "-loop", "1",
        "-framerate", str(FPS),
        "-i", str(sticker["path"])
    ]
    cmd += ["-filter_complex", final_filter, "-map", "[vout]", "-map", "1:a:0", "-t", f"{total:.3f}",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(final_video)]
    run(cmd)

    print("6.5/7 Son video 1.25x hızlandırılıyor...")

    speed_video = OUT / "video_125x.mp4"

    run([
        "ffmpeg", "-y",
        "-i", str(final_video),
        "-filter_complex",
        "[0:v]setpts=PTS/1.25[v];[0:a]atempo=1.25[a]",
        "-map", "[v]",
        "-map", "[a]",
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "22",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-b:a", "192k",
        "-movflags", "+faststart",
        str(speed_video)
    ])

    shutil.move(str(speed_video), str(final_video))

    print("Video 1.25x hızda kaydedildi.")

    print("7/7 Açıklama ve kaynak dosyaları hazırlanıyor...")
    description = make_description(story, credits, sources, research_report)
    (OUT / "description.txt").write_text(description, encoding="utf-8")
    source_lines = ["ARAŞTIRMA KAYNAK ADAYLARI (DOĞRULANMAMIŞ)", ""]
    for source in sources:
        source_lines.append(
            f"{source.get('title', 'Başlıksız kaynak')}\n"
            f"Sağlayıcı: {source.get('provider', 'Araştırma')}\n"
            f"{source.get('url', '')}\n"
        )
    if not sources:
        source_lines.append("Otomatik kaynak adayı bulunamadı.\n")
    source_lines += ["\nGÖRSEL / VİDEO KAYNAKLARI", ""]
    for credit in credits:
        if isinstance(credit, dict):
            source_lines.append(
                f"{credit.get('title', 'Görsel')}\nYükleyen/yaratıcı: {credit.get('author', 'Belirtilmemiş')}\n"
                f"Lisans: {credit.get('license', 'Belirtilmemiş')}\nDosya sayfası: {credit.get('file_page', '')}\n"
            )
        else:
            source_lines.append(str(credit) + "\n")
    source_lines += ["\nARAŞTIRMA RAPORU (OTOMATİK İDDİA DOĞRULAMASI YAPILMADI)\n", json.dumps(research_report, ensure_ascii=False, indent=2)]
    (OUT / "sources.txt").write_text("\n".join(source_lines), encoding="utf-8")

    print("\nİŞLEM TAMAMLANDI")
    print(f"Başlık: {story.get('title', 'Yemeklerin Tarihi')}")
    print(f"Süre: {total:.1f} saniye")
    print("Çıktılar: output/video.mp4, output/description.txt, output/sources.txt, output/research_report.json")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"\nHATA: {exc}", file=sys.stderr)
        sys.exit(1)
