@echo off
setlocal
cd /d "%~dp0..\.."

where python >nul 2>nul
if errorlevel 1 (
  echo ERROR: python not found. Install Python 3.10 or 3.11 and check 'Add Python to PATH'.
  pause
  exit /b 1
)

if not exist .venv (
  python -m venv .venv
)
call .venv\Scripts\activate.bat
python -m pip install -r requirements.txt
python manage.py migrate --noinput
python manage.py seed_console
python manage.py seed_sim_company

echo.
echo Console:
echo   minimal demo : http://127.0.0.1:8000/ai/console/?token=console
echo   full demo    : http://127.0.0.1:8000/ai/console/?token=sim_co
echo Stop: press Ctrl+C
echo.
python manage.py runserver 0.0.0.0:8000 --noreload
pause
