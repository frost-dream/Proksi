import webbrowser
import subprocess
import time
import os
import json
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from typing import List
import psutil
import threading
import pickle

app = FastAPI(title="ProxyVault Backend (Dynamic Xray)")
templates = Jinja2Templates(directory="templates")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:1593"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# --------------------
# Xray State
# --------------------
xray_process = None
uptime_start = None
current_server = None

XRAY_PATH = "xray/xray.exe"
TEMP_CONFIG = "xray/config.json"
STORAGE_FILE = "xray/storage.pkl"

# --------------------
# Persistent Storage (Pickle)
# --------------------
stats_data = {}
server_stats = {}

def load_storage():
    global stats_data, server_stats

    if os.path.exists(STORAGE_FILE):
        with open(STORAGE_FILE, "rb") as f:
            data = pickle.load(f)
            stats_data = data.get("stats_data", {})
            server_stats = data.get("server_stats", {})
    else:
        stats_data = {
            "upload_speed": 0,
            "download_speed": 0,
            "total_up": 0,
            "total_down": 0,
            "uptime_total": 0
        }
        server_stats = {}

        save_storage()

def save_storage():
    with open(STORAGE_FILE, "wb") as f:
        pickle.dump({
            "stats_data": stats_data,
            "server_stats": server_stats
        }, f)

def ensure_server_stats(server_id: str):
    if server_id not in server_stats:
        server_stats[server_id] = {
            "total_up": 0,
            "total_down": 0,
            "uptime_total": 0
        }

load_storage()

last_bytes = {"sent": 0, "recv": 0}
monitoring = False

# --------------------
# Server Model
# --------------------
class Server(BaseModel):
    id: str
    name: str
    address: str
    port: int
    uuid: str

servers: List[Server] = []


def get_latency():
    if not current_server:
        return 0
    result = subprocess.run(
        ["ping", "-n", "1", current_server.address],
        capture_output=True,
        text=True
    )
    import re
    match = re.search(r"time[=<](\d+)ms", result.stdout)
    return int(match.group(1)) if match else 0


def traffic_monitor():
    global last_bytes, monitoring

    net = psutil.net_io_counters()
    last_bytes["sent"] = net.bytes_sent
    last_bytes["recv"] = net.bytes_recv

    while monitoring:
        time.sleep(1)
        net = psutil.net_io_counters()

        sent_diff = net.bytes_sent - last_bytes["sent"]
        recv_diff = net.bytes_recv - last_bytes["recv"]

        stats_data["upload_speed"] = sent_diff / 1024 / 1024
        stats_data["download_speed"] = recv_diff / 1024 / 1024

        stats_data["total_up"] += sent_diff
        stats_data["total_down"] += recv_diff
        stats_data["uptime_total"] += 1

        if current_server:
            ensure_server_stats(current_server.id)
            server_stats[current_server.id]["total_up"] += sent_diff
            server_stats[current_server.id]["total_down"] += recv_diff
            server_stats[current_server.id]["uptime_total"] += 1

        last_bytes["sent"] = net.bytes_sent
        last_bytes["recv"] = net.bytes_recv

        if stats_data["uptime_total"] % 10 == 0:
            save_storage()

# --------------------
# Helpers
# --------------------
def generate_config(server: Server):
    """Generate temporary Xray config for selected server"""
    config = {
        "log": {"loglevel": "warning"},
        "inbounds": [
            {
                "port": 10808,
                "listen": "127.0.0.1",
                "protocol": "socks",
                "settings": {"udp": True}
            }
        ],
        "outbounds": [
            {
                "protocol": "vless",
                "settings": {
                    "vnext": [
                        {
                            "address": server.address,
                            "port": server.port,
                            "users": [
                                {"id": server.uuid, "encryption": "none"}
                            ]
                        }
                    ]
                }
            }
        ]
    }
    with open(TEMP_CONFIG, "w") as f:
        json.dump(config, f, indent=4)

def start_xray():
    global xray_process
    if xray_process:
        return
    xray_process = subprocess.Popen(
        [XRAY_PATH, "-config", TEMP_CONFIG],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE
    )

def stop_xray():
    global xray_process
    if xray_process:
        xray_process.terminate()
        xray_process = None

def get_uptime():
    return int(time.time() - uptime_start) if uptime_start else 0

# --------------------
# Routes
# --------------------
@app.get("/", response_class=HTMLResponse)
async def read_root(request: Request):
    return templates.TemplateResponse("index.html", {"request": request})

@app.get("/status")
async def status():
    return {
        "connected": xray_process is not None,
        "uptime_seconds": stats_data["uptime_total"],
        "download_speed": round(stats_data["download_speed"], 2),
        "upload_speed": round(stats_data["upload_speed"], 2),
        "total_down": round(stats_data["total_down"] / 1024 / 1024, 2),
        "total_up": round(stats_data["total_up"] / 1024 / 1024, 2),
        "latency_ms": get_latency() if xray_process else 0
    }

@app.get("/servers")
async def list_servers():
    return [s.dict() for s in servers]

@app.post("/reset_total_down/{server_id}")
async def reset_totals(server_id: str = None):
    ensure_server_stats(server_id)
    server_stats[server_id]["total_down"] = 0
    save_storage()
    return {"message": "Totals reset successfully"}

@app.post("/reset_total_up/{server_id}")
async def reset_totals(server_id: str = None):
    ensure_server_stats(server_id)
    server_stats[server_id]["total_up"] = 0
    save_storage()
    return {"message": "Totals reset successfully"}

@app.post("/reset_uptime/{server_id}")
async def reset_uptime(server_id: str = None):
    ensure_server_stats(server_id)
    server_stats[server_id]["uptime_total"] = 0
    save_storage()
    return {"message": "Uptime reset successfully"}

@app.post("/connect/{server_id}")
async def connect(server_id: str):
    global current_server, uptime_start, monitoring

    if xray_process:
        raise HTTPException(status_code=400, detail="Already connected")

    server = next((s for s in servers if s.id == server_id), None)
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")

    generate_config(server)
    start_xray()

    current_server = server
    ensure_server_stats(server.id)

    uptime_start = time.time()
    monitoring = True
    threading.Thread(target=traffic_monitor, daemon=True).start()

    return {"message": f"Connected to {server.name}"}

@app.post("/disconnect")
async def disconnect():
    global monitoring, current_server

    monitoring = False
    stop_xray()

    save_storage()
    current_server = None

    return {"message": "Disconnected"}

@app.get("/server_stats/{server_id}")
async def get_server_stats(server_id: str):
    ensure_server_stats(server_id)
    stats = server_stats[server_id]

    return {
        "total_up_mb": round(stats["total_up"] / 1024 / 1024, 2),
        "total_down_mb": round(stats["total_down"] / 1024 / 1024, 2),
        "uptime_seconds": stats["uptime_total"]
    }

@app.post("/add_server")
async def add_server(server: Server):
    global servers

    if any(s.id == server.id for s in servers):
        raise HTTPException(status_code=400, detail="Server already exists")

    servers.append(server)

    # Initialize persistent stats
    ensure_server_stats(server.id)
    save_storage()

    return {"message": f"Server {server.name} added successfully"}

# --------------------
# Run
# --------------------
if __name__ == "__main__":
    webbrowser.open("http://localhost:1593")
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=1593)