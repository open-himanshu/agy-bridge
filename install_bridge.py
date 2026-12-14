#!/usr/bin/env python3
"""
install_bridge.py - registers agy_bridge.py in Claude Desktop's MCP config.

Usage:
    python install_bridge.py --root "C:\\Users\\you\\Projects"
    python install_bridge.py --root ... --dry-run     # show what would change
    python install_bridge.py --remove                 # unregister the bridge

What it does (and nothing else):
  1. Finds claude_desktop_config.json (or use --config).
  2. Makes a timestamped backup next to it.
  3. Adds ONE entry, "antigravity-bridge", under "mcpServers". Other servers
     (e.g. desktop-commander) are left untouched.
Refuses to touch the file if it is not valid JSON.
"""
import argparse
import glob
import json
import os
import shutil
import subprocess
import sys
import time

ENTRY_NAME = "antigravity-bridge"


def candidate_configs():
    home = os.path.expanduser("~")
    paths = []
    if sys.platform.startswith("win"):
        appdata = os.environ.get("APPDATA", os.path.join(home, "AppData", "Roaming"))
        local = os.environ.get("LOCALAPPDATA", os.path.join(home, "AppData", "Local"))
        paths.append(os.path.join(appdata, "Claude", "claude_desktop_config.json"))
        # Microsoft Store / MSIX installs keep the config in a package folder.
        paths += glob.glob(os.path.join(
            local, "Packages", "Claude_*", "LocalCache", "Roaming", "Claude",
            "claude_desktop_config.json"))
    elif sys.platform == "darwin":
        paths.append(os.path.join(
            home, "Library", "Application Support", "Claude", "claude_desktop_config.json"))
    else:
        paths.append(os.path.join(home, ".config", "Claude", "claude_desktop_config.json"))
    return paths


def pick_config(explicit):
    if explicit:
        return explicit
    existing = [p for p in candidate_configs() if os.path.exists(p)]
    if existing:
        return existing[0]
    return candidate_configs()[0]  # will be created


def load_config(path):
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as fh:
        raw = fh.read()
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        sys.exit("ERROR: %s is not valid JSON (%s). Not touching it. Fix it first." % (path, exc))
    if not isinstance(data, dict):
        sys.exit("ERROR: %s does not contain a JSON object. Not touching it." % path)
    return data


def check_agy(agy_path):
    exe = agy_path or shutil.which("agy")
    if not exe:
        print("WARNING: `agy` (Antigravity CLI) not found on PATH. The bridge will install, "
              "but tasks will fail until agy is installed and you have logged in once.")
        return None
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=20)
        text = (out.stdout or out.stderr).strip().splitlines()
        print("agy found: %s (%s)" % (exe, text[0] if text else "version unknown"))
    except Exception as exc:  # noqa: BLE001
        print("WARNING: found agy at %s but `--version` failed: %s" % (exe, exc))
    return exe


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", help="Folder agy is allowed to work in (e.g. your Projects folder).")
    ap.add_argument("--config", help="Path to claude_desktop_config.json (auto-detected if omitted).")
    ap.add_argument("--agy", help="Full path to the agy executable (optional).")
    ap.add_argument("--visible", action="store_true",
                    help="Open a visible console window for every agy job (view-only live window).")
    ap.add_argument("--close-delay", type=int, default=20,
                    help="With --visible: seconds the window stays open after the job ends (default 20).")
    ap.add_argument("--settings-file", help="JSON file with agy permission rules, used for bridge runs only.")
    ap.add_argument("--dry-run", action="store_true", help="Print the result, change nothing.")
    ap.add_argument("--remove", action="store_true", help="Remove the bridge entry.")
    args = ap.parse_args()

    cfg_path = pick_config(args.config)
    cfg = load_config(cfg_path)
    servers = cfg.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        sys.exit("ERROR: 'mcpServers' in the config is not an object. Not touching it.")

    if args.remove:
        if ENTRY_NAME not in servers:
            print("Nothing to remove: %s not in %s" % (ENTRY_NAME, cfg_path))
            return
        del servers[ENTRY_NAME]
        action = "removed"
    else:
        if not args.root:
            sys.exit("ERROR: --root is required (the folder agy may work in).")
        root = os.path.realpath(os.path.expanduser(args.root))
        if not os.path.isdir(root):
            sys.exit("ERROR: --root folder does not exist: %s" % root)
        bridge = os.path.join(os.path.dirname(os.path.abspath(__file__)), "agy_bridge.py")
        if not os.path.exists(bridge):
            sys.exit("ERROR: agy_bridge.py must sit next to this installer.")
        agy = check_agy(args.agy)
        env = {"AGY_BRIDGE_ROOT": root}
        if agy:
            env["AGY_BIN"] = agy
        if args.settings_file:
            sf = os.path.realpath(os.path.expanduser(args.settings_file))
            if not os.path.isfile(sf):
                sys.exit("ERROR: --settings-file does not exist: %s" % sf)
            try:
                json.load(open(sf, encoding="utf-8"))
            except json.JSONDecodeError as exc:
                sys.exit("ERROR: %s is not valid JSON (%s)" % (sf, exc))
            env["AGY_BRIDGE_SETTINGS"] = sf
        if args.visible:
            runner = os.path.join(os.path.dirname(os.path.abspath(__file__)), "agy_runner.py")
            if not os.path.exists(runner):
                sys.exit("ERROR: agy_runner.py must sit next to this installer for --visible.")
            env["AGY_BRIDGE_VISIBLE"] = "1"
            env["AGY_BRIDGE_CLOSE_DELAY"] = str(max(0, args.close_delay))
        servers[ENTRY_NAME] = {"command": sys.executable, "args": [bridge], "env": env}
        action = "added"

    new_text = json.dumps(cfg, indent=2)
    print("\nConfig file: %s" % cfg_path)
    if args.dry_run:
        print("DRY RUN - would write:\n")
        print(new_text)
        return

    os.makedirs(os.path.dirname(cfg_path), exist_ok=True)
    if os.path.exists(cfg_path):
        backup = "%s.bak-%s" % (cfg_path, time.strftime("%Y%m%d-%H%M%S"))
        shutil.copy2(cfg_path, backup)
        print("Backup: %s" % backup)
    tmp = cfg_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(new_text + "\n")
    os.replace(tmp, cfg_path)
    print("OK: %s entry '%s'." % (action, ENTRY_NAME))
    if action == "added":
        print("\nNext: fully QUIT Claude Desktop (system tray too) and open it again.")
        print("Do not move or rename the agy-bridge folder; the config points to it.")


if __name__ == "__main__":
    main()
