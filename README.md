# herdr-pkg

Install, update and remove [Herdr desktop](https://herdr.dev) mods and layouts. Pick up packages you installed by hand, see what you changed and keep those edits when you update.

![Installed packages grouped by Mods and Layouts. Modified rows have a Diff button next to Repo and Remove.](preview.png)

## Mods and layouts

A **mod** adds a piece of the window, such as a file editor, a dialog or a status bar. A **layout** arranges those pieces. Switch layouts with **Ctrl+Shift+L**.

One GitHub repository can contain both. The Installed tab lists them separately so you can see, for example, whether you changed the Office mod, the Office layout or both.

## Install

You need Herdr desktop, Python 3.8+ and Git. On Windows, use `py -3` or `python` in place of `python3`. Signing in with [GitHub CLI](https://cli.github.com/) or setting `GITHUB_TOKEN` helps avoid anonymous API limits.

```sh
git clone https://github.com/HRXWEB/herdr-pkg
cd herdr-pkg
python3 scripts/install.py
```

Open **Packages** with **Alt+Shift+P**. If that shortcut is taken, the installer leaves it alone. Bind another key to `mod.open:pkg` in `keys.json`.

The installer copies `mods/pkg` into your Herdr home and looks for the repositories behind your existing mods and layouts. It runs `herdr-app check` first when available.

| Installer option | Effect |
| --- | --- |
| `--no-adopt` | Skip matching existing packages during installation. |
| `--bar LAYOUT` | Add an update counter beside `workspace-status` in a custom layout after installation. Clone a built-in layout first. |
| `--update` | Refresh the manager from the current checkout. |
| `--uninstall` | Remove the manager, shortcut and status blocks. Keep the records in `data/pkg/`. |

## Use it

### Installed

Each tracked row shows the source repository, recorded commit and status. **Repo** opens the source on GitHub. For an untracked package, choose **Adopt** to look for a matching repository. Personal copies and clones of built-in packages stay under your control.

| Action | When to use it |
| --- | --- |
| **Refresh** | Check GitHub now, even if the last check is recent. |
| **Rescan** | Recalculate local changes against the same commits after changing ignore rules or upgrading from older records. |
| **Update** | Merge an upstream version into your copy. **Update all** handles the packages counted on the button. Existing conflicts stay on **Retry**. |
| **Diff** | Inspect the changes between the recorded commit and your local files. |
| **Remove** | Click twice to confirm. A copy stays in `data/pkg/removed/`. |

Opening Packages reads your installed files and reuses an upstream check for up to 10 minutes. During a check, **Checking 12/51 · mod stats** shows the current package. Each row gets its result as the check advances. You can close Packages and reopen it to follow the same check.

During an update, the buttons dim and the dialog shows the current package, for example **Updating 2/5 · mod stats**. Closing Packages leaves the update running. Reopen it to see progress. Herdr sends one notification when the batch finishes.

Successful rows lose their update buttons immediately. Failures and conflicts keep their actions. The dialog uses the command results directly. Choose **Refresh** for a new upstream check.

### Review and restore local changes

In the example below, the Power Tools layout has one extra link handler. The added line puts `html-browser-links` ahead of `editor-links`. Choose **Back** to keep it. An update will try to merge the change.

![Diff for the Power Tools layout showing the added html-browser-links entry and the Restore button.](diff.png)

**Restore** returns the package to the recorded commit. Review every page before confirming. Restore replaces edited files, brings back deleted files and removes listed local additions across **all pages**. Ignored files stay in place. The previous copy goes to `data/pkg/backup/`.

If files change after you open the preview, reopen **Diff** before confirming. Binary files and files over 512 KiB get a summary.

### Browse and install

Search [community mods](https://herdr.dev/mods) and [layouts](https://herdr.dev/layouts) by name or description. **Review** lists the files, key bindings, shortcut conflicts and code that may run programs, access the network or write files. The scan uses text matching and can miss behavior. Review the source before installing.

An existing package with the same name blocks installation. If a repository offers a single mod, you can review it under another name. Updates remember that name and adjust the mod's internal paths, layout references and key bindings.

## Command line

```sh
P=~/.config/herdr-app/mods/pkg/pkg.py
python3 "$P" list
python3 "$P" outdated
python3 "$P" diff herdr-powertools --kind layout
```

Use `--kind mod` or `--kind layout` to distinguish packages with the same name on commands that accept it. For machine-readable output, put `--json` **before** the command, as in `python3 "$P" --json list`.

| Command | What it does |
| --- | --- |
| `browse [QUERY]` | Search the package index. |
| `install OWNER/REPO[/FOLDER] [--ref REF] [--as NAME]` | Preview the installation. Add `--yes` to install. |
| `adopt [NAME...] [--from OWNER/REPO]` | Match existing packages. Use `--from` with one name to specify a repository. |
| `list [--cached SECONDS]` | Show local status. With `--cached`, include a recent upstream result in JSON without using the network. |
| `outdated [--cached SECONDS] [--progress ID]` | Check for upstream changes, optionally reusing a recent result or publishing progress to `data/pkg/check-progress.json`. |
| `rescan [NAME...]` | Refresh recorded file hashes without changing versions. |
| `diff NAME [--kind KIND]` | Print a unified diff against the recorded commit. |
| `restore NAME [--kind KIND] --yes` | Back up the package and discard its local changes. |
| `update [NAME...] [--dry-run]` | Update selected packages or all tracked packages. Use `--dry-run` to preview. |
| `pin NAME [REF] [--kind KIND]` | Pin a commit or tag, follow a branch, or keep the installed commit if no ref is given. |
| `unpin NAME [--kind KIND]` | Follow the default branch again. |
| `remove NAME [--kind KIND]` | Move a tracked package to `data/pkg/removed/`. |

To select exact targets, use `update --target mod:stats --target layout:board`. The dialog also passes `--progress ID` to publish the current target and completed results in `data/pkg/update-progress.json`. Only one update can run at a time per Herdr home.

## Ignore generated files

For a personal rule, create `~/.config/herdr-app/pkg-ignore.json`. In this example, all mods ignore local log files and only the `example` mod ignores its helper executable.

```json
{
  "*": ["*.log"],
  "example": ["bin/local-tool"]
}
```

herdr-pkg combines three sources of rules, all relative to your Herdr home.

| File | Scope |
| --- | --- |
| `mods/pkg/default-ignore.json` | Bundled rules for the Branch PR and Branch Issue helpers and Skillshare update backups. |
| `mods/<name>/ignore.json` | A single mod's patterns, written as a JSON array such as `["build/", "*.log"]`. |
| `pkg-ignore.json` | Optional user rules for all mods or individual names. |

Patterns match case-sensitive paths relative to the mod directory. A trailing slash covers the whole directory tree. `*` can span slashes. The manager reads these files directly and does not fetch upstream `.gitignore` files.

**Only local additions can be ignored.** A locally added `ignore.json` is itself ignored. If the repository ships that file, edits to it remain visible. An upstream addition that collides with an ignored local file still goes through conflict detection.

A layout tracks only `layouts/<name>.json`. Neighboring images and backups are outside the comparison. Each mod the layout uses has its own rules.

## How it works

### Adoption and updates

Adopt compares Git blob hashes with the history of matching packages. If there is no exact match, it chooses the commit with the most matching files, using matching lines to break ties. The remaining differences appear as **modified**.

Updates compare the recorded commit, your copy and the incoming version. Files changed on one side take that side's changes. When both sides edit the same file, herdr-pkg uses `git merge-file`. If another installer already moved your copy to an exact upstream version, the manager can recognize that commit before merging.

On conflict, your installed copy stays in place. Inspect the files in `data/pkg/conflicts/<name>/`, resolve the changes in your working copy and choose **Retry**. The manager stages mod updates under `data/pkg/stage/`, checks them with `herdr-app check` when available and copies them into the existing folder so Herdr can reload them.

The optional status block shows **↑ N** for pending updates and turns red on conflicts. It reuses the last check for up to a day. Click it to open Packages.

### Sync with dotfiles

Track `data/pkg/packages.json` alongside your mods, layouts, key bindings and optional ignore rules. The registry stores repository names, paths, commits, hashes and assigned keys. It lets another machine display **Repo** and compare local files without repeating adoption. Review private repository names before publishing your dotfiles.

Keep the rest of `data/pkg/` local, including caches, backups, logs and conflict state. If your Herdr directory already ignores `/data/*`, add these lines after that rule in its `.gitignore`:

```gitignore
!/data/pkg/
/data/pkg/*
!/data/pkg/packages.json
```

The installed list works offline. Fetching uncached upstream files and checking for new versions require GitHub access.

## Development

```sh
python3 -m unittest discover -s tests
node --test tests/dialog.test.mjs
herdr-app check mods/pkg
```

The Python tests use temporary Git repositories. The dialog tests use Node.js 22.15+ with a simulated Herdr environment. [pkg.py](mods/pkg/pkg.py) implements the CLI. [main.js](mods/pkg/main.js) runs it with `--json` and renders the dialog. See [RECIPE.md](RECIPE.md) for the package structure.

## Credits

The risk scan and finding packages in a repo follow [herdr-app-mod-manager](https://github.com/jacksonpires/herdr-app-mod-manager) (speardragon, Jackson Pires; MIT). The command set follows the Herdr TUI's `herdr plugin`.

## License

MIT. See [LICENSE](LICENSE).
