import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import test from "node:test";
import {hostVersion, reviewedTools, sourceReview, verifiedInputs} from "../scripts/source-review.mjs";

test("dev patches keep source approval while code, scripts, majors and runtime changes require review", async () => {
  const {pins} = await verifiedInputs();
  const files = new Map(["package.json", "package-lock.json", "src/index.ts"].map(name =>
    ["core/" + name, readFileSync(new URL("../../../executors/core/" + name, import.meta.url))]));
  const review = () => sourceReview(files, "core");
  const pkg = JSON.parse(files.get("core/package.json")), lock = JSON.parse(files.get("core/package-lock.json"));
  function update() {
    lock.packages[""].devDependencies = {...pkg.devDependencies};
    files.set("core/package.json", JSON.stringify(pkg));
    files.set("core/package-lock.json", JSON.stringify(lock));
    return review();
  }
  assert.ok(pins.core.review);
  const original = review();
  const tool = Object.keys(pkg.devDependencies)[0];
  const version = pkg.devDependencies[tool];
  pkg.devDependencies[tool] = version.replace(/\d+$/, n => String(Number(n) + 1));
  assert.equal(update(), original);
  pkg.devDependencies[tool] = "^999.0.0";
  assert.notEqual(update(), original);
  pkg.devDependencies[tool] = version;
  const build = pkg.scripts.build;
  pkg.scripts.build += " --help";
  assert.notEqual(update(), original);
  pkg.scripts.build = build;
  assert.equal(update(), original);
  files.set("core/src/index.ts", "unreviewed");
  assert.notEqual(review(), original);
  Object.values(lock.packages).find(dep => dep.dev).dev = false;
  assert.throws(update, /Unreviewed executor dependency/);
});

test("the manifest follows the exact host and rejects split SDK updates", async () => {
  const pkg = JSON.parse(readFileSync(new URL("../package.json", import.meta.url)));
  const lock = JSON.parse(readFileSync(new URL("../package-lock.json", import.meta.url)));
  const {pins} = await verifiedInputs();
  assert.equal(pins.openclaw, pkg.peerDependencies.openclaw);
  lock.packages["node_modules/@openclaw/ai"].version = "0.0.0";
  assert.throws(() => hostVersion(pkg, lock), /must agree/);
});

test("packaging refuses build tools that nobody reviewed", async () => {
  const {pins, inputs} = await verifiedInputs();
  reviewedTools({pins, inputs});
  assert.throws(() => reviewedTools({pins, inputs: {...inputs, "executors/core/package-lock.json": "0".repeat(64)}}),
    /Unreviewed executor build tools/);
  assert.throws(() => reviewedTools({pins: {...pins, core: {...pins.core, lock: undefined}}, inputs}), /Unreviewed executor build tools/);
});
