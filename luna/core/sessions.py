"""Журнал сессий чата на диске (ЗАДАЧА-06, п. 5 — минимум вехи 3).

Каждая сессия полноэкранного чата — JSONL-файл в LUNA_HOME/sessions/:
первая строка — meta (id сессии, каталог, время старта), дальше записи
{"kind": "event", "data": {...}} и {"kind": "command", "data": {...}} —
всё, что экран получил событиями контракта docs/СОБЫТИЯ.md и отправил
командами. Из журнала восстанавливаются и лента (`luna --continue`,
выбиралка /sessions), и память модели: build_history собирает из тех же
записей историю сообщений агента (ЗАДАЧА-10). Имя сессии — запись
{"kind": "title", ...} (/rename); последняя побеждает. Форк и чекпоинты —
веха 3, здесь их нет.

Журнал не имеет права ронять чат: ошибки записи глотаются.
"""

from __future__ import annotations

import json
import shutil
import time
from pathlib import Path

from .ids import new_id


class SessionJournal:
    """Пишет записи сессии в JSONL-файл построчно, с немедленным сбросом."""

    def __init__(self, path, session_id: str, cwd: str):
        self.path = Path(path)
        self.session_id = session_id
        self.cwd = cwd
        self._file = None

    # --- создание и продолжение -------------------------------------------------

    @classmethod
    def create(cls, data, cwd: str) -> "SessionJournal":
        sid = new_id()
        name = time.strftime("%Y%m%d-%H%M%S") + "-" + sid + ".jsonl"
        journal = cls(data.sessions / name, sid, cwd)
        journal._open()
        journal.append({"kind": "meta", "session": sid, "cwd": cwd,
                        "started": time.time()})
        return journal

    @classmethod
    def resume(cls, data, path) -> tuple:
        """Открыть существующий журнал на дозапись; вернуть (журнал, записи)."""
        records = load_records(path)
        meta = next((r for r in records if r.get("kind") == "meta"), {})
        journal = cls(Path(path), str(meta.get("session", "")),
                      str(meta.get("cwd", "")))
        journal._open()
        journal.append({"kind": "resume", "ts": time.time()})
        return journal, records

    # --- запись --------------------------------------------------------------------

    def _open(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._file = open(self.path, "a", encoding="utf-8", buffering=1)
        except OSError:
            self._file = None

    def append(self, record: dict) -> None:
        if self._file is None:
            return
        try:
            line = json.dumps(record, ensure_ascii=False, default=str)
            self._file.write(line + "\n")
        except (OSError, ValueError):
            pass

    def append_event(self, ev: dict) -> None:
        self.append({"kind": "event", "data": ev})

    def append_command(self, cmd: dict) -> None:
        self.append({"kind": "command", "data": cmd})

    def set_title(self, title: str) -> None:
        """Имя сессии от человека (/rename): последняя запись побеждает."""
        self.append({"kind": "title", "title": title, "ts": time.time()})

    def close(self) -> None:
        if self._file is not None:
            try:
                self._file.close()
            except OSError:
                pass
            self._file = None


def load_records(path) -> list:
    """Все записи журнала; битые строки пропускаются, а не роняют чтение."""
    records = []
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return records
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            records.append(rec)
    return records


def _summary(records: list) -> dict:
    """Сводка по записям журнала: имя, первая реплика, число ходов."""
    title = ""
    first = ""
    turns = 0
    for rec in records:
        kind = rec.get("kind")
        if kind == "title":
            title = str(rec.get("title") or title)
        elif kind == "command":
            data = rec.get("data") or {}
            if data.get("type") == "user.message":
                turns += 1
                if not first:
                    first = str(data.get("text") or "")
    return {"title": title, "first": first, "turns": turns}


def list_sessions(data) -> list:
    """Сессии на диске, свежие сверху: id, каталог, старт, имя, сводка."""
    out = []
    root = Path(data.sessions)
    if not root.exists():
        return out
    for path in root.glob("*.jsonl"):
        records = load_records(path)
        meta = next((r for r in records if r.get("kind") == "meta"), {})
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0.0
        item = {
            "id": str(meta.get("session", path.stem)),
            "cwd": str(meta.get("cwd", "")),
            "started": float(meta.get("started") or mtime),
            "records": len(records),
            "path": path,
        }
        item.update(_summary(records))
        out.append(item)
    out.sort(key=lambda s: s["started"], reverse=True)
    return out


def find_last(data, cwd: str):
    """Файл последней сессии именно этого каталога — или None."""
    for session in list_sessions(data):
        if session["cwd"] == cwd:
            return session["path"]
    return None


def find_by_prefix(data, prefix: str):
    """Сессия по id или его началу (luna --resume <префикс>) — или None."""
    prefix = (prefix or "").strip()
    if not prefix:
        return None
    for session in list_sessions(data):
        if session["id"] == prefix or session["id"].startswith(prefix):
            return session
    return None


# --- уборка сессий: переименование, корзина, пустые (ЗАДАЧА-17) -------------


def session_is_empty(records: list) -> bool:
    """Пустая сессия: ни одной реплики человека за всю жизнь журнала."""
    for rec in records:
        if rec.get("kind") == "command":
            data = rec.get("data") or {}
            if data.get("type") == "user.message":
                return False
    return True


def set_session_title(path, title: str) -> bool:
    """Имя сессии записью в её журнал (как /rename, но для чужой сессии)."""
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"kind": "title", "title": title,
                                "ts": time.time()}, ensure_ascii=False) + "\n")
        return True
    except OSError:
        return False


def _checkpoints_dir(data, session_id: str) -> Path:
    return Path(data.root) / "checkpoints" / str(session_id)


def _session_id_of(path) -> str:
    records = load_records(path)
    meta = next((r for r in records if r.get("kind") == "meta"), {})
    return str(meta.get("session") or Path(path).stem)


def trash_dir(data) -> Path:
    return Path(data.sessions) / ".trash"


def trash_session(data, path):
    """Сессию — в корзину sessions/.trash/ вместе с её чекпоинтами.

    Возвращает путь в корзине или None, если файла уже нет. Чекпоинты
    (checkpoints/<сессия>) переезжают рядом с именем <файл>.checkpoints —
    отмена удаления вернёт и их.
    """
    src = Path(path)
    if not src.exists():
        return None
    trash = trash_dir(data)
    try:
        trash.mkdir(parents=True, exist_ok=True)
        target = trash / src.name
        n = 1
        while target.exists():
            target = trash / (src.stem + "-" + str(n) + src.suffix)
            n += 1
        session_id = _session_id_of(src)
        src.rename(target)
    except OSError:
        return None
    cp = _checkpoints_dir(data, session_id)
    if cp.is_dir():
        try:
            cp.rename(trash / (target.stem + ".checkpoints"))
        except OSError:
            pass
    return target


def trash_sessions(data, paths) -> list:
    """Пачка сессий — в корзину; возвращает список путей в корзине."""
    out = []
    for path in paths:
        moved = trash_session(data, path)
        if moved is not None:
            out.append(moved)
    return out


def undo_trash(data):
    """Отменить последнее удаление: свежайшую сессию корзины — обратно.

    Возвращает восстановленный путь или None, если корзина пуста.
    """
    trash = trash_dir(data)
    if not trash.is_dir():
        return None
    files = [p for p in trash.glob("*.jsonl") if p.is_file()]
    if not files:
        return None
    files.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0.0)
    src = files[-1]
    target = Path(data.sessions) / src.name
    try:
        if target.exists():
            return None
        session_id = _session_id_of(src)
        src.rename(target)
    except OSError:
        return None
    packed = trash / (src.stem + ".checkpoints")
    if packed.is_dir():
        try:
            packed.rename(_checkpoints_dir(data, session_id))
        except OSError:
            pass
    return target


def purge_trash(data, days: int, now: float | None = None) -> int:
    """Самоочистка корзины: записи старше days дней удаляются совсем."""
    trash = trash_dir(data)
    if not trash.is_dir() or days < 0:
        return 0
    now = time.time() if now is None else now
    limit = now - days * 86400.0
    removed = 0
    for entry in trash.iterdir():
        try:
            if entry.stat().st_mtime >= limit:
                continue
            if entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink()
            removed += 1
        except OSError:
            continue
    return removed


def drop_empty_sessions(data, keep_path=None) -> list:
    """Пустые сессии — в корзину (автоуборка при старте и выходе чата).

    keep_path — текущая сессия: её не трогаем никогда, даже пустую.
    Возвращает список убранных путей.
    """
    root = Path(data.sessions)
    if not root.exists():
        return []
    keep = str(keep_path) if keep_path is not None else None
    dropped = []
    for path in sorted(root.glob("*.jsonl")):
        if keep is not None and str(path) == keep:
            continue
        if session_is_empty(load_records(path)):
            if trash_session(data, path) is not None:
                dropped.append(path)
    return dropped


# --- память модели из журнала ------------------------------------------------

INTERRUPTED_RESULT = ("Прервано: прошлая сессия закрылась до завершения "
                      "этого вызова, результат неизвестен.")


def build_history(records: list) -> list:
    """История сообщений агента из журнала (см. build_state)."""
    return build_state(records)["history"]


SEP = "\n\n"  # склейка переноса с сообщением — как в mind.loop


def _pictures(raw) -> list:
    """Картинки записи журнала: только ссылки на файлы, байты подгрузит агент
    (core/images.hydrate) — base64 в журнал не пишется."""
    return [dict(p, type="image") for p in raw or []
            if isinstance(p, dict) and p.get("ref")]


def _user(text: str, pictures: list | None) -> dict:
    if not pictures:
        return {"role": "user", "content": text}
    return {"role": "user", "content": [{"type": "text", "text": text}] + list(pictures)}


def build_state(records: list) -> dict:
    """История сообщений агента из записей журнала (ЗАДАЧА-10, п. 1).

    Собирается ровно то, что цикл агента держал в своей истории при жизни:
    реплики пользователя, ответы ассистента (текст склеивается из чанков
    agent.text), вызовы тулов (группируются в сообщение ассистента, как их
    отдала модель) и результаты тулов. Вызов, не дождавшийся результата
    (сессия закрылась на подтверждении или вопросе), получает результат
    «прервано» — иначе провайдер не примет историю. Системного промпта
    здесь нет: агент соберёт его сам к первому ходу.

    Записи rewind/redo/compact (ЗАДАЧА-13) несут снимок памяти агента после
    операции (data.state) — с него история продолжается. Старые записи без
    снимка пропускаются. Возвращает {"history", "turn", "marks"}.
    """
    history: list = []
    turn = 0
    marks: list = []
    text_parts: list = []
    pending: dict | None = None   # сообщение ассистента текущего шага модели
    pending_in_history = False
    open_calls: dict = {}         # id вызова → имя тула, ждём результат
    goal: dict = {}               # последнее состояние цели (/goal)

    def seal_pending() -> None:
        """Шаг модели закончен: сообщение — в историю, дальше новый шаг."""
        nonlocal pending, pending_in_history
        if pending is None:
            return
        if not pending_in_history:
            if not pending.get("tool_calls"):
                pending.pop("tool_calls", None)
            history.append(pending)
        pending = None
        pending_in_history = False

    def close_dangling() -> None:
        """Висячие вызовы получают честный результат «прервано»."""
        seal_pending()
        for call_id, name in open_calls.items():
            history.append({"role": "tool", "tool_call_id": call_id,
                            "name": name, "content": INTERRUPTED_RESULT})
        open_calls.clear()

    active = False                # между turn.start и turn.done
    injects: list = []            # вставки, ждущие user.inject
    carry: list = []              # не дошли до прерванного хода — в следующий
    deferred: list = []           # queue/interrupt во время хода

    def flush_text() -> None:
        close_dangling()
        if text_parts:
            history.append({"role": "assistant", "content": "".join(text_parts)})
            text_parts.clear()

    def start_turn(text: str, pictures: list | None = None) -> None:
        nonlocal turn, carry
        flush_text()
        if carry:
            # Как loop._take_carry: перенос — перед текстом человека.
            head = SEP.join(c for c in carry if c)
            text = head + (SEP + text if text else "")
            carry = []
        turn += 1
        marks.append((turn, len(history)))
        history.append(_user(text, pictures))

    for rec in records:
        kind = rec.get("kind")
        data = rec.get("data") or {}
        if kind in ("rewind", "redo", "compact"):
            state = data.get("state")
            if isinstance(state, dict) and isinstance(state.get("history"), list):
                close_dangling()
                text_parts.clear()
                history[:] = [dict(m) for m in state["history"]]
                turn = int(state.get("turn") or 0)
                marks = [(int(t), int(i)) for t, i in state.get("marks") or []]
            continue
        if kind == "command":
            if data.get("type") == "user.message":
                from .envelope import compose

                text = compose(str(data.get("text") or ""), data.get("notes"))
                delivery = data.get("delivery") or "inject"
                if active and delivery == "inject":
                    # Вставка в идущий ход: в историю — там, где её взял
                    # агент (событие user.inject), не дошла — в перенос.
                    injects.append(text)
                elif active:
                    # queue/interrupt: агент запустит их ходами после этого.
                    if delivery == "interrupt":
                        deferred.insert(0, text)
                    else:
                        deferred.append(text)
                else:
                    start_turn(text)
            continue
        if kind != "event" or data.get("agent_id"):
            continue  # ход помощника — не история главного агента
        etype = data.get("type")
        if etype == "goal.state":
            goal = {key: data.get(key) for key in ("status", "text", "turns")}
        elif etype == "harness.nudge" and data.get("kind") == "goal":
            carry = []  # перенос уже внутри текста хода цели
            start_turn(str(data.get("text") or ""))
        elif etype == "agent.text":
            if pending is not None and pending.get("tool_calls") \
                    and not open_calls:
                seal_pending()  # прошлый шаг закрыт — это текст нового
            text_parts.append(str(data.get("text") or ""))
        elif etype == "agent.text.done":
            # Текст шага собран; вызовы этого же шага придут следом и
            # лягут в то же сообщение. Без вызовов сообщение запечатает
            # конец хода или следующая реплика.
            if pending is None:
                pending = {"role": "assistant",
                           "content": "".join(text_parts), "tool_calls": []}
                text_parts.clear()
        elif etype == "tool.call":
            if pending is None:
                pending = {"role": "assistant",
                           "content": "".join(text_parts), "tool_calls": []}
                text_parts.clear()
            call = {"id": str(data.get("id") or ""),
                    "name": str(data.get("name") or ""),
                    "arguments": data.get("args") or {},
                    "intent": str(data.get("intent") or "")}
            pending["tool_calls"].append(call)
            open_calls[call["id"]] = call["name"]
        elif etype == "tool.result":
            if pending is not None and not pending_in_history:
                history.append(pending)  # вызовы — раньше их результатов
                pending_in_history = True
            call_id = str(data.get("id") or "")
            name = open_calls.pop(call_id, "")
            message = {"role": "tool", "tool_call_id": call_id, "name": name,
                       "content": str(data.get("output") or "")}
            pictures = _pictures(data.get("images"))
            if pictures:
                message["images"] = pictures
            history.append(message)
        elif etype == "turn.start":
            active = True
        elif etype == "user.images":
            # Картинки реплики хода — какими их отдал модели агент (ужатые).
            pictures = _pictures(data.get("images"))
            idx = marks[-1][1] if marks else -1
            if pictures and 0 <= idx < len(history) and history[idx].get("role") == "user" \
                    and isinstance(history[idx].get("content"), str):
                history[idx] = _user(history[idx]["content"], pictures)
        elif etype == "session.unsent":
            # /undo снял непрочитанное сообщение: из ожидающих — последнее такое.
            gone = str(data.get("text") or "")
            for pool in (injects, deferred, carry):
                hit = next((i for i in range(len(pool) - 1, -1, -1)
                            if pool[i] == gone or (gone and pool[i].endswith(gone))), None)
                if hit is not None:
                    pool.pop(hit)
                    break
        elif etype == "session.redone" and data.get("message") == "unsent":
            (injects if active else carry).append(str(data.get("text") or ""))
        elif etype in ("user.inject", "harness.nudge"):
            # Подсказка харнесса ложится в историю так же, но очередь
            # человека не трогает.
            if injects and etype == "user.inject":
                injects.pop(0)
            flush_text()
            history.append(_user(str(data.get("text") or ""), _pictures(data.get("images"))))
        elif etype == "turn.done":
            if text_parts:
                history.append({"role": "assistant",
                                "content": "".join(text_parts)})
                text_parts.clear()
            seal_pending()
            active = False
            carry.extend(injects)
            injects.clear()
            if deferred:
                start_turn(deferred.pop(0))
                active = True  # отложенный ход идёт сразу следом
    if text_parts:
        history.append({"role": "assistant", "content": "".join(text_parts)})
    close_dangling()
    carry.extend(injects)
    return {"history": history, "turn": turn, "marks": marks, "goal": goal,
            "carry": [{"text": c} for c in carry if c]}
