"""Свои MCP-конфиги Луны: правка без ручной возни с JSON.

Общий слой для `luna mcp …` и пульта MCP в чате (/mcp): добавить,
поправить, удалить сервер, переменные окружения и заголовки, импорт из
Codex, Claude Code, Claude Desktop и Cursor.

Пишем только лунные файлы (LUNA_HOME/mcp.json и .luna/mcp.json проекта);
чужие форматы читаем, но не перезаписываем: у них свои хозяева.
Значения с именем вроде KEY/TOKEN/SECRET открытым текстом в конфиг не
попадают: уходят в сейф, а в конфиге остаётся ссылка
{{secret:mcp:<сервер>:<ИМЯ>}}.
"""

from __future__ import annotations

import copy
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

from ..core.errors import HumanError
from ..core.fsutil import atomic_write_text
from .manager import ENV_REF, NAME_RE, SECRET_REF, loads_lenient

SECRETISH = re.compile(r"KEY|TOKEN|SECRET|PASSW|AUTH|BEARER|COOKIE|CREDENTIAL|PRIVATE", re.I)
ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
HEADER_NAME_RE = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]{1,64}")
SECTIONS = ("env", "headers")


# --- файл ----------------------------------------------------------------------


def global_path(home) -> Path:
    return Path(home) / "mcp.json"


def project_path(cwd) -> Path:
    return Path(cwd) / ".luna" / "mcp.json"


def read_store(path) -> tuple:
    """(данные, поправлен ли разбор одиночных «\\»). Нет файла — пустой словарь."""
    path = Path(path)
    if not path.exists():
        return {}, False
    try:
        data, repaired = loads_lenient(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise HumanError("mcp_config", "Файл MCP-конфига не читается: " + str(path),
                         "Поправь JSON вручную; файл не перезаписан.", detail=str(exc)[:300]) from None
    if not isinstance(data, dict):
        raise HumanError("mcp_config", "В файле MCP-конфига не объект JSON: " + str(path),
                         "Нужен объект вида {\"mcpServers\": {...}}.")
    return data, repaired


def write_store(path, data: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=1) + "\n")


def _servers(data: dict) -> dict:
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
        data["mcpServers"] = servers
    return servers


def check_name(name: str) -> str:
    if not NAME_RE.fullmatch(name or ""):
        raise HumanError("mcp_config", "Некорректное имя MCP-сервера: " + str(name),
                         "1–20 символов: строчная латинская буква, дальше буквы, цифры, _ и -.")
    return name


def suggest_name(raw: str) -> str:
    """Имя из чужого конфига → допустимое лунное (Dexter_windows → dexter_windows)."""
    base = re.sub(r"[^a-z0-9_-]", "_", str(raw).lower()).strip("_-") or "srv"
    if not base[0].isalpha():
        base = "s" + base
    return base[:20]


def get_entry(path, name: str) -> dict | None:
    data, _repaired = read_store(path)
    entry = _servers(data).get(name)
    return entry if isinstance(entry, dict) else None


def update(path, name: str, change) -> dict:
    """Прочитать файл, change(запись) правит сервер (нового нет — пустой словарь), записать."""
    data, _repaired = read_store(path)
    servers = _servers(data)
    entry = servers.get(name)
    entry = dict(entry) if isinstance(entry, dict) else {}
    change(entry)
    servers[name] = entry
    write_store(path, data)
    return entry


def put(path, name: str, entry: dict) -> bool:
    """Записать сервер целиком. True — такой уже был (обновлён)."""
    check_name(name)
    data, _repaired = read_store(path)
    servers = _servers(data)
    existed = name in servers
    servers[name] = entry
    write_store(path, data)
    return existed


def remove(path, name: str, secrets=None) -> bool:
    data, _repaired = read_store(Path(path))
    servers = _servers(data)
    entry = servers.pop(name, None)
    if entry is None:
        return False
    write_store(path, data)
    if secrets is not None and isinstance(entry, dict):
        for section in SECTIONS:
            for value in (entry.get(section) or {}).values():
                _drop_own_secret(name, value, secrets)
    return True


def repair(path) -> bool:
    """Переписать файл строгим JSON, если он читался с поправкой «\\». True — переписан."""
    path = Path(path)
    if not path.exists():
        return False
    data, repaired = read_store(path)
    if repaired:
        write_store(path, data)
    return repaired


# --- команда --------------------------------------------------------------------


_PATH_START = re.compile(r"^([A-Za-z]:[\\/]|[\\/]|~[\\/]|\.{1,2}[\\/])")


def split_line(line: str) -> list:
    """Командная строка на слова: «"…"» и «'…'» держат пробелы, «\\» — обычный
    знак (пути Windows), а не escape, как в POSIX-оболочке."""
    tokens, cur, quote, quoted = [], [], "", False
    for ch in str(line):
        if quote:
            if ch == quote:
                quote = ""
            else:
                cur.append(ch)
        elif ch in "\"'":
            quote, quoted = ch, True
        elif ch.isspace():
            if cur or quoted:
                tokens.append("".join(cur))
            cur, quoted = [], False
        else:
            cur.append(ch)
    if quote:
        raise HumanError("mcp_config", "В команде не закрыта кавычка " + quote,
                         "Пути с пробелами бери в двойные кавычки: \"C:\\Program Files\\…\".")
    if cur or quoted:
        tokens.append("".join(cur))
    return tokens


def join_paths(tokens: list, exists=os.path.exists) -> list:
    """Пути с пробелами без кавычек: «C:\\Program» + «Files\\nodejs\\node.exe»
    склеиваем обратно, если такой файл есть (оболочка их уже разрезала)."""
    out, i = [], 0
    while i < len(tokens):
        tok = tokens[i]
        if _PATH_START.match(tok) and not exists(tok):
            for j in range(len(tokens), i + 1, -1):
                candidate = " ".join(tokens[i:j])
                if exists(candidate):
                    out.append(candidate)
                    i = j
                    break
            else:
                out.append(tok)
                i += 1
        else:
            out.append(tok)
            i += 1
    return out


def split_command(line: str, exists=os.path.exists) -> list:
    text = str(line).strip()
    if text and exists(text.strip("\"'")):
        return [text.strip("\"'")]  # путь целиком, даже с пробелами
    return join_paths(split_line(text), exists)


def quote_join(argv: list) -> str:
    """Обратно в строку для поля ввода: слова с пробелами — в кавычках."""
    return " ".join('"' + a + '"' if (not a or any(c.isspace() for c in a)) else a
                    for a in map(str, argv))


# --- переменные окружения и заголовки ---------------------------------------------


def is_ref(value: str) -> bool:
    value = str(value)
    return bool(SECRET_REF.fullmatch(value) or ENV_REF.fullmatch(value))


def secret_ref(server: str, var: str) -> str:
    return "mcp:" + server + ":" + var


def looks_secret(var: str) -> bool:
    return bool(SECRETISH.search(str(var)))


def store_value(server: str, var: str, value: str, secrets) -> tuple:
    """Значение для конфига: похоже на секрет — в сейф, в конфиг ссылка.
    (значение для конфига, ушло ли в сейф)."""
    value = str(value)
    if value and secrets is not None and looks_secret(var) and not is_ref(value):
        ref = secret_ref(server, var)
        secrets.set(ref, value)
        return "{{secret:" + ref + "}}", True
    return value, False


def _drop_own_secret(server: str, value, secrets) -> None:
    match = SECRET_REF.fullmatch(str(value))
    if match and match.group(1).startswith("mcp:" + server + ":"):
        try:
            secrets.delete(match.group(1))
        except Exception:  # noqa: BLE001 — сейф недоступен: ссылка и так уходит
            pass


def check_var(section: str, var: str) -> str:
    pattern = ENV_NAME_RE if section == "env" else HEADER_NAME_RE
    if not pattern.fullmatch(var or ""):
        what = "переменной окружения" if section == "env" else "заголовка"
        raise HumanError("mcp_config", "Некорректное имя " + what + ": " + str(var),
                         "Латиница, цифры и _ (для заголовков ещё -), без пробелов.")
    return var


def set_var(path, server: str, section: str, var: str, value, secrets=None) -> bool:
    """Задать (value — строка) или убрать (None) переменную env/заголовок.
    True — значение ушло в сейф."""
    if section not in SECTIONS:
        raise ValueError(section)
    check_var(section, var)
    to_vault = False

    def change(entry):
        nonlocal to_vault
        values = entry.get(section)
        values = dict(values) if isinstance(values, dict) else {}
        old = values.pop(var, None)
        if old is not None and secrets is not None:
            _drop_own_secret(server, old, secrets)
        if value is not None:
            values[var], to_vault = store_value(server, var, value, secrets)
        if values:
            entry[section] = values
        else:
            entry.pop(section, None)

    if get_entry(path, server) is None:
        raise HumanError("mcp_missing", "Нет такого MCP-сервера в " + str(path) + ": " + server,
                         "Список: luna mcp list.")
    update(path, server, change)
    return to_vault


def parse_pair(text: str) -> tuple:
    """«ИМЯ=значение» → (имя, значение); «ИМЯ=» → (имя, "")."""
    name, sep, value = str(text).partition("=")
    if not sep:
        raise HumanError("usage", "Нужно ИМЯ=значение: " + str(text), "")
    return name.strip(), value


def show_value(var: str, value) -> str:
    """Значение для экрана: ссылки — словами, похожее на секрет — не показываем."""
    value = str(value)
    match = SECRET_REF.fullmatch(value)
    if match:
        return "в сейфе (" + match.group(1) + ")"
    match = ENV_REF.fullmatch(value)
    if match:
        return "из окружения Луны: " + match.group(1)
    if looks_secret(var) and value:
        return "•••• открытым текстом — лучше в сейф (Enter → задать заново)"
    return value or "(пусто)"


def describe(entry: dict) -> str:
    """Одна строка о сервере: команда или адрес."""
    if not isinstance(entry, dict):
        return "?"
    if entry.get("url"):
        return str(entry.get("url"))
    command = entry.get("command")
    argv = list(command) if isinstance(command, list) else [str(command or "")]
    argv += [str(a) for a in (entry.get("args") or []) if not isinstance(command, list)]
    return quote_join([a for a in argv if a]) or "?"


# --- импорт из других инструментов ------------------------------------------------


IMPORT_LABELS = {"codex": "Codex", "claude": "Claude Code",
                 "claude-desktop": "Claude Desktop", "cursor": "Cursor"}
_ENTRY_KEYS = ("type", "command", "args", "env", "cwd", "url", "headers", "enabled", "timeout")


@dataclass
class Found:
    source: str          # codex | claude | claude-desktop | cursor
    raw_name: str        # имя в чужом конфиге
    name: str            # лунное имя
    entry: dict          # уже в лунном формате
    path: str            # файл, откуда прочитан

    @property
    def label(self) -> str:
        return IMPORT_LABELS.get(self.source, self.source)


def _num(raw, default: float) -> float:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
        return float(raw)
    return default


def codex_entry(raw) -> dict | None:
    """[mcp_servers.<имя>] из config.toml Codex → запись Луны."""
    if not isinstance(raw, dict):
        return None
    entry: dict = {}
    url = raw.get("url")
    if isinstance(url, str) and url:
        entry["type"] = "http"
        entry["url"] = url
        headers = {str(k): str(v) for k, v in (raw.get("http_headers") or {}).items()}
        for header, var in (raw.get("env_http_headers") or {}).items():
            headers[str(header)] = "${" + str(var) + "}"
        token_var = raw.get("bearer_token_env_var")
        if isinstance(token_var, str) and token_var:
            headers["Authorization"] = "Bearer ${" + token_var + "}"
        if headers:
            entry["headers"] = headers
    else:
        command = raw.get("command")
        if not isinstance(command, str) or not command:
            return None
        entry["command"] = command
        args = raw.get("args")
        if isinstance(args, list) and args:
            entry["args"] = [str(a) for a in args]
        env = {str(k): str(v) for k, v in (raw.get("env") or {}).items()}
        # env_vars — «передать из окружения»: у Луны это ссылка ${ИМЯ}.
        # source = "remote" — окружение удалённого исполнителя Codex, у Луны его нет.
        for item in raw.get("env_vars") or []:
            if isinstance(item, dict):
                if str(item.get("source") or "local") != "local":
                    continue
                item = item.get("name")
            if isinstance(item, str) and ENV_NAME_RE.fullmatch(item):
                env.setdefault(item, "${" + item + "}")
        if env:
            entry["env"] = env
        cwd = raw.get("cwd")
        if isinstance(cwd, str) and cwd:
            entry["cwd"] = cwd
    # У Codex два срока (старт 10 с, вызов тула 60 с по умолчанию), у Луны
    # один на любой запрос — берём больший, иначе долгие тулы оборвутся.
    entry["timeout"] = max(_num(raw.get("tool_timeout_sec"), 60.0),
                           _num(raw.get("startup_timeout_sec"), 10.0))
    if raw.get("enabled") is False:
        entry["enabled"] = False
    return entry


def json_entry(raw) -> dict | None:
    """Запись формата mcpServers (Claude Code, Claude Desktop, Cursor) → Луны."""
    if not isinstance(raw, dict) or not (raw.get("command") or raw.get("url")):
        return None
    entry = {key: copy.deepcopy(raw[key]) for key in _ENTRY_KEYS if key in raw}
    if "timeout" in entry:
        # У них миллисекунды, у лунного файла — секунды.
        value = _num(entry["timeout"], 0)
        if value >= 1000:
            entry["timeout"] = value / 1000.0
        elif not value:
            entry.pop("timeout")
    return entry


def _read_toml(path: Path):
    try:
        import tomllib
    except ImportError:  # Python 3.10: tomllib появился в 3.11
        raise HumanError("mcp_import", "config.toml Codex читается с Python 3.11",
                         "Обнови Python или перенеси сервер вручную: luna mcp add.") from None
    with open(path, "rb") as fh:
        return tomllib.load(fh)


def _same_dir(a, b) -> bool:
    try:
        return os.path.normcase(os.path.normpath(str(a))) == os.path.normcase(os.path.normpath(str(b)))
    except (TypeError, ValueError):
        return False


def import_paths(user_home, environ) -> list:
    """(источник, путь) кандидатов; лишние (которых нет) отсеет found_imports."""
    user_home = Path(user_home)
    codex_home = environ.get("CODEX_HOME")
    out = [("codex", (Path(codex_home).expanduser() if codex_home else user_home / ".codex")
            / "config.toml"),
           ("claude", user_home / ".claude.json")]
    desktop = []
    if environ.get("APPDATA"):
        desktop.append(Path(environ["APPDATA"]) / "Claude" / "claude_desktop_config.json")
    if environ.get("LOCALAPPDATA"):
        # Claude Desktop из Microsoft Store живёт в песочнице пакета
        packages = Path(environ["LOCALAPPDATA"]) / "Packages"
        try:
            desktop += sorted(p / "LocalCache" / "Roaming" / "Claude" / "claude_desktop_config.json"
                              for p in packages.glob("Claude_*"))
        except OSError:
            pass
    desktop += [user_home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json",
                user_home / ".config" / "Claude" / "claude_desktop_config.json"]
    out += [("claude-desktop", p) for p in desktop]
    out.append(("cursor", user_home / ".cursor" / "mcp.json"))
    return out


def found_imports(cwd, user_home=None, environ=None) -> tuple:
    """(найденные серверы, проблемы) во всех известных чужих конфигах."""
    user_home = Path(user_home) if user_home is not None else Path.home()
    environ = environ if environ is not None else os.environ
    found: list = []
    problems: list = []
    seen_paths = set()
    for source, path in import_paths(user_home, environ):
        if not path.is_file() or str(path) in seen_paths:
            continue
        seen_paths.add(str(path))
        label = IMPORT_LABELS[source]
        try:
            if source == "codex":
                data = _read_toml(path)
                raws = data.get("mcp_servers") if isinstance(data, dict) else None
                convert = codex_entry
            else:
                data, _repaired = loads_lenient(path.read_text(encoding="utf-8"))
                raws = dict(data.get("mcpServers") or {}) if isinstance(data, dict) else None
                convert = json_entry
                if source == "claude" and isinstance(data.get("projects"), dict):
                    # Серверы «этого проекта» у Claude Code лежат в projects[путь]
                    for key, proj in data["projects"].items():
                        if _same_dir(key, cwd) and isinstance(proj, dict):
                            raws.update(proj.get("mcpServers") or {})
        except HumanError as exc:
            problems.append(label + ": " + exc.title)
            continue
        except (OSError, ValueError, AttributeError, TypeError) as exc:
            problems.append(label + ": не прочитан " + str(path) + " (" + str(exc)[:100] + ")")
            continue
        if not isinstance(raws, dict):
            continue
        for raw_name, raw in raws.items():
            entry = convert(raw)
            if entry is None:
                problems.append(label + ": " + str(raw_name) + " — нет ни command, ни url")
                continue
            item = Found(source=source, raw_name=str(raw_name),
                         name=suggest_name(raw_name), entry=entry, path=str(path))
            # Claude Desktop бывает в двух местах (обычный и из Store) с одним и тем же
            if not any(f.source == item.source and f.name == item.name and f.entry == item.entry
                       for f in found):
                found.append(item)
    return found, problems


def new_imports(path, found: list) -> list:
    """Каких ещё нет в лунном файле; одно имя в нескольких источниках —
    первый (Codex, Claude Code, Desktop, Cursor), иначе поздний затрёт ранний."""
    out, names = [], set()
    for item in found:
        if item.name not in names and import_state(path, item) == "new":
            out.append(item)
            names.add(item.name)
    return out


def _shape(entry) -> tuple:
    """Что сравнивать у «уже есть»: секреты в сейфе дают другие значения, но те же имена."""
    if not isinstance(entry, dict):
        return ()
    return (describe(entry), str(entry.get("cwd") or ""),
            tuple(sorted(entry.get("env") or {})), tuple(sorted(entry.get("headers") or {})),
            float(entry.get("timeout") or 0), entry.get("enabled", True) is not False)


def import_state(path, found: Found) -> str:
    """new — такого нет · same — уже перенесён · differs — есть, но другой."""
    current = get_entry(path, found.name)
    if current is None:
        return "new"
    return "same" if _shape(current) == _shape(found.entry) else "differs"


def import_found(path, found: Found, secrets=None) -> tuple:
    """Записать найденный сервер в лунный файл. (был ли такой, что ушло в сейф)."""
    entry = copy.deepcopy(found.entry)
    moved = []
    for section in SECTIONS:
        values = entry.get(section)
        if isinstance(values, dict):
            for var, value in list(values.items()):
                values[var], to_vault = store_value(found.name, var, value, secrets)
                if to_vault:
                    moved.append(var)
    existed = put(path, found.name, entry)
    return existed, moved
