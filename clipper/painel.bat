@echo off
cd /d "%~dp0"
call .venv\Scripts\activate.bat
start http://localhost:8765
python clipper.py review
