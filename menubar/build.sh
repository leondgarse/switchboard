#!/bin/sh
# Build switchboard-menubar (macOS menu bar app or Linux AppIndicator). Usage: ./build.sh [--install]
set -e
cd "$(dirname "$0")"

if [ "$(uname -s)" = "Linux" ]; then
  mkdir -p build
  cp switchboard-menubar.py build/switchboard-menubar
  cp statusline.sh install-statusline.sh codex-collector.py assets/chatgpt.svg build/
  chmod +x build/switchboard-menubar build/statusline.sh build/install-statusline.sh
  echo "Built build/switchboard-menubar (Linux AppIndicator)"
  if [ "$1" = "--install" ]; then
    pkill -f "switchboard-menubar/switchboard-menubar" 2>/dev/null || pkill -f "switchboard-menubar\.py" 2>/dev/null || true
    pkill -f "cc-menubar/cc-menubar" 2>/dev/null || pkill -f "cc-menubar\.py" 2>/dev/null || true
    DEST="$HOME/.local/share/switchboard-menubar"
    BIN="$HOME/.local/bin"
    mkdir -p "$DEST" "$BIN" "$HOME/.config/autostart" "$HOME/.local/share/applications" "$HOME/.config/systemd/user"
    cp build/switchboard-menubar build/statusline.sh build/install-statusline.sh build/codex-collector.py build/chatgpt.svg "$DEST/"
    ln -sf "$DEST/switchboard-menubar" "$BIN/switchboard-menubar"
    cat > "$HOME/.config/autostart/switchboard-menubar.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Switchboard Menubar
Comment=Menu bar monitor for Antigravity CLI (agy), Claude Code, and Codex sessions
Exec=$DEST/switchboard-menubar
Terminal=false
Categories=Utility;Development;
X-GNOME-Autostart-enabled=true
EOF
    cp "$HOME/.config/autostart/switchboard-menubar.desktop" "$HOME/.local/share/applications/switchboard-menubar.desktop"
    cat > "$HOME/.config/systemd/user/switchboard-menubar.service" <<EOF
[Unit]
Description=Switchboard Menubar monitor for Antigravity CLI (agy), Claude Code, and Codex sessions
PartOf=graphical-session.target
After=graphical-session.target

[Service]
Type=simple
ExecStart=$DEST/switchboard-menubar
Restart=on-failure
RestartSec=3

[Install]
WantedBy=graphical-session.target
EOF
    if command -v systemctl >/dev/null 2>&1 && systemctl --user is-system-running >/dev/null 2>&1; then
      rm -f "$HOME/.config/autostart/switchboard-menubar.desktop"
      systemctl --user disable --now cc-menubar.service >/dev/null 2>&1 || true
      systemctl --user daemon-reload
      systemctl --user enable switchboard-menubar.service >/dev/null 2>&1 || true
      systemctl --user restart switchboard-menubar.service
    else
      setsid -f "$DEST/switchboard-menubar" >/dev/null 2>&1
    fi
    echo "Installed to $DEST (symlinked at $BIN/switchboard-menubar, systemd user service enabled & running)"
  fi
  exit 0
fi

APP=build/SwitchboardMenubar.app
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS"
swiftc -O -o "$APP/Contents/MacOS/SwitchboardMenubar" Sources/main.swift
cat > "$APP/Contents/Info.plist" <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleIdentifier</key><string>io.github.leondgarse.switchboard-menubar</string>
  <key>CFBundleName</key><string>SwitchboardMenubar</string>
  <key>CFBundleExecutable</key><string>SwitchboardMenubar</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>0.1</string>
  <key>LSUIElement</key><true/>
  <key>NSAppleEventsUsageDescription</key><string>Focus the terminal tab that shows the selected session.</string>
  <key>LSMinimumSystemVersion</key><string>13.0</string>
</dict></plist>
EOF
mkdir -p "$APP/Contents/Resources"
cp statusline.sh install-statusline.sh codex-collector.py assets/chatgpt.pdf "$APP/Contents/Resources/"
codesign --force --sign - "$APP" >/dev/null 2>&1 || true
echo "Built $APP"
if [ "$1" = "--install" ]; then
  pkill -x SwitchboardMenubar 2>/dev/null || true
  pkill -x CCMenubar 2>/dev/null || true
  rm -rf ~/Applications/SwitchboardMenubar.app
  mkdir -p ~/Applications && cp -R "$APP" ~/Applications/
  open ~/Applications/SwitchboardMenubar.app
  echo "Installed to ~/Applications and launched"
fi
