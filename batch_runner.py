#!/usr/bin/env python3
# 20 ayrı video üretir, doğrular ve tek ZIP dosyasında toplar.

import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import main as generator

ROOT = Path(__file__).resolve().parent
BATCH_DIR = ROOT / "batch_output"
ZIP_PATH = ROOT / "yemeklerin-tarihi-20-video.zip"

VIDEO_COUNT = 20
REQUIRED_FILES = (
    "video.mp4",
    "description.txt",
    "sources.txt",
    "research_report.json",
)


def validate_output():
    missing = [
        name for name in REQUIRED_FILES
        if not (generator.OUT / name).is_file()
        or (generator.OUT / name).stat().st_size == 0
    ]
    if missing:
        raise RuntimeError("Eksik/boş çıktı: " + ", ".join(missing))

    result = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(generator.OUT / "video.mp4"),
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError("MP4 doğrulanamadı: " + result.stderr[-1500:])

    try:
        duration = float(result.stdout.strip())
    except (TypeError, ValueError):
        raise RuntimeError("Video süresi okunamadı.")

    if duration <= 0:
        raise RuntimeError("Video süresi geçersiz.")


def main():
    if BATCH_DIR.exists():
        shutil.rmtree(BATCH_DIR)
    BATCH_DIR.mkdir(parents=True, exist_ok=True)
    ZIP_PATH.unlink(missing_ok=True)

    successes = []
    failures = []

    for number in range(1, VIDEO_COUNT + 1):
        folder_name = f"video_{number:02d}"
        print(
            f"\n========== {number}/{VIDEO_COUNT}. VIDEO ==========",
            flush=True,
        )

        completed = False
        last_error = None

        # Geçici API/ağ hatalarında bir kez daha dene.
        for attempt in range(1, 3):
            try:
                generator.main()
                validate_output()

                destination = BATCH_DIR / folder_name
                shutil.copytree(generator.OUT, destination)

                successes.append(folder_name)
                print(f"{folder_name} başarıyla kaydedildi.", flush=True)
                completed = True
                break

            except Exception as exc:
                last_error = exc
                print(
                    f"{attempt}. deneme başarısız: {exc}",
                    file=sys.stderr,
                    flush=True,
                )

        if not completed:
            failures.append(f"{folder_name}: {last_error}")
            print(
                f"{folder_name} üretilemedi; sıradaki videoya geçiliyor.",
                flush=True,
            )

    report = [
        f"İstenen video: {VIDEO_COUNT}",
        f"Başarılı: {len(successes)}",
        f"Başarısız: {len(failures)}",
        "",
        "BAŞARILI VİDEOLAR:",
        *(successes or ["Yok"]),
        "",
        "BAŞARISIZ VİDEOLAR:",
        *(failures or ["Yok"]),
    ]
    (BATCH_DIR / "batch_report.txt").write_text(
        "\n".join(report) + "\n",
        encoding="utf-8",
    )

    with zipfile.ZipFile(
        ZIP_PATH, "w", compression=zipfile.ZIP_STORED
    ) as archive:
        for file_path in sorted(BATCH_DIR.rglob("*")):
            if file_path.is_file():
                archive.write(file_path, file_path.relative_to(BATCH_DIR))

    print(f"\nZIP hazır: {ZIP_PATH.name}", flush=True)
    print(
        f"Başarılı üretim: {len(successes)}/{VIDEO_COUNT}",
        flush=True,
    )

    if failures:
        raise SystemExit(
            "Bazı videolar üretilemedi. ZIP içindeki batch_report.txt dosyasını kontrol et."
        )


if __name__ == "__main__":
    main()
