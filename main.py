#!/usr/bin/env python3
# Yemeklerin Tarihi - video üretim otomasyonu
# Yalnızca GEMINI_API_KEY kullanır. YouTube OAuth/yükleme kodu yoktur.

import asyncio
import json
import math
import os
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
MIN_SECONDS, MAX_SECONDS = 30, 60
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




def gemini_json(prompt):
    if not GEMINI_API_KEY:
        raise RuntimeError(
            "GEMINI_API_KEY bulunamadı. GitHub Secrets içine eklemelisin."
        )

    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
    )

    payload = {
        "contents": [
            {"role": "user", "parts": [{"text": prompt}]}
        ],
        "generationConfig": {
            "temperature": 0.75,
            "responseMimeType": "application/json"
        }
    }

    waits = [20, 45, 90]

    for attempt in range(4):
        try:
            print(f"Gemini isteği: {attempt + 1}/4")

            response = SESSION.post(
                url,
                json=payload,
                timeout=(20, 180)
            )

            if response.status_code == 200:
                try:
                    data = response.json()
                finally:
                    response.close()

                raw = data["candidates"][0]["content"]["parts"][0]["text"]
                return json.loads(raw)

            status = response.status_code
            error_text = response.text[:1800]
            response.close()

            if status not in (429, 500, 502, 503, 504):
                raise RuntimeError(
                    f"Gemini API hatası ({status}): {error_text}"
                )

            if attempt == 3:
                raise RuntimeError(
                    f"Gemini 4 denemede de başarısız ({status}): "
                    f"{error_text}"
                )

            wait = waits[attempt]
            print(f"Gemini geçici hata ({status}). {wait} saniye beklenecek.")
            time.sleep(wait)

        except (
            requests.exceptions.Timeout,
            requests.exceptions.ConnectionError
        ) as exc:
            if attempt == 3:
                raise RuntimeError(
                    f"Gemini bağlantısı 4 denemede başarısız: {exc}"
                ) from exc

            wait = waits[attempt]
            print(f"Bağlantı hatası. {wait} saniye sonra tekrar denenecek.")
            time.sleep(wait)

        except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
            raise RuntimeError(
                f"Gemini geçerli JSON döndürmedi: {exc}"
            ) from exc

    raise RuntimeError("Gemini isteği tamamlanamadı.")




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
      "image_query": "Wikimedia Commons için İngilizce, somut görsel arama terimi"
    }}
  ],
  "sources": [
    {{"title": "kaynak başlığı", "url": "https://..."}}
  ]
}}

Kurallar:
- 6 ila 8 sahne üret.
- Toplam seslendirme yaklaşık 75-115 Türkçe kelime olsun; normal konuşma hızında 30-60 saniye hedefle.
- İlk sahne merak uyandırsın; son sahne kısa ve akılda kalıcı bitsin.
- Her sahne tek bir görsel fikri anlatsın.

KAYNAK SEÇİMİ KURALLARI:

- Öncelikle bot erişimini genellikle engellemeyen,
  herkese açık ve doğrudan açılabilen web sayfalarını seç.
- Üniversiteler, müzeler, devlet kurumları,
  açık akademik arşivler ve açık erişimli yayınları tercih et.
- Britannica gibi otomatik erişimi kısıtlayabilen
  siteleri mümkünse tercih etme.
- Giriş, üyelik veya ücretli abonelik gerektiren
  kaynakları kullanma.
- Kaynak URL'si doğrudan ilgili makaleye gitmeli.
- Ana sayfa, arama sonucu veya uydurma URL verme.
- Kaynakların tarihsel iddiaları gerçekten desteklediğinden emin ol.
- Her kaynak için gerçek başlık ve tam URL ver.
- Emin olmadığın kaynağı ekleme.
- En az 30 farklı güvenilir tarih/akademik/müze kaynağı ver.
- Her kaynak için doğrudan makale URL'si kullan.
- Bot erişimine açık, herkese açık sayfaları tercih et.
- Üyelik veya ücret gerektiren kaynakları tercih etme.
- Görsel arama terimleri İngilizce olsun; tarihî eser, yemek, eski fotoğraf veya üretim süreci gibi somut şeyleri tarif etsin.
- Kaynak URL'leri mümkünse kurumsal, müze, üniversite veya saygın ansiklopedi sayfaları olsun.
- Kaynaklar görsel lisansı değildir; görsellerin lisansı ayrıca doğrulanacaktır.
- ShareAlike, NonCommercial, NoDerivatives lisanslarını kabul etme.
- Yalnızca CC BY lisansı; sürüm belirtilmiş olmalı.
- Yalnızca Public Domain, CC0 ve CC BY (SA olmayan) lisansları kabul et.
"""
    story = gemini_json(prompt)
    if not isinstance(story.get("scenes"), list) or not 5 <= len(story["scenes"]) <= 9:
        raise RuntimeError("Gemini 5-9 arası sahne üretmedi. Yeniden çalıştır.")
    for i, scene in enumerate(story["scenes"], 1):
        if not scene.get("narration") or not scene.get("image_query"):
            raise RuntimeError(f"{i}. sahnede anlatım veya görsel arama terimi eksik.")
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



# Aynı çalıştırmada aynı Wikimedia görselini tekrar kullanma.
USED_COMMONS_IMAGES = set()


def commons_search(query, limit=4, offset=0):
    params = {
        "action": "query",
        "format": "json",
        "generator": "search",
        "gsrsearch": query,
        "gsrnamespace": 6,
        "gsrlimit": limit,
        "gsroffset": offset,
        "indexpageids": 1,
        "prop": "imageinfo",
        "iiprop": "url|extmetadata",
        "iiurlwidth": 1400
    }

    response = SESSION.get(
        WIKIMEDIA_API,
        params=params,
        timeout=45
    )
    response.raise_for_status()

    data = response.json().get("query", {})
    pages = data.get("pages", {})
    pageids = data.get("pageids", [])

    return [
        pages[pageid]
        for pageid in pageids
        if pageid in pages
    ]

def clean_html(value):
    value = re.sub(r"<[^>]+>", " ", str(value or ""))
    return re.sub(r"\s+", " ", value).strip()
    
    

def choose_commons_image(query, index):
    max_rounds = 20
    candidates_per_round = 4

    for round_number in range(max_rounds):
        offset = round_number * candidates_per_round

        print(
            f"  Görsel arama turu {round_number + 1}/{max_rounds}: "
            f"{query}"
        )

        try:
            pages = commons_search(
                query,
                limit=candidates_per_round,
                offset=offset
            )
        except requests.RequestException as exc:
            print(f"  Wikimedia arama hatası: {exc}")
            continue

        if not pages:
            print("  Bu turda yeni görsel adayı bulunamadı.")
            continue

        for page in pages:
            title = page.get("title", "Bilinmeyen dosya")
            image_id = page.get("pageid", title)

            if image_id in USED_COMMONS_IMAGES:
                print(f"  Tekrarlanan görsel atlandı: {title}")
                continue

            info = (page.get("imageinfo") or [{}])[0]
            meta = info.get("extmetadata", {})

            # Önce lisans kontrolü, sonra indirme.
            license_name = license_kind(meta)
            image_url = info.get("thumburl") or info.get("url")

            if not license_name:
                print(f"  Uygun olmayan lisans: {title}")
                continue

            if not image_url:
                print(f"  Görsel adresi bulunamadı: {title}")
                continue

            artist = clean_html(
                meta.get("Artist", {}).get(
                    "value", "Belirtilmemiş"
                )
            )

            credit = clean_html(
                meta.get("Credit", {}).get("value", "")
            )

            attribution = clean_html(
                meta.get("Attribution", {}).get("value", "")
            )

            description = clean_html(
                meta.get("ImageDescription", {}).get("value", "")
            )

            # CC BY görsellerinde eser sahibinin bilgisi zorunlu.
            if license_name.startswith("CC BY") and artist.lower() in (
                "", "belirtilmemiş", "unknown", "unknown author"
            ):
                print(f"  Eser sahibi bilgisi eksik: {title}")
                continue

            path = None

            try:
                response = SESSION.get(
                    image_url,
                    timeout=60
                )
                response.raise_for_status()

                if not response.headers.get(
                    "content-type", ""
                ).lower().startswith("image/"):
                    print(f"  Geçersiz görsel dosyası: {title}")
                    continue

                suffix = Path(
                    urlparse(image_url).path
                ).suffix.lower()

                if suffix not in (
                    ".jpg", ".jpeg", ".png", ".webp"
                ):
                    suffix = ".jpg"

                path = WORK / f"scene_{index:02d}{suffix}"
                path.write_bytes(response.content)

                if path.stat().st_size < 10_000:
                    path.unlink(missing_ok=True)
                    print(f"  Dosya boyutu yetersiz: {title}")
                    continue

                file_page = (
                    "https://commons.wikimedia.org/wiki/"
                    + quote(title.replace(" ", "_"))
                )

                original_url = info.get(
                    "descriptionurl", file_page
                )

                USED_COMMONS_IMAGES.add(image_id)

                print(
                    f"  Görsel bulundu: {title} "
                    f"[{license_name}]"
                )

                return path, {
                    "title": title.replace("File:", ""),
                    "author": artist,
                    "credit": credit,
                    "attribution": attribution,
                    "description": description,
                    "license": license_name,
                    "file_page": file_page,
                    "source_url": original_url
                }

            except requests.RequestException as exc:
                if path:
                    path.unlink(missing_ok=True)

                print(f"  Görsel indirilemedi: {exc}")
                continue

            except OSError as exc:
                if path:
                    path.unlink(missing_ok=True)

                print(f"  Dosya işlemi başarısız: {exc}")
                continue

    raise RuntimeError(
        f"{max_rounds} arama turunda uygun görsel bulunamadı: "
        f"{query!r}. Sahne atlanmadı; video üretimi durduruldu."
    )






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



def verify_sources(sources):
    verified = []

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,*/*"
    }

    for item in sources or []:
        title = str(item.get("title", "")).strip()
        url = str(item.get("url", "")).strip()

        parsed = urlparse(url)

        if parsed.scheme != "https" or not parsed.netloc:
            print(f"KAYNAK REDDEDİLDİ: Geçersiz URL: {url}")
            continue

        for attempt in range(2):
            try:
                print(f"Kaynak kontrolü: {title or url}")

                r = SESSION.get(
                    url,
                    headers=headers,
                    timeout=(15, 35),
                    stream=True,
                    allow_redirects=True
                )

                status = r.status_code
                content_type = r.headers.get(
                    "content-type", ""
                ).lower()
                final_url = r.url

                r.close()

                if not 200 <= status < 400:
                    print(f"RED: HTTP {status} - {url}")

                    if status in (429, 500, 502, 503, 504) and attempt == 0:
                        time.sleep(5)
                        continue

                    break

                if not (
                    "text/html" in content_type
                    or "application/xhtml" in content_type
                ):
                    print(
                        f"RED: Web sayfası değil. "
                        f"Content-Type: {content_type} - {url}"
                    )
                    break

                verified.append({
                    "title": title or parsed.netloc,
                    "url": final_url
                })

                print(f"DOĞRULANDI: {title or final_url}")
                break

            except requests.RequestException as exc:
                print(f"BAĞLANTI HATASI: {url} - {exc}")

                if attempt == 0:
                    time.sleep(5)
                else:
                    print(f"KAYNAK ATLANDI: {url}")

    print(
        f"\nKaynak kontrolü tamamlandı: "
        f"{len(verified)} kaynak doğrulandı."
    )

    if len(verified) < 2:
        raise RuntimeError(
            f"Yalnızca {len(verified)} kaynak doğrulandı. "
            "En az 2 erişilebilir web sayfası gerekiyor."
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


def make_scene_video(image_path, audio_path, output_path, duration, number):
    frames = max(1, math.ceil(duration * FPS))
    fade_out_start = max(0, duration - 0.28)
    # Dikey kadraj + yavaş Ken Burns zoom; her sahne siyaha kısa fade ile bağlanır.
    vf = (
        f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase,"
        f"crop={WIDTH}:{HEIGHT},"
        f"zoompan=z='min(zoom+0.0007,1.12)':d=1:"
        f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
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
    entries = []
    cursor = 0.0
    number = 1
    for text, duration in zip(scene_texts, durations):
        # Altyazı sahne anlatımıyla aynı zaman aralığında görünür.
        entries.append(
            f"{number}\n{srt_time(cursor)} --> {srt_time(cursor + duration)}\n{text.strip()}\n"
        )
        cursor += duration
        number += 1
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
        "Not: Görsel lisansları Wikimedia Commons dosya sayfasındaki lisans/metadata alanlarından kontrol edilmiştir.",
        "Kaynak URL'lerinin erişilebilirliği üretim sırasında kontrol edilmiştir."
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
    print("3/6 Wikimedia Commons görselleri ve lisansları kontrol ediliyor...")
    for i, scene in enumerate(story["scenes"], 1):
        image_path, credit = choose_commons_image(scene["image_query"], i)
        credits.append(credit)
        audio_path = WORK / f"voice_{i:02d}.mp3"
        asyncio.run(make_voice(scene["narration"], audio_path))
        duration = media_duration(audio_path)
        scene_audios.append(audio_path)
        scene_texts.append(scene["narration"])
        durations.append(duration)
        video_path = WORK / f"scene_{i:02d}.mp4"
        make_scene_video(image_path, audio_path, video_path, duration, i)
        scene_videos.append(video_path)
        print(f"   Sahne {i}: {credit['title']} [{credit['license']}] - {duration:.1f} sn")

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
          "Alignment=2,MarginV=150,Bold=1'"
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
