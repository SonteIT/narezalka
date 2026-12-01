"""Where the captions sit on the video, and how big they are: dragged and stretched in a 9:16 canvas.

Runs against the code directly with its own empty data folder, then over HTTP like the page does it."""
import os
import re
import shutil
import sys
import tempfile

os.environ["NAREZALKA_DATA"] = tempfile.mkdtemp(prefix="pc-capplace-")
os.environ["DATABASE_URL"] = ""
os.environ["NAREZALKA_ACCOUNTS"] = "0"     # the page acts as its owner; the HTTP checks below need no sign-in
os.environ["NAREZALKA_CAPTION_LANG"] = "en"
sys.path.insert(0, ".")
from pathlib import Path  # noqa: E402
from unittest.mock import patch  # noqa: E402

from studio import auth, creators, ctx, db, jobs, render  # noqa: E402

db.init()
fails = []


def check(name, got, want=True):
    ok = want(got) if callable(want) else got == want
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"   got {got!r}"))
    ok or fails.append(name)


def raises(fn):
    try:
        fn()
    except ValueError:
        return True
    return False


def sizes(ass):
    return [int(x) for x in re.findall(r"\\fs(\d+)", ass)]


def centres(ass):
    return [int(x) for x in re.findall(r"\\pos\((-?\d+),", ass)]


def tops(ass):
    return [int(y) for y in re.findall(r"\\pos\(-?\d+,(\d+)\)", ass)]


WORDS = [{"w": "A", "s": .1, "e": 1.0}]


def ass_at(**kw):
    cap_y = kw.pop("cap_y", 1380)
    return render.build_ass(WORDS, 0, 2, "", "story", [], 300, cap_y, **kw)


# ---- defaults: nothing placed, the style's own size
check("by default captions use their own size", jobs.DEFAULTS["caption_scale"], 1.0)
check("...and are not moved", (jobs.DEFAULTS["caption_x"], jobs.DEFAULTS["caption_y"]), (None, None))
check("the new style draws the words at its own size", sizes(ass_at()), [140])

# ---- the size a person picks: 0.3x to 3x, everything else clamped
check("double size is twice as tall", sizes(ass_at(caption_scale=2)), [280])
check("a number above the top is kept at the top", sizes(ass_at(caption_scale=9)), [420])
check("a number below the bottom is kept at the bottom", sizes(ass_at(caption_scale=.1)), [42])
check("the outline grows with the words", ",1,10,0,5," in ass_at(caption_scale=2))
long = sizes(render.build_ass([{"w": "A VERY LONG LINE OF CAPTION TEXT", "s": .1, "e": 1.0}], 0, 2, "",
                              "story", [], 300, 1380, caption_scale=3))
check("a big stretched phrase still shrinks to fit the frame", bool(long) and max(long) < 420)

# ---- where the words sit: the middle of the line is where it was dragged
check("a line in the middle is centred", centres(ass_at(cap_x=.5))[0], 540)
check("a line dragged left follows", centres(ass_at(cap_x=.2))[0], 216)
check("a line dragged right follows", centres(ass_at(cap_x=.8))[0], 864)
check("a line cannot run off the left edge", centres(ass_at(cap_x=0))[0], lambda v: 40 <= v < 540)
check("a line cannot run off the right edge", centres(ass_at(cap_x=1))[0], lambda v: 540 < v <= 1040)
check("a line cannot sit above the frame", tops(ass_at(cap_y=-500))[0], lambda v: 0 <= v <= 40)
check("a line cannot sit below the frame", tops(ass_at(cap_y=5000))[0], lambda v: render.H - 40 <= v <= render.H)

# ---- the values are checked like everything else the page sends
check("a place on the frame is kept", jobs.clean_caption_place({"x": .25, "y": .81, "scale": 1.2}),
      {"x": .25, "y": .81, "scale": 1.2})
check("a size above 3 is pulled to 3", jobs.clean_caption_place({"x": .5, "y": .5, "scale": 8})["scale"], 3.0)
check("a size below 0.3 is pulled to 0.3", jobs.clean_caption_place({"x": .5, "y": .5, "scale": 0})["scale"], 0.3)
check("a place outside the frame is refused", raises(lambda: jobs.clean_caption_place({"x": 2, "y": .5, "scale": 1})))
check("a missing size is refused", raises(lambda: jobs.clean_caption_place({"x": .5, "y": .5})))
check("nonsense is refused", raises(lambda: jobs.clean_caption_place({"x": "left", "y": .5, "scale": 1})))
check("the same rules apply in the video settings", jobs.clean_options({"caption_x": 0})["caption_x"], 0.0)
check("...above the frame is refused there too", raises(lambda: jobs.clean_options({"caption_y": 1.5})))
check("...and the size is clamped there too", jobs.clean_options({"caption_scale": 5})["caption_scale"], 3.0)

# ---- the renderer is handed the place, and older clips keep their old percentage
out = Path(os.environ["NAREZALKA_DATA"]) / "out"
with patch.object(render, "build_ass", return_value="") as built, patch.object(render, "_render_in", return_value={"file": "a.mp4"}):
    render.render_clip(Path("x.mp4"), out, "a", {"id": "a", "start": 0, "end": 2, "caption_x": .3, "caption_y": .7,
                                                "caption_scale": 2}, WORDS, 1920, 1080)
    built_args = built.call_args
    check("the renderer is handed the place", (built_args.kwargs["cap_x"], built_args.kwargs["caption_scale"]), (.3, 2))
    check("...and the height in pixels", round(built_args.args[7], 2), round(.7 * render.H, 2))
with patch.object(render, "build_ass", return_value="") as built, patch.object(render, "_render_in", return_value={"file": "a.mp4"}):
    render.render_clip(Path("x.mp4"), out, "a", {"id": "a", "start": 0, "end": 2, "caption_size": 150}, WORDS, 1920, 1080)
    check("an older clip's percentage still decides the size", built.call_args.kwargs["caption_scale"], 1.5)

# ---- moving the captions belongs to the whole video, and every clip is made again
u, _ = auth._create("cap@example.com", "Cap", password_hash="x")
with ctx.as_user(u.id):
    job = jobs.create({"type": "file", "path": "", "name": "v.mp4"}, {}, enqueue=False)
    job["clips"] = [{"id": "clip01", "status": "done", "version": 1, "start": 0, "end": 10},
                    {"id": "clip02", "status": "done", "version": 1, "start": 10, "end": 20}]
    jobs.set_caption_place(job, {"x": .3, "y": .6, "scale": 1.5})
    check("the place is saved on the video", (job["options"]["caption_x"], job["options"]["caption_y"], job["options"]["caption_scale"]), (.3, .6, 1.5))
    check("every clip carries the place", [(c["caption_x"], c["caption_y"], c["caption_scale"]) for c in job["clips"]],
          [(.3, .6, 1.5), (.3, .6, 1.5)])
    check("every clip is made again", [c["status"] for c in job["clips"]], ["queued", "queued"])
    for c in job["clips"]:
        c.update(status="done", captions=False)
    job["options"]["captions"] = False
    jobs.set_caption_place(job, {"x": .5, "y": .5, "scale": 1, "captions": True})
    check("placing captions can turn them on for every clip",
          (job["options"]["captions"], [c["captions"] for c in job["clips"]]), (True, [True, True]))

# ---- a creator can remember the place for their next videos
with ctx.as_user(u.id):
    c = creators.create({"name": "Place keeper", "caption_x": .25, "caption_y": .8, "caption_scale": 1.2})
    check("a creator keeps the place", (c["caption_x"], c["caption_y"], c["caption_scale"]), (.25, .8, 1.2))
    inherited = jobs.create({"type": "file", "path": "", "name": "v.mp4"}, {}, enqueue=False, creator=c["id"])
    check("a new video starts with the creator's place",
          (inherited["options"]["caption_x"], inherited["options"]["caption_y"], inherited["options"]["caption_scale"]),
          (.25, .8, 1.2))
    check("a creator's bad place is refused", raises(lambda: creators.update(c["id"], {"caption_x": 4})))

# ---- the page itself: one small JSON call, or a clear refusal
from fastapi.testclient import TestClient  # noqa: E402

from studio import server  # noqa: E402

BASE = "http://localhost:8765"
ORIGIN = {"Origin": BASE}
client = TestClient(server.app, base_url=BASE, follow_redirects=False)   # no lifespan: no workers
local = auth.local_user()


def done_job():
    with ctx.as_user(local.id):
        j = jobs.create({"type": "file", "path": "", "name": "v.mp4"}, {}, enqueue=False)
        j["status"] = "done"
        j["clips"] = [{"id": "clip01", "status": "done", "version": 1, "start": 0, "end": 10, "captions": True}]
        jobs.save(j)
        return j


jid = done_job()["id"]
r = client.put(f"/api/jobs/{jid}/captions", json={"x": .3, "y": .6, "scale": 1.5}, headers=ORIGIN)
check("the page can move the captions", r.status_code, 200)
body = r.json()
check("...and is told the new place", (body["options"]["caption_x"], body["options"]["caption_y"], body["clips"][0]["caption_scale"]), (.3, .6, 1.5))
jid_bad = done_job()["id"]
r = client.put(f"/api/jobs/{jid_bad}/captions", json={"x": 5, "y": .6, "scale": 1}, headers=ORIGIN)
check("a place outside the frame is refused", r.status_code, 400)
r = client.put("/api/jobs/does-not-exist/captions", json={"x": .3, "y": .6, "scale": 1}, headers=ORIGIN)
check("an unknown video is not found", r.status_code, 404)

print("ALL PASSED" if not fails else f"{len(fails)} failed")
db.engine.dispose()
shutil.rmtree(os.environ["NAREZALKA_DATA"], ignore_errors=True)
sys.exit(1 if fails else 0)
