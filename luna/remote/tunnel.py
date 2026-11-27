"""Туннель наружу для пульта: opentunnel или cloudflared.

Свой TLS стандартная библиотека не выпустит (нет генерации ключей и CSR),
поэтому туннель — внешняя программа. Порядок в auto:
- opentunnel (anomalyco, MIT): слепое реле — TLS кончается на этом ПК,
  реле видит только шифр и имя хоста; имя маршрута храним, чтобы адрес
  и сопряжённые телефоны переживали перезапуск;
- cloudflared, быстрый туннель trycloudflare.com: без аккаунта, но TLS
  снимает Cloudflare, и адрес новый на каждом запуске.

Установка — только по слову человека: бинарник скачивается с GitHub-релиза
в LUNA_HOME/bin со сверкой sha256 (или ставится пакетным менеджером).
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import platform
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tarfile
import threading
import urllib.request
from pathlib import Path

TOOLS = ("opentunnel", "cloudflared")
_URL = {
    "opentunnel": re.compile(r"https://[a-z0-9][-a-z0-9.]*\.opentunnel\.xyz"),
    "cloudflared": re.compile(r"https://(?!api\.)[a-z0-9-]+\.trycloudflare\.com"),
}
NOTES = {
    "opentunnel": "opentunnel: шифрование до этого ПК, реле видит только шифр",
    "cloudflared": ("cloudflared: TLS снимает Cloudflare — он видит трафик; адрес новый "
                    "на каждом запуске, телефон придётся сопрягать заново"),
}
DOWNLOAD_MAX = 200 * 1024 * 1024
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def termux() -> bool:
    return "com.termux" in os.environ.get("PREFIX", "")


def _exe(name: str) -> str:
    return name + ".exe" if os.name == "nt" else name


def find(name: str, bin_dir: Path) -> str | None:
    own = bin_dir / _exe(name)
    if own.is_file():
        return str(own)
    return shutil.which(name)


def pick(setting: str, bin_dir: Path) -> tuple[str, str | None]:
    """Какой туннель взять: (имя, путь или None — не установлен)."""
    if setting in TOOLS:
        return setting, find(setting, bin_dir)
    for name in TOOLS:
        path = find(name, bin_dir)
        if path:
            return name, path
    return installable(), None


def installable() -> str:
    """Что ставить по умолчанию на этой системе."""
    if os.name == "nt" and not shutil.which("npm"):
        return "cloudflared"  # готового opentunnel под Windows нет, только через npm
    if termux():
        return "cloudflared"  # есть в pkg; сборку opentunnel под Android не проверяли
    return "opentunnel"


def install_plan(name: str) -> str:
    """Человеку перед установкой: что и откуда."""
    if name == "cloudflared":
        if termux():
            return "pkg install cloudflared"
        if sys.platform == "darwin" and shutil.which("brew"):
            return "brew install cloudflared"
        asset = _cf_asset()
        return ("скачаю " + (asset or "?") + " с github.com/cloudflare/cloudflared/releases"
                " (сверка sha256) в LUNA_HOME/bin")
    if os.name == "nt":
        return "npm install -g opentunnel" if shutil.which("npm") else "под Windows нужен npm"
    return ("скачаю " + (_ot_asset() or "?") + " с github.com/anomalyco/opentunnel/releases"
            " (сверка SHA256SUMS) в LUNA_HOME/bin")


def install(name: str, bin_dir: Path, say=lambda text: None) -> str:
    """Поставить туннель; путь к программе или исключение с понятным текстом."""
    if name == "cloudflared":
        if termux():
            _run_pm(["pkg", "install", "-y", "cloudflared"], say)
            return find(name, bin_dir) or _fail("pkg не поставил cloudflared")
        if sys.platform == "darwin" and shutil.which("brew"):
            _run_pm(["brew", "install", "cloudflared"], say)
            return find(name, bin_dir) or _fail("brew не поставил cloudflared")
        asset = _cf_asset() or _fail("нет сборки cloudflared для " + platform.machine())
        release = _github_latest("cloudflare/cloudflared")
        data, digest = _release_asset(release, asset)
        say("Скачано " + _mb(len(data)) + ", sha256 " + ("сверен" if digest else
                                                         "в релизе не указан — только TLS"))
        return _put(bin_dir, name, data)
    if os.name == "nt":
        npm = shutil.which("npm") or _fail("для opentunnel под Windows нужен npm (Node.js)")
        _run_pm([npm, "install", "-g", "opentunnel"], say)
        return find(name, bin_dir) or _fail("npm поставил opentunnel, но его нет в PATH")
    asset = _ot_asset() or _fail("нет сборки opentunnel для " + platform.machine())
    base = "https://github.com/anomalyco/opentunnel/releases/latest/download/"
    sums = _get(base + "SHA256SUMS").decode("utf-8", "replace")
    want = next((ln.split()[0] for ln in sums.splitlines()
                 if ln.strip().endswith(asset)), "") or _fail("нет суммы для " + asset)
    archive = _get(base + asset)
    if hashlib.sha256(archive).hexdigest() != want.lower():
        _fail("sha256 архива opentunnel не совпал — не ставлю")
    say("Скачано " + _mb(len(archive)) + ", sha256 сверен")
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        member = next((m for m in tar.getmembers()
                       if m.isfile() and Path(m.name).name == "opentunnel"), None)
        if member is None:
            _fail("в архиве нет opentunnel")
        data = tar.extractfile(member).read()
    return _put(bin_dir, name, data)


class Tunnel:
    """Запущенный туннель: url появляется, когда программа его напечатает."""

    def __init__(self, name: str, exe: str, port: int, state_dir: Path, on_url=None,
                 on_fail=None):
        self.name = name
        self.exe = exe
        self.port = port
        self.state_dir = state_dir
        self.url = ""
        self._on_url = on_url or (lambda url: None)
        self._on_fail = on_fail or (lambda text: None)
        self._proc: subprocess.Popen | None = None
        self._route = ""

    def start(self) -> None:
        threading.Thread(target=self._run, name="luna-tunnel", daemon=True).start()

    def stop(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                except OSError:
                    pass
        if self.name == "opentunnel" and self._route:
            _quiet([self.exe, "route", "remove", self._route], timeout=20)
        self.url = ""

    def _run(self) -> None:
        try:
            if self.name == "opentunnel":
                self._opentunnel()
            else:
                self._cloudflared()
        except Exception as exc:  # noqa: BLE001 — туннель не роняет чат
            self._on_fail(type(exc).__name__ + ": " + str(exc)[:300])

    def _opentunnel(self) -> None:
        # opentunnel держит маршруты своей фоновой службой: route add
        # отвечает и выходит. Имя маршрута — единственный секрет адреса,
        # поэтому случайное, но своё: адрес стабилен между запусками.
        self._route = _route_name(self.state_dir)
        _quiet([self.exe, "route", "remove", self._route], timeout=20)
        out = _quiet([self.exe, "route", "add", str(self.port), "--name", self._route],
                     timeout=90)
        found = _URL["opentunnel"].search(out)
        if not found:
            self._on_fail("opentunnel не дал адреса: " + out.strip()[-300:])
            return
        self.url = found.group(0)
        self._on_url(self.url)

    def _cloudflared(self) -> None:
        proc = subprocess.Popen(
            [self.exe, "tunnel", "--no-autoupdate", "--url", "http://127.0.0.1:" + str(self.port)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", creationflags=_NO_WINDOW)
        self._proc = proc
        tail: list = []
        for line in proc.stdout:
            tail = (tail + [line.strip()])[-8:]
            found = _URL["cloudflared"].search(line)
            if found and not self.url:
                self.url = found.group(0)
                self._on_url(self.url)
        if self._proc is proc:  # сам упал, а не мы остановили
            self._proc = None
            self.url = ""
            self._on_fail("cloudflared завершился: " + " / ".join(tail)[-300:])


# --- внутреннее -------------------------------------------------------------------


def _fail(text: str):
    raise RuntimeError(text)


def _mb(n: int) -> str:
    return str(round(n / 1024 / 1024, 1)) + " МБ"


def _arch() -> str:
    machine = platform.machine().lower()
    if machine in ("x86_64", "amd64"):
        return "amd64"
    if machine in ("arm64", "aarch64"):
        return "arm64"
    if machine.startswith("armv7") or machine == "arm":
        return "arm"
    if machine in ("i386", "i686", "x86"):
        return "386"
    return ""


def _cf_asset() -> str:
    arch = _arch()
    if os.name == "nt":
        return "cloudflared-windows-" + ("386" if arch == "386" else "amd64") + ".exe"
    if sys.platform.startswith("linux") and arch:
        return "cloudflared-linux-" + arch
    return ""


def _ot_asset() -> str:
    arch = {"amd64": "x64", "arm64": "arm64"}.get(_arch(), "")
    osname = {"linux": "linux", "darwin": "darwin"}.get(
        "linux" if sys.platform.startswith("linux") else sys.platform, "")
    return "opentunnel-" + osname + "-" + arch + ".tar.gz" if arch and osname else ""


def _get(url: str, *, accept: str = "") -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "luna-harness"})
    if accept:
        req.add_header("Accept", accept)
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = resp.read(DOWNLOAD_MAX + 1)
    if len(data) > DOWNLOAD_MAX:
        _fail("файл больше " + _mb(DOWNLOAD_MAX) + " — не похоже на туннель")
    return data


def _github_latest(repo: str) -> dict:
    raw = _get("https://api.github.com/repos/" + repo + "/releases/latest",
               accept="application/vnd.github+json")
    data = json.loads(raw.decode("utf-8"))
    return data if isinstance(data, dict) else {}


def _release_asset(release: dict, asset: str) -> tuple[bytes, bool]:
    item = next((a for a in release.get("assets") or [] if a.get("name") == asset), None)
    if item is None:
        _fail("в последнем релизе нет " + asset)
    want = str(item.get("digest") or "")
    want = want.split(":", 1)[1] if want.startswith("sha256:") else ""
    if not want:
        # Старые релизы без digest: сумма в тексте релиза «имя: hex».
        found = re.search(re.escape(asset) + r"\s*:\s*([0-9a-f]{64})", str(release.get("body") or ""))
        want = found.group(1) if found else ""
    data = _get(str(item.get("browser_download_url")))
    if want and hashlib.sha256(data).hexdigest() != want.lower():
        _fail("sha256 " + asset + " не совпал — не ставлю")
    return data, bool(want)


def _put(bin_dir: Path, name: str, data: bytes) -> str:
    bin_dir.mkdir(parents=True, exist_ok=True)
    path = bin_dir / _exe(name)
    tmp = path.with_suffix(".part")
    tmp.write_bytes(data)
    tmp.chmod(tmp.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    os.replace(tmp, path)
    return str(path)


def _run_pm(cmd: list, say) -> None:
    say("Запускаю: " + " ".join(Path(cmd[0]).name if i == 0 else c for i, c in enumerate(cmd)))
    proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=600,
                          creationflags=_NO_WINDOW)
    if proc.returncode != 0:
        _fail(Path(cmd[0]).name + " вернул " + str(proc.returncode) + ": "
              + (proc.stderr or proc.stdout).strip()[-300:])


def _quiet(cmd: list, timeout: float) -> str:
    try:
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout,
                              creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return str(exc)
    return (proc.stdout or "") + "\n" + (proc.stderr or "")


def _route_name(state_dir: Path) -> str:
    path = state_dir / "opentunnel-route"
    try:
        name = path.read_text(encoding="utf-8").strip()
        if re.fullmatch(r"[a-z0-9]{16}", name):
            return name
    except OSError:
        pass
    alphabet = "abcdefghijklmnopqrstuvwxyz0123456789"
    name = "".join(secrets.choice(alphabet) for _ in range(16))
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        path.write_text(name, encoding="utf-8")
    except OSError:
        pass
    return name
