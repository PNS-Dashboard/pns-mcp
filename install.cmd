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
if errorlevel 1 (
  pause
  exit /b 1
)
