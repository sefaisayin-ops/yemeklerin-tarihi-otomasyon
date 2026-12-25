#!/usr/bin/env python3
# Yemeklerin Tarihi - video üretim otomasyonu
# YouTube OAuth/yükleme kodu içermez. Hikâye kalıcı olarak kaydedilmez.

import asyncio
import json
import math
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
# Keep this file paired with research.py from the same release.
from research import research_and_verify

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "output"
WORK = ROOT / "work"
CACHE_DIR = ROOT / "api_cache"
for folder in (OUT, WORK, CACHE_DIR):
    folder.mkdir(parents=True, exist_ok=True)

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-flash-latest").strip()
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
# Kota hatasında aynı modele tekrar istek atılmaz; geçici 5xx/ağ hataları sınırlı denenir.
GEMINI_RETRY_DELAYS = [2, 5]
GEMINI_DEFAULT_FALLBACKS = ["gemini-flash-lite-latest"]
_MODEL_CANDIDATES_CACHE = None
VOICE = os.getenv("TTS_VOICE", "tr-TR-AhmetNeural")
WIKIMEDIA_API = "https://commons.wikimedia.org/w/api.php"
USER_AGENT = "YemeklerinTarihiVideoBot/2.0 (educational video project)"
HEADERS = {"User-Agent": USER_AGENT}
WIDTH, HEIGHT, FPS = 1080, 1920, 30
MIN_SECONDS, MAX_SECONDS = 30, 45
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
    global _MODEL_CANDIDATES_CACHE
    if _MODEL_CANDIDATES_CACHE is not None:
        return list(_MODEL_CANDIDATES_CACHE)

    preferred = os.getenv("GEMINI_MODEL", GEMINI_MODEL).strip()
    extras = [x.strip() for x in os.getenv("GEMINI_FALLBACK_MODELS", "").split(",") if x.strip()]
    # Lite modeli, kullanıcı secret tanımlamasa da son güvenli yedektir.
    # API listesindeki modeller yalnızca generateContent destekliyorsa eklenir.
    available = [m for m in list_available_models() if "flash" in m.lower()][:5]
    candidates = ([preferred] if preferred else []) + extras + GEMINI_DEFAULT_FALLBACKS + available
    _MODEL_CANDIDATES_CACHE = list(dict.fromkeys(x for x in candidates if x))
    return list(_MODEL_CANDIDATES_CACHE)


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


def _is_quota_exhausted(response):
    """Distinguish exhausted quota from a short-lived 429 rate limit."""
    try:
        data = response.json()
        error = data.get("error", {}) if isinstance(data, dict) else {}
        message = json.dumps(error, ensure_ascii=False).lower()
    except Exception:
        message = (getattr(response, "text", "") or "").lower()
    markers = (
        "quota exceeded", "free_tier_requests", "per-day", "per day",
        "billing details", "resource_exhausted", "insufficient quota",
    )
    return any(marker in message for marker in markers)


def gemini_json(prompt):
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY bulunamadı.")
    models = get_model_candidates()
    if not models:
        raise RuntimeError("Gemini API erişilebilir model döndürmedi.")

    errors = []
    quota_blocked = []
    for mi, model in enumerate(models, 1):
        print(f"Gemini modeli deneniyor ({mi}/{len(models)}): {model}")
        url = f"{GEMINI_API_BASE}/models/{model}:generateContent"
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.55, "responseMimeType": "application/json"},
        }
        for attempt, delay in enumerate(GEMINI_RETRY_DELAYS, 1):
            try:
                response = SESSION.post(
                    url, params={"key": GEMINI_API_KEY}, json=payload, timeout=(20, 150)
                )
                if response.status_code in (401, 403):
                    raise RuntimeError(
                        f"Gemini kimlik/erişim hatası {response.status_code}: {response.text[:500]}"
                    )
                if response.status_code == 400:
                    raise RuntimeError(f"Gemini istek hatası 400: {response.text[:700]}")
                if response.status_code == 404:
                    raise LookupError(f"Model bulunamadı veya kullanılamıyor: {model}")
                if response.status_code == 429:
                    if _is_quota_exhausted(response):
                        quota_blocked.append(model)
                        errors.append(f"{model}: kota dolu (429); aynı modele tekrar denenmedi.")
                        print(f"Kota dolu; aynı modele tekrar istek gönderilmeyecek: {model}")
                        break
                    raise requests.exceptions.HTTPError(
                        f"HTTP 429 (geçici hız sınırı): {response.text[:400]}"
                    )
                if response.status_code >= 500:
                    raise requests.exceptions.HTTPError(
                        f"HTTP {response.status_code}: {response.text[:400]}"
                    )

                response.raise_for_status()
                data = response.json()
                candidates = data.get("candidates", [])
                if not candidates:
                    raise ValueError(
                        "Gemini boş cevap döndürdü; safety/finishReason kontrol edilmeli."
                    )
                parts = candidates[0].get("content", {}).get("parts", [])
                answer = "".join(p.get("text", "") for p in parts if p.get("text"))
                result = extract_json(answer)
                print(f"Gemini başarılı: {model}")
                return result

            except LookupError as exc:
                errors.append(f"{model}: {exc}")
                print(exc)
                break
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError,
                    requests.exceptions.HTTPError) as exc:
                errors.append(f"{model}: {exc}")
                print(f"Geçici hata {attempt}/{len(GEMINI_RETRY_DELAYS)}: {exc}")
                if attempt < len(GEMINI_RETRY_DELAYS):
                    time.sleep(delay)
            except (ValueError, RuntimeError) as exc:
                errors.append(f"{model}: {exc}")
                print(f"Model yanıtı kullanılamadı: {exc}")
                break

        if mi < len(models):
            time.sleep(1)

    quota_note = (
        " Kota sınırı nedeniyle kullanılamayan modeller: " + ", ".join(quota_blocked)
        if quota_blocked else ""
    )
    raise RuntimeError(
        "Hiçbir Gemini modeli başarılı olmadı." + quota_note + "\n" +
        "\n".join(errors[-12:])
    )


def create_story():
    prompt = """Sen Yemeklerin Tarihi adlı Türkçe kısa video kanalının araştırmacı senaristisin.
Yemek, malzeme, içecek veya mutfak tekniği tarihinden ilgi çekici ve doğrulanabilir bir konu seç.
Kesin olmayan bilgiyi kesin yazma; uydurma tarih, kişi, alıntı veya URL üretme.
Yalnızca JSON ver. Şema:
{"title":"...","description":"...","research_queries":["English topic-specific historical research query 1","... up to 4 queries"],"scenes":[{"narration":"...","video_query":"English search phrase","image_query":"English search phrase","camera":"push-in|pan-left|pan-right|pull-out"}],"sources":[{"title":"...","url":"https://..."}]}
Kurallar: TAM 6 sahne üret; toplam anlatım 75-95 Türkçe kelime olsun. İlk sahne merak uyandırsın, son sahne akılda kalıcı bitsin. Her sahnede tek görsel fikir ve ayrı, somut İngilizce arama terimleri kullan. Ayrıca research_queries alanında konuya özel TAM 4 İngilizce araştırma sorgusu üret: (1) köken ve erken tarih, (2) tarihî kayıtlar/birincil kaynaklar, (3) yayılma ve kültürel bağlam, (4) müze/üniversite/kütüphane arşivleri. Sorgular yalnızca seçilen yemeğe/konuya odaklansın; genel yemek tarihi sorguları yazma. Senaryo için modern pişirme/üretim tekniği makalelerini tarih kaynağı gibi kullanma; tarihsel köken, dönem, ticaret, kültür, arşiv veya tarihî kayıtlarla ilgili kaynakları önceliklendir. En fazla 10 muhtemel kurumsal/akademik/müze/ansiklopedi kaynağı öner; yalnızca gerçekten bildiğin URL'leri ver, URL uydurma. Kaynaklar yalnızca adaydır, ayrıca içerik doğrulamasından geçecektir. Görsel lisansı kaynaklardan ayrı kontrol edilir."""

    last_error = ""
    for attempt in range(1, 3):
        attempt_prompt = prompt
        if attempt > 1:
            attempt_prompt += "\nÖNEMLİ DÜZELTME: Önceki yanıt sahne sayısı veya zorunlu alanlar bakımından geçersizdi. Bu kez mutlaka 6 ayrı sahne üret; sahneleri birleştirme veya eksik bırakma. Aynı JSON şemasına uy."
        story = gemini_json(attempt_prompt)
        scenes = story.get("scenes") if isinstance(story, dict) else None
        valid = isinstance(scenes, list) and len(scenes) == 6
        if valid:
            for i, scene in enumerate(scenes, 1):
                if not isinstance(scene, dict) or not str(scene.get("narration", "")).strip() or not str(scene.get("image_query", "")).strip():
                    valid = False
                    last_error = f"{i}. sahnede anlatım veya image_query eksik."
                    break
                scene.setdefault("video_query", scene["image_query"])
                scene.setdefault("camera", "push-in")
        else:
            last_error = f"Gemini 6 sahne yerine {len(scenes) if isinstance(scenes, list) else 0} sahne üretti."
        if valid:
            return story
        print(f"Senaryo biçimi geçersiz ({attempt}/2): {last_error}")

    raise RuntimeError("İki denemede de 6 geçerli sahne üretilemedi: " + last_error)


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


def search_variants(query):
    query = str(query or "").strip()
    if not query:
        return []
    items = [query, f"{query} historical", f"{query} history", f"{query} traditional"]
    items.append(f"{query} food")
    return list(dict.fromkeys(x.strip() for x in items if x.strip()))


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


def download_commons_video(query, index):
    seen = set()
    for q in search_variants(query):
        try:
            for candidate in commons_search(q):
                title = candidate.get("title", "")
                if not title or title in seen:
                    continue
                seen.add(title)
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
                    probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(path)], capture_output=True, text=True, timeout=30)
                    if probe.returncode or float(probe.stdout.strip() or 0) <= 0:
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
def video_quality_score(width, height, duration=0):
    width, height = int(width or 0), int(height or 0)
    duration = float(duration or 0)
    if width < 480 or height < 640:
        return -1
    ratio_score = max(0, 100 - abs(width / max(height, 1) - 9 / 16) * 100)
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


def search_pexels_video(query, index):
    if not PEXELS_API_KEY:
        return None
    for q in [query, re.sub(r"\b(historical|history|footage|video|4k)\b", "", query, flags=re.I).strip()]:
        if not q:
            continue
        try:
            r = SESSION.get("https://api.pexels.com/v1/videos/search", headers={"Authorization": PEXELS_API_KEY}, params={"query": q, "orientation": "portrait", "size": "medium", "per_page": 15}, timeout=(20, 45))
            r.raise_for_status()
            ranked = []
            for video in r.json().get("videos", []):
                for f in video.get("video_files", []):
                    score = video_quality_score(f.get("width"), f.get("height"), video.get("duration"))
                    if score >= 30 and f.get("link") and f.get("file_type") == "video/mp4":
                        ranked.append((score, video, f))
            for score, video, f in sorted(ranked, key=lambda x: x[0], reverse=True)[:6]:
                path = WORK / f"pexels_{index}_{video.get('id')}.mp4"
                if download_video_file(f["link"], path):
                    user = video.get("user", {}).get("name", "Belirtilmemiş")
                    credit = f"Pexels | Katkı sağlayan: {user} | Video: {video.get('url', '')} | https://www.pexels.com"
                    return path, credit
        except Exception as exc:
            print(f"Pexels araması başarısız: {exc}")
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


def search_pixabay_video(query, index):
    if not PIXABAY_API_KEY:
        return None
    for q in [query, re.sub(r"\b(historical|history|footage|video|4k)\b", "", query, flags=re.I).strip()]:
        if not q:
            continue
        try:
            data = search_pixabay_cached(q)
            ranked = []
            for video in data.get("hits", []):
                for quality, f in video.get("videos", {}).items():
                    score = video_quality_score(f.get("width"), f.get("height"), video.get("duration"))
                    if score >= 30 and f.get("url"):
                        ranked.append((score, video, quality, f))
            for score, video, quality, f in sorted(ranked, key=lambda x: x[0], reverse=True)[:6]:
                path = WORK / f"pixabay_{index}_{video.get('id')}.mp4"
                if download_video_file(f["url"], path):
                    credit = f"Pixabay | Katkı sağlayan: {video.get('user', 'Belirtilmemiş')} | Video: {video.get('pageURL', '')} | https://pixabay.com"
                    return path, credit
        except Exception as exc:
            print(f"Pixabay araması başarısız: {exc}")
    return None


def download_stock_video(query, index):
    for name, func in (("Pexels", search_pexels_video), ("Pixabay", search_pixabay_video)):
        print(f"{name} stok video kaynağı deneniyor...")
        result = func(query, index)
        if result:
            return result
    return None


# ---------------- Video/audio assembly ----------------
def make_scene_from_clip(clip_path, output_path, duration):
    vf = (f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase,crop={WIDTH}:{HEIGHT},fps={FPS},"
          f"trim=duration={duration:.3f},setpts=PTS-STARTPTS,fade=t=in:st=0:d=0.22,"
          f"fade=t=out:st={max(0, duration - .28):.3f}:d=0.25,format=yuv420p")
    run(["ffmpeg", "-y", "-stream_loop", "-1", "-i", str(clip_path), "-vf", vf, "-t", f"{duration:.3f}", "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p", str(output_path)])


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
    frames = max(1, math.ceil(duration * FPS))
    camera = str(camera or "push-in").lower()
    if camera == "pull-out":
        zoom = "max(1.12-on/1500,1.0)"
    elif camera in ("pan-left", "pan-right"):
        zoom = "1.10"
    else:
        zoom = "min(1+on/1500,1.12)"
    xpos = "(iw-iw/zoom)*(1-on/900)" if camera == "pan-left" else "(iw-iw/zoom)*on/900" if camera == "pan-right" else "iw/2-(iw/zoom/2)"
    fade_out_start = max(0, duration - .28)
    vf = (f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase,crop={WIDTH}:{HEIGHT},"
          f"zoompan=z='{zoom}':d=1:x='{xpos}':y='ih/2-(ih/zoom/2)':s={WIDTH}x{HEIGHT}:fps={FPS},"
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
    lines = [str(story.get("description", "")).strip(), "", "GÖRSEL/VİDEO KAYNAKLARI:"]
    for i, credit in enumerate(credits, 1):
        if isinstance(credit, dict):
            lines.append(f"{i}. {credit.get('title', 'Görsel')} — {credit.get('author', 'Belirtilmemiş')} — {credit.get('license', 'Belirtilmemiş')} — {credit.get('file_page', '')}")
        else:
            lines.append(f"{i}. {credit}")
    lines += ["", "ARAŞTIRMA KAYNAKLARI:"]
    for source in sources:
        lines.append(f"- {source['title']} | Puan: {source['score']}/100 | İddia desteği: {source['support_count']} | {source['url']}")
    lines += ["", "ARAŞTIRMA NOTU:", "Kaynak puanı sezgisel bir sıralama ölçüsüdür; bilimsel doğruluk garantisi değildir.",
              "Araştırma sistemi kaynak sayfalarının metinlerini ve senaryodaki iddiaları karşılaştırmıştır. Kaynakların erişilebilir olması tek başına doğrulama sayılmamıştır.",
              "Altyazı zamanlaması kelime uzunluğuna göre yaklaşık dağıtılmıştır."]
    return "\n".join(lines).strip() + "\n"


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

    print("2/7 Maksimum araştırma ve iddia doğrulama sistemi çalışıyor...")
    story, sources, research_report = research_and_verify(
        story, gemini_json, SESSION,
        os.getenv("RESEARCH_EMAIL", "").strip(),
        os.getenv("EUROPEANA_API_KEY", "").strip(),
    )
    (OUT / "research_report.json").write_text(json.dumps(research_report, ensure_ascii=False, indent=2), encoding="utf-8")

    # Research output is checked again before any media is downloaded or rendered.
    scenes = story.get("scenes") if isinstance(story, dict) else None
    if not isinstance(scenes, list) or not 5 <= len(scenes) <= 6:
        raise RuntimeError("Araştırma sonrasında 5-6 geçerli sahne kalmadı; video güvenli biçimde durduruldu.")
    if not isinstance(sources, list) or not 2 <= len(sources) <= 6:
        raise RuntimeError("Araştırma sonrasında 2-6 doğrulanmış kaynak bulunamadı; video durduruldu.")
    for index, scene in enumerate(scenes, 1):
        if not isinstance(scene, dict):
            raise RuntimeError(f"Araştırma sonrası {index}. sahne geçerli değil.")
        if not str(scene.get("narration", "")).strip() or not str(scene.get("image_query", "")).strip():
            raise RuntimeError(f"Araştırma sonrası {index}. sahnede anlatım veya görsel arama terimi eksik.")
        scene.setdefault("video_query", scene["image_query"])
        scene.setdefault("camera", "push-in")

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

        clip_result = download_commons_video(scene.get("video_query") or scene["image_query"], i)
        if not clip_result:
            clip_result = download_stock_video(scene.get("video_query") or scene["image_query"], i)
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
    subtitle_filter = "subtitles=" + str(srt_path).replace("\\", "/").replace(":", r"\:") + ":force_style='FontName=DejaVu Sans,FontSize=18,PrimaryColour=&H00FFFFFF,OutlineColour=&H00101010,BorderStyle=1,Outline=3,Shadow=1,Alignment=2,MarginV=190,Bold=1'"
    final_video = OUT / "video.mp4"
    print("6/7 Final video oluşturuluyor...")
    run(["ffmpeg", "-y", "-i", str(silent_video), "-i", str(narration), "-vf", subtitle_filter,
         "-map", "0:v:0", "-map", "1:a:0", "-t", f"{total:.3f}", "-c:v", "libx264", "-preset", "veryfast",
         "-crf", "22", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(final_video)])

    print("7/7 Açıklama ve kaynak dosyaları hazırlanıyor...")
    description = make_description(story, credits, sources, research_report)
    (OUT / "description.txt").write_text(description, encoding="utf-8")
    source_lines = ["ARAŞTIRMA KAYNAKLARI", ""]
    for source in sources:
        source_lines.append(
            f"{source['title']}\nPuan: {source['score']}/100\n"
            f"İddia desteği: {source['support_count']} | Çelişki: {source['contradiction_count']}\n"
            f"{source['url']}\n"
        )
    source_lines += ["\nGÖRSEL / VİDEO KAYNAKLARI", ""]
    for credit in credits:
        if isinstance(credit, dict):
            source_lines.append(
                f"{credit.get('title', 'Görsel')}\nYükleyen/yaratıcı: {credit.get('author', 'Belirtilmemiş')}\n"
                f"Lisans: {credit.get('license', 'Belirtilmemiş')}\nDosya sayfası: {credit.get('file_page', '')}\n"
            )
        else:
            source_lines.append(str(credit) + "\n")
    source_lines += ["\nİDDİA DOĞRULAMA RAPORU\n", json.dumps(research_report, ensure_ascii=False, indent=2)]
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
