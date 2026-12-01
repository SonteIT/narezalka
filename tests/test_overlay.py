"""A picture laid over every clip of a video. Set once, it appears in the same place on every clip, whatever
the layout or caption style.

Runs against the code directly with its own empty data folder. The last check makes a real clip with ffmpeg
and looks at the pixels, so a picture that is scaled or placed wrongly is noticed."""
import json
import os
import shutil
import subprocess
import sys
import tempfile

os.environ["NAREZALKA_DATA"] = tempfile.mkdtemp(prefix="pc-overlay-")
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


# ---- where the picture sits: the edges can be dragged, never outside the frame
check("a rectangle in the middle is kept", jobs.clean_overlay({"x": .2, "y": .3, "w": .4, "h": .2}),
      {"x": .2, "y": .3, "w": .4, "h": .2})
check("a rectangle that runs off the right is pulled back", jobs.clean_overlay({"x": .9, "y": 0, "w": .4, "h": .2})["x"], .6)
check("a rectangle that runs off the bottom is pulled back", jobs.clean_overlay({"x": 0, "y": .95, "w": .2, "h": .3})["y"], .7)
check("a tiny rectangle still has a size", jobs.clean_overlay({"x": 0, "y": 0, "w": 0, "h": 0})["w"], .02)
check("a whole-frame rectangle fills the frame", jobs.clean_overlay({"x": 0, "y": 0, "w": 2, "h": 2}),
      {"x": 0, "y": 0, "w": 1, "h": 1})
try:
    jobs.clean_overlay({"x": "left", "y": 0, "w": .2, "h": .2})
    check("nonsense is refused", False)
except ValueError:
    check("nonsense is refused", True)

# ---- the picture belongs to the video, and every clip is made again
u, _ = auth._create("ov@example.com", "Ov", password_hash="x")
with ctx.as_user(u.id):
    job = jobs.create({"type": "file", "path": "", "name": "v.mp4"}, {}, enqueue=False)
    job["clips"] = [
        {"id": "clip01", "status": "done", "version": 1, "start": 0, "end": 10, "score": 1},
        {"id": "clip02", "status": "done", "version": 1, "start": 10, "end": 20, "score": 1},
    ]
    gif = Path(job["dir"]) / "overlay.gif"
    gif.write_bytes(b"GIF89a")            # the tests after this one do not need a readable picture
    jobs.set_overlay(job, {"x": .1, "y": .2, "w": .3, "h": .4}, file="overlay.gif", name="cat.gif")
    check("the picture is saved on the video", job["overlay"]["file"], "overlay.gif")
    check("its name and place are kept", (job["overlay"]["name"], job["overlay"]["x"]), ("cat.gif", .1))
    check("every clip is made again", [c["status"] for c in job["clips"]], ["queued", "queued"])
    pub = jobs.public(job)
    check("the page is told where the picture is", (pub["overlay"]["x"], pub["overlay"]["version"]), (.1, 1))
    check("the page is never told the folder", "file" not in pub["overlay"] and "dir" not in pub)
    check("the renderer is handed the picture's path", Path(jobs.overlay_for_render(job)["path"]).name, "overlay.gif")

    jobs.set_overlay(job, {"x": .5, "y": .5, "w": .2, "h": .2})
    check("moving the picture keeps its file", job["overlay"]["file"], "overlay.gif")
    check("...and a new version, so the browser shows the new one", job["overlay"]["version"], 2)

    with patch.object(render, "_render_in", return_value={"file": "a.mp4"}) as encode:
        render.render_clip(Path("x.mp4"), Path(os.environ["NAREZALKA_DATA"]) / "out", "a",
                           {"start": 0, "end": 5, "overlay": jobs.overlay_for_render(job)}, [], 1920, 1080)
        check("the renderer receives the picture", (encode.call_args.kwargs["overlay"] or {}).get("file"), "overlay.gif")

    check("the filter fills the rectangle the person drew",
          render._overlay_filter({"x": .25, "y": .5, "w": .5, "h": .25}, 1, "v0", "v1"),
          "[1:v]scale=540:480,setsar=1,format=rgba[ov];[v0][ov]overlay=270:960[v1];")

    jobs.clear_overlay(job)
    check("removing the picture takes it off the video", job.get("overlay") is None)
    check("...and the file is gone", not gif.exists())
    check("...and every clip is made again without it", [c["status"] for c in job["clips"]], ["queued", "queued"])

# ---- the page itself: a picture over 256 KB is accepted (the gate has its own, larger limit for this)
import io  # noqa: E402

from PIL import Image  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from studio import server  # noqa: E402

BASE = "http://localhost:8765"
ORIGIN = {"Origin": BASE}
c = TestClient(server.app, base_url=BASE, follow_redirects=False)   # no lifespan: no workers, no speech model
local = auth.local_user()                     # this test runs with sign-in off, so the page acts as its owner
with ctx.as_user(local.id):
    only = jobs.create({"type": "file", "path": "", "name": "v.mp4"}, {}, enqueue=False)
    only["status"] = "done"                   # a finished video: its picture can be changed
buf = io.BytesIO()
Image.frombytes("RGB", (420, 420), os.urandom(420 * 420 * 3)).save(buf, "PNG")
png = buf.getvalue()
check("the test picture is bigger than the old 256 KB request limit", len(png) > 256 * 1024, str(len(png)))
r = c.post(f"/api/jobs/{only['id']}/overlay", files={"file": ("noise.png", png, "image/png")},
           data={"x": .1, "y": .2, "w": .3, "h": .4}, headers=ORIGIN)
check("a big picture is accepted", r.status_code == 200, f"{r.status_code} {r.text[:200]}")
got = (r.json().get("overlay") or {})
check("...and saved where it was dropped", (got.get("x"), got.get("y")) == (.1, .2), str(got))
r = c.put(f"/api/jobs/{only['id']}/overlay", json={"x": .5, "y": .5, "w": .2, "h": .2}, headers=ORIGIN)
check("the box can be moved later", (r.status_code, (r.json().get("overlay") or {}).get("version")) == (200, 2),
      f"{r.status_code} {r.text[:200]}")
r = c.get(f"/media/{only['id']}/overlay")
check("the page can show the picture", (r.status_code, r.headers.get("content-type")) == (200, "image/png"),
      f"{r.status_code} {r.headers.get('content-type')}")
r = c.delete(f"/api/jobs/{only['id']}/overlay", headers=ORIGIN)
check("the picture can be taken off", (r.status_code, r.json().get("overlay")) == (200, None),
      f"{r.status_code} {r.text[:200]}")

# ---- a banner chosen in the wizard: kept first, then named in the new video's options, so even a batch gets it
r = c.post("/api/overlays", files={"file": ("banner.png", png, "image/png")}, headers=ORIGIN)
check("a banner can be kept before the video", r.status_code == 200, f"{r.status_code} {r.text[:200]}")
banner = (r.json() or {}).get("id") or ""
check("...and has an id", bool(banner), str(r.json()))
opts = json.dumps({"overlay": {"id": banner, "x": .2, "y": .3, "w": .25, "h": .1}})
r = c.post("/api/upload", files={"file": ("v.mp4", b"\x00\x00\x00\x18ftypmp42", "video/mp4")},
           data={"options": opts, "creator": ""}, headers=ORIGIN)
check("a new video takes the banner with it", r.status_code == 200, f"{r.status_code} {r.text[:200]}")
got = (r.json().get("overlay") or {})
check("...at the place chosen in the wizard", (got.get("x"), got.get("y"), got.get("w")) == (.2, .3, .25), str(got))
check("...and the page never sees the banner id or folder", "id" not in got and "path" not in got, str(got))

# ---- a real clip: the picture lands where the box is, and only there
work = Path(tempfile.mkdtemp(prefix="pc-overlay-work-"))
if shutil.which("ffmpeg"):
    src = work / "src.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=0x202020:s=108x192:r=30:d=2",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-c:v", "libx264", "-preset", "ultrafast",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(src)], check=True)
    ov = work / "red.gif"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=red:s=20x20:r=10:d=0.4",
                    "-vf", "fps=10", str(ov)], check=True)
    out = work / "out"
    render.render_clip(src, out, "clip01", {"start": 0, "end": 2,
                                            "overlay": {"path": str(ov), "x": .25, "y": .25, "w": .5, "h": .25}},
                       [], 108, 192)
    frame = work / "frame.png"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", "1", "-i", str(out / "clip01.mp4"),
                    "-frames:v", "1", str(frame)], check=True)
    from PIL import Image
    im = Image.open(frame).convert("RGB")
    inside, outside = im.getpixel((540, 720)), im.getpixel((50, 50))
    check("the picture is drawn in the box", inside[0] > 180 and inside[1] < 90 and inside[2] < 90, str(inside))
    check("the rest of the frame is untouched", outside[0] < 60, str(outside))
else:
    print("SKIP the real clip: ffmpeg is not installed")

print("ALL PASSED" if not fails else f"{len(fails)} failed")
db.engine.dispose()
shutil.rmtree(os.environ["NAREZALKA_DATA"], ignore_errors=True)
shutil.rmtree(work, ignore_errors=True)
sys.exit(1 if fails else 0)
