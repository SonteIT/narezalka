"""Each user's own settings: alerts (Discord/Telegram), the daily digest and the guided-tour flag.

Kept next to the user in users/<user>/accounts/settings.json, so settings saved before are still found."""
import json
import threading
from pathlib import Path

from . import config, ctx

SECRET_KEYS = ("discord_webhook", "telegram_token")
SETTING_DEFAULTS = {"discord_webhook": "", "telegram_token": "", "telegram_chat": "",
                    "digest_hour": 8, "last_digest": "", "tour_done": False}

_lock = threading.RLock()
_mem: dict = {}


def _dir() -> Path:
    d = config.user_dir(ctx.uid()) / "accounts"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _read() -> dict:
    f = _dir() / "settings.json"
    if not f.exists():
        return {}
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _write(data: dict):
    with _lock:
        d = _dir()
        tmp = d / "settings.json.tmp"
        tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
        try:
            tmp.chmod(0o600)                 # may hold a Discord webhook or a Telegram bot token
        except OSError:
            pass
        tmp.replace(d / "settings.json")
        _mem[ctx.uid()] = data
    ctx.bump()


def forget(uid: str):
    _mem.pop(uid, None)


def settings() -> dict:
    u = ctx.uid()
    if u not in _mem:
        _mem[u] = {**SETTING_DEFAULTS, **_read()}
    return dict(_mem[u])


def save_settings(patch: dict) -> dict:
    with _lock:
        s = settings()
        for k, v in patch.items():
            if k not in SETTING_DEFAULTS:
                continue
            if k == "tour_done":
                v = bool(v)
            elif k == "digest_hour":
                v = max(0, min(23, int(v)))
            else:
                v = str(v).strip()[:300]
                if k == "discord_webhook" and v and not v.startswith("https://discord.com/api/webhooks/"):
                    raise ValueError("That doesn't look like a Discord webhook link.")
                if k in SECRET_KEYS and v == "":
                    continue  # blank means "keep what is saved"
            s[k] = v
        _write(s)
        return s


def public_settings() -> dict:
    s = settings()
    return {k: (bool(v) if k in SECRET_KEYS else v) for k, v in s.items()}
