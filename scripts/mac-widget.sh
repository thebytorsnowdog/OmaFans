#!/usr/bin/env bash
# User-level installation only. Never install a privileged helper from the plugin.
set -euo pipefail
cd "$(dirname "$0")/.."
id=community.omafans
base="$HOME/.config/omarchy/plugins"
dest="$base/$id"
[[ $EUID != 0 && ! -L $dest && ! -e $dest/.git ]] || {
  echo "Run as your desktop user. Keep any existing Git installation separate." >&2
  exit 1
}
python3 -I -S omafans.py status | jq -e '.backend == "macsmc" and .available'
omarchy plugin validate .
if [[ ${1:-} == --check ]]; then exit 0; fi
[[ $# == 0 ]] || { echo "Usage: bash scripts/mac-widget.sh [--check]" >&2; exit 1; }
mkdir -p "$base" "$HOME/.local/state/omafans"
stage=$(mktemp -d "$HOME/.local/state/omafans/widget.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
mkdir "$stage/$id"
cp manifest.json Panel.qml Service.qml omafans.py LICENSE "$stage/$id/"
omarchy plugin validate "$stage/$id"
backup=""
if [[ -e $dest ]]; then
  jq -e --arg id "$id" '.id == $id' "$dest/manifest.json" >/dev/null
  backup=$(mktemp -d "$HOME/.local/state/omafans/backup.XXXXXXXX")
  mv -T "$dest" "$backup/$id"
  echo "Backup saved in $backup/$id"
fi
if ! mv -T "$stage/$id" "$dest"; then
  if [[ -n $backup ]]; then mv -T "$backup/$id" "$dest"; fi
  exit 1
fi
omarchy-shell shell rescanPlugins
omarchy plugin enable "$id" --section right
omarchy restart shell
for attempt in {1..30}; do
  if omarchy-shell "$id.service" status | jq -e '.mac and .available and (.fan_rpms | length == 2)'; then
    exit 0
  fi
  sleep 0.5
done
echo "Widget installed but live Mac readings could not be verified." >&2
exit 1
