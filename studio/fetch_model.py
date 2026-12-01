"""The speech-to-text model: downloaded once, by itself, the first time it is needed.

Nothing has to be run by hand. (python -m studio.fetch_model still works, for getting it ahead of time.)

Two models exist. Parakeet is English-only, about 480 MB, and is the default. Whisper is multilingual, about 460 MB
for the "small" size, and is used when the captions are in another language (NAREZALKA_CAPTION_LANG) or when
NAREZALKA_ASR_BACKEND=whisper. Either is unpacked next to where it will live and moved into place only when it is
whole, so a download that was cut off can never leave half a model behind."""
import re
import shutil
import tarfile
import threading
import urllib.request

from . import config, safe

URL = f"https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/{config.ASR_MODEL_NAME}.tar.bz2"
# The Whisper files the CTranslate2 runtime needs, taken from Hugging Face (the smaller int8 weight is applied when
# the model is loaded, so only one copy of the weights is downloaded).
HF = "https://huggingface.co/Systran/faster-whisper-{size}/resolve/main/{name}"
WHISPER_FILES = {"config.json": 200, "tokenizer.json": 100_000, "vocabulary.txt": 10_000, "model.bin": 50_000_000}
WHISPER_MB = {"tiny": 75, "base": 145, "small": 460, "medium": 1500, "large-v2": 3000, "large-v3": 3000}
_lock = threading.Lock()
state = {"doing": False, "percent": 0, "error": ""}
WAIT = 60   # seconds of silence from the connection before giving up, so a stalled download cannot hang everything


def _whisper() -> bool:
    return config.asr_backend() == "whisper"


def ready() -> bool:
    """Is the whole model there: the word list and all the parts the runtime reads?"""
    if _whisper():
        d = config.WHISPER_MODEL_DIR
        return all((d / name).is_file() and (d / name).stat().st_size >= least
                   for name, least in WHISPER_FILES.items())
    d = config.ASR_MODEL_DIR
    if not (d / "tokens.txt").is_file():
        return False
    return all(any(d.glob(f"{part}*.onnx")) for part in ("encoder", "decoder", "joiner"))


def _download(dest):
    """Save the Parakeet archive to dest, giving up if the connection goes quiet for WAIT seconds."""
    with urllib.request.urlopen(URL, timeout=WAIT) as r, open(dest, "wb") as f:
        total, got = int(r.headers.get("Content-Length") or 0), 0
        while chunk := r.read(1 << 20):
            f.write(chunk)
            got += len(chunk)
            if total > 0:
                state["percent"] = min(99, got * 100 // total)


def _head_size(url: str) -> int:
    """How big the file is, if the server says; 0 when it does not (the bar is then just less exact)."""
    try:
        req = urllib.request.Request(url, method="HEAD")
        with urllib.request.urlopen(req, timeout=WAIT) as r:
            return int(r.headers.get("Content-Length") or 0)
    except Exception:  # noqa: BLE001 - no size: download anyway
        return 0


def _download_file(url: str, dest, done_bytes: int, total: int):
    """Save one Whisper file to dest, counting its bytes into the one progress bar."""
    with urllib.request.urlopen(url, timeout=WAIT) as r, open(dest, "wb") as f:
        got = 0
        while chunk := r.read(1 << 20):
            f.write(chunk)
            got += len(chunk)
            if total > 0:
                state["percent"] = min(99, (done_bytes + got) * 100 // total)


def _ensure_parakeet():
    state.update(doing=True, percent=0, error="")
    print("\n  Downloading the speech model (one time, about 480 MB)...\n", flush=True)
    config.MODELS_DIR.mkdir(parents=True, exist_ok=True)
    tmp, part = config.MODELS_DIR / "speech-model.tar.bz2", config.MODELS_DIR / "speech-model.unpacking"
    try:
        _download(tmp)
        shutil.rmtree(part, ignore_errors=True)
        part.mkdir()
        root = part.resolve()
        with tarfile.open(tmp, "r:bz2") as t:
            for m in t.getmembers():  # only plain files and folders that stay inside the unpacking folder
                if not (m.isfile() or m.isdir()):
                    continue                     # links are never unpacked, so they can't point outside
                name = m.name.replace("\\", "/")
                if name.startswith("/") or ".." in name.split("/") or re.match(r"^[A-Za-z]:", name):
                    continue                     # absolute paths and ".." are refused
                target = (root / name).resolve()
                if target != root and root not in target.parents:
                    continue                     # a path that resolves outside the folder is refused
                t.extract(m, part)
        got = part / config.ASR_MODEL_NAME
        if not got.is_dir():
            raise OSError("the download did not contain the model")
        shutil.rmtree(config.ASR_MODEL_DIR, ignore_errors=True)        # a half-finished one from before
        got.rename(config.ASR_MODEL_DIR)
        print("  Speech model ready.\n", flush=True)
    except Exception as e:  # noqa: BLE001
        state["error"] = safe.friendly(e, 200)
        raise RuntimeError("narezalka couldn't download its speech model (about 480 MB, needed once). Check the "
                           "internet connection and free disk space, then try again, or run "
                           f"python -m studio.fetch_model to see what goes wrong. What it reported: {state['error']}") from e
    finally:
        state["doing"] = False
        tmp.unlink(missing_ok=True)
        shutil.rmtree(part, ignore_errors=True)


def _ensure_whisper():
    state.update(doing=True, percent=0, error="")
    size = config.WHISPER_MODEL
    mb = WHISPER_MB.get(size, 460)
    print(f"\n  Downloading the speech model (one time, about {mb} MB)...\n", flush=True)
    config.MODELS_DIR.mkdir(parents=True, exist_ok=True)
    tmp = config.MODELS_DIR / "whisper-model.downloading"
    try:
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir()
        urls = {name: HF.format(size=size, name=name) for name in WHISPER_FILES}
        sizes = {name: _head_size(url) for name, url in urls.items()}
        total = sum(sizes.values()) or sum(WHISPER_FILES.values())
        done = 0
        for name in WHISPER_FILES:
            _download_file(urls[name], tmp / name, done, total)
            done += (tmp / name).stat().st_size
        config.WHISPER_MODEL_DIR.mkdir(parents=True, exist_ok=True)
        for name in WHISPER_FILES:
            (config.WHISPER_MODEL_DIR / name).unlink(missing_ok=True)
            (tmp / name).replace(config.WHISPER_MODEL_DIR / name)
        print("  Speech model ready.\n", flush=True)
    except Exception as e:  # noqa: BLE001
        state["error"] = safe.friendly(e, 200)
        raise RuntimeError(f"narezalka couldn't download its speech model (about {mb} MB, needed once). Check the "
                           "internet connection and free disk space, then try again, or run "
                           f"python -m studio.fetch_model to see what goes wrong. What it reported: {state['error']}") from e
    finally:
        state["doing"] = False
        shutil.rmtree(tmp, ignore_errors=True)


def ensure() -> None:
    """Make sure the model is on this computer, downloading it if it is not. One download at a time: anything else
    that needs the model meanwhile waits for it here."""
    if ready():
        return
    with _lock:
        if ready():
            return
        if _whisper():
            _ensure_whisper()
        else:
            _ensure_parakeet()


def main():
    if ready():
        print("Speech model already present.")
        return
    ensure()


if __name__ == "__main__":
    main()
