"""Backend controllers for Gaming Relay: config, probing, pkexec relay lifecycle, Hyprland float IPC."""

from __future__ import annotations

import collections
import concurrent.futures as cf
import json
import os
import re
import socket
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from gi.repository import GLib

APP_DIR = Path(__file__).resolve().parent
BASE_DIR = APP_DIR.parent
LOG_DIR = BASE_DIR / "logs"
CHECK_SCRIPT = BASE_DIR / "check-ping.py"
RELAY_CTL = BASE_DIR / "relay-ctl.sh"
POLKIT_RULE = Path("/etc/polkit-1/rules.d/49-gaming-relay.rules")
POLKIT_POLICY = Path("/usr/share/polkit-1/actions/com.adlane.gamingrelay.policy")
POLKIT_INSTALL = BASE_DIR / "polkit" / "install-polkit.sh"


def is_polkit_installed() -> bool:
    """Check world-readable action policy (rules.d is 0700 polkitd:root)."""
    return POLKIT_POLICY.is_file()
CONFIG_PATH = Path.home() / ".config" / "gaming-relay" / "config.json"
AUTOSTART_PATH = Path.home() / ".config" / "autostart" / "gaming-relay.desktop"
HYPR_AUTOSTART_LUA = Path.home() / ".config" / "hypr" / "config" / "autostart.lua"
_HYPR_AUTOSTART_TAG = "-- gaming-relay-autostart"
QUOTA_FILE = Path("/var/tmp/poe-relay/quota.json")
TURN_QUOTA_FILE = Path("/var/tmp/poe-relay/turn-quota.json")
TURN_FREE_GB_MONTH = 1000.0
FREE_DO_REQUESTS_DAY = 100_000.0
WS_MSGS_PER_REQUEST = 20.0
_RE_QUOTA = re.compile(r"quota~([0-9.]+)%")
ASSETS_DIR = APP_DIR / "assets"
DEFAULT_WALLPAPERS = {
    "poe2": ASSETS_DIR / "poe2-hero.jpg",
    "deadlock": ASSETS_DIR / "deadlock-noir.jpg",
}
ALT_WALLPAPERS = {
    "poe2": ("Key Art", ASSETS_DIR / "poe2-keyart.jpg"),
    "deadlock": ("Steam Lineup", ASSETS_DIR / "deadlock-hero.jpg"),
}
GAME_LOGOS = {
    "poe2": ASSETS_DIR / "poe2-logo.png",
    "deadlock": ASSETS_DIR / "deadlock-logo.png",
}
GAME_ICONS = {
    "poe2": ASSETS_DIR / "poe2-icon.jpg",
    "deadlock": ASSETS_DIR / "deadlock-icon.jpg",
}
APP_ID = "com.adlane.GamingRelay"
STEAM_APP_IDS = {"poe2": 2694490, "deadlock": 1422450}

DEFAULT_CONFIG = {
    "close_action": "tray",
    "autostart": True,
    "deadlock_mode": "auto",
    "selected_game": "poe2",
    "theme_mode": "ambient",
    "glass_style": "smoked",
    "glass_opacity": 0.76,
    "peak_alerts": True,
    "wallpapers": {"poe2": "", "deadlock": ""},
}


def launch_steam_game(game: str) -> None:
    """Launch Steam game decoupled from relay lifecycle."""
    app_id = STEAM_APP_IDS.get(game)
    if not app_id:
        return
    try:
        subprocess.Popen(
            ["xdg-open", f"steam://rungameid/{app_id}"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        pass


def resolve_wallpaper(cfg: dict, game: str) -> Path | None:
    """Resolve user custom path, bundled alt preset, or default official wallpaper."""
    val = str(cfg.get("wallpapers", {}).get(game, "") or "")
    if val in ("alt", "keyart"):
        alt = ALT_WALLPAPERS.get(game)
        if alt and alt[1].is_file():
            return alt[1]
    elif val:
        cp = Path(val)
        if cp.is_file():
            return cp
    dp = DEFAULT_WALLPAPERS.get(game)
    if dp and dp.is_file():
        return dp
    alt = ALT_WALLPAPERS.get(game)
    return alt[1] if (alt and alt[1].is_file()) else None


def load_config() -> dict:
    cfg = {
        "close_action": DEFAULT_CONFIG["close_action"],
        "autostart": DEFAULT_CONFIG["autostart"],
        "deadlock_mode": DEFAULT_CONFIG["deadlock_mode"],
        "selected_game": DEFAULT_CONFIG["selected_game"],
        "theme_mode": DEFAULT_CONFIG["theme_mode"],
        "glass_style": DEFAULT_CONFIG["glass_style"],
        "glass_opacity": DEFAULT_CONFIG["glass_opacity"],
        "peak_alerts": DEFAULT_CONFIG["peak_alerts"],
        "wallpapers": dict(DEFAULT_CONFIG["wallpapers"]),
    }
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            if raw.get("close_action") in ("tray", "quit"):
                cfg["close_action"] = raw["close_action"]
            if isinstance(raw.get("autostart"), bool):
                cfg["autostart"] = raw["autostart"]
            if isinstance(raw.get("peak_alerts"), bool):
                cfg["peak_alerts"] = raw["peak_alerts"]
            if raw.get("deadlock_mode") in ("auto", "tunnel", "pin"):
                cfg["deadlock_mode"] = raw["deadlock_mode"]
            if raw.get("selected_game") in ("poe2", "deadlock"):
                cfg["selected_game"] = raw["selected_game"]
            if raw.get("theme_mode") in ("ambient", "noctalia"):
                cfg["theme_mode"] = raw["theme_mode"]
            if raw.get("glass_style") in ("smoked", "airy"):
                cfg["glass_style"] = raw["glass_style"]
            op = raw.get("glass_opacity")
            if isinstance(op, (int, float)):
                cfg["glass_opacity"] = max(0.45, min(1.0, float(op)))
            wp = raw.get("wallpapers")
            if isinstance(wp, dict):
                for g in ("poe2", "deadlock"):
                    if isinstance(wp.get(g), str):
                        cfg["wallpapers"][g] = wp[g]
    except (OSError, ValueError):
        pass
    return cfg


def save_config(cfg: dict) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, CONFIG_PATH)


def sync_autostart(enabled: bool) -> None:
    if enabled:
        AUTOSTART_PATH.parent.mkdir(parents=True, exist_ok=True)
        AUTOSTART_PATH.write_text(
            "[Desktop Entry]\n"
            "Type=Application\n"
            "Name=Gaming Relay\n"
            "Comment=Peak-hour relay toggle for Path of Exile 2 and Deadlock\n"
            f"Exec={APP_DIR}/main.py --background\n"
            "Icon=gaming-relay\n"
            "Terminal=false\n"
            "X-GNOME-Autostart-enabled=true\n",
            encoding="utf-8",
        )
    else:
        try:
            AUTOSTART_PATH.unlink()
        except FileNotFoundError:
            pass

    if HYPR_AUTOSTART_LUA.is_file():
        old_text = HYPR_AUTOSTART_LUA.read_text(encoding="utf-8")
        lines = [ln for ln in old_text.splitlines() if _HYPR_AUTOSTART_TAG not in ln]
        if enabled:
            entry = f'    hl.exec_cmd("sleep 6 && {APP_DIR}/main.py --background") {_HYPR_AUTOSTART_TAG}'
            insert_idx = next(
                (i for i in range(len(lines) - 1, -1, -1) if lines[i].strip() == "end)"),
                None,
            )
            if insert_idx is not None:
                lines.insert(insert_idx, entry)
            else:
                lines.append(entry)
        new_text = "\n".join(lines) + "\n"
        if new_text != old_text:
            tmp = HYPR_AUTOSTART_LUA.with_suffix(".lua.tmp")
            tmp.write_text(new_text, encoding="utf-8")
            os.replace(tmp, HYPR_AUTOSTART_LUA)


def _read_quota_from_logs(today_utc: str) -> float | None:
    if not LOG_DIR.is_dir():
        return None
    best: float | None = None
    for p in LOG_DIR.glob("*.log"):
        if p.is_symlink():
            continue
        try:
            st = p.stat()
            if time.strftime("%Y-%m-%d", time.gmtime(st.st_mtime)) != today_utc:
                continue
            with p.open("rb") as fh:
                fh.seek(max(0, st.st_size - 262144))
                chunk = fh.read().decode("utf-8", errors="ignore")
        except OSError:
            continue
        for m in _RE_QUOTA.findall(chunk):
            try:
                val = float(m)
                if best is None or val > best:
                    best = val
            except ValueError:
                pass
    return max(0.0, min(100.0, best)) if best is not None else None


def _calc_cf_pct(msgs: float, dials: float) -> float:
    return max(0.0, min(100.0, 100.0 * (msgs / WS_MSGS_PER_REQUEST + dials) / FREE_DO_REQUESTS_DAY))


def read_quota_details() -> dict:
    """Return shared daily CF quota percent plus per-game split when available."""
    today_utc = time.strftime("%Y-%m-%d", time.gmtime())
    empty = {"total_pct": 0.0, "poe2_pct": None, "deadlock_pct": None, "has_split": False}
    try:
        raw = QUOTA_FILE.read_text(encoding="utf-8").strip()
        if not raw:
            return empty
        data = json.loads(raw)
        if not isinstance(data, dict):
            return empty
        file_day = data.get("utc_date") or data.get("day")
        if file_day != today_utc:
            return empty
        if "msgs" in data or "dials" in data:
            msgs = max(0.0, float(data.get("msgs", 0)))
            dials = max(0.0, float(data.get("dials", 0)))
            total_pct = _calc_cf_pct(msgs, dials)
        elif "pct" in data and isinstance(data["pct"], (int, float)):
            total_pct = max(0.0, min(100.0, float(data["pct"])))
        else:
            reqs = max(0.0, float(data.get("requests", data.get("reqs", 0))))
            total_pct = max(0.0, min(100.0, reqs / 1000.0))

        raw_bg = data.get("by_game")
        if isinstance(raw_bg, dict) and raw_bg:
            poe_entry = raw_bg.get("poe2") if isinstance(raw_bg.get("poe2"), dict) else {}
            dl_entry = raw_bg.get("deadlock") if isinstance(raw_bg.get("deadlock"), dict) else {}
            poe_pct = _calc_cf_pct(max(0.0, float(poe_entry.get("msgs", 0))), max(0.0, float(poe_entry.get("dials", 0))))
            dl_pct = _calc_cf_pct(max(0.0, float(dl_entry.get("msgs", 0))), max(0.0, float(dl_entry.get("dials", 0))))
            return {"total_pct": total_pct, "poe2_pct": poe_pct, "deadlock_pct": dl_pct, "has_split": True}
        return {"total_pct": total_pct, "poe2_pct": None, "deadlock_pct": None, "has_split": False}
    except FileNotFoundError:
        log_q = _read_quota_from_logs(today_utc)
        return {"total_pct": log_q if log_q is not None else 0.0, "poe2_pct": None, "deadlock_pct": None, "has_split": False}
    except (OSError, ValueError, TypeError):
        try:
            st = QUOTA_FILE.stat()
            if time.strftime("%Y-%m-%d", time.gmtime(st.st_mtime)) != today_utc:
                return empty
        except OSError:
            pass
        log_q = _read_quota_from_logs(today_utc)
        return {"total_pct": log_q, "poe2_pct": None, "deadlock_pct": None, "has_split": False}


def read_quota_pct() -> float | None:
    return read_quota_details()["total_pct"]


def read_turn_quota() -> dict:
    """Return estimated ExpressTURN monthly usage (decimal GB vs 1,000 GB free cap)."""
    cur_month = time.strftime("%Y-%m", time.gmtime())
    default = {"gb": 0.0, "pct": 0.0, "tx_bytes": 0, "rx_bytes": 0, "limit_gb": TURN_FREE_GB_MONTH}
    try:
        raw = TURN_QUOTA_FILE.read_text(encoding="utf-8").strip()
        if not raw:
            return default
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get("utc_month") != cur_month:
            return default
        tx_bytes = max(0, int(data.get("tx_bytes", 0)))
        rx_bytes = max(0, int(data.get("rx_bytes", 0)))
        gb = (tx_bytes + rx_bytes) / 1_000_000_000.0
        pct = max(0.0, min(100.0, (gb / TURN_FREE_GB_MONTH) * 100.0))
        return {"gb": gb, "pct": pct, "tx_bytes": tx_bytes, "rx_bytes": rx_bytes, "limit_gb": TURN_FREE_GB_MONTH}
    except (OSError, ValueError, TypeError):
        return default


def _tcp_connect_ms(host: str, port: int = 443, timeout: float = 1.2) -> float | None:
    t0 = time.monotonic()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return (time.monotonic() - t0) * 1000.0
    except OSError:
        return None


def parse_check_output(game: str, text: str, edge_ms: float | None = None) -> dict:
    """Parse check-ping.py stdout for either poe2 or deadlock."""
    res: dict = {
        "game": game,
        "decision": "UNKNOWN",
        "reason": "",
        "summary": "",
        "fibre_issue": "",
        "fibre_med": None,
        "fibre_p95": None,
        "fibre_loss": None,
        "expected_ms": None,
        "clean_sites": [],
        "targets": [],
        "raw": text.strip(),
        "ts": time.monotonic(),
    }
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("DECISION="):
            res["decision"] = s.split("=", 1)[1].strip()
        elif s.startswith("REASON="):
            res["reason"] = s.split("=", 1)[1].strip()
        elif s.startswith("CLEAN_SITES="):
            res["clean_sites"] = [x for x in s.split("=", 1)[1].strip().split() if re.fullmatch(r"[a-z]{3,5}", x)]

    pop_labels = {
        "par": "Paris",
        "fra": "Frankfurt",
        "ams": "Amsterdam",
        "mad": "Madrid",
        "waw": "Warsaw",
        "dfra": "D-Frankfurt",
        "dlhr": "D-London",
        "lhr": "London",
    }

    if game == "poe2":
        # Prefer i3D/IBM targets so clean GCP doesn't mask i3D peak collapse
        eu_stats: list[tuple[float, float, float]] = []
        all_stats: list[tuple[float, float, float]] = []
        pat = re.compile(
            r"^\s*(PoE [A-Za-z0-9 ]+?)\s+tcp:\d+\s+min=\s*([0-9]+)\s+med=\s*([0-9]+)\s+p95=\s*([0-9]+)\s+max=\s*([0-9]+)\s+jit=\s*([0-9]+)\s+loss=\s*([0-9]+)%(?:\s*\|\s*(OK|BAD.*))?"
        )
        for line in text.splitlines():
            m = pat.match(line)
            if not m:
                continue
            name = m.group(1).strip()
            short_name = name.removeprefix("PoE ").replace("FRA IBM", "Frankfurt IBM")
            tmin = float(m.group(2))
            med, p95, loss = float(m.group(3)), float(m.group(4)), float(m.group(7))
            tmax, jit = float(m.group(5)), float(m.group(6))
            status_tag = m.group(8) or ""
            res["targets"].append({
                "name": short_name,
                "min": tmin,
                "med": med,
                "p95": p95,
                "max": tmax,
                "jit": jit,
                "loss": loss,
                "ok": status_tag.startswith("OK") if status_tag else (loss == 0.0 and med < 85.0),
            })
            triple = (med, p95, loss)
            all_stats.append(triple)
            if "GCP" not in name:
                eu_stats.append(triple)
        pool = eu_stats or all_stats
        if pool:
            meds = sorted(x[0] for x in pool)
            p95s = sorted(x[1] for x in pool)
            losses = [x[2] for x in pool]
            res["fibre_med"] = meds[len(meds) // 2]
            res["fibre_p95"] = max(p95s)
            res["fibre_loss"] = max(losses)
        est = round(edge_ms + 38.0) if edge_ms is not None else 45.0
        res["expected_ms"] = res["fibre_med"] if (res["decision"] == "DIRECT" and res["fibre_med"] is not None) else est
    else:
        pat = re.compile(
            r"^\s*([a-z]{3,5})\s+min=\s*([0-9]+)\s+med=\s*([0-9]+)\s+p95=\s*([0-9]+)\s+max=\s*([0-9]+)\s+jit=\s*([0-9]+)\s+loss=\s*([0-9]+)%(?:\s*\|\s*(OK|BAD.*))?"
        )
        west_stats: list[tuple[str, float, float, float]] = []
        clean_set = set(res["clean_sites"])
        clean_meds: list[float] = []
        for line in text.splitlines():
            m = pat.match(line)
            if not m:
                continue
            site, tmin = m.group(1), float(m.group(2))
            med, p95, loss = float(m.group(3)), float(m.group(4)), float(m.group(7))
            tmax, jit = float(m.group(5)), float(m.group(6))
            status_tag = m.group(8) or ""
            res["targets"].append({
                "code": site,
                "name": pop_labels.get(site, site.upper()),
                "min": tmin,
                "med": med,
                "p95": p95,
                "max": tmax,
                "jit": jit,
                "loss": loss,
                "ok": status_tag.startswith("OK") if status_tag else (loss == 0.0 and med < 80.0),
            })
            if site in ("par", "fra", "ams", "mad", "dfra", "dlhr", "lhr"):
                west_stats.append((site, med, p95, loss))
            if site in clean_set:
                clean_meds.append(med)
        if west_stats:
            best = min(west_stats, key=lambda x: (x[3], x[1]))
            res["fibre_med"] = best[1]
            res["fibre_p95"] = best[2]
            res["fibre_loss"] = best[3]
        if res["decision"] == "DIRECT" and res["fibre_med"] is not None:
            res["expected_ms"] = res["fibre_med"]
        elif res["decision"] == "PIN" and clean_meds:
            res["expected_ms"] = min(clean_meds)
        else:
            res["expected_ms"] = 85.0

    # Concise summary (never clips mid-sentence) + short compact issue label
    dec = res["decision"]
    fmed, fp95, floss, exp = res["fibre_med"], res["fibre_p95"], res["fibre_loss"], res["expected_ms"]
    saved = int(round(fmed - exp)) if (fmed is not None and exp is not None) else 0
    if dec == "DIRECT":
        res["summary"] = "Direct Fibre is clean — no relay needed"
        res["fibre_issue"] = ""
    elif dec == "PIN":
        sites_txt = ", ".join(res["clean_sites"]) or "EU"
        res["summary"] = f"Clean POP via {sites_txt} — free Pin ready"
        res["fibre_issue"] = "unpin bad" if not floss else f"{floss:.0f}% loss"
    elif dec in ("RELAY", "TURN"):
        action = f"Relay saves ~{saved} ms" if saved >= 15 else ("Relay suggested" if dec == "RELAY" else "TURN suggested")
        if floss is not None and floss > 0 and fmed is not None:
            res["fibre_issue"] = f"{floss:.0f}% loss"
            res["summary"] = f"Fibre unstable ({fmed:.0f} ms · {floss:.0f}% loss) — {action}"
        elif fmed is not None:
            res["fibre_issue"] = f"p95 {fp95:.0f} ms" if fp95 is not None else "high ping"
            res["summary"] = f"Fibre congested ({fmed:.0f} ms) — {action}"
        else:
            res["fibre_issue"] = "unstable"
            res["summary"] = f"Direct Fibre degraded — {action}"
    else:
        res["summary"] = res["reason"] or "Run Check Internet to map routes"
        res["fibre_issue"] = ""
    return res


def run_probe_both(on_done: Callable[[dict[str, dict]], None]) -> None:
    def worker() -> None:
        def run_one(game: str) -> str:
            try:
                p = subprocess.run(
                    ["python3", str(CHECK_SCRIPT), game],
                    capture_output=True,
                    text=True,
                    timeout=35,
                )
                return (p.stdout or "") + (p.stderr or "")
            except Exception as exc:
                return f"DECISION=UNKNOWN\nREASON=probe error: {exc}\n"

        with cf.ThreadPoolExecutor(max_workers=3) as ex:
            f_poe = ex.submit(run_one, "poe2")
            f_e1 = ex.submit(_tcp_connect_ms, "172.64.150.1", 443)
            f_e2 = ex.submit(_tcp_connect_ms, "103.21.244.2", 443)
            poe_out = f_poe.result()
            edges = [x for x in (f_e1.result(), f_e2.result()) if x is not None]
            edge_ms = min(edges) if edges else None
        # Run Deadlock after PoE 2 finishes to avoid doubling ICMP/SYN bursts at the ONT/BNG.
        dl_out = run_one("deadlock")
        results = {
            "poe2": parse_check_output("poe2", poe_out, edge_ms=edge_ms),
            "deadlock": parse_check_output("deadlock", dl_out),
        }
        GLib.idle_add(on_done, results)

    threading.Thread(target=worker, daemon=True).start()


@dataclass
class RelayState:
    status: str = "off"  # off | starting | active | stopping | error
    live_ms: float | None = None
    leg2_ms: float | None = None
    route: str = ""
    edge_colo: str = ""
    quota_pct: float | None = None
    error_msg: str = ""
    log_path: str = ""
    started_ts: float = 0.0
    h3_wins: int = 0
    rebinds: int = 0
    hedges: int = 0
    lines: collections.deque = field(default_factory=lambda: collections.deque(maxlen=250))
    rtt_history: collections.deque = field(default_factory=lambda: collections.deque(maxlen=48))


_RE_LIVE_EU = re.compile(r"EU(\d+)ms")
_RE_LEG2 = re.compile(r"\bleg2=(\d+)ms")
_RE_HUB = re.compile(r"via ULTRA [^\[]*\[([^\]]+)\]")
_RE_COLO = re.compile(r"L\d+\*?\((ALG|ORN):")
_RE_H3 = re.compile(r"\bh3=(\d+)")
_RE_HEDGES = re.compile(r"\bhedges=(\d+)")
_RE_REBOUNDS = re.compile(r"\brebounds=(\d+)")
_RE_UDP_ACTIVE = re.compile(r"active=([^ ]+)")
_RE_READY_DL = re.compile(r"\[play\] Deadlock: ready(?: via ([^.]+))?")


def parse_live_line(game: str, line: str, state: RelayState) -> None:
    """Update RelayState telemetry from a single stdout line."""
    clean = re.sub(r"\x1b\[[0-9;]*m", "", line).strip()
    if not clean:
        return
    state.lines.append(clean)

    if game == "poe2" and "[ok] Bound 127.0.0.1:16112" in clean:
        if state.status == "starting":
            state.status = "active"
            state.started_ts = time.monotonic()
    elif game == "deadlock":
        md = _RE_READY_DL.search(clean)
        if md:
            if state.status == "starting":
                state.status = "active"
                state.started_ts = time.monotonic()
            if md.group(1) and not state.route:
                state.route = md.group(1).strip()

    eus = [int(x) for x in _RE_LIVE_EU.findall(clean)]
    if eus:
        best_eu = float(min(eus))
        state.live_ms = best_eu
        state.rtt_history.append(best_eu)

    ml2 = _RE_LEG2.search(clean)
    if ml2:
        state.leg2_ms = float(ml2.group(1))

    mh = _RE_HUB.search(clean)
    if mh:
        state.route = mh.group(1)

    mc = _RE_COLO.findall(clean)
    if mc:
        state.edge_colo = mc[0]

    mq = _RE_QUOTA.search(clean)
    if mq:
        state.quota_pct = float(mq.group(1))

    m3 = _RE_H3.search(clean)
    if m3:
        state.h3_wins = int(m3.group(1))
    mg = _RE_HEDGES.search(clean)
    if mg:
        state.hedges = int(mg.group(1))
    mr = _RE_REBOUNDS.search(clean)
    if mr:
        state.rebinds = int(mr.group(1))

    mu = _RE_UDP_ACTIVE.search(clean)
    if mu:
        state.route = mu.group(1)


class RelayController:
    """Manages one relay instance (poe2 or deadlock) through pkexec relay-ctl.sh."""

    def __init__(self, game: str, on_update: Callable[[str], None]) -> None:
        self.game = game
        self.on_update = on_update
        self.state = RelayState(quota_pct=read_quota_pct())
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._log_file = None

    @property
    def is_running(self) -> bool:
        return self.state.status in ("starting", "active")

    @property
    def is_busy(self) -> bool:
        return self.state.status in ("starting", "stopping")

    def start(self, deadlock_mode: str = "auto", clean_sites: list[str] | None = None, probe_decision: str = "") -> None:
        with self._lock:
            if self._proc is not None:
                return
            sites = [s for s in (clean_sites or []) if re.fullmatch(r"[a-z]{3,5}", s)]
            if self.game == "poe2":
                cmd = ["pkexec", str(RELAY_CTL), "poe"]
            elif deadlock_mode == "pin" or (deadlock_mode == "auto" and probe_decision == "PIN" and sites):
                cmd = ["pkexec", str(RELAY_CTL), "deadlock-pin", *(sites or ["ams", "par", "fra", "mad"])]
            elif deadlock_mode == "tunnel":
                cmd = ["pkexec", str(RELAY_CTL), "deadlock-tunnel"]
            else:
                cmd = ["pkexec", str(RELAY_CTL), "deadlock-auto"]

            self.state.status = "starting"
            self.state.error_msg = ""
            self.state.live_ms = None
            self.state.leg2_ms = None
            self.state.route = ""
            self.state.edge_colo = ""
            self.state.started_ts = 0.0
            self.state.h3_wins = 0
            self.state.rebinds = 0
            self.state.hedges = 0
            self.state.lines.clear()
            self.state.rtt_history.clear()

            LOG_DIR.mkdir(parents=True, exist_ok=True)
            ts = time.strftime("%Y-%m-%d_%H-%M-%S")
            log_path = LOG_DIR / f"{self.game}-{ts}.log"
            self.state.log_path = str(log_path)
            latest = LOG_DIR / f"latest-{self.game}.log"
            try:
                tmp_link = LOG_DIR / f".latest-{self.game}.{os.getpid()}"
                tmp_link.symlink_to(log_path)
                os.replace(tmp_link, latest)
            except OSError:
                pass
            try:
                self._log_file = open(log_path, "a", encoding="utf-8", buffering=1)
                self._log_file.write(f"=== {self.game} GUI session started {time.strftime('%Y-%m-%dT%H:%M:%S%z')} ===\n")
            except OSError:
                self._log_file = None

            try:
                self._proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                )
            except OSError as exc:
                self.state.status = "error"
                self.state.error_msg = str(exc)
                self._close_log()
                self._emit()
                return

        self._emit()
        threading.Thread(target=self._reader_loop, args=(self._proc,), daemon=True).start()

    def stop(self, on_stopped: Callable[[], None] | None = None) -> None:
        with self._lock:
            proc = self._proc
            if proc is None:
                if on_stopped:
                    GLib.idle_add(on_stopped)
                return
            if self.state.status != "stopping":
                self.state.status = "stopping"
                self._emit()

        def do_stop() -> None:
            try:
                if proc.stdin is not None:
                    proc.stdin.write("stop\n")
                    proc.stdin.flush()
                    proc.stdin.close()
            except OSError:
                pass
            try:
                proc.wait(timeout=4.0)
            except subprocess.TimeoutExpired:
                try:
                    proc.terminate()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    pass
            if on_stopped:
                GLib.idle_add(on_stopped)

        threading.Thread(target=do_stop, daemon=True).start()

    def _close_log(self) -> None:
        if self._log_file is not None:
            try:
                self._log_file.close()
            except OSError:
                pass
            self._log_file = None

    def _emit(self) -> None:
        GLib.idle_add(self.on_update, self.game)

    def _reader_loop(self, proc: subprocess.Popen) -> None:
        assert proc.stdout is not None
        last_notify = 0.0
        for raw in proc.stdout:
            if self._log_file is not None:
                try:
                    self._log_file.write(raw)
                except OSError:
                    pass
            prev_status = self.state.status
            parse_live_line(self.game, raw, self.state)
            now = time.monotonic()
            if self.state.status != prev_status or now - last_notify >= 0.2:
                last_notify = now
                self._emit()

        rc = proc.wait()
        self._close_log()
        with self._lock:
            was_stopping = self.state.status == "stopping"
            self._proc = None
            self.state.started_ts = 0.0
            self.state.h3_wins = 0
            self.state.rebinds = 0
            self.state.hedges = 0
            if was_stopping or rc in (0, 130, 126, 127):
                # 126/127 commonly returned when user cancels the polkit prompt
                if not was_stopping and rc == 126:
                    self.state.error_msg = "Authentication cancelled"
                self.state.status = "off"
                self.state.live_ms = None
            else:
                tail = list(self.state.lines)[-1] if self.state.lines else f"exit code {rc}"
                self.state.error_msg = tail[:120]
                self.state.status = "error"
                self.state.live_ms = None
        self._emit()


class HyprlandFloatWatcher:
    """Listens to Hyprland .socket2.sock for live float/tile toggles with zero polling."""

    def __init__(self, app_class: str, on_float_changed: Callable[[bool, str], None]) -> None:
        self.app_class = app_class
        self.on_float_changed = on_float_changed
        self.addr: str = ""
        self._stop = threading.Event()
        self._sig = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "")
        self._sock_path = (
            Path(os.environ.get("XDG_RUNTIME_DIR", "")) / "hypr" / self._sig / ".socket2.sock"
            if self._sig
            else None
        )

    @property
    def available(self) -> bool:
        return bool(self._sock_path and self._sock_path.exists())

    def query_window_state(self) -> tuple[str, bool] | None:
        if not self._sig:
            return None
        try:
            p = subprocess.run(["hyprctl", "clients", "-j"], capture_output=True, text=True, timeout=1.5)
            clients = json.loads(p.stdout)
            for c in clients:
                if c.get("class") == self.app_class or c.get("initialClass") == self.app_class:
                    addr = str(c.get("address", "")).lower().removeprefix("0x")
                    return addr, bool(c.get("floating", False))
        except Exception:
            pass
        return None

    def ensure_compact_rule(self, w: int = 540, h: int = 340) -> None:
        if not self._sig:
            return
        want = f"{int(w)}x{int(h)}"
        cls_pat = "^" + re.escape(self.app_class) + "$"
        cls_lua = cls_pat.replace("\\", "\\\\")
        lua = (
            f'if _G.__gr_compact_lock_size ~= "{want}" then '
            'if _G.__gr_compact_lock and _G.__gr_compact_lock.set_enabled then '
            '_G.__gr_compact_lock:set_enabled(false) end '
            '_G.__gr_compact_lock = hl.window_rule({ '
            f'name = "gaming-relay-compact-lock-{want}", '
            f'match = {{ class = "{cls_lua}", float = true }}, '
            f'min_size = {{ {int(w)}, {int(h)} }}, '
            f'max_size = {{ {int(w)}, {int(h)} }}, '
            'persistent_size = false, '
            '}) '
            f'_G.__gr_compact_lock_size = "{want}" end'
        )
        try:
            subprocess.Popen(
                ["hyprctl", "eval", lua],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            pass

    def snap_size(self, addr: str = "", w: int = 540, h: int = 340) -> None:
        if not self._sig:
            return
        lua = (
            'for _, win in ipairs(hl.get_windows() or {}) do '
            f'if win.class == "{self.app_class}" then '
            f'hl.dispatch(hl.dsp.window.resize({{ x = {int(w)}, y = {int(h)}, relative = false, window = win }})) '
            'break end end'
        )
        try:
            subprocess.Popen(
                ["hyprctl", "eval", lua],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            pass

    def toggle_floating(self, addr: str = "") -> None:
        if not self._sig:
            return
        lua = (
            'for _, w in ipairs(hl.get_windows() or {}) do '
            f'if w.class == "{self.app_class}" then '
            'hl.dispatch(hl.dsp.window.float({ action = "toggle", window = w })) '
            'break end end'
        )
        try:
            subprocess.Popen(
                ["hyprctl", "eval", lua],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            pass

    def start(self) -> None:
        if not self.available:
            return
        self.ensure_compact_rule()
        threading.Thread(target=self._run, daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        assert self._sock_path is not None
        while not self._stop.is_set():
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                    s.settimeout(2.0)
                    s.connect(str(self._sock_path))
                    buf = ""
                    while not self._stop.is_set():
                        try:
                            chunk = s.recv(4096)
                        except socket.timeout:
                            continue
                        if not chunk:
                            break
                        buf += chunk.decode("utf-8", errors="replace")
                        while "\n" in buf:
                            line, buf = buf.split("\n", 1)
                            self._handle_line(line)
            except OSError:
                time.sleep(2.0)

    def _handle_line(self, line: str) -> None:
        if line.startswith("openwindow>>"):
            parts = line[12:].split(",", 3)
            if len(parts) >= 3 and parts[2] == self.app_class:
                self.addr = parts[0].lower().removeprefix("0x")
                st = self.query_window_state()
                if st:
                    self.addr = st[0]
                    GLib.idle_add(self.on_float_changed, st[1], self.addr)
        elif line.startswith("changefloatingmode>>"):
            parts = line[20:].split(",", 1)
            if len(parts) == 2:
                ev_addr = parts[0].lower().removeprefix("0x")
                if not self.addr:
                    st = self.query_window_state()
                    if st:
                        self.addr = st[0]
                if ev_addr == self.addr:
                    is_float = parts[1].strip() == "1"
                    GLib.idle_add(self.on_float_changed, is_float, self.addr)
        elif line.startswith("closewindow>>"):
            ev_addr = line[13:].strip().lower().removeprefix("0x")
            if ev_addr == self.addr:
                self.addr = ""


def force_reset_fibre(on_done: Callable[[bool, str], None]) -> None:
    """Tear down any leftover nftables/TUN rules via allowlisted relay-ctl.sh."""
    def worker() -> None:
        ok = True
        msgs: list[str] = []
        for action in ("down-poe", "down-deadlock"):
            try:
                p = subprocess.run(
                    ["pkexec", str(RELAY_CTL), action],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                if p.returncode != 0:
                    ok = False
                    err = (p.stderr or p.stdout or f"exit {p.returncode}").strip().splitlines()[-1]
                    msgs.append(f"{action}: {err[:60]}")
            except Exception as exc:
                ok = False
                msgs.append(f"{action}: {exc}")
        summary = "Direct Fibre restored cleanly" if ok else "; ".join(msgs)
        GLib.idle_add(on_done, ok, summary)

    threading.Thread(target=worker, daemon=True).start()
