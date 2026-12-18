"""Manual GitHub job for one disposable ECS instance. Never accepts a target instance ID."""

import base64
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import secrets
from statistics import median
import subprocess
import sys
import tarfile
import time
from datetime import datetime, timedelta, timezone


ROOT = Path(__file__).resolve().parents[1]
VERSION = re.search(r"^default_version\s*=\s*'([0-9.]+)'",
                    (ROOT / "sensor_compress.control").read_text(), re.M).group(1)
ROWS = 500_000_000
LIMIT = 2370  # Leave time for startup, transfer and explicit deletion within the job.
PART_BYTES = 8192


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def settings(env):
    patterns = {
        "ALIBABA_CLOUD_REGION_ID": r"[a-z]+-[a-z0-9-]+",
        "BENCH_IMAGE": r"m-[a-z0-9]+",
        "BENCH_SNAPSHOT": r"s-[a-z0-9]+",
        "BENCH_VSWITCH": r"vsw-[a-z0-9]+",
        "BENCH_SECURITY_GROUP": r"sg-[a-z0-9]+",
        "BENCH_INSTANCE_TYPE": r"ecs\.[a-z0-9.-]+",
        "BENCH_DIR": r"/srv/[A-Za-z0-9_-]+/baseline-500m",
        "GITHUB_RUN_ID": r"[0-9]+",
        "GITHUB_RUN_ATTEMPT": r"[0-9]+",
        "GITHUB_SHA": r"[0-9a-f]{40}",
    }
    for name, pattern in patterns.items():
        require(re.fullmatch(pattern, env.get(name, "")), f"Missing or invalid {name}")
    require((env.get("GITHUB_EVENT_NAME"), env.get("GITHUB_REF"), env.get("GITHUB_REPOSITORY_ID"))
            == ("workflow_dispatch", "refs/heads/main", "1501837937"), "Unexpected workflow context")
    return {k: env[k] for k in patterns}


def package():
    files = ["Makefile", "sensor_compress.control", "ci/aliyun_worker.py"]
    for pattern in ("*.c", "*.h", "sensor_compress--*.sql"):
        files.extend(sorted(p.name for p in ROOT.glob(pattern)))
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as tar:
        for name in files:
            path = ROOT / name
            require(path.is_file() and not path.is_symlink(), "Invalid source file")
            tar.add(path, arcname=path.name, recursive=False)
    require(0 < data.tell() <= 512 * 1024, "Unexpected source archive size")
    return data.getvalue()


def commands(data, nonce, baseline):
    folder = "/var/tmp/pg-bench-" + nonce
    pre = "#!/bin/bash\nset -euo pipefail\numask 077\n"
    for n, offset in enumerate(range(0, len(data), PART_BYTES)):
        content = base64.b64encode(data[offset:offset + PART_BYTES]).decode("ascii")
        mkdir = f"mkdir -m 700 {folder}\n" if not n else ""
        yield pre + mkdir + f"cd {folder}\nbase64 -d >part-{n:04d} <<'DATA'\n{content}\nDATA\n"
    yield pre + f"""cd {folder}
cat part-* >source.tgz
echo '{hashlib.sha256(data).hexdigest()}  source.tgz' | sha256sum --check --status
tar --no-same-owner -xzf source.tgz
python3 -I -B aliyun_worker.py {baseline} {VERSION}
"""


def cli(action, **params):
    region = os.environ["ALIBABA_CLOUD_REGION_ID"]
    args = ["aliyun", "ecs", action, "--region", region, "--method", "POST"]
    if action != "DeleteInstance":
        args += ["--RegionId", region]
    for key, value in params.items():
        args += ["--" + key, str(value)]
    try:
        result = subprocess.run(args, capture_output=True, timeout=60)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{action} timed out") from None
    if result.returncode:
        # The CLI can echo request contents or operational identifiers on error.
        code = re.search(rb'(?i)\bCode[:= ]+([A-Za-z0-9._-]+)', result.stderr)
        safe = code[1].decode() if code else "request failed"
        raise RuntimeError(f"{action}: {safe}")
    try:
        return json.loads(result.stdout)
    except ValueError:
        raise RuntimeError(f"Invalid {action} response") from None


def wait_for(probe, seconds, interval, label):
    deadline = time.monotonic() + seconds
    while True:
        value = probe()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise RuntimeError(f"Timeout waiting for {label}")
        time.sleep(interval)


def resources(cfg, call):
    images = call("DescribeImages", ImageId=cfg["BENCH_IMAGE"],
                  ImageOwnerAlias="self")["Images"]["Image"]
    require(len(images) == 1, "Expected one private image")
    image = images[0]
    disks = image["DiskDeviceMappings"]["DiskDeviceMapping"]
    require(image["ImageId"] == cfg["BENCH_IMAGE"] and image["Status"] == "Available"
            and image["ImageOwnerAlias"] == "self" and image["OSType"].lower() == "linux"
            and len(disks) == 1 and disks[0]["SnapshotId"] == cfg["BENCH_SNAPSHOT"]
            and disks[0].get("Type", "system") == "system", "Unapproved image or snapshot")
    size = int(image["Size"])
    require(40 <= size <= 1024, "Unexpected system disk size")
    return size


class Clone:
    def __init__(self, cfg, directory, call=cli):
        self.cfg = cfg
        self.call = call
        self.state = directory / "ecs-benchmark-state.json"
        self.name = "pgbench-" + cfg["GITHUB_RUN_ID"] + "-" + cfg["GITHUB_RUN_ATTEMPT"]

    def create(self):
        size = resources(self.cfg, self.call)
        nonce = secrets.token_hex(16)
        expiry = datetime.now(timezone.utc) + timedelta(minutes=65)
        params = {
            "Amount": 1, "InstanceChargeType": "PostPaid", "InstanceName": self.name,
            "ClientToken": nonce, "ImageId": self.cfg["BENCH_IMAGE"],
            "VSwitchId": self.cfg["BENCH_VSWITCH"],
            "SecurityGroupId": self.cfg["BENCH_SECURITY_GROUP"],
            "InstanceType": self.cfg["BENCH_INSTANCE_TYPE"],
            "SystemDisk.Category": "cloud_essd", "SystemDisk.Size": size,
            "InternetMaxBandwidthOut": 0,
            "AutoReleaseTime": expiry.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "Tag.1.Key": "Purpose", "Tag.1.Value": "pg-sensor-benchmark",
            "Tag.2.Key": "BenchmarkRun", "Tag.2.Value": nonce,
        }
        # Persist a unique run tag before provisioning, even if the response is lost.
        self.nonce = nonce
        with self.state.open("x") as f:
            json.dump({"nonce": nonce, "name": self.name}, f)
        ids = self.call("RunInstances", **params)["InstanceIdSets"]["InstanceIdSet"]
        require(len(ids) == 1 and re.fullmatch(r"i-[a-z0-9]+", ids[0]), "Expected a single clone")
        self.instance = ids[0]
        self.state.with_suffix(".tmp").write_text(json.dumps(
            dict(nonce=nonce, name=self.name, instance=self.instance)))
        self.state.with_suffix(".tmp").replace(self.state)
        print("Created a temporary instance with a provider-side release deadline.", flush=True)

    def find(self):
        params = {"InstanceIds": json.dumps([self.instance])} if self.instance else {
            "InstanceName": self.name, "Tag.1.Key": "BenchmarkRun", "Tag.1.Value": self.nonce}
        rows = self.call("DescribeInstances", **params)["Instances"]["Instance"]
        if not rows:
            return None
        require(len(rows) == 1, "Multiple instances matched the run")
        item = rows[0]
        tags = {t["TagKey"]: t["TagValue"] for t in item["Tags"]["Tag"]}
        require(item["InstanceName"] == self.name and item["ImageId"] == self.cfg["BENCH_IMAGE"]
                and item["InstanceChargeType"] == "PostPaid"
                and item["InstanceType"] == self.cfg["BENCH_INSTANCE_TYPE"]
                and item["VpcAttributes"]["VSwitchId"] == self.cfg["BENCH_VSWITCH"]
                and tags.get("Purpose") == "pg-sensor-benchmark" and tags.get("BenchmarkRun") == self.nonce
                and re.fullmatch(r"i-[a-z0-9]+", item["InstanceId"])
                and (not self.instance or self.instance == item["InstanceId"]),
                "Instance ownership check failed")
        return item

    def ready(self):
        def running():
            item = self.find()
            return item and item["Status"] == "Running"

        def online():
            result = self.call("DescribeCloudAssistantStatus", **{"InstanceId.1": self.instance})
            agents = result["InstanceCloudAssistantStatusSet"].get("InstanceCloudAssistantStatus", [])
            return any(a["InstanceId"] == self.instance and
                       str(a["CloudAssistantStatus"]).lower() == "true" for a in agents)

        wait_for(running, 180, 5, "ECS startup")
        wait_for(online, 150, 5, "Cloud Assistant")

    def command(self, script, timeout):
        content = base64.b64encode(script.encode()).decode()
        require(len(content) < 24 * 1024, "Command exceeds Cloud Assistant limit")
        token = self.call("RunCommand", Type="RunShellScript", ContentEncoding="Base64",
                          CommandContent=content, KeepCommand="false", Timeout=timeout,
                          **{"InstanceId.1": self.instance})["InvokeId"]

        def finished():
            reply = self.call("DescribeInvocationResults", InvokeId=token, InstanceId=self.instance,
                              ContentEncoding="Base64")
            rows = reply["Invocation"].get("InvocationResults", {}).get("InvocationResult", [])
            if not rows:
                return None
            require(len(rows) == 1 and rows[0]["InstanceId"] == self.instance
                    and rows[0].get("InvokeId", token) == token, "Unexpected command response")
            row = rows[0]
            status = row.get("InvocationStatus") or row.get("InvokeRecordStatus")
            if status in ("Pending", "Scheduled", "Running", "Starting", "Sent", "Stopping"):
                return None
            require(status in ("Success", "Finished") and int(row.get("ExitCode", -1)) == 0
                    and not int(row.get("Dropped", 0)), "Cloud Assistant command failed or truncated")
            return row

        complete = wait_for(finished, timeout + 30, 3 if timeout < 100 else 12, "command result")
        return base64.b64decode(complete.get("Output", ""), validate=True)

    def release(self):
        if not self.state.exists():
            return
        state = json.loads(self.state.read_text())
        self.nonce, self.instance = state["nonce"], state.get("instance")
        require(self.name == state["name"] and re.fullmatch("[a-f0-9]{32}", self.nonce),
                "Invalid run identity")
        # Do not delete on a partial or conflicting match, even during error recovery.
        item = wait_for(self.find, 45, 5, "owned instance for cleanup")
        self.instance = item["InstanceId"]
        self.call("DeleteInstance", InstanceId=self.instance, Force="true")
        wait_for(lambda: self.find() is None, 125, 5, "confirmed deletion")
        self.state.unlink()
        print("Confirmed temporary instance deletion.")


def report(raw, sha):
    # Publish an allowlist of numeric values. No VM stdout or business rows.
    payload = json.loads(raw)
    require(payload["rows"] == ROWS and payload["version"] == VERSION
            and payload["matched"] is True, "Archive result check failed")
    result = {"sha": sha, "version": VERSION, "rows": ROWS, "matched": True, "columns": 5}
    for key in ("blocks", "archive_bytes", "archive_seconds"):
        n = payload[key]
        require(type(n) in (int, float) and math.isfinite(n) and n > 0, "Invalid archive metric")
        result[key] = n
    summary = ["## Sensor archive · 500M rows, 5 columns",
               "", "| Query | Native PG (ms) | Plugin (ms) | Stored MySQL (ms) |",
               "| --- | ---: | ---: | ---: |"]
    for name in ("device_hour", "device_year"):
        result[name] = {}
        for arm in ("native", "plugin", "mysql_reference"):
            series = payload[name][arm]
            require(isinstance(series, list) and len(series) == 9 and all(
                type(v) in (int, float) and math.isfinite(v) and v > 0 for v in series
            ), "Invalid timing sample")
            result[name][arm] = series
        summary.append(f"| {name} | " + " | ".join(
            f"{median(times):.3f}" for times in result[name].values()) + " |")
    summary.extend(["", "Native queries use the original sensor table. The plugin uses the merged archive.",
                    "MySQL results come from the stored snapshot benchmark."])
    return result, "\n".join(summary) + "\n"


def main(mode):
    cfg = settings(os.environ)
    if mode == "check":
        package()
        return
    directory = Path(os.environ["RUNNER_TEMP"])
    clone = Clone(cfg, directory)
    if mode == "release":
        clone.release()
        return
    require(mode == "run", "Unknown mode")
    source = package()
    clone.create()
    clone.ready()
    scripts = list(commands(source, clone.nonce, cfg["BENCH_DIR"]))
    print("Transferring verified source via Cloud Assistant.", flush=True)
    for chunk in scripts[:-1]:
        clone.command(chunk, 60)
    print("Measuring native PostgreSQL, building the candidate and checking 500M rows.", flush=True)
    result, markdown = report(clone.command(scripts[-1], LIMIT), cfg["GITHUB_SHA"])
    (directory / "snapshot-report.json").write_text(json.dumps(result, indent=2))
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as out:
        out.write(markdown)


if __name__ == "__main__":
    main(sys.argv[1])
