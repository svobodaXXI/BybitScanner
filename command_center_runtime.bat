@echo off
setlocal
cd /d "%~dp0"
if exist "%~dp0start_runtime.local.bat" call "%~dp0start_runtime.local.bat"
if errorlevel 1 exit /b 2
if not exist "%~dp0venv\Scripts\python.exe" exit /b 2
if "%~1"=="trading-start" goto trading_start
if "%~1"=="switch-observe" goto switch_observe
"%~dp0venv\Scripts\python.exe" -m tools.component_control "%~1" "%~2"
exit /b %errorlevel%

:switch_observe
"%~dp0venv\Scripts\python.exe" -B -m tools.command_center_switch_probe
exit /b %errorlevel%


:trading_start
if not "%~3"=="" exit /b 2
"%~dp0venv\Scripts\python.exe" -m tools.trading_start "%~2"
exit /b %errorlevel%
