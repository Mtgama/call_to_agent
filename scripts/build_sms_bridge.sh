#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
APP_DIR="$ROOT_DIR/android/sms_bridge"
BUILD_DIR="$APP_DIR/build"
SDK_DIR="${ANDROID_HOME:-${ANDROID_SDK_ROOT:-$HOME/Android/sdk}}"

BUILD_TOOLS="$(ls -d "$SDK_DIR"/build-tools/* 2>/dev/null | sort -V | tail -n 1)"
PLATFORM_JAR="$(ls -d "$SDK_DIR"/platforms/android-*/android.jar 2>/dev/null | sort -V | tail -n 1)"
if [[ -z "$BUILD_TOOLS" || -z "$PLATFORM_JAR" ]]; then
  echo "Error: Android SDK build-tools and platform android.jar not found under $SDK_DIR" >&2
  echo "Set ANDROID_HOME to your Android SDK directory and retry." >&2
  exit 1
fi

KEYSTORE="$BUILD_DIR/debug.keystore"
rm -rf "$BUILD_DIR"
mkdir -p "$BUILD_DIR/classes" "$BUILD_DIR/dex"

javac --release 8 \
  -classpath "$PLATFORM_JAR" \
  -d "$BUILD_DIR/classes" \
  "$APP_DIR"/src/com/phoneagent/smsbridge/*.java

"$BUILD_TOOLS/d8" \
  --min-api 24 \
  --lib "$PLATFORM_JAR" \
  --output "$BUILD_DIR/dex" \
  "$BUILD_DIR"/classes/com/phoneagent/smsbridge/*.class

"$BUILD_TOOLS/aapt2" link \
  -o "$BUILD_DIR/unsigned.apk" \
  -I "$PLATFORM_JAR" \
  --manifest "$APP_DIR/AndroidManifest.xml" \
  --min-sdk-version 24 \
  --target-sdk-version 26

(cd "$BUILD_DIR/dex" && zip -q "$BUILD_DIR/unsigned.apk" classes.dex)
"$BUILD_TOOLS/zipalign" -f 4 "$BUILD_DIR/unsigned.apk" "$BUILD_DIR/aligned.apk"

keytool -genkeypair -noprompt \
  -keystore "$KEYSTORE" \
  -storepass android -keypass android \
  -alias androiddebugkey \
  -keyalg RSA -keysize 2048 -validity 10000 \
  -dname "CN=PhoneAgent,O=Local,C=US" >/dev/null 2>&1

"$BUILD_TOOLS/apksigner" sign \
  --ks "$KEYSTORE" \
  --ks-pass pass:android \
  --key-pass pass:android \
  --out "$BUILD_DIR/sms-bridge.apk" \
  "$BUILD_DIR/aligned.apk"

echo "Built APK: $BUILD_DIR/sms-bridge.apk"
echo "Install with: adb install -r -g \"$BUILD_DIR/sms-bridge.apk\""
