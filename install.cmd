@echo off
chcp 65001 >nul
title pns-mcp
if not exist "%~dp0install.ps1" (
  echo Спершу розпакуй архів: права кнопка на ньому, "Видобути все" ^(Extract all^).
  echo Потім запусти install.cmd з теки, яка з'явилась.
  pause
  exit /b 1
)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" %*
rem timeout працює лише там, де є клавіатура: людині текст лишається на екрані, а агент не чекає
if errorlevel 1 (
  %SystemRoot%\System32\timeout.exe /t 1 >nul 2>&1 && pause
  exit /b 1
)
%SystemRoot%\System32\timeout.exe /t 60 2>nul
exit /b 0
