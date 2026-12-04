import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";

const script = fileURLToPath(new URL("./cleanup-ghcr-dirty-images.sh", import.meta.url));
const version = (id, ...tags) => ({ id, metadata: { container: { tags } } });

const cleanup = (packages, options = {}) => {
  const directory = mkdtempSync(join(tmpdir(), "flowgent-cleanup-"));
  try {
    writeFileSync(join(directory, "fixture.json"), JSON.stringify({ packages, ...options }));
    // All API requests stay in this fixture; the real gh executable is never called.
    writeFileSync(join(directory, "gh"), `#!${process.execPath}
const fs = require("node:fs");
const path = require("node:path");
const directory = __dirname;
const fixture = JSON.parse(fs.readFileSync(path.join(directory, "fixture.json")));
const args = process.argv.slice(2);
const endpoint = args.find(arg => arg.startsWith("/"));
if (process.env.GH_TOKEN !== "fixture-token") process.exit(90);
if (endpoint.startsWith("/repos/")) {
  console.log(JSON.stringify({ merged: fixture.merged !== false }));
} else if (endpoint.startsWith("/users/") && endpoint.split("/").length === 3) {
  console.log(fixture.ownerType || "Organization");
} else {
  const package = decodeURIComponent(endpoint.split("/packages/container/")[1].split("/")[0]);
  if (args.includes("DELETE")) {
    if (fixture.failDelete) process.exit(1);
    fs.appendFileSync(path.join(directory, "deleted"), endpoint + "\\n");
  } else {
    if (fixture.failList) process.exit(1);
    console.log(JSON.stringify([fixture.packages[package]]));
  }
}
`, { mode: 0o755 });
    const result = spawnSync("bash", [script, "flowgent-labs/flowgent", "2", options.owner || "flowgent-labs", ...Object.keys(packages)], {
      encoding: "utf8",
      env: {
        ...process.env,
        PATH: directory + ":" + process.env.PATH,
        GH_TOKEN: "fixture-token",
      },
    });
    let deleted = [];
    try {
      deleted = readFileSync(join(directory, "deleted"), "utf8").trim().split("\n");
    } catch (error) {
      if (error.code !== "ENOENT") throw error;
    }
    return { ...result, deleted };
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
};

test("deletes every dirty revision of one merged PR across images and charts", () => {
  const result = cleanup({
    flowgent: [
      version(1, "dirty-pr2-12345678"),
      version(2, "dirty-pr2-87654321"), // Includes commits removed by force-push.
      version(3, "dirty-pr20-12345678"),
      version(4, "3.0.1", "latest"),
      version(5), // Platform manifests remain available to the formal index.
    ],
    "flowgent-web": [version(6, "dirty-pr2-12345678"), version(7, "latest")],
    "flowgent-charts": [
      version(8, "0.1.0-dirty.pr2.g12345678"),
      version(9, "0.1.0-dirty.pr2.g87654321"),
      version(10, "0.1.0-dirty.pr20.g12345678"),
      version(11, "3.0.1"),
    ],
  });
  assert.equal(result.status, 0, result.stdout + result.stderr);
  assert.deepEqual(result.deleted.map(endpoint => endpoint.split("/").at(-1)), ["1", "2", "6", "8", "9"]);
  assert.ok(result.deleted.every(endpoint => endpoint.startsWith("/orgs/flowgent-labs/packages/container/")));
});

test("refuses dirty versions shared with a formal tag or another PR", () => {
  const result = cleanup({ flowgent: [
    version(1, "dirty-pr2-12345678", "3.0.1"),
    version(2, "dirty-pr2-87654321", "dirty-pr3-87654321"),
    version(3, "dirty-pr2-abcdef12"),
  ] });
  assert.equal(result.status, 1);
  assert.deepEqual(result.deleted.map(endpoint => endpoint.split("/").at(-1)), ["3"]);
  assert.equal((result.stdout.match(/Refusing to delete/g) || []).length, 2);
});

test("never deletes artifacts for an unmerged PR", () => {
  const result = cleanup({ flowgent: [version(1, "dirty-pr2-12345678")] }, { merged: false });
  assert.notEqual(result.status, 0);
  assert.deepEqual(result.deleted, []);
});

test("reports package list and deletion failures", () => {
  for (const failure of ["failList", "failDelete"]) {
    const result = cleanup({ flowgent: [version(1, "dirty-pr2-12345678")] }, { [failure]: true });
    assert.equal(result.status, 1, failure);
    assert.deepEqual(result.deleted, []);
  }
});

test("supports user-owned packages and idempotent cleanup", () => {
  const user = cleanup({ flowgent: [version(1, "dirty-pr2-12345678")] }, { ownerType: "User", owner: "fixture-user" });
  assert.equal(user.status, 0, user.stderr);
  assert.deepEqual(user.deleted, ["/users/fixture-user/packages/container/flowgent/versions/1"]);
  const result = cleanup({ flowgent: [version(1, "3.0.1"), version(2)] });
  assert.equal(result.status, 0, result.stderr);
  assert.deepEqual(result.deleted, []);
});
