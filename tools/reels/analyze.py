"""Analyse saved reels: Whisper (GPU) transcript + on-screen text contact sheets.

Usage: .venv-media\\Scripts\\python.exe tools\\reels\\analyze.py data\\research\\reels [--model large-v3]
For every <id>/<id>*.mp4 it writes, next to the video:
  transcript.txt         speech in the original language (with timestamps)
  transcript_en.txt      English translation when the speech is not English
  sheet_NN.jpg           3x3 contact sheets of frames at scene changes (to read on-screen text)
  caption.txt            the post caption from yt-dlp's info.json
Already-processed videos are skipped, so new reels can be added to urls.txt and the script re-run."""

import argparse
import json
import shutil
import subprocess
from pathlib import Path

import whisper

ap = argparse.ArgumentParser()
ap.add_argument("root")
ap.add_argument("--model", default="large-v3")
args = ap.parse_args()
root = Path(args.root)
ffmpeg = shutil.which("ffmpeg")
model = None

for mp4 in sorted(root.glob("*/*.mp4")):
    out = mp4.parent
    info = next(out.glob("*.info.json"), None)
    if info and not (out / "caption.txt").exists():
        d = json.loads(info.read_text(encoding="utf-8"))
        (out / "caption.txt").write_text(f"{d.get('uploader')} | {d.get('upload_date')}\n{d.get('description') or ''}",
                                         encoding="utf-8")
    if not (out / "transcript.txt").exists():
        model = model or whisper.load_model(args.model, device="cuda")
        r = model.transcribe(str(mp4), fp16=True, verbose=False)
        lines = [f"[{s['start']:6.1f}] {s['text'].strip()}" for s in r["segments"]]
        (out / "transcript.txt").write_text(f"language: {r['language']}\n" + "\n".join(lines), encoding="utf-8")
        if r["language"] != "en":
            t = model.transcribe(str(mp4), fp16=True, verbose=False, task="translate")
            (out / "transcript_en.txt").write_text("\n".join(f"[{s['start']:6.1f}] {s['text'].strip()}"
                                                             for s in t["segments"]), encoding="utf-8")
        print(f"{mp4.name}: {r['language']}, {len(lines)} segments")
    if not list(out.glob("sheet_*.jpg")):
        frames = out / "_frames"
        frames.mkdir(exist_ok=True)
        # one frame every 1.5 s plus scene changes, de-duplicated, then 3x3 sheets
        subprocess.run([ffmpeg, "-loglevel", "error", "-i", str(mp4), "-vf",
                        "select='gt(scene,0.25)+not(mod(n,45))',mpdecimate,scale=360:-1",
                        "-vsync", "vfr", str(frames / "f_%03d.jpg")], check=True)
        subprocess.run([ffmpeg, "-loglevel", "error", "-framerate", "1", "-i", str(frames / "f_%03d.jpg"),
                        "-vf", "tile=3x3:padding=4", str(out / "sheet_%02d.jpg")], check=True)
        shutil.rmtree(frames)
        print(f"{mp4.name}: {len(list(out.glob('sheet_*.jpg')))} contact sheets")
