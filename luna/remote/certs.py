"""Сертификат хоста: на нём держится шифрование внутри туннеля (Луна ↔ Луна).

Само шифрование — TLS 1.3 из стандартной библиотеки (secure.py); тут только
выпуск пары «сертификат + ключ», один раз на хост. Сертификат
самоподписанный: доверие даёт отпечаток из QR, а не центр сертификации.

Выпускать нечем по умолчанию, поэтому цепочка, от лёгкого к тяжёлому:
  1. библиотека cryptography — уже стоит в Python или в ~/.luna/lib;
  2. утилита openssl из командной строки (ничего качать не надо);
  3. поставить cryptography: pip в свою папку (только готовые колёса),
     а если не вышло — системный пакет (Termux);
  4. не вышло ничего — человеку понятный список, что поставить руками.
Код, который трогает cryptography, всегда идёт в отдельном процессе: сама
Луна эту библиотеку не грузит и свой sys.path не меняет.
"""

from __future__ import annotations

import base64
import hashlib
import os
import shutil
import ssl
import subprocess
import sys
from pathlib import Path

CERT_NAME = "identity.crt"
KEY_NAME = "identity.key"
CERT_DAYS = 3650
PIP_TIMEOUT = 900


class CertError(Exception):
    """Сертификат не выпустить; текст — по-человечески, с тем, что делать."""


class Identity:
    def __init__(self, cert: Path, key: Path):
        self.cert = Path(cert)
        self.key = Path(key)
        self.fp = fingerprint(self.cert.read_text(encoding="utf-8"))


def der_fingerprint(der: bytes) -> str:
    """16 байт sha256 хоть какого DER-сертификата, base64url без «=» (22 знака).

    Подделать сертификат под такой префикс — порядка 2^128 работы, а ссылка
    с QR остаётся короткой."""
    digest = hashlib.sha256(der).digest()[:16]
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def fingerprint(cert_pem: str) -> str:
    return der_fingerprint(ssl.PEM_cert_to_DER_cert(cert_pem))


def load(state_dir: Path) -> Identity | None:
    cert, key = Path(state_dir) / CERT_NAME, Path(state_dir) / KEY_NAME
    if not (cert.is_file() and key.is_file()):
        return None
    try:
        _check_pair(cert, key)
        return Identity(cert, key)
    except (OSError, ssl.SSLError, ValueError):
        return None  # битая пара — выпустим заново


# --- выпуск --------------------------------------------------------------------


def create(state_dir: Path, lib_dir: Path, say=None) -> Identity | None:
    """Выпустить пару способами, которым ничего качать не нужно.

    None — таких способов на этой машине нет (тогда зовут install)."""
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    tried = []
    for name, step in (("cryptography", _gen_cryptography), ("openssl", _gen_openssl)):
        tmp_key = state_dir / (KEY_NAME + ".new")
        tmp_cert = state_dir / (CERT_NAME + ".new")
        for path in (tmp_key, tmp_cert):
            path.unlink(missing_ok=True)
        try:
            if not step(Path(lib_dir), tmp_cert, tmp_key):
                continue
            _check_pair(tmp_cert, tmp_key)
        except (OSError, ssl.SSLError, ValueError, subprocess.SubprocessError) as exc:
            tried.append(name + ": " + str(exc)[:120])
            for path in (tmp_key, tmp_cert):
                path.unlink(missing_ok=True)
            continue
        os.replace(tmp_key, state_dir / KEY_NAME)
        os.replace(tmp_cert, state_dir / CERT_NAME)
        _private(state_dir / KEY_NAME)
        if say:
            say("Сертификат хоста выпущен (" + name + ").")
        return Identity(state_dir / CERT_NAME, state_dir / KEY_NAME)
    if tried:
        raise CertError("Сертификат не выпустился: " + "; ".join(tried))
    return None


def _check_pair(cert: Path, key: Path) -> None:
    """Пара обязана грузиться в ssl так, как её загрузит сервер."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(cert), str(key))


def _private(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


# Выполняется чужим процессом: cryptography не должна попасть в нашу Луну.
_GEN = r'''
import datetime, os, sys
lib, cert_path, key_path = sys.argv[1:4]
if os.path.isdir(lib):
    sys.path.append(lib)  # в конец: системные пакеты главнее
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
key = ec.generate_private_key(ec.SECP256R1())
name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "luna")])
now = datetime.datetime.now(datetime.timezone.utc)
cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
        .public_key(key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=%d))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(key, hashes.SHA256()))
fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "wb") as fh:
    fh.write(key.private_bytes(serialization.Encoding.PEM,
                               serialization.PrivateFormat.PKCS8,
                               serialization.NoEncryption()))
with open(cert_path, "wb") as fh:
    fh.write(cert.public_bytes(serialization.Encoding.PEM))
''' % CERT_DAYS

_PROBE = r'''
import os, sys
if os.path.isdir(sys.argv[1]):
    sys.path.append(sys.argv[1])
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import ec
ec.generate_private_key(ec.SECP256R1())
'''


def _run(cmd: list, *, env: dict | None = None, timeout: float = 60.0, cwd=None):
    """Единственная точка запуска процессов — её подменяют тесты."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env,
                          cwd=cwd, creationflags=flags)


def _gen_cryptography(lib: Path, cert: Path, key: Path) -> bool:
    if not _probe(lib):
        return False
    res = _run([sys.executable, "-c", _GEN, str(lib), str(cert), str(key)], cwd=str(cert.parent))
    if res.returncode != 0:
        raise ValueError((res.stderr or res.stdout).strip().splitlines()[-1:] or ["cryptography"])
    return True


def _probe(lib: Path) -> bool:
    try:
        res = _run([sys.executable, "-c", _PROBE, str(lib)], cwd=str(Path(lib).parent)
                   if Path(lib).parent.is_dir() else None)
    except (OSError, subprocess.SubprocessError):
        return False
    return res.returncode == 0


def find_openssl() -> str | None:
    found = shutil.which("openssl")
    if found:
        return found
    # Git для Windows возит свой openssl, хотя в PATH его нет.
    git = shutil.which("git")
    if git:
        root = Path(git).resolve().parent.parent
        for rel in ("usr/bin/openssl.exe", "mingw64/bin/openssl.exe"):
            cand = root / rel
            if cand.is_file():
                return str(cand)
    return None


def _gen_openssl(lib: Path, cert: Path, key: Path) -> bool:  # noqa: ARG001
    exe = find_openssl()
    if exe is None:
        return False
    # Две команды вместо `req -newkey ec`: старый LibreSSL с macOS не знает -pkeyopt.
    res = _run([exe, "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(key)])
    if res.returncode == 0:
        res = _run([exe, "req", "-new", "-x509", "-key", str(key), "-sha256",
                    "-days", str(CERT_DAYS), "-subj", "/CN=luna", "-out", str(cert)])
    if res.returncode != 0:
        raise ValueError("openssl: " + ((res.stderr or res.stdout).strip().splitlines()[-1:]
                                        or ["не вышло"])[0])
    return True


# --- установка библиотеки ---------------------------------------------------------


def _termux() -> bool:
    return "com.termux" in os.environ.get("PREFIX", "") or bool(os.environ.get("TERMUX_VERSION"))


def install_plan() -> str:
    if _termux():
        return ("поставлю системный пакет python-cryptography через pkg — он нужен один раз, "
                "выпустить сертификат хоста")
    return ("поставлю библиотеку cryptography (около 5 МБ, с PyPI, только готовые сборки "
            "без запуска чужих установщиков) в ~/.luna/lib — она нужна один раз, выпустить "
            "сертификат хоста; не выйдет — попробую системный пакет")


def install(lib_dir: Path, say=None) -> str:
    """Поставить cryptography; вернуть, чем вышло. CertError — ничем."""
    say = say or (lambda _t: None)
    lib_dir = Path(lib_dir)
    problems = []
    steps = []
    if not _termux():
        steps.append(("pip", _pip_install))
    steps.append(("пакет системы", _pm_install))
    for name, step in steps:
        say("Пробую: " + name + "…")
        try:
            if step(lib_dir, say) and _probe(lib_dir):
                return name
            problems.append(name + ": не подошло")
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            problems.append(name + ": " + str(exc)[:160])
    raise CertError(
        "Не вышло поставить cryptography (" + "; ".join(problems) + "). Поставь одно из двух "
        "руками и повтори /pair: `pip install cryptography` или утилиту openssl "
        "(Windows: winget install ShiningLight.OpenSSL.Light, Linux: apt install openssl, "
        "Termux: pkg install openssl-tool).")


def _pip_env(isolated: bool) -> dict:
    env = dict(os.environ)
    # Эти настройки pip ломают --target: «нельзя совмещать --user и --target» и т. п.
    for name in ("PIP_USER", "PIP_REQUIRE_VIRTUALENV", "PIP_TARGET", "PIP_PREFIX", "PIP_ROOT"):
        env.pop(name, None)
    if isolated:
        env["PIP_CONFIG_FILE"] = os.devnull
    return env


def _pip_install(lib_dir: Path, say) -> bool:
    part = lib_dir.with_name(lib_dir.name + ".part")
    shutil.rmtree(part, ignore_errors=True)
    part.parent.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, "-m", "pip", "install", "--only-binary=:all:", "--no-input",
           "--disable-pip-version-check", "--no-warn-script-location", "--upgrade",
           "--target", str(part), "cryptography"]
    ensured = False
    for isolated in (False, True):
        res = _run(cmd, env=_pip_env(isolated), timeout=PIP_TIMEOUT, cwd=str(part.parent))
        if res.returncode != 0 and "No module named pip" in (res.stderr + res.stdout) \
                and not ensured:
            ensured = True
            say("pip в этом Python нет — ставлю его штатным ensurepip…")
            _run([sys.executable, "-m", "ensurepip", "--default-pip"], timeout=PIP_TIMEOUT,
                 cwd=str(part.parent))
            res = _run(cmd, env=_pip_env(isolated), timeout=PIP_TIMEOUT, cwd=str(part.parent))
        if res.returncode == 0:
            break
    else:
        shutil.rmtree(part, ignore_errors=True)
        tail = (res.stderr or res.stdout).strip().splitlines()[-1:] or ["pip отказал"]
        raise ValueError(tail[0])
    # Чужая половина не должна отравить папку: сначала проверка, потом подмена.
    if not _probe(part):
        shutil.rmtree(part, ignore_errors=True)
        return False
    shutil.rmtree(lib_dir, ignore_errors=True)
    os.replace(part, lib_dir)
    return True


def _pm_install(lib_dir: Path, say) -> bool:  # noqa: ARG001
    if not (_termux() and shutil.which("pkg")):
        return False
    res = _run(["pkg", "install", "-y", "python-cryptography"], timeout=PIP_TIMEOUT)
    return res.returncode == 0
