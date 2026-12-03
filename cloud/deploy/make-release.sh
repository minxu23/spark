#!/usr/bin/env bash
# 打一个发布包（云端第 1 步方案 9.2 节第 15 步、9.3 节）。只在开发机上用。
#
#   cloud/deploy/make-release.sh <提交> <输出目录>
#
# 用 git archive 把这个提交里 Spark Server 用得到的部分打成
#   <输出目录>/spark-<提交号前 12 位>.tar.gz
# 并在旁边写 .sha256。包里的最外层目录是 spark-<提交号前 12 位>/。
#
# - 只读仓库：不切分支、不改工作区、不写仓库里的任何文件。输出目录不能在仓库里面。
# - 只打已提交的内容（git archive），工作区里没提交的改动、.git、.claude、node_modules 都不会进包。
# - 只带这几样：bin/spark-cloud、cloud/、core/、apps/__init__.py、apps/summit/、requirements.txt。
#   cloud/processing/seam.py 只导入 apps.summit。不带测试、点开头的文件、文档、web/、server/、tools/、
#   别的 apps（手机、Mac、读书这些）。
# - 输出文件已存在就停下，不覆盖。

set -euo pipefail
umask 022

usage() {
	printf '用法：%s <提交> <输出目录>\n' "$0" >&2
	exit 2
}

[ "$#" -eq 2 ] || usage
rev="$1"
out_dir="$2"

fail() {
	printf 'make-release：%s\n' "$1" >&2
	exit 1
}

here="$(cd "$(dirname -- "$0")" && pwd -P)"
repo="$(git -C "$here" rev-parse --show-toplevel)" || fail "这个脚本不在 git 仓库里"
repo="$(cd "$repo" && pwd -P)"
sha="$(git -C "$repo" rev-parse --verify --quiet "$rev^{commit}")" || fail "找不到提交 $rev"
short="${sha:0:12}"

[ -d "$out_dir" ] || fail "输出目录不存在：$out_dir"
out_dir="$(cd "$out_dir" && pwd -P)"
case "$out_dir/" in
"$repo"/*) fail "输出目录不能在仓库里面：$out_dir" ;;
esac

name="spark-$short"
file="$out_dir/$name.tar.gz"
sum_file="$file.sha256"
[ ! -e "$file" ] || fail "已有 ${file}，不覆盖"
[ ! -e "$sum_file" ] || fail "已有 ${sum_file}，不覆盖"

# 包里要有的东西。缺一样就停下（比如给了一个很老的提交）。
paths=(bin/spark-cloud cloud core apps/__init__.py apps/summit requirements.txt)
for p in "${paths[@]}"; do
	git -C "$repo" cat-file -e "$sha:$p" 2>/dev/null || fail "提交 $short 里没有 $p"
done

part="$file.part"
trap 'rm -f -- "$part"' EXIT
git -C "$repo" archive --format=tar --prefix="$name/" "$sha" -- \
	"${paths[@]}" \
	':(exclude,glob)**/tests/**' \
	':(exclude,glob)**/test_*.py' \
	':(exclude,glob)**/conftest.py' \
	':(exclude,glob)**/node_modules/**' \
	':(exclude,glob)**/.*' \
	':(exclude,glob)**/.*/**' |
	gzip -n -9 >"$part"
mv -- "$part" "$file"
trap - EXIT

if command -v sha256sum >/dev/null 2>&1; then
	(cd "$out_dir" && sha256sum -- "$name.tar.gz") >"$sum_file"
else
	(cd "$out_dir" && shasum -a 256 -- "$name.tar.gz") >"$sum_file"
fi

printf '提交：%s\n' "$sha"
printf '发布包：%s\n' "$file"
printf 'SHA-256：%s\n' "$(cut -d ' ' -f 1 <"$sum_file")"
