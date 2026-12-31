use std::collections::HashMap;
use std::future::poll_fn;
use std::net::{IpAddr, SocketAddr, UdpSocket as StdUdpSocket};
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::{Duration, Instant};

use anyhow::{anyhow, Context, Result};
use bytes::Buf;
use http::Request;
use quinn::congestion::BbrConfig;
use quinn::crypto::rustls::QuicClientConfig;
use quinn::{ClientConfig, Connection, Endpoint, EndpointConfig, TokioRuntime, TransportConfig};
use rustls::client::Resumption;
use rustls::RootCertStore;
use serde::{Deserialize, Serialize};
use socket2::{Domain, Protocol, Socket, Type};
use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::net::{UnixListener, UnixStream};
use tokio::task::JoinSet;

const DSCP_EF_TOS: u32 = 0xB8;
const MAX_REQ_LINE: usize = 16 * 1024;
const USER_AGENT: &str = "poe-h3-quic/3.4";

#[derive(Clone)]
struct SharedState {
    token: Arc<String>,
    tls_config: Arc<rustls::ClientConfig>,
    transport_config: Arc<TransportConfig>,
}

#[derive(Debug, Deserialize)]
#[serde(tag = "cmd")]
enum DaemonCmd {
    #[serde(rename = "health")]
    Health {
        host: String,
        #[serde(default = "default_port")]
        port: u16,
        ips: Vec<String>,
        #[serde(default = "default_health_path")]
        path: String,
        #[serde(default = "default_health_timeout")]
        timeout_ms: u64,
        #[serde(default = "default_true")]
        dscp: bool,
    },
    #[serde(rename = "stream")]
    Stream {
        host: String,
        #[serde(default = "default_port")]
        port: u16,
        ip: String,
        path: String,
        #[serde(default = "default_stream_timeout")]
        timeout_ms: u64,
        #[serde(default = "default_race")]
        race: usize,
        #[serde(default = "default_true")]
        dscp: bool,
    },
}

#[derive(Debug, Serialize)]
struct HealthResp {
    ok: bool,
    results: HashMap<String, Option<f64>>,
}

#[derive(Debug, Serialize)]
struct StreamOkResp {
    ok: bool,
    status: u16,
    colo: String,
    quic_ms: f64,
    sport: u16,
}

#[derive(Debug, Serialize)]
struct StreamErrResp {
    ok: bool,
    status: Option<u16>,
    error: String,
}

fn default_port() -> u16 {
    443
}
fn default_health_path() -> String {
    "/health".to_string()
}
fn default_health_timeout() -> u64 {
    2500
}
fn default_stream_timeout() -> u64 {
    4000
}
fn default_race() -> usize {
    2
}
fn default_true() -> bool {
    true
}

fn build_shared_state(token: String) -> Result<SharedState> {
    let mut roots = RootCertStore::empty();
    roots.extend(webpki_roots::TLS_SERVER_ROOTS.iter().cloned());

    let provider = Arc::new(rustls::crypto::ring::default_provider());
    let mut tls_config = rustls::ClientConfig::builder_with_provider(provider)
        .with_safe_default_protocol_versions()
        .context("failed to configure TLS protocol versions")?
        .with_root_certificates(roots)
        .with_no_client_auth();
    tls_config.alpn_protocols = vec![b"h3".to_vec()];
    tls_config.resumption = Resumption::in_memory_sessions(128);
    // Keep 0-RTT disabled by default so Cloudflare never rejects authenticated GETs on early data.
    tls_config.enable_early_data = false;

    let mut transport = TransportConfig::default();
    transport.congestion_controller_factory(Arc::new(BbrConfig::default()));
    transport.initial_rtt(Duration::from_millis(32));
    transport.keep_alive_interval(Some(Duration::from_secs(10)));
    transport.max_idle_timeout(Some(
        Duration::from_secs(30)
            .try_into()
            .expect("valid idle timeout"),
    ));
    transport.stream_receive_window(4_194_304u32.into());
    transport.receive_window(8_388_608u32.into());

    Ok(SharedState {
        token: Arc::new(token),
        tls_config: Arc::new(tls_config),
        transport_config: Arc::new(transport),
    })
}

fn make_client_config(state: &SharedState) -> Result<ClientConfig> {
    let quic_tls = QuicClientConfig::try_from(state.tls_config.clone())
        .map_err(|e| anyhow!("invalid QUIC TLS config: {e}"))?;
    let mut cfg = ClientConfig::new(Arc::new(quic_tls));
    cfg.transport_config(state.transport_config.clone());
    Ok(cfg)
}

fn bind_udp_socket(dscp: bool) -> Result<(StdUdpSocket, u16)> {
    let sock = Socket::new(Domain::IPV4, Type::DGRAM, Some(Protocol::UDP))
        .context("create UDP socket")?;
    if dscp {
        let _ = sock.set_tos(DSCP_EF_TOS);
    }
    let _ = sock.set_recv_buffer_size(2 * 1024 * 1024);
    let _ = sock.set_send_buffer_size(512 * 1024);
    sock.set_nonblocking(true).context("set UDP nonblocking")?;
    let bind_addr: SocketAddr = "0.0.0.0:0".parse().expect("valid bind addr");
    sock.bind(&bind_addr.into()).context("bind UDP socket")?;
    let std_udp: StdUdpSocket = sock.into();
    let local_port = std_udp.local_addr().map(|a| a.port()).unwrap_or(0);
    Ok((std_udp, local_port))
}

async fn connect_quic_raced(
    ip: IpAddr,
    port: u16,
    sni: &str,
    race: usize,
    dscp: bool,
    timeout: Duration,
    state: &SharedState,
) -> Result<(Endpoint, Connection, u16, f64)> {
    let race = race.clamp(1, 4);
    let addr = SocketAddr::new(ip, port);
    let client_cfg = make_client_config(state)?;
    let t0 = Instant::now();
    let mut set: JoinSet<Result<(Endpoint, Connection, u16)>> = JoinSet::new();

    for _ in 0..race {
        let cfg = client_cfg.clone();
        let sni_owned = sni.to_string();
        set.spawn(async move {
            let (std_udp, sport) = bind_udp_socket(dscp)?;
            let endpoint = Endpoint::new(
                EndpointConfig::default(),
                None,
                std_udp,
                Arc::new(TokioRuntime),
            )
            .context("create quinn endpoint")?;
            let connecting = endpoint
                .connect_with(cfg, addr, &sni_owned)
                .map_err(|e| anyhow!("connect_with failed: {e}"))?;
            let conn = connecting
                .await
                .map_err(|e| anyhow!("QUIC handshake failed: {e}"))?;
            Ok((endpoint, conn, sport))
        });
    }

    let deadline = tokio::time::Instant::now() + timeout;
    let mut last_err = anyhow!("no QUIC attempts completed");

    while !set.is_empty() {
        let wait = tokio::time::timeout_at(deadline, set.join_next()).await;
        match wait {
            Ok(Some(Ok(Ok((ep, conn, sport))))) => {
                set.abort_all();
                let ms = t0.elapsed().as_secs_f64() * 1000.0;
                return Ok((ep, conn, sport, ms));
            }
            Ok(Some(Ok(Err(e)))) => {
                last_err = e;
            }
            Ok(Some(Err(join_err))) => {
                last_err = anyhow!("join error: {join_err}");
            }
            Ok(None) => break,
            Err(_) => {
                set.abort_all();
                return Err(anyhow!("QUIC connect timeout after {}ms", timeout.as_millis()));
            }
        }
    }

    Err(last_err)
}

struct ConnGuard {
    conn: Option<quinn::Connection>,
    driver: Option<tokio::task::JoinHandle<()>>,
    reason: &'static [u8],
}

impl Drop for ConnGuard {
    fn drop(&mut self) {
        if let Some(c) = self.conn.take() {
            c.close(0u32.into(), self.reason);
        }
        if let Some(d) = self.driver.take() {
            d.abort();
        }
    }
}

async fn probe_one_health(
    state: Arc<SharedState>,
    host: String,
    port: u16,
    ip_str: String,
    path: String,
    timeout: Duration,
    dscp: bool,
) -> (String, Option<f64>) {
    let ip: IpAddr = match ip_str.parse() {
        Ok(v) => v,
        Err(_) => return (ip_str, None),
    };
    let t0 = Instant::now();
    let res: Result<f64> = tokio::time::timeout(timeout, async {
        let (_ep, conn, _sport, _quic_ms) =
            connect_quic_raced(ip, port, &host, 1, dscp, timeout, &state).await?;
        let mut guard = ConnGuard {
            conn: Some(conn.clone()),
            driver: None,
            reason: b"health_done",
        };
        let (mut driver, mut send_request) =
            h3::client::new(h3_quinn::Connection::new(conn))
                .await
                .map_err(|e| anyhow!("h3 init: {e}"))?;
        let driver_task = tokio::spawn(async move {
            let _ = poll_fn(|cx| driver.poll_close(cx)).await;
        });
        guard.driver = Some(driver_task);

        let uri = format!("https://{host}{path}");
        let req = Request::builder()
            .method("GET")
            .uri(uri)
            .header("host", &host)
            .header("user-agent", USER_AGENT)
            .body(())
            .context("build health request")?;

        let mut stream = send_request
            .send_request(req)
            .await
            .map_err(|e| anyhow!("h3 send: {e}"))?;
        stream.finish().await.map_err(|e| anyhow!("h3 finish: {e}"))?;
        let resp = stream
            .recv_response()
            .await
            .map_err(|e| anyhow!("h3 recv_response: {e}"))?;
        let status = resp.status().as_u16();
        let mut got_body = false;
        while let Some(mut chunk) = stream
            .recv_data()
            .await
            .map_err(|e| anyhow!("h3 recv_data: {e}"))?
        {
            if chunk.has_remaining() {
                got_body = true;
                chunk.advance(chunk.remaining());
            }
        }
        drop(guard);
        if status == 200 && got_body {
            Ok(t0.elapsed().as_secs_f64() * 1000.0)
        } else {
            Err(anyhow!("health status={status} body={got_body}"))
        }
    })
    .await
    .map_err(|_| anyhow!("health timeout"))
    .and_then(|r| r);

    match res {
        Ok(ms) => (ip_str, Some((ms * 10.0).round() / 10.0)),
        Err(_) => (ip_str, None),
    }
}

async fn run_health(
    state: Arc<SharedState>,
    host: String,
    port: u16,
    ips: Vec<String>,
    path: String,
    timeout_ms: u64,
    dscp: bool,
) -> HashMap<String, Option<f64>> {
    let timeout = Duration::from_millis(timeout_ms.clamp(300, 10_000));
    let mut set = JoinSet::new();
    for ip_str in ips {
        let st = state.clone();
        let h = host.clone();
        let p = path.clone();
        set.spawn(async move { probe_one_health(st, h, port, ip_str, p, timeout, dscp).await });
    }
    let mut results = HashMap::new();
    while let Some(joined) = set.join_next().await {
        if let Ok((ip_str, ms)) = joined {
            results.insert(ip_str, ms);
        }
    }
    results
}

async fn write_json_line<T: Serialize>(uw: &mut tokio::net::unix::OwnedWriteHalf, val: &T) -> Result<()> {
    let mut line = serde_json::to_vec(val)?;
    line.push(b'\n');
    uw.write_all(&line).await?;
    uw.flush().await?;
    Ok(())
}

async fn handle_daemon_client(stream: UnixStream, state: Arc<SharedState>) {
    let (ur, mut uw) = stream.into_split();
    let mut reader = BufReader::new(ur);
    let mut line = String::new();
    let read_res = tokio::time::timeout(Duration::from_secs(3), reader.read_line(&mut line)).await;
    match read_res {
        Ok(Ok(n)) if n > 0 && n <= MAX_REQ_LINE => {}
        _ => return,
    }
    let cmd: DaemonCmd = match serde_json::from_str(line.trim()) {
        Ok(c) => c,
        Err(e) => {
            let _ = write_json_line(
                &mut uw,
                &StreamErrResp {
                    ok: false,
                    status: None,
                    error: format!("bad json: {e}"),
                },
            )
            .await;
            return;
        }
    };

    match cmd {
        DaemonCmd::Health {
            host,
            port,
            ips,
            path,
            timeout_ms,
            dscp,
        } => {
            let results = run_health(state, host, port, ips, path, timeout_ms, dscp).await;
            let _ = write_json_line(&mut uw, &HealthResp { ok: true, results }).await;
        }
        DaemonCmd::Stream {
            host,
            port,
            ip,
            path,
            timeout_ms,
            race,
            dscp,
        } => {
            let timeout = Duration::from_millis(timeout_ms.clamp(500, 15_000));
            let parsed_ip: IpAddr = match ip.parse() {
                Ok(v) => v,
                Err(e) => {
                    let _ = write_json_line(
                        &mut uw,
                        &StreamErrResp {
                            ok: false,
                            status: None,
                            error: format!("bad ip {ip}: {e}"),
                        },
                    )
                    .await;
                    return;
                }
            };

            let deadline = tokio::time::Instant::now() + timeout;
            let rem_ms = || deadline.saturating_duration_since(tokio::time::Instant::now());
            let connect_res = tokio::time::timeout_at(
                deadline,
                connect_quic_raced(parsed_ip, port, &host, race, dscp, rem_ms(), &state),
            )
            .await;
            let (ep, conn, sport, quic_ms) = match connect_res {
                Ok(Ok(v)) => v,
                Ok(Err(e)) => {
                    let _ = write_json_line(
                        &mut uw,
                        &StreamErrResp {
                            ok: false,
                            status: None,
                            error: e.to_string(),
                        },
                    )
                    .await;
                    return;
                }
                Err(_) => {
                    let _ = write_json_line(
                        &mut uw,
                        &StreamErrResp {
                            ok: false,
                            status: None,
                            error: "h3 connect timeout".to_string(),
                        },
                    )
                    .await;
                    return;
                }
            };
            let mut guard = ConnGuard {
                conn: Some(conn.clone()),
                driver: None,
                reason: b"done",
            };

            let h3_init = tokio::time::timeout_at(
                deadline,
                h3::client::new(h3_quinn::Connection::new(conn)),
            )
            .await;
            let (mut driver, mut send_request) = match h3_init {
                Ok(Ok(pair)) => pair,
                Ok(Err(e)) => {
                    guard.reason = b"h3_init_err";
                    drop(guard);
                    drop(ep);
                    let _ = write_json_line(
                        &mut uw,
                        &StreamErrResp {
                            ok: false,
                            status: None,
                            error: format!("h3 init failed: {e}"),
                        },
                    )
                    .await;
                    return;
                }
                Err(_) => {
                    guard.reason = b"h3_init_timeout";
                    drop(guard);
                    drop(ep);
                    let _ = write_json_line(
                        &mut uw,
                        &StreamErrResp {
                            ok: false,
                            status: None,
                            error: "h3 init timeout".to_string(),
                        },
                    )
                    .await;
                    return;
                }
            };

            let driver_task = tokio::spawn(async move {
                let _ = poll_fn(|cx| driver.poll_close(cx)).await;
            });
            guard.driver = Some(driver_task);

            let uri = format!("https://{host}{path}");
            let auth_val = format!("Bearer {}", state.token.as_str());
            let req = match Request::builder()
                .method("GET")
                .uri(uri)
                .header("host", &host)
                .header("authorization", auth_val)
                .header("user-agent", USER_AGENT)
                .body(())
            {
                Ok(r) => r,
                Err(e) => {
                    guard.reason = b"req_err";
                    drop(guard);
                    drop(ep);
                    let _ = write_json_line(
                        &mut uw,
                        &StreamErrResp {
                            ok: false,
                            status: None,
                            error: format!("request build failed: {e}"),
                        },
                    )
                    .await;
                    return;
                }
            };

            let mut req_stream = match tokio::time::timeout_at(deadline, async {
                let mut s = send_request
                    .send_request(req)
                    .await
                    .map_err(|e| anyhow!("send_request: {e}"))?;
                s.finish().await.map_err(|e| anyhow!("finish: {e}"))?;
                Ok::<_, anyhow::Error>(s)
            })
            .await
            {
                Ok(Ok(s)) => s,
                Ok(Err(e)) => {
                    guard.reason = b"send_err";
                    drop(guard);
                    drop(ep);
                    let _ = write_json_line(
                        &mut uw,
                        &StreamErrResp {
                            ok: false,
                            status: None,
                            error: e.to_string(),
                        },
                    )
                    .await;
                    return;
                }
                Err(_) => {
                    guard.reason = b"send_timeout";
                    drop(guard);
                    drop(ep);
                    let _ = write_json_line(
                        &mut uw,
                        &StreamErrResp {
                            ok: false,
                            status: None,
                            error: "h3 request send timeout".to_string(),
                        },
                    )
                    .await;
                    return;
                }
            };

            let resp = match tokio::time::timeout_at(deadline, req_stream.recv_response()).await {
                Ok(Ok(r)) => r,
                Ok(Err(e)) => {
                    guard.reason = b"resp_err";
                    drop(guard);
                    drop(ep);
                    let _ = write_json_line(
                        &mut uw,
                        &StreamErrResp {
                            ok: false,
                            status: None,
                            error: format!("recv_response: {e}"),
                        },
                    )
                    .await;
                    return;
                }
                Err(_) => {
                    guard.reason = b"resp_timeout";
                    drop(guard);
                    drop(ep);
                    let _ = write_json_line(
                        &mut uw,
                        &StreamErrResp {
                            ok: false,
                            status: None,
                            error: format!("h3 response timeout after {}ms", timeout.as_millis()),
                        },
                    )
                    .await;
                    return;
                }
            };

            let status = resp.status().as_u16();
            if status != 200 {
                let _ = write_json_line(
                    &mut uw,
                    &StreamErrResp {
                        ok: false,
                        status: Some(status),
                        error: format!("HTTP {status}"),
                    },
                )
                .await;
                guard.reason = b"non200";
                drop(guard);
                drop(ep);
                return;
            }

            let colo = resp
                .headers()
                .get("x-worker-colo")
                .and_then(|v| v.to_str().ok())
                .unwrap_or("")
                .to_string();

            if write_json_line(
                &mut uw,
                &StreamOkResp {
                    ok: true,
                    status,
                    colo,
                    quic_ms: (quic_ms * 10.0).round() / 10.0,
                    sport,
                },
            )
            .await
            .is_err()
            {
                guard.reason = b"client_gone";
                drop(guard);
                drop(ep);
                return;
            }

            // Reclaim underlying reader to detect client disconnect / cancel immediately.
            let mut ur = reader.into_inner();
            let mut dummy = [0u8; 64];

            loop {
                tokio::select! {
                    data = req_stream.recv_data() => {
                        match data {
                            Ok(Some(mut buf)) => {
                                let mut write_ok = true;
                                while buf.has_remaining() {
                                    let chunk = buf.chunk();
                                    if uw.write_all(chunk).await.is_err() {
                                        write_ok = false;
                                        break;
                                    }
                                    let len = chunk.len();
                                    buf.advance(len);
                                }
                                if !write_ok || uw.flush().await.is_err() {
                                    break;
                                }
                            }
                            Ok(None) | Err(_) => break,
                        }
                    }
                    _ = async {
                        loop {
                            match ur.read(&mut dummy).await {
                                Ok(0) | Err(_) => break,
                                Ok(_) => {}
                            }
                        }
                    } => {
                        // Do NOT call req_stream.stop_sending() here: h3-quinn 0.0.10 moves
                        // self.stream into read_chunk_fut during select! and unwraps None.
                        // ConnGuard drop closes the dedicated QUIC connection cleanly.
                        break;
                    }
                }
            }

            drop(guard);
            drop(ep);
        }
    }
}

async fn run_daemon(sock_path: PathBuf, token_file: PathBuf) -> Result<()> {
    let token = std::fs::read_to_string(&token_file)
        .with_context(|| format!("failed to read token file {}", token_file.display()))?
        .trim()
        .to_string();
    if token.is_empty() {
        return Err(anyhow!("token file {} is empty", token_file.display()));
    }

    let state = Arc::new(build_shared_state(token)?);

    if let Some(parent) = sock_path.parent() {
        if !parent.as_os_str().is_empty() {
            let _ = std::fs::create_dir_all(parent);
        }
    }
    if Path::new(&sock_path).exists() {
        let _ = std::fs::remove_file(&sock_path);
    }

    let listener = UnixListener::bind(&sock_path)
        .with_context(|| format!("failed to bind unix socket {}", sock_path.display()))?;
    let _ = std::fs::set_permissions(&sock_path, std::fs::Permissions::from_mode(0o600));

    let mut sigterm = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
        .context("install SIGTERM handler")?;

    loop {
        tokio::select! {
            acc = listener.accept() => {
                match acc {
                    Ok((stream, _)) => {
                        let st = state.clone();
                        tokio::spawn(handle_daemon_client(stream, st));
                    }
                    Err(e) => {
                        eprintln!("accept error: {e}");
                    }
                }
            }
            _ = tokio::signal::ctrl_c() => break,
            _ = sigterm.recv() => break,
        }
    }

    let _ = std::fs::remove_file(&sock_path);
    Ok(())
}

fn take_opt(args: &[String], i: &mut usize, name: &str) -> Result<String> {
    if *i + 1 >= args.len() {
        return Err(anyhow!("missing value for {name}"));
    }
    *i += 1;
    Ok(args[*i].clone())
}

#[tokio::main]
async fn main() -> Result<()> {
    let args: Vec<String> = std::env::args().collect();
    if args.len() < 2 {
        return Err(anyhow!(
            "usage:\n  poe-h3-quic daemon --socket PATH --token-file PATH\n  poe-h3-quic health --host HOST [--port 443] --ips IP1,IP2 [--path /health] [--timeout-ms 2500] [--no-dscp]"
        ));
    }

    match args[1].as_str() {
        "daemon" => {
            let mut sock_path: Option<PathBuf> = None;
            let mut token_file: Option<PathBuf> = None;
            let mut i = 2;
            while i < args.len() {
                match args[i].as_str() {
                    "--socket" => sock_path = Some(PathBuf::from(take_opt(&args, &mut i, "--socket")?)),
                    "--token-file" => {
                        token_file = Some(PathBuf::from(take_opt(&args, &mut i, "--token-file")?))
                    }
                    other => return Err(anyhow!("unknown daemon flag: {other}")),
                }
                i += 1;
            }
            let sp = sock_path.ok_or_else(|| anyhow!("missing --socket"))?;
            let tf = token_file.ok_or_else(|| anyhow!("missing --token-file"))?;
            run_daemon(sp, tf).await
        }
        "health" => {
            let mut host: Option<String> = None;
            let mut port: u16 = 443;
            let mut ips: Vec<String> = Vec::new();
            let mut path = "/health".to_string();
            let mut timeout_ms: u64 = 2500;
            let mut dscp = true;
            let mut i = 2;
            while i < args.len() {
                match args[i].as_str() {
                    "--host" => host = Some(take_opt(&args, &mut i, "--host")?),
                    "--port" => port = take_opt(&args, &mut i, "--port")?.parse()?,
                    "--ips" => {
                        let raw = take_opt(&args, &mut i, "--ips")?;
                        ips = raw
                            .split(',')
                            .map(|s| s.trim().to_string())
                            .filter(|s| !s.is_empty())
                            .collect();
                    }
                    "--path" => path = take_opt(&args, &mut i, "--path")?,
                    "--timeout-ms" => timeout_ms = take_opt(&args, &mut i, "--timeout-ms")?.parse()?,
                    "--no-dscp" => dscp = false,
                    other => return Err(anyhow!("unknown health flag: {other}")),
                }
                i += 1;
            }
            let h = host.ok_or_else(|| anyhow!("missing --host"))?;
            if ips.is_empty() {
                return Err(anyhow!("missing --ips"));
            }
            let state = Arc::new(build_shared_state(String::new())?);
            let results = run_health(state, h, port, ips, path, timeout_ms, dscp).await;
            println!("{}", serde_json::to_string(&HealthResp { ok: true, results })?);
            Ok(())
        }
        other => Err(anyhow!("unknown subcommand: {other}")),
    }
}
