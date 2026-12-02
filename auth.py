"""Sign-in for the whole app: Google accounts that are active Jhaskcom super-admins.

POST /auth/google takes the ID token from the "Sign in with Google" button, has Google check it,
looks the email up in Jhaskcom (divya_drishti_admin_lookup, see sql/divya_drishti_admin_lookup.sql)
and returns a 12-hour session token. Every other route wants it as "Authorization: Bearer <token>".

.env: GOOGLE_CLIENT_ID (the web client the button uses) and AUTH_SECRET (32+ characters, the same
value as the front end's AUTH_SECRET, which checks the session cookie).
"""
import base64
import hashlib
import hmac
import json
import os
import time

import httpx
from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

from db import get_pool

router = APIRouter(prefix="/auth")
SESSION_SECONDS = 12 * 3600
RECHECK_SECONDS = 300  # a removed or demoted super-admin loses access within 5 minutes
GOOGLE_ISSUERS = ("accounts.google.com", "https://accounts.google.com")
_checked: dict[str, tuple[bool, float]] = {}  # email -> (still a super-admin?, when checked)


def _secret() -> bytes:
    s = os.getenv("AUTH_SECRET", "")
    if len(s) < 32:
        raise HTTPException(503, "Sign-in isn't set up: AUTH_SECRET (32+ characters) is missing from the back-end .env")
    return s.encode()


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _mac(secret: bytes, signing_input: str) -> str:
    return _b64(hmac.new(secret, signing_input.encode(), hashlib.sha256).digest())


def sign(claims: dict) -> str:
    """A compact HS256 JWT."""
    head = _b64(b'{"alg":"HS256","typ":"JWT"}')
    body = _b64(json.dumps(claims, separators=(",", ":")).encode())
    return f"{head}.{body}.{_mac(_secret(), f'{head}.{body}')}"


def verify(token: str) -> dict | None:
    secret = _secret()
    try:
        head, body, sig = token.split(".")
        if not hmac.compare_digest(sig, _mac(secret, f"{head}.{body}")):
            return None
        if json.loads(_unb64(head)).get("alg") != "HS256":
            return None
        claims = json.loads(_unb64(body))
    except Exception:
        return None
    return claims if claims.get("exp", 0) > time.time() else None


async def admin_row(email: str):
    """Jhaskcom's answer to "is this an active super_admin?" -> (id, full_name) or None."""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return await conn.fetchrow("select id, full_name from public.divya_drishti_admin_lookup($1)", email)
    except Exception as e:
        print(f"[auth] super-admin lookup failed: {e!r}")
        raise HTTPException(503, "Couldn't check super-admin access. Has sql/divya_drishti_admin_lookup.sql been run on the Jhaskcom database?")


class GoogleLogin(BaseModel):
    credential: str


@router.post("/google")
async def google_login(body: GoogleLogin):
    client_id = os.getenv("GOOGLE_CLIENT_ID")
    if not client_id:
        raise HTTPException(503, "Sign-in isn't set up: GOOGLE_CLIENT_ID is missing from the back-end .env")
    _secret()  # fail before calling Google if the session can't be signed anyway

    # Google checks the token's signature and expiry; we check it was minted for our button
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get("https://oauth2.googleapis.com/tokeninfo", params={"id_token": body.credential})
    except httpx.HTTPError:
        raise HTTPException(502, "Couldn't reach Google to confirm the sign-in. Try again.")
    info = r.json() if r.status_code == 200 else {}
    if (
        info.get("aud") != client_id
        or info.get("iss") not in GOOGLE_ISSUERS
        or str(info.get("email_verified")).lower() != "true"
        or not info.get("email")
    ):
        raise HTTPException(401, "Google couldn't confirm this sign-in. Try again.")

    email = info["email"].lower()
    row = await admin_row(email)
    if not row:
        raise HTTPException(403, f"{email} isn't a Jhaskcom super-admin, so it can't sign in to Divya Drishti.")
    _checked[email] = (True, time.time())

    user = {"id": str(row["id"]), "email": email, "name": row["full_name"] or info.get("name") or email, "picture": info.get("picture")}
    exp = int(time.time()) + SESSION_SECONDS
    return {"token": sign({**user, "exp": exp}), "user": user, "exp": exp}


async def require_user(authorization: str = Header(default="")) -> dict:
    """Route dependency: a valid session from someone who is still a super-admin."""
    scheme, _, token = authorization.partition(" ")
    claims = verify(token.strip()) if scheme.lower() == "bearer" and token else None
    if not claims:
        raise HTTPException(401, "Your session has ended. Sign in again.")
    email = claims["email"]
    ok, at = _checked.get(email, (False, 0.0))
    if time.time() - at > RECHECK_SECONDS:
        ok = await admin_row(email) is not None
        _checked[email] = (ok, time.time())
    if not ok:
        raise HTTPException(403, f"{email} is no longer a Jhaskcom super-admin.")
    return claims
