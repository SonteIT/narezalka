"""The small editor: trim, volume, speed and picture changes, on a video or on one clip."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

os.environ["NAREZALKA_DATA"] = tempfile.mkdtemp(prefix="pc-editor-")
os.environ["DATABASE_URL"] = ""
os.environ["NAREZALKA_FETCH_MODEL"] = "0"
os.environ["NAREZALKA_UPDATE_CHECK"] = "0"
os.environ["NAREZALKA_ACCOUNTS"] = "0"
os.environ["NAREZALKA_PUBLIC_URL"] = "http://127.0.0.1:8765"
sys.path.insert(0, ".")
from studio import auth, ctx, db, jobs, media, render, transcribe  # noqa: E402

db.init()
fails = []


def check(name, ok, extra=""):
    print(("PASS " if ok else "FAIL ") + name + (f"  {extra}" if extra and not ok else ""))
    ok or fails.append(name)


u, _ = auth._create("editor@example.com", "Editor", password_hash="x")
with ctx.as_user(u.id):
    e = jobs.clean_edit({"start": 1, "end": 3, "volume": 150, "muted": False, "speed": 1.5, "rotate": 90, "flip": "h"})
    check("the editor settings are accepted", (e["start"], e["end"], e["volume"], e["speed"], e["rotate"], e["flip"]) ==
          (1.0, 3.0, 150, 1.5, 90, "h"))
    check("volume is kept inside 0-200", jobs.clean_edit({"volume": 500})["volume"] == 200)
    check("speed is kept inside 0.5-2", jobs.clean_edit({"speed": 9})["speed"] == 2.0)
    for bad in ({"rotate": 45}, {"flip": "sideways"}, {"muted": "yes"}, {"start": -2}):
        try:
            jobs.clean_edit(bad)
            check(f"nonsense editor setting {bad} is refused", False)
        except ValueError:
            check(f"nonsense editor setting {bad} is refused", True)
    check("a full-length, unchanged edit does not need a new source",
          not jobs.edit_changes_source({"start": 0, "end": 4}, 4))
    check("speed needs a new source", jobs.edit_changes_source({"speed": 2}, 4))

work = Path(tempfile.mkdtemp(prefix="pc-editor-work-"))
have_ffmpeg = bool(shutil.which("ffmpeg"))

if have_ffmpeg:
    src = work / "src.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=10",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=4", "-t", "4", "-c:v", "libx264",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", str(src)], check=True)

    def audio_rms(path):
        wav = work / f"{Path(path).stem}.wav"
        media.extract_audio(Path(path), wav)
        a = media.load_audio(wav)
        return float(abs(a).mean())

    out = work / "cut.mp4"
    render.render_edit(src, out, 1, 3, speed=2)
    info = media.probe(out)
    check("speed makes the picked part half as long", abs(info["duration"] - 1.0) < 0.2, str(info))
    check("the edited source keeps its own shape", (info["width"], info["height"]) == (320, 180))

    rot = work / "rot.mp4"
    render.render_edit(src, rot, 0, 4, rotate=90)
    rinfo = media.probe(rot)
    check("a quarter turn swaps width and height", (rinfo["width"], rinfo["height"]) == (180, 320), str(rinfo))

    quiet = work / "quiet.mp4"
    render.render_edit(src, quiet, 0, 4, volume=40)
    loud, soft = audio_rms(src), audio_rms(quiet)
    check("lower volume makes the sound quieter", soft < loud * 0.75, f"{soft} of {loud}")

    silent = work / "silent.mp4"
    render.render_edit(src, silent, 0, 4, muted=True)
    check("mute makes the sound silent", audio_rms(silent) < 5)

    clips = work / "clips"
    normal = render.render_clip(src, clips, "normal", {"start": 0, "end": 2, "captions": False,
                                                      "style": "bounce", "layout": "blur"}, [], 320, 180)
    quiet_clip = render.render_clip(src, clips, "quietclip", {"start": 0, "end": 2, "captions": False,
                                                             "style": "bounce", "layout": "blur",
                                                             "volume": 40}, [], 320, 180)
    muted_clip = render.render_clip(src, clips, "mutedclip", {"start": 0, "end": 2, "captions": False,
                                                             "style": "bounce", "layout": "blur",
                                                             "muted": True}, [], 320, 180)
    loud_clip = audio_rms(clips / normal["file"])
    check("clip volume is applied after loudness is evened out", audio_rms(clips / quiet_clip["file"]) < loud_clip * 0.75,
          f"{audio_rms(clips / quiet_clip['file'])} of {loud_clip}")
    check("a muted clip is silent", audio_rms(clips / muted_clip["file"]) < 5)
    check("the renderer reports the clip's real length", abs(normal["duration"] - 2.0) < 0.2, str(normal))

    # ---- a whole video made from an edited source
    with ctx.as_user(u.id):
        job = jobs.create({"type": "file", "path": str(src), "name": "src.mp4"},
                          {"mode": "whole", "captions": True},
                          enqueue=False, edit={"start": 1, "end": 3, "speed": 2, "rotate": 90,
                                               "volume": 50, "muted": False})
    words = [{"s": 0.0, "e": 0.4, "w": "hello"}, {"s": 0.5, "e": 0.9, "w": "there"}] * 2

    def done(j, c, w):
        c.update(status="done", version=1, file="x.mp4", cover="x.jpg")

    with ctx.as_user(u.id), patch.object(transcribe, "model_ready", return_value=True), \
         patch.object(transcribe, "transcribe", return_value=words), \
         patch.object(jobs, "render_one", side_effect=done):
        jobs._run_job(job)
    check("the job works from a new edited source", job.get("source_path", "").endswith("source-edit.mp4"))
    check("the original video itself is not changed", src.is_file())
    check("the edited length is used for clipping", abs(float(job["duration"]) - 1.0) < 0.2, str(job["duration"]))
    check("the edited picture shape is used", (job["width"], job["height"]) == (180, 320))
    check("the edit is applied only once", "edit" not in job and job.get("edited") is True)
    check("volume follows the clips as a setting", (job.get("edit_volume"), job.get("edit_muted")) == (50, False))
    c = job["clips"][0] if job["clips"] else {}
    check("the whole clip keeps the chosen volume", (c.get("volume"), c.get("muted")) == (50, False))
    check("the whole clip covers the edited source", c.get("whole") and c["start"] == 0 and abs(c["end"] - 1.0) < 0.2)
    with ctx.as_user(u.id):
        jobs.delete(job["id"])

    # ---- editing one clip: a short prepared piece carries speed, then the clip is made from it
    with ctx.as_user(u.id):
        clip_job = jobs.create({"type": "file", "path": str(src), "name": "src.mp4"},
                               {"mode": "whole", "captions": False}, enqueue=False)
        clip_job.update(source_path=str(src), duration=4.0, width=320, height=180, status="done")
        clip = {"id": "clip01", "start": 0.0, "end": 4.0, "status": "done", "captions": False,
                "style": "bounce", "layout": "blur"}
        clip_job["clips"] = [clip]
        jobs.save(clip_job)
    calls = {}

    def fake_edit(source, target, start, end, **kw):
        calls["edit"] = (source, target, start, end, kw)
        Path(target).parent.mkdir(parents=True, exist_ok=True)
        Path(target).write_bytes(b"x")
        return {"file": str(target), "duration": 2.0}

    def fake_clip(source, out_dir, name, local, words, w, h):
        calls["clip"] = (source, local, words, w, h)
        return {"file": "x.mp4", "cover": "x.jpg", "layout": "blur", "duration": 2.0}

    with ctx.as_user(u.id), patch.object(render, "render_edit", side_effect=fake_edit), \
         patch.object(media, "probe_video", return_value={"duration": 2.0, "width": 320, "height": 180, "audio": True}), \
         patch.object(render, "render_clip", side_effect=fake_clip):
        jobs.request_render(clip_job["id"], "clip01", {"speed": 2, "volume": 50, "rotate": 90})
        jobs.render_one(clip_job, clip_job["clips"][0], [])
    check("the clip editor keeps the chosen speed and volume",
          (clip.get("speed"), clip.get("volume"), clip.get("rotate")) == (2.0, 50, 90))
    check("a speed change prepares a short edited piece", calls.get("edit", (None, None, None, None, {}))[2:4] == (0.0, 4.0))
    check("the clip is made from that piece", calls.get("clip", (None,))[0] == Path(clip_job["dir"]) / "clips" / "clip01.edit.mp4")
    check("the clip gets its real output length", clip.get("out_duration") == 2.0,
          f"{clip.get('status')} {clip.get('error')} {clip}")
    with ctx.as_user(u.id):
        jobs.delete(clip_job["id"])

    # ---- the page's routes: upload with an edit, source preview with ranges, and edit & re-clip
    from fastapi.testclient import TestClient
    from studio import server

    BASE = "http://127.0.0.1:8765"
    ORIGIN = {"Origin": BASE}
    c = TestClient(server.app, base_url=BASE, follow_redirects=False)
    blob = src.read_bytes()
    edit = json.dumps({"start": 1, "end": 3, "volume": 60, "speed": 1.5})
    r = c.post("/api/upload", files={"file": ("editme.mp4", blob, "video/mp4")},
               data={"options": "{}", "creator": "", "edit": edit}, headers=ORIGIN)
    check("an upload carries the editor settings", (r.status_code, (r.json().get("edit") or {}).get("speed")) == (200, 1.5),
          f"{r.status_code} {r.text[:300]}")
    uploaded = r.json()
    with ctx.as_user(auth.local_user().id):
        up_job = jobs.get(uploaded["id"])
        up_job.update(status="done", source_path=up_job["source"]["path"], duration=4.0, width=320, height=180)
        jobs.save(up_job)
    r = c.get(f"/api/jobs/{uploaded['id']}/source", headers={**ORIGIN, "Range": "bytes=0-9"})
    check("the original can be previewed", (r.status_code, len(r.content)) == (206, 10), f"{r.status_code} {len(r.content)}")

    r = c.post(f"/api/jobs/{uploaded['id']}/reclip", json={"edit": {"start": 0.5, "end": 2.5, "volume": 80}},
               headers={**ORIGIN, "Content-Type": "application/json"})
    check("edit & re-clip starts a new video", r.status_code == 200 and r.json().get("id") != uploaded["id"],
          f"{r.status_code} {r.text[:300]}")
    new = r.json()
    check("the new video remembers the edit", (new.get("edit") or {}).get("volume") == 80)
    check("the new video has a source of its own", new.get("has_source") is True)
    with ctx.as_user(auth.local_user().id):
        old_job = jobs.get(uploaded["id"])
        new_job = jobs.get(new["id"])
        copy = Path(new_job["source"]["path"]) if new_job else None
    check("the old video is left alone", old_job and not old_job.get("edited"))
    check("the new video got a copy of the original", copy is not None and copy.is_file())
    with ctx.as_user(auth.local_user().id):
        jobs.delete(uploaded["id"])
        jobs.delete(new["id"])
else:
    print("SKIP the real editor checks: ffmpeg is not installed")

print("ALL PASSED" if not fails else f"{len(fails)} failed")
db.engine.dispose()
shutil.rmtree(os.environ["NAREZALKA_DATA"], ignore_errors=True)
shutil.rmtree(work, ignore_errors=True)
sys.exit(1 if fails else 0)
