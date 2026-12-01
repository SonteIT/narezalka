"""The video shown under a clip, kept in a library per user."""
import json
import re
import shutil
import time
import uuid
from pathlib import Path

from . import config, ctx, media, safe

ID = re.compile(r"[0-9a-f]{16}")
VIDEO_TYPES = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".ts", ".flv"}


def root() -> Path:
    d = config.user_dir(ctx.uid()) / "baits"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _meta_path(bid: str) -> Path:
    if not ID.fullmatch(bid or ""):
        raise FileNotFoundError("No such video")
    return root() / f"{bid}.json"


def _read(bid: str) -> dict:
    try:
        meta = json.loads(_meta_path(bid).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise FileNotFoundError("No such video")
    for key in ("file", "thumb"):
        name = str(meta.get(key) or "")
        if Path(name).name != name or not name.startswith(f"{bid}."):
            raise FileNotFoundError("No such video")
    if not (root() / meta.get("file", "")).is_file():
        raise FileNotFoundError("No such video")
    return meta


def public(meta: dict) -> dict:
    return {k: meta.get(k) for k in ("id", "name", "duration", "width", "height", "size", "created")}


def list_baits() -> list:
    out = []
    for f in root().glob("*.json"):
        try:
            meta = _read(f.stem)
        except FileNotFoundError:
            continue
        out.append(public(meta))
    return sorted(out, key=lambda x: -float(x.get("created") or 0))


def get(bid: str) -> dict:
    return _read(bid)


def path(bid: str) -> Path:
    meta = _read(bid)
    p = root() / meta["file"]
    if not p.is_file():
        raise FileNotFoundError("No such video")
    return p


def thumb_path(bid: str) -> Path:
    meta = _read(bid)
    p = root() / meta.get("thumb", "")
    if not p.is_file():
        raise FileNotFoundError("No such video")
    return p


def add(src: Path, name: str) -> dict:
    src = Path(src)
    name = re.sub(r"[^\w.\- ]", "_", Path(name or "bait.mp4").name)[:120]
    ext = Path(name).suffix.lower()
    if ext not in VIDEO_TYPES:
        raise ValueError("Upload a video file (mp4, mov, mkv or webm).")
    if len(list_baits()) >= config.MAX_BAITS:
        raise ValueError(f"You can keep {config.MAX_BAITS} videos in the library. Delete one first.")
    try:
        info = media.probe_video(src)
    except Exception as e:  # noqa: BLE001
        raise ValueError(safe.friendly(e, 250)) from e
    if info["duration"] > config.MAX_BAIT_SEC:
        raise ValueError(f"That video is longer than {config.MAX_BAIT_SEC / 60:g} minutes.")
    bid = uuid.uuid4().hex[:16]
    dest = root() / f"{bid}{ext}"
    thumb = root() / f"{bid}.jpg"
    shutil.move(str(src), str(dest))
    try:
        media.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{min(1.0, info['duration'] / 2):.2f}",
                   "-i", str(dest), "-frames:v", "1", "-q:v", "3", str(thumb)], timeout=120)
    except Exception:  # noqa: BLE001
        dest.unlink(missing_ok=True)
        thumb.unlink(missing_ok=True)
        raise
    meta = {"id": bid, "name": name, "file": dest.name, "thumb": thumb.name, "duration": round(info["duration"], 2),
            "width": info["width"], "height": info["height"], "size": dest.stat().st_size, "created": time.time()}
    (root() / f"{bid}.json").write_text(json.dumps(meta), encoding="utf-8")
    return public(meta)


def delete(bid: str) -> None:
    meta = _read(bid)
    for key in ("file", "thumb"):
        p = root() / str(meta.get(key) or "")
        if p.is_file():
            p.unlink()
    _meta_path(bid).unlink(missing_ok=True)
