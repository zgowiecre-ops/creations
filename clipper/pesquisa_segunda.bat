@echo off
cd /d "%~dp0"
call .venv\Scripts\activate.bat
python clipper.py pesquisa >> log.txt 2>&1
