@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"
python -m pytest -q %*
pause
