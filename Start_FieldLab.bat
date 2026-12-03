@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "URL=http://localhost:8765"

echo ==================================================
echo   FieldLab · 荒野暗房  启动器 (Windows · 仅本机)
echo ==================================================

:: 已经在运行？直接打开浏览器
curl -s --max-time 1 "http://127.0.0.1:8765/api/status" >nul 2>nul
if errorlevel 1 goto :not_running
echo [提示] FieldLab 已在运行，正在打开浏览器...
start "" "%URL%"
exit /b 0

:not_running

:: ---- Python 环境（只在第一次需要联网安装）----
if exist ".venv\Scripts\python.exe" goto :have_venv
echo [首次运行] 正在检查 Python...
set "PY="
python -c "import sys; v=sys.version_info; assert v[0]*100+v[1] >= 309" >nul 2>nul && set "PY=python"
if not defined PY py -3 -c "import sys; v=sys.version_info; assert v[0]*100+v[1] >= 309" >nul 2>nul && set "PY=py -3"
if defined PY goto :make_venv
echo.
echo [错误] 没有找到 Python 3.9 或更新版本。
echo        请到 https://www.python.org/downloads/ 下载安装，
echo        安装第一页务必勾选「Add python.exe to PATH」，装完后重新双击本文件。
echo.
pause
exit /b 1

:make_venv
echo [首次运行] 正在创建 Python 虚拟环境 .venv ...
%PY% -m venv .venv
if not exist ".venv\Scripts\python.exe" goto :venv_failed
goto :have_venv

:venv_failed
echo [错误] 创建 Python 虚拟环境失败，请查看上方提示。
pause
exit /b 1

:have_venv
".venv\Scripts\python.exe" -c "import numpy, scipy, PIL, yaml, cv2, rawpy, tifffile" >nul 2>nul
if not errorlevel 1 goto :deps_ok
echo [首次运行] 正在安装依赖包（需要联网，几百 MB，约 1-3 分钟）...
".venv\Scripts\python.exe" -m pip install --upgrade pip
".venv\Scripts\python.exe" -m pip install -r requirements.txt
".venv\Scripts\python.exe" -c "import numpy, scipy, PIL, yaml, cv2, rawpy, tifffile" >nul 2>nul
if not errorlevel 1 goto :deps_ok
echo.
echo [错误] 依赖安装失败。请确认电脑已联网后重新双击本文件。
pause
exit /b 1

:deps_ok

:: 服务就绪后自动打开浏览器
start "" /min powershell -NoProfile -WindowStyle Hidden -Command "for ($i = 0; $i -lt 80; $i++) { try { Invoke-WebRequest -UseBasicParsing -TimeoutSec 1 http://127.0.0.1:8765/api/status | Out-Null; Start-Process 'http://localhost:8765'; break } catch { Start-Sleep -Milliseconds 400 } }"

echo 正在启动 FieldLab（%URL%），稍后会自动打开浏览器。
echo 用完直接关闭本窗口或按 Ctrl+C 退出。
echo.
".venv\Scripts\python.exe" run.py run --source watch
if errorlevel 1 pause
