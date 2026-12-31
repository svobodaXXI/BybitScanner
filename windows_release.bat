@echo off
setlocal
cd /d "%~dp0"
if exist "%~dp0start_runtime.local.bat" call "%~dp0start_runtime.local.bat"
if errorlevel 1 exit /b 1
if not exist "%~dp0venv\Scripts\python.exe" exit /b 1
"%~dp0venv\Scripts\python.exe" -m tools.windows_release "%~1" "%~2"
exit /b %errorlevel%
