#!/usr/bin/env python3
"""
agy_bridge.py - a tiny MCP (stdio) server.

Lets an MCP client such as Claude Desktop hand a coding task to the
Antigravity CLI (`agy -p "<task>"`) and read back the result.

    Claude (planner)  --MCP-->  this bridge  -->  agy -p (executor)

Design rules:
  * Python standard library only (no pip install).
  * agy can only run inside AGY_BRIDGE_ROOT (a folder you choose).
  * agy runs in the background; the tool returns within ~40s with either the
    result or a job_id that Claude can poll (clients time out around 60s).
  * stdin of agy is closed, so it can never hang waiting for a prompt.
  * stdout of this process is reserved for the MCP protocol; logs go to stderr.
"""
import codecs
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid

SERVER_NAME = "antigravity-bridge"
SERVER_VERSION = "0.7.0"

WAIT_SECONDS = float(os.environ.get("AGY_BRIDGE_WAIT", "40"))
JOB_TIMEOUT = float(os.environ.get("AGY_BRIDGE_TIMEOUT", "1800"))  # hard kill
MAX_OUTPUT_CHARS = 12000

# "auto" is opt-in: on some accounts agy silently falls back to an unknown "default mode"
# with different permission behaviour. Enable only by setting AGY_BRIDGE_ALLOW_AUTO=1.
ALLOWED_MODES = ("accept-edits", "plan") + (
    ("auto",) if os.environ.get("AGY_BRIDGE_ALLOW_AUTO", "") == "1" else ()
)
DEFAULT_MODE = os.environ.get("AGY_BRIDGE_MODE", "accept-edits").strip() or "accept-edits"
# Extra agy flags that ONLY the user can set (in the Claude Desktop config env),
# e.g. "--sandbox". Claude cannot change this from a tool call.
EXTRA_ARGS = shlex.split(os.environ.get("AGY_BRIDGE_EXTRA_ARGS", ""), posix=False)
# Optional JSON file with agy settings (e.g. permissions allow/deny rules) applied
# to bridge runs only, via `agy --settings <file>`; the global settings.json is untouched.
SETTINGS_FILE = os.environ.get("AGY_BRIDGE_SETTINGS", "").strip()
# Visible mode: each job opens its own console window (agy_runner.py) so the user can
# watch what Claude sent and what agy returns. Opt-in via AGY_BRIDGE_VISIBLE=1.
VISIBLE = os.environ.get("AGY_BRIDGE_VISIBLE", "") == "1"
CLOSE_DELAY = os.environ.get("AGY_BRIDGE_CLOSE_DELAY", "20")
RUNNER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "agy_runner.py")
# Sessions: one agy conversation per project folder, so agy keeps its context between tasks.
# Works in visible/stream mode (where agy reports its conversation_id). The ids live in a
# small file next to the bridge, outside the allowed project root.
USE_SESSIONS = os.environ.get("AGY_BRIDGE_USE_SESSIONS", "1") != "0"
SESSIONS_FILE = os.environ.get("AGY_BRIDGE_SESSION_FILE", "").strip() or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "sessions.json")
# If the last call of a folder's session used more than this many tokens, the next call starts a
# fresh session (a resumed session re-sends its whole history). 0 disables. STATUS.md carries the context.
try:
    ROTATE_TOKENS = int(os.environ.get("AGY_BRIDGE_ROTATE_TOKENS", "80000"))
except ValueError:
    ROTATE_TOKENS = 80000
CONV_RE = re.compile(r"^[0-9A-Za-z-]{8,64}$")
SESS_LOCK = threading.Lock()
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._()/:+-]{0,80}$")

JOBS = {}
LOCK = threading.Lock()


def log(*args):
    print("[agy-bridge]", *args, file=sys.stderr, flush=True)


# ----------------------------------------------------------------- helpers
def allowed_root():
    root = os.environ.get("AGY_BRIDGE_ROOT", "").strip()
    if not root:
        raise ValueError(
            "AGY_BRIDGE_ROOT is not set. Run install_bridge.py --root <your projects folder>."
        )
    return os.path.realpath(os.path.expanduser(root))


def resolve_workdir(workdir):
    root = allowed_root()
    path = os.path.realpath(os.path.expanduser(workdir)) if workdir else root
    if not os.path.isdir(path):
        raise ValueError("workdir does not exist: %s" % path)
    try:
        inside = os.path.commonpath([root, path]) == root
    except ValueError:  # e.g. different drives on Windows
        inside = False
    if not inside:
        raise ValueError("workdir must be inside the allowed root (%s)" % root)
    return path


def find_agy():
    explicit = os.environ.get("AGY_BIN", "").strip()
    if explicit and os.path.exists(explicit):
        return explicit
    found = shutil.which("agy")
    if not found:
        raise ValueError(
            "Antigravity CLI `agy` not found on PATH. Install it and log in once, "
            "then try `agy --version` in a terminal."
        )
    return found


def _session_key(cwd):
    return os.path.normcase(os.path.realpath(cwd))


def _load_sessions():
    try:
        with open(SESSIONS_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_sessions(data):
    tmp = SESSIONS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    os.replace(tmp, SESSIONS_FILE)


def get_session(cwd):
    with SESS_LOCK:
        entry = _load_sessions().get(_session_key(cwd))
    cid = entry.get("id") if isinstance(entry, dict) else None
    return cid if isinstance(cid, str) and CONV_RE.match(cid) else None


def get_session_tokens(cwd):
    with SESS_LOCK:
        entry = _load_sessions().get(_session_key(cwd))
    tokens = entry.get("tokens") if isinstance(entry, dict) else None
    return tokens if isinstance(tokens, int) else None


def set_session(cwd, cid, tokens=None):
    if not (isinstance(cid, str) and CONV_RE.match(cid)):
        return
    with SESS_LOCK:
        data = _load_sessions()
        entry = {"id": cid, "updated": time.strftime("%Y-%m-%d %H:%M:%S")}
        if isinstance(tokens, int):
            entry["tokens"] = tokens
        data[_session_key(cwd)] = entry
        try:
            _save_sessions(data)
        except OSError as exc:
            log("could not save sessions file:", exc)


def forget_session(cwd):
    with SESS_LOCK:
        data = _load_sessions()
        if data.pop(_session_key(cwd), None) is not None:
            try:
                _save_sessions(data)
            except OSError as exc:
                log("could not save sessions file:", exc)


def tail(text, limit=MAX_OUTPUT_CHARS):
    if len(text) <= limit:
        return text
    return "...[truncated, showing last %d chars]...\n%s" % (limit, text[-limit:])


# -------------------------------------------------------------------- jobs
def _runner_headless(job):
    try:
        proc = subprocess.Popen(
            job["cmd"],
            cwd=job["cwd"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except Exception as exc:  # noqa: BLE001
        with LOCK:
            job["state"] = "failed"
            job["output"].append("Could not start agy: %s\n" % exc)
        return
    job["proc"] = proc
    timer = threading.Timer(JOB_TIMEOUT, lambda: _kill(job, "timeout"))
    timer.daemon = True
    timer.start()
    try:
        for line in proc.stdout:
            with LOCK:
                job["output"].append(line)
        rc = proc.wait()
    finally:
        timer.cancel()
    with LOCK:
        if job["state"] == "running":
            job["state"] = "done" if rc == 0 else "failed"
        job["returncode"] = rc
        job["ended"] = time.time()


def _runner_visible(job):
    jobdir = os.path.join(tempfile.gettempdir(), "agy-bridge", "%s-%d" % (job["id"], job.get("attempt", 1)))
    os.makedirs(jobdir, exist_ok=True)
    job["jobdir"] = jobdir
    cmd = list(job["cmd"])
    stream = os.environ.get("AGY_BRIDGE_STREAM", "1") != "0" and cmd[-2] == "-p"
    if stream:  # live step events; the prompt stays the very last argument
        cmd[-2:-2] = ["--output-format", "stream-json"]
    resume_id = job.get("resume_id") if stream else None
    if resume_id:
        cmd[-2:-2] = ["--conversation", resume_id]
    if not (stream and job.get("sessions_active")):
        session_note = "off (each task starts a fresh agy conversation)"
    elif resume_id:
        session_note = "resuming conversation %s (earlier tasks in this folder are remembered)" % resume_id[:8]
    else:
        session_note = "new conversation (will be remembered for this folder)"
    spec = {
        "cmd": cmd, "cwd": job["cwd"], "task": job.get("task", ""), "stream": stream, "session_note": session_note,
        "mode": job.get("mode"), "model": job.get("model"), "close_delay": float(CLOSE_DELAY),
    }
    with open(os.path.join(jobdir, "job.json"), "w", encoding="utf-8") as fh:
        json.dump(spec, fh)
    kwargs = {}
    if sys.platform == "win32":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 4  # SW_SHOWNOACTIVATE: show the window without stealing keyboard focus
        kwargs["startupinfo"] = si
        kwargs["creationflags"] = subprocess.CREATE_NEW_CONSOLE
    else:  # no console windows here; used for testing the logic
        kwargs.update(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        proc = subprocess.Popen([sys.executable, RUNNER, jobdir], **kwargs)
    except Exception as exc:  # noqa: BLE001
        with LOCK:
            job["state"] = "failed"
            job["output"].append("Could not open the agy window: %s\n" % exc)
        return
    job["proc"] = proc
    timer = threading.Timer(JOB_TIMEOUT, lambda: _kill(job, "timeout"))
    timer.daemon = True
    timer.start()

    log_path = os.path.join(jobdir, "output.log")
    status_path = os.path.join(jobdir, "status.json")
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    offset = 0

    def drain():
        nonlocal offset
        try:
            with open(log_path, "rb") as fh:
                fh.seek(offset)
                data = fh.read()
        except FileNotFoundError:
            return
        offset += len(data)
        text = decoder.decode(data)
        if text:
            with LOCK:
                job["output"].append(text)

    try:
        while True:
            drain()
            if os.path.exists(status_path):
                break
            if proc.poll() is not None:  # runner gone without a status file (window closed?)
                time.sleep(0.5)
                break
            time.sleep(0.3)
        drain()
    finally:
        timer.cancel()

    status = None
    try:
        with open(status_path, "r", encoding="utf-8") as fh:
            status = json.load(fh)
    except Exception:  # noqa: BLE001
        pass
    with LOCK:
        if job["state"] == "running":
            if status is None:
                job["state"] = "stopped (window closed before agy finished)"
            else:
                job["state"] = "done" if status.get("returncode") == 0 else "failed"
        job["returncode"] = status.get("returncode") if status else None
        job["ended"] = time.time()

    out_text = "".join(job["output"])
    cid = status.get("conversation_id") if status else None
    # A resume that failed before agy did anything: start fresh once, and say so.
    if (resume_id and not job.get("retried") and job["state"] == "failed"
            and "[agy activity]" not in out_text):
        forget_session(job["cwd"])
        with LOCK:
            job.update(state="running", resume_id=None, retried=True, returncode=None,
                       attempt=job.get("attempt", 1) + 1,
                       output=["NOTE: the earlier agy conversation (%s) could not be resumed, so a new "
                               "one was started. agy does NOT remember earlier tasks this time.\n" % resume_id[:8]])
        return _runner_visible(job)
    if cid and stream and job.get("sessions_active") and job["state"] in ("done", "failed"):
        set_session(job["cwd"], cid, status.get("tokens") if status else None)
    if not (stream and job.get("sessions_active")):
        label = "off"
    elif not cid:
        label = "unknown"
    elif resume_id and cid == resume_id:
        label = "%s resumed" % cid[:8]
    elif resume_id:
        label = "%s NEW (agy did not continue %s)" % (cid[:8], resume_id[:8])
    else:
        label = "%s new%s" % (cid[:8], " (after a failed resume)" if job.get("retried") else
                             (" (auto-rotated: last call used %s tokens)" % format(job["rotated"], ",")
                              if job.get("rotated") else ""))
    job["session_label"] = label


def _runner(job):
    if VISIBLE:
        _runner_visible(job)
    else:
        _runner_headless(job)


def _kill(job, reason):
    proc = job.get("proc")
    with LOCK:
        job["state"] = "stopped (%s)" % reason
    jobdir = job.get("jobdir")
    if jobdir:  # visible job: ask the runner to stop agy cleanly first
        try:
            open(os.path.join(jobdir, "stop.flag"), "w").close()
        except OSError:
            pass
        if proc:
            try:
                proc.wait(timeout=4)
            except Exception:  # noqa: BLE001
                pass
    if proc and proc.poll() is None:
        try:
            if sys.platform == "win32" and jobdir:
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
            else:
                proc.kill()
        except Exception:  # noqa: BLE001
            pass


def _snapshot(job, waited):
    with LOCK:
        out = "".join(job["output"])
        state = job["state"]
        rc = job.get("returncode")
    head = "job_id=%s state=%s elapsed=%ds" % (
        job["id"], state, int(time.time() - job["started"])
    )
    if rc is not None:
        head += " exit_code=%s" % rc
    if job.get("jobdir"):
        head += " window=visible"
    if job.get("session_label"):
        head += " session=%s" % job["session_label"]
    if state == "running":
        head += (
            "\nStill running. Call antigravity_status with this job_id to keep waiting."
        )
    body = tail(out) if out.strip() else "(no output yet)"
    low = out.lower()
    if "auto-denied" in low or "permission" in low and "denied" in low:
        head += ("\nWARNING: agy reports a denied permission; the task most likely did NOT run. "
                 "exit_code=0 does not mean success. Read the output.")
    return head + "\n--- agy output ---\n" + body


def _wait(job, seconds):
    end = time.time() + seconds
    while time.time() < end:
        with LOCK:
            if job["state"] != "running":
                break
        time.sleep(0.25)


def tool_start(args):
    task = (args.get("task") or "").strip()
    if not task:
        raise ValueError("task is empty")
    cwd = resolve_workdir(args.get("workdir"))
    agy = find_agy()
    mode = (args.get("mode") or DEFAULT_MODE).strip()
    if mode not in ALLOWED_MODES:
        raise ValueError("mode must be one of %s" % ", ".join(ALLOWED_MODES))
    sessions_active = (USE_SESSIONS and VISIBLE
                       and os.environ.get("AGY_BRIDGE_STREAM", "1") != "0")
    if sessions_active and args.get("new_session"):
        forget_session(cwd)
    rotated = None
    if sessions_active and not args.get("new_session") and ROTATE_TOKENS > 0:
        last = get_session_tokens(cwd)
        if last is not None and last > ROTATE_TOKENS:
            forget_session(cwd)
            rotated = last
            task += ("\n\n[bridge note] This is a fresh agy session (the previous one had grown too large). "
                     "Earlier work in this folder is summarised in STATUS.md if it exists: read it first.")
    resume_id = get_session(cwd) if sessions_active and not args.get("new_session") else None
    cmd = [agy, "--mode", mode]
    model = (args.get("model") or "").strip()
    if model:
        if not MODEL_RE.match(model):
            raise ValueError("invalid model name; use a name from `agy models`")
        cmd += ["--model", model]
    if SETTINGS_FILE:
        if not os.path.isfile(SETTINGS_FILE):
            raise ValueError("AGY_BRIDGE_SETTINGS file not found: %s" % SETTINGS_FILE)
        cmd += ["--settings", SETTINGS_FILE]
    cmd += EXTRA_ARGS
    cmd += ["-p", task]  # prompt last so it can never be read as a flag
    job = {
        "id": uuid.uuid4().hex[:8],
        "cmd": cmd,
        "task": task,
        "mode": mode,
        "model": model,
        "sessions_active": sessions_active,
        "resume_id": resume_id,
        "rotated": rotated,
        "attempt": 1,
        "cwd": cwd,
        "state": "running",
        "output": ([
            "NOTE: the previous agy session for this folder used %s tokens in its last call (limit %s), so a "
            "NEW session was started automatically. agy was told to read STATUS.md for earlier work.\n"
            % (format(rotated, ","), format(ROTATE_TOKENS, ","))] if rotated else []),
        "started": time.time(),
    }
    with LOCK:
        JOBS[job["id"]] = job
    log("start", job["id"], "cwd=", cwd)
    threading.Thread(target=_runner, args=(job,), daemon=True).start()
    _wait(job, WAIT_SECONDS)
    return _snapshot(job, True)


def _get_job(args):
    jid = (args.get("job_id") or "").strip()
    job = JOBS.get(jid)
    if not job:
        raise ValueError("unknown job_id %r" % jid)
    return job


def tool_status(args):
    job = _get_job(args)
    _wait(job, WAIT_SECONDS)
    return _snapshot(job, True)


def tool_stop(args):
    job = _get_job(args)
    _kill(job, "stopped by request")
    time.sleep(0.5)
    return _snapshot(job, False)


def _guidance(platform=None):
    """Standing advice appended to the tool description, so every Claude chat sees it."""
    platform = platform or sys.platform
    notes = []
    if platform == "win32":
        notes.append("The shell is Windows PowerShell 5.1: use PowerShell syntax "
                     "(for example `ls -Force`, never `ls -la`).")
    notes.append("The user only allows a small set of shell commands (read-only listing and a few "
                 "git commands); anything else is auto-denied. Reading and editing files needs no shell command.")
    notes.append("agy keeps ONE conversation per project folder, so it remembers earlier tasks there: do not "
                 "repeat background. Pass new_session=true to start fresh (for example when tokens per call "
                 "have grown very large or agy seems confused), and write key decisions to PLAN.md so nothing is lost. "
                 "The bridge also starts a fresh session by itself when the last call used over ~80K tokens.")
    notes.append("When a task changes files, end it by having agy update STATUS.md in the project folder "
                 "(done / remaining / next step, at most 10 lines), so the work can continue after any "
                 "limit, whether the user continues in agy by hand or Claude picks it up later.")
    notes.append("Every agy call has a large token overhead (observed roughly 15K-30K+ tokens, it varies), "
                 "so put related steps into ONE task instead of many small calls.")
    return " ".join(notes)


TOOLS = {
    "antigravity_start": {
        "fn": tool_start,
        "description": (
            "Delegate a coding task to Antigravity (agy), which executes it on the user's "
            "laptop inside the allowed project folder. Antigravity has NO memory of this chat, "
            "so the task must be self-contained: goal, exact files/folders, constraints, and "
            "how to verify success. Tell it not to delete files or touch anything outside the "
            "task. Returns the result, or a job_id if it takes longer than ~40s. Always read the output: exit_code=0 does not guarantee the task succeeded. "
            "When the job finishes, give the user a short report: what was done, what (if anything) "
            "remains, then ask whether to continue with the next step or finish the remaining items." + " " + _guidance()
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "string", "description": "Self-contained instructions for agy."},
                "workdir": {
                    "type": "string",
                    "description": "Project folder to run in. Must be inside the allowed root. Defaults to the root.",
                },
                "mode": {
                    "type": "string",
                    "enum": list(ALLOWED_MODES),
                    "description": "agy execution mode. Default is the user's configured mode (accept-edits unless changed). Use plan to only get a plan.",
                },
                "new_session": {
                    "type": "boolean",
                    "description": "Start a fresh agy conversation for this folder instead of continuing the remembered one.",
                },
                "model": {
                    "type": "string",
                    "description": "Optional model name exactly as listed by `agy models`. Omit to use agy's default.",
                },
            },
            "required": ["task"],
        },
    },
    "antigravity_status": {
        "fn": tool_status,
        "description": "Wait up to ~40s more for a running Antigravity job and return its output so far.",
        "inputSchema": {
            "type": "object",
            "properties": {"job_id": {"type": "string"}},
            "required": ["job_id"],
        },
    },
    "antigravity_stop": {
        "fn": tool_stop,
        "description": "Stop a running Antigravity job.",
        "inputSchema": {
            "type": "object",
            "properties": {"job_id": {"type": "string"}},
            "required": ["job_id"],
        },
    },
}


# ---------------------------------------------------------------- protocol
def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def reply(msg_id, result=None, error=None):
    out = {"jsonrpc": "2.0", "id": msg_id}
    if error is not None:
        out["error"] = error
    else:
        out["result"] = result
    send(out)


def handle(msg):
    method = msg.get("method")
    msg_id = msg.get("id")
    params = msg.get("params") or {}

    if method is None:  # a response to something we never sent; ignore
        return
    if method.startswith("notifications/"):
        return
    if method == "initialize":
        reply(msg_id, {
            "protocolVersion": params.get("protocolVersion", "2024-11-05"),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        })
    elif method == "ping":
        reply(msg_id, {})
    elif method == "tools/list":
        reply(msg_id, {"tools": [
            {"name": n, "description": t["description"], "inputSchema": t["inputSchema"]}
            for n, t in TOOLS.items()
        ]})
    elif method == "tools/call":
        name = params.get("name")
        tool = TOOLS.get(name)
        if not tool:
            reply(msg_id, error={"code": -32602, "message": "unknown tool %s" % name})
            return
        try:
            text = tool["fn"](params.get("arguments") or {})
            reply(msg_id, {"content": [{"type": "text", "text": text}], "isError": False})
        except Exception as exc:  # noqa: BLE001
            reply(msg_id, {"content": [{"type": "text", "text": "Error: %s" % exc}], "isError": True})
    elif msg_id is not None:
        reply(msg_id, error={"code": -32601, "message": "method not found: %s" % method})


def main():
    try:
        sys.stdin.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    log("started; root=%s" % os.environ.get("AGY_BRIDGE_ROOT", "(unset)"))
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            handle(json.loads(line))
        except Exception as exc:  # noqa: BLE001
            log("bad message:", exc)
    for job in list(JOBS.values()):
        _kill(job, "bridge exited")


if __name__ == "__main__":
    main()
