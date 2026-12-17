import asyncio
import io
import json
import time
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
from linkedin_follower.discovery import DiscoveredProfile
from linkedin_follower.state import RunState
from linkedin_follower.web import create_app, serve
from linkedin_follower.web_access import JWKS_REFRESH_INTERVAL, CloudflareAccess
from linkedin_follower.web_runs import real_runner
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

    def app(self, *, execute=None, admins=(ADMIN,), discover=None, discover_accounts=None):
        kwargs = {}
        if discover is not None:
            kwargs["discover"] = discover
        if discover_accounts is not None:
            kwargs["discover_accounts"] = discover_accounts
        return create_app(self.directory, password="", access=self.access, admins=admins, execute=execute, **kwargs)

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
                self.assertIs(admin_run["active"], True)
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

    def test_ready_discovery_excel_export_is_owner_only(self):
        matches = [DiscoveredProfile("Todd", "Acme", "Recruiter", URL)]
        app = create_app(self.directory, password="", access=self.access, admins=(ADMIN,),
                         execute=AsyncMock(), discover=AsyncMock(return_value=matches))
        with TestClient(app) as client:
            ready = client.post("/api/discover", headers=self.headers(),
                                json={"company": "Acme", "roles": ["Recruiter"]})
            self.assertEqual(ready.status_code, 201)
            route = f"/api/runs/{ready.json()['id']}/results.xlsx"
            self.assertEqual(client.get(route, headers=self.headers(TODD)).status_code, 200)
            self.assertEqual(client.get(route, headers=self.headers(AMBER)).status_code, 404)
            self.assertEqual(client.get(route, headers=self.headers(ADMIN)).status_code, 404)
            self.assertEqual(client.get(route).status_code, 401)

    def test_users_run_concurrently_and_owner_queues_are_fifo(self):
        executions = []

        async def execute(path, options, stop, on_status, live, *, owner):
            executions.append(path.stem)
            live.frame({"type": "frame", "jpeg": owner})
            await stop.wait()
            return RunResult(stop_reason="cancelled")

        todd, amber = self.headers(), self.headers(AMBER)
        with TestClient(self.app(execute=execute)) as client:
            todd_first, amber_first, amber_cancelled, todd_next = (
                self.upload(client, headers) for headers in (todd, amber, amber, todd)
            )

            def post(run_id, action, headers):
                response = client.post(f"/api/runs/{run_id}/{action}", headers=headers)
                self.assertEqual(response.status_code, 202)
                return response.json()

            self.assertEqual(post(todd_first, "start", todd)["state"], "running")
            self.assertEqual(post(amber_first, "start", amber)["state"], "running")
            self.assertEqual(client.get("/api/runs", headers=todd).json()["active"], todd_first)
            self.assertEqual(client.get("/api/runs", headers=amber).json()["active"], amber_first)

            entry = post(amber_cancelled, "start", amber)
            self.assertEqual((entry["state"], entry["queue_position"]), ("queued", 1))
            entry = post(todd_next, "start", todd)
            self.assertEqual((entry["state"], entry["queue_position"]), ("queued", 1))
            self.assertEqual(client.post(f"/api/runs/{amber_cancelled}/stop", headers=todd).status_code, 404)
            self.assertEqual(post(amber_cancelled, "stop", amber)["state"], "cancelled")
            queued = client.get("/api/runs", headers=todd).json()["runs"][0]
            self.assertEqual((queued["id"], queued["queue_position"]), (todd_next, 1))

            with client.websocket_connect(f"/ws/{todd_first}", headers=todd) as todd_socket, \
                    client.websocket_connect(f"/ws/{amber_first}", headers=amber) as amber_socket:
                self.assertEqual(todd_socket.receive_json()["run"]["state"], "running")
                self.assertEqual(todd_socket.receive_json(), {"type": "frame", "jpeg": TODD})
                self.assertEqual(amber_socket.receive_json()["run"]["state"], "running")
                self.assertEqual(amber_socket.receive_json(), {"type": "frame", "jpeg": AMBER})

                post(amber_first, "stop", amber)
                while (event := amber_socket.receive_json())["type"] != "run" or event["run"]["state"] != "cancelled":
                    pass
                self.assertIsNone(client.get("/api/runs", headers=amber).json()["active"])

                post(todd_first, "stop", todd)
                while (event := todd_socket.receive_json())["type"] != "run" or event["run"]["state"] != "cancelled":
                    pass

            with client.websocket_connect(f"/ws/{todd_next}", headers=todd) as socket:
                while (event := socket.receive_json())["type"] != "run" or event["run"]["state"] != "running":
                    pass
                post(todd_next, "stop", todd)

        self.assertEqual(executions, [todd_first, amber_first, todd_next])

    def test_people_searches_run_concurrently_per_user(self):
        companies = []
        release = Event()

        async def discover(query, *, stop_check, progress):
            companies.append(query.company)
            await asyncio.to_thread(release.wait)
            return [DiscoveredProfile(
                query.company, "Acme", "Recruiter", f"https://www.linkedin.com/in/{query.company.lower()}/",
            )]

        todd, amber = self.headers(), self.headers(AMBER)
        with TestClient(self.app(execute=AsyncMock(), discover=discover)) as client:
            first = client.post("/api/discovery-jobs", headers=todd,
                                json={"company": "Toddco", "roles": ["Recruiter"]})
            self.assertEqual(first.status_code, 202)
            second = client.post("/api/discovery-jobs", headers=amber,
                                 json={"company": "Amberco", "roles": ["Recruiter"]})
            self.assertEqual(second.status_code, 202)

            deadline = time.monotonic() + 1
            while len(companies) < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(companies, ["Toddco", "Amberco"])
            self.assertEqual(client.post("/api/discovery-jobs", headers=todd,
                                         json={"company": "Again", "roles": ["Recruiter"]}).status_code, 409)

            release.set()
            jobs = {}
            for key, headers, response in (("todd", todd, first), ("amber", amber, second)):
                route = f"/api/discovery-jobs/{response.json()['id']}"
                deadline = time.monotonic() + 1
                while time.monotonic() < deadline:
                    jobs[key] = client.get(route, headers=headers).json()
                    if jobs[key]["state"] == "ready":
                        break
                    time.sleep(0.01)
                self.assertEqual(jobs[key]["state"], "ready")
            self.assertEqual(jobs["todd"]["run"]["owner"], TODD)
            self.assertEqual(jobs["amber"]["run"]["owner"], AMBER)

    def test_account_and_company_searches_run_concurrently_per_user(self):
        started = []
        release = Event()

        async def discover(query, *, stop_check, progress):
            started.append(("company", query.company))
            await asyncio.to_thread(release.wait)
            return [DiscoveredProfile(query.company, "Acme", "Recruiter", "https://www.linkedin.com/in/company-search/")]

        async def discover_accounts(query, *, stop_check, progress):
            started.append(("accounts", query.people[0].name))
            await asyncio.to_thread(release.wait)
            return [DiscoveredProfile(query.people[0].name, "Acme", "", "https://www.linkedin.com/in/account-search/")]

        todd, amber = self.headers(), self.headers(AMBER)
        with TestClient(self.app(execute=AsyncMock(), discover=discover,
                                 discover_accounts=discover_accounts)) as client:
            first = client.post("/api/discovery-jobs", headers=todd,
                                json={"people": [{"name": "Todd Person", "organization": "Acme"}]})
            self.assertEqual(first.status_code, 202)
            second = client.post("/api/discovery-jobs", headers=amber,
                                 json={"company": "Amberco", "roles": ["Recruiter"]})
            self.assertEqual(second.status_code, 202)

            try:
                deadline = time.monotonic() + 1
                while len(started) < 2 and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(started, [("accounts", "Todd Person"), ("company", "Amberco")])
                self.assertEqual(client.post("/api/discovery-jobs", headers=todd,
                                             json={"company": "Again", "roles": ["Recruiter"]}).status_code, 409)
                self.assertEqual(client.post("/api/discovery-jobs", headers=amber,
                                             json={"people": [{"name": "Amber Person"}]}).status_code, 409)
            finally:
                release.set()

            jobs = {}
            for key, headers, response in (("todd", todd, first), ("amber", amber, second)):
                route = f"/api/discovery-jobs/{response.json()['id']}"
                deadline = time.monotonic() + 1
                while time.monotonic() < deadline:
                    jobs[key] = client.get(route, headers=headers).json()
                    if jobs[key]["state"] == "ready":
                        break
                    time.sleep(0.01)
                self.assertEqual(jobs[key]["state"], "ready")
            self.assertEqual((jobs["todd"]["kind"], jobs["todd"]["run"]["owner"]), ("accounts", TODD))
            self.assertEqual((jobs["amber"]["kind"], jobs["amber"]["run"]["owner"]), ("company", AMBER))
            self.assertIn("account_search", jobs["todd"]["run"]["options"])
            self.assertIn("company_search", jobs["amber"]["run"]["options"])

    def test_access_starts_fresh_without_claiming_password_mode_data(self):
        legacy = RunState(self.directory)
        legacy.mark_completed(URL, "Todd")
        legacy.profile_dir.mkdir()
        preferences = legacy.profile_dir / "Preferences"
        preferences.write_text("single-user profile", encoding="utf-8")
        password_app = create_app(self.directory, password="", execute=None)
        with TestClient(password_app, base_url="http://localhost") as client:
            run_id = self.upload(client, {"Origin": "http://localhost"})
            workbook = client.app.state.manager.store.upload_path(run_id)
        with TestClient(self.app(admins=(TODD,))) as client:
            self.assertEqual(client.get("/api/runs", headers=self.headers()).json()["runs"], [])
            self.assertEqual(client.get(f"/api/runs/{run_id}/results.csv", headers=self.headers()).status_code, 404)
        state, profile = UserStorage(self.directory, None).paths(TODD)
        user = RunState(state, profile_dir=profile)
        user.load()
        self.assertEqual(user.completed, set())
        self.assertFalse(user.profile_dir.exists())
        self.assertEqual(preferences.read_text(encoding="utf-8"), "single-user profile")
        self.assertEqual(workbook.read_bytes(), b"private workbook")
        legacy.load()
        self.assertEqual(legacy.completed, {URL})
        with TestClient(password_app, base_url="http://localhost") as client:
            self.assertEqual(client.get("/api/runs").json()["runs"][0]["id"], run_id)

    def test_real_runner_selects_each_owners_profile_and_completion_state(self):
        users = UserStorage(self.directory, None)
        execute = real_runner(self.directory, None, None, users=users)
        runner = Mock(run_parallel=AsyncMock(return_value=RunResult()))
        with patch("linkedin_follower.web_runs.hatz_adapter", return_value=Mock(aclose=AsyncMock())), patch(
            "linkedin_follower.web_runs.Enrichinator", return_value=runner
        ) as worker, TestClient(self.app(execute=execute)) as client:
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
