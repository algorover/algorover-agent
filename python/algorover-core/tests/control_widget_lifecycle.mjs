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
assert.ok(match, "control-center HTML must contain one executable script");
const settle = () => new Promise(resolve => setImmediate(resolve));

function mount({ popupAllowed }) {
  const listeners = new Map();
  const posted = [];
  const buttons = ["open", "refresh", "persistent", "runtime", "strategies"].map(action => ({
    dataset: { action }, disabled: false, textContent: "", handlers: new Map(),
    addEventListener(type, callback) { this.handlers.set(type, callback); },
  }));
  const elements = new Map([
    ["title", { textContent: "" }],
    ["notice", { hidden: true, className: "", textContent: "", children: [], append(...items) { this.children.push(...items); } }],
    ["dashboard-state", { textContent: "" }],
    ["dashboard-dot", { className: "" }],
    ["dashboard-detail", { textContent: "" }],
  ]);
  const popup = popupAllowed ? {
    closed: false,
    opener: {},
    location: { value: "", replace(url) { this.value = url; } },
    close() { this.closed = true; },
  } : null;
  const parent = { postMessage(message) { posted.push(message); } };
  const window = {
    parent,
    open() { return popup; },
    addEventListener(type, callback) {
      const callbacks = listeners.get(type) || [];
      callbacks.push(callback);
      listeners.set(type, callbacks);
    },
  };
  const document = {
    getElementById(id) { return elements.get(id); },
    querySelector(selector) {
      assert.equal(selector, '[data-action="persistent"]');
      return buttons.find(button => button.dataset.action === "persistent");
    },
    querySelectorAll(selector) { assert.equal(selector, "button"); return buttons; },
    createElement(tag) { return { tag, className: "", href: "", target: "", rel: "", textContent: "" }; },
  };
  const context = vm.createContext({ document, window });
  vm.runInContext(match[1], context, { filename: "control-center.html" });
  const message = data => {
    for (const callback of listeners.get("message") || []) callback({ source: parent, data });
  };
  return { buttons, elements, message, popup, posted };
}

async function initialize(mounted) {
  assert.equal(mounted.posted[0].method, "ui/initialize");
  mounted.message({ jsonrpc: "2.0", id: mounted.posted[0].id, result: {} });
  await settle();
}

{
  const mounted = mount({ popupAllowed: true });
  await initialize(mounted);
  const open = mounted.buttons.find(button => button.dataset.action === "open");
  const click = open.handlers.get("click")();
  assert.equal(mounted.popup.location.value, "", "the user gesture reserves a window before the tool returns");
  const toolCall = mounted.posted.find(message => message.method === "tools/call");
  assert.equal(toolCall.params.name, "open_dashboard");
  mounted.message({ jsonrpc: "2.0", id: toolCall.id, result: { structuredContent: { url: "http://127.0.0.1:9797" } } });
  await click;
  assert.equal(mounted.popup.opener, null);
  assert.equal(mounted.popup.location.value, "http://127.0.0.1:9797");
  assert.equal(mounted.posted.filter(message => message.method === "ui/open-link").length, 0);
  assert.equal(mounted.elements.get("notice").textContent, "Dashboard 已打开。");
}

{
  const mounted = mount({ popupAllowed: false });
  await initialize(mounted);
  const open = mounted.buttons.find(button => button.dataset.action === "open");
  const click = open.handlers.get("click")();
  const toolCall = mounted.posted.find(message => message.method === "tools/call");
  mounted.message({ jsonrpc: "2.0", id: toolCall.id, result: { structuredContent: { url: "http://127.0.0.1:9696" } } });
  await settle();
  const openLink = mounted.posted.find(message => message.method === "ui/open-link");
  assert.equal(openLink.params.url, "http://127.0.0.1:9696");
  mounted.message({ jsonrpc: "2.0", id: openLink.id, error: { code: -32601, message: "unsupported" } });
  await click;
  assert.equal(mounted.elements.get("notice").textContent, "Dashboard 已就绪；当前宿主未自动打开链接。");
  assert.equal(mounted.elements.get("notice").children.at(-1).href, "http://127.0.0.1:9696");
}

console.log(`control lifecycle ok: ${product}`);
