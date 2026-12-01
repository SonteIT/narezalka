"""A short video played over a frozen, blurred frame in the middle of a clip and of every minute of it.

Set once for a video, it appears in every clip: a clip up to 1:10 pauses once in its middle, a longer one in the
middle of each full minute and in the middle of the last, incomplete minute when that part is longer than ten
seconds. The insert is never cut short and its shape is kept.

Runs against the code directly with its own empty data folder; the last part makes a real clip with ffmpeg."""
import os
import shutil
import subprocess
import sys
import tempfile

os.environ["NAREZALKA_DATA"] = tempfile.mkdtemp(prefix="pc-insert-")
os.environ["DATABASE_URL"] = ""
os.environ["NAREZALKA_FETCH_MODEL"] = "0"
os.environ["NAREZALKA_UPDATE_CHECK"] = "0"
os.environ["NAREZALKA_ACCOUNTS"] = "0"     # the page acts as its owner; the checks below need no sign-in
sys.path.insert(0, ".")
from pathlib import Path  # noqa: E402
from unittest.mock import patch  # noqa: E402

from studio import auth, ctx, db, jobs, render  # noqa: E402

db.init()
fails = []


def check(name, ok, extra=""):
    print(("PASS " if ok else "FAIL ") + name + (f"  {extra}" if extra and not ok else ""))
    ok or fails.append(name)


# ---- when the clip pauses
check("a clip shorter than a minute pauses in its middle", render.insertion_starts(30, 5), [15.0])
check("a one-minute clip pauses in the middle of its minute", render.insertion_starts(60, 5), [30.0])
check("a clip up to 1:10 pauses once, in its middle", render.insertion_starts(70, 5), [35.0])
check("1:20 pauses at 0:30 and 1:10", render.insertion_starts(80, 5), [30.0, 70.0])
check("1:30 pauses at 0:30 and 1:15", render.insertion_starts(90, 5), [30.0, 75.0])
check("two minutes pause in the middle of each minute", render.insertion_starts(120, 5), [30.0, 90.0])
check("2:10 does not add a last part of exactly ten seconds", render.insertion_starts(130, 5), [30.0, 90.0])
check("2:30 pauses at 0:30, 1:30 and 2:15", render.insertion_starts(150, 5), [30.0, 90.0, 135.0])
check("three minutes pause three times", render.insertion_starts(180, 5), [30.0, 90.0, 150.0])
check("an insert that would run past the end moves earlier", render.insertion_starts(8, 5), [3.0])
check("a clip shorter than the insert starts with the insert", render.insertion_starts(3, 5), [0.0])
check("an insert longer than the gap does not overlap itself", render.insertion_starts(130, 65), [30.0])

# ---- the insert belongs to the video, and every clip is made again
u, _ = auth._create("ins@example.com", "Ins", password_hash="x")
with ctx.as_user(u.id):
    job = jobs.create({"type": "file", "path": "", "name": "v.mp4"}, {}, enqueue=False)
    job["clips"] = [
        {"id": "clip01", "status": "done", "version": 1, "start": 0, "end": 10, "score": 1},
        {"id": "clip02", "status": "done", "version": 1, "start": 10, "end": 20, "score": 1},
    ]
    f = Path(job["dir"]) / "insert.mp4"
    f.write_bytes(b"not a real video")
    jobs.set_insertion(job, "insert.mp4", "cat.mp4", 5.05, 1920, 1008, True)
    check("the insert is saved on the video", job["insertion"]["file"], "insert.mp4")
    check("its name, length and sound are kept", (job["insertion"]["name"], job["insertion"]["duration"], job["insertion"]["audio"]),
          ("cat.mp4", 5.05, True))
    check("every clip is made again", [c["status"] for c in job["clips"]], ["queued", "queued"])
    pub = jobs.public(job)
    check("the page is told the length", pub["insertion"]["duration"], 5.05)
    check("the page is never told the folder", "file" not in pub["insertion"] and "dir" not in pub)
    check("the renderer is handed the insert's path", Path(jobs.insertion_for_render(job)["path"]).name, "insert.mp4")

    with patch.object(render, "_render_in", return_value={"file": "a.mp4"}) as encode:
        render.render_clip(Path("x.mp4"), Path(os.environ["NAREZALKA_DATA"]) / "out", "a",
                           {"start": 0, "end": 5, "insertion": jobs.insertion_for_render(job)}, [], 1920, 1080)
        check("the renderer receives the insert", (encode.call_args.kwargs["insertion"] or {}).get("file"), "insert.mp4")

    jobs.clear_insertion(job)
    check("removing the insert takes it off the video", job.get("insertion") is None)
    check("...the file is gone", not f.exists())
    check("...and every clip is made again without it", [c["status"] for c in job["clips"]], ["queued", "queued"])

work = Path(tempfile.mkdtemp(prefix="pc-insert-work-"))
if shutil.which("ffmpeg"):
    # a real clip: the insert plays whole, in the middle, on every mark
    src = work / "src.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=0x202020:s=108x192:r=30:d=5",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=5", "-c:v", "libx264", "-preset", "ultrafast",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(src)], check=True)
    ins = work / "ins.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=red:s=60x60:r=30:d=1",
                    "-f", "lavfi", "-i", "sine=frequency=880:duration=1", "-c:v", "libx264", "-preset", "ultrafast",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(ins)], check=True)
    out = work / "out"
    render.render_clip(src, out, "clip01", {"start": 0, "end": 5, "insertion": {
        "path": str(ins), "duration": 1.0, "width": 60, "height": 60, "audio": True, "every": 2}}, [], 108, 192)
    got = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
                          "default=nw=1:nk=1", str(out / "clip01.mp4")], capture_output=True, text=True).stdout.strip()
    check("the clip is longer by the insert", abs(float(got) - 6.0) < 0.2, got)

    from PIL import Image
    inside = []
    for t in (2.6, 3.4):
        f = work / f"i{t}.png"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", str(t), "-i", str(out / "clip01.mp4"),
                        "-frames:v", "1", str(f)], check=True)
        inside.append(Image.open(f).convert("RGB").getpixel((540, 960)))
    check("the whole insert plays (red, never cut)", all(p[0] > 180 and p[1] < 90 and p[2] < 90 for p in inside), str(inside))

    outside = []
    for t in (0.5, 4.5):
        f = work / f"o{t}.png"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", str(t), "-i", str(out / "clip01.mp4"),
                        "-frames:v", "1", str(f)], check=True)
        outside.append(Image.open(f).convert("RGB").getpixel((540, 960)))
    check("between the insert and the clip itself plays", all(p[0] < 60 for p in outside), str(outside))

    # 1:30 gets a banner at 0:30 and at 1:15 (1:16 and 1:17 once the first pause is added to the timeline)
    long_src = work / "long.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=0x202020:s=108x192:r=30:d=90",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=90", "-c:v", "libx264", "-preset", "ultrafast",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(long_src)], check=True)
    long_out = work / "longout"
    render.render_clip(long_src, long_out, "clip90", {"start": 0, "end": 90, "insertion": {
        "path": str(ins), "duration": 1.0, "width": 60, "height": 60, "audio": True}}, [], 108, 192)
    got = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
                          "default=nw=1:nk=1", str(long_out / "clip90.mp4")], capture_output=True, text=True).stdout.strip()
    check("1:30 is longer by two inserts", abs(float(got) - 92.0) < 0.2, got)
    marks = []
    for t in (30.5, 76.5):
        f = work / f"long{t}.png"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", str(t), "-i", str(long_out / "clip90.mp4"),
                        "-frames:v", "1", str(f)], check=True)
        marks.append(Image.open(f).convert("RGB").getpixel((540, 960)))
    check("1:30 has a banner at 0:30 and 1:15", all(p[0] > 180 and p[1] < 90 and p[2] < 90 for p in marks), str(marks))
    gaps = []
    for t in (50.5, 85.5):
        f = work / f"longgap{t}.png"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", str(t), "-i", str(long_out / "clip90.mp4"),
                        "-frames:v", "1", str(f)], check=True)
        gaps.append(Image.open(f).convert("RGB").getpixel((540, 960)))
    check("1:30 plays the clip between its banners", all(p[0] < 60 for p in gaps), str(gaps))
else:
    print("SKIP the real clip: ffmpeg is not installed")

# ---- the page's own upload: a video over the old 256 KB request limit is accepted
from fastapi.testclient import TestClient  # noqa: E402

from studio import server  # noqa: E402

if shutil.which("ffmpeg") and shutil.which("ffprobe"):
    noise = work / "noise.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "nullsrc=s=240x240:r=30,noise=alls=60:allf=t",
                    "-f", "lavfi", "-i", "sine=frequency=300:duration=1", "-t", "1", "-c:v", "libx264",
                    "-preset", "ultrafast", "-b:v", "6M", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
                    str(noise)], check=True)
    blob = noise.read_bytes()
    check("the test video is bigger than the old 256 KB request limit", len(blob) > 256 * 1024, str(len(blob)))

    BASE = "http://localhost:8765"
    ORIGIN = {"Origin": BASE}
    c = TestClient(server.app, base_url=BASE, follow_redirects=False)   # no lifespan: no workers, no speech model
    local = auth.local_user()
    with ctx.as_user(local.id):
        only = jobs.create({"type": "file", "path": "", "name": "v.mp4"}, {}, enqueue=False)
        only["status"] = "done"
    r = c.post(f"/api/jobs/{only['id']}/insertion", files={"file": ("noise.mp4", blob, "video/mp4")}, headers=ORIGIN)
    check("a big insert video is accepted", r.status_code == 200, f"{r.status_code} {r.text[:300]}")
    got = r.json().get("insertion") or {}
    check("...and the page is told its length", abs(float(got.get("duration") or 0) - 1.0) < 0.2, str(got))
    check("...and its name", got.get("name"), "noise.mp4")
    r = c.delete(f"/api/jobs/{only['id']}/insertion", headers=ORIGIN)
    check("the insert can be taken off", (r.status_code, r.json().get("insertion")) == (200, None),
          f"{r.status_code} {r.text[:200]}")

    # one go: the insert is chosen before the video is sent, and the first renders already have it
    r = c.post("/api/insertion", files={"file": ("noise.mp4", blob, "video/mp4")}, headers=ORIGIN)
    check("an insert can be chosen before the video", r.status_code == 200, f"{r.status_code} {r.text[:300]}")
    ins_id = (r.json() or {}).get("id") or ""
    r = c.post("/api/upload", files={"file": ("noise.mp4", blob, "video/mp4")},
               data={"options": "{}", "creator": "", "insert": ins_id}, headers=ORIGIN)
    check("a video sent with an insert already carries it", 
          (r.status_code, (r.json().get("insertion") or {}).get("name")) == (200, "noise.mp4"),
          f"{r.status_code} {r.text[:300]}")
    check("...without a second render after it starts", (r.json().get("insertion") or {}).get("version") == 1,
          str(r.json().get("insertion")))
else:
    print("SKIP the page's upload: ffmpeg and ffprobe are needed")

print("ALL PASSED" if not fails else f"{len(fails)} failed")
db.engine.dispose()
shutil.rmtree(os.environ["NAREZALKA_DATA"], ignore_errors=True)
shutil.rmtree(work, ignore_errors=True)
sys.exit(1 if fails else 0)
