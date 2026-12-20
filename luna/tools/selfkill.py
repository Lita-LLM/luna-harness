"""Команды, которые убили бы саму Луну.

«taskkill /F /IM python.exe» гасит все процессы python, а Луна — тоже
python. Убитая насмерть, она не успевает вернуть терминал: мышь остаётся
включённой, и оболочка потом печатает координаты курсора вместо ввода
(так и случилось у тестера). Цикл агента тоже умирает посреди хода.

Разбор нарочно простой — регулярки по частым формам (taskkill,
Stop-Process, Get-Process | Stop-Process, wmic, pkill, killall, grep |
xargs kill). Он ловит то, что модели пишут на практике, а не обещает
понять любой скрипт. Сужение фильтром (заголовок окна, «PID ne …»,
Where-Object) считается честным: такая команда Луну не заденет.
"""

from __future__ import annotations

import fnmatch
import os
import re
import sys

_ARG = r"(\"[^\"]*\"|'[^']*'|[^\s|;&)]+)"
_TASKKILL_IM = re.compile(r"[/-]im\s+" + _ARG, re.I)
_TASKKILL_FI = re.compile(r"[/-]fi\s+" + _ARG, re.I)
_PS_NAME = re.compile(
    r"\b(?:stop-process|spps|kill)\b[^|;&\n]*?\s-n(?:ame)?\s+"
    r"([^\s|;&)]+(?:\s*,\s*[^\s|;&)]+)*)", re.I)
_PS_PIPE = re.compile(
    r"\b(?:get-process|gps|ps)\s+(?:-n(?:ame)?\s+)?([^\s|;&\-][^\s|;&]*)[^|;\n]*\|"
    r"[^;\n]*\b(?:stop-process|spps|kill)\b", re.I)
_PS_FILTER = re.compile(r"\|\s*(?:where-object|where|\?)\s*\{", re.I)
_PS_WHERE = re.compile(
    r"\$_\.(?:process)?name\s+-i?(?:eq|like|match)\s+['\"]?([^'\"\s})]+)", re.I)
_WMI_NAME = re.compile(r"name\s*(?:=|\blike\b)\s*['\"]?([^'\"\s)]+)", re.I)
_PKILL = re.compile(r"\b(pkill|killall)\b((?:\s+-\S+)*)\s+" + _ARG, re.I)
_GREP = re.compile(r"\b(grep|pgrep)\b((?:\s+-\S+)*)\s+" + _ARG, re.I)


def _own_names() -> set:
    names = set()
    for path in (sys.executable, os.path.realpath(sys.executable or "")):
        base = os.path.basename(path or "").lower()
        if base.endswith(".exe"):
            base = base[:-4]
        if base:
            names.add(base)
    return names


def _own_cmdline() -> str:
    argv = getattr(sys, "orig_argv", None) or sys.argv
    return " ".join([sys.executable or ""] + [str(a) for a in argv]).lower()


def _unquote(text: str) -> str:
    return (text or "").strip().strip("'\"")


def _glob_hits(target: str, names: set) -> bool:
    t = _unquote(target).lower().replace("%", "*")
    if t.endswith(".exe"):
        t = t[:-4]
    return bool(t) and any(fnmatch.fnmatchcase(n, t) for n in names)


def _regex_hits(pattern: str, text: str) -> bool:
    pattern = _unquote(pattern)
    if not pattern:
        return False
    try:
        return re.search(pattern, text, re.I) is not None
    except re.error:
        return pattern.lower() in text


def _taskkill_target(text: str, names: set) -> str:
    filters = [_unquote(m.group(1)) for m in _TASKKILL_FI.finditer(text)]
    if any(not f.lower().startswith("imagename") for f in filters):
        return ""  # сужено заголовком окна, PID и т. п. — Луну не заденет
    for m in _TASKKILL_IM.finditer(text):
        if _glob_hits(m.group(1), names):
            return _unquote(m.group(1))
    for f in filters:
        m = re.match(r"imagename\s+eq\s+(\S+)", f, re.I)
        if m and _glob_hits(m.group(1), names):
            return m.group(1)
    return ""


def self_kill_target(command: str) -> str:
    """Чем команда задела бы Луну («python.exe», «PID 123»), или «»."""
    text = command or ""
    low = text.lower()
    if not re.search(r"kill|stop-process|\bspps\b|terminate|\bdelete\b", low):
        return ""
    names = _own_names()
    cmdline = _own_cmdline()
    pid = str(os.getpid())
    for m in re.finditer(r"(?<!\d)" + pid + r"(?!\d)", text):
        # «PID ne 123», «-ne 123», «!= 123» — это как раз исключение Луны.
        if not re.search(r"(?:\bne|-ne|!=)\s*['\"]?$", text[:m.start()], re.I):
            return "PID " + pid
    if "taskkill" in low:
        hit = _taskkill_target(text, names)
        if hit:
            return hit
    for m in _PS_NAME.finditer(text):
        for part in m.group(1).split(","):
            if _glob_hits(part, names):
                return _unquote(part)
    if not _PS_FILTER.search(text):
        for m in _PS_PIPE.finditer(text):
            if _glob_hits(m.group(1), names):
                return _unquote(m.group(1))
    if re.search(r"stop-process|\bspps\b|\bkill\b", low):
        for m in _PS_WHERE.finditer(text):
            if _glob_hits(m.group(1), names) or _regex_hits(m.group(1), " ".join(names)):
                return m.group(1)
    if ("wmic" in low or "win32_process" in low) and re.search(r"terminate|delete", low):
        for m in _WMI_NAME.finditer(text):
            if _glob_hits(m.group(1), names):
                return m.group(1)
    for m in _PKILL.finditer(text):
        tool, opts, pattern = m.group(1).lower(), m.group(2) or "", m.group(3)
        if tool == "killall" and not re.search(r"(?:^|\s)-\w*r", opts):
            if _unquote(pattern).lower() in names:
                return _unquote(pattern)
        elif _regex_hits(pattern, cmdline if re.search(r"(?:^|\s)-\w*f", opts)
                         else " ".join(names)):
            return _unquote(pattern)
    if re.search(r"xargs\s+(?:-\S+\s+)*kill|\bkill\b[^|;&\n]*\$\(", low):
        # «ps aux | grep python | awk … | xargs kill» и «kill $(pgrep -f …)»:
        # строка ps — вся командная строка процесса, поэтому сверка с ней.
        greps = [(m.group(2) or "", m.group(3)) for m in _GREP.finditer(text)]
        if any(re.search(r"(?:^|\s)-\w*v", o) and _regex_hits(p, cmdline) for o, p in greps):
            return ""  # «grep -v luna» сама исключила Луну
        for opts, pattern in greps:
            if not re.search(r"(?:^|\s)-\w*v", opts) and _regex_hits(pattern, cmdline):
                return _unquote(pattern)
    return ""


def refusal(target: str) -> str:
    exe = os.path.basename(sys.executable or "python")
    pid = os.getpid()
    return ("Не выполнено: команда убила бы и саму Луну — она работает в процессе " + exe
            + " (PID " + str(pid) + "), а «" + target + "» задевает и его. Убитая так, "
            "Луна обрывает ход и оставляет терминал человека сломанным. Останавливай свои "
            "процессы по PID: запусти программу фоном (background: true) — вернётся её pid; "
            "или найди нужный PID (tasklist /V /FI \"IMAGENAME eq " + exe + "\", Get-Process "
            "| Select Id,ProcessName,StartTime, ps aux) и пропусти " + str(pid) + ".")
