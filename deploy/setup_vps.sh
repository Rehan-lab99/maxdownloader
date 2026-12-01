#!/usr/bin/env bash
# One-time setup of MaxDownloader on a fresh Ubuntu 22.04 / 24.04 (or Debian 12) VPS. Run as root, from inside the project folder:
#     sudo bash deploy/setup_vps.sh --domain maxdownloader.in --email you@example.com
# It installs Python, ffmpeg, Node (for YouTube), the app (gunicorn + systemd) and Caddy (automatic HTTPS), and turns on the firewall.
# Safe to run again: it keeps the secrets it created before.
set -euo pipefail

DOMAIN=""; EMAIL=""; WWW_CANONICAL="1"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --domain) DOMAIN="$2"; shift 2 ;;
    --email) EMAIL="$2"; shift 2 ;;
    --apex-canonical) WWW_CANONICAL="0"; shift ;;
    *) echo "Unknown option: $1"; exit 1 ;;
  esac
done
[[ -n "$DOMAIN" && -n "$EMAIL" ]] || { echo "Usage: sudo bash deploy/setup_vps.sh --domain maxdownloader.in --email you@example.com [--apex-canonical]"; exit 1; }

ROOT="${ROOT:-}"                      # only used for testing the script without touching the real system
SKIP_APT="${SKIP_APT:-0}"             # same
APP_DIR="$ROOT/opt/maxdownloader"
ENV_FILE="$ROOT/etc/maxdownloader/maxdownloader.env"
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ "$WWW_CANONICAL" == "1" ]]; then MAIN_HOST="www.$DOMAIN"; OTHER_HOST="$DOMAIN"; else MAIN_HOST="$DOMAIN"; OTHER_HOST="www.$DOMAIN"; fi
say() { echo; echo "==> $*"; }

[[ "$SKIP_APT" == "1" || "$EUID" -eq 0 ]] || { echo "Run this with sudo."; exit 1; }

if [[ "$SKIP_APT" != "1" ]]; then
  say "1/7 Updating the system and installing packages"
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -y && apt-get upgrade -y
  apt-get install -y python3 python3-venv python3-pip ffmpeg curl unzip ufw fail2ban unattended-upgrades \
                     debian-keyring debian-archive-keyring apt-transport-https gnupg ca-certificates

  say "2/7 Installing Node.js (yt-dlp needs a JavaScript runtime for YouTube)"
  if ! command -v node >/dev/null 2>&1 || [[ "$(node -p 'process.versions.node.split(".")[0]')" -lt 20 ]]; then
    curl -fsSL https://deb.nodesource.com/setup_22.x | bash - && apt-get install -y nodejs || echo "Node install failed. YouTube may not work until Node 20+ is installed."
  fi
fi

say "3/7 Creating the app user and copying the app to /opt/maxdownloader"
if [[ "$SKIP_APT" != "1" ]]; then id -u maxdl >/dev/null 2>&1 || useradd --system --create-home --shell /usr/sbin/nologin maxdl; fi
mkdir -p "$APP_DIR" "$(dirname "$ENV_FILE")"
cp -a "$SRC_DIR"/. "$APP_DIR"/
rm -rf "$APP_DIR/venv" "$APP_DIR/__pycache__"
if [[ "$SKIP_APT" != "1" ]]; then
  python3 -m venv "$APP_DIR/venv"
  "$APP_DIR/venv/bin/pip" install --upgrade pip
  "$APP_DIR/venv/bin/pip" install -r "$APP_DIR/requirements.txt"
  chown -R maxdl:maxdl "$APP_DIR"
fi

say "4/7 Writing the settings file ($ENV_FILE)"
if [[ ! -f "$ENV_FILE" ]]; then
  rnd() { tr -dc 'A-Za-z0-9' </dev/urandom | head -c 32; }
  cat > "$ENV_FILE" <<ENVEOF
# MaxDownloader settings. After changing this file run:  sudo systemctl restart maxdownloader
SITE_URL=https://$MAIN_HOST
CONTACT_EMAIL=$EMAIL
HEALTH_KEY=$(rnd)

# YouTube: tried from this server first. If YouTube blocks the server, the home worker (home_worker.bat on your PC) takes over.
YT_PAUSED=0
WORKER_KEY=$(rnd)
YT_WORKER_FALLBACK=1

# Optional (remove the # to use):
#IG_COOKIES_FILE=/etc/maxdownloader/ig_cookies.txt
#YT_COOKIES_FILE=/etc/maxdownloader/yt_cookies.txt
#FB_COOKIES_FILE=/etc/maxdownloader/fb_cookies.txt
#PAUSED_SITES=tiktok,snapchat
#MAX_UPLOAD_MB=150
ENVEOF
  chmod 640 "$ENV_FILE"
  [[ "$SKIP_APT" == "1" ]] || chown root:maxdl "$ENV_FILE"
else
  echo "Settings file already exists, keeping it."
fi

say "5/7 Installing the service (starts on boot, restarts if it crashes)"
mkdir -p "$ROOT/etc/systemd/system"
cat > "$ROOT/etc/systemd/system/maxdownloader.service" <<'UNITEOF'
[Unit]
Description=MaxDownloader
After=network-online.target
Wants=network-online.target

[Service]
User=maxdl
Group=maxdl
WorkingDirectory=/opt/maxdownloader
EnvironmentFile=/etc/maxdownloader/maxdownloader.env
ExecStart=/opt/maxdownloader/venv/bin/gunicorn --bind 127.0.0.1:8000 --workers 1 --threads 6 --timeout 600 --graceful-timeout 30 app:app
Restart=always
RestartSec=3
PrivateTmp=yes
NoNewPrivileges=yes
ProtectSystem=full
LimitNOFILE=4096

[Install]
WantedBy=multi-user.target
UNITEOF

say "6/7 Setting up Caddy (HTTPS certificates come automatically)"
mkdir -p "$ROOT/etc/caddy"
cat > "$ROOT/etc/caddy/Caddyfile" <<CADDYEOF
{
	email $EMAIL
}

$OTHER_HOST {
	redir https://$MAIN_HOST{uri} permanent
}

$MAIN_HOST {
	encode zstd gzip
	request_body {
		max_size 160MB
	}
	reverse_proxy 127.0.0.1:8000 {
		flush_interval -1
		transport http {
			response_header_timeout 15m
			read_timeout 15m
		}
	}
}
CADDYEOF
if [[ "$SKIP_APT" != "1" ]]; then
  if ! command -v caddy >/dev/null 2>&1; then
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | tee /etc/apt/sources.list.d/caddy-stable.list >/dev/null
    apt-get update -y && apt-get install -y caddy
    # the package installs its own Caddyfile; ours was written before, so write it again
    cp -f "$ROOT/etc/caddy/Caddyfile" /etc/caddy/Caddyfile
  fi
  say "7/7 Firewall, automatic security updates, and starting everything"
  ufw allow OpenSSH && ufw allow 80/tcp && ufw allow 443/tcp && ufw --force enable
  systemctl enable --now fail2ban unattended-upgrades || true
  systemctl daemon-reload
  systemctl enable --now maxdownloader
  systemctl restart caddy
  sleep 3
  echo; systemctl --no-pager --lines=0 status maxdownloader | head -5 || true
  echo "Local check:"; curl -s -o /dev/null -w "  http://127.0.0.1:8000/  ->  HTTP %{http_code}\n" http://127.0.0.1:8000/ || true
else
  say "7/7 (test mode) firewall and service start skipped"
fi

echo
echo "Done. Your secrets are in $ENV_FILE  (HEALTH_KEY and WORKER_KEY: you will need WORKER_KEY on your home PC)."
echo "Next: point the DNS of $DOMAIN and www.$DOMAIN to this server's IP address. HTTPS starts by itself once DNS points here."
