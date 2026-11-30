import assert from "node:assert/strict";
import process from "node:process";
import vm from "node:vm";

const product = process.argv[2];
const html = await new Promise((resolve, reject) => {
  let value = "";
  process.stdin.setEncoding("utf8");
  process.stdin.on("data", chunk => { value += chunk; });
  process.stdin.on("end", () => resolve(value));
  process.stdin.on("error", reject);
});
const match = html.match(/<script>([\s\S]*?)<\/script>/);
assert.ok(match, "card HTML must contain one executable script");

const cards = [1, 2, 3].map(index => ({
  role: `role-${index}`,
  display_name: `Strategy ${index}`,
  summary: `Summary ${index}`,
}));
const settle = () => new Promise(resolve => setImmediate(resolve));

function mount(options = {}) {
  const listeners = new Map();
  const posted = [];
  const root = { innerHTML: "" };
  const parent = { postMessage(message) { posted.push(message); } };
  const window = {
    parent,
    addEventListener(type, callback) {
      const callbacks = listeners.get(type) || [];
      callbacks.push(callback);
      listeners.set(type, callbacks);
    },
  };
  if (Object.hasOwn(options, "initialOutput")) {
    window.openai = { toolOutput: options.initialOutput };
  }
  const context = vm.createContext({
    document: { getElementById(id) { assert.equal(id, "root"); return root; } },
    window,
  });
  vm.runInContext(match[1], context, { filename: "strategy-cards.html" });
  const dispatch = (type, event) => {
    for (const callback of listeners.get(type) || []) callback(event);
  };
  const message = data => dispatch("message", { source: parent, data });
  return { root, window, posted, message, dispatch };
}

function toolResult(mounted, params) {
  mounted.message({ jsonrpc: "2.0", method: "ui/notifications/tool-result", params });
}

{
  const mounted = mount();
  assert.match(mounted.root.innerHTML, /loading strategy recommendations/);
  assert.doesNotMatch(mounted.root.innerHTML, /returned no strategy cards/);
  assert.equal(mounted.posted[0].method, "ui/initialize");
  assert.equal(mounted.posted[0].params.appInfo.version, "2.0.0");
  mounted.message({ jsonrpc: "2.0", id: mounted.posted[0].id, result: {} });
  await settle();
  toolResult(mounted, { structuredContent: { recommendations: cards } });
  assert.match(mounted.root.innerHTML, /Strategy 1/);
  assert.match(mounted.root.innerHTML, /Strategy 3/);
}

{
  const mounted = mount();
  toolResult(mounted, { structuredContent: { recommendations: cards } });
  mounted.message({ jsonrpc: "2.0", id: mounted.posted[0].id, error: { code: -1 } });
  await settle();
  assert.match(mounted.root.innerHTML, /Strategy 3/);
  assert.doesNotMatch(mounted.root.innerHTML, /could not load/);
}

{
  const mounted = mount();
  mounted.dispatch("openai:set_globals", { detail: { globals: { toolOutput: { cards } } } });
  assert.match(mounted.root.innerHTML, /Strategy 2/);
}

{
  const mounted = mount({ initialOutput: { strategies: cards } });
  assert.match(mounted.root.innerHTML, /Strategy 1/);
}

{
  const mounted = mount();
  mounted.window.openai = { toolOutput: { recommendations: cards } };
  mounted.message({ jsonrpc: "2.0", id: mounted.posted[0].id, result: {} });
  await settle();
  assert.match(mounted.root.innerHTML, /Strategy 3/);
}

{
  const mounted = mount();
  toolResult(mounted, { structuredContent: { recommendations: [] } });
  assert.match(mounted.root.innerHTML, new RegExp(`${product} returned no strategy cards`));
}

for (const malformed of [null, "invalid", {}, { recommendations: "invalid" }]) {
  const mounted = mount();
  toolResult(mounted, { structuredContent: malformed });
  assert.match(mounted.root.innerHTML, new RegExp(`${product} could not load strategy cards`));
  assert.doesNotMatch(mounted.root.innerHTML, /returned no strategy cards/);
}

{
  const mounted = mount();
  toolResult(mounted, { isError: true });
  assert.match(mounted.root.innerHTML, /could not load strategy cards/);
  toolResult(mounted, { structuredContent: { recommendations: cards } });
  assert.match(mounted.root.innerHTML, /Strategy 1/);
}

{
  const mounted = mount();
  mounted.message({ jsonrpc: "2.0", id: mounted.posted[0].id, error: { code: -1 } });
  await settle();
  assert.match(mounted.root.innerHTML, /could not load strategy cards/);
  toolResult(mounted, { structuredContent: { recommendations: cards } });
  assert.match(mounted.root.innerHTML, /Strategy 3/);
}

{
  const mounted = mount();
  const unsafe = [
    { role: "<role>", display_name: "<script>bad()</script>", summary: "A & B" },
    ...cards,
  ];
  toolResult(mounted, { structuredContent: { recommendations: unsafe } });
  assert.equal((mounted.root.innerHTML.match(/<article>/g) || []).length, 3);
  assert.match(mounted.root.innerHTML, /&lt;script&gt;bad\(\)&lt;\/script&gt;/);
  assert.match(mounted.root.innerHTML, /A &amp; B/);
  assert.doesNotMatch(mounted.root.innerHTML, /Strategy 3/);
  mounted.dispatch("openai:set_globals", { detail: { globals: { toolOutput: {} } } });
  assert.match(mounted.root.innerHTML, /&lt;script&gt;bad/);
}

console.log(`card lifecycle ok: ${product}`);
