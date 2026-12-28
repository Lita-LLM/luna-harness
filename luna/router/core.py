# Перенесено из BENDER: bender/router/core.py (коммит 6552ed660bfabf5202569f9905212b77dbf6d31a), сокращено до синхронного ядра.
"""Роутер: роли моделей, провайдеры, запасные модели при ошибке.

Ссылка на модель — «провайдер:модель» или просто «модель» (провайдер по
умолчанию из настроек). Ключ провайдера — только из сейфа секретов
(имя «provider:<провайдер>»), в логи и события он не попадает.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

from ..core.errors import HumanError
from ..net.http_client import HttpClient
from . import effort as effort_mod
from .adapters import adapter_for
from .errors import is_context_overflow, is_retryable
from .types import ChatResult
from .window import listed_window

DEFAULT_BASE = {
    "openai": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com",
    "gemini": "https://generativelanguage.googleapis.com",
}

KNOWN_PROVIDERS = {
    "openai": ("openai", "https://api.openai.com/v1"),
    "openrouter": ("openai", "https://openrouter.ai/api/v1"),
    "deepseek": ("openai", "https://api.deepseek.com/v1"),
    "anthropic": ("anthropic", "https://api.anthropic.com"),
    "gemini": ("gemini", "https://generativelanguage.googleapis.com"),
    "google": ("gemini", "https://generativelanguage.googleapis.com"),
    "ollama": ("openai", "http://localhost:11434/v1"),
    "lmstudio": ("openai", "http://localhost:1234/v1"),
    "llamacpp": ("openai", "http://localhost:8080/v1"),
}

LOCAL_PROVIDERS = {"ollama", "lmstudio", "llamacpp"}

GATE_POLL_SEC = 0.2  # как часто ждущий очереди проверяет отмену (Esc)
GATE_NOTICE_SEC = 1.0  # ждём дольше — показываем в ленте, что стоим в очереди
MAX_RETRY_WAIT_S = 60


class _Gate:
    """Очередь к одному провайдеру: не больше limit запросов сразу.

    Не Semaphore: предел меняют на лету (пульт, настройки), а занятые
    места считаются всегда — включили «по одному» посреди работы роя,
    и уже идущие запросы честно учтены. Повторный вход того же потока
    не ждёт: вложенный вызов внутри своего же запроса иначе ждал бы сам себя.
    """

    def __init__(self):
        self.cond = threading.Condition()
        self.busy = 0
        self.mine = threading.local()

    def enter(self, limit, cancelled, on_wait=None) -> bool:
        depth = getattr(self.mine, "depth", 0)
        with self.cond:
            if depth == 0:
                started = time.monotonic()
                told = False
                while 0 < limit() <= self.busy:
                    if cancelled():
                        return False
                    if not told and on_wait is not None \
                            and time.monotonic() - started >= GATE_NOTICE_SEC:
                        told = True
                        on_wait()
                    self.cond.wait(GATE_POLL_SEC)
            self.busy += 1
        self.mine.depth = depth + 1
        return True

    def leave(self) -> None:
        self.mine.depth = max(0, getattr(self.mine, "depth", 1) - 1)
        with self.cond:
            self.busy = max(0, self.busy - 1)
            self.cond.notify_all()


# Очереди общие на процесс: роутеров много (чат, ассистенты, рой, пульт),
# а провайдер, который не даёт два запроса сразу, у всех один.
_GATES: dict = {}
_GATES_LOCK = threading.Lock()


def _gate_for(key: str) -> _Gate:
    with _GATES_LOCK:
        gate = _GATES.get(key)
        if gate is None:
            gate = _GATES[key] = _Gate()
        return gate


@dataclass
class ProviderConfig:
    name: str
    kind: str
    base_url: str
    api_key: str | None = None


def secret_name(provider: str) -> str:
    return "provider:" + provider


def parse_ref(ref: str, default_provider: str = "") -> tuple[str, str]:
    """«провайдер:модель» → (провайдер, модель); без двоеточия — провайдер по умолчанию."""
    ref = (ref or "").strip()
    if ":" in ref:
        provider, model = ref.split(":", 1)
        return provider.strip(), model.strip()
    return default_provider, ref


class Router:
    def __init__(self, settings, secrets, http: HttpClient | None = None, providers: dict | None = None,
                 registry=None):
        self.settings = settings
        self.secrets = secrets
        self.http = http or HttpClient()
        self._providers = providers or {}
        self._registry = registry  # реестр провайдеров; None — взять из LUNA_HOME при первом вызове
        self._sleep = time.sleep  # пауза автоповтора сети; тесты подменяют

    def cancel_active(self) -> None:
        """Оборвать идущие стримы (прерывание хода, ЗАДАЧА-18).

        HTTP-клиент закрывает потоковые ответы: разбор в рабочем потоке
        получает конец потока и честно собирает частичный результат,
        а не ждёт сеть до таймаута.
        """
        cancel = getattr(self.http, "cancel_active", None)
        if callable(cancel):
            cancel()

    # --- конфигурация ---

    @property
    def registry(self):
        if self._registry is None:
            from .providers import ProviderRegistry

            # Реестр — рядом с настройками (их home), а не всегда LUNA_HOME:
            # чат и тесты с своим каталогом данных видят свой реестр.
            home = getattr(self.settings, "home_dir", None)
            self._registry = ProviderRegistry(home / "providers.json" if home else None)
        return self._registry

    def provider_config(self, name: str) -> ProviderConfig:
        if name in self._providers:
            return self._providers[name]
        entry = self.registry.get(name) if name else None
        if entry is not None:
            # Реестр (пульт) — главный источник; запись не кэшируем в
            # _providers, чтобы правка адреса в пульте применялась сразу.
            key = self.secrets.get(secret_name(name)) if self.secrets is not None else None
            return ProviderConfig(name=name, kind=entry.kind, base_url=entry.base_url,
                                  api_key=key)
        default_name = self.settings.get("model.provider", "") if self.settings else ""
        if name and name == default_name:
            kind = self.settings.get("model.kind", "openai")
            base = self.settings.get("model.base_url", "") or DEFAULT_BASE.get(kind, "")
        elif name in KNOWN_PROVIDERS:
            kind, base = KNOWN_PROVIDERS[name]
        else:
            kind = "openai"
            base = DEFAULT_BASE["openai"]
        key = None
        if self.secrets is not None and name:
            key = self.secrets.get(secret_name(name))
        cfg = ProviderConfig(name=name, kind=kind, base_url=base, api_key=key)
        self._providers[name] = cfg
        return cfg

    def role_ref(self, role: str) -> str:
        """Ссылка роли: пустая роль = главная; главная пуста — ошибка настройки."""
        if self.settings is None:
            return ""
        ref = self.settings.get("model." + role, "")
        if not ref and role != "main":
            ref = self.settings.get("model.main", "")
        return ref or ""

    def resolve(self, ref: str) -> tuple[ProviderConfig, str]:
        default_name = self.settings.get("model.provider", "") if self.settings else ""
        provider_name, model = parse_ref(ref, default_name)
        if not model:
            raise HumanError(
                "model_not_set",
                "Модель не настроена",
                "Запусти luna setup или задай модель: luna set model.main <модель>.",
            )
        if not provider_name:
            provider_name = default_name or "openai"
        return self.provider_config(provider_name), model

    # --- вызовы ---

    def _effort_value(self, role: str) -> str:
        """Уровень усилия для роли: свой model.effort_<роль> или общий
        model.effort; пустой — auto (провайдер решает сам, ничего не шлём)."""
        if self.settings is None:
            return ""
        specific = effort_mod.normalize(self.settings.get("model.effort_" + role, ""))
        if specific:
            return specific
        return effort_mod.normalize(self.settings.get("model.effort", ""))

    def _chat_once(self, cfg: ProviderConfig, model: str, messages, tools, emit,
                   role: str = "main") -> ChatResult:
        if cfg.kind == "fake":
            from ..devtools.fake_llm import FakeModelClient

            client = FakeModelClient()
            return client.chat(model, messages, tools, emit)
        # Новолуние: ни одного запроса туда, что человек не подтвердил.
        # Здесь — единая точка: главный агент, ассистенты, рой и пулы.
        from ..core import newmoon

        newmoon.gate(cfg.kind, cfg.base_url, model)
        adapter = adapter_for(cfg.kind, cfg.base_url)
        fields, note = effort_mod.body_fields(
            cfg.kind, cfg.name, model, self._effort_value(role))
        body = adapter.body(model, messages, tools, True, extra=fields)
        if cfg.kind == "gemini":
            url = adapter.url(model)
        else:
            url = adapter.url()
        gen_probe = getattr(self.http, "cancel_generation", None)
        gen0 = gen_probe() if callable(gen_probe) else None
        # Долгий префилл (большой контекст на локальной модели) — тишина
        # до первого токена; потолок тишины настраивается.
        wait = float(self.settings.get("model.timeout_s", 300) or 300) if self.settings else None
        lines = self.http.stream_lines(url, body, adapter.headers(cfg.api_key), timeout=wait)
        try:
            result = adapter.parse_stream(lines, model, emit)
        except Exception as exc:
            # Стрим умер от ОТМЕНЫ (Esc/стоп роя), а не от ошибки: полный
            # запрос без стрима не отменяется ничем и висит до таймаута —
            # на Windows красный CI ЗАДАЧИ-21 поймал рой, висевший в таком
            # fallback дольше 5 с после остановки. Честно пробрасываем.
            if gen0 is not None and gen_probe() != gen0:
                raise
            if is_context_overflow(exc):
                raise  # тот же запрос без стрима тоже не влезет
            # Стрим мог не поддерживаться провайдером: пробуем одним ответом.
            data = self.http.post_json(url if cfg.kind != "gemini" else adapter.full_url(model),
                                       adapter.body(model, messages, tools, False,
                                                    extra=fields),
                                       adapter.headers(cfg.api_key), timeout=wait)
            result = adapter.parse_full(data, model)
        if note:
            result.notes.append(note)
        if self.settings.get("model.text_tool_calls", True):
            from . import textcalls

            textcalls.rescue(result, tools)
        return result

    def parallel_limit(self, cfg: ProviderConfig) -> int:
        """Сколько запросов к провайдеру сразу: своё у провайдера в пульте,
        иначе общее net.max_parallel; 0 — без ограничений."""
        entry = None
        try:
            entry = self.registry.get(cfg.name) if cfg.name else None
        except Exception:  # noqa: BLE001 — битый реестр не роняет запрос
            entry = None
        own = int(getattr(entry, "parallel", 0) or 0) if entry is not None else 0
        if own > 0:
            return own
        if self.settings is None:
            return 0
        try:
            return max(0, int(self.settings.get("net.max_parallel", 0) or 0))
        except (TypeError, ValueError):
            return 0

    def _chat_gated(self, cfg: ProviderConfig, model: str, messages, tools, emit,
                    role: str, cancelled) -> ChatResult:
        """Запрос через очередь провайдера (режим «по одному»)."""
        # Один сервер — одна очередь, как бы его ни назвали в ссылках.
        gate = _gate_for((cfg.base_url or "").rstrip("/").lower() or cfg.name or "?")

        def on_wait() -> None:
            emit("retry", "Провайдер " + (cfg.name or "?") + " принимает запросы по "
                 + str(self.parallel_limit(cfg)) + " — жду, пока освободится.")

        if not gate.enter(lambda: self.parallel_limit(cfg), cancelled, on_wait):
            raise HumanError("cancelled", "Запрос отменён", "")
        try:
            return self._chat_once(cfg, model, messages, tools, emit, role=role)
        finally:
            gate.leave()

    def _pause(self, seconds: float, cancelled) -> bool:
        """Пауза перед повтором ломтями: Esc обрывает её сразу, а не через
        минуту. True — пока ждали, ход отменили."""
        left = float(seconds)
        while left > 0:
            if cancelled():
                return True
            step = min(GATE_POLL_SEC, left)
            self._sleep(step)
            left -= step
        return cancelled()

    def chat(self, messages, tools=None, *, role: str = "main", ref: str = "",
             on_event=None) -> ChatResult:
        """Один запрос модели роли (или явной ссылки) со стримом и запасными."""
        emit = on_event or (lambda kind, text: None)
        gen_probe = getattr(self.http, "cancel_generation", None)
        gen0 = gen_probe() if callable(gen_probe) else None

        def cancelled() -> bool:
            return gen0 is not None and gen_probe() != gen0

        primary = ref or self.role_ref(role)

        def switched() -> bool:
            # Модель роли сменили, пока шёл запрос или пауза (/models):
            # долбить старую дальше незачем. Явную ссылку не трогаем.
            return not ref and self.role_ref(role) != primary

        while True:
            chain = [primary]
            if self.settings is not None:
                fallbacks = self.settings.get("model.fallbacks", "") or ""
                for item in fallbacks.split(","):
                    item = item.strip()
                    if item and item not in chain:
                        chain.append(item)
            last_exc: BaseException | None = None
            for candidate in chain:
                cfg, model = self.resolve(candidate)
                attempts = 1
                delay = 0
                if self.settings is not None:
                    attempts = max(1, int(self.settings.get("net.retry_attempts", 5) or 5))
                    delay = max(0, int(self.settings.get("net.retry_delay_s", 3) or 0))
                for attempt in range(attempts):
                    try:
                        result = self._chat_gated(cfg, model, messages, tools, emit, role,
                                                  cancelled)
                        result.model = candidate
                        return result
                    except Exception as exc:  # noqa: BLE001 — решает классификация ниже
                        last_exc = exc
                        if cancelled():
                            raise
                        if switched():
                            break
                        if not is_retryable(exc):
                            raise
                        if attempt + 1 < attempts:
                            # Автоповтор с обратным отсчётом вместо падения
                            # хода (ЗАДАЧА-20): пауза видна в ленте событием
                            # retry, сон — через self._sleep (тесты подменяют).
                            # Потолок паузы — минута: при большой своей задержке
                            # удвоение иначе уводит в долгие минуты тишины.
                            wait = min(delay * (2 ** attempt), MAX_RETRY_WAIT_S)
                            emit("retry", "Сеть или провайдер недоступны ("
                                 + str(exc)[:80] + "). Повтор через "
                                 + str(wait) + " с — попытка "
                                 + str(attempt + 2) + " из " + str(attempts) + ".")
                            if self._pause(wait, lambda: cancelled() or switched()):
                                if cancelled():
                                    raise
                                break
                            continue
                        break  # попытки кончились — дальше запасная модель
                if switched():
                    break
            if switched():
                primary = self.role_ref(role)
                emit("retry", "Модель сменили — пробую " + primary + ".")
                continue
            if last_exc is not None:
                raise last_exc
            raise HumanError("model_not_set", "Модель не настроена", "Запусти luna setup.")

    # --- каталог ---

    def window_key(self, ref: str) -> tuple[str, bool]:
        """(ключ модели для памяти об окне, локальный ли сервер)."""
        cfg, model = self.resolve(ref)
        base = (cfg.base_url or "").rstrip("/").lower()
        # Ollama и родня молча режут запрос под своё окно: отказа не будет.
        local = cfg.name in LOCAL_PROVIDERS or ":11434" in base
        return (base or cfg.name) + "|" + model, local

    def model_window(self, ref: str) -> int:
        """Окно модели по списку её провайдера; 0 — не сказал."""
        cfg, model = self.resolve(ref)
        if cfg.kind == "fake":
            return 0
        from ..core import newmoon

        newmoon.gate(cfg.kind, cfg.base_url, model)
        adapter = adapter_for(cfg.kind, cfg.base_url)
        url = adapter.models_url()
        # Эти двое отдают список страницами по несколько десятков.
        url += {"anthropic": "?limit=1000", "gemini": "?pageSize=1000"}.get(cfg.kind, "")
        data = self.http.get_json(url, adapter.headers(cfg.api_key), timeout=10.0)
        return listed_window(data.get("data") or data.get("models") or [], model)

    def fetch_models(self, provider_name: str = "") -> list[str]:
        """Список моделей прямо из API провайдера (без чужих каталогов)."""
        name = provider_name or (self.settings.get("model.provider", "") if self.settings else "")
        cfg = self.provider_config(name)
        if cfg.kind == "fake":
            from ..devtools.fake_llm import MODELS

            return list(MODELS)
        adapter = adapter_for(cfg.kind, cfg.base_url)
        data = self.http.get_json(adapter.models_url(), adapter.headers(cfg.api_key), timeout=30.0)
        items = data.get("data") or data.get("models") or []
        out = []
        for item in items:
            if isinstance(item, dict):
                mid = item.get("id") or item.get("name") or ""
                if mid.startswith("models/"):
                    mid = mid[len("models/"):]
                if mid:
                    out.append(mid)
            elif isinstance(item, str):
                out.append(item)
        return sorted(out)
