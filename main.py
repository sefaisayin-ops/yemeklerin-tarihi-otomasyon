
import os
import re
import json
import html
import asyncio
import requests
import edge_tts
import subprocess
from pathlib import Path
from datetime import timedelta
from PIL import Image, ImageDraw, ImageFont
from io import BytesIO

API_KEY = os.getenv("GEMINI_API_KEY")
CLIENT_ID = os.getenv("YOUTUBE_CLIENT_ID")
CLIENT_SECRET = os.getenv("YOUTUBE_CLIENT_SECRET")
REFRESH_TOKEN = os.getenv("YOUTUBE_REFRESH_TOKEN")

API_URL = "https://generativelanguage.googleapis.com/v1beta"
MODEL_CANDIDATES = ["gemini-3.5-flash-lite"]
VOICE = "tr-TR-AhmetNeural"
WIKIMEDIA_API = "https://commons.wikimedia.org/w/api.php"

HEADERS = {
    "User-Agent": "YemeklerinTarihiBot/1.0 (YouTube Shorts automation)"
}


def clean_text(value):
    value = html.unescape(str(value or ""))
    value = re.sub(r"<[^>]+>", "", value)
    return re.sub(r"\s+", " ", value).strip()


def get_available_model():
    print("Gemini modelleri kontrol ediliyor...")

    response = requests.get(
        f"{API_URL}/models",
        headers={"x-goog-api-key": API_KEY},
        timeout=30
    )
    response.raise_for_status()

    available = {
        item.get("name", "").replace("models/", "")
        for item in response.json().get("models", [])
        if "generateContent" in item.get("supportedGenerationMethods", [])
    }

    for candidate in MODEL_CANDIDATES:
        if candidate in available:
            print("Model:", candidate)
            return candidate

    raise RuntimeError("Uygun Gemini modeli bulunamadı.")


def generate_content(model):
    prompt = """
Yemeklerin Tarihi adlı Türkçe YouTube Shorts kanalı için
ilginç bir yemeğin tarihini anlatan video hazırla.

Kurallar:
- Seslendirme 40-50 saniye olsun.
- Gerçek ve doğrulanabilir tarihî bilgiler kullan.
- Uydurma bilgi verme.
- İlk cümle çok merak uyandırıcı olsun.
- Eğlenceli ve akıcı Türkçe kullan.
- Son cümlede izleyiciye soru sor.
- 5 farklı sahne için İngilizce görsel arama ifadeleri yaz.
- Görsel ifadeleri yemeğin kendisini, tarihî dönemini veya
  hazırlanışını göstermeye uygun olsun.

JSON alanları:
title: kısa Türkçe video başlığı
narration: Türkçe seslendirme metni
scenes: 5 adet İngilizce görsel arama ifadesi
"""

    response = requests.post(
        f"{API_URL}/models/{model}:generateContent",
        headers={
            "x-goog-api-key": API_KEY,
            "Content-Type": "application/json"
        },
        json={
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "responseSchema": {
                    "type": "OBJECT",
                    "properties": {
                        "title": {"type": "STRING"},
                        "narration": {"type": "STRING"},
                        "scenes": {
                            "type": "ARRAY",
                            "items": {"type": "STRING"}
                        }
                    },
                    "required": ["title", "narration", "scenes"]
                }
            }
        },
        timeout=90
    )

    if not response.ok:
        raise RuntimeError(
            f"Gemini hatası: {response.status_code} "
            f"{response.text[:1200]}"
        )

    data = response.json()
    text = data["candidates"][0]["content"]["parts"][0]["text"]
    result = json.loads(re.sub(r"```json|```", "", text).strip())

    if not result.get("title") or not result.get("narration"):
        raise RuntimeError("Gemini başlık veya seslendirme üretmedi.")

    scenes = result.get("scenes", [])
    if len(scenes) < 5:
        raise RuntimeError("Gemini 5 görsel sahnesi üretmedi.")

    result["scenes"] = scenes[:5]
    return result


def find_commons_image(query):
    print("Görsel aranıyor:", query)

    response = requests.get(
        WIKIMEDIA_API,
        headers=HEADERS,
        params={
            "action": "query",
            "generator": "search",
            "gsrsearch": f"filetype:bitmap {query}",
            "gsrnamespace": 6,
            "gsrlimit": 8,
            "prop": "imageinfo",
            "iiprop": "url|extmetadata",
            "iiurlwidth": 1200,
            "format": "json"
        },
        timeout=40
    )
    response.raise_for_status()

    pages = response.json().get("query", {}).get("pages", {})

    for page in pages.values():
        info_list = page.get("imageinfo", [])
        if not info_list:
            continue

        info = info_list[0]
        metadata = info.get("extmetadata", {})

        license_name = clean_text(
            metadata.get("LicenseShortName", {}).get("value", "")
        )
        license_url = clean_text(
            metadata.get("LicenseUrl", {}).get("value", "")
        )
        artist = clean_text(
            metadata.get("Artist", {}).get("value", "")
        )
        credit = clean_text(
            metadata.get("Credit", {}).get("value", "")
        )

        # Lisans bilgisi olmayan görseli kullanma.
        if not license_name or not license_url:
            continue

        image_url = info.get("thumburl") or info.get("url")
        if not image_url:
            continue

        return {
            "url": image_url,
            "file_page": info.get("descriptionurl", ""),
            "author": artist or credit or "Yazar belirtilmemiş",
            "license": license_name,
            "license_url": license_url
        }

    return None


def create_fallback_image(path, title):
    image = Image.new("RGB", (1080, 1920), "#20252e")
    draw = ImageDraw.Draw(image)

    try:
        font = ImageFont.truetype(
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            65
        )
    except OSError:
        font = ImageFont.load_default()

    draw.text((65, 180), "YEMEKLERİN TARİHİ", fill="#f5bd60")
    draw.text((65, 800), title[:45], fill="white", font=font)
    image.save(path)


def download_scene(query, index):
    result = find_commons_image(query)

    if not result:
        print("Uygun lisanslı görsel bulunamadı.")
        path = f"scene_{index}.jpg"
        create_fallback_image(path, query)
        return path, None

    try:
        response = requests.get(
            result["url"],
            headers=HEADERS,
            timeout=45
        )
        response.raise_for_status()

        image = Image.open(BytesIO(response.content)).convert("RGB")
        image.save(f"scene_{index}.jpg", quality=92)

        return f"scene_{index}.jpg", result

    except Exception as error:
        print("Görsel indirilemedi:", error)
        path = f"scene_{index}.jpg"
        create_fallback_image(path, query)
        return path, None


async def create_voice(text):
    print("Türkçe ses hazırlanıyor...")

    voice = edge_tts.Communicate(
        text,
        VOICE,
        rate="+5%"
    )
    await voice.save("voice.mp3")


def get_audio_duration():
    result = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            "voice.mp3"
        ],
        capture_output=True,
        text=True,
        check=True
    )
    return float(result.stdout.strip())


def timestamp(seconds):
    milliseconds = int(seconds * 1000)
    hours = milliseconds // 3600000
    minutes = (milliseconds % 3600000) // 60000
    seconds_part = (milliseconds % 60000) // 1000
    millis = milliseconds % 1000

    return (
        f"{hours:02}:{minutes:02}:"
        f"{seconds_part:02},{millis:03}"
    )


def create_subtitles(text, duration):
    words = text.split()
    groups = []
    current = []

    for word in words:
        current.append(word)
        if len(current) >= 7:
            groups.append(" ".join(current))
            current = []

    if current:
        groups.append(" ".join(current))

    total_chars = sum(len(group) for group in groups)
    current_time = 0
    entries = []

    for index, group in enumerate(groups, start=1):
        part_duration = duration * len(group) / max(total_chars, 1)
        start = current_time
        end = min(duration, start + part_duration)
        current_time = end

        entries.append(
            f"{index}\n"
            f"{timestamp(start)} --> {timestamp(end)}\n"
            f"{group}\n"
        )

    Path("captions.srt").write_text(
        "\n".join(entries),
        encoding="utf-8"
    )


def create_video(image_paths, duration):
    print("Hareketli video ve altyazılar hazırlanıyor...")

    scene_duration = duration / len(image_paths)
    command = ["ffmpeg", "-y"]

    for path in image_paths:
        command += [
            "-loop", "1",
            "-framerate", "30",
            "-t", str(scene_duration),
            "-i", path
        ]

    audio_index = len(image_paths)
    command += ["-i", "voice.mp3"]

    filters = []

    for index in range(len(image_paths)):
        frames = max(1, round(scene_duration * 30))

        filters.append(
            f"[{index}:v]"
            f"scale=1080:1920:force_original_aspect_ratio=increase,"
            f"crop=1080:1920,"
            f"zoompan=z='min(zoom+0.0005,1.08)':"
            f"d={frames}:s=1080x1920:fps=30,"
            f"setsar=1[v{index}]"
        )

    concat_inputs = "".join(
        f"[v{index}]" for index in range(len(image_paths))
    )

    filters.append(
        f"{concat_inputs}concat=n={len(image_paths)}:v=1:a=0,"
        "subtitles=captions.srt:"
        "force_style='FontName=DejaVu Sans,FontSize=18,"
        "Bold=1,Outline=2,Shadow=1,MarginV=150'[outv]"
    )

    command += [
        "-filter_complex", ";".join(filters),
        "-map", "[outv]",
        "-map", f"{audio_index}:a",
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-pix_fmt", "yuv420p",
        "-r", "30",
        "-c:a", "aac",
        "-b:a", "192k",
        "-shortest",
        "-movflags", "+faststart",
        "video.mp4"
    ]

    subprocess.run(command, check=True)


def create_description(title, sources):
    lines = [
        "Yemeklerin Tarihi",
        "",
        "Bu videoda bir yemeğin ilginç tarihini keşfediyoruz.",
        "",
        "Görsel kaynakları ve lisans bilgileri:"
    ]

    used = set()

    for source in sources:
        if not source:
            continue

        page = source.get("file_page", "")
        if not page or page in used:
            continue

        used.add(page)

        lines.extend([
            "",
            f"Kaynak: {page}",
            f"Yazar: {source['author']}",
            f"Lisans: {source['license']}",
            f"Lisans bağlantısı: {source['license_url']}"
        ])

    if not used:
        lines.extend([
            "",
            "Bu videoda lisans bilgisi doğrulanabilen dış görsel kullanılmadı."
        ])

    lines.extend([
        "",
        "#YemeklerinTarihi #Tarih #Shorts"
    ])

    Path("description.txt").write_text(
        "\n".join(lines),
        encoding="utf-8"
    )

    return "\n".join(lines)


def upload_to_youtube(title, description):
    print("YouTube erişimi alınıyor...")

    if not all([CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN]):
        raise RuntimeError("YouTube Secret bilgilerinden biri eksik.")

    token_response = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "refresh_token": REFRESH_TOKEN,
            "grant_type": "refresh_token"
        },
        timeout=40
    )

    if not token_response.ok:
        raise RuntimeError(
            "YouTube token yenilenemedi: "
            + token_response.text[:1000]
        )

    access_token = token_response.json()["access_token"]

    metadata = {
        "snippet": {
            "title": title[:100],
            "description": description[:5000],
            "categoryId": "22",
            "tags": ["Yemeklerin Tarihi", "Yemek", "Tarih", "Shorts"]
        },
        "status": {
            "privacyStatus": "unlisted",
            "selfDeclaredMadeForKids": False
        }
    }

    print("YouTube'a video yükleniyor...")

    with open("video.mp4", "rb") as video_file:
        file_size = os.path.getsize("video.mp4")

        start = requests.post(
            "https://www.googleapis.com/upload/youtube/v3/videos",
            params={"uploadType": "resumable", "part": "snippet,status"},
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json; charset=UTF-8",
                "X-Upload-Content-Type": "video/mp4",
                "X-Upload-Content-Length": str(file_size)
            },
            json=metadata,
            timeout=60
        )

        if not start.ok:
            raise RuntimeError(
                f"YouTube yükleme başlatılamadı: {start.text[:1200]}"
            )

        upload_url = start.headers.get("Location")

        if not upload_url:
            raise RuntimeError("YouTube yükleme adresi alınamadı.")

        upload = requests.put(
            upload_url,
            data=video_file,
            headers={
                "Content-Type": "video/mp4",
                "Content-Length": str(file_size)
            },
            timeout=600
        )

    if not upload.ok:
        raise RuntimeError(
            f"YouTube yükleme başarısız: {upload.text[:1200]}"
        )

    video_id = upload.json().get("id")
    print("YouTube yükleme tamamlandı.")
    print("Video bağlantısı: https://youtu.be/" + str(video_id))


def main():
    if not API_KEY:
        raise RuntimeError("GEMINI_API_KEY bulunamadı.")

    model = get_available_model()
    content = generate_content(model)

    print("Başlık:", content["title"])

    asyncio.run(create_voice(content["narration"]))
    duration = get_audio_duration()

    image_paths = []
    sources = []

    for index, query in enumerate(content["scenes"], start=1):
        path, source = download_scene(query, index)
        image_paths.append(path)
        sources.append(source)

    create_subtitles(content["narration"], duration)
    create_video(image_paths, duration)

    description = create_description(
        content["title"],
        sources
    )

    upload_to_youtube(
        content["title"],
        description
    )

    print("Video ve açıklama hazır.")
    print("Video: video.mp4")
    print("Açıklama: description.txt")


if __name__ == "__main__":
    main()
