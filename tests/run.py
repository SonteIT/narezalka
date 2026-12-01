"""Run the test suite against a throwaway copy of the app.

    python tests/run.py

Starts narezalka on a spare port with an empty, temporary data folder, runs the tests against it, then stops it and
deletes the folder. Your real data and your running server are never touched. No AI key is needed: the tests cover accounts, permissions, limits and the queue, not clip quality."""
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except AttributeError:
    pass

ROOT = Path(__file__).resolve().parent.parent
PORT = int(os.environ.get("NAREZALKA_TEST_PORT", "8799"))
BASE = f"http://127.0.0.1:{PORT}"


def main() -> int:
    data = Path(tempfile.mkdtemp(prefix="narezalka-test-"))
    env = {**os.environ, "NAREZALKA_DATA": str(data), "NAREZALKA_PORT": str(PORT), "NAREZALKA_PUBLIC_URL": BASE,
           "NAREZALKA_HOST": "127.0.0.1", "NAREZALKA_AUTO_RELOAD": "0", "DATABASE_URL": "", "PYTHONIOENCODING": "utf-8",
           # On Windows a system proxy can swallow 127.0.0.1 and make the little readiness check fail.
           "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost",
           "NAREZALKA_ACCOUNTS": "1", "NAREZALKA_FETCH_MODEL": "0", "NAREZALKA_UPDATE_CHECK": "0",                   # these tests are about people signing in; tests/test_local.py covers the default
           # nothing outside this machine is contacted: no AI, no email, no Google sign-in
           "NAREZALKA_SMTP_HOST": "", "NAREZALKA_VERIFY_EMAIL": "1",   # the tests cover the confirm-your-email rule
           "GOOGLE_CLIENT_ID": "", "GOOGLE_CLIENT_SECRET": "", "GOOGLE_CLIENT_FILE": "", "PYTHONUNBUFFERED": "1",
           "NAREZALKA_AI_KEY": "", "NAREZALKA_AI_KEY_FILE": "", "NAREZALKA_AI_MODELS": "",
           "NAREZALKA_UPLOAD_PART_MB": "5", "NAREZALKA_MAX_UPLOAD_MB": "64",
           "NAREZALKA_ASR_BACKEND": "parakeet"}     # keep the English model: nothing here should download Whisper
    log = data / "server.log"
    failed = []
    # A system proxy can swallow 127.0.0.1 (the comment above is about this machine). The checks below run in this
    # process, so they need the same "no proxy for localhost" rule the test server is given.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with log.open("w", encoding="utf-8") as out:
        server = subprocess.Popen([sys.executable, "-m", "studio.server"], cwd=ROOT, env=env, stdout=out, stderr=subprocess.STDOUT)
    try:
        for _ in range(90):
            try:
                opener.open(BASE + "/healthz", timeout=2)
                break
            except Exception:  # noqa: BLE001
                if server.poll() is not None:
                    print(log.read_text(encoding="utf-8", errors="replace")[-2000:])
                    return 1
                time.sleep(1)
        else:
            print("The test server did not start.")
            return 1
        runs = [("permissions", ["tests/test_permissions.py", BASE, str(ROOT), sys.executable]),
                ("abuse and limits", ["tests/test_abuse.py", BASE, str(ROOT)]),
                ("queue under load", ["tests/test_load_queue.py", str(ROOT)]),
                ("a day-long video in little memory", ["tests/test_longvideo.py"]),
                ("deleting and bulk actions", ["tests/test_delete.py"]),
                ("saving a video when Windows says busy", ["tests/test_jobsave.py"]),
                ("your own big text on the clips", ["tests/test_bigtext.py"]),
                ("a GIF laid over every clip", ["tests/test_overlay.py"]),
                ("a video insert every minute", ["tests/test_insertion.py"]),
                ("splitting a video into equal parts", ["tests/test_split.py"]),
                ("a whole video without cuts", ["tests/test_whole.py"]),
                ("the small cut and sound editor", ["tests/test_editor.py"]),
                ("the library of videos under a clip", ["tests/test_baits.py"]),
                ("hashtags made without an AI", ["tests/test_hashtags.py"]),
                ("big uploads in pieces", ["tests/test_upload_parts.py", BASE]),
                ("the bottom-video library over HTTP", ["tests/test_bait_api.py", BASE]),
                ("AI services", ["tests/test_ai.py"]),
                ("no sign-in, and the AI key from the dashboard", ["tests/test_local.py"]),
                ("Hindi and Urdu captions in Roman letters", ["tests/test_roman.py"]),
                ("turning captions off and back on", ["tests/test_captions.py"]),
                ("caption place and size: dragged in a 9:16 canvas", ["tests/test_caption_place.py"]),
                ("Whisper: other languages, word timings, no download", ["tests/test_whisper.py"]),
                ("Russian big text on the clips", ["tests/test_ru_text.py"]),
                ("YouTube cookies for refused downloads", ["tests/test_yt_cookies.py"]),
                ("the new-version notice", ["tests/test_updates.py"]),
                ("no limits by default", ["tests/test_limits.py"]),
                ("captions never overlap, stuck clips, sentence endings", ["tests/test_stuck.py"]),
                ("choosing moments: boundaries, repeats and the fallback", ["tests/test_picks.py"]),
                ("ad breaks and frozen screens", ["tests/test_static.py"]),
                ("answers that are not quite right", ["tests/test_answer.py"]),
                ("waiting out AI rate limits", ["tests/test_retry.py"]),
                ("knowing which game a stream is", ["tests/test_games.py"]),
                ("finding the facecam in a gaming stream", ["tests/test_facecam.py"]),
                ("recording time: the buffer knows where each piece sits", ["tests/test_live_times.py"]),
                ("fresh installs: ffmpeg, the speech model, AI errors", ["tests/test_tools.py"]),
                ("the storage folder: full drive, open, move", ["tests/test_storage.py"]),
                ("security: visitor address, email addresses, Google sign-in, prompts", ["tests/test_hardening.py"]),
                ("long logs, the machine monitor, failed recordings, admin day totals", ["tests/test_robustness.py"]),
                ("live recording stops and empty stream URLs", ["tests/test_live.py"])]
        for name, args in runs:
            print(f"\n=== {name} ===", flush=True)
            r = subprocess.run([sys.executable, *args], cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
            lines = (r.stdout + r.stderr).splitlines()
            passed = sum(1 for x in lines if x.startswith("PASS"))
            for x in lines:
                if not x.startswith("PASS") and x.strip():
                    print("  " + x)
            print(f"  {passed} checks passed")
            if r.returncode != 0 or any(x.startswith("FAIL") for x in lines):
                failed.append(name)
    finally:
        server.terminate()
        try:
            server.wait(timeout=15)
        except subprocess.TimeoutExpired:
            server.kill()
        shutil.rmtree(data, ignore_errors=True)
    print("\nFAILED: " + ", ".join(failed) if failed else "\nAll tests passed.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
