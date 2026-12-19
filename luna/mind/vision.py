"""Зрение главной модели: картинки прямо, а слепой — словами модели зрения.

Режим vision.mode: auto — картинки уходят модели как есть, а если
провайдер отказал на запрос с картинкой и без неё запрос прошёл, модель
считается слепой и картинки дальше идут описанием от роли «зрение» (model.vision); direct — всегда как
есть; describe — всегда описанием. Нет модели зрения — честная пометка
вместо картинки: ход не падает, а модель знает, чего не видит.

Слепоту, похожую на «не поддерживаю картинки», запоминаем на диске
(local/vision.json), чтобы не спотыкаться о неё каждую сессию; прочие
отказы (размер, формат) — только до конца сессии. Пометка на диске живёт
BLIND_DAYS дней: провайдеры добавляют зрение и старым моделям.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from ..core import images

DESCRIBE_PROMPT = (
    "Опиши эту картинку для модели, которая её не видит. Сначала одной фразой — что это "
    "(скриншот программы, фото, схема, график…). Потом весь видимый текст дословно, "
    "особенно ошибки, цифры, пути и подписи. Потом важные детали и их расположение. "
    "Без вступлений и догадок о том, зачем её прислали.")


BLIND_DAYS = 30


def _blind_file() -> Path:
    from ..core import newmoon
    from ..core.paths import luna_home

    return newmoon.redirect(luna_home() / "local" / "vision.json", "vision.json")


def has_images(messages: list) -> bool:
    return any(images.message_images(m) for m in messages)


class Vision:
    def __init__(self, router, settings=None, publish=None):
        self.router = router
        self.settings = settings
        self.publish = publish or (lambda ev: None)
        self._blind: set[str] = set()
        self._told: set[str] = set()
        self._descriptions: dict[tuple, str] = {}
        self._lock = threading.Lock()

    # --- настройки и слепота ---

    def mode(self) -> str:
        value = str(self.settings.get("vision.mode", "auto") if self.settings else "auto")
        return value if value in ("auto", "direct", "describe") else "auto"

    def keep_last(self) -> int:
        try:
            return max(0, int(self.settings.get("vision.keep_last", 20) if self.settings else 20))
        except (TypeError, ValueError):
            return 20

    def _load_blind(self) -> dict:
        try:
            data = json.loads(_blind_file().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        blind = data.get("blind") if isinstance(data, dict) else None
        return blind if isinstance(blind, dict) else {}

    def is_blind(self, ref: str) -> bool:
        if not ref:
            return False
        if ref in self._blind:
            return True
        mark = self._load_blind().get(ref)
        # Провайдеры добавляют зрение старым моделям — через месяц пробуем снова.
        return isinstance(mark, dict) and time.time() - float(mark.get("ts") or 0) < BLIND_DAYS * 86400

    def mark_blind(self, ref: str, *, persist: bool, why: str = "") -> None:
        self._blind.add(ref)
        if persist and ref:
            from ..core.fsutil import atomic_write_text

            blind = self._load_blind()
            blind[ref] = {"ts": int(time.time()), "why": why[:300]}
            try:
                path = _blind_file()
                path.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_text(path, json.dumps({"blind": blind}, ensure_ascii=False, indent=1),
                                  durable=False)
            except OSError:
                pass

    def unmark_blind(self, ref: str) -> None:
        """Снять пометку этой сессии: отказ оказался не из-за картинки."""
        self._blind.discard(ref)

    def describer(self, main_ref: str) -> str:
        """Ссылка модели зрения, если она назначена и это не сама главная.

        Слепую модель зрения тоже возвращаем: пометка тогда честно скажет,
        что картинку не приняла и она, а не «модель зрения не назначена».
        """
        if self.settings is None:
            return ""
        ref = str(self.settings.get("model.vision", "") or "")
        if not ref or ref == main_ref:
            return ""
        return ref

    # --- вид истории для модели ---

    def view(self, messages: list, main_ref: str) -> list:
        """История такой, какой её увидит модель: старые картинки — пометкой,
        слепой модели — описанием. Исходную историю не трогаем."""
        if not has_images(messages):
            return messages
        keep = self.keep_last()
        mode = self.mode()
        words = mode == "describe" or (mode == "auto" and self.is_blind(main_ref))
        total = sum(len(images.message_images(m)) for m in messages)
        if not words and (keep <= 0 or total <= keep):
            return messages
        skip = total - keep if keep > 0 else 0
        counter = [0]
        describer = self.describer(main_ref) if words else ""
        if words:
            self._tell(main_ref, describer)

        def swap(part: dict) -> dict:
            counter[0] += 1
            if counter[0] <= skip:
                return {"type": "text", "text": "[картинка " + images.label(part)
                        + " была показана раньше; повторно не отправляется (vision.keep_last)]"}
            if not words:
                return part
            return {"type": "text", "text": self.describe(part, describer, main_ref)}

        out = []
        for m in messages:
            if not images.message_images(m):
                out.append(m)
                continue
            m = dict(m)
            content = m.get("content")
            if isinstance(content, list):
                m["content"] = [swap(p) if images.is_image(p) else p for p in content]
            if m.get("images"):
                kept, notes = [], []
                for p in m["images"]:
                    new = swap(p)
                    (kept if images.is_image(new) else notes).append(new)
                if notes:
                    m["content"] = str(m.get("content") or "") + "\n" + "\n".join(
                        n["text"] for n in notes)
                if kept:
                    m["images"] = kept
                else:
                    m.pop("images", None)
            out.append(m)
        return out

    def _describer_failed(self, describer: str, exc: BaseException) -> None:
        """Модель зрения не приняла картинку — больше её не дёргаем и говорим почему."""
        from ..router.errors import is_blind_model, is_image_suspect

        if not is_image_suspect(exc) or self.is_blind(describer):
            return
        body = str(getattr(exc, "body", "") or exc)
        self.mark_blind(describer, persist=is_blind_model(exc), why=body)
        self.publish({"type": "notice", "level": "warn",
                      "text": "Модель зрения " + describer + " не приняла картинку: "
                              + body[:160].replace("\n", " ")
                              + ". Назначить другую — /models, роль «зрение»."})

    def _tell(self, main_ref: str, describer: str) -> None:
        key = main_ref + "→" + describer
        if key in self._told:
            return
        self._told.add(key)
        if describer and self.is_blind(describer):
            text = ((main_ref or "Главная модель") + " картинок не видит, а модель зрения " + describer
                    + " их тоже не принимает: вместо картинок будет пометка. Назначить другую — /models, "
                    "роль «зрение».")
        elif describer:
            text = ("Картинки для " + (main_ref or "главной модели") + " описывает словами модель зрения "
                    + describer + ".")
        else:
            text = ((main_ref or "Главная модель") + " картинок не видит, а модель зрения не назначена: "
                    "вместо картинок она получит пометку. Назначить — /models, роль «зрение».")
        self.publish({"type": "notice", "level": "info", "text": text})

    def describe(self, part: dict, describer: str, main_ref: str) -> str:
        head = "[картинка " + images.label(part)
        if not describer:
            return (head + ": модель " + (main_ref or "") + " картинок не видит, описать некому "
                    "(модель зрения не назначена). Файл: " + str(part.get("ref") or "") + "]")
        key = (str(part.get("ref") or part.get("data", "")[:64]), describer)
        with self._lock:
            cached = self._descriptions.get(key) or self._disk_description(part, describer)
        if cached:
            return head + ", описание от " + describer + "]\n" + cached
        if self.is_blind(describer):
            return (head + ": модель " + (main_ref or "") + " её не видит, а модель зрения " + describer
                    + " её тоже не приняла. Файл: " + str(part.get("ref") or "") + "]")
        try:
            full = images.hydrate(part)
            if not images.is_image(full):
                return full.get("text", head + "]")
            result = self.router.chat([{"role": "user", "content": [
                {"type": "text", "text": DESCRIBE_PROMPT}, full]}], None, role="vision", ref=describer)
            text = (result.text or "").strip()
        except Exception as exc:  # noqa: BLE001 — без описания ход всё равно идёт
            self._describer_failed(describer, exc)
            return head + ": описать не вышло (" + str(exc)[:160] + "). Файл: " + str(part.get("ref") or "") + "]"
        if not text:
            return head + ": модель зрения ответила пустотой]"
        with self._lock:
            self._descriptions[key] = text
            self._save_description(part, describer, text)
        return head + ", описание от " + describer + "]\n" + text

    @staticmethod
    def _desc_path(part: dict) -> Path | None:
        ref = str(part.get("ref") or "")
        return Path(ref + ".desc.json") if ref else None

    def _disk_description(self, part: dict, describer: str) -> str:
        path = self._desc_path(part)
        if path is None:
            return ""
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ""
        return str(data.get(describer) or "") if isinstance(data, dict) else ""

    def _save_description(self, part: dict, describer: str, text: str) -> None:
        path = self._desc_path(part)
        if path is None:
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        data[describer] = text
        try:
            path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
