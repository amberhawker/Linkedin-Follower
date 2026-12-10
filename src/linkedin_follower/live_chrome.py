import asyncio
import json
from contextlib import suppress
from itertools import count
from urllib.parse import urlsplit, urlunsplit

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from linkedin_follower.run_debug import debug
from linkedin_follower.setup import LoginRequiredError

LOGIN_CHECK_INTERVAL = 1


class Screencast:
    def __init__(self, socket, frame):
        self.socket = socket
        self.frame = frame
        self.ids = count(1)
        self.pending = {}
        self.reader = asyncio.create_task(self.read())

    async def send(self, method, params=None):
        await self.socket.send(json.dumps({"id": next(self.ids), "method": method, "params": params or {}}))

    async def call(self, method, params=None, timeout=2):
        request_id = next(self.ids)
        response = asyncio.get_running_loop().create_future()
        self.pending[request_id] = response
        try:
            await self.socket.send(json.dumps({"id": request_id, "method": method, "params": params or {}}))
            event = await asyncio.wait_for(response, timeout)
        except (TimeoutError, ConnectionClosed, OSError):
            return None
        finally:
            self.pending.pop(request_id, None)
        return event.get("result") if "error" not in event else None

    async def read(self):
        try:
            async for message in self.socket:
                event = json.loads(message)
                if "id" in event:
                    if response := self.pending.get(event["id"]):
                        if not response.done():
                            response.set_result(event)
                    continue
                if event.get("method") == "Page.screencastFrame":
                    params = event["params"]
                    meta = params["metadata"]
                    await self.send("Page.screencastFrameAck", {"sessionId": params["sessionId"]})
                    self.frame({
                        "type": "frame", "jpeg": params["data"],
                        "width": meta["deviceWidth"], "height": meta["deviceHeight"],
                    })
                elif event.get("method") == "Runtime.consoleAPICalled":
                    params = event["params"]
                    text = " ".join(str(arg.get("value", arg.get("description", "")))[:300]
                                    for arg in params.get("args", ())[:8])
                    debug("Console · %s · %s", params["type"], text)
                elif event.get("method") == "Runtime.exceptionThrown":
                    details = event["params"]["exceptionDetails"]
                    debug("Console · error · %s", details.get("exception", {}).get("description") or details["text"])
        except ConnectionClosed:
            pass
        finally:
            for response in self.pending.values():
                if not response.done():
                    response.set_result({"error": "closed"})
            self.pending.clear()

    async def close(self):
        self.reader.cancel()
        await asyncio.gather(self.reader, return_exceptions=True)
        await self.socket.close()


class LiveChrome:
    def __init__(self, publish, frame):
        self.publish = publish
        self.frame = frame
        self.screen = None
        self.target = None
        self.login = None
        self.recheck = asyncio.Event()
        self.controller = None

    async def show(self, browser, page):
        target = (browser, page.page_id)
        if self.target == target and self.screen is not None and not self.screen.reader.done():
            return
        await self.close()
        # Stagehand 4.1.0 exposes the page target ID but not the local CDP URL publicly.
        cdp = urlsplit(browser._attachment.cdp_client.web_socket_debugger_url)
        if cdp.scheme != "ws" or cdp.hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise RuntimeError("Chrome screencast requires a loopback CDP endpoint.")
        endpoint = urlunsplit((cdp.scheme, cdp.netloc, f"/devtools/page/{page.page_id}", "", ""))
        self.screen = Screencast(await connect(endpoint, proxy=None, close_timeout=1), self.frame)
        self.target = target
        await self.screen.send("Runtime.enable")
        await self.screen.send("Page.bringToFront")
        await self.screen.send("Page.startScreencast", {"format": "jpeg", "quality": 70, "maxWidth": 1200, "maxHeight": 800})

    async def wait_for_login(self, page, context, platform):
        self.recheck.clear()
        self.login = platform.key
        self.publish({"type": "login_required", "platform": platform.key})
        try:
            async with asyncio.timeout(300):
                while True:
                    self.recheck.clear()
                    if await platform.is_logged_in(page, context):
                        return
                    try:
                        await asyncio.wait_for(self.recheck.wait(), LOGIN_CHECK_INTERVAL)
                    except TimeoutError:
                        pass
        except TimeoutError as exc:
            raise LoginRequiredError(f"Timed out waiting for {platform.name} login.") from exc
        finally:
            self.login = self.controller = None
            self.publish({"type": "login_closed"})

    def control(self, client, enabled):
        if not enabled and self.controller is client:
            self.controller = None
        elif enabled and self.login and self.controller is None:
            self.controller = client
        return self.controller is client

    async def input(self, client, method, params):
        if self.login and self.controller is client and self.screen is not None:
            with suppress(ConnectionClosed):
                await self.screen.send(method, params)

    async def copy(self, client, cut: bool) -> str | None:
        if not (self.login and self.controller is client and self.screen is not None):
            return None
        expression = ("(() => { const e = document.activeElement; "
                      "if (e && typeof e.selectionStart === 'number') { "
                      "if ((e.type || '').toLowerCase() === 'password') return ''; "
                      "return e.value.slice(e.selectionStart, e.selectionEnd); } "
                      "return String(getSelection()); })()")
        with suppress(ConnectionClosed):
            result = await self.screen.call(
                "Runtime.evaluate", {"expression": expression, "returnByValue": True},
            )
            if not isinstance(result, dict):
                return None
            value = result.get("result", {}).get("value")
            if not isinstance(value, str) or not value:
                return None
            text = value[:10000]
            if cut:
                delete = {"key": "Delete", "code": "Delete", "windowsVirtualKeyCode": 46}
                await self.screen.send("Input.dispatchKeyEvent", {"type": "keyDown", **delete})
                await self.screen.send("Input.dispatchKeyEvent", {"type": "keyUp", **delete})
            return text
        return None

    async def close(self):
        if self.screen is not None:
            await self.screen.close()
            self.screen = None
        self.target = None
        self.frame({"type": "frame_clear"})
