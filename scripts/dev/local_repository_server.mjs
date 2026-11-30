#!/usr/bin/env node
import { createReadStream, statSync } from "node:fs";
import { createServer } from "node:http";
import { join, relative, resolve } from "node:path";

const [rootArg, portArg] = process.argv.slice(2);
if (!rootArg || !portArg) {
  console.error("usage: local_repository_server.mjs <root> <port>");
  process.exit(2);
}
const root = resolve(rootArg);
const port = Number(portArg);
const server = createServer((request, response) => {
  try {
    const pathname = decodeURIComponent(new URL(request.url ?? "/", "http://127.0.0.1").pathname);
    const candidate = resolve(join(root, `.${pathname}`));
    if (relative(root, candidate).startsWith("..") || !statSync(candidate).isFile()) {
      response.writeHead(404); response.end("not found"); return;
    }
    const size = statSync(candidate).size;
    response.writeHead(200, { "Content-Length": size, "Cache-Control": "no-cache" });
    createReadStream(candidate).pipe(response);
  } catch {
    response.writeHead(404); response.end("not found");
  }
});
server.listen(port, "127.0.0.1", () => {
  console.log(JSON.stringify({ schema: "algorover-local-repository-server-v1", root, port }));
});
