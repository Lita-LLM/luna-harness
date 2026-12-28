"""Вывод команд в чужих кодировках не роняет тул bash (Windows: dir в cp866)."""

import sys
import unittest

from luna.tools.decode import decode_output
from luna.tools.shell import _decode


class DecodeTest(unittest.TestCase):
    def test_utf8_and_crlf(self):
        self.assertEqual(_decode("привет\r\nмир".encode("utf-8")), "привет\nмир")

    def test_never_raises_on_foreign_bytes(self):
        text = _decode("Том в устройстве".encode("cp866") + b"\x98\xff")
        self.assertIsInstance(text, str)

    @unittest.skipUnless(sys.platform == "win32", "OEM-кодировка есть только на Windows")
    def test_oem_codepage_on_windows(self):
        import ctypes

        oem = "cp" + str(ctypes.windll.kernel32.GetOEMCP())
        sample = "Том в устройстве" if oem == "cp866" else "Volume in drive"
        self.assertEqual(_decode(sample.encode(oem)), sample)


class MixedCodepagesTest(unittest.TestCase):
    """dir пишет в cp866, Python — в cp1251, git — в UTF-8, и всё в одном выводе."""

    def decode(self, *lines):
        return decode_output(b"\r\n".join(lines), pages=("cp866", "cp1251"))

    def test_kazhdaya_stroka_v_svoey(self):
        text = self.decode("Том в устройстве C".encode("cp866"),
                           "Ошибка: файл не найден".encode("cp1251"),
                           "привет".encode("utf-8"),
                           "ВНИМАНИЕ".encode("cp1251"))
        self.assertEqual(text, "Том в устройстве C\nОшибка: файл не найден\nпривет\nВНИМАНИЕ")

    def test_korotkaya_stroka_sleduet_za_vsem_vyvodom(self):
        text = self.decode("Проверка завершена".encode("cp1251"), "в".encode("cp1251"))
        self.assertEqual(text, "Проверка завершена\nв")

    def test_razryady_u_dir_i_ramki_tree(self):
        size = "17:00     1\xa0234\xa0567 big.bin"
        tree = "└───Документы"
        self.assertEqual(self.decode(size.encode("cp866")), size)
        self.assertEqual(self.decode(tree.encode("cp866")), tree)

    def test_zapadnaya_sistema_kak_ran_she(self):
        self.assertEqual(decode_output("café ├".encode("cp437"), pages=("cp437", "cp1252")),
                         "café ├")


if __name__ == "__main__":
    unittest.main()
