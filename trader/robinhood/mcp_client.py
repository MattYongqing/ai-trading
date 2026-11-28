"""Client for Robinhood's official Agentic Trading MCP server.

Sign-in uses OAuth (dynamic client registration + PKCE): the first time, run
`python -m trader robinhood login` on a computer with a browser. Tokens are saved to
<state_dir>/robinhood_oauth.json and refreshed automatically after that. The bot never
sees your Robinhood password.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import anyio

log = logging.getLogger(__name__)

SERVER_URL = "https://agent.robinhood.com/mcp/trading"
CALLBACK_PORT = int(os.environ.get("ROBINHOOD_CALLBACK_PORT", "8765"))
REDIRECT_URI = f"http://127.0.0.1:{CALLBACK_PORT}/callback"  # loopback IP literal (RFC 8252)


class LoginRequired(RuntimeError):
    pass


class FileTokenStorage:
    """Stores OAuth tokens + client registration in one JSON file (keep it private)."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def _read(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def _write(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.path)

    async def get_tokens(self):
        from mcp.shared.auth import OAuthToken
        t = self._read().get("tokens")
        return OAuthToken.model_validate(t) if t else None

    async def set_tokens(self, tokens) -> None:
        d = self._read()
        d["tokens"] = tokens.model_dump(mode="json", exclude_none=True)
        self._write(d)

    async def get_client_info(self):
        from mcp.shared.auth import OAuthClientInformationFull
        c = self._read().get("client")
        return OAuthClientInformationFull.model_validate(c) if c else None

    async def set_client_info(self, info) -> None:
        d = self._read()
        d["client"] = info.model_dump(mode="json", exclude_none=True)
        self._write(d)

    def has_tokens(self) -> bool:
        return bool(self._read().get("tokens"))


def _callback_server() -> tuple[HTTPServer, dict]:
    result: dict = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            q = parse_qs(urlparse(self.path).query)
            result["code"] = (q.get("code") or [None])[0]
            result["state"] = (q.get("state") or [None])[0]
            result["error"] = (q.get("error") or [None])[0]
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            msg = "Robinhood connected. You can close this tab." if result["code"] else f"Login failed: {result['error']}"
            self.wfile.write(f"<html><body style='font-family:sans-serif;padding:40px'><h2>{msg}</h2></body></html>".encode())

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", CALLBACK_PORT), Handler)
    return srv, result


class OAuthMCP:
    """Synchronous wrapper around a remote MCP server that uses OAuth sign-in.
    Each call opens a short session (the bots make only a few calls a day)."""

    LOGIN_CMD = "python -m trader robinhood login"

    def __init__(self, state_dir: Path, interactive: bool = False, server_url: str = SERVER_URL,
                 token_file: str = "robinhood_oauth.json", client_name: str = "Paper Trader (ai-trading)"):
        self.storage = FileTokenStorage(Path(state_dir) / token_file)
        self.interactive = interactive
        self.server_url = server_url
        self.client_name = client_name
        self._tools: dict[str, dict] | None = None

    # ------------------------------------------------------------------ auth
    def _provider(self):
        from mcp.client.auth import OAuthClientProvider
        from mcp.shared.auth import OAuthClientMetadata

        meta = OAuthClientMetadata(client_name=self.client_name, redirect_uris=[REDIRECT_URI],
                                   grant_types=["authorization_code", "refresh_token"], response_types=["code"],
                                   token_endpoint_auth_method="none")
        holder: dict = {}

        async def redirect_handler(url: str) -> None:
            if not self.interactive:
                raise LoginRequired(f"Sign-in needed: run `{self.LOGIN_CMD}` on your PC")
            srv, result = _callback_server()
            holder["srv"], holder["result"] = srv, result
            threading.Thread(target=srv.handle_request, daemon=True).start()
            print("\nOpening the sign-in page in your browser. If it doesn't open, visit:\n" + url + "\n")
            webbrowser.open(url)

        async def callback_handler():
            for _ in range(600):  # wait up to 5 minutes
                r = holder.get("result", {})
                if r.get("code") or r.get("error"):
                    break
                await anyio.sleep(0.5)
            srv = holder.get("srv")
            if srv:
                srv.server_close()
            r = holder.get("result", {})
            if not r.get("code"):
                raise LoginRequired(f"Sign-in did not complete ({r.get('error') or 'timed out'})")
            return r["code"], r.get("state")

        return OAuthClientProvider(server_url=self.server_url, client_metadata=meta, storage=self.storage,
                                   redirect_handler=redirect_handler, callback_handler=callback_handler)

    # ------------------------------------------------------------------ calls
    async def _session_call(self, fn):
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client
        async with streamablehttp_client(self.server_url, auth=self._provider(), timeout=30) as (r, w, _):
            async with ClientSession(r, w) as session:
                await session.initialize()
                return await fn(session)

    def _run(self, fn):
        if not self.interactive and not self.storage.has_tokens():
            raise LoginRequired(f"Not connected yet: run `{self.LOGIN_CMD}` on your PC")
        try:
            return anyio.run(self._session_call, fn)
        except LoginRequired:
            raise
        except BaseException as e:  # unwrap anyio exception groups for a readable message
            inner = e
            while hasattr(inner, "exceptions") and inner.exceptions:
                inner = inner.exceptions[0]
            if isinstance(inner, LoginRequired):
                raise inner
            raise RuntimeError(f"MCP error ({self.server_url}): {type(inner).__name__}: {inner}") from e

    def tools(self) -> dict[str, dict]:
        """{tool name: {"description": ..., "input_schema": {...}}} (cached)."""
        if self._tools is None:
            async def go(session):
                res = await session.list_tools()
                return {t.name: {"description": t.description or "", "input_schema": t.inputSchema or {}} for t in res.tools}
            self._tools = self._run(go)
        return self._tools

    def params_of(self, tool: str) -> dict:
        return (self.tools().get(tool, {}).get("input_schema") or {}).get("properties", {}) or {}

    def call(self, tool: str, args: dict | None = None) -> Any:
        args = {k: v for k, v in (args or {}).items() if v is not None}

        async def go(session):
            res = await session.call_tool(tool, args)
            return res
        res = self._run(go)
        payload = parse_result(res)
        if getattr(res, "isError", False):
            raise RuntimeError(f"{tool} failed: {payload}")
        return payload


def _call_many_impl(self, pairs):
    async def go(session):
        out = []
        for tool, args in pairs:
            try:
                res = await session.call_tool(tool, {k: v for k, v in (args or {}).items() if v is not None})
                data = parse_result(res)
                out.append(RuntimeError(f"{tool} failed: {data}") if getattr(res, "isError", False) else data)
            except Exception as e:  # one failed lookup shouldn't sink the rest
                out.append(e)
        return out
    return self._run(go)


OAuthMCP.call_many = _call_many_impl  # [(tool, args), ...] over ONE session -> [result or Exception, ...]


class RobinhoodMCP(OAuthMCP):
    LOGIN_CMD = "python -m trader robinhood login"


def parse_result(res) -> Any:
    """MCP tool result -> Python data. Robinhood wraps replies as {"data": ..., "guide": ...}."""
    sc = getattr(res, "structuredContent", None)
    if sc:
        data = sc["result"] if isinstance(sc, dict) and set(sc) == {"result"} else sc
    else:
        data = "\n".join(c.text for c in (getattr(res, "content", None) or []) if getattr(c, "type", "") == "text")
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (json.JSONDecodeError, TypeError):
            return data
    if isinstance(data, dict) and "data" in data and set(data) <= {"data", "guide", "meta", "warnings"}:
        return data["data"]
    return data
