"""Host-side byte-exact file transfer tools, exposed as synthetic MCP tools next to the IDE's own.

`fetch_file`: VDI -> host. Loops ranged `read_file_raw` calls (each under the harness' ~64K result
cap), writes the bytes to host disk and verifies the whole-file SHA-256 against `hash_file`. The
file bytes never pass through the model's context -- only a tiny summary does.

`put_file_to_linux`: host -> Linux app server reached via the VDI. Writes through the shared NAS
mount (VDI `L:/ae/data/...` == Linux `/ae/data/...`) with the plugin's in-JVM `write_file`; no
base64 hop, no scp. `plink` (via the plugin's `run_command`, no shell/PowerShell) only runs actions:
mv/chmod/sha256sum. Text is normalised to LF + UTF-8 (no BOM) unless `normalizeText` is false.

I/O is injected: `call_tool(name, arguments) -> str` returns the tool's text content."""
import base64, hashlib, json, os, re

CHUNK_BYTES = 40000          # -> ~53K base64 chars, under the ~64K result cap
SHARE_VDI = "L:/ae/data"
SHARE_LINUX = "/ae/data"
DEFAULT_STAGE_DIR = "/ae/data/tmp/ex98803"

FETCH_FILE_TOOL = {
    "name": "fetch_file",
    "description": (
        "Download a file from the VDI to the host's disk byte-exact, in verified chunks "
        "(no 64K result-cap truncation, no PowerShell). Returns local path, size and SHA-256."),
    "inputSchema": {
        "type": "object",
        "properties": {
            "remote_path": {"type": "string", "description": "Absolute VDI path (forward slashes)."},
            "local_path": {"type": "string", "description": "Absolute host destination path."},
            "chunkBytes": {"type": "integer", "description": f"Default {CHUNK_BYTES}."},
        },
        "required": ["remote_path", "local_path"],
    },
}
PUT_FILE_TOOL = {
    "name": "put_file_to_linux",
    "description": (
        "Copy a host file to a Linux app server via the VDI's shared /ae/data mount (no base64/scp "
        "between VDI and Linux). Text is normalised to LF + UTF-8 unless normalizeText=false. "
        "plink is used only for mv/chmod/sha256sum verification. Returns remote path, size, SHA-256."),
    "inputSchema": {
        "type": "object",
        "properties": {
            "local_path": {"type": "string", "description": "Absolute host source path."},
            "remote_path": {"type": "string", "description": "Absolute Linux destination path."},
            "session": {"type": "string", "description": "Saved PuTTY session name, e.g. scalb08ihe."},
            "stageDir": {"type": "string", "description": f"Linux-side shared dir used for staging. Default {DEFAULT_STAGE_DIR}."},
            "mode": {"type": "string", "description": "Optional chmod mode, e.g. 755 for scripts."},
            "normalizeText": {"type": "boolean", "description": "CRLF->LF + strip BOM for text files. Default true."},
        },
        "required": ["local_path", "remote_path", "session"],
    },
}
LOCAL_TOOLS = {t["name"]: t for t in (FETCH_FILE_TOOL, PUT_FILE_TOOL)}


def _hash_file(call_tool, path):
    out = call_tool("hash_file", {"path": path})
    m = re.search(r"size=(\d+)\s+sha256=([0-9a-f]{64})", out)
    if not m:
        raise RuntimeError(f"unexpected hash_file reply: {out[:200]}")
    return int(m.group(1)), m.group(2)


def fetch_file(call_tool, args, progress=lambda m: None):
    remote, local = args["remote_path"], args["local_path"]
    chunk = int(args.get("chunkBytes") or CHUNK_BYTES)
    size, want = _hash_file(call_tool, remote)
    os.makedirs(os.path.dirname(os.path.abspath(local)), exist_ok=True)
    h, got, off = hashlib.sha256(), 0, 0
    with open(local, "wb") as f:
        while off < size:
            r = json.loads(call_tool("read_file_raw", {
                "path": remote, "offset": off, "length": min(chunk, size - off)}))
            data = base64.b64decode(r["base64"])
            if not data:
                raise RuntimeError(f"empty chunk at offset {off}")
            f.write(data); h.update(data); got += len(data); off += len(data)
            progress(f"fetched {off}/{size} bytes")
    ok = got == size and h.hexdigest() == want
    res = {"local_path": local, "size": got, "sha256": h.hexdigest(), "remote_sha256": want, "ok": ok}
    return json.dumps(res), not ok


def _normalize(data: bytes) -> bytes:
    if b"\x00" in data:
        return data                      # binary: leave untouched
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return data
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    return data.replace(b"\r\n", b"\n")


def _vdi_path(linux_path):
    if linux_path == SHARE_LINUX or linux_path.startswith(SHARE_LINUX + "/"):
        return SHARE_VDI + linux_path[len(SHARE_LINUX):]
    raise ValueError(f"{linux_path} is not under the shared mount {SHARE_LINUX}")


def put_file_to_linux(call_tool, args, progress=lambda m: None):
    with open(args["local_path"], "rb") as f:
        data = f.read()
    if args.get("normalizeText", True):
        data = _normalize(data)
    sha = hashlib.sha256(data).hexdigest()
    remote, session = args["remote_path"], args["session"]
    stage_dir = (args.get("stageDir") or DEFAULT_STAGE_DIR).rstrip("/")
    direct = remote == SHARE_LINUX or remote.startswith(SHARE_LINUX + "/")
    staged = remote if direct else f"{stage_dir}/{os.path.basename(remote)}.{sha[:8]}.tmp"
    call_tool("write_file", {"path": _vdi_path(staged), "contentBase64": base64.b64encode(data).decode(),
                             "overwrite": True, "createDirs": True})
    progress(f"wrote {len(data)} bytes to shared mount")
    steps = []
    if not direct:
        steps.append(f"mv -f '{staged}' '{remote}'")
    if args.get("mode"):
        steps.append(f"chmod {args['mode']} '{remote}' || echo CHMOD_FAILED")
    steps.append(f"sha256sum '{remote}'")
    out = call_tool("run_command", {"command": "plink", "args": [
        "-load", session, "-batch", "; ".join(steps)], "timeoutMs": 60000, "parser": "raw"})
    m = re.search(r"\b([0-9a-f]{64})\b", out)
    remote_sha = m.group(1) if m else None
    ok = remote_sha == sha
    res = {"remote_path": remote, "size": len(data), "sha256": sha, "remote_sha256": remote_sha, "ok": ok}
    if not ok or "CHMOD_FAILED" in out:
        res["remote_output"] = out[:500]
    return json.dumps(res), not ok
