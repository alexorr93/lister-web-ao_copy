"""
Sign in by approving on a phone (or any device) that is already signed in.

  1. The login page asks for a request: it shows a QR + 6-character code, and keeps
     a random secret in an httponly cookie.
  2. A signed-in OWNER device opens /link?c=CODE, sees which device is asking and
     taps Approve (a POST carrying a token tied to that owner's own session).
  3. The login page polls with its secret cookie and gets its own session, once.

The code alone is worthless: only the browser holding the secret can collect the
session, and only a signed-in owner can approve. Editor (Grok) logins can't approve.
Requests live in memory (the app is one process) and die after 5 minutes; a deploy
just means the login page shows a fresh code.
"""
import hashlib
import hmac
import secrets
import threading
import time

import qrcode
import qrcode.image.svg
from fastapi import APIRouter, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse

TTL = 5 * 60
MAX_PER_IP = 40          # new codes per IP per TTL
MAX_PENDING = 1000
COOKIE = "lister_link"
FOREVER = 60 * 60 * 24 * 365 * 10
ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"   # no 0/O/1/I/L

router = APIRouter()
_sb = None
_templates = None
_lock = threading.Lock()
_reqs: dict = {}         # code -> {secret, device, ip, at, status, business_id}


def init(supabase_client, templates):
    global _sb, _templates
    _sb, _templates = supabase_client, templates


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def _ip(request: Request) -> str:
    # Rightmost entry is the one Railway's proxy added; earlier ones can be faked.
    fwd = request.headers.get("x-forwarded-for", "")
    return (fwd.split(",")[-1].strip() if fwd else "") or (request.client.host if request.client else "?")


def _device(ua: str) -> str:
    ua = ua or ""
    os_name = ("iPhone" if "iPhone" in ua else "iPad" if "iPad" in ua else
               "Android" if "Android" in ua else "Windows PC" if "Windows" in ua else
               "Mac" if "Macintosh" in ua else "Linux" if "Linux" in ua else "Unknown device")
    browser = ("Edge" if "Edg/" in ua else "Chrome" if ("Chrome/" in ua or "CriOS" in ua) else
               "Firefox" if ("Firefox/" in ua or "FxiOS" in ua) else "Safari" if "Safari/" in ua else "")
    return f"{os_name} {browser}".strip()


def _prune():
    cutoff = time.time() - TTL
    for c in [c for c, r in _reqs.items() if r["at"] < cutoff]:
        _reqs.pop(c, None)


def _clean(code: str) -> str:
    return "".join(ch for ch in (code or "").upper() if ch in ALPHABET)[:6]


def _live(code: str):
    with _lock:
        _prune()
        r = _reqs.get(code)
        return dict(r) if r else None


def _owner(request: Request):
    """(session token, business_id) for a live OWNER session, else (None, None).
    Read fresh from the DB every time, so a signed-out device can't approve."""
    tok = request.cookies.get("session_id")
    if not tok:
        return None, None
    try:
        res = _sb.table("sessions").select("business_id,role").eq("token", tok).limit(1).execute()
    except Exception:
        return None, None
    row = res.data[0] if res.data else None
    if not row or not row.get("business_id") or (row.get("role") or "owner") != "owner":
        return None, None
    return tok, row["business_id"]


def _csrf(session_token: str, code: str) -> str:
    return hmac.new(session_token.encode(), f"link:{code}".encode(), hashlib.sha256).hexdigest()


# ---------------------------------------------------------------- new device
@router.post("/login/phone/start")
def start(request: Request):
    ip = _ip(request)
    secret = secrets.token_urlsafe(32)
    with _lock:
        _prune()
        if len(_reqs) >= MAX_PENDING or sum(r["ip"] == ip for r in _reqs.values()) >= MAX_PER_IP:
            return JSONResponse({"detail": "Too many codes. Wait a few minutes."}, status_code=429)
        code = "".join(secrets.choice(ALPHABET) for _ in range(6))
        while code in _reqs:
            code = "".join(secrets.choice(ALPHABET) for _ in range(6))
        _reqs[code] = {"secret": _sha(secret), "ip": ip, "at": time.time(), "status": "waiting",
                       "device": _device(request.headers.get("user-agent", "")), "business_id": None}
    host = request.headers.get("host", "")
    scheme = "http" if host.split(":")[0] in ("localhost", "127.0.0.1", "testserver") else "https"
    svg = qrcode.make(f"{scheme}://{host}/link?c={code}", image_factory=qrcode.image.svg.SvgPathImage,
                      box_size=10, border=2).to_string().decode()
    resp = JSONResponse({"code": code, "qr": svg, "expires_in": TTL})
    resp.set_cookie(COOKIE, f"{code}.{secret}", max_age=TTL, httponly=True, secure=scheme == "https",
                    samesite="strict", path="/login/phone")
    return resp


@router.post("/login/phone/poll")
def poll(request: Request):
    code, _, secret = (request.cookies.get(COOKIE) or "").partition(".")
    with _lock:
        _prune()
        r = _reqs.get(code)
        if not r or not secrets.compare_digest(r["secret"], _sha(secret)):
            return {"status": "expired"}
        if r["status"] == "waiting":
            return {"status": "waiting"}
        _reqs.pop(code, None)            # approved or denied: single use
    if r["status"] != "approved":
        return {"status": "denied"}
    token = secrets.token_hex(32)
    try:
        _sb.table("sessions").insert({"token": token, "business_id": r["business_id"], "role": "owner"}).execute()
    except Exception as e:
        print(f"[phone-login] session insert failed: {e}")
        with _lock:
            _reqs[code] = r              # let the next poll try again
        return {"status": "waiting"}
    host = request.headers.get("host", "").split(":")[0]
    resp = JSONResponse({"status": "ok"})
    resp.set_cookie("session_id", token, httponly=True, max_age=FOREVER, samesite="lax",
                    secure=host not in ("localhost", "127.0.0.1", "testserver"))
    resp.delete_cookie(COOKIE, path="/login/phone")
    print(f"[phone-login] {r['device']} signed in by phone approval")
    return resp


# ---------------------------------------------------------------- signed-in phone
def _page(request, **ctx):
    resp = _templates.TemplateResponse("link.html", {"request": request, **ctx})
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/link")
def link_page(request: Request, c: str = ""):
    tok, _ = _owner(request)
    if not tok:
        return _page(request, state="signed_out")
    code = _clean(c)
    if not code:
        return _page(request, state="enter")
    r = _live(code)
    if not r or r["status"] != "waiting":
        return _page(request, state="enter", error="That code expired. Type the one on the screen now.")
    return _page(request, state="confirm", code=code, device=r["device"], csrf=_csrf(tok, code))


@router.post("/link")
def link_submit(request: Request, code: str = Form(""), csrf: str = Form(""), action: str = Form("")):
    tok, business_id = _owner(request)
    if not tok:
        return RedirectResponse("/link", status_code=303)
    code = _clean(code)
    if not secrets.compare_digest(csrf.encode(), _csrf(tok, code).encode()) or action not in ("approve", "deny"):
        return RedirectResponse(f"/link?c={code}", status_code=303)
    with _lock:
        _prune()
        r = _reqs.get(code)
        ok = bool(r and r["status"] == "waiting")
        if ok:
            r["status"] = "approved" if action == "approve" else "denied"
            r["business_id"] = business_id if action == "approve" else None
    if not ok:
        return _page(request, state="enter", error="That code expired. Type the one on the screen now.")
    return _page(request, state="approved" if action == "approve" else "denied", device=r["device"])
