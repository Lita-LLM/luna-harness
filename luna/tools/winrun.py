"""Запускает программу с многострочным аргументом в обход cmd (см. multiline.py).
Строка запуска лежит в LUNA_PART_<номер>; ввод и вывод — унаследованные."""

import os
import shutil
import subprocess
import sys


def main() -> int:
    sys.stderr.reconfigure(encoding="utf-8")  # свои сообщения тул читает как UTF-8
    line = os.environ.get("LUNA_PART_" + sys.argv[1], "")
    name = line[1:line.find('"', 1)] if line.startswith('"') else line.split(None, 1)[0]
    # Ищем как cmd (текущая папка, потом PATH): сам CreateProcess начал бы с папки
    # этого Python и взял бы не тот python.
    found = shutil.which(name)
    if found is None:
        sys.stderr.write("Программа не найдена: " + name + "\n")
        return 9009
    if found.lower().endswith((".bat", ".cmd")):
        sys.stderr.write(name + " — пакетный файл, переносы строк ему не передать: "
                         "запиши скрипт в файл тулом write.\n")
        return 1
    code = subprocess.call(line, executable=found)
    return code if 0 <= code < 2 ** 31 else 1


if __name__ == "__main__":
    sys.exit(main())
