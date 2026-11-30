@echo off
cd /d "%~dp0"
winget install -e --id Gyan.FFmpeg
python -m venv .venv
call .venv\Scripts\activate.bat
pip install -r requirements.txt
if not exist .env copy .env.example .env
echo Pronto. Edite o arquivo .env com suas chaves.
pause
