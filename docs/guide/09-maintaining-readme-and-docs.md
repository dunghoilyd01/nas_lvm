# Page 9 — Guide for Updating `README.md` & Project Documentation

[← Page 8: Troubleshooting & Recovery](08-troubleshooting-and-recovery.md) · [Home](../../README.md) · **Page 9: Maintaining README.md & Docs**

---

`nas_updater` evolves quickly across storage provisioning, Cockpit UI tabs, client redirect scripts, Windows VM updaters, and AI triage. This page is your playbook for **keeping `README.md`, `.env.example`, and `docs/guide/` accurate and synchronized** whenever you add features or change defaults.

---

## 1. Documentation Layering Strategy

Avoid dumping every detail directly into `README.md`. Instead, keep each documentation layer focused on one clear job:

| File / Folder | Audience & Role | Target Length |
| :--- | :--- | :--- |
| [`README.md`](../../README.md) | **Repository Home & Quick Start.** High-level architecture, feature overview, prerequisites, 5-minute install steps, essential CLI cheat sheet, defaults summary, and the **Handbook Index** table linking into `docs/guide/`. | ~160–260 lines (scannable in 2 minutes) |
| [`docs/guide/01..09-*.md`](01-architecture-and-planning.md) | **The Multi-Page Human Handbook.** Deep, step-by-step explanations, diagrams, screenshots/templates, gotchas, and copy-paste scripts from blank disks to running PCs and custom VM updaters. | As long as needed; split by topic |
| `docs/*.md` *(outside `guide/`)* | **Engineering Investigations & Design RFCs** (e.g., `pgr-slow-update-ntfs.md`, `wuwa-voice-packs-option-c.md`). Preserve historical benchmarks and technical findings. | Standalone memos |
| `steamcmd/README.md`, `hoyo_sophon/README.md`, `dev/README.md` | **Submodule & Developer Docs.** Standalone usage for SteamCMD, HoYoPlay Sophon, and remote NAS development/testing workflows (`dev/nas`). | Focused per subsystem |
| [`.env.example`](../../.env.example) | **Authoritative `.env` Template.** Every user-facing environment override with its exact current code default and a 1–2 line explanation. | Synced 1:1 with code |

---

## 2. `README.md` Structure Blueprint

Whenever you update `README.md`, preserve this clean top-to-bottom structure so new users and returning operators immediately find what they need:

1. **Title & One-Sentence Value Proposition** — What `nas_updater` automates and what stack it runs on.
2. **Quick Install & Getting Started (Right at the Top!)** — Numbered 6-step fast-path (packages, clone & `.env`, Cockpit + storage/iSCSI, SteamCMD & HoYoPlay Sophon, split timers & watcher, connecting gaming PCs) so visitors can start immediately without scrolling.
3. **Documentation Map (Multi-Page Handbook Table)** — Links to Pages `01` through `09` in `docs/guide/` plus submodule READMEs.
4. **Architecture / How It Works** — Bullet summary of the core subsystems (Linux host updaters, Windows VM updater, thin-clone refresh + disconnect watcher, Smart Auto-Merge & Clone Changes, Windows Junction <-> Linux Symlink Swapper, optional AI Mode, Storage & Disk Management, Cockpit WebUI + Cockpit-Incus).
5. **Common Commands (Usage)** — Short, copy-pasteable command blocks grouped by task (`manage_games.py`, `update_all_games.py`, `clone_serving.py` / `refresh_clones.py`, `maintenance_mount.py`, `merge_clone_changes.py`, `win_redirects.py`, `ai_advisor.py`, `install_schedule.sh` / `install_watcher.sh`).
6. **Defaults & Configuration Overrides** — Compact table of default names, env vars, and precedence order (`CLI flags -> shell env / /etc/default/* -> .env -> auto-detect`).

---

## 3. Code-Change → Docs-Update Matrix

Use this checklist before opening a PR or committing a feature change:

| What Changed in Code? | Files You MUST Update |
| :--- | :--- |
| **New or changed `.env` variable or default value** (in `nas_common.py`, `ai_advisor.py`, `merge_clone_changes.py`, `maintenance_mount.py`, `win_redirects.py`) | 1. `.env.example`<br>2. `README.md` (Defaults & Overrides)<br>3. `docs/guide/01-architecture-and-planning.md` (Defaults checklist) & the relevant feature page |
| **New CLI script, subcommand, or flag** | 1. `README.md` (Usage section, if core operator command)<br>2. Relevant page in `docs/guide/` |
| **New Cockpit tab or major UI panel** (`cockpit/index.html`, `cockpit/app.js`, `cockpit/nas_cockpit_api.py`, `cockpit-incus/`) | 1. `README.md` (Cockpit summary / tab count)<br>2. `docs/guide/03-game-updaters-and-automation.md` (Tour of All Tabs table)<br>3. Feature page (e.g., Page 2 for Storage, Page 7 for AI/Clone Changes) |
| **New Windows VM game updater or COM1 protocol change** (`fco/`, `update_all_games.py`, `discover_vm_games()`) | 1. `README.md` (How It Works & Usage)<br>2. `docs/guide/04-windows-vm-setup-incus.md`<br>3. `docs/guide/05-writing-vm-game-update-scripts.md` |
| **Schedule / systemd unit / watcher timing change** (`install_schedule.sh`, `install_watcher.sh`, `watch_clones.py`) | 1. `README.md` (Schedule, Watcher & Logs)<br>2. `docs/guide/03-game-updaters-and-automation.md`<br>3. `docs/guide/08-troubleshooting-and-recovery.md` (Systemd Units table) |
| **Client setup or redirect change** (`client/*`, `win_redirects.py`) | 1. `README.md` (Client Setup / Redirects note)<br>2. `docs/guide/06-client-pc-setup-windows-and-linux.md` |
| **AI Mode model, context/batch/guard default, or mode behavior** (`ai_advisor.py`) | 1. `.env.example`<br>2. `README.md` (AI Mode summary)<br>3. `docs/guide/07-clone-changes-ai-mode-and-operations.md` |
| **New storage feature or required OS package** (`storage_manager.py`) | 1. `README.md` (Prerequisites)<br>2. `docs/guide/02-linux-nas-os-and-storage-setup.md`<br>3. `docs/guide/07-clone-changes-ai-mode-and-operations.md` |
| **New doc page added under `docs/guide/`** | 1. Add link in `README.md` Documentation Map<br>2. Update `← Prev` / `Next →` navigation bars on adjacent pages |

---

## 4. Automated Drift-Check & Verification Workflow

Before committing updates to `README.md` or `docs/guide/`, run these three quick verification checks from the repository root:

### 4.1 Verify Code Defaults Against `.env.example` & Docs

Run this Python snippet to dump the live defaults straight from the source modules and compare them against `.env.example` and `README.md`:

```bash
python3 -c '
import nas_common as nc, ai_advisor as aia, merge_clone_changes as mcc, maintenance_mount as mm, watch_clones as wc

print("=== nas_common defaults ===")
for k in ["DEFAULT_VG", "DEFAULT_MASTER_LV", "DEFAULT_THINPOOL_LV", "DEFAULT_CLONES",
          "DEFAULT_MOUNT_DIR", "DEFAULT_HOYO_SUBDIR", "DEFAULT_STEAM_SUBDIR",
          "DEFAULT_VM_NAME", "DEFAULT_UPDATE_TIMES", "DEFAULT_UPDATE_INTERVAL_MIN",
          "DEFAULT_DISCONNECT_DEBOUNCE_SEC", "DEFAULT_MAX_POOL_DATA_PCT", "DEFAULT_MAX_POOL_META_PCT"]:
    print(f"  {k} = {getattr(nc, k)!r}")

print("=== ai_advisor defaults ===")
for k in ["DEFAULT_AI_MODEL", "DEFAULT_KEEP_ALIVE", "DEFAULT_NUM_CTX", "DEFAULT_NUM_THREAD",
          "DEFAULT_NUM_BATCH", "DEFAULT_NUM_PREDICT", "DEFAULT_LLM_TIMEOUT_SEC",
          "DEFAULT_AI_SCHEDULE_TIMES", "DEFAULT_VM_SCHEDULE_GUARD_MINUTES", "DEFAULT_MIN_CONFIDENCE"]:
    print(f"  {k} = {getattr(aia, k)!r}")

print("=== merge / maintenance / watcher defaults ===")
print(f"  DEFAULT_HOLD_MINUTES = {mcc.DEFAULT_HOLD_MINUTES}")
print(f"  DEFAULT_MAX_REPORT_FILES = {mcc.DEFAULT_MAX_REPORT_FILES}")
print(f"  DEFAULT_STATE_DIR = {mcc.DEFAULT_STATE_DIR}")
print(f"  DEFAULT_CLONE_MOUNT_ROOT = {mm.DEFAULT_CLONE_MOUNT_ROOT}")
print(f"  DEFAULT_POLL_INTERVAL = {wc.DEFAULT_POLL_INTERVAL}")
print(f"  DEFAULT_LOCK_RETRY_SEC = {wc.DEFAULT_LOCK_RETRY_SEC}")
'
```

### 4.2 Verify Every Relative Markdown Link Works

Check that no link inside `README.md` or `docs/guide/*.md` points to a missing (or gitignored) file:

```bash
python3 -c '
import pathlib, re, sys

md_files = [pathlib.Path("README.md"), *sorted(pathlib.Path("docs/guide").glob("*.md"))]
broken = []
for f in md_files:
    text = f.read_text(encoding="utf-8")
    for m in re.finditer(r"\[[^\]]+\]\(([^)#]+)(?:#[^)]*)?\)", text):
        target = m.group(1).strip()
        if target.startswith(("http://", "https://", "mailto:")):
            continue
        resolved = (f.parent / target).resolve()
        if not resolved.exists():
            broken.append((str(f), target))
if broken:
    for src, dst in broken:
        print(f"BROKEN LINK in {src}: {dst}")
    sys.exit(1)
print(f"OK: verified links across {len(md_files)} markdown files.")
'
```

### 4.3 Run the Repository Test Suite

Ensure no code or configuration edits accidentally broke tests:

```bash
python3 -m unittest discover -s . -p 'test_*.py'
```

---

## 5. Style Rules for Clear Human Documentation

1. **Always show the exact command, expected result, and safety precondition** (especially anything touching `lv_game_master`, `tiny10`, `wipefs`, or `powercfg /h off`).
2. **Never hardcode personal usernames, private passwords, Steam keys, or production SSH keys** — use neutral placeholders (`nasuser`, `192.168.1.200`, `iqn.2026-01.lan.nas-host:game-pc1`, `<your_steam_username>`).
3. **Document `why`, not only `what`** — for example, explaining *why* `powercfg /h off` is mandatory or *why* `ext4` staging avoids NTFS directory scan stalls saves hours of debugging later.
4. **Update dates/counts carefully** — if you add a 10th Cockpit tab or a 4th timer unit, grep the docs (`grep -rn "9-tab\|9 tabs" README.md docs/guide/`) so counts stay consistent everywhere. *(Note: local `GUIDE.md` is in `.gitignore`, so keep all public GitHub links strictly between tracked files like `README.md` and `docs/guide/*.md`.)*

---

[← Page 8: Troubleshooting & Recovery](08-troubleshooting-and-recovery.md) · [Home](../../README.md) · **Page 9: Maintaining README.md & Docs**
