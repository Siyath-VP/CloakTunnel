#!/bin/sh
# Install TCP over SSL Tunnel for the current user (no sudo needed).
#   sh install.sh             install or update
#   sh install.sh --uninstall remove the app (profiles in ~/.config are kept)
set -eu

APP_ID=io.github.tost.Tunnel
SRC=$(cd "$(dirname "$0")" && pwd)
DATA_HOME=${XDG_DATA_HOME:-$HOME/.local/share}
DEST=$DATA_HOME/tcp-over-ssl-tunnel
BIN=$HOME/.local/bin/tcp-over-ssl-tunnel
DESKTOP=$DATA_HOME/applications/$APP_ID.desktop
ICON=$DATA_HOME/icons/hicolor/scalable/apps/$APP_ID.svg

refresh() {
    command -v update-desktop-database >/dev/null && update-desktop-database -q "$DATA_HOME/applications" || true
    command -v gtk4-update-icon-cache >/dev/null && gtk4-update-icon-cache -q -t "$DATA_HOME/icons/hicolor" 2>/dev/null || true
}

if [ "${1:-}" = "--uninstall" ]; then
    rm -rf "$DEST"
    rm -f "$BIN" "$DESKTOP" "$ICON"
    refresh
    echo "Removed. Your profiles are still in ~/.config/tcp-over-ssl-tunnel."
    exit 0
fi

missing=""
/usr/bin/python3 -c 'import gi; gi.require_version("Gtk", "4.0"); gi.require_version("Adw", "1")' 2>/dev/null \
    || missing="$missing python3-gi gir1.2-adw-1"
command -v ssh >/dev/null || missing="$missing openssh-client"
if [ -n "$missing" ]; then
    echo "Missing packages. Install them first:"
    echo "  sudo apt install$missing"
    exit 1
fi
if [ ! -x /usr/sbin/nft ] && ! command -v nft >/dev/null || ! command -v pkexec >/dev/null; then
    echo "Note: “Route all traffic” needs nftables and pkexec: sudo apt install nftables pkexec"
fi

rm -rf "$DEST"
mkdir -p "$DEST" "$(dirname "$BIN")" "$(dirname "$DESKTOP")" "$(dirname "$ICON")"
cp -r "$SRC/tost" "$SRC/data" "$SRC/tcp-over-ssl-tunnel" "$DEST/"
find "$DEST" -name __pycache__ -prune -exec rm -rf {} +
chmod 755 "$DEST/tcp-over-ssl-tunnel"
ln -sf "$DEST/tcp-over-ssl-tunnel" "$BIN"
cp "$SRC/data/icons/hicolor/scalable/apps/$APP_ID.svg" "$ICON"
sed "s|@EXEC@|\"$DEST/tcp-over-ssl-tunnel\"|" "$SRC/data/$APP_ID.desktop" > "$DESKTOP"
refresh

echo "Installed. Open “TCP over SSL Tunnel” from your app grid, or run: tcp-over-ssl-tunnel"
