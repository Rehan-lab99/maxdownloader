#!/usr/bin/env bash
# Put a newer version of the app on the server. Upload the new zip, then:
#     sudo bash /opt/maxdownloader/deploy/update.sh /path/to/yt-saver-seo.zip
set -euo pipefail
ZIP="${1:-}"; [[ -f "$ZIP" ]] || { echo "Usage: sudo bash update.sh /path/to/yt-saver-seo.zip"; exit 1; }
[[ "$EUID" -eq 0 ]] || { echo "Run this with sudo."; exit 1; }
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
unzip -q "$ZIP" -d "$TMP"
SRC="$(find "$TMP" -maxdepth 2 -name app.py -printf '%h\n' | head -1)"; [[ -n "$SRC" ]] || { echo "app.py not found in the zip."; exit 1; }
cp -a /opt/maxdownloader "/opt/maxdownloader.backup.$(date +%Y%m%d-%H%M%S)"        # a copy to go back to
find /opt -maxdepth 1 -name 'maxdownloader.backup.*' | sort | head -n -3 | xargs -r rm -rf   # keep the last 3 backups
rsync -a --delete --exclude venv "$SRC"/ /opt/maxdownloader/ 2>/dev/null || { cp -a "$SRC"/. /opt/maxdownloader/; }
/opt/maxdownloader/venv/bin/pip install -q -r /opt/maxdownloader/requirements.txt
chown -R maxdl:maxdl /opt/maxdownloader
systemctl restart maxdownloader
sleep 3
curl -s -o /dev/null -w "Site answers: HTTP %{http_code}\n" http://127.0.0.1:8000/
