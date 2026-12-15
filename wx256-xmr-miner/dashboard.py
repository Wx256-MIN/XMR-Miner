#!/usr/bin/env python3
import json
import os
import subprocess
import threading
import time
import urllib.request
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

API = "http://127.0.0.1:8080"
NETWORK_API = "https://api.xmrig.com/1/network/XMR"
NETWORKS_API = "https://api.xmrig.com/1/networks"
NETWORK_CACHE_SECONDS = 10
NETWORK_REFRESH_SECONDS = 10
ROOT = "/dashboard"
CONFIG = "/data/config.json"
MINER = "/opt/xmrig"

COINS = {
    "xmr": {
        "name": "Monero",
        "symbol": "XMR",
        "algorithm": "rx/0",
        "algorithm_name": "RandomX",
        "coin_arg": "monero",
        "wallet_label": "Monero wallet address",
        "wallet_placeholder": "4... or 8...",
    },
    "tari": {
        "name": "Tari",
        "symbol": "XTM",
        "algorithm": "rx/0",
        "algorithm_name": "RandomX (RandomXT)",
        "coin_arg": None,
        "wallet_label": "Tari wallet address",
        "wallet_placeholder": "Tari XTM address",
    },
    "zeph": {
        "name": "Zephyr",
        "symbol": "ZEPH",
        "algorithm": "rx/0",
        "algorithm_name": "RandomX",
        "coin_arg": "zephyr",
        "wallet_label": "Zephyr wallet address",
        "wallet_placeholder": "ZEPH wallet address",
    },
    "zmr": {
        "name": "Zecnero",
        "symbol": "ZMR",
        "algorithm": "rx/zecnero2",
        "algorithm_name": "RandomX (rx/zecnero2)",
        "coin_arg": None,
        "miner_bin": "/opt/xmrig-zecnero",
        "default_donate": 0,
        "wallet_label": "Zecnero wallet address",
        "wallet_placeholder": "nu1... (or pool account)",
    },
}

DEFAULT_NETWORK_SOURCES = {
    "xmr": "xmrig-network-api",
    "tari": "kryptex-page",
    "zeph": "kryptex-zeph-chart",
    "zmr": "zecnero-explorer",
}

DEFAULT_COIN = "xmr"
ZMR_POW_LIMIT_HASHES = (1 << 32) / 0x7FFFF

miner_lock = threading.Lock()
miner_process = None
miner_engine = "xmrig"
miner_log_lock = threading.Lock()
miner_logs = []
MAX_MINER_LOG_LINES = 400
network_cache = {"ts": 0.0, "coin": None, "data": {}}
network_lock = threading.Lock()


def load_config():
    try:
        with open(CONFIG, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_config(cfg):
    os.makedirs("/data", exist_ok=True)
    tmp = CONFIG + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, CONFIG)


def get_coin_config(cfg=None):
    cfg = cfg or load_config()
    coin = str(cfg.get("coin", DEFAULT_COIN)).lower()
    return coin if coin in COINS else DEFAULT_COIN


def get_engine_config(cfg=None):
    # XMRig is the only supported engine; legacy engine values are ignored.
    return "xmrig"


def miner_running():
    return miner_process is not None and miner_process.poll() is None


def append_miner_log(line):
    line = str(line).rstrip("\r\n")
    # Remove ANSI color/control sequences before displaying miner output.
    line = re.sub(r"\x1b(?:[@-_]|\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))", "", line)
    line = line.replace("\x1b", "")
    line = "".join(ch for ch in line if ch == "\t" or ord(ch) >= 32)
    if not line:
        return
    timestamp = time.strftime("%H:%M:%S")
    with miner_log_lock:
        miner_logs.append(f"[{timestamp}] {line}")
        if len(miner_logs) > MAX_MINER_LOG_LINES:
            del miner_logs[:-MAX_MINER_LOG_LINES]


def read_miner_output(process):
    try:
        if process.stdout is None:
            return
        for line in iter(process.stdout.readline, ""):
            append_miner_log(line)
    except Exception as exc:
        append_miner_log("Log reader error: " + str(exc))
    finally:
        try:
            if process.stdout:
                process.stdout.close()
        except Exception:
            pass


def get_miner_logs():
    with miner_log_lock:
        return list(miner_logs)


def stop_miner():
    global miner_process
    with miner_lock:
        if miner_process and miner_process.poll() is None:
            miner_process.terminate()
            try:
                miner_process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                miner_process.kill()
                miner_process.wait(timeout=5)
        miner_process = None


def start_miner():
    global miner_process, miner_engine
    cfg = load_config()
    if not cfg.get("pool") or not cfg.get("wallet"):
        return False, "Pool URL and wallet address are required"

    coin = get_coin_config(cfg)
    coin_cfg = COINS[coin]
    stop_miner()
    with miner_log_lock:
        miner_logs.clear()

    try:
        threads = int(cfg.get("threads", 0))
        donate_val = cfg.get("donate_level")
        donate = int(coin_cfg.get("default_donate", 1) if donate_val is None else donate_val)
    except (TypeError, ValueError):
        return False, "CPU threads and donation level must be valid numbers"
    if threads < 0 or threads > 1024:
        return False, "CPU threads must be between 0 and 1024"
    if donate < 0 or donate > 100:
        return False, "Donation level must be between 0 and 100"

    miner_bin = coin_cfg.get("miner_bin", MINER)
    args = [
        miner_bin,
        "--url=" + str(cfg["pool"]).strip(),
        "--algo=" + coin_cfg["algorithm"],
        "--user=" + str(cfg["wallet"]).strip(),
        "--pass=" + str(cfg.get("worker", "umbrel") or "umbrel"),
        "--donate-level=" + str(donate),
        "--http-host=127.0.0.1",
        "--http-port=8080",
        "--print-time=60",
        "--no-color",
    ]
    if coin_cfg["coin_arg"]:
        args.insert(3, "--coin=" + coin_cfg["coin_arg"])
    if threads > 0:
        args.append("--threads=" + str(threads))

    miner_engine = "xmrig"
    append_miner_log("Starting XMRig for " + coin_cfg["name"] + " using " +
                     (str(threads) if threads > 0 else "automatic") + " CPU threads.")
    try:
        with miner_lock:
            miner_process = subprocess.Popen(
                args, cwd="/data", stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, bufsize=1,
                universal_newlines=True,
            )
        threading.Thread(target=read_miner_output, args=(miner_process,), daemon=True).start()
    except Exception as exc:
        append_miner_log("Failed to start XMRig: " + str(exc))
        miner_process = None
        return False, "Failed to start miner: " + str(exc)

    return True, "Mining started"


def fetch_json(url, timeout=5):
    req = urllib.request.Request(url, headers={"User-Agent": "Wx256-XMR-Miner/0.4.9", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def fetch_text(url, timeout=5):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Wx256-XMR-Miner/0.4.9",
            "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return response.read().decode("utf-8", errors="replace")


def get_summary():
    try:
        return fetch_json(API + "/2/summary", timeout=3)
    except Exception:
        return {}


def fetch_tari_network(cfg):
    # Kryptex XTM-RX is the authoritative source requested for Tari
    # network difficulty. The public chart page is the UI source, while
    # Kryptex's public network endpoint supplies the numeric value used
    # by that chart. Never accept pool/share difficulty here.
    import re

    units = {
        "H": 1,
        "KH": 1_000,
        "MH": 1_000_000,
        "GH": 1_000_000_000,
        "TH": 1_000_000_000_000,
        "PH": 1_000_000_000_000_000,
    }

    def normalize(value):
        if isinstance(value, (int, float)) and value >= 1_000_000_000:
            return float(value)
        if isinstance(value, str):
            match = re.search(
                r"([0-9]+(?:\\.[0-9]+)?)\\s*(H|KH|MH|GH|TH|PH)\\b",
                value,
                re.IGNORECASE,
            )
            if match:
                number = float(match.group(1)) * units[match.group(2).upper()]
                return number if number >= 1_000_000_000 else None
            try:
                number = float(value.replace(",", "").strip())
                return number if number >= 1_000_000_000 else None
            except ValueError:
                return None
        return None

    def find_network_difficulty(value, in_difficulty=False):
        if isinstance(value, dict):
            for key, item in value.items():
                key_lower = str(key).lower()
                if "difficulty" in key_lower:
                    found = find_network_difficulty(item, True)
                    if found:
                        return found
                elif in_difficulty:
                    found = find_network_difficulty(item, True)
                    if found:
                        return found
        elif isinstance(value, list):
            for item in value:
                found = find_network_difficulty(item, in_difficulty)
                if found:
                    return found
        elif in_difficulty:
            return normalize(value)
        return None

    # Numeric network data from the same Kryptex source used by the
    # XTM-RX difficulty chart. Try the XTM-RX identifier first.
    endpoints = [
        "https://pool.kryptex.com/api/v1/net/stats/xtm-rx",
        "https://pool.kryptex.com/api/v1/net/stats/xtm",
    ]

    for endpoint in endpoints:
        try:
            data = fetch_json(endpoint, timeout=8)
            difficulty = find_network_difficulty(data)
            if difficulty:
                height = data.get("height") if isinstance(data, dict) else None
                return {
                    "difficulty": difficulty,
                    "height": height,
                    "algo": "rx/0",
                    "source": "kryptex-xtm-rx",
                }
        except Exception:
            pass

    # Kryptex also exposes the XTM-RX difficulty in the server-rendered
    # About XTM page. Use it when the public JSON endpoint is unavailable
    # or changes response shape.
    try:
        html = fetch_text(
            "https://pool.kryptex.com/xtm-rx/about-coin",
            timeout=8,
        )
        text = re.sub(r"<[^>]+>", " ", html)
        marker = "mining difficulty of"
        pos = text.lower().find(marker)
        if pos >= 0:
            tail = text[pos + len(marker):pos + len(marker) + 120]
            match = re.search(
                r"([0-9]+(?:\.[0-9]+)?)\s*(H|KH|MH|GH|TH|PH)\b",
                tail,
                re.IGNORECASE,
            )
            if match:
                difficulty = float(match.group(1)) * units[match.group(2).upper()]
                if difficulty >= 1_000_000_000:
                    return {
                        "difficulty": difficulty,
                        "height": None,
                        "algo": "rx/0",
                        "source": "kryptex-xtm-rx-about",
                    }
    except Exception:
        pass

    # Finally inspect the difficulty chart page. The chart is normally
    # rendered client-side, so only accept an explicitly embedded value.
    try:
        html = fetch_text(
            "https://pool.kryptex.com/xtm-rx/difficulty",
            timeout=8,
        )
        patterns = [
            r'(?i)"(?:difficulty|networkDifficulty|network_difficulty)"\s*[:=]\s*"?([0-9]+(?:\.[0-9]+)?)\s*(H|KH|MH|GH|TH|PH)?',
            r'(?i)(?:network[ _-]?difficulty)[^0-9]{0,80}([0-9]+(?:\.[0-9]+)?)\s*(H|KH|MH|GH|TH|PH)\b',
        ]
        for pattern in patterns:
            match = re.search(pattern, html)
            if not match:
                continue
            number = float(match.group(1))
            unit = (match.group(2) or "H").upper()
            difficulty = number * units[unit]
            if difficulty >= 1_000_000_000:
                return {
                    "difficulty": difficulty,
                    "height": None,
                    "algo": "rx/0",
                    "source": "kryptex-xtm-rx-chart",
                }
    except Exception:
        pass

    return None

def fetch_zeph_network(cfg):
    # Kryptex ZEPH difficulty chart is the requested authoritative source.
    # The API provides the live numeric value; About ZEPH is the fallback.
    import re

    units = {"H": 1, "KH": 1_000, "MH": 1_000_000, "GH": 1_000_000_000,
             "TH": 1_000_000_000_000, "PH": 1_000_000_000_000_000}

    def normalize(value):
        if isinstance(value, (int, float)) and value >= 1_000_000_000:
            return float(value)
        if isinstance(value, str):
            match = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*(H|KH|MH|GH|TH|PH)\b",
                              value, re.IGNORECASE)
            if match:
                number = float(match.group(1)) * units[match.group(2).upper()]
                return number if number >= 1_000_000_000 else None
            try:
                number = float(value.replace(",", "").strip())
                return number if number >= 1_000_000_000 else None
            except ValueError:
                return None
        return None

    def find_network_difficulty(value, in_difficulty=False):
        if isinstance(value, dict):
            for key, item in value.items():
                key_lower = str(key).lower()
                if "difficulty" in key_lower:
                    found = find_network_difficulty(item, True)
                    if found:
                        return found
                elif in_difficulty:
                    found = find_network_difficulty(item, True)
                    if found:
                        return found
        elif isinstance(value, list):
            for item in value:
                found = find_network_difficulty(item, in_difficulty)
                if found:
                    return found
        elif in_difficulty:
            return normalize(value)
        return None

    try:
        data = fetch_json("https://pool.kryptex.com/api/v1/net/stats/zeph", timeout=8)
        difficulty = find_network_difficulty(data)
        if difficulty:
            height = data.get("height") if isinstance(data, dict) else None
            return {"difficulty": difficulty, "height": height, "algo": "rx/0",
                    "source": "kryptex-zeph-api"}
    except Exception:
        pass

    try:
        html = fetch_text("https://pool.kryptex.com/zeph/about-coin", timeout=8)
        text = re.sub(r"<[^>]+>", " ", html)
        marker = "mining difficulty of"
        pos = text.lower().find(marker)
        if pos >= 0:
            tail = text[pos + len(marker):pos + len(marker) + 120]
            match = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*(H|KH|MH|GH|TH|PH)\b",
                              tail, re.IGNORECASE)
            if match:
                difficulty = float(match.group(1)) * units[match.group(2).upper()]
                if difficulty >= 1_000_000_000:
                    return {"difficulty": difficulty, "height": None, "algo": "rx/0",
                            "source": "kryptex-zeph-about"}
    except Exception:
        pass

    # Final fallback: only accept explicitly embedded values from the
    # requested chart page, never explanatory unit examples.
    try:
        html = fetch_text("https://pool.kryptex.com/zeph/difficulty", timeout=8)
        patterns = [
            r'(?i)"(?:difficulty|networkDifficulty|network_difficulty)"\s*[:=]\s*"?([0-9]+(?:\.[0-9]+)?)\s*(H|KH|MH|GH|TH|PH)?',
            r'(?i)(?:network[ _-]?difficulty)[^0-9]{0,80}([0-9]+(?:\.[0-9]+)?)\s*(H|KH|MH|GH|TH|PH)\b',
        ]
        for pattern in patterns:
            match = re.search(pattern, html)
            if not match:
                continue
            number = float(match.group(1))
            unit = (match.group(2) or "H").upper()
            difficulty = number * units[unit]
            if difficulty >= 1_000_000_000:
                return {"difficulty": difficulty, "height": None, "algo": "rx/0",
                        "source": "kryptex-zeph-chart"}
    except Exception:
        pass

    return None


def fetch_zmr_network(cfg=None):
    def parse_positive_number(value):
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            return value if value > 0 and value != float("inf") else None
        if isinstance(value, str):
            try:
                num = float(value.replace(",", "").strip())
                return num if num > 0 and num != float("inf") else None
            except ValueError:
                return None
        return None

    try:
        data = fetch_json("https://explorer.zecnero.org/api/v1/difficulty", timeout=8)
        if isinstance(data, dict):
            # Explorer/pool UIs display PoWLimit difficulty (~500k), while xmrig-zecnero
            # measures share difficulty in expected hashes (expected_hashes_per_block).
            block_difficulty = parse_positive_number(data.get("expected_hashes_per_block"))
            difficulty = parse_positive_number(data.get("difficulty"))
            if difficulty is None and block_difficulty is not None:
                difficulty = block_difficulty / ZMR_POW_LIMIT_HASHES
            if block_difficulty is None and difficulty is not None:
                block_difficulty = difficulty * ZMR_POW_LIMIT_HASHES
            if difficulty is not None:
                return {
                    "difficulty": difficulty,
                    "block_difficulty": block_difficulty,
                    "height": data.get("height"),
                    "algo": "rx/zecnero2",
                    "source": "zecnero-explorer",
                }
    except Exception:
        pass

    try:
        data = fetch_json("https://pool.zecnero.org/api/stats", timeout=8)
        if isinstance(data, dict):
            network = data.get("network")
            if isinstance(network, dict):
                block_difficulty = parse_positive_number(network.get("difficulty"))
                if block_difficulty is not None:
                    return {
                        "difficulty": block_difficulty / ZMR_POW_LIMIT_HASHES,
                        "block_difficulty": block_difficulty,
                        "height": network.get("height"),
                        "algo": "rx/zecnero2",
                        "source": "zecnero-pool",
                    }
    except Exception:
        pass

    return None


def fetch_network(coin=None, cfg=None):
    cfg = cfg or load_config()
    coin = coin or get_coin_config(cfg)
    if coin == "tari":
        return fetch_tari_network(cfg)
    if coin == "zeph":
        return fetch_zeph_network(cfg)
    if coin == "zmr":
        return fetch_zmr_network(cfg)

    try:
        data = fetch_json(NETWORK_API, timeout=5)
        if isinstance(data, dict) and isinstance(data.get("difficulty"), (int, float)):
            return data
    except Exception:
        pass

    try:
        data = fetch_json(NETWORKS_API, timeout=5)
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict) and str(item.get("coin", "")).upper() == "XMR":
                    if isinstance(item.get("difficulty"), (int, float)):
                        return item
    except Exception:
        pass

    return None


def refresh_network(force=False):
    global network_cache
    cfg = load_config()
    coin = get_coin_config(cfg)
    now = time.time()

    with network_lock:
        if (
            not force
            and network_cache["data"]
            and network_cache.get("coin") == coin
            and now - network_cache["ts"] < NETWORK_CACHE_SECONDS
        ):
            return network_cache["data"]

    data = fetch_network(coin, cfg)
    if data is not None:
        with network_lock:
            if get_coin_config(load_config()) == coin:
                network_cache = {"ts": time.time(), "coin": coin, "data": data}
                return data
            return {}

    with network_lock:
        if network_cache.get("coin") == coin:
            return network_cache["data"]
        return {}


def network_refresh_loop():
    while True:
        try:
            refresh_network(force=True)
        except Exception:
            pass
        time.sleep(NETWORK_REFRESH_SECONDS)


def get_network():
    coin = get_coin_config(load_config())
    with network_lock:
        cached = network_cache["data"] if network_cache.get("coin") == coin else {}
        age = time.time() - network_cache["ts"]

    if cached and age < NETWORK_CACHE_SECONDS:
        return cached

    if not cached:
        return refresh_network(force=True)

    return cached


def get_stats():
    cfg = load_config()
    coin = get_coin_config(cfg)
    coin_cfg = COINS[coin]
    engine = get_engine_config(cfg)


    summary = get_summary()
    network = get_network()

    results = summary.get("results") or {}
    connection = summary.get("connection") or {}
    hashrate = summary.get("hashrate") or {}
    total_hash = hashrate.get("total")
    if isinstance(total_hash, list):
        hash_value = total_hash[0] if total_hash else None
    else:
        hash_value = total_hash

    best_values = results.get("best") or []
    best_numbers = [float(v) for v in best_values if isinstance(v, (int, float)) and v > 0]
    best_diff = max(best_numbers) if best_numbers else None

    accepted = connection.get("accepted")
    if accepted is None:
        accepted = results.get("shares_good")

    rejected = connection.get("rejected")
    if rejected is None:
        shares_total = results.get("shares_total")
        shares_good = results.get("shares_good")
        if isinstance(shares_total, (int, float)) and isinstance(shares_good, (int, float)):
            rejected = max(0, shares_total - shares_good)

    pool_diff = connection.get("diff")
    if pool_diff is None:
        pool_diff = results.get("diff_current")

    network_diff = network.get("difficulty")
    network_block_diff = network.get("block_difficulty") or network_diff
    network_height = network.get("height")
    network_algo = network.get("algo") or coin_cfg["algorithm"]

    with network_lock:
        network_updated_at = network_cache.get("ts") or None

    block_candidate = (
        coin in ("xmr", "zmr")
        and isinstance(best_diff, (int, float))
        and isinstance(network_block_diff, (int, float))
        and network_block_diff > 0
        and best_diff >= network_block_diff
    )

    return {
        "running": miner_running(),
        "engine": engine,
        "coin": coin,
        "coin_name": coin_cfg["name"],
        "symbol": coin_cfg["symbol"],
        "hashrate": hash_value,
        "accepted": accepted,
        "rejected": rejected,
        "uptime": summary.get("uptime"),
        "worker": summary.get("worker_id") or cfg.get("worker", "umbrel"),
        "pool": connection.get("pool") or cfg.get("pool"),
        "pool_diff": pool_diff,
        "best_diff": best_diff,
        "network_difficulty": network_diff,
        "network_block_difficulty": network_block_diff,
        "network_algorithm": network_algo,
        "network_height": network_height,
        "network_updated_at": network_updated_at if network else None,
        "network_live": bool(network.get("difficulty")),
        "network_source": network.get("source") or DEFAULT_NETWORK_SOURCES.get(coin),
        "block_candidate": block_candidate,
    }


class Handler(BaseHTTPRequestHandler):
    def send(self, code, ctype, data):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def json_response(self, code, obj):
        self.send(
            code,
            "application/json; charset=utf-8",
            json.dumps(obj).encode("utf-8"),
        )

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            with open(ROOT + "/index.html", "rb") as f:
                self.send(200, "text/html; charset=utf-8", f.read())
            return

        if self.path == "/favicon.svg":
            with open(ROOT + "/favicon.svg", "rb") as f:
                self.send(200, "image/svg+xml", f.read())
            return

        if self.path == "/api/config":
            cfg = load_config()
            public = cfg.copy()
            if public.get("wallet"):
                public["wallet"] = public["wallet"][:8] + "…" + public["wallet"][-6:]
            public.pop("pool_password", None)
            public["engine"] = "xmrig"
            coin = get_coin_config(cfg)
            public["coin"] = coin
            self.json_response(
                200,
                {
                    "configured": bool(cfg.get("pool") and cfg.get("wallet")),
                    "config": public,
                    "coin": COINS[coin],
                    "coins": COINS,
                    "running": miner_running(),
                },
            )
            return

        if self.path == "/api/stats":
            self.json_response(200, get_stats())
            return

        if self.path == "/api/logs":
            self.json_response(
                200,
                {
                    "logs": get_miner_logs(),
                    "running": miner_running(),
                },
            )
            return

        if self.path.startswith("/2/") or self.path.startswith("/1/"):
            try:
                with urllib.request.urlopen(API + self.path, timeout=5) as r:
                    data = r.read()
                self.send(200, "application/json", data)
            except Exception as e:
                self.send(
                    503,
                    "application/json",
                    json.dumps({"error": str(e)}).encode("utf-8"),
                )
            return

        self.send(404, "text/plain; charset=utf-8", b"Not found")

    def do_POST(self):
        if self.path == "/api/stop":
            stop_miner()
            append_miner_log("Miner stopped by dashboard.")
            self.json_response(200, {"ok": True, "message": "Mining stopped"})
            return

        if self.path == "/api/start":
            ok, msg = start_miner()
            self.json_response(200 if ok else 400, {"ok": ok, "message": msg})
            return

        if self.path != "/api/config":
            self.send(404, "text/plain; charset=utf-8", b"Not found")
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length))

            coin = str(body.get("coin", DEFAULT_COIN)).strip().lower()
            if coin not in COINS:
                raise ValueError("Unsupported coin")

            pool = str(body.get("pool", "")).strip()
            wallet = str(body.get("wallet", "")).strip()
            worker = str(body.get("worker", "umbrel")).strip() or "umbrel"
            threads = int(body.get("threads", 0))
            default_donate = COINS[coin].get("default_donate", 1)
            donate_raw = body.get("donate_level")
            donate = int(default_donate if donate_raw is None else donate_raw)

            if not pool or not wallet:
                raise ValueError("Pool URL and wallet/username are required")
            if threads < 0 or donate < 0:
                raise ValueError("Threads and donation level cannot be negative")
            if threads > 1024:
                raise ValueError("CPU threads value is too high")
            if donate > 100:
                raise ValueError("Donation level must be between 0 and 100")

            save_config(
                {
                    "coin": coin,
                    "pool": pool,
                    "wallet": wallet,
                    "worker": worker,
                    "threads": threads,
                    "donate_level": donate,
                }
            )
            with network_lock:
                network_cache["ts"] = 0.0
                network_cache["coin"] = None
                network_cache["data"] = {}

            try:
                ok, msg = start_miner()
                self.json_response(200 if ok else 500, {"ok": ok, "message": msg})
            except Exception as e:
                self.json_response(500, {"ok": False, "message": "Failed to start miner: " + str(e)})
        except (ValueError, TypeError, json.JSONDecodeError) as e:
            self.json_response(400, {"ok": False, "message": str(e)})

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    threading.Thread(target=network_refresh_loop, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", 80), Handler).serve_forever()
