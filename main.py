#!/usr/bin/env python3
# Yemeklerin Tarihi - video üretim otomasyonu
# Yalnızca GEMINI_API_KEY kullanır. YouTube OAuth/yükleme kodu yoktur.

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


def choose_commons_image(query, index):
    pages = commons_search(query)
    for page in pages:
        info = (page.get("imageinfo") or [{}])[0]
        meta = info.get("extmetadata", {})
        license_name = license_kind(meta)
        image_url = info.get("thumburl") or info.get("url")
        if not license_name or not image_url:
            continue
        # Sadece Commons'ın sağladığı dosya URL'sini indir.
        try:
            r = SESSION.get(image_url, timeout=60)
            r.raise_for_status()
            if not r.headers.get("content-type", "").lower().startswith("image/"):
                continue
            suffix = Path(urlparse(image_url).path).suffix.lower()
            if suffix not in (".jpg", ".jpeg", ".png", ".webp"):
                suffix = ".jpg"
            path = WORK / f"scene_{index:02d}{suffix}"
            path.write_bytes(r.content)
            if path.stat().st_size < 10_000:
                path.unlink(missing_ok=True)
                continue

            title = page.get("title", "Bilinmeyen dosya").replace("File:", "")
            artist = clean_html(meta.get("Artist", {}).get("value", "Belirtilmemiş"))
            credit = clean_html(meta.get("Credit", {}).get("value", ""))
            attribution = clean_html(meta.get("Attribution", {}).get("value", ""))
            description = clean_html(meta.get("ImageDescription", {}).get("value", ""))
            file_page = "https://commons.wikimedia.org/wiki/" + quote(page.get("title", "").replace(" ", "_"))
            original_url = info.get("descriptionurl", file_page)

            # CC BY için atıf bilgisi yoksa görseli kullanma.
            if license_name.startswith("CC BY") and artist.lower() in ("", "belirtilmemiş", "unknown", "unknown author"):
                path.unlink(missing_ok=True)
                continue

            return path, {
                "title": title,
                "author": artist,
                "credit": credit,
                "attribution": attribution,
                "description": description,
                "license": license_name,
                "file_page": file_page,
                "source_url": original_url
            }
        except requests.RequestException:
            continue
    raise RuntimeError(
        f"Wikimedia Commons üzerinde lisansı doğrulanmış uygun görsel bulunamadı: {query!r}. "
        "Telif riski almamak için bu sahnede başka lisanslı görsel kullanılmadı."
    )



def download_commons_video(query, index):
    """Lisansı kabul edilen Commons video dosyası indir; bulunamazsa None döndür."""
    for page in commons_search(query, limit=20):
        info = (page.get("imageinfo") or [{}])[0]
        mime = str(info.get("mime", "")).lower()
        video_url = info.get("url", "")
        ext = Path(urlparse(video_url).path).suffix.lower()
        if not (mime.startswith("video/") or ext in (".webm", ".ogv", ".ogg", ".mp4", ".mov")):
            continue
        meta = info.get("extmetadata", {})
        license_name = license_kind(meta)
        if not license_name or not video_url:
            continue
        try:
            with SESSION.get(video_url, timeout=(20, 90), stream=True) as response:
                response.raise_for_status()
                length = int(response.headers.get("content-length", "0") or 0)
                if length and length > MAX_CLIP_BYTES:
                    continue
                path = WORK / f"source_clip_{index:02d}{ext or '.webm'}"
                written = 0
                with path.open("wb") as f:
                    for chunk in response.iter_content(1024 * 1024):
                        if not chunk:
                            continue
                        written += len(chunk)
                        if written > MAX_CLIP_BYTES:
                            raise ValueError("Video dosyası 120 MB sınırını aştı")
                        f.write(chunk)
            if path.stat().st_size < 20_000:
                path.unlink(missing_ok=True)
                continue
            title = page.get("title", "Bilinmeyen dosya").replace("File:", "")
            artist = clean_html(meta.get("Artist", {}).get("value", "Belirtilmemiş"))
            credit = clean_html(meta.get("Credit", {}).get("value", ""))
            if license_name.startswith("CC BY") and artist.lower() in ("", "belirtilmemiş", "unknown", "unknown author"):
                path.unlink(missing_ok=True)
                continue
            file_page = "https://commons.wikimedia.org/wiki/" + quote(page.get("title", "").replace(" ", "_"))
            return path, {
                "title": title, "author": artist, "credit": credit,
                "attribution": clean_html(meta.get("Attribution", {}).get("value", "")),
                "description": clean_html(meta.get("ImageDescription", {}).get("value", "")),
                "license": license_name, "file_page": file_page,
                "source_url": info.get("descriptionurl", file_page), "media_type": "video"
            }
        except (requests.RequestException, OSError, ValueError):
            continue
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
    verified = []
    for item in sources or []:
        title = str(item.get("title", "")).strip()
        url = str(item.get("url", "")).strip()
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.netloc:
            continue
        try:
            # GET kullanımı bazı sitelerde HEAD engelini aşar; içerik indirilmez.
            r = SESSION.get(url, timeout=25, stream=True, allow_redirects=True)
            ok = 200 <= r.status_code < 400
            content_type = r.headers.get("content-type", "").lower()
            r.close()
            if ok and ("text/html" in content_type or "application/xhtml" in content_type or not content_type):
                verified.append({"title": title or parsed.netloc, "url": r.url})
        except requests.RequestException:
            continue
    if len(verified) < 2:
        raise RuntimeError(
            "Gemini'nin verdiği kaynaklardan en az ikisi erişilebilir ve web sayfası olarak doğrulanamadı. "
            "Yanlış kaynak göstermemek için video üretimi durduruldu."
        )
    return verified


async def make_voice(text, output_path):
    communicate = edge_tts.Communicate(text=text, voice=VOICE, rate="+3%", volume="+0%")
    await communicate.save(str(output_path))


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
