@echo off
rem Double-click to open the JobEngine dashboard (http://127.0.0.1:8765). Close this window to stop it.
cd /d "%~dp0"
".venv\Scripts\python.exe" -m jobengine.cli serve
pause
