@echo off
setlocal
cd /d "%~dp0"
if exist "%~dp0start_runtime.local.bat" call "%~dp0start_runtime.local.bat"
if errorlevel 1 exit /b 2
if not exist "%~dp0venv\Scripts\python.exe" exit /b 2
"%~dp0venv\Scripts\python.exe" -m tools.component_control "%~1" "%~2"
exit /b %errorlevel%
