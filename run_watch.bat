@echo off
rem pythonw runs without a console window. Output goes to run.log.
rem Keep this file ASCII-only: cmd reads .bat in the ANSI codepage.
cd /d "%~dp0"
pythonw run.py watch
