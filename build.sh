#!/usr/bin/env bash
# ALH Frame build (no Gradle): aapt2 -> javac -> d8 -> zipalign -> apksigner
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd -W)"
APP="$ROOT/app"
BUILD="$ROOT/build"
WORK="$BUILD/.tmp"
TOOLS="$ROOT/tools"
SDK="${ALH_SDK:-$TOOLS/sdkroot}"
BT="$SDK/build-tools/35.0.0"
PLATFORM="$SDK/platforms/android-33/android.jar"
JAVA="${ALH_JAVA:-$TOOLS/jdk-21.0.13+9/bin}"
export JAVA_HOME="$(dirname "$JAVA")"
export PATH="$JAVA:$PATH"
# 签名：默认用仓库内的调试 keystore（*.jks 不入库）；
# 正式包用环境变量覆盖，绝不把私人 keystore / 口令写进仓库。
KS="${ALH_KS:-$APP/alhframe.jks}"
KS_PASS="${ALH_KS_PASS:-}"
KS_KEY_PASS="${ALH_KS_KEY_PASS:-$KS_PASS}"
KS_ALIAS="${ALH_KS_ALIAS:-alhframe}"
OUT="$BUILD/ALHFrame-1.4.1.apk"

rm -rf "$BUILD"
mkdir -p "$WORK/classes" "$WORK/dex" "$WORK/gen"

echo "[1/7] 预检与资产就位"
[ -f "$BT/aapt2" ] || { echo "缺少 build-tools: $BT（需要 35.0.0）" >&2; exit 1; }
[ -f "$PLATFORM" ] || { echo "缺少 platform: $PLATFORM（需要 platforms/android-33）" >&2; exit 1; }
[ -f "$JAVA/javac" ] || { echo "缺少 JDK: $JAVA（需要 21）" >&2; exit 1; }
# 内核 CLI 由 native/build.ps1 产出；没手动复制时这里自动从 dist 就位。
ALH_ASSETS="$APP/assets/alh"
KERNEL_CLI="$ROOT/native/dist/android-cli"
mkdir -p "$ALH_ASSETS"
for abi in arm64-v8a armeabi-v7a x86_64; do
  dst="$ALH_ASSETS/alhift-$abi"
  if [ -f "$KERNEL_CLI/$abi/alhift" ]; then
    if [ ! -f "$dst" ] || ! cmp -s "$KERNEL_CLI/$abi/alhift" "$dst"; then
      cp "$KERNEL_CLI/$abi/alhift" "$dst"
      echo "  从 native/dist/android-cli/$abi/alhift 同步到 $dst"
    fi
  fi
done
for abi in arm64-v8a x86_64; do
  [ -f "$ALH_ASSETS/alhift-$abi" ] || {
    echo "缺少内核 $ALH_ASSETS/alhift-$abi：先跑 native/build.ps1，或从 native/dist/android-cli/$abi/alhift 复制并改名" >&2
    exit 1
  }
done
[ -f "$APP/assets/ff/ffmpeg" ] || {
  echo "缺少 $APP/assets/ff/ffmpeg（静态 ffmpeg，要求见 app/assets/ff/README.md）" >&2
  exit 1
}

echo "[2/7] aapt2 compile"
"$BT/aapt2" compile --dir "$APP/res" -o "$WORK/res.zip"

echo "[3/7] aapt2 link"
"$BT/aapt2" link -o "$WORK/base.apk" \
  -I "$PLATFORM" \
  --manifest "$APP/AndroidManifest.xml" \
  -R "$WORK/res.zip" \
  -A "$APP/assets" \
  --java "$WORK/gen" \
  --min-sdk-version 24 \
  --target-sdk-version 28 \
  --version-code 7 \
  --version-name 1.4.1 \
  --auto-add-overlay

echo "[4/7] javac"
find "$APP/src" -name '*.java' > "$WORK/sources.txt"
"$JAVA/javac" -encoding UTF-8 -source 8 -target 8 -nowarn \
  -bootclasspath "$PLATFORM" \
  -d "$WORK/classes" @"$WORK/sources.txt"

echo "[5/7] d8"
find "$WORK/classes" -name '*.class' > "$WORK/classes.txt"
"$JAVA/java" -cp "$BT/lib/d8.jar" com.android.tools.r8.D8 \
  --release --min-api 24 --lib "$PLATFORM" \
  --output "$WORK/dex" @"$WORK/classes.txt"

echo "[6/7] package + zipalign"
cp "$WORK/base.apk" "$WORK/unsigned.apk"
python -c "
import sys, zipfile
apk, dex = sys.argv[1], sys.argv[2]
z = zipfile.ZipFile(apk, 'a', zipfile.ZIP_DEFLATED)
z.write(dex, 'classes.dex')
z.close()
print('classes.dex injected')
" "$WORK/unsigned.apk" "$WORK/dex/classes.dex"
"$BT/zipalign" -f -p 4 "$WORK/unsigned.apk" "$WORK/aligned.apk"

echo "[7/7] sign"
if [ -z "$KS_PASS" ]; then
  echo "缺少签名口令：请设置 ALH_KS_PASS（以及可选的 ALH_KS_KEY_PASS / ALH_KS_ALIAS）" >&2
  exit 1
fi
if [ ! -f "$KS" ]; then
  if [ "$KS" != "$APP/alhframe.jks" ]; then
    echo "keystore 不存在：$KS（检查 ALH_KS；不会自动生成非默认路径的密钥）" >&2
    exit 1
  fi
  "$JAVA/keytool" -genkeypair -keystore "$KS" -alias "$KS_ALIAS" \
    -keyalg RSA -keysize 2048 -validity 10000 \
    -storepass "$KS_PASS" -keypass "$KS_KEY_PASS" \
    -dname "CN=ALHFrame, O=ALH, C=CN" >/dev/null 2>&1
  echo "  generated $KS"
fi
"$BT/apksigner.bat" sign --ks "$KS" --ks-key-alias "$KS_ALIAS" \
  --ks-pass "pass:$KS_PASS" --key-pass "pass:$KS_KEY_PASS" \
  --v1-signing-enabled false --v2-signing-enabled true --v3-signing-enabled true \
  --out "$OUT" "$WORK/aligned.apk"
"$BT/apksigner.bat" verify --print-certs "$OUT" | head -5

rm -rf "$WORK" "$OUT.idsig"
ls -l "$OUT"
echo "OK -> $OUT"