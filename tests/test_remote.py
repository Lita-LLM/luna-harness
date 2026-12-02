"""Пульт с телефона: QR, сопряжение, лента длинным опросом, действия телефона
идут тем же путём, что ввод с клавиатуры. Сеть — только 127.0.0.1."""

from __future__ import annotations

import json
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from luna.core.paths import DataDir
from luna.core.settings import Settings
from luna.remote import qr, tunnel
from luna.remote.devices import PAIR_FAILS, Devices
from luna.remote.hub import Hub
from luna.remote.server import RemoteServer
from luna.ui.chat import ChatApp
from tests.test_chat import StubSource

try:
    import cv2  # noqa: F401 — только для сверки QR, если стоит
    import numpy
except ImportError:
    cv2 = None


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class QrTest(unittest.TestCase):
    def test_sizes_and_finders(self):
        m = qr.encode("hi")
        self.assertEqual(len(m), 21)
        # Искатель: тёмная рамка 7×7, светлое кольцо, тёмное ядро 3×3.
        self.assertTrue(all(m[0][x] for x in range(7)))
        self.assertFalse(m[1][1])
        self.assertTrue(m[3][3])
        link = "https://abcdefghijklmnop.abcdefghijkl.opentunnel.xyz/#pair=" + "x" * 24
        size = len(qr.encode(link))
        self.assertLessEqual(size, 41)  # версия ≤ 6: влезает в узкий терминал
        lines = qr.render(qr.encode(link))
        self.assertEqual({len(x) for x in lines}, {size + 4})
        self.assertEqual(len(lines), (size + 4 + 1) // 2)

    def test_too_long(self):
        with self.assertRaises(ValueError):
            qr.encode("x" * 5000)

    @unittest.skipIf(cv2 is None, "нет OpenCV для сверки")
    def test_camera_reads_it(self):
        det = cv2.QRCodeDetector()
        for n in (10, 70, 140, 300):
            text = ("https://luna.example/#pair=" + "Ab9_-" * 80)[:n]
            m = qr.encode(text)
            size, k = len(m), 6
            img = numpy.full(((size + 8) * k, (size + 8) * k), 255, numpy.uint8)
            for y in range(size):
                for x in range(size):
                    if m[y][x]:
                        img[(y + 4) * k:(y + 5) * k, (x + 4) * k:(x + 5) * k] = 0
            self.assertEqual(det.detectAndDecode(img)[0], text)


class DevicesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.clock = Clock()
        self.dev = Devices(self.tmp / "devices.json", clock=self.clock)

    def test_pair_once_and_expire(self):
        token = self.dev.new_pair_token()
        device = self.dev.pair(token, "Pixel")
        self.assertTrue(device)
        self.assertIsNone(self.dev.pair(token))  # одноразовая
        self.assertEqual(self.dev.check(device)["name"], "Pixel")
        late = self.dev.new_pair_token()
        self.clock.now += 301
        self.assertIsNone(self.dev.pair(late))

    def test_only_hashes_on_disk(self):
        device = self.dev.pair(self.dev.new_pair_token(), "x")
        raw = (self.tmp / "devices.json").read_text(encoding="utf-8")
        self.assertNotIn(device, raw)
        again = Devices(self.tmp / "devices.json", clock=self.clock)
        self.assertIsNotNone(again.check(device))

    def test_lockout_and_revoke(self):
        token = self.dev.new_pair_token()
        for _ in range(PAIR_FAILS):
            self.dev.pair("wrong")
        self.assertIsNone(self.dev.pair(token))  # блок до нового /pair
        a = self.dev.pair(self.dev.new_pair_token(), "a")
        b = self.dev.pair(self.dev.new_pair_token(), "b")
        self.assertEqual(self.dev.revoke("1"), 1)
        self.assertIsNone(self.dev.check(a))
        self.assertIsNotNone(self.dev.check(b))
        self.assertEqual(self.dev.revoke("all"), 1)
        self.assertIsNone(self.dev.check(b))


class HubTest(unittest.TestCase):
    def test_merge_reset_and_wait(self):
        hub = Hub()
        for part in ("При", "вет"):
            hub.publish("event", {"type": "agent.text", "text": part})
        hub.publish("event", {"type": "tool.call", "id": "1", "name": "read"})
        got = hub.since("", 0)
        self.assertTrue(got["reset"])
        self.assertEqual([i["data"].get("text") for i in got["items"]], ["Привет", None])
        later = hub.since(got["epoch"], got["seq"], wait=0.05)
        self.assertEqual(later["items"], [])
        self.assertFalse(later["reset"])
        hub.reset([{"kind": "command", "data": {"type": "user.message", "text": "a"}}])
        fresh = hub.since(got["epoch"], got["seq"])
        self.assertTrue(fresh["reset"])
        self.assertEqual(fresh["items"][0]["data"]["text"], "a")

    def test_long_fields_are_cut(self):
        hub = Hub()
        hub.publish("event", {"type": "tool.result", "output": "x" * 50000})
        out = hub.since("", 0)["items"][0]["data"]["output"]
        self.assertLess(len(out), 21000)


def call(base, path, body=None, token=""):
    req = urllib.request.Request(base + path)
    if token:
        req.add_header("Authorization", "Bearer " + token)
    if body is not None:
        req.data = json.dumps(body).encode()
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read(), resp.headers
    except urllib.error.HTTPError as err:
        return err.code, err.read(), err.headers


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.hub = Hub()
        self.dev = Devices(None)
        self.server = RemoteServer(self.hub, self.dev, port=0)
        self.base = "http://127.0.0.1:" + str(self.server.start())

    def tearDown(self):
        self.server.stop()

    def test_flow(self):
        status, body, headers = call(self.base, "/")
        self.assertEqual(status, 200)
        self.assertIn(b"app.js", body)
        self.assertIn("default-src 'self'", headers["Content-Security-Policy"])
        self.assertEqual(call(self.base, "/api/events")[0], 401)
        self.assertEqual(call(self.base, "/api/pair", {"token": "nope"})[0], 403)
        status, body, _ = call(self.base, "/api/pair", {"token": self.dev.new_pair_token()})
        token = json.loads(body)["token"]
        self.hub.publish("event", {"type": "agent.text", "text": "луна"})
        status, body, _ = call(self.base, "/api/events?after=0", token=token)
        data = json.loads(body)
        self.assertEqual(data["items"][0]["data"]["text"], "луна")
        self.assertEqual(call(self.base, "/api/send", {"type": "say", "text": "hi"},
                              token=token)[0], 200)
        self.assertEqual(call(self.base, "/api/send", {"type": "rm -rf"}, token=token)[0], 400)
        self.assertEqual(self.hub.drain(), [{"type": "say", "text": "hi"}])
        self.assertEqual(call(self.base, "/api/bye", {}, token=token)[0], 200)
        self.assertEqual(call(self.base, "/api/events", token=token)[0], 401)


class ChatRemoteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.settings = Settings()
        self.settings.set("remote.port", 0)
        self.settings.set("remote.tunnel", "none")
        self.source = StubSource()
        self.app = ChatApp(source=self.source, settings=self.settings, data=DataDir(self.tmp))

    def tearDown(self):
        if self.app.remote is not None:
            self.app.remote.stop()

    def sent(self):
        return [c.get("type") for c in self.source.commands]

    def test_pair_and_phone_actions(self):
        self.app.submit_text("/pair")
        remote = self.app.remote
        self.assertTrue(remote.active)
        self.assertEqual(remote.server.lan, False)
        port = remote.server.port
        self.app._show_qr("http://127.0.0.1:" + str(port))
        entry = self.app.entries[-1]
        self.assertEqual(entry.kind, "qr")
        self.assertTrue(entry.items)
        token = entry.text.split("#pair=")[1].split("&")[0]  # дальше &fp= для другой Луны
        status, body, _ = call("http://127.0.0.1:" + str(port), "/api/pair", {"token": token})
        self.assertEqual(status, 200)
        # Сообщение с ПК видно телефону; сообщение телефона — как с клавиатуры.
        self.app.submit_text("привет с ПК")
        texts = [i["data"].get("text") for i in remote.hub.since("", 0)["items"]]
        self.assertIn("привет с ПК", texts)
        remote.hub.push({"type": "say", "text": "привет с телефона"})
        remote.hub.push({"type": "say", "text": "!rm -rf /"})
        remote.hub.push({"type": "say", "text": "/exit"})
        remote.hub.push({"type": "say", "text": "/undo"})
        self.app.poll_source()
        msgs = [c.get("text") for c in self.source.commands if c.get("type") == "user.message"]
        self.assertIn("привет с телефона", msgs)
        self.assertNotIn("shell", self.sent())
        self.assertFalse(self.app.done)
        self.assertIn("undo", self.sent())

    def test_guard_from_phone(self):
        self.app.submit_text("/pair")
        self.app.on_agent_event({"type": "guard.ask", "id": "t1", "tool": "bash",
                                 "args": {"command": "ls"}, "intent": "смотрю"})
        self.app.remote.hub.push({"type": "guard", "id": "other", "decision": "yes"})
        self.app.poll_source()
        self.assertNotIn("guard.answer", self.sent())  # чужой id — мимо
        self.app.remote.hub.push({"type": "guard", "id": "t1", "decision": "yes"})
        self.app.poll_source()
        answer = [c for c in self.source.commands if c.get("type") == "guard.answer"]
        self.assertEqual(answer[0]["decision"], "yes")

    def test_newmoon_refuses(self):
        from luna.core import newmoon

        if not hasattr(newmoon, "active"):
            self.skipTest("нет newmoon.active")
        orig = newmoon.active
        newmoon.active = lambda: True
        try:
            self.app.submit_text("/pair")
        finally:
            newmoon.active = orig
        self.assertIsNone(self.app.remote)


class TunnelTest(unittest.TestCase):
    def test_urls(self):
        line = "INF |  https://quiet-moon-1a.trycloudflare.com  |"
        self.assertEqual(tunnel._URL["cloudflared"].search(line).group(0),
                         "https://quiet-moon-1a.trycloudflare.com")
        self.assertIsNone(tunnel._URL["cloudflared"].search("https://api.trycloudflare.com/tunnel"))
        out = "Added route x → 127.0.0.1:3000\nhttps://abc.def123.opentunnel.xyz\n"
        self.assertEqual(tunnel._URL["opentunnel"].search(out).group(0),
                         "https://abc.def123.opentunnel.xyz")

    def test_pick_own_bin_and_route_name(self):
        tmp = Path(tempfile.mkdtemp())
        exe = tmp / tunnel._exe("cloudflared")
        exe.write_text("")
        name, path = tunnel.pick("cloudflared", tmp)
        self.assertEqual((name, path), ("cloudflared", str(exe)))
        first = tunnel._route_name(tmp)
        self.assertRegex(first, r"^[a-z0-9]{16}$")
        self.assertEqual(tunnel._route_name(tmp), first)  # адрес стабилен


if __name__ == "__main__":
    unittest.main()
