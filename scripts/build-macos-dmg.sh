#!/usr/bin/env bash
# Gera "CLI Proxy.app" + DMG instalavel (arrastar para /Applications).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
VERSION="0.1.0"
APP_NAME="CLI Proxy"
BUILD_DIR="$ROOT/dist/macos"
APP_DIR="$BUILD_DIR/$APP_NAME.app"
DMG_PATH="$ROOT/dist/CLI-Proxy-$VERSION-macOS-arm64.dmg"
STAGING="$BUILD_DIR/dmg-root"

python3 "$ROOT/assets/generate_icon.py"
cargo build --release --manifest-path "$ROOT/proxy-tray/Cargo.toml"

rm -rf "$APP_DIR" "$STAGING"
mkdir -p "$APP_DIR/Contents/MacOS" "$APP_DIR/Contents/Resources" "$STAGING"
cp "$ROOT/proxy-tray/target/release/proxy-tray" "$APP_DIR/Contents/MacOS/proxy-tray"
cp "$ROOT/proxy.py" "$APP_DIR/Contents/Resources/proxy.py"
# MiniLM (classificacao semantica) e dataset curado local (fallback)
if [ -f "$HOME/.config/cli-proxy/models/minilm-l6-int8.onnx" ]; then
  mkdir -p "$APP_DIR/Contents/Resources/models"
  cp "$HOME/.config/cli-proxy/models/minilm-l6-int8.onnx" "$APP_DIR/Contents/Resources/models/"
  cp "$HOME/.config/cli-proxy/models/vocab.txt" "$APP_DIR/Contents/Resources/models/" 2>/dev/null || true
fi
cp "$ROOT/proxy-tray/assets/AppIcon.icns" "$APP_DIR/Contents/Resources/AppIcon.icns"
chmod +x "$APP_DIR/Contents/MacOS/proxy-tray"

cat > "$APP_DIR/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleExecutable</key><string>proxy-tray</string>
<key>CFBundleIdentifier</key><string>com.cliproxy.tray</string>
<key>CFBundleName</key><string>CLI Proxy</string>
<key>CFBundleDisplayName</key><string>CLI Proxy</string>
<key>CFBundlePackageType</key><string>APPL</string>
<key>CFBundleShortVersionString</key><string>$VERSION</string>
<key>CFBundleVersion</key><string>1</string>
<key>CFBundleIconFile</key><string>AppIcon.icns</string>
<key>LSMinimumSystemVersion</key><string>11.0</string>
<key>NSHighResolutionCapable</key><true/>
<key>LSApplicationCategoryType</key><string>public.app-category.utilities</string>
</dict></plist>
PLIST

cat > "$STAGING/Leia-me.txt" <<TXT
CLI Proxy — instalaçao
1) Arraste "CLI Proxy.app" para a pasta Aplicacoes.
2) Abra o app: o icone fica na barra de menus (topo direito da tela).
3) APIs locais: OpenAI http://127.0.0.1:8787/v1  |  Anthropic http://127.0.0.1:8787 (/v1/messages)
4) Chave gerada em ~/.config/cli-proxy/api-key — botao "Copiar chave" no painel (aba Ajustes).
Se o macOS bloquear a 1a abertura (app sem notarizacao), clique com o botao direito > Abrir.
TXT

codesign --force --deep --sign - "$APP_DIR"
cp -R "$APP_DIR" "$STAGING/"
ln -s /Applications "$STAGING/Applications"
hdiutil create -volname "$APP_NAME" -srcfolder "$STAGING" -ov -format UDZO "$DMG_PATH"
codesign --verify --deep --strict "$APP_DIR"
hdiutil verify "$DMG_PATH" >/dev/null
# apaga as copias intermediarias do .app (fica so o DMG instalador):
# evita copias duplicadas aparecendo no Launchpad/Spotlight
rm -rf "$BUILD_DIR"
echo "OK: $DMG_PATH"
