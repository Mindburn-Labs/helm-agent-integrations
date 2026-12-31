// Package the existing source-owned implementations; never maintain an auth or
// transport copy in this plugin's source. Parent qualification builds core first.
import {cp, mkdir, readFile, readdir, rm, writeFile} from "node:fs/promises";
import {join, relative} from "node:path";
import {hash, plugin, reviewedTools, root, verifiedInputs} from "./source-review.mjs";

const {pins, inputs, boundary} = await verifiedInputs();
reviewedTools({pins, inputs});
const output = join(plugin, "dist");
const coreDist = join(root, pins.core.directory, "dist");
await readFile(join(coreDist, "index.js"));
await rm(output, {recursive: true, force: true});
await mkdir(output, {recursive: true});
await cp(coreDist, join(output, "executor"), {recursive: true,
  filter: (source) => !source.includes("/testing/") && !source.endsWith("/testing")
    && !source.includes("test-utils") && !/\.test\.(js|d\.ts)$/.test(source)});
await writeFile(join(output, "boundary.mjs"), boundary);
for (const name of ["config.mjs", "runtime.mjs", "index.mjs"]) {
  const source = await readFile(join(plugin, "src", name), "utf8");
  await writeFile(join(output, name), source
    .replace("../../../executors/core/dist/index.js", "./executor/index.js")
    .replace("../../../workers/openclaw/boundary.mjs", "./boundary.mjs"));
  inputs[`plugins/openclaw/src/${name}`] = hash(source);
}
await cp(join(root, "LICENSE"), join(plugin, "LICENSE"));
const files = {};
async function inventory(directory) {
  for (const entry of await readdir(directory, {withFileTypes: true})) {
    const path = join(directory, entry.name);
    if (entry.isDirectory()) await inventory(path);
    else files[relative(output, path)] = hash(await readFile(path));
  }
}
await inventory(output);
await writeFile(join(output, "source-manifest.json"), JSON.stringify({schema: "helm.openclaw.package-sources/v1",
  pins, inputs, files}, null, 2) + "\n");
console.log("Assembled native plugin from pinned executor core and worker boundary; no publication or runtime proof");
