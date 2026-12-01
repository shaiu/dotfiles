"""Test doubles. FakeOpenRouter is a local HTTP server; no network is used."""
from __future__ import annotations

import json
import re
import sys
import threading
import urllib.parse
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.handler_errors = []

    def handle_error(self, request, client_address):
        # A client that timed out and hung up must not spray tracebacks, but any
        # other handler exception (e.g. a response callable that raises) is
        # kept and re-raised by FakeOpenRouter.__exit__.
        exc = sys.exc_info()[1]
        if not isinstance(exc, (BrokenPipeError, ConnectionResetError)):
            self.handler_errors.append(exc)


class FakeOpenRouter:
    """Context manager running a fake OpenRouter chat-completions endpoint.

    `.url` is the base URL (the client posts to `{url}/chat/completions`).
    `.requests` holds one dict per call: {"path", "headers" (lower-cased keys),
    "body" (parsed JSON, or None if it did not parse)}.
    `.responses` is a deque; each item is `(status, body_dict_or_str)` or
    `(status, body, headers_dict)`, or a callable `(request) -> that tuple`.
    An exception raised by a callable is re-raised from `__exit__`. An empty queue answers 500.
    """

    def __init__(self):
        self.requests = []
        self.responses = deque()
        self.url = ""
        self._lock = threading.Lock()
        self._server = None
        self._thread = None

    def _next(self, request):
        with self._lock:
            self.requests.append(request)
            item = self.responses.popleft() if self.responses else (500, "no response queued")
        if callable(item):
            item = item(request)
        return item

    def __enter__(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                try:
                    body = json.loads(raw.decode("utf-8"))
                except ValueError:
                    body = None
                request = {
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body,
                }
                status, payload, *extra = outer._next(request)
                data = payload if isinstance(payload, str) else json.dumps(payload)
                data = data.encode("utf-8")
                try:
                    self.send_response(status)
                    for k, v in (extra[0] if extra else {}).items():
                        self.send_header(k, v)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self._server = _Server(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(5)
        if self._server.handler_errors:
            raise self._server.handler_errors[0]
        return False


class FakeGitHub:
    """Context manager running a fake GitHub REST API.

    `.url` is the base URL. `.requests` holds one dict per call: {"method",
    "path" (raw, still percent-encoded, no query), "query" (parse_qs dict),
    "headers" (lower-cased keys), "body" (parsed JSON or None)}.
    Tests add handlers with `.on(method, path_regex, response)`: the regex is
    matched with `re.fullmatch` against the raw path, and the newest handler
    wins. `response` is `(status, body)` or `(status, body, headers)` where body
    is a dict/list (sent as JSON), a str, or bytes; or a callable
    `(request) -> that tuple`. Built-in defaults answer
    `GET /repos/{r}/installation` (200) and
    `POST /app/installations/{id}/access_tokens` (201, token `ghs_FAKE-<id>-<n>`);
    anything else answers 404. An exception raised by a callable is re-raised
    from `__exit__`.
    """

    def __init__(self):
        self.requests = []
        self.url = ""
        self._routes = []
        self._lock = threading.Lock()
        self._tokens = 0
        self._server = None
        self._thread = None
        self.on("GET", r"/repos/.+/.+/installation", (200, {"id": 4242}))
        self.on("POST", r"/app/installations/(\d+)/access_tokens", self._mint)

    def _mint(self, request):
        with self._lock:
            self._tokens += 1
            n = self._tokens
        inst = request["path"].split("/")[3]
        return 201, {"token": "ghs_FAKE-%s-%d" % (inst, n)}

    def on(self, method, path_regex, response):
        with self._lock:
            self._routes.insert(0, (method, re.compile(path_regex), response))

    def requests_to(self, method, path_regex):
        rx = re.compile(path_regex)
        return [r for r in self.requests if r["method"] == method and rx.fullmatch(r["path"])]

    def _dispatch(self, request):
        with self._lock:
            self.requests.append(request)
            routes = list(self._routes)
        for method, rx, response in routes:
            if method == request["method"] and rx.fullmatch(request["path"]):
                return response(request) if callable(response) else response
        return 404, {"message": "Not Found"}

    def __enter__(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _handle(self, method):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    body = json.loads(raw.decode("utf-8")) if raw else None
                except ValueError:
                    body = None
                parts = urllib.parse.urlsplit(self.path)
                request = {
                    "method": method,
                    "path": parts.path,
                    "query": urllib.parse.parse_qs(parts.query),
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body,
                }
                status, payload, *extra = outer._dispatch(request)
                if isinstance(payload, bytes):
                    data = payload
                elif isinstance(payload, str):
                    data = payload.encode("utf-8")
                else:
                    data = json.dumps(payload).encode("utf-8")
                try:
                    self.send_response(status)
                    headers = dict(extra[0]) if extra else {}
                    if not any(k.lower() == "content-type" for k in headers):
                        headers["Content-Type"] = "application/json"
                    for k, v in headers.items():
                        self.send_header(k, v)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

        self._server = _Server(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(5)
        if self._server.handler_errors:
            raise self._server.handler_errors[0]
        return False


def completion(content, usage=None):
    """An OpenRouter-style response body whose message content is `content`."""
    if not isinstance(content, str):
        content = json.dumps(content)
    body = {"choices": [{"message": {"role": "assistant", "content": content}}]}
    if usage is not None:
        body["usage"] = usage
    return body
