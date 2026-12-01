"""Whisper (multilingual speech to text): which backend is chosen, what counts as a whole model, and how its words
become captions. Nothing is downloaded and no model is loaded: the parts that talk to faster-whisper are fed a fake."""
import os
import shutil
import sys
import tempfile

os.environ["NAREZALKA_DATA"] = tempfile.mkdtemp(prefix="pc-whisper-")
os.environ["DATABASE_URL"] = ""
os.environ.update(NAREZALKA_ASR_BACKEND="whisper", NAREZALKA_CAPTION_LANG="ru")
os.environ.pop("NAREZALKA_ASR_LANG", None)
sys.path.insert(0, ".")
from studio import brain, config, fetch_model, roman, transcribe      # noqa: E402

fails = []


def check(name, got, want=True):
    ok = want(got) if callable(want) else got == want
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"   got {got!r}"))
    ok or fails.append(name)


# ---- the backend
check("Russian captions choose the multilingual model", (config.asr_backend(), transcribe.WHISPER), ("whisper", True))
check("...and it is the model the downloader looks for", fetch_model._whisper(), True)

# ---- what counts as a whole model
d = config.WHISPER_MODEL_DIR
assert str(d).startswith(os.environ["NAREZALKA_DATA"]), "the test must only touch its own folder"
check("no model to begin with", fetch_model.ready(), False)
d.mkdir(parents=True)
for name, least in fetch_model.WHISPER_FILES.items():
    with open(d / name, "wb") as f:
        f.truncate(least - 1)
check("files that were cut off do not count", fetch_model.ready(), False)
with open(d / "model.bin", "wb") as f:
    f.truncate(fetch_model.WHISPER_FILES["model.bin"])
for name in ("config.json", "tokenizer.json", "vocabulary.txt"):
    with open(d / name, "wb") as f:
        f.truncate(fetch_model.WHISPER_FILES[name])
check("all four parts at full size count", fetch_model.ready(), True)

# ---- one piece of audio through Whisper, with word timings
seen = {}


class Word:
    def __init__(self, word, start, end):
        self.word, self.start, self.end = word, start, end


class Segment:
    words = [Word(" Привет,", 0.0, 0.5), Word(" это", 0.5, 0.9), Word(" тест.", 0.9, 1.4)]


class Rec:
    def transcribe(self, seg, **kw):
        seen.update(kw)
        return [Segment()], None


out = transcribe._whisper_words(Rec(), None)
check("words come out trimmed, in order, at their own moments",
      out, [{"w": "Привет,", "s": 0.0, "e": 0.5}, {"w": "это", "s": 0.5, "e": 0.9}, {"w": "тест.", "s": 0.9, "e": 1.4}])
check("word timings are asked for, and the language is detected when not set",
      (seen.get("word_timestamps"), seen.get("language")), (True, None))

# ---- Russian speech is kept, not "translated into Russian"
calls = []


def fake_ask(prompt, schema=None, purpose="AI call", timeout=None):
    calls.append(purpose)
    if purpose == "Caption translation":
        n = int(prompt.split("Lines (")[1].split(")")[0])
        return [f"Перевод {i + 1}" for i in range(n)], "m", 10
    return ["Привет,", "это", "тест."], "m", 10


brain.ask_ai = fake_ask
ru = [{"w": "Привет,", "s": 0.0, "e": 0.5}, {"w": "это", "s": 0.5, "e": 0.9}, {"w": "тест", "s": 0.9, "e": 1.4}]
got = brain.captions(ru, "", "", target="ru")
check("Russian heard by Whisper stays Russian (wording is tidied, not translated)",
      (" ".join(w["w"] for w in got), calls), ("Привет, это тест.", ["Caption wording fix"]))
check("...and nothing is spelled out in Latin letters", any(roman.is_cyrillic(w["w"]) for w in got), True)

calls.clear()
en = [{"w": "hello", "s": 0.0, "e": 0.4}, {"w": "everyone", "s": 0.4, "e": 0.9}, {"w": "here", "s": 0.9, "e": 1.3}]
got = brain.captions(en, "", "", target="ru")
check("English heard by Whisper is translated into Russian",
      (any(roman.is_cyrillic(w["w"]) for w in got), "Caption translation" in calls), (True, True))

shutil.rmtree(os.environ["NAREZALKA_DATA"], ignore_errors=True)
print("ALL PASSED" if not fails else f"{len(fails)} failed")
sys.exit(1 if fails else 0)
