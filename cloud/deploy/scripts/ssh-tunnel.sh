#!/usr/bin/env bash
# 用普通的 ssh -L 打开管理后台的隧道（跟云厂商无关）。在开发机上跑。
# Google Cloud 上走 IAP 的版本是 gcp/console-tunnel.sh；主机的 22 端口对你开着时用本脚本。
#
#   cloud/deploy/scripts/ssh-tunnel.sh [--apply] [--config <路径>] [--target <用户名@主机>] [--local-port <端口>]
#
# 本机的 127.0.0.1:<本地端口>（默认 8781）→ 主机的 127.0.0.1:8781（第 2 步的管理后台只听这里）。
# 只绑本机回环地址，同一网络里的别人连不上。隧道开着时命令不退出，按 Ctrl-C 关掉。
# 主机地址从 --target 读，不给就读配置文件里的 SPARK_SSH_TARGET。
# 主机的身份核对按 ssh 的默认做法：第一次连会问指纹，要跟主机上的 ssh-keygen -lf 输出核对。

set -euo pipefail
SCRIPT_NAME="ssh-tunnel"
HERE="$(cd "$(dirname -- "$0")" && pwd -P)"
# shellcheck source=common.sh
. "$HERE/common.sh"

usage() {
	cat <<'EOF'
用法：ssh-tunnel.sh [--apply] [--config <路径>] [--target <用户名@主机>] [--local-port <端口>]
  --target <用户名@主机>   要连的主机（不给就读配置文件里的 SPARK_SSH_TARGET）
  --local-port <端口>      本机用哪个端口（默认 8781，1024–65535）
EOF
	usage_common
}

LOCAL_PORT="$CONSOLE_PORT"
TARGET=""
parse_common "$@"
set -- ${REST[@]+"${REST[@]}"}
while [ "$#" -gt 0 ]; do
	case "$1" in
	--local-port)
		[ "$#" -ge 2 ] || die "--local-port 后面要跟端口"
		LOCAL_PORT="$2"
		shift
		;;
	--local-port=*) LOCAL_PORT="${1#--local-port=}" ;;
	--target)
		[ "$#" -ge 2 ] || die "--target 后面要跟 用户名@主机"
		TARGET="$2"
		shift
		;;
	--target=*) TARGET="${1#--target=}" ;;
	*) die "不认识的参数 ${1}（--help 看用法）" ;;
	esac
	shift
done
re='^[0-9]{4,5}$'
if ! [[ $LOCAL_PORT =~ $re ]] || [ "$LOCAL_PORT" -lt 1024 ] || [ "$LOCAL_PORT" -gt 65535 ]; then
	die "本地端口要在 1024–65535 之间"
fi
if [ -n "$TARGET" ]; then
	check_key SPARK_SSH_TARGET "$TARGET"
	if [ "$APPLY" = 1 ]; then say "模式：执行（--apply）"; else say "模式：只预览。下面的命令没有执行"; fi
else
	load_config SPARK_SSH_TARGET
	TARGET="$SPARK_SSH_TARGET"
fi
if [ "$APPLY" = 1 ]; then
	command -v ssh >/dev/null 2>&1 || die "找不到 ssh"
fi

step "隧道：本机 127.0.0.1:${LOCAL_PORT} → ${TARGET} 的 127.0.0.1:${CONSOLE_PORT}"
say "隧道开好以后，用浏览器打开 http://127.0.0.1:${LOCAL_PORT}/ 。按 Ctrl-C 关掉隧道。"
run ssh -N -o ExitOnForwardFailure=yes -o StrictHostKeyChecking=ask \
	-L "127.0.0.1:${LOCAL_PORT}:127.0.0.1:${CONSOLE_PORT}" -- "$TARGET"
finish
