# Перенесено из BENDER: bender/router/errors.py (коммит 6552ed660bfabf5202569f9905212b77dbf6d31a), сокращено.
"""Классификация ошибок провайдеров: что чинится повтором, что — сменой модели."""

from __future__ import annotations

from ..net.http_client import HttpError

RETRYABLE = {408, 409, 425, 429, 500, 502, 503, 504, 529}

# Отказ «занято, приходи позже» не всегда приходит кодом 429: провайдеры,
# что не дают два запроса сразу, отвечают и 400/403 со словами об этом.
_BUSY_WORDS = ("concurren", "too many requests", "rate limit", "rate_limit", "ratelimit",
               "overloaded", "server is busy", "model is busy", "at capacity",
               "temporarily unavailable", "одновремен", "слишком много запросов")


def is_retryable(exc: BaseException) -> bool:
    """Временная ли ошибка (имеет смысл запасная модель или повтор)."""
    if is_context_overflow(exc):
        return False  # тот же запрос не влезет и в пятый раз
    if isinstance(exc, HttpError):
        if exc.http_status in RETRYABLE:
            return True
        body = (exc.body or "").lower()
        return 400 <= exc.http_status < 500 and any(w in body for w in _BUSY_WORDS)
    # Обрыв сети http-клиент заворачивает в HumanError с кодом network
    # (статус 502) — это и есть «сеть оборвалась», чинится повтором.
    if getattr(exc, "code", "") == "network":
        return True
    if isinstance(exc, (ConnectionError, TimeoutError, OSError)):
        return True
    return False


_OVERFLOW_WORDS = ("context length", "context_length_exceeded", "maximum context", "context window",
                   "context size", "context limit", "exceed_context", "prompt is too long",
                   "input is too long", "too many tokens", "maximum number of tokens",
                   "reduce the length of the messages")


def is_context_overflow(exc: BaseException) -> bool:
    """Переполнение контекста по тексту ошибки провайдера."""
    if not isinstance(exc, HttpError) or exc.http_status in (401, 402, 403, 404, 429):
        return False
    body = (exc.body or "").lower()
    if "per minute" in body:  # это лимит частоты токенов, а не окно
        return False
    return any(word in body for word in _OVERFLOW_WORDS)


# Слова, по которым отказ провайдера похож на «картинки не принимаю»
# (модель без зрения, неподдержанный тип части, слишком большая картинка).
_IMAGE_WORDS = ("image", "vision", "multimodal", "multi-modal", "modalit", "inline_data",
                "inlinedata", "content part", "картин")
_BLIND_WORDS = ("not support", "unsupported", "does not accept", "doesn't support",
                "not enabled", "no vision", "only text", "text-only", "unknown variant",
                "unknown field", "invalid type", "expected a string", "must be a string",
                "не поддерж")


def is_image_refusal(exc: BaseException) -> bool:
    """Отказ из-за картинки в запросе (4xx с упоминанием картинок)."""
    if isinstance(exc, HttpError) and 400 <= exc.http_status < 500 and exc.http_status != 429:
        body = (exc.body or "").lower()
        return any(word in body for word in _IMAGE_WORDS)
    return False


# Эти 4xx про ключ, деньги и частоту — картинка тут ни при чём.
_NOT_IMAGE_STATUS = {401, 402, 403, 408, 409, 425, 429}


def is_image_suspect(exc: BaseException) -> bool:
    """4xx на запрос с картинкой, который мог случиться из-за неё.

    Шире is_image_refusal: шлюзы не всегда говорят про картинку — ОмниРоут
    на auto/… с картинкой отвечает 404 «Model not found». Проверяется
    повтором без картинки, а не текстом ошибки.
    """
    if not isinstance(exc, HttpError) or not 400 <= exc.http_status < 500:
        return False
    return (exc.http_status not in _NOT_IMAGE_STATUS and not is_context_overflow(exc)
            and not is_retryable(exc))


def is_blind_model(exc: BaseException) -> bool:
    """Отказ похож именно на «модель картинок не видит», а не на размер."""
    if not is_image_refusal(exc):
        return False
    body = (exc.body or "").lower()
    return any(word in body for word in _BLIND_WORDS)
