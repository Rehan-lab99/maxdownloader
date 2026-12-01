"""Run this on YOUR OWN computer (the one with the home internet connection).

YouTube blocks the IP addresses of hosting companies like Render, but accepts a normal home connection. This script:
  1. starts a small copy of the website that only does the YouTube work,
  2. opens a free Cloudflare "quick tunnel" to it (no account needed), and
  3. tells the website server where to find it, every 30 seconds.
While this window is open, the YouTube tools work on the website. Close it and they show "offline" politely.

Needs: WORKER_KEY (the same secret text as on the website server) and cloudflared (winget install --id Cloudflare.cloudflared).
"""
import os
import re
import subprocess
import sys
import threading
import time

import requests

SITE = os.environ.get("SITE_URL", "https://www.maxdownloader.in").rstrip("/")
KEY = os.environ.get("WORKER_KEY", "")
PORT = int(os.environ.get("WORKER_PORT", "5001"))
if not KEY:
    sys.exit("Set WORKER_KEY first. It must be the same secret text that is set on the website server.")

os.environ.update({"WORKER_ONLY": "1", "YT_PAUSED": "0", "NO_BROWSER": "1"})
os.environ.pop("YT_USE_WORKER", None)
state = {"url": ""}


def serve():
    import app
    app.app.run(host="127.0.0.1", port=PORT, debug=False, threaded=True)


def keep_tunnel():
    while True:
        try:
            proc = subprocess.Popen(["cloudflared", "tunnel", "--url", f"http://127.0.0.1:{PORT}", "--no-autoupdate"],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        except FileNotFoundError:
            print("cloudflared was not found. Install it, then restart this window:  winget install --id Cloudflare.cloudflared")
            time.sleep(20)
            continue
        for line in proc.stdout:
            found = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", line)
            if found and found.group(0) != state["url"]:
                state["url"] = found.group(0)
                print("Tunnel address:", state["url"])
        state["url"] = ""
        print("The tunnel stopped. Starting it again in 5 seconds...")
        time.sleep(5)


def heartbeat():
    announced = ""
    while True:
        url = state["url"]
        if url:
            if url != announced:
                time.sleep(8)            # a brand new tunnel address needs a few seconds before it answers
            try:
                r = requests.post(f"{SITE}/worker/register", json={"url": url}, headers={"X-Worker-Key": KEY}, timeout=20)
                note = "connected" if r.status_code == 200 else "the website refused it (check WORKER_KEY and YT_USE_WORKER on the server)"
                print(time.strftime("%H:%M:%S"), f"website answered {r.status_code}: {note}")
                announced = url if r.status_code == 200 else ""
            except requests.RequestException as exc:
                print("Could not reach the website:", exc.__class__.__name__)
        time.sleep(30 if announced else 3)          # look every 3 s until connected, then report every 30 s


if __name__ == "__main__":
    print(f"Home worker for {SITE}. Keep this window open. Press Ctrl+C to stop.")
    threading.Thread(target=serve, daemon=True).start()
    threading.Thread(target=keep_tunnel, daemon=True).start()
    threading.Thread(target=heartbeat, daemon=True).start()
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
