# agy-bridge

Let **Claude Desktop** plan, and let the **Antigravity CLI (`agy`)** do the typing.

`agy-bridge` is a small MCP server (Python, standard library only). Claude Desktop sends a task to it,
the bridge runs `agy -p "<task>"` inside a folder you chose, shows the run in a live console window,
and hands a compact report back to Claude.

```
Claude Desktop (planning, decisions)
      |  MCP over stdio
      v
agy_bridge.py  --->  agy_runner.py (its own console window: task, live steps, result)
                          |
                          v
                     agy -p ...   (writes code, edits files, runs only the commands you allow)
```

> **Unofficial.** Not affiliated with or endorsed by Google or Anthropic. "Claude" and "Antigravity" are
> their respective owners' names. Check the terms of the services you use; quotas and policies can change.

## Status

Personal project. Tested on **Windows** with Claude Desktop and `agy` 1.5.24. On Linux/macOS the bridge logic
is tested only against a fake `agy` (no real-agy testing), and the visible window is Windows-only.
Use at your own risk, and read the Safety section first.

## What you get

- Three MCP tools for Claude: `antigravity_start`, `antigravity_status`, `antigravity_stop`.
- **Visible window** per job: banner, the exact task Claude sent, live steps (`> run_command: ...`, `OK` / `X ERROR`),
  tokens per model step, and the final result. The window is view-only.
- **Compact report for Claude** (saves Claude's tokens): `[agy activity]`, `[agy response]`, `[agy stats]`,
  and `[agy denied]` / `WARNING` when a permission was denied (`exit_code=0` alone does not mean success).
- **One agy conversation per project folder.** The bridge remembers agy's `conversation_id` per folder and resumes it
  with `--conversation`, so agy keeps context between tasks. If a resume fails, it starts a new conversation once
  and tells Claude.
- Long jobs run in the background; the tool returns within ~40 s with a `job_id` that Claude can poll.

## Requirements

- Claude Desktop with local MCP servers enabled for your plan
- Antigravity CLI installed and logged in once (`agy --version` works in a terminal)
- Python 3 (tested with 3.13); no packages to install

## Install

1. Clone or download this repo somewhere permanent (the Claude Desktop config points to it; do not move it later).
2. Create your own permissions file or start from `agy-bridge-settings.json` (see Permissions below).
3. Register the bridge (Windows example):

   ```powershell
   python install_bridge.py --root "C:\Users\<you>\Projects" --settings-file ".\agy-bridge-settings.json" --visible
   ```

   - `--root` is the only folder agy may work in. Keep it narrow.
   - `--dry-run` prints the resulting config without writing (it prints your **whole** config, which may contain
     keys of other servers, so do not paste that output anywhere); `--remove` unregisters the bridge.
   - The installer backs up `claude_desktop_config.json`, adds one entry, and leaves other servers untouched.
   - If your Claude Desktop keeps its config somewhere else, pass `--config <path>`
     (Claude Desktop: Settings > Developer > Edit Config shows the real folder; some installs use
     `%LOCALAPPDATA%\Claude-Data\...`).
4. **Fully quit Claude Desktop**, make sure no old `agy_bridge.py` process is still running, then start Claude Desktop
   and open a **new chat** (the bridge and its tool description are loaded at app start).

## Permissions (read this)

In headless mode (`agy -p`) agy cannot ask you for permission, so any shell command without an allow rule is
**auto-denied**. The bridge passes your rules with `agy --settings <file>` for its runs only; your global agy
settings are not touched.

`agy-bridge-settings.json` is a conservative example: read-only listing, `git status/diff/log`, `git add`, and
`git commit -m "..."`. Things worth knowing:

- On Windows, agy matches commands against the **whole command line**. A plain `command(ls)` only matches exactly `ls`.
  Use `regex:` rules for arguments, and keep the argument character class tight (no `;`, `|`, `&`, `$`, quotes, `=`)
  so commands cannot be chained.
- Add rules **one at a time**, only when a real task needs them, and test that a related *forbidden* command is still denied.
- `python`, `pytest`, `npm`, `pip install` are intentionally **not** allowed in the example: running code means
  agent-written code runs on your machine.
- `git push` is not allowed. Push yourself.

## Sessions

Sessions need the visible/stream mode (`--visible`). The ids are kept in `sessions.json` next to the bridge
(outside your project root; it is git-ignored). Ask Claude for a fresh start with `new_session=true`, or delete
`sessions.json`. Context can grow with every task, so watch `tokens=` in `[agy stats]`. A resumed session re-sends its history, so a very large session is expensive: when the last call of a folder used over 80K tokens (configurable) the bridge starts a fresh session automatically; `STATUS.md` carries the context over.

## Continuing by hand (when Claude is out of tokens)

The bridge and `agy` share one conversation per project folder. To carry on yourself with full context:

```powershell
python agy_continue.py "C:\Users\<you>\Projects\my-project"   # or run it from inside the project folder
python agy_continue.py --list                                    # all saved project sessions
```

This opens an interactive agy window on the same conversation, where you approve commands yourself. Close the
bridge's job window first (do not use one conversation from two places at once). Claude's next task in that folder
resumes the same conversation, so agy still remembers what you did. Claude is also asked to keep a short
`STATUS.md` (done / remaining / next step) in the project, which survives any limit.

Note: conversations started through the bridge are stored by the CLI; they are not guaranteed to appear in the
Antigravity desktop app's own conversation list.

## Safety model

What the bridge enforces: agy runs only inside `--root`; agy's stdin is closed; the mode is whitelisted
(`accept-edits`, `plan`; `auto` only with `AGY_BRIDGE_ALLOW_AUTO=1`); Claude cannot pass arbitrary flags
(`--dangerously-skip-permissions` is never exposed; extra flags are set only by you in the config).

What it cannot protect you from: agy can read and edit **every file under `--root`**. Content inside cloned repos or
web pages can contain instructions aimed at AI agents (prompt injection). So: keep `--root` narrow and free of
secrets, `git commit` before every task, read the task text in the approval prompt before allowing it, and consider
running the whole thing in a VM or a dedicated user account.

## Configuration (environment variables in the config entry)

| Variable | Meaning |
|---|---|
| `AGY_BRIDGE_ROOT` | Folder agy may work in (set by the installer) |
| `AGY_BIN` | Full path to `agy` (set by the installer if found) |
| `AGY_BRIDGE_SETTINGS` | Permissions file passed as `agy --settings` |
| `AGY_BRIDGE_VISIBLE` | `1` opens a console window per job |
| `AGY_BRIDGE_CLOSE_DELAY` | Seconds the window stays after a job (default 20) |
| `AGY_BRIDGE_STREAM` | `0` disables `--output-format stream-json` (also disables sessions) |
| `AGY_BRIDGE_USE_SESSIONS` | `0` disables per-folder sessions |
| `AGY_BRIDGE_ROTATE_TOKENS` | If a folder's last call used more tokens than this (default 80000), the next call starts a fresh session and tells agy to read `STATUS.md`; `0` disables |
| `AGY_BRIDGE_SESSION_FILE` | Where session ids are stored (default `sessions.json` next to the bridge) |
| `AGY_BRIDGE_MODE` | Default agy mode (`accept-edits`) |
| `AGY_BRIDGE_ALLOW_AUTO` | `1` lets Claude request `--mode auto` (unavailable on some accounts) |
| `AGY_BRIDGE_EXTRA_ARGS` | Extra agy flags that only you can set, e.g. `--sandbox` |
| `AGY_BRIDGE_WAIT` / `AGY_BRIDGE_TIMEOUT` | Seconds a tool call waits (40) / hard kill for a job (1800) |

## Troubleshooting

- **Tool not visible in Claude Desktop:** wrong config path, app not fully quit, or you are in a browser chat
  (local MCP servers only load in the desktop app).
- **`auto-denied` / `WARNING: ... did NOT run`:** the command has no matching allow rule (or has the wrong syntax:
  Windows PowerShell 5.1 does not know `ls -la`; use `ls -Force`).
- **Old behaviour after updating:** the bridge process keeps the old code until Claude Desktop is fully restarted.
- **Job details:** each run keeps `job.json` and `output.log` under `%TEMP%\agy-bridge\<job_id>-<attempt>\`.

## License

MIT, see `LICENSE`.
