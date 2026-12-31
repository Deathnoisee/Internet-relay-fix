# Gaming Relay

**\$0 / no-card** peak-hour routing relay + native Wayland GTK4/libadwaita desktop app for **Path of Exile 2** (TCP) and **Deadlock** (UDP) on Algérie Télécom FTTH (`AS36947`), built for Hyprland + Noctalia.

## How It Works
- **Path of Exile 2 (TCP):** `nftables` transparently redirects game TCP (`6112`, `21360`, `12995`) into `lib/poe-ws-bridge.py` (`ULTRA v3.4`), which sends redundant WebSocket uplinks (`2× dual`) and receives game state over **4× native Rust HTTP/3 QUIC** (`UDP:443`) streams from a pinned EU Cloudflare Durable Object — dodging congested ISP international peering while staying on fast ~3–12 ms local `ALG`/`ORN` edges.
- **Deadlock (UDP):** Probes 8 Valve EU POPs (`2×15 = 30` pings/POP). When a Western EU POP is strictly clean, it uses **free Valve SDR pinning** (0% CF quota, 0% TURN). When every POP degrades at peak (`19:00–23:45 Africa/Algiers`), it fails over to **ExpressTURN Free** (`1,000 GB/mo`, AMS↔PAR auto-failover), optionally tunneled over the same Cloudflare multipath/H3 bridge.
- **Noctalia Wayland GUI (`app/main.py`):** Bento cockpit with a **Game Ambient (Wallpaper) | Noctalia Glass** theme toggle (auto-extracts a color palette and pre-blurred ambient backdrop from any default or custom game wallpaper), dynamic **Play Direct / Enable Relay / Enable Pin** primary emphasis, Cairo `min–med–p95` EU Latency Spread chart with outlier clamping (switches to a live breathing RTT curve while active), shared daily CF quota gauge with per-game split (`PoE 2` / `Deadlock`), monthly ExpressTURN GB estimator, pop-out console (`Ctrl+L`), locked `540×340` compact floating HUD, and system tray.

## Setup (Bring Your Own Free Accounts)
1. **Build the native Rust HTTP/3 downlink daemon (recommended):**
   ```bash
   cd h3-quic && cargo build --release
   cp target/release/poe-h3-quic ../lib/poe-h3-quic
   ```
2. **Deploy your Cloudflare Worker (Free plan, no card):**
   ```bash
   cd worker
   npx wrangler login
   npx wrangler secret put AUTH_TOKEN   # paste openssl rand -hex 32
   npx wrangler deploy
   ```
3. **Create your local gitignored config files (`chmod 0600`):**
   - `worker.env` (copy from `worker.env.example`) → set `WORKER_URL=wss://...`
   - `.token` → paste the exact `AUTH_TOKEN` secret
   - `turn.env` (copy from `turn.env.example`) → ExpressTURN Free credentials for Deadlock fallback
4. **Optional — pin fastest EU Durable Object hubs:**
   ```bash
   python3 worker/farm-eu-hubs.py --out lib/eu_hubs.json
   ```
5. **Optional — enable 1-click GUI toggles without a sudo prompt:**
   ```bash
   sudo ./polkit/install-polkit.sh
   ```
   *(Templates the invoking username and repository path into `/usr/share/polkit-1/actions/com.adlane.gamingrelay.policy` and `/etc/polkit-1/rules.d/49-gaming-relay.rules`.)*

## Usage
- **Desktop app & tray:** `./app/main.py` (or `--background` for tray-only; autostart syncs to both `~/.config/autostart/gaming-relay.desktop` and `~/.config/hypr/config/autostart.lua`).
- **Read-only route probes (no sudo, 0 CF quota):**
  - `python3 check-ping.py poe2`
  - `python3 check-ping.py deadlock`
  - Pass `--ignore-time` to apply `19:00–23:45 Africa/Algiers` peak caps anytime.
- **CLI launchers:**
  - `sudo ./run-poe-ultra.sh --apply --mp4-h3` (PoE 2 hybrid multipath + H3-QUIC)
  - `sudo ./play.sh deadlock --site "ams par fra mad" --turn` (Deadlock pin/TURN auto-failover)
  - `sudo ./run-poe-ultra.sh --down` / `sudo ./play.sh --down` (manual cleanup)

## Using on Windows
The core Cloudflare Worker and relay protocol work on Windows, but the local packet interception and GUI are Linux-specific (`nftables`, `SO_ORIGINAL_DST`, `/dev/net/tun`, `fcntl`, Unix sockets, GTK4/Wayland/`pkexec`).

1. **Works out of the box on Windows:**
   - Deploying the Cloudflare Worker (`worker/worker.js` via `npx wrangler deploy`).
   - Farming/pinning EU Durable Object hubs (`python worker/farm-eu-hubs.py --out lib/eu_hubs.json`).
   - **Deadlock free Valve SDR pinning (0% CF quota):** block degraded POP CIDRs from `lib/valve-relays.json` with Windows Defender Firewall (`New-NetFirewallRule -Direction Outbound -Action Block -Protocol UDP ...`), then remove the rules when done.
2. **Path of Exile 2 (TCP):**
   - **Option A — Native Windows port:** guard POSIX-only `import fcntl` (skip `flock`) and Linux-only socket options in `lib/poe-ws-bridge.py`, add a local SOCKS5/CONNECT listener (instead of `--transparent`), and route `PathOfExileSteam.exe` TCP ports `6112, 21360, 12995` to `127.0.0.1:16112` via **Proxifier** or **sing-box (Wintun)**. Run pure TCP-WS multipath (`--multipath --mp-legs 4 --uplink dual`) without `--h3-down`, or switch `h3-quic` IPC from Unix sockets to `127.0.0.1` loopback TCP.
   - **Option B — WSL2:** run the existing Linux bridge untouched inside **WSL2** (mirrored networking) and forward Windows game TCP into it with Proxifier.
3. **Deadlock TURN fallback (UDP):**
   - The STUN/TURN client and AMS↔PAR failover logic in `lib/udp-game-bridge.py` are pure Python stdlib; replace the Linux `/dev/net/tun` `Tun` class with **Wintun** (`wintun.dll`) or **WinDivert** (`pydivert`) to capture Valve UDP packets, and guard `fcntl` in `TurnQuotaMeter`.
4. **GUI:**
   - `app/main.py` targets Linux Wayland/Hyprland/Noctalia; on Windows, run via PowerShell/CLI or build a lightweight Windows tray wrapper.

## Layout
- `app/` — GTK4/libadwaita GUI (`main.py`), backend controller (`backend.py`), DBusMenu tray (`tray.py`), assets/icons
- `lib/` — `poe-ws-bridge.py`, `udp-game-bridge.py`, `valve-relays.py`, `poe_cf_ws.nft`, `turn-ping.py`, `eu_hubs.example.json`
- `h3-quic/` — Rust HTTP/3 QUIC downlink client source
- `worker/` — Cloudflare Worker + Durable Object relay (`worker.js`, `wrangler.toml`, `farm-eu-hubs.py`)
- `polkit/` — templated scoped 1-click privilege policy & installer

## Security Note
Never commit `.token`, `turn.env`, `worker.env`, `lib/eu_hubs.json`, or `logs/`. All of them are excluded in `.gitignore`. Keep your `workers.dev` URL private — even rejected requests count toward Cloudflare's 100k/day free quota.
