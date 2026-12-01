"""The big text on the video: a person can set their own, for every clip of a video or as a creator's standing text,
for a campaign that asks for a set line. Runs against the code directly with its own empty data folder."""
import os
import sys
import tempfile

os.environ["NAREZALKA_DATA"] = tempfile.mkdtemp(prefix="pc-bigtext-")
os.environ["DATABASE_URL"] = ""
sys.path.insert(0, ".")
from pathlib import Path  # noqa: E402
from unittest.mock import patch  # noqa: E402

from studio import auth, cliptext, creators, ctx, db, jobs, render  # noqa: E402

db.init()
fails = []


def check(name, ok, extra=""):
    print(("PASS " if ok else "FAIL ") + name + (f"  {extra}" if extra and not ok else ""))
    ok or fails.append(name)


check("the text is kept as typed, links and names included", creators.clean_hook("  Clipped from  @kai #ad  ") == "Clipped from @kai #ad")
check("it is one line", creators.clean_hook("a\nb\x00c") == "a b c")
check("it is short enough for the box", len(creators.clean_hook("x" * 200)) == 60)
check("nothing typed is nothing", creators.clean_hook(None) == "" and creators.clean_hook("   ") == "")
check("what is typed reaches the picture whole", "@kai #ad" in "\n".join(render._hook_events(render._clean("Clipped from @kai #ad"), 10, 300)))

u, _ = auth._create("bt@example.com", "Bt", password_hash="x")
with ctx.as_user(u.id):
    check("a video with no text asks the AI for one, as before", jobs.clean_options({}).get("hook_text") is None)
    check("the text given for a video is kept", jobs.clean_options({"hook_text": " SUBSCRIBE "})["hook_text"] == "SUBSCRIBE")
    check("an empty text is kept too, so it can clear a creator's", jobs.clean_options({"hook_text": ""}) == {"hook_text": ""})
    check("big text is on by default", jobs.clip_hook("AI HOOK", {}) == "AI HOOK")
    check("switching it off removes the heading", jobs.clip_hook("AI HOOK", {"big_text": False}) == "")
    check("a typed line still wins when big text is on", jobs.clip_hook("AI HOOK", {"big_text": True, "hook_text": "MINE"}) == "MINE")
    check("switching it off wins over a typed line", jobs.clip_hook("AI HOOK", {"big_text": False, "hook_text": "MINE"}) == "")
    check("big text is on or off", jobs.clean_options({"big_text": False})["big_text"] is False)
    try:
        jobs.clean_options({"big_text": "yes"})
        check("nonsense big-text settings are refused", False)
    except ValueError:
        check("nonsense big-text settings are refused", True)
    empty_ass = render.build_ass([], 0, 5, "", "bounce", [], 300, 900)
    check("no heading is drawn when big text is off",
          not any(line.startswith("Dialogue:") and ",Hook," in line for line in empty_ass.splitlines()))

    plain = jobs.create({"type": "file", "path": "", "name": "v.mp4"}, {}, enqueue=False)
    check("by default there is no custom text", plain["options"]["hook_text"] == "")
    own = jobs.create({"type": "file", "path": "", "name": "v.mp4"}, {"hook_text": "WATCH THIS"}, enqueue=False)
    check("a video can carry its own text", own["options"]["hook_text"] == "WATCH THIS")

    c = creators.create({"name": "Streamer", "hook_text": "Clipped from @streamer"})
    check("a creator keeps a standing text", creators.get(c["id"])["hook_text"] == "Clipped from @streamer")
    from_creator = jobs.create({"type": "file", "path": "", "name": "v.mp4"}, {}, enqueue=False, creator=c["id"])
    check("a video of that creator uses it", from_creator["options"]["hook_text"] == "Clipped from @streamer")
    over = jobs.create({"type": "file", "path": "", "name": "v.mp4"}, {"hook_text": "ONLY THIS ONE"}, enqueue=False, creator=c["id"])
    check("a video can use another text than the creator's", over["options"]["hook_text"] == "ONLY THIS ONE")
    cleared = jobs.create({"type": "file", "path": "", "name": "v.mp4"}, {"hook_text": ""}, enqueue=False, creator=c["id"])
    check("...or none, and the AI writes them", cleared["options"]["hook_text"] == "")
    creators.update(c["id"], {"hook_text": ""})
    check("a creator's text can be removed", creators.get(c["id"])["hook_text"] == "")
    c_off = creators.create({"name": "Quiet", "big_text": False})
    off_video = jobs.create({"type": "file", "path": "", "name": "v.mp4"}, {}, enqueue=False, creator=c_off["id"])
    check("a creator can switch big text off for their videos", off_video["options"]["big_text"] is False)
    check("the creator setting is remembered", creators.get(c_off["id"])["big_text"] is False)

# ---- the description: written once, used for every clip
NL = chr(10)
check("a description keeps its line breaks and its links", creators.clean_description("Follow @kai" + chr(13) + chr(10) + "https://example.com #ad  ") == "Follow @kai" + NL + "https://example.com #ad")
check("it is cut at 2000 characters", len(creators.clean_description("x" * 5000)) == 2000)
check("nothing typed is nothing", creators.clean_description(None) == "" and creators.clean_description(" " + NL + " ") == "")
with ctx.as_user(u.id):
    check("a video can carry its own description", jobs.create({"type": "file", "path": "", "name": "v.mp4"}, {"description_text": "Set text"}, enqueue=False)["options"]["description_text"] == "Set text")
    check("by default there is none", jobs.create({"type": "file", "path": "", "name": "v.mp4"}, {}, enqueue=False)["options"]["description_text"] == "")
    c2 = creators.create({"name": "Other", "description_text": "Line 1" + NL + "Line 2"})
    got = jobs.create({"type": "file", "path": "", "name": "v.mp4"}, {}, enqueue=False, creator=c2["id"])["options"]["description_text"]
    check("a creator's description is the start of each of their videos", got == "Line 1" + NL + "Line 2", repr(got))
    check("...and one video can use another, or none", (jobs.create({"type": "file", "path": "", "name": "v.mp4"}, {"description_text": "Mine"}, enqueue=False, creator=c2["id"])["options"]["description_text"],
          jobs.create({"type": "file", "path": "", "name": "v.mp4"}, {"description_text": ""}, enqueue=False, creator=c2["id"])["options"]["description_text"]) == ("Mine", ""))

clip = {"description": "My set text", "hashtags": ["gta", "clip"]}
check("the AI's hashtags are added to the AI's description", cliptext.caption(clip, {"post_footer": ""}) == "My set text" + NL * 2 + "#gta #clip")
check("a description the person wrote is posted as it is", cliptext.caption(dict(clip, fixed_description=True), {"post_footer": "Clipped from @x"}) == "My set text" + NL * 2 + "Clipped from @x")

with patch.object(render, "_render_in", return_value={"file": "a.mp4"}) as encode:
    render.render_clip(Path("x.mp4"), Path(os.environ["NAREZALKA_DATA"]) / "out", "a", {"start": 0, "end": 5, "title": "T", "description": "D text"}, [], 1920, 1080)
    check("the title and description are written into the file as well", encode.call_args.kwargs["meta"]["description"] == "D text" and encode.call_args.kwargs["meta"]["title"] == "T")

print("ALL PASSED" if not fails else f"{len(fails)} failed")
import shutil  # noqa: E402

db.engine.dispose()
shutil.rmtree(os.environ["NAREZALKA_DATA"], ignore_errors=True)
sys.exit(1 if fails else 0)
