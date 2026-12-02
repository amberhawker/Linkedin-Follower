import asyncio
import json
from contextlib import suppress
from itertools import count
from urllib.parse import urlsplit, urlunsplit

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from linkedin_follower.setup import LoginRequiredError


class Screencast:
    def __init__(self, socket, frame):
        self.socket = socket
        self.frame = frame
        self.ids = count(1)
        self.reader = asyncio.create_task(self.read())

    async def send(self, method, params=None):
        await self.socket.send(json.dumps({"id": next(self.ids), "method": method, "params": params or {}}))

    async def read(self):
        try:
            async for message in self.socket:
                event = json.loads(message)
                if event.get("method") == "Page.screencastFrame":
                    params = event["params"]
                    meta = params["metadata"]
                    await self.send("Page.screencastFrameAck", {"sessionId": params["sessionId"]})
                    self.frame({
                        "type": "frame", "jpeg": params["data"],
                        "width": meta["deviceWidth"], "height": meta["deviceHeight"],
                    })
        except ConnectionClosed:
            pass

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
        await self.screen.send("Page.bringToFront")
        await self.screen.send("Page.startScreencast", {"format": "jpeg", "quality": 70, "maxWidth": 1200, "maxHeight": 800})

    async def wait_for_login(self, page, context, platform):
        self.recheck.clear()
        self.login = platform.key
        self.publish({"type": "login_required", "platform": platform.key})
        try:
            async with asyncio.timeout(300):
                while True:
                    await self.recheck.wait()
                    self.recheck.clear()
                    if await platform.is_logged_in(page, context):
                        return
                    self.publish({"type": "login_required", "platform": platform.key})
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

    async def close(self):
        if self.screen is not None:
            await self.screen.close()
            self.screen = None
        self.target = None
        self.frame({"type": "frame_clear"})
