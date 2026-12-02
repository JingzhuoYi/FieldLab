@echo off
chcp 65001 >nul
setlocal

cd /d "%~dp0"
set "URL=http://localhost:8765"

echo ==================================================
echo   FieldLab · 荒野暗房  一键启动器 (Windows)
echo ==================================================

:: 1. 如果服务已经在运行，直接打开浏览器即可
curl -s --max-time 1 "http://127.0.0.1:8765/api/status" >nul 2>nul
if not errorlevel 1 (
  echo [提示] 检测到 FieldLab 已在后台运行，正在打开浏览器...
  start "" "%URL%"
  exit /b 0
)

:: 2. 检查并自动初始化 Python 虚拟环境
if not exist ".venv\Scripts\python.exe" (
  echo [1/2] 首次运行：正在创建 Python 虚拟环境 ^(.venv^)...
  where python >nul 2>nul
  if errorlevel 1 (
    echo [错误] 未检测到 Python，请先安装 Python 3.9+ 并勾选 Add Python to PATH。
    pause
    exit /b 1
  )
  python -m venv .venv
)

:: 3. 自动检测缺失的 Python 依赖包并自动安装
".venv\Scripts\python.exe" -c "import numpy, scipy, PIL, yaml, cv2, rawpy, tifffile" >nul 2>nul
if errorlevel 1 (
  echo [2/2] 检测到缺少 Python 依赖包，正在自动安装 ^(requirements.txt^)...
  ".venv\Scripts\python.exe" -m pip install --upgrade pip
  ".venv\Scripts\pip.exe" install -r requirements.txt
)

:: 4. 延迟 2 秒后自动打开浏览器
start "" cmd /c "timeout /t 2 /nobreak >nul && start %URL%"

echo 正在启动 FieldLab ^(%URL%^)...
echo 使用完毕后，直接关闭本窗口或按 Ctrl+C 即可安全退出。
echo.

".venv\Scripts\python.exe" run.py run --source watch
if errorlevel 1 (
  echo.
  echo 启动遇到错误，请查看上方提示信息。
  pause
)
