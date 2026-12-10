import asyncio
import csv
import io
import json
import sqlite3
from time import monotonic, sleep
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

import pandas as pd
import uvicorn
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from requests import HTTPError, ReadTimeout
from starlette.websockets import WebSocketDisconnect

from linkedin_follower.Enrich import Person, ProfileStatus, RunResult
from linkedin_follower.account_search import AccountPerson, AccountSearch
from linkedin_follower.discovery import CompanySearch, DiscoveredProfile
from linkedin_follower.hatz import HatzProfileMatchError
from linkedin_follower.live_chrome import LiveChrome, Screencast
from linkedin_follower.run_debug import debug, progress_log, sink
from linkedin_follower.setup import BrowserStartupError
from linkedin_follower.web import COOKIE, MAX_DISCOVERY_BODY, create_app, input_command, serve
from linkedin_follower.web_runs import RunManager, RunOptions

ORIGIN = {"Origin": "http://testserver"}
TODD_URL = "https://www.instagram.com/todd/"


class TestChromeInput(TestCase):
    def test_mouse_move_carries_held_button_for_a_drag(self):
        event = {"type": "mouse", "kind": "mouseMoved", "x": 35, "y": 40, "button": -1, "buttons": 1}
        self.assertEqual(input_command(event), (
            "Input.dispatchMouseEvent",
            {"type": "mouseMoved", "x": 35, "y": 40, "button": "left", "buttons": 1},
        ))
        self.assertEqual(input_command({**event, "buttons": 0}), (
            "Input.dispatchMouseEvent",
            {"type": "mouseMoved", "x": 35, "y": 40, "button": "none", "buttons": 0},
        ))

    def test_ctrl_editing_keys_carry_cdp_commands_on_keydown_only(self):
        def event(key, modifiers, kind="keyDown"):
            letter = key.upper()
            return {"type": "key", "kind": kind, "key": key, "code": f"Key{letter}",
                    "keyCode": ord(letter), "modifiers": modifiers}

        method, params = input_command(event("a", 2))
        self.assertEqual(method, "Input.dispatchKeyEvent")
        self.assertEqual(params["commands"], ["selectAll"])
        self.assertEqual(params["modifiers"], 2)
        self.assertEqual(input_command(event("z", 2))[1]["commands"], ["undo"])
        self.assertEqual(input_command(event("z", 10))[1]["commands"], ["redo"])
        self.assertEqual(input_command(event("y", 2))[1]["commands"], ["redo"])
        self.assertNotIn("commands", input_command(event("a", 0))[1])
        self.assertNotIn("commands", input_command(event("a", 2, "keyUp"))[1])


class FakeCDPSocket:
    def __init__(self):
        self.incoming = asyncio.Queue()
        self.sent = []
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.incoming.get()

    async def send(self, data):
        self.sent.append(json.loads(data))

    async def close(self):
        self.closed = True


class TestLiveChrome(IsolatedAsyncioTestCase):
    async def test_console_is_relayed_to_the_run_debug_sink(self):
        socket = FakeCDPSocket()
        messages = []
        token = sink.set(messages.append)
        screen = Screencast(socket, lambda frame: None)
        sink.reset(token)
        socket.incoming.put_nowait(json.dumps({"method": "Runtime.consoleAPICalled", "params": {
            "type": "warning", "args": [{"value": "Example warning"}],
        }}))
        await asyncio.sleep(0)
        await screen.close()
        self.assertEqual(messages, ["Console · warning · Example warning"])

    async def test_screencast_call_resolves_only_the_matching_response_id(self):
        socket = FakeCDPSocket()
        screen = Screencast(socket, lambda frame: None)
        socket.incoming.put_nowait(json.dumps({"id": 99, "result": {"ignored": True}}))
        request = asyncio.create_task(screen.call("Runtime.evaluate", {"expression": "1"}))
        while not socket.sent:
            await asyncio.sleep(0)
        request_id = socket.sent[0]["id"]
        socket.incoming.put_nowait(json.dumps({"id": request_id + 1, "result": {"wrong": True}}))
        socket.incoming.put_nowait(json.dumps({"id": request_id, "result": {"result": {"value": "copied"}}}))

        self.assertEqual(await asyncio.wait_for(request, 1), {"result": {"value": "copied"}})
        await screen.close()
        self.assertTrue(socket.closed)

    async def test_wait_for_login_polls_until_the_session_is_detected(self):
        events = []
        live = LiveChrome(events.append, lambda frame: None)
        platform = SimpleNamespace(
            key="linkedin", name="LinkedIn",
            is_logged_in=AsyncMock(side_effect=[False, False, True]),
        )
        with patch("linkedin_follower.live_chrome.LOGIN_CHECK_INTERVAL", 0.01):
            await asyncio.wait_for(live.wait_for_login(object(), object(), platform), 1)
        self.assertEqual(platform.is_logged_in.await_count, 3)
        self.assertEqual(events, [
            {"type": "login_required", "platform": "linkedin"},
            {"type": "login_closed"},
        ])

    def controlled(self, text):
        client = object()
        live = LiveChrome(lambda event: None, lambda event: None)
        screen = SimpleNamespace(
            call=AsyncMock(return_value={"result": {"value": text}}),
            send=AsyncMock(),
        )
        live.login = "linkedin"
        live.controller = client
        live.screen = screen
        return live, client, screen

    async def test_copy_evaluates_the_remote_selection_for_the_controller(self):
        live, client, screen = self.controlled("copied text")

        self.assertEqual(await live.copy(client, False), "copied text")
        method, params = screen.call.await_args.args
        self.assertEqual(method, "Runtime.evaluate")
        self.assertTrue(params["returnByValue"])
        self.assertIn("getSelection()", params["expression"])
        screen.send.assert_not_awaited()

    async def test_copy_requires_login_and_control(self):
        client = object()
        live = LiveChrome(lambda event: None, lambda event: None)
        screen = SimpleNamespace(call=AsyncMock(), send=AsyncMock())
        live.screen = screen

        self.assertIsNone(await live.copy(client, False))
        live.login = "linkedin"
        self.assertIsNone(await live.copy(client, False))
        live.controller = object()
        self.assertIsNone(await live.copy(client, False))
        screen.call.assert_not_awaited()
        screen.send.assert_not_awaited()

    async def test_cut_deletes_a_nonempty_selection_after_copying_it(self):
        live, client, screen = self.controlled("copied text")
        calls = []

        async def evaluate(*args):
            calls.append(("evaluate",))
            return {"result": {"value": "copied text"}}

        async def send(*args):
            calls.append(args)

        screen.call.side_effect = evaluate
        screen.send.side_effect = send

        self.assertEqual(await live.copy(client, True), "copied text")
        delete = {"key": "Delete", "code": "Delete", "windowsVirtualKeyCode": 46}
        self.assertEqual(calls, [
            ("evaluate",),
            ("Input.dispatchKeyEvent", {"type": "keyDown", **delete}),
            ("Input.dispatchKeyEvent", {"type": "keyUp", **delete}),
        ])

    async def test_cut_with_an_empty_selection_sends_no_delete_key(self):
        live, client, screen = self.controlled("")

        self.assertIsNone(await live.copy(client, True))
        screen.call.assert_awaited_once()
        screen.send.assert_not_awaited()


class TestRunManager(IsolatedAsyncioTestCase):
    async def test_chrome_startup_error_marks_run_failed_with_readable_log(self):
        directory = self.enterContext(TemporaryDirectory())
        manager = RunManager(Path(directory), AsyncMock(side_effect=BrowserStartupError("Chrome timed out twice.")))
        self.addAsyncCleanup(manager.close)
        options = RunOptions("linkedin", "Organization", ["Phone"], "Data Confidence")
        manager.start(manager.store.new("chrome", options, 1))
        with self.assertLogs("linkedin_follower.web_runs", "ERROR"):
            await manager.task
        self.assertEqual(manager.store.get("chrome")["state"], "failed")
        self.assertEqual(manager.store.events("chrome")[0]["message"], "Chrome timed out twice.")

    async def test_sqlite_errors_do_not_reserve_the_active_run_slot(self):
        async def finish(*args):
            return RunResult()

        directory = self.enterContext(TemporaryDirectory())
        manager = RunManager(Path(directory), finish)
        self.addAsyncCleanup(manager.close)
        options = RunOptions("linkedin", "Organization", ["Phone"], "Data Confidence")
        first = manager.store.new("first", options, 1)
        second = manager.store.new("second", options, 1)

        with patch.object(manager.store, "update", side_effect=sqlite3.OperationalError("database locked")):
            with self.assertRaises(sqlite3.OperationalError):
                manager.start(first)
        self.assertIsNone(manager.run_id)
        self.assertEqual(manager.store.get("first")["state"], "ready")

        manager.start(first)
        with patch.object(manager.store, "update", side_effect=sqlite3.OperationalError("database locked")):
            with self.assertLogs("linkedin_follower.web_runs", level="ERROR"):
                await manager.task
        self.assertIsNone(manager.run_id)

        manager.start(second)
        await manager.task
        self.assertEqual(manager.store.get("second")["state"], "finished")


class TestWeb(TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.client = self.enterContext(TestClient(create_app(
            self.directory, password="test-only", execute=self.fake_run,
        )))

    async def fake_run(self, path, options, stop, on_status, live):
        assert path.is_file()
        assert options.platform == "instagram"
        on_status(ProfileStatus(Person("Todd", "Data Ops"), "followed", TODD_URL, "instagram"))
        on_status(ProfileStatus(Person("Amber", "Data Ops"), "processing", platform="instagram"))
        await stop.wait()
        on_status(ProfileStatus(Person("Amber", "Data Ops"), "interrupted", platform="instagram"))
        return RunResult((TODD_URL,), "cancelled")

    def sign_in(self):
        return self.client.post("/login", data={"password": "test-only"}, follow_redirects=False)

    @staticmethod
    def workbook(org="Organization"):
        file = io.BytesIO()
        pd.DataFrame({org: ["Data Ops"], "Team": ["Todd, Amber"], "Phone": [123]}).to_excel(file, index=False)
        return file.getvalue()

    def upload(self):
        response = self.client.post("/api/runs?platform=instagram&organization_column=Company",
                                    content=self.workbook("Company"))
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["people"], 2)
        return response.json()["id"]

    def test_auth_requires_cookie_and_rejects_cross_origin(self):
        self.assertEqual(self.client.get("/api/runs").status_code, 401)
        self.assertEqual(self.client.post("/api/runs", content=b"worksheet").status_code, 401)
        self.assertEqual(self.client.post("/login", data={"password": "wrong"}).status_code, 401)
        response = self.sign_in()
        self.assertEqual(response.status_code, 303)
        self.assertIn(COOKIE, response.cookies)
        self.assertIn("HttpOnly", response.headers["Set-Cookie"])
        self.assertNotIn("test-only", response.headers["Set-Cookie"])
        run_id = self.upload()
        self.assertEqual(self.client.post(f"/api/runs/{run_id}/start", headers={
            "Origin": "http://unrelated.test",
        }).status_code, 403)
        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect(f"/ws/{run_id}", headers={"Origin": "http://unrelated.test"}):
                self.fail("Cross-origin socket was accepted.")
        with self.assertRaises(WebSocketDisconnect):
            with TestClient(self.client.app).websocket_connect(f"/ws/{run_id}", headers=ORIGIN):
                self.fail("Unauthenticated socket was accepted.")

    def test_workbook_validation_cleans_up_invalid_uploads(self):
        self.sign_in()
        self.assertEqual(self.client.post("/api/runs", content=b"not a workbook").status_code, 422)
        self.assertEqual(self.client.post("/api/runs", content=self.workbook("Company")).status_code, 422)
        self.assertEqual(list((self.directory / "web" / "uploads").iterdir()), [])
        self.upload()
        self.assertEqual(len(list((self.directory / "web" / "uploads").iterdir())), 1)

    def test_verbose_requires_opt_in_and_replays_only_the_selected_run(self):
        self.sign_in()
        run_id, other = self.upload(), self.upload()
        store = self.client.app.state.manager.store
        async def seed():
            for index in range(151):
                store.add_verbose(run_id, f"line {index}")
            store.add_verbose(other, "Not this run")
            return len(store.verbose(run_id))
        self.assertEqual(self.client.portal.call(seed), 150)
        with self.client.websocket_connect(f"/ws/{run_id}", headers=ORIGIN) as socket:
            self.assertEqual(socket.receive_json()["type"], "run")
            socket.send_json({"type": "verbose", "enabled": True})
            for index in range(1, 151):
                event = socket.receive_json()
                self.assertEqual((event["type"], event["message"]), ("verbose", f"line {index}"))

    def test_start_stop_events_export_and_history(self):
        self.sign_in()
        run_id = self.upload()
        second_id = self.upload()
        with self.client.websocket_connect(f"/ws/{run_id}", headers=ORIGIN) as socket:
            first = socket.receive_json()["run"]
            self.assertEqual((first["state"], first["active"]), ("ready", False))
            self.assertEqual(self.client.post(f"/api/runs/{run_id}/start").status_code, 202)
            self.assertEqual(self.client.post(f"/api/runs/{second_id}/start").status_code, 409)
            while (event := socket.receive_json())["type"] != "status":
                pass
            self.assertEqual(event["person"]["name"], "Todd")
            self.assertEqual(event["status"], "followed")
            while (event := socket.receive_json())["type"] != "run" or event["run"]["completed"] != 1:
                pass
            self.assertIs(event["run"]["active"], True)
            self.assertEqual(self.client.post(f"/api/runs/{run_id}/stop").status_code, 202)
            while (event := socket.receive_json())["type"] != "run" or event["run"]["state"] != "cancelled":
                pass
            self.assertEqual(event["run"]["completed"], 1)
        result = self.client.get(f"/api/runs/{run_id}/results.csv")
        self.assertIn(f"Todd,Data Ops,instagram,followed,{TODD_URL}", result.text)
        self.assertIn("Amber,Data Ops,instagram,interrupted,", result.text)
        with TestClient(create_app(self.directory, password="test-only", execute=self.fake_run)) as restarted:
            restarted.post("/login", data={"password": "test-only"})
            runs = restarted.get("/api/runs").json()
            self.assertIsNone(runs["active"])
            self.assertEqual({run["id"]: run["state"] for run in runs["runs"]},
                             {second_id: "ready", run_id: "cancelled"})

    def test_passwordless_serving_requires_explicit_loopback(self):
        with patch.dict("os.environ", {"HATZ_API_KEY": "fake"}, clear=True), patch(
            "linkedin_follower.web.uvicorn.run"
        ) as launch:
            with self.assertRaises(SystemExit):
                serve([])
            with self.assertRaises(SystemExit):
                serve(["--host", "0.0.0.0"])
            self.assertEqual(serve(["--host", "127.0.0.1"]), 0)
            self.assertEqual(launch.call_args.kwargs["host"], "127.0.0.1")

    def proxy_client(self, args=(), **env):
        config = {"WEB_PASSWORD": "test-only", "HATZ_API_KEY": "fake", **env}
        with patch.dict("os.environ", config, clear=True), patch("linkedin_follower.web.uvicorn.run") as launch:
            self.assertEqual(serve(["--state-dir", str(self.directory), *args]), 0)
        app = uvicorn.Config(*launch.call_args.args, **launch.call_args.kwargs)
        app.load()
        return TestClient(app.loaded_app, base_url="http://dashboard.test", client=("172.21.0.1", 12345))

    def test_trusted_proxy_enables_https_login_and_websocket(self):
        headers = {"Origin": "https://dashboard.test", "X-Forwarded-Proto": "https"}
        with self.proxy_client(WEB_TRUSTED_PROXIES="127.0.0.1,172.21.0.0/16") as client:
            response = client.post("/login", data={"password": "test-only"}, headers=headers, follow_redirects=False)
            self.assertEqual(response.status_code, 303)
            self.assertIn("; Secure", response.headers["Set-Cookie"])

            # The proxy's upstream hop is cleartext; the browser sends its Secure cookie to the HTTPS proxy.
            headers["Cookie"] = f"{COOKIE}={response.cookies[COOKIE]}"
            ready = client.post("/api/runs", content=self.workbook(), headers=headers)
            self.assertEqual(ready.status_code, 201)
            run_id = ready.json()["id"]
            with client.websocket_connect(f"ws://dashboard.test/ws/{run_id}", headers=headers) as socket:
                self.assertEqual(socket.receive_json()["run"]["state"], "ready")

    def test_untrusted_proxy_headers_are_ignored(self):
        headers = {"Origin": "https://dashboard.test", "X-Forwarded-Proto": "https"}
        for args, env in (
            ([], {}),
            ([], {"WEB_TRUSTED_PROXIES": ""}),
            (["--trusted-proxies", "127.0.0.1"], {"WEB_TRUSTED_PROXIES": "*"}),
        ):
            with self.subTest(args=args, env=env), self.proxy_client(args, **env) as client:
                self.assertEqual(client.post("/login", data={"password": "test-only"}, headers=headers).status_code, 403)
                response = client.post("/login", data={"password": "test-only"},
                                       headers={**headers, "Origin": "http://dashboard.test"}, follow_redirects=False)
                self.assertEqual(response.status_code, 303)
                self.assertNotIn("; Secure", response.headers["Set-Cookie"])

    def test_discovery_auth_precedes_json_parsing_and_limits_body(self):
        headers = {"Content-Type": "application/json"}
        self.assertEqual(self.client.post("/api/discover", content=b"{", headers=headers).status_code, 401)
        self.sign_in()
        self.assertEqual(self.client.post("/api/discover", content=b"{", headers=headers).status_code, 422)
        chunks = (b'{"company":"Acme","roles":["recruiter"]}', b" " * MAX_DISCOVERY_BODY)
        response = self.client.post("/api/discover", content=iter(chunks), headers=headers)
        self.assertEqual(response.status_code, 413)

    def test_account_discovery_accepts_escaped_unicode_at_the_people_limit(self):
        discover_accounts = AsyncMock(return_value=[])
        people = [{
            "name": "😀" * 150,
            "organization": "😀" * 150,
            "info": "😀" * 500,
        } for _ in range(20)]
        payload = json.dumps({"people": people}).encode()
        self.assertLess(len(payload), MAX_DISCOVERY_BODY)
        with TestClient(create_app(self.directory, password="test-only", execute=self.fake_run,
                                   discover_accounts=discover_accounts)) as client:
            client.post("/login", data={"password": "test-only"})
            response = client.post("/api/discovery-jobs", content=payload,
                                   headers={"Content-Type": "application/json"})
            self.assertEqual(response.status_code, 202)
            route = f"/api/discovery-jobs/{response.json()['id']}"
            self.assertEqual(self.wait_for_discovery(client, route, lambda job: job["state"] != "searching")["state"], "empty")

    def test_company_discovery_previews_and_starts_saved_matches(self):
        matches = [
            DiscoveredProfile("Todd", "Acme", "Recruiter", "https://www.linkedin.com/in/todd/"),
            DiscoveredProfile("Amber", "Acme", "Talent Partner", "https://www.linkedin.com/in/amber/"),
        ]
        discover = AsyncMock(return_value=matches)

        async def execute(path, options, stop, on_status, live, *, discovered):
            self.assertFalse(path.exists())
            self.assertEqual(options.platform, "linkedin")
            for profile in discovered:
                on_status(ProfileStatus(Person(profile.name, profile.organization), "sent_request",
                                        profile.url, "linkedin"))
            return RunResult(tuple(profile.url for profile in discovered))

        runner = AsyncMock(side_effect=execute)
        fields = {"company": "Acme", "roles": ["recruiter", "talent partner"], "location": "Toronto", "limit": 2}
        with TestClient(create_app(self.directory, password="test-only", execute=runner, discover=discover)) as client:
            self.assertEqual(client.post("/api/discover", json=fields).status_code, 401)
            client.post("/login", data={"password": "test-only"})
            self.assertEqual(client.post("/api/discover", json={**fields, "roles": []}).status_code, 422)
            response = client.post("/api/discover", json=fields)
            self.assertEqual(response.status_code, 201)
            self.assertEqual(response.json()["people"], 2)
            run_id = response.json()["id"]
            discover.assert_awaited_once_with(CompanySearch("Acme", ("recruiter", "talent partner"), "Toronto", 2))
            runner.assert_not_awaited()
        with TestClient(create_app(self.directory, password="test-only", execute=runner, discover=discover)) as client:
            client.post("/login", data={"password": "test-only"})
            with client.websocket_connect(f"/ws/{run_id}", headers=ORIGIN) as socket:
                self.assertEqual([socket.receive_json()["profile"]["name"] for _ in matches], ["Todd", "Amber"])
                self.assertEqual(socket.receive_json()["run"]["state"], "ready")
                self.assertEqual(client.post(f"/api/runs/{run_id}/start").status_code, 202)
                while (event := socket.receive_json())["type"] != "run" or event["run"]["state"] != "finished":
                    pass
                self.assertEqual(event["run"]["completed"], 2)
            self.assertIn(matches[1].url, client.get(f"/api/runs/{run_id}/results.csv").text)
        runner.assert_awaited_once()
        self.assertEqual(runner.call_args.kwargs["discovered"], matches)
        discover.assert_awaited_once()

    def test_company_discovery_reports_hatz_api_failure(self):
        self.sign_in()
        with patch.dict("os.environ", {"HATZ_API_KEY": "test"}), patch(
            "linkedin_follower.web_runs.SearchScraper.iter_profile_batches",
            return_value=[[{"href": "https://www.linkedin.com/in/todd/"}]],
        ), patch("linkedin_follower.hatz.rq.post") as post:
            post.return_value.raise_for_status.side_effect = HTTPError("401 Unauthorized")
            response = self.client.post("/api/discover", json={"company": "Acme", "roles": ["recruiter"]})

        self.assertEqual(response.status_code, 502)
        self.assertIn("Hatz", response.json()["detail"])
        self.assertEqual(self.client.get("/api/runs").json()["runs"], [])

    def test_find_all_limit_is_optional_and_saved_with_the_run(self):
        profile = DiscoveredProfile("Todd", "Acme", "Recruiter", TODD_URL)
        discover = AsyncMock(return_value=[profile])
        with TestClient(create_app(self.directory, password="test-only", execute=self.fake_run, discover=discover)) as client:
            client.post("/login", data={"password": "test-only"})
            self.assertIn('<input name="find_all" type="checkbox"> Find all', client.get("/").text)
            fields = {"company": "Acme", "roles": ["Recruiter"]}
            self.assertEqual(client.post("/api/discover", json={**fields, "limit": 0}).status_code, 422)
            response = client.post("/api/discover", json={**fields, "limit": None})
            self.assertEqual(response.status_code, 201)
            self.assertIsNone(response.json()["options"]["company_search"]["limit"])
            discover.assert_awaited_once_with(CompanySearch("Acme", ("Recruiter",), limit=None))

    def test_all_platform_choices_and_discovery_csv(self):
        profile = DiscoveredProfile("Todd", "Acme", "Recruiter", TODD_URL, "instagram")
        discover = AsyncMock(return_value=[profile])
        with TestClient(create_app(self.directory, password="test-only", execute=self.fake_run, discover=discover)) as client:
            client.post("/login", data={"password": "test-only"})
            page = client.get("/").text
            self.assertEqual(page.count('<option value="all" selected>All</option>'), 1)
            self.assertEqual(page.count('<option value="all">All</option>'), 2)
            self.assertEqual(page.count('<option value="linkedin" selected>LinkedIn</option>'), 2)
            self.assertEqual(page.count('<option value="instagram">Instagram</option>'), 3)
            self.assertEqual(page.count('<option value="twitter">Twitter</option>'), 3)
            self.assertEqual(page.count('<option value="facebook">Facebook</option>'), 3)
            self.assertIn('<form id="account-search" hidden novalidate>', page)
            self.assertIn('aria-describedby="account-people-help"', page)
            upload = client.post("/api/runs?platform=all", content=self.workbook())
            self.assertEqual(upload.status_code, 201)
            self.assertEqual(upload.json()["options"]["platform"], "all")
            fields = {"company": "Acme", "roles": ["Recruiter"], "platform": "all"}
            self.assertEqual(client.post("/api/discover", json={**fields, "platform": "bad"}).status_code, 422)
            response = client.post("/api/discover", json=fields)
            self.assertEqual(response.status_code, 201)
            run = response.json()
            self.assertEqual(run["options"]["platform"], "all")
            discover.assert_awaited_once_with(CompanySearch("Acme", ("Recruiter",), platform="all"))
            csv_text = client.get(f"/api/runs/{run['id']}/results.csv").text
            self.assertEqual(list(csv.DictReader(io.StringIO(csv_text))), [
                {"name": "Todd", "organization": "Acme", "platform": "instagram",
                 "status": "matched", "url": TODD_URL},
            ])
            job_response = client.post("/api/discovery-jobs", json=fields)
            self.assertEqual(job_response.status_code, 202)
            route = f"/api/discovery-jobs/{job_response.json()['id']}"
            job = self.wait_for_discovery(client, route, lambda job: job["state"] != "searching")
            self.assertEqual(job["state"], "ready")
            self.assertEqual(job["platform"], "all")
            self.assertEqual(job["profiles"][0]["platform"], "instagram")

    def test_account_search_job_saves_grouped_matches_and_starts_saved_run(self):
        matches = [
            DiscoveredProfile("Todd", "Acme", "", "https://www.linkedin.com/in/todd/",
                              "linkedin", "account:0", info="recruiter"),
            DiscoveredProfile("Todd", "Acme", "", TODD_URL, "instagram", "account:0", info="recruiter"),
            DiscoveredProfile("Amber", "", "", "https://x.com/amber/", "twitter", "account:1"),
        ]
        discover_accounts = AsyncMock(return_value=matches)

        async def execute(path, options, stop, on_status, live, *, discovered):
            self.assertFalse(path.exists())
            self.assertIsNotNone(options.account_search)
            for profile in discovered:
                on_status(ProfileStatus(Person(profile.name, profile.organization), "sent_request",
                                        profile.url, profile.platform))
            return RunResult(tuple(profile.url for profile in discovered))

        runner = AsyncMock(side_effect=execute)
        fields = {
            "people": [
                {"name": "Todd", "organization": "Acme", "info": "recruiter"},
                {"name": "Amber"},
            ],
            "platform": "all",
        }
        with TestClient(create_app(self.directory, password="test-only", execute=runner,
                                   discover_accounts=discover_accounts)) as client:
            self.assertEqual(client.post("/api/discovery-jobs", json=fields).status_code, 401)
            client.post("/login", data={"password": "test-only"})
            for invalid in (
                {"people": []},
                {"people": [{"organization": "Acme"}]},
                {"people": [{"name": "Todd"}], "platform": "bad"},
            ):
                self.assertEqual(client.post("/api/discovery-jobs", json=invalid).status_code, 422)
            response = client.post("/api/discovery-jobs", json=fields)
            self.assertEqual(response.status_code, 202)
            self.assertEqual(response.json()["kind"], "accounts")
            route = f"/api/discovery-jobs/{response.json()['id']}"
            job = self.wait_for_discovery(client, route, lambda item: item["state"] == "ready")
            query = discover_accounts.await_args.args[0]
            self.assertEqual(query, AccountSearch(
                (AccountPerson("Todd", "Acme", "recruiter"), AccountPerson("Amber")), "all",
            ))
            self.assertEqual(len(job["profiles"]), 3)
            run = job["run"]
            self.assertEqual(run["people"], 2)
            self.assertEqual(run["options"]["platform"], "all")
            self.assertIsNone(run["options"]["company_search"])
            self.assertEqual(run["options"]["account_search"]["people"][0]["organization"], "Acme")
            sheet = client.get(f"/api/runs/{run['id']}/results.xlsx")
            self.assertEqual(sheet.status_code, 200)
            rows = list(load_workbook(io.BytesIO(sheet.content)).active.values)
            self.assertEqual(rows[0], ("Name", "Organization", "Info", "Platform", "URL", "Status"))
            self.assertEqual(rows[1][:3], ("Todd", "Acme", "recruiter"))

            with client.websocket_connect(f"/ws/{run['id']}", headers=ORIGIN) as socket:
                self.assertEqual(client.post(f"/api/runs/{run['id']}/start").status_code, 202)
                while (event := socket.receive_json())["type"] != "run" or event["run"]["state"] != "finished":
                    pass
                self.assertEqual(event["run"]["completed"], 3)
            csv_text = client.get(f"/api/runs/{run['id']}/results.csv").text
            self.assertIn(f"Todd,Acme,instagram,sent_request,{TODD_URL}", csv_text)
            self.assertIn("Amber,,twitter,sent_request,https://x.com/amber/", csv_text)
        self.assertEqual(runner.call_args.kwargs["discovered"], matches)

    def test_account_search_job_reports_hatz_failure(self):
        discover_accounts = AsyncMock(side_effect=HatzProfileMatchError(
            "Account search incomplete: Hatz could not verify some candidates. Try again."
        ))
        with TestClient(create_app(self.directory, password="test-only", execute=self.fake_run,
                                   discover_accounts=discover_accounts)) as client:
            client.post("/login", data={"password": "test-only"})
            response = client.post("/api/discovery-jobs", json={"people": [{"name": "Todd"}]})
            self.assertEqual(response.status_code, 202)
            route = f"/api/discovery-jobs/{response.json()['id']}"
            job = self.wait_for_discovery(client, route, lambda item: item["state"] != "searching")
            self.assertEqual(job["state"], "failed")
            self.assertEqual(job["error"], "Account search incomplete: Hatz could not verify some candidates. Try again.")
            self.assertEqual(client.get("/api/runs").json()["runs"], [])

    def test_discovery_receipt_counts_linked_profiles_once_and_keeps_distinct_namesakes(self):
        first = DiscoveredProfile("Todd", "Acme", "Recruiter", "https://www.linkedin.com/in/todd/")
        linked = DiscoveredProfile("Todd", "Acme", "Recruiter", TODD_URL, "instagram", first.person_key)
        namesake = DiscoveredProfile("Todd", "Acme", "Recruiter", "https://www.linkedin.com/in/other-todd/")
        discover = AsyncMock(return_value=[first, linked, namesake])
        with TestClient(create_app(self.directory, password="test-only", execute=self.fake_run, discover=discover)) as client:
            client.post("/login", data={"password": "test-only"})
            response = client.post("/api/discover", json={"company": "Acme", "roles": ["Recruiter"], "platform": "all"})
            self.assertEqual(response.status_code, 201)
            self.assertEqual(response.json()["people"], 2)
            csv_text = client.get(f"/api/runs/{response.json()['id']}/results.csv").text
            self.assertEqual(len(list(csv.DictReader(io.StringIO(csv_text)))), 3)

    def test_transient_hatz_outage_is_an_error_in_both_discovery_endpoints(self):
        self.sign_in()
        fields = {"company": "Acme", "roles": ["recruiter"]}
        with patch.dict("os.environ", {"HATZ_API_KEY": "test"}), patch(
            "linkedin_follower.web_runs.SearchScraper.iter_profile_batches",
            return_value=[[{"href": "https://www.linkedin.com/in/todd/"}]],
        ), patch("linkedin_follower.hatz.rq.post", side_effect=ReadTimeout()):
            response = self.client.post("/api/discover", json=fields)
            self.assertEqual(response.status_code, 502)
            self.assertIn("People search incomplete: Hatz", response.json()["detail"])
            response = self.client.post("/api/discovery-jobs", json=fields)
            self.assertEqual(response.status_code, 202)
            route = f"/api/discovery-jobs/{response.json()['id']}"
            job = self.wait_for_discovery(self.client, route, lambda job: job["state"] != "searching")
            self.assertEqual(job["state"], "failed")
            self.assertEqual(job["error"], "People search incomplete: Hatz could not verify some candidates. Try again.")
        self.assertEqual(self.client.get("/api/runs").json()["runs"], [])

    def test_people_search_job_streams_progress_then_cancels_without_creating_a_run(self):
        match = DiscoveredProfile("Todd", "Acme", "Recruiter", "https://www.linkedin.com/in/todd/")

        async def discover(query, *, stop_check, progress):
            progress(2, [match])
            while not stop_check():
                await asyncio.sleep(0.01)
            return [match]

        with TestClient(create_app(self.directory, password="test-only", execute=self.fake_run, discover=discover)) as client:
            client.post("/login", data={"password": "test-only"})
            response = client.post("/api/discovery-jobs", json={"company": "Acme", "roles": ["recruiter"]})
            self.assertEqual(response.status_code, 202)
            route = f"/api/discovery-jobs/{response.json()['id']}"
            try:
                job = self.wait_for_discovery(client, route, lambda job: job["searched"] == 2)
                self.assertEqual(job["state"], "searching")
                self.assertEqual(job["profiles"][0]["name"], "Todd")
            finally:
                self.assertEqual(client.post(f"{route}/cancel").json()["state"], "cancelled")
            self.assertEqual(client.get("/api/runs").json()["runs"], [])

    def wait_for_discovery(self, client, route, done):
        deadline = monotonic() + 1
        while monotonic() < deadline:
            job = client.get(route).json()
            if done(job):
                return job
            sleep(0.01)
        self.fail(f"People search job did not reach expected state: {job}")

    def test_people_search_exposes_progress_logs_and_replays_them_on_the_saved_run(self):
        match = DiscoveredProfile("Todd", "Acme", "Recruiter", "https://www.linkedin.com/in/todd/")

        def work(progress):
            progress_log("Searching Brave API…")
            debug("Brave API · request details")
            progress(3, [match], 2)
            return [match]

        async def discover(query, *, stop_check, progress):
            return await asyncio.to_thread(work, progress)

        with TestClient(create_app(self.directory, password="test-only", execute=self.fake_run, discover=discover)) as client:
            client.post("/login", data={"password": "test-only"})
            response = client.post("/api/discovery-jobs", json={"company": "Acme", "roles": ["recruiter"]})
            route = f"/api/discovery-jobs/{response.json()['id']}"
            job = self.wait_for_discovery(client, route, lambda job: job["state"] == "ready")
            self.assertEqual((job["searched"], job["rejected"], len(job["profiles"])), (3, 2, 1))
            self.assertEqual([(line["message"], line["verbose"]) for line in job["log"]], [
                ("Searching Brave API…", False), ("Brave API · request details", True),
            ])
            with client.websocket_connect(f"/ws/{job['run']['id']}", headers=ORIGIN) as socket:
                regular = [socket.receive_json(), socket.receive_json(), socket.receive_json()]
                self.assertEqual([event["type"] for event in regular], ["discovered", "log", "run"])
                self.assertEqual(regular[1]["message"], "Searching Brave API…")
                socket.send_json({"type": "verbose", "enabled": True})
                self.assertEqual(socket.receive_json()["message"], "Brave API · request details")

    def test_people_search_job_saves_a_ready_run_or_reports_empty_and_error(self):
        match = DiscoveredProfile("Todd", "Acme", "Recruiter", "https://www.linkedin.com/in/todd/")
        for result, expected in (([match], "ready"), ([], "empty"), (ValueError("internal data"), "failed")):
            with self.subTest(expected=expected):
                discover = AsyncMock(return_value=result) if isinstance(result, list) else AsyncMock(side_effect=result)
                with TestClient(create_app(self.directory, password="test-only", execute=self.fake_run, discover=discover)) as client:
                    client.post("/login", data={"password": "test-only"})
                    response = client.post("/api/discovery-jobs", json={"company": "Acme", "roles": ["recruiter"]})
                    route = f"/api/discovery-jobs/{response.json()['id']}"
                    job = self.wait_for_discovery(client, route, lambda job: job["state"] != "searching")
                    self.assertEqual(job["state"], expected)
                    if expected == "ready":
                        self.assertEqual(job["run"]["state"], "ready")
                        self.assertEqual(job["run"]["people"], 1)
                        self.assertEqual(client.get("/api/runs").json()["runs"][0]["id"], job["run"]["id"])
                    else:
                        self.assertIsNone(job["run"])
                        if expected == "failed":
                            self.assertEqual(job["error"], "People search failed. Try again.")

    def test_ready_discovery_exports_a_reusable_excel_sheet_without_starting(self):
        profile = DiscoveredProfile("=1+1", "Acme", "Recruiter", TODD_URL, "instagram")
        execute = AsyncMock()
        with TestClient(create_app(self.directory, password="test-only", execute=execute,
                                   discover=AsyncMock(return_value=[profile]))) as client:
            client.post("/login", data={"password": "test-only"})
            ready = client.post("/api/discover", json={"company": "Acme", "roles": ["Recruiter"], "platform": "all"})
            self.assertEqual(ready.status_code, 201)
            run_id = ready.json()["id"]
            sheet = client.get(f"/api/runs/{run_id}/results.xlsx")
            self.assertEqual(sheet.status_code, 200)
            self.assertEqual(sheet.headers["content-type"],
                             "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            self.assertEqual(sheet.headers["content-disposition"], f'attachment; filename="results-{run_id}.xlsx"')
            workbook = load_workbook(io.BytesIO(sheet.content))
            self.assertEqual(workbook.active.title, "Results")
            self.assertEqual(list(workbook.active.values), [
                ("Name", "Organization", "Role", "Platform", "URL", "Status"),
                (profile.name, profile.organization, profile.role, profile.platform, profile.url, "matched"),
            ])
            self.assertEqual(workbook.active["A2"].data_type, "s")
            reupload = client.post("/api/runs?platform=all", content=sheet.content)
            self.assertEqual(reupload.status_code, 201)
            self.assertEqual(reupload.json()["people"], 1)
            customized = client.post("/api/runs", params={
                "platform": "all", "organization_column": "Company",
                "skip_columns": "URL", "stop_column": "Organization",
            }, content=sheet.content)
            self.assertEqual(customized.status_code, 201, customized.text)
            self.assertEqual(customized.json()["people"], 1)
            execute.assert_not_awaited()

    def test_stopped_company_run_exports_processed_and_unqueued_matches(self):
        todd = DiscoveredProfile("Todd", "Acme", "Recruiter", "https://www.linkedin.com/in/todd/")
        amber = DiscoveredProfile("Amber", "Acme", "Recruiter", "https://www.linkedin.com/in/amber/")

        async def execute(path, options, stop, on_status, live, *, discovered):
            profile = discovered[0]
            on_status(ProfileStatus(Person(profile.name, profile.organization), "sent_request",
                                    profile.url, "linkedin"))
            await stop.wait()
            return RunResult((profile.url,), "cancelled")

        discover = AsyncMock(return_value=[todd, amber])
        with TestClient(create_app(self.directory, password="test-only", execute=execute, discover=discover)) as client:
            client.post("/login", data={"password": "test-only"})
            run_id = client.post("/api/discover", json={"company": "Acme", "roles": ["recruiter"]}).json()["id"]
            with client.websocket_connect(f"/ws/{run_id}", headers=ORIGIN) as socket:
                self.assertEqual(client.post(f"/api/runs/{run_id}/start").status_code, 202)
                while (event := socket.receive_json())["type"] != "status":
                    pass
                self.assertEqual(client.post(f"/api/runs/{run_id}/stop").status_code, 202)
                while (event := socket.receive_json())["type"] != "run" or event["run"]["state"] != "cancelled":
                    pass
            response = client.get(f"/api/runs/{run_id}/results.csv")
            self.assertEqual(response.status_code, 200)
            rows = list(csv.DictReader(io.StringIO(response.text)))
            self.assertEqual([(row["name"], row["status"], row["url"]) for row in rows], [
                ("Todd", "sent_request", todd.url), ("Amber", "matched", amber.url),
            ])
            response = client.get(f"/api/runs/{run_id}/results.xlsx")
            self.assertEqual(response.status_code, 200)
            sheet = load_workbook(io.BytesIO(response.content)).active
            self.assertEqual(list(sheet.values)[1:], [
                ("Todd", "Acme", "Recruiter", "linkedin", todd.url, "sent_request"),
                ("Amber", "Acme", "Recruiter", "linkedin", amber.url, "matched"),
            ])
