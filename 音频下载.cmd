@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo 请先按照 README.md 安装 Python 和项目依赖。
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -X utf8 main.py wizard
pause
