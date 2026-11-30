import { readFileSync, writeFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const repository = resolve(dirname(fileURLToPath(import.meta.url)), "../../..");
const serverRoot = process.env.ALGOROVER_SERVER_ROOT
  ? resolve(process.env.ALGOROVER_SERVER_ROOT)
  : resolve(repository, "../algorover-server");
const pairs = [
  ["server-mcp-owner-export-v1.json", "server-mcp-owner-export-v1.json", "algorover-server-mcp-owner-export-v1"],
  ["server-mcp-owner-export-v2.json", "server-mcp-owner-export-v2.json", "algorover-server-mcp-owner-export-v2"],
  ["strategy-discover-request-v2.json", "strategy-discover-request-v2.json", null],
  ["strategy-discover-response-v2.json", "strategy-discover-response-v2.json", null],
  ["failure-catalog.v2.json", "server-failure-catalog-v2.json", "algorover-failure-catalog-v2"],
];

for (const [sourceName, targetName, expectedSchema] of pairs) {
  const source = resolve(serverRoot, "contracts/marketplace", sourceName);
  const target = resolve(repository, "contracts/generated", targetName);
  const bytes = readFileSync(source, "utf8");
  const parsed = JSON.parse(bytes);
  if (expectedSchema !== null && parsed.schema !== expectedSchema) {
    throw new Error(`Unexpected schema in ${source}: ${String(parsed.schema)}`);
  }
  if (process.argv.includes("--write")) {
    writeFileSync(target, bytes);
  } else if (process.argv.includes("--check")) {
    if (readFileSync(target, "utf8") !== bytes) {
      throw new Error(`${targetName} is stale; run this script with --write`);
    }
  } else {
    process.stdout.write(bytes);
  }
}

const discoverOwner = JSON.parse(
  readFileSync(resolve(repository, "contracts/generated/server-mcp-owner-export-v2.json"), "utf8"),
);
const discoverInputBytes = `${JSON.stringify(discoverOwner.discover.input, null, 2)}\n`;
const discoverOutputBytes = `${JSON.stringify(discoverOwner.discover.output, null, 2)}\n`;
const inputTarget = resolve(repository, "plugins", "algorover-live", "strategy-discover-input.json");
const outputTarget = resolve(repository, "plugins", "algorover-live", "strategy-discover-output.json");
if (process.argv.includes("--write")) {
  writeFileSync(inputTarget, discoverInputBytes);
  writeFileSync(outputTarget, discoverOutputBytes);
} else if (process.argv.includes("--check")) {
  if (readFileSync(inputTarget, "utf8") !== discoverInputBytes) {
    throw new Error(`${inputTarget} is stale; run this script with --write`);
  }
  if (readFileSync(outputTarget, "utf8") !== discoverOutputBytes) {
    throw new Error(`${outputTarget} is stale; run this script with --write`);
  }
}
