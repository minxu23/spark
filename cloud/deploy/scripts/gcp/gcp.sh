# shellcheck shell=bash
# gcp/ 下的脚本共用的部分（Google Cloud）：cloud-setup.sh、release.sh、rollback.sh、console-tunnel.sh、status.sh。
# 不单独运行。先 source ../common.sh，再 source 本文件。

# 固定的资源名（方案 9.2 节）。不放进配置文件：换名字等于另建一套。
SA_NAME="spark-vm"
IP_NAME="spark-ip"
VM_NAME="spark-server"
NET_TAG="spark-server"
DATA_DISK="spark-data"
SECRET_NAMES="spark-openrouter-key spark-asr-key"
IAP_RANGE="35.235.240.0/20"   # Google IAP 转发 TCP 的来源网段
# 数据盘在 GCE 主机上的设备名（挂盘时 --device-name=spark-data）。host-install.sh 要这个参数。
DATA_DEVICE="/dev/disk/by-id/google-spark-data"
# GCE 的元数据服务器也是 DNS。host-install.sh 用它当 systemd-resolved 的上游。
GCE_DNS="169.254.169.254"

GCP_KEYS="SPARK_PROJECT SPARK_REGION SPARK_ZONE SPARK_DOMAIN SPARK_ALERT_EMAIL"

# 读配置，算出服务账号的邮箱
load_gcp_config() {
	# shellcheck disable=SC2086
	load_config $GCP_KEYS
	SA_EMAIL="${SA_NAME}@${SPARK_PROJECT}.iam.gserviceaccount.com"
	say "项目 ${SPARK_PROJECT}，区域 ${SPARK_REGION}，可用区 ${SPARK_ZONE}，域名 $SPARK_DOMAIN"
}

need_gcloud() {
	[ "$APPLY" = 1 ] || return 0
	command -v gcloud >/dev/null 2>&1 || die "找不到 gcloud。先装 Google Cloud CLI，再 gcloud auth login"
}

# 只读查询 gcloud，结果放进 GQ。只在 --apply 时调用；失败就停（可能是没登录、没权限），
# 不当成「没有这个资源」。
# 警告：不要写成 "$(gq …)"。命令替换里的 exit 只退出子 shell，查询失败会被当成「没有」，接着去建。
# 一律单独一行调用 gq，再读 $GQ。
GQ=""
gq() {
	[ "$APPLY" = 1 ] || die "内部错误：预览时不查询"
	local out errf
	errf="$(mktemp "${TMPDIR:-/tmp}/spark-deploy-err.XXXXXX")"
	if ! out="$(gcloud --project="$SPARK_PROJECT" --verbosity=error "$@" 2>"$errf")"; then
		printf '查询失败：' >&2
		show_cmd gcloud --project="$SPARK_PROJECT" "$@" >&2
		sed -e 's/^/  /' "$errf" >&2
		rm -f -- "$errf"
		exit 1
	fi
	rm -f -- "$errf"
	GQ="$out"
}

# 会改东西的 gcloud 命令
gr() { run gcloud --project="$SPARK_PROJECT" --quiet "$@"; }

# 在主机上跑一条命令（经 IAP 的 SSH）。命令是固定的字符串，只拼进核对过格式的值。
# 用法：host_run <说明> <远端命令>
host_run() {
	run gcloud --project="$SPARK_PROJECT" compute ssh "$VM_NAME" --zone="$SPARK_ZONE" --tunnel-through-iap \
		--command="$2"
}

# 在主机上跑一条只读命令，把输出放进 HOST_OUT。只在 --apply 时调用。
host_query() {
	[ "$APPLY" = 1 ] || die "内部错误：预览时不查询"
	HOST_OUT="$(gcloud --project="$SPARK_PROJECT" compute ssh "$VM_NAME" --zone="$SPARK_ZONE" --tunnel-through-iap \
		--command="$1")" || die "连不上主机，或主机上的命令失败（看上面 gcloud 的输出）"
}
