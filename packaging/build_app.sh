#!/bin/bash
# Build "Podcast Recall.app" and a .dmg for the R1 testers (Apple Silicon only).
#
#   make app                    # or: bash packaging/build_app.sh
#
# Needs: macOS on Apple Silicon, uv, Xcode command line tools (codesign, hdiutil), internet.
# Secrets are read at build time (see packaging/README.md and packaging/bundle_secrets.py); they
# are written only into the built app under dist/, never into the repository.
#
# Options (environment variables):
#   PR_VERSION=0.1.0            version shown in Settings and in the file name
#   PR_PYTHON=3.12              Python version to bundle
#   PR_ALLOW_MISSING_SECRETS=1  build without the Google client / Podcast Index key (CI only)
#   PR_FFMPEG_BIN=/path/ffmpeg  use this self-contained ffmpeg instead of the imageio-ffmpeg one
#   CODESIGN_IDENTITY="Developer ID Application: ..."  sign for real (default: ad-hoc "-")
#   NOTARY_PROFILE=name         notarize with `xcrun notarytool` (needs CODESIGN_IDENTITY)
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PACK="$ROOT/packaging"
BUILD="$ROOT/build/app"
DIST="$ROOT/dist"
VERSION="${PR_VERSION:-0.1.0}"
PYVER="${PR_PYTHON:-3.12}"
COMMIT="$(git -C "$ROOT" rev-parse --short HEAD 2>/dev/null || echo unknown)"
APP="$DIST/Podcast Recall.app"
RES="$APP/Contents/Resources"
IDENTITY="${CODESIGN_IDENTITY:--}"

step() { printf '\n==> %s\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

[ "$(uname -s)" = "Darwin" ] || die "build on a Mac"
[ "$(uname -m)" = "arm64" ] || die "build on an Apple Silicon Mac (the app is arm64 only)"
command -v uv >/dev/null || die "uv is not installed (https://docs.astral.sh/uv/)"

step "Cleaning build/app and dist"
rm -rf "$BUILD" "$APP"
mkdir -p "$BUILD" "$DIST" "$APP/Contents/MacOS" "$RES/bin"

step "Writing the built-in settings (values are not printed)"
missing=()
[ "${PR_ALLOW_MISSING_SECRETS:-0}" = "1" ] && missing=(--allow-missing)
python3 "$PACK/bundle_secrets.py" "$RES" "$VERSION+$COMMIT" ${missing[@]+"${missing[@]}"}

step "Bundling Python $PYVER (python-build-standalone via uv)"
uv python install "$PYVER" --install-dir "$BUILD/python-install"
PYSRC="$(find "$BUILD/python-install" -maxdepth 1 -type d -name "cpython-$PYVER*-macos-aarch64-none" | head -n 1)"
[ -n "$PYSRC" ] || die "uv did not install an arm64 macOS Python $PYVER"
ditto "$PYSRC" "$RES/python"
PY="$RES/python/bin/python3"
"$PY" -c 'import sys, platform; assert platform.machine() == "arm64"; print(sys.version)'

step "Installing the locked dependencies into the bundle"
uv export --project "$ROOT" --frozen --no-dev --no-emit-project -o "$BUILD/requirements.txt" >/dev/null
uv pip install --python "$PY" --break-system-packages -r "$BUILD/requirements.txt"
uv pip install --python "$PY" --break-system-packages --no-deps "$ROOT"

step "Adding ffmpeg"
if [ -n "${PR_FFMPEG_BIN:-}" ]; then
  cp "$PR_FFMPEG_BIN" "$RES/bin/ffmpeg"
else
  uv pip install --python "$PY" --break-system-packages "imageio-ffmpeg==0.6.0"
  cp "$("$PY" -c 'import imageio_ffmpeg; print(imageio_ffmpeg.get_ffmpeg_exe())')" "$RES/bin/ffmpeg"
  uv pip uninstall --python "$PY" --break-system-packages imageio-ffmpeg
fi
chmod 755 "$RES/bin/ffmpeg"
"$RES/bin/ffmpeg" -hide_banner -version | head -n 1

step "Trimming and precompiling"
PYLIB="$(echo "$RES"/python/lib/python3.*)"
rm -rf "$PYLIB/test" "$PYLIB/idlelib" "$PYLIB/tkinter" "$PYLIB/turtledemo" "$PYLIB/ensurepip"
find "$RES/python" -name "__pycache__" -type d -prune -exec rm -rf {} +
# unchecked-hash: the .pyc files are used as they are and never rewritten inside the signed app
"$PY" -m compileall -q -j 0 --invalidation-mode unchecked-hash "$RES/python" >/dev/null || true

step "Writing the app wrapper"
sed "s/__VERSION__/$VERSION/g" "$PACK/Info.plist" > "$APP/Contents/Info.plist"
cp "$PACK/launcher.sh" "$APP/Contents/MacOS/PodcastRecall"
chmod 755 "$APP/Contents/MacOS/PodcastRecall"
[ -f "$PACK/AppIcon.icns" ] && cp "$PACK/AppIcon.icns" "$RES/AppIcon.icns" && \
  /usr/libexec/PlistBuddy -c "Add :CFBundleIconFile string AppIcon" "$APP/Contents/Info.plist"

step "Checking the bundle"
"$APP/Contents/MacOS/PodcastRecall" --self-check

step "Signing ($([ "$IDENTITY" = "-" ] && echo "ad-hoc" || echo "$IDENTITY"))"
sign_opts=(--force --sign "$IDENTITY")
if [ "$IDENTITY" != "-" ]; then
  sign_opts+=(--timestamp --options runtime --entitlements "$PACK/entitlements.plist")
fi
# Every Mach-O file inside Resources first, then the app itself.
while IFS= read -r -d '' f; do
  if file -b "$f" | grep -q "Mach-O"; then codesign "${sign_opts[@]}" "$f"; fi
done < <(find "$RES" -type f \( -name "*.so" -o -name "*.dylib" -o -perm -u+x \) -print0)
codesign "${sign_opts[@]}" "$APP"
codesign --verify --deep --strict "$APP"

if [ -n "${NOTARY_PROFILE:-}" ]; then
  [ "$IDENTITY" != "-" ] || die "NOTARY_PROFILE needs CODESIGN_IDENTITY"
  step "Notarizing"
  ditto -c -k --keepParent "$APP" "$BUILD/notarize.zip"
  xcrun notarytool submit "$BUILD/notarize.zip" --keychain-profile "$NOTARY_PROFILE" --wait
  xcrun stapler staple "$APP"
fi

step "Making the disk image"
STAGE="$BUILD/dmg"
rm -rf "$STAGE" && mkdir -p "$STAGE"
ditto "$APP" "$STAGE/Podcast Recall.app"
ln -s /Applications "$STAGE/Applications"
DMG="$DIST/PodcastRecall-$VERSION.dmg"
rm -f "$DMG"
hdiutil create -quiet -volname "Podcast Recall" -srcfolder "$STAGE" -ov -format UDZO "$DMG"
[ "$IDENTITY" != "-" ] && codesign --force --sign "$IDENTITY" "$DMG"

step "Done"
du -sh "$APP" "$DMG"
echo "Send testers: $DMG  (tester guide: docs/R1_Tester_Guide.md)"
