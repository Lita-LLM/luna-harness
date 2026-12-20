# Установка Лунапарка в Windows. Запускается через install.bat из папки программы.
# Удаление команды (данные не трогаются): install.bat --uninstall
# Зависимостей нет — нужен только Python 3.10+. Повторный запуск безопасен (идемпотентен).

param([switch]$Uninstall)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$Here = Split-Path -Parent $MyInvocation.MyCommand.Path
$BinDir = Join-Path $env:LOCALAPPDATA "Luna\bin"
$Launcher = Join-Path $BinDir "luna.cmd"

if ($args -contains "--uninstall") { $Uninstall = $true }

function Fail($what, $hint) {
    Write-Host ""
    Write-Host "  ✗ $what" -ForegroundColor Red
    Write-Host "    $hint"
    exit 1
}

# PATH пользователя читаем и пишем сырым: [Environment]::SetEnvironmentVariable делает
# из REG_EXPAND_SZ обычную строку и навсегда раскрывает записи вида %USERPROFILE%\...
function Get-UserPath {
    $key = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey("Environment")
    if (-not $key) { return "" }
    try { return [string]$key.GetValue("Path", "", "DoNotExpandEnvironmentNames") } finally { $key.Close() }
}

function Set-UserPath($value) {
    $key = [Microsoft.Win32.Registry]::CurrentUser.CreateSubKey("Environment")
    try { $key.SetValue("Path", $value, [Microsoft.Win32.RegistryValueKind]::ExpandString) } finally { $key.Close() }
    # Пустышка через штатный API нужна только ради рассылки WM_SETTINGCHANGE,
    # иначе новые терминалы не увидят PATH до перелогина.
    [Environment]::SetEnvironmentVariable("LUNA_INSTALL_PING", "1", "User")
    [Environment]::SetEnvironmentVariable("LUNA_INSTALL_PING", $null, "User")
}

function Test-SameDir($entry, $dir) {
    [Environment]::ExpandEnvironmentVariables($entry).TrimEnd("\") -ieq $dir.TrimEnd("\")
}

function Remove-UserPathEntry($dir) {
    $userPath = Get-UserPath
    if (-not $userPath) { return }
    $parts = @($userPath -split ";" | Where-Object { $_ -and -not (Test-SameDir $_ $dir) })
    if ($parts.Count -ne @($userPath -split ";" | Where-Object { $_ }).Count) { Set-UserPath ($parts -join ";") }
}

if ($Uninstall) {
    if (Test-Path $Launcher) {
        Remove-Item $Launcher -Force
        Write-Host "  ✓ Команда luna удалена: $Launcher"
    } else {
        Write-Host "  Команда luna не была установлена ($Launcher нет) — удалять нечего."
    }
    Remove-UserPathEntry $BinDir
    if ((Test-Path $BinDir) -and -not (Get-ChildItem $BinDir -Force)) {
        Remove-Item $BinDir -Force
    }
    Write-Host "  Данные Лунапарка (LUNA_HOME, по умолчанию папка .luna в профиле) не тронуты."
    exit 0
}

Write-Host "== Лунапарк: установка =="
Write-Host "  Папка: $Here" -ForegroundColor DarkGray

if (-not (Test-Path (Join-Path $Here "luna\__main__.py"))) {
    Fail "Установщик запущен не из папки Лунапарка" "Распакуй архив целиком (или склонируй репозиторий) и запусти install.bat из получившейся папки."
}

# Кандидата не отсеиваем по пути, а запускаем и спрашиваем версию: новый Python install manager
# (стандартный способ установки с 3.14) кладёт настоящие python/py в WindowsApps, рядом
# с заглушкой магазина. Заглушка с аргументами просто выходит с ошибкой.
function Test-Python($exe, $pre) {
    $code = "import sys; print('LUNA_PY=' + sys.executable); sys.exit(0 if sys.version_info >= (3, 10) else 1)"
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $exe
    $psi.Arguments = (@($pre, "-c", "`"$code`"") | Where-Object { $_ }) -join " "
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardInput = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    # Путь с кириллицей в имени профиля иначе приедет в кодировке ANSI и сломает лаунчер.
    $psi.StandardOutputEncoding = [System.Text.Encoding]::UTF8
    $psi.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8"
    # Менеджер Python без единой версии иначе сам полезет её скачивать.
    $psi.EnvironmentVariables["PYTHON_MANAGER_AUTOMATIC_INSTALL"] = "false"
    try { $p = [System.Diagnostics.Process]::Start($psi) } catch { return $null }
    # Закрытый stdin и таймаут: вопрос или зависший первый запуск не подвесят установку.
    $p.StandardInput.Close()
    $out = $p.StandardOutput.ReadToEndAsync()
    $null = $p.StandardError.ReadToEndAsync()
    if (-not $p.WaitForExit(20000)) {
        try { $p.Kill() } catch {}
        return $null
    }
    if ($p.ExitCode -ne 0 -or -not $out.Wait(5000)) { return $null }
    foreach ($line in ($out.Result -split "`r?`n")) {
        if ($line.StartsWith("LUNA_PY=")) { return $line.Substring(8).Trim() }
    }
    return $null
}

function Get-PythonCandidates {
    # Сначала то, что в PATH: это выбор пользователя.
    foreach ($name in "py", "python", "python3") {
        foreach ($cmd in @(Get-Command $name -All -CommandType Application -ErrorAction SilentlyContinue)) {
            [pscustomobject]@{ Exe = $cmd.Source; Pre = $(if ($name -eq "py") { "-3" } else { $null }) }
        }
    }
    # Потом поставленное мимо PATH (галочку «Add to PATH» снимают часто): реестр PEP 514
    # и обычные папки установщиков, новые версии вперёд.
    $found = @()
    foreach ($root in "HKCU:\Software\Python", "HKLM:\Software\Python", "HKLM:\Software\WOW6432Node\Python") {
        foreach ($key in @(Get-ChildItem $root -ErrorAction SilentlyContinue | Get-ChildItem -ErrorAction SilentlyContinue)) {
            $ip = Get-ItemProperty (Join-Path $key.PSPath "InstallPath") -ErrorAction SilentlyContinue
            if (-not $ip) { continue }
            if ($ip.ExecutablePath) { $found += $ip.ExecutablePath }
            elseif ($ip.'(default)') { $found += Join-Path $ip.'(default)' "python.exe" }
        }
    }
    $dirs = "$env:LOCALAPPDATA\Python\pythoncore-3*", "$env:LOCALAPPDATA\Programs\Python\Python3*", "$env:ProgramFiles\Python3*", "$env:SystemDrive\Python3*"
    foreach ($d in $dirs) {
        $found += @(Get-ChildItem (Join-Path $d "python.exe") -ErrorAction SilentlyContinue | ForEach-Object { $_.FullName })
    }
    $found | Sort-Object -Descending {
        if ((Split-Path (Split-Path $_ -Parent) -Leaf) -match '3\.?(\d+)') { [int]$Matches[1] } else { 0 }
    } | ForEach-Object { [pscustomobject]@{ Exe = $_; Pre = $null } }
}

function Find-Python {
    $seen = @{}
    foreach ($c in @(Get-PythonCandidates)) {
        $key = "$($c.Exe)|$($c.Pre)"
        if ($seen[$key]) { continue }
        $seen[$key] = $true
        $exe = Test-Python $c.Exe $c.Pre
        if ($exe) { return $exe }
    }
    return $null
}

$Python = Find-Python
if (-not $Python) {
    Fail "Не найден Python 3.10 или новее" "Поставь Python с python.org или выполни в терминале: winget install Python.Python.3.14 (если уже стоит менеджер Python, хватит команды: py install 3.14) — и запусти install.bat снова."
}
Write-Host "  Python: $Python" -ForegroundColor DarkGray

# Лаунчер: найденный Python; папка именно этой копии репозитория — первой в sys.path,
# поэтому неважно, из какого каталога запускают luna.
New-Item -ItemType Directory -Path $BinDir -Force | Out-Null
# cmd читает батник в OEM-кодировке, а не в UTF-8, и кириллица в пути (обычно это имя профиля,
# а новый менеджер Python ставит всё внутрь профиля) ломала лаунчер. Профильные префиксы
# заменяем переменными: cmd раскроет их в юникоде при любой кодовой странице.
function ConvertTo-CmdPath($path) {
    foreach ($var in "LOCALAPPDATA", "APPDATA", "USERPROFILE") {
        $val = [Environment]::GetEnvironmentVariable($var)
        if (-not $val) { continue }
        $val = $val.TrimEnd("\")
        if ($path.StartsWith($val + "\", [StringComparison]::OrdinalIgnoreCase)) {
            return "%$var%" + $path.Substring($val.Length)
        }
    }
    return $path
}
$OemCp = 0
try { $OemCp = [int](Get-ItemProperty "HKLM:\SYSTEM\CurrentControlSet\Control\Nls\CodePage" -ErrorAction Stop).OEMCP } catch {}
$cmdEncoding = New-Object System.Text.UTF8Encoding($false)
if ($OemCp -and $OemCp -ne 65001) {
    try { $cmdEncoding = [System.Text.Encoding]::GetEncoding($OemCp) } catch {}
}
$code = "import sys; sys.path.insert(0, sys.argv.pop(1)); from luna.__main__ import main; sys.exit(main())"
# Луну убили насмерть (taskkill /F) — сама она терминал не вернёт: мышь осталась
# бы включённой, и оболочка печатала бы координаты курсора. Лаунчер — cmd, а не
# python, поэтому переживает такое убийство и выключает мышь сам. Пара
# ?1049h/?1049l выводит из альтернативного экрана и безвредна вне его.
$e = [char]27
$termReset = "$($e)[?1000l$($e)[?1002l$($e)[?1003l$($e)[?1006l$($e)[?2004l$($e)[0m$($e)[?25h$($e)[?1049h$($e)[?1049l"
$launcherText = "@echo off`r`nsetlocal`r`n`"$(ConvertTo-CmdPath $Python)`" -c `"$code`" `"$(ConvertTo-CmdPath $Here)`" %*`r`n" +
    "set `"LUNA_RC=%ERRORLEVEL%`"`r`n" +
    "if not `"%LUNA_RC%`"==`"0`" <nul set /p `"=$termReset`" >CON 2>nul`r`n" +
    "exit /b %LUNA_RC%`r`n"
[System.IO.File]::WriteAllText($Launcher, $launcherText, $cmdEncoding)
Write-Host "  ✓ Команда: $Launcher"

# Папка лаунчера — в PATH пользователя (без прав администратора), если её там ещё нет.
$userPath = Get-UserPath
$parts = @()
if ($userPath) { $parts = @($userPath -split ";" | Where-Object { $_ }) }
$already = $false
foreach ($p in $parts) { if (Test-SameDir $p $BinDir) { $already = $true } }
if (-not $already) {
    Set-UserPath (($parts + $BinDir) -join ";")
    Write-Host "  ✓ Папка добавлена в PATH пользователя: $BinDir"
    Write-Host "    Уже открытые терминалы её не увидят — открой новый."
} else {
    Write-Host "  Папка уже есть в PATH пользователя."
}
if (($env:Path -split ";") -notcontains $BinDir) { $env:Path = "$env:Path;$BinDir" }

# Самопроверка — в обычной кодовой странице консоли, как у пользователя: install.bat
# переключает её на UTF-8 и иначе спрятал бы сломанный лаунчер.
$ErrorActionPreference = "Continue"
if ($OemCp -and $OemCp -ne 65001) {
    $out = cmd /c "chcp $OemCp >nul & `"$Launcher`" --version" 2>&1
    $rc = $LASTEXITCODE
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
} else {
    $out = & $Launcher --version 2>&1
    $rc = $LASTEXITCODE
}
$ErrorActionPreference = "Stop"
if ($rc -ne 0) {
    Fail "Луна не запускается через лаунчер" "Вывод: $out"
}
Write-Host "  ✓ Проверка: $out"
Write-Host ""
Write-Host "  ✓ Готово! Запуск: luna · Обновление git-копии: luna update · Удаление команды: install.bat --uninstall"
Write-Host "  Данные лежат в папке .luna профиля (или LUNA_HOME) и при удалении команды не трогаются."
exit 0
