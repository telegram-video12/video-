"""Start the site:  python -m app   (phone: type tv · Windows: the desktop icon)"""
import os
import shutil
import socket
import subprocess
import threading
import webbrowser

import uvicorn

from .main import create_app


def lan_address() -> str | None:
    """This device's address on the home Wi-Fi (for opening the site from another device)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))  # no packet is sent; picks the outgoing interface
            ip = s.getsockname()[0]
        return None if ip.startswith("127.") else ip
    except OSError:
        return None


def port_in_use(port: int) -> bool:
    """Something (an earlier copy of the site) already answers on this port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8000") or 8000)
    # HOST=0.0.0.0: other devices on the Wi-Fi may open the site (the computer).
    # Not set (the phone): the site still listens on the Wi-Fi, but ONLY a TV that was handed a video
    # (Chromecast, with a one-time key) gets an answer; everything else from outside is refused.
    host = os.getenv("HOST") or "0.0.0.0"
    if not os.getenv("HOST"):
        os.environ["LOCAL_ONLY"] = "1"
    url = f"http://localhost:{port}"
    if port_in_use(port):  # the site is already running (e.g. from before, in the background)
        print(f"\n  *** The site is ALREADY running. Just open in the browser: {url}")
        print("  To restart it, type:   pkill -f 'python -m app'   and then:   tv\n")
        raise SystemExit(0)
    print(f"\n  *** The site is running! Open in the browser: {url}")
    if lan_address():
        if os.getenv("LOCAL_ONLY") == "1":
            print(f"  TV address (same Wi-Fi): http://{lan_address()}:{port}")
            print("  (first allow it on the site: Settings > TV viewing)")
        else:
            print(f"  From your phone or TV (same Wi-Fi): http://{lan_address()}:{port}")
    print("  To stop: CTRL+C (or close this window)\n")
    if os.getenv("NO_BROWSER") != "1":
        if shutil.which("termux-open-url"):
            threading.Timer(2.5, lambda: subprocess.run(["termux-open-url", url], check=False)).start()
        elif os.name == "nt":
            threading.Timer(2.5, lambda: webbrowser.open(url)).start()
    uvicorn.run(create_app(), host=host, port=port, log_level="warning")
