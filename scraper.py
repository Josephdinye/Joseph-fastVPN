#!/usr/bin/env python3
"""
scraper.py — VLESS collector optimized against TSPU-style behavioral DPI
(Reality + chrome fingerprint + XHTTP stream-one preference + padding + /24 diversity)
Real exit country is detected through the live tunnel. If a working node's country
cannot be confirmed, the node is still kept and its original label is left unchanged.
Nodes behind Cloudflare (by IP range or SNI) are ranked last, or dropped if CF_MODE is "drop".
"""

import urllib.request
import urllib.parse
import urllib.error
import re
import json
import subprocess
import socket
import time
import os
import io
import stat
import zipfile
import tempfile
import platform
import ipaddress
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections import defaultdict

# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------
SOURCES = [
    "https://raw.githubusercontent.com/0xRadikal/Free-v2ray-Configs/main/verified/configs.txt",
    "https://raw.githubusercontent.com/0xRadikal/Free-v2ray-Configs/main/fast/configs.txt",
    "https://raw.githubusercontent.com/0xRadikal/Free-v2ray-Configs/main/secure/configs.txt",
    "https://raw.githubusercontent.com/0xRadikal/Free-v2ray-Configs/main/all/configs.txt",
    "https://raw.githubusercontent.com/0xRadikal/Free-v2ray-Configs/main/protocols/vless.txt",
    "https://raw.githubusercontent.com/zieng2/wl/main/vless_universal.txt",
    "https://raw.githubusercontent.com/indelingDanil/MyAppVPN/proxylist/output/filtered.txt",
    "https://raw.githubusercontent.com/ninjastrikers/Nexus-nodes/main/configs/all.txt",
]

# Larger payload to trigger / detect the ~15-20 KB freeze
TEST_URL = "https://www.gstatic.com/generate_204"          # used for follow-up stability check
# ~150 KB public object for multi-stage DPI / freeze detection
LARGE_TEST_URL = "https://speed.cloudflare.com/__down?bytes=150000"

CONNECT_TIMEOUT = 4
REQUEST_TIMEOUT = 12
PREFILTER_TIMEOUT = 3
PREFILTER_WORKERS = 100
VALIDATE_WORKERS = 20
MAX_PER_24 = 5                    # diversity limit
XRAY_DIR = os.path.join(tempfile.gettempdir(), "xray-validator-bin")
SCRIPT_DEADLINE_SECONDS = 28 * 60
SCRIPT_START_TIME = time.time()

# Country detection settings
COUNTRY_TIMEOUT = 5.0
COUNTRY_TUNNEL_ROUNDS = 2
COUNTRY_DIRECT_ROUNDS = 2
INVALID_CODES = {"XX", "T1", "ZZ", "AA", "A1", "A2", "O1"}
CODE_RE = re.compile(r"^[A-Z]{2}$")

# Cloudflare handling
#   "deprioritize": Cloudflare nodes are validated and listed last (still kept as a backup)
#   "drop":         Cloudflare nodes are removed before validation
CF_MODE = "deprioritize"
CF_PENALTY = 1000
CF_IPS_URL = "https://www.cloudflare.com/ips-v4"
CF_FALLBACK_V4 = [
    "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22",
    "141.101.64.0/18", "108.162.192.0/18", "190.93.240.0/20", "188.114.96.0/20",
    "197.234.240.0/22", "198.41.128.0/17", "162.158.0.0/15", "104.16.0.0/13",
    "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22",
]
CF_DOMAINS = (
    "cloudflare.com", "cloudflare.net", "cloudflare-dns.com", "cloudflare-ech.com",
    "workers.dev", "pages.dev", "trycloudflare.com",
)

_cf_nets = []
CF_LINES = set()   # filled after the reachability prefilter

_country_cache = {}
_country_lock = threading.Lock()
_direct_lock = threading.Lock()
_direct_last_call = 0.0
DIRECT_MIN_GAP = 0.15

# Filled during validation: original uri -> country code ("" when unknown)
COUNTRY_BY_LINE = {}


def time_remaining():
    return SCRIPT_DEADLINE_SECONDS - (time.time() - SCRIPT_START_TIME)

# ---------------------------------------------------------------------------
# Fetch
# ---------------------------------------------------------------------------
def fetch_and_clean_configs():
    valid_configs = []
    protocol_pattern = re.compile(r'^vless://[^\s]+')
    for url in SOURCES:
        try:
            print(f"Fetching from: {url}")
            req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(req, timeout=15) as response:
                raw_data = response.read().decode('utf-8', errors='ignore')
                for line in raw_data.splitlines():
                    cleaned = line.strip()
                    if protocol_pattern.match(cleaned) and cleaned not in valid_configs:
                        valid_configs.append(cleaned)
        except Exception as e:
            print(f"Failed to read from source {url}: {e}")
    return valid_configs

# ---------------------------------------------------------------------------
# Xray binary
# ---------------------------------------------------------------------------
def ensure_xray_binary():
    binary_name = "xray.exe" if platform.system() == "Windows" else "xray"
    binary_path = os.path.join(XRAY_DIR, binary_name)
    if os.path.exists(binary_path):
        return binary_path

    os.makedirs(XRAY_DIR, exist_ok=True)
    system = platform.system()
    machine = platform.machine().lower()

    if system == "Linux" and machine in ("x86_64", "amd64"):
        asset_suffix = "linux-64.zip"
    elif system == "Linux" and "arm" in machine:
        asset_suffix = "linux-arm64-v8a.zip"
    elif system == "Darwin":
        asset_suffix = "macos-64.zip"
    elif system == "Windows":
        asset_suffix = "windows-64.zip"
    else:
        raise RuntimeError(f"Unsupported platform: {system}/{machine}")

    api_req = urllib.request.Request(
        "https://api.github.com/repos/XTLS/Xray-core/releases/latest",
        headers={'User-Agent': 'Mozilla/5.0'}
    )
    with urllib.request.urlopen(api_req, timeout=15) as resp:
        release = json.loads(resp.read().decode('utf-8'))

    asset_url = None
    for asset in release.get("assets", []):
        if asset["name"].endswith(asset_suffix):
            asset_url = asset["browser_download_url"]
            break
    if not asset_url:
        raise RuntimeError(f"No Xray asset for {asset_suffix}")

    print(f"Downloading xray from: {asset_url}")
    dl_req = urllib.request.Request(asset_url, headers={'User-Agent': 'Mozilla/5.0'})
    with urllib.request.urlopen(dl_req, timeout=60) as resp:
        zip_bytes = resp.read()

    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        zf.extractall(XRAY_DIR)

    if not os.path.exists(binary_path):
        raise RuntimeError(f"Binary not found after extract: {binary_path}")

    st = os.stat(binary_path)
    os.chmod(binary_path, st.st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return binary_path

# ---------------------------------------------------------------------------
# Parser — Reality + chrome + XHTTP awareness
# ---------------------------------------------------------------------------
def parse_vless(uri):
    try:
        parsed = urllib.parse.urlsplit(uri)
        uuid = parsed.username
        host = parsed.hostname
        port = parsed.port or 443
        params = urllib.parse.parse_qs(parsed.query)

        def p(key, default=None):
            vals = params.get(key)
            return vals[0] if vals else default

        network = (p("type") or p("net") or "tcp").lower()
        security = (p("security") or "none").lower()
        flow = p("flow")
        sni = p("sni") or p("host") or host
        fp = (p("fp") or "chrome").lower()
        pbk = p("pbk") or p("publicKey") or ""
        sid = p("sid") or p("shortId") or ""
        path = p("path") or "/"
        mode = (p("mode") or p("xhttpMode") or "auto").lower()

        # Only keep configs that can look like real HTTPS
        if security not in ("reality", "tls"):
            return None
        if security == "reality" and not pbk:
            return None

        # Drop non-Vision flows (cleaner fingerprint)
        if flow and "vision" not in flow.lower():
            flow = None

        # Normalize fingerprint
        if fp not in ("chrome", "firefox", "safari", "ios", "android", "edge", "random"):
            fp = "chrome"

        stream_settings = {
            "network": network if network in ("tcp", "raw", "ws", "grpc", "xhttp", "splithttp") else "tcp",
            "security": security,
        }

        if security == "reality":
            stream_settings["realitySettings"] = {
                "show": False,
                "fingerprint": fp,
                "serverName": sni,
                "publicKey": pbk,
                "shortId": sid,
            }
        else:  # tls
            stream_settings["tlsSettings"] = {
                "serverName": sni,
                "fingerprint": fp,
                "allowInsecure": False,
            }

        # Transport-specific
        if network in ("xhttp", "splithttp"):
            xhttp = {
                "path": path if path.endswith("/") else path + "/",
                "mode": mode if mode in ("auto", "stream-one", "stream-up", "packet-up") else "stream-one",
            }
            # Recommended padding against packet-size fingerprinting
            xhttp["extra"] = {
                "xPaddingBytes": "100-500"
            }
            stream_settings["xhttpSettings"] = xhttp
            # XHTTP + Vision is not supported; drop flow
            flow = None
        elif network == "ws":
            headers = {}
            h = p("host")
            if h:
                headers["Host"] = h
            stream_settings["wsSettings"] = {"path": path, "headers": headers}
        elif network == "grpc":
            stream_settings["grpcSettings"] = {"serviceName": p("serviceName") or ""}

        user = {"id": uuid, "encryption": "none"}
        if flow:
            user["flow"] = flow

        outbound = {
            "protocol": "vless",
            "settings": {
                "vnext": [{
                    "address": host,
                    "port": int(port),
                    "users": [user]
                }]
            },
            "streamSettings": stream_settings
        }
        return outbound
    except Exception:
        return None

PARSERS = {"vless": parse_vless}

def extract_host_port(outbound):
    server = outbound["settings"]["vnext"][0]
    return server["address"], server["port"]

def parse_line(line):
    scheme = line.split("://", 1)[0].lower()
    parser = PARSERS.get(scheme)
    return parser(line) if parser else None

# ---------------------------------------------------------------------------
# Cloudflare detection (IP range + SNI/host domain)
# ---------------------------------------------------------------------------
def load_cloudflare_ranges():
    """Download Cloudflare's current IPv4 ranges, falling back to the built in list."""
    global _cf_nets
    cidrs = []
    try:
        req = urllib.request.Request(CF_IPS_URL, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as r:
            cidrs = [ln.strip() for ln in r.read().decode("utf-8", errors="ignore").splitlines() if ln.strip()]
    except Exception as e:
        print(f"Could not download Cloudflare ranges ({e}); using built in list.")

    if not cidrs:
        cidrs = CF_FALLBACK_V4

    nets = []
    for c in cidrs:
        try:
            nets.append(ipaddress.ip_network(c, strict=False))
        except ValueError:
            continue
    _cf_nets = nets


def ip_is_cloudflare(ip):
    if not ip:
        return False
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in net for net in _cf_nets)


def name_is_cloudflare(name):
    n = (name or "").lower().rstrip(".")
    if not n:
        return False
    return any(n == d or n.endswith("." + d) for d in CF_DOMAINS)


def outbound_sni(outbound):
    stream = outbound.get("streamSettings", {})
    for key in ("realitySettings", "tlsSettings"):
        section = stream.get(key) or {}
        if section.get("serverName"):
            return section["serverName"]
    return ""


def is_cloudflare_node(outbound):
    host, _ = extract_host_port(outbound)
    if name_is_cloudflare(outbound_sni(outbound)) or name_is_cloudflare(host):
        return True
    return ip_is_cloudflare(resolve_ip(host))


def mark_cloudflare(lines, parsed_outbounds):
    """Fill CF_LINES with every reachable line that sits behind Cloudflare."""
    load_cloudflare_ranges()

    def check(line):
        try:
            return line, is_cloudflare_node(parsed_outbounds[line])
        except Exception:
            return line, False

    with ThreadPoolExecutor(max_workers=50) as pool:
        for line, flagged in pool.map(check, lines):
            if flagged:
                CF_LINES.add(line)

# ---------------------------------------------------------------------------
# Country detection (real exit country through the tunnel)
# ---------------------------------------------------------------------------
def resolve_ip(host):
    try:
        return socket.gethostbyname(host)
    except Exception:
        return None


def code_to_flag(code):
    return "".join(chr(0x1F1E6 + ord(c) - ord("A")) for c in code)


def _valid_code(value):
    if not isinstance(value, str):
        return None
    code = value.strip().upper()
    if CODE_RE.match(code) and code not in INVALID_CODES:
        return code
    return None


def _json_field(body, *keys):
    try:
        data = json.loads(body)
    except Exception:
        return None
    for key in keys:
        if isinstance(data, dict) and data.get(key):
            return str(data[key])
    return None


def _parse_cf_trace(body):
    code = ip = None
    for line in body.splitlines():
        if line.startswith("loc="):
            code = _valid_code(line[4:])
        elif line.startswith("ip="):
            ip = line[3:].strip()
    return code, ip


def _parse_provider(kind, body):
    if kind == "cf":
        return _parse_cf_trace(body)
    if kind == "text":
        return _valid_code(body.strip()), None
    if kind.startswith("json:"):
        field = kind.split(":", 1)[1]
        ip = _json_field(body, "ip", "query")
        return _valid_code(_json_field(body, field)), ip
    return None, None


# Queried THROUGH the tunnel: they report the real exit IP country.
TUNNEL_PROVIDERS = [
    ("https://www.cloudflare.com/cdn-cgi/trace", "cf"),
    ("https://api.country.is/", "json:country"),
    ("https://ipwho.is/", "json:country_code"),
    ("https://ipinfo.io/country", "text"),
    ("https://ipapi.co/country/", "text"),
]

# Queried DIRECTLY by IP: fallback only.
DIRECT_PROVIDERS = [
    ("https://api.country.is/{ip}", "json:country"),
    ("https://ipwho.is/{ip}", "json:country_code"),
    ("https://ipinfo.io/{ip}/country", "text"),
    ("https://ipapi.co/{ip}/country/", "text"),
    ("http://ip-api.com/json/{ip}?fields=status,countryCode", "json:countryCode"),
]


def http_get_via_proxy(port, url, timeout, max_bytes=None):
    proxy_handler = urllib.request.ProxyHandler({
        "http": f"http://127.0.0.1:{port}",
        "https": f"http://127.0.0.1:{port}",
    })
    opener = urllib.request.build_opener(proxy_handler)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with opener.open(req, timeout=timeout) as resp:
            body = resp.read(max_bytes) if max_bytes else resp.read()
            return 200 <= resp.status < 400, body
    except Exception:
        return False, b""


def country_via_tunnel(port):
    for _ in range(COUNTRY_TUNNEL_ROUNDS):
        for url, kind in TUNNEL_PROVIDERS:
            ok, body = http_get_via_proxy(port, url, COUNTRY_TIMEOUT, max_bytes=4096)
            if not ok or not body:
                continue
            code, ip = _parse_provider(kind, body.decode("utf-8", errors="ignore"))
            if code:
                return code, ip
    return None, None


def _direct_fetch(url):
    global _direct_last_call
    with _direct_lock:
        wait = DIRECT_MIN_GAP - (time.time() - _direct_last_call)
        if wait > 0:
            time.sleep(wait)
        _direct_last_call = time.time()
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=COUNTRY_TIMEOUT) as r:
            return r.read(4096).decode("utf-8", errors="ignore")
    except Exception:
        return None


def country_via_direct(ip):
    if not ip:
        return None
    with _country_lock:
        cached = _country_cache.get(ip)
    if cached:
        return cached

    for round_no in range(COUNTRY_DIRECT_ROUNDS):
        for template, kind in DIRECT_PROVIDERS:
            body = _direct_fetch(template.format(ip=ip))
            if not body:
                continue
            code, _ = _parse_provider(kind, body)
            if code:
                with _country_lock:
                    _country_cache[ip] = code
                return code
        time.sleep(0.5 * (round_no + 1))
    return None


def detect_country(port, node_ip):
    """Returns a 2 letter country code, or None if no real country could be confirmed."""
    code, exit_ip = country_via_tunnel(port)
    if not code:
        code = country_via_direct(exit_ip or node_ip)
    if not code and exit_ip and node_ip and exit_ip != node_ip:
        code = country_via_direct(node_ip)
    return code

# ---------------------------------------------------------------------------
# DPI priority scoring — validate strongest nodes first
# ---------------------------------------------------------------------------
def dpi_priority_score(uri: str) -> int:
    """
    Higher score = stronger DPI evasion characteristics.
    Priority: Reality + XHTTP/SplitHTTP + Vision > Reality + Vision > Reality > TLS + XHTTP > rest.
    Nodes behind Cloudflare get a large penalty so they always come last.
    """
    u = uri.lower()
    score = 0

    if "security=reality" in u or "security%3dreality" in u:
        score += 100
    elif "security=tls" in u or "security%3dtls" in u:
        score += 20

    if "type=xhttp" in u or "type%3dxhttp" in u or "type=splithttp" in u or "type%3dsplithttp" in u:
        score += 50
    elif "type=ws" in u or "type%3dws" in u:
        score += 10
    elif "type=grpc" in u or "type%3dgrpc" in u:
        score += 5

    if "flow=xtls-rprx-vision" in u or "flow%3dxtls-rprx-vision" in u or "vision" in u:
        score += 30

    if "fp=chrome" in u or "fp%3dchrome" in u:
        score += 5

    if "mode=stream-one" in u or "mode%3dstream-one" in u:
        score += 10

    if uri in CF_LINES:
        score -= CF_PENALTY

    return score

# ---------------------------------------------------------------------------
# /24 diversity filter
# ---------------------------------------------------------------------------
def get_24(host):
    try:
        ip = socket.gethostbyname(host)
        net = ipaddress.ip_network(f"{ip}/24", strict=False)
        return str(net)
    except Exception:
        return host  # fallback to hostname

def apply_subnet_limit(lines, parsed_outbounds, max_per_24=MAX_PER_24):
    buckets = defaultdict(list)
    for line in lines:
        try:
            host, _ = extract_host_port(parsed_outbounds[line])
            key = get_24(host)
            buckets[key].append(line)
        except Exception:
            continue

    selected = []
    for subnet, group in buckets.items():
        # Non Cloudflare first, then Reality, then any XHTTP, otherwise just take first N
        group.sort(key=lambda l: (
            1 if l in CF_LINES else 0,
            0 if "reality" in l.lower() else 1,
            0 if "xhttp" in l.lower() or "splithttp" in l.lower() else 1
        ))
        selected.extend(group[:max_per_24])
        if len(group) > max_per_24:
            print(f"  Dropped {len(group)-max_per_24} nodes from {subnet} (limit {max_per_24})")
    return selected

# ---------------------------------------------------------------------------
# Reachability
# ---------------------------------------------------------------------------
def tcp_reachable(host, port, timeout):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False

def prefilter_reachable(configs, max_workers=PREFILTER_WORKERS, timeout=PREFILTER_TIMEOUT):
    reachable_lines = []
    parsed_outbounds = {}
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {}
        for line in configs:
            outbound = parse_line(line)
            if not outbound:
                continue
            try:
                host, port = extract_host_port(outbound)
            except Exception:
                continue
            parsed_outbounds[line] = outbound
            futures[pool.submit(tcp_reachable, host, port, timeout)] = line

        for future in as_completed(futures):
            line = futures[future]
            try:
                if future.result():
                    reachable_lines.append(line)
            except Exception:
                pass
    return reachable_lines, parsed_outbounds

# ---------------------------------------------------------------------------
# Validation (multi-stage large payload + stability + country)
# ---------------------------------------------------------------------------
def build_test_config(outbound, local_port):
    return {
        "log": {"loglevel": "warning"},
        "inbounds": [{
            "port": local_port,
            "protocol": "http",
            "settings": {"auth": "noauth", "udp": True}
        }],
        "outbounds": [outbound]
    }

def wait_for_port(port, timeout_s):
    start = time.time()
    while time.time() - start < timeout_s:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.1)
    return False

def request_through_proxy(port, timeout_s, url=LARGE_TEST_URL):
    """
    Multi-stage stability check against behavioral DPI:
      1. Download ~150 KB payload (catches early freezes / size-based drops)
      2. Pause 2 s (simulates idle / keep-alive behaviour)
      3. Follow-up generate_204 request (catches post-handshake drops)
    """
    proxy_handler = urllib.request.ProxyHandler({
        "http": f"http://127.0.0.1:{port}",
        "https": f"http://127.0.0.1:{port}",
    })
    opener = urllib.request.build_opener(proxy_handler)

    # Stage 1 — large transfer
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with opener.open(req, timeout=timeout_s) as resp:
        data = resp.read()
        if not (resp.status < 400 and len(data) > 100000):  # must transfer >100 KB of the 150 KB object
            return False

    # Stage 2 — short idle
    time.sleep(2)

    # Stage 3 — follow-up lightweight request
    req2 = urllib.request.Request(TEST_URL, headers={"User-Agent": "Mozilla/5.0"})
    with opener.open(req2, timeout=timeout_s) as resp2:
        return resp2.status < 400

def validate_config(outbound, xray_bin, local_port):
    """
    Returns None if the node is dead.
    Returns the 2 letter country code if the node works and its country is confirmed.
    Returns "" if the node works but its country could not be confirmed (node is still kept).
    """
    config_path = os.path.join(tempfile.gettempdir(), f"xray-validate-{local_port}.json")
    process = None
    try:
        with open(config_path, "w", encoding="utf-8") as f:
            json.dump(build_test_config(outbound, local_port), f)

        process = subprocess.Popen(
            [xray_bin, "run", "-c", config_path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL
        )
        if not wait_for_port(local_port, CONNECT_TIMEOUT):
            return None
        if not request_through_proxy(local_port, REQUEST_TIMEOUT):
            return None

        # Node works. Try to find its real exit country through the live tunnel.
        # A failed lookup never drops the node.
        try:
            host, _ = extract_host_port(outbound)
            return detect_country(local_port, resolve_ip(host)) or ""
        except Exception:
            return ""
    except Exception:
        return None
    finally:
        if process:
            process.kill()
            try:
                process.wait(timeout=3)
            except Exception:
                pass
        try:
            os.remove(config_path)
        except OSError:
            pass

# ---------------------------------------------------------------------------
# Clean output formatting (padding only on genuine XHTTP/SplitHTTP nodes)
# ---------------------------------------------------------------------------
def format_output_uri(uri: str, code: str) -> str:
    """
    Inject xPaddingBytes extra parameter only onto real XHTTP / SplitHTTP URIs.
    Leaves TCP/WS/gRPC/Reality-TCP URIs untouched. No forced type= rewrite.
    Rewrites the fragment with the real country code + flag when the country is known.
    When it is unknown, the original fragment is left exactly as it was.
    """
    try:
        parsed = urllib.parse.urlsplit(uri)

        lower = uri.lower()
        is_xhttp = (
            "type=xhttp" in lower or "type%3dxhttp" in lower or
            "type=splithttp" in lower or "type%3dsplithttp" in lower
        )

        qs = urllib.parse.parse_qs(parsed.query)

        if is_xhttp:
            # Ensure padding is present (JSON-style extra for clients that understand it)
            if "extra" not in qs:
                qs["extra"] = [json.dumps({"xPaddingBytes": "100-500"})]
            # Also keep the flat form for broader compatibility
            if "xPaddingBytes" not in qs:
                qs["xPaddingBytes"] = ["100-500"]

        new_query = urllib.parse.urlencode({k: v[0] for k, v in qs.items()}, doseq=False)

        if code:
            new_fragment = f"{code} {code_to_flag(code)}"
        else:
            new_fragment = parsed.fragment  # keep the node's own original label

        return urllib.parse.urlunsplit((
            parsed.scheme, parsed.netloc, parsed.path, new_query, new_fragment
        ))
    except Exception:
        return uri  # never lose a working node because of formatting

def write_and_exit(working_configs, reason):
    # Sort strongest DPI-evading nodes first (Cloudflare nodes last), then format
    sorted_uris = sorted(working_configs, key=dpi_priority_score, reverse=True)
    final = []
    unknown = 0
    for uri in sorted_uris:
        code = COUNTRY_BY_LINE.get(uri, "")
        if not code:
            unknown += 1
        formatted = format_output_uri(uri, code)
        if formatted:
            final.append(formatted)

    if unknown:
        print(f"{unknown} working nodes kept with their original label (country not confirmed).")

    cf_working = sum(1 for u in working_configs if u in CF_LINES)
    if cf_working:
        print(f"{cf_working} working nodes are behind Cloudflare and were placed last.")

    with open("configs.txt", "w", encoding="utf-8") as f:
        f.write("\n".join(final))
    print(f"{reason} Wrote {len(final)} working configs (sorted strongest→weakest) to configs.txt.")
    os._exit(0)

def validate_all(parsed_outbounds, xray_bin, max_workers=VALIDATE_WORKERS):
    working = []
    # Priority order: validate high-score (Reality+XHTTP/Vision) nodes first, Cloudflare nodes last
    lines = sorted(parsed_outbounds.keys(), key=dpi_priority_score, reverse=True)
    base_port = 21000
    pool = ThreadPoolExecutor(max_workers=max_workers)
    futures = {}
    for i, line in enumerate(lines):
        port = base_port + (i % 2000)   # avoid port exhaustion
        futures[pool.submit(validate_config, parsed_outbounds[line], xray_bin, port)] = line

    done_count = 0
    total = len(futures)
    for future in as_completed(futures):
        done_count += 1
        line = futures[future]
        try:
            code = future.result()
        except Exception:
            code = None
        if code is not None:
            # Working node. code may be "" when the country is unknown.
            COUNTRY_BY_LINE[line] = code
            working.append(line)
            print(f"[{done_count}/{total}] OK {code or 'original label'}: {line[:90]}...")
        else:
            print(f"[{done_count}/{total}] dead: {line[:90]}...")
        if time_remaining() <= 0:
            print("Time budget exhausted, stopping early.")
            pool.shutdown(wait=False, cancel_futures=True)
            write_and_exit(working, "Stopped early due to time budget.")
    pool.shutdown(wait=True)
    return working

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    print("Step 1: collecting candidate configs...")
    candidates = fetch_and_clean_configs()
    print(f"Collected {len(candidates)} unique candidates.")

    if not candidates:
        write_and_exit([], "Nothing to validate.")

    if time_remaining() <= 0:
        write_and_exit([], "Ran out of time before validation.")

    print("Step 2: preparing xray binary...")
    xray_bin = ensure_xray_binary()

    print(f"Step 3: TCP reachability pre-filter ({len(candidates)} candidates)...")
    reachable_lines, parsed_outbounds = prefilter_reachable(candidates)
    print(f"{len(reachable_lines)} reachable.")

    if not reachable_lines:
        write_and_exit([], "No candidates passed reachability.")

    print("Step 3a: detecting Cloudflare nodes...")
    mark_cloudflare(reachable_lines, parsed_outbounds)
    print(f"{len(CF_LINES)} of {len(reachable_lines)} reachable nodes are behind Cloudflare "
          f"(mode: {CF_MODE}).")
    if CF_MODE == "drop":
        reachable_lines = [l for l in reachable_lines if l not in CF_LINES]
        print(f"{len(reachable_lines)} left after removing Cloudflare nodes.")
        if not reachable_lines:
            write_and_exit([], "Only Cloudflare nodes were reachable.")

    print(f"Step 3b: applying /24 diversity limit (max {MAX_PER_24} per subnet)...")
    diversified = apply_subnet_limit(reachable_lines, parsed_outbounds)
    print(f"{len(diversified)} after diversity filter.")

    if time_remaining() <= 0:
        write_and_exit([], "Ran out of time during diversity filter.")

    print("Step 4: full validation with multi-stage payload (150 KB + stability check + country)...")
    final_outbounds = {line: parsed_outbounds[line] for line in diversified if line in parsed_outbounds}
    working_configs = validate_all(final_outbounds, xray_bin)
    write_and_exit(working_configs, "Finished full validation pass.")

if __name__ == "__main__":
    main()
