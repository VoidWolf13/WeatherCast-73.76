@echo off
chcp 65001 >nul
title WeatherCast 73.76 - запуск с локального диска
setlocal

rem ==== ПУТИ ====
rem Сборка (канон) — в общей папке LinWinData; в ВМ это диск D:.
set SRC=D:\WeatherCast 73.76
if not exist "%SRC%\WeatherCast-73.76.exe" set SRC=%~dp0WeatherCast 73.76
rem Рабочая копия на ЛОКАЛЬНОМ диске гостя. Frozen-сборку нельзя запускать
rem прямо с virtiofs: загрузчик PyInstaller падает с
rem "Module object for pyimod02_importers is NULL!".
set DST=%LOCALAPPDATA%\WeatherCast-73.76

if not exist "%SRC%\WeatherCast-73.76.exe" (
  echo.
  echo  НЕ НАЙДЕНА сборка: "%SRC%\WeatherCast-73.76.exe"
  echo  Проверьте, что диск D: ^(LinWinData^) подключён.
  echo.
  pause
  exit /b 1
)

echo.
echo  === WeatherCast 73.76 ===
echo  Сборка  : %SRC%
echo  Рабочая : %DST%
echo.

echo  [1/3] Обновляю рабочую копию из сборки ...
rem Если в локальной копии уже есть состояние автообновления (.update\state.json),
rem программные файлы из D: не копируем: иначе сборка D: перетрёт автообновлённую
rem версию и может попасть под замену helper-а. Копируем только пользовательские
rem данные. Для принудительной синхронизации сборки: set WC_FORCE_SYNC=1.
set "AUTOUPD="
if exist "%DST%\.update\state.json" set "AUTOUPD=1"
if "%WC_FORCE_SYNC%"=="1" set "AUTOUPD="
if defined AUTOUPD (
  robocopy "%SRC%" "%DST%" /E /XO /XD _internal .update .backup /XF update.log .synthesis.lock .gui.lock runstate.json.lock config.json.lock WeatherCast-73.76.exe WeatherCastUpdater.exe VERSION ВЕРСИЯ.txt ЗАПУСК_ПРОГРАММЫ.bat ДИАГНОСТИКА.bat ПОГОДА_ПО_РАСПИСАНИЮ.bat /NFL /NDL /NJH /NJS /NP /R:1 /W:1 >nul
) else (
  robocopy "%SRC%" "%DST%" /E /XO /XD .update .backup /XF update.log .synthesis.lock .gui.lock runstate.json.lock config.json.lock /NFL /NDL /NJH /NJS /NP /R:1 /W:1 >nul
)
if errorlevel 8 (
  echo        ОШИБКА копирования. Проверьте доступ к диску.
  pause
  exit /b 1
)

echo  [2/3] Запускаю программу. Когда закончите — закройте окно ...
start /wait "" "%DST%\WeatherCast-73.76.exe"

echo  [3/3] Переношу пользовательские данные обратно в сборку ...
echo        (программные файлы и .update/.backup не копируются)
robocopy "%DST%" "%SRC%" /E /XO /XD _internal .update .backup /XF update.log runstate.json.lock config.json.lock .synthesis.lock .gui.lock WeatherCast-73.76.exe WeatherCastUpdater.exe VERSION ВЕРСИЯ.txt ЗАПУСК_ПРОГРАММЫ.bat ДИАГНОСТИКА.bat ПОГОДА_ПО_РАСПИСАНИЮ.bat /NFL /NDL /NJH /NJS /NP /R:1 /W:1 >nul
if errorlevel 8 (
  echo        ВНИМАНИЕ: часть файлов не скопировалась обратно.
) else (
  echo        готово: config.json / ПОГОДА.wav / weather.log — в сборке.
)

echo.
pause
endlocal
