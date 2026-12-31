#!/usr/bin/env python3
"""Two-phase EU + Western-EU Durable Object colo farmer for Exp 1 ULTRA v3.3.

Phase 1 (jur=eu):
  Uses Cloudflare Free-Plan SQLite Durable Objects with jurisdiction("eu")
  (which bans UK/LHR) to discover and bookmark the fastest FRA and MXP hubs.

Phase 2 (jur=none&do=weur):
  Probes Western-EU hinted hubs, strictly discarding any LHR hits, to discover
  MAD and MRS hubs for Paris i3D PoE instances (146.247.x).

Finally sends a 1-time &pin=1 storage write to each winning hub so Cloudflare
anchors the DO in that colo across maintenance evictions, and saves eu_hubs.json.
"""

import argparse
import concurrent.futures
import json
import os
import pathlib
import socket
import ssl
import sys
import time
import urllib.parse

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
TOKEN_FILE = SCRIPT_DIR.parent / ".token" if (SCRIPT_DIR.parent / ".token").exists() else SCRIPT_DIR / ".token"
OUT_FILE = SCRIPT_DIR / "eu_hubs.json"
def _load_default_worker() -> str:
    env_url = os.environ.get("WORKER_URL", "").strip()
    if env_url:
        return env_url
    env_file = SCRIPT_DIR.parent / "worker.env"
    if env_file.is_file():
        for raw in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == "WORKER_URL":
                val = v.strip().strip('"').strip("'")
                if val:
                    return val
    return ""


DEFAULT_WORKER = _load_default_worker()
FALLBACK_EDGES = [
    "172.64.150.1",
    "172.64.150.2",
    "103.21.244.2",
    "104.18.32.7",
    "162.159.132.1",
    "162.159.131.1",
    "103.21.244.1",
]

FRA_TARGET = ("158.177.118.101", 443)
MIL_TARGET = ("109.200.198.83", 21360)
PAR_TARGET = ("146.247.75.92", 21360)


def https_get_json_pinned(
    host: str,
    edge_ip: str,
    path_query: str,
    token: str,
    timeout: float = 8.0,
) -> tuple[int, dict, float]:
    """Perform HTTPS GET pinned to `edge_ip` while preserving TLS SNI and Host header."""
    ctx = ssl.create_default_context()
    raw = socket.create_connection((edge_ip, 443), timeout=timeout)
    try:
        raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        tls = ctx.wrap_socket(raw, server_hostname=host)
        tls.settimeout(timeout)
        req = (
            f"GET {path_query} HTTP/1.1\r\n"
            f"Host: {host}\r\n"
            f"Authorization: Bearer {token}\r\n"
            f"Connection: close\r\n"
            f"User-Agent: farm-eu-hubs/3.3\r\n\r\n"
        ).encode("ascii")
        t_req = time.monotonic()
        tls.sendall(req)
        chunks = []
        while True:
            buf = tls.recv(8192)
            if not buf:
                break
            chunks.append(buf)
        req_rtt_ms = (time.monotonic() - t_req) * 1000.0
        resp = b"".join(chunks)
        tls.close()
    finally:
        try:
            raw.close()
        except OSError:
            pass

    head, _, body = resp.partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n", 1)[0].decode("iso-8859-1", errors="replace")
    parts = status_line.split(" ", 2)
    status = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0
    if b"transfer-encoding: chunked" in head.lower():
        out = bytearray()
        i = 0
        while i < len(body):
            j = body.find(b"\r\n", i)
            if j == -1:
                break
            sz = int(body[i:j].split(b";", 1)[0], 16)
            if sz == 0:
                break
            out.extend(body[j + 2 : j + 2 + sz])
            i = j + 2 + sz + 2
        body = bytes(out)
    data = json.loads(body.decode("utf-8", errors="replace")) if body else {}
    return status, data, req_rtt_ms


def pick_best_edge(host: str, edges: list[str], timeout: float = 3.0) -> str:
    ctx = ssl.create_default_context()
    best_ip = edges[0]
    best_ms = 99999.0
    for ip in edges:
        t0 = time.monotonic()
        try:
            s = socket.create_connection((ip, 443), timeout=timeout)
            tls = ctx.wrap_socket(s, server_hostname=host)
            tls.sendall(
                f"GET /health HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode("ascii")
            )
            data = tls.recv(1024)
            tls.close()
            ms = (time.monotonic() - t0) * 1000.0
            if b"200" in data.split(b"\r\n", 1)[0] and b"ALG" in data and ms < best_ms:
                best_ms = ms
                best_ip = ip
            elif b"200" in data.split(b"\r\n", 1)[0] and ms < best_ms:
                best_ms = ms
                best_ip = ip
        except Exception:
            continue
    return best_ip


def build_colo_query(
    hub: str,
    jur: str,
    do_hint: str | None = None,
    probe_target: tuple[str, int] | None = None,
    pin: bool = False,
) -> str:
    params: dict[str, str] = {"hub": hub, "jur": jur}
    # CRITICAL: NEVER pass `do` (locationHint) together with jur=eu!
    if do_hint and jur != "eu":
        params["do"] = do_hint
    if probe_target is not None:
        params["probe_host"] = probe_target[0]
        params["probe_port"] = str(probe_target[1])
    if pin:
        params["pin"] = "1"
    return "/colo?" + urllib.parse.urlencode(params)


def main() -> int:
    ap = argparse.ArgumentParser(description="Two-phase EU + Western-EU Cloudflare DO hub farmer for PoE")
    ap.add_argument("--worker-url", default=DEFAULT_WORKER, help="wss://<your-worker>.workers.dev (or set worker.env)")
    ap.add_argument("--count", type=int, default=20, help="Phase 1 (jur=eu) candidate count")
    ap.add_argument("--prefix", default="eu-hub", help="Phase 1 DO hub name prefix")
    ap.add_argument("--jur", default="eu", help="Phase 1 DO jurisdiction (default: eu)")
    ap.add_argument("--weur-count", type=int, default=20, help="Phase 2 (jur=none&do=weur) candidate count")
    ap.add_argument("--weur-prefix", default="weur-hub", help="Phase 2 DO hub name prefix")
    ap.add_argument("--edge-ip", default="", help="Override ALG edge IP")
    ap.add_argument("--out", default=str(OUT_FILE))
    args = ap.parse_args()

    if not TOKEN_FILE.exists():
        print(f"Error: missing token file at {TOKEN_FILE}", file=sys.stderr)
        return 2
    token = TOKEN_FILE.read_text().strip()
    host = urllib.parse.urlparse(args.worker_url).hostname
    if not host:
        print(f"Error: invalid worker URL {args.worker_url}", file=sys.stderr)
        return 2

    edge_ip = args.edge_ip or pick_best_edge(host, FALLBACK_EDGES)
    print("=== Two-Phase EU + Western-EU Durable Object Colo Farmer (ULTRA v3.3) ===")
    print(f"Worker : {host}")
    print(f"Edge IP: {edge_ip}")

    # ------------------------------------------------------------------
    # Phase 1: jur=eu (FRA, MXP, etc. — LHR strictly banned by jur=eu)
    # ------------------------------------------------------------------
    print(
        f"\n[Phase 1] Probing {args.count} jur={args.jur} hubs ({args.prefix}-01..{args.count:02d}) "
        f"-> FRA {FRA_TARGET[0]}:{FRA_TARGET[1]} ...",
        flush=True,
    )
    eu_names = [f"{args.prefix}-{i:02d}" for i in range(1, args.count + 1)]
    eu_results: list[dict] = []

    def probe_eu_hub(name: str) -> dict:
        pq = build_colo_query(name, jur=args.jur, probe_target=FRA_TARGET)
        try:
            st1, d1, _ = https_get_json_pinned(host, edge_ip, pq, token, timeout=10.0)
            if st1 != 200 or not d1.get("ok"):
                return {"hub": name, "error": f"HTTP {st1}: {d1}"}
            st2, d2, rtt_ms = https_get_json_pinned(host, edge_ip, pq, token, timeout=8.0)
            if st2 != 200 or not d2.get("ok"):
                return {"hub": name, "error": f"HTTP {st2}: {d2}"}
            fra_ms = d2.get("probeMs")
            return {
                "hub": name,
                "doColo": d2.get("doColo") or "?",
                "edgeColo": d2.get("edgeColo") or "?",
                "jur": args.jur,
                "do": None,
                "alg_to_do_ms": round(rtt_ms, 1),
                "fra_probe_ms": fra_ms,
                "fra_tries": d2.get("probeTries"),
                "mil_probe_ms": None,
                "par_probe_ms": None,
                "fra_score": round(rtt_ms * 0.5 + (float(fra_ms) if fra_ms is not None else 200.0), 1),
            }
        except Exception as exc:
            return {"hub": name, "error": str(exc)}

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
        for r in ex.map(probe_eu_hub, eu_names):
            eu_results.append(r)
            if "error" in r:
                print(f"  {r['hub']:12s}  ERR  {r['error']}", flush=True)
            else:
                print(
                    f"  {r['hub']:12s}  colo={r['doColo']:4s} (via {r['edgeColo']})  "
                    f"alg_do_req={r['alg_to_do_ms']:5.1f}ms  fra_tcp={str(r['fra_probe_ms']):>4s}ms  "
                    f"score={r['fra_score']:5.1f}",
                    flush=True,
                )

    eu_ok = [r for r in eu_results if "error" not in r and r["doColo"] != "LHR"]
    eu_lhr_hits = [r for r in eu_results if "error" not in r and r["doColo"] == "LHR"]
    if not eu_ok:
        print("\nERROR: 0 healthy Phase-1 EU hubs discovered!", file=sys.stderr)
        return 1
    if args.jur == "eu" and eu_lhr_hits:
        print(f"\nWARNING: {len(eu_lhr_hits)} Phase-1 hub(s) landed in LHR despite jur=eu!", file=sys.stderr)

    eu_best_by_colo: dict[str, dict] = {}
    for r in sorted(eu_ok, key=lambda x: x["fra_score"]):
        c = r["doColo"]
        if c not in eu_best_by_colo:
            eu_best_by_colo[c] = r

    print(
        f"\n--- Phase 1 unique EU colos: {sorted(eu_best_by_colo.keys())} "
        f"(LHR banned: {len(eu_lhr_hits) == 0}) ---",
        flush=True,
    )
    # Probe Milan (109.200.198.83:21360) and Paris (146.247.75.92:21360) on top unique EU colos
    for colo, r in sorted(eu_best_by_colo.items(), key=lambda kv: kv[1]["fra_score"]):
        for label, tgt, field in (
            ("mil", MIL_TARGET, "mil_probe_ms"),
            ("par", PAR_TARGET, "par_probe_ms"),
        ):
            pq = build_colo_query(r["hub"], jur=args.jur, probe_target=tgt)
            try:
                st, d, rtt_ms = https_get_json_pinned(host, edge_ip, pq, token, timeout=6.0)
                if st == 200 and d.get("ok"):
                    r[field] = d.get("probeMs")
                    r["alg_to_do_ms"] = round(min(r["alg_to_do_ms"], rtt_ms), 1)
            except Exception:
                pass
        print(
            f"  {colo:4s} -> {r['hub']:12s}  alg_do={r['alg_to_do_ms']:5.1f}ms  "
            f"fra={str(r['fra_probe_ms']):>4s}ms  mil={str(r['mil_probe_ms']):>4s}ms  "
            f"par={str(r['par_probe_ms']):>4s}ms",
            flush=True,
        )

    # ------------------------------------------------------------------
    # Phase 2: jur=none&do=weur (discover MAD/MRS for Paris; discard LHR!)
    # ------------------------------------------------------------------
    weur_ok: list[dict] = []
    weur_lhr_discarded = 0
    weur_best_by_colo: dict[str, dict] = {}

    if args.weur_count > 0:
        print(
            f"\n[Phase 2] Probing {args.weur_count} jur=none&do=weur hubs "
            f"({args.weur_prefix}-01..{args.weur_count:02d}) -> PAR {PAR_TARGET[0]}:{PAR_TARGET[1]} "
            f"(discarding LHR) ...",
            flush=True,
        )
        weur_names = [f"{args.weur_prefix}-{i:02d}" for i in range(1, args.weur_count + 1)]

        def probe_weur_hub(name: str) -> dict:
            pq = build_colo_query(name, jur="none", do_hint="weur", probe_target=PAR_TARGET)
            try:
                st1, d1, _ = https_get_json_pinned(host, edge_ip, pq, token, timeout=10.0)
                if st1 != 200 or not d1.get("ok"):
                    return {"hub": name, "error": f"HTTP {st1}: {d1}"}
                colo1 = d1.get("doColo") or "?"
                if colo1 == "LHR":
                    return {"hub": name, "doColo": "LHR", "discarded": True}
                st2, d2, rtt_ms = https_get_json_pinned(host, edge_ip, pq, token, timeout=8.0)
                if st2 != 200 or not d2.get("ok"):
                    return {"hub": name, "error": f"HTTP {st2}: {d2}"}
                colo2 = d2.get("doColo") or colo1
                if colo2 == "LHR":
                    return {"hub": name, "doColo": "LHR", "discarded": True}
                par_ms = d2.get("probeMs")
                return {
                    "hub": name,
                    "doColo": colo2,
                    "edgeColo": d2.get("edgeColo") or "?",
                    "jur": "none",
                    "do": "weur",
                    "alg_to_do_ms": round(rtt_ms, 1),
                    "par_probe_ms": par_ms,
                    "par_tries": d2.get("probeTries"),
                    "mil_probe_ms": None,
                    "fra_probe_ms": None,
                    "par_score": round(rtt_ms * 0.5 + (float(par_ms) if par_ms is not None else 200.0), 1),
                }
            except Exception as exc:
                return {"hub": name, "error": str(exc)}

        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
            for r in ex.map(probe_weur_hub, weur_names):
                if r.get("discarded"):
                    weur_lhr_discarded += 1
                    print(f"  {r['hub']:12s}  colo=LHR  DISCARDED", flush=True)
                elif "error" in r:
                    print(f"  {r['hub']:12s}  ERR  {r['error']}", flush=True)
                else:
                    weur_ok.append(r)
                    print(
                        f"  {r['hub']:12s}  colo={r['doColo']:4s} (via {r['edgeColo']})  "
                        f"alg_do_req={r['alg_to_do_ms']:5.1f}ms  par_tcp={str(r['par_probe_ms']):>4s}ms  "
                        f"score={r['par_score']:5.1f}",
                        flush=True,
                    )

        for r in sorted(weur_ok, key=lambda x: x["par_score"]):
            c = r["doColo"]
            if c not in weur_best_by_colo:
                weur_best_by_colo[c] = r

        print(
            f"\n--- Phase 2 unique non-LHR weur colos: {sorted(weur_best_by_colo.keys())} "
            f"(LHR discarded: {weur_lhr_discarded}) ---",
            flush=True,
        )
        # Also cross-probe Milan & Frankfurt on top Phase-2 non-LHR colos
        for colo, r in sorted(weur_best_by_colo.items(), key=lambda kv: kv[1]["par_score"]):
            for tgt, field in ((MIL_TARGET, "mil_probe_ms"), (FRA_TARGET, "fra_probe_ms")):
                pq = build_colo_query(r["hub"], jur="none", do_hint="weur", probe_target=tgt)
                try:
                    st, d, rtt_ms = https_get_json_pinned(host, edge_ip, pq, token, timeout=6.0)
                    if st == 200 and d.get("ok"):
                        r[field] = d.get("probeMs")
                        r["alg_to_do_ms"] = round(min(r["alg_to_do_ms"], rtt_ms), 1)
                except Exception:
                    pass
            print(
                f"  {colo:4s} -> {r['hub']:12s}  alg_do={r['alg_to_do_ms']:5.1f}ms  "
                f"par={str(r['par_probe_ms']):>4s}ms  mil={str(r['mil_probe_ms']):>4s}ms  "
                f"fra={str(r['fra_probe_ms']):>4s}ms",
                flush=True,
            )

    # ------------------------------------------------------------------
    # Select best pinned hub per PoE region
    # ------------------------------------------------------------------
    fra_candidates = sorted(eu_ok, key=lambda x: (x["fra_score"], x["alg_to_do_ms"]))
    best_fra = fra_candidates[0]

    mil_pool = [r for r in eu_best_by_colo.values() if r.get("mil_probe_ms") is not None]
    if mil_pool:
        def mil_key(x: dict) -> float:
            bonus = -10.0 if x["doColo"] in ("MXP", "MRS") else 0.0
            return x["alg_to_do_ms"] * 0.5 + float(x["mil_probe_ms"]) + bonus
        best_mil = sorted(mil_pool, key=mil_key)[0]
    else:
        mxp_mrs = [r for r in fra_candidates if r["doColo"] in ("MXP", "MRS")]
        best_mil = mxp_mrs[0] if mxp_mrs else best_fra

    # Paris / Western-EU hub: prefer Phase 2 MAD/MRS/CDG (jur=none, do=weur) with lowest ALG->DO + DO->PAR
    par_weur_pool = [r for r in weur_ok if r.get("par_probe_ms") is not None]
    par_eu_pool = [r for r in eu_best_by_colo.values() if r.get("par_probe_ms") is not None]
    if par_weur_pool:
        def par_key(x: dict) -> float:
            bonus = -8.0 if x["doColo"] in ("MRS", "CDG", "MAD") else 0.0
            return x["alg_to_do_ms"] * 0.5 + float(x["par_probe_ms"]) + bonus
        best_par = sorted(par_weur_pool, key=par_key)[0]
    elif weur_ok:
        best_par = sorted(weur_ok, key=lambda x: x["alg_to_do_ms"])[0]
    elif par_eu_pool:
        best_par = sorted(par_eu_pool, key=lambda x: x["alg_to_do_ms"] * 0.5 + float(x["par_probe_ms"]))[0]
    else:
        best_par = best_fra

    best_default = sorted(
        eu_ok,
        key=lambda x: x["alg_to_do_ms"] * 0.5 + float(x["fra_probe_ms"] if x["fra_probe_ms"] is not None else 100.0),
    )[0]

    # ------------------------------------------------------------------
    # Anchor winning hubs with 1-time &pin=1 storage write
    # ------------------------------------------------------------------
    print("\n--- Pinning winning hubs (&pin=1) ---", flush=True)
    pinned_status: dict[tuple[str, str, str | None], bool] = {}
    best_mad = weur_best_by_colo.get("MAD")
    pin_targets = [
        ("fra", best_fra),
        ("mil", best_mil),
        ("par", best_par),
        ("default", best_default),
    ]
    if best_mad is not None:
        pin_targets.append(("mad", best_mad))
    for slot_name, rec in pin_targets:
        key = (rec["hub"], rec["jur"], rec.get("do"))
        if key not in pinned_status:
            pq = build_colo_query(rec["hub"], jur=rec["jur"], do_hint=rec.get("do"), pin=True)
            is_pinned = False
            try:
                st, d, _ = https_get_json_pinned(host, edge_ip, pq, token, timeout=8.0)
                is_pinned = bool(st == 200 and d.get("pinned"))
            except Exception:
                is_pinned = False
            pinned_status[key] = is_pinned
        print(
            f"  {slot_name:7s} -> {rec['hub']:12s} ({rec['doColo']:3s}) jur={rec['jur']} "
            f"do={rec.get('do')} pinned={pinned_status[key]}",
            flush=True,
        )

    def make_slot_entry(rec: dict, probe_field: str) -> dict:
        entry = {
            "hub": rec["hub"],
            "colo": rec["doColo"],
            "jur": rec["jur"],
            "alg_to_do_ms": rec["alg_to_do_ms"],
            probe_field: rec.get(probe_field),
            "pinned": pinned_status.get((rec["hub"], rec["jur"], rec.get("do")), False),
        }
        if rec["jur"] != "eu" and rec.get("do"):
            entry["do"] = rec["do"]
        return entry

    all_unique_colos = sorted(set(eu_best_by_colo.keys()) | set(weur_best_by_colo.keys()))
    hubs_map = {
        "fra": make_slot_entry(best_fra, "fra_probe_ms"),
        "mil": make_slot_entry(best_mil, "mil_probe_ms"),
        "par": make_slot_entry(best_par, "par_probe_ms"),
        "default": make_slot_entry(best_default, "fra_probe_ms"),
    }
    if best_mad is not None:
        hubs_map["mad"] = make_slot_entry(best_mad, "par_probe_ms")
    payload = {
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "worker_url": args.worker_url,
        "jur": args.jur,
        "edge_ip_used": edge_ip,
        "lhr_count": len(eu_lhr_hits),
        "weur_lhr_discarded": weur_lhr_discarded,
        "unique_colos": all_unique_colos,
        "hubs": hubs_map,
        "all_hubs": eu_ok,
        "weur_hubs": weur_ok,
    }
    out_path = pathlib.Path(args.out)
    out_path.write_text(json.dumps(payload, indent=2) + "\n")
    print(f"\n=== Saved {out_path} ===")
    print(f"  FRA hub     : {best_fra['hub']} ({best_fra['doColo']}) jur={best_fra['jur']} alg_do={best_fra['alg_to_do_ms']}ms fra={best_fra['fra_probe_ms']}ms")
    print(f"  MIL/GCP hub : {best_mil['hub']} ({best_mil['doColo']}) jur={best_mil['jur']} alg_do={best_mil['alg_to_do_ms']}ms mil={best_mil.get('mil_probe_ms')}ms")
    print(f"  PAR/WEUR hub: {best_par['hub']} ({best_par['doColo']}) jur={best_par['jur']} do={best_par.get('do')} alg_do={best_par['alg_to_do_ms']}ms par={best_par.get('par_probe_ms')}ms")
    print(f"  DEFAULT hub : {best_default['hub']} ({best_default['doColo']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
