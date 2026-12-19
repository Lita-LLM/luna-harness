"""Команда `luna mcp`: list / add / env / import / remove / test / fix.

Без аргументов `luna mcp` открывает пульт MCP (то же, что /mcp в чате).
add, env и import пишут в глобальный LUNA_HOME/mcp.json (проектный
.luna/mcp.json и совместимые .mcp.json / opencode.json читаются, но отсюда
не правятся). Значения с именем вроде KEY/TOKEN/SECRET уходят в сейф
~/.luna/secrets.json, в конфиге — ссылка {{secret:…}} (см. mcp/store.py).
"""

from __future__ import annotations

from pathlib import Path

from ..core.errors import HumanError
from ..core.paths import luna_home
from ..core.secrets import Secrets
from ..core.stdio import ensure_utf8_stdio
from . import store
from .manager import Manager, load_configs

USAGE = ("Нужно: luna mcp (пульт) | list | add <имя> [--env ИМЯ=знач] [--cwd папка] [--timeout сек] "
         "-- <команда …> | add <имя> --url <адрес> [--header ИМЯ=знач] | env <имя> [ИМЯ=знач …] "
         "[--pass ИМЯ] [--unset ИМЯ] | import [имя …|--all] | remove <имя> | test <имя> | fix")


def _secrets(home: Path) -> Secrets:
    return Secrets(home / "secrets.json")


def _cmd_list(cwd: Path, home: Path, out) -> int:
    manager = Manager(cwd=cwd, home=home)
    servers = manager.configs()
    if not servers:
        out("MCP-серверы не настроены.")
        out("Пульт: luna mcp (или /mcp в чате) — добавить, перенести из Codex/Claude, env.")
        out("Читаются также .luna/mcp.json и .mcp.json проекта и раздел mcp из opencode.json.")
    for cfg in servers:
        state = "включён" if cfg.enabled else "выключен"
        cached = manager.cached_tools(cfg.name)
        tools_text = "тулов: " + (str(len(cached)) if cached is not None else "— (ещё не открывался)")
        line = cfg.name + "  " + cfg.transport + "  " + state + "  " + tools_text + "  [" + cfg.source + "]"
        out(line)
        if cfg.transport == "stdio":
            out("    команда: " + store.quote_join(cfg.command))
        elif cfg.url:
            out("    адрес: " + cfg.url)
        values = cfg.env if cfg.transport == "stdio" else cfg.headers
        if values:
            out("    " + ("env" if cfg.transport == "stdio" else "заголовки") + ": " + ", ".join(sorted(values)))
        if cfg.note:
            out("    " + cfg.note)
    for problem in manager.problems:
        out("Внимание: " + problem)
    return 0


def _take_options(tail: list, allowed: tuple) -> tuple:
    """Опции до «--»: (словарь опций со списками значений, остаток после «--» или None)."""
    opts: dict = {}
    i = 0
    while i < len(tail):
        word = tail[i]
        if word == "--":
            return opts, tail[i + 1:]
        if word in allowed and i + 1 < len(tail):
            opts.setdefault(word, []).append(tail[i + 1])
            i += 2
            continue
        raise HumanError("usage", "Непонятно: " + word, USAGE)
    return opts, None


def _cmd_add(rest: list, home: Path, out) -> int:
    if not rest:
        raise HumanError("usage", USAGE, "")
    name = store.check_name(rest[0])
    opts, argv = _take_options(rest[1:], ("--url", "--env", "--header", "--cwd", "--timeout"))
    urls = opts.get("--url") or []
    entry: dict = {}
    if argv and not urls:
        # PowerShell и cmd режут «C:\Program Files\…» без кавычек на два слова —
        # склеиваем обратно, если такой файл есть.
        argv = store.join_paths(argv)
        entry = {"command": argv[0], "args": argv[1:]}
    elif len(urls) == 1 and argv is None:
        entry = {"type": "http", "url": urls[0]}
    else:
        raise HumanError("usage", "Нужно: luna mcp add <имя> -- <команда …> или "
                                  "luna mcp add <имя> --url <адрес>", USAGE)
    if opts.get("--cwd"):
        entry["cwd"] = opts["--cwd"][-1]
    if opts.get("--timeout"):
        try:
            entry["timeout"] = float(opts["--timeout"][-1])
        except ValueError:
            raise HumanError("usage", "Таймаут — число секунд: " + opts["--timeout"][-1], "") from None
    path = store.global_path(home)
    existed = store.put(path, name, entry)
    vault = []
    for section, flag in (("env", "--env"), ("headers", "--header")):
        for pair in opts.get(flag) or []:
            var, value = store.parse_pair(pair)
            if store.set_var(path, name, section, var, value, _secrets(home)):
                vault.append(var)
    out(("Обновлён" if existed else "Добавлен") + " MCP-сервер " + name + " в " + str(path))
    if vault:
        out("В сейф (в конфиге ссылка): " + ", ".join(vault))
    out("Проверка: luna mcp test " + name)
    return 0


def _cmd_env(rest: list, home: Path, out) -> int:
    if not rest:
        raise HumanError("usage", "Нужно: luna mcp env <имя> [ИМЯ=значение …] [--pass ИМЯ] [--unset ИМЯ]", "")
    name = store.check_name(rest[0])
    path = store.global_path(home)
    entry = store.get_entry(path, name)
    if entry is None:
        raise HumanError("mcp_missing", "Нет такого MCP-сервера в " + str(path) + ": " + name,
                         "Переменные правятся у серверов из своего mcp.json; список: luna mcp list.")
    section = "headers" if entry.get("url") else "env"
    words = rest[1:]
    secrets = _secrets(home)
    i = 0
    while i < len(words):
        word = words[i]
        if word in ("--pass", "--unset") and i + 1 < len(words):
            var = words[i + 1]
            if word == "--pass":
                store.set_var(path, name, section, var, "${" + var + "}", secrets)
                out(var + " — из окружения Луны")
            else:
                store.set_var(path, name, section, var, None, secrets)
                out(var + " — убрана")
            i += 2
            continue
        var, value = store.parse_pair(word)
        to_vault = store.set_var(path, name, section, var, value, secrets)
        out(var + (" — в сейф, в конфиге ссылка" if to_vault else " — задана"))
        i += 1
    entry = store.get_entry(path, name) or {}
    values = entry.get(section) or {}
    title = "Заголовки " if section == "headers" else "Переменные окружения "
    out(title + name + ":" + ("" if values else " нет"))
    for var in sorted(values):
        out("  " + var + " = " + store.show_value(var, values[var]))
    return 0


def _cmd_import(rest: list, cwd: Path, home: Path, out, user_home=None, environ=None) -> int:
    found, problems = store.found_imports(cwd, user_home, environ)
    path = store.global_path(home)
    for problem in problems:
        out("Внимание: " + problem)
    if not found:
        out("В Codex, Claude Code, Claude Desktop и Cursor MCP-серверов не нашлось.")
        return 0
    if not rest:
        for item in found:
            state = {"new": "новый", "same": "уже перенесён",
                     "differs": "есть, но другой — перенос заменит"}[store.import_state(path, item)]
            out(item.label + ":" + item.raw_name + " → " + item.name + "  (" + state + ")")
            out("    " + store.describe(item.entry))
        out("Перенести: luna mcp import <имя> … (или источник:имя, например codex:bomj); все новые: --all")
        return 0
    if rest == ["--all"]:
        chosen = store.new_imports(path, found)
    else:
        chosen = []
        for word in rest:
            source, _sep, wanted = word.rpartition(":")
            matches = [f for f in found if wanted in (f.name, f.raw_name)
                       and (not source or source == f.source)]
            if not matches:
                raise HumanError("mcp_missing", "Не нашёл для переноса: " + word,
                                 "Список: luna mcp import.")
            chosen.append(matches[0])  # порядок источников: Codex, Claude Code, Desktop, Cursor
    for item in chosen:
        existed, moved = store.import_found(path, item, _secrets(home))
        out(("Заменён" if existed else "Перенесён") + " " + item.name + " из " + item.label
            + (" · в сейф: " + ", ".join(moved) if moved else ""))
    if not chosen:
        out("Новых серверов для переноса нет.")
    return 0


def _cmd_remove(name: str, cwd: Path, home: Path, out) -> int:
    store.check_name(name)
    for path in (store.global_path(home), store.project_path(cwd)):
        if path.exists() and store.remove(path, name, _secrets(home)):
            out("Удалён MCP-сервер " + name + " из " + str(path))
            return 0
    servers, _problems = load_configs(cwd, home)
    if name in servers:
        raise HumanError("mcp_config", "Сервер " + name + " описан в совместимом файле (" +
                         servers[name].source + ")",
                         "Это конфиг другого инструмента (.mcp.json или opencode.json); удали запись там вручную.")
    raise HumanError("mcp_missing", "Нет такого MCP-сервера: " + name, "Список: luna mcp list.")


def _cmd_fix(cwd: Path, home: Path, out) -> int:
    fixed = [p for p in (store.global_path(home), store.project_path(cwd)) if store.repair(p)]
    for path in fixed:
        out("Починен " + str(path) + ": пути Windows записаны с двойными \\")
    if not fixed:
        out("Чинить нечего: лунные mcp.json читаются строго.")
    return 0


def _cmd_test(name: str, cwd: Path, home: Path, out) -> int:
    manager = Manager(cwd=cwd, home=home)
    try:
        cfg = manager.get_config(name)
        definitions = manager.list_tools(name)
        client = manager.connect(name)
        info = client.info or {}
        label = str(info.get("name") or "?") + " " + str(info.get("version") or "")
        out("Сервер " + name + " (" + cfg.transport + "): подключён, протокол " +
            str(client.version) + ", сервер: " + label.strip())
        out("Тулов: " + str(len(definitions)))
        for definition in definitions:
            text = str(definition.get("description") or "").strip()
            out("  " + definition["name"] + (" — " + text[:120] if text else ""))
        return 0
    finally:
        manager.close()


def run_mcp(argv: list, *, cwd=None, home=None, out=None, user_home=None, environ=None) -> int:
    """user_home/environ — где искать чужие конфиги для import (тесты подменяют)."""
    ensure_utf8_stdio()
    stream = out or print
    cwd = Path(cwd) if cwd is not None else Path.cwd()
    home = Path(home) if home is not None else luna_home()
    if not argv:
        raise HumanError("usage", USAGE, "")
    action, rest = argv[0], argv[1:]
    if action == "list":
        return _cmd_list(cwd, home, stream)
    if action == "add":
        return _cmd_add(rest, home, stream)
    if action == "env":
        return _cmd_env(rest, home, stream)
    if action == "import":
        return _cmd_import(rest, cwd, home, stream, user_home, environ)
    if action == "fix":
        return _cmd_fix(cwd, home, stream)
    if action == "remove":
        if len(rest) != 1:
            raise HumanError("usage", "Нужно: luna mcp remove <имя>", "")
        return _cmd_remove(rest[0], cwd, home, stream)
    if action == "test":
        if len(rest) != 1:
            raise HumanError("usage", "Нужно: luna mcp test <имя>", "")
        return _cmd_test(rest[0], cwd, home, stream)
    raise HumanError("usage", USAGE, "")
