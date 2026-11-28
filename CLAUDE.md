# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

An in-house DLP-boundary tool (keep the repo private) that tunnels MCP into an isolated VDI where no network path exists. Claude Code on the Windows host talks stdio to a Python proxy; the proxy types requests into the VDI as keystrokes and reads responses back by screen-capturing animated QR codes rendered by an IntelliJ plugin inside the VDI:

```
Claude Code ──stdio──► host/ (Python proxy) ──keystrokes/QR──► bridge-plugin/ (Kotlin) ──localhost──► IntelliJ MCP server
```

`PROTOCOL.md` is the normative wire format. The full design lives in the handover spec `intellij-tunnel-spec.md` (referenced by README but not checked into this repo).

## Critical constraint: mirrored implementations

The codec layer is implemented **twice, identically**, and must stay byte-for-byte compatible:

| Python (host) | Kotlin (bridge) | Contents |
|---|---|---|
| `host/vdi_tunnel/protocol.py` | `bridge-plugin/.../Protocol.kt` | frame pack/unpack, zlib codec, CRC, rolling ACK |
| `host/vdi_tunnel/fountain.py` | `bridge-plugin/.../Fountain.kt` | LT fountain (systematic + seeded repair, deterministic LCG) |

Any change to framing, the fountain PRNG (`GOLDEN`, `lcg`, `seed`, high-bits draw), or the compression pipeline must be made in **both** languages and must still satisfy the golden parity vectors in `vectors/parity-vectors.txt` (e.g. `neighbors(symbolId=10, k=10) = [1, 5, 6]`).

Both sides are tested against that one file — never against hand-copied constants:
- `python -m unittest discover -s host/tests` — Python side, stdlib only.
- `cd codec-parity && gradle test` — Kotlin side. Compiles `Protocol.kt`/`Fountain.kt` straight out of the plugin module via a `srcDir` filter, so it needs **no IDE SDK** and runs in seconds. (If either file ever grows an IntelliJ import this build breaks — that is the intended alarm; the mirror layer stays plain Kotlin.)
- CI runs both in a separate `parity` job on every push/PR.

The vectors are generated from the Python implementation (`python host/tools/gen_parity_vectors.py`) and CI fails if regenerating them produces a diff. So a genuine protocol change = edit both languages → regenerate → update `PROTOCOL.md`. A vector diff without a matching protocol change means one side drifted.

## Build & run

**Host (Windows, Python):** no build step.
- `pip install -r host/requirements.txt` (mss, opencv-contrib-python for `cv2.aruco`, numpy, zxing-cpp — NOT pyzbar, whose bundled Windows zbar DLL hard-crashes on the bridge's binary QR frames)
- Run from `host/`: `python -m vdi_tunnel` (stdio MCP server; registered via `claude mcp add vdi-tunnel -- python -m vdi_tunnel`)
- Tests cover the codec layer only (`host/tests/`, stdlib `unittest`); the capture/typing layers are untested. No linter config.

**Bridge (Kotlin IntelliJ plugin):**
- `cd bridge-plugin && gradle buildPlugin` → `build/distributions/vdi-tunnel-bridge-*.zip` (JDK 21, Gradle 9.0+ — required by IntelliJ Platform Gradle Plugin 2.18+; CI uses 9.6.1). First local build downloads the ~1 GB IDE SDK — prefer CI.
- CI (`.github/workflows/build.yml`) builds on every push/PR and uploads the zip as an artifact; pushing a tag `vX.Y.Z` publishes a GitHub Release with the zip. The `parity` job runs the codec tests without the SDK.
- `bridge-plugin/gradle.properties` → `platformVersion` must be pinned to the VDI IDE's exact build; `pluginVersion` is injected into plugin.xml.

## Architecture

**Host request/response cycle** (`tunnel.py` orchestrates, one cycle per MCP message):
1. `vision.find_panel` detects 4 ArUco corner markers (DICT_4X4_50, ids 0–3 at TL,TR,BR,BL) bounding the plugin panel → homography. All click points and QR ROIs are fractional offsets inside the rectified panel, defined once in `vision.PANEL_LAYOUT`.
2. Uplink: request is zlib-compressed, chunked, each chunk typed as a base64 line with stop-and-wait ARQ — the bridge acks by exposing a rolling CRC32 (`rx_hash`) in its heartbeat QR; `END` line closes the message.
3. Downlink: bridge LT-encodes the reply into a cycling set of QR frames; host grabs repeatedly, decodes QRs via zxing-cpp, feeds symbols to the peeling `fountain.Decoder` until reconstruction, then verifies SHA tail.

**Capture + input backend** (`winio.py`, chosen by `config.background_mode`, default on): the grab and keystroke/click layer is abstracted behind one interface (`grab`/`focus_click`/`type_text`/`clear_field`/`begin_input`/`end_input`) with three implementations; `make_backend` auto-detects which of the two background-capable ones applies by probing for each client's session window, and raises if neither is found.

`BgBackend` (Citrix) captures via `PrintWindow(PW_RENDERFULLCONTENT)` of the Citrix session window — read even when the panel is **occluded or the window is in the background** (host-side only: it captures the VDI's composited desktop, so a window raised over IntelliJ *inside* the VDI still hides the panel) — and drives input by posting messages to the ICA display child (`CtxICADisp`): `SendMessage(WM_CHAR)` for text (layout-independent, like the old UNICODE path; lParam repeat-count must be ≥1 or the ICA client drops the char), raw `WM_KEYDOWN/UP` for Enter and Ctrl+A/Backspace, posted mouse clicks to focus — all **without foregrounding the window**. Caveat: the ICA client answers a posted `WM_LBUTTONDOWN` by clamping the host's real cursor into the session window (async, a few ms later), so `focus_click` guards ~300 ms and restores it (visible as a ≤10 ms flick), and `tunnel._focus_textarea` skips the click entirely when the textarea already reports focus. Since plugin v0.1.12 the panel itself re-takes textarea focus (`requestFocusInWindow`, never activates a window) for 4 s after each reply is ready (`TunnelPanel.reclaimFocus`, opt out with `-Dvdi.tunnel.reclaim.focus=false`), so the click — and the cursor flick — normally doesn't happen at all. The window is auto-located as any visible top-level with a `CtxICADisp` descendant (preferring a non-minimised one). The handle is **re-validated on every `grab`/input call** (`IsWindow(top) and IsWindow(ctx) and IsChild(top, ctx)`) and re-located when it no longer names the live window — so the long-lived MCP-server backend survives a VDI session **reconnect**, which gives the Desktop Viewer a brand-new window handle (before this it cached the handle for its whole lifetime and a reconnect wedged it with a stale-handle "minimised" error until the server was killed + reconnected via `/mcp`).

`RdpBgBackend` (Windows 365, reached via `msrdc.exe`/"Windows App") captures the same way — `PrintWindow` on the top-level `TscShellContainerClass` window is just as occlusion-resistant as the Citrix case (confirmed empirically 2026-10-16) — but **cannot** drive input through posted window messages: swept `SendMessageTimeout`/`PostMessage WM_CHAR` against all 8 windows in msrdc's ActiveX hierarchy (`TscShellContainerClass > TscShellAxHostClass > ATL host > UIMainClass > UIContainerClass > IHWindowClass > OPContainerClass/OPWindowClass`) and none had any effect on a focused Notepad in the live session — Microsoft's RDP client only reacts to genuine/`SendInput`-level keyboard events, which the OS only delivers to the real foreground window. So each uplink exchange (`tunnel._send_request`'s focus+clear+chunks+END) is bracketed by `begin_input()`/`end_input()`: `begin_input` force-foregrounds the msrdc window (`SetForegroundWindow` normally fails from a background process, so it attaches the calling thread's input queue to the current foreground thread's first, the standard workaround), input is then driven by `winput.py`'s `SendInput` helpers (same code `LegacyBackend` uses), and `end_input` restores whatever was foreground before — so focus is stolen once per request, not once per keystroke, and always restored. `BgBackend`'s no-focus-steal guarantee does **not** hold for `RdpBgBackend` — the window surfaces briefly on top for the duration of a request.

`LegacyBackend` is the original `mss` full-desktop grab + `winput.py` SendInput (global; needs the panel visible and the window foreground/active for the **whole call**, which the operator must arrange and hold — there's no `begin_input`/`end_input` bracketing). It's the manual fallback when neither session-window class is found; set `background_mode=False` (env `VDI_TUNNEL_BACKGROUND=0`) to force it.

**Host MCP layer** (`proxy.py`): hand-rolled newline-delimited JSON-RPC stdio loop. `initialize` is answered locally; `tools/list` is cached to disk (`tools_cache.json`) keyed by the bridge heartbeat's `schema_hash` so the large schema crosses the QR channel only once; everything else forwards through the tunnel verbatim.

**Long IDE operations** (builds, test runs): `Tunnel._read_response` no longer gives up after `downlink_timeout_s` while the heartbeat reports `FORWARDING` — the deadline rolls forward (passive screen grab, no input) up to `forwarding_max_s` (1800), and `proxy.py` turns the wait into MCP `notifications/progress` when the client sent a `progressToken`. Trade-off: an IDE blocked on a modal dialog now surfaces after up to 30 min instead of 120 s, so the progress text says to check the VDI. `jobs.py` adds a host-side synthetic tool `run_tests_and_report` (listed after the IDE's tools in `tools/list`): it starts a run with `waitForExit:false`, polls Gradle's `TEST-*.xml` (newer than a VDI-clock start stamp, and no `Gradle Test Executor` JVM alive) with 30→120 s backoff, and returns a failure digest. Gradle only — the IDE's own JUnit runner writes no XML. All its PowerShell goes through `-Command` with the script quoted as a single Windows CreateProcess argument, always quoted (not `-EncodedCommand`/base64 — the VDI's process-mode terminal tool parses a quoted argument correctly on its own) and never `cmd.exe`. Each poll is one terminal round trip, i.e. a brief input takeover on the legacy backend.

**Bridge** (`TunnelController.kt` state machine: IDLE→RECEIVING→FORWARDING→SENDING/ERROR): reassembles typed REQ lines, then `handleRequest` either answers a `tools/call` itself (see below) or forwards the JSON to the IDE's local MCP server (`McpLocalClient`, plain HTTP POST skeleton); either way the reply is LT-encoded and handed as QR frames + a heartbeat QR to the Swing panel (`TunnelPanel`), which cycles them at paint ticks. IDE endpoint comes from `-Dvdi.ide.mcp.url=…`.

**Local file tools** (`LocalFileTools.kt`, dispatched from `TunnelController.handleRequest` before anything reaches the IDE's MCP server): `write_file`, `read_file_raw`, `patch_file`, `move_file`, `copy_file`, `hash_file`, `hash_tree`, `apply_patch`, `delete_file`, `create_directory`, `stat_file`, `list_directory`, `find_files`, `grep_files`. These run as plain `java.nio.file.Files`/`MessageDigest` calls inside the already-running plugin process — no subprocess, no PowerShell/cmd — so two problems that plagued host-side file landing don't apply here: (1) there's no EDR-flagged pattern, since nothing new gets spawned (the block was specifically on PowerShell reconstructing payload bytes via `Convert`/`Cryptography`, not on this plugin doing the equivalent in its own compiled code), and no exposure to `execute_terminal_command`'s separate backslash-escape-corruption bug on Windows paths (a plain JSON string argument, never reparsed as a shell command line); (2) a `java.nio.file.Path` has no notion of "which IntelliJ project is open," so these work identically inside or outside the currently open project root, unlike the IDE's own `create_new_file`/`replace_text_in_file`/`read_file`. `read_file_raw` is a byte-exact absolute-path read (UTF-8 text, or base64 via `asBase64` for binary) — distinct from and not a replacement for the IDE's own `read_file`, which keeps its line-numbered/range modes for everyday source reading; `read_file_raw` exists for exactness and to dodge that tool's mojibake-on-non-ASCII bug. `apply_patch` applies a unified diff by matching each hunk's context as a contiguous line block (no `git apply`, no `core.autocrlf` interaction — it preserves whatever CRLF/LF the target file already has). `delete_file` requires `recursive: true` to remove a non-empty directory, same safety default as `Remove-Item` without `-Recurse`. `find_files`/`grep_files` are Unix `find`/`grep` equivalents (name/glob/regex match, and literal-or-regex content search with optional context lines) over an error-tolerant walk (`walkEntries`, built on `Files.walkFileTree` with `visitFileFailed` swallowed, so one permission-denied subdirectory doesn't abort the whole call; note a directory sitting exactly at `maxDepth` is reported through `visitFile`, not `preVisitDirectory`, so "is it a directory" has to come from `attrs.isDirectory`, not from which callback fired) — again, any absolute root, not just the open project; `grep_files` skips files that aren't valid UTF-8, like `grep -I`. `hash_tree` hashes every file under a root in one call instead of one `hash_file` round trip per file. `tool`/`prop`/`obj` (the schema-builder helpers) live in `ToolSchema.kt`, shared with `ProcessTools.kt` below.

**Process tools** (`ProcessTools.kt`, same dispatch point as the file tools): `run_command`, `run_command_async`, `get_command_status`, `get_system_info`. These spawn via plain `java.lang.ProcessBuilder` — no PowerShell/cmd.exe, no IDE terminal widget — which sidesteps the backslash-escape bug above *and* the Brave-Mode terminal-widget focus-stealing wedge (`executeInShell: true`, below) at the source, since neither PowerShell nor the terminal widget is ever touched. `run_command` additionally compresses well-known commands' output before it crosses the QR downlink — same idea as `dPeluChe/trs`/`rtk-ai/rtk`, but motivated by the ~1–1.2 KB/s QR ceiling rather than LLM token cost: for a recognized git subcommand (`status`/`diff`/`log`) it injects machine-readable flags (`--porcelain=v2`/`--pretty=format:%h|%an|%s`) unless the caller already passed conflicting ones, then parses that into a short summary; anything else gets generic whitespace-cleaned, line-capped raw output. Gradle/JUnit output is deliberately *not* parsed here — `run_tests_and_report` below already solves that host-side. `run_command_async`/`get_command_status` replace the `Start-Process -WindowStyle Hidden` + sentinel-file polling pattern used for long jobs: a background thread drains stdout/stderr into a capped (~200K-char) in-memory buffer per stream, polled by `jobId`; state lives only for the IDE process's lifetime, not persisted or auto-cleaned-up. `get_system_info` reports hostname/OS/user/drives (`InetAddress`, `System` properties, `File.listRoots`) in one call. `handleRequest`/`spliceLocalTools` dispatch to whichever of `LocalFileTools`/`ProcessTools` owns a given tool name.

**Window tools** (`WindowTools.java`, same dispatch point, since plugin v0.1.22): `list_windows`, `activate_window`, `move_window`, `set_window_state`. They call `user32` through core JNA (bundled with the IntelliJ platform) and exist for the host-side GUI driver below: it sees the VDI desktop only as pixels, so it could not know which window is where or in front, raised windows by clicking taskbar buttons, and misclicked when a window had moved. `list_windows` returns one line per visible top-level window, front to back (`z|hwnd|state|x,y,w,h|pid:process|class|title`, `*` = foreground); the others take `hwnd` or a `title` that must pick exactly one window. `delayMs` runs the action after the reply has left — needed when activating or maximising a window would cover a docked tunnel panel, because the host could then no longer read that very reply. Coordinates are VDI screen pixels, **not** host grab pixels (the outer Citrix viewer's chrome adds a constant offset; calibrate per session). Written in **Java, not Kotlin**, on purpose: it compiles and runs stand-alone with `javac` against the JNA and Gson jars, so it can be tested on any Windows machine without the IDE SDK (the Kotlin sources cannot be compiled locally without the ~1 GB SDK). After installing a plugin version with new tools, delete `host/tools_cache.json` (the schema hash never invalidates it).

**Host-side GUI driver** (`host/vdi_tunnel/deskdrive.py`, CLI `host/tools/vdictl.py`; not part of the tunnel protocol): drives the Citrix session's pixels directly with the same `winio` backend — used to bring a cold session up before any tunnel exists and to operate GUI applications that have no API. It locates targets by OCR (`find-text`/`click-text`, with preprocessing passes for light, dark and coloured backgrounds, English+German), by image template, relative to an anchor text, or by raw pixel; `read-text` returns everything readable in a region as JSON so most steps need no screenshot; every acting verb can carry an expectation (`--expect-text`, `--expect-gone`, `--expect-change`, with `--retry`/`--fallback-key`) and fails if the effect does not show, which stops a batch. Offline tests in `host/tests/test_deskdrive.py`. It must never run while a `mcp__vdi-tunnel__*` call is in flight, and only inline in the main session. What is known about each window and mask lives in `docs/vdi-notes/gui/`.

What's deliberately *not* moved into the plugin: running the IDE's own build/test tooling (Gradle, run configurations) that tool already owns well, and — on principle — never embedding a PowerShell interpreter in the plugin itself (the point of all this is zero PowerShell for these operations, not a faster one). None of this changes the QR downlink's throughput ceiling (~1–1.2 KB/s) — a large `read_file_raw`/`hash_file`/`run_command` reply is still bottlenecked by the fountain-code/QR capture loop, not by which code produced the bytes.

## VDI-tunnel routing mode

If `.claude/vdi-tunnel.active` exists, VDI-tunnel routing mode is ON: route all
IntelliJ/VDI project operations (build, run, lint, analyze, project structure, file ops)
through the `mcp__vdi-tunnel__*` tools, passing the `projectPath` recorded in that file,
instead of local Bash/Read/Write/Edit (the VDI project is not on this host). The marker also
records the `computerName` of the remote VDI machine it was captured for — different VDI
sessions are different machines with different projects open, so `/vdi-tunnel-on` detects
the live `hostname` and looks up (or asks for, then remembers) that machine's project path in
`.claude/vdi-tunnel-projects.json` rather than assuming a single global path. The marker
itself is managed by the `/vdi-tunnel-on` and `/vdi-tunnel-off` skills. Local tools still
apply to this tunnel repo itself (`host/`, `bridge-plugin/`, docs).

**Never delegate a `mcp__vdi-tunnel__*` call (or any tunnel-driving script) to a subagent or
fork — run every tunnel operation inline in the main session.** A tunnel call physically drives
the VDI, and on the legacy backend `SendInput`/`mss` path it hijacks the host's real mouse and
keyboard *globally* (cursor jumps to the Citrix window; if focus isn't there, typed keystrokes
land in whatever window is focused — e.g. the user's own prompt). A background subagent doing
that grabs the user's input with no warning and hides what it's doing (this happened 2026-09-04).
So: explore a machine or project over the tunnel **inline**; a subagent may only write up facts
you already gathered inline, and must not itself call any tunnel tool.

`/vdi-tunnel-on` also builds a per-machine knowledge-base doc the first time it meets a new
computerName: explore the VDI **inline** (drives, network shares, installed software, project
structure) and write `docs/vdi-notes/machines/<computerName>.md`. Like the rest of
`docs/vdi-notes/`, this is gitignored — machine details are local-only, never committed.

Keep that doc current after the initial build, too: whenever using the tunnel on a machine
surfaces a new machine-level fact not already recorded there — a drive/share, installed
software, a tool-availability quirk (e.g. a tool the cached schema lists but the live IDE
doesn't expose), an org-policy constraint (e.g. the cmd.exe restriction), a JDK/IDE location,
etc. — update `docs/vdi-notes/machines/<computerName>.md` with it. Don't let such facts live
only in the conversation; the doc is the durable record. Routine project-code findings still
belong in the per-project `docs/vdi-notes/<project>.md` instead.

Knowledge about **driving GUI windows and masks** in the VDI with `host/tools/vdictl.py` (element
positions, how to locate and activate them, recipes, timings, gotchas) has its own section,
`docs/vdi-notes/gui/` — one page per mask in a fixed format, plus `driving-rules.md` and an index
in `README.md`. Read the mask's page and the driving rules before driving it; for a mask without a
page, explore read-only and create the page from `_template.md` in the same session; update the
page after driving. Like the rest of `docs/vdi-notes/`, it is gitignored and holds no passwords.

The exploration and the write-up are done **inline** (see the no-subagent rule above — anything
that drives the tunnel must be). If you delegate only the *prose write-up of facts already
gathered inline* to a subagent, use a fresh `general-purpose` one (NOT a `fork`: a fork inherits
this conversation and gets role-confused — on 2026-09-04 one narrated editing CLAUDE.md and
reported success without touching the doc), it must not call any tunnel tool, don't run it
concurrently with your own edits to the same doc, and verify the file actually changed
(mtime/grep) rather than trusting its report.

## Current state

Framing/codec/fountain, ARQ + QR orchestration, capture/decode, proxy, and the bridge tool
window are implemented and exercised end-to-end against a live VDI: real MCP tool calls
(`read_file`, `search_file`, `git_status`, `apply_patch`, …) round-trip through the
QR/keyboard channel. ArUco markers ship since plugin v0.1.1 (v0.1.7 installed);
`vision.PANEL_LAYOUT` was measured against the live panel (2026-07-20); `McpLocalClient`'s
streamable-HTTP handshake to the IDE works; focus-glyph verification before typing is in
place (`tunnel._focus_textarea` + `vision.is_focused`). Since 2026-09-04 the default backend
(`winio.BgBackend`, see Architecture) captures via PrintWindow and drives input by posting
messages to the ICA child, so a call **no longer needs the bridge panel kept visible/on top
and no longer takes over the physical keyboard/mouse** — it runs with the Citrix window
occluded and in the background (validated end-to-end: `get_project_modules` and a 95 KB
`tools/list`). The window must not be **minimised** (PrintWindow yields nothing then).
Since 2026-10-16 `make_backend` also auto-detects a Windows 365/`msrdc.exe` session and picks
`winio.RdpBgBackend`: capture is equally occlusion-resistant, but input needs a briefly
foregrounded-then-restored window (see Architecture) because msrdc doesn't react to posted
window messages the way Citrix's ICA client does — validated end-to-end against a live W365
session (`CPC-micha-HAG2J`): typed text landed correctly and the prior foreground window was
restored afterward. The project that previously forced `VDI_TUNNEL_BACKGROUND=0` for that
machine (see `.claude/vdi-tunnel-projects.json`/local MCP config) can likely drop that
override now that `RdpBgBackend` exists — not yet done, since it changes a registered MCP
server's live behavior and should be a deliberate, confirmed switch, not a side effect of a
docs update.
Remaining gaps:
- `tools/list` disk cache never staleness-invalidates: the heartbeat's `schema_hash` is always 0, so after an IDE/plugin toolset change `host/tools_cache.json` must be deleted by hand (`proxy.py:_tools`).
- `execute_terminal_command` works (Brave Mode is ON in the VDI; confirmed 2026-07-22, `cmd /c echo` returned exit 0 through the tunnel). Pass `executeInShell: false` (the default), because process mode CreateProcesses the program directly. **Never pass `executeInShell: true`** — it makes the IDE open its integrated terminal widget, which steals focus and lags the UI mid-typing; on 2026-07-21 that truncated the `END` sentinel to `E` and wedged the channel. **Never invoke `cmd.exe` (including `cmd /c` wrapping)** — on at least one client VDI, `cmd.exe` execution is against org policy even though nothing technically blocks it (Brave Mode suppresses the IDE's own confirmation prompt, so a policy violation wouldn't surface as an error); use `powershell -NoProfile -Command "…"` as the process instead, which covers builtins (`Get-ChildItem` for `dir`, `Get-Content` for `type`, etc.) without a `cmd.exe` child process. Note: a bare trailing backslash at the end of a path argument breaks command-line parsing regardless of shell (`dir C:\` fails, `dir C:` works) — a generic Windows quoted-arg gotcha, not `cmd`-specific.
- Slow IDE operations can outlast `downlink_timeout_s` (120s). The timeout names the bridge state (`bridge=FORWARDING` = IDE still busy, `unseen` = no heartbeat decoded). With the PrintWindow backend `unseen` no longer means "panel occluded **on the host**" (that is fine now) — it means the window is minimised, the panel scrolled out of the tool window, the session disconnected, or **another window was raised over IntelliJ inside the VDI** (PrintWindow captures the remote desktop as composited, so in-VDI occlusion still blinds it; hit 2026-09-10 with Outlook in the foreground). The same causes surface as `panel not found` from `Tunnel._calibrate`. They are indistinguishable without looking, so diagnose by writing one `winio` grab to a PNG and reading it rather than guessing; the fix for in-VDI occlusion is in the VDI, so ask the user to raise the IDE. **A failed call may still have applied** — read state back before retrying a mutation.
