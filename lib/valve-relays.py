#!/usr/bin/env python3
"""Pick the best way into Valve's network (Deadlock, CS2, Dota 2). Normally started by play.sh.

The game talks to a Valve relay, and Valve's own network carries it on to the match server. So a match in
Frankfurt can be entered through Madrid, if the line to Madrid is the clean one tonight.

  python3 valve-relays.py test              measure every European relay site (30 s), save the best in valve-relays.best
  sudo python3 valve-relays.py use mad      allow only these sites (several is fine: use mad par)
  sudo python3 valve-relays.py off          undo (a reboot also undoes it)
  python3 valve-relays.py turn mad          print these relays as a game file for the TURN route
"""
import concurrent.futures as cf, ipaddress, json, os, pathlib, re, subprocess, sys, time, urllib.request


def _valid_relays(relays: list[dict]) -> list[dict]:
    """Validate Steam API relay entries before interpolating into nftables or routing rules."""
    out = []
    for r in relays or []:
        if not isinstance(r, dict):
            continue
        try:
            ip = str(ipaddress.IPv4Address(str(r.get("ipv4", "")).strip()))
            pr = r.get("port_range")
            if not (isinstance(pr, (list, tuple)) and len(pr) == 2):
                continue
            lo, hi = int(pr[0]), int(pr[1])
            if not (1 <= lo <= hi <= 65535):
                continue
        except (ValueError, TypeError):
            continue
        out.append({**r, "ipv4": ip, "port_range": [lo, hi]})
    return out

APPID = 1422450  # Deadlock
URL = f"https://api.steampowered.com/ISteamApps/GetSDRConfig/v1?appid={APPID}"
HERE = pathlib.Path(__file__).resolve().parent
CACHE, LOG, BEST = (HERE / f"valve-relays.{x}" for x in ("json", "log", "best"))
BAD_LOSS, BAD_P95 = 3.0, 120.0      # a site worse than this at launch is not fit for Deadlock
EUROPE = "ams fra lhr mad par sto sto2 vie waw dfra dlhr dvie dhel dsto hel fsn".split()
def _default_gw() -> str:
    try:
        r = subprocess.run(["ip", "route", "show", "default"], capture_output=True, text=True, timeout=2)
        m = re.search(r"\bvia\s+(\d+\.\d+\.\d+\.\d+)\b", r.stdout)
        return m.group(1) if m else "1.1.1.1"
    except Exception:
        return "1.1.1.1"


COUNT, EVERY, CONTROL, TABLE = 60, 0.5, _default_gw(), "valve_relays"


def load() -> dict:
    if CACHE.exists() and time.time() - CACHE.stat().st_mtime < 3600:
        return {k: p for k, p in json.loads(CACHE.read_text())["pops"].items() if p.get("relays")}
    try:
        with urllib.request.urlopen(URL, timeout=8) as r:
            data = json.load(r)
        if os.geteuid() != 0:                       # do not leave root-owned files behind
            CACHE.write_text(json.dumps(data))
    except OSError as e:
        if not CACHE.exists():
            sys.exit(f"cannot download the relay list: {e}")
        print(f"(relay list not reachable, using the saved one: {e})", file=sys.stderr)
        data = json.loads(CACHE.read_text())
    return {k: p for k, p in data["pops"].items() if p.get("relays")}


def ping(ip: str, delay: float = 0) -> list[float]:
    time.sleep(delay)
    out = subprocess.run(["ping", "-n", "-i", str(EVERY), "-c", str(COUNT), "-W", "1", ip], capture_output=True, text=True)
    return [float(x) for x in re.findall(r"time=([\d.]+)", out.stdout)]


def test(pops: dict) -> None:
    BEST.unlink(missing_ok=True)
    # Two relays per site, twice a second, not all in step: at ~180 pings/s, 20-35% of them got lost on the way.
    jobs = [("control", CONTROL)] + [(k, r["ipv4"]) for k in EUROPE if k in pops for r in pops[k]["relays"][:2]]
    print(f"pinging {len(jobs) - 1} relays, about {COUNT * EVERY + 2:.0f} s ...", flush=True)
    with cf.ThreadPoolExecutor(len(jobs)) as ex:
        res = list(ex.map(lambda i: ping(jobs[i][1], i * EVERY / len(jobs)), range(len(jobs))))
    near = 100 * (1 - len(res[0]) / COUNT)
    jobs, res = jobs[1:], res[1:]
    rows = []
    for k in dict.fromkeys(j[0] for j in jobs):
        per = [r for j, r in zip(jobs, res) if j[0] == k]
        rtt = sorted(x for r in per for x in r)
        loss = 100 * (1 - len(rtt) / (COUNT * len(per)))
        if rtt:
            med, p95 = rtt[len(rtt) // 2], rtt[int(len(rtt) * .95)]
            rows.append((p95 + 10 * max(0, loss - 1), k, med, p95, loss))   # 1 or 2 lost pings are noise
        else:
            rows.append((1e9, k, None, None, 100.0))
    rows.sort()
    print(f"\n{'site':6}{'city':34}{'median':>8}{'p95':>8}{'loss':>8}")
    for _, k, med, p95, loss in rows:
        nums = f"{med:8.0f}{p95:8.0f}{loss:7.1f}%" if med is not None else "   no answer"
        print(f"{k:6}{pops[k]['desc'][:32]:34}{nums}")
    ok = [r for r in rows if r[2] is not None]
    if not ok:
        sys.exit("no relay answered")
    # Keep passing sites within +10 score of best; fall back to top 3 overall only when all sites fail.
    healthy = [r for r in ok if r[4] <= BAD_LOSS and r[3] <= BAD_P95]
    pool = healthy if healthy else ok
    best = [r[1] for r in pool if r[0] <= pool[0][0] + 10][:3]
    bad = not healthy
    if near > 2:
        print(f"\n! {near:.0f}% loss even to {CONTROL}, which is close by: fix Wi-Fi/router or stop downloads, then test again.")
    print(f"\nBest now: {' '.join(best)}" + ("   but even that one is BAD right now" if bad else "   (good)"))
    BEST.write_text(("bad " if bad else "good ") + " ".join(best) + "\n")
    with LOG.open("a") as f:
        f.write(time.strftime("%F %H:%M  ") + "  ".join(f"{k}={m:.0f}/{p:.0f}ms/{l:.1f}%" for _, k, m, p, l in rows if m) + "\n")


def chosen(pops: dict, names: list[str]) -> list[str]:
    bad = [n for n in names if n not in pops]
    if bad or not names:
        sys.exit(f"unknown site {bad}; choose from: {' '.join(pops)}")
    return names


def off() -> None:
    subprocess.run(["nft", "delete", "table", "inet", TABLE], stderr=subprocess.DEVNULL)


def use(pops: dict, keep: list[str]) -> None:
    allowed_rel = [r for k in keep for r in _valid_relays(pops[k]["relays"])]
    all_rel = [r for p in pops.values() for r in _valid_relays(p["relays"])]
    if not allowed_rel or not all_rel:
        sys.exit("no valid Valve relay IPs/ports after validation")
    allowed = {r["ipv4"] for r in allowed_rel}
    block = sorted({r["ipv4"] for r in all_rel} - allowed)
    lo = min(r["port_range"][0] for r in all_rel)
    hi = max(r["port_range"][1] for r in all_rel)
    off()
    rules = f"""table inet {TABLE} {{
  set other_sites {{ type ipv4_addr; elements = {{ {', '.join(block)} }} }}
  chain output {{
    type filter hook output priority 0; policy accept;
    ip daddr @other_sites udp dport {lo}-{hi} drop
  }}
}}"""
    subprocess.run(["nft", "-f", "-"], input=rules, text=True, check=True)
    print(f"only {', '.join(keep)} allowed ({len(allowed)} relays), {len(block)} others blocked")


def turn(pops: dict, keep: list[str]) -> None:
    rel = [r for k in keep for r in _valid_relays(pops[k]["relays"])]
    if not rel:
        sys.exit("no valid Valve relay IPs/ports for TURN routing")
    lo, hi = min(r["port_range"][0] for r in rel), max(r["port_range"][1] for r in rel)
    print(f"PORTS {lo}-{hi}\n# Valve relays: {' '.join(keep)}\n" + "".join(r["ipv4"] + "/32\n" for r in rel), end="")


if __name__ == "__main__":
    cmd, rest = (sys.argv[1] if len(sys.argv) > 1 else ""), sys.argv[2:]
    if cmd in ("use", "off") and os.geteuid() != 0:
        sys.exit("run with sudo")
    if cmd == "test":
        test(load())
    elif cmd == "use":
        p = load()
        use(p, chosen(p, rest))
    elif cmd == "off":
        off()
        print("all relay sites allowed again")
    elif cmd == "turn":
        p = load()
        turn(p, chosen(p, rest))
    else:
        print(__doc__)
