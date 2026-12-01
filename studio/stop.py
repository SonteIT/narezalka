"""Stopping a video that is still being made.

Each piece of work (one video, one clip being re-made) gets a token. The code checks the token at every stage,
and a program it started (ffmpeg, yt-dlp's downloads, the sound reader) is killed when the token is stopped. That
way the work ends at once instead of finishing first, and the person can delete everything immediately.

A token follows the work onto the helper threads it starts, because they are wrapped with `ctx.bind`.
"""
import contextvars
import subprocess
import threading


class Stopped(Exception):
    """This work was stopped by the person who started it."""


_current = contextvars.ContextVar("narezalka_stop", default=None)


class Token:
    def __init__(self):
        self.event = threading.Event()
        self.procs = set()
        self.lock = threading.Lock()

    def stop(self):
        """Stop the work now and kill whatever it is running."""
        self.event.set()
        with self.lock:
            procs = list(self.procs)
        for p in procs:
            try:
                p.kill()
            except OSError:
                pass

    def stopped(self) -> bool:
        return self.event.is_set()

    def check(self):
        if self.event.is_set():
            raise Stopped("Stopped by you.")

    def add(self, proc):
        with self.lock:
            self.procs.add(proc)

    def remove(self, proc):
        with self.lock:
            self.procs.discard(proc)


def current():
    return _current.get()


def set_token(token):
    return _current.set(token)


def reset_token(token):
    _current.reset(token)


def stopped() -> bool:
    token = current()
    return bool(token and token.stopped())


def check():
    """Raise Stopped when the work this thread belongs to has been stopped."""
    token = current()
    if token:
        token.check()


def bind(fn):
    """Wrap fn so it runs with the same token on another thread."""
    token = current()

    def run(*a, **k):
        made = _current.set(token)
        try:
            return fn(*a, **k)
        finally:
            _current.reset(made)

    return run


def run(cmd, **kw):
    """subprocess.run, but a program started by a stopped piece of work is killed at once."""
    token = current()
    if token is None:
        return subprocess.run(cmd, **kw)
    token.check()
    opts = dict(kw)
    timeout = opts.pop("timeout", None)
    check_rc = opts.pop("check", False)
    if opts.pop("capture_output", False):
        opts.setdefault("stdout", subprocess.PIPE)
        opts.setdefault("stderr", subprocess.PIPE)
    data = opts.pop("input", None)
    p = subprocess.Popen(cmd, **opts)
    token.add(p)
    try:
        try:
            out, err = p.communicate(data, timeout=timeout)
        except subprocess.TimeoutExpired:
            p.kill()
            p.communicate()
            raise
        except BaseException:
            p.kill()
            try:
                p.communicate()
            except OSError:
                pass
            raise
    finally:
        token.remove(p)
    token.check()
    if check_rc and p.returncode:
        raise subprocess.CalledProcessError(p.returncode, cmd, out, err)
    return subprocess.CompletedProcess(cmd, p.returncode, out, err)
