import assert from "node:assert/strict";
import {createHash} from "node:crypto";
import {execFileSync} from "node:child_process";
import {readFile} from "node:fs/promises";
import {join, resolve} from "node:path";
import {fileURLToPath} from "node:url";

export const root = fileURLToPath(new URL("../../../", import.meta.url));
export const plugin = resolve(root, "plugins/openclaw");
export const hash = (bytes) => createHash("sha256").update(bytes).digest("hex");
const git = (...args) => execFileSync("git", args, {cwd: root, maxBuffer: 4 * 1024 * 1024});

// Pin the application, build commands, tool names and major lines. This holds on
// every pull request; reviewedTools pins the exact build tools for packaging.
export function sourceReview(files, directory) {
  const pkg = JSON.parse(files.get(directory + "/package.json"));
  const lock = JSON.parse(files.get(directory + "/package-lock.json"));
  assert.deepEqual(lock.packages[""].devDependencies, pkg.devDependencies);
  for (const [path, dep] of Object.entries(lock.packages)) {
    if (!path) continue;
    if (dep.dev !== true || !dep.integrity?.startsWith("sha512-")
        || !dep.resolved?.startsWith("https://registry.npmjs.org/")) {
      throw new Error("Unreviewed executor dependency: " + path);
    }
  }
  lock.packages = {"": lock.packages[""]};
  for (const [name, version] of Object.entries(pkg.devDependencies)) {
    const match = /^([~^]?\d+)\.\d+\.\d+$/.exec(version);
    if (!match) throw new Error("Unreviewed tool version: " + name);
    lock.packages[""].devDependencies[name] = pkg.devDependencies[name] = match[1];
  }
  const digests = Object.fromEntries([...files.keys()].sort().map(path => [path, hash(files.get(path))]));
  digests[directory + "/package.json"] = hash(JSON.stringify(pkg));
  digests[directory + "/package-lock.json"] = hash(JSON.stringify(lock));
  return hash(JSON.stringify(digests));
}

// The compiler writes the shipped JavaScript, so a package is assembled only with
// the reviewed lock. A weekly tool update passes CI and waits here for a review.
export function reviewedTools({pins, inputs}) {
  if (inputs[pins.core.directory + "/package-lock.json"] !== pins.core.lock) {
    throw new Error("Unreviewed executor build tools: review the lock, then update source-pins.json");
  }
}

export function hostVersion(pkg, lock) {
  const version = pkg.peerDependencies.openclaw;
  assert.match(version, /^\d+\.\d+\.\d+$/, "The OpenClaw peer must be exact");
  const root = lock.packages[""];
  for (const spec of [pkg.devDependencies.openclaw, pkg.dependencies["@openclaw/ai"],
    root.peerDependencies.openclaw, root.devDependencies.openclaw, root.dependencies["@openclaw/ai"],
    lock.packages["node_modules/openclaw"].version, lock.packages["node_modules/@openclaw/ai"].version]) {
    assert.equal(spec, version, "OpenClaw peer, SDK and locked host must agree");
  }
  return version;
}

export async function verifiedInputs() {
  const pins = JSON.parse(await readFile(join(plugin, "source-pins.json"), "utf8"));
  const inputs = {};
  async function verifiedSource(path) {
    const bytes = await readFile(join(root, path));
    inputs[path] = hash(bytes);
    if (inputs[path] !== hash(git("show", `HEAD:${path}`))) throw new Error("Modified source: " + path);
    return bytes;
  }
  const metadata = async (file) => {
    const bytes = await readFile(join(plugin, file));
    inputs["plugins/openclaw/" + file] = hash(bytes);
    return JSON.parse(bytes);
  };
  pins.openclaw = hostVersion(await metadata("package.json"), await metadata("package-lock.json"));
  const files = new Map();
  for (const entry of git("ls-tree", "-r", "-z", "HEAD", "--", pins.core.directory).toString().split("\0")) {
    if (!entry) continue;
    if (!entry.startsWith("100644 blob ")) throw new Error("Unreviewed core file mode: " + entry);
    const path = entry.slice(entry.indexOf("\t") + 1);
    files.set(path, await verifiedSource(path));
  }
  if (sourceReview(files, pins.core.directory) !== pins.core.review) throw new Error("Unreviewed executor core");
  if (git("rev-parse", `HEAD:${pins.boundary.path}`).toString().trim() !== pins.boundary.blob) {
    throw new Error("Unreviewed worker boundary");
  }
  const boundary = await verifiedSource(pins.boundary.path);
  return {pins, inputs, boundary};
}
