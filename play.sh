#!/usr/bin/env bash
# Path of Exile + Deadlock, one command. Ctrl+C puts everything back.
#   ./play.sh test                      only measure, changes nothing (no sudo)
#   sudo ./play.sh                      both games
#   sudo ./play.sh poe | deadlock       only one of them
#   sudo ./play.sh --site "mad par"     choose the Valve sites yourself, skip the 30 s test
#   sudo ./play.sh --turn | --no-turn   force plan B for Deadlock on or off (default: only when every site is bad)
#   sudo ./play.sh --down               clean up by hand if the computer or terminal was killed
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"; LIB="$DIR/lib"
RUN=/run/game-relay; LOCK=/run/game-relay.lock; TUN=game0; TABLE=7777
STATE_DIR=/var/tmp/poe-relay; QUOTA_FILE="$STATE_DIR/quota.json"; TURN_QUOTA_FILE="$STATE_DIR/turn-quota.json"
resolve_worker_url() {
  python3 - "$DIR/worker.env" "$LIB/eu_hubs.json" <<'PY'
import json, pathlib, sys
env_p, hubs_p = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
if env_p.is_file():
    for raw in env_p.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() == "WORKER_URL":
            val = v.strip().strip('"').strip("'")
            if val:
                print(val)
                raise SystemExit(0)
if hubs_p.is_file():
    try:
        u = str(json.loads(hubs_p.read_text(encoding="utf-8")).get("worker_url", "") or "").strip()
        if u:
            print(u)
            raise SystemExit(0)
    except (OSError, ValueError):
        pass
PY
}
WORKER_URL="${WORKER_URL:-$(resolve_worker_url || true)}"
# Matches run-poe-ultra.sh --apply --mp4-h3 (2x TCP-WS dual up + 4x Rust H3-QUIC down)
POE_FLAGS="${POE_FLAGS:---mp-legs 2 --uplink dual --h3-down --h3-legs 4}"
CF_API="${CF_API:-https://rtc.live.cloudflare.com/v1/turn/keys}"
POE=1; DEADLOCK=1; TURN=auto; TURN_MODE_OVERRIDE=""; SITES=""; CMD=run; PIDS=(); STOPPING=0
NOBODY=(setpriv --reuid=65534 --regid=65534 --clear-groups)
USER_=()
if [[ -n "${SUDO_UID:-}" ]]; then
  USER_=(setpriv --reuid="$SUDO_UID" --regid="$SUDO_GID" --clear-groups)
elif [[ -n "${PKEXEC_UID:-}" ]]; then
  USER_=(setpriv --reuid="$PKEXEC_UID" --regid="$(id -g "$PKEXEC_UID")" --clear-groups)
fi
H3_ARGS=()

say() { printf '\033[1m[play] %s\033[0m\n' "$*"; }
die() { echo "[play] $*" >&2; exit 1; }

cleanup() {
  set +e; trap - EXIT; trap '' INT TERM HUP
  # Tear down nftables, policy rules, and TUN FIRST so traffic recovers immediately
  if [[ $POE == 1 || $CMD == down ]]; then
    nft delete table inet poe_cf_ws 2>/dev/null
  fi
  if [[ $DEADLOCK == 1 || $CMD == down ]]; then
    nft delete table inet valve_relays 2>/dev/null
    nft delete table inet gaming_relay_dscp 2>/dev/null
    while ip rule del lookup $TABLE 2>/dev/null; do :; done
    ip link del $TUN 2>/dev/null
  fi
  local targets=("${PIDS[@]}")
  for p in "${targets[@]}" $(jobs -p); do
    kill -TERM "$p" 2>/dev/null || true
  done
  for _ in $(seq 10); do
    local alive=0
    for p in "${targets[@]}" $(jobs -p); do
      kill -0 "$p" 2>/dev/null && { alive=1; break; }
    done
    [[ $alive -eq 0 ]] && break
    sleep 0.2
  done
  for p in "${targets[@]}" $(jobs -p); do
    kill -0 "$p" 2>/dev/null && kill -KILL "$p" 2>/dev/null || true
  done
  wait 2>/dev/null || true
  if [[ $CMD == down ]]; then
    pkill -TERM -f '/run/game-relay/(poe-ws-bridge\.py|poe-h3-quic|udp-game-bridge\.py)' 2>/dev/null || true
    sleep 0.3
    pkill -KILL -f '/run/game-relay/(poe-ws-bridge\.py|poe-h3-quic|udp-game-bridge\.py)' 2>/dev/null || true
  fi
  rm -rf "$RUN"
  say "everything removed, traffic is direct again. Restart Deadlock if it is open."
}

listening() {
  local port="${1:-16112}"
  python3 - "$port" <<'PY'
import sys
port_hex = f":{int(sys.argv[1]):04X}"
for path in ("/proc/net/tcp", "/proc/net/tcp6"):
    try:
        with open(path, "r", encoding="utf-8") as f:
            next(f, None)
            for line in f:
                parts = line.split()
                if len(parts) >= 4 and parts[3] == "0A" and parts[1].endswith(port_hex):
                    sys.exit(0)
    except OSError:
        continue
sys.exit(1)
PY
}

relay() {   # relay <quota file> <bridge flags...>: the v3.4 bridge, as nobody
  local quota="$1"; shift
  install -d -m 0755 -o nobody -g nobody "$STATE_DIR"
  if [[ -f /var/tmp/poe-relay-quota.json && ! -e "$quota" ]]; then
    mv -n /var/tmp/poe-relay-quota.json "$quota" 2>/dev/null || true
    rm -f /var/tmp/poe-relay-quota.json.lock 2>/dev/null || true
  fi
  [[ -e "$quota" ]] || install -m 0644 -o nobody -g nobody /dev/null "$quota"
  chown nobody:nobody "$quota"
  chmod 0644 "$quota"
  cd "$RUN"
  exec "${NOBODY[@]}" python3 "$RUN/poe-ws-bridge.py" --worker-url "$WORKER_URL" --token-file "$RUN/token" --quota-file "$quota" \
    --auto-edge --cc bbr --race 4 --multipath --smart-direct-ms 0 --hubs-file "$RUN/eu_hubs.json" "${H3_ARGS[@]}" "$@"
}

token() {   # .token next to this script
  [[ -n "$WORKER_URL" ]] || die "WORKER_URL is not set: copy worker.env.example to $DIR/worker.env and set your Worker URL"
  [[ -s "$DIR/.token" ]] && { install -m 0400 -o nobody "$DIR/.token" "$RUN/token"; return; }
  die "no token: copy your Cloudflare Worker bearer token to $DIR/.token (chmod 0600)"
}

# Safe literal KEY=VALUE parser — NEVER sources turn.env in bash as root.
turn_login() {
  python3 - "$DIR/turn.env" "$CF_API" <<'PY'
import json, pathlib, sys, urllib.request

def parse_env(path: str) -> dict[str, str]:
    out: dict[str, str] = {}
    p = pathlib.Path(path)
    if not p.is_file():
        return out
    for raw in p.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        if k.isidentifier():
            out[k] = v
    return out

env = parse_env(sys.argv[1])
cf_api = sys.argv[2]
key_id = env.get("CF_KEY_ID", "")
key_secret = env.get("CF_KEY_SECRET", "")
if key_id and key_secret:
    req = urllib.request.Request(
        f"{cf_api}/{key_id}/credentials/generate-ice-servers",
        data=b'{"ttl": 172800}',
        headers={"Authorization": f"Bearer {key_secret}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        data = json.loads(r.read())
    srv = next(x for x in data["iceServers"] if "username" in x)
    json.dump({"username": srv["username"], "credential": srv["credential"]}, sys.stdout)
elif env.get("TURN_USER") and env.get("TURN_PASS"):
    json.dump({"username": env["TURN_USER"], "credential": env["TURN_PASS"]}, sys.stdout)
else:
    sys.exit(1)
PY
}

turn_hub_args() {
  local turn_srv="$1" hubs_json="$2"
  python3 - "$turn_srv" "$hubs_json" "$DIR/turn.env" <<'PY'
import json, pathlib, sys

srv, path, env_path = sys.argv[1], sys.argv[2], sys.argv[3]
env = {}
p = pathlib.Path(env_path)
if p.is_file():
    for raw in p.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        if k.isidentifier():
            env[k] = v

if env.get("TURN_HUB"):
    print("--hub"); print(env["TURN_HUB"])
    if env.get("TURN_JUR"):
        print("--jur"); print(env["TURN_JUR"].lower())
    if env.get("TURN_DO") and env.get("TURN_JUR", "").lower() != "eu":
        print("--do"); print(env["TURN_DO"].lower())
    sys.exit(0)

host = srv.rsplit(":", 1)[0].strip()
slot = "par" if host.startswith("62.210.205.50") else "fra"
try:
    hubs = json.load(open(path, encoding="utf-8")).get("hubs", {})
except Exception:
    hubs = {}
entry = hubs.get(slot) or hubs.get("fra") or hubs.get("default")
if isinstance(entry, dict) and entry.get("hub"):
    print("--hub"); print(entry["hub"])
    jur = entry.get("jur")
    if jur is not None and str(jur).strip() != "":
        print("--jur"); print(str(jur).strip().lower())
    if str(jur or "").strip().lower() != "eu" and entry.get("do"):
        print("--do"); print(str(entry["do"]).strip().lower())
else:
    print("--hub"); print("eu-hub-05")
    print("--jur"); print("eu")
PY
}

start_turn() {
  local ports cidr mode=""
  local -a extra_args=()
  local server_list=""
  local primary_srv="" primary_slot=""
  local rank_out
  if [[ -n "$TURN_MODE_OVERRIDE" ]]; then
    mode="${TURN_MODE_OVERRIDE,,}"
  else
    # Peek MODE safely (no bash source) to stage token before /colo ranking when MODE=tunnel
    mode="$(python3 - "$DIR/turn.env" <<'PY'
import pathlib, sys
p = pathlib.Path(sys.argv[1])
mode = "tunnel"
if p.is_file():
    for raw in p.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() == "MODE":
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                v = v[1:-1]
            mode = v.strip().lower() or "tunnel"
            break
print(mode)
PY
)"
  fi
  if [[ "$mode" != "tunnel" && "$mode" != "direct" && "$mode" != "auto" ]]; then
    die "invalid MODE in turn.env: $mode (expected tunnel, direct, or auto)"
  fi
  if [[ "$mode" == tunnel || "$mode" == auto ]]; then
    [[ -e "$RUN/token" ]] || token
  fi
  # Refresh Valve relays cache as the invoking user so root does not freeze valve-relays.json
  if [[ ${#USER_[@]} -gt 0 ]]; then
    "${USER_[@]}" python3 "$LIB/valve-relays.py" turn $SITES > "$RUN/deadlock"
  else
    python3 "$LIB/valve-relays.py" turn $SITES > "$RUN/deadlock"
  fi
  rank_out="$(
    SITES_HINT="$SITES" \
    WORKER_URL="$WORKER_URL" \
    MODE="$mode" \
    python3 - "$DIR/turn.env" "$RUN/eu_hubs.json" "$RUN/token" "$RUN/creds.json" <<'PY'
import concurrent.futures as cf, ipaddress, json, os, pathlib, re, subprocess, sys, urllib.parse

env_path, hubs_path, token_path, out_creds = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]

def parse_env(path: str) -> dict[str, str]:
    out: dict[str, str] = {}
    p = pathlib.Path(path)
    if not p.is_file():
        return out
    for raw in p.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        if k.isidentifier():
            out[k] = v
    return out

env = parse_env(env_path)
mode = os.environ.get("MODE", "tunnel")
worker_url = os.environ.get("WORKER_URL", "")
ws_host = urllib.parse.urlparse(worker_url).hostname or ""
sites_hint = os.environ.get("SITES_HINT", "").split()
def_user = env.get("TURN_USER", "")
def_pass = env.get("TURN_PASS", "")

base_creds = json.load(open(out_creds, encoding="utf-8"))
if isinstance(base_creds, dict) and base_creds.get("username") and not def_user:
    def_user = base_creds["username"]
    def_pass = base_creds["credential"]

hubs_cfg = {}
try:
    hubs_cfg = json.load(open(hubs_path, encoding="utf-8")).get("hubs", {})
except Exception:
    pass

HOST_RE = re.compile(r"^[A-Za-z0-9.-]+$")
SLOT_RE = re.compile(r"^[A-Za-z0-9_-]+$")

def parse_entry(raw: str):
    raw = raw.strip()
    if not raw:
        return None
    parts = raw.split("|")
    addr_slot = parts[0].strip()
    user = parts[1].strip() if len(parts) > 1 and parts[1].strip() else def_user
    pw = parts[2].strip() if len(parts) > 2 and parts[2].strip() else def_pass
    slot = ""
    if "@" in addr_slot:
        addr, slot = addr_slot.rsplit("@", 1)
        slot = slot.strip().lower()
    else:
        addr = addr_slot
    addr = addr.strip()
    if ":" not in addr:
        sys.exit(f"invalid TURN address (missing :port): {addr}")
    host, port_s = addr.rsplit(":", 1)
    host = host.strip()
    try:
        port = int(port_s)
    except ValueError:
        sys.exit(f"invalid TURN port: {port_s}")
    if not (1 <= port <= 65535) or not HOST_RE.match(host):
        sys.exit(f"invalid TURN host/port: {host}:{port}")
    try:
        ipaddress.IPv4Address(host)
    except ValueError:
        # Hostname is allowed, already restricted by HOST_RE
        pass
    if not slot:
        slot = "par" if host.startswith("62.210.205.") else "fra"
    if not SLOT_RE.match(slot):
        sys.exit(f"invalid TURN hub slot: {slot}")
    label = f"ExpressTURN-PAR({host}:{port})" if host.startswith("62.210.205.") else (
        f"ExpressTURN-AMS({host}:{port})" if host.startswith("51.158.147.") else (
            f"Xirsys-FRA({host}:{port})" if host.startswith("159.89.29.") else f"{host}:{port}@{slot}"
        )
    )
    return {"addr": f"{host}:{port}", "host": host, "port": port, "slot": slot, "user": user, "pass": pw, "label": label}

raw_items = [env.get("TURN_SERVER", "")]
for x in env.get("TURN_FALLBACKS", "").split(","):
    raw_items.append(x)

cands = []
seen = set()
for r in raw_items:
    e = parse_entry(r)
    if e and e["addr"] not in seen and e["user"] and e["pass"]:
        seen.add(e["addr"])
        cands.append(e)

if not cands:
    sys.exit("no valid TURN candidates configured")

def probe_one(e):
    if eff_mode != "tunnel" or not ws_host or not pathlib.Path(token_path).is_file():
        return (None, None, None, e)
    import http.client, socket, ssl, time
    tok = pathlib.Path(token_path).read_text(encoding="utf-8").strip()
    h_entry = hubs_cfg.get(e["slot"]) or hubs_cfg.get("fra") or hubs_cfg.get("default") or {}
    hub = h_entry.get("hub", "eu-hub-05")
    jur = h_entry.get("jur", "eu")
    do_hint = h_entry.get("do")
    q_probe = {"hub": hub, "jur": jur, "probe_host": e["host"], "probe_port": str(e["port"])}
    q_warm = {"hub": hub, "jur": jur}
    if do_hint and str(jur).lower() != "eu":
        q_probe["do"] = do_hint
        q_warm["do"] = do_hint
    hdrs = {"Host": ws_host, "Authorization": f"Bearer {tok}", "Connection": "keep-alive"}
    try:
        ctx = ssl.create_default_context()
        raw = None
        for edge_ip in ("172.64.150.1", "103.21.244.2", "104.18.32.7"):
            try:
                raw = socket.create_connection((edge_ip, 443), timeout=2.0)
                break
            except OSError:
                continue
        if raw is None:
            return (None, None, None, e)
        raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        tls = ctx.wrap_socket(raw, server_hostname=ws_host)
        conn = http.client.HTTPSConnection(ws_host, 443, context=ctx)
        conn.sock = tls
        try:
            conn.request("GET", f"/colo?{urllib.parse.urlencode(q_probe)}", headers=hdrs)
            r1 = conn.getresponse()
            d1 = json.loads(r1.read())
            pms = d1.get("probeMs")
            if not isinstance(pms, (int, float)):
                return (None, None, None, e)
            pms_f = float(pms)
            try:
                t0 = time.monotonic()
                conn.request("GET", f"/colo?{urllib.parse.urlencode(q_warm)}", headers=hdrs)
                r2 = conn.getresponse()
                r2.read()
                alg_do = (time.monotonic() - t0) * 1000.0
                return (pms_f, alg_do, alg_do + pms_f, e)
            except Exception:
                return (pms_f, None, pms_f, e)
        finally:
            conn.close()
    except Exception:
        return (None, None, None, e)

def probe_direct_udp(e):
    import select, socket, struct, time
    magic = 0x2112A442
    socks = []
    try:
        addr = socket.getaddrinfo(e["host"], e["port"], socket.AF_INET, socket.SOCK_DGRAM)[0][4]
        for _ in range(4):
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setblocking(False)
            s.connect(addr)
            socks.append(s)
        tids = {}
        for s in socks:
            tid = os.urandom(12)
            tids[s] = tid
            try:
                s.send(struct.pack("!HHI", 0x0001, 0, magic) + tid)
            except OSError:
                pass
        winner = None
        deadline = time.monotonic() + 0.5
        while winner is None and time.monotonic() < deadline:
            r, _, _ = select.select(socks, [], [], max(0.01, deadline - time.monotonic()))
            for s in r:
                try:
                    m = s.recv(2048)
                except OSError:
                    continue
                if len(m) >= 20 and m[:2] == b"\x01\x01" and m[4:8] == magic.to_bytes(4, "big") and m[8:20] == tids[s]:
                    winner = s
                    break
        if winner is None:
            return None
        for s in socks:
            if s is not winner:
                s.close()
        socks = [winner]
        rtts = []
        sent = {}
        n = 12
        for i in range(n):
            tid = os.urandom(12)
            sent[tid] = time.monotonic()
            try:
                winner.send(struct.pack("!HHI", 0x0001, 0, magic) + tid)
            except OSError:
                pass
            end_w = time.monotonic() + (0.08 if i + 1 < n else 0.45)
            while time.monotonic() < end_w:
                r, _, _ = select.select([winner], [], [], max(0.005, end_w - time.monotonic()))
                if not r:
                    break
                try:
                    m = winner.recv(2048)
                except OSError:
                    continue
                if len(m) >= 20 and m[:2] == b"\x01\x01" and m[4:8] == magic.to_bytes(4, "big"):
                    t0 = sent.pop(m[8:20], None)
                    if t0 is not None:
                        rtts.append((time.monotonic() - t0) * 1000.0)
        if not rtts:
            return None
        rtts.sort()
        med = rtts[len(rtts) // 2]
        p95 = rtts[min(len(rtts) - 1, int(len(rtts) * 0.95))]
        jit = p95 - med
        loss = 100.0 * (1.0 - len(rtts) / n)
        return (p95, med, jit, loss)
    except Exception:
        return None
    finally:
        for s in socks:
            try:
                s.close()
            except OSError:
                pass

eff_mode = mode
direct_stats = {}
if mode == "auto":
    with cf.ThreadPoolExecutor(len(cands)) as ex:
        udp_res = list(ex.map(probe_direct_udp, cands))
    clean_direct = []
    for e, st in zip(cands, udp_res):
        if st is not None:
            direct_stats[e["addr"]] = st
            p95, med, jit, loss = st
            if loss == 0.0 and p95 < 55.0 and jit < 12.0:
                clean_direct.append((p95, e))
    if clean_direct:
        clean_direct.sort(key=lambda x: x[0])
        eff_mode = "direct"
        ordered = [e for _, e in clean_direct]
        used = {e["addr"] for e in ordered}
        ordered.extend(e for e in cands if e["addr"] not in used)
        probed = [(None, None, None, e) for e in ordered]
    else:
        eff_mode = "tunnel"

if eff_mode == "tunnel" and mode == "auto":
    if len(cands) > 1:
        with cf.ThreadPoolExecutor(len(cands)) as ex:
            probed = list(ex.map(probe_one, cands))
    else:
        probed = [(None, None, None, e) for e in cands]
elif mode == "tunnel" and len(cands) > 1:
    with cf.ThreadPoolExecutor(len(cands)) as ex:
        probed = list(ex.map(probe_one, cands))
elif mode != "auto":
    probed = [(None, None, None, e) for e in cands]

prefer_par = ("par" in sites_hint and "ams" not in sites_hint)
prefer_ams = ("ams" in sites_hint and "par" not in sites_hint)

def sort_key(item):
    pms, _alg_do, est_total, e = item
    reachable = 0 if (pms is not None or eff_mode != "tunnel") else 1
    if prefer_par:
        pref = 0 if e["slot"] == "par" else 1
    elif prefer_ams:
        pref = 0 if e["host"].startswith("51.158.147.") else 1
    else:
        pref = 0
    score = est_total if est_total is not None else (pms if pms is not None else 9999.0)
    return (pref, reachable, score)

if not (mode == "auto" and eff_mode == "direct"):
    probed.sort(key=sort_key)

servers_out = []
local_ports = []
for i, (_pms, _alg_do, _est, e) in enumerate(probed):
    if eff_mode == "tunnel":
        lp = 16113 + i
        local_addr = f"127.0.0.1:{lp}"
        local_ports.append(lp)
        servers_out.append({
            "server": local_addr,
            "label": f"{e['label']}@{e['slot']}",
            "username": e["user"],
            "credential": e["pass"],
        })
    else:
        servers_out.append({
            "server": e["addr"],
            "label": e["label"],
            "username": e["user"],
            "credential": e["pass"],
        })

with open(out_creds, "w", encoding="utf-8") as f:
    json.dump({"servers": servers_out}, f)

def fmt_item(i, item):
    pms, alg_do, est_total, e = item
    st = direct_stats.get(e["addr"])
    if eff_mode == "direct" and st is not None:
        p95, med, jit, loss = st
        return f"{i+1}) {e['addr']}@{e['slot']} (direct UDP med={med:.0f}ms p95={p95:.0f}ms {loss:.0f}% loss — 0% CF quota)"
    if pms is None:
        return f"{i+1}) {e['addr']}@{e['slot']} (unprobed)"
    if alg_do is not None:
        return f"{i+1}) {e['addr']}@{e['slot']} (ALG->DO~{alg_do:.0f}ms + DO->TURN {pms:.0f}ms ≈ {est_total:.0f}ms)"
    return f"{i+1}) {e['addr']}@{e['slot']} ({pms:.0f}ms do->turn)"

desc = " -> ".join(fmt_item(i, item) for i, item in enumerate(probed))
print(f"EFF_MODE={eff_mode}")
print(f"RANK_DESC={desc}")
if eff_mode == "tunnel":
    print(f"PRIMARY={probed[0][3]['addr']}")
    print(f"PRIMARY_SLOT={probed[0][3]['slot']}")
    print(f"LOCAL_PORTS={' '.join(str(p) for p in local_ports)}")
    print(f"SERVER_LIST={','.join(f'127.0.0.1:{p}' for p in local_ports)}")
    for i, (_pms, _alg_do, _est, e) in enumerate(probed[1:], start=1):
        print(f"EXTRA=127.0.0.1:{16113+i}={e['addr']}@{e['slot']}")
else:
    print(f"SERVER_LIST={','.join(item[3]['addr'] for item in probed)}")
PY
  )"
  chown nobody "$RUN/creds.json"
  chmod 0600 "$RUN/creds.json"
  local rank_desc="" local_ports=""
  while IFS= read -r line; do
    case "$line" in
      EFF_MODE=*)     mode="${line#EFF_MODE=}" ;;
      RANK_DESC=*)    rank_desc="${line#RANK_DESC=}" ;;
      PRIMARY=*)      primary_srv="${line#PRIMARY=}" ;;
      PRIMARY_SLOT=*) primary_slot="${line#PRIMARY_SLOT=}" ;;
      LOCAL_PORTS=*)  local_ports="${line#LOCAL_PORTS=}" ;;
      SERVER_LIST=*)  server_list="${line#SERVER_LIST=}" ;;
      EXTRA=*)        extra_args+=(--extra-target "${line#EXTRA=}") ;;
    esac
  done <<< "$rank_out"
  say "TURN failover order: $rank_desc"

  local transport=udp
  if [[ "$mode" == tunnel ]]; then
    for lp in $local_ports; do
      if listening "$lp"; then
        die "port $lp is already in use; stop the existing tunnel first"
      fi
    done
    # Keep 3L/dual default: cut peak p95/p99 lag spikes by 50-89ms over 2L/hedged
    local tunnel_flags="${TUNNEL_FLAGS:---mp-legs 3 --uplink dual --h3-down --h3-legs 4}"
    local -a hub_flags=()
    if [[ ! -s "$RUN/eu_hubs.json" ]]; then
      hub_flags=(--hub eu-hub-05 --jur eu)
    fi
    # Default: native Rust 4x H3-QUIC UDP:443 down + 3x TCP-WS (2x ALG + 1x ORN) dual up.
    # shellcheck disable=SC2086
    relay "$QUOTA_FILE" --quota-game deadlock --listen 127.0.0.1:16113 --target "$primary_srv" "${hub_flags[@]}" "${extra_args[@]}" $tunnel_flags &
    local tpid=$!
    PIDS+=($tpid)
    for lp in $local_ports; do
      for _ in $(seq 50); do
        sleep 0.2; kill -0 "$tpid" 2>/dev/null || die "the Deadlock tunnel relay stopped, see the error above"
        listening "$lp" && break
      done
      listening "$lp" || die "the Deadlock tunnel relay did not bind 127.0.0.1:$lp within 10s"
    done
    transport=tcp
  fi
  sysctl -qw net.ipv4.tcp_slow_start_after_idle=0 || true
  if [[ $POE == 0 ]]; then
    nft delete table inet gaming_relay_dscp 2>/dev/null || true
    nft -f - <<'NFT'
table inet gaming_relay_dscp {
  chain dscp_mark {
    type filter hook output priority mangle; policy accept;
    meta nfproto ipv4 meta skuid 65534 ip dscp set ef
  }
}
NFT
  fi
  ip link del $TUN 2>/dev/null || true
  ip tuntap add dev $TUN mode tun user nobody
  ip addr add 10.77.0.2/32 dev $TUN
  ip link set $TUN mtu 1400 txqueuelen 32 multicast off up
  sysctl -qw net.ipv4.conf.$TUN.rp_filter=2
  ip route replace default dev $TUN table $TABLE
  ports="$(awk '$1=="PORTS"{print $2}' "$RUN/deadlock")"
  while ip rule del lookup $TABLE 2>/dev/null; do :; done
  while read -r cidr; do ip rule add to "$cidr" ipproto udp dport "$ports" lookup $TABLE; done < <(grep -E '^[0-9]' "$RUN/deadlock")
  install -d -m 0755 -o nobody -g nobody "$STATE_DIR"
  [[ -e "$TURN_QUOTA_FILE" ]] || install -m 0644 -o nobody -g nobody /dev/null "$TURN_QUOTA_FILE"
  chown nobody:nobody "$TURN_QUOTA_FILE"
  chmod 0644 "$TURN_QUOTA_FILE"
  (
    cd "$RUN"
    exec "${NOBODY[@]}" python3 "$RUN/udp-game-bridge.py" --tun $TUN --server "$server_list" --transport $transport --creds "$RUN/creds.json" --turn-quota-file "$TURN_QUOTA_FILE"
  ) &
  PIDS+=($!)
}

main() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      test) CMD=test ;;
      poe) DEADLOCK=0 ;;
      deadlock) POE=0 ;;
      --site) SITES="${2:?which site? e.g. --site mad}"; shift ;;
      --turn) TURN=yes ;;
      --no-turn) TURN=no ;;
      --turn-mode) TURN_MODE_OVERRIDE="${2:?expected auto|tunnel|direct}"; shift ;;
      --down) CMD=down ;;
      *) sed -n '2,8p' "${BASH_SOURCE[0]}"; exit 1 ;;
    esac
    shift
  done
  for c in python3 ping curl nft ip setpriv flock; do command -v $c >/dev/null || die "missing program: $c"; done

  if [[ $CMD == test ]]; then
    [[ $EUID -ne 0 ]] || die "run the test without sudo"
    read -r _th _tp < <(python3 - "$DIR/turn.env" <<'PY'
import pathlib, sys
host, port = "62.210.205.50", "3478"
p = pathlib.Path(sys.argv[1])
if p.is_file():
    for raw in p.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if line.startswith("TURN_SERVER="):
            val = line.split("=", 1)[1].strip().strip("'\"").split("@", 1)[0]
            if ":" in val:
                host, port = val.rsplit(":", 1)
print(host, port)
PY
)
    T="$(mktemp)"; python3 "$LIB/turn-ping.py" "$_th" "$_tp" >"$T" 2>&1 &
    python3 "$LIB/valve-relays.py" test || true
    wait; echo; echo "Plan B server ($_th:$_tp): $(cat "$T")"; rm -f "$T"
    exit 0
  fi

  [[ $EUID -eq 0 ]] || die "run with sudo"
  [[ $CMD == down ]] && { cleanup; exit 0; }

  # Prevent concurrent play.sh runs from overwriting each other's nftables / game0 / /run/game-relay
  exec 9>"$LOCK"
  flock -n 9 || die "another game-relay instance is already running (stop it with Ctrl+C first)"

  if [[ $POE == 1 ]] && listening 16112; then
    die "a relay is already running on port 16112 (this one or run-poe-ultra.sh): stop it with Ctrl+C first"
  fi

  if [[ ! -d "/lib/modules/$(uname -r)" ]] && ! grep -q '^nft_redir ' /proc/modules; then
    die "kernel was updated while running $(uname -r) (/lib/modules/$(uname -r) missing); reboot once first"
  fi

  trap cleanup EXIT
  trap 'STOPPING=1; exit 0' TERM
  trap 'STOPPING=1; exit 130' INT HUP

  install -d -m 0755 "$RUN"
  install -m 0644 "$LIB"/{poe-ws-bridge.py,udp-game-bridge.py,eu_hubs.json} "$RUN/"
  if [[ -x "$LIB/poe-h3-quic" ]]; then
    install -m 0755 "$LIB/poe-h3-quic" "$RUN/poe-h3-quic"
    install -d -m 0700 -o nobody "$RUN/h3"
    H3_ARGS=(--h3-bin "$RUN/poe-h3-quic" --h3-sock "$RUN/h3/h3.sock")
  fi

  # ---- Path of Exile
  if [[ $POE == 1 ]]; then
    token
    # shellcheck disable=SC2086
    relay "$QUOTA_FILE" --quota-game poe2 --transparent --listen 127.0.0.1:16112 $POE_FLAGS &
    PIDS+=($!)
    for _ in $(seq 50); do
      sleep 0.2; kill -0 $! 2>/dev/null || die "the PoE relay stopped, see the error above"
      listening 16112 && break
    done
    listening 16112 || die "the PoE relay did not bind 127.0.0.1:16112 within 10s"
    nft delete table inet poe_cf_ws 2>/dev/null || true
    nft -f "$LIB/poe_cf_ws.nft"
    say "Path of Exile: ready"
  fi

  # ---- Deadlock
  if [[ $DEADLOCK == 1 ]]; then
    STATE=good; WHY=""
    if [[ -z "$SITES" ]]; then
      say "Deadlock: looking for the cleanest way in (30 s)$([[ $POE == 1 ]] && echo ", PoE can be started already")"
      if "${USER_[@]}" python3 "$LIB/valve-relays.py" test && [[ -s "$LIB/valve-relays.best" ]]; then
        read -r STATE SITES < "$LIB/valve-relays.best"
      fi
    fi
    if [[ -z "$SITES" ]]; then
      say "Deadlock: could not measure Valve's sites, left as it is (direct)"
    else
      # shellcheck disable=SC2086
      python3 "$LIB/valve-relays.py" use $SITES
      if [[ $TURN == yes || ( $TURN == auto && $STATE == bad ) ]]; then
        if (umask 077; turn_login > "$RUN/creds.json"); then
          start_turn; WHY=" through the TURN server (plan B)"
        elif [[ $TURN == yes ]]; then
          die "no working TURN login: check turn.env"
        else
          WHY=", but every site is BAD right now: expect lag, or set up plan B in turn.env"
        fi
      fi
      say "Deadlock: ready via $SITES$WHY. (Re)start the game now."
    fi
  fi

  say "Running. Leave this window open while you play, Ctrl+C when done."
  while sleep 2 & wait $!; do
    [[ $STOPPING == 1 ]] && exit 0
    for p in "${PIDS[@]}"; do kill -0 "$p" 2>/dev/null || break 2; done
  done
  [[ $STOPPING == 1 ]] && exit 0
  say "a part stopped by itself, see the message above"
  exit 1
}

main "$@"
