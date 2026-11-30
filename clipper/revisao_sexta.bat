@echo off
cd /d "%~dp0"
call .venv\Scripts\activate.bat
python clipper.py revisao >> log.txt 2>&1
