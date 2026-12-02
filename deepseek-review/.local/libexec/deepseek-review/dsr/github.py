"""GitHub App client: openssl-signed JWT, per-repo installation tokens, REST calls.

Nothing secret ever appears in an exception message: errors carry only the kind,
the HTTP status and the method+route template (e.g. `GET /repos/{r}/pulls/{n}`).
No redirect is followed, because a redirect would resend the Authorization header.
"""
from __future__ import annotations

import base64
import http.client
import json
import os
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

CHECK_NAME = "deepseek-review"
API_VERSION = "2022-11-28"
USER_AGENT = "deepseek-review"
JSON_ACCEPT = "application/vnd.github+json"
MAX_SUMMARY = 65_000
MAX_TITLE = 255
TIMEOUT = 30


class GitHubError(Exception):
    """`kind` is one of network, http, too_large, auth.

    The message holds only the kind, the HTTP status and the route template.
    """

    def __init__(self, kind: str, status: Optional[int] = None, route: str = ""):
        msg = "github call failed: %s" % kind
        if status is not None:
            msg += " (HTTP %d)" % status
        if route:
            msg += ": %s" % route
        super().__init__(msg)
        self.kind = kind
        self.status = status


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def make_jwt(app_id: int, pem: bytes, now: int, openssl: str = "/usr/bin/openssl") -> str:
    """An RS256 App JWT. The PEM goes to a 0600 file in a private temp dir, never argv or env."""
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
    payload = _b64url(
        json.dumps({"iat": now - 60, "exp": now + 540, "iss": str(app_id)}, separators=(",", ":")).encode()
    )
    signing_input = ("%s.%s" % (header, payload)).encode("ascii")
    d = tempfile.mkdtemp()
    key_path = os.path.join(d, "key.pem")
    try:
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(pem)
        try:
            # openssl's stderr is deliberately dropped: it can echo file paths.
            r = subprocess.run(
                [openssl, "dgst", "-sha256", "-sign", key_path],
                input=signing_input,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            raise GitHubError("auth", route="sign app jwt") from None
        if r.returncode != 0 or not r.stdout:
            raise GitHubError("auth", route="sign app jwt")
        return "%s.%s" % (signing_input.decode("ascii"), _b64url(r.stdout))
    finally:
        try:
            os.unlink(key_path)
        except OSError:
            pass
        try:
            os.rmdir(d)
        except OSError:
            pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: it would resend the Authorization header."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)
_NEXT = re.compile(r'<([^>]*)>\s*;[^,]*?\brel="?next"?')


class GitHub:
    """One instance per tick: installation tokens are cached per repo for its life."""

    def __init__(self, base_url: str, app_id: int, pem: bytes, openssl: Optional[str] = None):
        self.base = base_url.rstrip("/")
        self.app_id = app_id
        self._pem = pem
        self._openssl = openssl or os.environ.get("DSR_OPENSSL", "/usr/bin/openssl")
        self._tokens: Dict[str, str] = {}
        self._bot_login: Optional[str] = None

    # --- transport -------------------------------------------------------

    def _request(
        self,
        method: str,
        url: str,
        route: str,
        token: str,
        accept: str = JSON_ACCEPT,
        payload: Optional[Dict[str, Any]] = None,
        statuses: Tuple[int, ...] = (),
    ) -> Tuple[int, Dict[str, str], bytes]:
        """Send one request; return (status, headers, body).

        2xx is returned. Statuses listed in `statuses` are returned too, so a
        caller can treat them specially. Anything else raises GitHubError.
        """
        headers = {
            "Accept": accept,
            "Authorization": "Bearer " + token,
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": USER_AGENT,
        }
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with _OPENER.open(req, timeout=TIMEOUT) as resp:
                status, hdrs, raw = resp.status, dict(resp.headers.items()), resp.read()
        except urllib.error.HTTPError as e:
            status = e.code
            hdrs = dict(e.headers.items()) if e.headers is not None else {}
            e.close()
            if status in statuses:
                return status, hdrs, b""
            raise GitHubError("http", status, route) from None
        except (urllib.error.URLError, OSError, http.client.HTTPException):
            raise GitHubError("network", route=route) from None
        if not 200 <= status < 300:
            raise GitHubError("http", status, route)
        return status, hdrs, raw

    def _json(self, raw: bytes, status: int, route: str) -> Any:
        try:
            return json.loads(raw.decode("utf-8"))
        except ValueError:
            raise GitHubError("http", status, route) from None

    # --- auth ------------------------------------------------------------

    def _jwt(self) -> str:
        return make_jwt(self.app_id, self._pem, int(time.time()), self._openssl)

    def _app_call(self, method: str, path: str, route: str) -> Any:
        """A JWT-authenticated call. 401/403 and 404 mean this App cannot act here."""
        status, _, raw = self._request(method, self.base + path, route, self._jwt(), statuses=(401, 403, 404))
        if status in (401, 403, 404):
            raise GitHubError("auth", status, route)
        return self._json(raw, status, route)

    def _token(self, repo: str) -> str:
        cached = self._tokens.get(repo)
        if cached:
            return cached
        inst = self._app_call("GET", "/repos/%s/installation" % repo, "GET /repos/{r}/installation")
        inst_id = inst.get("id") if isinstance(inst, dict) else None
        if isinstance(inst_id, bool) or not isinstance(inst_id, int):
            raise GitHubError("http", 200, "GET /repos/{r}/installation")
        route = "POST /app/installations/{id}/access_tokens"
        body = self._app_call("POST", "/app/installations/%d/access_tokens" % inst_id, route)
        tok = body.get("token") if isinstance(body, dict) else None
        if not isinstance(tok, str) or not tok:
            raise GitHubError("http", 201, route)
        self._tokens[repo] = tok
        return tok

    # --- repo-scoped helpers ----------------------------------------------

    def _call(
        self,
        repo: str,
        method: str,
        path: str,
        route: str,
        accept: str = JSON_ACCEPT,
        payload: Optional[Dict[str, Any]] = None,
        statuses: Tuple[int, ...] = (),
    ) -> Tuple[int, Dict[str, str], bytes]:
        return self._request(
            method, self.base + path, route, self._token(repo), accept, payload, statuses=statuses
        )

    def _pages(self, repo: str, path: str, route: str) -> List[Any]:
        """Parsed JSON bodies of every page, following Link rel=next (same host only)."""
        token = self._token(repo)
        url = self.base + path
        out: List[Any] = []
        while url:
            status, hdrs, raw = self._request("GET", url, route, token)
            out.append(self._json(raw, status, route))
            link = next((v for k, v in hdrs.items() if k.lower() == "link"), "")
            m = _NEXT.search(link)
            url = m.group(1) if m else ""
            if url and not url.startswith(self.base + "/"):
                raise GitHubError("http", status, route)
        return out

    # --- API -------------------------------------------------------------

    def pull(self, repo: str, n: int) -> Dict[str, Any]:
        route = "GET /repos/{r}/pulls/{n}"
        status, _, raw = self._call(repo, "GET", "/repos/%s/pulls/%d" % (repo, n), route)
        doc = self._json(raw, status, route)
        try:
            state, sha = doc["state"], doc["head"]["sha"]
        except (KeyError, TypeError):
            raise GitHubError("http", status, route) from None
        if not isinstance(state, str) or not isinstance(sha, str):
            raise GitHubError("http", status, route)
        return {"state": state, "head_sha": sha}

    def diff(self, repo: str, n: int) -> str:
        route = "GET /repos/{r}/pulls/{n}"
        try:
            _, _, raw = self._call(
                repo, "GET", "/repos/%s/pulls/%d" % (repo, n), route, accept="application/vnd.github.diff"
            )
        except GitHubError as e:
            if e.kind == "http" and e.status == 406:
                raise GitHubError("too_large", 406, route) from None
            raise
        return raw.decode("utf-8", errors="replace")

    def content(self, repo: str, path: str, sha: str) -> Optional[bytes]:
        route = "GET /repos/{r}/contents/{path}"
        url = "/repos/%s/contents/%s?ref=%s" % (repo, urllib.parse.quote(path, safe="/"), urllib.parse.quote(sha, safe=""))
        status, _, raw = self._call(repo, "GET", url, route, accept="application/vnd.github.raw+json", statuses=(404,))
        return None if status == 404 else raw

    def tree_modes(self, repo: str, sha: str) -> Optional[Dict[str, str]]:
        """{path: git mode} of every blob at `sha`, or None when GitHub truncated the tree.

        Symlinks are blobs with mode 120000; submodules are `commit` entries and
        are left out, so a caller treats them as "not a regular file".
        """
        route = "GET /repos/{r}/git/trees/{sha}"
        path = "/repos/%s/git/trees/%s?recursive=1" % (repo, urllib.parse.quote(sha, safe=""))
        status, _, raw = self._call(repo, "GET", path, route)
        doc = self._json(raw, status, route)
        entries = doc.get("tree") if isinstance(doc, dict) else None
        if not isinstance(entries, list):
            raise GitHubError("http", status, route)
        if doc.get("truncated") is True:
            return None
        modes: Dict[str, str] = {}
        for e in entries:
            if not isinstance(e, dict):
                raise GitHubError("http", status, route)
            if e.get("type") != "blob":
                continue
            p, m = e.get("path"), e.get("mode")
            if not isinstance(p, str) or not isinstance(m, str):
                raise GitHubError("http", status, route)
            modes[p] = m
        return modes

    def our_check_runs(self, repo: str, sha: str) -> List[Dict[str, Any]]:
        route = "GET /repos/{r}/commits/{sha}/check-runs"
        path = "/repos/%s/commits/%s/check-runs?check_name=%s&per_page=100" % (
            repo, urllib.parse.quote(sha, safe=""), CHECK_NAME,
        )
        runs: List[Dict[str, Any]] = []
        for page in self._pages(repo, path, route):
            items = page.get("check_runs") if isinstance(page, dict) else None
            if not isinstance(items, list):
                raise GitHubError("http", 200, route)
            for run in items:
                app = run.get("app") if isinstance(run, dict) else None
                if isinstance(app, dict) and app.get("id") == self.app_id:
                    runs.append(run)
        return runs

    def pr_commits(self, repo: str, n: int) -> List[str]:
        route = "GET /repos/{r}/pulls/{n}/commits"
        shas: List[str] = []
        for page in self._pages(repo, "/repos/%s/pulls/%d/commits?per_page=100" % (repo, n), route):
            if not isinstance(page, list):
                raise GitHubError("http", 200, route)
            for c in page:
                sha = c.get("sha") if isinstance(c, dict) else None
                if isinstance(sha, str):
                    shas.append(sha)
        return shas

    def rounds_used(self, repo: str, n: int) -> int:
        return sum(
            1
            for sha in self.pr_commits(repo, n)
            for run in self.our_check_runs(repo, sha)
            if run.get("external_id") == "review"
        )

    def bot_login(self) -> str:
        """The App's bot account login (`<slug>[bot]`), cached for this client's life."""
        if self._bot_login is None:
            route = "GET /app"
            doc = self._app_call("GET", "/app", route)
            slug = doc.get("slug") if isinstance(doc, dict) else None
            if not isinstance(slug, str) or not slug:
                raise GitHubError("http", 200, route)
            self._bot_login = slug + "[bot]"
        return self._bot_login

    def our_reviews(self, repo: str, n: int) -> List[Tuple[str, int]]:
        """(commit_id, review id) of every review this App posted on the PR."""
        route = "GET /repos/{r}/pulls/{n}/reviews"
        me = self.bot_login()
        out: List[Tuple[str, int]] = []
        for page in self._pages(repo, "/repos/%s/pulls/%d/reviews?per_page=100" % (repo, n), route):
            if not isinstance(page, list):
                raise GitHubError("http", 200, route)
            for rev in page:
                user = rev.get("user") if isinstance(rev, dict) else None
                if not (isinstance(user, dict) and user.get("type") == "Bot" and user.get("login") == me):
                    continue
                commit_id, rid = rev.get("commit_id"), rev.get("id")
                if isinstance(commit_id, str) and isinstance(rid, int) and not isinstance(rid, bool):
                    out.append((commit_id, rid))
        return out

    def _created_id(self, raw: bytes, status: int, route: str) -> int:
        doc = self._json(raw, status, route)
        cid = doc.get("id") if isinstance(doc, dict) else None
        if isinstance(cid, bool) or not isinstance(cid, int):
            raise GitHubError("http", status, route)
        return cid

    def create_check_run(self, repo: str, sha: str, title: str, summary: str, external_id: str) -> int:
        route = "POST /repos/{r}/check-runs"
        payload = {
            "name": CHECK_NAME,
            "head_sha": sha,
            "status": "completed",
            "conclusion": "neutral",
            "external_id": external_id,
            "output": {"title": title[:MAX_TITLE], "summary": summary[:MAX_SUMMARY]},
        }
        status, _, raw = self._call(repo, "POST", "/repos/%s/check-runs" % repo, route, payload=payload)
        return self._created_id(raw, status, route)

    def create_review(self, repo: str, n: int, sha: str, body: str, comments: List[Dict[str, Any]]) -> int:
        route = "POST /repos/{r}/pulls/{n}/reviews"
        payload = {"commit_id": sha, "body": body, "event": "COMMENT", "comments": comments}
        status, _, raw = self._call(repo, "POST", "/repos/%s/pulls/%d/reviews" % (repo, n), route, payload=payload)
        return self._created_id(raw, status, route)
