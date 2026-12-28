"""Цель (/goal): продолжения, остановки, сон до фоновой команды и журнал."""

import sys
import time
import unittest

from luna.core.sessions import build_state
from luna.mind.loop import Agent
from luna.mind.source import AgentSource
from luna.router.types import ChatResult, ToolCall, Usage
from tests.test_carry_undo import TempHomeBase, make_app


def say(text):
    return ChatResult(model="fake", text=text, usage=Usage(10, 1))


def call(name, **args):
    return ChatResult(model="fake", tool_calls=[ToolCall("c", name, args, "")], usage=Usage(10, 1))


class Script:
    """Роутер по сценарию: каждый вызов модели берёт следующий ответ."""

    def __init__(self, *steps):
        self.steps, self.asked = list(steps), []

    def chat(self, messages, tools=None, *, role="main", ref="", on_event=None):
        self.asked.append([getattr(t, "name", "") for t in tools or []])
        step = self.steps.pop(0) if self.steps else say("всё")
        return step() if callable(step) else step


class GoalTest(TempHomeBase):
    def make(self, *steps):
        self.router = Script(*steps)
        agent = Agent(settings=self.settings, secrets=self.secrets, router=self.router,
                      cwd=self.work, mode="auto")
        agent.publish = self.events.append
        return agent

    def start(self, *steps, goal="собери отчёт"):
        agent = self.make(*steps)
        agent.handle_command({"type": "goal.set", "text": goal})
        agent.drive()
        return agent

    def test_continues_until_model_says_done(self):
        agent = self.start(call("todo", items=[]), say("сделал часть"),
                           call("goal", action="done", text="проверено тестом"), say("итог"))
        self.assertEqual((agent.goal.status, agent.goal.turns), ("done", 2))
        nudges = [e for e in self.events if e.get("type") == "harness.nudge"]
        self.assertEqual(len(nudges), 2)
        self.assertIn("собери отчёт", nudges[0]["text"])
        self.assertIn("goal", self.router.asked[0])
        agent.run_turn("спасибо")
        self.assertNotIn("goal", self.router.asked[-1])  # без цели тула не видно

    def test_empty_continuation_pauses(self):
        agent = self.start(say("сейчас всё сделаю, честно"), say("ага"), say("да"))
        self.assertEqual((agent.goal.status, agent.goal.turns), ("paused", 1))
        agent.handle_command({"type": "goal.resume"})
        self.assertEqual(agent.goal.status, "active")

    def test_blocked_three_turns_in_a_row_pauses(self):
        steps = []
        for n in range(3):
            steps += [call("goal", action="blocked", text="нет доступа " + str(n)), say("тупик")]
        agent = self.start(*steps)
        self.assertEqual((agent.goal.status, agent.goal.turns), ("paused", 3))

    def test_interrupt_pauses(self):
        def stop():
            agent.interrupt()
            return say("обрываюсь")

        agent = self.make(stop)
        agent.handle_command({"type": "goal.set", "text": "цель"})
        agent.drive()
        self.assertEqual(agent.goal.status, "paused")

    def test_wait_sleeps_and_background_wakes(self):
        flag = self.work / "go"
        script = ("import time,pathlib\n"
                  "while not pathlib.Path('go').exists(): time.sleep(0.05)")
        (self.work / "bg.py").write_text(script, encoding="utf-8")
        command = '"' + sys.executable + '" bg.py'
        self.router = Script(call("bash", command=command, background=True),
                             call("goal", action="wait"), say("сплю"),
                             call("goal", action="done", text="команда кончилась"), say("готово"))
        agent = Agent(settings=self.settings, secrets=self.secrets, router=self.router,
                      cwd=self.work, mode="yolo")
        source = AgentSource(settings=self.settings, cwd=str(self.work), agent=agent)
        source.start()
        agent.listen(self.events.append)
        source.handle_command({"type": "goal.set", "text": "дождись"})
        self.assertTrue(self.until(lambda: agent.goal.status == "waiting" and not source._busy()))
        asked = len(self.router.asked)
        time.sleep(0.2)
        self.assertEqual(len(self.router.asked), asked)  # спит без запросов
        flag.write_text("", encoding="utf-8")
        self.assertTrue(self.until(lambda: agent.goal.status == "done"), agent.goal.status)

    def until(self, cond, seconds=15.0):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if cond():
                return True
            time.sleep(0.02)
        return False

    def test_journal_restores_goal_on_pause(self):
        records = [{"kind": "event", "data": d} for d in (
            {"type": "goal.state", "status": "active", "text": "цель", "turns": 1},
            {"type": "turn.start", "turn": 1},
            {"type": "harness.nudge", "kind": "goal", "text": "продолжай"},
            {"type": "agent.text", "text": "иду"},
            {"type": "turn.done", "turn": 1})]
        state = build_state(records)
        self.assertEqual((state["turn"], state["marks"]), (1, [(1, 0)]))
        agent = self.make()
        agent.load_history(state["history"], turn=state["turn"], marks=state["marks"],
                           goal=state["goal"])
        self.assertEqual((agent.goal.status, agent.goal.text), ("paused", "цель"))

    def test_chat_command(self):
        app = make_app(self)
        for line in ("/goal почини тесты", "/цель pause", "/goal дальше", "/goal clear", "/goal"):
            app.submit_text(line)
        sent = [(c["type"], c.get("text")) for c in app.sent_commands]
        self.assertEqual(sent, [("goal.set", "почини тесты"), ("goal.pause", None),
                                ("goal.resume", None), ("goal.clear", None), ("goal.show", None)])


if __name__ == "__main__":
    unittest.main()
