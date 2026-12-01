"""The bottom-video library over HTTP.
Usage: test_bait_api.py <base url of a running test server>"""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import httpx

B = sys.argv[1]
fails = []


def check(name, ok, extra=""):
    print(("PASS " if ok else "FAIL ") + name + (f"   {extra}" if extra else ""))
    if not ok:
        fails.append(name)


def user(email):
    c = httpx.Client(base_url=B, headers={"Origin": B}, timeout=120)
    c.post("/api/auth/signup", json={"email": email, "password": "test-pass-123", "name": "U"})
    return c


a, b = user("baits-a@example.com"), user("baits-b@example.com")
check("the bottom library holds fifty videos", a.get("/api/status").json().get("max_baits"), 50)
sys.path.insert(0, os.getcwd())
import time  # noqa: E402

import sqlalchemy as sa  # noqa: E402

from studio import db  # noqa: E402

db.init()
with db.engine.begin() as cn:
    for (uid,) in cn.execute(sa.select(db.users.c.id).where(db.users.c.email.like("baits-%"))).all():
        cn.execute(db.email_ok.insert().values(user_id=uid, verified_at=time.time()))

work = Path(tempfile.mkdtemp(prefix="pc-bait-api-"))
video = work / "bottom.mp4"
subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=0x336699:s=320x180:r=10",
                "-frames:v", "20", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(video)], check=True)

check("without signing in nothing can be uploaded",
      httpx.post(B + "/api/baits", files={"file": ("x.mp4", b"x")}, headers={"Origin": B}).status_code == 401)
r = a.post("/api/baits", files={"file": ("bottom.mp4", video.read_bytes(), "video/mp4")})
body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
check("a video is added to the library", r.status_code == 200 and bool(body.get("id")), r.text[:120])
bid = body.get("id")
check("it is in the list", any(x["id"] == bid for x in a.get("/api/baits").json()["baits"]))
check("its picture is served", a.get(f"/api/baits/{bid}/thumb").status_code == 200)
check("someone else does not see it", all(x["id"] != bid for x in b.get("/api/baits").json()["baits"]))
check("someone else cannot delete it", b.delete(f"/api/baits/{bid}").status_code == 404)
check("a file that is not a video is refused",
      a.post("/api/baits", files={"file": ("x.exe", b"x", "application/octet-stream")}).status_code == 400)
check("it can be deleted", a.delete(f"/api/baits/{bid}").status_code == 200)
check("the list is empty again", a.get("/api/baits").json()["baits"] == [])

shutil.rmtree(work, ignore_errors=True)
print("\n%d failed" % len(fails) if fails else "\nALL PASSED")
sys.exit(1 if fails else 0)
