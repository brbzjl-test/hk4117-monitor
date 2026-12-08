#!/bin/zsh
set -e

cd "${0:A:h}"
if [[ ! -x .venv/bin/python ]]; then
  RUNTIME_PY="${HK4117_PYTHON:-$(command -v python3 || true)}"
  if [[ -z "$RUNTIME_PY" ]] || ! "$RUNTIME_PY" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
    echo "请先安装 Python 3.10 或更新版本，再重新打开本程序。"
    echo "也可以通过 HK4117_PYTHON 指定 Python 路径。"
    read -r "?按回车退出…"
    exit 1
  fi
  echo "首次运行：正在准备 HK4117 运行环境…"
  "$RUNTIME_PY" -m venv .venv
  .venv/bin/python -m pip install -r requirements.txt
fi

echo "即将请求 macOS 管理员授权，以便从被系统驱动占用的 HK4117 USB 接口读取标定温度。"
echo "关闭此窗口或按 Control-C 可停止程序，届时会恢复相机原有的人体补偿设置。"
sudo /usr/bin/caffeinate -i -s .venv/bin/python -m hk4117.server --open-browser
