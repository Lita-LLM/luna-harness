"""Окно модели: откуда берётся цифра, переполнение и смена модели на ходу."""

import json
import unittest

from luna.mind.loop import Agent
from luna.net.http_client import HttpError
from luna.router.core import ProviderConfig, Router
from luna.router.errors import is_context_overflow, is_retryable
from luna.router.types import ChatResult, ToolCall, Usage
from luna.router.window import WindowBook, listed_window, next_size, parse_limit
from tests.test_carry_undo import TempHomeBase


class Models:
    """Вместо HTTP: только список моделей, без сети."""

    def __init__(self, items):
        self.items, self.urls = items, []

    def get_json(self, url, headers=None, timeout=None):
        self.urls.append(url)
        return {"data": self.items}


def overflow(text="This model's maximum context length is 32000 tokens."):
    return HttpError(400, json.dumps({"error": {"message": text}}))


class TextTest(unittest.TestCase):
    def test_limit_from_refusals(self):
        cases = {
            "maximum context length is 128000 tokens. However, you requested 130000": 128000,
            "prompt is too long: 213462 tokens > 200000 maximum": 200000,
            "input length and `max_tokens` exceed context limit: 197000 + 8192 > 200000": 200000,
            "The input token count (1100000) exceeds the maximum number of tokens allowed (1048576)": 1048576,
            "the request exceeds the available context size (4096 tokens)": 4096,
            "context length exceeded": 0,
        }
        for body, limit in cases.items():
            self.assertEqual(parse_limit(body), limit, body)

    def test_overflow_is_recognised_and_never_retried(self):
        self.assertTrue(is_context_overflow(overflow("prompt is too long: 5 > 4 maximum")))
        self.assertTrue(is_context_overflow(overflow("context_length_exceeded")))
        self.assertFalse(is_retryable(HttpError(500, "maximum context length is 8000")))
        rate = "Request too large: tokens per minute (TPM): Limit 6000, too many tokens"
        self.assertFalse(is_context_overflow(HttpError(413, rate)))
        self.assertFalse(is_context_overflow(HttpError(429, "too many tokens")))

    def test_window_from_model_list(self):
        items = [{"id": "a/small", "context_length": 32000},
                 {"id": "a/big", "context_length": 200000, "max_input_tokens": 180000},
                 {"name": "models/gem", "inputTokenLimit": 1048576}]
        self.assertEqual(listed_window(items, "a/big"), 180000)
        self.assertEqual(listed_window(items, "gem"), 1048576)
        self.assertEqual(listed_window(items, "nope"), 0)
        self.assertEqual(next_size(205_000), 256_000)


class BookTest(TempHomeBase):
    def test_listed_then_grown_then_refused(self):
        book = WindowBook(self.settings)
        self.assertEqual(book.window("m"), 128000)
        book.set_listed("m", 200000)
        self.assertEqual(book.window("m"), 200000)
        self.assertFalse(book.probing("m"))  # пока не видели usage — сжимаем как обычно
        self.assertEqual(book.accepted("m", 1000, 3500), 0)
        self.assertTrue(book.probing("m"))
        self.assertEqual(book.accepted("m", 205000, 700000), 256000)
        self.assertEqual(book.refused("m", "maximum context length is 220000", 230000), 220000)
        self.assertFalse(book.probing("m"))
        self.assertEqual(WindowBook(self.settings).window("m"), 220000)  # пережило перезапуск
        self.assertEqual(book.refused("m", "maximum context length is 220000", 230000), 176000)

    def test_manual_wins_until_server_says_less(self):
        self.settings.set("model.context_tokens", 100000)
        book = WindowBook(self.settings)
        book.set_listed("m", 200000)
        self.assertEqual(book.window("m"), 100000)
        self.assertFalse(book.needs_list("m"))
        book.refused("m", "maximum context length is 64000", 90000)
        self.assertEqual(book.window("m"), 64000)

    def test_silent_truncation_stops_the_probe(self):
        book = WindowBook(self.settings)
        book.accepted("m", 4000, 14000)
        book.accepted("m", 4000, 40000)
        self.assertFalse(book.probing("m"))


class AgentTest(TempHomeBase):
    def make(self, once, models=()):
        self.settings.set("model.main", "fake:old")
        self.settings.set("net.retry_delay_s", 0)
        providers = {"fake": ProviderConfig("fake", "openai", "http://127.0.0.1:1/v1", None)}
        router = Router(self.settings, self.secrets, providers=providers,
                        http=Models(list(models)))
        router._chat_once = once
        agent = Agent(settings=self.settings, secrets=self.secrets, router=router,
                      cwd=self.work, mode="auto")
        agent.publish = self.events.append
        return agent

    def notices(self):
        return " | ".join(e.get("text", "") for e in self.events if e.get("type") == "notice")

    def test_window_comes_from_provider_and_probe_postpones_tide(self):
        def once(cfg, model, messages, tools, emit, role="main"):
            return ChatResult(model=model, text="ок", usage=Usage(190000, 1))

        agent = self.make(once, [{"id": "old", "context_length": 200000}])
        for _ in range(4):
            agent.run_turn("привет")
        usage = [e for e in self.events if e.get("type") == "usage"][-1]
        self.assertEqual((usage["window"], usage["context_pct"]), (200000, 95.0))
        self.assertNotIn("Прилив", self.notices())

    def test_overflow_mid_turn_compacts_and_retries(self):
        calls = []

        def once(cfg, model, messages, tools, emit, role="main"):
            calls.append((role, len(messages)))
            if role == "fast":
                return ChatResult(model=model, text="СВОДКА", usage=Usage(10, 1))
            asks = [m for m in messages if m.get("role") == "user"]
            if asks[-1]["content"] == "три" and not any("СВОДКА" in str(m) for m in messages):
                raise overflow()
            return ChatResult(model=model, text="ответ " * 400, usage=Usage(900, 1))

        agent = self.make(once)
        self.settings.set("compact.keep_turns", 1)
        for text in ("раз", "два"):
            agent.run_turn(text)
        self.assertEqual(agent.run_turn("три"), "end")
        self.assertIn("Не влезло в окно модели (≈32000 токенов)", self.notices())
        self.assertIn("fast", [role for role, _n in calls])
        self.assertEqual(agent._window(), 32000)

    def test_overflow_inside_one_turn_drops_old_tool_output(self):
        (self.work / "big.txt").write_text("строка\n" * 900, encoding="utf-8")
        state = {"step": 0, "failed": False}

        def once(cfg, model, messages, tools, emit, role="main"):
            done = [m for m in messages if m.get("role") == "tool"]
            if len(done) < 5:
                state["step"] += 1
                call = ToolCall(str(state["step"]), "read",
                                {"path": "big.txt", "offset": state["step"]}, "")
                return ChatResult(model=model, tool_calls=[call], usage=Usage(500, 1))
            if not state["failed"]:
                state["failed"] = True
                raise overflow()
            state["left"] = [len(m["content"]) for m in done]
            return ChatResult(model=model, text="готово", usage=Usage(600, 1))

        agent = self.make(once)
        self.assertEqual(agent.run_turn("читай"), "end")
        self.assertLess(state["left"][0], 200)      # старый вывод убран
        self.assertGreater(state["left"][-1], 1000)  # свежий цел

    def test_model_switch_applies_to_next_step_and_retry(self):
        for case in ("step", "retry"):
            seen = []

            def once(cfg, model, messages, tools, emit, role="main"):
                seen.append(model)
                if len(seen) == 1:
                    self.settings.set("model.main", "fake:new")
                    if case == "retry":
                        raise HttpError(503, "down")
                    call = ToolCall("1", "todo", {"items": []}, "")
                    return ChatResult(model=model, tool_calls=[call], usage=Usage(10, 1))
                return ChatResult(model=model, text="готово", usage=Usage(20, 1))

            self.make(once).run_turn("привет")
            self.assertEqual(seen, ["old", "new"], case)


if __name__ == "__main__":
    unittest.main()
