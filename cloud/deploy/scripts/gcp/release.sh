#!/usr/bin/env bash
# 打包、上传、装好并切换到一个发布（云端第 1 步方案 9.2 节第 15 步、9.3 节）。在开发机上跑。
#
#   cloud/deploy/scripts/gcp/release.sh [--apply] [--config <路径>] [--no-switch] <提交>
#
# 步骤：
#   1. 用 make-release.sh 打包（git archive，只打已提交的内容），放在仓库外面的
#      ~/.cache/spark-cloud/releases/（或 ${SPARK_RELEASE_DIR}）。包已经在就不重打。
#   2. 问主机：这个发布装过没有、主机做过首次安装没有、现在跑的是哪个发布。
#   3. 没装过：把包和两个主机脚本（从包里取出来，跟这个发布一致）传到主机的 ~/spark-deploy/。
#   4. 主机还没做首次安装：打印首次安装的命令，停下。
#   5. 在主机上装这个发布（解包、建虚拟环境、装依赖）。还不切换，正在跑的服务不受影响。
#      主机上核对包的 SHA-256 跟这里算的一样。
#   6. 切换（加 --no-switch 就停在第 5 步）：
#      - 这个发布有新的数据库迁移：主机上先导出一次数据库（backup-db），再停三个服务（worker、接口、管理后台），打一个数据盘快照 spark-data-before-<提交号前12位>，再切换。
#      - 没有新迁移：直接切换（主机上先停 worker，当前这一条做完才退）。
#   7. 主机上的 /opt/spark/bin/spark-release 跟这个发布里的 host-release.sh 不一样（第 2 步第 9 批）：
#      第 6 步是旧的 spark-release 跑的，它会顺手装上新版本，但它不认识新加的单元（比如 spark-console）。
#      这时对同一个发布再跑一次切换：目标就是现在的发布，只装文件、起服务，不改链接、不碰迁移。
#
# 不删除任何云资源。快照已有同名的就不再打。

set -euo pipefail
SCRIPT_NAME="release"
HERE="$(cd "$(dirname -- "$0")" && pwd -P)"
# shellcheck source=../common.sh
. "$HERE/../common.sh"
# shellcheck source=gcp.sh
. "$HERE/gcp.sh"

usage() {
	cat <<'EOF'
用法：release.sh [--apply] [--config <路径>] [--no-switch] <提交>
  <提交>         要上线的提交（分支名、标签或提交号）
  --no-switch    只上传并装好，不切换
EOF
	usage_common
}

NO_SWITCH=0
REV=""
parse_common "$@"
for a in ${REST[@]+"${REST[@]}"}; do
	case "$a" in
	--no-switch) NO_SWITCH=1 ;;
	-*) die "不认识的参数 ${a}（--help 看用法）" ;;
	*)
		[ -z "$REV" ] || die "只能给一个提交"
		REV="$a"
		;;
	esac
done
[ -n "$REV" ] || die "要给一个提交（--help 看用法）"
load_gcp_config
need_gcloud

REPO="$(git -C "$HERE" rev-parse --show-toplevel)" || die "这个脚本不在 git 仓库里"
SHA="$(git -C "$REPO" rev-parse --verify --quiet "${REV}^{commit}")" || die "找不到提交 $REV"
SHORT="${SHA:0:12}"
OUT_DIR="${SPARK_RELEASE_DIR:-$HOME/.cache/spark-cloud/releases}"
PKG="$OUT_DIR/spark-${SHORT}.tar.gz"
REMOTE_DIR='$HOME/spark-deploy'   # 远端的 shell 展开

say "提交：$SHA"
say "发布：$SHORT"

# ------------------------------------------------------------------ 1. 打包
step "1. 打包"
if [ -f "$PKG" ] && [ -f "$PKG.sha256" ]; then
	say "已有：$PKG"
else
	run mkdir -p -- "$OUT_DIR"
	run "$HERE/../../make-release.sh" "$SHA" "$OUT_DIR"
fi
sha256_of() {
	if command -v sha256sum >/dev/null 2>&1; then
		sha256sum -- "$1" | cut -d ' ' -f 1
	else
		shasum -a 256 -- "$1" | cut -d ' ' -f 1
	fi
}
sha256_stdin() {
	if command -v sha256sum >/dev/null 2>&1; then
		sha256sum | cut -d ' ' -f 1
	else
		shasum -a 256 | cut -d ' ' -f 1
	fi
}
if [ "$APPLY" = 1 ]; then
	PKG_SHA="$(sha256_of "$PKG")"
	[ "$PKG_SHA" = "$(cut -d ' ' -f 1 <"$PKG.sha256")" ] || die "$PKG 跟它的 .sha256 对不上。挪走这两个文件再跑"
	say "SHA-256：$PKG_SHA"
else
	PKG_SHA="<包的SHA-256>"
fi

# ------------------------------------------------------------------ 2. 问主机
step "2. 看主机上的情况"
PROBE="if [ -f /opt/spark/releases/${SHORT}/.spark-installed ]; then echo installed=yes; else echo installed=no; fi; \
if [ -x /opt/spark/bin/spark-release ]; then echo host=ready; else echo host=fresh; fi; \
echo current=\$(readlink /opt/spark/app 2>/dev/null || true); \
echo releaser=\$(sha256sum /opt/spark/bin/spark-release 2>/dev/null | cut -d ' ' -f 1)"
if [ "$APPLY" = 1 ]; then
	host_query "$PROBE"
	INSTALLED="$(printf '%s\n' "$HOST_OUT" | sed -n 's/^installed=//p' | tail -n 1)"
	HOST_STATE="$(printf '%s\n' "$HOST_OUT" | sed -n 's/^host=//p' | tail -n 1)"
	CURRENT="$(printf '%s\n' "$HOST_OUT" | sed -n 's/^current=//p' | tail -n 1)"
	CURRENT="${CURRENT#releases/}"
	HOST_RELEASER="$(printf '%s\n' "$HOST_OUT" | sed -n 's/^releaser=//p' | tail -n 1)"
	[ -n "$INSTALLED" ] && [ -n "$HOST_STATE" ] || die "看不懂主机的回答"
	re='^[0-9a-f]{12}$'
	[ -z "$CURRENT" ] || [[ $CURRENT =~ $re ]] || die "主机上 /opt/spark/app 指向的不是一个发布目录：$CURRENT"
	say "这个发布装过：${INSTALLED}；主机：${HOST_STATE}；现在跑的：${CURRENT:-（还没有）}"
else
	printf '将查询：'
	show_cmd gcloud --project="$SPARK_PROJECT" compute ssh "$VM_NAME" --zone="$SPARK_ZONE" --tunnel-through-iap --command="$PROBE"
	INSTALLED="no"
	HOST_STATE="ready"
	CURRENT="<主机上现在的发布>"
	HOST_RELEASER=""
fi

# ------------------------------------------------------------------ 3. 上传
step "3. 上传到主机的 ~/spark-deploy/"
if [ "$INSTALLED" = yes ]; then
	say "这个发布已经装过，不再上传"
else
	STAGE=""
	if [ "$APPLY" = 1 ]; then
		STAGE_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/spark-release.XXXXXX")"
		trap 'rm -rf -- "$STAGE_ROOT"' EXIT
		tar -xzf "$PKG" -C "$STAGE_ROOT" "spark-${SHORT}/cloud/deploy/scripts/host-install.sh" \
			"spark-${SHORT}/cloud/deploy/scripts/host-release.sh" ||
			die "包里没有两个主机脚本（这个提交太老，还没有 cloud/deploy/scripts/）"
		STAGE="$STAGE_ROOT/spark-${SHORT}/cloud/deploy/scripts"
	else
		say "（apply 时从包里取出 host-install.sh、host-release.sh，跟这个发布一致）"
		STAGE="<临时目录>"
	fi
	host_run "建上传目录" "mkdir -p -m 0700 ${REMOTE_DIR}"
	run gcloud --project="$SPARK_PROJECT" compute scp --zone="$SPARK_ZONE" --tunnel-through-iap \
		"$PKG" "$STAGE/host-install.sh" "$STAGE/host-release.sh" "${VM_NAME}:spark-deploy/"
fi

# ------------------------------------------------------------------ 4. 首次安装
if [ "$HOST_STATE" = fresh ]; then
	step "4. 主机还没做首次安装"
	say "登上主机："
	say "  gcloud --project=${SPARK_PROJECT} compute ssh ${VM_NAME} --zone=${SPARK_ZONE} --tunnel-through-iap"
	say "在主机上先预览，再加 --apply（Python 源码包的 SHA-256 从 python.org 这个版本的发布页抄）："
	say "  sudo bash ~/spark-deploy/host-install.sh --domain ${SPARK_DOMAIN} --data-device ${DATA_DEVICE} --upstream-dns ${GCE_DNS} --python-sha256 <SHA-256>"
	say "做完回到这里，再跑一次同样的 release.sh 命令。"
	finish
	exit 0
fi

# ------------------------------------------------------------------ 5. 装发布
step "5. 在主机上装这个发布（还不切换）"
if [ "$INSTALLED" = yes ]; then
	say "已装过"
else
	host_run "装发布" "sudo /opt/spark/bin/spark-release install ${SHORT} --sha256 ${PKG_SHA} --from ${REMOTE_DIR} --apply"
fi

if [ "$NO_SWITCH" = 1 ]; then
	step "6. 不切换（--no-switch）"
	finish
	exit 0
fi

# ------------------------------------------------------------------ 6. 切换
step "6. 切换到 $SHORT"
migrations_of() {
	git -C "$REPO" ls-tree --name-only "$1" -- cloud/db/migrations/ 2>/dev/null | sed 's|.*/||' | sort
}
NEW_MIGRATIONS="unknown"
if [ "$APPLY" = 1 ]; then
	if [ "$CURRENT" = "$SHORT" ]; then
		NEW_MIGRATIONS="no"
	elif [ -z "$CURRENT" ]; then
		NEW_MIGRATIONS="no"    # 第一次上线：库还没有数据
	elif git -C "$REPO" rev-parse --verify --quiet "${CURRENT}^{commit}" >/dev/null; then
		added="$(comm -13 <(migrations_of "$CURRENT") <(migrations_of "$SHA"))"
		if [ -n "$added" ]; then NEW_MIGRATIONS="yes"; else NEW_MIGRATIONS="no"; fi
	else
		warn "本地仓库里找不到主机上现在的发布 ${CURRENT}，判断不了有没有新迁移。按有新迁移处理（先打快照）"
		NEW_MIGRATIONS="yes"
	fi
	say "有新的数据库迁移：$NEW_MIGRATIONS"
else
	say "（apply 时比较主机上现在的发布和这个发布的 cloud/db/migrations/。有新迁移就先停服务、打快照）"
fi

SNAP="spark-data-before-${SHORT}"
if [ "$NEW_MIGRATIONS" = yes ] || [ "$APPLY" != 1 ]; then
	[ "$APPLY" = 1 ] || say "有新迁移时："
	say "警告：这次带新的数据库迁移。切过去以后旧代码起不来（库的版本比它认得的新）。要回滚只能恢复"
	say "      下面这次导出或快照，或者留在新代码上。不要手删 schema_migrations 的行来降级。"
	say "主机上先导出一次数据库，再停三个服务（worker、接口、管理后台）："
	host_run "导出并停三个服务" "sudo /opt/spark/bin/spark-release stop --apply"
	snap_names=""
	if [ "$APPLY" = 1 ]; then
		gq compute snapshots list --format='value(name)'
		snap_names="$GQ"
	fi
	if [ "$APPLY" = 1 ] && has_line "$snap_names" "$SNAP"; then
		warn "已有同名快照 ${SNAP}，这次不再打。它可能是上一次上线这个发布时打的（数据是旧的）：要用最新的数据做回滚点，就在控制台里手动打一个，名字换一个"
		say "（上面主机上刚导出了一份数据库，回滚时也可以用它）"
	elif [ "$APPLY" = 1 ]; then
		gr compute disks snapshot "$DATA_DISK" --zone="$SPARK_ZONE" --snapshot-names="$SNAP" --storage-location=eu
	else
		plan gcloud --project="$SPARK_PROJECT" compute disks snapshot "$DATA_DISK" --zone="$SPARK_ZONE" \
			--snapshot-names="$SNAP" --storage-location=eu
	fi
	host_run "切换" "sudo /opt/spark/bin/spark-release switch ${SHORT} --after-snapshot --apply"
fi
if [ "$NEW_MIGRATIONS" != yes ]; then
	[ "$APPLY" = 1 ] || say "没有新迁移时："
	host_run "切换" "sudo /opt/spark/bin/spark-release switch ${SHORT} --apply"
fi

# ------------------------------------------------------------------ 7. spark-release 换了版本就再切一次
step "7. 核对主机上的 spark-release 是不是这个发布里的版本"
if [ "$APPLY" = 1 ]; then
	LOCAL_RELEASER="$(git -C "$REPO" show "${SHA}:cloud/deploy/scripts/host-release.sh" 2>/dev/null | sha256_stdin || true)"
	if [ -z "$HOST_RELEASER" ] || [ -z "$LOCAL_RELEASER" ]; then
		say "判断不了（主机上没有 spark-release 的指纹，或这个提交里没有 host-release.sh），不再切换"
	elif [ "$HOST_RELEASER" = "$LOCAL_RELEASER" ]; then
		say "一样，不用再切换"
	else
		say "刚才的切换是旧版本的 spark-release 跑的，它已经换成了这个发布里的版本。"
		say "再跑一次切换（只装文件、起服务），新加的单元（比如管理后台 spark-console）才会装上并起来："
		host_run "再切换一次" "sudo /opt/spark/bin/spark-release switch ${SHORT} --apply"
	fi
else
	say "（apply 时：第 2 步查到的主机 spark-release 跟这个发布里的 host-release.sh 不一样，就再跑一次："
	say "  sudo /opt/spark/bin/spark-release switch ${SHORT} --apply）"
fi

if [ "$APPLY" = 1 ]; then
	step "核对"
	if command -v curl >/dev/null 2>&1; then
		if curl -fsS --max-time 15 "https://${SPARK_DOMAIN}/api/v1/health"; then
			say ""
		else
			warn "从这里访问 https://${SPARK_DOMAIN}/api/v1/health 失败（DNS 没生效、证书还没申请到、或服务没起来）"
		fi
	fi
fi
finish
