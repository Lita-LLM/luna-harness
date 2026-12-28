# Перенесено из BENDER: bender/mind/loop.py (коммит 6552ed660bfabf5202569f9905212b77dbf6d31a), сокращено до синхронного ядра вехи 1.
"""Цикл агента: промпт → модель → Предохранитель → тулы → результат.

Наружу — только события из docs/СОБЫТИЯ.md, через шину и слушателей.
Секреты вычищаются из каждого события до публикации. Ход можно прервать
(interrupt), сообщения во время хода встают в очередь и уходят следующим
шагом, одинаковые вызовы подряд три раза — стоп (защита от зацикливания).
"""

from __future__ import annotations

import itertools
import json
import threading
import time
import uuid
from pathlib import Path

from ..core import images
from ..core.secrets import redact, redact_obj
from ..guard.policy import Guard, denied_text
from ..router.window import WindowBook
from ..tools.registry import WRITE_TOOLS, ToolContext, build_registry, truncate_output
from .goal import Goal
from .prompt import build_system_prompt
from .thinking import ThinkingSummarizer

LOOP_LIMIT = 3  # одинаковых вызовов подряд — и стоп


class Agent:
    def __init__(self, *, settings, secrets=None, router, cwd,
                 bus=None, session_id: str = "", mode: str = "",
                 model_ref: str = "", guard: Guard | None = None,
                 ask_guard_fn=None, ask_user_fn=None, tools: dict | None = None,
                 system_suffix: str = "", cage=None):
        self.settings = settings
        self.secrets = secrets
        self.router = router
        self.cwd = Path(cwd)
        self.bus = bus
        self.session_id = session_id or uuid.uuid4().hex[:12]
        # Клетка работника (luna.worker.cage): задаёт модель, режим и потолок
        # шагов, если клиент не сказал явно, и сужает всё остальное.
        self.cage = cage
        if cage is not None:
            mode = mode or (cage.mode or "")
            model_ref = model_ref or (cage.model or "")
        self.mode = mode or (settings.get("agent.mode", "normal") if settings else "normal")
        self.model_ref = model_ref
        self._temp_dirs: list = []
        if tools is None:
            tools = build_registry(cage=cage, cwd=self.cwd, settings=settings)
        elif cage is not None:
            # Чужой реестр (тесты, клиент): что клетка не выдала — вон
            for name in [n for n in list(dict.keys(tools)) if not self._cage_allows(n, dict.get(tools, n))]:
                dict.pop(tools, name, None)
        self.tools = tools
        if guard is None:
            if cage is not None:
                # enforce: клетке guard.enabled=false не действует
                guard = Guard(settings, secrets, guard_judge=self._make_judge(), enforce=True)
            else:
                guard = Guard(settings, secrets, guard_judge=self._make_judge())
        elif cage is not None and hasattr(guard, "enforce"):
            guard.enforce = True
        self.guard = guard
        self.ask_guard_fn = ask_guard_fn  # (event) -> {decision, args?} | None
        self.ctx = ToolContext(cwd=self.cwd, settings=settings, secrets=secrets,
                               ask_user_fn=self._ask_user,
                               output_dir=self._output_dir(), agent=self, cage=cage)
        if cage is not None and int(getattr(cage, "max_steps", 0) or 0) > 0:
            self.max_steps_override = int(cage.max_steps)
        self._system_suffix = system_suffix  # роль ребёнка (ЗАДАЧА-11): хвост промпта
        self._ask_user_fn = ask_user_fn  # (id, question, options) -> str | None
        self._listeners: list = []
        self._active = False
        self._queue: list[dict] = []
        self._deferred: list[dict] = []  # delivery=queue: отдельные ходы после текущего
        # Вставки, не дошедшие до модели (ход прервали раньше): уходят
        # в начало следующего хода, а не теряются молча.
        self._carry: list[dict] = []
        self._interrupt = threading.Event()
        self.ctx.cancel_event = self._interrupt  # долгие тулы рвутся вместе с ходом
        self._detach = threading.Event()
        self.ctx.detach_event = self._detach    # Ctrl+B: идущий bash — в фон
        self.ctx.on_background_done = self._background_done
        self._bg_notes: list = []
        self._turn = 0
        self._started = False
        self._prompt_sig: tuple | None = None
        self._history: list[dict] = []
        self._total_in = 0
        self._total_out = 0
        self._last_sig = ""
        self._same_count = 0
        # Откат и сжатие (ЗАДАЧА-13): отметки ходов в истории — пары
        # (номер хода, индекс его сообщения user); журнал сессии может
        # поставить клиент (agent.journal = SessionJournal), тогда откат
        # и сжатие пишут в него записи своих видов (kind: rewind/compact).
        self._context_pct = 0.0
        # Символов на токен — подстраивается по настоящему usage; нужен для
        # оценки, когда usage нет (прерванный стрим, загрузка, откат, сжатие).
        self._chars_per_token = 3.5
        self._windows = WindowBook(settings)
        self.goal = Goal(self)
        self.on_wake = None        # клиент: запустить ход, когда цель проснулась
        self._turn_tools = 0       # вызовов тулов в ходе: пустой ход цели — пауза
        self._turn_marks: list = []
        self._redo_stack: list = []
        self._compact_pending: str | None = None
        self.journal = None
        self._checkpoints = self._make_checkpoints()
        self.ctx.checkpoint = self._checkpoints
        # Пересказ рассуждений быстрой ролью (ЗАДАЧА-19): отдельный поток,
        # основной стрим не задерживает; выключен настройкой ui.thinking.
        self._vision = None  # зрение главной модели (mind/vision.py), лениво
        self._summarizer = ThinkingSummarizer(
            settings=settings, router=router, publish=self.publish,
            usage=self._summary_usage)

    def _make_checkpoints(self):
        """Стор чекпоинтов сессии; None — выключен настройкой или сломался."""
        if self.cage is not None:
            return None  # работник эфемерен: откатывать некому, а снимки — след на диске
        if self.settings is not None and not self.settings.get("checkpoints.enabled", True):
            return None
        try:
            from ..core.checkpoints import CheckpointStore

            return CheckpointStore(self.session_id, cwd=self.cwd, settings=self.settings)
        except Exception:  # noqa: BLE001 — чекпоинты не должны мешать агенту жить
            return None

    # --- события ---

    def listen(self, fn) -> None:
        self._listeners.append(fn)

    def publish(self, event: dict) -> None:
        event = dict(event)
        event.setdefault("session", self.session_id)
        event.setdefault("ts", time.time())
        event = redact_obj(event, self.secrets)
        if self.bus is not None:
            self.bus.publish(event)
        for fn in list(self._listeners):
            try:
                fn(event)
            except Exception:  # noqa: BLE001 — слушатель не роняет агента
                pass

    # --- команды клиента (docs/СОБЫТИЯ.md) ---

    def handle_command(self, command: dict):
        kind = command.get("type")
        if kind == "user.message":
            from ..core.envelope import compose

            text = command.get("text", "")
            # Пометки не от человека (Ниблер из клиента, почта команды
            # ЗАДАЧА-11, фон) — в подписанный конверт перед его словами.
            notes = [dict(n) for n in command.get("notes") or [] if isinstance(n, dict)]
            host = getattr(self, "_agents_host", None)
            if host is not None:
                notes += [{"from": "mail", "text": n} for n in host.take_owner_notes_list()]
            if self._bg_notes:
                notes += [{"from": "bg", "text": n} for n in self._bg_notes]
                self._bg_notes = []
            text = compose(text, notes)
            if self._turn_active:
                item = {"text": text, "attachments": command.get("attachments") or [],
                        "raw": command.get("text", "")}  # /undo вернёт в поле это
                # delivery (ЗАДАЧА-18, docs/СОБЫТИЯ.md): inject — подмешать
                # в текущий ход перед следующим вызовом модели; queue —
                # отдельным ходом после; interrupt — прервать и сразу им.
                delivery = command.get("delivery") or "inject"
                if delivery == "queue":
                    self._deferred.append(item)
                elif delivery == "interrupt":
                    self._deferred.insert(0, item)
                    self.interrupt()
                else:
                    self._queue.append(item)
                return None
            return self.run_turn(text, command.get("attachments") or [])
        if kind == "btw":
            self.btw(command.get("text", ""))
            return None
        if kind == "interrupt":
            self.interrupt()
            return None
        if kind == "mode.set":
            self.set_mode(command.get("mode", "normal"))
            return None
        if kind == "shell":
            return self.run_shell(command.get("command", ""))
        if kind == "undo":
            return self.undo()
        if kind == "rewind":
            return self.rewind_command(command.get("turn"), command.get("scope", "both"))
        if kind == "redo":
            return self.redo()
        if kind == "compact":
            return self.compact_now(str(command.get("hint", "") or ""))
        if str(kind).startswith("goal."):
            return self.goal.command(kind, str(command.get("text", "") or ""))
        return None

    def drive(self) -> None:
        """Отложенные сообщения и продолжения цели — пока есть что делать."""
        while True:
            items = self.take_deferred()
            if items:
                for item in items:
                    self.run_turn(item["text"], item.get("attachments") or [])
                continue
            prompt = self.goal.next_prompt()
            if not prompt:
                return
            self.run_turn(prompt, goal=True)

    def take_deferred(self) -> list[dict]:
        """Сообщения delivery=queue/interrupt: клиент запускает их
        отдельными ходами, когда текущий ход завершился."""
        items, self._deferred = self._deferred, []
        return items

    def btw(self, question: str) -> None:
        """Ход в сторону (команда btw, ЗАДАЧА-18): ответ по копии текущей
        истории. Историю не трогаем, ходом не считаем, системный промпт не
        пересобираем — только честно списываем usage."""
        question = (question or "").strip()
        if not question:
            self.publish({"type": "btw.answer", "text": "Спроси что-нибудь после /btw."})
            return
        messages = list(self._history)
        messages.append({"role": "user", "content": question})
        try:
            result = self._model_chat(messages, None, on_event=None)
        except Exception as exc:  # noqa: BLE001 — вопрос в сторону не роняет сессию
            self.publish({"type": "btw.answer",
                          "text": "Не вышло спросить модель: " + str(exc)})
            return
        self._usage_event(result)
        self.publish({"type": "btw.answer", "text": result.text or "(пустой ответ)"})

    def set_mode(self, mode: str) -> None:
        if mode in ("normal", "plan", "review", "auto", "yolo"):
            self.mode = mode
            self.publish({"type": "mode.changed", "mode": mode})

    def detach(self) -> None:
        """Ctrl+B: идущая команда bash уходит в фон, ход продолжается."""
        self._detach.set()

    def _background_done(self, pid: int, command: str, code, log: str) -> None:
        """Фоновая команда закончилась: заметка в ленту и модели в начало
        следующего хода — она сама не узнала бы. Спящую цель будит."""
        short = command if len(command) <= 80 else command[:79] + "…"
        text = ("Фоновая команда (pid " + str(pid) + ") закончилась, код " + str(code) +
                ": " + short + ". Вывод — " + log)
        self._bg_notes.append(text)
        self.publish({"type": "notice", "level": "info", "text": text})
        if self.goal.wake() and not self._turn_active and callable(self.on_wake):
            self.on_wake()

    def interrupt(self) -> None:
        self._interrupt.set()
        # Рвём идущий стрим модели (ЗАДАЧА-18): HTTP-клиент закрывает
        # потоковый ответ, разбор получает конец потока и частичный
        # результат сразу, а не по таймауту сети. Долгий bash в туле
        # увидит тот же Event через ctx.cancel_event и убьёт дерево.
        cancel = getattr(self.router, "cancel_active", None)
        if callable(cancel):
            try:
                cancel()
            except Exception:  # noqa: BLE001 — прерывание не падает
                pass
        # Esc хозяина гасит и всех его детей (ЗАДАЧА-11), а те — своих.
        host = getattr(self, "_agents_host", None)
        if host is not None:
            host.interrupt_all()
        # И текущий поток роя (ЗАДАЧА-15): Esc останавливает весь Звездопад.
        run = getattr(self, "_starfall_run", None)
        if run is not None:
            try:
                run.stop()
            except Exception:  # noqa: BLE001 — прерывание не падает
                pass

    @property
    def _turn_active(self) -> bool:
        return getattr(self, "_active", False)

    def run_shell(self, command: str):
        """!команда — действие самого человека (ЗАДАЧА-20): Предохранитель
        НЕ спрашивает и не блокирует (ни режимный ask, ни hard_block) —
        человек и так сидит за терминалом. Команда и вывод уходят в
        контекст парой «вызов — результат», а по настройке
        chat.bang_triggers следом запускается ход модели по этому выводу.
        """
        tool = self.tools.get("bash")
        if tool is None:
            return None
        self._interrupt.clear()  # флаг прошлого хода не должен убивать эту команду
        if self._checkpoints is not None:
            self._checkpoints.begin_turn(self._turn)
        call_id = "shell-" + uuid.uuid4().hex[:6]
        args = {"command": command}
        # Пара call/result в истории не должна быть сиротой: вызов пишем
        # как от ассистента, результат допишет _execute_tool.
        self._history.append({"role": "assistant", "content": "",
                              "tool_calls": [{"id": call_id, "name": "bash",
                                              "arguments": args,
                                              "intent": "команда человека из терминала"}]})
        outcome = self._execute_tool(tool, args, "команда человека мимо модели",
                                     call_id=call_id, human=True)
        if outcome == "stop":
            return outcome
        triggers = True
        if self.settings is not None:
            triggers = bool(self.settings.get("chat.bang_triggers", True))
        if triggers:
            return self.run_turn(
                "Я сам выполнил в терминале команду `" + command + "` — "
                "её вывод в результате тула выше. Учти его и ответь по делу: "
                "что видно из вывода и что делать дальше, если это нужно.")
        return outcome

    # --- охранник режима review ---

    def _make_judge(self):
        settings = self.settings
        if settings is None or not settings.get("model.guard", ""):
            return None
        router = self.router

        def judge(tool_name: str, args: dict, intent: str):
            prompt = (
                "Ты — модель-охранник. Тебе показывают только вызов тула, без диалога. "
                "Ответь одной строкой: ALLOW или DENY и короткую причину.\n"
                "Тул: " + tool_name + "\nАргументы: " +
                json.dumps(args, ensure_ascii=False, default=str)[:2000] +
                "\nНамерение агента: " + (intent or ""))
            try:
                result = router.chat([{"role": "user", "content": prompt}], None,
                                     role="guard", on_event=lambda kind, text: None)
            except Exception as exc:  # noqa: BLE001 — охранник упал: честнее спросить человека
                return False, "Охранник не ответил: " + str(exc)
            text = (result.text or "").strip()
            upper = text.upper()
            if upper.startswith("ALLOW"):
                return True, text
            if upper.startswith("DENY"):
                return False, text
            return False, "Охранник не дал однозначного ответа: " + text[:200]

        return judge

    # --- вопросы человеку ---

    def _ask_user(self, question: str, options) -> str | None:
        qid = "ask-" + uuid.uuid4().hex[:8]
        self.publish({"type": "ask.user", "id": qid, "question": question,
                      "options": list(options or [])})
        if self._ask_user_fn is None:
            return None
        return self._ask_user_fn(qid, question, list(options or []))

    # --- ход ---

    def _output_dir(self) -> Path:
        from ..core.paths import luna_home

        if self.cage is not None and getattr(self.cage, "ephemeral", True):
            import tempfile

            path = Path(tempfile.mkdtemp(prefix="luna-cage-"))
            self._temp_dirs.append(path)
            return path
        from ..core import newmoon

        return newmoon.redirect(luna_home() / "local" / "outputs", "outputs")

    def _cage_allows(self, name: str, tool=None) -> bool:
        cage = self.cage
        if cage is None:
            return True
        origin = getattr(tool, "origin", None)
        if origin:
            return cage.mcp_tool_allowed(origin[0], origin[1], name)
        return cage.tool_allowed(name)

    def cleanup(self) -> None:
        """Убрать временные папки работника (вывод, рабочая папка bash) и
        погасить MCP-серверы клетки. Повторный вызов безопасен."""
        import shutil

        scratch = getattr(self.ctx, "scratch_dir", None)
        if scratch is not None:
            self._temp_dirs.append(Path(scratch))
            self.ctx.scratch_dir = None
        dirs, self._temp_dirs = self._temp_dirs, []
        for path in dirs:
            shutil.rmtree(path, ignore_errors=True)
        if self.cage is not None:
            manager = getattr(self.tools, "mcp_manager", None)
            closer = getattr(manager, "close", None)
            if callable(closer):
                try:
                    closer()
                except Exception:  # noqa: BLE001 — уборка не падает
                    pass

    def _specs(self):
        specs = []
        for tool in self.tools.values():
            if self.mode == "plan" and tool.name in WRITE_TOOLS:
                continue  # в plan тулы записи модели даже не выдаются (ta)
            if not self._cage_allows(tool.name, tool):
                continue
            if tool.name == "goal" and self.goal.status not in ("active", "waiting"):
                continue  # без цели тул отчёта только путает
            specs.append(tool.spec(getattr(self, "ctx", None)))
        return specs

    def _model_label(self) -> str:
        if self.model_ref:
            return self.model_ref
        if self.settings is not None:
            return self.settings.get("model.main", "") or ""
        return ""

    def _emit(self, kind: str, text: str) -> None:
        if kind == "thinking":
            self._summarizer.feed(text)
            self.publish({"type": "agent.thinking", "text": text,
                          "block": self._summarizer.block})
        elif kind == "retry":
            # Автоповтор сети из роутера: отсчёт — уведомлением, не текстом
            # ответа (ЗАДАЧА-20).
            self.publish({"type": "notice", "level": "warn", "text": text})
        else:
            self.publish({"type": "agent.text", "text": text})

    def _summary_usage(self, result) -> None:
        """Учёт расхода пересказа: в общие итоги, но процент контекста —
        главного вызова, пересказ его не двигает."""
        self._total_in += result.usage.input
        self._total_out += result.usage.output
        price_in = price_out = 0.0
        if self.settings is not None:
            price_in = float(self.settings.get("model.price_in", 0.0) or 0.0)
            price_out = float(self.settings.get("model.price_out", 0.0) or 0.0)
        cost = (self._total_in * price_in + self._total_out * price_out) / 1_000_000.0
        self.publish({"type": "usage", "model": result.model or "fast",
                      "input": result.usage.input, "output": result.usage.output,
                      "cost": round(cost, 6),
                      "context_pct": round(self._context_pct, 2)})

    def _usage_event(self, result) -> None:
        self._total_in += result.usage.input
        self._total_out += result.usage.output
        price_in = 0.0
        price_out = 0.0
        if self.settings is not None:
            price_in = float(self.settings.get("model.price_in", 0.0) or 0.0)
            price_out = float(self.settings.get("model.price_out", 0.0) or 0.0)
        cost = (self._total_in * price_in + self._total_out * price_out) / 1_000_000.0
        ref = result.model or self._main_ref()
        key = self._window_key(ref)
        self._learn_listed(key, ref)
        chars = self._history_chars()
        if result.usage.input > 0:
            if chars:
                self._chars_per_token = max(1.0, min(8.0, chars / result.usage.input))
            grown = self._windows.accepted(key, result.usage.input, chars)
            if grown:
                self.publish({"type": "notice", "level": "info",
                              "text": "Модель приняла " + str(result.usage.input) +
                                      " токенов — больше заявленного. Окно считаю " +
                                      str(grown) + "."})
            window = self._windows.window(key)
            pct = min(100.0, 100.0 * result.usage.input / window)
        else:
            # Прерванный стрим и часть провайдеров не отдают usage — ноль
            # был бы враньём, лучше оценка по длине истории.
            window = self._windows.window(key)
            pct = self._estimate_pct()
        self._context_pct = pct
        self.publish({"type": "usage", "model": result.model or self._model_label(),
                      "input": result.usage.input, "output": result.usage.output,
                      "cost": round(cost, 6), "context_pct": round(pct, 2),
                      "window": window})

    def _window_key(self, ref: str) -> str:
        """Ключ модели в памяти об окнах; пусто — роутер его не даёт."""
        probe = getattr(self.router, "window_key", None)
        if not callable(probe) or not ref:
            return ""
        try:
            key, local = probe(ref)
        except Exception:  # noqa: BLE001 — модель не настроена: окно по настройке
            return ""
        if local:
            self._windows.mute(key)
        return key

    def _window(self) -> int:
        return self._windows.window(self._window_key(self._main_ref()))

    def _learn_listed(self, key: str, ref: str) -> None:
        """Раз в сутки спросить провайдера, какое у модели окно."""
        fetch = getattr(self.router, "model_window", None)
        if not callable(fetch) or not self._windows.needs_list(key):
            return
        try:
            tokens = int(fetch(ref) or 0)
        except Exception:  # noqa: BLE001 — списка нет: живём с цифрой по умолчанию
            tokens = 0
        before = self._windows.window(key)
        self._windows.set_listed(key, tokens)
        after = self._windows.window(key)
        if after != before:
            self.publish({"type": "notice", "level": "info",
                          "text": "Окно модели — " + str(after) +
                                  " токенов (по списку провайдера)."})

    def _history_chars(self) -> int:
        from .compact import history_chars

        return history_chars(self._history)

    def _estimate_pct(self) -> float:
        tokens = self._history_chars() / self._chars_per_token
        return min(100.0, 100.0 * tokens / self._window())

    def publish_context(self) -> None:
        """Оценка заполнения контекста — экрану, без вызова модели."""
        if self.goal.status:
            self.publish({"type": "goal.state", "status": self.goal.status,
                          "text": self.goal.text, "turns": self.goal.turns})
        self._context_pct = self._estimate_pct()
        price_in = price_out = 0.0
        if self.settings is not None:
            price_in = float(self.settings.get("model.price_in", 0.0) or 0.0)
            price_out = float(self.settings.get("model.price_out", 0.0) or 0.0)
        cost = (self._total_in * price_in + self._total_out * price_out) / 1_000_000.0
        self.publish({"type": "usage", "model": self._model_label(), "input": 0,
                      "output": 0, "cost": round(cost, 6), "estimate": True,
                      "context_pct": round(self._context_pct, 2)})

    # --- история и системный промпт ---

    def _state_snapshot(self) -> dict:
        """История без системного промпта, номер хода и отметки ходов."""
        offset = 1 if self._history and self._history[0].get("role") == "system" else 0
        # base64 картинок в журнал не пишем: в снимке только их файлы.
        return {"history": images.strip_history(self._history[offset:]),
                "turn": self._turn,
                "marks": [[t, i - offset] for t, i in self._turn_marks if i >= offset]}

    def load_history(self, messages, *, turn=None, marks=None, carry=None, goal=None) -> None:
        """Принять историю прошлой сессии (продолжение, luna --continue).

        Сообщения — как их собрал core.sessions.build_history: без
        системного промпта, его _ensure_system_prompt вставит первым.
        Счётчик ходов продолжается с числа реплик пользователя.
        """
        self._history = images.hydrate_history([dict(m) for m in messages])
        if marks is None:
            marks, n = [], 0
            for i, m in enumerate(self._history):
                if m.get("role") == "user":
                    n += 1
                    marks.append((n, i))
        self._turn_marks = [(int(t), int(i)) for t, i in marks]
        self._turn = int(turn) if turn is not None else len(self._turn_marks)
        self._queue = []
        self._carry = [dict(c) for c in (carry or [])]
        if getattr(self, "goal", None) is not None:  # снимок памяти без клиента
            self.goal.load(goal)
        self._last_sig = ""
        self._same_count = 0
        self._prompt_sig = None  # промпт вставится в новую историю заново

    def _current_prompt_sig(self) -> tuple:
        """От чего зависит промпт вне истории: режим, манера и её текст.

        Хэш текста — чтобы правка файла активной манеры (тулом или в
        редакторе из чата) подхватывалась со следующего хода, а не только
        переключение на другую манеру.
        """
        manner = ""
        digest = ""
        if self.settings is not None:
            manner = str(self.settings.get("agent.manner", "") or "")
            if manner:
                try:
                    from .manners import active

                    entry = active(self.settings, self.cwd)
                    if entry is not None:
                        digest = str(hash(entry["text"]))
                except Exception:  # noqa: BLE001 — подпись не должна ронять ход
                    digest = ""
        cage_sig = ""
        if self.cage is not None:
            cage_sig = str(hash((self.cage.name, self.cage.instructions, self.cage.prompt,
                                 json.dumps(self.cage.output_schema, sort_keys=True,
                                            ensure_ascii=False, default=str))))
        return (self.mode, manner, digest, cage_sig)

    def _reload_settings(self) -> None:
        """Настройки поменяли руками или другой процесс — подхватить перед ходом."""
        reloader = getattr(self.settings, "reload_if_changed", None)
        if not callable(reloader):
            return
        try:
            changes = reloader()
        except Exception as exc:  # noqa: BLE001 — битый файл: прошлые значения остаются
            title = getattr(exc, "title", "") or str(exc)
            self.publish({"type": "notice", "level": "warn",
                          "text": title + " — работаю на прошлых значениях."})
            return
        if changes:
            # манера, инструкции — пересобрать промпт; agent.mode — режим по
            # умолчанию для новых сессий, текущий режим (Shift+Tab) не трогаем
            self._prompt_sig = None

    def _ensure_system_prompt(self) -> None:
        """Собрать промпт к первому ходу; дальше — пересобрать, если сменились
        режим или манера (тул manner и mode.set действуют со следующего хода)."""
        sig = self._current_prompt_sig()
        if self._started and sig == self._prompt_sig:
            return
        content = build_system_prompt(self.cwd, self.mode, settings=self.settings,
                                      cage=self.cage)
        if self._system_suffix:
            content = content + "\n\n" + self._system_suffix
        if self._history and self._history[0].get("role") == "system":
            self._history[0] = {"role": "system", "content": content}
        else:
            self._history.insert(0, {"role": "system", "content": content})
            # отметки ходов — индексы в истории, промпт сдвинул их на один
            self._turn_marks = [(t, i + 1) for t, i in self._turn_marks]
        self._prompt_sig = sig

    def run_turn(self, text: str, attachments=None, goal: bool = False) -> str:
        """Один ход до финала. Возвращает причину turn.done."""
        self._reload_settings()
        self._active = True
        self._interrupt.clear()
        self._turn_tools = 0
        self._turn += 1
        turn = self._turn
        self._redo_stack.clear()  # новый ход хоронит отмену отката
        text, attachments = self._take_carry(text, attachments)
        if self._checkpoints is not None:
            self._checkpoints.begin_turn(turn)
        if not self._started:
            try:
                self._ensure_system_prompt()
            except Exception as exc:  # noqa: BLE001 — например, манера из настройки не найдена
                from ..core.errors import HumanError, unexpected

                err = exc if isinstance(exc, HumanError) else unexpected(exc, "сборка системного промпта")
                self.publish({"type": "error", "message": err.title,
                              "detail": err.detail or err.hint})
                self.publish({"type": "turn.done", "turn": turn, "reason": "error"})
                self._active = False
                return "error"
            self._started = True
            self.publish({"type": "session.start", "cwd": str(self.cwd),
                          "model": self._model_label(), "mode": self.mode})
        else:
            try:
                self._ensure_system_prompt()
            except Exception:  # noqa: BLE001 — пересборка не должна ронять ход: едем на старом промпте
                pass
        self.publish({"type": "turn.start", "turn": turn})
        if goal:
            # Реплику хода цели человек не писал: в журнал она идёт так же,
            # как подсказки харнесса, и продолженная сессия её увидит.
            self.publish({"type": "harness.nudge", "kind": "goal", "text": text})
        user_msg = self._user_message(text, attachments)
        found = images.message_images(user_msg)
        if found:
            # Итоговые (ужатые) картинки — событием: по нему журнал вернёт их
            # в историю, а лента покажет, что и какого размера ушло модели.
            self.publish({"type": "user.images", "images": [images.strip(p) for p in found]})
        self._turn_marks.append((turn, len(self._history)))
        self._history.append(user_msg)
        # 0 — без потолка: в живом чате тормоз — человек (Esc) и защита от
        # повторов; потолок нужен там, где смотреть некому (дети, -p, работники).
        max_steps = 0
        if self.settings is not None:
            max_steps = max(0, int(self.settings.get("agent.max_steps", 0) or 0))
        # Явный потолок клиента на один ход (luna -p --max-turns,
        # ЗАДАЧА-21): атрибут ставит клиент, настройку не трогаем.
        override = int(getattr(self, "max_steps_override", 0) or 0)
        if override > 0:
            max_steps = override
        reason = "end"
        try:
            # Явный --max-turns — ровно столько вызовов модели, без итогового.
            reason = self._steps(max_steps, summarize=override <= 0)
        except Exception as exc:  # noqa: BLE001 — ошибка хода — событие, не падение
            from ..core.errors import HumanError, unexpected

            err = exc if isinstance(exc, HumanError) else unexpected(exc, "ход агента")
            self.publish({"type": "error", "message": err.title, "detail": err.detail or err.hint,
                          "code": err.code, "data": getattr(err, "data", None) or {}})
            reason = "error"
        try:
            self._stash_leftovers()
        finally:
            self.publish({"type": "turn.done", "turn": turn, "reason": reason})
            self._active = False
        try:
            self._after_turn()
        except Exception as exc:  # noqa: BLE001 — прилив/уборка после хода не роняют сессию
            from ..core.errors import HumanError, unexpected

            err = exc if isinstance(exc, HumanError) else unexpected(exc, "после хода")
            self.publish({"type": "error", "message": err.title,
                          "detail": err.detail or err.hint})
        self.goal.after_turn(reason, goal, self._turn_tools)
        return reason

    def _stash_leftovers(self) -> None:
        """Вставки, которые ход не успел отдать модели, — в перенос."""
        if not self._queue:
            return
        left, self._queue = self._queue, []
        self._carry.extend(left)
        self.publish({"type": "user.carry", "count": len(self._carry)})
        self.publish({"type": "notice", "level": "info",
                      "text": "Луна не успела прочесть сообщений: " + str(len(self._carry)) +
                              ". Они уйдут вместе со следующим сообщением "
                              "(Enter на пустом поле — отправить сейчас)."})

    def _take_carry(self, text: str, attachments):
        """Начало хода: перенесённые вставки — перед текстом человека."""
        if self._queue:  # пришли в щель между концом прошлого хода и этим
            self._carry.extend(self._queue)
            self._queue = []
        if not self._carry:
            return text, attachments
        carried, self._carry = self._carry, []
        head = "\n\n".join(c["text"] for c in carried if c.get("text"))
        text = head + ("\n\n" + text if text else "")
        extra = [a for c in carried for a in (c.get("attachments") or [])]
        return text, extra + list(attachments or [])

    def _stall_nudge(self, result) -> bool:
        """Ответ без вызова тула похож на сорванное действие — подтолкнуть.

        Подсказка ложится в историю сообщением user в конверте харнесса и в
        журнал событием harness.nudge: продолженная сессия видит то же.
        """
        specs = self._specs()
        if not specs:
            return False
        from . import stall
        from ..core.envelope import compose

        names = [getattr(s, "name", "") for s in specs]
        kind = stall.diagnose(result.text, names)
        if not kind:
            return False
        text = compose("", [{"from": "harness", "text": stall.NUDGES[kind]}])
        self._history.append({"role": "user", "content": text})
        self.publish({"type": "harness.nudge", "kind": kind, "text": text})
        self.publish({"type": "notice", "level": "info", "text": stall.NOTICES[kind]})
        return True

    def _steps(self, max_steps: int, summarize: bool = True) -> str:
        nudge_limit = 2
        if self.settings is not None:
            nudge_limit = max(0, int(self.settings.get("agent.stall_nudges", 2) or 0))
        nudges = 0
        steps = itertools.count() if max_steps <= 0 else range(max_steps)
        for _step in steps:
            if self._interrupt.is_set():
                return "interrupted"
            try:
                result = self._model_chat(self._history, self._specs(), on_event=self._emit)
            except Exception:
                if self._interrupt.is_set():
                    # Отмена стрима могла и бросить: частичного текста нет,
                    # но ход всё равно честно помечен прерванным.
                    self._history.append({"role": "assistant",
                                          "content": "[ответ прерван человеком]"})
                    self.publish({"type": "agent.text.done"})
                    return "interrupted"
                raise
            self._summarizer.flush()
            for note in result.notes:
                self.publish({"type": "effort.note",
                              "model": result.model or self._model_label(),
                              "text": note})
            self._usage_event(result)
            if self._interrupt.is_set():
                # Стрим оборвали посреди ответа: частичный текст остаётся
                # в истории с пометкой, вызовы тулов НЕ выполняем.
                text = (result.text or "").rstrip()
                text = (text + "\n\n[ответ прерван человеком]") if text \
                    else "[ответ прерван человеком]"
                self._history.append({"role": "assistant", "content": text})
                self.publish({"type": "agent.text.done"})
                return "interrupted"
            assistant: dict = {"role": "assistant", "content": result.text}
            if result.tool_calls:
                assistant["tool_calls"] = [
                    {"id": c.id, "name": c.name, "arguments": c.arguments, "intent": c.intent}
                    for c in result.tool_calls]
            self._history.append(assistant)
            self.publish({"type": "agent.text.done"})
            if not result.tool_calls:
                if self._queue:
                    self._inject(self._queue.pop(0))
                    continue
                if nudges < nudge_limit and self._stall_nudge(result):
                    nudges += 1
                    continue
                return "end"
            stop = self._run_calls(result.tool_calls)
            if stop:
                return stop
            if self._interrupt.is_set():
                return "interrupted"
            if self._queue:
                self._inject(self._queue.pop(0))
        self.publish({"type": "notice", "level": "warn",
                      "text": "Лимит шагов исчерпан: " + str(max_steps)})
        return self._limit_summary(max_steps) if summarize else "limit"

    def _limit_summary(self, max_steps: int) -> str:
        """Последний шаг после лимита: тулы уже не выполняются, но модель
        говорит, на чём остановилась, — иначе ход обрывается молча.

        Тулы в запрос всё равно уходят: Anthropic не принимает историю с
        tool_use без их описаний. Вызовы из ответа просто отбрасываем.
        """
        from ..core.envelope import compose

        text = compose("", [{"from": "harness", "text": (
            "Лимит шагов на этот ход исчерпан (" + str(max_steps) + "). Инструменты больше "
            "не выполнятся. Коротко скажи человеку, что успела сделать, что осталось "
            "и с чего продолжить.")}])
        self._history.append({"role": "user", "content": text})
        self.publish({"type": "harness.nudge", "kind": "limit", "text": text})
        try:
            result = self._model_chat(self._history, self._specs(), on_event=self._emit)
        except Exception as exc:  # noqa: BLE001 — итог по желанию: лимит уже объявлен
            if self._interrupt.is_set():
                return "interrupted"
            self.publish({"type": "notice", "level": "warn",
                          "text": "Итог после лимита не получился: " + str(exc)[:200]})
            return "limit"
        self._summarizer.flush()
        self._usage_event(result)
        answer = (result.text or "").rstrip()
        if self._interrupt.is_set():
            answer = (answer + "\n\n[ответ прерван человеком]") if answer \
                else "[ответ прерван человеком]"
        if answer:
            self._history.append({"role": "assistant", "content": answer})
        self.publish({"type": "agent.text.done"})
        return "interrupted" if self._interrupt.is_set() else "limit"

    def _run_calls(self, calls) -> str | None:
        """Выполнить вызовы шага; вернуть причину остановки хода или None."""
        for call in calls:
            self._turn_tools += 1
            sig = call.name + ":" + json.dumps(call.arguments, ensure_ascii=False,
                                               sort_keys=True, default=str)
            if sig == self._last_sig:
                self._same_count += 1
            else:
                self._last_sig = sig
                self._same_count = 1
            if self._same_count >= LOOP_LIMIT:
                note = ("Защита от зацикливания: вызов " + call.name +
                        " с теми же аргументами повторяется " + str(self._same_count) +
                        " раз подряд. Ход остановлен; объясни человеку, что ты делаешь не так.")
                self._history.append({"role": "tool", "tool_call_id": call.id,
                                      "name": call.name, "content": note})
                self.publish({"type": "notice", "level": "warn", "text": note})
                return "limit"
            tool = self.tools.get(call.name)
            if tool is None:
                self._history.append({"role": "tool", "tool_call_id": call.id, "name": call.name,
                                      "content": "Нет такого тула: " + call.name})
                continue
            outcome = self._execute_tool(tool, call.arguments, call.intent, call.id)
            if outcome == "stop":
                return "interrupted"
            if self._interrupt.is_set():
                return "interrupted"
        return None

    def _execute_tool(self, tool, args: dict, intent: str, call_id: str,
                      human: bool = False) -> str | None:
        """Предохранитель + исполнение одного вызова; события tool.* и guard.*.

        human=True — вызов самого человека (!команда): Предохранитель не
        спрашивает и не блокирует, вердикт — allow by human (ЗАДАЧА-20).
        """
        self.publish({"type": "tool.call", "id": call_id, "name": tool.name,
                      "args": args, "intent": intent})
        if not self._cage_allows(tool.name, tool):
            # Вторая линия: реестр клетки уже отфильтрован, но тул мог прийти
            # чужим реестром или догрузкой — без выдачи не исполняем никогда.
            reason = "клетка: тул не выдан"
            self.publish({"type": "guard.verdict", "id": call_id, "decision": "deny",
                          "by": "cage", "reason": reason})
            self._deny(call_id, tool.name, reason)
            return None
        origin = getattr(tool, "origin", None)
        if self.cage is not None and origin:
            why = self.cage.mcp_args_check(origin[0], origin[1], args)
            if why:
                reason = "клетка: аргументы тула не по списку — " + why
                self.publish({"type": "guard.verdict", "id": call_id, "decision": "deny",
                              "by": "cage", "reason": reason})
                self._deny(call_id, tool.name, reason)
                return None
        if human:
            self.publish({"type": "guard.verdict", "id": call_id,
                          "decision": "allow", "by": "human",
                          "reason": "Команда самого человека: Предохранитель не спрашивает"})
            result = tool.run(self.ctx, args)
            self._record_result(tool.name, call_id, result)
            return None
        decision = self.guard.decide(tool.name, tool.is_mutating(args), args, intent, self.mode)
        final_args = args
        if decision.decision == "ask":
            answer = self._ask_human(call_id, tool.name, args, intent, decision)
            verdict, by, reason, final_args = answer
            self.publish({"type": "guard.verdict", "id": call_id, "decision": verdict,
                          "by": by, "reason": reason})
            if verdict != "allow":
                self._deny(call_id, tool.name, reason)
                return "stop" if by == "human-stop" else None
        else:
            self.publish({"type": "guard.verdict", "id": call_id, "decision": decision.decision,
                          "by": decision.by, "reason": decision.reason})
            if decision.decision == "deny":
                self._deny(call_id, tool.name, decision.reason)
                return None
        if tool.name == "bash" and self._checkpoints is not None:
            self._checkpoints.note_bash(self.cwd)  # git-пометка хода до команды
        result = tool.run(self.ctx, final_args)
        if result.ok and tool.name in ("write", "edit") and self._checkpoints is not None:
            raw = final_args.get("path", "")
            path = Path(raw) if raw else None
            if path is not None:
                self._checkpoints.note_after(path if path.is_absolute() else self.cwd / path)
        self._record_result(tool.name, call_id, result)
        if result.data and result.data.get("todo_items") is not None:
            self.publish({"type": "todo", "items": result.data["todo_items"]})
        return None

    def _record_result(self, name: str, call_id: str, result) -> None:
        """Результат тула — в ленту и историю; картинки (read, MCP) — частями
        сообщения, в событие — только их файлы, без base64."""
        limit = 8000
        if self.settings is not None:
            limit = int(self.settings.get("tools.output_limit", 8000) or 8000)
        output, _path = truncate_output(result.text, limit, self.ctx.output_dir, name)
        output = redact(output, self.secrets)
        summary = output.splitlines()[0][:200] if output else ""
        parts, notes = self._tool_images((result.data or {}).get("images") or [])
        if notes:
            output = (output + "\n" if output else "") + "\n".join(notes)
        event = {"type": "tool.result", "id": call_id, "ok": result.ok,
                 "summary": summary, "output": output}
        if parts:
            event["images"] = [images.strip(p) for p in parts]
        self.publish(event)
        message = {"role": "tool", "tool_call_id": call_id, "name": name, "content": output}
        if parts:
            message["images"] = parts
        self._history.append(message)

    def _tool_images(self, raw: list) -> tuple[list, list]:
        """Картинки из данных результата → (части с файлами, пометки об отказах)."""
        parts, notes = [], []
        for item in raw:
            if not isinstance(item, dict):
                continue
            try:
                if item.get("ref") and item.get("data"):
                    parts.append(dict(item, type="image"))  # уже готова (read)
                elif item.get("ref"):
                    part = images.hydrate(dict(item, type="image"))
                    if not images.is_image(part):
                        notes.append(part.get("text", ""))
                        continue
                    parts.append(part)
                elif item.get("data"):
                    parts.append(images.from_b64(str(item["data"]), str(item.get("media_type") or ""),
                                                 str(item.get("name") or ""), settings=self.settings,
                                                 folder=self._images_folder()))
            except images.ImageError as exc:
                notes.append("[картинка не приложена: " + str(exc) + "]")
        return parts, notes

    def _images_folder(self) -> Path | None:
        # Эфемерная клетка (работник) не мусорит в общее хранилище Луны.
        if self.cage is not None and getattr(self.cage, "ephemeral", True):
            return Path(self.ctx.output_dir) / "images"
        return None

    def _user_message(self, text: str, attachments) -> dict:
        """Сообщение человека: текст плюс картинки-вложения (файлы, буфер, клиент)."""
        parts: list = []
        for item in attachments or []:
            try:
                if isinstance(item, str):
                    path = Path(item).expanduser()
                    if not path.is_absolute():
                        path = self.cwd / path
                    # @путь к обычному файлу — просто текст, его прочтут тулом.
                    if images.looks_like_image_path(path) and path.is_file():
                        parts.append(images.from_path(path, settings=self.settings,
                                                      folder=self._images_folder()))
                elif isinstance(item, dict) and item.get("data"):
                    parts.append(images.from_b64(str(item["data"]), str(item.get("media_type") or ""),
                                                 str(item.get("name") or ""), settings=self.settings,
                                                 folder=self._images_folder()))
                elif isinstance(item, dict) and item.get("ref"):
                    # Файл от чата (буфер, перетащили) — сырой: ужать по настройкам.
                    part = images.from_path(str(item["ref"]), settings=self.settings,
                                            folder=self._images_folder())
                    if item.get("name"):
                        part["name"] = str(item["name"])
                    parts.append(part)
            except images.ImageError as exc:
                parts.append({"type": "text", "text": "[картинка не приложена: " + str(exc) + "]"})
                self.publish({"type": "notice", "level": "warn",
                              "text": "Картинка не приложена: " + str(exc)})
        if not parts:
            return {"role": "user", "content": text}
        return {"role": "user", "content": [{"type": "text", "text": text}] + parts}

    def _inject(self, item: dict) -> None:
        """Сообщение из очереди — следующим шагом идущего хода."""
        message = self._user_message(item["text"], item.get("attachments"))
        self._history.append(message)
        event = {"type": "user.inject", "text": item["text"]}
        found = images.message_images(message)
        if found:
            event["images"] = [images.strip(p) for p in found]
        self.publish(event)
        self.publish({"type": "notice", "level": "info",
                      "text": "Сообщение из очереди ушло следующим шагом"})

    def _vision_ctl(self):
        if self._vision is None:
            from .vision import Vision

            self._vision = Vision(self.router, self.settings, self.publish)
        return self._vision

    def _main_ref(self) -> str:
        if self.model_ref:
            return self.model_ref
        role_ref = getattr(self.router, "role_ref", None)
        return str(role_ref("main") or "") if callable(role_ref) else ""

    def _model_chat(self, messages, tools, *, on_event=None):
        """Вызов главной модели; не влезло в окно — ужать историю и повторить."""
        from ..router.errors import is_context_overflow

        for attempt in range(3):
            try:
                return self._model_call(messages, tools, on_event=on_event)
            except Exception as exc:
                if self._interrupt.is_set() or not is_context_overflow(exc):
                    raise
                own = messages is self._history
                self._learn_overflow(exc)
                if attempt == 2 or not own or not self._shrink(attempt):
                    self.publish({"type": "notice", "level": "warn",
                                  "text": "Ужимать контекст больше нечего: начни новую "
                                          "сессию или возьми модель с окном побольше."})
                    raise
                messages = self._history

    def _learn_overflow(self, exc) -> None:
        key = self._window_key(self._main_ref())
        text = "Не влезло в окно модели"
        if key:
            estimate = int(self._history_chars() / self._chars_per_token)
            window = self._windows.refused(key, str(getattr(exc, "body", "") or exc), estimate)
            text += " (≈" + str(window) + " токенов)"
            if self._windows.manual() > window:
                text += "; настройка model.context_tokens больше настоящего окна — поставь 0"
        self.publish({"type": "notice", "level": "warn",
                      "text": text + ". Ужимаю историю и повторяю."})

    def _shrink(self, attempt: int) -> bool:
        """Освободить место посреди хода: сперва «прилив», потом старые выводы."""
        if self.settings is not None and not self.settings.get("compact.enabled", True):
            return False
        from .compact import history_chars, prune_tool_outputs

        before = history_chars(self._history)
        if attempt == 0:
            self._do_compact("", quiet=True)
            if history_chars(self._history) < before * 0.8:
                return True
        history, freed = prune_tool_outputs(self._history, keep=3 if attempt == 0 else 0)
        if freed:
            self._history = history
            self.publish({"type": "notice", "level": "info",
                          "text": "Убрала из контекста старые выводы тулов."})
        return history_chars(self._history) < before

    def _model_call(self, messages, tools, *, on_event=None):
        """Вызов главной модели с картинками по её зрению.

        Отказ провайдера из-за картинки не роняет ход: модель помечается
        слепой, и тот же запрос уходит с описаниями вместо картинок.
        """
        from ..router.errors import is_blind_model, is_image_refusal, is_image_suspect
        from .compact import repair_history
        from .vision import has_images

        messages = repair_history(messages)
        vision = self._vision_ctl()
        ref = self._main_ref()
        view = vision.view(messages, ref)
        try:
            return self.router.chat(view, tools, ref=self.model_ref, on_event=on_event)
        except Exception as exc:
            if (self._interrupt.is_set() or not has_images(view) or not is_image_suspect(exc)
                    or vision.mode() != "auto"):
                raise
            if self._main_ref() != ref:
                # Модель сменили посреди запроса: картинки собраны не под неё.
                return self._model_call(messages, tools, on_event=on_event)
            explicit = is_image_refusal(exc)
            body = str(getattr(exc, "body", "") or exc)
            vision.mark_blind(ref, persist=is_blind_model(exc), why=body)
            what = (" отказалась от картинки" if explicit else
                    " не приняла запрос с картинкой (HTTP " + str(getattr(exc, "http_status", "")) + ")")
            self.publish({"type": "notice", "level": "warn",
                          "text": "Модель " + (ref or "") + what + ": "
                                  + body[:160].replace("\n", " ") + " — повторяю без картинок"})
        try:
            return self.router.chat(vision.view(messages, ref), tools, ref=self.model_ref,
                                    on_event=on_event)
        except Exception:
            if not explicit:
                # Без картинок тоже отказ — дело было не в них: зрение не отнимаем.
                vision.unmark_blind(ref)
            raise

    def _deny(self, call_id: str, tool_name: str, reason: str) -> None:
        text = denied_text(reason)
        self.publish({"type": "tool.result", "id": call_id, "ok": False,
                      "summary": text, "output": text})
        self._history.append({"role": "tool", "tool_call_id": call_id,
                              "name": tool_name, "content": text})

    def _ask_human(self, call_id: str, tool_name: str, args: dict, intent: str,
                   decision) -> tuple[str, str, str, dict]:
        """guard.ask → ответ клиента. Нет канала — отказ с понятной причиной."""
        choices = ["yes", "no", "edit", "always", "always_project",
                   "no_replace", "stop"]
        self.publish({"type": "guard.ask", "id": call_id, "tool": tool_name, "args": args,
                      "intent": intent, "risk": decision.risk, "reason": decision.reason,
                      "choices": choices})
        if self.ask_guard_fn is None:
            return ("deny", "human", "Нет канала подтверждения (headless без терминала): "
                    "по умолчанию отказ", args)
        answer = self.ask_guard_fn({"type": "guard.ask", "id": call_id, "tool": tool_name,
                                    "args": args, "intent": intent, "risk": decision.risk,
                                    "reason": decision.reason, "choices": choices})
        if not isinstance(answer, dict):
            return ("deny", "human", "Человек не ответил", args)
        choice = answer.get("decision", "no")
        # Клиент без человека (headless, ЗАДАЧА-21) объясняет вердикт
        # своей причиной: «разрешено шаблоном --allow», «hard_block не
        # разрешается» — она честнее общей фразы и уходит в guard.verdict.
        own_reason = str(answer.get("reason") or "")
        if choice == "yes":
            return ("allow", "human", own_reason or "Человек разрешил", args)
        if choice == "always":
            self.guard.remember_always(decision.risk)
            return ("allow", "human", "Человек разрешил и сказал «дальше без вопросов»", args)
        if choice == "always_project":
            # «Больше не спрашивать для такого в этом проекте»: уровень
            # риска пишется в глобальные настройки по ключу папки (guard.always_rank_projects).
            self.guard.remember_always_project(decision.risk)
            return ("allow", "human", "Человек разрешил и сказал «в этом "
                    "проекте для такого больше не спрашивать»", args)
        if choice == "no_replace":
            # «Нет, и вот что вместо»: текст человека уходит модели в
            # причине отказа — она обязана следовать ему, а не повторять вызов.
            text = str(answer.get("text") or
                       (answer.get("args") or {}).get("text") or "").strip()
            reason = "Человек отказал"
            if text:
                reason += ". Вместо этого человек велит: " + text
            return ("deny", "human", reason, args)
        if choice == "edit":
            new_args = answer.get("args")
            if not isinstance(new_args, dict):
                return ("deny", "human", "Правка без новых аргументов не принята", args)
            # Правленые аргументы проходят жёсткие блоки Предохранителя ещё раз:
            # режимный ask человек уже ответил, а необратимое и утечки обязаны
            # сработать и на новых данных; второй раз не спрашиваем — отказ.
            hard = self.guard.hard_block(tool_name, new_args)
            if hard is not None:
                return ("deny", hard.by, "Правленые аргументы не прошли Предохранитель: " +
                        hard.reason, args)
            return ("allow", "human", "Человек отредактировал и разрешил", new_args)
        if choice == "stop":
            return ("deny", "human-stop", own_reason or "Человек отменил весь ход", args)
        return ("deny", "human", own_reason or "Человек отказал", args)

    # --- откат: /undo, /rewind, /redo (ЗАДАЧА-13) ---

    def _journal(self, kind: str, data: dict) -> None:
        """Запись своего вида в журнал сессии, если клиент его поставил.

        К записи прикладывается снимок памяти после операции: продолжение
        (--continue) восстанавливает историю с него, а не пытается заново
        проиграть откат или сводку по событиям ленты.
        """
        if self.journal is not None:
            try:
                data = dict(data, state=self._state_snapshot())
                self.journal.append({"kind": kind, "data": data, "ts": time.time()})
            except Exception:  # noqa: BLE001 — журнал не роняет откат
                pass

    def turns_overview(self) -> list:
        """[(номер хода, первая строка сообщения человека)] — список для /rewind."""
        out = []
        for turn, idx in self._turn_marks:
            text = ""
            if 0 <= idx < len(self._history):
                content = self._history[idx].get("content")
                if isinstance(content, str):
                    text = content
                elif isinstance(content, list):
                    text = " ".join(str(p.get("text", "")) for p in content
                                    if isinstance(p, dict))
            out.append((turn, text.split("\n")[0][:60]))
        return out

    def undo(self):
        """Откатить последнее сообщение человека, каким бы оно ни было.

        Порядок — от свежего: ещё не прочитанное моделью (вставка в идущий
        ход, очередь, перенос) — просто снимается, даже посреди хода;
        вставка, которую модель уже взяла, — разговор режется перед ней
        (файлы не трогаем: чекпоинты — по ходам); сообщение, начавшее
        ход, — откат хода целиком, как раньше.
        """
        for store, where in ((self._queue, "queue"), (self._deferred, "deferred"),
                             (self._carry, "carry")):
            if store:
                item = store.pop()
                self._redo_stack.append({"kind": "unsent", "item": item, "where": where})
                del self._redo_stack[:-5]
                text = str(item.get("raw", item.get("text")) or "")
                self.publish({"type": "session.unsent", "text": text})
                if where == "carry":
                    self.publish({"type": "user.carry", "count": len(self._carry)})
                self.publish({"type": "notice", "level": "info",
                              "text": "Сообщение снято, модель его не видела. "
                                      "/redo — вернуть."})
                return None
        if self._active:
            self.publish({"type": "notice", "level": "warn",
                          "text": "Идёт ход — откатить можно только ещё не "
                                  "прочитанное; остальное — когда ход закончится."})
            return None
        from ..core.envelope import harness_only

        # Подсказки харнесса — не сообщения человека: /undo их пропускает.
        last_user = next((i for i in range(len(self._history) - 1, -1, -1)
                          if self._history[i].get("role") == "user"
                          and not harness_only(self._history[i].get("content"))), None)
        turn_starts = {i for _t, i in self._turn_marks}
        if last_user is not None and last_user not in turn_starts \
                and self._turn_marks and last_user > self._turn_marks[-1][1]:
            return self._undo_inject(last_user)
        return self.rewind_to(self._turn - 1, "both")

    def _undo_inject(self, index: int):
        """Срезать разговор перед вставкой, которую модель уже прочла."""
        tail = self._history[index:]
        self._history = self._history[:index]
        self._last_sig = ""
        self._same_count = 0
        self._redo_stack.append({"kind": "inject", "history_tail": tail,
                                 "cut_index": index})
        del self._redo_stack[:-5]
        content = tail[0].get("content")
        text = content if isinstance(content, str) else ""
        self._journal("rewind", {"to_turn": self._turn, "from_turn": self._turn,
                                 "scope": "talk", "message": True, "files": [],
                                 "skipped": []})
        self.publish({"type": "session.rewound", "turn": self._turn, "scope": "talk",
                      "message": True, "text": text, "files": 0})
        self.publish_context()
        self.publish({"type": "notice", "level": "info",
                      "text": "Снято сообщение, отправленное во время хода: модель "
                              "забыла его и всё, что было после. Файлы не тронуты. "
                              "/redo — вернуть."})
        return None

    def _redo_message(self, entry: dict):
        if entry["kind"] == "unsent":
            if self._active and entry["where"] != "carry":
                getattr(self, "_" + entry["where"]).append(entry["item"])
            else:
                self._carry.append(entry["item"])
                self.publish({"type": "user.carry", "count": len(self._carry)})
            self._redo_stack.pop()
            self.publish({"type": "session.redone", "message": "unsent",
                          "text": str(entry["item"].get("raw", entry["item"].get("text")) or "")})
            self.publish({"type": "notice", "level": "info",
                          "text": "Сообщение возвращено — модель его получит."})
            return None
        if self._active:
            self.publish({"type": "notice", "level": "warn",
                          "text": "Идёт ход — redo возможен, когда он закончится."})
            return None
        self._redo_stack.pop()
        if len(self._history) != entry["cut_index"]:
            self.publish({"type": "notice", "level": "info",
                          "text": "Разговор изменился после отката — вернуть нельзя."})
            return None
        self._history = self._history + entry["history_tail"]
        self._journal("redo", {"turn": self._turn, "scope": "talk", "message": True,
                               "files": []})
        self.publish({"type": "session.redone", "turn": self._turn, "message": "inject"})
        self.publish_context()
        self.publish({"type": "notice", "level": "info",
                      "text": "Сообщение и то, что было после, — снова в памяти."})
        return None

    def rewind_command(self, turn=None, scope: str = "both"):
        """Команда rewind: без номера — список ходов, с номером — откат."""
        if turn is None:
            overview = self.turns_overview()
            if not overview:
                self.publish({"type": "notice", "level": "info",
                              "text": "Ходов пока не было — откатывать нечего."})
                return None
            lines = ["Ходы сессии ( /rewind N — вернуть состояние после хода N;"
                     " можно добавить files, talk или both ):"]
            for number, preview in overview:
                lines.append("  " + str(number) + " · " + preview)
            self.publish({"type": "notice", "level": "info", "text": "\n".join(lines)})
            return None
        try:
            target = int(turn)
        except (TypeError, ValueError):
            self.publish({"type": "notice", "level": "warn",
                          "text": "Не понял номер хода: " + str(turn)})
            return None
        if scope not in ("files", "talk", "both"):
            scope = "both"
        return self.rewind_to(target, scope)

    def rewind_to(self, target: int, scope: str = "both"):
        """Откат к состоянию после хода target: файлы, разговор или оба.

        Файл, который человек правил руками после хода (содержимое не
        сошлось с записанным «после»), молча не затирается: спрашиваем
        через ask_user, а без канала — пропускаем и честно докладываем.
        """
        if self._active:
            self.publish({"type": "notice", "level": "warn",
                          "text": "Идёт ход — откат возможен, когда он закончится."})
            return None
        if target < 0 or target >= self._turn:
            note = "Откатывать нечего." if self._turn < 1 else \
                "Уже на ходе " + str(self._turn) + " — откат не нужен."
            self.publish({"type": "notice", "level": "info", "text": note})
            return None
        from_turn = self._turn
        report = {"restored": [], "failed": [], "no_snapshot": [],
                  "conflicts": [], "previous": {}, "notes": []}
        if scope in ("files", "both"):
            if self._checkpoints is None:
                report["notes"].append("чекпоинты выключены — файлы не откатываю")
            else:
                plan = self._checkpoints.plan_restore(target)
                overwrite = False
                if plan["conflicts"]:
                    overwrite = self._ask_conflicts([c["path"] for c in plan["conflicts"]])
                    if overwrite is None:
                        self.publish({"type": "notice", "level": "info",
                                      "text": "Откат отменён — ничего не трогаю."})
                        return None
                report = self._checkpoints.restore_to(target, overwrite_conflicts=overwrite)
        removed_history: list = []
        removed_marks: list = []
        cut_index = None
        if scope in ("talk", "both"):
            for turn_no, idx in self._turn_marks:
                if turn_no > target:
                    cut_index = idx
                    break
            if cut_index is not None:
                removed_history = self._history[cut_index:]
                removed_marks = [(t, i) for t, i in self._turn_marks if t > target]
                self._history = self._history[:cut_index]
                self._turn_marks = [(t, i) for t, i in self._turn_marks if t <= target]
                self._turn = target
                self._last_sig = ""
                self._same_count = 0
        if self._checkpoints is not None:
            # Линия времени раздвоилась: записи мёртвых ходов в манифесте
            # сбрасываем, иначе переиспользованные номера ходов смешают
            # снимки разных линий. Redo держит шаг в памяти агента.
            self._checkpoints.forget_after(target)
        changed = bool(report["restored"] or removed_history)
        if changed:
            self._redo_stack.append({
                "to_turn": target, "from_turn": from_turn, "scope": scope,
                "history_tail": removed_history, "marks_tail": removed_marks,
                "cut_index": cut_index,
                "file_prev": report["previous"],
                "file_restored": {p: self._checkpoints_state(p) for p in report["restored"]},
            })
            if len(self._redo_stack) > 5:
                self._redo_stack.pop(0)
        self._journal("rewind", {"to_turn": target, "from_turn": from_turn,
                                 "scope": scope, "files": report["restored"],
                                 "skipped": report["conflicts"] + report["failed"]})
        self.publish({"type": "session.rewound", "turn": target, "scope": scope,
                      "files": len(report["restored"])})
        if scope in ("talk", "both"):
            self.publish_context()
        parts = ["Откат к состоянию после хода " + str(target) +
                 " (был ход " + str(from_turn) + ")."]
        if scope in ("talk", "both") and removed_history:
            parts.append("Разговор: модель забыла ходы после " + str(target) + ".")
        if report["restored"]:
            parts.append("Файлов возвращено: " + str(len(report["restored"])) + ".")
        if report["conflicts"]:
            parts.append("Пропущены как правленые вручную: " +
                         ", ".join(report["conflicts"]) + ".")
        if report["failed"]:
            parts.append("Не удалось вернуть: " + ", ".join(report["failed"]) + ".")
        if report["no_snapshot"]:
            parts.append("Без снимка (файл больше лимита): " +
                         ", ".join(report["no_snapshot"]) + ".")
        for note in report["notes"]:
            parts.append(note + ".")
        if changed:
            parts.append("/redo — вернуть откат.")
        self.publish({"type": "notice", "level": "info", "text": " ".join(parts)})
        return None

    def _checkpoints_state(self, path):
        if self._checkpoints is None:
            return None
        return self._checkpoints.state_of(path)

    def _ask_conflicts(self, paths: list):
        """Спросить про файлы, правленые вручную. True — затирать, False —
        пропустить, None — отменить откат. Без канала — False (безопасно)."""
        if self._ask_user_fn is None:
            return False
        question = ("Файлы изменены вручную после хода агента: " +
                    ", ".join(paths) + ". Перезаписать их при откате?")
        options = ["Пропустить эти файлы", "Перезаписать и их", "Отменить откат"]
        answer = self._ask_user(question, options)
        if answer is None:
            return False
        if answer == options[1]:
            return True
        if answer == options[2]:
            return None
        return False

    def redo(self):
        """Вернуть последний откат (хотя бы на шаг): файлы и разговор."""
        if self._redo_stack and self._redo_stack[-1].get("kind") in ("unsent", "inject"):
            return self._redo_message(self._redo_stack[-1])
        if self._active:
            self.publish({"type": "notice", "level": "warn",
                          "text": "Идёт ход — redo возможен, когда он закончится."})
            return None
        if not self._redo_stack:
            self.publish({"type": "notice", "level": "info",
                          "text": "Возвращать нечего: отката не было."})
            return None
        entry = self._redo_stack[-1]
        scope = entry["scope"]
        restored_files: list = []
        skipped_files: list = []
        talk_back = False
        if scope in ("files", "both") and self._checkpoints is not None:
            todo = {}
            for path, prev in entry["file_prev"].items():
                left = entry["file_restored"].get(path)
                current = self._checkpoints.state_of(path)
                if left is not None and not self._same_state(current, left):
                    skipped_files.append(path)  # после отката файл трогали
                    continue
                todo[path] = prev
            done, failed = self._checkpoints.apply_states(todo)
            restored_files = done
            skipped_files += failed
        if scope in ("talk", "both") and entry["history_tail"]:
            cut = entry["cut_index"]
            if cut is not None and len(self._history) == cut:
                self._history = self._history + entry["history_tail"]
                self._turn_marks = self._turn_marks + entry["marks_tail"]
                self._turn = entry["from_turn"]
                talk_back = True
            else:
                skipped_files.append("(разговор изменился после отката)")
        self._redo_stack.pop()
        self._journal("redo", {"turn": entry["from_turn"], "scope": scope,
                               "files": restored_files})
        if talk_back:
            # Лента возвращает срезанный откатом хвост по этому событию.
            self.publish({"type": "session.redone", "turn": entry["from_turn"]})
            self.publish_context()
        parts = ["Откат возвращён: снова состояние после хода " +
                 str(entry["from_turn"]) + "."]
        if restored_files:
            parts.append("Файлов переписано: " + str(len(restored_files)) + ".")
        if skipped_files:
            parts.append("Пропущено: " + ", ".join(skipped_files) + ".")
        self.publish({"type": "notice", "level": "info", "text": " ".join(parts)})
        return None

    @staticmethod
    def _same_state(a, b) -> bool:
        from ..core.checkpoints import same_state

        return same_state(a, b)

    # --- сжатие контекста: «прилив» (ЗАДАЧА-13) ---

    def _after_turn(self) -> None:
        """После хода: отложенное ручное сжатие или автопорог."""
        try:
            if self._compact_pending is not None:
                hint, self._compact_pending = self._compact_pending, None
                self._do_compact(hint)
                return
            if self.settings is None or not self.settings.get("compact.enabled", True):
                return
            if self._windows.probing(self._window_key(self._main_ref())):
                return  # цифру окна проверит жизнь: перерастём — сервер скажет
            threshold = int(self.settings.get("compact.threshold_pct", 80) or 80)
            if self._context_pct >= threshold:
                self._compact_warned = False
                self._do_compact("")
            elif self._context_pct >= threshold - 10 \
                    and not getattr(self, "_compact_warned", False):
                # Предупреждение заранее: до автосжатия осталось ≤10% окна
                # сверх порога — один раз, пока порог не сработает (ЗАДАЧА-20).
                self._compact_warned = True
                self.publish({"type": "notice", "level": "warn",
                              "text": "До автосжатия осталось около "
                                      + str(max(0, threshold - int(self._context_pct)))
                                      + "% окна (порог «прилива» — "
                                      + str(threshold) + "%). Что важно не "
                                      "потерять — скажи /compact с фокусом "
                                      "или допиши в AGENTS.md (#…)."})
            elif self._context_pct < threshold - 15:
                self._compact_warned = False
        except Exception:  # noqa: BLE001 — сжатие не роняет агента
            pass

    def compact_now(self, hint: str = ""):
        """Команда /compact: вручную; во время хода — отложенно до его конца."""
        if self._active:
            self._compact_pending = hint
            self.publish({"type": "notice", "level": "info",
                          "text": "Прилив будет после хода."})
            return None
        self._do_compact(hint)
        return None

    def _do_compact(self, hint: str, quiet: bool = False) -> None:
        if self.settings is not None and not self.settings.get("compact.enabled", True):
            self.publish({"type": "notice", "level": "info",
                          "text": "Сжатие выключено настройкой compact.enabled."})
            return
        from .compact import compact_history, history_chars

        keep = 2
        template = ""
        if self.settings is not None:
            keep = int(self.settings.get("compact.keep_turns", 2) or 2)
            template = str(self.settings.get("compact.prompt", "") or "")
        before_chars = history_chars(self._history)
        before_count = len(self._history)
        before_pct = round(self._context_pct or self._estimate_pct(), 1)
        # Начало и конец — событиями: чат катит волну прилива, пока идёт сводка.
        self.publish({"type": "context.compacting", "before_pct": before_pct})
        try:
            outcome = compact_history(self.router, self._history, self._turn_marks,
                                      keep_turns=keep, hint=hint,
                                      prompt_template=template,
                                      todos=list(self.ctx.todos),
                                      goal=self.goal.text if self.goal.status != "done" else "")
        except Exception as exc:  # noqa: BLE001 — модель сводки упала: история цела
            self.publish({"type": "context.compact_end"})
            self.publish({"type": "notice", "level": "warn",
                          "text": "Прилив не удался (" + str(exc)[:120] +
                                  ") — история не тронута."})
            return
        if outcome is None:
            self.publish({"type": "context.compact_end"})
            if quiet:
                return
            self.publish({"type": "notice", "level": "info",
                          "text": "Сжимать пока нечего: история короткая."})
            return
        self._history = outcome["history"]
        self._turn_marks = outcome["marks"]
        self._redo_stack.clear()
        after_chars = history_chars(self._history)
        after_pct = round(before_pct * after_chars / before_chars, 1) if before_chars \
            else round(self._estimate_pct(), 1)
        self._context_pct = after_pct
        self._journal("compact", {"before_pct": before_pct, "after_pct": after_pct,
                                  "summary": outcome["summary"],
                                  "summarized_turns": outcome["summarized"],
                                  "kept_turns": outcome["kept"]})
        self.publish({"type": "context.compacted", "before_pct": before_pct,
                      "after_pct": after_pct,
                      "before_messages": before_count,
                      "after_messages": len(self._history),
                      "summarized_turns": outcome["summarized"],
                      # Сводку и список «перечитать» видит и человек (клик
                      # по разделителю прилива), а не только модель.
                      "summary": outcome["summary"],
                      "reread": outcome.get("reread") or []})
        self.publish({"type": "notice", "level": "info",
                      "text": "Прилив: контекст сжат — было ~" + str(before_pct) +
                              "%, стало ~" + str(after_pct) + "% (сводкой заменено ходов: " +
                              str(len(outcome["summarized"])) + ")."})
