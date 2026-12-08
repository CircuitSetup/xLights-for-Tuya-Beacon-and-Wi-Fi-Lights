"""Local authenticated command and commissioning API."""
import hmac
import json
import logging
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class BridgeHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, bridge):
        from .node_discovery import NodeDiscovery

        self.bridge = bridge
        self.nodes = NodeDiscovery(bridge.config.controller_index)
        super().__init__(address, BridgeRequestHandler)


class BridgeRequestHandler(BaseHTTPRequestHandler):
    server_version = "TuyaBeaconBridge"

    def log_message(self, *_):
        # Do not log headers, request text, or provisioning payloads.
        pass

    def _json(self, status, value):
        data = json.dumps(value, separators=(",", ":"), allow_nan=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _dispatch(self, post=False):
        bridge = self.server.bridge
        if not post and self.path == "/health":
            self._json(200, {"ok": True})
            return
        expected = ("Bearer " + bridge.config.api_token).encode()
        if not hmac.compare_digest(self.headers.get("Authorization", "").encode(), expected):
            self._json(401, {"ok": False, "error": "unauthorized"})
            return
        try:
            if post:
                actions = {"/v1/command": bridge.command, "/v1/inventory": bridge.inventory.apply,
                           "/v1/match_pairings": bridge.inventory.match_pairings,
                           "/v1/identify": bridge.inventory.identify, "/v1/node_discovery": self.server.nodes.request}
            else:
                actions = {"/v1/status": bridge.status, "/v1/capabilities": bridge.capabilities,
                           "/v1/inventory": bridge.inventory.snapshot}
            if self.path not in actions:
                self._json(404, {"ok": False, "error": "unknown endpoint"})
                return
            if post:
                length = int(self.headers.get("Content-Length", "0"))
                maximum = 131072 if self.path == "/v1/inventory" else 4096
                if not 0 < length <= maximum:
                    self._json(400, {"ok": False, "error": "invalid body length"})
                    return
                self.connection.settimeout(10)
                payload = json.loads(self.rfile.read(length))
                if not isinstance(payload, dict):
                    raise ValueError("expected object")
                result = actions[self.path](payload)
            else:
                result = actions[self.path]()
            self._json(200, {"ok": True, **result})
        except (ValueError, KeyError, TypeError, OSError, RuntimeError) as err:
            default = 400 if isinstance(err, (ValueError, KeyError, TypeError)) else 503
            status = getattr(err, "http_status", default)
            self._json(status, {"ok": False, "error": getattr(err, "public_message", HTTPStatus(status).phrase)})
            logging.getLogger(__name__).debug("Management request failed (%s)", type(err).__name__)

    def do_GET(self):
        self._dispatch()

    def do_POST(self):
        self._dispatch(post=True)
