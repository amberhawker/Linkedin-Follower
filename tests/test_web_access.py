import asyncio
import io
import json
import sqlite3
import time
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import AsyncMock, Mock, patch

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from linkedin_follower.Enrich import RunResult
from linkedin_follower.state import RunState
from linkedin_follower.web import create_app, serve
from linkedin_follower.web_access import JWKS_REFRESH_INTERVAL, CloudflareAccess
from linkedin_follower.web_runs import RunOptions, real_runner
from linkedin_follower.web_storage import UserStorage

ISSUER = "https://test.cloudflareaccess.com"
AUDIENCE = "access-test-audience"
TODD = "todd@example.test"
AMBER = "amber@example.test"
ADMIN = "admin@example.test"
ORIGIN = {"Origin": "http://testserver"}
URL = "https://www.linkedin.com/in/todd/"


class TestWebAccess(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.access = CloudflareAccess("test.cloudflareaccess.com", AUDIENCE)
        self.keys = [self.jwk(self.key, "first")]
        opener = self.enterContext(patch("jwt.jwks_client.urllib.request.build_opener"))
        self.fetch = opener.return_value.open
        self.fetch.side_effect = lambda *args, **kwargs: io.StringIO(json.dumps({"keys": self.keys}))
        self.enterContext(patch("linkedin_follower.web.validate_workbook", return_value=1))

    @staticmethod
    def jwk(key, kid):
        return {**jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True), "kid": kid, "use": "sig"}

    def headers(self, email=TODD, *, key=None, kid="first", **claims):
        payload = {"email": email, "aud": AUDIENCE, "iss": ISSUER, "exp": int(time.time()) + 3600, **claims}
        assertion = jwt.encode(payload, key or self.key, algorithm="RS256", headers={"kid": kid})
        return {**ORIGIN, "Cf-Access-Jwt-Assertion": assertion}

    def app(self, *, execute=None, users=None, admins=(ADMIN,)):
        return create_app(self.directory, password="", access=self.access, admins=admins, users=users,
                          execute=execute)

    def test_assertion_is_required_for_all_http_routes(self):
        with TestClient(self.app()) as client:
            for path in ("/", "/dashboard.css", "/dashboard.js", "/login", "/api/runs"):
                self.assertEqual(client.get(path, headers={"Cf-Access-Authenticated-User-Email": TODD}).status_code,
                                 401, path)
            invalid = (
                self.headers(aud="wrong"), self.headers(exp=int(time.time()) - 1), self.headers(key=self.other_key),
                self.headers(iss="https://wrong.cloudflareaccess.com"), self.headers(email=42),
            )
            for headers in invalid:
                self.assertEqual(client.get("/api/runs", headers=headers).status_code, 401)
            self.assertEqual(client.get("/", headers=self.headers()).status_code, 200)
            self.assertEqual(self.fetch.call_count, 1)
            self.assertEqual(self.fetch.call_args.args[0].full_url, f"{ISSUER}/cdn-cgi/access/certs")

    def test_unknown_key_refreshes_cached_jwks(self):
        with TestClient(self.app()) as client, patch("linkedin_follower.web_access.monotonic", return_value=100) as now:
            self.assertEqual(client.get("/", headers=self.headers()).status_code, 200)
            self.keys = [self.jwk(self.other_key, "rotated")]
            rotated = self.headers(key=self.other_key, kid="rotated")
            self.assertEqual(client.get("/", headers=rotated).status_code, 401)
            self.assertEqual(self.fetch.call_count, 1)
            now.return_value += JWKS_REFRESH_INTERVAL
            self.assertEqual(client.get("/", headers=rotated).status_code, 200)
            self.assertEqual(client.get("/", headers=rotated).status_code, 200)
        self.assertEqual(self.fetch.call_count, 2)

    def test_cached_key_signs_in_during_failed_refresh_and_misses_back_off(self):
        async def check(now):
            known = self.headers()["Cf-Access-Jwt-Assertion"]
            unknown = self.headers(kid="unknown")["Cf-Access-Jwt-Assertion"]
            self.assertEqual(await self.access.identity(known), TODD)
            now.return_value += JWKS_REFRESH_INTERVAL
            started, release = asyncio.Event(), Event()
            loop = asyncio.get_running_loop()

            def fail(*args, **kwargs):
                loop.call_soon_threadsafe(started.set)
                release.wait(3)
                raise TimeoutError

            self.fetch.side_effect = fail
            refresh = asyncio.create_task(self.access.identity(unknown))
            try:
                await asyncio.wait_for(started.wait(), 2)
                self.assertEqual(await asyncio.wait_for(self.access.identity(known), 1), TODD)
            finally:
                release.set()
                self.assertIsNone(await refresh)
            for kid in ("another", "yet-another"):
                self.assertIsNone(await self.access.identity(self.headers(kid=kid)["Cf-Access-Jwt-Assertion"]))

        with patch("linkedin_follower.web_access.monotonic", return_value=100) as now:
            asyncio.run(check(now))
        self.assertEqual(self.fetch.call_count, 2)

    def test_serve_access_settings_allow_no_password_and_reject_partial_config(self):
        env = {"CF_ACCESS_TEAM_DOMAIN": "test.cloudflareaccess.com", "HATZ_API_KEY": "fake"}
        with patch.dict("os.environ", env, clear=True), patch("linkedin_follower.web.uvicorn.run") as launch:
            with self.assertRaises(SystemExit):
                serve(["--host", "0.0.0.0"])
            launch.assert_not_called()
        with patch.dict("os.environ", {**env, "CF_ACCESS_AUD": AUDIENCE}, clear=True), patch(
            "linkedin_follower.web.uvicorn.run"
        ) as launch:
            self.assertEqual(serve(["--host", "0.0.0.0", "--state-dir", str(self.directory)]), 0)
            launch.assert_called_once()

    def upload(self, client, headers):
        response = client.post("/api/runs", content=b"private workbook", headers=headers)
        self.assertEqual(response.status_code, 201)
        return response.json()["id"]

    def test_admin_sees_status_and_can_stop_but_only_owner_can_access_run_data_and_chrome(self):
        async def execute(path, options, stop, on_status, live, *, owner):
            self.assertEqual(owner, TODD)
            self.assertEqual(path.read_bytes(), b"private workbook")
            live.frame({"type": "frame", "jpeg": "private"})
            await stop.wait()
            return RunResult(stop_reason="cancelled")

        todd, amber, admin = (self.headers(email) for email in (TODD, AMBER, ADMIN))
        with TestClient(self.app(execute=execute)) as client:
            run_id = self.upload(client, todd)
            route = f"/api/runs/{run_id}"
            ws = f"/ws/{run_id}"
            self.assertEqual(client.post(f"{route}/start", headers=todd).status_code, 202)
            with client.websocket_connect(ws, headers=todd) as socket:
                self.assertEqual(socket.receive_json()["run"]["state"], "running")
                self.assertEqual(socket.receive_json(), {"type": "frame", "jpeg": "private"})
                self.assertEqual(client.get("/api/runs", headers=amber).json(),
                                 {"runs": [], "active": None, "multi_user": True})
                admin_run = client.get("/api/runs", headers=admin).json()["runs"][0]
                self.assertEqual((admin_run["owner"], admin_run["state"], admin_run["owned"]), (TODD, "running", False))
                self.assertEqual(admin_run["options"], {"platform": "linkedin"})
                self.assertEqual(client.get(f"{route}/results.csv", headers=todd).status_code, 200)
                for headers in (amber, admin):
                    self.assertEqual(client.get(f"{route}/results.csv", headers=headers).status_code, 404)
                    self.assertEqual(client.post(f"{route}/start", headers=headers).status_code, 404)
                for headers in (ORIGIN, amber, admin):
                    with self.assertRaises(WebSocketDisconnect):
                        with client.websocket_connect(ws, headers=headers):
                            self.fail("Cross-user or unauthenticated live view was accepted.")
                self.assertEqual(client.post(f"{route}/stop", headers=amber).status_code, 404)
                self.assertEqual(client.post(f"{route}/stop", headers=admin).status_code, 202)

    def test_global_queue_is_fifo_and_owners_can_cancel(self):
        executions = []

        async def execute(path, options, stop, on_status, live, *, owner):
            executions.append(path.stem)
            await stop.wait()
            return RunResult(stop_reason="cancelled")

        todd, amber = self.headers(), self.headers(AMBER)
        with TestClient(self.app(execute=execute)) as client:
            running, next_run, cancelled, last = (self.upload(client, headers) for headers in (todd, amber, amber, todd))

            def post(run_id, action, headers):
                response = client.post(f"/api/runs/{run_id}/{action}", headers=headers)
                self.assertEqual(response.status_code, 202)
                return response.json()

            self.assertEqual(post(running, "start", todd)["state"], "running")
            for position, run_id, headers in ((1, next_run, amber), (2, cancelled, amber), (3, last, todd)):
                entry = post(run_id, "start", headers)
                self.assertEqual((entry["state"], entry["queue_position"]), ("queued", position))
            self.assertEqual(client.post(f"/api/runs/{cancelled}/stop", headers=todd).status_code, 404)
            self.assertEqual(post(cancelled, "stop", amber)["state"], "cancelled")
            first_queue = client.get("/api/runs", headers=todd).json()["runs"][0]
            self.assertEqual((first_queue["id"], first_queue["queue_position"]), (last, 2))

            for previous, upcoming, previous_owner, owner in (
                (running, next_run, todd, amber), (next_run, last, amber, todd),
            ):
                with client.websocket_connect(f"/ws/{upcoming}", headers=owner) as socket:
                    self.assertEqual(socket.receive_json()["run"]["state"], "queued")
                    post(previous, "stop", previous_owner)
                    while (event := socket.receive_json())["type"] != "run" or event["run"]["state"] != "running":
                        pass
            post(last, "stop", todd)
        self.assertEqual(executions, [running, next_run, last])

    def test_legacy_data_migrates_to_first_admin_with_existing_docker_profile(self):
        state = self.directory
        with TemporaryDirectory() as directory:
            profile = Path(directory)
            (profile / "Default").mkdir()
            (profile / "Default" / "Preferences").write_text("original profile", encoding="utf-8")
            legacy = RunState(state, profile_dir=profile)
            legacy.remember(URL, "Todd", "Acme")
            legacy.mark_completed(URL, "Todd")
            uploads = state / "web" / "uploads"
            uploads.mkdir(parents=True)
            (uploads / "legacy.xlsx").write_bytes(b"original workbook")
            with sqlite3.connect(state / "web" / "runs.sqlite3") as db:
                db.execute("""CREATE TABLE runs (id TEXT PRIMARY KEY, options TEXT NOT NULL, people INTEGER NOT NULL,
                    state TEXT NOT NULL DEFAULT 'ready', completed INTEGER NOT NULL DEFAULT 0,
                    stopped_platforms TEXT NOT NULL DEFAULT '[]', created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
                options = RunOptions("linkedin", "Organization", [], "Data Confidence")
                db.execute("INSERT INTO runs (id, options, people) VALUES (?, ?, 1)", ("legacy", json.dumps(asdict(options))))

            users = UserStorage(state, profile)
            with TestClient(self.app(users=users, admins=(TODD, AMBER))) as client:
                todd_runs = client.get("/api/runs", headers=self.headers()).json()["runs"]
                self.assertEqual((todd_runs[0]["id"], todd_runs[0]["owner"], todd_runs[0]["owned"]), ("legacy", TODD, True))
                self.assertEqual(client.app.state.manager.store.upload_path("legacy", TODD).read_bytes(),
                                 b"original workbook")
                self.assertFalse((uploads / "legacy.xlsx").exists())
            with TestClient(self.app(users=users, admins=(AMBER, TODD))) as client:
                self.assertEqual(client.get("/api/runs/legacy/results.csv", headers=self.headers(AMBER)).status_code, 404)
            todd_state, todd_profile = users.paths(TODD)
            amber_state, amber_profile = users.paths(AMBER)
            migrated = RunState(todd_state, profile_dir=todd_profile)
            migrated.load()
            self.assertEqual(migrated.completed, {URL})
            self.assertEqual(migrated.lookup("Todd", "Acme"), URL)
            self.assertEqual((todd_profile / "Default" / "Preferences").read_text(encoding="utf-8"), "original profile")
            self.assertFalse(amber_profile.exists())
            self.assertFalse(amber_state.exists())

    def test_recreated_cli_state_is_not_migrated_on_dashboard_restart(self):
        cli = RunState(self.directory)
        cli.remember(URL, "Todd", "Original Org")
        users = UserStorage(self.directory, None)
        with TestClient(self.app(users=users, admins=(TODD,))):
            pass
        cli = RunState(self.directory)
        cli.remember(URL, "Todd", "New CLI Org")
        with TestClient(self.app(users=UserStorage(self.directory, None), admins=(AMBER, TODD))) as client:
            self.assertEqual(client.get("/api/runs", headers=self.headers()).status_code, 200)
        migrated = RunState(users.paths(TODD)[0])
        migrated.load()
        self.assertEqual(migrated.lookup("Todd", "Original Org"), URL)
        cli.load()
        self.assertEqual(cli.lookup("Todd", "New CLI Org"), URL)

    def test_external_default_profile_symlink_keeps_login_and_completion_after_restart(self):
        for explicit in (False, True):
            with self.subTest(explicit=explicit), TemporaryDirectory() as directory:
                root = Path(directory) / "data"
                root.mkdir()
                external = root.parent / "profile"
                external.mkdir()
                (external / "Preferences").write_text("original profile", encoding="utf-8")
                alias = root / "chrome_profile"
                alias.symlink_to("../profile", target_is_directory=True)
                profile_setting = alias if explicit else None
                legacy = RunState(root, profile_dir=profile_setting)
                legacy.mark_completed(URL, "Todd")

                for first_admin in (TODD, AMBER):
                    users = UserStorage(root, profile_setting)
                    self.assertEqual(users.migrate(first_admin), TODD)
                    todd_state, todd_profile = users.paths(TODD)
                    todd = RunState(todd_state, profile_dir=todd_profile)
                    todd.load()
                    self.assertEqual(todd.completed, {URL})
                    self.assertEqual((todd.profile_dir / "Preferences").read_text(encoding="utf-8"), "original profile")
                    amber_state, amber_profile = users.paths(AMBER)
                    self.assertFalse(RunState(amber_state, profile_dir=amber_profile).profile_dir.exists())

    def test_real_runner_selects_each_owners_profile_and_completion_state(self):
        users = UserStorage(self.directory, None)
        execute = real_runner(self.directory, None, None, users=users)
        runner = Mock(run_parallel=AsyncMock(return_value=RunResult()))
        with patch("linkedin_follower.web_runs.hatz_adapter", return_value=Mock(aclose=AsyncMock())), patch(
            "linkedin_follower.web_runs.Enrichinator", return_value=runner
        ) as worker, TestClient(self.app(execute=execute, users=users)) as client:
            for email in (TODD, AMBER):
                headers = self.headers(email)
                run_id = self.upload(client, headers)
                with client.websocket_connect(f"/ws/{run_id}", headers=headers) as socket:
                    self.assertEqual(client.post(f"/api/runs/{run_id}/start", headers=headers).status_code, 202)
                    while (event := socket.receive_json())["type"] != "run" or event["run"]["state"] != "finished":
                        pass
            todd, amber = (call.args[3] for call in worker.call_args_list)
            self.assertTrue(all(call.kwargs["single_browser"] for call in worker.call_args_list))
            self.assertEqual((todd.root, amber.root), (users.paths(TODD)[0], users.paths(AMBER)[0]))
            self.assertNotEqual(todd.profile_dir, amber.profile_dir)
            self.assertNotEqual(todd.csv_path, amber.csv_path)
