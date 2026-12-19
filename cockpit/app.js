/* global cockpit, NasUpdaterHelpers */
(function () {
    "use strict";

    const H = window.NasUpdaterHelpers;

    const DEFAULT_CONFIG = {
        apiScript: "/usr/share/cockpit/nas-game-updater/nas_cockpit_api.py",
        pythonBin: "/usr/bin/python3",
    };

    const JOURNAL_UNITS = [
        "nas-game-updater-vm.service",
        "nas-game-updater-steam.service",
        "nas-game-updater-hoyo.service",
        "nas-game-updater-manual.service",
        "nas-game-manager-manual.service",
        "nas-clone-refresh-manual.service",
        "nas-clone-changes-manual.service",
        "nas-clone-watcher.service",
        "nas-game-updater.service",
    ];

    const MAX_CONSOLE_CHARS = 400000;
    const STEAM_DLC_CACHE_TTL_MS = 180000;
    const STEAM_BRANCH_CACHE_TTL_MS = 180000;

    const state = {
        config: Object.assign({}, DEFAULT_CONFIG),
        activeTab: "clones",
        adminAllowed: false,
        status: null,
        statusInFlight: null,
        pollTimer: null,
        busyAction: false,

        scheduleDirty: {
            vm: false,
            steam: false,
            hoyo: false,
            options: false,
        },
        scheduleFormTimes: ["04:00", "06:00", "08:00"],
        scheduleFormIntervals: {
            steam: 10,
            hoyo: 10,
        },
        scheduleFormAutoRefresh: true,

        watcherDirty: false,
        watcherCardDirty: false,
        watcherCardDelayUnit: "sec",
        watchDelayUnit: "sec",
        watchPollUnit: "sec",
        watchRetryUnit: "sec",

        logFiles: [],
        journalStream: null,
        streamUnit: null,
        confirmCallback: null,

        gamesScanning: false,
        gamesScannedOnce: false,
        gamesStale: false,
        gamesLastScannedIso: null,
        gamesCatalogWarning: "",
        refreshClonesAfterOp: true,
        steamGames: [],
        steamBrowseItems: [],
        steamBrowseTotal: 0,
        steamBrowseStart: 0,
        steamBrowseCount: 25,
        steamBrowseHasMore: false,
        steamBrowsing: false,
        steamBrowseLoaded: false,
        steamBrowseError: "",
        steamBrowseReqId: 0,
        steamDlcModalOpen: false,
        steamDlcLoading: false,
        steamDlcReqId: 0,
        steamDlcParentAppid: null,
        steamDlcParentName: "",
        steamDlcBranch: "public",
        steamDlcParentInstalled: false,
        steamDlcInstalledIds: [],
        steamDlcData: null,
        steamDlcError: "",
        steamDlcSelectedIds: [],
        steamDlcCache: Object.create(null),
        steamBranchCache: Object.create(null),
        steamInstallBranchData: null,
        steamInstallBranchAppid: "",
        steamInstallBranchLoading: false,
        steamInstallBranchError: "",
        steamInstallBranchReqId: 0,
        steamInstallBranchDebounce: 0,
        steamModifyApp: null,
        steamModifyBranchData: null,
        steamModifyBranchLoading: false,
        steamModifyBranchError: "",
        steamModifyBranchReqId: 0,
        hoyoGames: [],
        hoyoCatalogLoaded: false,
        hoyoLoadingCatalog: false,
        hoyoModalBiz: null,
        hoyoModalName: "",
        hoyoModalSupportsVoice: true,
        hoyoModalInstalled: false,
        vmLogLoading: false,
        vmLogLoaded: false,
        vmLogReqId: 0,
        prevManagerRunning: false,
        prevUpdaterRunning: false,
        cancelInFlight: false,
        cloneChangesReports: Object.create(null),
        cloneChangesFetching: Object.create(null),
        cloneChangesSelected: Object.create(null),
        cloneChangesCollapsed: Object.create(null),
        cloneChangesStates: [],
        cloneChangesBusy: false,
        cloneWhitelistDraft: [],
        cloneWhitelistStamp: null,
        cloneWhitelistSource: "default",
        cloneWhitelistLoaded: false,
        storageData: null,
        storageLoading: false,
        storageLoadedOnce: false,
        storagePathsDirty: false,
        addCloneCustomIqn: false,
        addCloneCustomBackstore: false,
        removeCloneTarget: null,
        editIqnTarget: null,
    };

    const dom = {};

    function $(id) {
        return document.getElementById(id);
    }

    function cacheDom() {
        const ids = [
            "hdr-timezone", "hdr-last-updated", "hdr-lock-badge", "hdr-lock-text",
            "btn-hdr-force-update", "btn-hdr-force-refresh", "btn-hdr-reload",
            "banner-admin", "banner-warnings", "banner-warnings-text",
            "banner-active-job", "banner-active-job-title", "banner-active-job-text",
            "btn-cancel-active-job", "btn-jump-logs",
            "banner-active-job-progress", "banner-active-job-pct", "banner-active-job-detail",
            "banner-active-job-io",
            "tab-clones", "tab-steam", "tab-hoyo", "tab-vm", "tab-updates", "tab-settings",
            "panel-clones", "panel-steam", "panel-hoyo", "panel-vm", "panel-updates", "panel-settings",
            "tab-clone-changes", "panel-clone-changes", "clone-changes-sections",
            "clone-changes-notice", "btn-clone-changes-reload",
            "clone-whitelist-list", "clone-whitelist-source", "clone-whitelist-input",
            "btn-clone-whitelist-add", "btn-clone-whitelist-save",
            "btn-clone-whitelist-reset", "clone-whitelist-msg",
            "steam-master-badge", "steam-iscsi-badge", "steam-toggle-master-expose",
            "steam-last-scanned", "steam-refresh-clones",
            "btn-steam-scan", "btn-steam-update-all", "steam-status-notice",
            "steam-count-badge", "steam-installed-tbody",
            "steam-install-appid", "btn-steam-load-branches",
            "steam-install-branch-select", "steam-install-branch-info",
            "steam-install-custom-branch-row", "steam-install-branch",
            "steam-install-password-row", "steam-install-beta-password",
            "steam-install-language-row", "steam-install-language", "steam-install-language-hint",
            "steam-install-validate", "btn-steam-install", "btn-steam-check-dlcs",
            "steam-browse-count-badge", "steam-browse-query", "steam-browse-tag",
            "steam-browse-sort", "steam-browse-free-only", "btn-steam-browse",
            "steam-browse-tbody", "steam-browse-page-info",
            "btn-steam-browse-prev", "btn-steam-browse-next",
            "steam-dlc-modal", "steam-dlc-modal-title", "steam-dlc-modal-summary",
            "steam-dlc-warning", "steam-dlc-show-paid",
            "btn-steam-dlc-select-all", "btn-steam-dlc-clear",
            "steam-dlc-list", "steam-dlc-selection-summary",
            "btn-steam-dlc-cancel", "btn-steam-dlc-install",
            "steam-modify-modal", "steam-modify-modal-title", "steam-modify-modal-summary",
            "steam-modify-branch-select", "btn-steam-modify-reload-branches",
            "steam-modify-branch-info", "steam-modify-custom-branch-row",
            "steam-modify-branch", "steam-modify-password-row",
            "steam-modify-beta-password", "steam-modify-extra-dlcs",
            "steam-modify-language-row", "steam-modify-language", "steam-modify-language-hint",
            "steam-modify-validate", "btn-steam-modify-cancel", "btn-steam-modify-ok",
            "hoyo-master-badge", "hoyo-iscsi-badge", "hoyo-toggle-master-expose",
            "hoyo-last-scanned", "hoyo-refresh-clones",
            "btn-hoyo-scan", "btn-hoyo-update-all", "hoyo-status-notice",
            "hoyo-region-select", "btn-hoyo-reload-catalog", "hoyo-games-tbody",
            "hoyo-direct-biz", "btn-hoyo-direct-install",
            "hoyo-install-modal", "hoyo-modal-title", "hoyo-modal-summary",
            "hoyo-voice-fieldset", "hoyo-voice-ja-jp", "hoyo-voice-en-us",
            "hoyo-voice-zh-cn", "hoyo-voice-ko-kr",
            "btn-hoyo-modal-cancel", "btn-hoyo-modal-ok",
            "vm-state-badge", "vm-name-text", "vm-host-mount-text",
            "vm-iscsi-badge", "vm-toggle-master-expose", "vm-iscsi-target",
            "vm-safety-detail", "btn-vm-start", "btn-vm-stop", "btn-vm-force-stop",
            "vm-refresh-clones", "btn-vm-update-all", "btn-vm-dry-run", "btn-vm-open-logs",
            "vm-games-count-badge", "vm-games-tbody",
            "vm-log-source", "vm-log-file-wrap", "vm-log-file-select",
            "btn-vm-log-reload", "vm-log-meta", "vm-log-output",
            "master-quiescent-badge", "master-lv-name", "master-lv-attr",
            "master-vm-badge", "master-mount-status", "master-detail",
            "master-iscsi-badge", "master-iscsi-target", "toggle-master-expose",
            "toggle-master-maintenance", "master-maintenance-target",
            "pool-name", "pool-data-text", "pool-data-progress",
            "pool-meta-text", "pool-meta-progress", "pool-limit-note",
            "watcher-card-active-badge", "watcher-card-enabled-badge",
            "watcher-card-delay", "watcher-card-poll", "watcher-card-retry",
            "watcher-card-dirty-badge", "watcher-card-slider-value",
            "watcher-card-delay-range", "watcher-card-delay-input", "watcher-card-delay-unit",
            "btn-watcher-card-apply", "watcher-card-validation-msg",
            "btn-watcher-card-primary", "btn-watcher-card-restart", "btn-watcher-card-settings",
            "btn-clones-force-refresh", "btn-clones-dry-refresh", "clones-tbody",
            "phase-hoyo", "phase-steam", "phase-fco", "opt-clone-refresh-mode",
            "opt-dry-run", "opt-no-fstrim", "btn-force-update-now", "btn-dry-run-update",
            "sched-sum-tbody", "sched-sum-autorefresh-badge", "btn-sched-sum-edit",
            "log-source-select", "log-file-wrap", "log-file-select",
            "log-follow-toggle", "log-autoscroll-toggle", "btn-log-reload",
            "btn-log-clear", "log-meta-text", "log-live-badge", "log-output",
            "steam-sched-dirty-badge", "steam-sched-active-badge", "steam-sched-enabled-badge",
            "steam-sched-interval", "steam-sched-oncalendar", "steam-sched-next",
            "steam-sched-last", "steam-sched-result", "btn-steam-sched-save",
            "btn-steam-sched-install", "btn-steam-sched-toggle", "btn-steam-sched-reset",
            "hoyo-sched-dirty-badge", "hoyo-sched-active-badge", "hoyo-sched-enabled-badge",
            "hoyo-sched-interval", "hoyo-sched-oncalendar", "hoyo-sched-next",
            "hoyo-sched-last", "hoyo-sched-result", "btn-hoyo-sched-save",
            "btn-hoyo-sched-install", "btn-hoyo-sched-toggle", "btn-hoyo-sched-reset",
            "sched-dirty-badge", "vm-sched-active-badge", "vm-sched-enabled-badge",
            "vm-sched-next", "vm-sched-last", "vm-sched-result",
            "sched-chips", "sched-time-picker",
            "btn-sched-add-time", "sched-times-input", "btn-sched-apply-input",
            "btn-sched-default-times", "sched-validation-msg", "sched-oncalendar-preview",
            "sched-tz-note", "btn-sched-save",
            "btn-sched-install", "btn-sched-toggle-enable", "btn-sched-reset",
            "sched-options-dirty-badge", "sched-legacy-warning", "sched-overview-tbody",
            "sched-auto-refresh", "btn-sched-options-save", "btn-sched-options-reset",
            "watcher-dirty-badge", "watch-delay-badge", "watch-disconnect-delay-range",
            "watch-disconnect-delay", "watch-disconnect-delay-unit", "watch-disconnect-delay-preview",
            "watch-poll-interval", "watch-poll-interval-unit", "watch-poll-interval-preview",
            "watch-lock-retry", "watch-lock-retry-unit", "watch-lock-retry-preview",
            "watch-clones-input", "watch-validation-msg",
            "btn-watch-save", "btn-watch-install", "btn-watch-start", "btn-watch-stop",
            "btn-watch-restart", "btn-watch-toggle-enable", "btn-watch-defaults", "btn-watch-reset",
            "sys-paths-grid",
            "confirm-modal", "confirm-title", "confirm-body",
            "btn-confirm-cancel", "btn-confirm-ok", "toast-container",
            "tab-storage", "panel-storage", "btn-master-edit-iqn", "btn-clones-add",
            "storage-paths-dirty-badge", "btn-storage-mount-open", "btn-storage-reload",
            "storage-path-warnings",
            "storage-cfg-vg", "storage-cfg-thinpool", "storage-cfg-master-lv",
            "storage-cfg-mount-dir", "storage-cfg-mount-meta",
            "storage-cfg-staging", "storage-cfg-staging-meta",
            "storage-cfg-maint-root", "storage-cfg-steam-subdir", "storage-cfg-hoyo-subdir", "storage-cfg-vm-name",
            "storage-vgs-datalist", "storage-thinpools-datalist", "storage-lvs-datalist",
            "storage-paths-msg", "btn-storage-paths-save", "btn-storage-paths-reset",
            "btn-storage-open-format", "storage-disks-tbody",
            "btn-storage-open-vg", "btn-storage-open-lv",
            "storage-vgs-tbody", "storage-lvs-tbody",
            "btn-storage-open-cache", "storage-cache-tbody",
            "add-clone-modal", "add-clone-lv", "add-clone-create-lv", "add-clone-serve-iscsi",
            "add-clone-iscsi-fields", "add-clone-iqn", "add-clone-backstore",
            "add-clone-portal-ip", "add-clone-portal-port", "add-clone-acl-mode",
            "add-clone-initiators-row", "add-clone-initiators", "add-clone-msg",
            "btn-add-clone-cancel", "btn-add-clone-ok",
            "remove-clone-modal", "remove-clone-summary", "remove-clone-delete-lv",
            "remove-clone-clean-state", "remove-clone-disconnect",
            "btn-remove-clone-cancel", "btn-remove-clone-ok",
            "edit-iqn-modal", "edit-iqn-summary", "edit-iqn-old", "edit-iqn-new",
            "edit-iqn-disconnect", "edit-iqn-msg",
            "btn-edit-iqn-cancel", "btn-edit-iqn-ok",
            "storage-format-modal", "storage-fmt-device", "storage-fmt-scheme",
            "storage-fmt-label", "storage-fmt-init-dirs-row", "storage-fmt-init-dirs",
            "btn-storage-fmt-preview", "storage-fmt-preview",
            "storage-fmt-expected", "storage-fmt-confirm", "storage-fmt-msg",
            "btn-storage-fmt-cancel", "btn-storage-fmt-ok",
            "storage-vg-modal", "storage-vg-action", "storage-vg-name",
            "storage-vg-devices-list", "btn-storage-vg-preview", "storage-vg-preview",
            "storage-vg-msg", "btn-storage-vg-cancel", "btn-storage-vg-ok",
            "storage-lv-modal", "storage-lv-kind", "storage-lv-vg", "storage-lv-name",
            "storage-lv-size", "storage-lv-thin-parent-row", "storage-lv-thinpool",
            "storage-lv-meta-row", "storage-lv-meta-size",
            "storage-lv-raid-section", "storage-lv-raid-type", "storage-lv-stripe-kb", "storage-lv-pvs-list",
            "storage-lv-fs-section", "storage-lv-fs", "storage-lv-fs-label",
            "storage-lv-init-dirs-row", "storage-lv-init-dirs",
            "btn-storage-lv-preview", "storage-lv-preview", "storage-lv-msg",
            "btn-storage-lv-cancel", "btn-storage-lv-ok",
            "storage-cache-modal", "storage-cache-target", "storage-cache-fast-dev",
            "storage-cache-size", "storage-cache-lv", "storage-cache-type",
            "storage-cache-mode-row", "storage-cache-mode", "storage-cache-wb-warn",
            "storage-cache-auto-extend", "btn-storage-cache-preview", "storage-cache-preview",
            "storage-cache-msg", "btn-storage-cache-cancel", "btn-storage-cache-ok",
            "storage-mount-modal", "storage-mnt-device", "storage-mnt-point",
            "storage-mnt-fstab", "storage-mnt-set-staging", "storage-mnt-msg",
            "btn-storage-mnt-cancel", "btn-storage-mnt-ok",
        ];
        for (const id of ids) {
            dom[id] = $(id);
        }
    }

    // -----------------------------------------------------------------------
    // Theme Synchronization
    // -----------------------------------------------------------------------

    function applyCockpitTheme() {
        let stylePref = "auto";
        try {
            stylePref = localStorage.getItem("shell:style") || "auto";
        } catch (_err) {
            stylePref = "auto";
        }
        const prefersDark =
            typeof window.matchMedia === "function" &&
            window.matchMedia("(prefers-color-scheme: dark)").matches;
        const isDark = stylePref === "dark" || (stylePref === "auto" && prefersDark);
        document.documentElement.classList.toggle("theme-dark", isDark);
    }

    function setupThemeSync() {
        applyCockpitTheme();
        window.addEventListener("storage", (ev) => {
            if (ev.key === "shell:style") {
                applyCockpitTheme();
            }
        });
        if (typeof window.matchMedia === "function") {
            const mq = window.matchMedia("(prefers-color-scheme: dark)");
            if (typeof mq.addEventListener === "function") {
                mq.addEventListener("change", applyCockpitTheme);
            }
        }
    }

    // -----------------------------------------------------------------------
    // UI Helpers (Modals, Toasts, Pills)
    // -----------------------------------------------------------------------

    function showToast(message, variant) {
        const toast = document.createElement("div");
        const level = variant || "ok";
        toast.className = `toast toast-${level}`;
        toast.textContent = message;
        dom["toast-container"].appendChild(toast);
        window.setTimeout(() => {
            toast.remove();
        }, 5500);
    }

    function openConfirmModal(title, body, confirmLabel, onConfirm, isDanger) {
        dom["confirm-title"].textContent = title;
        dom["confirm-body"].textContent = body;
        dom["btn-confirm-ok"].textContent = confirmLabel || "Confirm";
        dom["btn-confirm-ok"].className = isDanger ? "btn btn-danger" : "btn btn-primary";
        state.confirmCallback = onConfirm;
        dom["confirm-modal"].hidden = false;
        dom["btn-confirm-ok"].focus();
    }

    function closeConfirmModal() {
        dom["confirm-modal"].hidden = true;
        state.confirmCallback = null;
    }

    function setPill(el, text, variant) {
        el.className = `pill pill-${variant || "neutral"}`;
        el.textContent = text;
    }

    function createPill(text, variant) {
        const span = document.createElement("span");
        span.className = `pill pill-${variant || "neutral"}`;
        span.textContent = text;
        return span;
    }

    function formatUnitStateVariant(unit) {
        if (!unit || !unit.installed) {
            return "neutral";
        }
        const active = unit.active_state;
        if (active === "active" || active === "activating" || active === "reloading") {
            return "ok";
        }
        if (active === "failed") {
            return "danger";
        }
        return "neutral";
    }

    function hasAdminAccess() {
        return Boolean(
            state.adminAllowed ||
                (state.status && state.status.system && state.status.system.is_root)
        );
    }

    function isJobRunning() {
        return Boolean(
            state.status &&
                ((state.status.active_job && state.status.active_job.running) ||
                    (state.status.lock && state.status.lock.busy))
        );
    }

    // -----------------------------------------------------------------------
    // Backend API & Cockpit Spawn Calls
    // -----------------------------------------------------------------------

    async function loadPluginConfig() {
        try {
            const resp = await fetch("./plugin-config.json", { cache: "no-store" });
            if (resp.ok) {
                const parsed = await resp.json();
                if (parsed && typeof parsed.apiScript === "string" && parsed.apiScript) {
                    state.config.apiScript = parsed.apiScript;
                }
                if (parsed && typeof parsed.pythonBin === "string" && parsed.pythonBin) {
                    state.config.pythonBin = parsed.pythonBin;
                }
            }
        } catch (_err) {
            // Keep safe defaults
        }
    }

    async function runApi(args, options) {
        const opts = options || {};
        const cmd = [
            state.config.pythonBin,
            state.config.apiScript,
            "--cockpit",
            ...args,
        ];
        const spawnOpts = {
            superuser: opts.requireAdmin ? "require" : "try",
            err: "message",
            environ: ["PYTHONDONTWRITEBYTECODE=1"],
        };
        const proc = cockpit.spawn(cmd, spawnOpts);
        if (typeof opts.stdinText === "string" && opts.stdinText.length > 0) {
            proc.input(opts.stdinText, false);
        }
        const stdout = await proc;
        let payload;
        try {
            payload = JSON.parse(stdout);
        } catch (err) {
            throw new Error(`Invalid JSON from backend API: ${err.message}`);
        }
        if (!payload || payload.ok === false) {
            throw payload || new Error("Backend API returned an error.");
        }
        return payload;
    }

    // -----------------------------------------------------------------------
    // Tab Navigation & Location Routing
    // -----------------------------------------------------------------------

    function switchTab(tabName, updateLocation) {
        const resolved = H.resolveTabFromLocation([tabName]);
        state.activeTab = resolved;

        const tabs = [
            ["clones", dom["tab-clones"], dom["panel-clones"]],
            ["clone-changes", dom["tab-clone-changes"], dom["panel-clone-changes"]],
            ["steam", dom["tab-steam"], dom["panel-steam"]],
            ["hoyo", dom["tab-hoyo"], dom["panel-hoyo"]],
            ["vm", dom["tab-vm"], dom["panel-vm"]],
            ["updates", dom["tab-updates"], dom["panel-updates"]],
            ["settings", dom["tab-settings"], dom["panel-settings"]],
            ["storage", dom["tab-storage"], dom["panel-storage"]],
        ];
        for (const [name, btn, panel] of tabs) {
            const active = name === resolved;
            btn.classList.toggle("is-active", active);
            btn.setAttribute("aria-selected", active ? "true" : "false");
            panel.hidden = !active;
        }

        if (updateLocation && typeof cockpit !== "undefined" && cockpit.location) {
            cockpit.location.go([resolved]);
        }

        if (resolved === "steam") {
            onSteamTabActivated();
        } else if (resolved === "hoyo") {
            onHoyoTabActivated();
        } else if (resolved === "clone-changes") {
            onCloneChangesTabActivated();
        } else if (resolved === "vm") {
            onVmTabActivated();
        } else if (resolved === "updates") {
            refreshLogViewIfNeeded();
        } else if (resolved === "storage") {
            onStorageTabActivated();
        }
    }

    // -----------------------------------------------------------------------
    // Status Polling & Rendering
    // -----------------------------------------------------------------------

    function scheduleNextPoll() {
        if (state.pollTimer !== null) {
            window.clearTimeout(state.pollTimer);
            state.pollTimer = null;
        }
        if (document.hidden) {
            return;
        }
        const delayMs = isJobRunning() ? 1500 : 10000;
        state.pollTimer = window.setTimeout(() => {
            refreshStatus({ quiet: true });
        }, delayMs);
    }

    function applyJobProgressBar(progressEl, pctEl, jobModel) {
        if (!progressEl) {
            return;
        }
        progressEl.max = 100;
        progressEl.classList.toggle("is-cancelling", Boolean(jobModel && jobModel.cancelling));
        if (jobModel && jobModel.determinate) {
            progressEl.classList.remove("is-indeterminate");
            progressEl.value = jobModel.percent;
            if (pctEl) {
                pctEl.textContent = jobModel.percentText;
            }
        } else {
            progressEl.removeAttribute("value");
            progressEl.classList.add("is-indeterminate");
            if (pctEl) {
                pctEl.textContent = (jobModel && jobModel.stageLabel) ? jobModel.stageLabel : "";
            }
        }
    }

    function buildInlineJobProgressEl(jobModel) {
        const box = document.createElement("div");
        box.className = "job-inline-box";

        const row = document.createElement("div");
        row.className = "job-inline-row";
        const bar = document.createElement("progress");
        bar.className = "job-progress-bar job-progress-inline";
        bar.max = 100;
        const pct = document.createElement("span");
        pct.className = "job-progress-pct";
        applyJobProgressBar(bar, pct, jobModel);
        row.appendChild(bar);
        row.appendChild(pct);
        box.appendChild(row);

        const meta = document.createElement("div");
        meta.className = "job-inline-meta";
        meta.textContent = jobModel.metaText || jobModel.stageLabel || "In progress...";
        box.appendChild(meta);
        if (jobModel.ioText) {
            const io = document.createElement("div");
            io.className = "job-inline-meta job-inline-io";
            io.textContent = jobModel.ioText;
            box.appendChild(io);
        }
        return box;
    }

    function createCancelJobButton(jobModel, canEdit) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "btn btn-sm btn-danger";
        const busyCancel = Boolean(jobModel.cancelling || state.cancelInFlight);
        btn.textContent = busyCancel ? "Cancelling..." : "Cancel";
        btn.disabled = !canEdit || !jobModel.cancellable || busyCancel;
        btn.title = "Safely cancel the active job and unmount the master drive";
        btn.addEventListener("click", () => {
            confirmCancelActiveJob(jobModel);
        });
        return btn;
    }

    function confirmCancelActiveJob(jobModel) {
        if (!hasAdminAccess()) {
            showToast("Administrative access is required to cancel an active job.", "warn");
            return;
        }
        const label = (jobModel && jobModel.title) || "the current job";
        openConfirmModal(
            "Cancel Active Job",
            `Safely cancel "${label}"?\n\nThe updater will terminate active downloads, unmount the master game volume cleanly, restore iSCSI targets if needed, and leave incomplete items marked so you can resume or remove them later.`,
            "Stop & Unmount Safely",
            () => {
                executeCancelActiveJob(jobModel);
            },
            true
        );
    }

    async function executeCancelActiveJob(jobModel) {
        if (state.cancelInFlight) {
            return;
        }
        state.cancelInFlight = true;
        if (state.status) {
            renderAll();
        }
        const args = ["cancel-job"];
        if (jobModel && jobModel.unit) {
            args.push("--unit", jobModel.unit);
        }
        try {
            const res = await runApi(args, { requireAdmin: true });
            showToast(res.message || "Cancellation requested; unmounting safely...", "warn");
            await refreshStatus({ quiet: true });
        } catch (err) {
            showToast(`Failed to cancel job: ${H.formatCockpitError(err)}`, "error");
        } finally {
            state.cancelInFlight = false;
            if (state.status) {
                renderAll();
            }
        }
    }

    async function refreshStatus(options) {
        const opts = options || {};
        if (state.statusInFlight) {
            return state.statusInFlight;
        }
        state.statusInFlight = (async () => {
            try {
                const data = await runApi(["status"], { requireAdmin: false });
                const mgrUnit = data.units && data.units["nas-game-manager-manual.service"];
                const mgrRunning = Boolean(
                    mgrUnit &&
                        ["active", "activating", "deactivating"].includes(mgrUnit.active_state)
                );
                const lastProg = data.last_job_progress || null;
                if (state.prevManagerRunning && !mgrRunning) {
                    state.gamesStale = true;
                    state.steamDlcCache = Object.create(null);
                    state.cancelInFlight = false;
                    if (lastProg && lastProg.state === "cancelled") {
                        showToast(
                            lastProg.message || "Operation cancelled cleanly and drive unmounted.",
                            "warn"
                        );
                    } else if (lastProg && lastProg.state === "completed") {
                        showToast(
                            `${lastProg.target_name || "Game operation"} completed.`,
                            "ok"
                        );
                    } else if (lastProg && lastProg.state === "failed") {
                        showToast(
                            `${lastProg.target_name || "Game operation"} failed: ${lastProg.error || "check logs"}`,
                            "error"
                        );
                    } else if (mgrUnit && (mgrUnit.result === "success" || mgrUnit.exec_main_status === 0)) {
                        showToast("Game install/remove operation completed.", "ok");
                    } else if (mgrUnit) {
                        const exitDesc =
                            mgrUnit.exec_main_status !== null &&
                            mgrUnit.exec_main_status !== undefined
                                ? ` (exit ${mgrUnit.exec_main_status})`
                                : "";
                        showToast(
                            `Game manager finished: ${mgrUnit.result || "failed"}${exitDesc}`,
                            "error"
                        );
                    }
                }
                state.prevManagerRunning = mgrRunning;

                const updManual = data.units && data.units["nas-game-updater-manual.service"];
                const updVm = data.units && data.units["nas-game-updater-vm.service"];
                const updLegacy = data.units && data.units["nas-game-updater.service"];
                const activeStates = ["active", "activating", "deactivating"];
                const updRunning = Boolean(
                    (updManual && activeStates.includes(updManual.active_state)) ||
                    (updVm && activeStates.includes(updVm.active_state)) ||
                    (updLegacy && activeStates.includes(updLegacy.active_state))
                );
                if (state.prevUpdaterRunning && !updRunning) {
                    state.gamesStale = true;
                    state.steamDlcCache = Object.create(null);
                    state.cancelInFlight = false;
                    if (!mgrRunning && lastProg) {
                        if (lastProg.state === "cancelled") {
                            showToast("Updater cancelled cleanly and drive unmounted.", "warn");
                        } else if (lastProg.state === "completed") {
                            showToast(`${lastProg.target_name || "Update"} completed.`, "ok");
                        } else if (lastProg.state === "failed") {
                            showToast(
                                `${lastProg.target_name || "Update"} failed: ${lastProg.error || "check logs"}`,
                                "error"
                            );
                        }
                    }
                    if (state.activeTab === "vm") {
                        loadVmLog({ quiet: true });
                    }
                }
                state.prevUpdaterRunning = updRunning;

                state.status = data;
                if (!state.scheduleDirty.vm) {
                    syncVmScheduleFormFromStatus();
                }
                if (!state.scheduleDirty.steam) {
                    syncIntervalScheduleFormFromStatus("steam");
                }
                if (!state.scheduleDirty.hoyo) {
                    syncIntervalScheduleFormFromStatus("hoyo");
                }
                if (!state.scheduleDirty.options) {
                    syncScheduleOptionsFromStatus();
                }
                if (!state.watcherDirty) {
                    syncWatcherFormFromStatus();
                }
                if (!state.watcherCardDirty) {
                    syncWatcherCardFromStatus();
                }
                renderAll();
                if (state.activeTab === "updates" && dom["log-source-select"].value === "active") {
                    syncActiveLogFollowState();
                }
                if (
                    (state.activeTab === "steam" || state.activeTab === "hoyo") &&
                    state.gamesStale &&
                    hasAdminAccess() &&
                    !isJobRunning() &&
                    !state.gamesScanning &&
                    data.master &&
                    data.master.quiescent
                ) {
                    scanGames({ quiet: true });
                }
            } catch (err) {
                if (!opts.quiet) {
                    showToast(`Failed to refresh status: ${H.formatCockpitError(err)}`, "error");
                }
            } finally {
                state.statusInFlight = null;
                scheduleNextPoll();
            }
        })();
        return state.statusInFlight;
    }

    function renderAll() {
        const st = state.status;
        if (!st) {
            return;
        }
        const renderers = [
            ["header", () => renderHeaderAndBanners(st)],
            ["clones", () => renderTabClones(st)],
            ["clone-changes", () => renderTabCloneChanges(st)],
            ["steam", () => renderTabSteam(st)],
            ["hoyo", () => renderTabHoyo(st)],
            ["vm", () => renderTabVm(st)],
            ["updates", () => renderTabUpdates(st)],
            ["settings", () => renderTabSettings(st)],
            ["storage", () => renderTabStorage(st)],
        ];
        for (const [name, render] of renderers) {
            try {
                render();
            } catch (err) {
                // One broken panel must not block the rest of the UI or mutating actions.
                console.error(`Failed to render ${name} panel:`, err);
            }
        }
    }

    function renderHeaderAndBanners(st) {
        dom["hdr-timezone"].textContent = st.system.timezone || "-";
        dom["hdr-last-updated"].textContent = st.generated_at_iso || "-";

        const job = st.active_job || {};
        const lock = st.lock || {};
        if (job.running) {
            const label = job.unit
                ? `Running: ${job.unit}`
                : job.pid
                    ? `Locked (PID ${job.pid})`
                    : "Lock Busy";
            dom["hdr-lock-badge"].className = "pill pill-info";
            dom["hdr-lock-text"].textContent = label;
        } else {
            dom["hdr-lock-badge"].className = "pill pill-ok";
            dom["hdr-lock-text"].textContent = "Idle";
        }

        const canEdit = hasAdminAccess();
        const busy = state.busyAction || job.running || lock.busy;
        dom["btn-hdr-force-update"].disabled = !canEdit || busy;
        dom["btn-hdr-force-refresh"].disabled = !canEdit || busy;

        dom["banner-admin"].hidden = canEdit;

        const warnings = Array.isArray(st.warnings) ? st.warnings : [];
        dom["banner-warnings"].hidden = warnings.length === 0;
        dom["banner-warnings-text"].textContent = warnings.join(" | ");

        if (job.running) {
            const jobModel = H.buildJobProgressModel(job, st.job_progress);
            dom["banner-active-job-title"].textContent = `${jobModel.title}:`;
            const parts = [];
            if (job.unit) {
                parts.push(job.unit);
            } else {
                parts.push("External updater/manager lock");
            }
            if (job.pid) {
                parts.push(`PID ${job.pid}`);
            }
            if (jobModel.elapsedText) {
                parts.push(`elapsed ${jobModel.elapsedText}`);
            } else if (job.started_iso) {
                parts.push(`started ${job.started_iso}`);
            }
            dom["banner-active-job-text"].textContent = parts.join(" · ");
            applyJobProgressBar(
                dom["banner-active-job-progress"],
                dom["banner-active-job-pct"],
                jobModel
            );
            dom["banner-active-job-detail"].textContent = jobModel.metaText || "Working...";
            dom["banner-active-job-io"].textContent = jobModel.ioText || "";
            dom["banner-active-job-io"].hidden = !jobModel.ioText;
            dom["btn-cancel-active-job"].hidden = false;
            dom["btn-cancel-active-job"].textContent = (jobModel.cancelling || state.cancelInFlight)
                ? "Cancelling..."
                : "Cancel Job";
            dom["btn-cancel-active-job"].disabled =
                !canEdit || !jobModel.cancellable || state.cancelInFlight;
            dom["banner-active-job"].hidden = false;
        } else {
            dom["banner-active-job"].hidden = true;
        }
    }

    function renderTabClones(st) {
        const m = st.master;
        const canEdit = hasAdminAccess();
        const busy = state.busyAction || isJobRunning();

        setPill(
            dom["master-quiescent-badge"],
            m.quiescent ? "QUIESCENT" : "BUSY",
            m.quiescent ? "ok" : "warn"
        );
        dom["master-lv-name"].textContent = `${m.vg}/${m.lv}`;
        dom["master-lv-attr"].textContent = m.exists ? `(${m.attr})` : "(missing)";

        const vmVariant =
            m.vm_state === "STOPPED" ? "ok" : m.vm_state === "RUNNING" ? "warn" : "neutral";
        setPill(dom["master-vm-badge"], `${m.vm_name}: ${m.vm_state}`, vmVariant);

        if (m.host_mounted) {
            dom["master-mount-status"].textContent = `Mounted (${m.mount_dir})`;
        } else if (Array.isArray(m.mounted_children) && m.mounted_children.length > 0) {
            dom["master-mount-status"].textContent = m.mounted_children
                .map((x) => `${x.device} -> ${x.mountpoint}`)
                .join(", ");
        } else {
            dom["master-mount-status"].textContent = "Unmounted";
        }
        dom["master-detail"].textContent = m.detail || "";
        renderMasterIscsiControls(st);
        renderMasterMaintenanceControl(st);

        // Thinpool card
        const tp = st.thinpool;
        dom["pool-name"].textContent = `${tp.vg}/${tp.lv}`;
        updateProgressMeter(
            dom["pool-data-progress"],
            dom["pool-data-text"],
            tp.data_percent,
            tp.max_data_pct
        );
        updateProgressMeter(
            dom["pool-meta-progress"],
            dom["pool-meta-text"],
            tp.metadata_percent,
            tp.max_meta_pct
        );
        dom["pool-limit-note"].textContent =
            `Safety abort limit: Data >= ${tp.max_data_pct}% or Meta >= ${tp.max_meta_pct}%`;

        // Watcher summary card
        const watcherUnit = st.units["nas-clone-watcher.service"];
        const w = st.watcher;
        if (watcherUnit.installed) {
            setPill(
                dom["watcher-card-active-badge"],
                watcherUnit.active_state,
                formatUnitStateVariant(watcherUnit)
            );
            setPill(
                dom["watcher-card-enabled-badge"],
                watcherUnit.enabled ? "enabled" : watcherUnit.unit_file_state,
                watcherUnit.enabled ? "info" : "neutral"
            );
        } else {
            setPill(dom["watcher-card-active-badge"], "not installed", "neutral");
            setPill(dom["watcher-card-enabled-badge"], "disabled", "neutral");
        }
        dom["watcher-card-delay"].textContent = H.formatDurationWithSeconds(w.disconnect_delay_sec);
        dom["watcher-card-poll"].textContent = H.formatDurationWithSeconds(w.poll_interval_sec);
        dom["watcher-card-retry"].textContent = H.formatDurationWithSeconds(w.lock_retry_sec);
        renderWatcherCardQuickControls(st, canEdit);

        const primaryBtn = dom["btn-watcher-card-primary"];
        if (!watcherUnit.installed) {
            primaryBtn.textContent = "Install & Enable";
            primaryBtn.dataset.action = "install";
        } else if (watcherUnit.running) {
            primaryBtn.textContent = "Stop";
            primaryBtn.dataset.action = "stop";
        } else {
            primaryBtn.textContent = "Start";
            primaryBtn.dataset.action = "start";
        }
        primaryBtn.disabled = !canEdit || state.busyAction;
        dom["btn-watcher-card-restart"].disabled =
            !canEdit || state.busyAction || !watcherUnit.installed;

        // Clones table
        if (dom["btn-clones-add"]) {
            dom["btn-clones-add"].disabled = !canEdit || busy;
        }
        dom["btn-clones-force-refresh"].disabled = !canEdit || busy;
        dom["btn-clones-dry-refresh"].disabled = !canEdit || busy;
        renderClonesTable(st, canEdit, busy);
    }

    function updateProgressMeter(progressEl, textEl, pct, limitPct) {
        const cls = H.classifyThinpoolPercent(pct, limitPct);
        progressEl.className = `meter-progress meter-${cls === "unknown" ? "ok" : cls}`;
        if (pct === null || pct === undefined || !Number.isFinite(Number(pct))) {
            progressEl.value = 0;
            textEl.textContent = "N/A";
            return;
        }
        const val = Math.max(0, Math.min(100, Number(pct)));
        progressEl.value = val;
        textEl.textContent = `${val.toFixed(2)}%`;
    }

    function renderClonesTable(st, canEdit, busy) {
        const tbody = dom["clones-tbody"];
        const clones = (st && st.clones) || [];
        const maintenanceByClone = Object.create(null);
        for (const entry of ((st && st.maintenance_mounts) || {}).clones || []) {
            if (entry && entry.target) {
                maintenanceByClone[entry.target] = entry;
            }
        }
        if (!clones.length) {
            const tr = document.createElement("tr");
            const td = document.createElement("td");
            td.colSpan = 8;
            td.className = "empty-cell";
            td.textContent = "No clones configured.";
            tr.replaceChildren(td);
            tbody.replaceChildren(tr);
            return;
        }

        const rows = clones.map((clone) => {
            const tr = document.createElement("tr");

            const tdName = document.createElement("td");
            const codeName = document.createElement("code");
            codeName.textContent = clone.clone_lv;
            tdName.appendChild(codeName);
            tr.appendChild(tdName);

            const tdState = document.createElement("td");
            if (!clone.lv_exists) {
                tdState.appendChild(createPill("MISSING", "warn"));
            } else if (clone.state === "ACTIVE") {
                tdState.appendChild(createPill("ACTIVE", "warn"));
            } else {
                tdState.appendChild(createPill("IDLE", "ok"));
            }
            tr.appendChild(tdState);

            const tdBackend = document.createElement("td");
            tdBackend.textContent = clone.backend || "standalone";
            tr.appendChild(tdBackend);

            const tdLv = document.createElement("td");
            if (clone.lv_exists) {
                const attrCode = document.createElement("code");
                attrCode.textContent = clone.lv_attr || "-";
                tdLv.appendChild(attrCode);
                if (clone.lv_open) {
                    const openSpan = document.createElement("span");
                    openSpan.className = "muted";
                    openSpan.textContent = " (open)";
                    tdLv.appendChild(openSpan);
                }
            } else {
                tdLv.textContent = "not found";
                tdLv.className = "muted";
            }
            tr.appendChild(tdLv);

            const tdTargets = document.createElement("td");
            if (Array.isArray(clone.targets) && clone.targets.length > 0) {
                tdTargets.textContent = clone.targets.join(", ");
            } else {
                tdTargets.textContent = "-";
                tdTargets.className = "muted";
            }
            tr.appendChild(tdTargets);

            const tdSessions = document.createElement("td");
            if (Array.isArray(clone.active_sessions) && clone.active_sessions.length > 0) {
                tdSessions.textContent = clone.active_sessions.join("; ");
            } else {
                tdSessions.textContent = "-";
                tdSessions.className = "muted";
            }
            tr.appendChild(tdSessions);

            const maint = maintenanceByClone[clone.clone_lv] || {};
            const tdMount = document.createElement("td");
            const mountToggle = document.createElement("label");
            mountToggle.className = "toggle-switch toggle-switch-sm";
            const mountInput = document.createElement("input");
            mountInput.type = "checkbox";
            mountInput.checked = Boolean(maint.mounted || maint.managed);
            mountInput.disabled =
                !canEdit ||
                busy ||
                (!mountInput.checked && !maint.can_mount);
            const mountSlider = document.createElement("span");
            mountSlider.className = "toggle-slider";
            mountSlider.setAttribute("aria-hidden", "true");
            mountToggle.append(mountInput, mountSlider);
            const mountReason = mountInput.checked
                ? `Unmount ${clone.vg}/${clone.clone_lv} from ${maint.mount_dir || "the host"} and restore its iSCSI export`
                : maint.reason || `Mount ${clone.vg}/${clone.clone_lv} on the host for maintenance`;
            mountInput.title = !canEdit
                ? "Enable Administrative Access in Cockpit to change the maintenance mount"
                : mountReason;
            mountToggle.title = mountInput.title;
            mountInput.setAttribute(
                "aria-label",
                `Maintenance mount for ${clone.clone_lv}`
            );
            mountInput.addEventListener("change", () => {
                handleMaintenanceMountToggle(clone.clone_lv, mountInput);
            });
            tdMount.appendChild(mountToggle);
            tr.appendChild(tdMount);

            const tdAct = document.createElement("td");
            tdAct.className = "col-actions";
            const actWrap = document.createElement("div");
            actWrap.className = "col-actions-wrap";

            const btn = document.createElement("button");
            btn.type = "button";
            btn.className = "btn btn-sm btn-secondary";
            btn.textContent = "Force Refresh";

            const isActive =
                clone.state === "ACTIVE" ||
                (Array.isArray(clone.active_sessions) && clone.active_sessions.length > 0);
            btn.disabled = !canEdit || busy;
            if (!canEdit) {
                btn.title = "Enable Administrative Access in Cockpit to refresh clones";
            } else if (busy) {
                btn.title = "Another update or refresh job is currently active";
            } else {
                btn.title = isActive
                    ? `Disconnect client, refresh ${clone.vg}/${clone.clone_lv}, then re-serve the clone`
                    : `Recreate thin snapshot ${clone.vg}/${clone.clone_lv} from master`;
            }
            btn.addEventListener("click", () => {
                confirmForceRefresh([clone.clone_lv], false);
            });
            actWrap.appendChild(btn);

            const hasTargets = Array.isArray(clone.targets) && clone.targets.length > 0;
            const iqnBtn = document.createElement("button");
            iqnBtn.type = "button";
            iqnBtn.className = "btn btn-sm btn-ghost";
            iqnBtn.textContent = "Edit IQN";
            iqnBtn.disabled = !canEdit || busy || !hasTargets;
            iqnBtn.title = !hasTargets
                ? "No iSCSI target attached to this clone"
                : `Change serving iSCSI target IQN for ${clone.clone_lv}`;
            iqnBtn.addEventListener("click", () => {
                openEditIqnModal(
                    clone.clone_lv,
                    `${clone.vg}/${clone.clone_lv}`,
                    clone.targets || [],
                    isActive
                );
            });
            actWrap.appendChild(iqnBtn);

            const rmBtn = document.createElement("button");
            rmBtn.type = "button";
            rmBtn.className = "btn btn-sm btn-danger";
            rmBtn.textContent = "Remove";
            rmBtn.disabled = !canEdit || busy || clones.length <= 1;
            rmBtn.title =
                clones.length <= 1
                    ? "At least one clone must remain configured"
                    : `Unserve and remove clone ${clone.clone_lv}`;
            rmBtn.addEventListener("click", () => {
                openRemoveCloneModal(clone);
            });
            actWrap.appendChild(rmBtn);

            tdAct.appendChild(actWrap);
            tr.appendChild(tdAct);

            return tr;
        });

        tbody.replaceChildren(...rows);
    }

    // -----------------------------------------------------------------------
    // Clone Changes (scan / review / cherry-pick merge)
    // -----------------------------------------------------------------------

    function setCloneWhitelistMessage(message, kind) {
        const el = dom["clone-whitelist-msg"];
        if (!el) {
            return;
        }
        el.textContent = message || "";
        el.className =
            kind === "error"
                ? "validation-msg is-error"
                : kind === "ok"
                  ? "validation-msg is-ok"
                  : "helper-text";
    }

    function renderCloneWhitelistList() {
        const list = dom["clone-whitelist-list"];
        if (!list) {
            return;
        }
        const canEdit = hasAdminAccess();
        const entries = state.cloneWhitelistDraft || [];
        const rows = entries.map((entry) => {
            const row = document.createElement("div");
            row.className = "clone-whitelist-entry";
            const code = document.createElement("code");
            code.textContent = entry;
            code.title = entry;
            const remove = document.createElement("button");
            remove.type = "button";
            remove.className = "btn btn-sm btn-ghost";
            remove.textContent = "Remove";
            remove.disabled = !canEdit;
            remove.addEventListener("click", () => {
                state.cloneWhitelistDraft = entries.filter((item) => item !== entry);
                renderCloneWhitelistList();
            });
            row.append(code, remove);
            return row;
        });
        if (!entries.length) {
            const empty = document.createElement("p");
            empty.className = "muted";
            empty.textContent =
                "Whitelist is empty. Auto-merge will not copy any files.";
            rows.push(empty);
        }
        list.replaceChildren(...rows);

        const source = dom["clone-whitelist-source"];
        if (source) {
            const custom = state.cloneWhitelistSource === "custom";
            source.textContent = custom ? "custom" : "defaults";
            source.className = `pill ${custom ? "pill-info" : "pill-neutral"}`;
        }
        const save = dom["btn-clone-whitelist-save"];
        if (save) {
            save.disabled = !canEdit;
        }
        const reset = dom["btn-clone-whitelist-reset"];
        if (reset) {
            reset.disabled = !canEdit;
        }
        const add = dom["btn-clone-whitelist-add"];
        if (add) {
            add.disabled = !canEdit;
        }
        const input = dom["clone-whitelist-input"];
        if (input) {
            input.disabled = !canEdit;
        }
    }

    function syncCloneWhitelist(serverWhitelist) {
        if (!serverWhitelist) {
            return;
        }
        const stamp = serverWhitelist.updated_at || null;
        if (!state.cloneWhitelistLoaded || stamp !== state.cloneWhitelistStamp) {
            state.cloneWhitelistDraft = Array.isArray(serverWhitelist.entries)
                ? serverWhitelist.entries.slice()
                : [];
            state.cloneWhitelistStamp = stamp;
            state.cloneWhitelistSource = serverWhitelist.source || "custom";
            state.cloneWhitelistLoaded = true;
        }
        renderCloneWhitelistList();
    }

    function addCloneWhitelistEntry() {
        const input = dom["clone-whitelist-input"];
        if (!input) {
            return;
        }
        const value = String(input.value || "").trim();
        if (!value) {
            return;
        }
        const entries = state.cloneWhitelistDraft || [];
        if (!entries.includes(value)) {
            state.cloneWhitelistDraft = [...entries, value];
        }
        input.value = "";
        setCloneWhitelistMessage("");
        renderCloneWhitelistList();
    }

    async function saveCloneWhitelist() {
        const entries = state.cloneWhitelistDraft || [];
        const args = ["set-clone-whitelist"];
        for (const entry of entries) {
            args.push("--entry", entry);
        }
        try {
            const payload = await runApi(args, { requireAdmin: true });
            state.cloneWhitelistLoaded = false;
            syncCloneWhitelist(payload.whitelist);
            setCloneWhitelistMessage(payload.message || "Whitelist saved.", "ok");
            showToast(payload.message || "Whitelist saved.", "ok");
        } catch (err) {
            setCloneWhitelistMessage(
                `Save failed: ${H.formatCockpitError(err)}`,
                "error"
            );
        }
    }

    async function resetCloneWhitelist() {
        try {
            const payload = await runApi(["set-clone-whitelist", "--reset"], {
                requireAdmin: true,
            });
            state.cloneWhitelistLoaded = false;
            syncCloneWhitelist(payload.whitelist);
            setCloneWhitelistMessage(payload.message || "Whitelist reset.", "ok");
            showToast(payload.message || "Whitelist reset.", "ok");
        } catch (err) {
            setCloneWhitelistMessage(
                `Reset failed: ${H.formatCockpitError(err)}`,
                "error"
            );
        }
    }

    function cloneChangeSelection(clone) {
        if (!state.cloneChangesSelected[clone]) {
            state.cloneChangesSelected[clone] = new Set();
        }
        return state.cloneChangesSelected[clone];
    }

    function onCloneChangesTabActivated() {
        for (const item of state.cloneChangesStates || []) {
            maybeFetchCloneChangesReport(item);
        }
        if (state.status) {
            const cc = state.status.clone_changes || {};
            if (cc.whitelist) {
                syncCloneWhitelist(cc.whitelist);
            }
            renderTabCloneChanges(state.status);
        }
    }

    function maybeFetchCloneChangesReport(item) {
        const clone = item && item.clone;
        if (!clone) {
            return;
        }
        const summary = item.report || null;
        if (!summary) {
            delete state.cloneChangesReports[clone];
            return;
        }
        const loaded = state.cloneChangesReports[clone];
        if (
            loaded &&
            loaded.scanned_at === summary.scanned_at &&
            (loaded.last_merge_at || null) === (summary.last_merge_at || null)
        ) {
            return;
        }
        if (state.cloneChangesFetching[clone]) {
            return;
        }
        state.cloneChangesFetching[clone] = true;
        runApi(["clone-changes-report", "--clone", clone], { requireAdmin: false })
            .then((payload) => {
                state.cloneChangesReports[clone] = payload.report || null;
                if (state.status && state.activeTab === "clone-changes") {
                    renderTabCloneChanges(state.status);
                }
            })
            .catch((err) => {
                console.warn(`Unable to load clone change report for ${clone}:`, err);
            })
            .finally(() => {
                state.cloneChangesFetching[clone] = false;
            });
    }

    function formatHoldRemaining(item) {
        const hold = (item && item.hold) || {};
        if (!hold.active) {
            return "";
        }
        let remaining = Number(hold.remaining_sec);
        if (!Number.isFinite(remaining) && hold.hold_until_iso) {
            remaining = (Date.parse(hold.hold_until_iso) - Date.now()) / 1000;
        }
        if (!Number.isFinite(remaining) || remaining <= 0) {
            return "hold ending";
        }
        const total = Math.ceil(remaining);
        const mins = Math.floor(total / 60);
        const secs = total % 60;
        return mins > 0 ? `${mins}m ${String(secs).padStart(2, "0")}s` : `${secs}s`;
    }

    function refreshCloneChangesSoon() {
        window.setTimeout(() => {
            refreshStatus({ quiet: true });
        }, 900);
    }

    function updateCloneMergeButton(clone) {
        const button = document.querySelector(
            `[data-clone-merge="${CSS.escape(clone)}"]`
        );
        if (!button) {
            return;
        }
        const count = cloneChangeSelection(clone).size;
        button.textContent = count > 0 ? `Merge ${count} Selected File(s)` : "Merge Selected Files";
        const busy = state.busyAction || isJobRunning() || state.cloneChangesBusy;
        if (count === 0 || busy) {
            button.disabled = true;
        } else if (button.dataset.canEdit === "true") {
            button.disabled = false;
        }
    }

    function setCloneFolderSelection(clone, paths, checked) {
        const selection = cloneChangeSelection(clone);
        for (const path of paths) {
            if (checked) {
                selection.add(path);
            } else {
                selection.delete(path);
            }
        }
        updateCloneMergeButton(clone);
    }

    function buildCloneChangeRow(clone, item, canEdit, busy) {
        const row = document.createElement("div");
        row.className = "clone-change-row";

        const label = document.createElement("label");
        label.className = "check-label check-label-sm clone-change-label";
        const checkbox = document.createElement("input");
        checkbox.type = "checkbox";
        const rel = String(item.path || "");
        const status = String(item.status || "blocked");
        const eligible = status === "eligible";
        checkbox.disabled = !canEdit || !eligible || busy;
        checkbox.checked = eligible && cloneChangeSelection(clone).has(rel);
        checkbox.dataset.path = rel;
        checkbox.addEventListener("change", () => {
            if (!eligible) {
                checkbox.checked = false;
                return;
            }
            const selection = cloneChangeSelection(clone);
            if (checkbox.checked) {
                selection.add(rel);
            } else {
                selection.delete(rel);
            }
            const groupEl = row.closest("details.clone-change-group");
            if (groupEl) {
                const folderCb = groupEl.querySelector("summary input[type='checkbox']");
                const rowBoxes = Array.from(
                    groupEl.querySelectorAll("input[data-path]:not(:disabled)")
                );
                if (folderCb && rowBoxes.length > 0) {
                    const checkedCount = rowBoxes.filter((cb) => cb.checked).length;
                    folderCb.checked = checkedCount === rowBoxes.length;
                    folderCb.indeterminate = checkedCount > 0 && checkedCount < rowBoxes.length;
                }
            }
            updateCloneMergeButton(clone);
        });
        label.appendChild(checkbox);

        const code = document.createElement("code");
        code.textContent = rel.split("/").pop() || rel;
        code.title = rel;
        label.appendChild(code);
        row.appendChild(label);

        const meta = document.createElement("span");
        meta.className = "clone-change-meta";
        meta.appendChild(createPill(status, eligible ? "ok" : status === "merged" ? "info" : "warn"));
        if (item.change === "new") {
            meta.appendChild(createPill("new", "info"));
        } else if (item.change === "modified") {
            meta.appendChild(createPill("modified", "neutral"));
        }
        if (item.verified) {
            meta.appendChild(createPill("vendor verified", "ok"));
        }
        const size = Number(item.size || 0);
        if (size > 0) {
            const sizeSpan = document.createElement("span");
            sizeSpan.className = "muted";
            sizeSpan.textContent = H.formatBytes(size);
            meta.appendChild(sizeSpan);
        }
        if (item.reason) {
            const reason = document.createElement("span");
            reason.className = "muted clone-change-reason";
            reason.textContent = item.reason;
            reason.title = item.reason;
            meta.appendChild(reason);
        }
        row.appendChild(meta);
        return row;
    }

    function buildCloneChangeGroup(clone, dir, items, canEdit, busy) {
        const details = document.createElement("details");
        details.className = "clone-change-group";
        const key = `${clone}:${dir}`;
        details.open = state.cloneChangesCollapsed[key] !== true;
        details.addEventListener("toggle", () => {
            state.cloneChangesCollapsed[key] = !details.open;
        });

        const summary = document.createElement("summary");
        const eligiblePaths = items
            .filter((item) => item.status === "eligible")
            .map((item) => String(item.path || ""));
        const folderLabel = document.createElement("label");
        folderLabel.className = "check-label check-label-sm clone-change-folder-label";
        const folderCheck = document.createElement("input");
        folderCheck.type = "checkbox";
        folderCheck.disabled = !canEdit || busy || eligiblePaths.length === 0;
        const selected = cloneChangeSelection(clone);
        folderCheck.checked =
            eligiblePaths.length > 0 && eligiblePaths.every((p) => selected.has(p));
        folderCheck.indeterminate =
            eligiblePaths.some((p) => selected.has(p)) && !folderCheck.checked;
        folderCheck.addEventListener("click", (event) => event.stopPropagation());
        folderCheck.addEventListener("change", () => {
            folderCheck.indeterminate = false;
            setCloneFolderSelection(clone, eligiblePaths, folderCheck.checked);
            for (const row of details.querySelectorAll("input[data-path]:not(:disabled)")) {
                row.checked = folderCheck.checked;
            }
        });
        folderLabel.appendChild(folderCheck);
        const folderName = document.createElement("code");
        folderName.textContent = dir || "(volume root)";
        folderLabel.appendChild(folderName);
        summary.appendChild(folderLabel);

        const count = document.createElement("span");
        count.className = "muted";
        count.textContent = `${eligiblePaths.length} mergeable / ${items.length} changed`;
        summary.appendChild(count);
        details.appendChild(summary);

        const body = document.createElement("div");
        body.className = "clone-change-group-body";
        for (const item of items) {
            body.appendChild(buildCloneChangeRow(clone, item, canEdit, busy));
        }
        details.appendChild(body);
        return details;
    }

    function buildCloneChangeSection(item, st, canEdit, busy) {
        const clone = item.clone;
        const report = state.cloneChangesReports[clone];
        const summary = item.report || null;
        const protection = item.protection || {};
        const autoMerge = item.auto_merge || {};
        const hold = item.hold || {};
        if (report && Array.isArray(report.files)) {
            const mergeable = new Set(
                report.files
                    .filter((file) => file.status === "eligible")
                    .map((file) => String(file.path || ""))
            );
            const selection = cloneChangeSelection(clone);
            for (const stale of Array.from(selection)) {
                if (!mergeable.has(stale)) {
                    selection.delete(stale);
                }
            }
        }

        const card = document.createElement("article");
        card.className = "card card-full clone-change-card";
        card.dataset.clone = clone;

        const header = document.createElement("div");
        header.className = "card-header clone-change-header";
        const titleWrap = document.createElement("div");
        const title = document.createElement("h2");
        title.appendChild(document.createTextNode("Clone "));
        const code = document.createElement("code");
        code.textContent = clone;
        title.appendChild(code);
        titleWrap.appendChild(title);
        const note = document.createElement("p");
        note.className = "helper-text";
        if (hold.active) {
            note.textContent = `Review hold active — auto-refresh in ${formatHoldRemaining(item)} (until ${hold.hold_until_iso || "?"}).`;
        } else if (autoMerge.enabled && protection.enabled) {
            note.textContent = "Auto-merge is ON: the next disconnect merges whitelisted assets, then holds the clone for review.";
        } else if (autoMerge.enabled) {
            note.textContent = "Auto-merge is ON: the next disconnect merges whitelisted assets, then refreshes the clone from the master.";
        } else if (protection.enabled) {
            note.textContent = "Review protection is ON: the next client disconnect is held for the configured review window (default 30 minutes).";
        } else {
            note.textContent = "Review protection is OFF: disconnected clones refresh automatically.";
        }
        titleWrap.appendChild(note);
        header.appendChild(titleWrap);

        const pills = document.createElement("div");
        pills.className = "pill-group";
        pills.appendChild(createPill(protection.enabled ? "review ON" : "review OFF", protection.enabled ? "ok" : "neutral"));
        pills.appendChild(createPill(autoMerge.enabled ? "auto-merge ON" : "auto-merge OFF", autoMerge.enabled ? "info" : "neutral"));
        if (hold.active) {
            pills.appendChild(createPill(`HOLD ${formatHoldRemaining(item)}`, "warn"));
        }
        if (summary) {
            pills.appendChild(
                createPill(
                    `${summary.eligible_count || 0} mergeable / ${summary.file_count || 0} changed`,
                    summary.eligible_count > 0 ? "info" : "neutral"
                )
            );
        }
        header.appendChild(pills);
        card.appendChild(header);

        const body = document.createElement("div");
        body.className = "card-body";

        const toolbar = document.createElement("div");
        toolbar.className = "clone-change-toolbar";

        const toggleRow = document.createElement("div");
        toggleRow.className = "clone-change-toggles";

        const toggleLabel = document.createElement("label");
        toggleLabel.className = "switch-row clone-change-toggle";
        const toggle = document.createElement("input");
        toggle.type = "checkbox";
        toggle.checked = Boolean(protection.enabled);
        toggle.disabled = !canEdit;
        toggle.addEventListener("change", async () => {
            try {
                await runApi(
                    [
                        "set-clone-protection",
                        "--clone",
                        clone,
                        "--enabled",
                        toggle.checked ? "true" : "false",
                    ],
                    { requireAdmin: true }
                );
                showToast(
                    `Review protection ${toggle.checked ? "enabled" : "disabled"} for ${clone}.`,
                    "ok"
                );
                refreshCloneChangesSoon();
            } catch (err) {
                toggle.checked = !toggle.checked;
                showToast(`Failed to change review protection: ${H.formatCockpitError(err)}`, "error");
            }
        });
        toggleLabel.appendChild(toggle);
        const toggleText = document.createElement("span");
        toggleText.textContent = "Hold disconnected clone for review";
        toggleLabel.appendChild(toggleText);
        toggleRow.appendChild(toggleLabel);

        const autoLabel = document.createElement("label");
        autoLabel.className = "switch-row clone-change-toggle";
        const autoToggle = document.createElement("input");
        autoToggle.type = "checkbox";
        autoToggle.checked = Boolean(autoMerge.enabled);
        autoToggle.disabled = !canEdit;
        autoToggle.addEventListener("change", async () => {
            try {
                await runApi(
                    [
                        "set-clone-auto-merge",
                        "--clone",
                        clone,
                        "--enabled",
                        autoToggle.checked ? "true" : "false",
                    ],
                    { requireAdmin: true }
                );
                showToast(
                    `Auto-merge ${autoToggle.checked ? "enabled" : "disabled"} for ${clone}.`,
                    "ok"
                );
                refreshCloneChangesSoon();
            } catch (err) {
                autoToggle.checked = !autoToggle.checked;
                showToast(`Failed to change auto-merge: ${H.formatCockpitError(err)}`, "error");
            }
        });
        autoLabel.appendChild(autoToggle);
        const autoText = document.createElement("span");
        autoText.textContent = "Auto-merge whitelist changes after disconnect";
        autoLabel.appendChild(autoText);
        toggleRow.appendChild(autoLabel);

        toolbar.appendChild(toggleRow);

        const buttonRow = document.createElement("div");
        buttonRow.className = "btn-row";

        const scanBtn = document.createElement("button");
        scanBtn.type = "button";
        scanBtn.className = "btn btn-sm btn-secondary";
        scanBtn.textContent = summary ? "Re-scan Changes" : "Scan Changes";
        scanBtn.disabled = !canEdit || busy;
        scanBtn.addEventListener("click", async () => {
            scanBtn.disabled = true;
            try {
                await runApi(["scan-clone-changes", "--clone", clone], { requireAdmin: true });
                showToast(`Whole-clone scan started for ${clone}.`, "ok");
                refreshCloneChangesSoon();
            } catch (err) {
                showToast(`Scan failed to start: ${H.formatCockpitError(err)}`, "error");
            } finally {
                scanBtn.disabled = false;
            }
        });
        buttonRow.appendChild(scanBtn);

        const stopBtn = document.createElement("button");
        stopBtn.type = "button";
        stopBtn.className = "btn btn-sm btn-danger";
        stopBtn.textContent = "Stop Scan";
        stopBtn.disabled = !canEdit || !state.cloneChangesBusy;
        stopBtn.addEventListener("click", async () => {
            stopBtn.disabled = true;
            try {
                const payload = await runApi(
                    ["cancel-scan-clone-changes", "--clone", clone],
                    { requireAdmin: true }
                );
                showToast(payload.message || `Stop requested for ${clone}.`, "warn");
                refreshCloneChangesSoon();
            } catch (err) {
                showToast(`Stop request failed: ${H.formatCockpitError(err)}`, "error");
                stopBtn.disabled = false;
            }
        });
        buttonRow.appendChild(stopBtn);

        const selectBtn = document.createElement("button");
        selectBtn.type = "button";
        selectBtn.className = "btn btn-sm btn-ghost";
        selectBtn.textContent = "Select All Mergeable";
        selectBtn.disabled = !canEdit || busy || !report || !summary || !summary.eligible_count;
        selectBtn.addEventListener("click", () => {
            const selection = cloneChangeSelection(clone);
            for (const file of (report && report.files) || []) {
                if (file.status === "eligible") {
                    selection.add(String(file.path || ""));
                }
            }
            renderTabCloneChanges(st);
        });
        buttonRow.appendChild(selectBtn);

        const mergeBtn = document.createElement("button");
        mergeBtn.type = "button";
        mergeBtn.className = "btn btn-sm btn-primary";
        mergeBtn.dataset.cloneMerge = clone;
        mergeBtn.dataset.canEdit = canEdit ? "true" : "false";
        mergeBtn.textContent = summary && summary.eligible_count
            ? "Merge Selected Files"
            : "Nothing To Merge";
        mergeBtn.disabled = !canEdit || busy || !summary || !summary.eligible_count;
        mergeBtn.addEventListener("click", () => {
            const selected = Array.from(cloneChangeSelection(clone));
            if (!selected.length) {
                showToast("Select at least one mergeable file first.", "warn");
                return;
            }
            openConfirmModal(
                `Merge ${selected.length} File(s) From ${clone}?`,
                "Only policy-approved game data is copied. Whitelisted paths may overwrite existing master files; other existing files are never overwritten unless a trusted vendor hash matches. No files are deleted.",
                "Merge Safely",
                () => {
                    const args = ["merge-clone-changes", "--clone", clone];
                    for (const rel of selected) {
                        args.push("--path", rel);
                    }
                    runMutatingAction("Merge clone changes", args, (payload) => {
                        cloneChangeSelection(clone).clear();
                        showToast(payload.message || `Merge started for ${clone}.`, "ok");
                        window.setTimeout(refreshCloneChangesSoon, 400);
                    });
                },
                false
            );
        });
        buttonRow.appendChild(mergeBtn);

        const discardBtn = document.createElement("button");
        discardBtn.type = "button";
        discardBtn.className = "btn btn-sm btn-danger";
        discardBtn.textContent = "Discard Changes & Refresh";
        discardBtn.disabled = !canEdit || busy;
        discardBtn.addEventListener("click", () => {
            openConfirmModal(
                `Discard changes in ${clone}?`,
                "The review hold is cleared and the clone is recreated from the master volume. Unmerged client changes will be lost.",
                "Discard & Refresh",
                () => {
                    runMutatingAction(
                        "Discard clone changes",
                        ["discard-clone-changes", "--clone", clone],
                        (payload) => {
                            cloneChangeSelection(clone).clear();
                            showToast(payload.message || `Discard started for ${clone}.`, "warn");
                        }
                    );
                },
                true
            );
        });
        buttonRow.appendChild(discardBtn);

        toolbar.appendChild(buttonRow);
        body.appendChild(toolbar);

        if (summary && summary.error) {
            const err = document.createElement("div");
            err.className = "alert alert-warning";
            err.textContent = summary.error;
            body.appendChild(err);
        }
        if (summary && summary.truncated) {
            const truncated = document.createElement("div");
            truncated.className = "alert alert-warning";
            truncated.textContent =
                "The change report hit the server file cap. The scan stopped collecting new entries; narrow the scan roots or review the listed files first.";
            body.appendChild(truncated);
        }
        if (summary && summary.cancelled) {
            const cancelled = document.createElement("div");
            cancelled.className = "alert alert-warning";
            cancelled.textContent =
                "The last scan was stopped early. The partial report below is safe to review, but it may not include every change.";
            body.appendChild(cancelled);
        }

        if (!summary) {
            const empty = document.createElement("p");
            empty.className = "muted";
            empty.textContent = "No scan report yet. Disconnect the client and click Scan Changes.";
            body.appendChild(empty);
        } else if (!report) {
            const loading = document.createElement("p");
            loading.className = "muted";
            loading.textContent = "Loading changed-file details...";
            body.appendChild(loading);
        } else if (!(report.files || []).length) {
            const empty = document.createElement("p");
            empty.className = "muted";
            empty.textContent = summary.error || "No changed files were found.";
            body.appendChild(empty);
        } else {
            const groups = new Map();
            for (const file of report.files) {
                const rel = String(file.path || "");
                const slash = rel.lastIndexOf("/");
                const dir = slash >= 0 ? rel.slice(0, slash) : "";
                if (!groups.has(dir)) {
                    groups.set(dir, []);
                }
                groups.get(dir).push(file);
            }
            const groupKeys = Array.from(groups.keys()).sort((a, b) => a.localeCompare(b));
            for (const dir of groupKeys) {
                body.appendChild(
                    buildCloneChangeGroup(clone, dir, groups.get(dir), canEdit, busy)
                );
            }
        }

        card.appendChild(body);
        updateCloneMergeButton(clone);
        return card;
    }

    function renderTabCloneChanges(st) {
        if (state.activeTab !== "clone-changes") {
            return;
        }
        const cc = st.clone_changes || {};
        state.cloneChangesStates = cc.clones || [];
        state.cloneChangesBusy = Boolean(cc.busy);
        syncCloneWhitelist(cc.whitelist);

        const container = dom["clone-changes-sections"];
        const canEdit = hasAdminAccess();
        const busy = state.busyAction || isJobRunning() || Boolean(cc.busy);
        const notice = dom["clone-changes-notice"];
        if (notice) {
            if (cc.busy) {
                notice.textContent = "A clone scan or merge is currently running. Other actions are disabled.";
            } else if (!canEdit) {
                notice.textContent = "Enable Administrative Access to scan or merge clone changes.";
            } else {
                notice.textContent =
                    "Scan is read-only. Merge copies only selected, re-validated game data and never deletes files.";
            }
        }
        if (!state.cloneChangesStates.length) {
            const empty = document.createElement("article");
            empty.className = "card card-full";
            const body = document.createElement("div");
            body.className = "card-body muted";
            body.textContent = "No clones are configured in the watcher configuration.";
            empty.appendChild(body);
            container.replaceChildren(empty);
            return;
        }
        const cards = state.cloneChangesStates.map((item) =>
            buildCloneChangeSection(item, st, canEdit, busy)
        );
        container.replaceChildren(...cards);
        for (const item of state.cloneChangesStates) {
            maybeFetchCloneChangesReport(item);
        }
    }

    // -----------------------------------------------------------------------
    // Tabs 2, 3, 4: Steam, HoYoPlay & Windows VM
    // -----------------------------------------------------------------------

    function setRefreshClonesPref(checked) {
        const val = Boolean(checked);
        state.refreshClonesAfterOp = val;
        for (const cb of [
            dom["steam-refresh-clones"],
            dom["hoyo-refresh-clones"],
            dom["vm-refresh-clones"],
        ]) {
            if (cb) {
                cb.checked = val;
            }
        }
    }

    function collectMasterNotices(st) {
        const m = st.master || {};
        const notices = [];
        if (!m.quiescent && m.detail) {
            notices.push(m.detail);
        }
        if (state.gamesCatalogWarning) {
            notices.push(state.gamesCatalogWarning);
        }
        if (isJobRunning()) {
            const job = st.active_job || {};
            notices.push(
                job.unit
                    ? `Waiting for ${job.unit} to finish before scanning or starting another task.`
                    : "Another task holds the updater lock."
            );
        }
        return notices;
    }

    function renderScanToolbar(st, cfg) {
        const canEdit = hasAdminAccess();
        const busy = state.busyAction || isJobRunning();
        const mutatingDisabled = !canEdit || busy || state.gamesScanning;
        const m = st.master || {};

        setPill(
            cfg.masterBadge,
            m.quiescent ? "Master: QUIESCENT" : `Master: BUSY (${m.vm_state || "open"})`,
            m.quiescent ? "ok" : "warn"
        );
        cfg.lastScannedEl.textContent = state.gamesScanning
            ? "Scanning..."
            : (state.gamesLastScannedIso || "Not scanned yet");

        const notices = collectMasterNotices(st);
        cfg.noticeEl.textContent = notices.join(" | ");
        cfg.noticeEl.hidden = notices.length === 0;

        cfg.scanBtn.disabled = !canEdit || busy || state.gamesScanning || !m.quiescent;
        cfg.scanBtn.textContent = state.gamesScanning ? "Scanning..." : cfg.scanLabel;
        if (cfg.updateBtn) {
            cfg.updateBtn.disabled = mutatingDisabled;
        }
        return { canEdit, busy, mutatingDisabled };
    }

    function renderTabSteam(st) {
        if (!st) {
            return;
        }
        const { canEdit, busy, mutatingDisabled } = renderScanToolbar(st, {
            masterBadge: dom["steam-master-badge"],
            lastScannedEl: dom["steam-last-scanned"],
            noticeEl: dom["steam-status-notice"],
            scanBtn: dom["btn-steam-scan"],
            scanLabel: "Scan Steam",
            updateBtn: dom["btn-steam-update-all"],
        });

        dom["btn-steam-browse"].disabled = state.steamBrowsing;
        dom["btn-steam-install"].disabled = mutatingDisabled;

        renderIntervalScheduleCard(st, "steam");
        renderSteamInstalledTable(canEdit, busy);
        renderSteamBrowseTable(canEdit, busy);
        if (state.steamDlcModalOpen) {
            renderSteamDlcModal();
        }
    }

    function renderTabHoyo(st) {
        if (!st) {
            return;
        }
        const { canEdit, busy, mutatingDisabled } = renderScanToolbar(st, {
            masterBadge: dom["hoyo-master-badge"],
            lastScannedEl: dom["hoyo-last-scanned"],
            noticeEl: dom["hoyo-status-notice"],
            scanBtn: dom["btn-hoyo-scan"],
            scanLabel: "Scan Installed",
            updateBtn: dom["btn-hoyo-update-all"],
        });

        dom["btn-hoyo-reload-catalog"].disabled = state.hoyoLoadingCatalog || state.gamesScanning;
        dom["btn-hoyo-direct-install"].disabled = mutatingDisabled;

        renderIntervalScheduleCard(st, "hoyo");
        renderHoyoGamesTable(canEdit, busy);
    }

    function renderVmGamesTable(st, canEdit, busy) {
        const tbody = dom["vm-games-tbody"];
        const vm = st.vm || {};
        const games = Array.isArray(vm.games) ? vm.games : [];
        dom["vm-games-count-badge"].textContent = `${games.length} game${games.length === 1 ? "" : "s"}`;

        if (!games.length) {
            const tr = document.createElement("tr");
            const td = document.createElement("td");
            td.colSpan = 5;
            td.className = "empty-cell";
            td.textContent = "No Windows VM games configured.";
            tr.replaceChildren(td);
            tbody.replaceChildren(tr);
            return;
        }

        const nowMs = st.generated_at_epoch_ms || Date.now();
        const mutatingDisabled = !canEdit || busy || state.gamesScanning;
        const rows = games.map((game) => {
            const tr = document.createElement("tr");

            const tdName = document.createElement("td");
            const strong = document.createElement("strong");
            strong.textContent = game.name || game.id || "VM Game";
            tdName.appendChild(strong);
            if (game.description) {
                const desc = document.createElement("div");
                desc.className = "helper-text";
                desc.textContent = game.description;
                tdName.appendChild(desc);
            }
            tr.appendChild(tdName);

            const tdLauncher = document.createElement("td");
            tdLauncher.textContent = game.launcher || "-";
            const vmSub = document.createElement("div");
            vmSub.className = "helper-text";
            vmSub.textContent = `VM: ${game.vm_name || vm.name || "tiny10"}`;
            tdLauncher.appendChild(vmSub);
            tr.appendChild(tdLauncher);

            const tdPhase = document.createElement("td");
            tdPhase.appendChild(createPill(game.phase || "fco", "info"));
            if (game.script) {
                const scriptLine = document.createElement("div");
                scriptLine.className = "helper-text";
                const code = document.createElement("code");
                code.textContent = game.script;
                scriptLine.appendChild(code);
                if (game.script_exists === false) {
                    scriptLine.append(" (missing)");
                }
                tdPhase.appendChild(scriptLine);
            }
            tr.appendChild(tdPhase);

            const tdLast = document.createElement("td");
            if (game.last_log && game.last_log.name) {
                const logName = document.createElement("div");
                logName.textContent = game.last_log.name;
                tdLast.appendChild(logName);
                const rel = document.createElement("div");
                rel.className = "helper-text";
                rel.textContent = H.formatRelativeTime(game.last_log.mtime_epoch_ms, nowMs);
                tdLast.appendChild(rel);
            } else {
                tdLast.textContent = "No run logs yet";
            }
            tr.appendChild(tdLast);

            const tdAct = document.createElement("td");
            tdAct.className = "col-actions";
            const group = document.createElement("div");
            group.className = "action-group";
            const phaseName = game.phase || "fco";
            const jobModel = H.buildJobProgressModel(st.active_job, st.job_progress);
            const vmRunningJob = Boolean(jobModel.active && jobModel.phase === phaseName);
            if (vmRunningJob) {
                tr.className = jobModel.cancelling ? "row-cancelling" : "row-installing";
                tdPhase.appendChild(buildInlineJobProgressEl(jobModel));
            }

            if (vmRunningJob) {
                group.appendChild(createCancelJobButton(jobModel, canEdit));
            } else {
                const btnUpdate = document.createElement("button");
                btnUpdate.type = "button";
                btnUpdate.className = "btn btn-sm btn-primary";
                btnUpdate.textContent = "Update Now";
                btnUpdate.disabled = mutatingDisabled;
                btnUpdate.addEventListener("click", () => {
                    triggerForceUpdate({
                        phases: [phaseName],
                        dryRun: false,
                        noFstrim: false,
                        cloneMode: state.refreshClonesAfterOp ? "refresh" : "skip",
                    });
                });
                group.appendChild(btnUpdate);
            }

            const btnDry = document.createElement("button");
            btnDry.type = "button";
            btnDry.className = "btn btn-sm btn-secondary";
            btnDry.textContent = "Dry Run";
            btnDry.disabled = mutatingDisabled;
            btnDry.addEventListener("click", () => {
                triggerForceUpdate({
                    phases: [phaseName],
                    dryRun: true,
                    noFstrim: false,
                    cloneMode: state.refreshClonesAfterOp ? "refresh" : "skip",
                });
            });

            group.appendChild(btnDry);

            if (game.last_log && game.last_log.name) {
                const btnLog = document.createElement("button");
                btnLog.type = "button";
                btnLog.className = "btn btn-sm btn-ghost";
                btnLog.textContent = "View Last Log";
                btnLog.addEventListener("click", () => {
                    dom["vm-log-source"].value = "file";
                    dom["vm-log-file-select"].value = game.last_log.name;
                    loadVmLog({ quiet: false });
                });
                group.appendChild(btnLog);
            }

            tdAct.appendChild(group);
            tr.appendChild(tdAct);
            return tr;
        });

        tbody.replaceChildren(...rows);
    }

    function renderTabVm(st) {
        if (!st) {
            return;
        }
        const canEdit = hasAdminAccess();
        const busy = state.busyAction || isJobRunning() || state.gamesScanning;
        const m = st.master || {};
        const vm = st.vm || {};
        const vmState = vm.state || m.vm_state || "UNKNOWN";
        const vmVariant = vmState === "STOPPED" ? "ok" : vmState === "RUNNING" ? "info" : "warn";

        setPill(dom["vm-state-badge"], vmState, vmVariant);
        dom["vm-name-text"].textContent = vm.name || m.vm_name || "tiny10";
        dom["vm-host-mount-text"].textContent = m.host_mounted
            ? `MOUNTED (${m.mount_dir || "/mnt/game_master"})`
            : "Unmounted";
        dom["vm-safety-detail"].textContent = m.detail || "-";

        dom["btn-vm-start"].disabled = !canEdit || busy || vmState === "RUNNING";
        dom["btn-vm-stop"].disabled = !canEdit || busy || vmState === "STOPPED";
        dom["btn-vm-force-stop"].disabled = !canEdit || busy || vmState === "STOPPED";
        dom["btn-vm-update-all"].disabled = !canEdit || busy;
        dom["btn-vm-dry-run"].disabled = !canEdit || busy;

        renderVmScheduleCard(st);
        renderVmGamesTable(st, canEdit, busy);

        const logs = Array.isArray(vm.logs) ? vm.logs : [];
        const fileSelect = dom["vm-log-file-select"];
        const prevChoice = fileSelect.value;
        if (!logs.length) {
            const opt = document.createElement("option");
            opt.value = "";
            opt.textContent = "(no archived logs)";
            fileSelect.replaceChildren(opt);
        } else {
            const opts = logs.map((entry) => {
                const opt = document.createElement("option");
                opt.value = entry.name;
                opt.textContent = `${entry.name} (${H.formatBytes(entry.size_bytes)})`;
                return opt;
            });
            fileSelect.replaceChildren(...opts);
            if (prevChoice && logs.some((e) => e.name === prevChoice)) {
                fileSelect.value = prevChoice;
            }
        }
        dom["vm-log-file-wrap"].hidden = dom["vm-log-source"].value !== "file";
    }

    function renderMasterIscsiControls(st) {
        const m = st.master || {};
        const iscsi = m.iscsi || {};
        const canEdit = hasAdminAccess();
        const busy = state.busyAction || isJobRunning() || state.gamesScanning;
        const exposed = Boolean(iscsi.exposed);
        const activeSessions = Array.isArray(iscsi.active_sessions) ? iscsi.active_sessions : [];
        const liveTargets = Array.isArray(iscsi.targets) ? iscsi.targets : [];
        const savedTargets = Array.isArray(iscsi.saved_targets) ? iscsi.saved_targets : [];
        const liveBackstores = Array.isArray(iscsi.backstores) ? iscsi.backstores : [];
        const savedBackstores = Array.isArray(iscsi.saved_backstores) ? iscsi.saved_backstores : [];

        let badgeText = "Unexposed";
        let badgeVariant = "ok";
        if (exposed && activeSessions.length > 0) {
            badgeText = "Exposed (ACTIVE)";
            badgeVariant = "warn";
        } else if (exposed) {
            badgeText = "Exposed (Idle)";
            badgeVariant = "info";
        }
        setPill(dom["master-iscsi-badge"], badgeText, badgeVariant);
        setPill(dom["steam-iscsi-badge"], `iSCSI: ${badgeText}`, badgeVariant);
        setPill(dom["hoyo-iscsi-badge"], `iSCSI: ${badgeText}`, badgeVariant);
        setPill(dom["vm-iscsi-badge"], badgeText, badgeVariant);

        let targetLine = "No saved LIO target backup";
        if (exposed) {
            const targetDesc = liveTargets.length
                ? liveTargets.join(", ")
                : (liveBackstores.join(", ") || "LIO backstore active");
            targetLine = activeSessions.length
                ? `Target: ${targetDesc} · Session: ${activeSessions.join("; ")}`
                : `Target: ${targetDesc}`;
        } else if (iscsi.has_saved_backup) {
            const savedDesc = savedTargets.length
                ? savedTargets.join(", ")
                : (savedBackstores.join(", ") || "Saved backup ready");
            targetLine = `Saved target: ${savedDesc}`;
        }
        dom["master-iscsi-target"].textContent = targetLine;
        dom["vm-iscsi-target"].textContent = targetLine;
        if (dom["btn-master-edit-iqn"]) {
            const masterTargets = exposed ? liveTargets : savedTargets;
            dom["btn-master-edit-iqn"].disabled =
                !canEdit || busy || (!exposed && !iscsi.has_saved_backup) || masterTargets.length === 0;
            dom["btn-master-edit-iqn"].title = masterTargets.length
                ? `Change iSCSI target IQN for ${m.vg}/${m.lv}`
                : "No live or saved LIO target configured for master LV";
        }

        let disabled = false;
        let reason = "";
        if (!canEdit) {
            disabled = true;
            reason = "Enable Administrative Access in Cockpit to change iSCSI export";
        } else if (busy) {
            disabled = true;
            reason = "Wait for the current operation to finish";
        } else if (exposed && !iscsi.can_unexpose) {
            disabled = true;
            reason = "Disconnect active iSCSI client session before unexposing";
        } else if (!exposed && !iscsi.can_expose) {
            disabled = true;
            reason = "No saved LIO target backup found (configure targetcli for lv_game_master first)";
        } else if (!exposed && !m.quiescent) {
            disabled = true;
            reason = m.detail || "Master volume must be quiescent before exposing";
        } else {
            reason = exposed
                ? "Unexpose lv_game_master from LIO iSCSI (saves config for quick re-expose)"
                : "Re-expose saved LIO iSCSI target for lv_game_master";
        }

        for (const toggleEl of [
            dom["toggle-master-expose"],
            dom["steam-toggle-master-expose"],
            dom["hoyo-toggle-master-expose"],
            dom["vm-toggle-master-expose"],
        ]) {
            toggleEl.checked = exposed;
            toggleEl.disabled = disabled;
            toggleEl.title = reason;
            if (toggleEl.parentElement) {
                toggleEl.parentElement.title = reason;
            }
        }
    }

    function renderMasterMaintenanceControl(st) {
        const maint = ((st && st.maintenance_mounts) || {}).master || {};
        const cb = dom["toggle-master-maintenance"];
        if (!cb) {
            return;
        }
        const canEdit = hasAdminAccess();
        const busy =
            state.busyAction ||
            isJobRunning() ||
            state.gamesScanning ||
            state.cloneChangesBusy;
        const active = Boolean(maint.mounted || maint.managed);
        cb.checked = active;
        cb.disabled = !canEdit || busy || (!active && !maint.can_mount);

        let note = maint.reason || "";
        if (maint.mounted) {
            note = `Mounted at ${maint.mount_dir}${maint.read_only ? " (ro)" : " (rw)"}`;
        } else if (maint.managed) {
            note = "Stored export state found; switch OFF to restore it";
        } else if (!maint.can_mount && maint.reason) {
            note = maint.reason;
        }
        dom["master-maintenance-target"].textContent = note || "-";

        const reason = active
            ? `Unmount lv_game_master from ${maint.mount_dir || "the host"} and restore its iSCSI export`
            : maint.reason || "Mount lv_game_master on the host for maintenance";
        cb.title = !canEdit
            ? "Enable Administrative Access in Cockpit to change the maintenance mount"
            : reason;
        if (cb.parentElement) {
            cb.parentElement.title = cb.title;
        }
    }

    function renderSteamInstalledTable(canEdit, busy) {
        const tbody = dom["steam-installed-tbody"];
        const apps = state.steamGames || [];
        const st = state.status || {};
        const jobModel = H.buildJobProgressModel(st.active_job, st.job_progress);
        const existingIds = new Set(apps.map((a) => String(a.appid)));
        const syntheticPending = [];
        if (
            jobModel.active &&
            jobModel.targetType === "steam" &&
            jobModel.action === "install-steam"
        ) {
            for (const aid of jobModel.targetIds) {
                if (!existingIds.has(aid)) {
                    syntheticPending.push({
                        appid: aid,
                        name: (jobModel.targetIds.length === 1 && jobModel.targetName)
                            ? jobModel.targetName
                            : `App ${aid}`,
                        installdir: "",
                        local_buildid: "-",
                        state_flags: "0",
                        clean_state: false,
                        incomplete: true,
                        incomplete_reason: "",
                        branch: "public",
                        size_on_disk: 0,
                        dlcs: [],
                        _syntheticPending: true,
                    });
                }
            }
        }
        const displayApps = [...syntheticPending, ...apps];
        dom["steam-count-badge"].textContent = `${apps.length} game${apps.length === 1 ? "" : "s"}`;

        if (!state.gamesScannedOnce && !syntheticPending.length) {
            const tr = document.createElement("tr");
            const td = document.createElement("td");
            td.colSpan = 5;
            td.className = "empty-cell";
            td.textContent = state.gamesScanning
                ? "Scanning SteamLibrary on master volume..."
                : "Click \"Scan Steam\" to inspect SteamLibrary.";
            tr.replaceChildren(td);
            tbody.replaceChildren(tr);
            return;
        }

        if (!displayApps.length) {
            const tr = document.createElement("tr");
            const td = document.createElement("td");
            td.colSpan = 5;
            td.className = "empty-cell";
            td.textContent = "No Steam games installed in SteamLibrary.";
            tr.replaceChildren(td);
            tbody.replaceChildren(tr);
            return;
        }

        const mutatingDisabled = !canEdit || busy || state.gamesScanning;
        const rows = displayApps.map((app) => {
            const tr = document.createElement("tr");
            const rowState = H.classifySteamRowState(app, jobModel);
            if (rowState === "installing") {
                tr.className = "row-installing";
            } else if (rowState === "cancelling") {
                tr.className = "row-cancelling";
            } else if (rowState === "incomplete") {
                tr.className = "row-incomplete";
            }

            const tdId = document.createElement("td");
            const codeId = document.createElement("code");
            codeId.textContent = app.appid;
            tdId.appendChild(codeId);
            tr.appendChild(tdId);

            const tdName = document.createElement("td");
            const nameStrong = document.createElement("strong");
            nameStrong.textContent = app.name || `App ${app.appid}`;
            tdName.appendChild(nameStrong);
            if (app.installdir) {
                const folderDiv = document.createElement("div");
                folderDiv.className = "helper-text";
                folderDiv.textContent = `common/${app.installdir}`;
                tdName.appendChild(folderDiv);
            }
            if (rowState === "installing" || rowState === "cancelling") {
                tdName.appendChild(
                    createPill(
                        rowState === "cancelling" ? "Cancelling..." : `${jobModel.stageLabel}...`,
                        rowState === "cancelling" ? "warn" : "info"
                    )
                );
                tdName.appendChild(buildInlineJobProgressEl(jobModel));
            } else if (rowState === "incomplete") {
                tdName.appendChild(
                    createPill(
                        !app.clean_state && app.state_flags ? `Incomplete (${app.state_flags})` : "Incomplete",
                        "warn"
                    )
                );
                if (app.incomplete_reason) {
                    const reasonDiv = document.createElement("div");
                    reasonDiv.className = "helper-text";
                    reasonDiv.textContent = app.incomplete_reason;
                    tdName.appendChild(reasonDiv);
                }
            }
            tr.appendChild(tdName);

            const tdBuild = document.createElement("td");
            const branchLine = document.createElement("div");
            branchLine.textContent = `${app.branch || "public"} · build ${app.local_buildid || "0"}`;
            tdBuild.appendChild(branchLine);
            if (app.language) {
                const langDiv = document.createElement("div");
                langDiv.className = "helper-text";
                langDiv.textContent = `Language: ${app.language}`;
                tdBuild.appendChild(langDiv);
            }
            if (Array.isArray(app.dlcs) && app.dlcs.length > 0) {
                const dlcDiv = document.createElement("div");
                dlcDiv.className = "helper-text";
                dlcDiv.textContent = `DLCs: ${app.dlcs.join(", ")}`;
                tdBuild.appendChild(dlcDiv);
            }
            tr.appendChild(tdBuild);

            const tdSize = document.createElement("td");
            tdSize.textContent = app.size_on_disk > 0 ? H.formatBytes(app.size_on_disk) : "-";
            tr.appendChild(tdSize);

            const tdAct = document.createElement("td");
            tdAct.className = "col-actions";
            const group = document.createElement("div");
            group.className = "action-group";

            if (rowState === "installing" || rowState === "cancelling") {
                group.appendChild(createCancelJobButton(jobModel, canEdit));
            }

            if (!app._syntheticPending) {
                const btnDlcs = document.createElement("button");
                btnDlcs.type = "button";
                btnDlcs.className = "btn btn-sm btn-secondary";
                btnDlcs.textContent = "Free DLCs";
                btnDlcs.title = `Browse & install free DLCs for ${app.name} (${app.appid})`;
                btnDlcs.addEventListener("click", () => {
                    openSteamDlcModal({
                        appid: app.appid,
                        name: app.name,
                        branch: app.branch || "public",
                        installed: true,
                        installedDlcs: Array.isArray(app.dlcs) ? app.dlcs : [],
                    });
                });

                const btnModify = document.createElement("button");
                btnModify.type = "button";
                btnModify.className = "btn btn-sm btn-secondary";
                btnModify.textContent = "Modify";
                btnModify.disabled = mutatingDisabled;
                btnModify.title = `Modify branch, language, DLCs, or validate ${app.name} (${app.appid})`;
                btnModify.addEventListener("click", () => {
                    openSteamModifyModal(app);
                });

                const btnValidate = document.createElement("button");
                btnValidate.type = "button";
                btnValidate.className = rowState === "incomplete"
                    ? "btn btn-sm btn-primary"
                    : "btn btn-sm btn-secondary";
                btnValidate.textContent = rowState === "incomplete" ? "Resume / Repair" : "Validate";
                btnValidate.disabled = mutatingDisabled;
                btnValidate.title = `Verify or repair files for ${app.name} (${app.appid})`;
                btnValidate.addEventListener("click", () => {
                    confirmInstallSteam(
                        app.appid,
                        app.branch || "public",
                        true,
                        app.name,
                        "",
                        app.language || ""
                    );
                });

                const btnRemove = document.createElement("button");
                btnRemove.type = "button";
                btnRemove.className = "btn btn-sm btn-danger";
                btnRemove.textContent = "Remove";
                btnRemove.disabled = mutatingDisabled;
                btnRemove.title = `Uninstall ${app.name} (${app.appid})`;
                btnRemove.addEventListener("click", () => {
                    confirmUninstallSteam(app);
                });

                group.appendChild(btnDlcs);
                group.appendChild(btnModify);
                group.appendChild(btnValidate);
                group.appendChild(btnRemove);
            }
            tdAct.appendChild(group);
            tr.appendChild(tdAct);
            return tr;
        });

        tbody.replaceChildren(...rows);
    }

    function renderSteamBrowseTable(canEdit, busy) {
        const tbody = dom["steam-browse-tbody"];
        const items = state.steamBrowseItems || [];
        const mutatingDisabled = !canEdit || busy || state.gamesScanning;

        if (state.steamBrowsing) {
            dom["steam-browse-count-badge"].textContent = "Loading...";
        } else if (state.steamBrowseTotal > 0) {
            dom["steam-browse-count-badge"].textContent = `${state.steamBrowseTotal} results`;
        } else {
            dom["steam-browse-count-badge"].textContent = `${items.length} shown`;
        }

        const renderEmptyRow = (msg) => {
            const tr = document.createElement("tr");
            const td = document.createElement("td");
            td.colSpan = 5;
            td.className = "empty-cell";
            td.textContent = msg;
            tr.replaceChildren(td);
            tbody.replaceChildren(tr);
            dom["steam-browse-page-info"].textContent = "Showing 0 results";
            dom["btn-steam-browse-prev"].disabled = true;
            dom["btn-steam-browse-next"].disabled = true;
        };

        if (state.steamBrowsing && !items.length) {
            renderEmptyRow("Loading Steam Store catalog...");
            return;
        }
        if (state.steamBrowseError && !items.length) {
            renderEmptyRow(`Steam Store lookup failed: ${state.steamBrowseError}`);
            return;
        }
        if (!state.steamBrowseLoaded) {
            renderEmptyRow("Click \"Browse / Search\" to load Steam Store Free-to-Play games.");
            return;
        }
        if (!items.length) {
            renderEmptyRow("No matching Steam games found for the current filters.");
            return;
        }

        const installedById = new Map(
            (state.steamGames || []).map((a) => [String(a.appid), a])
        );
        const st = state.status || {};
        const jobModel = H.buildJobProgressModel(st.active_job, st.job_progress);
        const rows = items.map((item) => {
            const appid = String(item.appid);
            const installedApp = installedById.get(appid) || null;
            const rowState = H.classifySteamRowState(
                installedApp || { appid, incomplete: false, clean_state: true },
                jobModel
            );
            const tr = document.createElement("tr");
            if (rowState === "installing") {
                tr.className = "row-installing";
            } else if (rowState === "cancelling") {
                tr.className = "row-cancelling";
            } else if (rowState === "incomplete") {
                tr.className = "row-incomplete";
            }

            const tdGame = document.createElement("td");
            const titleRow = document.createElement("div");
            titleRow.className = "steam-browse-title-row";
            const strong = document.createElement("strong");
            strong.textContent = item.name || `App ${appid}`;
            titleRow.appendChild(strong);
            if (rowState === "installing" || rowState === "cancelling") {
                titleRow.appendChild(
                    createPill(
                        rowState === "cancelling" ? "Cancelling..." : "Installing...",
                        rowState === "cancelling" ? "warn" : "info"
                    )
                );
            } else if (rowState === "incomplete") {
                titleRow.appendChild(createPill("Incomplete", "warn"));
            } else if (installedApp) {
                titleRow.appendChild(createPill("Installed", "ok"));
            }
            tdGame.appendChild(titleRow);

            const idLine = document.createElement("div");
            idLine.className = "helper-text";
            const code = document.createElement("code");
            code.textContent = appid;
            idLine.append("AppID: ", code);
            tdGame.appendChild(idLine);
            if (rowState === "installing" || rowState === "cancelling") {
                tdGame.appendChild(buildInlineJobProgressEl(jobModel));
            }
            tr.appendChild(tdGame);

            const tdPrice = document.createElement("td");
            tdPrice.appendChild(
                createPill(item.price || (item.is_free ? "Free" : "Paid"), item.is_free ? "ok" : "neutral")
            );
            tr.appendChild(tdPrice);

            const tdRev = document.createElement("td");
            tdRev.textContent = item.review_summary || "-";
            tr.appendChild(tdRev);

            const tdRel = document.createElement("td");
            tdRel.textContent = item.release_date || "-";
            tr.appendChild(tdRel);

            const tdAct = document.createElement("td");
            tdAct.className = "col-actions";
            const group = document.createElement("div");
            group.className = "action-group";

            if (rowState === "installing" || rowState === "cancelling") {
                group.appendChild(createCancelJobButton(jobModel, canEdit));
            } else {
                const isIncomplete = rowState === "incomplete";
                const btnInstall = document.createElement("button");
                btnInstall.type = "button";
                btnInstall.className = (installedApp && !isIncomplete)
                    ? "btn btn-sm btn-secondary"
                    : "btn btn-sm btn-primary";
                btnInstall.textContent = isIncomplete
                    ? "Resume / Repair"
                    : (installedApp ? "Validate" : "Install");
                btnInstall.disabled = mutatingDisabled;
                btnInstall.addEventListener("click", () => {
                    if (!installedApp) {
                        // Route new installs through the detail modal so branch,
                        // depot language, DLCs, and validate options are visible.
                        openSteamModifyModal({
                            appid,
                            name: item.name,
                            branch: "public",
                            local_buildid: null,
                            installed: false,
                        });
                        return;
                    }
                    confirmInstallSteam(
                        appid,
                        installedApp.branch || "public",
                        true,
                        item.name,
                        "",
                        installedApp.language || ""
                    );
                });
                group.appendChild(btnInstall);
            }

            const btnBranch = document.createElement("button");
            btnBranch.type = "button";
            btnBranch.className = "btn btn-sm btn-secondary";
            btnBranch.textContent = installedApp ? "Modify" : "Branch / Build";
            btnBranch.disabled = mutatingDisabled;
            btnBranch.title = installedApp
                ? `Modify branch, DLCs, or validate ${item.name} (${appid})`
                : `Select branch/build or options to install ${item.name} (${appid})`;
            btnBranch.addEventListener("click", () => {
                if (installedApp) {
                    openSteamModifyModal(installedApp);
                } else {
                    openSteamModifyModal({
                        appid,
                        name: item.name,
                        branch: "public",
                        local_buildid: null,
                        installed: false,
                    });
                }
            });

            const btnDlcs = document.createElement("button");
            btnDlcs.type = "button";
            btnDlcs.className = "btn btn-sm btn-secondary";
            btnDlcs.textContent = "Free DLCs";
            btnDlcs.addEventListener("click", () => {
                openSteamDlcModal({
                    appid,
                    name: item.name,
                    branch: installedApp ? (installedApp.branch || "public") : "public",
                    installed: Boolean(installedApp),
                    installedDlcs: installedApp && Array.isArray(installedApp.dlcs) ? installedApp.dlcs : [],
                });
            });

            const btnUse = document.createElement("button");
            btnUse.type = "button";
            btnUse.className = "btn btn-sm btn-ghost";
            btnUse.textContent = "Use ID";
            btnUse.addEventListener("click", () => {
                dom["steam-install-appid"].value = appid;
                dom["steam-install-branch"].value = installedApp ? (installedApp.branch || "public") : "public";
                loadDirectInstallBranches({ force: false, quiet: true });
                dom["steam-install-appid"].focus();
            });

            if (!(rowState === "installing" || rowState === "cancelling")) {
                group.appendChild(btnBranch);
                group.appendChild(btnDlcs);
                group.appendChild(btnUse);
            }
            tdAct.appendChild(group);
            tr.appendChild(tdAct);
            return tr;
        });

        tbody.replaceChildren(...rows);

        const startIdx = state.steamBrowseStart;
        const endIdx = startIdx + items.length;
        const total = Math.max(endIdx, state.steamBrowseTotal || endIdx);
        dom["steam-browse-page-info"].textContent = `Showing ${startIdx + 1}–${endIdx} of ${total}`;
        dom["btn-steam-browse-prev"].disabled = state.steamBrowsing || startIdx <= 0;
        dom["btn-steam-browse-next"].disabled = state.steamBrowsing || !state.steamBrowseHasMore;
    }

    function formatHoyoActionBadge(game, rowState, jobModel) {
        if (rowState === "cancelling") {
            return createPill("Cancelling...", "warn");
        }
        if (rowState === "installing") {
            return createPill(`${(jobModel && jobModel.stageLabel) || "Installing"}...`, "info");
        }
        if (rowState === "incomplete") {
            return createPill("Incomplete", "warn");
        }
        if (!game.installed) {
            return createPill("Available", "neutral");
        }
        const act = game.action || "UP_TO_DATE";
        if (act === "UP_TO_DATE") {
            return createPill("Installed (Up to date)", "ok");
        }
        if (act === "UPDATE_AVAILABLE" || act === "EXTRACT_PREDOWNLOAD") {
            return createPill("Update Available", "warn");
        }
        if (act === "PREDOWNLOAD_AVAIL" || act === "PREDOWNLOAD_READY") {
            return createPill("Predownload", "info");
        }
        return createPill("Installed", "ok");
    }

    function renderHoyoGamesTable(canEdit, busy) {
        const tbody = dom["hoyo-games-tbody"];
        const rawGames = state.hoyoGames || [];
        const st = state.status || {};
        const jobModel = H.buildJobProgressModel(st.active_job, st.job_progress);
        const synthetic = [];
        if (jobModel.active && jobModel.targetType === "hoyo" && jobModel.targetId) {
            const existsInCatalog = rawGames.some((g) => H.isHoyoGameTargetedByJob(g, jobModel));
            if (!existsInCatalog) {
                synthetic.push({
                    biz: jobModel.targetId,
                    name: jobModel.targetName || jobModel.targetId,
                    region: "OSREL",
                    installed: false,
                    incomplete: true,
                    local_version: "-",
                    live_version: "-",
                    audio_langs: [],
                    supports_voice_packs: !jobModel.targetId.toLowerCase().startsWith("bh3"),
                    _syntheticPending: true,
                });
            }
        }
        const games = [...synthetic, ...rawGames];
        if (!games.length) {
            const tr = document.createElement("tr");
            const td = document.createElement("td");
            td.colSpan = 5;
            td.className = "empty-cell";
            td.textContent = state.hoyoLoadingCatalog || state.gamesScanning
                ? "Loading HoYoPlay catalog..."
                : "Click \"Load Catalog\" or \"Scan Installed\" to view HoYoPlay titles.";
            tr.replaceChildren(td);
            tbody.replaceChildren(tr);
            return;
        }

        const mutatingDisabled = !canEdit || busy || state.gamesScanning;
        const rows = games.map((game) => {
            const tr = document.createElement("tr");
            const rowState = H.classifyHoyoRowState(game, jobModel);
            if (rowState === "installing") {
                tr.className = "row-installing";
            } else if (rowState === "cancelling") {
                tr.className = "row-cancelling";
            } else if (rowState === "incomplete") {
                tr.className = "row-incomplete";
            }

            const tdName = document.createElement("td");
            const strong = document.createElement("strong");
            strong.textContent = game.name || game.biz;
            tdName.appendChild(strong);
            const sub = document.createElement("div");
            sub.className = "helper-text";
            const bizCode = document.createElement("code");
            bizCode.textContent = game.biz;
            sub.appendChild(bizCode);
            const regionSpan = document.createElement("span");
            regionSpan.textContent = ` · ${game.region || "OSREL"}`;
            if (game.install_folder) {
                regionSpan.textContent += ` · ${game.install_folder}`;
            }
            sub.appendChild(regionSpan);
            tdName.appendChild(sub);
            if (rowState === "installing" || rowState === "cancelling") {
                tdName.appendChild(buildInlineJobProgressEl(jobModel));
            } else if (rowState === "incomplete" && game.incomplete_reason) {
                const reasonDiv = document.createElement("div");
                reasonDiv.className = "helper-text";
                reasonDiv.textContent = game.incomplete_reason;
                tdName.appendChild(reasonDiv);
            }
            tr.appendChild(tdName);

            const tdStatus = document.createElement("td");
            tdStatus.appendChild(formatHoyoActionBadge(game, rowState, jobModel));
            tr.appendChild(tdStatus);

            const tdVer = document.createElement("td");
            const loc = game.local_version || "-";
            const live = game.live_version || "-";
            tdVer.textContent = `${loc} / ${live}`;
            if (game.predownload_version) {
                const preDiv = document.createElement("div");
                preDiv.className = "helper-text";
                preDiv.textContent = `Pre-DL: ${game.predownload_version}`;
                tdVer.appendChild(preDiv);
            }
            tr.appendChild(tdVer);

            const tdVoices = document.createElement("td");
            if (!game.supports_voice_packs) {
                tdVoices.textContent = "Bundled";
                tdVoices.className = "muted";
            } else if (Array.isArray(game.audio_langs) && game.audio_langs.length > 0) {
                const pills = game.audio_langs.map((code) => createPill(code, "info"));
                const wrap = document.createElement("div");
                wrap.className = "pill-group";
                wrap.replaceChildren(...pills);
                tdVoices.appendChild(wrap);
            } else {
                tdVoices.textContent = "-";
                tdVoices.className = "muted";
            }
            tr.appendChild(tdVoices);

            const tdAct = document.createElement("td");
            tdAct.className = "col-actions";
            const group = document.createElement("div");
            group.className = "action-group";

            if (rowState === "installing" || rowState === "cancelling") {
                group.appendChild(createCancelJobButton(jobModel, canEdit));
            } else if (rowState === "incomplete") {
                const btnResume = document.createElement("button");
                btnResume.type = "button";
                btnResume.className = "btn btn-sm btn-primary";
                btnResume.textContent = "Resume Install";
                btnResume.disabled = mutatingDisabled;
                btnResume.addEventListener("click", () => {
                    openHoyoInstallModal({
                        biz: game.biz,
                        name: game.name,
                        supportsVoicePacks: Boolean(game.supports_voice_packs),
                        installed: false,
                        existingLangs: game.audio_langs || [],
                    });
                });
                const btnRemove = document.createElement("button");
                btnRemove.type = "button";
                btnRemove.className = "btn btn-sm btn-danger";
                btnRemove.textContent = "Remove";
                btnRemove.disabled = mutatingDisabled;
                btnRemove.addEventListener("click", () => {
                    confirmUninstallHoyo(game);
                });
                group.appendChild(btnResume);
                group.appendChild(btnRemove);
            } else if (game.installed) {
                if (game.supports_voice_packs) {
                    const btnVoice = document.createElement("button");
                    btnVoice.type = "button";
                    btnVoice.className = "btn btn-sm btn-secondary";
                    btnVoice.textContent = "Voice Packs";
                    btnVoice.disabled = mutatingDisabled;
                    btnVoice.addEventListener("click", () => {
                        openHoyoInstallModal({
                            biz: game.biz,
                            name: game.name,
                            supportsVoicePacks: Boolean(game.supports_voice_packs),
                            installed: true,
                            existingLangs: game.audio_langs || [],
                        });
                    });
                    group.appendChild(btnVoice);
                }

                const btnRemove = document.createElement("button");
                btnRemove.type = "button";
                btnRemove.className = "btn btn-sm btn-danger";
                btnRemove.textContent = "Remove";
                btnRemove.disabled = mutatingDisabled;
                btnRemove.addEventListener("click", () => {
                    confirmUninstallHoyo(game);
                });
                group.appendChild(btnRemove);
            } else {
                const btnInst = document.createElement("button");
                btnInst.type = "button";
                btnInst.className = "btn btn-sm btn-primary";
                btnInst.textContent = "Install";
                btnInst.disabled = mutatingDisabled;
                btnInst.addEventListener("click", () => {
                    openHoyoInstallModal({
                        biz: game.biz,
                        name: game.name,
                        supportsVoicePacks: Boolean(game.supports_voice_packs),
                        installed: false,
                        existingLangs: [],
                    });
                });
                group.appendChild(btnInst);
            }

            tdAct.appendChild(group);
            tr.appendChild(tdAct);
            return tr;
        });

        tbody.replaceChildren(...rows);
    }

    async function loadHoyoCatalog(options) {
        const opts = options || {};
        if (state.hoyoLoadingCatalog) {
            return;
        }
        state.hoyoLoadingCatalog = true;
        if (state.status) {
            renderTabHoyo(state.status);
        }
        const regions = dom["hoyo-region-select"].value || "OSREL";
        try {
            const res = await runApi(["hoyo-catalog", "--regions", regions], {
                requireAdmin: false,
            });
            const installedByBiz = new Map();
            for (const g of state.hoyoGames || []) {
                if (g.installed) {
                    installedByBiz.set(g.biz, g);
                }
            }
            state.hoyoGames = (res.games || []).map((entry) => {
                const prev = installedByBiz.get(entry.biz);
                if (prev) {
                    return Object.assign({}, entry, {
                        installed: true,
                        local_version: prev.local_version,
                        audio_langs: prev.audio_langs,
                        action: prev.local_version === entry.live_version ? "UP_TO_DATE" : "UPDATE_AVAILABLE",
                        install_folder: prev.install_folder,
                    });
                }
                return Object.assign({}, entry, {
                    installed: false,
                    local_version: null,
                    action: "NOT_INSTALLED",
                    audio_langs: [],
                    install_folder: entry.default_install_dir,
                });
            });
            state.hoyoCatalogLoaded = true;
            state.gamesCatalogWarning = "";
        } catch (err) {
            if (!opts.quiet) {
                showToast(`Failed to load HoYo catalog: ${H.formatCockpitError(err)}`, "error");
            }
        } finally {
            state.hoyoLoadingCatalog = false;
            if (state.status) {
                renderTabHoyo(state.status);
            }
        }
    }

    async function scanGames(options) {
        const opts = options || {};
        if (state.gamesScanning) {
            return;
        }
        state.gamesScanning = true;
        if (state.status) {
            renderTabSteam(state.status);
            renderTabHoyo(state.status);
        }
        const regions = dom["hoyo-region-select"].value || "OSREL";
        try {
            const res = await runApi(["scan-games", "--regions", regions], {
                requireAdmin: true,
            });
            state.steamGames = Array.isArray(res.steam) ? res.steam : [];
            state.hoyoGames = Array.isArray(res.hoyo) ? res.hoyo : [];
            state.gamesLastScannedIso = res.scanned_at_iso || new Date().toISOString();
            state.gamesCatalogWarning = res.catalog_warning || "";
            state.gamesScannedOnce = true;
            state.gamesStale = false;
            state.steamDlcCache = Object.create(null);
            state.hoyoCatalogLoaded = true;
            if (!opts.quiet) {
                showToast(
                    `Scanned ${state.steamGames.length} Steam game(s) and ${state.hoyoGames.filter((g) => g.installed).length} installed HoYo game(s).`,
                    "ok"
                );
            }
        } catch (err) {
            if (!opts.quiet) {
                showToast(`Game scan failed: ${H.formatCockpitError(err)}`, "error");
            }
        } finally {
            state.gamesScanning = false;
            if (state.status) {
                renderTabSteam(state.status);
                renderTabHoyo(state.status);
            }
        }
    }

    function onSteamTabActivated() {
        const canEdit = hasAdminAccess();
        const m = state.status && state.status.master;
        if (
            canEdit &&
            !isJobRunning() &&
            m &&
            m.quiescent &&
            (!state.gamesScannedOnce || state.gamesStale)
        ) {
            scanGames({ quiet: true });
        }
        if (!state.steamBrowseLoaded && !state.steamBrowsing) {
            browseSteamGamesAction({ resetPage: true, quiet: true });
        }
    }

    function onHoyoTabActivated() {
        const canEdit = hasAdminAccess();
        const m = state.status && state.status.master;
        if (
            canEdit &&
            !isJobRunning() &&
            m &&
            m.quiescent &&
            (!state.gamesScannedOnce || state.gamesStale)
        ) {
            scanGames({ quiet: true });
        } else if (!state.hoyoCatalogLoaded) {
            loadHoyoCatalog({ quiet: true });
        }
    }

    function onVmTabActivated() {
        if (!state.vmLogLoaded && !state.vmLogLoading) {
            loadVmLog({ quiet: true });
        }
    }

    async function browseSteamGamesAction(options) {
        const opts = options || {};
        let validated;
        try {
            validated = H.validateSteamBrowseOptions({
                query: dom["steam-browse-query"].value,
                freeOnly: dom["steam-browse-free-only"].checked,
                sort: dom["steam-browse-sort"].value,
                tag: dom["steam-browse-tag"].value,
                start: opts.resetPage ? 0 : (opts.start !== undefined ? opts.start : state.steamBrowseStart),
                count: state.steamBrowseCount,
            });
        } catch (err) {
            showToast(err.message, "error");
            return;
        }

        const reqId = ++state.steamBrowseReqId;
        state.steamBrowsing = true;
        state.steamBrowseError = "";
        if (opts.resetPage) {
            state.steamBrowseStart = 0;
        } else {
            state.steamBrowseStart = validated.start;
        }
        if (state.status) {
            renderTabSteam(state.status);
        } else {
            renderSteamBrowseTable(hasAdminAccess(), state.busyAction || isJobRunning());
        }

        try {
            const res = await runApi(
                [
                    "browse-steam-f2p",
                    "--query",
                    validated.query,
                    "--free-only",
                    validated.freeOnly ? "true" : "false",
                    "--sort",
                    validated.sort,
                    "--tag",
                    validated.tag,
                    "--start",
                    String(validated.start),
                    "--count",
                    String(validated.count),
                ],
                { requireAdmin: false }
            );
            if (reqId !== state.steamBrowseReqId) {
                return;
            }
            state.steamBrowseItems = Array.isArray(res.items) ? res.items : [];
            state.steamBrowseTotal = Number(res.total_count) || state.steamBrowseItems.length;
            state.steamBrowseHasMore = Boolean(res.has_more);
            state.steamBrowseLoaded = true;
            if (!state.steamBrowseItems.length && !opts.quiet) {
                showToast("No Steam Store games matched those filters.", "warn");
            }
        } catch (err) {
            if (reqId !== state.steamBrowseReqId) {
                return;
            }
            const msg = H.formatCockpitError(err);
            state.steamBrowseError = msg;
            if (!opts.quiet) {
                showToast(`Steam Store browse failed: ${msg}`, "error");
            }
        } finally {
            if (reqId === state.steamBrowseReqId) {
                state.steamBrowsing = false;
                if (state.status) {
                    renderTabSteam(state.status);
                } else {
                    renderSteamBrowseTable(hasAdminAccess(), state.busyAction || isJobRunning());
                }
            }
        }
    }

    function openSteamDlcModal(opts) {
        let appid;
        try {
            [appid] = H.parseSteamAppIds(opts && opts.appid, { single: true });
        } catch (err) {
            showToast(err.message, "error");
            return;
        }

        const matchedInstalled = (state.steamGames || []).find(
            (g) => String(g.appid) === String(appid)
        );
        const parentInstalled = opts.installed !== undefined
            ? Boolean(opts.installed)
            : Boolean(matchedInstalled);
        const installedDlcs = Array.isArray(opts.installedDlcs)
            ? opts.installedDlcs.map(String)
            : (matchedInstalled && Array.isArray(matchedInstalled.dlcs)
                ? matchedInstalled.dlcs.map(String)
                : []);

        state.steamDlcModalOpen = true;
        state.steamDlcParentAppid = appid;
        state.steamDlcParentName = opts.name || (matchedInstalled && matchedInstalled.name) || `App ${appid}`;
        state.steamDlcBranch = opts.branch || (matchedInstalled && matchedInstalled.branch) || "public";
        state.steamDlcParentInstalled = parentInstalled;
        state.steamDlcInstalledIds = installedDlcs;
        state.steamDlcData = null;
        state.steamDlcError = "";
        state.steamDlcSelectedIds = [];
        dom["steam-dlc-show-paid"].checked = false;
        dom["steam-dlc-modal"].hidden = false;
        renderSteamDlcModal();
        dom["btn-steam-dlc-cancel"].focus();
        loadSteamDlcsForModal();
    }

    function closeSteamDlcModal() {
        dom["steam-dlc-modal"].hidden = true;
        state.steamDlcModalOpen = false;
        state.steamDlcLoading = false;
        state.steamDlcReqId += 1;
    }

    function applyLoadedSteamDlcData(res) {
        state.steamDlcData = res;
        if (res && res.game_name) {
            state.steamDlcParentName = res.game_name;
        }
        const showPaid = Boolean(dom["steam-dlc-show-paid"].checked);
        const visibleDlcs = H.filterSteamDlcs(res && res.dlcs, showPaid);
        const validIds = new Set(
            visibleDlcs
                .filter((d) => !d.installed)
                .map((d) => String(d.appid))
        );
        state.steamDlcSelectedIds = state.steamDlcSelectedIds.filter((id) => validIds.has(id));
    }

    async function loadSteamDlcsForModal() {
        if (!state.steamDlcParentAppid) {
            return;
        }
        const appidKey = String(state.steamDlcParentAppid);
        const installedKey = state.steamDlcInstalledIds.slice().sort().join(",");
        const cached = state.steamDlcCache[appidKey];
        if (
            cached &&
            cached.installedKey === installedKey &&
            (Date.now() - cached.fetchedAtMs) < STEAM_DLC_CACHE_TTL_MS
        ) {
            state.steamDlcLoading = false;
            state.steamDlcError = "";
            applyLoadedSteamDlcData(cached.data);
            renderSteamDlcModal();
            return;
        }

        const reqId = ++state.steamDlcReqId;
        state.steamDlcLoading = true;
        state.steamDlcError = "";
        renderSteamDlcModal();

        const args = [
            "steam-dlcs",
            "--appid",
            state.steamDlcParentAppid,
            "--free-only",
            "false",
        ];
        if (state.steamDlcInstalledIds.length > 0) {
            args.push("--installed-dlcs", state.steamDlcInstalledIds.join(","));
        }

        try {
            const res = await runApi(args, { requireAdmin: false });
            if (reqId !== state.steamDlcReqId) {
                return;
            }
            if (!Array.isArray(res.warnings) || res.warnings.length === 0) {
                state.steamDlcCache[appidKey] = {
                    fetchedAtMs: Date.now(),
                    installedKey,
                    data: res,
                };
            }
            applyLoadedSteamDlcData(res);
        } catch (err) {
            if (reqId !== state.steamDlcReqId) {
                return;
            }
            state.steamDlcError = H.formatCockpitError(err);
        } finally {
            if (reqId === state.steamDlcReqId) {
                state.steamDlcLoading = false;
                renderSteamDlcModal();
            }
        }
    }

    function renderSteamDlcModal() {
        if (!state.steamDlcModalOpen) {
            return;
        }
        const canEdit = hasAdminAccess();
        const busy = state.busyAction || isJobRunning() || state.gamesScanning;
        const data = state.steamDlcData;
        const showPaid = Boolean(dom["steam-dlc-show-paid"].checked);
        const dlcs = H.filterSteamDlcs(data && data.dlcs, showPaid);
        const selectedSet = new Set(state.steamDlcSelectedIds);

        dom["steam-dlc-modal-title"].textContent = `Free DLCs — ${state.steamDlcParentName}`;
        if (state.steamDlcLoading) {
            dom["steam-dlc-modal-summary"].textContent =
                `Querying Steam Store & SteamCMD metadata for AppID ${state.steamDlcParentAppid}...`;
        } else if (data) {
            dom["steam-dlc-modal-summary"].textContent =
                `Parent AppID: ${data.appid} · Branch: ${state.steamDlcBranch || "public"} · Total DLCs found: ${data.total_dlc_count} · Free confirmed: ${data.free_dlc_count}`;
        } else {
            dom["steam-dlc-modal-summary"].textContent =
                `Parent AppID: ${state.steamDlcParentAppid} · Branch: ${state.steamDlcBranch || "public"}`;
        }

        const warnings = (data && Array.isArray(data.warnings)) ? data.warnings : [];
        if (warnings.length > 0) {
            dom["steam-dlc-warning"].textContent = warnings.join(" | ");
            dom["steam-dlc-warning"].hidden = false;
        } else {
            dom["steam-dlc-warning"].textContent = "";
            dom["steam-dlc-warning"].hidden = true;
        }

        const listEl = dom["steam-dlc-list"];
        if (state.steamDlcLoading) {
            const p = document.createElement("div");
            p.className = "empty-cell";
            p.textContent = "Checking available DLCs and pricing...";
            listEl.replaceChildren(p);
        } else if (state.steamDlcError) {
            const p = document.createElement("div");
            p.className = "empty-cell";
            p.textContent = `Failed to load DLCs: ${state.steamDlcError}`;
            listEl.replaceChildren(p);
        } else if (!dlcs.length) {
            const p = document.createElement("div");
            p.className = "empty-cell";
            p.textContent = dom["steam-dlc-show-paid"].checked
                ? "No DLC entries were found for this Steam AppID."
                : "No confirmed free DLCs found for this Steam AppID.";
            listEl.replaceChildren(p);
        } else {
            const nodes = dlcs.map((dlc) => {
                const dlcId = String(dlc.appid);
                const row = document.createElement("label");
                row.className = "steam-dlc-row";

                const main = document.createElement("div");
                main.className = "steam-dlc-main";

                const cb = document.createElement("input");
                cb.type = "checkbox";
                cb.value = dlcId;
                cb.checked = Boolean(dlc.installed) || selectedSet.has(dlcId);
                cb.disabled = Boolean(dlc.installed);
                cb.addEventListener("change", () => {
                    if (cb.checked) {
                        if (!state.steamDlcSelectedIds.includes(dlcId)) {
                            state.steamDlcSelectedIds.push(dlcId);
                        }
                    } else {
                        state.steamDlcSelectedIds = state.steamDlcSelectedIds.filter((id) => id !== dlcId);
                    }
                    renderSteamDlcModal();
                });

                const info = document.createElement("div");
                info.className = "steam-dlc-info";
                const title = document.createElement("span");
                title.className = "steam-dlc-title";
                title.textContent = dlc.name || `DLC ${dlcId}`;
                const meta = document.createElement("span");
                meta.className = "steam-dlc-meta";
                meta.textContent = `AppID: ${dlcId}`;
                info.appendChild(title);
                info.appendChild(meta);

                main.appendChild(cb);
                main.appendChild(info);

                const badges = document.createElement("div");
                badges.className = "steam-dlc-badges";
                badges.appendChild(
                    createPill(
                        dlc.price || (dlc.is_free === true ? "Free" : "Paid"),
                        dlc.is_free === true ? "ok" : "neutral"
                    )
                );
                if (dlc.installed) {
                    badges.appendChild(createPill("Installed", "ok"));
                }
                if (dlc.is_optional_dlc) {
                    badges.appendChild(createPill("Optional DLC", "info"));
                }
                if (dlc.has_windows_depot === false) {
                    badges.appendChild(createPill("No extra files", "neutral"));
                }
                if (dlc.windows_supported === false) {
                    badges.appendChild(createPill("Non-Windows", "warn"));
                }

                row.appendChild(main);
                row.appendChild(badges);
                return row;
            });
            listEl.replaceChildren(...nodes);
        }

        const selectedCount = state.steamDlcSelectedIds.length;
        dom["steam-dlc-selection-summary"].textContent = `${selectedCount} DLC${selectedCount === 1 ? "" : "s"} selected`;

        const selectableFreeCount = dlcs.filter(
            (d) =>
                d.is_free === true &&
                !d.installed &&
                d.windows_supported !== false &&
                d.has_windows_depot !== false
        ).length;
        dom["btn-steam-dlc-select-all"].disabled = state.steamDlcLoading || selectableFreeCount === 0;
        dom["btn-steam-dlc-clear"].disabled = state.steamDlcLoading || selectedCount === 0;

        if (state.steamDlcParentInstalled) {
            dom["btn-steam-dlc-install"].textContent = "Install Selected DLCs";
            dom["btn-steam-dlc-install"].disabled =
                !canEdit || busy || state.steamDlcLoading || selectedCount === 0;
        } else {
            dom["btn-steam-dlc-install"].textContent =
                selectedCount > 0 ? "Install Game + Selected DLCs" : "Install Base Game Only";
            dom["btn-steam-dlc-install"].disabled =
                !canEdit || busy || state.steamDlcLoading;
        }
    }

    function submitSteamDlcModal() {
        let appids;
        let branch;
        try {
            appids = H.buildSteamDlcInstallAppIds(
                state.steamDlcParentAppid,
                state.steamDlcSelectedIds,
                state.steamDlcParentInstalled
            );
            branch = H.validateSteamBranch(state.steamDlcBranch || "public");
        } catch (err) {
            showToast(err.message, "warn");
            return;
        }
        const refreshAfter = state.refreshClonesAfterOp;
        closeSteamDlcModal();

        const args = [
            "install-steam",
            "--appid",
            appids.join(","),
            "--branch",
            branch,
            refreshAfter ? "--refresh-clones" : "--no-refresh-clones",
        ];
        if (state.steamDlcParentName) {
            args.push("--name", state.steamDlcParentName);
        }
        runGameManagerAction("Steam DLC Install", args);
    }

    async function fetchSteamBranchesCached(appid, forceRefresh) {
        const key = String(appid);
        const cached = state.steamBranchCache[key];
        if (
            !forceRefresh &&
            cached &&
            (Date.now() - cached.fetchedAtMs) < STEAM_BRANCH_CACHE_TTL_MS
        ) {
            return cached.data;
        }
        const res = await runApi(["steam-branches", "--appid", key], { requireAdmin: false });
        state.steamBranchCache[key] = {
            fetchedAtMs: Date.now(),
            data: res,
        };
        return res;
    }

    function renderSteamBranchSelector(cfg) {
        const branches = (cfg.data && Array.isArray(cfg.data.branches)) ? cfg.data.branches : [];
        const model = H.buildSteamBranchSelectModel(
            branches,
            cfg.currentBranch,
            cfg.selectedBranch
        );

        const optEls = model.options.map((opt) => {
            const el = document.createElement("option");
            el.value = opt.value;
            el.textContent = opt.label;
            return el;
        });
        cfg.selectEl.replaceChildren(...optEls);
        cfg.selectEl.value = model.selectValue;

        if (!model.isCustom && model.matchedBranch) {
            cfg.inputEl.value = model.matchedBranch.name;
        }

        cfg.customRowEl.hidden = !model.isCustom;
        const needsPassword = model.isCustom || Boolean(
            model.matchedBranch && model.matchedBranch.pwdrequired
        );
        cfg.passwordRowEl.hidden = !needsPassword;
        if (!needsPassword) {
            cfg.passwordInputEl.value = "";
        }

        const warnings = (cfg.data && Array.isArray(cfg.data.warnings)) ? cfg.data.warnings : [];
        if (cfg.loading) {
            cfg.infoEl.textContent = "Loading available branches & build IDs...";
            return;
        }
        if (cfg.error) {
            cfg.infoEl.textContent = `Could not load branches (${cfg.error}). Using manual/default branch.`;
            return;
        }
        if (model.isCustom) {
            cfg.infoEl.textContent =
                "Enter a custom or unlisted branch name (SteamCMD -beta <name>).";
            return;
        }

        const parts = [];
        if (warnings.length > 0) {
            parts.push(warnings.join(" | "));
        }
        if (model.matchedBranch && !model.matchedBranch.synthetic) {
            parts.push(H.formatSteamBranchSummary(model.matchedBranch));
            if (branches.length > 0) {
                parts.push(`${branches.length} branch(es) available`);
            }
        } else if (cfg.data && branches.length === 0) {
            parts.push("No branch list returned by Steam appinfo; using default branch.");
        } else {
            parts.push(cfg.idleHint || "Default release branch.");
        }
        cfg.infoEl.textContent = parts.filter(Boolean).join(" · ");
    }

    function renderSteamLanguageSelector(cfg) {
        // An empty select value is a valid "Auto" choice, so only fall back to
        // currentLang while the picker has not been populated yet.
        const hasSelection = Boolean(cfg.selectEl.options && cfg.selectEl.options.length);
        const selectedLang = hasSelection
            ? cfg.selectEl.value
            : (cfg.currentLang || "");
        const model = H.buildSteamLanguageChoices(
            cfg.data,
            selectedLang,
            { hasSelection }
        );
        if (!model.show) {
            cfg.rowEl.hidden = true;
            cfg.selectEl.replaceChildren();
            cfg.hintEl.textContent = "";
            return;
        }
        cfg.rowEl.hidden = false;
        const opts = model.options.map((choice) => {
            const o = document.createElement("option");
            o.value = choice.value;
            o.textContent = choice.label;
            return o;
        });
        cfg.selectEl.replaceChildren(...opts);
        // Defaults to English for language-gated games; Auto remains selectable
        // for accounts that only license a different regional depot.
        cfg.selectEl.value = model.value;
        cfg.hintEl.textContent = model.hint;
    }

    function renderDirectInstallBranches() {
        renderSteamBranchSelector({
            selectEl: dom["steam-install-branch-select"],
            inputEl: dom["steam-install-branch"],
            customRowEl: dom["steam-install-custom-branch-row"],
            passwordRowEl: dom["steam-install-password-row"],
            passwordInputEl: dom["steam-install-beta-password"],
            infoEl: dom["steam-install-branch-info"],
            data: state.steamInstallBranchData,
            currentBranch: "",
            selectedBranch: dom["steam-install-branch"].value || "public",
            loading: state.steamInstallBranchLoading,
            error: state.steamInstallBranchError,
            idleHint: "Enter an AppID and click \"Load Branches\" to view available branches & build IDs.",
        });
        renderSteamLanguageSelector({
            rowEl: dom["steam-install-language-row"],
            selectEl: dom["steam-install-language"],
            hintEl: dom["steam-install-language-hint"],
            data: state.steamInstallBranchData,
            currentLang: "",
        });
        dom["btn-steam-load-branches"].disabled = state.steamInstallBranchLoading;
    }

    async function loadDirectInstallBranches(options) {
        const opts = options || {};
        if (state.steamInstallBranchDebounce) {
            window.clearTimeout(state.steamInstallBranchDebounce);
            state.steamInstallBranchDebounce = 0;
        }
        const primaryId = H.extractPrimarySteamAppId(dom["steam-install-appid"].value);
        if (!primaryId) {
            if (!opts.quiet) {
                showToast("Enter a valid numeric Steam AppID first to load branches.", "warn");
            }
            return;
        }

        const reqId = ++state.steamInstallBranchReqId;
        state.steamInstallBranchAppid = primaryId;
        state.steamInstallBranchLoading = true;
        state.steamInstallBranchError = "";
        renderDirectInstallBranches();

        try {
            const res = await fetchSteamBranchesCached(primaryId, Boolean(opts.force));
            if (reqId !== state.steamInstallBranchReqId) {
                return;
            }
            state.steamInstallBranchData = res;
        } catch (err) {
            if (reqId !== state.steamInstallBranchReqId) {
                return;
            }
            const msg = H.formatCockpitError(err);
            state.steamInstallBranchError = msg;
            if (!opts.quiet) {
                showToast(`Failed to load Steam branches: ${msg}`, "error");
            }
        } finally {
            if (reqId === state.steamInstallBranchReqId) {
                state.steamInstallBranchLoading = false;
                renderDirectInstallBranches();
            }
        }
    }

    function renderModifyModalBranches() {
        const app = state.steamModifyApp;
        if (!app) {
            return;
        }
        renderSteamBranchSelector({
            selectEl: dom["steam-modify-branch-select"],
            inputEl: dom["steam-modify-branch"],
            customRowEl: dom["steam-modify-custom-branch-row"],
            passwordRowEl: dom["steam-modify-password-row"],
            passwordInputEl: dom["steam-modify-beta-password"],
            infoEl: dom["steam-modify-branch-info"],
            data: state.steamModifyBranchData,
            currentBranch: app.installed ? (app.branch || "public") : "",
            selectedBranch: dom["steam-modify-branch"].value || app.branch || "public",
            loading: state.steamModifyBranchLoading,
            error: state.steamModifyBranchError,
            idleHint: "Select branch or enter a custom branch name.",
        });
        renderSteamLanguageSelector({
            rowEl: dom["steam-modify-language-row"],
            selectEl: dom["steam-modify-language"],
            hintEl: dom["steam-modify-language-hint"],
            data: state.steamModifyBranchData,
            currentLang: app.language || "",
        });
        dom["btn-steam-modify-reload-branches"].disabled = state.steamModifyBranchLoading;
    }

    async function loadModifyModalBranches(options) {
        const opts = options || {};
        const app = state.steamModifyApp;
        if (!app) {
            return;
        }
        const reqId = ++state.steamModifyBranchReqId;
        state.steamModifyBranchLoading = true;
        state.steamModifyBranchError = "";
        renderModifyModalBranches();

        try {
            const res = await fetchSteamBranchesCached(app.appid, Boolean(opts.force));
            if (reqId !== state.steamModifyBranchReqId || !state.steamModifyApp) {
                return;
            }
            state.steamModifyBranchData = res;
            if (res && res.game_name && !app.installed && app.name === `App ${app.appid}`) {
                dom["steam-modify-modal-title"].textContent = `Install Steam Game — ${res.game_name}`;
            }
        } catch (err) {
            if (reqId !== state.steamModifyBranchReqId) {
                return;
            }
            const msg = H.formatCockpitError(err);
            state.steamModifyBranchError = msg;
            if (!opts.quiet) {
                showToast(`Failed to load Steam branches: ${msg}`, "error");
            }
        } finally {
            if (reqId === state.steamModifyBranchReqId) {
                state.steamModifyBranchLoading = false;
                renderModifyModalBranches();
            }
        }
    }

    function openSteamModifyModal(app) {
        const isInstalled = app.installed !== false;
        const normalizedApp = Object.assign({}, app, { installed: isInstalled });
        state.steamModifyApp = normalizedApp;
        state.steamModifyBranchData = null;
        state.steamModifyBranchError = "";
        state.steamModifyBranchLoading = false;

        dom["steam-modify-modal-title"].textContent = isInstalled
            ? `Modify Steam Game — ${normalizedApp.name || `App ${normalizedApp.appid}`}`
            : `Install Steam Game — ${normalizedApp.name || `App ${normalizedApp.appid}`}`;
        dom["steam-modify-modal-summary"].textContent = isInstalled
            ? `AppID: ${normalizedApp.appid} · Current Branch: ${normalizedApp.branch || "public"} · Local Build: ${normalizedApp.local_buildid || "0"}`
            : `AppID: ${normalizedApp.appid} · Not yet installed · Select branch / build to install`;
        dom["steam-modify-branch"].value = normalizedApp.branch || "public";
        dom["steam-modify-beta-password"].value = "";
        dom["steam-modify-extra-dlcs"].value = "";
        dom["steam-modify-language"].replaceChildren();
        dom["steam-modify-language-row"].hidden = true;
        dom["steam-modify-validate"].checked = isInstalled;
        dom["btn-steam-modify-ok"].textContent = isInstalled ? "Apply Changes" : "Start Install";
        dom["steam-modify-modal"].hidden = false;
        renderModifyModalBranches();
        dom["steam-modify-branch-select"].focus();
        loadModifyModalBranches({ force: false, quiet: true });
    }

    function closeSteamModifyModal() {
        dom["steam-modify-modal"].hidden = true;
        if (dom["steam-modify-beta-password"]) {
            dom["steam-modify-beta-password"].value = "";
        }
        state.steamModifyApp = null;
        state.steamModifyBranchLoading = false;
        state.steamModifyBranchReqId += 1;
    }

    function submitSteamModifyModal() {
        const app = state.steamModifyApp;
        if (!app) {
            closeSteamModifyModal();
            return;
        }
        let appids;
        let branch;
        let betaPassword = "";
        let language = "";
        try {
            appids = H.buildSteamModifyAppIds(app.appid, dom["steam-modify-extra-dlcs"].value);
            const selVal = dom["steam-modify-branch-select"].value;
            const rawBranch = selVal === H.CUSTOM_STEAM_BRANCH_VALUE
                ? dom["steam-modify-branch"].value
                : selVal;
            branch = H.validateSteamBranch(rawBranch || "public");
            if (!dom["steam-modify-password-row"].hidden) {
                betaPassword = H.validateSteamBetaPassword(
                    dom["steam-modify-beta-password"].value
                );
            }
            if (!dom["steam-modify-language-row"].hidden) {
                language = H.validateSteamLanguage(dom["steam-modify-language"].value);
            }
        } catch (err) {
            showToast(err.message, "warn");
            return;
        }
        const validate = dom["steam-modify-validate"].checked;
        const refreshAfter = state.refreshClonesAfterOp;
        const jobLabel = app.installed ? "Steam Modify" : "Steam Install";
        const displayName = (state.steamModifyBranchData && state.steamModifyBranchData.game_name) || app.name || "";
        closeSteamModifyModal();

        const args = [
            "install-steam",
            "--appid",
            appids.join(","),
            "--branch",
            branch,
            refreshAfter ? "--refresh-clones" : "--no-refresh-clones",
        ];
        if (language) {
            args.push("--language", language);
        }
        const apiOpts = betaPassword ? { stdinText: betaPassword } : undefined;
        if (betaPassword) {
            args.push("--beta-password-stdin");
        }
        if (displayName) {
            args.push("--name", displayName);
        }
        if (validate) {
            args.push("--validate");
        }
        runGameManagerAction(jobLabel, args, apiOpts);
    }

    function confirmVmPower(action) {
        const vm = (state.status && state.status.vm) || {};
        const m = (state.status && state.status.master) || {};
        const vmName = vm.name || m.vm_name || "tiny10";
        let title = `Windows VM: ${action}`;
        let body = "";
        let confirmLabel = action;
        let isDanger = false;

        if (action === "start") {
            title = `Start Windows VM (${vmName})`;
            body =
                `Boot Incus VM '${vmName}' now?\n\n` +
                "For NTFS safety, the backend verifies that lv_game_master is completely unmounted and unexposed from iSCSI first.";
            confirmLabel = "Start VM";
        } else if (action === "stop") {
            title = `Shutdown Windows VM (${vmName})`;
            body =
                `Send graceful ACPI shutdown signal to Incus VM '${vmName}'?\n\n` +
                "Once STOPPED, host scans and Steam/HoYo updates can safely mount lv_game_master.";
            confirmLabel = "Shutdown VM";
        } else {
            title = `Force Stop Windows VM (${vmName})`;
            body =
                `Immediately power off Incus VM '${vmName}' (--force)?\n\n` +
                "Warning: Forcing power off can leave the master NTFS volume dirty if Windows is actively writing.";
            confirmLabel = "Force Stop";
            isDanger = true;
        }

        openConfirmModal(
            title,
            body,
            confirmLabel,
            () => {
                runMutatingAction("VM Power Control", ["vm-power", "--action", action], (payload) => {
                    showToast(payload.message || `VM '${vmName}' ${action} finished.`, "ok");
                });
            },
            isDanger
        );
    }

    async function loadVmLog(options) {
        const opts = options || {};
        const src = dom["vm-log-source"].value || "serial";
        const isFile = src === "file";
        dom["vm-log-file-wrap"].hidden = !isFile;

        const fileName = isFile ? dom["vm-log-file-select"].value : "";
        if (isFile && !fileName) {
            dom["vm-log-output"].textContent = "(No archived log files found in fco/ directory)";
            dom["vm-log-meta"].textContent = "Archived fco/*.log";
            state.vmLogLoaded = true;
            return;
        }

        const reqId = ++state.vmLogReqId;
        state.vmLogLoading = true;
        if (!opts.quiet) {
            dom["vm-log-meta"].textContent = isFile
                ? `Loading ${fileName}...`
                : "Loading live COM1 serial log...";
        }

        const args = ["read-vm-log", "--source", src, "--tail", "300"];
        if (isFile) {
            args.push("--name", fileName);
        }

        try {
            const data = await runApi(args, { requireAdmin: false });
            if (reqId !== state.vmLogReqId) {
                return;
            }
            state.vmLogLoaded = true;
            if (!data.exists) {
                dom["vm-log-output"].textContent = isFile
                    ? `(Log file not found: ${fileName})`
                    : "(No COM1 serial output yet — /tmp/fco_vm_status.log has not been created)";
                dom["vm-log-meta"].textContent = data.name || (isFile ? fileName : "COM1 serial log");
                return;
            }
            dom["vm-log-output"].textContent = data.content || "(empty log)";
            dom["vm-log-meta"].textContent =
                `${data.name} · ${data.lines} line(s)${data.truncated ? " (showing tail)" : ""}`;
        } catch (err) {
            if (reqId !== state.vmLogReqId) {
                return;
            }
            const msg = H.formatCockpitError(err);
            dom["vm-log-output"].textContent = `Could not load VM log: ${msg}`;
            dom["vm-log-meta"].textContent = isFile ? fileName : "COM1 serial log";
            if (!opts.quiet) {
                showToast(`Failed to load VM log: ${msg}`, "error");
            }
        } finally {
            if (reqId === state.vmLogReqId) {
                state.vmLogLoading = false;
            }
        }
    }

    function runGameManagerAction(label, args, apiOptions) {
        return runMutatingAction(
            label,
            args,
            (payload) => {
                state.gamesStale = true;
                state.steamDlcCache = Object.create(null);
                state.prevManagerRunning = true;
                showToast(
                    payload.message || `Started ${payload.unit || "game manager"} asynchronously.`,
                    "ok"
                );
            },
            apiOptions
        );
    }

    function confirmInstallSteam(
        rawAppids,
        rawBranch,
        validateFlag,
        displayLabel,
        rawBetaPassword,
        rawLanguage
    ) {
        let appids;
        let branch;
        let betaPassword = "";
        let language = "";
        try {
            appids = H.parseSteamAppIds(rawAppids, { single: false });
            branch = H.validateSteamBranch(rawBranch || "public");
            betaPassword = H.validateSteamBetaPassword(rawBetaPassword || "");
            language = H.validateSteamLanguage(rawLanguage || "");
        } catch (err) {
            showToast(err.message, "error");
            return;
        }
        const refreshAfter = state.refreshClonesAfterOp;
        const args = [
            "install-steam",
            "--appid",
            appids.join(","),
            "--branch",
            branch,
            refreshAfter ? "--refresh-clones" : "--no-refresh-clones",
        ];
        if (language) {
            args.push("--language", language);
        }
        const apiOpts = betaPassword ? { stdinText: betaPassword } : undefined;
        if (betaPassword) {
            args.push("--beta-password-stdin");
        }
        if (displayLabel) {
            args.push("--name", displayLabel);
        }
        if (validateFlag) {
            args.push("--validate");
        }
        const label = displayLabel ? `${displayLabel} (AppID ${appids.join(",")})` : `AppID ${appids.join(",")}`;
        const pwLine = betaPassword ? "\nBeta password: Provided" : "";
        const langLine = language ? `\nLanguage: ${language}` : "";
        openConfirmModal(
            validateFlag ? "Install / Validate Steam AppID" : "Install Steam AppID",
            `Launch asynchronous SteamCMD job for ${label}?\n\nBranch: ${branch}${langLine}${pwLine}\nValidate files: ${validateFlag ? "Yes" : "No"}\nRefresh idle clones afterward: ${refreshAfter ? "Yes" : "No"}`,
            validateFlag ? "Start Validate" : "Start Install",
            () => {
                if (dom["steam-install-beta-password"]) {
                    dom["steam-install-beta-password"].value = "";
                }
                runGameManagerAction("Steam Install", args, apiOpts);
            },
            false
        );
    }

    function confirmUninstallSteam(app) {
        try {
            H.parseSteamAppIds(app.appid, { single: true, forbidSharedRedist: true });
        } catch (err) {
            showToast(err.message, "error");
            return;
        }
        const refreshAfter = state.refreshClonesAfterOp;
        const args = [
            "uninstall-steam",
            "--appid",
            app.appid,
            refreshAfter ? "--refresh-clones" : "--no-refresh-clones",
        ];
        if (app.name) {
            args.push("--name", app.name);
        }
        openConfirmModal(
            "Remove Steam Game",
            `Permanently uninstall "${app.name}" (AppID ${app.appid}) from SteamLibrary?\n\nDeletes appmanifest_${app.appid}.acf and unshared common/${app.installdir || "(none)"} on master LV.\nRefresh idle clones afterward: ${refreshAfter ? "Yes" : "No"}`,
            "Uninstall Game",
            () => {
                runGameManagerAction("Steam Uninstall", args);
            },
            true
        );
    }

    function openHoyoInstallModal(opts) {
        state.hoyoModalBiz = opts.biz;
        state.hoyoModalName = opts.name || opts.biz;
        state.hoyoModalSupportsVoice = Boolean(opts.supportsVoicePacks);
        state.hoyoModalInstalled = Boolean(opts.installed);

        dom["hoyo-modal-title"].textContent = opts.installed
            ? `Manage Voice Packs — ${state.hoyoModalName}`
            : `Install ${state.hoyoModalName}`;
        dom["hoyo-modal-summary"].textContent = opts.installed
            ? `Game ID: ${opts.biz}. Selected voice packs will be downloaded and merged with existing packs.`
            : `Game ID: ${opts.biz}. Select voiceover pack(s) to download into hoyo/.`;

        dom["hoyo-voice-fieldset"].hidden = !state.hoyoModalSupportsVoice;
        const existingSet = new Set(opts.existingLangs || []);
        const checkboxes = [
            dom["hoyo-voice-ja-jp"],
            dom["hoyo-voice-en-us"],
            dom["hoyo-voice-zh-cn"],
            dom["hoyo-voice-ko-kr"],
        ];
        for (const cb of checkboxes) {
            cb.checked = existingSet.size > 0 ? existingSet.has(cb.value) : cb.value === "ja-jp";
        }
        dom["btn-hoyo-modal-ok"].textContent = opts.installed ? "Download Voice Packs" : "Start Install";
        dom["hoyo-install-modal"].hidden = false;
        dom["btn-hoyo-modal-ok"].focus();
    }

    function closeHoyoInstallModal() {
        dom["hoyo-install-modal"].hidden = true;
        state.hoyoModalBiz = null;
    }

    function submitHoyoInstallModal() {
        const biz = state.hoyoModalBiz;
        if (!biz) {
            closeHoyoInstallModal();
            return;
        }
        let audioList = ["ja-jp"];
        if (state.hoyoModalSupportsVoice) {
            const chosen = [
                dom["hoyo-voice-ja-jp"],
                dom["hoyo-voice-en-us"],
                dom["hoyo-voice-zh-cn"],
                dom["hoyo-voice-ko-kr"],
            ]
                .filter((cb) => cb.checked)
                .map((cb) => cb.value);
            if (!chosen.length) {
                showToast("Select at least one voice pack.", "warn");
                return;
            }
            audioList = chosen;
        }
        const regions = dom["hoyo-region-select"].value || "OSREL";
        const refreshAfter = state.refreshClonesAfterOp;
        closeHoyoInstallModal();

        const args = [
            "install-hoyo",
            "--biz",
            biz,
            "--audio",
            audioList.join(","),
            "--regions",
            regions,
            refreshAfter ? "--refresh-clones" : "--no-refresh-clones",
        ];
        if (state.hoyoModalName) {
            args.push("--name", state.hoyoModalName);
        }
        runGameManagerAction("HoYoPlay Install", args);
    }

    function confirmUninstallHoyo(game) {
        const regions = dom["hoyo-region-select"].value || "OSREL";
        const refreshAfter = state.refreshClonesAfterOp;
        const args = [
            "uninstall-hoyo",
            "--biz",
            game.biz,
            "--regions",
            regions,
            refreshAfter ? "--refresh-clones" : "--no-refresh-clones",
        ];
        if (game.name) {
            args.push("--name", game.name);
        }
        openConfirmModal(
            "Remove HoYoPlay Game",
            `Permanently delete "${game.name}" (${game.biz}) from ${game.install_folder || "hoyo/"} and clear its Sophon cache?\n\nRefresh idle clones afterward: ${refreshAfter ? "Yes" : "No"}`,
            "Uninstall Game",
            () => {
                runGameManagerAction("HoYoPlay Uninstall", args);
            },
            true
        );
    }

    function handleMasterExposeToggle(cb) {
        const wantExpose = Boolean(cb.checked);
        cb.checked = !wantExpose;
        const m = (state.status && state.status.master) || {};
        const iscsi = m.iscsi || {};
        const targetLabel = wantExpose
            ? (iscsi.saved_targets && iscsi.saved_targets.length ? iscsi.saved_targets.join(", ") : (iscsi.saved_backstores || []).join(", "))
            : (iscsi.targets && iscsi.targets.length ? iscsi.targets.join(", ") : (iscsi.backstores || []).join(", "));

        const title = wantExpose
            ? "Expose game_master via iSCSI"
            : "Unexpose game_master from iSCSI";
        const body = wantExpose
            ? `Verify ${m.vm_name || "tiny10"} is STOPPED and unmounted, restore LIO target (${targetLabel || "saved backup"}), and run saveconfig?`
            : `Save LIO target metadata (${targetLabel || "current LIO export"}) to ${iscsi.backup_file || "backup"} and detach lv_game_master from LIO?`;

        openConfirmModal(
            title,
            body,
            wantExpose ? "Expose" : "Unexpose",
            () => {
                runMutatingAction(
                    "Master iSCSI Export",
                    ["set-master-expose", "--expose", wantExpose ? "true" : "false"],
                    (payload) => {
                        showToast(payload.detail || (wantExpose ? "Master LV exposed via iSCSI." : "Master LV unexposed from iSCSI."), "ok");
                    }
                );
            },
            !wantExpose
        );
    }

    function handleMaintenanceMountToggle(target, cb) {
        const want = Boolean(cb.checked);
        // Revert immediately; the next status refresh reflects the real state.
        cb.checked = !want;
        const label =
            target === "master"
                ? "Master maintenance mount"
                : `Maintenance mount ${target}`;
        runMutatingAction(
            label,
            [
                "maintenance-mount",
                "--target",
                target,
                "--enabled",
                want ? "true" : "false",
            ],
            (payload) => {
                const mount = (payload && payload.mount) || {};
                showToast(
                    mount.message ||
                        (want
                            ? "Maintenance mount enabled."
                            : "Maintenance mount disabled."),
                    "ok"
                );
            }
        );
    }

    function getScheduleTargetInfo(st, target) {
        const sched = (st && st.schedule) || {};
        const targets = sched.targets || {};
        if (targets[target]) {
            return targets[target];
        }
        if (target === "vm") {
            const times = Array.isArray(sched.update_times)
                ? sched.update_times
                : ["04:00", "06:00", "08:00"];
            return {
                mode: "times",
                times,
                times_csv: times.join(","),
                timer_unit: "nas-game-updater-vm.timer",
                service_unit: "nas-game-updater-vm.service",
                timer_installed: false,
                service_installed: false,
                clone_refresh: "follow",
            };
        }
        return {
            mode: "interval",
            interval_min: 10,
            timer_unit: `nas-game-updater-${target}.timer`,
            service_unit: `nas-game-updater-${target}.service`,
            timer_installed: false,
            service_installed: false,
            clone_refresh: "if_changed",
        };
    }

    function formatServiceResultText(svcUnit) {
        if (!svcUnit || !svcUnit.installed) {
            return "-";
        }
        if (svcUnit.result) {
            const exitTxt =
                svcUnit.exec_main_status !== null && svcUnit.exec_main_status !== undefined
                    ? ` (exit ${svcUnit.exec_main_status})`
                    : "";
            return `${svcUnit.result}${exitTxt}`;
        }
        return svcUnit.active_state || "-";
    }

    function renderTimerPills(activeEl, enabledEl, timerUnit) {
        if (timerUnit && timerUnit.installed) {
            setPill(activeEl, timerUnit.active_state, formatUnitStateVariant(timerUnit));
            setPill(
                enabledEl,
                timerUnit.enabled ? "enabled" : timerUnit.unit_file_state,
                timerUnit.enabled ? "info" : "neutral"
            );
        } else {
            setPill(activeEl, "not installed", "neutral");
            setPill(enabledEl, "disabled", "neutral");
        }
    }

    function populateIntervalSelectOptions(selectEl, allowedList, currentVal) {
        const intervals =
            Array.isArray(allowedList) && allowedList.length
                ? allowedList
                : H.ALLOWED_UPDATE_INTERVALS_MIN;
        const desired = String(currentVal);
        const existingValues = Array.from(selectEl.options).map((o) => o.value);
        const targetValues = intervals.map((m) => String(m));
        const same =
            existingValues.length === targetValues.length &&
            existingValues.every((v, idx) => v === targetValues[idx]);
        if (!same) {
            const opts = intervals.map((mins) => {
                const opt = document.createElement("option");
                opt.value = String(mins);
                const label = H.formatIntervalLabel(mins);
                opt.textContent = mins === 10 ? `${label} (default)` : label;
                return opt;
            });
            selectEl.replaceChildren(...opts);
        }
        selectEl.value = targetValues.includes(desired) ? desired : "10";
    }

    function renderIntervalScheduleCard(st, target) {
        const canEdit = hasAdminAccess();
        const info = getScheduleTargetInfo(st, target);
        const timerUnit = (st.units && st.units[info.timer_unit]) || {};
        const svcUnit = (st.units && st.units[info.service_unit]) || {};
        const nowMs = st.generated_at_epoch_ms || Date.now();
        const allowed = st.schedule && st.schedule.allowed_intervals_min;

        const selectEl = dom[`${target}-sched-interval`];
        populateIntervalSelectOptions(selectEl, allowed, state.scheduleFormIntervals[target]);
        selectEl.disabled = !canEdit || state.busyAction;

        const chosen = Number.parseInt(selectEl.value, 10) || 10;
        let calText = "-";
        try {
            calText = `OnCalendar=${H.formatSystemdIntervalCalendar(chosen)}`;
        } catch (_err) {
            calText = "-";
        }
        dom[`${target}-sched-oncalendar`].textContent = calText;

        renderTimerPills(
            dom[`${target}-sched-active-badge`],
            dom[`${target}-sched-enabled-badge`],
            timerUnit
        );
        dom[`${target}-sched-dirty-badge`].hidden = !state.scheduleDirty[target];

        dom[`${target}-sched-next`].textContent = timerUnit.next_elapse_iso
            ? `${timerUnit.next_elapse_iso} (${H.formatRelativeTime(timerUnit.next_elapse_epoch_ms, nowMs)})`
            : "-";
        dom[`${target}-sched-last`].textContent = timerUnit.last_trigger_iso
            ? `${timerUnit.last_trigger_iso} (${H.formatRelativeTime(timerUnit.last_trigger_epoch_ms, nowMs)})`
            : "-";
        dom[`${target}-sched-result`].textContent = formatServiceResultText(svcUnit);

        dom[`btn-${target}-sched-save`].disabled = !canEdit || state.busyAction;
        dom[`btn-${target}-sched-install`].hidden = Boolean(timerUnit.installed);
        dom[`btn-${target}-sched-install`].disabled = !canEdit || state.busyAction;
        const toggleBtn = dom[`btn-${target}-sched-toggle`];
        toggleBtn.hidden = !timerUnit.installed;
        toggleBtn.textContent = timerUnit.enabled ? "Disable Timer" : "Enable Timer";
        toggleBtn.dataset.action = timerUnit.enabled ? "disable" : "enable";
        toggleBtn.disabled = !canEdit || state.busyAction;
        dom[`btn-${target}-sched-reset`].disabled = !state.scheduleDirty[target] || state.busyAction;
    }

    function renderVmScheduleCard(st) {
        const canEdit = hasAdminAccess();
        const info = getScheduleTargetInfo(st, "vm");
        const timerUnit = (st.units && st.units[info.timer_unit]) || {};
        const svcUnit = (st.units && st.units[info.service_unit]) || {};
        const nowMs = st.generated_at_epoch_ms || Date.now();

        dom["sched-tz-note"].textContent = `Local TZ: ${st.system.timezone}`;
        dom["sched-dirty-badge"].hidden = !state.scheduleDirty.vm;
        renderTimerPills(
            dom["vm-sched-active-badge"],
            dom["vm-sched-enabled-badge"],
            timerUnit
        );
        dom["vm-sched-next"].textContent = timerUnit.next_elapse_iso
            ? `${timerUnit.next_elapse_iso} (${H.formatRelativeTime(timerUnit.next_elapse_epoch_ms, nowMs)})`
            : "-";
        dom["vm-sched-last"].textContent = timerUnit.last_trigger_iso
            ? `${timerUnit.last_trigger_iso} (${H.formatRelativeTime(timerUnit.last_trigger_epoch_ms, nowMs)})`
            : "-";
        dom["vm-sched-result"].textContent = formatServiceResultText(svcUnit);

        const schedValid = validateScheduleEditor();
        dom["btn-sched-save"].disabled = !canEdit || state.busyAction || !schedValid;
        dom["btn-sched-install"].hidden = Boolean(timerUnit.installed);
        dom["btn-sched-install"].disabled = !canEdit || state.busyAction || !schedValid;
        dom["btn-sched-toggle-enable"].hidden = !timerUnit.installed;
        dom["btn-sched-toggle-enable"].textContent = timerUnit.enabled
            ? "Disable Timer"
            : "Enable Timer";
        dom["btn-sched-toggle-enable"].dataset.action = timerUnit.enabled ? "disable" : "enable";
        dom["btn-sched-toggle-enable"].disabled = !canEdit || state.busyAction;
        dom["btn-sched-reset"].disabled = !state.scheduleDirty.vm || state.busyAction;
    }

    function buildScheduleSummaryRows(st) {
        const nowMs = st.generated_at_epoch_ms || Date.now();
        const defs = [
            { target: "vm", label: "VM (FC Online)" },
            { target: "steam", label: "SteamLibrary" },
            { target: "hoyo", label: "HoYoPlay" },
        ];
        return defs.map(({ target, label }) => {
            const info = getScheduleTargetInfo(st, target);
            const timerUnit = (st.units && st.units[info.timer_unit]) || {};
            const svcUnit = (st.units && st.units[info.service_unit]) || {};
            const schedText =
                info.mode === "interval"
                    ? `Every ${H.formatIntervalLabel(info.interval_min || 10)}`
                    : (info.times || []).join(", ") || "-";
            const nextText = timerUnit.next_elapse_iso
                ? `${timerUnit.next_elapse_iso} (${H.formatRelativeTime(timerUnit.next_elapse_epoch_ms, nowMs)})`
                : "-";
            const statePill = timerUnit.installed
                ? createPill(
                    timerUnit.enabled ? timerUnit.active_state : timerUnit.unit_file_state,
                    timerUnit.enabled ? formatUnitStateVariant(timerUnit) : "neutral"
                )
                : createPill("not installed", "neutral");
            return {
                target,
                label,
                schedText,
                statePill,
                nextText,
                resultText: formatServiceResultText(svcUnit),
            };
        });
    }

    function renderTabUpdates(st) {
        const canEdit = hasAdminAccess();
        const busy = state.busyAction || isJobRunning();

        dom["btn-force-update-now"].disabled = !canEdit || busy;
        dom["btn-dry-run-update"].disabled = !canEdit || busy;

        const sched = st.schedule || {};
        const rows = buildScheduleSummaryRows(st).map((row) => {
            const tr = document.createElement("tr");
            const tdTarget = document.createElement("td");
            const strong = document.createElement("strong");
            strong.textContent = row.label;
            tdTarget.appendChild(strong);

            const tdSched = document.createElement("td");
            tdSched.textContent = row.schedText;

            const tdState = document.createElement("td");
            tdState.appendChild(row.statePill);

            const tdNext = document.createElement("td");
            tdNext.textContent = row.nextText;

            const tdResult = document.createElement("td");
            tdResult.textContent = row.resultText;

            tr.append(tdTarget, tdSched, tdState, tdNext, tdResult);
            return tr;
        });
        dom["sched-sum-tbody"].replaceChildren(...rows);

        setPill(
            dom["sched-sum-autorefresh-badge"],
            `Auto-refresh clones: ${sched.auto_refresh_clones ? "Enabled" : "Disabled"}`,
            sched.auto_refresh_clones ? "ok" : "neutral"
        );
    }

    function renderTabSettings(st) {
        const canEdit = hasAdminAccess();
        const sched = st.schedule || {};
        const watcherUnit = st.units["nas-clone-watcher.service"];

        dom["sched-legacy-warning"].hidden = !sched.legacy_timer_installed;
        dom["sched-options-dirty-badge"].hidden = !state.scheduleDirty.options;
        dom["btn-sched-options-save"].disabled = !canEdit || state.busyAction;
        dom["btn-sched-options-reset"].disabled = !state.scheduleDirty.options || state.busyAction;

        const overviewRows = buildScheduleSummaryRows(st).map((row) => {
            const tr = document.createElement("tr");
            const tdTarget = document.createElement("td");
            const strong = document.createElement("strong");
            strong.textContent = row.label;
            tdTarget.appendChild(strong);

            const tdSched = document.createElement("td");
            tdSched.textContent = row.schedText;

            const tdState = document.createElement("td");
            tdState.appendChild(row.statePill);

            const tdNext = document.createElement("td");
            tdNext.textContent = row.nextText;

            const tdAction = document.createElement("td");
            tdAction.className = "col-actions";
            const editBtn = document.createElement("button");
            editBtn.type = "button";
            editBtn.className = "btn btn-sm btn-secondary";
            editBtn.textContent = "Edit";
            editBtn.addEventListener("click", () => {
                switchTab(row.target, true);
            });
            tdAction.appendChild(editBtn);

            tr.append(tdTarget, tdSched, tdState, tdNext, tdAction);
            return tr;
        });
        dom["sched-overview-tbody"].replaceChildren(...overviewRows);

        dom["watcher-dirty-badge"].hidden = !state.watcherDirty;
        dom["btn-watch-reset"].disabled = !state.watcherDirty || state.busyAction;
        const watchValid = validateWatcherEditor();
        dom["btn-watch-save"].disabled = !canEdit || state.busyAction || !watchValid;
        dom["btn-watch-install"].hidden = watcherUnit.installed;
        dom["btn-watch-install"].disabled = !canEdit || state.busyAction || !watchValid;

        dom["btn-watch-start"].hidden = !watcherUnit.installed;
        dom["btn-watch-stop"].hidden = !watcherUnit.installed;
        dom["btn-watch-restart"].hidden = !watcherUnit.installed;
        dom["btn-watch-toggle-enable"].hidden = !watcherUnit.installed;

        dom["btn-watch-start"].disabled =
            !canEdit || state.busyAction || !watcherUnit.installed || watcherUnit.running;
        dom["btn-watch-stop"].disabled =
            !canEdit || state.busyAction || !watcherUnit.installed || !watcherUnit.running;
        dom["btn-watch-restart"].disabled =
            !canEdit || state.busyAction || !watcherUnit.installed;
        dom["btn-watch-toggle-enable"].textContent = watcherUnit.enabled ? "Disable" : "Enable";
        dom["btn-watch-toggle-enable"].dataset.action = watcherUnit.enabled ? "disable" : "enable";
        dom["btn-watch-toggle-enable"].disabled =
            !canEdit || state.busyAction || !watcherUnit.installed;

        // System paths summary
        const pathEntries = [
            ["Repository", st.system.repo_dir],
            ["Log Directory", st.system.log_dir],
            ["Schedule Config", st.schedule.config_path],
            ["Watcher Config", st.watcher.config_path],
            ["Shared Lock File", st.lock.path],
            ["Systemd Directory", st.systemd_dir || st.system.systemd_dir],
            ["Run-As User", st.system.run_as_user],
            ["Master Volume", `${st.master.vg}/${st.master.lv}`],
            ["Thin Pool", `${st.thinpool.vg}/${st.thinpool.lv}`],
            ["Updater VM", st.master.vm_name],
            ["Master Mountpoint", st.master.mount_dir],
            ["Steam Download Staging", st.system.steam_download_staging || "(disabled)"],
            ["Clone Mount Root", st.system.maintenance_mount_root || "/mnt"],
            ["Master LIO Backup", st.system.master_lio_backup],
            ["VM Serial Log", st.system.vm_status_log],
            ["Host Timezone", st.system.timezone],
        ];
        const nodes = pathEntries.map(([label, val]) => {
            const div = document.createElement("div");
            div.className = "path-item";
            const dt = document.createElement("dt");
            dt.textContent = label;
            const dd = document.createElement("dd");
            const code = document.createElement("code");
            code.textContent = val || "-";
            dd.appendChild(code);
            div.appendChild(dt);
            div.appendChild(dd);
            return div;
        });
        dom["sys-paths-grid"].replaceChildren(...nodes);
    }

    // -----------------------------------------------------------------------
    // Tab 3 Editors (Schedule & Watcher Timing)
    // -----------------------------------------------------------------------

    function syncVmScheduleFormFromStatus() {
        if (!state.status || !state.status.schedule) {
            return;
        }
        const vmInfo = getScheduleTargetInfo(state.status, "vm");
        state.scheduleFormTimes = Array.isArray(vmInfo.times)
            ? vmInfo.times.slice()
            : ["04:00", "06:00", "08:00"];
        dom["sched-times-input"].value = state.scheduleFormTimes.join(",");
        renderScheduleChips();
        validateScheduleEditor();
    }

    function syncIntervalScheduleFormFromStatus(target) {
        if (!state.status || !state.status.schedule) {
            return;
        }
        const info = getScheduleTargetInfo(state.status, target);
        const mins = Number.parseInt(String(info.interval_min || 10), 10) || 10;
        state.scheduleFormIntervals[target] = mins;
        const allowed = state.status.schedule.allowed_intervals_min;
        populateIntervalSelectOptions(dom[`${target}-sched-interval`], allowed, mins);
    }

    function syncScheduleOptionsFromStatus() {
        if (!state.status || !state.status.schedule) {
            return;
        }
        state.scheduleFormAutoRefresh = Boolean(state.status.schedule.auto_refresh_clones);
        dom["sched-auto-refresh"].checked = state.scheduleFormAutoRefresh;
    }

    function renderScheduleChips() {
        const container = dom["sched-chips"];
        if (!state.scheduleFormTimes.length) {
            const span = document.createElement("span");
            span.className = "muted";
            span.textContent = "No times selected.";
            container.replaceChildren(span);
            return;
        }
        const chips = state.scheduleFormTimes.map((timeStr) => {
            const chip = document.createElement("span");
            chip.className = "time-chip";
            const label = document.createElement("span");
            label.textContent = timeStr;
            const removeBtn = document.createElement("button");
            removeBtn.type = "button";
            removeBtn.className = "chip-remove";
            removeBtn.title = `Remove ${timeStr}`;
            removeBtn.setAttribute("aria-label", `Remove ${timeStr}`);
            removeBtn.textContent = "×";
            removeBtn.addEventListener("click", () => {
                removeScheduleTime(timeStr);
            });
            chip.appendChild(label);
            chip.appendChild(removeBtn);
            return chip;
        });
        container.replaceChildren(...chips);
    }

    function removeScheduleTime(timeStr) {
        if (state.scheduleFormTimes.length <= 1) {
            showToast("At least one update time is required.", "warn");
            return;
        }
        state.scheduleFormTimes = state.scheduleFormTimes.filter((t) => t !== timeStr);
        dom["sched-times-input"].value = state.scheduleFormTimes.join(",");
        state.scheduleDirty.vm = true;
        renderScheduleChips();
        if (state.status) {
            renderVmScheduleCard(state.status);
        }
    }

    function validateScheduleEditor() {
        const raw = dom["sched-times-input"].value.trim();
        const msgEl = dom["sched-validation-msg"];
        const previewEl = dom["sched-oncalendar-preview"];
        try {
            const parsed = H.parseScheduleTimes(raw);
            const onCal = H.formatSystemdOnCalendar(parsed);
            msgEl.textContent = `Normalized: ${parsed.join(", ")}`;
            msgEl.className = "validation-msg is-ok";
            previewEl.textContent = onCal.map((x) => `OnCalendar=${x}`).join("\n");
            return true;
        } catch (err) {
            msgEl.textContent = err.message;
            msgEl.className = "validation-msg is-error";
            previewEl.textContent = "-";
            return false;
        }
    }

    function applyScheduleInputText(showErrors) {
        try {
            const parsed = H.parseScheduleTimes(dom["sched-times-input"].value);
            state.scheduleFormTimes = parsed;
            dom["sched-times-input"].value = parsed.join(",");
            state.scheduleDirty.vm = true;
            renderScheduleChips();
            validateScheduleEditor();
            if (state.status) {
                renderVmScheduleCard(state.status);
            }
            return true;
        } catch (err) {
            validateScheduleEditor();
            if (showErrors) {
                showToast(err.message, "error");
            }
            return false;
        }
    }

    function applySecondsToDurationInputs(inputEl, unitEl, seconds) {
        const split = H.splitSecondsForUnitInput(seconds);
        inputEl.value = split.value;
        unitEl.value = split.unit;
        return split.unit;
    }

    function syncPresetButtons(attrName, currentSec, isValid) {
        const buttons = document.querySelectorAll(`[${attrName}]`);
        for (const btn of buttons) {
            const targetSec = Number(btn.getAttribute(attrName));
            const active =
                isValid && Number.isFinite(targetSec) && Math.abs(targetSec - currentSec) < 1e-6;
            btn.classList.toggle("is-active", active);
        }
    }

    function syncWatcherCardFromStatus() {
        if (!state.status || !state.status.watcher) {
            return;
        }
        const sec = Number(state.status.watcher.disconnect_delay_sec);
        state.watcherCardDelayUnit = applySecondsToDurationInputs(
            dom["watcher-card-delay-input"],
            dom["watcher-card-delay-unit"],
            sec
        );
    }

    function readWatcherCardDelayState() {
        const rawVal = dom["watcher-card-delay-input"].value;
        const unit = dom["watcher-card-delay-unit"].value || "sec";
        const sec = H.convertDurationToSeconds(rawVal, unit);
        const valid = Number.isFinite(sec) && sec >= 0;
        const savedSec =
            state.status && state.status.watcher
                ? Number(state.status.watcher.disconnect_delay_sec)
                : null;
        const changed = valid && savedSec !== null && Math.abs(sec - savedSec) > 1e-6;
        return { rawVal, unit, sec, valid, changed };
    }

    function renderWatcherCardQuickControls(_st, canEdit) {
        const info = readWatcherCardDelayState();
        dom["watcher-card-delay-range"].value = String(
            H.clampWatcherSliderSec(info.valid ? info.sec : 5)
        );
        setPill(
            dom["watcher-card-slider-value"],
            info.valid ? H.formatDurationWithSeconds(info.sec) : "Invalid",
            info.valid ? "info" : "danger"
        );
        syncPresetButtons("data-watcher-card-preset", info.sec, info.valid);

        const showDirty = info.changed || (state.watcherCardDirty && !info.valid);
        dom["watcher-card-dirty-badge"].hidden = !showDirty;

        const msgEl = dom["watcher-card-validation-msg"];
        if (!info.valid) {
            msgEl.textContent = "Disconnect delay must be >= 0 seconds.";
            msgEl.className = "validation-msg watcher-card-validation is-error";
        } else if (info.sec < H.WATCHER_SLIDER_MIN_SEC || info.sec > H.WATCHER_SLIDER_MAX_SEC) {
            msgEl.textContent = `Custom delay: ${H.formatDurationWithSeconds(info.sec)}`;
            msgEl.className = "validation-msg watcher-card-validation is-ok";
        } else {
            msgEl.textContent = "";
            msgEl.className = "validation-msg watcher-card-validation";
        }

        dom["btn-watcher-card-apply"].disabled =
            !canEdit || state.busyAction || !info.valid || !info.changed;
    }

    function syncWatcherFormFromStatus() {
        if (!state.status || !state.status.watcher) {
            return;
        }
        const w = state.status.watcher;
        state.watchDelayUnit = applySecondsToDurationInputs(
            dom["watch-disconnect-delay"],
            dom["watch-disconnect-delay-unit"],
            w.disconnect_delay_sec
        );
        state.watchPollUnit = applySecondsToDurationInputs(
            dom["watch-poll-interval"],
            dom["watch-poll-interval-unit"],
            w.poll_interval_sec
        );
        state.watchRetryUnit = applySecondsToDurationInputs(
            dom["watch-lock-retry"],
            dom["watch-lock-retry-unit"],
            w.lock_retry_sec
        );
        dom["watch-clones-input"].value = w.watch_clones_csv || "lv_game_pc1,lv_game_pc2,lv_game_pc3";
        validateWatcherEditor();
    }

    function getWatcherFormValues() {
        return {
            disconnectDelay: dom["watch-disconnect-delay"].value,
            disconnectDelayUnit: dom["watch-disconnect-delay-unit"].value,
            pollInterval: dom["watch-poll-interval"].value,
            pollIntervalUnit: dom["watch-poll-interval-unit"].value,
            lockRetry: dom["watch-lock-retry"].value,
            lockRetryUnit: dom["watch-lock-retry-unit"].value,
            watchClones: dom["watch-clones-input"].value,
        };
    }

    function validateWatcherEditor() {
        const res = H.validateWatcherTiming(getWatcherFormValues());
        const delaySec = res.normalized.disconnectDelay;
        const delayValid = Number.isFinite(delaySec) && delaySec >= 0;
        dom["watch-disconnect-delay-range"].value = String(
            H.clampWatcherSliderSec(delayValid ? delaySec : 5)
        );
        setPill(
            dom["watch-delay-badge"],
            delayValid ? H.formatDurationWithSeconds(delaySec) : "Invalid",
            delayValid ? "info" : "danger"
        );
        syncPresetButtons("data-watch-preset", delaySec, delayValid);

        dom["watch-disconnect-delay-preview"].textContent = delayValid
            ? `Wait duration after an iSCSI client logs out before refreshing its clone (effective: ${H.formatDurationWithSeconds(delaySec)}).`
            : "Wait duration after an iSCSI client logs out before refreshing its clone (invalid value).";

        const pollSec = res.normalized.pollInterval;
        dom["watch-poll-interval-preview"].textContent =
            Number.isFinite(pollSec) && pollSec > 0
                ? `How frequently iSCSI session states are polled (effective: ${H.formatDurationWithSeconds(pollSec)}).`
                : "How frequently iSCSI session states are polled (invalid value).";

        const retrySec = res.normalized.lockRetry;
        dom["watch-lock-retry-preview"].textContent =
            Number.isFinite(retrySec) && retrySec > 0
                ? `Retry delay when a game update holds the shared lock (effective: ${H.formatDurationWithSeconds(retrySec)}).`
                : "Retry delay when a game update holds the shared lock (invalid value).";

        const msgEl = dom["watch-validation-msg"];
        if (res.ok) {
            msgEl.textContent = `Valid (Delay: ${H.formatDurationWithSeconds(delaySec)}, Poll: ${H.formatDurationShort(pollSec)}, Retry: ${H.formatDurationShort(retrySec)}, ${res.normalized.watchClones.length} clone(s) watched)`;
            msgEl.className = "validation-msg is-ok";
        } else {
            msgEl.textContent = res.errors.join(" ");
            msgEl.className = "validation-msg is-error";
        }
        return res.ok;
    }

    // -----------------------------------------------------------------------
    // Mutating Operations
    // -----------------------------------------------------------------------

    async function runMutatingAction(label, args, onSuccess, apiOptions) {
        state.busyAction = true;
        try {
            renderAll();
            const payload = await runApi(args, Object.assign({ requireAdmin: true }, apiOptions || {}));
            if (typeof onSuccess === "function") {
                onSuccess(payload);
            }
            await refreshStatus({ quiet: true });
            return payload;
        } catch (err) {
            showToast(`${label} failed: ${H.formatCockpitError(err)}`, "error");
            return null;
        } finally {
            state.busyAction = false;
            renderAll();
        }
    }

    function getSelectedUpdateOptions(forceDryRun) {
        const phases = [];
        if (dom["phase-hoyo"].checked) {
            phases.push("hoyo");
        }
        if (dom["phase-steam"].checked) {
            phases.push("steam");
        }
        if (dom["phase-fco"].checked) {
            phases.push("fco");
        }
        const dryRun = Boolean(forceDryRun || dom["opt-dry-run"].checked);
        const noFstrim = Boolean(dom["opt-no-fstrim"].checked);
        const cloneMode = dom["opt-clone-refresh-mode"].value;
        return { phases, dryRun, noFstrim, cloneMode };
    }

    function buildForceUpdateArgs(opts) {
        const args = ["force-update"];
        const allThree =
            opts.phases.length === 3 &&
            opts.phases.includes("hoyo") &&
            opts.phases.includes("steam") &&
            opts.phases.includes("fco");

        if (!allThree) {
            args.push("--only", opts.phases.join(","));
        }
        if (opts.cloneMode === "refresh") {
            args.push("--refresh-clones");
        } else if (opts.cloneMode === "skip") {
            args.push("--no-refresh-clones");
        }
        if (opts.dryRun) {
            args.push("--dry-run");
        }
        if (opts.noFstrim) {
            args.push("--no-fstrim");
        }
        return args;
    }

    function triggerForceUpdate(opts) {
        if (!opts.phases.length) {
            showToast("Select at least one update phase (HoYoPlay, SteamLibrary, or FC Online).", "warn");
            return;
        }
        const args = buildForceUpdateArgs(opts);
        const runNow = () => {
            runMutatingAction("Force Update", args, (payload) => {
                showToast(
                    payload.message || `Started ${payload.unit || "update"} asynchronously.`,
                    "ok"
                );
                if (state.activeTab === "updates") {
                    dom["log-source-select"].value = "active";
                    dom["log-follow-toggle"].checked = true;
                }
            }).then((res) => {
                if (res && state.activeTab === "updates") {
                    loadSelectedLogSource();
                }
            });
        };

        if (opts.dryRun) {
            runNow();
            return;
        }
        const refreshText =
            opts.cloneMode === "refresh"
                ? "refresh idle clones afterward"
                : opts.cloneMode === "skip"
                    ? "skip clone refresh afterward"
                    : "follow AUTO_REFRESH_CLONES setting";
        openConfirmModal(
            "Force Update Now",
            `Start game update asynchronously?\n\nPhases: ${opts.phases.join(", ")}\nPost-update clones: ${refreshText}\n\nNote: Active iSCSI clients will remain untouched; idle clones refresh safely once updates finish.`,
            "Start Update",
            runNow,
            false
        );
    }

    function confirmForceRefresh(clonesList, dryRun) {
        const args = ["force-refresh"];
        if (Array.isArray(clonesList) && clonesList.length > 0) {
            args.push("--clones", clonesList.join(","));
        }
        if (dryRun) {
            args.push("--dry-run");
        }

        const runNow = () => {
            runMutatingAction("Force Refresh", args, (payload) => {
                showToast(
                    payload.message || `Started ${payload.unit || "clone refresh"} asynchronously.`,
                    "ok"
                );
            }).then((res) => {
                if (res && state.activeTab === "updates") {
                    loadSelectedLogSource();
                }
            });
        };

        if (dryRun) {
            runNow();
            return;
        }

        const targetDesc =
            Array.isArray(clonesList) && clonesList.length > 0
                ? clonesList.join(", ")
                : "all configured clones";
        openConfirmModal(
            "Force Refresh Clones",
            `Disconnect any connected iSCSI client(s), recreate thin snapshot(s) for ${targetDesc} from master, then re-serve the clone(s)?\n\nThis explicitly bypasses the active change-review hold. Unmerged client changes are lost.`,
            "Disconnect & Refresh",
            runNow,
            false
        );
    }

    async function handleSaveSchedule(target, action) {
        const args = ["save-schedule", "--action", action];
        if (target === "options") {
            args.push(
                "--auto-refresh-clones",
                dom["sched-auto-refresh"].checked ? "true" : "false"
            );
        } else if (target === "vm") {
            if (action === "save" || action === "install") {
                if (!applyScheduleInputText(true)) {
                    return;
                }
            }
            args.push("--target", "vm");
            if (action === "save" || action === "install" || action === "enable") {
                if (validateScheduleEditor()) {
                    args.push("--times", H.parseScheduleTimes(dom["sched-times-input"].value).join(","));
                }
            }
        } else if (target === "steam" || target === "hoyo") {
            args.push("--target", target);
            if (action === "save" || action === "install" || action === "enable") {
                const rawVal = dom[`${target}-sched-interval`].value;
                try {
                    const mins = H.parseIntervalMinutes(rawVal);
                    args.push("--interval", String(mins));
                } catch (err) {
                    showToast(err.message, "error");
                    return;
                }
            }
        }

        const targetLabel =
            target === "vm"
                ? "VM"
                : target === "steam"
                    ? "SteamLibrary"
                    : target === "hoyo"
                        ? "HoYoPlay"
                        : "Schedule";

        const execute = () =>
            runMutatingAction(`${targetLabel} Schedule (${action})`, args, () => {
                if (target === "options") {
                    state.scheduleDirty.options = false;
                } else if (action === "save" || action === "install" || action === "enable") {
                    state.scheduleDirty[target] = false;
                }
                showToast(`${targetLabel} schedule action '${action}' completed.`, "ok");
            });

        if (action === "disable" || action === "remove") {
            openConfirmModal(
                `Disable ${targetLabel} Schedule`,
                `Disable automatic scheduled updates for ${targetLabel}? You can still run updates manually at any time.`,
                "Disable Timer",
                execute,
                true
            );
            return;
        }
        await execute();
    }

    async function handleApplyWatcherCardDelay() {
        const info = readWatcherCardDelayState();
        if (!info.valid) {
            if (state.status) {
                renderTabClones(state.status);
            }
            showToast("Disconnect delay must be >= 0 seconds.", "error");
            return;
        }
        await runMutatingAction(
            "Watcher Delay",
            ["save-watcher", "--action", "save", "--disconnect-delay", String(info.sec)],
            (payload) => {
                state.watcherCardDirty = false;
                const durText = H.formatDurationWithSeconds(info.sec);
                if (payload && payload.restarted) {
                    showToast(`Disconnect delay updated to ${durText} and watcher restarted.`, "ok");
                } else {
                    showToast(`Disconnect delay saved (${durText}).`, "ok");
                }
            }
        );
    }

    async function handleSaveWatcher(action, options) {
        const opts = options || {};
        const vals = getWatcherFormValues();
        const shouldSendConfig =
            action === "save" ||
            action === "install" ||
            (Boolean(opts.applySettingsIfDirty) && state.watcherDirty);

        if (shouldSendConfig) {
            const check = H.validateWatcherTiming(vals);
            if (!check.ok) {
                validateWatcherEditor();
                showToast(check.errors.join(" "), "error");
                return;
            }
        }
        const args = ["save-watcher", "--action", action];
        let savedDelaySec = null;
        if (shouldSendConfig) {
            const check = H.validateWatcherTiming(vals);
            savedDelaySec = check.normalized.disconnectDelay;
            args.push(
                "--disconnect-delay",
                String(check.normalized.disconnectDelay),
                "--poll-interval",
                String(check.normalized.pollInterval),
                "--lock-retry-interval",
                String(check.normalized.lockRetry),
                "--clones",
                check.normalized.watchClones.join(",")
            );
        }

        const execute = () =>
            runMutatingAction(`Watcher (${action})`, args, (payload) => {
                if (shouldSendConfig) {
                    state.watcherDirty = false;
                    state.watcherCardDirty = false;
                }
                if (action === "save" && savedDelaySec !== null) {
                    const durText = H.formatDurationWithSeconds(savedDelaySec);
                    if (payload && payload.restarted) {
                        showToast(`Saved watcher timing (${durText}) and restarted watcher.`, "ok");
                    } else {
                        showToast(`Saved watcher timing (${durText}).`, "ok");
                    }
                } else {
                    showToast(`Clone watcher action '${action}' completed.`, "ok");
                }
            });

        if (action === "stop" || action === "disable" || action === "remove") {
            openConfirmModal(
                "Stop / Disable Clone Watcher",
                `Run '${action}' on nas-clone-watcher.service? Automatic clone refresh on client disconnect will pause until re-started.`,
                "Confirm",
                execute,
                true
            );
            return;
        }
        await execute();
    }

    // -----------------------------------------------------------------------
    // Logs & Journal Streaming (Tab 2)
    // -----------------------------------------------------------------------

    function stopJournalStream() {
        if (state.journalStream) {
            try {
                state.journalStream.close("terminated");
            } catch (_err) {
                // ignore
            }
            state.journalStream = null;
        }
        state.streamUnit = null;
        dom["log-live-badge"].hidden = true;
    }

    function resolveActiveLogUnit() {
        const st = state.status;
        if (!st) {
            return "nas-game-updater.service";
        }
        if (st.active_job && st.active_job.running && st.active_job.unit) {
            return st.active_job.unit;
        }
        const candidates = [
            "nas-game-manager-manual.service",
            "nas-game-updater-manual.service",
            "nas-clone-refresh-manual.service",
            "nas-clone-changes-manual.service",
            "nas-game-updater-vm.service",
            "nas-game-updater-steam.service",
            "nas-game-updater-hoyo.service",
            "nas-game-updater.service",
        ];
        let bestUnit = "nas-game-updater-vm.service";
        let bestTs = -1;
        for (const u of candidates) {
            const info = st.units && st.units[u];
            if (!info || !info.installed) {
                continue;
            }
            const ts = info.state_change_epoch_ms || info.active_enter_epoch_ms || 0;
            if (ts > bestTs) {
                bestTs = ts;
                bestUnit = u;
            }
        }
        return bestUnit;
    }

    function appendConsoleText(chunk) {
        const pre = dom["log-output"];
        let nextText = pre.textContent + chunk;
        if (nextText.length > MAX_CONSOLE_CHARS) {
            nextText = nextText.slice(nextText.length - MAX_CONSOLE_CHARS);
        }
        pre.textContent = nextText;
        if (dom["log-autoscroll-toggle"].checked) {
            pre.scrollTop = pre.scrollHeight;
        }
    }

    function startJournalStream(unit) {
        if (!JOURNAL_UNITS.includes(unit)) {
            return;
        }
        if (state.journalStream && state.streamUnit === unit) {
            return;
        }
        stopJournalStream();
        dom["log-output"].textContent = "";
        dom["log-meta-text"].textContent = `Streaming live journal for ${unit}`;
        dom["log-live-badge"].hidden = false;
        state.streamUnit = unit;

        const proc = cockpit.spawn(
            ["journalctl", "-u", unit, "-n", "150", "-f", "--no-pager", "-o", "short-iso"],
            { superuser: "try", err: "out", environ: ["LC_ALL=C"] }
        );
        state.journalStream = proc;
        proc.stream((data) => {
            if (state.journalStream !== proc) {
                return;
            }
            appendConsoleText(data);
        });
        proc.catch((err) => {
            if (state.journalStream !== proc) {
                return;
            }
            state.journalStream = null;
            state.streamUnit = null;
            dom["log-live-badge"].hidden = true;
            if (!err || err.problem !== "terminated") {
                appendConsoleText(`\n[stream stopped: ${H.formatCockpitError(err)}]\n`);
            }
        });
    }

    function syncActiveLogFollowState() {
        const src = dom["log-source-select"].value;
        const follow = dom["log-follow-toggle"].checked;
        if (!follow || src === "file") {
            return;
        }
        const unit = src === "active" ? resolveActiveLogUnit() : src.replace(/^journal:/, "");
        if (unit && state.streamUnit !== unit) {
            startJournalStream(unit);
        }
    }

    async function loadLogFilesList() {
        const res = await runApi(["list-logs"], { requireAdmin: false });
        state.logFiles = Array.isArray(res.files) ? res.files : [];
        const sel = dom["log-file-select"];
        const prev = sel.value;
        if (!state.logFiles.length) {
            const opt = document.createElement("option");
            opt.value = "";
            opt.textContent = "No log files found";
            sel.replaceChildren(opt);
            return null;
        }
        const opts = state.logFiles.map((f) => {
            const opt = document.createElement("option");
            opt.value = f.name;
            opt.textContent = `${f.name} (${H.formatBytes(f.size_bytes)})`;
            return opt;
        });
        sel.replaceChildren(...opts);
        if (prev && state.logFiles.some((f) => f.name === prev)) {
            sel.value = prev;
        } else {
            sel.value = state.logFiles[0].name;
        }
        return sel.value;
    }

    async function loadSelectedLogSource() {
        const src = dom["log-source-select"].value;
        const isFile = src === "file";
        dom["log-file-wrap"].hidden = !isFile;
        dom["log-follow-toggle"].disabled = isFile;

        if (isFile) {
            stopJournalStream();
            dom["log-meta-text"].textContent = "Loading log file...";
            try {
                const selectedName = await loadLogFilesList();
                if (!selectedName) {
                    dom["log-output"].textContent = "(No log files found in log directory)";
                    dom["log-meta-text"].textContent = "Log Files";
                    return;
                }
                const data = await runApi(["read-log", "--name", selectedName, "--tail", "400"], {
                    requireAdmin: false,
                });
                dom["log-output"].textContent = data.content || "(empty log file)";
                dom["log-meta-text"].textContent =
                    `${data.name} · ${data.lines} line(s)${data.truncated ? " (showing tail)" : ""}`;
                if (dom["log-autoscroll-toggle"].checked) {
                    dom["log-output"].scrollTop = dom["log-output"].scrollHeight;
                }
            } catch (err) {
                dom["log-output"].textContent = `Error reading log: ${H.formatCockpitError(err)}`;
            }
            return;
        }

        const unit = src === "active" ? resolveActiveLogUnit() : src.replace(/^journal:/, "");
        if (dom["log-follow-toggle"].checked) {
            startJournalStream(unit);
            return;
        }

        stopJournalStream();
        dom["log-meta-text"].textContent = `Loading journal for ${unit}...`;
        try {
            const data = await runApi(["journal", "--unit", unit, "--lines", "200"], {
                requireAdmin: false,
            });
            dom["log-output"].textContent = data.content || `(No journal entries for ${unit})`;
            dom["log-meta-text"].textContent = `Journal: ${unit} (last ${data.lines} lines)`;
            if (dom["log-autoscroll-toggle"].checked) {
                dom["log-output"].scrollTop = dom["log-output"].scrollHeight;
            }
        } catch (err) {
            dom["log-output"].textContent =
                `Could not read journal for ${unit}: ${H.formatCockpitError(err)}`;
            dom["log-meta-text"].textContent = `Journal: ${unit}`;
        }
    }

    function refreshLogViewIfNeeded() {
        if (!dom["log-output"].textContent && !state.journalStream) {
            loadSelectedLogSource();
        } else {
            syncActiveLogFollowState();
        }
    }

    // -----------------------------------------------------------------------
    // Storage & Disk Management, Clone Add/Remove & IQN Editing
    // -----------------------------------------------------------------------

    function setValidationMessage(el, message, kind) {
        if (!el) {
            return;
        }
        el.textContent = message || "";
        el.className =
            kind === "error"
                ? "validation-msg is-error"
                : kind === "ok"
                  ? "validation-msg is-ok"
                  : "validation-msg";
    }

    function collectExistingTargetLabels() {
        const st = state.status;
        const labels = [];
        if (!st) {
            return labels;
        }
        for (const c of st.clones || []) {
            for (const t of c.targets || []) {
                labels.push(t);
            }
        }
        if (st.master && st.master.iscsi) {
            for (const t of st.master.iscsi.targets || []) {
                labels.push(t);
            }
            for (const t of st.master.iscsi.saved_targets || []) {
                labels.push(t);
            }
        }
        return labels;
    }

    function openAddCloneModal() {
        if (!hasAdminAccess()) {
            showToast("Enable Administrative Access in Cockpit to add clones.", "warn");
            return;
        }
        const st = state.status || {};
        const curClones = (st.clones || []).map((c) => c.clone_lv);
        let nextIdx = curClones.length + 1;
        while (curClones.includes(`lv_game_pc${nextIdx}`)) {
            nextIdx += 1;
        }
        const suggestedLv = `lv_game_pc${nextIdx}`;
        const existingTargets = collectExistingTargetLabels();

        state.addCloneCustomIqn = false;
        state.addCloneCustomBackstore = false;
        dom["add-clone-lv"].value = suggestedLv;
        dom["add-clone-create-lv"].checked = true;
        dom["add-clone-serve-iscsi"].checked = true;
        dom["add-clone-iscsi-fields"].hidden = false;
        dom["add-clone-iqn"].value = H.suggestCloneIqn(suggestedLv, existingTargets);
        dom["add-clone-backstore"].value = H.suggestBackstoreName(suggestedLv);
        dom["add-clone-portal-ip"].value = "0.0.0.0";
        dom["add-clone-portal-port"].value = "3260";
        dom["add-clone-acl-mode"].value = "demo";
        dom["add-clone-initiators-row"].hidden = true;
        dom["add-clone-initiators"].value = "";
        setValidationMessage(dom["add-clone-msg"], "");
        dom["add-clone-modal"].hidden = false;
        dom["add-clone-lv"].focus();
    }

    function closeAddCloneModal() {
        dom["add-clone-modal"].hidden = true;
    }

    function syncAddCloneAutoFields() {
        const lvVal = String(dom["add-clone-lv"].value || "").trim();
        const existingTargets = collectExistingTargetLabels();
        if (!state.addCloneCustomIqn) {
            dom["add-clone-iqn"].value = H.suggestCloneIqn(lvVal || "lv_game_pc", existingTargets);
        }
        if (!state.addCloneCustomBackstore) {
            dom["add-clone-backstore"].value = H.suggestBackstoreName(lvVal || "lv_game_pc");
        }
    }

    async function submitAddClone() {
        const cloneLv = String(dom["add-clone-lv"].value || "").trim();
        const createLv = dom["add-clone-create-lv"].checked;
        const serveIscsi = dom["add-clone-serve-iscsi"].checked;
        const aclMode = dom["add-clone-acl-mode"].value || "demo";
        const portalIp = String(dom["add-clone-portal-ip"].value || "0.0.0.0").trim();
        const portalPort = String(dom["add-clone-portal-port"].value || "3260").trim();

        if (!cloneLv) {
            setValidationMessage(dom["add-clone-msg"], "Enter a clone LV name.", "error");
            return;
        }
        const args = ["add-clone", "--clone", cloneLv];
        if (!createLv) {
            args.push("--no-create-lv");
        }
        if (!serveIscsi) {
            args.push("--no-serve-iscsi");
        } else {
            try {
                const normIqn = H.validateIscsiIqn(dom["add-clone-iqn"].value, "Target IQN");
                const normBs = H.validateBackstoreName(dom["add-clone-backstore"].value);
                args.push(
                    "--iqn",
                    normIqn,
                    "--backstore",
                    normBs,
                    "--portal-ip",
                    portalIp,
                    "--portal-port",
                    portalPort,
                    "--acl-mode",
                    aclMode
                );
                if (aclMode === "static") {
                    const rawInits = String(dom["add-clone-initiators"].value || "")
                        .split(",")
                        .map((s) => s.trim())
                        .filter(Boolean);
                    if (!rawInits.length) {
                        throw new Error("Enter at least one allowed client initiator IQN.");
                    }
                    const normInits = rawInits.map((i) => H.validateIscsiIqn(i, "Initiator IQN"));
                    args.push("--initiators", normInits.join(","));
                }
            } catch (err) {
                setValidationMessage(dom["add-clone-msg"], err.message, "error");
                return;
            }
        }

        state.busyAction = true;
        dom["btn-add-clone-ok"].disabled = true;
        try {
            const res = await runApi(args, { requireAdmin: true });
            closeAddCloneModal();
            showToast(res.message || `Added clone ${cloneLv}.`, "ok");
            await refreshStatus({ quiet: true });
            if (state.storageLoadedOnce) {
                loadStorageStatus({ quiet: true });
            }
        } catch (err) {
            setValidationMessage(dom["add-clone-msg"], H.formatCockpitError(err), "error");
        } finally {
            state.busyAction = false;
            dom["btn-add-clone-ok"].disabled = false;
            if (state.status) {
                renderAll();
            }
        }
    }

    function openRemoveCloneModal(cloneObj) {
        if (!hasAdminAccess() || !cloneObj) {
            return;
        }
        state.removeCloneTarget = cloneObj.clone_lv;
        const targetsDesc =
            Array.isArray(cloneObj.targets) && cloneObj.targets.length
                ? ` (iSCSI target: ${cloneObj.targets.join(", ")})`
                : "";
        const isActive =
            cloneObj.state === "ACTIVE" ||
            (Array.isArray(cloneObj.active_sessions) && cloneObj.active_sessions.length > 0);
        dom["remove-clone-summary"].textContent =
            `Remove served clone ${cloneObj.vg}/${cloneObj.clone_lv}${targetsDesc}?` +
            (isActive ? " Warning: a client session is currently connected." : "");
        dom["remove-clone-delete-lv"].checked = true;
        dom["remove-clone-clean-state"].checked = true;
        dom["remove-clone-disconnect"].checked = false;
        dom["remove-clone-modal"].hidden = false;
    }

    function closeRemoveCloneModal() {
        dom["remove-clone-modal"].hidden = true;
        state.removeCloneTarget = null;
    }

    async function submitRemoveClone() {
        const cloneLv = state.removeCloneTarget;
        if (!cloneLv) {
            return;
        }
        const args = ["remove-clone", "--clone", cloneLv];
        if (!dom["remove-clone-delete-lv"].checked) {
            args.push("--keep-lv");
        }
        if (!dom["remove-clone-clean-state"].checked) {
            args.push("--keep-state");
        }
        if (dom["remove-clone-disconnect"].checked) {
            args.push("--disconnect-clients");
        }
        state.busyAction = true;
        dom["btn-remove-clone-ok"].disabled = true;
        try {
            const res = await runApi(args, { requireAdmin: true });
            closeRemoveCloneModal();
            showToast(res.message || `Removed clone ${cloneLv}.`, "ok");
            await refreshStatus({ quiet: true });
            if (state.storageLoadedOnce) {
                loadStorageStatus({ quiet: true });
            }
        } catch (err) {
            showToast(`Remove clone failed: ${H.formatCockpitError(err)}`, "error");
        } finally {
            state.busyAction = false;
            dom["btn-remove-clone-ok"].disabled = false;
            if (state.status) {
                renderAll();
            }
        }
    }

    function openEditIqnModal(targetKey, displayLabel, targetLabels, hasActiveSession) {
        if (!hasAdminAccess()) {
            return;
        }
        const iqns = [];
        for (const lbl of Array.isArray(targetLabels) ? targetLabels : []) {
            const iqn = H.extractIqnFromTargetLabel(lbl);
            if (iqn && iqn.startsWith("iqn.") && !iqns.includes(iqn)) {
                iqns.push(iqn);
            }
        }
        if (!iqns.length) {
            showToast(`No iSCSI target IQN found for ${displayLabel}.`, "warn");
            return;
        }
        state.editIqnTarget = targetKey;
        dom["edit-iqn-summary"].textContent =
            `Update the serving iSCSI target IQN for ${displayLabel}.` +
            (hasActiveSession ? " Client session is currently ACTIVE." : "");

        const opts = iqns.map((iqn) => {
            const opt = document.createElement("option");
            opt.value = iqn;
            opt.textContent = iqn;
            return opt;
        });
        dom["edit-iqn-old"].replaceChildren(...opts);
        dom["edit-iqn-old"].disabled = iqns.length <= 1;
        dom["edit-iqn-new"].value = iqns[0];
        dom["edit-iqn-disconnect"].checked = false;
        setValidationMessage(dom["edit-iqn-msg"], "");
        dom["edit-iqn-modal"].hidden = false;
        dom["edit-iqn-new"].focus();
    }

    function closeEditIqnModal() {
        dom["edit-iqn-modal"].hidden = true;
        state.editIqnTarget = null;
    }

    async function submitEditIqn() {
        if (!state.editIqnTarget) {
            return;
        }
        const oldIqn = dom["edit-iqn-old"].value || "";
        let newIqn;
        try {
            newIqn = H.validateIscsiIqn(dom["edit-iqn-new"].value, "New target IQN");
        } catch (err) {
            setValidationMessage(dom["edit-iqn-msg"], err.message, "error");
            return;
        }
        const args = [
            "set-target-iqn",
            "--target",
            state.editIqnTarget,
            "--iqn",
            newIqn,
        ];
        if (oldIqn) {
            args.push("--old-iqn", oldIqn);
        }
        if (dom["edit-iqn-disconnect"].checked) {
            args.push("--disconnect-clients");
        }

        state.busyAction = true;
        dom["btn-edit-iqn-ok"].disabled = true;
        try {
            const res = await runApi(args, { requireAdmin: true });
            closeEditIqnModal();
            showToast(res.message || "Updated iSCSI target IQN.", "ok");
            await refreshStatus({ quiet: true });
        } catch (err) {
            setValidationMessage(dom["edit-iqn-msg"], H.formatCockpitError(err), "error");
        } finally {
            state.busyAction = false;
            dom["btn-edit-iqn-ok"].disabled = false;
            if (state.status) {
                renderAll();
            }
        }
    }

    // --- Storage & Disks Tab ---

    function onStorageTabActivated() {
        loadStorageStatus({ quiet: true });
    }

    async function loadStorageStatus(options) {
        const opts = options || {};
        if (state.storageLoading) {
            return;
        }
        state.storageLoading = true;
        try {
            const payload = await runApi(["storage-status"], { requireAdmin: false });
            state.storageData = payload;
            state.storageLoadedOnce = true;
            if (!state.storagePathsDirty) {
                syncStoragePathsForm();
            }
            renderTabStorage(state.status);
        } catch (err) {
            if (!opts.quiet) {
                showToast(`Failed to load storage inventory: ${H.formatCockpitError(err)}`, "error");
            }
        } finally {
            state.storageLoading = false;
        }
    }

    function syncStoragePathsForm() {
        const p = (state.storageData && state.storageData.paths) || null;
        const st = state.status;
        if (!p && !st) {
            return;
        }
        dom["storage-cfg-vg"].value = (p && p.vg) || (st && st.master && st.master.vg) || "vg_raid0";
        dom["storage-cfg-thinpool"].value =
            (p && p.thinpool_lv) || (st && st.thinpool && st.thinpool.lv) || "thinpool_game";
        dom["storage-cfg-master-lv"].value =
            (p && p.master_lv) || (st && st.master && st.master.lv) || "lv_game_master";
        dom["storage-cfg-mount-dir"].value =
            (p && p.mount_dir) || (st && st.master && st.master.mount_dir) || "/mnt/game_master";
        dom["storage-cfg-staging"].value =
            (p && p.steam_download_staging) ||
            (st && st.system && st.system.steam_download_staging) ||
            "";
        dom["storage-cfg-maint-root"].value =
            (p && p.maintenance_mount_root) ||
            (st && st.system && st.system.maintenance_mount_root) ||
            "/mnt";
        dom["storage-cfg-steam-subdir"].value =
            (p && p.steam_subdir) || (st && st.system && st.system.steam_subdir) || "SteamLibrary";
        dom["storage-cfg-hoyo-subdir"].value =
            (p && p.hoyo_subdir) || (st && st.system && st.system.hoyo_subdir) || "hoyo";
        dom["storage-cfg-vm-name"].value =
            (p && p.vm_name) || (st && st.master && st.master.vm_name) || "tiny10";
        state.storagePathsDirty = false;
        dom["storage-paths-dirty-badge"].hidden = true;
        setValidationMessage(dom["storage-paths-msg"], "");
    }

    function renderMountMetaLine(container, mountInfo, emptyHint) {
        if (!container) {
            return;
        }
        if (!mountInfo || !mountInfo.configured) {
            container.textContent = emptyHint || "Not configured";
            return;
        }
        const nodes = [];
        if (mountInfo.fstype) {
            const fsVariant = mountInfo.is_fast_case_sensitive
                ? "ok"
                : mountInfo.is_windows_fs
                  ? "warn"
                  : "neutral";
            nodes.push(createPill(mountInfo.fstype, fsVariant));
        }
        if (mountInfo.is_mountpoint) {
            nodes.push(createPill("mounted", "info"));
        } else if (mountInfo.containing_mountpoint) {
            nodes.push(createPill(`on ${mountInfo.containing_mountpoint}`, "neutral"));
        }
        if (mountInfo.in_fstab) {
            nodes.push(createPill("fstab", "ok"));
        }
        if (typeof mountInfo.free_bytes === "number") {
            const span = document.createElement("span");
            span.textContent = `${H.formatBytes(mountInfo.free_bytes)} free`;
            nodes.push(span);
        }
        container.replaceChildren(...nodes);
    }

    function renderTabStorage(st) {
        const canEdit = hasAdminAccess();
        const busy = state.busyAction || isJobRunning();
        const inv = state.storageData;

        dom["storage-paths-dirty-badge"].hidden = !state.storagePathsDirty;
        dom["btn-storage-paths-save"].disabled = !canEdit || busy;
        dom["btn-storage-paths-reset"].disabled = !state.storagePathsDirty || busy;
        dom["btn-storage-mount-open"].disabled = !canEdit || busy;
        dom["btn-storage-open-format"].disabled = !canEdit || busy;
        dom["btn-storage-open-vg"].disabled = !canEdit || busy;
        dom["btn-storage-open-lv"].disabled = !canEdit || busy;
        dom["btn-storage-open-cache"].disabled = !canEdit || busy;

        if (!inv) {
            if (!state.storageLoading && st && state.activeTab === "storage") {
                loadStorageStatus({ quiet: true });
            }
            return;
        }

        // Populate datalists for VG / Thin Pool / LV inputs
        const vgs = Array.isArray(inv.vgs) ? inv.vgs : [];
        const lvs = Array.isArray(inv.lvs) ? inv.lvs : [];
        dom["storage-vgs-datalist"].replaceChildren(
            ...vgs.map((v) => {
                const o = document.createElement("option");
                o.value = v.vg_name;
                return o;
            })
        );
        dom["storage-thinpools-datalist"].replaceChildren(
            ...lvs
                .filter((l) => l.role === "thin-pool")
                .map((l) => {
                    const o = document.createElement("option");
                    o.value = l.lv_name;
                    return o;
                })
        );
        dom["storage-lvs-datalist"].replaceChildren(
            ...lvs
                .filter((l) => l.role !== "thin-pool")
                .map((l) => {
                    const o = document.createElement("option");
                    o.value = l.lv_name;
                    return o;
                })
        );

        const pathsInfo = inv.paths || {};
        const pWarn = Array.isArray(pathsInfo.warnings) ? pathsInfo.warnings : [];
        dom["storage-path-warnings"].hidden = pWarn.length === 0;
        dom["storage-path-warnings"].textContent = pWarn.join(" | ");

        const mounts = pathsInfo.mounts || {};
        renderMountMetaLine(dom["storage-cfg-mount-meta"], mounts.master, "Unmounted");
        renderMountMetaLine(
            dom["storage-cfg-staging-meta"],
            mounts.staging,
            "Disabled (Steam downloads directly inside NTFS SteamLibrary)"
        );

        renderStorageDisksTable(inv, canEdit, busy);
        renderStorageVgsAndLvs(inv, canEdit, busy);
        renderStorageCacheTable(inv, canEdit, busy);
    }

    function renderStorageDisksTable(inv, canEdit, busy) {
        const tbody = dom["storage-disks-tbody"];
        const disks = Array.isArray(inv.disks) ? inv.disks : [];
        if (!disks.length) {
            const tr = document.createElement("tr");
            const td = document.createElement("td");
            td.colSpan = 7;
            td.className = "empty-cell";
            td.textContent = "No physical block devices detected.";
            tr.appendChild(td);
            tbody.replaceChildren(tr);
            return;
        }

        const rows = [];
        for (const disk of disks) {
            const tr = document.createElement("tr");

            const tdDev = document.createElement("td");
            const codeDev = document.createElement("code");
            codeDev.textContent = disk.name;
            tdDev.appendChild(codeDev);
            tr.appendChild(tdDev);

            const tdMedia = document.createElement("td");
            const mediaLabel = String(disk.media || "hdd").toUpperCase();
            tdMedia.appendChild(
                createPill(mediaLabel, disk.media === "nvme" || disk.media === "ssd" ? "info" : "neutral")
            );
            tr.appendChild(tdMedia);

            const tdModel = document.createElement("td");
            tdModel.textContent =
                [disk.model, disk.serial ? `(${disk.serial})` : ""].filter(Boolean).join(" ") || "-";
            tr.appendChild(tdModel);

            const tdSize = document.createElement("td");
            tdSize.textContent = H.formatBytes(disk.size_bytes);
            tr.appendChild(tdSize);

            const tdFs = document.createElement("td");
            const fsParts = [];
            if (disk.fstype) {
                fsParts.push(disk.fstype);
            }
            if (disk.vg_name) {
                fsParts.push(`PV: ${disk.vg_name}`);
            } else if (Array.isArray(disk.vgs) && disk.vgs.length) {
                fsParts.push(`VG: ${disk.vgs.join(", ")}`);
            } else if (Array.isArray(disk.partitions) && disk.partitions.length) {
                fsParts.push(`${disk.partitions.length} partition(s)`);
            }
            tdFs.textContent = fsParts.join(" · ") || "unformatted";
            tr.appendChild(tdFs);

            const tdStatus = document.createElement("td");
            if (disk.protected) {
                tdStatus.appendChild(createPill("OS Protected", "warn"));
            } else if (disk.in_use) {
                tdStatus.appendChild(createPill("In Use", "info"));
            } else {
                tdStatus.appendChild(createPill("Available", "ok"));
            }
            if (Array.isArray(disk.reasons) && disk.reasons.length) {
                const sub = document.createElement("div");
                sub.className = "helper-text";
                sub.textContent = disk.reasons.join("; ");
                tdStatus.appendChild(sub);
            }
            tr.appendChild(tdStatus);

            const tdAct = document.createElement("td");
            tdAct.className = "col-actions";
            const fmtBtn = document.createElement("button");
            fmtBtn.type = "button";
            fmtBtn.className = "btn btn-sm btn-secondary";
            fmtBtn.textContent = "Partition / Format...";
            fmtBtn.disabled = !canEdit || busy || !disk.can_partition;
            fmtBtn.title = disk.can_partition
                ? `Create GPT partition table and format ${disk.name}`
                : (disk.reasons || []).join("; ") || "Disk is in use or protected";
            fmtBtn.addEventListener("click", () => {
                openStorageFormatModal(disk.name, "gpt-ntfs");
            });
            tdAct.appendChild(fmtBtn);
            tr.appendChild(tdAct);
            rows.push(tr);

            for (const part of disk.partitions || []) {
                const ptr = document.createElement("tr");
                ptr.className = "disk-part-row";

                const pDev = document.createElement("td");
                const indent = document.createElement("span");
                indent.className = "disk-part-indent";
                const arrow = document.createElement("span");
                arrow.className = "muted";
                arrow.textContent = "↳";
                const pCode = document.createElement("code");
                pCode.textContent = part.name;
                indent.append(arrow, pCode);
                pDev.appendChild(indent);
                ptr.appendChild(pDev);

                const pMedia = document.createElement("td");
                pMedia.textContent = "part";
                pMedia.className = "muted";
                ptr.appendChild(pMedia);

                const pLabel = document.createElement("td");
                pLabel.textContent = part.label || part.partlabel || "-";
                ptr.appendChild(pLabel);

                const pSize = document.createElement("td");
                pSize.textContent = H.formatBytes(part.size_bytes);
                ptr.appendChild(pSize);

                const pFs = document.createElement("td");
                const pFsItems = [];
                if (part.fstype) {
                    pFsItems.push(part.fstype);
                }
                if (part.vg_name) {
                    pFsItems.push(`VG: ${part.vg_name}`);
                } else if (part.is_pv) {
                    pFsItems.push("LVM PV (free)");
                }
                pFs.textContent = pFsItems.join(" · ") || "unformatted";
                ptr.appendChild(pFs);

                const pStat = document.createElement("td");
                if (part.protected) {
                    pStat.appendChild(createPill("Protected", "warn"));
                } else if (part.in_use) {
                    pStat.appendChild(
                        createPill(
                            (part.mounts && part.mounts[0]) ? `Mounted: ${part.mounts[0]}` : "In Use",
                            "info"
                        )
                    );
                } else {
                    pStat.appendChild(createPill("Unused", "ok"));
                }
                ptr.appendChild(pStat);

                const pAct = document.createElement("td");
                pAct.className = "col-actions";
                const pWrap = document.createElement("div");
                pWrap.className = "col-actions-wrap";
                if (part.fstype === "ext4" && (!part.mounts || !part.mounts.length)) {
                    const mntBtn = document.createElement("button");
                    mntBtn.type = "button";
                    mntBtn.className = "btn btn-sm btn-secondary";
                    mntBtn.textContent = "Mount";
                    mntBtn.disabled = !canEdit || busy;
                    mntBtn.addEventListener("click", () => {
                        openStorageMountModal(part.name);
                    });
                    pWrap.appendChild(mntBtn);
                }
                const pFmt = document.createElement("button");
                pFmt.type = "button";
                pFmt.className = "btn btn-sm btn-ghost";
                pFmt.textContent = "Format";
                pFmt.disabled = !canEdit || busy || !part.can_format;
                pFmt.title = part.can_format
                    ? `Format partition ${part.name}`
                    : (part.reasons || []).join("; ") || "Partition is in use";
                pFmt.addEventListener("click", () => {
                    openStorageFormatModal(part.name, "raw-ntfs");
                });
                pWrap.appendChild(pFmt);
                pAct.appendChild(pWrap);
                ptr.appendChild(pAct);
                rows.push(ptr);
            }
        }

        tbody.replaceChildren(...rows);
    }

    function renderStorageVgsAndLvs(inv, canEdit, busy) {
        const vgsTbody = dom["storage-vgs-tbody"];
        const lvsTbody = dom["storage-lvs-tbody"];
        const vgs = Array.isArray(inv.vgs) ? inv.vgs : [];
        const lvs = Array.isArray(inv.lvs) ? inv.lvs : [];
        const cfgPaths = inv.paths || {};
        const protectedSet = new Set([
            cfgPaths.master_lv,
            cfgPaths.thinpool_lv,
            ...(Array.isArray(cfgPaths.clones) ? cfgPaths.clones : []),
        ]);

        if (!vgs.length) {
            const tr = document.createElement("tr");
            const td = document.createElement("td");
            td.colSpan = 5;
            td.className = "empty-cell";
            td.textContent = "No LVM Volume Groups found. Click 'Create / Extend VG...' to create one.";
            tr.appendChild(td);
            vgsTbody.replaceChildren(tr);
        } else {
            const vgRows = vgs.map((vg) => {
                const tr = document.createElement("tr");
                const tdName = document.createElement("td");
                const code = document.createElement("code");
                code.textContent = vg.vg_name;
                tdName.appendChild(code);

                const tdSize = document.createElement("td");
                tdSize.textContent = H.formatBytes(vg.vg_size_bytes);

                const tdFree = document.createElement("td");
                tdFree.textContent = H.formatBytes(vg.vg_free_bytes);

                const tdPvs = document.createElement("td");
                const pvMeta = [`${vg.pv_count} PV(s)`];
                if (vg.hdd_pv_count) {
                    pvMeta.push(`${vg.hdd_pv_count} HDD`);
                }
                if (vg.fast_pv_count) {
                    pvMeta.push(`${vg.fast_pv_count} SSD/NVMe`);
                }
                tdPvs.textContent = pvMeta.join(" · ");

                const tdLvs = document.createElement("td");
                tdLvs.textContent = `${vg.lv_count} LV(s) (${vg.snap_count} snap)`;

                tr.append(tdName, tdSize, tdFree, tdPvs, tdLvs);
                return tr;
            });
            vgsTbody.replaceChildren(...vgRows);
        }

        if (!lvs.length) {
            const tr = document.createElement("tr");
            const td = document.createElement("td");
            td.colSpan = 7;
            td.className = "empty-cell";
            td.textContent = "No LVM Logical Volumes found.";
            tr.appendChild(td);
            lvsTbody.replaceChildren(tr);
            return;
        }

        const lvRows = lvs.map((lv) => {
            const tr = document.createElement("tr");

            const tdName = document.createElement("td");
            const code = document.createElement("code");
            code.textContent = `${lv.vg_name}/${lv.lv_name}`;
            tdName.appendChild(code);
            if (lv.pool_lv) {
                const sub = document.createElement("div");
                sub.className = "helper-text";
                sub.textContent = `pool: ${lv.pool_lv}` + (lv.origin ? ` · origin: ${lv.origin}` : "");
                tdName.appendChild(sub);
            }

            const tdRole = document.createElement("td");
            tdRole.appendChild(
                createPill(
                    lv.role,
                    lv.role === "thin-pool" ? "info" : lv.role === "thin" ? "neutral" : "ok"
                )
            );

            const tdSize = document.createElement("td");
            let sizeTxt = H.formatBytes(lv.lv_size_bytes);
            if (typeof lv.data_percent === "number") {
                sizeTxt += ` · Data ${lv.data_percent.toFixed(1)}%`;
            }
            if (typeof lv.metadata_percent === "number") {
                sizeTxt += ` · Meta ${lv.metadata_percent.toFixed(1)}%`;
            }
            tdSize.textContent = sizeTxt;

            const tdRaid = document.createElement("td");
            const raidVariant = !lv.raid_type
                ? "neutral"
                : lv.raid_health && lv.raid_health !== "ok"
                  ? "warn"
                  : "ok";
            tdRaid.appendChild(createPill(H.formatRaidBadgeLabel(lv), raidVariant));
            if (typeof lv.raid_sync_percent === "number") {
                const syncSub = document.createElement("div");
                syncSub.className = "helper-text";
                syncSub.textContent = `Sync ${lv.raid_sync_percent.toFixed(1)}%`;
                tdRaid.appendChild(syncSub);
            }

            const tdCache = document.createElement("td");
            if (lv.cached && lv.cache) {
                tdCache.appendChild(createPill(lv.cache.mode || "cached", "info"));
                const cSub = document.createElement("div");
                cSub.className = "helper-text";
                cSub.textContent = H.formatCacheSummary(lv.cache);
                tdCache.appendChild(cSub);
            } else {
                tdCache.textContent = "-";
                tdCache.className = "muted";
            }

            const tdState = document.createElement("td");
            tdState.appendChild(
                createPill(
                    lv.is_open ? "OPEN" : lv.is_active ? "ACTIVE" : "INACTIVE",
                    lv.is_open ? "warn" : lv.is_active ? "ok" : "neutral"
                )
            );

            const tdAct = document.createElement("td");
            tdAct.className = "col-actions";
            const wrap = document.createElement("div");
            wrap.className = "col-actions-wrap";

            if (lv.role !== "thin-pool") {
                const fmtBtn = document.createElement("button");
                fmtBtn.type = "button";
                fmtBtn.className = "btn btn-sm btn-ghost";
                fmtBtn.textContent = "Format";
                fmtBtn.disabled = !canEdit || busy || lv.is_open;
                fmtBtn.title = lv.is_open
                    ? "Close/unmount volume before formatting"
                    : `Partition / format ${lv.dev_path}`;
                fmtBtn.addEventListener("click", () => {
                    openStorageFormatModal(
                        lv.dev_path,
                        lv.role === "thin" ? "gpt-ntfs" : "raw-ext4"
                    );
                });
                wrap.appendChild(fmtBtn);

                if (lv.role === "thick") {
                    const mntBtn = document.createElement("button");
                    mntBtn.type = "button";
                    mntBtn.className = "btn btn-sm btn-secondary";
                    mntBtn.textContent = "Mount";
                    mntBtn.disabled = !canEdit || busy;
                    mntBtn.addEventListener("click", () => {
                        openStorageMountModal(lv.dev_path);
                    });
                    wrap.appendChild(mntBtn);
                }
            }

            if (lv.role === "thin-pool" || lv.role === "thick") {
                if (lv.cached) {
                    const uncacheBtn = document.createElement("button");
                    uncacheBtn.type = "button";
                    uncacheBtn.className = "btn btn-sm btn-secondary";
                    uncacheBtn.textContent = "Detach Cache";
                    uncacheBtn.disabled = !canEdit || busy;
                    uncacheBtn.addEventListener("click", () => {
                        confirmDetachCache(lv.vg_name, lv.lv_name);
                    });
                    wrap.appendChild(uncacheBtn);
                } else {
                    const cacheBtn = document.createElement("button");
                    cacheBtn.type = "button";
                    cacheBtn.className = "btn btn-sm btn-secondary";
                    cacheBtn.textContent = "Add Cache";
                    cacheBtn.disabled = !canEdit || busy;
                    cacheBtn.addEventListener("click", () => {
                        openStorageCacheModal(lv.vg_name, lv.lv_name);
                    });
                    wrap.appendChild(cacheBtn);
                }
            }

            const isProtectedConfigured =
                lv.vg_name === cfgPaths.vg && protectedSet.has(lv.lv_name);
            const delBtn = document.createElement("button");
            delBtn.type = "button";
            delBtn.className = "btn btn-sm btn-danger";
            delBtn.textContent = "Delete";
            delBtn.disabled = !canEdit || busy || lv.is_open || isProtectedConfigured;
            delBtn.title = isProtectedConfigured
                ? "Active configured NAS volume (remove clone or change configured LV path first)"
                : lv.is_open
                  ? "Volume is currently open"
                  : `Delete ${lv.vg_name}/${lv.lv_name}`;
            delBtn.addEventListener("click", () => {
                confirmDeleteLv(lv.vg_name, lv.lv_name);
            });
            wrap.appendChild(delBtn);

            tdAct.appendChild(wrap);
            tr.append(tdName, tdRole, tdSize, tdRaid, tdCache, tdState, tdAct);
            return tr;
        });
        lvsTbody.replaceChildren(...lvRows);
    }

    function renderStorageCacheTable(inv, canEdit, busy) {
        const tbody = dom["storage-cache-tbody"];
        const cachedLvs = (Array.isArray(inv.lvs) ? inv.lvs : []).filter(
            (lv) => lv.cached && lv.cache
        );
        if (!cachedLvs.length) {
            const tr = document.createElement("tr");
            const td = document.createElement("td");
            td.colSpan = 7;
            td.className = "empty-cell";
            td.textContent =
                "No LVM cache attached yet. Click '+ Attach SSD Cache...' to accelerate your thin pool or LV.";
            tr.appendChild(td);
            tbody.replaceChildren(tr);
            return;
        }

        const rows = cachedLvs.map((lv) => {
            const c = lv.cache;
            const tr = document.createElement("tr");

            const tdVol = document.createElement("td");
            const code = document.createElement("code");
            code.textContent = `${lv.vg_name}/${lv.lv_name}`;
            tdVol.appendChild(code);

            const tdEngine = document.createElement("td");
            tdEngine.appendChild(
                createPill(
                    `${c.type === "writecache" ? "dm-writecache" : "dm-cache"} · ${c.mode}`,
                    c.mode === "writeback" ? "warn" : "ok"
                )
            );

            const tdCacheLv = document.createElement("td");
            tdCacheLv.textContent = c.cache_lv || "-";

            const tdUsage = document.createElement("td");
            tdUsage.textContent =
                c.used_percent !== null && c.used_percent !== undefined
                    ? `${Number(c.used_percent).toFixed(1)}% (${c.used_blocks || 0}/${c.total_blocks || 0} blocks)`
                    : "-";

            const tdHits = document.createElement("td");
            const hitParts = [];
            if (c.read_hit_percent !== null && c.read_hit_percent !== undefined) {
                hitParts.push(`R ${Number(c.read_hit_percent).toFixed(1)}%`);
            }
            if (c.write_hit_percent !== null && c.write_hit_percent !== undefined) {
                hitParts.push(`W ${Number(c.write_hit_percent).toFixed(1)}%`);
            }
            tdHits.textContent = hitParts.join(" · ") || "-";

            const tdDirty = document.createElement("td");
            tdDirty.textContent =
                c.dirty_blocks !== null && c.dirty_blocks !== undefined
                    ? String(c.dirty_blocks)
                    : "-";

            const tdAct = document.createElement("td");
            tdAct.className = "col-actions";
            const btn = document.createElement("button");
            btn.type = "button";
            btn.className = "btn btn-sm btn-secondary";
            btn.textContent = "Flush & Detach";
            btn.disabled = !canEdit || busy;
            btn.addEventListener("click", () => {
                confirmDetachCache(lv.vg_name, lv.lv_name);
            });
            tdAct.appendChild(btn);

            tr.append(tdVol, tdEngine, tdCacheLv, tdUsage, tdHits, tdDirty, tdAct);
            return tr;
        });
        tbody.replaceChildren(...rows);
    }

    async function handleSaveStoragePaths() {
        const args = [
            "save-storage-paths",
            "--vg",
            String(dom["storage-cfg-vg"].value || "").trim(),
            "--thinpool-lv",
            String(dom["storage-cfg-thinpool"].value || "").trim(),
            "--master-lv",
            String(dom["storage-cfg-master-lv"].value || "").trim(),
            "--mount-dir",
            String(dom["storage-cfg-mount-dir"].value || "").trim(),
            "--steam-download-staging",
            String(dom["storage-cfg-staging"].value || "").trim(),
            "--maintenance-mount-root",
            String(dom["storage-cfg-maint-root"].value || "").trim(),
            "--steam-subdir",
            String(dom["storage-cfg-steam-subdir"].value || "").trim(),
            "--hoyo-subdir",
            String(dom["storage-cfg-hoyo-subdir"].value || "").trim(),
            "--vm-name",
            String(dom["storage-cfg-vm-name"].value || "").trim(),
        ];
        state.busyAction = true;
        dom["btn-storage-paths-save"].disabled = true;
        try {
            const res = await runApi(args, { requireAdmin: true });
            state.storagePathsDirty = false;
            setValidationMessage(dom["storage-paths-msg"], res.message || "Saved paths to .env.", "ok");
            showToast(res.message || "Saved paths to .env.", "ok");
            await refreshStatus({ quiet: true });
            await loadStorageStatus({ quiet: true });
        } catch (err) {
            setValidationMessage(dom["storage-paths-msg"], H.formatCockpitError(err), "error");
        } finally {
            state.busyAction = false;
            if (state.status) {
                renderAll();
            }
        }
    }

    // --- Storage Modals (Format, VG, LV/RAID, Cache, Mount) ---

    function openStorageFormatModal(preselectDevice, preselectScheme) {
        const inv = state.storageData;
        if (!inv) {
            showToast("Loading storage inventory first...", "info");
            loadStorageStatus({ quiet: false });
            return;
        }
        const options = [];
        for (const d of inv.disks || []) {
            if (d.can_partition) {
                options.push({
                    value: d.name,
                    label: `${d.name} — ${String(d.media || "disk").toUpperCase()} ${H.formatBytes(d.size_bytes)} (${d.model || "disk"})`,
                });
            }
            for (const p of d.partitions || []) {
                if (p.can_format) {
                    options.push({
                        value: p.name,
                        label: `${p.name} — Partition ${H.formatBytes(p.size_bytes)} (${p.fstype || "unformatted"})`,
                    });
                }
            }
        }
        for (const lv of inv.lvs || []) {
            if (lv.role !== "thin-pool" && !lv.is_open) {
                options.push({
                    value: lv.dev_path,
                    label: `${lv.dev_path} — LVM ${lv.role} ${H.formatBytes(lv.lv_size_bytes)}`,
                });
            }
        }
        if (!options.length) {
            showToast("No unused physical disks, partitions, or closed LVs are eligible for formatting.", "warn");
            return;
        }
        dom["storage-fmt-device"].replaceChildren(
            ...options.map((o) => {
                const el = document.createElement("option");
                el.value = o.value;
                el.textContent = o.label;
                return el;
            })
        );
        if (preselectDevice && options.some((o) => o.value === preselectDevice)) {
            dom["storage-fmt-device"].value = preselectDevice;
        }
        if (preselectScheme) {
            dom["storage-fmt-scheme"].value = preselectScheme;
        }
        dom["storage-fmt-label"].value = "";
        dom["storage-fmt-init-dirs"].checked =
            dom["storage-fmt-device"].value.endsWith(`/${(inv.paths && inv.paths.master_lv) || "lv_game_master"}`);
        dom["storage-fmt-preview"].hidden = true;
        dom["storage-fmt-preview"].textContent = "";
        dom["storage-fmt-confirm"].value = "";
        setValidationMessage(dom["storage-fmt-msg"], "");
        syncStorageFormatModalState();
        dom["storage-format-modal"].hidden = false;
    }

    function closeStorageFormatModal() {
        dom["storage-format-modal"].hidden = true;
    }

    function syncStorageFormatModalState() {
        const dev = dom["storage-fmt-device"].value || "";
        const scheme = dom["storage-fmt-scheme"].value || "gpt-ntfs";
        const isNtfs = scheme === "gpt-ntfs" || scheme === "raw-ntfs";
        dom["storage-fmt-init-dirs-row"].hidden = !isNtfs;
        dom["storage-fmt-expected"].textContent = dev || "-";
        dom["btn-storage-fmt-ok"].disabled =
            !dev || String(dom["storage-fmt-confirm"].value || "").trim() !== dev;
    }

    async function runStorageFormat(dryRun) {
        const dev = dom["storage-fmt-device"].value;
        const scheme = dom["storage-fmt-scheme"].value;
        const label = String(dom["storage-fmt-label"].value || "").trim();
        const args = [
            "storage-partition-format",
            "--device",
            dev,
            "--scheme",
            scheme,
        ];
        if (label) {
            args.push("--label", label);
        }
        if ((scheme === "gpt-ntfs" || scheme === "raw-ntfs") && dom["storage-fmt-init-dirs"].checked) {
            args.push("--init-game-dirs");
        }
        if (dryRun) {
            args.push("--dry-run");
        }

        state.busyAction = true;
        try {
            const res = await runApi(args, { requireAdmin: !dryRun });
            if (dryRun) {
                dom["storage-fmt-preview"].textContent = (res.commands || []).join("\n");
                dom["storage-fmt-preview"].hidden = false;
                setValidationMessage(dom["storage-fmt-msg"], "Dry-run preview ready.", "ok");
            } else {
                closeStorageFormatModal();
                showToast(res.detail || `Formatted ${dev}.`, "ok");
                await loadStorageStatus({ quiet: true });
                await refreshStatus({ quiet: true });
            }
        } catch (err) {
            setValidationMessage(dom["storage-fmt-msg"], H.formatCockpitError(err), "error");
        } finally {
            state.busyAction = false;
            syncStorageFormatModalState();
        }
    }

    function openStorageVgModal() {
        const inv = state.storageData;
        if (!inv) {
            loadStorageStatus({ quiet: false });
            return;
        }
        const candidates = [];
        for (const pv of inv.pvs || []) {
            if (!pv.vg_name) {
                candidates.push({
                    dev: pv.pv_name,
                    text: `${pv.pv_name} — Unassigned LVM PV (${String(pv.media || "").toUpperCase()} ${H.formatBytes(pv.pv_size_bytes)})`,
                });
            }
        }
        for (const d of inv.disks || []) {
            if (d.can_pvcreate) {
                candidates.push({
                    dev: d.name,
                    text: `${d.name} — Whole ${String(d.media || "disk").toUpperCase()} ${H.formatBytes(d.size_bytes)} (${d.model || "disk"})`,
                });
            }
            for (const p of d.partitions || []) {
                if (p.can_pvcreate && !p.vg_name && !candidates.some((c) => c.dev === p.name)) {
                    candidates.push({
                        dev: p.name,
                        text: `${p.name} — Partition ${H.formatBytes(p.size_bytes)} (${String(d.media || "disk").toUpperCase()})`,
                    });
                }
            }
        }

        const listEl = dom["storage-vg-devices-list"];
        if (!candidates.length) {
            const p = document.createElement("p");
            p.className = "muted";
            p.textContent = "No unused disks, partitions, or unassigned PVs available.";
            listEl.replaceChildren(p);
        } else {
            listEl.replaceChildren(
                ...candidates.map((item) => {
                    const lbl = document.createElement("label");
                    lbl.className = "check-label";
                    const cb = document.createElement("input");
                    cb.type = "checkbox";
                    cb.value = item.dev;
                    const sp = document.createElement("span");
                    sp.textContent = item.text;
                    lbl.append(cb, sp);
                    return lbl;
                })
            );
        }
        const hasVgs = Array.isArray(inv.vgs) && inv.vgs.length > 0;
        dom["storage-vg-action"].value = hasVgs ? "extend" : "create";
        dom["storage-vg-name"].value = (inv.paths && inv.paths.vg) || "vg_raid0";
        dom["storage-vg-preview"].hidden = true;
        setValidationMessage(dom["storage-vg-msg"], "");
        dom["storage-vg-modal"].hidden = false;
    }

    function closeStorageVgModal() {
        dom["storage-vg-modal"].hidden = true;
    }

    async function runStorageVg(dryRun) {
        const action = dom["storage-vg-action"].value;
        const vgName = String(dom["storage-vg-name"].value || "").trim();
        const selected = Array.from(
            dom["storage-vg-devices-list"].querySelectorAll("input[type='checkbox']:checked")
        ).map((el) => el.value);
        if (!vgName || !selected.length) {
            setValidationMessage(
                dom["storage-vg-msg"],
                "Enter a Volume Group name and select at least one device.",
                "error"
            );
            return;
        }
        const args = [
            "storage-vg",
            "--action",
            action,
            "--vg",
            vgName,
            "--devices",
            selected.join(","),
        ];
        if (dryRun) {
            args.push("--dry-run");
        }
        state.busyAction = true;
        try {
            const res = await runApi(args, { requireAdmin: !dryRun });
            if (dryRun) {
                dom["storage-vg-preview"].textContent = (res.commands || []).join("\n");
                dom["storage-vg-preview"].hidden = false;
                setValidationMessage(dom["storage-vg-msg"], "Dry-run preview ready.", "ok");
            } else {
                closeStorageVgModal();
                showToast(res.detail || `Updated VG ${vgName}.`, "ok");
                await loadStorageStatus({ quiet: true });
                await refreshStatus({ quiet: true });
            }
        } catch (err) {
            setValidationMessage(dom["storage-vg-msg"], H.formatCockpitError(err), "error");
        } finally {
            state.busyAction = false;
        }
    }

    function openStorageLvModal() {
        const inv = state.storageData;
        if (!inv || !Array.isArray(inv.vgs) || !inv.vgs.length) {
            showToast("Create an LVM Volume Group first.", "warn");
            return;
        }
        dom["storage-lv-vg"].replaceChildren(
            ...inv.vgs.map((v) => {
                const o = document.createElement("option");
                o.value = v.vg_name;
                o.textContent = `${v.vg_name} (${H.formatBytes(v.vg_free_bytes)} free, ${v.pv_count} PVs)`;
                return o;
            })
        );
        const defVg = inv.paths && inv.paths.vg;
        if (defVg && inv.vgs.some((v) => v.vg_name === defVg)) {
            dom["storage-lv-vg"].value = defVg;
        }
        dom["storage-lv-kind"].value = "thinpool";
        dom["storage-lv-name"].value = "";
        dom["storage-lv-size"].value = "";
        dom["storage-lv-meta-size"].value = "1G";
        dom["storage-lv-raid-type"].value = "linear";
        dom["storage-lv-stripe-kb"].value = "";
        dom["storage-lv-fs"].value = "none";
        dom["storage-lv-fs-label"].value = "";
        dom["storage-lv-init-dirs"].checked = true;
        dom["storage-lv-preview"].hidden = true;
        setValidationMessage(dom["storage-lv-msg"], "");
        syncStorageLvModalFields();
        dom["storage-lv-modal"].hidden = false;
    }

    function closeStorageLvModal() {
        dom["storage-lv-modal"].hidden = true;
    }

    function syncStorageLvModalFields() {
        const inv = state.storageData || {};
        const kind = dom["storage-lv-kind"].value;
        const selectedVg = dom["storage-lv-vg"].value;

        dom["storage-lv-thin-parent-row"].hidden = kind !== "thin";
        dom["storage-lv-meta-row"].hidden = kind !== "thinpool";
        dom["storage-lv-raid-section"].hidden = kind === "thin";
        dom["storage-lv-fs-section"].hidden = kind === "thinpool";

        const fs = dom["storage-lv-fs"].value;
        dom["storage-lv-init-dirs-row"].hidden =
            kind === "thinpool" || (fs !== "gpt-ntfs" && fs !== "ntfs");

        // Populate parent thin pools for selected VG
        const pools = (inv.lvs || []).filter(
            (l) => l.vg_name === selectedVg && l.role === "thin-pool"
        );
        dom["storage-lv-thinpool"].replaceChildren(
            ...pools.map((p) => {
                const o = document.createElement("option");
                o.value = p.lv_name;
                o.textContent = `${p.lv_name} (${H.formatBytes(p.lv_size_bytes)})`;
                return o;
            })
        );

        // Populate PVs in selected VG
        const vgPvs = (inv.pvs || []).filter((pv) => pv.vg_name === selectedVg);
        dom["storage-lv-pvs-list"].replaceChildren(
            ...vgPvs.map((pv) => {
                const lbl = document.createElement("label");
                lbl.className = "check-label";
                const cb = document.createElement("input");
                cb.type = "checkbox";
                cb.value = pv.pv_name;
                const sp = document.createElement("span");
                sp.textContent = `${pv.pv_name} — ${String(pv.media || "disk").toUpperCase()} (${H.formatBytes(pv.pv_free_bytes)} free / ${H.formatBytes(pv.pv_size_bytes)})`;
                lbl.append(cb, sp);
                return lbl;
            })
        );
    }

    async function runStorageLvCreate(dryRun) {
        const kind = dom["storage-lv-kind"].value;
        const vg = dom["storage-lv-vg"].value;
        const lv = String(dom["storage-lv-name"].value || "").trim();
        const size = String(dom["storage-lv-size"].value || "").trim();
        if (!vg || !lv || !size) {
            setValidationMessage(
                dom["storage-lv-msg"],
                "Volume Group, LV name, and size are required.",
                "error"
            );
            return;
        }
        const args = [
            "storage-lv-create",
            "--vg",
            vg,
            "--lv",
            lv,
            "--kind",
            kind,
            "--size",
            size,
        ];
        if (kind === "thin") {
            const pool = dom["storage-lv-thinpool"].value;
            if (!pool) {
                setValidationMessage(
                    dom["storage-lv-msg"],
                    "Create a Thin Pool in this Volume Group first.",
                    "error"
                );
                return;
            }
            args.push("--thinpool", pool);
        } else {
            args.push("--raid-type", dom["storage-lv-raid-type"].value || "linear");
            const stripeKb = String(dom["storage-lv-stripe-kb"].value || "").trim();
            if (stripeKb) {
                args.push("--stripe-size-kb", stripeKb);
            }
            const pvs = Array.from(
                dom["storage-lv-pvs-list"].querySelectorAll("input[type='checkbox']:checked")
            ).map((el) => el.value);
            if (pvs.length) {
                args.push("--pvs", pvs.join(","));
            }
            if (kind === "thinpool") {
                args.push(
                    "--meta-size",
                    String(dom["storage-lv-meta-size"].value || "1G").trim() || "1G"
                );
            }
        }
        if (kind !== "thinpool") {
            const fs = dom["storage-lv-fs"].value || "none";
            args.push("--filesystem", fs);
            const fsLabel = String(dom["storage-lv-fs-label"].value || "").trim();
            if (fsLabel) {
                args.push("--fs-label", fsLabel);
            }
            if ((fs === "gpt-ntfs" || fs === "ntfs") && dom["storage-lv-init-dirs"].checked) {
                args.push("--init-game-dirs");
            }
        }
        if (dryRun) {
            args.push("--dry-run");
        }

        state.busyAction = true;
        try {
            const res = await runApi(args, { requireAdmin: !dryRun });
            if (dryRun) {
                dom["storage-lv-preview"].textContent = (res.commands || []).join("\n");
                dom["storage-lv-preview"].hidden = false;
                setValidationMessage(dom["storage-lv-msg"], "Dry-run preview ready.", "ok");
            } else {
                closeStorageLvModal();
                showToast(res.detail || `Created ${vg}/${lv}.`, "ok");
                await loadStorageStatus({ quiet: true });
                await refreshStatus({ quiet: true });
            }
        } catch (err) {
            setValidationMessage(dom["storage-lv-msg"], H.formatCockpitError(err), "error");
        } finally {
            state.busyAction = false;
        }
    }

    function confirmDeleteLv(vgName, lvName) {
        openConfirmModal(
            "Delete Logical Volume",
            `Permanently delete LVM Logical Volume ${vgName}/${lvName}? All data on this volume will be lost.`,
            "Delete Volume",
            async () => {
                state.busyAction = true;
                try {
                    const res = await runApi(
                        ["storage-lv-remove", "--vg", vgName, "--lv", lvName],
                        { requireAdmin: true }
                    );
                    showToast(res.detail || `Removed ${vgName}/${lvName}.`, "ok");
                    await loadStorageStatus({ quiet: true });
                    await refreshStatus({ quiet: true });
                } catch (err) {
                    showToast(`Delete LV failed: ${H.formatCockpitError(err)}`, "error");
                } finally {
                    state.busyAction = false;
                }
            },
            true
        );
    }

    function openStorageCacheModal(preselectVg, preselectLv) {
        const inv = state.storageData;
        if (!inv) {
            loadStorageStatus({ quiet: false });
            return;
        }
        const targets = (inv.lvs || []).filter(
            (l) => (l.role === "thin-pool" || l.role === "thick") && !l.cached
        );
        if (!targets.length) {
            showToast("No uncached Thin Pools or Thick/RAID LVs available.", "warn");
            return;
        }
        dom["storage-cache-target"].replaceChildren(
            ...targets.map((t) => {
                const o = document.createElement("option");
                o.value = `${t.vg_name}/${t.lv_name}`;
                o.textContent = `${t.vg_name}/${t.lv_name} (${t.role}, ${H.formatBytes(t.lv_size_bytes)})`;
                return o;
            })
        );
        if (preselectVg && preselectLv) {
            const key = `${preselectVg}/${preselectLv}`;
            if (targets.some((t) => `${t.vg_name}/${t.lv_name}` === key)) {
                dom["storage-cache-target"].value = key;
            }
        }
        populateStorageCacheFastDevices();
        dom["storage-cache-size"].value = "100%PVS";
        dom["storage-cache-lv"].value = "";
        dom["storage-cache-type"].value = "cache";
        dom["storage-cache-mode"].value = "writethrough";
        dom["storage-cache-auto-extend"].checked = true;
        dom["storage-cache-preview"].hidden = true;
        syncStorageCacheModalState();
        setValidationMessage(dom["storage-cache-msg"], "");
        dom["storage-cache-modal"].hidden = false;
    }

    function populateStorageCacheFastDevices() {
        const inv = state.storageData || {};
        const targetVal = dom["storage-cache-target"].value || "";
        const targetVg = targetVal.split("/")[0] || "";
        const devs = [];

        for (const pv of inv.pvs || []) {
            if ((!pv.vg_name || pv.vg_name === targetVg) && pv.pv_free_bytes > 0) {
                const tag = pv.is_fast ? `${String(pv.media).toUpperCase()} PV` : `PV (${pv.media || "disk"})`;
                devs.push({
                    value: pv.pv_name,
                    fast: Boolean(pv.is_fast),
                    label: `${pv.pv_name} — ${tag} in ${pv.vg_name || "free"} (${H.formatBytes(pv.pv_free_bytes)} free)`,
                });
            }
        }
        for (const d of inv.disks || []) {
            const isFast = d.media === "nvme" || d.media === "ssd";
            if (d.can_pvcreate) {
                devs.push({
                    value: d.name,
                    fast: isFast,
                    label: `${d.name} — Unused ${String(d.media).toUpperCase()} ${H.formatBytes(d.size_bytes)} (${d.model || "disk"})`,
                });
            }
            for (const p of d.partitions || []) {
                if (p.can_pvcreate && !p.vg_name && !devs.some((x) => x.value === p.name)) {
                    devs.push({
                        value: p.name,
                        fast: isFast,
                        label: `${p.name} — Unused ${String(d.media).toUpperCase()} Partition ${H.formatBytes(p.size_bytes)}`,
                    });
                }
            }
        }
        devs.sort((a, b) => Number(b.fast) - Number(a.fast));
        dom["storage-cache-fast-dev"].replaceChildren(
            ...devs.map((d) => {
                const o = document.createElement("option");
                o.value = d.value;
                o.textContent = d.label;
                return o;
            })
        );
    }

    function syncStorageCacheModalState() {
        const ctype = dom["storage-cache-type"].value;
        const cmode = dom["storage-cache-mode"].value;
        dom["storage-cache-mode-row"].hidden = ctype !== "cache";
        dom["storage-cache-wb-warn"].hidden = !(ctype === "writecache" || cmode === "writeback");
    }

    function closeStorageCacheModal() {
        dom["storage-cache-modal"].hidden = true;
    }

    async function runStorageCacheAttach(dryRun) {
        const targetRaw = dom["storage-cache-target"].value || "";
        const [vg, targetLv] = targetRaw.split("/");
        const fastDev = dom["storage-cache-fast-dev"].value || "";
        if (!vg || !targetLv || !fastDev) {
            setValidationMessage(
                dom["storage-cache-msg"],
                "Select both a target volume and a fast SSD/NVMe device.",
                "error"
            );
            return;
        }
        const args = [
            "storage-cache-attach",
            "--vg",
            vg,
            "--target-lv",
            targetLv,
            "--fast-device",
            fastDev,
            "--cache-size",
            String(dom["storage-cache-size"].value || "100%PVS").trim() || "100%PVS",
            "--cache-type",
            dom["storage-cache-type"].value || "cache",
            "--cache-mode",
            dom["storage-cache-mode"].value || "writethrough",
        ];
        const cacheLv = String(dom["storage-cache-lv"].value || "").trim();
        if (cacheLv) {
            args.push("--cache-lv", cacheLv);
        }
        if (!dom["storage-cache-auto-extend"].checked) {
            args.push("--no-auto-extend-vg");
        }
        if (dryRun) {
            args.push("--dry-run");
        }

        state.busyAction = true;
        try {
            const res = await runApi(args, { requireAdmin: !dryRun });
            if (dryRun) {
                dom["storage-cache-preview"].textContent = (res.commands || []).join("\n");
                dom["storage-cache-preview"].hidden = false;
                setValidationMessage(dom["storage-cache-msg"], "Dry-run preview ready.", "ok");
            } else {
                closeStorageCacheModal();
                showToast(res.detail || `Attached cache to ${vg}/${targetLv}.`, "ok");
                await loadStorageStatus({ quiet: true });
                await refreshStatus({ quiet: true });
            }
        } catch (err) {
            setValidationMessage(dom["storage-cache-msg"], H.formatCockpitError(err), "error");
        } finally {
            state.busyAction = false;
        }
    }

    function confirmDetachCache(vgName, lvName) {
        openConfirmModal(
            "Flush & Detach LVM Cache",
            `Flush all dirty cache blocks back to ${vgName}/${lvName} and remove its LVM cache volume?`,
            "Flush & Detach",
            async () => {
                state.busyAction = true;
                try {
                    const res = await runApi(
                        ["storage-cache-detach", "--vg", vgName, "--target-lv", lvName],
                        { requireAdmin: true }
                    );
                    showToast(res.detail || `Detached cache from ${vgName}/${lvName}.`, "ok");
                    await loadStorageStatus({ quiet: true });
                    await refreshStatus({ quiet: true });
                } catch (err) {
                    showToast(`Detach cache failed: ${H.formatCockpitError(err)}`, "error");
                } finally {
                    state.busyAction = false;
                }
            },
            false
        );
    }

    function openStorageMountModal(preselectDev) {
        const inv = state.storageData;
        if (!inv) {
            loadStorageStatus({ quiet: false });
            return;
        }
        const candidates = [];
        for (const lv of inv.lvs || []) {
            if (lv.role === "thick") {
                candidates.push({
                    value: lv.dev_path,
                    label: `${lv.dev_path} — LVM ${H.formatBytes(lv.lv_size_bytes)}`,
                });
            }
        }
        for (const d of inv.disks || []) {
            for (const p of d.partitions || []) {
                if (!p.protected && (!p.mounts || !p.mounts.length) && p.fstype) {
                    candidates.push({
                        value: p.name,
                        label: `${p.name} — ${p.fstype} (${H.formatBytes(p.size_bytes)})`,
                    });
                }
            }
        }
        if (!candidates.length) {
            showToast("Create and format an ext4 LV or partition first.", "warn");
            return;
        }
        dom["storage-mnt-device"].replaceChildren(
            ...candidates.map((c) => {
                const o = document.createElement("option");
                o.value = c.value;
                o.textContent = c.label;
                return o;
            })
        );
        if (preselectDev && candidates.some((c) => c.value === preselectDev)) {
            dom["storage-mnt-device"].value = preselectDev;
        }
        const curStaging = (inv.paths && inv.paths.steam_download_staging) || "/mnt/steam-staging";
        dom["storage-mnt-point"].value = curStaging;
        dom["storage-mnt-fstab"].checked = true;
        dom["storage-mnt-set-staging"].checked = true;
        setValidationMessage(dom["storage-mnt-msg"], "");
        dom["storage-mount-modal"].hidden = false;
    }

    function closeStorageMountModal() {
        dom["storage-mount-modal"].hidden = true;
    }

    async function submitStorageMount() {
        const dev = dom["storage-mnt-device"].value;
        const mp = String(dom["storage-mnt-point"].value || "").trim();
        if (!dev || !mp) {
            setValidationMessage(
                dom["storage-mnt-msg"],
                "Select a device and enter an absolute mount point.",
                "error"
            );
            return;
        }
        const args = ["storage-mount", "--device", dev, "--mount-point", mp];
        if (dom["storage-mnt-fstab"].checked) {
            args.push("--persist-fstab");
        }
        if (dom["storage-mnt-set-staging"].checked) {
            args.push("--set-steam-staging");
        }
        state.busyAction = true;
        try {
            const res = await runApi(args, { requireAdmin: true });
            closeStorageMountModal();
            showToast(res.detail || `Mounted ${dev} at ${mp}.`, "ok");
            state.storagePathsDirty = false;
            await refreshStatus({ quiet: true });
            await loadStorageStatus({ quiet: true });
        } catch (err) {
            setValidationMessage(dom["storage-mnt-msg"], H.formatCockpitError(err), "error");
        } finally {
            state.busyAction = false;
        }
    }

    // -----------------------------------------------------------------------
    // Event Wiring
    // -----------------------------------------------------------------------

    function bindEvents() {
        // Tabs
        for (const tabBtn of [
            dom["tab-clones"],
            dom["tab-clone-changes"],
            dom["tab-steam"],
            dom["tab-hoyo"],
            dom["tab-vm"],
            dom["tab-updates"],
            dom["tab-settings"],
            dom["tab-storage"],
        ]) {
            tabBtn.addEventListener("click", () => {
                switchTab(tabBtn.dataset.tab, true);
            });
        }

        // Master iSCSI export toggles
        for (const toggleEl of [
            dom["toggle-master-expose"],
            dom["steam-toggle-master-expose"],
            dom["hoyo-toggle-master-expose"],
            dom["vm-toggle-master-expose"],
        ]) {
            toggleEl.addEventListener("change", () => {
                handleMasterExposeToggle(toggleEl);
            });
        }

        dom["toggle-master-maintenance"].addEventListener("change", () => {
            handleMaintenanceMountToggle("master", dom["toggle-master-maintenance"]);
        });

        // Shared post-operation clone refresh toggle across Steam, HoYo, VM tabs
        for (const cb of [
            dom["steam-refresh-clones"],
            dom["hoyo-refresh-clones"],
            dom["vm-refresh-clones"],
        ]) {
            cb.addEventListener("change", () => {
                setRefreshClonesPref(cb.checked);
            });
        }

        // Steam Tab toolbar & actions
        dom["btn-steam-scan"].addEventListener("click", () => {
            scanGames({ quiet: false });
        });
        dom["btn-steam-update-all"].addEventListener("click", () => {
            triggerForceUpdate({
                phases: ["steam"],
                dryRun: false,
                noFstrim: false,
                cloneMode: state.refreshClonesAfterOp ? "refresh" : "skip",
            });
        });

        // HoYoPlay Tab toolbar actions
        dom["btn-hoyo-scan"].addEventListener("click", () => {
            scanGames({ quiet: false });
        });
        dom["btn-hoyo-update-all"].addEventListener("click", () => {
            triggerForceUpdate({
                phases: ["hoyo"],
                dryRun: false,
                noFstrim: false,
                cloneMode: state.refreshClonesAfterOp ? "refresh" : "skip",
            });
        });

        // Windows VM Tab actions & logs
        dom["btn-vm-start"].addEventListener("click", () => {
            confirmVmPower("start");
        });
        dom["btn-vm-stop"].addEventListener("click", () => {
            confirmVmPower("stop");
        });
        dom["btn-vm-force-stop"].addEventListener("click", () => {
            confirmVmPower("force-stop");
        });
        dom["btn-vm-update-all"].addEventListener("click", () => {
            triggerForceUpdate({
                phases: ["fco"],
                dryRun: false,
                noFstrim: false,
                cloneMode: state.refreshClonesAfterOp ? "refresh" : "skip",
            });
        });
        dom["btn-vm-dry-run"].addEventListener("click", () => {
            triggerForceUpdate({
                phases: ["fco"],
                dryRun: true,
                noFstrim: false,
                cloneMode: state.refreshClonesAfterOp ? "refresh" : "skip",
            });
        });
        dom["btn-vm-open-logs"].addEventListener("click", () => {
            switchTab("updates", true);
            dom["log-source-select"].value = isJobRunning() ? "active" : "file";
            loadSelectedLogSource();
        });
        dom["vm-log-source"].addEventListener("change", () => {
            loadVmLog({ quiet: false });
        });
        dom["vm-log-file-select"].addEventListener("change", () => {
            if (dom["vm-log-source"].value === "file") {
                loadVmLog({ quiet: false });
            }
        });
        dom["btn-vm-log-reload"].addEventListener("click", () => {
            loadVmLog({ quiet: false });
        });

        // Steam Modify / Branch Select modal
        dom["btn-steam-modify-cancel"].addEventListener("click", closeSteamModifyModal);
        dom["btn-steam-modify-ok"].addEventListener("click", submitSteamModifyModal);
        dom["btn-steam-modify-reload-branches"].addEventListener("click", () => {
            loadModifyModalBranches({ force: true, quiet: false });
        });
        dom["steam-modify-branch-select"].addEventListener("change", () => {
            const val = dom["steam-modify-branch-select"].value;
            if (val === H.CUSTOM_STEAM_BRANCH_VALUE) {
                renderModifyModalBranches();
                dom["steam-modify-branch"].focus();
                dom["steam-modify-branch"].select();
            } else {
                dom["steam-modify-branch"].value = val;
                renderModifyModalBranches();
            }
        });
        dom["steam-modify-branch"].addEventListener("input", () => {
            const typed = dom["steam-modify-branch"].value.trim();
            const branches = (state.steamModifyBranchData && state.steamModifyBranchData.branches) || [];
            const match = branches.find((b) => b.name.toLowerCase() === typed.toLowerCase());
            if (match) {
                dom["steam-modify-branch-select"].value = match.name;
            } else if (typed.toLowerCase() === "public") {
                dom["steam-modify-branch-select"].value = "public";
            } else {
                dom["steam-modify-branch-select"].value = H.CUSTOM_STEAM_BRANCH_VALUE;
            }
        });
        dom["steam-modify-modal"].addEventListener("click", (ev) => {
            if (ev.target === dom["steam-modify-modal"]) {
                closeSteamModifyModal();
            }
        });
        dom["btn-steam-load-branches"].addEventListener("click", () => {
            loadDirectInstallBranches({ force: true, quiet: false });
        });
        dom["steam-install-appid"].addEventListener("keydown", (ev) => {
            if (ev.key === "Enter") {
                ev.preventDefault();
                loadDirectInstallBranches({ force: false, quiet: false });
            }
        });
        dom["steam-install-appid"].addEventListener("input", () => {
            const primaryId = H.extractPrimarySteamAppId(dom["steam-install-appid"].value);
            if (state.steamInstallBranchDebounce) {
                window.clearTimeout(state.steamInstallBranchDebounce);
                state.steamInstallBranchDebounce = 0;
            }
            if (!primaryId) {
                state.steamInstallBranchAppid = "";
                state.steamInstallBranchData = null;
                state.steamInstallBranchError = "";
                renderDirectInstallBranches();
                return;
            }
            if (primaryId === state.steamInstallBranchAppid) {
                return;
            }
            // Load depot/branch metadata automatically so the language picker
            // appears without requiring a separate "Load Branches" click.
            state.steamInstallBranchDebounce = window.setTimeout(() => {
                state.steamInstallBranchDebounce = 0;
                loadDirectInstallBranches({ force: false, quiet: true });
            }, 500);
        });
        dom["steam-install-appid"].addEventListener("change", () => {
            const primaryId = H.extractPrimarySteamAppId(dom["steam-install-appid"].value);
            if (!primaryId) {
                state.steamInstallBranchAppid = "";
                state.steamInstallBranchData = null;
                state.steamInstallBranchError = "";
                renderDirectInstallBranches();
            } else if (primaryId !== state.steamInstallBranchAppid) {
                loadDirectInstallBranches({ force: false, quiet: true });
            }
        });
        dom["steam-install-branch-select"].addEventListener("change", () => {
            const val = dom["steam-install-branch-select"].value;
            if (val === H.CUSTOM_STEAM_BRANCH_VALUE) {
                renderDirectInstallBranches();
                dom["steam-install-branch"].focus();
                dom["steam-install-branch"].select();
            } else {
                dom["steam-install-branch"].value = val;
                renderDirectInstallBranches();
            }
        });
        dom["steam-install-branch"].addEventListener("input", () => {
            const typed = dom["steam-install-branch"].value.trim();
            const branches = (state.steamInstallBranchData && state.steamInstallBranchData.branches) || [];
            const match = branches.find((b) => b.name.toLowerCase() === typed.toLowerCase());
            if (match) {
                dom["steam-install-branch-select"].value = match.name;
            } else if (typed.toLowerCase() === "public") {
                dom["steam-install-branch-select"].value = "public";
            } else {
                dom["steam-install-branch-select"].value = H.CUSTOM_STEAM_BRANCH_VALUE;
            }
        });
        dom["btn-steam-browse"].addEventListener("click", () => {
            browseSteamGamesAction({ resetPage: true, quiet: false });
        });
        dom["steam-browse-query"].addEventListener("keydown", (ev) => {
            if (ev.key === "Enter") {
                ev.preventDefault();
                browseSteamGamesAction({ resetPage: true, quiet: false });
            }
        });
        dom["steam-browse-tag"].addEventListener("change", () => {
            browseSteamGamesAction({ resetPage: true, quiet: false });
        });
        dom["steam-browse-sort"].addEventListener("change", () => {
            browseSteamGamesAction({ resetPage: true, quiet: false });
        });
        dom["steam-browse-free-only"].addEventListener("change", () => {
            browseSteamGamesAction({ resetPage: true, quiet: false });
        });
        dom["btn-steam-browse-prev"].addEventListener("click", () => {
            const prevStart = Math.max(0, state.steamBrowseStart - state.steamBrowseCount);
            browseSteamGamesAction({ start: prevStart, quiet: false });
        });
        dom["btn-steam-browse-next"].addEventListener("click", () => {
            const nextStart = state.steamBrowseStart + state.steamBrowseCount;
            browseSteamGamesAction({ start: nextStart, quiet: false });
        });
        dom["btn-steam-install"].addEventListener("click", () => {
            const selVal = dom["steam-install-branch-select"].value;
            const rawBranch = selVal === H.CUSTOM_STEAM_BRANCH_VALUE
                ? dom["steam-install-branch"].value
                : selVal;
            const rawPwd = dom["steam-install-password-row"].hidden
                ? ""
                : dom["steam-install-beta-password"].value;
            const rawLang = dom["steam-install-language-row"].hidden
                ? ""
                : dom["steam-install-language"].value;
            const primaryId = H.extractPrimarySteamAppId(dom["steam-install-appid"].value);
            const branchMetaName = (
                state.steamInstallBranchData &&
                state.steamInstallBranchAppid === primaryId &&
                state.steamInstallBranchData.game_name
            ) ? state.steamInstallBranchData.game_name : null;
            confirmInstallSteam(
                dom["steam-install-appid"].value,
                rawBranch,
                dom["steam-install-validate"].checked,
                branchMetaName,
                rawPwd,
                rawLang
            );
        });
        dom["btn-steam-check-dlcs"].addEventListener("click", () => {
            const selVal = dom["steam-install-branch-select"].value;
            const rawBranch = selVal === H.CUSTOM_STEAM_BRANCH_VALUE
                ? dom["steam-install-branch"].value
                : selVal;
            openSteamDlcModal({
                appid: dom["steam-install-appid"].value,
                branch: rawBranch,
            });
        });
        dom["steam-dlc-show-paid"].addEventListener("change", () => {
            if (state.steamDlcData && !state.steamDlcLoading) {
                applyLoadedSteamDlcData(state.steamDlcData);
                renderSteamDlcModal();
            } else if (!state.steamDlcLoading) {
                loadSteamDlcsForModal();
            }
        });
        dom["btn-steam-dlc-select-all"].addEventListener("click", () => {
            const dlcs = (state.steamDlcData && Array.isArray(state.steamDlcData.dlcs))
                ? state.steamDlcData.dlcs
                : [];
            const next = [];
            for (const dlc of dlcs) {
                if (
                    dlc.is_free === true &&
                    !dlc.installed &&
                    dlc.windows_supported !== false &&
                    dlc.has_windows_depot !== false
                ) {
                    next.push(String(dlc.appid));
                }
            }
            state.steamDlcSelectedIds = next;
            renderSteamDlcModal();
        });
        dom["btn-steam-dlc-clear"].addEventListener("click", () => {
            state.steamDlcSelectedIds = [];
            renderSteamDlcModal();
        });
        dom["btn-steam-dlc-cancel"].addEventListener("click", closeSteamDlcModal);
        dom["btn-steam-dlc-install"].addEventListener("click", submitSteamDlcModal);
        dom["steam-dlc-modal"].addEventListener("click", (ev) => {
            if (ev.target === dom["steam-dlc-modal"]) {
                closeSteamDlcModal();
            }
        });
        dom["btn-hoyo-reload-catalog"].addEventListener("click", () => {
            loadHoyoCatalog({ quiet: false });
        });
        dom["hoyo-region-select"].addEventListener("change", () => {
            state.hoyoCatalogLoaded = false;
            if (state.gamesScannedOnce && hasAdminAccess() && !isJobRunning() && state.status && state.status.master && state.status.master.quiescent) {
                scanGames({ quiet: true });
            } else {
                loadHoyoCatalog({ quiet: true });
            }
        });
        dom["btn-hoyo-direct-install"].addEventListener("click", () => {
            let biz;
            try {
                biz = H.validateHoyoBiz(dom["hoyo-direct-biz"].value);
            } catch (err) {
                showToast(err.message, "error");
                return;
            }
            const match = (state.hoyoGames || []).find(
                (g) => g.biz.toLowerCase() === biz.toLowerCase() || (g.short_id && g.short_id.toLowerCase() === biz.toLowerCase())
            );
            openHoyoInstallModal({
                biz: match ? match.biz : biz,
                name: match ? match.name : biz,
                supportsVoicePacks: match ? Boolean(match.supports_voice_packs) : !biz.toLowerCase().startsWith("bh3"),
                installed: Boolean(match && match.installed),
                existingLangs: match ? (match.audio_langs || []) : [],
            });
        });

        dom["btn-hoyo-modal-cancel"].addEventListener("click", closeHoyoInstallModal);
        dom["btn-hoyo-modal-ok"].addEventListener("click", submitHoyoInstallModal);
        dom["hoyo-install-modal"].addEventListener("click", (ev) => {
            if (ev.target === dom["hoyo-install-modal"]) {
                closeHoyoInstallModal();
            }
        });

        // Header actions
        dom["btn-hdr-reload"].addEventListener("click", () => {
            refreshStatus({ quiet: false });
        });
        dom["btn-hdr-force-update"].addEventListener("click", () => {
            triggerForceUpdate({
                phases: ["hoyo", "steam", "fco"],
                dryRun: false,
                noFstrim: false,
                cloneMode: "follow",
            });
        });
        dom["btn-hdr-force-refresh"].addEventListener("click", () => {
            confirmForceRefresh(null, false);
        });
        dom["btn-clone-changes-reload"].addEventListener("click", async () => {
            state.cloneChangesReports = Object.create(null);
            state.cloneChangesFetching = Object.create(null);
            state.cloneWhitelistLoaded = false;
            await refreshStatus({ quiet: false });
            onCloneChangesTabActivated();
        });
        if (dom["btn-clone-whitelist-add"]) {
            dom["btn-clone-whitelist-add"].addEventListener("click", () => {
                addCloneWhitelistEntry();
            });
        }
        if (dom["clone-whitelist-input"]) {
            dom["clone-whitelist-input"].addEventListener("keydown", (event) => {
                if (event.key === "Enter") {
                    event.preventDefault();
                    addCloneWhitelistEntry();
                }
            });
        }
        if (dom["btn-clone-whitelist-save"]) {
            dom["btn-clone-whitelist-save"].addEventListener("click", () => {
                saveCloneWhitelist();
            });
        }
        if (dom["btn-clone-whitelist-reset"]) {
            dom["btn-clone-whitelist-reset"].addEventListener("click", () => {
                resetCloneWhitelist();
            });
        }
        dom["btn-cancel-active-job"].addEventListener("click", () => {
            const st = state.status || {};
            confirmCancelActiveJob(H.buildJobProgressModel(st.active_job, st.job_progress));
        });
        dom["btn-jump-logs"].addEventListener("click", () => {
            switchTab("updates", true);
            dom["log-source-select"].value = "active";
            dom["log-follow-toggle"].checked = true;
            loadSelectedLogSource();
        });

        // Tab 1 actions
        dom["btn-clones-force-refresh"].addEventListener("click", () => {
            confirmForceRefresh(null, false);
        });
        dom["btn-clones-dry-refresh"].addEventListener("click", () => {
            confirmForceRefresh(null, true);
        });
        dom["watcher-card-delay-range"].addEventListener("input", () => {
            const sec = Number(dom["watcher-card-delay-range"].value);
            state.watcherCardDelayUnit = applySecondsToDurationInputs(
                dom["watcher-card-delay-input"],
                dom["watcher-card-delay-unit"],
                sec
            );
            state.watcherCardDirty = readWatcherCardDelayState().changed;
            if (state.status) {
                renderWatcherCardQuickControls(state.status, hasAdminAccess());
            }
        });
        dom["watcher-card-delay-input"].addEventListener("input", () => {
            const info = readWatcherCardDelayState();
            state.watcherCardDirty = info.changed || !info.valid;
            if (state.status) {
                renderWatcherCardQuickControls(state.status, hasAdminAccess());
            }
        });
        dom["watcher-card-delay-unit"].addEventListener("change", () => {
            const nextUnit = dom["watcher-card-delay-unit"].value || "sec";
            dom["watcher-card-delay-input"].value = H.convertDurationInputBetweenUnits(
                dom["watcher-card-delay-input"].value,
                state.watcherCardDelayUnit,
                nextUnit
            );
            state.watcherCardDelayUnit = nextUnit;
            const info = readWatcherCardDelayState();
            state.watcherCardDirty = info.changed || !info.valid;
            if (state.status) {
                renderWatcherCardQuickControls(state.status, hasAdminAccess());
            }
        });
        for (const presetBtn of document.querySelectorAll("[data-watcher-card-preset]")) {
            presetBtn.addEventListener("click", () => {
                const sec = Number(presetBtn.getAttribute("data-watcher-card-preset"));
                state.watcherCardDelayUnit = applySecondsToDurationInputs(
                    dom["watcher-card-delay-input"],
                    dom["watcher-card-delay-unit"],
                    sec
                );
                state.watcherCardDirty = readWatcherCardDelayState().changed;
                if (state.status) {
                    renderWatcherCardQuickControls(state.status, hasAdminAccess());
                }
            });
        }
        dom["btn-watcher-card-apply"].addEventListener("click", () => {
            handleApplyWatcherCardDelay();
        });
        dom["btn-watcher-card-primary"].addEventListener("click", () => {
            const action = dom["btn-watcher-card-primary"].dataset.action || "start";
            if (action === "install" && state.watcherCardDirty) {
                const info = readWatcherCardDelayState();
                if (!info.valid) {
                    showToast("Disconnect delay must be >= 0 seconds.", "error");
                    return;
                }
                runMutatingAction(
                    "Watcher (install)",
                    ["save-watcher", "--action", "install", "--disconnect-delay", String(info.sec)],
                    () => {
                        state.watcherCardDirty = false;
                        showToast(
                            `Installed & enabled watcher (disconnect delay: ${H.formatDurationWithSeconds(info.sec)}).`,
                            "ok"
                        );
                    }
                );
                return;
            }
            handleSaveWatcher(action);
        });
        dom["btn-watcher-card-restart"].addEventListener("click", () => {
            handleSaveWatcher("restart");
        });
        dom["btn-watcher-card-settings"].addEventListener("click", () => {
            switchTab("settings", true);
        });

        // Tab 2 actions
        dom["btn-force-update-now"].addEventListener("click", () => {
            triggerForceUpdate(getSelectedUpdateOptions(false));
        });
        dom["btn-dry-run-update"].addEventListener("click", () => {
            triggerForceUpdate(getSelectedUpdateOptions(true));
        });
        dom["btn-sched-sum-edit"].addEventListener("click", () => {
            switchTab("settings", true);
        });

        // Log controls
        dom["log-source-select"].addEventListener("change", () => {
            loadSelectedLogSource();
        });
        dom["log-file-select"].addEventListener("change", async () => {
            if (dom["log-source-select"].value === "file") {
                const name = dom["log-file-select"].value;
                if (!name) {
                    return;
                }
                try {
                    const data = await runApi(["read-log", "--name", name, "--tail", "400"], {
                        requireAdmin: false,
                    });
                    dom["log-output"].textContent = data.content || "(empty log file)";
                    dom["log-meta-text"].textContent =
                        `${data.name} · ${data.lines} line(s)${data.truncated ? " (showing tail)" : ""}`;
                } catch (err) {
                    showToast(`Failed to read log: ${H.formatCockpitError(err)}`, "error");
                }
            }
        });
        dom["log-follow-toggle"].addEventListener("change", () => {
            loadSelectedLogSource();
        });
        dom["btn-log-reload"].addEventListener("click", () => {
            loadSelectedLogSource();
        });
        dom["btn-log-clear"].addEventListener("click", () => {
            dom["log-output"].textContent = "";
        });

        // Split schedule controls (Steam, HoYo, VM, and shared options)
        for (const t of ["steam", "hoyo"]) {
            dom[`${t}-sched-interval`].addEventListener("change", () => {
                const parsed = Number.parseInt(dom[`${t}-sched-interval`].value, 10) || 10;
                state.scheduleFormIntervals[t] = parsed;
                state.scheduleDirty[t] = true;
                if (state.status) {
                    renderIntervalScheduleCard(state.status, t);
                }
            });
            dom[`btn-${t}-sched-save`].addEventListener("click", () => {
                handleSaveSchedule(t, "save");
            });
            dom[`btn-${t}-sched-install`].addEventListener("click", () => {
                handleSaveSchedule(t, "install");
            });
            dom[`btn-${t}-sched-toggle`].addEventListener("click", () => {
                handleSaveSchedule(t, dom[`btn-${t}-sched-toggle`].dataset.action || "enable");
            });
            dom[`btn-${t}-sched-reset`].addEventListener("click", () => {
                state.scheduleDirty[t] = false;
                syncIntervalScheduleFormFromStatus(t);
                if (state.status) {
                    renderIntervalScheduleCard(state.status, t);
                }
            });
        }

        // VM schedule controls
        dom["btn-sched-add-time"].addEventListener("click", () => {
            const val = dom["sched-time-picker"].value;
            if (!val) {
                showToast("Pick a time to add.", "warn");
                return;
            }
            try {
                const [norm] = H.parseScheduleTimes(val);
                const merged = Array.from(new Set([...state.scheduleFormTimes, norm])).sort();
                state.scheduleFormTimes = merged;
                dom["sched-times-input"].value = merged.join(",");
                state.scheduleDirty.vm = true;
                renderScheduleChips();
                validateScheduleEditor();
                if (state.status) {
                    renderVmScheduleCard(state.status);
                }
            } catch (err) {
                showToast(err.message, "error");
            }
        });
        dom["btn-sched-apply-input"].addEventListener("click", () => {
            applyScheduleInputText(true);
        });
        dom["btn-sched-default-times"].addEventListener("click", () => {
            dom["sched-times-input"].value = "04:00,06:00,08:00";
            applyScheduleInputText(true);
        });
        dom["sched-times-input"].addEventListener("input", () => {
            state.scheduleDirty.vm = true;
            try {
                const parsed = H.parseScheduleTimes(dom["sched-times-input"].value);
                state.scheduleFormTimes = parsed;
                renderScheduleChips();
            } catch (_err) {
                // wait until user finishes typing valid input
            }
            if (state.status) {
                renderVmScheduleCard(state.status);
            } else {
                validateScheduleEditor();
            }
        });
        dom["btn-sched-save"].addEventListener("click", () => {
            handleSaveSchedule("vm", "save");
        });
        dom["btn-sched-install"].addEventListener("click", () => {
            handleSaveSchedule("vm", "install");
        });
        dom["btn-sched-toggle-enable"].addEventListener("click", () => {
            handleSaveSchedule("vm", dom["btn-sched-toggle-enable"].dataset.action || "enable");
        });
        dom["btn-sched-reset"].addEventListener("click", () => {
            state.scheduleDirty.vm = false;
            syncVmScheduleFormFromStatus();
            if (state.status) {
                renderVmScheduleCard(state.status);
            }
        });

        // Shared schedule options in Settings tab
        dom["sched-auto-refresh"].addEventListener("change", () => {
            state.scheduleFormAutoRefresh = dom["sched-auto-refresh"].checked;
            state.scheduleDirty.options = true;
            if (state.status) {
                renderTabSettings(state.status);
            }
        });
        dom["btn-sched-options-save"].addEventListener("click", () => {
            handleSaveSchedule("options", "save");
        });
        dom["btn-sched-options-reset"].addEventListener("click", () => {
            state.scheduleDirty.options = false;
            syncScheduleOptionsFromStatus();
            if (state.status) {
                renderTabSettings(state.status);
            }
        });

        // Tab 3 watcher controls
        function refreshWatcherSettingsView() {
            state.watcherDirty = true;
            if (state.status) {
                renderTabSettings(state.status);
            } else {
                validateWatcherEditor();
            }
        }

        dom["watch-disconnect-delay-range"].addEventListener("input", () => {
            const sec = Number(dom["watch-disconnect-delay-range"].value);
            state.watchDelayUnit = applySecondsToDurationInputs(
                dom["watch-disconnect-delay"],
                dom["watch-disconnect-delay-unit"],
                sec
            );
            refreshWatcherSettingsView();
        });
        for (const presetBtn of document.querySelectorAll("[data-watch-preset]")) {
            presetBtn.addEventListener("click", () => {
                const sec = Number(presetBtn.getAttribute("data-watch-preset"));
                state.watchDelayUnit = applySecondsToDurationInputs(
                    dom["watch-disconnect-delay"],
                    dom["watch-disconnect-delay-unit"],
                    sec
                );
                refreshWatcherSettingsView();
            });
        }
        for (const [inputId, unitId, stateKey] of [
            ["watch-disconnect-delay", "watch-disconnect-delay-unit", "watchDelayUnit"],
            ["watch-poll-interval", "watch-poll-interval-unit", "watchPollUnit"],
            ["watch-lock-retry", "watch-lock-retry-unit", "watchRetryUnit"],
        ]) {
            dom[unitId].addEventListener("change", () => {
                const nextUnit = dom[unitId].value || "sec";
                dom[inputId].value = H.convertDurationInputBetweenUnits(
                    dom[inputId].value,
                    state[stateKey],
                    nextUnit
                );
                state[stateKey] = nextUnit;
                refreshWatcherSettingsView();
            });
        }
        for (const inputId of [
            "watch-disconnect-delay",
            "watch-poll-interval",
            "watch-lock-retry",
            "watch-clones-input",
        ]) {
            dom[inputId].addEventListener("input", refreshWatcherSettingsView);
        }
        dom["btn-watch-save"].addEventListener("click", () => {
            handleSaveWatcher("save");
        });
        dom["btn-watch-install"].addEventListener("click", () => {
            handleSaveWatcher("install");
        });
        dom["btn-watch-start"].addEventListener("click", () => {
            handleSaveWatcher("start", { applySettingsIfDirty: true });
        });
        dom["btn-watch-stop"].addEventListener("click", () => {
            handleSaveWatcher("stop");
        });
        dom["btn-watch-restart"].addEventListener("click", () => {
            handleSaveWatcher("restart", { applySettingsIfDirty: true });
        });
        dom["btn-watch-toggle-enable"].addEventListener("click", () => {
            const action = dom["btn-watch-toggle-enable"].dataset.action || "enable";
            handleSaveWatcher(action, { applySettingsIfDirty: action === "enable" });
        });
        dom["btn-watch-defaults"].addEventListener("click", () => {
            state.watchDelayUnit = applySecondsToDurationInputs(
                dom["watch-disconnect-delay"],
                dom["watch-disconnect-delay-unit"],
                5
            );
            state.watchPollUnit = applySecondsToDurationInputs(
                dom["watch-poll-interval"],
                dom["watch-poll-interval-unit"],
                2
            );
            state.watchRetryUnit = applySecondsToDurationInputs(
                dom["watch-lock-retry"],
                dom["watch-lock-retry-unit"],
                15
            );
            dom["watch-clones-input"].value = "lv_game_pc1,lv_game_pc2,lv_game_pc3";
            refreshWatcherSettingsView();
        });
        dom["btn-watch-reset"].addEventListener("click", () => {
            state.watcherDirty = false;
            syncWatcherFormFromStatus();
            if (state.status) {
                renderTabSettings(state.status);
            }
        });

        // Confirmation modal
        dom["btn-confirm-cancel"].addEventListener("click", closeConfirmModal);
        dom["btn-confirm-ok"].addEventListener("click", () => {
            const cb = state.confirmCallback;
            closeConfirmModal();
            if (typeof cb === "function") {
                cb();
            }
        });
        dom["confirm-modal"].addEventListener("click", (ev) => {
            if (ev.target === dom["confirm-modal"]) {
                closeConfirmModal();
            }
        });

        // Clone Add / Remove & IQN Modal bindings
        dom["btn-clones-add"].addEventListener("click", openAddCloneModal);
        dom["btn-add-clone-cancel"].addEventListener("click", closeAddCloneModal);
        dom["btn-add-clone-ok"].addEventListener("click", submitAddClone);
        dom["add-clone-lv"].addEventListener("input", syncAddCloneAutoFields);
        dom["add-clone-iqn"].addEventListener("input", () => {
            state.addCloneCustomIqn = true;
        });
        dom["add-clone-backstore"].addEventListener("input", () => {
            state.addCloneCustomBackstore = true;
        });
        dom["add-clone-serve-iscsi"].addEventListener("change", () => {
            dom["add-clone-iscsi-fields"].hidden = !dom["add-clone-serve-iscsi"].checked;
        });
        dom["add-clone-acl-mode"].addEventListener("change", () => {
            dom["add-clone-initiators-row"].hidden = dom["add-clone-acl-mode"].value !== "static";
        });

        dom["btn-remove-clone-cancel"].addEventListener("click", closeRemoveCloneModal);
        dom["btn-remove-clone-ok"].addEventListener("click", submitRemoveClone);

        dom["btn-master-edit-iqn"].addEventListener("click", () => {
            const st = state.status;
            if (!st || !st.master) {
                return;
            }
            const iscsi = st.master.iscsi || {};
            const targets = iscsi.exposed ? (iscsi.targets || []) : (iscsi.saved_targets || []);
            const active = Array.isArray(iscsi.active_sessions) && iscsi.active_sessions.length > 0;
            openEditIqnModal("master", `${st.master.vg}/${st.master.lv}`, targets, active);
        });
        dom["btn-edit-iqn-cancel"].addEventListener("click", closeEditIqnModal);
        dom["btn-edit-iqn-ok"].addEventListener("click", submitEditIqn);
        dom["edit-iqn-old"].addEventListener("change", () => {
            dom["edit-iqn-new"].value = dom["edit-iqn-old"].value;
        });

        // Storage & Disks tab bindings
        dom["btn-storage-reload"].addEventListener("click", () => {
            loadStorageStatus({ quiet: false });
        });
        for (const pathInputId of [
            "storage-cfg-vg",
            "storage-cfg-thinpool",
            "storage-cfg-master-lv",
            "storage-cfg-mount-dir",
            "storage-cfg-staging",
            "storage-cfg-maint-root",
            "storage-cfg-steam-subdir",
            "storage-cfg-hoyo-subdir",
            "storage-cfg-vm-name",
        ]) {
            dom[pathInputId].addEventListener("input", () => {
                state.storagePathsDirty = true;
                dom["storage-paths-dirty-badge"].hidden = false;
                dom["btn-storage-paths-reset"].disabled = false;
            });
        }
        dom["btn-storage-paths-save"].addEventListener("click", handleSaveStoragePaths);
        dom["btn-storage-paths-reset"].addEventListener("click", syncStoragePathsForm);

        dom["btn-storage-open-format"].addEventListener("click", () => {
            openStorageFormatModal("", "gpt-ntfs");
        });
        dom["storage-fmt-device"].addEventListener("change", syncStorageFormatModalState);
        dom["storage-fmt-scheme"].addEventListener("change", syncStorageFormatModalState);
        dom["storage-fmt-confirm"].addEventListener("input", syncStorageFormatModalState);
        dom["btn-storage-fmt-preview"].addEventListener("click", () => {
            runStorageFormat(true);
        });
        dom["btn-storage-fmt-ok"].addEventListener("click", () => {
            runStorageFormat(false);
        });
        dom["btn-storage-fmt-cancel"].addEventListener("click", closeStorageFormatModal);

        dom["btn-storage-open-vg"].addEventListener("click", openStorageVgModal);
        dom["btn-storage-vg-preview"].addEventListener("click", () => {
            runStorageVg(true);
        });
        dom["btn-storage-vg-ok"].addEventListener("click", () => {
            runStorageVg(false);
        });
        dom["btn-storage-vg-cancel"].addEventListener("click", closeStorageVgModal);

        dom["btn-storage-open-lv"].addEventListener("click", openStorageLvModal);
        dom["storage-lv-kind"].addEventListener("change", syncStorageLvModalFields);
        dom["storage-lv-vg"].addEventListener("change", syncStorageLvModalFields);
        dom["storage-lv-fs"].addEventListener("change", syncStorageLvModalFields);
        dom["btn-storage-lv-preview"].addEventListener("click", () => {
            runStorageLvCreate(true);
        });
        dom["btn-storage-lv-ok"].addEventListener("click", () => {
            runStorageLvCreate(false);
        });
        dom["btn-storage-lv-cancel"].addEventListener("click", closeStorageLvModal);

        dom["btn-storage-open-cache"].addEventListener("click", () => {
            openStorageCacheModal("", "");
        });
        dom["storage-cache-target"].addEventListener("change", populateStorageCacheFastDevices);
        dom["storage-cache-type"].addEventListener("change", syncStorageCacheModalState);
        dom["storage-cache-mode"].addEventListener("change", syncStorageCacheModalState);
        dom["btn-storage-cache-preview"].addEventListener("click", () => {
            runStorageCacheAttach(true);
        });
        dom["btn-storage-cache-ok"].addEventListener("click", () => {
            runStorageCacheAttach(false);
        });
        dom["btn-storage-cache-cancel"].addEventListener("click", closeStorageCacheModal);

        dom["btn-storage-mount-open"].addEventListener("click", () => {
            openStorageMountModal("");
        });
        dom["btn-storage-mnt-ok"].addEventListener("click", submitStorageMount);
        dom["btn-storage-mnt-cancel"].addEventListener("click", closeStorageMountModal);

        for (const [modalId, closeFn] of [
            ["add-clone-modal", closeAddCloneModal],
            ["remove-clone-modal", closeRemoveCloneModal],
            ["edit-iqn-modal", closeEditIqnModal],
            ["storage-format-modal", closeStorageFormatModal],
            ["storage-vg-modal", closeStorageVgModal],
            ["storage-lv-modal", closeStorageLvModal],
            ["storage-cache-modal", closeStorageCacheModal],
            ["storage-mount-modal", closeStorageMountModal],
        ]) {
            dom[modalId].addEventListener("click", (ev) => {
                if (ev.target === dom[modalId]) {
                    closeFn();
                }
            });
        }

        document.addEventListener("keydown", (ev) => {
            if (ev.key === "Escape") {
                if (!dom["confirm-modal"].hidden) {
                    closeConfirmModal();
                } else if (!dom["hoyo-install-modal"].hidden) {
                    closeHoyoInstallModal();
                } else if (!dom["steam-dlc-modal"].hidden) {
                    closeSteamDlcModal();
                } else if (!dom["steam-modify-modal"].hidden) {
                    closeSteamModifyModal();
                } else if (!dom["add-clone-modal"].hidden) {
                    closeAddCloneModal();
                } else if (!dom["remove-clone-modal"].hidden) {
                    closeRemoveCloneModal();
                } else if (!dom["edit-iqn-modal"].hidden) {
                    closeEditIqnModal();
                } else if (!dom["storage-format-modal"].hidden) {
                    closeStorageFormatModal();
                } else if (!dom["storage-vg-modal"].hidden) {
                    closeStorageVgModal();
                } else if (!dom["storage-lv-modal"].hidden) {
                    closeStorageLvModal();
                } else if (!dom["storage-cache-modal"].hidden) {
                    closeStorageCacheModal();
                } else if (!dom["storage-mount-modal"].hidden) {
                    closeStorageMountModal();
                }
            }
        });

        // Visibility & unload
        document.addEventListener("visibilitychange", () => {
            if (document.hidden) {
                if (state.pollTimer !== null) {
                    window.clearTimeout(state.pollTimer);
                    state.pollTimer = null;
                }
            } else {
                refreshStatus({ quiet: true });
            }
        });
        window.addEventListener("beforeunload", stopJournalStream);
    }

    // -----------------------------------------------------------------------
    // Bootstrap
    // -----------------------------------------------------------------------

    function init() {
        cacheDom();
        setupThemeSync();
        bindEvents();

        if (typeof cockpit === "undefined") {
            showToast("Cockpit bridge library (cockpit.js) not available.", "error");
            return;
        }

        cockpit.transport.wait(async () => {
            await loadPluginConfig();

            const permission = cockpit.permission({ admin: true });
            state.adminAllowed = Boolean(permission.allowed);
            permission.addEventListener("changed", () => {
                state.adminAllowed = Boolean(permission.allowed);
                renderAll();
                refreshStatus({ quiet: true });
            });

            switchTab(H.resolveTabFromLocation(cockpit.location.path), false);
            cockpit.addEventListener("locationchanged", () => {
                const nextTab = H.resolveTabFromLocation(cockpit.location.path);
                if (nextTab !== state.activeTab) {
                    switchTab(nextTab, false);
                }
            });

            await refreshStatus({ quiet: false });
            if (state.activeTab === "steam") {
                onSteamTabActivated();
            } else if (state.activeTab === "hoyo") {
                onHoyoTabActivated();
            } else if (state.activeTab === "vm") {
                onVmTabActivated();
            } else if (state.activeTab === "updates") {
                refreshLogViewIfNeeded();
            } else if (state.activeTab === "storage") {
                onStorageTabActivated();
            }
        });
    }

    document.addEventListener("DOMContentLoaded", init);
}());
