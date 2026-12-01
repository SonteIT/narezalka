"""The big text at the top (the hook) in Russian: the AI writes it in Russian, it stays in Cyrillic, and it is drawn
with the bundled font that has those letters. Runs against the code directly, with its own empty data folder."""
import os
import shutil
import sys
import tempfile

os.environ["NAREZALKA_DATA"] = tempfile.mkdtemp(prefix="pc-rutext-")
os.environ["DATABASE_URL"] = ""
os.environ.update(NAREZALKA_CAPTION_LANG="ru", NAREZALKA_ASR_BACKEND="parakeet")
sys.path.insert(0, ".")
import numpy as np      # noqa: E402
from studio import brain, config, render, roman      # noqa: E402

fails = []


def check(name, got, want=True):
    ok = want(got) if callable(want) else got == want
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"   got {got!r}"))
    ok or fails.append(name)


check("Russian captions mean a Russian big text", config.CAPTION_LANG, "ru")
check("the AI is told to write the big text in Russian", "in Russian" in brain._language_rule())
check("...and that the highlighted words are words actually said", "highlight_words in Russian" in brain._language_rule())

t = brain._tidy({"hook": "он сошёл с ума", "title": "He lost it", "description": "D", "hashtags": ["клип"],
                 "highlight_words": ["сошёл", "ум"], "score": 80}, 0, 30)
check("the big text stays Cyrillic, in capitals", t["hook"], "ОН СОШЁЛ С УМА")
check("the highlighted words stay Russian", t["highlight_words"], ["сошёл", "ум"])
check("the post title stays English", t["title"], "He lost it")
check("a Cyrillic hashtag survives", t["hashtags"], ["клип"])

check("a script the font cannot draw is still spelled out, not left in the heading",
      roman.latin_unless_cyrillic("Привет यार"),
      lambda s: s.startswith("Привет ") and roman.is_cyrillic(s) and "यार" not in s)
check("words are compared for highlighting in any script", render._key("Сошёл,"), "сошёл")

words = [{"w": "он", "s": 0.2, "e": 0.5}, {"w": "сошёл", "s": 0.5, "e": 1.0},
         {"w": "с", "s": 1.0, "e": 1.2}, {"w": "ума", "s": 1.2, "e": 1.7}]
ass = render.build_ass(words, 0, 2, t["hook"], "bounce", ["сошёл", "ума"], 300, 1380)
lines = ass.splitlines()
hook_style = next(x for x in lines if x.startswith("Style: Hook")).split(",")
check("the Russian heading is drawn with the Cyrillic font", "Montserrat Alternates ExtraBold" in hook_style[1])
check("...in its bold face", hook_style[7], "1")
check("the heading is in the file as typed, in capitals",
      any(x.startswith("Dialogue: 4") and "ОН СОШЁЛ С УМА" in x for x in lines), True)
check("the Russian words are highlighted in the captions",
      any(x.startswith("Dialogue: 2") and "СОШЁЛ" in x and "00F0FF" in x for x in lines), True)

# ---- the prompt used when a whole video is read
seen = []


def fake_ask(prompt, schema=None, purpose="AI call", timeout=None):
    seen.append(prompt)
    return [{"start": 1, "end": 20, "score": 90, "category": "other", "hook": "Он рискнул",
             "title": "He risked it", "description": "D", "hashtags": ["clip"], "reason": "r",
             "highlight_words": ["рискнул"]}], "m", 10


brain.ask_ai = fake_ask
spoken = [{"w": "привет", "s": float(i), "e": i + 0.4} for i in range(0, 40)]
clips, _info = brain.find_clips(spoken, np.zeros(45), 45, "Тест", "Канал")
check("the clip prompt carries the Russian rule",
      bool(seen) and "big text shown on the video" in seen[0] and "in Russian" in seen[0])
check("the generated big text comes back in Russian", [c["hook"] for c in clips], ["ОН РИСКНУЛ"])

shutil.rmtree(os.environ["NAREZALKA_DATA"], ignore_errors=True)
print("ALL PASSED" if not fails else f"{len(fails)} failed")
sys.exit(1 if fails else 0)
