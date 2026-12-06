# shellcheck shell=bash
# 开发机上的部署脚本共用的部分（跟云厂商无关）。不单独运行，由 ssh-tunnel.sh 和 gcp/ 下的脚本 source。
# 跟 Google Cloud 有关的部分在 gcp/gcp.sh。
#
# 规矩（每个脚本都一样）：
# - 默认只预览：打印将要执行的命令，不调用 gcloud、ssh、curl 这类外部命令。加 --apply 才执行。
# - 查询（只读）也只在 --apply 时跑：预览阶段不知道云上已有什么，所以打印的是「apply 时先查，已有就跳过」。
# - 能重复跑：已有的资源跳过，不重建、不改、不删。脚本里没有任何删除云资源的命令。
# - 不碰钥匙的值。放钥匙由管理员本人做，脚本只打印他要运行的命令。
# - 要兼容 macOS 自带的 bash 3.2：不用关联数组、mapfile、${x,,}；空数组用 ${a[@]+"${a[@]}"}。

APPLY=0
CONFIG_FILE=""
WARNINGS=0
REST=()
CONSOLE_PORT=8781    # 第 2 步的管理后台：只听主机的 127.0.0.1:8781，经隧道访问

die() {
	printf '%s：%s\n' "$SCRIPT_NAME" "$1" >&2
	exit 1
}

warn() {
	printf '警告：%s\n' "$1" >&2
	WARNINGS=$((WARNINGS + 1))
}

say() { printf '%s\n' "$1"; }

step() { printf '\n== %s\n' "$1"; }

# 把一条命令打印成可以直接复制运行的样子（安全字符原样，别的用单引号括起来）
show_cmd() {
	local s="" a q re='^[][A-Za-z0-9_./:=,@%+^-]+$'
	for a in "$@"; do
		if [[ $a =~ $re ]]; then
			q="$a"
		else
			q="'$(printf '%s' "$a" | sed "s/'/'\\\\''/g")'"
		fi
		s="$s $q"
	done
	printf '%s\n' "${s# }"
}

# 会改东西的命令：预览只打印；--apply 才执行
run() {
	if [ "$APPLY" = 1 ]; then
		printf '执行：'
		show_cmd "$@"
		"$@"
	else
		printf '将执行：'
		show_cmd "$@"
	fi
}

# 预览时打印「apply 时先查，已有就跳过」的那条命令
plan() {
	printf '将执行（apply 时先查，已有就跳过）：'
	show_cmd "$@"
}

# $1 里有没有一整行等于 $2
has_line() {
	printf '%s\n' "$1" | grep -Fxq -- "$2"
}

usage_common() {
	cat <<'EOF'
通用选项：
  --apply           真的执行（不加只预览，打印将要执行的命令）
  --config <路径>   配置文件（默认 ${SPARK_DEPLOY_CONFIG}，再默认 ~/.config/spark-cloud/spark-cloud.env）
  -h, --help        显示说明
EOF
}

# 解析通用选项，剩下的放进 REST
parse_common() {
	REST=()
	while [ "$#" -gt 0 ]; do
		case "$1" in
		--apply) APPLY=1 ;;
		--config)
			[ "$#" -ge 2 ] || die "--config 后面要跟路径"
			CONFIG_FILE="$2"
			shift
			;;
		--config=*) CONFIG_FILE="${1#--config=}" ;;
		-h | --help)
			usage
			exit 0
			;;
		*) REST+=("$1") ;;
		esac
		shift
	done
}

# 配置文件认的键。可选的键不写就用默认值。
CONFIG_KEYS="SPARK_PROJECT SPARK_REGION SPARK_ZONE SPARK_DOMAIN SPARK_ALERT_EMAIL SPARK_NAME SPARK_MACHINE_TYPE SPARK_ACCELERATOR SPARK_ACCELERATOR_COUNT SPARK_SSH_TARGET"

# 核对一个键的值
check_key() {
	local key="$1" val="$2" re
	case "$key" in
	SPARK_PROJECT)
		re='^[a-z][a-z0-9-]{4,28}[a-z0-9]$'
		[[ $val =~ $re ]] || die "SPARK_PROJECT 不是项目 id 的格式（还是占位符？）"
		;;
	SPARK_REGION)
		re='^[a-z]+-[a-z]+[0-9]+$'
		[[ $val =~ $re ]] || die "SPARK_REGION 不是区域的格式，例如 europe-west2"
		;;
	SPARK_ZONE)
		re='^[a-z]+-[a-z]+[0-9]+-[a-z]$'
		[[ $val =~ $re ]] || die "SPARK_ZONE 不是可用区的格式，例如 europe-west2-a"
		;;
	SPARK_DOMAIN)
		re='^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}$'
		[[ $val =~ $re ]] || die "SPARK_DOMAIN 不是域名的格式（小写，不带 https:// 和路径；还是占位符？）"
		;;
	SPARK_ALERT_EMAIL)
		re='^[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+\.)+[A-Za-z]{2,24}$'
		[[ $val =~ $re ]] || die "SPARK_ALERT_EMAIL 不是邮箱的格式（还是占位符？）"
		;;
	SPARK_NAME)
		# 部署名：规则和长度上限的理由见 gcp/gcp.sh 的 DEPLOY_NAME_RE（服务账号 id 最长 30，<部署名>-vm → 最长 27）
		re='^[a-z][a-z0-9-]{1,25}[a-z0-9]$'
		[[ $val =~ $re ]] || die "SPARK_NAME 要是 3 到 27 个字符：小写字母开头，只有小写字母、数字、连字符，不以连字符结尾（不写就是 spark）"
		;;
	SPARK_MACHINE_TYPE)
		re='^[a-z][a-z0-9]*-[a-z0-9-]+$'
		[[ $val =~ $re ]] || die "SPARK_MACHINE_TYPE 不是机型的格式，例如 e2-standard-2"
		;;
	SPARK_ACCELERATOR)
		re='^[a-z][a-z0-9-]+$'
		[[ $val =~ $re ]] || die "SPARK_ACCELERATOR 不是显卡型号的格式，例如 nvidia-l4（不要显卡就留空）"
		;;
	SPARK_ACCELERATOR_COUNT)
		re='^[1-8]$'
		[[ $val =~ $re ]] || die "SPARK_ACCELERATOR_COUNT 要是 1 到 8"
		;;
	SPARK_SSH_TARGET)
		re='^([a-z_][a-z0-9_-]{0,31}@)?[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$'
		[[ $val =~ $re ]] || die "SPARK_SSH_TARGET 要写成 用户名@主机名 或 主机名（还是占位符？）"
		;;
	*) die "内部错误：不认识的键 $key" ;;
	esac
}

# 读配置文件。只按行解析，不 source；只认 CONFIG_KEYS；值逐个核对格式。
# 用法：load_config <必填的键…>
load_config() {
	local f="${CONFIG_FILE:-${SPARK_DEPLOY_CONFIG:-$HOME/.config/spark-cloud/spark-cloud.env}}"
	CONFIG_PATH="$f"
	[ ! -L "$f" ] || die "配置文件 $f 是符号链接。放一个普通文件在仓库外面（免得链接指进仓库、被提交）"
	[ -f "$f" ] || die "找不到配置文件 ${f}。照 cloud/deploy/spark-cloud.env.example 抄一份放在仓库外面，换掉占位符"
	local dir
	dir="$(cd "$(dirname -- "$f")" && pwd -P)" || die "进不了配置文件所在的目录"
	# 配置文件不许在任何 git 仓库里：免得被提交
	if command -v git >/dev/null 2>&1 &&
		[ "$(git -C "$dir" rev-parse --is-inside-work-tree 2>/dev/null || true)" = "true" ]; then
		die "配置文件 $f 在一个 git 仓库里面。挪到仓库外面（比如 ~/.config/spark-cloud/），不要提交它"
	fi

	local k
	for k in $CONFIG_KEYS; do printf -v "$k" '%s' ""; done
	local line key val n=0 known
	while IFS= read -r line || [ -n "$line" ]; do
		n=$((n + 1))
		line="${line%$'\r'}"
		# 去掉行首空白
		line="${line#"${line%%[![:space:]]*}"}"
		case "$line" in
		'' | '#'*) continue ;;
		*=*) ;;
		*) die "配置文件第 $n 行不是「键=值」" ;;
		esac
		key="${line%%=*}"
		val="${line#*=}"
		# 去掉行尾空白
		val="${val%"${val##*[![:space:]]}"}"
		case "$val" in
		\'*\') val="${val#\'}" && val="${val%\'}" ;;
		\"*\") val="${val#\"}" && val="${val%\"}" ;;
		esac
		known=0
		for k in $CONFIG_KEYS; do
			if [ "$key" = "$k" ]; then known=1; fi
		done
		[ "$known" = 1 ] || die "配置文件第 $n 行：不认识的键 $key"
		printf -v "$key" '%s' "$val"
	done <"$f"

	# 默认值：部署名 spark；机型用方案里的 e2-standard-2；不写显卡就不要显卡
	[ -n "$SPARK_NAME" ] || SPARK_NAME="spark"
	[ -n "$SPARK_MACHINE_TYPE" ] || SPARK_MACHINE_TYPE="e2-standard-2"
	if [ -n "$SPARK_ACCELERATOR" ] && [ -z "$SPARK_ACCELERATOR_COUNT" ]; then SPARK_ACCELERATOR_COUNT=1; fi

	# 必填的键：空着也要报
	for k in "$@"; do
		check_key "$k" "${!k}"
	done
	# 可选的键：写了就核对
	for k in $CONFIG_KEYS; do
		if [ -n "${!k}" ]; then check_key "$k" "${!k}"; fi
	done
	if [ -n "$SPARK_ZONE" ] && [ -n "$SPARK_REGION" ]; then
		case "$SPARK_ZONE" in
		"$SPARK_REGION"-?) ;;
		*) die "SPARK_ZONE 要在 SPARK_REGION 里面" ;;
		esac
	fi
	if [ -n "$SPARK_ACCELERATOR_COUNT" ] && [ -z "$SPARK_ACCELERATOR" ]; then
		die "写了 SPARK_ACCELERATOR_COUNT 就要写 SPARK_ACCELERATOR"
	fi

	say "配置：$f"
	if [ "$APPLY" = 1 ]; then
		say "模式：执行（--apply）"
	else
		say "模式：只预览。下面的命令一条都没有执行。核对无误后加 --apply 再跑一遍"
	fi
}

# 改配置文件里一个键的值：只改这一行，别的原样留着；写同目录的临时文件再换名（原子）。
# 用法：config_set_key <键> <值>。要在 load_config 之后调用（它记下了文件路径 CONFIG_PATH）
config_set_key() {
	local key="$1" val="$2" tmp line found=0 name
	[ -n "${CONFIG_PATH:-}" ] || die "内部错误：还没读配置文件"
	tmp="$(umask 077 && mktemp "$CONFIG_PATH.XXXXXX")" || die "建不了临时文件（配置文件所在的目录不能写？）"
	while IFS= read -r line || [ -n "$line" ]; do
		name="${line%%=*}"
		if [ "$name" = "$key" ] && [[ $line == *=* ]]; then
			printf '%s=%s\n' "$key" "$val" >>"$tmp"
			found=1
		else
			printf '%s\n' "$line" >>"$tmp"
		fi
	done <"$CONFIG_PATH"
	[ "$found" = 1 ] || printf '%s=%s\n' "$key" "$val" >>"$tmp"
	mv -f -- "$tmp" "$CONFIG_PATH"
}

finish() {
	if [ "$APPLY" != 1 ]; then
		say ""
		say "以上只是预览，什么都没有执行。核对无误后加 --apply 再跑。"
	fi
	if [ "$WARNINGS" -gt 0 ]; then
		say ""
		say "有 $WARNINGS 条警告（见上面「警告：」开头的行），要人工核对。"
		exit 3
	fi
}
