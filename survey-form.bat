@echo off
rem Look closely at one application form: it opens the job's form, fills what it can, never submits,
rem and writes form_report.md in that application's folder. Run start-jobhunt.bat once first (it installs things).
setlocal
cd /d "%~dp0"
set PY=.venv\Scripts\python.exe
if not exist %PY% (
  echo Run start-jobhunt.bat once first: it installs Python packages and Chromium.
  goto end
)
set ID=%1
if "%ID%"=="" set /p ID=Application ID to look at (e.g. A063): 
%PY% -m jobhunt survey %ID%
:end
pause
endlocal
