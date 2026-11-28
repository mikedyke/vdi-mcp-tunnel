package com.vditunnel.bridge;

import com.google.gson.JsonArray;
import com.google.gson.JsonElement;
import com.google.gson.JsonObject;
import com.sun.jna.Native;
import com.sun.jna.Pointer;
import com.sun.jna.ptr.IntByReference;
import com.sun.jna.win32.StdCallLibrary;

import java.util.ArrayList;
import java.util.List;
import java.util.Locale;
import java.util.Set;

/**
 * Top-level window control on the VDI desktop, in the plugin process: list the windows with
 * their rectangles, bring one to the front, move/resize it, maximise/minimise/restore it.
 *
 * Why it exists: the host-side GUI driver (host/vdi_tunnel/deskdrive.py) sees the remote desktop
 * only as pixels. It cannot know which window is where or which one is in front, so it raised
 * windows by clicking taskbar buttons and reused pixel positions that were stale once a window
 * had moved (three misclicks on 2026-11-28). These tools give it exact geometry and a
 * deterministic "bring to front" instead.
 *
 * Plain Java + core JNA (bundled with the IntelliJ platform), calling user32 directly. Java
 * rather than Kotlin so it can be compiled and run stand-alone against the JNA and Gson jars,
 * without the IDE SDK. No PowerShell, no subprocess.
 *
 * Coordinates are screen pixels of the VDI desktop. They are NOT the host's grab coordinates:
 * the host captures the outer Citrix viewer window, whose title bar and any nested viewer chrome
 * shift everything by a constant offset. Calibrate once per session (a window's rect here vs. the
 * position the host's OCR finds its title at).
 */
public final class WindowTools {
    private WindowTools() {}

    public static final Set<String> NAMES =
            Set.of("list_windows", "activate_window", "move_window", "set_window_state");

    public static String call(String name, JsonObject args) {
        requireWindows();
        switch (name) {
            case "list_windows": return listWindows(args);
            case "activate_window": return later(args, "activate", () -> activate(resolve(args)));
            case "move_window": {
                Win w = resolve(args);
                return later(args, "move", () -> move(w, args));
            }
            case "set_window_state": {
                Win w = resolve(args);
                String state = str(args, "state");
                stateCommand(state);   // validate before scheduling
                return later(args, state, () -> setState(w, state));
            }
            default: throw new IllegalArgumentException("unknown local tool: " + name);
        }
    }

    // ---- user32 / kernel32, loaded on first use so the class itself loads on any OS ----

    interface U32 extends StdCallLibrary {
        interface EnumProc extends StdCallCallback {
            boolean callback(Pointer hwnd, Pointer data);
        }

        boolean EnumWindows(EnumProc cb, Pointer data);
        boolean IsWindow(Pointer hwnd);
        boolean IsWindowVisible(Pointer hwnd);
        boolean IsIconic(Pointer hwnd);
        boolean IsZoomed(Pointer hwnd);
        int GetWindowTextW(Pointer hwnd, char[] buf, int max);
        int GetClassNameW(Pointer hwnd, char[] buf, int max);
        boolean GetWindowRect(Pointer hwnd, int[] rect);
        int GetWindowThreadProcessId(Pointer hwnd, IntByReference pid);
        Pointer GetForegroundWindow();
        boolean SetForegroundWindow(Pointer hwnd);
        boolean BringWindowToTop(Pointer hwnd);
        boolean ShowWindow(Pointer hwnd, int cmd);
        boolean MoveWindow(Pointer hwnd, int x, int y, int w, int h, boolean repaint);
        boolean AttachThreadInput(int idAttach, int idAttachTo, boolean attach);
    }

    interface K32 extends StdCallLibrary {
        int GetCurrentThreadId();
    }

    private static final class Lib {
        static final U32 U = Native.load("user32", U32.class);
        static final K32 K = Native.load("kernel32", K32.class);
    }

    private static final int SW_MAXIMIZE = 3, SW_MINIMIZE = 6, SW_RESTORE = 9;

    private static void requireWindows() {
        if (!System.getProperty("os.name", "").toLowerCase(Locale.ROOT).contains("win")) {
            throw new IllegalStateException("window tools need Windows (user32)");
        }
    }

    // ---- model ----

    static final class Win {
        final Pointer hwnd;
        final String title;
        final String cls;
        final int pid;
        final int z;

        Win(Pointer hwnd, String title, String cls, int pid, int z) {
            this.hwnd = hwnd; this.title = title; this.cls = cls; this.pid = pid; this.z = z;
        }

        long id() { return Pointer.nativeValue(hwnd); }

        String state() {
            if (Lib.U.IsIconic(hwnd)) return "min";
            return Lib.U.IsZoomed(hwnd) ? "max" : "normal";
        }

        int[] rect() {
            int[] r = new int[4];
            Lib.U.GetWindowRect(hwnd, r);
            return new int[]{r[0], r[1], r[2] - r[0], r[3] - r[1]};   // x, y, w, h
        }

        String describe() {
            int[] r = rect();
            return "hwnd=" + id() + " state=" + state() + " rect=" + r[0] + "," + r[1] + "," + r[2] + "," + r[3]
                    + " title=" + title;
        }
    }

    private static String text(Pointer hwnd, boolean className) {
        char[] buf = new char[512];
        int n = className ? Lib.U.GetClassNameW(hwnd, buf, buf.length) : Lib.U.GetWindowTextW(hwnd, buf, buf.length);
        return n <= 0 ? "" : new String(buf, 0, n);
    }

    /** Visible top-level windows, front to back (EnumWindows order is the z-order). */
    static List<Win> enumerate(boolean includeUntitled) {
        List<Win> out = new ArrayList<>();
        U32.EnumProc cb = new U32.EnumProc() {
            @Override
            public boolean callback(Pointer hwnd, Pointer data) {
                if (!Lib.U.IsWindowVisible(hwnd)) return true;
                String title = text(hwnd, false);
                if (title.isEmpty() && !includeUntitled) return true;
                IntByReference pid = new IntByReference();
                Lib.U.GetWindowThreadProcessId(hwnd, pid);
                out.add(new Win(hwnd, title, text(hwnd, true), pid.getValue(), out.size()));
                return true;
            }
        };
        Lib.U.EnumWindows(cb, null);
        return out;
    }

    private static String processName(int pid) {
        try {
            return ProcessHandle.of(pid).flatMap(p -> p.info().command())
                    .map(c -> c.substring(Math.max(c.lastIndexOf('\\'), c.lastIndexOf('/')) + 1))
                    .orElse("?");
        } catch (RuntimeException e) {
            return "?";
        }
    }

    // ---- list_windows ----

    private static String listWindows(JsonObject args) {
        String filter = strOrNull(args, "titleContains");
        boolean includeUntitled = boolOr(args, "includeUntitled", false);
        int max = intOr(args, "maxWindows", 60);
        Pointer fg = Lib.U.GetForegroundWindow();
        long fgId = fg == null ? 0 : Pointer.nativeValue(fg);

        StringBuilder sb = new StringBuilder();
        sb.append("# z|hwnd|state|x,y,w,h|pid:process|class|title   (* = foreground; front to back)\n");
        int shown = 0, total = 0;
        for (Win w : enumerate(includeUntitled)) {
            if (filter != null && !w.title.toLowerCase(Locale.ROOT).contains(filter.toLowerCase(Locale.ROOT))) continue;
            total++;
            if (shown >= max) continue;
            int[] r = w.rect();
            sb.append(w.id() == fgId ? "*" : "").append(w.z).append('|').append(w.id()).append('|').append(w.state())
              .append('|').append(r[0]).append(',').append(r[1]).append(',').append(r[2]).append(',').append(r[3])
              .append('|').append(w.pid).append(':').append(processName(w.pid))
              .append('|').append(w.cls).append('|').append(w.title).append('\n');
            shown++;
        }
        if (total > shown) sb.append("... ").append(total - shown).append(" more (raise maxWindows or filter)\n");
        if (total == 0) sb.append("(no matching windows)\n");
        return sb.toString().trim();
    }

    // ---- target resolution: hwnd, or a title that picks exactly one window ----

    private static Win resolve(JsonObject args) {
        JsonElement h = args.get("hwnd");
        String title = strOrNull(args, "title");
        if (h != null && h.isJsonPrimitive()) {
            long id = h.getAsLong();
            Pointer p = new Pointer(id);
            if (!Lib.U.IsWindow(p)) throw new IllegalArgumentException("no such window: hwnd=" + id);
            IntByReference pid = new IntByReference();
            Lib.U.GetWindowThreadProcessId(p, pid);
            return new Win(p, text(p, false), text(p, true), pid.getValue(), -1);
        }
        if (title == null || title.isBlank()) throw new IllegalArgumentException("give hwnd or title");
        String needle = title.toLowerCase(Locale.ROOT);
        List<Win> exact = new ArrayList<>(), partial = new ArrayList<>();
        for (Win w : enumerate(false)) {
            String t = w.title.toLowerCase(Locale.ROOT);
            if (t.equals(needle)) exact.add(w);
            else if (t.contains(needle)) partial.add(w);
        }
        List<Win> hits = exact.isEmpty() ? partial : exact;
        if (hits.isEmpty()) throw new IllegalArgumentException("no visible window with title containing: " + title);
        if (hits.size() > 1) {
            StringBuilder sb = new StringBuilder("title is ambiguous (" + hits.size() + " windows) -- use hwnd:");
            for (Win w : hits) sb.append("\n  ").append(w.id()).append("  ").append(w.title);
            throw new IllegalArgumentException(sb.toString());
        }
        return hits.get(0);
    }

    // ---- actions ----

    private static String activate(Win w) {
        if (Lib.U.IsIconic(w.hwnd)) Lib.U.ShowWindow(w.hwnd, SW_RESTORE);
        // SetForegroundWindow is refused unless the caller owns the foreground; attaching our
        // input queue to the current foreground thread's makes the request count as its own.
        Pointer fg = Lib.U.GetForegroundWindow();
        int cur = Lib.K.GetCurrentThreadId();
        int fgTid = fg == null ? 0 : Lib.U.GetWindowThreadProcessId(fg, null);
        boolean attached = fgTid != 0 && fgTid != cur && Lib.U.AttachThreadInput(cur, fgTid, true);
        try {
            Lib.U.BringWindowToTop(w.hwnd);
            Lib.U.SetForegroundWindow(w.hwnd);
        } finally {
            if (attached) Lib.U.AttachThreadInput(cur, fgTid, false);
        }
        Pointer now = Lib.U.GetForegroundWindow();
        boolean ok = now != null && Pointer.nativeValue(now) == w.id();
        return (ok ? "activated: " : "requested, but the foreground window is now '"
                + (now == null ? "" : text(now, false)) + "' -- target: ") + w.describe();
    }

    private static String move(Win w, JsonObject args) {
        if (Lib.U.IsIconic(w.hwnd) || Lib.U.IsZoomed(w.hwnd)) Lib.U.ShowWindow(w.hwnd, SW_RESTORE);
        int[] r = w.rect();
        int x = intOr(args, "x", r[0]), y = intOr(args, "y", r[1]);
        int width = intOr(args, "width", r[2]), height = intOr(args, "height", r[3]);
        if (width < 50 || height < 30) throw new IllegalArgumentException("width/height too small");
        if (!Lib.U.MoveWindow(w.hwnd, x, y, width, height, true)) {
            throw new IllegalStateException("MoveWindow refused for " + w.describe());
        }
        return "moved: " + w.describe();
    }

    private static int stateCommand(String state) {
        switch (state.toLowerCase(Locale.ROOT)) {
            case "maximize": case "maximise": case "max": return SW_MAXIMIZE;
            case "minimize": case "minimise": case "min": return SW_MINIMIZE;
            case "restore": case "normal": return SW_RESTORE;
            default: throw new IllegalArgumentException("state must be maximize, minimize or restore");
        }
    }

    private static String setState(Win w, String state) {
        Lib.U.ShowWindow(w.hwnd, stateCommand(state));
        return "state set: " + w.describe();
    }

    /** Run now and return the outcome, or -- with delayMs -- after the reply has gone out.
     *  The delay matters when the action would cover the tunnel panel (activating or maximising
     *  a window over a docked panel): done synchronously, the host could no longer read this
     *  very reply off the screen. */
    private static String later(JsonObject args, String what, java.util.function.Supplier<String> action) {
        int delay = intOr(args, "delayMs", 0);
        if (delay <= 0) return action.get();
        Thread t = new Thread(() -> {
            try {
                Thread.sleep(delay);
                action.get();
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
            } catch (RuntimeException ignored) {
                // nothing to report to: the reply left before the action ran
            }
        }, "vdi-tunnel-window-" + what);
        t.setDaemon(true);
        t.start();
        return "scheduled in " + delay + " ms: " + what + " (verify with list_windows)";
    }

    // ---- arg helpers ----

    private static String str(JsonObject args, String key) {
        String v = strOrNull(args, key);
        if (v == null) throw new IllegalArgumentException("missing argument: " + key);
        return v;
    }

    private static String strOrNull(JsonObject args, String key) {
        JsonElement e = args.get(key);
        return e != null && e.isJsonPrimitive() ? e.getAsString() : null;
    }

    private static int intOr(JsonObject args, String key, int dflt) {
        JsonElement e = args.get(key);
        return e != null && e.isJsonPrimitive() ? e.getAsInt() : dflt;
    }

    private static boolean boolOr(JsonObject args, String key, boolean dflt) {
        JsonElement e = args.get(key);
        return e != null && e.isJsonPrimitive() ? e.getAsBoolean() : dflt;
    }

    // ---- tools/list schema ----

    private static JsonObject prop(String type, String description) {
        JsonObject p = new JsonObject();
        p.addProperty("type", type);
        p.addProperty("description", description);
        return p;
    }

    private static JsonObject tool(String name, String description, JsonObject properties, String... required) {
        JsonObject t = new JsonObject();
        t.addProperty("name", name);
        t.addProperty("description", description);
        JsonObject schema = new JsonObject();
        schema.addProperty("type", "object");
        schema.add("properties", properties);
        JsonArray req = new JsonArray();
        for (String r : required) req.add(r);
        schema.add("required", req);
        t.add("inputSchema", schema);
        return t;
    }

    private static JsonObject target() {
        JsonObject o = new JsonObject();
        o.add("hwnd", prop("integer", "Window handle from list_windows. Preferred: unambiguous."));
        o.add("title", prop("string", "Instead of hwnd: window title or a part of it (case-insensitive). "
                + "An exact title wins; otherwise it must match exactly one window."));
        o.add("delayMs", prop("integer", "Do it this many ms after replying instead of now (reply is then just "
                + "'scheduled'). Use when the action would cover the tunnel panel. Default 0."));
        return o;
    }

    public static List<JsonObject> toolDefinitions() {
        JsonObject listProps = new JsonObject();
        listProps.add("titleContains", prop("string", "Only windows whose title contains this (case-insensitive)."));
        listProps.add("includeUntitled", prop("boolean", "Also list visible windows without a title. Default false."));
        listProps.add("maxWindows", prop("integer", "Cap on listed windows. Default 60."));

        JsonObject moveProps = target();
        moveProps.add("x", prop("integer", "New left edge in VDI screen pixels. Default: unchanged."));
        moveProps.add("y", prop("integer", "New top edge. Default: unchanged."));
        moveProps.add("width", prop("integer", "New width. Default: unchanged."));
        moveProps.add("height", prop("integer", "New height. Default: unchanged."));

        JsonObject stateProps = target();
        stateProps.add("state", prop("string", "maximize, minimize or restore."));

        List<JsonObject> out = new ArrayList<>();
        out.add(tool("list_windows",
                "Lists the visible top-level windows of the VDI desktop, front to back, one line each: "
                        + "z|hwnd|state|x,y,w,h|pid:process|class|title, the foreground window marked with *. "
                        + "State is normal, max or min. Coordinates are VDI screen pixels (not host grab "
                        + "coordinates). Read-only; runs in the plugin via user32, no subprocess.",
                listProps));
        out.add(tool("activate_window",
                "Brings a window to the front (restoring it first if minimised) and reports whether it "
                        + "really became the foreground window. Replaces clicking a taskbar button. Note: a "
                        + "window raised over IntelliJ can hide a docked tunnel panel -- see delayMs.",
                target()));
        out.add(tool("move_window",
                "Moves and/or resizes a window (un-maximising it first). Omitted values stay as they are. "
                        + "Returns the resulting rectangle.",
                moveProps));
        out.add(tool("set_window_state",
                "Maximises, minimises or restores a window. Do not minimise the IDE window that hosts the "
                        + "tunnel panel.",
                stateProps, "state"));
        return out;
    }
}
