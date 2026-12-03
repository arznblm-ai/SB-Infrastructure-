#!/usr/bin/env bash
# Run on the bot host. Only asya.service consumes this drop-in.
set -euo pipefail
keyfile=/root/.config/second-brain/openrouter.env
grep -q '^OPENROUTER_API_KEY=.' "$keyfile"
dir=/etc/systemd/system/asya.service.d
install -d "$dir"
dest="$dir/80-chat-openrouter.conf"
tmp=$(mktemp "$dir/.chat-provider.XXXXXX")
trap 'rm -f "$tmp"' EXIT
cat >"$tmp" <<'UNIT'
[Service]
EnvironmentFile=/root/.config/second-brain/openrouter.env
Environment=ASYA_HERMES_PROVIDER=openrouter
Environment=ASYA_HERMES_MODEL=deepseek/deepseek-v4.1-flash
UNIT
if ! cmp -s "$tmp" "$dest"; then
    chmod 644 "$tmp"
    mv "$tmp" "$dest"
    systemctl daemon-reload
    systemctl restart asya.service
fi
systemctl is-active asya.service
