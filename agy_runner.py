#!/usr/bin/env python3
"""
agy_runner.py - runs ONE Antigravity job inside its own visible console window.

Started by agy_bridge.py (when AGY_BRIDGE_VISIBLE=1). The window shows, in order:
  1. a banner (Antigravity job opened, folder, mode, model)
  2. the task Claude sent
  3. a live heartbeat while agy works, then agy's output
  4. a footer with the exit code

agy's output is also appended to <jobdir>/output.log; the bridge reads that file and
hands it back to Claude. The window is view-only: agy's stdin is closed, so nothing
typed here reaches agy. To stop a job, close the window or ask Claude to stop it.

Usage (normally started by the bridge): python agy_runner.py <jobdir>
"""
import json
import os
import subprocess
import sys
import threading
import time

HEARTBEAT_SECONDS = 15


def say(text=""):
    print(text, flush=True)


def write_status(jobdir, state, returncode, conversation_id=None, tokens=None):
    tmp = os.path.join(jobdir, "status.json.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"state": state, "returncode": returncode, "ended": time.time(),
                   "conversation_id": conversation_id, "tokens": tokens}, fh)
    os.replace(tmp, os.path.join(jobdir, "status.json"))


def kill_tree(proc):
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
    else:
        proc.kill()


def summarize_params(params):
    """One short line describing a tool call's parameters (never dumps big file contents)."""
    if not isinstance(params, dict) or not params:
        return ""
    parts = []
    for key, value in list(params.items())[:3]:
        text = str(value).replace("\r", " ").replace("\n", " ")
        if len(text) > 90:
            text = "%s...(%d chars)" % (text[:60], len(text))
        parts.append(text if len(params) == 1 else "%s=%s" % (key, text))
    return ", ".join(parts)


def first_line(text, limit=140):
    line = (str(text).strip().splitlines() or [""])[0]
    return line if len(line) <= limit else line[:limit] + "..."


class StreamState:
    """Turns agy's NDJSON events into (a) live window lines and (b) a compact log for Claude."""

    def __init__(self):
        self.tools = {}          # step_index -> (tool_name, params summary)
        self.activity_header = False
        self.tokens = 0
        self.conversation_id = None
        self.total_tokens = None

    def handle(self, raw):
        """Returns (window_lines, log_lines) for one raw output line."""
        raw = raw.rstrip("\r\n")
        text = raw.strip()
        if not text.startswith("{"):
            return [raw], [raw]   # not an event (e.g. agy warnings): show and log as-is
        try:
            ev = json.loads(text)
        except ValueError:
            return [raw], [raw]
        kind = ev.get("event")
        inner = ev.get(kind) if isinstance(ev.get(kind), dict) else {}
        cid = ev.get("conversation_id") or inner.get("conversation_id")
        if cid and not self.conversation_id:
            self.conversation_id = str(cid)
        if kind == "init":
            info = ev.get("init") or {}
            return [" agy session started (permission mode: %s, %d tools available)" % (
                info.get("permission_mode", "?"), len(info.get("tools") or []))], []
        if kind == "step_update":
            return self._step(ev.get("step_update") or {})
        if kind == "result":
            return self._result(ev.get("result") or {})
        return [" (event: %s)" % kind], []

    def _step(self, su):
        stype, state = su.get("step_type"), su.get("state")
        dur = su.get("duration_seconds")
        dur_txt = " (%.1fs)" % dur if isinstance(dur, (int, float)) else ""
        if stype == "agent_response" and state == "DONE":
            usage = su.get("usage") or {}
            total = usage.get("total_tokens")
            if isinstance(total, int):
                self.tokens = total
            extra = ", %s tokens" % format(total, ",") if isinstance(total, int) else ""
            return ["   [model step done%s%s]" % (dur_txt, extra)], []
        if stype != "tool":
            return [], []
        idx = su.get("step_index")
        info = su.get("tool_info") or {}
        name = su.get("tool_name") or info.get("name") or "tool"
        window, log = [], []
        if state == "ACTIVE":
            summary = summarize_params(info.get("parameters"))
            self.tools[idx] = (name, summary)
            window.append(" > %s: %s" % (name, summary))
        elif state in ("DONE", "ERROR"):
            if idx not in self.tools:
                self.tools[idx] = (name, summarize_params(info.get("parameters")))
                window.append(" > %s: %s" % (name, self.tools[idx][1]))
            name, summary = self.tools[idx]
            if not self.activity_header:
                log.append("[agy activity]")
                self.activity_header = True
            if state == "DONE":
                window.append("   OK%s" % dur_txt)
                log.append("- %s: %s -> done" % (name, summary))
            else:
                msg = first_line((info.get("error") or {}).get("message", "error"))
                window.append("   X ERROR%s: %s" % (dur_txt, msg))
                log.append("- %s: %s -> ERROR (%s)" % (name, summary, msg))
        return window, log

    def _result(self, res):
        response = (res.get("response") or "").rstrip()
        denied = res.get("denied_actions") or []
        usage = res.get("usage") or {}
        total = usage.get("total_tokens", self.tokens)
        if isinstance(total, int):
            self.total_tokens = total
        window = ["", " RESULT: status=%s, turns=%s, tokens=%s, %.1fs" % (
            res.get("status", "?"), res.get("num_turns", "?"),
            format(total, ",") if isinstance(total, int) else total,
            res.get("duration_seconds") or 0.0), " ---- agy response ----"]
        window += (response.splitlines() or ["(empty response)"])
        log = ["[agy response]"] + (response.splitlines() or ["(empty response)"])
        if denied:
            names = ", ".join("%s (%s)" % (d.get("action", "?"), d.get("display_name", "?")) for d in denied)
            line = "[agy denied] permission denied for: %s. The task most likely did NOT fully run." % names
            window.append(" " + line)
            log.append(line)
        log.append("[agy stats] status=%s turns=%s tokens=%s duration=%.1fs" % (
            res.get("status", "?"), res.get("num_turns", "?"), total, res.get("duration_seconds") or 0.0))
        return window, log


def main():
    jobdir = sys.argv[1]
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:  # noqa: BLE001
            pass
    if os.name == "nt":  # set the window title directly (a shell "title a -> b" would treat > as a redirect)
        try:
            import ctypes
            ctypes.windll.kernel32.SetConsoleTitleW("Claude to Antigravity (agy)")
        except Exception:  # noqa: BLE001
            pass

    with open(os.path.join(jobdir, "job.json"), "r", encoding="utf-8") as fh:
        spec = json.load(fh)
    cmd, cwd = spec["cmd"], spec["cwd"]
    close_delay = float(spec.get("close_delay", 20))
    log_path = os.path.join(jobdir, "output.log")
    stop_flag = os.path.join(jobdir, "stop.flag")

    say("=" * 70)
    say(" ANTIGRAVITY (agy) - job started by Claude Desktop")
    say("=" * 70)
    say(" Folder : %s" % cwd)
    say(" Mode   : %s" % spec.get("mode", "?"))
    say(" Model  : %s" % (spec.get("model") or "(agy default)"))
    say(" Session: %s" % (spec.get("session_note") or "(not tracked)"))
    say(" Time   : %s" % time.strftime("%Y-%m-%d %H:%M:%S"))
    say("-" * 70)
    say(" TASK FROM CLAUDE:")
    task = spec.get("task", "")
    shown = task if len(task) <= 3000 else task[:3000] + "\n... [task truncated in this window]"
    for line in shown.splitlines() or [""]:
        say("   " + line)
    say("-" * 70)
    say(" agy is working... (view-only window: nothing typed here reaches agy)")
    if spec.get("stream"):
        say(" Live steps below: > = tool starting, OK / X = tool finished.")
    say()

    try:
        proc = subprocess.Popen(
            cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", bufsize=1,
        )
    except Exception as exc:  # noqa: BLE001
        say(" ERROR: could not start agy: %s" % exc)
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write("Could not start agy: %s\n" % exc)
        write_status(jobdir, "failed", -1)
        time.sleep(close_delay)
        return

    state_obj = StreamState() if spec.get("stream") else None

    def pump():
        with open(log_path, "a", encoding="utf-8") as log:
            for line in proc.stdout:
                if state_obj is None:
                    window, logged = [line.rstrip("\n")], [line.rstrip("\n")]
                else:
                    try:
                        window, logged = state_obj.handle(line)
                    except Exception:  # noqa: BLE001 - never let a format change break the job
                        window, logged = [line.rstrip("\n")], [line.rstrip("\n")]
                for text in window:
                    say(text)
                for text in logged:
                    log.write(text + "\n")
                log.flush()

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()

    started, last_beat, stopped = time.time(), time.time(), False
    while proc.poll() is None:
        if os.path.exists(stop_flag):
            stopped = True
            kill_tree(proc)
            break
        if time.time() - last_beat >= HEARTBEAT_SECONDS:
            say("  ... still working (%ds)" % int(time.time() - started))
            last_beat = time.time()
        time.sleep(0.2)
    reader.join(timeout=5)

    rc = proc.poll()
    state = "stopped" if stopped else ("done" if rc == 0 else "failed")
    write_status(jobdir, state, rc if rc is not None else -1,
                 state_obj.conversation_id if state_obj else None,
                 state_obj.total_tokens if state_obj else None)

    say()
    say("-" * 70)
    if stopped:
        say(" STOPPED (by Claude/bridge) after %ds" % int(time.time() - started))
    else:
        say(" FINISHED in %ds, exit code %s. Claude is reading the output now." % (
            int(time.time() - started), rc))
    say("-" * 70)
    if state_obj and state_obj.conversation_id:
        say(" Session id: %s (kept, so the next task in this folder continues it)" % state_obj.conversation_id[:8])
    if close_delay > 0:
        say(" This window closes in %d seconds (press Ctrl+C to keep it open)." % int(close_delay))
        try:
            time.sleep(close_delay)
        except KeyboardInterrupt:
            input(" Press Enter to close... ")


if __name__ == "__main__":
    main()
