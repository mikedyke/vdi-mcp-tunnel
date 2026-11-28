"""CLI for the free-form Citrix desktop driver (vdi_tunnel.deskdrive).

Run from anywhere; it puts host/ on sys.path so `vdi_tunnel` imports. Drives the live Citrix
session: bringing the environment up before the QR tunnel exists, and operating GUI masks.

Read the screen (no image needed):
    python tools/vdictl.py read-text [--region x,y,w,h] [--prep auto|multi|plain|invert|adaptive]
    python tools/vdictl.py find-text "Sign in" [--region ...] [--limit 5]
    python tools/vdictl.py find-template icon.png [--region ...] [--threshold 0.72]
    python tools/vdictl.py shot OUT.png [--region x,y,w,h] [--scale 0.5]

Act (locate by text / template / anchor-relative / raw pixel):
    python tools/vdictl.py click-text "Sign in" [--region ...] [--index 0] [--dbl] [--dx 0 --dy 0]
    python tools/vdictl.py click-template icon.png [--dbl]
    python tools/vdictl.py click X Y [--anchor "Password"]     # with --anchor: X Y are offsets
    python tools/vdictl.py dblclick X Y [--anchor ...]         #   from the anchor text's top-left
    python tools/vdictl.py type "txt" | key tab | combo ctrl+a | clear | pw

Verify an action's effect (any acting verb takes these; the command fails if it is missing):
    --expect-text "Select Item"     text that must appear
    --expect-gone "Loading"            text that must disappear
    --expect-change x,y,w,h            region that must look different afterwards
    --expect-region x,y,w,h            where to look for the texts (default: whole window)
    --expect-timeout 5 --retry 1 --fallback-key space
  e.g. a Swing chooser button that a click may only focus:
    python tools/vdictl.py click 1200 300 --expect-text "Select Item" --retry 1 --fallback-key space

Wait:
    python tools/vdictl.py wait-text "Dashboard" [--timeout 20]
    python tools/vdictl.py wait-gone "Loading" [--timeout 300]
    python tools/vdictl.py wait-change --region x,y,w,h [--timeout 20] [--min-fraction 0.005]

Fast (many actions, ONE process = one import + one window-find; stops at the first failure):
    python tools/vdictl.py batch actions.json      # or: - for stdin

batch actions.json is a JSON list of {"op":..., ...}; ops mirror the verbs above with underscores,
and the expectation goes in an "expect" object:
    [{"op":"click","x":1200,"y":300,
      "expect":{"text":"Select Item","retry":1,"fallback_key":"space"}},
     {"op":"type","text":"abc"},
     {"op":"read_text","region":[970,560,540,250]}]
Password in batch: {"op":"pw"} reads $VDI_PW. Never put the password in the file or argv.

Never run concurrently with the vdi-tunnel MCP server issuing input. Inline, main session only.
"""
import os
import sys
import json
import time
import argparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from vdi_tunnel.deskdrive import Desk  # noqa: E402


def _region(s):
    if not s:
        return None
    if isinstance(s, (list, tuple)):
        return tuple(int(v) for v in s)
    return tuple(int(v) for v in s.split(","))


def _pw():
    pw = os.environ.get("VDI_PW")
    if not pw:
        raise SystemExit("VDI_PW env not set")
    return pw


def _expect(a):
    """The action's expectation as deskdrive.with_expect wants it, or None."""
    e = a.get("expect")
    if not e:
        return None
    e = dict(e)
    for k in ("region", "change"):
        if e.get(k):
            e[k] = _region(e[k])
    return e


def _text_opts(a):
    return {"upscale": a.get("upscale", 2.0), "lang": a.get("lang"), "prep": a.get("prep", "auto")}


def run_op(d, a):
    """Execute one action dict; returns a JSON-able result."""
    op = a["op"]
    exp = _expect(a)

    def done(result, seen):
        if seen is not None:
            result["expect"] = seen
        return result

    if op == "shot":
        path, size = d.shot(a["out"], region=_region(a.get("region")), scale=a.get("scale", 1.0))
        return {"op": op, "saved": path, "full_size": size}
    if op == "window":
        return {"op": op, **d.window()}
    if op in ("click", "dblclick"):
        x, y = d.resolve(a["x"], a["y"], a.get("anchor"), _region(a.get("anchor_region")))
        default_settle = 0.25 if op == "click" else 0.3
        fn = d.click if op == "click" else d.double_click
        _, seen = d.with_expect(lambda: fn(x, y, settle=a.get("settle", default_settle)), exp)
        return done({"op": op, "at": [x, y]}, seen)
    if op == "type":
        _, seen = d.with_expect(lambda: d.type(a["text"]), exp)
        return done({"op": op, "typed_len": len(a["text"])}, seen)
    if op == "pw":
        pw = _pw(); d.type(pw); return {"op": op, "typed_len": len(pw)}
    if op == "key":
        _, seen = d.with_expect(lambda: d.key(a["name"]), exp)
        return done({"op": op, "name": a["name"]}, seen)
    if op == "combo":
        _, seen = d.with_expect(lambda: d.combo(a["spec"]), exp)
        return done({"op": op, "spec": a["spec"]}, seen)
    if op == "clear":
        d.clear(); return {"op": op, "cleared": True}
    if op == "wait":
        time.sleep(float(a["seconds"])); return {"op": op, "waited": a["seconds"]}
    if op == "read_text":
        lines = d.read_text(region=_region(a.get("region")), min_conf=a.get("min_conf", 40.0),
                            **_text_opts(a))
        return {"op": op, "lines": [[l["x"], l["y"], l["text"]] for l in lines]} if not a.get("full") \
            else {"op": op, "lines": lines}
    if op == "find_text":
        ms = d.find_text(a["query"], region=_region(a.get("region")), **_text_opts(a))
        return {"op": op, "matches": ms[: a.get("limit", 10)]}
    if op == "click_text":
        m, seen = d.with_expect(
            lambda: d.click_text(a["query"], region=_region(a.get("region")), index=a.get("index", 0),
                                 dbl=a.get("dbl", False), settle=a.get("settle", 0.3),
                                 dx=a.get("dx", 0), dy=a.get("dy", 0), **_text_opts(a)), exp)
        return done({"op": op, "clicked": m}, seen)
    if op == "wait_text":
        m = d.wait_text(a["query"], region=_region(a.get("region")), timeout=a.get("timeout", 20.0),
                        poll=a.get("poll", 1.0), **_text_opts(a))
        return {"op": op, "found": m}
    if op == "wait_gone":
        d.wait_gone(a["query"], region=_region(a.get("region")), timeout=a.get("timeout", 20.0),
                    poll=a.get("poll", 1.0), **_text_opts(a))
        return {"op": op, "gone": a["query"]}
    if op == "wait_change":
        frac = d.wait_change(_region(a.get("region")), min_fraction=a.get("min_fraction", 0.005),
                             timeout=a.get("timeout", 20.0), poll=a.get("poll", 0.5))
        return {"op": op, "changed": frac}
    if op == "find_template":
        return {"op": op, "match": d.find_template(a["template"], region=_region(a.get("region")),
                                                   threshold=a.get("threshold", 0.72))}
    if op == "click_template":
        m, seen = d.with_expect(
            lambda: d.click_template(a["template"], region=_region(a.get("region")),
                                     threshold=a.get("threshold", 0.72), dbl=a.get("dbl", False),
                                     settle=a.get("settle", 0.3)), exp)
        return done({"op": op, "clicked": m}, seen)
    raise SystemExit(f"unknown op: {op}")


def _add_expect(p):
    p.add_argument("--expect-text"); p.add_argument("--expect-gone")
    p.add_argument("--expect-change", help="region x,y,w,h that must change")
    p.add_argument("--expect-region", help="where to look for --expect-text/--expect-gone")
    p.add_argument("--expect-timeout", type=float)
    p.add_argument("--retry", type=int); p.add_argument("--fallback-key")


def _add_text(p):
    p.add_argument("--region"); p.add_argument("--lang")
    p.add_argument("--upscale", type=float, default=2.0)
    p.add_argument("--prep", default="auto", help="auto | multi | plain | invert | adaptive")


def _action_from_args(ns):
    """argparse Namespace -> action dict in batch form (expectation folded into 'expect')."""
    a = {k: v for k, v in vars(ns).items() if k != "cmd" and v is not None}
    exp = {}
    for src, dst in (("expect_text", "text"), ("expect_gone", "gone"), ("expect_change", "change"),
                     ("expect_region", "region"), ("expect_timeout", "timeout"),
                     ("retry", "retry"), ("fallback_key", "fallback_key")):
        if src in a:
            exp[dst] = a.pop(src)
    if exp:
        if not any(k in exp for k in ("text", "gone", "change")):
            raise SystemExit("--retry/--fallback-key/--expect-timeout need an --expect-text, "
                             "--expect-gone or --expect-change to verify against")
        a["expect"] = exp
    a["op"] = ns.cmd.replace("-", "_")
    return a


def main():
    # OCR output carries umlauts and symbols the Windows console codepage cannot encode
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("shot"); p.add_argument("out"); p.add_argument("--region"); p.add_argument("--scale", type=float, default=1.0)
    sub.add_parser("window")
    for name in ("click", "dblclick"):
        p = sub.add_parser(name); p.add_argument("x", type=int); p.add_argument("y", type=int)
        p.add_argument("--settle", type=float)
        p.add_argument("--anchor", help="text on screen; X Y become offsets from its top-left")
        p.add_argument("--anchor-region")
        _add_expect(p)
    p = sub.add_parser("type"); p.add_argument("text"); _add_expect(p)
    p = sub.add_parser("key"); p.add_argument("name"); _add_expect(p)
    p = sub.add_parser("combo"); p.add_argument("spec"); _add_expect(p)
    sub.add_parser("clear")
    sub.add_parser("pw")
    p = sub.add_parser("read-text"); _add_text(p)
    p.add_argument("--min-conf", type=float, default=40.0)
    p.add_argument("--full", action="store_true", help="include w,h,conf,prep per line")
    p = sub.add_parser("find-text"); p.add_argument("query"); _add_text(p)
    p.add_argument("--limit", type=int, default=10)
    p = sub.add_parser("click-text"); p.add_argument("query"); _add_text(p)
    p.add_argument("--index", type=int, default=0); p.add_argument("--dbl", action="store_true")
    p.add_argument("--dx", type=int, default=0); p.add_argument("--dy", type=int, default=0)
    _add_expect(p)
    for name in ("wait-text", "wait-gone"):
        p = sub.add_parser(name); p.add_argument("query"); _add_text(p)
        p.add_argument("--timeout", type=float, default=20.0); p.add_argument("--poll", type=float, default=1.0)
    p = sub.add_parser("wait-change"); p.add_argument("--region", required=True)
    p.add_argument("--timeout", type=float, default=20.0); p.add_argument("--poll", type=float, default=0.5)
    p.add_argument("--min-fraction", type=float, default=0.005)
    p = sub.add_parser("find-template"); p.add_argument("template")
    p.add_argument("--region"); p.add_argument("--threshold", type=float, default=0.72)
    p = sub.add_parser("click-template"); p.add_argument("template")
    p.add_argument("--region"); p.add_argument("--threshold", type=float, default=0.72)
    p.add_argument("--dbl", action="store_true"); _add_expect(p)
    p = sub.add_parser("batch"); p.add_argument("file")

    ns = ap.parse_args()

    if ns.cmd == "batch":
        text = sys.stdin.read() if ns.file == "-" else open(ns.file, encoding="utf-8").read()
        actions = json.loads(text)
        d = Desk()
        results = []
        for act in actions:
            try:
                results.append(run_op(d, act))
            except Exception as e:
                results.append({"op": act.get("op"), "error": f"{type(e).__name__}: {e}"})
                print(json.dumps(results, ensure_ascii=False)); sys.exit(1)
        print(json.dumps(results, ensure_ascii=False)); return

    act = _action_from_args(ns)
    try:
        print(json.dumps(run_op(Desk(), act), ensure_ascii=False))
    except (LookupError, TimeoutError, RuntimeError) as e:
        print(json.dumps({"op": act["op"], "error": f"{type(e).__name__}: {e}"}, ensure_ascii=False))
        sys.exit(1)


if __name__ == "__main__":
    main()
