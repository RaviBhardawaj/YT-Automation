"""Local web dashboard (FastAPI + Jinja2). Binds to 127.0.0.1 only."""
from __future__ import annotations

import base64
import logging
import mimetypes
import os
import re
import secrets
import threading
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .. import auth, bootstrap, config, db, logs, net, pipeline, plans, profile, settings, sysinfo, worker
from ..ai import providers, router
from ..media import tts
from ..research import engine
from ..youtube import oauth

log = logging.getLogger(__name__)
HERE = Path(__file__).parent
MODEL_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,60}(:[A-Za-z0-9._-]{1,40})?")
def _csrf_secret() -> bytes:
    """Signing key for per-browser tokens. Kept in a private file so a restart doesn't break open pages."""
    path = config.DATA_DIR / ".csrf_secret"
    try:
        key = path.read_bytes()
        if len(key) == 32:
            return key
    except OSError:
        pass
    key = secrets.token_bytes(32)
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(key)
    return key


CSRF_SECRET = _csrf_secret()
ALLOWED_HOSTS = {f"127.0.0.1:{config.PORT}", f"localhost:{config.PORT}"}
ALLOWED_ORIGINS = {f"http://{h}" for h in ALLOWED_HOSTS}
if config.PUBLIC_URL:                                   # online: the public address is also accepted
    from urllib.parse import urlsplit as _us
    ALLOWED_HOSTS.add(_us(config.PUBLIC_URL).netloc)
    ALLOWED_ORIGINS.add(f"{_us(config.PUBLIC_URL).scheme}://{_us(config.PUBLIC_URL).netloc}")


def csrf_token(request: Request) -> str:
    """Per-browser token: derived from the session (or a pre-login cookie), never shared between users."""
    seed = request.cookies.get("sid") or request.cookies.get("pre") or getattr(request.state, "pre", "")
    return csrf_for_seed(seed)


def csrf_for_seed(seed: str) -> str:
    import hashlib
    import hmac
    return hmac.new(CSRF_SECRET, seed.encode(), hashlib.sha256).hexdigest()


def set_cookie(resp, name: str, value: str, max_age: int) -> None:
    resp.set_cookie(name, value, httponly=True, samesite="lax", max_age=max_age, secure=config.SECURE_COOKIES)


@asynccontextmanager
async def lifespan(app: FastAPI):
    bootstrap.init(start_background=True)
    from .. import storage
    threading.Thread(target=storage.refresh_components, daemon=True, name="measure-components").start()   # Storage opens at once
    logs.event("info", "app", f"{config.APP_NAME} started on {config.BASE_URL}")
    yield
    worker.stop()


app = FastAPI(title=config.APP_NAME, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")
# Productions of different kinds store different optional details: a missing one renders blank, never a 500.
import jinja2  # noqa: E402
templates.env.undefined = jinja2.ChainableUndefined


PENDING_OK = ("/pending", "/api/auth/logout", "/pricing", "/privacy", "/terms")
PUBLIC = ("/home", "/pricing", "/privacy", "/terms", "/login", "/signup", "/api/csrf", "/oauth/meta/callback", "/api/auth/login", "/api/auth/signup", "/static/", "/oauth/google/callback", "/favicon.ico")
ADMIN_ONLY = ("/system", "/api/system/", "/settings", "/compliance", "/niches", "/setup", "/admin", "/api/settings", "/api/secrets/",
              "/api/providers/", "/api/ollama/", "/api/voice/", "/api/youtube/", "/api/compliance/", "/api/datasources/",
              "/api/datasets/", "/api/niches/", "/api/interview/", "/api/feeds", "/api/upload/", "/api/lessons/",
              "/api/episodes", "/api/productions/selftest", "/api/analytics/", "/api/ideas/generate", "/api/admin/")
# /<prefix>/<id>: the id must belong to the signed-in workspace (404 otherwise — never reveal other tenants' data)
OWNED_PATHS = [(re.compile(r"^/(?:api/)?productions/(\d+)"), "productions"),
               (re.compile(r"^/download/(\d+)"), "productions"),
               (re.compile(r"^/shorts/(\d+)"), "productions"),
               (re.compile(r"^/(?:api/)?(?:ideas|topics)/(\d+)"), "topics"),
               (re.compile(r"^/(?:api/)?channels/(\d+)"), "channels"),
               (re.compile(r"^/api/characters/(\d+)"), "characters"),
               (re.compile(r"^/api/tasks/(\d+)"), "tasks"),
               (re.compile(r"^/(?:api/)?media-files/(\d+)"), "media"),
               (re.compile(r"^/media/productions/(\d+)/"), "productions"),
               (re.compile(r"^/media/channels/(\d+)/"), "channels"),
               (re.compile(r"^/api/voices/(\d+)"), "voices"),
               (re.compile(r"^/film-studio/(\d+)"), "productions")]


_attempts: dict[str, list[float]] = {}


def _client_ip(request: Request) -> str:
    # behind Cloudflare / a reverse proxy the real visitor address arrives in a header
    if os.environ.get("STUDIO_TRUST_PROXY") == "1":
        return (request.headers.get("cf-connecting-ip") or request.headers.get("x-forwarded-for", "").split(",")[0]
                or (request.client.host if request.client else "?")).strip()
    return request.client.host if request.client else "?"


def _rate_ok(request: Request, path: str) -> bool:
    """Brute-force guard: 10 sign-in or 5 sign-up attempts per address per 15 minutes."""
    import time
    key, limit = f"{path}:{_client_ip(request)}", (10 if path.endswith("login") else 5)
    now = time.time()
    if len(_attempts) > 5000:                      # forget addresses with no recent attempts (bounded memory)
        for k in [k for k, v in _attempts.items() if not v or now - v[-1] >= 900]:
            _attempts.pop(k, None)
    hits = [t for t in _attempts.get(key, []) if now - t < 900]
    hits.append(now)
    _attempts[key] = hits
    return len(hits) <= limit


def _deny(request: Request, code: int, msg: str):
    if request.url.path.startswith("/api/"):
        return JSONResponse({"ok": False, "error": msg}, status_code=code)
    if code == 401:
        if request.url.path == "/":                      # visitors land on the public home page
            return RedirectResponse("/home", status_code=303)
        return RedirectResponse("/login?next=" + request.url.path, status_code=303)
    return HTMLResponse(f"<h1>{msg}</h1><p><a href='/'>Back</a></p>", status_code=code)


@app.middleware("http")
async def guard(request: Request, call_next):
    if request.headers.get("host", "") not in ALLOWED_HOSTS:
        return PlainTextResponse("Forbidden host", status_code=403)
    path = request.url.path
    request.state.sess = None
    if not path.startswith(PUBLIC):
        if not auth.has_users():
            return _deny(request, 401, "Create the owner account first") if path.startswith("/api/") else \
                RedirectResponse("/signup", status_code=303)
        sess = auth.session(request.cookies.get("sid"))
        if not sess:
            return _deny(request, 401, "Sign in first")
        request.state.sess = sess
        if sess["user"]["status"] == "pending" and not path.startswith(PENDING_OK):
            return _deny(request, 403, "Your account is waiting for approval") if path.startswith("/api/") else \
                RedirectResponse("/pending", status_code=303)
        ws_id = sess["workspace"]["id"]
        if path.startswith(ADMIN_ONLY) and not sess["user"]["is_admin"]:
            return _deny(request, 403, "Only the platform admin can open this")
        for rx, table in OWNED_PATHS:
            m = rx.match(path)
            if m and table == "tasks" and sess["user"]["is_admin"] and \
                    db.q1("SELECT 1 FROM tasks WHERE id=? AND production_id IS NULL", (int(m.group(1)),)):
                continue                                   # system tasks (research, schedules): platform admin
            if m and not auth.owns(ws_id, table, int(m.group(1))):
                return _deny(request, 404, "Not found")
        if path.startswith("/media/samples/") and not sess["user"]["is_admin"]:
            return _deny(request, 404, "Not found")
        if path.startswith("/media/workspaces/") and not path.startswith(f"/media/workspaces/{ws_id:05d}/"):
            return _deny(request, 404, "Not found")
        if request.method not in ("GET", "HEAD", "OPTIONS") and sess["role"] == "viewer":
            return _deny(request, 403, "Viewers can't change anything in this workspace")
        plans._current.set(ws_id)
    new_pre = None
    if not request.cookies.get("sid") and not request.cookies.get("pre"):
        new_pre = request.state.pre = secrets.token_urlsafe(24)
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin")
        if origin and origin not in ALLOWED_ORIGINS:
            return PlainTextResponse("Forbidden origin", status_code=403)
        if not secrets.compare_digest(request.headers.get("x-csrf-token", ""), csrf_token(request)):
            return PlainTextResponse("Missing or invalid CSRF token — reload the page", status_code=403)
        if path in ("/api/auth/login", "/api/auth/signup") and not _rate_ok(request, path):
            return JSONResponse({"ok": False, "error": "Too many attempts — wait 15 minutes and try again."},
                                status_code=429)
    response = await call_next(request)
    if new_pre:
        set_cookie(response, "pre", new_pre, 86400)
    if config.SECURE_COOKIES:
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    ads = settings.get("ads.enabled")             # the ad network's scripts/frames are allowed only when ads are on
    ad_hosts = " https://pagead2.googlesyndication.com https://*.googlesyndication.com https://*.doubleclick.net " \
               "https://www.googletagservices.com https://*.google.com" if ads else ""
    response.headers["Content-Security-Policy"] = (
        f"default-src 'self'; img-src 'self' data:{' https:' if ads else ''}; media-src 'self' blob:; "
        f"style-src 'self' 'unsafe-inline'; script-src 'self'{ad_hosts}; connect-src 'self'{ad_hosts}; "
        f"frame-src 'self'{ad_hosts}; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
    return response


@app.exception_handler(Exception)
async def on_error(request: Request, exc: Exception):
    if isinstance(exc, (net.FetchError, httpx.HTTPError)):     # an outside service is unreachable: not a crash
        log.warning("outside service unavailable on %s: %s", request.url.path, exc)
        msg = "Couldn't reach an outside service right now — check the internet connection and try again."
        if request.url.path.startswith("/api/"):
            return JSONResponse({"ok": False, "error": msg}, status_code=502)
        return HTMLResponse(f"<h1>Temporarily unavailable</h1><p>{msg}</p><p><a href='/'>Back</a></p>", status_code=502)
    log.exception("request failed: %s", request.url.path)
    if request.url.path.startswith("/api/"):
        return JSONResponse({"ok": False, "error": logs.redact(f"{type(exc).__name__}: {exc}")[:600]}, status_code=500)
    return HTMLResponse(f"<h1>Something went wrong</h1><p>{type(exc).__name__}</p><p><a href='/'>Back</a></p>", status_code=500)


# ------------------------------------------------------------------ helpers

def ok(**data: Any) -> JSONResponse:
    return JSONResponse({"ok": True, **data})


def bad(msg: str, code: int = 400) -> JSONResponse:
    return JSONResponse({"ok": False, "error": msg}, status_code=code)


async def body(request: Request) -> dict[str, Any]:
    try:
        data = await request.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def media_url(path: str | None) -> str | None:
    if not path:
        return None
    try:
        rel = Path(path).resolve().relative_to(config.DATA_DIR)
    except ValueError:
        return None
    return "/media/" + str(rel)


def ws_id(request: Request) -> int:
    return request.state.sess["workspace"]["id"]


def actor(request: Request) -> str:
    """Who did it, for the audit trail."""
    sess = getattr(request.state, "sess", None)
    return (sess or {}).get("user", {}).get("email") or "user"


def is_admin(request: Request) -> bool:
    return bool(request.state.sess and request.state.sess["user"]["is_admin"])


PAGE_HELP = {
    "dashboard": "Your studio at a glance. Start with <b>Create video</b> or <b>Upload &amp; edit</b>; finished videos land in the <b>Video library</b>.",
    "create": "Describe the video in your own words — topic, style, language, length. You can also paste a YouTube link for inspiration "
              "(its topic is used, never its content). Pick the channel it's for, then <b>Create video</b>. It's made in the background; you can leave the page.",
    "shorts": "Upload one long video — a podcast, interview, class or stream. The AI reads what is said, picks the moments that work on "
              "their own, crops them to vertical around the speaker and adds captions. Each clip comes with titles, captions and hashtags "
              "for YouTube, Instagram and Facebook, ready to download.",
    "edit": "Upload your video or audio (or pick an earlier upload), then say what to change: “remove pauses and add Hindi subtitles”, "
            "“make 3 vertical Shorts of the best moments”. Your original file is never changed.",
    "ideas": "Write or paste your own prompt to make a video right away — or pick a channel and click <b>Generate ideas</b> for suggestions "
             "in its niche, then <b>Generate video</b> on any idea. <b>Save</b> keeps it for the daily schedule; <b>Reject</b> removes it.",
    "projects": "Every job and its progress. A job shows each step as it really happens; <b>Retry</b> continues from the step that failed.",
    "productions": "All finished videos and Shorts. Open one to preview it, download the video, subtitles or thumbnail, or publish it to a connected channel.",
    "uploads": "Your original files. They're read-only — every edit is saved as a new video. Use <b>Edit with AI</b> to start a new edit.",
    "channels": "Each channel has its own niche, language, characters, schedule and YouTube login. Open a channel's <b>Setup</b> tab and follow the steps.",
    "channel": "Follow the <b>Setup</b> checklist. To upload, connect YouTube once: click <b>Connect</b> and choose this channel in Google's window.",
    "channel_setup": "Fill in what the channel is about, what kind of videos it makes, when to make them and when they go public. You can change everything later.",
    "schedule": "Automatic jobs. Each channel's daily video is set on the channel itself (Settings tab); the times here are your computer's local time.",
    "publishing": "Videos ready to publish and what's been uploaded. A video only shows as published after YouTube confirms it.",
    "analytics": "Pick a channel to see its subscribers, views, watch time, daily trend and every video. "
                 "Numbers refresh every 6 hours; use <b>Refresh from YouTube</b> for the latest.",
    "billing": "Your plan and this month's usage. Limits reset on the 1st of each month.",
    "storage": "Delete videos you no longer need and clear working files so your space doesn't fill up. Nothing on YouTube is deleted.",
    "tools": "What the studio can do right now and what powers each capability. It picks the right tools for each job automatically.",
    "queue": "Background jobs and recent activity. Failed jobs retry automatically; you can also retry or cancel them here.",
}


def _getting_started(ws: int) -> list[dict[str, Any]]:
    from .. import channels as chmod
    chans = chmod.all_channels(ws)
    vids = db.q1("SELECT COUNT(*) AS n FROM productions WHERE workspace_id=?", (ws,))["n"]
    ready = db.q1("SELECT COUNT(*) AS n FROM productions WHERE workspace_id=? AND status IN "
                  "('awaiting_approval','approved','uploading','uploaded')", (ws,))["n"]
    return [
        {"name": "Set up your first channel", "done": bool(chans), "href": "/channels/new"},
        {"name": "Connect it to YouTube (or skip and just download)", "done": any(oauth.connected(c["id"]) for c in chans),
         "href": f"/channels/{chans[0]['id']}?tab=youtube" if chans else "/channels/new"},
        {"name": "Make your first video", "done": vids > 0, "href": "/create"},
        {"name": "Preview, download or publish it", "done": ready > 0, "href": "/productions"},
        {"name": "Turn on daily videos (optional)", "done": any(c.get("schedule_enabled") for c in chans),
         "href": f"/channels/{chans[0]['id']}?tab=settings" if chans else "/channels/new"},
    ]


def _my_usage(ws: int) -> dict[str, Any]:
    lim, use = plans.limits(ws), plans.used(ws)
    return {"videos": use["videos"], "limit": lim["videos_per_month"],
            "pct": min(100, int(use["videos"] / lim["videos_per_month"] * 100)) if lim["videos_per_month"] else 0}


def _film_studio_on(ws: int) -> bool:
    from .. import film_studio
    return film_studio.enabled(ws)


def common(request: Request | None = None) -> dict[str, Any]:
    spend = router.month_spend()
    budget = float(settings.get("ai.monthly_budget_usd"))
    sess = getattr(request.state, "sess", None) if request else None
    ws = sess["workspace"]["id"] if sess else 0
    counts = {r["status"]: r["n"] for r in db.q(
        "SELECT t.status, COUNT(*) AS n FROM tasks t LEFT JOIN productions p ON p.id=t.production_id "
        "WHERE p.workspace_id=? OR (? AND t.production_id IS NULL) GROUP BY t.status",
        (ws, int(bool(sess and sess["user"]["is_admin"]))))}
    return {"csrf": csrf_token(request) if request else "", "app_name": settings.get("site.name") or config.APP_NAME, "spend": spend, "budget": budget,
            "spend_pct": min(100, int(spend / budget * 100)) if budget else 0,
            "brand": settings.get("brand"), "interview_done": profile.complete(), "task_counts": counts,
            "awaiting": db.q1("SELECT COUNT(*) AS n FROM productions WHERE status='awaiting_approval' AND workspace_id=?",
                              (ws,))["n"],
            "media_url": media_url, "loads": db.loads, "me": sess["user"] if sess else None,
            "film_studio_on": bool(sess) and _film_studio_on(ws),
            "workspace": sess["workspace"] if sess else None, "role": sess["role"] if sess else None,
            "is_admin": bool(sess and sess["user"]["is_admin"]),
            "sarvam": tts.sarvam_status() if settings.has_secret("sarvam_api_key") else {"ok": True},
            "my_usage": _my_usage(ws) if sess and not sess["user"]["is_admin"] else None,
            "show_ads": bool(settings.get("ads.enabled") and settings.get("ads.html") and sess
                             and not sess["user"]["is_admin"] and sess["workspace"]["plan"] == "free"),
            "ads_html": settings.get("ads.html"), "estop": _estop()}


def _estop() -> dict[str, Any] | None:
    from .. import ops
    return ops.stopped()


def page(request: Request, name: str, **ctx: Any) -> HTMLResponse:
    key = name.removesuffix(".html")
    help_key = ctx.get("mode") if key == "create" else key
    return templates.TemplateResponse(request, name, {**common(request), **ctx, "page": key,
                                                      "page_help": PAGE_HELP.get(help_key)})


def _fmt_dt(value: str | None) -> str:
    dt = db.parse_iso(value)
    return dt.astimezone().strftime("%d %b %H:%M") if dt else "—"


templates.env.filters["dt"] = _fmt_dt
templates.env.filters["loads"] = lambda s, d=None: db.loads(s, d)
templates.env.globals["media_url"] = media_url


def _static_version() -> str:
    """Cache-buster derived from the static files' modification times."""
    return str(int(max(p.stat().st_mtime for p in (HERE / "static").iterdir())))


class _StaticVersion:
    """Re-read on every page, so a stylesheet changed while the app runs is never served from a stale cache."""

    def __str__(self) -> str:
        return _static_version()


templates.env.globals["static_v"] = _StaticVersion()


# ------------------------------------------------------------------ accounts

def safe_next(url: Any) -> str:
    """Only paths inside this site — never another website (open-redirect protection)."""
    url = str(url or "/")
    if not url.startswith("/") or url.startswith("//") or "\\" in url or any(ord(ch) < 32 for ch in url):
        return "/"
    return url


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/", error: str = ""):
    if not auth.has_users():
        return RedirectResponse("/signup", status_code=303)
    return templates.TemplateResponse(request, "login.html", {"csrf": csrf_token(request), "app_name": settings.get("site.name") or config.APP_NAME,
                                      "static_v": templates.env.globals["static_v"], "next": next, "error": error,
                                      "mode": "login", "allow_signup": settings.get("auth.allow_signup")})


@app.get("/signup", response_class=HTMLResponse)
def signup_page(request: Request, error: str = ""):
    first = not auth.has_users()
    if not first and not settings.get("auth.allow_signup"):
        return RedirectResponse("/login", status_code=303)
    return templates.TemplateResponse(request, "login.html", {"csrf": csrf_token(request), "app_name": settings.get("site.name") or config.APP_NAME,
                                      "static_v": templates.env.globals["static_v"], "next": "/", "error": error,
                                      "mode": "signup", "first": first, "allow_signup": True})


@app.post("/api/auth/{action}")
async def api_auth(request: Request, action: str):
    data = await body(request)
    try:
        if action == "signup":
            if auth.has_users() and not settings.get("auth.allow_signup"):
                return bad("Sign-ups are closed.")
            auth.register(str(data.get("email", "")), str(data.get("password", "")), str(data.get("name", "")),
                          str(data.get("workspace", "")))
            action = "login"
        if action == "login":
            token, _ = auth.login(str(data.get("email", "")), str(data.get("password", "")))
            resp = JSONResponse({"ok": True, "next": safe_next(data.get("next"))})
            set_cookie(resp, "sid", token, auth.SESSION_DAYS * 86400)
            return resp
    except auth.AuthError as e:
        return bad(str(e))
    if action == "logout":
        auth.logout(request.cookies.get("sid"))
        resp = JSONResponse({"ok": True, "next": "/login"})
        resp.delete_cookie("sid")
        return resp
    return bad("unknown action")


# ------------------------------------------------------------------ pages

def _publishing_problems(ws: int) -> list[dict[str, Any]]:
    """Why a planned video isn't going out — each with the one click that fixes it."""
    out: list[dict[str, Any]] = []
    for p in db.q("SELECT id, title FROM productions WHERE workspace_id=? AND status='paused' ORDER BY id", (ws,)):
        out.append({"text": f"#{p['id']} “{p['title'][:60]}” is paused — it won't be made or uploaded until you "
                            "resume it.", "post": f"/api/productions/{p['id']}/job/resume", "label": "Resume",
                    "href": f"/productions/{p['id']}"})
    for p in db.q("SELECT id, title, error FROM productions WHERE workspace_id=? AND status='awaiting_approval' "
                  "AND error LIKE 'Held:%' ORDER BY id", (ws,)):
        out.append({"text": f"#{p['id']} “{p['title'][:60]}”: {p['error']}", "href": f"/productions/{p['id']}",
                    "label": "Open"})
    for t in db.q("SELECT t.run_after, c.name, c.id AS cid, COUNT(*) AS n FROM tasks t JOIN productions p ON "
                  "p.id=t.production_id JOIN channels c ON c.id=p.channel_id WHERE p.workspace_id=? AND "
                  "t.type='upload' AND t.status='pending' AND t.last_error LIKE '%upload limit%' GROUP BY c.id",
                  (ws,)):
        out.append({"text": f"YouTube's daily upload limit for “{t['name']}” was reached — {t['n']} video(s) retry "
                            f"automatically after {str(t['run_after'])[:16].replace('T', ' ')} UTC.",
                    "key": f"upload_limit:{t['cid']}:{t['run_after']}"})
    for s in db.q("SELECT s.id, c.name, c.id AS cid FROM schedules s JOIN channels c ON c.id=s.channel_id WHERE "
                  "c.workspace_id=? AND s.enabled=1 AND s.task_type='channel_daily'", (ws,)):
        last = db.q1("SELECT result FROM tasks WHERE type='channel_daily' AND payload LIKE ? AND status='done' AND "
                     "created_at>=? ORDER BY id DESC LIMIT 1", (f'%"channel_id": {s["cid"]}%', db.iso_in(-20 * 3600)))
        pids = (db.loads(last["result"], {}) or {}).get("production_ids") if last else None
        if pids and not db.q1(f"SELECT 1 FROM productions WHERE id IN ({','.join('?' for _ in pids)}) AND status "
                              "NOT IN ('rejected','failed')", tuple(pids)):
            out.append({"text": f"Today's scheduled video for “{s['name']}” was deleted, cancelled or failed — "
                                "nothing will be published today unless you make it again.",
                        "post": f"/api/schedules/{s['id']}", "body": '{"run_now": true}', "label": "Make it again",
                        "key": f"daily_missing:{s['id']}:{','.join(map(str, pids))}"})
    for x in out:                                      # every notice can be closed; a new occurrence shows again
        x.setdefault("key", f"{x.get('post') or x.get('href')}:{x['text'][:80]}")
    closed = set(_dismissed(ws))
    return [x for x in out if x["key"] not in closed]


def _dismissed(ws: int) -> list[str]:
    return (settings.get("ui.dismissed_notices") or {}).get(str(ws), [])


@app.post("/api/notices/dismiss")
async def api_dismiss_notice(request: Request):
    """Close one 'Publishing needs you' notice for this account (kept on the server, so on every device)."""
    key = str((await body(request)).get("key") or "")[:300]
    if not key:
        return bad("missing key")
    ws = ws_id(request)
    allk = settings.get("ui.dismissed_notices") or {}
    allk[str(ws)] = ([k for k in allk.get(str(ws), []) if k != key] + [key])[-200:]
    settings.set("ui.dismissed_notices", allk)
    return ok(detail="Closed")


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    if not db.q1("SELECT 1 FROM channels WHERE workspace_id=? AND status<>'hidden'", (ws_id(request),)) \
            and not is_admin(request):
        return RedirectResponse("/welcome", status_code=303)
    from .. import channels as chmod
    cid = _channel_arg(request, request.query_params.get("channel"))
    ws = ws_id(request)
    w, a = ("WHERE p.channel_id=?", (cid,)) if cid else ("WHERE p.workspace_id=?", (ws,))
    prods = db.q(f"SELECT p.id, p.title, p.format, p.status, p.stage, p.updated_at, p.test_mode, p.parent_id, "
                 f"c.name AS channel_name FROM productions p LEFT JOIN channels c ON c.id=p.channel_id {w} "
                 f"ORDER BY p.id DESC LIMIT 10", a)
    ideas = db.q(f"SELECT id, title, format, score FROM topics WHERE status IN ('idea','approved') "
                 f"{'AND channel_id=?' if cid else 'AND workspace_id=? AND channel_id IS NOT NULL'} "
                 f"ORDER BY saved DESC, score DESC LIMIT 6", a)
    chans = chmod.all_channels(ws)
    for c in chans:
        c["counts"] = chmod.counts(c["id"])
        c["connected"] = oauth.connected(c["id"])
        sched = db.q1("SELECT next_run_at, enabled FROM schedules WHERE channel_id=? AND task_type IN "
                      "('channel_daily','nifty_daily_episode') AND enabled=1 ORDER BY next_run_at LIMIT 1", (c["id"],))
        c["next_run"] = sched["next_run_at"] if sched else None
    ch = chmod.get(cid)
    resp = page(request, "dashboard.html", productions=prods, ideas=ideas, channels=chans, ch=ch,
                getting_started=_getting_started(ws), problems=_publishing_problems(ws),
                totals=chmod.counts(cid, ws), providers=providers.status_all() if is_admin(request) else [],
                schedules=db.q("SELECT s.* FROM schedules s JOIN channels c ON c.id=s.channel_id WHERE s.enabled=1 "
                               "AND c.workspace_id=? ORDER BY s.next_run_at", (ws,)),
                uploads_recent=db.q("SELECT * FROM media WHERE workspace_id=? AND status='ready' ORDER BY id DESC "
                                    "LIMIT 5", (ws,)),
                unfinished=db.q("SELECT id, title, status, kind FROM productions WHERE workspace_id=? AND parent_id IS "
                                "NULL AND status IN ('failed','needs_attention','paused','queued') ORDER BY id DESC "
                                "LIMIT 5", (ws,)))
    return _with_cookie(resp, cid) if request.query_params.get("channel") is not None else resp


@app.get("/setup", response_class=HTMLResponse)
def setup_page(request: Request):
    return page(request, "setup.html", sys=sysinfo.summary(), questions=profile.QUESTIONS, answers=profile.answers(),
                secrets=settings.secret_status())


@app.get("/niches", response_class=HTMLResponse)
def niches_page(request: Request):
    rows = db.q("SELECT * FROM niches ORDER BY CASE status WHEN 'approved' THEN 0 WHEN 'candidate' THEN 1 ELSE 2 END, id DESC")
    for r in rows:
        r["assessment"] = db.loads(r["assessment"], {}) or {}
        r["metrics"] = db.loads(r["metrics"], {}) or {}
        r["queries"] = db.loads(r["search_queries"], [])
        r["evidence"] = engine.load_evidence("niche_id=?", (r["id"],))[:40]
    running = db.q1("SELECT id FROM tasks WHERE type='niche_research' AND status IN ('pending','running')")
    from .. import channels as chmod
    chans = chmod.all_channels(ws_id(request))
    names = {c["id"]: c["name"] for c in chans}
    for r in rows:
        r["channel_name"] = names.get(r.get("channel_id"))
    return page(request, "niches.html", niches=rows, running=bool(running), answers=profile.answers(),
                channels=chans)


IDEA_STATUS = {"open": "t.status IN ('idea','approved')", "saved": "t.saved=1 AND t.status NOT IN ('rejected')",
               "approved": "t.status='approved'", "used": "t.status IN ('producing','in_production','produced')",
               "rejected": "t.status='rejected'", "all": "1=1"}
IDEA_SORT = {"score": "t.score DESC, t.id DESC", "new": "t.id DESC", "old": "t.id ASC", "title": "t.title COLLATE NOCASE"}
PAGE_SIZE = 20


@app.get("/ideas", response_class=HTMLResponse)
def ideas_page(request: Request, channel: str = "", niche: str = "", format: str = "", language: str = "",
               style: str = "", kind: str = "", fresh: str = "", status: str = "open", sort: str = "new",
               q: str = "", page_no: int = 1, nid: str = ""):
    from .. import channels as chmod
    nid_i = int(nid) if nid.isdigit() else None
    cid = None if nid_i else _channel_arg(request, channel)   # a researched niche's ideas belong to no channel yet
    where, args = [IDEA_STATUS.get(status, IDEA_STATUS["open"]), "t.workspace_id=?"], [ws_id(request)]
    if cid:
        where.append("t.channel_id=?"); args.append(cid)
    if nid_i:
        where.append("t.niche_id=?"); args.append(nid_i)
    if niche:
        where.append("c.niche=?"); args.append(niche)
    if format in ("long", "short"):
        where.append("t.format=?"); args.append(format)
    if language:
        where.append("COALESCE(t.language, c.language)=?"); args.append(language)
    if style:
        where.append("t.style=?"); args.append(style)
    if kind:
        where.append("t.idea_kind=?"); args.append(kind)
    if fresh in ("1", "7", "30", "90"):
        where.append("t.created_at>=?"); args.append(db.iso_in(-int(fresh) * 86400))
    if q.strip():
        where.append("(t.title LIKE ? OR t.angle LIKE ? OR t.summary LIKE ?)"); args += [f"%{q.strip()}%"] * 3
    sql = f"FROM topics t LEFT JOIN channels c ON c.id=t.channel_id WHERE {' AND '.join(where)}"
    total = db.q1(f"SELECT COUNT(*) AS n {sql}", tuple(args))["n"]
    pages = max(1, -(-total // PAGE_SIZE))
    page_no = max(1, min(page_no, pages))
    rows = db.q(f"SELECT t.*, c.name AS channel_name, c.niche AS channel_niche, c.language AS channel_language {sql} "
                f"ORDER BY {IDEA_SORT.get(sort, IDEA_SORT['new'])} LIMIT ? OFFSET ?",
                tuple(args) + (PAGE_SIZE, (page_no - 1) * PAGE_SIZE))
    for r in rows:
        r["breakdown"] = db.loads(r["score_breakdown"], {}) or {}
        r["claims"] = db.loads(r["claims"], []) or []
        r["gap"] = db.loads(r["gap"], {}) or {}
        ids = db.loads(r["evidence_ids"], []) or []
        r["evidence"] = engine.load_evidence(f"id IN ({','.join('?' for _ in ids)})", tuple(ids)) if ids else []
    all_ch = chmod.all_channels(ws_id(request))
    running = [t for t in db.q("SELECT id, type, payload FROM tasks WHERE type IN ('channel_ideas','ideation','trend_research') "
                               "AND status IN ('pending','running')")
               if (db.loads(t["payload"], {}) or {}).get("channel_id") in {c["id"] for c in all_ch}
               or (t["type"] == "ideation" and int((db.loads(t["payload"], {}) or {}).get("workspace_id") or 1) == ws_id(request))]
    researched = db.q("SELECT n.id, n.name, COUNT(t.id) AS ideas FROM niches n JOIN topics t ON t.niche_id=n.id "
                      "AND t.workspace_id=? GROUP BY n.id ORDER BY MAX(t.id) DESC", (ws_id(request),))
    filters = {"channel": str(cid or ""), "nid": str(nid_i or ""), "niche": niche, "format": format, "language": language, "style": style,
               "kind": kind, "fresh": fresh, "status": status, "sort": sort, "q": q}
    from urllib.parse import urlencode
    qs = urlencode({k: v for k, v in filters.items() if v})
    from ..creative import trends
    ch_row = chmod.get(cid)
    trend = trends.latest(cid) if trends.eligible(ch_row) else None
    resp = page(request, "ideas.html", topics=rows, running=bool(running), channels=all_ch, ch=ch_row, trend=trend,
                trends_on=trends.eligible(ch_row), yt_key=settings.has_secret("youtube_api_key"),
                filters=filters, total=total, pages=pages, page_no=page_no, qs=qs, researched=researched,
                niche_row=next((r for r in researched if r["id"] == nid_i), None), my_voices=_my_voices(ws_id(request)),
                niches=sorted({c["niche"] for c in all_ch if c["niche"]}),
                languages=sorted({r["l"] for r in db.q("SELECT DISTINCT COALESCE(t.language, c.language) AS l FROM topics t "
                                                       "LEFT JOIN channels c ON c.id=t.channel_id WHERE t.workspace_id=?",
                                                       (ws_id(request),)) if r["l"]}),
                styles=chmod.STYLES)
    return _with_cookie(resp, cid) if channel != "" and not nid_i else resp


@app.get("/ideas/{tid}", response_class=HTMLResponse)
def idea_page(request: Request, tid: int):
    from .. import channels as chmod, jobs
    t = db.q1("SELECT * FROM topics WHERE id=?", (tid,))
    if not t:
        raise HTTPException(404)
    t["breakdown"] = db.loads(t["score_breakdown"], {}) or {}
    t["claims"] = db.loads(t["claims"], []) or []
    t["gap"] = db.loads(t["gap"], {}) or {}
    ids = db.loads(t["evidence_ids"], []) or []
    t["evidence"] = engine.load_evidence(f"id IN ({','.join('?' for _ in ids)})", tuple(ids)) if ids else []
    ch = chmod.get(t.get("channel_id"))
    plan = jobs.plan_for(ch["id"], "", t) if ch else None
    made = db.q("SELECT id, title, format, status, kind, youtube_video_id FROM productions WHERE topic_id=? ORDER BY id DESC",
                (tid,))
    return page(request, "idea.html", t=t, ch=ch, plan=plan, made=made)


LIB_STATUS = {
    "active": "p.status NOT IN ('awaiting_approval','uploaded','approved','failed','needs_attention','needs_review',"
              "'rejected','test_passed','paused')",
    "review": "p.status IN ('awaiting_approval','needs_review')", "published": "p.status='uploaded'",
    "approved": "p.status IN ('approved','uploading')", "failed": "p.status IN ('failed','needs_attention','paused_budget')",
    "paused": "p.status='paused'", "rejected": "p.status='rejected'", "all": "1=1"}


@app.get("/productions", response_class=HTMLResponse)
def productions_page(request: Request, channel: str = "", status: str = "all", format: str = "", kind: str = "",
                     q: str = "", page_no: int = 1):
    from .. import channels as chmod
    cid = _channel_arg(request, channel)
    where, args = [LIB_STATUS.get(status, "1=1"), "p.workspace_id=?"], [ws_id(request)]
    if cid:
        where.append("p.channel_id=?"); args.append(cid)
    if format in ("long", "short"):
        where.append("p.format=?"); args.append(format)
    if kind == "episodes":
        where.append("p.parent_id IS NULL")
    elif kind == "shorts_of":
        where.append("p.parent_id IS NOT NULL")
    if q.strip():
        where.append("(p.title LIKE ? OR CAST(p.id AS TEXT)=?)"); args += [f"%{q.strip()}%", q.strip()]
    sql = f"FROM productions p LEFT JOIN channels c ON c.id=p.channel_id WHERE {' AND '.join(where)}"
    total = db.q1(f"SELECT COUNT(*) AS n {sql}", tuple(args))["n"]
    pages = max(1, -(-total // 30))
    page_no = max(1, min(page_no, pages))
    rows = db.q(f"SELECT p.*, c.name AS channel_name {sql} ORDER BY p.id DESC LIMIT 30 OFFSET ?",
                tuple(args) + ((page_no - 1) * 30,))
    for r in rows:
        r["qa"] = db.loads(r["qa"], {}) or {}
        r["tl"] = db.loads(r["timeline"], {}) or {}
        r["has_video"] = bool(r["video_path"]) and Path(r["video_path"]).is_file()
        r["has_thumb"] = bool(r["thumbnail_path"]) and Path(r["thumbnail_path"]).is_file()
    from urllib.parse import urlencode
    filters = {"channel": str(cid or ""), "status": status, "format": format, "kind": kind, "q": q}
    resp = page(request, "productions.html", productions=rows, formats=profile.formats(),
                channels=chmod.all_channels(ws_id(request)),
                ch=chmod.get(cid), filters=filters, total=total, pages=pages, page_no=page_no,
                qs=urlencode({k: v for k, v in filters.items() if v}))
    return _with_cookie(resp, cid) if channel != "" else resp


@app.get("/productions/{pid}", response_class=HTMLResponse)
def production_page(request: Request, pid: int):
    p = pipeline.load(pid)
    topic = db.q1("SELECT * FROM topics WHERE id=?", (p["topic_id"],)) if p["topic_id"] else None
    ev = pipeline._evidence(p)
    events = db.q("SELECT * FROM logs WHERE production_id=? ORDER BY id DESC LIMIT 60", (pid,))
    tasks = db.q("SELECT * FROM tasks WHERE production_id=? ORDER BY id DESC LIMIT 10", (pid,))
    ev_by_id = {e["id"]: e for e in ev}
    stages, _, _ = pipeline.stages_for(p.get("kind") or "general")
    fin_audit_entries = []
    if p.get("kind") in pipeline.FINANCE_KINDS:
        from ..finance import audit as fin_audit
        fin_audit_entries = fin_audit.entries(production_id=pid, limit=60)
    from .. import channels as chmod
    ws = ws_id(request)
    chans = chmod.all_channels(ws)
    for c in chans:
        c["connected"] = oauth.connected(c["id"])
    files = outputs_of(p)
    info = None
    if p.get("video_path") and Path(p["video_path"]).is_file():
        try:
            from ..uploads import probe
            info = {**probe(Path(p["video_path"])), "size_bytes": Path(p["video_path"]).stat().st_size}
        except Exception:
            info = None
    if p.get("video_path") and not info and p["status"] in ("awaiting_approval", "approved"):
        p["status"] = "needs_attention"               # shown only: never call a missing file ready
        p["error"] = "The rendered video file is missing. Retry the job to render it again."
    sources = [m for m in (uploads_mod().get(i, ws) for i in db.loads(p.get("source_media"), []) or []) if m]
    from ..social import publisher
    social = {pl: {"post": publisher.status(pid).get(pl), "route": publisher.route(p, pl)} for pl in publisher.PLATFORMS} \
        if p.get("channel_id") and p.get("video_path") else {}
    job_outputs = db.q("SELECT id, title, status, format, video_path, youtube_video_id FROM productions WHERE parent_id=? "
                       "AND kind='edit_clip' ORDER BY id", (pid,)) if p.get("kind") == "edit" else []
    from ..youtube import comments as yt_comments, retention
    ret = retention.report(pid) if p.get("youtube_video_id") else None
    cmts = yt_comments.summary(pid) if p.get("youtube_video_id") else None
    return page(request, "production.html", p=p, pkg=p["package"], tl=p["timeline"], topic=topic, evidence=ev,
                retention=ret, comments=cmts,
                ev_by_id=ev_by_id, assets=pipeline.assets_for(pid), events=events, tasks=tasks,
                files=files, info=info, sources=sources, job_outputs=job_outputs, my_channels=chans, social=social,
                stages=stages, connected=oauth.connected(p["channel_id"]) if p.get("channel_id") else False,
                audit=settings.get("youtube.audit_passed"),
                active=p["status"] not in pipeline.TERMINAL, gate=p.get("compliance") or {},
                facts=(p.get("episode") or {}).get("facts") or {}, fin_audit=fin_audit_entries,
                shorts=db.q("SELECT id, title, status, privacy, youtube_video_id, video_path, compliance, "
                            "json_extract(episode,'$.segment') AS segment FROM productions WHERE parent_id=? ORDER BY id", (pid,)),
                parent=db.q1("SELECT id, title, status, youtube_video_id FROM productions WHERE id=?", (p["parent_id"],))
                if p.get("parent_id") else None, s_shorts_max=settings.get("shorts.per_episode", 4))


@app.get("/queue", response_class=HTMLResponse)
def queue_page(request: Request, level: str = "all"):
    ws, admin = ws_id(request), int(is_admin(request))
    tasks = db.q("SELECT t.* FROM tasks t LEFT JOIN productions p ON p.id=t.production_id "
                 "WHERE p.workspace_id=? OR (? AND t.production_id IS NULL) "
                 "ORDER BY CASE t.status WHEN 'running' THEN 0 WHEN 'pending' THEN 1 WHEN 'paused' THEN 2 "
                 "WHEN 'failed' THEN 3 ELSE 4 END, t.id DESC LIMIT 150", (ws, admin))
    where = "" if level == "all" else "AND l.level IN ('warning','error')"
    events = db.q(f"SELECT l.* FROM logs l LEFT JOIN productions p ON p.id=l.production_id "
                  f"WHERE (p.workspace_id=? OR (? AND l.production_id IS NULL)) {where} ORDER BY l.id DESC LIMIT 300",
                  (ws, admin))
    from .. import ops
    audit = ops.recent(60) if admin else []
    return page(request, "queue.html", tasks=tasks, events=events, level=level, audit=audit)


@app.post("/api/productions/{pid}/comments/{action}")
def api_comments(request: Request, pid: int, action: str):
    """Read / sort a video's comments, or draft replies. Drafts are never posted by the app."""
    from ..youtube import comments
    if not auth.owns(ws_id(request), "productions", pid):
        return bad("not found", 404)
    try:
        if action == "sync":
            n = comments.sync(pid)
            res = comments.analyse(pid)
            return ok(detail=f"{n} new comment(s); {res.get('analysed', 0)} sorted"
                             + (" (AI unavailable: only questions marked)" if res.get("fallback") else ""))
        if action == "drafts":
            return ok(detail=f"{comments.draft_replies(pid)} reply draft(s) written — copy one and reply on YouTube")
    except Exception as e:  # noqa: BLE001 - shown to the owner, nothing half-done is kept hidden
        return bad(f"Couldn't do that: {str(e)[:200]}")
    return bad("unknown action", 404)


@app.post("/api/comments/{cid}/dismiss")
def api_comment_dismiss(request: Request, cid: int):
    row = db.q1("SELECT production_id FROM video_comments WHERE id=?", (cid,))
    if not row or not auth.owns(ws_id(request), "productions", row["production_id"]):
        return bad("not found", 404)
    db.ex("UPDATE video_comments SET draft_status='dismissed', updated_at=? WHERE id=?", (db.iso(), cid))
    return ok()


@app.get("/providers", response_class=HTMLResponse)
def providers_page(request: Request):
    """Every AI service, local tool and platform API: usable now, free or paid, today's use, what happens on failure."""
    if not is_admin(request):
        raise HTTPException(403)
    from .. import provider_status
    return page(request, "providers.html", o=provider_status.overview())


@app.post("/api/ops/emergency-stop")
async def api_emergency_stop(request: Request):
    """Owner only: halt (or continue) all new work and publishing across every channel."""
    from .. import ops
    if not is_admin(request):
        return bad("Only the studio owner can use the emergency stop.", 403)
    data = await body(request)
    on = bool(data.get("on"))
    ops.set_stop(on, actor(request), str(data.get("reason") or ""))
    return ok(detail="Emergency stop is ON — nothing new starts and nothing is published." if on
              else "Emergency stop is off — work continues.")


@app.get("/schedule", response_class=HTMLResponse)
def schedule_page(request: Request):
    rows = db.q("SELECT s.* FROM schedules s LEFT JOIN channels c ON c.id=s.channel_id "
                "WHERE c.workspace_id=? OR (? AND s.channel_id IS NULL) ORDER BY s.id",
                (ws_id(request), int(is_admin(request))))
    from .. import capacity
    return page(request, "schedule.html", schedules=rows, timing=capacity.plan() if is_admin(request) else None,
                cadence=profile.cadence(), slots=settings.get("publish.slots"))


@app.post("/api/schedule/smart-timing")
def api_smart_timing(request: Request):
    """Owner only: set every channel's making and publish time from the measured plan."""
    from .. import capacity
    if not is_admin(request):
        return bad("Only the studio owner can change the timing.", 403)
    changed = capacity.apply(actor=actor(request))
    return ok(detail="; ".join(changed) if changed else "Already on the best timing — nothing to change")


@app.get("/analytics", response_class=HTMLResponse)
def analytics_page(request: Request, channel: str = "", sort: str = "new", kind: str = ""):
    from .. import channels as chmod
    from ..youtube import growth
    chans = chmod.all_channels(ws_id(request))
    for c in chans:
        c["connected"] = oauth.connected(c["id"])
        a = c.get("analytics") or {}
        t = a.get("totals") or {}
        c["summary"] = {"subs": (a.get("channel") or {}).get("subscriberCount"),
                        "views_total": (a.get("channel") or {}).get("viewCount"),
                        "videos": (a.get("channel") or {}).get("videoCount"),
                        "views_28": int(t.get("views") or 0), "hours_28": round((t.get("estimatedMinutesWatched") or 0) / 60, 1),
                        "subs_28": int(t.get("subscribersGained") or 0) - int(t.get("subscribersLost") or 0),
                        "fetched": a.get("fetched_at")}
    cid = _channel_arg(request, channel) or next((c["id"] for c in chans if c["connected"]), None) or \
        (chans[0]["id"] if chans else None)
    ch = next((c for c in chans if c["id"] == cid), None)
    rep = (ch or {}).get("analytics") or {}
    vids = list(rep.get("videos") or [])
    if kind in ("short", "long"):
        vids = [v for v in vids if v["short"] == (kind == "short")]
    if sort == "views":
        vids.sort(key=lambda v: -v["views"])
    daily = rep.get("daily") or []
    ctx: dict[str, Any] = {"channels": chans, "ch": ch, "rep": rep, "vids": vids, "sort": sort, "kind": kind,
                           "daily": daily, "peak": max([d["views"] for d in daily] + [1]), "tiers": growth.TIERS}
    if ch:
        ctx["lessons"] = db.q("SELECT * FROM lessons WHERE channel_id=? AND status IN ('active','off') ORDER BY "
                              "status, kind, id DESC LIMIT 20", (ch["id"],))
        ctx["learning_busy"] = bool(db.q1("SELECT 1 FROM tasks WHERE type='learning_review' AND status IN "
                                          "('pending','running')"))
    if is_admin(request):                          # platform costs: superadmin only
        ctx.update(usage=router.spend_by_provider(),
                   costs=db.q("SELECT substr(created_at,1,10) AS day, ROUND(SUM(cost_usd),4) AS cost, COUNT(*) AS calls "
                              "FROM ai_usage GROUP BY day ORDER BY day DESC LIMIT 30"),
                   yt_units=db.q("SELECT day, SUM(units) AS units FROM api_quota GROUP BY day ORDER BY day DESC LIMIT 14"))
    resp = page(request, "analytics.html", **ctx)
    return _with_cookie(resp, cid) if channel else resp


@app.post("/api/channels/{cid}/learn")
def api_channel_learn(cid: int):
    worker.enqueue("learning_review", {"channel_id": cid}, dedupe=True, max_attempts=1)
    return ok(detail="Reviewing this channel's results — lessons appear here in a minute")


@app.post("/api/lessons/{lid}/{action}")
def api_lesson(request: Request, lid: int, action: str):
    row = db.q1("SELECT l.id FROM lessons l JOIN channels c ON c.id=l.channel_id WHERE l.id=? AND c.workspace_id=?",
                (lid, ws_id(request)))
    if not row or action not in ("on", "off"):
        return bad("not found", 404)
    db.update("lessons", lid, {"status": "active" if action == "on" else "off", "updated_at": db.iso()})
    return ok()


@app.post("/api/channels/{cid}/analytics")
def api_channel_analytics(cid: int):
    from ..youtube import analytics as yta, growth
    if not oauth.connected(cid):
        return bad("Connect this channel to YouTube first.")
    try:
        rep = yta.channel_report(cid)
        growth.refresh(cid)
        yta.sync(cid)
    except Exception as e:
        return bad(f"Couldn't read this channel's analytics: {e}")
    return ok(detail=f"Updated: {len(rep['videos'])} videos")


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, tab: str = "ai"):
    voice = tts.current_voice()
    lang = profile.tts_language()
    all_voices = tts.all_voices() if tab == "voice" else []
    main_voices = [v for v in all_voices if v["lang"].startswith(lang) or v["id"] == voice.get("voice_id")]
    other_voices = [v for v in all_voices if v not in main_voices]
    from .. import channels as chmod
    yt_channels = chmod.all_channels(ws_id(request)) if tab == "youtube" else []
    for c in yt_channels:
        c["connected"] = oauth.connected(c["id"])
    from ..social import meta as _meta
    film_providers = film_usage = film_video = None
    if tab == "film":
        from ..film_studio import providers as film_pv
        film_providers, film_usage, film_video = film_pv.status_all(), film_pv.usage(), film_pv.video_budget()
        film_video["zerogpu"] = film_pv.health("hf_zerogpu")["detail"]
    return page(request, "settings.html", tab=tab, film_providers=film_providers, film_usage=film_usage, film_video=film_video, yt_channels=yt_channels, meta_ready=_meta.configured(),
                meta_redirect=_meta.REDIRECT_URI, meta_secret_set=settings.has_secret("meta_app_secret"), s=settings.all_settings(), secrets=settings.secret_status(),
                providers=providers.status_all() if tab == "ai" else [], provider_names=settings.PROVIDERS,
                ai_tasks=settings.AI_TASKS, voices=main_voices, other_voices=other_voices, channel_lang=profile.language(),
                voice=voice, kokoro_installed=tts.kokoro_installed(), voice_hi=tts.current_voice("Hindi"),
                voice_en=tts.current_voice("English"), audience_languages=settings.get("channel.audience_languages"),
                yt_configured=oauth.configured(), yt_connected=oauth.connected(), redirect_uri=oauth.REDIRECT_URI,
                feeds=db.q("SELECT * FROM feeds ORDER BY id"), music=sorted(p.name for p in config.MUSIC_DIR.glob("*")
                                                                            if p.suffix.lower() in (".mp3", ".wav", ".m4a", ".aac", ".flac")),
                ollama=sysinfo.ollama_local(settings.get("ai.ollama_host")), hw=sysinfo.hardware(),
                disk=sysinfo.disk_free_gb())


def media_owner_ok(request: Request, target: Path) -> bool:
    """Ownership from the file's REAL location (after resolving), never from the address as typed."""
    sess = getattr(request.state, "sess", None)
    if not sess:
        return False
    ws, admin = sess["workspace"]["id"], bool(sess["user"]["is_admin"])

    def first_part(base: Path) -> str | None:
        base = base.resolve()
        return target.relative_to(base).parts[0] if target.is_relative_to(base) else None
    if (p := first_part(config.PRODUCTIONS_DIR)) is not None:
        return p.isdigit() and auth.owns(ws, "productions", int(p))
    if (p := first_part(config.DATA_DIR / "channels")) is not None:
        return p.isdigit() and auth.owns(ws, "channels", int(p))
    if (p := first_part(config.DATA_DIR / "characters")) is not None:      # a channel's character library
        return p.startswith("channel_") and p[8:].isdigit() and auth.owns(ws, "channels", int(p[8:]))
    if (p := first_part(config.DATA_DIR / "workspaces")) is not None:
        return p == f"{ws:05d}"
    if first_part(config.SAMPLES_DIR) is not None:
        return admin                               # the operator's voice samples
    # shared, non-personal files: downloaded stock visuals and the bundled fonts/brand files
    return first_part(config.ASSET_CACHE_DIR) is not None or first_part(config.BRAND_DIR) is not None


@app.get("/media/{path:path}")
def media(request: Request, path: str):
    if ".." in Path(path).parts or "\\" in path:
        raise HTTPException(404)
    target = (config.DATA_DIR / path).resolve()
    if not target.is_file() or not media_owner_ok(request, target):
        raise HTTPException(404)
    mt = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
    return FileResponse(target, media_type=mt)


@app.get("/oauth/google/callback", response_class=HTMLResponse)
def oauth_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    if error:
        return page(request, "message.html", title="YouTube not connected", message=f"Google returned: {error}")
    try:
        ch = oauth.handle_callback(code, state)
    except oauth.AuthError as e:
        return page(request, "message.html", title="YouTube not connected", message=str(e), link="/channels")
    return page(request, "message.html", title="YouTube connected",
                message=f"Connected to channel “{ch.get('title')}”. Uploads for this studio channel now go there.",
                link=f"/channels/{ch.get('studio_channel_id')}?tab=youtube")


# ------------------------------------------------------------------ compliance (finance content)

@app.get("/compliance", response_class=HTMLResponse)
def compliance_page(request: Request, dataset: int | None = None):
    from ..finance import analysis as fin_analysis, audit as fin_audit, marketdata, rules as fin_rules
    datasets = marketdata.all_datasets()
    chosen = next((d for d in datasets if d["id"] == dataset), datasets[0] if datasets else None)
    dates = [b["trade_date"] for b in marketdata.daily_bars(chosen["id"])] if chosen and chosen["timeframe"] == "1d" else []
    episodes = db.q("SELECT id, kind, parent_id, privacy, title, status, compliance, created_at FROM productions "
                    "WHERE kind IN ('nifty_pivot','fib_lesson','nifty_short') ORDER BY id DESC LIMIT 40")
    for e in episodes:
        e["compliance"] = db.loads(e["compliance"], {}) or {}
    from ..finance import lessons as fin_lessons
    made = {}
    for r in db.q("SELECT id, status, audience, CAST(json_extract(episode, '$.facts.lesson_no') AS INTEGER) AS n "
                  "FROM productions WHERE kind='fib_lesson' ORDER BY id"):
        made.setdefault(r["n"], []).append(r)
    lesson_sched = db.q1("SELECT * FROM schedules WHERE task_type='fib_lesson_daily'")
    from ..finance import calendar as fin_cal
    now = marketdata.ist_now()
    session = fin_cal.session_status(now.date(), after_close=(now.hour, now.minute) >= marketdata.SESSION_CLOSE)
    freshness = []
    for tf in ("1d", "15m", "1h"):
        d = next((x for x in datasets if x["timeframe"] == tf and x["status"] != "invalid"), None)
        freshness.append({"tf": tf, "ds": d, "covers": bool(d and d["last_date"] and d["last_date"][:10] >= session["basis_session"])})
    upcoming = [(d.isoformat(), n) for d, n in sorted(fin_cal.HOLIDAYS.items()) if d >= now.date()][:4]
    daily_sched = db.q1("SELECT * FROM schedules WHERE task_type='nifty_daily_episode'")
    return page(request, "compliance.html", lessons=fin_lessons.LESSONS, lessons_made=made, lesson_sched=lesson_sched,
                session=session, freshness=freshness, upcoming=upcoming, daily_sched=daily_sched,
                audiences=profile.AUDIENCES, rules=fin_rules.all_rules(), sources=db.q("SELECT * FROM data_sources ORDER BY id"),
                datasets=datasets, chosen=chosen, dates=dates, modes=fin_analysis.MODES, episodes=episodes,
                audit_entries=fin_audit.entries(limit=80), chain=fin_audit.verify_chain(),
                lag_days=marketdata.EDUCATION_LAG_DAYS, s=settings.all_settings(),
                lag_cutoff=marketdata.add_days(marketdata.ist_now().date().isoformat(), -marketdata.EDUCATION_LAG_DAYS))


@app.post("/api/compliance/review")
async def api_compliance_review(request: Request):
    from ..finance import rules as fin_rules
    data = await body(request)
    try:
        fin_rules.add_review(str(data.get("rule_id")), str(data.get("reviewer", "")), str(data.get("decision", "")),
                             qualification=str(data.get("qualification", "")), conditions=str(data.get("conditions", "")),
                             notes=str(data.get("notes", "")), evidence_url=str(data.get("evidence_url", "")),
                             reviewed_on=str(data.get("reviewed_on", "")))
    except ValueError as e:
        return bad(str(e))
    return ok()


@app.post("/api/compliance/override")
async def api_owner_override(request: Request):
    """Record (or revoke) the owner's acceptance of open review-level risks. Critical checks are never overridden."""
    from ..finance import audit as fin_audit
    data = await body(request)
    if data.get("action") == "revoke":
        settings.set("compliance.owner_override", None)
        settings.set("compliance.unattended_publishing", False)
        fin_audit.record("owner_override_revoked", {}, actor="user")
        return {"ok": True, "message": "Override revoked; unattended public publishing is off"}
    statement = str(data.get("statement", "")).strip()
    if len(statement) < 10:
        return bad("Write a short statement of the risk you accept")
    override = {"active": True, "accepted_at": db.iso(), "accepted_by": "channel owner", "statement": statement[:500]}
    settings.set("compliance.owner_override", override)
    fin_audit.record("owner_override_accepted", override, actor="user")
    return {"ok": True, "message": "Override recorded in the audit log"}


@app.post("/api/compliance/recheck")
async def api_compliance_recheck(request: Request):
    from ..finance import rules as fin_rules
    data = await body(request)
    if not str(data.get("notes", "")).strip():
        return bad("Describe what you checked (source, date, any change).")
    fin_rules.mark_rechecked(str(data.get("rule_id")), str(data["notes"]), str(data.get("actor") or "user"))
    return ok()


@app.post("/api/datasources/{source_id}/licence")
async def api_licence(request: Request, source_id: str):
    from ..finance import marketdata
    data = await body(request)
    try:
        marketdata.record_licence(source_id, reference=str(data.get("reference", "")), holder=str(data.get("holder", "")),
                                  expiry=str(data.get("expiry", "")), evidence=str(data.get("evidence", "")),
                                  permits_public_video=bool(data.get("permits_public_video")),
                                  permits_monetization=bool(data.get("permits_monetization")),
                                  actor=str(data.get("holder") or "user"))
    except marketdata.DataError as e:
        return bad(str(e))
    return ok()


@app.post("/api/datasets/import")
async def api_dataset_import(request: Request):
    from ..finance import marketdata
    data = await body(request)
    raw = str(data.get("data", ""))
    try:
        text = base64.b64decode(raw.split(",", 1)[-1]).decode("utf-8-sig") if raw.startswith("data:") else raw
    except (ValueError, UnicodeDecodeError):
        return bad("Could not read the file as UTF-8 CSV.")
    if len(text) > 20_000_000:
        return bad("File too large.")
    try:
        res = marketdata.import_file(None, text=text, original_name=Path(str(data.get("name", "import.csv"))).name,
                                     source_id=str(data.get("source_id")), timeframe=str(data.get("timeframe", "1d")),
                                     data_nature=str(data.get("data_nature", "end_of_day")),
                                     retrieved_at_local=str(data.get("retrieved_at_local", "")),
                                     retrieved_by=str(data.get("retrieved_by", "")), notes=str(data.get("notes", "")))
    except marketdata.DataError as e:
        return bad(str(e))
    return ok(next=f"/compliance?dataset={res['dataset_id']}", detail=f"Imported: {res['status']} ({res['rows']} rows)")


@app.post("/api/lessons/next")
async def api_lesson_next(request: Request):
    from ..finance import lessons
    data = await body(request)
    audience = data.get("audience") if data.get("audience") in profile.AUDIENCES else "india"
    try:
        pid = lessons.create(audience=audience, fmt="short" if data.get("format") == "short" else "long", actor="user")
    except ValueError as e:
        return bad(str(e))
    return ok(next=f"/productions/{pid}")


@app.post("/api/episodes")
async def api_episode_create(request: Request):
    from ..finance import episode, marketdata
    data = await body(request)
    try:
        pid = episode.create(int(data.get("dataset_id")), str(data.get("basis_date")), str(data.get("mode")),
                             "short" if data.get("format") == "short" else "long",
                             audience=data.get("audience") if data.get("audience") in profile.AUDIENCES else "india")
    except (marketdata.DataError, ValueError, TypeError) as e:
        return bad(str(e))
    return ok(next=f"/productions/{pid}")


# ------------------------------------------------------------------ API: status

@app.get("/api/status")
def api_status(request: Request):
    ws, admin = ws_id(request), int(is_admin(request))
    running = db.q("SELECT t.id, t.type, t.production_id, t.locked_at, p.title, p.status AS pstatus FROM tasks t "
                   "LEFT JOIN productions p ON p.id=t.production_id WHERE t.status='running' AND "
                   "(p.workspace_id=? OR (? AND t.production_id IS NULL))", (ws, admin))
    pending = db.q1("SELECT COUNT(*) AS n FROM tasks t LEFT JOIN productions p ON p.id=t.production_id "
                    "WHERE t.status='pending' AND (p.workspace_id=? OR (? AND t.production_id IS NULL))",
                    (ws, admin))["n"]
    events = db.q("SELECT l.level, l.source, l.message, l.created_at, l.production_id FROM logs l "
                  "LEFT JOIN productions p ON p.id=l.production_id WHERE p.workspace_id=? OR "
                  "(? AND l.production_id IS NULL) ORDER BY l.id DESC LIMIT 15", (ws, admin))
    for e in events:
        e["when"] = _fmt_dt(e["created_at"])
    spend = router.month_spend()
    return {"running": running, "pending": pending, "events": events, "spend": round(spend, 4),
            "budget": settings.get("ai.monthly_budget_usd"),
            "awaiting": db.q1("SELECT COUNT(*) AS n FROM productions WHERE status='awaiting_approval' AND "
                              "workspace_id=?", (ws,))["n"]}


@app.get("/api/productions/{pid}/status")
def api_production_status(pid: int):
    p = db.q1("SELECT status, stage, error, updated_at FROM productions WHERE id=?", (pid,))
    if not p:
        raise HTTPException(404)
    return p


# ------------------------------------------------------------------ API: interview

@app.post("/api/interview/answer")
async def api_answer(request: Request):
    data = await body(request)
    keys = {q["key"] for q in profile.QUESTIONS} | {q["followup"]["key"] for q in profile.QUESTIONS if q.get("followup")} \
        | {"audience_age"}
    answers = profile.answers()
    for k, v in (data.get("answers") or {}).items():
        if k in keys:
            answers[k] = v
    settings.set("interview", answers)
    return ok(answers=answers)


VOICE_DEFAULTS = {"Hindi": ("kokoro", "hf_alpha"), "Hinglish": ("kokoro", "hf_alpha"), "English": ("kokoro", "am_michael")}


@app.post("/api/interview/complete")
async def api_complete(request: Request):
    a = profile.answers()
    missing = [q["key"] for q in profile.QUESTIONS if q["key"] not in a]
    if missing:
        return bad(f"Please answer: {', '.join(missing)}")
    settings.set("publish.mode", a.get("publish_mode", "approve_first"))
    settings.set("youtube.made_for_kids", a.get("audience_age") == "kids")
    styles = a.get("styles", [])
    settings.set("youtube.category_id", "23" if "funny" in styles else "27" if {"educational", "tutorials", "documentary"} & set(styles) else "22")
    lang = a.get("language_other") if a.get("language") == "Other" else a.get("language", "Hindi")
    settings.merge("channel.audience_languages", {"india": lang or "Hindi"})
    by_lang = settings.get("voice.by_language") or {}
    if lang in VOICE_DEFAULTS and lang not in by_lang:          # never overwrite a voice the user picked
        engine_id, voice_id = VOICE_DEFAULTS[lang]
        settings.merge("voice.by_language", {lang: {"engine": engine_id, "voice_id": voice_id}})
    settings.set("research.region", "IN" if lang in ("Hindi", "Hinglish") else settings.get("research.region"))
    if a.get("niche_mode") == "have_one" and a.get("niche") and not db.q1("SELECT id FROM niches WHERE source='user' AND name=?", (a["niche"][:80],)):
        db.insert("niches", {"name": a["niche"][:80], "description": a["niche"], "status": "approved", "source": "user",
                             "search_queries": db.dumps([a["niche"][:80]]), "created_at": db.iso(), "approved_at": db.iso()})
    settings.set("interview_complete", True)
    logs.event("info", "setup", "First-run interview completed: " + profile.summary_text())
    return ok(next="/niches")


# ------------------------------------------------------------------ API: niches & ideas

@app.post("/api/niches/research")
async def api_niche_research(request: Request):
    data = await body(request)
    text = str(data.get("candidates_raw", ""))
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    # A pasted brief or prompt (long, markdown headings, long sentences) is ONE niche, not one niche per line —
    # splitting it turned prompt headings like "## YOUR ROLE" into fake niches.
    if not data.get("candidates") and (len(text) > 400 or any(ln.startswith("#") or len(ln) > 120 for ln in lines)):
        title = next((ln.lstrip("#* ").strip() for ln in lines if ln.lstrip("#* ").strip()), "Custom niche")[:120]
        cands = [title]
    else:
        raw = data.get("candidates") or lines
        cands = [str(c).strip()[:120] for c in raw if str(c).strip()][:6]
    tid = worker.enqueue("niche_research", {"candidates": cands}, dedupe=True, max_attempts=2)
    return ok(task_id=tid)


@app.post("/api/niches/{nid}/assign")
async def api_niche_assign(request: Request, nid: int):
    """Approve a niche AND hand it to a channel (an existing one, or a new one made for it), optionally with a new
    video every day: each morning the channel's trend scan finds what is getting the most views in this niche and
    the day's video is an original one on that theme."""
    from .. import channels as chmod, ops, scheduler
    n = db.q1("SELECT * FROM niches WHERE id=?", (nid,))
    if not n:
        return bad("not found", 404)
    data = await body(request)
    ws = ws_id(request)
    target = str(data.get("channel") or "")
    daily = bool(data.get("daily"))
    try:
        if target == "new":
            cid = chmod.create({"name": n["name"][:80], "niche": n["name"], "sub_niche": (n["description"] or "")[:300],
                                "workflow": "auto", "language": data.get("language") or "Hindi",
                                "formats": data.get("formats") or "both", "auto_publish": False}, ws)
        elif target.isdigit() and auth.owns(ws, "channels", int(target)):
            cid = int(target)
            chmod.update(cid, {"niche": n["name"], "sub_niche": (n["description"] or "")[:300]}, actor=actor(request))
        elif target == "":
            cid = None
        else:
            return bad("Choose one of your channels.")
        if cid and daily:
            chmod.update(cid, {"schedule_enabled": True, "schedule_time": data.get("time") or "18:00",
                               "formats": data.get("formats") or "both", "status": "active"}, actor=actor(request))
    except (ValueError, TypeError) as e:
        return bad(str(e))
    db.update("niches", nid, {"status": "approved", "approved_at": db.iso(), "channel_id": cid})
    ops.audit(actor(request), "niche_assigned", channel_id=cid, detail={"niche": n["name"], "daily": daily})
    logs.event("info", "research", f"Niche approved: {n['name']}" + (f" → channel #{cid}" if cid else ""))
    if cid:
        scheduler.sync_channels()
        worker.enqueue("trend_research", {"channel_id": cid}, dedupe=True, max_attempts=2)   # today's viral themes
        worker.enqueue("channel_ideas", {"channel_id": cid, "count": 8}, dedupe=True, max_attempts=2)
        return ok(next=f"/channels/{cid}", detail=f"“{n['name']}” is now this channel's niche"
                  + (f" — a new video every day at {data.get('time') or '18:00'}" if daily else "")
                  + ". Finding what is popular in it now…")
    worker.enqueue("ideation", {"niche_id": nid, "count": 10, "workspace_id": ws}, dedupe=True, max_attempts=2)
    return ok(next=f"/ideas?channel=all&nid={nid}", detail=f"Researching ideas for “{n['name']}”…")


@app.post("/api/niches/{nid}/{action}")
def api_niche_action(request: Request, nid: int, action: str):
    n = db.q1("SELECT name FROM niches WHERE id=?", (nid,))
    if not n:
        return bad("not found", 404)
    if action in ("approve", "ideas"):
        if action == "approve":
            db.ex("UPDATE niches SET status='candidate' WHERE status='approved'")
            db.update("niches", nid, {"status": "approved", "approved_at": db.iso()})
            logs.event("info", "research", f"Niche approved: {n['name']}")
        # ideas for THIS niche, owned by this account and tied to no channel (pick a channel — or none — per video)
        worker.enqueue("ideation", {"niche_id": nid, "count": 10, "workspace_id": ws_id(request)},
                       dedupe=True, max_attempts=2)
        return ok(next=f"/ideas?channel=all&nid={nid}", detail=f"Researching ideas for “{n['name']}”…")
    if action == "reject":
        db.update("niches", nid, {"status": "rejected"})
        return ok()
    return bad("unknown action")


@app.post("/api/ideas/generate")
async def api_ideas(request: Request):
    data = await body(request)
    niche = db.q1("SELECT id FROM niches WHERE status='approved' ORDER BY approved_at DESC LIMIT 1")
    if not niche:
        return bad("Approve a niche first.")
    fmts = [f for f in ("short", "long") if data.get(f"fmt_{f}")] or \
        [f for f in data.get("formats", profile.formats()) if f in ("short", "long")] or profile.formats()
    tid = worker.enqueue("ideation", {"niche_id": niche["id"], "count": max(3, min(20, int(data.get("count", 10)))),
                                      "formats": fmts, "workspace_id": ws_id(request)}, dedupe=True, max_attempts=2)
    return ok(task_id=tid)


@app.post("/api/channels/{cid}/ideas")
async def api_channel_ideas(request: Request, cid: int):
    from .. import channels as chmod
    ch = chmod.get(cid)
    if not ch:
        return bad("not found", 404)
    data = await body(request)
    fmts = [f for f in ("long", "short") if data.get(f"fmt_{f}")] or chmod.formats(ch)
    tid = worker.enqueue("channel_ideas", {"channel_id": cid, "count": max(3, min(20, int(data.get("count") or 10))),
                                           "formats": fmts, "focus": str(data.get("focus") or "")[:300]},
                         dedupe=True, max_attempts=2)
    return ok(task_id=tid, detail=f"Generating ideas for {ch['name']}…")


@app.post("/api/channels/{cid}/trends")
async def api_channel_trends(request: Request, cid: int):
    """Scan what is popular in this story channel's niche now and add original ideas made from it."""
    from .. import channels as chmod
    from ..creative import trends
    ch = chmod.get(cid)
    if not trends.eligible(ch):
        return bad("trend research is for active channels (not the NIFTY data channel)")
    if not settings.has_secret("youtube_api_key"):
        return bad("Add a free YouTube Data API key under Settings → Credentials first.")
    tid = worker.enqueue("trend_research", {"channel_id": cid}, dedupe=True, max_attempts=2)
    return ok(task_id=tid, detail=f"Looking at what's popular for {ch['name']}…")


@app.post("/api/channels/{cid}/clear-queue")
def api_channel_clear_queue(request: Request, cid: int):
    """Remove every video of this channel that is approved and still WAITING to upload (never anything already on
    YouTube, uploading right now, or in review): pending upload jobs are cancelled and the videos marked rejected."""
    rows = db.q("SELECT id FROM productions WHERE channel_id=? AND status='approved' AND youtube_video_id IS NULL",
                (cid,))
    ids = [r["id"] for r in rows]
    if ids:
        marks = ",".join("?" * len(ids))
        db.ex(f"UPDATE tasks SET status='cancelled', updated_at=? WHERE type IN ('upload','social_upload') AND "
              f"status IN ('pending','paused','failed') AND production_id IN ({marks})", (db.iso(), *ids))
        db.ex(f"UPDATE productions SET status='rejected', error='removed from the upload queue', updated_at=? "
              f"WHERE id IN ({marks})", (db.iso(), *ids))
    from .. import ops
    ops.audit(actor(request), "upload_queue_cleared", channel_id=cid, detail={"productions": ids})
    logs.event("info", "publishing", f"Upload queue cleared for channel #{cid}: {len(ids)} waiting video(s) removed")
    return ok(detail=f"Removed {len(ids)} waiting video(s) from the upload queue")


@app.post("/api/channels/{cid}/remake")
async def api_channel_remake(request: Request, cid: int):
    """Trending-story remakes on/off (one long + one Short a day, each retelling today's most-viewed story idea), or
    'find' today's story now (adds today's long and Short ideas without starting the videos)."""
    from ..creative import remake
    data = await body(request)
    if data.get("action") in ("find", "make"):
        if not settings.has_secret("youtube_api_key"):
            return bad("First add a free YouTube Data API key: Settings → Credentials → YouTube Data API key.")
        tid = worker.enqueue("trend_remake", {"channel_id": cid, "make": data.get("action") == "make"},
                             dedupe=True, max_attempts=1)
        return ok(task_id=tid, detail="Finding today's top story and writing our version (about 1 minute). "
                  "Both videos then start making by themselves — refresh this page to follow them.")
    try:
        res = remake.enable(cid, bool(data.get("on")), times=str(data.get("times") or "") or None,
                            actor=actor(request))
    except ValueError as e:
        return bad(str(e))
    return ok(detail=("Trending-story remakes on: a long video at " + res["schedule_time"].replace(", ", " and its Short at ")
                      if res["trend_remake"] else "Trending-story remakes off"))


@app.post("/api/topics/{tid}/{action}")
async def api_topic(request: Request, tid: int, action: str):
    t = db.q1("SELECT * FROM topics WHERE id=?", (tid,))
    if not t:
        return bad("not found", 404)
    if action in ("video", "long", "short", "both"):
        from .. import jobs
        if not plans.can(ws_id(request), "create"):
            return bad(f"“{plans.FEATURES['create']}” isn't enabled for your account.")
        data = await body(request)
        cid, no_upload = t.get("channel_id"), False
        if not cid:                                  # researched-niche idea: the chosen channel, or none (just make it)
            pick = str(data.get("channel_id") or "none")
            if pick.isdigit():
                cid = int(pick)
                if not auth.owns(ws_id(request), "channels", cid):
                    return bad("channel not found", 404)
            else:
                cid, no_upload = _general_channel(ws_id(request)), True
                if not cid:
                    return bad("Create a channel first.")
        try:
            if data.get("voice_id"):
                plans.require(ws_id(request), "voice_clone")
            res = jobs.create(cid, "", idea_id=tid, fmt=None if action == "video" else action, no_upload=no_upload,
                              use_cast=bool(data.get("use_cast")) if not t.get("channel_id") else None,
                              voice_id=data.get("voice_id") or None)
        except (ValueError, plans.LimitExceeded) as e:
            return bad(str(e))
        pids = res.get("production_ids") or []
        return ok(next=f"/productions/{pids[0]}" if pids else "/queue")
    if action in ("save", "unsave"):
        db.update("topics", tid, {"saved": int(action == "save"), "updated_at": db.iso()})
        return ok(detail="Saved" if action == "save" else "Removed from saved")
    if action == "variations":
        if not t.get("channel_id"):
            return bad("This idea is not assigned to a channel.")
        worker.enqueue("channel_ideas", {"channel_id": t["channel_id"], "count": 4, "formats": [t["format"]],
                                         "focus": f"variations of: {t['title']} — {(t.get('summary') or t.get('angle') or '')[:200]}"},
                       max_attempts=2)
        return ok(detail="Generating 4 variations…")
    if action == "restore":
        db.update("topics", tid, {"status": "idea", "updated_at": db.iso()})
        return ok()
    if action in ("approve", "reject"):
        db.update("topics", tid, {"status": "approved" if action == "approve" else "rejected", "updated_at": db.iso()})
        return ok()
    if action in ("produce", "produce_international"):
        pid = pipeline.create(tid, audience="international" if action == "produce_international" else "india")
        return ok(next=f"/productions/{pid}")
    return bad("unknown action")


# ------------------------------------------------------------------ API: productions

@app.post("/api/productions/selftest")
async def api_selftest(request: Request):
    data = await body(request)
    fmt = data.get("format") if data.get("format") in ("short", "long") else "short"
    pid = pipeline.create(fmt=fmt, sample=True,
                          audience=data.get("audience") if data.get("audience") in profile.AUDIENCES else "india")
    return ok(next=f"/productions/{pid}")


@app.post("/api/productions/{pid}/approve")
async def api_approve(request: Request, pid: int):
    data = await body(request)
    if not plans.can(ws_id(request), "publish"):
        return bad(f"“{plans.FEATURES['publish']}” isn't enabled for your account.")
    return _approve(pid, data.get("privacy", "private"), data.get("publish_at_local"), who=actor(request))


def _approve(pid: int, privacy: str, publish_at_local: Any, who: str = "user") -> JSONResponse:
    if privacy not in ("private", "unlisted", "public", "scheduled"):
        return bad("invalid privacy")
    publish_at = None
    if privacy == "scheduled":
        try:
            local = datetime.fromisoformat(str(publish_at_local))
            publish_at = db.iso(local.astimezone())
        except (TypeError, ValueError):
            return bad("Pick a valid date and time for scheduled publishing.")
        if publish_at <= db.iso_in(15 * 60):
            return bad("Scheduled time must be at least 15 minutes in the future.")
    if privacy in ("public", "scheduled", "unlisted") and not settings.get("youtube.audit_passed"):
        return bad("Your Google Cloud project must pass the YouTube API audit before public/scheduled/unlisted uploads "
                   "(otherwise YouTube locks them private). Choose 'private' for now, or update Settings › YouTube.")
    try:
        pipeline.approve(pid, privacy=privacy, publish_at=publish_at, by=who)
    except pipeline.NeedsAttention as e:
        return bad(str(e))
    return ok()


@app.post("/api/productions/{pid}/reject")
def api_reject(pid: int):
    p = db.q1("SELECT topic_id FROM productions WHERE id=?", (pid,))
    pipeline.save(pid, status="rejected")
    if p and p["topic_id"]:
        db.update("topics", p["topic_id"], {"status": "idea", "updated_at": db.iso()})
    return ok()


@app.post("/api/productions/{pid}/shorts")
async def api_make_shorts(request: Request, pid: int):
    from ..finance import shorts as fin_shorts
    await body(request)
    try:
        made = fin_shorts.create_for(pid, actor="user")
    except ValueError as e:
        return bad(str(e))
    return {"ok": True, "created": made,
            "message": f"{len(made)} Short(s) queued" if made else "No new Shorts: every eligible segment already has one, "
                                                                     "or no self-contained verified segment fits 60 seconds"}


@app.get("/api/productions/{pid}/shorts/manifest")
def api_shorts_manifest(pid: int):
    from ..finance import shorts as fin_shorts
    fin_shorts.write_manifest(pid)
    return fin_shorts.manifest(pid)


@app.post("/api/productions/{pid}/retry")
async def api_retry(request: Request, pid: int):
    data = await body(request)
    stage = data.get("stage")
    p = pipeline.load(pid)
    if p["status"] in ("uploading",):
        return bad("Upload in progress.")
    if p["status"] in ("approved",) and not stage:
        worker.enqueue("upload", {"production_id": pid}, production_id=pid, max_attempts=8, dedupe=True)
        return ok()
    pipeline.reset_to_stage(pid, stage if stage in pipeline.STAGES else (p["stage"] or "research"))
    return ok()


@app.post("/api/productions/{pid}/self-review")
async def api_self_review(request: Request, pid: int):
    from .. import selfreview
    r = selfreview.review(pid)
    if r["result"] in ("skipped", "waiting", "error"):
        return bad(f"Still waiting: {r.get('why')}")
    return ok(**r)


@app.post("/api/productions/{pid}/metadata")
async def api_metadata(request: Request, pid: int):
    data = await body(request)
    p = pipeline.load(pid)
    if p["status"] in ("uploading", "uploaded"):
        return bad("Already uploaded — edit metadata in YouTube Studio.")
    pkg = p["package"]
    title = str(data.get("title", pkg.get("title") or p.get("title") or "")).replace("<", "").replace(">", "").strip()[:100]
    if len(title) < 5:
        return bad("Title is too short.")
    tags = [t.strip().replace("<", "").replace(">", "")[:30] for t in str(data.get("tags", "")).split(",") if t.strip()]
    desc = str(data.get("final_description", pkg.get("final_description", ""))).replace("<", "").replace(">", "")
    if len(desc.encode()) > 5000:
        return bad("Description exceeds YouTube's 5000-byte limit.")
    pkg.update({"title": title, "tags": tags[:20], "final_description": desc})
    pipeline.save(pid, package=pkg, title=title)
    return ok()


# ------------------------------------------------------------------ API: queue & schedules

@app.post("/api/tasks/{tid}/{action}")
def api_task(tid: int, action: str):
    if action == "retry":
        worker.retry(tid)
    elif action == "cancel":
        worker.cancel(tid)
    else:
        return bad("unknown action")
    return ok()


@app.post("/api/schedules/{sid}")
async def api_schedule(request: Request, sid: int):
    from .. import scheduler
    data = await body(request)
    s = db.q1("SELECT s.*, c.workspace_id AS ws FROM schedules s LEFT JOIN channels c ON c.id=s.channel_id "
              "WHERE s.id=?", (sid,))
    if not s or (s["ws"] != ws_id(request) and not (s["channel_id"] is None and is_admin(request))):
        return bad("not found", 404)
    s.pop("ws", None)
    if data.get("run_now"):
        worker.enqueue(s["task_type"], db.loads(s["payload"], {}), schedule_id=sid, dedupe=True)
        return ok()
    fields: dict[str, Any] = {}
    if "enabled" in data:
        fields["enabled"] = 1 if data["enabled"] else 0
    if s["kind"] == "daily" and data.get("time_of_day"):
        hh, _, mm = str(data["time_of_day"]).partition(":")
        if not (hh.isdigit() and mm.isdigit() and int(hh) < 24 and int(mm) < 60):
            return bad("time must be HH:MM")
        fields["time_of_day"] = f"{int(hh):02d}:{int(mm):02d}"
    if s["kind"] == "interval" and data.get("interval_minutes"):
        fields["interval_minutes"] = max(15, int(data["interval_minutes"]))
    s.update(fields)
    fields["next_run_at"] = scheduler.next_run(s)
    db.update("schedules", sid, fields)
    return ok()


# ------------------------------------------------------------------ API: settings & secrets

SETTABLE = {
    "ai.default_provider", "ai.fallback_provider", "ai.task_providers", "ai.models", "ai.anthropic_effort",
    "ai.monthly_budget_usd", "ai.on_budget_exceeded", "ai.prices", "ai.gemini_tier", "ai.ollama_host", "ai.ollama_num_ctx",
    "research.sources", "research.region", "research.max_page_fetch", "research.youtube_daily_unit_budget",
    "research.contact",
    "visuals.order", "visuals.enabled", "visuals.prefer_video", "visuals.local_sd_url", "visuals.gemini_image_model",
    "visuals.gemini_image_price", "visuals.cloudflare_account_id", "render.film_look", "film_studio.enabled",
    "film_studio.max_retries_per_shot", "film_studio.video_shots", "film_studio.video_clips_per_run", "brand", "render.preset", "render.crf", "render.intermediate_preset", "render.intermediate_crf", "render.parallel_clips", "render.transition", "render.music_file",
    "render.music_license", "render.music_volume", "youtube.privacy_default", "youtube.category_id",
    "youtube.upload_captions", "youtube.made_for_kids", "youtube.audit_passed", "youtube.disclose_tts", "publish.mode",
    "publish.slots", "production.max_active", "production.short_seconds", "production.long_minutes",
    "production.min_topic_score", "production.auto_pick_topics",
    "compliance.public_publishing_enabled", "compliance.unattended_publishing", "compliance.finance_lint_all",
    "shorts.enabled", "shorts.per_episode", "nifty.daily_episode", "nifty.daily_audience", "nifty.require_intraday",
    "compliance.auto_private_upload",
}


@app.post("/api/settings")
async def api_settings(request: Request):
    data = await body(request)
    changed = []
    for k, v in data.items():
        if k not in SETTABLE:
            return bad(f"setting {k!r} cannot be changed here")
        if k == "ai.monthly_budget_usd":
            v = max(0.0, float(v))
        if k in ("ai.default_provider", "ai.fallback_provider") and v not in settings.PROVIDERS:
            return bad("unknown provider")
        if k == "shorts.per_episode":
            try:
                v = int(v)
            except (TypeError, ValueError):
                return bad("Shorts per episode must be a number from 0 to 6")
            if not 0 <= v <= 6:
                return bad("Shorts per episode must be a number from 0 to 6")
        if k == "film_studio.video_shots" and v not in ("key", "all", "none"):
            return bad("Real-video shots must be key, all or none")
        if k == "film_studio.video_clips_per_run":
            try:
                v = int(v)
            except (TypeError, ValueError):
                return bad("Real-video clips per day must be a whole number from 0 to 100")
            if not 0 <= v <= 100:
                return bad("Real-video clips per day must be a whole number from 0 to 100")
        if k == "nifty.daily_audience" and v not in profile.AUDIENCES:
            return bad("unknown audience")
        if k == "publish.mode" and v not in ("approve_first", "auto_after_validation"):
            return bad("invalid publish mode")
        if k == "publish.slots":
            if not isinstance(v, dict):
                return bad("publishing times must be lists of HH:MM")
            for fmt_key, times in v.items():
                if fmt_key not in ("short", "long") or not isinstance(times, list) or not times or \
                        not all(re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(t)) for t in times):
                    return bad(f"{'Shorts' if fmt_key == 'short' else 'Long-form'} times must be HH:MM, e.g. 18:30, 20:00")
        if k == "compliance.unattended_publishing" and v and not (data.get("compliance.public_publishing_enabled")
                                                                   or settings.get("compliance.public_publishing_enabled")):
            return bad("Enable public publishing (after review) before unattended publishing.")
        if k.startswith("compliance.") and k != "compliance.finance_lint_all":
            from ..finance import audit as fin_audit
            fin_audit.record("compliance_setting_changed", {"setting": k, "value": v}, actor="user")
        if k == "render.music_file" and v:
            p = (config.MUSIC_DIR / Path(str(v)).name)
            if not p.exists():
                return bad("music file not found in data/music")
            v = str(p)
        if isinstance(v, dict) and isinstance(settings.get(k), dict) and k not in ("ai.prices",):
            merged = settings.get(k)
            merged.update(v)
            v = merged
        settings.set(k, v)
        changed.append(k)
    return ok(changed=changed)


@app.post("/api/secrets/{name}")
async def api_secret(request: Request, name: str):
    if name not in settings.SECRETS or name in ("google_refresh_token",):
        return bad("unknown secret")
    data = await body(request)
    value = str(data.get("value", "")).strip()
    if not value:
        settings.delete_secret(name)
        return ok(set=False)
    if len(value) > 500 or any(c.isspace() for c in value):
        return bad("That doesn't look like a valid key.")
    settings.set_secret(name, value)
    logs.event("info", "settings", f"Credential saved to Keychain: {settings.SECRETS[name]['label']}")
    return ok(set=True)


@app.post("/api/secrets/{name}/reveal")
def api_secret_reveal(name: str):
    """Hand one saved key back to the signed-in platform admin so they can copy it (Settings › Credentials).
    Admin-only through ADMIN_ONLY; a POST so the CSRF check applies. The value is never logged or cached."""
    if name not in settings.SECRETS or name in ("google_refresh_token",):
        return bad("unknown secret")
    value = settings.secret(name)
    if not value:
        return bad("This key is not saved yet.", 404)
    logs.event("info", "settings", f"Credential shown for copying: {settings.SECRETS[name]['label']}")
    resp = ok(value=value)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.post("/api/providers/{pid}/test")
def api_provider_test(pid: str):
    from pydantic import BaseModel

    class Ping(BaseModel):
        reply: str

    if pid not in settings.PROVIDERS:
        return bad("unknown provider")
    prov = providers.get(pid)
    available, why = prov.available()
    if not available:
        return bad(why)
    from ..ai.schema import provider_schema
    try:
        res = prov.complete_json("Reply with JSON only.", 'Return {"reply": "ok"}.', provider_schema(Ping), 400)
        router._record("connection_test", res, pid, prov.model(), True, None, 0)
    except providers.ProviderError as e:
        return bad(str(e))
    return ok(detail=f"{res.model} replied ({res.input_tokens} in / {res.output_tokens} out tokens, ${res.cost_usd:.5f})")


@app.get("/api/providers/{pid}/models")
def api_provider_models(pid: str):
    if pid not in settings.PROVIDERS:
        return bad("unknown provider")
    return ok(models=providers.get(pid).list_models())


@app.post("/api/ollama/check")
async def api_ollama_check(request: Request):
    data = await body(request)
    model = str(data.get("model", "")).strip()
    if not MODEL_NAME.fullmatch(model):
        return bad("Enter a model name like qwen3.5:9b")
    name, _, tag = model.partition(":")
    tag = tag or "latest"
    try:
        man = net.get_json(f"https://registry.ollama.ai/v2/library/{name}/manifests/{tag}",
                           headers={"Accept": "application/vnd.docker.distribution.manifest.v2+json"})
    except net.FetchError:
        return bad(f"Model {model!r} was not found in the Ollama library.")
    size = sum(l.get("size", 0) for l in man.get("layers", []))
    return ok(model=f"{name}:{tag}", size_gb=round(size / 1e9, 2), fit=sysinfo.model_fits(size))


@app.post("/api/ollama/pull")
async def api_ollama_pull(request: Request):
    data = await body(request)
    model = str(data.get("model", "")).strip()
    if not MODEL_NAME.fullmatch(model):
        return bad("invalid model name")
    host = settings.get("ai.ollama_host").rstrip("/")
    try:
        httpx.get(host + "/api/tags", timeout=3)
    except httpx.HTTPError:
        return bad("Ollama is not running. Install it (brew install ollama, or the app from ollama.com) and start it.")
    tid = worker.enqueue("ollama_pull", {"model": model}, dedupe=True, max_attempts=2)
    return ok(task_id=tid)


# ------------------------------------------------------------------ API: voice

@app.post("/api/voice/kokoro")
async def api_kokoro(request: Request):
    data = await body(request)
    variant = data.get("variant", "int8")
    if variant not in tts.KOKORO_MODELS:
        return bad("unknown variant")
    tid = worker.enqueue("kokoro_download", {"variant": variant}, dedupe=True, max_attempts=2)
    return ok(task_id=tid)


@app.get("/api/voice/piper")
def api_piper_catalog(lang: str = ""):
    cat = tts.piper_catalog()
    out = []
    for key, v in sorted(cat.items()):
        code = v["language"]["code"]
        if lang and not code.lower().startswith(lang.lower()):
            continue
        size = sum(f["size_bytes"] for f in v["files"].values())
        out.append({"key": key, "language": f"{v['language']['name_english']} ({code})", "quality": v["quality"],
                    "speakers": v["num_speakers"], "size_mb": round(size / 1e6)})
    return ok(voices=out)


@app.get("/api/voice/piper/{key}/card")
def api_piper_card(key: str):
    try:
        return ok(**tts.piper_card(key))
    except (KeyError, net.FetchError) as e:
        return bad(str(e))


@app.post("/api/voice/piper/{key}/download")
def api_piper_download(key: str):
    if key not in tts.piper_catalog():
        return bad("unknown voice")
    tid = worker.enqueue("piper_download", {"voice": key}, dedupe=True, max_attempts=2)
    return ok(task_id=tid)


@app.post("/api/voice/select")
async def api_voice_select(request: Request):
    data = await body(request)
    match = next((v for v in tts.all_voices() if v["engine"] == data.get("engine") and v["id"] == data.get("voice_id")), None)
    if not match:
        return bad("voice not installed")
    speed = max(0.7, min(1.4, float(data.get("speed", 1.0))))
    lang = data.get("language")
    if lang in ("Hindi", "English"):
        settings.merge("voice.by_language", {lang: {"engine": match["engine"], "voice_id": match["id"], "speed": speed}})
    else:
        settings.merge("voice", {"engine": match["engine"], "voice_id": match["id"], "speed": speed})
    return ok(voice=tts.current_voice(lang))


@app.post("/api/voice/sample")
async def api_voice_sample(request: Request):
    data = await body(request)
    try:
        path = tts.sample(str(data.get("engine")), str(data.get("voice_id")))
    except KeyError as e:
        return bad(str(e))
    return ok(url=media_url(str(path)) + f"?t={int(datetime.now().timestamp())}")


# ------------------------------------------------------------------ API: YouTube, analytics, feeds, brand

@app.post("/api/youtube/client")
async def api_yt_client(request: Request):
    data = await body(request)
    try:
        info = oauth.save_client(str(data.get("json", "")))
    except oauth.AuthError as e:
        return bad(str(e))
    return ok(**info)


@app.post("/api/youtube/connect")
def api_yt_connect():
    try:
        return ok(url=oauth.auth_url())
    except oauth.AuthError as e:
        return bad(str(e))


@app.post("/api/youtube/disconnect")
def api_yt_disconnect():
    oauth.disconnect()
    return ok()


@app.post("/api/analytics/sync")
def api_analytics_sync():
    return ok(task_id=worker.enqueue("analytics_sync", {}, dedupe=True))


@app.post("/api/feeds")
async def api_feeds(request: Request):
    data = await body(request)
    if data.get("delete"):
        db.ex("DELETE FROM feeds WHERE id=?", (int(data["delete"]),))
        return ok()
    url = str(data.get("url", "")).strip()
    if not url.startswith(("http://", "https://")) or not net.is_public_url(url):
        return bad("Enter a public http(s) feed URL.")
    try:
        _, text = net.get_text(url, respect_robots=False)
        import feedparser
        feed = feedparser.parse(text)
        if not feed.entries:
            return bad("No feed items found at that URL.")
    except net.FetchError as e:
        return bad(str(e))
    db.ex("INSERT OR IGNORE INTO feeds(url,title,enabled,created_at) VALUES(?,?,1,?)",
          (url, feed.feed.get("title", url)[:200], db.iso()))
    return ok()


@app.post("/api/upload/{kind}")
async def api_upload(request: Request, kind: str):
    """Small file uploads (logo / music) sent as base64 JSON."""
    data = await body(request)
    name = Path(str(data.get("name", "file"))).name
    raw = base64.b64decode(str(data.get("data", "")).split(",")[-1] or b"", validate=False)
    if kind == "logo":
        if len(raw) > 5_000_000:
            return bad("Logo must be under 5 MB.")
        from io import BytesIO
        from PIL import Image
        try:
            img = Image.open(BytesIO(raw)).convert("RGBA")
        except Exception:
            return bad("Not an image.")
        dest = config.BRAND_DIR / "logo.png"
        img.save(dest)
        settings.merge("brand", {"logo_path": str(dest)})
        return ok(url=media_url(str(dest)))
    if kind == "music":
        if len(raw) > 40_000_000 or Path(name).suffix.lower() not in (".mp3", ".wav", ".m4a", ".aac", ".flac"):
            return bad("Music must be mp3/wav/m4a/aac/flac under 40 MB.")
        dest = config.MUSIC_DIR / name
        dest.write_bytes(raw)
        return ok(name=name)
    return bad("unknown upload kind")


# ------------------------------------------------------------------ channels (multi-channel studio)

def _channel_arg(request: Request, channel: str | int | None) -> int | None:
    """?channel=N wins; otherwise the channel last chosen in the selector (cookie); 0/'all' = every channel."""
    from .. import channels
    raw = channel if channel not in (None, "") else request.cookies.get("channel", "")
    if str(raw) in ("0", "all", ""):
        return None
    try:
        cid = int(raw)
    except ValueError:
        return None
    ch = channels.get(cid)
    return cid if ch and ch["workspace_id"] == ws_id(request) else None


def _with_cookie(resp: HTMLResponse, cid: int | None) -> HTMLResponse:
    resp.set_cookie("channel", str(cid or 0), samesite="strict", httponly=True, max_age=365 * 86400,
                    secure=config.SECURE_COOKIES)
    return resp


@app.get("/channels", response_class=HTMLResponse)
def channels_page(request: Request):
    from .. import channels
    rows = channels.all_channels(ws_id(request))
    for c in rows:
        c["counts"] = channels.counts(c["id"])
        c["connected"] = oauth.connected(c["id"])
        steps = [s for s in channel_checklist(c) if not s.get("optional")]
        c["setup_done"], c["setup_total"] = sum(s["done"] for s in steps), len(steps)
    return page(request, "channels.html", channels=rows, workflows=channels.WORKFLOWS, styles=channels.STYLES,
                languages=channels.LANGUAGES)


def _channel_art(cid: int) -> dict[str, str]:
    folder = config.DATA_DIR / "channels" / f"{cid:04d}" / "branding"
    return {k: media_url(str(folder / f)) + f"?v={int((folder / f).stat().st_mtime)}"
            for k, f in (("banner", "banner_2560x1440.jpg"), ("avatar", "profile_800x800.png")) if (folder / f).exists()}


def _meta_connected(cid: int) -> bool:
    from ..social import meta
    return meta.connected(cid)


def _social_ctx(cid: int) -> dict[str, Any]:
    from ..social import meta
    return {"meta_ready": meta.configured(), "meta_on": meta.connected(cid), "meta_pages": meta.pending_pages(cid),
            "meta_redirect": meta.REDIRECT_URI,
            "social_posts": db.q("SELECT s.*, p.title FROM social_posts s JOIN productions p ON p.id=s.production_id "
                                 "WHERE s.channel_id=? ORDER BY s.id DESC LIMIT 20", (cid,))}


def channel_checklist(ch: dict[str, Any]) -> list[dict[str, Any]]:
    """The setup steps of one channel, each with whether it's done and where to do it."""
    from ..creative import characters
    cid = ch["id"]
    connected = oauth.connected(cid)
    sched_on = bool(ch.get("schedule_enabled")) if ch["workflow"] != "nifty_daily" else bool(db.q1(
        "SELECT 1 FROM schedules WHERE task_type='nifty_daily_episode' AND enabled=1 AND channel_id=?", (cid,)))
    made = db.q1("SELECT COUNT(*) AS n FROM productions WHERE channel_id=?", (cid,))["n"]
    published = db.q1("SELECT COUNT(*) AS n FROM productions WHERE channel_id=? AND youtube_video_id IS NOT NULL",
                      (cid,))["n"]
    ys = ch.get("youtube_status") or {}
    steps = [
        {"name": "Link your YouTube channel", "done": bool(ch.get("youtube_expected_id") or ch.get("youtube_channel_id")),
         "detail": "Paste the channel's @handle or link so uploads can only ever go to that channel.",
         "href": f"/channels/{cid}?tab=youtube", "action": "Link channel"},
        {"name": "Connect YouTube (one Google sign-in)", "done": connected,
         "detail": "Google requires the owner to approve uploads once: click Connect and choose this channel. "
                   "After that, uploads are automatic.", "href": f"/channels/{cid}?tab=youtube", "action": "Connect"},
        {"name": "Niche, style and language", "done": bool(ch.get("niche") and ch.get("styles") and ch.get("language")),
         "detail": f"{ch.get('niche') or '—'} · {', '.join(ch.get('styles') or []) or 'no styles'} · {ch.get('language')}",
         "href": f"/channels/{cid}?tab=settings", "action": "Edit"},
        {"name": "Audience" + (" (made for kids)" if ch.get("made_for_kids") else ""), "done": bool(ch.get("audience")),
         "detail": ch.get("audience") or "Who watches it — used to pitch every script.",
         "href": f"/channels/{cid}?tab=settings", "action": "Edit"},
        {"name": "Daily video schedule", "done": sched_on,
         "detail": (f"New video at {ch.get('schedule_time')} on the chosen days" if sched_on and ch["workflow"] != "nifty_daily"
                    else "NIFTY episode at 3:40 PM on trading days" if sched_on else "Off — videos are only made when you ask."),
         "href": "/schedule" if ch["workflow"] == "nifty_daily" else f"/channels/{cid}?tab=settings", "action": "Set schedule"},
        {"name": "Publishing", "done": bool(ch.get("auto_publish")) or not ch.get("uploads_enabled"),
         "detail": ("Uploads switched off" if not ch.get("uploads_enabled") else
                    f"Automatic, {ch.get('publish_privacy')}" + (f", goes public at {ch['publish_time']}" if ch.get("publish_time") else "")
                    if ch.get("auto_publish") else "You approve each video before it's uploaded."),
         "href": f"/channels/{cid}?tab=youtube", "action": "Choose"},
    ]
    if ch["workflow"] == "animated_story":
        n = len(characters.for_channel(cid, include_draft=False))
        steps.append({"name": "Characters", "done": n > 0, "detail": f"{n} recurring character(s)",
                      "href": f"/channels/{cid}?tab=characters", "action": "Characters"})
    steps += [
        {"name": "First video", "done": made > 0, "detail": f"{made} made, {published} on YouTube",
         "href": f"/channels/{cid}", "action": "Create video"},
        {"name": "Also publish on Facebook & Instagram (optional)", "done": _meta_connected(cid),
         "detail": "Connect a Facebook Page and its Instagram professional account; Shorts become Reels.",
         "href": f"/channels/{cid}?tab=social", "action": "Connect", "optional": True},
        {"name": "Phone-verify the YouTube channel (optional)", "done": ys.get("long_uploads") == "allowed",
         "detail": "Needed for videos over 15 minutes and custom thumbnails.", "href": "https://www.youtube.com/verify",
         "action": "Verify", "optional": True},
    ]
    return steps


def _remake_offer(ch: dict) -> bool:
    from ..creative import remake
    return remake.can_offer(ch)


def _remake_status(ch: dict) -> dict | None:
    from ..creative import remake
    return remake.status(ch["id"]) if remake.can_offer(ch) else None


@app.get("/channels/{cid:int}", response_class=HTMLResponse)
def channel_page(request: Request, cid: int, tab: str = "overview"):
    from .. import channels
    from ..creative import characters
    ch = channels.get(cid)
    if not ch:
        raise HTTPException(404)
    chars = characters.for_channel(cid, include_all=True)
    recent = db.q("SELECT id, title, format, kind, status, stage, updated_at, youtube_video_id, parent_id, error "
                  "FROM productions WHERE channel_id=? ORDER BY id DESC LIMIT 12", (cid,))
    from .. import learning
    from ..creative import news
    from ..youtube import doctor, experiments, growth
    resp = page(request, "channel.html", ch=ch, counts=channels.counts(cid), connected=oauth.connected(cid), tiers=growth.TIERS,
                oauth_ready=oauth.configured(), characters=chars, productions=recent, tab=tab,
                workflows=channels.WORKFLOWS, styles=channels.STYLES, languages=channels.LANGUAGES,
                options=characters.OPTIONS, voices=sorted({v for vs in characters.VOICES.values() for v in vs}),
                ideas_n=db.q1("SELECT COUNT(*) AS n FROM topics WHERE channel_id=? AND status IN ('idea','approved')",
                              (cid,))["n"], checklist=channel_checklist(ch), art=_channel_art(cid),
                ypp_status=growth.status(ch), readiness=growth.policy_readiness(cid), ypp_rules=growth.RULES,
                diagnosis=doctor.diagnose(cid), experiments=experiments.results(cid, news.is_news(ch)),
                weekly=learning.latest_weekly(cid), remake_offer=_remake_offer(ch), queued_n=db.q1("SELECT COUNT(*) AS n FROM productions WHERE channel_id=? AND status='approved' AND youtube_video_id IS NULL", (cid,))["n"], remake=_remake_status(ch), yt_key=settings.has_secret("youtube_api_key"),
                kv=kahaani_pages.section(ch) if tab == 'settings' else None, **_social_ctx(cid))
    return _with_cookie(resp, cid)


@app.post("/api/channels/{cid}/monetization-status")
async def api_channel_ypp_status(request: Request, cid: int):
    """The owner records what YouTube decided (no API reports a Partner Program decision)."""
    from ..youtube import growth
    if not auth.owns(ws_id(request), "channels", cid):
        return bad("not found", 404)
    data = await body(request)
    try:
        growth.set_owner_status(cid, str(data.get("status") or ""), actor(request))
    except ValueError as e:
        return bad(str(e))
    return ok(detail="Saved")


@app.post("/api/channels/{cid}/growth-doctor")
def api_channel_doctor(request: Request, cid: int):
    from ..youtube import doctor
    if not auth.owns(ws_id(request), "channels", cid):
        return bad("not found", 404)
    res = doctor.apply(cid)
    return ok(detail=f"{len(res['findings'])} finding(s); applied: {', '.join(res['applied']) or 'nothing needed'}")


@app.post("/api/channels/{cid}/weekly-review")
def api_channel_weekly(request: Request, cid: int):
    from .. import learning
    if not auth.owns(ws_id(request), "channels", cid):
        return bad("not found", 404)
    r = learning.weekly_report(cid)
    return ok(detail=f"Weekly review: {r.get('counts') or r.get('skipped')}")


@app.post("/api/channels")
async def api_channel_create(request: Request):
    from .. import channels, scheduler
    try:
        data = await body(request)
        if data.get("schedule_enabled") and not plans.can(ws_id(request), "schedules"):
            return bad(f"“{plans.FEATURES['schedules']}” isn't enabled for your account.")
        plans.check(ws_id(request), "channel")
        info = channels.lookup_youtube(data["youtube"]) if str(data.get("youtube") or "").strip() else None
        cid = channels.create(data, ws_id(request))
        if info:
            channels.link_youtube(cid, info["id"])
    except (ValueError, TypeError, plans.LimitExceeded) as e:
        return bad(str(e))
    scheduler.sync_channels()
    logs.event("info", "channels", f"Channel #{cid} created")
    return ok(next=f"/channels/{cid}?tab=setup")


@app.post("/api/channels/{cid}")
async def api_channel_update(request: Request, cid: int):
    from .. import channels, scheduler
    if not channels.get(cid):
        return bad("not found", 404)
    data = await body(request)
    if data.get("schedule_enabled") and not plans.can(ws_id(request), "schedules"):
        return bad(f"“{plans.FEATURES['schedules']}” isn't enabled for your account.")
    detail = None
    try:
        status = data.pop("status", None)
        if status == "paused":                         # stop making videos for this channel (queue held too)
            n = channels.pause_generation(cid, actor=actor(request))["held"]
            detail = "Video making paused" + (f" — {n} video(s) in progress will wait" if n else "")
        elif status == "active":
            n = channels.resume_generation(cid, actor=actor(request))["resumed"]
            detail = "Video making started" + (f" — {n} held video(s) carry on" if n else "")
        elif status is not None:
            raise ValueError("status must be active or paused")
        if data:
            channels.update(cid, data, actor=actor(request))
    except (ValueError, TypeError) as e:
        return bad(str(e))
    scheduler.sync_channels()
    return ok(**({"detail": detail} if detail else {}))


@app.post("/api/channels/lookup")
async def api_channel_lookup(request: Request):
    from .. import channels
    try:
        info = channels.lookup_youtube(str((await body(request)).get("youtube") or ""))
    except Exception as e:
        return bad(str(e))
    return ok(channel=info, detail=f"Found “{info['title']}” ({info['handle']}) · {info['subscribers']} subscribers · "
                                   f"{info['videos']} videos")


@app.post("/api/channels/{cid}/delete")
def api_channel_delete(request: Request, cid: int):
    from .. import channels, scheduler
    try:
        res = channels.remove(cid)
    except ValueError as e:
        return bad(str(e))
    scheduler.sync_channels()
    return ok(detail=f"Channel removed — {res['videos_kept']} video(s) kept in your library", next="/channels")


@app.post("/api/channels/{cid}/youtube/{action}")
async def api_channel_youtube(request: Request, cid: int, action: str):
    from .. import channels
    if not channels.get(cid):
        return bad("not found", 404)
    if action == "link":
        try:
            info = channels.link_youtube(cid, str((await body(request)).get("youtube") or ""))
        except Exception as e:
            return bad(str(e))
        return ok(detail=f"Locked to “{info['title']}” ({info['handle']}). Now click Connect and pick that channel.")
    try:
        if action == "connect":
            if not plans.can(ws_id(request), "publish"):
                return bad(f"“{plans.FEATURES['publish']}” isn't enabled for your account.")
            return ok(url=oauth.auth_url(cid))
        if action == "disconnect":
            oauth.disconnect(cid)
            db.ex("UPDATE channels SET youtube_channel_id=NULL, youtube_status='{}', youtube_title=CASE WHEN "
                  "youtube_expected_id IS NULL THEN NULL ELSE youtube_title END WHERE id=?", (cid,))
            return ok()
        if action == "verify":
            info = oauth.verify_destination(cid)
            return ok(detail=f"Uploads for this studio channel go to “{info.get('title')}” ({info.get('id')}).")
    except oauth.AuthError as e:
        return bad(str(e))
    return bad("unknown action")


@app.post("/api/channels/{cid}/create")
async def api_channel_job(request: Request, cid: int):
    from .. import jobs
    data = await body(request)
    try:
        plans.require(ws_id(request), "create")
        res = jobs.create(cid, str(data.get("request") or ""), idea_id=data.get("idea_id") or None,
                          fmt=data.get("format") or None)
    except ValueError as e:
        return bad(str(e))
    pids = res.get("production_ids") or []
    plan = res.get("plan") or {}
    detail = (f"Queued: {plan.get('content_type')} · {plan.get('format')} · {plan.get('language')} "
              f"({'animated story' if plan.get('animated') else 'researched video'})") if plan else "Daily episode queued"
    return ok(production_ids=pids, task_id=res.get("task_id"), detail=detail,
              next=f"/productions/{pids[0]}" if pids else "/queue")


@app.post("/api/channels/{cid}/growth")
def api_channel_growth(cid: int):
    from ..youtube import growth
    try:
        m = growth.refresh(cid)
    except Exception as e:
        from ..youtube.analytics import offline_error
        if offline_error(e):
            return bad("No internet connection right now — connect and click Refresh again. (Automatic refreshes "
                       "retry every 15 minutes while offline.)")
        return bad(f"Couldn't read this channel's numbers: {e}")
    return ok(detail=f"{m['subscribers']} subscribers · {m['watch_hours_12m']} watch hours · "
                     f"{m['shorts_views_90d']:,} Shorts views (90 days)")


@app.post("/api/channels/{cid}/branding")
def api_channel_branding(cid: int):
    from ..creative import branding
    branding.make_all(cid)
    return ok(detail="Channel art created")


@app.post("/api/channels/{cid}/plan")
async def api_channel_plan(request: Request, cid: int):
    """Preview how a request will be interpreted, without queuing anything."""
    from .. import channels, jobs
    if not channels.get(cid):
        return bad("not found", 404)
    return ok(plan=jobs.plan_for(cid, str((await body(request)).get("request") or "")))


@app.post("/api/channels/{cid}/characters")
async def api_character_create(request: Request, cid: int):
    from .. import channels
    from ..creative import characters
    if not channels.get(cid):
        return bad("not found", 404)
    data = await body(request)
    name = str(data.get("name") or "").strip()
    if not name:
        return bad("character name is required")
    voice = None
    if data.get("voice_id"):
        voice = {"engine": "sarvam", "voice_id": str(data["voice_id"]), "pace": 1.0}
    charid = characters.create(cid, name, data.get("design") or {}, role=str(data.get("role") or ""),
                               personality=str(data.get("personality") or ""),
                               catchphrases=[s.strip() for s in str(data.get("catchphrases") or "").split(",") if s.strip()],
                               relationships=str(data.get("relationships") or ""), rules=str(data.get("rules") or ""),
                               voice=voice)
    return ok(id=charid)


@app.post("/api/characters/{charid}/{action}")
def api_character_action(charid: int, action: str):
    from ..creative import characters
    c = characters.get(charid)
    if not c:
        return bad("not found", 404)
    if action in ("approve", "retire"):
        db.update("characters", charid, {"status": "approved" if action == "approve" else "retired",
                                         "updated_at": db.iso()})
        return ok()
    if action == "redraw":
        characters.render_reference(charid)
        return ok()
    return bad("unknown action")


@app.post("/api/productions/{pid}/job/{action}")
def api_job_control(pid: int, action: str):
    from .. import jobs
    if not db.q1("SELECT id FROM productions WHERE id=?", (pid,)):
        return bad("not found", 404)
    try:
        if action == "pause":
            return ok(detail="Paused" if jobs.pause(pid) else "Nothing queued to pause (a running stage finishes first)")
        if action == "resume":
            return ok(detail="Resumed" if jobs.resume(pid) else "Nothing paused")
        if action == "cancel":
            jobs.cancel(pid)
            return ok(detail="Cancelled")
        if action == "retry":
            jobs.retry(pid)
            return ok(detail="Retrying from the failed stage")
        if action == "shorts":
            from ..creative import workflow
            p = pipeline.load(pid)
            if p.get("kind") != "story" or p["format"] != "long" or p["status"] in ("queued",) or not p["timeline"]:
                return bad("Shorts can be cut from a finished long animated episode")
            return ok(detail=f"{len(workflow.make_shorts(pid))} Short(s) queued")
    except ValueError as e:
        return bad(str(e))
    return bad("unknown action")


# ------------------------------------------------------------------ create, upload & edit

@app.get("/create", response_class=HTMLResponse)
@app.get("/edit", response_class=HTMLResponse)
def create_page(request: Request, media: str = "", channel: str = "", voice: str = ""):
    from .. import channels as chmod
    ws = ws_id(request)
    chosen = [int(x) for x in media.split(",") if x.isdigit()]
    picked = [m for m in (uploads_mod().get(i, ws) for i in chosen) if m]
    recent = db.q("SELECT * FROM media WHERE workspace_id=? AND status='ready' ORDER BY id DESC LIMIT 30", (ws,))
    lim = plans.limits(ws)
    from ..ai import videogen
    return page(request, "create.html", mode="edit" if request.url.path == "/edit" else "create",
                videogen=videogen.estimate(),
                channels=chmod.all_channels(ws), ch=chmod.get(_channel_arg(request, channel)), picked=picked,
                recent=recent, limits=lim, accept=",".join(sorted(e for ex in uploads_mod().KINDS.values() for e in ex)),
                my_voices=_my_voices(ws), voice_pick=voice)


def uploads_mod():
    from .. import uploads
    return uploads


@app.post("/api/media/upload")
async def api_media_upload(request: Request):
    """Streamed upload: the request body is the file itself (no size-limited JSON/base64)."""
    from urllib.parse import unquote
    up = uploads_mod()
    name = "".join(ch for ch in unquote(request.headers.get("x-filename", "")) if ch.isprintable())[:255]
    if not name:
        return bad("missing file name")
    if not plans.can(ws_id(request), "upload_edit"):
        return bad(f"“{plans.FEATURES['upload_edit']}” isn't enabled for your account.")
    ch = request.headers.get("x-channel", "")
    channel_id = int(ch) if ch.isdigit() and auth.owns(ws_id(request), "channels", int(ch)) else None
    try:
        m = await up.save_stream(ws_id(request), request.state.sess["user"]["id"], name, request.stream(), channel_id)
    except (up.UploadError, plans.LimitExceeded) as e:
        return bad(str(e))
    return ok(media={k: m.get(k) for k in ("id", "kind", "original_name", "size_bytes", "duration", "width", "height",
                                          "has_audio")}, duplicate=bool(m.get("duplicate")))


def _general_channel(ws: int, language: str = "English") -> int | None:
    """Where a channel-less video is made: the account's hidden download-only holder — never a real channel,
    so a stand-alone video is not filed under (or styled like) the kids or the market channel."""
    from .. import channels as chmod
    return chmod.holder(ws)


# ------------------------------------------------------------------ my voice (cloned voices)

def _my_voices(ws: int) -> list[dict[str, Any]]:
    from ..media import voiceclone
    return voiceclone.list_for(ws) if plans.can(ws, "voice_clone") else []


@app.get("/voices", response_class=HTMLResponse)
def voices_page(request: Request):
    from ..media import voiceclone
    ws = ws_id(request)
    rows = voiceclone.list_for(ws)
    busy = {(db.loads(t["payload"], {}) or {}).get("voice_id") for t in
            db.q("SELECT payload FROM tasks WHERE type='voice_preview' AND status IN ('pending','running')")}
    for v in rows:
        prev = voiceclone.folder(ws, v["id"]) / "preview.wav"
        v["sample_url"] = media_url(v["sample_path"])
        v["preview_url"] = media_url(str(prev)) + f"?v={int(prev.stat().st_mtime)}" if prev.exists() else None
        v["previewing"] = v["id"] in busy
    return page(request, "voices.html", voices=rows, engine=voiceclone.status(), consent=voiceclone.CONSENT,
                allowed=plans.can(ws, "voice_clone"))


@app.post("/api/voices")
async def api_voice_add(request: Request):
    from ..media import voiceclone
    ws = ws_id(request)
    if not plans.can(ws, "voice_clone"):
        return bad(f"“{plans.FEATURES['voice_clone']}” isn't enabled for your account.")
    data = await body(request)
    try:
        raw = base64.b64decode(str(data.get("data") or "").split(",")[-1] or b"", validate=False)
        vid = voiceclone.add(ws, request.state.sess["user"]["id"], str(data.get("name") or ""),
                             str(data.get("language") or ""), raw, str(data.get("filename") or ""),
                             data.get("consent") is True)
    except (voiceclone.VoiceError, ValueError) as e:
        return bad(str(e))
    worker.enqueue("voice_preview", {"voice_id": vid}, dedupe=True, max_attempts=2)
    return ok(voice_id=vid)


@app.post("/api/voices/{vid}/{action}")
def api_voice_action(request: Request, vid: int, action: str):
    from ..media import voiceclone
    if not voiceclone.get(vid, ws_id(request)):
        return bad("not found", 404)
    if action == "preview":
        worker.enqueue("voice_preview", {"voice_id": vid}, dedupe=True, max_attempts=2)
        return ok()
    if action == "delete":
        voiceclone.delete(ws_id(request), vid)
        return ok()
    return bad("unknown action")


@app.post("/api/create")
async def api_create(request: Request):
    """One entry point for the Create and Upload & Edit pages."""
    from .. import jobs
    from ..editing import workflow as editing
    data = await body(request)
    ws = ws_id(request)
    req = str(data.get("request") or "").strip()[:40_000]
    fmt = data.get("format") or None
    media_ids = [int(x) for x in data.get("media_ids") or [] if str(x).isdigit()]
    cid = int(data["channel_id"]) if str(data.get("channel_id") or "").isdigit() else None
    if str(data.get("channel_id") or "") == "none":
        data["no_upload"] = True
    if cid and not auth.owns(ws, "channels", cid):
        return bad("channel not found", 404)
    try:
        plans.require(ws, "upload_edit" if media_ids else "create")
        if data.get("ai_video"):
            plans.require(ws, "ai_video")
        if data.get("voice_id"):
            plans.require(ws, "voice_clone")
        if media_ids:
            shorts = data.get("shorts") if isinstance(data.get("shorts"), dict) else None
            pid = editing.create(ws, req, media_ids, channel_id=cid, fmt=fmt, user_id=request.state.sess["user"]["id"],
                                 voice_id=data.get("voice_id") or None, shorts=shorts)
            if shorts is not None:
                return ok(production_ids=[pid], next=f"/shorts/{pid}", detail="Finding the best moments…")
            return ok(production_ids=[pid], next=f"/productions/{pid}", detail="Edit job started")
        if not req:
            return bad("Describe the video you want, or add files to edit.")
        if not cid:                                  # no channel picked: a general-purpose one, never the NIFTY slot
            cid = _general_channel(ws, editing.output_language(req, None))
            if not cid:
                return bad("Create a channel first.")
        if data.get("ai_video"):
            from ..ai import videogen
            est = videogen.estimate()
            if not est["enabled"]:
                return bad("AI video is switched off — the platform admin can enable it under AI agents & tools.")
            if not est["fits_cap"]:
                return bad(f"This job's AI clips (~${est['usd']:.2f}) would pass the monthly cap "
                           f"(${est['spent_this_month']:.2f} of ${est['cap']:.2f} used).")
        res = jobs.create(cid, req, fmt=fmt, no_upload=bool(data.get("no_upload")), ai_video=bool(data.get("ai_video")),
                          use_cast=bool(data["use_cast"]) if "use_cast" in data else None,
                          voice_id=data.get("voice_id") or None)
    except (ValueError, plans.LimitExceeded) as e:
        return bad(str(e))
    pids = res.get("production_ids") or []
    return ok(production_ids=pids, next=f"/productions/{pids[0]}" if pids else "/queue", detail="Video job started")


@app.get("/shorts", response_class=HTMLResponse)
def shorts_page(request: Request, media: str = ""):
    """AI Shorts clipper: upload one long video, get its best moments as vertical clips with posting details."""
    from .. import channels as chmod
    from ..editing import clipper
    ws = ws_id(request)
    picked = next((m for m in (uploads_mod().get(int(x), ws) for x in media.split(",") if x.isdigit())
                   if m and m["kind"] == "video"), None)
    recent = db.q("SELECT * FROM media WHERE workspace_id=? AND status='ready' AND kind='video' ORDER BY id DESC LIMIT 30",
                  (ws,))
    jobs = db.q("SELECT id, title, status, stage, created_at, json_array_length(package, '$.clips') AS n FROM productions "
                "WHERE workspace_id=? AND kind='edit' AND json_extract(request, '$.mode')='shorts' ORDER BY id DESC LIMIT 20",
                (ws,))
    return page(request, "shorts.html", channels=chmod.all_channels(ws), recent=recent, picked=picked, jobs=jobs,
                limits=plans.limits(ws), lengths=clipper.LENGTH_LABELS, languages=chmod.LANGUAGES,
                accept=",".join(sorted(uploads_mod().KINDS["video"])), allowed=plans.can(ws, "upload_edit"))


@app.get("/shorts/{pid}", response_class=HTMLResponse)
def shorts_job_page(request: Request, pid: int):
    job = pipeline.load(pid)
    req = db.loads(job.get("request"), {}) or {}
    if job.get("kind") != "edit" or req.get("mode") != "shorts":
        return RedirectResponse(f"/productions/{pid}", status_code=303)
    stages, _, _ = pipeline.stages_for("edit")
    sources = [m for m in (uploads_mod().get(i, ws_id(request)) for i in db.loads(job.get("source_media"), []) or []) if m]
    clips = shorts_clips(job) if job["package"].get("clips") else []
    return page(request, "shorts_job.html", p=job, opts=req.get("shorts") or {}, stages=stages, clips=clips,
                source=sources[0] if sources else None, active=job["status"] not in pipeline.TERMINAL,
                ready=sum(1 for c in clips if c["has_video"]),
                events=db.q("SELECT * FROM logs WHERE production_id=? ORDER BY id DESC LIMIT 12", (pid,)))


@app.get("/uploads", response_class=HTMLResponse)
def uploads_page(request: Request, kind: str = "", q: str = ""):
    ws = ws_id(request)
    where, args = ["workspace_id=?", "status='ready'"], [ws]
    if kind in uploads_mod().KINDS:
        where.append("kind=?"); args.append(kind)
    if q.strip():
        where.append("original_name LIKE ?"); args.append(f"%{q.strip()}%")
    rows = db.q(f"SELECT * FROM media WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT 200", tuple(args))
    for r in rows:
        r["used_by"] = db.q("SELECT id, title, kind, status FROM productions WHERE workspace_id=? AND "
                            "EXISTS (SELECT 1 FROM json_each(productions.source_media) WHERE value=?) ORDER BY id DESC",
                            (ws, r["id"]))
        r["transcribed"] = r["transcript"] is not None
    return page(request, "uploads.html", media=rows, kind=kind, q=q, kinds=list(uploads_mod().KINDS))


@app.post("/api/media-files/{mid}/delete")
def api_media_delete(request: Request, mid: int):
    try:
        uploads_mod().delete(mid, ws_id(request))
    except uploads_mod().UploadError as e:
        return bad(str(e))
    return ok(detail="Original deleted (videos made from it are kept)")


@app.get("/media-files/{mid}")
def media_file(request: Request, mid: int, download: int = 0):
    m = uploads_mod().get(mid, ws_id(request))
    if not m or not Path(m["path"]).is_file():
        raise HTTPException(404)
    return FileResponse(m["path"], media_type=mimetypes.guess_type(m["path"])[0] or "application/octet-stream",
                        filename=m["original_name"] if download else None,
                        content_disposition_type="attachment" if download else "inline")


# ------------------------------------------------------------------ downloads (real files only)

DOWNLOADS = {"video": ("video_path", "mp4"), "srt": ("srt_path", "srt"), "thumbnail": ("thumbnail_path", "jpg")}


def outputs_of(p: dict[str, Any]) -> list[dict[str, Any]]:
    """Every downloadable file of a production that exists on disk right now."""
    out = []
    for key, (col, ext) in DOWNLOADS.items():
        path = p.get(col)
        if path and Path(path).is_file():
            out.append({"variant": key, "label": {"video": "Video", "srt": "Subtitles (.srt)",
                                                   "thumbnail": "Thumbnail"}[key],
                        "size": Path(path).stat().st_size, "path": path})
    ep = p.get("episode") if isinstance(p.get("episode"), dict) else db.loads(p.get("episode"), {}) or {}
    res = (ep.get("output") or (ep.get("outputs") or [None])[0]) if p.get("kind") in ("edit", "edit_clip") else None
    if res and res.get("clean_video") and Path(res["clean_video"]).is_file():
        out.insert(1, {"variant": "clean", "label": "Video without burned-in text",
                       "size": Path(res["clean_video"]).stat().st_size, "path": res["clean_video"]})
    if res and res.get("details") and Path(res["details"]).is_file():
        out.append({"variant": "details", "label": "Titles, captions & hashtags (.txt)",
                    "size": Path(res["details"]).stat().st_size, "path": res["details"]})
    return out


def safe_filename(text: str | None, fallback: str, limit: int = 60) -> str:
    """A download name that keeps every script intact (Hindi vowel signs too) and drops only unsafe characters."""
    import unicodedata
    keep = "".join(ch for ch in (text or "") if ch in " -_" or unicodedata.category(ch)[0] in "LMN")
    return re.sub(r"\s+", " ", keep).strip()[:limit].strip() or fallback


def shorts_clips(job: dict[str, Any]) -> list[dict[str, Any]]:
    """Every clip of a Shorts job in rank order (clip 1 is the job itself), with its details and files."""
    rows = [job] + [pipeline.load(r["id"]) for r in db.q(
        "SELECT id FROM productions WHERE parent_id=? AND kind='edit_clip' "
        "ORDER BY CAST(json_extract(episode, '$.output_index') AS INTEGER), id", (job["id"],))]
    plan = job["package"].get("clips") or []
    out = []
    for i, p in enumerate(rows):
        clip = (p.get("package") or {}).get("clip") or (plan[i] if i < len(plan) else None)
        if not clip:
            continue
        files = outputs_of(p) if p.get("video_path") else []
        out.append({"p": p, "clip": clip, "files": files,
                    "has_video": any(f["variant"] == "video" for f in files)})
    return out


def shorts_pack(job: dict[str, Any]) -> Path:
    """One ZIP with every finished clip: video, clean video, captions, cover and posting details, plus a CSV index."""
    import csv
    import io
    import zipfile
    import time
    clips = [c for c in shorts_clips(job) if c["has_video"]]
    if not clips:
        raise HTTPException(404, "No finished clips yet.")
    folder = config.PRODUCTIONS_DIR / f"{job['id']:05d}"
    for old in folder.glob("shorts-*.zip"):          # left behind by an interrupted download
        if time.time() - old.stat().st_mtime > 3600:
            old.unlink(missing_ok=True)
    dest = folder / f"shorts-{secrets.token_hex(4)}.zip"
    index = io.StringIO()
    w = csv.writer(index)
    w.writerow(["rank", "score", "file", "start", "end", "seconds", "youtube_title", "youtube_description", "youtube_tags",
                "instagram_caption", "facebook_caption", "why"])
    with zipfile.ZipFile(dest, "w") as z:
        for n, c in enumerate(clips, 1):
            folder = f"{n:02d} - {safe_filename(c['clip']['platforms']['youtube']['title'], 'clip', 50)}"
            for f in c["files"]:
                fname = {"video": "short.mp4", "clean": "short (no text).mp4", "srt": "captions.srt",
                         "thumbnail": "cover.jpg", "details": "details.txt"}.get(f["variant"])
                if fname:
                    z.write(f["path"], f"{folder}/{fname}", compress_type=zipfile.ZIP_DEFLATED
                            if fname.endswith((".srt", ".txt")) else zipfile.ZIP_STORED)
            pl = c["clip"]["platforms"]
            w.writerow([n, c["clip"]["score"], f"{folder}/short.mp4", c["clip"]["start"], c["clip"]["end"],
                        c["clip"]["seconds"], pl["youtube"]["title"], pl["youtube"]["description"],
                        ", ".join(pl["youtube"]["tags"]), pl["instagram"]["caption"], pl["facebook"]["caption"],
                        c["clip"]["reason"]])
        z.writestr("clips.csv", "\ufeff" + index.getvalue(), compress_type=zipfile.ZIP_DEFLATED)
    return dest


@app.get("/download/{pid}/{variant}")
def download(pid: int, variant: str):
    p = pipeline.load(pid)
    if variant == "pack" and p["package"].get("clips"):          # every clip of a Shorts job in one ZIP
        from starlette.background import BackgroundTask
        z = shorts_pack(p)
        return FileResponse(z, media_type="application/zip", filename=f"{safe_filename(p.get('title'), 'shorts')}.zip",
                            background=BackgroundTask(z.unlink, missing_ok=True))
    f = next((o for o in outputs_of(p) if o["variant"] == variant), None)
    if not f:
        raise HTTPException(404, "This file doesn't exist (yet). Check the job status.")
    safe = safe_filename(p.get("title"), f"video-{pid}")
    ext = Path(f["path"]).suffix
    suffix = {"clean": " (no text)", "srt": "", "thumbnail": " thumbnail", "details": " details"}.get(variant, "")
    return FileResponse(f["path"], media_type=mimetypes.guess_type(f["path"])[0] or "application/octet-stream",
                        filename=f"{safe}{suffix}{ext}")


# ------------------------------------------------------------------ publishing

@app.get("/productions/{pid}/cast", response_class=HTMLResponse)
def film_cast_page(request: Request, pid: int):
    from ..film_studio import casting
    p = pipeline.load(pid)
    if p.get("kind") != "film":
        return RedirectResponse(f"/productions/{pid}", status_code=303)
    refs = casting.latest(pid, ws_id(request))
    busy = {(db.loads(t["payload"], {}) or {}).get("ref_id") for t in
            db.q("SELECT payload FROM tasks WHERE type='film_ref' AND status IN ('pending','running') AND production_id=?",
                 (pid,))}
    rows = []
    for (kind, key), r in sorted(refs.items(), key=lambda kv: (kv[0][0] != "character", kv[0][1])):
        r["url"] = media_url(r.get("file_path")) if r.get("file_path") else None
        r["approved_url"] = media_url((r.get("approved") or {}).get("file_path")) if r.get("approved") else None
        r["busy"] = r["id"] in busy
        rows.append(r)
    return page(request, "film_cast.html", p=p, refs=rows, missing=casting.missing(pid, ws_id(request)),
                fields=casting.BIBLE_FIELDS)


@app.post("/api/productions/{pid}/cast/{rid}/{action}")
async def api_film_cast(request: Request, pid: int, rid: int, action: str):
    from ..film_studio import casting, store
    ws = ws_id(request)
    r = db.q1("SELECT * FROM film_refs WHERE id=? AND workspace_id=? AND production_id=?", (rid, ws, pid))
    if not r and action != "continue":
        return bad("not found", 404)
    data = await body(request)
    if action in ("approve", "reject"):
        if action == "approve" and not (r.get("file_path") and Path(r["file_path"]).exists()):
            return bad("This picture isn't made yet.")
        store.set_ref_status(rid, ws, "approved" if action == "approve" else "rejected")
        detail = "Approved" if action == "approve" else "Rejected — regenerate it with new direction"
    elif action == "regenerate":
        new = casting.new_version(rid, ws, description=data.get("description"), notes=str(data.get("notes") or ""),
                                  bible={k.removeprefix("bible."): v for k, v in data.items() if k.startswith("bible.")})
        worker.enqueue("film_ref", {"production_id": pid, "ref_id": new, "workspace_id": ws},
                       production_id=pid, max_attempts=3)
        return ok(detail="Making a new version — about a minute; earlier versions are kept")
    elif action == "continue":
        detail = "Nothing to continue"
    else:
        return bad("unknown action")
    p = pipeline.load(pid)
    if not casting.missing(pid, ws) and p["status"] == "needs_review" and p["stage"] == "cast":
        pipeline.save(pid, status="queued", error=None)
        worker.enqueue("production", {"production_id": pid}, production_id=pid, max_attempts=3, dedupe=True)
        detail += " — whole cast approved, filming continues"
    return ok(detail=detail)


# ------------------------------------------------------------------ Photorealistic Film Studio (opt-in)

def _studio_guard(request: Request) -> HTMLResponse | None:
    from .. import film_studio
    if film_studio.enabled(ws_id(request)):
        return None
    return page(request, "message.html", title="Film Studio is switched off",
                message="The Photorealistic Film Studio isn't switched on for this account. The platform admin can "
                        "switch it on under Settings → Film Studio and grant it under Users & website.")


@app.get("/film-studio", response_class=HTMLResponse)
def film_studio_page(request: Request):
    if (off := _studio_guard(request)):
        return off
    from ..film_studio import providers as fpv, store as fstore
    ws = ws_id(request)
    films = db.q("SELECT id, title, status, stage, error, created_at, updated_at FROM productions WHERE workspace_id=? "
                 "AND kind='film' ORDER BY id DESC LIMIT 50", (ws,))
    for f in films:
        f["summary"] = fstore.summary(f["id"], ws)
    quota = {p["id"]: p for p in fpv.status_all() if p["id"] in ("cloudflare_flux", "hf_zerogpu", "kokoro")}
    return page(request, "film_studio.html", films=films, quota=quota)


@app.post("/api/film-studio/new")
async def api_film_new(request: Request):
    from .. import channels as chmod, film_studio
    from ..creative import film
    from ..creative import request as reqmod
    ws = ws_id(request)
    try:
        film_studio.require(ws)
        plans.require(ws, "create")
        plans.check(ws, "video")
    except (film_studio.StudioOff, ValueError) as e:
        return bad(str(e))
    data = await body(request)
    text = str(data.get("text") or "").strip()[:40_000]
    if len(text) < 20:
        return bad("Write an idea (a few sentences) or paste a screenplay.")
    holder = chmod.holder(ws)
    plan = reqmod.plan(text, {"language": data.get("language") or None}, None)
    plan.update({"request": text, "no_upload": True, "use_cast": False})
    pid = film.create(holder, text, plan=plan, actor="user")
    return ok(next=f"/film-studio/{pid}", detail="Film started")


@app.get("/film-studio/{pid}", response_class=HTMLResponse)
def film_studio_film(request: Request, pid: int):
    if (off := _studio_guard(request)):
        return off
    from ..film_studio import casting, edit as fedit, providers as fpv, store as fstore
    ws = ws_id(request)
    p = pipeline.load(pid)
    if p.get("kind") != "film":
        return RedirectResponse(f"/productions/{pid}", status_code=303)
    shots = fstore.shots(pid, ws)
    for s in shots:
        take = db.q1("SELECT * FROM film_takes WHERE id=?", (s["current_take"],)) if s.get("current_take") else None
        st = db.loads((take or {}).get("settings"), {}) or {}
        src = (take or {}).get("file_path")
        s["thumb"] = media_url(st.get("keyframe") or (src if src and not src.endswith(".mp4") else None))
        s["video"] = media_url(src) if src and src.endswith(".mp4") else None
        s["takes_n"] = db.q1("SELECT COUNT(*) AS n FROM film_takes WHERE shot_id=?", (s["id"],))["n"]
    scenes: dict[int, list] = {}
    for s in shots:
        scenes.setdefault(s["scene_no"], []).append(s)
    exp = fedit.export_dir(pid)
    files = [{"name": f, "url": media_url(str(exp / f))} for f in
             ("film.mp4", "film.srt", "timeline.json", "shot_manifest.json", "metadata.json", "licences.json",
              "quality_report.json") if (exp / f).exists()]
    kids = db.q("SELECT id, title, status FROM productions WHERE parent_id=? AND kind='film_short' ORDER BY id", (pid,))
    stages, _, _ = pipeline.stages_for("film")
    active = p["status"] not in pipeline.TERMINAL and p["status"] not in ("paused", "needs_review", "paused_budget")
    for s in shots:                                        # the provider/model of the current take, and why video failed
        take = db.q1("SELECT provider, model, motion_type FROM film_takes WHERE id=?", (s["current_take"],)) \
            if s.get("current_take") else None
        s["take_provider"] = (take or {}).get("provider")
        s["take_model"] = (take or {}).get("model")
        last_fail = db.q1("SELECT error FROM film_takes WHERE shot_id=? AND status='failed' ORDER BY id DESC LIMIT 1",
                          (s["id"],))
        s["last_error"] = (last_fail or {}).get("error")
    counts = {"video": 0, "camera_move": 0, "static": 0, "failed": 0, "waiting": 0, "needs_review": 0, "missing": 0}
    for s in shots:
        mt = s["motion_type"]
        if not s.get("current_take"):
            counts["missing"] += 1
        elif mt in ("video", "dialogue_video", "lipsync_verified"):
            counts["video"] += 1
        elif mt == "camera_move":
            counts["camera_move"] += 1
        else:
            counts["static"] += 1
        if s["status"] in ("failed", "waiting", "needs_review"):
            counts[s["status"]] += 1
    video = {**fpv.video_budget(), "zerogpu": fpv.health("hf_zerogpu")["detail"], "counts": counts}
    return page(request, "film_studio_film.html", p=p, pkg=p["package"], scenes=scenes, summary=fstore.summary(pid, ws),
                video=video,
                files=files, kids=kids, stages=stages, active=active, missing_cast=casting.missing(pid, ws),
                quota={x["id"]: x for x in fpv.status_all() if x["id"] in ("cloudflare_flux", "hf_zerogpu")},
                film_url=media_url(str(exp / "film.mp4")) if (exp / "film.mp4").exists() else None)


@app.post("/api/productions/{pid}/shots/{sid}/{action}")
def api_film_shot(request: Request, pid: int, sid: int, action: str):
    from ..film_studio import generate, store as fstore
    ws = ws_id(request)
    try:
        s = fstore.shot(sid, ws)
    except fstore.NotFound:
        return bad("not found", 404)
    if s["production_id"] != pid:
        return bad("not found", 404)
    if action == "approve":
        fstore.set_shot(sid, ws, status="approved")
        return ok(detail="Shot approved")
    if action == "reject":
        fstore.set_shot(sid, ws, status="rejected")
        return ok(detail="Shot rejected — retry it for a new take")
    if action == "retry":
        cont = dict(s["continuity"])
        cont["qa_retry"] = int(cont.get("qa_retry") or 0) + 1            # a fresh picture of its own
        fstore.set_shot(sid, ws, current_take=None, status="queued", continuity=cont)
    elif action == "upgrade":
        generate.upgrade_to_video(sid, ws)
    else:
        return bad("unknown action")
    worker.enqueue("film_shots_run", {"production_id": pid}, production_id=pid, max_attempts=3, dedupe=True)
    return ok(detail="Queued — earlier takes are kept; the film is re-edited when it's done")


@app.post("/api/productions/{pid}/film-shorts/{index}/make")
def api_film_short_make(request: Request, pid: int, index: int):
    p = pipeline.load(pid)
    if p.get("kind") != "film" or not 0 <= index < len((p["package"] or {}).get("shorts_proposals") or []):
        return bad("not found", 404)
    worker.enqueue("film_short_make", {"production_id": pid, "index": index}, production_id=pid, max_attempts=2)
    return ok(detail="Making the Short — it appears below in about a minute (it is never published by itself)")


@app.get("/api/productions/{pid}/shots")
def api_film_shots(request: Request, pid: int):
    """The film's shot list with each shot's real motion type and status (read-only)."""
    from ..film_studio import store
    try:
        shots = store.shots(pid, ws_id(request))
        summary = store.summary(pid, ws_id(request))
    except store.NotFound:
        return bad("not found", 404)
    plan = (pipeline.load(pid).get("package") or {}).get("shot_plan") or {}
    return ok(summary=summary, coverage=plan.get("coverage"), shots=shots)


@app.post("/api/productions/{pid}/publish")
async def api_publish(request: Request, pid: int):
    """Choose the destination channel, confirm metadata, then publish now / schedule / keep private."""
    from .. import channels as chmod
    data = await body(request)
    if not plans.can(ws_id(request), "publish"):
        return bad(f"“{plans.FEATURES['publish']}” isn't enabled for your account — download the video instead.")
    p = pipeline.load(pid)
    if not p.get("video_path") or not Path(p["video_path"]).is_file():
        return bad("This video hasn't been rendered yet — nothing to publish.")
    if p["status"] in ("uploading", "uploaded") or p.get("youtube_video_id"):
        return bad("Already uploaded" + (f": https://youtu.be/{p['youtube_video_id']}" if p.get("youtube_video_id") else "."))
    cid = int(data.get("channel_id") or p.get("channel_id") or 0)
    if not cid or not auth.owns(ws_id(request), "channels", cid) or (chmod.get(cid) or {}).get("status") == "hidden":
        return bad("Pick one of your channels to publish to.")
    if not chmod.uploads_allowed(chmod.get(cid)):
        return bad(f"Uploads are switched off for '{chmod.get(cid)['name']}'. Switch them on under YouTube channels, "
                   f"or download the video.")
    if not oauth.connected(cid):
        return bad(f"'{chmod.get(cid)['name']}' isn't connected to YouTube yet. Connect it under Channels → YouTube & "
                   f"publishing, or download the video and upload it yourself.")
    pkg = p["package"]
    title = str(data.get("title") or pkg.get("title") or p["title"]).replace("<", "").replace(">", "").strip()[:100]
    if len(title) < 3:
        return bad("Add a title.")
    desc = str(data.get("description") if data.get("description") is not None else pkg.get("final_description", ""))
    desc = desc.replace("<", "").replace(">", "")
    if len(desc.encode()) > 5000:
        return bad("Description exceeds YouTube's 5000-byte limit.")
    tags = [t.strip()[:30] for t in str(data.get("tags") if data.get("tags") is not None else ",".join(pkg.get("tags", [])))
            .split(",") if t.strip()][:20]
    pkg.update({"title": title, "final_description": desc, "tags": tags})
    pipeline.save(pid, package=pkg, title=title, channel_id=cid)
    return _approve(pid, str(data.get("privacy") or "private"), data.get("publish_at_local"), who=actor(request))


# ------------------------------------------------------------------ projects, publishing, usage, admin, tools

@app.get("/projects", response_class=HTMLResponse)
def projects_page(request: Request, status: str = "all"):
    ws = ws_id(request)
    rows = db.q(f"SELECT p.*, c.name AS channel_name, (SELECT COUNT(*) FROM productions k WHERE k.parent_id=p.id) "
                f"AS children FROM productions p LEFT JOIN channels c ON c.id=p.channel_id WHERE p.workspace_id=? "
                f"AND p.parent_id IS NULL AND {LIB_STATUS.get(status, '1=1')} ORDER BY p.id DESC LIMIT 100", (ws,))
    for r in rows:
        stages, _, _ = pipeline.stages_for(r.get("kind") or "general")
        r["stages"] = stages
        r["sources"] = [m for m in (uploads_mod().get(i, ws) for i in db.loads(r.get("source_media"), []) or []) if m]
        req = db.loads(r.get("request"), {}) or {}
        r["prompt"] = req.get("request") if isinstance(req, dict) else ""
    return page(request, "projects.html", projects=rows, filter=status)


@app.get("/publishing", response_class=HTMLResponse)
def publishing_page(request: Request):
    from .. import channels as chmod
    ws = ws_id(request)
    rows = db.q("SELECT p.*, c.name AS channel_name FROM productions p LEFT JOIN channels c ON c.id=p.channel_id "
                "WHERE p.workspace_id=? AND (p.status IN ('approved','uploading','uploaded','awaiting_approval') "
                "OR p.youtube_video_id IS NOT NULL) ORDER BY CASE p.status WHEN 'uploading' THEN 0 WHEN 'approved' THEN 1 "
                "WHEN 'awaiting_approval' THEN 2 ELSE 3 END, p.updated_at DESC LIMIT 150", (ws,))
    chans = chmod.all_channels(ws)
    for c in chans:
        c["connected"] = oauth.connected(c["id"])
        c["meta_on"] = _meta_connected(c["id"])
    social: dict[int, dict[str, Any]] = {}
    for s in db.q("SELECT s.* FROM social_posts s JOIN productions p ON p.id=s.production_id WHERE p.workspace_id=?",
                  (ws,)):
        social.setdefault(s["production_id"], {})[s["platform"]] = s
    return page(request, "publishing.html", rows=rows, channels=chans, social=social)


@app.get("/billing", response_class=HTMLResponse)
def billing_page(request: Request):
    ws = ws_id(request)
    w = plans.workspace(ws)
    used = plans.used(ws)
    by_kind = db.q("SELECT kind, SUM(quantity) AS q, SUM(COALESCE(cost_usd,0)) AS c, "
                   "GROUP_CONCAT(DISTINCT cost_basis) AS basis FROM usage WHERE workspace_id=? AND created_at>=? "
                   "GROUP BY kind ORDER BY kind", (ws, plans._month_start()))
    return page(request, "billing.html", ws=w, limits=plans.limits(ws), used=used, by_kind=by_kind,
                plans_table=plans.PLANS, labels=plans.LIMIT_LABELS, provider=settings.get("billing.provider"))


@app.get("/admin", response_class=HTMLResponse)
def admin_page(request: Request):
    users = db.q("SELECT u.*, (SELECT GROUP_CONCAT(workspace_id) FROM workspace_members m WHERE m.user_id=u.id) AS ws "
                 "FROM users u ORDER BY u.id")
    workspaces = db.q("SELECT w.*, (SELECT COUNT(*) FROM channels c WHERE c.workspace_id=w.id AND c.status<>'hidden') AS channels, "
                      "(SELECT COUNT(*) FROM productions p WHERE p.workspace_id=w.id) AS videos, "
                      "(SELECT email FROM users u WHERE u.id=w.owner_user_id) AS owner FROM workspaces w ORDER BY w.id")
    for w in workspaces:
        w["used"] = plans.used(w["id"])
        w["features"] = plans.features(w["id"])
    errors = db.q("SELECT * FROM logs WHERE level='error' ORDER BY id DESC LIMIT 30")
    pending = [u for u in users if u["status"] == "pending"]
    upgrades = db.q("SELECT r.*, u.email, w.name AS ws_name, w.plan AS current FROM upgrade_requests r "
                    "JOIN users u ON u.id=r.user_id JOIN workspaces w ON w.id=r.workspace_id "
                    "WHERE r.status='pending' ORDER BY r.id")
    demand = db.q("SELECT plan, COUNT(*) AS n FROM upgrade_requests GROUP BY plan")
    return page(request, "admin.html", users=users, workspaces=workspaces, errors=errors, plans_table=plans.PLANS,
                allow_signup=settings.get("auth.allow_signup"), pending=pending, upgrades=upgrades, demand=demand,
                features=plans.FEATURES, site={k: settings.get(k) for k in ("site.name", "site.contact_email",
                "auth.require_approval", "ads.enabled", "ads.html")})


@app.post("/api/admin/workspaces/{wid}")
async def api_admin_workspace(request: Request, wid: int):
    data = await body(request)
    if not db.q1("SELECT id FROM workspaces WHERE id=?", (wid,)):
        return bad("not found", 404)
    if data.get("plan") not in plans.PLANS:
        return bad("unknown plan")
    db.ex("UPDATE workspaces SET plan=? WHERE id=?", (data["plan"], wid))
    logs.event("info", "admin", f"Workspace #{wid} moved to the {data['plan']} plan")
    return ok()


@app.post("/api/admin/users/{uid}/reset-password")
def api_admin_reset_password(request: Request, uid: int):
    """No email system yet: the admin gives the creator a one-time password, shown here once."""
    if not db.q1("SELECT id FROM users WHERE id=?", (uid,)):
        return bad("not found", 404)
    temp = secrets.token_urlsafe(9)
    db.ex("UPDATE users SET password_hash=? WHERE id=?", (auth._hash_pw(temp), uid))
    db.ex("DELETE FROM sessions WHERE user_id=?", (uid,))
    logs.event("info", "admin", f"Password reset for user #{uid}")
    return ok(detail="Temporary password created", show=temp)


@app.post("/api/admin/users/{uid}")
async def api_admin_user(request: Request, uid: int):
    data = await body(request)
    if uid == request.state.sess["user"]["id"]:
        return bad("You can't disable your own account.")
    if data.get("status") not in ("active", "disabled"):
        return bad("status must be active or disabled")
    db.ex("UPDATE users SET status=? WHERE id=?", (data["status"], uid))
    if data["status"] == "disabled":
        db.ex("DELETE FROM sessions WHERE user_id=?", (uid,))
    return ok()


@app.post("/api/admin/users/{uid}/approve")
async def api_admin_approve(request: Request, uid: int):
    data = await body(request)
    auth.approve(uid, request.state.sess["user"]["id"], data.get("plan") or "free")
    return ok(detail="Approved — they can sign in and start now")


@app.post("/api/admin/users/{uid}/reject")
def api_admin_reject(request: Request, uid: int):
    if uid == request.state.sess["user"]["id"]:
        return bad("You can't reject yourself.")
    auth.reject(uid, request.state.sess["user"]["id"])
    return ok(detail="Rejected")


@app.post("/api/admin/workspaces/{wid}/features")
async def api_admin_features(request: Request, wid: int):
    data = await body(request)
    if not db.q1("SELECT id FROM workspaces WHERE id=?", (wid,)):
        return bad("not found", 404)
    w = db.q1("SELECT plan FROM workspaces WHERE id=?", (wid,))
    base = plans.PLAN_FEATURES.get(w["plan"], plans.PLAN_FEATURES["free"])
    # store only differences from the plan, so plan changes keep working
    over = {f: bool(data.get(f)) for f in plans.FEATURES if bool(data.get(f)) != (f in base)}
    db.ex("UPDATE workspaces SET permissions=? WHERE id=?", (db.dumps(over), wid))
    logs.event("info", "admin", f"Workspace #{wid} features: " + ", ".join(f"{k}={'on' if v else 'off'}"
                                                                        for k, v in plans.features(wid).items()))
    return ok(detail="Permissions saved")


@app.post("/api/admin/upgrades/{rid}/{action}")
def api_admin_upgrade(request: Request, rid: int, action: str):
    r = db.q1("SELECT * FROM upgrade_requests WHERE id=?", (rid,))
    if not r or action not in ("approve", "decline"):
        return bad("not found", 404)
    if action == "approve":
        db.ex("UPDATE workspaces SET plan=? WHERE id=?", (r["plan"], r["workspace_id"]))
    db.ex("UPDATE upgrade_requests SET status=?, decided_at=?, decided_by=? WHERE id=?",
          ("approved" if action == "approve" else "declined", db.iso(), request.state.sess["user"]["id"], rid))
    return ok(detail="Plan changed" if action == "approve" else "Declined")


@app.post("/api/admin/site")
async def api_admin_site(request: Request):
    data = await body(request)
    settings.set("site.name", str(data.get("site_name") or "AI Video Studio").strip()[:60])
    email = str(data.get("contact_email") or "").strip()[:120]
    if email and not auth.EMAIL.match(email):
        return bad("contact email doesn't look valid")
    settings.set("site.contact_email", email)
    settings.set("auth.require_approval", bool(data.get("require_approval")))
    settings.set("ads.enabled", bool(data.get("ads_enabled")))
    settings.set("ads.html", str(data.get("ads_html") or "")[:5000])
    return ok(detail="Site settings saved")


@app.post("/api/admin/signup")
async def api_admin_signup(request: Request):
    settings.set("auth.allow_signup", bool((await body(request)).get("allow")))
    return ok()


@app.get("/system", response_class=HTMLResponse)
def system_page(request: Request):
    from .. import system_setup
    return page(request, "system.html", s=system_setup.summary(), installing=system_setup.running())


@app.post("/api/system/install/{what}")
def api_system_install(what: str):
    from .. import system_setup
    if what not in ("kokoro_download", *system_setup.INSTALLERS):
        return bad("unknown component")
    tid = worker.enqueue(what, {"variant": "int8"} if what == "kokoro_download" else {}, dedupe=True, max_attempts=1)
    return ok(task_id=tid, detail="Installing in the background — this page updates when it's done")


@app.get("/tools", response_class=HTMLResponse)
def tools_page(request: Request):
    """Which production capabilities are available right now, and what powers each one."""
    import shutil as _sh
    from ..ai import videogen
    vg = videogen.cfg()
    prov = providers.status_all()
    llm_ok = any(p["ok"] for p in prov)
    whisper = (config.DATA_DIR / "models" / "whisper").exists()
    sarvam = settings.has_secret("sarvam_api_key")
    yt = oauth.configured()
    rows = [
        ("Prompt interpretation & planning", llm_ok, "AI text model (" + ", ".join(p["label"] for p in prov if p["ok"]) + ")" if llm_ok else "no AI text model configured"),
        ("Research (news, Wikipedia, YouTube, web search)", True, "built-in collectors; YouTube/Ollama search when their keys are set"),
        ("Scriptwriting & screenplays", llm_ok, "AI text model"),
        ("Transcription (speech-to-text)", whisper, "faster-whisper running on this computer" + ("" if whisper else " — model downloads on first use (~460 MB)")),
        ("Scene detection & clip selection", bool(_sh.which("ffmpeg") or config.FFMPEG), "FFmpeg scene analysis + AI selection from the transcript"),
        ("Video editing & rendering", True, f"FFmpeg ({config.FFMPEG})"),
        ("Subtitles (burned-in + .srt, translation)", True, "transcript timings; translation by the AI text model"),
        ("Animated characters & scenes", True, "built-in 2D cartoon renderer"),
        ("Voiceover", sarvam, "Sarvam Bulbul (Hindi/Hinglish/English)" if sarvam else "add a Sarvam key; Kokoro offline voice as fallback"),
        ("Music & sound", True, "original music generated by the app"),
        ("Thumbnails", True, "Pillow renderer"),
        ("Quality checks", True, "ffprobe validation of every output"),
        ("Publishing to YouTube", yt, "official YouTube Data API (OAuth per channel)" if yt else "add a Google OAuth client in Settings"),
        ("AI image generation", settings.has_secret("gemini_api_key"), "Gemini images (optional)"),
        ("AI video generation (text-to-video)", vg["enabled"], "Google Gemini Omni Flash — "
         + ("on" if vg["enabled"] else "off until the platform admin enables it")
         + (f"; ${videogen.month_spent():.2f} of ${vg['monthly_cap_usd']:.2f} monthly cap used" if is_admin(request) else "")),
        ("Voice replacement / dubbing of uploads", False, "not available yet"),
    ]
    return page(request, "tools.html", rows=rows, providers=prov, vg=vg, vg_est=videogen.estimate(),
                vg_spent=videogen.month_spent())


# ------------------------------------------------------------------ storage: delete videos, free space

@app.get("/storage", response_class=HTMLResponse)
def storage_page(request: Request):
    from .. import storage
    rep = storage.report(ws_id(request))
    if not is_admin(request):
        rep.pop("cache_bytes", None)
        rep.pop("disk_free_bytes", None)
    from .. import backup
    mac = storage.machine() if is_admin(request) else None
    backups = backup.status() if is_admin(request) else None
    parts = storage.components() if is_admin(request) else []
    return page(request, "storage.html", rep=rep, lim=plans.limits(ws_id(request)), mac=mac, parts=parts, backups=backups,
                auto_clean=settings.get("storage.auto_clean_days"),
                auto_delete=settings.get("storage.auto_delete_rejected_days"),
                archive_days=settings.get("storage.archive_after_days") or 0,
                housekeeping_on=bool(db.q1("SELECT 1 FROM schedules WHERE task_type='housekeeping' AND enabled=1")),
                archived_n=db.q1("SELECT COUNT(*) AS n FROM productions WHERE archived_at IS NOT NULL")["n"],
                reclaim=storage.reclaimable(ws_id(request)))


@app.post("/api/productions/{pid}/delete")
def api_delete_video(pid: int):
    from .. import storage
    try:
        freed = storage.delete_video(pid)
    except ValueError as e:
        return bad(str(e))
    return ok(detail=f"Deleted — {freed / 1e6:.0f} MB freed", next="/productions")


@app.post("/api/productions/{pid}/clean")
def api_clean_video(pid: int):
    from .. import storage
    freed = storage.clear_working_files(pid)
    return ok(detail=f"{freed / 1e6:.0f} MB of working files cleared" if freed else "Nothing to clear")


@app.post("/api/storage/{action}")
async def api_storage(request: Request, action: str):
    from .. import storage
    ws = ws_id(request)
    data = await body(request)
    if action == "delete":
        ids = [int(x) for x in data.get("ids") or [] if str(x).isdigit()]
        if not ids or any(not auth.owns(ws, "productions", i) for i in ids):
            return bad("Select videos from your library.")
        freed, errors = 0, []
        for i in ids:
            if not db.q1("SELECT 1 FROM productions WHERE id=?", (i,)):
                continue                                # already removed with its parent
            try:
                freed += storage.delete_video(i)
            except ValueError as e:
                errors.append(str(e))
        return ok(detail=f"Deleted {len(ids) - len(errors)} video(s), {freed / 1e6:.0f} MB freed"
                  + (f". Skipped: {'; '.join(errors)}" if errors else ""))
    if action == "clean":
        freed = sum(storage.clear_working_files(r["id"]) for r in
                    db.q("SELECT id FROM productions WHERE workspace_id=?", (ws,)))
        return ok(detail=f"{freed / 1e6:.0f} MB of working files cleared (final videos kept)")
    if action == "settings" and is_admin(request):
        settings.set("storage.auto_clean_days", max(0, min(365, int(data.get("auto_clean_days") or 0))))
        settings.set("storage.auto_delete_rejected_days", max(0, min(365, int(data.get("auto_delete_days") or 0))))
        settings.set("storage.archive_after_days", max(0, min(365, int(data.get("archive_days") or 0))))
        if any(int(data.get(k) or 0) for k in ("auto_clean_days", "auto_delete_days", "archive_days")):
            db.ex("UPDATE schedules SET enabled=1 WHERE task_type='housekeeping'")     # the nightly run does it
        return ok()
    if action == "archive" and is_admin(request):
        days = int(settings.get("storage.archive_after_days") or 0)
        if not days:
            return bad("Set 'Archive published videos after' to a number of days first.")
        ids = storage.archivable(days)
        freed = sum(storage.archive(i) for i in ids)
        return ok(detail=f"{len(ids)} published video(s) archived, {freed / 1e6:.0f} MB freed — they stay on YouTube")
    if action == "reclaim":
        n, freed = storage.reclaim(ws)
        return ok(detail=f"{n} published/rejected video(s) cleared, {freed / 1e9:.2f} GB freed — records, thumbnails "
                         "and subtitles kept; published ones stay on YouTube")
    if action == "cache" and is_admin(request):
        freed = storage.clear_cache(int(data.get("older_than_days") or 0))
        return ok(detail=f"Download cache: {freed / 1e6:.0f} MB freed")
    if action == "backup" and is_admin(request):
        from .. import backup
        try:
            res = backup.make("manual")
        except RuntimeError as e:
            return bad(str(e)[:200])
        drill = backup.restore_drill()
        return ok(detail=f"Backed up and checked ({res['bytes'] / 1e6:.1f} MB); restore drill "
                         + ("passed" if drill["ok"] else "FAILED — see the Activity log"))
    if action == "uninstall" and is_admin(request):
        try:
            freed = storage.uninstall(str(data.get("key") or ""))
        except ValueError as e:
            return bad(str(e))
        return ok(detail=f"Uninstalled — {freed / 1e9:.2f} GB freed")
    return bad("unknown action", 404)


# ------------------------------------------------------------------ AI video (text-to-video)

@app.get("/api/videogen/estimate")
def api_videogen_estimate():
    from ..ai import videogen
    return ok(**videogen.estimate())


@app.post("/api/admin/videogen/{action}")
async def api_videogen_admin(request: Request, action: str):
    from ..ai import videogen
    data = await body(request)
    if action == "check":
        return ok(**videogen.check_access(), detail=videogen.check_access()["detail"])
    if action == "save":
        enable = bool(data.get("enabled"))
        if enable and not videogen.check_access()["available"]:
            return bad(videogen.check_access()["detail"])
        settings.set("videogen.enabled", enable)
        settings.set("videogen.monthly_cap_usd", max(0.0, min(500.0, float(data.get("monthly_cap_usd") or 0))))
        settings.set("videogen.max_clips_per_video", max(1, min(10, int(data.get("max_clips_per_video") or 3))))
        return ok(detail="AI video " + ("enabled" if enable else "switched off"))
    return bad("unknown action", 404)


# ------------------------------------------------------------------ new-user setup

@app.get("/welcome", response_class=HTMLResponse)
@app.get("/channels/new", response_class=HTMLResponse)
def channel_setup_page(request: Request):
    from .. import channels as chmod
    return page(request, "channel_setup.html", languages=chmod.LANGUAGES, styles=chmod.STYLES,
                welcome=request.url.path == "/welcome")


@app.post("/api/welcome")
async def api_welcome(request: Request):
    from .. import channels as chmod, scheduler
    data = await body(request)
    ws = ws_id(request)
    if data.get("workflow") not in ("auto", "animated_story", "factual"):
        return bad("pick what kind of videos")
    try:
        plans.check(ws, "channel")
        info = chmod.lookup_youtube(data["youtube"]) if str(data.get("youtube") or "").strip() else None
        cid = chmod.create({k: data.get(k) for k in ("name", "niche", "audience", "language", "workflow", "formats",
                                                       "made_for_kids")} | {"auto_publish": False}, ws)
        if info:
            chmod.link_youtube(cid, info["id"])
    except (ValueError, TypeError, plans.LimitExceeded) as e:
        return bad(str(e))
    scheduler.sync_channels()
    return ok(next=f"/channels/{cid}?tab=youtube")


# ------------------------------------------------------------------ public website

def pub_page(request: Request, name: str, **ctx: Any) -> HTMLResponse:
    sess = getattr(request.state, "sess", None) or auth.session(request.cookies.get("sid"))
    return templates.TemplateResponse(request, name, {
        "csrf": csrf_token(request), "static_v": templates.env.globals["static_v"],
        "site_name": settings.get("site.name") or config.APP_NAME, "contact": settings.get("site.contact_email"),
        "year": datetime.now().year, "me": sess["user"] if sess else None, **ctx})


@app.get("/home", response_class=HTMLResponse)
def home_public(request: Request):
    return pub_page(request, "home.html")


@app.get("/pricing", response_class=HTMLResponse)
def pricing_page(request: Request):
    sess = getattr(request.state, "sess", None) or auth.session(request.cookies.get("sid"))
    current = sess["workspace"]["plan"] if sess else None
    return pub_page(request, "pricing.html", plans_table=plans.PLANS, features=plans.FEATURES,
                    plan_features=plans.PLAN_FEATURES, current=current)


@app.get("/privacy", response_class=HTMLResponse)
def privacy_page(request: Request):
    return pub_page(request, "privacy.html", updated="25 October 2026")


@app.get("/terms", response_class=HTMLResponse)
def terms_page(request: Request):
    return pub_page(request, "terms.html", updated="25 October 2026")


@app.get("/pending", response_class=HTMLResponse)
def pending_page(request: Request):
    if request.state.sess["user"]["status"] != "pending":
        return RedirectResponse("/", status_code=303)
    return pub_page(request, "pending.html")


@app.post("/api/upgrade-request")
async def api_upgrade_request(request: Request):
    data = await body(request)
    plan = str(data.get("plan") or "")
    if plan not in plans.PLANS or plan == "free":
        return bad("unknown plan")
    sess = request.state.sess
    if not db.q1("SELECT 1 FROM upgrade_requests WHERE workspace_id=? AND plan=? AND status='pending'",
                 (sess["workspace"]["id"], plan)):
        db.insert("upgrade_requests", {"workspace_id": sess["workspace"]["id"], "user_id": sess["user"]["id"],
                                       "plan": plan, "note": str(data.get("note") or "")[:300], "created_at": db.iso()})
    return ok(detail="Thanks — we'll let you know when it's available")


@app.get("/api/csrf")
def api_csrf(request: Request):
    """A fresh token for this browser (pages left open across a sign-in or a long pause recover with it)."""
    return ok(token=csrf_token(request))


# ------------------------------------------------------------------ Facebook & Instagram

@app.get("/oauth/meta/callback", response_class=HTMLResponse)
def meta_callback(request: Request, code: str = "", state: str = "", error: str = "", error_description: str = ""):
    from ..social import meta
    if error or not code:
        return page(request, "message.html", title="Facebook not connected",
                    message=error_description or error or "Facebook didn't return a sign-in code.", link="/channels")
    try:
        cid = meta.handle_callback(code, state)
    except (meta.MetaError, httpx.HTTPError) as e:
        return page(request, "message.html", title="Facebook not connected", message=str(e), link="/channels")
    return RedirectResponse(f"/channels/{cid}?tab=social", status_code=303)


@app.post("/api/channels/{cid}/meta/{action}")
async def api_channel_meta(request: Request, cid: int, action: str):
    from .. import channels as chmod
    from ..social import meta
    data = await body(request)
    try:
        if action == "connect":
            plans.require(ws_id(request), "publish")
            return ok(url=meta.auth_url(cid))
        if action == "choose":
            m = meta.choose_page(cid, str(data.get("page_id") or ""))
            return ok(detail=f"Connected to {m['page_name']}" + (f" and Instagram @{m['ig_username']}" if m.get("ig_username")
                                                                  else " (no Instagram account is linked to this Page)"))
        if action == "verify":
            v = meta.verify(cid)
            return ok(detail=f"Facebook Page “{v['page']}” works" + (f", Instagram @{v['instagram']}" if v["instagram"] else ""))
        if action == "disconnect":
            meta.disconnect(cid)
            return ok(detail="Facebook & Instagram disconnected for this channel")
        if action == "settings":
            ch = chmod.get(cid)
            m = {**(ch.get("meta") or {}), "auto_facebook": bool(data.get("auto_facebook")),
                 "auto_instagram": bool(data.get("auto_instagram"))}
            db.update("channels", cid, {"meta": db.dumps(m), "updated_at": db.iso()})
            return ok(detail="Saved")
    except (meta.MetaError, plans.LimitExceeded, httpx.HTTPError) as e:
        return bad(str(e))
    return bad("unknown action", 404)


@app.post("/api/productions/{pid}/social")
async def api_production_social(request: Request, pid: int):
    from ..social import publisher
    data = await body(request)
    platforms = [p for p in (data.get("platforms") or []) if p in publisher.PLATFORMS]
    if not platforms:
        return bad("Choose Facebook and/or Instagram.")
    res = publisher.request(pid, platforms)
    return ok(detail=" · ".join(f"{publisher.LABEL[k]}: {v}" for k, v in res.items()))


@app.post("/api/admin/meta")
async def api_admin_meta(request: Request):
    data = await body(request)
    app_id = str(data.get("app_id") or "").strip()
    if app_id and not app_id.isdigit():
        return bad("The App ID is a number (Meta app → App settings → Basic).")
    settings.set("meta.app_id", app_id)
    cfg = str(data.get("config_id") or "").strip()
    if cfg and not cfg.isdigit():
        return bad("The configuration ID is a number (Facebook Login for Business → Configurations).")
    settings.set("meta.config_id", cfg)
    if str(data.get("app_secret") or "").strip():
        settings.set_secret("meta_app_secret", str(data["app_secret"]).strip())
    return ok(detail="Meta app saved")


from . import kahaani_pages  # noqa: E402,F401  (KahaaniVerse page and API)
