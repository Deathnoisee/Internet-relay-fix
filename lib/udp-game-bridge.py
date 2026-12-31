#!/usr/bin/env python3
"""UDP games over the free relay (proof of concept, Linux, standard library only).

Cloudflare Workers cannot send UDP. A TURN server can, and it accepts its clients over TCP. So:

  game --UDP--> TUN --(this file: TURN client)--TCP--> poe-ws-bridge.py --4 legs--> Durable Object (EU)
       --TCP--> TURN server (EU) --UDP--> game server          and the same way back.

Each local UDP port gets its own TURN allocation, like a NAT mapping.
With --transport udp it talks to the TURN server directly instead (e.g. turn.cloudflare.com).
Run it through run-udp.sh, which creates the TUN device and the routing rules.
"""
import argparse, asyncio, collections, fcntl, hashlib, hmac, ipaddress, json, os, pathlib, signal, socket, struct, sys, time

MAGIC = 0x2112A442
ALLOCATE, REFRESH, CHANNEL_BIND = 0x0003, 0x0004, 0x0009
A_USERNAME, A_INTEGRITY, A_ERROR, A_CHANNEL, A_LIFETIME = 0x0006, 0x0008, 0x0009, 0x000C, 0x000D
A_PEER, A_REALM, A_NONCE, A_TRANSPORT = 0x0012, 0x0014, 0x0015, 0x0019
IDLE_S, REBIND_S, MAX_ALLOCS = 90, 240, 16
IDLE_PROBE_S = 35
COOLDOWN_S, DROP_WINDOW_S, DROP_THRESHOLD = 60.0, 30.0, 1
stats = {"up": 0, "down": 0, "drop": 0, "failovers": 0}


class TurnQuotaMeter:
    """Flock-merged monthly estimate of relayed ExpressTURN ChannelData bytes (UTC month)."""

    def __init__(self, state_path: str | None = None) -> None:
        self.state_path: str | None = state_path
        self.utc_month: str = time.strftime("%Y-%m", time.gmtime())
        self.tx_bytes: int = 0
        self.rx_bytes: int = 0
        self._delta_tx: int = 0
        self._delta_rx: int = 0
        self._dirty: bool = False

    def configure(self, state_path: str | None) -> None:
        self.state_path = state_path or None
        self._delta_tx = 0
        self._delta_rx = 0
        self._dirty = False
        if not self.state_path:
            return
        cur_month = time.strftime("%Y-%m", time.gmtime())
        self.utc_month = cur_month
        try:
            raw = pathlib.Path(self.state_path).read_text(encoding="utf-8").strip()
            if not raw:
                return
            data = json.loads(raw)
            if isinstance(data, dict) and data.get("utc_month") == cur_month:
                self.tx_bytes = max(0, int(data.get("tx_bytes", 0)))
                self.rx_bytes = max(0, int(data.get("rx_bytes", 0)))
        except (OSError, ValueError, TypeError):
            pass

    def _roll_month(self) -> None:
        cur_month = time.strftime("%Y-%m", time.gmtime())
        if cur_month != self.utc_month:
            self.utc_month = cur_month
            self.tx_bytes = 0
            self.rx_bytes = 0
            self._delta_tx = 0
            self._delta_rx = 0
            self._dirty = True

    def add(self, tx: int = 0, rx: int = 0) -> None:
        if not tx and not rx:
            return
        self._roll_month()
        self.tx_bytes += tx
        self.rx_bytes += rx
        self._delta_tx += tx
        self._delta_rx += rx
        self._dirty = True

    def flush(self) -> None:
        if not self.state_path:
            return
        self._roll_month()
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

            disk_tx = 0
            disk_rx = 0
            try:
                raw = pathlib.Path(self.state_path).read_text(encoding="utf-8").strip()
                if raw:
                    data = json.loads(raw)
                    if isinstance(data, dict) and data.get("utc_month") == self.utc_month:
                        disk_tx = max(0, int(data.get("tx_bytes", 0)))
                        disk_rx = max(0, int(data.get("rx_bytes", 0)))
            except (OSError, ValueError, TypeError):
                pass

            merged_tx = max(self.tx_bytes, disk_tx + self._delta_tx) if lock_fd is None else (disk_tx + self._delta_tx)
            merged_rx = max(self.rx_bytes, disk_rx + self._delta_rx) if lock_fd is None else (disk_rx + self._delta_rx)
            payload = json.dumps(
                {"utc_month": self.utc_month, "tx_bytes": merged_tx, "rx_bytes": merged_rx}
            )
            pathlib.Path(tmp_path).write_text(payload, encoding="utf-8")
            os.chmod(tmp_path, 0o644)
            os.replace(tmp_path, self.state_path)
            self.tx_bytes = merged_tx
            self.rx_bytes = merged_rx
            self._delta_tx = 0
            self._delta_rx = 0
            self._dirty = False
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


TURN_QUOTA = TurnQuotaMeter()


class TurnEndpoint:
    def __init__(self, host: str, port: int, user: bytes, password: bytes, label: str = ""):
        self.host = host
        self.port = port
        self.user = user
        self.password = password
        self.label = label or f"{host}:{port}"
        self.cooldown_until: float = 0.0
        self.recent_drops: collections.deque[float] = collections.deque(maxlen=8)

    @property
    def addr(self) -> tuple[str, int]:
        return (self.host, self.port)


class TurnPool:
    """Multi-TURN failover pool with cooldowns and drop-rate-triggered auto-rotation."""

    def __init__(self, endpoints: list[TurnEndpoint]):
        if not endpoints:
            raise ValueError("TurnPool requires at least one TURN endpoint")
        self.endpoints = endpoints
        self.active_idx = 0

    @property
    def active(self) -> TurnEndpoint:
        return self.endpoints[self.active_idx]

    def pick_candidates(self) -> list[TurnEndpoint]:
        now = time.monotonic()
        ordered = [self.endpoints[(self.active_idx + i) % len(self.endpoints)] for i in range(len(self.endpoints))]
        fresh = [ep for ep in ordered if now >= ep.cooldown_until]
        return fresh if fresh else ordered

    def mark_failed(self, ep: TurnEndpoint, reason: str) -> None:
        now = time.monotonic()
        ep.cooldown_until = now + COOLDOWN_S
        if len(self.endpoints) > 1:
            idx = self.endpoints.index(ep)
            if idx == self.active_idx:
                nxt_idx = (idx + 1) % len(self.endpoints)
                for step in range(1, len(self.endpoints)):
                    cand_idx = (idx + step) % len(self.endpoints)
                    if now >= self.endpoints[cand_idx].cooldown_until:
                        nxt_idx = cand_idx
                        break
                self.active_idx = nxt_idx
                stats["failovers"] += 1
                print(
                    f"[!] TURN failover: {ep.label} -> {self.endpoints[nxt_idx].label} (reason: {reason})",
                    flush=True,
                )

    def record_runtime_drop(self, ep: TurnEndpoint, reason: str) -> None:
        now = time.monotonic()
        ep.recent_drops.append(now)
        while ep.recent_drops and now - ep.recent_drops[0] > DROP_WINDOW_S:
            ep.recent_drops.popleft()
        if len(ep.recent_drops) >= DROP_THRESHOLD and len(self.endpoints) > 1:
            ep.recent_drops.clear()
            self.mark_failed(ep, f"{DROP_THRESHOLD} drops in {DROP_WINDOW_S:.0f}s: {reason}")


def attr(t: int, v: bytes) -> bytes:
    return struct.pack("!HH", t, len(v)) + v + b"\0" * (-len(v) % 4)


def parse_attrs(body: bytes) -> dict[int, bytes]:
    out, i = {}, 0
    while i + 4 <= len(body):
        t, n = struct.unpack_from("!HH", body, i)
        out.setdefault(t, body[i + 4:i + 4 + n])
        i += 4 + n + (-n % 4)
    return out


class TurnError(Exception):
    pass


async def answering_socket(host: str, port: int, flows: int = 96) -> socket.socket:
    """A UDP socket whose source port the server really answers.

    Tries 4 sockets first (avoids flooding coturn/ExpressTURN servers), then falls back to `flows`
    for picky endpoints like turn.cloudflare.com:3478.
    """
    loop = asyncio.get_running_loop()
    addr = (await loop.getaddrinfo(host, port, family=socket.AF_INET, type=socket.SOCK_DGRAM))[0][4]
    winner, socks = loop.create_future(), []

    def readable(s: socket.socket) -> None:
        try:
            m = s.recv(2048)
        except OSError:
            return
        # Check it is STUN: on port 53 a router that hijacks DNS could answer something else.
        if m[:2] == b"\x01\x01" and m[4:8] == MAGIC.to_bytes(4, "big") and not winner.done():
            winner.set_result(s)

    def _spawn(n: int) -> None:
        for _ in range(n):
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setblocking(False)
            s.connect(addr)
            loop.add_reader(s, readable, s)
            socks.append(s)

    def _send_all(batch: list[socket.socket]) -> None:
        for s in batch:
            try:
                s.send(struct.pack("!HHI", 0x0001, 0, MAGIC) + os.urandom(12))  # STUN Binding request
            except OSError:
                pass

    try:
        fast_n = min(4, flows)
        _spawn(fast_n)
        _send_all(socks)
        if not (await asyncio.wait({winner}, timeout=0.4))[0] and flows > fast_n:
            extra_start = len(socks)
            _spawn(flows - fast_n)
            for wait in (0.4, 0.8, 1.5):
                _send_all(socks[extra_start:] if wait == 0.4 else socks)
                if (await asyncio.wait({winner}, timeout=wait))[0]:
                    break
        if winner.done():
            ws = winner.result()
            for opt, val in ((socket.SO_RCVBUF, 2 * 1024 * 1024), (socket.SO_SNDBUF, 512 * 1024)):
                try:
                    ws.setsockopt(socket.SOL_SOCKET, opt, val)
                except OSError:
                    pass
            try:
                ws.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 0xB8)  # DSCP 46 EF
            except OSError:
                pass
            return ws
        raise TurnError(f"no answer from TURN server on any of {flows} source ports")
    finally:
        for s in socks:
            loop.remove_reader(s)
            if not (winner.done() and s is winner.result()):
                s.close()


class Allocation:
    """One TURN allocation = one local UDP port of the game."""

    def __init__(self, cfg, endpoint: TurnEndpoint, local: tuple[bytes, int], to_game, on_runtime_drop=None):
        self.cfg, self.endpoint, self.local, self.to_game = cfg, endpoint, local, to_game
        self.on_runtime_drop = on_runtime_drop
        self.realm = self.nonce = self.key = b""
        self.pending: dict[bytes, asyncio.Future] = {}
        self.chan_of: dict[tuple[bytes, int], int] = {}      # peer -> bound channel
        self.last_chan_of: dict[tuple[bytes, int], int] = {} # RFC 8656: remember peer's channel across idle pruning
        self.pkts: int = 0
        self.peer_of: dict[int, tuple[bytes, int]] = {}
        self.peer_last_used: dict[tuple[bytes, int], float] = {}
        self.waiting: dict[tuple[bytes, int], list[bytes]] = {}  # packets held while a channel is binding
        self.next_chan = 0x4000
        self.lifetime: int = 600
        self.last_used = time.monotonic()
        self.writer = self.udp = None
        self.dead = False
        self.closing = False
        self.drop_reported = False
        self.tasks: list[asyncio.Task] = []

    def _notify_drop(self, reason: str) -> None:
        if self.closing or self.drop_reported or self.on_runtime_drop is None:
            return
        if time.monotonic() - self.last_used < 15.0:
            self.drop_reported = True
            self.on_runtime_drop(self.endpoint, reason)

    # ---- transport
    async def open(self) -> None:
        host, port = self.endpoint.addr
        if self.cfg.transport == "tcp":
            r, self.writer = await asyncio.wait_for(asyncio.open_connection(host, port), 10)
            self.writer.get_extra_info("socket").setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.tasks.append(asyncio.create_task(self._read_tcp(r)))
        else:
            outer = self

            class P(asyncio.DatagramProtocol):
                def datagram_received(self, data, addr):
                    outer._on_message(data)

            self.udp, _ = await asyncio.get_running_loop().create_datagram_endpoint(P, sock=await answering_socket(host, port))
        a = await self._request(ALLOCATE, attr(A_TRANSPORT, b"\x11\0\0\0"))  # 17 = UDP
        self._update_lifetime(a)
        self.tasks.append(asyncio.create_task(self._keepalive()))

    def _update_lifetime(self, attrs: dict[int, bytes]) -> None:
        raw = attrs.get(A_LIFETIME)
        if raw and len(raw) >= 4:
            lt = struct.unpack("!I", raw[:4])[0]
            if lt > 0:
                self.lifetime = lt

    def _refresh_interval(self) -> int:
        return min(REBIND_S, max(30, min(int(self.lifetime * 0.6), self.lifetime - 30)))

    def _send(self, msg: bytes) -> None:
        if self.writer:
            self.writer.write(msg)
        elif self.udp:
            self.udp.sendto(msg)

    async def _read_tcp(self, r: asyncio.StreamReader) -> None:
        try:
            while True:
                h = await r.readexactly(4)
                t, n = struct.unpack("!HH", h)
                if t & 0xC000 == 0x4000:                      # ChannelData, padded to 4 on TCP
                    body = await r.readexactly(n + (-n % 4))
                    self._on_message(h + body[:n])
                else:
                    self._on_message(h + await r.readexactly(16 + n))
        except (asyncio.IncompleteReadError, OSError) as e:
            self._notify_drop(f"tcp_eof({type(e).__name__})")
            self.close()

    def _on_message(self, m: bytes) -> None:
        if len(m) < 4:
            return
        t, n = struct.unpack_from("!HH", m)
        if t & 0xC000 == 0x4000:
            peer = self.peer_of.get(t)
            if peer:
                now = time.monotonic()
                self.last_used = now
                self.peer_last_used[peer] = now
                self.pkts += 1
                stats["down"] += 1
                TURN_QUOTA.add(rx=4 + n)
                self.to_game(peer, self.local, m[4:4 + n])
        elif len(m) >= 20:
            fut = self.pending.pop(m[8:20], None)
            if fut and not fut.done():
                fut.set_result((t, parse_attrs(m[20:20 + n])))

    # ---- requests (long-term credentials, RFC 8489 / 8656)
    async def _request(self, method: int, attrs: bytes) -> dict[int, bytes]:
        for _ in range(4):
            tid = os.urandom(12)
            body = attrs
            if self.key:
                body += attr(A_USERNAME, self.endpoint.user) + attr(A_REALM, self.realm) + attr(A_NONCE, self.nonce)
                head = struct.pack("!HHI", method, len(body) + 24, MAGIC) + tid
                body += attr(A_INTEGRITY, hmac.new(self.key, head + body, hashlib.sha1).digest())
            msg = struct.pack("!HHI", method, len(body), MAGIC) + tid + body
            fut = self.pending[tid] = asyncio.get_running_loop().create_future()
            try:
                for wait in ((8.0,) if self.writer else (0.5, 1.0, 2.0, 4.0)):  # UDP retransmits, TCP does not
                    self._send(msg)
                    done, _ = await asyncio.wait({fut}, timeout=wait)
                    if done:
                        break
                else:
                    raise TurnError("no answer from TURN server")
            finally:
                self.pending.pop(tid, None)
            t, a = fut.result()
            if t == method | 0x0100:
                return a
            e = a.get(A_ERROR, b"\0\0\0\0")
            if len(e) < 4:
                e = b"\0\0\0\0"
            code = (e[2] & 7) * 100 + e[3]
            # Retry 438 (Stale Nonce) and 401 on initial challenge OR mid-match nonce rotation (A_NONCE changed)
            if code in (401, 438) and A_NONCE in a and not (code == 401 and self.key and a[A_NONCE] == self.nonce):
                self.nonce, self.realm = a[A_NONCE], a.get(A_REALM, self.realm)
                self.key = hashlib.md5(self.endpoint.user + b":" + self.realm + b":" + self.endpoint.password).digest()
                continue
            raise TurnError(f"TURN error {code} {e[4:].decode(errors='replace')}")
        raise TurnError("TURN authentication loop")

    async def _bind(self, peer: tuple[bytes, int], chan: int) -> None:
        ip, port = peer
        xaddr = struct.pack("!BBHI", 0, 1, port ^ (MAGIC >> 16), int.from_bytes(ip, "big") ^ MAGIC)
        await self._request(CHANNEL_BIND, attr(A_CHANNEL, struct.pack("!HH", chan, 0)) + attr(A_PEER, xaddr))

    async def _bind_new(self, peer: tuple[bytes, int]) -> None:
        # RFC 8656 §12.2: reuse prior channel number for the same peer so rebinding within 10 min never hits 400.
        prev_chan = self.last_chan_of.get(peer)
        if prev_chan is not None and self.peer_of.get(prev_chan) in (None, peer):
            chan = prev_chan
        else:
            chan = self.next_chan
            for _ in range(0x4000):
                self.next_chan = 0x4000 if self.next_chan >= 0x7FFF else self.next_chan + 1
                if chan not in self.peer_of:
                    break
                chan = self.next_chan
            self.last_chan_of[peer] = chan
        try:
            self.peer_of[chan] = peer
            await self._bind(peer, chan)
            self.chan_of[peer] = chan
            self.peer_last_used[peer] = time.monotonic()
            for p in self.waiting.pop(peer, []):
                self.send(peer, p)
        except (TurnError, OSError) as e:
            print(f"[!] {socket.inet_ntoa(peer[0])}:{peer[1]} refused by relay: {e}", flush=True)
            self.peer_of.pop(chan, None)
            self.peer_last_used.pop(peer, None)
            self.waiting.pop(peer, None)

    async def _keepalive(self) -> None:
        # Permissions last 5 min; allocations/channels may be capped shorter (e.g. ExpressTURN 240 s).
        try:
            while True:
                wait_s = self._refresh_interval()
                await asyncio.sleep(wait_s)
                a = await self._request(REFRESH, attr(A_LIFETIME, struct.pack("!I", 600)))
                self._update_lifetime(a)
                now = time.monotonic()
                for peer, chan in list(self.chan_of.items()):
                    if now - self.peer_last_used.get(peer, 0.0) > IDLE_S:
                        # Skip idle peers (e.g. probed relays) so they do not burn rebind calls or kill the match;
                        # last_chan_of keeps the channel number for RFC 8656-safe rebinding if the peer resumes.
                        # Keep peer_of[chan] until reused so late packets within TURN's 600s bind still deliver
                        self.chan_of.pop(peer, None)
                        self.peer_last_used.pop(peer, None)
                        continue
                    try:
                        await self._bind(peer, chan)
                    except TurnError as e:
                        print(
                            f"[!] peer {socket.inet_ntoa(peer[0])}:{peer[1]} channel refresh failed: {e}",
                            flush=True,
                        )
                        self.chan_of.pop(peer, None)
                        self.peer_of.pop(chan, None)
                        self.peer_last_used.pop(peer, None)
        except (TurnError, OSError) as e:
            print(f"[!] relay refresh failed ({self.endpoint.label}): {e}", flush=True)
            self._notify_drop(f"refresh_failed({e})")
            self.close()

    def send(self, peer: tuple[bytes, int], payload: bytes) -> None:
        now = time.monotonic()
        chan = self.chan_of.get(peer)
        if chan is None:
            self.last_used = now
            self.peer_last_used[peer] = now
            q = self.waiting.get(peer)
            if q is None:
                self.waiting[peer] = [payload]
                self.tasks = [t for t in self.tasks if not t.done()]
                self.tasks.append(asyncio.create_task(self._bind_new(peer)))
            elif len(q) < 32:
                q.append(payload)
            return
        if self.writer and self.writer.transport.get_write_buffer_size() > 32768:
            stats["drop"] += 1   # stale game packets are worse than lost ones
            return
        self.last_used = now
        self.peer_last_used[peer] = now
        self.pkts += 1
        stats["up"] += 1
        pad = b"\0" * (-len(payload) % 4) if self.writer else b""
        frame = struct.pack("!HH", chan, len(payload)) + payload + pad
        TURN_QUOTA.add(tx=len(frame))
        self._send(frame)

    def close(self, graceful: bool = False) -> None:
        if graceful:
            self.closing = True
        self.dead = True
        for fut in list(self.pending.values()):
            if not fut.done():
                fut.set_exception(TurnError("TURN connection closed"))
        self.pending.clear()
        cur = asyncio.current_task()
        for t in self.tasks:
            if t is not cur:
                t.cancel()
        for x in (self.writer, self.udp):
            if x:
                x.close()


def checksum(b: bytes) -> int:
    s = sum(struct.unpack(f"!{len(b) // 2}H", b))
    s = (s & 0xFFFF) + (s >> 16)
    return ~(s + (s >> 16)) & 0xFFFF


class Tun:
    def __init__(self, name: str):
        self.fd = os.open("/dev/net/tun", os.O_RDWR | os.O_NONBLOCK)
        fcntl.ioctl(self.fd, 0x400454CA, struct.pack("16sH22x", name.encode(), 0x1001))  # IFF_TUN | IFF_NO_PI

    def write_udp(self, src, dst, payload: bytes) -> None:
        if len(payload) > 65507:
            stats["drop"] += 1
            return
        udp = struct.pack("!HHHH", src[1], dst[1], 8 + len(payload), 0) + payload  # checksum 0 = unused (IPv4)
        h = struct.pack("!BBHHHBBH4s4s", 0x45, 0, 20 + len(udp), 0, 0x4000, 64, 17, 0, src[0], dst[0])
        try:
            os.write(self.fd, h[:10] + struct.pack("!H", checksum(h)) + h[12:] + udp)
        except OSError:
            stats["drop"] += 1


def load_turn_pool(server_arg: str, creds_path: str) -> TurnPool:
    with open(creds_path, encoding="utf-8") as f:
        c = json.load(f)
    if isinstance(c, dict) and isinstance(c.get("servers"), list) and c["servers"]:
        endpoints: list[TurnEndpoint] = []
        for idx, item in enumerate(c["servers"]):
            h, p = str(item["server"]).rsplit(":", 1)
            u = str(item["username"]).encode()
            pw = str(item["credential"]).encode()
            lbl = str(item.get("label") or f"{h}:{p}")
            endpoints.append(TurnEndpoint(h.strip(), int(p), u, pw, label=lbl))
        return TurnPool(endpoints)
    u = c["username"].encode()
    pw = c["credential"].encode()
    endpoints = []
    for raw in server_arg.split(","):
        raw = raw.strip()
        if not raw:
            continue
        h, p = raw.rsplit(":", 1)
        endpoints.append(TurnEndpoint(h.strip(), int(p), u, pw))
    return TurnPool(endpoints)


async def main() -> int:
    ap = argparse.ArgumentParser(description="UDP game traffic over a TURN relay (with multi-TURN failover)")
    ap.add_argument("--tun", default="game0")
    ap.add_argument("--server", required=True, help="HOST:PORT (or comma-separated HOST:PORT,...) of TURN server(s) or local poe-ws-bridge")
    ap.add_argument("--transport", choices=("tcp", "udp"), default="tcp")
    ap.add_argument("--creds", required=True, help='JSON file: {"username","credential"} or {"servers":[...]}')
    ap.add_argument("--turn-quota-file", default="", help="JSON file to persist monthly TURN relayed byte estimate")
    cfg = ap.parse_args()
    if cfg.turn_quota_file:
        TURN_QUOTA.configure(cfg.turn_quota_file)
    pool = load_turn_pool(cfg.server, cfg.creds)

    tun, allocs, opening = Tun(cfg.tun), {}, {}
    loop = asyncio.get_running_loop()

    async def open_alloc(local):
        candidates = pool.pick_candidates()
        for ep in candidates:
            a = Allocation(
                cfg,
                ep,
                local,
                lambda s, d, p: tun.write_udp(s, d, p),
                on_runtime_drop=pool.record_runtime_drop,
            )
            t0 = time.monotonic()
            try:
                await a.open()
            except (TurnError, OSError, asyncio.TimeoutError) as e:
                print(
                    f"[!] relay for local port {local[1]} via {ep.label} failed: {e or type(e).__name__}",
                    flush=True,
                )
                a.close(graceful=True)
                pool.mark_failed(ep, str(e or type(e).__name__))
                continue
            allocs[local] = a
            print(
                f"[+] local port {local[1]} relayed via {ep.label} "
                f"({(time.monotonic() - t0) * 1000:.0f} ms setup, lifetime={a.lifetime}s refresh={a._refresh_interval()}s)",
                flush=True,
            )
            for peer, p in opening.pop(local, []):
                a.send(peer, p)
            return
        await asyncio.sleep(2)      # all TURN servers failed: do not hammer while the game keeps sending
        opening.pop(local, None)

    bg: set[asyncio.Task] = set()

    def on_tun() -> None:
        for _ in range(64):
            try:
                p = os.read(tun.fd, 2048)
            except BlockingIOError:
                return
            if len(p) < 20:
                continue
            ihl = (p[0] & 15) * 4
            if p[0] >> 4 != 4 or p[9] != 17 or len(p) < ihl + 8 or struct.unpack_from("!H", p, 6)[0] & 0x3FFF:
                continue                # IPv4 UDP only, no fragments
            sport, dport, ulen = struct.unpack_from("!HHH", p, ihl)
            if ulen < 8 or ulen > len(p) - ihl:
                continue
            dst_ip = p[16:20]
            # Ignore local/multicast/broadcast noise (mDNS 224.0.0.251, LLMNR 224.0.0.252, SSDP 239.255.255.250)
            if dst_ip[0] >= 224 or dst_ip[0] in (0, 10, 127) or not ipaddress.IPv4Address(dst_ip).is_global:
                continue
            local, peer, data = (p[12:16], sport), (dst_ip, dport), p[ihl + 8:ihl + ulen]
            a = allocs.get(local)
            if a and not a.dead:
                a.send(peer, data)
            elif local in opening:
                if len(opening[local]) < 64:
                    opening[local].append((peer, data))
            elif len(allocs) + len(opening) < MAX_ALLOCS:
                allocs.pop(local, None)
                opening[local] = [(peer, data)]
                t = asyncio.create_task(open_alloc(local))
                bg.add(t)
                t.add_done_callback(bg.discard)
            else:
                stats["drop"] += 1

    loop.add_reader(tun.fd, on_tun)
    stop = asyncio.Event()
    for s in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(s, stop.set)
    labels = ", ".join(ep.label for ep in pool.endpoints)
    print(f"udp-game-bridge: {cfg.tun} -> TURN over {cfg.transport} [{labels}]", flush=True)
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), 10)
        except asyncio.TimeoutError:
            pass
        now = time.monotonic()
        for k, a in list(allocs.items()):
            idle_cap = IDLE_PROBE_S if a.pkts <= 4 else IDLE_S
            if a.dead or now - a.last_used > idle_cap:
                a.close(graceful=not a.dead)
                del allocs[k]
        TURN_QUOTA.flush()
        if allocs:
            print(
                f"  [udp] active={pool.active.label} ports={len(allocs)} "
                f"up={stats['up']} down={stats['down']} dropped={stats['drop']} failovers={stats['failovers']}",
                flush=True,
            )
    TURN_QUOTA.flush()
    for a in allocs.values():
        a.close(graceful=True)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
