"""Exercise the release gates, version allocation, and real chart promotion locally."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())


def release_step(step_id):
    return next(
        step["run"]
        for step in WORKFLOW["jobs"]["prepare"]["steps"]
        if step.get("id") == step_id
    )


class ReleaseGateTests(unittest.TestCase):
    def execute(self, step, fixture, **environment):
        with tempfile.TemporaryDirectory(prefix="flowgent-release-") as directory:
            temporary = Path(directory)
            helper = """#!/usr/bin/env python3
import json, os, subprocess, sys
from pathlib import Path
fixture = json.loads(os.environ["RELEASE_FIXTURE"])
args = sys.argv[1:]
if Path(sys.argv[0]).name == "gh":
    query = args[args.index("--jq") + 1]
    result = subprocess.run(["jq", "-r", query], input=json.dumps({"workflow_runs": fixture["runs"]}), text=True)
    sys.exit(result.returncode)
if args[0] == "tag":
    print(fixture.get("head_tag", "") if "--points-at" in args else fixture.get("latest", ""))
elif args[0] == "rev-parse":
    print({"FETCH_HEAD": fixture.get("head", "abcdef1234567890"),
           "HEAD^{tree}": fixture.get("merge_tree", "same-tree"),
           "FETCH_HEAD^{tree}": "same-tree"}[args[1]])
"""
            for name in ("git", "gh"):
                executable = temporary / name
                executable.write_text(helper)
                executable.chmod(0o755)
            output = temporary / "output"
            output.touch()
            result = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", release_step(step)],
                cwd=ROOT,
                text=True,
                capture_output=True,
                env={
                    **os.environ,
                    "PATH": directory + os.pathsep + os.environ["PATH"],
                    "GITHUB_OUTPUT": str(output),
                    "GITHUB_REPOSITORY": "flowgent-labs/flowgent",
                    "PR_NUMBER": "2",
                    "HEAD_SHA": "abcdef1234567890",
                    "RELEASE_FIXTURE": json.dumps(fixture),
                    **environment,
                },
            )
            outputs = dict(
                line.split("=", 1) for line in output.read_text().splitlines()
            )
            return result, outputs

    def test_all_merged_title_types_allocate_aligned_semantic_versions(self):
        for title, version in (
            ("refactor: engine", "4.0.0"),
            ("refactor(core): engine", "4.0.0"),
            ("feat(web): editor", "3.3.0"),
            ("fix: retry", "3.2.2"),
            ("docs: guide", "3.2.2"),
            ("chore: deps", "3.2.2"),
        ):
            with self.subTest(title=title):
                result, outputs = self.execute(
                    "version", {"latest": "v3.2.1"}, PR_TITLE=title
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    outputs,
                    {"version": version, "tag": "v" + version, "published": "false"},
                )

    def test_release_retry_reuses_the_merge_commits_existing_version(self):
        result, outputs = self.execute(
            "version",
            {"head_tag": "v3.2.1", "latest": "v4.0.0"},
            PR_TITLE="feat: editor",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            outputs, {"version": "3.2.1", "tag": "v3.2.1", "published": "true"}
        )

    def test_first_release_and_nonstable_tags(self):
        result, outputs = self.execute(
            "version", {"latest": "v99.0.0-rc.1\nv1.0.0"}, PR_TITLE="fix: retry"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(outputs["version"], "1.0.1")
        result, outputs = self.execute("version", {}, PR_TITLE="chore: initial")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(outputs["version"], "0.0.1")

    def test_only_latest_successful_ci_for_the_final_head_can_be_promoted(self):
        def run(number, conclusion="success", status="completed"):
            return {
                "id": number,
                "run_number": number,
                "status": status,
                "conclusion": conclusion,
                "pull_requests": [],
            }

        cases = [
            ([run(1)], True),
            ([run(1), run(2, "failure")], False),
            ([run(1), run(2, None, "in_progress")], False),
            ([run(1), run(2, "cancelled")], False),
            ([], False),
        ]
        for runs, passes in cases:
            with self.subTest(runs=runs):
                result, outputs = self.execute("source", {"runs": runs})
                self.assertEqual(result.returncode == 0, passes, result.stderr)
                if passes:
                    self.assertEqual(outputs["dirty_tag"], "dirty-pr2-abcdef12")
                    self.assertTrue(
                        outputs["dirty_chart_version"].endswith("-dirty.pr2.gabcdef12")
                    )

    def test_tree_drift_and_wrong_head_block_promotion(self):
        for fixture in ({"merge_tree": "untested-tree"}, {"head": "wrong-head"}):
            result, _ = self.execute("source", fixture)
            self.assertNotEqual(result.returncode, 0)


class ChartPromotionTests(unittest.TestCase):
    def test_promotion_preserves_tested_chart_payload_and_aligns_image_versions(self):
        def helm(*args):
            return subprocess.run(
                ["helm", *args], check=True, capture_output=True, text=True
            ).stdout

        def payload(archive):
            with tarfile.open(archive) as chart:
                return {
                    member.name: chart.extractfile(member).read()
                    for member in chart.getmembers()
                    if member.isfile() and member.name != "flowgent-charts/Chart.yaml"
                }

        with tempfile.TemporaryDirectory(prefix="flowgent-chart-") as directory:
            temporary = Path(directory)
            dirty = "0.1.0-dirty.pr2.gabcdef12"
            helm(
                "package",
                str(ROOT / "deploy/helm/flowgent"),
                "--destination",
                directory,
                "--version",
                dirty,
                "--app-version",
                "dirty-pr2-abcdef12",
            )
            source = temporary / f"flowgent-charts-{dirty}.tgz"
            with tarfile.open(source) as chart:
                chart.extractall(temporary / "tested", filter="data")
            helm(
                "package",
                str(temporary / "tested/flowgent-charts"),
                "--destination",
                directory,
                "--version",
                "3.0.1",
                "--app-version",
                "3.0.1",
            )
            release = temporary / "flowgent-charts-3.0.1.tgz"
            self.assertEqual(payload(source), payload(release))
            metadata = yaml.safe_load(helm("show", "chart", str(release)))
            self.assertEqual(
                (metadata["name"], metadata["version"], metadata["appVersion"]),
                ("flowgent-charts", "3.0.1", "3.0.1"),
            )
            rendered = helm("template", "fixture", str(release))
            images = {
                container["image"]
                for document in yaml.safe_load_all(rendered)
                if document and document["kind"] == "Deployment"
                for container in document["spec"]["template"]["spec"]["containers"]
                if container["image"].startswith("ghcr.io/flowgent-labs/flowgent")
            }
            self.assertEqual(
                images,
                {
                    "ghcr.io/flowgent-labs/flowgent:3.0.1",
                    "ghcr.io/flowgent-labs/flowgent-web:3.0.1",
                },
            )
            self.assertIn("app.kubernetes.io/name: flowgent\n", rendered)
