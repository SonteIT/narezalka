"""The library of videos shown under a clip."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image

os.environ["NAREZALKA_DATA"] = tempfile.mkdtemp(prefix="pc-baits-")
os.environ["DATABASE_URL"] = ""
sys.path.insert(0, ".")
from studio import auth, baits, ctx, db, jobs, media, render  # noqa: E402

db.init()
fails = []


def check(name, ok, extra=""):
    print(("PASS " if ok else "FAIL ") + name + (f"  {extra}" if extra and not ok else ""))
    ok or fails.append(name)


work = Path(tempfile.mkdtemp(prefix="pc-baits-work-"))
silent = work / "silent.mp4"
subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=0x336699:s=320x180:r=10",
                "-frames:v", "20", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(silent)], check=True)
mine = work / "mine.mp4"
shutil.copyfile(silent, mine)
main = work / "main.mp4"
subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=10",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=3", "-t", "3", "-c:v", "libx264",
                "-pix_fmt", "yuv420p", "-c:a", "aac", "-ac", "2", str(main)], check=True)
longmain = work / "longmain.mp4"
subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=10",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=10", "-t", "10", "-c:v", "libx264",
                "-pix_fmt", "yuv420p", "-c:a", "aac", "-ac", "2", str(longmain)], check=True)
wide = work / "wide.mp4"
subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=red:s=1280x720:r=10",
                "-vf", "drawbox=x=640:y=0:w=640:h=720:color=blue:t=fill", "-frames:v", "20",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", str(wide)], check=True)


def make_color(name, color):
    path = work / name
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"color=c={color}:s=320x180:r=10",
                    "-frames:v", "20", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)], check=True)
    return path

check("a video without sound can be read", media.probe_video(silent)["width"] == 320)
try:
    media.probe(silent)
    check("the job probe still asks for sound", False)
except RuntimeError:
    check("the job probe still asks for sound", True)

u, _ = auth._create("bait@example.com", "Bait", password_hash="x")
with ctx.as_user(u.id):
    check("the library starts empty", baits.list_baits() == [])
    meta = baits.add(silent, "bottom.mp4")
    check("a video is added", meta["id"] and meta["name"] == "bottom.mp4")
    check("it is listed", len(baits.list_baits()) == 1)
    check("its thumbnail is made", baits.thumb_path(meta["id"]).is_file())
    check("its file can be found", baits.path(meta["id"]).is_file())

    job = jobs.create({"type": "file", "path": "", "name": "v.mp4"}, {"template": "bait", "bait_id": meta["id"]}, enqueue=False)
    check("the job keeps a copy of the video", Path(job["bait_path"]).is_file())
    check("the browser never sees that path", "bait_path" not in jobs.public(job))
    check("the job remembers the template", job["options"]["template"] == "bait")

    out = render.render_clip(main, work / "out", "b", {"start": 0, "end": 2, "layout": "blur", "captions": False,
                                                       "bait": str(baits.path(meta["id"])), "template": "bait"},
                             [], 640, 360)
    made = media.probe(work / "out" / out["file"])
    check("the bottom video is rendered", (made["width"], made["height"]) == (1080, 1920))
    check("the layout stays the person's choice", out["layout"] == "blur")

    sq = render.render_clip(main, work / "square", "sq", {"start": 0, "end": 2, "layout": "blur", "captions": False,
                                                          "bait": str(baits.path(meta["id"])), "template": "bait_square"},
                            [], 640, 360)
    sq_made = media.probe(work / "square" / sq["file"])
    check("the square format renders", (sq_made["width"], sq_made["height"]) == (1080, 1920))
    im = Image.open(work / "square" / sq["cover"]).convert("RGB")
    check("the top is the main video", sum(im.getpixel((540, 432))) > 40)
    check("the bottom square is the bait",
          all(abs(a - b) <= 24 for a, b in zip(im.getpixel((540, 1400)), (51, 102, 153))))
    check("the bait starts at 55% of the frame",
          all(abs(a - b) <= 24 for a, b in zip(im.getpixel((540, 1070)), (51, 102, 153))))
    check("the main video reaches both edges", sum(im.getpixel((20, 500))) > 30 and sum(im.getpixel((1060, 500))) > 30)
    check("the bottom bait reaches both edges",
          all(abs(a - b) <= 24 for a, b in zip(im.getpixel((20, 1400)), (51, 102, 153)))
          and all(abs(a - b) <= 24 for a, b in zip(im.getpixel((1060, 1400)), (51, 102, 153))))
    o = jobs.clean_options({"template": "bait", "bait_id": meta["id"]})
    check("the bottom template is accepted", o["template"] == "bait")
    try:
        jobs.clean_options({"template": "bait"})
        check("the bottom template needs a video", False)
    except ValueError:
        check("the bottom template needs a video", True)

    audio_out = render.render_clip(main, work / "audio", "a", {"start": 0, "end": 1, "layout": "blur",
                                                               "captions": False, "audio": str(main)}, [], 640, 360)
    audio_made = json.loads(media.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_streams",
                                       str(work / "audio" / audio_out["file"])]))
    track = next(s for s in audio_made["streams"] if s["codec_type"] == "audio")
    check("the sound is rendered at full quality", (int(track["sample_rate"]), int(track["channels"])) == (48000, 2))

    silent_out = render.render_clip(main, work / "silent", "s", {"start": 0, "end": 2, "layout": "blur",
                                                                 "captions": False, "silent": True}, [], 640, 360)
    silent_made = media.probe_video(work / "silent" / silent_out["file"])
    check("a damaged-sound clip renders without audio", (silent_made["width"], silent_made["height"]) == (1080, 1920))

    silent_bait = render.render_clip(main, work / "silent_bait", "sb", {"start": 0, "end": 2, "layout": "blur",
                                                                       "captions": False, "silent": True,
                                                                       "bait": str(baits.path(meta["id"]))}, [], 640, 360)
    silent_bait_made = media.probe_video(work / "silent_bait" / silent_bait["file"])
    check("the bottom video works without sound too", (silent_bait_made["width"], silent_bait_made["height"]) == (1080, 1920))

    baits.delete(meta["id"])
    check("it can be deleted", baits.list_baits() == [])
    try:
        baits.get(meta["id"])
        check("a deleted video is gone", False)
    except FileNotFoundError:
        check("a deleted video is gone", True)
    check("the job's own copy is still there", Path(job["bait_path"]).is_file())
    jobs.delete(job["id"])

with ctx.as_user(u.id):
    red = baits.add(make_color("red.mp4", "0xcc0000"), "red.mp4")
    green = baits.add(make_color("green.mp4", "0x00cc00"), "green.mp4")
    blue = baits.add(make_color("blue.mp4", "0x0000cc"), "blue.mp4")
    job2 = jobs.create({"type": "file", "path": "", "name": "v.mp4"},
                       {"template": "bait_square", "bait_ids": [red["id"], green["id"], blue["id"]]}, enqueue=False)
    check("the square job keeps every chosen video", len(job2["bait_files"]), 3)
    check("the page never sees those paths", "bait_files" not in jobs.public(job2))
    check("the page sees the chosen ids", job2["options"]["bait_ids"], [red["id"], green["id"], blue["id"]])
    paths = [str(Path(job2["dir"]) / f["file"]) for f in job2["bait_files"]]
    check("the job's own copies exist", all(Path(p).is_file() for p in paths))
    o = jobs.clean_options({"template": "bait_square", "bait_ids": [red["id"], green["id"]]})
    check("the square template takes two videos", o["bait_ids"], [red["id"], green["id"]])
    try:
        jobs.clean_options({"template": "bait_square", "bait_ids": [red["id"]]})
        check("the square template needs two videos", False)
    except ValueError:
        check("the square template needs two videos", True)
    norm = work / "color.norm.mp4"
    render.normalize_bait(Path(paths[0]), norm)
    info = media.probe_video(norm)
    check("the prepared bottom is full width", (info["width"], info["height"]), (1080, 864))
    multi = render.render_clip(longmain, work / "multi", "m",
                               {"start": 0, "end": 10, "layout": "blur", "captions": False, "template": "bait_square",
                                "baits": paths, "bait_durations": [2.0, 2.0, 2.0]}, [], 640, 360)
    made = media.probe_video(work / "multi" / multi["file"])
    check("the multi-bait square renders", (made["width"], made["height"]), (1080, 1920))
    colors = []
    for t in (1, 3, 5, 7, 9):
        frame = work / f"multi{t}.png"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", str(t), "-i", str(work / "multi" / multi["file"]),
                        "-frames:v", "1", str(frame)], check=True)
        colors.append(Image.open(frame).convert("RGB").getpixel((540, 1400)))
    want = [(204, 0, 0), (0, 204, 0), (0, 0, 204)]
    check("the chosen baits switch in order",
          all(all(abs(a - b) <= 30 for a, b in zip(px, w)) for px, w in zip(colors[:3], want)), str(colors))
    check("the whole list repeats after it ends",
          all(all(abs(a - b) <= 30 for a, b in zip(px, w)) for px, w in zip(colors[3:], want[:2])), str(colors))
    ready_baits = []
    for i, p in enumerate(paths):
        n = work / f"insert_bait_{i}.norm.mp4"
        render.normalize_bait(Path(p), n)
        ready_baits.append(str(n))
    inserted = render.render_clip(longmain, work / "bait_insert", "bi",
                                  {"start": 0, "end": 10, "layout": "blur", "captions": False, "template": "bait_square",
                                   "baits": ready_baits, "bait_durations": [2.0, 2.0, 2.0],
                                   "insertion": {"path": str(main), "duration": 1.0, "width": 640, "height": 360,
                                                 "audio": True}}, [], 640, 360)
    packets = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "packet=pts_time", "-of", "json",
         str(work / "bait_insert" / inserted["file"])], capture_output=True, text=True, check=True).stdout)["packets"]
    pts = [float(x["pts_time"]) for x in packets if "pts_time" in x]
    stutter = sum(1 for i in range(1, len(pts)) if 0 <= pts[i] - pts[i - 1] < 0.001)
    check("the sound keeps real timestamps when the bottom video changes", stutter == 0, str(stutter))
    pos0 = render.render_clip(wide, work / "pos0", "p0",
                              {"start": 0, "end": 2, "layout": "blur", "captions": False, "silent": True,
                               "template": "bait_square", "bait": paths[0], "main_x": 0.0, "main_y": 0.0}, [], 1280, 720)
    pos1 = render.render_clip(wide, work / "pos1", "p1",
                              {"start": 0, "end": 2, "layout": "blur", "captions": False, "silent": True,
                               "template": "bait_square", "bait": paths[0], "main_x": 0.0, "main_y": 0.25}, [], 1280, 720)
    top = Image.open(work / "pos0" / pos0["cover"]).convert("RGB").getpixel((300, 300))
    moved = Image.open(work / "pos1" / pos1["cover"]).convert("RGB").getpixel((300, 300))
    check("the main video starts at the top", top[0] > 150 and top[1] < 80 and top[2] < 80, str(top))
    check("the main video can be moved down behind the bait", sum(moved) < 30, str(moved))
    o = jobs.clean_options({"main_x": -0.25, "main_y": -0.25})
    check("the main video can be moved up and left", (o["main_x"], o["main_y"]), (-0.25, -0.25))
    o = jobs.clean_options({"bait_y": -0.25})
    check("the bait can be moved up", o["bait_y"], -0.25)
    try:
        jobs.clean_options({"bait_y": 2})
        check("a bait place outside the frame is refused", False)
    except ValueError:
        check("a bait place outside the frame is refused", True)
    pos2 = render.render_clip(wide, work / "pos2", "p2",
                              {"start": 0, "end": 2, "layout": "blur", "captions": False, "silent": True,
                               "template": "bait_square", "bait": paths[0], "bait_y": -0.25}, [], 1280, 720)
    up = Image.open(work / "pos2" / pos2["cover"]).convert("RGB")
    check("the bait is drawn higher", all(abs(a - b) <= 24 for a, b in zip(up.getpixel((540, 700)), (204, 0, 0))),
          str(up.getpixel((540, 700))))
    check("...leaving the bottom black", sum(up.getpixel((540, 1500))) < 30, str(up.getpixel((540, 1500))))
    with ctx.as_user(u.id):
        job4 = jobs.create({"type": "file", "path": "", "name": "v.mp4"},
                           {"template": "bait_square", "bait_ids": [red["id"], green["id"]]}, enqueue=False)
        job4["duration"] = 10
        job4["clips"] = [
            {"id": "clip01", "status": "done", "version": 1, "start": 0, "end": 5, "score": 1},
            {"id": "clip02", "status": "done", "version": 1, "start": 5, "end": 10, "score": 1},
        ]
        jobs.request_render(job4["id"], "clip01", {"main_x": 0.2, "main_y": -0.3, "bait_y": 0.25})
        c1 = next(c for c in job4["clips"] if c["id"] == "clip01")
        c2 = next(c for c in job4["clips"] if c["id"] == "clip02")
        check("only the chosen clip gets the new places",
              (c1["main_x"], c1["main_y"], c1["bait_y"]), (0.2, -0.3, 0.25))
        check("...and it is the only one made again", (c1["status"], c2["status"]), ("queued", "done"))
        jobs.delete(job4["id"])
    job3 = jobs.create({"type": "file", "path": "", "name": "v.mp4"},
                       {"template": "bait", "bait_ids": [red["id"], green["id"]]}, enqueue=False)
    check("the simple bottom template keeps several videos", len(job3["bait_files"]), 2)
    check("the simple bottom template keeps its old first-video path", Path(job3["bait_path"]).is_file())
    check("the simple bottom template accepts several videos",
          jobs.clean_options({"template": "bait", "bait_ids": [red["id"], green["id"]]})["bait_ids"],
          [red["id"], green["id"]])
    oldmulti = render.render_clip(longmain, work / "baitmulti", "bm",
                                  {"start": 0, "end": 6, "layout": "blur", "captions": False, "template": "bait",
                                   "baits": paths[:2], "bait_durations": [2.0, 2.0]}, [], 640, 360)
    oldcolors = []
    for t in (1, 3, 5):
        frame = work / f"old{t}.png"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", str(t), "-i", str(work / "baitmulti" / oldmulti["file"]),
                        "-frames:v", "1", str(frame)], check=True)
        oldcolors.append(Image.open(frame).convert("RGB").getpixel((540, 1400)))
    check("the simple bottom template switches baits too",
          all(all(abs(a - b) <= 30 for a, b in zip(px, w)) for px, w in zip(oldcolors, [want[0], want[1], want[0]])),
          str(oldcolors))
    job3["source_path"] = str(longmain)
    job3["width"], job3["height"], job3["duration"] = 640, 360, 6
    clip3 = {"id": "clip01", "start": 0.0, "end": 6.0, "template": "bait", "captions": False,
             "title": "t", "description": "", "hashtags": [], "hook": "", "score": 1, "version": 0}
    jobs.render_one(job3, clip3, [])
    check("the simple bottom template renders a whole clip", clip3.get("status"), "done")
    check("its prepared baits keep the bottom's own shape",
          [(media.probe_video(Path(job3["dir"]) / f["norm"])["width"],
            media.probe_video(Path(job3["dir"]) / f["norm"])["height"]) for f in job3["bait_files"]],
          [(1080, 960), (1080, 960)])
    jobs.delete(job3["id"])
    job2["source_path"] = str(longmain)
    job2["width"], job2["height"], job2["duration"] = 640, 360, 10
    clip = {"id": "clip01", "start": 0.0, "end": 10.0, "template": "bait_square", "captions": False,
            "title": "t", "description": "", "hashtags": [], "hook": "", "score": 1, "version": 0}
    jobs.render_one(job2, clip, [])
    check("a whole clip picks and prepares its own baits", clip.get("status"), "done")
    check("the prepared baits are kept with the job",
          all((Path(job2["dir"]) / f["norm"]).is_file() for f in job2["bait_files"]))
    check("the clip made by the pipeline is a vertical video",
          (media.probe_video(Path(job2["dir"]) / "clips" / clip["file"])["width"],
           media.probe_video(Path(job2["dir"]) / "clips" / clip["file"])["height"]), (1080, 1920))
    for b in (red, green, blue):
        baits.delete(b["id"])
    jobs.delete(job2["id"])

v, _ = auth._create("other@example.com", "Other", password_hash="x")
with ctx.as_user(u.id):
    meta = baits.add(work / "mine.mp4", "mine.mp4")
with ctx.as_user(v.id):
    try:
        baits.get(meta["id"])
        check("another person cannot use the video", False)
    except FileNotFoundError:
        check("another person cannot use the video", True)

print("ALL PASSED" if not fails else f"{len(fails)} failed")
db.engine.dispose()
shutil.rmtree(work, ignore_errors=True)
shutil.rmtree(os.environ["NAREZALKA_DATA"], ignore_errors=True)
sys.exit(1 if fails else 0)
