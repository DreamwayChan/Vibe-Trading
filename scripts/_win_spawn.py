"""Detached background process spawner for Windows scripts/dev.ps1."""

from __future__ import annotations

import base64
import datetime
import json
import os
import subprocess
import sys


def main() -> int:
    if len(sys.argv) < 2:
        sys.stderr.write("Usage: _win_spawn.py <base64-json-payload>\n")
        return 2

    raw_json = base64.b64decode(sys.argv[1]).decode("utf-8")
    cfg = json.loads(raw_json)

    env = os.environ.copy()
    for k, v in (cfg.get("env") or {}).items():
        env[str(k)] = str(v)

    log_path = cfg["log_path"]
    pid_path = cfg["pid_path"]
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    os.makedirs(os.path.dirname(pid_path), exist_ok=True)

    log_fh = open(log_path, "ab", buffering=0)
    now_iso = datetime.datetime.now().isoformat(timespec="seconds")
    cmd_str = " ".join(str(x) for x in cfg["cmd"])
    header = f"\n--- [{now_iso}] starting: {cmd_str} ---\n"
    log_fh.write(header.encode("utf-8", errors="replace"))

    DETACHED_PROCESS = 0x00000008
    CREATE_NEW_PROCESS_GROUP = 0x00000200
    CREATE_NO_WINDOW = 0x08000000
    flags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW

    proc = subprocess.Popen(
        cfg["cmd"],
        cwd=cfg["cwd"],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=log_fh,
        stderr=subprocess.STDOUT,
        creationflags=flags,
        close_fds=True,
    )
    with open(pid_path, "w", encoding="utf-8") as pf:
        pf.write(str(proc.pid))
    print(proc.pid)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
