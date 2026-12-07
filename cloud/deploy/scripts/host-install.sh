#!/usr/bin/env bash
# 主机的首次安装（云端第 1 步方案 9.2 节第 10、13、14、19 步）。在主机上用 root 跑。
#
#   sudo bash ~/spark-deploy/host-install.sh --domain <域名> [--deploy-name <部署名>] --data-device <数据盘设备> \
#       [--upstream-dns <IP>] [--python-sha256 <SHA-256>] [--python-version 3.15.2] [--apply]
#
# 跟云厂商无关：只假设是 Debian 系 Linux 加 systemd。不调 gcloud，不连元数据服务器。
# 云厂商相关的值从参数给：数据盘的设备路径（GCE 上是 /dev/disk/by-id/google-spark-data）、
# systemd-resolved 的上游 DNS（GCE 上是 169.254.169.254；不给就用主机 DHCP 拿到的 DNS）。
# gcp/release.sh 把这个脚本和 host-release.sh 一起传到主机的 ~/spark-deploy/，并打印带好参数的命令。
#
# 做的事（每一项都先看，已经是这样就跳过；能重复跑）：
#   1. 系统更新；装 ffmpeg、caddy、sqlite3、systemd-resolved 和编译 Python 要的包
#   2. 时区 Europe/London
#   3. systemd-resolved：worker 单元挡了内网和链路本地地址，它只问 127.0.0.53（见 spark-worker.service
#      的注释）。给了 --upstream-dns 就把它写成 systemd-resolved 的上游
#   4. Python：从 python.org 下载源码，核对 SHA-256，编译装到 /opt/python3.15（make altinstall，
#      不碰系统的 python3）。已经装了同一个版本就跳过，这时不用给 --python-sha256
#   5. 系统用户 spark（不能登录）
#   6. 数据盘（--data-device）。完全空白才格式化成 ext4；已有 ext4 就跳过；
#      有别的东西（分区表、别的文件系统）就停下。按 UUID 写进 /etc/fstab，挂到 /mnt/spark，归 spark，0700
#   7. 目录 /opt/spark、/opt/spark/releases、/opt/spark/bin、/etc/spark（root 0700；建管理后台两步验证的钥匙
#      console-totp.key，root:spark 0640，已有不覆盖；放钥匙文件 keys.env、
#      发信密码文件 mailer.env、发信服务器配置 mailer.conf 用；后两者本脚本不建、不写真实值）；
#      装 /opt/spark/bin/spark-release
#   8. 站点设置 /etc/spark/site.env（root 0644，不保密：SPARK_CLOUD_DOMAIN、SPARK_CLOUD_DOMAIN_ALIASES、SPARK_DEPLOY_NAME）；
#      已有就不改（换域名用 spark-release set-domain）。Caddy：日志目录；单元附加配置有 EnvironmentFile（读 site.env）和 Environment=SPARK_DOMAIN（兼容回滚），清掉 ExecReload
#
# 不做的：装发布、切换、起服务。这些由 spark-release（host-release.sh）做，release.sh 会调它。
# 也不装 Google 的 Ops Agent（把日志送进 Cloud Logging，告警要用）：本脚本跟云厂商无关，官方安装脚本要从网上
# 下载直接跑、没法核对 SHA-256。由管理员本人照 README「告警」一节装。

set -euo pipefail
umask 022
SCRIPT_NAME="host-install"
HERE="$(cd "$(dirname -- "$0")" && pwd -P)"

APPLY=0
SITE_DOMAIN=""
DEPLOY_NAME="spark"
SITE_ENV="/etc/spark/site.env"
PY_VER="3.15.2"
PY_SHA=""
DATA_DEV=""
UPSTREAM_DNS=""
MNT="/mnt/spark"
PY_PREFIX="/opt/python3.15"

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
plan() {
	printf '将执行（apply 时先看，已经是这样就跳过）：'
	show_cmd "$@"
}
# 写一个 root 的小配置文件。内容一样就跳过。返回 0 表示改了，1 表示没改。
write_file() {
	local path="$1" mode="$2" content="$3" tmp
	if [ "$APPLY" != 1 ]; then
		say "将写 ${path}（root:root ${mode}），内容："
		printf '%s' "$content" | sed -e 's/^/    /'
		return 0
	fi
	if [ -f "$path" ] && [ "$(cat -- "$path")" = "$(printf '%s' "$content")" ]; then
		say "已是这样：$path"
		return 1
	fi
	tmp="$(mktemp "$path.XXXXXX")"
	printf '%s' "$content" >"$tmp"
	chmod "$mode" "$tmp"
	chown 0:0 "$tmp"
	mv -f -- "$tmp" "$path"
	say "已写：$path"
	return 0
}

usage() {
	cat <<'EOF'
用法：sudo bash host-install.sh --domain <域名> [--deploy-name <部署名>] [--python-sha256 <SHA-256>] [--python-version <版本>] [--apply]
  --domain <域名>           对外域名，写进站点设置 /etc/spark/site.env（已有 site.env 就不改）
  --deploy-name <部署名>    部署名（默认 spark），写进 site.env；密钥名按它拼（要跟配置里的 SPARK_NAME 一样）
  --data-device <路径>      数据盘的设备路径，最好用 /dev/disk/by-id/ 下的名字（各家云的写法见 README）
  --upstream-dns <IP>       systemd-resolved 的上游 DNS（各家云的值见 README）。不给就用 DHCP 拿到的
  --python-sha256 <值>      Python 源码包的 SHA-256，从 python.org 这个版本的发布页抄（要编译 Python 时必填）
  --python-version <版本>   默认 3.15.2，跟开发机一致
  --apply                   真的执行（不加只预览）
EOF
}

while [ "$#" -gt 0 ]; do
	case "$1" in
	--apply) APPLY=1 ;;
	--domain)
		[ "$#" -ge 2 ] || die "--domain 后面要跟域名"
		SITE_DOMAIN="$2"
		shift
		;;
	--deploy-name)
		[ "$#" -ge 2 ] || die "--deploy-name 后面要跟部署名"
		DEPLOY_NAME="$2"
		shift
		;;
	--python-sha256)
		[ "$#" -ge 2 ] || die "--python-sha256 后面要跟值"
		PY_SHA="$2"
		shift
		;;
	--data-device)
		[ "$#" -ge 2 ] || die "--data-device 后面要跟设备路径"
		DATA_DEV="$2"
		shift
		;;
	--upstream-dns)
		[ "$#" -ge 2 ] || die "--upstream-dns 后面要跟 IP"
		UPSTREAM_DNS="$2"
		shift
		;;
	--python-version)
		[ "$#" -ge 2 ] || die "--python-version 后面要跟版本"
		PY_VER="$2"
		shift
		;;
	-h | --help)
		usage
		exit 0
		;;
	*) die "不认识的参数 ${1}（--help 看用法）" ;;
	esac
	shift
done

re='^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}$'
[[ $SITE_DOMAIN =~ $re ]] || die "--domain 要是小写域名，不带 https:// 和路径"
re='^[a-z][a-z0-9-]{1,25}[a-z0-9]$'
[[ $DEPLOY_NAME =~ $re ]] || die "--deploy-name 要是 3 到 27 个字符：小写字母开头，只有小写字母、数字、连字符，不以连字符结尾"
re='^/dev/[A-Za-z0-9/._:-]+$'
if [ -n "$DATA_DEV" ]; then
	[[ $DATA_DEV =~ $re ]] && [[ $DATA_DEV != *..* ]] || die "--data-device 要是 /dev/ 下的路径"
fi
if [ -n "$UPSTREAM_DNS" ]; then
	re='^([0-9]{1,3}\.){3}[0-9]{1,3}$'
	[[ $UPSTREAM_DNS =~ $re ]] || die "--upstream-dns 要是一个 IPv4 地址"
fi
re='^3\.[0-9]+\.[0-9]+$'
[[ $PY_VER =~ $re ]] || die "--python-version 要写成 3.x.y"
PY_MINOR="${PY_VER%.*}"
[ "$PY_MINOR" = "3.15" ] || die "units 和 spark-release 用的是 ${PY_PREFIX}/bin/python3.15，版本要是 3.15.x"
if [ -n "$PY_SHA" ]; then
	re='^[0-9a-f]{64}$'
	[[ $PY_SHA =~ $re ]] || die "--python-sha256 要是 64 位小写十六进制"
fi
if [ "$APPLY" = 1 ]; then
	[ "$(id -u)" = 0 ] || die "要用 root 跑：sudo bash $0 …"
	. /etc/os-release
	[ "${ID:-}" = debian ] || die "只在 Debian 上装过（现在是 ${ID:-未知}）"
	say "模式：执行（--apply）"
else
	say "模式：只预览。下面的命令一条都没有执行。核对无误后加 --apply 再跑一遍"
fi
export DEBIAN_FRONTEND=noninteractive

# ------------------------------------------------------------------ 1. 软件包
step "1. 系统更新，装软件包"
PKGS="ffmpeg caddy sqlite3 ca-certificates curl systemd-resolved util-linux build-essential pkg-config libssl-dev libsqlite3-dev libffi-dev zlib1g-dev libbz2-dev liblzma-dev libreadline-dev libncurses-dev uuid-dev libgdbm-dev libzstd-dev libexpat1-dev"
run apt-get update
run apt-get -y -o Dpkg::Options::=--force-confold upgrade
missing=""
if [ "$APPLY" = 1 ]; then
	for p in $PKGS; do
		if [ "$(dpkg-query -W -f='${Status}' "$p" 2>/dev/null || true)" != "install ok installed" ]; then
			missing="$missing $p"
		fi
	done
	if [ -n "$missing" ]; then
		# shellcheck disable=SC2086
		run apt-get install -y --no-install-recommends $missing
	else
		say "都已装好"
	fi
else
	# shellcheck disable=SC2086
	plan apt-get install -y --no-install-recommends $PKGS
fi

# ------------------------------------------------------------------ 2. 时区
step "2. 时区 Europe/London"
if [ "$APPLY" = 1 ] && [ "$(timedatectl show -p Timezone --value 2>/dev/null || true)" = "Europe/London" ]; then
	say "已是 Europe/London"
elif [ "$APPLY" = 1 ]; then
	run timedatectl set-timezone Europe/London
else
	plan timedatectl set-timezone Europe/London
fi

# ------------------------------------------------------------------ 3. DNS
step "3. systemd-resolved（worker 只问 127.0.0.53）"
install_dir() {
	if [ "$APPLY" = 1 ] && [ -d "$1" ]; then return 0; fi
	run install -d -o root -g root -m 0755 "$1"
}
# 关掉 LLMNR 和 mDNS：它们听 0.0.0.0，worker 能经 127.0.0.2 连到（见 spark-worker.service）
resolved_conf="# Spark（host-install.sh 写的）
[Resolve]
LLMNR=no
MulticastDNS=no
"
if [ -n "$UPSTREAM_DNS" ]; then
	resolved_conf="${resolved_conf}DNS=${UPSTREAM_DNS}
"
else
	say "没给 --upstream-dns：systemd-resolved 用主机 DHCP 拿到的 DNS"
fi
install_dir /etc/systemd/resolved.conf.d
if write_file /etc/systemd/resolved.conf.d/spark.conf 0644 "$resolved_conf"; then
	run systemctl restart systemd-resolved
fi
run systemctl enable --now systemd-resolved
if [ "$APPLY" = 1 ]; then
	[ -f /run/systemd/resolve/stub-resolv.conf ] ||
		die "没有 /run/systemd/resolve/stub-resolv.conf：systemd-resolved 没起来，worker 单元会起不来"
	say "systemd-resolved 在跑"
fi

# ------------------------------------------------------------------ 4. Python
step "4. Python ${PY_VER}（装到 ${PY_PREFIX}）"
PY_BIN="${PY_PREFIX}/bin/python3.15"
if [ "$APPLY" = 1 ] && [ -x "$PY_BIN" ] && [ "$("$PY_BIN" -V 2>&1)" = "Python ${PY_VER}" ]; then
	say "已装：$("$PY_BIN" -V 2>&1)"
else
	if [ -z "$PY_SHA" ]; then
		if [ "$APPLY" = 1 ]; then
			die "要编译 Python，得给 --python-sha256（从 python.org 这个版本发布页的 Files 表里抄 Python-${PY_VER}.tgz 的 SHA-256）"
		fi
		say "（apply 时要给 --python-sha256；已经装了同一个版本就不用）"
		PY_SHA="<SHA-256>"
	fi
	BUILD="/var/tmp/spark-python-build"
	TGZ="$BUILD/Python-${PY_VER}.tgz"
	say "警告：编译要 20 到 40 分钟。"
	if [ "$APPLY" = 1 ]; then
		rm -rf -- "$BUILD"
		install -d -o root -g root -m 0700 "$BUILD"
	else
		plan install -d -o root -g root -m 0700 "$BUILD"
	fi
	run curl -fsSL --proto '=https' --tlsv1.2 -o "$TGZ" "https://www.python.org/ftp/python/${PY_VER}/Python-${PY_VER}.tgz"
	if [ "$APPLY" = 1 ]; then
		got="$(sha256sum -- "$TGZ" | cut -d ' ' -f 1)"
		[ "$got" = "$PY_SHA" ] || die "Python 源码包的 SHA-256 对不上（算出来 ${got}）。不编译"
		say "SHA-256 核对一致"
	else
		say "将核对：sha256sum $TGZ 要等于 $PY_SHA"
	fi
	run tar -xzf "$TGZ" -C "$BUILD"
	SRC="$BUILD/Python-${PY_VER}"
	run sh -c "cd '$SRC' && ./configure --prefix='$PY_PREFIX' --enable-optimizations --with-lto --with-ensurepip=install"
	run sh -c "cd '$SRC' && make -j\"\$(nproc)\""
	run sh -c "cd '$SRC' && make altinstall"
	run "$PY_BIN" -c 'import ssl, sqlite3, ctypes, lzma, bz2, zlib, decimal, uuid, readline; print(ssl.OPENSSL_VERSION, "SQLite", sqlite3.sqlite_version)'
	if [ "$APPLY" = 1 ]; then rm -rf -- "$BUILD"; fi
fi

# ------------------------------------------------------------------ 5. 用户
step "5. 系统用户 spark"
if [ "$APPLY" = 1 ] && id -u spark >/dev/null 2>&1; then
	say "已有：spark"
elif [ "$APPLY" = 1 ]; then
	run useradd --system --user-group --home-dir /nonexistent --no-create-home --shell /usr/sbin/nologin spark
else
	plan useradd --system --user-group --home-dir /nonexistent --no-create-home --shell /usr/sbin/nologin spark
fi

# ------------------------------------------------------------------ 6. 数据盘
step "6. 数据盘 → ${MNT}"
if [ "$APPLY" = 1 ] && mountpoint -q "$MNT"; then
	say "${MNT} 已经挂着一块盘，不碰数据盘"
	uuid="$(findmnt -n -o UUID --target "$MNT")"
	re='^[0-9a-fA-F-]{36}$'
	[[ $uuid =~ $re ]] || die "读不到 ${MNT} 上那块盘的 UUID。人工核对"
elif [ "$APPLY" = 1 ]; then
	[ -n "$DATA_DEV" ] || die "要给 --data-device（数据盘的设备路径）"
	[ -b "$DATA_DEV" ] || die "没有 ${DATA_DEV}：数据盘没挂到主机上"
	# 已经挂在别处的设备、系统盘（或它的分区）一律不碰
	real_dev="$(readlink -f -- "$DATA_DEV")"
	if [ -n "$(lsblk -n -r -o MOUNTPOINT -- "$real_dev" | sed '/^$/d')" ]; then
		die "${DATA_DEV}（${real_dev}）或它的分区已经挂在别处了。不碰它，请核对 --data-device"
	fi
	root_src="$(findmnt -n -o SOURCE /)"
	root_disk="$(lsblk -n -d -o PKNAME -- "$root_src" 2>/dev/null || true)"
	if [ "$real_dev" = "$(readlink -f -- "$root_src")" ] || { [ -n "$root_disk" ] && [ "$real_dev" = "/dev/$root_disk" ]; }; then
		die "${DATA_DEV} 是系统盘。不碰它，请核对 --data-device"
	fi
	# 探测要成功才算数：wipefs 失败、blkid 回 0 和 2 以外的码（读盘出错之类），一律停下，不当成空白盘
	sigs="$(wipefs --no-act --noheadings -- "$real_dev")" || die "wipefs 读不了 ${real_dev}，不格式化"
	set +e
	fstype="$(blkid -p -s TYPE -o value -- "$real_dev")"
	blkid_rc=$?
	set -e
	case "$blkid_rc" in
	0 | 2) ;;
	*) die "blkid 读 ${real_dev} 出错（退出码 ${blkid_rc}），不格式化" ;;
	esac
	parts="$(lsblk -n -r -o NAME -- "$real_dev")" || die "lsblk 读不了 ${real_dev}，不格式化"
	if [ -z "$sigs" ] && [ "$blkid_rc" = 2 ] && [ -z "$fstype" ] && [ "$(printf '%s\n' "$parts" | sed '/^$/d' | wc -l | tr -d ' ')" = 1 ]; then
		say "警告：数据盘是空白的，下面格式化成 ext4。"
		run mkfs.ext4 -m 0 -E lazy_itable_init=0,lazy_journal_init=0,discard "$real_dev"
	elif [ "$fstype" = ext4 ]; then
		say "已经是 ext4，不格式化"
	else
		die "数据盘上已有别的东西（${fstype:-分区表或别的签名}），不格式化。人工核对"
	fi
	uuid="$(blkid -p -s UUID -o value -- "$real_dev")"
	re='^[0-9a-fA-F-]{36}$'
	[[ $uuid =~ $re ]] || die "读不到数据盘的 UUID"
else
	say "（apply 时先看：${MNT} 已挂上就不碰；完全空白才格式化；已有 ext4 跳过；有别的东西就停下）"
	DATA_DEV="${DATA_DEV:-<数据盘设备>}"
	plan mkfs.ext4 -m 0 -E lazy_itable_init=0,lazy_journal_init=0,discard "$DATA_DEV"
	uuid="<数据盘的UUID>"
fi
if [ "$APPLY" = 1 ] && [ -d "$MNT" ]; then
	say "已有挂载点：$MNT"
else
	# 挂载点本身 000：盘没挂上时谁也写不进去
	run install -d -o root -g root -m 000 "$MNT"
fi
FSTAB_LINE="UUID=${uuid} ${MNT} ext4 defaults,nofail,nodev,nosuid,noexec,discard 0 2"
if [ "$APPLY" = 1 ] && grep -Eq "^[^#]*[[:space:]]${MNT}[[:space:]]" /etc/fstab; then
	grep -Fq "UUID=${uuid} " /etc/fstab || die "/etc/fstab 里 ${MNT} 那一行的 UUID 不是这块数据盘的。人工核对"
	say "/etc/fstab 里已有 ${MNT}"
elif [ "$APPLY" = 1 ]; then
	[ -e /etc/fstab.spark-orig ] || cp -p /etc/fstab /etc/fstab.spark-orig
	say "执行：在 /etc/fstab 末尾加一行：$FSTAB_LINE"
	printf '%s\n' "$FSTAB_LINE" >>/etc/fstab
	run systemctl daemon-reload
else
	say "将在 /etc/fstab 末尾加一行（已有 ${MNT} 就跳过）：$FSTAB_LINE"
fi
if [ "$APPLY" = 1 ] && mountpoint -q "$MNT"; then
	say "已挂上：$MNT"
elif [ "$APPLY" = 1 ]; then
	run mount "$MNT"
else
	plan mount "$MNT"
fi
if [ "$APPLY" = 1 ]; then
	mountpoint -q "$MNT" || die "$MNT 没挂上"
	[ "$(findmnt -n -o UUID --target "$MNT")" = "$uuid" ] || die "$MNT 挂的不是这块数据盘"
	if [ "$(stat -c '%U:%G %a' "$MNT")" = "spark:spark 700" ]; then
		say "已是 spark:spark 0700"
	else
		run chown spark:spark "$MNT"
		run chmod 0700 "$MNT"
	fi
else
	plan chown spark:spark "$MNT"
	plan chmod 0700 "$MNT"
fi

# ------------------------------------------------------------------ 7. 目录和 spark-release
step "7. /opt/spark 和 spark-release"
for d in /opt/spark /opt/spark/releases /opt/spark/bin; do
	install_dir "$d"
done
# 放钥匙文件 keys.env 的目录（不用 Secret Manager 时）。只有 root 能进。
if [ "$APPLY" = 1 ] && [ -d /etc/spark ]; then
	say "已有：/etc/spark"
	run chmod 0700 /etc/spark
else
	run install -d -o root -g root -m 0700 /etc/spark
fi
# 管理后台两步验证的加密钥匙（v0.3 第 d 批，方案 6a.5）：root:spark 0640，管理后台经 LoadCredential 读。
# 已有就只改属主和权限，绝不覆盖（覆盖了，库里存的动态码密钥全都解不开）。spark-release switch 也会补建。
TOTP_KEY=/etc/spark/console-totp.key
if [ "$APPLY" = 1 ]; then
	if [ -L "$TOTP_KEY" ]; then
		die "$TOTP_KEY 是符号链接：不用它。人工核对后删掉，再跑一次"
	elif [ -f "$TOTP_KEY" ]; then
		say "已有：$TOTP_KEY（内容不动）"
		run chown root:spark "$TOTP_KEY"
		run chmod 0640 "$TOTP_KEY"
	else
		totp_tmp="$(mktemp "$TOTP_KEY.XXXXXX")"
		chmod 0600 "$totp_tmp"
		head -c 32 /dev/urandom | base64 | tr -d '\n' >"$totp_tmp"
		printf '\n' >>"$totp_tmp"
		run install -o root -g spark -m 0640 "$totp_tmp" "$TOTP_KEY"
		rm -f -- "$totp_tmp"
	fi
else
	plan install -o root -g spark -m 0640 '<32 字节随机数，一行 Base64>' "$TOTP_KEY"
fi
SRC_RELEASE="$HERE/host-release.sh"
[ -f "$SRC_RELEASE" ] || die "找不到 ${SRC_RELEASE}（它跟本脚本放在同一个目录）"
if [ "$APPLY" = 1 ] && [ -f /opt/spark/bin/spark-release ] && cmp -s "$SRC_RELEASE" /opt/spark/bin/spark-release; then
	say "已装：/opt/spark/bin/spark-release"
else
	run install -o root -g root -m 0755 "$SRC_RELEASE" /opt/spark/bin/spark-release
fi

# ------------------------------------------------------------------ 8. Caddy
# 附加配置里 Environment=SPARK_DOMAIN 用的域名：site.env 已经有，就取它里面的主域名（重跑时 --domain 不能把它改掉；
# 要换域名用 spark-release set-domain）；没有 site.env 才用 --domain。用法：dropin_domain <site.env 路径> <--domain 的值>
dropin_domain() {
	local v=""
	if [ -f "$1" ]; then
		v="$(sed -n 's/^SPARK_CLOUD_DOMAIN=//p' "$1" | tail -n 1)"
	fi
	printf '%s' "${v:-$2}"
}

step "8. 站点设置 /etc/spark/site.env，Caddy 的日志目录和附加配置"
DROPIN_DOMAIN="$(dropin_domain "$SITE_ENV" "$SITE_DOMAIN")"
SITE_CONTENT="# Spark 站点设置（host-install.sh 写的初始值；以后用 spark-release set-domain 改，不要手改）。不保密。
SPARK_CLOUD_DOMAIN=${SITE_DOMAIN}
SPARK_CLOUD_DOMAIN_ALIASES=
SPARK_DEPLOY_NAME=${DEPLOY_NAME}
"
if [ "$APPLY" = 1 ] && [ -e "$SITE_ENV" ]; then
	say "已有：${SITE_ENV}，不改（换域名用 spark-release set-domain）"
	if ! grep -Fxq "SPARK_CLOUD_DOMAIN=${SITE_DOMAIN}" "$SITE_ENV"; then
		say "警告：$SITE_ENV 里的主域名跟这次的 --domain ${SITE_DOMAIN} 不一样。以 $SITE_ENV 为准（附加配置里的 SPARK_DOMAIN 也取它）；要换域名用 spark-release set-domain"
	fi
	if ! grep -Fxq "SPARK_DEPLOY_NAME=${DEPLOY_NAME}" "$SITE_ENV"; then
		say "警告：$SITE_ENV 里的部署名跟这次的 --deploy-name ${DEPLOY_NAME} 不一样。密钥名按 site.env 里的部署名拼；核对配置里的 SPARK_NAME"
	fi
else
	write_file "$SITE_ENV" 0644 "$SITE_CONTENT" || true
fi
if [ "$APPLY" = 1 ] && [ -d /var/log/caddy ]; then
	say "已有：/var/log/caddy"
else
	run install -d -o caddy -g caddy -m 0750 /var/log/caddy
fi
install_dir /etc/systemd/system/caddy.service.d
# 附加配置：EnvironmentFile（读 site.env）、Environment=SPARK_DOMAIN（兼容 v0.1.1 的 Caddyfile，回滚用；跟 spark-release 写的逐行一样）、ExecReload=。
# ExecReload= 清空：Caddyfile 关了管理接口，reload 用不了，改配置一律 restart
if write_file /etc/systemd/system/caddy.service.d/spark.conf 0644 "[Service]
EnvironmentFile=-${SITE_ENV}
Environment=SPARK_DOMAIN=${DROPIN_DOMAIN}
ExecReload=
"; then
	run systemctl daemon-reload
fi

step "首次安装做完了"
say "回到开发机，再跑一次 gcp/release.sh --apply <提交>：它会装发布、放 Caddyfile 和 systemd 单元。"
say "（不用 gcp/release.sh 时：把发布包传到主机，跑 sudo spark-release install 和 switch，见 spark-release --help。）"
say "第一次切换时数据根目录还没建，服务先不起；照它打印的命令跑 admin init，再切换一次。"
say "钥匙：用 Secret Manager，或者【管理员本人】把钥匙写进 /etc/spark/keys.env（README「钥匙的两种来源」）。"
say "发信（忘记密码的验证码）：SMTP 密码放 Secret Manager 的 <部署名>-smtp-password，或者【管理员本人】写进 /etc/spark/mailer.env（README「发信」）。"
if [ "$APPLY" = 1 ] && [ ! -e /etc/spark/mailer.conf ]; then
	say "发信服务器（host、端口、用户名）：/etc/spark/mailer.conf 还不存在。要开自助找回密码时，【管理员本人】照 cloud/deploy/mailer.conf.example 建（root 所有，0644 或 0640；本脚本不写真实值）。"
else
	say "发信服务器（host、端口、用户名）：【管理员本人】照 cloud/deploy/mailer.conf.example 写 /etc/spark/mailer.conf（root 所有，0644 或 0640；本脚本不写真实值）。"
fi
if [ "$APPLY" != 1 ]; then
	say ""
	say "以上只是预览，什么都没有执行。核对无误后加 --apply 再跑。"
fi
