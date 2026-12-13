"""Save the images of an Instagram carousel from the yt-dlp playlist info.json (yt-dlp finds no video formats)."""

import json
import sys
from pathlib import Path

import httpx

info_path = Path(sys.argv[1])
info = json.loads(info_path.read_text(encoding="utf-8"))
out = info_path.parent
n = 0
for i, e in enumerate(info.get("entries") or [], 1):
    thumbs = sorted(e.get("thumbnails") or [], key=lambda t: (t.get("width") or 0) * (t.get("height") or 0))
    url = (thumbs[-1]["url"] if thumbs else None) or e.get("thumbnail")
    if not url:
        continue
    r = httpx.get(url, timeout=30, follow_redirects=True)
    if r.status_code == 200 and r.headers.get("content-type", "").startswith("image/"):
        (out / f"slide_{i:02d}.jpg").write_bytes(r.content)
        n += 1
print(f"saved {n} images")
