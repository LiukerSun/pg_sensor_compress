"""Local checks only. No credentials, live API calls or cloud resources."""

import base64
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import aliyun_benchmark as bench
from aliyun_worker import setup_sql, sql_for_chunk


ENV = dict(
    ALIBABA_CLOUD_REGION_ID="cn-test", BENCH_IMAGE="m-test", BENCH_SNAPSHOT="s-demo",
    BENCH_VSWITCH="vsw-fake", BENCH_SECURITY_GROUP="sg-fake", BENCH_INSTANCE_TYPE="ecs.g.test",
    BENCH_DIR="/srv/test/baseline-500m", GITHUB_RUN_ID="400", GITHUB_RUN_ATTEMPT="2",
    GITHUB_SHA="c" * 40, GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_REF="refs/heads/main",
    GITHUB_REPOSITORY_ID="1501837937",
)


class Service:
    def __init__(self):
        self.calls = []
        self.image = dict(ImageId="m-test", Status="Available", ImageOwnerAlias="self", OSType="linux",
                          Size=1024, DiskDeviceMappings={"DiskDeviceMapping": [
                              {"SnapshotId": "s-demo", "Type": "system"}]})
        self.instance = None
        self.lost_response = self.fail_command = False

    def __call__(self, method, **p):
        self.calls.append((method, p))
        if method == "DescribeImages":
            return {"Images": {"Image": [self.image]}}
        if method == "RunInstances":
            self.instance = dict(InstanceId="i-clone", Status="Running", Tags={"Tag": [
                {"TagKey": p[f"Tag.{i}.Key"], "TagValue": p[f"Tag.{i}.Value"]} for i in (1, 2)]},
                InstanceName=p["InstanceName"], InstanceType=p["InstanceType"],
                ImageId=p["ImageId"], InstanceChargeType=p["InstanceChargeType"],
                VpcAttributes={"VSwitchId": p["VSwitchId"]})
            if self.lost_response:
                raise RuntimeError("response lost")
            return {"InstanceIdSets": {"InstanceIdSet": ["i-clone"]}}
        if method == "DescribeInstances":
            return {"Instances": {"Instance": [self.instance] if self.instance else []}}
        if method == "DescribeCloudAssistantStatus":
            return {"InstanceCloudAssistantStatusSet": {"InstanceCloudAssistantStatus": [
                dict(InstanceId="i-clone", CloudAssistantStatus="true")]}}
        if method == "RunCommand":
            assert p["InstanceId.1"] == "i-clone" and p["KeepCommand"] == "false"
            return {"InvokeId": "t-fake"}
        if method == "DescribeInvocationResults":
            return {"Invocation": {"InvocationResults": {"InvocationResult": [
                dict(InstanceId="i-clone", InvokeId="t-fake", InvocationStatus="Success",
                     ExitCode=int(self.fail_command), Output="b2s=")]}}}
        if method == "DeleteInstance":
            assert p["InstanceId"] == "i-clone"
            self.instance = None
            return {}
        raise AssertionError(method)


class TestCloudBenchmark(unittest.TestCase):
    def setUp(self):
        self.enterContext(redirect_stdout(io.StringIO()))
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.service = Service()
        self.clone = bench.Clone(bench.settings(ENV), self.temp, self.service)

    def test_workflow_is_manual_and_fails_closed(self):
        source = (bench.ROOT / ".github/workflows/aliyun-benchmark.yml").read_text()
        self.assertIn("workflow_dispatch:", source)
        for key in ("pull_request:", "push:", "schedule:", "ACCESS_KEY", "SSH_KEY", "pull_request_target:"):
            self.assertNotIn(key, source)
        for rule in ("default: false", "if: inputs.provision", "id-token: write",
                     "environment: aliyun-benchmark", "cancel-in-progress: false",
                     "if: always() && steps.measure.outcome != 'skipped'", "aliyun_benchmark.py release"):
            self.assertIn(rule, source)
        for key in ("id-token: write", "secrets.ALICLOUD_"):
            self.assertNotIn(key, source.split("  benchmark:")[0])
        for k, v in (("GITHUB_REF", "refs/heads/feature"), ("GITHUB_EVENT_NAME", "pull_request"),
                     ("GITHUB_REPOSITORY_ID", "42"), ("BENCH_DIR", "/srv/../baseline-500m"),
                     ("BENCH_IMAGE", "m-unsafe; echo"), ("BENCH_SNAPSHOT", "")):
            with self.assertRaises(RuntimeError):
                bench.settings({**ENV, k: v})

    def test_rejects_snapshot_mismatch_before_provision(self):
        self.service.image["DiskDeviceMappings"]["DiskDeviceMapping"][0]["SnapshotId"] = "s-wrong"
        with self.assertRaises(RuntimeError):
            self.clone.create()
        self.clone.release()
        self.assertEqual([name for name, _ in self.service.calls], ["DescribeImages"])

    def test_bounded_one_instance_lifecycle(self):
        self.clone.create()
        self.clone.ready()
        params = self.service.calls[1][1]
        self.assertEqual(params["Amount"], 1)
        self.assertEqual(params["InternetMaxBandwidthOut"], 0)
        self.assertEqual(params["InstanceChargeType"], "PostPaid")
        self.assertEqual(params["SystemDisk.Size"], 1024)
        self.assertIn("AutoReleaseTime", params)
        self.assertNotIn("Password", params)
        self.assertEqual(self.clone.command("true", 30), b"ok")
        with self.assertRaises(RuntimeError):
            self.clone.command("x" * 25000, 10)
        self.clone.release()
        self.clone.release()
        self.assertIsNone(self.service.instance)
        self.assertEqual(sum(k == "DeleteInstance" for k, _ in self.service.calls), 1)

    def test_lost_response_cleanup_uses_run_tag(self):
        self.service.lost_response = True
        with self.assertRaises(RuntimeError):
            self.clone.create()
        fresh = bench.Clone(bench.settings(ENV), self.temp, self.service)
        fresh.release()
        self.assertIsNone(self.service.instance)
        self.assertEqual(self.service.calls[2][1]["Tag.1.Value"], self.service.calls[1][1]["ClientToken"])

    def test_wrong_tags_prevent_command_and_delete(self):
        self.clone.create()
        self.service.instance["Tags"]["Tag"][1]["TagValue"] = "other-job"
        for action in [self.clone.ready, self.clone.release]:
            with self.assertRaises(RuntimeError):
                action()
        self.assertFalse(any(k in ("DeleteInstance", "RunCommand") for k, _ in self.service.calls))

    def test_failed_command_still_releases(self):
        self.clone.create()
        self.service.fail_command = True
        with self.assertRaises(RuntimeError):
            self.clone.command("false", 30)
        bench.Clone(bench.settings(ENV), self.temp, self.service).release()
        self.assertIsNone(self.service.instance)
        with patch.object(bench.time, "monotonic", side_effect=[0, 10]):
            with self.assertRaises(RuntimeError):
                bench.wait_for(lambda: None, 5, 1, "agent")

    def test_transport_is_bounded_and_contains_no_database(self):
        packed = bench.package()
        scripts = list(bench.commands(packed, "0" * 32, ENV["BENCH_DIR"]))
        for script in scripts:
            self.assertLess(len(base64.b64encode(script.encode())), 24 * 1024)
        self.assertEqual(b"".join(base64.b64decode(s.splitlines()[-2]) for s in scripts[:-1]), packed)
        with tarfile.open(fileobj=io.BytesIO(packed)) as archive:
            files = archive.getnames()
            self.assertIn("aliyun_worker.py", files)
            self.assertIn("sensor_compress.control", files)
            self.assertTrue(all("/" not in f and not f.endswith((".json", ".gz", ".bin")) for f in files))

    def test_only_numeric_timings_are_published(self):
        sample = dict(rows=bench.ROWS, version=bench.VERSION, matched=True, archive_seconds=1,
                      blocks=2, archive_bytes=5, device="private")
        for q in ("device_hour", "device_year"):
            sample[q] = dict(native=[1] * 9, plugin=[2] * 9, mysql_reference=[3] * 9, data="private")
        result, summary = bench.report(json.dumps(sample).encode(), ENV["GITHUB_SHA"])
        self.assertNotIn("private", json.dumps(result) + summary)
        for broken in ([1], [float("inf")] * 9, ["private"] * 9):
            sample["device_hour"]["native"] = broken
            with self.assertRaises(RuntimeError):
                bench.report(json.dumps(sample).encode(), ENV["GITHUB_SHA"])

    def test_guest_sql_uses_bounded_read_only_source_ranges(self):
        for p, name in ((1, "source"), (2, "p2")):
            q = sql_for_chunk(p, name, 0, 32768)
            for keyword in ("DELETE", "TRUNCATE", "UPDATE"):
                self.assertNotIn(keyword, q)
            self.assertIn("ctid < '(32768,0)'", q)
            self.assertIn("sensor_compress._verified_columns", q)
        with self.assertRaises(RuntimeError):
            sql_for_chunk(7, 'invalid"name', 0, 10)
        self.assertIn("CREATE EXTENSION", setup_sql(bench.VERSION))
