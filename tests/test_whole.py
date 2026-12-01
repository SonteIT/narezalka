"""A whole video made as one file, without cutting or picking moments.

The whole chosen range becomes a single vertical video with the same captions, layout, insert video and template
as a clip. No AI is used to find moments, and a long video is sent for caption tidying in short stretches."""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

os.environ["NAREZALKA_DATA"] = tempfile.mkdtemp(prefix="pc-whole-")
os.environ["DATABASE_URL"] = ""
os.environ["NAREZALKA_FETCH_MODEL"] = "0"
os.environ["NAREZALKA_UPDATE_CHECK"] = "0"
sys.path.insert(0, ".")
from studio import auth, ctx, db, jobs, media, transcribe  # noqa: E402

db.init()
fails = []


def check(name, ok, extra=""):
    print(("PASS " if ok else "FAIL ") + name + (f"  {extra}" if extra and not ok else ""))
    ok or fails.append(name)


u, _ = auth._create("whole@example.com", "Whole", password_hash="x")
with ctx.as_user(u.id):
    check("whole mode is accepted", jobs.clean_options({"mode": "whole"}) == {"mode": "whole"})
    check("an unknown mode still falls back to highlights",
          jobs.clean_options({"mode": "other"})["mode"] == "highlights")

    # ---- a whole clip may be much longer than the old one-hour limit on parts
    long = jobs.create({"type": "file", "path": "", "name": "long.mp4"}, {"mode": "whole"}, enqueue=False)
    long["duration"] = 7200
    long["clips"] = [{"id": "clip01", "whole": True, "part": True, "start": 0, "end": 7200,
                      "status": "done", "version": 1}]
    jobs.save(long)
    try:
        jobs.request_render(long["id"], "clip01", {"start": 0, "end": 7100})
        check("a two-hour whole video can be saved and re-made", True)
    except ValueError:
        check("a two-hour whole video can be saved and re-made", False)
    try:
        jobs.request_render(long["id"], "clip01", {"start": 0, "end": 7300})
        check("a whole clip still cannot run past the video", False)
    except ValueError:
        check("a whole clip still cannot run past the video", True)
    jobs.delete(long["id"])

    # ---- captions are tidied in short stretches, not one enormous AI request
    job = {"creator": None, "title": "Test", "lang": ""}
    clip = {"start": 0.0, "end": 1500.0}
    words = [{"s": float(t), "e": t + 0.4, "w": f"word{t}"} for t in range(0, 1498, 3)]
    calls = []

    def fake_captions(ws, *a, **kw):
        calls.append((min(w["s"] for w in ws), max(w["s"] for w in ws)))
        return ws

    with patch.object(jobs.brain, "caption_lang", return_value="en"), \
         patch.object(jobs.brain, "captions", side_effect=fake_captions):
        got = jobs._caption_words(job, clip, words, 0)
    check("a 25-minute whole video asks the AI in several stretches", len(calls) >= 3, str(calls))
    check("every caption word comes back once", len(got) == len(words), f"{len(got)} of {len(words)}")
    check("caption timings are kept", got[0]["s"] == 0.0 and abs(got[-1]["s"] - words[-1]["s"]) < 0.01)

work = Path(tempfile.mkdtemp(prefix="pc-whole-work-"))
have_ffmpeg = bool(shutil.which("ffmpeg"))
if have_ffmpeg:
    main = work / "main.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=10",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=6", "-t", "6", "-c:v", "libx264",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", str(main)], check=True)
    with ctx.as_user(u.id):
        real = jobs.create({"type": "file", "path": str(main), "name": "main.mp4"},
                           {"mode": "whole", "captions": True, "style": "hype", "layout": "zoom"}, enqueue=False)
        ins = Path(real["dir"]) / "insert.mp4"
        ins.write_bytes(b"not a real insert")
        jobs.set_insertion(real, "insert.mp4", "ins.mp4", 1.0, 60, 60, True)
        words = [{"s": 0.0, "e": 0.4, "w": "hello"}, {"s": 0.5, "e": 0.9, "w": "there"}] * 6
        seen = []

        def done(j, c, w):
            seen.append(dict(c))
            c.update(status="done", version=1, file="x.mp4", cover="x.jpg")

        with patch.object(transcribe, "model_ready", return_value=True), \
             patch.object(transcribe, "transcribe", return_value=words), \
             patch.object(jobs, "render_one", side_effect=done):
            jobs._run_job(real)
        check("the whole video becomes exactly one file", len(real["clips"]) == 1)
        c = real["clips"][0]
        check("the one file covers the whole video", c["start"] == 0.0 and abs(c["end"] - 6.0) < 0.2,
              f"{c['start']}-{c['end']}")
        check("it is marked as a whole, uncut clip", bool(c.get("part")) and bool(c.get("whole")))
        check("the chosen layout and caption style are kept", (c.get("layout"), c.get("style")) == ("zoom", "hype"))
        check("captions and the template are kept", c.get("captions") is True and c.get("template") == "standard")
        check("the insert video is set on the whole video", jobs.insertion_for_render(real) is not None)
        check("no AI was used to pick moments", real["ai"]["tokens"] == 0 and real["ai"]["model"] == "")
        check("the whole video finishes", real["status"] == "done")
        check("the renderer was handed the whole clip", len(seen) == 1 and seen[0].get("whole") is True)
        jobs.delete(real["id"])

        broken = jobs.create({"type": "file", "path": str(main), "name": "main.mp4"},
                             {"mode": "whole", "captions": True}, enqueue=False)
        with patch.object(transcribe, "model_ready", return_value=True), \
             patch.object(jobs.media, "extract_audio", side_effect=RuntimeError("damaged sound")), \
             patch.object(jobs.media, "extract_audio_salvage", return_value=(False, 6.0)), \
             patch.object(jobs, "render_one", side_effect=done):
            jobs._run_job(broken)
        b = broken["clips"][0] if broken["clips"] else {}
        check("damaged sound still makes the full video", len(broken["clips"]) == 1)
        check("the full video is silent and has no captions", bool(b.get("silent")) and b.get("captions") is False)
        check("the person is told about the sound", "sound" in broken["ai"]["note"].lower())
        jobs.delete(broken["id"])
else:
    print("SKIP the real whole video: ffmpeg is not installed")

if shutil.which("ffprobe"):
    info = media.probe_video(main) if have_ffmpeg else None
    if info:
        check("the test video can be probed", info["duration"] > 5)
else:
    print("SKIP probing the test video: ffprobe is not installed")

print("ALL PASSED" if not fails else f"{len(fails)} failed")
db.engine.dispose()
shutil.rmtree(os.environ["NAREZALKA_DATA"], ignore_errors=True)
shutil.rmtree(work, ignore_errors=True)
sys.exit(1 if fails else 0)
