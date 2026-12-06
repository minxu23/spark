#!/usr/bin/env bash
# 打开管理后台的隧道（第 2 步的管理后台只听主机的 127.0.0.1:8781，不对外开端口）。在开发机上跑。
#
#   cloud/deploy/scripts/gcp/console-tunnel.sh [--apply] [--config <路径>] [--local-port <端口>]
#
# 用 gcloud compute ssh 经 IAP 做端口转发：本机的 127.0.0.1:<本地端口>（默认 8781）→ 主机的 127.0.0.1:8781。
# 只绑本机回环地址，同一网络里的别人连不上。隧道开着时这个命令不退出，按 Ctrl-C 关掉。
# 要求：管理员的身份有 IAP 隧道（roles/iap.tunnelResourceAccessor）和 OS Login 的权限。
# 不改任何云资源。

set -euo pipefail
SCRIPT_NAME="console-tunnel"
HERE="$(cd "$(dirname -- "$0")" && pwd -P)"
# shellcheck source=../common.sh
. "$HERE/../common.sh"
# shellcheck source=gcp.sh
. "$HERE/gcp.sh"

usage() {
	cat <<'EOF'
用法：console-tunnel.sh [--apply] [--config <路径>] [--local-port <端口>]
  --local-port <端口>   本机用哪个端口（默认 8781，1024–65535）
EOF
	usage_common
}

LOCAL_PORT="$CONSOLE_PORT"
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
	*) die "不认识的参数 ${1}（--help 看用法）" ;;
	esac
	shift
done
re='^[0-9]{4,5}$'
if ! [[ $LOCAL_PORT =~ $re ]] || [ "$LOCAL_PORT" -lt 1024 ] || [ "$LOCAL_PORT" -gt 65535 ]; then
	die "本地端口要在 1024–65535 之间"
fi
load_gcp_config
need_gcloud

step "隧道：本机 127.0.0.1:${LOCAL_PORT} → 主机 127.0.0.1:${CONSOLE_PORT}"
say "隧道开好以后，用浏览器打开 http://127.0.0.1:${LOCAL_PORT}/ 。按 Ctrl-C 关掉隧道。"
run gcloud --project="$SPARK_PROJECT" compute ssh "$VM_NAME" --zone="$SPARK_ZONE" --tunnel-through-iap -- \
	-N -o ExitOnForwardFailure=yes -L "127.0.0.1:${LOCAL_PORT}:127.0.0.1:${CONSOLE_PORT}"
finish
