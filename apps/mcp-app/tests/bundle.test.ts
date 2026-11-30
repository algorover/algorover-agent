import assert from "node:assert/strict";
import { mkdtemp, rm } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { test } from "vitest";
import { z } from "zod/v4";
import { buildCards } from "../scripts/build.mjs";
import { CARD_VIEWS, MAX_PAGE_BYTES } from "../scripts/bundle-options.mjs";

test("zod keeps validating with English messages only", () => {
  const result = z.object({ a: z.string() }).safeParse({ a: 1 });
  assert.equal(result.success, false);
  assert.equal(result.error?.issues[0]?.message, "Invalid input: expected string, received number");
  assert.deepEqual(Object.keys(z.locales), ["en"]);
});

test("every card builds into one self-contained page within its budget", async () => {
  const output = await mkdtemp(path.join(os.tmpdir(), "algorover-cards-"));
  try {
    const pages = await buildCards(output);
    assert.deepEqual(Object.keys(pages), CARD_VIEWS);
    for (const [name, page] of Object.entries(pages)) {
      assert.ok(page.bytes <= MAX_PAGE_BYTES, `${name} is ${page.bytes} bytes`);
      // One inline module script and inline styles: the CSP allows nothing to be fetched.
      assert.match(page.text, /<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'">/);
      assert.equal(page.text.match(/<script\b/g)?.length, 1, name);
      assert.match(page.text, /<script type="module"[^>]*>/);
      assert.doesNotMatch(page.text, /<link\b|\ssrc="|import\("/, name);
      assert.match(page.text, /<main id="app" aria-live="polite"><\/main>/);
      assert.ok(page.text.indexOf("Content-Security-Policy") < page.text.indexOf("<script"), name);
      // Other languages' zod messages are not shipped.
      assert.doesNotMatch(page.text, /无效输入|Entrada inválida|Ungültige Eingabe/, name);
      // React code runs on Preact; React itself is not bundled.
      assert.doesNotMatch(page.text, /__SECRET_INTERNALS|react\.production|ReactCurrentOwner/, name);
    }
  } finally {
    await rm(output, { recursive: true, force: true });
  }
}, 180_000);
