#!/usr/bin/env bash
# 把 origin/main 的最新提交上线到主机。在开发机上跑。release.sh 的薄包装：先核对，再交给 release.sh。
#
#   cloud/deploy/scripts/gcp/update.sh [--apply] [--config <路径>] [--no-switch] [<提交>]
#
# 不给 <提交> 就用 origin/main 的最新提交。
# 核对（任何一条不过就停下，什么都不上传）：
#   1. git fetch origin main 成功。
#   2. <提交> 已经在 origin/main 里（没推上去的提交不上线）。
# 然后：
#   - 不加 --apply：预览。打印 release.sh 的预览。
#   - 加 --apply：先跑 status.sh（只读，看主机现在跑的发布和服务状态），再跑 release.sh --apply。
#
# 脚本检查不了、要上线的人自己做（本脚本只提醒）：
#   - 切换前确认没有任务在跑：管理后台的活动页（隧道：console-tunnel.sh）里「在跑的任务」是 0。
#     切换会停 worker，当前这一条做完才退，最长 10 分钟。
#   - v0.5 起有私有工作台单元 spark-workbench.service 和系统组 spark-wb：由主机上的 spark-release 建，
#     不用手工建。钥匙文件 /etc/spark/report.key 不存在时工作台不启用，不算失败。
#
# 不删除任何东西，不改 git 的分支和工作区。

set -euo pipefail
SCRIPT_NAME="update"
HERE="$(cd "$(dirname -- "$0")" && pwd -P)"
# shellcheck source=../common.sh
. "$HERE/../common.sh"
# shellcheck source=gcp.sh
. "$HERE/gcp.sh"

usage() {
	cat <<'EOF'
用法：update.sh [--apply] [--config <路径>] [--no-switch] [<提交>]
  <提交>         要上线的提交（默认 origin/main 的最新提交）
  --no-switch    只上传并装好，不切换
EOF
	usage_common
}

NO_SWITCH=0
REV=""
parse_common "$@"
for a in ${REST[@]+"${REST[@]}"}; do
	case "$a" in
	--no-switch) NO_SWITCH=1 ;;
	-*) die "不认识的参数 ${a}（--help 看用法）" ;;
	*)
		[ -z "$REV" ] || die "只能给一个提交"
		REV="$a"
		;;
	esac
done

command -v git >/dev/null 2>&1 || die "没有 git"
ROOT="$(git -C "$HERE" rev-parse --show-toplevel)" || die "不在 git 仓库里"

step "取 origin 的最新状态"
git -C "$ROOT" fetch -q origin main || die "git fetch origin main 失败（网络或 origin 的设置）"

[ -n "$REV" ] || REV="origin/main"
SHA="$(git -C "$ROOT" rev-parse --verify -q "${REV}^{commit}")" || die "找不到提交 ${REV}"
git -C "$ROOT" merge-base --is-ancestor "$SHA" origin/main ||
	die "提交 ${SHA:0:12} 不在 origin/main 里：先合并并推送，再上线"
say "要上线的提交：${SHA:0:12}（$(git -C "$ROOT" log -1 --format=%s "$SHA")）"

COMMON_ARGS=()
[ -z "$CONFIG_FILE" ] || COMMON_ARGS+=(--config "$CONFIG_FILE")
RELEASE_ARGS=()
[ "$NO_SWITCH" = 0 ] || RELEASE_ARGS+=(--no-switch)

if [ "$APPLY" = 1 ]; then
	step "主机现在的状态（只读）"
	"$HERE/status.sh" --apply ${COMMON_ARGS[@]+"${COMMON_ARGS[@]}"}
	step "上线"
	say "提醒：切换会停 worker。先确认没有任务在跑（见本脚本开头的说明）。"
	exec "$HERE/release.sh" --apply ${COMMON_ARGS[@]+"${COMMON_ARGS[@]}"} ${RELEASE_ARGS[@]+"${RELEASE_ARGS[@]}"} "$SHA"
else
	step "预览"
	"$HERE/release.sh" ${COMMON_ARGS[@]+"${COMMON_ARGS[@]}"} ${RELEASE_ARGS[@]+"${RELEASE_ARGS[@]}"} "$SHA"
	say ""
	say "以上只是预览。真上线：加 --apply 再跑一遍。"
fi
