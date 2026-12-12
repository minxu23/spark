#!/usr/bin/env bash
# 本机云端环境：一条命令在本机起接口、worker、工作台、网页（console 可选），用来真实测网页和接口。
# 不连线上主机，不填任何模型钥匙，不花钱。用法见 docs/云端规格/本机云端环境.md。
#
#   local-dev.sh start [--console]   起（第一次会建库并造数据）
#   local-dev.sh stop                只停自己起的进程（按 pid 文件，且核对进程名）
#   local-dev.sh status              各进程和端口的状态
#   local-dev.sh reset               停掉并删掉 temp/cloud-local/（删之前打印路径）
#
# 规矩：只听 127.0.0.1；端口被别人占了就报错，不杀别人的进程；mailer 不起；
# 要兼容 macOS 自带的 bash 3.2。账号密码只在 temp/cloud-local/accounts.txt，不打印。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
BASE="$ROOT/temp/cloud-local"
DATA="$BASE/data"
RUN="$BASE/run"
LOGS="$BASE/logs"
DOMAIN="spark-local.test"                 # 接口按域名核对 Host；网页进程转发时写这个 Host
API_PORT="${SPARK_LOCAL_API_PORT:-18790}"
WEB_PORT="${SPARK_LOCAL_WEB_PORT:-18791}"
CONSOLE_PORT="${SPARK_LOCAL_CONSOLE_PORT:-18792}"
PY="${SPARK_LOCAL_PYTHON:-python3.15}"
RESERVED="8760 8761 8780 8781"            # 别的环境用的端口：这里不用，也不碰

say() { printf '%s\n' "$1"; }
die() { printf 'local-dev：%s\n' "$1" >&2; exit 1; }

command -v "$PY" >/dev/null 2>&1 || PY=python3
command -v lsof >/dev/null 2>&1 || die "要有 lsof（检查端口用）"

listening() { lsof -nP -iTCP:"$1" -sTCP:LISTEN >/dev/null 2>&1; }

pid_of() { [ -f "$RUN/$1.pid" ] && cat "$RUN/$1.pid" 2>/dev/null || true; }

# 进程活着，并且命令行里有我们起的标记（防 pid 被别的进程复用）
alive() {
	local pid cmd
	pid="$(pid_of "$1")"
	[ -n "$pid" ] || return 1
	cmd="$(ps -p "$pid" -o command= 2>/dev/null)" || return 1
	case "$cmd" in *"$ROOT"*) return 0 ;; *) return 1 ;; esac
}

check_port() {
	local p="$1" r
	for r in $RESERVED; do
		[ "$p" != "$r" ] || die "端口 $p 是别的环境用的，换一个（SPARK_LOCAL_*_PORT）"
	done
	if listening "$p"; then die "端口 $p 已被占用（不是本环境起的），没有动它"; fi
}

spawn() {   # spawn <名字> <命令...>：后台起，记 pid，日志放 logs/
	local name="$1"
	shift
	nohup "$@" >"$LOGS/$name.log" 2>&1 &
	echo $! >"$RUN/$name.pid"
}

wait_port() {
	local p="$1" i
	for i in $(seq 1 60); do
		listening "$p" && return 0
		sleep 0.5
	done
	return 1
}

cmd_start() {
	local with_console=0
	[ "${1:-}" != "--console" ] || with_console=1
	local n
	for n in api worker workbench web console; do
		if alive "$n"; then die "$n 已经在跑了。先 stop，或用 status 看"; fi
	done
	check_port "$API_PORT"
	check_port "$WEB_PORT"
	[ "$with_console" = 0 ] || check_port "$CONSOLE_PORT"
	mkdir -p "$RUN" "$LOGS"
	chmod 700 "$BASE"

	if [ ! -d "$DATA/db" ]; then
		say "第一次起：建数据库并造数据"
		SPARK_NO_BROWSER=1 "$PY" "$ROOT/bin/spark-cloud" admin init --data-root "$DATA" --domain "$DOMAIN" --apply >/dev/null
		SPARK_NO_BROWSER=1 "$PY" "$ROOT/cloud/dev/local-dev-seed.py" "$DATA" "$DOMAIN" "$BASE/accounts.txt"
	fi
	[ -f "$BASE/report.key" ] || { head -c 32 /dev/urandom >"$BASE/report.key"; chmod 600 "$BASE/report.key"; }

	if [ ! -f "$ROOT/web/dist-cloud/cloud.html" ]; then
		say "还没有构建网页，先构建（web/ 下 npm run build:cloud）"
		(cd "$ROOT/web" && npm run build:cloud >"$LOGS/web-build.log" 2>&1) || die "构建网页失败，看 $LOGS/web-build.log（要先在 web/ 下 npm ci）"
	fi

	export SPARK_NO_BROWSER=1 SPARK_CLOUD_DATA="$DATA" PYTHONUNBUFFERED=1
	# 接口也要读这把钥匙，否则网页显示「这台服务器尚未启用云端工作台」，订阅建议等入口不出现
	SPARK_CLOUD_REPORT_KEY_FILE="$BASE/report.key" \
		spawn api "$PY" "$ROOT/bin/spark-cloud" api --domain "$DOMAIN" --port "$API_PORT"
	# worker 要一把模型钥匙才肯起：给一个占位字符串，不是真钥匙；本环境里没有自动检查的订阅，不会联网
	SPARK_CLOUD_OPENROUTER_API_KEY="local-dev-placeholder" \
		spawn worker "$PY" "$ROOT/bin/spark-cloud" worker --model local-none
	SPARK_CLOUD_REPORT_KEY_FILE="$BASE/report.key" \
		spawn workbench "$PY" "$ROOT/bin/spark-cloud" workbench
	if [ "$with_console" = 1 ]; then
		spawn console "$PY" "$ROOT/bin/spark-cloud" console --console-port "$CONSOLE_PORT"
	fi
	SPARK_LOCAL_WEB_PORT="$WEB_PORT" SPARK_CLOUD_URL="http://127.0.0.1:$API_PORT" SPARK_LOCAL_CLOUD_DOMAIN="$DOMAIN" \
		spawn web node "$ROOT/web/local-cloud-web.mjs"

	wait_port "$API_PORT" || die "接口没起来：$(tail -n 1 "$LOGS/api.log" 2>/dev/null)。完整日志在 $LOGS/api.log"
	wait_port "$WEB_PORT" || die "网页没起来，看 $LOGS/web.log"
	say "已起："
	say "  网页      http://127.0.0.1:$WEB_PORT/cloud.html"
	say "  接口      http://127.0.0.1:$API_PORT（Host 要写 $DOMAIN）"
	[ "$with_console" = 0 ] || say "  管理后台  http://127.0.0.1:$CONSOLE_PORT"
	say "  账号      $BASE/accounts.txt（权限 0600，密码不打印）"
	say "  日志      $LOGS/"
}

cmd_stop() {
	local n pid i
	for n in web console workbench worker api; do
		if alive "$n"; then
			pid="$(pid_of "$n")"
			kill "$pid" 2>/dev/null || true
			for i in $(seq 1 20); do
				kill -0 "$pid" 2>/dev/null || break
				sleep 0.5
			done
			if kill -0 "$pid" 2>/dev/null; then say "$n（pid $pid）10 秒还没退出，没有强杀。自己看一下"; else say "已停 $n"; fi
		else
			say "$n 没在跑"
		fi
		[ -f "$RUN/$n.pid" ] && { alive "$n" || rm -f "$RUN/$n.pid"; }
	done
	return 0
}

cmd_status() {
	local n pid port st
	for n in api worker workbench web console; do
		port=""
		case "$n" in api) port="$API_PORT" ;; web) port="$WEB_PORT" ;; console) port="$CONSOLE_PORT" ;; esac
		pid="$(pid_of "$n")"
		if alive "$n"; then
			st="在跑（pid $pid）"
			[ -z "$port" ] || { listening "$port" && st="$st，端口 $port 在听" || st="$st，端口 $port 没在听"; }
		else
			st="没在跑"
			if [ -n "$port" ] && listening "$port"; then st="$st（端口 $port 被别的进程占着）"; fi
		fi
		printf '%-10s %s\n' "$n" "$st"
	done
	if [ -d "$DATA" ]; then say "数据目录 $DATA"; else say "还没有数据目录（start 会建）"; fi
}

cmd_reset() {
	cmd_stop
	[ "$BASE" = "$ROOT/temp/cloud-local" ] || die "数据目录路径不对，不删"
	[ ! -L "$BASE" ] || die "$BASE 是符号链接，不删"
	[ -e "$BASE" ] || { say "没有 $BASE，不用删"; return 0; }
	say "删除：$BASE"
	rm -rf -- "$BASE"
	say "已删。start 会重新建库并造数据"
}

case "${1:-}" in
	start) shift; cmd_start "$@" ;;
	stop) cmd_stop ;;
	status) cmd_status ;;
	reset) cmd_reset ;;
	*) die "用法：local-dev.sh start [--console] | stop | status | reset" ;;
esac
