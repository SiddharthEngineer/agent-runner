@echo off
rem Windows entry point for one desktop browser job: browser-worker claim | submit | tick
setlocal
set "UV=%USERPROFILE%\.local\bin\uv.exe"
if not exist "%UV%" set "UV=uv"
"%UV%" run -q --no-project --python 3.12 python "%~dp0..\browser_worker.py" %*
