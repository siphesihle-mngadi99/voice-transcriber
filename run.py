import socket
import sys
import os
import re
import shutil
import subprocess
import threading
import time
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import uvicorn
from voice_transcriber.config import HOST, PORT, LOG_FILE

logger = logging.getLogger("voicescribe.runner")
if not logger.handlers:
    logger.setLevel(logging.INFO)
    _fh = RotatingFileHandler(str(LOG_FILE), maxBytes=2 * 1024 * 1024, backupCount=2, encoding="utf-8")
    _fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    logger.addHandler(_fh)

# Add cloudflared directory to PATH if not already there
CLOUDFLARED_DIR = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "cloudflared"
if CLOUDFLARED_DIR.exists() and str(CLOUDFLARED_DIR) not in os.environ.get("PATH", ""):
    os.environ["PATH"] += f";{CLOUDFLARED_DIR}"


def free_port(port: int):
    """Frees the port if an orphaned process is holding it from a previous run."""
    try:
        current_pid = os.getpid()
        if sys.platform == "win32":
            cmd = f'powershell -Command "Get-NetTCPConnection -LocalPort {port} -ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess"'
            out = subprocess.check_output(cmd, shell=True, text=True).strip()
            if out:
                for p in out.splitlines():
                    p = p.strip()
                    if p.isdigit():
                        pid = int(p)
                        if pid != current_pid and pid != 0:
                            subprocess.run(f"taskkill /F /PID {pid}", shell=True, capture_output=True)
                time.sleep(0.5)
        else:
            cmd = f"lsof -t -i:{port}"
            out = subprocess.check_output(cmd, shell=True, text=True).strip()
            if out:
                for p in out.splitlines():
                    p = p.strip()
                    if p.isdigit():
                        pid = int(p)
                        if pid != current_pid and pid != 0:
                            subprocess.run(f"kill -9 {pid}", shell=True, capture_output=True)
                time.sleep(0.5)
    except Exception:
        pass


def get_local_ip() -> str:
    """Finds the local network IP of this machine for mobile / Wi-Fi sharing."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
    except Exception:
        ip = "127.0.0.1"
    finally:
        s.close()
    return ip


def start_ngrok_tunnel(port: int, authtoken: str, domain: Optional[str] = None) -> Optional[str]:
    """Starts an ngrok tunnel using the official ngrok SDK. Must be called
    synchronously BEFORE any asyncio event loop starts (i.e., before uvicorn.run).
    The listener is stored as a module-level global to prevent garbage collection.
    """
    global _NGROK_LISTENER
    try:
        import ngrok as ngrok_sdk
        ngrok_sdk.set_auth_token(authtoken.strip())
        kwargs = {}
        if domain and domain.strip():
            kwargs["domain"] = domain.strip().replace("https://", "").replace("http://", "").rstrip("/")
        listener = ngrok_sdk.forward(port, **kwargs)
        url = listener.url()
        if url and url.startswith("http://"):
            url = "https://" + url[len("http://"):]
        # Pin to module global so it never gets garbage collected
        _NGROK_LISTENER = listener
        logger.info("Ngrok tunnel active at %s", url)
        return url
    except Exception as e:
        logger.error("Ngrok tunnel failed: %s: %s", type(e).__name__, e)
        print(f" [!] Ngrok tunnel failed: {type(e).__name__}: {e}")
        return None


def start_ngrok_watchdog(port: int, authtoken: str, domain: Optional[str], public_url: str):
    """Monitors the public ngrok endpoint every 60s and reconnects after sleep/Wi-Fi drops."""
    import requests

    def _watch():
        failures = 0
        while True:
            time.sleep(60)
            try:
                res = requests.get(f"{public_url}/api/auth/status", timeout=8)
                if res.status_code < 500:
                    failures = 0
                    continue
            except Exception:
                pass
            failures += 1
            if failures >= 2:
                logger.warning("Ngrok endpoint unreachable (%d checks) — attempting reconnect...", failures)
                try:
                    import ngrok as ngrok_sdk
                    ngrok_sdk.kill()
                except Exception:
                    pass
                time.sleep(2)
                new_url = start_ngrok_tunnel(port, authtoken, domain)
                if new_url:
                    logger.info("Ngrok tunnel reconnected: %s", new_url)
                    failures = 0

    t = threading.Thread(target=_watch, name="ngrok-watchdog", daemon=True)
    t.start()


# Module-level reference to keep the ngrok listener alive
_NGROK_LISTENER = None


def start_tunnel_thread(port: int, on_url_found):
    """Spawns cloudflared tunnel in the background and searches for the public HTTPS link."""
    cloudflared_bin = shutil.which("cloudflared")
    if not cloudflared_bin:
        fallback = CLOUDFLARED_DIR / "cloudflared.exe"
        if fallback.exists():
            cloudflared_bin = str(fallback)

    if not cloudflared_bin:
        print("\n [!] cloudflared executable not found. Running locally only.")
        return None

    cmd = [cloudflared_bin, "tunnel", "--url", f"http://localhost:{port}"]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )

    def monitor():
        url_regex = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")
        found_url = False
        for line in proc.stdout:
            if not found_url:
                match = url_regex.search(line)
                if match:
                    on_url_found(match.group(0))
                    found_url = True

    t = threading.Thread(target=monitor, daemon=True)
    t.start()
    return proc


def print_banner(public_url=None):
    local_ip = get_local_ip()
    print("\n" + "=" * 68)
    print(" [VoiceScribe] Audio Transcriber & Note Synthesizer")
    print("=" * 68)
    print(f" > Laptop (Local):      http://localhost:{PORT}")
    print(f" > Home/Office Wi-Fi:   http://{local_ip}:{PORT}")
    if public_url:
        print(f" > Global Public URL:   {public_url}  <-- [SHARE THIS!]")
        print("   (Works anywhere on 4G/5G mobile phones without Wi-Fi)")
    else:
        print(" [!] To generate a global public link for mobile / remote access:")
        print("    Run: python run.py --share")
    print("=" * 68)
    print(" Press Ctrl+C to stop the server.\n")


def main():
    # Automatically clear stale connections on port 8000
    free_port(PORT)

    share_mode = "--share" in sys.argv or "-s" in sys.argv
    tunnel_proc = None
    ngrok_active = False

    ngrok_token = os.getenv("NGROK_AUTHTOKEN", "").strip()
    ngrok_domain = os.getenv("NGROK_DOMAIN", "").strip()

    if share_mode:
        if ngrok_token:
            print(" Starting Permanent Ngrok Tunnel...")
            public_url = start_ngrok_tunnel(PORT, ngrok_token, ngrok_domain)
            if public_url:
                ngrok_active = True
                start_ngrok_watchdog(PORT, ngrok_token, ngrok_domain, public_url)
                print_banner(public_url=public_url)
            else:
                print(" [!] Ngrok failed. Falling back to Cloudflare Tunnel...")
                public_url_container = []

                def on_url(url):
                    public_url_container.append(url)
                    print_banner(public_url=url)

                tunnel_proc = start_tunnel_thread(PORT, on_url)
                for _ in range(20):
                    if public_url_container:
                        break
                    time.sleep(0.2)
                if not public_url_container:
                    print_banner()
        else:
            print(" Starting Cloudflare Tunnel... please wait a few seconds...")
            public_url_container = []

            def on_url(url):
                public_url_container.append(url)
                print_banner(public_url=url)

            tunnel_proc = start_tunnel_thread(PORT, on_url)
            for _ in range(20):
                if public_url_container:
                    break
                time.sleep(0.2)
            if not public_url_container:
                print_banner()
    else:
        print_banner()

    try:
        uvicorn.run(
            "voice_transcriber.api.routes:app",
            host=HOST,
            port=PORT,
            log_level="warning",
            reload="--dev" in sys.argv,
        )
    finally:
        if tunnel_proc:
            print("\nShutting down Cloudflare Tunnel...")
            tunnel_proc.terminate()
        if ngrok_active:
            try:
                import ngrok as ngrok_sdk
                print("\nShutting down Ngrok Tunnel...")
                ngrok_sdk.kill()
            except Exception:
                pass


if __name__ == "__main__":
    main()
