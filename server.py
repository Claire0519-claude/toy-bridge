#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SVAKOM SL278H 中继服务端：HTTP API + MCP(JSON-RPC over HTTP)，零第三方依赖"""
import json, os, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

SECRET = os.environ.get("BRIDGE_SECRET", "")
PORT = int(os.environ.get("PORT", "8080"))
PROTO = "2025-06-18"

_lock = threading.Lock()
_state = {"pending": None, "last_poll": 0.0, "last_cmd": None}


def push(c):
    with _lock:
        _state["pending"] = c
        _state["last_cmd"] = c


def pop():
    with _lock:
        _state["last_poll"] = time.time()
        c = _state["pending"]
        _state["pending"] = None
    return c


def status():
    with _lock:
        lp = _state["last_poll"]
        last = _state["last_cmd"]
        pend = _state["pending"]
    age = round(time.time() - lp, 1) if lp else None
    return {
        "relay_online": bool(lp) and time.time() - lp < 5,
        "last_poll_sec_ago": age,
        "last_cmd": last,
        "pending": pend,
    }


TOOLS = [
    {
        "name": "toy_set_speed",
        "description": "设置玩具振动强度。value 为 0~1 的比例，0 表示停止；sec 为持续秒数，不填则一直保持直到下一条指令。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "value": {"type": "number", "minimum": 0, "maximum": 1},
                "sec": {"type": "number", "minimum": 0},
            },
            "required": ["value"],
        },
    },
    {
        "name": "toy_set_pattern",
        "description": "切换振动花样。mode 为 1~8 的花样编号，level 为 0.1~1 的幅度，sec 为持续秒数。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {"type": "integer", "minimum": 1, "maximum": 8},
                "level": {"type": "number", "minimum": 0.1, "maximum": 1},
                "sec": {"type": "number", "minimum": 0},
            },
            "required": ["mode"],
        },
    },
    {
        "name": "toy_stop",
        "description": "立即停止玩具。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "toy_relay_status",
        "description": "查询蓝牙中继是否在线，以及当前指令状态。",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def build_cmd(name, a):
    a = a or {}
    if name == "toy_set_speed":
        v = max(0.0, min(1.0, float(a.get("value", 0))))
        if v == 0:
            return {"stop": True}
        c = {"speed": v}
        if a.get("sec"):
            c["sec"] = float(a["sec"])
        return c
    if name == "toy_set_pattern":
        mode = max(1, min(8, int(a.get("mode", 1))))
        lv = max(0.1, min(1.0, float(a.get("level", 0.6))))
        c = {"pattern": mode, "level": lv}
        if a.get("sec"):
            c["sec"] = float(a["sec"])
        return c
    if name == "toy_stop":
        return {"stop": True}
    return None


class Handler(BaseHTTPRequestHandler):
    server_version = "ToyRelay/2.0"

    def log_message(self, fmt, *args):
        print("%s - %s" % (self.address_string(), fmt % args), flush=True)

    def _send(self, code, obj=None):
        if obj is None:
            self.send_response(code)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _auth(self, qs):
        if not SECRET:
            return True
        given = self.headers.get("x-bridge-secret") or qs.get("secret", [""])[0]
        return given == SECRET

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def do_GET(self):
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        p = u.path.rstrip("/") or "/"

        if p == "/toy-next":
            if not self._auth(qs):
                return self._send(403, {"error": "bad secret"})
            return self._send(200, pop() or {"type": "hello"})

        if p == "/toy/status":
            if not self._auth(qs):
                return self._send(403, {"error": "bad secret"})
            return self._send(200, status())

        if p == "/mcp":
            return self._send(405, {"error": "use POST"})

        return self._send(200, {"ok": True, "usage": "GET /toy-next · POST /toy/speed · POST /mcp"})

    def do_POST(self):
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        p = u.path.rstrip("/")
        if not self._auth(qs):
            return self._send(403, {"error": "bad secret"})
        b = self._body()

        try:
            if p == "/toy/speed":
                c = build_cmd("toy_set_speed", {"value": b.get("value", b.get("speed", 0)), "sec": b.get("sec")})
            elif p == "/toy/pattern":
                c = build_cmd("toy_set_pattern", {"mode": b.get("mode", b.get("pattern", 1)), "level": b.get("level", 0.6), "sec": b.get("sec")})
            elif p == "/toy/stop":
                c = {"stop": True}
            elif p == "/mcp":
                return self._mcp(b)
            else:
                return self._send(404, {"error": "not found"})
        except Exception as e:
            return self._send(400, {"error": "bad params: %s" % e})

        push(c)
        return self._send(200, {"ok": True, "queued": c})

    def _mcp(self, req):
        if isinstance(req, list):
            out = [self._rpc_one(r) for r in req]
            return self._send(200, [o for o in out if o is not None])
        r = self._rpc_one(req)
        if r is None:
            return self._send(202)
        return self._send(200, r)

    def _rpc_one(self, req):
        if not isinstance(req, dict):
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
        m = req.get("method")
        rid = req.get("id")
        params = req.get("params") or {}

        if rid is None:
            return None

        if m == "initialize":
            return {"jsonrpc": "2.0", "id": rid, "result": {
                "protocolVersion": PROTO,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "toy-relay", "version": "2.0.0"},
            }}

        if m == "ping":
            return {"jsonrpc": "2.0", "id": rid, "result": {}}

        if m == "tools/list":
            return {"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}}

        if m == "tools/call":
            name = params.get("name")
            args = params.get("arguments") or {}
            try:
                if name == "toy_relay_status":
                    text = json.dumps(status(), ensure_ascii=False)
                else:
                    c = build_cmd(name, args)
                    if c is None:
                        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": "unknown tool: %s" % name}}
                    push(c)
                    text = "已排队：" + json.dumps(c, ensure_ascii=False)
                return {"jsonrpc": "2.0", "id": rid, "result": {
                    "content": [{"type": "text", "text": text}],
                    "isError": False,
                }}
            except Exception as e:
                return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32603, "message": str(e)}}

        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "method not found: %s" % m}}


if __name__ == "__main__":
    print("relay listening on 0.0.0.0:%d" % PORT, flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
