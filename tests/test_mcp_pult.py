"""Пульт MCP и luna mcp: перенос из Codex/Claude, env с секретами в сейф,
пути Windows без кавычек и с одиночными «\\», честные секунды таймаута."""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

from luna.core.secrets import Secrets
from luna.mcp import store
from luna.mcp.cli import run_mcp
from luna.mcp.manager import REPAIRED_NOTE, load_configs, loads_lenient

from tests.test_mcp import FAKE_CMD, ROOT
from tests.test_zadacha17 import key, make_app

# Битый файл как у живого человека: одна строка с «\\», другая — с одиночными «\».
BROKEN = ('{"mcpServers": {"dex": {\n'
          ' "command": "C:\\\\Users\\\\nikit\\\\py.exe",\n'
          ' "args": ["C:\\Users\\nikit\\AppData\\server.py"]}}}\n')

CODEX_TOML = r'''
model = "gpt"

[mcp_servers.bomj]
command = 'C:\Program Files\nodejs\node.exe'
args = ['G:\Agents\bomj-mcp.mjs']
startup_timeout_sec = 30.0
tool_timeout_sec = 960.0
env_vars = ["HOME_HINT", { name = "FAR", source = "remote" }]

[mcp_servers.bomj.env]
DSH_MCP_PROFILE = "code"
DSH_API_KEY = "sk-тест-не-настоящий"

[mcp_servers.Dexter_windows]
command = 'C:\dex\python.exe'
args = ['C:\dex\server.py']

[mcp_servers.Dexter_windows.env]
DEXTER_SERVER_URL = "ws://127.0.0.1:8765/ws"

[mcp_servers.board]
url = "https://board.example.test/mcp"
bearer_token_env_var = "BOARD_TOKEN"
'''


def _wait(cond, sec=15.0):
    end = time.time() + sec
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


def _type(app, text):
    for ch in text:
        app.handle_key(key("char", ch))
    app.handle_key(key("enter"))


def _pick(app, key_):
    item = next(i for i in app.picker.filtered() if i.key == key_)
    app._route_picker_action(("pick", item))


class LenientJsonTest(unittest.TestCase):
    def test_lone_backslashes_read_as_paths_and_fix(self):
        data, repaired = loads_lenient(BROKEN)
        self.assertTrue(repaired)
        dex = data["mcpServers"]["dex"]
        self.assertEqual(dex["command"], "C:\\Users\\nikit\\py.exe")  # «\\» — по-прежнему одна
        self.assertEqual(dex["args"], ["C:\\Users\\nikit\\AppData\\server.py"])  # \n не стал переводом строки
        with tempfile.TemporaryDirectory() as tmp:
            home, proj = Path(tmp) / "home", Path(tmp) / "proj"
            home.mkdir()
            proj.mkdir()
            (home / "mcp.json").write_text(BROKEN, encoding="utf-8")
            servers, problems = load_configs(proj, home)
            self.assertEqual(servers["dex"].command[1], "C:\\Users\\nikit\\AppData\\server.py")
            self.assertTrue(any(REPAIRED_NOTE in p for p in problems))
            lines = []
            run_mcp(["fix"], cwd=proj, home=home, out=lines.append)
            self.assertIn("Починен", lines[0])
            fixed = json.loads((home / "mcp.json").read_text(encoding="utf-8"))  # строгий JSON
            self.assertEqual(fixed["mcpServers"]["dex"], dex)
            _servers, problems = load_configs(proj, home)
            self.assertEqual(problems, [])

    def test_other_json_errors_still_fail(self):
        with self.assertRaises(ValueError):
            loads_lenient('{"a": 1,}')

    def test_timeout_seconds_in_luna_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, proj = Path(tmp) / "home", Path(tmp) / "proj"
            proj.mkdir()
            home.mkdir()
            (home / "mcp.json").write_text(json.dumps(
                {"mcpServers": {"long": {"command": "x", "timeout": 1200}}}), encoding="utf-8")
            (proj / ".mcp.json").write_text(json.dumps(
                {"mcpServers": {"web": {"type": "http", "url": "https://e.test", "timeout": 45000}}}),
                encoding="utf-8")
            servers, _problems = load_configs(proj, home)
            self.assertEqual(servers["long"].timeout, 1200.0)  # не 1,2 с
            self.assertEqual(servers["web"].timeout, 45.0)     # у Claude Code — миллисекунды


class CommandLineTest(unittest.TestCase):
    def test_unquoted_windows_paths_glued_back(self):
        real = {"C:\\Program Files\\nodejs\\node.exe", "G:\\My Agents\\bomj.mjs"}
        exists = real.__contains__
        line = "C:\\Program Files\\nodejs\\node.exe G:\\My Agents\\bomj.mjs --flag"
        self.assertEqual(store.split_command(line, exists),
                         ["C:\\Program Files\\nodejs\\node.exe", "G:\\My Agents\\bomj.mjs", "--flag"])
        self.assertEqual(store.split_command('"C:\\Program Files\\x.exe" -y', exists),
                         ["C:\\Program Files\\x.exe", "-y"])
        self.assertEqual(store.split_command("C:\\Program Files\\nodejs\\node.exe", exists),
                         ["C:\\Program Files\\nodejs\\node.exe"])
        self.assertEqual(store.split_command("npx -y @scope/srv", exists), ["npx", "-y", "@scope/srv"])

    def test_quote_join_roundtrip(self):
        argv = ["C:\\Program Files\\x.exe", "--a", "b c"]
        self.assertEqual(store.split_line(store.quote_join(argv)), argv)


class ImportTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.user = self.root / "user"
        (self.user / ".codex").mkdir(parents=True)
        (self.user / ".codex" / "config.toml").write_text(CODEX_TOML, encoding="utf-8")
        self.proj = self.root / "proj"
        self.proj.mkdir()
        self.home = self.root / "luna"
        self.home.mkdir()

    def test_codex_fields(self):
        if sys.version_info < (3, 11):
            self.skipTest("tomllib — с Python 3.11")
        found, problems = store.found_imports(self.proj, self.user, {})
        self.assertEqual(problems, [])
        by = {f.name: f for f in found}
        self.assertEqual(set(by), {"bomj", "dexter_windows", "board"})
        (self.user / ".claude.json").write_text(json.dumps(
            {"mcpServers": {"bomj": {"command": "node", "args": ["bomj.mjs"]}}}), encoding="utf-8")
        found, _problems = store.found_imports(self.proj, self.user, {})
        fresh = store.new_imports(store.global_path(self.home), found)
        self.assertEqual([f.source for f in fresh if f.name == "bomj"], ["codex"])  # не затрёт Codex'овый
        bomj = by["bomj"].entry
        self.assertEqual(bomj["command"], "C:\\Program Files\\nodejs\\node.exe")
        self.assertEqual(bomj["timeout"], 960.0)  # долгие задачи не оборвутся на 30 с
        self.assertEqual(bomj["env"]["HOME_HINT"], "${HOME_HINT}")  # env_vars — из окружения
        self.assertNotIn("FAR", bomj["env"])  # source = remote — не наш случай
        self.assertEqual(by["dexter_windows"].raw_name, "Dexter_windows")
        self.assertEqual(by["dexter_windows"].entry["timeout"], 60.0)  # умолчание Codex для тулов
        self.assertEqual(by["board"].entry["headers"], {"Authorization": "Bearer ${BOARD_TOKEN}"})

        path = store.global_path(self.home)
        secrets = Secrets(self.home / "secrets.json")
        self.assertEqual(store.import_state(path, by["bomj"]), "new")
        existed, moved = store.import_found(path, by["bomj"], secrets)
        self.assertFalse(existed)
        self.assertEqual(moved, ["DSH_API_KEY"])
        saved = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]["bomj"]
        self.assertEqual(saved["env"]["DSH_API_KEY"], "{{secret:mcp:bomj:DSH_API_KEY}}")
        self.assertNotIn("sk-тест", path.read_text(encoding="utf-8"))
        self.assertEqual(secrets.get("mcp:bomj:DSH_API_KEY"), "sk-тест-не-настоящий")
        self.assertEqual(store.import_state(path, by["bomj"]), "same")
        servers, _p = load_configs(self.proj, self.home)
        self.assertEqual(servers["bomj"].timeout, 960.0)

    def test_claude_code_user_and_project_servers(self):
        (self.user / ".claude.json").write_text(json.dumps({
            "numStartups": 3,
            "mcpServers": {"Blender": {"type": "stdio", "command": "uvx", "args": ["mcp-for-blender"]}},
            "projects": {str(self.proj).replace("\\", "/"): {
                "mcpServers": {"local-one": {"type": "http", "url": "https://l.test/mcp"}}},
                "/elsewhere": {"mcpServers": {"chuzhoy": {"command": "x"}}}},
        }), encoding="utf-8")
        found, _problems = store.found_imports(self.proj, self.user, {})
        names = {f.name for f in found if f.source == "claude"}
        self.assertEqual(names, {"blender", "local-one"})

    def test_cli_import_and_env(self):
        if sys.version_info < (3, 11):
            self.skipTest("tomllib — с Python 3.11")
        lines = []
        run_mcp(["import"], cwd=self.proj, home=self.home, out=lines.append,
                user_home=self.user, environ={})
        self.assertTrue(any(ln.startswith("Codex:bomj → bomj") and "новый" in ln for ln in lines))
        lines.clear()
        run_mcp(["import", "codex:Dexter_windows"], cwd=self.proj, home=self.home,
                out=lines.append, user_home=self.user, environ={})
        self.assertIn("Перенесён dexter_windows", lines[0])
        lines.clear()
        run_mcp(["env", "dexter_windows", "API_TOKEN=секрет-тест", "MODE=fast", "--pass", "PATHX"],
                cwd=self.proj, home=self.home, out=lines.append)
        text = "\n".join(lines)
        self.assertIn("API_TOKEN = в сейфе", text)
        self.assertIn("MODE = fast", text)
        self.assertIn("PATHX = из окружения Луны", text)
        self.assertNotIn("секрет-тест", (self.home / "mcp.json").read_text(encoding="utf-8"))
        run_mcp(["env", "dexter_windows", "--unset", "API_TOKEN"], cwd=self.proj, home=self.home,
                out=lines.append)
        self.assertIsNone(Secrets(self.home / "secrets.json").get("mcp:dexter_windows:API_TOKEN"))


class CliAddTest(unittest.TestCase):
    def test_add_glues_split_path_and_takes_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            exe = root / "Program Files" / "node.exe"
            exe.parent.mkdir()
            exe.write_text("", encoding="utf-8")
            home, proj = root / "home", root / "proj"
            proj.mkdir()
            head, tail = str(exe).split(" ", 1)  # как оболочка режет путь без кавычек
            lines = []
            run_mcp(["add", "bomj", "--env", "DSH_MCP_PROFILE=code", "--timeout", "960",
                     "--", head, tail, "agent.mjs"], cwd=proj, home=home, out=lines.append)
            entry = json.loads((home / "mcp.json").read_text(encoding="utf-8"))["mcpServers"]["bomj"]
            self.assertEqual(entry["command"], str(exe))
            self.assertEqual(entry["args"], ["agent.mjs"])
            self.assertEqual(entry["env"], {"DSH_MCP_PROFILE": "code"})
            self.assertEqual(entry["timeout"], 960.0)


class McpPultTest(unittest.TestCase):
    def test_add_env_test_toggle_delete(self):
        app = make_app(self)
        app.submit_text("/mcp")
        self.assertEqual(app._picker_kind, "mcpult")
        app.handle_key(key("char", "+"))
        _type(app, "Fake")  # заглавные нельзя — спросит ещё раз с подсказкой
        self.assertIn("fake", app.picker._input_text)
        app.handle_key(key("enter"))
        _type(app, store.quote_join(FAKE_CMD))
        self.assertEqual(app._mcp_pult.screen, "server")
        path = Path(app._data_dir().root) / "mcp.json"
        entry = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]["fake"]
        self.assertEqual([entry["command"]] + entry["args"], FAKE_CMD)

        _pick(app, "vars")
        _pick(app, "addvar")
        _type(app, "PYTHONPATH=" + str(ROOT))
        _pick(app, "addvar")
        _type(app, "SERVICE_TOKEN")
        self.assertTrue(app.picker._input_secret)  # ключ — скрытым полем
        _type(app, "токен-тест")
        saved = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]["fake"]["env"]
        self.assertEqual(saved["SERVICE_TOKEN"], "{{secret:mcp:fake:SERVICE_TOKEN}}")
        self.assertEqual(Secrets(app._data_dir().secrets).get("mcp:fake:SERVICE_TOKEN"), "токен-тест")
        app._route_picker_action(("close",))
        self.assertEqual(app._mcp_pult.screen, "server")

        _pick(app, "test")
        self.assertTrue(_wait(lambda: "работает" in app._mcp_pult.tests.get("fake", "")),
                        app._mcp_pult.tests)

        from luna.tools import registry

        before = registry._MCP_GENERATION
        _pick(app, "toggle")
        self.assertGreater(registry._MCP_GENERATION, before)
        self.assertIs(json.loads(path.read_text(encoding="utf-8"))["mcpServers"]["fake"]["enabled"], False)

        _pick(app, "delete")
        app.handle_key(key("enter"))
        self.assertNotIn("fake", json.loads(path.read_text(encoding="utf-8"))["mcpServers"])
        self.assertIsNone(Secrets(app._data_dir().secrets).get("mcp:fake:SERVICE_TOKEN"))
        self.assertEqual(app._mcp_pult.screen, "main")

    def test_import_screen_and_fix(self):
        if sys.version_info < (3, 11):
            self.skipTest("tomllib — с Python 3.11")
        app = make_app(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        user = Path(tmp.name)
        (user / ".codex").mkdir()
        (user / ".codex" / "config.toml").write_text(CODEX_TOML, encoding="utf-8")
        path = Path(app._data_dir().root) / "mcp.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(BROKEN, encoding="utf-8")
        app.open_mcp_picker()
        app._mcp_pult.user_home, app._mcp_pult.environ = user, {}
        self.assertTrue(any(i.key == "fix" for i in app.picker.items))
        _pick(app, "fix")
        json.loads(path.read_text(encoding="utf-8"))
        self.assertFalse(any(i.key == "fix" for i in app.picker.items))

        app.handle_key(key("char", "i"))
        self.assertEqual(app._mcp_pult.screen, "import")
        app.handle_key(key("char", "a"))
        servers = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]
        self.assertEqual(set(servers), {"dex", "bomj", "dexter_windows", "board"})
        self.assertFalse(any(i.key == "all" for i in app.picker.items))


if __name__ == "__main__":
    unittest.main()
