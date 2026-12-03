#!/usr/bin/env bash
# 建 Spark Cloud 的云资源（云端第 1 步方案 9.2 节第 5–11、23、26 步）。在开发机上跑。
#
#   cloud/deploy/scripts/gcp/cloud-setup.sh [--apply] [--config <路径>] [--monitoring]
#
# 做的事（每一项都先查，已有就跳过；不改已有的资源，不删任何东西）：
#   1. 开 API：Compute、Secret Manager、Monitoring、Logging、IAP、OS Login
#   2. 服务账号 spark-vm，只给写日志、写监控指标
#   3. 固定外网 IP spark-ip
#   4. 防火墙：443 对任意来源；22 只对 IAP 网段；其余入站一律拒（优先级 2000，压过默认网络的
#      default-allow-* 规则，所以不用删它们）。都只作用于带 spark-server 标签的主机
#   5. 数据盘 spark-data（50 GB pd-balanced）
#   6. 主机 spark-server（机型、显卡从配置读，默认 e2-standard-2、没有显卡；Debian 13，OS Login，Shielded VM，删除保护，挂数据盘，
#      数据盘 auto-delete=no：删主机不会带走数据盘）
#   7. Secret Manager 两条空密钥，只给 spark-vm 读。钥匙的值由管理员本人放（脚本打印命令）
#   8. 快照计划：数据盘每天、系统盘每周，存储位置 eu（多地区）
#   9. 加 --monitoring 时：存活检查、告警邮件通道、告警策略。服务上线以后再加，免得一建好就告警
#
# 已有的同名资源设置不一样时，脚本只报警告，不改它（退出码 3）。

set -euo pipefail
SCRIPT_NAME="cloud-setup"
HERE="$(cd "$(dirname -- "$0")" && pwd -P)"
# shellcheck source=../common.sh
. "$HERE/../common.sh"
# shellcheck source=gcp.sh
. "$HERE/gcp.sh"

usage() {
	cat <<'EOF'
用法：cloud-setup.sh [--apply] [--config <路径>] [--monitoring]
  --monitoring      另建存活检查和告警（服务上线、域名能访问以后再加）
EOF
	usage_common
}

WITH_MONITORING=0
parse_common "$@"
for a in ${REST[@]+"${REST[@]}"}; do
	case "$a" in
	--monitoring) WITH_MONITORING=1 ;;
	*) die "不认识的参数 ${a}（--help 看用法）" ;;
	esac
done
load_gcp_config
need_gcloud

REGION="$SPARK_REGION"
ZONE="$SPARK_ZONE"

# ------------------------------------------------------------------ 1. API
step "1. 开 API"
APIS="compute.googleapis.com secretmanager.googleapis.com monitoring.googleapis.com logging.googleapis.com iap.googleapis.com oslogin.googleapis.com"
if [ "$APPLY" = 1 ]; then
	gq services list --enabled --format='value(config.name)'
	enabled="$GQ"
	missing=()
	for api in $APIS; do
		if has_line "$enabled" "$api"; then say "已开：$api"; else missing+=("$api"); fi
	done
	if [ "${#missing[@]}" -gt 0 ]; then
		gr services enable "${missing[@]}"
	fi
else
	# shellcheck disable=SC2086
	plan gcloud --project="$SPARK_PROJECT" services enable $APIS
fi

# ------------------------------------------------------------------ 2. 服务账号
step "2. 服务账号 ${SA_NAME}（只写日志、写监控指标）"
if [ "$APPLY" = 1 ]; then
	gq iam service-accounts list --format='value(email)'
	if has_line "$GQ" "$SA_EMAIL"; then
		say "已有：$SA_EMAIL"
	else
		gr iam service-accounts create "$SA_NAME" --display-name="Spark Server VM"
	fi
	gq projects get-iam-policy "$SPARK_PROJECT" --flatten='bindings[].members' \
		--format='value(bindings.role,bindings.members)'
	policy="$GQ"
else
	plan gcloud --project="$SPARK_PROJECT" iam service-accounts create "$SA_NAME" --display-name="Spark Server VM"
fi
for role in roles/logging.logWriter roles/monitoring.metricWriter; do
	if [ "$APPLY" = 1 ]; then
		if has_line "$policy" "$(printf '%s\tserviceAccount:%s' "$role" "$SA_EMAIL")"; then
			say "已授权：$role"
			continue
		fi
		gr projects add-iam-policy-binding "$SPARK_PROJECT" --member="serviceAccount:${SA_EMAIL}" \
			--role="$role" --condition=None >/dev/null
	else
		plan gcloud --project="$SPARK_PROJECT" projects add-iam-policy-binding "$SPARK_PROJECT" \
			--member="serviceAccount:${SA_EMAIL}" --role="$role" --condition=None
	fi
done

# ------------------------------------------------------------------ 3. 固定 IP
step "3. 固定外网 IP $IP_NAME"
if [ "$APPLY" = 1 ]; then
	gq compute addresses list --filter="region:${REGION}" --format='value(name)'
	if has_line "$GQ" "$IP_NAME"; then
		say "已有：$IP_NAME"
	else
		gr compute addresses create "$IP_NAME" --region="$REGION"
	fi
	gq compute addresses describe "$IP_NAME" --region="$REGION" --format='value(address)'
	STATIC_IP="$GQ"
	say "固定 IP：$STATIC_IP"
else
	plan gcloud --project="$SPARK_PROJECT" compute addresses create "$IP_NAME" --region="$REGION"
	STATIC_IP="<apply 后显示>"
fi

# ------------------------------------------------------------------ 4. 防火墙
step "4. 防火墙（对公网只开 443；22 只对 IAP；其余入站拒）"
# 名字|方向|优先级|动作|规则|来源。都加 --target-tags=spark-server、--network=default。
FW_RULES="spark-allow-https|1000|allow|tcp:443|0.0.0.0/0
spark-allow-iap-ssh|1000|allow|tcp:22|${IAP_RANGE}
spark-deny-other-ingress|2000|deny|all|0.0.0.0/0"
if [ "$APPLY" = 1 ]; then
	gq compute firewall-rules list --format='value(name)'
	fw_names="$GQ"
fi
while IFS='|' read -r name prio action rules src; do
	[ -n "$name" ] || continue
	if [ "$action" = allow ]; then
		flags=(--action=ALLOW --rules="$rules")
		want="INGRESS;${prio};${src};${rules};;${NET_TAG}"
	else
		flags=(--action=DENY --rules="$rules")
		want="INGRESS;${prio};${src};;${rules};${NET_TAG}"
	fi
	if [ "$APPLY" = 1 ] && has_line "$fw_names" "$name"; then
		gq compute firewall-rules describe "$name" \
			--format='value[separator=";"](direction,priority,sourceRanges.list(),allowed[].map().firewall_rule().list(),denied[].map().firewall_rule().list(),targetTags.list())'
		got="$GQ"
		if [ "$got" = "$want" ]; then
			say "已有：$name"
		else
			warn "防火墙规则 $name 已有，但设置跟脚本不同（脚本不改它）。现在：${got}；应该：$want"
		fi
		continue
	fi
	if [ "$APPLY" = 1 ]; then
		gr compute firewall-rules create "$name" --network=default --direction=INGRESS --priority="$prio" \
			"${flags[@]}" --source-ranges="$src" --target-tags="$NET_TAG"
	else
		plan gcloud --project="$SPARK_PROJECT" compute firewall-rules create "$name" --network=default \
			--direction=INGRESS --priority="$prio" "${flags[@]}" --source-ranges="$src" --target-tags="$NET_TAG"
	fi
done <<EOF
$FW_RULES
EOF
if [ "$APPLY" = 1 ]; then
	for d in default-allow-ssh default-allow-rdp default-allow-icmp default-allow-internal; do
		if has_line "$fw_names" "$d"; then
			say "提示：默认规则 $d 还在。主机带 spark-server 标签时，spark-deny-other-ingress 优先级更高，"
			say "      它对主机不起作用（第 6 步核对标签）。想删就在控制台里删（脚本不删云资源）。"
		fi
	done
fi

# ------------------------------------------------------------------ 5. 数据盘
step "5. 数据盘 ${DATA_DISK}（50 GB pd-balanced）"
disk_names=""
if [ "$APPLY" = 1 ]; then
	gq compute disks list --zones="$ZONE" --format='value(name)'
	disk_names="$GQ"
fi
if [ "$APPLY" = 1 ] && has_line "$disk_names" "$DATA_DISK"; then
	say "已有：$DATA_DISK"
elif [ "$APPLY" = 1 ]; then
	gr compute disks create "$DATA_DISK" --zone="$ZONE" --size=50GB --type=pd-balanced
else
	plan gcloud --project="$SPARK_PROJECT" compute disks create "$DATA_DISK" --zone="$ZONE" --size=50GB --type=pd-balanced
fi

# ------------------------------------------------------------------ 6. 主机
step "6. 主机 ${VM_NAME}（机型 ${SPARK_MACHINE_TYPE}${SPARK_ACCELERATOR:+，显卡 ${SPARK_ACCELERATOR} x ${SPARK_ACCELERATOR_COUNT}}）"
VM_FLAGS=(--zone="$ZONE" --machine-type="$SPARK_MACHINE_TYPE"
	--image-family=debian-13 --image-project=debian-cloud
	--boot-disk-size=20GB --boot-disk-type=pd-balanced
	--address="$IP_NAME"
	--service-account="$SA_EMAIL" --scopes=cloud-platform
	--tags="$NET_TAG"
	--shielded-secure-boot --shielded-vtpm --shielded-integrity-monitoring
	--metadata=enable-oslogin=TRUE,block-project-ssh-keys=TRUE
	--deletion-protection
	--disk="name=${DATA_DISK},device-name=${DATA_DISK},mode=rw,boot=no,auto-delete=no")
if [ -n "$SPARK_ACCELERATOR" ]; then
	# 带显卡的主机不能在线迁移：维护时要停机
	VM_FLAGS+=(--accelerator="type=${SPARK_ACCELERATOR},count=${SPARK_ACCELERATOR_COUNT}" --maintenance-policy=TERMINATE)
fi
vm_names=""
if [ "$APPLY" = 1 ]; then
	gq compute instances list --zones="$ZONE" --format='value(name)'
	vm_names="$GQ"
fi
if [ "$APPLY" = 1 ] && has_line "$vm_names" "$VM_NAME"; then
	say "已有：$VM_NAME"
	# 已有的主机：核对防火墙要的标签和服务账号。不一样只报警告，不改主机
	gq compute instances describe "$VM_NAME" --zone="$ZONE" --format='value(tags.items)'
	if printf '%s\n' "$GQ" | tr ';,' '\n\n' | grep -Fxq -- "$NET_TAG"; then
		say "标签 $NET_TAG 在"
	else
		warn "主机 $VM_NAME 没有标签 ${NET_TAG}：三条 spark-* 防火墙规则对它都不起作用，默认网络的 default-allow-* 规则（含 22、3389 对公网）反而起作用。脚本不改主机，请人工加标签"
	fi
	gq compute instances describe "$VM_NAME" --zone="$ZONE" --format='value(serviceAccounts[].email)'
	if [ "$GQ" != "$SA_EMAIL" ]; then
		warn "主机 $VM_NAME 的服务账号是「${GQ}」，应该只有 ${SA_EMAIL}。脚本不改主机，请人工核对"
	fi
	gq compute instances describe "$VM_NAME" --zone="$ZONE" --format='value(disks[].deviceName)'
	devices="$GQ"
	if printf '%s\n' "$devices" | tr ';' '\n' | grep -Fxq -- "$DATA_DISK"; then
		say "数据盘已挂上"
	else
		gr compute instances attach-disk "$VM_NAME" --zone="$ZONE" --disk="$DATA_DISK" --device-name="$DATA_DISK"
	fi
elif [ "$APPLY" = 1 ]; then
	gr compute instances create "$VM_NAME" "${VM_FLAGS[@]}"
else
	plan gcloud --project="$SPARK_PROJECT" compute instances create "$VM_NAME" "${VM_FLAGS[@]}"
fi

# ------------------------------------------------------------------ 7. 密钥
step "7. Secret Manager：两条空密钥，只给 $SA_NAME 读"
NEED_VALUES=""
if [ "$APPLY" = 1 ]; then
	gq secrets list --format='value(name.basename())'
	secret_names="$GQ"
fi
for s in $SECRET_NAMES; do
	if [ "$APPLY" = 1 ]; then
		if has_line "$secret_names" "$s"; then
			say "已有：$s"
		else
			gr secrets create "$s" --replication-policy=user-managed --locations="$REGION"
		fi
		gq secrets get-iam-policy "$s" --flatten='bindings[].members' --format='value(bindings.role,bindings.members)'
		sp="$GQ"
		if has_line "$sp" "$(printf 'roles/secretmanager.secretAccessor\tserviceAccount:%s' "$SA_EMAIL")"; then
			say "已授权读取：$s"
		else
			gr secrets add-iam-policy-binding "$s" --member="serviceAccount:${SA_EMAIL}" \
				--role=roles/secretmanager.secretAccessor --condition=None >/dev/null
		fi
		# 只看有没有可用的版本，不读值
		gq secrets versions list "$s" --filter='state=ENABLED' --limit=1 --format='value(name)'
		if [ -z "$GQ" ]; then
			NEED_VALUES="$NEED_VALUES $s"
		fi
	else
		plan gcloud --project="$SPARK_PROJECT" secrets create "$s" --replication-policy=user-managed --locations="$REGION"
		plan gcloud --project="$SPARK_PROJECT" secrets add-iam-policy-binding "$s" \
			--member="serviceAccount:${SA_EMAIL}" --role=roles/secretmanager.secretAccessor --condition=None
		NEED_VALUES="$SECRET_NAMES"
	fi
done

# ------------------------------------------------------------------ 8. 快照计划
step "8. 快照计划（存储位置 eu）"
SCHEDULES="spark-data-daily|${DATA_DISK}|--daily-schedule|03:00|14
spark-boot-weekly|${VM_NAME}|--weekly-schedule=sunday|04:00|28"
if [ "$APPLY" = 1 ]; then
	gq compute resource-policies list --filter="region:${REGION}" --format='value(name)'
	rp_names="$GQ"
fi
while IFS='|' read -r pol disk sched start days; do
	[ -n "$pol" ] || continue
	if [ "$APPLY" = 1 ] && has_line "$rp_names" "$pol"; then
		say "已有：$pol"
	elif [ "$APPLY" = 1 ]; then
		gr compute resource-policies create snapshot-schedule "$pol" --region="$REGION" "$sched" \
			--start-time="$start" --max-retention-days="$days" --on-source-disk-delete=keep-auto-snapshots \
			--storage-location=eu
	else
		plan gcloud --project="$SPARK_PROJECT" compute resource-policies create snapshot-schedule "$pol" \
			--region="$REGION" "$sched" --start-time="$start" --max-retention-days="$days" \
			--on-source-disk-delete=keep-auto-snapshots --storage-location=eu
	fi
	if [ "$APPLY" = 1 ]; then
		gq compute disks describe "$disk" --zone="$ZONE" --format='value(resourcePolicies)'
		attached="$GQ"
		if printf '%s\n' "$attached" | tr ';' '\n' | grep -Eq "(^|/)${pol}\$"; then
			say "已挂到 ${disk}：$pol"
		else
			gr compute disks add-resource-policies "$disk" --zone="$ZONE" --resource-policies="$pol"
		fi
	else
		plan gcloud --project="$SPARK_PROJECT" compute disks add-resource-policies "$disk" --zone="$ZONE" \
			--resource-policies="$pol"
	fi
done <<EOF
$SCHEDULES
EOF

# ------------------------------------------------------------------ 9. 监控
UPTIME_NAME="spark-health"
CHANNEL_NAME="spark-alert-email"
POLICY_NAME="spark-health-failing"
if [ "$WITH_MONITORING" = 1 ]; then
	step "9. 存活检查和告警（https://${SPARK_DOMAIN}/api/v1/health，每分钟一次）"
	UPTIME_FLAGS=(--resource-type=uptime-url --resource-labels="host=${SPARK_DOMAIN},project_id=${SPARK_PROJECT}"
		--protocol=https --port=443 --path=/api/v1/health --validate-ssl=true
		--period=1 --timeout=10 --status-codes=200
		--matcher-type=contains-string --matcher-content='"ok"')
	CHANNEL_FLAGS=(--display-name="$CHANNEL_NAME" --type=email --channel-labels="email_address=${SPARK_ALERT_EMAIL}")
	if [ "$APPLY" = 1 ]; then
		gq monitoring uptime list-configs --format='value(displayName,name)'
		uptimes="$GQ"
		if printf '%s\n' "$uptimes" | cut -f 1 | grep -Fxq -- "$UPTIME_NAME"; then
			say "已有存活检查：$UPTIME_NAME"
		else
			gr monitoring uptime create "$UPTIME_NAME" "${UPTIME_FLAGS[@]}"
			gq monitoring uptime list-configs --format='value(displayName,name)'
			uptimes="$GQ"
		fi
		check_id="$(printf '%s\n' "$uptimes" | awk -F '\t' -v n="$UPTIME_NAME" '$1 == n { print $2; exit }')"
		check_id="${check_id##*/}"
		[ -n "$check_id" ] || die "找不到存活检查 $UPTIME_NAME 的 id"

		gq beta monitoring channels list --format='value(displayName,name)'
		channels="$GQ"
		if printf '%s\n' "$channels" | cut -f 1 | grep -Fxq -- "$CHANNEL_NAME"; then
			say "已有告警通道：$CHANNEL_NAME"
		else
			gr beta monitoring channels create "${CHANNEL_FLAGS[@]}"
			gq beta monitoring channels list --format='value(displayName,name)'
			channels="$GQ"
		fi
		channel="$(printf '%s\n' "$channels" | awk -F '\t' -v n="$CHANNEL_NAME" '$1 == n { print $2; exit }')"
		[ -n "$channel" ] || die "找不到告警通道 $CHANNEL_NAME"
	else
		plan gcloud --project="$SPARK_PROJECT" monitoring uptime create "$UPTIME_NAME" "${UPTIME_FLAGS[@]}"
		plan gcloud --project="$SPARK_PROJECT" beta monitoring channels create "${CHANNEL_FLAGS[@]}"
		check_id="<检查id>"
		channel="<通道名>"
	fi

	if [ "$APPLY" = 1 ]; then
		re='^[A-Za-z0-9_./-]+$'
		[[ $check_id =~ $re ]] || die "存活检查 id 的格式不对：$check_id"
		[[ $channel =~ $re ]] || die "告警通道名的格式不对：$channel"
	fi
	policy_json() {
		cat <<JSON
{
  "displayName": "${POLICY_NAME}",
  "combiner": "OR",
  "conditions": [{
    "displayName": "health 连续 3 分钟失败",
    "conditionThreshold": {
      "filter": "metric.type=\"monitoring.googleapis.com/uptime_check/check_passed\" AND resource.type=\"uptime_url\" AND metric.label.check_id=\"${check_id}\"",
      "comparison": "COMPARISON_GT",
      "thresholdValue": 1,
      "duration": "180s",
      "aggregations": [{
        "alignmentPeriod": "60s",
        "perSeriesAligner": "ALIGN_NEXT_OLDER",
        "crossSeriesReducer": "REDUCE_COUNT_FALSE",
        "groupByFields": ["resource.label.*"]
      }],
      "trigger": {"count": 1}
    }
  }],
  "notificationChannels": ["${channel}"]
}
JSON
	}
	policy_names=""
	if [ "$APPLY" = 1 ]; then
		gq alpha monitoring policies list --format='value(displayName)'
		policy_names="$GQ"
	fi
	if [ "$APPLY" = 1 ] && has_line "$policy_names" "$POLICY_NAME"; then
		say "已有告警策略：$POLICY_NAME"
	elif [ "$APPLY" = 1 ]; then
		policy_file="$(mktemp "${TMPDIR:-/tmp}/spark-alert-policy.XXXXXX")"
		trap 'rm -f -- "$policy_file"' EXIT
		policy_json >"$policy_file"
		gr alpha monitoring policies create --policy-from-file="$policy_file"
	else
		say "告警策略（apply 时写进临时文件，用完删掉）："
		policy_json
		plan gcloud --project="$SPARK_PROJECT" alpha monitoring policies create --policy-from-file="<临时文件>"
	fi
	say "收件邮箱会收到 Google 的验证邮件：管理员本人点确认，告警才会发。"
else
	step "9. 存活检查和告警：这次不建。服务上线、https://${SPARK_DOMAIN}/api/v1/health 能访问以后，加 --monitoring 再跑"
fi

# ------------------------------------------------------------------ 收尾
step "接下来"
say "1. 在域名的 DNS 里加 A 记录：${SPARK_DOMAIN} -> ${STATIC_IP}"
if [ -n "${NEED_VALUES// /}" ]; then
	say "2. 管理员本人放钥匙的值。下面每条是完整的一行，在你自己的终端里整行粘贴（zsh 里也行：它用 bash 跑）。"
	say "   钥匙在提示后输入：不回显、不进命令历史、不出现在命令行参数里；空值会被拒绝。"
	say "   不要把钥匙贴进聊天、文件或仓库，也不要直接粘到命令行上。"
	for s in $NEED_VALUES; do
		say ""
		say "   bash -c 'read -rs -p \"${s} 的值：\" K; echo; [ -n \"\$K\" ] || { echo 空值，没放 >&2; exit 1; }; printf %s \"\$K\" | gcloud --project=${SPARK_PROJECT} secrets versions add ${s} --data-file=-'"
	done
	say ""
	say "   钥匙里只能有字母、数字和 . _ ~ + / = -（fetch-secrets 会拒别的字符）。两条都要有值，worker 才起得来。"
	say "   另一种做法：不用 Secret Manager，把钥匙写进主机上的 /etc/spark/keys.env（见 README「钥匙的两种来源」）。"
else
	say "2. 两条密钥都已有值。"
fi
say "3. 打包上传第一个发布：cloud/deploy/scripts/gcp/release.sh --apply <提交>（见 README）"
finish
