"""Многострочные команды под cmd.exe: сама она выполняет только первую строку, а
остальное молча выбрасывает.

Перенос внутри кавычек (python -c, powershell -Command) через cmd до программы не
довести, поэтому такую программу запускает winrun.py: кусок лежит в переменной
окружения, а в строке остаётся его номер. Всё прочее (cd, &&, трубы,
перенаправления) делает cmd, как и раньше. Строки вне кавычек соединяются «&».
Чего так не выразить — отказ с объяснением, а не тихая обрезка."""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

RUNNER = Path(__file__).with_name("winrun.py")
VAR = "LUNA_PART_"
_MAX_PART = 32000  # предел одной переменной окружения — 32767 знаков

# Эти команды cmd выполняет сама: перенос строки им не передать.
_BUILTINS = frozenset("echo set if for call start type dir del erase copy move ren "
                      "rename md mkdir rd rmdir cd chdir pushd popd".split())
_PERCENT = re.compile(r"%([^%=\s\"]+)%")
# "C:\папка\" — путь: cmd (и человек) считают последнюю кавычку концом.
_PATH = re.compile(r'"(?:[A-Za-z]:\\|\\\\|%|\.{1,2}\\)[^"\n]*\\"')
_COMMENT = re.compile(r"(?:#|::|rem(?=[ \t\n]|$))", re.I)


class Refused(ValueError):
    """Команду нельзя выполнить целиком: текст — для модели."""


def _refuse(why: str) -> Refused:
    return Refused("Команда НЕ выполнена: " + why + " Запиши скрипт в файл тулом write "
                   "и запусти его.")


def _quoted_end(text: str, start: int) -> int:
    """Индекс закрывающей кавычки или -1. Читаем как программа (\\" — не конец)."""
    plain = text.find('"', start + 1)
    if plain < 0 or text[plain - 1] != "\\" or _PATH.match(text, start):
        return plain
    i = start + 1
    while i < len(text):
        if text[i] == "\\":
            i += 2
        elif text[i] == '"':
            return i
        else:
            i += 1
    return plain  # по правилам программы не закрыта — читаем как cmd


def _tokens(text: str) -> list:
    """[(вид, значение)]: word — список (в кавычках, текст); space, redir, op, nl."""
    out: list = []
    word: list = []
    depth = 0
    i = 0

    def flush() -> None:
        if word:
            out.append(("word", list(word)))
            word.clear()

    def command_start() -> bool:
        if word:
            return False
        for kind, _ in reversed(out):
            if kind != "space":
                return kind in ("nl", "op")
        return True

    def line_start() -> bool:
        if word:
            return False
        for kind, _ in reversed(out):
            if kind != "space":
                return kind == "nl"
        return True

    while i < len(text):
        char = text[i]
        if line_start() and _COMMENT.match(text, i):
            # Комментарий выбрасываем целиком: «&» или «>» внутри него сработали бы.
            end = text.find("\n", i)
            i = len(text) if end < 0 else end
        elif char == "^" and i + 1 < len(text):
            if text[i + 1] != "\n":  # «^» в конце строки — просто продолжение
                word.append((False, text[i:i + 2]))
            i += 2
        elif char == '"':
            end = _quoted_end(text, i)
            if end < 0:
                raise _refuse("в многострочной команде незакрытая кавычка.")
            word.append((True, text[i:end + 1]))
            i = end + 1
        elif char in " \t":
            flush()
            end = i
            while end < len(text) and text[end] in " \t":
                end += 1
            out.append(("space", text[i:end]))
            i = end
        elif char == "\n":
            flush()
            out.append(("nl", char))
            i += 1
        elif char in "<>":
            if text[i:i + 2] == "<<":
                raise _refuse("heredoc (<<EOF) в cmd нет.")
            digit = ""
            if len(word) == 1 and not word[0][0] and word[0][1] in tuple("012"):
                digit = word.pop()[1]
            flush()
            op = re.compile(r">>?(?:&[0-9])?|<(?:&[0-9])?").match(text, i).group(0)
            out.append(("redir", digit + op))
            i += len(op)
        elif char in "&|":
            flush()
            op = char * 2 if text[i + 1:i + 2] == char else char
            out.append(("op", op))
            i += len(op)
        elif char == "(" and command_start():
            depth += 1
            out.append(("op", char))
            i += 1
        elif char == ")" and depth:
            flush()
            depth -= 1
            out.append(("op", char))
            i += 1
        else:
            if word and not word[-1][0]:
                word[-1] = (False, word[-1][1] + char)
            else:
                word.append((False, char))
            i += 1
    flush()
    return out


def _raw(token) -> str:
    kind, value = token
    return "".join(part for _, part in value) if kind == "word" else value


def _join_lines(tokens: list) -> list:
    """Переводы строк вне кавычек → «&», где они разделяют команды."""
    out: list = []
    joined = False
    for index, token in enumerate(tokens):
        if token[0] != "nl":
            if token[0] == "space" and out and out[-1] == ("op", "&") and joined:
                continue
            out.append(token)
            continue
        before = next((t for t in reversed(out) if t[0] != "space"), None)
        after = next((t for t in tokens[index + 1:] if t[0] not in ("space", "nl")), None)
        if before is None or after is None:
            continue
        if before[0] == "op" and before[1] != ")":
            continue  # «a &&» и перенос — строка продолжается
        if after[0] == "op" and after[1] != "(":
            continue
        while out and out[-1][0] == "space":
            out.pop()  # пробел перед «&» попал бы в вывод echo и в значение set
        out.append(("op", "&"))
        joined = True
    if joined:
        first = True
        for token in out:
            if token[0] == "op" and token[1] in "()":
                raise _refuse("несколько строк со скобками cmd одной строкой не выполнит.")
            if first and token[0] == "word" and _raw(token).lower() in ("if", "for"):
                raise _refuse("несколько строк с if/for cmd одной строкой не выполнит.")
            if token[0] != "space":
                first = token[0] == "op"
    return out


def _expand(text: str) -> str:
    # То, что сделала бы cmd: %ИМЯ% из окружения; незнакомое остаётся как есть.
    return _PERCENT.sub(lambda m: os.environ.get(m.group(1), m.group(0)), text)


def _view(word: list) -> str:
    """Слово так, как его получила бы программа после cmd."""
    out = []
    for quoted, part in word:
        if not quoted:
            out.append(_expand(re.sub(r"\^(.)", r"\1", part)))
        elif "\n" in part:
            out.append(part)  # код внутри не трогаем
        else:
            out.append(_expand(part))
    return "".join(out)


def _is_long(token) -> bool:
    return token[0] == "word" and any("\n" in part for _, part in token[1])


def _through_runner(command: list, env: dict) -> str:
    """Одна простая команда с переносом внутри кавычек → вызов winrun.py."""
    lead = "".join(_raw(t) for t in command[:1] if t[0] == "space")
    args, redirs, target = [], [], False
    for token in command:
        if token[0] == "redir":
            redirs.append(token[1])
            target = "&" not in token[1]
        elif token[0] == "word":
            if target:
                if _is_long(token):
                    raise _refuse("перенос строки внутри имени файла.")
                redirs[-1] += _raw(token)
                target = False
            else:
                args.append(token)
    name = _view(args[0][1]).strip('"').lower() if args else ""
    name = os.path.basename(name)
    if name.endswith(".exe"):
        name = name[:-4]
    if not args or name in _BUILTINS:
        raise _refuse("cmd не умеет передать перенос строки команде «" + name + "».")
    part = " ".join(_view(token[1]) for token in args)
    if len(part) > _MAX_PART:
        raise _refuse("слишком длинный многострочный аргумент.")
    number = str(len(env) + 1)
    env[VAR + number] = part
    call = ['"' + sys.executable + '" -I "' + str(RUNNER) + '" ' + number] + redirs
    tail = " " if command and command[-1][0] == "space" else ""
    return lead + " ".join(call) + tail


def prepare(command: str) -> tuple:
    """(строка для cmd, добавка к окружению). Однострочная команда не меняется."""
    text = command.replace("\r\n", "\n").strip()
    if "\n" not in text:
        return command, {}
    tokens = _join_lines(_tokens(text))
    env: dict = {}
    out: list = []
    simple: list = []

    def flush() -> None:
        if any(_is_long(t) for t in simple):
            out.append(_through_runner(simple, env))
        else:
            out.extend(_raw(t) for t in simple)
        simple.clear()

    for token in tokens:
        if token[0] == "op":
            flush()
            out.append(token[1])
        else:
            simple.append(token)
    flush()
    return "".join(out), env
