#!/bin/bash
# 生成 ~/Developer/Spark.app —— Spark 的 Mac 应用。
#
# 外壳在 apps/macos：打开就在后台启动 bin/spark-server；侧边栏、文章列表、工具栏是原生的，
# 文章和工具页面由这个服务提供，菜单栏看任务状态，任务跑着时不让电脑闲置休眠。
# 改 Python 不用重新生成，重启服务就行；只有改 apps/macos 或搬动仓库才要重新运行这个脚本。
#
# 日志在 ~/Library/Logs/Spark/server.log。
set -e

# 选签名身份：第一个有效的「Apple Development:」身份，只输出它的 40 位 SHA-1；没有就不输出、返回 1。
# 不输出身份名。固定身份签名后，重新打包不会让钥匙串里的 Spark Cloud 令牌失去访问权。
pick_signing_identity() {
  local sha
  sha="$(security find-identity -v -p codesigning 2>/dev/null \
    | awk '$3 ~ /^"Apple/ && $4 == "Development:" && $2 ~ /^[0-9A-Fa-f]{40}$/ { print $2; exit }')" || true
  [ -n "$sha" ] || return 1
  printf '%s\n' "$sha"
}

REPO="$(cd "$(dirname "$0")/.." && pwd)"
APP="$(dirname "$REPO")/Spark.app"
BUILD="$(mktemp -d)/Spark.app"

swift build -c release --package-path "$REPO/apps/macos"

mkdir -p "$BUILD/Contents/MacOS" "$BUILD/Contents/Resources"
cp "$(swift build -c release --package-path "$REPO/apps/macos" --show-bin-path)/Spark" "$BUILD/Contents/MacOS/Spark"
cp "$REPO/assets/Spark.icns" "$BUILD/Contents/Resources/Spark.icns"

# 系统「分享」菜单里的 Spark：一个沙盒里的分享扩展（apps/macos/ShareExtension），把链接交给本机服务的剪藏接口。
# 没有 Xcode 工程，所以直接用 swiftc 编出可执行文件，再按 .appex 的样子放进 Contents/PlugIns。
SHARE_SRC="$REPO/apps/macos/ShareExtension"
SHARE="$BUILD/Contents/PlugIns/SparkShare.appex"
mkdir -p "$SHARE/Contents/MacOS"
swiftc -application-extension -parse-as-library -module-name SparkShare \
  -target "$(uname -m)-apple-macos14.0" -O \
  -o "$SHARE/Contents/MacOS/SparkShare" "$SHARE_SRC/ShareViewController.swift" \
  -Xlinker -e -Xlinker _NSExtensionMain
cp "$SHARE_SRC/Info.plist" "$SHARE/Contents/Info.plist"

cat > "$BUILD/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>Spark</string>
  <key>CFBundleDisplayName</key><string>Spark</string>
  <key>CFBundleIdentifier</key><string>local.minxu.spark</string>
  <key>CFBundleVersion</key><string>2.0</string>
  <key>CFBundleShortVersionString</key><string>2.0</string>
  <key>CFBundleExecutable</key><string>Spark</string>
  <key>CFBundleIconFile</key><string>Spark</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>LSMinimumSystemVersion</key><string>14.0</string>
  <key>SparkRepo</key><string>$REPO</string>
  <key>NSAppTransportSecurity</key>
  <dict>
    <key>NSAllowsLocalNetworking</key><true/>
    <key>NSAllowsArbitraryLoadsInWebContent</key><true/>
  </dict>
</dict>
</plist>
PLIST

if SIGN_ID="$(pick_signing_identity)"; then
  echo "用 Apple Development 证书签名"
  codesign --force --sign "$SIGN_ID" --entitlements "$SHARE_SRC/SparkShare.entitlements" "$SHARE"
  codesign --force --sign "$SIGN_ID" "$BUILD"
else
  echo "警告：没找到 Apple Development 证书，用临时签名。重新打包后 Spark Cloud 要重新登录；如果登录时提示令牌存不进钥匙串，请打开「钥匙串访问」，删除名为 spark.cloud.token 的条目"
  codesign --force --sign - --entitlements "$SHARE_SRC/SparkShare.entitlements" "$SHARE"
  codesign --force --sign - "$BUILD"
fi

# 旧版本进废纸篓，不直接删
if [ -e "$APP" ]; then
  mv "$APP" "$HOME/.Trash/Spark-$(date +%Y%m%d%H%M%S).app"
fi
mv "$BUILD" "$APP"
touch "$APP"                       # 让 Finder 重新读一遍图标
echo "生成好了：$APP"
