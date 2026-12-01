"""narezalka web server. Run with:  python -m studio.server

Public pages:  /  /login  /signup          The app:  /app  (signed-in users only)
Everything under /api, /media and /oauth needs a session, except /api/auth/* and /api/public."""
import contextlib
import hashlib
import hmac
import io
import ipaddress
import json
import os
import re
import shutil
import threading
import time
from pathlib import Path
from urllib.parse import quote, urlparse

import sqlalchemy as sa
import uvicorn
from fastapi import Body, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response

from . import admin as admins
from . import account, load
from . import (accounts, ai, alerts, auth, baits, config, creators, ctx, db, jobs, live, media, posting,
               profiles, render, safe, transcribe, usage)

from . import tools as _tools  # noqa: E402


def _quiet(fn):
    try:
        fn()
    except Exception as e:  # noqa: BLE001 - said again, in plain words, when a video needs it
        print(f"  {e}", flush=True)


app = FastAPI(title="narezalka", docs_url=None, redoc_url=None, openapi_url=None)
WEB = config.ROOT / "web"
OPEN = ("/api/auth/", "/pub/", "/api/public", "/auth/google/", "/auth/verify", "/brand/", "/assets/", "/healthz", "/favicon.ico", "/robots.txt", "/sitemap.xml")
PAGES = {"/": "landing.html", "/login": "auth.html", "/signup": "auth.html", "/reset": "reset.html",
         "/privacy": "legal.html", "/terms": "legal.html", "/acceptable-use": "legal.html"}
VIDEO_TYPES = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".ts", ".flv"}
CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
       "font-src 'self' https://fonts.gstatic.com; img-src 'self' data:; media-src 'self' blob:; connect-src 'self'; "
       "frame-src https://player.twitch.tv https://www.youtube-nocookie.com https://player.kick.com; "
       "frame-ancestors 'none'; base-uri 'self'; form-action 'self' https://accounts.google.com")


BOOT = f"{int(time.time()) % 100000:x}"     # part of every sync token, so pages reload their data after a restart


@app.on_event("startup")
async def _more_threads():
    import anyio.to_thread
    anyio.to_thread.current_default_thread_limiter().total_tokens = int(config.env("PEAKCUT_REQUEST_THREADS", "64"))


@app.on_event("startup")
def _startup():
    db.init()
    for f in (config.TMP_DIR / "uploads").glob("*"):      # uploads cut short by a restart
        try:
            f.unlink()
        except OSError:
            pass
    _insert_sweep()                                       # inserts chosen for a batch that never started
    render.install_fonts()
    if _tools.missing():
        print("\n  " + _tools.HELP + "\n", flush=True)
    if not transcribe.REMOTE and config.env("PEAKCUT_FETCH_MODEL", "1") != "0":     # the speech model: fetched now, in the background, if it was never downloaded
        from . import fetch_model
        threading.Thread(target=lambda: _quiet(fetch_model.ensure), daemon=True).start()
    jobs.start()
    live.start()
    posting.start()
    from . import updates
    updates.start()                  # looks for a newer narezalka every minute, in the background


# ================================================================ the gate: who is asking, and are they allowed
class Gate:
    """Runs before every request: finds the signed-in user, blocks what needs sign-in, blocks cross-site form
    posts, caps upload size and adds security headers."""

    def __init__(self, app):
        self.inner = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.inner(scope, receive, send)
        req = Request(scope)
        path, method = scope["path"], scope["method"]

        async def deny(status, msg, redirect=None):
            no_keep = {"Cache-Control": "private, no-store"}      # never kept by a browser or CDN
            resp = RedirectResponse(redirect, 303, headers=no_keep) if redirect else JSONResponse({"detail": msg}, status, headers=no_keep)
            await resp(scope, receive, send)

        if method not in ("GET", "HEAD", "OPTIONS"):
            if not _from_here(req):
                return await deny(403, "Cross-site requests are not allowed.")
            # Only the upload may be big. Everything else is a small form, and is cut off at 256 KB whatever its
            # headers claim, so nobody can fill the server's memory by posting junk (signed in or not).
            piece = method == "PUT" and path.startswith("/api/upload/")
            bait = method == "POST" and path == "/api/baits"
            overlay = method == "POST" and (path == "/api/overlays" or (path.startswith("/api/jobs/") and path.endswith("/overlay")))
            job_insert = method == "POST" and path.startswith("/api/jobs/") and path.endswith("/insertion")
            insert_upload = method == "POST" and path == "/api/insertion"
            if path == "/api/upload":
                cap = (config.MAX_UPLOAD_MB + 8) * 1024 * 1024
            elif piece:
                cap = (min(config.MAX_UPLOAD_MB, config.UPLOAD_PART_MB) + 8) * 1024 * 1024
            elif bait:
                cap = (config.MAX_BAIT_MB + 8) * 1024 * 1024
            elif overlay:
                cap = (config.OVERLAY_MAX_MB + 2) * 1024 * 1024
            elif job_insert or insert_upload:
                cap = (config.INSERT_MAX_MB + 4) * 1024 * 1024
            else:
                cap = 256 * 1024
            try:
                if int(req.headers.get("content-length") or 0) > cap:
                    if overlay:
                        return await deny(413, f"Картинка слишком большая. Предел — {config.OVERLAY_MAX_MB} МБ.")
                    if job_insert or insert_upload:
                        return await deny(413, f"Видео слишком большое. Предел — {config.INSERT_MAX_MB} МБ.")
                    limit = config.MAX_BAIT_MB if bait else config.MAX_UPLOAD_MB
                    return await deny(413, f"That file is too big. The limit is {limit} MB." if path == "/api/upload" or bait else "Запрос слишком большой.")
            except ValueError:
                return await deny(400, "Bad request.")
            seen, inner_receive = 0, receive

            async def receive():
                nonlocal seen
                m = await inner_receive()
                if m["type"] == "http.request":
                    seen += len(m.get("body", b""))
                    if seen > cap:
                        raise HTTPException(413, "Запрос слишком большой.")
                return m

        is_open = path in PAGES or any(path.startswith(p) for p in OPEN)
        admin_area = path == "/admin" or path.startswith(("/admin/", "/api/admin/"))
        if config.ACCOUNTS:
            cookie = req.cookies.get(auth.COOKIE, "")
            user = auth._sess.get(auth._h(cookie)) if cookie and not admin_area else None      # remembered: no database, no thread hop
            user = user[1] if user and time.time() - user[0] < auth.SESS_FOR else (
                await run_in_threadpool(auth.user_for, cookie, admin_area) if cookie else None)
        else:
            # No sign-in: whoever opens the page is the owner. Because nothing else stands in the way, the page
            # must have been asked for by its real address (a number, "localhost", or the address in settings),
            # so another website cannot reach it through a made-up name that points at this machine.
            if not _own_address(req.headers.get("host", "")):
                return await deny(403, "Open narezalka by its own address.")
            if path == "/" or path == "/reset" or path.startswith("/auth/"):
                return await deny(303, "", redirect="/app")
            if path.startswith("/api/auth/") and path != "/api/auth/me":
                return await deny(404, "Not Found")
            user = auth._local or await run_in_threadpool(auth.local_user)
        if admin_area:
            # The admin area does not exist for anyone else: same "not found" whether signed out or a normal user.
            if not user or not user.is_admin:
                return await deny(404, "Not Found")
            if method not in ("GET", "HEAD"):
                # changes must come from our own pages: the browser has to say so, and it has to match
                if not _from_here(req, must_say=True):
                    return await deny(403, "Cross-site requests are not allowed.")
        if not user and not is_open:
            if path == "/app" or path.startswith("/app/"):
                return await deny(401, "", redirect="/login")
            return await deny(401, "Войдите в аккаунт.")
        if user and path in ("/login", "/signup"):
            return await deny(303, "", redirect="/app")
        scope.setdefault("state", {})["user"] = user
        if user and path in ("/api/upload", "/api/upload/start") and method == "POST":
            # decided before a single byte of the file is accepted: verified, has a free slot, has disk space
            def allowed():
                with ctx.as_user(user.id):
                    _need_verified(); _job_slots(); _quota()                     # noqa: E702
            try:
                await run_in_threadpool(allowed)
            except HTTPException as e:
                return await deny(e.status_code, e.detail)
        if user and path.startswith("/api/") and not auth.seen_recently(user.id):
            await run_in_threadpool(auth.touch, user.id)

        unchanged = False

        async def send_with_headers(message):
            nonlocal unchanged
            if unchanged:                       # the browser's copy is current: send no body at all
                if message["type"] == "http.response.body" and not message.get("more_body"):
                    await send({"type": "http.response.body", "body": b""})
                return
            if message["type"] == "http.response.start":
                h = message.setdefault("headers", [])
                if method == "GET" and message.get("status") == 200:
                    tag = next((v.decode("latin-1") for k, v in h if k.lower() == b"etag"), "")
                    have = req.headers.get("if-none-match", "")
                    if tag and have and tag.removeprefix("W/") in [x.strip().removeprefix("W/") for x in have.split(",")]:
                        unchanged = True
                        message["status"] = 304
                        h[:] = [(k, v) for k, v in h if k.lower() not in (b"content-length", b"content-type", b"content-encoding")]
                h += [(b"x-content-type-options", b"nosniff"), (b"x-frame-options", b"DENY"),
                      (b"referrer-policy", b"strict-origin-when-cross-origin"), (b"content-security-policy", CSP.encode()),
                      (b"permissions-policy", b"camera=(), microphone=(), geolocation=()")]
                if config.HTTPS:
                    h.append((b"strict-transport-security", b"max-age=31536000; includeSubDomains"))
                if path.startswith("/api/"):
                    h.append((b"cache-control", b"no-store"))
                elif message.get("status", 200) >= 300 and not any(k.lower() == b"cache-control" for k, _ in h):
                    # redirects and errors are never kept by a CDN: a "not found" for a clip that is still being
                    # made, or a sign-in redirect, must not be shown to anyone later
                    h.append((b"cache-control", b"private, no-store"))
                if path.startswith(("/app", "/admin", "/api/", "/auth/", "/reset", "/media/")):
                    h.append((b"x-robots-tag", b"noindex, nofollow"))
            await send(message)

        token = ctx._uid.set(user.id if user else None)
        try:
            if user and path == "/api/sync" and method == "GET":
                # By far the most common request. When nothing of this user's changed it is answered right here:
                # no worker thread, no database, no disk. Anything else falls through to the normal route.
                quick = _sync_unchanged(req.query_params.get("v", ""))
                if quick is not None:
                    return await JSONResponse(quick)(scope, receive, send_with_headers)
            await self.inner(scope, receive, send_with_headers)
        finally:
            ctx._uid.reset(token)


app.add_middleware(Gate)


class Compress:
    """gzip for text responses. Videos and images are already compressed and need byte ranges, so they pass through."""
    def __init__(self, app):
        from starlette.middleware.gzip import GZipMiddleware
        self.plain, self.gzip = app, GZipMiddleware(app, minimum_size=800, compresslevel=6)

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "") if scope["type"] == "http" else ""
        media = path.startswith(("/media/", "/api/upload")) or path.endswith((".mp4", ".jpg", ".png", ".webp", ".ico"))
        await (self.plain if scope["type"] != "http" or media else self.gzip)(scope, receive, send)


app.add_middleware(Compress)


# Cloudflare's published address ranges (cloudflare.com/ips). PEAKCUT_CDN_RANGES replaces them if they ever change.
_CDN_RANGES = None


def _from_cdn(addr: str) -> bool:
    global _CDN_RANGES
    import ipaddress
    if _CDN_RANGES is None:
        ranges = config.env("PEAKCUT_CDN_RANGES") or (
            "173.245.48.0/20 103.21.244.0/22 103.22.200.0/22 103.31.4.0/22 141.101.64.0/18 108.162.192.0/18 "
            "190.93.240.0/20 188.114.96.0/20 197.234.240.0/22 198.41.128.0/17 162.158.0.0/15 104.16.0.0/13 "
            "104.24.0.0/14 172.64.0.0/13 131.0.72.0/22 2400:cb00::/32 2606:4700::/32 2803:f800::/32 2405:b500::/32 "
            "2405:8100::/32 2a06:98c0::/29 2c0f:f248::/32")
        _CDN_RANGES = [ipaddress.ip_network(r) for r in ranges.replace(",", " ").split()]
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    return any(ip in n for n in _CDN_RANGES)


# Private and local addresses: the only places a reverse proxy in front of narezalka can sit.
_PROXY_CIDRS = ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "169.254.0.0/16",
                "::1/128", "fc00::/7", "fe80::/10")
_PROXY_RANGES = [ipaddress.ip_network(r) for r in _PROXY_CIDRS]


def _trust_proxy() -> bool:
    return (config.env("PEAKCUT_TRUST_PROXY") or "").strip().lower() not in ("", "0", "false", "no")


def _valid_ip(text: str) -> str:
    """The address as text if it really is an IP address, otherwise ""."""
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return ""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return str(ip)


def _from_proxy(addr: str) -> bool:
    clean = _valid_ip(addr)
    if not clean:
        return False
    ip = ipaddress.ip_address(clean)
    return any(ip in n for n in _PROXY_RANGES)


def _ip(request: Request) -> str:
    """The visitor's address, used for rate limits. The connection's own address, or the one the proxy in front
    reports (PEAKCUT_TRUST_PROXY). If that connection comes from the CDN, the CDN's header names the real visitor
    (PEAKCUT_CLIENT_IP_HEADER). The header is believed only when the CDN really sent the request, so nobody can
    pick their own address by sending it themselves.

    The proxy adds the address it saw at the END of X-Forwarded-For. Everything before that was written by the
    visitor, so only the last entry is believed, and only when the connection came from a proxy on a private address."""
    direct = request.client.host if request.client else ""
    peer = direct
    fwd = ",".join(request.headers.getlist("x-forwarded-for"))
    if _trust_proxy() and fwd and _from_proxy(direct):
        peer = _valid_ip(fwd.rsplit(",", 1)[-1].strip()) or direct
    named = config.env("PEAKCUT_CLIENT_IP_HEADER")
    if named and request.headers.get(named) and _from_cdn(peer):
        return _valid_ip(request.headers[named].split(",")[0].strip()[:64]) or peer
    return peer


def _from_here(req, must_say=False) -> bool:
    """Did this change come from narezalka's own page, and not from another website?

    The browser's own answer is trusted first: it marks every request "same-origin" or not, and a web page cannot
    fake that mark. Comparing the page's address with the address the request arrived at is only the fallback,
    because that comparison goes wrong when something in between rewrites either of them (a proxy, an antivirus
    web shield, a browser extension), which made every save fail with "Cross-site requests are not allowed"."""
    if (req.headers.get("sec-fetch-site") or "").lower() == "same-origin":
        return True
    origin = (req.headers.get("origin") or "").rstrip("/").lower()
    if not origin:
        return not must_say
    return urlparse(origin).netloc == (req.headers.get("host") or "").lower() or origin == config.PUBLIC_URL.lower()


def _own_address(host: str) -> bool:
    """Is this the address narezalka is really reached by? A number (127.0.0.1, 192.168.1.20), "localhost", or the
    host in PEAKCUT_PUBLIC_URL."""
    import ipaddress
    name = host.strip().lower()
    name = name[1:name.index("]")] if name.startswith("[") and "]" in name else name.rsplit(":", 1)[0] if ":" in name else name
    if name in ("localhost", urlparse(config.PUBLIC_URL).hostname or "") or name.endswith(".localhost"):
        return True
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        return False


def _me(request: Request):
    return request.state.user


def _admin(request: Request):
    """The signed-in admin, read from the database for this very request. Anyone else gets "not found"."""
    u = getattr(request.state, "user", None)
    if not u or not u.is_admin or u.disabled:
        raise HTTPException(404)
    return u


def _need_verified():
    if not auth.is_verified(ctx.uid()):
        raise HTTPException(403, "Сначала подтвердите почту. Мы отправили ссылку при регистрации; новую можно отправить из баннера сверху.")


# ================================================================ pages
def _page(name, shared=False):
    """A page. The browser keeps its copy and asks each time whether it has changed; when it has not, the answer
    is a few bytes ("not modified") instead of the whole page again. Signed-in pages are never kept by anything
    in between (a proxy or CDN), only by the person's own browser."""
    return FileResponse(WEB / name, headers={"Cache-Control": ("public" if shared else "private") + ", no-cache"})


_LANDING: dict = {}


@app.get("/")
def landing():
    f = WEB / "landing.html"
    m = f.stat().st_mtime
    if _LANDING.get("m") != m:
        html = f.read_text(encoding="utf-8").replace("{{SITE}}", config.PUBLIC_URL)
        _LANDING.update(m=m, html=html, etag='"' + hashlib.md5(html.encode()).hexdigest() + '"')
    # fresh for five minutes; after that a CDN or browser may show its copy while it quietly fetches the new one
    return HTMLResponse(_LANDING["html"], headers={"Cache-Control": "public, max-age=300, stale-while-revalidate=86400",
                                                   "ETag": _LANDING["etag"]})


@app.get("/robots.txt")
def robots():
    return Response("User-agent: *\nAllow: /\nDisallow: /app\nDisallow: /api/\nDisallow: /auth/\nDisallow: /reset\nDisallow: /media/\n"
                    f"\nSitemap: {config.PUBLIC_URL}/sitemap.xml\n", media_type="text/plain",
                    headers={"Cache-Control": "public, max-age=86400"})


@app.get("/sitemap.xml")
def sitemap():
    day = time.strftime("%Y-%m-%d")
    pages = [("/", "1.0", "weekly"), ("/signup", "0.8", "monthly"), ("/login", "0.4", "monthly"), ("/terms", "0.3", "yearly"),
             ("/privacy", "0.3", "yearly"), ("/acceptable-use", "0.2", "yearly")]
    body = "".join(f"<url><loc>{config.PUBLIC_URL}{u}</loc><lastmod>{day}</lastmod><changefreq>{c}</changefreq>"
                   f"<priority>{p}</priority></url>" for u, p, c in pages)
    return Response('<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                    + body + "</urlset>", media_type="application/xml", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/login")
@app.get("/signup")
def auth_page():
    return _page("auth.html", shared=True)


@app.get("/reset")
def reset_page():
    return _page("reset.html", shared=True)


LEGAL = {
    "privacy": ("Privacy Policy", "How narezalka collects, uses and protects your data, including Google user data, cookies and your privacy rights."),
    "terms": ("Terms of Service", "The terms for using narezalka, the AI clipping tool for streams and videos: accounts, availability and liability."),
    "acceptable-use": ("Acceptable Use Policy", "What you may and may not do with narezalka, the AI stream clipping tool."),
}


@app.get("/privacy")
@app.get("/terms")
@app.get("/acceptable-use")
def legal_page(request: Request):
    """Public, so Google's app review (and anyone) can read them. Business name, law and contact come from settings."""
    import html as _h
    page = request.url.path.strip("/")
    title, desc = LEGAL[page]
    contact = config.CONTACT_EMAIL
    who = (f'<a href="mailto:{_h.escape(contact)}">{_h.escape(contact)}</a>' if contact
           else "the contact details on our website")
    name = _h.escape(config.LEGAL_NAME or "narezalka")
    law = (f"the laws of {_h.escape(config.LEGAL_COUNTRY)}" if config.LEGAL_COUNTRY
           else "the laws of the country where narezalka's operator is established")
    out = (_LEGAL_HTML or (WEB / "legal.html").read_text(encoding="utf-8"))
    for k, v in {"{{CONTACT}}": who, "{{PAGE}}": page, "{{PAGE_PATH}}": page, "{{SITE}}": _h.escape(config.PUBLIC_URL),
                 "{{NAME}}": name, "{{LAW}}": law, "{{TITLE}}": title, "{{DESC}}": desc}.items():
        out = out.replace(k, v)
    return HTMLResponse(out, headers={"Cache-Control": "public, max-age=3600"})


_LEGAL_HTML = ""


@app.get("/app")
@app.get("/app/{rest:path}")
def app_page(rest: str = ""):
    """Every app address (/app/videos, /app/creators/<id>/setup ...) is the same page; it shows the right view."""
    return _page("index.html")


@app.get("/admin")
@app.get("/admin/{rest:path}")
def admin_page(request: Request, rest: str = ""):
    _admin(request)
    return _page("admin.html")


@app.get("/healthz")
def healthz():
    with db.engine.connect() as c:
        c.execute(sa.text("select 1"))
    return {"ok": True}


@app.get("/brand/{name}")
def brand(name: str):
    if not re.fullmatch(r"[\w\-]+\.(svg|png|ico|webp|jpg|mp4)", name) or not (WEB / "brand" / name).is_file():
        raise HTTPException(404)
    return FileResponse(WEB / "brand" / name, headers={"Cache-Control": "public, max-age=604800, stale-while-revalidate=86400"})


@app.get("/assets/{name}")
def asset(name: str):
    if not re.fullmatch(r"[\w\-]+\.(js|css)", name) or not (WEB / name).is_file():
        raise HTTPException(404)
    kind = "text/css" if name.endswith(".css") else "text/javascript"
    return FileResponse(WEB / name, media_type=kind, headers={"Cache-Control": "public, max-age=86400, stale-while-revalidate=604800"})


@app.get("/favicon.ico")
def favicon():
    return RedirectResponse("/brand/favicon.svg", 308)


# ================================================================ sign up, sign in, sign out
@app.get("/api/public")
def public_config():
    from . import mailer
    return {"google": auth.google_ready(), "mail": mailer.ready(), "verify_email": config.VERIFY_EMAIL}


def _signed_in(request: Request, user, first: bool, redirect=None):
    token = auth.start_session(user.id, _ip(request), request.headers.get("user-agent", ""))
    resp = RedirectResponse(redirect, 303) if redirect else JSONResponse({"user": auth.public(user)})
    resp.set_cookie(**auth.cookie_args(token))
    return resp


@app.post("/api/auth/signup")
def signup(request: Request, body: dict = Body(...)):
    try:
        auth.throttle("signup:" + _ip(request), 8, 3600)
        user, first = auth.signup(str(body.get("email", "")), str(body.get("password", "")), str(body.get("name", "")))
    except auth.AuthError as e:
        raise HTTPException(400, str(e))
    if not auth.is_verified(user.id):
        auth.send_verify(user)
    return _signed_in(request, user, first)


@app.post("/api/auth/resend-verification")
def resend_verification(request: Request):
    u = _me(request)
    if not u:
        raise HTTPException(401, "Войдите в аккаунт.")
    if auth.is_verified(u.id):
        return {"verified": True}
    try:
        auth.throttle("verify:" + u.id, 3, 900)
    except auth.AuthError:
        raise HTTPException(429, "Мы уже отправили несколько писем. Проверьте спам или попробуйте через 15 минут.")
    from . import mailer
    return {"sent": auth.send_verify(u), "mail_ready": mailer.ready()}


@app.get("/auth/verify")
def verify_email(request: Request, t: str = ""):
    try:
        auth.verify_link(t)
    except auth.AuthError as e:
        return RedirectResponse("/app?verify_error=" + quote(str(e)), status_code=303)
    return RedirectResponse("/app?verified=1", status_code=303)


@app.post("/api/auth/forgot")
def forgot_password(request: Request, body: dict = Body(...)):
    email = str(body.get("email", "")).strip().lower()
    try:
        auth.throttle("forgot-ip:" + _ip(request), 10, 3600)
        auth.throttle("forgot:" + email, 3, 3600)
    except auth.AuthError as e:
        raise HTTPException(429, str(e))
    auth.forgot(email)
    return {"ok": True}   # the same answer whether or not the account exists


@app.post("/api/auth/reset")
def reset_password(request: Request, body: dict = Body(...)):
    try:
        auth.throttle("reset-ip:" + _ip(request), 20, 3600)
        user = auth.reset_password(str(body.get("token", "")), str(body.get("password", "")))
    except auth.AuthError as e:
        raise HTTPException(400, str(e))
    return _signed_in(request, user, False)


@app.post("/api/auth/login")
def login(request: Request, body: dict = Body(...)):
    email = str(body.get("email", ""))
    try:
        auth.throttle("login-ip:" + _ip(request), 30, 600)
        auth.throttle(f"login:{email.strip().lower()[:254]}:{_ip(request)}", 8, 600)
        auth.throttle("login:" + email.strip().lower()[:254], 60, 600)
        user = auth.login(email, str(body.get("password", "")))
    except auth.AuthError as e:
        raise HTTPException(400, str(e))
    return _signed_in(request, user, False)


@app.post("/api/auth/logout")
def logout(request: Request):
    auth.end_session(request.cookies.get(auth.COOKIE, ""))
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(auth.COOKIE, path="/")
    return resp


@app.get("/api/auth/me")
def me(request: Request):
    return {"user": auth.public(_me(request)) if _me(request) else None}


@app.post("/api/auth/password")
def change_password(request: Request, body: dict = Body(...)):
    if not _me(request):
        raise HTTPException(401, "Войдите в аккаунт.")
    try:
        auth.throttle("pw:" + _me(request).id, 6, 600)
        auth.change_password(_me(request).id, str(body.get("current", "")), str(body.get("new", "")),
                             keep_token=request.cookies.get(auth.COOKIE, ""))
    except auth.AuthError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.get("/auth/google/start")
def google_start(next: str = "/app"):
    if not auth.google_ready():
        raise HTTPException(404)
    url, state = auth.google_url(next)
    resp = RedirectResponse(url)
    # the sign-in can only be finished by the browser that started it
    resp.set_cookie("g_state", state, max_age=900, httponly=True, samesite="lax", secure=config.HTTPS, path="/auth/google")
    return resp


@app.get("/auth/google/callback")
def google_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    if error or not code or not state or not hmac.compare_digest(request.cookies.get("g_state", ""), state):
        return RedirectResponse("/login?error=google", 303)
    try:
        auth.throttle("google:" + _ip(request), 30, 600)
        user, first, nxt = auth.google_finish(code, state)
    except auth.AuthError:
        return RedirectResponse("/login?error=google", 303)
    return _signed_in(request, user, first, redirect=nxt)


# ================================================================ app status
def _model_state() -> dict:
    """The speech model downloads by itself on a fresh install; the page shows how far it has got."""
    try:
        from . import fetch_model
        return {"ready": fetch_model.ready(), "doing": bool(fetch_model.state["doing"]),
                "percent": int(fetch_model.state["percent"]), "error": fetch_model.state["error"]}
    except Exception:  # noqa: BLE001 - a broken model must never break the page
        return {"ready": True, "doing": False, "percent": 0, "error": ""}


@app.get("/api/status")
def status(request: Request):
    from . import notices
    from . import updates
    me_ = _me(request)
    return {"user": auth.public(me_), "update": updates.latest() if me_.is_admin else None, "accounts": config.ACCOUNTS, "disk_full": load.disk_full(), "no_ffmpeg": bool(_tools.missing()), "links": {"repo": config.REPO_URL, "follow": config.FOLLOW_URL}, "ai": usage.brief(), "unread": notices.unread(),
            "tour": not accounts.settings()["tour_done"],
            "youtube": accounts.youtube_ready(), "connect": {p: accounts.can_connect(p) for p in accounts.PLATFORM_NAMES}, "max_upload_mb": config.MAX_UPLOAD_MB, "upload_part_mb": config.UPLOAD_PART_MB, "max_batch": config.MAX_ACTIVE_JOBS_PER_USER,
            "max_bait_mb": config.MAX_BAIT_MB, "max_bait_sec": config.MAX_BAIT_SEC, "max_baits": config.MAX_BAITS,
            "max_overlay_mb": config.OVERLAY_MAX_MB, "model": _model_state(),
            "download_dir": config.DOWNLOAD_DIR if not config.ACCOUNTS else "",
            "styles": {k: v["label"] for k, v in render.STYLES.items()}, "layouts": render.LAYOUTS}


# ================================================================ bait library
@app.get("/api/baits")
def list_baits():
    return {"baits": baits.list_baits()}


@app.post("/api/baits")
def upload_bait(file: UploadFile = File(...)):
    _need_verified()
    _quota()
    _throttle("bait:" + ctx.uid(), 100, 600)
    name = re.sub(r"[^\w.\- ]", "_", Path(file.filename or "bait.mp4").name)[:120]
    ext = Path(name).suffix.lower()
    if ext not in VIDEO_TYPES:
        raise HTTPException(400, "Загрузите видеофайл (mp4, mov, mkv или webm).")
    updir = config.TMP_DIR / "uploads"
    updir.mkdir(exist_ok=True)
    tmp = updir / f"{os.urandom(8).hex()}{ext}"
    limit, size = config.MAX_BAIT_MB * 1024 * 1024, 0
    try:
        with tmp.open("wb") as f:
            while chunk := file.file.read(4 * 1024 * 1024):
                size += len(chunk)
                if size > limit:
                    raise HTTPException(413, f"Файл слишком большой. Предел — {config.MAX_BAIT_MB} МБ.")
                f.write(chunk)
        try:
            added = baits.add(tmp, name)
        except ValueError as e:
            raise HTTPException(400, str(e))
        except RuntimeError as e:
            raise HTTPException(400, safe.friendly(e, 250))
        except OSError:
            raise HTTPException(507, "Не хватило места, чтобы сохранить видео. Удалите что-нибудь и попробуйте снова.")
    finally:
        tmp.unlink(missing_ok=True)
    _disk.pop(ctx.uid(), None)
    return added


@app.delete("/api/baits/{bid}")
def delete_bait(bid: str):
    try:
        baits.delete(bid)
    except FileNotFoundError:
        raise HTTPException(404, "Видео не найдено")
    return {"ok": True}


@app.get("/api/baits/{bid}/thumb")
def bait_thumb(bid: str):
    try:
        f = baits.thumb_path(bid)
    except FileNotFoundError:
        raise HTTPException(404, "Видео не найдено")
    return FileResponse(f, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=300"})


# ================================================================ videos
def _job_or_404(jid: str):
    job = jobs.get(jid) if re.fullmatch(r"[\w\-]{8,60}", jid) else None
    if not job:
        raise HTTPException(404, "Видео не найдено")
    return job


def _job_slots():
    from . import tools
    if tools.missing():
        raise HTTPException(503, tools.HELP)
    if jobs.busy_count() >= config.MAX_ACTIVE_JOBS_PER_USER:
        raise HTTPException(429, f"У вас уже {config.MAX_ACTIVE_JOBS_PER_USER} видео в работе. Дождитесь окончания одного.")


_create_lock = threading.Lock()      # "do I have a free slot?" and "take it" happen together, so bursts cannot slip past the limit
_lookups = threading.BoundedSemaphore(8)   # link and channel previews running at once, whole server
_disk: dict = {}


def _quota():
    """Each account has a fixed amount of disk space. Measured at most once a minute."""
    if load.disk_full():
        from . import storage
        raise HTTPException(507, storage.full_message())
    uid = ctx.uid()
    got = _disk.get(uid)
    if not got or time.time() - got[0] > 60:
        total = 0
        for root, _dirs, files in os.walk(config.user_dir(uid)):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                except OSError:
                    pass
        got = _disk[uid] = (time.time(), total)
    if got[1] > config.MAX_USER_GB * 1e9:
        raise HTTPException(507, "Хранилище заполнено. Удалите старые видео, чтобы освободить место.")


def _throttle(key, limit, window, msg="Too many requests at once. Wait a moment."):
    try:
        auth.throttle(key, limit, window)
    except auth.AuthError:
        raise HTTPException(429, msg)


def _lookup(fn, *a):
    """Run a preview lookup, unless the server is already doing as many as it should."""
    if not _lookups.acquire(blocking=False):
        raise HTTPException(429, "Сейчас многие что-то ищут. Попробуйте через несколько секунд.")
    try:
        return fn(*a)
    finally:
        _lookups.release()


def _creator_rows():
    out = []
    for c in creators.all_creators():
        if profiles.needs_refresh(c):
            profiles.refresh(c["id"])
        s = live.active_for(c["id"])
        out.append({**c, "live_job": s.job["id"] if s else None, "log": creators.read_log(c["id"], 30)})
    return out


def _sync_token() -> str:
    return f"{BOOT}.{ctx.version()}.{jobs.queue_epoch() if jobs.busy_count() else 0}"


def _sync_unchanged(v: str):
    """{"v": token} if the page is up to date and this user's creators are already in memory, else None."""
    mine = creators._mem.get(ctx.uid())
    if mine is None or not v or v != _sync_token():
        return None
    for c in list(mine.values()):                      # still keep live status fresh while the page is open
        if profiles.needs_refresh(c):
            profiles.refresh(c["id"])
    return {"v": v}


@app.get("/api/sync")
def sync(v: str = ""):
    """What the page asks every couple of seconds. It sends the token it got last time; when nothing of this
    user's has changed, the answer is just that token: no files read, nothing built."""
    token = _sync_token()
    if v == token:
        return _sync_unchanged(v) or {"v": token}
    from . import notices
    return {"v": token, "jobs": [jobs.public(j) for j in jobs.list_jobs()], "creators": _creator_rows(),
            "accounts": accounts.list_accounts(), "ai": usage.brief(), "unread": notices.unread()}


@app.get("/api/jobs")
def list_jobs():
    return [jobs.public(j) for j in jobs.list_jobs()]


@app.get("/api/jobs/{jid}")
def get_job(jid: str):
    return jobs.public(_job_or_404(jid))


@app.get("/api/jobs/{jid}/source")
def job_source(jid: str, clip: str = "", original: bool = False):
    """The original (or the clip's own piece) for the editor's preview. Only its owner can read it."""
    job = _job_or_404(jid)
    if clip:
        c = next((c for c in job.get("clips", []) if c["id"] == clip), None)
        if c and c.get("src") and Path(c["src"]).is_file():
            return FileResponse(c["src"], headers={"Cache-Control": "private, max-age=60"})
    path = job.get("source_original") if original else job.get("source_path")
    if not path or not Path(path).is_file():
        path = job.get("source_path")           # no untouched original (an older video): the working copy will do
    if not path or not Path(path).is_file():
        raise HTTPException(404, "Оригинальное видео больше не здесь. Измените один из его клипов.")
    return FileResponse(path, headers={"Cache-Control": "private, max-age=60"})


@app.post("/api/jobs/{jid}/reclip")
def reclip(jid: str, body: dict = Body(...)):
    """Edit this video's original and start a new clipping run from that edited version. The old video stays."""
    job = _job_or_404(jid)
    _video_writable(job)
    src = job.get("source_original") or job.get("source_path")
    if not src or not Path(src).is_file():
        raise HTTPException(404, "Оригинальное видео больше не здесь, поэтому его нельзя изменить.")
    _need_verified()
    _quota()
    _throttle("reclip:" + ctx.uid(), 20, 600, "That's a lot of edits in a short time. Wait a few minutes.")
    try:
        edit = jobs.clean_edit(body.get("edit") or {})
    except (ValueError, TypeError) as e:
        raise HTTPException(400, str(e))
    if not edit:
        raise HTTPException(400, "В редакторе ничего не изменено.")
    name = Path(src).name or "video.mp4"
    with _create_lock:
        _job_slots()
        new = jobs.create({"type": "file", "path": "", "name": name}, job.get("options") or {},
                          enqueue=False, creator=job.get("creator"), edit=edit)
        try:
            ext = Path(src).suffix or ".mp4"
            dest = Path(new["dir"]) / ("source" + ext)
            shutil.copyfile(src, dest)
        except OSError:
            jobs.delete(new["id"])
            raise HTTPException(507, "Не хватило места, чтобы подготовить изменённое видео. Удалите старые видео.")
    new["source"]["path"] = str(dest)
    new["source_path"] = str(dest)
    new["title"] = (job.get("title") or name) + " (edited)"
    new["uploader"] = job.get("uploader") or ""
    jobs.save(new)
    jobs.enqueue(new)
    return jobs.public(new)


@app.get("/api/preview")
def link_preview(request: Request, url: str = ""):
    url = url.strip()[:500]
    if not media.site_allowed(url):
        raise HTTPException(400, "Вставьте полную ссылку на видео YouTube, Twitch или Kick.")
    try:
        auth.throttle(f"preview:{_me(request).id}", 12, 60)
    except auth.AuthError:
        raise HTTPException(429, "Слишком много ссылок сразу. Подождите немного.")
    try:
        return _lookup(media.preview, url)
    except media.YouTubeBlocked as e:
        raise HTTPException(503, str(e))
    except ValueError as e:
        raise HTTPException(422, str(e))
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(422, "Не удалось открыть видео. Проверьте, что ссылка публичная и полная.")


@app.post("/api/jobs")
def create_from_link(body: dict = Body(...)):
    _need_verified()
    _quota()
    _throttle("newjob:" + ctx.uid(), 30, 600)
    url = str(body.get("url", "")).strip()[:500]
    if not media.site_allowed(url):
        raise HTTPException(400, "Вставьте полную ссылку на видео YouTube, Twitch или Kick.")
    try:
        media.check_youtube(url)          # YouTube is refusing us right now: say so, rather than queue a job that fails
    except media.YouTubeBlocked as e:
        raise HTTPException(503, str(e))
    creator = str(body.get("creator") or "") or None
    if creator and not creators.get(creator):
        raise HTTPException(404, "Автор не найден")
    insert = str(body.get("insert") or "")[:40]
    if insert:
        _insertion_get(insert)
    try:
        with _create_lock:
            _job_slots()
            job = jobs.create({"type": "url", "url": url, "name": url}, body.get("options") or {}, enqueue=False, creator=creator)
    except (ValueError, TypeError) as e:
        raise HTTPException(400, str(e) if isinstance(e, ValueError) else "Эти параметры недопустимы.")
    try:
        _attach_insertion(job, insert)
    except HTTPException:
        jobs.delete(job["id"])
        raise
    _attach_overlay(job, body.get("options") or {})
    seen = media._PREVIEWS.get(url)  # already looked up while the user was typing: show it straight away
    if seen:
        job.update(title=seen["title"], uploader=seen["uploader"], duration=seen["duration"])
        if media.save_thumb(jobs.job_dir(job["id"]), url=url):
            job["thumb"] = True
        jobs.save(job)
    jobs.enqueue(job)
    return jobs.public(job)


@app.post("/api/upload")
def create_from_file(file: UploadFile = File(...), options: str = Form("{}"), creator: str = Form(""),
                     insert: str = Form(""), edit: str = Form("")):
    _need_verified()
    _job_slots()
    name = re.sub(r"[^\w.\- ]", "_", Path(file.filename or "video.mp4").name)[:120]
    ext = Path(name).suffix.lower()
    if ext not in VIDEO_TYPES:
        raise HTTPException(400, "Загрузите видеофайл (mp4, mov, mkv или webm).")
    if creator and not creators.get(creator):
        raise HTTPException(404, "Автор не найден")
    insert = (insert or "")[:40]
    if insert:
        _insertion_get(insert)
    try:
        opts = json.loads(options)
        opts = opts if isinstance(opts, dict) else {}
    except ValueError:
        opts = {}
    try:
        edit_opts = json.loads(edit) if edit else {}
        edit_opts = jobs.clean_edit(edit_opts) if edit_opts else {}
    except (ValueError, TypeError):
        raise HTTPException(400, "Эти настройки редактора недопустимы.")
    updir = config.TMP_DIR / "uploads"
    updir.mkdir(exist_ok=True)
    tmp = updir / f"{os.urandom(8).hex()}{ext}"
    limit, size = config.MAX_UPLOAD_MB * 1024 * 1024, 0
    try:
        with tmp.open("wb") as f:
            while chunk := file.file.read(4 * 1024 * 1024):
                size += len(chunk)
                if size > limit:
                    raise HTTPException(413, f"Файл слишком большой. Предел — {config.MAX_UPLOAD_MB} МБ.")
                f.write(chunk)
        try:
            with _create_lock:
                _job_slots()
                job = jobs.create({"type": "file", "path": str(tmp), "name": name}, opts, enqueue=False,
                                  creator=creator or None, edit=edit_opts)
        except (ValueError, TypeError):
            raise HTTPException(400, "Эти параметры недопустимы.")
        _disk.pop(ctx.uid(), None)
        dest = jobs.job_dir(job["id"]) / ("source" + ext)
        shutil.move(str(tmp), dest)
    finally:
        tmp.unlink(missing_ok=True)
    job["source"]["path"] = str(dest)
    job["source_path"] = str(dest)
    try:
        _attach_insertion(job, insert)
    except HTTPException:
        jobs.delete(job["id"])
        raise
    _attach_overlay(job, opts)
    jobs.enqueue(job)
    return jobs.public(job)


# ---------------------------------------------------------------- big files, sent in pieces
# The page cuts a large file into pieces, sends each one, and asks for them to be joined. Each piece is small enough
# for anything standing in front of the app. Nothing is trusted from the page: the sizes are fixed when the upload
# starts, every piece must be exactly its size, and only the account that started an upload can add to it.
_UP_ID = re.compile(r"[0-9a-f]{24}")
_up_lock = threading.Lock()


def _up_root() -> Path:
    d = config.TMP_DIR / "uploads"
    d.mkdir(parents=True, exist_ok=True)
    return d


UP_IDLE_SEC = 15 * 60     # an upload of your own that hasn't moved for this long was left behind (tab closed, page reloaded)


def _up_active(d: Path) -> float:
    """When this upload last moved: its folder, or any piece in it (a piece being sent grows as it arrives)."""
    newest = d.stat().st_mtime
    for f in d.iterdir():
        try:
            newest = max(newest, f.stat().st_mtime)
        except OSError:
            pass
    return newest


def _up_sweep():
    """Forget uploads that were started and never finished: anyone's after six hours, and the asker's own once
    they have stood still for UP_IDLE_SEC. An upload cut short by closing the tab or reloading the page never
    says it stopped, and it must not keep counting against the limit of uploads at once."""
    me = ctx.uid()
    for d in _up_root().glob("up-*"):
        try:
            if not d.is_dir():
                continue
            idle = time.time() - _up_active(d)
            if idle > 6 * 3600:
                shutil.rmtree(d, ignore_errors=True)
            elif idle > UP_IDLE_SEC and json.loads((d / "meta.json").read_text(encoding="utf-8")).get("user") == me:
                shutil.rmtree(d, ignore_errors=True)
        except (OSError, ValueError):
            pass


def _up_get(upid: str) -> dict:
    """The upload, only if it belongs to whoever is asking."""
    if not _UP_ID.fullmatch(upid or ""):
        raise HTTPException(404, "Загрузка не найдена")
    try:
        meta = json.loads((_up_root() / f"up-{upid}" / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise HTTPException(404, "Загрузка устарела. Начните заново.")
    if meta.get("user") != ctx.uid():
        raise HTTPException(404, "Загрузка не найдена")
    return meta


@app.post("/api/upload/start")
def upload_start(body: dict = Body(...)):
    _need_verified()
    _job_slots()
    _quota()
    _throttle("upstart:" + ctx.uid(), 30, 600)
    name = re.sub(r"[^\w.\- ]", "_", Path(str(body.get("name") or "video.mp4")).name)[:120]
    ext = Path(name).suffix.lower()
    if ext not in VIDEO_TYPES:
        raise HTTPException(400, "Загрузите видеофайл (mp4, mov, mkv или webm).")
    size = body.get("size")
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        raise HTTPException(400, "Неверный размер файла.")
    if size > config.MAX_UPLOAD_MB * 1024 * 1024:
        raise HTTPException(413, f"Файл слишком большой. Предел — {config.MAX_UPLOAD_MB} МБ.")
    if _disk.get(ctx.uid(), (0, 0))[1] + size > config.MAX_USER_GB * 1e9:
        raise HTTPException(507, "В хранилище не хватает места для файла. Удалите старые видео.")
    creator = str(body.get("creator") or "")
    if creator and not creators.get(creator):
        raise HTTPException(404, "Автор не найден")
    insert = str(body.get("insert") or "")[:40]
    if insert:
        _insertion_get(insert)
    opts = body.get("options") if isinstance(body.get("options"), dict) else {}
    try:
        jobs.clean_options(opts)                 # refused now rather than after the whole file has been sent
        edit = jobs.clean_edit(body.get("edit") or {}) if body.get("edit") else {}
    except (ValueError, TypeError):
        raise HTTPException(400, "Эти параметры недопустимы.")
    _up_sweep()
    mine = 0
    for d in _up_root().glob("up-*"):
        try:
            mine += json.loads((d / "meta.json").read_text(encoding="utf-8")).get("user") == ctx.uid()
        except (OSError, ValueError):
            pass
    if mine >= config.MAX_ACTIVE_JOBS_PER_USER:
        raise HTTPException(429, f"У вас уже {mine} загрузок в работе. Дайте одной закончиться.")
    part = config.UPLOAD_PART_MB * 1024 * 1024
    upid = os.urandom(12).hex()
    d = _up_root() / f"up-{upid}"
    d.mkdir()
    meta = {"user": ctx.uid(), "name": name, "ext": ext, "size": size, "part": part, "parts": -(-size // part),
            "options": opts, "creator": creator, "insert": insert, "edit": edit, "t": time.time()}
    (d / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    return {"id": upid, "part": part, "parts": meta["parts"]}


@app.put("/api/upload/{upid}/{n}")
async def upload_part(request: Request, upid: str, n: int):
    meta = await run_in_threadpool(_up_get, upid)
    if not 0 <= n < meta["parts"]:
        raise HTTPException(400, "Часть не найдена.")
    want = meta["part"] if n < meta["parts"] - 1 else meta["size"] - meta["part"] * (meta["parts"] - 1)
    d = _up_root() / f"up-{upid}"
    tmp = d / f"{n:05d}.{os.urandom(4).hex()}.tmp"
    got = 0
    try:
        with tmp.open("wb") as f:
            async for chunk in request.stream():
                got += len(chunk)
                if got > want:
                    raise HTTPException(400, "У части неверный размер.")
                await run_in_threadpool(f.write, chunk)
        if got != want:
            raise HTTPException(400, "У части неверный размер.")
        tmp.replace(d / f"{n:05d}.part")           # sending a piece again simply replaces it
    finally:
        tmp.unlink(missing_ok=True)
    return {"ok": True, "n": n}


@app.post("/api/upload/{upid}/finish")
def upload_finish(upid: str):
    meta = _up_get(upid)
    _need_verified()
    d = _up_root() / f"up-{upid}"
    with _up_lock:                                    # two "finish" calls for one upload make one video, not two
        if not (d / "meta.json").is_file():
            raise HTTPException(404, "Загрузка устарела. Начните заново.")
        parts = [d / f"{i:05d}.part" for i in range(meta["parts"])]
        missing = [i for i, p in enumerate(parts) if not p.is_file()]
        if missing:
            raise HTTPException(409, f"Часть {missing[0] + 1} из {meta['parts']} ещё не пришла.")
        if sum(p.stat().st_size for p in parts) != meta["size"]:
            raise HTTPException(400, "Части не складываются в целый файл.")
        try:
            with _create_lock:
                _job_slots()
                job = jobs.create({"type": "file", "path": "", "name": meta["name"]}, meta["options"], enqueue=False,
                                  creator=meta["creator"] or None, edit=meta.get("edit") or {})
        except (ValueError, TypeError):
            raise HTTPException(400, "Эти параметры недопустимы.")
        dest = jobs.job_dir(job["id"]) / ("source" + meta["ext"])
        try:
            with dest.open("wb") as out:
                for p in parts:
                    with p.open("rb") as src:
                        shutil.copyfileobj(src, out, 4 * 1024 * 1024)
        except OSError:
            jobs.delete(job["id"])
            raise HTTPException(507, "Не хватило места, чтобы сохранить файл. Удалите старые видео и попробуйте снова.")
        shutil.rmtree(d, ignore_errors=True)
    _disk.pop(ctx.uid(), None)
    job["source"]["path"] = str(dest)
    job["source_path"] = str(dest)
    try:
        _attach_insertion(job, str(meta.get("insert") or ""))
    except HTTPException:
        jobs.delete(job["id"])
        raise
    _attach_overlay(job, meta.get("options") or {})
    jobs.enqueue(job)
    return jobs.public(job)


@app.delete("/api/upload/{upid}")
def upload_cancel(upid: str):
    _up_get(upid)
    shutil.rmtree(_up_root() / f"up-{upid}", ignore_errors=True)
    return {"ok": True}


# ---------------------------------------------------------------- a banner chosen before the video is made
_OVERLAY_ID = re.compile(r"[0-9a-f]{16}")
OVERLAY_TYPES = {".gif", ".png", ".webp", ".jpg", ".jpeg"}


def _overlay_dir() -> Path:
    d = config.user_dir(ctx.uid()) / "overlays"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _overlay_file(oid: str):
    if not _OVERLAY_ID.fullmatch(oid or ""):
        return None
    try:
        for p in _overlay_dir().glob(oid + ".*"):
            if p.suffix.lower() in OVERLAY_TYPES and p.is_file():
                return p
    except OSError:
        pass
    return None


def _overlay_sweep():
    """Banners are only needed while a batch is being made; a day is plenty and keeps the folder small."""
    try:
        cutoff = time.time() - 24 * 3600
        for p in _overlay_dir().iterdir():
            try:
                if p.is_file() and p.stat().st_mtime < cutoff:
                    p.unlink(missing_ok=True)
            except OSError:
                pass
    except OSError:
        pass


def _attach_overlay(job, options) -> bool:
    """Copy the banner chosen while making the video into its folder. A broken banner never stops the clips."""
    spec = (options or {}).get("overlay") if isinstance(options, dict) else None
    if not isinstance(spec, dict):
        return False
    src = _overlay_file(str(spec.get("id") or ""))
    if not src:
        return False
    target = Path(job["dir"]) / ("overlay" + src.suffix.lower())
    try:
        shutil.copyfile(src, target)
        jobs.set_overlay(job, {"x": spec.get("x", .66), "y": spec.get("y", .06),
                               "w": spec.get("w", .3), "h": spec.get("h", .16)},
                         file=target.name, name=str(spec.get("name") or src.name)[:120])
        return True
    except (OSError, ValueError):
        target.unlink(missing_ok=True)
        return False


@app.post("/api/overlays")
async def upload_overlay(file: UploadFile = File(...)):
    """Keep a banner for the videos made right after this upload (one banner can go on a whole batch)."""
    _need_verified()
    _throttle("ovup:" + ctx.uid(), 60, 600)
    ext = Path(file.filename or "").suffix.lower()
    if ext not in OVERLAY_TYPES:
        raise HTTPException(400, "Баннер должен быть GIF, PNG, WebP или JPG.")
    limit = config.OVERLAY_MAX_MB * 1024 * 1024
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(413, f"Баннер слишком большой. Максимум {config.OVERLAY_MAX_MB} МБ.")
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as im:
            im.verify()
    except Exception:  # noqa: BLE001
        raise HTTPException(400, "Не удалось прочитать баннер. Попробуйте GIF, PNG, WebP или JPG.")
    oid = os.urandom(8).hex()
    try:
        _overlay_sweep()
        (_overlay_dir() / f"{oid}{ext}").write_bytes(data)
    except OSError:
        raise HTTPException(507, "Не хватает места, чтобы сохранить баннер.")
    return {"id": oid, "name": Path(file.filename or "banner").name[:120], "ext": ext}


# ================================================================ picture and insert over the clips
def _video_writable(job):
    if job["status"] in ("queued", "running", "live") or any(
            c.get("status") in ("queued", "rendering") for c in job["clips"]):
        raise HTTPException(409, "Видео ещё создаётся. Попробуйте, когда закончится.")


@app.post("/api/jobs/{jid}/overlay")
async def add_overlay(jid: str, file: UploadFile = File(...), x: float = Form(0.66), y: float = Form(0.06),
                      w: float = Form(0.30), h: float = Form(0.16)):
    """A picture laid over every clip of this video, wherever the rectangle is on the frame."""
    job = _job_or_404(jid)
    _video_writable(job)
    _throttle("overlay:" + ctx.uid(), 30, 600)
    try:
        rect = jobs.clean_overlay({"x": x, "y": y, "w": w, "h": h})
    except ValueError as e:
        raise HTTPException(400, str(e))
    ext = Path(file.filename or "").suffix.lower().lstrip(".")
    if ext not in ("gif", "png", "webp", "jpg", "jpeg"):
        raise HTTPException(400, "Выберите анимированный GIF, PNG или WebP.")
    limit = config.OVERLAY_MAX_MB * 1024 * 1024
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(413, f"Картинка слишком большая. Предел — {config.OVERLAY_MAX_MB} МБ.")
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as im:
            im.verify()
    except Exception:  # noqa: BLE001
        raise HTTPException(400, "narezalka не может прочитать эту картинку. Попробуйте GIF, PNG или WebP.")
    d = Path(job["dir"])
    target, tmp = d / f"overlay.{ext}", d / f"overlay.{ext}.tmp"
    try:
        tmp.write_bytes(data)
        tmp.replace(target)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise HTTPException(507, "Сейчас не хватает места, чтобы сохранить картинку.")
    old = (job.get("overlay") or {}).get("file")
    if old and old != target.name:
        (d / old).unlink(missing_ok=True)
    try:
        jobs.set_overlay(job, rect, file=target.name, name=Path(file.filename or "GIF").name)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return jobs.public(job)


@app.put("/api/jobs/{jid}/overlay")
def move_overlay(jid: str, body: dict = Body(...)):
    job = _job_or_404(jid)
    _video_writable(job)
    _throttle("overlay:" + ctx.uid(), 30, 600, "That's a lot of GIF changes in a short time. Wait a minute.")
    if not (job.get("overlay") or {}).get("file"):
        raise HTTPException(404, "Сначала добавьте картинку.")
    try:
        jobs.set_overlay(job, body)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return jobs.public(job)


@app.delete("/api/jobs/{jid}/overlay")
def remove_overlay(jid: str):
    job = _job_or_404(jid)
    _video_writable(job)
    _throttle("overlay:" + ctx.uid(), 30, 600, "That's a lot of GIF changes in a short time. Wait a minute.")
    if not jobs.clear_overlay(job):
        raise HTTPException(404, "У этого видео нет картинки.")
    return jobs.public(job)


@app.put("/api/jobs/{jid}/captions")
def place_captions(jid: str, body: dict = Body(...)):
    """Move and size the captions of every clip of this video."""
    job = _job_or_404(jid)
    _video_writable(job)
    _throttle("captions:" + ctx.uid(), 30, 600, "That's a lot of caption changes in a short time. Wait a minute.")
    try:
        jobs.set_caption_place(job, body)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return jobs.public(job)


@app.post("/api/jobs/{jid}/insertion")
async def add_insertion(jid: str, file: UploadFile = File(...)):
    """A short video played over a frozen, blurred frame once every minute of every clip of this video."""
    job = _job_or_404(jid)
    _video_writable(job)
    _throttle("insertion:" + ctx.uid(), 10, 600, "That's a lot of insert changes in a short time. Wait a minute.")
    ext = Path(file.filename or "").suffix.lower().lstrip(".")
    if ext not in ("mp4", "mov", "webm", "mkv", "m4v"):
        raise HTTPException(400, "Выберите видеофайл (MP4, MOV, WebM или MKV).")
    limit = config.INSERT_MAX_MB * 1024 * 1024
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(413, f"Видео слишком большое. Предел — {config.INSERT_MAX_MB} МБ.")
    d = Path(job["dir"])
    target, tmp = d / f"insert.{ext}", d / f"insert.{ext}.tmp"
    try:
        tmp.write_bytes(data)
        info = media.probe(tmp, audio=False)
        if float(info.get("duration") or 0) < 0.2:
            raise ValueError("That video is too short to use.")
        tmp.replace(target)
    except ValueError as e:
        tmp.unlink(missing_ok=True)
        raise HTTPException(400, str(e))
    except RuntimeError as e:
        tmp.unlink(missing_ok=True)
        raise HTTPException(400, safe.friendly(e, 300))
    except OSError:
        tmp.unlink(missing_ok=True)
        raise HTTPException(507, "Сейчас не хватает места, чтобы сохранить видео.")
    old = (job.get("insertion") or {}).get("file")
    if old and old != target.name:
        (d / old).unlink(missing_ok=True)
    try:
        jobs.set_insertion(job, target.name, Path(file.filename or "Video").name, info["duration"],
                           info["width"], info["height"], bool(info.get("audio")))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return jobs.public(job)


@app.delete("/api/jobs/{jid}/insertion")
def remove_insertion(jid: str):
    job = _job_or_404(jid)
    _video_writable(job)
    _throttle("insertion:" + ctx.uid(), 10, 600, "That's a lot of insert changes in a short time. Wait a minute.")
    if not jobs.clear_insertion(job):
        raise HTTPException(404, "У этого видео нет вставки.")
    return jobs.public(job)


# ---------------------------------------------------------------- an insert chosen before the video is sent
_INS_ID = re.compile(r"[0-9a-f]{24}")
INSERT_IDLE_SEC = 6 * 3600


def _insert_root() -> Path:
    d = config.TMP_DIR / "insertions"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _insert_sweep():
    cutoff = time.time() - INSERT_IDLE_SEC
    for f in _insert_root().glob("*"):
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
        except OSError:
            pass


def _insertion_get(insert_id: str) -> tuple:
    """The uploaded insert and its details, only if it is still there and belongs to whoever is asking."""
    if not _INS_ID.fullmatch(str(insert_id or "")):
        raise HTTPException(404, "Выберите видео для вставки снова: срок хранения истёк.")
    d = _insert_root()
    try:
        meta = json.loads((d / f"{insert_id}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise HTTPException(404, "Выберите видео для вставки снова: срок хранения истёк.")
    if meta.get("user") != ctx.uid():
        raise HTTPException(404, "Выберите видео для вставки снова: срок хранения истёк.")
    f = d / f"{insert_id}.{meta.get('ext') or 'mp4'}"
    if not f.is_file():
        raise HTTPException(404, "Выберите видео для вставки снова: срок хранения истёк.")
    return f, meta


def _attach_insertion(job, insert_id: str):
    """Put a copy of the chosen insert inside the video's own folder, before the video is worked on."""
    if not insert_id:
        return
    src, meta = _insertion_get(insert_id)
    dest = jobs.job_dir(job["id"]) / f"insert{src.suffix}"
    try:
        shutil.copyfile(src, dest)
    except OSError:
        raise HTTPException(507, "Не хватило места, чтобы сохранить видео для вставки.")
    try:
        jobs.set_insertion(job, dest.name, meta.get("name") or "Video", float(meta.get("duration") or 0),
                           int(meta.get("width") or 0), int(meta.get("height") or 0), bool(meta.get("audio", True)))
    except ValueError as e:
        dest.unlink(missing_ok=True)
        raise HTTPException(400, str(e))


@app.post("/api/insertion")
def upload_insertion(file: UploadFile = File(...)):
    """The short video played over a frozen, blurred frame every minute of each clip."""
    _need_verified()
    _quota()
    _throttle("insertup:" + ctx.uid(), 30, 600)
    ext = Path(file.filename or "").suffix.lower().lstrip(".")
    if ext not in ("mp4", "mov", "webm", "mkv", "m4v"):
        raise HTTPException(400, "Выберите видеофайл (MP4, MOV, WebM или MKV).")
    d = _insert_root()
    _insert_sweep()
    iid = os.urandom(12).hex()
    target, tmp = d / f"{iid}.{ext}", d / f"{iid}.{ext}.tmp"
    limit, size = config.INSERT_MAX_MB * 1024 * 1024, 0
    try:
        with tmp.open("wb") as out:
            while chunk := file.file.read(4 * 1024 * 1024):
                size += len(chunk)
                if size > limit:
                    raise HTTPException(413, f"Видео слишком большое. Предел — {config.INSERT_MAX_MB} МБ.")
                out.write(chunk)
        info = media.probe(tmp, audio=False)
        if float(info.get("duration") or 0) < 0.1:
            raise ValueError("That video is too short to use.")
        tmp.replace(target)
    except HTTPException:
        tmp.unlink(missing_ok=True)
        raise
    except ValueError as e:
        tmp.unlink(missing_ok=True)
        raise HTTPException(400, str(e))
    except RuntimeError as e:
        tmp.unlink(missing_ok=True)
        raise HTTPException(400, safe.friendly(e, 300))
    except OSError:
        tmp.unlink(missing_ok=True)
        raise HTTPException(507, "Сейчас не хватает места, чтобы сохранить видео.")
    meta = {"user": ctx.uid(), "name": Path(file.filename or "Video").name[:120], "ext": ext,
            "duration": round(float(info["duration"]), 3), "width": int(info["width"]), "height": int(info["height"]),
            "audio": bool(info.get("audio")), "t": time.time()}
    (d / f"{iid}.json").write_text(json.dumps(meta), encoding="utf-8")
    return {"id": iid, "name": meta["name"], "duration": meta["duration"], "width": meta["width"],
            "height": meta["height"], "audio": meta["audio"]}


@app.get("/media/{jid}/overlay")
def overlay_file(jid: str):
    job = _job_or_404(jid)
    ov = job.get("overlay") or {}
    f = Path(job["dir"]) / str(ov.get("file") or "")
    if not ov.get("file") or not f.is_file():
        raise HTTPException(404)
    kind = {"gif": "image/gif", "png": "image/png", "webp": "image/webp",
            "jpg": "image/jpeg", "jpeg": "image/jpeg"}.get(f.suffix.lower().lstrip("."), "application/octet-stream")
    return FileResponse(f, media_type=kind, headers={"Cache-Control": "private, max-age=300"})


@app.post("/api/jobs/{jid}/clips/{cid}/render")
def rerender(jid: str, cid: str, body: dict = Body(...)):
    job = _job_or_404(jid)
    clip = next((c for c in job["clips"] if c["id"] == cid), None)
    if not clip:
        raise HTTPException(404, "Клип не найден")
    if job["status"] in ("queued", "running") or clip.get("status") in ("queued", "rendering"):
        raise HTTPException(409, "Клип ещё создаётся. Попробуйте, когда закончится.")
    _throttle("render:" + ctx.uid(), 20, 600, "That's a lot of re-makes in a short time. Wait a few minutes.")
    try:
        jobs.request_render(jid, cid, body)
    except (ValueError, TypeError) as e:
        raise HTTPException(400, str(e))
    return jobs.public(job)


@app.post("/api/jobs/{jid}/cancel")
def cancel_job(jid: str):
    """Stop making this video at once, whatever stage it is at. Clips already made are kept."""
    job = _job_or_404(jid)
    if job["status"] == "live" or jid in live.SESSIONS:
        raise HTTPException(409, "Это запись. Остановите запись.")
    if not jobs.cancel(jid):
        raise HTTPException(400, "Это видео сейчас не создаётся.")
    return jobs.public(job)


@app.delete("/api/jobs/{jid}")
def delete_job(jid: str):
    job = _job_or_404(jid)
    if job["status"] == "live" or jid in live.SESSIONS:
        raise HTTPException(409, "Это запись. Сначала остановите запись.")
    jobs.delete(jid)         # a video still being made is stopped first, and its folder is cleared as it lets go
    return {"ok": True}


def _pairs(v, limit=300) -> list:
    """[[video id, clip id], ...] from the page, checked."""
    out = []
    for x in (v if isinstance(v, list) else [])[:limit]:
        if isinstance(x, (list, tuple)) and len(x) == 2 and all(isinstance(y, str) and re.fullmatch(r"[\w\-]{1,60}", y) for y in x):
            out.append((x[0], x[1]))
    return out


@app.delete("/api/jobs/{jid}/clips/{cid}")
def delete_clip(jid: str, cid: str):
    _job_or_404(jid)
    try:
        if not account.delete_clip(jid, cid):
            raise HTTPException(404, "Клип не найден")
    except account.Busy as e:
        raise HTTPException(409, str(e))
    return {"ok": True}


@app.post("/api/bulk/delete")
def bulk_delete(body: dict = Body(...)):
    _throttle("bulkdel:" + ctx.uid(), 30, 600)
    vids = [x for x in (body.get("videos") if isinstance(body.get("videos"), list) else [])[:300]
            if isinstance(x, str) and re.fullmatch(r"[\w\-]{8,60}", x)]
    return account.delete_many(vids, _pairs(body.get("clips")), cancel=True)


@app.get("/api/clips.zip")
def clips_zip(ids: str = ""):
    """Many clips as one download. `ids` is video.clip pairs separated by commas."""
    _throttle("zip:" + ctx.uid(), 12, 600, "Give it a moment: you just downloaded several groups of clips.")
    pairs = _pairs([p.split(".", 1) for p in ids.split(",") if "." in p][:300])
    try:
        f = account.zip_clips(pairs)
    except ValueError as e:
        raise HTTPException(400, str(e))
    from starlette.background import BackgroundTask
    return FileResponse(f, filename=f"peakcut-clips-{len(pairs)}.zip", media_type="application/zip",
                        headers={"Cache-Control": "private, no-store"}, background=BackgroundTask(lambda: f.unlink(missing_ok=True)))


@app.post("/api/clips/save")
def save_clips(body: dict = Body(...)):
    """Save finished clips into the folder from PEAKCUT_DOWNLOAD_DIR. Only in the local, single-person mode:
    on a server with accounts on, everyone would otherwise write into the same folder."""
    if config.ACCOUNTS:
        raise HTTPException(403, "Сохранение в папку доступно только в локальном режиме без входа.")
    raw = (config.DOWNLOAD_DIR or "").strip()
    if not raw:
        raise HTTPException(400, "Папка для сохранения не задана. Укажите PEAKCUT_DOWNLOAD_DIR в .env.")
    target = Path(raw).expanduser()
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise HTTPException(507, f"Не удалось открыть папку {target}. Проверьте путь и права.")
    if not target.is_dir():
        raise HTTPException(400, f"{target} — это не папка.")
    _throttle("save:" + ctx.uid(), 120, 600)
    pairs = _pairs(body.get("clips"))
    saved, seen = [], set()
    for jid, cid in dict.fromkeys(pairs):
        job = jobs.get(jid)
        clip = next((c for c in (job or {}).get("clips", []) if c["id"] == cid and c.get("status") == "done"), None)
        if not clip or not clip.get("file"):
            continue
        src = Path(job["dir"]) / "clips" / Path(str(clip["file"])).name
        if not src.is_file():
            continue
        base = account.clip_title_name(clip, cid)
        name, n = f"{base}.mp4", 2
        while name.lower() in seen or (target / name).exists():
            name, n = f"{base} ({n}).mp4", n + 1
        seen.add(name.lower())
        try:
            shutil.copyfile(src, target / name)
        except OSError:
            raise HTTPException(507, f"Не удалось сохранить {name} в {target}. Проверьте место на диске.")
        saved.append(name)
    if not saved:
        raise HTTPException(404, "Среди выбранных нет готовых клипов.")
    return {"saved": saved, "folder": str(target)}


@app.delete("/api/creators/{cid}")
def delete_creator(cid: str):
    _throttle("cdel:" + ctx.uid(), 30, 600)
    try:
        r = account.delete_creator(cid, cancel=True)
    except account.Busy as e:
        raise HTTPException(409, str(e))
    if not r.get("ok"):
        raise HTTPException(404, "Автор не найден")
    return r


@app.post("/api/account/delete")
def delete_my_account(request: Request, body: dict = Body(...)):
    """Deletes the signed-in account and everything in it. The page asks for the email to be typed, so it cannot
    happen by a stray click or a request the person did not mean to make."""
    me_ = _me(request)
    if str(body.get("confirm") or "").strip().lower() != me_.email.lower():
        raise HTTPException(400, "Введите адрес почты точно, чтобы подтвердить.")
    try:
        account.delete_account(me_.id, cancel=True)
    except account.Busy as e:
        raise HTTPException(409, str(e))
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(auth.cookie_args("x")["key"], path="/")
    return resp


@app.get("/media/{jid}/{name}")
def media_file(jid: str, name: str, download: int = 0):
    if not re.fullmatch(r"[\w\-]+\.(mp4|jpg)", name):
        raise HTTPException(404)
    job = _job_or_404(jid)
    f = Path(job["dir"]) / "clips" / name
    if not f.is_file():
        raise HTTPException(404)
    save_as = name
    if download and name.endswith(".mp4"):
        # a clip is saved under its title, not "clip01.mp4", the same as when several are downloaded as a zip
        clip = next((c for c in job.get("clips", []) if Path(str(c.get("file") or "")).name == name), None)
        if clip:
            save_as = account.clip_title_name(clip, Path(name).stem) + ".mp4"
    return FileResponse(f, filename=save_as if download else None, headers={"Cache-Control": "private, max-age=300"})


# ================================================================ creators and live recording
def _channel_ok(body: dict):
    links = [str(body.get("channel") or "").strip()]
    chs = body.get("channels")
    if chs is not None and not isinstance(chs, dict):
        raise HTTPException(400, "Неверный список каналов.")
    for plat, url in (chs or {}).items():
        url = str(url or "").strip()
        if url and creators.platform_key(url) != plat:
            raise HTTPException(400, f"Эта ссылка не является каналом {plat.title()}.")
        links.append(url)
    for ch in links:
        if ch and not media.site_allowed(live.normalize(ch)):
            raise HTTPException(400, "Ссылки на каналы должны быть с YouTube, Twitch или Kick.")


@app.get("/api/admin/email-preview")
def email_preview(request: Request, kind: str = "verify"):
    """What account emails look like, for admins."""
    from . import mailer
    _admin(request)
    if kind == "reset":
        page = mailer.preview("Reset your password", "Someone asked to reset the password for this narezalka account. If that was you, choose a new one below.",
                              "Choose a new password", config.PUBLIC_URL + "/reset?t=example",
                              "The link works for one hour. If you didn't ask for this, ignore this email and your password stays the same.")
    else:
        page = mailer.preview()
    return HTMLResponse(page, headers={"Cache-Control": "no-store"})


@app.post("/api/admin/test-email")
def test_email(request: Request):
    """Send the confirm-email template to the admin, to check the email service works."""
    from . import mailer
    me_ = _admin(request)
    if not mailer.ready():
        raise HTTPException(400, "Почта ещё не настроена. Сначала добавьте настройки PEAKCUT_SMTP в .env.")
    mailer.send(me_.email, "narezalka test email", "Your emails are working",
                "This is a test from your narezalka server. Account emails like this one will now reach people.",
                "Open narezalka", config.PUBLIC_URL + "/app", "You can ignore this message.")
    return {"sent_to": me_.email}


@app.post("/api/feedback")
def send_feedback(request: Request, body: dict = Body(...)):
    from . import feedback
    u = _me(request)
    try:
        auth.throttle("feedback:" + u.id, 10, 3600)
        return feedback.submit(u.id, str(body.get("kind", "")), str(body.get("message", "")),
                               str(body.get("page", "")), str(body.get("context", "")))
    except auth.AuthError:
        raise HTTPException(429, "Вы отправили много сообщений за последний час. Попробуйте позже.")
    except feedback.Refused as e:
        raise HTTPException(400, str(e))


@app.get("/api/admin/feedback")
def admin_feedback(request: Request, status: str = ""):
    from . import feedback
    _admin(request)
    return feedback.listing(status)


@app.post("/api/admin/feedback/{fid}")
def admin_feedback_status(request: Request, fid: int, body: dict = Body(...)):
    from . import feedback
    _admin(request)
    try:
        feedback.set_status(fid, str(body.get("status", "")))
    except feedback.Refused as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.get("/api/notifications")
def notifications_list():
    from . import notices
    return notices.mine()


@app.post("/api/notifications/read")
def notifications_read():
    from . import notices
    notices.read_all()
    return {"ok": True}


@app.get("/api/me/photo")
def my_photo(request: Request):
    u = _me(request)
    got = auth.photo(u.id) if u else None
    if not got:
        raise HTTPException(404)
    return FileResponse(got[0], media_type=got[1], headers={"Cache-Control": "private, max-age=86400"})


@app.get("/api/channel-preview")
def channel_preview(request: Request, url: str = ""):
    url = url.strip()[:300]
    if not url or not media.site_allowed(live.normalize(url)):
        raise HTTPException(400, "Вставьте ссылку на канал YouTube, Twitch или Kick.")
    try:
        auth.throttle(f"chanprev:{_me(request).id}", 12, 60)
    except auth.AuthError:
        raise HTTPException(429, "Слишком много проверок сразу. Подождите немного.")
    try:
        return _lookup(profiles.preview, url)
    except ValueError as e:
        raise HTTPException(422, str(e))
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(422, "Не удалось открыть канал. Проверьте ссылку.")


@app.get("/api/creators/{cid}/avatar")
def creator_avatar(cid: str, p: str = ""):
    c = creators.get(cid)
    if not c:
        raise HTTPException(404)
    key = p if p in creators.PLATFORMS else creators.platform_key(c["channel"])
    prof = (c.get("profiles") or {}).get(key) or {}
    f = creators.root(cid) / f"avatar-{key}.img"
    if not f.is_file() or prof.get("pic") not in ("image/jpeg", "image/png", "image/webp"):
        raise HTTPException(404)
    return FileResponse(f, media_type=prof["pic"], headers={"Cache-Control": "private, max-age=86400"})


@app.get("/api/creators")
def list_creators():
    return _creator_rows()


@app.post("/api/creators")
def new_creator(body: dict = Body(...)):
    _channel_ok(body)
    if len(creators.all_creators()) >= config.MAX_CREATORS:
        raise HTTPException(400, f"Этот сервер разрешает {config.MAX_CREATORS} авторов на аккаунт.")
    try:
        c = creators.create(body)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if c.get("channels"):
        profiles.refresh(c["id"], force=True)
    return c


@app.put("/api/creators/{cid}")
def edit_creator(cid: str, body: dict = Body(...)):
    _throttle("cedit:" + ctx.uid(), 60, 600)
    _channel_ok(body)
    try:
        c = creators.update(cid, body)
    except KeyError:
        raise HTTPException(404, "Автор не найден")
    except ValueError as e:
        raise HTTPException(400, str(e))
    s = live.active_for(cid)
    if s:
        s.settings = c  # new settings apply to the running recording straight away
    if "channels" in body or "channel" in body:
        profiles.refresh(cid, force=True)
    if body.get("auto_watch") and c.get("auto_watch") and not s:
        live.check_now(cid)    # if they are live right now, recording starts within seconds
    return c


@app.post("/api/creators/{cid}/live")
def go_live(cid: str, body: dict = Body(default={})):
    _need_verified()
    try:
        c = creators.get(cid)
    except ValueError:
        c = None
    if not c:
        raise HTTPException(404, "Автор не найден")
    # the stream the user is watching, else where they are live right now, else the channel chosen in Setup
    on_air = [p["channel"] for k, p in (c.get("profiles") or {}).items() if p.get("live") and c["channels"].get(k) == p.get("channel")]
    asked = str((body or {}).get("channel") or "")
    url = asked if asked in c["channels"].values() else c["channel"] if c["channel"] in on_air or not on_air else on_air[0]
    try:
        return jobs.public(live.start_session(c, url))
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/live/{jid}/stop")
def stop_live(jid: str):
    s = live.mine(jid)
    if not s:
        raise HTTPException(404, "Эта запись уже закончилась")
    s.stop()
    return {"ok": True}


@app.post("/api/live/{jid}/clip")
def clip_now(jid: str, body: dict = Body(...)):
    s = live.mine(jid)
    if not s or s.ended:
        raise HTTPException(404, "Эта запись уже закончилась")
    _throttle("clipnow:" + ctx.uid(), 6, 60, "Подождите: ваши последние клипы ещё создаются.")
    if len(s.manual) >= 3:
        raise HTTPException(429, "Подождите: ваши последние клипы ещё создаются.")
    try:
        s.clip_last(max(5, min(180, float(body.get("seconds", 30)))))
    except (ValueError, TypeError) as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


# ================================================================ AI usage
@app.get("/api/usage")
def ai_usage():
    return usage.summary({c["id"]: c["name"] for c in creators.all_creators()})


# ---------------------------------------------------------------- the AI key and model, set from the dashboard
# Only the owner (or an admin, when accounts are on) reaches these. The key is never sent back to the page.
def _ai_error(e) -> str:
    return safe.friendly(e, 300).replace(ai.key() or "\0", "<key>")


@app.get("/api/ai")
def ai_get(request: Request):
    _admin(request)
    return ai.public()


@app.put("/api/ai")
def ai_put(request: Request, body: dict = Body(...)):
    _admin(request)
    k = body.get("key")
    try:
        out = ai.save(body.get("provider"), body.get("models"), body.get("base_url") or "",
                      None if k is None or (isinstance(k, str) and not k.strip() and not body.get("remove_key")) else str(k))
    except (ValueError, TypeError) as e:
        raise HTTPException(400, str(e))
    usage.forget_all()
    ctx.bump()
    return out


@app.post("/api/ai/models")
def ai_models(request: Request, body: dict = Body(default={})):
    _admin(request)
    _throttle("aimodels:" + ctx.uid(), 30, 600)
    try:
        return {"models": ai.list_models(body.get("provider"), body.get("base_url"), body.get("key"))}
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:  # noqa: BLE001
        reason = ai.explain(e)
        raise HTTPException(502, f"Сервис не вернул список моделей. {reason}" if reason else
                            "The service did not give its list of models. Check the key, or type the model yourself. " + _ai_error(e)[:160])


@app.post("/api/ai/test")
def ai_test(request: Request):
    _admin(request)
    _throttle("aitest:" + ctx.uid(), 20, 600)
    try:
        return ai.test()
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, ai.explain(e) or "The AI did not answer: " + _ai_error(e))


# ================================================================ posting, accounts, settings
@app.get("/api/overview")
def overview():
    return posting.overview()


@app.get("/api/settings")
def get_settings():
    return accounts.public_settings()


@app.put("/api/settings")
def put_settings(body: dict = Body(...)):
    try:
        accounts.save_settings(body)
    except (ValueError, TypeError) as e:
        raise HTTPException(400, str(e))
    return accounts.public_settings()


@app.get("/api/accounts")
def list_accounts():
    return accounts.list_accounts()


@app.delete("/api/accounts/{aid}")
def remove_account(aid: str):
    accounts.remove(aid)
    return {"ok": True}


# ---------------------------------------------------------------- connecting YouTube, Instagram and TikTok
# Connect sends the browser to the platform's own sign-in page; the platform sends it back here, and the person lands
# on Settings, Connected apps, with the account added (or a message saying what went wrong).
def _back(**q):
    from urllib.parse import urlencode as _ue
    return RedirectResponse("/app/settings/apps?" + _ue(q), 303)


@app.get("/oauth/{platform}/start")
def connect_start(platform: str):
    if platform not in accounts.PLATFORM_NAMES:
        raise HTTPException(404)
    try:
        return RedirectResponse(accounts.connect_url(platform), 303)
    except ValueError as e:
        return _back(connect_error=str(e))


@app.get("/oauth/{platform}/callback")
def connect_callback(platform: str, code: str = "", state: str = "", error: str = "", error_description: str = "",
                     error_reason: str = ""):
    if platform not in accounts.PLATFORM_NAMES:
        raise HTTPException(404)
    name = accounts.PLATFORM_NAMES[platform]
    if error or not code:
        why = "you cancelled" if error in ("access_denied",) or error_reason == "user_denied" else (error_description or error or "no sign-in code came back")
        return _back(connect_error=f"{name} was not connected: {why[:160]}.")
    try:
        _throttle("connect:" + ctx.uid(), 30, 600)
        acc = accounts.connect_finish(platform, code, state)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        return _back(connect_error=f"{name} was not connected: {safe.friendly(e, 240)}")
    return _back(connected=platform, name=acc["name"])


@app.get("/pub/{token}.mp4")
def public_clip(token: str):
    """A clip for a platform to fetch while posting it: one clip, one hour, signed (see accounts.clip_link)."""
    got = accounts.read_clip_link(token)
    if not got:
        raise HTTPException(404)
    uid, job_id, name = got
    with ctx.as_user(uid):
        job = jobs.get(job_id) if re.fullmatch(r"[\w\-]{8,60}", job_id) else None
        f = Path(job["dir"]) / "clips" / name if job else None
    if not f or not f.is_file():
        raise HTTPException(404)
    return FileResponse(f, media_type="video/mp4", headers={"Cache-Control": "private, no-store"})


# ---------------------------------------------------------------- where narezalka keeps everything (Settings, Storage)
def _on_this_computer(request: Request) -> bool:
    """Is the person sitting at the computer narezalka runs on? Only then can a folder window be opened for them."""
    host = request.client.host if request.client else ""
    return host in ("127.0.0.1", "::1", "localhost") and not config.env("PEAKCUT_TRUST_PROXY")


@app.get("/api/storage")
def storage_get(request: Request):
    from . import storage
    _admin(request)
    return storage.info(_on_this_computer(request))


@app.post("/api/storage/open")
def storage_open(request: Request):
    from . import storage
    _admin(request)
    if not _on_this_computer(request):
        raise HTTPException(400, "Папку можно открыть только на компьютере, где работает narezalka.")
    try:
        storage.open_folder()
    except OSError as e:
        raise HTTPException(500, "Не удалось открыть папку: " + safe.friendly(e, 200))
    return {"ok": True}


@app.post("/api/storage/pick")
def storage_pick(request: Request):
    from . import storage
    _admin(request)
    if not _on_this_computer(request):
        raise HTTPException(400, "Введите путь к папке вручную: окно папки можно показать только на компьютере, где работает narezalka.")
    return {"path": storage.pick_folder()}


@app.put("/api/storage")
def storage_put(request: Request, body: dict = Body(...)):
    from . import storage
    _admin(request)
    try:
        if body.get("cancel"):
            storage.cancel_change()
            return storage.info(_on_this_computer(request))
        storage.change(str(body.get("path") or ""), bool(body.get("move", True)))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return storage.info(_on_this_computer(request))


@app.get("/api/apps")
def apps_get(request: Request):
    _admin(request)
    return accounts.apps_public()


@app.put("/api/apps")
def apps_put(request: Request, body: dict = Body(...)):
    _admin(request)
    try:
        return accounts.save_app(str(body.get("platform", "")), body.get("client_id"), body.get("client_secret"))
    except ValueError as e:
        raise HTTPException(400, str(e))


# ---------------------------------------------------------------- YouTube cookies, for servers YouTube refuses
# A secret like a password: it is saved to a file only this server reads, and never sent back to the page.
@app.get("/api/youtube-cookies")
def yt_cookies_get(request: Request):
    _admin(request)
    f = config.YT_COOKIES
    return {"saved": f.is_file(), "updated": int(f.stat().st_mtime) if f.is_file() else 0}


@app.put("/api/youtube-cookies")
def yt_cookies_put(request: Request, body: dict = Body(...)):
    _admin(request)
    f, text = config.YT_COOKIES, str(body.get("text") or "")
    if body.get("remove"):
        f.unlink(missing_ok=True)
    else:
        rows = [l.split("\t") for l in text.splitlines() if l.strip() and not l.startswith("# ")]
        if len(text) > 1_000_000 or not any(len(r) == 7 and "youtube.com" in r[0] for r in rows):
            raise HTTPException(400, "Это не похоже на cookies.txt с cookies YouTube. Экспортируйте его "
                                     "from a browser signed in to YouTube, with an extension such as \"Get cookies.txt LOCALLY\".")
        text = text if text.startswith("# Netscape") else "# Netscape HTTP Cookie File\n" + text
        f.write_text(text, encoding="utf-8")
        with contextlib.suppress(OSError):
            f.chmod(0o600)
    media._yt_refused_until = 0.0        # try YouTube again straight away
    return yt_cookies_get(request)


@app.post("/api/posts")
def add_posts(body: dict = Body(...)):
    job = jobs.get(str(body.get("job")))
    clip = next((c for c in job["clips"] if c["id"] == body.get("clip")), None) if job else None
    if not clip or clip.get("status") != "done":
        raise HTTPException(404, "Клип ещё не готов")
    made = posting.enqueue(job, clip, [str(a) for a in body.get("accounts", [])][:20], now=bool(body.get("now")))
    if not made:
        raise HTTPException(400, "Ничего не добавлено в очередь. Выберите хотя бы один аккаунт, куда клип ещё не публиковался.")
    return {"queued": len(made)}


@app.post("/api/posts/{pid}/{action}")
def post_action(pid: str, action: str):
    try:
        {"cancel": posting.cancel, "retry": posting.retry}[action](pid)
    except KeyError:
        raise HTTPException(404)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.post("/api/alerts/test")
def test_alert():
    if not alerts.configured():
        raise HTTPException(400, "Сначала сохраните webhook Discord или данные Telegram.")
    auth_problem = None
    try:
        auth.throttle("alert:" + ctx.uid(), 10, 600)
    except auth.AuthError as e:
        auth_problem = str(e)
    if auth_problem:
        raise HTTPException(429, auth_problem)
    problems = alerts.send("narezalka: test message. Alerts are working.")
    if problems:
        raise HTTPException(400, "; ".join(problems))
    return {"ok": True}


# ================================================================ admin (only accounts marked as admin in the database)
# The gate above already answers "not found" to everyone else; each route checks again so neither can be forgotten.
def _uid_ok(uid: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_]{6,40}", uid):
        raise HTTPException(404)
    return uid


@app.get("/api/admin/overview")
def admin_overview(request: Request):
    _admin(request)
    return admins.overview()


@app.get("/api/admin/users/{uid}")
def admin_user(request: Request, uid: str):
    _admin(request)
    try:
        return admins.user_detail(_uid_ok(uid))
    except admins.Refused as e:
        raise HTTPException(e.status, str(e))


@app.post("/api/admin/users/{uid}/disabled")
def admin_disable(request: Request, uid: str, body: dict = Body(...)):
    me_ = _admin(request)
    try:
        return admins.set_disabled(me_, _uid_ok(uid), body.get("disabled"))
    except admins.Refused as e:
        raise HTTPException(e.status, str(e))


@app.post("/api/admin/users/{uid}/delete")
def admin_delete_user(request: Request, uid: str, body: dict = Body(...)):
    me_ = _admin(request)
    target = auth.get_user(_uid_ok(uid))
    if not target:
        raise HTTPException(404, "Аккаунт не найден")
    if target.id == me_.id:
        raise HTTPException(400, "Здесь нельзя удалить собственный аккаунт.")
    if str(body.get("confirm") or "").strip().lower() != target.email.lower():
        raise HTTPException(400, "Введите адрес почты аккаунта точно, чтобы подтвердить.")
    try:
        account.delete_account(target.id, cancel=True)
    except account.Busy as e:
        raise HTTPException(409, str(e))
    with db.engine.begin() as c:
        admins._log(c, me_.id, "delete", target.id, "account deleted")
    return {"ok": True}


def main():
    print(f"\n  narezalka is running:  {config.PUBLIC_URL}\n")
    if not config.ACCOUNTS and (config.HTTPS or config.HOST not in ("127.0.0.1", "localhost", "::1")):
        print("  Sign-in is off, so anyone who can reach this address can use narezalka and its AI key.\n"
              "  On a server other people can reach, set PEAKCUT_ACCOUNTS=1 in .env.\n", flush=True)
    if config.env("PEAKCUT_AUTO_RELOAD") == "1":
        # restart by itself whenever the server code changes (pages in web/ never need a restart)
        uvicorn.run("studio.server:app", host=config.HOST, port=config.PORT, log_level="warning", backlog=4096, reload=True,
                    reload_dirs=[str(config.ROOT / "studio")], reload_includes=["*.py"],
                    proxy_headers=_trust_proxy(), forwarded_allow_ips=list(_PROXY_CIDRS))
        return
    uvicorn.run(app, host=config.HOST, port=config.PORT, log_level="warning", backlog=4096,
                proxy_headers=_trust_proxy(), forwarded_allow_ips=list(_PROXY_CIDRS))


if __name__ == "__main__":
    main()
