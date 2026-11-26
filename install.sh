#!/bin/sh
# Install CloakTunnel for the current user (no sudo needed).
#   sh install.sh             install or update
#   sh install.sh --uninstall remove the app (profiles in ~/.config are kept)
set -eu

APP_ID=io.github.cloaktunnel.CloakTunnel
SRC=$(cd "$(dirname "$0")" && pwd)
DATA_HOME=${XDG_DATA_HOME:-$HOME/.local/share}
DEST=$DATA_HOME/cloaktunnel
BIN=$HOME/.local/bin/cloaktunnel
DESKTOP=$DATA_HOME/applications/$APP_ID.desktop
ICON=$DATA_HOME/icons/hicolor/scalable/apps/$APP_ID.svg

refresh() {
    command -v update-desktop-database >/dev/null && update-desktop-database -q "$DATA_HOME/applications" || true
    command -v gtk4-update-icon-cache >/dev/null && gtk4-update-icon-cache -q -t "$DATA_HOME/icons/hicolor" 2>/dev/null || true
}

remove_legacy() {  # the app was called "TCP over SSL Tunnel" before
    rm -rf "$DATA_HOME/tcp-over-ssl-tunnel"
    rm -f "$HOME/.local/bin/tcp-over-ssl-tunnel" "$DATA_HOME/applications/io.github.tost.Tunnel.desktop" \
          "$DATA_HOME/icons/hicolor/scalable/apps/io.github.tost.Tunnel.svg"
}

if [ "${1:-}" = "--uninstall" ]; then
    rm -rf "$DEST"
    rm -f "$BIN" "$DESKTOP" "$ICON"
    remove_legacy
    refresh
    echo "Removed. Your profiles are still in ~/.config/cloaktunnel."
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
remove_legacy
mkdir -p "$DEST" "$(dirname "$BIN")" "$(dirname "$DESKTOP")" "$(dirname "$ICON")"
cp -r "$SRC/cloaktunnel" "$SRC/bin" "$SRC/data" "$DEST/"
find "$DEST" -name __pycache__ -prune -exec rm -rf {} +
chmod 755 "$DEST/bin/cloaktunnel"
ln -sf "$DEST/bin/cloaktunnel" "$BIN"
cp "$SRC/data/icons/hicolor/scalable/apps/$APP_ID.svg" "$ICON"
sed "s|@EXEC@|\"$DEST/bin/cloaktunnel\"|" "$SRC/data/$APP_ID.desktop" > "$DESKTOP"
refresh

echo "Installed. Open “CloakTunnel” from your app grid, or run: cloaktunnel"
