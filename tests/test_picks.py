"""Choosing moments: whole-word boundaries, repeats, the loudness fallback and the quality threshold.
Runs against the code directly, with an empty data folder, no AI and no network."""
import os
import sys
import tempfile

os.environ["NAREZALKA_DATA"] = tempfile.mkdtemp(prefix="pc-picks-")
os.environ["DATABASE_URL"] = ""
os.environ["NAREZALKA_FETCH_MODEL"] = "0"
sys.path.insert(0, ".")

import numpy as np  # noqa: E402

from studio import brain, jobs  # noqa: E402

fails = []


def check(name, ok, extra=""):
    print(("PASS " if ok else "FAIL ") + name + (f"  {extra}" if extra and not ok else ""))
    ok or fails.append(name)


def talk(sentences, start=0.0, pause=0.5, punct=True):
    out, t = [], start
    for s in sentences:
        parts = s.split()
        for i, w in enumerate(parts):
            out.append({"w": w + ("." if punct and i == len(parts) - 1 else ""), "s": round(t, 2), "e": round(t + 0.4, 2)})
            t += 0.5
        t += pause
    return out


# ---- repeats: a shared edge is fine, a real overlap is not, and length does not matter
check("a one-second shared edge is not a repeat", not brain._overlaps(0, 10, [{"start": 9, "end": 20}]))
check("a real overlap is a repeat", brain._overlaps(0, 10, [{"start": 7, "end": 20}]))
check("a long clip cannot swallow a short one", brain._overlaps(0, 100, [{"start": 50, "end": 60}]))
check("touching clips are not a repeat", not brain._overlaps(0, 10, [{"start": 10, "end": 20}]))

# ---- boundaries: never start in the middle of a word
w2 = [{"w": "alpha", "s": 0.0, "e": 0.4}, {"w": "beta", "s": 0.6, "e": 1.0},
      {"w": "gamma", "s": 3.0, "e": 3.4}, {"w": "delta", "s": 3.6, "e": 4.0}]
s, e = brain._snap({"start": 3.25, "end": 4.0}, brain.make_lines(w2), w2, 1, 20, 10)
check("a start in the middle of a word backs up to the word", s <= 3.0 + 0.01, str(s))

# ---- the loudest second just outside a window is pulled in; a far one is not
z = np.zeros(60)
z[14] = 5.0
s, e = brain._include_peak(0.0, 10.0, z, 8, 30, 60)
check("a loud peak just outside the window is pulled in", s <= 14.0 <= e, f"{s}-{e}")
check("a peak far away does not move the window", brain._include_peak(20.0, 30.0, z, 8, 30, 60) == (20.0, 30.0))

# ---- movement is read from the map
check("movement is read from the map", brain._motion_peak([0.1, 2.0, 0.3], 0, 3) == 2.0)
check("no map means no movement", brain._motion_peak(None, 0, 3) == 0.0)

# ---- no AI: the fallback centres the loudest second, keeps the minimum length and ends on a sentence
db = np.full(60, -60.0)
db[30] = -10.0
words = [{"w": "before", "s": 27.0, "e": 27.4}, {"w": "the", "s": 27.6, "e": 28.0},
         {"w": "loud", "s": 29.6, "e": 30.0}, {"w": "part", "s": 30.2, "e": 30.6},
         {"w": "after", "s": 32.0, "e": 32.4}]
flines = brain.make_lines(words)
picks = brain.fallback_by_loudness(db, words, 1, 20, 60, lines=flines, min_len=8)
check("the fallback keeps the loudest second inside the clip", len(picks) == 1 and picks[0]["start"] <= 30 <= picks[0]["end"],
      str(picks))
check("the fallback is at least the minimum length", bool(picks) and picks[0]["end"] - picks[0]["start"] >= 8 - 1, str(picks))
check("the fallback does not repeat an existing clip", not brain.fallback_by_loudness(
    db, words, 1, 20, 60, lines=flines, min_len=8, existing=[{"start": 19, "end": 41}]))

# ---- AI answers: ask for more than needed, then keep the strongest and drop weak ones when asked
words3 = talk(["one two three four five six seven eight"] * 8)
answer = [
    {"start": 1.0, "end": 9.0, "score": 30, "category": "other", "hook": "LOW", "title": "Low", "description": "", "hashtags": [], "reason": "low"},
    {"start": 20.0, "end": 28.0, "score": 90, "category": "other", "hook": "HIGH", "title": "High", "description": "", "hashtags": [], "reason": "high"},
]
old_ask = brain.ask_ai


def fake_ai(prompt, purpose=""):
    assert "up to 12 moments" in prompt or "up to" in prompt
    return answer, "model-x", 0


try:
    brain.ask_ai = fake_ai
    loose, _ = brain.find_clips(words3, np.zeros(60), 60.0, max_clips=2, min_len=5, max_len=20, log=lambda m: None)
    strict, _ = brain.find_clips(words3, np.zeros(60), 60.0, max_clips=2, min_len=5, max_len=20, log=lambda m: None,
                                 min_score=60)
finally:
    brain.ask_ai = old_ask
check("both strong and weak moments are kept when no threshold is set", len(loose) == 2, str(loose))
check("the quality threshold drops the weak moment", len(strict) == 1 and strict[0]["hook"] == "HIGH", str(strict))

# ---- the new setting
check("the moment picker is balanced by default", jobs.DEFAULTS["pick_quality"] == "normal")
check("the picker accepts strict", jobs.clean_options({"pick_quality": "strict"})["pick_quality"] == "strict")
check("a nonsense picker setting falls back to balanced", jobs.clean_options({"pick_quality": "wild"})["pick_quality"] == "normal")

print("ALL PASSED" if not fails else f"{len(fails)} failed")
import shutil  # noqa: E402

shutil.rmtree(os.environ["NAREZALKA_DATA"], ignore_errors=True)
sys.exit(1 if fails else 0)
