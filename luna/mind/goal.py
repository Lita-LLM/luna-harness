"""Цель (/goal): Луна сама продолжает ходы, пока цель не достигнута.

Как у Codex: «готово» объявляет модель после проверки по требованиям,
«тупик» останавливает, только если держится три продолжения подряд, а
продолжение без единого тула, прерывание, ошибка или защита от повторов
ставят цель на паузу. Потолка на число ходов нет: тормозят человек и эти
защиты. Пока ждать нечего, кроме фоновой команды, Луна спит без токенов.
"""

from __future__ import annotations

from ..core.envelope import compose
from ..tools.registry import Tool, ToolResult

BLOCKED_AFTER = 3

CONTINUE = """Цель от человека — действует, пока не достигнута:
<цель>
{goal}
</цель>
Продолжение №{n}. Не сужай и не подменяй цель: сделай следующий настоящий шаг к ней тулами, а не рассказом о намерениях.
Всё сделано — пройди по каждому требованию цели, проверь доказательства (файлы, вывод команд, тесты) и вызови goal(action="done", text=что сделано и чем проверено).
Не выходит — ищи другой путь. goal(action="blocked", text=что мешает) — только если без человека никак: цель остановится, когда тупик держится {after} продолжения подряд.
Остаётся лишь ждать фоновую команду — goal(action="wait"): ты уснёшь и проснёшься, когда она закончится."""


class Goal:
    """Цель одного агента: состояние, продолжения и остановки."""

    def __init__(self, agent):
        self.agent = agent
        self.text = ""
        self.status = ""     # "" | active | waiting | paused | done
        self.turns = 0       # сколько продолжений уже было
        self.blocked = 0     # сколько продолжений подряд кончились тупиком
        self._reported = False

    @property
    def active(self) -> bool:
        return self.status == "active"

    # --- команды человека -----------------------------------------------------

    def command(self, kind: str, text: str = "") -> None:
        if kind == "goal.wake":
            return  # уже разбужена: клиент лишь запускает воркер
        if kind == "goal.set":
            text = text.strip()
            if not text:
                return
            self.text, self.turns, self.blocked = text, 0, 0
            self._change("active", "◎ Цель поставлена: иду к ней сама. Esc — пауза, /goal clear — убрать.")
        elif not self.status:
            self._notice("Цели нет. Поставить: /goal <что сделать>.")
        elif kind == "goal.pause":
            self._change("paused", "◎ Цель на паузе. Продолжить: /goal resume.")
        elif kind == "goal.resume":
            self.blocked = 0
            self._change("active", "◎ Продолжаю цель.")
        elif kind == "goal.clear":
            self.text = ""
            self._change("", "◎ Цель убрана.")
        else:
            names = {"active": "идёт", "waiting": "ждёт фоновую команду",
                     "paused": "на паузе", "done": "достигнута"}
            self._notice("◎ Цель " + names.get(self.status, self.status) + " (продолжений: "
                         + str(self.turns) + "): " + self.text)

    # --- ход цели ---------------------------------------------------------------

    def next_prompt(self) -> str | None:
        """Текст следующего продолжения; None — продолжать нечего."""
        if not self.active:
            return None
        self.turns += 1
        self._reported = False
        notes = [{"from": "harness", "text": CONTINUE.format(
            goal=self.text, n=self.turns, after=BLOCKED_AFTER)}]
        notes += [{"from": "bg", "text": note} for note in self.agent._bg_notes]
        self.agent._bg_notes = []
        self._change("active", "◎ Цель: продолжение №" + str(self.turns))
        return compose("", notes)

    def after_turn(self, reason: str, continuation: bool, tool_calls: int) -> None:
        """Конец любого хода при живой цели: продолжать, спать или стоять."""
        if self.status not in ("active", "waiting"):
            return
        if reason != "end":
            why = {"interrupted": "ход прерван", "error": "ход упал с ошибкой",
                   "limit": "сработала защита или потолок шагов"}.get(reason, reason)
            self._change("paused", "◎ Цель на паузе: " + why + ". Продолжить: /goal resume.")
            return
        if continuation:
            if not tool_calls:
                self._change("paused", "◎ Цель на паузе: ход прошёл без единого действия. "
                                       "Уточни задачу или /goal resume.")
                return
            self.blocked = self.blocked + 1 if self._reported else 0
            if self.blocked >= BLOCKED_AFTER:
                self._change("paused", "◎ Цель на паузе: тупик " + str(self.blocked) +
                             " хода подряд. Помоги и /goal resume.")
                return
        if self.status == "waiting" and not self.running():
            self.status = "active"  # команда успела кончиться, пока шёл ход

    def wake(self) -> bool:
        """Фоновая команда закончилась: проснуться, если ждали её."""
        if self.status != "waiting":
            return False
        self._change("active", "◎ Дождалась фоновой команды — продолжаю цель.")
        return True

    def running(self) -> bool:
        return any(proc.poll() is None for proc in list(self.agent.ctx.background.values()))

    # --- тул модели -------------------------------------------------------------

    def report(self, action: str, text: str) -> ToolResult:
        if self.status not in ("active", "waiting"):
            return ToolResult(False, "Цель сейчас не идёт — отчитываться не о чем.")
        if action == "done":
            if not text:
                return ToolResult(False, "Напиши в text, что сделано и чем это проверено.")
            self._change("done", "◎ Цель достигнута: " + text)
            return ToolResult(True, "Цель закрыта. Коротко расскажи человеку итог.")
        if action == "blocked":
            self._reported = True
            return ToolResult(True, "Записала тупик. Попробуй обойти его другим путём; если "
                                    "он продержится " + str(BLOCKED_AFTER) + " продолжения подряд, "
                                    "цель встанет на паузу.")
        if action == "wait":
            if not self.running():
                return ToolResult(False, "Фоновых команд сейчас нет — ждать нечего, работай дальше.")
            self._change("waiting", "◎ Сплю, пока идёт фоновая команда.")
            return ToolResult(True, "Заканчивай ход: я разбужу тебя, когда команда закончится.")
        return ToolResult(False, "action: done, blocked или wait.")

    # --- память -----------------------------------------------------------------

    def load(self, state: dict | None) -> None:
        """Цель прошлой сессии — на паузе: сама она не должна стартовать."""
        state = state or {}
        self.text = str(state.get("text") or "")
        self.status = str(state.get("status") or "") if self.text else ""
        self.turns = int(state.get("turns") or 0)
        self.blocked = 0
        if self.status in ("active", "waiting"):
            self.status = "paused"

    def _change(self, status: str, notice: str) -> None:
        self.status = status
        self.agent.publish({"type": "goal.state", "status": status, "text": self.text,
                            "turns": self.turns})
        self._notice(notice)

    def _notice(self, text: str) -> None:
        self.agent.publish({"type": "notice", "level": "info", "text": text})


def _goal(ctx, args) -> ToolResult:
    goal = getattr(getattr(ctx, "agent", None), "goal", None)
    if goal is None:
        return ToolResult(False, "Цель не поставлена.")
    return goal.report(str(args.get("action") or ""), str(args.get("text") or "").strip())


def goal_tool() -> Tool:
    return Tool("goal", "Отчитаться о цели человека (/goal): done — достигнута и проверена, "
                        "blocked — без человека никак, wait — спать до конца фоновой команды.",
                {"type": "object", "properties": {
                    "action": {"type": "string", "enum": ["done", "blocked", "wait"]},
                    "text": {"type": "string", "description": "done — что сделано и чем проверено; "
                                                              "blocked — что мешает"}},
                 "required": ["action"]}, _goal)
