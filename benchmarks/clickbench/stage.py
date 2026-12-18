#!/usr/bin/env python3
"""Stage a submission in a separate pinned ClickBench checkout. No publishing."""
from pathlib import Path
import hashlib
import subprocess
import sys

from sample import HASHES, REV


def main(checkout):
    root = Path(checkout).resolve()
    git = ["git", "-C", str(root)]
    if subprocess.check_output(git + ["rev-parse", "HEAD"]).decode().strip() != REV:
        raise SystemExit(f"Check out ClickHouse/ClickBench at {REV}")
    subprocess.run(git + ["diff", "--exit-code", "HEAD", "--", "lib", "postgresql"], check=True)
    files = {f.name: f.read_bytes().replace(b"\r\n", b"\n")
             for f in Path(__file__).with_name("submission").iterdir() if f.is_file()}
    for name in ("create.sql", "queries.sql", "check", "data-size", "start", "stop"):
        data = subprocess.check_output(git + ["show", f"HEAD:postgresql/{name}"])
        if name in HASHES and hashlib.sha256(data.rstrip()+b"\n").hexdigest() != HASHES[name]:
            raise ValueError(name)
        if name == "queries.sql":
            if len(data.splitlines()) != 43 or data.count(b" FROM hits") != 43:
                raise ValueError("Unexpected query set")
            data = data.replace(b" FROM hits", b" FROM hits_all")
        files[name] = data
    dest = root / "postgresql-sensor-compress"
    dest.mkdir()
    for name, data in files.items():
        target = dest / name
        target.write_bytes(data)
        if data.startswith(b"#!/bin/bash"):
            target.chmod(0o755)
    print(dest)


if __name__ == "__main__":
    main(*sys.argv[1:])
