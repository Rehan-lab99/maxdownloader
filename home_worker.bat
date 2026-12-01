@echo off
cd /d "%~dp0"
if not exist venv (
  echo Setting up for the first time, this takes about a minute...
  py -m venv venv || python -m venv venv
)
call venv\Scripts\activate
pip install -q -r requirements.txt
if "%SITE_URL%"=="" set SITE_URL=https://www.maxdownloader.in
if "%WORKER_KEY%"=="" set /p WORKER_KEY=Type your WORKER_KEY (the same one that is set on Render): 
python home_worker.py
pause
