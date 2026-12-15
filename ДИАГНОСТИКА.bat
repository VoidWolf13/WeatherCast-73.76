@echo off
chcp 65001 >nul
title WeatherCast 73.76 - ДИАГНОСТИКА
setlocal
set SRC=D:\WeatherCast 73.76
if not exist "%SRC%\WeatherCast-73.76.exe" set SRC=%~dp0WeatherCast 73.76
set DST=%LOCALAPPDATA%\WeatherCast-73.76
cls
echo ============================================================
echo   ДИАГНОСТИКА WeatherCast 73.76
echo ============================================================
echo.
echo [1/6] Копирую сборку на локальный диск (обход virtiofs) ...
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
if errorlevel 8 (echo        ОШИБКА копирования & pause & exit /b 1)
if not exist "%DST%\WeatherCast-73.76.exe" (echo        EXE НЕ НАЙДЕН: %DST% & pause & exit /b 1)
echo        готово: %DST%
echo.
echo [2/6] Проверяю интернет (api.open-meteo.com) ...
ping -n 2 api.open-meteo.com >nul 2>&1 && (echo        ping ЕСТЬ) || (echo        ping НЕ ПРОШЁЛ !!!)
echo.
echo [3/6] Чищу старые логи ...
del "%DST%\weather.log" >nul 2>&1
del "%TEMP%\weather.log" >nul 2>&1
echo        готово
echo.
echo [4/6] Запускаю. Нажмите "Создать файл погоды", дождитесь остановки индикатора и закройте окно.
start /wait "" "%DST%\WeatherCast-73.76.exe"
echo.
echo [5/6] Результаты ...
echo ---------- weather.log ----------
if exist "%DST%\weather.log" (type "%DST%\weather.log") else (echo    НЕТ)
echo ---------- weather.log в %%TEMP%% ----------
if exist "%TEMP%\weather.log" (type "%TEMP%\weather.log") else (echo    НЕТ)
echo ---------- ПОГОДА.wav ----------
if exist "%DST%\ПОГОДА.wav" (dir "%DST%\ПОГОДА.wav") else (echo    НЕ СОЗДАН)
echo.
echo [6/6] Возвращаю пользовательские данные в сборку ...
echo        (программные файлы и .update/.backup не копируются)
robocopy "%DST%" "%SRC%" /E /XO /XD _internal .update .backup /XF update.log runstate.json.lock config.json.lock .synthesis.lock .gui.lock WeatherCast-73.76.exe WeatherCastUpdater.exe VERSION ВЕРСИЯ.txt ЗАПУСК_ПРОГРАММЫ.bat ДИАГНОСТИКА.bat ПОГОДА_ПО_РАСПИСАНИЮ.bat /NFL /NDL /NJH /NJS /NP /R:1 /W:1 >nul
if errorlevel 8 (echo        ВНИМАНИЕ: часть файлов не скопировалась обратно.) else (echo        готово: изменения в %SRC%)
echo ============================================================
pause
endlocal
