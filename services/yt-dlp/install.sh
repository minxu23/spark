#!/bin/bash
# 一次性安装（用户自己运行，Spark 不会运行它）：
#   把本目录复制到 ~/services/yt-dlp → 装 yt-dlp（brew）→ 生成密钥 → 链接 ytdlpctl
# 不自动启动：要用时 ytdlpctl start。
set -euo pipefail
SRC="$(cd "$(dirname "$0")" && pwd)"
DEST="$HOME/services/yt-dlp"
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

command -v brew >/dev/null || { echo "没找到 brew。先安装 Homebrew（https://brew.sh）。"; exit 1; }
command -v yt-dlp >/dev/null || brew install yt-dlp
command -v ffmpeg >/dev/null || brew install ffmpeg

mkdir -p "$DEST/bin" "$DEST/downloads" "$DEST/launchd"
cp "$SRC/server.py" "$SRC/config.env" "$SRC/ytdlpctl" "$DEST/"
cp "$SRC/run-server.sh" "$DEST/bin/"
chmod +x "$DEST/ytdlpctl" "$DEST/bin/run-server.sh"

if [[ ! -s "$DEST/.api_key" ]]; then
  ( umask 077; openssl rand -hex 24 > "$DEST/.api_key" )
  echo "已生成密钥 $DEST/.api_key（权限 600）"
fi
mkdir -p "$HOME/.local/bin" "$HOME/.spark/keys"
ln -sf "$DEST/ytdlpctl" "$HOME/.local/bin/ytdlpctl"
( umask 077; cp "$DEST/.api_key" "$HOME/.spark/keys/ytdlp.key" )
echo "已把密钥放到 ~/.spark/keys/ytdlp.key（Spark 从这里读）"
echo
echo "装好了。运行：ytdlpctl start"
