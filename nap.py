#!/usr/bin/env python3
import os
import sys
import time
import asyncio
import socket
import yaml
import subprocess
import threading
import logging
import requests
import rumps
import signal
from datetime import datetime
from Quartz import CGSessionCopyCurrentDictionary
from fastapi import FastAPI, Request, Response
from fastapi.responses import StreamingResponse
import uvicorn
import AppKit

# Hide from Dock
AppKit.NSBundle.mainBundle().infoDictionary()['LSUIElement'] = '1'

# Set up logging with rotation (5MB x 3 files)
LOG_FILE = os.path.expanduser("~/Library/Logs/nap.log")
from logging.handlers import RotatingFileHandler

log_handler = RotatingFileHandler(
    LOG_FILE, 
    maxBytes=5*1024*1024,  # 5MB
    backupCount=3
)
log_handler.setFormatter(logging.Formatter('%(asctime)s - %(levelname)s - %(message)s'))

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        log_handler,
        logging.StreamHandler(sys.stdout)
    ]
)

CONFIG_PATH = os.path.expanduser("~/vibecoding/nap/config.yaml")

def load_config():
    with open(CONFIG_PATH, 'r') as f:
        return yaml.safe_load(f)

# --- Core Functions ---

def is_mac_locked():
    dict_obj = CGSessionCopyCurrentDictionary()
    return dict_obj.get("CGSSessionScreenIsLocked", False) if dict_obj else False

def get_pc_gpu_load(ip, user):
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=3", f"{user}@{ip}", 
           "nvidia-smi --query-gpu=utilization.gpu --format=csv,noheader,nounits"]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        if result.returncode == 0:
            return int(result.stdout.strip())
    except:
        pass
    return None

def wake_pc(mac, ip=None):
    # Sanitize MAC address: wakeonlan prefers colons
    mac = mac.replace('-', ':')
    logging.info(f"Waking PC: {mac} (IP: {ip or 'broadcast'})")
    
    # Use absolute path for wakeonlan
    wol_path = "/opt/homebrew/bin/wakeonlan"
    if not os.path.exists(wol_path):
        wol_path = "wakeonlan" # Fallback
    
    cmd = [wol_path, mac]
    if ip:
        # Some routers/setups prefer broadcasting to the specific IP's subnet
        cmd.extend(["-i", ip])
        
    subprocess.run(cmd, capture_output=True)

def sleep_pc(ip, user):
    logging.info(f"Sleeping PC: {ip}")
    cmd = ["ssh", "-o", "BatchMode=yes", f"{user}@{ip}", "rundll32.exe powrprof.dll,SetSuspendState 0,1,0"]
    try:
        subprocess.run(cmd, timeout=5)
        return True
    except:
        return False

def check_pc_alive(ip):
    try:
        subprocess.run(["ping", "-c", "1", "-W", "500", ip], capture_output=True, check=True)
        return True
    except:
        return False

def has_active_ssh_to_pc(ip):
    """Check if there are any active SSH connections to the PC from this Mac."""
    try:
        # Check for SSH processes connecting to the PC IP
        result = subprocess.run(
            ["pgrep", "-f", f"ssh.*{ip}"],
            capture_output=True, text=True
        )
        if result.returncode == 0 and result.stdout.strip():
            pids = result.stdout.strip().split('\n')
            for pid in pids:
                # Get the full command line to check what kind of SSH it is
                ps_result = subprocess.run(
                    ["ps", "-o", "command=", "-p", pid],
                    capture_output=True, text=True
                )
                if ps_result.returncode == 0:
                    cmd = ps_result.stdout.strip()
                    # Skip ControlMaster mux processes (they're just connection pools)
                    if "[mux]" in cmd:
                        continue
                    # Skip our own BatchMode monitoring calls
                    if "BatchMode=yes" in cmd:
                        continue
                    # Skip nvidia-smi queries
                    if "nvidia-smi" in cmd:
                        continue
                    # This is a real user SSH session
                    logging.info(f"Active SSH detected: {cmd[:60]}...")
                    return True
        return False
    except:
        return False

# --- Proxy Server (FastAPI) ---

app = FastAPI()
PC_STATUS = {"last_gpu": 0, "is_online": False, "waking": False}
REQUEST_SESSION = requests.Session()

def is_port_open(ip, port, timeout_s=0.2):
    try:
        with socket.create_connection((ip, port), timeout=timeout_s):
            return True
    except OSError:
        return False

def any_port_open(ip, ports, timeout_s=0.2):
    for port in ports:
        if is_port_open(ip, port, timeout_s=timeout_s):
            return port
    return None

async def wait_for_ports(ip, ports, timeout_s, interval_s=0.2):
    start = time.monotonic()
    while time.monotonic() - start < timeout_s:
        port = await asyncio.to_thread(any_port_open, ip, ports, 0.2)
        if port is not None:
            return port
        await asyncio.sleep(interval_s)
    return None

@app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"])
async def proxy_handler(request: Request, path: str):
    config = load_config()
    target_ip = config['pc']['ip']
    target_ports = config['pc'].get('ai_ports', [11434])
    
    # Auto-wake logic
    if not await asyncio.to_thread(check_pc_alive, target_ip):
        logging.info("Proxy request detected but PC is offline. Waking up...")
        PC_STATUS["waking"] = True  # Notify UI
        await asyncio.to_thread(wake_pc, config['pc']['mac'], target_ip)
        
        # Wait for PC to respond (max timeout)
        timeout = config['proxy'].get('wake_timeout', 30)
        ready_port = await wait_for_ports(target_ip, target_ports, timeout_s=timeout, interval_s=0.2)
        PC_STATUS["waking"] = False  # Clear flag
        if ready_port is None:

            # Timeout reached - return friendly error
            logging.error(f"PC failed to wake within {timeout}s")
            return Response(
                content=f"""
                <html>
                <head><title>PC AI Gateway - Timeout</title></head>
                <body style="font-family: -apple-system, sans-serif; padding: 40px; text-align: center;">
                    <h1>⏰ Wake Timeout</h1>
                    <p>Your PC didn't respond within {timeout} seconds.</p>
                    <p>Please check:</p>
                    <ul style="text-align: left; display: inline-block;">
                        <li>PC is plugged in and WOL is enabled in BIOS</li>
                        <li>Network adapter has "Wake on Magic Packet" enabled</li>
                        <li>Try manually waking with <code>nap wake</code></li>
                    </ul>
                    <p><a href="javascript:location.reload()">🔄 Retry</a></p>
                </body>
                </html>
                """,
                status_code=504,
                media_type="text/html"
            )
    
    # Forward the request
    target_port = target_ports[0]
    url = f"http://{target_ip}:{target_port}/{path}"
    
    method = request.method
    headers = {k: v for k, v in request.headers.items() if k.lower() != 'host'}
    body = await request.body()
    
    try:
        # Stream the request back to the client (vital for LLMs)
        resp = REQUEST_SESSION.request(
            method=method,
            url=url,
            headers=headers,
            data=body,
            stream=True,
            timeout=300  # 5 min timeout for long AI requests
        )
        
        def generate():
            try:
                for chunk in resp.iter_content(chunk_size=1024):
                    yield chunk
            finally:
                resp.close()

        return StreamingResponse(generate(), status_code=resp.status_code, headers=dict(resp.headers))
    except requests.exceptions.Timeout:
        logging.error(f"Request to PC timed out after 5min")
        return Response(
            content="<h1>⏱️ Request Timeout</h1><p>The AI model took too long to respond.</p>",
            status_code=504,
            media_type="text/html"
        )
    except Exception as e:
        logging.error(f"Proxy error: {e}")
        return Response(
            content=f"<h1>❌ Gateway Error</h1><p>{e}</p>",
            status_code=502,
            media_type="text/html"
        )

# --- UI & Daemon Logic ---

class PCSleepApp(rumps.App):
    def __init__(self):
        super(PCSleepApp, self).__init__("🤖", quit_button="Quit App")
        self.config = load_config()
        self.pc_ip = self.config['pc']['ip']
        self.pc_user = self.config['pc']['user']
        self.threshold = self.config['pc']['gpu_threshold']
        self.wait_minutes = self.config['pc']['wait_time_minutes']
        self.check_interval = self.config.get('mac', {}).get('check_interval', 10)
        self.manual_override = False
        
        self.next_check_time = 0
        self.low_load_start_time = None
        self.was_locked = False
        self.manual_item = rumps.MenuItem("Manual Override: OFF", callback=self.on_toggle_manual)
        
        # UI Setup
        self.status_item = rumps.MenuItem("Status: Checking...", callback=None)
        self.gpu_item = rumps.MenuItem("GPU Load: --", callback=None)
        self.menu = [
            self.status_item,
            self.gpu_item,
            None, # Separator
            self.manual_item,
            None,
            rumps.MenuItem("Wake PC Now", callback=self.on_wake),
            rumps.MenuItem("Sleep PC Now", callback=self.on_sleep),
            None,
            rumps.MenuItem("Open Config", callback=self.on_open_config),
            rumps.MenuItem("View Logs", callback=self.on_view_logs),
        ]
        
        # Start background threads
        threading.Thread(target=self.daemon_loop, daemon=True).start()
        if self.config.get('proxy', {}).get('enabled', True):
            threading.Thread(target=self.run_proxy, daemon=True).start()

    def set_manual_override(self, enabled):
        self.manual_override = enabled
        self.manual_item.title = "Manual Override: ON (Disable)" if enabled else "Manual Override: OFF"

    def run_proxy(self):
        port = self.config['proxy'].get('listen_port', 11435)
        logging.info(f"Starting Proxy on port {port}")
        uvicorn.run(app, host="127.0.0.1", port=port, log_level="error")

    def daemon_loop(self):
        logging.info("Status Monitoring Loop started.")
        while True:
            try:
                # Check if proxy is waking PC - show immediate feedback
                if PC_STATUS.get("waking"):
                    self.title = "🤖"
                    self.status_item.title = "Status: WAKING..."
                    time.sleep(1)
                    continue

                
                # Use a short timeout for checks to keep loop responsive
                alive = check_pc_alive(self.pc_ip)
                is_locked = is_mac_locked()
                PC_STATUS["is_online"] = alive
                now = time.time()

                
                if alive:
                    # Added a timeout to SSH via get_pc_gpu_load to avoid hanging
                    gpu = get_pc_gpu_load(self.pc_ip, self.pc_user)
                    PC_STATUS["last_gpu"] = gpu if gpu is not None else "--"
                    
                    self.status_item.title = "Status: ONLINE"
                    self.gpu_item.title = f"GPU Load: {gpu}%" if gpu is not None else "GPU Load: Error"
                    self.title = "🤖"
                    
                    is_idle = gpu is not None and gpu < self.threshold
                    idle_threshold_s = max(1, int(self.wait_minutes * 60))

                    # --- LOGIC A: LOCK TRIGGER ---
                    if (not self.manual_override) and is_locked and not self.was_locked:
                        if is_idle:
                            # Check for active SSH connections before sleeping
                            if has_active_ssh_to_pc(self.pc_ip):
                                logging.info(f"Lock Event: PC is idle ({gpu}%), but active SSH detected. Skipping sleep.")
                            else:
                                logging.info(f"Lock Event: PC is already idle ({gpu}%). Sleeping immediately.")
                                sleep_pc(self.pc_ip, self.pc_user)
                            self.low_load_start_time = None
                        else:
                            logging.info(f"Lock Event: PC is currently busy ({gpu}%). Will sleep after 1 min of continuous idleness.")
                            self.low_load_start_time = None

                    # --- LOGIC B: CONTINUOUS IDLE MONITOR (1 MIN) ---
                    if (not self.manual_override) and is_idle:
                        if self.low_load_start_time is None:
                            self.low_load_start_time = now
                            logging.info(f"Idle detect: PC is idle ({gpu}%). Starting {idle_threshold_s}s countdown...")
                        
                        elapsed = now - self.low_load_start_time
                        if elapsed >= idle_threshold_s:
                            # Check for active SSH connections before sleeping
                            if has_active_ssh_to_pc(self.pc_ip):
                                logging.info("Idle policy: Would sleep, but active SSH connection detected. Skipping.")
                                self.low_load_start_time = now  # Reset timer
                            else:
                                logging.info(f"Idle policy: PC idle for {elapsed:.0f}s. Sleeping.")
                                sleep_pc(self.pc_ip, self.pc_user)
                                self.low_load_start_time = None
                        else:
                            # Log every 20s or so to avoid flooding but show progress
                            if int(elapsed) % 20 < 10:
                                logging.info(f"Idle monitoring: {elapsed:.0f}s/{idle_threshold_s}s (Mac Locked: {is_locked})")
                    else:
                        if self.low_load_start_time is not None:
                            logging.info(f"Monitor Reset: PC became busy ({gpu}%).")
                        self.low_load_start_time = None
                else:
                    self.status_item.title = "Status: OFFLINE/SLEEPING"
                    self.gpu_item.title = "GPU Load: --"
                    self.title = "💤"
                    self.low_load_start_time = None
                
                if self.manual_override:
                    self.title = "👨"
                    if alive:
                        self.status_item.title = "Status: ONLINE (Manual Override)"
                    else:
                        self.status_item.title = "Status: OFFLINE (Manual Override)"

                self.was_locked = is_locked
                    
            except Exception as e:
                logging.error(f"Daemon error: {e}")
            
            time.sleep(self.check_interval)

    def on_wake(self, _):
        self.set_manual_override(True)
        wake_pc(self.config['pc']['mac'], self.config['pc']['ip'])
        self.title = "👨"  # Immediate feedback
        self.status_item.title = "Status: WAKING..."
        rumps.notification("Nap", "Waking PC", f"Sending packet to {self.config['pc']['mac']}")

    def on_sleep(self, _):
        self.set_manual_override(False)  # Disable override when manually sleeping
        self.title = "💤"  # Immediate feedback
        self.status_item.title = "Status: SLEEPING..."
        if sleep_pc(self.pc_ip, self.pc_user):
            rumps.notification("Nap", "Sleeping PC", "Success")
        else:
            rumps.notification("Nap", "Sleeping PC", "Failed (check SSH)")

    def on_toggle_manual(self, _):
        self.set_manual_override(not self.manual_override)
        state = "ON" if self.manual_override else "OFF"
        rumps.notification("Nap", "Manual Override", f"{state}")

    def on_open_config(self, _):
        subprocess.run(["open", CONFIG_PATH])

    def on_view_logs(self, _):
        subprocess.run(["open", LOG_FILE])


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Nap")
    parser.add_argument("command", choices=["daemon", "wake", "sleep", "status"], nargs='?', default="daemon")
    args = parser.parse_args()

    config = load_config()
    
    if args.command == "daemon":
        # Ensure logs directory exists
        os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
        
        # Graceful shutdown handler
        def signal_handler(sig, frame):
            logging.info("Received shutdown signal. Exiting gracefully...")
            sys.exit(0)
        
        signal.signal(signal.SIGINT, signal_handler)
        signal.signal(signal.SIGTERM, signal_handler)
        
        # Run with crash recovery
        while True:
            try:
                logging.info("Starting Nap...")
                PCSleepApp().run()
            except Exception as e:
                logging.error(f"App crashed: {e}. Restarting in 5s...")
                time.sleep(5)
    elif args.command == "wake":
        wake_pc(config['pc']['mac'], config['pc']['ip'])
    elif args.command == "sleep":
        sleep_pc(config['pc']['ip'], config['pc']['user'])
    elif args.command == "status":
        alive = check_pc_alive(config['pc']['ip'])
        if alive:
            gpu = get_pc_gpu_load(config['pc']['ip'], config['pc']['user'])
            print(f"PC Status: ONLINE")
            print(f"GPU Load: {gpu if gpu is not None else 'Error'}%")
        else:
            print(f"PC Status: OFFLINE/SLEEPING")
