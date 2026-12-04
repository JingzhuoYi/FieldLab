@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "PAIR_URL=http://127.0.0.1:8765/pair"

echo ==================================================
echo   FieldLab  户外手机版 (Windows)
echo ==================================================

:: 已经在运行？
curl -s --noproxy "*" --max-time 2 "http://127.0.0.1:8765/api/network" > "%TEMP%\fieldlab_net.json" 2>nul
if errorlevel 1 goto :not_running
findstr /c:"lan_enabled" "%TEMP%\fieldlab_net.json" >nul
if errorlevel 1 goto :port_busy
findstr /r /c:"lan_enabled.: *true" "%TEMP%\fieldlab_net.json" >nul
if errorlevel 1 goto :running_local
echo [提示] FieldLab 已在运行，正在打开扫码页...
start "" "%PAIR_URL%"
exit /b 0

:running_local
:: 之前用 Start_FieldLab.bat 打开的「仅本机」版本还开着：自动关掉它，改用手机模式启动
echo [提示] 检测到 FieldLab 正以「仅本机」模式运行，正在自动关闭它并改用手机模式启动...
for /f "tokens=2,5" %%a in ('netstat -ano -p tcp ^| findstr /c:":8765"') do (
  echo %%a| findstr /e /c:":8765" >nul && if not "%%b"=="0" taskkill /PID %%b /F >nul 2>nul
)
timeout /t 2 /nobreak >nul
curl -s --noproxy "*" --max-time 1 "http://127.0.0.1:8765/api/network" >nul 2>nul
if errorlevel 1 goto :not_running
echo [注意] 没能自动关闭「仅本机」版本，手机连不上。
echo        请关掉其他所有 FieldLab 黑色窗口，再重新双击本文件。
pause
exit /b 1

:port_busy
echo [注意] 8765 端口被别的程序占用了，FieldLab 无法启动。
echo        请关掉其他所有 FieldLab 黑色窗口；仍不行就重启电脑后再双击本文件。
pause
exit /b 1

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

if exist ".fieldlab_lan_token" goto :skip_first_tip
echo.
echo ---------------- 第一次使用请注意 ----------------
echo  马上 Windows 可能弹出「Windows 安全中心已阻止此应用的部分功能」：
echo   1. 把「专用网络」和「公用网络」两个勾都勾上
echo      （手机热点常被 Windows 当作公用网络，不勾手机会连不上；有访问口令保护）
echo   2. 点「允许访问」
echo  如果不小心点了取消：开始菜单搜索「允许应用通过 Windows 防火墙」，
echo  点「更改设置」，找到 Python，把「专用」「公用」都勾上。
echo --------------------------------------------------
:skip_first_tip

:: 服务就绪后自动打开扫码页
start "" /min powershell -NoProfile -WindowStyle Hidden -Command "for ($i = 0; $i -lt 80; $i++) { try { Invoke-WebRequest -UseBasicParsing -TimeoutSec 1 http://127.0.0.1:8765/api/status | Out-Null; Start-Process 'http://127.0.0.1:8765/pair'; break } catch { Start-Sleep -Milliseconds 400 } }"

echo.
echo 正在启动，稍后会自动打开扫码页。
echo 第一次：用手机相机扫码，再添加到主屏幕。以后手机直接点主屏图标。
echo 户外没有 Wi-Fi：打开手机「个人热点」，让电脑连上它即可。
echo 运行期间电脑不会自动睡眠（合上盖子仍可能睡眠）。
echo 用完直接关闭本窗口或按 Ctrl+C 退出。
echo.
".venv\Scripts\python.exe" run.py run --source watch --port 8765 --lan
if errorlevel 1 pause
