@echo off
rem Windows entry point for the desktop coordinator: coordinator start | status [--remote] | stop
setlocal
set "UV=%USERPROFILE%\.local\bin\uv.exe"
if not exist "%UV%" set "UV=uv"
"%UV%" run -q --no-project --python 3.12 python "%~dp0..\coordinator.py" %*
