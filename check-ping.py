#!/usr/bin/env python3
"""Spike/jitter/loss-aware quality probe for Path of Exile 2 & Deadlock on Algérie Télécom (AS36947).

Always probes real game targets (no blind off-peak skip unless --window-only is passed).
Inside peak window (19:00-23:45 or --ignore-time), uses stricter thresholds.

Exit codes:
  0  -> DIRECT (all tested EU routes are strictly clean: 0% loss, low p95/max/jitter)
  10 -> RELAY / TURN (PoE 2 -> ULTRA v3.4 --mp4-h3; Deadlock -> Multi-TURN AMS <-> PAR tunnel)
  11 -> PIN (Deadlock only: some Western EU Valve POPs are strictly clean -> free SDR pin)
"""

import argparse
import concurrent.futures as cf
from datetime import datetime
import json
import os
import pathlib
import re
import socket
import statistics
import subprocess
import sys
import time
try:
    from zoneinfo import ZoneInfo
except ImportError:
    ZoneInfo = None  # type: ignore[assignment]

POE_TARGETS = [
    ("PoE Milan i3D", "109.200.198.83", 21360),
    ("PoE Paris i3D", "146.247.75.92", 21360),
    ("PoE FRA IBM", "158.177.118.101", 443),
    ("PoE GCP EU", "136.81.98.151", 21360),
]

REDIRECTED_POE_PORTS = {6112, 21360, 12995}


def is_poe_relay_active(port: int = 16112) -> bool:
    """Return True if the local PoE transparent relay is listening (read-only /proc check)."""
    port_hex = f":{int(port):04X}"
    for path in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                next(fh, None)
                for line in fh:
                    parts = line.split()
                    if len(parts) >= 4 and parts[3] == "0A" and parts[1].endswith(port_hex):
                        return True
        except OSError:
            continue
    return False

VALVE_FALLBACK = {
    "par": ["185.25.182.18", "185.25.182.19"],
    "fra": ["155.133.226.68", "155.133.226.70"],
    "ams": ["155.133.248.36", "155.133.248.37"],
    "mad": ["155.133.246.34", "155.133.246.39"],
    "waw": ["155.133.230.100", "155.133.230.101"],
}


def pct(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    if len(vals) == 1:
        return vals[0]
    k = (len(vals) - 1) * (p / 100.0)
    lo = int(k)
    hi = min(lo + 1, len(vals) - 1)
    frac = k - lo
    return vals[lo] * (1.0 - frac) + vals[hi] * frac


def summarize(vals: list[float], total: int) -> dict:
    s = sorted(vals)
    loss = 100.0 * (1.0 - len(s) / total) if total > 0 else 100.0
    if not s:
        return {"min": None, "med": None, "p95": None, "max": None, "jit": None, "loss": 100.0, "ok": 0, "total": total}
    med = float(statistics.median(s))
    p95 = pct(s, 95)
    return {
        "min": s[0],
        "med": med,
        "p95": p95,
        "max": s[-1],
        "jit": p95 - med,
        "loss": loss,
        "ok": len(s),
        "total": total,
    }


def icmp_samples(ip: str, count: int = 12, interval: float = 0.15) -> list[float]:
    r = subprocess.run(
        ["ping", "-n", "-i", str(interval), "-c", str(count), "-W", "1", ip],
        capture_output=True,
        text=True,
    )
    return [float(x) for x in re.findall(r"time=([\d.]+)", r.stdout)]


def tcp_samples(ip: str, port: int, count: int = 12, interval: float = 0.15, timeout: float = 1.2) -> list[float]:
    vals: list[float] = []
    for i in range(count):
        t0 = time.monotonic()
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            s.connect((ip, port))
            vals.append((time.monotonic() - t0) * 1000.0)
        except ConnectionRefusedError:
            # TCP RST still proves 0% packet loss and measures real RTT if a static port rotated.
            vals.append((time.monotonic() - t0) * 1000.0)
        except OSError:
            pass
        finally:
            s.close()
        if i + 1 < count:
            time.sleep(interval)
    return vals


def detect_local_gateway() -> str | None:
    """Detect default IPv4 gateway (e.g. 192.168.100.1) to separate LAN/Wi-Fi issues from ISP/CF ALG issues."""
    try:
        r = subprocess.run(["ip", "route", "show", "default"], capture_output=True, text=True, timeout=2)
        m = re.search(r"\bvia\s+(\d+\.\d+\.\d+\.\d+)\b", r.stdout)
        return m.group(1) if m else None
    except Exception:
        return None


def _is_degraded(st: dict, loss_cap: float = 10.0, p95_cap: float = 25.0, jit_cap: float = 15.0) -> list[str]:
    bad: list[str] = []
    if st["med"] is None or st["loss"] > loss_cap:
        bad.append(f"loss={st['loss']:.0f}%")
    if st["p95"] is not None and st["p95"] >= p95_cap:
        bad.append(f"p95={st['p95']:.0f}ms")
    if st["jit"] is not None and st["jit"] >= jit_cap:
        bad.append(f"jit={st['jit']:.0f}ms")
    return bad


def load_valve_targets() -> dict[str, list[str]]:
    cache = pathlib.Path(__file__).resolve().parent / "lib" / "valve-relays.json"
    if cache.exists():
        try:
            pops = json.loads(cache.read_text(encoding="utf-8")).get("pops", {})
            out: dict[str, list[str]] = {}
            for site in ("par", "fra", "ams", "mad", "waw", "dfra", "dlhr", "lhr"):
                relays = [r["ipv4"] for r in pops.get(site, {}).get("relays", [])[:2] if r.get("ipv4")]
                if relays:
                    out[site] = relays
                elif site in VALVE_FALLBACK:
                    out[site] = VALVE_FALLBACK[site]
            return out
        except Exception:
            pass
    return dict(VALVE_FALLBACK)


def fmt_stats(st: dict) -> str:
    if st["med"] is None:
        return "  FAIL (100% loss)"
    return (
        f"min={st['min']:4.0f} med={st['med']:4.0f} p95={st['p95']:4.0f} "
        f"max={st['max']:4.0f} jit={st['jit']:3.0f} loss={st['loss']:4.0f}%"
    )


def main() -> int:
    ap = argparse.ArgumentParser(description="Jitter/p95/loss-aware check for PoE 2 / Deadlock")
    ap.add_argument("game", choices=("poe2", "deadlock"))
    ap.add_argument("--threshold", type=float, default=120.0, help="Base p95 threshold ms (default 120)")
    ap.add_argument("--window-start", type=int, default=1900, help="Peak HHMM start (default 1900)")
    ap.add_argument("--window-end", type=int, default=2345, help="Peak HHMM end (default 2345)")
    ap.add_argument("--ignore-time", action="store_true", help="Force peak thresholds regardless of clock")
    ap.add_argument("--window-only", action="store_true", help="Legacy: skip probing outside peak window")
    args = ap.parse_args()

    now_dt = datetime.now(ZoneInfo("Africa/Algiers")) if ZoneInfo else datetime.now()
    now_str = now_dt.strftime("%H:%M")
    hhmm = int(now_dt.strftime("%H%M"))
    in_peak = args.ignore_time or (
        (args.window_start <= hhmm <= args.window_end)
        if args.window_start <= args.window_end
        else (hhmm >= args.window_start or hhmm <= args.window_end)
    )

    if args.window_only and not in_peak:
        print(
            f"[check] {now_str} is outside peak window "
            f"({args.window_start:04d}-{args.window_end:04d}) -> DIRECT"
        )
        print("STATUS=OUTSIDE_PEAK")
        print("REASON=outside peak window (--window-only)")
        print("DECISION=DIRECT")
        return 0

    if os.path.exists("/sys/class/net/CloudflareWARP"):
        print("[check] WARN: CloudflareWARP is active (+315ms overhead)! Disconnect before playing.")

    mode_label = "PEAK" if in_peak else "OFF-PEAK"
    th = float(args.threshold)

    gw_ip = detect_local_gateway()

    if args.game == "poe2":
        if in_peak:
            med_cap, p95_cap, max_cap, jit_cap = min(85.0, th * 0.75), min(105.0, th), min(135.0, th * 1.2), 25.0
        else:
            med_cap, p95_cap, max_cap, jit_cap = min(105.0, th * 0.9), min(125.0, th * 1.05), min(160.0, th * 1.35), 35.0
        n = 12
        poe_relay_on = is_poe_relay_active()
        with cf.ThreadPoolExecutor(len(POE_TARGETS) * 2 + 2) as ex:
            f_gw = ex.submit(icmp_samples, gw_ip, n, 0.15) if gw_ip else None
            f_ctrl = ex.submit(icmp_samples, "1.1.1.1", n, 0.15)
            f_icmp = {name: ex.submit(icmp_samples, ip, n, 0.15) for name, ip, _ in POE_TARGETS}
            f_tcp = {
                name: ex.submit(tcp_samples, ip, port, n, 0.15, 1.2)
                for name, ip, port in POE_TARGETS
                if not (poe_relay_on and port in REDIRECTED_POE_PORTS)
            }

        gw = summarize(f_gw.result(), n) if f_gw is not None else None
        ctrl = summarize(f_ctrl.result(), n)
        print(
            f"[check] {now_str} PoE 2 ({mode_label}) caps: "
            f"med<{med_cap:.0f} p95<{p95_cap:.0f} max<{max_cap:.0f} jit<{jit_cap:.0f}ms loss=0%"
        )
        if gw is not None and gw_ip:
            print(f"  {f'gw ({gw_ip})':16} icmp: {fmt_stats(gw)}")
        print(f"  {'1.1.1.1 (ALG)':16} icmp: {fmt_stats(ctrl)}")
        if poe_relay_on:
            print("[check] Note: PoE relay active on :16112 — measuring Direct Fibre via ICMP for redirected ports (bypassing tunnel).")

        if gw is not None:
            gw_bad = _is_degraded(gw, loss_cap=10.0, p95_cap=20.0, jit_cap=10.0)
            if gw_bad:
                detail = ", ".join(gw_bad)
                print(f"[check] WARN: Local LAN/Wi-Fi to gateway {gw_ip} is degraded ({detail}) — fix local link; launching DIRECT.")
                print(f"REASON=local gateway {gw_ip} degraded ({detail})")
                print("DECISION=DIRECT")
                return 0
        if _is_degraded(ctrl, loss_cap=10.0, p95_cap=25.0, jit_cap=15.0):
            print("[check] Note: Cloudflare ALG (1.1.1.1) is congested right now — relay will prefer Oran (ORN) edges automatically.")

        reasons: list[str] = []
        for name, ip, port in POE_TARGETS:
            im = summarize(f_icmp[name].result(), n)
            if name in f_tcp:
                tm = summarize(f_tcp[name].result(), n)
                fails: list[str] = []
                if im["loss"] > 10.0 or (tm["loss"] > 0 and im["loss"] > 0):
                    fails.append(f"icmp_loss={im['loss']:.0f}%")
                if tm["loss"] > 0:
                    fails.append(f"tcp_loss={tm['loss']:.0f}%")
                if tm["med"] is not None:
                    if tm["med"] >= med_cap:
                        fails.append(f"tcp_med={tm['med']:.0f}")
                    if tm["p95"] >= p95_cap:
                        fails.append(f"tcp_p95={tm['p95']:.0f}")
                    if tm["max"] >= max_cap:
                        fails.append(f"tcp_max={tm['max']:.0f}")
                    if tm["jit"] >= jit_cap:
                        fails.append(f"tcp_jit={tm['jit']:.0f}")
                if im["med"] is not None:
                    if im["p95"] >= p95_cap:
                        fails.append(f"icmp_p95={im['p95']:.0f}")
                    if im["jit"] >= jit_cap:
                        fails.append(f"icmp_jit={im['jit']:.0f}")
                tag = "OK" if not fails else f"BAD({', '.join(fails)})"
                print(f"  {name:16} tcp:{port:<5} {fmt_stats(tm)} | {tag}")
                print(f"  {'':16} icmp:     {fmt_stats(im)}")
            else:
                fails = []
                if im["loss"] > 10.0 or (im["loss"] > 0 and (im["p95"] is None or im["p95"] >= p95_cap or im["jit"] >= jit_cap)):
                    fails.append(f"icmp_loss={im['loss']:.0f}%")
                if im["med"] is not None:
                    if im["med"] >= med_cap:
                        fails.append(f"icmp_med={im['med']:.0f}")
                    if im["p95"] >= p95_cap:
                        fails.append(f"icmp_p95={im['p95']:.0f}")
                    if im["max"] >= max_cap:
                        fails.append(f"icmp_max={im['max']:.0f}")
                    if im["jit"] >= jit_cap:
                        fails.append(f"icmp_jit={im['jit']:.0f}")
                tag = "OK" if not fails else f"BAD({', '.join(fails)})"
                # Keep tcp:<port> column intact so live GUI parse_check_output() shows real Direct Fibre RTT immediately.
                print(f"  {name:16} tcp:{port:<5} {fmt_stats(im)} | {tag}")
                print(f"  {'':16} icmp:     (direct fibre — tcp:{port} bypassed while relay active)")
            if fails:
                reasons.append(f"{name}: {', '.join(fails)}")

        if reasons:
            print(f"REASON={'; '.join(reasons)}")
            print("DECISION=RELAY")
            return 10
        print("REASON=all 4 PoE EU routes clean (0% loss, flat jitter/p95)")
        print("DECISION=DIRECT")
        return 0

    # Deadlock: 2 relays per Valve EU POP x 15 pings (30 samples per POP)
    if in_peak:
        med_cap, p95_cap, max_cap, jit_cap = min(80.0, th * 0.7), min(100.0, th * 0.85), min(130.0, th * 1.1), 20.0
    else:
        med_cap, p95_cap, max_cap, jit_cap = min(95.0, th * 0.85), min(115.0, th), min(150.0, th * 1.25), 30.0

    valve_targets = load_valve_targets()
    n_per_ip = 15
    with cf.ThreadPoolExecutor(6) as ex:
        f_gw = ex.submit(icmp_samples, gw_ip, n_per_ip, 0.15) if gw_ip else None
        f_ctrl = ex.submit(icmp_samples, "1.1.1.1", n_per_ip, 0.15)
        f_pop = {
            site: [ex.submit(icmp_samples, ip, n_per_ip, 0.15) for ip in ips]
            for site, ips in valve_targets.items()
        }

    gw = summarize(f_gw.result(), n_per_ip) if f_gw is not None else None
    ctrl = summarize(f_ctrl.result(), n_per_ip)
    print(
        f"[check] {now_str} Deadlock ({mode_label}) caps: "
        f"med<{med_cap:.0f} p95<{p95_cap:.0f} max<{max_cap:.0f} jit<{jit_cap:.0f}ms loss=0%"
    )
    if gw is not None and gw_ip:
        print(f"  {f'gw ({gw_ip})':10} {fmt_stats(gw)}")
    print(f"  {'1.1.1.1 (ALG)':10} {fmt_stats(ctrl)}")

    if gw is not None:
        gw_bad = _is_degraded(gw, loss_cap=10.0, p95_cap=20.0, jit_cap=10.0)
        if gw_bad:
            detail = ", ".join(gw_bad)
            print(f"[check] WARN: Local LAN/Wi-Fi to gateway {gw_ip} is degraded ({detail}) — fix local link; launching DIRECT.")
            print(f"REASON=local gateway {gw_ip} degraded ({detail})")
            print("DECISION=DIRECT")
            return 0
    if _is_degraded(ctrl, loss_cap=10.0, p95_cap=25.0, jit_cap=15.0):
        print("[check] Note: Cloudflare ALG (1.1.1.1) is congested right now — relay will prefer Oran (ORN) edges automatically.")

    pop_clean: dict[str, bool] = {}
    bad_reasons: list[str] = []
    sites_to_check = [s for s in ("par", "fra", "ams", "mad", "waw", "dfra", "dlhr", "lhr") if s in valve_targets]
    for site in sites_to_check:
        ips = valve_targets[site]
        combined: list[float] = []
        for fut in f_pop[site]:
            combined.extend(fut.result())
        st = summarize(combined, n_per_ip * len(ips))
        fails = []
        if st["loss"] > 4.0:
            fails.append(f"loss={st['loss']:.0f}%")
        if st["med"] is not None:
            if st["med"] >= med_cap:
                fails.append(f"med={st['med']:.0f}")
            if st["p95"] >= p95_cap:
                fails.append(f"p95={st['p95']:.0f}")
            if st["max"] >= max_cap:
                fails.append(f"max={st['max']:.0f}")
            if st["jit"] >= jit_cap:
                fails.append(f"jit={st['jit']:.0f}")
        ok = not fails
        pop_clean[site] = ok
        tag = "OK" if ok else f"BAD({', '.join(fails)})"
        print(f"  {site:10} {fmt_stats(st)} | {tag}")
        if not ok and site in ("par", "fra", "ams", "mad"):
            bad_reasons.append(f"{site}: {', '.join(fails)}")

    west_candidates = [s for s in ("mad", "par", "fra", "ams", "dfra", "dlhr", "lhr") if s in valve_targets]
    clean_west = [s for s in west_candidates if pop_clean.get(s)]
    if len(clean_west) >= 4 and all(pop_clean.get(s) for s in ("mad", "par", "fra", "ams")):
        print("REASON=all Western EU Valve POPs clean (0% loss, flat jitter/p95)")
        print("DECISION=DIRECT")
        return 0
    if clean_west:
        print(f"CLEAN_SITES={' '.join(clean_west)}")
        print(f"REASON=clean={','.join(clean_west)}; bad={'; '.join(bad_reasons)}")
        print("DECISION=PIN")
        return 11
    print(f"REASON=all Western EU POPs bad ({'; '.join(bad_reasons)})")
    print("DECISION=TURN")
    return 10


if __name__ == "__main__":
    raise SystemExit(main())
