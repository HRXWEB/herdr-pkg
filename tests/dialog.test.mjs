// Exercise the real dialog callbacks with a deferred Herdr exec and a manual timer.
import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import { test } from "node:test";
import { setImmediate as tick } from "node:timers/promises";

function div() {
  return new Proxy({ parts: [], click: undefined, key: undefined, background: undefined }, {
    get(target, method, self) {
      if (method in target) return target[method];
      if (method === "when") return (condition, apply) => condition ? apply(self) : self;
      return arg => {
        if (method === "child") target.parts.push(arg);
        if (method === "children") target.parts.push(...arg);
        if (method === "id") target.key = arg;
        if (method === "on_click") target.click = arg;
        if (method === "bg") target.background = arg;
        return self;
      };
    },
  });
}

const row = (kind, name, status = "update") => ({ kind, name, status, source: "o/repo", commit: "a" });
const updates = [row("mod", "stats"), row("layout", "stats")];
const other = { ...row("mod", "manual", "conflict"), conflicts: ["main.js"], conflicts_dir: "conflicts/manual" };
const success = item => ({ ...item, status: "updated", to: "b", modified: [] });
const reply = items => ({ code: 0, stdout: JSON.stringify({ items }) });

let testId = 0;
async function loadDialog(api) {
  // Use fresh module state for each test, shared by all its dialog and worker copies.
  const id = ++testId;
  const source = `export const { ${Object.keys(api).join(",")} } = globalThis.herdrTest;`;
  const url = `data:text/javascript,${encodeURIComponent(source)}#${id}`;
  const hooks = registerHooks({
    resolve(name, context, next) {
      if (["herdr", "gpui-kit", "gpui-base"].includes(name)) return { shortCircuit: true, url };
      return next(name, context);
    },
  });
  globalThis.herdrTest = api;
  try {
    return (await import("../mods/pkg/main.js?test=" + id)).default;
  } finally {
    hooks.deregister();
    delete globalThis.herdrTest;
  }
}

async function dialog({ deferCheck = false } = {}) {
  const requests = [], notifications = [], timers = new Set();
  let data, resolve, worker, workerProps, cached;
  const api = {
    View: class {}, div, h_flex: div, v_flex: div, InputState: { new: () => ({ on() {} }) }, Input: {},
    checking: () => false, props: () => workerProps ?? { overlay: "pkg" }, appHome: () => "/home", window: () => ({}),
    theme: () => ({ accent: "blue", surface: "gray" }), notify: n => notifications.push(n),
    readTextFile: async () => JSON.stringify(data), run() {},
    openOverlay(spec) {
      assert.equal(spec.kind, "window");
      assert.ok(!worker);
      workerProps = { ...spec.props, overlay: "worker" };
      worker = new Pkg();
      worker.init({}, { spawn(fn, options) { assert.equal(options.owner, null); fn(); } });
      workerProps = null;
    },
    closeOverlay(id) {
      assert.equal(id, "worker");
      worker.close();
      worker = null;
    },
    exec: async (_cmd, [_script, _format, command, ...args]) => {
      requests.push([command, ...args]);
      if (command === "list") {
        const items = [...updates, other].map(i => ({ ...i, status: "tracked" }));
        return { code: 0, stdout: JSON.stringify({ items, outdated: args.includes("--cached") ? cached : undefined }) };
      }
      if (command === "outdated") {
        const result = deferCheck ? await new Promise(done => { resolve = done; }) : reply([...updates, other]);
        if (!result.code) cached = JSON.parse(result.stdout);
        return result;
      }
      if (command === "update") return new Promise(done => { resolve = done; });
      throw new Error(command);
    },
  };
  const Pkg = await loadDialog(api);

  async function open() {
    const view = new Pkg(), local = new Set();
    const cx = {
      focus_handle: () => ({ focus() {} }), notify() {}, stop_propagation() {},
      spawn(fn, options) {
        if (options) assert.equal(options.owner, null);
        fn(cx);
      },
      timer: { every(_ms, fn) {
        const poll = () => fn(cx);
        timers.add(poll);
        local.add(poll);
        return { cancel: () => timers.delete(poll) };
      } },
    };
    view.init({}, cx);
    await tick();
    const render = () => {
      const nodes = {}, text = [];
      function visit(el) {
        if (typeof el === "string") return text.push(el);
        if (typeof el.key === "string") nodes[el.key] = el;
        el.parts.forEach(visit);
      }
      visit(view.render(cx));
      return { nodes, text };
    };
    return { view, render, press: node => node.click({}, cx), close() {
      view.close();
      for (const poll of local) timers.delete(poll);
    } };
  }
  return { open, requests, notifications, timers,
    async progress(value) { data = value; for (const poll of timers) poll(); await tick(); },
    async finish(result) { resolve(result); await tick(); assert.ok(!worker); },
  };
}

test("checking reports real progress, survives closing, and reuses the result until Refresh", async () => {
  const app = await dialog({ deferCheck: true });
  const first = await app.open();
  assert.deepEqual(app.requests[0], ["list", "--cached", "600"]);
  const id = app.requests[1][2];
  const check = { id, total: 3, current: "layout:stats", items: [] };
  await app.progress(check);
  assert.ok(first.render().text.includes("Checking 1/3 · layout stats"));
  assert.equal(first.render().nodes.refresh.click, undefined);
  assert.equal(typeof first.render().nodes.close.click, "function");
  first.close();
  await app.progress({ ...check, current: "mod:stats", items: [updates[1], other] });
  const second = await app.open();
  assert.ok(second.render().text.includes("Checking 3/3 · mod stats"));
  assert.equal(second.render().nodes["up-layout:stats"].click, undefined);
  second.close();
  await app.finish(reply([...updates, other]));
  const third = await app.open();
  assert.deepEqual(app.requests.map(r => r[0]), ["list", "outdated", "list", "list"]);
  assert.ok(third.render().text.includes("Update all (2)"));
  assert.ok(!third.render().text.some(t => t.startsWith("Checking")));
  third.press(third.render().nodes.refresh);
  await tick();
  assert.deepEqual(app.requests.slice(-2).map(r => r[0]), ["list", "outdated"]);
  const newId = app.requests.at(-1)[2];
  assert.notEqual(newId, id);
  await app.progress({ ...check, id: newId });
  assert.ok(third.render().text.includes("Checking 1/3 · layout stats"));
  await app.finish(reply(updates.map(item => ({ ...item, status: "current" }))));
  assert.equal(third.render().nodes["update-all"], undefined);
  assert.equal(app.notifications.length, 0);
  third.close();
});

test("double click, close, reopen, finish once without an extra check", async () => {
  const app = await dialog();
  const first = await app.open();
  const button = first.render().nodes["update-all"];
  first.press(button);
  first.press(button);
  const disabled = first.render().nodes;
  assert.equal(disabled["update-all"].background, "gray");
  for (const id of ["update-all", "refresh", "rescan", "up-mod:manual", "rm-mod:stats"]) {
    assert.equal(typeof disabled[id].click, "undefined");
  }
  assert.ok(first.render().text.includes("Updating 1/2 · mod stats"));
  await tick();
  assert.deepEqual(app.requests[2].slice(3), ["--target", "mod:stats", "--target", "layout:stats"]);
  await app.progress({ id: "stale", current: "layout:stats", items: [] });
  assert.ok(first.render().text.includes("Updating 1/2 · mod stats"));
  first.close();
  assert.equal(app.timers.size, 0);
  await app.progress({ id: app.requests[2][2], current: "layout:stats", items: [success(updates[0])] });
  const second = await app.open();
  assert.ok(second.render().text.includes("Updating 2/2 · layout stats"));
  assert.equal(second.render().nodes["update-all"].background, "gray");
  await app.finish(reply(updates.map(success)));
  assert.equal(second.render().nodes["update-all"], undefined);
  assert.equal(second.render().nodes["up-layout:stats"], undefined);
  assert.ok(second.render().text.includes("Updated 2 packages"));
  assert.ok(second.render().text.includes("Retry"));
  assert.equal(app.notifications.length, 1);
  assert.equal(app.timers.size, 0);
  assert.deepEqual(app.requests.map(r => r[0]), ["list", "outdated", "update"]);
  second.close();
});

test("partial failure keeps retry actions and one warning, then a single-row retry can finish while closed", async () => {
  const app = await dialog();
  const d = await app.open();
  d.press(d.render().nodes["update-all"]);
  await app.finish(reply([{ ...updates[0], status: "error", reason: "offline" },
    { ...updates[1], status: "conflict", conflicts: ["stats.json"], conflicts_dir: "merge" }]));
  assert.equal(app.notifications.length, 1);
  assert.equal(app.notifications[0].level, "warning");
  assert.ok(d.render().text.includes("offline"));
  const retry = d.render().nodes["up-layout:stats"];
  assert.deepEqual(retry.parts, ["Retry"]);
  d.press(retry);
  await tick();
  assert.deepEqual(app.requests[3].slice(3), ["--target", "layout:stats"]);
  d.close();
  await app.finish(reply([success(updates[1])]));
  assert.equal(app.notifications.length, 2);
  assert.equal(app.notifications[1].level, "success");
});

test("an interrupted command releases controls and preserves committed progress", async () => {
  const app = await dialog();
  const d = await app.open();
  d.press(d.render().nodes["update-all"]);
  await tick();
  await app.progress({ id: app.requests[2][2], items: [success(updates[0])] });
  await app.finish({ code: 1, stdout: "", stderr: "stopped" });
  const { nodes, text } = d.render();
  assert.equal(nodes["up-mod:stats"], undefined);
  assert.equal(typeof nodes["up-layout:stats"].click, "function");
  assert.equal(typeof nodes.refresh.click, "function");
  assert.ok(text.some(t => t.includes("stopped")));
  assert.equal(app.notifications[0].level, "error");
  d.close();
});
