"""Луна ↔ Луна: сертификат хоста, шифрованный канал внутри туннеля, клиент в родном экране.

Сеть — только 127.0.0.1, процессы установки подменены: тесты ничего не качают.
Реальные выпускатели сертификатов (cryptography, openssl) гоняются, если стоят.
"""

from __future__ import annotations

import json
import os
import ssl
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from luna.core.paths import DataDir
from luna.core.settings import Settings
from luna.remote import certs, client, secure
from luna.remote.client import ConnectError, HostStore, RemoteSource, parse_link
from luna.remote.devices import Devices
from luna.remote.hub import Hub
from luna.remote.server import RemoteServer
from luna.ui.chat import ChatApp
from tests.test_chat import StubSource


class HostSource(StubSource):
    """Заглушка агента хоста: события отдаёт из poll(), как настоящий источник."""

    def __init__(self):
        super().__init__()
        self.pending = []

    def poll(self, now=None):
        out, self.pending = self.pending, []
        return out


def wait_for(check, timeout=10.0, step=0.02):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        result = check()
        if result:
            return result
        time.sleep(step)
    return check()


def have_issuer() -> bool:
    return certs.find_openssl() is not None or certs._probe(Path(tempfile.gettempdir()) / "nolib")


class CertsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_fingerprint_is_short_and_stable(self):
        fp = certs.der_fingerprint(b"abc")
        self.assertEqual(len(fp), 22)
        self.assertEqual(fp, certs.der_fingerprint(b"abc"))
        self.assertNotEqual(fp, certs.der_fingerprint(b"abd"))

    @unittest.skipUnless(have_issuer(), "нечем выпустить сертификат")
    def test_create_and_load(self):
        ident = certs.create(self.tmp, self.tmp / "lib")
        self.assertIsNotNone(ident)
        self.assertEqual(certs.load(self.tmp).fp, ident.fp)
        # Грузится так, как загрузит сервер, и по нему идёт TLS 1.3.
        secure.server_context(ident.cert, ident.key)

    @unittest.skipUnless(certs.find_openssl(), "нет openssl")
    def test_openssl_fallback(self):
        orig = certs._probe
        certs._probe = lambda lib: False  # «библиотеки нет» — остаётся утилита
        try:
            ident = certs.create(self.tmp, self.tmp / "lib")
        finally:
            certs._probe = orig
        self.assertIsNotNone(ident)
        secure.server_context(ident.cert, ident.key)

    def test_nothing_to_issue_with(self):
        origs = certs._probe, certs.find_openssl
        certs._probe, certs.find_openssl = (lambda lib: False), (lambda: None)
        try:
            self.assertIsNone(certs.create(self.tmp, self.tmp / "lib"))
        finally:
            certs._probe, certs.find_openssl = origs

    def test_broken_pair_is_reissued(self):
        (self.tmp / certs.CERT_NAME).write_text("не сертификат", encoding="utf-8")
        (self.tmp / certs.KEY_NAME).write_text("не ключ", encoding="utf-8")
        self.assertIsNone(certs.load(self.tmp))


class InstallChainTest(unittest.TestCase):
    """Цепочка установки без сети: процессы подменены, порядок и запасные пути проверяем."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.lib = self.tmp / "lib"
        self.calls = []
        self._saved = (certs._run, certs._probe, certs._termux)
        certs._termux = lambda: False

    def tearDown(self):
        certs._run, certs._probe, certs._termux = self._saved

    def fake_run(self, script):
        def run(cmd, **kw):
            self.calls.append((cmd, kw))
            return script(cmd, kw)
        certs._run = run

    def test_pip_into_own_dir_binary_only(self):
        def script(cmd, kw):
            if "pip" in cmd and "install" in cmd:
                Path(cmd[cmd.index("--target") + 1]).mkdir(parents=True)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        self.fake_run(script)
        certs._probe = lambda lib: True
        how = certs.install(self.lib)
        self.assertEqual(how, "pip")
        self.assertTrue(self.lib.is_dir())
        pip_cmd = next(c for c, _ in self.calls if "install" in c)
        self.assertIn("--only-binary=:all:", pip_cmd)  # чужой setup.py не выполняется
        self.assertIn("--target", pip_cmd)
        self.assertNotIn("--user", pip_cmd)

    def test_pip_missing_gets_ensurepip(self):
        state = {"ensured": False}

        def script(cmd, kw):
            if "ensurepip" in cmd:
                state["ensured"] = True
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if "install" in cmd:
                if not state["ensured"]:
                    return SimpleNamespace(returncode=1, stdout="", stderr="No module named pip")
                Path(cmd[cmd.index("--target") + 1]).mkdir(parents=True)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        self.fake_run(script)
        certs._probe = lambda lib: True
        self.assertEqual(certs.install(self.lib), "pip")
        self.assertTrue(state["ensured"])

    def test_config_conflict_retries_isolated(self):
        seen = []

        def script(cmd, kw):
            if "install" in cmd:
                isolated = kw["env"].get("PIP_CONFIG_FILE") == os.devnull
                seen.append(isolated)
                if not isolated:  # pip.conf с user=true ломает --target
                    return SimpleNamespace(returncode=1, stdout="",
                                           stderr="Can not combine '--user' and '--target'")
                Path(cmd[cmd.index("--target") + 1]).mkdir(parents=True)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        self.fake_run(script)
        certs._probe = lambda lib: True
        self.assertEqual(certs.install(self.lib), "pip")
        self.assertEqual(seen, [False, True])

    def test_half_installed_dir_never_replaces_good_one(self):
        self.lib.mkdir()
        (self.lib / "keep.txt").write_text("старое", encoding="utf-8")

        def script(cmd, kw):
            if "install" in cmd:
                Path(cmd[cmd.index("--target") + 1]).mkdir(parents=True)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        self.fake_run(script)
        certs._probe = lambda lib: False  # поставилось, но не импортируется (не та платформа)
        with self.assertRaises(certs.CertError):
            certs.install(self.lib)
        self.assertTrue((self.lib / "keep.txt").exists())
        self.assertFalse(self.lib.with_name("lib.part").exists())

    def test_all_failed_gives_manual_instructions(self):
        self.fake_run(lambda cmd, kw: SimpleNamespace(
            returncode=1, stdout="", stderr="No matching distribution found for cryptography"))
        certs._probe = lambda lib: False
        with self.assertRaises(certs.CertError) as ctx:
            certs.install(self.lib)
        text = str(ctx.exception)
        self.assertIn("pip install cryptography", text)
        self.assertIn("openssl", text)

    def test_termux_uses_system_package(self):
        certs._termux = lambda: True
        orig_which = certs.shutil.which
        certs.shutil.which = lambda name: "/usr/bin/pkg" if name == "pkg" else orig_which(name)
        try:
            self.fake_run(lambda cmd, kw: SimpleNamespace(returncode=0, stdout="", stderr=""))
            certs._probe = lambda lib: True
            self.assertEqual(certs.install(self.lib), "пакет системы")
        finally:
            certs.shutil.which = orig_which
        self.assertEqual(self.calls[0][0][:3], ["pkg", "install", "-y"])


class PipeTest(unittest.TestCase):
    @unittest.skipUnless(have_issuer(), "нечем выпустить сертификат")
    def test_tls13_in_memory_and_pinning_material(self):
        tmp = Path(tempfile.mkdtemp())
        ident = certs.create(tmp, tmp / "lib")
        srv = secure.Pipe(secure.server_context(ident.cert, ident.key), server=True)
        cli = secure.Pipe(secure.client_context(), server=False)
        out = cli.start()
        for _ in range(6):
            back = srv.receive(out)
            out = cli.receive(back)
        self.assertTrue(srv.handshaken and cli.handshaken)
        self.assertEqual(certs.der_fingerprint(cli.peer_der()), ident.fp)
        wire = cli.send(secure.frame({"t": "ping"}))
        self.assertNotIn(b"ping", wire)  # по проводу — шифротекст
        srv.receive(wire)
        self.assertEqual(json.loads(srv.lines()[0]), {"t": "ping"})


@unittest.skipUnless(have_issuer(), "нечем выпустить сертификат")
class ChannelTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.ident = certs.create(self.tmp / "id", self.tmp / "lib")
        self.hub = Hub()
        self.dev = Devices(None)
        self.server = RemoteServer(self.hub, self.dev, port=0)
        self.server.secure = secure.SecureHost(
            secure.server_context(self.ident.cert, self.ident.key), self.hub, self.dev)
        self.base = "http://127.0.0.1:" + str(self.server.start())
        self.store = HostStore(self.tmp / "client")
        self.sources = []

    def tearDown(self):
        for src in self.sources:
            src.close()
        self.server.stop()

    def source(self, **kw):
        kw.setdefault("fp", self.ident.fp)
        src = RemoteSource(self.store, self.base, **kw)
        self.sources.append(src)
        return src

    def pair(self, **kw):
        src = self.source(pair=self.dev.new_pair_token(), **kw)
        src.connect()
        src.start()
        return src

    def test_pair_events_and_commands(self):
        self.hub.publish("event", {"type": "agent.text", "text": "привет из хоста"})
        src = self.pair(name="дом")
        got = []
        wait_for(lambda: got.extend(src.poll()) or any(
            e.get("text") == "привет из хоста" for e in got))
        types = [e.get("type") for e in got]
        self.assertEqual(types[0], "remote.reset")
        self.assertIn("remote.live", types)
        self.assertIn("remote.state", types)
        # Живое событие приходит само, без опроса со стороны клиента.
        self.hub.publish("event", {"type": "agent.text", "text": "второе"})
        wait_for(lambda: got.extend(src.poll()) or any(e.get("text") == "второе" for e in got))
        self.assertTrue(any(e.get("text") == "второе" for e in got))
        # Команда уходит хосту и несёт id устройства.
        src.handle_command({"type": "user.message", "text": "здравствуй"})
        act = wait_for(lambda: (self.hub.drain() or [None])[0], 5)
        self.assertEqual(act["type"], "cmd")
        self.assertEqual(act["cmd"]["text"], "здравствуй")
        self.assertEqual(act["origin"], src.device_id)
        # Адрес и токен запомнены: следующий раз хватит имени.
        rec = self.store.get("дом")
        self.assertEqual(rec["fp"], self.ident.fp)
        self.assertTrue(rec["device"])
        raw = self.store.path.read_text(encoding="utf-8")
        self.assertIn(rec["device"], raw)  # токен клиента хранится у клиента — это его ключ

    def test_own_command_echo_is_not_returned(self):
        src = self.pair()
        self.hub.publish("command", {"type": "user.message", "text": "своё"}, origin=src.device_id)
        self.hub.publish("command", {"type": "user.message", "text": "чужое"})
        got = []
        wait_for(lambda: got.extend(src.poll()) or any(
            e.get("type") == "remote.command" for e in got))
        cmds = [e["cmd"]["text"] for e in got if e.get("type") == "remote.command"]
        self.assertEqual(cmds, ["чужое"])

    def test_wrong_fingerprint_sends_nothing(self):
        token = self.dev.new_pair_token()
        src = self.source(pair=token, fp=certs.der_fingerprint(b"another host"))
        with self.assertRaises(ConnectError) as ctx:
            src.connect(timeout=10)
        self.assertIn("Отпечаток", str(ctx.exception))
        # Одноразовый токен не потрачен: хозяин ссылки может попробовать ещё раз.
        again = self.source(pair=token)
        again.connect()

    def test_token_is_single_use_and_device_reconnects(self):
        token = self.dev.new_pair_token()
        first = self.source(pair=token)
        first.connect()
        second = self.source(pair=token)
        with self.assertRaises(ConnectError) as ctx:
            second.connect()
        self.assertIn("ссылка не подошла", str(ctx.exception))
        back = self.source(device=first.device)
        back.connect()
        self.assertEqual(back.device_id, first.device_id)

    def test_browser_token_cannot_enter_and_luna_token_cannot_use_plain_api(self):
        web = self.dev.pair(self.dev.new_pair_token(), "браузер")
        with self.assertRaises(ConnectError) as ctx:
            self.source(device=web).connect()
        self.assertTrue(ctx.exception.fatal)
        luna = self.pair()
        import urllib.error
        import urllib.request

        req = urllib.request.Request(self.base + "/api/events")
        req.add_header("Authorization", "Bearer " + luna.device)
        with self.assertRaises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(err.exception.code, 401)

    def test_revoke_drops_live_session(self):
        src = self.pair()
        got = []
        wait_for(lambda: got.extend(src.poll()) or got)
        self.assertEqual(len(self.server.secure.live()), 1)
        self.dev.revoke("all")
        self.server.secure.sweep()
        notices = []
        wait_for(lambda: notices.extend(src.poll()) or any(
            "отозвано" in str(e.get("text")) or "отозван" in str(e.get("text"))
            for e in notices), 8)
        self.assertTrue(any("отозван" in str(e.get("text")) for e in notices))

    def test_garbage_from_outside_is_harmless(self):
        import urllib.error
        import urllib.request

        def post(path, data=b"", off=0):
            req = urllib.request.Request(self.base + path, data=data, method="POST")
            try:
                return urllib.request.urlopen(req, timeout=5).status
            except urllib.error.HTTPError as err:
                return err.code

        self.assertEqual(post("/api/tls/up?sid=nope&off=0", b"x"), 404)
        sid = json.loads(urllib.request.urlopen(
            urllib.request.Request(self.base + "/api/tls/open", data=b"", method="POST"),
            timeout=5).read())["sid"]
        post("/api/tls/up?sid=" + sid + "&off=0", b"this is not TLS" * 20)
        # Сессия умерла, сервер жив.
        self.assertEqual(call_status(self.base + "/api/info"), 200)

    def test_parse_link(self):
        base, pair, fp = parse_link("https://a.example.com/#pair=T0k-en_1&fp=AbCdEf")
        self.assertEqual((base, pair, fp), ("https://a.example.com", "T0k-en_1", "AbCdEf"))
        with self.assertRaises(ConnectError):
            parse_link("не ссылка")


def call_status(url: str) -> int:
    import urllib.request

    return urllib.request.urlopen(url, timeout=5).status


@unittest.skipUnless(have_issuer(), "нечем выпустить сертификат")
class LunaToLunaTest(unittest.TestCase):
    """Хост-Луна и клиент-Луна: настоящие ChatApp по обе стороны канала."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        settings = Settings()
        settings.set("remote.port", 0)
        settings.set("remote.tunnel", "none")
        self.host_source = HostSource()
        self.host = ChatApp(source=self.host_source, settings=settings,
                            data=DataDir(self.tmp / "host"))
        self.host.submit_text("/pair")
        self.remote = self.host.remote
        self.base = "http://127.0.0.1:" + str(self.remote.server.port)
        link = self.remote.link(self.base)
        base, pair, fp = parse_link(link)
        self.assertEqual(fp, self.remote.identity.fp)
        self.src = RemoteSource(HostStore(self.tmp / "client"), base, fp, pair=pair)
        self.src.connect()
        self.client = ChatApp(source=self.src, settings=Settings(),
                              data=DataDir(self.tmp / "client"))
        self.client.start_source()

    def tearDown(self):
        self.src.close()
        self.remote.stop()

    def pump(self, check, timeout=10.0):
        def step():
            self.host.poll_source()
            self.client.poll_source()
            return check()
        return wait_for(step, timeout)

    def client_texts(self):
        return [e.text for e in self.client.entries]

    def test_client_is_a_full_screen_of_host_session(self):
        self.assertTrue(self.client.remote_client)
        self.assertIsNone(self.client.nibbler)
        self.assertIsNone(self.client.journal)
        self.host_source.pending.append({"type": "agent.text", "text": "я на хосте"})
        self.pump(lambda: any("я на хосте" in t for t in self.client_texts()))
        self.assertTrue(any("я на хосте" in t for t in self.client_texts()))
        # Сообщение клиента: у него в ленте один раз, у хоста — один, агенту — одно.
        self.client.submit_text("привет с клиента")
        self.pump(lambda: any(c.get("type") == "user.message" for c in self.host_source.commands))
        sent = [c for c in self.host_source.commands if c.get("type") == "user.message"]
        self.assertEqual([c["text"] for c in sent], ["привет с клиента"])
        self.assertEqual([t for t in self.client_texts() if t == "привет с клиента"],
                         ["привет с клиента"])
        self.assertEqual([e.text for e in self.host.entries if e.kind == "user"],
                         ["привет с клиента"])
        # Сообщение с клавиатуры хоста клиент видит как чужое.
        self.host.submit_text("а это с хоста")
        self.pump(lambda: "а это с хоста" in self.client_texts())
        self.assertIn("а это с хоста", self.client_texts())

    def test_guard_shell_mode_and_interrupt_from_client(self):
        self.host_source.pending.append({"type": "guard.ask", "id": "g1", "tool": "bash",
                                         "args": {"command": "ls"}, "intent": "смотрю"})
        self.pump(lambda: self.client.pending_guard is not None)
        self.assertIsNotNone(self.client.pending_guard)
        self.client.guard_answer("yes")
        self.pump(lambda: any(c.get("type") == "guard.answer" for c in self.host_source.commands))
        answer = next(c for c in self.host_source.commands if c.get("type") == "guard.answer")
        self.assertEqual((answer["id"], answer["decision"]), ("g1", "yes"))
        # Ответ подхватил и экран хоста: карточка закрыта и там.
        self.assertIsNone(self.host.pending_guard)
        # Полный доступ: shell и yolo разрешены (как у человека за хостом).
        self.client.submit_text("!echo hi")
        self.client.submit_text("/mode yolo")
        self.pump(lambda: {"shell", "mode.set"} <= {c.get("type") for c in self.host_source.commands})
        types = [c.get("type") for c in self.host_source.commands]
        self.assertIn("shell", types)
        modes = [c["mode"] for c in self.host_source.commands if c.get("type") == "mode.set"]
        self.assertIn("yolo", modes)

    def test_host_only_commands_are_refused_on_client(self):
        before = len(self.client.entries)
        for text in ("/pult", "/pair", "/reload", "/memory", "#заметка"):
            self.client.submit_text(text)
        notices = [e.text for e in self.client.entries[before:]]
        self.assertEqual(len(notices), 5)
        self.assertTrue(all(("хост" in t) for t in notices), notices)
        self.assertEqual(self.host_source.commands, [])
        self.assertIsNone(self.host.picker)

    def test_host_refuses_host_only_command_even_if_client_lies(self):
        # Клиент мог быть кривым или злым: граница держится и на хосте.
        for text in ("/pult", "/reload", "/remote revoke all", "//x", "обычный текст"):
            self.src.handle_command({"type": "slash", "text": text})
        self.pump(lambda: False, 1.5)  # дать хосту обработать всё присланное
        self.assertIsNone(self.host.picker)
        self.assertFalse(self.host.done)
        self.assertEqual(self.remote.devices.list()[0]["kind"], "luna")  # устройства целы

    def test_host_command_output_comes_back_to_client(self):
        self.client.submit_text("/status")
        self.pump(lambda: any(t.startswith("Луна ") for t in self.client_texts()))
        self.assertTrue(any(t.startswith("Луна ") for t in self.client_texts()))
        # Неизвестное имя может быть командой проекта хоста: отвечает он.
        self.client.submit_text("/нечтонеизвестное")
        self.pump(lambda: any("Не знаю команду" in t for t in self.client_texts()))
        self.assertTrue(any("Не знаю команду" in t for t in self.client_texts()))
        # А то, что человек сделал за хостом, видят и клиенты.
        self.host.submit_text("/doctor")
        self.pump(lambda: any("doctor" in t.lower() or "python" in t.lower()
                              for t in self.client_texts()[3:]))

    def test_host_picker_is_mirrored_and_driven_by_keys(self):
        from luna.ui.keys import Key

        self.client.submit_text("/model")
        self.pump(lambda: self.client.picker is not None)
        self.assertEqual(self.client._picker_kind, "remote")
        self.assertIsNotNone(self.host.picker)
        self.assertEqual(self.client.picker.title, self.host.picker.title)
        self.assertEqual([i.key for i in self.client.picker.items],
                         [i.key for i in self.host.picker.items])
        first = self.host.picker._sel_key
        self.client.handle_key(Key(name="down"))
        self.pump(lambda: self.host.picker is not None and self.host.picker._sel_key != first)
        self.assertNotEqual(self.host.picker._sel_key, first)
        self.pump(lambda: self.client.picker._sel_key == self.host.picker._sel_key)
        self.assertEqual(self.client.picker._sel_key, self.host.picker._sel_key)
        # Печать в поиск выбиралки идёт к хосту и возвращается в снимке.
        self.client.handle_key(Key(name="m", char="m"))
        self.pump(lambda: self.host.picker is not None and self.host.picker.filter == "m")
        self.assertEqual(self.host.picker.filter, "m")
        self.pump(lambda: self.client.picker is not None and self.client.picker.filter == "m")
        self.assertEqual(self.client.picker.filter, "m")
        # Esc закрывает выбиралку на хосте, а следом и у клиента.
        self.client.handle_key(Key(name="esc"))
        self.pump(lambda: self.host.picker is None and self.client.picker is None)
        self.assertIsNone(self.host.picker)
        self.assertIsNone(self.client.picker)
        # Клавиша без открытой выбиралки не попадает ни в ввод хоста, ни в Предохранитель.
        self.src.handle_command({"type": "ui.key", "key": {"name": "enter", "char": "", "mods": []}})
        self.pump(lambda: False, 0.5)
        self.assertEqual(self.host_source.commands, [])

    def test_ui_key_cannot_answer_guard(self):
        self.host_source.pending.append({"type": "guard.ask", "id": "g9", "tool": "bash",
                                         "args": {"command": "rm x"}, "intent": "удалить"})
        self.pump(lambda: self.host.pending_guard is not None)
        self.src.handle_command({"type": "ui.key", "key": {"name": "enter", "char": "", "mods": []}})
        self.pump(lambda: False, 0.5)
        self.assertIsNotNone(self.host.pending_guard)  # Enter из чужой выбиралки не «да»

    def test_secret_typing_never_returns_to_client(self):
        from luna.ui.picker import Picker, PickerItem

        self.host.picker = Picker("Ключ", [PickerItem(key="a", title="A")])
        self.host._picker_kind = "models"
        self.host.picker._input_prompt = "Ключ провайдера"
        self.host.picker._input_secret = True
        self.host.picker._input_text = "hunter2-секрет"
        snap = self.host._picker_snapshot()
        self.assertEqual(snap["typed"], len("hunter2-секрет"))
        self.assertNotIn("hunter2", json.dumps(snap, ensure_ascii=False))
        self.pump(lambda: self.client.picker is not None)
        self.assertEqual(self.client.picker._input_text, "x" * len("hunter2-секрет"))
        # Пульт ИИ с ключами и выбиралки с внешним редактором наружу не зеркалятся.
        for kind in ("pult", "newmoon", "manners"):
            self.host._picker_kind = kind
            self.assertIsNone(self.host._picker_snapshot())

    def test_client_loop_never_sleeps_until_a_key(self):
        # События хоста приходят сами: цикл экрана клиента обязан просыпаться без ввода,
        # иначе в живом терминале новое видно только после нажатия клавиши.
        wait = self.client.next_timeout()
        self.assertIsNotNone(wait)
        self.assertLessEqual(wait, 0.1)

    def test_browser_does_not_get_host_picker(self):
        hub = self.remote.hub
        hub.set_state(private=True, picker={"title": "секретные модели"})
        self.assertNotIn("picker", hub.since("", 0)["state"])
        self.assertIn("picker", hub.since("", 0, private=True)["state"])

    def test_new_snapshot_on_host_session_change(self):
        self.host_source.pending.append({"type": "agent.text", "text": "старая сессия"})
        self.pump(lambda: any("старая сессия" in t for t in self.client_texts()))
        self.remote.hub.reset([{"kind": "event", "data": {"type": "agent.text",
                                                          "text": "новая сессия"}}])
        self.pump(lambda: any("новая сессия" in t for t in self.client_texts()))
        texts = self.client_texts()
        self.assertIn("новая сессия", " ".join(texts))
        self.assertNotIn("старая сессия", " ".join(texts))


if __name__ == "__main__":
    unittest.main()
