#!/usr/bin/env python3
"""Rehearse upgrade and backup-based rollback with a real separate 1.6 module."""

import argparse
import hashlib
import subprocess
import tempfile
from contextlib import ExitStack
from pathlib import Path

from candidate_common import client, save, scalar, utc
from clickbench import sample

EXPORT = "SELECT id,ts,device,reading FROM events_all ORDER BY id;"
BASE = """CREATE TABLE events(id int PRIMARY KEY,ts int,device text,reading int);
INSERT INTO events SELECT i,i,'sensor-'||(i%31),i%97 FROM generate_series(1,12000)i;
CALL sensor_compress.configure_archive('events','ts',0,1000,'s');"""
DELTA = """INSERT INTO events SELECT i,i,'sensor-'||(i%31),i%97
FROM generate_series(12001,13000)i;"""


def restore(db, path, listing):
    subprocess.run(
        [
            "pg_restore",
            "-w",
            "--single-transaction",
            "--no-owner",
            "-d",
            db,
            "-L",
            str(listing),
            str(path),
        ],
        check=True,
        env=sample.ENV,
    )


def run(args):
    out = {"started": utc()}
    with sample.databases(3) as (old, upgrade, rollback), ExitStack() as stack:
        v16 = sample.install(old, args.previous_dir, "1.6")
        if sample.install(rollback, args.previous_dir, "1.6") != v16:
            raise ValueError("Recovery module differs from baseline")
        candidate = sample.install(upgrade, None, "1.6")
        if v16["module"] == candidate["module"]:
            raise ValueError("Old and new binaries must be isolated")
        out["baseline_module_sha256"] = v16["module_sha256"]
        src = client(stack, old, v16)
        src.execute(BASE)
        if int(scalar(src, "SELECT sensor_compress.compress_expired('events',10000);")) != 10000:
            raise ValueError("Expected both hot and archived rows")
        original = src.execute(EXPORT)
        if len(original.splitlines()) != 12000:
            raise ValueError("Unexpected source count")
        out["original_sha256"] = hashlib.sha256(original).hexdigest()
        with tempfile.TemporaryDirectory() as folder:
            backup = Path(folder) / "pre-upgrade.dump"
            # Only application objects. Each disposable target already has its
            # own extension. Exclude the generated CREATE SCHEMA public entry.
            subprocess.run(
                ["pg_dump", "-w", "-Fc", "-n", "public", "-d", old, "-f", str(backup)],
                check=True,
                env=sample.ENV,
            )
            entries = subprocess.check_output(["pg_restore", "-l", str(backup)], env=sample.ENV)
            listing = Path(folder) / "objects.list"
            listing.write_bytes(
                b"".join(
                    line
                    for line in entries.splitlines(keepends=True)
                    if b" SCHEMA - public " not in line
                )
            )
            restore(upgrade, backup, listing)
            new = client(stack, upgrade, candidate)
            if new.execute(EXPORT) != original:
                raise ValueError("Restored 1.6 input differs")
            new.execute("""ALTER EXTENSION sensor_compress UPDATE TO '1.6.1';
                CALL sensor_compress.configure_device_index('events','device',true);
                SELECT sensor_compress.backfill_device_index('events');""")
            if new.execute(EXPORT) != original:
                raise ValueError("Upgrade changed existing data")
            new.execute(DELTA)
            if scalar(new, "SELECT sensor_compress.compress_expired('events');") != "3000":
                raise ValueError("Post-upgrade archive incomplete")
            after = new.execute(EXPORT)
            if len(after.splitlines()) != 13000:
                raise ValueError("Missing rows after upgrade")
            # Replay only the recorded post-backup writes. Never present new
            # metadata to the old binary or overwrite the upgraded instance.
            restore(rollback, backup, listing)
            prior = client(stack, rollback, v16)
            if prior.execute(EXPORT) != original:
                raise ValueError("Rollback did not recover the original snapshot")
            prior.execute(DELTA)
            if prior.execute(EXPORT) != after:
                raise ValueError("Delta replay failed")
            for key, c in [("old", src), ("upgrade", new), ("rollback", prior)]:
                out[key] = scalar(
                    c, "SELECT extversion FROM pg_extension WHERE extname='sensor_compress';"
                )
            if [out[k] for k in ("old", "upgrade", "rollback")] != ["1.6", "1.6.1", "1.6"]:
                raise ValueError("Unexpected extension versions")
            out.update(
                rows=13000, replayed=1000, recovered=True, sha256=hashlib.sha256(after).hexdigest()
            )
    out.update(ended=utc(), status="complete")
    save(args.output, out)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--previous-dir", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    run(p.parse_args())
