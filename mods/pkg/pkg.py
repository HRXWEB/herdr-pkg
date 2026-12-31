#!/usr/bin/env python3
"""herdr-pkg: a package manager for Herdr app mods and layouts.

  pkg.py diff NAME [--kind mod|layout]     inspect changes at the recorded commit
  pkg.py restore NAME --yes               back up and undo local changes
  pkg.py rescan [NAME...]                 refresh recorded local hashes without updating
  pkg.py list                 what's installed: mods and layouts, where each came from, status
  pkg.py adopt [NAME...]      start tracking mods/layouts installed before herdr-pkg
        [--import FILE]       ...using a sources.json ({mods|layouts: {name: {repo, path, commit}}})
        [--from OWNER/REPO]   ...from this repo (with one NAME)
  pkg.py outdated             which tracked mods/layouts have upstream updates
  pkg.py update [NAME...]     update them; your local edits are merged in (three-way)
  pkg.py install OWNER/REPO[/SUBDIR] [--ref REF] [--yes]
                              review what a mod/layout package does; with --yes, install it
        [--as NAME]           ...its one mod under another name (when yours has its name)
  pkg.py remove NAME [--kind mod|layout] [--force]
  pkg.py browse [QUERY]       herdr.dev's mods and layouts, one row per package

Add --json for machine-readable output (the dialog uses it). Standard library only (Python
3.8+); talks to GitHub through `gh api` when it's logged in, else the REST API (GITHUB_TOKEN
helps past 60 requests an hour). State: <herdr-app home>/data/pkg/packages.json.
"""
import argparse
import base64
import contextlib
import difflib
import filecmp
import fnmatch
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

HERDR_APP = os.environ.get("HERDR_APP_HOME") or os.path.expanduser("~/.config/herdr-app")
# Files Herdr or an installer writes into a mod folder; never part of what's compared.
GENERATED = {"jsconfig.json", "runtime.json"}
SKIP_DIRS = {"__pycache__", "node_modules", ".git"}
HISTORY = 40          # commits walked back per path when looking for the one installed
DAY = 24 * 3600


def ignored(rel):
    parts = rel.split("/")
    return parts[-1] in GENERATED or parts[-1].endswith(".d.ts") or any(p in SKIP_DIRS for p in parts[:-1])


def blob_sha(data):
    """The git blob hash of some bytes (what `git hash-object` prints)."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


# ---------------------------------------------------------------- the herdr-app home

class Home:
    def __init__(self, root=HERDR_APP):
        self.root = root
        self.data = os.path.join(root, "data", "pkg")
        self.registry = Path(self.data, "packages.json")
        try:
            with open(os.path.join(root, "installed.json"), encoding="utf-8") as f:
                self.shipped = set(json.load(f))
        except (OSError, ValueError):
            self.shipped = set()

    def path(self, kind, name):
        return os.path.join(self.root, "mods", name) if kind == "mod" else os.path.join(self.root, "layouts", name + ".json")

    def files(self, kind, name):
        """{relative path: blob sha} of an installed mod folder or layout file."""
        p = self.path(kind, name)
        if kind == "layout":
            with open(p, "rb") as f:
                return {name + ".json": blob_sha(f.read())}
        out = {}
        for dirpath, dirs, names in os.walk(p):
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
            for n in sorted(names):
                full = os.path.join(dirpath, n)
                rel = os.path.relpath(full, p).replace(os.sep, "/")
                if not ignored(rel) and os.path.isfile(full):
                    with open(full, "rb") as f:
                        out[rel] = blob_sha(f.read())
        return out

    def cloned_from(self, kind, name):
        p = os.path.join(self.path(kind, name), "mod.json") if kind == "mod" else self.path(kind, name)
        try:
            with open(p, encoding="utf-8") as f:
                return json.load(f).get("cloned_from")
        except (OSError, ValueError, AttributeError):
            return None

    def inventory(self):
        """Every mod and layout that isn't Herdr's own: [(kind, name)]."""
        out = []
        mods = os.path.join(self.root, "mods")
        for n in sorted(os.listdir(mods)) if os.path.isdir(mods) else []:
            if os.path.isdir(os.path.join(mods, n)) and n not in self.shipped and not n.startswith("."):
                out.append(("mod", n))
        lays = os.path.join(self.root, "layouts")
        for n in sorted(os.listdir(lays)) if os.path.isdir(lays) else []:
            if n.endswith(".json") and f"layout:{n[:-5]}" not in self.shipped:
                out.append(("layout", n[:-5]))
        return out

    def patterns(self, kind, name):
        """Only local additions can be ignored. Upstream files always participate in merges."""
        if kind != "mod":
            return []
        patterns = []
        defaults = Path(__file__).with_name("default-ignore.json")
        declared = Path(self.path(kind, name), "ignore.json")
        user = Path(self.root, "pkg-ignore.json")
        for path in (defaults, declared, user):
            if not path.is_file():
                continue
            try:
                rules = json.loads(path.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                if path != declared:
                    raise
                # Another mod may already use this filename for unrelated data.
                continue
            if path == declared:
                if not isinstance(rules, list) or not all(isinstance(x, str) and x for x in rules):
                    continue
                # A local-only rule file should not flag its own mod as modified.
                # visible() still compares it when the upstream package ships it.
                patterns.append("ignore.json")
                patterns.extend(rules)
                continue
            if isinstance(rules, dict):
                groups = [rules.get("*", []), rules.get(name, [])]
            else:
                raise ValueError(f"Expected a map of mod names to patterns in {path}")
            for group in groups:
                if not isinstance(group, list) or not all(isinstance(x, str) and x for x in group):
                    raise ValueError(f"Expected a list of ignore patterns in {path} for {name}")
                patterns.extend(group)
        return patterns

    def load(self):
        try:
            packages = json.loads(self.registry.read_text(encoding="utf-8"))["packages"]
        except FileNotFoundError:
            return {}
        conflicts = Path(self.data, "local-conflicts.json")
        if conflicts.exists():
            for key, state in json.loads(conflicts.read_text(encoding="utf-8")).items():
                rec = packages.get(key)
                if rec and rec["commit"] == state["base"]:
                    rec["conflict"] = state["conflict"]
        for rec in packages.values():
            if "conflict" in rec:
                rec["conflict"]["dir"] = os.path.join(self.data, "conflicts", rec["name"])
        return packages

    def save(self, packages):
        os.makedirs(self.data, exist_ok=True)
        # Keep machine-local merge paths out of a registry shared through dotfiles.
        records = {key: {k: v for k, v in rec.items() if k != "conflict"} for key, rec in packages.items()}
        conflicts = {key: {"base": r["commit"], "conflict": r["conflict"]}
                     for key, r in packages.items() if "conflict" in r}
        state = Path(self.data, "local-conflicts.json")
        if conflicts or state.exists():
            state.write_text(json.dumps(conflicts), encoding="utf-8")
        tmp = self.registry.with_suffix(".json.tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump({"packages": records}, f, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(tmp, self.registry)
        with contextlib.suppress(OSError):
            os.remove(os.path.join(self.data, "outdated.json"))  # what's tracked changed: check again

    def check(self, path):
        """`herdr-app check` on a mod folder: (ok, output). Layouts have no checker: always ok."""
        if not os.path.isdir(path) or not _which("herdr-app"):
            return True, ""
        r = subprocess.run(["herdr-app", "check", path], capture_output=True, encoding="utf-8", errors="replace")
        return r.returncode == 0, (r.stdout + r.stderr).strip()

    def keys(self):
        try:
            with open(os.path.join(self.root, "keys.json"), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def save_keys(self, keys):
        with open(os.path.join(self.root, "keys.json"), "w") as f:
            json.dump(keys, f, indent=2)
            f.write("\n")

    def users(self, mod):
        """Your layouts whose blocks use this mod."""
        out = []
        for kind, name in self.inventory():
            if kind == "layout":
                try:
                    with open(self.path("layout", name), encoding="utf-8") as f:
                        if re.search(r'"mod"\s*:\s*"%s"' % re.escape(mod), f.read()):
                            out.append(name)
                except OSError:
                    pass
        return out

    def log(self, event, **fields):
        os.makedirs(self.data, exist_ok=True)
        with open(os.path.join(self.data, "log.jsonl"), "a") as f:
            f.write(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": event, **fields}) + "\n")


# ---------------------------------------------------------------- GitHub

class GitHub:
    """The few GitHub reads herdr-pkg needs. Trees at a commit are cached for good (they never
    change), the topic index for a day."""

    def __init__(self, cache_dir):
        self.cache = cache_dir
        self.calls = 0
        self.token = None

    def _get(self, path):
        self.calls += 1
        if self.token is None:
            # One `gh auth token`, not a `gh api` process per call (500+ for the index): your quota
            # (5,000 an hour) without the cost of starting gh each time. No gh: anonymous (60).
            self.token = os.environ.get("GITHUB_TOKEN") or (subprocess.run(
                ["gh", "auth", "token"], capture_output=True, encoding="utf-8").stdout.strip() if _which("gh") else "")
        req = urllib.request.Request("https://api.github.com/" + path, headers={"Accept": "application/vnd.github+json"})
        if self.token:
            req.add_header("Authorization", "Bearer " + self.token)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.load(r)
        except Exception as e:  # noqa: BLE001 - any network or HTTP error is the same to the caller
            raise LookupError(f"GitHub {path}: {e}") from e

    def _cached(self, name, max_age, fetch):
        p = os.path.join(self.cache, name)
        if os.path.exists(p) and (max_age is None or time.time() - os.path.getmtime(p) < max_age):
            with open(p, encoding="utf-8") as f:
                return json.load(f)
        value = fetch()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            json.dump(value, f)
        return value

    def resolve(self, repo, ref=None):
        """A branch, tag or sha (default: the default branch) as a commit sha."""
        if ref and re.fullmatch(r"[0-9a-f]{40}", ref):
            return ref
        return self._get(f"repos/{repo}/commits/{urllib.parse.quote(ref or 'HEAD')}")["sha"]

    def head(self, repo):
        """The default branch's newest commit sha."""
        info = self._get(f"repos/{repo}")
        return self._get(f"repos/{repo}/commits/{info['default_branch']}")["sha"]

    def tree(self, repo, commit):
        """{path: blob sha} of every file in the repo at that commit."""
        def fetch():
            t = self._get(f"repos/{repo}/git/trees/{commit}?recursive=1")
            if t.get("truncated"):
                raise LookupError(f"Incomplete tree for {repo}@{commit}")
            return {e["path"]: e["sha"] for e in t["tree"] if e["type"] == "blob"}
        return self._cached(f"trees/{commit}.json", None, fetch)

    def blob(self, repo, sha):
        """A file's bytes by its blob sha (cached for good)."""
        p = os.path.join(self.cache, "blobs", sha)
        if os.path.exists(p):
            with open(p, "rb") as f:
                return f.read()
        data = base64.b64decode(self._get(f"repos/{repo}/git/blobs/{sha}")["content"])
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)
        return data

    def history(self, repo, path, limit=HISTORY, ref=None):
        """Commits that changed `path` on the default branch (or up to `ref`), newest first: [(sha, date, subject)]."""
        q = urllib.parse.quote(path) + (f"&sha={urllib.parse.quote(ref)}" if ref else "")
        return [(c["sha"], c["commit"]["committer"]["date"][:10], c["commit"]["message"].split("\n")[0])
                for c in self._get(f"repos/{repo}/commits?path={q}&per_page={limit}")]

    def is_branch(self, repo, ref):
        try:
            self._get(f"repos/{repo}/branches/{urllib.parse.quote(ref, safe='')}")
            return True
        except LookupError:  # ponytail: a network error also reads as "not a branch", i.e. pinned: the safe side
            return False

    def topic(self, topic):
        """Repos with this topic (herdr.dev's index): [{"repo", "stars", "branch"}]."""
        def fetch():
            out = []
            for page in range(1, 4):
                r = self._get(f"search/repositories?q=topic:{topic}&per_page=100&page={page}")
                out += [{"repo": i["full_name"], "stars": i["stargazers_count"], "branch": i["default_branch"],
                         "description": i.get("description") or "", "pushed": (i.get("pushed_at") or "")[:10]}
                        for i in r["items"]]
                if len(r["items"]) < 100:
                    break
            return out
        return self._cached(f"topic-{topic}.json", DAY, fetch)

    def branch_tree(self, repo, branch):
        """{path: blob sha} at the tip of a branch (changes, so only cached through index())."""
        t = self._get(f"repos/{repo}/git/trees/{urllib.parse.quote(branch)}?recursive=1")
        return {e["path"]: e["sha"] for e in t["tree"] if e["type"] == "blob"}

    def index(self, stale=False):
        """Every mod and layout herdr.dev knows: {repo: {"stars", "mod": {name: [paths]}, "layout": {...}}}.
        One tree per repo, sixteen at a time, cached for a day (with stale: any age, if there is one)."""
        def fetch():
            from concurrent.futures import ThreadPoolExecutor
            repos = {r["repo"]: r for t in ("herdr-mod", "herdr-layout") for r in self.topic(t)}

            def one(r):
                try:
                    tree = self.branch_tree(r["repo"], r.get("branch") or "HEAD")
                except LookupError:
                    return r["repo"], None
                entry = {"stars": r["stars"], "description": r.get("description", ""), "pushed": r.get("pushed", ""),
                         "mod": {}, "layout": {}}
                for path in tree:
                    m = re.match(r"((?:.+/)?mods/([^/]+))/", path)
                    if m:
                        entry["mod"].setdefault(m.group(2), [])
                        if m.group(1) not in entry["mod"][m.group(2)]:
                            entry["mod"][m.group(2)].append(m.group(1))
                    m = re.fullmatch(r"(?:.+/)?layouts/([^/]+)\.json", path)
                    if m:
                        entry["layout"].setdefault(m.group(1), []).append(path)
                return r["repo"], entry

            with ThreadPoolExecutor(max_workers=16) as pool:
                return {repo: e for repo, e in pool.map(one, repos.values()) if e}
        return self._cached("index.json", None if stale else DAY, fetch)

    def index_stale(self):
        return time.time() - os.path.getmtime(os.path.join(self.cache, "index.json")) >= DAY


def rename(data, old, new):
    """Bytes with mod `old` called `new`, as AGENTS.md says to rename one: its `mods/<name>/` paths,
    the `"mod": "<name>"` in layouts, and `mod.open:<name>` in keys."""
    return re.sub(rb'(mods/|"mod"\s*:\s*"|mod\.open:)' + re.escape(old.encode()) + rb'(?![\w.-])',
                  lambda m: m.group(1) + new.encode(), data)


class Renamed:
    """`gh` as seen by a record installed under another name (`renamed: [old, new]`): the package's
    upstream files come rewritten the same way, with their shas, so they compare and merge with
    the installed copy like any other package's."""

    def __init__(self, gh, rec):
        self.gh, self.path, (self.old, self.new), self.data = gh, rec["path"], rec["renamed"], {}

    def __getattr__(self, attr):
        return getattr(self.gh, attr)

    def tree(self, repo, commit):
        out = dict(self.gh.tree(repo, commit))
        for p, sha in out.items():
            if p == self.path or p.startswith(self.path + "/"):
                data = rename(self.gh.blob(repo, sha), self.old, self.new)
                out[p] = blob_sha(data)
                self.data[out[p]] = data
        return out

    def blob(self, repo, sha):
        return self.data[sha] if sha in self.data else self.gh.blob(repo, sha)


def upstream(gh, rec):
    """Where a record's upstream files come from: the one place its rename is applied."""
    return Renamed(gh, rec) if rec.get("renamed") else gh


def _which(cmd):
    return shutil.which(cmd) is not None  # PATHEXT: finds gh.exe on Windows


def rmtree(path):
    """shutil.rmtree that also removes read-only files (a .git's objects on Windows)."""
    def retry(func, p, _exc):
        os.chmod(p, stat.S_IWRITE)
        func(p)
    if os.path.lexists(path):
        shutil.rmtree(path, onerror=retry)  # ponytail: onerror is deprecated in 3.12 (onexc), kept for 3.8


# ---------------------------------------------------------------- matching

def package_paths(tree, kind, name):
    """Where a repo keeps this mod or layout: ["<prefix>/mods/<name>", ...] or ["<prefix>/layouts/<name>.json"]."""
    if kind == "layout":
        return sorted({p for p in tree if re.fullmatch(rf"(?:.+/)?layouts/{re.escape(name)}\.json", p)})
    return sorted({m.group(1) for p in tree for m in [re.match(rf"((?:.+/)?mods/{re.escape(name)})/", p)] if m})


def files_at(tree, kind, path):
    """{relative path: sha} of the package at `path` in a tree, same shape as Home.files."""
    if kind == "layout":
        return {path.split("/")[-1]: tree[path]} if path in tree else {}
    base = path + "/"
    return {p[len(base):]: s for p, s in tree.items() if p.startswith(base) and not ignored(p[len(base):])}


def compare(local, upstream):
    """(score 0..1, files that differ). 1.0 means identical."""
    keys = set(local) | set(upstream)
    differ = sorted(k for k in keys if local.get(k) != upstream.get(k))
    return (1 - len(differ) / len(keys) if keys else 0.0), differ


def visible(local, base, patterns):
    def matches(rel):
        for pat in patterns:
            glob = pat.lstrip("/")
            if fnmatch.fnmatchcase(rel, glob + "*" if glob.endswith("/") else glob):
                return True
        return False
    return {k: v for k, v in local.items() if k in base or not matches(k)}


def snapshot(home, rec, base):
    """Store just the upstream hashes that differ, so list can compare offline."""
    key = rec["kind"], rec["name"]
    local = visible(home.files(*key), base, home.patterns(*key))
    changed = compare(local, base)[1]
    rec.update(files=local, modified=changed, original={k: base.get(k) for k in changed})


def locate(gh, repo, kind, name, local, path=None, read=None, patterns=()):
    """Find the commit of `repo` this local copy came from.

    Walks the commits that changed the package's path, newest first, and returns the first one
    whose files equal the local ones; failing that, the closest one, marked modified: most files
    equal, then (with `read(rel)` giving the local bytes) the most lines in common in the files
    that differ, so a patched copy gets the commit it was patched on. None when the repo has no
    such package."""
    if path is None:
        paths = package_paths(gh.tree(repo, gh.head(repo)), kind, name)
        if not paths:
            return None
        path = paths[0]
    cands = []
    for sha, date, subject in gh.history(repo, path):
        upstream = files_at(gh.tree(repo, sha), kind, path)
        if not upstream:
            continue
        score, differ = compare(visible(local, upstream, patterns), upstream)
        cand = {"source": repo, "path": path, "commit": sha, "date": date, "subject": subject,
                "score": round(score, 3), "modified": differ, "_up": upstream}
        if not differ:
            cands = [cand]
            break
        cands.append(cand)
    if not cands:
        return None
    top = max(c["score"] for c in cands)
    tied = [c for c in cands if c["score"] == top]
    if len(tied) > 1 and read:
        def lines_in_common(c):
            total = 0.0
            for rel in c["modified"]:
                if rel in local and rel in c["_up"]:
                    mine = read(rel).decode("utf-8", "replace").splitlines()
                    theirs = gh.blob(repo, c["_up"][rel]).decode("utf-8", "replace").splitlines()
                    total += difflib.SequenceMatcher(None, mine, theirs, autojunk=False).ratio()
            return total
        tied.sort(key=lines_in_common, reverse=True)  # stable: newest wins a tie
    return tied[0]


def similarity(repo, name):
    """How likely a repo is to hold `name`, from its name alone (to search the likeliest first)."""
    r = repo.split("/")[-1].lower().replace("herdr-", "").replace("herdr", "")
    n = name.lower()
    return 3 if r == n else 2 if n in r or r in n else 0


# ---------------------------------------------------------------- commands

def record_for(home, kind, name, found):
    rec = {"kind": kind, "name": name, "source": found["source"], "path": found["path"],
           "commit": found["commit"], "adopted": True, "at": time.strftime("%Y-%m-%d")}
    snapshot(home, rec, found["_up"])
    return rec


def classify(home, packages, kind, name):
    """What we know about one installed mod or layout, for `list`."""
    key = f"{kind}:{name}"
    rec = packages.get(key)
    item = {"kind": kind, "name": name}
    if rec:
        item.update(source=rec["source"], path=rec["path"], commit=rec["commit"], status="tracked")
        installed = rec["files"]
        base = dict(installed)
        for rel, sha in rec.get("original", {}).items():
            if sha is None:
                base.pop(rel, None)
            else:
                base[rel] = sha
        now = visible(home.files(kind, name), base, home.patterns(kind, name))
        edited = compare(now, installed)[1]
        changed = compare(now, base)[1]
        if rec.get("modified") and "original" not in rec:  # legacy record until rescan
            changed = sorted(set(changed) | set(rec["modified"]))
        if changed:
            item.update(status="modified", modified=changed)
            if edited:
                item["edited"] = edited
        return item
    origin = home.cloned_from(kind, name)
    if origin:
        src = origin.get("name")
        own = (src in home.shipped) if kind == "mod" else (f"layout:{src}" in home.shipped)
        item.update(status="clone" if own else "personal", cloned_from=origin)
    else:
        item["status"] = "untracked"
    return item


def cmd_list(home, args):
    packages = home.load()
    inventory = home.inventory()
    items = [classify(home, packages, k, n) for k, n in inventory]
    present = set(inventory)
    gone = [dict(kind=r["kind"], name=r["name"], status="missing") for key, r in packages.items()
            if (r["kind"], r["name"]) not in present]
    result = {"items": items + gone}
    if args.cached is not None:
        result["outdated"] = cached_outdated(home, args.cached)
    return result


def cmd_adopt(home, args, gh):
    packages = home.load()
    inv = home.inventory()
    wanted = set(args.names or [])
    todo = [(k, n) for k, n in inv if (not wanted or n in wanted) and f"{k}:{n}" not in packages]
    imported = {}
    if args.import_file:
        with open(args.import_file, encoding="utf-8") as f:
            src = json.load(f)
        for plural, kind in (("mods", "mod"), ("layouts", "layout")):
            for n, e in (src.get(plural) or {}).items():
                imported[(kind, n)] = e
    adopted, skipped, left = [], [], []
    index = None
    for kind, name in todo:
        local = home.files(kind, name)
        read = lambda rel, k=kind, n=name: read_local(home, k, n, rel)  # noqa: E731
        found = None
        try:
            if args.source:
                parts = args.source.strip("/").split("/")
                repo, sub = "/".join(parts[:2]), "/".join(parts[2:])
                hint = None
                if sub:
                    hint = f"{sub}/mods/{name}" if kind == "mod" else f"{sub}/layouts/{name}.json"
                found = locate(gh, repo, kind, name, local, hint, read, home.patterns(kind, name))
            elif (kind, name) in imported:
                e = imported[(kind, name)]
                found = locate(gh, e["repo"], kind, name, local, e["path"], read, home.patterns(kind, name))
            else:
                if index is None:
                    index = gh.index()
                cands = sorted(((repo, path, e["stars"]) for repo, e in index.items() for path in e[kind].get(name, [])),
                               key=lambda c: (-similarity(c[0], name), -c[2]))
                for repo, path, _ in cands:
                    try:
                        cand = locate(gh, repo, kind, name, local, path, read, home.patterns(kind, name))
                    except LookupError:
                        continue
                    if cand and (found is None or cand["score"] > found["score"]):
                        found = cand
                    if found and not found["modified"]:
                        break
        except LookupError as e:
            left.append({"kind": kind, "name": name, "reason": str(e)})
            continue
        if home.cloned_from(kind, name) and not (found and found["score"] >= 0.5):
            skipped.append({"kind": kind, "name": name, "reason": "a clone of " + home.cloned_from(kind, name).get("name", "?") + ": yours to maintain"})
            continue
        if found and found["score"] > 0:
            packages[f"{kind}:{name}"] = record_for(home, kind, name, found)
            adopted.append({"kind": kind, "name": name, **{k: found[k] for k in ("source", "path", "commit", "date", "modified")}})
            home.log("adopt", kind=kind, name=name, source=found["source"], commit=found["commit"], modified=found["modified"])
        else:
            left.append({"kind": kind, "name": name, "reason": "no repo found: try --from OWNER/REPO"})
    if adopted and not args.dry_run:
        home.save(packages)
    return {"adopted": adopted, "skipped": skipped, "untracked": left, "github_calls": gh.calls, "dry_run": args.dry_run}


def ref_fields(gh, repo, ref):
    """What a record keeps for a ref: a branch is followed, a tag or sha pinned."""
    if not ref:
        return {}
    return {"branch": ref} if not re.fullmatch(r"[0-9a-f]{40}", ref) and gh.is_branch(repo, ref) else {"pin": ref}


def newest(gh, rec):
    """The newest commit that changed the package on its branch (default unless recorded), or at
    its pin: (sha, date, subject). Used by both outdated and update."""
    return gh.history(rec["source"], rec["path"], limit=1, ref=rec.get("pin") or rec.get("branch"))[0]


def same_files(gh, rec, latest):
    """True when the package's files at `latest` equal those at the installed commit (the
    installed commit may be a newer repo commit that didn't touch this path)."""
    t = lambda c: files_at(gh.tree(rec["source"], c), rec["kind"], rec["path"])  # noqa: E731
    return latest == rec["commit"] or t(latest) == t(rec["commit"])


def rebase(home, gh, rec):
    """Re-point `rec` at the upstream commit its installed files now equal exactly, when they were
    changed outside pkg (e.g. by the mod's own installer). A local edit matches no commit and keeps
    the recorded base, so it still merges. True when `rec` moved."""
    now = home.files(rec["kind"], rec["name"])
    if visible(now, rec["files"], home.patterns(rec["kind"], rec["name"])) == rec["files"]:
        return False
    found = locate(gh, rec["source"], rec["kind"], rec["name"], now, path=rec["path"], patterns=home.patterns(rec["kind"], rec["name"]))
    if not found or found["modified"] or found["commit"] == rec["commit"]:
        return False
    rec["commit"] = found["commit"]
    snapshot(home, rec, found["_up"])
    return True


def cached_outdated(home, seconds):
    cache = Path(home.data, "outdated.json")
    with contextlib.suppress(OSError, ValueError):
        stamp = cache.stat().st_mtime
        if time.time() - stamp < seconds and (not home.registry.exists() or home.registry.stat().st_mtime <= stamp):
            result = json.loads(cache.read_text(encoding="utf-8"))
            if isinstance(result, dict) and isinstance(result.get("items"), list):
                return result
    return None


def cmd_outdated(home, args, gh):
    if args.cached is not None:
        cached = cached_outdated(home, args.cached)
        if cached is not None:
            return cached
    before = home.registry.read_bytes() if home.registry.exists() else None
    packages = home.load()
    out = []
    for key, rec in sorted(packages.items()):
        if args.progress:
            write_progress(home, args.progress, len(packages), key, out, command="check")
        up = upstream(gh, rec)
        try:
            sha, date, subject = newest(gh, rec)
        except (LookupError, IndexError) as e:
            out.append({"kind": rec["kind"], "name": rec["name"], "status": "error", "reason": str(e)})
            continue
        item = {"kind": rec["kind"], "name": rec["name"], "source": rec["source"], "installed": rec["commit"],
                "latest": sha, "date": date, "subject": subject, "modified": rec.get("modified", []),
                **{k: rec[k] for k in ("pin", "branch") if k in rec}}
        rebase(home, up, rec)  # not saved here; the next update saves it
        item["installed"] = rec["commit"]
        c = rec.get("conflict", {})
        item["status"] = ("pinned" if rec.get("pin") else "current") if same_files(up, rec, sha) else "conflict" if c.get("to") == sha else "update"
        if item["status"] == "conflict":
            item.update(conflicts=c["files"], conflicts_dir=c["dir"])
        out.append(item)
    # An update or install may have invalidated the cache while we were online.
    if before == (home.registry.read_bytes() if home.registry.exists() else None):
        write_json_atomic(Path(home.data, "outdated.json"), {"items": out})
    if args.progress:
        write_progress(home, args.progress, len(packages), None, out, command="check")
    return {"items": out}


def merge3(base, ours, theirs):
    """git merge-file on three byte strings: (merged bytes, conflicted?)."""
    with tempfile.TemporaryDirectory() as d:
        paths = []
        for n, data in (("ours", ours), ("base", base), ("theirs", theirs)):
            paths.append(os.path.join(d, n))
            with open(paths[-1], "wb") as f:
                f.write(data)
        r = subprocess.run(["git", "merge-file", "-p", "-L", "yours", "-L", "installed", "-L", "upstream", *paths],
                           capture_output=True)
        return r.stdout, r.returncode != 0


def read_local(home, kind, name, rel):
    p = home.path(kind, name) if kind == "layout" else os.path.join(home.path(kind, name), rel)
    with open(p, "rb") as f:
        return f.read()


def plan_update(home, gh, rec, latest):
    """What updating `rec` to `latest` writes: ({rel: bytes or None to delete}, [conflicted rel], merged)."""
    kind, name = rec["kind"], rec["name"]
    base = files_at(gh.tree(rec["source"], rec["commit"]), kind, rec["path"])
    theirs = files_at(gh.tree(rec["source"], latest), kind, rec["path"])
    ours = home.files(kind, name)
    writes, conflicts, merged = {}, [], []
    for rel in sorted(set(base) | set(ours) | set(theirs)):
        b, o, t = base.get(rel), ours.get(rel), theirs.get(rel)
        if o == t or t == b:
            continue  # nothing new upstream, or the same change on both sides
        if o == b:
            writes[rel] = gh.blob(rec["source"], t) if t else None  # untouched here: take upstream's
            continue
        if b and o and t:  # changed on both sides: merge
            data, conflict = merge3(gh.blob(rec["source"], b), read_local(home, kind, name, rel), gh.blob(rec["source"], t))
            writes[rel] = data
            (conflicts if conflict else merged).append(rel)
        else:  # added on both sides, or deleted on one and changed on the other
            conflicts.append(rel)
            writes[rel] = gh.blob(rec["source"], t) if t else None
    return writes, conflicts, merged


def sync_into(src, dst):
    """Make folder `dst` hold exactly `src`'s files by writing inside it. Replacing the folder
    itself (a rename over it) leaves Herdr's hot reload watching the old one, so the mod would
    keep running its old code until the layout restarts. Unchanged files aren't touched."""
    keep = set()
    for root, _dirs, files in os.walk(src):
        rel = os.path.relpath(root, src)
        os.makedirs(os.path.join(dst, rel), exist_ok=True)
        for f in files:
            r = os.path.normpath(os.path.join(rel, f))
            keep.add(r)
            a, b = os.path.join(src, r), os.path.join(dst, r)
            if not (os.path.isfile(b) and filecmp.cmp(a, b, shallow=False)):
                shutil.copy2(a, b)
    for root, _dirs, files in os.walk(dst, topdown=False):
        rel = os.path.relpath(root, dst)
        for f in files:
            if os.path.normpath(os.path.join(rel, f)) not in keep:
                os.remove(os.path.join(root, f))
        if rel != "." and not os.path.isdir(os.path.join(src, rel)) and not os.listdir(root):
            os.rmdir(root)


def apply_files(home, kind, name, writes, fresh=False):
    """Write `writes` into the mod folder / layout file. A mod is built in a staged copy (outside
    mods/, where Herdr would load it) and `herdr-app check`ed there; only a passing one is copied
    in, in place (see sync_into), after a backup. Returns (ok, check output)."""
    dest = home.path(kind, name)
    stamp = time.strftime("%Y%m%d-%H%M%S") + f"-{time.time_ns()}"
    backup = os.path.join(home.data, "backup", f"{kind}-{name}-{stamp}")
    os.makedirs(os.path.dirname(backup), exist_ok=True)
    if kind == "layout":
        (rel, data), = writes.items()
        if os.path.exists(dest):
            shutil.copy2(dest, backup)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        tmp = dest + ".pkg-tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, dest)
        return True, ""
    stage = os.path.join(home.data, "stage", name)  # same folder name: a mod may look itself up by it
    rmtree(stage)
    if os.path.isdir(dest) and not fresh:
        shutil.copytree(dest, stage, symlinks=True)
    else:
        os.makedirs(stage)
    for rel, data in writes.items():
        p = os.path.join(stage, rel)
        if data is None:
            if os.path.exists(p):
                os.remove(p)
            continue
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)
    ok, out = home.check(stage)
    if ok:
        if os.path.isdir(dest):
            shutil.copytree(dest, backup, symlinks=True)
        sync_into(stage, dest)
    rmtree(stage)
    return ok, out


@contextlib.contextmanager
def update_lock(home):
    """Keep one updater per Herdr home. Closing the handle (even on exit) releases the lock."""
    os.makedirs(home.data, exist_ok=True)
    with open(os.path.join(home.data, "update.lock"), "a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, PermissionError) as exc:
            raise ValueError("A package update is already running.") from exc
        yield


def write_json_atomic(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(value), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def write_progress(home, run_id, total, current, items, error=None, command="update"):
    write_json_atomic(Path(home.data, f"{command}-progress.json"),
                      {"id": run_id, "total": total, "current": current, "items": items, "error": error})


def cmd_update(home, args, gh):
    with update_lock(home):
        packages = home.load()
        names = set(args.names)
        if args.target:
            keys = list(dict.fromkeys(args.target))
            for key in keys:
                if key not in packages:
                    raise ValueError(f"Unknown update target: {key}")
        else:
            keys = [k for k, r in sorted(packages.items()) if not names or r["name"] in names]
        out = []
        try:
            for key in keys:
                # One snapshot publishes the previous result and the next target together.
                if args.progress:
                    write_progress(home, args.progress, len(keys), key, out)
                item = update_one(home, packages[key], gh, args.dry_run)
                if args.progress and not args.dry_run:
                    # Report only results whose registry changes have made it to disk.
                    home.save(packages)
                out.append(item)
            if args.progress:
                write_progress(home, args.progress, len(keys), None, out)
            elif not args.dry_run:
                home.save(packages)
        except Exception as exc:
            if args.progress:
                with contextlib.suppress(OSError):
                    write_progress(home, args.progress, len(keys), None, out, str(exc))
            raise
        return {"items": out}


def update_one(home, rec, gh, dry_run):
    item = {"kind": rec["kind"], "name": rec["name"], "source": rec["source"], "from": rec["commit"]}
    up = upstream(gh, rec)
    try:
        latest, date, subject = newest(gh, rec)
        if rebase(home, up, rec):
            item.update({"from": rec["commit"], "modified": rec["modified"]})
        if same_files(up, rec, latest):
            rec.pop("conflict", None)
            return {**item, "status": "pinned" if rec.get("pin") else "current"}
        writes, conflicts, merged = plan_update(home, up, rec, latest)
    except (LookupError, IndexError) as e:
        return {**item, "status": "error", "reason": str(e)}
    item.update(to=latest, date=date, subject=subject, merged=merged, conflicts=conflicts)
    if conflicts:
        # Nothing is written: the merged files (with conflict markers) go aside for a person.
        d = os.path.join(home.data, "conflicts", rec["name"])
        for rel in conflicts:
            p = os.path.join(d, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f:
                f.write(writes[rel] or b"")
        rec["conflict"] = {"to": latest, "files": conflicts, "dir": d}
        home.log("conflict", kind=rec["kind"], name=rec["name"], to=latest, files=conflicts)
        return {**item, "status": "conflict", "conflicts_dir": d}
    if dry_run:
        return {**item, "status": "would update", "files": sorted(writes)}
    ok, check = apply_files(home, rec["kind"], rec["name"], writes)
    if not ok:
        home.log("rollback", kind=rec["kind"], name=rec["name"], to=latest)
        return {**item, "status": "check failed, rolled back", "reason": check}
    theirs = files_at(up.tree(rec["source"], latest), rec["kind"], rec["path"])
    rec.pop("conflict", None)
    rec.update(commit=latest, at=time.strftime("%Y-%m-%d"))
    snapshot(home, rec, theirs)
    home.log("update", kind=rec["kind"], name=rec["name"], source=rec["source"], to=latest, merged=merged)
    return {**item, "status": "updated", "files": sorted(writes), "modified": rec["modified"]}


# What AGENTS.md asks to tell the person before adding a mod. A text match on the source, so it
# can over-report, never prove a mod safe. (After mod-manager's scan, jacksonpires, MIT.)
RISKS = [
    ("runs programs", re.compile(r"\bexec\s*\(|\bhc\s*\(|subprocess|child_process")),
    ("uses the network", re.compile(r"\bfetch\s*\(|WebSocket|urllib|curl ")),
    ("reads files", re.compile(r"readTextFile\s*\(|watchFolder\s*\(|open\(")),
    # rm/rmdir (Unix), Remove-Item (PowerShell), a quoted "del" (cmd.exe; Python's `del x` is unquoted)
    ("writes files", re.compile(r"writeTextFile\s*\(|\brm\b|\brmdir\b|Remove-Item|[\"']del\b|unlink|rmtree")),
]


def find_package(tree, sub):
    """Mods, layouts and keys.json of the package at `sub` ("" = repo root) in a tree."""
    base = sub.strip("/") + "/" if sub.strip("/") else ""
    mods = sorted({m.group(1) for p in tree for m in [re.match(re.escape(base) + r"mods/([^/]+)/", p)] if m})
    layouts = sorted(p[len(base) + 8:-5] for p in tree if re.fullmatch(re.escape(base) + r"layouts/[^/]+\.json", p))
    prefixes = sorted({m.group(1) or "" for p in tree for m in [re.match(r"(?:(.+)/)?mods/[^/]+/main\.js$", p)] if m})
    return {"base": base, "mods": mods, "layouts": layouts, "keys": (base + "keys.json") in tree, "prefixes": prefixes}


def cmd_install(home, args, gh):
    parts = args.source.strip("/").replace("https://github.com/", "").split("/")
    repo, sub = "/".join(parts[:2]), "/".join(p for p in parts[2:] if p not in ("tree", "main", "master"))
    commit = gh.resolve(repo, args.ref)
    tree = gh.tree(repo, commit)
    pkgf = find_package(tree, sub)
    if not pkgf["mods"] and not pkgf["layouts"]:
        where = ", ".join(p or "(root)" for p in pkgf["prefixes"]) or "none"
        return {"ok": False, "reason": f"no mods/ or layouts/ at {sub or 'the repo root'}; packages in this repo: {where}"}
    base, packages, keys = pkgf["base"], home.load(), home.keys()
    renamed = None
    if args.as_name:
        if len(pkgf["mods"]) != 1:
            return {"ok": False, "reason": f"--as renames a package's one mod; this one has {len(pkgf['mods'])}"}
        if not re.fullmatch(r"[\w-][\w.-]*", args.as_name):
            return {"ok": False, "reason": f"--as {args.as_name}: letters, digits, '-', '_' and '.' only"}
        renamed = [pkgf["mods"][0], args.as_name]
    named = lambda m: renamed[1] if renamed else m  # noqa: E731
    blob = lambda sha: rename(gh.blob(repo, sha), *renamed) if renamed else gh.blob(repo, sha)  # noqa: E731
    review = {"source": repo, "subdir": sub, "commit": commit, "mods": [], "layouts": [], "keys": [], "clashes": [],
              "renamed": renamed}
    for m in pkgf["mods"]:
        files = files_at(tree, "mod", f"{base}mods/{m}")
        risks = {}
        for rel, sha in files.items():
            if re.search(r"\.(m?js|py|sh|json)$", rel):
                text = gh.blob(repo, sha).decode("utf-8", "replace")
                for label, rx in RISKS:
                    if rx.search(text):
                        risks.setdefault(label, []).append(rel)
        review["mods"].append({"name": named(m), "files": sorted(files), "risks": risks})
        if os.path.exists(home.path("mod", named(m))) or named(m) in home.shipped:
            review["clashes"].append(f"mod {named(m)} already exists")
    for lay in pkgf["layouts"]:
        review["layouts"].append({"name": lay})
        if os.path.exists(home.path("layout", lay)) or f"layout:{lay}" in home.shipped:
            review["clashes"].append(f"layout {lay} already exists")
    if pkgf["keys"]:
        theirs = json.loads(blob(tree[base + "keys.json"]))
        for section, binds in theirs.items():
            for k, action in binds.items():
                have = keys.get(section, {}).get(k)
                review["keys"].append({"section": section, "key": k, "action": action,
                                       "taken_by": have if have and have != action else None})
    review["has_recipe"] = (base + "RECIPE.md") in tree
    review["has_preview"] = (base + "preview.png") in tree
    if review["clashes"]:
        return {"ok": False, "review": review, "reason": "name clash: remove or rename yours, or install the new mod --as another name (installing never overwrites)"}
    if not args.yes:
        return {"ok": True, "review": review, "installed": False, "next": "run again with --yes to install"}
    done = []
    for m in pkgf["mods"]:
        files = files_at(tree, "mod", f"{base}mods/{m}")
        ok, check = apply_files(home, "mod", named(m), {rel: blob(sha) for rel, sha in files.items()}, fresh=True)
        if not ok:
            shutil.rmtree(home.path("mod", named(m)), ignore_errors=True)
            for k, n in done:
                if k == "mod":
                    shutil.rmtree(home.path("mod", n), ignore_errors=True)
                else:
                    os.remove(home.path("layout", n))
            return {"ok": False, "review": review, "reason": f"herdr-app check failed for {named(m)}: {check}"}
        done.append(("mod", named(m)))
    for lay in pkgf["layouts"]:
        path = f"{base}layouts/{lay}.json"
        apply_files(home, "layout", lay, {lay + ".json": blob(tree[path])})
        done.append(("layout", lay))
    bound = []
    for k in review["keys"]:
        if not k["taken_by"] and keys.get(k["section"], {}).get(k["key"]) != k["action"]:
            keys.setdefault(k["section"], {})[k["key"]] = k["action"]
            bound.append(k)
    if bound:
        home.save_keys(keys)
    for kind, n in done:
        path = f"{base}mods/{pkgf['mods'][0] if renamed else n}" if kind == "mod" else f"{base}layouts/{n}.json"
        packages[f"{kind}:{n}"] = {"kind": kind, "name": n, "source": repo, "path": path, "commit": commit,
                                   "modified": [], "files": home.files(kind, n), "adopted": False,
                                   "keys": [k for k in bound], "at": time.strftime("%Y-%m-%d"), **ref_fields(gh, repo, args.ref)}
        if renamed:
            packages[f"{kind}:{n}"]["renamed"] = renamed
        home.log("install", kind=kind, name=n, source=repo, commit=commit)
    home.save(packages)
    return {"ok": True, "review": review, "installed": True, "items": [{"kind": k, "name": n} for k, n in done],
            "keys_bound": bound, "skipped_keys": [k for k in review["keys"] if k["taken_by"]]}


def cmd_browse(home, args, gh):
    """One row per package (a repo, or a folder of one that holds mods/ or layouts/)."""
    packages, inst = home.load(), {(k, n) for k, n in home.inventory()}
    rows = {}
    for repo, e in gh.index(stale=args.stale).items():
        for kind in ("mod", "layout"):
            for name, paths in e.get(kind, {}).items():
                for path in paths:
                    sub = path.rsplit("/mods/", 1)[0] if "/mods/" in "/" + path and kind == "mod" else ""
                    if kind == "mod" and path.startswith("mods/"):
                        sub = ""
                    if kind == "layout":
                        sub = path.rsplit("layouts/", 1)[0].rstrip("/")
                    row = rows.setdefault((repo, sub), {"repo": repo, "subdir": sub, "stars": e["stars"],
                                                        "description": e.get("description", ""), "pushed": e.get("pushed", ""),
                                                        "mods": [], "layouts": [], "installed": []})
                    row[kind + "s"].append(name)
                    rec = packages.get(f"{kind}:{name}")
                    if rec and rec["source"] == repo:
                        row["installed"].append(f"{kind}:{name}")
                    elif (kind, name) in inst and not rec:
                        row.setdefault("same_name", []).append(f"{kind}:{name}")
    q = (args.query or "").lower()
    out = [r for r in rows.values() if not q or q in " ".join([r["repo"], r["description"], *r["mods"], *r["layouts"]]).lower()]
    for r in out:
        r["mods"].sort()
        r["layouts"].sort()
    return {"packages": sorted(out, key=lambda r: (-r["stars"], r["repo"], r["subdir"])), "stale": gh.index_stale()}


def tracked(packages, args):
    """The one record `args.name` (and `--kind`) names, or a refusal."""
    hits = [r for r in packages.values() if r["name"] == args.name and (not args.kind or r["kind"] == args.kind)]
    if not hits:
        return {"ok": False, "reason": f"{args.name} isn't tracked by herdr-pkg (adopt it first)"}
    if len(hits) > 1:
        return {"ok": False, "reason": f"{args.name} is both a mod and a layout: add --kind"}
    return hits[0]


def baseline(gh, rec):
    base = files_at(gh.tree(rec["source"], rec["commit"]), rec["kind"], rec["path"])
    if not base:
        raise LookupError("Package absent at recorded commit")
    return base


def rescan(home, gh, args):
    before = home.registry.read_bytes() if home.registry.exists() else None
    packages = home.load()
    rows = []
    for rec in packages.values():
        if args.names and rec["name"] not in args.names:
            continue
        key = rec["kind"], rec["name"]
        if not os.path.exists(home.path(*key)):
            continue
        try:
            snapshot(home, rec, baseline(upstream(gh, rec), rec))
            rows.append({"name": rec["name"], "kind": rec["kind"], "modified": rec["modified"]})
        except LookupError as exc:
            rows.append({"name": rec["name"], "kind": rec["kind"], "reason": str(exc)})
    if rows:
        if home.registry.read_bytes() != before:
            return {"ok": False, "reason": "Registry changed during scan. Retry."}
        home.save(packages)
    return {"ok": all("reason" not in row for row in rows), "items": rows}


def render_diff(rel, before, after):
    label = "Added" if before is None else "Deleted" if after is None else "Changed"
    header = f"{label}  {rel}\n"
    a, b = before or b"", after or b""
    if max(len(a), len(b)) > 512 * 1024 or b"\0" in a or b"\0" in b:
        return header + f"Binary or large file ({len(a)} -> {len(b)} bytes)\n"
    try:
        old, new = (data.decode("utf-8").splitlines(True) for data in (a, b))
    except UnicodeDecodeError:
        return header + "Binary file\n"
    lines = difflib.unified_diff(old, new, "a/" + rel, "b/" + rel)
    return header + "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in lines)


def changes(home, gh, args):
    packages = home.load()
    rec = tracked(packages, args)
    if "ok" in rec:
        return rec
    kind, name = rec["kind"], rec["name"]
    dest = Path(home.path(kind, name))
    if not name or name in (".", "..") or "/" in name or "\\" in name or os.path.splitdrive(name)[0]:
        raise ValueError("Invalid package name")
    if not dest.exists() or dest.is_symlink() or (kind == "mod" and any(p.is_symlink() for p in dest.rglob("*"))):
        return {"ok": False, "reason": "Package missing or contains symbolic links"}
    up = upstream(gh, rec)
    base = baseline(up, rec)
    def current():
        return visible(home.files(kind, name), base, home.patterns(kind, name))
    local = current()
    paths = compare(local, base)[1]
    token = blob_sha(json.dumps([kind, name, rec["commit"], base, local], sort_keys=True).encode())
    result = {"ok": True, "commit": rec["commit"], "files": paths, "token": token}
    restore = args.command == "restore"
    if restore and (not args.yes or (args.expect and token != args.expect)):
        return {"ok": False, "reason": "Review the current diff first and confirm with --yes."}
    writes, chunks = {}, []
    for rel in paths:
        if any(part in ("", ".", "..") for part in rel.split("/")) or "\\" in rel or os.path.isabs(rel) or os.path.splitdrive(rel)[0]:
            raise ValueError("Invalid relative path")
        data = up.blob(rec["source"], base[rel]) if rel in base else None
        if data is not None and blob_sha(data) != base[rel]:
            raise ValueError(f"Blob mismatch for {rel}")
        writes[rel] = data
        if not restore:
            after = read_local(home, kind, name, rel) if rel in local else None
            chunks.append(render_diff(rel, data, after))
    if not restore:
        return dict(result, diff="\n".join(chunks))
    if current() != local or home.load() != packages:
        return {"ok": False, "reason": "Files changed. Reopen Diff before restoring."}
    if writes:
        ok, why = apply_files(home, kind, name, writes)
        if not ok:
            return {"ok": False, "reason": why}
    snapshot(home, rec, base)
    rec.pop("conflict", None)
    home.save(packages)
    home.log("restore", kind=kind, name=name, commit=rec["commit"], files=paths)
    return result


def cmd_pin(home, args, gh):
    """`pin NAME [REF]` (no REF: the installed commit), or `unpin NAME`: back to the default branch."""
    packages = home.load()
    rec = tracked(packages, args)
    if "ok" in rec:
        return rec
    rec.pop("pin", None)
    rec.pop("branch", None)
    if args.command == "pin":
        rec.update(ref_fields(gh, rec["source"], args.ref) or {"pin": rec["commit"]})
    home.save(packages)
    home.log(args.command, kind=rec["kind"], name=rec["name"], ref=rec.get("pin") or rec.get("branch"))
    return {"ok": True, "kind": rec["kind"], "name": rec["name"], **{k: rec[k] for k in ("pin", "branch") if k in rec}}


def cmd_remove(home, args):
    packages = home.load()
    rec = tracked(packages, args)
    if "ok" in rec:
        return rec
    if rec["kind"] == "mod":
        users = home.users(rec["name"])
        if users and not args.force:
            return {"ok": False, "reason": f"layouts still use it: {', '.join(users)} (edit them, or --force)"}
    p = home.path(rec["kind"], rec["name"])
    backup = os.path.join(home.data, "removed", f"{rec['kind']}-{rec['name']}-{time.strftime('%Y%m%d-%H%M%S')}")
    os.makedirs(os.path.dirname(backup), exist_ok=True)
    if os.path.exists(p):
        shutil.move(p, backup)
    keys = home.keys()
    unbound = []
    for k in rec.get("keys", []):
        if keys.get(k["section"], {}).get(k["key"]) == k["action"]:
            del keys[k["section"]][k["key"]]
            unbound.append(k)
    if unbound:
        home.save_keys(keys)
    del packages[f"{rec['kind']}:{rec['name']}"]
    home.save(packages)
    home.log("remove", kind=rec["kind"], name=rec["name"], source=rec["source"], kept_in=backup)
    return {"ok": True, "kind": rec["kind"], "name": rec["name"], "moved_to": backup, "keys_unbound": unbound}


# ---------------------------------------------------------------- output

KIND_TITLE = {"mod": "Mods (pieces of the window: panels, dialogs, tabs, status-bar blocks)",
              "layout": "Layouts (whole-window arrangements you switch between)"}


def show(command, result):
    s = lambda c: c[:7] if c else "?"  # noqa: E731
    if command == "list":
        for kind in ("mod", "layout"):
            rows = [i for i in result["items"] if i["kind"] == kind]
            print(KIND_TITLE[kind])
            for i in rows:
                st = i["status"]
                if st in ("tracked", "modified"):
                    extra = f"{i['source']} @ {s(i['commit'])}"
                    if st == "modified":
                        extra += f"  modified: {', '.join(i['modified'])}"
                    if i.get("edited"):
                        extra += f"  edited since: {', '.join(i['edited'])}"
                elif st in ("clone", "personal"):
                    c = i["cloned_from"]
                    extra = f"clone of {'Herdr' if st == 'clone' else 'your'} {c.get('name')} ({c.get('version')}): never updated"
                elif st == "untracked":
                    extra = "not tracked: pkg.py adopt " + i["name"]
                else:
                    extra = "in packages.json but not installed"
                print(f"  {i['name']:<20} {st:<10} {extra}")
            if not rows:
                print("  (none)")
            print()
    elif command == "adopt":
        for a in result["adopted"]:
            m = f"  modified: {', '.join(a['modified'])}" if a["modified"] else ""
            print(f"✅ {a['kind']} {a['name']}: {a['source']} @ {s(a['commit'])} ({a['date']}){m}")
        for a in result["skipped"]:
            print(f"➖ {a['kind']} {a['name']}: {a['reason']}")
        for a in result["untracked"]:
            print(f"❔ {a['kind']} {a['name']}: {a['reason']}")
        print(f"\n{len(result['adopted'])} adopted{' (dry run, not saved)' if result['dry_run'] else ''}; {result['github_calls']} GitHub calls")
    elif command == "outdated":
        n = 0
        for i in result["items"]:
            if i["status"] == "error":
                print(f"❓ {i['kind']} {i['name']}: {i['reason']}")
            elif i["status"] == "current":
                print(f"✅ {i['kind']} {i['name']}: up to date ({s(i['installed'])}){' on ' + i['branch'] if i.get('branch') else ''}")
            elif i["status"] == "pinned":
                print(f"📌 {i['kind']} {i['name']}: pinned to {s(i['pin'])}")
            else:
                n += 1
                print(f"⬆️  {i['kind']} {i['name']}: {s(i['installed'])} → {s(i['latest'])} ({i['date']}) {i['subject']}")
                print(f"     https://github.com/{i['source']}/compare/{s(i['installed'])}...{s(i['latest'])}")
                if i["modified"]:
                    print(f"     modified here: {', '.join(i['modified'])} (an update merges your changes)")
                if i["status"] == "conflict":
                    print(f"⚠️  last update conflicted in {', '.join(i['conflicts'])}: {i['conflicts_dir']}")
        print(f"\n{n} update(s)")
    elif command == "update":
        for i in result["items"]:
            st = i["status"]
            head = f"{i['kind']} {i['name']}"
            if st == "current":
                print(f"✅ {head}: up to date")
            elif st == "pinned":
                print(f"📌 {head}: pinned (pkg.py unpin {i['name']} to follow upstream)")
            elif st == "updated" or st == "would update":
                m = f"; merged your changes into {', '.join(i['merged'])}" if i["merged"] else ""
                print(f"⬆️  {head}: {st} {s(i['from'])} → {s(i['to'])} ({i['date']}) {i['subject']}{m}")
            elif st == "conflict":
                print(f"⚠️  {head}: not updated, your changes conflict with upstream in {', '.join(i['conflicts'])}")
                print(f"     merged files with conflict markers: {i['conflicts_dir']}")
            else:
                print(f"❌ {head}: {st}: {i.get('reason', '')}")
    elif command == "install":
        rv = result.get("review")
        if rv:
            print(f"{rv['source']}{'/' + rv['subdir'] if rv['subdir'] else ''} @ {s(rv['commit'])}")
            if rv.get("renamed"):
                print(f"  mod {rv['renamed'][0]} installs as {rv['renamed'][1]}")
            for m in rv["mods"]:
                print(f"  mod {m['name']}: {len(m['files'])} files")
                for label, files in sorted(m["risks"].items()):
                    print(f"    {label}: {', '.join(files)}")
            for lay in rv["layouts"]:
                print(f"  layout {lay['name']}")
            for k in rv["keys"]:
                t = f" (taken by {k['taken_by']}: won't be bound)" if k["taken_by"] else ""
                print(f"  key {k['key']} → {k['action']}{t}")
            if not rv["has_recipe"]:
                print("  no RECIPE.md")
        if not result["ok"]:
            print(f"❌ {result['reason']}")
        elif result.get("installed"):
            print("✅ installed: " + ", ".join(f"{i['kind']} {i['name']}" for i in result["items"]))
        else:
            print(f"→ {result['next']}")
    elif command == "browse":
        for r in result["packages"]:
            where = r["repo"] + ("/" + r["subdir"] if r["subdir"] else "")
            what = "; ".join(x for x in [("mods: " + ", ".join(r["mods"])) if r["mods"] else "",
                                         ("layouts: " + ", ".join(r["layouts"])) if r["layouts"] else ""] if x)
            mark = " ✓" if r["installed"] else ""
            print(f"★{r['stars']:<4} {where}{mark}\n       {what}")
    elif command in ("pin", "unpin"):
        ref = result.get("pin") or result.get("branch")
        print(f"✅ {result['kind']} {result['name']}: " + ("pinned to " + ref if result.get("pin") else
              "follows " + (ref or "the default branch")) if result["ok"] else f"❌ {result['reason']}")
    elif command == "remove":
        if result["ok"]:
            print(f"✅ removed {result['kind']} {result['name']} (kept a copy in {result['moved_to']})")
        else:
            print(f"❌ {result['reason']}")


def main(argv=None, home=None, gh=None):
    ap = argparse.ArgumentParser(prog="pkg.py", description="Herdr app mods and layouts, like `herdr plugin` for the TUI.")
    ap.add_argument("--json", action="store_true")
    sub = ap.add_subparsers(dest="command", required=True)
    sub.add_parser("list").add_argument("--cached", type=int, metavar="SECONDS",
                                        help="include a recent upstream check in JSON without going online")
    sub.add_parser("rescan").add_argument("names", nargs="*")
    for action in ("diff", "restore"):
        parser = sub.add_parser(action)
        parser.add_argument("name")
        parser.add_argument("--kind", choices=["mod", "layout"])
        if action == "restore":
            parser.add_argument("--yes", action="store_true")
            parser.add_argument("--expect")
    a = sub.add_parser("adopt")
    a.add_argument("names", nargs="*")
    a.add_argument("--import", dest="import_file")
    a.add_argument("--from", dest="source")
    a.add_argument("--dry-run", action="store_true")
    o = sub.add_parser("outdated")
    o.add_argument("--cached", type=int, metavar="SECONDS")
    o.add_argument("--progress", metavar="ID", help="publish this run's progress to data/pkg/check-progress.json")
    u = sub.add_parser("update")
    u.add_argument("names", nargs="*")
    u.add_argument("--target", action="append", metavar="KIND:NAME", help="exact package to update (repeatable)")
    u.add_argument("--progress", metavar="ID", help="publish this run's progress to data/pkg/update-progress.json")
    u.add_argument("--dry-run", action="store_true")
    i = sub.add_parser("install")
    i.add_argument("source")
    i.add_argument("--ref")
    i.add_argument("--yes", "-y", action="store_true")
    i.add_argument("--as", dest="as_name", metavar="NAME")
    b = sub.add_parser("browse")
    b.add_argument("query", nargs="?")
    b.add_argument("--stale", action="store_true", help="use the last index whatever its age (the dialog refreshes it after)")
    r = sub.add_parser("remove")
    r.add_argument("name")
    r.add_argument("--kind", choices=["mod", "layout"])
    r.add_argument("--force", action="store_true")
    for c in ("pin", "unpin"):
        p = sub.add_parser(c)
        p.add_argument("name")
        if c == "pin":
            p.add_argument("ref", nargs="?")
        p.add_argument("--kind", choices=["mod", "layout"])
    args = ap.parse_args(argv)
    home = home or Home()
    if args.command == "update" and args.target and args.names:
        ap.error("use --target or positional package names, not both")
    if args.command == "adopt" and args.source and len(args.names) != 1:
        ap.error("--from needs exactly one NAME")
    gh = gh or GitHub(os.path.join(home.data, "cache"))
    if args.command in ("diff", "restore", "rescan"):
        try:
            result = rescan(home, gh, args) if args.command == "rescan" else changes(home, gh, args)
        except (LookupError, OSError, ValueError) as exc:
            result = {"ok": False, "reason": str(exc)}
        if args.json:
            print(json.dumps(result))
        elif "reason" in result:
            print(result["reason"], file=sys.stderr)
        elif args.command == "diff":
            print(result["diff"] or "No changes.")
        elif args.command == "restore":
            print(f"Restored {len(result['files'])} files at {result['commit'][:7]}.")
        else:
            for row in result["items"]:
                print(row["kind"], row["name"], row.get("reason") or ", ".join(row["modified"]) or "clean")
        return 0 if result["ok"] else 1
    commands = {"list": lambda: cmd_list(home, args), "adopt": lambda: cmd_adopt(home, args, gh),
                "outdated": lambda: cmd_outdated(home, args, gh), "update": lambda: cmd_update(home, args, gh),
                "install": lambda: cmd_install(home, args, gh), "remove": lambda: cmd_remove(home, args),
                "browse": lambda: cmd_browse(home, args, gh), "pin": lambda: cmd_pin(home, args, gh),
                "unpin": lambda: cmd_pin(home, args, gh)}
    try:
        result = commands[args.command]()
    except (OSError, ValueError) as exc:
        if args.json:
            print(json.dumps({"ok": False, "reason": str(exc)}))
        else:
            print(str(exc), file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(errors="replace")  # the emoji, piped on a Windows code page
        show(args.command, result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
