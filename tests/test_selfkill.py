"""Bash не убивает саму Луну: «taskkill /IM python.exe» оставлял терминал с мышью."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from luna.tools import selfkill
from luna.tools.registry import ToolContext
from luna.tools.shell import _bash

CMDLINE = r"c:\python314\python.exe -c import sys; from luna.__main__ import main g:\luna-harness"


class SelfKillTest(unittest.TestCase):
    def setUp(self):
        names = mock.patch.object(selfkill, "_own_names", return_value={"python"})
        line = mock.patch.object(selfkill, "_own_cmdline", return_value=CMDLINE)
        names.start()
        line.start()
        self.addCleanup(names.stop)
        self.addCleanup(line.stop)

    def test_kills_by_own_name_are_caught(self):
        for command in (
            r"cd /d C:\Users\11 && (start python chess_app.py & ping -n 3 127.0.0.1 >nul"
            r" & taskkill /f /im python.exe)",
            'taskkill /IM "python.exe" /F',
            "taskkill /F /IM python*",
            'taskkill /F /FI "IMAGENAME eq python.exe"',
            'powershell -NoProfile -Command "Stop-Process -Name python -Force"',
            "Get-Process python | Stop-Process -Force",
            "Get-Process | Where-Object { $_.Name -like 'py*' } | Stop-Process",
            "wmic process where \"name='python.exe'\" delete",
            "pkill python",
            "killall python",
            "ps aux | grep python | awk '{print $2}' | xargs kill",
            "taskkill /F /PID " + str(os.getpid()),
        ):
            with self.subTest(command=command):
                self.assertTrue(selfkill.self_kill_target(command))

    def test_narrow_kills_pass(self):
        for command in (
            "taskkill /F /PID 999999",
            "taskkill /F /IM pythonw.exe",
            'taskkill /F /IM python.exe /FI "WINDOWTITLE eq Шахматы*"',
            'taskkill /F /FI "IMAGENAME eq python.exe" /FI "PID ne ' + str(os.getpid()) + '"',
            "Get-Process python | Where-Object { $_.MainWindowTitle -like '*Шахматы*' } | Stop-Process",
            'pkill -f "python chess_app.py"',
            "ps aux | grep chess_app | grep -v grep | awk '{print $2}' | xargs kill",
            "ps aux | grep python | grep -v luna | awk '{print $2}' | xargs kill",
            "tasklist | findstr python",
            "echo python",
        ):
            with self.subTest(command=command):
                self.assertEqual(selfkill.self_kill_target(command), "")

    def test_bash_refuses_and_tells_to_kill_by_pid(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "ran.txt"
            ctx = ToolContext(cwd=Path(tmp), output_dir=Path(tmp))
            res = _bash(ctx, {"command": "echo ran>" + str(marker) + " & taskkill /f /im python.exe"})
            self.assertFalse(res.ok)
            self.assertIn("саму Луну", res.text)
            self.assertIn("PID", res.text)
            self.assertFalse(marker.exists())  # команда не запускалась вовсе


if __name__ == "__main__":
    unittest.main()
