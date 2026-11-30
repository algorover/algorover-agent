import { mkdir, readFile, rename, rm, stat } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { build } from "vite";
import { CARD_VIEWS, MAX_PAGE_BYTES, cardConfig } from "./bundle-options.mjs";

const appRoot = fileURLToPath(new URL("..", import.meta.url));

export async function buildCards(output = path.join(appRoot, "dist")) {
  await rm(output, { recursive: true, force: true });
  await mkdir(output, { recursive: true });
  const pages = {};
  for (const name of CARD_VIEWS) {
    const work = path.join(output, `.${name}`);
    await build(cardConfig(name, work));
    const page = path.join(output, `${name}.html`);
    await rename(path.join(work, "index.html"), page);
    await rm(work, { recursive: true, force: true });
    const { size } = await stat(page);
    if (size > MAX_PAGE_BYTES) throw new Error(`${name}.html is ${size} bytes, over the ${MAX_PAGE_BYTES}-byte card budget`);
    pages[name] = { path: page, bytes: size, text: await readFile(page, "utf8") };
  }
  return pages;
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const pages = await buildCards();
  for (const [name, page] of Object.entries(pages)) console.log(`${name}.html ${page.bytes} bytes`);
}
