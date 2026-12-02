#!/bin/bash
set -e

# 切换到脚本所在目录（支持中文路径和空格）
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

# 补充 macOS Homebrew 常用路径（双击 .command 时默认 PATH 可能不包含）
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

URL="http://localhost:8765"

echo "=================================================="
echo "  FieldLab · 荒野暗房  一键启动器 (macOS)"
echo "=================================================="

# 1. 如果服务已经在运行，直接打开浏览器即可
if curl -s --max-time 1 "http://127.0.0.1:8765/api/status" >/dev/null 2>&1; then
  echo "✅ 检测到 FieldLab 已在后台运行，正在打开浏览器..."
  open "$URL"
  exit 0
fi

# 2. 检查并自动初始化 Python 虚拟环境
if [ ! -x "$SCRIPT_DIR/.venv/bin/python" ]; then
  echo "🔧 首次运行：正在创建 Python 虚拟环境 (.venv)..."
  PYTHON_BIN="$(command -v python3 || true)"
  if [ -z "$PYTHON_BIN" ]; then
    echo "❌ 未检测到 python3，请先安装 Python 3.9+ 后重试。"
    read -n 1 -s -r -p "按任意键关闭窗口..."
    exit 1
  fi
  "$PYTHON_BIN" -m venv "$SCRIPT_DIR/.venv"
fi

# 3. 自动检测缺失的 Python 依赖包并自动安装
if ! "$SCRIPT_DIR/.venv/bin/python" -c "import numpy, scipy, PIL, yaml, cv2, rawpy, tifffile" >/dev/null 2>&1; then
  echo "📦 检测到缺少 Python 依赖包，正在自动安装 (requirements.txt)..."
  "$SCRIPT_DIR/.venv/bin/pip" install --upgrade pip
  "$SCRIPT_DIR/.venv/bin/pip" install -r "$SCRIPT_DIR/requirements.txt"
fi

# 4. 自动检测 gphoto2（如缺失且有 Homebrew 则自动安装；失败时优雅降级为本地模式）
if ! command -v gphoto2 >/dev/null 2>&1; then
  if command -v brew >/dev/null 2>&1; then
    echo "📷 未检测到 gphoto2，正在通过 Homebrew 自动安装（首次可能需要 1–2 分钟）..."
    if brew install gphoto2; then
      echo "✅ gphoto2 安装完成！"
    else
      echo "⚠️ gphoto2 自动安装失败，将先以本地目录/导入模式启动。"
    fi
  else
    echo "ℹ️ 未检测到 gphoto2 与 Homebrew（如需 USB 相机联机，请先安装 Homebrew 后运行 brew install gphoto2）。"
  fi
fi

if command -v gphoto2 >/dev/null 2>&1; then
  SOURCE="gphoto2"
  echo "📷 已启用：USB 相机联机 + 网页暗房 + 本地导入"
else
  SOURCE="watch"
  echo "📂 已启用：本地目录监听 + 网页暗房 + 本地导入"
fi

# 5. 等待服务就绪后自动在默认浏览器中打开页面
(
  for _ in $(seq 1 40); do
    if curl -s --max-time 1 "http://127.0.0.1:8765/api/status" >/dev/null 2>&1; then
      open "$URL"
      exit 0
    fi
    sleep 0.35
  done
) &

echo "🚀 正在启动 FieldLab ($URL)..."
echo "💡 使用完毕后，直接关闭本窗口或按 Ctrl+C 即可安全退出。"
echo ""

"$SCRIPT_DIR/.venv/bin/python" "$SCRIPT_DIR/run.py" run --source "$SOURCE"
