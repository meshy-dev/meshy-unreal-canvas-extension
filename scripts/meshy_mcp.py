"""A minimal client for Meshy's hosted MCP server, which is stateless Streamable HTTP with JSON answers: each MCP
message is one POST carrying its own bearer, with no session to keep. Stdlib only.

Run ``python meshy_mcp.py tools`` from this folder to print the server's tools and their input schemas, or
``python meshy_mcp.py call <tool> '<json arguments>'`` to call one (a create tool spends credits).
"""
from __future__ import annotations

import itertools
import json
import sys
import time
from urllib.error import URLError

import meshy_auth

PROTOCOL_VERSION = "2025-11-25"
MAX_RETRIES = 3
INVALID_PARAMS = -32602  # JSON-RPC; the server's answer to a tool it does not offer
CREATE_TOOLS = frozenset({
    "image_to_3d",
    "multi_image_to_3d",
    "text_to_3d_preview",
    "text_to_3d_refine",
    "text_to_image",
    "image_to_image",
    "texture_model",
    "remesh_model",
    "rig_model",
    "animate_model",
    "text_to_motion",
})
_ids = itertools.count(1)


class ToolError(RuntimeError):
    """The server refused a tool call; the message is the server's reason."""


class ToolUnavailable(RuntimeError):
    """The server does not offer this tool to this sign-in right now."""


class RpcError(RuntimeError):
    """The server refused an MCP request; ``code`` is its JSON-RPC error code."""

    def __init__(self, message: str, code=None):
        super().__init__(message)
        self.code = code


class CreateRejected(RuntimeError):
    """The server rejected a create with 401 and refreshing failed before a second dispatch."""


class NetworkError(RuntimeError):
    """Meshy could not be reached, or answered that it is busy or broken (HTTP 429 or 5xx), after a few quick retries.
    The call may be tried again."""


class Client:
    def __init__(self, tick=lambda message: None, *, interactive: bool = True, resource: str | None = None,
                 pause=None):
        self.tick = tick
        self.pause = pause or time.sleep  # waits between retries, and may raise to end the call
        self.interactive = interactive
        self.resource = resource or meshy_auth.RESOURCE
        self.protocol = PROTOCOL_VERSION
        self._token = None
        self._initialized = False
        self.bound_account: tuple[str, str] | None = None
        self.before_create = None

    # --- transport ---

    def _post(self, message: dict, *, expect_reply: bool = True, allow_transport_retry: bool = True) -> dict | None:
        if self._token is None:
            self._token = meshy_auth.access_token(self.tick, interactive=self.interactive)
        refreshed = False
        max_attempts = (MAX_RETRIES + 1) if allow_transport_retry else 1
        attempt = 0
        while attempt < max_attempts:
            # A refresh or interactive sign-in can replace the bearer even during a create's 401 retry.
            if self.bound_account is not None:
                meshy_auth.check_bearer(self.bound_account, self.resource, self._token)
            if self.before_create and message.get("method") == "tools/call":
                name = message["params"]["name"]
                if name in CREATE_TOOLS:
                    self.before_create(name)
            headers = {
                "Authorization": "Bearer " + self._token,
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": self.protocol,
            }
            try:
                status, response_headers, payload = meshy_auth.http("POST", self.resource, body=message,
                                                                    headers=headers, timeout=90)
            except (URLError, OSError, TimeoutError):
                attempt += 1
                if attempt >= max_attempts:
                    raise NetworkError("Could not reach Meshy") from None
                self.pause(2 ** (attempt - 1))
                continue
            if status == 401 and not refreshed and "invalid_token" in response_headers.get("www-authenticate", ""):
                refreshed = True
                try:
                    self._token = meshy_auth.access_token(self.tick, rejected=self._token, interactive=self.interactive)
                except Exception as error:
                    # Only this refresh is known to be between a definitive rejection and any retry.
                    # A failure of the next HTTP request must retain the pending create.
                    if (not allow_transport_retry and message.get("method") == "tools/call"
                            and message["params"]["name"] in CREATE_TOOLS):
                        raise CreateRejected("Meshy rejected this step and could not refresh the sign-in. "
                                             "Check your sign-in and recover any earlier step.") from error
                    raise
                continue
            if status == 401:
                self._token = None
                raise meshy_auth.SignInRequired("Meshy refused the sign-in; run the Meshy Sign In card again")
            if status == 403:
                raise RuntimeError("Meshy refused this request (403); an API key with an IP allowlist cannot be used")
            if status == 429 or status >= 500:
                attempt += 1
                if attempt >= max_attempts:
                    raise NetworkError(f"Meshy is not answering just now (HTTP {status})")
                delay = response_headers.get("retry-after", "")
                self.pause(min(float(delay), 30.0) if delay.replace(".", "", 1).isdigit() else 2 ** (attempt - 1))
                continue
            if status == 202 and not expect_reply:
                return None
            if status != 200:
                raise RuntimeError(f"Meshy MCP answered HTTP {status}")
            return _reply(response_headers.get("content-type", ""), payload, message.get("id"))
        raise RuntimeError("Meshy MCP kept refusing the request; try again later")

    def _rpc(self, method: str, params: dict | None = None, *, allow_transport_retry: bool = True) -> dict:
        request_id = next(_ids)
        reply = self._post(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}},
            allow_transport_retry=allow_transport_retry,
        )
        if reply is None:
            raise RuntimeError(f"Meshy MCP gave no answer to {method}")
        if "error" in reply:
            error = reply["error"] or {}
            raise RpcError(f"Meshy MCP refused {method}: {error.get('message') or error.get('code')}", error.get("code"))
        return reply.get("result") or {}

    def initialize(self) -> dict:
        result = self._rpc("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "meshy-unreal-canvas", "version": meshy_auth.VERSION},
        })
        self.protocol = result.get("protocolVersion") or PROTOCOL_VERSION
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, expect_reply=False)
        self._initialized = True
        return result

    # --- API ---

    def list_tools(self) -> list[dict]:
        if not self._initialized:
            self.initialize()
        tools, cursor = [], None
        while True:
            result = self._rpc("tools/list", {"cursor": cursor} if cursor else {})
            tools.extend(result.get("tools") or [])
            cursor = result.get("nextCursor")
            if not cursor:
                return tools

    def call(self, name: str, arguments: dict) -> dict:
        if not self._initialized:
            self.initialize()
        try:
            result = self._rpc(
                "tools/call",
                {"name": name, "arguments": arguments},
                allow_transport_retry=(name not in CREATE_TOOLS),
            )
        except RpcError as error:
            if error.code == INVALID_PARAMS and "unknown tool" in str(error):
                raise ToolUnavailable(f"Meshy is not offering {name} right now. Try again later; if it keeps "
                                      "happening, update Meshy for Unreal Canvas.") from None
            raise
        texts = [block.get("text", "") for block in result.get("content") or [] if block.get("type") == "text"]
        if result.get("isError"):
            raise ToolError(f"{name}: " + (" ".join(texts).strip() or "refused by Meshy"))
        if isinstance(result.get("structuredContent"), dict):
            return result["structuredContent"]
        for text in texts:
            try:
                value = json.loads(text)
            except ValueError:
                continue
            if isinstance(value, dict):
                return value
        return {"text": "\n".join(texts)}


def _reply(content_type: str, payload: bytes, request_id) -> dict | None:
    if "text/event-stream" in content_type:
        for line in payload.decode("utf-8", "replace").splitlines():
            if not line.startswith("data:"):
                continue
            try:
                message = json.loads(line[5:].strip())
            except ValueError:
                continue
            if isinstance(message, dict) and message.get("id") == request_id:
                return message
        return None
    try:
        message = json.loads(payload or b"null")
    except ValueError:
        raise RuntimeError("Meshy MCP answered with something other than JSON") from None
    if isinstance(message, list):
        message = next((m for m in message if isinstance(m, dict) and m.get("id") == request_id), None)
    return message if isinstance(message, dict) else None


def _cli(argv: list[str]) -> int:
    client = Client(print)
    if len(argv) > 1 and argv[1] == "tools":
        print(json.dumps(client.list_tools(), indent=2, ensure_ascii=False))
        return 0
    if len(argv) > 2 and argv[1] == "call":
        arguments = json.loads(argv[3]) if len(argv) > 3 else {}
        print(json.dumps(client.call(argv[2], arguments), indent=2, ensure_ascii=False))
        return 0
    print("usage: meshy_mcp.py tools | call <tool> '<json>'", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(_cli(sys.argv))
