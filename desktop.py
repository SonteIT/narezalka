"""narezalka's desktop launcher: starts the same web server on 127.0.0.1, waits until it answers, then opens a
window. `python -m studio.server` keeps working exactly as before; this file only wraps it for the .exe build.

Data lives next to narezalka.exe (data/ and storage.json). If that folder cannot be written to (for example the
exe was put in Program Files), it falls back to %LOCALAPPDATA%\\narezalka. An optional .env next to the exe is
read before anything else, so keys and ports can be changed without rebuilding. Logs go to data/logs/desktop.log.
"""
import ctypes
import faulthandler
import json
import logging
import os
import socket
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

NAME = "narezalka"
LOG = None
MUTEX = None
DATA = None
STORAGE = None
RUNTIME = None


def _base() -> Path:
    return Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent


def _write_test(folder: Path) -> bool:
    try:
        folder.mkdir(parents=True, exist_ok=True)
        probe = folder / f".write-{os.getpid()}"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def _load_env(path: Path):
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _dirs():
    wanted = os.environ.get("NAREZALKA_DATA")
    if wanted:
        data = Path(wanted).expanduser()
        if not _write_test(data):
            raise RuntimeError(f"Папка данных {data} недоступна для записи.")
        storage = Path(os.environ.get("NAREZALKA_STORAGE_FILE") or data / "storage.json")
        return data, storage
    base = _base()
    portable = base / "data"
    if _write_test(portable):
        return portable, Path(os.environ.get("NAREZALKA_STORAGE_FILE") or base / "storage.json")
    local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / NAME
    data = local / "data"
    if not _write_test(data):
        raise RuntimeError(f"Не удалось создать папку данных ни рядом с программой, ни в {local}.")
    return data, Path(os.environ.get("NAREZALKA_STORAGE_FILE") or local / "storage.json")


class _Tee:
    def __init__(self, *streams):
        self.streams = [s for s in streams if s]

    def write(self, text):
        for stream in self.streams:
            try:
                stream.write(text)
                stream.flush()
            except Exception:  # noqa: BLE001
                pass

    def flush(self):
        for stream in self.streams:
            try:
                stream.flush()
            except Exception:  # noqa: BLE001
                pass


def _setup_logging(data: Path):
    global LOG
    logs = data / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    path = logs / "desktop.log"
    LOG = path
    try:
        file = open(path, "a", encoding="utf-8", buffering=1)
    except OSError:
        return
    sys.stdout = _Tee(sys.stdout, file)
    sys.stderr = _Tee(sys.stderr, file)
    faulthandler.enable(file=file)
    logging.basicConfig(level=logging.INFO, handlers=[logging.StreamHandler(file)],
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def _message(text: str, error: bool = False):
    print(text, flush=True)
    if os.name != "nt":
        return
    flags = 0x40000 | 0x10000 | (0x10 if error else 0x40)  # topmost, foreground, error/info
    try:
        ctypes.windll.user32.MessageBoxW(None, text, NAME, flags)
    except Exception:  # noqa: BLE001
        pass


def _free(port: int) -> bool:
    try:
        with socket.socket() as s:
            s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False


def _choose_port() -> int:
    wanted = os.environ.get("NAREZALKA_PORT")
    if wanted:
        try:
            port = int(wanted)
        except ValueError:
            raise RuntimeError(f"NAREZALKA_PORT={wanted!r} — это не номер порта.")
        if not _free(port):
            raise RuntimeError(f"Порт {port} занят другой программой. Закройте её или укажите другой NAREZALKA_PORT.")
        return port
    for port in range(8765, 8786):
        if _free(port):
            return port
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _single_instance() -> bool:
    """True when this is the first copy. A second copy opens the first one's page and stops."""
    global MUTEX
    if os.name != "nt":
        return True
    kernel32 = ctypes.windll.kernel32
    MUTEX = kernel32.CreateMutexW(None, False, "Local\\narezalka-desktop")
    return kernel32.GetLastError() != 183


def _existing_url() -> str:
    try:
        return json.loads((DATA / "runtime.json").read_text(encoding="utf-8")).get("url") or ""
    except (OSError, ValueError, AttributeError):
        return ""


def _wait_health(url: str, server, thread):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.time() + 90
    while time.time() < deadline:
        if not thread.is_alive():
            raise RuntimeError("Сервер narezalka остановился, не успев запуститься.")
        try:
            opener.open(url + "/healthz", timeout=2).read()
            return
        except Exception:  # noqa: BLE001
            time.sleep(0.4)
    raise RuntimeError("Сервер narezalka не ответил за 90 секунд. Подробности в логе.")


def _open_window(url: str) -> bool:
    try:
        import webview
    except Exception:  # noqa: BLE001
        return False
    try:
        webview.create_window(NAME, url, width=1280, height=860, min_size=(900, 600), confirm_close=False)
        webview.start()
        return True
    except Exception as e:  # noqa: BLE001
        logging.exception("pywebview failed, opening the browser instead: %s", e)
        return False


def _open_browser(url: str):
    webbrowser.open(url)
    _message(f"narezalka открыта в браузере.\n\nНажмите «ОК», чтобы остановить сервер.\n\nДанные: {DATA}\nЛог: {LOG}")


def main():
    global DATA, STORAGE, RUNTIME
    if getattr(sys, "frozen", False):
        import multiprocessing
        multiprocessing.freeze_support()
    _load_env(_base() / ".env")
    DATA, STORAGE = _dirs()
    os.environ["NAREZALKA_DATA"] = str(DATA)
    os.environ.setdefault("NAREZALKA_STORAGE_FILE", str(STORAGE))
    _setup_logging(DATA)
    RUNTIME = DATA / "runtime.json"
    logging.info("narezalka desktop starting; data=%s", DATA)

    check = "--check" in sys.argv
    if not check and not _single_instance():
        url = _existing_url() or f"http://127.0.0.1:{os.environ.get('NAREZALKA_PORT') or 8765}/app"
        webbrowser.open(url)
        _message("narezalka уже запущена в другом окне — открыл её страницу.")
        return

    port = _choose_port()
    os.environ.setdefault("NAREZALKA_HOST", "127.0.0.1")
    os.environ["NAREZALKA_PORT"] = str(port)
    os.environ.setdefault("NAREZALKA_PUBLIC_URL", f"http://127.0.0.1:{port}")
    os.environ["NAREZALKA_AUTO_RELOAD"] = "0"

    import uvicorn
    from studio.server import app

    config = uvicorn.Config(app, host=os.environ["NAREZALKA_HOST"], port=port, log_level="warning",
                            backlog=4096, log_config=None)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="narezalka-server", daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{port}"
    try:
        _wait_health(url, server, thread)
        RUNTIME.write_text(json.dumps({"port": port, "url": url + "/app", "pid": os.getpid()}), encoding="utf-8")
        logging.info("narezalka is ready at %s", url)
        if check:
            print(f"OK {url}/app")
            return
        if not _open_window(url + "/app"):
            logging.warning("pywebview is not available; using the browser")
            _open_browser(url + "/app")
    finally:
        try:
            server.should_exit = True
        except Exception:  # noqa: BLE001
            pass
        try:
            thread.join(timeout=12)
        except Exception:  # noqa: BLE001
            pass
        try:
            RUNTIME.unlink(missing_ok=True)
        except OSError:
            pass
        logging.info("narezalka desktop stopped")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        logging.exception("narezalka desktop could not start")
        if "--check" not in sys.argv:
            _message(f"narezalka не запустилась.\n\n{e}\n\nЛог: {LOG}", error=True)
        raise
