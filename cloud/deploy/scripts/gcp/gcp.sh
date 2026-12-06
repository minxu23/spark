# shellcheck shell=bash
# gcp/ 下的脚本共用的部分（Google Cloud）：cloud-setup.sh、release.sh、rollback.sh、console-tunnel.sh、status.sh。
# 不单独运行。先 source ../common.sh，再 source 本文件。

# 资源名：<部署名>-<后缀>。部署名是配置里的 SPARK_NAME（可选，默认 spark），一个项目里放多套部署时每套一个名字。
# SPARK_NAME=spark 时推出来的名字跟以前写死的逐字一样（现有部署不受影响；tests 逐个对照）。
# 一套部署建好以后不要改它的 SPARK_NAME：改名字等于另建一套。
# 向导（first-deploy.sh）和主机上的 fetch-secrets 按同一条规则拼名字（<部署名>-<后缀>），tests 核对三处一致。
# 后缀只在这里写；别的脚本用 rname <后缀> 拼，或用下面推出来的变量。
SA_SUFFIX="vm"
IP_SUFFIX="ip"
VM_SUFFIX="server"
TAG_SUFFIX="server"
DISK_SUFFIX="data"
OPENROUTER_SUFFIX="openrouter-key"       # Secret Manager 里的密钥。first-deploy.sh 向导从这里读（gcp_const）
ASR_SUFFIX="asr-key"
SECRET_SUFFIXES="$OPENROUTER_SUFFIX $ASR_SUFFIX"
SMTP_SUFFIX="smtp-password"              # 发信进程的 SMTP 密码（cloud-setup.sh 第 7b 步建；不在 SECRET_SUFFIXES 里：要发信才放）
# 数据盘挂到主机时的 device-name：固定写 data，不跟部署名走（一台主机只有一套部署）。
# 这样主机侧的 /dev/disk/by-id/google-spark-data 不变，host-install.sh 的 --data-device 也不变。
DATA_DEVICE_NAME="spark-data"
IAP_RANGE="35.235.240.0/20"   # Google IAP 转发 TCP 的来源网段
DATA_DEVICE="/dev/disk/by-id/google-${DATA_DEVICE_NAME}"
# GCE 的元数据服务器也是 DNS。host-install.sh 用它当 systemd-resolved 的上游。
GCE_DNS="169.254.169.254"

# 部署名的长度上限：服务账号 id 最长 30 个字符（6–30），名字是 <部署名>-vm，所以部署名最长 27 个字符；
# 最短 3 个（服务账号 id 至少 6）。别的资源名更短或上限更宽（最长的是快照 <部署名>-data-before-<12 位>，上限 63，部署名可到 38）。
# 规则：小写字母开头，只有小写字母、数字、连字符，不以连字符结尾。common.sh 的 check_key 用同一条。
DEPLOY_NAME_RE='^[a-z][a-z0-9-]{1,25}[a-z0-9]$'

# 资源名 = <部署名>-<后缀>
rname() { printf '%s-%s' "${SPARK_NAME:-spark}" "$1"; }

# 按 SPARK_NAME 推出全部资源名。load_gcp_config 在读完配置后调用；这个文件被 source 时也先按默认的 spark 推一遍。
gcp_names() {
	SA_NAME="$(rname "$SA_SUFFIX")"
	IP_NAME="$(rname "$IP_SUFFIX")"
	VM_NAME="$(rname "$VM_SUFFIX")"
	NET_TAG="$(rname "$TAG_SUFFIX")"
	DATA_DISK="$(rname "$DISK_SUFFIX")"
	OPENROUTER_SECRET="$(rname "$OPENROUTER_SUFFIX")"
	ASR_SECRET="$(rname "$ASR_SUFFIX")"
	SECRET_NAMES="$OPENROUTER_SECRET $ASR_SECRET"
	SMTP_SECRET="$(rname "$SMTP_SUFFIX")"
}
SPARK_NAME="${SPARK_NAME:-spark}"
gcp_names

GCP_KEYS="SPARK_PROJECT SPARK_REGION SPARK_ZONE SPARK_DOMAIN SPARK_ALERT_EMAIL SPARK_NAME"

# 读配置，算出服务账号的邮箱
load_gcp_config() {
	# shellcheck disable=SC2086
	load_config $GCP_KEYS
	gcp_names
	SA_EMAIL="${SA_NAME}@${SPARK_PROJECT}.iam.gserviceaccount.com"
	say "项目 ${SPARK_PROJECT}，区域 ${SPARK_REGION}，可用区 ${SPARK_ZONE}，域名 ${SPARK_DOMAIN}，部署名 ${SPARK_NAME}"
}

need_gcloud() {
	[ "$APPLY" = 1 ] || return 0
	command -v gcloud >/dev/null 2>&1 || die "找不到 gcloud。先装 Google Cloud CLI，再 gcloud auth login"
}

# 只读查询 gcloud，结果放进 GQ。只在 --apply 时调用；失败就停（可能是没登录、没权限），
# 不当成「没有这个资源」。
# 警告：不要写成 "$(gq …)"。命令替换里的 exit 只退出子 shell，查询失败会被当成「没有」，接着去建。
# 一律单独一行调用 gq，再读 ${GQ}。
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

# 存活检查的参数（cloud-setup.sh 建、change-domain.sh 换域名时新建用）。用法：uptime_flags <域名>，结果放进数组 UPTIME_FLAGS
uptime_flags() {
	UPTIME_FLAGS=(--resource-type=uptime-url --resource-labels="host=${1},project_id=${SPARK_PROJECT}"
		--protocol=https --port=443 --path=/api/v1/health --validate-ssl=true
		--period=1 --timeout=10 --status-codes=200
		--matcher-type=contains-string --matcher-content='"ok"')
}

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

# 主机首次安装的命令（不含 --apply）。release.sh 第 4 步打印它，first-deploy.sh 向导用它在主机上跑。
# 只有这里拼这条命令。Python 源码包的 SHA-256 不给就写占位符 <SHA-256>。
# 用法：host_install_cmd <域名> <部署名> [<SHA-256>]
host_install_cmd() {
	printf 'sudo bash ~/spark-deploy/host-install.sh --domain %s --deploy-name %s --data-device %s --upstream-dns %s --python-sha256 %s\n' \
		"$1" "$2" "$DATA_DEVICE" "$GCE_DNS" "${3:-<SHA-256>}"
}
