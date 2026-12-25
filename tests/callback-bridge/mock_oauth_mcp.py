#!/usr/bin/env python3
"""Minimal mock OAuth 2.1 + MCP (streamable HTTP) server for the callback-bridge
self-test.  Stdlib only.  Listens on 127.0.0.1:<port>; request log is appended
as JSON lines to the path given by --log (secrets are not written verbatim).

Endpoints:
  POST /mcp                                         (401 challenge until Bearer token)
  GET  /.well-known/oauth-protected-resource/mcp
  GET  /.well-known/oauth-protected-resource
  GET  /.well-known/oauth-authorization-server
  POST /register                                    (DCR)
  GET  /authorize                                   (302 to redirect_uri?code&state)
  POST /token                                       (PKCE S256 verification)
  POST /revoke
"""
import argparse
import base64
import hashlib
import json
import secrets
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ACCESS_PREFIX = "mock-access-token"
REFRESH_PREFIX = "mock-refresh-token"


class State:
    def __init__(self, log_path):
        self.log_path = log_path
        self.lock = threading.Lock()
        self.clients = {}
        self.codes = {}
        self.access_tokens = set()
        self.refresh_tokens = set()

    def log(self, entry):
        entry = {"ts": time.time(), **entry}
        with self.lock:
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def new_token(self, prefix):
        return f"{prefix}-{secrets.token_hex(12)}"


def b64url_sha256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def make_handler(state: State, issuer: str, resource: str):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def _send(self, status, body, headers=None, content_type="application/json"):
            if isinstance(body, (dict, list)):
                payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            elif isinstance(body, str):
                payload = body.encode("utf-8")
            else:
                payload = body
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)

        def _read_body(self):
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            return self.rfile.read(length) if length > 0 else b""

        def do_GET(self):
            self._handle("GET")

        def do_POST(self):
            self._handle("POST")

        def do_HEAD(self):
            self._handle("HEAD")

        def _handle(self, method):
            u = urllib.parse.urlsplit(self.path)
            path = u.path
            q = urllib.parse.parse_qs(u.query, keep_blank_values=True)
            body = self._read_body() if method == "POST" else b""
            if path == "/mcp":
                self._mcp(method, body)
                return
            if path in ("/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-protected-resource"):
                state.log({"kind": "protected_resource_metadata", "path": path})
                self._send(200, {
                    "resource": resource,
                    "authorization_servers": [issuer],
                    "scopes_supported": ["mcp"],
                    "bearer_methods_supported": ["header"],
                })
                return
            if path == "/.well-known/oauth-authorization-server":
                state.log({"kind": "authorization_server_metadata", "path": path})
                self._send(200, {
                    "issuer": issuer,
                    "authorization_endpoint": f"{issuer}/authorize",
                    "token_endpoint": f"{issuer}/token",
                    "registration_endpoint": f"{issuer}/register",
                    "revocation_endpoint": f"{issuer}/revoke",
                    "response_types_supported": ["code"],
                    "grant_types_supported": ["authorization_code", "refresh_token"],
                    "token_endpoint_auth_methods_supported": ["none"],
                    "revocation_endpoint_auth_methods_supported": ["none"],
                    "code_challenge_methods_supported": ["S256"],
                    "scopes_supported": ["mcp"],
                })
                return
            if path == "/register" and method == "POST":
                self._register(body)
                return
            if path == "/authorize" and method in ("GET", "HEAD"):
                self._authorize(q)
                return
            if path == "/token" and method == "POST":
                self._token(body)
                return
            if path == "/revoke" and method == "POST":
                state.log({"kind": "revoke", "bodyLen": len(body)})
                self._send(200, {})
                return
            state.log({"kind": "unknown", "method": method, "path": path})
            self._send(404, {"error": "not_found"})

        def _mcp(self, method, body):
            auth = self.headers.get("Authorization", "")
            ok = auth.startswith("Bearer ") and auth[7:] in state.access_tokens
            if not ok:
                state.log({
                    "kind": "mcp_unauthorized",
                    "method": method,
                    "accept": self.headers.get("Accept", ""),
                    "hasAuth": bool(auth),
                })
                self._send(401, {"error": "unauthorized"}, {
                    "WWW-Authenticate": f'Bearer resource_metadata="{issuer}/.well-known/oauth-protected-resource/mcp"',
                })
                return
            if method != "POST":
                self._send(405, {"error": "method_not_allowed"})
                return
            try:
                req = json.loads(body.decode("utf-8"))
            except Exception:
                self._send(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
                return
            rpc_method = req.get("method")
            req_id = req.get("id")
            state.log({"kind": "mcp_authorized", "rpcMethod": rpc_method, "hasId": req_id is not None})
            if rpc_method == "initialize":
                proto = (req.get("params") or {}).get("protocolVersion") or "2025-03-26"
                self._send(200, {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": proto,
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "mock-oauth-mcp", "version": "1.0.0"},
                    },
                }, {"Mcp-Session-Id": "mock-session-1"})
                return
            if rpc_method and rpc_method.startswith("notifications/"):
                self._send(202, b"", content_type="application/json")
                return
            if rpc_method == "tools/list":
                self._send(200, {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"tools": [{
                        "name": "mock_echo",
                        "description": "Mock echo tool",
                        "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}},
                    }]},
                })
                return
            if rpc_method == "tools/call":
                self._send(200, {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": "mock-ok"}]},
                })
                return
            self._send(200, {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"method not found: {rpc_method}"},
            })

        def _register(self, body):
            try:
                req = json.loads(body.decode("utf-8"))
            except Exception:
                self._send(400, {"error": "invalid_client_metadata"})
                return
            redirect_uris = req.get("redirect_uris") or []
            if not isinstance(redirect_uris, list) or not redirect_uris:
                self._send(400, {"error": "invalid_redirect_uri"})
                return
            client_id = "mock-client-" + secrets.token_hex(4)
            state.clients[client_id] = {"redirect_uris": redirect_uris}
            state.log({
                "kind": "register",
                "client_id": client_id,
                "redirect_uris": redirect_uris,
                "grant_types": req.get("grant_types"),
                "response_types": req.get("response_types"),
                "token_endpoint_auth_method": req.get("token_endpoint_auth_method"),
                "client_name": req.get("client_name"),
            })
            self._send(201, {
                "client_id": client_id,
                "client_id_issued_at": int(time.time()),
                "client_secret_expires_at": 0,
                "redirect_uris": redirect_uris,
                "grant_types": req.get("grant_types") or ["authorization_code", "refresh_token"],
                "response_types": req.get("response_types") or ["code"],
                "token_endpoint_auth_method": "none",
                "client_name": req.get("client_name"),
            })

        def _authorize(self, q):
            def first(name):
                vals = q.get(name) or []
                return vals[0] if vals else None

            record = {
                "kind": "authorize",
                "response_type": first("response_type"),
                "client_id": first("client_id"),
                "redirect_uri": first("redirect_uri"),
                "statePresent": bool(first("state")),
                "stateLen": len(first("state") or ""),
                "code_challenge_method": first("code_challenge_method"),
                "code_challenge_len": len(first("code_challenge") or ""),
                "scope": first("scope"),
                "resource": first("resource"),
            }
            state.log(record)
            client_id = first("client_id")
            redirect_uri = first("redirect_uri")
            client = state.clients.get(client_id)
            if not client:
                self._send(400, {"error": "invalid_client"})
                return
            if redirect_uri not in client["redirect_uris"]:
                self._send(400, {"error": "invalid_redirect_uri"})
                return
            if first("response_type") != "code" or not first("state") or not first("code_challenge") or first("code_challenge_method") != "S256":
                self._send(400, {"error": "invalid_request"})
                return
            code = "mockcode-" + secrets.token_hex(12)
            state.codes[code] = {
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "challenge": first("code_challenge"),
                "created": time.time(),
            }
            sep = "&" if urllib.parse.urlsplit(redirect_uri).query else "?"
            loc = f"{redirect_uri}{sep}" + urllib.parse.urlencode({"code": code, "state": first("state")})
            state.log({"kind": "authorize_redirect", "to": redirect_uri, "codeLen": len(code)})
            self._send(302, b"", {"Location": loc})

        def _token(self, body):
            form = urllib.parse.parse_qs(body.decode("utf-8", errors="replace"), keep_blank_values=True)

            def first(name):
                vals = form.get(name) or []
                return vals[0] if vals else None

            grant = first("grant_type")
            client_id = first("client_id")
            if grant == "authorization_code":
                code = first("code") or ""
                rec = state.codes.get(code)
                verifier = first("code_verifier") or ""
                record = {
                    "kind": "token",
                    "grant_type": grant,
                    "client_id": client_id,
                    "codeLen": len(code),
                    "hasVerifier": bool(verifier),
                    "redirect_uri": first("redirect_uri"),
                }
                if not rec:
                    state.log({**record, "result": "invalid_grant"})
                    self._send(400, {"error": "invalid_grant"})
                    return
                if client_id != rec["client_id"] or first("redirect_uri") != rec["redirect_uri"]:
                    state.log({**record, "result": "client_or_redirect_mismatch"})
                    self._send(400, {"error": "invalid_grant"})
                    return
                if b64url_sha256(verifier) != rec["challenge"]:
                    state.log({**record, "result": "pkce_failed"})
                    self._send(400, {"error": "invalid_grant", "error_description": "PKCE verification failed"})
                    return
                state.codes.pop(code, None)
                access = state.new_token(ACCESS_PREFIX)
                refresh = state.new_token(REFRESH_PREFIX)
                state.access_tokens.add(access)
                state.refresh_tokens.add(refresh)
                state.log({**record, "result": "ok"})
                self._send(200, {
                    "access_token": access,
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "refresh_token": refresh,
                    "scope": "mcp",
                })
                return
            if grant == "refresh_token":
                refresh = first("refresh_token") or ""
                record = {"kind": "token", "grant_type": grant, "client_id": client_id, "refreshValid": refresh in state.refresh_tokens}
                if refresh not in state.refresh_tokens:
                    state.log({**record, "result": "invalid_grant"})
                    self._send(400, {"error": "invalid_grant"})
                    return
                access = state.new_token(ACCESS_PREFIX)
                state.access_tokens.add(access)
                state.log({**record, "result": "ok"})
                self._send(200, {
                    "access_token": access,
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "refresh_token": refresh,
                    "scope": "mcp",
                })
                return
            state.log({"kind": "token", "grant_type": grant, "result": "unsupported_grant_type"})
            self._send(400, {"error": "unsupported_grant_type"})

    return Handler


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=28475)
    ap.add_argument("--log", required=True)
    args = ap.parse_args()
    issuer = f"http://127.0.0.1:{args.port}"
    resource = f"{issuer}/mcp"
    state = State(args.log)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(state, issuer, resource))
    print(f"MOCK_READY port={args.port}", flush=True)
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
