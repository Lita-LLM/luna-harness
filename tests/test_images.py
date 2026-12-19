"""Зрение Луны: картинки из чата, read и MCP доходят до модели, слепой — словами."""

from __future__ import annotations

import base64
import json
import os
import struct
import tempfile
import unittest
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from luna.core import images

from tests.test_mcp import fake_entry, write_json


def png(width: int = 2, height: int = 2, rgb=(200, 10, 10)) -> bytes:
    return images.encode_png(width, height, bytes(rgb) * (width * height), 3)


def idat_rows(data: bytes) -> bytes:
    start = data.index(b"IDAT") + 4
    length = struct.unpack(">I", data[start - 8:start - 4])[0]
    return zlib.decompress(data[start:start + length])


class CoreTest(unittest.TestCase):
    def test_sniff_and_dimensions(self):
        self.assertEqual(images.sniff(png(3, 5)), "image/png")
        self.assertEqual(images.dimensions(png(3, 5), "image/png"), (3, 5))
        gif = b"GIF89a" + struct.pack("<HH", 7, 9) + b"\x00" * 8
        self.assertEqual(images.dimensions(gif, images.sniff(gif)), (7, 9))
        jpeg = (b"\xff\xd8\xff\xe0" + struct.pack(">H", 4) + b"\x00\x00"
                + b"\xff\xc0" + struct.pack(">HBHH", 11, 8, 30, 40) + b"\x00" * 10)
        self.assertEqual(images.dimensions(jpeg, images.sniff(jpeg)), (40, 30))
        webp = (b"RIFF" + b"\x00" * 4 + b"WEBPVP8X" + b"\x00" * 8
                + (99).to_bytes(3, "little") + (49).to_bytes(3, "little"))
        self.assertEqual(images.dimensions(webp, images.sniff(webp)), (100, 50))
        self.assertIsNone(images.sniff(b"just text"))

    def test_dib_bottom_up_32bit_without_alpha(self):
        header = struct.pack("<IiiHHIIiiII", 40, 2, 2, 1, 32, 0, 0, 0, 0, 0, 0)
        bottom = bytes([1, 2, 3, 0]) * 2  # BGRA нижней строки
        top = bytes([4, 5, 6, 0]) * 2
        out = images.dib_to_png(header + bottom + top)
        self.assertEqual(images.dimensions(out, "image/png"), (2, 2))
        # Альфа вся 0 — картинка непрозрачная: RGB, сверху вниз.
        self.assertEqual(idat_rows(out), b"\x00" + bytes([6, 5, 4]) * 2 + b"\x00" + bytes([3, 2, 1]) * 2)

    def test_dib_bitfields_with_alpha_and_bmp_padding(self):
        header = struct.pack("<IiiHHIIiiII", 40, 1, -1, 1, 32, 3, 0, 0, 0, 0, 0)
        masks = struct.pack("<III", 0x00FF0000, 0x0000FF00, 0x000000FF)
        # Без маски альфы она не нужна; пиксель BGRA → RGB.
        self.assertEqual(idat_rows(images.dib_to_png(header + masks + bytes([9, 8, 7, 128]))),
                         b"\x00" + bytes([7, 8, 9]))
        # BMP 24 бита: строка 3 байта + 1 байт выравнивания.
        dib = struct.pack("<IiiHHIIiiII", 40, 1, 1, 1, 24, 0, 0, 0, 0, 0, 0) + bytes([1, 2, 3, 0])
        bmp = b"BM" + struct.pack("<IHHI", 14 + len(dib), 0, 0, 54) + dib
        self.assertEqual(images.sniff(bmp), "image/bmp")
        self.assertEqual(idat_rows(images.bmp_to_png(bmp)), b"\x00" + bytes([3, 2, 1]))

    def test_prepare_store_strip_hydrate(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            part = images.prepare(png(4, 3), "shot.png", folder=folder)
            self.assertEqual((part["width"], part["height"], part["media_type"]), (4, 3, "image/png"))
            self.assertTrue(Path(part["ref"]).is_file())
            again = images.prepare(png(4, 3), "copy.png", folder=folder)
            self.assertEqual(again["ref"], part["ref"])  # по содержимому — один файл
            light = images.strip(part)
            self.assertNotIn("data", light)
            self.assertEqual(images.hydrate(light)["data"], part["data"])
            Path(part["ref"]).unlink()
            lost = images.hydrate(light)
            self.assertEqual(lost["type"], "text")
            self.assertIn("пропала", lost["text"])
            with self.assertRaises(images.ImageError):
                images.prepare(b"not an image", folder=folder)

    def test_too_big_shrinks_or_refuses(self):
        settings = SimpleNamespace(get=lambda k, d=None: {"vision.max_edge": 1000,
                                                         "vision.max_mb": 0.1}.get(k, d))
        big = png(1200, 10)
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(images, "shrink", return_value=(png(2, 2), "image/png")) as fake:
                part = images.prepare(big, "big.png", settings=settings, folder=Path(tmp))
            fake.assert_called_once()
            self.assertEqual(part["width"], 2)
            # Ужать нечем, а сторона в пределах 8000 и байты в лимите — идёт как есть.
            with mock.patch.object(images, "shrink", return_value=None):
                part = images.prepare(big, "big.png", settings=settings, folder=Path(tmp))
            self.assertEqual(part["width"], 1200)
            with mock.patch.object(images, "shrink", return_value=None), \
                    mock.patch.object(images, "limits", return_value=(1000, 10)):
                with self.assertRaises(images.ImageError) as caught:
                    images.prepare(big, "big.png", folder=Path(tmp))
            self.assertIn("Pillow", str(caught.exception))


def tool_history():
    picture = {"type": "image", "media_type": "image/png", "data": "QUJD", "name": "a.png",
               "width": 2, "height": 2}
    return [
        {"role": "user", "content": "посмотри"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "name": "read", "arguments": {"path": "a.png"}},
            {"id": "c2", "name": "read", "arguments": {"path": "b.txt"}}]},
        {"role": "tool", "tool_call_id": "c1", "name": "read", "content": "Картинка a.png",
         "images": [picture, {"type": "image", "ref": "x.png", "name": "журнал"}]},
        {"role": "tool", "tool_call_id": "c2", "name": "read", "content": "1\tтекст"},
    ]


class AdaptersTest(unittest.TestCase):
    def test_openai_lifts_tool_images_after_tool_run(self):
        from luna.router.adapters import OpenAIAdapter

        out = OpenAIAdapter("http://x")._convert(tool_history())
        self.assertEqual([m["role"] for m in out], ["user", "assistant", "tool", "tool", "user"])
        self.assertEqual(out[2]["content"], "Картинка a.png")
        urls = [p["image_url"]["url"] for p in out[4]["content"] if p["type"] == "image_url"]
        self.assertEqual(urls, ["data:image/png;base64,QUJD"])  # без base64 — не шлём

    def test_anthropic_puts_image_into_tool_result(self):
        from luna.router.adapters import AnthropicAdapter

        _system, out = AnthropicAdapter("http://x")._convert(tool_history())
        result = out[2]["content"][0]
        self.assertEqual(result["type"], "tool_result")
        kinds = [b["type"] for b in result["content"]]
        self.assertEqual(kinds, ["text", "image"])
        self.assertEqual(result["content"][1]["source"]["data"], "QUJD")

    def test_gemini_inline_data_after_function_responses(self):
        from luna.router.adapters import GeminiAdapter

        _system, out = GeminiAdapter("http://x")._convert(tool_history())
        last = out[-1]
        self.assertEqual(last["role"], "user")
        self.assertTrue(any("inlineData" in p for p in last["parts"]))
        self.assertTrue(all("functionResponse" in p for p in out[-2]["parts"]))


class AgentImagesTest(unittest.TestCase):
    def setUp(self):
        from luna.core.secrets import Secrets
        from luna.core.settings import Settings
        from luna.devtools.fake_llm import seen_requests
        from luna.router.core import Router

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home, self.proj = self.root / "home", self.root / "proj"
        self.proj.mkdir(parents=True)
        env = mock.patch.dict(os.environ, {"LUNA_HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        self.settings = Settings(home=self.home, cwd=self.proj)
        self.settings.set("model.provider", "fake")
        self.settings.set("model.kind", "fake")
        self.settings.set("model.main", "fake:script")
        self.secrets = Secrets(self.home / "secrets.json")
        self.router = Router(self.settings, self.secrets)
        seen_requests().clear()

    def agent(self):
        from luna.mind.loop import Agent

        agent = Agent(settings=self.settings, secrets=self.secrets, router=self.router,
                      cwd=self.proj, mode="auto")
        self.events: list = []
        agent.listen(self.events.append)
        return agent

    @staticmethod
    def sent_images(request) -> list:
        return [p for m in request["messages"] for p in images.message_images(m)
                if p.get("data")]

    def test_attachment_reaches_model_and_journal_gets_no_base64(self):
        from luna.devtools.fake_llm import seen_requests, set_script

        shot = self.proj / "shot.png"
        shot.write_bytes(png(5, 4))
        set_script([{"text": "Вижу красное."}])
        agent = self.agent()
        reason = agent.run_turn("что тут? [картинка 1: shot.png]",
                                [{"ref": str(shot), "name": "shot.png"}, "notes.txt"])
        self.assertEqual(reason, "end")
        self.assertEqual(len(self.sent_images(seen_requests()[-1])), 1)
        event = next(e for e in self.events if e.get("type") == "user.images")
        self.assertEqual(event["images"][0]["width"], 5)
        self.assertNotIn("data", event["images"][0])
        snapshot = json.dumps(agent._state_snapshot())
        self.assertNotIn(self.sent_images(seen_requests()[-1])[0]["data"], snapshot)

    def test_read_png_and_mcp_picture_become_images(self):
        from luna.devtools.fake_llm import seen_requests, set_script

        (self.proj / "pic.png").write_bytes(png(3, 3))
        write_json(self.home / "mcp.json", {"mcpServers": {"fake": fake_entry()}})
        set_script([
            {"tool_calls": [{"id": "r1", "name": "read", "arguments": {"path": "pic.png"}},
                            {"id": "m1", "name": "mcp__fake__picture", "arguments": {}}]},
            {"text": "Две картинки."},
        ])
        agent = self.agent()
        try:
            self.assertEqual(agent.run_turn("покажи"), "end")
        finally:
            manager = agent.tools.mcp_manager
            if manager is not None:
                manager.close()
        tool_msgs = [m for m in agent._history if m.get("role") == "tool"]
        self.assertTrue(all(m.get("images") for m in tool_msgs), tool_msgs)
        self.assertEqual(len(self.sent_images(seen_requests()[-1])), 2)
        results = [e for e in self.events if e.get("type") == "tool.result"]
        self.assertTrue(all(e.get("images") and "data" not in e["images"][0] for e in results))

    def test_blind_model_gets_note_then_description(self):
        from luna.devtools.fake_llm import seen_requests, set_script

        shot = self.proj / "shot.png"
        shot.write_bytes(png())
        refusal = "This model does not support image input"
        set_script([{"error": 400, "message": refusal}, {"text": "Понял, не вижу."}])
        agent = self.agent()
        self.assertEqual(agent.run_turn("глянь", [{"ref": str(shot)}]), "end")
        retry = seen_requests()[-1]
        self.assertEqual(self.sent_images(retry), [])
        user = next(m for m in retry["messages"] if m.get("role") == "user")
        self.assertIn("картинок не видит", json.dumps(user, ensure_ascii=False))
        self.assertIn("fake:script", json.loads((self.home / "local" / "vision.json")
                                                .read_text(encoding="utf-8"))["blind"])
        # Модель зрения назначена — картинка уходит описанием, без новой ошибки.
        self.settings.set("model.vision", "fake:echo")
        set_script([{"text": "На картинке красный квадрат."}, {"text": "Ясно."}])
        agent = self.agent()
        self.assertEqual(agent.run_turn("а теперь?", [{"ref": str(shot)}]), "end")
        describe, main = seen_requests()[-2:]
        self.assertEqual(len(self.sent_images(describe)), 1)
        self.assertIn("красный квадрат", json.dumps(main["messages"], ensure_ascii=False))
        self.assertTrue(any("модель зрения" in str(e.get("text")) for e in self.events
                            if e.get("type") == "notice"))

    def test_gateway_404_on_image_retries_without_images(self):
        # ОмниРоут на auto/… с картинкой: 404 «Model not found» без слова «image».
        from luna.devtools.fake_llm import seen_requests, set_script

        a, b = self.proj / "a.png", self.proj / "b.png"
        a.write_bytes(png(2, 2))
        b.write_bytes(png(3, 3))
        self.settings.set("model.vision", "fake:echo")
        set_script([{"error": 404, "message": "Model not found"},
                    {"error": 404, "message": "Model not found"},
                    {"text": "Без картинок."}])
        agent = self.agent()
        self.assertEqual(agent.run_turn("глянь", [{"ref": str(a)}, {"ref": str(b)}]), "end")
        # Главная, одна попытка описания (вторую картинку модель зрения уже не получает), повтор.
        self.assertEqual(len(seen_requests()), 3)
        final = json.dumps(seen_requests()[-1]["messages"], ensure_ascii=False)
        self.assertEqual(self.sent_images(seen_requests()[-1]), [])
        self.assertIn("тоже не приняла", final)
        notices = " | ".join(str(e.get("text")) for e in self.events if e.get("type") == "notice")
        self.assertIn("не приняла запрос с картинкой (HTTP 404)", notices)
        self.assertIn("Модель зрения fake:echo не приняла картинку", notices)
        # Без слов «не поддерживаю картинки» слепоту на диск не пишем.
        self.assertFalse((self.home / "local" / "vision.json").exists())

    def test_failure_without_images_too_keeps_sight(self):
        from luna.devtools.fake_llm import set_script

        shot = self.proj / "shot.png"
        shot.write_bytes(png())
        set_script([{"error": 400, "message": "bad tool schema"},
                    {"error": 400, "message": "bad tool schema"}])
        agent = self.agent()
        self.assertNotEqual(agent.run_turn("глянь", [{"ref": str(shot)}]), "end")
        self.assertFalse(agent._vision_ctl().is_blind("fake:script"))

    def test_image_suspect_statuses(self):
        from luna.net.http_client import HttpError
        from luna.router.errors import is_image_refusal, is_image_suspect

        def err(status, body):
            return HttpError(status, body)

        self.assertTrue(is_image_suspect(err(404, '{"error":{"message":"Model not found"}}')))
        self.assertFalse(is_image_refusal(err(404, '{"error":{"message":"Model not found"}}')))
        for status in (401, 403, 429, 500):
            self.assertFalse(is_image_suspect(err(status, "image")), status)
        self.assertFalse(is_image_suspect(err(400, "maximum context length exceeded")))

    def test_keep_last_sends_only_recent_images(self):
        from luna.devtools.fake_llm import seen_requests, set_script

        self.settings.set("vision.keep_last", 1)
        paths = []
        for n in range(3):
            path = self.proj / ("p" + str(n) + ".png")
            path.write_bytes(png(n + 1, 1))
            paths.append({"ref": str(path)})
        set_script([{"text": "ок"}])
        agent = self.agent()
        agent.run_turn("три", paths)
        request = seen_requests()[-1]
        self.assertEqual(len(self.sent_images(request)), 1)
        self.assertIn("была показана раньше", json.dumps(request["messages"], ensure_ascii=False))


class JournalTest(unittest.TestCase):
    def test_build_state_and_hydrate(self):
        from luna.core.sessions import build_state
        from luna.mind.loop import Agent

        with tempfile.TemporaryDirectory() as tmp:
            part = images.prepare(png(2, 2), "s.png", folder=Path(tmp))
            light = images.strip(part)
            records = [
                {"kind": "command", "data": {"type": "user.message", "text": "смотри",
                                             "attachments": [{"ref": part["ref"]}]}},
                {"kind": "event", "data": {"type": "turn.start", "turn": 1}},
                {"kind": "event", "data": {"type": "user.images", "images": [light]}},
                {"kind": "event", "data": {"type": "tool.call", "id": "c1", "name": "read",
                                           "args": {"path": "s.png"}}},
                {"kind": "event", "data": {"type": "tool.result", "id": "c1", "ok": True,
                                           "output": "Картинка", "images": [light]}},
                {"kind": "event", "data": {"type": "turn.done", "turn": 1}},
            ]
            history = build_state(records)["history"]
            self.assertEqual(images.message_images(history[0])[0]["ref"], part["ref"])
            tool = next(m for m in history if m.get("role") == "tool")
            self.assertEqual(tool["images"][0]["ref"], part["ref"])
            agent = Agent.__new__(Agent)
            Agent.load_history(agent, history)
            self.assertEqual(images.message_images(agent._history[0])[0]["data"], part["data"])
            self.assertEqual(agent._history[-1]["images"][0]["data"], part["data"])


class ChatTest(unittest.TestCase):
    def test_paste_path_and_alt_v_make_chips(self):
        from luna.ui.keys import Paste

        from tests.test_zadacha17 import key, make_app

        app = make_app(self)
        shot = Path(app.cwd) / "my shot.png"
        shot.write_bytes(png())
        app.handle_paste(Paste('"' + str(shot) + '"'))
        self.assertIn("[картинка 1: my shot.png]", app.editor.text)
        with mock.patch("luna.ui.clipimage.grab", return_value=("image", png(3, 3))):
            app.handle_key(key("v", char="v", mods=("alt",)))
        self.assertIn("[картинка 2: буфер-", app.editor.text)
        app._send_user_message(app.editor.text)
        cmd = app.sent_commands[-1]
        refs = [a for a in cmd["attachments"] if isinstance(a, dict)]
        self.assertEqual(len(refs), 2)
        self.assertTrue(all(Path(a["ref"]).is_file() and "data" not in a for a in refs))
        self.assertEqual(app._images, {})

    def test_remote_client_sends_bytes_host_keeps_refs(self):
        from tests.test_zadacha17 import make_app

        app = make_app(self)
        shot = Path(app.cwd) / "a.png"
        shot.write_bytes(png())
        app.source = SimpleNamespace(is_remote=True)
        light, wire = app._settle_attachments({"type": "user.message", "text": "x",
                                               "attachments": [{"ref": str(shot), "name": "a.png"},
                                                               "C:/client/path.txt"]})
        self.assertEqual(base64.b64decode(wire["attachments"][0]["data"]), shot.read_bytes())
        self.assertEqual(len(wire["attachments"]), 1)  # путь клиента хосту ни к чему
        self.assertNotIn("data", json.dumps(light))
        host = make_app(self)
        host._remote_cmd({"origin": "dev", "cmd": {
            "type": "user.message", "text": "",
            "attachments": wire["attachments"] + [{"ref": "C:/secret.png"}, "C:/x.png"]}})
        sent = host.sent_commands[-1]["attachments"]
        self.assertEqual(len(sent), 1)
        self.assertTrue(Path(sent[0]["ref"]).is_file())
        self.assertEqual(Path(sent[0]["ref"]).read_bytes(), shot.read_bytes())


if __name__ == "__main__":
    unittest.main()
