import os
import re
import json
import asyncio
import requests
import edge_tts
import subprocess
from PIL import Image, ImageDraw, ImageFont

API_KEY = os.getenv("GEMINI_API_KEY")
MODEL = MODEL = "gemini-3.5-flash-lite"

def generate_content():
    prompt = """
    Yemeklerin Tarihi adlı YouTube Shorts kanalı için
    ilginç bir yemeğin tarihini anlatan Türkçe video hazırla.

    40-50 saniyelik, eğlenceli ve merak uyandırıcı olsun.
    Gerçek dışı bilgi uydurma.

    Sadece şu JSON formatında cevap ver:
    {
      "title": "Video başlığı",
      "narration": "Seslendirilecek metin"
    }
    """

    response = requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent?key={API_KEY}",
        json={"contents": [{"parts": [{"text": prompt}]}]},
        timeout=90
    )
    response.raise_for_status()

    text = response.json()["candidates"][0]["content"]["parts"][0]["text"]
    text = re.sub(r"```json|```", "", text).strip()
    return json.loads(text)


async def create_voice(text):
    voice = edge_tts.Communicate(
        text,
        "tr-TR-AhmetNeural",
        rate="+5%"
    )
    await voice.save("voice.mp3")


def create_image(title):
    image = Image.new("RGB", (1080, 1920), "#20252e")
    draw = ImageDraw.Draw(image)

    try:
        font_big = ImageFont.truetype(
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 76
        )
        font_small = ImageFont.truetype(
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 42
        )
    except:
        font_big = ImageFont.load_default()
        font_small = ImageFont.load_default()

    draw.text((70, 180), "YEMEKLERİN TARİHİ",
              font=font_small, fill="#f5bd60")

    words = title.split()
    lines = []
    line = ""

    for word in words:
        test = (line + " " + word).strip()
        if draw.textbbox((0, 0), test, font=font_big)[2] > 920:
            lines.append(line)
            line = word
        else:
            line = test

    if line:
        lines.append(line)

    y = 650
    for line in lines:
        draw.text((70, y), line, font=font_big, fill="white")
        y += 110

    image.save("cover.png")


def create_video():
    subprocess.run([
        "ffmpeg", "-y",
        "-loop", "1",
        "-i", "cover.png",
        "-i", "voice.mp3",
        "-c:v", "libx264",
        "-tune", "stillimage",
        "-c:a", "aac",
        "-b:a", "192k",
        "-pix_fmt", "yuv420p",
        "-shortest",
        "-vf", "scale=1080:1920",
        "video.mp4"
    ], check=True)


def main():
    if not API_KEY:
        raise ValueError("GEMINI_API_KEY bulunamadı.")

    content = generate_content()

    print("Video başlığı:", content["title"])

    asyncio.run(create_voice(content["narration"]))
    create_image(content["title"])
    create_video()

    print("Video hazır: video.mp4")


if __name__ == "__main__":
    main()
