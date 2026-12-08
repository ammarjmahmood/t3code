#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"

mkdir -p "$HOME/.local/bin" \
         "$HOME/.local/share/t3-bridge" \
         "$HOME/.local/share/t3-native-mirror" \
         "$HOME/.config/systemd/user"

install -m 755 "$ROOT/t3-bridge/server.py" "$HOME/.local/share/t3-bridge/server.py"
install -m 755 "$ROOT/native-chat-mirror/mirror.py" "$HOME/.local/share/t3-native-mirror/mirror.py"
install -m 755 "$ROOT/freebuff-acp/freebuff-acp" "$HOME/.local/bin/freebuff-acp"

cat > "$HOME/.config/systemd/user/t3-bridge.service" <<EOF
[Unit]
Description=Universal T3 Code MCP & REST Bridge (Muse / Hark Pro / Webhooks)
After=network-online.target t3code.service

[Service]
Type=simple
ExecStart=/usr/bin/python3 $HOME/.local/share/t3-bridge/server.py
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
EOF

cat > "$HOME/.config/systemd/user/t3-native-mirror.service" <<EOF
[Unit]
Description=Mirror T3 Code Antigravity & Cursor/Grok chats into native desktop apps
After=network-online.target t3code.service

[Service]
Type=simple
ExecStart=/usr/bin/python3 $HOME/.local/share/t3-native-mirror/mirror.py --watch --interval=15
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now t3-bridge.service t3-native-mirror.service
echo "Installed t3-bridge, t3-native-mirror, and freebuff-acp."
echo "T3 Bridge Bearer Token: $HOME/.local/share/t3-bridge/token.txt"
