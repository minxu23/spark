#!/usr/bin/env bash
# 把主机切回上一个发布（或指定的发布）（云端第 1 步方案 9.3 节）。在开发机上跑。
#
#   cloud/deploy/scripts/gcp/rollback.sh [--apply] [--config <路径>] [<提交号前12位>]
#
# 不给发布：切回 /opt/spark/app.prev 指的那个。给了：切到 /opt/spark/releases/<它>（要已经装过）。
# 旧发布的目录和虚拟环境都还在主机上，所以回滚不联网、不重装依赖。
#
# 主机上的 spark-release 会核对数据库迁移：目标发布比现在的少了迁移文件（库已经被新代码迁移过）
# 就拒绝切换。那种情况要连数据一起退：从快照恢复数据盘，步骤见 README「回滚（动过数据库）」。
# 这个脚本不做那件事：它要卸盘、换盘，不写进脚本。

set -euo pipefail
SCRIPT_NAME="rollback"
HERE="$(cd "$(dirname -- "$0")" && pwd -P)"
# shellcheck source=../common.sh
. "$HERE/../common.sh"
# shellcheck source=gcp.sh
. "$HERE/gcp.sh"

usage() {
	cat <<'EOF'
用法：rollback.sh [--apply] [--config <路径>] [<提交号前12位>]
  不给发布就切回上一个（主机上 /opt/spark/app.prev）
EOF
	usage_common
}

TARGET=""
parse_common "$@"
for a in ${REST[@]+"${REST[@]}"}; do
	case "$a" in
	-*) die "不认识的参数 ${a}（--help 看用法）" ;;
	*)
		[ -z "$TARGET" ] || die "只能给一个发布"
		TARGET="$a"
		;;
	esac
done
if [ -n "$TARGET" ]; then
	re='^[0-9a-f]{12}$'
	[[ $TARGET =~ $re ]] || die "发布要写成提交号的前 12 位（小写十六进制）"
fi
load_gcp_config
need_gcloud

step "切换"
if [ -n "$TARGET" ]; then
	host_run "切换" "sudo /opt/spark/bin/spark-release switch ${TARGET} --apply"
else
	host_run "切回上一个" "sudo /opt/spark/bin/spark-release switch --previous --apply"
fi
finish
