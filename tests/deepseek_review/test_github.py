from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from dsr.github import GitHub, GitHubError, make_jwt
from fakes import FakeGitHub

REPO = "owner/name"
OPENSSL = "/usr/bin/openssl"


def b64d(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.keydir = tempfile.mkdtemp()
        cls.priv = os.path.join(cls.keydir, "priv.pem")
        cls.pub = os.path.join(cls.keydir, "pub.pem")
        subprocess.run([OPENSSL, "genrsa", "-out", cls.priv, "2048"], check=True, capture_output=True)
        subprocess.run([OPENSSL, "rsa", "-in", cls.priv, "-pubout", "-out", cls.pub], check=True, capture_output=True)
        with open(cls.priv, "rb") as f:
            cls.pem = f.read()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.keydir, ignore_errors=True)

    def gh(self, fake):
        return GitHub(fake.url, 7, self.pem)


class JwtTests(Base):
    def test_jwt_verifies(self):
        jwt = make_jwt(7, self.pem, 1_000_000)
        h, p, s = jwt.split(".")
        self.assertNotIn("=", jwt)
        self.assertEqual(json.loads(b64d(h)), {"alg": "RS256", "typ": "JWT"})
        payload = json.loads(b64d(p))
        self.assertEqual(payload, {"iat": 1_000_000 - 60, "exp": 1_000_000 + 540, "iss": "7"})
        with tempfile.TemporaryDirectory() as d:
            sig = os.path.join(d, "sig")
            with open(sig, "wb") as f:
                f.write(b64d(s))
            r = subprocess.run(
                [OPENSSL, "dgst", "-sha256", "-verify", self.pub, "-signature", sig],
                input=("%s.%s" % (h, p)).encode(), capture_output=True,
            )
        self.assertIn(b"Verified OK", r.stdout)

    def test_no_temp_files_left_behind(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(tempfile, "tempdir", d):
                make_jwt(7, self.pem, 1_000_000)
            self.assertEqual(os.listdir(d), [])

    def test_pem_in_0600_file_never_in_argv_or_env(self):
        with tempfile.TemporaryDirectory() as d:
            log = os.path.join(d, "log")
            script = os.path.join(d, "openssl")
            with open(script, "w") as f:
                f.write(
                    "#!/bin/sh\n"
                    'echo "$@" > %s\n'
                    "env >> %s\n"
                    'ls -l "$4" >> %s\n'
                    'exec %s "$@"\n' % (log, log, log, OPENSSL)
                )
            os.chmod(script, 0o755)
            jwt = make_jwt(7, self.pem, 1_000_000, openssl=script)
            self.assertEqual(jwt.count("."), 2)
            with open(log) as f:
                text = f.read()
        self.assertNotIn("BEGIN", text)
        self.assertIn("-rw-------", text)

    def test_openssl_failure_is_auth_error_without_stderr(self):
        with tempfile.TemporaryDirectory() as d:
            script = os.path.join(d, "openssl")
            with open(script, "w") as f:
                f.write('#!/bin/sh\necho "cannot read /secret/path/key.pem" >&2\nexit 1\n')
            os.chmod(script, 0o755)
            with mock.patch.object(tempfile, "tempdir", d):
                with self.assertRaises(GitHubError) as cm:
                    make_jwt(7, self.pem, 1_000_000, openssl=script)
                leftovers = [n for n in os.listdir(d) if n != "openssl"]
        self.assertEqual(cm.exception.kind, "auth")
        self.assertNotIn("secret/path", str(cm.exception))
        self.assertEqual(leftovers, [])

    def test_missing_openssl_is_auth_error(self):
        with self.assertRaises(GitHubError) as cm:
            make_jwt(7, self.pem, 1_000_000, openssl="/nonexistent/openssl")
        self.assertEqual(cm.exception.kind, "auth")

    def test_default_openssl_from_env(self):
        with mock.patch.dict(os.environ, {"DSR_OPENSSL": "/nonexistent/openssl"}):
            g = GitHub("http://127.0.0.1:1", 7, self.pem)
        with self.assertRaises(GitHubError) as cm:
            g.pull(REPO, 1)
        self.assertEqual(cm.exception.kind, "auth")


class ClientTests(Base):
    def test_token_cached_per_repo(self):
        with FakeGitHub() as fake:
            fake.on("GET", r"/repos/owner/name/pulls/1", (200, {"state": "open", "head": {"sha": "abc"}}))
            fake.on("GET", r"/repos/owner/other/pulls/1", (200, {"state": "open", "head": {"sha": "def"}}))
            g = self.gh(fake)
            self.assertEqual(g.pull(REPO, 1), {"state": "open", "head_sha": "abc"})
            g.pull(REPO, 1)
            self.assertEqual(len(fake.requests_to("POST", r"/app/installations/\d+/access_tokens")), 1)
            self.assertEqual(len(fake.requests_to("GET", r"/repos/owner/name/installation")), 1)
            g.pull("owner/other", 1)
            self.assertEqual(len(fake.requests_to("POST", r"/app/installations/\d+/access_tokens")), 2)

    def test_headers_and_auth(self):
        with FakeGitHub() as fake:
            fake.on("GET", r"/repos/owner/name/pulls/1", (200, {"state": "open", "head": {"sha": "abc"}}))
            self.gh(fake).pull(REPO, 1)
            inst, tok, pull = fake.requests
        for r in (inst, tok, pull):
            self.assertEqual(r["headers"]["x-github-api-version"], "2022-11-28")
            self.assertEqual(r["headers"]["user-agent"], "deepseek-review")
            self.assertEqual(r["headers"]["accept"], "application/vnd.github+json")
        self.assertEqual(inst["headers"]["authorization"].count("."), 2)  # the JWT
        self.assertEqual(tok["headers"]["authorization"], inst["headers"]["authorization"])
        self.assertEqual(pull["headers"]["authorization"], "Bearer ghs_FAKE-4242-1")

    def test_installation_404_is_auth(self):
        with FakeGitHub() as fake:
            fake.on("GET", r"/repos/owner/name/installation", (404, {"message": "Not Found"}))
            with self.assertRaises(GitHubError) as cm:
                self.gh(fake).pull(REPO, 1)
        self.assertEqual(cm.exception.kind, "auth")
        self.assertEqual(cm.exception.status, 404)

    def test_token_mint_401_and_403_are_auth(self):
        for status in (401, 403):
            with FakeGitHub() as fake:
                fake.on("POST", r"/app/installations/\d+/access_tokens", (status, {"message": "nope"}))
                with self.assertRaises(GitHubError) as cm:
                    self.gh(fake).pull(REPO, 1)
            self.assertEqual((cm.exception.kind, cm.exception.status), ("auth", status))

    def test_other_status_is_http_and_message_is_clean(self):
        with FakeGitHub() as fake:
            fake.on("GET", r"/repos/owner/name/pulls/1", (500, {"message": "BODYSECRET"}))
            with self.assertRaises(GitHubError) as cm:
                self.gh(fake).pull(REPO, 1)
        e = cm.exception
        self.assertEqual((e.kind, e.status), ("http", 500))
        self.assertIn("GET /repos/{r}/pulls/{n}", str(e))
        for bad in ("BODYSECRET", "ghs_FAKE", "owner/name", "eyJ"):
            self.assertNotIn(bad, str(e))

    def test_redirect_not_followed(self):
        with FakeGitHub() as other:
            other.on("GET", r"/.*", (200, {"state": "open", "head": {"sha": "x"}}))
            with FakeGitHub() as fake:
                fake.on("GET", r"/repos/owner/name/pulls/1", (302, "", {"Location": other.url + "/steal"}))
                with self.assertRaises(GitHubError) as cm:
                    self.gh(fake).pull(REPO, 1)
            self.assertEqual(other.requests, [])
        self.assertEqual((cm.exception.kind, cm.exception.status), ("http", 302))

    def test_network_error(self):
        g = GitHub("http://127.0.0.1:1", 7, self.pem)
        with self.assertRaises(GitHubError) as cm:
            g.pull(REPO, 1)
        self.assertEqual(cm.exception.kind, "network")

    def test_pull_malformed_is_http_error(self):
        with FakeGitHub() as fake:
            fake.on("GET", r"/repos/owner/name/pulls/1", (200, {"state": "open"}))
            with self.assertRaises(GitHubError) as cm:
                self.gh(fake).pull(REPO, 1)
        self.assertEqual(cm.exception.kind, "http")

    def test_diff(self):
        with FakeGitHub() as fake:
            fake.on("GET", r"/repos/owner/name/pulls/5", (200, "diff --git a/x b/x\n+שלום \xff\n".encode("utf-8") + b"\xff"))
            out = self.gh(fake).diff(REPO, 5)
            req = fake.requests_to("GET", r"/repos/owner/name/pulls/5")[0]
        self.assertEqual(req["headers"]["accept"], "application/vnd.github.diff")
        self.assertIn("שלום", out)
        self.assertIn("�", out)

    def test_diff_406_too_large(self):
        with FakeGitHub() as fake:
            fake.on("GET", r"/repos/owner/name/pulls/5", (406, {"message": "diff too large"}))
            with self.assertRaises(GitHubError) as cm:
                self.gh(fake).diff(REPO, 5)
        self.assertEqual(cm.exception.kind, "too_large")
        self.assertEqual(cm.exception.status, 406)

    def test_content(self):
        with FakeGitHub() as fake:
            fake.on("GET", r"/repos/owner/name/contents/.+", (200, b"const x = 1;\n", {"Content-Type": "text/plain"}))
            out = self.gh(fake).content(REPO, "src/a.ts", "abc123")
            req = fake.requests_to("GET", r"/repos/owner/name/contents/.+")[0]
        self.assertEqual(out, b"const x = 1;\n")
        self.assertEqual(req["headers"]["accept"], "application/vnd.github.raw+json")
        self.assertEqual(req["query"], {"ref": ["abc123"]})

    def test_content_path_is_quoted(self):
        with FakeGitHub() as fake:
            fake.on("GET", r"/repos/owner/name/contents/.+", (200, b"x"))
            self.gh(fake).content(REPO, "my dir/שלום#1.ts", "abc")
            req = fake.requests_to("GET", r"/repos/owner/name/contents/.+")[0]
        self.assertEqual(
            req["path"],
            "/repos/owner/name/contents/my%20dir/%D7%A9%D7%9C%D7%95%D7%9D%231.ts",
        )
        self.assertEqual(req["query"], {"ref": ["abc"]})

    def test_content_404_none(self):
        with FakeGitHub() as fake:
            fake.on("GET", r"/repos/owner/name/contents/.+", (404, {"message": "Not Found"}))
            self.assertIsNone(self.gh(fake).content(REPO, "gone.ts", "abc"))

    def test_our_check_runs_filters_app(self):
        runs = {"check_runs": [
            {"id": 1, "app": {"id": 7}, "external_id": "review"},
            {"id": 2, "app": {"id": 99}, "external_id": "review"},
            {"id": 3, "app": None, "external_id": "review"},
            {"id": 4, "external_id": "review"},
        ]}
        with FakeGitHub() as fake:
            fake.on("GET", r"/repos/owner/name/commits/abc/check-runs", (200, runs))
            out = self.gh(fake).our_check_runs(REPO, "abc")
            req = fake.requests_to("GET", r"/repos/owner/name/commits/abc/check-runs")[0]
        self.assertEqual([r["id"] for r in out], [1])
        self.assertEqual(req["query"]["check_name"], ["deepseek-review"])

    def test_pr_commits_follows_pagination(self):
        with FakeGitHub() as fake:
            def page1(req):
                nxt = '<%s/repos/owner/name/pulls/3/commits?per_page=100&page=2>; rel="next"' % fake.url
                return 200, [{"sha": "a1"}, {"sha": "a2"}], {"Link": nxt}
            def page2(req):
                return 200, [{"sha": "b1"}]
            fake.on("GET", r"/repos/owner/name/pulls/3/commits",
                    lambda req: page2(req) if req["query"].get("page") == ["2"] else page1(req))
            out = self.gh(fake).pr_commits(REPO, 3)
            reqs = fake.requests_to("GET", r"/repos/owner/name/pulls/3/commits")
        self.assertEqual(out, ["a1", "a2", "b1"])
        self.assertEqual(len(reqs), 2)
        self.assertEqual(reqs[0]["query"]["per_page"], ["100"])

    def test_pagination_refuses_foreign_next_link(self):
        with FakeGitHub() as fake:
            fake.on("GET", r"/repos/owner/name/pulls/3/commits",
                    (200, [{"sha": "a1"}], {"Link": '<http://evil.example/x>; rel="next"'}))
            with self.assertRaises(GitHubError) as cm:
                self.gh(fake).pr_commits(REPO, 3)
        self.assertEqual(cm.exception.kind, "http")

    def test_rounds_used(self):
        def runs(ext):
            return 200, {"check_runs": [{"id": 1, "app": {"id": 7}, "external_id": ext}]}
        with FakeGitHub() as fake:
            fake.on("GET", r"/repos/owner/name/pulls/3/commits", (200, [{"sha": "c1"}, {"sha": "c2"}, {"sha": "c3"}]))
            fake.on("GET", r"/repos/owner/name/commits/c1/check-runs", runs("review"))
            fake.on("GET", r"/repos/owner/name/commits/c2/check-runs", runs("skip:too_large"))
            fake.on("GET", r"/repos/owner/name/commits/c3/check-runs", runs("review"))
            self.assertEqual(self.gh(fake).rounds_used(REPO, 3), 2)

    def test_bot_login_cached_and_slug_required(self):
        with FakeGitHub() as fake:
            fake.on("GET", r"/app", (200, {"slug": "my-app"}))
            gh = self.gh(fake)
            self.assertEqual(gh.bot_login(), "my-app[bot]")
            self.assertEqual(gh.bot_login(), "my-app[bot]")
            self.assertEqual(len(fake.requests_to("GET", r"/app")), 1)
            self.assertTrue(fake.requests_to("GET", r"/app")[0]["headers"]["authorization"].startswith("Bearer "))
        with FakeGitHub() as fake:
            fake.on("GET", r"/app", (200, {"name": "x"}))
            with self.assertRaises(GitHubError) as cm:
                self.gh(fake).bot_login()
        self.assertEqual(cm.exception.kind, "http")

    def test_our_reviews_only_ours(self):
        def review(rid, login, typ, sha):
            return {"id": rid, "commit_id": sha, "user": {"login": login, "type": typ}}
        with FakeGitHub() as fake:
            fake.on("GET", r"/app", (200, {"slug": "my-app"}))
            fake.on("GET", r"/repos/owner/name/pulls/3/reviews", (200, [
                review(1, "my-app[bot]", "Bot", "c1"),
                review(2, "someone", "User", "c1"),
                review(3, "my-app[bot]", "User", "c2"),
                review(4, "other[bot]", "Bot", "c3"),
                {"id": 5, "commit_id": "c4", "user": None},
                review(6, "my-app[bot]", "Bot", "c5"),
            ]))
            self.assertEqual(self.gh(fake).our_reviews(REPO, 3), [("c1", 1), ("c5", 6)])

    def test_tree_modes(self):
        tree = [
            {"path": "src/a.ts", "mode": "100644", "type": "blob"},
            {"path": "bin/run.sh", "mode": "100755", "type": "blob"},
            {"path": "src/link.ts", "mode": "120000", "type": "blob"},
            {"path": "vendor/sub", "mode": "160000", "type": "commit"},
            {"path": "src", "mode": "040000", "type": "tree"},
        ]
        with FakeGitHub() as fake:
            fake.on("GET", r"/repos/owner/name/git/trees/abc", (200, {"truncated": False, "tree": tree}))
            out = self.gh(fake).tree_modes(REPO, "abc")
            req = fake.requests_to("GET", r"/repos/owner/name/git/trees/abc")[0]
        self.assertEqual(out, {"src/a.ts": "100644", "bin/run.sh": "100755", "src/link.ts": "120000"})
        self.assertEqual(req["query"], {"recursive": ["1"]})

    def test_tree_modes_truncated_is_none(self):
        with FakeGitHub() as fake:
            fake.on("GET", r"/repos/owner/name/git/trees/abc", (200, {"truncated": True, "tree": []}))
            self.assertIsNone(self.gh(fake).tree_modes(REPO, "abc"))

    def test_tree_modes_bad_shape_is_http_error(self):
        with FakeGitHub() as fake:
            fake.on("GET", r"/repos/owner/name/git/trees/abc", (200, {"nope": 1}))
            with self.assertRaises(GitHubError) as cm:
                self.gh(fake).tree_modes(REPO, "abc")
        self.assertEqual(cm.exception.kind, "http")

    def test_create_check_run_payload(self):
        with FakeGitHub() as fake:
            fake.on("POST", r"/repos/owner/name/check-runs", (201, {"id": 555}))
            out = self.gh(fake).create_check_run(REPO, "abc", "Title", "S" * 70_000, "review")
            body = fake.requests_to("POST", r"/repos/owner/name/check-runs")[0]["body"]
        self.assertEqual(out, 555)
        self.assertEqual(body["conclusion"], "neutral")
        self.assertEqual(body["status"], "completed")
        self.assertEqual(body["name"], "deepseek-review")
        self.assertEqual(body["head_sha"], "abc")
        self.assertEqual(body["external_id"], "review")
        self.assertEqual(body["output"]["title"], "Title")
        self.assertLessEqual(len(body["output"]["summary"]), 65_000)
        self.assertGreater(len(body["output"]["summary"]), 60_000)

    def test_create_review_payload(self):
        comments = [{"path": "a.ts", "line": 3, "side": "RIGHT", "body": "x"}]
        with FakeGitHub() as fake:
            fake.on("POST", r"/repos/owner/name/pulls/9/reviews", (200, {"id": 777}))
            out = self.gh(fake).create_review(REPO, 9, "abc", "body", comments)
            body = fake.requests_to("POST", r"/repos/owner/name/pulls/9/reviews")[0]["body"]
        self.assertEqual(out, 777)
        self.assertEqual(body["event"], "COMMENT")
        self.assertEqual(body["commit_id"], "abc")
        self.assertEqual(body["body"], "body")
        self.assertEqual(body["comments"], comments)

    def test_post_error_is_http(self):
        with FakeGitHub() as fake:
            fake.on("POST", r"/repos/owner/name/check-runs", (422, {"message": "bad"}))
            with self.assertRaises(GitHubError) as cm:
                self.gh(fake).create_check_run(REPO, "abc", "T", "S", "review")
        self.assertEqual((cm.exception.kind, cm.exception.status), ("http", 422))
        self.assertIn("POST /repos/{r}/check-runs", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
