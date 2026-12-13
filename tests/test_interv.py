"""Intervention service tests: queue, auth, dedupe, expiry, pushes.

No browser and no network: the store uses a temp file, the notifier is stubbed,
and the API is exercised with TestClient. The worker-side resumption loop is
tested against a fake page object.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "src"))

try:
    from fastapi.testclient import TestClient
    HAVE_FASTAPI = True
except ImportError:  # pragma: no cover - keeps the stdlib-only contract
    HAVE_FASTAPI = False

TOKEN = "test-token"
os.environ["INTERV_TOKEN"] = TOKEN
os.environ.setdefault("INTERV_LINK_TTL", "3600")

from interv import auth, db  # noqa: E402
from interv.ntfy import Notifier  # noqa: E402

API = "/api"


class FakeNotifier(Notifier):
    def __init__(self):
        super().__init__("http://ntfy", "topic")
        self.calls: list[dict] = []

    def send(self, title, message, click=None, priority="high", tags=""):
        self.calls.append({"title": title, "message": message, "click": click})
        return True


def make_store(**kw):
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    return db.Store(tmp.name, kw.get("session_ttl", 60), kw.get("intervention_ttl", 60)), tmp.name


class TestStore(unittest.TestCase):
    def setUp(self):
        self.store, self.path = make_store()

    def tearDown(self):
        os.unlink(self.path)

    def test_wal_is_on(self):
        mode = self.store.db.execute("PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(mode.lower(), "wal")

    def test_one_open_intervention_per_application(self):
        app = self.store.create_app("https://x.test/1", "Acme", "SWE", "Greenhouse", None)
        sess = self.store.create_session(app["id"], 6100, "pw", ":90")
        first = self.store.create_intervention(app["id"], sess["id"], "captcha")
        second = self.store.create_intervention(app["id"], sess["id"], "captcha again")
        self.assertEqual(first["id"], second["id"])

    def test_duplicate_application_detected(self):
        self.store.create_app("https://x.test/1", "Acme", "SWE", None, None)
        self.assertIsNotNone(self.store.duplicate_of("https://x.test/1"))
        self.assertIsNone(self.store.duplicate_of("https://x.test/2"))

    def test_failed_application_may_be_retried(self):
        app = self.store.create_app("https://x.test/1", "Acme", "SWE", None, None)
        self.store.set_app_status(app["id"], "failed")
        self.assertIsNone(self.store.duplicate_of("https://x.test/1"))

    def test_claim_is_exclusive_and_releasable(self):
        item = self._pending()
        self.assertEqual(self.store.claim(item["id"], "phone")["status"], "claimed")
        self.assertEqual(self.store.claim(item["id"], "other")["claim_owner"], "other")
        self.assertEqual(self.store.release(item["id"])["status"], "pending")

    def test_resolve_is_terminal(self):
        item = self._pending()
        self.assertEqual(self.store.resolve(item["id"], "auto")["status"], "resolved")
        self.assertEqual(self.store.release(item["id"])["claim_owner"], None)
        self.assertEqual(self.store.get_intervention(item["id"])["status"], "resolved")
        self.assertEqual(self.store.get_intervention(item["id"])["resolution"], "auto")

    def test_expiry_sweeps_interventions_and_sessions(self):
        item = self._pending()
        with self.store.lock:
            self.store.db.execute("UPDATE interventions SET expires_at = ?", (time.time() - 1,))
            self.store.db.execute("UPDATE sessions SET expires_at = ?", (time.time() - 1,))
            self.store.db.commit()
        expired = self.store.expire_stale()
        self.assertEqual([e["id"] for e in expired], [item["id"]])
        self.assertEqual(self.store.get_intervention(item["id"])["resolution"], "expired")
        self.assertEqual(self.store.live_sessions(), [])

    def test_unknown_state_rejected(self):
        app = self.store.create_app("https://x.test/1", "Acme", "SWE", None, None)
        with self.assertRaises(ValueError):
            self.store.set_app_status(app["id"], "banana")

    def _pending(self):
        app = self.store.create_app("https://x.test/1", "Acme", "SWE", "Greenhouse", None)
        sess = self.store.create_session(app["id"], 6100, "pw", ":90")
        return self.store.create_intervention(app["id"], sess["id"], "captcha")


class TestAuth(unittest.TestCase):
    def test_tokens_are_scoped_and_expiring(self):
        a = auth.Auth("secret", link_ttl=60)
        token = a.sign(auth.DASHBOARD)
        self.assertTrue(a.verify(token, auth.DASHBOARD))
        self.assertFalse(a.verify(token + "x", auth.DASHBOARD))
        self.assertFalse(a.verify("garbage", auth.DASHBOARD))
        expired = auth.Auth("secret", link_ttl=-1).sign(auth.DASHBOARD)
        self.assertFalse(a.verify(expired, auth.DASHBOARD))

    def test_other_secret_rejected(self):
        self.assertFalse(auth.Auth("a", 60).verify(auth.Auth("b", 60).sign(auth.DASHBOARD), auth.DASHBOARD))


@unittest.skipUnless(HAVE_FASTAPI, "fastapi not installed")
class TestApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from interv.api import create_app
        cls.store, cls.path = make_store()
        cls.notifier = FakeNotifier()
        cls.client = TestClient(create_app(cls.store, cls.notifier))
        cls.worker = {"Authorization": f"Bearer {TOKEN}"}

    @classmethod
    def tearDownClass(cls):
        os.unlink(cls.path)

    def new_app(self, url="https://x.test/1"):
        r = self.client.post(f"{API}/apps", headers=self.worker,
                             json={"url": url, "company": "Acme", "job_title": "SWE", "portal": "Lever"})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["app"]

    def session(self, app_id):
        r = self.client.post(f"{API}/sessions", headers=self.worker,
                             json={"app_id": app_id, "vnc_port": 6100, "vnc_password": "pw", "display": ":90"})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def test_worker_endpoints_need_the_bearer_token(self):
        self.assertEqual(self.client.get(f"{API}/interventions/none").status_code, 401)
        r = self.client.post(f"{API}/apps", json={"url": "https://x.test/9"})
        self.assertEqual(r.status_code, 401)

    def test_intervention_creates_one_push_and_marks_awaiting(self):
        app = self.new_app("https://x.test/push")
        sess = self.session(app["id"])
        before = len(self.notifier.calls)
        r = self.client.post(f"{API}/interventions", headers=self.worker,
                             json={"app_id": app["id"], "session_id": sess["id"], "reason": "captcha"})
        self.assertEqual(r.status_code, 200, r.text)
        item = r.json()
        self.assertEqual(len(self.notifier.calls), before + 1)
        self.assertIn("Acme", self.notifier.calls[-1]["message"])
        self.assertIn("CAPTCHA", self.notifier.calls[-1]["message"].upper())
        self.assertIn("/s/", self.notifier.calls[-1]["click"])
        # second request for the same app does not push again
        self.client.post(f"{API}/interventions", headers=self.worker,
                         json={"app_id": app["id"], "session_id": sess["id"], "reason": "captcha"})
        self.assertEqual(len(self.notifier.calls), before + 1)
        self.assertEqual(self.store.get_app(app["id"])["status"], "awaiting")

    def test_worker_sees_resolution(self):
        app = self.new_app("https://x.test/poll")
        sess = self.session(app["id"])
        item = self.client.post(f"{API}/interventions", headers=self.worker,
                                json={"app_id": app["id"], "session_id": sess["id"],
                                      "reason": "captcha"}).json()
        self.client.post(f"{API}/interventions/{item['id']}/resolve", cookies=self.cookie())
        got = self.client.get(f"{API}/interventions/{item['id']}", headers=self.worker).json()
        self.assertEqual(got["status"], "resolved")

    def test_human_endpoints_need_a_link(self):
        app = self.new_app("https://x.test/human")
        self.assertEqual(self.client.get(f"{API}/state").status_code, 401)
        self.assertEqual(self.client.post(f"{API}/interventions/nope/claim").status_code, 401)

    def test_dashboard_link_sets_cookie_and_serves_page(self):
        fresh = TestClient(self.client.app)
        r = fresh.get(f"/?k={auth.Auth(TOKEN).sign(auth.DASHBOARD)}")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Apply agent", r.text)
        self.assertIn(auth.COOKIE, r.cookies)
        self.assertEqual(fresh.get(f"{API}/state").status_code, 200)

    def test_expired_link_is_locked(self):
        fresh = TestClient(self.client.app)
        old = auth.Auth(TOKEN, link_ttl=-5).sign(auth.DASHBOARD)
        self.assertEqual(fresh.get(f"/?k={old}").status_code, 401)

    def test_viewer_requires_cookie_and_live_session(self):
        app = self.new_app("https://x.test/view")
        sess = self.session(app["id"])
        self.assertEqual(self.client.get(f"/s/{sess['id']}").status_code, 401)
        r = self.client.get(f"/s/{sess['id']}", cookies=self.cookie())
        self.assertEqual(r.status_code, 200)
        self.assertIn("/vnc.html", r.text)
        self.assertIn("6100", r.text)
        self.assertEqual(self.client.get("/s/nope", cookies=self.cookie()).status_code, 404)

    def test_expired_session_viewer_is_gone(self):
        app = self.new_app("https://x.test/dead")
        sess = self.session(app["id"])
        self.store.close_session(sess["id"])
        self.assertEqual(self.client.get(f"/s/{sess['id']}", cookies=self.cookie()).status_code, 410)

    def test_duplicate_url_flagged(self):
        self.new_app("https://x.test/dupe")
        r = self.client.post(f"{API}/apps", headers=self.worker, json={"url": "https://x.test/dupe"})
        self.assertTrue(r.json()["duplicate"])

    def cookie(self):
        return {auth.COOKIE: auth.Auth(TOKEN).sign(auth.DASHBOARD)}


@unittest.skipUnless(HAVE_FASTAPI, "fastapi not installed")
class TestUnstuckRung(unittest.TestCase):
    """A fake engine binary exercises the rescue -> wait -> resolve loop."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.engine = str(Path(self.dir) / "engine")
        self.state = Path(self.dir) / "waits"
        self.state.write_text("0")
        Path(self.engine).write_text(f"""#!/bin/sh
case "$1" in
  check) echo '{{"status":"check_found"}}'; exit 20 ;;
  rescue) echo '{{"status":"human_needed","id":"req1","link":"https://unstuck.test/s/req1#t=abc"}}'; exit 10 ;;
  wait) n=$(cat {self.state}); n=$((n+1)); echo $n > {self.state}
        if [ "$n" -ge 2 ]; then echo '{{"status":"resolved"}}'; exit 0; fi
        echo '{{"status":"waiting"}}'; exit 11 ;;
  *) exit 0 ;;
esac
""")
        Path(self.engine).chmod(0o755)
        os.environ["UNSTUCK_ENGINE"] = self.engine
        sys.path.insert(0, str(HERE.parent / "src"))
        import run as run_mod
        from interv import unstuck
        self.run_mod, self.unstuck = run_mod, unstuck
        self.store, self.path = make_store()
        from interv.api import create_app
        self.client = TestClient(create_app(self.store, FakeNotifier()))
        self.hdrs = {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"}

    def tearDown(self):
        os.environ.pop("UNSTUCK_ENGINE", None)
        os.unlink(self.path)
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_rescue_link_is_queued_and_run_resumes(self):
        app = self.store.create_app("https://x.test/u", "Acme", "SWE", "Lever", None)
        sess = self.store.create_session(app["id"], 6100, "pw", ":90")
        job = self.run_mod.Run.__new__(self.run_mod.Run)
        job.app_id, job.session_id, job.item_id = app["id"], sess["id"], None
        job.service = self.run_mod.client.Service("http://testserver", TOKEN)
        job.service._call = lambda m, p, body=None, quiet=False: self.client.request(
            m, p, headers=self.hdrs, content=json.dumps(body) if body is not None else None).json()
        page = FakePage(clear_after=1)
        page.url = "https://x.test/u"
        opts = self._opts()
        report = self.run_mod.ensure_cleared(page, opts, job)
        self.assertTrue(report["solved"])
        self.assertEqual(report["how"], "unstuck")
        stored = self.store._all("SELECT * FROM interventions")[0]
        self.assertEqual(stored["external_url"], "https://unstuck.test/s/req1#t=abc")
        self.assertEqual(stored["status"], "resolved")
        self.assertEqual(stored["resolution"], "unstuck")

    def _opts(self, timeout=20.0):
        class O:
            handoff = "auto"
            captcha_timeout = 0.0
            handoff_timeout = timeout
            cdp_port = 9333

            def screenshot(self):
                return None
        return O()


class TestHermes(unittest.TestCase):
    def setUp(self):
        self.saved = {k: os.environ.pop(k, None) for k in
                      ("HERMES_CMD", "HERMES_TARGET", "HERMES_SSH", "NTFY_URL", "NTFY_TOPIC")}
        from interv import hermes
        self.hermes = hermes

    def tearDown(self):
        for k, v in self.saved.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v

    def test_not_configured_is_silent(self):
        self.assertIsNone(self.hermes.command())
        self.assertIsNone(self.hermes.build())

    def test_ssh_form_targets_the_vps(self):
        os.environ.update(HERMES_SSH="me@vps", HERMES_TARGET="photon")
        argv = self.hermes.command()
        self.assertEqual(argv[:1], ["ssh"])
        self.assertIn("me@vps", argv)
        self.assertEqual(argv[-4:], ["hermes", "send", "-t", "photon"])
        self.assertTrue(self.hermes.build().enabled)

    def test_body_and_link_are_piped_to_the_command(self):
        out = tempfile.NamedTemporaryFile(suffix=".txt", delete=False)
        out.close()
        os.environ["HERMES_CMD"] = f"sh -c 'cat > {out.name}'"
        self.assertTrue(self.hermes.build().send("Title", "Contoso - SWE", "https://x/s/1?t=abc"))
        sent = Path(out.name).read_text()
        os.unlink(out.name)
        self.assertIn("Contoso - SWE", sent)
        self.assertIn("Title", sent)
        self.assertIn("https://x/s/1?t=abc", sent)

    def test_failure_is_false_and_warns_once(self):
        os.environ["HERMES_CMD"] = "false"
        notifier = self.hermes.build()
        self.assertFalse(notifier.send("T", "m"))
        self.assertFalse(notifier.send("T", "m"))
        self.assertTrue(notifier._warned)

    def test_hermes_wins_over_ntfy(self):
        from interv.api import create_app
        os.environ.update(HERMES_TARGET="photon", NTFY_URL="http://ntfy", NTFY_TOPIC="t")
        app = create_app(make_store()[0])
        self.assertEqual(type(app.state.notifier).__name__, "HermesNotifier")
        os.environ.pop("HERMES_TARGET")
        app = create_app(make_store()[0])
        self.assertEqual(type(app.state.notifier).__name__, "Notifier")


class FakePage:
    """Page stub: `cleared` flips after N polls, like a human solving it."""

    frames: list = []

    def __init__(self, clear_after: int | None, kinds=("recaptcha",)):
        self.polls = 0
        self.clear_after = clear_after
        self.kinds = kinds

    def wait_for_timeout(self, _ms):
        self.polls += 1

    def evaluate(self, js, arg=None):
        if "just a moment" in js:
            return False
        if arg and isinstance(arg[0], list):
            return {k: True for k in self.kinds}
        return self.clear_after is not None and self.polls >= self.clear_after


@unittest.skipUnless(HAVE_FASTAPI, "fastapi not installed")
class TestResumption(unittest.TestCase):
    """The worker must resume on page evidence, and only then."""

    def setUp(self):
        import run as run_mod
        self.run_mod = run_mod
        self.store, self.path = make_store()
        from interv.api import create_app
        self.notifier = FakeNotifier()
        self.client = TestClient(create_app(self.store, self.notifier))
        self.worker_hdrs = {"Authorization": f"Bearer {TOKEN}"}

    def tearDown(self):
        os.unlink(self.path)

    def _job(self):
        app = self.store.create_app("https://x.test/r", "Acme", "SWE", "Lever", None)
        sess = self.store.create_session(app["id"], 6100, "pw", ":90")
        job = self.run_mod.Run.__new__(self.run_mod.Run)
        job.app_id, job.session_id = app["id"], sess["id"]
        job.service = self.run_mod.client.Service(f"http://testserver", TOKEN)
        job.service._call = lambda method, path, body=None, quiet=False: self._proxy(method, path, body)
        return job

    def _proxy(self, method, path, body):
        import json
        r = self.client.request(method, path,
                                headers={**self.worker_hdrs, "Content-Type": "application/json"},
                                content=json.dumps(body) if body is not None else None)
        return r.json() if r.content else None

    def test_resumes_once_the_page_is_clear(self):
        job = self._job()
        page = FakePage(clear_after=2)
        opts = self._opts()
        report = self.run_mod.ensure_cleared(page, opts, job)
        self.assertTrue(report["solved"])
        self.assertEqual(report["how"], "human")
        item = self.store.open_intervention_for(job.app_id)
        self.assertIsNone(item)  # resolved, queue empty again
        self.assertEqual(self.store._all("SELECT * FROM interventions")[0]["resolution"], "auto")

    def test_does_not_resume_while_page_still_blocked(self):
        job = self._job()
        page = FakePage(clear_after=None)
        opts = self._opts(timeout=1.0)
        report = self.run_mod.ensure_cleared(page, opts, job)
        self.assertFalse(report.get("solved"))
        self.assertIsNotNone(self.store.open_intervention_for(job.app_id))

    def _opts(self, timeout=10.0):
        class O:
            handoff = "auto"
            captcha_timeout = 0.0
            handoff_timeout = timeout
            cdp_port = None  # no takeover engine in these cases

            def screenshot(self):
                return None
        o = O()
        o.captcha = self.run_mod.captcha
        return o


if __name__ == "__main__":
    unittest.main()
