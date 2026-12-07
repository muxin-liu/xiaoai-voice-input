@echo off
chcp 65001 >nul
cd /d "%~dp0"
start "" "D:\DEV\python\pythonw.exe" "%~dp0run_voxmouse.py"
