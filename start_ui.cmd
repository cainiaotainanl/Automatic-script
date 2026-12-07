@echo off
chcp 65001 >nul
cd /d "%~dp0"
taskkill /F /IM pythonw.exe >nul 2>&1
start "" pythonw "%~dp0pta_floating_ui.py"
