"""Test doubles. FakeOpenRouter is a local HTTP server; no network is used."""
from __future__ import annotations

import json
import sys
import threading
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


def completion(content, usage=None):
    """An OpenRouter-style response body whose message content is `content`."""
    if not isinstance(content, str):
        content = json.dumps(content)
    body = {"choices": [{"message": {"role": "assistant", "content": content}}]}
    if usage is not None:
        body["usage"] = usage
    return body
