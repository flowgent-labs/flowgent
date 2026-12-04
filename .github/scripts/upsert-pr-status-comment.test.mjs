import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import test from "node:test";

const script = fileURLToPath(new URL("./upsert-pr-status-comment.mjs", import.meta.url));
const render = (summaries = {}, environment = {}) => execFileSync(process.execPath, [script], {
  encoding: "utf8",
  env: {
    ...process.env,
    GITHUB_REPOSITORY: "flowgent-labs/flowgent",
    FLOWGENT_PR_NUMBER: "2",
    GH_TOKEN: "fixture-token",
    FLOWGENT_COMMENT_KIND: "ci",
    FLOWGENT_COMMENT_PHASE: "final",
    FLOWGENT_COMMENT_DRY_RUN: "true",
    FLOWGENT_RUN_URL: "https://github.com/flowgent-labs/flowgent/actions/runs/123",
    FLOWGENT_BUILD_RESULT: "success",
    FLOWGENT_E2E_KUBERNETES_RESULT: "failure",
    FLOWGENT_E2E_DOCKER_RESULT: "success",
    FLOWGENT_E2E_KUBERNETES_SUMMARY_BASE64: "",
    FLOWGENT_E2E_DOCKER_SUMMARY_BASE64: "",
    ...Object.fromEntries(Object.entries(summaries).map(([backend, markdown]) => [
      `FLOWGENT_E2E_${backend}_SUMMARY_BASE64`,
      Buffer.from(markdown).toString("base64"),
    ])),
    ...environment,
  },
});

test("renders report headings and tables as Markdown, preserving report code fences", () => {
  const report = "# E2E Verification Summary\n\n| ID | Result |\n| --- | --- |\n| 01 | PASS |\n\n```log\nexample output\n```";
  const body = render({ KUBERNETES: report, DOCKER: report });
  assert.ok(body.includes("### Kubernetes E2E summary\n\n" + report));
  assert.ok(body.includes("### Docker Compose E2E summary\n\n" + report));
  assert.ok(!body.includes("```text\n# E2E Verification Summary"));
  assert.ok(body.endsWith("and E2E evidence.\n"));
});

test("keeps combined reports within the comment budget and closes truncated fences", () => {
  const report = "# Long report\n\n```log\n" + "detail\n".repeat(10_000) + "```";
  const body = render({ KUBERNETES: report, DOCKER: report });
  assert.ok(body.length < 60_000);
  assert.equal((body.match(/Summary truncated/g) || []).length, 2);
  assert.equal((body.match(/^```/gm) || []).length, 4);
  assert.ok(body.includes("**CI failed.**"));
});

test("handles missing reports while preserving the final status", () => {
  const body = render();
  assert.equal((body.match(/summary was not generated/g) || []).length, 2);
  assert.ok(body.includes("Kubernetes E2E: ❌ failure"));
  assert.ok(body.includes("Docker Compose E2E: ✅ success"));
});

test("links all dirty packages to the flowgent-labs registry", () => {
  const body = render({}, {
    FLOWGENT_DIRTY_TAG: "dirty-pr2-12345678",
    FLOWGENT_DIRTY_CHART_VERSION: "0.1.0-dirty.pr2.g12345678",
  });
  assert.ok(body.includes("ghcr.io/flowgent-labs/flowgent:dirty-pr2-12345678"));
  assert.ok(body.includes("ghcr.io/flowgent-labs/flowgent-web:dirty-pr2-12345678"));
  assert.ok(body.includes("oci://ghcr.io/flowgent-labs/flowgent-charts --version 0.1.0-dirty.pr2.g12345678"));
});

test("reports cleanup failure separately from successful artifact publication", () => {
  const environment = {
    FLOWGENT_COMMENT_KIND: "release",
    FLOWGENT_PREPARE_RESULT: "success",
    FLOWGENT_RELEASE_RESULT: "success",
    FLOWGENT_RELEASE_VERSION: "3.0.1",
    FLOWGENT_RELEASE_TAG: "v3.0.1",
  };
  const failed = render({}, { ...environment, FLOWGENT_CLEANUP_RESULT: "failure" });
  assert.ok(failed.includes("Artifacts published, but dirty artifact cleanup failed."));
  assert.ok(!failed.includes("Release completed successfully"));
  const passed = render({}, { ...environment, FLOWGENT_CLEANUP_RESULT: "success" });
  assert.ok(passed.includes("ghcr.io/flowgent-labs/flowgent:3.0.1"));
  assert.ok(passed.includes("ghcr.io/flowgent-labs/flowgent-web:3.0.1"));
  assert.ok(passed.includes("oci://ghcr.io/flowgent-labs/flowgent-charts --version 3.0.1"));
  assert.ok(passed.includes("this PR's dirty images and charts were deleted"));
});
