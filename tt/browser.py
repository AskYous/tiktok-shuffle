"""Keeps one Chrome alive on its own profile, driven over CDP.

Usage:
  python3 tt/browser.py up      # start Chrome (log into TikTok in the window once)
  python3 tt/browser.py status  # is it reachable?
"""
import json
import os
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
PROFILE = os.environ.get("PROFILE_DIR") or os.path.join(HERE, "profile")
PORT = 9333
PID_FILE = os.path.join(HERE, ".chrome.pid")
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"


def endpoint():
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json/version", timeout=0.5) as r:
            return json.load(r)
    except Exception:
        return None


def up():
    if endpoint():
        print("already running")
        return
    os.makedirs(PROFILE, exist_ok=True)
    args = [
        CHROME,
        f"--user-data-dir={PROFILE}",
        f"--remote-debugging-port={PORT}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-timer-throttling",
        "--disable-renderer-backgrounding",
        "https://www.tiktok.com/",
    ]
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    with open(PID_FILE, "w") as fh:
        fh.write(str(proc.pid))
    for _ in range(60):
        if endpoint():
            print("chrome up on port", PORT)
            return
        time.sleep(0.5)
    print("chrome did not start")


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "up":
        up()
    elif cmd == "status":
        info = endpoint()
        print(json.dumps({"running": bool(info), "browser": info.get("Browser") if info else None}, indent=2))


if __name__ == "__main__":
    main()
