@echo off
setlocal
cd /d "%~dp0"
set "WORKBENCH_PYTHON=python"
where py >nul 2>nul
if not errorlevel 1 set "WORKBENCH_PYTHON=py -3"
%WORKBENCH_PYTHON% -c "import sys;sys.exit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>nul
if errorlevel 1 (
  echo Python 3.11 or newer is required. Install Python from python.org and reopen this launcher.
  pause
  exit /b 1
)
if not exist ".venv\Scripts\python.exe" (
  %WORKBENCH_PYTHON% -m venv .venv
  if errorlevel 1 goto failed
)
if not exist ".venv\.workbench-dependencies-beta1" (
  ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements.txt
  if errorlevel 1 goto failed
  type nul > ".venv\.workbench-dependencies-beta1"
)
".venv\Scripts\python.exe" -B -X utf8 app_entry.py %*
if errorlevel 1 goto failed
exit /b 0

:failed
echo Setup or startup failed. Check the first error shown above.
pause
exit /b 1
