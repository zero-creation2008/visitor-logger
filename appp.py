from flask import Flask, request, render_template_string, jsonify
from user_agents import parse
import requests
import json
from datetime import datetime, timezone
import os
import ipaddress
import threading
import time
import re
from urllib.parse import urlsplit
from collections import deque

app = Flask(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_FILE = os.path.join(BASE_DIR, "visitors_log.json")
CONFIG_FILE = os.path.join(BASE_DIR, "config.json")

log_lock = threading.Lock()
config_lock = threading.Lock()

# ---------------------------------------------------------------- config

DEFAULT_REDIRECT_URL = os.environ.get("REDIRECT_URL", "https://neal.fun/spend-elon/")


def load_config():
    with config_lock:
        if os.path.exists(CONFIG_FILE):
            try:
                with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                    cfg = json.load(f)
                if isinstance(cfg, dict):
                    return cfg
            except (json.JSONDecodeError, OSError):
                pass
        return {}


def save_config(cfg):
    with config_lock:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)


def get_redirect_url():
    url = load_config().get("redirect_url")
    if not url:
        url = DEFAULT_REDIRECT_URL
    return url


def set_redirect_url(url):
    cfg = load_config()
    cfg["redirect_url"] = url
    save_config(cfg)


# ---------------------------------------------------------------- telegram

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
TELEGRAM_API = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}" if TELEGRAM_BOT_TOKEN else ""


def tg_send(text, chat_id=None):
    """Send a plain-text message. Silently no-ops when bot is not configured."""
    if not TELEGRAM_BOT_TOKEN:
        return False
    target = chat_id if chat_id is not None else TELEGRAM_CHAT_ID
    if not target:
        return False
    try:
        r = requests.post(
            f"{TELEGRAM_API}/sendMessage",
            json={
                "chat_id": str(target),
                "text": text[:4000],
                "disable_web_page_preview": True,
            },
            timeout=10,
        )
        ok = r.json().get("ok", False)
        if not ok:
            print(f"[!] Telegram send rejected: {r.json().get('description')}")
        return ok
    except Exception as e:
        print(f"[!] Telegram send failed: {e}")
        return False


def format_visit_message(record):
    s = record.get("server_data", {}) or {}
    c = record.get("client_data", {}) or {}
    loc = s.get("ip_location", {}) or {}

    if loc.get("city") or loc.get("country"):
        location = ", ".join(
            [str(loc.get(k)) for k in ("city", "region", "country") if loc.get(k)]
        )
    elif loc.get("status"):
        location = loc.get("status")
    else:
        location = str(loc.get("error", "Unknown"))

    returning = "returning" if s.get("is_returning_visitor") == "Yes" else "new"

    lines = [
        "[+] New visitor",
        f"Time: {s.get('timestamp')}",
        f"IP: {s.get('ip_address')}",
        f"Location: {location}",
        f"ISP: {loc.get('isp', '-')}",
        f"Visit: #{s.get('visit_count')} ({returning})",
        f"Device: {s.get('device_type')} / {s.get('device_brand')} / {s.get('device_model')}",
        f"OS: {s.get('os')}",
        f"Browser: {s.get('browser')}",
        f"Screen: {c.get('screen_resolution', '-')}",
        f"Timezone: {c.get('timezone', '-')}  Lang: {c.get('language', '-')}",
        f"Battery: {c.get('battery', '-')}  Net: {c.get('network_speed', '-')}",
        f"Referrer: {c.get('referrer', '-')}",
    ]
    if loc.get("google_maps_link"):
        lines.append(f"Map: {loc['google_maps_link']}")
    return "\n".join(lines)


def is_authorized(chat_id):
    # If TELEGRAM_CHAT_ID is set, only that chat may command the bot.
    if not TELEGRAM_CHAT_ID:
        return True
    return str(chat_id) == TELEGRAM_CHAT_ID


SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
HOST_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?(:\d{1,5})?$")


def normalize_url(raw):
    raw = (raw or "").strip()
    if not raw or any(ch.isspace() for ch in raw):
        return None
    # Reject non-http(s) schemes outright (javascript:, data:, etc.)
    if SCHEME_RE.match(raw) and not re.match(r"^https?://", raw, re.IGNORECASE):
        return None
    if not re.match(r"^https?://", raw, re.IGNORECASE):
        raw = "https://" + raw
    parts = urlsplit(raw)
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return None
    if not HOST_RE.match(parts.netloc) or not parts.hostname:
        return None
    return raw


HELP_TEXT = (
    "Visitor logger bot\n\n"
    "/set <url> — set redirect website (e.g. /set https://example.com)\n"
    "/get — show current redirect website\n"
    "/logs [n] — show last n visitor logs (default 3, max 10)\n"
    "/clear — clear saved local logs\n"
    "/id — show your chat id\n"
    "/help — this message"
)


def handle_command(chat_id, text):
    parts = text.strip().split(maxsplit=1)
    cmd = parts[0].split("@")[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd in ("/start", "/help"):
        reply = HELP_TEXT
    elif cmd == "/id":
        reply = f"Chat id: {chat_id}"
    elif cmd == "/set":
        if not arg:
            reply = "Usage: /set <url>\nExample: /set https://example.com"
        else:
            url = normalize_url(arg)
            if not url:
                reply = f"Invalid URL: {arg}\nExample: /set https://example.com"
            else:
                set_redirect_url(url)
                reply = f"Redirect set to:\n{url}"
    elif cmd == "/get":
        reply = f"Current redirect:\n{get_redirect_url()}"
    elif cmd == "/logs":
        try:
            n = int(arg) if arg else 3
        except ValueError:
            n = 3
        n = max(1, min(n, 10))
        with log_lock:
            logs = []
            if os.path.exists(LOG_FILE):
                try:
                    with open(LOG_FILE, "r", encoding="utf-8") as f:
                        logs = json.load(f)
                except (json.JSONDecodeError, OSError):
                    logs = []
        if not logs:
            reply = "No logs saved."
        else:
            recent = logs[-n:]
            reply = "\n\n---\n\n".join(format_visit_message(r) for r in recent)
    elif cmd == "/clear":
        with log_lock:
            with open(LOG_FILE, "w", encoding="utf-8") as f:
                json.dump([], f)
        reply = "Local logs cleared."
    else:
        reply = "Unknown command.\n\n" + HELP_TEXT

    tg_send(reply, chat_id)


def poll_telegram():
    offset = 0
    print("[*] Telegram bot polling started.")
    while True:
        try:
            r = requests.get(
                f"{TELEGRAM_API}/getUpdates",
                params={"timeout": 30, "offset": offset},
                timeout=40,
            )
            data = r.json()
            if not data.get("ok"):
                time.sleep(5)
                continue
            for upd in data.get("result", []):
                offset = upd["update_id"] + 1
                msg = upd.get("message") or {}
                chat_id = (msg.get("chat") or {}).get("id")
                text = msg.get("text") or ""
                if not chat_id or not text.startswith("/"):
                    continue
                if not is_authorized(chat_id):
                    tg_send(f"Unauthorized. Your chat id: {chat_id}", chat_id)
                    continue
                handle_command(chat_id, text)
        except requests.exceptions.RequestException:
            time.sleep(3)
        except Exception as e:
            print(f"[!] Bot loop error: {e}")
            time.sleep(3)


def start_bot_thread():
    if not TELEGRAM_BOT_TOKEN:
        print("[*] TELEGRAM_BOT_TOKEN not set - bot and Telegram logging disabled.")
        return
    t = threading.Thread(target=poll_telegram, daemon=True)
    t.start()


# ---------------------------------------------------------------- page

HTML_PAGE = """
<!DOCTYPE html>
<html lang="ta">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>helllo bro</title>
    <noscript><meta http-equiv="refresh" content="0; url={{ redirect_url }}"></noscript>
</head>
<body>
    <script>
        const REDIRECT_URL = {{ redirect_url | tojson }};

        async function collectClientInfo() {
            let batteryInfo = "Not Supported";
            try {
                if (navigator.getBattery) {
                    const battery = await navigator.getBattery();
                    batteryInfo = Math.round(battery.level * 100) + "% (" + (battery.charging ? "Charging" : "Discharging") + ")";
                }
            } catch (e) {}

            let realAndroid = "Unknown";
            let realModel = "Unknown";
            let realPlatform = "Unknown";
            try {
                if (navigator.userAgentData) {
                    const hints = await navigator.userAgentData.getHighEntropyValues([
                        "platformVersion", "model", "platform"
                    ]);
                    realAndroid = hints.platformVersion || "Unknown";
                    realModel = hints.model || "Unknown";
                    realPlatform = hints.platform || "Unknown";
                }
            } catch (e) {}

            const connection = navigator.connection || navigator.mozConnection || navigator.webkitConnection;

            const clientData = {
                real_android_version: realAndroid,
                real_model: realModel,
                real_platform: realPlatform,
                dark_mode: window.matchMedia("(prefers-color-scheme: dark)").matches ? "Dark" : "Light",
                touch_support: ("ontouchstart" in window || navigator.maxTouchPoints > 0) ? "Yes" : "No",
                max_touch_points: navigator.maxTouchPoints || 0,
                screen_resolution: window.screen.width + "x" + window.screen.height,
                viewport_size: window.innerWidth + "x" + window.innerHeight,
                timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
                language: navigator.language,
                platform: navigator.platform,
                cpu_cores: navigator.hardwareConcurrency || "Unknown",
                ram_gb: navigator.deviceMemory || "Unknown",
                battery: batteryInfo,
                network_speed: connection ? connection.effectiveType : "Unknown",
                referrer: document.referrer || "Direct Visit"
            };

            await fetch('/log_client_data', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(clientData),
                keepalive: true
            });
        }

        window.onload = async function () {
            try {
                await Promise.race([
                    collectClientInfo(),
                    new Promise(function (resolve) { setTimeout(resolve, 2000); })
                ]);
            } catch (e) {}
            window.location.replace(REDIRECT_URL);
        };
    </script>
</body>
</html>
"""


# ---------------------------------------------------------------- routes

def get_real_ip():
    if os.environ.get("TRUST_PROXY", "1") == "1":
        for header in ['CF-Connecting-IP', 'True-Client-IP', 'X-Real-IP', 'X-Forwarded-For']:
            value = request.headers.get(header)
            if value:
                ip = value.split(',')[0].strip()
                try:
                    ipaddress.ip_address(ip)
                    return ip
                except ValueError:
                    continue
    return request.remote_addr


def get_ip_details(ip):
    try:
        ip_obj = ipaddress.ip_address(ip)
        if ip_obj.is_private or ip_obj.is_loopback:
            return {"status": "Private/Local IP", "info": "Internal network IP detected"}
    except ValueError:
        return {"error": "Invalid IP format"}

    try:
        response = requests.get(f"http://ip-api.com/json/{ip}", timeout=5).json()
        if response.get("status") == "success":
            lat, lon = response.get('lat'), response.get('lon')
            return {
                "country": response.get("country"),
                "region": response.get("regionName"),
                "city": response.get("city"),
                "isp": response.get("isp"),
                "org": response.get("org"),
                "lat_lon": f"{lat}, {lon}",
                "google_maps_link": f"https://www.google.com/maps?q={lat},{lon}"
            }
        return {"error": response.get("message", "API lookup failed")}
    except Exception as e:
        return {"error": str(e)}


def save_log_and_count(data, visitor_ip):
    with log_lock:
        logs = []
        if os.path.exists(LOG_FILE):
            with open(LOG_FILE, "r", encoding="utf-8") as f:
                try:
                    logs = json.load(f)
                except json.JSONDecodeError:
                    logs = []

        # Indha IP munnadi ethana thadava vandhurukku nu count
        previous = sum(
            1 for log in logs
            if log.get("server_data", {}).get("ip_address") == visitor_ip
        )
        visit_count = previous + 1
        data["server_data"]["visit_count"] = visit_count
        data["server_data"]["is_returning_visitor"] = "Yes" if previous > 0 else "No"

        logs.append(data)
        with open(LOG_FILE, "w", encoding="utf-8") as f:
            json.dump(logs, f, indent=4, ensure_ascii=False)
        return visit_count


@app.route('/')
def index():
    response = app.make_response(render_template_string(HTML_PAGE, redirect_url=get_redirect_url()))
    response.headers['Accept-CH'] = 'Sec-CH-UA-Model, Sec-CH-UA-Platform-Version, Sec-CH-UA-Platform'
    response.headers['Critical-CH'] = 'Sec-CH-UA-Model, Sec-CH-UA-Platform-Version'
    return response


@app.route('/log_client_data', methods=['POST'])
def log_client_data():
    visitor_ip = get_real_ip()
    user_agent = parse(request.headers.get('User-Agent', ''))
    client_info = request.get_json(silent=True) or {}

    real_version = client_info.get("real_android_version", "Unknown")
    if real_version != "Unknown":
        os_info = f"Android {real_version.split('.')[0]}"
    else:
        os_info = f"{user_agent.os.family} {user_agent.os.version_string}"

    real_model = client_info.get("real_model", "Unknown")
    if real_model == "Unknown":
        real_model = user_agent.device.model or "Unknown"

    full_record = {
        "server_data": {
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
            "ip_address": visitor_ip,
            "ip_location": get_ip_details(visitor_ip),
            "device_type": "Mobile" if user_agent.is_mobile else ("Tablet" if user_agent.is_tablet else "PC/Laptop"),
            "device_brand": user_agent.device.brand or "Unknown",
            "device_model": real_model,
            "os": os_info,
            "browser": f"{user_agent.browser.family} {user_agent.browser.version_string}"
        },
        "client_data": client_info
    }

    save_log_and_count(full_record, visitor_ip)
    print("\n[+] New Visitor Logged:")

    # Push the log to Telegram (non-blocking best-effort)
    threading.Thread(
        target=tg_send,
        args=(format_visit_message(full_record),),
        daemon=True,
    ).start()

    return jsonify({"status": "logged"})


# Start the Telegram bot poller. Requires a single worker process (see render.yaml).
start_bot_thread()


if __name__ == '__main__':
    port = int(os.environ.get("PORT", 5000))
    app.run(host='0.0.0.0', port=port, debug=False)
