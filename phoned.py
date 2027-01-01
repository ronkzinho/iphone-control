"""Control a real iPhone from a computer, in the background (pymobiledevice3, no admin, no jailbreak).

Keeps one connection to the phone open and listens on 127.0.0.1:8777. All commands are HTTP GET:
  /ping                                 is it alive
  /shot?out=ABSOLUTE_PATH.png           save a screenshot; the reply includes its size in pixels
  /tap?x=&y=                            tap at screenshot pixel coordinates
  /drag?x1=&y1=&x2=&y2=[&d=0.3]         swipe; d = seconds. Same start and end with d=0.9 = long press
  /home                                 Home button
  /type?text=                           type ASCII (%0A = Return, %08 = backspace)
  /launch?bundle=ID[&kill=1]            open an app; kill=1 restarts it
  /open?bundle=ID&url=URL               open a URL or app link in that app
  /apps[?q=TEXT]                        list installed apps and their bundle IDs
  /quit                                 stop (also gives the phone its on-screen keyboard back)

Settings (environment variables, all optional):
  PHONE_MODE  wifi (default, finds the phone on the local network) or usb
  PHONE_HOST  the phone's address, e.g. its Tailscale IP, when it can't be found automatically
  PHONE_PORT  the phone's pairing port; without it 49152 is tried, then the ports above it are scanned
  PHONE_UDID  needed only when more than one phone is paired with this computer
"""
import asyncio
import os
import plistlib
import struct
import sys
import time
import traceback
from urllib.parse import parse_qs, urlparse

from pymobiledevice3.cli.developer.core_device import (
    ASCII_TO_HID, KEY_LEFT_SHIFT, _do_drag, _do_tap, _touch_service_id)
from pymobiledevice3.pair_records import iter_remote_paired_identifiers
from pymobiledevice3.remote.core_device.app_service import AppServiceService
from pymobiledevice3.remote.core_device.hid_service import IndigoHIDService, touch_session
from pymobiledevice3.remote.core_device.screen_capture_service import ScreenCaptureService
from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel

LISTEN_PORT = 8777
MODE = os.environ.get("PHONE_MODE", "wifi")
HOST = os.environ.get("PHONE_HOST")
PORT = os.environ.get("PHONE_PORT")


class BadRequest(Exception):
    pass


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def paired_udid():
    if os.environ.get("PHONE_UDID"):
        return os.environ["PHONE_UDID"]
    found = list(iter_remote_paired_identifiers())
    if len(found) == 1:
        return found[0]
    if not found:
        sys.exit("No paired iPhone. Connect it by USB and run: pymobiledevice3 lockdown remotepairing --pair")
    sys.exit("Several paired devices; set PHONE_UDID to one of: " + ", ".join(found))


async def open_ports(host):
    """Yield the phone's open ports, the usual one first. The port can move after a while."""
    limit = asyncio.Semaphore(400)

    async def probe(port):
        async with limit:
            try:
                _, w = await asyncio.wait_for(asyncio.open_connection(host, port), 1.5)
                w.close()
                return port
            except (OSError, asyncio.TimeoutError):
                return None

    if await probe(49152):
        yield 49152
    log("looking for the pairing port, this can take a minute")
    for p in await asyncio.gather(*(probe(p) for p in range(49153, 65536))):
        if p:
            yield p


class Phone:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.tunnel = None
        self.touch = None
        self.cap = None
        self.size = None
        self.port = int(PORT) if PORT else None

    async def _open_tunnel(self, **kw):
        t = UserspaceRsdTunnel(**kw)
        await asyncio.wait_for(t.aopen(), 30)
        return t

    async def _find_tunnel(self):
        if MODE == "usb":
            return await self._open_tunnel(serial=os.environ.get("PHONE_UDID"))
        udid = paired_udid()
        if not HOST:
            return await self._open_tunnel(serial=udid, remotepairing=True)
        if self.port:
            return await self._open_tunnel(serial=udid, remotepairing_address=(HOST, self.port))
        async for port in open_ports(HOST):
            try:
                t = await self._open_tunnel(serial=udid, remotepairing_address=(HOST, port))
            except Exception as e:
                log(f"port {port}: {e!r}")
                continue
            self.port = port
            log("pairing port is", port)
            return t
        raise ConnectionError(f"no pairing port answered on {HOST}; is the phone on Wi-Fi?")

    async def close(self):
        for thing, closer in ((self.cap, "__aexit__"), (self.touch, "__aexit__"), (self.tunnel, "aclose")):
            if thing is not None:
                try:
                    args = (None, None, None) if closer == "__aexit__" else ()
                    await asyncio.wait_for(getattr(thing, closer)(*args), 5)
                except Exception:
                    pass
        self.cap = self.touch = self.tunnel = None

    async def connect(self):
        t = time.time()
        await self.close()
        self.tunnel = await self._find_tunnel()
        self.rsd = self.tunnel.rsd
        self.touch = touch_session(self.rsd)
        self.svc = await self.touch.__aenter__()
        self.tsid = await _touch_service_id(self.svc, None)
        self.kb = None
        self.cap = ScreenCaptureService(self.rsd)
        await self.cap.__aenter__()
        self.disp = await self.cap.active_display_unique_id()
        await self.screenshot()  # learns the screen size, needed by tap and drag
        log(f"connected in {time.time() - t:.1f}s, screen {self.size[0]}x{self.size[1]}")

    async def screenshot(self):
        png = (await self.cap.capture_screenshot(display_unique_id=self.disp))["image"]
        self.size = struct.unpack(">II", png[16:24])
        return png

    def point(self, x, y):
        w, h = self.size
        if not (0 <= x < w and 0 <= y < h):
            raise BadRequest(f"({x:g}, {y:g}) is outside the {w}x{h} screen")
        return int(x / w * 65535), int(y / h * 65535)

    async def run(self, op, q):
        async with self.lock:
            try:
                if self.tunnel is None or self.tunnel.rsd is None:
                    await self.connect()
                return await self._run(op, q)
            except BadRequest:
                raise
            except Exception:
                log("failed:", traceback.format_exc(limit=2))
                await self.connect()
                # Repeating a tap or typing could do it twice, so only harmless commands are retried.
                if op in ("shot", "apps"):
                    return await self._run(op, q)
                raise

    async def _run(self, op, q):
        def need(k):
            if k not in q:
                raise BadRequest(f"missing parameter: {k}")
            return q[k][0]

        def num(k, default=None):
            try:
                return float(q[k][0] if k in q and default is not None else default if default is not None else need(k))
            except ValueError:
                raise BadRequest(f"{k} must be a number")

        if op == "ping":
            return "pong"
        if op == "shot":
            out = need("out")
            if not os.path.isabs(out) or not out.lower().endswith(".png"):
                raise BadRequest("out must be an absolute path ending in .png")
            if not os.path.isdir(os.path.dirname(out)):
                raise BadRequest("that folder does not exist")
            png = await self.screenshot()
            with open(out, "wb") as f:
                f.write(png)
            return f"{out} {self.size[0]}x{self.size[1]}"
        if op == "tap":
            await _do_tap(self.svc, *self.point(num("x"), num("y")), tsid=self.tsid)
            return "ok"
        if op == "drag":
            a, b = self.point(num("x1"), num("y1")), self.point(num("x2"), num("y2"))
            await _do_drag(self.svc, *a, *b, 20, num("d", 0.3), tsid=self.tsid)
            return "ok"
        if op == "home":
            async with IndigoHIDService(self.rsd) as hid:
                await hid.send_button(0x0C, 0x40, 1)
                await asyncio.sleep(0.08)
                await hid.send_button(0x0C, 0x40, 2)
            return "ok"
        if op == "type":
            text = need("text")
            bad = sorted({c for c in text if c != "\b" and c not in ASCII_TO_HID})
            if bad:
                raise BadRequest(f"can only type plain ASCII, not: {ascii(''.join(bad))}")
            if self.kb is None:
                self.kb = await self.svc.create_keyboard_service()
            for ch in text:
                usage, shift = (0x2A, False) if ch == "\b" else ASCII_TO_HID[ch]
                if shift:
                    await self.svc.send_keyboard(self.kb, (KEY_LEFT_SHIFT,))
                    await asyncio.sleep(0.04)
                await self.svc.send_keyboard(self.kb, (KEY_LEFT_SHIFT, usage) if shift else (usage,))
                await asyncio.sleep(0.04)
                await self.svc.send_keyboard(self.kb, ())
                await asyncio.sleep(0.02)
            return "ok"
        if op == "launch":
            bundle = need("bundle")
            async with AppServiceService(self.rsd) as a:
                await a.launch_application(bundle, kill_existing=q.get("kill", ["0"])[0] == "1")
            return "ok"
        if op == "open":
            bundle, url = need("bundle"), need("url")
            async with AppServiceService(self.rsd) as a:
                await a.invoke("com.apple.coredevice.feature.launchapplication", {
                    "applicationSpecifier": {"bundleIdentifier": {"_0": bundle}},
                    "options": {"arguments": [], "environmentVariables": {},
                                "standardIOUsesPseudoterminals": True, "startStopped": False,
                                "terminateExisting": False, "user": {"shortName": "mobile"},
                                "platformSpecificOptions": plistlib.dumps({}),
                                "payloadURL": {"relative": url}},
                    "standardIOIdentifiers": {}})
            return "ok"
        if op == "apps":
            want = q.get("q", [""])[0].lower()
            async with AppServiceService(self.rsd) as a:
                lines = [f"{x.get('bundleIdentifier', '')}\t{x.get('name', '')}" for x in await a.list_apps()]
            return "\n".join(sorted(x for x in lines if want in x.lower()))
        raise BadRequest(f"unknown command: {op}")


phone = Phone()
stopping = asyncio.Event()


def from_a_web_page(headers):
    """Any site open in a browser can send requests to localhost, so refuse whatever a browser sends."""
    host = headers.get("host", "").rsplit(":", 1)[0]
    return host not in ("127.0.0.1", "localhost") or any(
        h in headers for h in ("origin", "referer", "sec-fetch-site", "sec-fetch-mode"))


async def handle(reader, writer):
    code = "200 OK"
    try:
        line = (await reader.readline()).decode("latin-1")
        headers = {}
        while (raw := await reader.readline()) not in (b"\r\n", b"\n", b""):
            k, _, v = raw.decode("latin-1").partition(":")
            headers[k.strip().lower()] = v.strip()
        t = time.time()
        u = urlparse(line.split(" ")[1])
        op = u.path.strip("/")
        if from_a_web_page(headers):
            code, body = "403 Forbidden", "ERR requests from web pages are refused\n"
        elif op == "quit":
            body = "stopping\n"
            stopping.set()
        else:
            body = f"{await phone.run(op, parse_qs(u.query, keep_blank_values=True))} ({time.time() - t:.2f}s)\n"
    except BadRequest as e:
        code, body = "400 Bad Request", f"ERR {e}\n"
    except Exception as e:
        code, body = "500 Internal Server Error", f"ERR {e!r}\n"
    data = body.encode()
    writer.write(f"HTTP/1.0 {code}\r\nContent-Type: text/plain; charset=utf-8\r\n"
                 f"Content-Length: {len(data)}\r\n\r\n".encode() + data)
    try:
        await writer.drain()
    finally:
        writer.close()


async def main():
    srv = await asyncio.start_server(handle, "127.0.0.1", LISTEN_PORT)
    try:
        async with phone.lock:
            await phone.connect()
        log(f"listening on 127.0.0.1:{LISTEN_PORT}")
        await stopping.wait()
        await asyncio.sleep(0.2)
    finally:
        srv.close()
        await phone.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
