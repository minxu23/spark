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
#       装 fetch-secrets、backup-db、spark-release、八个 systemd 单元、Caddyfile（内容变了才装）→
#       数据根目录建好了就起服务，没建就停在这里，打印 admin init 的命令。
#       管理后台（spark-console）跟 worker 一起停；起服务时最后起它（它起不来，worker 也已经起来了，脚本仍报错）。
#       目标发布里没有 spark-console.service（第 2 步第 9 批以前的发布）：停掉并 disable 它，单元文件留着不删。
#       发信进程（spark-mailer，发邮件那一批）也跟 worker 一起停；起服务时放在最后，它起不来只报警告，
#       不让脚本停下（自助找回密码不是主要功能）。目标发布里没有它：停掉并 disable，单元文件留着不删。
#       有单元被 mask 了（systemctl mask，/etc/systemd/system/<单元> 是指向 /dev/null 的链接）：
#       停下报错，什么都不停、不装（装单元会悄悄盖掉 mask）。
#       目标就是现在的发布时：不动链接，只把文件装齐、把服务起来（第一次 admin init 之后用）。
#       数据库迁移：目标发布多了迁移文件 → 要 --after-snapshot（release.sh 先停服务、打快照再传它）；
#       目标发布少了迁移文件（库已经被新代码迁过）→ 拒绝：旧代码遇到更新的库起不来。
#       只有两条路：恢复升级前的数据库导出（或数据盘快照），或者留在新代码上（README「回滚」）。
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
UNITS="spark-api.service spark-worker.service spark-console.service spark-secrets.service spark-db-backup.service spark-db-backup.timer spark-mailer.service spark-mailer-secrets.service"
# 后来才有的单元（管理后台：第 2 步第 9 批；发信进程：发邮件那一批）。回滚到更早的发布时，发布里没有它们：
# 不装，停掉并 disable
OPTIONAL_UNITS="spark-console.service spark-mailer.service spark-mailer-secrets.service"
MARKER=".spark-installed"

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
  spark-release stop [--apply]
EOF
}

check_short() {
	local re='^[0-9a-f]{12}$'
	[[ $1 =~ $re ]] || die "发布要写成提交号的前 12 位（小写十六进制），收到：$1"
}

admin() {
	(cd / && runuser -u spark -- "$APP/venv/bin/python" "$APP/bin/spark-cloud" admin --data-root "$DATA" "$@")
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

is_optional_unit() {
	case " $OPTIONAL_UNITS " in *" $1 "*) return 0 ;; esac
	return 1
}

domain_from_caddy_dropin() {
	local f=/etc/systemd/system/caddy.service.d/spark.conf
	[ -f "$f" ] || return 0
	sed -n 's/^Environment=SPARK_DOMAIN=//p' "$f" | tail -n 1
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

	step "装脚本、systemd 单元、Caddyfile（内容变了才装）"
	local src="$APP/cloud/deploy"
	install_if_changed "$src/fetch-secrets" "$BASE/bin/fetch-secrets" 0755 || say "没变：fetch-secrets"
	install_if_changed "$src/backup-db" "$BASE/bin/backup-db" 0755 || say "没变：backup-db"
	install_if_changed "$src/scripts/host-release.sh" "$BASE/bin/spark-release" 0755 || say "没变：spark-release"
	local units_changed=0 u console=1 mailer=1 present_units=""
	for u in $UNITS; do
		if [ "$APPLY" = 1 ] && [ ! -f "$src/$u" ] && is_optional_unit "$u"; then
			say "这个发布里没有 ${u}（比这个单元更早的发布）：不装，停掉并 disable"
			[ "$u" != spark-console.service ] || console=0
			[ "$u" != spark-mailer.service ] || mailer=0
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
	if [ "$units_changed" = 1 ]; then
		run systemctl daemon-reload
	fi
	local unit_paths=()
	for u in $present_units; do unit_paths+=("/etc/systemd/system/$u"); done
	run systemd-analyze verify "${unit_paths[@]}"

	local caddy_changed=0 domain
	domain="$(domain_from_caddy_dropin)"
	if [ "$APPLY" = 1 ]; then
		[ -n "$domain" ] || die "Caddy 的单元附加配置里没有 SPARK_DOMAIN：先跑 host-install.sh"
	else
		domain="${domain:-<域名>}"
	fi
	if [ "$APPLY" != 1 ] || ! cmp -s "$src/Caddyfile" /etc/caddy/Caddyfile; then
		# 先用 caddy 用户核对新文件，再装（root 跑 validate 会以 root 建日志文件，之后 caddy 写不进去）
		run runuser -u caddy -- env SPARK_DOMAIN="$domain" caddy validate --config "$src/Caddyfile" --adapter caddyfile
		if [ "$APPLY" = 1 ] && [ -f /etc/caddy/Caddyfile ] && [ ! -e /etc/caddy/Caddyfile.dpkg-orig-spark ] &&
			! grep -q 'SPARK_DOMAIN' /etc/caddy/Caddyfile; then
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
				say "警告：caddy 用户读不到 $APP/cloud/web/reset/$f，找回密码网页会打不开（别的功能不受影响）。处理见 README 第 3.14 节「网页读不到」。"
			fi
		done
	elif [ "$APPLY" = 1 ]; then
		say "这个发布里没有 cloud/web/reset（比找回密码网页更早的发布）：/account/reset 会回 404，别的功能不受影响"
	fi

	if [ "$APPLY" = 1 ] && [ ! -f "$DATA/cloud.json" ]; then
		step "数据根目录还没建：服务先不起"
		say "在主机上先预览，再加 --apply（模型名换成真的；Spark Cloud 暂不处理需要转写的节目，不用给转写选项）："
		say "  cd / && sudo -u spark $APP/venv/bin/python $APP/bin/spark-cloud admin --data-root $DATA init \\"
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
stop) cmd_stop "$@" ;;
-h | --help) usage ;;
*)
	usage
	exit 2
	;;
esac
