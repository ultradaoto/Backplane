#!/usr/bin/env python3
"""Cross-OS Backplane AI Harness + MCP + Fine-Tune + GPUI Mini-Assignment E2E Test.

Runs identically on Ubuntu (under Xvfb + i3 + lavapipe) and Windows 11 (interactive desktop
session) with zero external API keys. Exercises the real Backplane hub, live per-thread MCP
HTTP server, hub-wide proxy env injection (#1727), native fine-tune episode capture & auto-export,
and real backplane-gpui desktop window rendering the completed AI conversation.

Usage:
  python3 test/e2e/mini-assignment.py \
    --hub /path/to/backplane-hub \
    --gpui /path/to/backplane-gpui \
    --assets /path/to/assets \
    --out /path/to/out_dir \
    [--port 13895]
"""
from __future__ import annotations

import argparse
import base64
import glob
import hashlib
import json
import os
import platform
import shutil
import socket
import struct
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

IS_WIN = platform.system() == "Windows"
IS_MAC = platform.system() == "Darwin"

# macOS: the on-screen windows of the given processes, front to back, one per line: id pid x y width height.
MAC_WINLIST_SWIFT = r"""
import CoreGraphics
import Foundation
let pids = Set(CommandLine.arguments.dropFirst().compactMap { Int($0) })
let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] ?? []
for w in list {
    guard let pid = (w[kCGWindowOwnerPID as String] as? NSNumber)?.intValue, pids.contains(pid),
          let layer = (w[kCGWindowLayer as String] as? NSNumber)?.intValue, layer == 0,
          let num = (w[kCGWindowNumber as String] as? NSNumber)?.intValue,
          let b = w[kCGWindowBounds as String] as? [String: Any],
          let x = (b["X"] as? NSNumber)?.doubleValue, let y = (b["Y"] as? NSNumber)?.doubleValue,
          let wd = (b["Width"] as? NSNumber)?.doubleValue, let h = (b["Height"] as? NSNumber)?.doubleValue,
          wd >= 50, h >= 50 else { continue }
    print("\(num) \(pid) \(Int(x)) \(Int(y)) \(Int(wd)) \(Int(h))")
}
"""


def mac_winlist_tool(out_dir: Path) -> str:
    """Compile the window lister once, before any window is up: a screenshot must not wait for a compiler."""
    src = out_dir / "winlist.swift"
    exe = out_dir / "winlist"
    src.write_text(MAC_WINLIST_SWIFT, encoding="utf-8")
    subprocess.run(["swiftc", "-O", str(src), "-o", str(exe)], check=True, timeout=300, capture_output=True)
    return str(exe)


def proc_family(roots: list[int]) -> list[int]:
    """The given processes and everything they started (POSIX)."""
    out = subprocess.run(["ps", "-axo", "pid=,ppid="], capture_output=True, text=True, timeout=10).stdout
    kids: dict[int, list[int]] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            kids.setdefault(int(parts[1]), []).append(int(parts[0]))
    seen: list[int] = []
    todo = list(roots)
    while todo:
        p = todo.pop()
        if p in seen:
            continue
        seen.append(p)
        todo.extend(kids.get(p, []))
    return seen


def mac_shot(tool: str, roots: list[int], base_pid: int, path: Path) -> str:
    """A picture of the client's window with the windows our own processes put over it (an embedded KiCad), and nothing else.
    The macOS runner is a person's desktop: the whole screen is never captured. Each window is captured by its id and they are put
    together in screen order on the client window's rectangle."""
    from PIL import Image

    fam = proc_family(roots)
    out = subprocess.run([tool] + [str(p) for p in fam], capture_output=True, text=True, timeout=15).stdout
    wins = []
    for line in out.splitlines():
        f = line.split()
        if len(f) == 6:
            wins.append(dict(zip(("id", "pid", "x", "y", "w", "h"), (int(v) for v in f))))
    own = [w for w in wins if w["pid"] == base_pid]
    if not own:
        raise RuntimeError(f"no window of the client (pid {base_pid}) is on screen; windows of our processes: {wins}")
    base = max(own, key=lambda w: w["w"] * w["h"])
    canvas = None
    scale = 1.0
    for w in [base] + [w for w in reversed(wins) if w is not base]:  # the client first, then back to front over it
        tmp = path.with_name(f"{path.stem}-win{w['id']}.png")
        r = subprocess.run(["screencapture", "-x", "-o", "-l", str(w["id"]), str(tmp)], capture_output=True, text=True, timeout=15)
        if r.returncode != 0 or not tmp.is_file():
            if w is base:
                raise RuntimeError(f"screencapture of the client window failed: {r.stderr.strip() or r.stdout.strip()}")
            continue
        img = Image.open(tmp).convert("RGB")
        tmp.unlink()
        if w is base:
            canvas = img
            scale = img.width / max(1, w["w"])
        else:
            canvas.paste(img, (round((w["x"] - base["x"]) * scale), round((w["y"] - base["y"]) * scale)))
    canvas.save(path)
    return f"windows={len(wins)} base={base['w']}x{base['h']} scale={scale:.2f}"


def grab(path: Path, tool: str | None, roots: list[int], base_pid: int) -> None:
    if IS_WIN:
        from PIL import ImageGrab
        ImageGrab.grab().convert("RGB").save(path)
    elif IS_MAC:
        print("[shot] " + mac_shot(tool, roots, base_pid, path), flush=True)
    else:
        subprocess.run(["import", "-window", "root", str(path)], check=True, timeout=15)
TARGET_TITLE = "Mini-Assignment: PCB & MCP Verified"
PROXY_TEST_URL = "http://127.0.0.1:18317"

MINI_PCB = """(kicad_pcb (version 20240108) (generator "backplane-mini-assignment")
  (general (thickness 1.6))
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (net 0 "")
  (net 1 "GND")
  (net 2 "+3V3")
  (gr_line (start 0 0) (end 40 0) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts") (uuid "10000000-0000-4000-8000-000000000001"))
  (gr_line (start 40 0) (end 40 30) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts") (uuid "10000000-0000-4000-8000-000000000002"))
  (gr_line (start 40 30) (end 0 30) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts") (uuid "10000000-0000-4000-8000-000000000003"))
  (gr_line (start 0 30) (end 0 0) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts") (uuid "10000000-0000-4000-8000-000000000004"))
  (segment (start 5 5) (end 15 5) (width 0.25) (layer "F.Cu") (net 1) (uuid "20000000-0000-4000-8000-000000000001"))
  (segment (start 5 10) (end 15 10) (width 0.25) (layer "F.Cu") (net 2) (uuid "20000000-0000-4000-8000-000000000002"))
)
"""

MINI_SCH = """(kicad_sch (version 20250114) (generator "backplane-mini-assignment") (uuid "30000000-0000-4000-8000-000000000001")
  (paper "A4")
  (wire (pts (xy 10 10) (xy 60 10)) (stroke (width 0.25) (type default)) (uuid "30000000-0000-4000-8000-000000000002"))
  (wire (pts (xy 60 10) (xy 60 40)) (stroke (width 0.25) (type default)) (uuid "30000000-0000-4000-8000-000000000003"))
  (label "VCC" (at 35 10 0) (effects (font (size 1.27 1.27))) (uuid "30000000-0000-4000-8000-000000000004"))
)
"""

MINI_NEON_PCB = """(kicad_pcb (version 20240108) (generator "backplane-netcolor-demo")
  (general (thickness 1.6))
  (layers
    (0 "F.Cu" signal)
    (1 "In1.Cu" signal)
    (2 "In2.Cu" signal)
    (3 "In3.Cu" signal)
    (4 "In4.Cu" signal)
    (31 "B.Cu" signal)
    (37 "F.SilkS" user)
    (39 "F.CrtYd" user)
    (44 "Edge.Cuts" user)
  )
  (net 0 "")
  (net 1 "GND")
  (net 2 "+5V")
  (net 3 "+3V3")
  (net 4 "+1V35")
  (net 5 "+1V25")
  (net 6 "/DDR_DQ0")
  (net 7 "/DDR_CK_P")
  (net 8 "/DDR_A0")
  (gr_rect (start 0 0) (end 80 60) (stroke (width 0.25) (type solid)) (layer "Edge.Cuts") (uuid "40000000-0000-4000-8000-000000000001"))
  (zone (net 1) (net_name "GND") (layer "B.Cu") (filled_polygon (layer "B.Cu") (pts (xy 4 4) (xy 76 4) (xy 76 24) (xy 4 24))))
  (zone (net 2) (net_name "+5V") (layer "In2.Cu") (filled_polygon (layer "In2.Cu") (pts (xy 6 42) (xy 42 42) (xy 42 54) (xy 6 54))))
  (zone (net 3) (net_name "+3V3") (layer "In3.Cu") (filled_polygon (layer "In3.Cu") (pts (xy 26 30) (xy 52 30) (xy 52 46) (xy 26 46))))
  (zone (net 4) (net_name "+1V35") (layer "In1.Cu") (filled_polygon (layer "In1.Cu") (pts (xy 50 36) (xy 74 36) (xy 74 54) (xy 50 54))))
  (zone (net 5) (net_name "+1V25") (layer "In1.Cu") (filled_polygon (layer "In1.Cu") (pts (xy 44 6) (xy 72 6) (xy 72 24) (xy 44 24))))
  (segment (start 6 26) (end 24 26) (width 0.45) (layer "F.Cu") (net 6) (uuid "40000000-0000-4000-8000-000000000010"))
  (segment (start 24 26) (end 32 34) (width 0.45) (layer "F.Cu") (net 6) (uuid "40000000-0000-4000-8000-000000000011"))
  (segment (start 32 34) (end 58 34) (width 0.45) (layer "F.Cu") (net 6) (uuid "40000000-0000-4000-8000-000000000012"))
  (segment (start 6 28) (end 23 28) (width 0.45) (layer "F.Cu") (net 6) (uuid "40000000-0000-4000-8000-000000000013"))
  (segment (start 23 28) (end 31 36) (width 0.45) (layer "F.Cu") (net 6) (uuid "40000000-0000-4000-8000-000000000014"))
  (segment (start 31 36) (end 58 36) (width 0.45) (layer "F.Cu") (net 6) (uuid "40000000-0000-4000-8000-000000000015"))
  (segment (start 6 30) (end 22 30) (width 0.45) (layer "F.Cu") (net 8) (uuid "40000000-0000-4000-8000-000000000016"))
  (segment (start 22 30) (end 30 38) (width 0.45) (layer "F.Cu") (net 8) (uuid "40000000-0000-4000-8000-000000000017"))
  (segment (start 30 38) (end 58 38) (width 0.45) (layer "F.Cu") (net 8) (uuid "40000000-0000-4000-8000-000000000018"))
  (segment (start 6 32) (end 21 32) (width 0.45) (layer "F.Cu") (net 8) (uuid "40000000-0000-4000-8000-000000000019"))
  (segment (start 21 32) (end 29 40) (width 0.45) (layer "F.Cu") (net 8) (uuid "40000000-0000-4000-8000-000000000020"))
  (segment (start 29 40) (end 58 40) (width 0.45) (layer "F.Cu") (net 8) (uuid "40000000-0000-4000-8000-000000000021"))
  (segment (start 58 14) (end 74 14) (width 0.55) (layer "F.Cu") (net 7) (uuid "40000000-0000-4000-8000-000000000030"))
  (segment (start 58 16) (end 74 16) (width 0.55) (layer "F.Cu") (net 7) (uuid "40000000-0000-4000-8000-000000000031"))
  (segment (start 58 18) (end 74 18) (width 0.55) (layer "F.Cu") (net 2) (uuid "40000000-0000-4000-8000-000000000032"))
  (via (at 6 6) (size 3.6) (drill 2.0) (layers "F.Cu" "B.Cu") (net 1) (uuid "40000000-0000-4000-8000-000000000040"))
  (via (at 74 6) (size 3.6) (drill 2.0) (layers "F.Cu" "B.Cu") (net 1) (uuid "40000000-0000-4000-8000-000000000041"))
  (via (at 6 54) (size 3.6) (drill 2.0) (layers "F.Cu" "B.Cu") (net 1) (uuid "40000000-0000-4000-8000-000000000042"))
  (via (at 74 54) (size 3.6) (drill 2.0) (layers "F.Cu" "B.Cu") (net 1) (uuid "40000000-0000-4000-8000-000000000043"))
  (via (at 58 34) (size 1.2) (drill 0.5) (layers "F.Cu" "B.Cu") (net 6) (uuid "40000000-0000-4000-8000-000000000044"))
  (via (at 58 36) (size 1.2) (drill 0.5) (layers "F.Cu" "B.Cu") (net 6) (uuid "40000000-0000-4000-8000-000000000045"))
  (via (at 58 38) (size 1.2) (drill 0.5) (layers "F.Cu" "B.Cu") (net 8) (uuid "40000000-0000-4000-8000-000000000046"))
  (via (at 58 40) (size 1.2) (drill 0.5) (layers "F.Cu" "B.Cu") (net 8) (uuid "40000000-0000-4000-8000-000000000047"))
  (gr_rect (start 36 16) (end 56 32) (stroke (width 0.25) (type solid)) (layer "F.SilkS") (uuid "40000000-0000-4000-8000-000000000050"))
  (gr_rect (start 34 14) (end 58 34) (stroke (width 0.15) (type solid)) (layer "F.CrtYd") (uuid "40000000-0000-4000-8000-000000000051"))
)
"""

STANDIN_AGENT_CODE = r'''#!/usr/bin/env python3
import hashlib
import json
import os
import queue
import sys
import threading
import time
import urllib.request

probe_path = os.environ["BP_MINI_PROBE"]
target_title = os.environ["BP_MINI_TITLE"]
target_goal = os.environ.get("BP_MINI_GOAL", "")
args = sys.argv[1:]

sys_prompt_text = ""
if "--append-system-prompt" in args:
    sys_prompt_text = args[args.index("--append-system-prompt") + 1]
elif "--append-system-prompt-file" in args:
    try:
        sys_prompt_text = open(args[args.index("--append-system-prompt-file") + 1], "r", encoding="utf-8", errors="replace").read()
    except Exception:
        pass

mcp_url = ""
mcp_headers = {"Content-Type": "application/json"}
if "--mcp-config" in args:
    raw_cfg = args[args.index("--mcp-config") + 1]
    try:
        cfg_text = raw_cfg if raw_cfg.lstrip().startswith("{") else open(raw_cfg, "r", encoding="utf-8").read()
        cfg = json.loads(cfg_text)
        srv = cfg.get("mcpServers", {}).get("backplane", {})
        mcp_url = srv.get("url", "")
        for k, v in (srv.get("headers") or {}).items():
            mcp_headers[k] = v
    except Exception as exc:
        open(probe_path + ".err", "a", encoding="utf-8").write(f"mcp-config parse err: {exc!r}\n")

def mcp_call(req_id, method, params):
    payload = json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}).encode("utf-8")
    req = urllib.request.Request(mcp_url, data=payload, headers=mcp_headers, method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read()
        return json.loads(raw.decode("utf-8")) if raw else {}

def emit(obj):
    print(json.dumps(obj), flush=True)

# Handle one-shot title/summary calls cleanly if invoked.
if "-p" in args and "--input-format" not in args:
    sys.stdin.read()
    emit({"type": "result", "subtype": "success", "is_error": False, "result": target_title})
    sys.exit(0)

sid = f"mini-{os.getpid()}"
lines_q = queue.Queue()

def reader():
    buf = b""
    while True:
        chunk = os.read(0, 65536)
        if not chunk:
            lines_q.put(None)
            return
        buf += chunk
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            lines_q.put(line.decode("utf-8", "replace"))

threading.Thread(target=reader, daemon=True).start()

turn_n = 0
while True:
    line = lines_q.get()
    if line is None:
        break
    try:
        msg = json.loads(line)
    except Exception:
        continue
    if msg.get("type") == "control_request":
        emit({
            "type": "control_response",
            "response": {"request_id": msg.get("request_id"), "subtype": "success", "response": {}},
        })
        continue
    if msg.get("type") != "user":
        continue

    turn_n += 1
    emit({
        "type": "system",
        "subtype": "init",
        "session_id": sid,
        "cwd": os.getcwd(),
        "tools": ["Bash", "mcp__backplane__thread_update", "mcp__backplane__settings_inspect", "mcp__backplane__kicad_edit"],
        "model": "claude-mini-ci",
        "permissionMode": "bypassPermissions",
    })

    u_said = (msg.get("message") or {}).get("content", "")
    u_text = u_said if isinstance(u_said, str) else " ".join(str(c.get("text", "")) for c in u_said if isinstance(c, dict))
    if "[Backplane mission " in u_text and "You are doing one task" in u_text:
        # a mission's worker: at work for a while (the client is pictured meanwhile), then done; gone at once if the hub closes it
        w_end = time.time() + float(os.environ.get("BP_MINI_WORKER_S", "75"))
        w_gone = False
        while time.time() < w_end:
            try:
                if lines_q.get(timeout=0.5) is None:
                    w_gone = True
                    break
            except queue.Empty:
                pass
        if w_gone:
            break
        w_text = "Task done by the stand-in worker."
        emit({"type": "assistant", "session_id": sid, "message": {"id": f"m_work_{turn_n}", "role": "assistant", "model": "claude-mini-ci",
              "content": [{"type": "text", "text": w_text}], "usage": {"input_tokens": 400, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0, "output_tokens": 20}}})
        emit({"type": "result", "subtype": "success", "is_error": False, "result": w_text, "session_id": sid, "uuid": f"u-{os.getpid()}-{turn_n}",
              "duration_ms": 220, "num_turns": 1, "total_cost_usd": 0.002,
              "usage": {"input_tokens": 400, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0, "output_tokens": 20}})
        continue

    if turn_n == 2 and mcp_url:
        # a mission scoped by this thread and left waiting for the person: the client's picture then shows one (nothing is started)
        def m_tool(i, name, arguments):
            try:
                res = (mcp_call(i, "tools/call", {"name": name, "arguments": arguments}) or {}).get("result") or {}
                text = "".join(c.get("text", "") for c in (res.get("content") or []) if isinstance(c, dict))
                try:
                    val = json.loads(text)
                except Exception:
                    val = {"text": text}
                return {"ok": res.get("isError") is False, "said": val}
            except Exception as exc:
                return {"ok": False, "said": {"error": repr(exc)}}
        m_roles = {"schematic": {"provider": "claude", "effort": "high"}, "layout": {"provider": "claude"}, "validator": {"provider": "claude", "read_only": True}}
        m_plan = [
            {"id": "M1", "title": "Schematic", "gates": ["erc_zero", "validator"], "tasks": [
                {"id": "s1", "role": "schematic", "title": "Power", "prompt": "Draw the power sheet.", "files": ["power.kicad_sch"], "asserts": ["VAL-SCH-001"]},
                {"id": "s2", "role": "schematic", "title": "MCU", "prompt": "Draw the MCU sheet.", "files": ["mcu-pins.csv"]},
                {"id": "s3", "role": "schematic", "title": "Regulator to MCU", "prompt": "Wire the regulator to the MCU.", "files": ["power.kicad_sch"], "asserts": ["VAL-SCH-002"], "needs": ["s1"]}]},
            {"id": "M2", "title": "Layout", "gates": ["drc_zero", "unrouted_zero", "validator"], "tasks": [
                {"id": "l1", "role": "layout", "title": "Outline", "prompt": "Draw the outline.", "files": ["board.kicad_pcb"], "asserts": ["VAL-PCB-001"], "needs": ["s3"]}]},
        ]
        m_contract = chr(10).join([
            "# Validation contract",
            "- VAL-SCH-001: every IC has a decoupling capacitor (read the schematic).",
            "- VAL-SCH-002: the regulator's output is 3V3 (read the schematic).",
            "- VAL-PCB-001: the board outline is 40 x 30 mm (measure it).",
        ])
        m_out = {
            "create": m_tool(2001, "mission_create", {"brief": "A small sensor board: a 3V3 regulator and an MCU on 40 x 30 mm.", "roles": m_roles, "parallel": 2, "budget_usd": 50}),
            "contract": m_tool(2002, "mission_contract", {"markdown": m_contract}),
            "plan": m_tool(2003, "mission_plan", {"milestones": m_plan}),
            "status": m_tool(2004, "mission_status", {}),
        }
        with open(probe_path + ".mission.json", "w", encoding="utf-8") as mf:
            json.dump(m_out, mf)

    if turn_n >= 2:
        followup = (
            f"Follow-up turn {turn_n} verified on {os.name}: shortened ground return path review complete, "
            "Windows reserved device names remain blocked across all file operations (#2005), "
            "and mini.kicad_sch schematic PNG render verified."
        )
        emit({
            "type": "assistant",
            "session_id": sid,
            "message": {
                "id": f"m_final_{turn_n}",
                "role": "assistant",
                "model": "claude-mini-ci",
                "content": [{"type": "text", "text": followup}],
                "usage": {"input_tokens": 900, "cache_read_input_tokens": 300, "cache_creation_input_tokens": 0, "output_tokens": 95},
            },
        })
        emit({
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": followup,
            "session_id": sid,
            "uuid": f"u-{os.getpid()}-{turn_n}",
            "duration_ms": 220,
            "num_turns": 1,
            "total_cost_usd": 0.005,
            "modelUsage": {
                "claude-mini-ci": {
                    "inputTokens": 900,
                    "outputTokens": 95,
                    "cacheReadInputTokens": 300,
                    "cacheCreationInputTokens": 0,
                    "costUSD": 0.005,
                    "contextWindow": 200000,
                }
            },
            "usage": {"input_tokens": 900, "cache_read_input_tokens": 300, "cache_creation_input_tokens": 0, "output_tokens": 95},
        })
        continue

    probe = {
        "pid": os.getpid(),
        "cwd": os.getcwd(),
        "mcp_url_present": bool(mcp_url),
        "mcp_url": mcp_url,
        "mcp_headers": mcp_headers,
        "anthropic_base_url": os.environ.get("ANTHROPIC_BASE_URL", ""),
        "goal_in_prompt": ("<backplane_goal>" in sys_prompt_text) and (target_goal in sys_prompt_text if target_goal else True),
        "tools_discovered": [],
        "thread_update_ok": False,
        "settings_inspect_ok": False,
        "outline_report_ok": False,
        "outline_report": {},
        "checkpoint_ok": False,
        "checkpoint": {},
        "copy_items_ok": False,
        "copy_items": {},
        "copy_and_restore_ok": False,
        "copy_and_restore": {},
        "board_render_ok": False,
        "board_render": {},
        "board_render_neon_ok": False,
        "board_render_neon": {},
        "board_render_sch_ok": False,
        "board_render_sch": {},
        "reserved_filename_ok": False,
        "reserved_filename": {},
        "guardrails_readonly_ok": False,
        "guardrails_readonly": {},
        "guardrails_nudge_ok": False,
        "guardrails_nudge": "",
        "errors": [],
    }

    settings_txt = ""
    rename_txt = ""
    outline_txt = ""
    checkpoint_txt = ""
    copy_txt = ""
    restore_txt = ""
    render_txt = ""
    if mcp_url:
        try:
            mcp_call(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "mini-ci", "version": "1.0"}})
            tl = mcp_call(2, "tools/list", {})
            tools = tl.get("result", {}).get("tools", [])
            probe["tools_discovered"] = sorted(t.get("name", "") for t in tools if isinstance(t, dict))

            r1 = mcp_call(3, "tools/call", {"name": "thread_update", "arguments": {"title": target_title}})
            res1 = r1.get("result", {})
            rename_txt = " ".join(b.get("text", "") for b in res1.get("content", []) if b.get("type") == "text")
            probe["thread_update_ok"] = ("error" not in r1) and (not res1.get("isError"))

            r2 = mcp_call(4, "tools/call", {"name": "settings_inspect", "arguments": {}})
            res2 = r2.get("result", {})
            settings_txt = " ".join(b.get("text", "") for b in res2.get("content", []) if b.get("type") == "text")
            probe["settings_inspect_ok"] = ("error" not in r2) and (not res2.get("isError")) and len(settings_txt) > 0

            r3 = mcp_call(5, "tools/call", {"name": "outline_report", "arguments": {"board": "mini.kicad_pcb"}})
            res3 = r3.get("result", {})
            outline_txt = " ".join(b.get("text", "") for b in res3.get("content", []) if b.get("type") == "text")
            or_obj = json.loads(outline_txt) if outline_txt.strip().startswith("{") else {}
            probe["outline_report"] = or_obj
            probe["outline_report_ok"] = (
                ("error" not in r3)
                and (not res3.get("isError"))
                and or_obj.get("face_count") == 1
                and len(or_obj.get("open_gaps") or []) == 0
                and len(or_obj.get("faces") or []) == 1
                and abs(float(or_obj["faces"][0].get("area_mm2", 0.0)) - 1200.0) < 1.0
            )

            r4 = mcp_call(6, "tools/call", {"name": "checkpoint", "arguments": {"board": "mini.kicad_pcb", "label": "pre-edit"}})
            res4 = r4.get("result", {})
            checkpoint_txt = " ".join(b.get("text", "") for b in res4.get("content", []) if b.get("type") == "text")
            cp_obj = json.loads(checkpoint_txt) if checkpoint_txt.strip().startswith("{") else {}
            probe["checkpoint"] = cp_obj
            probe["checkpoint_ok"] = (
                ("error" not in r4)
                and (not res4.get("isError"))
                and cp_obj.get("label") == "pre-edit"
                and len(str(cp_obj.get("board_sha256") or "")) == 64
            )

            r5 = mcp_call(7, "tools/call", {
                "name": "copy_items",
                "arguments": {
                    "from_board": "mini.kicad_pcb",
                    "to_board": "mini.kicad_pcb",
                    "filter": {"layers": ["F.Cu"]},
                    "transform": {"translate": [5.0, 0.0]},
                    "dry_run": True,
                },
            })
            res5 = r5.get("result", {})
            copy_txt = " ".join(b.get("text", "") for b in res5.get("content", []) if b.get("type") == "text")
            ci_obj = json.loads(copy_txt) if copy_txt.strip().startswith("{") else {}
            probe["copy_items"] = ci_obj
            probe["copy_items_ok"] = (
                ("error" not in r5)
                and (not res5.get("isError"))
                and ci_obj.get("dry_run") is True
                and ci_obj.get("copied_count") == 2
                and (ci_obj.get("counts") or {}).get("segment") == 2
                and ci_obj.get("bbox") == [10.0, 5.0, 20.0, 10.0]
            )

            # Mutate board with real copy_items(dry_run=False), verify SHA changed, then restore(pre-edit)!
            board_abs = os.path.join(os.getcwd(), "mini.kicad_pcb")
            pre_sha = hashlib.sha256(open(board_abs, "rb").read()).hexdigest()
            r6 = mcp_call(8, "tools/call", {
                "name": "copy_items",
                "arguments": {
                    "from_board": "mini.kicad_pcb",
                    "to_board": "mini.kicad_pcb",
                    "filter": {"layers": ["F.Cu"]},
                    "transform": {"translate": [5.0, 0.0]},
                    "dry_run": False,
                },
            })
            res6 = r6.get("result", {})
            mid_sha = hashlib.sha256(open(board_abs, "rb").read()).hexdigest()
            r7 = mcp_call(9, "tools/call", {"name": "restore", "arguments": {"board": "mini.kicad_pcb", "label": "pre-edit"}})
            res7 = r7.get("result", {})
            restore_txt = " ".join(b.get("text", "") for b in res7.get("content", []) if b.get("type") == "text")
            post_sha = hashlib.sha256(open(board_abs, "rb").read()).hexdigest()
            probe["copy_and_restore"] = {"pre_sha": pre_sha[:12], "mid_sha": mid_sha[:12], "post_sha": post_sha[:12]}
            probe["copy_and_restore_ok"] = (
                ("error" not in r6) and (not res6.get("isError"))
                and ("error" not in r7) and (not res7.get("isError"))
                and (mid_sha != pre_sha)
                and (post_sha == pre_sha)
            )

            # Pure-Rust board_render PNG (no KiCad required!)
            r8 = mcp_call(10, "tools/call", {"name": "board_render", "arguments": {"path": board_abs, "width": 512}})
            res8 = r8.get("result", {})
            render_txt = " ".join(b.get("text", "") for b in res8.get("content", []) if b.get("type") == "text")
            br_obj = json.loads(render_txt) if render_txt.strip().startswith("{") else {}
            br_path = br_obj.get("path", "")
            br_png_magic = False
            if br_path and os.path.isfile(br_path):
                br_png_magic = open(br_path, "rb").read(8) == b"\x89PNG\r\n\x1a\n"
            probe["board_render"] = {"path": br_path, "width": br_obj.get("width"), "height": br_obj.get("height"), "png_magic": br_png_magic}
            probe["board_render_ok"] = (
                ("error" not in r8)
                and (not res8.get("isError"))
                and br_obj.get("width") == 512
                and br_png_magic
            )

            # PR #35: Cadence Allegro Net-Color / PDN mode board_render PNG (pitch-black ground + per-net power/bus colors!)
            neon_abs = os.path.join(os.getcwd(), "mini-neon.kicad_pcb")
            r8n = mcp_call(106, "tools/call", {"name": "board_render", "arguments": {"path": neon_abs, "width": 800, "palette": "net"}})
            res8n = r8n.get("result", {})
            render_neon_txt = " ".join(b.get("text", "") for b in res8n.get("content", []) if b.get("type") == "text")
            brn_obj = json.loads(render_neon_txt) if render_neon_txt.strip().startswith("{") else {}
            brn_path = brn_obj.get("path", "")
            brn_png_magic = False
            if brn_path and os.path.isfile(brn_path):
                brn_png_magic = open(brn_path, "rb").read(8) == b"\x89PNG\r\n\x1a\n"
            probe["board_render_neon"] = {
                "path": brn_path,
                "width": brn_obj.get("width"),
                "height": brn_obj.get("height"),
                "png_magic": brn_png_magic,
            }
            probe["board_render_neon_ok"] = (
                ("error" not in r8n)
                and (not res8n.get("isError"))
                and brn_obj.get("width") == 800
                and int(brn_obj.get("height") or 0) > 0
                and brn_png_magic
            )

            # Pure-Rust board_render PNG on a KiCad schematic (.kicad_sch, zero KiCad required!)
            sch_abs = os.path.join(os.getcwd(), "mini.kicad_sch")
            r8s = mcp_call(101, "tools/call", {"name": "board_render", "arguments": {"path": sch_abs, "width": 400}})
            res8s = r8s.get("result", {})
            render_sch_txt = " ".join(b.get("text", "") for b in res8s.get("content", []) if b.get("type") == "text")
            brs_obj = json.loads(render_sch_txt) if render_sch_txt.strip().startswith("{") else {}
            brs_path = brs_obj.get("path", "")
            brs_png_magic = False
            if brs_path and os.path.isfile(brs_path):
                brs_png_magic = open(brs_path, "rb").read(8) == b"\x89PNG\r\n\x1a\n"
            probe["board_render_sch"] = {
                "path": brs_path,
                "width": brs_obj.get("width"),
                "height": brs_obj.get("height"),
                "png_magic": brs_png_magic,
            }
            probe["board_render_sch_ok"] = (
                ("error" not in r8s)
                and (not res8s.get("isError"))
                and brs_obj.get("width") == 400
                and int(brs_obj.get("height") or 0) > 0
                and brs_png_magic
            )

            # PR #29 (#2005): Windows reserved device names refused across ALL platforms (write, mkdir, rename), normal name allowed
            r_res1 = mcp_call(102, "tools/call", {"name": "files_write", "arguments": {"path": "aux.txt", "text": "reserved\n"}})
            res_res1 = r_res1.get("result", {})
            t_res1 = " ".join(b.get("text", "") for b in res_res1.get("content", []) if b.get("type") == "text")
            r_res2 = mcp_call(103, "tools/call", {"name": "files_mkdir", "arguments": {"path": "CON"}})
            res_res2 = r_res2.get("result", {})
            t_res2 = " ".join(b.get("text", "") for b in res_res2.get("content", []) if b.get("type") == "text")
            r_res3 = mcp_call(104, "tools/call", {"name": "files_write", "arguments": {"path": "aux_notes.txt", "text": "safe\n"}})
            res_res3 = r_res3.get("result", {})
            r_res4 = mcp_call(105, "tools/call", {"name": "files_rename", "arguments": {"path": "aux_notes.txt", "to": "LPT1.txt"}})
            res_res4 = r_res4.get("result", {})
            t_res4 = " ".join(b.get("text", "") for b in res_res4.get("content", []) if b.get("type") == "text")
            probe["reserved_filename"] = {
                "write_aux_refused": bool(res_res1.get("isError")) and ("Windows reserved device name" in t_res1),
                "mkdir_con_refused": bool(res_res2.get("isError")) and ("Windows reserved device name" in t_res2),
                "safe_name_ok": ("error" not in r_res3) and (not res_res3.get("isError")) and os.path.isfile(os.path.join(os.getcwd(), "aux_notes.txt")),
                "rename_lpt1_refused": bool(res_res4.get("isError")) and ("Windows reserved device name" in t_res4),
            }
            probe["reserved_filename_ok"] = all(probe["reserved_filename"].values())

            # Guardrails PR #14: protected/ write MUST be refused; unprotected project file write MUST succeed
            r9 = mcp_call(11, "tools/call", {"name": "files_write", "arguments": {"path": "protected/blocked.txt", "text": "nope"}})
            res9 = r9.get("result", {})
            ref_txt = " ".join(b.get("text", "") for b in res9.get("content", []) if b.get("type") == "text")
            r10 = mcp_call(12, "tools/call", {"name": "files_write", "arguments": {"path": "allowed-note.txt", "text": "unprotected ok"}})
            res10 = r10.get("result", {})
            blocked_missing = not os.path.exists(os.path.join(os.getcwd(), "protected", "blocked.txt"))
            allowed_exists = os.path.isfile(os.path.join(os.getcwd(), "allowed-note.txt"))
            probe["guardrails_readonly"] = {
                "refused": bool(res9.get("isError")),
                "reason_has_intent": "intent.md" in ref_txt,
                "blocked_missing": blocked_missing,
                "unprotected_ok": ("error" not in r10) and (not res10.get("isError")) and allowed_exists,
            }
            probe["guardrails_readonly_ok"] = all(probe["guardrails_readonly"].values())

            # Guardrails PR #14: 3rd identical files_read triggers repeated-read nudge
            nudge_val = ""
            for i in range(3):
                rr = mcp_call(13 + i, "tools/call", {"name": "files_read", "arguments": {"path": "README.md"}})
                rres = rr.get("result", {})
                rtxt = " ".join(b.get("text", "") for b in rres.get("content", []) if b.get("type") == "text")
                robj = json.loads(rtxt) if rtxt.strip().startswith("{") else {}
                if i == 2:
                    nudge_val = str(robj.get("nudge") or "")
            probe["guardrails_nudge"] = nudge_val
            probe["guardrails_nudge_ok"] = len(nudge_val) > 0
        except Exception as exc:
            probe["errors"].append(repr(exc))

    deliverable = os.path.join(os.getcwd(), "mini-assignment-output.md")
    with open(deliverable, "w", encoding="utf-8") as fh:
        fh.write(
            "# Mini-Assignment Output\n\n"
            f"- Thread renamed to: {target_title}\n"
            f"- Discovered MCP tools: {len(probe['tools_discovered'])}\n"
            f"- ANTHROPIC_BASE_URL: {probe['anthropic_base_url']}\n"
            f"- goal_in_prompt: {probe['goal_in_prompt']}\n"
            f"- outline_report_ok: {probe['outline_report_ok']}\n"
            f"- checkpoint_ok: {probe['checkpoint_ok']}\n"
            f"- copy_items_ok: {probe['copy_items_ok']}\n"
            f"- copy_and_restore_ok: {probe['copy_and_restore_ok']}\n"
            f"- board_render_ok: {probe['board_render_ok']}\n"
            f"- guardrails_readonly_ok: {probe['guardrails_readonly_ok']}\n"
            f"- guardrails_nudge_ok: {probe['guardrails_nudge_ok']}\n"
        )
    probe["deliverable_written"] = os.path.isfile(deliverable)
    with open(probe_path, "w", encoding="utf-8") as fh:
        json.dump(probe, fh, indent=2)

    c1 = f"call_tu_{turn_n}"
    c2 = f"call_si_{turn_n}"
    c3 = f"call_or_{turn_n}"
    c4 = f"call_cp_{turn_n}"
    c5 = f"call_ci_{turn_n}"
    c6 = f"call_rs_{turn_n}"
    c7 = f"call_br_{turn_n}"
    emit({
        "type": "assistant",
        "session_id": sid,
        "message": {
            "id": f"m_tools_{turn_n}",
            "role": "assistant",
            "model": "claude-mini-ci",
            "content": [
                {
                    "type": "thinking",
                    "thinking": "Verify Backplane MCP server, /goal prompt, rename thread, inspect settings, run outline_report, checkpoint, copy_items, restore, board_render, and guardrails checks on mini.kicad_pcb.",
                },
                {
                    "type": "tool_use",
                    "id": c1,
                    "name": "mcp__backplane__thread_update",
                    "input": {"title": target_title},
                },
                {
                    "type": "tool_use",
                    "id": c2,
                    "name": "mcp__backplane__settings_inspect",
                    "input": {},
                },
                {
                    "type": "tool_use",
                    "id": c3,
                    "name": "mcp__backplane__outline_report",
                    "input": {"board": "mini.kicad_pcb"},
                },
                {
                    "type": "tool_use",
                    "id": c4,
                    "name": "mcp__backplane__checkpoint",
                    "input": {"board": "mini.kicad_pcb", "label": "pre-edit"},
                },
                {
                    "type": "tool_use",
                    "id": c5,
                    "name": "mcp__backplane__copy_items",
                    "input": {
                        "from_board": "mini.kicad_pcb",
                        "to_board": "mini.kicad_pcb",
                        "filter": {"layers": ["F.Cu"]},
                        "transform": {"translate": [5.0, 0.0]},
                        "dry_run": True,
                    },
                },
                {
                    "type": "tool_use",
                    "id": c6,
                    "name": "mcp__backplane__restore",
                    "input": {"board": "mini.kicad_pcb", "label": "pre-edit"},
                },
                {
                    "type": "tool_use",
                    "id": c7,
                    "name": "mcp__backplane__board_render",
                    "input": {"path": "mini.kicad_pcb", "width": 512},
                },
            ],
        },
    })
    emit({
        "type": "user",
        "session_id": sid,
        "message": {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": c1, "is_error": not probe["thread_update_ok"], "content": rename_txt or "ok"},
                {"type": "tool_result", "tool_use_id": c2, "is_error": not probe["settings_inspect_ok"], "content": (settings_txt or "ok")[:600]},
                {"type": "tool_result", "tool_use_id": c3, "is_error": not probe["outline_report_ok"], "content": (outline_txt or "err")[:600]},
                {"type": "tool_result", "tool_use_id": c4, "is_error": not probe["checkpoint_ok"], "content": (checkpoint_txt or "err")[:600]},
                {"type": "tool_result", "tool_use_id": c5, "is_error": not probe["copy_items_ok"], "content": (copy_txt or "err")[:600]},
                {"type": "tool_result", "tool_use_id": c6, "is_error": not probe["copy_and_restore_ok"], "content": (restore_txt or "err")[:600]},
                {"type": "tool_result", "tool_use_id": c7, "is_error": not probe["board_render_ok"], "content": (render_txt or "err")[:600]},
            ],
        },
    })

    summary = (
        f"Mini-assignment complete on {os.name}.\n\n"
        f"- **MCP tools advertised:** {len(probe['tools_discovered'])} "
        f"(board_render={'board_render' in probe['tools_discovered']}, board_from_schematic={'board_from_schematic' in probe['tools_discovered']}, drc_diff={'drc_diff' in probe['tools_discovered']})\n"
        f"- **Standing `/goal` active:** {probe['goal_in_prompt']}\n"
        f"- **Board outline & render:** face_count={probe['outline_report'].get('face_count')}, PNG={probe['board_render'].get('width')}x{probe['board_render'].get('height')}\n"
        f"- **Checkpoint + copy + restore:** SHA-256 verified={probe['copy_and_restore_ok']}\n"
        f"- **Guardrails:** readonly_enforced={probe['guardrails_readonly_ok']}, repeated_read_nudge={probe['guardrails_nudge_ok']}\n"
        f"- **Proxy env injected (#1727):** `{probe['anthropic_base_url']}`"
    )
    emit({
        "type": "assistant",
        "session_id": sid,
        "message": {
            "id": f"m_final_{turn_n}",
            "role": "assistant",
            "model": "claude-mini-ci",
            "content": [{"type": "text", "text": summary}],
            "usage": {"input_tokens": 1400, "cache_read_input_tokens": 200, "cache_creation_input_tokens": 0, "output_tokens": 180},
        },
    })
    emit({
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": summary,
        "session_id": sid,
        "uuid": f"u-{os.getpid()}-{turn_n}",
        "duration_ms": 650,
        "num_turns": 1,
        "total_cost_usd": 0.01,
        "modelUsage": {
            "claude-mini-ci": {
                "inputTokens": 1400,
                "outputTokens": 180,
                "cacheReadInputTokens": 200,
                "cacheCreationInputTokens": 0,
                "costUSD": 0.01,
                "contextWindow": 200000,
            }
        },
        "usage": {"input_tokens": 1400, "cache_read_input_tokens": 200, "cache_creation_input_tokens": 0, "output_tokens": 180},
    })
'''


def _cbor_decode(buf: bytes, idx: int = 0):
    b = buf[idx]
    idx += 1
    major, ai = b >> 5, b & 0x1F
    if ai < 24:
        val = ai
    elif ai == 24:
        val = buf[idx]
        idx += 1
    elif ai == 25:
        val = struct.unpack("!H", buf[idx : idx + 2])[0]
        idx += 2
    elif ai == 26:
        val = struct.unpack("!I", buf[idx : idx + 4])[0]
        idx += 4
    elif ai == 27:
        val = struct.unpack("!Q", buf[idx : idx + 8])[0]
        idx += 8
    else:
        return None, len(buf)
    if major == 0:
        return val, idx
    if major == 1:
        return -1 - val, idx
    if major == 2:
        return buf[idx : idx + val], idx + val
    if major == 3:
        return buf[idx : idx + val].decode("utf-8", "replace"), idx + val
    if major == 4:
        arr = []
        for _ in range(val):
            v, idx = _cbor_decode(buf, idx)
            arr.append(v)
        return arr, idx
    if major == 5:
        d = {}
        for _ in range(val):
            k, idx = _cbor_decode(buf, idx)
            v, idx = _cbor_decode(buf, idx)
            d[k] = v
        return d, idx
    if major == 6:
        inner, idx = _cbor_decode(buf, idx)
        return ("tag", val, inner), idx
    if major == 7:
        if ai == 20:
            return False, idx
        if ai == 21:
            return True, idx
        if ai in (22, 23):
            return None, idx
        if ai == 26:
            return struct.unpack("!f", buf[idx - 4 : idx])[0], idx
        if ai == 27:
            return struct.unpack("!d", buf[idx - 8 : idx])[0], idx
    return None, idx


def _extract_kicad_info(obj, out: dict) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str) and (k.startswith("kicad.") or k.startswith("editor.kicad.")):
                out[k] = v
            else:
                _extract_kicad_info(v, out)
    elif isinstance(obj, list):
        for item in obj:
            _extract_kicad_info(item, out)


def _normalize_reply(obj) -> dict | None:
    if not isinstance(obj, dict):
        return None
    if obj.get("t") == "reply":
        return obj
    # Backplane dictionary-coded CBOR reply: key 1 = tag(6,5) ("reply"), key 2 = id, key 5 = ok.
    if obj.get(1) == ("tag", 6, 5) and 2 in obj:
        return {"t": "reply", "id": obj.get(2), "ok": bool(obj.get(5)), "raw": obj}
    return None


class SimpleJsonWs:
    """Minimal stdlib RFC 6455 JSON WebSocket client (zero external dependencies)."""

    def __init__(self, host: str, port: int, path: str, timeout: float = 20.0):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        self.sock.sendall(req)
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("WebSocket handshake EOF")
            buf += chunk
        head, self.extra = buf.split(b"\r\n\r\n", 1)
        if b"101" not in head.splitlines()[0]:
            raise RuntimeError(f"WebSocket handshake rejected: {head.decode('utf-8', 'replace')}")
        self.next_id = 100
        self.info: dict = {}

    def _read_exact(self, n: int) -> bytes:
        out = bytearray()
        if self.extra:
            take = min(n, len(self.extra))
            out.extend(self.extra[:take])
            self.extra = self.extra[take:]
        while len(out) < n:
            chunk = self.sock.recv(n - len(out))
            if not chunk:
                raise EOFError("WebSocket closed")
            out.extend(chunk)
        return bytes(out)

    def send_frame(self, opcode: int, data: bytes) -> None:
        mask = os.urandom(4)
        header = bytearray([0x80 | (opcode & 0x0F)])
        ln = len(data)
        if ln < 126:
            header.append(0x80 | ln)
        elif ln < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", ln))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", ln))
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self.sock.sendall(bytes(header) + masked)

    def recv_json(self, deadline: float) -> dict | None:
        chunks = bytearray()
        msg_opcode = None
        while time.time() < deadline:
            rem = max(0.2, deadline - time.time())
            self.sock.settimeout(rem)
            try:
                b1, b2 = self._read_exact(2)
            except socket.timeout:
                return None
            fin = bool(b1 & 0x80)
            op = b1 & 0x0F
            masked = bool(b2 & 0x80)
            ln = b2 & 0x7F
            if ln == 126:
                ln = struct.unpack("!H", self._read_exact(2))[0]
            elif ln == 127:
                ln = struct.unpack("!Q", self._read_exact(8))[0]
            mkey = self._read_exact(4) if masked else b""
            payload = self._read_exact(ln)
            if masked:
                payload = bytes(b ^ mkey[i % 4] for i, b in enumerate(payload))
            if op == 9:  # ping
                self.send_frame(10, payload)
                continue
            if op == 10:  # pong
                continue
            if op == 8:  # close
                return None
            if op in (1, 2):
                msg_opcode = op
                chunks = bytearray(payload)
            elif op == 0 and msg_opcode is not None:
                chunks.extend(payload)
            if fin and msg_opcode == 1:
                try:
                    obj = json.loads(chunks.decode("utf-8"))
                    if isinstance(obj, dict) and isinstance(obj.get("info"), dict):
                        self.info.update(obj["info"])
                    return obj
                except Exception:
                    return None
            if fin and msg_opcode == 2:
                try:
                    obj, _ = _cbor_decode(bytes(chunks), 0)
                    _extract_kicad_info(obj, self.info)
                    norm = _normalize_reply(obj)
                    if norm is not None:
                        return norm
                except Exception:
                    pass
        return None

    def wait_info(self, pred, timeout: float = 25.0) -> bool:
        if pred(self.info):
            return True
        deadline = time.time() + timeout
        while time.time() < deadline:
            frame = self.recv_json(min(deadline, time.time() + 1.0))
            if pred(self.info):
                return True
            if frame is None:
                time.sleep(0.1)
        return bool(pred(self.info))

    def rpc(self, method: str, params: dict | None = None, timeout: float = 20.0) -> dict:
        self.next_id += 1
        rid = self.next_id
        body = json.dumps({"id": rid, "m": method, "p": params or {}}).encode("utf-8")
        self.send_frame(1, body)
        deadline = time.time() + timeout
        while time.time() < deadline:
            frame = self.recv_json(deadline)
            if frame is None:
                break
            if frame.get("t") == "reply" and frame.get("id") == rid:
                return frame
        return {"ok": False, "error": f"timeout waiting for RPC reply to {method}"}

    def close(self) -> None:
        try:
            self.send_frame(8, b"")
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


def read_events(events_path: Path) -> list[dict]:
    if not events_path.is_file():
        return []
    out = []
    for line in events_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            out.append(json.loads(line))
        except Exception:
            pass
    return out


def wait_until(fn, timeout: float, step: float = 0.25):
    end = time.time() + timeout
    while time.time() < end:
        val = fn()
        if val:
            return val
        time.sleep(step)
    return None


def terminate_proc(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        if IS_WIN:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=10)
        else:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
    except Exception:
        pass


def seed_kicad_config_home(cfg_home: Path) -> None:
    """Seed an isolated KICAD_CONFIG_HOME so KiCad 10.99 skips its Welcome wizard and enables IPC."""
    common = {
        "meta": {"filename": "kicad_common.json", "version": 6},
        "api": {"enable_server": True, "interpreter_path": ""},
        "auto_backup": {"enabled": False},
        "do_not_show_again": {
            "data_collection_prompt": True,
            "env_var_overwrite_warning": True,
            "update_check_prompt": True,
        },
        "environment": {"vars": None},
        "input": {"center_on_zoom": False},
        "system": {
            "check_for_updates": False,
            "first_run_shown": True,
            "max_undo_items": 0,
            "editor_name": "",
        },
    }
    seeded_aui = {
        "design_blocks_panel_docked_width": 120,
        "design_blocks_show": False,
        "show_layer_manager": False,
        "show_net_inspector": False,
        "show_properties": False,
        "show_search": False,
        "show_schematic_hierarchy": False,
        "hierarchy_panel_docked_width": 120,
    }
    for ver in ("10.0", "10.99"):
        d = cfg_home / ver
        d.mkdir(parents=True, exist_ok=True)
        (d / "kicad_common.json").write_text(json.dumps(common, indent=2), encoding="utf-8")
        for fname, fver in (("pcbnew.json", 5), ("eeschema.json", 3)):
            ed = {
                "meta": {"filename": fname, "version": fver},
                "appearance": {"canvas_type": 2 if IS_WIN else 0},
                "graphics": {
                    "canvas_type": 2 if IS_WIN else 1,
                    "highlight_factor": 0.5,
                    "select_factor": 0.75,
                },
                "aui": seeded_aui,
                "window": {"maximized": False, "pos_x": 0, "pos_y": 0, "size_x": 900, "size_y": 650},
            }
            (d / fname).write_text(json.dumps(ed, indent=2), encoding="utf-8")
        (d / "sym-lib-table").write_text("(sym_lib_table\n  (version 7)\n)\n", encoding="utf-8")
        (d / "fp-lib-table").write_text("(fp_lib_table\n  (version 7)\n)\n", encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--hub", required=True)
    ap.add_argument("--gpui", required=True)
    ap.add_argument("--assets", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--port", type=int, default=13895)
    ap.add_argument("--kicad", action="store_true", help="Run real Backplane KiCad IPC, DRC, and embedded-launch E2E checks")
    args = ap.parse_args()

    out_dir = Path(args.out).resolve()
    shutil.rmtree(out_dir, ignore_errors=True)
    home_dir = out_dir / "home"
    proj_dir = out_dir / "proj"
    bin_dir = out_dir / "bin"
    for d in (home_dir, proj_dir, bin_dir):
        d.mkdir(parents=True, exist_ok=True)

    # 1. Seed a real KiCad board + schematic + 6-layer neon demo project + .backplane/intent.md read-only guardrail rule.
    (proj_dir / "mini.kicad_pcb").write_text(MINI_PCB, encoding="utf-8")
    (proj_dir / "mini-neon.kicad_pcb").write_text(MINI_NEON_PCB, encoding="utf-8")
    (proj_dir / "mini.kicad_sch").write_text(MINI_SCH, encoding="utf-8")
    (proj_dir / "mini.kicad_pro").write_text(
        json.dumps({"meta": {"filename": "mini.kicad_pro", "version": 1}}, indent=2) + "\n",
        encoding="utf-8",
    )
    (proj_dir / "README.md").write_text("# Mini Assignment Fixture\n", encoding="utf-8")
    (proj_dir / ".backplane").mkdir(parents=True, exist_ok=True)
    (proj_dir / ".backplane" / "intent.md").write_text("# Goal\nMini CI board\n\n# Notes\n- never edit: protected/\n", encoding="utf-8")
    (proj_dir / "protected").mkdir(parents=True, exist_ok=True)
    (proj_dir / "protected" / "golden.txt").write_text("do not touch\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=proj_dir, check=False)
    subprocess.run(["git", "add", "."], cwd=proj_dir, check=False)
    subprocess.run(
        ["git", "-c", "user.email=ci@example.invalid", "-c", "user.name=ci", "commit", "-qm", "init"],
        cwd=proj_dir,
        check=False,
    )

    # 2. Install cross-platform stand-in `claude` CLI in BACKPLANE_AGENTS.
    standin_py = bin_dir / "standin_mini.py"
    standin_py.write_text(STANDIN_AGENT_CODE, encoding="utf-8")
    if IS_WIN:
        # On Windows, write ONLY claude.cmd invoking sys.executable directly so bare `claude`
        # with `#!/usr/bin/env python3` cannot shadow it and trigger Windows error 9009.
        claude_cmd = bin_dir / "claude.cmd"
        claude_cmd.write_text(f'@echo off\r\n"{sys.executable}" "{standin_py}" %*\r\n', encoding="ascii")
    else:
        claude_sh = bin_dir / "claude"
        claude_sh.write_text(STANDIN_AGENT_CODE, encoding="utf-8")
        claude_sh.chmod(0o755)
        standin_py.chmod(0o755)

    probe_path = out_dir / "agent-probe.json"
    hub_log_path = out_dir / "hub.log"
    gpui_log_path = out_dir / "gpui.log"
    shot_path = out_dir / "mini-assignment.png"

    checks: list[dict] = []

    def record(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})
        print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}", flush=True)

    env = dict(os.environ)
    env["BACKPLANE_AGENTS"] = str(bin_dir)
    env["BACKPLANE_NO_UPDATE"] = "1"
    target_goal = "Verify all Wave 4 MCP tools and guardrails"
    env["BP_MINI_PROBE"] = str(probe_path)
    env["BP_MINI_TITLE"] = TARGET_TITLE
    env["BP_MINI_GOAL"] = target_goal
    env.pop("BACKPLANE_COPY", None)
    env.pop("BACKPLANE_AGENT_OWNER", None)
    if args.kicad:
        kicad_cfg = out_dir / "kicad-cfg"
        seed_kicad_config_home(kicad_cfg)
        env["KICAD_CONFIG_HOME"] = str(kicad_cfg)
        # Also mirror under XDG_CONFIG_HOME/kicad for any KiCad subprocess reading XDG directly
        if not IS_WIN:
            seed_kicad_config_home(kicad_cfg / "kicad")

    winlist = mac_winlist_tool(out_dir) if IS_MAC else None
    ours: list[int] = []  # macOS: every process this run started, so none is left on the runner's desktop

    hub_proc: subprocess.Popen | None = None
    gpui_proc: subprocess.Popen | None = None
    embed_proc: subprocess.Popen | None = None
    hub_log_f = None
    gpui_log_f = None
    embed_log_f = None
    ws: SimpleJsonWs | None = None
    ws_json: SimpleJsonWs | None = None

    try:
        # 3. Start backplane-hub (--no-tailscale also exercises #1921 live!).
        t0 = time.time()
        hub_log_f = open(hub_log_path, "wb")
        hub_cmd = [
            os.path.abspath(args.hub),
            "--home", str(home_dir),
            "--port", str(args.port),
            "--host", "127.0.0.1",
            "--no-tailscale",
            "--foreground",
            "--headless",
        ]
        kw = {"creationflags": subprocess.CREATE_NO_WINDOW} if IS_WIN else {}
        hub_proc = subprocess.Popen(hub_cmd, env=env, cwd=proj_dir, stdout=hub_log_f, stderr=subprocess.STDOUT, **kw)

        def hub_ready() -> bool:
            if not (home_dir / "token").is_file():
                return False
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{args.port}/hello", timeout=2) as r:
                    return r.status == 200
            except Exception:
                return False

        up = bool(wait_until(hub_ready, 30.0))
        record("hub_boot", up, f"answered /hello HTTP 200 in {time.time() - t0:.2f}s (pid={hub_proc.pid})")
        if not up:
            return 1

        token = (home_dir / "token").read_text(encoding="utf-8").strip()
        ws = SimpleJsonWs("127.0.0.1", args.port, f"/ws?view=1&mobile=1&token={token}")

        # 4. Configure fine-tune capture + auto_build + #1727 proxy URL + #28 kicad.autorouter via live RPC.
        r_ft1 = ws.rpc("setting.set", {"key": "fine-tune.capture", "value": "on"})
        r_ft2 = ws.rpc("setting.set", {"key": "fine-tune.capture.auto_build", "value": "on"})
        r_prx = ws.rpc("setting.set", {"key": "proxy.claude.url", "value": PROXY_TEST_URL})
        r_bad = ws.rpc("setting.set", {"key": "proxy.claude.url", "value": "ftp://invalid.example"})
        ok_settings = bool(r_ft1.get("ok") and r_ft2.get("ok") and r_prx.get("ok") and (not r_bad.get("ok")))
        record(
            "settings_and_proxy_rpc",
            ok_settings,
            f"ft={r_ft1.get('ok')} auto={r_ft2.get('ok')} proxy_ok={r_prx.get('ok')} bad_url_rejected={not r_bad.get('ok')}",
        )

        r_ar_ok = ws.rpc("setting.set", {"key": "kicad.autorouter", "value": "tscircuit"})
        r_ar_bad = ws.rpc("setting.set", {"key": "kicad.autorouter", "value": "invalid-engine"})
        r_ar_rst = ws.rpc("setting.set", {"key": "kicad.autorouter", "value": "builtin"})
        record(
            "autorouter_setting_rpc",
            bool(r_ar_ok.get("ok") and (not r_ar_bad.get("ok")) and r_ar_rst.get("ok")),
            f"tscircuit={r_ar_ok.get('ok')} invalid_rejected={not r_ar_bad.get('ok')} builtin={r_ar_rst.get('ok')}",
        )

        ep_path = home_dir / "mcp" / "endpoint.json"
        ep_ready = bool(wait_until(lambda: ep_path.is_file(), 10.0))
        ep_obj = json.loads(ep_path.read_text(encoding="utf-8")) if ep_ready else {}
        ep_port = int(ep_obj.get("port") or 0)
        ep_secret = str(ep_obj.get("secret") or "")
        record(
            "mcp_endpoint_persisted",
            ep_ready and ep_port > 0 and len(ep_secret) == 64,
            f"file={ep_ready} port={ep_port} secret_len={len(ep_secret)}",
        )

        # 5. Add KiCad project, create thread, set full-access, and run the mini-assignment turn.
        proj_slashed = str(proj_dir).replace("\\", "/")
        ws.rpc("project.add", {"path": proj_slashed})
        events_path = home_dir / "events.jsonl"
        proj_ev = wait_until(
            lambda: next((e for e in read_events(events_path) if e.get("$") == "ProjectCreated"), None),
            15.0,
        )
        proj_id = proj_ev["id"] if proj_ev else ""
        r_th = ws.rpc("thread.create", {"project": proj_id, "title": "Mini-Assignment Draft", "env": "local", "provider": "claude"}) if proj_id else {}
        tid = r_th.get("thread") or (r_th.get("raw") or {}).get(8) or r_th.get("result", {}).get("thread") or ""
        if not tid:
            th_ev = wait_until(
                lambda: next(
                    (e for e in reversed(read_events(events_path)) if e.get("$") == "ThreadCreated" and e.get("provider") == "claude"),
                    None,
                ),
                10.0,
            )
            tid = th_ev["id"] if th_ev else ""
        record("project_and_thread", bool(proj_id and tid), f"project={proj_id} thread={tid}")
        if not (proj_id and tid):
            return 1

        ws.rpc("thread.modes", {"thread": tid, "runtime": "full-access"})
        ws.rpc("thread.pin", {"thread": tid, "pinned": True})
        r_goal = ws.rpc("thread.goal", {"thread": tid, "text": target_goal})
        ws.rpc("thread.mission", {"thread": tid, "on": True})
        r_turn = ws.rpc(
            "turn.start",
            {
                "thread": tid,
                "text": "Run the Backplane mini-assignment: discover MCP tools, rename this thread, inspect settings, and write mini-assignment-output.md.",
            },
        )

        done_ev = wait_until(
            lambda: next(
                (
                    e
                    for e in reversed(read_events(events_path))
                    if e.get("$") == "TurnChanged" and e.get("thread") == tid and e.get("state") in ("completed", "failed", "interrupted")
                ),
                None,
            ),
            45.0,
        )
        turn_state = done_ev.get("state") if done_ev else "timeout"
        all_evs = read_events(events_path)
        has_usage = any(e.get("$") == "TurnUsage" and e.get("thread") == tid for e in all_evs)
        record("turn_completed", turn_state == "completed" and has_usage, f"start_ok={r_turn.get('ok')} state={turn_state} TurnUsage={has_usage}")

        # 6. Inspect agent probe (proxy env #1727 + /goal + MCP tools/list + Wave 2-4 tools + guardrails).
        probe = json.loads(probe_path.read_text(encoding="utf-8")) if probe_path.is_file() else {}
        goal_ev_ok = any(
            e.get("$") == "SettingSet" and e.get("key") == f"goal.{tid}" and e.get("value") == target_goal
            for e in all_evs
        )
        record(
            "goal_mode_rpc",
            bool(r_goal.get("ok") and goal_ev_ok and probe.get("goal_in_prompt")),
            f"rpc_ok={r_goal.get('ok')} SettingSet={goal_ev_ok} prompt_has_goal={probe.get('goal_in_prompt')}",
        )

        record(
            "proxy_env_injected_1727",
            probe.get("anthropic_base_url") == PROXY_TEST_URL,
            f"ANTHROPIC_BASE_URL={probe.get('anthropic_base_url')!r}",
        )

        tools = set(probe.get("tools_discovered") or [])
        required_tools = {
            "thread_update",
            "settings_inspect",
            "kicad_edit",
            "viewer_render",
            "checkpoint",
            "restore",
            "outline_report",
            "copy_items",
            "drc_diff",
            "board_render",
            "board_from_schematic",
        }
        missing_tools = sorted(required_tools - tools)
        record(
            "mcp_tools_list",
            bool(probe.get("mcp_url_present")) and not missing_tools,
            f"count={len(tools)} missing={missing_tools}",
        )

        renamed = any(
            e.get("$") == "ThreadRenamed"
            and (e.get("thread") == tid or e.get("id") == tid)
            and e.get("title") == TARGET_TITLE
            for e in all_evs
        )
        deliverable_ok = (proj_dir / "mini-assignment-output.md").is_file()
        record(
            "mcp_tool_calls_and_deliverable",
            bool(probe.get("thread_update_ok") and probe.get("settings_inspect_ok") and renamed and deliverable_ok),
            f"thread_update={probe.get('thread_update_ok')} ThreadRenamed={renamed} settings_inspect={probe.get('settings_inspect_ok')} deliverable={deliverable_ok} errs={probe.get('errors')}",
        )

        or_obj = probe.get("outline_report") or {}
        record(
            "mcp_outline_report",
            bool(probe.get("outline_report_ok")),
            f"faces={or_obj.get('face_count')} open_gaps={len(or_obj.get('open_gaps') or [])} area={((or_obj.get('faces') or [{}])[0]).get('area_mm2')}",
        )

        cp_manifest = proj_dir / ".backplane" / "checkpoints" / "pre-edit" / "manifest.json"
        cp_obj = probe.get("checkpoint") or {}
        record(
            "mcp_checkpoint",
            bool(probe.get("checkpoint_ok")) and cp_manifest.is_file(),
            f"label={cp_obj.get('label')} sha256={str(cp_obj.get('board_sha256') or '')[:12]} manifest_on_disk={cp_manifest.is_file()}",
        )

        ci_obj = probe.get("copy_items") or {}
        record(
            "mcp_copy_items",
            bool(probe.get("copy_items_ok")),
            f"dry_run={ci_obj.get('dry_run')} copied={ci_obj.get('copied_count')} counts={ci_obj.get('counts')} bbox={ci_obj.get('bbox')}",
        )

        cr_obj = probe.get("copy_and_restore") or {}
        record(
            "mcp_copy_and_restore",
            bool(probe.get("copy_and_restore_ok")),
            f"pre={cr_obj.get('pre_sha')} mid={cr_obj.get('mid_sha')} post={cr_obj.get('post_sha')}",
        )

        br_obj = probe.get("board_render") or {}
        record(
            "mcp_board_render",
            bool(probe.get("board_render_ok")),
            f"size={br_obj.get('width')}x{br_obj.get('height')} png_magic={br_obj.get('png_magic')}",
        )

        brn_obj = probe.get("board_render_neon") or {}
        neon_src = Path(brn_obj.get("path") or "") if brn_obj.get("path") else None
        neon_pitch_black_bg = False
        neon_colors = 0
        if neon_src and neon_src.is_file():
            shutil.copy2(neon_src, out_dir / "neon-board-render.png")
            from PIL import Image as _NImg
            _nim = _NImg.open(neon_src).convert("RGB")
            # Sample an empty interior background pixel (near 2,2 inside 0..80mm board where no copper lies)
            neon_pitch_black_bg = _nim.getpixel((20, 20)) == (0, 0, 0)
            neon_colors = len(_nim.getcolors(maxcolors=200000) or [])
        record(
            "mcp_board_render_neon",
            bool(probe.get("board_render_neon_ok")) and neon_pitch_black_bg and neon_colors >= 6,
            f"size={brn_obj.get('width')}x{brn_obj.get('height')} pitch_black_bg={neon_pitch_black_bg} unique_colors={neon_colors}",
        )

        brs_obj = probe.get("board_render_sch") or {}
        record(
            "mcp_board_render_schematic",
            bool(probe.get("board_render_sch_ok")),
            f"size={brs_obj.get('width')}x{brs_obj.get('height')} png_magic={brs_obj.get('png_magic')}",
        )

        rf_obj = probe.get("reserved_filename") or {}
        record(
            "mcp_reserved_filename_2005",
            bool(probe.get("reserved_filename_ok")),
            f"{rf_obj}",
        )

        gr_obj = probe.get("guardrails_readonly") or {}
        record(
            "mcp_guardrails_readonly",
            bool(probe.get("guardrails_readonly_ok")),
            f"{gr_obj}",
        )

        record(
            "mcp_guardrails_repeated_read",
            bool(probe.get("guardrails_nudge_ok")),
            f"nudge={probe.get('guardrails_nudge', '')[:90]!r}",
        )

        # 7. Run a 2nd turn with a human-correction cue so fine-tune export mines both SFT + DPO pairs!
        r_turn2 = ws.rpc(
            "turn.start",
            {
                "thread": tid,
                "text": "Actually it would be better if you double-check the ground return path and confirm reserved filenames stay blocked.",
            },
        )
        turn2_done = bool(
            wait_until(
                lambda: sum(
                    1
                    for e in read_events(events_path)
                    if e.get("$") == "TurnChanged" and e.get("thread") == tid and e.get("state") == "completed"
                )
                >= 2,
                30.0,
            )
        )

        time.sleep(0.3)
        ws.rpc("finetune.export", {})
        manifest_path = home_dir / "fine-tune" / "datasets" / "latest" / "manifest.json"

        def read_manifest_2turns():
            if not manifest_path.is_file():
                return None
            try:
                m = json.loads(manifest_path.read_text(encoding="utf-8"))
                return m if m.get("turns_total", 0) >= 2 else None
            except Exception:
                return None

        manifest = wait_until(read_manifest_2turns, 6.0)
        if manifest is None:
            ws.rpc("finetune.export", {})
            manifest = wait_until(read_manifest_2turns, 12.0)
        if manifest is None and manifest_path.is_file():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest = manifest or {}
        episodes = glob.glob(str(home_dir / "fine-tune" / "episodes" / "**" / "*.jsonl"), recursive=True)
        ds = manifest.get("datasets", {})
        ft_ok = (
            len(episodes) >= 1
            and manifest.get("episodes_usable", 0) >= 1
            and ds.get("sft", {}).get("train", 0) >= 1
            and ds.get("sft_thinking", {}).get("train", 0) >= 1
            and ds.get("tool_use", {}).get("train", 0) >= 1
        )
        record(
            "finetune_capture_and_export",
            ft_ok,
            f"episodes={len(episodes)} usable={manifest.get('episodes_usable')} turns={manifest.get('turns_total')} sft={ds.get('sft', {}).get('train')} sft_think={ds.get('sft_thinking', {}).get('train')} tool_use={ds.get('tool_use', {}).get('train')}",
        )

        dpo_ds = ds.get("dpo", {})
        dpo_hc = (dpo_ds.get("breakdown") or {}).get("human_correction", 0)
        record(
            "finetune_multiturn_dpo",
            bool(r_turn2.get("ok") and turn2_done and dpo_ds.get("train", 0) >= 1 and dpo_hc >= 1),
            f"turn2_ok={r_turn2.get('ok')} turn2_done={turn2_done} dpo_train={dpo_ds.get('train')} human_correction={dpo_hc}",
        )

        # 7b. PR #26 live proof: stop backplane-hub, restart on the same --home, verify <home>/mcp/endpoint.json
        # kept the exact same (port, secret) AND pre-restart MCP URL + Bearer header still answers tools/list HTTP 200!
        ws.close()
        ws = None
        terminate_proc(hub_proc)
        try:
            hub_proc.wait(timeout=10)
        except Exception:
            pass
        if hub_log_f is not None:
            hub_log_f.close()
        time.sleep(0.5)
        hub_log_f = open(hub_log_path, "ab")
        hub_proc = subprocess.Popen(hub_cmd, env=env, cwd=proj_dir, stdout=hub_log_f, stderr=subprocess.STDOUT, **kw)
        restarted_up = bool(wait_until(hub_ready, 30.0))
        ep2_obj = json.loads(ep_path.read_text(encoding="utf-8")) if ep_path.is_file() else {}
        ep2_port = int(ep2_obj.get("port") or 0)
        ep2_secret = str(ep2_obj.get("secret") or "")
        saved_mcp_url = str(probe.get("mcp_url") or "")
        saved_mcp_headers = dict(probe.get("mcp_headers") or {"Content-Type": "application/json"})

        def probe_pre_restart_mcp():
            if not saved_mcp_url:
                return None
            try:
                payload = json.dumps({"jsonrpc": "2.0", "id": 999, "method": "tools/list", "params": {}}).encode("utf-8")
                req = urllib.request.Request(saved_mcp_url, data=payload, headers=saved_mcp_headers, method="POST")
                with urllib.request.urlopen(req, timeout=5) as resp:
                    if resp.status != 200:
                        return None
                    body = json.loads(resp.read().decode("utf-8"))
                    tools_after = body.get("result", {}).get("tools", [])
                    return len(tools_after) if len(tools_after) >= 10 else None
            except Exception:
                return None

        mcp_reuse_count = wait_until(probe_pre_restart_mcp, 10.0) if restarted_up else None
        record(
            "hub_restart_mcp_reuse",
            bool(restarted_up and ep2_port == ep_port and ep2_secret == ep_secret and (mcp_reuse_count or 0) >= 10),
            f"restarted={restarted_up} same_port={ep2_port == ep_port}({ep2_port}) same_secret={ep2_secret == ep_secret} tools_after_restart={mcp_reuse_count}",
        )

        # 7b. The stand-in agent scoped a mission in its second turn and left it waiting for the person (only a thread's own agent
        #     process may change things), so the client's picture below shows a mission in its orchestrator's thread.
        m_path = Path(str(probe_path) + ".mission.json")
        m_did = json.loads(m_path.read_text(encoding="utf-8")) if m_path.is_file() else {}
        m_step = lambda k: (bool((m_did.get(k) or {}).get("ok")), (m_did.get(k) or {}).get("said") or {})
        (mc_ok, mc), (mk_ok, mk), (mp_ok, mp), (ms_ok, ms) = m_step("create"), m_step("contract"), m_step("plan"), m_step("status")
        ms_txt = json.dumps(ms)
        record(
            "mission_scoped_and_waiting",
            mc_ok and mk_ok and mp_ok and ms_ok and "waiting for the person" in ms_txt,
            f"create={mc_ok} contract={mk_ok} assertions={mk.get('assertions')} plan={mp_ok} status={ms_ok} said={ms_txt[:260]}"
            + ("" if (mc_ok and mk_ok and mp_ok) else f" errors={[x.get('error') for x in (mc, mk, mp)]}"),
        )

        # 8. Launch real backplane-gpui onto the completed mini-assignment workspace + capture screenshot!
        script_path = out_dir / "gpui-script.json"
        script_path.write_text(json.dumps([{"select": 0}, {"wait": 20000}]), encoding="utf-8")
        gpui_env = dict(env)
        gpui_env["BACKPLANE_GPUI_ASSETS"] = os.path.abspath(args.assets)
        gpui_env["BACKPLANE_GPUI_SIZE"] = "1280x800"
        gpui_log_f = open(gpui_log_path, "wb")
        gpui_cmd = [
            os.path.abspath(args.gpui),
            "--url", f"http://127.0.0.1:{args.port}",
            "--token-file", str(home_dir / "token"),
            "--theme", "dark",
            "--script", str(script_path),
            "--exit-after", "14",
        ]
        gpui_proc = subprocess.Popen(gpui_cmd, env=gpui_env, cwd=out_dir, stdout=gpui_log_f, stderr=subprocess.STDOUT)

        def gpui_usable() -> bool:
            if not gpui_log_path.is_file():
                return False
            txt = gpui_log_path.read_text(encoding="utf-8", errors="replace")
            return '"event":"usable"' in txt and '"event":"first_frame"' in txt

        rendered = bool(wait_until(gpui_usable, 12.0, step=0.25))
        time.sleep(2.5)  # allow thread content & rename to paint cleanly

        grab(shot_path, winlist, [gpui_proc.pid], gpui_proc.pid)

        try:
            gpui_proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            terminate_proc(gpui_proc)

        gpui_txt = gpui_log_path.read_text(encoding="utf-8", errors="replace") if gpui_log_path.is_file() else ""
        missing_assets = [l for l in gpui_txt.splitlines() if "asset_missing" in l]
        hub_conn = '"hub_connected"' in gpui_txt
        record(
            "gpui_connected_and_rendered",
            rendered and hub_conn and not missing_assets,
            f"connected={hub_conn} first_frame_and_usable={rendered} asset_missing={len(missing_assets)}",
        )

        # 9. Verify screenshot pixel diversity / non-black content.
        from PIL import Image, ImageStat

        im = Image.open(shot_path).convert("RGB")
        w, h = im.size
        st = ImageStat.Stat(im)
        mean = tuple(round(x, 2) for x in st.mean)
        colors = len(im.getcolors(maxcolors=200000) or [])
        non_black = sum(1 for px in im.getdata() if px[0] > 8 or px[1] > 8 or px[2] > 8)
        pct = round(100.0 * non_black / (w * h), 2)
        shot_ok = w >= 800 and h >= 600 and pct >= 5.0 and colors >= 20
        record("screenshot_verified", shot_ok, f"size={w}x{h} mean_rgb={mean} unique_colors={colors} non_black_pct={pct}%")

        embed_metric: dict = {}
        embed_log_tail: list[str] = []
        if args.kicad:
            # 9a. Verify Backplane KiCad fork on PATH (version --format about + api-server --help).
            about_proc = subprocess.run(
                ["kicad-cli", "version", "--format", "about"],
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
            )
            about_txt = (about_proc.stdout or "") + (about_proc.stderr or "")
            api_proc = subprocess.run(
                ["kicad-cli", "api-server", "--help"],
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
            )
            cli_ok = (about_proc.returncode == 0) and ("10.99.0-bp.13" in about_txt) and (api_proc.returncode == 0)
            about_line = next((l.strip() for l in about_txt.splitlines() if "Version:" in l), about_txt.strip()[:120])
            record("kicad_cli_and_ipc_probe", cli_ok, f"rc=({about_proc.returncode},{api_proc.returncode}) {about_line}")

            # 9b. Verify backplane-hub automatically detected Backplane KiCad 10.99.0-bp.13.x on PATH + IPC caps.
            # Plain /ws?token=... runs hub's wire() stream (CBOR with full info_frame()); /ws?data=1&enc=json handles JSON RPCs.
            ws_info = SimpleJsonWs("127.0.0.1", args.port, f"/ws?token={token}")
            try:
                rt_ok = ws_info.wait_info(
                    lambda info: info.get("kicad.status") == "ok" and "bp.13" in str(info.get("kicad.version") or ""),
                    timeout=30.0,
                )
                rt_status = ws_info.info.get("kicad.status")
                rt_version = ws_info.info.get("kicad.version")
                rt_caps = str(ws_info.info.get("kicad.caps") or "")
            finally:
                ws_info.close()
            record(
                "kicad_hub_runtime_detected",
                rt_ok,
                f"status={rt_status} version={rt_version} caps={rt_caps[:80]}",
            )

            # 9c. Run real kicad-cli PCB DRC through backplane-hub's kicad.checks.run / kicad.checks.list RPCs.
            ws_json = SimpleJsonWs("127.0.0.1", args.port, f"/ws?data=1&enc=json&token={token}")
            mini_pro = str(proj_dir / "mini.kicad_pro")
            r_drc_run = ws_json.rpc("kicad.checks.run", {"project": mini_pro, "source": "drc"}, timeout=20.0)
            drc_summary: dict = {}

            def poll_drc():
                nonlocal drc_summary
                r = ws_json.rpc("kicad.checks.list", {"project": mini_pro, "source": "drc"}, timeout=10.0)
                if not r.get("ok"):
                    return None
                res = r.get("result") or {}
                summ = (res.get("summary") or {}).get("drc") or {}
                drc_summary = summ
                st_word = summ.get("state")
                if st_word in ("fresh", "failed"):
                    return summ
                return None

            drc_done = wait_until(poll_drc, 45.0, step=0.5) if r_drc_run.get("ok") else None
            drc_ok = bool(
                r_drc_run.get("ok")
                and isinstance(drc_done, dict)
                and drc_done.get("state") == "fresh"
                and drc_done.get("has_result") is True
            )
            record(
                "kicad_drc_rpc_verified",
                drc_ok,
                f"run_ok={r_drc_run.get('ok')} state={drc_summary.get('state')} has_result={drc_summary.get('has_result')} counts={drc_summary.get('counts')} took_ms={drc_summary.get('took_ms')} reason={drc_summary.get('reason')}",
            )

            # 9d. Launch real embedded KiCad inside backplane-gpui via kiapi.backplane.embed IPC + capture screenshot!
            embed_script_path = out_dir / "gpui-embed-script.json"
            embed_log_path = out_dir / "gpui-embed.log"
            embed_shot_path = out_dir / "embedded-kicad.png"
            embed_slow = IS_WIN or IS_MAC
            embed_wait_ms = 95000 if embed_slow else 45000
            embed_exit_s = 130 if embed_slow else 70
            embed_poll_s = 115.0 if embed_slow else 60.0
            attach_cmd = {"attach": "board", "tag": "ci-attach"}
            if IS_WIN:
                attach_cmd["why"] = "auto"
            embed_script_path.write_text(
                json.dumps([
                    {"select": 0},
                    {"wait": 1500},
                    {"view": "board"},
                    {"wait": 1500},
                    {"kicad": attach_cmd},
                    {"kicad": {"wait_painted": embed_wait_ms, "kind": "PCB", "min_painted": 5, "tag": "ci-embed"}},
                    {"wait": 6000},
                ]),
                encoding="utf-8",
            )
            embed_env = dict(gpui_env)
            embed_env["BACKPLANE_KICAD_DEBUG"] = "1"
            embed_log_f = open(embed_log_path, "wb")
            embed_cmd = [
                os.path.abspath(args.gpui),
                "--url", f"http://127.0.0.1:{args.port}",
                "--token-file", str(home_dir / "token"),
                "--theme", "dark",
                "--script", str(embed_script_path),
                "--exit-after", str(embed_exit_s),
            ]
            embed_proc = subprocess.Popen(embed_cmd, env=embed_env, cwd=out_dir, stdout=embed_log_f, stderr=subprocess.STDOUT)

            def find_embed_metric():
                if not embed_log_path.is_file():
                    return None
                for line in embed_log_path.read_text(encoding="utf-8", errors="replace").splitlines():
                    if '"tag":"ci-embed"' in line or '"tag": "ci-embed"' in line:
                        idx = line.find("{")
                        if idx >= 0:
                            try:
                                return json.loads(line[idx:])
                            except Exception:
                                pass
                return None

            embed_metric = wait_until(find_embed_metric, embed_poll_s, step=0.5) or {}
            time.sleep(1.5)  # let embedded PCB canvas settle before grabbing screenshot

            if IS_MAC:
                ours = proc_family([hub_proc.pid, embed_proc.pid])
            grab(embed_shot_path, winlist, [hub_proc.pid, embed_proc.pid], embed_proc.pid)

            # Close embedded KiCad cleanly so zero orphan KiCad windows remain on the GUI runner.
            try:
                ws_json.rpc("editor.kicad.close", {"project": mini_pro, "save": "discard"}, timeout=10.0)
            except Exception:
                pass
            terminate_proc(embed_proc)
            try:
                embed_proc.wait(timeout=10)
            except Exception:
                pass
            if embed_log_path.is_file():
                embed_log_tail = embed_log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-30:]

            e_state = embed_metric.get("state")
            e_mode = embed_metric.get("mode")
            e_shown = int(embed_metric.get("shown") or 0)
            e_holder = int(embed_metric.get("holder") or 0)
            e_dialogs = embed_metric.get("dialogs") or []
            e_wait = embed_metric.get("wait_ms")
            e_im = Image.open(embed_shot_path).convert("RGB") if embed_shot_path.is_file() else None
            e_pct = 0.0
            e_colors = 0
            if e_im is not None:
                ew, eh = e_im.size
                e_colors = len(e_im.getcolors(maxcolors=200000) or [])
                e_non_black = sum(1 for px in e_im.getdata() if px[0] > 8 or px[1] > 8 or px[2] > 8)
                e_pct = round(100.0 * e_non_black / (ew * eh), 2)
            embed_ok = (
                e_state == "ready"
                and e_mode == "fork"
                and e_shown > 0
                and e_holder > 0
                and len(e_dialogs) == 0
                and e_im is not None
                and e_pct >= 5.0
                and e_colors >= 20
                and (not IS_MAC or int(e_wait or 0) < embed_wait_ms)  # macOS: the wait must end by itself, not by running out
            )
            record(
                "kicad_embedded_launch_verified",
                embed_ok,
                f"state={e_state} mode={e_mode} shown={e_shown} holder={e_holder} dialogs={len(e_dialogs)} wait_ms={e_wait} non_black_pct={e_pct}% colors={e_colors}",
            )

        # 9e. The mission at work: the person says yes (ask.answer, as the client's button does), the hub starts the first two tasks in
        #     fresh threads (stand-in workers, at work for a while), and the client is pictured meanwhile.
        run_shot_path = out_dir / "mission-running.png"
        run_log_path = out_dir / "gpui-mission.log"

        def hub_events(kind: str) -> list[dict]:
            out = []
            try:
                for line in (home_dir / "events.jsonl").read_text(encoding="utf-8", errors="replace").splitlines():
                    if f'"{kind}"' in line:
                        try:
                            out.append(json.loads(line))
                        except Exception:
                            pass
            except Exception:
                pass
            return out

        # the asks open now, read in the log's order: an ask closed and opened again under its id (a restart does that) is open
        ask_open: dict = {}
        ask_seen = 0
        try:
            for line in (home_dir / "events.jsonl").read_text(encoding="utf-8", errors="replace").splitlines():
                if '"AskOpened"' in line or '"AskClosed"' in line:
                    try:
                        e = json.loads(line)
                    except Exception:
                        continue
                    if e.get("$") == "AskOpened":
                        ask_seen += 1
                        ask_open[e.get("id")] = e.get("tool")
                    elif e.get("$") == "AskClosed":
                        ask_open.pop(e.get("id"), None)
        except Exception as e:
            print(f"[mission] could not read the hub's log: {e!r}", flush=True)
        asks = [i for i, tool in ask_open.items() if tool == "mission_approve"]
        approved = False
        approve_said = ""
        tasks_before = len(hub_events("TaskDelegated"))
        if asks:
            try:
                ws_run = SimpleJsonWs("127.0.0.1", args.port, f"/ws?data=1&enc=json&token={token}")
                try:
                    r_yes = ws_run.rpc("ask.answer", {"ask": asks[-1], "answer": "Approve and start"}, timeout=15.0)
                    approved = bool(r_yes.get("ok", True)) and not r_yes.get("error")
                    approve_said = json.dumps(r_yes)[:160]
                finally:
                    ws_run.close()
            except Exception as e:
                approve_said = repr(e)[:160]
        started = wait_until(lambda: len(hub_events("TaskDelegated")) >= tasks_before + 2, 25.0, step=0.5) if approved else None

        # 9f. The person's own controls of the mission: Pause, then Resume, as a row's button of the thread's panel sends them
        #     (work.act, the request a phone sends; the desktop client's button reaches the same hub method). Done now, while the
        #     stand-in workers are at work for a good while yet, and before the client is pictured: the mission's own record in the
        #     hub's log says it paused as the person's pause, and then that it runs again.
        def mission_now() -> dict:
            mid = str(mc.get("missionId") or "")
            last: dict = {}
            for e in hub_events("SettingSet"):
                if mid and e.get("key") == f"mission.{mid}":
                    try:
                        last = json.loads(e.get("value") or "{}")
                    except Exception:
                        pass
            return last

        ctl_paused = False
        ctl_resumed = False
        ctl_said = ""
        if started:
            try:
                m_live = mission_now()
                ws_ctl = SimpleJsonWs("127.0.0.1", args.port, f"/ws?data=1&enc=json&token={token}")
                try:
                    def press(act: str) -> dict:
                        return ws_ctl.rpc("work.act", {"thread": m_live.get("thread", ""), "act": act, "value": m_live.get("id", "")}, timeout=15.0)
                    r_pause = press("mission-pause")
                    ctl_paused = bool(wait_until(lambda: (lambda m: m.get("state") == "paused" and m.get("by_person") is True)(mission_now()), 10.0))
                    r_resume = press("mission-resume")
                    ctl_resumed = ctl_paused and bool(wait_until(lambda: (lambda m: m.get("state") == "running" and not m.get("by_person"))(mission_now()), 10.0))
                    ctl_said = f"state_before={m_live.get('state')} pause={json.dumps(r_pause)[:120]} resume={json.dumps(r_resume)[:120]}"
                finally:
                    ws_ctl.close()
            except Exception as e:
                ctl_said = repr(e)[:160]
        run_rendered = False
        run_pct = 0.0
        if started:
            run_script = out_dir / "gpui-mission-script.json"
            run_script.write_text(json.dumps([{"select": 0}, {"wait": 14000}]), encoding="utf-8")
            run_log_f = open(run_log_path, "wb")
            run_proc = subprocess.Popen(
                [os.path.abspath(args.gpui), "--url", f"http://127.0.0.1:{args.port}", "--token-file", str(home_dir / "token"), "--theme", "dark",
                 "--script", str(run_script), "--exit-after", "12"],
                env=gpui_env, cwd=out_dir, stdout=run_log_f, stderr=subprocess.STDOUT)
            try:
                def run_usable() -> bool:
                    txt = run_log_path.read_text(encoding="utf-8", errors="replace") if run_log_path.is_file() else ""
                    return '"event":"usable"' in txt and '"event":"first_frame"' in txt
                run_rendered = bool(wait_until(run_usable, 12.0, step=0.25))
                time.sleep(3.0)
                grab(run_shot_path, winlist, [run_proc.pid], run_proc.pid)
                try:
                    run_proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    pass
            finally:
                terminate_proc(run_proc)
                run_log_f.close()
            if run_shot_path.is_file():
                r_im = Image.open(run_shot_path).convert("RGB")
                run_pct = round(100.0 * sum(1 for px in r_im.getdata() if px[0] > 8 or px[1] > 8 or px[2] > 8) / (r_im.size[0] * r_im.size[1]), 2)
        delegated = hub_events("TaskDelegated")
        record(
            "mission_approved_and_running",
            bool(approved and started and run_rendered and run_pct >= 5.0),
            f"asks_seen={ask_seen} open_now={ask_open} asks_open={len(asks)} approved={approved} said={approve_said} tasks_started={len(delegated) - tasks_before} client_rendered={run_rendered} non_black_pct={run_pct}%",
        )
        record(
            "mission_paused_and_resumed_by_the_person",
            bool(ctl_paused and ctl_resumed),
            f"paused_by_person={ctl_paused} running_again={ctl_resumed} {ctl_said}",
        )

        # 10. Write structured JSON report.
        passed = sum(1 for c in checks if c["ok"])
        report = {
            "platform": platform.platform(),
            "host": socket.gethostname(),
            "passed": passed,
            "total": len(checks),
            "all_ok": passed == len(checks),
            "checks": checks,
            "gpui_log_tail": gpui_txt.splitlines()[-20:],
            "kicad_embed_metric": embed_metric,
            "kicad_embed_log_tail": embed_log_tail,
        }
        (out_dir / "mini-assignment-report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"\nSUMMARY: {passed}/{len(checks)} checks passed", flush=True)
        return 0 if report["all_ok"] else 1
    finally:
        if ws_json is not None:
            ws_json.close()
        if ws is not None:
            ws.close()
        if IS_MAC:
            try:
                ours = sorted(set(ours) | set(proc_family([p.pid for p in (embed_proc, gpui_proc, hub_proc) if p is not None and p.poll() is None])))
            except Exception:
                pass
        terminate_proc(embed_proc)
        terminate_proc(gpui_proc)
        terminate_proc(hub_proc)
        if IS_MAC:
            time.sleep(1.0)
            for pid in ours:
                try:
                    os.kill(pid, 15)
                except Exception:
                    pass
        for fh in (embed_log_f, gpui_log_f, hub_log_f):
            try:
                if fh is not None:
                    fh.close()
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
