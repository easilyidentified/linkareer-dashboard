@echo off
rem Keep this file ASCII-only: cmd reads .bat in the ANSI codepage.
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0register_tasks.ps1"
pause
