#!/bin/bash
# Installs / updates Roblox Manager and puts "Roblox Manager.app" in Applications.
# Run with:  bash setup_roblox_manager.sh  (from this folder)
set -e
SRC="$(cd "$(dirname "$0")" && pwd)"
APPSUP="$HOME/Library/Application Support/RobloxManagerMac"
CODE="$APPSUP/app"
RT="$APPSUP/runtime"
deactivate 2>/dev/null || true

for f in roblox_manager.py icon.png icon.icns; do
  [ -f "$SRC/$f" ] || { echo "!! Missing $SRC/$f"; exit 1; }
done

if ! command -v uv >/dev/null 2>&1; then
  echo "==> Installing uv (Python tool manager)..."
  brew install uv
fi

if [ ! -x "$RT/bin/python" ]; then
  echo "==> Creating the app's own Python 3.12..."
  mkdir -p "$APPSUP"
  uv venv --python 3.12 --managed-python "$RT"
fi

echo "==> Installing packages..."
uv pip install --quiet --python "$RT/bin/python" requests keyring customtkinter pillow pywebview \
  pyobjc-framework-Cocoa pyobjc-framework-WebKit pyobjc-framework-LocalAuthentication

echo "==> Copying the app..."
mkdir -p "$CODE"
cp "$SRC/roblox_manager.py" "$SRC/icon.png" "$SRC/icon.icns" "$CODE/"
rm -f "$CODE/roblox_manager_mac.py"

FONT="$HOME/Library/Fonts/PressStart2P-Regular.ttf"
if [ ! -f "$FONT" ]; then
  echo "==> Getting the pixel font (Press Start 2P, free OFL license)..."
  mkdir -p "$HOME/Library/Fonts"
  curl -fsSL -o "$FONT" "https://github.com/google/fonts/raw/main/ofl/pressstart2p/PressStart2P-Regular.ttf" \
    || { rm -f "$FONT"; echo "   (couldn't download it; the Pixel theme will use Menlo instead)"; }
fi

if [ -w /Applications ]; then DEST=/Applications; else DEST="$HOME/Applications"; mkdir -p "$DEST"; fi
APP="$DEST/Roblox Manager.app"
echo "==> Building $APP ..."
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp "$CODE/icon.icns" "$APP/Contents/Resources/AppIcon.icns"
cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>Roblox Manager</string>
  <key>CFBundleDisplayName</key><string>Roblox Manager</string>
  <key>CFBundleIdentifier</key><string>local.robloxmanager</string>
  <key>CFBundleExecutable</key><string>RobloxManager</string>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>2.1</string>
  <key>CFBundleVersion</key><string>2</string>
  <key>LSMinimumSystemVersion</key><string>12.0</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSAppleEventsUsageDescription</key><string>Roblox Manager arranges your Roblox windows in a grid.</string>
</dict></plist>
PLIST
cat > "$APP/Contents/MacOS/RobloxManager" <<LAUNCH
#!/bin/bash
exec "$RT/bin/python" "$CODE/roblox_manager.py" 2>>"$APPSUP/app.log"
LAUNCH
chmod +x "$APP/Contents/MacOS/RobloxManager"
touch "$APP"
/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "$APP" >/dev/null 2>&1 || true

echo ""
echo "Done. Roblox Manager is in $DEST — open it from there, Launchpad or Spotlight."
echo "Tip: right-click its Dock icon → Options → Keep in Dock."
open "$APP"
