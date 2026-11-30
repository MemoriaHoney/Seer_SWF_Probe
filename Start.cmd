@echo off
setlocal
set "PYTHONUTF8=1"
set "APP=%~dp0Source\Seer_SWF_Probe.py"
py -3 -c "import sys; raise SystemExit(sys.version_info < (3, 10))" >nul 2>&1
if not errorlevel 1 goto launcher
python -c "import sys; raise SystemExit(sys.version_info < (3, 10))" >nul 2>&1
if not errorlevel 1 goto python
echo Seer_SWF_Probe requires Python 3.10 or later: https://www.python.org/downloads/
set "RESULT=1"
goto finish

:launcher
py -3 "%APP%" %*
set "RESULT=%ERRORLEVEL%"
goto finish

:python
python "%APP%" %*
set "RESULT=%ERRORLEVEL%"

:finish
if "%~1"=="" pause
exit /b %RESULT%
