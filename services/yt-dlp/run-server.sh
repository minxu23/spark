#!/bin/bash
# launchd 调用的入口：带上 yt-dlp 所在的 PATH 后启动服务
set -euo pipefail
HOME_DIR="$(cd "$(dirname "$0")/.." && pwd)"
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
exec /usr/bin/python3 "$HOME_DIR/server.py"
