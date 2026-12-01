"""Job pipeline: get video -> audio -> transcript -> AI picks -> rendered clips. One heavy task at a time."""
import collections
import json
import os
import math
import queue
import random
import shutil
import threading
import time
import traceback
import uuid
from pathlib import Path

from . import baits, brain, config, creators, ctx, facecam, games, hashtags, load, media, quality, render, roman, safe, stop, transcribe, usage

class _FairQueue:
    """Whose video is next. Each person has their own line and the lines take turns, so someone who adds ten
    videos does not make everyone else wait behind all ten. Small tasks (re-making one clip) go first."""

    def __init__(self):
        self.cv = threading.Condition()
        self.quick = collections.deque()
        self.lines = {}                       # user -> their waiting videos, oldest first
        self.turn = collections.deque()       # users with something waiting, in the order they will be served
        self.epoch = 0                        # goes up whenever the line moves
        self._pos = (0.0, {})
        self.running = 0                      # videos being worked on right now
        self.last_start = 0.0
        self.held = False                     # videos are waiting only because the machine is near full

    def _room(self) -> bool:
        """May one more video start? One always may. More only while the machine has room, and a few seconds
        after the last one started, so its weight is already showing in the measurements."""
        if self.running == 0:
            return True
        return self.running < config.JOB_WORKERS and time.time() - self.last_start > 6 and not load.busy()

    def done(self):
        with self.cv:
            self.running = max(0, self.running - 1)
            self.cv.notify_all()

    def put(self, item, user=None):
        with self.cv:
            if user is None:
                self.quick.append(item)
            else:
                if user not in self.lines:
                    self.lines[user] = collections.deque()
                    self.turn.append(user)
                self.lines[user].append(item)
            self.epoch += 1
            self.cv.notify()

    def get(self, quick_only=False):
        with self.cv:
            while True:
                if self.quick:
                    self.epoch += 1
                    return self.quick.popleft()
                if not quick_only and self.turn:
                    if self._room():
                        break
                    if not self.held:
                        self.held = True
                        self.epoch += 1
                elif self.held:
                    self.held = False
                    self.epoch += 1
                self.cv.wait(1.0)             # looked at again every second: the line moves the moment there is room
            self.epoch += 1
            self.held = False
            self.running += 1
            self.last_start = time.time()
            user = self.turn.popleft()
            item = self.lines[user].popleft()
            if self.lines[user]:
                self.turn.append(user)
            else:
                del self.lines[user]
            return item

    def ahead(self) -> dict:
        """job id -> how many videos will start before it. Worked out at most once a second."""
        with self.cv:
            if time.time() - self._pos[0] < 1:
                return self._pos[1]
            out, lines, order, n = {}, {u: list(q) for u, q in self.lines.items()}, list(self.turn), 0
            depth = 0
            while order:
                nxt = []
                for u in order:
                    if depth < len(lines[u]):
                        out[lines[u][depth][1]] = n
                        n += 1
                        if depth + 1 < len(lines[u]):
                            nxt.append(u)
                order, depth = nxt, depth + 1
            self._pos = (time.time(), out)
            return out


_q = _FairQueue()
_live_q: "queue.Queue" = queue.Queue()   # live clips never wait behind a long video
_jobs: dict = {}
_by_user: dict = {}                       # user -> {job id: job}: listing one person's videos never scans everyone's
_lock = threading.RLock()
_tokens: dict = {}                        # job id -> the token that stops it, while it is being worked on
_active: dict = {}                        # job id -> how many workers are on it right now
_executors: dict = {}                     # job id -> the thread pools it made, closed when it stops
_trash: list = []                         # folders to remove once nothing is using them any more
on_clip_ready: list = []   # callbacks (job, clip), run once when a clip first finishes

DEFAULTS = {"max_clips": 6, "min_len": 15, "max_len": 60, "style": "bounce", "layout": "blur", "quality": 720,
            "range_start": None, "range_end": None, "captions": True, "hook_text": "", "description_text": "",
            "big_text": True, "pick_quality": "normal",
            "caption_size": 100, "caption_x": None, "caption_y": None, "caption_scale": 1.0,
            "main_x": 0.0, "main_y": 0.0, "bait_y": 0.0,
            "mode": "highlights", "parts": 5, "template": "standard", "bait_id": "", "bait_ids": []}


LIMITS = {"max_clips": (1, 20), "min_len": (5, 120), "max_len": (10, 180), "quality": (360, 1080), "parts": (2, 60),
          "caption_size": (50, 200)}


def clean_options(options) -> dict:
    """Only known settings, each inside its allowed range. Raises ValueError on nonsense."""
    out = {}
    for k, v in (options if isinstance(options, dict) else {}).items():
        if k in ("captions", "big_text"):
            if not isinstance(v, bool):
                raise ValueError("Big text must be on or off." if k == "big_text" else "Captions must be on or off.")
            out[k] = v
            continue
        if k in ("hook_text", "description_text"):     # kept even when empty: it clears the creator's own text for this video
            out[k] = creators.clean_hook(v) if k == "hook_text" else creators.clean_description(v)
            continue
        if k not in DEFAULTS or v in ("", None):
            continue
        if k in ("caption_x", "caption_y"):
            try:
                v = float(v)
            except (TypeError, ValueError):
                raise ValueError("That place on the video isn't valid.")
            if not math.isfinite(v) or not 0 <= v <= 1:
                raise ValueError("That place on the video isn't valid.")
            out[k] = round(v, 4)
            continue
        if k in ("main_x", "main_y", "bait_y"):
            try:
                v = float(v)
            except (TypeError, ValueError):
                raise ValueError("That place on the video isn't valid.")
            if not math.isfinite(v) or not -1 <= v <= 1:
                raise ValueError("That place on the video isn't valid.")
            out[k] = round(v, 4)
            continue
        if k == "caption_scale":
            try:
                v = float(v)
            except (TypeError, ValueError):
                raise ValueError("That place on the video isn't valid.")
            if not math.isfinite(v):
                raise ValueError("That place on the video isn't valid.")
            out[k] = round(max(0.3, min(3.0, v)), 3)
            continue
        if k in LIMITS:
            lo, hi = LIMITS[k]
            v = max(lo, min(hi, int(float(v))))
        elif k == "style":
            v = v if v in render.STYLES else DEFAULTS["style"]
        elif k == "layout":
            v = v if v in render.LAYOUTS else DEFAULTS["layout"]
        elif k == "mode":
            v = v if v in ("highlights", "split", "whole") else DEFAULTS["mode"]
        elif k == "pick_quality":
            v = v if v in ("normal", "strict") else DEFAULTS["pick_quality"]
        elif k == "template":
            v = v if v in ("standard", "bait", "bait_square") else DEFAULTS["template"]
        elif k == "bait_id":
            v = str(v).strip()
            if not baits.ID.fullmatch(v):
                raise ValueError("That video for the bottom isn't valid.")
        elif k == "bait_ids":
            if not isinstance(v, (list, tuple)):
                raise ValueError("Choose the videos for the bottom.")
            ids = []
            for x in v:
                x = str(x).strip()
                if not baits.ID.fullmatch(x):
                    raise ValueError("One of the videos for the bottom isn't valid.")
                if x not in ids:
                    ids.append(x)
            v = ids[:config.MAX_BAITS]
        else:                                    # range_start, range_end: seconds into the video
            v = float(v)
            if not math.isfinite(v) or v < 0:
                raise ValueError("That part of the video isn't valid.")
        out[k] = v
    if out.get("range_end") is not None and out["range_end"] <= out.get("range_start", 0):
        raise ValueError("The end of the chosen part must be after its start.")
    template = out.get("template")
    ids = out.get("bait_ids") or []
    if template == "bait":
        if not ids and out.get("bait_id"):
            ids = [out["bait_id"]]
            out["bait_ids"] = ids
        if not ids:
            raise ValueError("Choose a video to show under the clip.")
    if template == "bait_square" and len(ids) < 2:
        raise ValueError("Choose at least two videos to show under the clip.")
    return out


def clip_hook(hook, options) -> str:
    """The big text a finished clip shows: the person's own line if they typed one, the AI's hook otherwise, and
    nothing at all when big text is switched off for this video."""
    if (options or {}).get("big_text") is False:
        return ""
    return (options or {}).get("hook_text") or hook or ""


def clean_editor(edit) -> dict:
    """The small video editor's own settings, each inside its allowed range. Raises ValueError on nonsense."""
    out = {}
    if not isinstance(edit, dict):
        raise ValueError("Эти настройки редактора недопустимы.")
    if "volume" in edit:
        v = edit["volume"]
        if isinstance(v, bool):
            raise ValueError("That volume isn't valid.")
        try:
            v = float(v)
        except (TypeError, ValueError):
            raise ValueError("That volume isn't valid.")
        if not math.isfinite(v):
            raise ValueError("That volume isn't valid.")
        out["volume"] = int(max(0, min(200, round(v))))
    if "muted" in edit:
        if not isinstance(edit["muted"], bool):
            raise ValueError("Mute must be on or off.")
        out["muted"] = edit["muted"]
    if "speed" in edit:
        try:
            v = float(edit["speed"])
        except (TypeError, ValueError):
            raise ValueError("That speed isn't valid.")
        if not math.isfinite(v):
            raise ValueError("That speed isn't valid.")
        out["speed"] = round(max(0.5, min(2.0, v)), 3)
    if "rotate" in edit:
        try:
            v = int(float(edit["rotate"]))
        except (TypeError, ValueError):
            raise ValueError("That rotation isn't valid.")
        if v not in (0, 90, 180, 270):
            raise ValueError("That rotation isn't valid.")
        out["rotate"] = v
    if "flip" in edit:
        v = str(edit["flip"] or "").lower()
        v = "" if v in ("", "none") else v
        if v not in ("", "h", "v"):
            raise ValueError("That flip isn't valid.")
        out["flip"] = v
    return out


def clean_edit(edit) -> dict:
    """The editor's cut of the video: when it starts and ends, and how it sounds and moves."""
    out = clean_editor(edit or {})
    raw = edit if isinstance(edit, dict) else {}
    if raw.get("start") not in (None, ""):
        try:
            v = float(raw["start"])
        except (TypeError, ValueError):
            raise ValueError("That start time isn't valid.")
        if not math.isfinite(v) or v < 0:
            raise ValueError("That start time isn't valid.")
        out["start"] = round(v, 3)
    if raw.get("end") not in (None, ""):
        try:
            v = float(raw["end"])
        except (TypeError, ValueError):
            raise ValueError("That end time isn't valid.")
        if not math.isfinite(v):
            raise ValueError("That end time isn't valid.")
        out["end"] = round(v, 3)
    if out.get("end") is not None and out["end"] <= out.get("start", 0):
        raise ValueError("The end of the chosen part must be after its start.")
    return out


def edit_changes_source(edit, duration=0.0) -> bool:
    """Does this edit change the picture or its timing? Volume alone does not need a new working copy."""
    if not edit:
        return False
    start = float(edit.get("start") or 0.0)
    end = edit.get("end")
    end = float(end) if end is not None else float(duration or 0)
    if start > 0.01:
        return True
    if duration and end < float(duration) - 0.01:
        return True
    return (float(edit.get("speed") or 1.0) != 1.0 or int(edit.get("rotate") or 0) != 0
            or str(edit.get("flip") or "") != "")


def clean_overlay(rect) -> dict:
    """x, y, w and h as parts of the frame (0 to 1), kept inside it. Raises ValueError on nonsense."""
    try:
        x, y, w, h = (float((rect or {}).get(k, d)) for k, d in (("x", 0), ("y", 0), ("w", .25), ("h", .25)))
    except (TypeError, ValueError):
        raise ValueError("That place on the video isn't valid.")
    if not all(math.isfinite(v) for v in (x, y, w, h)):
        raise ValueError("That place on the video isn't valid.")
    w, h = min(1.0, max(0.02, w)), min(1.0, max(0.02, h))
    x, y = min(1.0 - w, max(0.0, x)), min(1.0 - h, max(0.0, y))
    return {"x": round(x, 4), "y": round(y, 4), "w": round(w, 4), "h": round(h, 4)}


def clean_caption_place(place) -> dict:
    """Where the captions sit: x and y as parts of the frame (0 to 1), and a size multiplier. Raises ValueError on nonsense."""
    place = place if isinstance(place, dict) else {}
    out = {}
    for k in ("x", "y"):
        try:
            v = float(place.get(k))
        except (TypeError, ValueError):
            raise ValueError("That place on the video isn't valid.")
        if not math.isfinite(v) or not 0 <= v <= 1:
            raise ValueError("That place on the video isn't valid.")
        out[k] = round(v, 4)
    try:
        s = float(place.get("scale"))
    except (TypeError, ValueError):
        raise ValueError("That place on the video isn't valid.")
    if not math.isfinite(s):
        raise ValueError("That place on the video isn't valid.")
    out["scale"] = round(max(0.3, min(3.0, s)), 3)
    return out


def set_caption_place(job, place) -> dict:
    """Move and size the captions of every clip in this video; optionally turn them on."""
    p = clean_caption_place(place)
    job["options"].update(caption_x=p["x"], caption_y=p["y"], caption_scale=p["scale"])
    caps = place.get("captions") if isinstance(place, dict) else None
    if caps is not None:
        job["options"]["captions"] = bool(caps)
    on = job["options"].get("captions", True) is not False
    for c in job["clips"]:
        c.update(caption_x=p["x"], caption_y=p["y"], caption_scale=p["scale"])
        if caps is not None:
            c["captions"] = on
    requeue_clips(job)
    return p


def requeue_clips(job):
    """Make every clip again after a setting that belongs to the whole video changed."""
    pending = []
    for c in job["clips"]:
        if c.get("status") in ("queued", "rendering"):
            continue
        c.update(status="queued", error=None)
        pending.append(c["id"])
    save(job)
    for cid in pending:
        _q.put(("clip", job["id"], cid))


def set_overlay(job, rect, file=None, name="") -> dict:
    """The picture laid over every clip of this video."""
    ov = clean_overlay(rect)
    old = job.get("overlay") or {}
    ov.update(file=file or old.get("file") or "", name=(name or old.get("name") or "")[:120],
              version=int(old.get("version", 0)) + 1)
    if not ov["file"]:
        raise ValueError("Сначала добавьте картинку.")
    job["overlay"] = ov
    requeue_clips(job)
    return ov


def clear_overlay(job) -> bool:
    ov = job.pop("overlay", None)
    if not ov:
        return False
    if ov.get("file"):
        try:
            (Path(job["dir"]) / ov["file"]).unlink(missing_ok=True)
        except OSError:
            pass
    requeue_clips(job)
    return True


def overlay_for_render(job):
    ov = job.get("overlay") or {}
    if not ov.get("file"):
        return None
    p = Path(job["dir"]) / ov["file"]
    return {**ov, "path": str(p)} if p.is_file() else None


def _overlay_public(ov):
    if not ov or not ov.get("file"):
        return None
    return {"name": ov.get("name") or "GIF", "x": ov.get("x", 0), "y": ov.get("y", 0),
            "w": ov.get("w", .25), "h": ov.get("h", .25), "version": int(ov.get("version", 0))}


def set_insertion(job, file: str, name: str, duration: float, width: int, height: int, audio: bool) -> dict:
    """The short video played over a frozen, blurred frame in the middle of a clip and of every minute of it."""
    old = job.get("insertion") or {}
    ins = {"file": file, "name": (name or "Video")[:120], "duration": round(float(duration), 3),
           "width": int(width), "height": int(height), "audio": bool(audio),
           "version": int(old.get("version", 0)) + 1}
    if ins["duration"] <= 0:
        raise ValueError("That video is too short.")
    job["insertion"] = ins
    requeue_clips(job)
    return ins


def clear_insertion(job) -> bool:
    ins = job.pop("insertion", None)
    if not ins:
        return False
    if ins.get("file"):
        try:
            (Path(job["dir"]) / ins["file"]).unlink(missing_ok=True)
        except OSError:
            pass
    requeue_clips(job)
    return True


def insertion_for_render(job):
    ins = job.get("insertion") or {}
    if not ins.get("file") or float(ins.get("duration") or 0) <= 0:
        return None
    p = Path(job["dir"]) / ins["file"]
    return {**ins, "path": str(p)} if p.is_file() else None


def _insertion_public(ins):
    if not ins or not ins.get("file"):
        return None
    return {"name": ins.get("name") or "Video", "duration": round(float(ins.get("duration") or 0), 2),
            "version": int(ins.get("version", 0))}


def job_dir(jid) -> Path:
    return Path(_jobs[jid]["dir"])


HIDDEN = ("dir", "user", "source_path", "source_original", "bait_path", "bait_files", "audio_fixed", "audio_asr", "recover")


def public(job) -> dict:
    """What the browser may see: no server paths, no owner id."""
    out = {k: v for k, v in job.items() if k not in HIDDEN}
    out["source"] = {k: v for k, v in job["source"].items() if k != "path"}
    out["has_source"] = bool(job.get("source_path"))
    out["clips"] = [{k: v for k, v in c.items() if k not in ("src", "fixed_words", "fixed_for", "posts")} for c in job["clips"]]
    out["overlay"] = _overlay_public(job.get("overlay"))
    out["insertion"] = _insertion_public(job.get("insertion"))
    ai = job.get("ai") or {}
    out["ai"] = {"tokens": ai.get("tokens", 0), "note": ai.get("note", ""), "used": bool(ai.get("model"))}   # never the model, never raw errors
    if job.get("status") == "queued":
        n = _q.ahead().get(job["id"])
        if n:
            out["stage"] = (f"High demand right now: {n} video{'s' if n != 1 else ''} ahead of yours" if _q.held else
                            f"Waiting in line: {n} video{'s' if n != 1 else ''} ahead of yours")
        elif n == 0 and _q.held:
            out["stage"] = "High demand right now: yours is next"
    return out


def save(job):
    ctx.bump(job.get("user"))
    with _lock:
        d = Path(job["dir"])
        for _ in range(5):
            try:
                text = json.dumps(job, indent=1)
                break
            except RuntimeError:  # changed mid-dump by another thread
                time.sleep(0.05)
        else:
            return
    # Write and swap the file outside the lock: a slow disk must not hold up every other job. Each thread uses its
    # own temporary name, so two saves of the same job can't step on each other's file.
    tmp = d / f"job.json.{threading.get_ident()}.tmp"
    try:
        tmp.write_text(text, encoding="utf-8")
    except OSError:
        return          # the video was deleted while this save was on its way: nothing to keep
    _put_in_place(tmp, d / "job.json")


def _put_in_place(tmp: Path, target: Path):
    """Move the freshly written job.json over the old one.

    Windows refuses this ("Access is denied") for a moment whenever anything else has the old file open: a virus
    scanner, the search indexer, or another part of narezalka reading it. A download saves many times a second, so it
    happens, and it used to stop the whole video. So it is tried again a few times, and if the file is still busy
    it is written in place; as a last resort this save is skipped, because the next one carries the same news."""
    for i in range(8):
        try:
            tmp.replace(target)
            return
        except PermissionError:
            time.sleep(0.05 * (i + 1))
    try:
        target.write_text(tmp.read_text(encoding="utf-8"), encoding="utf-8")
        tmp.unlink(missing_ok=True)
    except OSError:
        pass


def _set(job, **kw):
    with _lock:
        if job.get("status") == "cancelled" and kw.get("status") not in (None, "cancelled"):
            kw.pop("status", None)          # a video stopped by its owner never comes back as done afterwards
            kw.pop("stage", None)
        job.update(kw)
    save(job)


def _remap(path, folder: Path):
    """Paths saved before data moved into per-user folders (or on another machine): find the file by name."""
    if path and not Path(path).exists():
        cand = folder / Path(str(path).replace("\\", "/")).name
        if cand.exists():
            return str(cand)
    return path


def _load_file(f: Path, uid: str):
    try:
        job = json.loads(f.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return
    job.update(dir=str(f.parent), user=uid)
    job.setdefault("kind", "video")
    job.setdefault("creator", None)
    job.setdefault("options", {}).setdefault("captions", True)
    if job.get("source_path"):
        job["source_path"] = _remap(job["source_path"], f.parent)
    if job.get("bait_path"):
        job["bait_path"] = _remap(job["bait_path"], f.parent)
    if job.get("audio_fixed"):
        job["audio_fixed"] = _remap(job["audio_fixed"], f.parent)
    if job.get("audio_asr"):
        job["audio_asr"] = _remap(job["audio_asr"], f.parent)
    if job.get("source", {}).get("path"):
        job["source"]["path"] = _remap(job["source"]["path"], f.parent)
    if job.get("status") in ("queued", "running") and job.get("kind") != "live":
        # Picked up again as soon as the server is back (jobs.start), from the last finished part of the transcript.
        job.update(status="queued", stage="Продолжаем с места остановки", error=None, resume=True)
    if job.get("status") == "live":
        job.update(status="done", stage="Запись приостановлена из-за обновления сервера", was_live=True)
    buffered = job.get("kind") == "live" and any((f.parent / "buffer").glob("*.ts"))
    for c in job.get("clips", []):
        c.pop("posts", None)                 # posting was removed: old job files may still carry its state
        c.setdefault("captions", job["options"]["captions"])
        if c.get("src"):
            c["src"] = _remap(c["src"], f.parent / "clips")
        if c.get("status") in ("rendering", "queued"):
            if buffered and not c.get("src"):
                c["status"] = "queued"  # the stream is still on disk: live.recover() finishes these
                job["recover"] = True
            elif job.get("resume"):
                c["status"] = "queued"  # the video is being picked up again: this clip is made then
            elif job.get("kind") != "live" and (f.parent / "words.json").is_file():
                c["status"] = "queued"  # a single clip being re-made: jobs.start() makes it again
                job.setdefault("remake", []).append(c["id"])
            else:
                c.update(status="error", error="Interrupted by a restart. Open it and press Save and re-make.")
    with _lock:
        _jobs[job["id"]] = job
        _by_user.setdefault(uid, {})[job["id"]] = job


def load_user(uid: str):
    d = config.USERS_DIR / uid
    for f in list((d / "jobs").glob("*/job.json")) + list((d / "creators").glob("*/*/*/job.json")):
        _load_file(f, uid)


def load_all():
    for d in config.USERS_DIR.iterdir():
        if d.is_dir():
            load_user(d.name)


def all_jobs() -> list:
    """Every user's jobs. Only for background work; never send this to a browser."""
    with _lock:
        return list(_jobs.values())


def list_jobs():
    u = ctx.uid()
    with _lock:
        return sorted((dict(j) for j in _by_user.get(u, {}).values()), key=lambda j: -j["created"])


def get(jid):
    """The job, only if it belongs to whoever this code is running for."""
    with _lock:
        job = _jobs.get(jid)
    return job if job and job["user"] == ctx.uid() else None


def busy_count() -> int:
    u = ctx.uid()
    with _lock:
        return sum(1 for j in _by_user.get(u, {}).values() if j["kind"] == "video" and j["status"] in ("queued", "running"))


def waiting_total() -> int:
    with _lock:
        return sum(1 for j in _jobs.values() if j["kind"] == "video" and j["status"] == "queued")


def queue_epoch() -> int:
    return _q.epoch


def running_now() -> int:
    return _q.running


def create(source: dict, options: dict, enqueue=True, creator=None, kind="video", edit=None) -> dict:
    jid = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:10]
    c = creators.get(creator) if creator else None
    if c:
        d = creators.root(c["id"]) / ("live" if kind == "live" else "videos") / jid
        base = {**DEFAULTS, **{k: c[k] for k in ("max_clips", "min_len", "max_len", "style", "layout", "captions",
                                                 "caption_x", "caption_y", "caption_scale", "big_text", "pick_quality")},
                "hook_text": creators.clean_hook(c.get("hook_text")),
                "description_text": creators.clean_description(c.get("description_text"))}
    else:
        d, base, creator = config.user_dir(ctx.uid()) / "jobs" / jid, dict(DEFAULTS), None
    opts = {**base, **clean_options(options)}
    if opts["min_len"] >= opts["max_len"]:
        opts["min_len"] = max(5, opts["max_len"] - 5)
    edit_opts = clean_edit(edit) if edit else {}
    job = {"id": jid, "user": ctx.uid(), "kind": kind, "creator": creator, "dir": str(d), "created": time.time(), "source": source,
           "options": opts, "status": "queued", "stage": "Ожидание", "progress": 0.0,
           "title": source.get("name", ""), "uploader": "", "duration": 0, "clips": [], "error": None, "ai": {}}
    if edit_opts:
        job["edit"] = edit_opts
    d.mkdir(parents=True)
    if opts.get("template") in ("bait", "bait_square"):
        try:
            ids = opts.get("bait_ids") or ([opts["bait_id"]] if opts.get("bait_id") else [])
            (d / "baits").mkdir()
            files = []
            for bid in ids:
                src = baits.path(bid)
                meta = baits.get(bid)
                dest = d / "baits" / f"{bid}{src.suffix.lower()}"
                try:
                    os.link(src, dest)
                except OSError:
                    shutil.copyfile(src, dest)
                files.append({"id": bid, "name": meta.get("name", ""), "file": dest.relative_to(d).as_posix(),
                              "norm": f"baits/{bid}.norm.mp4", "duration": float(meta.get("duration") or 0)})
            job["bait_files"] = files
            if files:
                job["bait_path"] = str(d / files[0]["file"])
        except FileNotFoundError as e:
            shutil.rmtree(d, ignore_errors=True)
            raise ValueError("One of the videos for the bottom is no longer in your library.") from e
        except OSError:
            shutil.rmtree(d, ignore_errors=True)
            raise
    with _lock:
        _jobs[jid] = job
        _by_user.setdefault(job["user"], {})[jid] = job
    save(job)
    if enqueue:
        _q.put(("job", jid, None), user=job["user"])
    return job


def enqueue(job):
    save(job)
    _q.put(("job", job["id"], None), user=job["user"])


def submit(fn):
    """Run any heavy task (a render, a cleanup) on the single worker, in order."""
    _q.put(("fn", ctx.bind(fn), None))


def submit_live(fn):
    """Live-stream renders and cleanups: their own worker, so a long video can never hold them up."""
    _live_q.put(ctx.bind(fn))


def _live_worker():
    while True:
        fn = _live_q.get()
        try:
            fn()
        except Exception:  # noqa: BLE001
            traceback.print_exc()


def _track_executor(jid, pool):
    with _lock:
        _executors.setdefault(jid, []).append(pool)


def _drop_executors(jid):
    with _lock:
        pools = _executors.pop(jid, [])
    for pool in pools:
        try:
            pool.shutdown(wait=False)
        except Exception:  # noqa: BLE001
            pass


def _discard_dir(path, defer=False, jid=None):
    """Remove a folder, now or (while a worker may still be writing in it) as soon as it lets go.

    Windows refuses to delete a file another program has open, so a removed folder is tried again in the
    background until it is gone. Nothing is left behind when a video is deleted while it is still being made."""
    path = str(path)
    if not defer:
        shutil.rmtree(path, ignore_errors=True)
        try:
            if not Path(path).exists():
                return
        except OSError:
            pass
    with _lock:
        _trash.append((path, 0, jid, time.time() + 3))


def _trash_worker():
    while True:
        with _lock:
            item = _trash.pop(0) if _trash else None
            busy = bool(item and item[2] and _active.get(item[2], 0))
        if not item:
            time.sleep(1)
            continue
        path, tries, jid, ready = item
        if time.time() < ready or busy:
            with _lock:
                _trash.append(item)          # a worker is still letting go of it: look again in a moment
            time.sleep(0.5)
            continue
        shutil.rmtree(path, ignore_errors=True)
        try:
            still = Path(path).exists()
        except OSError:
            still = False
        if still and tries < 600:
            with _lock:
                _trash.append((path, tries + 1, jid, time.time() + 3))
            time.sleep(1)


def remove_folder(path, defer=False, jid=None):
    """Remove a folder now, or keep trying in the background while a stopped worker still holds it open."""
    _discard_dir(path, defer=defer, jid=jid)


def cancel(jid):
    """Stop making this video now. Clips already made are kept, and it can be deleted straight away."""
    with _lock:
        job = _jobs.get(jid)
        if not job or job.get("kind") == "live":
            return False
        token = _tokens.get(jid)
        if token:
            token.stop()
        active = _active.get(jid, 0) > 0
    if job.get("status") in ("queued", "running"):
        for c in job["clips"]:
            if c.get("status") in ("queued", "rendering"):
                c.update(status="error", error="Stopped by you.")
        _set(job, status="cancelled", stage="Остановлено вами", error=None)
    if not active:
        _drop_executors(jid)
    return True


def delete(jid):
    """Remove the video and its folder. If it is still being made, it is stopped first and the folder is
    removed as soon as the worker lets go: nobody has to wait for the video to finish."""
    with _lock:
        job = _jobs.pop(jid, None)
        if not job:
            return False
        _by_user.get(job["user"], {}).pop(jid, None)
        token = _tokens.get(jid)
        if token:
            token.stop()
        active = _active.get(jid, 0) > 0
    ctx.bump(job["user"])
    _discard_dir(job["dir"], defer=active, jid=jid)
    return True


def request_render(jid, cid, changes: dict):
    job = _jobs[jid]
    clip = next(c for c in job["clips"] if c["id"] == cid)
    new = dict(clip)
    if "captions" in changes:
        new.update(clean_options({"captions": changes["captions"]}))
    if "caption_size" in changes:
        new.update(clean_options({"caption_size": changes["caption_size"]}))
    for k in ("caption_x", "caption_y", "caption_scale"):
        if k in changes and changes[k] is not None:
            new.update(clean_options({k: changes[k]}))
    for k in ("main_x", "main_y", "bait_y"):
        if k in changes and changes[k] is not None:
            new.update(clean_options({k: changes[k]}))
    editor = {k: changes[k] for k in ("volume", "muted", "speed", "rotate", "flip") if k in changes}
    if editor:
        new.update(clean_editor(editor))
    for k in ("start", "end"):
        if k in changes:
            new[k] = round(float(changes[k]), 2)
    if "src_offset" in clip:  # live clip: can only move inside the saved piece of stream
        new["start"] = max(new["start"], clip["src_offset"])
        new["end"] = min(new["end"], clip["src_end"])
    if not (math.isfinite(new["start"]) and math.isfinite(new["end"])) or new["start"] < 0:
        raise ValueError("Those times aren't valid.")
    longest = max(3600, int(job.get("duration") or 0)) if clip.get("part") else 180
    if not 3 <= new["end"] - new["start"] <= longest:
        raise ValueError(f"A clip can be 3 to {longest} seconds long.")
    for k in ("hook", "title", "description", "style", "layout"):
        if k in changes:
            new[k] = str(changes[k])[:{"hook": 60, "title": 100, "description": 2000}.get(k, 20)]
    if new.get("style") not in render.STYLES:
        new["style"] = DEFAULTS["style"]
    if new.get("layout") not in render.LAYOUTS:
        new["layout"] = DEFAULTS["layout"]
    if new.get("layout") == "gameplay" and (int(new.get("rotate") or 0) or str(new.get("flip") or "")):
        raise ValueError("Rotation and flipping are not available with the Gameplay layout.")
    if job.get("audio_fixed") and float(new.get("speed") or 1.0) != 1.0:
        raise ValueError("Speed changes are not available when the sound had to be repaired.")
    clip.update(new, status="queued")
    save(job)
    _q.put(("clip", jid, cid))


_bait_locks: dict = {}
_bait_locks_lock = threading.Lock()


def _bait_lock(path):
    with _bait_locks_lock:
        return _bait_locks.setdefault(str(path), threading.Lock())


def _bait_playlist(files, need):
    pool = list(files)
    random.shuffle(pool)
    chosen = []
    total = 0.0
    for f in pool:
        chosen.append(f)
        total += max(0.0, float(f.get("duration") or 0))
        if total >= need:
            break
    return chosen or pool[:1]


def _normal_bait(job, item, template):
    d = Path(job["dir"])
    src = d / str(item.get("file") or "")
    out = d / str(item.get("norm") or f"baits/{item.get('id')}.norm.mp4")
    if not src.is_file():
        raise RuntimeError("The video for the bottom is missing. Add it again.")
    with _bait_lock(out):
        if not out.is_file() or out.stat().st_size == 0:
            if template == "bait":
                render.normalize_bait(src, out, config.OUT_W, render.BAIT_HALF)
            else:
                render.normalize_bait(src, out, config.OUT_W, render.BAIT_SQUARE_H)
        meta = media.probe_video(out)
    return out, float(meta.get("duration") or item.get("duration") or 0)


def _damaged_input(err) -> bool:
    """Does this ffmpeg failure look like a hurt or unusual source file rather than our filter graph?"""
    text = str(err).lower()
    return any(x in text for x in ("invalid data", "error sending frames", "error while decoding", "invalid nal"))


def render_one(job, clip, words):
    stop.check()
    d = Path(job["dir"])
    clip["status"] = "rendering"
    save(job)
    try:
        if not clip.get("src") and not job.get("source_path"):
            _piece_again(job, clip, audio=not job.get("audio_broken"))
        off = clip.get("src_offset", 0.0)
        src = Path(clip["src"]) if clip.get("src") else Path(job["source_path"])
        if not clip.get("src"):
            clip["end"] = min(clip["end"], job["duration"])
        local = dict(clip, start=clip["start"] - off, end=clip["end"] - off,
                     hook=roman.latin_unless_cyrillic(clip.get("hook") or ""),
                     overlay=overlay_for_render(job), insertion=insertion_for_render(job))
        for k in ("caption_x", "caption_y", "caption_scale"):     # older clips fall back to the video's place
            if local.get(k) is not None:
                continue
            if k == "caption_scale" and local.get("caption_size") is not None:
                continue                                          # an older clip keeps its own percentage
            local[k] = (job.get("options") or {}).get(k)
        for k in ("main_x", "main_y", "bait_y"):
            if local.get(k) is None:
                local[k] = (job.get("options") or {}).get(k, 0.0)
        if job.get("audio_broken"):
            local["silent"] = True
        if job.get("audio_fixed"):
            local["audio"] = job["audio_fixed"]
        near = _caption_words(job, clip, words, off) if clip.get("captions", True) else []
        stop.check()
        speed = float(clip.get("speed") or 1.0)
        rotate = int(clip.get("rotate") or 0)
        flip = str(clip.get("flip") or "")
        need_edit = abs(speed - 1.0) > 1e-6 or rotate != 0 or flip != ""
        edited = None
        render_src, render_w, render_h = src, job["width"], job["height"]
        try:
            if need_edit:
                # Speed, rotation and flipping are baked into a short piece first. Its sound is left as it was,
                # because the normal clip step evens out loudness and then applies the person's own volume.
                edited = d / "clips" / f"{clip['id']}.edit.mp4"
                render.render_edit(src, edited, local["start"], local["end"], volume=100, muted=False,
                                   speed=speed, rotate=rotate, flip=flip, audio=not local.get("silent"))
                meta = media.probe_video(edited)
                if abs(speed - 1.0) > 1e-6 and near:
                    near = [dict(w, s=round(w["s"] / speed, 3), e=round(w["e"] / speed, 3)) for w in near]
                render_src, render_w, render_h = edited, int(meta["width"]), int(meta["height"])
                local = dict(local, start=0.0, end=float(meta["duration"]))
            template = clip.get("template")
            if template in ("bait", "bait_square"):
                files = job.get("bait_files") or []
                if not files:
                    if not job.get("bait_path") or not Path(job["bait_path"]).is_file():
                        raise RuntimeError("The video for the bottom is missing. Add it again.")
                    local["bait"] = job["bait_path"]
                else:
                    need = max(0.0, float(local["end"]) - float(local["start"]))
                    chosen = _bait_playlist(files, need)
                    if not chosen:
                        raise RuntimeError("The video for the bottom is missing. Add it again.")
                    paths, durations = [], []
                    for item in chosen:
                        path, duration = _normal_bait(job, item, template)
                        paths.append(str(path))
                        durations.append(duration)
                    local["baits"] = paths
                    local["bait_durations"] = durations
            try:
                out = render.render_clip(render_src, d / "clips", clip["id"], local, near, render_w, render_h)
            except RuntimeError as e:
                if need_edit or not _damaged_input(e):
                    raise
                # A damaged frame or an odd edit list can stop the filter graph dead. Re-encode just this piece
                # once, with ffmpeg told to keep going, and render from that clean copy.
                clean = d / "clips" / f"{clip['id']}.clean.mp4"
                clean.unlink(missing_ok=True)
                try:
                    render.render_edit(render_src, clean, local["start"], local["end"], volume=100, muted=False,
                                       audio=not local.get("silent"))
                    meta = media.probe_video(clean)
                    shift = float(local["start"])
                    if near:
                        near = [dict(w, s=round(w["s"] - shift, 3), e=round(w["e"] - shift, 3)) for w in near]
                    silent = bool(local.get("silent"))
                    if not silent and not local.get("audio"):
                        silent = not bool(meta.get("audio"))
                    local = dict(local, start=0.0, end=float(meta["duration"]), silent=silent)
                    out = render.render_clip(clean, d / "clips", clip["id"], local, near,
                                             int(meta["width"]), int(meta["height"]))
                    creators.log(job["creator"], f"Clip {clip['id']} re-encoded its source after a damaged frame")
                finally:
                    clean.unlink(missing_ok=True)
        finally:
            if edited:
                edited.unlink(missing_ok=True)
        out = dict(out)
        out["out_duration"] = out.pop("duration", out.get("out_duration"))
        clip.update(out, status="done", version=clip.get("version", 0) + 1, error=None)
        post = {k: clip[k] for k in ("title", "description", "hashtags", "hook", "start", "end", "score")}
        (d / "clips" / f"{clip['id']}.json").write_text(json.dumps(post, indent=1), encoding="utf-8")
        if clip["version"] == 1:
            clip.setdefault("made_at", time.time())
            creators.log(job["creator"], f"Clip ready (score {clip['score']}): {clip['title'] or clip['hook']}")
            save(job)
            for fn in on_clip_ready:
                try:
                    fn(job, clip)
                except Exception:  # noqa: BLE001
                    traceback.print_exc()
    except stop.Stopped:
        clip.update(status="error", error="Stopped by you.")
        save(job)
        raise
    except Exception as e:  # noqa: BLE001
        clip.update(status="error", error=safe.friendly(e, 400))
        creators.log(job["creator"], f"Clip failed: {safe.friendly(e, 200)}")
    save(job)


def _caption_words(job, clip, words, off):
    target = brain.caption_lang()
    ru = target == "ru"
    span = [round(clip["start"], 2), round(clip["end"], 2), f"{target}2"]      # captions are cached per language

    def needs_roman(w):
        # Russian stays in Cyrillic when the captions are Russian; any other script is still spelled out.
        return roman.needs_roman(w.get("w", "")) and not (ru and roman.is_cyrillic(w.get("w", "")))

    if clip.get("fixed_for") == span and clip.get("fixed_words") and not any(
            needs_roman(w) for w in clip["fixed_words"]):
        raw = clip["fixed_words"]          # already tidied for this exact span: no second AI call
    else:
        raw = [w for w in words if clip["start"] - 1 <= w["s"] <= clip["end"] + 1]
        try:
            usage.set_context(job.get("creator"), job.get("title") or "")
            raw = _caption_raw(job, clip, raw, target)
            clip.update(fixed_words=raw, fixed_for=span)
        except stop.Stopped:
            raise
        except Exception:  # noqa: BLE001 - captions still render with the words as heard
            pass
    # the last word on it: whatever was said, nothing is drawn in Hindi or Urdu script
    raw = [dict(w, w=roman.to_roman(w["w"])) if needs_roman(w) else w for w in raw] if ru else roman.words(raw)
    return [dict(w, s=w["s"] - off, e=w["e"] - off) for w in raw]


CAPTION_CHUNK = 10 * 60        # the AI tidies captions in stretches this long, even inside one whole-video clip


def _caption_raw(job, clip, raw, target):
    """Tidy the caption wording. A whole-video clip can be hours long, so it is sent to the AI in short stretches:
    one huge request would be slow to answer and easier for the AI service to refuse."""
    start, end = float(clip["start"]), float(clip["end"])
    if not raw or end - start <= CAPTION_CHUNK:
        return brain.captions(raw, job.get("lang") or "", job.get("title") or "",
                              youtube_english=lambda: _english_part(job, clip), target=target)
    out, a = [], start
    while a < end:
        b = min(end, a + CAPTION_CHUNK)
        lo = start - 1 if a == start else a
        hi = end + 1 if b >= end else b
        part = [w for w in raw if lo <= w["s"] < hi]
        if part:
            piece = dict(clip, start=a, end=b)
            out += brain.captions(part, job.get("lang") or "", job.get("title") or "",
                                  youtube_english=lambda piece=piece: _english_part(job, piece), target=target)
        a = b
    return out


CLIP_MINUTES = float(config.env("NAREZALKA_CLIP_MINUTES", "15"))     # the longest one clip may take to make


def _wait_for_clips(job, futures, began, workers):
    """Wait for a video's clips, but not for ever. A clip that hangs (a download that stalls, an encoder that
    freezes) used to keep the whole video "in progress", and no other clip could be re-made. Now it is marked as
    failed after CLIP_MINUTES and the video finishes with the clips that did work."""
    left, given_up = list(futures), 0
    late = "This clip took too long and was stopped. Open it and press Save and re-make to try again."
    while left:
        if stop.stopped():
            for _f, clip in left:
                if clip.get("status") in ("queued", "rendering"):
                    clip.update(status="error", error="Stopped by you.")
            save(job)
            return
        still = []
        for f, clip in left:
            if f.done():
                try:
                    f.result()
                except stop.Stopped:
                    pass
                continue
            t = began.get(clip["id"])
            length = float(clip.get("end") or 0) - float(clip.get("start") or 0)
            limit = max(CLIP_MINUTES * 60, length * 4)
            if (t and time.time() - t > limit) or (not t and given_up >= workers):
                given_up += 1
                clip.update(status="error", error=late)
                creators.log(job["creator"], f"Clip stopped after {round(limit / 60)} minutes: {clip.get('title') or clip.get('hook') or clip['id']}")
                save(job)
                continue
            still.append((f, clip))
        left = still
        if left:
            time.sleep(1)


def _english_part(job, clip):
    """YouTube's English captions for just this clip, for a video in another language. Fetched once per video."""
    if (job.get("source") or {}).get("type") != "url":
        return None
    f = Path(job["dir"]) / "words_en.json"
    if f.is_file():
        en = json.loads(f.read_text(encoding="utf-8"))
    else:
        try:
            en = media.youtube_english_words(job["source"]["url"]) or []
        except stop.Stopped:
            raise
        except Exception:  # noqa: BLE001 - YouTube often refuses its translations: the AI translates instead
            en = []
        f.write_text(json.dumps(en), encoding="utf-8")       # asked once per video, refused or not
    return [w for w in en if clip["start"] - 0.5 <= w["s"] <= clip["end"] + 0.5]


LONG_VIDEO = 40 * 60   # above this, fetch only the pieces that become clips
PAD = 8                # seconds kept either side of a fetched piece, so clips can be re-trimmed


def _piece_again(job, clip, audio=True):
    """Remaking a clip whose own piece of the video was never fetched (its first try failed) and whose whole video
    is not here: fetch the piece now, cut exactly at the asked time, so no sound matching is needed."""
    src = job.get("source") or {}
    if src.get("type") != "url" or not src.get("url"):
        raise RuntimeError("The original video is no longer here, so this clip can't be made again. Add the video again.")
    d = Path(job["dir"])
    want = max(0.0, clip["start"] - PAD)
    until = clip["end"] + PAD if not job.get("duration") else min(job["duration"], clip["end"] + PAD)
    try:
        piece = media.download_section(src["url"], d / "clips", f"{clip['id']}.src", want, until,
                                       int(job["options"]["quality"]), exact=True)
        meta = media.probe(piece) if audio else media.probe_video(piece)
    except stop.Stopped:
        raise
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"Could not fetch this part of the video: {safe.friendly(e, 250)}") from e
    clip.update(src=str(piece), src_offset=round(want, 2), src_end=round(want + meta["duration"], 2))
    clip["end"] = min(clip["end"], clip["src_end"])
    job.setdefault("width", meta["width"])
    job.setdefault("height", meta["height"])


def _fetch_piece(job, clip, full_audio):
    """Long videos: download just this clip's stretch and pin down exactly where it starts."""
    d = Path(job["dir"])
    o = job["options"]
    if len(full_audio) == 0:
        try:
            _piece_again(job, clip, audio=False)
        except stop.Stopped:
            raise
        except Exception as e:  # noqa: BLE001
            clip.update(status="error", error=f"Could not fetch this part of the video: {safe.friendly(e, 250)}")
        return
    try:
        stop.check()
        want = max(0.0, clip["start"] - PAD)
        piece = media.download_section(job["source"]["url"], d / "clips", f"{clip['id']}.src", want,
                                       min(job["duration"], clip["end"] + PAD), int(o["quality"]))
        wav = d / "clips" / f"{clip['id']}.wav"
        media.extract_audio(piece, wav)
        part = media.load_audio(wav)
        wav.unlink(missing_ok=True)
        meta = media.probe(piece)
        off = media.find_offset(full_audio, part, want)
        clip.update(src=str(piece), src_offset=round(off, 2), src_end=round(off + meta["duration"], 2))
        clip["start"], clip["end"] = max(clip["start"], clip["src_offset"]), min(clip["end"], clip["src_end"])
        job.setdefault("width", meta["width"])
        job.setdefault("height", meta["height"])
    except stop.Stopped:
        raise
    except Exception as e:  # noqa: BLE001
        clip.update(status="error", error=f"Could not fetch this part of the video: {safe.friendly(e, 250)}")


BLOCK = 10 * 60         # long videos are transcribed and clipped one block at a time
PROGRESSIVE_FROM = 20 * 60


def _covers(words: list, start: float, end: float) -> bool:
    """Is a borrowed transcript good enough to find clips with? It has to reach the end of the part being clipped
    and have a normal amount of talking in it; otherwise our own model writes the transcript."""
    inside = [w for w in words if start <= w["s"] <= end]
    minutes = max(0.5, (end - start) / 60)
    return len(inside) >= 25 * minutes and inside[-1]["s"] >= start + 0.85 * (end - start)


def _split_ranges(lo: float, hi: float, parts: int, overlap=None) -> list:
    span = hi - lo
    parts = max(1, int(parts))
    if span <= 0:
        return []
    parts = min(parts, max(1, int(span // 3)))
    base = span / parts
    if overlap is None:
        overlap = config.PART_OVERLAP_SEC
    overlap = min(max(0.0, float(overlap)), base * 0.2)
    step = base - overlap
    out = []
    for i in range(parts):
        start = lo + i * step
        end = hi if i == parts - 1 else start + base
        out.append((round(start, 2), round(end, 2)))
    return out


def _facecam(job) -> list | None:
    """Where the webcam is in the source: once for the whole video, for every clip of it.

    Only a sure answer is used. A box that is a scoreboard drawn over the game would
    put a picture of a scoreboard in the corner of the clip. One frame is also shown to
    the AI, which tells a person from a game character better than any measurement can;
    what it says is measured again on the picture, so it cannot do any harm."""
    path = job.get("source_path")
    if not path or not Path(path).is_file():
        return None
    try:
        box = facecam.detect(path, ask=brain.look_for_facecam)
    except stop.Stopped:
        raise
    except Exception:  # noqa: BLE001 - a missing facecam is not a failure
        return None
    if not box or box.get("conf") != "high":
        return None
    job["facecam"] = [box["x"], box["y"], box["w"], box["h"]]
    return job["facecam"]


def _apply_source_edit(job, src: Path) -> Path:
    """The editor's cut of the uploaded video, made once before anything is transcribed or clipped.

    Speed, rotation and flipping need a real working copy. Volume is kept as a setting and applied to each clip
    after loudness is evened out, the same way the app treats every other clip."""
    edit = job.get("edit") or {}
    if not edit:
        return src
    info = media.probe_video(src)
    duration = float(info.get("duration") or 0)
    start = max(0.0, float(edit.get("start") or 0.0))
    end = float(edit["end"]) if edit.get("end") is not None else duration
    if duration:
        start = min(start, max(0.0, duration - 0.1))
        end = min(end, duration)
    if end - start < 1.0:
        raise RuntimeError("The part chosen in the editor is too short. Choose at least one second.")
    speed = float(edit.get("speed") or 1.0)
    rotate = int(edit.get("rotate") or 0)
    flip = str(edit.get("flip") or "")
    if (job.get("options") or {}).get("layout") == "gameplay":
        rotate, flip = 0, ""          # the facecam layout cannot carry a turned or mirrored source
    volume = int(edit.get("volume", 100))
    muted = bool(edit.get("muted"))
    job["edit_volume"], job["edit_muted"] = volume, muted
    if edit_changes_source(edit, duration):
        out = Path(job["dir"]) / "source-edit.mp4"
        _set(job, stage="Применяем ваши правки", progress=max(0.02, float(job.get("progress") or 0)))
        render.render_edit(src, out, start, end, volume=100, muted=False, speed=speed, rotate=rotate,
                           flip=flip, audio=bool(info.get("audio")))
        job["source_original"] = str(src)        # kept, so the original can be edited again later
        job["original_duration"] = duration
        job["original_width"], job["original_height"] = info["width"], info["height"]
        edited = media.probe_video(out)
        job.update(source_path=str(out), duration=edited["duration"], width=edited["width"],
                   height=edited["height"])
        job["source"]["path"] = str(out)          # resume and clipping work from the edited copy
        job["thumb"] = bool(media.save_thumb(Path(job["dir"]), video=out))
        opts = job.get("options") or {}
        opts["range_start"], opts["range_end"] = None, None       # the working copy is already cut
    else:
        job.setdefault("duration", duration)
        job.setdefault("width", info["width"])
        job.setdefault("height", info["height"])
    job.pop("edit", None)
    job["edited"] = True
    save(job)
    return Path(job.get("source_path") or src)


def _run_job(job):
    import math
    from concurrent.futures import ThreadPoolExecutor
    stop.check()
    d = Path(job["dir"])
    o = job["options"]
    split = o.get("mode") == "split"
    whole = o.get("mode") == "whole"
    uncut = split or whole
    parts = int(o.get("parts") or 5)
    src = job["source"]
    job.setdefault("edit_volume", 100)
    job.setdefault("edit_muted", False)
    # Which game this is: what the creator set, or what the title says. It decides the extra rules the AI
    # reads and the tags every post carries.
    game = job.get("game") or ""
    if not game and job.get("creator"):
        try:
            game = (creators.get(job["creator"]) or {}).get("game") or ""
        except Exception:  # noqa: BLE001
            game = ""
    if not game:
        game = games.detect(job["title"], src.get("name"))[0] or ""
    if game and job.get("game") != game:
        job["game"] = game
    t0 = time.time()
    notes = []
    face = False       # where the webcam is in the source, found once; False means not looked for yet
    usage.set_context(job["creator"], job["title"] or src.get("name"))
    resuming = bool(job.pop("resume", False)) and (d / "words.json").is_file()
    if resuming:   # after a restart: keep the transcript parts, clips and AI answers already made, and carry on
        _set(job, status="running", stage="Продолжаем с места остановки", error=None)
    else:
        _set(job, status="running", stage="Извлекаем звук", progress=0.03, error=None, clips=[], ai={}, done_blocks=0)
    fetch = ThreadPoolExecutor(1)
    _track_executor(job["id"], fetch)
    video = None
    if src["type"] == "url":
        if job.get("edit"):
            raise RuntimeError("Editing before clipping works on uploaded files. Add this video as a file to edit it.")
        stop.check()
        meta = media.info(src["url"])
        if meta["kind"] != "video":
            raise RuntimeError("That link is a channel or playlist, not a single video. Paste the link of one video.")
        if ((o["range_end"] or meta["duration"]) - (o["range_start"] or 0)) > config.MAX_VIDEO_HOURS * 3600:
            raise RuntimeError(f"That is longer than {config.MAX_VIDEO_HOURS:g} hours. Choose a shorter part of it under Options.")
        if meta["is_live"]:
            raise RuntimeError("This link is a live stream, so it would never finish downloading. Open the creator, "
                               "put this link under Setup, and press Start recording instead.")
        _set(job, title=meta["title"], uploader=meta["uploader"], duration=meta["duration"])
        if not job.get("thumb") and media.save_thumb(d, url=src["url"]):
            _set(job, thumb=True)
        usage.set_context(job["creator"], meta["title"])
        span = (o["range_end"] or meta["duration"]) - (o["range_start"] or 0)
        pieces = span > LONG_VIDEO or meta["duration"] <= 0
        if not pieces:  # shorter video: fetch all of it in the background while the audio is worked on
            video = fetch.submit(media.download, src["url"], d, int(o["quality"]))
        seen = [-1.0]

        def got(p):                       # the bar moves in whole percents: no need to save the file a hundred times a second
            stop.check()
            if p - seen[0] >= 0.01 or p >= 1:
                seen[0] = p
                _set(job, progress=0.03 + 0.1 * p)

        audio_file = media.download_audio(src["url"], d, got)
        stop.check()
    else:
        pieces, audio_file = False, Path(src["path"])
        stop.check()
        info = media.probe_video(audio_file)
        if info["duration"] > config.MAX_VIDEO_HOURS * 3600:
            raise RuntimeError(f"That video is longer than {config.MAX_VIDEO_HOURS:g} hours, which is the limit.")
        _set(job, source_path=str(audio_file), width=info["width"], height=info["height"], duration=info["duration"])
        if job.get("edit"):
            audio_file = _apply_source_edit(job, audio_file)
        if not job.get("thumb") and media.save_thumb(d, video=audio_file):
            _set(job, thumb=True)
    wav = d / "audio.wav"
    fixed = d / "audio_fixed.wav"
    asr = d / "audio_asr.wav"
    audio_broken = False
    audio_partial = False
    reused = False
    if resuming and job.get("audio_fixed") and job.get("audio_asr"):
        old_fixed, old_asr = Path(job["audio_fixed"]), Path(job["audio_asr"])
        if old_fixed.is_file() and old_asr.is_file():
            try:
                audio = media.load_audio(old_asr)
                fixed, asr, reused = old_fixed, old_asr, True
                audio_partial = True
            except Exception:  # noqa: BLE001
                reused = False
    if not reused:
        stop.check()
        try:
            media.extract_audio(audio_file, wav)
            audio = media.load_audio(wav)
            stop.check()
        except stop.Stopped:
            raise
        except Exception as e:
            wav.unlink(missing_ok=True)
            try:
                ok, bad = media.extract_audio_salvage(audio_file, fixed, float(job["duration"] or 0),
                                                      rate=48000, channels=2)
            except stop.Stopped:
                raise
            except Exception:  # noqa: BLE001
                ok, bad = False, 0.0
            if ok:
                try:
                    media.extract_audio(fixed, asr)
                    audio = media.load_audio(asr)
                except stop.Stopped:
                    raise
                except Exception:  # noqa: BLE001
                    ok = False
            if ok:
                audio_partial = True
                job["audio_fixed"], job["audio_asr"] = str(fixed), str(asr)
                notes.append(f"The sound is damaged in about {max(1, round(bad))} seconds; those seconds are silent.")
                _set(job, audio_partial=True, audio_fixed=job["audio_fixed"], audio_asr=job["audio_asr"])
            else:
                fixed.unlink(missing_ok=True)
                asr.unlink(missing_ok=True)
                if not uncut:
                    raise RuntimeError("The sound in this video can't be read, so narezalka can't find the best moments. "
                                       "Choose 'Whole video in parts' or 'Full video' instead.") from e
                audio_broken = True
                audio = []
                notes.append("The sound in this video can't be read, so the parts were made without captions." if split else
                             "The sound in this video can't be read, so the full video was made without captions.")
                _set(job, audio_broken=True)
    stop.check()
    wav.unlink(missing_ok=True)
    if src["type"] == "url":
        audio_file.unlink(missing_ok=True)
    if not job["duration"]:
        if audio_broken:
            raise RuntimeError("The sound in this video is damaged and its length could not be read.")
        job["duration"] = len(audio) / 16000
    if audio_broken:
        lo = int((o["range_start"] or 0) * 16000)
        hi = int((o["range_end"] or job["duration"]) * 16000)
        span = (hi - lo) / 16000
        db = []
    else:
        lo = int((o["range_start"] or 0) * 16000)
        hi = min(len(audio), int(o["range_end"] * 16000)) if o["range_end"] else len(audio)
        span = (hi - lo) / 16000
        db = media.loudness_per_second(audio[lo:hi])
    if hi <= lo:
        raise RuntimeError("The chosen part is empty: its start is at or past the end of the video.")
    loud_stats = (float(db.mean()), float(db.std())) if not audio_broken and len(db) else None
    motion = None
    if (config.SMART_PICKS and not audio_broken and not uncut and job.get("source_path")
            and span <= config.SMART_PICKS_MAX_MIN * 60):
        try:
            pairs = quality.motion_map(job["source_path"])
        except Exception:  # noqa: BLE001 - a missing ffmpeg or an unreadable file must not stop the job
            pairs = []
        if pairs:
            base, need = lo / 16000, max(1, int(span) + 2)
            motion = [0.0] * need
            for t, v in pairs:
                i = int(t - base)
                for k in (i, i + 1):                 # a bucket covers about two seconds
                    if 0 <= k < need:
                        motion[k] = max(motion[k], v)
    if not audio_broken and not transcribe.model_ready() and not transcribe.REMOTE:
        from . import fetch_model
        _set(job, stage="Загружаем модель речи (один раз, около 480 МБ)")
        fetch_model.ensure()
        _set(job, stage="Пишем транскрипт")

    vlock, vstate = threading.Lock(), {}

    def whole_video():
        """Wait for the background download once; retry it, or give up and use pieces."""
        stop.check()
        with vlock:
            if "path" not in vstate:
                path = None
                try:
                    path = video.result()
                except stop.Stopped:
                    raise
                except Exception as e:  # noqa: BLE001 - sites sometimes refuse a download
                    notes.append(f"Video download refused once ({str(e)[-80:]}), retrying")
                    try:
                        path = media.download(src["url"], d, int(o["quality"]))
                    except stop.Stopped:
                        raise
                    except Exception as e2:  # noqa: BLE001
                        notes.append(f"Whole-video download failed ({str(e2)[-80:]}), fetching clip parts instead")
                if path:
                    info = media.probe(path)
                    job.update(source_path=str(path), width=info["width"], height=info["height"])
                vstate["path"] = path
            return vstate["path"]

    exact = {}      # clip id -> (from, to, words): our own model's words for just that clip

    began = {}      # clip id -> when work on it started

    def make(clip, words_now):
        stop.check()
        began[clip["id"]] = time.time()
        if src["type"] == "url" and (pieces or not whole_video()):
            _fetch_piece(job, clip, audio)
            stop.check()
        if clip["status"] != "error" and clip.get("captions", True) and yt and yt[1].lower().startswith("en"):
            # The clip was found with YouTube's transcript. What is shown on screen comes from our own model,
            # run on just this clip: full punctuation, nothing blanked out, timings to the word.
            a0, b0 = max(lo, int((clip["start"] - 1.5) * 16000)), min(hi, int((clip["end"] + 1.5) * 16000))
            try:
                tw = [dict(w, s=round(w["s"] + a0 / 16000, 2), e=round(w["e"] + a0 / 16000, 2)) for w in transcribe.transcribe(audio[a0:b0])]
            except stop.Stopped:
                raise
            except Exception:  # noqa: BLE001 - the clip is still made, with YouTube's words
                tw = []
            if len(tw) >= 3:
                exact[clip["id"]] = (a0 / 16000, b0 / 16000, tw)
                words_now = tw
        stop.check()
        if clip["status"] != "error":
            render_one(job, clip, words_now)

    cpus = os.cpu_count() or 4
    renders = ThreadPoolExecutor(2 if cpus < 8 else min(6, cpus // 6))  # more clips made at once on a bigger machine
    _track_executor(job["id"], renders)
    futures = []
    step = BLOCK * 16000 if span > PROGRESSIVE_FROM else hi - lo
    blocks = [] if audio_broken else ([(x, min(hi, x + step)) for x in range(lo, hi, step)] or [(lo, hi)])
    words, tokens, model = [], 0, None
    done_blocks = 0
    yt = None
    if not audio_broken and src["type"] == "url" and config.YT_TRANSCRIPT and media.is_youtube(src["url"]):
        stop.check()
        try:
            yt = media.youtube_words(src["url"])
        except stop.Stopped:
            raise
        except Exception:  # noqa: BLE001 - no transcript to borrow: ours is written as usual
            yt = None
        if yt and not _covers(yt[0], lo / 16000, hi / 16000):
            yt = None
        job["transcript_from"] = "youtube" if yt else "own"
        job["lang"] = yt[1] if yt else ""          # the language spoken, when YouTube says (decides the captions)
    if resuming:
        try:
            words = json.loads((d / "words.json").read_text(encoding="utf-8"))
        except ValueError:
            words = []
        done_blocks = min(int(job.get("done_blocks", 0)), len(blocks)) if words else 0
        tokens, model = int((job.get("ai") or {}).get("tokens", 0)), (job.get("ai") or {}).get("model")
        if done_blocks < len(blocks):     # words past the last finished part are transcribed again
            cut = blocks[done_blocks][0] / 16000
            words = [w for w in words if w["s"] < cut]
        for c in job["clips"]:            # clips found before the restart that were not finished yet
            if c.get("status") not in ("done", "error"):
                c["status"] = "queued"
                futures.append((renders.submit(ctx.bind(make), c, list(words)), c))
        save(job)
    # The transcript of the next part is written while the AI is still reading this one (the AI is a wait on the
    # network, the transcript is work on this machine), so neither waits for the other.
    ahead = ThreadPoolExecutor(2, thread_name_prefix="ahead")
    _track_executor(job["id"], ahead)
    heard, now_on = {}, [done_blocks]

    def hear(i):
        stop.check()
        if i < len(blocks) and i >= done_blocks and i not in heard:
            a_, b_ = blocks[i]
            last = [0.0]

            def tp(p, i=i, a_=a_, b_=b_):
                stop.check()
                if now_on[0] == i and p - last[0] > 0.05:      # only the part being shown moves the bar
                    last[0] = p
                    _set(job, progress=max(job["progress"], 0.14 + 0.78 * ((a_ - lo) + p * (b_ - a_)) / max(1, hi - lo)))
            heard[i] = ahead.submit(ctx.bind(transcribe.transcribe), audio[a_:b_], tp)

    # The ad breaks and static screens of the whole video, found once. It reads the video end to end,
    # so it is done here rather than for each clip, and only when asked for.
    statics = [] if uncut else (quality.static_ranges(job.get("source_path") or "") if config.SKIP_STATIC else [])
    for bi, (a, b) in enumerate(blocks):
        stop.check()
        if bi < done_blocks:
            continue                      # transcribed and checked by the AI before the restart
        shift = a / 16000
        where = f" (minute {round((a - lo) / 16000 / 60)} of {round(span / 60)})" if len(blocks) > 1 else ""
        if yt:
            _set(job, stage="Читаем транскрипт" + where)
            bw = [dict(w, s=round(w["s"] - shift, 2), e=round(w["e"] - shift, 2)) for w in yt[0] if a / 16000 <= w["s"] < b / 16000]
        else:
            _set(job, stage="Пишем транскрипт" + where)
            now_on[0] = bi
            hear(bi)
            hear(bi + 1)
            bw = heard.pop(bi).result()
        stop.check()
        _set(job, progress=max(job["progress"], 0.14 + 0.78 * (b - lo) / max(1, hi - lo)))
        words += [dict(w, s=round(w["s"] + shift, 2), e=round(w["e"] + shift, 2)) for w in bw]
        (d / "words.json").write_text(json.dumps(words), encoding="utf-8")
        if uncut:
            job["done_blocks"] = bi + 1
            save(job)
            continue
        _set(job, stage="Ищем лучшие моменты" + where, word_count=len(words))
        left = int(o["max_clips"]) - len(job["clips"])
        if left <= 0 or len(bw) < 8:
            job["done_blocks"] = bi + 1
            save(job)
            continue
        quota = max(1, math.ceil(left / (len(blocks) - bi)))
        s0 = int((a - lo) / 16000)
        n_sec = int((b - a) / 16000) + 1
        found, ai = brain.find_clips(bw, db[s0: s0 + n_sec], (b - a) / 16000, job["title"],
                                     job["uploader"], quota, int(o["min_len"]), int(o["max_len"]), notes.append, game=game,
                                     min_score=65 if o.get("pick_quality") == "strict" else 40,
                                     loud_stats=loud_stats,
                                     motion=(motion[s0: s0 + n_sec] if motion is not None else None))
        stop.check()
        tokens += ai.get("tokens", 0)
        model = ai.get("model") or model
        if ai.get("note"):
            notes.append(ai["note"])
        if found and statics:
            # A commercial or a "be right back" slate is not a clip. Any clip that sits mostly inside one
            # is dropped.
            keep = []
            for c in found:
                a_s, b_s = c["start"] + shift, c["end"] + shift
                inside = quality.static_overlap(a_s, b_s, statics)
                if inside > 0.5 * max(1.0, b_s - a_s):
                    notes.append(f"A clip from {round(a_s)}s was left out: it sat in an ad break or a static screen.")
                else:
                    keep.append(c)
            found = keep
        if found and job["clips"]:       # a moment that spans a block edge must not be clipped twice
            existing = [{"start": c["start"], "end": c["end"]} for c in job["clips"]]
            found = [c for c in found if not brain._overlaps(c["start"] + shift, c["end"] + shift, existing)]
        for c in found:
            stop.check()
            c.update(id=f"clip{len(job['clips']) + 1:02d}", start=round(c["start"] + shift, 2),
                     end=round(c["end"] + shift, 2), style=o["style"], layout=o["layout"],
                     template=o.get("template", "standard"),
                     caption_size=o.get("caption_size", 100),
                     caption_x=o.get("caption_x"), caption_y=o.get("caption_y"), caption_scale=o.get("caption_scale", 1.0),
                     volume=job.get("edit_volume", 100), muted=bool(job.get("edit_muted")),
                     captions=o.get("captions", True), status="queued", version=0)
            c["hook"] = clip_hook(c.get("hook"), o)   # the person's own line, the AI's hook, or nothing
            if o.get("description_text"):  # ...and their own description, exactly as written
                c["description"], c["fixed_description"] = o["description_text"], True
            else:                          # no description of their own: 3 to 5 fitting hashtags go at the end of the AI's
                hashtags.apply(c, words, job["title"], job["uploader"], game)
            # Only the gameplay layout uses a webcam, so it is only looked for then, and only once: a
            # stream with no webcam is not looked for again on every clip of it.
            if o["layout"] == "gameplay" and face is False:
                face = _facecam(job)
            if face:
                c["facecam"] = face
            job["clips"].append(c)
            futures.append((renders.submit(ctx.bind(make), c, list(words)), c))
        job["ai"] = {"model": model, "tokens": tokens, "note": "", "log": notes[-5:]}
        job["done_blocks"] = bi + 1       # a restart from here on carries on with the next part
        save(job)
    if uncut and not job["clips"]:
        _set(job, stage="Создаём полное видео" if whole else "Режем видео на части", progress=0.92)
        ranges = [(round(lo / 16000, 2), round(hi / 16000, 2))] if whole else _split_ranges(lo / 16000, hi / 16000, parts)
        for i, (start, end) in enumerate(ranges):
            stop.check()
            c = {"id": f"clip{len(job['clips']) + 1:02d}", "start": start, "end": end,
                 "title": "Full video" if whole else f"Part {i + 1}",
                 "hook": clip_hook("", o),
                 "description": o.get("description_text") or "", "hashtags": [], "score": 0,
                 "reason": "The whole video, with no cuts" if whole else f"Part {i + 1} of {len(ranges)}",
                 "style": o["style"], "layout": o["layout"],
                 "caption_size": o.get("caption_size", 100),
                 "caption_x": o.get("caption_x"), "caption_y": o.get("caption_y"), "caption_scale": o.get("caption_scale", 1.0),
                 "captions": o.get("captions", True) and not audio_broken,
                 "volume": job.get("edit_volume", 100), "muted": bool(job.get("edit_muted")),
                 "template": o.get("template", "standard"), "part": True, "silent": audio_broken,
                 "status": "queued", "version": 0}
            if whole:
                c["whole"] = True
            if o.get("description_text"):
                c["fixed_description"] = True
            job["clips"].append(c)
            futures.append((renders.submit(ctx.bind(make), c, list(words)), c))
        save(job)
    if futures:
        _set(job, stage="Завершаем клипы", progress=max(job["progress"], 0.92))
    _wait_for_clips(job, futures, began, renders._max_workers)
    stop.check()
    if exact:           # keep our own words for the clips in the saved transcript, so editing a clip later uses them
        for a_s, b_s, tw in exact.values():
            words = [w for w in words if not a_s <= w["s"] < b_s] + tw
        words.sort(key=lambda w: w["s"])
        (d / "words.json").write_text(json.dumps(words), encoding="utf-8")
    renders.shutdown(wait=False)
    ahead.shutdown(wait=False)
    fetch.shutdown(wait=False)
    del audio
    clips = job["clips"]
    if uncut:
        made = "parts" if split else "full video"
        if audio_broken:
            note = f"The sound in this video can't be read, so the {made} has no captions."
        elif audio_partial:
            note = f"The sound is damaged in a few seconds; those seconds are silent in the {made}."
        else:
            note = ""
        job["ai"] = {"model": "", "tokens": 0, "log": [], "note": note}
    else:
        job["ai"] = {"model": model, "tokens": tokens, "log": notes[-5:],
                     "note": "The AI was unavailable, so clips were picked by loudness only." if clips and not model else ""}
        if audio_partial and not job["ai"]["note"]:
            job["ai"]["note"] = "The sound is damaged in a few seconds; those seconds are silent in the clips."
    stage = "Готово" if clips else "Готово, но достойных моментов не найдено"
    stop.check()
    _set(job, status="done", stage=stage, progress=1.0, took=round(time.time() - t0))
    try:
        from . import notices
        name = job.get("title") or job["source"].get("name") or "your video"
        notices.add(job.get("user"), "clips", f"{len(clips)} clip{'s' if len(clips) != 1 else ''} ready" if clips else "Nothing clip-worthy found",
                    name, f"/app/creators/{job['creator']}" if job.get("creator") else "/app/videos")
    except Exception:  # noqa: BLE001
        pass
    creators.log(job["creator"], f"Video finished with {len(clips)} clips in {round(time.time() - t0)}s: {job['title']}")


def _worker(quick_only=False):
    while True:
        kind, a, cid = _q.get(quick_only)
        if kind == "fn":
            try:
                a()
            except Exception:  # noqa: BLE001
                traceback.print_exc()
            continue
        job = _jobs.get(a)
        if not job or (kind == "job" and job.get("status") == "cancelled"):
            if kind == "job":
                _q.done()
            continue
        with _lock:
            work = _tokens.get(a)
            mine = work is None
            if mine:
                work = _tokens[a] = stop.Token()
            _active[a] = _active.get(a, 0) + 1
        token = ctx._uid.set(job["user"])  # everything this job does runs as its owner
        made = stop.set_token(work)
        try:
            if kind == "job":
                _run_job(job)
            else:
                clip = next(c for c in job["clips"] if c["id"] == cid)
                words = []
                if clip.get("captions", True):
                    words = json.loads((Path(job["dir"]) / "words.json").read_text(encoding="utf-8"))
                render_one(job, clip, words)
        except stop.Stopped:
            if kind == "job":
                for c in job["clips"]:
                    if c.get("status") in ("queued", "rendering"):
                        c.update(status="error", error="Stopped by you.")
                _set(job, status="cancelled", stage="Остановлено вами", error=None)
                creators.log(job["creator"], f"Video stopped by you: {job.get('title')}")
            else:
                try:
                    clip = next(c for c in job["clips"] if c["id"] == cid)
                    clip.update(status="error", error="Stopped by you.")
                    save(job)
                except (StopIteration, KeyError):
                    pass
        except Exception as e:  # noqa: BLE001
            try:
                (Path(job["dir"]) / "error.log").write_text(traceback.format_exc(), encoding="utf-8")
            except OSError:
                pass
            if kind == "job":
                for c in job["clips"]:
                    if c.get("status") in ("queued", "rendering"):
                        c.update(status="error", error="The video stopped before this clip was made.")
                _set(job, status="error", error=safe.friendly(e), stage="Остановлено")
                creators.log(job["creator"], f"Video failed: {safe.friendly(e)[:200]}")
        finally:
            stop.reset_token(made)
            ctx._uid.reset(token)
            with _lock:
                if mine:
                    _tokens.pop(a, None)
                left = _active.get(a, 1) - 1
                if left > 0:
                    _active[a] = left
                else:
                    _active.pop(a, None)
            if kind == "job":
                _drop_executors(a)
                _q.done()


def _pick_up_after_restart():
    """Videos and single clips that were being made when the server stopped: queued again, oldest first."""
    waiting = sorted((j for j in all_jobs() if j.get("status") == "queued" and j.get("resume")), key=lambda j: j["created"])
    for j in waiting:
        _q.put(("job", j["id"], None), user=j["user"])
    for j in all_jobs():
        for cid in j.pop("remake", []):
            _q.put(("clip", j["id"], cid))
        if j.get("status") == "done":
            save(j)


def start():
    load.start()
    load_all()
    _pick_up_after_restart()
    for _ in range(max(1, config.JOB_WORKERS)):
        threading.Thread(target=_worker, daemon=True).start()
    threading.Thread(target=_worker, args=(True,), daemon=True).start()   # re-making a single clip never waits behind whole videos
    threading.Thread(target=_live_worker, daemon=True).start()
    threading.Thread(target=_trash_worker, daemon=True).start()          # removes folders a stopped worker held open
