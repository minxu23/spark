#!/usr/bin/env bash
# 换域名（运维：管理员用临时域名上线，以后换成正式域名）。在开发机上跑。
#
#   cloud/deploy/scripts/gcp/change-domain.sh <新域名> [--keep-old|--drop-old] [--skip-dns-check] [--apply] [--config <路径>]
#
# 默认只预览，列出每一步。加 --apply 才做。每一步先查后做，能重复跑；脚本里没有删除云资源的命令。
#
#   1. 查新域名的 DNS：A 记录要指到部署的固定 IP。没指到就停下，写明要加的 A 记录。
#      --skip-dns-check：只警告，接着做（证书申请会失败，直到 DNS 生效）。
#   2. 经 IAP 先读主机上的 /etc/spark/site.env（以它的主域名和别名为准，不以本机配置为准），再在主机上跑 spark-release set-domain：
#      --keep-old（默认）：新域名成为主域名，主机上现在的主域名留作别名，原有的别名也保留（新旧都能用）。
#      --drop-old：去掉主机上站点设置里的全部旧域名（别名）；主机上的主域名不是新域名就停下。要在确认新域名没问题以后再跑。
#   3. 从本机循环访问 https://<新域名>/api/v1/health，直到回 200（Caddy 要先申请证书），最多等 5 分钟。
#   4. 改本机部署配置里的 SPARK_DOMAIN（原子写，只改这一行）。
#   5. 存活检查换到新域名：先试原地改 host；不行就新建一个带新域名的检查，提示在控制台里换告警策略的条件、删旧的。
#      原地改用的 gcloud 参数未验证：失败了会走新建这条路。
#   6. 提示：确认新域名没问题以后，跑 change-domain.sh <新域名> --drop-old --apply 去掉旧域名。
#
# 每一步失败都停下，写明停在哪一步，怎么接着做：修好原因，再跑同一条命令。
# 测试用的覆盖项：SPARK_CHANGE_DOMAIN_WAIT（第 3 步每次等几秒，默认 10）。

set -euo pipefail
SCRIPT_NAME="change-domain"
HERE="$(cd "$(dirname -- "$0")" && pwd -P)"
# shellcheck source=../common.sh
. "$HERE/../common.sh"
# shellcheck source=gcp.sh
. "$HERE/gcp.sh"

usage() {
	cat <<'EOF'
用法：change-domain.sh <新域名> [--keep-old|--drop-old] [--skip-dns-check] [--apply] [--config <路径>]
  <新域名>          新的对外域名（小写，不带 https:// 和路径）
  --keep-old        默认。新旧域名都能用（旧域名成为别名）
  --drop-old        去掉旧域名（别名）。确认新域名没问题以后再跑
  --skip-dns-check  不核对 DNS（只警告）
EOF
	usage_common
}

NEW=""
MODE="keep"
SKIP_DNS=0
parse_common "$@"
for a in ${REST[@]+"${REST[@]}"}; do
	case "$a" in
	--keep-old) MODE="keep" ;;
	--drop-old) MODE="drop" ;;
	--skip-dns-check) SKIP_DNS=1 ;;
	-*) die "不认识的参数 ${a}（--help 看用法）" ;;
	*)
		[ -z "$NEW" ] || die "只能给一个新域名"
		NEW="$a"
		;;
	esac
done
[ -n "$NEW" ] || die "要给新域名（--help 看用法）"
check_key SPARK_DOMAIN "$NEW"
load_gcp_config
need_gcloud
OLD="$SPARK_DOMAIN"

CUR_STEP="还没开始"
RESUME="$0 $NEW"
[ "$MODE" != drop ] || RESUME="$RESUME --drop-old"
[ "$SKIP_DNS" != 1 ] || RESUME="$RESUME --skip-dns-check"
[ -z "$CONFIG_FILE" ] || RESUME="$RESUME --config $CONFIG_FILE"
RESUME="$RESUME --apply"
on_exit() {
	local rc=$?
	if [ "$rc" -ne 0 ] && [ "$rc" -ne 3 ]; then
		printf '\n停在：%s。\n修好原因后，再跑同一条命令接着做（每一步先查后做，做过的会跳过）：\n  %s\n' "$CUR_STEP" "$RESUME" >&2
	fi
}
trap on_exit EXIT

if [ "$MODE" = drop ]; then
	say "新域名：${NEW}；现在配置里的域名：${OLD}；方式：去掉旧域名"
else
	say "新域名：${NEW}；现在配置里的域名：${OLD}；方式：保留旧域名当别名"
fi

resolve_a() {
	if command -v dig >/dev/null 2>&1; then
		dig +short A "$1" 2>/dev/null || true
	elif command -v host >/dev/null 2>&1; then
		host -t A "$1" 2>/dev/null | awk '/has address/ {print $NF}' || true
	else
		return 1
	fi
}

# ------------------------------------------------------------------ 1. DNS
CUR_STEP="第 1 步（查 DNS）"
step "1. 查 ${NEW} 的 DNS 是否已经指到固定 IP"
if [ "$APPLY" = 1 ]; then
	gq compute addresses describe "$IP_NAME" --region="$SPARK_REGION" --format='value(address)'
	STATIC_IP="$GQ"
	say "固定 IP：$STATIC_IP"
	got=""
	if got="$(resolve_a "$NEW")"; then
		if printf '%s\n' "$got" | grep -Fxq -- "$STATIC_IP"; then
			say "${NEW} 已经解析到 ${STATIC_IP}"
		elif [ "$SKIP_DNS" = 1 ]; then
			warn "${NEW} 现在解析到：$(printf '%s' "$got" | tr '\n' ' ')（不是 ${STATIC_IP}）。给了 --skip-dns-check，接着做：DNS 生效以前 Caddy 申请不到证书"
		else
			die "${NEW} 还没有解析到 ${STATIC_IP}（现在：${got:-没有 A 记录}）。在域名的 DNS 里加一条 A 记录：${NEW} -> ${STATIC_IP}，生效以后再跑。不想核对就加 --skip-dns-check"
		fi
	elif [ "$SKIP_DNS" = 1 ]; then
		warn "本机没有 dig 也没有 host，核对不了 DNS。给了 --skip-dns-check，接着做"
	else
		die "本机没有 dig 也没有 host，核对不了 DNS。自己确认 ${NEW} 的 A 记录是 ${STATIC_IP}，再加 --skip-dns-check 跑"
	fi
else
	printf '将查询：'
	show_cmd gcloud --project="$SPARK_PROJECT" compute addresses describe "$IP_NAME" --region="$SPARK_REGION" --format='value(address)'
	printf '将查询：'
	show_cmd dig +short A "$NEW"
	say "（apply 时：没指到固定 IP 就停下，写明要加的 A 记录；--skip-dns-check 只警告）"
fi

# ------------------------------------------------------------------ 2. 主机上改站点设置
CUR_STEP="第 2 步（在主机上改站点设置）"
step "2. 经 IAP 在主机上改站点设置（spark-release set-domain）"
# 先读主机上的 /etc/spark/site.env：以它的主域名和别名为准，不用本机配置里的域名（两边可能不一样，比如上一趟只做了一半）
HOST_PRIMARY=""
HOST_ALIASES=""
if [ "$APPLY" = 1 ]; then
	host_query "sudo cat /etc/spark/site.env"
	HOST_PRIMARY="$(printf '%s\n' "$HOST_OUT" | sed -n 's/^SPARK_CLOUD_DOMAIN=//p' | tail -n 1)"
	HOST_ALIASES="$(printf '%s\n' "$HOST_OUT" | sed -n 's/^SPARK_CLOUD_DOMAIN_ALIASES=//p' | tail -n 1)"
	[ -n "$HOST_PRIMARY" ] || die "读不到主机上 /etc/spark/site.env 的 SPARK_CLOUD_DOMAIN（还没升到有站点设置的版本？先跑 release.sh --apply 做迁移）"
	check_key SPARK_DOMAIN "$HOST_PRIMARY"
	for x in $HOST_ALIASES; do check_key SPARK_DOMAIN "$x"; done
	say "主机上的站点设置：主域名 ${HOST_PRIMARY}，旧域名 ${HOST_ALIASES:-（无）}"
	[ "$HOST_PRIMARY" = "$OLD" ] || warn "本机配置里的域名（${OLD}）跟主机上的主域名（${HOST_PRIMARY}）不一样。以主机上的为准"
else
	printf '将查询：'
	show_cmd gcloud --project="$SPARK_PROJECT" compute ssh "$VM_NAME" --zone="$SPARK_ZONE" --tunnel-through-iap --command="sudo cat /etc/spark/site.env"
fi
if [ "$MODE" = drop ]; then
	DROP_FLAGS=""
	if [ "$APPLY" = 1 ]; then
		# 去掉旧域名：新域名要已经是主机上的主域名，否则会把还在用的别名去掉、主域名却不是新的
		[ "$HOST_PRIMARY" = "$NEW" ] || die "主机上的主域名是 ${HOST_PRIMARY}，不是 ${NEW}。--drop-old 只在新域名已经成为主域名以后用：先不带 --drop-old 跑一遍（keep 方式）"
		for x in $HOST_ALIASES; do
			DROP_FLAGS="$DROP_FLAGS --drop-alias $x"
		done
		if [ -z "$DROP_FLAGS" ]; then
			say "主机上没有旧域名（别名）要去掉"
		fi
	else
		DROP_FLAGS=" --drop-alias <主机上的每个旧域名>"
	fi
	if [ -n "$DROP_FLAGS" ]; then
		host_run "去掉旧域名" "sudo /opt/spark/bin/spark-release set-domain ${NEW}${DROP_FLAGS} --apply"
	fi
else
	# 保留旧域名：主机上现在的主域名成为别名；主机上原有的别名 set-domain 本来就保留，这里也逐个写出来（不悄悄丢）
	KEEP_FLAG=""
	if [ "$APPLY" = 1 ]; then
		[ "$HOST_PRIMARY" = "$NEW" ] || KEEP_FLAG=" --keep-alias ${HOST_PRIMARY}"
		for x in $HOST_ALIASES; do
			[ "$x" = "$NEW" ] || KEEP_FLAG="${KEEP_FLAG} --keep-alias ${x}"
		done
	else
		KEEP_FLAG=" --keep-alias <主机上现在的主域名> [--keep-alias <主机上原有的每个旧域名>]"
	fi
	host_run "改主域名" "sudo /opt/spark/bin/spark-release set-domain ${NEW}${KEEP_FLAG} --apply"
fi

# ------------------------------------------------------------------ 3. 等 HTTPS
CUR_STEP="第 3 步（等 https://${NEW}/api/v1/health 回 200）"
step "3. 从本机访问 https://${NEW}/api/v1/health，等它回 200（Caddy 先要申请证书，最多等 5 分钟）"
if [ "$APPLY" = 1 ]; then
	wait_s="${SPARK_CHANGE_DOMAIN_WAIT:-10}"
	tries=0
	code=""
	while [ "$tries" -lt 30 ]; do
		code="$(curl -A Spark/1.0 -s -o /dev/null -w '%{http_code}' --max-time 15 "https://${NEW}/api/v1/health" 2>/dev/null || true)"
		if [ "$code" = 200 ]; then
			say "健康检查回 200"
			break
		fi
		tries=$((tries + 1))
		say "第 ${tries}/30 次：回 ${code:-无}。${wait_s} 秒后再试"
		sleep "$wait_s"
	done
	[ "$code" = 200 ] || die "等了 5 分钟，https://${NEW}/api/v1/health 还没回 200。可能：DNS 没生效、证书还没申请到。在主机上看：journalctl -u caddy -n 50（status.sh --apply 也能看）。旧域名没动，还能用"
else
	printf '将执行：'
	show_cmd curl -A Spark/1.0 -s -o /dev/null -w '%{http_code}' --max-time 15 "https://${NEW}/api/v1/health"
	say "（apply 时每 10 秒一次，最多 30 次）"
fi

# ------------------------------------------------------------------ 4. 本机配置
CUR_STEP="第 4 步（改本机配置的 SPARK_DOMAIN）"
step "4. 改本机部署配置里的 SPARK_DOMAIN：${OLD} -> ${NEW}（只改这一行）"
if [ "$OLD" = "$NEW" ]; then
	say "已经是 ${NEW}"
elif [ "$APPLY" = 1 ]; then
	config_set_key SPARK_DOMAIN "$NEW"
	say "已改：${CONFIG_PATH}"
else
	say "将改：${CONFIG_PATH} 里的 SPARK_DOMAIN=${NEW}（同目录写临时文件再换名）"
fi

# ------------------------------------------------------------------ 5. 存活检查
CUR_STEP="第 5 步（存活检查换域名）"
step "5. 存活检查换到 ${NEW}"
UPTIME_NAME="$(rname health)"
NEW_CHECK_NAME="${UPTIME_NAME}-${NEW//./-}"
uptime_flags "$NEW"
if [ "$APPLY" = 1 ]; then
	gq monitoring uptime list-configs --format='value(displayName,name)'
	uptimes="$GQ"
	check_id="$(printf '%s\n' "$uptimes" | awk -F '\t' -v n="$UPTIME_NAME" '$1 == n { print $2; exit }')"
	check_id="${check_id##*/}"
	if printf '%s\n' "$uptimes" | cut -f 1 | grep -Fxq -- "$NEW_CHECK_NAME"; then
		say "已有带新域名的存活检查：${NEW_CHECK_NAME}。旧的 ${UPTIME_NAME} 请在控制台里删掉（脚本不删云资源），告警策略的条件要指到新的"
	elif [ -z "$check_id" ]; then
		say "没有存活检查 ${UPTIME_NAME}（没跑过 cloud-setup.sh --monitoring）：这一步跳过"
	else
		re='^[A-Za-z0-9_./-]+$'
		[[ $check_id =~ $re ]] || die "存活检查 id 的格式不对：$check_id"
		# 原地改 host：gcloud monitoring uptime update 的参数未验证。失败就新建
		if run gcloud --project="$SPARK_PROJECT" --quiet monitoring uptime update "$check_id" --resource-labels="host=${NEW},project_id=${SPARK_PROJECT}"; then
			say "存活检查 ${UPTIME_NAME} 已改成检查 ${NEW}（原地改的参数未验证：在控制台核对一下）"
		else
			warn "原地改存活检查失败（gcloud 的 update 参数未验证）。改为新建一个带新域名的检查：${NEW_CHECK_NAME}"
			gr monitoring uptime create "$NEW_CHECK_NAME" "${UPTIME_FLAGS[@]}"
			warn "到控制台做两件事（脚本不删资源，也不改告警策略）：1）告警策略 $(rname health-failing) 的条件换成新检查 ${NEW_CHECK_NAME}；2）删掉旧检查 ${UPTIME_NAME}"
		fi
	fi
else
	plan gcloud --project="$SPARK_PROJECT" monitoring uptime update "<存活检查 id>" --resource-labels="host=${NEW},project_id=${SPARK_PROJECT}"
	say "（未验证：原地改失败时，改为新建一个带新域名的检查 ${NEW_CHECK_NAME}，并提示在控制台里换告警策略的条件、删旧检查；脚本不删资源）"
	plan gcloud --project="$SPARK_PROJECT" monitoring uptime create "$NEW_CHECK_NAME" "${UPTIME_FLAGS[@]}"
fi

# ------------------------------------------------------------------ 6. 下一步
CUR_STEP="第 6 步（提示）"
step "6. 接下来"
if [ "$MODE" = drop ]; then
	say "旧域名已去掉。只剩 ${NEW}。"
else
	say "新旧域名现在都能用。用一段时间，确认新域名没问题（浏览器、手机端、告警邮件都用新域名）以后，去掉旧域名："
	say "  $0 ${NEW} --drop-old --apply$([ -z "$CONFIG_FILE" ] || printf ' --config %s' "$CONFIG_FILE")"
fi
say "别忘了：客户端（手机、电脑端）里填的服务器地址要换成新域名。mailer.conf 里写过 SPARK_CLOUD_PUBLIC_URL 的，要手工改（没写的会自动跟主域名走）。"
CUR_STEP="完成"
finish
