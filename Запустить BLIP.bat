@echo off
chcp 65001 >nul
title BLIP CLI
cd /d "%~dp0"

where py >nul 2>nul
if not errorlevel 1 (
    py -3 menu.py
    goto :done
)

where python >nul 2>nul
if not errorlevel 1 (
    python menu.py
    goto :done
)

echo Python 3.9+ не найден.
echo Установите Python с https://www.python.org/downloads/ и отметьте "Add python.exe to PATH".

:done
pause
