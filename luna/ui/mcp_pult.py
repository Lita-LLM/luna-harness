"""Пульт MCP (/mcp, `luna mcp`): серверы без ручной правки JSON.

Экраны одной выбиралки чата:
  main    — все серверы из конфигов, добавить, перенести, панель MCP;
  server  — карточка: команда, аргументы, env, папка, таймаут, вкл/выкл,
            проверка, удалить (чужие файлы — только чтение и «перенести к себе»);
  vars    — переменные окружения (stdio) или заголовки (http);
  import  — серверы из Codex, Claude Code, Claude Desktop и Cursor.

Пишет только лунный LUNA_HOME/mcp.json и .luna/mcp.json проекта (mcp/store.py).
Значения с именем вроде KEY/TOKEN вводятся скрытым полем и уходят в сейф.
Проверка сервера — в фоне: экран не замирает, пока сервер стартует.
"""

from __future__ import annotations

import threading
from pathlib import Path

from ..core.errors import HumanError
from ..mcp import store
from .picker import PickerItem

KIND = "mcpult"
FILE_LABELS = {"LUNA_HOME/mcp.json": "global", ".luna/mcp.json": "project"}


class McpPult:
    def __init__(self, app):
        self.app = app
        self.screen = "main"
        self.current = ""          # имя сервера карточки
        self.found: list = []      # находки импорта (перечитываются при входе)
        self.found_problems: list = []
        self.tests: dict = {}      # имя → итог последней проверки
        self.user_home = None      # где искать чужие конфиги (None — домашняя папка; тесты подменяют)
        self.environ = None

    # --- окружение ---------------------------------------------------------

    def home(self) -> Path:
        return Path(self.app._data_dir().root)

    def cwd(self) -> Path:
        return Path(str(getattr(self.app, "cwd", "") or "."))

    def secrets(self):
        from ..core.secrets import Secrets

        return Secrets(self.app._data_dir().secrets)

    def _note(self, text: str) -> None:
        from .chat import Entry

        self.app._add(Entry("notice", text=text))

    def _error(self, exc: Exception) -> None:
        if isinstance(exc, HumanError):
            text = exc.title + (" — " + exc.hint if exc.hint else "")
        else:
            text = str(exc)
        self._note("MCP: " + text)

    def _servers(self) -> tuple:
        from ..mcp.manager import load_configs

        try:
            return load_configs(self.cwd(), self.home())
        except Exception as exc:  # noqa: BLE001 — битый конфиг не роняет экран
            return {}, ["не вышло прочитать конфиги: " + str(exc)]

    def _file_of(self, cfg) -> Path | None:
        """Лунный файл сервера или None (чужой формат — только чтение)."""
        where = FILE_LABELS.get(getattr(cfg, "source", "") or "")
        if where == "global":
            return store.global_path(self.home())
        if where == "project":
            return store.project_path(self.cwd())
        return None

    def _changed(self) -> None:
        from ..tools.registry import request_mcp_reload

        request_mcp_reload()  # живой агент перечитает конфиги при следующем вызове тулов

    # --- показ -------------------------------------------------------------

    def _refresh(self) -> None:
        if self.app.picker is not None and self.app._picker_kind == KIND:
            title, items, hint = self._screen_data()
            self.app.picker.title = title
            self.app.picker.set_items(items)
            self.app.picker.hint = hint
            self.app.picker.extra = self._extra()
            self.app._last_change = self.app._clock()

    def _show(self, screen: str) -> None:
        self.screen = screen
        title, items, hint = self._screen_data()
        self.app._open_picker(KIND, title, items, hint=hint, preview_lines=0,
                              extra=self._extra())
        self.app._last_change = self.app._clock()

    def _extra(self) -> dict:
        if self.screen == "main":
            return {"+": "add", "i": "import", "t": "toggle"}
        if self.screen == "vars":
            return {"d": "delvar"}
        if self.screen == "import":
            return {"a": "all"}
        return {}

    def open(self) -> None:
        self._show("main")

    def _screen_data(self):
        return getattr(self, "_scr_" + self.screen)()

    # --- экраны --------------------------------------------------------------

    def _scr_main(self):
        servers, problems = self._servers()
        items = []
        for problem in problems:
            if store_repairable(problem):
                items.append(PickerItem(key="fix", title="⚠ " + problem.split(" — ")[0],
                                        detail="Enter — починить: переписать пути с двойными \\"))
            else:
                items.append(PickerItem(key="", title="! " + problem))
        for name in sorted(servers):
            cfg = servers[name]
            bits = [cfg.transport, cfg.source or "?", "включён" if cfg.enabled else "выключен"]
            if name in self.tests:
                bits.append(self.tests[name])
            items.append(PickerItem(key="s:" + name, title=name,
                                    detail=" · ".join(bits),
                                    mark="●" if cfg.enabled else "×", payload=cfg))
        if not servers:
            items.append(PickerItem(key="", title="MCP-серверов пока нет",
                                    detail="добавь (+) или перенеси из Codex/Claude (i)"))
        items += [
            PickerItem(key="add", title="＋ Добавить сервер",
                       detail="команда целиком или адрес http(s)://…"),
            PickerItem(key="import", title="⇣ Перенести из Codex, Claude, Cursor",
                       detail="с командой, env и таймаутами; ключи — в сейф"),
            PickerItem(key="panel", title="◫ Панель MCP",
                       detail="серверы и вызовы этой сессии сбоку"),
        ]
        return ("MCP-серверы", items,
                "Enter — открыть · + — добавить · i — перенести · t — вкл/выкл · "
                "печатай — поиск · Esc — закрыть")

    def _cfg(self):
        servers, _problems = self._servers()
        return servers.get(self.current)

    def _scr_server(self):
        cfg = self._cfg()
        if cfg is None:
            return ("MCP: " + self.current, [PickerItem(key="back", title="← Сервера больше нет")],
                    "Esc — назад")
        path = self._file_of(cfg)
        items = []
        test = self.tests.get(cfg.name, "")
        if path is None:
            items.append(PickerItem(key="", title="Из " + (cfg.source or "чужого файла")
                                    + " — здесь только чтение",
                                    detail=store.quote_join(cfg.command) if cfg.command else cfg.url))
            items.append(PickerItem(key="copy", title="⇢ Перенести в свой mcp.json",
                                    detail="копия в LUNA_HOME/mcp.json, дальше правится здесь"))
            items.append(PickerItem(key="test", title="✓ Проверить", detail=test or
                                    "запустить и показать тулы"))
            items.append(PickerItem(key="back", title="← Назад"))
            return ("MCP: " + cfg.name, items, "Enter — действие · Esc — назад")
        entry = store.get_entry(path, cfg.name) or {}
        if cfg.transport == "http" or entry.get("url"):
            items.append(PickerItem(key="url", title="Адрес: " + (cfg.url or "—"),
                                    detail="Enter — изменить"))
            items.append(PickerItem(key="vars", title="Заголовки: " + _count(entry.get("headers")),
                                    detail=", ".join(sorted(entry.get("headers") or {}))
                                    or "например Authorization — ключ уйдёт в сейф"))
        else:
            argv = cfg.command or [""]
            items.append(PickerItem(key="cmd", title="Команда: " + (argv[0] or "—"),
                                    detail="Enter — изменить (можно вставить строку целиком)"))
            items.append(PickerItem(key="args", title="Аргументы: " + (store.quote_join(argv[1:]) or "—"),
                                    detail="Enter — изменить; пути с пробелами — в кавычках"))
            items.append(PickerItem(key="vars", title="Переменные окружения: " + _count(entry.get("env")),
                                    detail=", ".join(sorted(entry.get("env") or {}))
                                    or "Enter — добавить; ключи уйдут в сейф"))
            items.append(PickerItem(key="cwd", title="Рабочая папка: " + (cfg.cwd or "папка проекта"),
                                    detail="Enter — изменить; пусто — папка проекта"))
        items.append(PickerItem(key="timeout", title="Таймаут: " + _secs(cfg.timeout),
                                detail="сколько ждать ответа на любой запрос, в секундах"))
        items.append(PickerItem(key="toggle", title=("Включён" if cfg.enabled else "Выключен"),
                                detail="Enter — " + ("выключить" if cfg.enabled else "включить")))
        items.append(PickerItem(key="test", title="✓ Проверить",
                                detail=test or "запустить и показать тулы"))
        items.append(PickerItem(key="delete", title="✕ Удалить сервер", detail=str(path)))
        items.append(PickerItem(key="back", title="← Назад"))
        return ("MCP: " + cfg.name + " · " + cfg.source, items, "Enter — действие · Esc — назад")

    def _section(self) -> str:
        cfg = self._cfg()
        return "headers" if cfg is not None and cfg.transport == "http" else "env"

    def _scr_vars(self):
        cfg = self._cfg()
        path = self._file_of(cfg) if cfg is not None else None
        section = self._section()
        entry = (store.get_entry(path, self.current) if path is not None else None) or {}
        values = entry.get(section) or {}
        items = []
        for var in sorted(values):
            items.append(PickerItem(key="v:" + var, title=var,
                                    detail=store.show_value(var, values[var])))
        noun = "заголовок" if section == "headers" else "переменную"
        items.append(PickerItem(key="addvar", title="＋ Добавить " + noun,
                                detail="имя, потом значение; KEY/TOKEN/SECRET — скрыто и в сейф"))
        if section == "env":
            items.append(PickerItem(key="pass", title="⇢ Передать из окружения Луны",
                                    detail="значение возьмётся из переменной окружения при запуске"))
        items.append(PickerItem(key="back", title="← Назад"))
        title = ("Заголовки " if section == "headers" else "Переменные окружения ") + self.current
        return (title, items, "Enter — изменить · d — удалить · Esc — назад")

    def _scr_import(self):
        path = store.global_path(self.home())
        items = []
        for problem in self.found_problems:
            items.append(PickerItem(key="", title="! " + problem))
        marks = {"new": "＋", "same": "=", "differs": "≠"}
        words = {"new": "новый", "same": "уже перенесён", "differs": "есть, но другой — Enter заменит"}
        try:
            fresh = len(store.new_imports(path, self.found))
        except HumanError:
            fresh = 0
        for idx, found in enumerate(self.found):
            try:
                state = store.import_state(path, found)
            except HumanError:
                state = "new"
            items.append(PickerItem(key="f:" + str(idx), title=found.name + "  ← " + found.label,
                                    detail=store.describe(found.entry) + " · " + words[state],
                                    mark=marks[state], payload=found))
        if not self.found:
            items.append(PickerItem(key="", title="Ничего не нашлось",
                                    detail="смотрел ~/.codex/config.toml, ~/.claude.json, "
                                           "Claude Desktop, ~/.cursor/mcp.json"))
        elif fresh:
            items.append(PickerItem(key="all", title="⇣ Перенести все новые (" + str(fresh) + ")"))
        items.append(PickerItem(key="back", title="← Назад"))
        return ("Перенести MCP-серверы", items, "Enter — перенести · a — все новые · Esc — назад")

    # --- действия ------------------------------------------------------------

    def on_action(self, action) -> bool:
        kind = action[0]
        try:
            if kind == "close":
                if self.screen == "main":
                    self.app.picker = None
                elif self.screen == "vars":
                    self._show("server")
                else:
                    self._show("main")
                return True
            if kind == "action":
                return self._extra_action(action[1], action[2])
            if kind == "input":
                return self._input(action[1], action[2])
            if kind == "confirmed":
                return self._confirmed(action[1])
            if kind != "pick" or action[1] is None or not action[1].key:
                return True
            key = action[1].key
            if key == "back":
                return self.on_action(("close",))
            return getattr(self, "_pick_" + self.screen)(key, action[1])
        except HumanError as exc:
            self._error(exc)
            self._refresh()
            return True

    def _extra_action(self, name: str, item) -> bool:
        if name == "add":
            self._ask_new()
        elif name == "import":
            self._open_import()
        elif name == "toggle" and item is not None and item.key.startswith("s:"):
            self._toggle(item.key[2:])
        elif name == "delvar" and item is not None and item.key.startswith("v:"):
            self._set_var(item.key[2:], None)
        elif name == "all":
            self._pick_import("all", None)
        return True

    def _pick_main(self, key: str, item) -> bool:
        if key.startswith("s:"):
            self.current = key[2:]
            self._show("server")
        elif key == "add":
            self._ask_new()
        elif key == "import":
            self._open_import()
        elif key == "fix":
            fixed = [p for p in (store.global_path(self.home()), store.project_path(self.cwd()))
                     if store.repair(p)]
            self._note("Починен " + ", ".join(map(str, fixed)) if fixed else "Чинить нечего.")
            self._changed()
            self._refresh()
        elif key == "panel":
            self.app.picker = None
            self.app.toggle_panel("mcp")
        return True

    def _pick_server(self, key: str, item) -> bool:
        cfg = self._cfg()
        if cfg is None:
            self._show("main")
            return True
        picker = self.app.picker
        path = self._file_of(cfg)
        if key == "test":
            self._test(cfg.name)
        elif key == "copy":
            self._copy_to_own(cfg)
        elif path is None:
            return True
        elif key == "cmd":
            picker.ask_input("Команда (путь к программе или строка целиком): ", ("cmd", cfg.name),
                             initial=(cfg.command or [""])[0])
        elif key == "args":
            picker.ask_input("Аргументы: ", ("args", cfg.name),
                             initial=store.quote_join(cfg.command[1:]))
        elif key == "url":
            picker.ask_input("Адрес http(s)://…: ", ("url", cfg.name), initial=cfg.url)
        elif key == "cwd":
            picker.ask_input("Рабочая папка (пусто — папка проекта): ", ("cwd", cfg.name),
                             initial=cfg.cwd)
        elif key == "timeout":
            picker.ask_input("Таймаут, секунд: ", ("timeout", cfg.name),
                             initial=_secs(cfg.timeout).split()[0])
        elif key == "vars":
            self._show("vars")
        elif key == "toggle":
            self._toggle(cfg.name)
        elif key == "delete":
            picker.ask_confirm("Удалить " + cfg.name + " из " + str(path) + "? Enter — да",
                               ("delete", cfg.name))
        return True

    def _pick_vars(self, key: str, item) -> bool:
        picker = self.app.picker
        if key.startswith("v:"):
            self._ask_value(key[2:])
        elif key == "addvar":
            picker.ask_input("Имя (можно сразу ИМЯ=значение): ", ("var_name", self.current))
        elif key == "pass":
            picker.ask_input("Какую переменную окружения передать серверу: ",
                             ("var_pass", self.current))
        return True

    def _pick_import(self, key: str, item) -> bool:
        path = store.global_path(self.home())
        if key == "all":
            chosen = store.new_imports(path, self.found)
        elif key.startswith("f:"):
            chosen = [self.found[int(key[2:])]]
        else:
            return True
        for found in chosen:
            existed, moved = store.import_found(path, found, self.secrets())
            self._note(("Заменён " if existed else "Перенесён ") + found.name + " из " + found.label
                       + (" · в сейф: " + ", ".join(moved) if moved else "")
                       + " — проверь: /mcp → " + found.name + " → Проверить")
        if chosen:
            self._changed()
        self._refresh()
        return True

    def _input(self, text: str, ctx) -> bool:
        if ctx is None:
            return True
        what, name = ctx
        if what == "new_name":
            if not text:
                return True
            try:
                store.check_name(text)
            except HumanError:
                self.app.picker.ask_input("Имя — строчная латиница, цифры, _ и -, до 20 знаков: ",
                                          ("new_name", None), initial=store.suggest_name(text))
                return True
            self.app.picker.ask_input("Команда целиком или адрес http(s)://… для " + text + ": ",
                                      ("new_cmd", text))
            return True
        if what == "new_cmd":
            if not text:
                return True
            entry = ({"type": "http", "url": text} if text.startswith(("http://", "https://"))
                     else _command_entry(text))
            existed = store.put(store.global_path(self.home()), name, entry)
            self._note(("Обновлён" if existed else "Добавлен") + " MCP-сервер " + name
                       + " — переменные окружения и проверка в его карточке.")
            self._changed()
            self.current = name
            self._show("server")
            return True
        if what in ("var_name", "var_pass"):
            if not text:
                return True
            var, sep, value = text.partition("=")
            var = var.strip()
            store.check_var(self._section(), var)
            if what == "var_pass":
                self._set_var(var, "${" + var + "}")
            elif sep:
                self._set_var(var, value)
            else:
                self._ask_value(var)
            return True
        if what == "var_value":
            self._set_var(name, text)
            return True
        path = store.global_path(self.home())
        cfg = self._cfg()
        if cfg is not None and self._file_of(cfg) is not None:
            path = self._file_of(cfg)
        if what == "cmd" and text:
            argv = store.split_command(text)

            def change(entry):
                entry["command"] = argv[0]
                if len(argv) > 1:
                    entry["args"] = argv[1:]
            store.update(path, name, change)
        elif what == "args":
            argv = store.join_paths(store.split_line(text))
            store.update(path, name, lambda e: e.__setitem__("args", argv) if argv else e.pop("args", None))
        elif what == "url" and text:
            store.update(path, name, lambda e: e.__setitem__("url", text))
        elif what == "cwd":
            store.update(path, name, lambda e: e.__setitem__("cwd", text) if text else e.pop("cwd", None))
        elif what == "timeout" and text:
            try:
                seconds = float(text.replace(",", "."))
            except ValueError:
                self._note("Таймаут — число секунд, например 120.")
                return True
            store.update(path, name, lambda e: e.__setitem__("timeout", seconds))
        else:
            return True
        self._changed()
        self._refresh()
        return True

    def _confirmed(self, action) -> bool:
        if not action:
            return True
        what, name = action
        if what == "delete":
            cfg = self._cfg()
            path = self._file_of(cfg) if cfg is not None else None
            if path is not None and store.remove(path, name, self.secrets()):
                self._note("MCP-сервер " + name + " удалён из " + str(path))
                self.tests.pop(name, None)
                self._changed()
            self._show("main")
        return True

    # --- помощники ---------------------------------------------------------------

    def _ask_new(self) -> None:
        if self.screen != "main":
            self._show("main")
        self.app.picker.ask_input("Имя нового сервера (латиница, например github): ",
                                  ("new_name", None))

    def _open_import(self) -> None:
        try:
            self.found, self.found_problems = store.found_imports(self.cwd(), self.user_home,
                                                                  self.environ)
        except Exception as exc:  # noqa: BLE001 — чужой конфиг не роняет пульт
            self.found, self.found_problems = [], ["не вышло поискать: " + str(exc)]
        self._show("import")

    def _ask_value(self, var: str) -> None:
        secret = store.looks_secret(var)
        prompt = "Значение " + var + (" (скрыто, уйдёт в сейф): " if secret else ": ")
        initial = ""
        if not secret:
            cfg = self._cfg()
            path = self._file_of(cfg) if cfg is not None else None
            entry = (store.get_entry(path, self.current) if path is not None else None) or {}
            current = (entry.get(self._section()) or {}).get(var)
            initial = "" if current is None or store.is_ref(current) else str(current)
        self.app.picker.ask_input(prompt, ("var_value", var), initial=initial, secret=secret)

    def _set_var(self, var: str, value) -> None:
        cfg = self._cfg()
        path = self._file_of(cfg) if cfg is not None else None
        if path is None:
            return
        to_vault = store.set_var(path, self.current, self._section(), var, value, self.secrets())
        if value is None:
            self._note(var + " убрана у " + self.current)
        elif to_vault:
            self._note(var + " — в сейф, в конфиге ссылка.")
        self._changed()
        self._refresh()

    def _toggle(self, name: str) -> None:
        servers, _problems = self._servers()
        cfg = servers.get(name)
        path = self._file_of(cfg) if cfg is not None else None
        if path is None:
            self._note("Сервер из " + (getattr(cfg, "source", "") or "чужого конфига")
                       + " отсюда не переключаю: перенеси его к себе или поправь enabled там.")
            return
        enabled = not cfg.enabled

        def change(entry):
            if enabled:
                entry.pop("enabled", None)
            else:
                entry["enabled"] = False
        store.update(path, name, change)
        self._changed()
        self._note("MCP-сервер " + name + (" включён" if enabled else " выключен")
                   + " — сервер перезапустится при следующем вызове тулов.")
        self._refresh()

    def _copy_to_own(self, cfg) -> None:
        entry: dict = {}
        if cfg.transport == "http":
            entry = {"type": "http", "url": cfg.url}
            if cfg.headers:
                entry["headers"] = dict(cfg.headers)
        else:
            entry = {"command": cfg.command[0]}
            if cfg.command[1:]:
                entry["args"] = list(cfg.command[1:])
            if cfg.env:
                entry["env"] = dict(cfg.env)
            if cfg.cwd:
                entry["cwd"] = cfg.cwd
        entry["timeout"] = cfg.timeout
        if not cfg.enabled:
            entry["enabled"] = False
        store.put(store.global_path(self.home()), cfg.name, entry)
        self._note("Копия " + cfg.name + " в LUNA_HOME/mcp.json"
                   + (" — проектный " + cfg.source + " всё ещё сильнее, удали запись там."
                      if cfg.source != "LUNA_HOME/mcp.json" else ""))
        self._changed()
        self._refresh()

    def _test(self, name: str) -> None:
        from ..mcp.manager import Manager

        self.tests[name] = "проверяю…"
        self._refresh()

        def work():
            manager = None
            try:
                manager = Manager(cwd=self.cwd(), home=self.home(), secrets=self.secrets())
                tools = manager.list_tools(name)
                names = [str(t.get("name")) for t in tools]
                text = "работает, тулов " + str(len(names))
                if names:
                    text += ": " + ", ".join(names[:6]) + (" …" if len(names) > 6 else "")
            except HumanError as exc:
                text = "не вышло: " + exc.title + (" (" + exc.detail[:120] + ")" if exc.detail else "")
            except Exception as exc:  # noqa: BLE001 — показать, не падать
                text = "не вышло: " + str(exc)[:160]
            finally:
                if manager is not None:
                    manager.close()
            self.tests[name] = text
            self._note("MCP " + name + ": " + text)
            self._refresh()

        threading.Thread(target=work, daemon=True).start()


def store_repairable(problem: str) -> bool:
    from ..mcp.manager import REPAIRED_NOTE

    return REPAIRED_NOTE in problem and problem.split(":")[0] in FILE_LABELS


def _command_entry(text: str) -> dict:
    argv = store.split_command(text)
    entry = {"command": argv[0]}
    if argv[1:]:
        entry["args"] = argv[1:]
    return entry


def _count(values) -> str:
    return str(len(values)) if values else "нет"


def _secs(value) -> str:
    value = float(value or 0)
    return (str(int(value)) if value == int(value) else str(value)) + " с"
