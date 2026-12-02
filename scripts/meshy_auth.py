"""Sign in to Meshy's hosted MCP server with OAuth 2.1 (authorization code + PKCE, loopback callback).

Follows Meshy's hosted-server guide: discovery from the MCP server's protected resource metadata, dynamic client
registration as a public client, the `resource` indicator on every grant, `iss` checked on the callback, rotating
refresh tokens refreshed one at a time. A Meshy API key in ``MESHY_API_KEY`` replaces the sign-in (for automation);
it is read from the environment only and never stored.

Run ``python meshy_auth.py login|status|logout`` from this folder to manage the session by hand. Stdlib only.
"""
from __future__ import annotations

import base64
import hashlib
import html
import json
import os
import secrets
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen

import meshy_store

VERSION = "0.1.0"
USER_AGENT = f"meshy-unreal-canvas/{VERSION}"
RESOURCE = os.environ.get("MESHY_MCP_URL", "https://mcp.meshy.ai/mcp")
CLIENT_NAMES = ("Meshy for Unreal Canvas", "Unreal Canvas extension")
CLIENT_URI = "https://github.com/meshy-dev/meshy-unreal-canvas-extension"
CALLBACK_PATH = "/callback"
SIGN_IN_TIMEOUT = 600
EXPIRY_MARGIN = 60


class SignInRequired(RuntimeError):
    """No usable Meshy session, and this call may not open a sign-in."""


class SignInTimedOut(RuntimeError):
    """The browser sign-in was not finished in time. Not an ``OSError``, so the card shows its message."""


class TransientAuthError(RuntimeError):
    """Meshy could not check or refresh the credential just now. Keep the tokens; try again."""


# --- HTTP ----------------------------------------------------------------------------------------------------------

def http(method: str, url: str, *, form: dict | None = None, body: dict | None = None,
         headers: dict | None = None, timeout: float = 30) -> tuple[int, dict, bytes]:
    if urlsplit(url).scheme != "https" and not url.startswith("http://127.0.0.1"):
        raise ValueError("Meshy endpoints must use https")
    data = None
    sent = {"User-Agent": USER_AGENT, "Accept": "application/json", **(headers or {})}
    if form is not None:
        data = urlencode(form).encode()
        sent["Content-Type"] = "application/x-www-form-urlencoded"
    elif body is not None:
        data = json.dumps(body).encode()
        sent["Content-Type"] = "application/json"
    request = Request(url, data=data, headers=sent, method=method)
    try:
        with urlopen(request, timeout=timeout) as response:
            return response.status, {k.lower(): v for k, v in response.headers.items()}, response.read()
    except HTTPError as error:
        return error.code, {k.lower(): v for k, v in (error.headers or {}).items()}, error.read()


def _json(payload: bytes) -> dict:
    try:
        value = json.loads(payload or b"{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _oauth_error(status: int, payload: bytes) -> str:
    return str(_json(payload).get("error") or f"http_{status}")


# --- Discovery and registration ------------------------------------------------------------------------------------

def discover(resource: str = RESOURCE) -> dict:
    parts = urlsplit(resource)
    metadata_url = f"{parts.scheme}://{parts.netloc}/.well-known/oauth-protected-resource{parts.path}"
    status, _, payload = http("GET", metadata_url)
    prm = _json(payload)
    if status != 200 or prm.get("resource") != resource or not prm.get("authorization_servers"):
        raise RuntimeError("Meshy's MCP server did not describe its sign-in")
    issuer = prm["authorization_servers"][0]
    status, _, payload = http("GET", issuer.rstrip("/") + "/.well-known/oauth-authorization-server")
    asm = _json(payload)
    if status != 200 or asm.get("issuer") != issuer:
        raise RuntimeError("Meshy's sign-in server did not describe itself")
    if "S256" not in asm.get("code_challenge_methods_supported", []):
        raise RuntimeError("Meshy's sign-in server does not offer PKCE")
    keys = ("authorization_endpoint", "token_endpoint", "registration_endpoint", "revocation_endpoint")
    return {"resource": resource, "issuer": issuer, **{k: asm.get(k) for k in keys}}


def register(server: dict) -> dict:
    """Register this extension as a public client with a loopback callback (RFC 7591)."""
    last = None
    for name in CLIENT_NAMES:
        status, _, payload = http("POST", server["registration_endpoint"], body={
            "client_name": name,
            "client_uri": CLIENT_URI,
            "redirect_uris": [f"http://127.0.0.1{CALLBACK_PATH}"],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        })
        client = _json(payload)
        if status in (200, 201) and client.get("client_id"):
            loopback = [u for u in client.get("redirect_uris", []) if u.startswith("http://127.0.0.1")]
            if not loopback:
                raise RuntimeError("Meshy did not accept a loopback callback for this extension")
            return {"client_id": client["client_id"], "redirect_uri": loopback[0], "client_name": name}
        last = _oauth_error(status, payload)
        if last != "invalid_client_metadata":
            break
    raise RuntimeError(f"Meshy refused to register this extension ({last})")


# --- Sign-in -------------------------------------------------------------------------------------------------------

def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class _Callback(BaseHTTPRequestHandler):
    result: dict | None = None
    done: threading.Event

    def do_GET(self):  # noqa: N802 - http.server API
        parts = urlsplit(self.path)
        if parts.path != CALLBACK_PATH:
            self.send_error(404)
            return
        type(self).result = {k: v[0] for k, v in parse_qs(parts.query).items()}
        ok = "code" in type(self).result
        message = ("Signed in to Meshy. You can close this tab and go back to Unreal Canvas." if ok else
                   "Meshy sign-in did not finish. Go back to Unreal Canvas and try again.")
        page = f"<!doctype html><meta charset=utf-8><title>Meshy</title><p>{html.escape(message)}</p>".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.end_headers()
        self.wfile.write(page)
        type(self).done.set()

    def log_message(self, *args):  # keep the worker's stderr free of request lines
        pass


def sign_in(tick, *, open_browser=webbrowser.open) -> dict:
    """Run the browser sign-in and store the session. ``tick(message)`` reports what the user should do; it may
    raise to cancel (the worker's cancel), which closes the callback server."""
    server = discover()
    session = meshy_store.load()
    client = None
    if session.get("issuer") == server["issuer"] and session.get("client_id"):
        client = {k: session[k] for k in ("client_id", "redirect_uri", "client_name") if k in session}
    if client is None:
        tick("Registering Unreal Canvas with Meshy")
        client = register(server)

    verifier = _b64url(secrets.token_bytes(32))
    challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
    state = secrets.token_urlsafe(24)
    handler = type("Callback", (_Callback,), {"result": None, "done": threading.Event()})
    httpd = HTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=httpd.serve_forever, name="meshy-callback", daemon=True)
    thread.start()
    try:
        redirect_uri = f"http://127.0.0.1:{httpd.server_port}{urlsplit(client['redirect_uri']).path}"
        url = server["authorization_endpoint"] + "?" + urlencode({
            "response_type": "code",
            "client_id": client["client_id"],
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": server["resource"],
            "state": state,
        })
        opened = False
        try:
            opened = open_browser(url)
        except Exception:  # noqa: BLE001 - no browser is not fatal; the URL is shown instead
            opened = False
        tick("Approve Unreal Canvas on the Meshy page in your browser" if opened else
             f"Open this link to sign in to Meshy: {url}")
        deadline = time.monotonic() + SIGN_IN_TIMEOUT
        last_tick = time.monotonic()
        while not handler.done.wait(1.0):
            if time.monotonic() > deadline:
                raise SignInTimedOut(f"Sign-in timed out: sign in to Meshy and approve Unreal Canvas in your browser "
                                     f"within {SIGN_IN_TIMEOUT // 60} minutes, then run this card again")
            if time.monotonic() - last_tick > 15:
                tick("Waiting for you to approve Unreal Canvas on the Meshy page")
                last_tick = time.monotonic()
    finally:
        httpd.shutdown()
        httpd.server_close()

    result = handler.result or {}
    if result.get("state") != state:
        raise RuntimeError("Meshy sign-in answered for another request")
    if result.get("iss") and result["iss"] != server["issuer"]:
        raise RuntimeError("Meshy sign-in answered from an unexpected issuer")
    if "error" in result:
        raise RuntimeError(f"Meshy sign-in was not approved ({result['error']})")
    if "code" not in result:
        raise RuntimeError("Meshy sign-in returned no code")

    tick("Finishing Meshy sign-in")
    status, _, payload = http("POST", server["token_endpoint"], form={
        "grant_type": "authorization_code",
        "code": result["code"],
        "redirect_uri": redirect_uri,
        "client_id": client["client_id"],
        "code_verifier": verifier,
        "resource": server["resource"],
    })
    tokens = _json(payload)
    if status != 200 or not tokens.get("access_token"):
        error = _oauth_error(status, payload)
        if error == "invalid_client":
            client = None
        _save(server, client, None)
        raise RuntimeError(f"Meshy sign-in failed ({error})")
    return _save(server, client, tokens)


def _save(server: dict, client: dict | None, tokens: dict | None, previous: dict | None = None) -> dict:
    session = {
        "resource": server["resource"],
        "issuer": server["issuer"],
        "token_endpoint": server["token_endpoint"],
        "revocation_endpoint": server.get("revocation_endpoint"),
        "authorization_endpoint": server.get("authorization_endpoint"),
        "registration_endpoint": server.get("registration_endpoint"),
    }
    if client:
        session.update(client)
    if tokens:
        session["access_token"] = tokens["access_token"]
        session["expires_at"] = time.time() + float(tokens.get("expires_in") or 900)
        refresh = tokens.get("refresh_token") or (previous or {}).get("refresh_token")
        if refresh:
            session["refresh_token"] = refresh
    meshy_store.save(session)
    return session


def signed_in(session: dict | None = None) -> bool:
    if os.environ.get("MESHY_API_KEY"):
        return True
    session = meshy_store.load() if session is None else session
    return bool(session.get("refresh_token") or session.get("access_token"))


def _fresh(session: dict, rejected: str | None) -> bool:
    token = session.get("access_token")
    return bool(token) and token != rejected and float(session.get("expires_at", 0)) - EXPIRY_MARGIN > time.time()


def access_token(tick, *, rejected: str | None = None, interactive: bool = True) -> str:
    """A bearer for the MCP server: the API key from the environment, the stored access token while it is fresh,
    else a refreshed one, else (``interactive``) a new browser sign-in. ``rejected`` is a token the server just
    refused with ``invalid_token``."""
    key = os.environ.get("MESHY_API_KEY")
    if key:
        return key
    session = meshy_store.load()
    if _fresh(session, rejected):
        return session["access_token"]
    with meshy_store.locked(tick):
        session = meshy_store.load()  # another process may have refreshed while this one waited
        if _fresh(session, rejected):
            return session["access_token"]
        if session.get("refresh_token"):
            tick("Refreshing the Meshy sign-in")
            form = {"grant_type": "refresh_token", "refresh_token": session["refresh_token"],
                    "client_id": session["client_id"], "resource": session["resource"]}
            try:
                status, headers, payload = http("POST", session["token_endpoint"], form=form)
            except (URLError, OSError, TimeoutError):
                raise TransientAuthError("Could not reach Meshy to refresh the sign-in") from None
            tokens = _json(payload)
            if status == 200 and tokens.get("access_token"):
                server = {k: session.get(k) for k in ("resource", "issuer", "token_endpoint", "revocation_endpoint",
                                                     "authorization_endpoint", "registration_endpoint")}
                client = {k: session[k] for k in ("client_id", "redirect_uri", "client_name") if k in session}
                # Refresh tokens rotate: the new one is stored before the new access token is used.
                return _save(server, client, tokens, previous=session)["access_token"]
            if status in (429, 503) or status >= 500:
                raise TransientAuthError("Meshy could not refresh the sign-in just now; try again")
            error = _oauth_error(status, payload)
            for key_name in ("access_token", "refresh_token", "expires_at"):
                session.pop(key_name, None)
            if error == "invalid_client":
                session.pop("client_id", None)
                session.pop("redirect_uri", None)
            meshy_store.save(session)
        if not interactive:
            raise SignInRequired("Sign in to Meshy first: run the Meshy Sign In card")
        return sign_in(tick)["access_token"]


def sign_out() -> bool:
    """Revoke the authorization (best effort) and forget the tokens. Keeps the client registration."""
    with meshy_store.locked():
        session = meshy_store.load()
        token = session.get("refresh_token") or session.get("access_token")
        if token and session.get("revocation_endpoint") and session.get("client_id"):
            try:
                http("POST", session["revocation_endpoint"], form={"token": token, "client_id": session["client_id"]})
            except (URLError, OSError, TimeoutError):
                pass
        had = bool(token)
        for key_name in ("access_token", "refresh_token", "expires_at"):
            session.pop(key_name, None)
        if session:
            meshy_store.save(session)
        return had


def _cli(argv: list[str]) -> int:
    command = argv[1] if len(argv) > 1 else "status"
    if command == "login":
        access_token(print, interactive=True)
        print("Signed in to Meshy")
    elif command == "logout":
        print("Signed out of Meshy" if sign_out() else "No Meshy session was saved")
    elif command == "status":
        print("Session saved" if signed_in() else "Sign-in required")
    else:
        print("usage: meshy_auth.py login|status|logout", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(_cli(sys.argv))
