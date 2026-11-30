import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import test from "node:test";
import { canonicalBytes, validateManifest } from "./bootstrap.mjs";

const fixture = JSON.parse(readFileSync(new URL("../../contracts/runtime/v1/examples/linux-example.json", import.meta.url), "utf8"));

function manifest(version, abi) {
  const value = structuredClone(fixture);
  Object.assign(value.payload.python, { version, abi });
  value.payload.target.archive_format = "zip";
  value.runtime_id = `sha256:${createHash("sha256").update(canonicalBytes(value.payload)).digest("hex")}`;
  return value;
}

test("accepts newer CPython only with matching ABI", () => {
  for (const [version, abi] of [["3.12.13", "cp312"], ["3.14.7", "cp314"], ["3.15.0", "cp315"], ["4.0.0", "cp40"]]) {
    assert.doesNotThrow(() => validateManifest(manifest(version, abi), { enforcePlatform: false }));
  }
  for (const [version, abi] of [["3.11.9", "cp311"], ["3.14.7", "cp312"], ["3.14.7", "cp314t"], ["3.15.0rc1", "cp315"], ["03.14.7", "cp0314"], ["3.14.07", "cp314"]]) {
    assert.throws(() => validateManifest(manifest(version, abi), { enforcePlatform: false }), { code: "python_identity_invalid" });
  }
});
