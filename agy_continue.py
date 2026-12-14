#!/usr/bin/env python3
"""
agy_continue.py - continue the agy conversation that Claude used for a project, by hand.

The bridge remembers one agy conversation per project folder (sessions.json). This opens
that same conversation in an interactive agy window, so you keep the full context and can
approve commands yourself.

    python agy_continue.py                 # the project in the current folder
    python agy_continue.py C:\\path\\to\\project
    python agy_continue.py --list          # show every saved project session

Close the bridge's job window first: do not use one conversation from two places at once.
This script is for you; Claude cannot call it.
"""
import json
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SESSIONS_FILE = os.environ.get("AGY_BRIDGE_SESSION_FILE", "").strip() or os.path.join(HERE, "sessions.json")


def load():
    try:
        with open(SESSIONS_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def find_agy():
    explicit = os.environ.get("AGY_BIN", "").strip()
    if explicit and os.path.exists(explicit):
        return explicit
    return shutil.which("agy")


def main(argv):
    sessions = load()
    if argv[:1] == ["--list"]:
        if not sessions:
            print("No saved sessions yet (%s)." % SESSIONS_FILE)
        for key, entry in sorted(sessions.items()):
            print("%-60s %s  (last used %s)" % (key, str(entry.get("id", "?"))[:8], entry.get("updated", "?")))
        return 0

    folder = os.path.realpath(os.path.expanduser(argv[0] if argv else os.getcwd()))
    if not os.path.isdir(folder):
        print("Folder not found: %s" % folder)
        return 1
    entry = sessions.get(os.path.normcase(folder))
    cid = entry.get("id") if isinstance(entry, dict) else None
    if not cid:
        print("No saved agy session for %s." % folder)
        print("Run `python agy_continue.py --list` to see the projects that have one.")
        return 1
    agy = find_agy()
    if not agy:
        print("`agy` not found on PATH. Install it, or set AGY_BIN to its full path.")
        return 1

    print("Opening agy conversation %s for %s" % (cid[:8], folder))
    cmd = [agy, "--conversation", cid]
    if sys.platform == "win32":
        subprocess.Popen(cmd, cwd=folder, creationflags=subprocess.CREATE_NEW_CONSOLE)
        return 0
    os.chdir(folder)
    os.execv(agy, cmd)  # replaces this process with the interactive agy
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
