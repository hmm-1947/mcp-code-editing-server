import hmac
import html
import json
import os
import secrets
import time
import urllib.request
from urllib.parse import urlencode, urlparse

from fastmcp.server.auth import AccessToken, TokenVerifier
from fastmcp.server.auth.providers.in_memory import InMemoryOAuthProvider
from mcp.server.auth.provider import AccessToken as StoredAccessToken
from mcp.server.auth.provider import AuthorizeError, RefreshToken
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import OAuthClientInformationFull
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse
from starlette.routing import Route

import app_paths

CREDS_FILE = app_paths.data_dir() / "auth_token.json"
STATE_FILE = app_paths.data_dir() / "auth_state.json"
NGROK_API = "http://127.0.0.1:4040/api/tunnels"
PENDING_TTL = 600
MAX_ATTEMPTS = 5
ATTEMPT_WINDOW = 300


def load_credentials() -> dict:
    data = {}
    try:
        data = json.loads(CREDS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    changed = False
    if not data.get("password"):
        data["password"] = secrets.token_urlsafe(12)
        changed = True
    if not data.get("token"):
        data["token"] = secrets.token_urlsafe(32)
        changed = True
    if changed:
        CREDS_FILE.parent.mkdir(parents=True, exist_ok=True)
        CREDS_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return {
        "password": os.environ.get("CODY_AUTH_PASSWORD") or data["password"],
        "token": os.environ.get("CODY_AUTH_TOKEN") or data["token"],
    }


def auth_enabled() -> bool:
    return os.environ.get("CODY_AUTH", "on").strip().lower() not in ("off", "0", "false", "no")


def resolve_public_url(port: int, wait: float = 25.0) -> str:
    explicit = os.environ.get("CODY_PUBLIC_URL", "").strip().rstrip("/")
    if explicit:
        return explicit
    deadline = time.time() + wait
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(NGROK_API, timeout=1.5) as response:
                tunnels = json.load(response).get("tunnels", [])
            secure = [t for t in tunnels if str(t.get("public_url", "")).startswith("https://")]
            chosen = (secure or tunnels or [None])[0]
            if chosen:
                return str(chosen["public_url"]).rstrip("/")
        except Exception:
            pass
        time.sleep(1)
    return f"http://127.0.0.1:{port}"


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Authorize - Cody MCP</title>
<style>
body{{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#141517;color:#e7e9ea;font-family:Segoe UI,Helvetica,Arial,sans-serif}}
.card{{width:min(420px,90vw);background:#26282b;border:1px solid #34363a;border-radius:14px;padding:28px}}
h1{{font-size:20px;margin:0 0 6px}}p{{color:#9aa0a6;font-size:14px;line-height:1.5;margin:6px 0 18px}}
b{{color:#b5de71}}input{{width:100%;box-sizing:border-box;padding:11px 12px;border-radius:8px;border:1px solid #34363a;background:#141517;color:#e7e9ea;font-size:15px}}
input:focus{{outline:none;border-color:#b5de71}}
button{{margin-top:14px;width:100%;padding:11px;border:0;border-radius:8px;background:#b5de71;color:#111;font-weight:600;font-size:15px;cursor:pointer}}
button:hover{{background:#8fc24f}}.err{{color:#ef6b73;font-size:13px;margin-top:10px}}
</style></head><body><div class="card">
<h1>Cody MCP Server</h1>
<p><b>{client}</b> wants to connect to your server and run commands on this machine. Enter your access password to allow it.</p>
<form method="post" action="/consent">
<input type="hidden" name="rid" value="{rid}">
<input type="password" name="password" placeholder="Access password" autofocus autocomplete="current-password">
<button type="submit">Authorize</button>
{error}
</form></div></body></html>"""


class OwnerOAuthProvider(InMemoryOAuthProvider):
    def __init__(self, base_url: str, password: str, static_token: str):
        super().__init__(
            base_url=base_url,
            client_registration_options=ClientRegistrationOptions(enabled=True),
            revocation_options=RevocationOptions(enabled=True),
        )
        self._password = password
        self._static_token = static_token
        self._pending: dict = {}
        self._attempts: dict = {}
        self._load()

    def _load(self) -> None:
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        try:
            for item in data.get("clients", []):
                client = OAuthClientInformationFull.model_validate(item)
                self.clients[client.client_id] = client
            for item in data.get("access_tokens", []):
                token = StoredAccessToken.model_validate(item)
                self.access_tokens[token.token] = token
            for item in data.get("refresh_tokens", []):
                token = RefreshToken.model_validate(item)
                self.refresh_tokens[token.token] = token
            self._access_to_refresh_map.update(data.get("a2r", {}))
            self._refresh_to_access_map.update(data.get("r2a", {}))
        except Exception:
            self.clients.clear()
            self.access_tokens.clear()
            self.refresh_tokens.clear()

    def _save(self) -> None:
        data = {
            "clients": [c.model_dump(mode="json") for c in self.clients.values()],
            "access_tokens": [t.model_dump(mode="json") for t in self.access_tokens.values()],
            "refresh_tokens": [t.model_dump(mode="json") for t in self.refresh_tokens.values()],
            "a2r": self._access_to_refresh_map,
            "r2a": self._refresh_to_access_map,
        }
        try:
            STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            temp = STATE_FILE.with_suffix(".tmp")
            temp.write_text(json.dumps(data), encoding="utf-8")
            os.replace(temp, STATE_FILE)
        except OSError:
            pass

    async def register_client(self, client_info):
        await super().register_client(client_info)
        self._save()

    async def exchange_authorization_code(self, client, authorization_code):
        result = await super().exchange_authorization_code(client, authorization_code)
        self._save()
        return result

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        result = await super().exchange_refresh_token(client, refresh_token, scopes)
        self._save()
        return result

    async def revoke_token(self, token) -> None:
        await super().revoke_token(token)
        self._save()

    async def verify_token(self, token: str):
        if self._static_token and hmac.compare_digest(token.encode(), self._static_token.encode()):
            return AccessToken(token=token, client_id="static-token", scopes=list(self.required_scopes or []), expires_at=None)
        return await super().verify_token(token)

    async def authorize(self, client, params) -> str:
        if client.client_id not in self.clients:
            raise AuthorizeError(error="unauthorized_client", error_description="Client not registered.")
        now = time.time()
        for key in [k for k, v in self._pending.items() if v[2] < now]:
            del self._pending[key]
        rid = secrets.token_urlsafe(24)
        self._pending[rid] = (client.client_id, params, now + PENDING_TTL)
        return f"{str(self.base_url).rstrip('/')}/consent?{urlencode({'rid': rid})}"

    def _client_label(self, client_id: str, params) -> str:
        client = self.clients.get(client_id)
        name = (client.client_name if client else None) or "An application"
        host = urlparse(str(params.redirect_uri)).netloc
        return f"{name} ({host})" if host else name

    def _page(self, rid: str, client_id: str, params, error: str = "") -> str:
        return PAGE.format(
            client=html.escape(self._client_label(client_id, params)),
            rid=html.escape(rid, quote=True),
            error=f'<div class="err">{html.escape(error)}</div>' if error else "",
        )

    @staticmethod
    def _ip(request: Request) -> str:
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            return forwarded.split(",")[0].strip()
        return request.client.host if request.client else "?"

    def _throttled(self, ip: str) -> bool:
        now = time.time()
        count, start = self._attempts.get(ip, (0, now))
        if now - start > ATTEMPT_WINDOW:
            count, start = 0, now
        self._attempts[ip] = (count, start)
        return count >= MAX_ATTEMPTS

    def _fail(self, ip: str) -> None:
        count, start = self._attempts.get(ip, (0, time.time()))
        self._attempts[ip] = (count + 1, start)

    def _entry(self, rid: str):
        entry = self._pending.get(rid)
        if not entry or entry[2] < time.time():
            self._pending.pop(rid, None)
            return None
        return entry

    async def _consent_get(self, request: Request):
        rid = request.query_params.get("rid", "")
        entry = self._entry(rid)
        if not entry:
            return HTMLResponse("This authorization request has expired. Go back to Claude and connect again.", status_code=400)
        return HTMLResponse(self._page(rid, entry[0], entry[1]))

    async def _consent_post(self, request: Request):
        form = await request.form()
        rid = str(form.get("rid", ""))
        entry = self._entry(rid)
        if not entry:
            return HTMLResponse("This authorization request has expired. Go back to Claude and connect again.", status_code=400)
        client_id, params, _ = entry
        ip = self._ip(request)
        if self._throttled(ip):
            return HTMLResponse(self._page(rid, client_id, params, "Too many attempts. Wait a few minutes."), status_code=429)
        supplied = str(form.get("password", ""))
        if not hmac.compare_digest(supplied.encode(), self._password.encode()):
            self._fail(ip)
            return HTMLResponse(self._page(rid, client_id, params, "Wrong password."), status_code=401)
        self._pending.pop(rid, None)
        self._attempts.pop(ip, None)
        redirect = await super().authorize(self.clients[client_id], params)
        return RedirectResponse(redirect, status_code=302)

    def get_routes(self, mcp_path=None):
        routes = super().get_routes(mcp_path)
        routes.append(Route("/consent", endpoint=self._consent_get, methods=["GET"]))
        routes.append(Route("/consent", endpoint=self._consent_post, methods=["POST"]))
        return routes


class OwnerTokenVerifier(TokenVerifier):
    def __init__(self, token: str):
        super().__init__()
        self._token = token.encode()

    async def verify_token(self, token: str) -> AccessToken | None:
        if hmac.compare_digest(token.encode(), self._token):
            return AccessToken(token=token, client_id="owner", scopes=[])
        return None


def build_auth(port: int, mode: str | None = None):
    if mode is None and not auth_enabled():
        return None, None
    if mode == "token":
        return OwnerTokenVerifier(load_credentials()["token"]), None
    creds = load_credentials()
    base_url = resolve_public_url(port)
    return OwnerOAuthProvider(base_url, creds["password"], creds["token"]), {**creds, "url": base_url}
