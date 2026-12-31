// herdr-pkg's dialog: what's installed (mods and layouts in their own sections), herdr.dev's
// packages, and the install review. All the work is done by pkg.py (the same commands as on the
// command line, with --json); this file only shows the results and runs the buttons.

import { View, div } from "gpui-kit";
import { h_flex, v_flex, InputState, Input } from "gpui-base";
import { exec, appHome, checking, readTextFile, props, openOverlay, closeOverlay, notify, theme, window, run } from "herdr";

const short = (sha) => (sha ? sha.slice(0, 7) : "?");
const opener = () => (window()?.platform === "macos" ? "open" : window()?.platform === "windows" ? "explorer" : "xdg-open");
// Windows has no python3: the py launcher (python.org's installer), else python (the Store's).
// exec's default is 30 s; rebuilding herdr.dev's index (500+ repos, once a day) can take that long.
const TIMEOUT = 10 * 60 * 1000;
const CHECK_CACHE_SECONDS = 10 * 60;
const pythons = () => (window()?.platform === "windows" ? [["py", "-3"], ["python"]] : [["python3"]]);

const KINDS = {
  mod: { title: "Mods", what: "Pieces of your window: panels, dialogs, tabs and status-bar blocks. A mod shows up in whatever layout places it, or opens from a key." },
  layout: { title: "Layouts", what: "Whole-window arrangements of blocks. You use one at a time; switch with ctrl-shift-l." },
};

// status -> [label, theme color key, what it means]
const STATUS = {
  checking: ["Checking…", "working", "Looking for a newer version…"],
  updating: ["Updating…", "working", "Applying the update…"],
  current: ["up to date", "done", "Same files as the newest upstream commit."],
  update: ["update", "blocked", "Upstream has a newer version."],
  pinned: ["pinned", "muted", "Pinned to a tag or commit; updates skip it (pkg.py unpin NAME to follow upstream)."],
  conflict: ["conflict", "ansi1", "The last update conflicted with your changes; nothing was written."],
  error: ["check failed", "blocked", "Could not check upstream."],
  modified: ["modified", "working", "Changed here compared with upstream; an update merges your changes in."],
  tracked: ["tracked", "muted", "Checking for updates…"],
  clone: ["clone", "dim", "A copy of one of Herdr's own; only you maintain it."],
  personal: ["personal", "dim", "Your own copy of another layout or mod; never updated."],
  untracked: ["untracked", "dim", "Installed before herdr-pkg and not matched to a repo yet: Adopt looks for it."],
  missing: ["missing", "blocked", "Recorded but no longer installed."],
};

async function pkg(args) {
  let r, err;
  for (const [cmd, ...pre] of pythons()) {
    try {
      r = await exec(cmd, [...pre, `${appHome()}/mods/pkg/pkg.py`, "--json", ...args], { timeout: TIMEOUT });
      break;
    } catch (e) {
      // A timed-out update may have already installed some of its targets.
      if (/time(d)?\s*out/i.test(String(e))) throw e;
      err = e;
    }
  }
  if (!r) throw err;
  if (r.code !== 0) {
    let result;
    try { result = JSON.parse(r.stdout); } catch { /* Python traceback */ }
    throw new Error(result?.reason || result?.items?.find(i => i.reason)?.reason || (r.stderr || r.stdout).trim().split("\n").pop());
  }
  return JSON.parse(r.stdout);
}

const keyOf = (i) => `${i.kind}:${i.name}`;
const successful = (i) => ["updated", "current", "pinned"].includes(i.status);

// Herdr shares this module across copies, including a newly opened dialog.
let running = null;
let activeCheck = null;
const listeners = new Set();

async function readProgress(job) {
  try {
    const data = JSON.parse(await readTextFile(`${appHome()}/data/pkg/${job.kind}-progress.json`));
    if (data?.id === job.id && Array.isArray(data.items)) return data;
  } catch { /* The command result remains authoritative if progress is unavailable. */ }
}

function watchProgress(cx, job, onChange) {
  const poll = async cx => {
    if (window()?.visible === false) return;
    const data = await readProgress(job);
    if (data && data.current && (job === running || job === activeCheck)) onChange(data, cx);
  };
  cx.spawn(poll);
  return cx.timer.every(400, cx => cx.spawn(poll));
}

function summarize(items, error) {
  const count = items.filter(i => i.status === "updated").length;
  const bad = items.filter(i => !successful(i));
  const conflicts = bad.filter(i => i.status === "conflict").length;
  const failed = bad.length - conflicts;
  const parts = [`${count} updated`];
  if (conflicts) parts.push(`${conflicts} conflict${conflicts === 1 ? "" : "s"}`);
  if (failed) parts.push(`${failed} failed`);
  if (error) parts.push("update interrupted");
  const title = error || bad.length ? parts.join(" · ") :
    count ? `Updated ${count} package${count === 1 ? "" : "s"}` : "Nothing to update";
  const body = [error, ...bad.map(i => `${i.name}: ${i.reason || i.status}`)].filter(Boolean).join("\n");
  return { title, body, level: error ? "error" : bad.length ? "warning" : "success" };
}

function createJob(kind) {
  const job = { kind, id: `${Date.now()}-${Math.random()}` };
  job.done = new Promise(resolve => { job.finish = resolve; });
  return job;
}

// Herdr keeps an exec process alive when a dialog closes, but drops its callback.
// An unfocused, zero-size window owns the callback for the lifetime of the command.
function openWorker(job) {
  try {
    openOverlay({ mod: "pkg", kind: "window", frame: "none", at: { x: 0, y: 0 }, props: { worker: job.id } });
  } catch (e) {
    finishJob(job, [], String(e?.message ?? e));
  }
}

function startUpdate(cx, targets, items, outdated) {
  const job = { ...createJob("update"), targets, items, outdated };
  running = job;
  for (const listen of listeners) listen(job);
  listeners.clear();
  cx.notify();
  openWorker(job);
}

function startCheck() {
  if (activeCheck) return activeCheck;
  const job = createJob("check");
  activeCheck = job;
  openWorker(job);
  return job;
}

function finishJob(job, results, error) {
  if (job === activeCheck) {
    activeCheck = null;
    job.finish({ results, error });
  } else if (job === running) {
    const summary = summarize(results, error);
    running = null;
    job.finish({ results, summary });
    notify(summary);
  }
}

function runWorker(cx, job, overlay) {
  cx.spawn(async () => {
    let results, error;
    try {
      const args = job.kind === "check" ? ["outdated"] : ["update", ...job.targets.flatMap(key => ["--target", key])];
      results = (await pkg([args[0], "--progress", job.id, ...args.slice(1)])).items;
      if (!Array.isArray(results)) throw new Error("Missing package results");
    } catch (e) {
      error = String(e?.message || e);
      results = (await readProgress(job))?.items ?? [];
    }
    try {
      finishJob(job, results, error);
    } finally {
      closeOverlay(overlay);
    }
  }, { owner: null });
}

export default class Pkg extends View {
  init(_props, cx) {
    this.worker = props()?.worker;
    if (this.worker) {
      this.job = [running, activeCheck].find(job => job?.id === this.worker);
      if (this.job) runWorker(cx, this.job, props().overlay);
      else closeOverlay(props().overlay);
      return;
    }
    // In a layout with props {bar: true}: a status-bar block, "↑ N" when updates wait (checked
    // once a day; the cache is shared with the dialog and dropped when packages change).
    this.bar = Boolean(props()?.bar);
    if (this.bar) {
      this.waiting = [];
      if (checking()) return;
      this.listenForUpdates(cx);
      const check = (cx) => cx.spawn(async (cx) => {
        if (running || activeCheck) return;
        const generation = this.generation;
        try {
          const o = await pkg(["outdated", "--cached", String(24 * 3600)]);
          if (generation !== this.generation) return;
          this.waiting = o.items.filter((i) => i.status === "update" || i.status === "conflict");
        } catch { /* offline or no python: show nothing */ }
        cx.notify();
      });
      cx.timer.every(10 * 60 * 1000, check); // reads the cache; the network only once it's a day old
      check(cx);
      return;
    }
    this.tab = props()?.tab ?? "installed"; // installed | browse | review
    this.items = [];
    this.outdated = {};
    this.packages = null;
    this.review = null;
    this.busy = null;
    this.message = null;
    this.query = "";
    this.handle = cx.focus_handle();
    this.search = InputState.new({ placeholder: "Search mods and layouts" });
    this.search.on("change", (_e, cx) => { this.query = this.search.value(); cx.notify(); });
    this.handle.focus();
    if (checking()) return;
    this.listenForUpdates(cx);
    if (!running) cx.spawn(cx => this.refresh(cx, true));
  }

  async work(cx, label, fn) {
    this.busy = label;
    this.message = null;
    cx.notify();
    try {
      await fn();
    } catch (e) {
      this.message = String(e?.message ?? e);
    }
    this.busy = null;
    cx.notify();
  }

  async refresh(cx, useCache = false) {
    if (running) return;
    const generation = ++this.generation;
    const pending = activeCheck;
    let list;
    await this.work(cx, "Reading what's installed…", async () => {
      list = await pkg(useCache ? ["list", "--cached", String(CHECK_CACHE_SECONDS)] : ["list"]);
    });
    if (this.closed || generation !== this.generation || !list) return;
    this.items = list.items;
    const show = items => { this.outdated = Object.fromEntries(items.map(i => [keyOf(i), i])); };
    if (list.outdated && !pending && !activeCheck) {
      show(list.outdated.items);
      cx.notify();
      return;
    }
    const job = pending ?? startCheck();
    this.checking = true;
    this.checkProgress = null;
    const timer = watchProgress(cx, job, (data, cx) => {
      if (this.closed || generation !== this.generation || data.items.length <= (this.checkProgress?.items.length ?? -1)) return;
      this.checkProgress = data;
      show(data.items);
      cx.notify();
    });
    cx.notify();
    const { results, error } = await job.done;
    if (this.closed) return;
    timer.cancel();
    if (generation !== this.generation) return;
    this.checking = false;
    this.checkProgress = null;
    show(results);
    if (error) this.message = `Couldn't check for updates: ${error}`;
    cx.notify();
  }

  status(item) {
    const o = this.outdated[keyOf(item)];
    if (o?.status === "update" || o?.status === "conflict" || o?.status === "pinned") return o.status;
    if (o?.status === "error") return "error";
    if (item.status === "modified") return "modified";
    if (item.status === "tracked") return o ? "current" : "tracked";
    return item.status;
  }

  // ---- actions

  rescan(cx) {
    if (this.busy || running) return;
    cx.spawn(async (cx) => this.work(cx, "Comparing installed files with recorded commits…", async () => {
      const result = await pkg(["rescan"]);
      this.items = (await pkg(["list"])).items;
      const count = result.items.filter((i) => i.modified?.length).length;
      this.message = `Checked ${result.items.length} packages · ${count} modified`;
    }));
  }

  diff(cx, item) {
    if (this.busy || running) return;
    cx.spawn(async (cx) => this.work(cx, "Loading changes…", async () => {
      const result = await pkg(["diff", item.name, "--kind", item.kind]);
      if (!result.files.length) { this.message = "No changes. Use Rescan to refresh old records."; return; }
      this.preview = { ...result, item, page: 0, lines: result.diff.split("\n") };
      this.tab = "diff";
    }));
  }

  restore(cx) {
    if (this.busy || running) return;
    const p = this.preview;
    if (!p.confirm) { p.confirm = true; cx.notify(); return; }
    p.confirm = false;
    cx.spawn(async (cx) => this.work(cx, "Restoring recorded version…", async () => {
      await pkg(["restore", p.item.name, "--kind", p.item.kind, "--yes", "--expect", p.token]);
      this.items = (await pkg(["list"])).items;
      this.tab = "installed";
      this.message = `Restored ${p.item.name} to ${short(p.commit)}. Backup in data/pkg/backup/.`;
      if (this.outdated[`${p.item.kind}:${p.item.name}`]?.status === "conflict") await this.refresh(cx);
    }));
  }

  diffView(t) {
    const p = this.preview;
    const start = p.page * 150;
    const page = (n, cx) => { p.page = n; cx.notify(); };
    return [
      h_flex().items_center().gap(8)
        .child(this.button(t, "back", "Back", (cx) => { this.tab = "installed"; cx.notify(); }))
        .child(div().flex_1().truncate().child(`${p.item.kind} · ${p.item.name} @ ${short(p.commit)} · ${p.files.length} files`))
        .when(start > 0, el => el.child(this.button(t, "prev", "Previous", cx => page(p.page - 1, cx))))
        .when(start + 150 < p.lines.length, el => el.child(this.button(t, "next", "Next", cx => page(p.page + 1, cx))))
        .when(p.files.length > 0, el => el.child(this.actionButton(t, "restore", p.confirm ? "Confirm restore" : "Restore", cx => this.restore(cx)))),
      div().text_size(12).text_color(p.confirm ? t.blocked : t.muted).child(p.confirm ?
        "Replace all listed changes and delete listed additions? A backup will be kept." :
        "Recorded commit → local files. Restore affects all pages. Ignored files stay in place."),
      v_flex().id(`patch-${p.page}`).flex_1().min_h(0).overflow_y_scrollbar().font_family("Menlo").text_size(12)
        .children(p.lines.slice(start, start + 150).map(line => div().flex_none()
          .text_color(line.startsWith("+") ? t.done : line.startsWith("-") ? t.ansi1 : line.startsWith("@@") ? t.accent : t.foreground)
          .child(line || " "))),
    ];
  }

  update(cx, items) {
    if (running || this.busy || this.checking || !items.length) return;
    startUpdate(cx, items.map(keyOf), this.items, this.outdated);
  }

  close() {
    this.closed = true;
    listeners.delete(this.onStart);
    // Switching layouts can tear down even a window. Never leave a stale lock in the UI.
    if (this.job) finishJob(this.job, [], "Lost contact with the package manager. Refresh to see installed versions.");
  }

  listenForUpdates(cx) {
    this.generation = 0;
    cx.spawn(async cx => {
      for (;;) {
        const job = running ?? await new Promise(resolve => {
          this.onStart = resolve;
          listeners.add(resolve);
        });
        this.generation++;
        this.checking = false;
        this.checkProgress = null;
        this.items = job.items;
        this.outdated = { ...job.outdated };
        this.message = null;
        this.index = 0;
        let timer;
        if (!this.bar) {
          timer = watchProgress(cx, job, (data, cx) => {
            const index = job.targets.indexOf(data.current);
            if (!this.closed && index > this.index) {
              this.applyResults(data.items.slice(this.index));
              this.index = index;
              cx.notify();
            }
          });
        }
        cx.notify();
        const { results, summary } = await job.done;
        if (this.closed) return;
        timer?.cancel();
        this.index = 0;
        this.applyResults(results);
        this.message = [summary.title, summary.body].filter(Boolean).join(" · ");
        cx.notify();
      }
    });
  }

  applyResults(results) {
    const byKey = new Map(results.map(i => [keyOf(i), i]));
    this.items = this.items.map(item => {
      const key = keyOf(item);
      const result = byKey.get(key);
      if (!result) return item;
      if (result.status === "conflict") {
        this.outdated[key] = { ...result, installed: result.from };
      } else if (successful(result)) {
        const commit = result.to ?? result.from;
        this.outdated[key] = { installed: commit, status: result.status === "pinned" ? "pinned" : "current" };
        if (result.modified) return { ...item, commit, modified: result.modified, edited: [],
          status: result.modified.length ? "modified" : "tracked" };
        return { ...item, commit };
      } else {
        this.outdated[key] = { ...this.outdated[key], failure: result.reason || result.status };
      }
      return item;
    });
    if (this.bar) this.waiting = Object.values(this.outdated).filter(i => ["update", "conflict"].includes(i.status));
  }

  adopt(cx, names) {
    if (this.busy || running) return;
    cx.spawn(async (cx) => this.work(cx, "Looking for where these came from…", async () => {
      const r = await pkg(["adopt", ...names]);
      this.message = [r.adopted.length ? `Adopted ${r.adopted.map((a) => `${a.name} (${a.source})`).join(", ")}.` : "",
        ...r.untracked.map((u) => `${u.name}: ${u.reason}`), ...r.skipped.map((u) => `${u.name}: ${u.reason}`)].filter(Boolean).join(" ");
      await this.refresh(cx);
    }));
  }

  remove(cx, item) {
    if (this.busy || running) return;
    if (this.confirmRemove !== `${item.kind}:${item.name}`) {
      this.confirmRemove = `${item.kind}:${item.name}`;
      cx.notify();
      return;
    }
    this.confirmRemove = null;
    cx.spawn(async (cx) => this.work(cx, `Removing ${item.name}…`, async () => {
      const r = await pkg(["remove", item.name, "--kind", item.kind]);
      this.message = r.ok ? `Removed ${item.kind} ${item.name} (a copy is kept in ${r.moved_to}).` : r.reason;
      await this.refresh(cx);
    }));
  }

  openRepo(source) {
    exec(opener(), [`https://github.com/${source}`]).catch(() => {});
  }

  browse(cx) {
    this.tab = "browse";
    if (!this.packages) {
      // Yesterday's list at once, then today's: rebuilding it is 500+ GitHub calls (about 40 s).
      cx.spawn(async (cx) => {
        let stale = false;
        await this.work(cx, "Loading herdr.dev's mods and layouts…", async () => {
          ({ packages: this.packages, stale } = await pkg(["browse", "--stale"]));
        });
        if (!stale) return;
        this.refreshing = true;
        cx.notify();
        try {
          this.packages = (await pkg(["browse"])).packages;
        } catch (_e) {} // ponytail: keep the old list; the next Browse tries again
        this.refreshing = false;
        cx.notify();
      });
    }
    cx.notify();
  }

  startReview(cx, p, as) {
    const source = p.repo + (p.subdir ? `/${p.subdir}` : "");
    this.tab = "review";
    this.review = null;
    cx.spawn(async (cx) => this.work(cx, `Reading ${source}…`, async () => {
      this.review = { source, as, ...(await pkg(["install", source, ...(as ? ["--as", as] : [])])) };
    }));
  }

  install(cx) {
    if (this.busy || running) return;
    const { source, as } = this.review;
    cx.spawn(async (cx) => this.work(cx, `Installing ${source}…`, async () => {
      const r = await pkg(["install", source, "--yes", ...(as ? ["--as", as] : [])]);
      if (!r.ok) {
        this.message = r.reason;
        return;
      }
      const names = r.items.map((i) => `${i.kind} ${i.name}`).join(", ");
      notify({ title: "Installed", body: names, level: "success" });
      this.message = `Installed ${names}.` + (r.items.some((i) => i.kind === "layout") ? " Switch to a new layout with ctrl-shift-l." : "");
      this.packages = null;
      this.tab = "installed";
      await this.refresh(cx);
    }));
  }

  // ---- view pieces

  actionButton(t, id, label, onClick, { strong = false, waitForCheck = false } = {}) {
    const disabled = () => Boolean(running || this.busy || (waitForCheck && this.checking));
    return this.button(t, id, label, cx => { if (!disabled()) onClick(cx); }, strong, disabled());
  }

  button(t, id, label, onClick, strong, disabled = false) {
    return div().id(id).px(9).h(24).flex().items_center().rounded(6).flex_none().text_size(12)
      .border_1().border_color(strong && !disabled ? t.accent : t.border)
      .when(disabled, el => el.bg(t.surface).text_color(t.muted))
      .when(!disabled && strong, el => el.bg(t.accent).text_color(t.accent_foreground))
      .when(!disabled && !strong, el => el.text_color(t.foreground).hover(s => s.bg(t.hover)))
      .when(!disabled, el => el.on_click((_e, cx) => { cx.stop_propagation(); onClick(cx); }))
      .child(label);
  }

  tabButton(t, id, label, on, onClick) {
    return div().id(id).px(10).h(28).flex().items_center().rounded(7).text_size(13)
      .when(on, (el) => el.bg(t.selected).text_color(t.foreground))
      .when(!on, (el) => el.text_color(t.muted).hover((s) => s.bg(t.hover)))
      .on_click((_e, cx) => onClick(cx))
      .child(label);
  }

  row(t, item) {
    const key = keyOf(item);
    const st = running?.targets[this.index ?? 0] === key ? "updating" :
      this.checkProgress?.current === key ? "checking" : this.status(item);
    const [label, color, meaning] = STATUS[st] ?? [st, "dim", ""];
    const source = item.source ? `${item.source} @ ${short(this.outdated[key]?.installed ?? item.commit)}` :
      item.cloned_from ? `clone of ${item.cloned_from.name} (${item.cloned_from.version})` : "";
    const o = this.outdated[key];
    const note = st === "updating" || st === "checking" ? meaning : o?.failure || (st === "error" ? o.reason : st === "update" ? `→ ${short(o.latest)} ${o.date}: ${o.subject}` :
      st === "conflict" ? `conflict in ${o.conflicts.join(", ")}: merge by hand from ${o.conflicts_dir}, then Retry` :
      item.edited?.length ? `edited here since: ${item.edited.join(", ")}` :
      st === "modified" ? `differs from upstream in ${item.modified.join(", ")}` : meaning);
    const actions = [];
    if (st === "update" || st === "conflict") actions.push(this.actionButton(t, `up-${key}`,
      st === "update" ? "Update" : "Retry", cx => this.update(cx, [item]), { strong: true, waitForCheck: true }));
    if (st === "untracked") actions.push(this.actionButton(t, `ad-${key}`, "Adopt", (cx) => this.adopt(cx, [item.name])));
    if (item.modified?.length || item.edited?.length) actions.push(this.actionButton(t, `diff-${key}`, "Diff", (cx) => this.diff(cx, item)));
    if (item.source) actions.push(this.button(t, `gh-${key}`, "Repo", () => this.openRepo(item.source)));
    if (item.source) actions.push(this.actionButton(t, `rm-${key}`, this.confirmRemove === key ? "Remove?" : "Remove", (cx) => this.remove(cx, item)));
    return h_flex().id(`row-${key}`).px(10).py(6).gap(10).items_center().rounded(7).flex_none().hover((s) => s.bg(t.hover))
      .child(div().w(8).h(8).rounded(4).flex_none().bg(t[color] ?? t.dim))
      .child(v_flex().flex_1().min_w(0)
        .child(h_flex().gap(8).items_center()
          .child(div().text_size(13).text_color(t.foreground).child(item.name))
          .child(div().text_size(11).text_color(t[color] ?? t.dim).child(label))
          .child(div().flex_1().min_w(0).truncate().text_size(11.5).text_color(t.dim).child(source)))
        .child(div().truncate().text_size(11.5).text_color(t.muted).child(note)))
      .child(h_flex().gap(6).flex_none().children(actions));
  }

  section(t, kind, items) {
    const k = KINDS[kind];
    return v_flex().gap(4).flex_none()
      .child(h_flex().gap(8).items_baseline()
        .child(div().text_size(14).font_semibold().text_color(t.foreground).child(k.title))
        .child(div().text_size(12).text_color(t.dim).child(String(items.length))))
      .child(div().text_size(12).text_color(t.muted).pb(2).child(k.what))
      .children(items.length ? items.map((i) => this.row(t, i)) : [div().px(10).text_size(12).text_color(t.dim).child("None installed.")]);
  }

  progressLabel() {
    if (!running) {
      const p = this.checkProgress;
      return p ? `Checking ${p.items.length + 1}/${p.total} · ${p.current.replace(":", " ")}` : "Checking for updates…";
    }
    const index = this.index ?? 0;
    return `Updating ${index + 1}/${running.targets.length} · ${running.targets[index].replace(":", " ")}`;
  }

  installedView(t) {
    const errors = this.items.filter(i => this.status(i) === "error").length;
    const updates = this.items.filter((i) => this.status(i) === "update");
    const untracked = this.items.filter((i) => i.status === "untracked");
    const conflicts = this.items.filter(i => this.status(i) === "conflict").length;
    const status = [updates.length && `${updates.length} update${updates.length > 1 ? "s" : ""} available`,
      conflicts && `${conflicts} conflict${conflicts === 1 ? "" : "s"}`, errors && `${errors} checks failed`]
      .filter(Boolean).join(" · ") || "No pending updates";
    const batch = running?.targets.length > 1;
    return [
      h_flex().gap(8).items_center()
        .child(div().flex_1().min_w(0).truncate().text_size(12).text_color(running || this.checking ? t.working : t.dim)
          .child(running || this.checking ? this.progressLabel() : status))
        .when(untracked.length > 0, (el) => el.child(this.actionButton(t, "adopt-all", `Adopt ${untracked.length} untracked`, (cx) => this.adopt(cx, untracked.map((i) => i.name)))))
        .when(batch || updates.length > 1, el => el.child(this.actionButton(t, "update-all",
          batch ? "Updating…" : `Update all (${updates.length})`, cx => this.update(cx, updates), { strong: true, waitForCheck: true })))
        .child(this.actionButton(t, "rescan", "Rescan", (cx) => this.rescan(cx)))
        .child(this.actionButton(t, "refresh", "Refresh", cx => cx.spawn(cx => this.refresh(cx)), { waitForCheck: true })),
      v_flex().id("installed-list").flex_1().min_h(0).gap(16).overflow_y_scrollbar()
        .child(this.section(t, "mod", this.items.filter((i) => i.kind === "mod")))
        .child(this.section(t, "layout", this.items.filter((i) => i.kind === "layout"))),
    ];
  }

  browseView(t) {
    const q = this.query.toLowerCase();
    const list = (this.packages ?? []).filter((p) => !q || [p.repo, p.description, ...p.mods, ...p.layouts].join(" ").toLowerCase().includes(q));
    const card = (p, i) => {
      const id = `${p.repo}/${p.subdir}`;
      const installed = p.installed.length > 0;
      return h_flex().id(`pk-${i}`).px(10).py(6).gap(10).items_center().rounded(7).flex_none().hover((s) => s.bg(t.hover))
        .child(v_flex().flex_1().min_w(0)
          .child(h_flex().gap(8).items_center()
            .child(div().text_size(13).text_color(t.foreground).truncate().child(p.repo + (p.subdir ? ` / ${p.subdir}` : "")))
            .child(div().text_size(11).text_color(t.dim).child(`★ ${p.stars}`))
            .when(installed, (el) => el.child(div().text_size(11).text_color(t.done).child("installed"))))
          .child(div().truncate().text_size(11.5).text_color(t.muted).child(
            [p.mods.length ? `Mods: ${p.mods.join(", ")}` : "", p.layouts.length ? `Layouts: ${p.layouts.join(", ")}` : ""].filter(Boolean).join(" · ")))
          .when(Boolean(p.description), (el) => el.child(div().truncate().text_size(11.5).text_color(t.dim).child(p.description))))
        .child(this.button(t, `rv-${id}`, installed ? "Details" : "Review", (cx) => this.startReview(cx, p), !installed))
        .child(this.button(t, `gb-${id}`, "Repo", () => this.openRepo(p.repo)));
    };
    return [
      h_flex().h(32).px(10).items_center().rounded(8).border_1().border_color(t.border).bg(t.background)
        .child(Input.new(this.search).flex_1().h_full().text_size(12.8).text_color(t.foreground)),
      div().text_size(12).text_color(t.dim).child(this.packages ? `${this.refreshing ? "Checking herdr.dev for new packages… " : ""}${list.length} of ${this.packages.length} packages from herdr.dev (GitHub topics herdr-mod and herdr-layout). Not reviewed by Herdr: check what a package does before installing it.` : ""),
      v_flex().id("browse-list").flex_1().min_h(0).gap(2).overflow_y_scrollbar().children(list.slice(0, 150).map(card)),
    ];
  }

  reviewView(t) {
    const r = this.review;
    if (!r) return [div().text_color(t.dim).child("")];
    const rv = r.review;
    const line = (text, color) => div().text_size(12.5).text_color(color ?? t.muted).child(text);
    const block = (title, lines) => v_flex().gap(3).flex_none()
      .child(div().text_size(13).font_semibold().text_color(t.foreground).child(title)).children(lines);
    const blocks = [];
    if (rv) {
      blocks.push(block("What it adds", [
        ...rv.mods.map((m) => line(`Mod ${m.name}: ${m.files.length} files, copied to mods/${m.name}/`)),
        ...rv.layouts.map((l) => line(`Layout ${l.name}: added to your layouts; your current one stays until you switch`)),
        line(`From ${rv.source}${rv.subdir ? `/${rv.subdir}` : ""} @ ${short(rv.commit)}${rv.has_recipe ? "" : " · no RECIPE.md"}`, t.dim),
      ]));
      const risks = rv.mods.flatMap((m) => Object.entries(m.risks).map(([label, files]) => line(`• ${m.name} ${label}: ${files.join(", ")}`, t.blocked)));
      blocks.push(block("What the code does", risks.length ? risks : [line("No programs, network or file access found.", t.done)]));
      blocks.push(block("Keys", rv.keys.length ? rv.keys.map((k) => k.taken_by
        ? line(`${k.key} stays ${k.taken_by}; it wanted ${k.action}`, t.blocked)
        : line(`+ ${k.key} → ${k.action}`)) : [line("None.")]));
      if (rv.clashes.length) blocks.push(block("Can't install", rv.clashes.map((c) => line(c, t.blocked))));
    }
    if (!r.ok && !rv) blocks.push(block("Can't install", [line(r.reason, t.blocked)]));
    const can = r.ok && rv && !rv.clashes.length && !r.installed;
    // A clash on the package's one mod (and nothing else): offer it under another name (pkg.py install --as).
    const as = rv && rv.mods.length === 1 && rv.clashes.length && rv.clashes.every((c) => c.startsWith("mod ")) ? `${rv.mods[0].name}-2` : null;
    return [
      div().text_size(12).text_color(t.dim).child("The scan is a text match: it can over-report, and it can't prove a package is safe. Open the repo to read the code."),
      v_flex().id("review-body").flex_1().min_h(0).gap(14).overflow_y_scrollbar().children(blocks),
      h_flex().gap(8)
        .child(div().flex_1())
        .child(this.button(t, "rv-repo", "Repo", () => this.openRepo(r.source.split("/").slice(0, 2).join("/"))))
        .child(this.button(t, "rv-back", "Back", (cx) => { this.tab = "browse"; cx.notify(); }))
        .when(can, (el) => el.child(this.actionButton(t, "rv-install", "Install", (cx) => this.install(cx), { strong: true })))
        .when(!!as, (el) => el.child(this.button(t, "rv-as", `Review as ${as}`, (cx) => this.startReview(cx, { repo: r.source }, as), true))),
    ];
  }

  barView(t) {
    const n = this.waiting.length;
    const conflict = this.waiting.some((i) => i.status === "conflict");
    // Always shown (an empty block reads as "not installed"): dim "pkg" when all is current.
    return h_flex().id("pkg-bar").size_full().px(8).items_center().justify_center().bg(t.chrome).text_size(12)
      .cursor_pointer().hover((s) => s.bg(t.hover))
      .on_click(() => run("mod.open", { name: "pkg" }))
      .child(div().text_color(n ? (conflict ? t.ansi1 : t.blocked) : t.dim).child(n ? `↑ ${n}` : "pkg"));
  }

  render(_cx) {
    if (this.worker) return div().size(0);
    const t = theme();
    if (this.bar) return this.barView(t);
    const body = this.tab === "diff" ? this.diffView(t) : this.tab === "browse" ? this.browseView(t) : this.tab === "review" ? this.reviewView(t) : this.installedView(t);
    return v_flex().id("root").track_focus(this.handle).size_full().p(16).gap(12).bg(t.popover).text_color(t.foreground)
      .on_key_down((e, cx) => {
        if (e.key === "escape") {
          if (this.tab === "diff") this.tab = "installed";
          else if (this.tab === "review") this.tab = "browse";
          else if (props()?.overlay) closeOverlay(props().overlay);
          cx.stop_propagation();
          cx.notify();
        }
      })
      .child(h_flex().gap(6).items_center()
        .child(div().text_size(15).font_semibold().pr(8).child("Packages"))
        .child(this.tabButton(t, "tab-installed", "Installed", this.tab === "installed", (cx) => { this.tab = "installed"; cx.notify(); }))
        .child(this.tabButton(t, "tab-browse", "Browse", ["browse", "review"].includes(this.tab), (cx) => this.browse(cx)))
        .child(div().flex_1())
        .when(Boolean(props()?.overlay), (el) => el.child(this.button(t, "close", "Close", () => closeOverlay(props().overlay)))))
      .children(body)
      .when(Boolean(running || this.checking) && this.tab !== "installed", el => el.child(div().text_size(12).text_color(t.working).child(this.progressLabel())))
      .when(Boolean(this.busy), (el) => el.child(div().text_size(12).text_color(t.working).child(this.busy)))
      .when(Boolean(this.message) && !this.busy, (el) => el.child(div().truncate().text_size(12).text_color(t.foreground).child(this.message)));
  }
}
