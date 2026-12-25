#!/bin/bash
# Build VLC Redesign for macOS: a standalone VLCRedesign.app and a .dmg.
#
#   packaging/build_mac.sh [path/to/VLC.app]
#
# Needs: the project .venv (with requirements + pyinstaller) and a VLC 3 app whose CPU
# architecture matches the venv's Python (its libVLC is bundled). The VLC.app path can also be
# given in VLC_APP. Output goes to build/.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY="$ROOT/.venv/bin/python"
BUILD="$ROOT/build"
cd "$ROOT"

ARCH="$("$PY" -c 'import platform; print(platform.machine())')"

# find a VLC.app built for this architecture
VLC_APP="${1:-${VLC_APP:-}}"
if [ -z "$VLC_APP" ]; then
    for c in "$BUILD/vlc-$ARCH/VLC.app" "$HOME/Applications/VLC.app" "/Applications/VLC.app"; do
        if [ -f "$c/Contents/MacOS/lib/libvlccore.dylib" ] &&
           lipo -archs "$c/Contents/MacOS/lib/libvlccore.dylib" | grep -qw "$ARCH"; then
            VLC_APP="$c"; break
        fi
    done
fi
if [ -z "$VLC_APP" ]; then
    echo "No VLC.app for $ARCH found. Pass one: packaging/build_mac.sh /path/to/VLC.app" >&2
    exit 1
fi
VLC_SRC="$VLC_APP/Contents/MacOS"
VLC_VER="$(defaults read "$VLC_APP/Contents/Info.plist" CFBundleShortVersionString)"
VERSION="$("$PY" -c 'import vlcredesign; print(vlcredesign.__version__)')"
echo "== VLC Redesign $VERSION ($ARCH), bundling libVLC $VLC_VER from $VLC_APP"

# 1. icon
"$PY" packaging/make_icon.py --icns

# 2. freeze the Python app
"$PY" -m PyInstaller --noconfirm --clean --windowed --name VLCRedesign \
    --icon "$ROOT/packaging/app.icns" \
    --osx-bundle-identifier io.github.satvik1808.vlcredesign \
    --paths "$ROOT" --distpath "$BUILD/dist" --workpath "$BUILD/work" \
    --specpath "$BUILD" --exclude-module tkinter \
    --add-data "$ROOT/vlcredesign/assets:vlcredesign/assets" \
    packaging/launcher.py

APP="$BUILD/dist/VLCRedesign.app"
FW="$APP/Contents/Frameworks"

# 3. bundle libVLC (trimmed: no VLC GUI / streaming-output / muxer modules)
VLC_OUT="$FW/vlc"
rm -rf "$VLC_OUT"
mkdir -p "$VLC_OUT/lib" "$VLC_OUT/plugins" "$VLC_OUT/share"
cp -a "$VLC_SRC/lib/"libvlc*.dylib "$VLC_OUT/lib/"
for d in lua hrtfs; do
    [ -d "$VLC_SRC/share/$d" ] && cp -a "$VLC_SRC/share/$d" "$VLC_OUT/share/"
done
for f in "$VLC_SRC/plugins/"*.dylib; do
    case "$(basename "$f")" in
        libaccess_output_*|libstream_out_*|libmux_*|libmacosx_plugin.dylib) ;;
        *) cp -a "$f" "$VLC_OUT/plugins/" ;;
    esac
done
for f in COPYING AUTHORS; do
    for src in "$VLC_APP/Contents/Resources/$f" "$VLC_APP/Contents/Resources/$f.txt" "$VLC_SRC/$f.txt"; do
        [ -f "$src" ] && { cp "$src" "$VLC_OUT/$f.txt"; break; }
    done
done

cat > "$APP/Contents/Resources/THIRD-PARTY-NOTICES.txt" <<EOF
VLC Redesign $VERSION
https://github.com/satvik1808/vlc-redesign
Copyright (C) 2026 satvik1808. Licensed under the GNU GPL v3 or later - see LICENSE.txt.
Source code: https://github.com/satvik1808/vlc-redesign

This package bundles third-party software:

* libVLC and VLC plugins $VLC_VER - (c) VideoLAN and the VLC authors.
  libVLC is LGPL-2.1-or-later; some plugins are GPL-2.0-or-later. See Frameworks/vlc/COPYING.txt.
  Source code: https://download.videolan.org/pub/videolan/vlc/
  VLC is a trademark of VideoLAN. This project is not affiliated with VideoLAN.

* VLC cone artwork (assets/vlc-cone-256.png) - VLC's application icon turned upside down,
  (c) VideoLAN, distributed with VLC under GPL-2.0-or-later. Used here to identify VLC,
  on which this player is built. The cone is a VideoLAN trademark.

* Qt 6 / PySide6 - (c) The Qt Company, LGPL-3.0. Source: https://download.qt.io/
* python-vlc - LGPL-2.1-or-later. Source: https://github.com/oaubert/python-vlc
* Python - PSF License. Source: https://www.python.org/
EOF
cp "$ROOT/LICENSE" "$APP/Contents/Resources/LICENSE.txt"

# 4. re-sign (ad hoc) - adding files invalidates PyInstaller's signature, and Apple Silicon
#    refuses to load unsigned code. Not notarised, so Gatekeeper warns on first open.
codesign --force --deep --sign - "$APP"
codesign --verify --deep "$APP"

# 5. disk image
DMG="$BUILD/VLCRedesign-$VERSION-macos-$ARCH.dmg"
STAGE="$BUILD/dmg"
rm -rf "$STAGE" "$DMG"
mkdir -p "$STAGE"
cp -a "$APP" "$STAGE/"
ln -s /Applications "$STAGE/Applications"
hdiutil create -quiet -volname "VLC Redesign" -srcfolder "$STAGE" -ov -format UDZO "$DMG"
rm -rf "$STAGE"
# checksum for the in-app updater; upload it to the release next to the dmg
(cd "$BUILD" && shasum -a 256 "$(basename "$DMG")" > "$DMG.sha256")
echo "app: $APP"
echo "dmg: $DMG (+ .sha256)"
