"""Splitting a video into equal parts, with a small overlap at the joins."""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import soundfile as sf

os.environ["NAREZALKA_DATA"] = tempfile.mkdtemp(prefix="pc-split-")
os.environ["DATABASE_URL"] = ""
sys.path.insert(0, ".")
from studio import auth, ctx, db, jobs, media, transcribe  # noqa: E402

db.init()
fails = []


def check(name, ok, extra=""):
    print(("PASS " if ok else "FAIL ") + name + (f"  {extra}" if extra and not ok else ""))
    ok or fails.append(name)


check("ten minutes in five equal parts", jobs._split_ranges(0, 600, 5) == [(0.0, 120.0), (115.0, 235.0), (230.0, 350.0), (345.0, 465.0), (460.0, 600)])
check("the last part reaches the end", jobs._split_ranges(0, 601, 5)[-1][1] == 601)
check("a range keeps its own start and end", jobs._split_ranges(60, 660, 3)[0][0] == 60 and jobs._split_ranges(60, 660, 3)[-1][1] == 660)
check("one part is the whole range", jobs._split_ranges(0, 600, 1) == [(0.0, 600.0)])
check("a short video gets a smaller overlap", all(b - a < 30 for a, b in jobs._split_ranges(0, 20, 5)))
check("a part is never shorter than three seconds", len(jobs._split_ranges(0, 10, 5)) == 3)

u, _ = auth._create("split@example.com", "Split", password_hash="x")
with ctx.as_user(u.id):
    check("split mode and parts are accepted", jobs.clean_options({"mode": "split", "parts": 7}) == {"mode": "split", "parts": 7})
    check("parts are kept in range", jobs.clean_options({"parts": 500})["parts"] == 60)
    check("an unknown mode falls back to highlights", jobs.clean_options({"mode": "other"})["mode"] == "highlights")
    job = jobs.create({"type": "file", "path": "", "name": "v.mp4"}, {"mode": "split", "parts": 4}, enqueue=False)
    check("a split job keeps its settings", job["options"]["mode"] == "split" and job["options"]["parts"] == 4)
    check("a split job starts with no clips", job["clips"] == [])
    long = {"id": "clip1", "part": True, "start": 0, "end": 600}
    normal = {"id": "clip2", "start": 0, "end": 181}
    job["clips"] = [long, normal]
    jobs.save(job)
    try:
        jobs.request_render(job["id"], "clip1", {"start": 0, "end": 599})
        check("a split part can be re-made at ten minutes", True)
    except ValueError:
        check("a split part can be re-made at ten minutes", False)
    try:
        jobs.request_render(job["id"], "clip2", {"start": 0, "end": 181})
        check("a normal clip still stops at three minutes", False)
    except ValueError:
        check("a normal clip still stops at three minutes", True)
    jobs.delete(job["id"])

    work = Path(tempfile.mkdtemp(prefix="pc-split-work-"))
    main = work / "main.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=10",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=6", "-t", "6", "-c:v", "libx264",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", str(main)], check=True)
    real = jobs.create({"type": "file", "path": str(main), "name": "main.mp4"},
                       {"mode": "split", "parts": 2, "captions": False}, enqueue=False)
    words = [{"s": 0.0, "e": 0.4, "w": "hello"}, {"s": 0.5, "e": 0.9, "w": "there"}] * 6

    def done(j, c, w):
        c.update(status="done", version=1, file="x.mp4", cover="x.jpg")

    with patch.object(transcribe, "model_ready", return_value=True), \
         patch.object(transcribe, "transcribe", return_value=words), \
         patch.object(jobs, "render_one", side_effect=done):
        jobs._run_job(real)
    check("the whole video is cut into the asked parts", len(real["clips"]) == 2)
    check("the parts are marked as parts", all(c.get("part") for c in real["clips"]))
    check("the parts meet with a small overlap", real["clips"][0]["end"] > real["clips"][1]["start"])
    check("the split job finishes", real["status"] == "done")
    check("no AI was used for a split", real["ai"]["tokens"] == 0)
    jobs.delete(real["id"])

    broken = jobs.create({"type": "file", "path": str(main), "name": "main.mp4"},
                         {"mode": "split", "parts": 2, "captions": True}, enqueue=False)
    with patch.object(transcribe, "model_ready", return_value=True), \
         patch.object(jobs.media, "extract_audio", side_effect=RuntimeError("damaged sound")), \
         patch.object(jobs.media, "extract_audio_salvage", return_value=(False, 6.0)), \
         patch.object(jobs, "render_one", side_effect=done):
        jobs._run_job(broken)
    check("damaged sound still makes the parts", len(broken["clips"]) == 2)
    check("the parts are silent", all(c.get("silent") for c in broken["clips"]))
    check("the parts have no captions", all(c.get("captions") is False for c in broken["clips"]))
    check("the person is told about the sound", "sound" in broken["ai"]["note"].lower())
    jobs.delete(broken["id"])

    partial = jobs.create({"type": "file", "path": str(main), "name": "main.mp4"},
                          {"mode": "split", "parts": 2, "captions": True}, enqueue=False)
    real_salvage = media.extract_audio_salvage
    real_extract = media.extract_audio

    def damaged(src, wav):
        if Path(src) == main:
            raise RuntimeError("damaged sound")
        return real_extract(src, wav)

    with patch.object(transcribe, "model_ready", return_value=True), \
         patch.object(transcribe, "transcribe", return_value=words), \
         patch.object(jobs.media, "extract_audio", side_effect=damaged), \
         patch.object(jobs.media, "extract_audio_salvage", side_effect=real_salvage), \
         patch.object(jobs, "render_one", side_effect=done):
        jobs._run_job(partial)
    check("a partly damaged sound is salvaged", partial.get("audio_partial") is True)
    check("the salvaged sound is kept for rendering", Path(partial.get("audio_fixed", "")).is_file())
    fixed_info = sf.info(str(partial["audio_fixed"]))
    asr_info = sf.info(str(partial["audio_asr"]))
    check("the salvaged sound keeps full quality", (fixed_info.samplerate, fixed_info.channels) == (48000, 2))
    check("the transcript sound is 16k mono", (asr_info.samplerate, asr_info.channels) == (16000, 1))
    check("salvaged parts keep their captions", all(c.get("captions") and not c.get("silent") for c in partial["clips"]))
    jobs.delete(partial["id"])

    salvaged = work / "salvaged.wav"
    salvaged_hq = work / "salvaged_hq.wav"
    real_chunk = media._audio_chunk

    def flaky(src, start, duration, *a, **kw):
        if duration >= 5.5 or start >= 2:
            return None
        return real_chunk(src, start, duration, *a, **kw)

    with patch.object(media, "_audio_chunk", side_effect=flaky):
        ok, bad = media.extract_audio_salvage(main, salvaged, 6)
    check("a damaged stretch is replaced with silence", ok and bad > 0)
    check("the salvaged sound keeps the whole length", abs(len(media.load_audio(salvaged)) / 16000 - 6) < 0.1)
    with patch.object(media, "_audio_chunk", side_effect=flaky):
        ok, bad = media.extract_audio_salvage(main, salvaged_hq, 6, rate=48000, channels=2)
    hq_info = sf.info(str(salvaged_hq))
    check("the salvaged sound can keep 48k stereo", ok and (hq_info.samplerate, hq_info.channels) == (48000, 2))
    shutil.rmtree(work, ignore_errors=True)

print("ALL PASSED" if not fails else f"{len(fails)} failed")
import shutil  # noqa: E402

db.engine.dispose()
shutil.rmtree(os.environ["NAREZALKA_DATA"], ignore_errors=True)
sys.exit(1 if fails else 0)
