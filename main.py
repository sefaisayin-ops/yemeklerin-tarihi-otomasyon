#!/usr/bin/env python3
# Yemeklerin Tarihi - video üretim otomasyonu
# Yalnızca GEMINI_API_KEY kullanır. YouTube OAuth/yükleme kodu yoktur.

import asyncio
import json
import math
import hashlib
import os
import random
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote, urlparse

import requests
import edge_tts

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "output"
WORK = ROOT / "work"
OUT.mkdir(exist_ok=True)
WORK.mkdir(exist_ok=True)

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.8-flash")
VOICE = "tr-TR-AhmetNeural"
WIKIMEDIA_API = "https://commons.wikimedia.org/w/api.php"
USER_AGENT = "YemeklerinTarihiVideoBot/1.0 (educational video project)"
WIDTH, HEIGHT, FPS = 1080, 1920, 30
MIN_SECONDS, MAX_SECONDS = 30, 45
MAX_CLIP_BYTES = 120 * 1024 * 1024
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": USER_AGENT})


CACHE_DIR = ROOT / "api_cache"
CACHE_DIR.mkdir(parents=True, exist_ok=True)

PEXELS_API_KEY = os.getenv("PEXELS_API_KEY", "").strip()
PIXABAY_API_KEY = os.getenv("PIXABAY_API_KEY", "").strip()

def run(cmd):
    """Komutu çalıştır; hata varsa anlaşılır biçimde dur."""
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if p.returncode:
        raise RuntimeError(
            "Komut başarısız:\n"
            + " ".join(map(str, cmd))
            + "\n"
            + p.stderr[-3500:]
        )
    return p.stdout.strip()


def check_tools():
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            raise RuntimeError(f"{tool} bulunamadı. GitHub Actions workflow dosyası bunu kurmalıdır.")




GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
GEMINI_RETRY_DELAYS = [3, 10, 25]

def list_available_models():
    """API anahtarının erişebildiği üretim modellerini listeler."""
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY bulunamadı.")

    url = f"{GEMINI_API_BASE}/models"
    try:
        response = SESSION.get(
            url,
            params={"key": GEMINI_API_KEY},
            timeout=25
        )
        response.raise_for_status()
        data = response.json()

        models = []
        for item in data.get("models", []):
            name = item.get("name", "")
            methods = item.get("supportedGenerationMethods", [])

            if (
                name.startswith("models/")
                and "generateContent" in methods
                and not any(x in name.lower() for x in (
                    "embedding", "aqa", "tts"
                ))
            ):
                models.append(name.replace("models/", "", 1))

        return models

    except Exception as exc:
        print(f"Model listesi alınamadı: {exc}")
        return []


def get_model_candidates():
    """Önce tercih edilen modeli, sonra erişilebilir alternatifleri dener."""
    available = list_available_models()

    preferred = os.getenv(
        "GEMINI_MODEL",
        "gemini-3.8-flash"
    ).strip()

    extra = os.getenv("GEMINI_FALLBACK_MODELS", "")
    configured = [
        item.strip()
        for item in extra.split(",")
        if item.strip()
    ]

    candidates = []

    # Önce kullanıcının seçtiği model
    if preferred:
        candidates.append(preferred)

    # Ardından kullanıcının belirlediği alternatifler
    candidates.extend(configured)

    # Son olarak API'nin erişilebilir gösterdiği modeller
    candidates.extend(available)

    # Tekrarlanan modelleri kaldır
    result = []
    seen = set()

    for model in candidates:
        if model not in seen:
            seen.add(model)
            result.append(model)

    return result


def extract_json(text):
    """Modelin JSON dışındaki açıklamalarını temizlemeye çalışır."""
    text = str(text).strip()

    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    start = text.find("{")
    end = text.rfind("}")

    if start != -1 and end > start:
        return json.loads(text[start:end + 1])

    raise ValueError("Gemini geçerli JSON üretmedi.")


def gemini_json(prompt):
    """Modelleri sırayla dener; geçici hatalarda artan bekleme uygular."""
    models = get_model_candidates()

    if not models:
        raise RuntimeError(
            "Kullanılabilir Gemini modeli bulunamadı."
        )

    print(f"Bulunan model adayı: {len(models)}")

    errors = []

    for model_index, model in enumerate(models):
        print(
            f"\nGemini modeli deneniyor "
            f"({model_index + 1}/{len(models)}): {model}"
        )

        url = (
            f"{GEMINI_API_BASE}/models/"
            f"{model}:generateContent"
        )

        payload = {
            "contents": [
                {
                    "parts": [
                        {"text": prompt}
                    ]
                }
            ],
            "generationConfig": {
                "temperature": 0.7,
                "responseMimeType": "application/json"
            }
        }

        for attempt, delay in enumerate(
            GEMINI_RETRY_DELAYS,
            start=1
        ):
            try:
                response = SESSION.post(
                    url,
                    params={"key": GEMINI_API_KEY},
                    json=payload,
                    timeout=(20, 120)
                )

                if response.status_code == 200:
                    data = response.json()

                    candidates = data.get("candidates", [])
                    if not candidates:
                        raise ValueError(
                            "Gemini boş cevap döndürdü."
                        )

                    parts = candidates[0].get(
                        "content", {}
                    ).get("parts", [])

                    answer = "".join(
                        part.get("text", "")
                        for part in parts
                        if "text" in part
                    )

                    result = extract_json(answer)

                    print(f"Başarılı model: {model}")
                    return result

                # Kimlik doğrulama veya erişim hatası:
                # Bekleyerek düzelmez; otomasyonu durdur.
                if response.status_code in (401, 403):
                    raise RuntimeError(
                        f"Gemini erişim/kimlik hatası "
                        f"{response.status_code}: "
                        f"{response.text[:700]}"
                    )

                # İstek hatası: prompt veya parametre sorunu olabilir.
                if response.status_code == 400:
                    raise RuntimeError(
                        f"Gemini istek hatası 400: "
                        f"{response.text[:700]}"
                    )

                # Model bulunamadı veya desteklenmiyor:
                # Bir sonraki modele geç.
                if response.status_code == 404:
                    raise RuntimeError(
                        f"Model kullanılamıyor: {model}"
                    )

                # Kota, hız sınırı veya sunucu hatası.
                if response.status_code == 429 or response.status_code >= 500:
                    raise requests.exceptions.HTTPError(
                        f"Geçici Gemini hatası "
                        f"{response.status_code}: "
                        f"{response.text[:500]}"
                    )

                raise RuntimeError(
                    f"Gemini HTTP {response.status_code}: "
                    f"{response.text[:700]}"
                )

            except (
                requests.exceptions.Timeout,
                requests.exceptions.ConnectionError,
                requests.exceptions.HTTPError
            ) as exc:
                errors.append(f"{model}: {exc}")
                print(
                    f"Geçici hata ({attempt}/"
                    f"{len(GEMINI_RETRY_DELAYS)}): {exc}"
                )

                if attempt < len(GEMINI_RETRY_DELAYS):
                    print(f"{delay} saniye bekleniyor...")
                    time.sleep(delay)

            except ValueError as exc:
                errors.append(f"{model}: {exc}")
                print(f"JSON hatası: {exc}")

                # Bozuk JSON için aynı modele tekrar tekrar
                # yüklenmek yerine sonraki modele geç.
                break

            except RuntimeError as exc:
                errors.append(f"{model}: {exc}")
                print(f"Model başarısız: {exc}")
                break

        # Model değiştirmeden önce kısa bekleme
        if model_index < len(models) - 1:
            print("Alternatif modele geçiliyor...")
            time.sleep(10)

    raise RuntimeError(
        "Hiçbir Gemini modeli başarılı olmadı.\n"
        + "\n".join(errors[-15:])
    )


def create_story():
    prompt = f"""
Sen "Yemeklerin Tarihi" adlı Türkçe kısa video kanalının araştırmacı senaristisin.
Yemeklerin, malzemelerin, içeceklerin veya mutfak tekniklerinin tarihinden ilgi çekici,
şaşırtıcı ama doğrulanabilir bir konu seç. Her çalıştırmada farklı bir konu seçmeye çalış.
Uydurma tarih, kişi, alıntı veya kesinlik kullanma. Emin olmadığın ayrıntıyı kesin bilgi gibi yazma.
Çıktıyı SADECE geçerli JSON olarak ver; Markdown kullanma.

Şema:
{{
  "title": "kısa Türkçe başlık",
  "description": "YouTube açıklaması gibi okunabilen kısa açıklama",
  "scenes": [
    {{
      "narration": "Türkçe seslendirilecek kısa cümleler",
      "video_query": "Wikimedia Commons için İngilizce hareketli klip arama terimi",
      "image_query": "Wikimedia Commons için İngilizce fotoğraf arama terimi",
      "camera": "fotoğraf için kısa kamera hareketi: push-in, pan-left, pan-right veya pull-out"
    }}
  ],
  "sources": [
    {{"title": "kaynak başlığı", "url": "https://..."}}
  ]
}}

Kurallar:
- 6 ila 8 sahne üret.
- Toplam seslendirme yaklaşık 75-95 Türkçe kelime olsun; normal konuşma hızında 30-45 saniye hedefle.
- İlk sahne merak uyandırsın; son sahne kısa ve akılda kalıcı bitsin.
- Her sahne tek bir görsel fikri anlatsın.
- Her sahne için video_query, image_query ve camera alanlarını doldur.
- Görsel arama terimleri İngilizce olsun; tarihî eser, yemek, eski fotoğraf veya üretim süreci gibi somut şeyleri tarif etsin.
- Dönemi, atmosferi, renkleri ve görsel yaklaşımı yemeğin gerçek tarihine göre seç; bütün videolara aynı estetiği uygulama.
- Video aramasında hareketli tarihî görüntü, mutfak/üretim görüntüsü veya konuyla ilgili B-roll tarif et.
- En az 10 güvenilir tarih/akademik/müze/ansiklopedi kaynağı ver. URL uydurma.
- Kaynak URL'leri mümkünse kurumsal, müze, üniversite veya saygın ansiklopedi sayfaları olsun.
- Kaynaklar görsel lisansı değildir; görsellerin lisansı ayrıca doğrulanacaktır.
"""
    story = gemini_json(prompt)
    if not isinstance(story.get("scenes"), list) or not 5 <= len(story["scenes"]) <= 9:
        raise RuntimeError("Gemini 5-9 arası sahne üretmedi. Yeniden çalıştır.")
    for i, scene in enumerate(story["scenes"], 1):
        if not scene.get("narration") or not scene.get("image_query"):
            raise RuntimeError(f"{i}. sahnede anlatım veya görsel arama terimi eksik.")
        scene.setdefault("video_query", scene["image_query"])
        scene.setdefault("camera", "push-in")
    return story


def license_kind(metadata):
    """Yalnızca Public Domain, CC0 ve CC BY (SA olmayan) lisansları kabul et."""
    short = str(metadata.get("LicenseShortName", {}).get("value", "")).strip()
    terms = str(metadata.get("UsageTerms", {}).get("value", "")).strip()
    raw = (short + " " + terms).lower()
    compact = re.sub(r"\s+", " ", raw)

    # ShareAlike, NonCommercial, NoDerivatives lisanslarını kabul etme.
    if any(x in compact for x in ("by-sa", "cc by-sa", "share alike", "noncommercial",
                                  "non-commercial", "by-nc", "by-nd", "no derivatives")):
        return None

    if "cc0" in compact or "creative commons zero" in compact:
        return "CC0"
    if "public domain" in compact or "public domain mark" in compact:
        return "Public Domain"
    # Yalnızca CC BY lisansı; sürüm belirtilmiş olmalı.
    if re.search(r"cc\s*by\s*(1\.0|2\.0|2\.5|3\.0|4\.0)", compact):
        m = re.search(r"cc\s*by\s*(1\.0|2\.0|2\.5|3\.0|4\.0)", compact)
        return "CC BY " + m.group(1)
    return None


def commons_search(query, limit=12):
    params = {
        "action": "query",
        "format": "json",
        "generator": "search",
        "gsrsearch": query,
        "gsrnamespace": 6,
        "gsrlimit": limit,
        "prop": "imageinfo",
        "iiprop": "url|extmetadata",
        "iiurlwidth": 1400
    }
    response = SESSION.get(WIKIMEDIA_API, params=params, timeout=45)
    response.raise_for_status()
    pages = response.json().get("query", {}).get("pages", {})
    return list(pages.values())


def clean_html(value):
    value = re.sub(r"<[^>]+>", " ", str(value or ""))
    return re.sub(r"\s+", " ", value).strip()



def search_variants(query):
    """Aynı konuyu farklı arama ifadeleriyle araştırır."""
    query = str(query or "").strip()

    variants = [
        query,
        f"{query} historical",
        f"{query} history",
        f"{query} food",
        f"{query} traditional",
    ]

    result = []
    seen = set()

    for item in variants:
        item = item.strip()
        key = item.lower()

        if item and key not in seen:
            seen.add(key)
            result.append(item)

    return result


def _metadata_text(metadata, key):
    value = metadata.get(key, {})

    if isinstance(value, dict):
        value = value.get("value", "")

    return clean_html(str(value or "")).strip()


def _license_details(metadata):
    """
    Mevcut license_kind() fonksiyonunun sonucunu farklı
    dönüş tiplerine karşı güvenli biçimde işler.
    """
    result = license_kind(metadata)

    if not result:
        return None, None

    if isinstance(result, tuple):
        license_name = result[0] if len(result) > 0 else None
        artist = result[1] if len(result) > 1 else None

    elif isinstance(result, dict):
        license_name = result.get("license")
        artist = result.get("artist")

    elif isinstance(result, str):
        license_name = result
        artist = None

    else:
        license_name = _metadata_text(
            metadata, "LicenseShortName"
        )
        artist = _metadata_text(metadata, "Artist")

    if not artist:
        artist = _metadata_text(metadata, "Artist")

    if not license_name:
        license_name = _metadata_text(
            metadata, "LicenseShortName"
        )

    return license_name, artist


def choose_commons_image(query, index):
    """Lisanslı görseli farklı sorgularla arar ve indirir."""
    candidates = []
    seen = set()

    for search_query in search_variants(query):
        try:
            print(f"Görsel aranıyor: {search_query}")

            results = commons_search(
                search_query,
                limit=20
            )

            for page in results or []:
                title = page.get("title", "")

                if not title or title in seen:
                    continue

                seen.add(title)
                candidates.append(page)

        except Exception as exc:
            print(f"Görsel arama hatası: {exc}")
            continue

    if not candidates:
        raise RuntimeError(
            f"Wikimedia'da görsel bulunamadı: {query}"
        )

    random.shuffle(candidates)

    for candidate in candidates:
        try:
            info_list = candidate.get("imageinfo", [])

            if not info_list:
                continue

            info = info_list[0]
            metadata = info.get("extmetadata", {})
            image_url = info.get("url", "")

            if not image_url.startswith("https://"):
                continue

            license_name, artist = _license_details(metadata)

            if not license_name:
                print("Lisans bilgisi bulunamadı, atlandı.")
                continue

            license_lower = str(license_name).lower()

            # Yalnızca güvenli lisans türleri
            if not any(
                item in license_lower
                for item in ("public domain", "cc0", "cc by")
            ):
                continue

            # NC, ND ve SA lisansları kabul edilmez.
            if any(
                item in license_lower
                for item in ("noncommercial", "non-commercial",
                             "no derivatives", "sharealike",
                             "share-alike", "cc by-sa",
                             "cc by-nc", "cc by-nd")
            ):
                continue

            if "cc by" in license_lower and not artist:
                continue

            response = SESSION.get(
                image_url,
                headers=HEADERS,
                stream=True,
                timeout=(20, 60)
            )
            response.raise_for_status()

            content_type = response.headers.get(
                "Content-Type", ""
            ).lower()

            if not content_type.startswith("image/"):
                response.close()
                continue

            extension = os.path.splitext(
                urlparse(image_url).path
            )[1].lower()

            allowed_extensions = {
                ".jpg", ".jpeg", ".png", ".webp"
            }

            if extension not in allowed_extensions:
                extension = {
                    "image/jpeg": ".jpg",
                    "image/png": ".png",
                    "image/webp": ".webp",
                }.get(content_type, "")

            if not extension:
                response.close()
                continue

            output_path = WORK / (
                f"image_{index}_{len(candidates)}{extension}"
            )

            total = 0

            with open(output_path, "wb") as file:
                for chunk in response.iter_content(1024 * 64):
                    if not chunk:
                        continue

                    total += len(chunk)

                    if total > 25 * 1024 * 1024:
                        raise RuntimeError(
                            "Görsel 25 MB sınırını aştı."
                        )

                    file.write(chunk)

            response.close()

            if total < 10_000:
                output_path.unlink(missing_ok=True)
                continue

            title = candidate.get("title", "Bilinmeyen görsel")
            license_url = _metadata_text(
                metadata, "LicenseUrl"
            )

            credit = (
                f"{title} | "
                f"Sanatçı: {artist or 'Belirtilmemiş'} | "
                f"Lisans: {license_name} | "
                f"Lisans bağlantısı: {license_url or 'Wikimedia Commons'}"
            )

            print(f"Lisanslı görsel bulundu: {title}")

            return str(output_path), credit

        except Exception as exc:
            print(f"Görsel adayı atlandı: {exc}")
            continue

    raise RuntimeError(
        f"Uygun lisanslı görsel bulunamadı: {query}"
    )





def download_commons_video(query, index):
    """Farklı sorgularla lisanslı Commons videosu arar."""
    seen = set()

    for search_query in search_variants(query):
        try:
            print(f"Video aranıyor: {search_query}")

            results = commons_search(
                search_query,
                limit=20
            )

            for candidate in results or []:
                title = candidate.get("title", "")

                if not title or title in seen:
                    continue

                seen.add(title)

                try:
                    info_list = candidate.get("imageinfo", [])

                    if not info_list:
                        continue

                    info = info_list[0]
                    metadata = info.get("extmetadata", {})
                    video_url = info.get("url", "")

                    if not video_url.startswith("https://"):
                        continue

                    mime = info.get("mime", "").lower()

                    if not mime.startswith("video/"):
                        continue

                    license_name, artist = _license_details(
                        metadata
                    )

                    if not license_name:
                        continue

                    license_lower = str(
                        license_name
                    ).lower()

                    if not any(
                        item in license_lower
                        for item in (
                            "public domain", "cc0", "cc by"
                        )
                    ):
                        continue

                    if any(
                        item in license_lower
                        for item in (
                            "noncommercial",
                            "non-commercial",
                            "no derivatives",
                            "sharealike",
                            "share-alike",
                            "cc by-sa",
                            "cc by-nc",
                            "cc by-nd",
                        )
                    ):
                        continue

                    if "cc by" in license_lower and not artist:
                        continue

                    response = SESSION.get(
                        video_url,
                        headers=HEADERS,
                        stream=True,
                        timeout=(25, 120)
                    )
                    response.raise_for_status()

                    content_type = response.headers.get(
                        "Content-Type", ""
                    ).lower()

                    if not content_type.startswith("video/"):
                        response.close()
                        continue

                    content_length = int(
                        response.headers.get(
                            "Content-Length", "0"
                        ) or 0
                    )

                    max_bytes = MAX_CLIP_MB * 1024 * 1024

                    if content_length and content_length > max_bytes:
                        response.close()
                        continue

                    extension = os.path.splitext(
                        urlparse(video_url).path
                    )[1].lower()

                    if extension not in (
                        ".mp4", ".webm", ".ogv", ".ogg"
                    ):
                        extension = (
                            ".webm" if "webm" in mime else ".mp4"
                        )

                    output_path = WORK / (
                        f"video_{index}_{len(seen)}{extension}"
                    )

                    total = 0

                    with open(output_path, "wb") as file:
                        for chunk in response.iter_content(
                            1024 * 128
                        ):
                            if not chunk:
                                continue

                            total += len(chunk)

                            if total > max_bytes:
                                raise RuntimeError(
                                    "Video boyut sınırını aştı."
                                )

                            file.write(chunk)

                    response.close()

                    if total < 50_000:
                        output_path.unlink(missing_ok=True)
                        continue

                    # Dosyanın gerçekten video olduğunu FFprobe ile kontrol et.
                    probe = subprocess.run(
                        [
                            "ffprobe",
                            "-v", "error",
                            "-show_entries",
                            "format=duration",
                            "-of", "default=noprint_wrappers=1:nokey=1",
                            str(output_path),
                        ],
                        capture_output=True,
                        text=True
                    )

                    if probe.returncode != 0:
                        output_path.unlink(missing_ok=True)
                        continue

                    duration = float(
                        probe.stdout.strip() or 0
                    )

                    if duration <= 0:
                        output_path.unlink(missing_ok=True)
                        continue

                    print(f"Lisanslı video bulundu: {title}")

                    return str(output_path)

                except Exception as exc:
                    print(f"Video adayı atlandı: {exc}")
                    continue

        except Exception as exc:
            print(f"Video arama başarısız: {exc}")
            continue

    print(
        f"Video bulunamadı: {query}. "
        "Bu sahnede lisanslı görsel kullanılacak."
    )

    return None
    
    
    
def video_quality_score(width, height, duration=0):
    """Dikey Shorts formatına ve çözünürlüğe göre video puanlar."""
    width = int(width or 0)
    height = int(height or 0)
    duration = float(duration or 0)

    if width < 640 or height < 360:
        return -1

    ratio = width / max(height, 1)

    # 9:16 formatına yakınlık
    target_ratio = 9 / 16
    ratio_score = max(
        0,
        100 - abs(ratio - target_ratio) * 100
    )

    resolution_score = min(
        (width * height) / (1080 * 1920) * 100,
        100
    )

    # Çok kısa veya aşırı uzun videoları geriye at.
    duration_score = 20

    if 5 <= duration <= 60:
        duration_score = 40
    elif 2 <= duration <= 120:
        duration_score = 20
    else:
        duration_score = 0

    return (
        ratio_score * 0.35
        + resolution_score * 0.45
        + duration_score * 0.20
    )


def download_video_file(url, output_path):
    """Video dosyasını güvenli boyut sınırıyla indirir."""
    if not url or not url.startswith("https://"):
        return False

    output_path = Path(output_path)
    output_path.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    temporary_path = output_path.with_suffix(
        output_path.suffix + ".part"
    )

    max_bytes = MAX_CLIP_MB * 1024 * 1024

    try:
        response = SESSION.get(
            url,
            headers=HEADERS,
            stream=True,
            timeout=(25, 120)
        )
        response.raise_for_status()

        content_length = int(
            response.headers.get("Content-Length", "0") or 0
        )

        if content_length and content_length > max_bytes:
            response.close()
            return False

        total = 0

        with open(temporary_path, "wb") as file:
            for chunk in response.iter_content(1024 * 128):
                if not chunk:
                    continue

                total += len(chunk)

                if total > max_bytes:
                    raise RuntimeError(
                        "Video boyutu sınırı aşıldı."
                    )

                file.write(chunk)

        response.close()

        if total < 50_000:
            return False

        probe = subprocess.run(
            [
                "ffprobe",
                "-v", "error",
                "-show_entries",
                "format=duration:stream=codec_type,width,height",
                "-of", "json",
                str(temporary_path)
            ],
            capture_output=True,
            text=True,
            timeout=30
        )

        if probe.returncode != 0:
            return False

        probe_data = json.loads(probe.stdout)
        streams = probe_data.get("streams", [])

        if not any(
            stream.get("codec_type") == "video"
            for stream in streams
        ):
            return False

        os.replace(temporary_path, output_path)

        return True

    except Exception as exc:
        print(f"Video indirme hatası: {exc}")
        return False

    finally:
        temporary_path.unlink(missing_ok=True)


def stock_search_queries(query):
    """Arama kalitesini koruyarak sınırlı sorgu üretir."""
    query = str(query or "").strip()

    if not query:
        return []

    queries = [query]

    # Video sorgusunu gereksiz yere genelleştirmeden
    # yalnızca bir alternatif üret.
    cleaned = re.sub(
        r"\b(historical|history|footage|video|4k)\b",
        "",
        query,
        flags=re.I
    )

    cleaned = re.sub(r"\s+", " ", cleaned).strip()

    if cleaned and cleaned.lower() != query.lower():
        queries.append(cleaned)

    return queries[:2]


def search_pexels_video(query, index):
    """Pexels API'den dikey ve yüksek çözünürlüklü video bulur."""
    if not PEXELS_API_KEY:
        print("PEXELS_API_KEY yok, Pexels atlanıyor.")
        return None

    headers = {
        "Authorization": PEXELS_API_KEY
    }

    for search_query in stock_search_queries(query):
        try:
            print(f"Pexels aranıyor: {search_query}")

            response = SESSION.get(
                "https://api.pexels.com/v1/videos/search",
                headers=headers,
                params={
                    "query": search_query,
                    "orientation": "portrait",
                    "size": "medium",
                    "per_page": 20
                },
                timeout=(20, 45)
            )

            response.raise_for_status()
            data = response.json()

            videos = data.get("videos", [])

            ranked = []

            for video in videos:
                duration = video.get("duration", 0)

                for file_info in video.get("video_files", []):
                    width = file_info.get("width", 0)
                    height = file_info.get("height", 0)
                    link = file_info.get("link", "")

                    if not link:
                        continue

                    if file_info.get("file_type") not in (
                        "video/mp4",
                        "video/webm"
                    ):
                        continue

                    score = video_quality_score(
                        width,
                        height,
                        duration
                    )

                    if score < 35:
                        continue

                    ranked.append((
                        score,
                        video,
                        file_info
                    ))

            ranked.sort(
                key=lambda item: item[0],
                reverse=True
            )

            for score, video, file_info in ranked[:8]:
                output_path = WORK / (
                    f"pexels_{index}_{video.get('id')}.mp4"
                )

                if download_video_file(
                    file_info["link"],
                    output_path
                ):
                    photographer = video.get(
                        "user", {}
                    ).get("name", "Bilinmeyen")

                    page_url = video.get("url", "")

                    credit = (
                        f"Pexels video | "
                        f"Katkı sağlayan: {photographer} | "
                        f"Video: {page_url} | "
                        f"Kaynak: https://www.pexels.com"
                    )

                    print(
                        f"Pexels videosu bulundu. "
                        f"Kalite puanı: {score:.1f}"
                    )

                    return str(output_path), credit

        except Exception as exc:
            print(f"Pexels arama hatası: {exc}")

    return None


def pixabay_cache_path(query):
    key = hashlib.sha256(
        query.lower().encode("utf-8")
    ).hexdigest()

    return CACHE_DIR / f"pixabay_{key}.json"


def search_pixabay_cached(query):
    """Pixabay API yanıtını 24 saat saklar."""
    cache_path = pixabay_cache_path(query)

    if cache_path.exists():
        try:
            cached = json.loads(
                cache_path.read_text(encoding="utf-8")
            )

            age = time.time() - cached.get("saved_at", 0)

            if age < 86400:
                print("Pixabay önbelleği kullanılıyor.")
                return cached.get("data", {})

        except Exception:
            pass

    response = SESSION.get(
        "https://pixabay.com/api/videos/",
        params={
            "key": PIXABAY_API_KEY,
            "q": query,
            "lang": "en",
            "video_type": "film",
            "per_page": 20,
            "safesearch": "true"
        },
        timeout=(20, 45)
    )

    response.raise_for_status()
    data = response.json()

    cache_path.write_text(
        json.dumps({
            "saved_at": time.time(),
            "data": data
        }, ensure_ascii=False),
        encoding="utf-8"
    )

    return data


def search_pixabay_video(query, index):
    """Pixabay'den uygun çözünürlükte gerçek video arar."""
    if not PIXABAY_API_KEY:
        print("PIXABAY_API_KEY yok, Pixabay atlanıyor.")
        return None

    for search_query in stock_search_queries(query):
        try:
            print(f"Pixabay aranıyor: {search_query}")

            data = search_pixabay_cached(search_query)

            ranked = []

            for video in data.get("hits", []):
                duration = video.get("duration", 0)
                files = video.get("videos", {})

                for quality_name, file_info in files.items():
                    link = file_info.get("url", "")

                    if not link:
                        continue

                    width = file_info.get("width", 0)
                    height = file_info.get("height", 0)

                    score = video_quality_score(
                        width,
                        height,
                        duration
                    )

                    if score < 35:
                        continue

                    ranked.append((
                        score,
                        video,
                        quality_name,
                        file_info
                    ))

            ranked.sort(
                key=lambda item: item[0],
                reverse=True
            )

            for score, video, quality, file_info in ranked[:8]:
                output_path = WORK / (
                    f"pixabay_{index}_{video.get('id')}.mp4"
                )

                if download_video_file(
                    file_info["url"],
                    output_path
                ):
                    contributor = video.get(
                        "user", "Bilinmeyen"
                    )

                    page_url = video.get("pageURL", "")

                    credit = (
                        f"Pixabay video | "
                        f"Katkı sağlayan: {contributor} | "
                        f"Video: {page_url} | "
                        f"Kaynak: https://pixabay.com"
                    )

                    print(
                        f"Pixabay videosu bulundu. "
                        f"Kalite puanı: {score:.1f}"
                    )

                    return str(output_path), credit

        except Exception as exc:
            print(f"Pixabay arama hatası: {exc}")

    return None


def download_stock_video(query, index):
    """Stok video kaynaklarını sırayla dener."""
    providers = [
        ("Pexels", search_pexels_video),
        ("Pixabay", search_pixabay_video)
    ]

    for provider_name, provider_function in providers:
        print(f"\n{provider_name} video kaynağı deneniyor...")

        try:
            result = provider_function(query, index)

            if result:
                return result

        except Exception as exc:
            print(
                f"{provider_name} başarısız: {exc}"
            )

    return None




def make_scene_from_clip(clip_path, output_path, duration):
    """Kaynak klibi dikey videoya kırp, süreye göre döngüle/kısalt ve normalize et."""
    vf = (
        f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase,"
        f"crop={WIDTH}:{HEIGHT},fps={FPS},trim=duration={duration:.3f},"
        f"setpts=PTS-STARTPTS,fade=t=in:st=0:d=0.22,"
        f"fade=t=out:st={max(0, duration-0.28):.3f}:d=0.25,format=yuv420p"
    )
    run([
        "ffmpeg", "-y", "-stream_loop", "-1", "-i", str(clip_path),
        "-vf", vf, "-t", f"{duration:.3f}", "-an", "-c:v", "libx264",
        "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p", str(output_path)
    ])


def verify_sources(sources):
    """Kaynakları yeniden dener; en az iki erişilebilir kaynak ister."""
    verified = []
    seen = set()

    retry_delays = [2, 5, 10]

    for item in sources or []:
        if isinstance(item, str):
            item = {
                "title": item,
                "url": item
            }

        title = str(item.get("title", "")).strip()
        url = str(item.get("url", "")).strip()

        if not url or url in seen:
            continue

        seen.add(url)

        parsed = urlparse(url)

        if parsed.scheme != "https" or not parsed.netloc:
            print(f"Geçersiz kaynak adresi: {url}")
            continue

        for attempt, delay in enumerate(
            retry_delays,
            start=1
        ):
            try:
                print(
                    f"Kaynak kontrolü "
                    f"({attempt}/{len(retry_delays)}): {url}"
                )

                response = SESSION.get(
                    url,
                    headers={
                        **HEADERS,
                        "Accept": (
                            "text/html,application/xhtml+xml,"
                            "application/pdf;q=0.9,*/*;q=0.8"
                        )
                    },
                    timeout=(15, 30),
                    allow_redirects=True,
                    stream=True
                )

                status = response.status_code
                content_type = response.headers.get(
                    "Content-Type", ""
                ).lower()

                final_url = response.url
                final_parsed = urlparse(final_url)

                valid_status = 200 <= status < 400
                valid_scheme = (
                    final_parsed.scheme == "https"
                    and bool(final_parsed.netloc)
                )

                valid_type = (
                    "text/html" in content_type
                    or "application/xhtml+xml" in content_type
                    or "application/pdf" in content_type
                    or not content_type
                )

                if (
                    valid_status
                    and valid_scheme
                    and valid_type
                ):
                    verified.append({
                        **item,
                        "title": title or final_url,
                        "url": final_url
                    })

                    response.close()
                    print("Kaynak erişilebilir.")
                    break

                print(
                    f"Kaynak uygun değil: "
                    f"HTTP {status}, {content_type}"
                )

                response.close()
                break

            except requests.exceptions.RequestException as exc:
                print(f"Kaynak bağlantı hatası: {exc}")

                if attempt < len(retry_delays):
                    time.sleep(delay)

            except Exception as exc:
                print(f"Kaynak kontrol hatası: {exc}")
                break

    # Aynı URL'leri tekrar sayma.
    unique = []
    unique_urls = set()

    for item in verified:
        url = item.get("url")

        if url and url not in unique_urls:
            unique_urls.add(url)
            unique.append(item)

    if len(unique) < 2:
        raise RuntimeError(
            "En az iki doğrulanabilir kaynak gerekli. "
            f"Bulunan kaynak sayısı: {len(unique)}. "
            "Hikâyedeki kaynak URL'lerini kontrol et."
        )

    print(f"Doğrulanan kaynak sayısı: {len(unique)}")

    return unique




def make_voice(text, output_path):
    """Önce Edge TTS, sonra yerel espeak motorunu dener."""
    output_path = Path(output_path)
    output_path.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    text = str(text or "").strip()

    if not text:
        raise RuntimeError("Ses metni boş.")

    # 1. Öncelik: Edge TTS
    for attempt in range(1, 4):
        try:
            print(
                f"Edge TTS deneniyor "
                f"({attempt}/3)..."
            )

            async def generate():
                communicate = edge_tts.Communicate(
                    text,
                    VOICE
                )
                await communicate.save(str(output_path))

            asyncio.run(generate())

            if (
                output_path.exists()
                and output_path.stat().st_size > 1000
            ):
                print("Edge TTS başarılı.")
                return str(output_path)

            output_path.unlink(missing_ok=True)

        except Exception as exc:
            print(f"Edge TTS hatası: {exc}")

            output_path.unlink(missing_ok=True)

            if attempt < 3:
                time.sleep(attempt * 3)

    # 2. Alternatif: Yerel espeak / espeak-ng
    engine = (
        shutil.which("espeak-ng")
        or shutil.which("espeak")
    )

    if engine:
        print("Yerel ses motoruna geçiliyor...")

        temporary_wav = WORK / (
            output_path.stem + "_fallback.wav"
        )

        try:
            result = subprocess.run(
                [
                    engine,
                    "-v", "tr",
                    "-s", "155",
                    "-w", str(temporary_wav),
                    text
                ],
                capture_output=True,
                text=True,
                timeout=120
            )

            if (
                result.returncode == 0
                and temporary_wav.exists()
                and temporary_wav.stat().st_size > 1000
            ):
                run([
                    "ffmpeg",
                    "-y",
                    "-i", str(temporary_wav),
                    str(output_path)
                ])

                temporary_wav.unlink(missing_ok=True)

                if output_path.exists():
                    print("Yerel ses üretimi başarılı.")
                    return str(output_path)

        except Exception as exc:
            print(f"Yerel ses motoru başarısız: {exc}")

        finally:
            temporary_wav.unlink(missing_ok=True)

    raise RuntimeError(
        "Edge TTS ve yerel ses motoru başarısız oldu. "
        "Ses dosyası üretilemedi."
    )



def media_duration(path):
    value = run([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(path)
    ])
    return float(value)


def make_scene_video(image_path, audio_path, output_path, duration, number, camera="push-in"):
    frames = max(1, math.ceil(duration * FPS))
    fade_out_start = max(0, duration - 0.28)
    # Gemini'nin sahne için seçtiği kamera hareketiyle yavaş Ken Burns.
    camera = str(camera or "push-in").lower()
    if camera == "pull-out":
        zoom = "max(1.12-on/1500,1.0)"
    elif camera == "pan-left":
        zoom = "1.10"
    elif camera == "pan-right":
        zoom = "1.10"
    else:
        zoom = "min(1+on/1500,1.12)"
    if camera == "pan-left":
        xpos = "(iw-iw/zoom)*(1-on/900)"
    elif camera == "pan-right":
        xpos = "(iw-iw/zoom)*on/900"
    else:
        xpos = "iw/2-(iw/zoom/2)"
    vf = (
        f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase,"
        f"crop={WIDTH}:{HEIGHT},"
        f"zoompan=z='{zoom}':d=1:"
        f"x='{xpos}':y='ih/2-(ih/zoom/2)':"
        f"s={WIDTH}x{HEIGHT}:fps={FPS},"
        f"trim=duration={duration:.3f},setpts=PTS-STARTPTS,"
        f"fade=t=in:st=0:d=0.22,"
        f"fade=t=out:st={fade_out_start:.3f}:d=0.25,"
        f"format=yuv420p"
    )
    run([
        "ffmpeg", "-y", "-loop", "1", "-framerate", str(FPS), "-i", str(image_path),
        "-i", str(audio_path), "-vf", vf, "-t", f"{duration:.3f}",
        "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-pix_fmt", "yuv420p", str(output_path)
    ])


def srt_time(seconds):
    ms = int(round(seconds * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


def write_subtitles(scene_texts, durations, path):
    """3-4 kelimelik altyazı parçalarını sahne süresine göre yaklaşık dağıt."""
    entries = []
    cursor = 0.0
    number = 1
    for text, duration in zip(scene_texts, durations):
        words = text.strip().split()
        groups = [" ".join(words[i:i + 4]) for i in range(0, len(words), 4)]
        weights = [max(1, len(group.replace(" ", ""))) for group in groups]
        total_weight = sum(weights) or 1
        local = 0.0
        for group, weight in zip(groups, weights):
            span = duration * weight / total_weight
            entries.append(
                f"{number}\n{srt_time(cursor + local)} --> {srt_time(cursor + local + span)}\n{group}\n"
            )
            local += span
            number += 1
        cursor += duration
    path.write_text("\n".join(entries), encoding="utf-8")


def make_description(story, image_credits, verified_sources):
    lines = [
        story.get("description", "").strip(),
        "",
        "Görsel kaynakları ve lisansları:"
    ]
    for i, item in enumerate(image_credits, 1):
        attribution = item["author"]
        if item["credit"]:
            attribution += " | " + item["credit"]
        lines.append(
            f"{i}. {item['title']} — {attribution} — {item['license']} — {item['file_page']}"
        )
    lines += ["", "Araştırma kaynakları:"]
    for source in verified_sources:
        lines.append(f"- {source['title']}: {source['url']}")
    lines += [
        "",
        "Not: Görsel ve klip lisansları Wikimedia Commons dosya sayfasındaki lisans/metadata alanlarından kontrol edilmiştir.",
        "Araştırma kaynaklarının URL erişimi kontrol edilmiştir; bu kontrol içeriklerin her iddiayı doğruladığı anlamına gelmez.",
        "Altyazı zamanlaması kelime uzunluğuna göre yaklaşık dağıtılmıştır; gerçek kelime-zaman damgası değildir."
    ]
    return "\n".join(lines).strip() + "\n"


def main():
    check_tools()
    for folder in (OUT, WORK):
        for item in folder.iterdir():
            if item.is_file():
                item.unlink()
            elif item.is_dir():
                shutil.rmtree(item)

    print("1/6 Gemini ile yemek tarihi senaryosu hazırlanıyor...")
    story = create_story()

    print("2/6 Araştırma kaynaklarının erişimi kontrol ediliyor...")
    sources = verify_sources(story.get("sources", []))

    scene_audios, scene_videos, credits, scene_texts, durations = [], [], [], [], []
    print("3/6 Önce lisanslı hareketli klipler, bulunamazsa fotoğraflar aranıyor...")
    for i, scene in enumerate(story["scenes"], 1):
        audio_path = WORK / f"voice_{i:02d}.mp3"
        asyncio.run(make_voice(scene["narration"], audio_path))
        duration = media_duration(audio_path)
        scene_audios.append(audio_path)
        scene_texts.append(scene["narration"])
        durations.append(duration)
        video_path = WORK / f"scene_{i:02d}.mp4"
        
# 1. Önce Wikimedia Commons videosu
clip = download_commons_video(
    scene.get("video_query", ""),
    index
)

clip_credit = None

# 2. Commons videosu yoksa profesyonel stok videolar
if not clip:
    stock_result = download_stock_video(
        scene.get("video_query", ""),
        index
    )

    if stock_result:
        clip, clip_credit = stock_result

# 3. Video bulunduysa video kullan
if clip:
    if clip_credit:
        credits.append(clip_credit)

    make_scene_from_clip(
        clip,
        scene_video,
        duration
    )

# 4. Bütün video kaynakları başarısızsa son çare görsel
else:
    print(
        "Video kaynaklarının hiçbiri uygun sonuç vermedi. "
        "Son seçenek olarak lisanslı görsel kullanılacak."
    )

    image_path, credit = choose_commons_image(
        scene.get("image_query", ""),
        index
    )

    credits.append(credit)

    make_scene_video(
        image_path,
        scene_video,
        duration
    )



if clip:
    make_scene_from_clip(
        clip,
        scene_video,
        duration
    )
else:
    image_path, credit = choose_commons_image(
        scene.get("image_query", ""),
        index
    )

    credits.append(credit)

    make_scene_video(
        image_path,
        scene_video,
        duration
    )
        clip_result = download_commons_video(scene.get("video_query") or scene["image_query"], i)
        if clip_result:
            clip_path, credit = clip_result
            make_scene_from_clip(clip_path, video_path, duration)
            clip_path.unlink(missing_ok=True)
            credits.append(credit)
            media_label = "hareketli klip"
            
        else:
            image_path, credit = choose_commons_image(scene["image_query"], i)
            credit["media_type"] = "image"
            credits.append(credit)
            make_scene_video(image_path, audio_path, video_path, duration, i, scene.get("camera", "push-in"))
            media_label = "fotoğraf yedeği"
        scene_videos.append(video_path)
        print(f"   Sahne {i}: {credit['title']} [{credit['license']}] - {media_label} - {duration:.1f} sn")

    total = sum(durations)
    if not MIN_SECONDS <= total <= MAX_SECONDS:
        raise RuntimeError(
            f"Seslendirme {total:.1f} saniye oldu. İstenen aralık {MIN_SECONDS}-{MAX_SECONDS} saniye. "
            "Video yanlış uzunlukta yayımlanmasın diye işlem durduruldu."
        )

    print("4/6 Sahne videoları birleştiriliyor...")
    concat_video = WORK / "videos.txt"
    concat_video.write_text(
        "".join(f"file '{p.as_posix()}'\n" for p in scene_videos),
        encoding="utf-8"
    )
    silent_video = WORK / "joined_video.mp4"
    run([
        "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_video),
        "-c", "copy", str(silent_video)
    ])

    concat_audio = WORK / "audios.txt"
    concat_audio.write_text(
        "".join(f"file '{p.as_posix()}'\n" for p in scene_audios),
        encoding="utf-8"
    )
    narration = WORK / "narration.mp3"
    run([
        "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_audio),
        "-c", "copy", str(narration)
    ])

    print("5/6 Senkron altyazılar ekleniyor...")
    srt_path = WORK / "subtitles.srt"
    write_subtitles(scene_texts, durations, srt_path)
    # GitHub Actions Ubuntu imajında DejaVu fontu workflow tarafından kurulur.
    subtitle_filter = (
        "subtitles=" + str(srt_path).replace("\\", "/").replace(":", r"\:")
        + ":force_style='FontName=DejaVu Sans,FontSize=18,PrimaryColour=&H00FFFFFF,"
          "OutlineColour=&H00101010,BorderStyle=1,Outline=3,Shadow=1,"
          "Alignment=2,MarginV=190,Bold=1'"
    )
    final_video = OUT / "video.mp4"
    run([
        "ffmpeg", "-y", "-i", str(silent_video), "-i", str(narration),
        "-vf", subtitle_filter, "-map", "0:v:0", "-map", "1:a:0",
        "-t", f"{total:.3f}", "-c:v", "libx264", "-preset", "veryfast",
        "-crf", "22", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart", str(final_video)
    ])

    print("6/6 Açıklama ve kaynak dosyaları hazırlanıyor...")
    description = make_description(story, credits, sources)
    (OUT / "description.txt").write_text(description, encoding="utf-8")
    source_lines = ["VİDEO ARAŞTIRMA KAYNAKLARI", ""]
    for source in sources:
        source_lines.append(f"{source['title']}\n{source['url']}\n")
    source_lines += ["WIKIMEDIA COMMONS GÖRSEL KAYNAKLARI", ""]
    for item in credits:
        source_lines.append(
            f"{item['title']}\nYükleyen/yaratıcı: {item['author']}\n"
            f"Lisans: {item['license']}\nDosya sayfası: {item['file_page']}\n"
        )
    (OUT / "sources.txt").write_text("\n".join(source_lines), encoding="utf-8")

    print("\nİŞLEM TAMAMLANDI")
    print(f"Başlık: {story.get('title', 'Yemeklerin Tarihi')}")
    print(f"Süre: {total:.1f} saniye")
    print("Çıktılar: output/video.mp4, output/description.txt, output/sources.txt")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"\nHATA: {exc}", file=sys.stderr)
        sys.exit(1)
