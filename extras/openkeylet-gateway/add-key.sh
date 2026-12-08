#!/usr/bin/env bash
# Add one API key to the phone vault. Input is hidden and never written to a file.
set -euo pipefail
cd "$(dirname "$0")"
okl() { docker compose ${OKL_PROJECT:+-p "$OKL_PROJECT"} exec -T gateway openkeylet "$@"; }
read -rp "Item name (e.g. GitHub): " name
read -rp "Variable name (e.g. GITHUB_TOKEN, OPENAI_API_KEY): " var
read -rsp "Paste the key (hidden): " value; echo
printf '%s=%s\n' "$var" "$value" | okl add --name "$name" --stdin >/dev/null
unset value
if okl vault show "$name" | grep -q '"kind": "url"'; then
  echo "Added \"$name\", locked to its service URL."
else
  okl vault disable "$name" >/dev/null
  echo "\"$name\" got no service URL, so it was added DISABLED. It could otherwise be sent anywhere."
fi
