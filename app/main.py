#!/usr/bin/env python3
"""Native Wayland GTK4/libadwaita Gaming Relay control app for Hyprland + Noctalia (v4)."""

from __future__ import annotations

import colorsys
import math
import re
import signal
import sys
import time
from pathlib import Path

import cairo
try:
    from PIL import Image, ImageEnhance, ImageFilter
except ImportError:
    Image = None  # type: ignore[assignment]
    ImageEnhance = None  # type: ignore[assignment]
    ImageFilter = None  # type: ignore[assignment]
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Adw, Gdk, GdkPixbuf, Gio, GLib, GLibUnix, Gtk

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from backend import (
    APP_ID,
    ALT_WALLPAPERS,
    GAME_ICONS,
    GAME_LOGOS,
    LOG_DIR,
    POLKIT_INSTALL,
    POLKIT_RULE,
    HyprlandFloatWatcher,
    RelayController,
    force_reset_fibre,
    is_polkit_installed,
    launch_steam_game,
    load_config,
    read_quota_details,
    read_quota_pct,
    read_turn_quota,
    resolve_wallpaper,
    run_probe_both,
    save_config,
    sync_autostart,
)
from tray import TrayService

GAMES = ("poe2", "deadlock")
COMPACT_W = 540
COMPACT_H = 340
COLUMN_MAX = 1440
COLUMN_TIGHT = 1120
HERO_H = 260
SHORT_SERVER_CODES = {
    "Milan": "MIL",
    "Paris": "PAR",
    "Frankfurt": "FRA",
    "Amsterdam": "AMS",
    "Madrid": "MAD",
    "Warsaw": "WAW",
    "D-Frankfurt": "DFRA",
    "D-London": "DLHR",
    "London": "LHR",
    "GCP": "GCP",
}
GAME_META = {
    "poe2": {
        "name": "Path of Exile 2",
        "short": "PoE 2",
        "sub": "TCP · 4× H3-QUIC",
        "matrix_title": "EU SERVER MATRIX",
        "hero_logo": (170, 96),
        "compact_logo": (74, 34),
        "placeholders": ["Milan i3D", "Paris i3D", "Frankfurt IBM", "GCP EU"],
    },
    "deadlock": {
        "name": "Deadlock",
        "short": "Deadlock",
        "sub": "UDP · SDR / TURN",
        "matrix_title": "VALVE EU POPS",
        "hero_logo": (248, 56),
        "compact_logo": (128, 28),
        "placeholders": ["Paris", "Frankfurt", "Amsterdam", "Madrid", "Warsaw", "D-Frankfurt", "D-London", "London"],
    },
}

NOCTALIA_CSS_PATH = Path.home() / ".config" / "gtk-4.0" / "noctalia.css"
TRAY_ICON_DIR = APP_DIR / "icons"
_LOGO_CACHE: dict[tuple[str, int, int], Gdk.Texture] = {}

APP_CSS = """
scrolledwindow.gr-scroll,
scrolledwindow.gr-scroll > viewport,
stack.gr-root-stack {
  background-color: transparent;
}

.gr-topbar {
  background-image: linear-gradient(180deg, alpha(@window_fg_color, 0.06) 0%, alpha(@window_fg_color, 0.0) 100%);
  border-bottom: 1px solid alpha(@accent_color, 0.20);
  box-shadow: 0 8px 24px rgba(0, 0, 0, 0.34), inset 0 1px 0 alpha(@window_fg_color, 0.08);
}

.gr-icon-rail {
  background-image: linear-gradient(180deg, alpha(@window_fg_color, 0.11) 0%, alpha(@accent_color, 0.05) 45%, alpha(@window_fg_color, 0.03) 100%);
  border-right: 1px solid alpha(@accent_color, 0.24);
  box-shadow: inset 1px 0 0 alpha(@window_fg_color, 0.10), inset -1px 0 0 alpha(@accent_color, 0.12);
}

.gr-brand-wrap {
  min-width: 32px;
  min-height: 32px;
  border-radius: 8px;
  background-color: alpha(@accent_color, 0.10);
  border: 1px solid alpha(@accent_color, 0.28);
  padding: 0;
  transition: background-color 160ms ease, border-color 160ms ease, box-shadow 160ms ease;
}

.gr-brand-wrap.active {
  background-color: alpha(@accent_color, 0.20);
  border-color: alpha(@accent_color, 0.62);
  box-shadow: 0 0 14px alpha(@accent_color, 0.28);
}

.gr-game-pill {
  background-color: transparent;
  border: 1px solid transparent;
  border-radius: 8px;
  padding: 6px 12px;
  transition: background-color 140ms ease, border-color 140ms ease, box-shadow 140ms ease;
}

.gr-game-pill:hover {
  background-color: alpha(@window_fg_color, 0.06);
}

.gr-game-pill.selected {
  background-color: alpha(@accent_color, 0.13);
  border-color: alpha(@accent_color, 0.44);
  box-shadow: 0 4px 14px rgba(0, 0, 0, 0.32), 0 0 14px alpha(@accent_color, 0.14), inset 0 1px 0 alpha(@accent_color, 0.28);
}

.gr-pill-name {
  font-size: 13px;
  font-weight: 700;
  color: @window_fg_color;
}

.gr-pill-sub {
  font-family: "JetBrainsMono Nerd Font", monospace;
  font-feature-settings: "tnum" 1;
  font-size: 11px;
  color: alpha(@window_fg_color, 0.58);
}

.gr-quota-pill {
  min-height: 32px;
  background-color: alpha(@window_fg_color, 0.055);
  border: 1px solid alpha(@accent_color, 0.24);
  border-radius: 8px;
  padding: 0 11px;
  box-shadow: 0 3px 10px rgba(0, 0, 0, 0.26), inset 0 1px 0 alpha(@accent_color, 0.14);
  transition: border-color 160ms ease, box-shadow 160ms ease;
}

.gr-quota-pill.high {
  border-color: alpha(@error_bg_color, 0.44);
  box-shadow: 0 3px 10px rgba(0, 0, 0, 0.28), 0 0 12px alpha(@error_bg_color, 0.14), inset 0 1px 0 alpha(@error_bg_color, 0.24);
}

.gr-quota-pill-lbl {
  font-family: "JetBrainsMono Nerd Font", monospace;
  font-feature-settings: "tnum" 1;
  font-size: 11px;
  font-weight: 650;
  color: alpha(@window_fg_color, 0.80);
}

.gr-rail-btn {
  background-color: transparent;
  border: 1px solid transparent;
  border-radius: 8px;
  padding: 3px;
  transition: background-color 140ms ease, border-color 140ms ease;
}

.gr-rail-btn:hover {
  background-color: alpha(@window_fg_color, 0.08);
}

.gr-rail-btn.selected {
  background-color: alpha(@accent_color, 0.14);
  border-color: alpha(@accent_color, 0.56);
}

.gr-game-icon {
  border-radius: 5px;
  border: 1px solid alpha(@window_fg_color, 0.14);
}

.gr-dot {
  min-width: 8px;
  min-height: 8px;
  border-radius: 99px;
  background-color: alpha(@window_fg_color, 0.22);
}

.gr-dot.on {
  background-color: @accent_color;
  box-shadow: 0 0 8px alpha(@accent_color, 0.72);
}

.gr-dot.busy {
  background-color: alpha(@accent_color, 0.72);
  box-shadow: 0 0 6px alpha(@accent_color, 0.50);
}

.gr-dot.err {
  background-color: @error_bg_color;
}

.gr-rail-dot {
  min-width: 9px;
  min-height: 9px;
  border-radius: 99px;
  border: 1.5px solid transparent;
  background-color: transparent;
}

.gr-rail-dot.on {
  border-color: @window_bg_color;
  background-color: @accent_color;
  box-shadow: 0 0 7px alpha(@accent_color, 0.90);
}

.gr-rail-dot.busy {
  border-color: @window_bg_color;
  background-color: alpha(@accent_color, 0.75);
}

.gr-rail-dot.err {
  border-color: @window_bg_color;
  background-color: @error_bg_color;
}

.gr-hero-frame,
.gr-card,
.gr-compact-deck {
  border-radius: 12px;
  border-top: 1px solid alpha(@accent_color, 0.36);
  border-left: 1px solid alpha(@accent_color, 0.14);
  border-right: 1px solid alpha(@accent_color, 0.14);
  border-bottom: 1px solid alpha(@window_fg_color, 0.06);
  box-shadow: 0 12px 28px rgba(0, 0, 0, 0.44), 0 0 16px alpha(@accent_color, 0.06), inset 0 1px 0 alpha(@accent_color, 0.24);
  transition: border-color 160ms ease, box-shadow 160ms ease;
}

.gr-card,
.gr-compact-deck {
  background-image: linear-gradient(180deg, alpha(@window_fg_color, 0.045) 0%, alpha(@window_fg_color, 0.0) 38%, alpha(#000000, 0.16) 100%);
}

.gr-hero-frame:hover,
.gr-card:hover {
  border-top-color: alpha(@accent_color, 0.52);
  border-left-color: alpha(@accent_color, 0.24);
  border-right-color: alpha(@accent_color, 0.24);
  box-shadow: 0 12px 28px rgba(0, 0, 0, 0.46), 0 0 20px alpha(@accent_color, 0.12), inset 0 1px 0 alpha(@accent_color, 0.32);
}

.gr-hero-frame.active,
.gr-perf-card.active,
.gr-route-card.active {
  border-top-color: alpha(@accent_color, 0.68);
  border-left-color: alpha(@accent_color, 0.28);
  border-right-color: alpha(@accent_color, 0.28);
  box-shadow: 0 12px 28px rgba(0, 0, 0, 0.46), 0 0 24px alpha(@accent_color, 0.18), inset 0 1px 0 alpha(@accent_color, 0.38);
}

.gr-quota-card.high {
  border-top-color: alpha(@error_bg_color, 0.58);
  border-left-color: alpha(@error_bg_color, 0.24);
  border-right-color: alpha(@error_bg_color, 0.24);
  box-shadow: 0 12px 28px rgba(0, 0, 0, 0.46), 0 0 18px alpha(@error_bg_color, 0.14), inset 0 1px 0 alpha(@error_bg_color, 0.28);
}

.gr-hero-dock {
  border-radius: 8px;
  padding: 10px 14px;
  background-color: alpha(@window_bg_color, 0.80);
  border-top: 1px solid alpha(@accent_color, 0.26);
  border-left: 1px solid alpha(@window_fg_color, 0.10);
  border-right: 1px solid alpha(@window_fg_color, 0.10);
  border-bottom: 1px solid alpha(@window_fg_color, 0.06);
  box-shadow: 0 8px 22px rgba(0, 0, 0, 0.45), inset 0 1px 0 alpha(@window_fg_color, 0.08);
}

.gr-launch-btn {
  min-height: 40px;
  padding: 0 14px;
  border-radius: 8px;
  font-size: 13px;
  font-weight: 650;
  background-color: alpha(@window_bg_color, 0.82);
  background-image: linear-gradient(180deg, alpha(@window_fg_color, 0.08), alpha(@window_fg_color, 0.02));
  border: 1px solid alpha(@window_fg_color, 0.16);
  color: alpha(@window_fg_color, 0.92);
  transition: background-color 140ms ease, border-color 140ms ease, color 140ms ease;
}

.gr-launch-btn:hover {
  background-color: alpha(@window_bg_color, 0.86);
  background-image: linear-gradient(180deg, alpha(@accent_color, 0.22), alpha(@accent_color, 0.12));
  border-color: alpha(@accent_color, 0.46);
  color: @accent_color;
}

.gr-launch-btn.primary {
  background-color: alpha(@window_bg_color, 0.84);
  background-image: linear-gradient(180deg, alpha(@accent_color, 0.28), alpha(@accent_color, 0.16));
  border-color: alpha(@accent_color, 0.62);
  color: @accent_color;
  box-shadow: 0 10px 24px rgba(0, 0, 0, 0.46), 0 0 20px alpha(@accent_color, 0.18), inset 0 1px 0 alpha(@accent_color, 0.34);
}

.gr-launch-btn.primary:hover {
  background-color: alpha(@window_bg_color, 0.88);
  background-image: linear-gradient(180deg, alpha(@accent_color, 0.38), alpha(@accent_color, 0.24));
  border-color: alpha(@accent_color, 0.78);
  color: @window_fg_color;
}

.gr-hop-pill {
  padding: 6px 10px;
  border-radius: 6px;
  background-color: alpha(@window_bg_color, 0.44);
  border: 1px solid alpha(@window_fg_color, 0.10);
  transition: border-color 150ms ease, background-color 150ms ease;
}

.gr-hop-pill.live {
  border-color: alpha(@accent_color, 0.36);
  background-color: alpha(@accent_color, 0.08);
}

.gr-hop-lbl {
  font-family: "JetBrainsMono Nerd Font", monospace;
  font-feature-settings: "tnum" 1;
  font-size: 13px;
  font-weight: 700;
  color: alpha(@window_fg_color, 0.92);
}

.gr-hop-arr {
  font-family: "JetBrainsMono Nerd Font", monospace;
  font-size: 11px;
  color: alpha(@accent_color, 0.62);
}

.gr-quota-req {
  font-family: "JetBrainsMono Nerd Font", monospace;
  font-feature-settings: "tnum" 1;
  font-size: 13px;
  font-weight: 700;
  color: alpha(@window_fg_color, 0.92);
}

.gr-hero-wrap {
  border-radius: 11px;
  background-color: alpha(@card_bg_color, 0.50);
}

.gr-hero-scrim-bottom {
  background: linear-gradient(
    to bottom,
    alpha(@window_bg_color, 0.06) 0%,
    alpha(@window_bg_color, 0.30) 44%,
    alpha(@window_bg_color, 0.84) 100%
  );
  border-radius: 11px;
}

.gr-hero-scrim-left {
  background: linear-gradient(
    to right,
    alpha(@window_bg_color, 0.78) 0%,
    alpha(@window_bg_color, 0.32) 48%,
    alpha(@window_bg_color, 0.04) 100%
  );
  border-radius: 11px;
}

.gr-compact-scrim {
  background: linear-gradient(
    to bottom,
    alpha(@window_bg_color, 0.56) 0%,
    alpha(@window_bg_color, 0.42) 34%,
    alpha(@window_bg_color, 0.86) 100%
  );
}

.gr-summary {
  font-size: 13px;
  font-weight: 500;
  color: alpha(@window_fg_color, 0.86);
}

.gr-badge {
  font-size: 11px;
  font-weight: 800;
  letter-spacing: 0.08em;
  padding: 4px 10px;
  border-radius: 5px;
  background-color: alpha(@window_bg_color, 0.84);
  border: 1px solid alpha(@window_fg_color, 0.15);
  box-shadow: 0 4px 12px rgba(0, 0, 0, 0.40);
  color: alpha(@window_fg_color, 0.92);
}

.gr-badge.compact {
  font-size: 11px;
  padding: 3px 8px;
}

.gr-badge.accent {
  background-color: alpha(@window_bg_color, 0.84);
  background-image: linear-gradient(180deg, alpha(@accent_color, 0.26), alpha(@accent_color, 0.14));
  border-color: alpha(@accent_color, 0.58);
  color: @accent_color;
  box-shadow: 0 4px 12px rgba(0, 0, 0, 0.40), 0 0 12px alpha(@accent_color, 0.20);
}

.gr-badge.warn {
  background-color: alpha(@window_bg_color, 0.84);
  background-image: linear-gradient(180deg, alpha(@accent_color, 0.22), alpha(@accent_color, 0.12));
  border-color: alpha(@accent_color, 0.50);
  color: @accent_color;
  box-shadow: 0 4px 12px rgba(0, 0, 0, 0.40), 0 0 12px alpha(@accent_color, 0.18);
}

.gr-badge.err {
  background-color: alpha(@window_bg_color, 0.84);
  background-image: linear-gradient(180deg, alpha(@error_bg_color, 0.26), alpha(@error_bg_color, 0.14));
  border-color: alpha(@error_bg_color, 0.46);
  color: @error_bg_color;
}

.gr-uptime-pill {
  font-family: "JetBrainsMono Nerd Font", monospace;
  font-feature-settings: "tnum" 1;
  font-size: 11px;
  font-weight: 700;
  padding: 4px 10px;
  border-radius: 5px;
  background-color: alpha(@window_bg_color, 0.62);
  border: 1px solid alpha(@accent_color, 0.36);
  box-shadow: 0 4px 12px rgba(0, 0, 0, 0.40);
  color: @accent_color;
}

.gr-icon-btn {
  min-width: 32px;
  min-height: 32px;
  padding: 0;
  border-radius: 8px;
  background-color: alpha(@window_fg_color, 0.06);
  border: 1px solid alpha(@window_fg_color, 0.11);
  color: alpha(@window_fg_color, 0.86);
  transition: background-color 140ms ease, border-color 140ms ease;
}

.gr-icon-btn.compact {
  min-width: 28px;
  min-height: 28px;
  border-radius: 8px;
  background-color: alpha(@window_bg_color, 0.82);
}

.gr-icon-btn:hover {
  background-color: alpha(@window_fg_color, 0.14);
  border-color: alpha(@window_fg_color, 0.24);
}

.gr-icon-btn.close:hover {
  background-color: alpha(@error_bg_color, 0.28);
  border-color: alpha(@error_bg_color, 0.54);
  color: @window_fg_color;
}

.gr-action-btn {
  background-color: alpha(@window_fg_color, 0.07);
  border: 1px solid alpha(@window_fg_color, 0.12);
  border-radius: 8px;
  padding: 7px 13px;
  font-size: 13px;
  font-weight: 650;
  color: @window_fg_color;
  transition: background-color 140ms ease, border-color 140ms ease;
}

.gr-action-btn.topbar {
  min-height: 32px;
  padding: 0 12px;
  border-radius: 8px;
}

.gr-action-btn:hover {
  background-color: alpha(@window_fg_color, 0.13);
  border-color: alpha(@accent_color, 0.36);
}

.gr-action-btn.accent {
  background-color: alpha(@accent_color, 0.11);
  border-color: alpha(@accent_color, 0.34);
  color: @accent_color;
}

.gr-action-btn.accent:hover {
  background-color: alpha(@accent_color, 0.18);
  border-color: alpha(@accent_color, 0.54);
}

.gr-toggle-btn {
  border-radius: 8px;
  font-size: 13px;
  font-weight: 700;
  letter-spacing: 0.02em;
  padding: 12px 24px;
  background-color: alpha(@window_bg_color, 0.86);
  background-image: linear-gradient(180deg, alpha(@window_fg_color, 0.08), alpha(@window_fg_color, 0.02));
  color: @window_fg_color;
  border: 1px solid alpha(@accent_color, 0.44);
  box-shadow: 0 10px 24px rgba(0, 0, 0, 0.46), 0 0 16px alpha(@accent_color, 0.12), inset 0 1px 0 alpha(@accent_color, 0.24);
  transition: background-color 150ms ease, border-color 150ms ease, box-shadow 150ms ease;
}

.gr-toggle-btn.suggested {
  background-color: alpha(@window_bg_color, 0.84);
  background-image: linear-gradient(180deg, alpha(@accent_color, 0.28), alpha(@accent_color, 0.16));
  border-color: alpha(@accent_color, 0.62);
  color: @accent_color;
  box-shadow: 0 10px 24px rgba(0, 0, 0, 0.48), 0 0 20px alpha(@accent_color, 0.20), inset 0 1px 0 alpha(@accent_color, 0.34);
}

.gr-toggle-btn:hover,
.gr-toggle-btn.suggested:hover {
  background-color: alpha(@window_bg_color, 0.88);
  background-image: linear-gradient(180deg, alpha(@accent_color, 0.36), alpha(@accent_color, 0.22));
  border-color: alpha(@accent_color, 0.78);
  color: @window_fg_color;
  box-shadow: 0 10px 24px rgba(0, 0, 0, 0.48), 0 0 20px alpha(@accent_color, 0.24), inset 0 1px 0 alpha(@accent_color, 0.38);
}

.gr-toggle-btn.active {
  background-color: alpha(@window_bg_color, 0.86);
  background-image: linear-gradient(180deg, alpha(@error_bg_color, 0.32), alpha(@error_bg_color, 0.20));
  color: @error_bg_color;
  border-color: alpha(@error_bg_color, 0.62);
  box-shadow: 0 10px 24px rgba(0, 0, 0, 0.46), 0 0 18px alpha(@error_bg_color, 0.22), inset 0 1px 0 alpha(@error_bg_color, 0.34);
}

.gr-toggle-btn.active:hover {
  background-color: @error_bg_color;
  background-image: none;
  color: @error_fg_color;
  border-color: @error_bg_color;
  box-shadow: 0 10px 24px rgba(0, 0, 0, 0.48), 0 0 22px alpha(@error_bg_color, 0.38), inset 0 1px 0 alpha(#ffffff, 0.30);
}

.gr-toggle-btn.busy {
  background-color: alpha(@window_bg_color, 0.84);
  background-image: linear-gradient(180deg, alpha(@accent_color, 0.16), alpha(@accent_color, 0.08));
  color: alpha(@window_fg_color, 0.78);
  border-color: alpha(@accent_color, 0.36);
  box-shadow: 0 10px 24px rgba(0, 0, 0, 0.42), inset 0 1px 0 alpha(@accent_color, 0.18);
}

.gr-toggle-btn.compact {
  border-radius: 8px;
  font-size: 13px;
  padding: 11px 18px;
}

.gr-kpi-cell {
  padding: 16px 20px;
}

.gr-kpi-div {
  min-width: 1px;
  background-color: alpha(@window_fg_color, 0.09);
  margin-top: 14px;
  margin-bottom: 14px;
}

.gr-compact-deck {
  background-color: alpha(@window_bg_color, 0.84);
}

.gr-deck-div {
  min-height: 1px;
  background-color: alpha(@window_fg_color, 0.09);
}

.gr-label {
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.09em;
  color: alpha(@window_fg_color, 0.62);
}

.gr-label.compact {
  font-size: 11px;
}

.gr-kpi-num,
.gr-compact-num {
  font-family: "JetBrainsMono Nerd Font", monospace;
  font-feature-settings: "tnum" 1;
  font-size: 30px;
  font-weight: 700;
  letter-spacing: -0.02em;
  color: @window_fg_color;
}

.gr-kpi-num.accent,
.gr-compact-num.accent {
  color: @accent_color;
}

.gr-kpi-num.err,
.gr-compact-num.err {
  color: @error_bg_color;
}

.gr-kpi-unit {
  font-family: "JetBrainsMono Nerd Font", monospace;
  font-size: 13px;
  font-weight: 600;
  color: alpha(@window_fg_color, 0.58);
  margin-bottom: 4px;
}

.gr-arrow {
  font-family: "JetBrainsMono Nerd Font", monospace;
  font-size: 13px;
  color: alpha(@window_fg_color, 0.40);
}

.gr-delta-pill {
  font-family: "JetBrainsMono Nerd Font", monospace;
  font-feature-settings: "tnum" 1;
  font-size: 11px;
  font-weight: 700;
  padding: 3px 8px;
  border-radius: 5px;
  background-color: alpha(@window_fg_color, 0.08);
  color: alpha(@window_fg_color, 0.85);
}

.gr-delta-pill.accent {
  background-color: alpha(@accent_color, 0.17);
  color: @accent_color;
}

.gr-delta-pill.warn {
  background-color: alpha(@accent_color, 0.16);
  color: @accent_color;
}

.gr-sub {
  font-family: "JetBrainsMono Nerd Font", monospace;
  font-feature-settings: "tnum" 1;
  font-size: 11px;
  color: alpha(@window_fg_color, 0.68);
}

.gr-sub.compact {
  font-size: 11px;
}

.gr-sub.err {
  color: @error_bg_color;
}

.gr-chip {
  font-family: "JetBrainsMono Nerd Font", monospace;
  font-feature-settings: "tnum" 1;
  font-size: 11px;
  font-weight: 600;
  padding: 2px 7px;
  border-radius: 5px;
  background-color: alpha(@window_fg_color, 0.07);
  color: alpha(@window_fg_color, 0.80);
}

.gr-chip.ok {
  color: @accent_color;
}

.gr-chip.bad {
  color: @error_bg_color;
}

.gr-matrix-cell {
  padding: 12px 14px;
  border-radius: 8px;
  background-color: alpha(@window_bg_color, 0.36);
  border: 1px solid alpha(@window_fg_color, 0.08);
  transition: background-color 140ms ease, border-color 140ms ease;
}

.gr-matrix-cell:hover {
  background-color: alpha(@window_fg_color, 0.05);
}

.gr-matrix-cell.ok {
  border-color: alpha(@accent_color, 0.30);
}

.gr-matrix-cell.bad {
  border-color: alpha(@error_bg_color, 0.30);
}

.gr-matrix-bar trough {
  min-width: 0;
  min-height: 3px;
  border-radius: 99px;
  background-color: alpha(@window_fg_color, 0.09);
}

.gr-matrix-bar progress {
  min-width: 0;
  min-height: 3px;
  border-radius: 99px;
  background-color: alpha(@window_fg_color, 0.35);
}

.gr-matrix-bar.ok progress {
  background-color: @accent_color;
  box-shadow: 0 0 6px alpha(@accent_color, 0.50);
}

.gr-matrix-bar.bad progress {
  background-color: @error_bg_color;
  box-shadow: 0 0 6px alpha(@error_bg_color, 0.50);
}

.gr-matrix-name {
  font-size: 13px;
  font-weight: 600;
  color: alpha(@window_fg_color, 0.90);
}

.gr-matrix-ms {
  font-family: "JetBrainsMono Nerd Font", monospace;
  font-feature-settings: "tnum" 1;
  font-size: 13px;
  font-weight: 700;
  color: alpha(@window_fg_color, 0.90);
}

.gr-matrix-ms.ok {
  color: @accent_color;
}

.gr-matrix-ms.bad {
  color: @error_bg_color;
}

.gr-matrix-meta {
  font-family: "JetBrainsMono Nerd Font", monospace;
  font-feature-settings: "tnum" 1;
  font-size: 11px;
  font-weight: 600;
  color: alpha(@window_fg_color, 0.56);
}

.gr-matrix-meta.ok {
  color: alpha(@accent_color, 0.82);
}

.gr-matrix-meta.bad {
  color: @error_bg_color;
}

.gr-mode-pill {
  background-color: alpha(@window_bg_color, 0.82);
  border: 1px solid alpha(@window_fg_color, 0.14);
  border-radius: 8px;
  padding: 3px;
  box-shadow: 0 4px 12px rgba(0, 0, 0, 0.40);
}

.gr-mode-btn {
  border-radius: 5px;
  font-size: 11px;
  font-weight: 650;
  padding: 4px 10px;
  background: transparent;
  color: alpha(@window_fg_color, 0.66);
  border: none;
}

.gr-mode-btn.compact {
  font-size: 11px;
  padding: 2px 6px;
}

.gr-mode-btn:hover {
  color: @window_fg_color;
}

.gr-mode-btn.selected {
  background-color: alpha(@accent_color, 0.22);
  color: @accent_color;
}

.gr-quota-bar trough {
  min-width: 0;
  min-height: 7px;
  border-radius: 99px;
  background-color: alpha(@window_fg_color, 0.11);
}

.gr-quota-bar progress {
  min-width: 0;
  min-height: 7px;
  border-radius: 99px;
  background-color: @accent_color;
  box-shadow: 0 0 8px alpha(@accent_color, 0.55);
}

.gr-quota-bar.mini trough,
.gr-quota-bar.mini progress {
  min-width: 0;
  min-height: 4px;
}

.gr-quota-bar.high progress {
  background-color: @error_bg_color;
  box-shadow: 0 0 8px alpha(@error_bg_color, 0.55);
}

.gr-q-sep {
  background-color: alpha(@window_fg_color, 0.09);
  min-height: 1px;
}

.gr-console-hdr-btn {
  background: transparent;
  border: none;
  border-radius: 5px;
  padding: 4px 6px;
  box-shadow: none;
  transition: background-color 140ms ease;
}

.gr-console-hdr-btn:hover {
  background-color: alpha(@window_fg_color, 0.06);
}

.gr-console-count {
  font-family: "JetBrainsMono Nerd Font", monospace;
  font-feature-settings: "tnum" 1;
  font-size: 11px;
  font-weight: 650;
  padding: 2px 8px;
  border-radius: 5px;
  background-color: alpha(@window_fg_color, 0.06);
  border: 1px solid alpha(@window_fg_color, 0.10);
  color: alpha(@window_fg_color, 0.66);
}

.gr-console-count.live {
  background-color: alpha(@accent_color, 0.14);
  border-color: alpha(@accent_color, 0.42);
  color: @accent_color;
}

.gr-log-scroll {
  border-radius: 8px;
  border: 1px solid alpha(@accent_color, 0.18);
  background-color: alpha(@window_bg_color, 0.72);
  box-shadow: inset 0 2px 8px rgba(0, 0, 0, 0.38);
}

.gr-log-scroll scrollbar slider {
  background-color: alpha(@accent_color, 0.28);
  border-radius: 99px;
}

.gr-log-scroll scrollbar slider:hover {
  background-color: alpha(@accent_color, 0.50);
}

.gr-log-view {
  background-color: transparent;
  color: alpha(@window_fg_color, 0.88);
  font-family: "JetBrainsMono Nerd Font", monospace;
  font-size: 13px;
}

.gr-log-view.popup {
  font-size: 13px;
}

.gr-log-scroll.popup {
  background-color: alpha(@window_bg_color, 0.34);
}

.gr-console-dialog {
  background-color: transparent;
  border-radius: 12px;
}

.gr-console-dialog-hdr {
  border-bottom: 1px solid alpha(@accent_color, 0.20);
  background-color: alpha(@sidebar_bg_color, 0.36);
}

dialog.gr-popup-dlg floating-sheet > dimming {
  background-color: rgba(0, 0, 0, 0.34);
}

.gr-follow-btn.active {
  background-color: alpha(@accent_color, 0.18);
  border-color: alpha(@accent_color, 0.44);
  color: @accent_color;
}
"""


def _hex_to_rgb(h: str, fallback: tuple[float, float, float]) -> tuple[float, float, float]:
    s = h.strip().lstrip("#")
    if len(s) == 6:
        try:
            return (int(s[0:2], 16) / 255.0, int(s[2:4], 16) / 255.0, int(s[4:6], 16) / 255.0)
        except ValueError:
            pass
    return fallback


def _rgb_to_hex(rgb: tuple[float, float, float]) -> str:
    return f"#{int(rgb[0]*255):02x}{int(rgb[1]*255):02x}{int(rgb[2]*255):02x}"


def load_noctalia_palette() -> dict[str, tuple[float, float, float]]:
    pal = {
        "accent": (0.816, 0.894, 0.404),
        "err": (0.992, 0.275, 0.388),
        "warn": (0.400, 0.800, 0.463),
        "fg": (0.953, 0.953, 0.949),
        "bg": (0.0, 0.0, 0.0),
    }
    if not NOCTALIA_CSS_PATH.is_file():
        return pal
    try:
        text = NOCTALIA_CSS_PATH.read_text(encoding="utf-8", errors="replace")
        mapping = {
            "accent_color": "accent",
            "error_bg_color": "err",
            "warning_color": "warn",
            "window_fg_color": "fg",
            "window_bg_color": "bg",
        }
        for name, key in mapping.items():
            m = re.search(rf"@define-color\s+{name}\s+(#[0-9a-fA-F]{{6}})\s*;", text)
            if m:
                pal[key] = _hex_to_rgb(m.group(1), pal[key])
    except OSError:
        pass
    return pal


def _short_compact_route(game: str, st) -> str:
    """Return a concise route chip label that never overflows the 540×340 compact HUD."""
    raw = (getattr(st, "route", "") or "").strip()
    low = raw.lower()
    colo = (getattr(st, "edge_colo", "") or "").strip()
    if "turn" in low:
        base = "TURN UDP" if "direct" in low else "TURN"
        return f"{base} · {colo}" if colo else base
    if "pin" in low:
        return "Valve Pin"
    m = re.search(r"\(([A-Za-z0-9]{2,5})\)", raw)
    if m:
        base = m.group(1).upper()
        return f"{base} · {colo}" if colo else base
    return (raw.split("(")[0].strip() or ("H3-QUIC" if game == "poe2" else "TURN"))[:11]


def _rounded_rect(cr: cairo.Context, x: float, y: float, w: float, h: float, r: float) -> None:
    r = max(0.0, min(r, w / 2.0, h / 2.0))
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


def _trim_transparent_pixbuf(pb: GdkPixbuf.Pixbuf) -> GdkPixbuf.Pixbuf:
    """Crop excess transparent padding so square logos like PoE 2 render boldly."""
    if not pb.get_has_alpha() or pb.get_n_channels() != 4:
        return pb
    w, h = pb.get_width(), pb.get_height()
    rs = pb.get_rowstride()
    data = pb.get_pixels()
    min_x, min_y, max_x, max_y = w, h, -1, -1
    for y in range(h):
        row_off = y * rs
        for x in range(w):
            if data[row_off + x * 4 + 3] > 12:
                if x < min_x:
                    min_x = x
                if x > max_x:
                    max_x = x
                if y < min_y:
                    min_y = y
                if y > max_y:
                    max_y = y
    if max_x < min_x or max_y < min_y:
        return pb
    nw, nh = max_x - min_x + 1, max_y - min_y + 1
    if nw == w and nh == h:
        return pb
    return pb.new_subpixbuf(min_x, min_y, nw, nh)


def _scaled_logo_texture(game: str, max_w: int, max_h: int) -> Gdk.Texture | None:
    key = (game, max_w, max_h)
    if key in _LOGO_CACHE:
        return _LOGO_CACHE[key]
    p = GAME_LOGOS.get(game)
    if not p or not p.is_file():
        return None
    try:
        raw_pb = GdkPixbuf.Pixbuf.new_from_file(str(p))
        trimmed = _trim_transparent_pixbuf(raw_pb)
        tw, th = trimmed.get_width(), trimmed.get_height()
        scale = min(max_w / max(1, tw), max_h / max(1, th))
        sw, sh = max(1, int(round(tw * scale))), max(1, int(round(th * scale)))
        pb = trimmed.scale_simple(sw, sh, GdkPixbuf.InterpType.HYPER)
        ok, buf = pb.save_to_bufferv("png", [], [])
        if ok:
            tex = Gdk.Texture.new_from_bytes(GLib.Bytes.new(buf))
            _LOGO_CACHE[key] = tex
            return tex
        return None
    except GLib.Error:
        return None


def _make_logo_picture(game: str, dims: tuple[int, int], valign: Gtk.Align = Gtk.Align.CENTER) -> tuple[Adw.Clamp, Gtk.Picture]:
    pic = Gtk.Picture()
    pic.set_can_shrink(False)
    pic.set_hexpand(False)
    pic.set_vexpand(False)
    pic.set_halign(Gtk.Align.START)
    pic.set_valign(valign)
    clamp = Adw.Clamp(orientation=Gtk.Orientation.HORIZONTAL)
    clamp.set_halign(Gtk.Align.START)
    clamp.set_valign(valign)
    clamp.set_hexpand(False)
    clamp.set_vexpand(False)
    tex = _scaled_logo_texture(game, dims[0], dims[1])
    if tex is not None:
        pic.set_paintable(tex)
        clamp.set_maximum_size(tex.get_width())
        clamp.set_tightening_threshold(tex.get_width())
    clamp.set_child(pic)
    return clamp, pic


def _make_game_icon(game: str, size: int) -> Gtk.Widget:
    wrap = Gtk.Box()
    wrap.add_css_class("gr-game-icon")
    wrap.set_overflow(Gtk.Overflow.HIDDEN)
    wrap.set_size_request(size, size)
    wrap.set_halign(Gtk.Align.CENTER)
    wrap.set_valign(Gtk.Align.CENTER)
    pic = Gtk.Picture()
    pic.set_can_shrink(True)
    pic.set_content_fit(Gtk.ContentFit.COVER)
    pic.set_size_request(size, size)
    p = GAME_ICONS.get(game)
    if p and p.is_file():
        pic.set_file(Gio.File.new_for_path(str(p)))
    wrap.append(pic)
    return wrap


def _fmt_ms(val: float | None, approx: bool = False) -> str:
    if val is None:
        return "—"
    return f"{'~' if approx else ''}{val:.0f} ms"


def _fmt_uptime(started_ts: float) -> str:
    if started_ts <= 0:
        return "0s"
    sec = max(0, int(time.monotonic() - started_ts))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m:02d}m"
    if m:
        return f"{m}m {s:02d}s"
    return f"{s}s"


def _fmt_age(ts: float) -> str:
    if ts <= 0:
        return ""
    age = max(0.0, time.monotonic() - ts)
    if age < 45:
        return "just now"
    if age < 3600:
        return f"{int(age // 60)}m ago"
    return f"{int(age // 3600)}h ago"


def _badge_style(decision: str) -> tuple[str, str]:
    d = decision.upper()
    if d == "DIRECT":
        return "DIRECT OK", "accent"
    if d == "PIN":
        return "PIN ROUTE", "accent"
    if d in ("RELAY", "TURN"):
        return f"SUGGEST {d}", "warn"
    return "UNPROBED", ""


class LatencyGraph(Gtk.DrawingArea):
    """Crisp Cairo latency timeline / razor-slim comparison tracks with breathing live pulse."""

    def __init__(self, palette_fn) -> None:
        super().__init__()
        self._palette_fn = palette_fn
        self.set_content_height(96)
        self.set_hexpand(True)
        self.samples: list[float] = []
        self.fibre_med: float | None = None
        self.fibre_p95: float | None = None
        self.expected_ms: float | None = None
        self.decision: str = "UNKNOWN"
        self.active: bool = False
        self.targets: list[dict] = []
        self.game: str = "poe2"
        self.pulse_phase: float = 0.0
        self.set_draw_func(self._on_draw)

    def update_data(
        self,
        samples: list[float],
        fibre_med: float | None,
        fibre_p95: float | None,
        expected_ms: float | None,
        decision: str,
        active: bool,
        targets: list[dict] | None = None,
        game: str = "poe2",
    ) -> None:
        self.samples = list(samples)
        self.fibre_med = fibre_med
        self.fibre_p95 = fibre_p95
        self.expected_ms = expected_ms
        self.decision = decision
        self.active = active
        self.targets = list(targets or [])
        self.game = game
        self.queue_draw()

    def _on_draw(self, _area, cr: cairo.Context, w: int, h: int) -> None:
        if w < 40 or h < 30:
            return
        pal = self._palette_fn()
        acc, err, fg = pal["accent"], pal["err"], pal["fg"]
        cr.select_font_face("JetBrainsMono Nerd Font", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)

        if self.active and len(self.samples) >= 2:
            self._draw_live_curve(cr, w, h, acc, err, fg)
        elif self.targets:
            self._draw_range_chart(cr, w, h, acc, err, fg)
        else:
            cy = h * 0.56
            cr.set_source_rgba(*fg, 0.12)
            cr.set_line_width(1.0)
            cr.move_to(6, cy)
            cr.line_to(w - 6, cy)
            cr.stroke()
            cr.set_source_rgba(*fg, 0.48)
            cr.set_font_size(13.0)
            msg = "Waiting for live EU samples…" if self.active else "Run Check to map EU latency spread"
            ext = cr.text_extents(msg)
            cr.move_to((w - ext.width) / 2.0, cy - 10)
            cr.show_text(msg)

    def _draw_live_curve(self, cr: cairo.Context, w: int, h: int, acc, err, fg) -> None:
        pad_l, pad_r, pad_t, pad_b = 40.0, 12.0, 12.0, 12.0
        gw, gh = w - pad_l - pad_r, h - pad_t - pad_b
        vals = self.samples
        vmax = max(max(vals) * 1.25, 80.0)
        if self.fibre_med is not None and self.fibre_med <= vmax * 1.55:
            vmax = max(vmax, self.fibre_med * 1.15)

        def y_of(v: float) -> float:
            return pad_t + gh * (1.0 - max(0.0, min(1.0, v / max(1.0, vmax))))

        cr.set_font_size(11.0)
        for frac in (0.0, 0.5, 1.0):
            gv = vmax * frac
            gy = y_of(gv)
            cr.set_source_rgba(*fg, 0.08)
            cr.set_line_width(1.0)
            cr.move_to(pad_l, gy)
            cr.line_to(pad_l + gw, gy)
            cr.stroke()
            cr.set_source_rgba(*fg, 0.46)
            cr.move_to(2, gy + 3.5)
            cr.show_text(f"{gv:.0f}")

        if self.fibre_med is not None and self.fibre_med > max(vals) * 1.1:
            fy = y_of(min(self.fibre_med, vmax))
            cr.save()
            cr.set_dash([3.5, 4.0])
            cr.set_source_rgba(*err, 0.65)
            cr.set_line_width(1.1)
            cr.move_to(pad_l, fy)
            cr.line_to(w - pad_r, fy)
            cr.stroke()
            cr.restore()
            lbl = f"Fibre {self.fibre_med:.0f} ms"
            ext = cr.text_extents(lbl)
            cr.set_source_rgba(*err, 0.88)
            cr.move_to(w - pad_r - ext.width, max(pad_t + 9, fy - 4))
            cr.show_text(lbl)

        n = len(vals)
        pts = [(pad_l + (i / max(1, n - 1)) * gw, y_of(v)) for i, v in enumerate(vals)]

        def trace() -> None:
            cr.move_to(pts[0][0], pts[0][1])
            for i in range(n - 1):
                x0, y0 = pts[i]
                x1, y1 = pts[i + 1]
                cx = (x0 + x1) / 2.0
                cr.curve_to(cx, y0, cx, y1, x1, y1)

        grad = cairo.LinearGradient(0, pad_t, 0, pad_t + gh)
        grad.add_color_stop_rgba(0.0, *acc, 0.25)
        grad.add_color_stop_rgba(1.0, *acc, 0.0)
        trace()
        cr.line_to(pts[-1][0], pad_t + gh)
        cr.line_to(pts[0][0], pad_t + gh)
        cr.close_path()
        cr.set_source(grad)
        cr.fill()

        trace()
        cr.set_source_rgba(*acc, 0.96)
        cr.set_line_width(2.0)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.stroke()

        # Animated breathing glow on latest sample
        pulse = 0.5 + 0.5 * math.sin(self.pulse_phase)
        lx, ly = pts[-1]
        cr.set_source_rgba(*acc, 0.16 + 0.20 * pulse)
        cr.arc(lx, ly, 6.0 + 3.8 * pulse, 0, math.tau)
        cr.fill()
        cr.set_source_rgba(*acc, 1.0)
        cr.arc(lx, ly, 3.0, 0, math.tau)
        cr.fill()

    def _draw_range_chart(self, cr: cairo.Context, w: int, h: int, acc, err, fg) -> None:
        targets = self.targets
        if not targets:
            return
        pad_l, pad_r, pad_t, pad_b = 36.0, 102.0, 22.0, 24.0
        gw, gh = max(40.0, w - pad_l - pad_r), max(30.0, h - pad_t - pad_b)

        scale_vals: list[float] = [100.0]
        med_vals: list[float] = [100.0]
        for t in targets:
            t_med = max(0.0, float(t.get("med", 0.0)))
            t_p95 = max(t_med, float(t.get("p95", t_med)))
            med_vals.append(t_med)
            scale_vals.extend((t_med, t_p95))
        if self.expected_ms is not None and self.expected_ms > 0:
            med_vals.append(float(self.expected_ms))
            scale_vals.append(float(self.expected_ms))
        med_ceil = max(med_vals)
        visual_cap = max(260.0, math.ceil((med_ceil * 2.5) / 20.0) * 20.0)
        vmax = min(visual_cap, max(20.0, math.ceil((max(scale_vals) * 1.15) / 20.0) * 20.0))

        def y_of(v: float) -> float:
            return pad_t + gh * (1.0 - max(0.0, min(1.0, v / vmax)))

        # Gridlines & Y-axis labels (matching _draw_live_curve grammar)
        cr.set_font_size(11.0)
        for frac in (0.0, 0.5, 1.0):
            gv = vmax * frac
            gy = y_of(gv)
            cr.set_source_rgba(*fg, 0.08)
            cr.set_line_width(1.0)
            cr.move_to(pad_l, gy)
            cr.line_to(pad_l + gw, gy)
            cr.stroke()
            lbl = f"{gv:.0f}"
            cr.set_source_rgba(*fg, 0.46)
            cr.move_to(2.0, gy + 3.5)
            cr.show_text(lbl)

        # Safe-zone gradient + dashed Relay/Pin/Direct baseline
        y_zero = y_of(0.0)
        exp_pill: tuple[float, float, float, float, str] | None = None
        if self.expected_ms is not None and self.expected_ms > 0:
            exp_v = float(self.expected_ms)
            y_exp = y_of(min(exp_v, vmax))
            grad = cairo.LinearGradient(0, y_exp, 0, y_zero)
            grad.add_color_stop_rgba(0.0, *acc, 0.07)
            grad.add_color_stop_rgba(1.0, *acc, 0.0)
            cr.rectangle(pad_l, y_exp, gw, max(0.0, y_zero - y_exp))
            cr.set_source(grad)
            cr.fill()

            cr.save()
            cr.set_dash([4.0, 4.0])
            cr.set_source_rgba(*acc, 0.72)
            cr.set_line_width(1.2)
            cr.move_to(pad_l, y_exp)
            cr.line_to(pad_l + gw + 4.0, y_exp)
            cr.stroke()
            cr.restore()

            if self.decision == "PIN":
                ref_txt = f"Pin {exp_v:.0f} ms"
            elif self.decision == "DIRECT":
                ref_txt = f"Direct {exp_v:.0f} ms"
            else:
                ref_txt = f"Relay ~{exp_v:.0f} ms"
            ext = cr.text_extents(ref_txt)
            pw, ph = ext.width + 10.0, 16.0
            px = pad_l + gw + 6.0
            py = max(pad_t - 10.0, min(y_zero - ph / 2.0, y_exp - ph / 2.0))
            exp_pill = (px, py, pw, ph, ref_txt)

        # Per-target min–med–p95 candlesticks
        n = len(targets)
        slot_w = gw / n
        cap_w = min(14.0, max(8.0, slot_w * 0.22))
        cap_tick = min(12.0, cap_w)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)

        for i, t in enumerate(targets):
            cx = pad_l + (i + 0.5) * slot_w
            t_med = max(0.0, float(t.get("med", 0.0)))
            t_min = min(t_med, max(0.0, float(t.get("min", t_med))))
            t_p95 = max(t_med, float(t.get("p95", t_med)))
            t_loss = float(t.get("loss", 0.0))
            t_ok = bool(t.get("ok"))
            col = acc if t_ok else err

            y_min = y_of(t_min)
            y_med = y_of(t_med)
            clipped_hi = t_p95 > vmax
            y_p95 = pad_t if clipped_hi else y_of(t_p95)

            # 1) Faint floor stem (0 → min)
            if y_zero - y_min > 1.0:
                cr.set_source_rgba(*col, 0.14)
                cr.set_line_width(1.5)
                cr.move_to(cx, y_zero)
                cr.line_to(cx, y_min)
                cr.stroke()

            # 2) med → p95 tail spike whisker
            if t_p95 > t_med + 1.5:
                rib_w = cap_w * 0.55
                _rounded_rect(cr, cx - rib_w / 2.0, y_p95, rib_w, max(1.0, y_med - y_p95), rib_w / 2.0)
                cr.set_source_rgba(*col, 0.16)
                cr.fill()
                cr.set_source_rgba(*col, 0.80)
                cr.set_line_width(1.6)
                cr.move_to(cx, y_med)
                cr.line_to(cx, y_p95)
                cr.stroke()
                cr.set_source_rgba(*col, 0.94)
                cr.set_line_width(1.4)
                if clipped_hi:
                    # Upward chevron cap signaling clipped outlier spike
                    hw = cap_tick / 2.0
                    cr.move_to(cx - hw, y_p95 + 4.5)
                    cr.line_to(cx, y_p95 - 0.5)
                    cr.line_to(cx + hw, y_p95 + 4.5)
                else:
                    cr.move_to(cx - cap_tick / 2.0, y_p95)
                    cr.line_to(cx + cap_tick / 2.0, y_p95)
                cr.stroke()

            # 3) min → med core capsule
            raw_h = y_min - y_med
            if raw_h < 4.0:
                cap_h = 4.0
                cap_y = y_med - 2.0
            else:
                cap_h = raw_h
                cap_y = y_med
            _rounded_rect(cr, cx - cap_w / 2.0, cap_y, cap_w, cap_h, min(cap_w, cap_h) / 2.0)
            cr.set_source_rgba(*col, 0.34)
            cr.fill_preserve()
            cr.set_source_rgba(*col, 0.72)
            cr.set_line_width(1.0)
            cr.stroke()

            # 4) Median dot with halo
            cr.set_source_rgba(*col, 0.22)
            cr.arc(cx, y_med, 6.0, 0, math.tau)
            cr.fill()
            cr.set_source_rgba(*col, 1.0)
            cr.arc(cx, y_med, 3.4, 0, math.tau)
            cr.fill()

            # 5) Top annotation (loss > p95 spike > clean med)
            cr.set_font_size(11.0)
            if t_loss > 0:
                top_txt = f"{t_loss:.0f}%"
                cr.set_source_rgba(*err, 0.96)
            elif clipped_hi:
                top_txt = f"{t_p95:.0f}"
                cr.set_source_rgba(*err, 0.96)
            elif t_p95 >= t_med + 25.0:
                top_txt = f"{t_p95:.0f}"
                cr.set_source_rgba(*fg, 0.56)
            else:
                top_txt = f"{t_med:.0f}"
                cr.set_source_rgba(*fg, 0.72)
            top_ext = cr.text_extents(top_txt)
            top_y = max(pad_t - 6.0, min(y_p95, y_med) - 7.0)
            cr.move_to(cx - top_ext.width / 2.0, top_y)
            cr.show_text(top_txt)

            # 6) Bottom X-axis server label
            if self.game == "deadlock":
                code = str(t.get("code") or t.get("name", ""))
                x_lbl = code.upper()[:5]
            else:
                x_lbl = str(t.get("name", "")).replace(" i3D", "").replace(" IBM", "")
            x_ext = cr.text_extents(x_lbl)
            cr.set_source_rgba(*fg, 0.78 if t_ok else 0.58)
            cr.move_to(cx - x_ext.width / 2.0, h - 6.0)
            cr.show_text(x_lbl)

        # Draw reference pill on top so it remains readable over whiskers
        if exp_pill is not None:
            px, py, pw, ph, ref_txt = exp_pill
            _rounded_rect(cr, px, py, pw, ph, 4.0)
            cr.set_source_rgba(0.05, 0.07, 0.10, 0.78)
            cr.fill_preserve()
            cr.set_source_rgba(*acc, 0.42)
            cr.set_line_width(0.9)
            cr.stroke()
            cr.set_font_size(11.0)
            cr.set_source_rgba(*acc, 0.94)
            cr.move_to(px + 5.0, py + ph - 4.0)
            cr.show_text(ref_txt)


class QuotaGauge(Gtk.DrawingArea):
    """Precision 240° radial arc gauge for Cloudflare free daily quota."""

    def __init__(self, palette_fn) -> None:
        super().__init__()
        self._palette_fn = palette_fn
        self.pct: float | None = None
        self.set_content_width(88)
        self.set_content_height(88)
        self.set_halign(Gtk.Align.CENTER)
        self.set_valign(Gtk.Align.CENTER)
        self.set_draw_func(self._on_draw)

    def update_pct(self, pct: float | None) -> None:
        self.pct = pct
        self.queue_draw()

    def _on_draw(self, _area, cr: cairo.Context, w: int, h: int) -> None:
        if w < 24 or h < 24:
            return
        pal = self._palette_fn()
        acc, err, fg = pal["accent"], pal["err"], pal["fg"]
        cx, cy = w / 2.0, h / 2.0 + 3.0
        radius = min(w, h) * 0.40
        start = 5.0 * math.pi / 6.0  # 150°
        sweep = 4.0 * math.pi / 3.0  # 240°
        end_bg = start + sweep

        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_width(6.5)
        cr.set_source_rgba(*fg, 0.11)
        cr.arc(cx, cy, radius, start, end_bg)
        cr.stroke()

        if self.pct is not None and self.pct > 0.0:
            col = err if self.pct >= 80.0 else acc
            vis_frac = max(0.03, min(1.0, self.pct / 100.0))
            end_fg = start + sweep * vis_frac

            cr.set_line_width(11.0)
            cr.set_source_rgba(*col, 0.18)
            cr.arc(cx, cy, radius, start, end_fg)
            cr.stroke()

            cr.set_line_width(6.0)
            cr.set_source_rgba(*col, 0.96)
            cr.arc(cx, cy, radius, start, end_fg)
            cr.stroke()

            ex = cx + radius * math.cos(end_fg)
            ey = cy + radius * math.sin(end_fg)
            cr.set_source_rgba(*col, 1.0)
            cr.arc(ex, ey, 3.6, 0, math.tau)
            cr.fill()

        txt = f"{self.pct:.1f}%" if self.pct is not None else "—"
        cr.select_font_face("JetBrainsMono Nerd Font", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(13.0)
        ext = cr.text_extents(txt)
        cr.set_source_rgba(*fg, 0.94)
        cr.move_to(cx - ext.width / 2.0 - ext.x_bearing, cy - ext.height / 2.0 - ext.y_bearing)
        cr.show_text(txt)


_THEME_CACHE: dict[tuple[str, int], dict | None] = {}


def _extract_wallpaper_theme(path: Path | None) -> dict | None:
    """Extract a cohesive accent + obsidian surface palette and pre-blurred ambient backdrop from any wallpaper."""
    if path is None or Image is None or not path.is_file():
        return None
    try:
        mtime_ns = path.stat().st_mtime_ns
    except OSError:
        return None
    key = (str(path), mtime_ns)
    if key in _THEME_CACHE:
        return _THEME_CACHE[key]
    try:
        src = Image.open(path).convert("RGB")
        sample = src.resize((64, 36), Image.Resampling.BILINEAR)
        raw_px = sample.tobytes()
        buckets = [[0.0, 0.0, 0.0, 0.0] for _ in range(24)]
        for i in range(0, len(raw_px), 3):
            r, g, b = raw_px[i] / 255.0, raw_px[i + 1] / 255.0, raw_px[i + 2] / 255.0
            h, s, v = colorsys.rgb_to_hsv(r, g, b)
            if v < 0.12 or (v > 0.96 and s < 0.12):
                continue
            w = (s ** 1.45) * (0.35 + 0.65 * v)
            if w < 0.015:
                continue
            bi = int(h * 24) % 24
            ang = h * math.tau
            buckets[bi][0] += w
            buckets[bi][1] += math.cos(ang) * w
            buckets[bi][2] += math.sin(ang) * w
            buckets[bi][3] += s * w
        best = max(buckets, key=lambda b: b[0])
        if best[0] < 0.5:
            h_acc, s_acc = 0.58, 0.48
        else:
            h_acc = (math.atan2(best[2], best[1]) / math.tau) % 1.0
            s_acc = best[3] / best[0]
        # Keep accent visually distinct from semantic error crimson (~340°–15°)
        if h_acc < 0.04 or h_acc > 0.94:
            h_acc = 0.08 if h_acc < 0.5 else 0.90
        s_norm = max(0.42, min(0.74, s_acc * 1.05))
        ar, ag, ab = colorsys.hsv_to_rgb(h_acc, s_norm, 0.88)
        lum = 0.2126 * ar + 0.7152 * ag + 0.0722 * ab
        if lum < 0.42:
            mix = min(0.50, (0.42 - lum) * 1.1)
            ar, ag, ab = ar + (1.0 - ar) * mix, ag + (1.0 - ag) * mix, ab + (1.0 - ab) * mix
        acc_rgb = (ar, ag, ab)
        err_rgb = (0.95, 0.37, 0.44)
        fg_rgb = colorsys.hsv_to_rgb(h_acc, 0.06, 0.94)
        bg_rgb = colorsys.hsv_to_rgb(h_acc, min(0.32, s_norm * 0.42), 0.09)
        sb_rgb = colorsys.hsv_to_rgb(h_acc, min(0.30, s_norm * 0.40), 0.10)
        card_rgb = colorsys.hsv_to_rgb(h_acc, min(0.30, s_norm * 0.38), 0.13)
        dlg_rgb = colorsys.hsv_to_rgb(h_acc, min(0.30, s_norm * 0.38), 0.12)
        acc_fg_rgb = (0.07, 0.08, 0.10)

        acc_hex = _rgb_to_hex(acc_rgb)
        err_hex = _rgb_to_hex(err_rgb)
        fg_hex = _rgb_to_hex(fg_rgb)
        bg_hex = _rgb_to_hex(bg_rgb)
        sb_hex = _rgb_to_hex(sb_rgb)
        card_hex = _rgb_to_hex(card_rgb)
        dlg_hex = _rgb_to_hex(dlg_rgb)
        acc_fg_hex = _rgb_to_hex(acc_fg_rgb)

        css = (
            f"@define-color accent_color {acc_hex};\n"
            f"@define-color accent_bg_color {acc_hex};\n"
            f"@define-color accent_fg_color {acc_fg_hex};\n"
            f"@define-color destructive_bg_color {err_hex};\n"
            f"@define-color destructive_fg_color {acc_fg_hex};\n"
            f"@define-color error_bg_color {err_hex};\n"
            f"@define-color error_fg_color {acc_fg_hex};\n"
            f"@define-color window_bg_color {bg_hex};\n"
            f"@define-color window_fg_color {fg_hex};\n"
            f"@define-color view_bg_color {bg_hex};\n"
            f"@define-color view_fg_color {fg_hex};\n"
            f"@define-color headerbar_bg_color {sb_hex};\n"
            f"@define-color headerbar_fg_color {fg_hex};\n"
            f"@define-color popover_bg_color {card_hex};\n"
            f"@define-color popover_fg_color {fg_hex};\n"
            f"@define-color card_bg_color {card_hex};\n"
            f"@define-color card_fg_color {fg_hex};\n"
            f"@define-color dialog_bg_color {dlg_hex};\n"
            f"@define-color dialog_fg_color {fg_hex};\n"
            f"@define-color overview_bg_color {card_hex};\n"
            f"@define-color overview_fg_color {fg_hex};\n"
            f"@define-color sidebar_bg_color {sb_hex};\n"
            f"@define-color sidebar_fg_color {fg_hex};\n"
            f"@define-color theme_selected_bg_color {acc_hex};\n"
        )

        # Pre-blur a compact ambient surface (aspect-cover scaled onto the full window at 60fps)
        bw, bh = 320, 180
        amb = src.resize((bw, bh), Image.Resampling.BILINEAR)
        amb = ImageEnhance.Color(amb).enhance(1.32)
        amb = amb.filter(ImageFilter.GaussianBlur(radius=18))
        amb = ImageEnhance.Brightness(amb).enhance(0.50)
        rgb_bytes = amb.tobytes()
        buf = bytearray(bw * bh * 4)
        buf[0::4] = rgb_bytes[2::3]
        buf[1::4] = rgb_bytes[1::3]
        buf[2::4] = rgb_bytes[0::3]
        buf[3::4] = b"\xff" * (bw * bh)
        surf = cairo.ImageSurface.create_for_data(buf, cairo.FORMAT_ARGB32, bw, bh, bw * 4)

        result = {
            "palette": {"accent": acc_rgb, "err": err_rgb, "warn": acc_rgb, "fg": fg_rgb},
            "css": css,
            "surface": surf,
            "buf": buf,
            "bg_rgb": bg_rgb,
        }
    except Exception:
        result = None
    _THEME_CACHE[key] = result
    return result


class AmbientBackdrop(Gtk.DrawingArea):
    """Blurred, color-boosted game wallpaper backdrop behind the Full HUD."""

    def __init__(self) -> None:
        super().__init__()
        self.set_content_width(1)
        self.set_content_height(1)
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.enabled: bool = False
        self._surf: cairo.ImageSurface | None = None
        self._buf: bytearray | None = None
        self._bg_rgb: tuple[float, float, float] = (0.07, 0.08, 0.10)
        self._opacity: float = 0.76
        self.set_draw_func(self._on_draw)

    def set_backdrop(
        self,
        enabled: bool,
        surf: cairo.ImageSurface | None,
        buf: bytearray | None,
        bg_rgb: tuple[float, float, float],
        opacity: float,
    ) -> None:
        self.enabled = enabled and surf is not None
        self._surf = surf
        self._buf = buf
        self._bg_rgb = bg_rgb
        self._opacity = max(0.45, min(1.0, float(opacity)))
        self.queue_draw()

    def set_opacity_level(self, opacity: float) -> None:
        self._opacity = max(0.45, min(1.0, float(opacity)))
        if self.enabled:
            self.queue_draw()

    def _on_draw(self, _area, cr: cairo.Context, w: int, h: int) -> None:
        if not self.enabled or self._surf is None or w < 10 or h < 10:
            return
        r, g, b = self._bg_rgb
        cr.set_source_rgb(r, g, b)
        cr.paint()

        sw, sh = self._surf.get_width(), self._surf.get_height()
        scale = max(w / sw, h / sh)
        dx = (w - sw * scale) / 2.0
        dy = (h - sh * scale) / 2.0
        cr.save()
        cr.translate(dx, dy)
        cr.scale(scale, scale)
        pat = cairo.SurfacePattern(self._surf)
        pat.set_filter(cairo.FILTER_BILINEAR)
        cr.set_source(pat)
        cr.paint()
        cr.restore()

        # Soft tinted scrim so frosted cards stay crisp and high-contrast
        scrim_top = 0.14 + (self._opacity - 0.45) * 0.28
        scrim_bot = 0.46 + (self._opacity - 0.45) * 0.30
        grad = cairo.LinearGradient(0, 0, 0, h)
        grad.add_color_stop_rgba(0.0, r, g, b, max(0.08, min(0.60, scrim_top)))
        grad.add_color_stop_rgba(0.45, r, g, b, max(0.20, min(0.68, (scrim_top + scrim_bot) * 0.50)))
        grad.add_color_stop_rgba(1.0, r, g, b, max(0.32, min(0.84, scrim_bot)))
        cr.set_source(grad)
        cr.rectangle(0, 0, w, h)
        cr.fill()


class GamingRelayApp(Adw.Application):
    def __init__(self) -> None:
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE,
        )
        self.cfg = load_config()
        self.selected_game: str = self.cfg["selected_game"]
        self.probes: dict[str, dict] = {}
        self.last_probe_ts: float = 0.0
        self.probing: bool = False
        self._quitting: bool = False
        self._hypr_floating: bool | None = None
        self._win_addr: str = ""
        self._css_monitor: Gio.FileMonitor | None = None
        self._noctalia_provider = Gtk.CssProvider()
        self._theme_provider = Gtk.CssProvider()
        self._app_provider = Gtk.CssProvider()
        self._glass_provider = Gtk.CssProvider()
        self._palette = load_noctalia_palette()
        self.ambient_bg: AmbientBackdrop | None = None
        self._pulse_src: int = 0
        self._snap_src: int = 0
        self._last_uptime_sec: int = -1
        self._console_dialog: Adw.Dialog | None = None
        self._console_popup_view: Gtk.TextView | None = None
        self._console_popup_scroll: Gtk.ScrolledWindow | None = None
        self._console_popup_count: Gtk.Label | None = None
        self._console_popup_title: Gtk.Label | None = None
        self._console_popup_follow: bool = True
        self._last_console_text: str = "Ready."
        self._last_console_live: bool = False
        self._peak_notified_day: str = ""
        self._quota_warned_day: str = ""
        self._cooldown_notified: dict[str, bool] = {"poe2": False, "deadlock": False}

        self.relays = {
            "poe2": RelayController("poe2", self._on_relay_update),
            "deadlock": RelayController("deadlock", self._on_relay_update),
        }
        self.tray = TrayService(
            on_activate=self._toggle_window,
            on_check=lambda: self.trigger_probe(notify=True),
            on_toggle_poe=lambda: self.toggle_relay("poe2"),
            on_toggle_deadlock=lambda: self.toggle_relay("deadlock"),
            on_launch_poe=lambda: launch_steam_game("poe2"),
            on_launch_deadlock=lambda: launch_steam_game("deadlock"),
            on_quit=self.graceful_quit,
        )
        self.hypr = HyprlandFloatWatcher(APP_ID, self._on_hypr_float)

        self.win: Adw.ApplicationWindow | None = None
        self.root_stack: Gtk.Stack | None = None
        self.graph: LatencyGraph | None = None
        self.quota_gauge: QuotaGauge | None = None
        self.ui: dict = {}

    # ---- lifecycle
    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        self._setup_css()
        self.tray.start()
        self.hypr.start()
        try:
            sync_autostart(bool(self.cfg.get("autostart", True)))
        except OSError:
            pass
        self.hold()

        quit_action = Gio.SimpleAction.new("quit", None)
        quit_action.connect("activate", lambda *_: self.graceful_quit())
        self.add_action(quit_action)
        self.set_accels_for_action("app.quit", ["<Primary>q"])

        console_action = Gio.SimpleAction.new("console", None)
        console_action.connect("activate", lambda *_: self._open_console_popup())
        self.add_action(console_action)
        self.set_accels_for_action("app.console", ["<Primary>l"])

        for sig in (signal.SIGINT, signal.SIGTERM):
            GLibUnix.signal_add(GLib.PRIORITY_DEFAULT, sig, self._on_unix_signal)
        GLib.timeout_add_seconds(15, self._refresh_quota_tick)
        GLib.timeout_add_seconds(60, self._smart_alert_tick)

    def do_command_line(self, cmdline: Gio.ApplicationCommandLine) -> int:
        args = cmdline.get_arguments()[1:]
        bg = "--background" in args or "--tray" in args
        if self.win is None:
            self._build_window()
        if bg and not self.win.is_visible():
            self._sync_tray()
        else:
            self._present_window()
        return 0

    def do_activate(self) -> None:
        if self.win is None:
            self._build_window()
        self._present_window()

    def _on_unix_signal(self) -> bool:
        self.graceful_quit()
        return False

    def graceful_quit(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        self._stop_pulse()
        self.hypr.stop()
        pending = [r for r in self.relays.values() if r.is_running or r.is_busy]
        if not pending:
            self._finish_quit()
            return
        left = [len(pending)]

        def one_done() -> None:
            left[0] -= 1
            if left[0] <= 0:
                self._finish_quit()

        for r in pending:
            r.stop(on_stopped=one_done)
        GLib.timeout_add(4500, lambda: (self._finish_quit(), False)[1])

    def _finish_quit(self) -> None:
        self.tray.stop()
        self.release()
        self.quit()

    # ---- animation timer (0% CPU when idle or hidden)
    def _ensure_pulse(self) -> None:
        active = any(r.state.status == "active" for r in self.relays.values())
        visible = bool(self.win and self.win.is_visible())
        if active and visible:
            if not self._pulse_src:
                self._pulse_src = GLib.timeout_add(120, self._on_pulse_tick)
        else:
            self._stop_pulse()

    def _stop_pulse(self) -> None:
        if self._pulse_src:
            GLib.source_remove(self._pulse_src)
            self._pulse_src = 0

    def _on_pulse_tick(self) -> bool:
        if not self.win or not self.win.is_visible():
            self._pulse_src = 0
            return False
        rc = self.relays[self.selected_game]
        if not any(r.state.status == "active" for r in self.relays.values()):
            self._pulse_src = 0
            return False
        if self.graph is not None and rc.state.status == "active":
            self.graph.pulse_phase = (self.graph.pulse_phase + 0.35) % math.tau
            self.graph.queue_draw()
        if rc.state.status == "active" and rc.state.started_ts > 0:
            sec = int(time.monotonic() - rc.state.started_ts)
            if sec != self._last_uptime_sec:
                self._last_uptime_sec = sec
                up = _fmt_uptime(rc.state.started_ts)
                self.ui["uptime_pill"].set_label(f"● {up}")
                self.ui["compact_toggle_lbl"].set_label(f"Disable {GAME_META[self.selected_game]['short']} · {up}")
        return True

    # ---- Noctalia live theme + GTK 4.24 Wayland Kawase blur
    def _build_glass_css(self) -> str:
        op = max(0.45, min(1.0, float(self.cfg.get("glass_opacity", 0.76))))
        style = self.cfg.get("glass_style", "smoked")
        ambient = self.cfg.get("theme_mode", "ambient") == "ambient" and (
            self.ambient_bg is not None and self.ambient_bg.enabled
        )
        if ambient:
            if style == "airy":
                bar_op = max(0.38, min(0.72, op - 0.22))
                card_op = max(0.44, min(0.78, op - 0.14))
            else:
                bar_op = max(0.48, min(0.80, op - 0.12))
                card_op = max(0.54, min(0.84, op - 0.06))
            dlg_op = max(0.68, min(0.90, card_op + 0.14))
            return f"""
window.background.gr-window {{
  background-color: @window_bg_color;
  color: @window_fg_color;
}}
window.background.gr-window.compact-mode {{
  background-color: alpha(@window_bg_color, 0.14);
  backdrop-filter: blur(22px);
}}
window.background.gr-window.compact-mode:backdrop {{
  background-color: alpha(@window_bg_color, 0.10);
}}
.gr-topbar {{
  background-color: alpha(@sidebar_bg_color, {bar_op:.2f});
}}
.gr-icon-rail {{
  background-color: alpha(@sidebar_bg_color, 0.52);
}}
.gr-card,
.gr-kpi-strip {{
  background-color: alpha(@card_bg_color, {card_op:.2f});
}}
dialog.gr-popup-dlg floating-sheet > sheet.background {{
  background-color: alpha(@card_bg_color, {dlg_op:.2f});
  border-radius: 12px;
  border: 1px solid alpha(@accent_color, 0.34);
  box-shadow: 0 18px 48px rgba(0, 0, 0, 0.58), 0 0 22px alpha(@accent_color, 0.14), inset 0 1px 0 alpha(@accent_color, 0.28);
}}
"""
        if style == "airy":
            win_op = max(0.42, op - 0.14)
            win_bp = max(0.36, op - 0.24)
            bar_op = max(0.24, op - 0.34)
            bar_bp = max(0.18, op - 0.40)
            rail_op = max(0.20, op - 0.42)
            rail_bp = max(0.14, rail_op - 0.06)
            card_op = max(0.50, op - 0.04)
            card_bp = max(0.44, op - 0.12)
        else:
            win_op = min(0.95, op + 0.04)
            win_bp = max(0.48, op - 0.08)
            bar_op = max(0.32, op - 0.26)
            bar_bp = max(0.24, op - 0.34)
            rail_op = max(0.26, op - 0.38)
            rail_bp = max(0.14, rail_op - 0.06)
            card_op = max(0.46, op - 0.12)
            card_bp = max(0.38, op - 0.20)
        return f"""
window.background.gr-window {{
  background-color: alpha(@window_bg_color, {win_op:.2f});
  backdrop-filter: blur(20px);
  color: @window_fg_color;
}}
window.background.gr-window:backdrop {{
  background-color: alpha(@window_bg_color, {win_bp:.2f});
}}
window.background.gr-window.compact-mode {{
  background-color: alpha(@window_bg_color, 0.14);
  backdrop-filter: blur(22px);
}}
window.background.gr-window.compact-mode:backdrop {{
  background-color: alpha(@window_bg_color, 0.10);
}}
.gr-topbar {{
  background-color: alpha(@sidebar_bg_color, {bar_op:.2f});
}}
window.background.gr-window:backdrop .gr-topbar {{
  background-color: alpha(@sidebar_bg_color, {bar_bp:.2f});
}}
.gr-icon-rail {{
  background-color: alpha(@sidebar_bg_color, {rail_op:.2f});
}}
window.background.gr-window:backdrop .gr-icon-rail {{
  background-color: alpha(@sidebar_bg_color, {rail_bp:.2f});
}}
.gr-card,
.gr-kpi-strip {{
  background-color: alpha(@card_bg_color, {card_op:.2f});
}}
window.background.gr-window:backdrop .gr-card,
window.background.gr-window:backdrop .gr-kpi-strip {{
  background-color: alpha(@card_bg_color, {card_bp:.2f});
}}
dialog.gr-popup-dlg floating-sheet > sheet.background {{
  background-color: alpha(@card_bg_color, {card_op:.2f});
  border-radius: 12px;
  border: 1px solid alpha(@accent_color, 0.32);
  box-shadow: 0 18px 48px rgba(0, 0, 0, 0.58), 0 0 22px alpha(@accent_color, 0.14), inset 0 1px 0 alpha(@accent_color, 0.28);
}}
"""

    def _setup_css(self) -> None:
        display = Gdk.Display.get_default()
        if display is None:
            return
        self._app_provider.load_from_string(APP_CSS)
        self._reload_noctalia_css()
        Gtk.StyleContext.add_provider_for_display(display, self._noctalia_provider, Gtk.STYLE_PROVIDER_PRIORITY_USER)
        Gtk.StyleContext.add_provider_for_display(display, self._theme_provider, Gtk.STYLE_PROVIDER_PRIORITY_USER + 1)
        Gtk.StyleContext.add_provider_for_display(display, self._app_provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        Gtk.StyleContext.add_provider_for_display(display, self._glass_provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
        self._apply_theme()

        if NOCTALIA_CSS_PATH.exists():
            try:
                f = Gio.File.new_for_path(str(NOCTALIA_CSS_PATH))
                self._css_monitor = f.monitor_file(Gio.FileMonitorFlags.NONE, None)
                self._css_monitor.connect("changed", self._on_noctalia_changed)
            except GLib.Error:
                pass

    def _reload_glass_css(self) -> None:
        self._glass_provider.load_from_string(self._build_glass_css())

    def _apply_theme(self) -> None:
        mode = self.cfg.get("theme_mode", "ambient")
        theme = None
        if mode == "ambient":
            wp = resolve_wallpaper(self.cfg, self.selected_game)
            theme = _extract_wallpaper_theme(wp)
        if theme is not None:
            self._theme_provider.load_from_string(theme["css"])
            self._palette = theme["palette"]
            if self.ambient_bg is not None:
                self.ambient_bg.set_backdrop(
                    True,
                    theme["surface"],
                    theme["buf"],
                    theme["bg_rgb"],
                    self.cfg.get("glass_opacity", 0.76),
                )
        else:
            self._theme_provider.load_from_string("")
            self._palette = load_noctalia_palette()
            if self.ambient_bg is not None:
                self.ambient_bg.set_backdrop(False, None, None, (0.07, 0.08, 0.10), self.cfg.get("glass_opacity", 0.76))
        self._reload_glass_css()
        self._sync_console_tags()
        if self.graph is not None:
            self.graph.queue_draw()
        if self.quota_gauge is not None:
            self.quota_gauge.queue_draw()

    def _reload_noctalia_css(self) -> None:
        if NOCTALIA_CSS_PATH.is_file():
            try:
                self._noctalia_provider.load_from_path(str(NOCTALIA_CSS_PATH))
            except GLib.Error:
                pass
        if self.cfg.get("theme_mode", "ambient") != "ambient":
            self._palette = load_noctalia_palette()
            self._sync_console_tags()
            if self.graph is not None:
                self.graph.queue_draw()
            if self.quota_gauge is not None:
                self.quota_gauge.queue_draw()

    def _on_noctalia_changed(self, _mon, _f, _other, event) -> None:
        if event in (Gio.FileMonitorEvent.CHANGED, Gio.FileMonitorEvent.CHANGES_DONE_HINT, Gio.FileMonitorEvent.CREATED):
            GLib.idle_add(self._reload_noctalia_css)

    def _clear_opaque_region(self, surf: Gdk.Surface | None) -> None:
        if surf is None:
            return
        try:
            surf.set_opaque_region(cairo.Region())
        except Exception:
            pass

    def _on_surface_layout(self, surf: Gdk.Surface, w: int, h: int) -> None:
        self._clear_opaque_region(surf)
        if self._hypr_floating is True and self.hypr.available and (w != COMPACT_W or h != COMPACT_H):
            if self._snap_src:
                GLib.source_remove(self._snap_src)
                self._snap_src = 0

            def do_snap() -> bool:
                self._snap_src = 0
                if self._hypr_floating is True:
                    self.hypr.snap_size(self._win_addr, COMPACT_W, COMPACT_H)
                return False

            self._snap_src = GLib.timeout_add(40, do_snap)

    # ---- window construction
    def _build_window(self) -> None:
        self.win = Adw.ApplicationWindow(application=self)
        self.win.set_title("Gaming Relay")
        self.win.set_default_size(920, 720)
        self.win.set_size_request(480, 310)
        self.win.add_css_class("gr-window")
        self.win.connect("close-request", self._on_close_request)

        def on_realize(w) -> None:
            surf = w.get_surface()
            if surf is not None:
                self._clear_opaque_region(surf)
                surf.connect("layout", self._on_surface_layout)

        self.win.connect("realize", on_realize)

        self.root_stack = Gtk.Stack()
        self.root_stack.add_css_class("gr-root-stack")
        self.root_stack.set_hhomogeneous(False)
        self.root_stack.set_vhomogeneous(False)
        self.root_stack.set_interpolate_size(True)
        self.root_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.root_stack.set_transition_duration(150)
        self.root_stack.add_named(self._build_full_view(), "full")
        self.root_stack.add_named(self._build_compact_view(), "compact")
        self.win.set_content(self.root_stack)

        bp = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 620sp"))
        bp.connect("apply", lambda *_: self._set_stack_mode("compact"))
        bp.connect("unapply", lambda *_: self._set_stack_mode("full"))
        self.win.add_breakpoint(bp)

        self._sync_console_tags()
        self._refresh_ui()
        self._apply_wallpaper()
        self._set_stack_mode("full")

    def _set_stack_mode(self, mode: str) -> None:
        if self.win is not None:
            if mode == "compact":
                self.win.add_css_class("compact-mode")
            else:
                self.win.remove_css_class("compact-mode")
            self._clear_opaque_region(self.win.get_surface())
        if self.root_stack is not None and self.root_stack.get_visible_child_name() != mode:
            self.root_stack.set_visible_child_name(mode)

    def _toggle_floating(self) -> None:
        if self.hypr.available:
            if self._hypr_floating is True and self.win is not None:
                self.win.set_size_request(480, 310)
            self.hypr.toggle_floating()
            return
        cur = self.root_stack.get_visible_child_name() if self.root_stack else "full"
        self._set_stack_mode("compact" if cur == "full" else "full")

    def _build_full_view(self) -> Gtk.Widget:
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)

        # Sleek 56px Frosted Top Bar (replaces bulky sidebar)
        top_handle = Gtk.WindowHandle()
        top_handle.set_vexpand(False)
        topbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        topbar.add_css_class("gr-topbar")
        topbar.set_size_request(-1, 56)
        topbar.set_margin_start(0)
        topbar.set_margin_end(0)

        tb_in = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        tb_in.set_margin_start(26)
        tb_in.set_margin_end(26)
        tb_in.set_margin_top(7)
        tb_in.set_margin_bottom(7)
        tb_in.set_hexpand(True)

        b_wrap = Gtk.CenterBox()
        b_wrap.add_css_class("gr-brand-wrap")
        b_wrap.set_size_request(32, 32)
        b_wrap.set_halign(Gtk.Align.CENTER)
        b_wrap.set_valign(Gtk.Align.CENTER)
        b_wrap.set_hexpand_set(True)
        b_wrap.set_hexpand(False)
        b_wrap.set_vexpand_set(True)
        b_wrap.set_vexpand(False)
        b_icon = Gtk.Picture()
        b_icon.set_can_shrink(True)
        b_icon.set_content_fit(Gtk.ContentFit.CONTAIN)
        b_icon.set_size_request(18, 18)
        b_icon.set_halign(Gtk.Align.CENTER)
        b_icon.set_valign(Gtk.Align.CENTER)
        b_icon.set_hexpand(False)
        b_icon.set_vexpand(False)
        b_icon.set_file(Gio.File.new_for_path(str(TRAY_ICON_DIR / "gaming-relay-mark.svg")))
        b_wrap.set_center_widget(b_icon)
        self.ui["brand_wrap"] = b_wrap
        self.ui["brand_icon"] = b_icon
        tb_in.append(b_wrap)

        # Segmented Game Pills
        self.ui["top_nav"] = {}
        for g in GAMES:
            btn = Gtk.Button()
            btn.add_css_class("gr-game-pill")
            btn.set_hexpand_set(True)
            btn.set_hexpand(False)
            btn.set_valign(Gtk.Align.CENTER)
            btn.connect("clicked", lambda _b, game=g: self._select_game(game))
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=9)
            row.append(_make_game_icon(g, 24))
            lbl = Gtk.Label(label=GAME_META[g]["short"])
            lbl.add_css_class("gr-pill-name")
            sub = Gtk.Label(label="—")
            sub.add_css_class("gr-pill-sub")
            dot = Gtk.Box()
            dot.add_css_class("gr-dot")
            dot.set_valign(Gtk.Align.CENTER)
            row.append(lbl)
            row.append(sub)
            row.append(dot)
            btn.set_child(row)
            tb_in.append(btn)
            self.ui["top_nav"][g] = (btn, dot, sub)

        sp = Gtk.Box()
        sp.set_hexpand(True)
        tb_in.append(sp)

        # Inline CF Quota capsule
        qp = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        qp.add_css_class("gr-quota-pill")
        qp.set_valign(Gtk.Align.CENTER)
        qp.set_tooltip_text("Cloudflare free daily tier · resets 00:00 UTC")
        qp_lbl = Gtk.Label(label="CF —")
        qp_lbl.add_css_class("gr-quota-pill-lbl")
        qp_bar = Gtk.ProgressBar()
        qp_bar.add_css_class("gr-quota-bar")
        qp_bar.add_css_class("mini")
        qp_bar.set_size_request(64, -1)
        qp_bar.set_valign(Gtk.Align.CENTER)
        qp.append(qp_lbl)
        qp.append(qp_bar)
        tb_in.append(qp)
        self.ui["top_quota_pill"] = qp
        self.ui["top_quota"] = (qp_lbl, qp_bar)

        check_btn = Gtk.Button()
        check_btn.add_css_class("gr-action-btn")
        check_btn.add_css_class("topbar")
        check_btn.set_valign(Gtk.Align.CENTER)
        cb_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        check_ico = Gtk.Image.new_from_icon_name("view-refresh-symbolic")
        check_spin = Gtk.Spinner()
        check_spin.set_visible(False)
        cb_row.append(check_ico)
        cb_row.append(check_spin)
        check_lbl = Gtk.Label(label="Check")
        cb_row.append(check_lbl)
        check_btn.set_child(cb_row)
        check_btn.connect("clicked", lambda *_: self.trigger_probe(notify=False))
        tb_in.append(check_btn)
        self.ui["full_check_btn"] = check_btn
        self.ui["full_check_lbl"] = check_lbl
        self.ui["check_ico"] = check_ico
        self.ui["check_spin"] = check_spin

        set_btn = Gtk.Button.new_from_icon_name("emblem-system-symbolic")
        set_btn.add_css_class("gr-icon-btn")
        set_btn.set_valign(Gtk.Align.CENTER)
        set_btn.set_tooltip_text("Settings")
        set_btn.connect("clicked", lambda *_: self._open_settings())
        tb_in.append(set_btn)

        float_btn = Gtk.Button.new_from_icon_name("view-restore-symbolic")
        float_btn.add_css_class("gr-icon-btn")
        float_btn.set_valign(Gtk.Align.CENTER)
        float_btn.set_tooltip_text("Float as Compact HUD")
        float_btn.connect("clicked", lambda *_: self._toggle_floating())
        tb_in.append(float_btn)

        close_btn = Gtk.Button.new_from_icon_name("window-close-symbolic")
        close_btn.add_css_class("gr-icon-btn")
        close_btn.add_css_class("close")
        close_btn.set_valign(Gtk.Align.CENTER)
        close_btn.set_tooltip_text("Close / Minimize to Tray")
        close_btn.connect("clicked", lambda *_: self._on_close_request(self.win))
        tb_in.append(close_btn)

        tb_clamp = Adw.Clamp(maximum_size=COLUMN_MAX, tightening_threshold=COLUMN_TIGHT)
        tb_clamp.set_hexpand(True)
        tb_clamp.set_child(tb_in)
        topbar.append(tb_clamp)
        top_handle.set_child(topbar)
        outer.append(top_handle)

        # Centered Editorial Workspace (unified 1120px column)
        scroll = Gtk.ScrolledWindow()
        scroll.add_css_class("gr-scroll")
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_vexpand(True)
        main = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        main.set_margin_top(18)
        main.set_margin_bottom(26)
        main.set_margin_start(24)
        main.set_margin_end(24)
        content_clamp = Adw.Clamp(maximum_size=COLUMN_MAX, tightening_threshold=COLUMN_TIGHT)
        content_clamp.set_child(main)
        scroll.set_child(content_clamp)

        # 1) Cinematic Hero Banner (locked HERO_H height; outer frame keeps shadow unclipped)
        hero_frame = Gtk.Box()
        hero_frame.add_css_class("gr-hero-frame")

        hero_wrap = Gtk.Overlay()
        hero_wrap.add_css_class("gr-hero-wrap")
        hero_wrap.set_hexpand(True)
        hero_wrap.set_overflow(Gtk.Overflow.HIDDEN)

        hero_pic = Gtk.Picture()
        hero_pic.set_can_shrink(True)
        hero_pic.set_content_fit(Gtk.ContentFit.COVER)
        hero_pic.set_size_request(-1, HERO_H)
        hero_h_clamp = Adw.Clamp(orientation=Gtk.Orientation.VERTICAL, maximum_size=HERO_H, tightening_threshold=HERO_H)
        hero_h_clamp.set_hexpand(True)
        hero_h_clamp.set_child(hero_pic)
        hero_wrap.set_child(hero_h_clamp)
        hero_frame.append(hero_wrap)
        self.ui["hero_frame"] = hero_frame
        self.ui["hero_h_clamp"] = hero_h_clamp
        self.ui["full_hero_pic"] = hero_pic

        scrim_l = Gtk.Box()
        scrim_l.add_css_class("gr-hero-scrim-left")
        hero_wrap.add_overlay(scrim_l)

        scrim_b = Gtk.Box()
        scrim_b.add_css_class("gr-hero-scrim-bottom")
        hero_wrap.add_overlay(scrim_b)

        hero_fg = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        hero_fg.set_margin_top(16)
        hero_fg.set_margin_bottom(18)
        hero_fg.set_margin_start(22)
        hero_fg.set_margin_end(20)

        h_top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        badge = Gtk.Label(label="UNPROBED")
        badge.add_css_class("gr-badge")
        badge.set_valign(Gtk.Align.CENTER)
        uptime_pill = Gtk.Label(label="● 0s")
        uptime_pill.add_css_class("gr-uptime-pill")
        uptime_pill.set_valign(Gtk.Align.CENTER)
        uptime_pill.set_visible(False)
        h_top.append(badge)
        h_top.append(uptime_pill)
        h_sp = Gtk.Box()
        h_sp.set_hexpand(True)
        h_top.append(h_sp)

        mode_pill = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        mode_pill.add_css_class("gr-mode-pill")
        mode_pill.set_valign(Gtk.Align.CENTER)
        self.ui["mode_btns"] = {}
        for mk, mlbl in (("auto", "Auto"), ("tunnel", "Tunnel"), ("pin", "Pin")):
            mb = Gtk.Button(label=mlbl)
            mb.add_css_class("gr-mode-btn")
            mb.connect("clicked", lambda _b, m=mk: self._set_deadlock_mode(m))
            mode_pill.append(mb)
            self.ui["mode_btns"][mk] = mb
        h_top.append(mode_pill)
        hero_fg.append(h_top)

        h_mid = Gtk.Box()
        h_mid.set_vexpand(True)
        hero_fg.append(h_mid)

        logo_clamp, logo_pic = _make_logo_picture(self.selected_game, GAME_META[self.selected_game]["hero_logo"], valign=Gtk.Align.END)
        hero_fg.append(logo_clamp)

        # Docked frosted hero action bar
        dock = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        dock.add_css_class("gr-hero-dock")
        hero_dot = Gtk.Box()
        hero_dot.add_css_class("gr-dot")
        hero_dot.set_valign(Gtk.Align.CENTER)
        h_summary = Gtk.Label(label="Run Check to map EU routes", xalign=0)
        h_summary.add_css_class("gr-summary")
        h_summary.set_hexpand(True)
        h_summary.set_ellipsize(3)
        h_summary.set_valign(Gtk.Align.CENTER)

        launch_btn = Gtk.Button()
        launch_btn.add_css_class("gr-launch-btn")
        launch_btn.set_valign(Gtk.Align.CENTER)
        launch_btn.set_tooltip_text("Launch via Steam (decoupled from relay)")
        lb_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, halign=Gtk.Align.CENTER)
        lb_row.append(Gtk.Image.new_from_icon_name("media-playback-start-symbolic"))
        lb_lbl = Gtk.Label(label="Play")
        lb_row.append(lb_lbl)
        launch_btn.set_child(lb_row)
        launch_btn.connect("clicked", lambda *_: launch_steam_game(self.selected_game))
        self.ui["launch_btn"] = launch_btn
        self.ui["launch_lbl"] = lb_lbl

        full_toggle = Gtk.Button()
        full_toggle.add_css_class("gr-toggle-btn")
        full_toggle.set_valign(Gtk.Align.CENTER)
        full_toggle.set_size_request(-1, 40)
        ft_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, halign=Gtk.Align.CENTER)
        ft_ico = Gtk.Image.new_from_icon_name("system-shutdown-symbolic")
        ft_spin = Gtk.Spinner()
        ft_spin.set_visible(False)
        ft_row.append(ft_ico)
        ft_row.append(ft_spin)
        ft_lbl = Gtk.Label(label="Enable Relay")
        ft_row.append(ft_lbl)
        full_toggle.set_child(ft_row)
        full_toggle.connect("clicked", lambda *_: self.toggle_relay(self.selected_game))

        dock.append(hero_dot)
        dock.append(h_summary)
        dock.append(launch_btn)
        dock.append(full_toggle)
        hero_fg.append(dock)

        hero_wrap.add_overlay(hero_fg)
        main.append(hero_frame)

        self.ui["full_badge"] = badge
        self.ui["uptime_pill"] = uptime_pill
        self.ui["mode_pill"] = mode_pill
        self.ui["full_logo_clamp"] = logo_clamp
        self.ui["full_logo"] = logo_pic
        self.ui["hero_dot"] = hero_dot
        self.ui["full_summary"] = h_summary
        self.ui["full_toggle"] = full_toggle
        self.ui["full_toggle_lbl"] = ft_lbl
        self.ui["full_toggle_ico"] = ft_ico
        self.ui["full_toggle_spin"] = ft_spin

        # 2) Asymmetric Bento Cockpit Row (68% Unified Perf Deck | 32% Route + Radial Quota)
        bento = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
        bento.set_vexpand_set(True)
        bento.set_vexpand(False)

        perf_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        perf_card.add_css_class("gr-card")
        perf_card.add_css_class("gr-perf-card")
        perf_card.set_hexpand(True)
        perf_card.set_valign(Gtk.Align.FILL)

        p_top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        p_top.set_margin_top(18)
        p_top.set_margin_bottom(14)
        p_top.set_margin_start(22)
        p_top.set_margin_end(22)

        c1 = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        c1.set_hexpand(True)
        k1_l = Gtk.Label(label="FIBRE DIRECT", xalign=0)
        k1_l.add_css_class("gr-label")
        k1_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        k1_v = Gtk.Label(label="—", xalign=0)
        k1_v.add_css_class("gr-kpi-num")
        k1_u = Gtk.Label(label="ms", xalign=0)
        k1_u.add_css_class("gr-kpi-unit")
        k1_u.set_valign(Gtk.Align.END)
        k1_u.set_visible(False)
        k1_row.append(k1_v)
        k1_row.append(k1_u)
        k1_s = Gtk.Label(label="Not probed yet", xalign=0)
        k1_s.add_css_class("gr-sub")
        c1.append(k1_l)
        c1.append(k1_row)
        c1.append(k1_s)

        p_mid = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        delta_pill = Gtk.Label(label="—")
        delta_pill.add_css_class("gr-delta-pill")
        p_arr = Gtk.Label(label="──→")
        p_arr.add_css_class("gr-arrow")
        p_mid.append(delta_pill)
        p_mid.append(p_arr)

        c2 = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        c2.set_hexpand(True)
        k2_l = Gtk.Label(label="EXPECTED RELAY", xalign=1)
        k2_l.add_css_class("gr-label")
        k2_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4, halign=Gtk.Align.END)
        k2_v = Gtk.Label(label="—", xalign=1)
        k2_v.add_css_class("gr-kpi-num")
        k2_u = Gtk.Label(label="ms", xalign=1)
        k2_u.add_css_class("gr-kpi-unit")
        k2_u.set_valign(Gtk.Align.END)
        k2_u.set_visible(False)
        k2_row.append(k2_v)
        k2_row.append(k2_u)
        k2_s = Gtk.Label(label="Probe to estimate", xalign=1)
        k2_s.add_css_class("gr-sub")
        c2.append(k2_l)
        c2.append(k2_row)
        c2.append(k2_s)

        p_top.append(c1)
        p_top.append(p_mid)
        p_top.append(c2)
        perf_card.append(p_top)

        p_div = Gtk.Box()
        p_div.add_css_class("gr-deck-div")
        p_div.set_margin_start(20)
        p_div.set_margin_end(20)
        perf_card.append(p_div)

        g_in = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        g_in.set_margin_top(12)
        g_in.set_margin_bottom(16)
        g_in.set_margin_start(22)
        g_in.set_margin_end(22)
        g_in.set_vexpand(True)
        g_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        g_title = Gtk.Label(label="LATENCY TIMELINE", xalign=0)
        g_title.add_css_class("gr-label")
        g_title.set_hexpand(True)
        g_stat = Gtk.Label(label="—", xalign=1)
        g_stat.add_css_class("gr-sub")
        g_hdr.append(g_title)
        g_hdr.append(g_stat)
        self.graph = LatencyGraph(lambda: self._palette)
        self.graph.set_content_height(174)
        self.graph.set_vexpand(True)
        g_in.append(g_hdr)
        g_in.append(self.graph)
        perf_card.append(g_in)

        self.ui["perf_card"] = perf_card
        self.ui["kpi_fibre"] = (k1_v, k1_u, k1_s)
        self.ui["kpi_relay"] = (k2_l, k2_v, k2_u, k2_s, delta_pill)
        self.ui["graph_title"] = g_title
        self.ui["graph_stat"] = g_stat

        # Right column (fixed 340px)
        right_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        right_col.set_size_request(340, -1)
        right_col.set_hexpand_set(True)
        right_col.set_hexpand(False)
        right_col.set_valign(Gtk.Align.FILL)

        # Active Route 3-Hop Chain Card
        r_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        r_card.add_css_class("gr-card")
        r_card.add_css_class("gr-route-card")
        r_in = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        r_in.set_margin_top(16)
        r_in.set_margin_bottom(16)
        r_in.set_margin_start(18)
        r_in.set_margin_end(18)
        r_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        r_title = Gtk.Label(label="ACTIVE ROUTE", xalign=0)
        r_title.add_css_class("gr-label")
        r_title.set_hexpand(True)
        r_badge = Gtk.Label(label="H3-QUIC")
        r_badge.add_css_class("gr-chip")
        r_hdr.append(r_title)
        r_hdr.append(r_badge)
        r_in.append(r_hdr)

        hop_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, halign=Gtk.Align.FILL)
        hop_widgets = []
        for hi in range(3):
            if hi > 0:
                ha = Gtk.Label(label="→")
                ha.add_css_class("gr-hop-arr")
                ha.set_valign(Gtk.Align.CENTER)
                hop_row.append(ha)
            hp = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, halign=Gtk.Align.CENTER)
            hp.add_css_class("gr-hop-pill")
            hp.set_hexpand(True)
            hd = Gtk.Box()
            hd.add_css_class("gr-dot")
            hd.set_valign(Gtk.Align.CENTER)
            hl = Gtk.Label(label="—")
            hl.add_css_class("gr-hop-lbl")
            hl.set_ellipsize(3)
            hp.append(hd)
            hp.append(hl)
            hop_row.append(hp)
            hop_widgets.append((hp, hd, hl))
        r_in.append(hop_row)

        r_chips_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        r_c1 = Gtk.Label(label="—")
        r_c1.add_css_class("gr-chip")
        r_c2 = Gtk.Label(label="—")
        r_c2.add_css_class("gr-chip")
        r_c3 = Gtk.Label(label="—")
        r_c3.add_css_class("gr-chip")
        r_chips_row.append(r_c1)
        r_chips_row.append(r_c2)
        r_chips_row.append(r_c3)
        r_in.append(r_chips_row)
        r_card.append(r_in)

        self.ui["route_card"] = r_card
        self.ui["route_badge"] = r_badge
        self.ui["route_hops"] = hop_widgets
        self.ui["route_chips"] = (r_c1, r_c2, r_c3)

        # CF Daily Quota Radial Gauge Card
        q_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        q_card.add_css_class("gr-card")
        q_card.add_css_class("gr-quota-card")
        q_card.set_vexpand(True)
        q_in = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        q_in.set_vexpand(True)
        q_in.set_margin_top(16)
        q_in.set_margin_bottom(16)
        q_in.set_margin_start(18)
        q_in.set_margin_end(18)
        q_hdr_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        q_hdr = Gtk.Label(label="SHARED CF QUOTA", xalign=0)
        q_hdr.add_css_class("gr-label")
        q_hdr.set_hexpand(True)
        q_reset = Gtk.Label(label="00:00 UTC", xalign=1)
        q_reset.add_css_class("gr-sub")
        q_hdr_row.append(q_hdr)
        q_hdr_row.append(q_reset)
        q_in.append(q_hdr_row)

        q_body = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14, valign=Gtk.Align.CENTER)
        q_body.set_vexpand(True)
        self.quota_gauge = QuotaGauge(lambda: self._palette)
        q_meta = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5, valign=Gtk.Align.CENTER)
        q_meta.set_hexpand(True)
        q_req = Gtk.Label(label="—", xalign=0)
        q_req.add_css_class("gr-quota-req")
        q_status = Gtk.Label(label="Pending", xalign=0)
        q_status.add_css_class("gr-chip")
        q_status.set_halign(Gtk.Align.START)
        q_sub = Gtk.Label(label="Shared account · $0/mo", xalign=0)
        q_sub.add_css_class("gr-sub")
        q_meta.append(q_req)
        q_meta.append(q_status)
        q_meta.append(q_sub)
        q_body.append(self.quota_gauge)
        q_body.append(q_meta)
        q_in.append(q_body)

        q_turn_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        q_turn_sep = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        q_turn_sep.add_css_class("gr-q-sep")
        q_turn_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        q_turn_lbl = Gtk.Label(label="EXPRESSTURN · MONTHLY", xalign=0)
        q_turn_lbl.add_css_class("gr-label")
        q_turn_lbl.set_hexpand(True)
        q_turn_val = Gtk.Label(label="~0.00 / 1,000 GB", xalign=1)
        q_turn_val.add_css_class("gr-sub")
        q_turn_hdr.append(q_turn_lbl)
        q_turn_hdr.append(q_turn_val)
        q_turn_bar = Gtk.ProgressBar()
        q_turn_bar.add_css_class("gr-quota-bar")
        q_turn_bar.add_css_class("mini")
        q_turn_bar.set_hexpand(True)
        q_turn_box.append(q_turn_sep)
        q_turn_box.append(q_turn_hdr)
        q_turn_box.append(q_turn_bar)
        q_turn_box.set_visible(False)
        q_in.append(q_turn_box)

        q_card.append(q_in)

        self.ui["quota_card_box"] = q_card
        self.ui["quota_card_meta"] = (q_req, q_status, q_sub)
        self.ui["quota_turn"] = (q_turn_box, q_turn_val, q_turn_bar)

        right_col.append(r_card)
        right_col.append(q_card)
        bento.append(perf_card)
        bento.append(right_col)
        main.append(bento)

        # 3) Live 4-Column EU Server Matrix Card (with 3px proportional micro-bars)
        m_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        m_card.add_css_class("gr-card")
        m_in = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        m_in.set_margin_top(16)
        m_in.set_margin_bottom(16)
        m_in.set_margin_start(20)
        m_in.set_margin_end(20)
        m_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        m_title = Gtk.Label(label="EU SERVER MATRIX", xalign=0)
        m_title.add_css_class("gr-label")
        m_title.set_hexpand(True)
        m_hint = Gtk.Label(label="—", xalign=1)
        m_hint.add_css_class("gr-sub")
        m_hdr.append(m_title)
        m_hdr.append(m_hint)
        m_grid = Gtk.Grid()
        m_grid.set_column_spacing(10)
        m_grid.set_row_spacing(10)
        m_grid.set_column_homogeneous(True)
        m_in.append(m_hdr)
        m_in.append(m_grid)
        m_card.append(m_in)
        main.append(m_card)
        self.ui["matrix_title"] = m_title
        self.ui["matrix_hint"] = m_hint
        self.ui["matrix_grid"] = m_grid

        # 5) Polished Collapsible Live Console Card (+ Pop Out Full-Screen Modal)
        c_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        c_card.add_css_class("gr-card")
        c_card.add_css_class("gr-console-card")

        c_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        c_hdr.set_margin_top(10)
        c_hdr.set_margin_bottom(10)
        c_hdr.set_margin_start(14)
        c_hdr.set_margin_end(14)

        console_toggle = Gtk.Button()
        console_toggle.add_css_class("gr-console-hdr-btn")
        console_toggle.set_hexpand(True)
        console_toggle.set_valign(Gtk.Align.CENTER)
        ct_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=9)
        console_chev = Gtk.Image.new_from_icon_name("pan-end-symbolic")
        console_lbl = Gtk.Label(label="LIVE CONSOLE", xalign=0)
        console_lbl.add_css_class("gr-label")
        console_count = Gtk.Label(label="0 lines")
        console_count.add_css_class("gr-console-count")
        console_count.set_valign(Gtk.Align.CENTER)
        ct_row.append(console_chev)
        ct_row.append(console_lbl)
        ct_row.append(console_count)
        console_toggle.set_child(ct_row)
        c_hdr.append(console_toggle)

        pop_btn = Gtk.Button()
        pop_btn.add_css_class("gr-action-btn")
        pop_btn.add_css_class("accent")
        pop_btn.set_valign(Gtk.Align.CENTER)
        pop_btn.set_tooltip_text("Open scrollable full-screen console (Ctrl+L)")
        pop_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        pop_row.append(Gtk.Image.new_from_icon_name("view-fullscreen-symbolic"))
        pop_row.append(Gtk.Label(label="Pop Out"))
        pop_btn.set_child(pop_row)
        pop_btn.connect("clicked", lambda *_: self._open_console_popup())
        c_hdr.append(pop_btn)

        copy_diag_btn = Gtk.Button(label="Copy")
        copy_diag_btn.add_css_class("gr-action-btn")
        copy_diag_btn.set_valign(Gtk.Align.CENTER)
        copy_diag_btn.set_tooltip_text("Copy full diagnostic")
        copy_diag_btn.connect("clicked", lambda *_: self._copy_diagnostic())
        c_hdr.append(copy_diag_btn)

        open_logs_btn = Gtk.Button.new_from_icon_name("folder-open-symbolic")
        open_logs_btn.add_css_class("gr-icon-btn")
        open_logs_btn.set_valign(Gtk.Align.CENTER)
        open_logs_btn.set_tooltip_text("Open Logs Folder")
        open_logs_btn.connect("clicked", lambda *_: self._open_logs_folder())
        c_hdr.append(open_logs_btn)

        c_card.append(c_hdr)

        console_rev = Gtk.Revealer()
        console_rev.set_transition_type(Gtk.RevealerTransitionType.SLIDE_DOWN)
        console_rev.set_transition_duration(160)
        console_rev.set_reveal_child(False)

        log_body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        log_body.set_margin_top(0)
        log_body.set_margin_bottom(14)
        log_body.set_margin_start(14)
        log_body.set_margin_end(14)

        log_scroll = Gtk.ScrolledWindow()
        log_scroll.add_css_class("gr-log-scroll")
        log_scroll.set_overflow(Gtk.Overflow.HIDDEN)
        log_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        log_scroll.set_min_content_height(190)

        log_view = Gtk.TextView()
        log_view.set_editable(False)
        log_view.set_cursor_visible(False)
        log_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        log_view.set_left_margin(14)
        log_view.set_right_margin(14)
        log_view.set_top_margin(10)
        log_view.set_bottom_margin(10)
        log_view.add_css_class("gr-log-view")
        log_scroll.set_child(log_view)
        log_body.append(log_scroll)
        console_rev.set_child(log_body)
        c_card.append(console_rev)

        def on_toggle_console(_b) -> None:
            show = not console_rev.get_reveal_child()
            console_rev.set_reveal_child(show)
            console_chev.set_from_icon_name("pan-down-symbolic" if show else "pan-end-symbolic")

        console_toggle.connect("clicked", on_toggle_console)
        main.append(c_card)
        self.ui["log_view"] = log_view
        self.ui["log_count"] = console_count
        self.ui["copy_diag_btn"] = copy_diag_btn

        outer.append(scroll)
        self.ambient_bg = AmbientBackdrop()
        bg_overlay = Gtk.Overlay()
        bg_overlay.set_child(self.ambient_bg)
        bg_overlay.add_overlay(outer)
        bg_overlay.set_measure_overlay(outer, True)
        return bg_overlay

    def _build_compact_view(self) -> Gtk.Widget:
        outer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)

        # Fixed 58px Frosted Icon Rail
        rail = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        rail.set_size_request(58, -1)
        rail.set_hexpand_set(True)
        rail.set_hexpand(False)
        rail.add_css_class("gr-icon-rail")

        r_in = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, halign=Gtk.Align.CENTER)
        r_in.set_margin_top(12)
        r_in.set_margin_bottom(12)
        r_in.set_vexpand(True)

        self.ui["rail_nav"] = {}
        for g in GAMES:
            btn = Gtk.Button()
            btn.add_css_class("gr-rail-btn")
            btn.set_tooltip_text(GAME_META[g]["name"])
            btn.connect("clicked", lambda _b, game=g: self._select_game(game))
            ov = Gtk.Overlay()
            ov.set_child(_make_game_icon(g, 36))
            rdot = Gtk.Box()
            rdot.add_css_class("gr-rail-dot")
            rdot.set_halign(Gtk.Align.END)
            rdot.set_valign(Gtk.Align.END)
            ov.add_overlay(rdot)
            btn.set_child(ov)
            r_in.append(btn)
            self.ui["rail_nav"][g] = (btn, rdot)

        rsp = Gtk.Box()
        rsp.set_vexpand(True)
        r_in.append(rsp)

        c_chk = Gtk.Button.new_from_icon_name("view-refresh-symbolic")
        c_chk.add_css_class("gr-icon-btn")
        c_chk.add_css_class("compact")
        c_chk.set_tooltip_text("Check Internet")
        c_chk.connect("clicked", lambda *_: self.trigger_probe(notify=False))
        c_set = Gtk.Button.new_from_icon_name("emblem-system-symbolic")
        c_set.add_css_class("gr-icon-btn")
        c_set.add_css_class("compact")
        c_set.set_tooltip_text("Settings")
        c_set.connect("clicked", lambda *_: self._open_settings())
        r_in.append(c_chk)
        r_in.append(c_set)
        rail.append(r_in)
        self.ui["compact_check_btn"] = c_chk
        outer.append(rail)

        # Rich 462x340 Atmospheric HUD Card
        overlay = Gtk.Overlay()
        overlay.set_hexpand(True)
        overlay.set_vexpand(True)
        overlay.set_overflow(Gtk.Overflow.HIDDEN)

        pic = Gtk.Picture()
        pic.set_can_shrink(True)
        pic.set_content_fit(Gtk.ContentFit.COVER)
        overlay.set_child(pic)
        self.ui["compact_pic"] = pic

        scrim = Gtk.Box()
        scrim.add_css_class("gr-compact-scrim")
        overlay.add_overlay(scrim)

        fg = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        fg.set_margin_top(12)
        fg.set_margin_bottom(12)
        fg.set_margin_start(14)
        fg.set_margin_end(12)

        c_handle = Gtk.WindowHandle()
        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=7)
        c_logo_clamp, c_logo = _make_logo_picture(self.selected_game, GAME_META[self.selected_game]["compact_logo"])
        top.append(c_logo_clamp)
        self.ui["compact_logo_clamp"] = c_logo_clamp
        self.ui["compact_logo"] = c_logo
        c_sp = Gtk.Box()
        c_sp.set_hexpand(True)
        top.append(c_sp)

        c_mode_pill = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=1)
        c_mode_pill.add_css_class("gr-mode-pill")
        c_mode_pill.set_valign(Gtk.Align.CENTER)
        self.ui["compact_mode_btns"] = {}
        for mk, mlbl in (("auto", "Auto"), ("tunnel", "Tun"), ("pin", "Pin")):
            mb = Gtk.Button(label=mlbl)
            mb.add_css_class("gr-mode-btn")
            mb.add_css_class("compact")
            mb.connect("clicked", lambda _b, m=mk: self._set_deadlock_mode(m))
            c_mode_pill.append(mb)
            self.ui["compact_mode_btns"][mk] = mb
        top.append(c_mode_pill)
        self.ui["compact_mode_pill"] = c_mode_pill

        c_badge = Gtk.Label(label="—")
        c_badge.add_css_class("gr-badge")
        c_badge.add_css_class("compact")
        c_badge.set_valign(Gtk.Align.CENTER)
        top.append(c_badge)

        tile_btn = Gtk.Button.new_from_icon_name("view-fullscreen-symbolic")
        tile_btn.add_css_class("gr-icon-btn")
        tile_btn.add_css_class("compact")
        tile_btn.set_valign(Gtk.Align.CENTER)
        tile_btn.set_tooltip_text("Expand to Full View")
        tile_btn.connect("clicked", lambda *_: self._toggle_floating())
        top.append(tile_btn)

        c_close = Gtk.Button.new_from_icon_name("window-close-symbolic")
        c_close.add_css_class("gr-icon-btn")
        c_close.add_css_class("compact")
        c_close.add_css_class("close")
        c_close.set_valign(Gtk.Align.CENTER)
        c_close.set_tooltip_text("Close / Minimize to Tray")
        c_close.connect("clicked", lambda *_: self._on_close_request(self.win))
        top.append(c_close)
        c_handle.set_child(top)
        fg.append(c_handle)

        mid_sp = Gtk.Box()
        mid_sp.set_vexpand(True)
        fg.append(mid_sp)

        # Unified Frosted Telemetry Deck
        deck = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        deck.add_css_class("gr-compact-deck")

        deck_top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        deck_top.set_margin_top(10)
        deck_top.set_margin_bottom(9)
        deck_top.set_margin_start(14)
        deck_top.set_margin_end(14)

        f_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        f_box.set_hexpand(True)
        f_lbl = Gtk.Label(label="FIBRE", xalign=0)
        f_lbl.add_css_class("gr-label")
        f_lbl.add_css_class("compact")
        f_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=3)
        f_val = Gtk.Label(label="—", xalign=0)
        f_val.add_css_class("gr-compact-num")
        f_unit = Gtk.Label(label="ms", xalign=0)
        f_unit.add_css_class("gr-kpi-unit")
        f_unit.set_valign(Gtk.Align.END)
        f_unit.set_visible(False)
        f_row.append(f_val)
        f_row.append(f_unit)
        f_iss = Gtk.Label(label="", xalign=0)
        f_iss.add_css_class("gr-sub")
        f_iss.add_css_class("compact")
        f_iss.add_css_class("err")
        f_box.append(f_lbl)
        f_box.append(f_row)
        f_box.append(f_iss)

        mid_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        c_delta = Gtk.Label(label="—")
        c_delta.add_css_class("gr-delta-pill")
        arr = Gtk.Label(label="──→")
        arr.add_css_class("gr-arrow")
        mid_col.append(c_delta)
        mid_col.append(arr)

        r_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        r_box.set_hexpand(True)
        r_lbl = Gtk.Label(label="EXPECTED", xalign=1)
        r_lbl.add_css_class("gr-label")
        r_lbl.add_css_class("compact")
        r_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=3, halign=Gtk.Align.END)
        r_val = Gtk.Label(label="—", xalign=1)
        r_val.add_css_class("gr-compact-num")
        r_unit = Gtk.Label(label="ms", xalign=1)
        r_unit.add_css_class("gr-kpi-unit")
        r_unit.set_valign(Gtk.Align.END)
        r_unit.set_visible(False)
        r_row.append(r_val)
        r_row.append(r_unit)
        r_sub = Gtk.Label(label="", xalign=1)
        r_sub.add_css_class("gr-sub")
        r_sub.add_css_class("compact")
        r_box.append(r_lbl)
        r_box.append(r_row)
        r_box.append(r_sub)

        deck_top.append(f_box)
        deck_top.append(mid_col)
        deck_top.append(r_box)
        deck.append(deck_top)

        d_div = Gtk.Box()
        d_div.add_css_class("gr-deck-div")
        deck.append(d_div)

        # Sub-row: Route/Edge chip + Top 2 EU server chips + mini CF quota
        deck_bot = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        deck_bot.set_margin_top(7)
        deck_bot.set_margin_bottom(8)
        deck_bot.set_margin_start(12)
        deck_bot.set_margin_end(12)

        c_route_chip = Gtk.Label(label="H3-QUIC")
        c_route_chip.add_css_class("gr-chip")
        c_route_chip.set_ellipsize(3)
        c_route_chip.set_max_width_chars(12)
        c_srv1 = Gtk.Label(label="—")
        c_srv1.add_css_class("gr-chip")
        c_srv2 = Gtk.Label(label="—")
        c_srv2.add_css_class("gr-chip")
        c_bot_sp = Gtk.Box()
        c_bot_sp.set_hexpand(True)
        cq_lbl = Gtk.Label(label="CF —")
        cq_lbl.add_css_class("gr-sub")
        cq_lbl.add_css_class("compact")
        cq_bar = Gtk.ProgressBar()
        cq_bar.add_css_class("gr-quota-bar")
        cq_bar.add_css_class("mini")
        cq_bar.set_size_request(44, -1)
        cq_bar.set_valign(Gtk.Align.CENTER)
        deck_bot.append(c_route_chip)
        deck_bot.append(c_srv1)
        deck_bot.append(c_srv2)
        deck_bot.append(c_bot_sp)
        deck_bot.append(cq_lbl)
        deck_bot.append(cq_bar)
        deck.append(deck_bot)
        fg.append(deck)

        c_toggle = Gtk.Button()
        c_toggle.add_css_class("gr-toggle-btn")
        c_toggle.add_css_class("compact")
        c_toggle.set_size_request(-1, 46)
        ct_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, halign=Gtk.Align.CENTER)
        ct_ico = Gtk.Image.new_from_icon_name("system-shutdown-symbolic")
        ct_spin = Gtk.Spinner()
        ct_spin.set_visible(False)
        ct_row.append(ct_ico)
        ct_row.append(ct_spin)
        ct_lbl = Gtk.Label(label="Enable Relay")
        ct_row.append(ct_lbl)
        c_toggle.set_child(ct_row)
        c_toggle.connect("clicked", lambda *_: self.toggle_relay(self.selected_game))
        fg.append(c_toggle)

        overlay.add_overlay(fg)
        outer.append(overlay)

        self.ui["compact_badge"] = c_badge
        self.ui["compact_toggle"] = c_toggle
        self.ui["compact_toggle_lbl"] = ct_lbl
        self.ui["compact_toggle_ico"] = ct_ico
        self.ui["compact_toggle_spin"] = ct_spin
        self.ui["compact_fibre"] = f_val
        self.ui["compact_fibre_unit"] = f_unit
        self.ui["compact_fibre_issue"] = f_iss
        self.ui["compact_delta"] = c_delta
        self.ui["compact_relay_lbl"] = r_lbl
        self.ui["compact_relay_val"] = r_val
        self.ui["compact_relay_unit"] = r_unit
        self.ui["compact_relay_sub"] = r_sub
        self.ui["compact_chips"] = (c_route_chip, c_srv1, c_srv2)
        self.ui["compact_quota"] = (cq_lbl, cq_bar)
        return outer

    # ---- actions & state sync
    def _present_window(self) -> None:
        if self.win is None:
            self._build_window()
        self.win.present()
        self._sync_tray()
        self._ensure_pulse()
        if self.hypr.available:
            st = self.hypr.query_window_state()
            if st:
                if st[1]:
                    self._on_hypr_float(True, st[0])
                else:
                    self._win_addr, self._hypr_floating = st
        if not self.probing and (self.last_probe_ts == 0.0 or time.monotonic() - self.last_probe_ts > 600.0):
            self.trigger_probe(notify=False)

    def _toggle_window(self) -> None:
        if self.win is None or not self.win.is_visible():
            self._present_window()
        else:
            self.win.set_visible(False)
            self._stop_pulse()
            self._sync_tray()

    def _on_close_request(self, _win) -> bool:
        if self.cfg["close_action"] == "tray" and not self._quitting:
            self.win.set_visible(False)
            self._stop_pulse()
            self._sync_tray()
            return True
        self.graceful_quit()
        return True

    def _on_hypr_float(self, is_floating: bool, addr: str) -> None:
        if self._snap_src:
            GLib.source_remove(self._snap_src)
            self._snap_src = 0
        self._win_addr = addr
        self._hypr_floating = is_floating
        if is_floating:
            self.hypr.ensure_compact_rule(COMPACT_W, COMPACT_H)
            self._set_stack_mode("compact")
            if self.win is not None:
                self.win.set_size_request(COMPACT_W, COMPACT_H)
                self.win.set_default_size(COMPACT_W, COMPACT_H)
            self._snap_src = GLib.timeout_add(
                70,
                lambda: (
                    setattr(self, "_snap_src", 0),
                    self.hypr.snap_size(addr, COMPACT_W, COMPACT_H) if self._hypr_floating is True else None,
                    False,
                )[2],
            )
        else:
            if self.win is not None:
                self.win.set_size_request(480, 310)
            self._set_stack_mode("full")

    def _select_game(self, game: str) -> None:
        if game not in GAMES or game == self.selected_game:
            return
        self.selected_game = game
        self.cfg["selected_game"] = game
        save_config(self.cfg)
        self._apply_wallpaper()
        self._refresh_ui()

    def _set_deadlock_mode(self, mode: str) -> None:
        if mode not in ("auto", "tunnel", "pin"):
            return
        self.cfg["deadlock_mode"] = mode
        save_config(self.cfg)
        self._refresh_ui()

    def toggle_relay(self, game: str) -> None:
        rc = self.relays[game]
        if rc.is_busy:
            return
        if rc.is_running:
            rc.stop()
        else:
            self._cooldown_notified[game] = False
            probe = self.probes.get(game, {})
            rc.start(
                deadlock_mode=self.cfg["deadlock_mode"],
                clean_sites=probe.get("clean_sites") or [],
                probe_decision=str(probe.get("decision", "")),
            )
        self._refresh_ui()

    def trigger_probe(self, notify: bool = False) -> None:
        if self.probing:
            return
        self.probing = True
        self._refresh_ui()
        self._sync_tray()

        def on_done(results: dict[str, dict]) -> None:
            self.probes = results
            self.last_probe_ts = time.monotonic()
            self.probing = False
            self._refresh_ui()
            self._sync_tray()
            if notify:
                lines = [
                    f"{GAME_META[g]['short']}: {results[g]['decision']} "
                    f"(Fibre {_fmt_ms(results[g]['fibre_med'])} → Exp {_fmt_ms(results[g]['expected_ms'], approx=True)})"
                    for g in GAMES
                ]
                self.tray.send_notification("Internet Check", "\n".join(lines))
            elif self.cfg.get("peak_alerts", True):
                for g in GAMES:
                    if (
                        self.relays[g].state.status == "active"
                        and results[g]["decision"] == "DIRECT"
                        and not self._cooldown_notified.get(g)
                    ):
                        self._cooldown_notified[g] = True
                        self.tray.send_notification(
                            f"Direct Fibre Clean ({GAME_META[g]['short']})",
                            "Safe to disable relay now and save CF quota.",
                        )

        run_probe_both(on_done)

    def _smart_alert_tick(self) -> bool:
        if not self.cfg.get("peak_alerts", True):
            return True
        today_utc = time.strftime("%Y-%m-%d", time.gmtime())
        q = read_quota_pct()
        if q is not None and q >= 80.0 and today_utc != self._quota_warned_day:
            self._quota_warned_day = today_utc
            self.tray.send_notification(
                "CF Daily Quota High",
                f"Cloudflare free tier at {q:.1f}% — resets 00:00 UTC.",
            )
        today_local = time.strftime("%Y-%m-%d")
        hhmm = int(time.strftime("%H%M"))
        any_running = any(r.is_running for r in self.relays.values())
        if (
            1900 <= hhmm <= 2330
            and today_local != self._peak_notified_day
            and not any_running
            and not self.probing
            and (self.last_probe_ts == 0.0 or (time.monotonic() - self.last_probe_ts) > 900.0)
        ):
            self._peak_notified_day = today_local

            def on_peak_done(results: dict[str, dict]) -> None:
                self.probes = results
                self.last_probe_ts = time.monotonic()
                self.probing = False
                self._refresh_ui()
                self._sync_tray()
                bad = [
                    f"{GAME_META[g]['short']}: {results[g]['decision']} ({_fmt_ms(results[g]['fibre_med'])})"
                    for g in GAMES
                    if results[g]["decision"] in ("RELAY", "TURN")
                ]
                if bad:
                    self.tray.send_notification("Peak Congestion Detected", "\n".join(bad))

            self.probing = True
            self._refresh_ui()
            run_probe_both(on_peak_done)
        return True

    def _on_relay_update(self, _game: str) -> None:
        self._refresh_ui()
        self._sync_tray()
        self._ensure_pulse()

    def _refresh_quota_tick(self) -> bool:
        q = read_quota_pct()
        if q is not None:
            for r in self.relays.values():
                if not r.is_running:
                    r.state.quota_pct = q
        self._refresh_ui()
        return True

    def _apply_wallpaper(self) -> None:
        if "full_hero_pic" not in self.ui:
            return
        wp = resolve_wallpaper(self.cfg, self.selected_game)
        f = Gio.File.new_for_path(str(wp)) if wp else None
        full_wp = wp
        if self.selected_game == "deadlock" and wp is not None and wp.name == "deadlock-noir.jpg":
            banner = wp.with_name("deadlock-noir-banner.jpg")
            if banner.is_file():
                full_wp = banner
        full_f = Gio.File.new_for_path(str(full_wp)) if full_wp else None
        self.ui["full_hero_pic"].set_file(full_f)
        self.ui["compact_pic"].set_file(f)
        f_tex = _scaled_logo_texture(self.selected_game, *GAME_META[self.selected_game]["hero_logo"])
        c_tex = _scaled_logo_texture(self.selected_game, *GAME_META[self.selected_game]["compact_logo"])
        self.ui["full_logo"].set_paintable(f_tex)
        self.ui["compact_logo"].set_paintable(c_tex)
        if f_tex is not None and "full_logo_clamp" in self.ui:
            self.ui["full_logo_clamp"].set_maximum_size(f_tex.get_width())
            self.ui["full_logo_clamp"].set_tightening_threshold(f_tex.get_width())
        if c_tex is not None and "compact_logo_clamp" in self.ui:
            self.ui["compact_logo_clamp"].set_maximum_size(c_tex.get_width())
            self.ui["compact_logo_clamp"].set_tightening_threshold(c_tex.get_width())
        self._apply_theme()

    def _sync_buffer_tags(self, buf: Gtk.TextBuffer) -> None:
        tt = buf.get_tag_table()
        colors = {
            "ok": _rgb_to_hex(self._palette["accent"]),
            "err": _rgb_to_hex(self._palette["err"]),
            "warn": _rgb_to_hex(self._palette["warn"]),
            "dim": "#8e9289",
        }
        for name, fg_hex in colors.items():
            tag = tt.lookup(name)
            if tag is None:
                buf.create_tag(name, foreground=fg_hex)
            else:
                tag.set_property("foreground", fg_hex)

    def _sync_console_tags(self) -> None:
        if "log_view" in self.ui:
            self._sync_buffer_tags(self.ui["log_view"].get_buffer())
        if self._console_popup_view is not None:
            self._sync_buffer_tags(self._console_popup_view.get_buffer())

    def _render_text_to_buffer(self, buf: Gtk.TextBuffer, text: str) -> int:
        buf.set_text("")
        lines = text.splitlines()
        for i, ln in enumerate(lines):
            end_it = buf.get_end_iter()
            tag_name = None
            if any(k in ln for k in ("BAD(", "ERR", "error", "Error", "failed", "loss=")) and "loss=   0%" not in ln:
                if "loss=" not in ln or not re.search(r"loss=\s*0%", ln):
                    tag_name = "err"
            elif any(k in ln for k in ("REBOUND", "hub-fallback", "WARN", "DEGRADED")):
                tag_name = "warn"
            elif any(k in ln for k in ("[ok]", "| OK", "ready", "ACTIVE", "Bound 127.0.0.1")):
                tag_name = "ok"
            elif ln.startswith("===") or ln.startswith("[check]"):
                tag_name = "dim"
            chunk = ln + ("\n" if i + 1 < len(lines) else "")
            if tag_name:
                buf.insert_with_tags_by_name(end_it, chunk, tag_name)
            else:
                buf.insert(end_it, chunk)
        return len(lines)

    def _scroll_popup_to_bottom(self) -> bool:
        if self._console_popup_scroll is not None and self._console_popup_follow:
            adj = self._console_popup_scroll.get_vadjustment()
            adj.set_value(max(0.0, adj.get_upper() - adj.get_page_size()))
        return False

    def _update_console_count_lbl(self, lbl: Gtk.Label | None, n_lines: int, is_live: bool) -> None:
        if lbl is None:
            return
        word = "line" if n_lines == 1 else "lines"
        lbl.set_label(f"LIVE · {n_lines} {word}" if is_live else f"{n_lines} {word}")
        lbl.add_css_class("live") if is_live else lbl.remove_css_class("live")

    def _render_console(self, text: str, is_live: bool = False) -> None:
        self._last_console_text = text
        self._last_console_live = is_live
        n_lines = self._render_text_to_buffer(self.ui["log_view"].get_buffer(), text)
        self._update_console_count_lbl(self.ui.get("log_count"), n_lines, is_live)
        if self._console_popup_view is not None:
            self._render_text_to_buffer(self._console_popup_view.get_buffer(), text)
            self._update_console_count_lbl(self._console_popup_count, n_lines, is_live)
            if self._console_popup_title is not None:
                self._console_popup_title.set_label(f"LIVE CONSOLE · {GAME_META[self.selected_game]['name']}")
            if self._console_popup_follow:
                GLib.idle_add(self._scroll_popup_to_bottom)

    def _open_console_popup(self) -> None:
        if self._console_dialog is not None or self.win is None:
            return
        dlg = Adw.Dialog()
        dlg.add_css_class("gr-popup-dlg")
        dlg.set_content_width(1040)
        dlg.set_content_height(700)
        dlg.set_follows_content_size(False)
        dlg.set_can_close(True)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        box.add_css_class("gr-console-dialog")

        hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        hdr.add_css_class("gr-console-dialog-hdr")
        hdr.set_margin_top(0)
        hdr.set_margin_bottom(0)
        hdr_in = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        hdr_in.set_margin_top(12)
        hdr_in.set_margin_bottom(12)
        hdr_in.set_margin_start(16)
        hdr_in.set_margin_end(16)
        hdr_in.set_hexpand(True)

        hdr_in.append(_make_game_icon(self.selected_game, 22))
        title_lbl = Gtk.Label(label=f"LIVE CONSOLE · {GAME_META[self.selected_game]['name']}", xalign=0)
        title_lbl.add_css_class("gr-pill-name")
        title_lbl.set_valign(Gtk.Align.CENTER)
        count_lbl = Gtk.Label(label="0 lines")
        count_lbl.add_css_class("gr-console-count")
        count_lbl.set_valign(Gtk.Align.CENTER)
        hdr_in.append(title_lbl)
        hdr_in.append(count_lbl)

        sp = Gtk.Box()
        sp.set_hexpand(True)
        hdr_in.append(sp)

        follow_btn = Gtk.Button(label="Follow")
        follow_btn.add_css_class("gr-action-btn")
        follow_btn.add_css_class("gr-follow-btn")
        follow_btn.set_valign(Gtk.Align.CENTER)
        follow_btn.set_tooltip_text("Auto-scroll to newest log lines")
        if self._console_popup_follow:
            follow_btn.add_css_class("active")

        def on_follow(_b) -> None:
            self._console_popup_follow = not self._console_popup_follow
            follow_btn.add_css_class("active") if self._console_popup_follow else follow_btn.remove_css_class("active")
            if self._console_popup_follow:
                self._scroll_popup_to_bottom()

        follow_btn.connect("clicked", on_follow)
        hdr_in.append(follow_btn)

        cp_btn = Gtk.Button(label="Copy Diagnostic")
        cp_btn.add_css_class("gr-action-btn")
        cp_btn.set_valign(Gtk.Align.CENTER)

        def on_cp(_b) -> None:
            self._copy_diagnostic()
            cp_btn.set_label("Copied")
            GLib.timeout_add(1600, lambda: (cp_btn.set_label("Copy Diagnostic"), False)[1])

        cp_btn.connect("clicked", on_cp)
        hdr_in.append(cp_btn)

        logs_btn = Gtk.Button.new_from_icon_name("folder-open-symbolic")
        logs_btn.add_css_class("gr-icon-btn")
        logs_btn.set_valign(Gtk.Align.CENTER)
        logs_btn.set_tooltip_text("Open Logs Folder")
        logs_btn.connect("clicked", lambda *_: self._open_logs_folder())
        hdr_in.append(logs_btn)

        close_btn = Gtk.Button.new_from_icon_name("window-close-symbolic")
        close_btn.add_css_class("gr-icon-btn")
        close_btn.add_css_class("close")
        close_btn.set_valign(Gtk.Align.CENTER)
        close_btn.set_tooltip_text("Close Console")
        close_btn.connect("clicked", lambda *_: dlg.close())
        hdr_in.append(close_btn)

        hdr.append(hdr_in)
        box.append(hdr)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        body.set_margin_top(14)
        body.set_margin_bottom(14)
        body.set_margin_start(16)
        body.set_margin_end(16)
        body.set_vexpand(True)
        body.set_hexpand(True)

        p_scroll = Gtk.ScrolledWindow()
        p_scroll.add_css_class("gr-log-scroll")
        p_scroll.add_css_class("popup")
        p_scroll.set_overflow(Gtk.Overflow.HIDDEN)
        p_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        p_scroll.set_vexpand(True)
        p_scroll.set_hexpand(True)

        p_view = Gtk.TextView()
        p_view.set_editable(False)
        p_view.set_cursor_visible(False)
        p_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        p_view.set_left_margin(16)
        p_view.set_right_margin(16)
        p_view.set_top_margin(12)
        p_view.set_bottom_margin(12)
        p_view.add_css_class("gr-log-view")
        p_view.add_css_class("popup")
        p_scroll.set_child(p_view)
        body.append(p_scroll)
        box.append(body)

        dlg.set_child(box)

        self._console_dialog = dlg
        self._console_popup_view = p_view
        self._console_popup_scroll = p_scroll
        self._console_popup_count = count_lbl
        self._console_popup_title = title_lbl

        self._sync_buffer_tags(p_view.get_buffer())
        n_lines = self._render_text_to_buffer(p_view.get_buffer(), self._last_console_text)
        self._update_console_count_lbl(count_lbl, n_lines, self._last_console_live)

        def on_closed(_d) -> None:
            self._console_dialog = None
            self._console_popup_view = None
            self._console_popup_scroll = None
            self._console_popup_count = None
            self._console_popup_title = None

        dlg.connect("closed", on_closed)
        dlg.present(self.win)
        if self._console_popup_follow:
            GLib.idle_add(self._scroll_popup_to_bottom)

    def _copy_diagnostic(self) -> None:
        g = self.selected_game
        probe = self.probes.get(g) or {}
        st = self.relays[g].state
        parts = [
            f"Gaming Relay Diagnostic — {GAME_META[g]['name']}",
            f"Status: {st.status} | Route: {st.route or '—'} | Edge: {st.edge_colo or '—'} | Live: {_fmt_ms(st.live_ms)}",
            f"Probe: {probe.get('decision', 'UNPROBED')} | {probe.get('summary', '—')}",
        ]
        for t in (probe.get("targets") or []):
            parts.append(f"  - {t['name']}: {t['med']:.0f}ms (loss={t['loss']:.0f}%, ok={t['ok']})")
        tail = list(st.lines)[-40:]
        if tail:
            parts.append("--- Recent Logs ---")
            parts.extend(tail)
        disp = Gdk.Display.get_default()
        if disp:
            disp.get_clipboard().set("\n".join(parts))
        btn = self.ui.get("copy_diag_btn")
        if btn:
            btn.set_label("Copied")
            GLib.timeout_add(1600, lambda: (btn.set_label("Copy"), False)[1])

    def _set_dot_class(self, dot: Gtk.Widget, rc: RelayController) -> None:
        for cls in ("on", "busy", "err"):
            dot.remove_css_class(cls)
        if rc.state.status == "active":
            dot.add_css_class("on")
        elif rc.state.status in ("starting", "stopping"):
            dot.add_css_class("busy")
        elif rc.state.status == "error":
            dot.add_css_class("err")

    def _set_badge(self, lbl: Gtk.Label, text: str, style: str) -> None:
        lbl.set_label(text)
        for cls in ("accent", "warn", "err"):
            lbl.remove_css_class(cls)
        if style:
            lbl.add_css_class(style)

    def _rebuild_matrix(self, game: str, probe: dict | None) -> None:
        grid: Gtk.Grid = self.ui["matrix_grid"]
        while (child := grid.get_first_child()) is not None:
            grid.remove(child)
        self.ui["matrix_title"].set_label(GAME_META[game]["matrix_title"])
        targets = (probe or {}).get("targets") or []
        if not targets:
            self.ui["matrix_hint"].set_label("Not probed")
            rows = [
                {"name": n, "med": None, "p95": None, "loss": None, "ok": None}
                for n in GAME_META[game]["placeholders"]
            ]
        else:
            ok_cnt = sum(1 for t in targets if t.get("ok"))
            age_txt = _fmt_age(float((probe or {}).get("ts", 0.0)))
            hint = f"{ok_cnt}/{len(targets)} clean" + (f" · {age_txt}" if age_txt else "")
            self.ui["matrix_hint"].set_label(hint)
            rows = targets

        for idx, t in enumerate(rows):
            cell = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            cell.add_css_class("gr-matrix-cell")
            dot = Gtk.Box()
            dot.add_css_class("gr-dot")
            dot.set_valign(Gtk.Align.CENTER)
            if t["ok"] is True:
                dot.add_css_class("on")
                cell.add_css_class("ok")
            elif t["ok"] is False:
                dot.add_css_class("err")
                cell.add_css_class("bad")

            top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            name = Gtk.Label(label=t["name"], xalign=0)
            name.add_css_class("gr-matrix-name")
            name.set_hexpand(True)
            name.set_ellipsize(3)
            top.append(dot)
            top.append(name)

            bot = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            ms_lbl = Gtk.Label(label=_fmt_ms(t.get("med")), xalign=0)
            ms_lbl.add_css_class("gr-matrix-ms")
            if t["ok"] is True:
                ms_lbl.add_css_class("ok")
            elif t["ok"] is False:
                ms_lbl.add_css_class("bad")
            sp = Gtk.Box()
            sp.set_hexpand(True)
            meta_lbl = Gtk.Label(label="—", xalign=1)
            meta_lbl.add_css_class("gr-matrix-meta")
            if t.get("loss") and t["loss"] > 0:
                meta_lbl.set_label(f"{t['loss']:.0f}% loss")
                meta_lbl.add_css_class("bad")
            elif t["ok"] is False and t.get("p95"):
                meta_lbl.set_label(f"p95 {t['p95']:.0f}")
            elif t["ok"] is True:
                meta_lbl.set_label("clean")
                meta_lbl.add_css_class("ok")

            bot.append(ms_lbl)
            bot.append(sp)
            bot.append(meta_lbl)

            mbar = Gtk.ProgressBar()
            mbar.add_css_class("gr-matrix-bar")
            med = t.get("med")
            if med is not None and med > 0:
                mbar.set_fraction(max(0.06, min(1.0, float(med) / 180.0)))
            else:
                mbar.set_fraction(0.0)
            if t["ok"] is True:
                mbar.add_css_class("ok")
            elif t["ok"] is False:
                mbar.add_css_class("bad")

            cell.append(top)
            cell.append(bot)
            cell.append(mbar)
            grid.attach(cell, idx % 4, idx // 4, 1, 1)

    def _refresh_ui(self) -> None:
        if self.win is None:
            return
        g = self.selected_game
        meta = GAME_META[g]
        rc = self.relays[g]
        st = rc.state
        probe = self.probes.get(g)

        active_n = sum(1 for r in self.relays.values() if r.state.status == "active")
        b_wrap = self.ui.get("brand_wrap")
        if b_wrap is not None:
            b_wrap.add_css_class("active") if active_n else b_wrap.remove_css_class("active")

        for key in GAMES:
            p_k = self.probes.get(key)
            r_k = self.relays[key]
            btn, dot, sub = self.ui["top_nav"][key]
            rb, rd = self.ui["rail_nav"][key]
            btn.add_css_class("selected") if key == g else btn.remove_css_class("selected")
            rb.add_css_class("selected") if key == g else rb.remove_css_class("selected")
            self._set_dot_class(dot, r_k)
            self._set_dot_class(rd, r_k)
            if r_k.state.status == "active":
                txt = f"ON · {_fmt_ms(r_k.state.live_ms)}"
            elif r_k.state.status == "starting":
                txt = "Starting…"
            elif r_k.state.status == "stopping":
                txt = "Stopping…"
            elif p_k and p_k["fibre_med"] is not None:
                txt = f"{p_k['fibre_med']:.0f}→{p_k['expected_ms']:.0f}ms"
            else:
                txt = "—"
            sub.set_label(txt)
            rb.set_tooltip_text(f"{GAME_META[key]['name']} — {txt}")

        self.ui["full_check_btn"].set_sensitive(not self.probing)
        self.ui["compact_check_btn"].set_sensitive(not self.probing)
        self.ui["full_check_lbl"].set_label("Checking…" if self.probing else "Check")
        c_ico = self.ui.get("check_ico")
        c_spin = self.ui.get("check_spin")
        if c_ico is not None and c_spin is not None:
            if self.probing:
                c_ico.set_visible(False)
                c_spin.set_visible(True)
                c_spin.start()
            else:
                c_spin.stop()
                c_spin.set_visible(False)
                c_ico.set_visible(True)

        # Badges & uptime
        if st.status == "active":
            self._set_badge(self.ui["full_badge"], "RELAY ACTIVE", "accent")
            self._set_badge(self.ui["compact_badge"], "ACTIVE", "accent")
            self.ui["uptime_pill"].set_visible(True)
            self.ui["uptime_pill"].set_label(f"● {_fmt_uptime(st.started_ts)}")
        elif st.status == "starting":
            self._set_badge(self.ui["full_badge"], "STARTING", "warn")
            self._set_badge(self.ui["compact_badge"], "…", "warn")
            self.ui["uptime_pill"].set_visible(False)
        elif st.status == "error":
            self._set_badge(self.ui["full_badge"], "ERROR", "err")
            self._set_badge(self.ui["compact_badge"], "ERR", "err")
            self.ui["uptime_pill"].set_visible(False)
        elif probe and probe.get("decision") == "UNKNOWN" and not self.probing:
            self._set_badge(self.ui["full_badge"], "CHECK FAILED", "err")
            self._set_badge(self.ui["compact_badge"], "FAIL", "err")
            self.ui["uptime_pill"].set_visible(False)
        elif probe:
            btxt, bcls = _badge_style(probe["decision"])
            self._set_badge(self.ui["full_badge"], btxt, bcls)
            self._set_badge(self.ui["compact_badge"], probe["decision"], bcls)
            self.ui["uptime_pill"].set_visible(False)
        else:
            self._set_badge(self.ui["full_badge"], "UNPROBED", "")
            self._set_badge(self.ui["compact_badge"], "—", "")
            self.ui["uptime_pill"].set_visible(False)

        if st.status == "error" and st.error_msg:
            self.ui["full_summary"].set_label(st.error_msg)
        elif st.status == "active":
            rt = st.route or ("CF Tunnel" if g == "poe2" else "TURN")
            p_ts = float(probe.get("ts", 0.0)) if probe else 0.0
            fresh_direct = bool(
                probe
                and probe.get("decision") == "DIRECT"
                and (p_ts > st.started_ts or (time.monotonic() - p_ts) < 180.0)
            )
            if fresh_direct:
                self.ui["full_summary"].set_label(f"Routed via {rt} · Direct Fibre is clean — safe to disable")
            else:
                self.ui["full_summary"].set_label(f"Routed via {rt}" + (f" · Edge {st.edge_colo}" if st.edge_colo else ""))
        elif self.probing and not probe:
            self.ui["full_summary"].set_label("Checking EU routes…")
        elif probe and probe.get("decision") == "UNKNOWN":
            self.ui["full_summary"].set_label("Couldn't measure routes — click Check to retry")
        elif probe and probe.get("summary"):
            age_txt = _fmt_age(float(probe.get("ts", 0.0)))
            sum_txt = probe["summary"] + (f" · checked {age_txt}" if age_txt else "")
            self.ui["full_summary"].set_label(sum_txt)
        else:
            self.ui["full_summary"].set_label("Run Check to map EU routes")

        self.ui["mode_pill"].set_visible(g == "deadlock")
        self.ui["compact_mode_pill"].set_visible(g == "deadlock")
        for mk in ("auto", "tunnel", "pin"):
            mb = self.ui["mode_btns"][mk]
            cmb = self.ui["compact_mode_btns"][mk]
            sel = self.cfg["deadlock_mode"] == mk
            mb.add_css_class("selected") if sel else mb.remove_css_class("selected")
            cmb.add_css_class("selected") if sel else cmb.remove_css_class("selected")

        g_short = meta["short"]
        pin_rec = bool(g == "deadlock" and probe and probe["decision"] == "PIN")
        degraded = bool(probe and probe["decision"] in ("RELAY", "TURN"))
        direct_ok = bool(probe and probe["decision"] == "DIRECT")
        enable_lbl = f"Enable {g_short} Pin" if pin_rec else f"Enable {g_short} Relay"
        btn_map = {
            "off": (enable_lbl, enable_lbl, False, False, True),
            "error": (f"Retry {g_short} Relay", f"Retry {g_short} Relay", False, False, True),
            "starting": ("Starting…", "Starting…", False, True, False),
            "active": (f"Disable {g_short} Relay", f"Disable {g_short} · {_fmt_uptime(st.started_ts)}", True, False, True),
            "stopping": ("Stopping…", "Stopping…", False, True, False),
        }
        f_lbl, c_lbl, t_active, t_busy, t_sens = btn_map.get(st.status, (enable_lbl, enable_lbl, False, False, True))
        self.ui["full_toggle_lbl"].set_label(f_lbl)
        self.ui["compact_toggle_lbl"].set_label(c_lbl)
        suggested = (st.status in ("off", "error")) and (degraded or pin_rec)
        lbtn = self.ui.get("launch_btn")
        llbl = self.ui.get("launch_lbl")
        if lbtn is not None and llbl is not None:
            if st.status == "off" and direct_ok:
                llbl.set_label("Play Direct")
                lbtn.add_css_class("primary")
            else:
                llbl.set_label("Play")
                lbtn.remove_css_class("primary")
        for bk, ik, sk in (
            ("full_toggle", "full_toggle_ico", "full_toggle_spin"),
            ("compact_toggle", "compact_toggle_ico", "compact_toggle_spin"),
        ):
            b = self.ui[bk]
            b.set_sensitive(t_sens)
            b.add_css_class("active") if t_active else b.remove_css_class("active")
            b.add_css_class("busy") if t_busy else b.remove_css_class("busy")
            b.add_css_class("suggested") if suggested else b.remove_css_class("suggested")
            ico = self.ui.get(ik)
            sp = self.ui.get(sk)
            if ico is not None and sp is not None:
                if t_busy:
                    ico.set_visible(False)
                    sp.set_visible(True)
                    sp.start()
                else:
                    sp.stop()
                    sp.set_visible(False)
                    ico.set_visible(True)

        # Bento Performance Deck, Active Route Hop Chain, & Compact Deck
        fv, fu, fs = self.ui["kpi_fibre"]
        rl, rv, ru, rs, dp = self.ui["kpi_relay"]
        c_delta = self.ui["compact_delta"]
        cf_val, cf_u = self.ui["compact_fibre"], self.ui["compact_fibre_unit"]
        cr_val, cr_u = self.ui["compact_relay_val"], self.ui["compact_relay_unit"]
        for pill in (dp, c_delta):
            for cls in ("accent", "warn"):
                pill.remove_css_class(cls)
        hero_frame = self.ui.get("hero_frame")
        perf_card = self.ui.get("perf_card")
        route_card = self.ui.get("route_card")
        hero_dot = self.ui.get("hero_dot")
        if hero_dot is not None:
            self._set_dot_class(hero_dot, rc)
        for card in (hero_frame, perf_card, route_card):
            if card is not None:
                card.add_css_class("active") if st.status == "active" else card.remove_css_class("active")

        if probe and probe["fibre_med"] is not None:
            f_num = f"{probe['fibre_med']:.0f}"
            fv.set_label(f_num)
            fu.set_visible(True)
            cf_val.set_label(f_num)
            cf_u.set_visible(True)
            for w in (fv, cf_val):
                w.add_css_class("err") if degraded else w.remove_css_class("err")
            fs.set_label(f"p95 {_fmt_ms(probe['fibre_p95'])} · {probe['fibre_loss']:.0f}% loss")
            self.ui["compact_fibre_issue"].set_label(probe.get("fibre_issue", ""))
        else:
            fv.set_label("—")
            fu.set_visible(False)
            fv.remove_css_class("err")
            fs.set_label("Not probed yet")
            cf_val.set_label("—")
            cf_u.set_visible(False)
            cf_val.remove_css_class("err")
            self.ui["compact_fibre_issue"].set_label("")

        if st.status == "active":
            cmp_ms: float | None = st.live_ms
            if g == "deadlock" and st.live_ms is not None:
                leg2 = st.leg2_ms if st.leg2_ms is not None else 12.0
                est_ms = st.live_ms + leg2 + 20.0
                cmp_ms = est_ms
                rl.set_label("EST. IN-GAME")
                self.ui["compact_relay_lbl"].set_label("EST")
                rv.set_label(f"~{est_ms:.0f}")
                ru.set_visible(True)
                cr_val.set_label(f"~{est_ms:.0f}")
                cr_u.set_visible(True)
                rs.set_label(f"CF {st.live_ms:.0f} + TURN {leg2:.0f} + Valve")
            elif st.live_ms is not None:
                rl.set_label("LIVE RELAY")
                self.ui["compact_relay_lbl"].set_label("LIVE")
                rv.set_label(f"{st.live_ms:.0f}")
                ru.set_visible(True)
                cr_val.set_label(f"{st.live_ms:.0f}")
                cr_u.set_visible(True)
                rs.set_label("Live EU RTT")
            elif g == "deadlock" and "pin" in (st.route or "").lower():
                rl.set_label("VALVE PIN")
                self.ui["compact_relay_lbl"].set_label("PIN")
                rv.set_label("PIN")
                ru.set_visible(False)
                cr_val.set_label("PIN")
                cr_u.set_visible(False)
                rs.set_label("Free SDR pin · 0% CF quota")
            else:
                rl.set_label("LIVE RELAY")
                self.ui["compact_relay_lbl"].set_label("LIVE")
                rv.set_label("ON")
                ru.set_visible(False)
                cr_val.set_label("ON")
                cr_u.set_visible(False)
                rs.set_label("Direct TURN · 0% CF quota" if (g == "deadlock" and "turn" in (st.route or "").lower()) else "Connected · waiting")
            rv.add_css_class("accent")
            cr_val.add_css_class("accent")
            self.ui["compact_relay_sub"].set_label(st.edge_colo or "protected")
            if probe and probe["fibre_med"] and cmp_ms is not None and probe["fibre_med"] - cmp_ms >= 10:
                d_txt = f"−{probe['fibre_med'] - cmp_ms:.0f} ms"
            else:
                d_txt = "ACTIVE"
            for pill in (dp, c_delta):
                pill.set_label(d_txt)
                pill.add_css_class("accent")
        else:
            rl.set_label("EXPECTED RELAY")
            self.ui["compact_relay_lbl"].set_label("EXPECTED")
            if probe and probe["expected_ms"] is not None:
                exp_num = f"~{probe['expected_ms']:.0f}"
                rv.set_label(exp_num)
                ru.set_visible(True)
                cr_val.set_label(exp_num)
                cr_u.set_visible(True)
            else:
                rv.set_label("—")
                ru.set_visible(False)
                cr_val.set_label("—")
                cr_u.set_visible(False)
            self.ui["compact_relay_sub"].set_label(probe["decision"].lower() if probe else "")
            for w in (rv, cr_val):
                w.add_css_class("accent") if degraded else w.remove_css_class("accent")
            rs.set_label("Estimated via relay" if probe else "Probe to estimate")
            if probe and probe["fibre_med"] is not None and probe["expected_ms"] is not None:
                saved = probe["fibre_med"] - probe["expected_ms"]
                if saved >= 15:
                    d_txt, d_cls = f"−{saved:.0f} ms", "accent"
                elif degraded:
                    d_txt, d_cls = (probe.get("fibre_issue") or "UNSTABLE"), "warn"
                else:
                    d_txt, d_cls = "CLEAN", "accent"
                for pill in (dp, c_delta):
                    pill.set_label(d_txt)
                    pill.add_css_class(d_cls)
            else:
                for pill in (dp, c_delta):
                    pill.set_label("—")

        # 3-Hop Active Route Chain
        r_badge = self.ui["route_badge"]
        hops = self.ui["route_hops"]
        rc1, rc2, rc3 = self.ui["route_chips"]
        dest_lbl = "PoE EU" if g == "poe2" else "Valve"
        if st.status == "active":
            edge_lbl = st.edge_colo or "ALG"
            raw_rt = st.route or ("CF DO" if g == "poe2" else "TURN")
            m_hub = re.search(r"\(([A-Za-z0-9]+)\)", raw_rt)
            low_rt = raw_rt.lower()
            if "turn" in low_rt:
                hub_lbl = "TURN"
            elif "pin" in low_rt:
                hub_lbl = "SDR"
            else:
                hub_lbl = m_hub.group(1).upper() if m_hub else raw_rt.split()[0][:6]
            hop_labels = (edge_lbl, hub_lbl, dest_lbl)
            r_badge.set_label("LIVE" if g == "poe2" else "TUNNEL")
            r_badge.add_css_class("ok")
            chip_txts = [
                f"H3 {st.h3_wins}" if st.h3_wins else ("4× H3" if g == "poe2" else "Multi-TURN"),
                f"{st.rebinds} rebind" if st.rebinds == 1 else (f"{st.rebinds} rebinds" if st.rebinds else "2× WS"),
                f"{st.hedges} hedges" if st.hedges else "",
            ]
        elif g == "deadlock":
            m_key = self.cfg["deadlock_mode"]
            hop_labels = ("PC", {"auto": "TURN", "tunnel": "CF DO", "pin": "SDR"}[m_key], dest_lbl)
            r_badge.set_label({"auto": "AUTO", "tunnel": "TUNNEL", "pin": "PIN"}[m_key])
            r_badge.remove_css_class("ok")
            cs = ", ".join(probe.get("clean_sites", [])) if probe else ""
            chip_txts = [f"Clean: {cs}" if cs else "UDP", "SDR / TURN", ""]
        else:
            hop_labels = ("ALG", "EU Hub", dest_lbl)
            r_badge.set_label("H3-QUIC")
            r_badge.remove_css_class("ok")
            chip_txts = ["4× H3 down", "2× WS up", ""]

        for (hp, hd, hl), htxt in zip(hops, hop_labels):
            hl.set_label(htxt)
            for cls in ("on", "busy", "err"):
                hd.remove_css_class(cls)
            if st.status == "active":
                hp.add_css_class("live")
                hd.add_css_class("on")
            else:
                hp.remove_css_class("live")
        for chip, ctxt in zip((rc1, rc2, rc3), chip_txts):
            if ctxt:
                chip.set_label(ctxt)
                chip.set_visible(True)
            else:
                chip.set_visible(False)

        # Compact deck sub-row chips
        c_rt, c_s1, c_s2 = self.ui["compact_chips"]
        if st.status == "active":
            c_rt.set_label(_short_compact_route(g, st))
        elif g == "deadlock":
            c_rt.set_label({"auto": "TURN Auto", "tunnel": "CF Tunnel", "pin": "Valve Pin"}[self.cfg["deadlock_mode"]])
        else:
            c_rt.set_label("H3-QUIC")
        targs = (probe or {}).get("targets") or []
        for idx, chip in enumerate((c_s1, c_s2)):
            for cls in ("ok", "bad"):
                chip.remove_css_class(cls)
            if idx < len(targs):
                t = targs[idx]
                raw_name = t["name"].split()[0]
                code = SHORT_SERVER_CODES.get(raw_name, raw_name[:4].upper())
                chip.set_label(f"{code} {t['med']:.0f}")
                chip.add_css_class("ok" if t.get("ok") else "bad")
                chip.set_visible(True)
            else:
                chip.set_visible(False)

        # Matrix + Cairo Sparkline
        self._rebuild_matrix(g, probe)
        if self.graph is not None:
            hist = list(st.rtt_history)
            self.graph.update_data(
                hist,
                probe["fibre_med"] if probe else None,
                probe["fibre_p95"] if probe else None,
                probe["expected_ms"] if probe else None,
                probe["decision"] if probe else "UNKNOWN",
                st.status == "active",
                targets=targs,
                game=g,
            )
            if st.status == "active" and hist:
                self.ui["graph_title"].set_label("LIVE EU LATENCY")
                self.ui["graph_stat"].set_label(f"min {min(hist):.0f} · cur {hist[-1]:.0f} ms")
            elif probe and targs:
                self.ui["graph_title"].set_label("EU LATENCY SPREAD")
                if probe.get("fibre_p95"):
                    self.ui["graph_stat"].set_label(f"min–med–p95 · p95 tail {probe['fibre_p95']:.0f} ms")
                else:
                    self.ui["graph_stat"].set_label("min–med–p95")
            else:
                self.ui["graph_title"].set_label("LATENCY TIMELINE")
                self.ui["graph_stat"].set_label("—")

        # Sync all 3 Quota indicators (Topbar capsule, Dedicated Card, Compact Deck)
        live_qs = [r.state.quota_pct for r in self.relays.values() if r.is_running and r.state.quota_pct is not None]
        qd = read_quota_details()
        tq = read_turn_quota()
        disk_q = qd["total_pct"]
        if live_qs:
            q = max([*live_qs, *([disk_q] if disk_q is not None else [])])
        else:
            q = disk_q if disk_q is not None else st.quota_pct
        tql, tqb = self.ui["top_quota"]
        q_req, q_status, q_sub = self.ui["quota_card_meta"]
        q_turn_box, q_turn_val, q_turn_bar = self.ui["quota_turn"]
        cql, cqb = self.ui["compact_quota"]
        tqp = self.ui.get("top_quota_pill")
        qcb_box = self.ui.get("quota_card_box")
        if self.quota_gauge is not None:
            self.quota_gauge.update_pct(q)
        for cls in ("ok", "bad"):
            q_status.remove_css_class(cls)
        if qd["has_split"]:
            q_sub.set_label(f"PoE 2 {qd['poe2_pct']:.1f}% · DL {qd['deadlock_pct']:.1f}%")
        else:
            q_sub.set_label("Shared account · $0/mo")
        gb_str = f"{tq['gb']:.2f}" if tq["gb"] < 10.0 else f"{tq['gb']:.1f}"
        q_turn_box.set_visible(g == "deadlock")
        q_turn_val.set_label(f"~{gb_str} / 1,000 GB")
        q_turn_bar.set_fraction(max(0.04, tq["pct"] / 100.0) if tq["gb"] > 0 else 0.0)
        q_turn_bar.add_css_class("high") if tq["pct"] >= 80.0 else q_turn_bar.remove_css_class("high")
        if q is not None:
            frac = max(0.0, min(1.0, q / 100.0))
            mini_frac = max(0.10, frac) if q > 0.0 else 0.0
            is_high = q >= 80.0
            tql.set_label(f"CF {q:.1f}%")
            cql.set_label(f"CF {q:.1f}%")
            q_req.set_label(f"~{int(round(q * 1000)):,} / 100k")
            q_status.set_label("High usage" if is_high else "Healthy")
            q_status.add_css_class("bad" if is_high else "ok")
            tqb.set_fraction(mini_frac)
            cqb.set_fraction(mini_frac)
            for bar in (tqb, cqb):
                bar.add_css_class("high") if is_high else bar.remove_css_class("high")
            for box in (tqp, qcb_box):
                if box is not None:
                    box.add_css_class("high") if is_high else box.remove_css_class("high")
        else:
            tql.set_label("CF —")
            cql.set_label("CF —")
            q_req.set_label("Readable next run")
            q_status.set_label("Pending")
            for bar in (tqb, cqb):
                bar.set_fraction(0.0)
                bar.remove_css_class("high")
            for box in (tqp, qcb_box):
                if box is not None:
                    box.remove_css_class("high")
        if tqp is not None:
            tt_lines = [
                f"Shared Cloudflare Free: {q:.1f}% / 100k req/day"
                if q is not None
                else "Shared Cloudflare Free: Pending (100k req/day)"
            ]
            if qd["has_split"]:
                tt_lines.append(f"PoE 2: {qd['poe2_pct']:.1f}% · Deadlock: {qd['deadlock_pct']:.1f}%")
            tt_lines.append(f"ExpressTURN Monthly: ~{gb_str} / 1,000 GB")
            tqp.set_tooltip_text("\n".join(tt_lines))

        # Syntax-tinted console
        text = "\n".join(st.lines) if st.lines else (probe["raw"] if probe else "Ready.")
        self._render_console(text, is_live=(st.status == "active"))

    def _sync_tray(self) -> None:
        poe, dl = self.relays["poe2"], self.relays["deadlock"]
        parts = []
        if poe.state.status == "active":
            parts.append(f"PoE 2 ON ({_fmt_ms(poe.state.live_ms)})")
        if dl.state.status == "active":
            parts.append(f"Deadlock ON ({_fmt_ms(dl.state.live_ms)})")
        self.tray.update(
            poe_on=poe.state.status == "active",
            poe_busy=poe.is_busy,
            deadlock_on=dl.state.status == "active",
            deadlock_busy=dl.is_busy,
            probing=self.probing,
            visible=bool(self.win and self.win.is_visible()),
            tooltip=" · ".join(parts) if parts else "Gaming Relay — Ready",
        )

    def _open_logs_folder(self) -> None:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        try:
            Gio.AppInfo.launch_default_for_uri(LOG_DIR.as_uri(), None)
        except GLib.Error:
            pass

    # ---- Settings dialog
    def _open_settings(self) -> None:
        dlg = Adw.PreferencesDialog()
        dlg.add_css_class("gr-popup-dlg")
        dlg.set_title("Settings")
        page = Adw.PreferencesPage()
        dlg.add(page)

        gen = Adw.PreferencesGroup(title="General")
        close_row = Adw.ComboRow(title="Close Button Behavior", subtitle="When clicking the window × button")
        close_row.set_model(Gtk.StringList.new(["Minimize to system tray", "Quit & stop relays"]))
        close_row.set_selected(0 if self.cfg["close_action"] == "tray" else 1)

        def on_close(row, _ps) -> None:
            self.cfg["close_action"] = "tray" if row.get_selected() == 0 else "quit"
            save_config(self.cfg)

        close_row.connect("notify::selected", on_close)
        gen.add(close_row)

        auto_row = Adw.SwitchRow(title="Start in Tray on Login", subtitle="Launch silently when Hyprland starts")
        auto_row.set_active(bool(self.cfg["autostart"]))

        def on_auto(row, _ps) -> None:
            val = bool(row.get_active())
            self.cfg["autostart"] = val
            save_config(self.cfg)
            sync_autostart(val)

        auto_row.connect("notify::active", on_auto)
        gen.add(auto_row)

        alerts_row = Adw.SwitchRow(
            title="Smart Peak & Quota Alerts",
            subtitle="Notify on peak congestion, cooldown, or ≥80% CF quota",
        )
        alerts_row.set_active(bool(self.cfg.get("peak_alerts", True)))

        def on_alerts(row, _ps) -> None:
            self.cfg["peak_alerts"] = bool(row.get_active())
            save_config(self.cfg)

        alerts_row.connect("notify::active", on_alerts)
        gen.add(alerts_row)
        page.add(gen)

        app_grp = Adw.PreferencesGroup(title="Glass & Appearance")
        theme_row = Adw.ComboRow(
            title="Color Theme",
            subtitle="Match each game's wallpaper or follow Noctalia desktop",
        )
        theme_row.set_model(Gtk.StringList.new(["Game Ambient (Wallpaper)", "Noctalia Glass (Desktop)"]))
        theme_row.set_selected(0 if self.cfg.get("theme_mode", "ambient") == "ambient" else 1)

        def on_theme(row, _ps) -> None:
            self.cfg["theme_mode"] = "ambient" if row.get_selected() == 0 else "noctalia"
            save_config(self.cfg)
            self._apply_theme()

        theme_row.connect("notify::selected", on_theme)
        app_grp.add(theme_row)

        style_row = Adw.ComboRow(title="Glass Style", subtitle="Frosted glass card diffusion finish")
        style_row.set_model(Gtk.StringList.new(["Smoked Obsidian", "Airy Frost"]))
        style_row.set_selected(0 if self.cfg.get("glass_style", "smoked") == "smoked" else 1)

        def on_style(row, _ps) -> None:
            self.cfg["glass_style"] = "smoked" if row.get_selected() == 0 else "airy"
            save_config(self.cfg)
            self._reload_glass_css()

        style_row.connect("notify::selected", on_style)
        app_grp.add(style_row)

        glass_row = Adw.ActionRow(
            title="Glass Opacity",
            subtitle=f"{int(round(self.cfg['glass_opacity'] * 100))}% base opacity",
        )
        scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 45, 100, 1)
        scale.set_size_request(145, -1)
        scale.set_valign(Gtk.Align.CENTER)
        scale.set_value(int(round(self.cfg["glass_opacity"] * 100)))

        def on_glass(sc) -> None:
            pct = int(round(sc.get_value()))
            self.cfg["glass_opacity"] = pct / 100.0
            glass_row.set_subtitle(f"{pct}% base opacity")
            if self.ambient_bg is not None:
                self.ambient_bg.set_opacity_level(self.cfg["glass_opacity"])
            self._reload_glass_css()
            save_config(self.cfg)

        scale.connect("value-changed", on_glass)
        glass_row.add_suffix(scale)
        app_grp.add(glass_row)
        page.add(app_grp)

        wp_grp = Adw.PreferencesGroup(title="Game Wallpapers")
        for g in GAMES:
            cur = self.cfg["wallpapers"].get(g, "")
            alt_info = ALT_WALLPAPERS.get(g)

            def wp_label(val: str, ai=alt_info) -> str:
                if val in ("alt", "keyart") and ai:
                    return f"Preset ({ai[0]})"
                if val:
                    return Path(val).name
                return "Default"

            row = Adw.ActionRow(title=GAME_META[g]["name"], subtitle=wp_label(cur))
            reset_btn = Gtk.Button(label="Reset")
            reset_btn.set_valign(Gtk.Align.CENTER)
            reset_btn.set_sensitive(bool(cur))

            if alt_info and alt_info[1].is_file():
                alt_btn = Gtk.Button(label=alt_info[0])
                alt_btn.set_valign(Gtk.Align.CENTER)

                def make_alt(game=g, r=row, rb=reset_btn, lbl=alt_info[0]):
                    def on_alt(_b) -> None:
                        self.cfg["wallpapers"][game] = "alt"
                        save_config(self.cfg)
                        r.set_subtitle(f"Preset ({lbl})")
                        rb.set_sensitive(True)
                        self._apply_wallpaper()

                    return on_alt

                alt_btn.connect("clicked", make_alt())
                row.add_suffix(alt_btn)

            choose = Gtk.Button(label="Choose…")
            choose.set_valign(Gtk.Align.CENTER)

            def make_choose(game=g, r=row, rb=reset_btn):
                def on_click(_b) -> None:
                    fd = Gtk.FileDialog(title=f"Choose {GAME_META[game]['name']} Wallpaper")
                    flt = Gtk.FileFilter()
                    flt.set_name("Images")
                    for mime in ("image/png", "image/jpeg", "image/webp"):
                        flt.add_mime_type(mime)
                    flts = Gio.ListStore.new(Gtk.FileFilter)
                    flts.append(flt)
                    fd.set_filters(flts)

                    def on_picked(dialog, res) -> None:
                        try:
                            gf = dialog.open_finish(res)
                            path = gf.get_path() or ""
                            self.cfg["wallpapers"][game] = path
                            save_config(self.cfg)
                            r.set_subtitle(Path(path).name if path else "Default")
                            rb.set_sensitive(bool(path))
                            self._apply_wallpaper()
                        except GLib.Error:
                            pass

                    fd.open(self.win, None, on_picked)

                return on_click

            def make_reset(game=g, r=row, rb=reset_btn):
                def on_click(_b) -> None:
                    self.cfg["wallpapers"][game] = ""
                    save_config(self.cfg)
                    r.set_subtitle("Default")
                    rb.set_sensitive(False)
                    self._apply_wallpaper()

                return on_click

            choose.connect("clicked", make_choose())
            reset_btn.connect("clicked", make_reset())
            row.add_suffix(reset_btn)
            row.add_suffix(choose)
            wp_grp.add(row)
        page.add(wp_grp)

        auth_grp = Adw.PreferencesGroup(title="Authentication & Recovery")
        installed = is_polkit_installed()
        cmd = f"sudo {POLKIT_INSTALL}"
        auth_row = Adw.ActionRow(
            title="1-Click Polkit Rule",
            subtitle="Installed (1-click active)" if installed else f"Not installed — run: {cmd}",
        )
        if not installed:
            cp = Gtk.Button(label="Copy Command")
            cp.set_valign(Gtk.Align.CENTER)

            def copy_cmd(_b) -> None:
                disp = Gdk.Display.get_default()
                if disp:
                    disp.get_clipboard().set(cmd)
                cp.set_label("Copied")

            cp.connect("clicked", copy_cmd)
            auth_row.add_suffix(cp)
        auth_grp.add(auth_row)

        rec_row = Adw.ActionRow(
            title="Reset Network to Direct Fibre",
            subtitle="Clears any leftover nftables or TUN rules",
        )
        rec_btn = Gtk.Button(label="Reset Now")
        rec_btn.set_valign(Gtk.Align.CENTER)

        def on_reset_net(_b) -> None:
            rec_btn.set_sensitive(False)
            rec_row.set_subtitle("Cleaning rules…")
            for r in self.relays.values():
                if r.is_running:
                    r.stop()

            def done(ok: bool, msg: str) -> None:
                rec_btn.set_sensitive(True)
                rec_row.set_subtitle(msg if ok else f"Failed: {msg}")

            force_reset_fibre(done)

        rec_btn.connect("clicked", on_reset_net)
        rec_row.add_suffix(rec_btn)
        auth_grp.add(rec_row)
        page.add(auth_grp)

        dlg.present(self.win)


def main() -> int:
    app = GamingRelayApp()
    return app.run(sys.argv)


if __name__ == "__main__":
    raise SystemExit(main())
