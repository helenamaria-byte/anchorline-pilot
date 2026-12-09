"""FastAPI app: three dashboard views + secured cron endpoints + health."""
from __future__ import annotations

import hmac
import json
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates

from .settings import settings
from .timeutil import ET, IST, fmt_both, fmt_et, now_utc, parse_iso

BASE = Path(__file__).parent
templates = Jinja2Templates(directory=str(BASE / "templates"))
templates.env.filters["money"] = lambda x: "—" if x is None else f"${x:,.2f}"
templates.env.filters["pct"] = lambda x: "—" if x is None else f"{x:+.2f}%"
templates.env.filters["et"] = lambda s: fmt_et(parse_iso(s)) if isinstance(s, str) else fmt_et(s)
templates.env.filters["both"] = lambda s: fmt_both(parse_iso(s)) if isinstance(s, str) else fmt_both(s)
templates.env.filters["tojson_safe"] = lambda x: json.dumps(x, default=str)

app = FastAPI(title="Anchorline pilot", docs_url=None, redoc_url=None, openapi_url=None)


class RestoreVercelPath:
    """vercel.json rewrites every URL to /api/index?__p=<original path>. Put the original path back."""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            from urllib.parse import parse_qsl, urlencode

            pairs = parse_qsl(scope.get("query_string", b"").decode(), keep_blank_values=True)
            orig = [v for k, v in pairs if k == "__p"]
            if orig:
                path = "/" + orig[0].lstrip("/")
                rest = urlencode([(k, v) for k, v in pairs if k != "__p"])
                scope = dict(scope, path=path, raw_path=path.encode(), query_string=rest.encode())
        await self.inner(scope, receive, send)


app.add_middleware(RestoreVercelPath)


@app.middleware("http")
async def require_database_on_vercel(request: Request, call_next):
    import os

    if os.getenv("VERCEL") and settings().database_url.startswith("sqlite") and request.url.path != "/":
        return JSONResponse(status_code=503, content={
            "detail": "Database not configured: add DATABASE_URL (Neon Postgres) in Vercel environment variables "
                      "and redeploy."})
    return await call_next(request)


@app.exception_handler(404)
async def not_found(request: Request, exc):
    # Show what path reached the app (helps diagnose hosting rewrites); no secrets involved.
    return JSONResponse(status_code=404, content={
        "detail": getattr(exc, "detail", "Not Found"), "path": request.url.path,
        "root_path": request.scope.get("root_path", ""), "pages": ["/", "/karthik", "/family/07", "/owner", "/health"]})


def families() -> list[dict]:
    return json.loads((BASE / "data" / "families.json").read_text(encoding="utf-8"))


def _guard_view(request: Request) -> None:
    tok = settings().dashboard_token
    if tok and not hmac.compare_digest(request.query_params.get("t", ""), tok):
        raise HTTPException(status_code=403, detail="add ?t=<token> to the link")


def _guard_cron(request: Request) -> None:
    secret = settings().cron_secret
    if not secret:
        raise HTTPException(status_code=503, detail="CRON_SECRET not configured")
    auth = request.headers.get("authorization", "")
    given = auth[7:] if auth.lower().startswith("bearer ") else request.query_params.get("key", "")
    if not hmac.compare_digest(given, secret):
        raise HTTPException(status_code=401, detail="unauthorised")


def _ctx(request: Request, **kw):
    s = settings()
    tok = f"?t={s.dashboard_token}" if s.dashboard_token else ""
    return {"request": request, "tok": tok, "pilot_start": s.pilot_start, "pilot_end": s.pilot_end,
            "now_txt": fmt_both(now_utc()), "usd_inr": s.usd_inr, **kw}


def _data():
    from .report import gather

    return gather(since_hours=24)


@app.get("/", response_class=HTMLResponse)
def landing(request: Request):
    return templates.TemplateResponse(request, "landing.html", _ctx(request, fams=families()))


@app.get("/karthik", response_class=HTMLResponse)
def karthik(request: Request):
    _guard_view(request)
    return templates.TemplateResponse(request, "karthik.html", _ctx(request, g=_data()))


@app.get("/owner", response_class=HTMLResponse)
def owner(request: Request):
    _guard_view(request)
    return templates.TemplateResponse(request, "owner.html", _ctx(request, g=_data()))


@app.get("/family", response_class=HTMLResponse)
@app.get("/family/{fid}", response_class=HTMLResponse)
def family(request: Request, fid: str = "07"):
    _guard_view(request)
    fam = next((f for f in families() if f["id"] == fid), None)
    if fam is None:
        raise HTTPException(status_code=404, detail="unknown family")
    return templates.TemplateResponse(request, "family.html", _ctx(request, g=_data(), fam=fam))


@app.get("/health")
def health():
    from . import db

    beats = {j: db.kv_get(f"heartbeat:{j}") for j in ("fast", "think")}
    ages = {}
    for j, b in beats.items():
        ages[j] = None if not b else round((now_utc() - parse_iso(b)).total_seconds() / 60, 1)
    return JSONResponse({"ok": True, "heartbeat_minutes_ago": ages, "paper_only": True})


@app.api_route("/api/cron/fast", methods=["GET", "POST"])
def cron_fast(request: Request):
    _guard_cron(request)
    from .jobs import fast_tick

    return JSONResponse(json.loads(json.dumps(fast_tick(), default=str)))


@app.get("/api/admin/check")
def admin_check(request: Request, send_test: int = 0):
    """Same checks as scripts/check_setup.py, run with the deployed keys. Secret-protected; returns no secrets."""
    _guard_cron(request)
    from .selfcheck import run_checks

    return JSONResponse(json.loads(json.dumps(run_checks(send_test=bool(send_test)), default=str)))


@app.post("/api/admin/lock-account")
def admin_lock_account(request: Request):
    """Paper account: margin 1x, no shorting (same as scripts/setup_account.py)."""
    _guard_cron(request)
    from .selfcheck import lock_account

    return JSONResponse(json.loads(json.dumps(lock_account(), default=str)))


@app.get("/api/admin/evals")
def admin_evals(request: Request, offset: int = 0, limit: int = 6):
    """Run a slice of the LLM eval cases (keeps each call under the 60 s function limit)."""
    _guard_cron(request)
    import sys

    sys.path.insert(0, str(BASE.parent))
    from evals.run_evals import run_slice

    return JSONResponse(run_slice(offset=offset, limit=min(limit, 8), workers=8))


@app.api_route("/api/cron/think", methods=["GET", "POST"])
def cron_think(request: Request):
    _guard_cron(request)
    from .jobs import think_tick

    return JSONResponse(json.loads(json.dumps(think_tick(), default=str)))
