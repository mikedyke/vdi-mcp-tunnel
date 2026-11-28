import os
from dataclasses import dataclass

@dataclass
class Config:
    # --- IDE MCP endpoint is reached by the BRIDGE (inside the VDI), not the host. ---
    # --- Transport / codec ---
    symbol_size: int = 692          # source-block size = repair-symbol size (bytes).
                                    # Downlink no longer depends on this: the decoder uses
                                    # len(symbol) from the frame, so a bridge with a different
                                    # symbolSize still decodes. Kept as documentation of the
                                    # current bridge value (and for encode-side tooling).
    frame_payload: int = 200        # max compressed bytes per uplink chunk
    dmax: int = 8                   # max LT repair degree
    # --- QR / capture (host decode auto-detects version/ECC; these document the bridge) ---
    qr_version: int = 18            # V18 byte-mode holds a 692B symbol + 24B header at ECC L
    qr_ecc: str = "L"               # raised from M 2026-09-11: +35% payload, same geometry
    module_min_px: int = 3
    downlink_fps: int = 6           # documents the bridge Timer(1000/6); the read loop grabs
                                    # as fast as it can rather than pacing off this
    downlink_timeout_s: int = 120   # large replies span many cycled QR frames
    forwarding_max_s: int = 1800    # while the heartbeat says FORWARDING (IDE still working on
                                    #   the request) the downlink deadline keeps rolling forward
                                    #   up to this hard cap, so slow IDE calls (builds, test runs)
                                    #   report back instead of timing out at downlink_timeout_s
    settle_stable_frames: int = 2   # identical grabs before decoding
    # --- Heartbeat / ARQ ---
    heartbeat_timeout_ms: int = 3000
    arq_max_retries: int = 5
    key_interval_ms: int = 12       # inter-key delay; tune to session lag
    ack_timeout_ms: int = 1500
    # --- Capture / input backend ---
    background_mode: bool = os.environ.get("VDI_TUNNEL_BACKGROUND", "1") != "0"
                                     # True: occlusion-resistant PrintWindow capture, auto-picking
                                     #   BgBackend (Citrix: posted messages, never steals focus/
                                     #   cursor) or RdpBgBackend (Windows 365/msrdc: SendInput
                                     #   through a briefly-foregrounded-then-restored window --
                                     #   msrdc.exe doesn't react to posted window messages, see
                                     #   winio.py's module docstring). False: legacy mss grab +
                                     #   SendInput, needing the window kept foreground/active by
                                     #   the operator for the whole call (set VDI_TUNNEL_BACKGROUND=0
                                     #   as a manual fallback if neither auto-detected backend works).
    ica_window_title_substr: str = ""  # optional filter to pick the right session window when
                                     #   several are open (matched against the title, case-
                                     #   insensitive; applies to both Citrix and RDP detection).
                                     #   Empty = first visible window of the right class.
    # --- MCP proxy ---
    tools_cache_path: str = "tools_cache.json"

    MAGIC_DOWN = 0x5644
    MAGIC_UP = 0x4344
    VERSION = 1
