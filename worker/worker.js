import { DurableObject } from "cloudflare:workers";
import { connect } from "cloudflare:sockets";

const ALLOWED_PORTS = new Set([6112, 20481, 21360, 12995, 443, 3478]);
const ALLOWED_HINTS = new Set(["weur", "eeur", "me", "afr"]);
const RECENT_CLOSES = [];
const H3_FRAME_KA = 0xfffffffd;
const H3_FRAME_EOF = 0xffffffff;
// v3.3: byte-bounded replay ring stores raw chunks once, doubling replay capacity under 2 MiB cap.
const DOWN_RING_MAX_FRAMES = 4096;
const DOWN_RING_MAX_BYTES = 2 * 1024 * 1024;
const UP_BUF_MAX_FRAMES = 4096;
const UP_QUEUE_MAX_BYTES = 1024 * 1024;

function encodeWsFrame(seq, payloadBytes) {
  const len = payloadBytes ? payloadBytes.byteLength : 0;
  const out = new Uint8Array(4 + len);
  new DataView(out.buffer).setUint32(0, seq >>> 0, false);
  if (len > 0) {
    out.set(payloadBytes, 4);
  }
  return out;
}

function encodeH3Frame(seq, payloadBytes) {
  const len = payloadBytes ? payloadBytes.byteLength : 0;
  const out = new Uint8Array(8 + len);
  const dv = new DataView(out.buffer);
  dv.setUint32(0, seq >>> 0, false);
  dv.setUint32(4, len >>> 0, false);
  if (len > 0) {
    out.set(payloadBytes, 8);
  }
  return out;
}

/**
 * Constant-time UTF-8 string comparison to avoid timing leaks on AUTH_TOKEN.
 */
function timingSafeEqual(a, b) {
  const enc = new TextEncoder();
  const ab = enc.encode(a);
  const bb = enc.encode(b);
  const len = Math.max(ab.length, bb.length);
  let diff = ab.length ^ bb.length;
  for (let i = 0; i < len; i++) {
    diff |= (ab[i] ?? 0) ^ (bb[i] ?? 0);
  }
  return diff === 0;
}

/**
 * Strict public IPv4 validation.
 * Rejects hostnames, IPv6, leading zeros, RFC1918, loopback, link-local,
 * CGNAT, multicast, TEST-NET, benchmarking, and reserved ranges.
 */
function isValidPublicIPv4(ip) {
  if (typeof ip !== "string") return false;
  const m = ip.match(/^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/);
  if (!m) return false;
  const octets = [];
  for (let i = 1; i <= 4; i++) {
    const part = m[i];
    if (part.length > 1 && part.startsWith("0")) return false;
    const n = Number(part);
    if (!Number.isInteger(n) || n < 0 || n > 255) return false;
    octets.push(n);
  }
  const [a, b, c] = octets;

  // 0.0.0.0/8 ("this" network)
  if (a === 0) return false;
  // 10.0.0.0/8 (RFC1918)
  if (a === 10) return false;
  // 100.64.0.0/10 (RFC6598 CGNAT)
  if (a === 100 && b >= 64 && b <= 127) return false;
  // 127.0.0.0/8 (loopback)
  if (a === 127) return false;
  // 169.254.0.0/16 (link-local & cloud metadata)
  if (a === 169 && b === 254) return false;
  // 172.16.0.0/12 (RFC1918)
  if (a === 172 && b >= 16 && b <= 31) return false;
  // 192.0.0.0/24 (IETF protocol assignments)
  if (a === 192 && b === 0 && c === 0) return false;
  // 192.0.2.0/24 (TEST-NET-1)
  if (a === 192 && b === 0 && c === 2) return false;
  // 192.168.0.0/16 (RFC1918)
  if (a === 192 && b === 168) return false;
  // 198.18.0.0/15 (benchmarking)
  if (a === 198 && (b === 18 || b === 19)) return false;
  // 198.51.100.0/24 (TEST-NET-2)
  if (a === 198 && b === 51 && c === 100) return false;
  // 203.0.113.0/24 (TEST-NET-3)
  if (a === 203 && b === 0 && c === 113) return false;
  // 224.0.0.0/4 (multicast) & 240.0.0.0/4 (reserved / broadcast)
  if (a >= 224) return false;

  return true;
}

function jsonResponse(obj, status = 200, colo = null) {
  const headers = {
    "content-type": "application/json; charset=utf-8",
    "cache-control": "no-store",
  };
  if (colo) headers["x-worker-colo"] = colo;
  return new Response(JSON.stringify(obj), { status, headers });
}

async function dialTcpWithRace(host, port, staggerMs = 80, timeoutMs = 6000) {
  const t0 = Date.now();
  let s1;
  try {
    s1 = connect({ hostname: host, port }, { allowHalfOpen: false });
  } catch (err) {
    throw new Error("connect_init_failed:" + String(err));
  }

  let s2 = null;
  let staggerTimer = null;
  let timeoutTimer = null;
  let winner = null;
  let attempts = 1;

  const wrapOpen = (sock) =>
    sock.opened.then(() => {
      if (!winner) {
        winner = sock;
        return sock;
      }
      try {
        sock.close();
      } catch (_) {}
      return winner;
    });

  try {
    const p1 = wrapOpen(s1);
    const pRace = new Promise((resolve, reject) => {
      let failures = 0;
      let totalLaunched = 1;
      let lastErr = null;

      const onFail = (err) => {
        lastErr = err;
        failures++;
        if (failures >= totalLaunched && staggerTimer === null) {
          reject(lastErr || new Error("connect_failed"));
        }
      };

      p1.then(resolve, (err) => {
        // If s1 failed immediately before stagger fired, record failure and launch s2 right away
        if (staggerTimer !== null) {
          clearTimeout(staggerTimer);
          staggerTimer = null;
          lastErr = err;
          failures++;
          try {
            s2 = connect({ hostname: host, port }, { allowHalfOpen: false });
            attempts = 2;
            totalLaunched = 2;
            wrapOpen(s2).then(resolve, onFail);
          } catch (e2) {
            reject(err);
          }
          return;
        }
        onFail(err);
      });

      staggerTimer = setTimeout(() => {
        staggerTimer = null;
        if (winner) return;
        try {
          s2 = connect({ hostname: host, port }, { allowHalfOpen: false });
          attempts = 2;
          totalLaunched = 2;
          wrapOpen(s2).then(resolve, onFail);
        } catch (_) {
          if (failures >= totalLaunched) {
            reject(lastErr || new Error("connect_failed"));
          }
        }
      }, staggerMs);
    });

    const sock = await Promise.race([
      pRace,
      new Promise((_, reject) => {
        timeoutTimer = setTimeout(() => reject(new Error("tcp_open_timeout")), timeoutMs);
      }),
    ]);

    for (const cand of [s1, s2]) {
      if (cand && cand !== sock) {
        try {
          cand.close();
        } catch (_) {}
      }
    }
    return { tcpSocket: sock, tcpOpenMs: Date.now() - t0, attempts };
  } catch (err) {
    for (const cand of [s1, s2]) {
      if (cand) {
        try {
          cand.close();
        } catch (_) {}
      }
    }
    throw err;
  } finally {
    if (staggerTimer !== null) clearTimeout(staggerTimer);
    if (timeoutTimer !== null) clearTimeout(timeoutTimer);
  }
}

function bridgeTcpWebSocket({ host, port, colo, modeLabel, waitUntilFn }) {
  return (async () => {
    let tcpSocket;
    let tcpOpenMs = 0;
    let leg2Attempts = 1;
    try {
      const dialed = await dialTcpWithRace(host, port, 80, 6000);
      tcpSocket = dialed.tcpSocket;
      tcpOpenMs = dialed.tcpOpenMs;
      leg2Attempts = dialed.attempts;
    } catch (err) {
      return jsonResponse(
        { ok: false, error: "connect_failed", detail: String(err) },
        502,
        colo
      );
    }

    const pair = new WebSocketPair();
    const [client, server] = Object.values(pair);
    server.accept();

    let closed = false;
    const openedAt = Date.now();
    let txPkts = 0;
    let txBytes = 0;
    let rxPkts = 0;
    let rxBytes = 0;

    const safeClose = (wsCode = 1000, wsReason = "closed") => {
      if (closed) return;
      closed = true;
      const rec = {
        ev: "close",
        ts: Date.now(),
        mode: modeLabel,
        host,
        port,
        colo,
        wsCode,
        wsReason,
        ms: Date.now() - openedAt,
        txPkts,
        txBytes,
        rxPkts,
        rxBytes,
      };
      if (RECENT_CLOSES.length >= 15) RECENT_CLOSES.shift();
      RECENT_CLOSES.push(rec);
      try {
        console.log(JSON.stringify(rec));
      } catch (_) {}
      try {
        if (server.readyState === 1) {
          server.close(wsCode, String(wsReason).slice(0, 120));
        }
      } catch (_) {}
      try {
        tcpSocket.close();
      } catch (_) {}
    };

    const wsReadable = new ReadableStream({
      start(controller) {
        server.addEventListener("message", (event) => {
          if (closed) return;
          const data = event.data;
          if (data instanceof ArrayBuffer) {
            if (data.byteLength > 0) {
              txPkts++;
              txBytes += data.byteLength;
              controller.enqueue(new Uint8Array(data));
            }
          } else if (ArrayBuffer.isView(data)) {
            if (data.byteLength > 0) {
              txPkts++;
              txBytes += data.byteLength;
              controller.enqueue(new Uint8Array(data.buffer, data.byteOffset, data.byteLength));
            }
          } else {
            safeClose(1003, "binary_frames_only");
            try {
              controller.close();
            } catch (_) {}
          }
        });
        server.addEventListener("close", () => {
          try {
            controller.close();
          } catch (_) {}
        });
        server.addEventListener("error", (err) => {
          try {
            controller.error(err);
          } catch (_) {}
        });
      },
    });

    const up = wsReadable
      .pipeTo(tcpSocket.writable)
      .then(() => safeClose(1000, "ws_closed"))
      .catch((err) => safeClose(1011, "tcp_write_err:" + String(err)));

    const down = tcpSocket.readable
      .pipeTo(
        new WritableStream({
          write(chunk) {
            if (closed || server.readyState !== 1) return;
            if (chunk && chunk.byteLength > 0) {
              rxPkts++;
              rxBytes += chunk.byteLength;
              try {
                server.send(chunk);
              } catch (err) {
                safeClose(1011, "ws_send_err:" + String(err));
                throw err;
              }
            }
          },
          close() {
            safeClose(1000, "tcp_eof");
          },
          abort(err) {
            safeClose(1011, "tcp_abort:" + String(err));
          },
        })
      )
      .catch((err) => safeClose(1011, "tcp_read_err:" + String(err)));

    if (waitUntilFn) {
      waitUntilFn(Promise.allSettled([up, down]));
    }

    const headers = {
      "x-worker-tcp-ms": String(tcpOpenMs),
      "x-worker-leg2-tries": String(leg2Attempts),
      "x-worker-mode": modeLabel,
    };
    if (colo) headers["x-worker-colo"] = colo;
    return new Response(null, {
      status: 101,
      webSocket: client,
      headers,
    });
  })();
}

export class PoeRelayDO extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    this.sessions = new Map(); // sid -> multipath session state (multi-session pinned hub!)
    this.initPromises = new Map(); // sid -> Promise<state> (strictly 1 upstream TCP dial per sid)
    this.closedSids = new Set(); // bounded tombstone set preventing late-leg zombie TCP dials
    this.cachedColo = null;
  }

  _markClosed(sid) {
    if (!sid) return;
    this.closedSids.add(sid);
    if (this.closedSids.size > 100) {
      const oldest = this.closedSids.values().next().value;
      this.closedSids.delete(oldest);
    }
  }

  _maybeArmOrphan(state) {
    if (
      !state.closed &&
      state.sockets.size === 0 &&
      state.h3Streams.size === 0 &&
      !state.orphanTimer
    ) {
      // Keep TCP socket + downRing alive for 15s for zero-kick micro-flap recovery!
      state.orphanTimer = setTimeout(() => {
        state.orphanTimer = null;
        if (!state.closed && state.sockets.size === 0 && state.h3Streams.size === 0) {
          state.closeAll("all_legs_lost");
        }
      }, 15000);
    }
  }

  async _getColo() {
    if (this.cachedColo) return this.cachedColo;
    try {
      const resp = await fetch("https://1.1.1.1/cdn-cgi/trace", {
        signal: AbortSignal.timeout(2500),
      });
      const text = await resp.text();
      const m = text.match(/^colo=([A-Z0-9]+)$/m);
      if (m) {
        this.cachedColo = m[1];
        return this.cachedColo;
      }
    } catch (_) {}
    return "DO";
  }

  async _initMultipathState(sid, host, port, edgeColo) {
    const dialed = await dialTcpWithRace(host, port, 80, 6000);
    const state = {
      sid,
      host,
      port,
      edgeColo,
      tcpSocket: dialed.tcpSocket,
      tcpWriter: dialed.tcpSocket.writable.getWriter(),
      tcpOpenMs: dialed.tcpOpenMs,
      leg2Attempts: dialed.attempts,
      sockets: new Set(),
      h3Streams: new Set(), // Active HTTP/3 QUIC GET downlink ReadableStream controllers
      downSeq: 0,
      downRing: [], // byte-bounded ring buffer { seq, chunk } for zero-kick resume_rx replay
      downRingHead: 0,
      downRingBytes: 0,
      upExpectedSeq: 0,
      upBuf: new Map(),
      upQueue: [], // flat async drain queue (O(1) head cursor, bounded to UP_QUEUE_MAX_BYTES)
      upQueueHead: 0,
      upQueueBytes: 0,
      draining: false,
      closed: false,
      orphanTimer: null,
      openedAt: Date.now(),
      txPkts: 0,
      txBytes: 0,
      rxPkts: 0,
      rxBytes: 0,
      maxLegs: 0,
      shedCount: 0,
    };

    state.oldestDownSeq = () =>
      state.downRingHead < state.downRing.length ? state.downRing[state.downRingHead].seq : state.downSeq;

    const drainUp = async () => {
      if (state.draining) return;
      state.draining = true;
      try {
        while (!state.closed && state.upQueueHead < state.upQueue.length) {
          const payload = state.upQueue[state.upQueueHead];
          state.upQueue[state.upQueueHead] = undefined;
          state.upQueueHead++;
          state.upQueueBytes = Math.max(0, state.upQueueBytes - payload.byteLength);
          if (state.upQueueHead >= 256 || state.upQueueHead >= state.upQueue.length) {
            state.upQueue = state.upQueue.slice(state.upQueueHead);
            state.upQueueHead = 0;
          }
          await state.tcpWriter.write(payload);
        }
      } catch (err) {
        closeAll("tcp_write_err:" + String(err));
      } finally {
        state.draining = false;
        if (!state.closed && state.upQueueHead < state.upQueue.length) {
          drainUp();
        }
      }
    };
    state.enqueueUp = (payload) => {
      if (state.closed || !payload || payload.byteLength === 0) return;
      if (state.upQueueBytes + payload.byteLength > UP_QUEUE_MAX_BYTES) {
        closeAll("up_queue_overflow");
        return;
      }
      state.txPkts++;
      state.txBytes += payload.byteLength;
      state.upQueue.push(payload);
      state.upQueueBytes += payload.byteLength;
      if (!state.draining) {
        drainUp();
      }
    };

    const closeAll = (reason = "mp_eof") => {
      if (state.closed) return;
      state.closed = true;
      if (state.orphanTimer) {
        clearTimeout(state.orphanTimer);
        state.orphanTimer = null;
      }
      this._markClosed(sid);
      const rec = {
        ev: "close",
        ts: Date.now(),
        mode: "multipath-do-v3.3",
        sid,
        doColo: this.cachedColo || "DO",
        host: state.host,
        port: state.port,
        colo: state.edgeColo,
        wsCode: 1000,
        wsReason: String(reason).slice(0, 120),
        ms: Date.now() - state.openedAt,
        txPkts: state.txPkts,
        txBytes: state.txBytes,
        rxPkts: state.rxPkts,
        rxBytes: state.rxBytes,
        maxLegs: state.maxLegs,
        shedCount: state.shedCount,
      };
      if (RECENT_CLOSES.length >= 15) RECENT_CLOSES.shift();
      RECENT_CLOSES.push(rec);
      try {
        console.log(JSON.stringify(rec));
      } catch (_) {}

      // EOF carries final downSeq so the client can drain in-flight frames on slower legs before closing.
      const eofFrame = new Uint8Array(8);
      new DataView(eofFrame.buffer).setUint32(0, 0xffffffff, false);
      new DataView(eofFrame.buffer).setUint32(4, state.downSeq, false);
      for (const ws of state.sockets) {
        try {
          if (ws.readyState === 1) {
            ws.send(eofFrame);
            ws.close(1000, String(reason).slice(0, 100));
          }
        } catch (_) {}
      }
      state.sockets.clear();

      const finalSeqBuf = new Uint8Array(4);
      new DataView(finalSeqBuf.buffer).setUint32(0, state.downSeq, false);
      const h3Eof = encodeH3Frame(H3_FRAME_EOF, finalSeqBuf);
      for (const h3 of state.h3Streams) {
        if (h3.closed) continue;
        h3.closed = true;
        if (h3.kaTimer) {
          clearInterval(h3.kaTimer);
          h3.kaTimer = null;
        }
        try {
          h3.controller.enqueue(h3Eof);
          h3.controller.close();
        } catch (_) {}
      }
      state.h3Streams.clear();

      state.upQueue.length = 0;
      state.upQueueHead = 0;
      state.upQueueBytes = 0;
      state.upBuf.clear();
      state.downRing.length = 0;
      state.downRingHead = 0;
      state.downRingBytes = 0;
      try {
        state.tcpWriter.releaseLock();
      } catch (_) {}
      try {
        state.tcpSocket.close();
      } catch (_) {}
      if (this.sessions.get(sid) === state) {
        this.sessions.delete(sid);
      }
      this.initPromises.delete(sid);
    };
    state.closeAll = closeAll;
    this.sessions.set(sid, state);

    // Single TCP -> buffer into downRing -> broadcast to ALL healthy active WebSocket & H3 legs
    const self = this;
    const pumpDown = state.tcpSocket.readable
      .pipeTo(
        new WritableStream({
          write(chunk) {
            if (state.closed || !chunk || chunk.byteLength === 0) return;
            state.rxPkts++;
            state.rxBytes += chunk.byteLength;
            const seq = state.downSeq++;
            const stored =
              chunk.byteOffset === 0 && chunk.byteLength === chunk.buffer.byteLength
                ? chunk
                : chunk.slice();

            // Always buffer in downRing even when sockets & h3Streams are empty (fixes empty-set deadlock!)
            state.downRing.push({ seq, chunk: stored });
            state.downRingBytes += stored.byteLength;
            while (
              state.downRing.length - state.downRingHead > DOWN_RING_MAX_FRAMES ||
              state.downRingBytes > DOWN_RING_MAX_BYTES
            ) {
              const evicted = state.downRing[state.downRingHead];
              state.downRing[state.downRingHead] = undefined;
              state.downRingHead++;
              state.downRingBytes -= evicted.chunk.byteLength;
            }
            if (state.downRingHead >= 512) {
              state.downRing = state.downRing.slice(state.downRingHead);
              state.downRingHead = 0;
            }

            if (state.sockets.size > 0) {
              const framed = encodeWsFrame(seq, stored);
              const nowMs = Date.now();
              let maxWsAckSeq = null;
              let healthyH3 = 0;
              for (const h3 of state.h3Streams) {
                if (!h3.closed && (h3.controller.desiredSize === null || h3.controller.desiredSize > 0)) {
                  healthyH3++;
                }
              }
              const deadWs = [];
              const wsEval = [];
              let healthyWs = 0;
              for (const ws of state.sockets) {
                if (ws.readyState !== 1) {
                  deadWs.push(ws);
                  continue;
                }
                if (ws._lastRxAckSeq !== null && ws._lastRxAckSeq !== undefined) {
                  if (maxWsAckSeq === null || ws._lastRxAckSeq > maxWsAckSeq) {
                    maxWsAckSeq = ws._lastRxAckSeq;
                  }
                }
              }
              for (const ws of deadWs) {
                state.sockets.delete(ws);
                self._maybeArmOrphan(state);
              }
              for (const ws of state.sockets) {
                // workerd-safe shedding: ws.bufferedAmount is unsupported/always 0 in workerd,
                // so shed legs whose 1/s DO ping went silent (>3s) or whose RX ACK lags >256 frames
                // for >1.5s (or >128 frames behind a sibling WS leg), without false-shedding healthy
                // sub-second bursts or blackholing the last remaining active leg.
                const pingSilent = ws._lastPingTs > 0 && nowMs - ws._lastPingTs > 3000;
                const hasAck = ws._lastRxAckSeq !== null && ws._lastRxAckSeq !== undefined;
                const rxLag = hasAck ? seq - ws._lastRxAckSeq : 0;
                const rxStalled =
                  hasAck &&
                  rxLag > 256 &&
                  (nowMs - ws._lastRxAdvanceTs > 1500 ||
                    (maxWsAckSeq !== null && maxWsAckSeq > ws._lastRxAckSeq + 128));
                if (!pingSilent && !rxStalled) {
                  healthyWs++;
                }
                wsEval.push({ ws, pingSilent, rxStalled });
              }
              const hasOtherHealthyLeg = healthyWs + healthyH3 > 0;
              for (const { ws, pingSilent, rxStalled } of wsEval) {
                try {
                  if ((pingSilent || rxStalled) && hasOtherHealthyLeg) {
                    // Break irreversible rxStalled latch: if leg is still ping-alive, forward 1 probe frame
                    // every 500ms so client max_seq and _lastRxAckSeq can advance once the leg drains.
                    if (
                      !pingSilent &&
                      ws._lastPingTs > 0 &&
                      nowMs - ws._lastPingTs <= 2000 &&
                      nowMs - (ws._lastShedProbeMs || 0) >= 500
                    ) {
                      ws._lastShedProbeMs = nowMs;
                      ws.send(framed);
                    } else {
                      state.shedCount++;
                    }
                    continue;
                  }
                  ws.send(framed);
                } catch (_) {
                  state.sockets.delete(ws);
                  self._maybeArmOrphan(state);
                }
              }
            }

            if (state.h3Streams.size > 0) {
              const h3Framed = encodeH3Frame(seq, stored);
              for (const h3 of state.h3Streams) {
                if (h3.closed) {
                  state.h3Streams.delete(h3);
                  self._maybeArmOrphan(state);
                  continue;
                }
                try {
                  if (h3.controller.desiredSize !== null && h3.controller.desiredSize <= 0) {
                    state.shedCount++;
                    continue;
                  }
                  h3.controller.enqueue(h3Framed);
                } catch (_) {
                  h3.closed = true;
                  if (h3.kaTimer) {
                    clearInterval(h3.kaTimer);
                    h3.kaTimer = null;
                  }
                  state.h3Streams.delete(h3);
                  self._maybeArmOrphan(state);
                }
              }
            }
          },
          close() {
            closeAll("tcp_eof");
          },
          abort(err) {
            closeAll("tcp_abort:" + String(err));
          },
        })
      )
      .catch((err) => closeAll("tcp_read_err:" + String(err)));

    this.ctx.waitUntil(pumpDown);
    return state;
  }

  async handleMultipath(request, sid, host, port, edgeColo, legId, gen = "0", resumeRxRaw = null) {
    if (this.closedSids.has(sid)) {
      return jsonResponse({ ok: false, error: "mp_session_closed" }, 410, edgeColo);
    }

    // Prevent zombie upstream TCP dials if the DO isolate was evicted mid-session
    const genNum = /^\d+$/.test(String(gen)) ? Number(gen) : 0;
    const resumeRxNum = resumeRxRaw !== null && /^\d+$/.test(resumeRxRaw) ? Number(resumeRxRaw) : 0;
    if (!this.sessions.has(sid) && !this.initPromises.has(sid) && (genNum > 0 || resumeRxNum > 0)) {
      return jsonResponse({ ok: false, error: "mp_session_evicted" }, 410, edgeColo);
    }

    // Initialize the single shared upstream TCP connection strictly once per sid
    let state = this.sessions.get(sid);
    if (!state) {
      let initP = this.initPromises.get(sid);
      if (!initP) {
        initP = this._initMultipathState(sid, host, port, edgeColo).catch((err) => {
          this.initPromises.delete(sid);
          throw err;
        });
        this.initPromises.set(sid, initP);
      }
      try {
        state = await initP;
      } catch (err) {
        return jsonResponse(
          { ok: false, error: "mp_connect_failed", detail: String(err) },
          502,
          edgeColo
        );
      }
    }

    if (!state || state.closed || this.closedSids.has(sid)) {
      return jsonResponse({ ok: false, error: "mp_session_closed" }, 410, edgeColo);
    }
    if (state.host !== host || state.port !== port) {
      return jsonResponse({ ok: false, error: "mp_target_mismatch" }, 400, edgeColo);
    }

    // Fail fast if no legs remain and the frames needed by this client were already evicted.
    if (
      resumeRxRaw !== null &&
      /^\d+$/.test(resumeRxRaw) &&
      state.sockets.size === 0 &&
      state.h3Streams.size === 0
    ) {
      const oldest = state.oldestDownSeq();
      if (Number(resumeRxRaw) < oldest) {
        state.closeAll("resume_gap");
        return jsonResponse({ ok: false, error: "mp_resume_gap" }, 410, edgeColo);
      }
    }

    if (state.orphanTimer) {
      clearTimeout(state.orphanTimer);
      state.orphanTimer = null;
    }

    const pair = new WebSocketPair();
    const [client, server] = Object.values(pair);
    server.accept();
    server._lastPingTs = 0;
    server._lastRxAckSeq = null;
    server._lastRxAdvanceTs = 0;
    server._lastShedProbeMs = 0;
    state.sockets.add(server);
    if (state.sockets.size + state.h3Streams.size > state.maxLegs) {
      state.maxLegs = state.sockets.size + state.h3Streams.size;
    }

    // Replay buffered downstream frames if this leg resumed after empty-set or startup race
    let resumeFrom = null;
    if (resumeRxRaw !== null && /^\d+$/.test(resumeRxRaw)) {
      resumeFrom = Number(resumeRxRaw);
    } else if (state.downSeq > 0 && state.sockets.size === 1) {
      resumeFrom = 0;
    }
    if (resumeFrom !== null && state.downRingHead < state.downRing.length) {
      for (let i = state.downRingHead; i < state.downRing.length; i++) {
        const entry = state.downRing[i];
        if (entry.seq >= resumeFrom) {
          try {
            if (server.readyState === 1) {
              server.send(encodeWsFrame(entry.seq, entry.chunk));
            }
          } catch (_) {
            break;
          }
        }
      }
    }

    const flushOrdered = () => {
      while (state.upBuf.has(state.upExpectedSeq)) {
        const payload = state.upBuf.get(state.upExpectedSeq);
        state.upBuf.delete(state.upExpectedSeq);
        state.upExpectedSeq++;
        state.enqueueUp(payload);
      }
    };

    server.addEventListener("message", (event) => {
      if (state.closed) return;
      let bytes;
      if (event.data instanceof ArrayBuffer) {
        bytes = new Uint8Array(event.data);
      } else if (ArrayBuffer.isView(event.data)) {
        bytes = new Uint8Array(event.data.buffer, event.data.byteOffset, event.data.byteLength);
      } else {
        return;
      }
      if (bytes.byteLength < 4) return;
      const seq = new DataView(bytes.buffer, bytes.byteOffset, 4).getUint32(0, false);

      // Per-leg end-to-end echo (home <-> DO): reply ONLY on this leg and append cumulative upExpectedSeq ACK.
      // Supports v3.2 12-byte pings and v3.3 16-byte pings (trailing 4-byte clientExpectedRxSeq).
      if (seq === 0xfffffffe) {
        const nowMs = Date.now();
        server._lastPingTs = nowMs;
        if (bytes.byteLength >= 16) {
          const ackSeq = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength).getUint32(12, false);
          if (server._lastRxAckSeq === null || ackSeq > server._lastRxAckSeq) {
            server._lastRxAdvanceTs = nowMs;
          }
          server._lastRxAckSeq = ackSeq;
        }
        try {
          if (server.readyState === 1) {
            const pong = new Uint8Array(bytes.byteLength + 4);
            pong.set(bytes, 0);
            new DataView(pong.buffer).setUint32(bytes.byteLength, state.upExpectedSeq, false);
            server.send(pong);
          }
        } catch (_) {}
        return;
      }

      if (seq === 0xffffffff) {
        state.closeAll("client_eof");
        return;
      }
      if (seq < state.upExpectedSeq || state.upBuf.has(seq)) {
        return; // Duplicate from slower leg — discard immediately!
      }
      // Zero-copy subarray view
      const payload = bytes.subarray(4);
      if (payload.byteLength === 0) return;
      if (seq === state.upExpectedSeq) {
        state.upExpectedSeq++;
        state.enqueueUp(payload);
        if (state.upBuf.size > 0) flushOrdered();
      } else if (state.upBuf.size < UP_BUF_MAX_FRAMES) {
        // Clone only when parking out-of-order inside reorder map
        state.upBuf.set(seq, payload.slice());
      } else {
        state.closeAll("reorder_overflow");
      }
    });

    const onLegDrop = () => {
      state.sockets.delete(server);
      this._maybeArmOrphan(state);
    };
    server.addEventListener("close", onLegDrop);
    server.addEventListener("error", onLegDrop);

    const doLabel = this.cachedColo || "DO";
    const oldestSeq = state.oldestDownSeq();
    return new Response(null, {
      status: 101,
      webSocket: client,
      headers: {
        "x-worker-colo": `${edgeColo}->${doLabel}:MP(${legId}.${gen})`,
        "x-worker-tcp-ms": String(state.tcpOpenMs),
        "x-worker-leg2-tries": String(state.leg2Attempts),
        "x-worker-mp-legs": String(state.sockets.size + state.h3Streams.size),
        "x-do-up-expected-seq": String(state.upExpectedSeq),
        "x-do-oldest-seq": String(oldestSeq),
        "x-worker-mode": "multipath-do-v3.3",
      },
    });
  }

  async handleH3Down(request, sid, host, port, edgeColo, legId, gen = "0", resumeRxRaw = null) {
    if (this.closedSids.has(sid)) {
      return jsonResponse({ ok: false, error: "mp_session_closed" }, 410, edgeColo);
    }

    // Prevent zombie upstream TCP dials if the DO isolate was evicted mid-session
    const genNum = /^\d+$/.test(String(gen)) ? Number(gen) : 0;
    const resumeRxNum = resumeRxRaw !== null && /^\d+$/.test(resumeRxRaw) ? Number(resumeRxRaw) : 0;
    if (!this.sessions.has(sid) && !this.initPromises.has(sid) && (genNum > 0 || resumeRxNum > 0)) {
      return jsonResponse({ ok: false, error: "mp_session_evicted" }, 410, edgeColo);
    }

    let state = this.sessions.get(sid);
    if (!state) {
      let initP = this.initPromises.get(sid);
      if (!initP) {
        initP = this._initMultipathState(sid, host, port, edgeColo).catch((err) => {
          this.initPromises.delete(sid);
          throw err;
        });
        this.initPromises.set(sid, initP);
      }
      try {
        state = await initP;
      } catch (err) {
        return jsonResponse(
          { ok: false, error: "mp_connect_failed", detail: String(err) },
          502,
          edgeColo
        );
      }
    }

    if (!state || state.closed || this.closedSids.has(sid)) {
      return jsonResponse({ ok: false, error: "mp_session_closed" }, 410, edgeColo);
    }
    if (state.host !== host || state.port !== port) {
      return jsonResponse({ ok: false, error: "mp_target_mismatch" }, 400, edgeColo);
    }

    // Fail fast if no legs remain and the frames needed by this client were already evicted.
    if (
      resumeRxRaw !== null &&
      /^\d+$/.test(resumeRxRaw) &&
      state.sockets.size === 0 &&
      state.h3Streams.size === 0
    ) {
      const oldest = state.oldestDownSeq();
      if (Number(resumeRxRaw) < oldest) {
        state.closeAll("resume_gap");
        return jsonResponse({ ok: false, error: "mp_resume_gap" }, 410, edgeColo);
      }
    }

    if (state.orphanTimer) {
      clearTimeout(state.orphanTimer);
      state.orphanTimer = null;
    }

    const kaFrame = encodeH3Frame(H3_FRAME_KA, null);
    let h3Entry = null;
    const self = this;
    const stream = new ReadableStream(
      {
        start(controller) {
          h3Entry = { controller, closed: false, kaTimer: null };
          state.h3Streams.add(h3Entry);
          if (state.sockets.size + state.h3Streams.size > state.maxLegs) {
            state.maxLegs = state.sockets.size + state.h3Streams.size;
          }

          let resumeFrom = null;
          if (resumeRxRaw !== null && /^\d+$/.test(resumeRxRaw)) {
            resumeFrom = Number(resumeRxRaw);
          } else if (state.downSeq > 0 && state.sockets.size === 0 && state.h3Streams.size === 1) {
            resumeFrom = 0;
          }
          if (resumeFrom !== null && state.downRingHead < state.downRing.length) {
            for (let i = state.downRingHead; i < state.downRing.length; i++) {
              if (controller.desiredSize !== null && controller.desiredSize <= 0) {
                break;
              }
              const entry = state.downRing[i];
              if (entry.seq >= resumeFrom) {
                try {
                  controller.enqueue(encodeH3Frame(entry.seq, entry.chunk));
                } catch (_) {
                  break;
                }
              }
            }
          }

          // Send immediate 0-byte keepalive so HTTP/3 response headers flush instantly
          try {
            controller.enqueue(kaFrame);
          } catch (_) {}

          h3Entry.kaTimer = setInterval(() => {
            if (!h3Entry || h3Entry.closed || state.closed) {
              if (h3Entry && h3Entry.kaTimer) {
                clearInterval(h3Entry.kaTimer);
                h3Entry.kaTimer = null;
              }
              return;
            }
            try {
              controller.enqueue(kaFrame);
            } catch (_) {
              h3Entry.closed = true;
              if (h3Entry.kaTimer) {
                clearInterval(h3Entry.kaTimer);
                h3Entry.kaTimer = null;
              }
              state.h3Streams.delete(h3Entry);
              self._maybeArmOrphan(state);
            }
          }, 15000);
        },
        cancel() {
          if (h3Entry) {
            h3Entry.closed = true;
            if (h3Entry.kaTimer) {
              clearInterval(h3Entry.kaTimer);
              h3Entry.kaTimer = null;
            }
            state.h3Streams.delete(h3Entry);
          }
          self._maybeArmOrphan(state);
        },
      },
      new ByteLengthQueuingStrategy({ highWaterMark: 65536 })
    );

    const doLabel = this.cachedColo || "DO";
    const oldestSeq = state.oldestDownSeq();
    return new Response(stream, {
      status: 200,
      headers: {
        "content-type": "application/octet-stream",
        "cache-control": "no-store",
        "x-accel-buffering": "no",
        "x-worker-colo": `${edgeColo}->${doLabel}:H3(${legId}.${gen})`,
        "x-worker-tcp-ms": String(state.tcpOpenMs),
        "x-worker-leg2-tries": String(state.leg2Attempts),
        "x-worker-mp-legs": String(state.sockets.size + state.h3Streams.size),
        "x-do-up-expected-seq": String(state.upExpectedSeq),
        "x-do-oldest-seq": String(oldestSeq),
        "x-worker-mode": "h3-down-v3.3",
      },
    });
  }

  async fetch(request) {
    const url = new URL(request.url);
    const edgeColo = request.headers.get("x-edge-colo") ?? request.cf?.colo ?? "DO";

    if (url.pathname === "/debug") {
      const doColo = await this._getColo();
      return jsonResponse(
        {
          ok: true,
          colo: `${edgeColo}->${doColo}`,
          doColo,
          edgeColo,
          activeSessions: this.sessions.size,
          count: RECENT_CLOSES.length,
          recent: RECENT_CLOSES,
        },
        200,
        `${edgeColo}->${doColo}`
      );
    }

    if (url.pathname === "/colo") {
      const doColo = await this._getColo();
      const hub = url.searchParams.get("hub") ?? "";
      const jur = url.searchParams.get("jur") ?? "";
      const probeHost = url.searchParams.get("probe_host") ?? "";
      const probePort = Number(url.searchParams.get("probe_port") ?? "0");
      let pinned = false;
      if (url.searchParams.get("pin") === "1") {
        try {
          await this.ctx.storage.put("pin", 1);
          pinned = true;
        } catch (_) {}
      }
      let probeMs = null;
      let probeTries = null;
      let probeErr = null;
      if (probeHost && probePort) {
        try {
          const dialed = await dialTcpWithRace(probeHost, probePort, 80, 4000);
          probeMs = dialed.tcpOpenMs;
          probeTries = dialed.attempts;
          try {
            dialed.tcpSocket.close();
          } catch (_) {}
        } catch (err) {
          probeErr = String(err);
        }
      }
      return jsonResponse(
        {
          ok: true,
          hub,
          jur,
          doColo,
          edgeColo,
          pinned,
          activeSessions: this.sessions.size,
          probeMs,
          probeTries,
          probeErr,
          ts: Date.now(),
        },
        200,
        `${edgeColo}->${doColo}`
      );
    }

    const host = url.searchParams.get("host") ?? "";
    const port = Number(url.searchParams.get("port") ?? "0");
    const mpSid = url.searchParams.get("mp") ?? "";
    if (url.pathname === "/h3-down") {
      const legId = url.searchParams.get("leg") ?? "0";
      const gen = url.searchParams.get("gen") ?? "0";
      const resumeRxRaw = url.searchParams.get("resume_rx");
      return this.handleH3Down(request, mpSid, host, port, edgeColo, legId, gen, resumeRxRaw);
    }
    if (mpSid) {
      const legId = url.searchParams.get("leg") ?? "0";
      const gen = url.searchParams.get("gen") ?? "0";
      const resumeRxRaw = url.searchParams.get("resume_rx");
      return this.handleMultipath(request, mpSid, host, port, edgeColo, legId, gen, resumeRxRaw);
    }
    const hint = url.searchParams.get("do") ?? "weur";
    return bridgeTcpWebSocket({
      host,
      port,
      colo: `${edgeColo}->DO(${hint})`,
      modeLabel: `do-${hint}`,
      waitUntilFn: (p) => this.ctx.waitUntil(p),
    });
  }
}

function requireAuth(request, env, colo) {
  if (
    !env ||
    typeof env.AUTH_TOKEN !== "string" ||
    env.AUTH_TOKEN.length === 0
  ) {
    return jsonResponse(
      { ok: false, error: "server_misconfigured_auth_token_unset" },
      500,
      colo
    );
  }
  const authHeader = request.headers.get("authorization") ?? "";
  if (!authHeader.startsWith("Bearer ")) {
    return jsonResponse({ ok: false, error: "unauthorized" }, 401, colo);
  }
  const suppliedToken = authHeader.slice(7);
  if (!suppliedToken || !timingSafeEqual(suppliedToken, env.AUTH_TOKEN)) {
    return jsonResponse({ ok: false, error: "unauthorized" }, 401, colo);
  }
  return null;
}

function getRelayStub(env, name, jurRaw, doHintRaw) {
  const jur = (jurRaw ?? "").toLowerCase();
  // CRITICAL: NEVER pass locationHint together with jurisdiction("eu")!
  if (jur === "eu" && typeof env.RELAY_DO.jurisdiction === "function") {
    const ns = env.RELAY_DO.jurisdiction("eu");
    return ns.get(ns.idFromName(name));
  }
  const id = env.RELAY_DO.idFromName(name);
  const opts = ALLOWED_HINTS.has(doHintRaw) ? { locationHint: doHintRaw } : undefined;
  return opts ? env.RELAY_DO.get(id, opts) : env.RELAY_DO.get(id);
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    const colo = request.cf?.colo ?? null;

    if (url.pathname === "/health") {
      return jsonResponse(
        {
          ok: true,
          colo,
          country: request.cf?.country ?? null,
          ray: request.headers.get("cf-ray") ?? null,
          ts: Date.now(),
        },
        200,
        colo
      );
    }

    if (url.pathname === "/debug") {
      const authErr = requireAuth(request, env, colo);
      if (authErr) return authErr;
      const hub = url.searchParams.get("hub") ?? "";
      if (hub && /^[a-zA-Z0-9_-]{3,48}$/.test(hub) && env.RELAY_DO) {
        const jur = (url.searchParams.get("jur") ?? "").toLowerCase();
        const doHintRaw = (url.searchParams.get("do") ?? "").toLowerCase();
        const stub = getRelayStub(env, hub, jur, doHintRaw);
        const fwdHeaders = new Headers(request.headers);
        if (colo) fwdHeaders.set("x-edge-colo", colo);
        return stub.fetch(new Request(request.url, { headers: fwdHeaders }));
      }
      return jsonResponse(
        {
          ok: true,
          colo,
          count: RECENT_CLOSES.length,
          recent: RECENT_CLOSES,
        },
        200,
        colo
      );
    }

    // Authenticated HTTP/3 chunk streaming PoC: measures exact arrival timing of POST chunks
    if (url.pathname === "/h3-test") {
      const authErr = requireAuth(request, env, colo);
      if (authErr) return authErr;
      if (request.method !== "POST") {
        return jsonResponse({ ok: false, error: "method_not_allowed" }, 405, colo);
      }
      const t0 = Date.now();
      const chunks = [];
      let totalBytes = 0;
      if (request.body) {
        const reader = request.body.getReader();
        let i = 0;
        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          const sz = value ? value.byteLength : 0;
          totalBytes += sz;
          chunks.push({ i, bytes: sz, dt_ms: Date.now() - t0 });
          i++;
          if (i >= 64) break;
        }
      }
      return jsonResponse(
        {
          ok: true,
          colo,
          chunks,
          totalBytes,
          totalMs: Date.now() - t0,
        },
        200,
        colo
      );
    }

    // Authenticated HTTP/3 GET downlink unbuffered streaming gate test (10x40B every 100ms)
    if (url.pathname === "/h3-down-test") {
      const authErr = requireAuth(request, env, colo);
      if (authErr) return authErr;
      const stream = new ReadableStream({
        start(controller) {
          let i = 0;
          const payload = new Uint8Array(32).fill(0x41);
          const emit = () => {
            if (i >= 10) {
              try {
                controller.close();
              } catch (_) {}
              return;
            }
            const frame = encodeH3Frame(i, payload);
            try {
              controller.enqueue(frame);
            } catch (_) {
              return;
            }
            i++;
            if (i < 10) {
              setTimeout(emit, 100);
            } else {
              try {
                controller.close();
              } catch (_) {}
            }
          };
          emit();
        },
      });
      return new Response(stream, {
        status: 200,
        headers: {
          "content-type": "application/octet-stream",
          "cache-control": "no-store",
          "x-accel-buffering": "no",
          ...(colo ? { "x-worker-colo": colo } : {}),
        },
      });
    }

    // Authenticated HTTP/3 QUIC streaming downlink into a shared Multipath DO session
    if (url.pathname === "/h3-down") {
      const authErr = requireAuth(request, env, colo);
      if (authErr) return authErr;
      if (!env.RELAY_DO) {
        return jsonResponse({ ok: false, error: "do_unavailable" }, 500, colo);
      }
      const portStr = url.searchParams.get("port") ?? "";
      if (!/^\d{1,5}$/.test(portStr)) {
        return jsonResponse({ ok: false, error: "invalid_port" }, 400, colo);
      }
      const port = Number(portStr);
      if (!ALLOWED_PORTS.has(port)) {
        return jsonResponse({ ok: false, error: "port_not_allowed" }, 403, colo);
      }
      const host = url.searchParams.get("host") ?? "";
      if (!isValidPublicIPv4(host)) {
        return jsonResponse({ ok: false, error: "host_must_be_public_ipv4" }, 403, colo);
      }
      const mpSid = url.searchParams.get("mp") ?? "";
      if (!mpSid || !/^[a-zA-Z0-9_-]{8,48}$/.test(mpSid)) {
        return jsonResponse({ ok: false, error: "invalid_mp_sid" }, 400, colo);
      }
      const hub = url.searchParams.get("hub") ?? "";
      const jur = (url.searchParams.get("jur") ?? "").toLowerCase();
      const doHintRaw = (url.searchParams.get("do") ?? "").toLowerCase();
      const doName = /^[a-zA-Z0-9_-]{3,48}$/.test(hub) ? hub : `mp-${mpSid}`;
      const stub = getRelayStub(env, doName, jur, doHintRaw);
      const fwdHeaders = new Headers(request.headers);
      if (colo) fwdHeaders.set("x-edge-colo", colo);
      return stub.fetch(new Request(request.url, { headers: fwdHeaders }));
    }

    // Authenticated EU hub colo discovery & optional target TCP latency probe
    if (url.pathname === "/colo") {
      const authErr = requireAuth(request, env, colo);
      if (authErr) return authErr;
      if (!env.RELAY_DO) {
        return jsonResponse({ ok: false, error: "do_unavailable" }, 500, colo);
      }
      const hub = url.searchParams.get("hub") ?? "";
      if (!/^[a-zA-Z0-9_-]{3,48}$/.test(hub)) {
        return jsonResponse({ ok: false, error: "invalid_hub" }, 400, colo);
      }
      const probeHost = url.searchParams.get("probe_host") ?? "";
      const probePortStr = url.searchParams.get("probe_port") ?? "";
      if (probeHost || probePortStr) {
        if (!/^\d{1,5}$/.test(probePortStr) || !ALLOWED_PORTS.has(Number(probePortStr))) {
          return jsonResponse({ ok: false, error: "port_not_allowed" }, 403, colo);
        }
        if (!isValidPublicIPv4(probeHost)) {
          return jsonResponse({ ok: false, error: "host_must_be_public_ipv4" }, 403, colo);
        }
      }
      const jur = (url.searchParams.get("jur") ?? "eu").toLowerCase();
      const doHintRaw = (url.searchParams.get("do") ?? "").toLowerCase();
      const stub = getRelayStub(env, hub, jur, doHintRaw);
      const fwdHeaders = new Headers(request.headers);
      if (colo) fwdHeaders.set("x-edge-colo", colo);
      return stub.fetch(new Request(request.url, { headers: fwdHeaders }));
    }

    if (url.pathname !== "/tcp") {
      return jsonResponse({ ok: false, error: "not_found" }, 404, colo);
    }

    const authErr = requireAuth(request, env, colo);
    if (authErr) return authErr;

    // Require WebSocket upgrade.
    const upgrade = (request.headers.get("upgrade") ?? "").toLowerCase();
    if (upgrade !== "websocket") {
      return jsonResponse({ ok: false, error: "upgrade_required" }, 426, colo);
    }

    // Strict port allowlist.
    const portStr = url.searchParams.get("port") ?? "";
    if (!/^\d{1,5}$/.test(portStr)) {
      return jsonResponse({ ok: false, error: "invalid_port" }, 400, colo);
    }
    const port = Number(portStr);
    if (!ALLOWED_PORTS.has(port)) {
      return jsonResponse({ ok: false, error: "port_not_allowed" }, 403, colo);
    }

    // Strict public IPv4 validation.
    const host = url.searchParams.get("host") ?? "";
    if (!isValidPublicIPv4(host)) {
      return jsonResponse(
        { ok: false, error: "host_must_be_public_ipv4" },
        403,
        colo
      );
    }

    // Multi-Path Packet Duplication session into a pinned EU hub or ephemeral DO
    const mpSid = url.searchParams.get("mp") ?? "";
    if (mpSid && /^[a-zA-Z0-9_-]{8,48}$/.test(mpSid) && env.RELAY_DO) {
      const hub = url.searchParams.get("hub") ?? "";
      const jur = (url.searchParams.get("jur") ?? "").toLowerCase();
      const doHintRaw = (url.searchParams.get("do") ?? "").toLowerCase();
      const doName = /^[a-zA-Z0-9_-]{3,48}$/.test(hub) ? hub : `mp-${mpSid}`;
      const stub = getRelayStub(env, doName, jur, doHintRaw);
      const fwdHeaders = new Headers(request.headers);
      if (colo) fwdHeaders.set("x-edge-colo", colo);
      return stub.fetch(new Request(request.url, { headers: fwdHeaders }));
    }

    // Optional Free-Plan SQLite Durable Object hop across CF internal backbone to Europe!
    const doHintRaw = (url.searchParams.get("do") ?? "").toLowerCase();
    if (doHintRaw && env.RELAY_DO) {
      const hint = ALLOWED_HINTS.has(doHintRaw) ? doHintRaw : "weur";
      const shard = url.searchParams.get("shard") ?? "0";
      const jur = (url.searchParams.get("jur") ?? "").toLowerCase();
      const stub = getRelayStub(env, `poe-relay-${hint}-v1-${shard}`, jur, hint);
      const fwdHeaders = new Headers(request.headers);
      if (colo) fwdHeaders.set("x-edge-colo", colo);
      return stub.fetch(new Request(request.url, { headers: fwdHeaders }));
    }

    return bridgeTcpWebSocket({
      host,
      port,
      colo,
      modeLabel: "edge",
      waitUntilFn: (p) => ctx.waitUntil(p),
    });
  },
};
