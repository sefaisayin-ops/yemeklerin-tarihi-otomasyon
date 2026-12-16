
import os
import re
import json
import asyncio
import requests
import edge_tts
import subprocess

from PIL import Image, ImageDraw, ImageFont


API_KEY = os.getenv("GEMINI_API_KEY")

API_URL = "https://generativelanguage.googleapis.com/v1beta"

MODEL_CANDIDATES = [
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-3-flash",
    "gemini-2.5-flash-lite",
    "gemini-2.5-flash"
]

VOICE = "tr-TR-AhmetNeural"


def get_available_model():
    print("Google modelleri kontrol ediliyor...")

    response = requests.get(
        f"{API_URL}/models",
        headers={"x-goog-api-key": API_KEY},
        timeout=30
    )

    if not response.ok:
        raise RuntimeError(
            f"Model listesi alınamadı: {response.status_code} "
            f"{response.text[:1000]}"
        )

    models = response.json().get("models", [])

    available = {}

    for model in models:
        name = model.get("name", "").replace("models/", "")
        methods = model.get("supportedGenerationMethods", [])

        if "generateContent" in methods:
            available[name] = True

    for candidate in MODEL_CANDIDATES:
        if candidate in available:
            print("Kullanılacak model:", candidate)
            return candidate

    raise RuntimeError(
        "Uygun Gemini modeli bulunamadı. "
        "Google AI Studio API erişimini kontrol et."
    )


def generate_content(model):
    prompt = """
    Yemeklerin Tarihi adlı YouTube Shorts kanalı için
    ilginç bir yemeğin tarihini anlatan Türkçe video hazırla.

    Kurallar:
    - 40-50 saniyelik seslendirme metni yaz.
    - Eğlenceli ve merak uyandırıcı olsun.
    - Gerçek dışı bilgi uydurma.
    - İlk cümle izleyicinin dikkatini çeksin.
    - Son cümle izleyiciyi yorum yapmaya teşvik etsin.
    - Başlık kısa ve merak uyandırıcı olsun.

    Sadece title ve narration alanlarını içeren JSON döndür.
    """

    response = requests.post(
        f"{API_URL}/models/{model}:generateContent",
        headers={
            "x-goog-api-key": API_KEY,
            "Content-Type": "application/json"
        },
        json={
            "contents": [
                {
                    "parts": [
                        {"text": prompt}
                    ]
                }
            ],
            "generationConfig": {
                "responseMimeType": "application/json",
                "responseSchema": {
                    "type": "OBJECT",
                    "properties": {
                        "title": {"type": "STRING"},
                        "narration": {"type": "STRING"}
                    },
                    "required": ["title", "narration"]
                }
            }
        },
        timeout=90
    )

    if not response.ok:
        raise RuntimeError(
            f"Gemini isteği başarısız: {response.status_code} "
            f"{response.text[:1500]}"
        )

    data = response.json()

    try:
        text = data["candidates"][0]["content"]["parts"][0]["text"]
        text = re.sub(r"```json|```", "", text).strip()

        result = json.loads(text)

        if not result.get("title") or not result.get("narration"):
            raise ValueError("Başlık veya seslendirme metni boş.")

        return result

    except Exception as error:
        raise RuntimeError(
            f"Gemini yanıtı okunamadı: {error}\n"
            f"Yanıt: {str(data)[:1500]}"
        )


async def create_voice(text):
    print("Ses oluşturuluyor...")

    voice = edge_tts.Communicate(
        text,
        VOICE,
        rate="+5%"
    )

    await voice.save("voice.mp3")


def create_image(title):
    print("Kapak hazırlanıyor...")

    image = Image.new(
        "RGB",
        (1080, 1920),
        "#20252e"
    )

    draw = ImageDraw.Draw(image)

    try:
        font_big = ImageFont.truetype(
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            76
        )

        font_small = ImageFont.truetype(
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            42
        )

    except OSError:
        font_big = ImageFont.load_default()
        font_small = ImageFont.load_default()

    draw.text(
        (70, 180),
        "YEMEKLERİN TARİHİ",
        font=font_small,
        fill="#f5bd60"
    )

    words = title.split()
    lines = []
    line = ""

    for word in words:
        test = (line + " " + word).strip()

        if draw.textbbox((0, 0), test, font=font_big)[2] > 920:
            if line:
                lines.append(line)
            line = word
        else:
            line = test

    if line:
        lines.append(line)

    y = 650

    for line in lines:
        draw.text(
            (70, y),
            line,
            font=font_big,
            fill="white"
        )
        y += 110

    image.save("cover.png")


def create_video():
    print("Video oluşturuluyor...")

    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-loop", "1",
            "-framerate", "30",
            "-i", "cover.png",
            "-i", "voice.mp3",
            "-c:v", "libx264",
            "-tune", "stillimage",
            "-c:a", "aac",
            "-b:a", "192k",
            "-pix_fmt", "yuv420p",
            "-r", "30",
            "-shortest",
            "-movflags", "+faststart",
            "video.mp4"
        ],
        check=True
    )


def main():
    if not API_KEY:
        raise ValueError(
            "GEMINI_API_KEY bulunamadı. "
            "GitHub Secrets ayarını kontrol et."
        )

    model = get_available_model()

    content = generate_content(model)

    print("Video başlığı:", content["title"])

    asyncio.run(
        create_voice(content["narration"])
    )

    create_image(content["title"])

    create_video()

    print("Video başarıyla hazırlandı: video.mp4")


if __name__ == "__main__":
    main()
