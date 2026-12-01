"""Which user the current code is running for.

Web requests get it from the session cookie (set by the middleware in server.py). Background threads have no
request, so they set it themselves from the job, recording or post they are working on. Every module that
touches user data asks here, which is what keeps one user's creators, clips and accounts away from
another's."""
import collections
import contextlib
import contextvars
import threading

from . import stop

_uid = contextvars.ContextVar("narezalka_uid", default=None)


class NoUser(RuntimeError):
    pass


def uid() -> str:
    u = _uid.get()
    if u is None:
        raise NoUser("No signed-in user in this context")
    return u


def uid_or_none():
    return _uid.get()


def set_uid(u):
    """For a thread that works for one user for its whole life."""
    _uid.set(u)


@contextlib.contextmanager
def as_user(u):
    token = _uid.set(u)
    try:
        yield
    finally:
        _uid.reset(token)


def bind(fn):
    """Wrap fn so it runs as the current user, even on another thread (threads do not inherit this). The same
    goes for the stop token of the work it belongs to, so a stopped video also stops on its helper threads."""
    u = _uid.get()
    stop_token = stop.current()

    def run(*a, **k):
        token = _uid.set(u)
        made = stop.set_token(stop_token)
        try:
            return fn(*a, **k)
        finally:
            stop.reset_token(made)
            _uid.reset(token)

    return run


# A number per user that goes up whenever something they can see changes (a job, a creator, an account).
# The page sends back the number it last saw; if it is the same, the server answers "nothing new" without
# touching the disk or building anything. With many people online this is what keeps the page checks cheap.
_ver = collections.defaultdict(int)
_ver_lock = threading.Lock()


def bump(u=None):
    u = u or _uid.get()
    if u:
        with _ver_lock:
            _ver[u] += 1


def version(u=None) -> int:
    with _ver_lock:
        return _ver[u or uid()]
