#!/usr/bin/env python3
"""
meshd v3 — keeps this device's WireGuard mesh links alive via the broker.

Each cycle:
  1. STUN our public IP -> endpoint <ip>:<wg_port>; register + heartbeat.
  2. GET /api/peers -> the devices we're linked to, with direction flags.
  3. Reconcile WG peers: add/refresh each allowed peer (endpoint, allowed-ips,
     keepalive). TOFU-pin each peer's pubkey — if the broker ever returns a
     DIFFERENT key for a known peer, refuse it and alert (broker can't swap keys).
     Remove WG peers that are no longer linked.
  4. Apply the one-way firewall (pf) from the ACL flags:
       - peer_can_initiate == False  -> block inbound from that peer's mesh IP
       - i_can_initiate    == False  -> block new outbound initiations to that peer
     (stateful, so replies to allowed flows still pass; scoped to mesh IPs only.)

Runs as root (LaunchDaemon/systemd). Config JSON at $WG_AGENT_CONF or ~/.wg-mesh/agent.json
"""
import grp, hashlib, json, os, platform, pwd, re, shlex, shutil, socket, struct, subprocess, sys, tempfile, time, urllib.parse, urllib.request
import ipaddress, random

# A Linux node joins the same mesh and runs this
# same agent — wg/wg-quick are identical there; only the packet filter and ping flags differ.
LINUX = platform.system() == "Linux"

C = json.load(open(os.environ.get("WG_AGENT_CONF", os.path.expanduser("~/.wg-mesh/agent.json"))))
BROKER = C["broker_url"].rstrip("/"); TOKEN = C["broker_token"]
ID = C["id"]; PORT = int(C.get("wg_port", 51820)); WG_CONF = C["wg_conf"]
MY_PUB = C.get("my_wg_pubkey") or open(os.path.expanduser("~/.wg-mesh/pub.key")).read().strip()
INTERVAL = int(C.get("interval", 15)); STALE = int(C.get("stale_seconds", 180))
UPDATE_INTERVAL = int(C.get("update_interval", 3600))
NEXT_UPDATE = 0
LAST_REPAIR_TS = None
LAST_POWER_ASSERT = 0
POWER_ASSERT_PROC = None
LAST_UPNP_ASSERT = 0
LOG_BUFFER = []
LOG_FLUSH_INTERVAL = int(C.get("log_flush_interval", 60))
LAST_LOG_FLUSH = 0
LAST_HTTP_ERROR_LOG = {}
HTTP_ERROR_STREAK = {}
HTTP_ERROR_ALERTED = {}
HTTP_ALERT_AFTER = int(C.get("http_error_alert_seconds", 300))
LAST_PEERS = []
LAST_STATUS_CHECK = 0
# Which peers we have reported as down. Kept on disk: an agent restart (update, port repair)
# used to forget an open 【メッシュ警告】, so its 【メッシュ復旧】 never came and the watcher kept
# reading the link as broken after it was fixed.
ALERT_STATE_PATH = os.path.join(os.path.dirname(os.path.abspath(
    os.environ.get("WG_AGENT_CONF", os.path.expanduser("~/.wg-mesh/agent.json")))), "alert-state.json")
try:
    ALERT_STATE = json.load(open(ALERT_STATE_PATH))
    if not isinstance(ALERT_STATE, dict):
        ALERT_STATE = {}
except Exception:
    ALERT_STATE = {}

def set_alert_state(key, value):
    ALERT_STATE[key] = value
    try:
        tmp = ALERT_STATE_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(ALERT_STATE, f)
        os.replace(tmp, ALERT_STATE_PATH)
    except Exception as e:
        log("alert state save failed:", e, level="warn")
PEER_FAILS = {}
LAST_STATUS_DEVICES = []
LAST_STUN_ERROR_LOG = 0
LAST_HEALTH_CHECK = 0
HEALTH_STATE = {"level": ALERT_STATE.get("node_health", "ok")}
ALERT_CONFIG = {
    "enabled": False,      # the hub says so on every cycle; the destination is set there, once
    "priority": [],
    "offline_alert_ms": int(C.get("offline_alert_ms", 180000)),
    "reachability_alerts_enabled": bool(C.get("reachability_alerts_enabled", False)),
}
# Beside the config, not beside the invoking user's home: on Linux this runs as root from
# /etc/wg-mesh, and pinning into /root would silently start a fresh trust store.
PINS_PATH = C.get("pins_path") or os.path.join(
    os.path.dirname(os.environ.get("WG_AGENT_CONF", os.path.expanduser("~/.wg-mesh/agent.json"))),
    "peer-pins.json")
MESH_NET = C.get("mesh_net", "10.77.1.0/24")
WGENV = {**os.environ, "PATH": "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"}
STUN = [("stun.l.google.com", 19302), ("stun.cloudflare.com", 3478), ("stun.nextcloud.com", 3478)]
_EP_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}:\d{1,5}\Z")
_KEY_RE = re.compile(r"^[A-Za-z0-9+/]{42,44}=\Z")
_IP_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}\Z")
_SSH_KEY_RE = re.compile(r"^(ssh|ecdsa|sk)-[a-zA-Z0-9@.-]+ [A-Za-z0-9+/=]+( [\w@.+ -]*)?\Z")

def allowed(switch):
    """Has this machine's own owner switched it on? Read from the local file each time; the hub cannot set it."""
    try:
        return json.load(open(config_path())).get(switch) is True
    except Exception:
        return False

def in_mesh(ip):
    try:
        return ipaddress.ip_address(ip) in ipaddress.ip_network(MESH_NET, strict=False)
    except ValueError:
        return False

def safe_url(url):
    """https, or plain http that never leaves this machine or the encrypted mesh."""
    u = urllib.parse.urlparse(url)
    return u.scheme == "https" or (u.scheme == "http" and (u.hostname in ("127.0.0.1", "localhost", "::1") or in_mesh(u.hostname or "")))

def log(*a, level="info"):
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    msg = " ".join(str(x) for x in a)
    print(ts, f"[{ID}]", msg, flush=True)
    LOG_BUFFER.append({"ts": ts, "device": ID, "level": level, "msg": msg})

# Every broker call re-resolves the broker hostname, and that name lives on duckdns with a
# 60s TTL — so a resolver that is down for even a few seconds takes the whole agent with it
# (systemd-resolved restarting mid unattended-upgrade on Linux, a Mac waking onto a new
# network). Keep the last good answer on disk and serve it while the resolver is unavailable.
DNS_CACHE_PATH = os.path.join(
    os.path.dirname(os.environ.get("WG_AGENT_CONF", os.path.expanduser("~/.wg-mesh/agent.json"))),
    "dns-cache.json")
DNS_CACHE_TTL = int(C.get("dns_cache_ttl", 86400))
_DNS_CACHE = {}
_DNS_FALLBACK_LOGGED = {}
_SYS_GETADDRINFO = socket.getaddrinfo

def _dns_cache_load():
    try:
        with open(DNS_CACHE_PATH) as f:
            data = json.load(f)
        if isinstance(data, dict):
            for host, entry in data.items():
                if isinstance(entry, dict) and entry.get("addrs"):
                    _DNS_CACHE[host] = entry
    except Exception:
        pass

def _dns_cache_save():
    try:
        d = os.path.dirname(DNS_CACHE_PATH)
        fd, tmp = tempfile.mkstemp(prefix=".dns-cache.", dir=d)
        with os.fdopen(fd, "w") as f:
            json.dump(_DNS_CACHE, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, DNS_CACHE_PATH)
    except Exception:
        pass

def _resolve_public(host, timeout=3):
    """Resolve an A record by asking public resolvers directly over UDP.

    Deliberately bypasses the system resolver. Another VPN can install itself as the DNS server
    for the whole machine; when that stops answering, the agent would die while the network was
    otherwise perfectly healthy.

    Neither overlay should be able to take the other down, so we stop depending on whoever
    currently owns /etc/resolv.conf and keep a path to the broker that no other overlay can revoke.
    """
    servers = C.get("dns_fallback_servers") or ["1.1.1.1", "8.8.8.8"]
    if isinstance(servers, str):
        servers = [servers]
    qname = b"".join(bytes([len(p)]) + p for p in host.encode("idna").split(b".")) + b"\x00"
    query = struct.pack(">HHHHHH", os.getpid() & 0xFFFF, 0x0100, 1, 0, 0, 0) + qname + struct.pack(">HH", 1, 1)
    for server in servers:
        s = None
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(timeout)
            s.sendto(query, (str(server), 53))
            data, _ = s.recvfrom(2048)
        except Exception:
            continue
        finally:
            try:
                if s:
                    s.close()
            except Exception:
                pass
        try:
            if len(data) < 12 or struct.unpack(">H", data[:2])[0] != (os.getpid() & 0xFFFF):
                continue
            qd, an = struct.unpack(">HH", data[4:8])
            i = 12
            for _ in range(qd):                       # skip the echoed question
                while i < len(data) and data[i]:
                    if data[i] & 0xC0 == 0xC0:
                        i += 1
                        break
                    i += 1 + data[i]
                i += 1
                i += 4
            out = []
            for _ in range(an):
                if i + 2 <= len(data) and data[i] & 0xC0 == 0xC0:
                    i += 2
                else:
                    while i < len(data) and data[i]:
                        i += 1 + data[i]
                    i += 1
                rtype, _rclass, _ttl, rdlen = struct.unpack(">HHIH", data[i:i+10])
                i += 10
                if rtype == 1 and rdlen == 4:
                    out.append(socket.inet_ntoa(data[i:i+4]))
                i += rdlen
            if out:
                return out
        except Exception:
            continue
    return []


def _caching_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    key = str(host or "")
    # Literal addresses and binds never touch DNS; leave them entirely alone.
    if not key or _IP_RE.match(key) or ":" in key:
        return _SYS_GETADDRINFO(host, port, family, type, proto, flags)
    try:
        res = _SYS_GETADDRINFO(host, port, family, type, proto, flags)
    except socket.gaierror:
        # Ask public resolvers ourselves before trusting a cached answer: a hijacked or
        # broken system resolver is not a reason to use stale data when the network works.
        public = _resolve_public(key)
        for ip in public:
            try:
                out = _SYS_GETADDRINFO(ip, port, family, type, proto, flags)
            except Exception:
                continue
            now = time.time()
            if now - _DNS_FALLBACK_LOGGED.get(key, 0) > 300:
                _DNS_FALLBACK_LOGGED[key] = now
                log("system resolver failed for", key, "- resolved", ip,
                    "via public DNS", level="warn")
            _DNS_CACHE[key] = {"addrs": public, "ts": time.time()}
            _dns_cache_save()
            return out
        entry = _DNS_CACHE.get(key) or {}
        age = time.time() - float(entry.get("ts") or 0)
        if age > DNS_CACHE_TTL:
            raise
        for ip in entry.get("addrs") or []:
            try:
                out = _SYS_GETADDRINFO(ip, port, family, type, proto, flags)
            except Exception:
                continue
            now = time.time()
            if now - _DNS_FALLBACK_LOGGED.get(key, 0) > 300:
                _DNS_FALLBACK_LOGGED[key] = now
                log("dns unavailable for", key, "- using cached address", ip,
                    f"({int(age)}s old)", level="warn")
            return out
        raise
    addrs = []
    for item in res:
        sockaddr = item[4] if len(item) > 4 else None
        if sockaddr and isinstance(sockaddr[0], str) and sockaddr[0] not in addrs:
            addrs.append(sockaddr[0])
    if addrs and (_DNS_CACHE.get(key) or {}).get("addrs") != addrs:
        _DNS_CACHE[key] = {"addrs": addrs, "ts": time.time()}
        _dns_cache_save()
    elif addrs:
        _DNS_CACHE[key]["ts"] = time.time()
    return res

_dns_cache_load()
socket.getaddrinfo = _caching_getaddrinfo

def _is_transient_net_error(e):
    s = str(e).lower()
    return any(t in s for t in (
        "temporary failure in name resolution", "name or service not known",
        "nodename nor servname", "no address associated with hostname",
        "timed out", "timeout", "connection reset", "connection refused",
        "network is unreachable", "no route to host", "network is down"))

def ensure_macos_awake():
    if LINUX:
        return
    global LAST_POWER_ASSERT, POWER_ASSERT_PROC
    if POWER_ASSERT_PROC is None or POWER_ASSERT_PROC.poll() is not None:
        try:
            POWER_ASSERT_PROC = subprocess.Popen(
                ["caffeinate", "-ims", "-w", str(os.getpid())],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=WGENV,
            )
            log("macOS wake assertion started")
        except Exception as e:
            log("macOS wake assertion failed:", e, level="error")
    now = time.time()
    if now - LAST_POWER_ASSERT < 3600:
        return
    LAST_POWER_ASSERT = now
    for cmd in (
        ["pmset", "-a", "sleep", "0"],
        ["pmset", "-a", "disksleep", "0"],
        ["pmset", "-a", "womp", "1"],
        ["pmset", "-a", "tcpkeepalive", "1"],
        ["pmset", "-a", "powernap", "1"],
        ["pmset", "-a", "autorestart", "1"],
        # Lid-close (clamshell) sleep ignores caffeinate; only disablesleep stops it, on battery too.
        ["pmset", "-a", "disablesleep", "1"],
        ["pmset", "-a", "standby", "0"],
        ["pmset", "-a", "autopoweroff", "0"],
    ):
        try:
            subprocess.run(cmd, env=WGENV, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        except Exception:
            pass
    log("macOS power settings asserted")
    del LOG_BUFFER[:-200]

def config_dir():
    return os.path.dirname(os.environ.get("WG_AGENT_CONF", os.path.expanduser("~/.wg-mesh/agent.json")))

def node_home():
    cd = config_dir()
    if cd.startswith("/Users/") and cd.endswith("/.wg-mesh"):
        return os.path.dirname(cd)
    return os.path.expanduser("~")

def sha256_bytes(b):
    return hashlib.sha256(b).hexdigest()

def sha256_file(path):
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return ""

def fetch_bytes(url):
    if not safe_url(url):
        raise RuntimeError("refusing to download over plain http")
    req = urllib.request.Request(url, headers={"User-Agent": "meshd-updater"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read()

def preserve_owner(path, tmp):
    try:
        st = os.stat(path)
    except Exception:
        try:
            st = os.stat(os.path.dirname(path))
        except Exception:
            return
    try:
        os.chown(tmp, st.st_uid, st.st_gid)
    except Exception:
        pass

def update_target(name):
    if name == "wg-agent.py":
        return os.path.join(config_dir(), "wg-agent.py")
    if name == "mesh_project_sdk.py":
        return os.path.join(config_dir(), "python", "mesh_project_sdk.py")
    if name in ("install.sh", "install-linux.sh", "uninstall.sh"):
        return os.path.join(config_dir(), name)
    if name in ("mesh",):
        return os.path.join(C.get("bin_dir") or ("/usr/local/bin" if LINUX else os.path.join(node_home(), "bin")), name)
    return ""

def maybe_update(force=False, restart_self=True):
    global NEXT_UPDATE
    now = time.time()
    if not force and now < NEXT_UPDATE:
        return {"ok": True, "skipped": "not_due", "next_update": int(NEXT_UPDATE)}
    NEXT_UPDATE = now + UPDATE_INTERVAL
    if not allowed("allow_update"):      # this runs as root, and the hub's files are not signed: the owner decides
        return {"ok": False, "skipped": "off", "error": "updates from the hub are off here; on that machine: mesh allow update on"}
    manifest_url = C.get("update_manifest_url") or f"{BROKER}/bootstrap/manifest.json"
    summary = {"ok": True, "manifest_url": manifest_url, "updated": [], "current": [], "skipped": []}
    try:
        manifest = json.loads(fetch_bytes(manifest_url).decode())
        summary["version"] = manifest.get("version", "unknown")
        base = manifest_url.rsplit("/", 1)[0]
        changed_self = False
        for item in manifest.get("files", []):
            name = item.get("name", "")
            target = update_target(name)
            want = item.get("sha256", "")
            if not target or not want:
                summary["skipped"].append({"name": name, "reason": "no_target_or_hash"})
                continue
            if sha256_file(target) == want:
                summary["current"].append(name)
                continue
            url = item.get("url") or f"{base}/{name}"
            data = fetch_bytes(url)
            if sha256_bytes(data) != want:
                log("update skipped: hash mismatch", name)
                summary["skipped"].append({"name": name, "reason": "hash_mismatch"})
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=f".{name}.", dir=os.path.dirname(target))
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            preserve_owner(target, tmp)
            os.chmod(tmp, int(str(item.get("mode", "0755")), 8))
            os.replace(tmp, target)
            log("updated", name, "to", manifest.get("version", "unknown"))
            summary["updated"].append(name)
            if name == "wg-agent.py":
                changed_self = True
        summary["changed_self"] = changed_self
        if changed_self:
            log("self-update applied")
            if restart_self:
                log("restarting after self-update")
                os.execv(sys.executable or "/usr/bin/python3", [sys.executable or "/usr/bin/python3", __file__])
        return summary
    except Exception as e:
        log("update check failed:", e, level="warn" if _is_transient_net_error(e) else "error")
        return {**summary, "ok": False, "error": str(e)}

def sync_existing_user_bins():
    if LINUX:
        return []
    manifest_url = C.get("update_manifest_url") or f"{BROKER}/bootstrap/manifest.json"
    synced = []
    try:
        manifest = json.loads(fetch_bytes(manifest_url).decode())
        base = manifest_url.rsplit("/", 1)[0]
        for item in manifest.get("files", []):
            name = item.get("name", "")
            if name not in ("mesh",):
                continue
            want = item.get("sha256", "")
            if not want:
                continue
            data = None
            for home_root in ("/Users",):
                try:
                    homes = [os.path.join(home_root, n) for n in os.listdir(home_root)]
                except Exception:
                    homes = []
                for home in homes:
                    target = os.path.join(home, "bin", name)
                    if not os.path.exists(target) or sha256_file(target) == want:
                        continue
                    if data is None:
                        data = fetch_bytes(item.get("url") or f"{base}/{name}")
                        if sha256_bytes(data) != want:
                            raise RuntimeError(f"hash mismatch {name}")
                    fd, tmp = tempfile.mkstemp(prefix=f".{name}.", dir=os.path.dirname(target))
                    with os.fdopen(fd, "wb") as f:
                        f.write(data)
                    preserve_owner(target, tmp)
                    os.chmod(tmp, int(str(item.get("mode", "0755")), 8))
                    os.replace(tmp, target)
                    synced.append(target)
    except Exception as e:
        log("user bin sync failed:", e, level="error")
    return synced

def stun_ip():
    for host, p in STUN:
        s = None
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.settimeout(4)
            s.sendto(struct.pack(">HHI", 1, 0, 0x2112A442) + os.urandom(12), (host, p))
            data, _ = s.recvfrom(2048)
            ml = struct.unpack(">H", data[2:4])[0]; i = 20; e = 20 + ml
            while i + 4 <= e:
                at, al = struct.unpack(">HH", data[i:i+4]); v = data[i+4:i+4+al]
                if at == 0x0020:
                    return socket.inet_ntoa(struct.pack(">I", struct.unpack(">I", v[4:8])[0] ^ 0x2112A442))
                i += 4 + al + ((4 - al % 4) % 4)
        except Exception:
            continue
        finally:
            try:
                if s:
                    s.close()
            except Exception:
                pass
    return None

def local_lan_ip():
    candidates = []
    s = None
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(2)
        s.connect(("1.1.1.1", 80))
        candidates.append(s.getsockname()[0])
    except Exception:
        pass
    finally:
        try:
            if s:
                s.close()
        except Exception:
            pass
    try:
        out = subprocess.check_output(["ifconfig"], text=True, env=WGENV, stderr=subprocess.DEVNULL, timeout=5)
        candidates.extend(re.findall(r"\binet\s+(\d+\.\d+\.\d+\.\d+)\b", out))
    except Exception:
        pass
    for ip in candidates:
        try:
            addr = ipaddress.ip_address(ip)
            if addr.is_private and not addr.is_loopback and addr not in ipaddress.ip_network(MESH_NET):
                return str(addr)
        except Exception:
            continue
    return ""

def _upnp_control_url(timeout=3):
    msg = "\r\n".join([
        "M-SEARCH * HTTP/1.1",
        "HOST: 239.255.255.250:1900",
        'MAN: "ssdp:discover"',
        "MX: 2",
        "ST: urn:schemas-upnp-org:device:InternetGatewayDevice:1",
        "", "",
    ]).encode()
    s = None
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        s.settimeout(timeout)
        s.sendto(msg, ("239.255.255.250", 1900))
        data, _ = s.recvfrom(4096)
        m = re.search(r"(?im)^location:\s*(\S+)", data.decode(errors="replace"))
        if not m:
            return None, None
        root_url = m.group(1).strip()
        root = urllib.request.urlopen(root_url, timeout=timeout).read().decode(errors="replace")
        svc = re.search(
            r"<service>.*?<serviceType>(urn:schemas-upnp-org:service:(?:WANIPConnection|WANPPPConnection):\d+)</serviceType>.*?<controlURL>(.*?)</controlURL>.*?</service>",
            root,
            re.S,
        )
        if not svc:
            return None, None
        return svc.group(1), urllib.parse.urljoin(root_url, svc.group(2))
    except Exception:
        return None, None
    finally:
        try:
            if s:
                s.close()
        except Exception:
            pass

def _upnp_soap(service_type, control_url, action, body, timeout=5):
    data = (
        '<?xml version="1.0"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        f'<s:Body><u:{action} xmlns:u="{service_type}">{body}</u:{action}></s:Body>'
        '</s:Envelope>'
    ).encode()
    req = urllib.request.Request(
        control_url,
        data=data,
        headers={
            "SOAPAction": f'"{service_type}#{action}"',
            "Content-Type": 'text/xml; charset="utf-8"',
        },
    )
    return urllib.request.urlopen(req, timeout=timeout).read()

def ensure_upnp_mapping():
    if LINUX or not C.get("ensure_upnp"):
        return
    global LAST_UPNP_ASSERT
    now = time.time()
    if now - LAST_UPNP_ASSERT < int(C.get("upnp_interval", 3600)):
        return
    LAST_UPNP_ASSERT = now
    lan_ip = local_lan_ip()
    if not lan_ip:
        log("UPnP skipped: no LAN IP", level="warn")
        return
    service_type, control_url = _upnp_control_url()
    if not service_type or not control_url:
        log("UPnP skipped: no InternetGatewayDevice", level="warn")
        return
    body = (
        "<NewRemoteHost></NewRemoteHost>"
        f"<NewExternalPort>{PORT}</NewExternalPort>"
        "<NewProtocol>UDP</NewProtocol>"
        f"<NewInternalPort>{PORT}</NewInternalPort>"
        f"<NewInternalClient>{lan_ip}</NewInternalClient>"
        "<NewEnabled>1</NewEnabled>"
        f"<NewPortMappingDescription>one-chat-mesh-{ID}-{PORT}</NewPortMappingDescription>"
        "<NewLeaseDuration>0</NewLeaseDuration>"
    )
    try:
        _upnp_soap(service_type, control_url, "AddPortMapping", body)
        log("UPnP mapping asserted", f"{PORT}/UDP -> {lan_ip}:{PORT}")
    except Exception as e:
        delete_body = (
            "<NewRemoteHost></NewRemoteHost>"
            f"<NewExternalPort>{PORT}</NewExternalPort>"
            "<NewProtocol>UDP</NewProtocol>"
        )
        try:
            _upnp_soap(service_type, control_url, "DeletePortMapping", delete_body)
            _upnp_soap(service_type, control_url, "AddPortMapping", body)
            log("UPnP mapping repaired", f"{PORT}/UDP -> {lan_ip}:{PORT}")
        except Exception as retry_error:
            log("UPnP mapping failed:", e, "retry:", retry_error, level="error")

def agent_actual():
    try:
        user = pwd.getpwuid(os.stat(node_home()).st_uid).pw_name
    except Exception:
        user = os.path.basename(node_home())
    return {
        "host": socket.gethostname(),
        "user": user,
        "home": node_home(),
        "config_path": config_path(),
        "wg_conf": WG_CONF,
        "wg_port": PORT,
        "ensure_upnp": bool(C.get("ensure_upnp")),
        **node_health_actual(),
    }

def register_presence():
    global LAST_STUN_ERROR_LOG
    ip = stun_ip()
    body = {
        "id": ID,
        "pubkey": MY_PUB,
        "lan_ip": local_lan_ip(),
        "actual": agent_actual(),
    }
    if ip:
        body["endpoint"] = f"{ip}:{PORT}"
    else:
        now = time.time()
        if now - LAST_STUN_ERROR_LOG > 300:
            LAST_STUN_ERROR_LOG = now
            log("stun failed; sending heartbeat with previous endpoint", level="warn")
    return http("POST", "/api/register", body)

def _read_first_line(cmd, timeout=5):
    try:
        return subprocess.check_output(cmd, text=True, env=WGENV, stderr=subprocess.DEVNULL, timeout=timeout).strip()
    except Exception:
        return ""

def disk_health():
    try:
        out = subprocess.check_output(["df", "-Pk", "/"], text=True, env=WGENV, stderr=subprocess.DEVNULL, timeout=5)
        parts = out.splitlines()[-1].split()
        total_kb, used_kb, avail_kb, used_pct = int(parts[1]), int(parts[2]), int(parts[3]), int(parts[4].rstrip("%"))
        return {
            "used_pct": used_pct,
            "avail_gb": round(avail_kb / 1024 / 1024, 1),
            "total_gb": round(total_kb / 1024 / 1024, 1),
        }
    except Exception:
        return {}

def memory_health():
    try:
        if LINUX:
            values = {}
            for line in open("/proc/meminfo"):
                key, value = line.split(":", 1)
                values[key] = int(value.strip().split()[0])
            total = values.get("MemTotal", 0)
            avail = values.get("MemAvailable", 0)
            return {
                "avail_pct": round((avail / total) * 100, 1) if total else 0,
                "avail_gb": round(avail / 1024 / 1024, 1),
                "total_gb": round(total / 1024 / 1024, 1),
            }
        total_bytes = int(_read_first_line(["sysctl", "-n", "hw.memsize"]) or "0")
        page_size = int(_read_first_line(["pagesize"]) or "4096")
        vm = _read_first_line(["vm_stat"])
        counts = {}
        for line in vm.splitlines():
            m = re.match(r"([^:]+):\s+([0-9]+)\.", line.strip())
            if m:
                counts[m.group(1)] = int(m.group(2))
        available_pages = (
            counts.get("Pages free", 0)
            + counts.get("Pages inactive", 0)
            + counts.get("Pages speculative", 0)
        )
        avail_bytes = available_pages * page_size
        return {
            "avail_pct": round((avail_bytes / total_bytes) * 100, 1) if total_bytes else 0,
            "avail_gb": round(avail_bytes / 1024 / 1024 / 1024, 1),
            "total_gb": round(total_bytes / 1024 / 1024 / 1024, 1),
        }
    except Exception:
        return {}

def top_processes():
    try:
        out = subprocess.check_output(
            ["ps", "-axo", "pid,comm,%cpu,%mem", "-r"],
            text=True,
            env=WGENV,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        return "; ".join(" ".join(line.split()) for line in out.splitlines()[1:6])
    except Exception:
        return ""

def node_health_snapshot():
    disk = disk_health()
    mem = memory_health()
    load1 = os.getloadavg()[0] if hasattr(os, "getloadavg") else 0.0
    cpu_count = os.cpu_count() or 1
    load_per_cpu = load1 / max(cpu_count, 1)
    issues = []
    level = "ok"
    if disk:
        if disk["used_pct"] >= int(C.get("health_disk_critical_pct", 95)) or disk["avail_gb"] <= float(C.get("health_disk_critical_avail_gb", 5)):
            issues.append(f"disk critical: {disk['used_pct']}% used, {disk['avail_gb']}GB free")
            level = "critical"
        elif disk["used_pct"] >= int(C.get("health_disk_warn_pct", 90)) or disk["avail_gb"] <= float(C.get("health_disk_warn_avail_gb", 10)):
            issues.append(f"disk warning: {disk['used_pct']}% used, {disk['avail_gb']}GB free")
            if level == "ok":
                level = "warn"
    if mem:
        if mem["avail_pct"] <= float(C.get("health_mem_critical_avail_pct", 5)):
            issues.append(f"memory critical: {mem['avail_pct']}% available, {mem['avail_gb']}GB free")
            level = "critical"
        elif mem["avail_pct"] <= float(C.get("health_mem_warn_avail_pct", 10)):
            issues.append(f"memory warning: {mem['avail_pct']}% available, {mem['avail_gb']}GB free")
            if level == "ok":
                level = "warn"
    if WG_STATUS.get("dead"):
        age = WG_STATUS.get("wan_age")
        issues.append(f"wireguard: no WAN handshake for {int(age)}s" if age
                      else "wireguard: no WAN handshake with any peer")
        level = "critical"
    if load_per_cpu >= float(C.get("health_load_critical_per_cpu", 3.0)):
        issues.append(f"load critical: {load1:.2f} on {cpu_count} CPU")
        level = "critical"
    elif load_per_cpu >= float(C.get("health_load_warn_per_cpu", 2.0)):
        issues.append(f"load warning: {load1:.2f} on {cpu_count} CPU")
        if level == "ok":
            level = "warn"
    return {
        "level": level,
        "issues": issues,
        "disk": disk,
        "memory": mem,
        "load1": round(load1, 2),
        "cpu_count": cpu_count,
        "top": top_processes() if issues else "",
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }

def _wg_health_text():
    peers, age = WG_STATUS.get("wan_peers", 0), WG_STATUS.get("wan_age")
    if WG_STATUS.get("dead"):
        return f"dead: no WAN handshake with any of {peers} peers"
    if not peers:
        return "no wan peers"
    return f"{peers} wan peers / {age}s since handshake" if age is not None else f"{peers} wan peers / never"

def node_health_actual():
    snap = HEALTH_STATE if isinstance(HEALTH_STATE, dict) else {"level": "unknown"}
    disk = snap.get("disk") if isinstance(snap.get("disk"), dict) else {}
    mem = snap.get("memory") if isinstance(snap.get("memory"), dict) else {}
    return {
        "health_level": snap.get("level", "unknown"),
        "health_disk": f"{disk.get('used_pct', '?')}% used / {disk.get('avail_gb', '?')}GB free",
        "health_memory": f"{mem.get('avail_pct', '?')}% available / {mem.get('avail_gb', '?')}GB free",
        "health_load": f"{snap.get('load1', '?')} / {snap.get('cpu_count', '?')} cpu",
        "health_wg": _wg_health_text(),
        "health_checked_at": snap.get("checked_at", ""),
    }

def health_alert_text(snapshot, recovered=False):
    lines = [
        f"Node: {ID}",
        f"Host: {socket.gethostname()}",
        f"State: {'recovered' if recovered else snapshot.get('level', 'unknown')}",
        f"Checked: {snapshot.get('checked_at')}",
    ]
    for issue in snapshot.get("issues") or []:
        lines.append(f"- {issue}")
    if snapshot.get("top"):
        lines.append(f"Top processes: {snapshot.get('top')}")
    lines.append("Log: mesh devices / broker logs kind=node_health")
    return "\n".join(lines)

def monitor_node_health(force=False):
    global LAST_HEALTH_CHECK, HEALTH_STATE
    now = time.time()
    interval = int(C.get("health_check_interval", 60))
    if not force and now - LAST_HEALTH_CHECK < interval:
        return
    LAST_HEALTH_CHECK = now
    prev_level = ALERT_STATE.get("node_health", "ok")
    snapshot = node_health_snapshot()
    HEALTH_STATE = snapshot
    report("node_health", snapshot)
    level = snapshot.get("level", "ok")
    bucket = int(now // int(C.get("health_alert_dedupe_seconds", 1800)))
    if level in ("warn", "critical") and prev_level != level:
        title = f"【メッシュノード警告】{ID} のリソース状態: {level}"
        if notify("error" if level == "critical" else "warn", title, health_alert_text(snapshot), f"mesh-node-health:{ID}:{level}:{bucket}"):
            set_alert_state("node_health", level)
    elif level == "ok" and prev_level in ("warn", "critical"):
        title = f"【メッシュノード復旧】{ID} のリソース状態が正常化しました"
        if notify("ok", title, health_alert_text(snapshot, recovered=True), f"mesh-node-health:{ID}:ok:{bucket}"):
            set_alert_state("node_health", level)

def _note_http_ok(path):
    key = path.split("?", 1)[0]
    if HTTP_ERROR_STREAK.pop(key, None) and HTTP_ERROR_ALERTED.pop(key, None):
        log("broker http recovered:", key)
    LAST_HTTP_ERROR_LOG.pop(key, None)

def _note_http_error(path, error):
    key = path.split("?", 1)[0]
    now = time.time()
    started = HTTP_ERROR_STREAK.setdefault(key, now)
    # One blip is noise — a resolver restart trips every endpoint at once and used to page
    # once per endpoint. Only escalate to error (which is what the broker pages on) once the
    # broker has stayed unreachable for HTTP_ALERT_AFTER. Non-network errors page immediately.
    if (now - started) >= HTTP_ALERT_AFTER or not _is_transient_net_error(error):
        # Page at most once per window, with stable text so the broker's message-hash
        # dedupe collapses repeats of the same outage instead of alerting every minute.
        if now - HTTP_ERROR_ALERTED.get(key, 0) < HTTP_ALERT_AFTER:
            return
        HTTP_ERROR_ALERTED[key] = now
        LAST_HTTP_ERROR_LOG[key] = now
        log("broker http failed:", key, error, level="error")
        return
    if now - LAST_HTTP_ERROR_LOG.get(key, 0) < 60:
        return
    LAST_HTTP_ERROR_LOG[key] = now
    log("broker http failed:", key, error, f"[{int(now - started)}s]", level="warn")

def http(method, path, body=None, timeout=8, quiet=False):
    if not safe_url(BROKER):
        return {"error": "broker_url must be https"}
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"{BROKER}{path}", data=data, method=method,
        headers={"Content-Type": "application/json", "User-Agent": "wg-agent", "Authorization": f"Bearer {TOKEN}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            out = json.loads(r.read().decode())
        if not quiet:
            _note_http_ok(path)
        return out
    except Exception as e:
        if not quiet:
            _note_http_error(path, str(e))
        return {"error": str(e)}

def update_alert_config(cfg):
    if not isinstance(cfg, dict):
        return
    for key in ("enabled", "priority", "offline_alert_ms", "reachability_alerts_enabled"):
        if key in cfg:
            ALERT_CONFIG[key] = cfg[key]

def _fmt_age(ms):
    try:
        total = max(0, int(ms) // 1000)
    except Exception:
        return "不明"
    minutes, seconds = divmod(total, 60)
    if minutes >= 60:
        hours, minutes = divmod(minutes, 60)
        return f"{hours}時間{minutes}分"
    return f"{minutes}分{seconds}秒"

def _device_host(d):
    sig = d.get("signal") if isinstance(d.get("signal"), dict) else {}
    actual = sig.get("actual") if isinstance(sig.get("actual"), dict) else {}
    claimed = sig.get("claimed_by") if isinstance(sig.get("claimed_by"), dict) else {}
    return actual.get("host") or claimed.get("host") or ""

def _presence_text(dev_id, d, source, reachable=None):
    p = d.get("presence") if isinstance(d.get("presence"), dict) else {}
    lines = [
        f"対象: {dev_id}",
        f"実機名: {_device_host(d)}" if _device_host(d) else "",
        f"Mesh IP: {d.get('mesh_ip')}" if d.get("mesh_ip") else "",
        f"Endpoint: {d.get('endpoint')}" if d.get("endpoint") else "",
        f"最終ハートビート: {d.get('last_seen') or '不明'}",
        f"経過: {_fmt_age(p.get('age_ms'))}",
        f"到達性: {'到達可能' if reachable else '到達不可'}" if reachable is not None else "",
        f"検出元: {source}",
        f"確認: mesh status / mesh connect {dev_id}",
    ]
    return "\n".join(x for x in lines if x)

def notify(severity, title, text, dedupe_key):
    """Hand the alert to the hub, which knows the reader's webhook or command. Only one device wins the claim."""
    if not ALERT_CONFIG.get("enabled"):
        return False
    claim = http("POST", "/api/alert/claim", {"id": ID, "key": dedupe_key}, timeout=8, quiet=True)
    if not claim.get("claimed"):
        log("alert suppressed by mesh alert lock:", title)
        return True
    relay = http("POST", "/api/alert/relay", {"id": ID, "key": dedupe_key, "severity": severity,
                                              "title": title, "text": text}, timeout=20, quiet=True)
    if relay.get("ok"):
        log("alert delivered:", title)
        return True
    log("alert failed:", relay.get("error") or relay, level="error")
    http("POST", "/api/alert/release", {"id": ID, "key": dedupe_key}, timeout=8, quiet=True)
    return False

def alert_owner(dev_id, devices):
    online = {}
    for d in devices or []:
        if d.get("id"):
            p = d.get("presence") if isinstance(d.get("presence"), dict) else {}
            online[d.get("id")] = bool(p.get("online") or d.get("online"))
    # the hub's order first (MESH_ALERT_PRIORITY), then by name, so exactly one device speaks
    order = list(ALERT_CONFIG.get("priority") or [])
    for candidate in order + sorted(set(online) - set(order)):
        if candidate != dev_id and online.get(candidate):
            return candidate
    return ""

def i_own_alert(dev_id, devices):
    return alert_owner(dev_id, devices) == ID

def monitor_broker_presence(force=False):
    global LAST_STATUS_CHECK, LAST_STATUS_DEVICES
    now = time.time()
    if not force and now - LAST_STATUS_CHECK < 30:
        return
    LAST_STATUS_CHECK = now
    status = http("GET", "/api/status", timeout=8)
    if status.get("error"):
        return
    update_alert_config(status.get("alerting"))
    offline_ms = int(ALERT_CONFIG.get("offline_alert_ms") or 180000)
    bucket = int(time.time() // 600)
    devices = status.get("devices", [])
    LAST_STATUS_DEVICES = devices
    for d in devices:
        dev_id = d.get("id")
        if not dev_id or dev_id == ID:
            continue
        if not i_own_alert(dev_id, devices):
            continue
        p = d.get("presence") if isinstance(d.get("presence"), dict) else {}
        age = int(p.get("age_ms") or 0)
        is_offline = (p.get("state") == "offline") or (age >= offline_ms and not p.get("online"))
        state_key = f"presence:{dev_id}"
        if is_offline and ALERT_STATE.get(state_key) != "offline":
            title = f"【メッシュ障害】{dev_id} がオフラインです"
            if notify("error", title, _presence_text(dev_id, d, ID), f"mesh-presence:{dev_id}:offline:{bucket}"):
                set_alert_state(state_key, "offline")
        elif p.get("online") and ALERT_STATE.get(state_key) == "offline":
            title = f"【メッシュ復旧】{dev_id} がオンラインに戻りました"
            if notify("ok", title, _presence_text(dev_id, d, ID), f"mesh-presence:{dev_id}:online:{bucket}"):
                set_alert_state(state_key, "online")

def monitor_peer_reachability(peers):
    if not ALERT_CONFIG.get("reachability_alerts_enabled"):
        return
    bucket = int(time.time() // 600)
    for p in peers or []:
        dev_id = p.get("id")
        ip = p.get("mesh_ip")
        if not dev_id or not ip or not p.get("i_can_initiate"):
            continue
        if LAST_STATUS_DEVICES and not i_own_alert(dev_id, LAST_STATUS_DEVICES):
            continue
        if not LAST_STATUS_DEVICES:
            continue
        reachable = False
        try:
            reachable = subprocess.run(["ping", "-c", "1", "-W", "2" if LINUX else "2000", ip],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5).returncode == 0
        except Exception:
            reachable = False
        key = f"peer:{dev_id}"
        if reachable:
            PEER_FAILS[dev_id] = 0
            if ALERT_STATE.get(key) == "unreachable":
                title = f"【メッシュ復旧】{dev_id} への接続が回復しました"
                if notify("ok", title, _presence_text(dev_id, {"id": dev_id, "mesh_ip": ip}, ID, True),
                                f"mesh-reachability:{dev_id}:online:{bucket}"):
                    set_alert_state(key, "reachable")
            continue
        PEER_FAILS[dev_id] = PEER_FAILS.get(dev_id, 0) + 1
        if PEER_FAILS[dev_id] >= 3 and ALERT_STATE.get(key) != "unreachable":
            title = f"【メッシュ警告】{dev_id} への接続が不安定です"
            if notify("warn", title, _presence_text(dev_id, {"id": dev_id, "mesh_ip": ip}, ID, False),
                            f"mesh-reachability:{dev_id}:unreachable:{bucket}"):
                set_alert_state(key, "unreachable")

def flush_logs(force=False):
    global LAST_LOG_FLUSH
    now = time.time()
    if not safe_url(BROKER) or not LOG_BUFFER or (not force and now - LAST_LOG_FLUSH < LOG_FLUSH_INTERVAL):
        return
    batch = LOG_BUFFER[:100]
    data = json.dumps({"id": ID, "lines": batch}).encode()
    req = urllib.request.Request(f"{BROKER}/api/logs", data=data, method="POST",
        headers={"Content-Type": "application/json", "User-Agent": "wg-agent-logs", "Authorization": f"Bearer {TOKEN}"})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            json.loads(r.read().decode() or "{}")
        del LOG_BUFFER[:len(batch)]
        LAST_LOG_FLUSH = now
    except Exception:
        LAST_LOG_FLUSH = now

def report(kind, data):
    body = {"id": ID, "kind": kind, "data": data}
    http("POST", "/api/report", body, quiet=True)

WG_SHOW_TIMEOUT = 20
WG_SET_TIMEOUT = 30

def wg_iface_state():
    """-> ('ok', name) | ('wrong', name) | ('none', None) | ('unknown', None).
    A slow or failing `wg show` is 'unknown', never 'wrong port': on an overloaded machine it can take longer than
    any small limit, and reading that as 'wrong port' would tear down a working tunnel and cut every connection in it."""
    try:
        names = subprocess.check_output(["wg", "show", "interfaces"], text=True, env=WGENV, timeout=WG_SHOW_TIMEOUT).split()
    except Exception:
        return "unknown", None
    if not names:
        return "none", None
    for i in names:
        try:
            port = subprocess.check_output(["wg", "show", i, "listen-port"], text=True, env=WGENV, timeout=WG_SHOW_TIMEOUT).strip()
        except Exception:
            return "unknown", None
        if port == str(PORT):
            return "ok", i
    return "wrong", names[0]

def wg_iface():
    state, name = wg_iface_state()
    return name if state == "ok" else None

def wg_iface_any():
    try:
        names = subprocess.check_output(["wg", "show", "interfaces"], text=True, env=WGENV, timeout=WG_SHOW_TIMEOUT).split()
        return names[0] if names else None
    except Exception:
        return None

def ensure_up():
    state, other = wg_iface_state()
    if state == "ok":
        return
    if state == "unknown":
        # could not read the interface (slow/hung `wg`): do nothing this cycle; tearing down here kills a working tunnel
        log("wg show did not answer; interface left as it is this cycle", level="warn")
        return
    # An interface running on a DIFFERENT port reads as not-ok; wg-quick up would fail with "already exists as utunN"
    # and spin every cycle. Fix the port in place instead.
    if state == "wrong":
        log("interface up on wrong port -> setting listen-port", PORT)
        try:
            subprocess.run(["wg", "set", other, "listen-port", str(PORT)], env=WGENV,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=WG_SET_TIMEOUT)
        except subprocess.TimeoutExpired:
            log("wg set listen-port timed out; interface left as it is this cycle", level="warn")
            return
        state2, _ = wg_iface_state()
        if state2 == "ok":
            return
        if state2 != "wrong":
            log("interface state unknown after setting the port; left as it is this cycle", level="warn")
            return
        log("could not set listen-port; tearing the interface down", level="warn")
        subprocess.run(["wg-quick", "down", WG_CONF], env=WGENV,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    log("interface down -> wg-quick up")
    subprocess.run(["wg-quick", "up", WG_CONF], env=WGENV, timeout=60)

def load_pins():
    try: return json.load(open(PINS_PATH))
    except Exception: return {}
def save_pins(p):
    try: atomic_write(PINS_PATH, json.dumps(p))      # replaces the file: never writes through a link as root
    except Exception: pass

def config_path():
    return os.environ.get("WG_AGENT_CONF", os.path.expanduser("~/.wg-mesh/agent.json"))

def atomic_write(path, text, mode=0o600):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        st = os.stat(path)
        owner = (st.st_uid, st.st_gid)
    except Exception:
        try:
            st = os.stat(os.path.dirname(path))
            owner = (st.st_uid, st.st_gid)
        except Exception:
            owner = None
    fd, tmp = tempfile.mkstemp(prefix=f".{os.path.basename(path)}.", dir=os.path.dirname(path))
    with os.fdopen(fd, "w") as f:
        f.write(text)
    if owner:
        try:
            os.chown(tmp, owner[0], owner[1])
        except Exception:
            pass
    os.chmod(tmp, mode)
    os.replace(tmp, path)

def update_agent_json_patch(patch):
    path = config_path()
    data = json.load(open(path))
    data.update(patch)
    atomic_write(path, json.dumps(data, indent=2) + "\n", 0o600)

def update_agent_json_port(port):
    update_agent_json_patch({"wg_port": port})

def update_wg_conf_port(port):
    try:
        text = open(WG_CONF).read()
    except Exception:
        text = ""
    if re.search(r"(?m)^ListenPort\s*=", text):
        text = re.sub(r"(?m)^ListenPort\s*=.*$", f"ListenPort = {port}", text)
    else:
        text = text.rstrip() + f"\nListenPort = {port}\n"
    atomic_write(WG_CONF, text, 0o600)

def enable_ssh(pubkey=""):
    if LINUX:
        return
    diagnostics = []
    home = node_home()
    try:
        user = pwd.getpwuid(os.stat(home).st_uid).pw_name
    except Exception:
        user = os.path.basename(home)
    ssh_dir = os.path.join(home, ".ssh")
    auth = os.path.join(ssh_dir, "authorized_keys")
    if (pubkey and not _SSH_KEY_RE.match(pubkey)) or os.path.islink(ssh_dir) or os.path.islink(auth):
        log("ssh repair refused: not one plain public key, or ~/.ssh is a link", level="warn")
        return
    os.makedirs(ssh_dir, exist_ok=True)
    os.chmod(ssh_dir, 0o700)
    if pubkey:
        try:
            existing = open(auth).read().splitlines()
        except Exception:
            existing = []
        if pubkey not in existing:
            with open(auth, "a") as f:
                f.write(pubkey + "\n")
        os.chmod(auth, 0o600)
    try:
        pw = pwd.getpwnam(user)
        os.chown(ssh_dir, pw.pw_uid, pw.pw_gid)
        if os.path.exists(auth):
            os.chown(auth, pw.pw_uid, pw.pw_gid)
    except Exception:
        pass
    for cmd in (
        ["dseditgroup", "-o", "edit", "-a", user, "-t", "user", "com.apple.access_ssh"],
        ["systemsetup", "-setremotelogin", "on"],
        ["launchctl", "enable", "system/com.openssh.sshd"],
        ["launchctl", "load", "-w", "/System/Library/LaunchDaemons/ssh.plist"],
        ["launchctl", "kickstart", "-k", "system/com.openssh.sshd"],
    ):
        done = subprocess.run(cmd, env=WGENV, capture_output=True, text=True, timeout=12)
        diagnostics.append({
            "cmd": cmd,
            "rc": done.returncode,
            "out": (done.stdout or "").strip()[:500],
            "err": (done.stderr or "").strip()[:500],
        })
        if done.returncode != 0:
            msg = (done.stderr or done.stdout or "").strip().replace("\n", " ")
            log("ssh enable command failed:", " ".join(cmd), msg[:240])
    for cmd in (
        ["systemsetup", "-getremotelogin"],
        ["launchctl", "print", "system/com.openssh.sshd"],
        ["lsof", "-nP", "-iTCP:22", "-sTCP:LISTEN"],
    ):
        try:
            done = subprocess.run(cmd, env=WGENV, capture_output=True, text=True, timeout=8)
            diagnostics.append({
                "cmd": cmd,
                "rc": done.returncode,
                "out": (done.stdout or "").strip()[:1500],
                "err": (done.stderr or "").strip()[:800],
            })
        except Exception as e:
            diagnostics.append({"cmd": cmd, "error": str(e)})
    report("ssh_repair", {
        "user": user,
        "home": home,
        "auth_exists": os.path.exists(auth),
        "auth_size": os.path.getsize(auth) if os.path.exists(auth) else 0,
        "diagnostics": diagnostics,
    })

def handle_repair_signal(signal):
    global LAST_REPAIR_TS, LAST_UPNP_ASSERT
    ts = signal.get("ts")
    if ts and ts == LAST_REPAIR_TS:
        return
    LAST_REPAIR_TS = ts
    changed_port = False
    config_patch = {}
    if signal.get("ssh_pubkey"):
        # Only the key this machine accepted when it joined. A new one needs the owner's switch.
        key = str(signal.get("ssh_pubkey", "")).strip()
        if key == C.get("ssh_pubkey") or allowed("allow_remote_admin"):
            enable_ssh(key)
            log("repair: ssh access ensured")
        else:
            log("repair: a new ssh key was refused; to accept it, on this machine: mesh allow remote-admin on", level="warn")
    if "ensure_upnp" in signal:
        ensure = bool(signal.get("ensure_upnp"))
        if bool(C.get("ensure_upnp")) != ensure:
            C["ensure_upnp"] = ensure
            config_patch["ensure_upnp"] = ensure
            LAST_UPNP_ASSERT = 0
            log("repair: ensure_upnp", ensure)
    if signal.get("upnp_interval"):
        try:
            interval = int(signal.get("upnp_interval"))
        except Exception:
            interval = 0
        if 300 <= interval <= 86400 and int(C.get("upnp_interval", 3600)) != interval:
            C["upnp_interval"] = interval
            config_patch["upnp_interval"] = interval
            log("repair: upnp_interval", interval)
    if signal.get("wg_port"):
        port = int(signal.get("wg_port"))
        if port < 1024 or port > 65535:
            log("repair: invalid wg_port", port)
        elif port != PORT:
            log("repair: changing wg_port", PORT, "->", port)
            subprocess.run(["wg-quick", "down", WG_CONF], env=WGENV,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
            update_wg_conf_port(port)
            update_agent_json_port(port)
            changed_port = True
    if config_patch:
        update_agent_json_patch(config_patch)
    if changed_port or signal.get("restart"):
        log("repair: restarting agent")
        os.execv(sys.executable or "/usr/bin/python3", [sys.executable or "/usr/bin/python3", __file__])

def valid_user(name):
    return bool(re.match(r"^[a-zA-Z_][a-zA-Z0-9._-]{1,31}$", str(name or "")))

def mac_user_exists(user):
    try:
        pwd.getpwnam(user)
        return True
    except KeyError:
        return False

def mac_user_home(user):
    try:
        return pwd.getpwnam(user).pw_dir
    except KeyError:
        return f"/Users/{user}"

def staff_gid():
    try:
        return grp.getgrnam("staff").gr_gid
    except Exception:
        return 20

def chown_tree(path, uid, gid):
    try:
        os.chown(path, uid, gid)
    except Exception:
        pass
    if os.path.isdir(path):
        for root, dirs, files in os.walk(path):
            for name in dirs + files:
                try:
                    os.chown(os.path.join(root, name), uid, gid)
                except Exception:
                    pass

def ensure_operator_home_layout(home, uid, gid):
    safe_dirs = (
        home,
        os.path.join(home, "bin"),
        os.path.join(home, ".ssh"),
    )
    for path in safe_dirs:
        os.makedirs(path, exist_ok=True)
        os.chown(path, uid, gid)
        os.chmod(path, 0o700 if path.endswith(".ssh") else 0o755)

def next_macos_uid():
    try:
        out = subprocess.check_output(["dscl", ".", "-list", "/Users", "UniqueID"], text=True, env=WGENV, timeout=8)
        used = []
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 2:
                try:
                    uid = int(parts[-1])
                    if 501 <= uid < 900:
                        used.append(uid)
                except Exception:
                    pass
        return (max(used) + 1) if used else 502
    except Exception:
        return 502

def ensure_operator_profile(user, ssh_pubkey="", sudo_nopasswd=False):
    if LINUX:
        raise RuntimeError("deploy_user is currently macOS-only")
    if not valid_user(user):
        raise RuntimeError("valid operator user required")
    if ssh_pubkey and not _SSH_KEY_RE.match(ssh_pubkey):
        raise RuntimeError("ssh_pubkey must be one plain public key")

    if not mac_user_exists(user):
        temp_pass = hashlib.sha256(os.urandom(32)).hexdigest()
        subprocess.run([
            "sysadminctl", "-addUser", user, "-fullName", user, "-UID", str(next_macos_uid()),
            "-shell", "/bin/zsh", "-password", temp_pass, "-home", f"/Users/{user}", "-admin",
        ], env=WGENV, check=True, stdout=subprocess.DEVNULL, timeout=60)

    subprocess.run(["dseditgroup", "-o", "edit", "-a", user, "-t", "user", "admin"],
                   env=WGENV, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=12)
    subprocess.run(["createhomedir", "-c", "-u", user],
                   env=WGENV, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)

    pw = pwd.getpwnam(user)
    home = pw.pw_dir or f"/Users/{user}"
    gid = staff_gid()
    ensure_operator_home_layout(home, pw.pw_uid, gid)

    if ssh_pubkey:
        auth = os.path.join(home, ".ssh", "authorized_keys")
        try:
            lines = open(auth).read().splitlines()
        except Exception:
            lines = []
        if ssh_pubkey not in lines:
            with open(auth, "a") as f:
                f.write(ssh_pubkey + "\n")
        os.chown(auth, pw.pw_uid, gid)
        os.chmod(auth, 0o600)

    if sudo_nopasswd:
        sudoers = f"/etc/sudoers.d/one-chat-mesh-{user}"
        atomic_write(sudoers, f"{user} ALL=(ALL) NOPASSWD: ALL\n", 0o440)
        os.chown(sudoers, 0, 0)
        subprocess.run(["visudo", "-cf", sudoers], env=WGENV, check=True, stdout=subprocess.DEVNULL, timeout=8)

    target_wgdir = os.path.join(home, ".wg-mesh")
    os.makedirs(target_wgdir, exist_ok=True)
    source_wgdir = config_dir()
    for name in ("agent.json", "wgmm.conf", "priv.key", "pub.key", "wg-agent.py", "install.sh", "claim.env", "claim-response.json"):
        src = os.path.join(source_wgdir, name)
        dst = os.path.join(target_wgdir, name)
        if os.path.exists(src) and os.path.abspath(src) != os.path.abspath(dst):
            shutil.copy2(src, dst)
    target_agent_json = os.path.join(target_wgdir, "agent.json")
    target_wg_conf = os.path.join(target_wgdir, "wgmm.conf")
    if os.path.exists(target_agent_json):
        try:
            data = json.load(open(target_agent_json))
            data["wg_conf"] = target_wg_conf
            data["operator_user"] = user
            data.setdefault("update_interval", 300)
            atomic_write(target_agent_json, json.dumps(data, indent=2) + "\n", 0o600)
        except Exception as e:
            log("deploy_user: failed to rewrite operator agent.json:", e, level="error")
    chown_tree(target_wgdir, pw.pw_uid, gid)
    os.chmod(target_wgdir, 0o700)
    for name in ("priv.key", "wgmm.conf", "agent.json"):
        path = os.path.join(target_wgdir, name)
        if os.path.exists(path):
            os.chmod(path, 0o600)
    agent_path = os.path.join(target_wgdir, "wg-agent.py")
    if os.path.exists(agent_path):
        os.chmod(agent_path, 0o700)
    install_path = os.path.join(target_wgdir, "install.sh")
    if os.path.exists(install_path):
        os.chmod(install_path, 0o755)

    for name in ("mesh",):
        data = fetch_bytes(f"{BROKER}/bootstrap/{name}")
        target = os.path.join(home, "bin", name)
        fd, tmp = tempfile.mkstemp(prefix=f".{name}.", dir=os.path.dirname(target))
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chown(tmp, pw.pw_uid, gid)
        os.chmod(tmp, 0o755)
        os.replace(tmp, target)

    subprocess.run(["systemsetup", "-setremotelogin", "on"], env=WGENV,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=12)
    return profile_for_user(user)

def profile_for_user(user):
    host = socket.gethostname()
    exists = mac_user_exists(user)
    home = mac_user_home(user) if exists else ""
    groups = []
    if exists:
        try:
            groups = subprocess.check_output(["id", "-Gn", user], text=True, env=WGENV, timeout=8).split()
        except Exception:
            groups = []
    sudoers = f"/etc/sudoers.d/one-chat-mesh-{user}"
    return {
        "host": host,
        "current_user": user if exists else "",
        "user": user,
        "exists": exists,
        "admin": "admin" in groups,
        "sudo_nopasswd": os.path.exists(sudoers),
        "home": home,
    }

def reinstall_agent_for_user(user):
    if LINUX or not valid_user(user):
        return False
    try:
        pw = pwd.getpwnam(user)
    except KeyError:
        return False
    install_path = os.path.join(pw.pw_dir or f"/Users/{user}", ".wg-mesh", "install.sh")
    if not os.path.exists(install_path):
        return False
    env = {**WGENV, "WG_INSTALL_USER": user}
    subprocess.Popen(["bash", install_path], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return True

def handle_deploy_user_signal(signal):
    spec = signal.get("deploy_user") if isinstance(signal.get("deploy_user"), dict) else {}
    user = str(spec.get("user") or "").strip()
    request_id = str(spec.get("request_id") or signal.get("ts") or int(time.time()))
    try:
        profile = ensure_operator_profile(
            user,
            str(spec.get("ssh_pubkey") or "").strip(),
            spec.get("sudo_nopasswd") is True,
        )
        log("deploy_user: profile ready", user)
        report("deploy_user", {"ok": True, "request_id": request_id, "profile": profile})
        if spec.get("install_agent") is not False and reinstall_agent_for_user(user):
            log("deploy_user: reinstalling agent for", user)
    except Exception as e:
        log("deploy_user failed:", e, level="error")
        report("deploy_user", {"ok": False, "request_id": request_id, "error": str(e), "user": user})

def handle_update_signal(signal):
    spec = signal.get("update") if isinstance(signal.get("update"), dict) else {}
    request_id = str(spec.get("request_id") or signal.get("ts") or int(time.time()))
    result = maybe_update(force=True, restart_self=False)
    if result.get("skipped") != "off":
        result["synced_bins"] = sync_existing_user_bins()
    result["request_id"] = request_id
    log("forced update:", result)
    report("update", result)
    if result.get("changed_self") or spec.get("restart"):
        log("restarting after forced update")
        os.execv(sys.executable or "/usr/bin/python3", [sys.executable or "/usr/bin/python3", __file__])

def _project_name(value):
    value = re.sub(r"[^A-Za-z0-9._-]+", "-", str(value or "")).strip("-")
    return value[:80] or "mesh-project"

def _operator_user():
    user = C.get("operator_user") or ""
    if user:
        return str(user)
    home = node_home()
    if home.startswith("/Users/"):
        return os.path.basename(home)
    return os.environ.get("SUDO_USER") or os.environ.get("USER") or "root"

def _project_base_dir():
    base = C.get("project_base_dir") or os.path.join(node_home(), "mesh-projects")
    os.makedirs(base, exist_ok=True)
    return base

def _project_manifest_dir():
    d = os.path.join(config_dir(), "projects")
    os.makedirs(d, exist_ok=True)
    return d

def _run_project_command(command, cwd, user, timeout=600, extra_env=None, input_text=None, output_limit=4000):
    if user != "root" and not valid_user(user):
        raise RuntimeError(f"bad user name: {user!r}")      # it used to fall through and run as root
    if isinstance(command, list):
        argv = [str(x) for x in command]
        shell = False
    else:
        argv = str(command)
        shell = True
    sdk_dir = os.path.join(config_dir(), "python")
    pythonpath = sdk_dir + (os.pathsep + WGENV.get("PYTHONPATH", "") if WGENV.get("PYTHONPATH") else "")
    env = {
        **WGENV,
        "HOME": pwd.getpwnam(user).pw_dir if user != "root" and valid_user(user) else os.path.expanduser("~"),
        "MESH_PROJECT_SDK_DIR": sdk_dir,
        "PYTHONPATH": pythonpath,
    }
    if extra_env:
        env.update({str(k): str(v) for k, v in extra_env.items()})
    if user != "root" and valid_user(user) and os.geteuid() == 0:
        if shell:
            run_cmd = ["sudo", "-H", "-u", user, "bash", "-lc", argv]
            shell = False
        else:
            run_cmd = ["sudo", "-H", "-u", user, *argv]
    else:
        run_cmd = argv
    done = subprocess.run(run_cmd, cwd=cwd, env=env, shell=shell, input=input_text, capture_output=True, text=True, timeout=timeout)
    limit = max(1000, int(output_limit or 4000))
    return {
        "cmd": command,
        "rc": done.returncode,
        "out": (done.stdout or "").strip()[-limit:],
        "err": (done.stderr or "").strip()[-limit:],
    }

def _user_home(user):
    if user != "root" and valid_user(user):
        try:
            return pwd.getpwnam(user).pw_dir
        except Exception:
            pass
    return node_home()

def _expand_project_path(value, user):
    value = str(value or "")
    if value == "~":
        return _user_home(user)
    if value.startswith("~/"):
        return os.path.join(_user_home(user), value[2:])
    return os.path.expanduser(value)

def _chown_to_user(path, user):
    if user == "root" or not valid_user(user):
        return
    try:
        pw = pwd.getpwnam(user)
        if os.path.exists(path):
            os.chown(path, pw.pw_uid, pw.pw_gid)
    except Exception:
        pass

def _project_path_for_node(deploy, code, name, user):
    node_paths = deploy.get("paths_by_node") if isinstance(deploy.get("paths_by_node"), dict) else {}
    if not node_paths:
        node_paths = deploy.get("node_paths") if isinstance(deploy.get("node_paths"), dict) else {}
    path_value = str(node_paths.get(ID) or deploy.get("path") or code.get("path") or os.path.join(_project_base_dir(), name))
    path_value = _expand_project_path(path_value, user)
    if not os.path.isabs(path_value):
        path_value = os.path.join(_project_base_dir(), path_value)
    return path_value


def handle_project_deploy_signal(signal):
    spec = signal.get("project_deploy") if isinstance(signal.get("project_deploy"), dict) else {}
    request_id = str(spec.get("request_id") or signal.get("ts") or int(time.time()))
    manifest = spec.get("manifest") if isinstance(spec.get("manifest"), dict) else {}
    name = _project_name(spec.get("project") or manifest.get("name"))
    deploy = manifest.get("deploy") if isinstance(manifest.get("deploy"), dict) else {}
    code = manifest.get("code") if isinstance(manifest.get("code"), dict) else {}
    user = str(deploy.get("user") or C.get("operator_user") or _operator_user())
    path_value = _project_path_for_node(deploy, code, name, user)
    try:
        parent_dir = os.path.dirname(path_value)
        os.makedirs(parent_dir, exist_ok=True)
        _chown_to_user(parent_dir, user)
        repo = str(code.get("repo") or "").strip()
        ref = str(code.get("ref") or "").strip()
        commands = []
        if repo:
            if not os.path.exists(os.path.join(path_value, ".git")):
                os.makedirs(path_value, exist_ok=True)
                parent = os.path.dirname(path_value)
                if os.path.basename(path_value) and not os.listdir(path_value):
                    os.rmdir(path_value)
                clone_result = _run_project_command(["git", "clone", "--", repo, path_value], parent, user, timeout=900)
                commands.append(clone_result)
                if clone_result.get("rc"):
                    raise RuntimeError(f"code clone failed: {clone_result.get('err') or clone_result.get('out')}")
            commands.append(_run_project_command(["git", "-C", path_value, "fetch", "--all", "--prune"], path_value, user, timeout=900))
            if ref:
                commands.append(_run_project_command(["git", "-C", path_value, "checkout", ref], path_value, user, timeout=300))
                commands.append(_run_project_command(["git", "-C", path_value, "pull", "--ff-only"], path_value, user, timeout=900))
        if any(c.get("rc") for c in commands):
            failed = next(c for c in commands if c.get("rc"))
            raise RuntimeError(f"code sync failed: {failed.get('cmd')} rc={failed.get('rc')} {failed.get('err') or failed.get('out')}")
        manifest_path = os.path.join(_project_manifest_dir(), f"{name}.json")
        atomic_write(manifest_path, json.dumps(manifest, indent=2, sort_keys=True) + "\n", 0o600)
        setup_results = []
        if spec.get("execute"):
            for cmd in deploy.get("setup_commands") or []:
                result = _run_project_command(cmd, path_value, user, timeout=int(deploy.get("setup_timeout_seconds") or 900))
                setup_results.append(result)
                if result.get("rc"):
                    raise RuntimeError(f"setup command failed: {result.get('cmd')} rc={result.get('rc')} {result.get('err') or result.get('out')}")
        revision = ""
        if os.path.exists(os.path.join(path_value, ".git")):
            rev_result = _run_project_command(["git", "-C", path_value, "rev-parse", "HEAD"], path_value, user, timeout=30)
            if rev_result.get("rc") == 0:
                revision = (rev_result.get("out") or "").strip()
        report("project_deploy", {
            "ok": True,
            "request_id": request_id,
            "project": name,
            "path": path_value,
            "manifest_path": manifest_path,
            "revision": revision,
            "execute": bool(spec.get("execute")),
            "commands": commands + setup_results,
        })
        http("POST", "/api/project/report", {
            "id": ID,
            "project": name,
            "state": {"health": "deployed", "path": path_value, "revision": revision, "running": False},
        }, quiet=True)
        log("project deploy complete", name, path_value, revision)
    except Exception as e:
        log("project deploy failed:", name, e, level="error")
        report("project_deploy", {"ok": False, "request_id": request_id, "project": name, "error": str(e)})

def _project_deploy_context(manifest):
    deploy = manifest.get("deploy") if isinstance(manifest.get("deploy"), dict) else {}
    code = manifest.get("code") if isinstance(manifest.get("code"), dict) else {}
    user = str(deploy.get("user") or C.get("operator_user") or _operator_user())
    return user, _project_path_for_node(deploy, code, _project_name(manifest.get("name")), user)

def _sync_checkpoint(manifest, checkpoint):
    sync = manifest.get("sync") if isinstance(manifest.get("sync"), dict) else {}
    for item in sync.get("checkpoints") or []:
        if isinstance(item, dict) and str(item.get("name") or "") == str(checkpoint):
            return item
    return {}

def _packet_list_from_query_stdout(text):
    raw = text or "{}"
    data = None
    errors = []
    for candidate in [raw] + [line for line in raw.splitlines() if line.strip().startswith(("{", "["))]:
        try:
            data = json.loads(candidate)
            break
        except Exception as e:
            errors.append(str(e))
    if data is None:
        raise RuntimeError("sync query did not emit parseable JSON: " + (errors[-1] if errors else "empty stdout"))
    if isinstance(data, list):
        return data
    if isinstance(data.get("packets"), list):
        return data["packets"]
    if isinstance(data.get("packet"), dict):
        return [data["packet"]]
    return []

def handle_project_sync_signal(signal):
    spec = signal.get("project_sync") if isinstance(signal.get("project_sync"), dict) else {}
    request_id = str(spec.get("request_id") or signal.get("ts") or int(time.time()))
    manifest = spec.get("manifest") if isinstance(spec.get("manifest"), dict) else {}
    project = _project_name(spec.get("project") or manifest.get("name"))
    checkpoint_name = str(spec.get("checkpoint") or "")
    phase = str(spec.get("phase") or "query")
    checkpoint = _sync_checkpoint(manifest, checkpoint_name)
    try:
        if not checkpoint:
            raise RuntimeError(f"sync checkpoint not registered in manifest: {checkpoint_name}")
        user, cwd = _project_deploy_context(manifest)
        if phase == "query":
            command = checkpoint.get("query_command")
            if not command:
                raise RuntimeError(f"sync checkpoint has no query_command: {checkpoint_name}")
            result = _run_project_command(
                command,
                cwd,
                user,
                timeout=int(checkpoint.get("query_timeout_seconds") or 600),
                extra_env={"MESH_PROJECT": project, "MESH_SYNC_CHECKPOINT": checkpoint_name, "MESH_NODE_ID": ID},
                output_limit=int(checkpoint.get("query_output_limit_bytes") or 20000000),
            )
            if result.get("rc"):
                raise RuntimeError(f"query failed rc={result.get('rc')}: {result.get('err') or result.get('out')}")
            packets = _packet_list_from_query_stdout(result.get("out") or "")
            stored = http("POST", "/api/project/sync/packets", {
                "id": ID,
                "project": project,
                "checkpoint": checkpoint_name,
                "packets": packets,
            }, quiet=True)
            if stored.get("error"):
                raise RuntimeError(f"broker packet store failed: {stored.get('error')}")
            report("project_sync", {
                "ok": True,
                "request_id": request_id,
                "project": project,
                "checkpoint": checkpoint_name,
                "phase": phase,
                "packets": len(packets),
                "stored": stored.get("stored") or [],
            })
            log("project sync query complete", project, checkpoint_name, len(packets))
            return
        if phase == "apply":
            command = checkpoint.get("apply_command")
            if not command:
                raise RuntimeError(f"sync checkpoint has no apply_command: {checkpoint_name}")
            packets = spec.get("packets") if isinstance(spec.get("packets"), list) else []
            results_count = 0
            failed_results = []
            for item in packets:
                packet_id = str(item.get("packet_id") or item.get("id") or "")
                packet = item.get("packet") if isinstance(item.get("packet"), dict) else item
                packet_json = json.dumps(packet, separators=(",", ":"), sort_keys=True)
                fd, packet_file = tempfile.mkstemp(prefix=f"{project}-{checkpoint_name}-", suffix=".json")
                try:
                    with os.fdopen(fd, "w") as f:
                        f.write(packet_json)
                        f.write("\n")
                    result = _run_project_command(
                        command,
                        cwd,
                        user,
                        timeout=int(checkpoint.get("apply_timeout_seconds") or 600),
                        extra_env={
                            "MESH_PROJECT": project,
                            "MESH_SYNC_CHECKPOINT": checkpoint_name,
                            "MESH_SYNC_PACKET_ID": packet_id,
                            "MESH_SYNC_PACKET_FILE": packet_file,
                            "MESH_NODE_ID": ID,
                        },
                        input_text=packet_json + "\n",
                    )
                finally:
                    try:
                        os.unlink(packet_file)
                    except Exception:
                        pass
                status = "applied" if result.get("rc") == 0 else "failed"
                message = result.get("out") if status == "applied" else (result.get("err") or result.get("out") or "")
                http("POST", "/api/project/sync/delivery", {
                    "id": ID,
                    "project": project,
                    "checkpoint": checkpoint_name,
                    "packet_id": packet_id,
                    "status": status,
                    "message": message,
                }, quiet=True)
                results_count += 1
                if status == "failed":
                    failed_results.append({"packet_id": packet_id, "status": status, "rc": result.get("rc"), "message": message[-500:]})
                if status == "failed":
                    raise RuntimeError(f"apply failed packet={packet_id}: {message}")
            data = {
                "ok": True,
                "request_id": request_id,
                "project": project,
                "checkpoint": checkpoint_name,
                "phase": phase,
                "results_count": results_count,
            }
            if failed_results:
                data["failed_results"] = failed_results[:5]
            report("project_sync", data)
            log("project sync apply complete", project, checkpoint_name, results_count)
            return
        raise RuntimeError(f"unknown sync phase: {phase}")
    except Exception as e:
        log("project sync failed:", project, checkpoint_name, phase, e, level="error")
        report("project_sync", {
            "ok": False,
            "request_id": request_id,
            "project": project,
            "checkpoint": checkpoint_name,
            "phase": phase,
            "error": str(e),
        })

def ensure_route(mesh_ip, iface):
    """Give the peer a host route.

    wg-quick installs routes for the peers in the static config file; a peer this agent adds at
    runtime with `wg set` gets none, so the kernel has nowhere to send its traffic and the link
    looks dead even though the handshake succeeded. That is invisible with two devices — the
    second one is in the config — and bites the moment a third joins.
    """
    if LINUX:
        check = subprocess.run(["ip", "route", "show", f"{mesh_ip}/32"], capture_output=True, text=True, env=WGENV, timeout=5)
        if iface in check.stdout:
            return
        subprocess.run(["ip", "route", "replace", f"{mesh_ip}/32", "dev", iface], env=WGENV,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
    else:
        check = subprocess.run(["route", "-n", "get", mesh_ip], capture_output=True, text=True, env=WGENV, timeout=5)
        if f"interface: {iface}" in check.stdout:
            return
        subprocess.run(["route", "-q", "-n", "add", "-inet", f"{mesh_ip}/32", "-interface", iface],
                       env=WGENV, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)


def _mesh_ipv6():
    v = C.get("mesh_ipv6")
    return v if isinstance(v, dict) else {}

def mesh_ipv6_peer(dev_id):
    """Optional node-local IPv6 mesh address for a peer (agent.json "mesh_ipv6": {"self": .., "peers": {id: ..}}).

    Some company VPNs own IPv4 on a PC and delete every IPv4 route that is not their own, but leave
    IPv6 routes alone, so the same WireGuard link also carries a ULA address pair (fd99::/64).
    """
    a = (_mesh_ipv6().get("peers") or {}).get(dev_id)
    try:
        return str(ipaddress.IPv6Address(a)) if a else None
    except ValueError:
        log("mesh_ipv6: bad address for", dev_id, level="warn"); return None

def ensure_ipv6_self(iface):
    a = _mesh_ipv6().get("self")
    if not a:
        return
    try:
        a = str(ipaddress.IPv6Address(a))
    except ValueError:
        log("mesh_ipv6: bad self address", level="warn"); return
    if LINUX:
        cur = subprocess.run(["ip", "-6", "addr", "show", "dev", iface], capture_output=True, text=True, env=WGENV, timeout=5).stdout
        if f"inet6 {a}/" not in cur:
            subprocess.run(["ip", "-6", "addr", "add", f"{a}/128", "dev", iface], env=WGENV,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
    else:
        cur = subprocess.run(["ifconfig", iface], capture_output=True, text=True, env=WGENV, timeout=5).stdout
        if f"inet6 {a} " not in cur:
            subprocess.run(["ifconfig", iface, "inet6", a, "prefixlen", "128", "alias"], env=WGENV,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)

def ensure_route6(addr, iface):
    if LINUX:
        check = subprocess.run(["ip", "-6", "route", "show", f"{addr}/128"], capture_output=True, text=True, env=WGENV, timeout=5)
        if iface in check.stdout:
            return
        subprocess.run(["ip", "-6", "route", "replace", f"{addr}/128", "dev", iface], env=WGENV,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
    else:
        check = subprocess.run(["route", "-n", "get", "-inet6", addr], capture_output=True, text=True, env=WGENV, timeout=5)
        if f"interface: {iface}" in check.stdout:
            return
        subprocess.run(["route", "-q", "-n", "add", "-inet6", f"{addr}/128", "-interface", iface],
                       env=WGENV, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)


def valid_peer(p):
    return (_KEY_RE.match(p.get("pubkey", "")) and _IP_RE.match(p.get("mesh_ip", "")) and in_mesh(p["mesh_ip"])
            and (not p.get("endpoint") or _EP_RE.match(p["endpoint"])))

def live_endpoints(iface):
    """{pubkey: endpoint} for peers whose handshake is fresh.

    WireGuard roams a peer's endpoint to wherever its authenticated packets arrive from. When a
    NAT in the path rewrites the port, the roamed address is the one that works and the broker's
    registered address is not. Writing the broker's address back every cycle broke the link for
    ~10 s out of every 30, so a peer that
    is handshaking keeps its roamed endpoint and only a stale one is reset from the broker.
    """
    out = {}
    try:
        dump = subprocess.check_output(["wg", "show", iface, "dump"], text=True, env=WGENV, timeout=5)
    except Exception:
        return out
    now = int(time.time())
    for line in dump.splitlines()[1:]:
        f = line.split("\t")
        if len(f) < 5 or not f[2] or f[2] == "(none)":
            continue
        try:
            hs = int(f[4] or 0)
        except ValueError:
            continue
        if hs and now - hs < STALE:
            out[f[0]] = f[2]
    return out

def reconcile_peers(peers, iface):
    pins = load_pins(); changed = False
    allowed_keys = set()
    live = live_endpoints(iface)
    for p in peers:
        if not valid_peer(p):
            log("skip malformed peer:", p.get("id")); continue
        pk = p["pubkey"]
        # TOFU: refuse a key change for a known device
        if p["id"] in pins and pins[p["id"]] != pk:
            log("SECURITY: broker returned a NEW key for", p["id"], "-> refusing"); continue
        if p["id"] not in pins:
            pins[p["id"]] = pk; changed = True
        allowed_keys.add(pk)
        v6 = mesh_ipv6_peer(p["id"])
        allowed = f"{p['mesh_ip']}/32" + (f",{v6}/128" if v6 else "")
        args = ["wg", "set", iface, "peer", pk, "allowed-ips", allowed, "persistent-keepalive", "25"]
        if p.get("endpoint") and pk not in live: args += ["endpoint", p["endpoint"]]
        subprocess.run(args, env=WGENV, timeout=8)
        ensure_route(p["mesh_ip"], iface)
        if v6: ensure_route6(v6, iface)
    ensure_ipv6_self(iface)
    if changed: save_pins(pins)
    # remove WG peers no longer linked
    try:
        cur = subprocess.check_output(["wg", "show", iface, "peers"], text=True, env=WGENV, timeout=5).split()
        for pk in cur:
            if pk not in allowed_keys:
                log("removing unlinked peer", pk[:12]); subprocess.run(["wg", "set", iface, "peer", pk, "remove"], env=WGENV, timeout=8)
    except Exception: pass

def apply_firewall_linux(block_in, block_out):
    """Same one-way ACL as the pf rules below, expressed in nftables.

    Stateful first: replies to flows we opened still come back, so "peer cannot initiate" means
    exactly that rather than "peer cannot answer". The table is ours alone and replaced whole on
    every cycle, so a removed link stops being enforced the moment the broker says so.
    """
    lines = ["table inet onechatmesh", "delete table inet onechatmesh", "table inet onechatmesh {",
             "  chain input { type filter hook input priority 0; policy accept;",
             "    ct state established,related accept"]
    for ip in block_in:
        lines.append(f"    ip saddr {ip} drop")
    lines.append("  }")
    lines.append("  chain output { type filter hook output priority 0; policy accept;")
    lines.append("    ct state established,related accept")
    for ip in block_out:
        lines.append(f"    ip daddr {ip} drop")
    lines.append("  }")
    lines.append("}")
    try:
        done = subprocess.run(["nft", "-f", "-"], input="\n".join(lines) + "\n", text=True,
                              capture_output=True, env=WGENV, timeout=10)
        if done.returncode != 0 and "No such file or directory" not in done.stderr:
            log("nft apply failed:", done.stderr.strip()[:200])
    except FileNotFoundError:
        log("nftables not installed — one-way link ACL is NOT enforced on this node")
    except Exception as e:
        log("firewall apply failed:", e)


def apply_firewall(peers):
    block_in = [p["mesh_ip"] for p in peers if valid_peer(p) and not p.get("peer_can_initiate")]
    block_out = [p["mesh_ip"] for p in peers if valid_peer(p) and not p.get("i_can_initiate")]
    if LINUX:
        return apply_firewall_linux(block_in, block_out)
    rules = [
        'scrub-anchor "com.apple/*"', 'nat-anchor "com.apple/*"', 'rdr-anchor "com.apple/*"',
        'dummynet-anchor "com.apple/*"', 'anchor "com.apple/*"',
        'load anchor "com.apple" from "/etc/pf.anchors/com.apple"',
    ]
    # Do not block every packet for one-way ACLs. Return traffic uses the
    # opposite direction too; only block new TCP/ICMP initiations.
    for ip in block_in:
        rules.append(f"block drop in quick proto tcp from {ip} flags S/SA")
        rules.append(f"block drop in quick proto icmp from {ip} icmp-type echoreq")
    for ip in block_out:
        rules.append(f"block drop out quick proto tcp to {ip} flags S/SA")
        rules.append(f"block drop out quick proto icmp to {ip} icmp-type echoreq")
    rules.append(f"pass quick proto {{tcp udp icmp}} from {MESH_NET} to {MESH_NET} keep state")
    text = "\n".join(rules) + "\n"
    try:
        open("/etc/pf.anchors/com.one-chat-kit.mesh.conf", "w").write(text)
        subprocess.run(["pfctl", "-f", "/etc/pf.anchors/com.one-chat-kit.mesh.conf"], env=WGENV,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        subprocess.run(["pfctl", "-e"], env=WGENV, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
    except Exception as e:
        log("firewall apply failed:", e)

def nudge(peers):
    # -t means TTL on Linux and timeout on macOS; -W is the Linux timeout flag. Getting this
    # wrong doesn't error, it just makes every nudge hang for the default timeout.
    wait = ["-W", "2"] if LINUX else ["-t", "2"]
    for p in peers:
        if valid_peer(p) and p.get("i_can_initiate"):
            subprocess.run(["ping", "-c", "1", *wait, p["mesh_ip"]],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)

# A NAT router can blackhole a single UDP port while the rest of the internet keeps working —
# most often after the LAN IP moves on a DHCP re-lease, which leaves the UPnP mapping pointing
# at the old address. The signature is unmistakable: every WAN peer stops handshaking at the
# same moment, DNS/STUN/HTTPS still work, and nudging can never fix it because the packets
# leave the NIC and die at the router. The only cure is a port the router has never mapped.
WG_DEAD_SINCE = 0.0
WG_ROTATIONS = []
WG_STATUS = {"wan_peers": 0, "wan_age": None, "dead": False}

def _is_private_host(host):
    try:
        ip = ipaddress.ip_address(host)
    except Exception:
        return True
    return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_unspecified

def wg_wan_status(iface):
    """(age of freshest handshake, count) over peers reached across the internet.

    Same-LAN peers are excluded on purpose: they keep handshaking straight through a router
    blackhole, so counting them would mask exactly the failure this is here to catch.
    """
    freshest, total = None, 0
    try:
        out = subprocess.check_output(["wg", "show", iface, "dump"], text=True, env=WGENV, timeout=5)
    except Exception:
        return None, 0
    now = int(time.time())
    for line in out.splitlines()[1:]:
        f = line.split("\t")
        if len(f) < 5:
            continue
        endpoint = f[2].strip()
        if not endpoint or endpoint == "(none)":
            continue
        if _is_private_host(endpoint.rsplit(":", 1)[0].strip("[]")):
            continue
        total += 1
        try:
            hs = int(f[4].strip() or 0)
        except ValueError:
            hs = 0
        if hs:
            age = now - hs
            if freshest is None or age < freshest:
                freshest = age
    return freshest, total

def pick_wg_port(exclude):
    lo, hi = int(C.get("wg_port_min", 51000)), int(C.get("wg_port_max", 52999))
    for _ in range(64):
        port = random.randint(lo, hi)
        if port not in exclude:
            return port
    return None

NET_DEAD_SINCE = 0.0
LAST_DHCP_RENEW = 0.0
DHCP_RENEWS = []


def _dhcp_devices():
    """Physical en* devices macOS could hold a lease on."""
    out = []
    try:
        txt = subprocess.check_output(["networksetup", "-listallhardwareports"], text=True,
                                      env=WGENV, stderr=subprocess.DEVNULL, timeout=10)
        for block in txt.split("Hardware Port:"):
            m = re.search(r"Device:\s*(\w+)", block)
            if m and re.match(r"^en\d+$", m.group(1)) and m.group(1) not in out:
                out.append(m.group(1))
    except Exception:
        pass
    return out


def _run_quiet(args, timeout=10, input=None):
    try:
        subprocess.run(args, env=WGENV, input=input, text=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout)
    except Exception as exc:
        log("command failed:", " ".join(args), exc, level="warn")


def _refresh_dhcp(dev):
    """Renew the lease via configd, keeping the network service in charge (needs root)."""
    _run_quiet(["scutil"], input=f"notify State:/Network/Interface/{dev}/RefreshConfiguration\n")


def _wifi_devices():
    """Devices behind a "Wi-Fi" hardware port (en0 on laptops, en1 on the minis)."""
    try:
        txt = subprocess.check_output(["networksetup", "-listallhardwareports"], text=True,
                                      env=WGENV, stderr=subprocess.DEVNULL, timeout=10)
    except Exception:
        return []
    return re.findall(r"Hardware Port:\s*(?:Wi-Fi|AirPort)\s*\nDevice:\s*(\w+)", txt)


def _link_active(dev):
    """True when ifconfig reports a live link (Wi-Fi associated / cable in). Unknown -> True."""
    try:
        out = subprocess.check_output(["ifconfig", dev], text=True, env=WGENV,
                                      stderr=subprocess.DEVNULL, timeout=5)
    except Exception:
        return True
    m = re.search(r"status:\s*(\w+)", out)
    return m.group(1) == "active" if m else True


def _service_for_device(dev):
    """networksetup service name ("Wi-Fi") bound to a device, or ""."""
    try:
        txt = subprocess.check_output(["networksetup", "-listnetworkserviceorder"], text=True,
                                      env=WGENV, stderr=subprocess.DEVNULL, timeout=10)
    except Exception:
        return ""
    for m in re.finditer(r"^\((?:\d+|\*)\)\s*(.+?)\s*\n\(Hardware Port: [^\n]*?Device: (\w+)\)",
                         txt, re.M):
        if m.group(2) == dev:
            return m.group(1)
    return ""


def _dhcp_split(dev):
    """True when an `ipconfig set <dev> DHCP` override is holding the interface's IPv4."""
    try:
        out = subprocess.run(["scutil"], input=f"show State:/Network/Service/DHCP-{dev}/IPv4\n",
                             capture_output=True, text=True, env=WGENV, timeout=10).stdout
    except Exception:
        return False
    return bool(out) and "No such key" not in out and "Addresses" in out


def _clear_dhcp_split(dev):
    """Hand the interface back to its network service without changing Wi-Fi network.

    `ipconfig set NONE` alone drops IPv4 and nothing
    but `ipconfig set DHCP` brings it back; flipping the service's DHCP client id forces
    configd to re-apply the service, which clears the override and re-leases in ~10s.
    """
    svc = _service_for_device(dev)
    if not svc:
        log("dhcp split on", dev, "but no network service found - leaving it", level="warn")
        return False
    log("clearing DHCP override on", dev, "(service", svc + ")", level="warn")
    _run_quiet(["ipconfig", "set", dev, "NONE"])
    time.sleep(2)
    _run_quiet(["networksetup", "-setdhcp", svc, "wgfix"])
    time.sleep(1)
    _run_quiet(["networksetup", "-setdhcp", svc, "Empty"])
    for _ in range(15):
        if local_lan_ip():
            break
        time.sleep(1)
    if not local_lan_ip():
        # Connectivity beats tidiness: put the override back rather than stay offline.
        _run_quiet(["ipconfig", "set", dev, "DHCP"], timeout=20)
        log("could not clear DHCP override on", dev, "- restored it", level="warn")
        return False
    ok = not _dhcp_split(dev)
    log("DHCP override on", dev, "cleared" if ok else "still present")
    return ok


LAST_SPLIT_CHECK = 0.0


def maybe_clear_dhcp_split():
    """Undo DHCP-<dev> overrides left by the fallback below. Hourly, macOS only."""
    global LAST_SPLIT_CHECK
    if LINUX or not bool(C.get("dhcp_autoheal", True)):
        return
    now = time.time()
    if LAST_SPLIT_CHECK and now - LAST_SPLIT_CHECK < 3600:
        return
    LAST_SPLIT_CHECK = now
    if not local_lan_ip():
        return  # maybe_renew_dhcp_lease owns the no-IPv4 case
    for dev in _dhcp_devices():
        if _dhcp_split(dev):
            _clear_dhcp_split(dev)


def maybe_renew_dhcp_lease():
    """Renew the DHCP lease when the host has no IPv4 address at all.

    A router that re-leases can leave macOS associated to Wi-Fi, showing "connected", with
    no address and no default route. Every outbound call then fails with ENETUNREACH, so the
    broker is unreachable -- and `maybe_rotate_wg_port` only runs inside `if peers and iface`,
    i.e. after a *successful* peer fetch, so the existing self-heal can never fire.

    This runs before anything that needs the network, because that is the whole point.
    """
    global NET_DEAD_SINCE, LAST_DHCP_RENEW, DHCP_RENEWS, LAST_SPLIT_CHECK
    if LINUX or not bool(C.get("dhcp_autoheal", True)):
        return
    if local_lan_ip():
        NET_DEAD_SINCE = 0.0
        return
    now = time.time()
    if not NET_DEAD_SINCE:
        # First sighting. A lease renewal in progress looks identical for a second or two,
        # so never renew on the strength of one observation.
        NET_DEAD_SINCE = now
        return
    if now - NET_DEAD_SINCE < int(C.get("net_dead_seconds", 180)):
        return
    if now - LAST_DHCP_RENEW < int(C.get("dhcp_renew_cooldown", 600)):
        return
    DHCP_RENEWS = [t for t in DHCP_RENEWS if now - t < 3600]
    if len(DHCP_RENEWS) >= int(C.get("dhcp_renew_max_per_hour", 4)):
        return
    LAST_DHCP_RENEW = now
    DHCP_RENEWS.append(now)
    # Only interfaces with a live link: renewing an unplugged adapter just leaves an
    # override behind that splits it the day it is plugged in.
    # Wi-Fi is always kept: a live test showed en0 reporting a dead link once its
    # IPv4 was gone, which filtered out the one interface that needed the renew.
    all_devices = _dhcp_devices()
    wifi = set(_wifi_devices())
    devices = [d for d in all_devices if d in wifi or _link_active(d)] or all_devices
    log("no IPv4 for", int(now - NET_DEAD_SINCE), "s - renewing DHCP lease on",
        ",".join(devices) or "(no en* devices found)", level="warn")
    # Same signal as System Settings' "Renew DHCP Lease": renews through the network
    # service, so the service's DNS/IPv6 settings stay in force.
    for dev in devices:
        _refresh_dhcp(dev)
    time.sleep(5)
    ip = local_lan_ip()
    if not ip:
        # Last resort. `ipconfig set DHCP` reliably gets a lease but leaves a DHCP-<dev>
        # override that bypasses the Wi-Fi service (manual DNS ignored, IPv6 DNS wins).
        # Undo it once we have IPv4.
        log("refresh did not restore IPv4 - falling back to ipconfig set DHCP", level="warn")
        for dev in devices:
            _run_quiet(["ipconfig", "set", dev, "DHCP"], timeout=20)
        # Live test: the lease landed ~15s after `ipconfig set DHCP`; 5s gave up too early.
        for _ in range(20):
            time.sleep(1)
            ip = local_lan_ip()
            if ip:
                break
        if ip:
            for dev in devices:
                if _dhcp_split(dev):
                    _clear_dhcp_split(dev)
            ip = local_lan_ip() or ip
        else:
            # The lease may still land later; have the split sweep run on the next loop
            # instead of waiting out its hourly timer.
            LAST_SPLIT_CHECK = 0.0
    if ip:
        NET_DEAD_SINCE = 0.0
        log("dhcp renew restored IPv4", ip)
        # Best effort: the notifier may itself be unreachable, which is precisely the
        # situation we just climbed out of.
        try:
            notify("info", "【メッシュ自動復旧】DHCPリース再取得",
                         f"{ID} had no IPv4 address and renewed its lease. New address: {ip}",
                         f"mesh-dhcp-renew:{ID}:{ip}")
        except Exception:
            pass
    else:
        log("dhcp renew did not restore IPv4 yet", level="warn")


def maybe_rotate_wg_port(iface):
    global WG_DEAD_SINCE
    if not iface:
        return
    freshest, total = wg_wan_status(iface)
    WG_STATUS.update({"wan_peers": total, "wan_age": freshest})
    dead_after = int(C.get("wg_dead_seconds", 600))
    # Two independent WAN peers must both be dead. One stale peer is that peer's problem.
    if total < 2 or (freshest is not None and freshest <= dead_after):
        WG_DEAD_SINCE = 0.0
        WG_STATUS["dead"] = False
        return
    WG_STATUS["dead"] = True
    now = time.time()
    if not WG_DEAD_SINCE:
        WG_DEAD_SINCE = now
        return
    if now - WG_DEAD_SINCE < dead_after:
        return
    # Only NAT'd nodes rotate. A cloud server has its port written into cloud
    # firewall rules, so rotating there would break the mesh rather than repair it.
    if LINUX or not bool(C.get("ensure_upnp")) or not bool(C.get("wg_autoheal", True)):
        return
    # Prove the line itself is healthy first. If the broker is unreachable or UDP cannot get
    # out at all, this is an outage, not a poisoned port, and a new port would only lose the
    # endpoint every peer already knows.
    if HTTP_ERROR_STREAK or not stun_ip():
        return
    recent = [t for t in WG_ROTATIONS if now - t < 3600]
    WG_ROTATIONS[:] = recent
    if len(recent) >= int(C.get("wg_rotate_max_per_hour", 3)):
        log("wg dead but hourly rotation limit reached; holding port", PORT, level="error")
        return
    history = [PORT] + [int(p) for p in (C.get("wg_port_history") or []) if str(p).isdigit()]
    port = pick_wg_port(set(history))
    if not port:
        return
    WG_ROTATIONS.append(now)
    dead_for = int(now - WG_DEAD_SINCE)
    log("wg dead", dead_for, "s on every WAN peer -> rotating port", PORT, "->", port, level="error")
    notify("warn", f"【メッシュ自動復旧】{ID} のWireGuardポートを変更しました",
                 f"{ID}: no handshake with any of {total} WAN peers for {dead_for}s while the "
                 f"internet stayed reachable. The router has most likely blackholed UDP/{PORT} "
                 f"(stale UPnP mapping after a LAN IP change). Rotating to UDP/{port}.",
                 f"mesh-wg-rotate:{ID}:{port}")
    subprocess.run(["wg-quick", "down", WG_CONF], env=WGENV,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    update_wg_conf_port(port)
    update_agent_json_port(port)
    update_agent_json_patch({"wg_port_history": history[:8]})
    log("restarting after wg port rotation")
    os.execv(sys.executable or "/usr/bin/python3", [sys.executable or "/usr/bin/python3", __file__])

def stale_handshakes(iface):
    try:
        out = subprocess.check_output(["wg", "show", iface, "latest-handshakes"], text=True, env=WGENV, timeout=5)
        now = int(time.time())
        for line in out.splitlines():
            _, _, ts = line.partition("\t")
            hs = int(ts.strip() or 0)
            if hs == 0 or now - hs > STALE: return True
    except Exception: pass
    return False

REMOTE_ADMIN = {"deploy_user": handle_deploy_user_signal, "project_deploy": handle_project_deploy_signal, "project_sync": handle_project_sync_signal}

def handle_remote_admin(action, signal):
    """Making an administrator or running the hub's commands here: off until this machine's owner switches it on."""
    if allowed("allow_remote_admin"):
        return REMOTE_ADMIN[action](signal)
    spec = signal.get(action) if isinstance(signal.get(action), dict) else {}
    log(f"{action} refused: remote administration is off on this machine", level="warn")
    report(action, {"ok": False, "request_id": str(spec.get("request_id") or signal.get("ts") or ""), "project": spec.get("project"),
                    "error": "remote administration is off here; on that machine: mesh allow remote-admin on"})

def main():
    global LAST_PEERS
    log("meshd v3 starting; broker", BROKER)
    while True:
        try:
            # First, because everything below it needs an IP address to work at all.
            maybe_renew_dhcp_lease()
            maybe_clear_dhcp_split()
            maybe_update()
            ensure_macos_awake()
            ensure_upnp_mapping()
            ensure_up(); iface = wg_iface()
            monitor_node_health()
            reg = register_presence()
            if reg.get("error"):
                nudge(LAST_PEERS)
            resp = http("GET", f"/api/peers?id={ID}")
            update_alert_config(resp.get("alerting"))
            peers = resp.get("peers", []) if isinstance(resp, dict) else []
            if iface and not peers and isinstance(resp.get("peers"), list):
                # The hub answered "nobody": the last link was removed, so the tunnel to it goes too.
                reconcile_peers([], iface)
                if LAST_PEERS: apply_firewall([])
                LAST_PEERS = []
            if peers:
                LAST_PEERS = peers
            elif resp.get("error"):
                nudge(LAST_PEERS)
            if peers and iface:
                reconcile_peers(peers, iface)
                apply_firewall(peers)
                monitor_peer_reachability(peers)
                sig = http("GET", f"/api/signal?id={ID}")
                if isinstance(sig.get("signal"), dict):
                    action = sig["signal"].get("action")
                    if action == "connect":
                        log("connect signal -> punch"); nudge(peers)
                    elif action == "repair":
                        handle_repair_signal(sig["signal"])
                    elif action in REMOTE_ADMIN:
                        handle_remote_admin(action, sig["signal"])
                    elif action == "update":
                        handle_update_signal(sig["signal"])
                if stale_handshakes(iface): nudge(peers)
                maybe_rotate_wg_port(iface)
            monitor_broker_presence()
        except Exception as e:
            log("loop error:", e, level="error")
        flush_logs()
        time.sleep(INTERVAL)

if __name__ == "__main__":
    main()
