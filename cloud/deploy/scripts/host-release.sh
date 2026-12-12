#!/usr/bin/env bash
# 主机上装发布、切换发布、重启服务（云端第 1 步方案 9.2 节第 15–20 步、9.3 节）。在主机上用 root 跑。
#
# 装在 /opt/spark/bin/spark-release（root:root 0755）。host-install.sh 第一次装它；
# 以后每次切换都从新发布里重装一遍，跟当前发布保持一致。开发机上的 gcp/release.sh、gcp/rollback.sh 经 SSH 调它。
# 跟云厂商无关：只假设是 Debian 系 Linux 加 systemd，不调 gcloud，不连元数据服务器。
#
#   spark-release install <提交号前12位> --sha256 <值> --from <目录> [--apply]
#       核对 <目录>/spark-<提交号前12位>.tar.gz 的 SHA-256，解到 /opt/spark/releases/<提交号前12位>/，
#       建这个发布自己的虚拟环境，装依赖。已经装过就跳过。还不切换，正在跑的服务不受影响。
#   spark-release switch <提交号前12位>|--previous [--after-snapshot] [--apply]
#       停 worker（当前这一条做完才退）→ app.prev 指向现在的发布 → app 指向目标发布 →
#       装 fetch-secrets、backup-db、spark-release、spark-admin（管理命令的包装）、八个 systemd 单元、Caddyfile（内容变了才装）→
#       数据根目录建好了就起服务，没建就停在这里，打印 admin init 的命令。
#       管理后台（spark-console）跟 worker 一起停；起服务时最后起它（它起不来，worker 也已经起来了，脚本仍报错）。
#       站点设置：没有 /etc/spark/site.env 时（旧主机）先生成：主域名取自 caddy 附加配置的 SPARK_DOMAIN，没有就取 cloud.json 的 domain，
#       两边都有又不一致就停下；部署名默认 spark。生成后把 caddy 附加配置改成三行（EnvironmentFile、Environment=SPARK_DOMAIN、ExecReload=），
#       并写 /etc/caddy/spark-sites.caddy（主域名加旧域名）。cloud.json 的 domain 不删，只是以后以 site.env 为准。可以重复跑。
#       目标发布里没有 spark-console.service（第 2 步第 9 批以前的发布）：停掉并 disable 它，单元文件留着不删。
#       发信进程（spark-mailer，发邮件那一批）也跟 worker 一起停；起服务时放在最后，它起不来只报警告，
#       不让脚本停下（自助找回密码不是主要功能）。目标发布里没有它：停掉并 disable，单元文件留着不删。
#       有单元被 mask 了（systemctl mask，/etc/systemd/system/<单元> 是指向 /dev/null 的链接）：
#       停下报错，什么都不停、不装（装单元会悄悄盖掉 mask）。
#       目标就是现在的发布时：不动链接，只把文件装齐、把服务起来（第一次 admin init 之后用）。
#       数据库迁移：目标发布多了迁移文件 → 要 --after-snapshot（release.sh 先停服务、打快照再传它）；
#       目标发布少了迁移文件（库已经被新代码迁过）→ 拒绝：旧代码遇到更新的库起不来。
#       只有两条路：恢复升级前的数据库导出（或数据盘快照），或者留在新代码上（README「回滚」）。
#   spark-release set-domain <新域名> [--keep-alias <旧域名>]... [--drop-alias <旧域名>]... [--apply]
#       改站点设置 /etc/spark/site.env 的主域名和旧域名（别名）：新域名成为主域名；旧域名 --keep-alias 的留作别名
#       （新旧都能用），已有的别名除非 --drop-alias 才去掉。改完同步 Caddy 的站点文件和 cloud.json 的 domain，
#       重启 caddy、spark-api、spark-mailer，再在本机用新 Host 头核对 http://127.0.0.1:8780/api/v1/health。
#   spark-release stop [--apply]
#       先导出一次数据库（backup-db），再停 worker、接口进程、管理后台和发信进程（打快照之前用）。导出失败就不停服务。
#
# 默认只预览，打印将要执行的命令；加 --apply 才执行。不删除任何发布目录。

set -euo pipefail
umask 022
SCRIPT_NAME="spark-release"

APPLY=0
BASE="/opt/spark"
RELEASES="$BASE/releases"
APP="$BASE/app"
DATA="/mnt/spark"
PY="/opt/python3.15/bin/python3.15"
# 管理命令的包装（发布里的 cloud/deploy/spark-admin）。README 和 first-deploy.sh 向导都用它，路径只在这里定义
ADMIN_BIN="$BASE/bin/spark-admin"
UNITS="spark-api.service spark-worker.service spark-console.service spark-secrets.service spark-db-backup.service spark-db-backup.timer spark-mailer.service spark-mailer-secrets.service spark-workbench.service"
# 后来才有的单元（管理后台：第 2 步第 9 批；发信进程：发邮件那一批）。回滚到更早的发布时，发布里没有它们：
# 不装，停掉并 disable
OPTIONAL_UNITS="spark-console.service spark-mailer.service spark-mailer-secrets.service spark-workbench.service"
MARKER=".spark-installed"
# 站点设置：只放一个地方（root 0644，不保密）。caddy、spark-api、spark-mailer 用 EnvironmentFile 读它；
# /etc/spark 是 root 0700，systemd 以 root 读，不用放宽目录权限。
SITE_ENV="/etc/spark/site.env"
CADDY_SITES="/etc/caddy/spark-sites.caddy"          # 主域名加旧域名的站点块，从 site.env 生成（Caddyfile 里 import 它）
CADDY_DROPIN="/etc/systemd/system/caddy.service.d/spark.conf"
# 管理后台两步验证的加密钥匙（v0.3 第 d 批，方案 6a.5）。root:spark 0640；管理后台经 systemd 的 LoadCredential 读。
# switch 时不在就建（32 字节随机数，一行 Base64）；在就只核对属主和权限，绝不覆盖（覆盖了，库里的密钥全都解不开）。
TOTP_KEY="/etc/spark/console-totp.key"
SITE_CONSOLE_PUBLIC=""
RE_DOMAIN='^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}$'
RE_NAME='^[a-z][a-z0-9-]{1,25}[a-z0-9]$'

die() {
	printf '%s：%s\n' "$SCRIPT_NAME" "$1" >&2
	exit 1
}
say() { printf '%s\n' "$1"; }
step() { printf '\n== %s\n' "$1"; }
show_cmd() {
	local s="" a q re='^[][A-Za-z0-9_./:=,@%+^-]+$'
	for a in "$@"; do
		if [[ $a =~ $re ]]; then q="$a"; else q="'$(printf '%s' "$a" | sed "s/'/'\\\\''/g")'"; fi
		s="$s $q"
	done
	printf '%s\n' "${s# }"
}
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

usage() {
	cat <<'EOF'
用法：
  spark-release install <提交号前12位> --sha256 <值> --from <目录> [--apply]
  spark-release switch <提交号前12位>|--previous [--after-snapshot] [--apply]
  spark-release set-domain <新域名> [--keep-alias <旧域名>]... [--drop-alias <旧域名>]... [--apply]
  spark-release stop [--apply]
EOF
}

check_short() {
	local re='^[0-9a-f]{12}$'
	[[ $1 =~ $re ]] || die "发布要写成提交号的前 12 位（小写十六进制），收到：$1"
}

admin() {
	if [ -x "$BASE/sqlite-3.51.3/sqlite3" ]; then
		(cd / && runuser -u spark -- /usr/bin/env LD_LIBRARY_PATH="$BASE/sqlite-3.51.3" "$APP/venv/bin/python" "$APP/bin/spark-cloud" admin --data-root "$DATA" "$@")
	else
		(cd / && runuser -u spark -- "$APP/venv/bin/python" "$APP/bin/spark-cloud" admin --data-root "$DATA" "$@")
	fi
}

need_root() {
	if [ "$APPLY" = 1 ]; then
		[ "$(id -u)" = 0 ] || die "要用 root 跑（sudo）"
		say "模式：执行（--apply）"
	else
		say "模式：只预览。下面的命令一条都没有执行。核对无误后加 --apply 再跑一遍"
	fi
}

finish() {
	if [ "$APPLY" != 1 ]; then
		say ""
		say "以上只是预览，什么都没有执行。核对无误后加 --apply 再跑。"
	fi
}

# ------------------------------------------------------------------ install
cmd_install() {
	local short="" sha="" from=""
	while [ "$#" -gt 0 ]; do
		case "$1" in
		--apply) APPLY=1 ;;
		--sha256)
			[ "$#" -ge 2 ] || die "--sha256 后面要跟值"
			sha="$2"
			shift
			;;
		--from)
			[ "$#" -ge 2 ] || die "--from 后面要跟目录"
			from="$2"
			shift
			;;
		-*) die "不认识的参数 $1" ;;
		*)
			[ -z "$short" ] || die "只能给一个发布"
			short="$1"
			;;
		esac
		shift
	done
	check_short "$short"
	local re='^[0-9a-f]{64}$'
	[[ $sha =~ $re ]] || die "--sha256 要是 64 位小写十六进制"
	[ -n "$from" ] || die "要给 --from <目录>（release.sh 传包的地方）"
	need_root

	local dir="$RELEASES/$short" pkg="$from/spark-${short}.tar.gz"
	step "装发布 $short → $dir"
	if [ "$APPLY" = 1 ] && [ -f "$dir/$MARKER" ]; then
		say "已装过，跳过"
		finish
		return 0
	fi
	if [ "$APPLY" = 1 ]; then
		[ ! -e "$dir" ] || die "$dir 已存在但没装完（没有 ${MARKER}）。人工看过以后删掉它（sudo rm -rf ${dir}），再装"
		[ -f "$pkg" ] && [ ! -L "$pkg" ] || die "找不到发布包 $pkg"
		[ -x "$PY" ] || die "没有 ${PY}：先跑 host-install.sh"
		local got
		got="$(sha256sum -- "$pkg" | cut -d ' ' -f 1)"
		[ "$got" = "$sha" ] || die "发布包的 SHA-256 跟开发机上算的不一样（主机上算出 ${got}）。不装"
		say "SHA-256 核对一致"
	else
		say "将核对：sha256sum $pkg 要等于 $sha"
	fi
	run mkdir -m 0755 -- "$dir"
	run tar -xzf "$pkg" -C "$dir" --strip-components=1 --no-same-owner --no-same-permissions
	run "$PY" -m venv "$dir/venv"
	run "$dir/venv/bin/python" -m pip install --no-cache-dir --disable-pip-version-check --root-user-action=ignore \
		-r "$dir/requirements.txt"
	run "$dir/venv/bin/python" -m compileall -q "$dir"
	run chown -R root:root "$dir"
	run chmod -R go-w "$dir"
	run touch "$dir/$MARKER"
	say "装好了，还没切换。"
	finish
}

# ------------------------------------------------------------------ 迁移文件比较
migrations_in() {
	if [ -d "$1/cloud/db/migrations" ]; then
		(cd "$1/cloud/db/migrations" && ls -1 -- *.sql 2>/dev/null | sort) || true
	fi
}

# 装一个文件：内容一样就跳过。改了返回 0，没改返回 1。
install_if_changed() {
	local src="$1" dst="$2" mode="$3"
	if [ "$APPLY" = 1 ] && [ -f "$dst" ] && cmp -s "$src" "$dst"; then
		return 1
	fi
	run install -o root -g root -m "$mode" "$src" "$dst"
	return 0
}

# 停管理后台。单元还没装过（第一次装第 9 批以后的发布）时跳过：systemctl stop 不认识的单元会报错
CONSOLE_UNIT_FILE=/etc/systemd/system/spark-console.service
stop_console() {
	if [ "$APPLY" != 1 ] || [ -f "$CONSOLE_UNIT_FILE" ]; then
		run systemctl stop spark-console.service
	else
		say "管理后台的单元还没装过，不用停"
	fi
}

# 停发信进程。单元还没装过（第一次装发邮件那一批以后的发布）时跳过
MAILER_UNIT_FILE=/etc/systemd/system/spark-mailer.service
# 发信服务器的配置（host、端口、用户名）：root 所有，spark 用户不能写。本脚本只核对，不建、不写值
MAILER_CONF=/etc/spark/mailer.conf
check_mailer_conf() {
	if [ "$APPLY" != 1 ]; then
		say "将核对：$MAILER_CONF 在不在、是不是 root 所有、spark 能不能写（只提示，不改）"
		return 0
	fi
	if [ ! -e "$MAILER_CONF" ]; then
		say "提示：$MAILER_CONF 不存在。要开自助找回密码时，【管理员本人】照 cloud/deploy/mailer.conf.example 建（root 所有，0644 或 0640）。没开可以不建"
		return 0
	fi
	local owner perm
	owner="$(stat -c %U "$MAILER_CONF" 2>/dev/null || true)"
	perm="$(stat -c %a "$MAILER_CONF" 2>/dev/null || true)"
	if [ -L "$MAILER_CONF" ] || [ "$owner" != root ] || ! [[ $perm =~ ^[0-7]{3,4}$ ]] || (( 8#$perm & 8#022 )); then
		say "警告：$MAILER_CONF 不是 root 所有、或是链接、或 group/other 能写（现在：${owner:-?} ${perm:-?}）。spark 用户能改它就能决定 SMTP 往哪儿登录。改成 root 所有、0644 或 0640"
	else
		say "已核对：$MAILER_CONF root 所有，权限 $perm"
	fi
}
stop_mailer() {
	if [ "$APPLY" != 1 ] || [ -f "$MAILER_UNIT_FILE" ]; then
		run systemctl stop spark-mailer.service
	else
		say "发信进程的单元还没装过，不用停"
	fi
}

# 私有工作台进程（v0.5）。单元还没装过时跳过。接口进程和工作台单元都要 spark-wb 这个组：先建组再装单元
WORKBENCH_UNIT_FILE=/etc/systemd/system/spark-workbench.service
stop_workbench() {
	if [ "$APPLY" != 1 ] || [ -f "$WORKBENCH_UNIT_FILE" ]; then
		run systemctl stop spark-workbench.service
	else
		say "私有工作台的单元还没装过，不用停"
	fi
}
ensure_workbench_group() {
	if [ "$APPLY" != 1 ]; then
		say "将建系统组 spark-wb（已有就不动）：只有 spark-api 和 spark-workbench 读得到 /etc/spark/report.key"
		return 0
	fi
	getent group spark-wb >/dev/null || run groupadd --system spark-wb
}

is_optional_unit() {
	case " $OPTIONAL_UNITS " in *" $1 "*) return 0 ;; esac
	return 1
}

domain_from_caddy_dropin() {
	[ -f "$CADDY_DROPIN" ] || return 0
	sed -n 's/^Environment=SPARK_DOMAIN=//p' "$CADDY_DROPIN" | tail -n 1
}

# cloud.json 里的 domain（只在迁移和核对时读；不删、不改）。文件不在或没有这一项就是空
domain_from_cloud_json() {
	[ -f "$DATA/cloud.json" ] || return 0
	# 不依赖排版（多行缩进或一整行都行）：先取出 "domain": "值" 这一段，再去掉两头
	grep -o '"domain"[[:space:]]*:[[:space:]]*"[^"]*"' "$DATA/cloud.json" | head -n 1 | sed 's/^"domain"[[:space:]]*:[[:space:]]*"\(.*\)"$/\1/' || true
}

# ------------------------------------------------------------------ 站点设置（site.env）
# 读 site.env 里一个键的值（最后一行，去掉成对的引号）。用法：site_value <键>
site_value() {
	local line v
	line="$(grep -E "^$1=" "$SITE_ENV" 2>/dev/null | tail -n 1)" || true
	v="${line#*=}"
	v="${v%$'\r'}"
	case "$v" in
	\"*\") v="${v#\"}" && v="${v%\"}" ;;
	\'*\') v="${v#\'}" && v="${v%\'}" ;;
	esac
	printf '%s' "$v"
}

# 读并核对 site.env，结果放进 SITE_PRIMARY、SITE_ALIASES（空格分隔）、SITE_NAME。核对不过就停。
read_site() {
	local a
	SITE_PRIMARY="$(site_value SPARK_CLOUD_DOMAIN)"
	SITE_ALIASES="$(site_value SPARK_CLOUD_DOMAIN_ALIASES)"
	SITE_NAME="$(site_value SPARK_DEPLOY_NAME)"
	SITE_CONSOLE_PUBLIC="$(site_value SPARK_CONSOLE_PUBLIC)"
	case "$SITE_CONSOLE_PUBLIC" in
	"" | 1) ;;
	*) die "$SITE_ENV 里的 SPARK_CONSOLE_PUBLIC 只能是 1（打开管理后台的公网入口），或者不写这一行（关）：$SITE_CONSOLE_PUBLIC" ;;
	esac
	[[ $SITE_PRIMARY =~ $RE_DOMAIN ]] || die "$SITE_ENV 里的 SPARK_CLOUD_DOMAIN 不是小写域名：${SITE_PRIMARY:-（空）}"
	for a in $SITE_ALIASES; do
		[[ $a =~ $RE_DOMAIN ]] || die "$SITE_ENV 里的 SPARK_CLOUD_DOMAIN_ALIASES 有不是小写域名的项：$a"
	done
	[[ $SITE_NAME =~ $RE_NAME ]] || die "$SITE_ENV 里的 SPARK_DEPLOY_NAME 不合规（3 到 27 个字符，小写字母开头，只有小写字母、数字、连字符）：${SITE_NAME:-（空）}"
}

# 第 4 个参数是 1 时多写一行 SPARK_CONSOLE_PUBLIC=1（set-domain 改写 site.env 时不能把这个开关丢掉）
site_env_content() {
	printf '%s\n' "# Spark 站点设置（spark-release 写的；改域名用 spark-release set-domain，不要手改）。不保密。" \
		"SPARK_CLOUD_DOMAIN=$1" "SPARK_CLOUD_DOMAIN_ALIASES=$2" "SPARK_DEPLOY_NAME=$3"
	if [ "${4:-}" = 1 ]; then
		printf '%s\n' "# 管理后台的公网入口 https://<主域名>/admin/（只有订阅、任务、只读费用；登录要两步验证）。关：删掉这一行再跑 spark-release switch" \
			"SPARK_CONSOLE_PUBLIC=1"
	fi
}

# Caddy 的站点块：主域名加旧域名，内容是 Caddyfile 里的片段 spark_site。
# 第 3 个参数是 1（site.env 里 SPARK_CONSOLE_PUBLIC=1）时多 import 管理后台的公网入口 spark_console_public；
# 不是 1 就没有这一行，/admin/ 落到 spark_site 兜底的 404。
sites_content() {
	if [ "${3:-}" = 1 ]; then
		printf '%s\n' "# spark-release 从 $SITE_ENV 生成的，不要手改。" "$1${2:+ $2} {" "	import spark_site" "	import spark_console_public" "}"
	else
		printf '%s\n' "# spark-release 从 $SITE_ENV 生成的，不要手改。" "$1${2:+ $2} {" "	import spark_site" "}"
	fi
}

# 管理后台两步验证的钥匙：不在就建（root:spark 0640），在就只把属主和权限改对，不改内容。
ensure_totp_key() {
	if [ "$APPLY" != 1 ]; then
		say "将核对 ${TOTP_KEY}：不在就建（32 字节随机数，一行 Base64，root:spark 0640）；在就只核对属主和权限，不改内容"
		return 0
	fi
	if [ -L "$TOTP_KEY" ]; then
		die "$TOTP_KEY 是符号链接：不用它。人工核对后删掉，再跑一次（什么都没改）"
	fi
	if [ -f "$TOTP_KEY" ]; then
		run chown root:spark "$TOTP_KEY"
		run chmod 0640 "$TOTP_KEY"
		say "已有：${TOTP_KEY}（内容不动）"
		return 0
	fi
	local tmp
	tmp="$(mktemp "$TOTP_KEY.XXXXXX")"
	chmod 0600 "$tmp"
	head -c 32 /dev/urandom | base64 | tr -d '\n' >"$tmp"
	printf '\n' >>"$tmp"
	run install -o root -g spark -m 0640 "$tmp" "$TOTP_KEY"
	rm -f -- "$tmp"
	say "已建：${TOTP_KEY}（管理后台两步验证的加密钥匙；跟数据盘快照分开备份，丢了就要重新 totp-setup）"
}

# caddy 单元的附加配置：EnvironmentFile（读 site.env）、Environment=SPARK_DOMAIN=<主域名>、ExecReload=（Caddyfile 关了管理接口，reload 用不了）。
# 为什么还留 Environment=SPARK_DOMAIN：v0.1.1 的 Caddyfile 直接用 {$SPARK_DOMAIN}，v0.1.1 的 spark-release 也从这一行读域名。
# 保留它，回滚到 v0.1.1（或更早、没有 site.env 的发布）时 Caddy 照样拿得到域名。set-domain 改域名时这一行跟着改。
dropin_content() {
	printf '%s\n' "[Service]" "EnvironmentFile=-$SITE_ENV" "Environment=SPARK_DOMAIN=$1" "ExecReload="
}

# 改过的文件登记在这里（"路径|备份路径"；新建的文件备份路径为空），失败时 restore_written 按相反的顺序还原。
WRITTEN=()
restore_written() {
	local i entry path bak
	for ((i = ${#WRITTEN[@]} - 1; i >= 0; i--)); do
		entry="${WRITTEN[$i]}"
		path="${entry%%|*}"
		bak="${entry#*|}"
		if [ -n "$bak" ] && [ -f "$bak" ]; then
			mv -f -- "$bak" "$path"
			say "已还原：${path}（用 ${bak}）"
		elif [ -z "$bak" ]; then
			rm -f -- "$path"
			say "已删除新建的：$path"
		fi
	done
	WRITTEN=()
}

# 原子写一个 root 的小文件：同目录 mktemp、chmod、换名。内容一样就跳过。
# 原来有这个文件、内容不一样：先备份到同目录（名字带时间戳：<文件>.bak-YYYYmmddHHMMSS，保留 0644 的属主和权限），再换名。
# 都登记在 WRITTEN，restore_written 能还原。
# 返回 0 表示写了（预览时表示「将写」），1 表示没变。用法：write_root_file <路径> <权限> <内容>
write_root_file() {
	local path="$1" mode="$2" content="$3" tmp bak=""
	if [ "$APPLY" != 1 ]; then
		say "将写 ${path}（root:root ${mode}，同目录临时文件再换名；原来有就先备份成 ${path}.bak-<时间戳>），内容："
		printf '%s\n' "$content" | sed -e 's/^/    /'
		return 0
	fi
	if [ -f "$path" ] && [ "$(cat -- "$path")" = "$content" ]; then
		say "没变：$path"
		return 1
	fi
	if [ -f "$path" ]; then
		bak="$path.bak-$(date +%Y%m%d%H%M%S)"
		[ ! -e "$bak" ] || bak="$bak-$$"
		cp -p -- "$path" "$bak"
		say "已备份：$bak"
	fi
	tmp="$(mktemp "$path.XXXXXX")"
	printf '%s\n' "$content" >"$tmp"
	chmod "$mode" "$tmp"
	mv -f -- "$tmp" "$path"
	WRITTEN+=("$path|$bak")
	say "已写：$path"
	return 0
}

# 在 $1 里找 ${2}（空格分隔的词表）
word_in() {
	case " $2 " in *" $1 "*) return 0 ;; esac
	return 1
}

# 写 Caddy 的站点块和 caddy 单元的附加配置（都从 SITE_PRIMARY、SITE_ALIASES 生成）。
# 用法：install_site_files <目标发布的 Caddyfile>。改了的设 SITES_CHANGED=1、DROPIN_CHANGED=1。
SITES_CHANGED=0
DROPIN_CHANGED=0
install_site_files() {
	if write_root_file "$CADDY_SITES" 0644 "$(sites_content "$SITE_PRIMARY" "$SITE_ALIASES" "$SITE_CONSOLE_PUBLIC")"; then SITES_CHANGED=1; fi
	if write_root_file "$CADDY_DROPIN" 0644 "$(dropin_content "$SITE_PRIMARY")"; then DROPIN_CHANGED=1; fi
}

# 用 caddy 用户核对 Caddyfile（root 跑 validate 会以 root 建日志文件，之后 caddy 写不进去）。
# 核对不过：把这一趟改过的文件全还原（restore_written），停下。链接和服务都还没动。用法：validate_caddy <Caddyfile> <主域名>
# SPARK_DOMAIN 只给还是旧写法（{$SPARK_DOMAIN}）的 Caddyfile 用。
validate_caddy() {
	if [ "$APPLY" != 1 ]; then
		run runuser -u caddy -- env SPARK_DOMAIN="$2" caddy validate --config "$1" --adapter caddyfile
		return 0
	fi
	if ! run runuser -u caddy -- env SPARK_DOMAIN="$2" caddy validate --config "$1" --adapter caddyfile; then
		say "Caddy 核对新配置没过。把这一趟改过的文件还原成改之前的："
		restore_written
		die "Caddy 核对 $1 失败。发布链接没动，服务没动，上面列的文件已还原（备份在原目录，名字带 .bak-时间戳）。看上面 caddy 的报错，修好后再跑同一条命令；要从头核对旧配置：cat ${CADDY_DROPIN}，ls $SITE_ENV $CADDY_SITES"
	fi
}

# switch 里的一步：没有 site.env 就生成（迁移），有就核对。设 SITE_PRIMARY、SITE_ALIASES、SITE_NAME。
migrate_site() {
	local from_dropin from_json
	if [ "$APPLY" != 1 ]; then
		say "（apply 时：$SITE_ENV 在就读它核对；不在就从 caddy 附加配置的 SPARK_DOMAIN 或 cloud.json 的 domain 生成，部署名默认 spark，两边不一致就停下）"
		say "将核对：cloud.json 的 domain 是主域名或旧域名之一（不是就停下：接口进程会拒绝启动）"
		say "将写 ${SITE_ENV}、${CADDY_SITES}，并把 caddy 附加配置改成三行：EnvironmentFile、Environment=SPARK_DOMAIN=<主域名>（回滚到 v0.1.1 用）、ExecReload=（都是内容变了才写；原来的先备份成 .bak-<时间戳>）"
		SITE_PRIMARY="<域名>"
		SITE_ALIASES=""
		SITE_NAME="spark"
		return 0
	fi
	from_json="$(domain_from_cloud_json)"
	if [ -f "$SITE_ENV" ]; then
		read_site
		say "已有 ${SITE_ENV}：主域名 ${SITE_PRIMARY}，旧域名 ${SITE_ALIASES:-（无）}，部署名 $SITE_NAME"
	else
		from_dropin="$(domain_from_caddy_dropin)"
		if [ -n "$from_dropin" ] && [ -n "$from_json" ] && [ "$from_dropin" != "$from_json" ]; then
			die "没有 ${SITE_ENV}，要从旧配置生成它，但两处域名不一致：caddy 附加配置的 SPARK_DOMAIN 是 ${from_dropin}，cloud.json 的 domain 是 ${from_json}。先核对哪个是对的，把另一处改成一样，再跑一次（什么都没改）"
		fi
		SITE_PRIMARY="${from_dropin:-$from_json}"
		[ -n "$SITE_PRIMARY" ] || die "没有 ${SITE_ENV}，caddy 附加配置里没有 SPARK_DOMAIN，cloud.json 里也没有 domain：生成不了。先跑 host-install.sh --domain <域名>"
		[[ $SITE_PRIMARY =~ $RE_DOMAIN ]] || die "旧配置里的域名不是小写域名：$SITE_PRIMARY"
		SITE_ALIASES=""
		SITE_NAME="spark"
		local origin="cloud.json 的 domain"
		[ -z "$from_dropin" ] || origin="caddy 附加配置的 SPARK_DOMAIN"
		say "没有 ${SITE_ENV}：从旧配置生成（主域名 ${SITE_PRIMARY}，部署名 ${SITE_NAME}，来源：${origin}）"
		write_root_file "$SITE_ENV" 0644 "$(site_env_content "$SITE_PRIMARY" "$SITE_ALIASES" "$SITE_NAME")" || true
	fi
	# cloud.json 的 domain 只是旧记录：只核对，不改、不删
	if [ -n "$from_json" ] && [ "$from_json" != "$SITE_PRIMARY" ] && ! word_in "$from_json" "$SITE_ALIASES"; then
		restore_written      # 这一趟新建的 site.env 删掉：什么都不留，重跑时再生成
		die "cloud.json 的 domain（${from_json}）既不是 $SITE_ENV 的主域名（${SITE_PRIMARY}）也不在旧域名里：接口进程会拒绝启动。用 sudo spark-release set-domain $SITE_PRIMARY --apply 把 cloud.json 的 domain 同步成主域名，再切换"
	fi
}

# ------------------------------------------------------------------ switch
cmd_switch() {
	local target="" previous=0 after_snapshot=0
	while [ "$#" -gt 0 ]; do
		case "$1" in
		--apply) APPLY=1 ;;
		--previous) previous=1 ;;
		--after-snapshot) after_snapshot=1 ;;
		-*) die "不认识的参数 $1" ;;
		*)
			[ -z "$target" ] || die "只能给一个发布"
			target="$1"
			;;
		esac
		shift
	done
	need_root

	local current=""
	if [ -L "$APP" ]; then
		current="$(readlink "$APP")"
		current="${current#releases/}"
	fi
	if [ "$previous" = 1 ]; then
		[ -z "$target" ] || die "--previous 和发布只能给一个"
		if [ -L "$BASE/app.prev" ]; then
			target="$(readlink "$BASE/app.prev")"
			target="${target#releases/}"
		elif [ "$APPLY" = 1 ]; then
			die "没有上一个发布（$BASE/app.prev 不存在）。用 ls $RELEASES 选一个，写明发布再切"
		else
			target="<上一个发布>"
		fi
	fi
	[ -n "$target" ] || die "要给发布，或者 --previous"
	if [ "$APPLY" = 1 ] || [ "$previous" = 0 ]; then check_short "$target"; fi
	local dir="$RELEASES/$target"
	step "切换：${current:-（还没有）} → $target"
	if [ "$APPLY" = 1 ]; then
		[ -f "$dir/$MARKER" ] || die "$dir 没装好（没有 ${MARKER}）。先 spark-release install"
	fi

	# 数据库迁移
	if [ "$APPLY" = 1 ] && [ -n "$current" ] && [ "$current" != "$target" ]; then
		local cur_m new_m added removed
		cur_m="$(migrations_in "$RELEASES/$current")"
		new_m="$(migrations_in "$dir")"
		added="$(comm -13 <(printf '%s\n' "$cur_m") <(printf '%s\n' "$new_m") | sed '/^$/d')"
		removed="$(comm -23 <(printf '%s\n' "$cur_m") <(printf '%s\n' "$new_m") | sed '/^$/d')"
		if [ -n "$removed" ]; then
			say "目标发布比现在的少了数据库迁移：$(printf '%s' "$removed" | tr '\n' ' ')"
			say "库已经升到新的迁移版本，旧代码起不来（会报「库的版本比代码认得的新」）。只有两条路："
			say "  1. 恢复升级前的数据库导出或数据盘快照，再切回旧发布（README「回滚：动过数据库」）；"
			say "  2. 留在新代码上，修好问题再上线。"
			say "不要手删 schema_migrations 的行来降级：旧代码不认会话种类，会把管理后台的会话当成接口令牌放行。"
			die "拒绝切换"
		fi
		if [ -n "$added" ] && [ "$after_snapshot" != 1 ]; then
			die "目标发布有新的数据库迁移（$(printf '%s' "$added" | tr '\n' ' ')）。先 spark-release stop --apply（会先导出数据库），打数据盘快照，再加 --after-snapshot。开发机上的 gcp/release.sh 会自动做这几步"
		fi
		if [ -n "$added" ]; then
			say "警告：这次带新的数据库迁移（$(printf '%s' "$added" | tr '\n' ' ')）。切过去以后，旧代码就起不来了；"
			say "要回滚只能恢复刚才的导出或快照。新版本加了 cloud.json 的配置项时，旧代码也会因为不认识的项起不来。"
		fi
	elif [ "$APPLY" != 1 ]; then
		say "（apply 时比较两个发布的 cloud/db/migrations/：少了就拒绝；多了要 --after-snapshot）"
	fi

	step "核对单元没有被 mask"
	if [ "$APPLY" = 1 ]; then
		local mu mstate masked=""
		for mu in $UNITS; do
			mstate="$(systemctl is-enabled "$mu" 2>/dev/null || true)"
			if [ "$mstate" = masked ] || [ "$mstate" = masked-runtime ] || [ -L "/etc/systemd/system/$mu" ]; then
				masked="$masked $mu"
			fi
		done
		if [ -n "$masked" ]; then
			say "这些单元被 mask 了：${masked# }。装单元会悄悄盖掉 mask，所以这次什么都不停、不装。"
			say "是有意停用的，就先确认原因；要恢复就 sudo systemctl unmask <单元>，再跑一次。"
			die "有单元被 mask，拒绝切换"
		fi
		say "没有"
	else
		say "（apply 时：systemctl is-enabled 每个单元，是 masked 就停下，什么都不停、不装）"
	fi

	step "站点设置 ${SITE_ENV}（主域名、旧域名、部署名）"
	migrate_site
	# Caddy 的站点块和单元附加配置也在这里写好、核对好：核对不过就还原，停下，链接和服务都还没动
	install_site_files "$dir/cloud/deploy/Caddyfile"
	validate_caddy "$dir/cloud/deploy/Caddyfile" "$SITE_PRIMARY"
	if [ "$SITE_CONSOLE_PUBLIC" = 1 ]; then
		say "管理后台的公网入口：开（SPARK_CONSOLE_PUBLIC=1）。https://${SITE_PRIMARY}/admin/，登录要两步验证（spark-admin admin totp-setup <邮箱>）"
	else
		say "管理后台的公网入口：关（$SITE_ENV 里没有 SPARK_CONSOLE_PUBLIC=1）。/admin/ 回 404"
	fi

	step "停 worker（当前这一条做完才退，最长 10 分钟）"
	if [ "$APPLY" = 1 ] && [ -x "$APP/venv/bin/python" ] && [ -f "$DATA/cloud.json" ]; then
		say "最近的任务："
		admin job list --limit 5 || true
	fi
	if [ "$APPLY" != 1 ] || [ -f /etc/systemd/system/spark-worker.service ]; then
		run systemctl stop spark-worker.service
	else
		say "worker 的单元还没装过，不用停"
	fi
	# 管理后台也写库（会话、审计、管理请求）：切换期间不让它跑
	stop_console
	# 发信进程也写库（验证码的散列）
	stop_mailer
	# 私有工作台进程也写库（任务、订阅）
	stop_workbench

	if [ "$current" != "$target" ]; then
		step "改链接"
		if [ -n "$current" ]; then
			run ln -sfn "releases/$current" "$BASE/app.prev.new"
			run mv -T "$BASE/app.prev.new" "$BASE/app.prev"
		fi
		run ln -sfn "releases/$target" "$BASE/app.new"
		run mv -T "$BASE/app.new" "$APP"
	else
		say "目标就是现在的发布，不改链接"
	fi

	# 管理后台的单元用 LoadCredential 读它：起管理后台以前要在。服务都停了以后才建（停 worker 失败时什么都不装）
	step "管理后台两步验证的钥匙 ${TOTP_KEY}"
	ensure_totp_key

	step "装脚本、systemd 单元、Caddyfile（内容变了才装）"
	local src="$APP/cloud/deploy"
	install_if_changed "$src/fetch-secrets" "$BASE/bin/fetch-secrets" 0755 || say "没变：fetch-secrets"
	install_if_changed "$src/backup-db" "$BASE/bin/backup-db" 0755 || say "没变：backup-db"
	install_if_changed "$src/scripts/host-release.sh" "$BASE/bin/spark-release" 0755 || say "没变：spark-release"
	if [ "$APPLY" != 1 ] || [ -f "$src/spark-admin" ]; then
		install_if_changed "$src/spark-admin" "$ADMIN_BIN" 0755 || say "没变：spark-admin"
	else
		say "这个发布里没有 spark-admin（比它更早的发布）：不装，主机上已有的留着"
	fi
	local units_changed=0 u console=1 mailer=1 workbench=1 present_units=""
	ensure_workbench_group
	for u in $UNITS; do
		if [ "$APPLY" = 1 ] && [ ! -f "$src/$u" ] && is_optional_unit "$u"; then
			say "这个发布里没有 ${u}（比这个单元更早的发布）：不装，停掉并 disable"
			[ "$u" != spark-console.service ] || console=0
			[ "$u" != spark-mailer.service ] || mailer=0
			[ "$u" != spark-workbench.service ] || workbench=0
			continue
		fi
		present_units="$present_units $u"
		if install_if_changed "$src/$u" "/etc/systemd/system/$u" 0644; then units_changed=1; else say "没变：$u"; fi
	done
	if [ "$console" = 0 ] && [ -f "$CONSOLE_UNIT_FILE" ]; then
		run systemctl disable spark-console.service
	fi
	if [ "$mailer" = 0 ] && [ -f "$MAILER_UNIT_FILE" ]; then
		run systemctl disable spark-mailer.service
	fi
	if [ "$workbench" = 0 ] && [ -f "$WORKBENCH_UNIT_FILE" ]; then
		run systemctl disable spark-workbench.service
	fi
	if [ "$units_changed" = 1 ]; then
		run systemctl daemon-reload
	fi
	local unit_paths=()
	for u in $present_units; do unit_paths+=("/etc/systemd/system/$u"); done
	run systemd-analyze verify "${unit_paths[@]}"

	# Caddy：站点块和单元附加配置在前面（站点设置那一步）写好、核对过了；这里只装 Caddyfile（内容变了才装）
	local caddy_changed=0
	if [ "$SITES_CHANGED" = 1 ] || [ "$DROPIN_CHANGED" = 1 ]; then caddy_changed=1; fi
	if [ "$DROPIN_CHANGED" = 1 ]; then
		run systemctl daemon-reload      # 附加配置改了：重载一次，caddy 重启时才读到新的
	fi
	if [ "$APPLY" != 1 ] || ! cmp -s "$src/Caddyfile" /etc/caddy/Caddyfile; then
		if [ "$APPLY" = 1 ] && [ -f /etc/caddy/Caddyfile ] && [ ! -e /etc/caddy/Caddyfile.dpkg-orig-spark ] &&
			! grep -q 'SPARK_DOMAIN\|spark_site' /etc/caddy/Caddyfile; then
			cp -p /etc/caddy/Caddyfile /etc/caddy/Caddyfile.dpkg-orig-spark
		fi
		run install -o root -g root -m 0644 "$src/Caddyfile" /etc/caddy/Caddyfile
		caddy_changed=1
	else
		say "没变：Caddyfile"
	fi

	# 找回密码网页由 Caddy 直接发（Caddyfile 的 @reset_page，根目录 $APP/cloud/web/reset）。
	# 只核对、只提示，不改权限：读不到时，不要放宽 /opt/spark 的整体权限，照 README 第 3.14 节「网页读不到」处理。
	if [ "$APPLY" = 1 ] && [ -d "$APP/cloud/web/reset" ]; then
		local f
		for f in index.html reset.js reset.css; do
			if ! runuser -u caddy -- test -r "$APP/cloud/web/reset/$f"; then
				say "警告：caddy 用户读不到 $APP/cloud/web/reset/${f}，找回密码网页会打不开（别的功能不受影响）。处理见 README 第 3.14 节「网页读不到」。"
			fi
		done
	elif [ "$APPLY" = 1 ]; then
		say "这个发布里没有 cloud/web/reset（比找回密码网页更早的发布）：/account/reset 会回 404，别的功能不受影响"
	fi

	local domain="$SITE_PRIMARY"
	if [ "$APPLY" = 1 ] && [ ! -f "$DATA/cloud.json" ]; then
		step "数据根目录还没建：服务先不起"
		say "在主机上先预览，再加 --apply（模型名换成真的；Spark Cloud 暂不处理需要转写的节目，不用给转写选项）："
		say "  $ADMIN_BIN init \\"
		say "    --domain $domain --model '<模型名>' --max-items 5"
		say "做完再跑一次：sudo $BASE/bin/spark-release switch $target --apply（开发机上再跑一次 release.sh 也一样）"
		finish
		return 0
	fi
	[ "$APPLY" = 1 ] || say "（apply 时：$DATA/cloud.json 不在就停在这里，打印 admin init 的命令）"

	step "起服务"
	run systemctl enable spark-api.service spark-worker.service spark-db-backup.timer caddy.service
	run systemctl restart spark-api.service
	run systemctl start spark-worker.service
	run systemctl start spark-db-backup.timer
	if [ "$caddy_changed" = 1 ]; then
		run systemctl restart caddy.service
	else
		run systemctl start caddy.service
	fi
	# 管理后台最后起：它起不来时 set -e 让脚本停下报错，但 worker、接口、Caddy 已经起来了
	if [ "$console" = 1 ]; then
		run systemctl enable spark-console.service
		run systemctl restart spark-console.service
	fi
	# 发信进程放在最后：它起不来（比如 SMTP 密码没放）只报警告，别的服务照常
	local mailer_ok=1
	if [ "$mailer" = 1 ]; then
		check_mailer_conf
		run systemctl enable spark-mailer.service
		if ! run systemctl restart spark-mailer.service; then
			mailer_ok=0
			say "警告：发信进程没起来，自助找回密码发不了验证码。看 journalctl -u spark-mailer-secrets -u spark-mailer -n 50"
		fi
	fi

	# 私有工作台：密钥文件不在时单元不会起（ConditionPathExists），不是错误
	if [ "$workbench" = 1 ]; then
		run systemctl enable spark-workbench.service
		if ! run systemctl restart spark-workbench.service; then
			say "警告：私有工作台进程没起来。看 journalctl -u spark-workbench -n 50"
		fi
		if [ "$APPLY" = 1 ] && [ ! -e /etc/spark/report.key ]; then
			say "提示：/etc/spark/report.key 不存在，私有工作台没启用。要开时照管理员说明 v0.5 建（root:spark-wb，0640）"
		fi
	fi

	step "核对"
	if [ "$APPLY" = 1 ]; then
		local i ok=0
		for i in 1 2 3 4 5 6 7 8 9 10; do
			if curl -fsS --max-time 5 -H "Host: ${domain}" http://127.0.0.1:8780/api/v1/health; then
				ok=1
				printf '\n'
				break
			fi
			sleep 2
		done
		[ "$ok" = 1 ] || die "接口进程 10 次都没回 health。看 journalctl -u spark-api -n 50"
		systemctl is-active spark-worker.service >/dev/null ||
			die "worker 没起来。看 journalctl -u spark-secrets -u spark-worker -n 50"
		if [ "$console" = 1 ]; then
			# 只看进程在不在：管理后台只听 127.0.0.1，经隧道才能打开页面
			systemctl is-active spark-console.service >/dev/null ||
				die "管理后台没起来。看 journalctl -u spark-console -n 50"
		fi
		[ ! -e /run/spark/secrets.env ] || say "警告：/run/spark/secrets.env 还在（worker 起来后应该删掉）。人工核对"
		if [ "$mailer" = 1 ] && [ "$mailer_ok" = 1 ]; then
			systemctl is-active spark-mailer.service >/dev/null ||
				say "警告：发信进程不在跑。看 journalctl -u spark-mailer-secrets -u spark-mailer -n 50"
			[ ! -e /run/spark/mailer.env ] || say "警告：/run/spark/mailer.env 还在（mailer 起来后应该删掉）。人工核对"
		fi
		say "现在：$(readlink "$APP")；上一个：$(readlink "$BASE/app.prev" 2>/dev/null || echo 无)"
	else
		say "将核对：本机 http://127.0.0.1:8780/api/v1/health 回 200，worker 和管理后台在跑，/run/spark/secrets.env 已删；发信进程不在跑只报警告"
	fi
	finish
}

# ------------------------------------------------------------------ set-domain
cmd_set_domain() {
	local new="" keep=() drop=() a
	while [ "$#" -gt 0 ]; do
		case "$1" in
		--apply) APPLY=1 ;;
		--keep-alias)
			[ "$#" -ge 2 ] || die "--keep-alias 后面要跟旧域名"
			keep+=("$2")
			shift
			;;
		--drop-alias)
			[ "$#" -ge 2 ] || die "--drop-alias 后面要跟旧域名"
			drop+=("$2")
			shift
			;;
		-*) die "不认识的参数 $1" ;;
		*)
			[ -z "$new" ] || die "只能给一个新域名"
			new="$1"
			;;
		esac
		shift
	done
	[ -n "$new" ] || die "要给新域名：spark-release set-domain <新域名> [--keep-alias <旧域名>]... [--drop-alias <旧域名>]... [--apply]"
	[[ $new =~ $RE_DOMAIN ]] || die "新域名要是小写域名，不带 https:// 和路径：$new"
	for a in ${keep[@]+"${keep[@]}"} ${drop[@]+"${drop[@]}"}; do
		[[ $a =~ $RE_DOMAIN ]] || die "旧域名要是小写域名：$a"
	done
	need_root
	if [ "$APPLY" = 1 ]; then
		[ -f "$SITE_ENV" ] || die "没有 ${SITE_ENV}。先跑一次 spark-release switch：它会从旧配置生成站点设置"
		read_site
	elif [ -r "$SITE_ENV" ]; then
		read_site
	else
		SITE_PRIMARY="<现在的主域名>"
		SITE_ALIASES=""
		SITE_NAME="spark"
	fi
	# 新的旧域名表：现有的加 --keep-alias 的，去掉 --drop-alias 的，去掉新域名本身。
	# 现在的主域名不会自动变成旧域名：要留着它，就写 --keep-alias <它>。
	local aliases=() x skip
	for x in $SITE_ALIASES ${keep[@]+"${keep[@]}"}; do
		skip=0
		[ "$x" != "$new" ] || skip=1
		if [ "$skip" = 0 ] && [ "${#drop[@]}" -gt 0 ] && word_in "$x" "${drop[*]}"; then skip=1; fi
		if [ "$skip" = 0 ] && [ "${#aliases[@]}" -gt 0 ] && word_in "$x" "${aliases[*]}"; then skip=1; fi
		[ "$skip" = 1 ] || aliases+=("$x")
	done
	local old_primary="$SITE_PRIMARY" old_aliases="$SITE_ALIASES" new_aliases="${aliases[*]-}"
	step "改域名：主域名 ${old_primary} → ${new}；旧域名 ${old_aliases:-（无）} → ${new_aliases:-（无）}"
	if [ "$old_primary" = "$new" ] && [ "$old_aliases" = "$new_aliases" ]; then
		say "站点设置已经是这样，不用改"
		finish
		return 0
	fi
	if [ "$old_primary" != "$new" ] && ! word_in "$old_primary" "$new_aliases"; then
		say "警告：现在的主域名 ${old_primary} 改完就不能用了（没写 --keep-alias ${old_primary}）。要两个都能用，就加上它。"
	fi

	step "写站点设置"
	SITE_PRIMARY="$new"
	SITE_ALIASES="$new_aliases"
	write_root_file "$SITE_ENV" 0644 "$(site_env_content "$SITE_PRIMARY" "$SITE_ALIASES" "$SITE_NAME" "$SITE_CONSOLE_PUBLIC")" || true
	install_site_files "$APP/cloud/deploy/Caddyfile"
	if [ "$APPLY" = 1 ] && [ ! -f "$APP/cloud/deploy/Caddyfile" ]; then
		restore_written
		die "找不到 $APP/cloud/deploy/Caddyfile：先跑 spark-release switch。站点设置已还原，服务没动"
	fi

	step "核对 Caddy 的新站点块（不过就还原，服务不动）"
	validate_caddy "$APP/cloud/deploy/Caddyfile" "$new"
	if [ "$DROPIN_CHANGED" = 1 ]; then
		run systemctl daemon-reload
	fi

	# 失败时的退路（选「失败就还原」，不选「先同步 cloud.json 再写 site.env」：后者在写 site.env 失败时 cloud.json 已经是新域名，
	# 接口进程重启就会因为两处对不上而起不来；还原的做法两边都能退回原样）
	SET_DOMAIN_SYNCED=0
	set_domain_abort() {
		say "${1}。把这一趟改过的文件还原成改之前的："
		restore_written
		run systemctl daemon-reload || true
		if [ "$SET_DOMAIN_SYNCED" = 1 ]; then
			run admin site sync-domain --domain "$old_primary" || say "警告：把 cloud.json 的 domain 改回 ${old_primary} 也失败了，人工核对 ${DATA}/cloud.json"
		fi
		die "${1}。站点设置、站点块、caddy 附加配置已还原（备份在原目录，名字带 .bak-时间戳）。服务可能已经重启了一部分：看 systemctl is-active caddy spark-api spark-mailer，不对就 sudo systemctl restart 它们。修好原因后再跑同一条命令"
	}

	step "同步 cloud.json 的 domain（接口进程要求它是主域名或旧域名之一）"
	if [ "$APPLY" != 1 ] || [ -f "$DATA/cloud.json" ]; then
		if ! run admin site sync-domain --domain "$new"; then
			set_domain_abort "同步 cloud.json 的 domain 失败"
		fi
		SET_DOMAIN_SYNCED=1
	else
		say "没有 $DATA/cloud.json：不用同步"
	fi

	step "重启 caddy、spark-api、spark-mailer、spark-console"
	local unit
	# 管理后台的公网模式按 site.env 的主域名、旧域名核对 Host（v0.3 第 d 批），改了域名也要重启它
	for unit in caddy.service spark-api.service spark-mailer.service spark-console.service; do
		if [ "$unit" = spark-mailer.service ] && [ "$APPLY" = 1 ] && [ ! -f "$MAILER_UNIT_FILE" ]; then continue; fi
		if [ "$unit" = spark-console.service ] && [ "$APPLY" = 1 ] && [ ! -f "$CONSOLE_UNIT_FILE" ]; then continue; fi
		if ! run systemctl restart "$unit"; then
			set_domain_abort "重启 ${unit} 失败"
		fi
	done

	step "核对：本机用新 Host 头访问接口"
	if [ "$APPLY" = 1 ]; then
		local i ok=0
		for i in 1 2 3 4 5 6 7 8 9 10; do
			if curl -fsS --max-time 5 -H "Host: ${new}" http://127.0.0.1:8780/api/v1/health; then
				ok=1
				printf '\n'
				break
			fi
			sleep 2
		done
		[ "$ok" = 1 ] || die "用 Host: ${new} 访问 http://127.0.0.1:8780/api/v1/health 10 次都没回 200。看 journalctl -u spark-api -n 50。要退回：spark-release set-domain ${old_primary} --apply"
		say "新域名的证书由 Caddy 在第一次有人访问时申请（要 DNS 已经指到这台主机）；从开发机核对用 change-domain.sh"
	else
		say "将核对：本机 http://127.0.0.1:8780/api/v1/health 带 Host: ${new} 回 200"
	fi
	finish
}

# ------------------------------------------------------------------ stop
cmd_stop() {
	while [ "$#" -gt 0 ]; do
		case "$1" in
		--apply) APPLY=1 ;;
		*) die "不认识的参数 $1" ;;
		esac
		shift
	done
	need_root
	step "先导出一次数据库（backup-db），再停 worker、接口进程、管理后台和发信进程（打快照之前）"
	if [ "$APPLY" != 1 ] || [ -f "$DATA/cloud.json" ]; then
		# oneshot：导出做完（或失败）才返回。失败时 set -e 让脚本停在这里，服务不停
		run systemctl start spark-db-backup.service
		if [ "$APPLY" = 1 ]; then
			say "最近的导出：$(ls -1t "$DATA/db/backup" 2>/dev/null | head -n 1)"
		fi
	else
		say "还没有数据根目录，不导出"
	fi
	run systemctl stop spark-worker.service
	run systemctl stop spark-api.service
	stop_console
	stop_mailer
	stop_workbench
	run sync
	finish
}

[ "$#" -ge 1 ] || {
	usage
	exit 2
}
sub="$1"
shift
case "$sub" in
install) cmd_install "$@" ;;
switch) cmd_switch "$@" ;;
set-domain) cmd_set_domain "$@" ;;
stop) cmd_stop "$@" ;;
-h | --help) usage ;;
*)
	usage
	exit 2
	;;
esac
