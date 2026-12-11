#!/usr/bin/env bash
# 看 Spark Cloud 的状态。在开发机上跑。只读：不改任何东西。
#
#   cloud/deploy/scripts/gcp/status.sh [--apply] [--config <路径>]
#
# 跟别的脚本一样，不加 --apply 只打印要跑的查询命令。加了才去查：
#   - 主机的运行状态、固定 IP
#   - 两条密钥有没有可用的版本（只看有没有，不读值）
#   - 主机上：现在和上一个发布、五个服务的状态、数据盘用量、最近的数据库导出
#   - 从这里访问 https://<域名>/api/v1/health

set -euo pipefail
SCRIPT_NAME="status"
HERE="$(cd "$(dirname -- "$0")" && pwd -P)"
# shellcheck source=../common.sh
. "$HERE/../common.sh"
# shellcheck source=gcp.sh
. "$HERE/gcp.sh"

usage() {
	cat <<'EOF'
用法：status.sh [--apply] [--config <路径>]
EOF
	usage_common
}

parse_common "$@"
for a in ${REST[@]+"${REST[@]}"}; do
	die "不认识的参数 ${a}（--help 看用法）"
done
load_gcp_config
need_gcloud

# 只读查询。查不到不停下：记一条警告，接着看下一项。
q_or_plan() {
	local out
	if [ "$APPLY" = 1 ]; then
		if out="$(gcloud --project="$SPARK_PROJECT" --verbosity=error "$@" 2>&1)"; then
			printf '%s\n' "$out"
		else
			warn "查询失败：$(printf '%s' "$out" | head -n 3)"
		fi
	else
		printf '将执行：'
		show_cmd gcloud --project="$SPARK_PROJECT" "$@"
	fi
}

step "主机"
q_or_plan compute instances describe "$VM_NAME" --zone="$SPARK_ZONE" --format='value(status)'
step "固定 IP"
q_or_plan compute addresses describe "$IP_NAME" --region="$SPARK_REGION" --format='value(address)'
step "密钥（只看有没有可用的版本，不读值）"
for s in $SECRET_NAMES; do
	if [ "$APPLY" = 1 ]; then
		gq secrets versions list "$s" --filter='state=ENABLED' --limit=1 --format='value(name)'
		if [ -n "$GQ" ]; then
			say "${s}：有值"
		else
			warn "${s}：没有可用的版本，worker 起不来"
		fi
	else
		q_or_plan secrets versions list "$s" --filter='state=ENABLED' --limit=1 --format='value(name)'
	fi
done

step "主机上的服务"
REMOTE='echo "现在：$(readlink /opt/spark/app 2>/dev/null || echo 无)"; echo "上一个：$(readlink /opt/spark/app.prev 2>/dev/null || echo 无)"; for u in spark-api spark-worker spark-workbench spark-console spark-mailer caddy spark-db-backup.timer; do echo "${u}：$(systemctl is-active "$u" 2>/dev/null || true)"; done; df -h /mnt/spark | tail -n 1; echo "最近的导出：$(sudo -n ls -1t /mnt/spark/db/backup 2>/dev/null | head -n 1)"'
if [ "$APPLY" = 1 ]; then
	host_query "$REMOTE"
	printf '%s\n' "$HOST_OUT"
else
	printf '将执行：'
	show_cmd gcloud --project="$SPARK_PROJECT" compute ssh "$VM_NAME" --zone="$SPARK_ZONE" --tunnel-through-iap \
		--command="$REMOTE"
fi

step "从这里访问健康检查"
if [ "$APPLY" = 1 ]; then
	if curl -fsS --max-time 15 "https://${SPARK_DOMAIN}/api/v1/health"; then
		printf '\n'
	else
		warn "https://${SPARK_DOMAIN}/api/v1/health 访问失败"
	fi
else
	printf '将执行：'
	show_cmd curl -fsS --max-time 15 "https://${SPARK_DOMAIN}/api/v1/health"
fi
finish
