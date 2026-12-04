#!/bin/bash
# FieldLab 户外 / 手机版启动器（macOS）
# 双击即可：开启手机访问 + 弹出扫码页 + 运行期间防止电脑自动休眠。
set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

PORT=8765
PAIR_URL="http://127.0.0.1:$PORT/pair"

echo "=================================================="
echo "  FieldLab  户外手机版"
echo "=================================================="

pause_and_exit() {
  read -n 1 -s -r -p "按任意键关闭窗口..."
  exit "${1:-1}"
}

# 1. 已经在运行？
if NET_JSON="$(curl -s --noproxy '*' --max-time 2 "http://127.0.0.1:$PORT/api/network" 2>/dev/null)" && [ -n "$NET_JSON" ]; then
  if echo "$NET_JSON" | grep -Eq '"lan_enabled": *true'; then
    echo "✅ FieldLab 已在运行，正在打开扫码页..."
    open "$PAIR_URL"
    exit 0
  fi
  if ! echo "$NET_JSON" | grep -q 'lan_enabled'; then
    echo "⚠️ $PORT 端口被别的程序占用了，FieldLab 无法启动。"
    echo "   请关掉其他 FieldLab 终端窗口；仍不行就重启电脑后再双击本启动器。"
    pause_and_exit 1
  fi
  # 之前用 Start_FieldLab.command 打开的「仅本机」版本还开着：自动关掉它，改用手机模式启动
  echo "🔄 检测到 FieldLab 正以「仅本机」模式运行，正在自动关闭它并改用手机模式启动..."
  for pid in $(lsof -ti "tcp:$PORT" -sTCP:LISTEN 2>/dev/null); do
    kill "$pid" 2>/dev/null || true
  done
  sleep 2
  if curl -s --noproxy '*' --max-time 1 "http://127.0.0.1:$PORT/api/network" >/dev/null 2>&1; then
    echo "⚠️ 没能自动关闭「仅本机」版本，手机连不上。"
    echo "   请关掉其他 FieldLab 终端窗口（或在其中按 Ctrl+C），再重新双击本启动器。"
    pause_and_exit 1
  fi
fi

# 2. Python 环境
if [ ! -x "$SCRIPT_DIR/.venv/bin/python" ]; then
  echo "🔧 首次运行：正在创建 Python 虚拟环境 (.venv)..."
  PYTHON_BIN="$(command -v python3 || true)"
  if [ -z "$PYTHON_BIN" ]; then
    echo "❌ 未检测到 python3，请先安装 Python 3.9+ 后重试。"
    pause_and_exit 1
  fi
  "$PYTHON_BIN" -m venv "$SCRIPT_DIR/.venv"
fi
if ! "$SCRIPT_DIR/.venv/bin/python" -c "import numpy, scipy, PIL, yaml, cv2, rawpy, tifffile" >/dev/null 2>&1; then
  echo "📦 正在安装缺少的依赖（需要联网，只在第一次）..."
  "$SCRIPT_DIR/.venv/bin/pip" install -r "$SCRIPT_DIR/requirements.txt" || {
    echo "❌ 依赖安装失败。请在有网络的地方先运行一次本启动器。"
    pause_and_exit 1
  }
fi

# 3. 相机联机（有 gphoto2 就用 USB 相机，否则用文件夹监听）
if command -v gphoto2 >/dev/null 2>&1; then
  SOURCE="gphoto2"
  echo "📷 USB 相机联机已启用"
else
  SOURCE="watch"
  echo "📂 未检测到 gphoto2，使用文件夹监听模式（USB 相机联机需先 brew install gphoto2）"
fi

# 4. 服务就绪后自动打开扫码页
(
  for _ in $(seq 1 60); do
    if curl -s --max-time 1 "http://127.0.0.1:$PORT/api/status" >/dev/null 2>&1; then
      open "$PAIR_URL"
      exit 0
    fi
    sleep 0.35
  done
) &

if [ ! -f "$SCRIPT_DIR/.fieldlab_lan_token" ]; then
  echo ""
  echo "──────────────── 第一次使用请注意 ────────────────"
  echo "🔔 马上 macOS 可能会弹出一个或两个窗口："
  echo "   ·「是否允许 Python 接受传入网络连接？」"
  echo "   ·「允许 … 查找本地网络上的设备？」"
  echo "   👉 都请点「允许」，否则手机连不上电脑。"
  echo "   （如果不小心点了拒绝：系统设置 → 网络 → 防火墙 → 选项，把 Python 改为允许；"
  echo "     以及 系统设置 → 隐私与安全性 → 本地网络，打开「终端」。）"
  echo "──────────────────────────────────────────────"
fi

echo ""
echo "🚀 正在启动，稍后会自动打开扫码页。"
echo "📱 第一次：用手机相机扫码 → 添加到主屏幕。以后手机直接点主屏图标。"
echo "📶 户外没有 Wi-Fi：打开手机「个人热点」，让电脑连上它即可。"
echo "☕ 运行期间电脑不会自动休眠（合上盖子仍会休眠）。"
echo "💡 用完直接关闭本窗口或按 Ctrl+C 退出。"
echo ""

# caffeinate -i：本窗口运行期间阻止系统空闲休眠
exec caffeinate -i "$SCRIPT_DIR/.venv/bin/python" -m fieldlab run --source "$SOURCE" --port "$PORT" --lan
