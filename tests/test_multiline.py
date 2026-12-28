"""Многострочные команды: выполняются все строки (или честный отказ), и защита их видит."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from luna.guard.policy import check_irreversible
from luna.tools.multiline import Refused, prepare
from luna.tools.registry import ToolContext
from luna.tools.shell import _bash


class PrepareTest(unittest.TestCase):
    """Разбор — чистые функции, гоняется на всех системах."""

    def test_odnostrochnaya_ne_menyaetsya(self):
        command = 'dir /b | findstr "a b" 2>&1\n'
        self.assertEqual(prepare(command), (command, {}))

    def test_perenos_v_kavychkah_uhodit_v_okruzhenie(self):
        line, env = prepare('cd /d x && python -c "a=1\nprint(a)" > out.txt 2>&1 | findstr 1')
        self.assertNotIn("\n", line)
        self.assertTrue(line.startswith("cd /d x && "))
        self.assertIn('winrun.py" 1 >out.txt 2>&1 | findstr 1', line)
        self.assertEqual(env, {"LUNA_PART_1": 'python -c "a=1\nprint(a)"'})

    def test_kavychka_so_sleshem(self):
        _, env = prepare('python -c "print(\\"a\\")\nx = 1"')
        self.assertEqual(env["LUNA_PART_1"], 'python -c "print(\\"a\\")\nx = 1"')
        # а у пути "C:\папка\" последняя кавычка — конец, как у cmd
        line, env = prepare('cd "C:\\x\\" && python -c "a\nb"')
        self.assertTrue(line.startswith('cd "C:\\x\\" && '))
        self.assertEqual(env["LUNA_PART_1"], 'python -c "a\nb"')

    def test_stroki_soedinyayutsya(self):
        line, env = prepare("echo a\r\n\r\n# > nope\n:: тоже\necho b &&\necho c\n| findstr c")
        self.assertEqual((line, env), ("echo a&echo b &&echo c| findstr c", {}))

    def test_otkaz_vmesto_obrezki(self):
        for command in ("python - <<'EOF'\nprint(1)\nEOF",
                        "if exist x echo y\necho z",
                        "(echo a\necho b)",
                        'echo "a\nb"',
                        'echo one\necho "two'):
            with self.subTest(command=command), self.assertRaises(Refused):
                prepare(command)


class GuardLinesTest(unittest.TestCase):
    def test_opasnoe_so_vtoroy_stroki(self):
        for command in ("echo hi\nshutdown /s", "echo hi\nrm -rf x", "echo hi\n\tformat c:"):
            with self.subTest(command=command):
                self.assertIsNotNone(check_irreversible("bash", {"command": command}))


@unittest.skipUnless(sys.platform == "win32", "cmd.exe")
class CmdRunTest(unittest.TestCase):
    def run_bash(self, command: str):
        with tempfile.TemporaryDirectory() as tmp:
            return _bash(ToolContext(cwd=Path(tmp)), {"command": command})

    def test_vse_stroki_vypolnyayutsya(self):
        res = self.run_bash("echo one\necho two")
        self.assertIn("one", res.text)
        self.assertIn("two", res.text)

    def test_python_s_perenosami(self):
        python = '"' + sys.executable + '"'
        res = self.run_bash(python + ' -c "import sys\nprint(\'alpha\')\nprint(\'beta\')"'
                            " | findstr beta && " + python + ' -c "import sys\nsys.exit(3)"')
        self.assertIn("beta", res.text)
        self.assertNotIn("alpha", res.text)
        self.assertIn("Код выхода: 3", res.text)

    def test_vmeste_s_chuzhoy_kodovoy_stranicey(self):
        with mock.patch("luna.tools.shell._foreign_codepage", return_value=65001):
            res = self.run_bash('"' + sys.executable + '" -c "a = 6\nprint(a * 7)"\necho ✦é')
        self.assertIn("42", res.text)
        self.assertIn("✦é", res.text)

    def test_otkaz_dohodit_do_modeli(self):
        res = self.run_bash("cat <<EOF\nx\nEOF")
        self.assertFalse(res.ok)
        self.assertIn("НЕ выполнена", res.text)


if __name__ == "__main__":
    unittest.main()
