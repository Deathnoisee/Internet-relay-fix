#!/usr/bin/env python3
"""Zero-dependency Python 3 asyncio TCP-to-WSS bridge — Exp 1 ULTRA v3.3.

Key ULTRA v3.3 upgrades:
  - Smart EU + Western-EU pinned DO hubs (eu_hubs.json: FRA, MXP, PAR via MAD/MRS; bans UK/LHR)
  - Hybrid HTTP/3 QUIC (UDP:443) downlink with staggered make-before-break rotation, 410 stop & backoff
  - End-to-end 1/s DO pings carrying client RX ACK (workerd-safe shedding) + cumulative upExpectedSeq ACK
  - Downlink rx_buf HoL gap watchdog + uplink unacked stall watchdog + x-do-oldest-seq gap detection
  - Graceful direct Fibre TCP fallback on relay outage / 429 exhaustion
  - Zero-DO-quota EdgePoolScorer (HTTP 200 gate + live H3 /health reachability) + TLS 1.3 resumption
  - Non-blocking async old_slot teardown + trigger-aware quality gate + 2x ALG consistency
"""

import argparse
import asyncio
import base64
import collections
import fcntl
import hashlib
import json
import os
import pathlib
import signal
import socket
import ssl
import statistics
import struct
import sys
import time
import urllib.parse

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
SO_ORIGINAL_DST = 80
BUF_SIZE = 32768

ALG_FAST_IPS = [
    "162.159.131.1",
    "104.18.32.7",
    "103.21.244.2",
    "103.21.244.1",
    "162.159.132.1",
]
ORN_PARACHUTE_IP = "172.64.150.1"
ORN_IPS = {"172.64.150.1", "172.64.150.2"}
# Live-verified HTTP/3 QUIC (UDP:443) unbuffered streaming pool (162.159.131.1 timed out on H3)
H3_CLEAN_IPS = [
    "103.21.244.2",
    "104.18.32.7",
    "103.21.244.1",
    "172.64.150.1",
    "172.64.150.2",
    "172.64.152.1",
    "172.64.149.1",
    "162.159.140.1",
]
DEFAULT_CLEAN_IPS = [
    "162.159.131.1",
    "104.18.32.7",
    "103.21.244.2",
    "172.64.150.1",
    "172.64.150.2",
    "172.64.152.1",
    "172.64.149.1",
    "162.159.140.1",
    "103.21.244.1",
    "162.159.132.1",
]

TCP_CONGESTION = getattr(socket, "TCP_CONGESTION", 13)
TCP_INFO = getattr(socket, "TCP_INFO", 11)
TCP_USER_TIMEOUT = getattr(socket, "TCP_USER_TIMEOUT", 18)
TCP_NOTSENT_LOWAT = getattr(socket, "TCP_NOTSENT_LOWAT", 25)
DSCP_EF_TOS = 0xB8  # DSCP 46 (Expedited Forwarding)
MP_FRAME_KA = 0xFFFFFFFD
MP_FRAME_PING = 0xFFFFFFFE
MP_FRAME_EOF = 0xFFFFFFFF

# Verified x86_64 CachyOS 7.3.9 struct tcp_info offsets (sizeof=280)
_TI_CA_STATE = 1
_TI_UNACKED = 24
_TI_RTT = 68
_TI_RTTVAR = 72
_TI_TOTAL_RETRANS = 100
_TI_MIN_RTT = 148
_TI_RCV_OOOPACK = 224

TX_RING_FRAMES = 4096
RX_BUF_MAX_FRAMES = 4096
FREE_DO_REQUESTS_DAY = 100_000
WS_MSGS_PER_REQUEST = 20


class QuotaMeter:
    """Persisted estimate of Durable Object requests used since 00:00 UTC (flock-merged across processes)."""

    def __init__(self, state_path: str | None = None) -> None:
        self.state_path: str | None = state_path
        self.game: str = ""
        self.utc_date: str = time.strftime("%Y-%m-%d", time.gmtime())
        self.msgs: int = 0
        self.dials: int = 0
        self._delta_msgs: int = 0
        self._delta_dials: int = 0
        self._warned_pcts: set[int] = set()
        self._last_flush: float = 0.0
        self._dirty: bool = False

    def configure(self, state_path: str | None, game: str = "") -> None:
        self.state_path = state_path or None
        self.game = (game or "").strip().lower()
        self._delta_msgs = 0
        self._delta_dials = 0
        self._warned_pcts.clear()
        if not self.state_path:
            return
        today = time.strftime("%Y-%m-%d", time.gmtime())
        self.utc_date = today
        try:
            raw = pathlib.Path(self.state_path).read_text(encoding="utf-8").strip()
            if not raw:
                return
            data = json.loads(raw)
            if isinstance(data, dict) and data.get("utc_date") == today:
                self.msgs = max(0, int(data.get("msgs", 0)))
                self.dials = max(0, int(data.get("dials", 0)))
        except (OSError, ValueError, TypeError):
            pass

    def _roll_day(self) -> None:
        today = time.strftime("%Y-%m-%d", time.gmtime())
        if today != self.utc_date:
            self.utc_date = today
            self.msgs = 0
            self.dials = 0
            self._delta_msgs = 0
            self._delta_dials = 0
            self._warned_pcts.clear()
            self._dirty = True

    def _maybe_warn(self) -> None:
        pct = self.fraction() * 100.0
        for thresh, msg in (
            (75, "approaching limit — consider switching to hedged if playing longer"),
            (90, "stepping uplink down to hedged"),
            (98, "nearing Cloudflare free daily limit!"),
        ):
            if pct >= thresh and thresh not in self._warned_pcts:
                self._warned_pcts.add(thresh)
                print(f"[quota] WARN: ~{pct:.1f}% of daily free DO quota used ({msg})", flush=True)

    def add(self, msgs: int = 0, dials: int = 0) -> None:
        if not msgs and not dials:
            return
        self._roll_day()
        self.msgs += msgs
        self.dials += dials
        self._delta_msgs += msgs
        self._delta_dials += dials
        self._dirty = True
        self._maybe_warn()
        now = time.monotonic()
        if self.state_path and (now - self._last_flush) >= 10.0:
            self.flush()

    def flush(self) -> None:
        if not self.state_path:
            return
        self._roll_day()
        if not self._dirty and pathlib.Path(self.state_path).exists():
            return
        lock_path = f"{self.state_path}.lock"
        lock_fd: int | None = None
        tmp_path = f"{self.state_path}.tmp.{os.getpid()}"
        try:
            try:
                lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
            except OSError:
                lock_fd = None

            disk_msgs = 0
            disk_dials = 0
            disk_by_game: dict[str, dict[str, int]] = {}
            try:
                raw = pathlib.Path(self.state_path).read_text(encoding="utf-8").strip()
                if raw:
                    data = json.loads(raw)
                    if isinstance(data, dict) and data.get("utc_date") == self.utc_date:
                        disk_msgs = max(0, int(data.get("msgs", 0)))
                        disk_dials = max(0, int(data.get("dials", 0)))
                        raw_bg = data.get("by_game")
                        if isinstance(raw_bg, dict):
                            for g, v in raw_bg.items():
                                if isinstance(g, str) and isinstance(v, dict):
                                    g_key = g.strip().lower()
                                    if g_key:
                                        disk_by_game[g_key] = {
                                            "msgs": max(0, int(v.get("msgs", 0))),
                                            "dials": max(0, int(v.get("dials", 0))),
                                        }
            except (OSError, ValueError, TypeError):
                pass

            merged_msgs = max(self.msgs, disk_msgs + self._delta_msgs) if lock_fd is None else (disk_msgs + self._delta_msgs)
            merged_dials = max(self.dials, disk_dials + self._delta_dials) if lock_fd is None else (disk_dials + self._delta_dials)
            if self.game:
                cur = disk_by_game.get(self.game, {"msgs": 0, "dials": 0})
                cur["msgs"] += self._delta_msgs
                cur["dials"] += self._delta_dials
                disk_by_game[self.game] = cur
            payload_obj: dict[str, object] = {
                "utc_date": self.utc_date,
                "msgs": merged_msgs,
                "dials": merged_dials,
            }
            if disk_by_game:
                payload_obj["by_game"] = disk_by_game
            payload = json.dumps(payload_obj)
            pathlib.Path(tmp_path).write_text(payload, encoding="utf-8")
            os.chmod(tmp_path, 0o644)
            os.replace(tmp_path, self.state_path)
            self.msgs = merged_msgs
            self.dials = merged_dials
            self._delta_msgs = 0
            self._delta_dials = 0
            self._last_flush = time.monotonic()
            self._dirty = False
            self._maybe_warn()
        except OSError:
            try:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
            except OSError:
                pass
        finally:
            if lock_fd is not None:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    os.close(lock_fd)
                except OSError:
                    pass

    def fraction(self) -> float:
        self._roll_day()
        return (self.msgs / WS_MSGS_PER_REQUEST + self.dials) / FREE_DO_REQUESTS_DAY


QUOTA = QuotaMeter()

_MASK_BUF = bytearray()
_MASK_OFF = 0


def parse_hostport(val: str) -> tuple[str, int]:
    if ":" not in val:
        raise ValueError(f"Expected HOST:PORT, got {val!r}")
    host, port_s = val.rsplit(":", 1)
    host = host.strip("[]")
    port = int(port_s)
    if not (1 <= port <= 65535):
        raise ValueError(f"Invalid port: {port}")
    return host, port


def get_original_dst(sock: socket.socket) -> tuple[str, int]:
    raw = sock.getsockopt(socket.SOL_IP, SO_ORIGINAL_DST, 16)
    _, port, addr_bytes = struct.unpack("!HH4s8x", raw)
    return socket.inet_ntoa(addr_bytes), port


def set_nodelay(sock: socket.socket | None) -> None:
    if sock is None:
        return
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass


def set_keepalive(sock: socket.socket | None) -> None:
    if sock is None:
        return
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        if hasattr(socket, "TCP_KEEPIDLE"):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 20)
        if hasattr(socket, "TCP_KEEPINTVL"):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 10)
        if hasattr(socket, "TCP_KEEPCNT"):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)
    except OSError:
        pass


def next_mask4() -> bytes:
    global _MASK_BUF, _MASK_OFF
    if _MASK_OFF + 4 > len(_MASK_BUF):
        _MASK_BUF = bytearray(os.urandom(4096))
        _MASK_OFF = 0
    m = bytes(_MASK_BUF[_MASK_OFF : _MASK_OFF + 4])
    _MASK_OFF += 4
    return m


def set_congestion_control(sock: socket.socket | None, cc: str = "bbr") -> None:
    if sock is None or not cc or cc == "default":
        return
    try:
        sock.setsockopt(socket.IPPROTO_TCP, TCP_CONGESTION, cc.encode("ascii"))
    except OSError:
        pass


def set_quickack(sock: socket.socket | None) -> None:
    if sock is None or not hasattr(socket, "TCP_QUICKACK"):
        return
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_QUICKACK, 1)
    except OSError:
        pass


def tune_gaming_socket(
    sock: socket.socket | None,
    cc: str = "bbr",
    dscp: bool = True,
    keepalive: bool = True,
) -> None:
    """Apply all verified unprivileged Linux low-latency gaming socket options.

    Note: NEVER set TCP_FASTOPEN_CONNECT here — it makes connect() return 0
    synchronously before any SYN leaves eno1, destroying ECMP source-port racing!
    """
    if sock is None:
        return
    set_nodelay(sock)
    set_congestion_control(sock, cc)
    if dscp:
        try:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, DSCP_EF_TOS)
        except OSError:
            pass
    try:
        sock.setsockopt(socket.IPPROTO_TCP, TCP_NOTSENT_LOWAT, 16384)
    except OSError:
        pass
    try:
        sock.setsockopt(socket.IPPROTO_TCP, TCP_USER_TIMEOUT, 8000)
    except OSError:
        pass
    if hasattr(socket, "SO_PRIORITY"):
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_PRIORITY, 6)
        except OSError:
            pass
    if keepalive:
        set_keepalive(sock)
    set_quickack(sock)


def read_tcp_info(
    sock: socket.socket | None,
) -> tuple[int, int, float, float, int, int, float] | None:
    """Read Linux kernel TCP_INFO (unprivileged, ~1 us).

    Returns (ca_state, unacked, rtt_ms, rttvar_ms, total_retrans, rcv_ooopack, min_rtt_ms).
    """
    if sock is None:
        return None
    try:
        raw = sock.getsockopt(socket.IPPROTO_TCP, TCP_INFO, 256)
    except OSError:
        return None
    if len(raw) < _TI_RCV_OOOPACK + 4:
        return None
    ca_state = struct.unpack_from("B", raw, _TI_CA_STATE)[0]
    unacked = struct.unpack_from("I", raw, _TI_UNACKED)[0]
    rtt_ms = struct.unpack_from("I", raw, _TI_RTT)[0] / 1000.0
    rttvar_ms = struct.unpack_from("I", raw, _TI_RTTVAR)[0] / 1000.0
    total_retrans = struct.unpack_from("I", raw, _TI_TOTAL_RETRANS)[0]
    min_rtt_ms = struct.unpack_from("I", raw, _TI_MIN_RTT)[0] / 1000.0
    rcv_ooopack = struct.unpack_from("I", raw, _TI_RCV_OOOPACK)[0]
    return (ca_state, unacked, rtt_ms, rttvar_ms, total_retrans, rcv_ooopack, min_rtt_ms)


def close_with_rst(sock: socket.socket | None) -> None:
    if sock is None:
        return
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


class ResumingSSLContext(ssl.SSLContext):
    """SSLContext subclass caching TLS 1.3 SSLSession tickets across asyncio wrap_bio() calls."""

    def __new__(cls, protocol: int = ssl.PROTOCOL_TLS_CLIENT):
        return super().__new__(cls, protocol)

    def __init__(self, protocol: int = ssl.PROTOCOL_TLS_CLIENT):
        # SSLContext.__init__ takes no extra args in CPython; configure defaults here.
        self._cached_sessions: dict[str, ssl.SSLSession] = {}
        self.load_default_certs()
        self.check_hostname = True
        self.verify_mode = ssl.CERT_REQUIRED

    def cache_session(self, hostname: str | None, session: ssl.SSLSession | None) -> None:
        if hostname and session is not None and getattr(session, "has_ticket", True):
            self._cached_sessions[hostname] = session

    def wrap_bio(
        self,
        incoming: ssl.MemoryBIO,
        outgoing: ssl.MemoryBIO,
        server_side: bool = False,
        server_hostname: str | None = None,
        session: ssl.SSLSession | None = None,
    ) -> ssl.SSLObject:
        if session is None and not server_side and server_hostname:
            session = self._cached_sessions.get(server_hostname)
        return super().wrap_bio(
            incoming,
            outgoing,
            server_side=server_side,
            server_hostname=server_hostname,
            session=session,
        )


_SSL_CTX_BY_COLO: dict[str, ResumingSSLContext] = {}


def get_shared_ssl_ctx(colo: str | None = None) -> ResumingSSLContext:
    key = (colo or "default").upper()
    ctx = _SSL_CTX_BY_COLO.get(key)
    if ctx is None:
        ctx = ResumingSSLContext(ssl.PROTOCOL_TLS_CLIENT)
        _SSL_CTX_BY_COLO[key] = ctx
    return ctx


def load_hubs_config(hubs_file: str | None) -> dict | None:
    if not hubs_file:
        default_path = pathlib.Path(__file__).resolve().parent / "eu_hubs.json"
        if default_path.exists():
            hubs_file = str(default_path)
        else:
            return None
    p = pathlib.Path(hubs_file)
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text())
        if isinstance(data, dict) and isinstance(data.get("hubs"), dict):
            return data
    except Exception as exc:
        print(f"[!] Failed to load hubs file {hubs_file}: {exc}", file=sys.stderr, flush=True)
    return None


def parse_extra_target(val: str) -> tuple[str, int, str, int, str | None]:
    """Parse LISTEN_HOST:PORT=TARGET_HOST:PORT[@SLOT]."""
    if "=" not in val:
        raise ValueError(f"invalid --extra-target {val!r}: expected LISTEN=TARGET[@SLOT]")
    lhs, rhs = val.split("=", 1)
    lhost, lport = parse_hostport(lhs.strip())
    slot: str | None = None
    if "@" in rhs:
        rhs, slot_raw = rhs.rsplit("@", 1)
        slot = slot_raw.strip().lower() or None
    thost, tport = parse_hostport(rhs.strip())
    return lhost, lport, thost, tport, slot


HUB_CITY_PENALTY_MS: dict[str, dict[str, float]] = {
    "mil": {"mil": 0.0, "fra": 12.0, "par": 20.0, "mad": 24.0},
    "fra": {"fra": 0.0, "mil": 16.0, "par": 18.0, "mad": 24.0},
    "par": {"par": 0.0, "fra": 14.0, "mad": 18.0, "mil": 22.0},
    "mad": {"mad": 0.0, "par": 16.0, "fra": 24.0, "mil": 28.0},
    "default": {"fra": 0.0, "par": 15.0, "mil": 15.0, "mad": 20.0},
}


def select_hub_for_target(
    target_host: str,
    hubs_cfg: dict | None,
    override_hub: str | None = None,
    override_jur: str | None = None,
    override_do: str | None = None,
    override_hub_slot: str | None = None,
    hub_monitor: "HubHealthMonitor | None" = None,
) -> tuple[str | None, str | None, str | None, str | None]:
    """Select pinned EU / Western-EU DO hub for a game/TURN server IP.

    Returns (hub_name, jur, label_colo, do_hint).
    Explicit jur="none" or "" is preserved without falling back to "eu".
    When override_hub_slot is set (e.g. from --extra-target ...@par), it takes priority
    over global --hub/--jur so multi-target listeners can pin distinct regional hubs.
    """
    if override_hub_slot and hubs_cfg:
        hubs = hubs_cfg.get("hubs", {})
        entry = hubs.get(override_hub_slot) or hubs.get("default") or hubs.get("fra")
        if hub_monitor is not None:
            res = hub_monitor.pick_healthy_slot(override_hub_slot, hubs_cfg, target_host=target_host)
            if res is not None:
                _, entry = res
        if isinstance(entry, dict) and entry.get("hub"):
            raw_jur = entry["jur"] if "jur" in entry else hubs_cfg.get("jur", "eu")
            jur_val = str(raw_jur).strip().lower() if raw_jur is not None else ""
            if jur_val in ("", "none"):
                jur_out = "none" if jur_val == "none" else None
                do_out = entry.get("do") or override_do or None
            else:
                jur_out = jur_val
                do_out = None if jur_out == "eu" else (entry.get("do") or override_do or None)
            return entry["hub"], jur_out, entry.get("colo"), do_out

    if override_hub:
        jur = override_jur if override_jur is not None else "eu"
        jur_norm = jur.strip().lower() if isinstance(jur, str) else ""
        do_h = None if jur_norm == "eu" else (override_do or None)
        return override_hub, (jur_norm or None), override_hub, do_h
    if not hubs_cfg:
        jur_norm = override_jur.strip().lower() if isinstance(override_jur, str) else None
        do_h = None if jur_norm == "eu" else (override_do or None)
        return None, (jur_norm or None), None, do_h
    hubs = hubs_cfg.get("hubs", {})
    if target_host.startswith(("146.247.", "62.210.205.")):
        preferred_slot = "par"
        entry = hubs.get("par") or hubs.get("fra") or hubs.get("default")
    elif target_host.startswith(("109.200.198.", "136.81.", "136.82.")):
        preferred_slot = "mil"
        entry = hubs.get("mil") or hubs.get("default")
    elif target_host.startswith(("158.177.", "170.23.", "51.158.147.", "31.204.", "109.200.195.")):
        preferred_slot = "fra"
        entry = hubs.get("fra") or hubs.get("default")
    else:
        preferred_slot = "default"
        entry = hubs.get("default") or hubs.get("fra")
    if hub_monitor is not None:
        res = hub_monitor.pick_healthy_slot(preferred_slot, hubs_cfg, target_host=target_host)
        if res is not None:
            _, entry = res
    if isinstance(entry, dict) and entry.get("hub"):
        if "jur" in entry:
            raw_jur = entry["jur"]
        else:
            raw_jur = hubs_cfg.get("jur", "eu")
        jur_val = str(raw_jur).strip().lower() if raw_jur is not None else ""
        if jur_val in ("", "none"):
            jur_out = "none" if jur_val == "none" else None
            do_out = (entry.get("do") or override_do or None)
        else:
            jur_out = jur_val
            do_out = None if jur_out == "eu" else (entry.get("do") or override_do or None)
        return entry["hub"], jur_out, entry.get("colo"), do_out
    jur_norm = override_jur.strip().lower() if isinstance(override_jur, str) else None
    do_h = None if jur_norm == "eu" else (override_do or None)
    return None, (jur_norm or None), None, do_h


async def race_tcp_connect(
    host: str,
    port: int,
    concurrency: int = 4,
    timeout: float = 8.0,
    cc: str = "bbr",
    dscp: bool = True,
) -> tuple[socket.socket, float, int]:
    """Happy-Eyeballs ECMP source-port racer for IPv4 TCP connect()."""
    n = max(1, min(8, int(concurrency)))
    loop = asyncio.get_running_loop()

    infos = await asyncio.wait_for(
        loop.getaddrinfo(host, port, family=socket.AF_INET, type=socket.SOCK_STREAM),
        timeout=timeout,
    )
    if not infos:
        raise OSError(f"No IPv4 address resolved for {host}:{port}")
    af, socktype, proto, _, sockaddr = infos[0]

    socks: list[socket.socket] = []
    tasks: dict[asyncio.Task[None], socket.socket] = {}
    t0 = time.monotonic()

    async def attempt(s: socket.socket) -> None:
        await loop.sock_connect(s, sockaddr)

    try:
        for _ in range(n):
            s = socket.socket(af, socktype, proto)
            s.setblocking(False)
            tune_gaming_socket(s, cc=cc, dscp=dscp, keepalive=False)
            socks.append(s)
            t = asyncio.create_task(attempt(s))
            tasks[t] = s

        pending = set(tasks.keys())
        last_exc: BaseException | None = None
        deadline = t0 + timeout

        while pending:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise asyncio.TimeoutError(f"race_tcp_connect timed out after {timeout:.1f}s")
            done, pending = await asyncio.wait(
                pending, timeout=rem, return_when=asyncio.FIRST_COMPLETED
            )
            if not done:
                raise asyncio.TimeoutError(f"race_tcp_connect timed out after {timeout:.1f}s")

            for t in done:
                s = tasks[t]
                try:
                    t.result()
                except BaseException as exc:
                    last_exc = exc
                    close_with_rst(s)
                    continue

                elapsed_ms = (time.monotonic() - t0) * 1000.0
                src_port = 0
                try:
                    src_port = s.getsockname()[1]
                except OSError:
                    pass
                for pt in pending:
                    pt.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                for cand in socks:
                    if cand is not s:
                        close_with_rst(cand)
                tune_gaming_socket(s, cc=cc, dscp=dscp, keepalive=True)
                return s, elapsed_ms, src_port

        raise last_exc or OSError(f"All {n} parallel connects to {host}:{port} failed")
    except BaseException:
        for t in tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*tasks.keys(), return_exceptions=True)
        for s in socks:
            close_with_rst(s)
        raise


def build_ws_frame(opcode: int, payload: bytes) -> bytes:
    """Build a masked client->server RFC 6455 frame using fast uniform integer XOR."""
    header = bytearray([0x80 | (opcode & 0x0F)])
    length = len(payload)
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    mask = next_mask4()
    header.extend(mask)
    if length:
        repeated = (mask * ((length + 3) >> 2))[:length]
        masked = (
            int.from_bytes(payload, "big") ^ int.from_bytes(repeated, "big")
        ).to_bytes(length, "big")
        header.extend(masked)
    return bytes(header)


class WSClient:
    """Minimal RFC 6455 binary WebSocket client over asyncio streams."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        colo: str | None = None,
        leg1_ms: float = 0.0,
        leg2_ms: str | None = None,
        leg2_tries: str | None = None,
        src_port: int = 0,
        edge_ip: str | None = None,
        tls_reused: bool = False,
        do_up_expected_seq: int | None = None,
        do_oldest_seq: int | None = None,
    ):
        self.reader = reader
        self.writer = writer
        self.colo = colo
        self.edge_colo = (colo or "?").split("->", 1)[0]
        self.leg1_ms = leg1_ms
        self.leg2_ms = leg2_ms
        self.leg2_tries = leg2_tries
        self.src_port = src_port
        self.edge_ip = edge_ip
        self.tls_reused = tls_reused
        self.do_up_expected_seq = do_up_expected_seq
        self.do_oldest_seq = do_oldest_seq
        self.closed = False
        self.close_info = ""
        self._send_lock = asyncio.Lock()

    @classmethod
    async def connect(
        cls,
        worker_url: str,
        token: str,
        target_host: str,
        target_port: int,
        timeout: float = 8.0,
        connect_ip: str | None = None,
        race: int = 4,
        cc: str = "bbr",
        dscp: bool = True,
        do_hint: str | None = None,
        hub: str | None = None,
        jur: str | None = None,
        extra_query: dict[str, str] | None = None,
        prewarmed: tuple[asyncio.StreamReader, asyncio.StreamWriter, str, float, int, bool] | None = None,
        ssl_colo: str | None = None,
    ) -> "WSClient":
        parsed = urllib.parse.urlparse(worker_url)
        if parsed.scheme not in ("wss", "ws"):
            raise ValueError(f"worker-url must start with wss:// or ws://, got {parsed.scheme!r}")
        use_tls = parsed.scheme == "wss"
        ws_host = parsed.hostname
        if not ws_host:
            raise ValueError(f"Invalid worker-url host: {worker_url!r}")
        ws_port = parsed.port or (443 if use_tls else 80)

        base_path = parsed.path.rstrip("/")
        req_path = base_path if base_path.endswith("/tcp") else f"{base_path}/tcp"
        q_params = {"host": target_host, "port": str(target_port)}
        if hub:
            q_params["hub"] = hub
        if jur:
            q_params["jur"] = jur
        # CRITICAL: never send locationHint (`do`) together with jur=eu
        if do_hint and jur != "eu":
            q_params["do"] = do_hint
        if extra_query:
            q_params.update(extra_query)
        full_path = f"{req_path}?{urllib.parse.urlencode(q_params)}"

        ssl_ctx = get_shared_ssl_ctx(ssl_colo) if use_tls else None

        if prewarmed is not None:
            reader, writer, dial_host, leg1_ms, src_port, tls_reused = prewarmed
            up_sock = writer.get_extra_info("socket")
            tune_gaming_socket(up_sock, cc=cc, dscp=dscp, keepalive=True)
        else:
            dial_host = connect_ip or ws_host
            winning_sock, leg1_ms, src_port = await race_tcp_connect(
                dial_host, ws_port, concurrency=race, timeout=timeout, cc=cc, dscp=dscp
            )
            try:
                conn_coro = asyncio.open_connection(
                    sock=winning_sock,
                    ssl=ssl_ctx,
                    server_hostname=ws_host if use_tls else None,
                )
                reader, writer = await asyncio.wait_for(conn_coro, timeout=timeout)
            except BaseException:
                close_with_rst(winning_sock)
                raise
            up_sock = writer.get_extra_info("socket")
            tune_gaming_socket(up_sock, cc=cc, dscp=dscp, keepalive=True)
            ssl_obj = writer.get_extra_info("ssl_object") if use_tls else None
            tls_reused = bool(getattr(ssl_obj, "session_reused", False)) if ssl_obj else False

        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        host_header = (
            ws_host
            if ((use_tls and ws_port == 443) or (not use_tls and ws_port == 80))
            else f"{ws_host}:{ws_port}"
        )

        req_lines = [
            f"GET {full_path} HTTP/1.1",
            f"Host: {host_header}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {ws_key}",
            "Sec-WebSocket-Version: 13",
            f"Authorization: Bearer {token}",
            "User-Agent: poe-ws-bridge/3.3",
            "",
            "",
        ]
        try:
            writer.write("\r\n".join(req_lines).encode("ascii"))
            await asyncio.wait_for(writer.drain(), timeout=timeout)
            raw_hdr = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=timeout)
        except BaseException:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            raise

        # Cache TLS 1.3 NewSessionTicket AFTER HTTP 101 so post-handshake ticket has arrived
        if use_tls and ssl_ctx is not None:
            ssl_obj = writer.get_extra_info("ssl_object")
            if ssl_obj is not None:
                sess = getattr(ssl_obj, "session", None)
                if sess is not None:
                    ssl_ctx.cache_session(ws_host, sess)

        hdr_text = raw_hdr.decode("iso-8859-1", errors="replace")
        lines = hdr_text.split("\r\n")
        status_line = lines[0] if lines else ""
        parts = status_line.split(" ", 2)
        status_code = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0

        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        colo = headers.get("x-worker-colo")
        if not colo and "cf-ray" in headers and "-" in headers["cf-ray"]:
            colo = headers["cf-ray"].rsplit("-", 1)[-1]
        leg2_ms = headers.get("x-worker-tcp-ms")
        leg2_tries = headers.get("x-worker-leg2-tries")
        do_up_seq_s = headers.get("x-do-up-expected-seq")
        do_up_expected_seq = int(do_up_seq_s) if (do_up_seq_s and do_up_seq_s.isdigit()) else None
        do_old_seq_s = headers.get("x-do-oldest-seq")
        do_oldest_seq = int(do_old_seq_s) if (do_old_seq_s and do_old_seq_s.isdigit()) else None

        if status_code != 101:
            body_preview = b""
            cl = headers.get("content-length")
            if cl and cl.isdigit():
                try:
                    body_preview = await asyncio.wait_for(
                        reader.readexactly(min(int(cl), 512)), timeout=2.0
                    )
                except Exception:
                    pass
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            detail = body_preview.decode("utf-8", errors="replace").strip()
            raise ConnectionError(
                f"WS upgrade failed: HTTP {status_code} ({status_line}) colo={colo} {detail}"
            )

        expected_accept = base64.b64encode(
            hashlib.sha1((ws_key + WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        if headers.get("sec-websocket-accept", "") != expected_accept:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            raise ConnectionError("Invalid Sec-WebSocket-Accept header")

        return cls(
            reader,
            writer,
            colo=colo,
            leg1_ms=leg1_ms,
            leg2_ms=leg2_ms,
            leg2_tries=leg2_tries,
            src_port=src_port,
            edge_ip=dial_host,
            tls_reused=tls_reused,
            do_up_expected_seq=do_up_expected_seq,
            do_oldest_seq=do_oldest_seq,
        )

    async def send_raw_frame(self, frame: bytes) -> None:
        if self.closed or not frame:
            return
        async with self._send_lock:
            if self.closed:
                return
            self.writer.write(frame)
            await asyncio.wait_for(self.writer.drain(), timeout=2.0)

    async def send_binary(self, data: bytes) -> None:
        if self.closed or not data:
            return
        await self.send_raw_frame(build_ws_frame(0x2, data))

    async def send_control(self, opcode: int, payload: bytes = b"") -> None:
        if self.closed:
            return
        await self.send_raw_frame(build_ws_frame(opcode, payload[:125]))

    async def recv_message(self, on_pong=None) -> tuple[int, bytes] | None:
        """Read next complete WS message. Invokes optional on_pong(payload) on opcode 0xA."""
        frag_opcode = None
        frag_chunks: list[bytes] = []

        while not self.closed:
            try:
                hdr = await self.reader.readexactly(2)
            except asyncio.IncompleteReadError as exc:
                self.close_info = f"ws_rx_eof(hdr partial={len(exc.partial)}/{exc.expected})"
                self.closed = True
                return None
            except (ConnectionError, OSError) as exc:
                self.close_info = f"ws_rx_{type(exc).__name__}({exc})"
                self.closed = True
                return None

            b0, b1 = hdr[0], hdr[1]
            fin = bool(b0 & 0x80)
            opcode = b0 & 0x0F
            masked = bool(b1 & 0x80)
            length = b1 & 0x7F

            try:
                if length == 126:
                    length = struct.unpack("!H", await self.reader.readexactly(2))[0]
                elif length == 127:
                    length = struct.unpack("!Q", await self.reader.readexactly(8))[0]
                mask_key = await self.reader.readexactly(4) if masked else b""
                payload = await self.reader.readexactly(length) if length > 0 else b""
            except asyncio.IncompleteReadError as exc:
                self.close_info = f"ws_rx_eof(body partial={len(exc.partial)}/{exc.expected})"
                self.closed = True
                return None
            except (ConnectionError, OSError) as exc:
                self.close_info = f"ws_rx_{type(exc).__name__}({exc})"
                self.closed = True
                return None

            if masked and payload:
                n = len(payload)
                repeated = (mask_key * ((n + 3) >> 2))[:n]
                payload = (
                    int.from_bytes(payload, "big") ^ int.from_bytes(repeated, "big")
                ).to_bytes(n, "big")

            if opcode == 0x8:  # Close
                if len(payload) >= 2:
                    c_code = struct.unpack("!H", payload[:2])[0]
                    c_reason = payload[2:].decode("utf-8", errors="replace")
                    self.close_info = f"ws_close({c_code}{': ' + c_reason if c_reason else ''})"
                else:
                    self.close_info = "ws_close(no_code)"
                try:
                    await self.send_control(0x8, payload[:2])
                except Exception:
                    pass
                self.closed = True
                return None
            if opcode == 0x9:  # Ping
                try:
                    await self.send_control(0xA, payload)
                except Exception:
                    pass
                continue
            if opcode == 0xA:  # Pong (0-DO-quota edge RTT measurement!)
                if on_pong is not None:
                    on_pong(payload)
                continue

            if opcode == 0x0:
                if frag_opcode is None:
                    continue
                frag_chunks.append(payload)
                if fin:
                    out = (frag_opcode, b"".join(frag_chunks))
                    frag_opcode = None
                    frag_chunks = []
                    return out
            else:
                if fin:
                    return (opcode, payload)
                frag_opcode = opcode
                frag_chunks = [payload]

        return None

    async def close(self, code: int = 1000) -> None:
        if self.closed:
            return
        try:
            transport = self.writer.transport
            buf_sz = transport.get_write_buffer_size() if transport is not None else 0
            if buf_sz == 0 and not self.writer.is_closing() and not self._send_lock.locked():
                await asyncio.wait_for(
                    self.send_control(0x8, struct.pack("!H", code)),
                    timeout=0.25,
                )
        except Exception:
            pass
        self.closed = True
        try:
            self.writer.close()
            await asyncio.wait_for(self.writer.wait_closed(), timeout=0.5)
        except Exception:
            pass


class H3StreamError(Exception):
    """Raised when the native Rust poe-h3-quic daemon returns a non-OK stream response."""

    def __init__(self, status: int | None, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class H3QuicDaemon:
    """Manages the persistent native Rust HTTP/3 QUIC (quinn+h3+rustls) daemon over Unix socket."""

    def __init__(
        self,
        bin_path: str | None,
        sock_path: str | None,
        token_file: str | None,
        dscp: bool = True,
    ) -> None:
        self.bin_path = bin_path
        self.sock_path = sock_path
        self.token_file = token_file
        self.dscp = bool(dscp)
        self.proc: asyncio.subprocess.Process | None = None
        self.ready = False
        self._stderr_task: asyncio.Task | None = None
        self._last_start_ts = 0.0
        self._start_lock = asyncio.Lock()

    async def _drain_stderr(self) -> None:
        if self.proc is None or self.proc.stderr is None:
            return
        try:
            while True:
                line = await self.proc.stderr.readline()
                if not line:
                    break
                txt = line.decode("utf-8", errors="replace").strip()
                if txt:
                    print(f"[h3-quic] {txt}", flush=True)
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    async def start(self) -> bool:
        async with self._start_lock:
            if self.ready and self.proc is not None and self.proc.returncode is None:
                return True
            if not self.bin_path or not self.sock_path or not self.token_file:
                return False
            if not (os.path.isfile(self.bin_path) and os.access(self.bin_path, os.X_OK)):
                return False
            if not os.path.isfile(self.token_file):
                return False
            now = time.monotonic()
            if now - self._last_start_ts < 2.0 and self._last_start_ts > 0.0:
                return False
            self._last_start_ts = now
            await self._stop_unlocked()
            try:
                parent = os.path.dirname(self.sock_path)
                if parent:
                    os.makedirs(parent, mode=0o700, exist_ok=True)
                if os.path.exists(self.sock_path):
                    os.unlink(self.sock_path)
                self.proc = await asyncio.create_subprocess_exec(
                    self.bin_path,
                    "daemon",
                    "--socket",
                    self.sock_path,
                    "--token-file",
                    self.token_file,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE,
                )
                self._stderr_task = asyncio.create_task(self._drain_stderr())
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    if self.proc.returncode is not None:
                        raise RuntimeError(f"exited with rc={self.proc.returncode}")
                    if os.path.exists(self.sock_path):
                        try:
                            _, w = await asyncio.wait_for(
                                asyncio.open_unix_connection(self.sock_path), timeout=0.5
                            )
                            w.close()
                            await asyncio.wait_for(w.wait_closed(), timeout=0.2)
                            self.ready = True
                            return True
                        except Exception:
                            pass
                    await asyncio.sleep(0.05)
                raise TimeoutError("unix socket did not become ready within 3s")
            except Exception as exc:
                print(
                    f"[!] h3-quic daemon failed to start ({exc}) — falling back to curl --http3-only",
                    file=sys.stderr,
                    flush=True,
                )
                await self._stop_unlocked()
                return False

    async def ensure_running(self) -> bool:
        if self.ready and self.proc is not None and self.proc.returncode is None and self.sock_path and os.path.exists(self.sock_path):
            return True
        self.ready = False
        return await self.start()

    async def health(
        self,
        host: str,
        port: int,
        ips: list[str],
        path: str,
        timeout_s: float = 3.0,
    ) -> dict[str, float | None] | None:
        if not await self.ensure_running() or not self.sock_path:
            return None
        writer = None
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(self.sock_path), timeout=1.0
            )
            req = {
                "cmd": "health",
                "host": host,
                "port": port,
                "ips": ips,
                "path": path,
                "timeout_ms": int(max(500, timeout_s * 1000)),
                "dscp": self.dscp,
            }
            writer.write((json.dumps(req) + "\n").encode("utf-8"))
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), timeout=timeout_s + 1.5)
            if not line:
                return None
            resp = json.loads(line.decode("utf-8"))
            if not resp.get("ok") or not isinstance(resp.get("results"), dict):
                return None
            out: dict[str, float | None] = {}
            for k, v in resp["results"].items():
                out[str(k)] = float(v) if isinstance(v, (int, float)) else None
            return out
        except Exception:
            return None
        finally:
            if writer is not None:
                try:
                    writer.close()
                    await asyncio.wait_for(writer.wait_closed(), timeout=0.2)
                except Exception:
                    pass

    async def open_stream(
        self,
        host: str,
        port: int,
        ip: str,
        path: str,
        race: int = 2,
        dscp: bool = True,
        timeout_s: float = 4.5,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, dict]:
        if not await self.ensure_running() or not self.sock_path:
            raise H3StreamError(None, "h3-quic daemon unavailable")
        reader, writer = await asyncio.wait_for(
            asyncio.open_unix_connection(self.sock_path), timeout=1.0
        )
        try:
            req = {
                "cmd": "stream",
                "host": host,
                "port": port,
                "ip": ip,
                "path": path,
                "timeout_ms": int(max(800, timeout_s * 1000)),
                "race": max(1, min(4, int(race))),
                "dscp": bool(dscp),
            }
            writer.write((json.dumps(req) + "\n").encode("utf-8"))
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), timeout=timeout_s + 2.0)
            if not line:
                raise H3StreamError(None, "h3-quic EOF before response header")
            resp = json.loads(line.decode("utf-8"))
            if not resp.get("ok"):
                status = resp.get("status")
                err = str(resp.get("error") or f"HTTP {status}")
                raise H3StreamError(int(status) if isinstance(status, int) else None, err)
            return reader, writer, resp
        except Exception:
            try:
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), timeout=0.2)
            except Exception:
                pass
            raise

    async def _stop_unlocked(self) -> None:
        self.ready = False
        if self._stderr_task is not None:
            self._stderr_task.cancel()
            await asyncio.gather(self._stderr_task, return_exceptions=True)
            self._stderr_task = None
        if self.proc is not None:
            await _terminate_proc(self.proc)
            self.proc = None
        if self.sock_path and os.path.exists(self.sock_path):
            try:
                os.unlink(self.sock_path)
            except OSError:
                pass

    async def stop(self) -> None:
        async with self._start_lock:
            await self._stop_unlocked()


async def _read_http11_response(
    reader: asyncio.StreamReader, timeout: float = 2.5
) -> tuple[int, dict[str, str], bytes]:
    """Read a single HTTP/1.1 response (Content-Length or chunked) on a keep-alive stream."""
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=timeout)
    lines = head[:-4].split(b"\r\n")
    status_line = lines[0].decode("iso-8859-1", errors="replace")
    s_parts = status_line.split(" ", 2)
    status_code = int(s_parts[1]) if len(s_parts) >= 2 and s_parts[1].isdigit() else 0
    headers: dict[str, str] = {}
    for raw in lines[1:]:
        if b":" not in raw:
            continue
        k, v = raw.split(b":", 1)
        headers[k.decode("iso-8859-1", errors="replace").strip().lower()] = (
            v.decode("iso-8859-1", errors="replace").strip()
        )
    te = headers.get("transfer-encoding", "").lower()
    if "chunked" in te:
        chunks = bytearray()
        while True:
            size_line = await asyncio.wait_for(reader.readuntil(b"\r\n"), timeout=timeout)
            size_token = size_line[:-2].split(b";", 1)[0].strip()
            size = int(size_token, 16)
            if size == 0:
                while True:
                    trailer = await asyncio.wait_for(reader.readuntil(b"\r\n"), timeout=timeout)
                    if trailer == b"\r\n":
                        break
                break
            chunks.extend(await asyncio.wait_for(reader.readexactly(size), timeout=timeout))
            await asyncio.wait_for(reader.readexactly(2), timeout=timeout)
        body = bytes(chunks)
    elif "content-length" in headers:
        cl = int(headers["content-length"])
        body = await asyncio.wait_for(reader.readexactly(cl), timeout=timeout) if cl > 0 else b""
    else:
        body = await asyncio.wait_for(reader.read(4096), timeout=timeout)
    return status_code, headers, body


class EdgePoolScorer:
    """Zero-DO-quota edge scorer: probes GET /health over TLS (never wakes any Durable Object!)."""

    def __init__(
        self,
        ips: list[str],
        worker_url: str,
        cc: str = "bbr",
        dscp: bool = True,
        check_h3: bool = False,
        h3_daemon: H3QuicDaemon | None = None,
    ):
        self.ips = list(dict.fromkeys(ip for ip in ips if ip))
        parsed = urllib.parse.urlparse(worker_url)
        self.use_tls = parsed.scheme == "wss"
        self.ws_host = parsed.hostname or ""
        self.ws_port = parsed.port or (443 if self.use_tls else 80)
        base_path = parsed.path.rstrip("/")
        if base_path.endswith("/tcp"):
            base_path = base_path[:-4]
        self.health_path = f"{base_path}/health"
        self.cc = cc
        self.dscp = dscp
        self.check_h3 = bool(check_h3)
        self.h3_daemon = h3_daemon
        self.ewma: dict[str, float] = {ip: 50.0 + idx * 3.0 for idx, ip in enumerate(self.ips)}
        self.jitter: dict[str, float] = {ip: 0.0 for ip in self.ips}
        self.last_val: dict[str, float] = {}
        self.last_tcp_ms: dict[str, float] = {}
        self.last_http_ms: dict[str, float] = {}
        self.fail_counts: dict[str, int] = {ip: 0 for ip in self.ips}
        self.scores: dict[str, float] = dict(self.ewma)
        self.colos: dict[str, str] = {ip: ("ORN" if ip in ORN_IPS else "?") for ip in self.ips}
        self.first_done = asyncio.Event()
        # Live HTTP/3 QUIC (UDP:443) reachability pool (exclude flaky H3 edges 162.159.131.1 & 162.159.132.1)
        self.h3_candidates: list[str] = list(
            dict.fromkeys([*H3_CLEAN_IPS, *(ip for ip in self.ips if ip not in ("162.159.131.1", "162.159.132.1"))])
        )
        self.h3_rtt_ms: dict[str, float] = {}
        self.h3_fail_counts: dict[str, int] = {ip: 0 for ip in self.h3_candidates}

    def ranked_ips(self) -> list[str]:
        if not self.ips:
            return []
        return sorted(self.ips, key=lambda ip: self.scores.get(ip, 9999.0))

    def pick_h3_ips(self, count: int) -> list[str]:
        """Pick top healthy HTTP/3 QUIC edge IPs dynamically (excluding flaky H3 IPs)."""
        n = max(1, count)
        cands = self.h3_candidates or list(H3_CLEAN_IPS)
        healthy = [ip for ip in cands if self.h3_fail_counts.get(ip, 0) < 2]
        pool = healthy if healthy else cands

        def h3_key(ip: str) -> tuple[int, float]:
            fails = self.h3_fail_counts.get(ip, 0)
            if ip in self.h3_rtt_ms:
                return (fails, self.h3_rtt_ms[ip])
            # Prefer static H3_CLEAN_IPS order before first live H3 probe completes
            base_idx = H3_CLEAN_IPS.index(ip) if ip in H3_CLEAN_IPS else 10
            return (fails, 100.0 + base_idx * 5.0 + self.scores.get(ip, 50.0) * 0.1)

        ordered = sorted(pool, key=h3_key)
        chosen: list[str] = []
        for ip in ordered:
            if len(chosen) >= n:
                break
            if ip not in chosen:
                chosen.append(ip)
        while len(chosen) < n:
            chosen.append(ordered[len(chosen) % len(ordered)])
        return chosen[:n]

    def is_fast_alg(self, ip: str) -> bool:
        return (
            self.colos.get(ip, "?") == "ALG"
            and ip not in ORN_IPS
            and self.fail_counts.get(ip, 0) < 2
            and self.last_tcp_ms.get(ip, 9999.0) < 15.0
            and self.last_http_ms.get(ip, 9999.0) < 28.0
            and self.scores.get(ip, 9999.0) < 42.0
        )

    def pick_diverse_ips(self, count: int) -> list[str]:
        """Honor live scores: prefer ALG when healthy (<15ms TCP & <28ms warm HTTP); auto-switch to ORN/fastest when ALG is congested."""
        n = max(1, count)
        ranked = self.ranked_ips()
        if not ranked:
            return list(DEFAULT_CLEAN_IPS[:n])
        healthy = [
            ip for ip in ranked
            if self.fail_counts.get(ip, 0) < 2 and self.scores.get(ip, 9999.0) < 500.0
        ]
        pool = healthy if healthy else ranked

        fast_alg = [ip for ip in pool if self.is_fast_alg(ip)]
        need_alg = n - 1 if n >= 3 else n
        if len(fast_alg) < need_alg:
            # ALG is congested right now — trust live scores so ORN edges win automatically!
            chosen = list(dict.fromkeys(pool[:n]))
            while len(chosen) < n:
                chosen.append(pool[len(chosen) % len(pool)])
            return chosen[:n]

        if n >= 3:
            chosen: list[str] = []
            # Top n-1 ALG IPs by live score
            alg_cands = [ip for ip in pool if self.colos.get(ip, "?") == "ALG" and ip not in ORN_IPS]
            for ip in alg_cands:
                if len(chosen) >= n - 1:
                    break
                if ip not in chosen:
                    chosen.append(ip)
            # Fill remaining primary slots excluding ORN parachute if possible
            for ip in pool:
                if len(chosen) >= n - 1:
                    break
                if ip not in chosen and ip not in ORN_IPS:
                    chosen.append(ip)
            # Append ORN parachute last (or best available backup)
            orn_cands = [ip for ip in pool if (self.colos.get(ip, "?") == "ORN" or ip in ORN_IPS) and ip not in chosen]
            if orn_cands:
                chosen.append(orn_cands[0])
            else:
                for ip in ranked:
                    if ip not in chosen:
                        chosen.append(ip)
                        break
            while len(chosen) < n:
                chosen.append(pool[len(chosen) % len(pool)])
            return chosen[:n]

        # For 1-2 legs (e.g. mp_legs=2 in --mp4-h3), prefer distinct ALG IPs so initial & rebind match
        chosen = []
        alg_cands = [ip for ip in pool if self.colos.get(ip, "?") == "ALG" and ip not in ORN_IPS]
        for ip in alg_cands:
            if len(chosen) >= n:
                break
            if ip not in chosen:
                chosen.append(ip)
        for ip in pool:
            if len(chosen) >= n:
                break
            if ip not in chosen and ip not in ORN_IPS:
                chosen.append(ip)
        for ip in pool:
            if len(chosen) >= n:
                break
            if ip not in chosen:
                chosen.append(ip)
        while len(chosen) < n:
            chosen.append(pool[len(chosen) % len(pool)])
        return chosen[:n]

    def best_alg_ip(self, exclude: set[str] | None = None) -> str:
        excl = exclude or set()
        ranked = self.ranked_ips()
        for ip in ranked:
            if ip not in excl and self.is_fast_alg(ip):
                return ip
        for ip in ranked:
            if ip not in excl and self.fail_counts.get(ip, 0) < 2:
                return ip
        for ip in ranked:
            if ip not in excl:
                return ip
        return ranked[0] if ranked else ALG_FAST_IPS[0]

    def record_live_edge(self, ip: str, colo: str, leg1_ms: float) -> None:
        if colo and colo not in ("?", "ERR"):
            self.colos[ip] = colo
        if (colo and colo not in ("ALG", "ORN", "?", "ERR")) or leg1_ms > 120.0:
            self.scores[ip] = max(self.scores.get(ip, 0.0), 300.0 + leg1_ms)

    async def score_once(self) -> None:
        if len(self.ips) <= 1:
            if self.check_h3 and self.use_tls and self.h3_candidates:
                await self.score_h3_once()
            self.first_done.set()
            return

        async def check_ip(ip: str) -> tuple[str, float | None, float, float, str]:
            writer = None
            ssl_ctx = get_shared_ssl_ctx(self.colos.get(ip)) if self.use_tls else None
            try:
                sock, tcp_ms, _ = await race_tcp_connect(
                    ip, self.ws_port, concurrency=2, timeout=2.5, cc=self.cc, dscp=self.dscp
                )
                try:
                    reader, writer = await asyncio.wait_for(
                        asyncio.open_connection(
                            sock=sock,
                            ssl=ssl_ctx,
                            server_hostname=self.ws_host if self.use_tls else None,
                        ),
                        timeout=2.5,
                    )
                except BaseException:
                    close_with_rst(sock)
                    raise
                req1 = (
                    f"GET {self.health_path} HTTP/1.1\r\n"
                    f"Host: {self.ws_host}\r\n"
                    f"Connection: keep-alive\r\n"
                    f"User-Agent: poe-ws-scorer/3.0\r\n\r\n"
                ).encode("ascii")
                t_req1 = time.monotonic()
                writer.write(req1)
                await asyncio.wait_for(writer.drain(), timeout=2.0)
                status_code, headers, body = await _read_http11_response(reader, timeout=2.5)
                http1_ms = (time.monotonic() - t_req1) * 1000.0
                if self.use_tls and ssl_ctx is not None:
                    so = writer.get_extra_info("ssl_object")
                    if so is not None and getattr(so, "session", None) is not None:
                        ssl_ctx.cache_session(self.ws_host, so.session)
                if status_code != 200:
                    return ip, None, 0.0, 0.0, f"HTTP{status_code}"
                colo = "?"
                if body:
                    try:
                        j = json.loads(body.decode("utf-8", errors="replace").strip())
                        colo = str(j.get("colo") or "?")
                    except Exception:
                        pass
                # Send a 2nd request on the warm TLS keep-alive socket for true steady-state RTT
                http_ms = http1_ms
                if headers.get("connection", "").lower() != "close" and not reader.at_eof():
                    try:
                        req2 = (
                            f"GET {self.health_path} HTTP/1.1\r\n"
                            f"Host: {self.ws_host}\r\n"
                            f"Connection: close\r\n"
                            f"User-Agent: poe-ws-scorer/3.0\r\n\r\n"
                        ).encode("ascii")
                        t_req2 = time.monotonic()
                        writer.write(req2)
                        await asyncio.wait_for(writer.drain(), timeout=2.0)
                        status_code2, _, _ = await _read_http11_response(reader, timeout=2.5)
                        http2_ms = (time.monotonic() - t_req2) * 1000.0
                        if status_code2 == 200:
                            http_ms = http2_ms
                    except Exception:
                        pass
                # Weight steady-state warm HTTP RTT equally with SYN-ACK TCP RTT
                est = tcp_ms + http_ms
                return ip, est, tcp_ms, http_ms, colo
            except Exception:
                return ip, None, 0.0, 0.0, "ERR"
            finally:
                if writer is not None:
                    try:
                        writer.close()
                        await asyncio.wait_for(writer.wait_closed(), timeout=0.5)
                    except Exception:
                        pass

        results = await asyncio.gather(*(check_ip(ip) for ip in self.ips))
        for ip, val, tcp_ms, http_ms, colo in results:
            if val is None:
                self.fail_counts[ip] = self.fail_counts.get(ip, 0) + 1
                self.scores[ip] = max(self.ewma.get(ip, 100.0), 500.0) + self.fail_counts[ip] * 250.0
                continue
            self.fail_counts[ip] = 0
            prev_val = self.last_val.get(ip)
            if prev_val is not None:
                inst_jit = abs(val - prev_val)
                self.jitter[ip] = inst_jit * 0.5 + self.jitter.get(ip, 0.0) * 0.5
            self.last_val[ip] = val
            self.last_tcp_ms[ip] = tcp_ms
            self.last_http_ms[ip] = http_ms
            prev_ewma = self.ewma.get(ip, val)
            if prev_ewma >= 500.0:
                self.ewma[ip] = val
            else:
                self.ewma[ip] = val * 0.65 + prev_ewma * 0.35
            self.scores[ip] = self.ewma[ip] + 0.5 * self.jitter.get(ip, 0.0)
            if colo not in ("ERR", "?"):
                self.colos[ip] = colo

        ranked = self.ranked_ips()
        summary = " | ".join(
            f"{ip}({self.colos.get(ip,'?')}:{self.last_tcp_ms[ip]:.1f}/{self.last_http_ms.get(ip, 0.0):.0f}ms)"
            if ip in self.last_tcp_ms and self.fail_counts.get(ip, 0) == 0
            else f"{ip}({self.colos.get(ip,'?')}:ERR)"
            for ip in ranked
        )
        print(f"[scorer/0q edge-only] {summary}", flush=True)
        if self.check_h3 and self.use_tls and self.h3_candidates:
            await self.score_h3_once()
        self.first_done.set()

    async def score_h3_once(self) -> None:
        """Lightweight 0-DO-quota HTTP/3 QUIC /health reachability probe (Rust daemon, curl fallback)."""
        if self.h3_daemon is not None and await self.h3_daemon.ensure_running():
            rust_res = await self.h3_daemon.health(
                self.ws_host,
                self.ws_port,
                self.h3_candidates,
                self.health_path,
                timeout_s=3.0,
            )
            if rust_res is not None:
                parts: list[str] = []
                for ip in self.h3_candidates:
                    ms = rust_res.get(ip)
                    if ms is None:
                        self.h3_fail_counts[ip] = self.h3_fail_counts.get(ip, 0) + 1
                        self.h3_rtt_ms.pop(ip, None)
                        parts.append(f"{ip}:ERR")
                    else:
                        self.h3_fail_counts[ip] = 0
                        prev = self.h3_rtt_ms.get(ip)
                        self.h3_rtt_ms[ip] = ms if prev is None else (ms * 0.6 + prev * 0.4)
                        parts.append(f"{ip}:{self.h3_rtt_ms[ip]:.0f}ms")
                print(f"[scorer/0q h3-rust] {' | '.join(parts)}", flush=True)
                return

        url = f"https://{self.ws_host}{self.health_path}"

        async def check_h3_ip(ip: str) -> tuple[str, float | None]:
            proc = None
            t0 = time.monotonic()
            try:
                proc = await asyncio.create_subprocess_exec(
                    "curl",
                    "-sS",
                    "-f",
                    "--http3-only",
                    "--connect-timeout",
                    "2",
                    "--max-time",
                    "3",
                    "--connect-to",
                    f"{self.ws_host}:{self.ws_port}:{ip}:{self.ws_port}",
                    url,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                out, _ = await asyncio.wait_for(proc.communicate(), timeout=3.5)
                if proc.returncode == 0 and out:
                    return ip, (time.monotonic() - t0) * 1000.0
                return ip, None
            except Exception:
                await _terminate_proc(proc)
                return ip, None

        res = await asyncio.gather(*(check_h3_ip(ip) for ip in self.h3_candidates))
        parts = []
        for ip, ms in res:
            if ms is None:
                self.h3_fail_counts[ip] = self.h3_fail_counts.get(ip, 0) + 1
                self.h3_rtt_ms.pop(ip, None)
                parts.append(f"{ip}:ERR")
            else:
                self.h3_fail_counts[ip] = 0
                prev = self.h3_rtt_ms.get(ip)
                self.h3_rtt_ms[ip] = ms if prev is None else (ms * 0.6 + prev * 0.4)
                parts.append(f"{ip}:{self.h3_rtt_ms[ip]:.0f}ms")
        print(f"[scorer/0q h3-health] {' | '.join(parts)}", flush=True)

    async def loop(self, interval: float = 45.0) -> None:
        if len(self.ips) <= 1 and not (self.check_h3 and self.use_tls and self.h3_candidates):
            return
        await self.score_once()
        while True:
            await asyncio.sleep(interval)
            await self.score_once()


class HubHealthMonitor:
    """Monitors pinned EU/WEUR Durable Object hub RTTs and bypasses degraded backbones (e.g. MXP)."""

    def __init__(
        self,
        worker_url: str,
        token: str,
        hubs_cfg: dict | None,
        scorer: EdgePoolScorer | None,
        cc: str = "bbr",
        dscp: bool = True,
    ):
        parsed = urllib.parse.urlparse(worker_url)
        self.use_tls = parsed.scheme == "wss"
        self.ws_host = parsed.hostname or ""
        self.ws_port = parsed.port or (443 if self.use_tls else 80)
        base_path = parsed.path.rstrip("/")
        if base_path.endswith("/tcp"):
            base_path = base_path[:-4]
        self.colo_path = f"{base_path}/colo"
        self.token = token
        self.hubs_cfg = hubs_cfg
        self.scorer = scorer
        self.cc = cc
        self.dscp = dscp
        self.unique_hubs: list[tuple[str, str, str | None, str | None, str]] = []
        seen: set[str] = set()
        if isinstance(hubs_cfg, dict) and isinstance(hubs_cfg.get("hubs"), dict):
            hubs = hubs_cfg["hubs"]
            for slot in ("fra", "mil", "par", "mad", "default"):
                entry = hubs.get(slot)
                if not isinstance(entry, dict) or not entry.get("hub"):
                    continue
                hub_name = str(entry["hub"])
                if hub_name in seen:
                    continue
                seen.add(hub_name)
                raw_jur = entry["jur"] if "jur" in entry else hubs_cfg.get("jur", "eu")
                jur_val = str(raw_jur).strip().lower() if raw_jur is not None else ""
                if jur_val in ("", "none"):
                    jur_out = "none" if jur_val == "none" else None
                    do_out = str(entry["do"]).strip().lower() if entry.get("do") else None
                else:
                    jur_out = jur_val
                    do_out = None if jur_out == "eu" else (str(entry["do"]).strip().lower() if entry.get("do") else None)
                colo_label = str(entry.get("colo") or jur_out or "eu")
                self.unique_hubs.append((slot, hub_name, jur_out, do_out, colo_label))
        self.hub_rtt_ms: dict[str, float] = {}
        self.hub_fail_counts: dict[str, int] = {}
        self.hub_bad_until: dict[str, float] = {}
        self._live_bad_ticks: dict[str, int] = {}
        self._last_probe_ts: float = 0.0
        self._wake = asyncio.Event()
        self._stopped = False

    async def probe_once(self) -> None:
        if not self.hubs_cfg or not self.unique_hubs or not self.token:
            return
        self._last_probe_ts = time.monotonic()
        ranked = self.scorer.ranked_ips() if (self.scorer and self.scorer.ips) else list(DEFAULT_CLEAN_IPS)
        edge_ip = self.scorer.best_alg_ip() if (self.scorer and self.scorer.ips) else DEFAULT_CLEAN_IPS[0]
        alt_edge = next((ip for ip in ranked if ip != edge_ip), None)

        async def _probe_hub_via(
            e_ip: str, slot: str, hub_name: str, jur_out: str | None, do_out: str | None, colo_label: str
        ) -> tuple[str, str, str, float | None, str, int]:
            params: dict[str, str] = {}
            if do_out:
                params["do"] = do_out
            if jur_out:
                params["jur"] = jur_out
            params["hub"] = hub_name
            path = f"{self.colo_path}?{urllib.parse.urlencode(params)}"
            ssl_ctx = get_shared_ssl_ctx(self.scorer.colos.get(e_ip) if self.scorer else None) if self.use_tls else None
            rtts: list[float] = []
            do_colo = colo_label
            e_colo = self.scorer.colos.get(e_ip, "?") if self.scorer else "?"
            sent = 0
            r: asyncio.StreamReader | None = None
            w: asyncio.StreamWriter | None = None
            try:
                sock, _, _ = await race_tcp_connect(
                    e_ip, self.ws_port, concurrency=2, timeout=2.5, cc=self.cc, dscp=self.dscp
                )
                try:
                    r, w = await asyncio.wait_for(
                        asyncio.open_connection(
                            sock=sock, ssl=ssl_ctx, server_hostname=self.ws_host if self.use_tls else None
                        ),
                        timeout=2.5,
                    )
                except BaseException:
                    close_with_rst(sock)
                    raise
                for _ in range(2):
                    req = (
                        f"GET {path} HTTP/1.1\r\n"
                        f"Host: {self.ws_host}\r\n"
                        f"Authorization: Bearer {self.token}\r\n"
                        f"Connection: keep-alive\r\n"
                        f"User-Agent: poe-hub-monitor/3.4\r\n\r\n"
                    ).encode("ascii")
                    t_req = time.monotonic()
                    w.write(req)
                    await asyncio.wait_for(w.drain(), timeout=2.0)
                    sent += 1
                    status_code, headers, body = await _read_http11_response(r, timeout=3.0)
                    ms = (time.monotonic() - t_req) * 1000.0
                    if self.use_tls and ssl_ctx is not None:
                        so = w.get_extra_info("ssl_object")
                        if so is not None and getattr(so, "session", None) is not None:
                            ssl_ctx.cache_session(self.ws_host, so.session)
                    if status_code == 200:
                        rtts.append(ms)
                        if body:
                            try:
                                j = json.loads(body.decode("utf-8", errors="replace").strip())
                                if j.get("doColo"):
                                    do_colo = str(j["doColo"])
                                if j.get("edgeColo"):
                                    e_colo = str(j["edgeColo"])
                            except Exception:
                                pass
                    if headers.get("connection", "").lower() == "close" or status_code != 200:
                        break
            except Exception:
                pass
            finally:
                if w is not None:
                    try:
                        w.close()
                        await asyncio.wait_for(w.wait_closed(), timeout=0.5)
                    except Exception:
                        pass
            return (slot, hub_name, do_colo, min(rtts) if rtts else None, e_colo, sent)

        requests_sent = 0
        results = await asyncio.gather(*(_probe_hub_via(edge_ip, *h) for h in self.unique_hubs))
        requests_sent += sum(r[5] for r in results)
        used_ip = edge_ip
        all_bad = results and all((r[3] is None or r[3] > 140.0) for r in results)
        if all_bad and alt_edge:
            results2 = await asyncio.gather(*(_probe_hub_via(alt_edge, *h) for h in self.unique_hubs))
            requests_sent += sum(r[5] for r in results2)
            if any(r[3] is not None and r[3] <= 140.0 for r in results2):
                results = results2
                used_ip = alt_edge

        edge_colo = results[0][4] if results else "?"
        summary_parts: list[str] = []
        for slot, hub_name, do_colo, warm_ms, _, _ in results:
            if warm_ms is not None:
                prev = self.hub_rtt_ms.get(hub_name)
                if prev is None or prev >= 500.0:
                    self.hub_rtt_ms[hub_name] = warm_ms
                else:
                    self.hub_rtt_ms[hub_name] = warm_ms * 0.65 + prev * 0.35
                self.hub_fail_counts[hub_name] = 0
                if warm_ms < 120.0:
                    self.hub_bad_until.pop(hub_name, None)
                    self._live_bad_ticks[hub_name] = 0
                cur = self.hub_rtt_ms[hub_name]
                tag = "[BAD]" if cur > 140.0 else ""
                summary_parts.append(f"{slot}:{hub_name}({do_colo})={cur:.0f}ms{tag}")
            else:
                fails = self.hub_fail_counts.get(hub_name, 0) + 1
                self.hub_fail_counts[hub_name] = fails
                self.hub_rtt_ms[hub_name] = max(self.hub_rtt_ms.get(hub_name, 0.0), 600.0)
                tag = "[BAD]" if fails >= 2 or self.hub_rtt_ms[hub_name] > 140.0 else ""
                summary_parts.append(f"{slot}:{hub_name}({do_colo})=ERR{tag}")
        if requests_sent > 0:
            QUOTA.add(dials=requests_sent)
        if summary_parts:
            print(f"[hub-health via {used_ip}({edge_colo})] {' | '.join(summary_parts)}", flush=True)

    def record_live_rtt(self, hub_name: str, best_eu_ms: float) -> None:
        """Zero-quota passive feedback from active multipath sessions."""
        now = time.monotonic()
        if best_eu_ms > 250.0:
            self._live_bad_ticks[hub_name] = self._live_bad_ticks.get(hub_name, 0) + 1
            self.hub_rtt_ms[hub_name] = max(self.hub_rtt_ms.get(hub_name, 0.0), best_eu_ms)
            self.hub_bad_until[hub_name] = now + 180.0
            if now - self._last_probe_ts > 20.0:
                self._wake.set()
        elif best_eu_ms > 170.0:
            ticks = self._live_bad_ticks.get(hub_name, 0) + 1
            self._live_bad_ticks[hub_name] = ticks
            if ticks >= 2:
                self.hub_rtt_ms[hub_name] = max(self.hub_rtt_ms.get(hub_name, 0.0), best_eu_ms)
                self.hub_bad_until[hub_name] = now + 180.0
                if now - self._last_probe_ts > 20.0:
                    self._wake.set()
        elif best_eu_ms < 115.0:
            self._live_bad_ticks[hub_name] = 0
            self.hub_bad_until.pop(hub_name, None)
            if hub_name in self.hub_rtt_ms:
                prev = self.hub_rtt_ms[hub_name]
                self.hub_rtt_ms[hub_name] = best_eu_ms * 0.35 + prev * 0.65
        else:
            self._live_bad_ticks[hub_name] = 0

    def pick_healthy_slot(
        self, preferred_slot: str, hubs_cfg: dict, target_host: str = ""
    ) -> tuple[str, dict] | None:
        hubs = hubs_cfg.get("hubs", {})
        if not isinstance(hubs, dict):
            return None
        pref_entry = hubs.get(preferred_slot) or hubs.get("default") or hubs.get("fra")
        if not isinstance(pref_entry, dict) or not pref_entry.get("hub"):
            return None
        pref_hub = str(pref_entry["hub"])
        now = time.monotonic()
        pref_rtt = self.hub_rtt_ms.get(pref_hub)
        pref_bad = (
            self.hub_fail_counts.get(pref_hub, 0) >= 2
            or now < self.hub_bad_until.get(pref_hub, 0.0)
            or (pref_rtt is not None and pref_rtt > 140.0)
        )
        if not pref_bad:
            return (preferred_slot, pref_entry)

        pref_eff = pref_rtt if pref_rtt is not None else 600.0
        pen_map = HUB_CITY_PENALTY_MS.get(preferred_slot, HUB_CITY_PENALTY_MS["default"])
        best: tuple[float, str, dict, float, float] | None = None
        for s in ("fra", "par", "mad", "mil"):
            centry = hubs.get(s)
            if not isinstance(centry, dict) or not centry.get("hub"):
                continue
            chub = str(centry["hub"])
            if chub not in self.hub_rtt_ms:
                continue
            if self.hub_fail_counts.get(chub, 0) >= 2 or now < self.hub_bad_until.get(chub, 0.0):
                continue
            cand_rtt = self.hub_rtt_ms[chub]
            pen = pen_map.get(s, 20.0)
            eff_score = cand_rtt + pen
            if best is None or eff_score < best[0]:
                best = (eff_score, s, centry, cand_rtt, pen)

        if best is not None and best[1] != preferred_slot and best[0] + 45.0 < pref_eff:
            _, best_slot, best_entry, cand_rtt, pen = best
            print(
                f"[hub-fallback] {preferred_slot}:{pref_hub}({pref_entry.get('colo')})={pref_eff:.0f}ms degraded "
                f"-> using {best_slot}:{best_entry['hub']}({best_entry.get('colo')})={cand_rtt:.0f}ms "
                f"(+{pen:.0f}ms city) for {target_host}",
                flush=True,
            )
            return (best_slot, best_entry)
        return (preferred_slot, pref_entry)

    async def loop(self, interval: float = 120.0) -> None:
        if not self.hubs_cfg or not self.unique_hubs or not self.token:
            return
        if self.scorer is not None:
            try:
                await asyncio.wait_for(self.scorer.first_done.wait(), timeout=3.5)
            except asyncio.TimeoutError:
                pass
        await self.probe_once()
        while not self._stopped:
            timeout = 300.0 if QUOTA.fraction() > 0.85 else interval
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()
            if self._stopped:
                break
            await self.probe_once()

    def stop(self) -> None:
        self._stopped = True
        self._wake.set()


class StandbySocketPool:
    """Keeps 1 pre-warmed raw TCP+TLS socket to the #1 clean ALG IP (0 DO quota!)."""

    def __init__(
        self,
        worker_url: str,
        scorer: EdgePoolScorer,
        cc: str = "bbr",
        dscp: bool = True,
        refresh_s: float = 15.0,
    ):
        parsed = urllib.parse.urlparse(worker_url)
        self.use_tls = parsed.scheme == "wss"
        self.ws_host = parsed.hostname or ""
        self.ws_port = parsed.port or (443 if self.use_tls else 80)
        self.scorer = scorer
        self.cc = cc
        self.dscp = dscp
        self.refresh_s = refresh_s
        self._entry: tuple[asyncio.StreamReader, asyncio.StreamWriter, str, float, int, bool, float] | None = None
        self._wake = asyncio.Event()
        self._stopped = False

    def _discard(self) -> None:
        if self._entry is not None:
            _, writer, *_ = self._entry
            self._entry = None
            try:
                writer.close()
            except Exception:
                pass

    def claim(self, exclude_ips: set[str] | None = None):
        """Pop pre-warmed socket if fresh (<14s), open, and not in exclude_ips; triggers refill."""
        entry = self._entry
        if entry is None:
            self._wake.set()
            return None
        reader, writer, ip, leg1_ms, src_port, tls_reused, created_at = entry
        age = time.monotonic() - created_at
        if exclude_ips and ip in exclude_ips:
            return None
        if age > 14.0 or writer.is_closing() or reader.at_eof():
            self._discard()
            self._wake.set()
            return None
        self._entry = None
        self._wake.set()
        return (reader, writer, ip, leg1_ms, src_port, tls_reused)

    async def _warm_one(self) -> None:
        ip = self.scorer.best_alg_ip()
        ssl_ctx = get_shared_ssl_ctx(self.scorer.colos.get(ip)) if self.use_tls else None
        try:
            sock, leg1_ms, src_port = await race_tcp_connect(
                ip, self.ws_port, concurrency=6, timeout=3.0, cc=self.cc, dscp=self.dscp
            )
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(
                        sock=sock,
                        ssl=ssl_ctx,
                        server_hostname=self.ws_host if self.use_tls else None,
                    ),
                    timeout=3.0,
                )
            except BaseException:
                close_with_rst(sock)
                raise
            so = writer.get_extra_info("ssl_object") if self.use_tls else None
            tls_reused = bool(getattr(so, "session_reused", False)) if so else False
            self._discard()
            self._entry = (reader, writer, ip, leg1_ms, src_port, tls_reused, time.monotonic())
        except Exception:
            pass

    async def loop(self) -> None:
        await self._warm_one()
        while not self._stopped:
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.refresh_s)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()
            if self._stopped:
                break
            entry = self._entry
            if entry is None or (time.monotonic() - entry[6]) >= self.refresh_s - 1.0 or entry[1].is_closing():
                await self._warm_one()

    def stop(self) -> None:
        self._stopped = True
        self._wake.set()
        self._discard()


async def connect_ws_smart_pool(
    args: argparse.Namespace,
    token: str,
    target_host: str,
    target_port: int,
    scorer: EdgePoolScorer | None,
    hub: str | None = None,
    jur: str | None = None,
    do_hint: str | None = None,
) -> WSClient:
    candidates = (
        scorer.ranked_ips()
        if (scorer and scorer.ips)
        else ([args.connect_ip] if args.connect_ip else [None])
    )
    primary = candidates[0]
    backup = candidates[1] if len(candidates) > 1 else None
    eff_do_hint = None if jur == "eu" else (do_hint if do_hint is not None else args.do_hint)

    async def dial_one(ip: str | None) -> WSClient:
        return await WSClient.connect(
            worker_url=args.worker_url,
            token=token,
            target_host=target_host,
            target_port=target_port,
            timeout=args.timeout,
            connect_ip=ip,
            race=args.race,
            cc=args.cc,
            dscp=args.dscp,
            do_hint=eff_do_hint,
            hub=hub,
            jur=jur,
        )

    if backup is None:
        return await dial_one(primary)

    t1 = asyncio.create_task(dial_one(primary))
    done, _ = await asyncio.wait({t1}, timeout=0.140)
    if done:
        try:
            return t1.result()
        except Exception:
            return await dial_one(backup)

    t2 = asyncio.create_task(dial_one(backup))
    done2, pending2 = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
    first = next(iter(done2))
    other = next(iter(pending2)) if pending2 else None
    try:
        ws = first.result()
        if other:
            other.cancel()
            res = await asyncio.gather(other, return_exceptions=True)
            if res and isinstance(res[0], WSClient):
                await res[0].close()
        return ws
    except Exception:
        if other:
            return await other
        raise


async def splice_raw_direct(
    peer: object,
    target_host: str,
    target_port: int,
    client_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    client_sock: socket.socket | None,
    direct_sock: socket.socket,
    direct_ms: float,
    threshold_ms: float | None,
    cc: str = "bbr",
    dscp: bool = True,
) -> None:
    up_reader, up_writer = await asyncio.open_connection(sock=direct_sock)
    up_sock = up_writer.get_extra_info("socket")
    tune_gaming_socket(up_sock, cc=cc, dscp=dscp, keepalive=True)
    if threshold_ms is None:
        print(
            f"[+] {peer} -> {target_host}:{target_port} via DIRECT FALLBACK "
            f"(direct={direct_ms:.1f}ms, relay unavailable)",
            flush=True,
        )
    else:
        print(
            f"[+] {peer} -> {target_host}:{target_port} via DIRECT FAST-PATH "
            f"(direct={direct_ms:.1f}ms <= {threshold_ms:.0f}ms, zero tunnel)",
            flush=True,
        )
    t_open = time.monotonic()
    tx_pkts = tx_bytes = rx_pkts = rx_bytes = 0
    closed_by = "eof"

    async def c2u() -> None:
        nonlocal tx_pkts, tx_bytes, closed_by
        try:
            while True:
                d = await client_reader.read(BUF_SIZE)
                if not d:
                    closed_by = "poe_client_eof"
                    break
                set_quickack(client_sock)
                tx_pkts += 1
                tx_bytes += len(d)
                up_writer.write(d)
                await up_writer.drain()
        except Exception as e:
            closed_by = f"c2u_{type(e).__name__}"

    async def u2c() -> None:
        nonlocal rx_pkts, rx_bytes, closed_by
        try:
            while True:
                d = await up_reader.read(BUF_SIZE)
                if not d:
                    closed_by = "remote_eof"
                    break
                set_quickack(up_sock)
                rx_pkts += 1
                rx_bytes += len(d)
                client_writer.write(d)
                await client_writer.drain()
        except Exception as e:
            closed_by = f"u2c_{type(e).__name__}"

    t1, t2 = asyncio.create_task(c2u()), asyncio.create_task(u2c())
    _, pend = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
    for p in pend:
        p.cancel()
    await asyncio.gather(*pend, return_exceptions=True)
    for w in (up_writer, client_writer):
        try:
            w.close()
        except Exception:
            pass
    dur = time.monotonic() - t_open
    print(
        f"[-] {peer} -> {target_host}:{target_port} [DIRECT] closed after {dur:.1f}s ({closed_by}) "
        f"tx={tx_pkts}p/{tx_bytes}B rx={rx_pkts}p/{rx_bytes}B",
        flush=True,
    )


def _percentile(vals: list[float], pct: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((pct / 100.0) * (len(s) - 1)))))
    return s[idx]


def _safe_ascii_preview(data: bytes, limit: int = 120) -> str:
    clipped = data[:limit]
    return "".join(chr(b) if 32 <= b < 127 else "." for b in clipped)


async def _terminate_proc(proc: asyncio.subprocess.Process | None) -> None:
    if proc is None:
        return
    try:
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=0.5)
            except asyncio.TimeoutError:
                proc.kill()
                await asyncio.wait_for(proc.wait(), timeout=0.5)
    except Exception:
        pass


class ConnSlot:
    """Represents one active WebSocket leg inside an ULTRA v3.3 Multipath DO session."""

    def __init__(self, idx: int, gen: int, ip: str, ws: WSClient):
        self.idx = idx
        self.gen = gen
        self.ip = ip
        self.ws = ws
        self.edge_colo = ws.edge_colo
        self.up_sock = ws.writer.get_extra_info("socket")
        # Queue holds ALREADY-MASKED RFC 6455 binary frames (bounded to 512 so stalled legs fail fast)
        self.tx_q: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=512)
        self.edge_rtt_samples: collections.deque[float] = collections.deque(maxlen=8)
        self.rtt_samples: collections.deque[float] = collections.deque(maxlen=8)
        self.lag_samples: collections.deque[float] = collections.deque(maxlen=12)
        self.last_pong_ts: float = time.monotonic()
        self.last_ping_ts: float = 0.0
        self.pings_sent: int = 0
        self.missed_pongs: int = 0
        self.awaiting_pong: bool = False
        self.closing: bool = False
        self.closed: bool = False
        self.tasks: list[asyncio.Task] = []
        self.do_ping_sent: float = 0.0   # monotonic time of unanswered e2e DO ping, 0.0 = none pending
        self.max_seq: int | None = None  # newest downstream seq delivered by this leg
        self.bad_ticks: int = 0
        self.rtt_seq: int = 0
        self._checked_rtt_seq: int = -1
        self.pending_probe_us: int | None = None
        self.pending_probe_fut: asyncio.Future[float] | None = None
        # TCP_INFO baseline tracking for deltas
        self.last_retrans: int = 0
        self.last_ooopack: int = 0
        self.last_ti = read_tcp_info(self.up_sock)
        if self.last_ti is not None:
            self.last_retrans = self.last_ti[4]
            self.last_ooopack = self.last_ti[5]

    def latest_edge_rtt(self) -> float | None:
        return self.edge_rtt_samples[-1] if self.edge_rtt_samples else None

    def e2e_ms(self, now: float) -> float | None:
        """Home <-> EU round trip; unanswered ping age grows continuously so silent legs decay."""
        vals: list[float] = []
        if self.rtt_samples:
            vals.append(self.rtt_samples[-1])
        if self.do_ping_sent > 0.0:
            vals.append((now - self.do_ping_sent) * 1000.0)
        return max(vals) if vals else None

    async def send_do_ping(self, rx_ack_seq: int = 0) -> None:
        if self.closing or self.closed or self.ws.closed or self.do_ping_sent > 0.0:
            return
        self.do_ping_sent = time.monotonic()
        QUOTA.add(msgs=1)
        ack_seq = rx_ack_seq if self.max_seq is None else min(rx_ack_seq, self.max_seq + 1)
        await self.ws.send_binary(
            struct.pack("!IQI", MP_FRAME_PING, time.monotonic_ns() // 1000, ack_seq & 0xFFFFFFFF)
        )

    def latest_lag(self) -> float | None:
        return self.lag_samples[-1] if self.lag_samples else None

    def med_lag(self) -> float | None:
        return float(statistics.median(self.lag_samples)) if self.lag_samples else None

    def tail_lag_mean(self, n: int = 3) -> float:
        if not self.lag_samples:
            return 0.0
        tail = list(self.lag_samples)[-n:]
        return sum(tail) / len(tail)

    def tail_lag_bad(self, thresh_ms: float, n: int = 3) -> bool:
        if len(self.lag_samples) < n:
            return False
        tail = list(self.lag_samples)[-n:]
        return all(x > thresh_ms for x in tail)

    def tail_edge_bad(self, thresh_ms: float, n: int = 2) -> bool:
        if len(self.edge_rtt_samples) < n:
            return False
        tail = list(self.edge_rtt_samples)[-n:]
        return all(x > thresh_ms for x in tail)

    def sample_tcp_info(self) -> tuple[int, int, float, int, int] | None:
        """Returns (ca_state, unacked, rtt_ms, delta_retrans, delta_ooopack)."""
        ti = read_tcp_info(self.up_sock)
        if ti is None:
            return None
        ca_state, unacked, rtt_ms, _rttvar, total_retrans, rcv_ooopack, _min_rtt = ti
        d_ret = max(0, total_retrans - self.last_retrans)
        d_ooo = max(0, rcv_ooopack - self.last_ooopack)
        self.last_retrans = total_retrans
        self.last_ooopack = rcv_ooopack
        self.last_ti = ti
        return (ca_state, unacked, rtt_ms, d_ret, d_ooo)

    def on_edge_pong(self, payload: bytes) -> None:
        if len(payload) >= 8:
            sent_us = struct.unpack("!Q", payload[:8])[0]
            rtt_ms = (time.monotonic_ns() // 1000 - sent_us) / 1000.0
            if 0.0 <= rtt_ms < 10000.0:
                self.edge_rtt_samples.append(rtt_ms)
        self.last_pong_ts = time.monotonic()
        self.awaiting_pong = False
        self.missed_pongs = 0

    def enqueue_raw_frame(self, raw_frame: bytes | None) -> bool:
        """Non-blocking enqueue; returns False if full so caller flags leg dead instead of dropping seq."""
        if self.closing or self.closed:
            return False
        if self.tx_q.full():
            return False
        try:
            self.tx_q.put_nowait(raw_frame)
            return True
        except asyncio.QueueFull:
            return False

    async def send_edge_ping(self) -> None:
        """Send 0-DO-quota RFC 6455 PING (0x9) answered directly by ALG/ORN edge."""
        if self.closing or self.closed or self.ws.closed:
            return
        # Never fabricate missed_pongs solely due to transient _send_lock contention
        if self.ws._send_lock.locked():
            return
        if self.awaiting_pong:
            self.missed_pongs += 1
        now_us = time.monotonic_ns() // 1000
        self.last_ping_ts = time.monotonic()
        self.pings_sent += 1
        self.awaiting_pong = True
        await self.ws.send_control(0x9, struct.pack("!Q", now_us))

    async def probe_rtt(self, timeout: float = 0.6) -> float | None:
        """Send in-band 0xFFFFFFFE DO echo ping (used by --probe only)."""
        if self.closing or self.closed or self.ws.closed:
            return None
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[float] = loop.create_future()
        now_us = time.monotonic_ns() // 1000
        self.pending_probe_us = now_us
        self.pending_probe_fut = fut
        try:
            self.last_ping_ts = time.monotonic()
            self.pings_sent += 1
            await self.ws.send_binary(struct.pack("!IQ", MP_FRAME_PING, now_us))
            return await asyncio.wait_for(fut, timeout=timeout)
        except Exception:
            return None
        finally:
            if self.pending_probe_us == now_us:
                self.pending_probe_us = None
                self.pending_probe_fut = None

    async def shutdown(self) -> None:
        if self.closed:
            return
        self.closing = True
        self.closed = True
        if self.pending_probe_fut and not self.pending_probe_fut.done():
            self.pending_probe_fut.cancel()
        cur = asyncio.current_task()
        to_cancel = [t for t in self.tasks if t is not cur and not t.done()]
        for t in to_cancel:
            t.cancel()
        if to_cancel:
            await asyncio.gather(*to_cancel, return_exceptions=True)
        try:
            await self.ws.close()
        except Exception:
            pass


def append_ip_log(path_str: str, rec: dict) -> None:
    if not path_str:
        return
    try:
        with open(path_str, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
    except OSError:
        pass


async def handle_multipath_session(
    peer: object,
    target_host: str,
    target_port: int,
    client_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    client_sock: socket.socket | None,
    args: argparse.Namespace,
    token: str,
    scorer: EdgePoolScorer | None,
    standby: StandbySocketPool | None,
    hubs_cfg: dict | None,
    h3_daemon: H3QuicDaemon | None = None,
    hub_slot_override: str | None = None,
    hub_monitor: HubHealthMonitor | None = None,
) -> None:
    """ULTRA v3.4 Multipath DO session with native Rust H3 downlink, e2e ACK pings & zero-kick continuity."""
    mp_legs = max(2, min(4, int(args.mp_legs)))
    sid = base64.urlsafe_b64encode(os.urandom(12)).decode("ascii").rstrip("=")
    hub, jur, hub_colo, hub_do_hint = select_hub_for_target(
        target_host,
        hubs_cfg,
        override_hub=args.hub,
        override_jur=args.jur,
        override_do=args.do_hint,
        override_hub_slot=hub_slot_override,
        hub_monitor=hub_monitor,
    )
    eff_do_hint = None if jur == "eu" else (hub_do_hint or args.do_hint)

    if scorer and scorer.ips:
        leg_ips = scorer.pick_diverse_ips(mp_legs)
    else:
        leg_ips = [DEFAULT_CLEAN_IPS[i % len(DEFAULT_CLEAN_IPS)] for i in range(mp_legs)]

    t0 = time.monotonic()
    session_closed = False
    expected_rx_seq = 0
    max_do_oldest_seq = 0
    rx_buf: dict[int, bytes] = {}
    rx_lock = asyncio.Lock()
    first_seen_ts: collections.OrderedDict[int, float] = collections.OrderedDict()
    tx_ring: collections.deque[tuple[int, bytes]] = collections.deque(maxlen=TX_RING_FRAMES)

    leg_wins = [0] * mp_legs
    leg_gens = [0] * mp_legs
    last_rebind_ts = [0.0] * mp_legs
    rebinding: set[int] = set()
    avoid_ip_until: dict[tuple[int, str], float] = {}
    last_activity_ts = t0
    rebind_tasks: set[asyncio.Task] = set()

    use_h3_down = bool(getattr(args, "h3_down", False))
    h3_legs = max(1, min(4, int(getattr(args, "h3_legs", 4)))) if use_h3_down else 0
    if use_h3_down and scorer:
        h3_ips = scorer.pick_h3_ips(h3_legs)
    else:
        h3_ips = [H3_CLEAN_IPS[i % len(H3_CLEAN_IPS)] for i in range(h3_legs)]
    h3_pending: dict[int, str] = {}
    h3_wins = [0] * h3_legs
    h3_procs: set[asyncio.subprocess.Process] = set()
    h3_tasks: list[asyncio.Task] = []
    parsed_worker = urllib.parse.urlparse(args.worker_url)
    ws_host = parsed_worker.hostname or ""
    h3_base_path = parsed_worker.path.rstrip("/")
    if h3_base_path.endswith("/tcp"):
        h3_base_path = h3_base_path[:-4]

    deduped = 0
    rebind_count = 0
    hedge_triggers = 0
    resume_count = 0
    tx_pkts = tx_bytes = rx_pkts = rx_bytes = 0
    primary_up_idx = 0
    hedge_until_ts = 0.0
    first_rx_chunk = bytearray()
    closed_by = "unknown"
    acked_up_seq = 0
    next_tx_seq = 0
    eof_final_seq: int | None = None
    first_ready = asyncio.Event()
    first_err: list[str] = []
    first_leg2_ms: int | str | None = None
    monitor_wake = asyncio.Event()

    active_slots: dict[int, ConnSlot] = {}
    handoff_slots: set[ConnSlot] = set()
    slot_lock = asyncio.Lock()

    async def deliver_mp_frame(
        idx: int, data: bytes, is_h3: bool = False, slot_obj: ConnSlot | None = None
    ) -> None:
        nonlocal expected_rx_seq, deduped, rx_pkts, rx_bytes, closed_by, session_closed, eof_final_seq, last_activity_ts
        if len(data) < 4:
            return
        seq = struct.unpack("!I", data[:4])[0]
        if seq == MP_FRAME_EOF:
            if len(data) >= 8:
                eof_final_seq = struct.unpack("!I", data[4:8])[0]
                for _ in range(40):
                    if expected_rx_seq >= eof_final_seq or session_closed:
                        break
                    await asyncio.sleep(0.025)
            if not session_closed:
                closed_by = "remote_mp_eof"
            session_closed = True
            first_ready.set()
            monitor_wake.set()
            return
        chunk = data[4:]
        if not chunk:
            return
        now = time.monotonic()
        last_activity_ts = now
        to_write = bytearray()
        overflow = False
        async with rx_lock:
            eff_slot = None if is_h3 else (slot_obj if slot_obj is not None else active_slots.get(idx))
            t_first = first_seen_ts.get(seq)
            if t_first is None:
                first_seen_ts[seq] = now
                if len(first_seen_ts) > 8192:
                    first_seen_ts.popitem(last=False)
                if eff_slot is not None:
                    eff_slot.lag_samples.append(0.0)
            else:
                if eff_slot is not None:
                    eff_slot.lag_samples.append((now - t_first) * 1000.0)

            if seq < expected_rx_seq or seq in rx_buf:
                deduped += 1
                return
            if is_h3:
                h3_wins[idx] += 1
            else:
                leg_wins[idx] += 1
            if seq == expected_rx_seq:
                to_write.extend(chunk)
                expected_rx_seq += 1
                while expected_rx_seq in rx_buf:
                    to_write.extend(rx_buf.pop(expected_rx_seq))
                    expected_rx_seq += 1
            elif len(rx_buf) < RX_BUF_MAX_FRAMES:
                rx_buf[seq] = chunk
            else:
                overflow = True

        if overflow:
            closed_by = "rx_reorder_overflow"
            session_closed = True
            monitor_wake.set()
            return

        if to_write:
            if len(first_rx_chunk) < 256:
                first_rx_chunk.extend(to_write[: 256 - len(first_rx_chunk)])
            rx_pkts += 1
            rx_bytes += len(to_write)
            try:
                client_writer.write(bytes(to_write))
                await client_writer.drain()
            except (ConnectionError, OSError):
                closed_by = "poe_client_rst"
                session_closed = True
                monitor_wake.set()

    def start_slot_tasks(slot: ConnSlot) -> None:
        async def slot_tx() -> None:
            while not slot.closing and not slot.ws.closed:
                raw_frame = await slot.tx_q.get()
                if raw_frame is None:
                    try:
                        await slot.ws.send_binary(struct.pack("!I", MP_FRAME_EOF))
                    except Exception:
                        pass
                    break
                try:
                    await slot.ws.send_raw_frame(raw_frame)
                except Exception:
                    break
                if session_closed and slot.tx_q.empty():
                    break

        async def slot_rx() -> None:
            nonlocal acked_up_seq
            while not session_closed and not slot.closing and not slot.ws.closed:
                msg = await slot.ws.recv_message(on_pong=slot.on_edge_pong)
                if msg is None:
                    break
                set_quickack(slot.up_sock)
                opcode, data = msg
                if opcode not in (0x1, 0x2) or len(data) < 4:
                    continue
                seq = struct.unpack("!I", data[:4])[0]
                if seq == MP_FRAME_PING and len(data) >= 12:
                    sent_us = struct.unpack("!Q", data[4:12])[0]
                    rtt_ms = (time.monotonic_ns() // 1000 - sent_us) / 1000.0
                    slot.rtt_samples.append(rtt_ms)
                    slot.rtt_seq += 1
                    slot.do_ping_sent = 0.0
                    slot.last_pong_ts = time.monotonic()
                    if len(data) >= 16:
                        acked_up_seq = max(acked_up_seq, struct.unpack("!I", data[-4:])[0])
                    continue
                if seq != MP_FRAME_EOF and (slot.max_seq is None or seq > slot.max_seq):
                    slot.max_seq = seq
                await deliver_mp_frame(slot.idx, data, slot_obj=slot)

        async def slot_ping() -> None:
            while not session_closed and not slot.closing and not slot.ws.closed:
                try:
                    await slot.send_do_ping(expected_rx_seq)
                    await slot.send_edge_ping()
                except Exception:
                    break
                await asyncio.sleep(1.0)

        async def slot_watch() -> None:
            ttx = asyncio.create_task(slot_tx())
            trx = asyncio.create_task(slot_rx())
            tpg = asyncio.create_task(slot_ping())
            slot.tasks.extend([ttx, trx, tpg])
            try:
                _, pend = await asyncio.wait({ttx, trx, tpg}, return_when=asyncio.FIRST_COMPLETED)
                for p in pend:
                    p.cancel()
                await asyncio.gather(*pend, return_exceptions=True)
            finally:
                was_closing = slot.closing
                slot.closed = True
                try:
                    await slot.ws.close()
                except Exception:
                    pass
                if not was_closing and not session_closed:
                    monitor_wake.set()

        slot.tasks.append(asyncio.create_task(slot_watch()))

    def is_alive(s: ConnSlot | None) -> bool:
        return bool(s and not s.closed and not s.closing and not s.ws.closed)

    def slot_health(s: ConnSlot, now: float) -> float:
        """Worst of e2e DO RTT, unanswered ping age, and time behind sibling legs."""
        h = s.e2e_ms(now)
        h = 60.0 if h is None else h
        if s.max_seq is not None and s.max_seq + 1 < expected_rx_seq:
            t = first_seen_ts.get(s.max_seq + 1)
            h = max(h, (now - t) * 1000.0 if t is not None else 9999.0)
        return h

    def effective_uplink() -> str:
        used = QUOTA.fraction()
        if used > 0.90:
            return "hedged"
        if used > 0.70 and args.uplink == "all":
            return "dual"
        return args.uplink

    def _active_excludes(idx: int, old_ip: str | None = None) -> tuple[set[str], set[str]]:
        now = time.monotonic()
        sib_ips = {
            s.ip
            for k, s in active_slots.items()
            if k != idx and not s.closed and s.ws and not s.ws.closed
        }
        full = set(sib_ips)
        for (li, ip), exp in list(avoid_ip_until.items()):
            if exp <= now:
                avoid_ip_until.pop((li, ip), None)
            elif li == idx:
                full.add(ip)
        if old_ip:
            full.add(old_ip)
        return sib_ips, full

    def pick_rebind_ip(idx: int, old_ip: str | None = None) -> str:
        if mp_legs >= 4 and idx == mp_legs - 1:
            if not scorer or scorer.fail_counts.get(ORN_PARACHUTE_IP, 0) < 2:
                return ORN_PARACHUTE_IP
        if scorer and scorer.ips:
            sib_ips, full_excl = _active_excludes(idx, old_ip=old_ip)
            cand = scorer.best_alg_ip(exclude=full_excl)
            if cand in full_excl:
                cand = scorer.best_alg_ip(exclude=sib_ips)
            return cand
        return DEFAULT_CLEAN_IPS[idx % len(DEFAULT_CLEAN_IPS)]

    def choose_best_healthy_idx(exclude: set[int] | None = None, prefer_alg: bool = True) -> int | None:
        excl = exclude or set()
        now = time.monotonic()
        candidates: list[tuple[float, int]] = []
        for k in range(mp_legs):
            if k in excl or k in rebinding:
                continue
            s = active_slots.get(k)
            if not is_alive(s):
                continue
            penalty = 8.0 if (prefer_alg and s.edge_colo == "ORN") else 0.0
            candidates.append((slot_health(s, now) + penalty, k))
        if not candidates:
            return None
        candidates.sort()
        return candidates[0][1]

    def replay_tx_ring(slot: ConnSlot, from_seq: int | None) -> int:
        if from_seq is None:
            from_seq = acked_up_seq
        count = 0
        for seq, raw_payload in list(tx_ring):
            if seq >= from_seq:
                if slot.enqueue_raw_frame(build_ws_frame(0x2, raw_payload)):
                    count += 1
        QUOTA.add(msgs=count)
        return count

    async def rebind_leg(idx: int, reason: str, force: bool = False) -> None:
        nonlocal rebind_count, session_closed, closed_by, hedge_until_ts, primary_up_idx, resume_count, max_do_oldest_seq
        if idx in rebinding or session_closed:
            return
        rebinding.add(idx)
        try:
            old_slot = active_slots.get(idx)
            old_alive = is_alive(old_slot)
            old_ip_excl = old_slot.ip if (old_slot and reason != "dead") else None
            last_rebind_ts[idx] = time.monotonic()
            cand_ip = pick_rebind_ip(idx, old_ip=old_ip_excl)
            leg_gens[idx] += 1
            new_gen = leg_gens[idx]

            # Hedge uplink for 2s if the current primary uplink leg is being rotated
            if idx == primary_up_idx:
                alt = choose_best_healthy_idx(exclude={idx}, prefer_alg=True)
                if alt is not None:
                    primary_up_idx = alt
                hedge_until_ts = max(hedge_until_ts, time.monotonic() + 2.0)

            pre = None
            used_standby = False
            if standby is not None and not (mp_legs >= 4 and idx == mp_legs - 1):
                _, excl_ips = _active_excludes(idx, old_ip=old_ip_excl)
                pre = standby.claim(exclude_ips=excl_ips)
                if pre is not None:
                    used_standby = True
                    cand_ip = pre[2]

            t_rb = time.monotonic()
            QUOTA.add(dials=1)
            try:
                new_ws = await WSClient.connect(
                    worker_url=args.worker_url,
                    token=token,
                    target_host=target_host,
                    target_port=target_port,
                    timeout=min(args.timeout, 4.0),
                    connect_ip=cand_ip,
                    race=6,  # TCP-first pre-racing (0 extra DO requests!)
                    cc=args.cc,
                    dscp=args.dscp,
                    do_hint=eff_do_hint,
                    hub=hub,
                    jur=jur,
                    extra_query={
                        "mp": sid,
                        "leg": str(idx),
                        "gen": str(new_gen),
                        "resume_rx": str(expected_rx_seq),
                    },
                    prewarmed=pre,
                    ssl_colo=(scorer.colos.get(cand_ip) if scorer else None),
                )
            except ConnectionError as exc:
                err_s = str(exc)
                if "HTTP 410" in err_s and (
                    not old_alive
                    or "mp_session_evicted" in err_s
                    or "mp_resume_gap" in err_s
                ):
                    closed_by = (
                        "remote_mp_evicted_410"
                        if "mp_session_evicted" in err_s
                        else "remote_mp_closed_410"
                    )
                    session_closed = True
                    monitor_wake.set()
                return
            except Exception:
                avoid_ip_until[(idx, cand_ip)] = time.monotonic() + 20.0
                return

            if scorer is not None:
                scorer.record_live_edge(cand_ip, new_ws.edge_colo, new_ws.leg1_ms)
            if new_ws.do_oldest_seq is not None:
                max_do_oldest_seq = max(max_do_oldest_seq, new_ws.do_oldest_seq)

            new_slot = ConnSlot(idx, new_gen, cand_ip, new_ws)
            new_slot_handed_off = False
            try:
                start_slot_tasks(new_slot)

                # Quality gate BEFORE joining handoff_slots or replaying tx_ring so rejected legs burn 0 uplink quota.
                t_gate = time.monotonic()
                while not new_slot.rtt_samples and time.monotonic() - t_gate < 0.6 and is_alive(new_slot):
                    await asyncio.sleep(0.02)
                if is_alive(old_slot) and not force:
                    new_h = new_slot.rtt_samples[-1] if new_slot.rtt_samples else 9999.0
                    old_h = slot_health(old_slot, time.monotonic())
                    if reason.startswith("slow("):
                        reject = new_h > max(old_h * 0.92, old_h - 8.0)
                    else:
                        # tcp_info / stall / lag: accept any healthy replacement within +20ms and <150ms
                        reject = not (new_h < old_h + 20.0 and new_h < 150.0)
                    if reject:
                        avoid_ip_until[(idx, cand_ip)] = time.monotonic() + 20.0
                        await new_slot.shutdown()
                        return

                async with slot_lock:
                    handoff_slots.add(new_slot)
                    new_slot_handed_off = True
            except BaseException:
                if not new_slot_handed_off:
                    await new_slot.shutdown()
                raise

            # Always resend inputs the DO is still missing (stalled legs may still be "alive").
            replayed = replay_tx_ring(new_slot, max(acked_up_seq, new_ws.do_up_expected_seq or 0))
            if replayed > 0:
                resume_count += 1

            await asyncio.sleep(0.04)
            async with slot_lock:
                active_slots[idx] = new_slot
                handoff_slots.discard(new_slot)
                leg_ips[idx] = cand_ip
                last_rebind_ts[idx] = time.monotonic()

            if old_slot is not None and reason != "dead":
                avoid_ip_until[(idx, old_slot.ip)] = time.monotonic() + 20.0

            # Tear down old_slot asynchronously so stalled sockets never block `rebinding`
            if old_slot is not None:
                old_slot.closing = True
                t_close = asyncio.create_task(old_slot.shutdown())
                rebind_tasks.add(t_close)
                t_close.add_done_callback(rebind_tasks.discard)

            rebind_count += 1
            rb_ms = (time.monotonic() - t_rb) * 1000.0
            old_ip_s = old_slot.ip if old_slot else "none"
            tag = "standby" if used_standby else "race6"
            rep_s = f" replayed={replayed}" if replayed else ""
            print(
                f"  [mp leg#{idx} REBOUND] reason={reason} {old_ip_s}->{cand_ip} "
                f"colo={new_ws.colo} swap={rb_ms:.0f}ms ({tag} tls_reused={new_ws.tls_reused}){rep_s}",
                flush=True,
            )
        finally:
            rebinding.discard(idx)

    async def initial_connect_leg(idx: int, ip: str) -> None:
        nonlocal session_closed, closed_by, max_do_oldest_seq, first_leg2_ms
        for attempt in range(2):
            if session_closed:
                return
            try:
                gen = leg_gens[idx]
                QUOTA.add(dials=1)
                ws = await WSClient.connect(
                    worker_url=args.worker_url,
                    token=token,
                    target_host=target_host,
                    target_port=target_port,
                    timeout=args.timeout,
                    connect_ip=ip,
                    race=args.race,
                    cc=args.cc,
                    dscp=args.dscp,
                    do_hint=eff_do_hint,
                    hub=hub,
                    jur=jur,
                    extra_query={"mp": sid, "leg": str(idx), "gen": str(gen)},
                    ssl_colo=(scorer.colos.get(ip) if scorer else None),
                )
                if scorer is not None:
                    scorer.record_live_edge(ip, ws.edge_colo, ws.leg1_ms)
                if ws.do_oldest_seq is not None:
                    max_do_oldest_seq = max(max_do_oldest_seq, ws.do_oldest_seq)
                slot = ConnSlot(idx, gen, ip, ws)
                async with slot_lock:
                    active_slots[idx] = slot
                start_slot_tasks(slot)
                if next_tx_seq > 0:
                    replay_tx_ring(slot, ws.do_up_expected_seq)
                if first_leg2_ms is None and ws.leg2_ms is not None:
                    first_leg2_ms = ws.leg2_ms
                hs = (time.monotonic() - t0) * 1000.0
                print(
                    f"  [mp leg#{idx} ready] edge={ip} colo={ws.colo} leg1={ws.leg1_ms:.1f}ms "
                    f"leg2={ws.leg2_ms}ms tls_r={int(ws.tls_reused)} hs={hs:.1f}ms",
                    flush=True,
                )
                first_ready.set()
                return
            except Exception as exc:
                if "HTTP 410" in str(exc):
                    closed_by = "remote_mp_closed_410"
                    session_closed = True
                    return
                if not first_ready.is_set():
                    first_err.append(f"leg{idx}({ip}):{exc}")
                if attempt == 0:
                    await asyncio.sleep(0.20)

    init_tasks = [asyncio.create_task(initial_connect_leg(i, leg_ips[i])) for i in range(mp_legs)]

    async def _wait_init() -> bool:
        deadline = time.monotonic() + args.timeout + 2.0
        while not first_ready.is_set():
            if all(t.done() for t in init_tasks):
                break
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            try:
                await asyncio.wait_for(first_ready.wait(), timeout=min(0.15, rem))
            except asyncio.TimeoutError:
                pass
        return first_ready.is_set() and bool(active_slots)

    try:
        init_ok = await _wait_init()
    except asyncio.CancelledError:
        session_closed = True
        for it in init_tasks:
            if not it.done():
                it.cancel()
        await asyncio.gather(*init_tasks, return_exceptions=True)
        await asyncio.gather(*(s.shutdown() for s in list(active_slots.values())), return_exceptions=True)
        try:
            client_writer.close()
            await asyncio.wait_for(client_writer.wait_closed(), timeout=0.5)
        except Exception:
            pass
        raise

    if not init_ok:
        session_closed = True
        for it in init_tasks:
            if not it.done():
                it.cancel()
        await asyncio.gather(*init_tasks, return_exceptions=True)
        for s in list(active_slots.values()):
            await s.shutdown()
        if not args.transparent:
            print(
                f"[!] {peer} -> {target_host}:{target_port} multipath connect failed ({first_err}) "
                f"— closing explicit listener so caller can fail over.",
                file=sys.stderr,
                flush=True,
            )
            client_writer.close()
            return
        print(
            f"[!] {peer} -> {target_host}:{target_port} multipath connect failed ({first_err}) "
            f"— attempting direct Fibre fallback...",
            file=sys.stderr,
            flush=True,
        )
        try:
            d_sock, d_ms, _ = await race_tcp_connect(
                target_host,
                target_port,
                concurrency=2,
                timeout=4.0,
                cc=args.cc,
                dscp=args.dscp,
            )
            await splice_raw_direct(
                peer,
                target_host,
                target_port,
                client_reader,
                client_writer,
                client_sock,
                d_sock,
                d_ms,
                None,
                cc=args.cc,
                dscp=args.dscp,
            )
        except Exception as fb_exc:
            print(
                f"[!] {peer} -> {target_host}:{target_port} direct fallback also failed: {fb_exc}",
                file=sys.stderr,
                flush=True,
            )
            client_writer.close()
        return

    async def run_h3_down_leg(idx: int, ip: str) -> None:
        """Native C ngtcp2 HTTP/3 QUIC (UDP:443) downlink stream with staggered make-before-break rotation."""
        nonlocal session_closed, closed_by
        cur_ip = ip
        ws_port = parsed_worker.port or 443
        gen = 0
        backoff_steps = (0.5, 1.0, 2.0, 5.0, 15.0)
        fail_streak = 0
        logged_streak_err = False
        stopped_410 = False
        rot_interval = 540.0 + idx * 45.0

        async def read_stream_loop(
            stream_ip: str,
            gen_num: int,
            resume_seq: int,
            stop_ev: asyncio.Event,
            ready_ev: asyncio.Event,
        ) -> bool:
            """Returns True if at least one frame/KA arrived, False on startup/transport error."""
            nonlocal session_closed, closed_by, stopped_410, logged_streak_err
            q = {
                "host": target_host,
                "port": str(target_port),
                "mp": sid,
                "leg": str(idx),
                "gen": str(gen_num),
            }
            if not active_slots:
                q["resume_rx"] = str(resume_seq)
            if hub:
                q["hub"] = hub
            if jur:
                q["jur"] = jur
            if eff_do_hint and jur != "eu":
                q["do"] = eff_do_hint
            stream_path = f"{h3_base_path}/h3-down?{urllib.parse.urlencode(q)}"
            url = f"https://{ws_host}{stream_path}"
            cfg = f'url = "{url}"\nheader = "Authorization: Bearer {token}"\n'.encode("utf-8")
            proc = None
            u_writer = None
            got_frame = False
            QUOTA.add(dials=1)
            use_rust = h3_daemon is not None and await h3_daemon.ensure_running()
            if use_rust:
                try:
                    u_reader, u_writer, _meta = await h3_daemon.open_stream(
                        ws_host,
                        ws_port,
                        stream_ip,
                        stream_path,
                        race=getattr(args, "h3_race", 2),
                        dscp=args.dscp,
                        timeout_s=4.5,
                    )
                    while not session_closed and not stop_ev.is_set():
                        try:
                            hdr = await asyncio.wait_for(u_reader.readexactly(8), timeout=25.0)
                        except (asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionError, OSError):
                            break
                        seq, plen = struct.unpack("!II", hdr)
                        if plen > 262144:
                            break
                        body = b""
                        if plen > 0:
                            try:
                                body = await asyncio.wait_for(u_reader.readexactly(plen), timeout=10.0)
                            except (asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionError, OSError):
                                break
                        if not got_frame:
                            got_frame = True
                            ready_ev.set()
                            logged_streak_err = False
                        if seq == MP_FRAME_KA:
                            continue
                        if seq == MP_FRAME_EOF:
                            if not stop_ev.is_set():
                                await deliver_mp_frame(idx, struct.pack("!I", MP_FRAME_EOF) + body, is_h3=True)
                            break
                        if body:
                            await deliver_mp_frame(idx, struct.pack("!I", seq) + body, is_h3=True)
                except asyncio.CancelledError:
                    pass
                except H3StreamError as exc:
                    if exc.status == 410:
                        stopped_410 = True
                    if not logged_streak_err and not stop_ev.is_set() and not session_closed:
                        logged_streak_err = True
                        print(f"  [h3-rust leg#{idx} ({stream_ip}) err] {exc.message}", flush=True)
                except Exception as exc:
                    if not logged_streak_err and not stop_ev.is_set() and not session_closed:
                        logged_streak_err = True
                        print(f"  [h3-rust leg#{idx} ({stream_ip}) err] {exc}", flush=True)
                finally:
                    if u_writer is not None:
                        try:
                            u_writer.close()
                            await asyncio.wait_for(u_writer.wait_closed(), timeout=0.2)
                        except Exception:
                            pass
                return got_frame

            try:
                proc = await asyncio.create_subprocess_exec(
                    "curl",
                    "-sS",
                    "-f",
                    "--connect-timeout",
                    "4",
                    "--http3-only",
                    "--no-buffer",
                    "--connect-to",
                    f"{ws_host}:{ws_port}:{stream_ip}:{ws_port}",
                    "--config",
                    "-",
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                h3_procs.add(proc)
                assert proc.stdin is not None and proc.stdout is not None
                proc.stdin.write(cfg)
                await proc.stdin.drain()
                proc.stdin.close()

                while not session_closed and not stop_ev.is_set():
                    try:
                        # DO emits keepalive every 15s; 25s silence means dead QUIC stream.
                        hdr = await asyncio.wait_for(proc.stdout.readexactly(8), timeout=25.0)
                    except (asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionError, OSError):
                        break
                    seq, plen = struct.unpack("!II", hdr)
                    if plen > 262144:
                        break
                    body = b""
                    if plen > 0:
                        try:
                            body = await asyncio.wait_for(proc.stdout.readexactly(plen), timeout=10.0)
                        except (asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionError, OSError):
                            break
                    if not got_frame:
                        got_frame = True
                        ready_ev.set()
                        logged_streak_err = False
                    if seq == MP_FRAME_KA:
                        continue
                    if seq == MP_FRAME_EOF:
                        if not stop_ev.is_set():
                            await deliver_mp_frame(idx, struct.pack("!I", MP_FRAME_EOF) + body, is_h3=True)
                        break
                    if body:
                        await deliver_mp_frame(idx, struct.pack("!I", seq) + body, is_h3=True)
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
            finally:
                err_text = ""
                err_line = ""
                if proc is not None:
                    # Allow curl to exit & flush stderr naturally (e.g. HTTP 410) before SIGTERM
                    if not stop_ev.is_set() and not session_closed and proc.returncode is None:
                        try:
                            await asyncio.wait_for(proc.wait(), timeout=0.15)
                        except asyncio.TimeoutError:
                            pass
                    await _terminate_proc(proc)
                    h3_procs.discard(proc)
                    if proc.stderr is not None and not stop_ev.is_set() and not session_closed:
                        try:
                            raw_err = await asyncio.wait_for(proc.stderr.read(1024), timeout=0.2)
                            if raw_err:
                                err_text = raw_err.decode("utf-8", errors="replace").strip()
                                err_line = err_text.splitlines()[0][:140] if err_text else ""
                        except Exception:
                            pass
                if err_text:
                    if " 410" in err_text or "error: 410" in err_text:
                        stopped_410 = True
                    if not logged_streak_err:
                        logged_streak_err = True
                        print(f"  [h3 leg#{idx} ({stream_ip}) err] {err_line}", flush=True)
            return got_frame

        # Clean continuous staggered make-before-break rotation (beats CF 15-min DO eviction indefinitely).
        cur_stop = asyncio.Event()
        cur_ready = asyncio.Event()
        cur_task = asyncio.create_task(read_stream_loop(cur_ip, gen, expected_rx_seq, cur_stop, cur_ready))
        rot_deadline = time.monotonic() + rot_interval
        last_h3_check = time.monotonic() + idx * 7.5
        try:
            while not session_closed and not stopped_410:
                await asyncio.sleep(0.25)
                if session_closed or stopped_410:
                    break
                if cur_task.done():
                    had_frame = False
                    try:
                        had_frame = bool(cur_task.result())
                    except Exception:
                        had_frame = False
                    if stopped_410 or session_closed:
                        break
                    if had_frame:
                        fail_streak = 0
                        delay = backoff_steps[0]
                    else:
                        delay = backoff_steps[min(fail_streak, len(backoff_steps) - 1)]
                        fail_streak += 1
                        # Swap away from a dead H3 IP mid-session using live EdgePoolScorer pool
                        if fail_streak >= 2 and scorer is not None:
                            pool = scorer.pick_h3_ips(max(h3_legs, 4))
                            alts = [cand for cand in pool if cand != cur_ip]
                            if alts:
                                cur_ip = alts[(idx + fail_streak) % len(alts)]
                                h3_ips[idx] = cur_ip
                                logged_streak_err = False
                    await asyncio.sleep(delay)
                    if session_closed or stopped_410:
                        break
                    gen += 1
                    cur_stop = asyncio.Event()
                    cur_ready = asyncio.Event()
                    cur_task = asyncio.create_task(read_stream_loop(cur_ip, gen, expected_rx_seq, cur_stop, cur_ready))
                    rot_deadline = time.monotonic() + rot_interval
                else:
                    now_h3 = time.monotonic()
                    h3_ip_bad = False
                    if scorer is not None and now_h3 - last_h3_check >= 30.0:
                        last_h3_check = now_h3
                        best_h3 = min(scorer.h3_rtt_ms.values(), default=None)
                        cur_ms = scorer.h3_rtt_ms.get(cur_ip)
                        h3_ip_bad = (
                            scorer.h3_fail_counts.get(cur_ip, 0) >= 2
                            or (best_h3 is not None and cur_ms is not None and cur_ms > max(best_h3 * 2.5, 120.0))
                        )
                    if now_h3 >= rot_deadline or h3_ip_bad:
                        next_ip = cur_ip
                        if scorer is not None:
                            pool = scorer.pick_h3_ips(max(h3_legs, 4))
                            in_use_h3 = {h3_ips[j] for j in range(h3_legs) if j != idx} | {
                                ip for j, ip in h3_pending.items() if j != idx
                            }
                            next_ip = next(
                                (c for c in pool if c not in in_use_h3),
                                pool[0] if pool else cur_ip,
                            )
                        h3_pending[idx] = next_ip
                        try:
                            gen += 1
                            next_stop = asyncio.Event()
                            next_ready = asyncio.Event()
                            next_task = asyncio.create_task(read_stream_loop(next_ip, gen, expected_rx_seq, next_stop, next_ready))
                            # Wait for next_task's first frame/KA (4s cap) before cancelling cur_task
                            ready_wait = asyncio.create_task(next_ready.wait())
                            _, pend = await asyncio.wait(
                                {ready_wait, next_task},
                                timeout=4.0,
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                            if not ready_wait.done():
                                ready_wait.cancel()
                            await asyncio.gather(ready_wait, return_exceptions=True)

                            if next_ready.is_set() or cur_task.done():
                                cur_stop.set()
                                cur_task.cancel()
                                await asyncio.gather(cur_task, return_exceptions=True)
                                cur_ip = next_ip
                                h3_ips[idx] = cur_ip
                                cur_stop = next_stop
                                cur_ready = next_ready
                                cur_task = next_task
                                rot_deadline = time.monotonic() + rot_interval
                            else:
                                # New H3 leg failed to come up in 4s while old leg is still healthy; keep old leg & retry soon
                                next_stop.set()
                                next_task.cancel()
                        finally:
                            h3_pending.pop(idx, None)
                            await asyncio.gather(next_task, return_exceptions=True)
                            rot_deadline = time.monotonic() + 30.0
        finally:
            cur_stop.set()
            if not cur_task.done():
                cur_task.cancel()
            await asyncio.gather(cur_task, return_exceptions=True)

    if use_h3_down:
        for hi, hip in enumerate(h3_ips):
            h3_tasks.append(asyncio.create_task(run_h3_down_leg(hi, hip)))

    # Pick initial primary uplink leg (prefer ALG)
    p0 = choose_best_healthy_idx(prefer_alg=True)
    if p0 is not None:
        primary_up_idx = p0
    hub_tag = f"{hub}({hub_colo or jur or 'eu'})" if hub else (f"do={eff_do_hint}" if eff_do_hint else "auto")
    h3_eng = "rust" if (h3_daemon is not None and h3_daemon.ready) else "curl"
    h3_banner = f" H3-DOWN[{h3_eng}]={h3_ips}" if use_h3_down else ""
    print(
        f"[+] {peer} -> {target_host}:{target_port} via ULTRA v3.4 {mp_legs}L [{hub_tag}] "
        f"uplink={args.uplink} WS=[{' + '.join(leg_ips)}]{h3_banner} sid={sid}",
        flush=True,
    )
    t_open = time.monotonic()

    def spawn_rebind(idx: int, reason: str, force: bool = False) -> None:
        if idx in rebinding or session_closed:
            return
        t = asyncio.create_task(rebind_leg(idx, reason=reason, force=force))
        rebind_tasks.add(t)
        t.add_done_callback(rebind_tasks.discard)

    async def emergency_recover_all() -> bool:
        """Keep PoE alive across total ISP micro-flaps / Fibre<->4G failover (up to 12s)."""
        nonlocal session_closed, closed_by, resume_count, max_do_oldest_seq
        print(f"  [mp FLAP] all legs lost — holding PoE socket open for 12s resume_rx={expected_rx_seq}...", flush=True)
        deadline = time.monotonic() + 12.0
        while not session_closed and time.monotonic() < deadline:
            cands = scorer.ranked_ips() if (scorer and scorer.ips) else list(DEFAULT_CLEAN_IPS)
            # ALWAYS include ORN_PARACHUTE_IP in recovery candidates (never slice it off!)
            try_ips = list(cands[:3])
            if ORN_PARACHUTE_IP not in try_ips:
                try_ips.append(ORN_PARACHUTE_IP)
            for ip in cands[3:]:
                if len(try_ips) >= 5:
                    break
                if ip not in try_ips:
                    try_ips.append(ip)
            for ip in try_ips:
                if session_closed:
                    return False
                leg_gens[0] += 1
                QUOTA.add(dials=1)
                try:
                    ws = await WSClient.connect(
                        worker_url=args.worker_url,
                        token=token,
                        target_host=target_host,
                        target_port=target_port,
                        timeout=2.5,
                        connect_ip=ip,
                        race=4,
                        cc=args.cc,
                        dscp=args.dscp,
                        do_hint=eff_do_hint,
                        hub=hub,
                        jur=jur,
                        extra_query={
                            "mp": sid,
                            "leg": "0",
                            "gen": str(leg_gens[0]),
                            "resume_rx": str(expected_rx_seq),
                        },
                    )
                    if ws.do_oldest_seq is not None:
                        max_do_oldest_seq = max(max_do_oldest_seq, ws.do_oldest_seq)
                    slot = ConnSlot(0, leg_gens[0], ip, ws)
                    async with slot_lock:
                        active_slots[0] = slot
                        leg_ips[0] = ip
                    start_slot_tasks(slot)
                    replayed = replay_tx_ring(slot, ws.do_up_expected_seq)
                    resume_count += 1
                    print(
                        f"  [mp RESUMED] edge={ip} colo={ws.colo} replayed_up={replayed} resume_rx={expected_rx_seq}!",
                        flush=True,
                    )
                    # Bring remaining legs back asynchronously
                    for k in range(1, mp_legs):
                        spawn_rebind(k, reason="post_flap", force=True)
                    return True
                except ConnectionError as exc:
                    if "HTTP 410" in str(exc):
                        closed_by = "remote_mp_closed_410"
                        session_closed = True
                        return False
                except Exception:
                    continue
            await asyncio.sleep(0.35)
        closed_by = "all_mp_legs_lost_12s"
        session_closed = True
        return False

    async def lane_monitor() -> None:
        nonlocal session_closed, closed_by, primary_up_idx, hedge_until_ts, hedge_triggers, resume_count
        last_telem_ts = time.monotonic()
        hol_gap_seq: int | None = None
        hol_gap_since = 0.0
        hol_rebind_ts = 0.0
        up_stall_seq: int | None = None
        up_stall_since = 0.0
        up_last_replay_ts = 0.0

        while not session_closed:
            try:
                await asyncio.wait_for(monitor_wake.wait(), timeout=0.25)
            except asyncio.TimeoutError:
                pass
            monitor_wake.clear()
            if session_closed:
                break

            now = time.monotonic()
            alive_count = sum(1 for s in active_slots.values() if is_alive(s))
            if alive_count == 0:
                if any(not t.done() for t in init_tasks) or rebinding:
                    await asyncio.sleep(0.20)
                    continue
                ok = await emergency_recover_all()
                if not ok:
                    break
                continue

            # Downlink rx_buf head-of-line gap watchdog
            if rx_buf:
                if max_do_oldest_seq > expected_rx_seq:
                    closed_by = f"rx_hol_evicted(need={expected_rx_seq}<oldest={max_do_oldest_seq})"
                    session_closed = True
                    break
                if hol_gap_seq != expected_rx_seq:
                    hol_gap_seq = expected_rx_seq
                    hol_gap_since = now
                    hol_rebind_ts = 0.0
                else:
                    gap_age = now - hol_gap_since
                    if gap_age > 5.0:
                        closed_by = f"rx_hol_stall_5s(seq={expected_rx_seq})"
                        session_closed = True
                        break
                    if gap_age > 1.5 and (hol_rebind_ts == 0.0 or (now - hol_rebind_ts) > 1.6) and not rebinding:
                        # Force-rebind worst alive leg with resume_rx=expected_rx_seq to recover missing frame
                        worst_idx = max(
                            (k for k in range(mp_legs) if is_alive(active_slots.get(k))),
                            key=lambda k: slot_health(active_slots[k], now),
                            default=0,
                        )
                        spawn_rebind(worst_idx, reason=f"rx_hol_gap({expected_rx_seq})", force=True)
                        hol_rebind_ts = now
            else:
                hol_gap_seq = None
                hol_gap_since = 0.0
                hol_rebind_ts = 0.0

            # Uplink unacked stall watchdog: replay tx_ring[acked_up_seq:] if DO ACK stalls >1.2s
            if acked_up_seq < next_tx_seq:
                if up_stall_seq != acked_up_seq:
                    up_stall_seq = acked_up_seq
                    up_stall_since = now
                elif (now - up_stall_since) > 1.2 and (now - up_last_replay_ts) > 1.2:
                    best_idx = choose_best_healthy_idx(prefer_alg=True)
                    if best_idx is not None:
                        replayed = replay_tx_ring(active_slots[best_idx], acked_up_seq)
                        up_last_replay_ts = now
                        hedge_until_ts = max(hedge_until_ts, now + 2.0)
                        if replayed > 0:
                            resume_count += 1
            else:
                up_stall_seq = None
                up_stall_since = 0.0

            if now - last_telem_ts >= 10.0:
                last_telem_ts = now
                t_parts: list[str] = []
                mode_now = effective_uplink()
                for k in range(mp_legs):
                    s = active_slots.get(k)
                    if not is_alive(s):
                        t_parts.append(f"L{k}=DOWN")
                    else:
                        e_s = f"{s.latest_edge_rtt():.0f}" if s.latest_edge_rtt() is not None else "?"
                        star = "*" if k == primary_up_idx and mode_now != "all" else ""
                        t_parts.append(f"L{k}{star}({s.edge_colo}:e{e_s}/EU{slot_health(s, now):.0f}ms)")
                raw_best_eu = min(
                    (s.rtt_samples[-1] for s in active_slots.values() if is_alive(s) and s.rtt_samples),
                    default=None,
                )
                if hub_monitor is not None and hub and raw_best_eu is not None:
                    hub_monitor.record_live_rtt(hub, min(raw_best_eu, 600.0))
                elapsed_s = int(now - t_open)
                h3_tag = f" h3={sum(h3_wins)}" if use_h3_down else ""
                print(
                    f"  [mp live {elapsed_s}s] " + " ".join(t_parts)
                    + f" | up={mode_now}{h3_tag} hedges={hedge_triggers} rebounds={rebind_count} "
                    f"quota~{QUOTA.fraction() * 100:.1f}%",
                    flush=True,
                )

            for idx in range(mp_legs):
                if session_closed or idx in rebinding:
                    continue
                slot = active_slots.get(idx)
                is_dead = not is_alive(slot)
                if is_dead:
                    if any(not t.done() for t in init_tasks) and slot is None:
                        continue
                    if now - last_rebind_ts[idx] < 2.0:
                        continue
                    spawn_rebind(idx, reason="dead", force=True)
                    continue

                ti = slot.sample_tcp_info()
                is_orn = slot.edge_colo == "ORN"
                health = slot_health(slot, now)
                best = min(
                    (slot_health(s, now) for k, s in active_slots.items() if k != idx and is_alive(s)),
                    default=None,
                )
                if best is None:
                    continue  # last leg standing

                # Primary failover in non-all uplink modes + resend of unacked inputs when needed
                mode_now = effective_uplink()
                if mode_now != "all" and idx == primary_up_idx:
                    if mode_now == "dual":
                        # Dual mode already sends every frame on 2 legs; avoid replay spam on mild ti[1] > 2 bursts
                        bad_ti = ti is not None and (ti[0] >= 3 or ti[3] >= 2)
                    else:
                        bad_ti = ti is not None and (ti[0] != 0 or ti[3] > 0 or ti[1] > 2 or ti[2] > 25.0)
                    if bad_ti or health > best + 30.0:
                        fresh = now >= hedge_until_ts
                        hedge_until_ts = max(hedge_until_ts, now + 2.0)
                        alt = choose_best_healthy_idx(exclude={idx}, prefer_alg=True)
                        if alt is not None:
                            primary_up_idx = alt
                            if fresh:
                                hedge_triggers += 1
                                if mode_now != "dual" and acked_up_seq < next_tx_seq:
                                    replay_tx_ring(active_slots[alt], acked_up_seq)

                if slot.rtt_seq != slot._checked_rtt_seq:
                    slot._checked_rtt_seq = slot.rtt_seq
                    slot.bad_ticks = slot.bad_ticks + 1 if health > max(best * 1.8, best + 70.0) else 0
                if not args.rebind or rebinding or now - last_rebind_ts[idx] < 6.0 or now - last_activity_ts > 10.0:
                    continue  # strictly 1 quality rebind at a time, suppress while idle

                base_eu = best if best < 200.0 else 30.0
                lag_thresh = (
                    max(75.0, min(110.0, base_eu + 30.0))
                    if is_orn
                    else max(55.0, min(95.0, base_eu + 25.0))
                )
                reason = None
                if slot.pings_sent > 0 and (slot.missed_pongs >= 2 or (now - slot.last_pong_ts) > 3.5):
                    reason = f"stall({slot.missed_pongs}miss/{now - slot.last_pong_ts:.1f}s)"
                elif ti is not None and (
                    ti[3] >= 2
                    or ti[0] >= 3
                    or (not use_h3_down and ti[4] >= 10 and slot.tail_lag_bad(lag_thresh, n=3))
                ):
                    reason = f"tcp_info(ca={ti[0]}/ret+{ti[3]}/ooo+{ti[4]})"
                elif slot.bad_ticks >= 3 or health > best + 400.0:
                    slot.bad_ticks = 0
                    reason = f"slow({health:.0f}ms vs {best:.0f}ms)"
                elif (
                    use_h3_down
                    and slot.max_seq is not None
                    and slot.max_seq + 1 < expected_rx_seq
                    and health > 3000.0
                ):
                    reason = f"h3_lag({health:.0f}ms)"
                elif slot.tail_lag_bad(lag_thresh, n=3):
                    reason = f"lag({slot.tail_lag_mean(3):.0f}ms>{lag_thresh:.0f}ms)"

                if reason:
                    spawn_rebind(idx, reason=reason, force=False)

    async def pump_client_up() -> None:
        nonlocal tx_pkts, tx_bytes, closed_by, session_closed, primary_up_idx, next_tx_seq, last_activity_ts
        tx_seq = 0
        try:
            while not session_closed:
                data = await client_reader.read(BUF_SIZE)
                if not data:
                    closed_by = "poe_client_eof"
                    session_closed = True
                    monitor_wake.set()
                    for s in list(active_slots.values()) + list(handoff_slots):
                        s.enqueue_raw_frame(None)
                    break
                set_quickack(client_sock)
                last_activity_ts = time.monotonic()
                raw_payload = struct.pack("!I", tx_seq) + data
                tx_ring.append((tx_seq, raw_payload))
                tx_seq += 1
                next_tx_seq = tx_seq
                tx_pkts += 1
                tx_bytes += len(data)

                # Pre-mask ONCE and fan out zero-copy across selected legs!
                masked_frame = build_ws_frame(0x2, raw_payload)
                now = time.monotonic()

                targets: list[ConnSlot] = []
                mode_now = effective_uplink()
                if mode_now == "all":
                    targets = [
                        s for s in list(active_slots.values()) + list(handoff_slots)
                        if not s.closed and not s.ws.closed
                    ]
                elif mode_now == "dual" or now < hedge_until_ts or rebinding:
                    p_slot = active_slots.get(primary_up_idx)
                    if not p_slot or p_slot.closed or p_slot.ws.closed:
                        new_p = choose_best_healthy_idx(prefer_alg=True)
                        if new_p is not None:
                            primary_up_idx = new_p
                            p_slot = active_slots.get(primary_up_idx)
                    if p_slot and not p_slot.closed and not p_slot.ws.closed:
                        targets.append(p_slot)
                    sec_idx = choose_best_healthy_idx(exclude={primary_up_idx}, prefer_alg=True)
                    if sec_idx is not None:
                        targets.append(active_slots[sec_idx])
                    targets.extend(s for s in handoff_slots if not s.closed and s not in targets)
                else:
                    # 1x clean ALG uplink (4x free downlink)
                    p_slot = active_slots.get(primary_up_idx)
                    if not p_slot or p_slot.closed or p_slot.ws.closed:
                        new_p = choose_best_healthy_idx(prefer_alg=True)
                        if new_p is not None:
                            primary_up_idx = new_p
                            p_slot = active_slots.get(primary_up_idx)
                    if p_slot and not p_slot.closed and not p_slot.ws.closed:
                        targets.append(p_slot)
                    targets.extend(s for s in handoff_slots if not s.closed and s not in targets)

                sent_any = False
                for s in targets:
                    if s.enqueue_raw_frame(masked_frame):
                        sent_any = True
                        QUOTA.add(msgs=1)
                    elif is_alive(s):
                        spawn_rebind(s.idx, reason="tx_q_full", force=True)
                if not sent_any:
                    # Fallback: try any alive leg immediately
                    for s in list(active_slots.values()):
                        if not s.closed and not s.ws.closed and s.enqueue_raw_frame(masked_frame):
                            QUOTA.add(msgs=1)
                            primary_up_idx = s.idx
                            break
        except Exception as exc:
            closed_by = f"poe_client_{type(exc).__name__}"
            session_closed = True
            monitor_wake.set()

    up_task = asyncio.create_task(pump_client_up())
    mon_task = asyncio.create_task(lane_monitor())
    try:
        while not session_closed:
            if up_task.done():
                break
            await asyncio.sleep(0.1)
    except asyncio.CancelledError:
        closed_by = "bridge_shutdown"
        raise
    finally:
        session_closed = True
        monitor_wake.set()
        for t in (up_task, mon_task, *init_tasks, *rebind_tasks, *h3_tasks):
            if not t.done():
                t.cancel()
        await asyncio.gather(up_task, mon_task, *init_tasks, *rebind_tasks, *h3_tasks, return_exceptions=True)
        if h3_procs:
            await asyncio.gather(*(_terminate_proc(p) for p in list(h3_procs)), return_exceptions=True)
            h3_procs.clear()

        all_slots = list(active_slots.values()) + list(handoff_slots)
        try:
            await asyncio.wait_for(
                asyncio.gather(*(s.shutdown() for s in all_slots), return_exceptions=True),
                timeout=1.0,
            )
        except asyncio.TimeoutError:
            pass
        try:
            client_writer.close()
            await asyncio.wait_for(client_writer.wait_closed(), timeout=1.0)
        except Exception:
            pass
        QUOTA.flush()
    dur = time.monotonic() - t_open
    ip_log_path = getattr(args, "ip_log", "")
    if ip_log_path:
        append_ip_log(
            ip_log_path,
            {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "ip": target_host,
                "port": target_port,
                "subnet": ".".join(target_host.split(".")[:3]) + ".0/24",
                "hub": hub,
                "hub_colo": hub_colo,
                "leg2_ms": first_leg2_ms,
                "dur_s": round(dur, 1),
                "closed_by": closed_by,
                "wins_ws": sum(leg_wins),
                "wins_h3": sum(h3_wins) if use_h3_down else 0,
            },
        )
    wins_str = ", ".join(f"{leg_ips[i]}:{leg_wins[i]}" for i in range(mp_legs))
    h3_str = ""
    if use_h3_down:
        h3_w = ", ".join(f"{h3_ips[i]}:{h3_wins[i]}" for i in range(h3_legs))
        h3_str = f" wins_h3=[{h3_w}]"
    print(
        f"[-] {peer} -> {target_host}:{target_port} [v3.4 {mp_legs}L{'+H3' if use_h3_down else ''}/{args.uplink}] "
        f"closed after {dur:.1f}s ({closed_by}) wins_ws=[{wins_str}]{h3_str} "
        f"deduped={deduped} hedges={hedge_triggers} rebounds={rebind_count} resumes={resume_count} "
        f"quota~{QUOTA.fraction() * 100:.1f}% tx={tx_pkts}p/{tx_bytes}B rx={rx_pkts}p/{rx_bytes}B",
        flush=True,
    )
    if dur < 3.0 and rx_bytes > 0 and first_rx_chunk:
        print(
            f"  [mp diag] fast-close first_rx_len={len(first_rx_chunk)} "
            f"ascii='{_safe_ascii_preview(bytes(first_rx_chunk), 120)}'",
            flush=True,
        )


async def handle_client(
    client_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    args: argparse.Namespace,
    token: str,
    explicit_target: tuple[str, int] | None,
    scorer: EdgePoolScorer | None = None,
    standby: StandbySocketPool | None = None,
    hubs_cfg: dict | None = None,
    h3_daemon: H3QuicDaemon | None = None,
    hub_slot_override: str | None = None,
    hub_monitor: HubHealthMonitor | None = None,
) -> None:
    peer = client_writer.get_extra_info("peername")
    sock = client_writer.get_extra_info("socket")
    set_nodelay(sock)
    set_quickack(sock)

    try:
        if args.transparent:
            target_host, target_port = get_original_dst(sock)
            _, listen_port = parse_hostport(args.listen)
            if target_host.startswith("127.") and target_port == listen_port:
                raise RuntimeError("self-redirect loop detected")
        else:
            assert explicit_target is not None
            target_host, target_port = explicit_target
    except Exception as exc:
        print(f"[!] {peer}: failed to resolve destination: {exc}", file=sys.stderr, flush=True)
        client_writer.close()
        return

    if args.transparent and args.smart_direct_ms > 0:
        try:
            d_sock, d_ms, _ = await race_tcp_connect(
                target_host,
                target_port,
                concurrency=2,
                timeout=args.smart_direct_ms / 1000.0,
                cc=args.cc,
                dscp=args.dscp,
            )
            await splice_raw_direct(
                peer,
                target_host,
                target_port,
                client_reader,
                client_writer,
                sock,
                d_sock,
                d_ms,
                args.smart_direct_ms,
                cc=args.cc,
                dscp=args.dscp,
            )
            return
        except Exception:
            pass

    if args.multipath:
        await handle_multipath_session(
            peer,
            target_host,
            target_port,
            client_reader,
            client_writer,
            sock,
            args,
            token,
            scorer,
            standby,
            hubs_cfg,
            h3_daemon=h3_daemon,
            hub_slot_override=hub_slot_override,
            hub_monitor=hub_monitor,
        )
        return

    hub, jur, _, hub_do_hint = select_hub_for_target(
        target_host,
        hubs_cfg,
        override_hub=args.hub,
        override_jur=args.jur,
        override_do=args.do_hint,
        override_hub_slot=hub_slot_override,
        hub_monitor=hub_monitor,
    )
    eff_do_hint = None if jur == "eu" else (hub_do_hint or args.do_hint)
    t0 = time.monotonic()
    try:
        ws = await connect_ws_smart_pool(
            args, token, target_host, target_port, scorer, hub=hub, jur=jur, do_hint=eff_do_hint
        )
    except Exception as exc:
        if not args.transparent:
            print(
                f"[!] {peer} -> {target_host}:{target_port} connect failed ({exc}) "
                f"— closing explicit listener so caller can fail over.",
                file=sys.stderr,
                flush=True,
            )
            client_writer.close()
            try:
                await client_writer.wait_closed()
            except Exception:
                pass
            return
        print(
            f"[!] {peer} -> {target_host}:{target_port} connect failed ({exc}) — attempting direct Fibre fallback...",
            file=sys.stderr,
            flush=True,
        )
        try:
            d_sock, d_ms, _ = await race_tcp_connect(
                target_host,
                target_port,
                concurrency=2,
                timeout=4.0,
                cc=args.cc,
                dscp=args.dscp,
            )
            await splice_raw_direct(
                peer,
                target_host,
                target_port,
                client_reader,
                client_writer,
                sock,
                d_sock,
                d_ms,
                None,
                cc=args.cc,
                dscp=args.dscp,
            )
        except Exception as fb_exc:
            print(
                f"[!] {peer} -> {target_host}:{target_port} direct fallback also failed: {fb_exc}",
                file=sys.stderr,
                flush=True,
            )
            client_writer.close()
            try:
                await client_writer.wait_closed()
            except Exception:
                pass
        return

    hs_ms = (time.monotonic() - t0) * 1000.0
    print(
        f"[+] {peer} -> {target_host}:{target_port} via edge={ws.edge_ip} colo={ws.colo or '?'} "
        f"cc={args.cc} tls_r={int(ws.tls_reused)} (leg1={ws.leg1_ms:.1f}ms sport={ws.src_port} race={args.race} | "
        f"leg2={ws.leg2_ms or '?'}ms tries={ws.leg2_tries or '1'} | total_hs={hs_ms:.1f}ms)",
        flush=True,
    )

    ws.close_info = ""
    closed_by = "unknown"
    t_open = time.monotonic()
    tx_pkts = tx_bytes = rx_pkts = rx_bytes = 0
    up_sock = ws.writer.get_extra_info("socket")

    async def client_to_ws() -> None:
        nonlocal closed_by, tx_pkts, tx_bytes
        try:
            while True:
                data = await client_reader.read(BUF_SIZE)
                if not data:
                    closed_by = "poe_client_eof"
                    break
                set_quickack(sock)
                tx_pkts += 1
                tx_bytes += len(data)
                await ws.send_binary(data)
        except (ConnectionError, OSError) as exc:
            closed_by = f"poe_client_err({type(exc).__name__})"
        except asyncio.CancelledError:
            pass

    async def ws_to_client() -> None:
        nonlocal closed_by, rx_pkts, rx_bytes
        try:
            while True:
                msg = await ws.recv_message()
                if msg is None:
                    closed_by = ws.close_info or "cf_ws_eof"
                    break
                set_quickack(up_sock)
                opcode, payload = msg
                if opcode in (0x1, 0x2) and payload:
                    rx_pkts += 1
                    rx_bytes += len(payload)
                    client_writer.write(payload)
                    await client_writer.drain()
        except (ConnectionError, OSError) as exc:
            closed_by = f"cf_ws_err({type(exc).__name__})"
        except asyncio.CancelledError:
            pass

    async def ws_keepalive() -> None:
        try:
            while not ws.closed:
                await asyncio.sleep(20.0)
                if ws.closed:
                    break
                await ws.send_control(0x9, b"ka")
        except (ConnectionError, OSError, asyncio.CancelledError):
            pass

    t_up = asyncio.create_task(client_to_ws())
    t_dn = asyncio.create_task(ws_to_client())
    t_ka = asyncio.create_task(ws_keepalive())
    try:
        _, pending = await asyncio.wait({t_up, t_dn}, return_when=asyncio.FIRST_COMPLETED)
        t_ka.cancel()
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, t_ka, return_exceptions=True)
    finally:
        await ws.close()
        try:
            client_writer.close()
            await asyncio.wait_for(client_writer.wait_closed(), timeout=2.0)
        except Exception:
            pass
        dur = time.monotonic() - t_open
        print(
            f"[-] {peer} -> {target_host}:{target_port} closed after {dur:.1f}s ({closed_by}) "
            f"tx={tx_pkts}p/{tx_bytes}B rx={rx_pkts}p/{rx_bytes}B",
            flush=True,
        )


def _default_h3_bin() -> str | None:
    cand = pathlib.Path(__file__).resolve().parent / "poe-h3-quic"
    if cand.is_file() and os.access(cand, os.X_OK):
        return str(cand)
    return None


def _default_h3_sock(token_file: str | None) -> str:
    if token_file:
        tdir = pathlib.Path(token_file).resolve().parent
        cand_dir = tdir / "h3"
        try:
            cand_dir.mkdir(mode=0o700, exist_ok=True)
            if os.access(cand_dir, os.W_OK | os.X_OK):
                return str(cand_dir / f"h3-{os.getpid()}.sock")
        except OSError:
            pass
    return f"/tmp/poe-h3-{os.getpid()}.sock"


async def _start_h3_daemon(
    args: argparse.Namespace,
    token: str,
) -> tuple[H3QuicDaemon | None, str | None]:
    """Start native Rust H3 QUIC daemon if enabled and available. Returns (daemon, tmp_dir_to_clean)."""
    if not getattr(args, "h3_down", False) or getattr(args, "no_h3_rust", False):
        return None, None
    bin_path = getattr(args, "h3_bin", "") or _default_h3_bin()
    if not bin_path or not (os.path.isfile(bin_path) and os.access(bin_path, os.X_OK)):
        return None, None
    tmp_dir: str | None = None
    tf = getattr(args, "token_file", "") or ""
    if not tf or not os.path.isfile(tf):
        import tempfile

        tmp_dir = tempfile.mkdtemp(prefix="poe-h3-tok-")
        os.chmod(tmp_dir, 0o700)
        tf = os.path.join(tmp_dir, "token")
        fd = os.open(tf, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(token)
    sock_path = getattr(args, "h3_sock", "") or _default_h3_sock(getattr(args, "token_file", "") or None)
    daemon = H3QuicDaemon(bin_path=bin_path, sock_path=sock_path, token_file=tf, dscp=args.dscp)
    ok = await daemon.start()
    if not ok:
        if tmp_dir:
            import shutil

            shutil.rmtree(tmp_dir, ignore_errors=True)
        return None, None
    return daemon, tmp_dir


async def run_probe_multipath(
    args: argparse.Namespace,
    token: str,
    target_host: str,
    target_port: int,
    hubs_cfg: dict | None,
) -> int:
    mp_legs = max(2, min(4, int(args.mp_legs)))
    if args.connect_ips:
        pool_ips = [x.strip() for x in args.connect_ips.split(",") if x.strip()]
    elif args.connect_ip:
        pool_ips = [args.connect_ip]
    else:
        pool_ips = list(DEFAULT_CLEAN_IPS)

    h3_daemon, h3_tmp_dir = await _start_h3_daemon(args, token)
    try:
        scorer = EdgePoolScorer(
            pool_ips,
            args.worker_url,
            cc=args.cc,
            dscp=args.dscp,
            check_h3=args.h3_down,
            h3_daemon=h3_daemon,
        )
        await scorer.score_once()
        leg_ips = scorer.pick_diverse_ips(mp_legs)
        hub, jur, hub_colo, hub_do_hint = select_hub_for_target(
            target_host,
            hubs_cfg,
            override_hub=args.hub,
            override_jur=args.jur,
            override_do=args.do_hint,
        )
        eff_do_hint = None if jur == "eu" else (hub_do_hint or args.do_hint)
        sid = base64.urlsafe_b64encode(os.urandom(12)).decode("ascii").rstrip("=")

        # Warm standby socket pool for testing sub-60ms standby rebind!
        standby = StandbySocketPool(args.worker_url, scorer, cc=args.cc, dscp=args.dscp, refresh_s=15.0)
        await standby._warm_one()

        h3_eng = "rust" if (h3_daemon is not None and h3_daemon.ready) else ("curl" if args.h3_down else "off")
        print(f"\n=== Gaming-Relay ULTRA v3.4 MULTIPATH probe ({mp_legs}-leg, h3_engine={h3_eng}) ===")
        print(f"Worker : {args.worker_url}")
        print(f"Target : {target_host}:{target_port}  sid={sid}  hub={hub or 'ephemeral'}({hub_colo or jur or eff_do_hint or 'auto'}) jur={jur} do={eff_do_hint}")
        print(f"Legs   : {leg_ips}  uplink={args.uplink}  cc={args.cc}  dscp={'on' if args.dscp else 'off'}  test_rebind={args.test_rebind}")

        if args.h3_down:
            parsed_w = urllib.parse.urlparse(args.worker_url)
            w_host = parsed_w.hostname or ""
            w_port = parsed_w.port or 443
            w_base = parsed_w.path.rstrip("/")
            if w_base.endswith("/tcp"):
                w_base = w_base[:-4]
            h3_ips = scorer.pick_h3_ips(args.h3_legs)
            h3_probe_q = urllib.parse.urlencode(
                {
                    "host": target_host,
                    "port": str(target_port),
                    "mp": sid,
                    "leg": "0",
                    "gen": "0",
                    "resume_rx": "0",
                    **({"hub": hub} if hub else {}),
                    **({"jur": jur} if jur else {}),
                    **({"do": eff_do_hint} if (eff_do_hint and jur != "eu") else {}),
                }
            )
            h3_path = f"{w_base}/h3-down?{h3_probe_q}"
            if h3_daemon is not None and h3_daemon.ready:
                t_h3 = time.monotonic()
                try:
                    ur, uw, meta = await h3_daemon.open_stream(
                        w_host, w_port, h3_ips[0], h3_path, race=args.h3_race, dscp=args.dscp, timeout_s=4.5
                    )
                    hdr = await asyncio.wait_for(ur.readexactly(8), timeout=5.0)
                    seq, plen = struct.unpack("!II", hdr)
                    if plen > 0:
                        await asyncio.wait_for(ur.readexactly(plen), timeout=5.0)
                    h3_ms = (time.monotonic() - t_h3) * 1000.0
                    print(
                        f"  h3-rust stream check: OK edge={h3_ips[0]} colo={meta.get('colo','?')} "
                        f"quic_ms={meta.get('quic_ms','?')}ms first_frame_seq=0x{seq:08x} total={h3_ms:.1f}ms",
                        flush=True,
                    )
                    uw.close()
                    await asyncio.wait_for(uw.wait_closed(), timeout=0.2)
                except Exception as exc:
                    print(f"  h3-rust stream check: FAIL ({exc})", file=sys.stderr, flush=True)
            else:
                print(f"  h3-curl pool: {h3_ips}", flush=True)

        async def dial_leg(idx: int, ip: str, gen: int, pre=None) -> WSClient:
            return await WSClient.connect(
                worker_url=args.worker_url,
                token=token,
                target_host=target_host,
                target_port=target_port,
                timeout=args.timeout,
                connect_ip=ip,
                race=args.race,
                cc=args.cc,
                dscp=args.dscp,
                do_hint=eff_do_hint,
                hub=hub,
                jur=jur,
                extra_query={"mp": sid, "leg": str(idx), "gen": str(gen)},
                prewarmed=pre,
            )

        results = await asyncio.gather(
            *(dial_leg(i, leg_ips[i], 0) for i in range(mp_legs)),
            return_exceptions=True,
        )
        slots: dict[int, ConnSlot] = {}
        leg2_values: list[str] = []
        tls_reused_count = 0
        for i, res in enumerate(results):
            if isinstance(res, Exception):
                print(f"  leg#{i} ({leg_ips[i]}): FAIL ({res})", file=sys.stderr, flush=True)
                continue
            slots[i] = ConnSlot(i, 0, leg_ips[i], res)
            if res.tls_reused:
                tls_reused_count += 1
            l2 = str(res.leg2_ms or "?")
            leg2_values.append(l2)
            ti = read_tcp_info(slots[i].up_sock)
            ti_s = f"ti_rtt={ti[2]:.1f}ms ret={ti[4]} ooo={ti[5]}" if ti else "ti=n/a"
            print(
                f"  leg#{i} ({leg_ips[i]}): OK  colo={res.colo}  leg1={res.leg1_ms:.1f}ms  "
                f"leg2={l2}ms  tls_reused={res.tls_reused}  {ti_s}",
                flush=True,
            )

        if len(slots) < 2:
            print("Result: FAIL (need >= 2 healthy MP legs)", file=sys.stderr)
            for s in slots.values():
                await s.shutdown()
            standby.stop()
            return 2

        unique_l2 = set(leg2_values)
        print(
            f"mpInitPromise check: leg2_ms={leg2_values} -> "
            f"{'PASS (1 shared TCP socket!)' if len(unique_l2) == 1 else 'CHECK (divergent!)'} | "
            f"TLS 1.3 reused={tls_reused_count}/{len(slots)}",
            flush=True,
        )

        per_leg_rtts: dict[int, list[float]] = {i: [] for i in range(mp_legs)}
        best_tick_rtts: list[float] = []
        rx_errors = 0
        saw_eof = False
        rebind_ok: bool | None = None

        def start_probe_rx(slot: ConnSlot) -> None:
            async def _rx() -> None:
                nonlocal rx_errors, saw_eof
                while not slot.closing and not slot.ws.closed:
                    msg = await slot.ws.recv_message(on_pong=slot.on_edge_pong)
                    if msg is None:
                        if not slot.closing:
                            rx_errors += 1
                        break
                    opcode, data = msg
                    if opcode not in (0x1, 0x2) or len(data) < 4:
                        continue
                    seq = struct.unpack("!I", data[:4])[0]
                    if seq == MP_FRAME_EOF:
                        if not slot.closing:
                            saw_eof = True
                        break
                    if seq == MP_FRAME_PING and len(data) >= 12:
                        sent_us = struct.unpack("!Q", data[4:12])[0]
                        rtt_ms = (time.monotonic_ns() // 1000 - sent_us) / 1000.0
                        slot.rtt_samples.append(rtt_ms)
                        slot.last_pong_ts = time.monotonic()
                        if slot.pending_probe_us == sent_us and slot.pending_probe_fut and not slot.pending_probe_fut.done():
                            slot.pending_probe_fut.set_result(rtt_ms)
            slot.tasks.append(asyncio.create_task(_rx()))

        for s in slots.values():
            start_probe_rx(s)

        await asyncio.gather(*(s.send_edge_ping() for s in slots.values()))
        await asyncio.sleep(0.15)
        edge_ping_str = "  ".join(
            f"L{k}({slots[k].edge_colo})={slots[k].latest_edge_rtt():.1f}ms"
            if slots[k].latest_edge_rtt() is not None
            else f"L{k}=?"
            for k in sorted(slots.keys())
        )
        print(f"0-quota 0x9 Edge Ping: {edge_ping_str}", flush=True)

        ticks = 15
        for tick in range(1, ticks + 1):
            if args.test_rebind and tick == 7 and 0 in slots:
                old0 = slots[0]
                pre = standby.claim()
                new_ip = pre[2] if pre is not None else leg_ips[0]
                try:
                    t_rb = time.monotonic()
                    new_ws = await dial_leg(0, new_ip, 1, pre=pre)
                    new0 = ConnSlot(0, 1, new_ip, new_ws)
                    start_probe_rx(new0)
                    await asyncio.sleep(0.06)
                    slots[0] = new0
                    leg_ips[0] = new_ip
                    await old0.shutdown()
                    rebind_ok = True
                    rb_ms = (time.monotonic() - t_rb) * 1000.0
                    print(
                        f"  [tick {tick:02d}] STANDBY REBIND leg#0 PASS ({old0.ip}->{new_ip}, colo={new_ws.colo}, "
                        f"prewarmed={pre is not None}, tls_reused={new_ws.tls_reused}, swap={rb_ms:.0f}ms, zero EOF!)",
                        flush=True,
                    )
                except Exception as exc:
                    rebind_ok = False
                    print(f"  [tick {tick:02d}] REBIND leg#0 FAIL ({exc})", flush=True)

            active_keys = sorted(slots.keys())
            rtts = await asyncio.gather(*(slots[k].probe_rtt(timeout=1.5) for k in active_keys))
            tick_valid: list[float] = []
            parts: list[str] = []
            for k, r in zip(active_keys, rtts):
                if r is not None:
                    per_leg_rtts[k].append(r)
                    tick_valid.append(r)
                    parts.append(f"L{k}={r:.1f}ms")
                else:
                    parts.append(f"L{k}=TIMEOUT")
            if tick_valid:
                best = min(tick_valid)
                best_tick_rtts.append(best)
                parts.append(f"BEST={best:.1f}ms")
            print(f"  tick {tick:02d}/{ticks}: " + "  ".join(parts), flush=True)
            await asyncio.sleep(0.25)

        for s in slots.values():
            s.closing = True
        if 0 in slots and not slots[0].ws.closed:
            try:
                await slots[0].ws.send_binary(struct.pack("!I", MP_FRAME_EOF))
                await asyncio.sleep(0.05)
            except Exception:
                pass
        await asyncio.gather(*(s.shutdown() for s in slots.values()), return_exceptions=True)
        standby.stop()

        print("\n--- Summary (in-band 0xFFFFFFFE DO RTT echo) ---")
        for k in range(mp_legs):
            vals = per_leg_rtts[k]
            if vals:
                print(
                    f"  leg#{k} ({leg_ips[k]}): ok={len(vals)}/{ticks}  "
                    f"min={min(vals):.1f}  med={statistics.median(vals):.1f}  "
                    f"p95={_percentile(vals, 95):.1f}  max={max(vals):.1f} ms"
                )
        if best_tick_rtts:
            print(
                f"  EFFECTIVE {mp_legs}-LEG BEST: ok={len(best_tick_rtts)}/{ticks}  "
                f"min={min(best_tick_rtts):.1f}  med={statistics.median(best_tick_rtts):.1f}  "
                f"p95={_percentile(best_tick_rtts, 95):.1f}  max={max(best_tick_rtts):.1f} ms"
            )
        print(f"  errors={rx_errors}  unexpected_eof={saw_eof}  rebind_test={rebind_ok}")
        if len(unique_l2) != 1 or not best_tick_rtts or saw_eof or (args.test_rebind and rebind_ok is not True):
            return 2
        return 0
    finally:
        if h3_daemon is not None:
            await h3_daemon.stop()
        if h3_tmp_dir:
            import shutil

            shutil.rmtree(h3_tmp_dir, ignore_errors=True)


async def run_probe(args: argparse.Namespace, token: str, hubs_cfg: dict | None) -> int:
    target_host, target_port = parse_hostport(args.target or "158.177.118.101:443")
    if args.multipath:
        return await run_probe_multipath(args, token, target_host, target_port, hubs_cfg)

    hub, jur, _, hub_do_hint = select_hub_for_target(
        target_host,
        hubs_cfg,
        override_hub=args.hub,
        override_jur=args.jur,
        override_do=args.do_hint,
    )
    eff_do_hint = None if jur == "eu" else (hub_do_hint or args.do_hint)
    print(f"=== Gaming-Relay ULTRA v3.3 probe (single-path) ===")
    print(f"Worker: {args.worker_url}")
    print(f"Target: {target_host}:{target_port}  cc={args.cc} dscp={'on' if args.dscp else 'off'} race={args.race} hub={hub or 'edge'} jur={jur} do={eff_do_hint}")

    rtts: list[float] = []
    ok = 0
    for i in range(1, args.probes + 1):
        t0 = time.monotonic()
        try:
            ws = await WSClient.connect(
                worker_url=args.worker_url,
                token=token,
                target_host=target_host,
                target_port=target_port,
                timeout=args.timeout,
                connect_ip=args.connect_ip,
                race=args.race,
                cc=args.cc,
                dscp=args.dscp,
                do_hint=eff_do_hint,
                hub=hub,
                jur=jur,
            )
            ms = (time.monotonic() - t0) * 1000.0
            rtts.append(ms)
            ok += 1
            print(
                f"  probe {i}/{args.probes}: OK  edge={ws.edge_ip} colo={ws.colo} tls_r={int(ws.tls_reused)}  "
                f"leg1={ws.leg1_ms:.1f}ms (sport={ws.src_port})  "
                f"leg2={ws.leg2_ms or '?'}ms (tries={ws.leg2_tries or '1'})  total_hs={ms:.1f}ms"
            )
            await ws.close()
        except Exception as exc:
            ms = (time.monotonic() - t0) * 1000.0
            print(f"  probe {i}/{args.probes}: FAIL ({ms:.1f}ms) {exc}", file=sys.stderr)

    if not rtts:
        print("Result: FAIL (0 successful WebSocket TCP upgrades)", file=sys.stderr)
        return 2
    print(f"Result: {ok}/{args.probes} OK  min={min(rtts):.1f}ms  avg={sum(rtts)/len(rtts):.1f}ms  max={max(rtts):.1f}ms")
    return 0


async def run_server(args: argparse.Namespace, token: str, hubs_cfg: dict | None) -> int:
    listen_host, listen_port = parse_hostport(args.listen)
    explicit_target = None
    if not args.transparent:
        if not args.target:
            print("Error: --target HOST:PORT is required unless --transparent or --probe is used.", file=sys.stderr)
            return 2
        explicit_target = parse_hostport(args.target)

    extra_specs: list[tuple[str, int, str, int, str | None]] = []
    for raw_spec in getattr(args, "extra_target", None) or []:
        extra_specs.append(parse_extra_target(raw_spec))

    if args.connect_ips:
        pool_ips = [x.strip() for x in args.connect_ips.split(",") if x.strip()]
    elif args.auto_edge or not args.connect_ip:
        pool_ips = list(DEFAULT_CLEAN_IPS)
    else:
        pool_ips = [args.connect_ip]

    h3_daemon, h3_tmp_dir = await _start_h3_daemon(args, token)
    scorer = EdgePoolScorer(
        pool_ips,
        args.worker_url,
        cc=args.cc,
        dscp=args.dscp,
        check_h3=args.h3_down,
        h3_daemon=h3_daemon,
    )
    scorer_task = asyncio.create_task(scorer.loop(interval=45.0))
    hub_monitor: HubHealthMonitor | None = None
    hub_monitor_task: asyncio.Task | None = None
    if hubs_cfg and not args.hub:
        hub_monitor = HubHealthMonitor(args.worker_url, token, hubs_cfg, scorer, cc=args.cc, dscp=args.dscp)
        hub_monitor_task = asyncio.create_task(hub_monitor.loop(interval=120.0))
    standby = None
    standby_task = None
    if args.multipath:
        standby = StandbySocketPool(args.worker_url, scorer, cc=args.cc, dscp=args.dscp, refresh_s=15.0)
        standby_task = asyncio.create_task(standby.loop())

    mode = "transparent (SO_ORIGINAL_DST)" if args.transparent else f"explicit -> {explicit_target[0]}:{explicit_target[1]}"
    servers: list[asyncio.AbstractServer] = []
    active_client_tasks: set[asyncio.Task] = set()

    async def _tracked_handle(
        r: asyncio.StreamReader,
        w: asyncio.StreamWriter,
        target: tuple[str, int] | None,
        slot: str | None = None,
    ) -> None:
        t = asyncio.current_task()
        if t is not None:
            active_client_tasks.add(t)
        try:
            await handle_client(
                r,
                w,
                args,
                token,
                target,
                scorer=scorer,
                standby=standby,
                hubs_cfg=hubs_cfg,
                h3_daemon=h3_daemon,
                hub_slot_override=slot,
                hub_monitor=hub_monitor,
            )
        finally:
            if t is not None:
                active_client_tasks.discard(t)

    primary_server = await asyncio.start_server(
        lambda r, w: _tracked_handle(r, w, explicit_target, None),
        host=listen_host,
        port=listen_port,
        reuse_address=True,
    )
    servers.append(primary_server)

    for eh, ep, th, tp, slot in extra_specs:
        ext_target = (th, tp)
        srv = await asyncio.start_server(
            lambda r, w, _t=ext_target, _s=slot: _tracked_handle(r, w, _t, _s),
            host=eh,
            port=ep,
            reuse_address=True,
        )
        servers.append(srv)

    hub_info = "none"
    if hubs_cfg and isinstance(hubs_cfg.get("hubs"), dict):
        h = hubs_cfg["hubs"]
        hub_info = ", ".join(f"{k}={v.get('hub')}({v.get('colo')})" for k, v in h.items() if isinstance(v, dict))
    h3_engine = "rust" if (h3_daemon is not None and h3_daemon.ready) else ("curl" if args.h3_down else "off")
    extra_info = ""
    if extra_specs:
        extra_info = " extras=[" + ", ".join(
            f"{eh}:{ep}->{th}:{tp}@{slot or 'auto'}" for eh, ep, th, tp, slot in extra_specs
        ) + "]"
    print(f"poe-ws-bridge ULTRA v3.4 listening on {listen_host}:{listen_port} [{mode}]{extra_info}", flush=True)
    print(
        f"worker={args.worker_url} pool={pool_ips} cc={args.cc} dscp={'on' if args.dscp else 'off'} race={args.race} "
        f"smart_direct_ms={args.smart_direct_ms} mp={args.multipath} legs={args.mp_legs} uplink={args.uplink} "
        f"h3_down={args.h3_down} h3_legs={args.h3_legs} h3_engine={h3_engine} h3_race={args.h3_race} "
        f"rebind={'on' if args.rebind else 'off'} quota~{QUOTA.fraction() * 100:.1f}% hubs=[{hub_info}]",
        flush=True,
    )

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    try:
        await stop_event.wait()
    finally:
        for srv in servers:
            srv.close()
            if hasattr(srv, "close_clients"):
                srv.close_clients()
        if active_client_tasks:
            tasks_snapshot = list(active_client_tasks)
            for t in tasks_snapshot:
                t.cancel()
            try:
                await asyncio.wait_for(
                    asyncio.gather(*tasks_snapshot, return_exceptions=True),
                    timeout=1.5,
                )
            except asyncio.TimeoutError:
                pass
        try:
            await asyncio.wait_for(
                asyncio.gather(*(srv.wait_closed() for srv in servers), return_exceptions=True),
                timeout=1.5,
            )
        except asyncio.TimeoutError:
            for srv in servers:
                if hasattr(srv, "abort_clients"):
                    srv.abort_clients()
        QUOTA.flush()
        if standby is not None:
            standby.stop()
        if hub_monitor is not None:
            hub_monitor.stop()
        bg_tasks = [scorer_task]
        scorer_task.cancel()
        if standby_task is not None:
            standby_task.cancel()
            bg_tasks.append(standby_task)
        if hub_monitor_task is not None:
            hub_monitor_task.cancel()
            bg_tasks.append(hub_monitor_task)
        await asyncio.gather(*bg_tasks, return_exceptions=True)
        if h3_daemon is not None:
            await h3_daemon.stop()
        if h3_tmp_dir:
            import shutil

            shutil.rmtree(h3_tmp_dir, ignore_errors=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Zero-dependency TCP-to-WSS bridge — Exp 1 ULTRA v3.3"
    )
    parser.add_argument("--worker-url", required=True, help="wss://<name>.<sub>.workers.dev")
    parser.add_argument("--token", default="", help="Bearer AUTH_TOKEN (or set POE_WS_TOKEN env var)")
    parser.add_argument("--token-file", default="", help="File holding AUTH_TOKEN (keeps it out of ps/journal)")
    parser.add_argument("--token-env", default="POE_WS_TOKEN", help="Env var holding AUTH_TOKEN")
    parser.add_argument("--quota-file", default="", help="JSON file to persist daily DO quota estimate across restarts")
    parser.add_argument("--quota-game", choices=("", "poe2", "deadlock"), default="", help="Game label for per-game daily quota split")
    parser.add_argument("--ip-log", default="", help="JSONL file to append seen game server IPs, hubs, and leg2 latency")
    parser.add_argument("--listen", default="127.0.0.1:16112", help="Local listen HOST:PORT")
    parser.add_argument("--target", default="", help="Target IP:PORT for explicit or --probe mode")
    parser.add_argument("--transparent", action="store_true", help="Use SO_ORIGINAL_DST for nftables REDIRECT")
    parser.add_argument("--probe", action="store_true", help="Test upgrade/multipath RTT then exit")
    parser.add_argument("--probes", type=int, default=3, help="Number of single-path probe handshakes")
    parser.add_argument("--timeout", type=float, default=8.0, help="Connect/handshake timeout in seconds")
    parser.add_argument("--connect-ip", default="", help="Single IP override for CF edge")
    parser.add_argument("--connect-ips", default="", help="Comma-separated CF edge IP pool")
    parser.add_argument("--auto-edge", action="store_true", help="Auto-score clean ALG/ORN edge IPs via 0-quota /health")
    parser.add_argument("--race", type=int, default=4, help="Parallel ECMP source-port race count (1-8)")
    parser.add_argument("--cc", default="bbr", help="Per-socket TCP congestion control (default: bbr)")
    parser.add_argument("--smart-direct-ms", type=float, default=48.0, help="Direct TCP fast-path threshold (0 to disable)")
    parser.add_argument("--do", dest="do_hint", default="", help="Fallback DO locationHint (ignored when jur=eu)")
    parser.add_argument("--hubs-file", default="", help="Path to eu_hubs.json from farm-eu-hubs.py")
    parser.add_argument("--hub", default="", help="Override pinned DO hub name")
    parser.add_argument("--jur", default="", help="Override DO jurisdiction (e.g. eu)")
    parser.add_argument("--multipath", action="store_true", help="Enable 2- to 4-leg Multipath DO tunnel")
    parser.add_argument("--mp-legs", type=int, default=4, help="Number of simultaneous multipath legs (2-4)")
    parser.add_argument("--uplink", choices=("hedged", "dual", "all"), default="dual", help="Uplink copies: dual (default, smooth ~10-12h/day), all, or hedged (quota-saving)")
    parser.add_argument("--h3-down", action="store_true", help="Enable HTTP/3 QUIC (UDP:443) downlink streams (native Rust poe-h3-quic if available)")
    parser.add_argument("--h3-legs", type=int, default=4, help="Number of HTTP/3 QUIC downlink streams (1-4, default: 4)")
    parser.add_argument("--h3-bin", default="", help="Path to poe-h3-quic Rust binary (auto-detected next to script)")
    parser.add_argument("--h3-sock", default="", help="Unix socket path for poe-h3-quic daemon")
    parser.add_argument("--h3-race", type=int, default=2, help="UDP ECMP race count for native Rust QUIC connects (1-4, default: 2)")
    parser.add_argument("--no-h3-rust", action="store_true", help="Force curl --http3-only instead of native Rust poe-h3-quic")
    parser.add_argument("--extra-target", action="append", default=[], help="Additional explicit listener LISTEN:PORT=TARGET:PORT[@HUB_SLOT] sharing the same bridge")
    parser.add_argument("--rebind", dest="rebind", action="store_true", default=True, help="Enable live rebinding (default: on)")
    parser.add_argument("--no-rebind", dest="rebind", action="store_false", help="Disable quality-triggered live rebinding")
    parser.add_argument("--rebind-rtt-ms", type=float, default=95.0, help="Legacy threshold flag (per-colo thresholds active in v3.0)")
    parser.add_argument("--dscp", dest="dscp", action="store_true", default=True, help="Enable DSCP 46 EF (IP_TOS=0xb8)")
    parser.add_argument("--no-dscp", dest="dscp", action="store_false", help="Disable DSCP 46 socket tagging")
    parser.add_argument("--test-rebind", action="store_true", help="With --probe --multipath, force a live standby rebind mid-probe")
    args = parser.parse_args()
    args.race = max(1, min(8, args.race))
    args.mp_legs = max(2, min(4, args.mp_legs))
    args.h3_legs = max(1, min(4, args.h3_legs))
    args.h3_race = max(1, min(4, args.h3_race))
    args.do_hint = args.do_hint.strip().lower() or None
    args.hub = args.hub.strip() or None
    args.jur = args.jur.strip().lower() or None
    args.connect_ip = args.connect_ip.strip() or None

    token = args.token or os.environ.get(args.token_env, "")
    if not token and args.token_file:
        token = pathlib.Path(args.token_file).read_text(encoding="utf-8").strip()
    if not token:
        print(f"Error: missing token. Pass --token, --token-file, or export {args.token_env}.", file=sys.stderr)
        return 2

    if args.quota_file:
        QUOTA.configure(args.quota_file, game=args.quota_game)

    hubs_cfg = load_hubs_config(args.hubs_file or None)

    if args.probe:
        return asyncio.run(run_probe(args, token, hubs_cfg))
    return asyncio.run(run_server(args, token, hubs_cfg))


if __name__ == "__main__":
    raise SystemExit(main())
