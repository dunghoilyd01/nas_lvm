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
        "nas-game-updater-garena.service",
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
        activeTab: "dashboard",
        adminAllowed: false,
        status: null,
        statusInFlight: null,
        pollTimer: null,
        busyAction: false,

        scheduleDirty: {
            vm: false,
            steam: false,
            hoyo: false,
            garena: false,
            options: false,
        },
        scheduleFormTimes: ["04:00", "06:00", "08:00"],
        scheduleFormIntervals: {
            steam: 10,
            hoyo: 10,
        },
        garenaSchedMode: "interval",
        garenaSchedInterval: 30,
        garenaSchedTimes: "04:00",
        scheduleFormAutoRefresh: true,
        garenaRemote: null,
        garenaRemoteLoading: false,
        garenaRemoteLoaded: false,
        garenaRemoteError: "",
        garenaScanning: false,
        garenaScanNotice: "",
        garenaSubdirDirty: false,

        watcherDirty: false,
        watcherCardDirty: false,
        watcherCardDelayUnit: "sec",
        watchDelayUnit: "sec",
        watchPollUnit: "sec",
        watchRetryUnit: "sec",

        logFiles: [],
        logReqId: 0,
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
        steamInstalledSelected: new Set(),
        steamBrowseItems: [],
        steamBrowseSelected: new Map(),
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
        consoleChunks: [],
        consoleChars: 0,
        cloneChangesReportQueue: [],
        cloneChangesQueueDraining: false,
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
        hoyoSelected: new Set(),
        hoyoCatalogLoaded: false,
        hoyoLoadingCatalog: false,
        hoyoModalBiz: null,
        hoyoModalBizList: [],
        hoyoModalName: "",
        hoyoModalSupportsVoice: true,
        hoyoModalInstalled: false,
        aglGames: [],
        aglCatalogLoaded: false,
        aglLoadingCatalog: false,
        aglScannedOnce: false,
        aglScanning: false,
        aglLastScannedIso: null,
        aglCatalogWarning: "",
        vmLogLoading: false,
        vmLogLoaded: false,
        vmLogReqId: 0,
        wineLogLoading: false,
        wineLogLoaded: false,
        wineLogReqId: 0,
        storageShowHidden: false,
        fcoBackendDirty: false,
        fcoBackendSignature: "",
        fcoLiveTimer: null,
        fcoLiveLoading: false,
        fcoLiveLastMtimeMs: null,
        fcoLogSourceInitialized: false,
        fcoSshTunnelText: "",
        fcoDownloadingRec: "",
        fcoPreparedRecs: Object.create(null),
        fcoRecStatusMsg: "",
        fcoRecStatusIsError: false,
        prevManagerRunning: false,
        prevUpdaterRunning: false,
        cancelInFlight: false,
        queueAutoStartBlocked: false,
        queueAutoStarting: false,
        cloneChangesReports: Object.create(null),
        cloneChangesFetching: Object.create(null),
        cloneChangesReportErrors: Object.create(null),
        cloneChangesSelected: Object.create(null),
        cloneChangesExpanded: Object.create(null),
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
        storageHealthData: null,
        storageHealthLoading: false,
        storageIoStream: null,
        storageIoStreamVg: "",
        storageIoBuffer: "",
        storageIoPaused: false,
        cacheTuneTarget: null,
        storageIoVgFilter: "",
        storageIoVgInitialized: false,
        storageIoLastSample: null,
        cloneIoStream: null,
        cloneIoBuffer: "",
        cloneIoPaused: false,
        cloneIoLastSample: null,
        addCloneCustomIqn: false,
        addCloneCustomInitiator: false,
        addCloneCustomBackstore: false,
        removeCloneTarget: null,
        editIqnTarget: null,
        editCloneInitiatorTarget: null,
        deleteVgTarget: null,
        deleteLvTarget: null,
        mdManageTarget: null,
        mdDeleteTarget: null,
        delPtableDisk: null,
        setupModeAction: "enter",
        partPlanRows: [{ role: "lvm", size: "remaining", label: "" }],
        provisionMasterCustomIqn: false,
        provisionMasterCustomBs: false,
        aiLoaded: false,
        aiLoading: false,
        aiData: null,
        aiDraftMode: "off",
        aiFormPopulatedStamp: "",
        aiClientPathsStamp: "",
        aiAvailableModels: [],
        aiModelsConnected: null,
        aiModelsLoading: false,
        aiModelsPendingOpts: null,
        aiModelsReqId: 0,
        aiSaving: false,
        aiModelSelectSignature: "",
        aiReevaluatingIds: new Set(),
        aiRevertingIds: new Set(),
        aiBulkReevaluating: false,
        aiBulkReevalProgress: "",
        aiWarmingUp: false,
        aiProcessingPending: false,
        aiSchedTimesStamp: "",
        aiPullProc: null,
        aiPulling: false,
        aiPullBuffer: "",
    };

    const dom = {};

    function $(id) {
        return document.getElementById(id);
    }

    function cacheDom() {
        const ids = [
            "hdr-timezone", "hdr-last-updated", "hdr-lock-badge", "hdr-lock-text",
            "hdr-ai-badge", "hdr-ai-text",
            "btn-hdr-force-update", "btn-hdr-force-refresh", "btn-hdr-reload",
            "banner-admin", "banner-warnings", "banner-warnings-text",
            "banner-active-job", "banner-active-job-title", "banner-active-job-text",
            "btn-cancel-active-job", "btn-jump-logs",
            "banner-active-job-progress", "banner-active-job-pct", "banner-active-job-detail",
            "banner-active-job-io",
            "banner-install-queue", "install-queue-summary", "btn-install-queue-start",
            "btn-install-queue-clear-finished", "btn-install-queue-clear-pending",
            "install-queue-list",
            "tab-dashboard", "tab-clones", "tab-steam", "tab-hoyo", "tab-agl", "tab-garena", "tab-vm", "tab-wine", "tab-updates", "tab-settings",
            "panel-dashboard", "panel-clones", "panel-steam", "panel-hoyo", "panel-agl", "panel-garena", "panel-vm", "panel-wine", "panel-updates", "panel-settings",
            "agl-master-badge", "agl-last-scanned", "agl-refresh-clones",
            "btn-agl-reload-catalog", "btn-agl-scan", "btn-agl-update-all",
            "agl-status-notice", "agl-games-tbody",
            "tab-clone-changes", "panel-clone-changes", "clone-changes-sections",
            "clone-changes-notice", "btn-clone-changes-reload",
            "tab-ai-advisor", "tab-ai-badge", "panel-ai-advisor",
            "ai-current-mode-pill", "btn-ai-mode-off", "btn-ai-mode-advisory", "btn-ai-mode-on",
            "ai-mode-desc", "ai-mode-on-warn",
            "ai-provider", "ai-model-select", "btn-ai-refresh-models",
            "ai-model", "ai-model-datalist", "btn-ai-fetch-models", "btn-ai-cancel-pull",
            "ai-pull-status", "ai-llm-url",
            "ai-min-confidence", "ai-keep-alive", "ai-num-thread", "ai-num-ctx",
            "ai-llm-timeout", "ai-num-batch", "ai-num-predict", "ai-vm-schedule-guard-min",
            "ai-enable-fast-rules", "ai-defer-llm-schedule", "ai-disable-thinking", "ai-skip-vm",
            "ai-ludusavi-enabled", "ai-ludusavi-url", "btn-ai-sync-ludusavi", "ai-ludusavi-status",
            "ai-searxng-enabled", "ai-searxng-url", "ai-searxng-max", "ai-search-ttl",
            "ai-enable-new-games", "ai-enable-redirects", "ai-enable-merge",
            "btn-ai-save-config", "btn-ai-test", "btn-ai-warmup", "ai-config-msg", "ai-test-results",
            "ai-sched-pending-badge", "ai-sched-active-badge", "ai-sched-enabled-badge",
            "ai-sched-times", "ai-sched-oncalendar", "ai-sched-next", "ai-sched-last", "ai-sched-result",
            "btn-ai-sched-save", "btn-ai-sched-install", "btn-ai-sched-toggle", "btn-ai-process-pending", "ai-sched-msg",
            "btn-ai-analyze-new", "btn-ai-analyze-all", "ai-triage-clone-select", "btn-ai-triage-clone",
            "ai-known-games-summary", "ai-known-games-tbody",
            "btn-ai-reevaluate-errors", "btn-ai-reload", "btn-ai-clear-log", "ai-stats-pills",
            "ai-client-paths-count", "ai-client-paths-text", "btn-ai-client-paths-save", "ai-client-paths-msg",
            "ai-filter-status", "ai-filter-category", "ai-filter-search", "ai-decisions-tbody",
            "clone-whitelist-list", "clone-whitelist-source", "clone-whitelist-input",
            "btn-clone-whitelist-add", "btn-clone-whitelist-save",
            "btn-clone-whitelist-reset", "clone-whitelist-msg",
            "clone-master-gen-pill", "clone-master-scopes-list",
            "win-redirects-source", "win-redirects-swapped-warn", "win-redirects-list",
            "win-redirect-id", "win-redirect-kind", "win-redirect-master-path",
            "win-redirect-win-target", "win-redirect-seed-defaults",
            "btn-win-redirect-add", "btn-win-redirects-save", "btn-win-redirects-reset",
            "win-redirect-drive", "btn-win-script-master", "btn-win-script-client",
            "win-redirects-msg", "win-redirect-script-preview",
            "steam-master-badge", "steam-iscsi-badge", "steam-toggle-master-expose",
            "steam-last-scanned", "steam-refresh-clones",
            "btn-steam-scan", "btn-steam-update-all", "steam-status-notice",
            "steam-count-badge", "steam-installed-tbody",
            "steam-installed-batch-bar", "steam-installed-batch-count",
            "btn-steam-installed-batch-validate", "btn-steam-installed-batch-uninstall",
            "btn-steam-installed-batch-combined", "btn-steam-installed-batch-clear",
            "steam-installed-select-all",
            "steam-install-appid", "btn-steam-load-branches",
            "steam-install-branch-select", "steam-install-branch-info",
            "steam-install-custom-branch-row", "steam-install-branch",
            "steam-install-password-row", "steam-install-beta-password",
            "steam-install-language-row", "steam-install-language", "steam-install-language-hint",
            "steam-install-validate", "btn-steam-install", "btn-steam-check-dlcs",
            "steam-browse-count-badge", "steam-browse-query", "steam-browse-tag",
            "steam-browse-sort", "steam-browse-free-only", "btn-steam-browse",
            "steam-browse-batch-bar", "steam-browse-batch-count",
            "btn-steam-browse-batch-install", "btn-steam-browse-batch-combined",
            "btn-steam-browse-batch-clear", "steam-browse-select-all",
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
            "hoyo-batch-bar", "hoyo-batch-count", "btn-hoyo-batch-install",
            "btn-hoyo-batch-uninstall", "btn-hoyo-batch-combined",
            "btn-hoyo-batch-clear", "hoyo-select-all",
            "hoyo-direct-biz", "btn-hoyo-direct-install",
            "hoyo-install-modal", "hoyo-modal-title", "hoyo-modal-summary",
            "hoyo-voice-fieldset", "hoyo-voice-ja-jp", "hoyo-voice-en-us",
            "hoyo-voice-zh-cn", "hoyo-voice-ko-kr",
            "btn-hoyo-modal-cancel", "btn-hoyo-modal-ok",
            "garena-master-badge", "garena-iscsi-badge", "garena-toggle-master-expose",
            "garena-last-scanned", "garena-refresh-clones",
            "btn-garena-check-live", "btn-garena-scan", "btn-garena-primary", "garena-status-notice",
            "garena-live-progress-card", "garena-job-title", "garena-job-stage-pill",
            "garena-job-pct", "btn-garena-job-cancel", "garena-job-progress",
            "garena-job-detail", "garena-job-io", "garena-job-file",
            "garena-mojito-badge", "garena-status-badge",
            "garena-local-version", "garena-remote-version", "garena-download-size", "garena-file-summary",
            "garena-subdir-input", "btn-garena-save-path", "btn-garena-scan-path", "garena-path-msg",
            "garena-detected-wrap", "garena-detected-list",
            "btn-garena-install-update", "btn-garena-verify", "btn-garena-repair",
            "garena-sched-dirty-badge", "garena-sched-active-badge", "garena-sched-enabled-badge",
            "garena-sched-mode", "garena-sched-interval-row", "garena-sched-interval",
            "garena-sched-times-row", "garena-sched-times", "garena-sched-tz-note",
            "garena-sched-validation-msg", "garena-sched-preview",
            "garena-sched-next", "garena-sched-last", "garena-sched-result",
            "btn-garena-sched-save", "btn-garena-sched-install",
            "btn-garena-sched-toggle", "btn-garena-sched-reset",
            "batch-games-modal", "batch-games-summary", "batch-games-steam-opts",
            "batch-games-steam-branch", "batch-games-steam-lang", "batch-games-steam-validate",
            "batch-games-hoyo-voices", "batch-hoyo-voice-ja-jp", "batch-hoyo-voice-en-us",
            "batch-hoyo-voice-zh-cn", "batch-hoyo-voice-ko-kr", "batch-games-msg",
            "btn-batch-games-cancel", "btn-batch-games-ok",
            "vm-state-badge", "vm-name-text", "vm-host-mount-text",
            "vm-power-card", "vm-recovery-card", "vm-legacy-toggle-card",
            "vm-allow-legacy-update", "vm-legacy-timer-warn-pill", "vm-legacy-updates-section",
            "btn-wine-goto-garena", "btn-wine-run-update", "btn-wine-dry-run",
            "wine-log-source", "wine-log-file-wrap", "wine-log-file-select",
            "btn-wine-log-reload", "wine-log-meta", "wine-log-output",
            "fco-wine-card", "fco-backend-badge",
            "fco-wine-runtime", "fco-wine-region", "fco-wine-record-video",
            "btn-fco-backend-save", "fco-wine-details",
            "fco-wine-deps-badge", "fco-wine-garena-badge", "fco-wine-gxx-badge",
            "fco-wine-pdata-badge", "fco-wine-session-badge",
            "fco-wine-prefix-text", "fco-wine-tools-text", "fco-wine-installer-input",
            "btn-fco-wine-setup", "btn-fco-wine-import", "btn-fco-wine-stop-setup",
            "btn-fco-copy-vnc", "fco-wine-connect-info",
            "fco-recordings-count", "fco-recordings-status", "fco-recordings-list",
            "fco-live-auto-toggle", "btn-fco-live-refresh", "fco-live-canvas", "fco-live-frame-meta",
            "vm-iscsi-badge", "vm-toggle-master-expose", "vm-iscsi-target",
            "vm-safety-detail", "btn-vm-start", "btn-vm-stop", "btn-vm-force-stop",
            "vm-refresh-clones", "btn-vm-update-all", "btn-vm-dry-run", "btn-vm-open-logs",
            "vm-games-count-badge", "vm-games-tbody",
            "vm-log-source", "vm-log-file-wrap", "vm-log-file-select",
            "btn-vm-log-reload", "vm-log-meta", "vm-log-output",
            "master-quiescent-badge", "master-lv-name", "master-lv-attr",
            "master-backend-pill", "master-zfs-props-row", "master-zfs-props", "btn-master-zfs-snaps",
            "master-vm-badge", "master-mount-status", "master-detail",
            "master-iscsi-badge", "master-iscsi-target", "toggle-master-expose",
            "toggle-master-maintenance", "master-maintenance-target",
            "pool-card-title", "pool-data-label", "pool-meta-label",
            "pool-name", "pool-data-text", "pool-data-progress",
            "pool-meta-text", "pool-meta-progress", "pool-limit-note",
            "watcher-card-active-badge", "watcher-card-enabled-badge",
            "watcher-card-delay", "watcher-card-poll", "watcher-card-retry",
            "watcher-card-dirty-badge", "watcher-card-slider-value",
            "watcher-card-delay-range", "watcher-card-delay-input", "watcher-card-delay-unit",
            "btn-watcher-card-apply", "watcher-card-validation-msg",
            "btn-watcher-card-primary", "btn-watcher-card-restart", "btn-watcher-card-settings",
            "btn-clones-force-refresh", "btn-clones-dry-refresh", "clones-tbody", "clones-serving-pill", "clones-serving-notice",
            "clones-boot-autostart-bar", "chk-clones-boot-autostart", "clones-boot-autostart-pill", "clones-boot-autostart-detail",
            "clones-io-live-badge", "btn-clones-io-pause", "clones-io-read-now", "clones-io-write-now",
            "clones-io-iops-now", "clones-io-latency-now", "clones-io-cache", "clones-io-avg", "clones-io-suggestions",
            "phase-hoyo", "phase-steam", "phase-garena", "phase-fco", "phase-fco-wrap", "opt-clone-refresh-mode",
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
            "tab-storage", "panel-storage", "btn-master-edit-iqn", "btn-master-edit-initiator", "btn-clones-add",
            "storage-active-backend-pill", "storage-toolbar-desc",
            "btn-storage-toggle-hidden", "storage-hidden-count-badge", "btn-storage-open-tour",
            "storage-cfg-master-lv-label", "storage-io-col-vg",
            "storage-health-title", "storage-health-hidden-warn", "storage-raid-health-heading",
            "btn-storage-disks-open-zfs-pool", "storage-disks-col-fs",
            "storage-paths-dirty-badge", "btn-storage-mount-open", "btn-storage-reload",
            "storage-path-warnings",
            "storage-cfg-vg", "storage-cfg-thinpool", "storage-cfg-master-lv",
            "storage-cfg-mount-dir", "storage-cfg-mount-meta",
            "storage-cfg-staging", "storage-cfg-staging-meta",
            "storage-cfg-maint-root", "storage-cfg-steam-subdir", "storage-cfg-hoyo-subdir", "storage-cfg-vm-name",
            "storage-vgs-datalist", "storage-thinpools-datalist", "storage-lvs-datalist",
            "storage-paths-msg", "btn-storage-paths-save", "btn-storage-paths-reset",
            "btn-storage-open-format", "storage-disks-tbody",
            "btn-storage-open-raid-wizard", "btn-storage-open-vg", "btn-storage-open-lv",
            "storage-vgs-tbody", "storage-pvs-tbody", "storage-lvs-tbody",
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
            "edit-master-initiator-modal", "edit-master-init-summary",
            "edit-master-acl-mode", "edit-master-initiators-row",
            "edit-master-initiators", "edit-master-init-disconnect",
            "edit-master-init-msg", "btn-edit-master-init-cancel",
            "btn-edit-master-init-ok",
            "edit-clone-initiator-modal", "edit-clone-init-summary",
            "edit-clone-init-target-row", "edit-clone-init-target",
            "edit-clone-init-acl-mode", "edit-clone-init-initiators-row",
            "edit-clone-init-initiators", "edit-clone-init-disconnect",
            "edit-clone-init-msg", "btn-edit-clone-init-cancel",
            "btn-edit-clone-init-ok",
            "storage-format-modal", "storage-fmt-device", "storage-fmt-scheme",
            "storage-fmt-label-row", "storage-fmt-label", "storage-fmt-init-dirs-row", "storage-fmt-init-dirs",
            "btn-storage-fmt-preview", "storage-fmt-preview",
            "storage-fmt-expected", "storage-fmt-confirm", "storage-fmt-msg",
            "btn-storage-fmt-cancel", "btn-storage-fmt-ok",
            "storage-vg-modal", "storage-vg-action", "storage-vg-name",
            "storage-vg-devices-list", "storage-vg-wipe", "btn-storage-vg-preview", "storage-vg-preview",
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
            "storage-cache-mode-row", "storage-cache-mode", "storage-cache-tuning-row",
            "storage-cache-chunk", "storage-cache-mig", "storage-cache-wb-warn",
            "storage-cache-auto-extend", "btn-storage-cache-preview", "storage-cache-preview",
            "storage-cache-msg", "btn-storage-cache-cancel", "btn-storage-cache-ok",
            "storage-cache-tune-modal", "storage-cache-tune-target-label",
            "storage-cache-tune-current", "storage-cache-tune-mode",
            "storage-cache-tune-mig", "storage-cache-tune-impact",
            "btn-storage-cache-tune-preview", "storage-cache-tune-preview",
            "storage-cache-tune-msg", "btn-storage-cache-tune-cancel",
            "btn-storage-cache-tune-ok", "row-action-menu", "floating-tooltip",
            "storage-mount-modal", "storage-mnt-device", "storage-mnt-point",
            "storage-mnt-fstab", "storage-mnt-set-staging", "storage-mnt-msg",
            "btn-storage-mnt-cancel", "btn-storage-mnt-ok",
            "storage-raid-wizard-modal", "storage-rw-mode", "storage-rw-vg-new-row", "storage-rw-vg",
            "storage-rw-vg-existing-row", "storage-rw-vg-existing", "storage-rw-devices-label",
            "storage-rw-devices-list", "storage-rw-wipe-row", "storage-rw-wipe",
            "storage-rw-raid-type", "storage-rw-stripe-kb", "storage-rw-capacity",
            "storage-rw-layout", "storage-rw-pool-row", "storage-rw-pool-name",
            "storage-rw-pool-size", "storage-rw-meta-size", "storage-rw-lv-name", "storage-rw-lv-size",
            "storage-rw-fs", "storage-rw-fs-label-row", "storage-rw-fs-label",
            "storage-rw-init-dirs-row", "storage-rw-init-dirs", "storage-rw-update-env",
            "btn-storage-rw-preview", "storage-rw-preview", "storage-rw-msg",
            "btn-storage-rw-cancel", "btn-storage-rw-ok",
            "storage-vg-delete-modal", "storage-vg-del-summary", "storage-vg-del-force-lvs",
            "storage-vg-del-unexport", "storage-vg-del-disconnect", "storage-vg-del-unmount",
            "storage-vg-del-wipe-pvs", "btn-storage-vg-del-preview", "storage-vg-del-preview",
            "storage-vg-del-expected", "storage-vg-del-confirm", "storage-vg-del-msg",
            "btn-storage-vg-del-cancel", "btn-storage-vg-del-ok",
            "storage-lv-delete-modal", "storage-lv-del-summary", "storage-lv-del-unexport",
            "storage-lv-del-disconnect", "storage-lv-del-force-configured-row", "storage-lv-del-force-configured",
            "btn-storage-lv-del-preview", "storage-lv-del-preview",
            "storage-lv-del-expected", "storage-lv-del-confirm", "storage-lv-del-msg",
            "btn-storage-lv-del-cancel", "btn-storage-lv-del-ok",
            "btn-master-setup-iscsi",
            "steam-staging-badge", "btn-steam-open-staging",
            "storage-tools-warning", "storage-setup-checklist",
            "btn-storage-setup-staging", "btn-storage-open-part-plan",
            "storage-host-mounts-tbody",
            "storage-cache-wipe",
            "storage-rw-mirrors-row", "storage-rw-mirrors",
            "storage-rw-space-bar", "storage-rw-space-legend",
            "storage-rw-cache-enable", "storage-rw-cache-fields",
            "storage-rw-cache-dev", "storage-rw-cache-size",
            "storage-rw-cache-type", "storage-rw-cache-mode", "storage-rw-cache-wipe",
            "storage-rw-staging-enable", "storage-rw-staging-fields",
            "storage-rw-staging-source", "storage-rw-staging-lv-row",
            "storage-rw-staging-lv", "storage-rw-staging-size",
            "storage-rw-staging-dev-row", "storage-rw-staging-dev", "storage-rw-staging-mp",
            "provision-master-modal", "provision-master-summary",
            "provision-master-iqn", "provision-master-backstore",
            "provision-master-portal-ip", "provision-master-portal-port",
            "provision-master-acl-mode", "provision-master-initiators-row",
            "provision-master-initiators", "provision-master-expose-now",
            "provision-master-msg", "btn-provision-master-cancel", "btn-provision-master-ok",
            "storage-part-plan-modal", "storage-pp-device", "storage-pp-table",
            "storage-pp-bar", "storage-pp-legend", "storage-pp-summary",
            "btn-storage-pp-preset-lvm", "btn-storage-pp-preset-split",
            "btn-storage-pp-preset-ssd", "btn-storage-pp-add-row", "storage-pp-rows",
            "btn-storage-pp-preview", "storage-pp-preview",
            "storage-pp-expected", "storage-pp-confirm", "storage-pp-msg",
            "btn-storage-pp-cancel", "btn-storage-pp-ok",
            "storage-part-add-modal", "storage-pa-summary", "storage-pa-device",
            "storage-pa-role", "storage-pa-size", "storage-pa-label",
            "btn-storage-pa-preview", "storage-pa-preview", "storage-pa-msg",
            "btn-storage-pa-cancel", "btn-storage-pa-ok",
            "storage-staging-modal", "storage-stg-source", "storage-stg-vg-row",
            "storage-stg-vg", "storage-stg-lv", "storage-stg-size",
            "storage-stg-raid-type", "storage-stg-pvs-list", "storage-stg-part-row",
            "storage-stg-device", "storage-stg-format", "storage-stg-existing-row",
            "storage-stg-existing-path", "storage-stg-mp-row", "storage-stg-mp",
            "storage-stg-fstab-row", "storage-stg-fstab",
            "btn-storage-stg-preview", "storage-stg-preview", "storage-stg-msg",
            "btn-storage-stg-cancel", "btn-storage-stg-ok",
            "btn-storage-setup-mode-enter", "storage-setup-mode-banner", "storage-setup-mode-text",
            "btn-storage-setup-mode-exit", "btn-storage-open-create-raid", "btn-storage-md-create-open",
            "storage-md-tbody",
            "storage-io-live-badge", "storage-io-vg-select", "btn-storage-io-toggle",
            "storage-io-tbody", "storage-io-tfoot",
            "storage-raid-overall-badge", "storage-smart-cache-meta",
            "btn-storage-health-refresh", "storage-health-alert",
            "storage-raid-health-tbody", "storage-disk-health-tbody",
            "storage-create-raid-modal", "storage-cr-title", "storage-cr-backend", "storage-cr-level",
            "storage-cr-devices-list", "storage-cr-wipe", "storage-cr-chunk",
            "storage-cr-mirrors-row", "storage-cr-mirrors", "storage-cr-capacity",
            "storage-cr-md-section", "storage-cr-md-name", "storage-cr-md-meta",
            "storage-cr-md-upper", "storage-cr-md-persist", "storage-cr-spares-row", "storage-cr-spares-list",
            "storage-cr-lvm-section", "storage-cr-vg", "storage-cr-lvm-layout-row", "storage-cr-lvm-layout",
            "storage-cr-pool-row", "storage-cr-pool-name", "storage-cr-pool-size", "storage-cr-meta-size",
            "storage-cr-lv-row", "storage-cr-lv-name", "storage-cr-lv-size",
            "storage-cr-fs-row", "storage-cr-fs", "storage-cr-fs-label-row", "storage-cr-fs-label",
            "storage-cr-init-dirs-row", "storage-cr-init-dirs", "storage-cr-update-env-row", "storage-cr-update-env",
            "btn-storage-cr-preview", "storage-cr-preview", "storage-cr-msg",
            "btn-storage-cr-cancel", "btn-storage-cr-ok",
            "storage-md-manage-modal", "storage-mdm-title", "storage-mdm-target", "storage-mdm-action",
            "storage-mdm-member-row", "storage-mdm-member", "storage-mdm-wipe-row", "storage-mdm-wipe",
            "storage-mdm-grow-row", "storage-mdm-raid-devices",
            "btn-storage-mdm-preview", "storage-mdm-preview", "storage-mdm-msg",
            "btn-storage-mdm-cancel", "btn-storage-mdm-ok",
            "storage-md-delete-modal", "storage-mdd-title", "storage-mdd-summary",
            "storage-mdd-vg-row", "storage-mdd-remove-vg", "storage-mdd-force-lvs",
            "storage-mdd-unmount", "storage-mdd-unexport", "storage-mdd-disconnect",
            "storage-mdd-zero-sb", "storage-mdd-update-conf",
            "btn-storage-mdd-preview", "storage-mdd-preview",
            "storage-mdd-expected", "storage-mdd-confirm", "storage-mdd-msg",
            "btn-storage-mdd-cancel", "btn-storage-mdd-ok",
            "storage-del-ptable-modal", "storage-dpt-title", "storage-dpt-summary", "storage-dpt-raid-warn",
            "storage-dpt-detach", "storage-dpt-force-stop", "storage-dpt-unmount",
            "storage-dpt-unexport", "storage-dpt-disconnect",
            "btn-storage-dpt-preview", "storage-dpt-preview",
            "storage-dpt-expected", "storage-dpt-confirm", "storage-dpt-msg",
            "btn-storage-dpt-cancel", "btn-storage-dpt-ok",
            "storage-setup-mode-modal", "storage-sm-title", "storage-sm-summary",
            "storage-sm-enter-opts", "storage-sm-stop-vm", "storage-sm-disconnect", "storage-sm-release-arrays",
            "storage-sm-exit-opts", "storage-sm-restore-arrays",
            "btn-storage-sm-preview", "storage-sm-preview", "storage-sm-msg",
            "btn-storage-sm-cancel", "btn-storage-sm-ok",
            "storage-cfg-backend", "storage-cfg-zfs-pool", "storage-cfg-zfs-parent",
            "storage-cfg-zfs-max-pct", "storage-cfg-zfs-snap-keep",
            "add-clone-create-label", "add-clone-zfs-opts", "add-clone-zfs-snapshot",
            "add-clone-zfs-volmode", "add-clone-zfs-sync",
            "storage-fmt-cluster-row", "storage-fmt-cluster",
            "storage-stg-zfs-row", "storage-stg-zfs-pool",
            "storage-stg-zfs-dataset", "storage-stg-zfs-quota",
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

    function createPill(text, variant, extraClass) {
        const span = document.createElement("span");
        span.className = extraClass
            ? `pill pill-${variant || "neutral"} ${extraClass}`
            : `pill pill-${variant || "neutral"}`;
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
        let loaded = false;
        try {
            const resp = await fetch("./plugin-config.json", { cache: "no-store" });
            if (resp.ok) {
                const parsed = await resp.json();
                if (parsed && typeof parsed.apiScript === "string" && parsed.apiScript) {
                    state.config.apiScript = parsed.apiScript;
                    loaded = true;
                }
                if (parsed && typeof parsed.pythonBin === "string" && parsed.pythonBin) {
                    state.config.pythonBin = parsed.pythonBin;
                }
            }
        } catch (_err) {
            // Keep safe defaults
        }
        if (!loaded && typeof cockpit !== "undefined" && typeof cockpit.user === "function") {
            try {
                const user = await cockpit.user();
                if (user && typeof user.home === "string" && user.home) {
                    const userApi = `${user.home.replace(/\/+$/, "")}/.local/share/cockpit/nas-game-updater/nas_cockpit_api.py`;
                    await cockpit.spawn(["test", "-f", userApi], { err: "ignore" });
                    state.config.apiScript = userApi;
                }
            } catch (_err) {
                // Keep system DEFAULT_CONFIG.apiScript
            }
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
        if (typeof opts.stdinText === "string") {
            const chunks = H.chunkStringForCockpit(opts.stdinText);
            if (chunks.length === 0) {
                proc.input("", false);
            } else {
                for (let i = 0; i < chunks.length; i += 1) {
                    proc.input(chunks[i], i < chunks.length - 1);
                }
            }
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
            ["dashboard", dom["tab-dashboard"], dom["panel-dashboard"]],
            ["clones", dom["tab-clones"], dom["panel-clones"]],
            ["clone-changes", dom["tab-clone-changes"], dom["panel-clone-changes"]],
            ["ai-advisor", dom["tab-ai-advisor"], dom["panel-ai-advisor"]],
            ["steam", dom["tab-steam"], dom["panel-steam"]],
            ["hoyo", dom["tab-hoyo"], dom["panel-hoyo"]],
            ["agl", dom["tab-agl"], dom["panel-agl"]],
            ["garena", dom["tab-garena"], dom["panel-garena"]],
            ["vm", dom["tab-vm"], dom["panel-vm"]],
            ["wine", dom["tab-wine"], dom["panel-wine"]],
            ["updates", dom["tab-updates"], dom["panel-updates"]],
            ["settings", dom["tab-settings"], dom["panel-settings"]],
            ["storage", dom["tab-storage"], dom["panel-storage"]],
        ];
        for (const [name, btn, panel] of tabs) {
            if (!btn || !panel) continue;
            const active = name === resolved;
            btn.classList.toggle("is-active", active);
            btn.setAttribute("aria-selected", active ? "true" : "false");
            panel.hidden = !active;
        }

        if (updateLocation && typeof cockpit !== "undefined" && cockpit.location) {
            cockpit.location.go([resolved]);
        }

        if (resolved !== "storage" && resolved !== "dashboard") {
            stopStorageIoStream();
        }
        if (resolved !== "dashboard" && resolved !== "clones") {
            stopCloneIoStream();
        }
        if (resolved !== "updates") {
            stopJournalStream();
        }
        if (resolved !== "wine") {
            stopFcoLivePreviewTimer();
        }
        if (resolved !== "clone-changes") {
            // Release large per-clone file arrays when leaving the Clone Changes tab;
            // compact summaries remain in state.cloneChangesStates.
            state.cloneChangesReports = Object.create(null);
            state.cloneChangesReportErrors = Object.create(null);
            state.cloneChangesReportQueue = [];
        }
        if (state.status) {
            renderActiveTab(state.status);
        }
        if (resolved === "dashboard") {
            onDashboardTabActivated();
        } else if (resolved === "clones") {
            if (!state.cloneIoPaused) {
                startCloneIoStream();
            }
        } else if (resolved === "steam") {
            onSteamTabActivated();
        } else if (resolved === "hoyo") {
            onHoyoTabActivated();
        } else if (resolved === "agl") {
            onAglTabActivated();
        } else if (resolved === "garena") {
            onGarenaTabActivated();
        } else if (resolved === "clone-changes") {
            onCloneChangesTabActivated();
        } else if (resolved === "ai-advisor") {
            onAiAdvisorTabActivated();
        } else if (resolved === "vm") {
            onVmTabActivated();
        } else if (resolved === "wine") {
            onWineTabActivated();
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
        const queueActive = Boolean(
            state.status &&
                state.status.install_queue &&
                state.status.install_queue.worker_active
        );
        const delayMs = (isJobRunning() || queueActive) ? 1500 : 10000;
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

    const rowMenuState = {
        open: false,
        trigger: null,
    };

    function closeRowActionMenu() {
        const menuEl = dom["row-action-menu"];
        if (rowMenuState.trigger) {
            rowMenuState.trigger.classList.remove("is-open");
            rowMenuState.trigger.setAttribute("aria-expanded", "false");
        }
        rowMenuState.open = false;
        rowMenuState.trigger = null;
        if (menuEl) {
            menuEl.hidden = true;
            menuEl.replaceChildren();
        }
    }

    function closeRowActionMenuIfDetached() {
        if (rowMenuState.open && (!rowMenuState.trigger || !document.body.contains(rowMenuState.trigger))) {
            closeRowActionMenu();
        }
    }

    function openRowActionMenu(triggerBtn, items) {
        const menuEl = dom["row-action-menu"];
        if (!menuEl || !triggerBtn) {
            return;
        }
        if (rowMenuState.open && rowMenuState.trigger === triggerBtn) {
            closeRowActionMenu();
            return;
        }
        closeRowActionMenu();
        if (dom["floating-tooltip"]) {
            dom["floating-tooltip"].hidden = true;
        }

        const validItems = (Array.isArray(items) ? items : []).filter(Boolean);
        if (!validItems.length) {
            return;
        }

        const children = [];
        for (let i = 0; i < validItems.length; i += 1) {
            const item = validItems[i];
            if (item.separatorBefore && children.length > 0) {
                const sep = document.createElement("div");
                sep.className = "row-action-menu-sep";
                sep.setAttribute("role", "separator");
                children.push(sep);
            }
            const btn = document.createElement("button");
            btn.type = "button";
            btn.setAttribute("role", "menuitem");
            const cls = ["row-action-menu-item"];
            if (item.variant === "danger") {
                cls.push("is-danger");
            } else if (item.variant === "primary") {
                cls.push("is-primary");
            }
            if (item.disabled) {
                cls.push("is-disabled");
                btn.setAttribute("aria-disabled", "true");
            }
            btn.className = cls.join(" ");
            if (item.tip) {
                btn.dataset.tip = item.tip;
            }
            const lbl = document.createElement("span");
            lbl.className = "row-action-menu-label";
            lbl.textContent = item.label || "";
            btn.appendChild(lbl);
            if (item.desc) {
                const desc = document.createElement("span");
                desc.className = "row-action-menu-desc";
                desc.textContent = item.desc;
                btn.appendChild(desc);
            }
            btn.addEventListener("click", (ev) => {
                ev.stopPropagation();
                if (item.disabled) {
                    return;
                }
                closeRowActionMenu();
                if (typeof item.onClick === "function") {
                    item.onClick();
                }
            });
            children.push(btn);
        }

        menuEl.replaceChildren(...children);
        menuEl.hidden = false;
        triggerBtn.classList.add("is-open");
        triggerBtn.setAttribute("aria-expanded", "true");
        rowMenuState.open = true;
        rowMenuState.trigger = triggerBtn;

        const rect = triggerBtn.getBoundingClientRect();
        const menuRect = menuEl.getBoundingClientRect();
        const margin = 10;
        let top = rect.bottom + 6;
        if (top + menuRect.height > window.innerHeight - margin) {
            top = rect.top - menuRect.height - 6;
        }
        if (top < margin) {
            top = margin;
        }
        let left = rect.right - menuRect.width;
        if (left < margin) {
            left = margin;
        }
        const maxLeft = window.innerWidth - menuRect.width - margin;
        if (left > maxLeft) {
            left = Math.max(margin, maxLeft);
        }
        menuEl.style.top = `${Math.round(top)}px`;
        menuEl.style.left = `${Math.round(left)}px`;

        const firstEnabled = menuEl.querySelector(".row-action-menu-item:not(.is-disabled)");
        if (firstEnabled) {
            firstEnabled.focus({ preventScroll: true });
        }
    }

    function createRowActions(primaryActions, overflowItems, menuOptions) {
        const opts = menuOptions || {};
        const wrap = document.createElement("div");
        wrap.className = "row-actions";

        for (const act of (Array.isArray(primaryActions) ? primaryActions : [])) {
            if (!act) {
                continue;
            }
            if (act instanceof HTMLElement) {
                wrap.appendChild(act);
                continue;
            }
            const btn = document.createElement("button");
            btn.type = "button";
            const variant = act.variant || "secondary";
            btn.className = `btn btn-sm btn-${variant}`;
            btn.textContent = act.label || "";
            btn.disabled = Boolean(act.disabled);
            if (act.tip) {
                btn.dataset.tip = act.tip;
            }
            if (act.ariaLabel) {
                btn.setAttribute("aria-label", act.ariaLabel);
            }
            btn.addEventListener("click", (ev) => {
                ev.stopPropagation();
                closeRowActionMenu();
                if (typeof act.onClick === "function") {
                    act.onClick();
                }
            });
            wrap.appendChild(btn);
        }

        const menuList = (Array.isArray(overflowItems) ? overflowItems : []).filter(Boolean);
        if (menuList.length > 0) {
            const trig = document.createElement("button");
            trig.type = "button";
            trig.className = "btn btn-sm btn-menu-trigger";
            trig.textContent = "⋯";
            trig.setAttribute("aria-haspopup", "menu");
            trig.setAttribute("aria-expanded", "false");
            trig.setAttribute("aria-label", opts.ariaLabel || "More actions");
            trig.dataset.tip = opts.tip || "More Actions\n\nOpen additional actions and maintenance options for this row.";
            trig.addEventListener("click", (ev) => {
                ev.stopPropagation();
                openRowActionMenu(trig, menuList);
            });
            wrap.appendChild(trig);
        }

        return wrap;
    }

    function setupRowActionMenu() {
        const menuEl = dom["row-action-menu"];
        if (!menuEl) {
            return;
        }
        document.addEventListener("click", (ev) => {
            if (!rowMenuState.open) {
                return;
            }
            if (menuEl.contains(ev.target)) {
                return;
            }
            if (rowMenuState.trigger && rowMenuState.trigger.contains(ev.target)) {
                return;
            }
            closeRowActionMenu();
        });
        document.addEventListener("keydown", (ev) => {
            if (!rowMenuState.open) {
                return;
            }
            if (ev.key === "Escape") {
                const prevTrig = rowMenuState.trigger;
                closeRowActionMenu();
                if (prevTrig && document.body.contains(prevTrig)) {
                    prevTrig.focus();
                }
                return;
            }
            if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
                const items = Array.from(menuEl.querySelectorAll(".row-action-menu-item:not(.is-disabled)"));
                if (!items.length) {
                    return;
                }
                ev.preventDefault();
                const idx = items.indexOf(document.activeElement);
                const nextIdx = ev.key === "ArrowDown"
                    ? (idx + 1) % items.length
                    : (idx <= 0 ? items.length - 1 : idx - 1);
                items[nextIdx].focus();
            }
        });
        window.addEventListener("scroll", closeRowActionMenu, true);
        window.addEventListener("resize", closeRowActionMenu);
    }

    function createCancelJobButton(jobModel, canEdit) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "btn btn-sm btn-danger";
        const busyCancel = Boolean(jobModel.cancelling || state.cancelInFlight);
        btn.textContent = busyCancel ? "Cancelling..." : "Cancel";
        btn.disabled = !canEdit || !jobModel.cancellable || busyCancel;
        btn.dataset.tip =
            "Cancel Active Task\n\nSafely stops the currently running background task, cleans up mounts on the master game drive, and releases the NAS lock so other operations can run.";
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
        state.queueAutoStartBlocked = true;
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
            const prevQuiet = state.statusPendingOpts ? Boolean(state.statusPendingOpts.quiet) : true;
            state.statusPendingOpts = {
                quiet: prevQuiet && Boolean(opts.quiet),
            };
            if (!state.statusPendingPromise) {
                const runFollowup = () => {
                    const nextOpts = state.statusPendingOpts;
                    state.statusPendingOpts = null;
                    state.statusPendingPromise = null;
                    if (nextOpts) {
                        return refreshStatus(nextOpts);
                    }
                    return undefined;
                };
                state.statusPendingPromise = state.statusInFlight.then(runFollowup, runFollowup);
            }
            return state.statusPendingPromise;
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
                const prevMgrRunning = state.prevManagerRunning;
                const prevUpdRunning = state.prevUpdaterRunning;
                if (prevMgrRunning && !mgrRunning) {
                    state.gamesStale = true;
                    state.aglScannedOnce = false;
                    state.steamDlcCache = Object.create(null);
                    state.cancelInFlight = false;
                    if (lastProg && lastProg.state === "cancelled") {
                        state.queueAutoStartBlocked = true;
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
                    if (state.activeTab === "garena") {
                        loadGarenaLiveStatus({ quiet: true });
                    }
                }
                state.prevManagerRunning = mgrRunning;

                const updManual = data.units && data.units["nas-game-updater-manual.service"];
                const updVm = data.units && data.units["nas-game-updater-vm.service"];
                const updGarena = data.units && data.units["nas-game-updater-garena.service"];
                const updLegacy = data.units && data.units["nas-game-updater.service"];
                const activeStates = ["active", "activating", "deactivating"];
                const updRunning = Boolean(
                    (updManual && activeStates.includes(updManual.active_state)) ||
                    (updVm && activeStates.includes(updVm.active_state)) ||
                    (updGarena && activeStates.includes(updGarena.active_state)) ||
                    (updLegacy && activeStates.includes(updLegacy.active_state))
                );
                if (prevUpdRunning && !updRunning) {
                    state.gamesStale = true;
                    state.aglScannedOnce = false;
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
                    if (state.activeTab === "garena") {
                        loadGarenaLiveStatus({ quiet: true });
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
                if (!state.scheduleDirty.garena) {
                    syncGarenaScheduleFormFromStatus();
                }
                if (!state.garenaSubdirDirty && data.garena && data.garena.subdir) {
                    dom["garena-subdir-input"].value = data.garena.subdir;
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
                if (
                    state.activeTab === "agl" &&
                    state.gamesStale &&
                    hasAdminAccess() &&
                    !isJobRunning() &&
                    !state.aglScanning &&
                    data.master &&
                    data.master.quiescent
                ) {
                    scanAglGames({ quiet: true });
                }
                const nextQueue = H.buildInstallQueueModel(data.install_queue);
                if (
                    ((prevMgrRunning && !mgrRunning) || (prevUpdRunning && !updRunning)) &&
                    nextQueue.pendingCount > 0 &&
                    !nextQueue.workerActive &&
                    !isJobRunning() &&
                    hasAdminAccess() &&
                    !state.cancelInFlight &&
                    !state.queueAutoStartBlocked &&
                    !state.queueAutoStarting &&
                    !(lastProg && lastProg.state === "cancelled")
                ) {
                    startInstallQueue({ quiet: true, auto: true });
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

    function syncCloneIoStreamToStatus(st) {
        if (!st || (state.activeTab !== "dashboard" && state.activeTab !== "clones")) {
            return;
        }
        if (!state.cloneIoStream || state.cloneIoPaused || !state.cloneIoLastSample) {
            return;
        }
        const statusNames = (Array.isArray(st.clones) ? st.clones : [])
            .map((c) => c && c.clone_lv)
            .filter(Boolean)
            .join(",");
        const sampleNames = (Array.isArray(state.cloneIoLastSample.clones) ? state.cloneIoLastSample.clones : [])
            .map((c) => c && c.clone_lv)
            .filter(Boolean)
            .join(",");
        if (statusNames !== sampleNames) {
            // Clone list added/removed: restart stream so the new set is sampled.
            state.cloneIoLastSample = null;
            startCloneIoStream();
        }
    }

    function renderTabDashboard(st) {
        syncCloneIoStreamToStatus(st);
        if (window.NasDashboardUi && typeof window.NasDashboardUi.renderDashboard === "function") {
            window.NasDashboardUi.renderDashboard(st, state.storageData, state.storageHealthData);
        }
    }

    function renderActiveTab(st) {
        if (!st) {
            return;
        }
        const tabRenderers = {
            dashboard: () => renderTabDashboard(st),
            clones: () => renderTabClones(st),
            "clone-changes": () => renderTabCloneChanges(st),
            "ai-advisor": () => renderTabAiAdvisor(st),
            steam: () => renderTabSteam(st),
            hoyo: () => renderTabHoyo(st),
            agl: () => renderTabAgl(st),
            garena: () => renderTabGarena(st),
            vm: () => renderTabVm(st),
            wine: () => renderTabWine(st),
            updates: () => renderTabUpdates(st),
            settings: () => renderTabSettings(st),
            storage: () => renderTabStorage(st),
        };
        const fn = tabRenderers[state.activeTab];
        if (fn) {
            try {
                fn();
            } catch (err) {
                console.error(`Failed to render ${state.activeTab} panel:`, err);
            }
        }
    }

    function renderAll() {
        const st = state.status;
        if (!st) {
            return;
        }
        try {
            renderHeaderAndBanners(st);
        } catch (err) {
            console.error("Failed to render header panel:", err);
        }
        renderActiveTab(st);
        closeRowActionMenuIfDetached();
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

        const aiSummary = st.ai || {};
        const aiMode = H.normalizeAiMode(aiSummary.mode);
        const aiPill = H.classifyAiModePill(aiMode);
        if (dom["hdr-ai-badge"] && dom["hdr-ai-text"]) {
            dom["hdr-ai-badge"].className = `pill pill-${aiPill.variant} hdr-ai-pill-btn`;
            dom["hdr-ai-text"].textContent = aiMode === "off"
                ? aiPill.text
                : `${aiPill.text} (${aiSummary.model || "qwen3.5:2b"})`;
        }
        if (dom["tab-ai-badge"]) {
            const decStats = aiSummary.decisions || {};
            const totalDec = Number(decStats.total || 0);
            const pendingAdv = Number(decStats.advisory_logged || 0);
            if (aiMode === "off" && totalDec === 0) {
                dom["tab-ai-badge"].hidden = true;
            } else {
                dom["tab-ai-badge"].hidden = false;
                const badgeCount = pendingAdv > 0 ? pendingAdv : totalDec;
                setPill(
                    dom["tab-ai-badge"],
                    String(badgeCount),
                    pendingAdv > 0 ? "warn" : (aiMode === "on" ? "ok" : "neutral")
                );
                dom["tab-ai-badge"].classList.add("tab-inline-badge");
            }
        }

        const canEdit = hasAdminAccess();
        renderMasterIscsiControls(st);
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
                : "Cancel";
            dom["btn-cancel-active-job"].disabled =
                !canEdit || !jobModel.cancellable || state.cancelInFlight;
            dom["banner-active-job"].hidden = false;
        } else {
            dom["banner-active-job"].hidden = true;
        }
        renderInstallQueuePanel(st, canEdit);
    }

    function formatQueueKindLabel(kind) {
        const map = {
            "install-steam": "Steam Install",
            "uninstall-steam": "Steam Remove",
            "install-hoyo": "HoYo Install",
            "uninstall-hoyo": "HoYo Remove",
            "install-agl": "AGL Install",
            "uninstall-agl": "AGL Remove",
            "batch-manage": "Combined Batch",
        };
        return map[String(kind || "")] || String(kind || "Job");
    }

    function createDequeueButton(item, canEdit, labelText) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "btn btn-sm btn-ghost";
        btn.textContent = labelText || "Dequeue";
        const targetLabel = item.target_name || item.target_id || item.id;
        btn.dataset.tip =
            `Remove From Queue\n\nRemoves "${targetLabel}" from the install queue so it will not run automatically when the current job finishes.`;
        btn.disabled = !canEdit || state.busyAction;
        btn.addEventListener("click", () => {
            removeQueueItem(item);
        });
        return btn;
    }

    function renderInstallQueuePanel(st, canEdit) {
        const panel = dom["banner-install-queue"];
        if (!panel) {
            return;
        }
        const queueModel = H.buildInstallQueueModel(st.install_queue);
        if (!queueModel.hasItems) {
            panel.hidden = true;
            return;
        }
        panel.hidden = false;

        const summaryParts = [];
        if (queueModel.runningCount > 0) {
            summaryParts.push(`${queueModel.runningCount} running`);
        }
        if (queueModel.pendingCount > 0) {
            summaryParts.push(`${queueModel.pendingCount} pending`);
        }
        if (queueModel.completedCount > 0) {
            summaryParts.push(`${queueModel.completedCount} done`);
        }
        if (queueModel.failedCount > 0) {
            summaryParts.push(`${queueModel.failedCount} failed`);
        }
        if (queueModel.cancelledCount > 0) {
            summaryParts.push(`${queueModel.cancelledCount} cancelled`);
        }
        const summaryVariant = queueModel.failedCount > 0
            ? "warn"
            : (queueModel.runningCount > 0 || queueModel.pendingCount > 0 ? "info" : "ok");
        setPill(
            dom["install-queue-summary"],
            summaryParts.join(" · ") || "Idle",
            summaryVariant
        );

        const jobBusy = isJobRunning();
        const startBtn = dom["btn-install-queue-start"];
        startBtn.hidden = !(queueModel.pendingCount > 0 && !queueModel.workerActive);
        startBtn.textContent = queueModel.cancelledCount > 0 || queueModel.failedCount > 0
            ? `Resume Queue (${queueModel.pendingCount})`
            : `Start Queue (${queueModel.pendingCount})`;
        startBtn.disabled = !canEdit || state.busyAction || jobBusy;

        const clearFinBtn = dom["btn-install-queue-clear-finished"];
        clearFinBtn.hidden = queueModel.finishedCount === 0;
        clearFinBtn.disabled = !canEdit || state.busyAction;

        const clearPendBtn = dom["btn-install-queue-clear-pending"];
        clearPendBtn.hidden = queueModel.pendingCount === 0;
        clearPendBtn.disabled = !canEdit || state.busyAction;

        const ordered = [];
        if (queueModel.runningItem) {
            ordered.push(queueModel.runningItem);
        }
        for (const p of queueModel.pendingItems) {
            ordered.push(p);
        }
        const recentFinished = queueModel.finishedItems.slice(-8).reverse();
        for (const f of recentFinished) {
            ordered.push(f);
        }

        const jobModel = H.buildJobProgressModel(st.active_job, st.job_progress);
        const rows = ordered.map((item) => {
            const li = document.createElement("li");
            const itemState = item.status;
            li.className = `install-queue-item is-${itemState}`;

            const main = document.createElement("div");
            main.className = "install-queue-item-main";
            let badgeText = itemState;
            let badgeVariant = "neutral";
            if (itemState === "running") {
                badgeText = "Running";
                badgeVariant = "info";
            } else if (itemState === "pending") {
                badgeText = `Queued #${item.position || "?"}`;
                badgeVariant = "info";
            } else if (itemState === "completed") {
                badgeText = "Completed";
                badgeVariant = "ok";
            } else if (itemState === "failed") {
                badgeText = "Failed";
                badgeVariant = "danger";
            } else if (itemState === "cancelled") {
                badgeText = "Cancelled";
                badgeVariant = "warn";
            }
            main.appendChild(createPill(badgeText, badgeVariant));

            const title = document.createElement("strong");
            title.textContent = item.target_name || item.target_id || item.id;
            main.appendChild(title);

            const meta = document.createElement("span");
            meta.className = "install-queue-item-meta";
            const metaParts = [formatQueueKindLabel(item.kind)];
            if (item.target_id) {
                metaParts.push(item.target_id);
            }
            if (item.error && (itemState === "failed" || itemState === "cancelled")) {
                metaParts.push(item.error);
            }
            meta.textContent = metaParts.join(" · ");
            main.appendChild(meta);
            li.appendChild(main);

            const actions = document.createElement("div");
            actions.className = "btn-row";
            if (itemState === "running" && jobModel.active) {
                actions.appendChild(createCancelJobButton(jobModel, canEdit));
            } else if (itemState === "pending") {
                actions.appendChild(createDequeueButton(item, canEdit, "Dequeue"));
            } else if (itemState !== "running") {
                actions.appendChild(createDequeueButton(item, canEdit, "Dismiss"));
            }
            li.appendChild(actions);
            return li;
        });
        dom["install-queue-list"].replaceChildren(...rows);
    }

    async function removeQueueItem(item) {
        if (!item || !item.id) {
            return;
        }
        return runMutatingAction(
            "Remove Queue Item",
            ["queue-remove", "--id", item.id],
            (payload) => {
                showToast(payload.message || "Removed item from install queue.", "ok");
            }
        );
    }

    async function clearInstallQueue(scope) {
        return runMutatingAction(
            "Clear Queue",
            ["queue-clear", "--scope", scope],
            (payload) => {
                showToast(payload.message || "Cleared install queue.", "ok");
            }
        );
    }

    async function startInstallQueue(options) {
        const opts = options || {};
        state.queueAutoStartBlocked = false;
        if (opts.auto) {
            state.queueAutoStarting = true;
        }
        try {
            if (opts.auto) {
                const payload = await runApi(["queue-start"], { requireAdmin: true });
                if (payload.started) {
                    state.gamesStale = true;
                    state.prevManagerRunning = true;
                    showToast(payload.message || "Started queued game installation.", "ok");
                }
                await refreshStatus({ quiet: true });
                return payload;
            }
            return await runMutatingAction(
                "Start Queue",
                ["queue-start"],
                (payload) => {
                    if (payload.started) {
                        state.gamesStale = true;
                        state.prevManagerRunning = true;
                    }
                    showToast(payload.message || "Install queue updated.", payload.started ? "ok" : "info");
                }
            );
        } catch (err) {
            if (!opts.quiet) {
                showToast(`Failed to start queue: ${H.formatCockpitError(err)}`, "error");
            }
            return null;
        } finally {
            if (opts.auto) {
                state.queueAutoStarting = false;
            }
        }
    }

    function renderTabClones(st) {
        syncCloneIoStreamToStatus(st);
        const m = st.master;
        const canEdit = hasAdminAccess();
        renderMasterIscsiControls(st);
        const busy = state.busyAction || isJobRunning();
        const isZfs = st.storage_backend === "zfs" || m.backend === "zfs";

        if (dom["master-backend-pill"]) {
            dom["master-backend-pill"].hidden = false;
            setPill(dom["master-backend-pill"], isZfs ? "ZFS ZVOL" : "LVM Thin", isZfs ? "info" : "neutral");
        }
        setPill(
            dom["master-quiescent-badge"],
            m.quiescent ? "QUIESCENT" : "BUSY",
            m.quiescent ? "ok" : "warn"
        );
        dom["master-lv-name"].textContent = `${m.vg}/${m.lv}`;
        dom["master-lv-attr"].textContent = m.exists ? `(${m.attr})` : "(missing)";

        if (dom["master-zfs-props-row"] && dom["master-zfs-props"]) {
            dom["master-zfs-props-row"].hidden = !isZfs;
            if (isZfs) {
                const zpills = [];
                if (m.compression) {
                    zpills.push(createPill(`${m.compression}${m.compressratio ? ` ${m.compressratio}` : ""}`, "ok"));
                }
                if (m.volblocksize) {
                    zpills.push(createPill(H.formatZfsBlockSize(m.volblocksize), "info"));
                }
                if (m.sync) {
                    zpills.push(createPill(`sync=${m.sync}`, m.sync === "disabled" ? "warn" : "neutral"));
                }
                if (m.volmode) {
                    zpills.push(createPill(`mode=${m.volmode}`, "neutral"));
                }
                const snapCount = st.zfs && typeof st.zfs.master_snapshot_count === "number" ? st.zfs.master_snapshot_count : 0;
                if (snapCount > 0) {
                    zpills.push(createPill(`${snapCount} snap`, "neutral"));
                }
                dom["master-zfs-props"].replaceChildren(...(zpills.length ? zpills : [document.createTextNode("-")]));
            }
        }
        if (dom["btn-master-zfs-snaps"]) {
            dom["btn-master-zfs-snaps"].hidden = !isZfs || !m.exists;
            dom["btn-master-zfs-snaps"].disabled = busy;
        }

        const vmVariant =
            m.vm_state === "STOPPED"
                ? "ok"
                : m.vm_state === "RUNNING"
                  ? "warn"
                  : H.isVmQuiescentState(m.vm_state)
                    ? "neutral"
                    : "danger";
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

        // Thinpool / ZFS Pool card
        const tp = st.thinpool;
        if (isZfs) {
            if (dom["pool-card-title"]) dom["pool-card-title"].textContent = "ZFS Pool";
            if (dom["pool-data-label"]) dom["pool-data-label"].textContent = "Pool Capacity";
            if (dom["pool-meta-label"]) dom["pool-meta-label"].textContent = "L1 ARC Cache";
            dom["pool-name"].textContent = tp.lv || tp.vg;
            updateProgressMeter(
                dom["pool-data-progress"],
                dom["pool-data-text"],
                tp.data_percent,
                tp.max_data_pct
            );
            const arc = (st.zfs && st.zfs.arc_stats) || {};
            if (arc.available && arc.c_max_bytes > 0) {
                const arcPct = Math.min(100, (arc.size_bytes / arc.c_max_bytes) * 100);
                dom["pool-meta-progress"].className = "meter-progress meter-ok";
                dom["pool-meta-progress"].value = arcPct;
                const hitS = typeof arc.hit_ratio_percent === "number" ? ` (${arc.hit_ratio_percent.toFixed(1)}% hit)` : "";
                dom["pool-meta-text"].textContent = `${H.formatBytes(arc.size_bytes)} / ${H.formatBytes(arc.c_max_bytes)}${hitS}`;
            } else {
                dom["pool-meta-progress"].value = 0;
                dom["pool-meta-text"].textContent = "N/A";
            }
            const healthS = tp.health ? ` · Health: ${tp.health}` : "";
            const freeS = tp.free_bytes ? ` · Free: ${H.formatBytes(tp.free_bytes)}` : "";
            dom["pool-limit-note"].textContent = `Limit: Cap >= ${tp.max_data_pct}%${healthS}${freeS}`;
        } else {
            if (dom["pool-card-title"]) dom["pool-card-title"].textContent = "Thin Pool";
            if (dom["pool-data-label"]) dom["pool-data-label"].textContent = "Data";
            if (dom["pool-meta-label"]) dom["pool-meta-label"].textContent = "Metadata";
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
                `Limit: Data >= ${tp.max_data_pct}% · Meta >= ${tp.max_meta_pct}%`;
        }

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
            primaryBtn.textContent = "Install";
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
        renderClonesBootAutostart(st, canEdit, busy);
        renderClonesServingSummary(st, canEdit, busy);
        renderClonesTable(st, canEdit, busy);
    }

    function renderClonesBootAutostart(st, canEdit, busy) {
        const bar = dom["clones-boot-autostart-bar"];
        const chk = dom["chk-clones-boot-autostart"];
        const pill = dom["clones-boot-autostart-pill"];
        const detail = dom["clones-boot-autostart-detail"];
        if (!bar || !chk || !pill || !detail) {
            return;
        }
        const model = H.summarizeCloneBootAutostart(
            st && st.clone_boot_autostart,
            st && st.clones,
            canEdit,
            busy
        );
        bar.hidden = !model.visible;
        if (!model.visible) {
            return;
        }
        chk.checked = model.checked;
        chk.disabled = model.disabled;
        setPill(pill, model.pillText, model.pillVariant);
        detail.textContent = model.detailText;
    }

    async function handleCloneBootAutostartToggle() {
        const chk = dom["chk-clones-boot-autostart"];
        if (!chk) {
            return;
        }
        const want = Boolean(chk.checked);
        chk.disabled = true;
        try {
            const payload = await runApi(
                [
                    "set-clone-boot-autostart",
                    "--enabled",
                    want ? "true" : "false",
                ],
                { requireAdmin: true }
            );
            const boot = payload && payload.boot_autostart;
            if (state.status && boot) {
                state.status.clone_boot_autostart = boot;
            }
            showToast(
                (payload && payload.message) ||
                    (want
                        ? "Enabled automatic clone serving on every reboot."
                        : "Disabled automatic clone serving on reboot."),
                "ok"
            );
            await refreshStatus({ quiet: true });
        } catch (err) {
            chk.checked = !want;
            showToast(
                `Failed to update reboot auto-serve: ${H.formatCockpitError(err)}`,
                "error"
            );
            if (state.status) {
                renderAll();
            }
        }
    }

    function renderClonesServingSummary(st, canEdit, busy) {
        const clones = (st && st.clones) || [];
        const existing = clones.filter((c) => c && c.lv_exists);
        const served = existing.filter((c) => H.isCloneServed(c));
        const missing = existing.filter(
            (c) => !H.isCloneServed(c) && Boolean(c.serving_known)
        );
        const unknown = existing.filter(
            (c) => !H.isCloneServed(c) && !c.serving_known
        );

        const pill = dom["clones-serving-pill"];
        if (pill) {
            if (!clones.length) {
                setPill(pill, "No clones", "neutral");
            } else if (existing.length === 0) {
                setPill(pill, "No clone volumes", "warn");
            } else if (missing.length > 0) {
                setPill(pill, `${missing.length} not served`, "warn");
            } else if (unknown.length > 0) {
                setPill(pill, `Serving unknown (${unknown.length})`, "neutral");
            } else {
                setPill(pill, `All served (${served.length})`, "ok");
            }
            pill.dataset.tip =
                `iSCSI Serving Status\n\n` +
                `${served.length}/${existing.length} existing clone(s) exposed over iSCSI.` +
                (missing.length ? `\nNot served: ${missing.map((c) => c.clone_lv).join(", ")}` : "");
        }

        const notice = dom["clones-serving-notice"];
        if (!notice) {
            return;
        }
        if (!missing.length) {
            notice.hidden = true;
            notice.replaceChildren();
            return;
        }
        notice.hidden = false;
        const text = document.createElement("span");
        text.className = "clones-serving-notice-text";
        text.textContent = `iSCSI serving missing for ${missing.length} PC clone${
            missing.length === 1 ? "" : "s"
        }:`;
        const buttons = missing.map((c) => {
            const btn = document.createElement("button");
            btn.type = "button";
            btn.className = "btn btn-sm btn-secondary";
            btn.textContent = `Serve ${c.clone_lv}`;
            btn.disabled = !canEdit || busy;
            btn.dataset.tip = !canEdit
                ? "Administrative Access Required\n\nTurn on Administrative Access in the top Cockpit bar to serve this clone over iSCSI."
                : `Serve ${c.clone_lv} over iSCSI\n\nOpens the serve dialog so you can set this PC's initiator IQN and expose the existing clone volume.`;
            btn.addEventListener("click", () => openAddCloneModal(c.clone_lv));
            return btn;
        });
        notice.replaceChildren(text, ...buttons);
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

    function makeCloneIoLine(label, value, cls) {
        const div = document.createElement("div");
        div.className = `clone-io-line${cls ? ` ${cls}` : ""}`;
        const l = document.createElement("span");
        l.textContent = label;
        const v = document.createElement("span");
        v.textContent = value;
        div.append(l, v);
        return div;
    }

    function fillCloneIoRwCell(td, rec) {
        if (!td) return;
        td.replaceChildren();
        td.removeAttribute("title");
        if (!rec) {
            td.textContent = "—";
            return;
        }
        const disp = H.buildCloneIoDisplay(rec);
        if (!rec.available) {
            td.textContent = "—";
            td.title = (disp && disp.error) || "I/O statistics unavailable";
            return;
        }
        td.append(
            makeCloneIoLine("Read", H.formatThroughput(rec.read_bytes_per_sec), "clone-io-read"),
            makeCloneIoLine("Write", H.formatThroughput(rec.write_bytes_per_sec), "clone-io-write")
        );
    }

    function fillCloneIoIopsCell(td, rec) {
        if (!td) return;
        td.replaceChildren();
        td.removeAttribute("title");
        if (!rec) {
            td.textContent = "—";
            return;
        }
        const disp = H.buildCloneIoDisplay(rec);
        if (!rec.available) {
            td.textContent = "—";
            td.title = (disp && disp.error) || "I/O statistics unavailable";
            return;
        }
        const main = document.createElement("div");
        main.className = "clone-io-main";
        main.textContent = disp.iopsText;
        const sub = document.createElement("div");
        sub.className = "clone-io-sub";
        sub.textContent = disp.iopsBreakdown;
        td.append(main, sub);
    }

    function fillCloneIoLatencyCell(td, rec) {
        if (!td) return;
        td.replaceChildren();
        td.removeAttribute("title");
        if (!rec) {
            td.textContent = "—";
            return;
        }
        const disp = H.buildCloneIoDisplay(rec);
        if (!rec.available) {
            td.textContent = "—";
            td.title = (disp && disp.error) || "I/O statistics unavailable";
            return;
        }
        const main = document.createElement("div");
        main.className = "clone-io-main";
        main.textContent = disp.latencyText;
        const sub = document.createElement("div");
        sub.className = "clone-io-sub";
        sub.textContent = disp.latencyBreakdown;
        td.append(main, sub);
    }

    function fillCloneIoRecordCells(tr, rec) {
        if (!tr) return;
        fillCloneIoRwCell(tr.querySelector('[data-clone-io="rw"]'), rec);
        fillCloneIoIopsCell(tr.querySelector('[data-clone-io="iops"]'), rec);
        fillCloneIoLatencyCell(tr.querySelector('[data-clone-io="latency"]'), rec);
    }

    function updateClonesIoTable(sample) {
        const tbody = dom["clones-tbody"];
        if (!tbody || !sample || !Array.isArray(sample.clones)) {
            return;
        }
        const byLv = Object.create(null);
        for (const rec of sample.clones) {
            if (rec && rec.clone_lv) byLv[rec.clone_lv] = rec;
        }
        for (const tr of tbody.querySelectorAll("tr[data-clone-lv]")) {
            fillCloneIoRecordCells(tr, byLv[tr.dataset.cloneLv] || null);
        }
    }

    function updateCloneIoStatusBadge() {
        const live = state.cloneIoStream ? "Live · 1s" : (state.cloneIoPaused ? "Paused" : "Stopped");
        const pillClass = state.cloneIoPaused && !state.cloneIoStream ? "pill pill-warn pill-ml" : state.cloneIoStream ? "pill pill-ok pill-ml" : "pill pill-neutral pill-ml";
        const badge = dom["clones-io-live-badge"];
        if (badge) {
            badge.className = pillClass;
            badge.textContent = live;
        }
        const dashBadge = document.getElementById("dash-clone-io-live-badge");
        if (dashBadge) {
            dashBadge.className = pillClass;
            dashBadge.textContent = live;
        }
        const pauseClones = dom["btn-clones-io-pause"];
        if (pauseClones) pauseClones.textContent = state.cloneIoPaused ? "Resume" : "Pause";
        const pauseDash = document.getElementById("btn-dash-clone-io-pause");
        if (pauseDash) pauseDash.textContent = state.cloneIoPaused ? "Resume" : "Pause";
    }

    function renderClonesIoSummary(sample) {
        if (!sample || !sample.ok) return;
        const all = sample.all_clients || {};
        const set = (id, text) => {
            const node = dom[id];
            if (node) node.textContent = text;
        };
        set("clones-io-read-now", H.formatThroughput(all.read_bytes_per_sec));
        set("clones-io-write-now", H.formatThroughput(all.write_bytes_per_sec));
        set("clones-io-iops-now", H.formatIops(all.total_iops));
        set("clones-io-latency-now", H.formatLatencyMs(all.avg_total_latency_ms));
        if (dom["clones-io-cache"]) {
            dom["clones-io-cache"].textContent = H.formatSharedCacheTelemetry(sample.cache);
        }
        if (dom["clones-io-avg"]) {
            const avg = all.avg_1m && typeof all.avg_1m === "object" ? all.avg_1m : null;
            dom["clones-io-avg"].textContent = avg
                ? `All-clients ${Number(avg.window_sec) >= 55 ? "1m" : "rolling"} average: R ${H.formatThroughput(avg.read_bytes_per_sec)} · W ${H.formatThroughput(avg.write_bytes_per_sec)} · latency ${H.formatLatencyMs(avg.avg_total_latency_ms)}`
                : "All-clients 1m average: collecting samples...";
        }
        if (window.NasDashboardUi && typeof window.NasDashboardUi.renderCloneSuggestions === "function") {
            window.NasDashboardUi.renderCloneSuggestions(dom["clones-io-suggestions"], sample.suggestions, all);
        }
    }

    function showClonesIoError(message) {
        const text = message || "Per-client I/O stream disconnected.";
        if (dom["clones-io-cache"]) dom["clones-io-cache"].textContent = text;
        if (dom["clones-io-suggestions"]) dom["clones-io-suggestions"].hidden = true;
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
        const cloneIoByLv = Object.create(null);
        for (const rec of ((state.cloneIoLastSample && state.cloneIoLastSample.clones) || [])) {
            if (rec && rec.clone_lv) cloneIoByLv[rec.clone_lv] = rec;
        }
        if (!clones.length) {
            const tr = document.createElement("tr");
            const td = document.createElement("td");
            td.colSpan = 9;
            td.className = "empty-cell";
            td.textContent = "No clones configured.";
            tr.replaceChildren(td);
            tbody.replaceChildren(tr);
            return;
        }

        const rows = clones.map((clone) => {
            const tr = document.createElement("tr");
            tr.dataset.cloneLv = clone.clone_lv;

            const tdName = document.createElement("td");
            const codeName = document.createElement("code");
            codeName.textContent = clone.clone_lv;
            tdName.appendChild(codeName);
            const metaLine = document.createElement("div");
            metaLine.className = "game-cell-sub";
            const backendLabel = clone.backend || "standalone";
            const isZfsClone = clone.backend_storage === "zfs" || st.storage_backend === "zfs";
            let lvDesc;
            if (!clone.lv_exists) {
                lvDesc = isZfsClone ? "ZVOL missing" : "LV missing";
            } else if (isZfsClone) {
                const wrStr =
                    typeof clone.written_bytes === "number"
                        ? clone.written_bytes === 0
                            ? "0 B clean"
                            : `${H.formatBytes(clone.written_bytes)} written`
                        : "";
                const origSnap = clone.origin && clone.origin.includes("@") ? `@${clone.origin.split("@")[1]}` : "";
                const syncS = clone.sync ? `sync=${clone.sync}` : "";
                lvDesc = [origSnap, wrStr, syncS].filter(Boolean).join(" · ") || clone.lv_attr || "-";
            } else {
                lvDesc = `${clone.lv_attr || "-"}${clone.lv_open ? " · open" : ""}`;
            }
            metaLine.textContent = `${backendLabel} · ${lvDesc}`;
            metaLine.dataset.tip = clone.lv_exists
                ? `Volume Details\n\nBacking iSCSI server: ${backendLabel}.\nLVM volume attributes: ${clone.lv_attr || "-"} (${clone.lv_open ? "currently open by iSCSI or a host mount" : "closed / idle"}).`
                : `Missing Thin Snapshot\n\nLVM volume ${clone.vg}/${clone.clone_lv} does not exist yet. Click Create to snapshot it from the master game drive and serve it over iSCSI.`;
            tdName.appendChild(metaLine);
            tr.appendChild(tdName);

            const tdState = document.createElement("td");
            if (!clone.lv_exists) {
                const pill = createPill("MISSING", "warn");
                pill.dataset.tip = "Volume Not Created\n\nThis clone's LVM thin snapshot does not exist yet. Use the Create action to build it from the master game drive.";
                tdState.appendChild(pill);
            } else if (clone.state === "ACTIVE") {
                const pill = createPill("ACTIVE", "warn");
                pill.dataset.tip = "PC Connected\n\nA gaming PC is currently logged into this clone over iSCSI. Automatic idle refreshes skip active clones so players are never interrupted.";
                tdState.appendChild(pill);
            } else {
                const pill = createPill("IDLE", "ok");
                pill.dataset.tip = "Idle & Ready\n\nNo PC is connected to this clone right now. It can be refreshed back to the latest master game drive safely in seconds.";
                tdState.appendChild(pill);
            }
            tr.appendChild(tdState);

            const ioRec = cloneIoByLv[clone.clone_lv] || null;
            const tdRw = document.createElement("td");
            tdRw.className = "col-num";
            tdRw.dataset.cloneIo = "rw";
            fillCloneIoRwCell(tdRw, ioRec);
            tr.appendChild(tdRw);

            const tdIops = document.createElement("td");
            tdIops.className = "col-num";
            tdIops.dataset.cloneIo = "iops";
            fillCloneIoIopsCell(tdIops, ioRec);
            tr.appendChild(tdIops);

            const tdLatency = document.createElement("td");
            tdLatency.className = "col-num";
            tdLatency.dataset.cloneIo = "latency";
            fillCloneIoLatencyCell(tdLatency, ioRec);
            tr.appendChild(tdLatency);

            const tdTargets = document.createElement("td");
            const isServed = H.isCloneServed(clone);
            if (Array.isArray(clone.targets) && clone.targets.length > 0) {
                const fullIqn = clone.targets.join(", ");
                const iqnDiv = document.createElement("div");
                iqnDiv.className = "iqn-cell";
                iqnDiv.textContent = fullIqn;
                iqnDiv.dataset.tip = isServed
                    ? `iSCSI Target IQN\n\n${fullIqn}\n\nConfigure Windows iSCSI Initiator on the gaming PC to connect to this target address.`
                    : `Not Served Over iSCSI\n\n${fullIqn}\n\nA storage backstore exists but it is not attached to an iSCSI target yet. Use the Serve action to expose it.`;
                tdTargets.appendChild(iqnDiv);
            } else {
                tdTargets.textContent = "Not served";
                tdTargets.className = "muted";
            }
            tr.appendChild(tdTargets);

            const tdSessions = document.createElement("td");
            if (Array.isArray(clone.active_sessions) && clone.active_sessions.length > 0) {
                tdSessions.textContent = clone.active_sessions.join("; ");
            } else {
                tdSessions.textContent = "None";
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
                ? `Unmount From Linux Host\n\nUnmounts ${clone.vg}/${clone.clone_lv} from ${maint.mount_dir || "the NAS host"} and automatically restores its iSCSI export so the gaming PC can connect again.`
                : maint.reason || `Mount Clone on Linux Host\n\nTemporarily mounts ${clone.vg}/${clone.clone_lv} directly on the NAS so you can inspect or repair files locally via SSH or Cockpit Files. Automatically pauses its iSCSI export while mounted.`;
            mountToggle.dataset.tip = !canEdit
                ? "Administrative Access Required\n\nTurn on Administrative Access in the top Cockpit bar to mount or unmount clones on the host."
                : mountReason;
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
            const isActive =
                clone.state === "ACTIVE" ||
                (Array.isArray(clone.active_sessions) && clone.active_sessions.length > 0);
            const hasTargets = Array.isArray(clone.targets) && clone.targets.length > 0;
            const refreshDisabled = !canEdit || busy;
            const refreshTip = !canEdit
                ? "Administrative Access Required\n\nTurn on Administrative Access in the top Cockpit bar to refresh PC clones."
                : busy
                    ? "NAS Task Running\n\nWait for the current update, scan, or refresh job to finish before refreshing this clone."
                    : isActive
                        ? `Force Refresh Active Clone\n\nDisconnects the currently connected PC, wipes temporary clone changes, recreates ${clone.vg}/${clone.clone_lv} from the latest master game drive, and re-serves it over iSCSI.`
                        : `Refresh Idle Clone\n\nWipes temporary copy-on-write changes and recreates ${clone.vg}/${clone.clone_lv} as a fresh thin snapshot of the latest master game drive.`;

            const primaryActions = [];
            const overflowItems = [];

            if (!clone.lv_exists || !isServed) {
                primaryActions.push({
                    label: clone.lv_exists ? "Serve" : "Create",
                    variant: "primary",
                    disabled: !canEdit || busy,
                    tip: clone.lv_exists
                        ? `Serve Clone Over iSCSI\n\nExposes existing volume ${clone.clone_lv} as an LIO iSCSI target so a gaming PC can connect to it.`
                        : `Create & Serve Clone\n\nCreates a fresh thin snapshot ${clone.clone_lv} from the master game drive and exposes it over LIO iSCSI.`,
                    onClick: () => openAddCloneModal(clone.clone_lv),
                });
                overflowItems.push({
                    label: "Refresh Snapshot",
                    desc: "Recreate thin snapshot from the latest master drive",
                    disabled: refreshDisabled,
                    tip: refreshTip,
                    onClick: () => confirmForceRefresh([clone.clone_lv], false),
                });
            } else {
                primaryActions.push({
                    label: "Refresh",
                    variant: "secondary",
                    disabled: refreshDisabled,
                    tip: refreshTip,
                    onClick: () => confirmForceRefresh([clone.clone_lv], false),
                });
            }

            overflowItems.push({
                label: "Edit Initiator",
                desc: "Choose which PC initiator IQN may connect over iSCSI",
                disabled: !canEdit || busy || !isServed || clone.backend !== "lio",
                tip: !isServed
                    ? "Clone Not Served\n\nServe this clone over iSCSI first, then you can restrict it to this PC's initiator IQN."
                    : clone.backend !== "lio"
                        ? "Unsupported iSCSI Backend\n\nInitiator ACL editing is only supported for LIO iSCSI targets."
                        : `Edit iSCSI Initiator ACLs\n\nShows the currently allowed initiator IQN(s) for ${clone.clone_lv} and lets you change or restrict them (Static ACL) or open access (Demo mode).`,
                onClick: () => openEditCloneInitiatorModal(clone),
            });

            overflowItems.push({
                label: "Edit Target IQN",
                desc: "Rename the iSCSI target address for this PC",
                disabled: !canEdit || busy || !hasTargets,
                tip: !hasTargets
                    ? "No iSCSI Target Configured\n\nServe this clone over iSCSI first before renaming its target IQN."
                    : `Rename iSCSI Target IQN\n\nChanges the iSCSI target address for ${clone.clone_lv} while keeping its backstore and ACL settings intact.`,
                onClick: () => openEditIqnModal(
                    clone.clone_lv,
                    `${clone.vg}/${clone.clone_lv}`,
                    clone.targets || [],
                    isActive
                ),
            });

            overflowItems.push({
                label: "Remove Clone",
                desc: "Stop serving iSCSI and delete this PC clone",
                variant: "danger",
                separatorBefore: true,
                disabled: !canEdit || busy,
                tip: `Remove PC Clone\n\nStops sharing ${clone.clone_lv} over iSCSI, removes it from the disconnect watcher, and optionally deletes its clone volume.`,
                onClick: () => openRemoveCloneModal(clone),
            });

            tdAct.appendChild(
                createRowActions(primaryActions, overflowItems, {
                    ariaLabel: `More actions for clone ${clone.clone_lv}`,
                    tip: `More Actions for ${clone.clone_lv}\n\nOpen options to rename this clone's iSCSI IQN or remove the clone.`,
                })
            );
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
        if (state.status) {
            renderMasterIscsiControls(state.status);
        }
        const entries = state.cloneWhitelistDraft || [];
        const rows = entries.map((entry) => {
            const row = document.createElement("div");
            row.className = "clone-whitelist-entry";
            const code = document.createElement("code");
            code.textContent = entry;
            code.dataset.tip = `Whitelisted Folder\n\n${entry}\n\nSafe non-executable game files added or updated inside this folder can auto-merge back into the master drive.`;
            const remove = document.createElement("button");
            remove.type = "button";
            remove.className = "btn btn-sm btn-ghost";
            remove.textContent = "Remove";
            remove.dataset.tip = `Remove From Draft Whitelist\n\nRemoves "${entry}" from the draft list. Click Save afterward to apply the change.`;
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

    function renderCloneMasterState(masterState) {
        const pill = dom["clone-master-gen-pill"];
        const list = dom["clone-master-scopes-list"];
        const gen = masterState && Number.isFinite(Number(masterState.master_gen))
            ? Number(masterState.master_gen)
            : 0;
        if (pill) {
            pill.textContent = `master gen ${gen}`;
            pill.className = `pill ${gen > 0 ? "pill-info" : "pill-neutral"}`;
        }
        if (!list) {
            return;
        }
        const scopes = (masterState && masterState.scopes) || {};
        const keys = Object.keys(scopes).sort((a, b) => {
            const ga = Number(scopes[a].last_gen || 0);
            const gb = Number(scopes[b].last_gen || 0);
            return gb - ga || a.localeCompare(b);
        });
        if (!keys.length) {
            list.replaceChildren();
            return;
        }
        const chips = keys.slice(0, 12).map((key) => {
            const s = scopes[key] || {};
            const chip = document.createElement("span");
            chip.className = "pill pill-neutral clone-scope-chip";
            const by = s.last_updated_by ? ` by ${s.last_updated_by}` : "";
            chip.textContent = `${key} · gen ${s.last_gen || 0}${by}`;
            chip.dataset.tip = s.last_updated_at_iso
                ? `Scope Generation History\n\nLast updated ${s.last_updated_at_iso} (${s.files || 0} file(s), ${H.formatBytes(s.bytes || 0)}). Used to prevent older clones from overwriting newer game updates.`
                : `Game Scope\n\n${key}`;
            return chip;
        });
        list.replaceChildren(...chips);
    }

    function setWinRedirectsMessage(message, kind) {
        const el = dom["win-redirects-msg"];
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

    function renderWinRedirectsList() {
        const list = dom["win-redirects-list"];
        if (!list) {
            return;
        }
        const canEdit = hasAdminAccess();
        if (state.status) {
            renderMasterIscsiControls(state.status);
        }
        const entries = state.winRedirectsDraft || [];
        const rows = entries.map((entry) => {
            const row = document.createElement("div");
            row.className = "clone-whitelist-entry win-redirect-entry";
            const info = document.createElement("div");
            info.className = "win-redirect-entry-info";
            const badge = createPill(
                entry.kind === "shader_cache" ? "shader" : "config",
                entry.kind === "shader_cache" ? "warn" : "info"
            );
            const idEl = document.createElement("strong");
            idEl.textContent = entry.id || "";
            const pathCode = document.createElement("code");
            pathCode.textContent = `${entry.master_rel_path || ""}  ->  ${entry.windows_target || ""}`;
            pathCode.dataset.tip = `Local Redirect Mapping\n\nMaster drive path: ${entry.master_rel_path || ""}\nEach PC's local SSD path: ${entry.windows_target || ""}`;
            info.append(badge, idEl, pathCode);
            if (entry.seed_defaults) {
                info.appendChild(createPill("seed defaults", "neutral"));
            }
            const remove = document.createElement("button");
            remove.type = "button";
            remove.className = "btn btn-sm btn-ghost";
            remove.textContent = "Remove";
            remove.disabled = !canEdit;
            remove.addEventListener("click", () => {
                state.winRedirectsDraft = entries.filter((item) => item.id !== entry.id);
                renderWinRedirectsList();
            });
            row.append(info, remove);
            return row;
        });
        if (!entries.length) {
            const empty = document.createElement("p");
            empty.className = "muted";
            empty.textContent = "No Windows redirects configured.";
            rows.push(empty);
        }
        list.replaceChildren(...rows);

        const src = dom["win-redirects-source"];
        if (src) {
            const custom = state.winRedirectsSource === "custom";
            src.textContent = custom ? "custom" : "defaults";
            src.className = `pill ${custom ? "pill-info" : "pill-neutral"}`;
        }
        const warn = dom["win-redirects-swapped-warn"];
        if (warn) {
            warn.hidden = !state.winRedirectsSwapped;
        }
        for (const id of [
            "win-redirect-id",
            "win-redirect-kind",
            "win-redirect-master-path",
            "win-redirect-win-target",
            "win-redirect-seed-defaults",
            "btn-win-redirect-add",
            "btn-win-redirects-save",
            "btn-win-redirects-reset",
        ]) {
            if (dom[id]) {
                dom[id].disabled = !canEdit;
            }
        }
    }

    function syncWinRedirects(serverRedirects) {
        if (!serverRedirects) {
            return;
        }
        const stamp = serverRedirects.updated_at || null;
        state.winRedirectsSwapped = Boolean(serverRedirects.swapped);
        if (!state.winRedirectsLoaded || stamp !== state.winRedirectsStamp) {
            state.winRedirectsDraft = Array.isArray(serverRedirects.entries)
                ? serverRedirects.entries.map((e) => ({ ...e }))
                : [];
            state.winRedirectsStamp = stamp;
            state.winRedirectsSource = serverRedirects.source || "default";
            state.winRedirectsLoaded = true;
        }
        renderWinRedirectsList();
    }

    function addWinRedirectEntry() {
        const idVal = String((dom["win-redirect-id"] && dom["win-redirect-id"].value) || "").trim();
        const kindVal = String((dom["win-redirect-kind"] && dom["win-redirect-kind"].value) || "config");
        const masterVal = String(
            (dom["win-redirect-master-path"] && dom["win-redirect-master-path"].value) || ""
        ).trim();
        const winVal = String(
            (dom["win-redirect-win-target"] && dom["win-redirect-win-target"].value) || ""
        ).trim();
        const seedVal = Boolean(dom["win-redirect-seed-defaults"] && dom["win-redirect-seed-defaults"].checked);
        if (!idVal || !masterVal || !winVal) {
            setWinRedirectsMessage("Fill in ID, Master path, and Windows target first.", "error");
            return;
        }
        const cur = (state.winRedirectsDraft || []).filter(
            (item) => String(item.id || "").toLowerCase() !== idVal.toLowerCase()
        );
        cur.push({
            id: idVal,
            kind: kindVal,
            master_rel_path: masterVal,
            windows_target: winVal,
            seed_defaults: seedVal,
            enabled: true,
        });
        state.winRedirectsDraft = cur;
        if (dom["win-redirect-id"]) dom["win-redirect-id"].value = "";
        if (dom["win-redirect-master-path"]) dom["win-redirect-master-path"].value = "";
        if (dom["win-redirect-win-target"]) dom["win-redirect-win-target"].value = "";
        setWinRedirectsMessage("Added to draft — click Save Redirects to apply.", "");
        renderWinRedirectsList();
    }

    async function saveWinRedirects() {
        try {
            const payload = await runApi(["set-win-redirects", "--entries-stdin"], {
                requireAdmin: true,
                stdinText: JSON.stringify(state.winRedirectsDraft || []),
            });
            state.winRedirectsLoaded = false;
            syncWinRedirects(payload.redirects);
            setWinRedirectsMessage(payload.message || "Redirects saved.", "ok");
            showToast(payload.message || "Redirects saved.", "ok");
        } catch (err) {
            setWinRedirectsMessage(`Save failed: ${H.formatCockpitError(err)}`, "error");
        }
    }

    async function resetWinRedirects() {
        try {
            const payload = await runApi(["set-win-redirects", "--reset"], { requireAdmin: true });
            state.winRedirectsLoaded = false;
            syncWinRedirects(payload.redirects);
            setWinRedirectsMessage(payload.message || "Redirects reset.", "ok");
            showToast(payload.message || "Redirects reset.", "ok");
        } catch (err) {
            setWinRedirectsMessage(`Reset failed: ${H.formatCockpitError(err)}`, "error");
        }
    }

    async function loadWinRedirectScript(which) {
        const drive = String((dom["win-redirect-drive"] && dom["win-redirect-drive"].value) || "E:").trim() || "E:";
        try {
            const payload = await runApi(["win-redirect-scripts", "--drive", drive]);
            const text =
                which === "master"
                    ? payload.master_setup_ps1 || ""
                    : payload.client_bootstrap_ps1 || "";
            const preview = dom["win-redirect-script-preview"];
            if (preview) {
                preview.textContent = text;
                preview.hidden = !text;
            }
            if (navigator.clipboard && navigator.clipboard.writeText && text) {
                try {
                    await navigator.clipboard.writeText(text);
                    showToast(
                        which === "master"
                            ? "Master mklink /J PowerShell script copied & shown below."
                            : "Windows client C:\\GameData script copied & shown below.",
                        "ok"
                    );
                    return;
                } catch (_clipErr) {
                    // Clipboard may require HTTPS/user gesture; preview is shown below.
                }
            }
            showToast("PowerShell script generated below.", "ok");
        } catch (err) {
            setWinRedirectsMessage(`Script generation failed: ${H.formatCockpitError(err)}`, "error");
        }
    }

    function onCloneChangesTabActivated() {
        const validClones = new Set(
            (state.cloneChangesStates || []).map((it) => it && it.clone).filter(Boolean)
        );
        for (const key of Object.keys(state.cloneChangesExpanded)) {
            if (!validClones.has(key)) {
                delete state.cloneChangesExpanded[key];
            }
        }
        for (const key of Object.keys(state.cloneChangesSelected)) {
            if (!validClones.has(key)) {
                delete state.cloneChangesSelected[key];
            }
        }
        for (const item of state.cloneChangesStates || []) {
            maybeFetchCloneChangesReport(item);
        }
        if (state.status) {
            const cc = state.status.clone_changes || {};
            if (cc.whitelist) {
                syncCloneWhitelist(cc.whitelist);
            }
            renderCloneMasterState(cc.master_state);
            if (cc.win_redirects) {
                syncWinRedirects(cc.win_redirects);
            }
            renderTabCloneChanges(state.status);
        }
    }

    function cloneChangeReportSignature(summary) {
        if (!summary) {
            return "";
        }
        return `${summary.scanned_at || ""}:${summary.last_merge_at || ""}`;
    }

    function drainCloneChangesReportQueue() {
        if (state.cloneChangesQueueDraining) {
            return;
        }
        const nextClone = state.cloneChangesReportQueue.shift();
        if (!nextClone) {
            return;
        }
        if (state.activeTab !== "clone-changes") {
            state.cloneChangesReportQueue = [];
            return;
        }
        if (state.cloneChangesFetching[nextClone]) {
            drainCloneChangesReportQueue();
            return;
        }
        state.cloneChangesQueueDraining = true;
        state.cloneChangesFetching[nextClone] = true;
        const item = (state.cloneChangesStates || []).find((it) => it && it.clone === nextClone);
        const requestSignature = cloneChangeReportSignature(item && item.report);
        runApi(["clone-changes-report", "--clone", nextClone], { requireAdmin: false })
            .then((payload) => {
                if (state.activeTab === "clone-changes") {
                    state.cloneChangesReports[nextClone] = payload.report || null;
                    delete state.cloneChangesReportErrors[nextClone];
                    if (state.status) {
                        renderTabCloneChanges(state.status);
                    }
                }
            })
            .catch((err) => {
                console.warn(`Unable to load clone change report for ${nextClone}:`, err);
                if (state.activeTab === "clone-changes") {
                    state.cloneChangesReportErrors[nextClone] = {
                        message: H.formatCockpitError(err),
                        signature: requestSignature,
                    };
                    if (state.status) {
                        renderTabCloneChanges(state.status);
                    }
                }
            })
            .finally(() => {
                state.cloneChangesFetching[nextClone] = false;
                state.cloneChangesQueueDraining = false;
                drainCloneChangesReportQueue();
            });
    }

    function maybeFetchCloneChangesReport(item) {
        const clone = item && item.clone;
        if (!clone) {
            return;
        }
        const summary = item.report || null;
        if (!summary) {
            delete state.cloneChangesReports[clone];
            delete state.cloneChangesReportErrors[clone];
            return;
        }
        const loaded = state.cloneChangesReports[clone];
        if (
            loaded &&
            loaded.scanned_at === summary.scanned_at &&
            (loaded.last_merge_at || null) === (summary.last_merge_at || null)
        ) {
            delete state.cloneChangesReportErrors[clone];
            return;
        }
        const errMark = state.cloneChangesReportErrors[clone];
        if (errMark && errMark.signature === cloneChangeReportSignature(summary)) {
            return;
        }
        if (state.cloneChangesFetching[clone] || state.cloneChangesReportQueue.includes(clone)) {
            return;
        }
        state.cloneChangesReportQueue.push(clone);
        drainCloneChangesReportQueue();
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
        button.textContent = count > 0 ? `Merge (${count})` : "Merge";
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
        code.dataset.tip = `Full Relative Path\n\n${rel}`;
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
            reason.dataset.tip = `Eligibility Note\n\n${item.reason}`;
            meta.appendChild(reason);
        }
        row.appendChild(meta);
        return row;
    }

    function buildCloneChangeGroup(clone, dir, items, canEdit, busy) {
        const details = document.createElement("details");
        details.className = "clone-change-group";
        const key = `${clone}:${dir}`;
        details.open = state.cloneChangesExpanded[key] === true;

        const summary = document.createElement("summary");
        const eligiblePaths = items
            .filter((item) => item.status === "eligible")
            .map((item) => String(item.path || ""));
        const folderLabel = document.createElement("span");
        folderLabel.className = "check-label check-label-sm clone-change-folder-label";
        const folderCheck = document.createElement("input");
        folderCheck.type = "checkbox";
        folderCheck.setAttribute(
            "aria-label",
            `Select all mergeable files in ${dir || "(volume root)"}`
        );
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
        let rendered = false;
        function ensureRowsRendered() {
            if (rendered) {
                return;
            }
            rendered = true;
            const frag = document.createDocumentFragment();
            for (const item of items) {
                frag.appendChild(buildCloneChangeRow(clone, item, canEdit, busy));
            }
            body.appendChild(frag);
        }
        if (details.open) {
            ensureRowsRendered();
        }
        details.addEventListener("toggle", () => {
            state.cloneChangesExpanded[key] = details.open;
            if (details.open) {
                ensureRowsRendered();
            }
        });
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
        const lineage = item.lineage || null;
        const lastAuto = item.last_auto_merge || null;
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
        if (lineage) {
            pills.appendChild(
                createPill(
                    `base gen ${lineage.base_gen || 0} (${lineage.clean_since_refresh ? "clean" : "dirty"})`,
                    lineage.clean_since_refresh ? "ok" : "neutral"
                )
            );
        }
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
        toggleLabel.dataset.tip = "When enabled, disconnecting this PC will hold its clone instead of wiping it immediately so you can scan and review changed files first.";
        toggleLabel.appendChild(toggle);
        const toggleText = document.createElement("span");
        toggleText.textContent = "Hold for review";
        toggleLabel.appendChild(toggleText);
        toggleRow.appendChild(toggleLabel);

        const autoLabel = document.createElement("label");
        autoLabel.className = "switch-row clone-change-toggle";
        autoLabel.dataset.tip = "When enabled, disconnecting this PC automatically scans whitelisted game folders and merges safe non-executable updates (like hotfixes or voice packs) into the master drive before resetting the clone.";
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
        autoText.textContent = "Auto-merge";
        autoLabel.appendChild(autoText);
        toggleRow.appendChild(autoLabel);

        toolbar.appendChild(toggleRow);

        const buttonRow = document.createElement("div");
        buttonRow.className = "btn-row";

        const scanBtn = document.createElement("button");
        scanBtn.type = "button";
        scanBtn.className = "btn btn-sm btn-secondary";
        scanBtn.textContent = summary ? "Re-scan" : "Scan";
        scanBtn.dataset.tip = "Compare this clone read-only against the master drive to list every added or modified file. Can be stopped anytime.";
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
        stopBtn.textContent = "Stop";
        stopBtn.dataset.tip = "Cancel the currently running clone change scan safely.";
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

        const aiModeNow = H.normalizeAiMode(state.status && state.status.ai && state.status.ai.mode);
        if (aiModeNow !== "off") {
            const aiTriageBtn = document.createElement("button");
            aiTriageBtn.type = "button";
            aiTriageBtn.className = "btn btn-sm btn-secondary";
            aiTriageBtn.textContent = "AI Triage";
            aiTriageBtn.dataset.tip = "Ask the local AI assistant to classify the changed folders from this scan into shared patches, shader caches, user configs, or junk.";
            aiTriageBtn.disabled = !canEdit || busy || !summary;
            aiTriageBtn.addEventListener("click", async () => {
                aiTriageBtn.disabled = true;
                try {
                    const payload = await runApi(
                        ["ai-triage-scan", "--clone", clone],
                        { requireAdmin: true }
                    );
                    showToast(
                        payload.message || `AI triage logged decisions for ${clone}.`,
                        "ok"
                    );
                    state.aiLoaded = false;
                    switchTab("ai-advisor", true);
                } catch (err) {
                    showToast(`AI triage failed: ${H.formatCockpitError(err)}`, "error");
                } finally {
                    aiTriageBtn.disabled = false;
                }
            });
            buttonRow.appendChild(aiTriageBtn);
        }

        const selectBtn = document.createElement("button");
        selectBtn.type = "button";
        selectBtn.className = "btn btn-sm btn-ghost";
        selectBtn.textContent = "Select Safe";
        selectBtn.dataset.tip = "Select all policy-safe mergeable files from the scan report (executables, scripts, and symlinks remain excluded).";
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
        mergeBtn.dataset.tip = "Re-validate and atomically copy the checked game files from this clone into the master drive (never deletes existing master files).";
        const selectedCount = cloneChangeSelection(clone).size;
        mergeBtn.textContent = selectedCount > 0 ? `Merge (${selectedCount})` : "Merge";
        mergeBtn.disabled = !canEdit || busy || selectedCount === 0;
        mergeBtn.addEventListener("click", () => {
            const selected = Array.from(cloneChangeSelection(clone));
            if (!selected.length) {
                showToast("Select at least one mergeable file first.", "warn");
                return;
            }
            openConfirmModal(
                `Merge ${selected.length} File(s) From ${clone}?`,
                "Executables, scripts, and symlinks are always blocked. Whitelisted paths may overwrite existing master files; other existing files are never overwritten unless a trusted vendor hash matches. No files are deleted.",
                "Merge Safely",
                () => {
                    const compressed = H.compressCloneSelectionPaths(
                        (report && report.files) || [],
                        selected
                    );
                    const args = ["merge-clone-changes", "--clone", clone, "--paths-stdin"];
                    runMutatingAction(
                        "Merge clone changes",
                        args,
                        (payload) => {
                            cloneChangeSelection(clone).clear();
                            showToast(payload.message || `Merge started for ${clone}.`, "ok");
                            window.setTimeout(refreshCloneChangesSoon, 400);
                        },
                        { stdinText: JSON.stringify(compressed) }
                    );
                },
                false
            );
        });
        buttonRow.appendChild(mergeBtn);

        const discardBtn = document.createElement("button");
        discardBtn.type = "button";
        discardBtn.className = "btn btn-sm btn-danger";
        discardBtn.textContent = "Discard";
        discardBtn.dataset.tip = `Discard Clone Changes & Reset\n\nClears the review hold on ${clone} and recreates it as a clean snapshot of the master drive. Any unmerged files left in this clone will be permanently deleted.`;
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

        if (lastAuto) {
            const autoBanner = document.createElement("div");
            autoBanner.className = "clone-auto-merge-banner helper-text";
            const parts = [];
            if (lastAuto.merged_count > 0) {
                const sc = Array.isArray(lastAuto.merged_scopes) && lastAuto.merged_scopes.length
                    ? ` [${lastAuto.merged_scopes.join(", ")}]`
                    : "";
                parts.push(`Merged ${lastAuto.merged_count} file(s)${sc}`);
            } else if (lastAuto.reason) {
                parts.push(String(lastAuto.reason));
            }
            if (Array.isArray(lastAuto.skipped_scopes) && lastAuto.skipped_scopes.length) {
                const skText = lastAuto.skipped_scopes
                    .slice(0, 3)
                    .map((s) => `${s.scope}: ${s.reason}`)
                    .join(" | ");
                parts.push(`Skipped: ${skText}`);
            }
            const stamp = lastAuto.time_iso ? ` (${lastAuto.time_iso})` : "";
            autoBanner.textContent = `Last smart auto-merge${stamp}: ${parts.join(" · ") || "no changes"}`;
            body.appendChild(autoBanner);
        }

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
            const errMark = state.cloneChangesReportErrors[clone];
            if (errMark && errMark.signature === cloneChangeReportSignature(summary)) {
                const errBox = document.createElement("div");
                errBox.className = "alert alert-warning";
                errBox.textContent = `Could not load changed-file details: ${errMark.message || "request failed"}`;
                const retryBtn = document.createElement("button");
                retryBtn.type = "button";
                retryBtn.className = "btn btn-sm btn-secondary";
                retryBtn.textContent = "Retry";
                retryBtn.disabled = !canEdit || busy;
                retryBtn.addEventListener("click", () => {
                    delete state.cloneChangesReportErrors[clone];
                    maybeFetchCloneChangesReport(item);
                });
                errBox.appendChild(document.createTextNode(" "));
                errBox.appendChild(retryBtn);
                body.appendChild(errBox);
            } else {
                const loading = document.createElement("p");
                loading.className = "muted";
                loading.textContent = "Loading changed-file details...";
                body.appendChild(loading);
            }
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
        renderCloneMasterState(cc.master_state);
        syncWinRedirects(cc.win_redirects);

        const container = dom["clone-changes-sections"];
        const canEdit = hasAdminAccess();
        renderMasterIscsiControls(st);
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
            updateCloneMergeButton(item.clone);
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
            dom["agl-refresh-clones"],
            dom["garena-refresh-clones"],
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
        renderMasterIscsiControls(st);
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
            scanLabel: "Scan",
            updateBtn: dom["btn-steam-update-all"],
        });

        dom["btn-steam-browse"].disabled = state.steamBrowsing;
        const queueDisabled = !canEdit || state.busyAction || state.gamesScanning;
        dom["btn-steam-install"].disabled = queueDisabled;

        if (dom["steam-staging-badge"]) {
            const stPath = (st.system && st.system.steam_download_staging) || "";
            if (stPath) {
                setPill(dom["steam-staging-badge"], `Staging: ${stPath}`, "ok");
            } else {
                setPill(dom["steam-staging-badge"], "Staging: off", "warn");
            }
        }
        if (dom["btn-steam-open-staging"]) {
            dom["btn-steam-open-staging"].disabled = !canEdit || busy;
        }

        renderIntervalScheduleCard(st, "steam");
        renderSteamInstalledTable(canEdit, busy);
        renderSteamBrowseTable(canEdit, busy);
        syncBatchActionBars(canEdit, busy);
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
            scanLabel: "Scan",
            updateBtn: dom["btn-hoyo-update-all"],
        });

        dom["btn-hoyo-reload-catalog"].disabled = state.hoyoLoadingCatalog || state.gamesScanning;
        const queueDisabled = !canEdit || state.busyAction || state.gamesScanning;
        dom["btn-hoyo-direct-install"].disabled = queueDisabled;

        renderIntervalScheduleCard(st, "hoyo");
        renderHoyoGamesTable(canEdit, busy);
        syncBatchActionBars(canEdit, busy);
    }

    function renderTabAgl(st) {
        if (!st) {
            return;
        }
        const canEdit = hasAdminAccess();
        const busy = state.busyAction || isJobRunning();
        const m = st.master || {};
        setPill(
            dom["agl-master-badge"],
            m.quiescent ? "Master: QUIESCENT" : `Master: BUSY (${m.vm_state || "open"})`,
            m.quiescent ? "ok" : "warn"
        );
        dom["agl-last-scanned"].textContent = state.aglScanning
            ? "Scanning..."
            : (state.aglLastScannedIso || "Not scanned yet");
        const notices = collectMasterNotices(st);
        if (state.aglCatalogWarning) {
            notices.push(state.aglCatalogWarning);
        }
        dom["agl-status-notice"].textContent = notices.join(" | ");
        dom["agl-status-notice"].hidden = notices.length === 0;

        dom["btn-agl-reload-catalog"].disabled = state.aglLoadingCatalog || state.aglScanning;
        dom["btn-agl-scan"].disabled = !canEdit || busy || state.aglScanning || !m.quiescent;
        dom["btn-agl-scan"].textContent = state.aglScanning ? "Scanning..." : "Scan";
        dom["btn-agl-update-all"].disabled = !canEdit || busy || state.aglScanning;
        renderAglGamesTable(canEdit, busy);
    }

    // -----------------------------------------------------------------------
    // Tab 4.5: Garena GPipe (FC Online)
    // -----------------------------------------------------------------------

    function isGarenaJobModel(jobModel) {
        if (!jobModel || !jobModel.active) {
            return false;
        }
        const act = String(jobModel.action || "").toLowerCase();
        return (
            jobModel.phase === "garena" ||
            jobModel.targetType === "garena" ||
            act.startsWith("garena-") ||
            jobModel.unit === "nas-game-updater-garena.service"
        );
    }

    function formatGarenaBuildLabel(buildId, buildName) {
        if (buildId === null || buildId === undefined || buildId === "") {
            return "";
        }
        const namePart = buildName ? ` (${buildName})` : "";
        return `build ${buildId}${namePart}`;
    }

    async function loadGarenaLiveStatus(options) {
        const opts = options || {};
        if (state.garenaRemoteLoading) {
            return;
        }
        state.garenaRemoteLoading = true;
        if (state.status) {
            renderTabGarena(state.status);
        }
        try {
            const payload = await runApi(["garena-status"], { requireAdmin: false });
            state.garenaRemote = payload.remote || null;
            state.garenaRemoteError = payload.remote_error || "";
            state.garenaRemoteLoaded = true;
            if (state.status && state.status.garena) {
                if (payload.state) {
                    state.status.garena.state = payload.state;
                }
                if (Array.isArray(payload.detected_installs)) {
                    state.status.garena.detected_installs = payload.detected_installs;
                }
            }
            if (!opts.quiet) {
                if (payload.remote_error) {
                    showToast(`Garena live version check warning: ${payload.remote_error}`, "warn");
                } else if (payload.remote && payload.remote.build_id) {
                    showToast(
                        `Latest live FC Online: ${formatGarenaBuildLabel(payload.remote.build_id, payload.remote.build_name)}.`,
                        "ok"
                    );
                }
            }
        } catch (err) {
            state.garenaRemoteError = H.formatCockpitError(err);
            if (!opts.quiet) {
                showToast(`Failed to check Garena live version: ${state.garenaRemoteError}`, "error");
            }
        } finally {
            state.garenaRemoteLoading = false;
            if (state.status) {
                renderTabGarena(state.status);
            }
        }
    }

    function onGarenaTabActivated() {
        if (!state.garenaRemoteLoaded && !state.garenaRemoteLoading) {
            loadGarenaLiveStatus({ quiet: true });
        }
    }

    async function saveGarenaPath() {
        const raw = dom["garena-subdir-input"].value;
        let clean;
        try {
            clean = H.validateRelativeSubdir(raw);
        } catch (err) {
            dom["garena-path-msg"].textContent = err.message;
            dom["garena-path-msg"].className = "validation-msg is-error";
            showToast(err.message, "error");
            return false;
        }
        const res = await runMutatingAction(
            "Save Garena Path",
            ["garena-set-path", "--subdir", clean],
            (payload) => {
                state.garenaSubdirDirty = false;
                dom["garena-subdir-input"].value = payload.subdir || clean;
                dom["garena-path-msg"].textContent = `Saved folder path: ${payload.subdir || clean}`;
                dom["garena-path-msg"].className = "validation-msg is-ok";
                showToast(payload.message || `Saved Garena folder '${clean}'.`, "ok");
            }
        );
        return Boolean(res);
    }

    async function scanGarenaNas(options) {
        const opts = options || {};
        if (state.garenaScanning || state.busyAction) {
            return;
        }
        const rawSubdir = opts.subdir !== undefined ? opts.subdir : dom["garena-subdir-input"].value;
        let cleanSubdir;
        try {
            cleanSubdir = H.validateRelativeSubdir(rawSubdir || "32837");
        } catch (err) {
            dom["garena-path-msg"].textContent = err.message;
            dom["garena-path-msg"].className = "validation-msg is-error";
            showToast(err.message, "error");
            return;
        }
        const args = ["garena-scan", "--subdir", cleanSubdir];
        if (opts.savePath) {
            args.push("--save-path");
        }
        state.garenaScanning = true;
        state.garenaScanNotice = `Mounting master drive read-only and scanning '${cleanSubdir}'...`;
        if (state.status) {
            renderTabGarena(state.status);
        }
        try {
            const payload = await runApi(args, { requireAdmin: true });
            state.garenaScanNotice = "";
            state.garenaSubdirDirty = false;
            dom["garena-subdir-input"].value = payload.subdir || cleanSubdir;
            if (payload.remote) {
                state.garenaRemote = payload.remote;
                state.garenaRemoteLoaded = true;
                state.garenaRemoteError = "";
            }
            if (state.status) {
                state.status.garena = Object.assign({}, state.status.garena || {}, {
                    subdir: payload.subdir || cleanSubdir,
                    state: payload.state || null,
                    path_matches_state: true,
                    detected_installs: payload.detected_installs || [],
                });
            }
            const foundCount = Array.isArray(payload.detected_installs) ? payload.detected_installs.length : 0;
            const dlBytes = payload.state ? Number(payload.state.download_bytes || 0) : 0;
            const label = (payload.state && payload.state.status_label) || "Scanned";
            const dlSuffix = dlBytes > 0 ? ` (${H.formatBytes(dlBytes)} to download)` : "";
            showToast(
                `Garena scan complete: ${label}${dlSuffix}. Detected ${foundCount} installation(s) on NAS.`,
                "ok"
            );
            await refreshStatus({ quiet: true });
        } catch (err) {
            state.garenaScanNotice = `Scan failed: ${H.formatCockpitError(err)}`;
            showToast(`Garena NAS scan failed: ${H.formatCockpitError(err)}`, "error");
        } finally {
            state.garenaScanning = false;
            if (state.status) {
                renderTabGarena(state.status);
            }
        }
    }

    function launchGarenaAction(action) {
        const rawSubdir = dom["garena-subdir-input"].value || "32837";
        let cleanSubdir;
        try {
            cleanSubdir = H.validateRelativeSubdir(rawSubdir);
        } catch (err) {
            dom["garena-path-msg"].textContent = err.message;
            dom["garena-path-msg"].className = "validation-msg is-error";
            showToast(err.message, "error");
            return;
        }
        const st = state.status || {};
        const gInfo = st.garena || {};
        const gState = gInfo.state || null;
        const effectiveAction =
            action === "primary"
                ? (gState && gState.installed ? "update" : "install")
                : action;

        const args = [
            "garena-action",
            "--action",
            effectiveAction,
            "--subdir",
            cleanSubdir,
            "--save-path",
        ];
        if (effectiveAction !== "verify") {
            args.push(state.refreshClonesAfterOp ? "--refresh-clones" : "--no-refresh-clones");
        }

        const runNow = () => {
            runMutatingAction(`Garena ${effectiveAction}`, args, (payload) => {
                state.garenaSubdirDirty = false;
                showToast(
                    payload.message || `Started Garena ${effectiveAction} for '${cleanSubdir}'.`,
                    "ok"
                );
            });
        };

        const titleMap = {
            install: "Install FC Online (Garena GPipe)",
            update: "Update FC Online (Garena GPipe)",
            verify: "Verify FC Online Files (Deep SHA-1)",
            repair: "Verify & Repair FC Online (Deep SHA-1)",
        };
        const dlBytes = gState && typeof gState.download_bytes === "number"
            ? gState.download_bytes
            : (state.garenaRemote && typeof state.garenaRemote.total_bytes === "number"
                ? state.garenaRemote.total_bytes
                : null);
        const dlLine = dlBytes !== null ? `\nEstimated download: ${H.formatBytes(dlBytes)}` : "";
        const bodyMap = {
            install: `Download and install FC Online into '${cleanSubdir}' on the NAS master drive?${dlLine}\n\nProgress will stream live in the progress bar. Idle PC clones ${state.refreshClonesAfterOp ? "will" : "will NOT"} refresh afterward.`,
            update: `Update FC Online in '${cleanSubdir}' on the NAS master drive (if not installed yet, installs into '${cleanSubdir}')?${dlLine}\n\nIdle PC clones ${state.refreshClonesAfterOp ? "will" : "will NOT"} refresh if files change.`,
            verify: `Mount the master drive read-only and compute full SHA-1 hashes for every FC Online file in '${cleanSubdir}'?\n\nNo files will be modified during verification.`,
            repair: `Compute full SHA-1 hashes for every FC Online file in '${cleanSubdir}' and automatically re-download any missing or corrupted files?\n\nIdle PC clones ${state.refreshClonesAfterOp ? "will" : "will NOT"} refresh if any files are repaired.`,
        };
        const okLabelMap = {
            install: "Start Install",
            update: "Start Update",
            verify: "Start Verify",
            repair: "Start Repair",
        };
        openConfirmModal(
            titleMap[effectiveAction] || "Garena Action",
            bodyMap[effectiveAction] || `Run '${effectiveAction}' on '${cleanSubdir}'?`,
            okLabelMap[effectiveAction] || "Proceed",
            runNow,
            false
        );
    }

    function syncGarenaScheduleFormFromStatus() {
        if (!state.status || !state.status.schedule) {
            return;
        }
        const info = getScheduleTargetInfo(state.status, "garena");
        const mode = info.mode === "daily" ? "daily" : "interval";
        const mins = Number.parseInt(String(info.interval_min || 30), 10) || 30;
        const timesCsv = (Array.isArray(info.times) && info.times.length)
            ? info.times.join(",")
            : (info.times_csv || "04:00");
        state.garenaSchedMode = mode;
        state.garenaSchedInterval = mins;
        state.garenaSchedTimes = timesCsv;
        dom["garena-sched-mode"].value = mode;
        dom["garena-sched-interval"].value = String(mins);
        dom["garena-sched-times"].value = timesCsv;
        validateGarenaScheduleEditor();
    }

    function validateGarenaScheduleEditor() {
        const mode = dom["garena-sched-mode"].value === "daily" ? "daily" : "interval";
        dom["garena-sched-interval-row"].hidden = mode !== "interval";
        dom["garena-sched-times-row"].hidden = mode !== "daily";

        const msgEl = dom["garena-sched-validation-msg"];
        const prevEl = dom["garena-sched-preview"];
        if (mode === "daily") {
            const raw = dom["garena-sched-times"].value.trim();
            try {
                const parsed = H.parseScheduleTimes(raw);
                const onCal = H.formatSystemdOnCalendar(parsed);
                msgEl.textContent = `Daily local times: ${parsed.join(", ")}`;
                msgEl.className = "validation-msg is-ok";
                prevEl.textContent = onCal.map((x) => `OnCalendar=${x}`).join("\n");
                return { ok: true, mode: "daily", times: parsed };
            } catch (err) {
                msgEl.textContent = err.message;
                msgEl.className = "validation-msg is-error";
                prevEl.textContent = "-";
                return { ok: false, mode: "daily" };
            }
        }
        const rawInt = dom["garena-sched-interval"].value.trim();
        try {
            const mins = H.parseCustomIntervalMinutes(rawInt);
            const lines = H.formatSystemdCustomIntervalLines(mins);
            msgEl.textContent = `Repeats every ${H.formatCustomIntervalLabel(mins)} (${mins} min)`;
            msgEl.className = "validation-msg is-ok";
            prevEl.textContent = lines.join("\n");
            for (const btn of document.querySelectorAll("[data-garena-interval-preset]")) {
                const pv = Number(btn.getAttribute("data-garena-interval-preset"));
                btn.classList.toggle("is-active", pv === mins);
            }
            return { ok: true, mode: "interval", intervalMin: mins };
        } catch (err) {
            msgEl.textContent = err.message;
            msgEl.className = "validation-msg is-error";
            prevEl.textContent = "-";
            for (const btn of document.querySelectorAll("[data-garena-interval-preset]")) {
                btn.classList.remove("is-active");
            }
            return { ok: false, mode: "interval" };
        }
    }

    function renderGarenaScheduleCard(st) {
        const canEdit = hasAdminAccess();
        renderMasterIscsiControls(st);
        const info = getScheduleTargetInfo(st, "garena");
        const timerUnit = (st.units && st.units[info.timer_unit]) || {};
        const svcUnit = (st.units && st.units[info.service_unit]) || {};
        const nowMs = st.generated_at_epoch_ms || Date.now();

        dom["garena-sched-tz-note"].textContent = `Local TZ: ${st.system.timezone}`;
        dom["garena-sched-dirty-badge"].hidden = !state.scheduleDirty.garena;
        renderTimerPills(
            dom["garena-sched-active-badge"],
            dom["garena-sched-enabled-badge"],
            timerUnit
        );
        dom["garena-sched-next"].textContent = timerUnit.next_elapse_iso
            ? `${timerUnit.next_elapse_iso} (${H.formatRelativeTime(timerUnit.next_elapse_epoch_ms, nowMs)})`
            : "-";
        dom["garena-sched-last"].textContent = timerUnit.last_trigger_iso
            ? `${timerUnit.last_trigger_iso} (${H.formatRelativeTime(timerUnit.last_trigger_epoch_ms, nowMs)})`
            : "-";
        dom["garena-sched-result"].textContent = formatServiceResultText(svcUnit);

        const check = validateGarenaScheduleEditor();
        dom["garena-sched-mode"].disabled = !canEdit || state.busyAction;
        dom["garena-sched-interval"].disabled = !canEdit || state.busyAction;
        dom["garena-sched-times"].disabled = !canEdit || state.busyAction;
        for (const btn of document.querySelectorAll("[data-garena-interval-preset]")) {
            btn.disabled = !canEdit || state.busyAction;
        }
        dom["btn-garena-sched-save"].disabled = !canEdit || state.busyAction || !check.ok;
        dom["btn-garena-sched-install"].hidden = Boolean(timerUnit.installed);
        dom["btn-garena-sched-install"].disabled = !canEdit || state.busyAction || !check.ok;
        const toggleBtn = dom["btn-garena-sched-toggle"];
        toggleBtn.hidden = !timerUnit.installed;
        toggleBtn.textContent = timerUnit.enabled ? "Disable" : "Enable";
        toggleBtn.dataset.action = timerUnit.enabled ? "disable" : "enable";
        toggleBtn.disabled = !canEdit || state.busyAction;
        dom["btn-garena-sched-reset"].disabled = !state.scheduleDirty.garena || state.busyAction;
    }

    function renderTabGarena(st) {
        if (!st) {
            return;
        }
        const canEdit = hasAdminAccess();
        renderMasterIscsiControls(st);
        const master = st.master || {};
        const jobBusy = isJobRunning();
        const busy = state.busyAction || jobBusy || state.garenaScanning;
        const gInfo = st.garena || {};
        const gState = gInfo.state || null;
        const remote = state.garenaRemote || (
            gState && gState.remote_build_id
                ? {
                    build_id: gState.remote_build_id,
                    build_name: gState.remote_build_name || "",
                    total_bytes: gState.total_build_bytes || 0,
                }
                : null
        );
        const mutatingDisabled = !canEdit || busy || !master.quiescent;

        setPill(
            dom["garena-master-badge"],
            master.quiescent ? "Master: QUIESCENT" : "Master: BUSY",
            master.quiescent ? "ok" : "warn"
        );
        dom["garena-last-scanned"].textContent = (gState && gState.checked_at_iso) || "Never";
        dom["garena-refresh-clones"].checked = state.refreshClonesAfterOp;
        dom["garena-refresh-clones"].disabled = !canEdit || busy;

        // Status notice bar
        let notice = state.garenaScanNotice || "";
        if (!notice && state.garenaRemoteError) {
            notice = `Live version check warning: ${state.garenaRemoteError}`;
        } else if (!notice && !master.quiescent) {
            notice = master.detail || "Master drive is busy — stop VM or disconnect iSCSI before scanning/updating.";
        }
        dom["garena-status-notice"].textContent = notice;
        dom["garena-status-notice"].hidden = !notice;

        // Live progress card (mirrors GPipe download/verify progress)
        const jobModel = H.buildJobProgressModel(st.active_job, st.job_progress);
        const showGarenaProgress = isGarenaJobModel(jobModel);
        dom["garena-live-progress-card"].hidden = !showGarenaProgress;
        if (showGarenaProgress) {
            dom["garena-job-title"].textContent = jobModel.title || "Garena GPipe";
            setPill(
                dom["garena-job-stage-pill"],
                jobModel.stageLabel || "Working",
                jobModel.cancelling ? "warn" : "info"
            );
            applyJobProgressBar(
                dom["garena-job-progress"],
                dom["garena-job-pct"],
                jobModel
            );
            dom["garena-job-detail"].textContent = jobModel.metaText || "Working...";
            dom["garena-job-io"].textContent = jobModel.ioText || "";
            if (jobModel.currentFile) {
                dom["garena-job-file"].textContent = `Current file: ${jobModel.currentFile}`;
                dom["garena-job-file"].hidden = false;
            } else {
                dom["garena-job-file"].hidden = true;
            }
            dom["btn-garena-job-cancel"].disabled = !canEdit || !jobModel.cancellable || state.cancelInFlight;
            dom["btn-garena-job-cancel"].textContent = (jobModel.cancelling || state.cancelInFlight)
                ? "Cancelling..."
                : "Cancel";
        }

        // Compute status pill, version rows, and download estimate
        const liveBuildId = remote && remote.build_id !== undefined ? remote.build_id : null;
        const liveBuildName = (remote && remote.build_name) || "";
        const liveTotalBytes = remote && typeof remote.total_bytes === "number" ? remote.total_bytes : 0;

        let statusText = "Not Scanned";
        let statusVariant = "neutral";
        let localVerText = "Not scanned yet (click Scan NAS)";
        let downloadText = liveTotalBytes > 0
            ? `${H.formatBytes(liveTotalBytes)} (Full build size — click Scan NAS for exact diff)`
            : "-";
        let filesText = "Click Scan NAS to inspect installed files.";
        let primaryLabel = "Install / Update FC Online";

        if (gState) {
            const installed = Boolean(gState.installed);
            const hasNewRemote =
                installed &&
                liveBuildId !== null &&
                gState.local_build_id !== null &&
                gState.local_build_id !== undefined &&
                Number(gState.local_build_id) !== Number(liveBuildId);
            const remoteChangedSinceScan =
                liveBuildId !== null &&
                gState.remote_build_id !== null &&
                Number(gState.remote_build_id) !== Number(liveBuildId);

            if (!installed) {
                statusText = "Not Installed";
                statusVariant = "info";
                localVerText = "Not installed";
                const dlB = Number(gState.download_bytes || liveTotalBytes || 0);
                downloadText = dlB > 0
                    ? `${H.formatBytes(dlB)} (Fresh install to '${gInfo.subdir || "32837"}')`
                    : "-";
                primaryLabel = "Install FC Online";
            } else if (hasNewRemote || gState.status_label === "UPDATE AVAILABLE") {
                statusText = "Update Available";
                statusVariant = "warn";
                localVerText = formatGarenaBuildLabel(gState.local_build_id, gState.local_build_name) || "Installed";
                if (remoteChangedSinceScan || gState.download_size_stale) {
                    downloadText = "New live build detected — click Scan NAS for exact patch size";
                } else {
                    const dlB = Number(gState.download_bytes || 0);
                    const changedFiles = Number(gState.missing_count || 0) + Number(gState.modified_count || 0);
                    downloadText = `${H.formatBytes(dlB)} (${changedFiles.toLocaleString()} file${changedFiles === 1 ? "" : "s"})`;
                }
                primaryLabel = "Update FC Online";
            } else if (gState.needs_action || gState.status_label === "REPAIR / SYNC NEEDED") {
                statusText = "Repair / Sync Needed";
                statusVariant = "warn";
                localVerText = formatGarenaBuildLabel(gState.local_build_id, gState.local_build_name) || "Installed (incomplete)";
                const dlB = Number(gState.download_bytes || 0);
                const changedFiles = Number(gState.missing_count || 0) + Number(gState.modified_count || 0);
                downloadText = `${H.formatBytes(dlB)} (${changedFiles.toLocaleString()} file${changedFiles === 1 ? "" : "s"})`;
                primaryLabel = "Update / Repair FC Online";
            } else {
                statusText = "Up to Date";
                statusVariant = "ok";
                localVerText = formatGarenaBuildLabel(gState.local_build_id, gState.local_build_name) || "Up to date";
                downloadText = "0 B (Up to date)";
                primaryLabel = "Update / Sync";
            }

            const verifyTag = gState.deep_verified ? " · SHA-1 verified" : "";
            filesText =
                `Missing: ${Number(gState.missing_count || 0).toLocaleString()} · ` +
                `Modified: ${Number(gState.modified_count || 0).toLocaleString()} · ` +
                `Unchanged: ${Number(gState.unchanged_count || 0).toLocaleString()} · ` +
                `Obsolete: ${Number(gState.obsolete_count || 0).toLocaleString()}${verifyTag}`;
        }

        setPill(dom["garena-status-badge"], statusText, statusVariant);
        dom["garena-mojito-badge"].hidden = !(gState && gState.has_mojitodata);
        dom["garena-local-version"].textContent = localVerText;
        if (state.garenaRemoteLoading && !remote) {
            dom["garena-remote-version"].textContent = "Checking Garena API...";
        } else if (liveBuildId !== null) {
            const sizePart = liveTotalBytes > 0 ? ` — ${H.formatBytes(liveTotalBytes)}` : "";
            dom["garena-remote-version"].textContent = `${formatGarenaBuildLabel(liveBuildId, liveBuildName)}${sizePart}`;
        } else {
            dom["garena-remote-version"].textContent = state.garenaRemoteError
                ? `Unavailable (${state.garenaRemoteError})`
                : "Click Check Live";
        }
        dom["garena-download-size"].textContent = downloadText;
        dom["garena-file-summary"].textContent = filesText;

        // Detected installations chips
        const detected = Array.isArray(gInfo.detected_installs) ? gInfo.detected_installs : [];
        if (detected.length > 0) {
            dom["garena-detected-wrap"].hidden = false;
            const currentSub = String(gInfo.subdir || "32837").toLowerCase();
            const chips = detected.map((item) => {
                const sub = String(item.subdir || "");
                const btn = document.createElement("button");
                btn.type = "button";
                const isCurrent = sub.toLowerCase() === currentSub;
                btn.className = `btn btn-sm ${isCurrent ? "btn-primary" : "btn-secondary"} garena-detected-chip`;
                const bLabel = item.local_build_id ? `build ${item.local_build_id}` : "detected";
                btn.textContent = `${sub} (${bLabel})${isCurrent ? " ✓" : ""}`;
                btn.disabled = mutatingDisabled;
                btn.dataset.tip = `Select & Scan '${sub}'\n\nSaves '${sub}' as your FC Online folder and scans it against the latest live build.`;
                btn.addEventListener("click", () => {
                    dom["garena-subdir-input"].value = sub;
                    scanGarenaNas({ subdir: sub, savePath: true });
                });
                return btn;
            });
            dom["garena-detected-list"].replaceChildren(...chips);
        } else {
            dom["garena-detected-wrap"].hidden = true;
            dom["garena-detected-list"].replaceChildren();
        }

        // Buttons & inputs
        dom["btn-garena-check-live"].disabled = state.garenaRemoteLoading;
        dom["btn-garena-check-live"].textContent = state.garenaRemoteLoading ? "Checking..." : "Check Live";
        dom["btn-garena-scan"].disabled = mutatingDisabled;
        dom["btn-garena-scan"].textContent = state.garenaScanning ? "Scanning..." : "Scan NAS";
        dom["btn-garena-scan-path"].disabled = mutatingDisabled;
        dom["btn-garena-save-path"].disabled = !canEdit || state.busyAction;
        dom["garena-subdir-input"].disabled = !canEdit || state.busyAction;

        dom["btn-garena-primary"].textContent = primaryLabel;
        dom["btn-garena-primary"].disabled = mutatingDisabled;
        dom["btn-garena-install-update"].textContent = primaryLabel;
        dom["btn-garena-install-update"].disabled = mutatingDisabled;
        dom["btn-garena-verify"].disabled = mutatingDisabled;
        dom["btn-garena-repair"].disabled = mutatingDisabled;

        renderGarenaScheduleCard(st);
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
            const phaseName = game.phase || "fco";
            const jobModel = H.buildJobProgressModel(st.active_job, st.job_progress);
            const vmRunningJob = Boolean(jobModel.active && jobModel.phase === phaseName);
            if (vmRunningJob) {
                tr.className = jobModel.cancelling ? "row-cancelling" : "row-installing";
                tdPhase.appendChild(buildInlineJobProgressEl(jobModel));
            }

            const gameTitle = game.name || game.id || "VM Game";
            const primaryActions = [];
            if (vmRunningJob) {
                primaryActions.push(createCancelJobButton(jobModel, canEdit));
            } else {
                primaryActions.push({
                    label: "Update",
                    variant: "primary",
                    disabled: mutatingDisabled,
                    tip: `Update ${gameTitle} via Windows VM\n\nBoots the Windows updater VM, runs the automated updater for ${gameTitle}, cleanly shuts down Windows, and optionally refreshes idle PC clones.`,
                    onClick: () => {
                        triggerForceUpdate({
                            phases: [phaseName],
                            fcoBackend: "vm",
                            dryRun: false,
                            noFstrim: false,
                            cloneMode: state.refreshClonesAfterOp ? "refresh" : "skip",
                        });
                    },
                });
            }

            const overflowItems = [
                {
                    label: "Dry Run",
                    desc: "Run safety checks without booting the Windows VM",
                    disabled: mutatingDisabled,
                    tip: `Dry-Run ${gameTitle} Update\n\nVerifies master drive safety, locks, and scripts without starting the Windows VM or modifying any files.`,
                    onClick: () => {
                        triggerForceUpdate({
                            phases: [phaseName],
                            fcoBackend: "vm",
                            dryRun: true,
                            noFstrim: false,
                            cloneMode: state.refreshClonesAfterOp ? "refresh" : "skip",
                        });
                    },
                },
            ];
            if (game.last_log && game.last_log.name) {
                overflowItems.push({
                    label: "View Last Log",
                    desc: `Open ${game.last_log.name} in the VM Console below`,
                    tip: `Inspect Previous Update Log\n\nLoads the archived log file (${game.last_log.name}) into the VM Console viewer below so you can review what happened during the last update.`,
                    onClick: () => {
                        dom["vm-log-source"].value = "file";
                        dom["vm-log-file-select"].value = game.last_log.name;
                        loadVmLog({ quiet: false });
                    },
                });
            }

            tdAct.appendChild(
                createRowActions(primaryActions, overflowItems, {
                    ariaLabel: `More actions for ${gameTitle}`,
                    tip: `More Actions for ${gameTitle}\n\nRun a dry-run safety check or inspect the previous update log.`,
                })
            );
            tr.appendChild(tdAct);
            return tr;
        });

        tbody.replaceChildren(...rows);
    }

    function stopFcoLivePreviewTimer() {
        if (state.fcoLiveTimer !== null) {
            window.clearTimeout(state.fcoLiveTimer);
            state.fcoLiveTimer = null;
        }
    }

    function scheduleFcoLivePreview(delayMs) {
        stopFcoLivePreviewTimer();
        if (
            document.hidden ||
            state.activeTab !== "wine" ||
            !dom["fco-live-auto-toggle"] ||
            !dom["fco-live-auto-toggle"].checked
        ) {
            return;
        }
        state.fcoLiveTimer = window.setTimeout(() => {
            loadFcoLiveFrame({ quiet: true });
        }, delayMs);
    }

    function base64ToUint8Array(b64) {
        const bin = window.atob(b64);
        const len = bin.length;
        const out = new Uint8Array(len);
        for (let i = 0; i < len; i += 1) {
            out[i] = bin.charCodeAt(i);
        }
        return out;
    }

    async function loadFcoLiveFrame(options) {
        const opts = options || {};
        if (state.fcoLiveLoading) {
            return;
        }
        state.fcoLiveLoading = true;
        try {
            const res = await runApi(["fco-wine-live-frame"], { requireAdmin: false });
            const canvas = dom["fco-live-canvas"];
            const meta = dom["fco-live-frame-meta"];
            if (!res.exists || !res.data_base64) {
                if (meta) {
                    meta.textContent = "No live frame captured yet.";
                }
                if (canvas) {
                    const ctx = canvas.getContext("2d");
                    if (ctx) {
                        ctx.clearRect(0, 0, canvas.width, canvas.height);
                    }
                }
                return;
            }
            const bytes = base64ToUint8Array(res.data_base64);
            const blob = new Blob([bytes], { type: res.mime || "image/jpeg" });
            if (canvas && typeof createImageBitmap === "function") {
                const bitmap = await createImageBitmap(blob);
                try {
                    const ctx = canvas.getContext("2d");
                    if (ctx) {
                        ctx.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
                    }
                } finally {
                    bitmap.close();
                }
            }
            state.fcoLiveLastMtimeMs = res.mtime_epoch_ms || null;
            if (meta) {
                const age = H.formatRelativeTime(res.mtime_epoch_ms, Date.now());
                meta.textContent = `Updated ${age} (${H.formatBytes(res.size_bytes)})`;
            }
        } catch (err) {
            if (!opts.quiet && dom["fco-live-frame-meta"]) {
                dom["fco-live-frame-meta"].textContent = `Preview unavailable: ${H.formatCockpitError(err)}`;
            }
        } finally {
            state.fcoLiveLoading = false;
            const fco = (state.status && state.status.fco) || {};
            const sess = (fco.wine && fco.wine.session) || null;
            const jobModel = state.status ? H.buildJobProgressModel(state.status.active_job, state.status.job_progress) : null;
            const activeFco = Boolean((sess && sess.active) || (jobModel && jobModel.active && jobModel.phase === "fco"));
            if (activeFco) {
                scheduleFcoLivePreview(2000);
            }
        }
    }

    function getPreferredDownloadContext() {
        let doc = document;
        let urlApi = window.URL || URL;
        try {
            if (window.top && window.top !== window && window.top.document && window.top.URL) {
                doc = window.top.document;
                urlApi = window.top.URL;
            }
        } catch (_err) {
            doc = document;
            urlApi = window.URL || URL;
        }
        return { doc, urlApi };
    }

    function setFcoRecordingsStatus(message, isError) {
        state.fcoRecStatusMsg = message || "";
        state.fcoRecStatusIsError = Boolean(isError && message);
        const el = dom["fco-recordings-status"];
        if (!el) {
            return;
        }
        if (!state.fcoRecStatusMsg) {
            el.hidden = true;
            el.textContent = "";
            el.classList.remove("is-error");
            return;
        }
        el.hidden = false;
        el.textContent = state.fcoRecStatusMsg;
        el.classList.toggle("is-error", state.fcoRecStatusIsError);
    }

    function revokePreparedFcoRec(name) {
        const prev = state.fcoPreparedRecs[name];
        if (!prev) {
            return;
        }
        delete state.fcoPreparedRecs[name];
        if (prev.url && prev.urlApi && typeof prev.urlApi.revokeObjectURL === "function") {
            try {
                prev.urlApi.revokeObjectURL(prev.url);
            } catch (_err) {
                // ignore
            }
        }
    }

    function revokeAllPreparedFcoRecs() {
        for (const name of Object.keys(state.fcoPreparedRecs)) {
            revokePreparedFcoRec(name);
        }
    }

    function prunePreparedFcoRecs(items) {
        const byName = Object.create(null);
        for (const rec of items) {
            if (rec && rec.name) {
                byName[rec.name] = rec;
            }
        }
        for (const cachedName of Object.keys(state.fcoPreparedRecs)) {
            const current = byName[cachedName];
            const cached = state.fcoPreparedRecs[cachedName];
            if (!current || (cached && current.mtime_epoch_ms !== cached.mtimeMs)) {
                revokePreparedFcoRec(cachedName);
            }
        }
    }

    function triggerBlobDownload(blobUrl, name, targetDoc) {
        const doc = targetDoc || document;
        const host = doc.body || doc.documentElement;
        if (!host) {
            return false;
        }
        const a = doc.createElement("a");
        a.href = blobUrl;
        a.download = name;
        a.rel = "noopener";
        a.hidden = true;
        host.appendChild(a);
        a.click();
        // Keep anchor mounted long enough for WebKit/Chromium to hand off the download.
        window.setTimeout(() => {
            try {
                a.remove();
            } catch (_err) {
                // ignore
            }
        }, 15000);
        return true;
    }

    async function downloadFcoRecording(name) {
        if (!name || state.fcoDownloadingRec) {
            return;
        }
        state.fcoDownloadingRec = name;
        setFcoRecordingsStatus(`Fetching ${name}...`, false);
        const recItems = (state.status && state.status.fco && state.status.fco.wine && state.status.fco.wine.recordings) || [];
        renderFcoRecordings(
            recItems,
            hasAdminAccess(),
            state.busyAction || isJobRunning()
        );
        try {
            const chunks = [];
            let offset = 0;
            const chunkSize = 512 * 1024;
            let expectedMtime = null;
            for (const rec of recItems) {
                if (rec && rec.name === name) {
                    expectedMtime = rec.mtime_epoch_ms;
                    break;
                }
            }
            while (true) {
                const res = await runApi(
                    [
                        "fco-wine-read-recording",
                        "--name",
                        name,
                        "--offset",
                        String(offset),
                        "--length",
                        String(chunkSize),
                    ],
                    { requireAdmin: false }
                );
                if (res.data_base64) {
                    chunks.push(base64ToUint8Array(res.data_base64));
                }
                offset += Number(res.bytes_read || 0);
                if (res.eof || !res.bytes_read) {
                    break;
                }
            }
            const blob = new Blob(chunks, { type: "video/mp4" });
            const dlCtx = getPreferredDownloadContext();
            revokePreparedFcoRec(name);
            const url = dlCtx.urlApi.createObjectURL(blob);
            state.fcoPreparedRecs[name] = {
                url,
                urlApi: dlCtx.urlApi,
                doc: dlCtx.doc,
                sizeBytes: blob.size,
                mtimeMs: expectedMtime,
            };
            triggerBlobDownload(url, name, dlCtx.doc);
            setFcoRecordingsStatus(
                `Prepared ${name} (${H.formatBytes(blob.size)}). Click "Save MP4" below if your browser did not start saving automatically.`,
                false
            );
            showToast(`Ready to save ${name}`, "ok");
        } catch (err) {
            const msg = H.formatCockpitError(err);
            setFcoRecordingsStatus(`Failed to download ${name}: ${msg}`, true);
            showToast(`Failed to download ${name}: ${msg}`, "error");
        } finally {
            state.fcoDownloadingRec = "";
            if (state.status) {
                renderTabWine(state.status);
            }
        }
    }

    function confirmDeleteFcoRecording(name) {
        openConfirmModal(
            "Delete Recording",
            `Delete video recording "${name}" from wine/recordings/?`,
            "Delete",
            () => {
                runMutatingAction("Delete Recording", ["fco-wine-delete-recording", "--name", name], (payload) => {
                    revokePreparedFcoRec(name);
                    setFcoRecordingsStatus("", false);
                    showToast(payload.message || `Deleted ${name}.`, "ok");
                });
            },
            true
        );
    }

    function renderFcoRecordings(recordings, canEdit, busy) {
        const listEl = dom["fco-recordings-list"];
        const countEl = dom["fco-recordings-count"];
        if (!listEl) {
            return;
        }
        const items = Array.isArray(recordings) ? recordings : [];
        prunePreparedFcoRecs(items);
        setFcoRecordingsStatus(state.fcoRecStatusMsg, state.fcoRecStatusIsError);
        if (countEl) {
            countEl.textContent = `${items.length} video${items.length === 1 ? "" : "s"}`;
        }
        if (!items.length) {
            const empty = document.createElement("span");
            empty.className = "muted";
            empty.textContent = "No recordings yet.";
            listEl.replaceChildren(empty);
            return;
        }
        const nowMs = (state.status && state.status.generated_at_epoch_ms) || Date.now();
        const rows = items.map((rec) => {
            const row = document.createElement("div");
            row.className = "fco-recording-row";

            const meta = document.createElement("div");
            meta.className = "fco-recording-meta";
            const title = document.createElement("strong");
            title.textContent = rec.name;
            meta.appendChild(title);
            const sub = document.createElement("span");
            sub.className = "helper-text";
            sub.textContent = `${H.formatBytes(rec.size_bytes)} · ${H.formatRelativeTime(rec.mtime_epoch_ms, nowMs)}`;
            meta.appendChild(sub);
            row.appendChild(meta);

            const btns = document.createElement("div");
            btns.className = "btn-row";
            const prepared = state.fcoPreparedRecs[rec.name];
            if (prepared && prepared.url && state.fcoDownloadingRec !== rec.name) {
                const saveLink = document.createElement("a");
                saveLink.className = "btn btn-xs btn-primary";
                saveLink.href = prepared.url;
                saveLink.download = rec.name;
                saveLink.rel = "noopener";
                saveLink.textContent = "Save MP4";
                saveLink.addEventListener("click", (ev) => {
                    if (prepared.doc && prepared.doc !== document) {
                        ev.preventDefault();
                        triggerBlobDownload(prepared.url, rec.name, prepared.doc);
                    }
                });
                btns.appendChild(saveLink);
            } else {
                const dlBtn = document.createElement("button");
                dlBtn.type = "button";
                dlBtn.className = "btn btn-xs btn-secondary";
                dlBtn.textContent = state.fcoDownloadingRec === rec.name ? "Fetching..." : "Download MP4";
                dlBtn.disabled = Boolean(state.fcoDownloadingRec);
                dlBtn.addEventListener("click", () => {
                    downloadFcoRecording(rec.name);
                });
                btns.appendChild(dlBtn);
            }

            const delBtn = document.createElement("button");
            delBtn.type = "button";
            delBtn.className = "btn btn-xs btn-ghost";
            delBtn.textContent = "Delete";
            delBtn.disabled = !canEdit || busy;
            delBtn.addEventListener("click", () => {
                confirmDeleteFcoRecording(rec.name);
            });
            btns.appendChild(delBtn);

            row.appendChild(btns);
            return row;
        });
        listEl.replaceChildren(...rows);
    }

    function renderFcoWineCard(st, canEdit, busy) {
        if (!dom["fco-wine-card"]) {
            return;
        }
        const fco = st.fco || {};
        const wine = fco.wine || {};
        const tools = wine.tools || {};
        const sysInfo = st.system || {};

        setPill(
            dom["fco-backend-badge"],
            wine.deps_ready ? "Wine (Legacy · Ready)" : "Wine (Legacy · Setup Needed)",
            wine.deps_ready ? "warn" : "neutral"
        );

        const sig = `${wine.runtime || "auto"}|${wine.region || "VN"}|${Boolean(wine.record_video)}`;
        if (!state.fcoBackendDirty && state.fcoBackendSignature !== sig) {
            state.fcoBackendSignature = sig;
            dom["fco-wine-runtime"].value = wine.runtime || "auto";
            dom["fco-wine-region"].value = wine.region || "VN";
            dom["fco-wine-record-video"].checked = Boolean(wine.record_video);
        }
        if (dom["fco-wine-details"]) {
            dom["fco-wine-details"].hidden = false;
        }

        dom["fco-wine-runtime"].disabled = !canEdit || busy;
        dom["fco-wine-region"].disabled = !canEdit || busy;
        dom["fco-wine-record-video"].disabled = !canEdit || busy;
        dom["btn-fco-backend-save"].disabled = !canEdit || busy;
        if (dom["btn-wine-run-update"]) {
            dom["btn-wine-run-update"].disabled = !canEdit || busy || !wine.deps_ready;
        }
        if (dom["btn-wine-dry-run"]) {
            dom["btn-wine-dry-run"].disabled = !canEdit || busy;
        }

        setPill(
            dom["fco-wine-deps-badge"],
            wine.deps_ready ? "Tools: Ready" : "Tools: Missing",
            wine.deps_ready ? "ok" : "warn"
        );
        setPill(
            dom["fco-wine-garena-badge"],
            wine.garena_installed ? "Garena: Installed" : "Garena: Not Setup",
            wine.garena_installed ? "ok" : "warn"
        );
        setPill(
            dom["fco-wine-gxx-badge"],
            wine.gxxupdate_found ? "gxxupdate: Found" : "gxxupdate: Missing",
            wine.gxxupdate_found ? "ok" : "neutral"
        );
        setPill(
            dom["fco-wine-pdata-badge"],
            wine.pdata_exists ? "Metadata: Ready" : "Metadata: Empty",
            wine.pdata_exists ? "ok" : "neutral"
        );

        const sess = wine.session || null;
        const sessActive = Boolean(sess && sess.active);
        const jobModel = H.buildJobProgressModel(st.active_job, st.job_progress);
        const setupJobActive = Boolean(jobModel.active && jobModel.action === "fco-wine-setup");
        const fcoJobActive = Boolean(jobModel.active && jobModel.phase === "fco");

        if (sessActive) {
            setPill(
                dom["fco-wine-session-badge"],
                `Session: ${sess.mode === "setup" ? "Setup Desktop" : "Updating"} (${sess.display || ":99"})`,
                "info"
            );
        } else {
            setPill(dom["fco-wine-session-badge"], "Session: Idle", "neutral");
        }

        dom["fco-wine-prefix-text"].textContent =
            `Prefix: ${wine.prefix || "-"} (${wine.prefix_exists ? "exists" : "not initialized yet"})`;

        const toolMarks = [
            `Xvfb:${tools.xvfb ? "ok" : "miss"}`,
            `xdotool:${tools.xdotool ? "ok" : "miss"}`,
            `tesseract:${tools.tesseract ? "ok" : "miss"}`,
            `x11vnc:${tools.x11vnc ? "ok" : "miss"}`,
            `noVNC:${tools.novnc ? "ok" : "opt"}`,
            `ffmpeg:${tools.ffmpeg ? "ok" : "miss"}`,
            `umu:${tools.umu ? "ok" : "no"}`,
            `wine:${tools.wine ? "ok" : "no"}`,
        ];
        dom["fco-wine-tools-text"].textContent = wine.deps_ready
            ? `Dependencies: ${toolMarks.join(" · ")}`
            : `Run 'sudo ./wine/install_wine_deps.sh' then './wine/setup_wine.sh' on NAS — ${toolMarks.join(" · ")}`;

        dom["btn-fco-wine-setup"].disabled = !canEdit || busy || !wine.deps_ready;
        dom["btn-fco-wine-import"].disabled = !canEdit || busy || !wine.runtime_ready;
        dom["btn-fco-wine-stop-setup"].hidden = !setupJobActive;
        dom["btn-fco-wine-stop-setup"].disabled = !canEdit || !setupJobActive || Boolean(jobModel.cancelling);

        const sshUser = sysInfo.run_as_user || "nasuser";
        const hostName = window.location.hostname || "nas-host";
        const vncPort = (sessActive && sess.vnc_port) ? sess.vnc_port : (wine.vnc_port || 5999);
        const novncPort = (sessActive && sess.novnc_port) ? sess.novnc_port : (wine.novnc_port || 6080);
        const sshVncCmd = `ssh -N -L ${vncPort}:127.0.0.1:${vncPort} ${sshUser}@${hostName}`;
        state.fcoSshTunnelText = sshVncCmd;

        if (sessActive) {
            const modeDesc = sess.vnc_viewonly ? "view-only" : "interactive";
            const lines = [
                `Active display: ${sess.display || ":99"} (${modeDesc})`,
                `1) VNC tunnel:    ${sshVncCmd}`,
                `   Then connect your VNC client (TigerVNC / Remmina) to: 127.0.0.1:${vncPort}`,
            ];
            if (sess.novnc_port) {
                lines.push(`2) Browser noVNC: ssh -N -L ${novncPort}:127.0.0.1:${novncPort} ${sshUser}@${hostName}`);
                lines.push(`   Then open: http://127.0.0.1:${novncPort}/vnc.html?autoconnect=1&resize=scale`);
            }
            dom["fco-wine-connect-info"].textContent = lines.join("\n");
        } else {
            dom["fco-wine-connect-info"].textContent =
                `Idle. When Setup / Login or Wine Update is running:\n` +
                `VNC SSH tunnel: ${sshVncCmd}\n` +
                `Then connect a VNC viewer to 127.0.0.1:${vncPort}` +
                (tools.novnc ? ` (or noVNC tunnel port ${novncPort})` : "") +
                ".";
        }

        renderFcoRecordings(wine.recordings, canEdit, busy);

        if (
            state.activeTab === "wine" &&
            (sessActive || fcoJobActive || (wine.live_frame_exists && wine.live_frame_mtime_ms !== state.fcoLiveLastMtimeMs))
        ) {
            if (!state.fcoLiveLoading) {
                loadFcoLiveFrame({ quiet: true });
            }
        }
    }

    function renderTabWine(st) {
        if (!st) {
            return;
        }
        const canEdit = hasAdminAccess();
        renderMasterIscsiControls(st);
        const busy = state.busyAction || isJobRunning() || state.gamesScanning;
        renderFcoWineCard(st, canEdit, busy);

        const wine = (st.fco && st.fco.wine) || {};
        const logs = Array.isArray(wine.logs) ? wine.logs : [];
        const fileSelect = dom["wine-log-file-select"];
        if (fileSelect) {
            const prevChoice = fileSelect.value;
            if (!logs.length) {
                const opt = document.createElement("option");
                opt.value = "";
                opt.textContent = "(no archived wine logs)";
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
        }
        if (dom["wine-log-file-wrap"] && dom["wine-log-source"]) {
            dom["wine-log-file-wrap"].hidden = dom["wine-log-source"].value !== "file";
        }
    }

    function renderTabVm(st) {
        if (!st) {
            return;
        }
        const canEdit = hasAdminAccess();
        renderMasterIscsiControls(st);
        const busy = state.busyAction || isJobRunning() || state.gamesScanning;
        const m = st.master || {};
        const vm = st.vm || {};
        const vmState = vm.state || m.vm_state || "UNKNOWN";
        const vmAbsent = ["NOT_FOUND", "NOT_INSTALLED", "NOT_CONFIGURED"].includes(vmState);
        const vmVariant = vmState === "STOPPED"
            ? "ok"
            : vmState === "RUNNING"
              ? "info"
              : vmAbsent
                ? "neutral"
                : "warn";

        setPill(dom["vm-state-badge"], vmState, vmVariant);
        dom["vm-name-text"].textContent = vm.name || m.vm_name || "tiny10";
        dom["vm-host-mount-text"].textContent = m.host_mounted
            ? `MOUNTED (${m.mount_dir || "/mnt/game_master"})`
            : "Unmounted";
        dom["vm-safety-detail"].textContent = m.detail || "-";

        dom["btn-vm-start"].disabled = !canEdit || busy || vmState === "RUNNING" || vmAbsent;
        dom["btn-vm-stop"].disabled = !canEdit || busy || vmState === "STOPPED" || vmAbsent;
        dom["btn-vm-force-stop"].disabled = !canEdit || busy || vmState === "STOPPED" || vmAbsent;
        dom["btn-vm-update-all"].disabled = !canEdit || busy;
        dom["btn-vm-dry-run"].disabled = !canEdit || busy;

        const allowLegacy = Boolean(vm.allow_legacy_update);
        if (dom["vm-allow-legacy-update"]) {
            dom["vm-allow-legacy-update"].checked = allowLegacy;
            dom["vm-allow-legacy-update"].disabled = !canEdit || state.busyAction;
        }
        if (dom["vm-legacy-updates-section"]) {
            dom["vm-legacy-updates-section"].hidden = !allowLegacy;
        }
        if (dom["vm-legacy-timer-warn-pill"]) {
            const vmTimerInfo = st.schedule && st.schedule.targets && st.schedule.targets.vm;
            const vmTimerUnit = vmTimerInfo && st.units && st.units[vmTimerInfo.timer_unit];
            const timerEnabled = Boolean(vmTimerUnit && vmTimerUnit.installed && vmTimerUnit.enabled);
            dom["vm-legacy-timer-warn-pill"].hidden = !(timerEnabled && !allowLegacy);
        }

        renderVmScheduleCard(st);
        renderVmGamesTable(st, canEdit, busy);

        const logs = Array.isArray(vm.vm_logs) ? vm.vm_logs : (Array.isArray(vm.logs) ? vm.logs : []);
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
        if (!st) {
            return;
        }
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
        setPill(dom["garena-iscsi-badge"], `iSCSI: ${badgeText}`, badgeVariant);
        setPill(dom["vm-iscsi-badge"], badgeText, badgeVariant);

        const aclMode = String(iscsi.acl_mode || "").toLowerCase();
        const initiatorIqns = Array.isArray(iscsi.initiator_iqns) ? iscsi.initiator_iqns : [];
        let aclSuffix = "";
        if (aclMode === "static") {
            aclSuffix = initiatorIqns.length
                ? ` · Initiator: ${initiatorIqns.join(", ")}`
                : " · ACL: Static (none)";
        } else if (aclMode === "demo") {
            aclSuffix = " · ACL: Open (demo)";
        }

        let targetLine = "No saved LIO target backup";
        if (exposed) {
            const targetDesc = liveTargets.length
                ? liveTargets.join(", ")
                : (liveBackstores.join(", ") || "LIO backstore active");
            targetLine = activeSessions.length
                ? `Target: ${targetDesc}${aclSuffix} · Session: ${activeSessions.join("; ")}`
                : `Target: ${targetDesc}${aclSuffix}`;
        } else if (iscsi.has_saved_backup) {
            const savedDesc = savedTargets.length
                ? savedTargets.join(", ")
                : (savedBackstores.join(", ") || "Saved backup ready");
            targetLine = `Saved target: ${savedDesc}${aclSuffix}`;
        }
        dom["master-iscsi-target"].textContent = targetLine;
        dom["vm-iscsi-target"].textContent = targetLine;
        if (dom["btn-master-edit-iqn"]) {
            const masterTargets = exposed ? liveTargets : savedTargets;
            dom["btn-master-edit-iqn"].disabled =
                !canEdit || busy || (!exposed && !iscsi.has_saved_backup) || masterTargets.length === 0;
            dom["btn-master-edit-iqn"].dataset.tip = masterTargets.length
                ? `Rename the iSCSI target IQN address used to connect to ${m.vg}/${m.lv}.`
                : "No live or saved LIO iSCSI target is configured for the master drive yet.";
        }
        if (dom["btn-master-edit-initiator"]) {
            const masterTargets = exposed ? liveTargets : savedTargets;
            dom["btn-master-edit-initiator"].disabled =
                !canEdit || busy || (!exposed && !iscsi.has_saved_backup) || masterTargets.length === 0;
            dom["btn-master-edit-initiator"].dataset.tip = masterTargets.length
                ? (aclMode === "static" && initiatorIqns.length
                    ? `Change allowed iSCSI initiator IQN(s) for ${m.vg}/${m.lv}.\nCurrent: ${initiatorIqns.join(", ")}`
                    : `Change allowed iSCSI initiator IQN(s) or ACL mode for ${m.vg}/${m.lv}.\nCurrent: ${aclMode === "demo" ? "Open (demo)" : "Unconfigured"}`)
                : "No live or saved LIO iSCSI target is configured for the master drive yet.";
        }
        if (dom["btn-master-setup-iscsi"]) {
            const needsMasterSetup = !exposed && !iscsi.has_saved_backup;
            dom["btn-master-setup-iscsi"].hidden = !needsMasterSetup;
            dom["btn-master-setup-iscsi"].disabled = !canEdit || busy || !m.exists;
            dom["btn-master-setup-iscsi"].dataset.tip = m.exists
                ? `Create an LIO iSCSI backstore and target for ${m.vg}/${m.lv} and save its backup config.`
                : `Create ${m.vg}/${m.lv} on the Storage tab first.`;
        }

        let disabled = false;
        let reason = "";
        if (!canEdit) {
            disabled = true;
            reason = "Turn on Administrative Access in Cockpit to change master iSCSI export.";
        } else if (busy) {
            disabled = true;
            reason = "Wait for the current task to finish before changing master iSCSI export.";
        } else if (exposed && !iscsi.can_unexpose) {
            disabled = true;
            reason = "Disconnect the active PC iSCSI session before turning off master export.";
        } else if (!exposed && !iscsi.can_expose) {
            disabled = true;
            reason = "No saved LIO target backup found yet. Click 'Setup iSCSI...' first.";
        } else if (!exposed && !m.quiescent) {
            disabled = true;
            reason = m.detail || "Master drive must be idle (quiescent) before exposing over iSCSI.";
        } else {
            reason = exposed
                ? "Unexpose the master drive from iSCSI and save its config so scheduled updates and the Windows VM can run safely."
                : "Temporarily share the master drive over iSCSI so a Windows PC can connect to install or repair games manually.";
        }

        for (const toggleEl of [
            dom["toggle-master-expose"],
            dom["steam-toggle-master-expose"],
            dom["hoyo-toggle-master-expose"],
            dom["garena-toggle-master-expose"],
            dom["vm-toggle-master-expose"],
        ]) {
            toggleEl.checked = exposed;
            toggleEl.disabled = disabled;
            if (toggleEl.parentElement) {
                toggleEl.parentElement.dataset.tip = reason;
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
        renderMasterIscsiControls(st);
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
            note = "Export paused — switch OFF to restore";
        } else if (!maint.can_mount && maint.reason) {
            note = maint.reason;
        }
        dom["master-maintenance-target"].textContent = note || "-";

        const reason = active
            ? `Unmount the master drive from ${maint.mount_dir || "the host"} and automatically restore its previous iSCSI state.`
            : maint.reason || "Mount the master drive directly on this Linux NAS so you can inspect or edit files locally via SSH or Cockpit Files.";
        if (cb.parentElement) {
            cb.parentElement.dataset.tip = !canEdit
                ? "Turn on Administrative Access in Cockpit to toggle the host maintenance mount."
                : reason;
        }
    }

    function renderSteamInstalledTable(canEdit, busy) {
        const tbody = dom["steam-installed-tbody"];
        const apps = state.steamGames || [];
        const st = state.status || {};
        const jobModel = H.buildJobProgressModel(st.active_job, st.job_progress);
        const queueModel = H.buildInstallQueueModel(st.install_queue);
        const existingIds = new Set(apps.map((a) => String(a.appid)));
        const syntheticPending = [];
        const syntheticSeen = new Set();
        const pushSyntheticSteam = (aid, displayName) => {
            if (!aid || existingIds.has(aid) || syntheticSeen.has(aid)) {
                return;
            }
            syntheticSeen.add(aid);
            syntheticPending.push({
                appid: aid,
                name: displayName || `App ${aid}`,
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
        };
        if (
            jobModel.active &&
            jobModel.targetType === "steam" &&
            jobModel.action === "install-steam"
        ) {
            for (const aid of jobModel.targetIds) {
                pushSyntheticSteam(
                    aid,
                    jobModel.targetIds.length === 1 ? jobModel.targetName : ""
                );
            }
        }
        for (const qItem of queueModel.pendingItems) {
            if (qItem.target_type === "steam" && qItem.kind === "install-steam") {
                const qIds = String(qItem.target_id || "")
                    .split(",")
                    .map((s) => s.trim())
                    .filter(Boolean);
                for (const aid of qIds) {
                    pushSyntheticSteam(
                        aid,
                        qIds.length === 1 ? qItem.target_name : ""
                    );
                }
            }
        }
        const displayApps = [...syntheticPending, ...apps];
        dom["steam-count-badge"].textContent = `${apps.length} game${apps.length === 1 ? "" : "s"}`;

        for (const id of Array.from(state.steamInstalledSelected)) {
            if (!existingIds.has(id) || id === "228980") {
                state.steamInstalledSelected.delete(id);
            }
        }

        if (!state.gamesScannedOnce && !syntheticPending.length) {
            const tr = document.createElement("tr");
            const td = document.createElement("td");
            td.colSpan = 5;
            td.className = "empty-cell";
            td.textContent = state.gamesScanning
                ? "Scanning SteamLibrary on master volume..."
                : "Click \"Scan\" to inspect SteamLibrary.";
            tr.replaceChildren(td);
            tbody.replaceChildren(tr);
            syncBatchActionBars(canEdit, busy);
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
            syncBatchActionBars(canEdit, busy);
            return;
        }

        const queueDisabled = !canEdit || state.busyAction || state.gamesScanning;
        const selectableIds = [];
        const rows = displayApps.map((app) => {
            const tr = document.createElement("tr");
            const rowState = H.classifySteamRowState(app, jobModel, queueModel);
            const queuedItem = rowState === "queued"
                ? H.findQueueItemForSteam(app.appid, queueModel)
                : null;
            if (rowState === "installing") {
                tr.className = "row-installing";
            } else if (rowState === "cancelling") {
                tr.className = "row-cancelling";
            } else if (rowState === "queued") {
                tr.className = "row-queued";
            } else if (rowState === "incomplete") {
                tr.className = "row-incomplete";
            }

            const appIdStr = String(app.appid);
            const gameName = app.name || `App ${appIdStr}`;
            const canSelect = (
                !app._syntheticPending &&
                appIdStr !== "228980" &&
                rowState !== "installing" &&
                rowState !== "cancelling" &&
                rowState !== "queued"
            );
            if (canSelect) {
                selectableIds.push(appIdStr);
            }
            const tdSel = document.createElement("td");
            tdSel.className = "col-select";
            const selCb = document.createElement("input");
            selCb.type = "checkbox";
            selCb.checked = canSelect && state.steamInstalledSelected.has(appIdStr);
            selCb.disabled = !canSelect || queueDisabled;
            selCb.setAttribute("aria-label", `Select Steam game ${gameName}`);
            selCb.addEventListener("change", () => {
                if (selCb.checked) {
                    state.steamInstalledSelected.add(appIdStr);
                } else {
                    state.steamInstalledSelected.delete(appIdStr);
                }
                syncBatchActionBars(canEdit, busy);
            });
            tdSel.appendChild(selCb);
            tr.appendChild(tdSel);

            const tdName = document.createElement("td");
            const titleRow = document.createElement("div");
            titleRow.className = "game-cell-title";
            const nameStrong = document.createElement("strong");
            nameStrong.textContent = gameName;
            titleRow.appendChild(nameStrong);

            const codeId = document.createElement("code");
            codeId.className = "game-cell-id";
            codeId.textContent = appIdStr;
            codeId.dataset.tip = `Steam AppID ${appIdStr}\n\nUnique numeric Steam Store identifier for ${gameName}.`;
            titleRow.appendChild(codeId);

            if (rowState === "installing" || rowState === "cancelling") {
                titleRow.appendChild(
                    createPill(
                        rowState === "cancelling" ? "Cancelling..." : `${jobModel.stageLabel}...`,
                        rowState === "cancelling" ? "warn" : "info"
                    )
                );
            } else if (rowState === "queued") {
                titleRow.appendChild(
                    createPill(
                        queuedItem && queuedItem.position ? `Queued #${queuedItem.position}` : "Queued",
                        "info"
                    )
                );
            } else if (rowState === "incomplete") {
                const incPill = createPill(
                    !app.clean_state && app.state_flags ? `Incomplete (${app.state_flags})` : "Incomplete",
                    "warn"
                );
                incPill.dataset.tip = `Incomplete Installation\n\nSteam reports that ${gameName} did not finish downloading or verifying cleanly. Click Repair to resume downloading and verify all files.`;
                titleRow.appendChild(incPill);
            }
            tdName.appendChild(titleRow);

            if (app.installdir) {
                const folderDiv = document.createElement("div");
                folderDiv.className = "game-cell-sub";
                folderDiv.textContent = `common/${app.installdir}`;
                folderDiv.dataset.tip = `Installation Folder\n\nStored at SteamLibrary/steamapps/common/${app.installdir} on the master game drive.`;
                tdName.appendChild(folderDiv);
            }
            if (rowState === "installing" || rowState === "cancelling") {
                tdName.appendChild(buildInlineJobProgressEl(jobModel));
            } else if (rowState === "incomplete" && app.incomplete_reason) {
                const reasonDiv = document.createElement("div");
                reasonDiv.className = "game-cell-sub";
                reasonDiv.textContent = app.incomplete_reason;
                tdName.appendChild(reasonDiv);
            }
            tr.appendChild(tdName);

            const tdBuild = document.createElement("td");
            const branchLine = document.createElement("div");
            branchLine.className = "branch-cell-main";
            const branchName = app.branch || "public";
            const buildNum = app.local_buildid || "0";
            branchLine.textContent = `${branchName} · build ${buildNum}`;
            branchLine.dataset.tip = `Installed Steam Build\n\nRelease branch: ${branchName}\nBuild ID: ${buildNum}\n\nSteam updates compare this local Build ID against Steam's latest manifest to know when a new patch is available.`;
            tdBuild.appendChild(branchLine);
            if (app.language) {
                const langDiv = document.createElement("div");
                langDiv.className = "game-cell-sub";
                langDiv.textContent = `Language: ${app.language}`;
                tdBuild.appendChild(langDiv);
            }
            if (Array.isArray(app.dlcs) && app.dlcs.length > 0) {
                const dlcDiv = document.createElement("div");
                dlcDiv.className = "game-cell-sub";
                dlcDiv.textContent = `DLCs: ${app.dlcs.join(", ")}`;
                tdBuild.appendChild(dlcDiv);
            }
            tr.appendChild(tdBuild);

            const tdSize = document.createElement("td");
            tdSize.className = "size-cell";
            const sizeLabel = app.size_on_disk > 0 ? H.formatBytes(app.size_on_disk) : "-";
            tdSize.textContent = sizeLabel;
            if (app.size_on_disk > 0) {
                tdSize.dataset.tip = `Disk Space Used\n\n${gameName} currently uses ${sizeLabel} on the shared master game drive (thin PC clones share these blocks without duplicating them).`;
            }
            tr.appendChild(tdSize);

            const tdAct = document.createElement("td");
            tdAct.className = "col-actions";
            const disabledReason = !canEdit
                ? "Administrative Access Required\n\nTurn on Administrative Access in the top Cockpit bar to modify, validate, or remove games."
                : state.gamesScanning
                    ? "Library Scan In Progress\n\nWait for the current master-drive scan to finish before running game changes."
                    : "Another Action Is Busy\n\nPlease wait a moment for the active operation to complete.";

            const primaryActions = [];
            const overflowItems = [];

            if (rowState === "installing" || rowState === "cancelling") {
                primaryActions.push(createCancelJobButton(jobModel, canEdit));
            } else if (rowState === "queued" && queuedItem) {
                primaryActions.push(createDequeueButton(queuedItem, canEdit, "Dequeue"));
            }

            if (!app._syntheticPending) {
                const openDlcs = () => openSteamDlcModal({
                    appid: app.appid,
                    name: app.name,
                    branch: branchName,
                    installed: true,
                    installedDlcs: Array.isArray(app.dlcs) ? app.dlcs : [],
                });
                const openModify = () => openSteamModifyModal(app);
                const runValidate = () => confirmInstallSteam(
                    app.appid,
                    branchName,
                    true,
                    app.name,
                    "",
                    app.language || ""
                );
                const runRemove = () => confirmUninstallSteam(app);

                const modifyTip = queueDisabled
                    ? disabledReason
                    : `Modify Installation Settings\n\nSwitch release or beta branches, choose a depot language pack, add extra DLC AppIDs, or re-verify files for ${gameName} (AppID ${appIdStr}).`;
                const dlcsTip = `Browse & Install Free DLCs\n\nChecks Steam for downloadable add-ons, expansions, language packs, and free texture packs for ${gameName} (AppID ${appIdStr}) so you can install them onto the master drive.`;
                const validateTip = queueDisabled
                    ? disabledReason
                    : `Validate & Repair Game Files\n\nRuns SteamCMD with --validate to verify every file of ${gameName} (AppID ${appIdStr}) against Steam's checksums and re-download any missing or corrupted files.`;
                const removeTip = queueDisabled
                    ? disabledReason
                    : `Uninstall Game From Master Drive\n\nPermanently deletes ${gameName} (AppID ${appIdStr}) and its Steam manifest from the master drive to reclaim storage space. Connected PCs stay unaffected until their clones refresh.`;

                if (rowState === "incomplete") {
                    primaryActions.push({
                        label: "Repair",
                        variant: "primary",
                        disabled: queueDisabled,
                        tip: queueDisabled
                            ? disabledReason
                            : `Resume & Repair Installation\n\nResumes the incomplete download for ${gameName} (AppID ${appIdStr}) and verifies all game files with SteamCMD --validate.`,
                        onClick: runValidate,
                    });
                    overflowItems.push({
                        label: "Modify Settings",
                        desc: "Change branch, beta build, language, or extra DLCs",
                        disabled: queueDisabled,
                        tip: modifyTip,
                        onClick: openModify,
                    });
                    overflowItems.push({
                        label: "Free DLCs",
                        desc: "Browse and install free add-ons for this game",
                        tip: dlcsTip,
                        onClick: openDlcs,
                    });
                } else {
                    if (primaryActions.length === 0) {
                        primaryActions.push({
                            label: "Modify",
                            variant: "secondary",
                            disabled: queueDisabled,
                            tip: modifyTip,
                            onClick: openModify,
                        });
                    } else {
                        overflowItems.push({
                            label: "Modify Settings",
                            desc: "Change branch, beta build, language, or extra DLCs",
                            disabled: queueDisabled,
                            tip: modifyTip,
                            onClick: openModify,
                        });
                    }
                    overflowItems.push({
                        label: "Free DLCs",
                        desc: "Browse and install free add-ons for this game",
                        tip: dlcsTip,
                        onClick: openDlcs,
                    });
                    overflowItems.push({
                        label: "Validate Files",
                        desc: "Verify hashes and repair missing or damaged files",
                        disabled: queueDisabled,
                        tip: validateTip,
                        onClick: runValidate,
                    });
                }

                overflowItems.push({
                    label: "Remove Game",
                    desc: "Uninstall from master drive to free disk space",
                    variant: "danger",
                    separatorBefore: true,
                    disabled: queueDisabled,
                    tip: removeTip,
                    onClick: runRemove,
                });
            }

            tdAct.appendChild(
                createRowActions(primaryActions, overflowItems, {
                    ariaLabel: `More actions for ${gameName}`,
                    tip: `More Actions for ${gameName}\n\nOpen options to browse Free DLCs, validate/repair files, or uninstall this game.`,
                })
            );
            tr.appendChild(tdAct);
            return tr;
        });

        tbody.replaceChildren(...rows);
    }

    function renderSteamBrowseTable(canEdit, busy) {
        const tbody = dom["steam-browse-tbody"];
        const items = state.steamBrowseItems || [];
        const queueDisabled = !canEdit || state.busyAction || state.gamesScanning;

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
            td.colSpan = 6;
            td.className = "empty-cell";
            td.textContent = msg;
            tr.replaceChildren(td);
            tbody.replaceChildren(tr);
            dom["steam-browse-page-info"].textContent = "Showing 0 results";
            dom["btn-steam-browse-prev"].disabled = true;
            dom["btn-steam-browse-next"].disabled = true;
            syncBatchActionBars(canEdit, busy);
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
        const queueModel = H.buildInstallQueueModel(st.install_queue);
        const rows = items.map((item) => {
            const appid = String(item.appid);
            const installedApp = installedById.get(appid) || null;
            const rowState = H.classifySteamRowState(
                installedApp || { appid, incomplete: false, clean_state: true },
                jobModel,
                queueModel
            );
            const queuedItem = rowState === "queued"
                ? H.findQueueItemForSteam(appid, queueModel)
                : null;
            const tr = document.createElement("tr");
            if (rowState === "installing") {
                tr.className = "row-installing";
            } else if (rowState === "cancelling") {
                tr.className = "row-cancelling";
            } else if (rowState === "queued") {
                tr.className = "row-queued";
            } else if (rowState === "incomplete") {
                tr.className = "row-incomplete";
            }

            const canSelectBrowse = rowState !== "installing" && rowState !== "cancelling" && rowState !== "queued";
            const tdSel = document.createElement("td");
            tdSel.className = "col-select";
            const selCb = document.createElement("input");
            selCb.type = "checkbox";
            selCb.checked = canSelectBrowse && state.steamBrowseSelected.has(appid);
            selCb.disabled = !canSelectBrowse || queueDisabled;
            selCb.setAttribute("aria-label", `Select ${item.name || `App ${appid}`} for batch install`);
            selCb.addEventListener("change", () => {
                if (selCb.checked) {
                    state.steamBrowseSelected.set(appid, { appid, name: item.name || `App ${appid}` });
                } else {
                    state.steamBrowseSelected.delete(appid);
                }
                syncBatchActionBars(canEdit, busy);
            });
            tdSel.appendChild(selCb);
            tr.appendChild(tdSel);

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
            } else if (rowState === "queued") {
                titleRow.appendChild(
                    createPill(
                        queuedItem && queuedItem.position ? `Queued #${queuedItem.position}` : "Queued",
                        "info"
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
            const itemName = item.name || `App ${appid}`;
            const primaryActions = [];
            const overflowItems = [];

            if (rowState === "installing" || rowState === "cancelling") {
                primaryActions.push(createCancelJobButton(jobModel, canEdit));
            } else if (rowState === "queued" && queuedItem) {
                primaryActions.push(createDequeueButton(queuedItem, canEdit, "Dequeue"));
            } else {
                const isIncomplete = rowState === "incomplete";
                const openMod = () => {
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
                };
                const runValidate = () => confirmInstallSteam(
                    appid,
                    installedApp.branch || "public",
                    true,
                    item.name,
                    "",
                    installedApp.language || ""
                );

                if (!installedApp) {
                    primaryActions.push({
                        label: "Install",
                        variant: "primary",
                        disabled: queueDisabled,
                        tip: `Install ${itemName} (AppID ${appid})\n\nOpens install options (release branch, depot language, extra DLCs, and file verification) to download this game onto your master drive.`,
                        onClick: openMod,
                    });
                } else if (isIncomplete) {
                    primaryActions.push({
                        label: "Repair",
                        variant: "primary",
                        disabled: queueDisabled,
                        tip: `Resume & Repair ${itemName}\n\nCompletes the unfinished download for ${itemName} (AppID ${appid}) and verifies all files with SteamCMD --validate.`,
                        onClick: runValidate,
                    });
                    overflowItems.push({
                        label: "Modify Settings",
                        desc: "Change branch, language depot, or extra DLCs",
                        disabled: queueDisabled,
                        tip: `Modify ${itemName}\n\nChange Steam release branch, language pack, or extra DLCs for ${itemName} (AppID ${appid}).`,
                        onClick: openMod,
                    });
                } else {
                    primaryActions.push({
                        label: "Modify",
                        variant: "secondary",
                        disabled: queueDisabled,
                        tip: `Modify ${itemName}\n\nSwitch branches, select depot language, or add DLCs for ${itemName} (AppID ${appid}).`,
                        onClick: openMod,
                    });
                    overflowItems.push({
                        label: "Validate Files",
                        desc: "Verify checksums and repair missing or damaged files",
                        disabled: queueDisabled,
                        tip: `Validate ${itemName}\n\nRuns SteamCMD --validate to verify every file of ${itemName} (AppID ${appid}) and repair anything missing or corrupted.`,
                        onClick: runValidate,
                    });
                }

                if (!installedApp) {
                    overflowItems.push({
                        label: "Branch / Build",
                        desc: "Pick a specific beta branch or depot language before installing",
                        disabled: queueDisabled,
                        tip: `Choose Branch or Language\n\nQueries available release/beta branches and language depots for ${itemName} (AppID ${appid}) before starting the download.`,
                        onClick: openMod,
                    });
                }
                overflowItems.push({
                    label: "Free DLCs",
                    desc: "Browse and install free add-ons for this title",
                    tip: `Browse DLCs for ${itemName}\n\nLooks up all free (and optionally paid) DLCs available for ${itemName} (AppID ${appid}) so you can install them together.`,
                    onClick: () => openSteamDlcModal({
                        appid,
                        name: item.name,
                        branch: installedApp ? (installedApp.branch || "public") : "public",
                        installed: Boolean(installedApp),
                        installedDlcs: installedApp && Array.isArray(installedApp.dlcs) ? installedApp.dlcs : [],
                    }),
                });
                overflowItems.push({
                    label: "Use in AppID Form",
                    desc: `Fill AppID ${appid} into the direct install form above`,
                    tip: `Copy AppID ${appid} to Form\n\nFills ${appid} into the Install by AppID form above and loads its available Steam branches so you can combine it with other AppIDs.`,
                    onClick: () => {
                        dom["steam-install-appid"].value = appid;
                        dom["steam-install-branch"].value = installedApp ? (installedApp.branch || "public") : "public";
                        loadDirectInstallBranches({ force: false, quiet: true });
                        dom["steam-install-appid"].focus();
                    },
                });
            }

            tdAct.appendChild(
                createRowActions(primaryActions, overflowItems, {
                    ariaLabel: `More actions for ${itemName}`,
                    tip: `More Actions for ${itemName}\n\nBrowse Free DLCs, choose branches, or fill this AppID into the manual install form.`,
                })
            );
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

    function formatHoyoActionBadge(game, rowState, jobModel, queuedItem) {
        if (rowState === "cancelling") {
            return createPill("Cancelling...", "warn");
        }
        if (rowState === "installing") {
            return createPill(`${(jobModel && jobModel.stageLabel) || "Installing"}...`, "info");
        }
        if (rowState === "queued") {
            return createPill(
                queuedItem && queuedItem.position ? `Queued #${queuedItem.position}` : "Queued",
                "info"
            );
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
        const queueModel = H.buildInstallQueueModel(st.install_queue);
        const synthetic = [];
        const syntheticHoyoSeen = new Set();
        const pushSyntheticHoyo = (bizId, displayName) => {
            if (!bizId) {
                return;
            }
            const probe = { biz: bizId, short_id: bizId.split("_")[0] };
            const normKey = bizId.toLowerCase();
            if (syntheticHoyoSeen.has(normKey)) {
                return;
            }
            const existsInCatalog = rawGames.some((g) => (
                String(g.biz || "").toLowerCase() === normKey ||
                String(g.short_id || "").toLowerCase() === normKey ||
                String(g.game_id || "").toLowerCase() === normKey
            ));
            if (existsInCatalog) {
                return;
            }
            syntheticHoyoSeen.add(normKey);
            synthetic.push({
                biz: probe.biz,
                name: displayName || probe.biz,
                region: "OSREL",
                installed: false,
                incomplete: true,
                local_version: "-",
                live_version: "-",
                audio_langs: [],
                supports_voice_packs: !normKey.startsWith("bh3"),
                _syntheticPending: true,
            });
        };
        if (jobModel.active && jobModel.targetType === "hoyo" && jobModel.targetId) {
            const existsInCatalog = rawGames.some((g) => H.isHoyoGameTargetedByJob(g, jobModel));
            if (!existsInCatalog) {
                pushSyntheticHoyo(jobModel.targetId, jobModel.targetName || jobModel.targetId);
            }
        }
        for (const qItem of queueModel.pendingItems) {
            if (qItem.target_type === "hoyo" && qItem.target_id) {
                const qIds = String(qItem.target_id || "")
                    .split(",")
                    .map((s) => s.trim())
                    .filter(Boolean);
                for (const bid of qIds) {
                    pushSyntheticHoyo(bid, qIds.length === 1 ? qItem.target_name : bid);
                }
            }
        }
        const games = [...synthetic, ...rawGames];
        const rawBizSet = new Set(rawGames.map((g) => String(g.biz || "")));
        if (rawGames.length > 0) {
            for (const b of Array.from(state.hoyoSelected)) {
                if (!rawBizSet.has(b)) {
                    state.hoyoSelected.delete(b);
                }
            }
        }
        if (!games.length) {
            const tr = document.createElement("tr");
            const td = document.createElement("td");
            td.colSpan = 6;
            td.className = "empty-cell";
            td.textContent = state.hoyoLoadingCatalog || state.gamesScanning
                ? "Loading HoYoPlay catalog..."
                : "Click \"Load Catalog\" or \"Scan Installed\" to view HoYoPlay titles.";
            tr.replaceChildren(td);
            tbody.replaceChildren(tr);
            syncBatchActionBars(canEdit, busy);
            return;
        }

        const queueDisabled = !canEdit || state.busyAction || state.gamesScanning;
        const rows = games.map((game) => {
            const tr = document.createElement("tr");
            const rowState = H.classifyHoyoRowState(game, jobModel, queueModel);
            const queuedItem = rowState === "queued"
                ? H.findQueueItemForHoyo(game, queueModel)
                : null;
            if (rowState === "installing") {
                tr.className = "row-installing";
            } else if (rowState === "cancelling") {
                tr.className = "row-cancelling";
            } else if (rowState === "queued") {
                tr.className = "row-queued";
            } else if (rowState === "incomplete") {
                tr.className = "row-incomplete";
            }

            const bizStr = String(game.biz || "");
            const canSelectHoyo = (
                !game._syntheticPending &&
                Boolean(bizStr) &&
                rowState !== "installing" &&
                rowState !== "cancelling" &&
                rowState !== "queued"
            );
            const tdSel = document.createElement("td");
            tdSel.className = "col-select";
            const selCb = document.createElement("input");
            selCb.type = "checkbox";
            selCb.checked = canSelectHoyo && state.hoyoSelected.has(bizStr);
            selCb.disabled = !canSelectHoyo || queueDisabled;
            selCb.setAttribute("aria-label", `Select HoYoPlay game ${game.name || bizStr}`);
            selCb.addEventListener("change", () => {
                if (selCb.checked) {
                    state.hoyoSelected.add(bizStr);
                } else {
                    state.hoyoSelected.delete(bizStr);
                }
                syncBatchActionBars(canEdit, busy);
            });
            tdSel.appendChild(selCb);
            tr.appendChild(tdSel);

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
            tdStatus.appendChild(formatHoyoActionBadge(game, rowState, jobModel, queuedItem));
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
            const hoyoName = game.name || game.biz;
            const primaryActions = [];
            const overflowItems = [];

            if (rowState === "installing" || rowState === "cancelling") {
                primaryActions.push(createCancelJobButton(jobModel, canEdit));
            } else if (rowState === "queued" && queuedItem) {
                primaryActions.push(createDequeueButton(queuedItem, canEdit, "Dequeue"));
            } else if (rowState === "incomplete") {
                primaryActions.push({
                    label: "Resume",
                    variant: "primary",
                    disabled: queueDisabled,
                    tip: `Resume Incomplete Install\n\nContinues downloading and verifying ${hoyoName} onto the master game drive via Sophon.`,
                    onClick: () => openHoyoInstallModal({
                        biz: game.biz,
                        name: game.name,
                        supportsVoicePacks: Boolean(game.supports_voice_packs),
                        installed: false,
                        existingLangs: game.audio_langs || [],
                    }),
                });
                overflowItems.push({
                    label: "Remove Game",
                    desc: "Delete partial files from the master drive",
                    variant: "danger",
                    disabled: queueDisabled,
                    tip: `Remove Incomplete Game\n\nDeletes all partial files for ${hoyoName} from the master game drive to reclaim storage space.`,
                    onClick: () => confirmUninstallHoyo(game),
                });
            } else if (game.installed) {
                if (game.supports_voice_packs) {
                    primaryActions.push({
                        label: "Voices",
                        variant: "secondary",
                        disabled: queueDisabled,
                        tip: `Manage Voice-Over Packs\n\nChoose additional voice languages (Japanese, English, Chinese, Korean) to install for ${hoyoName} on the master drive.`,
                        onClick: () => openHoyoInstallModal({
                            biz: game.biz,
                            name: game.name,
                            supportsVoicePacks: Boolean(game.supports_voice_packs),
                            installed: true,
                            existingLangs: game.audio_langs || [],
                        }),
                    });
                }
                overflowItems.push({
                    label: "Remove Game",
                    desc: "Uninstall from master drive to free disk space",
                    variant: "danger",
                    disabled: queueDisabled,
                    tip: `Uninstall ${hoyoName}\n\nPermanently deletes ${hoyoName} from hoyo/ on the master drive to free disk space. Active PCs stay unaffected until their clones refresh.`,
                    onClick: () => confirmUninstallHoyo(game),
                });
            } else {
                primaryActions.push({
                    label: "Install",
                    variant: "primary",
                    disabled: queueDisabled,
                    tip: `Install ${hoyoName}\n\nOpens the voice-pack picker and downloads ${hoyoName} onto the master drive using the fast native Sophon downloader.`,
                    onClick: () => openHoyoInstallModal({
                        biz: game.biz,
                        name: game.name,
                        supportsVoicePacks: Boolean(game.supports_voice_packs),
                        installed: false,
                        existingLangs: [],
                    }),
                });
            }

            tdAct.appendChild(
                createRowActions(primaryActions, overflowItems, {
                    ariaLabel: `More actions for ${hoyoName}`,
                    tip: `More Actions for ${hoyoName}\n\nOpen additional actions such as uninstalling this game from the master drive.`,
                })
            );
            tr.appendChild(tdAct);
            return tr;
        });

        tbody.replaceChildren(...rows);
    }

    function renderAglGamesTable(canEdit, busy) {
        const tbody = dom["agl-games-tbody"];
        const games = state.aglGames || [];
        const st = state.status || {};
        const jobModel = H.buildJobProgressModel(st.active_job, st.job_progress);
        if (!games.length) {
            const tr = document.createElement("tr");
            const td = document.createElement("td");
            td.colSpan = 5;
            td.className = "empty-cell";
            td.textContent = state.aglLoadingCatalog || state.aglScanning
                ? "Loading AGL catalog..."
                : "Click \"Load Catalog\" or \"Scan\" to view Anime Games Launcher games.";
            tr.replaceChildren(td);
            tbody.replaceChildren(tr);
            return;
        }
        const disabled = !canEdit || state.busyAction || state.aglScanning;
        const rows = games.map((game) => {
            const tr = document.createElement("tr");
            const gameId = String(game.id || game.name || "");
            const title = String(game.title || gameId);
            const targeted = Boolean(
                jobModel && jobModel.active &&
                jobModel.targetType === "agl" &&
                String(jobModel.targetId || "") === gameId
            );
            if (targeted) {
                tr.className = "row-installing";
            }

            const tdName = document.createElement("td");
            const strong = document.createElement("strong");
            strong.textContent = title;
            tdName.appendChild(strong);
            const sub = document.createElement("div");
            sub.className = "helper-text";
            const idCode = document.createElement("code");
            idCode.textContent = gameId;
            sub.appendChild(idCode);
            if (game.hoyo_managed) {
                sub.appendChild(document.createTextNode(" · HoYoPlay managed"));
            }
            tdName.appendChild(sub);
            if (targeted) {
                tdName.appendChild(buildInlineJobProgressEl(jobModel));
            }
            tr.appendChild(tdName);

            const tdPub = document.createElement("td");
            tdPub.textContent = game.publisher || game.developer || "-";
            tr.appendChild(tdPub);

            const tdEd = document.createElement("td");
            const editions = Array.isArray(game.editions) ? game.editions : [];
            if (editions.length) {
                const wrap = document.createElement("div");
                wrap.className = "pill-group";
                wrap.replaceChildren(...editions.map((ed) => createPill(String(ed), "neutral")));
                tdEd.appendChild(wrap);
            } else {
                tdEd.textContent = "-";
                tdEd.className = "muted";
            }
            tr.appendChild(tdEd);

            const tdStatus = document.createElement("td");
            if (game.hoyo_managed) {
                tdStatus.appendChild(createPill("HoYoPlay Tab", "info"));
            } else if (targeted) {
                tdStatus.appendChild(createPill(jobModel.cancelling ? "Cancelling" : "Installing", "info"));
            } else if (game.installed) {
                tdStatus.appendChild(createPill("Installed", "ok"));
            } else {
                tdStatus.appendChild(createPill("Available", "neutral"));
            }
            tr.appendChild(tdStatus);

            const tdAct = document.createElement("td");
            tdAct.className = "col-actions";
            const actionsWrap = document.createElement("div");
            actionsWrap.className = "btn-row";

            if (game.hoyo_managed) {
                const btn = document.createElement("button");
                btn.type = "button";
                btn.className = "btn btn-sm btn-primary";
                btn.textContent = "Install";
                btn.dataset.tip = `Install ${title}\n\nHoYoPlay titles are installed from the HoYoPlay tab. Clicking this button opens the HoYoPlay tab.`;
                btn.addEventListener("click", () => {
                    switchTab("hoyo", true);
                    showToast(`${title} is managed in the HoYoPlay tab. Use its Install button there.`, "info");
                });
                actionsWrap.appendChild(btn);
            } else {
                let edition = "";
                if (editions.length > 1) {
                    const select = document.createElement("select");
                    select.className = "form-control form-control-sm";
                    select.setAttribute("aria-label", `Edition for ${title}`);
                    select.dataset.tip = `Game Edition for ${title}\n\nChoose which AGL integration edition to install or update.`;
                    for (const ed of editions) {
                        const opt = document.createElement("option");
                        opt.value = String(ed);
                        opt.textContent = String(ed);
                        select.appendChild(opt);
                    }
                    edition = String(editions[0]);
                    select.addEventListener("change", () => {
                        edition = select.value;
                    });
                    actionsWrap.appendChild(select);
                }
                if (targeted) {
                    actionsWrap.appendChild(createCancelJobButton(jobModel, canEdit));
                } else if (game.installed) {
                    const btn = document.createElement("button");
                    btn.type = "button";
                    btn.className = "btn btn-sm btn-danger";
                    btn.textContent = "Uninstall";
                    btn.disabled = disabled;
                    btn.dataset.tip = `Uninstall ${title}\n\nRemove this AGL game's data from the master drive.`;
                    btn.addEventListener("click", () => confirmUninstallAgl(game));
                    actionsWrap.appendChild(btn);
                } else {
                    const btn = document.createElement("button");
                    btn.type = "button";
                    btn.className = "btn btn-sm btn-primary";
                    btn.textContent = "Install";
                    btn.disabled = disabled;
                    btn.dataset.tip = `Install ${title}\n\nDownload and install ${title} through the headless AGL runtime bridge.`;
                    btn.addEventListener("click", () => {
                        if (editions.length === 1) {
                            edition = String(editions[0]);
                        }
                        confirmInstallAgl(game, edition);
                    });
                    actionsWrap.appendChild(btn);
                }
            }
            tdAct.appendChild(actionsWrap);
            tr.appendChild(tdAct);
            return tr;
        });
        tbody.replaceChildren(...rows);
    }

    async function loadAglCatalog(options) {
        const opts = options || {};
        if (state.aglLoadingCatalog) {
            return;
        }
        state.aglLoadingCatalog = true;
        if (state.status) {
            renderTabAgl(state.status);
        }
        try {
            const res = await runApi(["agl-catalog"], { requireAdmin: false });
            const prevById = new Map(
                (state.aglGames || []).map((g) => [String(g.id || ""), g])
            );
            state.aglGames = (res.games || []).map((entry) => {
                const prev = prevById.get(String(entry.id || ""));
                if (prev) {
                    return Object.assign({}, entry, {
                        installed: Boolean(prev.installed),
                        edition: prev.edition || "",
                        data_dir: prev.data_dir || "",
                        status: prev.installed ? "installed" : (entry.hoyo_managed ? "hoyo_managed" : "available"),
                    });
                }
                return Object.assign({}, entry, {
                    installed: false,
                    edition: "",
                    data_dir: "",
                    status: entry.hoyo_managed ? "hoyo_managed" : "available",
                });
            });
            state.aglCatalogLoaded = true;
            state.aglCatalogWarning = res.warning || "";
        } catch (err) {
            state.aglCatalogWarning = H.formatCockpitError(err);
            if (!opts.quiet) {
                showToast(`Failed to load AGL catalog: ${state.aglCatalogWarning}`, "error");
            }
        } finally {
            state.aglLoadingCatalog = false;
            if (state.status) {
                renderTabAgl(state.status);
            }
        }
    }

    async function scanAglGames(options) {
        const opts = options || {};
        if (state.aglScanning) {
            return;
        }
        state.aglScanning = true;
        if (state.status) {
            renderTabAgl(state.status);
        }
        try {
            const res = await runApi(["agl-scan"], { requireAdmin: true });
            state.aglGames = Array.isArray(res.games) ? res.games : [];
            state.aglLastScannedIso = res.scanned_at_iso || new Date().toISOString();
            state.aglCatalogWarning = res.catalog_warning || "";
            state.aglCatalogLoaded = true;
            state.aglScannedOnce = true;
            state.gamesStale = false;
            if (!opts.quiet) {
                const installedCount = state.aglGames.filter((g) => g.installed && !g.hoyo_managed).length;
                showToast(`Scanned AGL catalog: ${installedCount} installed game(s).`, "ok");
            }
        } catch (err) {
            const msg = H.formatCockpitError(err);
            state.aglCatalogWarning = msg;
            if (!opts.quiet) {
                showToast(`AGL scan failed: ${msg}`, "error");
            }
        } finally {
            state.aglScanning = false;
            if (state.status) {
                renderTabAgl(state.status);
            }
        }
    }

    function confirmInstallAgl(game, edition) {
        const title = game.title || game.id;
        const refreshAfter = state.refreshClonesAfterOp;
        const editionText = edition ? ` (${edition})` : "";
        const args = [
            "agl-install",
            "--game",
            game.id,
            refreshAfter ? "--refresh-clones" : "--no-refresh-clones",
            "--name",
            title,
        ];
        if (edition) {
            args.push("--edition", edition);
        }
        openConfirmModal(
            "Install AGL Game",
            `Download and install "${title}"${editionText} into AnimeGames/ on the master drive using the headless AGL runtime bridge?\n\nRefresh idle clones afterward: ${refreshAfter ? "Yes" : "No"}`,
            "Start Install",
            () => {
                runMutatingAction("AGL Install", args, (payload) => {
                    showToast(payload.message || `Started installing ${title}.`, "ok");
                });
            }
        );
    }

    function confirmUninstallAgl(game) {
        const title = game.title || game.id;
        const refreshAfter = state.refreshClonesAfterOp;
        const args = [
            "agl-uninstall",
            "--game",
            game.id,
            refreshAfter ? "--refresh-clones" : "--no-refresh-clones",
            "--name",
            title,
        ];
        openConfirmModal(
            "Uninstall AGL Game",
            `Permanently delete "${title}" from AnimeGames/ on the master drive?\n\nRefresh idle clones afterward: ${refreshAfter ? "Yes" : "No"}`,
            "Uninstall Game",
            () => {
                runMutatingAction("AGL Uninstall", args, (payload) => {
                    showToast(payload.message || `Started removing ${title}.`, "ok");
                });
            },
            true
        );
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
        if (state.status) {
            renderMasterIscsiControls(state.status);
        }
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
        if (state.status) {
            renderMasterIscsiControls(state.status);
        }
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

    function onAglTabActivated() {
        const canEdit = hasAdminAccess();
        const m = state.status && state.status.master;
        if (!state.aglCatalogLoaded && !state.aglLoadingCatalog) {
            loadAglCatalog({ quiet: true });
        }
        if (
            canEdit &&
            !isJobRunning() &&
            m &&
            m.quiescent &&
            (!state.aglScannedOnce || state.gamesStale) &&
            !state.aglScanning
        ) {
            scanAglGames({ quiet: true });
        }
    }

    function onDashboardTabActivated() {
        if (!state.storageLoadedOnce && !state.storageLoading) {
            loadStorageStatus({ quiet: true, includeHealth: true });
        } else if (!state.storageHealthData && !state.storageHealthLoading) {
            loadStorageHealth({ quiet: true, force: false });
        }
        if (!state.storageIoPaused) {
            startStorageIoStream();
        }
        if (!state.cloneIoPaused) {
            startCloneIoStream();
        }
    }

    function onVmTabActivated() {
        if (!state.vmLogLoaded && !state.vmLogLoading) {
            loadVmLog({ quiet: true });
        }
    }

    function onWineTabActivated() {
        if (!state.wineLogLoaded && !state.wineLogLoading) {
            loadWineLog({ quiet: true });
        }
        if (!state.fcoLiveLoading) {
            loadFcoLiveFrame({ quiet: true });
        }
    }

    async function loadWineLog(options) {
        const opts = options || {};
        if (!dom["wine-log-source"] || !dom["wine-log-output"]) {
            return;
        }
        const src = dom["wine-log-source"].value || "wine";
        const isFile = src === "file";
        if (dom["wine-log-file-wrap"]) {
            dom["wine-log-file-wrap"].hidden = !isFile;
        }
        const fileName = isFile && dom["wine-log-file-select"] ? dom["wine-log-file-select"].value : "";
        if (isFile && !fileName) {
            dom["wine-log-output"].textContent = "(No archived Wine log files found in wine/ directory)";
            if (dom["wine-log-meta"]) dom["wine-log-meta"].textContent = "Archived wine/*.log";
            state.wineLogLoaded = true;
            return;
        }
        const reqId = ++state.wineLogReqId;
        state.wineLogLoading = true;
        if (!opts.quiet && dom["wine-log-meta"]) {
            dom["wine-log-meta"].textContent = isFile
                ? `Loading ${fileName}...`
                : "Loading live Wine updater log...";
        }
        const args = ["read-vm-log", "--source", src, "--tail", "300"];
        if (isFile) {
            args.push("--name", fileName);
        }
        try {
            const data = await runApi(args, { requireAdmin: false });
            if (reqId !== state.wineLogReqId) return;
            state.wineLogLoaded = true;
            const lines = Array.isArray(data.lines) ? data.lines : [];
            dom["wine-log-output"].textContent = lines.length
                ? lines.join("\n")
                : (data.exists === false ? "(Wine log file does not exist yet)" : "(empty log)");
            dom["wine-log-output"].scrollTop = dom["wine-log-output"].scrollHeight;
            if (dom["wine-log-meta"]) {
                dom["wine-log-meta"].textContent = `${data.path || src} · ${lines.length} line(s)`;
            }
        } catch (err) {
            if (reqId !== state.wineLogReqId) return;
            dom["wine-log-output"].textContent = `Unable to load Wine log: ${H.formatCockpitError(err)}`;
        } finally {
            if (reqId === state.wineLogReqId) {
                state.wineLogLoading = false;
            }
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
                const dlcKeys = Object.keys(state.steamDlcCache);
                if (dlcKeys.length >= 50) {
                    delete state.steamDlcCache[dlcKeys[0]];
                }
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
        if (state.status) {
            renderMasterIscsiControls(state.status);
        }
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

        const queueSuffix = isJobRunning() ? " (Queue)" : "";
        if (state.steamDlcParentInstalled) {
            dom["btn-steam-dlc-install"].textContent = `Install Selected DLCs${queueSuffix}`;
            dom["btn-steam-dlc-install"].disabled =
                !canEdit || state.busyAction || state.steamDlcLoading || selectedCount === 0;
        } else {
            dom["btn-steam-dlc-install"].textContent =
                (selectedCount > 0 ? "Install Game + Selected DLCs" : "Install Base Game Only") + queueSuffix;
            dom["btn-steam-dlc-install"].disabled =
                !canEdit || state.busyAction || state.steamDlcLoading;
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
        const branchKeys = Object.keys(state.steamBranchCache);
        if (branchKeys.length >= 50) {
            delete state.steamBranchCache[branchKeys[0]];
        }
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

    function renderDirectInstallBranches(options) {
        const opts = options || {};
        const keepCustom = Boolean(opts.forceCustom) || (
            !dom["steam-install-custom-branch-row"].hidden &&
            dom["steam-install-branch-select"].value === H.CUSTOM_STEAM_BRANCH_VALUE
        );
        renderSteamBranchSelector({
            selectEl: dom["steam-install-branch-select"],
            inputEl: dom["steam-install-branch"],
            customRowEl: dom["steam-install-custom-branch-row"],
            passwordRowEl: dom["steam-install-password-row"],
            passwordInputEl: dom["steam-install-beta-password"],
            infoEl: dom["steam-install-branch-info"],
            data: state.steamInstallBranchData,
            currentBranch: "",
            selectedBranch: keepCustom
                ? H.CUSTOM_STEAM_BRANCH_VALUE
                : (dom["steam-install-branch"].value || "public"),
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

    function renderModifyModalBranches(options) {
        const opts = options || {};
        const app = state.steamModifyApp;
        if (!app) {
            return;
        }
        const keepCustom = Boolean(opts.forceCustom) || (
            !dom["steam-modify-custom-branch-row"].hidden &&
            dom["steam-modify-branch-select"].value === H.CUSTOM_STEAM_BRANCH_VALUE
        );
        renderSteamBranchSelector({
            selectEl: dom["steam-modify-branch-select"],
            inputEl: dom["steam-modify-branch"],
            customRowEl: dom["steam-modify-custom-branch-row"],
            passwordRowEl: dom["steam-modify-password-row"],
            passwordInputEl: dom["steam-modify-beta-password"],
            infoEl: dom["steam-modify-branch-info"],
            data: state.steamModifyBranchData,
            currentBranch: app.installed ? (app.branch || "public") : "",
            selectedBranch: keepCustom
                ? H.CUSTOM_STEAM_BRANCH_VALUE
                : (dom["steam-modify-branch"].value || app.branch || "public"),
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
        dom["btn-steam-modify-ok"].textContent = isJobRunning()
            ? (isInstalled ? "Queue Changes" : "Add to Queue")
            : (isInstalled ? "Apply Changes" : "Start Install");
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
        const isWine = src === "wine";
        dom["vm-log-file-wrap"].hidden = !isFile;

        const fileName = isFile ? dom["vm-log-file-select"].value : "";
        if (isFile && !fileName) {
            dom["vm-log-output"].textContent = "(No archived log files found in fco/ or wine/ directory)";
            dom["vm-log-meta"].textContent = "Archived fco/*.log / wine/*.log";
            state.vmLogLoaded = true;
            return;
        }

        const reqId = ++state.vmLogReqId;
        state.vmLogLoading = true;
        if (!opts.quiet) {
            dom["vm-log-meta"].textContent = isFile
                ? `Loading ${fileName}...`
                : isWine
                  ? "Loading live Wine updater log..."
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
                    : isWine
                      ? "(No live Wine log yet — run FC Online Setup or Wine Update)"
                      : "(No COM1 serial output yet — /tmp/fco_vm_status.log has not been created)";
                dom["vm-log-meta"].textContent = data.name || (isFile ? fileName : (isWine ? "Wine log" : "COM1 serial log"));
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
            dom["vm-log-meta"].textContent = isFile ? fileName : (isWine ? "Wine log" : "COM1 serial log");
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
        let queueArgs;
        try {
            queueArgs = H.mapGameActionToQueueArgs(args);
        } catch (err) {
            showToast(err.message, "error");
            return Promise.resolve(null);
        }
        state.queueAutoStartBlocked = false;
        return runMutatingAction(
            label,
            queueArgs,
            (payload) => {
                if (payload.started) {
                    state.gamesStale = true;
                    state.steamDlcCache = Object.create(null);
                    state.prevManagerRunning = true;
                }
                const variant = payload.deduplicated
                    ? "warn"
                    : (payload.waiting_for_unit ? "info" : "ok");
                showToast(
                    payload.message || `Added ${label} to install queue.`,
                    variant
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
        const runningNow = isJobRunning();
        const queueLine = runningNow
            ? "Another job is running — this game will be added to the queue and start automatically afterward."
            : "This game will be added to the queue and start installing immediately.";
        openConfirmModal(
            validateFlag ? "Install / Validate Steam AppID" : "Install Steam AppID",
            `${queueLine}\n\nTarget: ${label}\nBranch: ${branch}${langLine}${pwLine}\nValidate files: ${validateFlag ? "Yes" : "No"}\nRefresh idle clones afterward: ${refreshAfter ? "Yes" : "No"}`,
            runningNow ? "Add to Queue" : (validateFlag ? "Start Validate" : "Start Install"),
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

    function _syncSelectAllCheckbox(cb, visibleIds, selectedSetOrMap) {
        if (!cb) {
            return;
        }
        if (!visibleIds.length) {
            cb.checked = false;
            cb.indeterminate = false;
            cb.disabled = true;
            return;
        }
        let hits = 0;
        for (const id of visibleIds) {
            if (selectedSetOrMap.has(id)) {
                hits += 1;
            }
        }
        cb.disabled = false;
        cb.checked = hits === visibleIds.length;
        cb.indeterminate = hits > 0 && hits < visibleIds.length;
    }

    function syncBatchActionBars(canEdit, _busy) {
        const mutDisabled = !canEdit || state.busyAction || state.gamesScanning;
        const instCount = state.steamInstalledSelected.size;
        const browseCount = state.steamBrowseSelected.size;
        const hoyoCount = state.hoyoSelected.size;
        const hasSteam = instCount > 0 || browseCount > 0;
        const showCombined = hasSteam && hoyoCount > 0;
        const combinedCount = instCount + browseCount + hoyoCount;

        if (dom["steam-installed-batch-bar"]) {
            dom["steam-installed-batch-bar"].hidden = instCount === 0;
            dom["steam-installed-batch-count"].textContent = `${instCount} selected`;
            dom["btn-steam-installed-batch-validate"].disabled = mutDisabled;
            dom["btn-steam-installed-batch-uninstall"].disabled = mutDisabled;
            dom["btn-steam-installed-batch-combined"].hidden = !showCombined;
            dom["btn-steam-installed-batch-combined"].disabled = mutDisabled;
            dom["btn-steam-installed-batch-combined"].textContent = `Run Combined Batch (${combinedCount})...`;
            dom["btn-steam-installed-batch-clear"].disabled = mutDisabled;
        }
        if (dom["steam-browse-batch-bar"]) {
            dom["steam-browse-batch-bar"].hidden = browseCount === 0;
            dom["steam-browse-batch-count"].textContent = `${browseCount} selected`;
            dom["btn-steam-browse-batch-install"].disabled = mutDisabled;
            dom["btn-steam-browse-batch-combined"].hidden = !showCombined;
            dom["btn-steam-browse-batch-combined"].disabled = mutDisabled;
            dom["btn-steam-browse-batch-combined"].textContent = `Run Combined Batch (${combinedCount})...`;
            dom["btn-steam-browse-batch-clear"].disabled = mutDisabled;
        }
        if (dom["hoyo-batch-bar"]) {
            dom["hoyo-batch-bar"].hidden = hoyoCount === 0;
            dom["hoyo-batch-count"].textContent = `${hoyoCount} selected`;
            const selectedHoyoGames = (state.hoyoGames || []).filter((g) => state.hoyoSelected.has(String(g.biz || "")));
            const anyRemovable = selectedHoyoGames.some((g) => g.installed || g.incomplete || g.action === "INCOMPLETE");
            dom["btn-hoyo-batch-install"].disabled = mutDisabled;
            dom["btn-hoyo-batch-uninstall"].disabled = mutDisabled || !anyRemovable;
            dom["btn-hoyo-batch-combined"].hidden = !showCombined;
            dom["btn-hoyo-batch-combined"].disabled = mutDisabled;
            dom["btn-hoyo-batch-combined"].textContent = `Run Combined Batch (${combinedCount})...`;
            dom["btn-hoyo-batch-clear"].disabled = mutDisabled;
        }

        const instVisible = (state.steamGames || [])
            .map((a) => String(a.appid))
            .filter((id) => id && id !== "228980");
        _syncSelectAllCheckbox(dom["steam-installed-select-all"], instVisible, state.steamInstalledSelected);
        if (mutDisabled && dom["steam-installed-select-all"]) {
            dom["steam-installed-select-all"].disabled = true;
        }

        const browseVisible = (state.steamBrowseItems || []).map((i) => String(i.appid)).filter(Boolean);
        _syncSelectAllCheckbox(dom["steam-browse-select-all"], browseVisible, state.steamBrowseSelected);
        if (mutDisabled && dom["steam-browse-select-all"]) {
            dom["steam-browse-select-all"].disabled = true;
        }

        const hoyoVisible = (state.hoyoGames || []).map((g) => String(g.biz || "")).filter(Boolean);
        _syncSelectAllCheckbox(dom["hoyo-select-all"], hoyoVisible, state.hoyoSelected);
        if (mutDisabled && dom["hoyo-select-all"]) {
            dom["hoyo-select-all"].disabled = true;
        }
    }

    function confirmBatchUninstallSteam() {
        const ids = Array.from(state.steamInstalledSelected);
        if (!ids.length) {
            return;
        }
        try {
            H.parseSteamAppIds(ids.join(","), { single: false, forbidSharedRedist: true });
        } catch (err) {
            showToast(err.message, "error");
            return;
        }
        const byId = new Map((state.steamGames || []).map((a) => [String(a.appid), a]));
        const names = ids.map((id) => (byId.get(id) && byId.get(id).name) ? `${byId.get(id).name} (${id})` : `AppID ${id}`);
        const refreshAfter = state.refreshClonesAfterOp;
        const args = [
            "uninstall-steam",
            "--appid",
            ids.join(","),
            "--name",
            ids.length === 1 ? names[0] : `${ids.length} Steam games`,
            refreshAfter ? "--refresh-clones" : "--no-refresh-clones",
        ];
        openConfirmModal(
            `Remove ${ids.length} Steam Game${ids.length === 1 ? "" : "s"}`,
            `Permanently uninstall these Steam games from SteamLibrary?\n\n• ${names.join("\n• ")}\n\nDeletes their manifests and unshared game directories on master LV.\nRefresh idle clones afterward: ${refreshAfter ? "Yes" : "No"}`,
            `Uninstall ${ids.length} Game${ids.length === 1 ? "" : "s"}`,
            () => {
                state.steamInstalledSelected.clear();
                runGameManagerAction("Steam Batch Uninstall", args);
            },
            true
        );
    }

    function confirmBatchUninstallHoyo() {
        const selected = Array.from(state.hoyoSelected);
        const removable = (state.hoyoGames || []).filter(
            (g) => selected.includes(String(g.biz || "")) && (g.installed || g.incomplete || g.action === "INCOMPLETE")
        );
        if (!removable.length) {
            showToast("Select at least one installed or incomplete HoYoPlay game to uninstall.", "warn");
            return;
        }
        const bizList = removable.map((g) => g.biz);
        const names = removable.map((g) => `${g.name || g.biz} (${g.biz})`);
        const regions = dom["hoyo-region-select"].value || "OSREL";
        const refreshAfter = state.refreshClonesAfterOp;
        const args = [
            "uninstall-hoyo",
            "--biz",
            bizList.join(","),
            "--regions",
            regions,
            "--name",
            bizList.length === 1 ? (removable[0].name || bizList[0]) : `${bizList.length} HoYoPlay games`,
            refreshAfter ? "--refresh-clones" : "--no-refresh-clones",
        ];
        openConfirmModal(
            `Remove ${bizList.length} HoYoPlay Game${bizList.length === 1 ? "" : "s"}`,
            `Permanently delete these HoYoPlay games and clear their Sophon caches?\n\n• ${names.join("\n• ")}\n\nRefresh idle clones afterward: ${refreshAfter ? "Yes" : "No"}`,
            `Uninstall ${bizList.length} Game${bizList.length === 1 ? "" : "s"}`,
            () => {
                state.hoyoSelected.clear();
                runGameManagerAction("HoYoPlay Batch Uninstall", args);
            },
            true
        );
    }

    function openCombinedBatchModal() {
        const steamInst = Array.from(state.steamBrowseSelected.keys());
        const steamUninst = Array.from(state.steamInstalledSelected);
        const hoyoSelectedGames = (state.hoyoGames || []).filter((g) => state.hoyoSelected.has(String(g.biz || "")));
        const hoyoUninst = hoyoSelectedGames.filter((g) => g.installed || g.incomplete || g.action === "INCOMPLETE");
        const hoyoInst = hoyoSelectedGames.filter((g) => !g.installed || g.incomplete || g.action === "INCOMPLETE");

        const lines = [];
        if (steamUninst.length) {
            lines.push(`Steam Uninstall (${steamUninst.length}): ${steamUninst.join(", ")}`);
        }
        if (hoyoUninst.length) {
            lines.push(`HoYoPlay Uninstall (${hoyoUninst.length}): ${hoyoUninst.map((g) => g.name || g.biz).join(", ")}`);
        }
        if (steamInst.length) {
            lines.push(`Steam Install (${steamInst.length}): ${steamInst.map((id) => state.steamBrowseSelected.get(id).name || id).join(", ")}`);
        }
        if (hoyoInst.length) {
            lines.push(`HoYoPlay Install (${hoyoInst.length}): ${hoyoInst.map((g) => g.name || g.biz).join(", ")}`);
        }
        if (!lines.length) {
            showToast("Select at least one Steam or HoYoPlay game first.", "warn");
            return;
        }
        const summaryChildren = lines.map((txt) => {
            const div = document.createElement("div");
            div.textContent = txt;
            return div;
        });
        dom["batch-games-summary"].replaceChildren(...summaryChildren);
        dom["batch-games-steam-opts"].hidden = steamInst.length === 0;
        dom["batch-games-steam-branch"].value = "public";
        dom["batch-games-steam-lang"].value = "";
        dom["batch-games-steam-validate"].checked = false;
        const needVoices = hoyoInst.some((g) => g.supports_voice_packs !== false);
        dom["batch-games-hoyo-voices"].hidden = !needVoices;
        setValidationMessage(dom["batch-games-msg"], "");
        dom["batch-games-modal"].hidden = false;
        dom["btn-batch-games-ok"].focus();
    }

    function closeCombinedBatchModal() {
        dom["batch-games-modal"].hidden = true;
    }

    function submitCombinedBatchModal() {
        const steamInst = Array.from(state.steamBrowseSelected.keys());
        const steamUninst = Array.from(state.steamInstalledSelected);
        const hoyoSelectedGames = (state.hoyoGames || []).filter((g) => state.hoyoSelected.has(String(g.biz || "")));
        const hoyoUninst = hoyoSelectedGames.filter((g) => g.installed || g.incomplete || g.action === "INCOMPLETE").map((g) => g.biz);
        const hoyoInstGames = hoyoSelectedGames.filter((g) => !g.installed || g.incomplete || g.action === "INCOMPLETE");
        const hoyoInst = hoyoInstGames.map((g) => g.biz);

        const args = [
            "batch-games",
            state.refreshClonesAfterOp ? "--refresh-clones" : "--no-refresh-clones",
        ];
        if (steamUninst.length) {
            args.push("--uninstall-steam", steamUninst.join(","));
        }
        if (hoyoUninst.length) {
            args.push("--uninstall-hoyo", hoyoUninst.join(","));
        }
        if (steamInst.length) {
            let branch;
            let lang = "";
            try {
                branch = H.validateSteamBranch(dom["batch-games-steam-branch"].value || "public");
                lang = H.validateSteamLanguage(dom["batch-games-steam-lang"].value || "");
            } catch (err) {
                setValidationMessage(dom["batch-games-msg"], err.message, "error");
                return;
            }
            args.push("--install-steam", steamInst.join(","), "--branch", branch);
            if (lang) {
                args.push("--language", lang);
            }
            if (dom["batch-games-steam-validate"].checked) {
                args.push("--validate");
            }
        }
        if (hoyoInst.length) {
            let audioList = ["ja-jp"];
            if (!dom["batch-games-hoyo-voices"].hidden) {
                const chosen = [
                    dom["batch-hoyo-voice-ja-jp"],
                    dom["batch-hoyo-voice-en-us"],
                    dom["batch-hoyo-voice-zh-cn"],
                    dom["batch-hoyo-voice-ko-kr"],
                ].filter((cb) => cb.checked).map((cb) => cb.value);
                if (!chosen.length) {
                    setValidationMessage(dom["batch-games-msg"], "Select at least one HoYoPlay voice pack.", "error");
                    return;
                }
                audioList = chosen;
            }
            args.push("--install-hoyo", hoyoInst.join(","), "--audio", audioList.join(","));
        }
        if (hoyoInst.length || hoyoUninst.length) {
            args.push("--regions", dom["hoyo-region-select"].value || "OSREL");
        }
        closeCombinedBatchModal();
        state.steamInstalledSelected.clear();
        state.steamBrowseSelected.clear();
        state.hoyoSelected.clear();
        runGameManagerAction("Combined Batch", args);
    }

    function openHoyoInstallModal(opts) {
        const bizList = Array.isArray(opts.bizList) && opts.bizList.length
            ? opts.bizList
            : [opts.biz];
        const isBatch = bizList.length > 1;
        state.hoyoModalBizList = bizList;
        state.hoyoModalBiz = bizList.join(",");
        state.hoyoModalName = opts.name || (isBatch ? `${bizList.length} HoYoPlay games` : bizList[0]);
        state.hoyoModalSupportsVoice = Boolean(opts.supportsVoicePacks);
        state.hoyoModalInstalled = Boolean(opts.installed);

        dom["hoyo-modal-title"].textContent = isBatch
            ? `Install / Update Voice Packs (${bizList.length} Games)`
            : (opts.installed
                ? `Manage Voice Packs — ${state.hoyoModalName}`
                : `Install ${state.hoyoModalName}`);
        dom["hoyo-modal-summary"].textContent = isBatch
            ? `Games: ${bizList.join(", ")}. Selected voice packs apply to all voice-pack-supporting titles.`
            : (opts.installed
                ? `Game ID: ${bizList[0]}. Selected voice packs will be downloaded and merged with existing packs.`
                : `Game ID: ${bizList[0]}. Select voiceover pack(s) to download into hoyo/.`);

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
        dom["btn-hoyo-modal-ok"].textContent = isJobRunning()
            ? (isBatch ? `Queue Batch (${bizList.length})` : "Add to Queue")
            : (isBatch
                ? `Start Batch (${bizList.length})`
                : (opts.installed ? "Download Voice Packs" : "Start Install"));
        dom["hoyo-install-modal"].hidden = false;
        dom["btn-hoyo-modal-ok"].focus();
    }

    function closeHoyoInstallModal() {
        dom["hoyo-install-modal"].hidden = true;
        state.hoyoModalBiz = null;
        state.hoyoModalBizList = [];
    }

    function submitHoyoInstallModal() {
        const biz = state.hoyoModalBiz;
        if (!biz) {
            closeHoyoInstallModal();
            return;
        }
        const wasBatch = state.hoyoModalBizList.length > 1;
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
        const displayName = state.hoyoModalName;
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
        if (displayName) {
            args.push("--name", displayName);
        }
        if (wasBatch) {
            state.hoyoSelected.clear();
        }
        runGameManagerAction(wasBatch ? "HoYoPlay Batch Install" : "HoYoPlay Install", args);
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

    function runMaintenanceMountAction(target, enabled, force) {
        const isForce = Boolean(force && !enabled);
        const label =
            target === "master"
                ? isForce
                    ? "Force unmount master maintenance mount"
                    : "Master maintenance mount"
                : isForce
                    ? `Force unmount maintenance mount ${target}`
                    : `Maintenance mount ${target}`;
        const args = [
            "maintenance-mount",
            "--target",
            target,
            "--enabled",
            enabled ? "true" : "false",
        ];
        if (isForce) {
            args.push("--force");
        }
        return runMutatingAction(
            label,
            args,
            (payload) => {
                const mount = (payload && payload.mount) || {};
                showToast(
                    mount.message ||
                        (enabled
                            ? "Maintenance mount enabled."
                            : isForce
                                ? "Maintenance mount force-unmounted."
                                : "Maintenance mount disabled."),
                    "ok"
                );
            },
            {
                onError: (err) => {
                    if (
                        H.shouldOfferForceMaintenanceUnmount(err, {
                            enabled,
                            force: isForce,
                        })
                    ) {
                        const dlg = H.buildForceMaintenanceUnmountDialog(target, err);
                        openConfirmModal(
                            dlg.title,
                            dlg.body,
                            dlg.confirmLabel,
                            () => {
                                runMaintenanceMountAction(target, false, true);
                            },
                            dlg.isDanger
                        );
                        return true;
                    }
                    return false;
                },
            }
        );
    }

    function handleMaintenanceMountToggle(target, cb) {
        const want = Boolean(cb.checked);
        // Revert immediately; the next status refresh reflects the real state.
        cb.checked = !want;
        runMaintenanceMountAction(target, want, false);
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
        if (target === "garena") {
            return {
                mode: "interval",
                interval_min: 30,
                times: ["04:00"],
                times_csv: "04:00",
                timer_unit: "nas-game-updater-garena.timer",
                service_unit: "nas-game-updater-garena.service",
                timer_installed: false,
                service_installed: false,
                clone_refresh: "if_changed",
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
        renderMasterIscsiControls(st);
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
        toggleBtn.textContent = timerUnit.enabled ? "Disable" : "Enable";
        toggleBtn.dataset.action = timerUnit.enabled ? "disable" : "enable";
        toggleBtn.disabled = !canEdit || state.busyAction;
        dom[`btn-${target}-sched-reset`].disabled = !state.scheduleDirty[target] || state.busyAction;
    }

    function renderVmScheduleCard(st) {
        const canEdit = hasAdminAccess();
        renderMasterIscsiControls(st);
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
            ? "Disable"
            : "Enable";
        dom["btn-sched-toggle-enable"].dataset.action = timerUnit.enabled ? "disable" : "enable";
        dom["btn-sched-toggle-enable"].disabled = !canEdit || state.busyAction;
        dom["btn-sched-reset"].disabled = !state.scheduleDirty.vm || state.busyAction;
    }

    function buildScheduleSummaryRows(st) {
        const nowMs = st.generated_at_epoch_ms || Date.now();
        const allowLegacyVm = Boolean(st && st.vm && st.vm.allow_legacy_update);
        const defs = H.filterScheduleTargets(
            [
                { target: "steam", label: "SteamLibrary" },
                { target: "hoyo", label: "HoYoPlay" },
                { target: "garena", label: "Garena (FC Online)" },
                { target: "vm", label: "Windows VM (Legacy)" },
            ],
            allowLegacyVm
        );
        return defs.map(({ target, label }) => {
            const info = getScheduleTargetInfo(st, target);
            const timerUnit = (st.units && st.units[info.timer_unit]) || {};
            const svcUnit = (st.units && st.units[info.service_unit]) || {};
            let schedText;
            if (target === "garena") {
                schedText = info.mode === "daily"
                    ? `Daily: ${(info.times || []).join(", ") || "-"}`
                    : `Every ${H.formatCustomIntervalLabel(info.interval_min || 30)}`;
            } else {
                schedText = info.mode === "interval"
                    ? `Every ${H.formatIntervalLabel(info.interval_min || 10)}`
                    : (info.times || []).join(", ") || "-";
            }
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
        renderMasterIscsiControls(st);
        const busy = state.busyAction || isJobRunning();
        const allowLegacyVm = Boolean(st && st.vm && st.vm.allow_legacy_update);

        if (dom["phase-fco-wrap"]) {
            dom["phase-fco-wrap"].hidden = !allowLegacyVm;
        }
        if (!allowLegacyVm && dom["phase-fco"]) {
            dom["phase-fco"].checked = false;
        }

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
        renderMasterIscsiControls(st);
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
            editBtn.dataset.tip = `Edit ${row.label} Schedule\n\nJumps straight to the ${row.label} tab where you can change its automatic update interval or run times.`;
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
        const isZfsSys = st.storage_backend === "zfs";
        const pathEntries = [
            ["Storage Backend", isZfsSys ? "OpenZFS ZVOLs (zfs)" : "LVM Thin Pool (lvm)"],
            ["Repository", st.system.repo_dir],
            ["Log Directory", st.system.log_dir],
            ["Schedule Config", st.schedule.config_path],
            ["Watcher Config", st.watcher.config_path],
            ["Shared Lock File", st.lock.path],
            ["Systemd Directory", st.systemd_dir || st.system.systemd_dir],
            ["Run-As User", st.system.run_as_user],
            ["Master Volume", `${st.master.vg}/${st.master.lv}`],
            [isZfsSys ? "ZFS Pool" : "Thin Pool", isZfsSys ? (st.system.zfs_pool || st.thinpool.lv) : `${st.thinpool.vg}/${st.thinpool.lv}`],
            ...(isZfsSys
                ? [
                      ["ZFS Pool Limit", `${st.system.zfs_max_pool_pct || 85}%`],
                      ["ZFS Snapshots Kept", String(st.system.zfs_snap_keep || 3)],
                      [
                          "ZFS Dynamic ARC",
                          st.system.zfs_arc_vm_mb
                              ? `Daytime ${st.system.zfs_arc_daytime_mb || "auto"} MiB -> VM ${st.system.zfs_arc_vm_mb} MiB`
                              : "(disabled)",
                      ],
                  ]
                : []),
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
            removeBtn.dataset.tip = `Remove Scheduled Time\n\nRemoves ${timeStr} from the daily VM update schedule list. Click Save afterward to apply.`;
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
            ? `Effective: ${H.formatDurationWithSeconds(delaySec)}`
            : "Invalid value";

        const pollSec = res.normalized.pollInterval;
        dom["watch-poll-interval-preview"].textContent =
            Number.isFinite(pollSec) && pollSec > 0
                ? `Effective: ${H.formatDurationWithSeconds(pollSec)}`
                : "Invalid value";

        const retrySec = res.normalized.lockRetry;
        dom["watch-lock-retry-preview"].textContent =
            Number.isFinite(retrySec) && retrySec > 0
                ? `Effective: ${H.formatDurationWithSeconds(retrySec)}`
                : "Invalid value";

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
        const opts = apiOptions || {};
        let handledError = null;
        state.busyAction = true;
        try {
            renderAll();
            const payload = await runApi(args, Object.assign({ requireAdmin: true }, opts));
            if (typeof onSuccess === "function") {
                onSuccess(payload);
            }
            await refreshStatus({ quiet: true });
            return payload;
        } catch (err) {
            if (typeof opts.onError === "function") {
                handledError = err;
            } else {
                showToast(`${label} failed: ${H.formatCockpitError(err)}`, "error");
            }
            return null;
        } finally {
            state.busyAction = false;
            renderAll();
            if (handledError !== null) {
                if (opts.onError(handledError) !== true) {
                    showToast(`${label} failed: ${H.formatCockpitError(handledError)}`, "error");
                }
            }
        }
    }

    function getSelectedUpdateOptions(forceDryRun) {
        const phases = [];
        if (dom["phase-hoyo"].checked) {
            phases.push("hoyo");
        }
        if (dom["phase-agl"] && dom["phase-agl"].checked) {
            phases.push("agl");
        }
        if (dom["phase-steam"].checked) {
            phases.push("steam");
        }
        if (dom["phase-garena"] && dom["phase-garena"].checked) {
            phases.push("garena");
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
        const allPhases =
            opts.phases.length === 5 &&
            opts.phases.includes("hoyo") &&
            opts.phases.includes("agl") &&
            opts.phases.includes("steam") &&
            opts.phases.includes("garena") &&
            opts.phases.includes("fco");

        if (!allPhases) {
            args.push("--only", opts.phases.join(","));
        }
        if (opts.fcoBackend) {
            args.push("--fco-backend", opts.fcoBackend);
        }
        if (opts.cloneMode === "refresh") {
            args.push("--refresh-clones");
        } else if (opts.cloneMode === "skip") {
            args.push("--no-refresh-clones");
        } else if (!allPhases && state.status && state.status.schedule && state.status.schedule.auto_refresh_clones) {
            args.push("--refresh-clones");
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
            showToast("Select at least one update phase (HoYoPlay, SteamLibrary, Garena, or Legacy VM/Wine).", "warn");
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
        } else if (target === "garena") {
            args.push("--target", "garena");
            if (action === "save" || action === "install" || action === "enable") {
                const check = validateGarenaScheduleEditor();
                if (!check.ok) {
                    showToast(dom["garena-sched-validation-msg"].textContent || "Invalid Garena schedule.", "error");
                    return;
                }
                args.push("--mode", check.mode);
                if (check.mode === "daily") {
                    args.push("--times", check.times.join(","));
                } else {
                    args.push("--interval", String(check.intervalMin));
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
                        : target === "garena"
                            ? "Garena GPipe"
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
            "nas-game-updater-garena.service",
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
        if (!chunk) {
            return;
        }
        const pre = dom["log-output"];
        const piece = chunk.length > MAX_CONSOLE_CHARS
            ? chunk.slice(chunk.length - MAX_CONSOLE_CHARS)
            : chunk;
        state.consoleChunks.push(piece);
        state.consoleChars += piece.length;
        while (state.consoleChars > MAX_CONSOLE_CHARS && state.consoleChunks.length > 1) {
            const removed = state.consoleChunks.shift();
            state.consoleChars -= removed.length;
        }
        if (state.consoleChars > MAX_CONSOLE_CHARS && state.consoleChunks.length === 1) {
            const trimmed = state.consoleChunks[0].slice(state.consoleChars - MAX_CONSOLE_CHARS);
            state.consoleChunks[0] = trimmed;
            state.consoleChars = trimmed.length;
        }
        pre.textContent = state.consoleChunks.join("");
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
        state.consoleChunks = [];
        state.consoleChars = 0;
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
        const reqId = ++state.logReqId;
        const src = dom["log-source-select"].value;
        const isFile = src === "file";
        dom["log-file-wrap"].hidden = !isFile;
        dom["log-follow-toggle"].disabled = isFile;

        if (isFile) {
            stopJournalStream();
            dom["log-meta-text"].textContent = "Loading log file...";
            try {
                const selectedName = await loadLogFilesList();
                if (reqId !== state.logReqId) {
                    return;
                }
                if (!selectedName) {
                    dom["log-output"].textContent = "(No log files found in log directory)";
                    dom["log-meta-text"].textContent = "Log Files";
                    return;
                }
                const data = await runApi(["read-log", "--name", selectedName, "--tail", "400"], {
                    requireAdmin: false,
                });
                if (reqId !== state.logReqId) {
                    return;
                }
                dom["log-output"].textContent = data.content || "(empty log file)";
                dom["log-meta-text"].textContent =
                    `${data.name} · ${data.lines} line(s)${data.truncated ? " (showing tail)" : ""}`;
                if (dom["log-autoscroll-toggle"].checked) {
                    dom["log-output"].scrollTop = dom["log-output"].scrollHeight;
                }
            } catch (err) {
                if (reqId !== state.logReqId) {
                    return;
                }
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
            if (reqId !== state.logReqId) {
                return;
            }
            dom["log-output"].textContent = data.content || `(No journal entries for ${unit})`;
            dom["log-meta-text"].textContent = `Journal: ${unit} (last ${data.lines} lines)`;
            if (dom["log-autoscroll-toggle"].checked) {
                dom["log-output"].scrollTop = dom["log-output"].scrollHeight;
            }
        } catch (err) {
            if (reqId !== state.logReqId) {
                return;
            }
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

    function openAddCloneModal(preselectCloneLv, options) {
        if (!hasAdminAccess()) {
            showToast("Enable Administrative Access in Cockpit to add clones.", "warn");
            return;
        }
        const opts = options || {};
        const st = state.status || {};
        const cloneRows = Array.isArray(st.clones) ? st.clones : [];
        const curClones = cloneRows.map((c) => c.clone_lv);
        let suggestedLv = typeof preselectCloneLv === "string" ? preselectCloneLv.trim() : "";
        let lvAlreadyExists = false;
        if (suggestedLv) {
            const matched = cloneRows.find((c) => c.clone_lv === suggestedLv);
            lvAlreadyExists = Boolean(matched && matched.lv_exists);
        } else {
            let nextIdx = curClones.length + 1;
            while (curClones.includes(`lv_game_pc${nextIdx}`)) {
                nextIdx += 1;
            }
            suggestedLv = `lv_game_pc${nextIdx}`;
        }
        const existingTargets = collectExistingTargetLabels();

        state.addCloneCustomIqn = false;
        state.addCloneCustomBackstore = false;
        state.addCloneCustomInitiator = false;
        dom["add-clone-lv"].value = suggestedLv;
        dom["add-clone-create-lv"].checked = !lvAlreadyExists;
        dom["add-clone-serve-iscsi"].checked = true;
        dom["add-clone-iscsi-fields"].hidden = false;
        dom["add-clone-iqn"].value = H.suggestCloneIqn(suggestedLv, existingTargets);
        dom["add-clone-backstore"].value = H.suggestBackstoreName(suggestedLv);
        dom["add-clone-portal-ip"].value = "0.0.0.0";
        dom["add-clone-portal-port"].value = "3260";
        const preferInitiator = Boolean(opts.preferInitiator);
        dom["add-clone-acl-mode"].value = preferInitiator ? "static" : "demo";
        dom["add-clone-initiators-row"].hidden = !preferInitiator;
        dom["add-clone-initiators"].value = H.suggestCloneInitiatorIqn(
            suggestedLv,
            cloneRows,
            dom["add-clone-iqn"].value
        );
        setValidationMessage(dom["add-clone-msg"], "");
        const isZfsAdd = st.storage_backend === "zfs";
        const addTitleEl = document.getElementById("add-clone-modal-title");
        if (addTitleEl) {
            addTitleEl.textContent = lvAlreadyExists
                ? "Serve Existing Clone"
                : isZfsAdd
                  ? "Add ZFS PC Clone"
                  : "Add PC Clone";
        }
        if (dom["btn-add-clone-ok"]) {
            dom["btn-add-clone-ok"].textContent = lvAlreadyExists ? "Serve" : "Create";
        }
        if (dom["add-clone-create-label"]) {
            dom["add-clone-create-label"].textContent = isZfsAdd ? "Create ZFS ZVOL clone" : "Create thin snapshot LV";
        }
        if (dom["add-clone-zfs-opts"]) {
            dom["add-clone-zfs-opts"].hidden = !isZfsAdd;
        }
        if (dom["add-clone-zfs-snapshot"]) dom["add-clone-zfs-snapshot"].value = "";
        if (dom["add-clone-zfs-volmode"]) dom["add-clone-zfs-volmode"].value = "dev";
        if (dom["add-clone-zfs-sync"]) dom["add-clone-zfs-sync"].value = "disabled";
        dom["add-clone-modal"].hidden = false;
        if (preferInitiator) {
            dom["add-clone-initiators"].focus();
        } else {
            dom["add-clone-lv"].focus();
        }
    }

    function closeAddCloneModal() {
        dom["add-clone-modal"].hidden = true;
    }

    function syncAddCloneAutoFields() {
        const lvVal = String(dom["add-clone-lv"].value || "").trim();
        const existingTargets = collectExistingTargetLabels();
        const cloneRows = (state.status && Array.isArray(state.status.clones)) ? state.status.clones : [];
        if (!state.addCloneCustomIqn) {
            dom["add-clone-iqn"].value = H.suggestCloneIqn(lvVal || "lv_game_pc", existingTargets);
        }
        if (!state.addCloneCustomBackstore) {
            dom["add-clone-backstore"].value = H.suggestBackstoreName(lvVal || "lv_game_pc");
        }
        if (!state.addCloneCustomInitiator) {
            dom["add-clone-initiators"].value = H.suggestCloneInitiatorIqn(
                lvVal || "lv_game_pc1",
                cloneRows,
                dom["add-clone-iqn"].value
            );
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
        } else if (state.status && state.status.storage_backend === "zfs") {
            const snapVal = String((dom["add-clone-zfs-snapshot"] && dom["add-clone-zfs-snapshot"].value) || "").trim();
            if (snapVal) {
                args.push("--snapshot", snapVal);
            }
            if (dom["add-clone-zfs-volmode"]) {
                args.push("--volmode", dom["add-clone-zfs-volmode"].value || "dev");
            }
            if (dom["add-clone-zfs-sync"]) {
                args.push("--sync", dom["add-clone-zfs-sync"].value || "disabled");
            }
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
        const isZfsRm = Boolean(state.status && state.status.storage_backend === "zfs");
        const rmLvLbl = document.getElementById("remove-clone-delete-lv-label");
        if (rmLvLbl) {
            rmLvLbl.textContent = isZfsRm ? "Delete ZFS ZVOL" : "Delete snapshot LV";
        }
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
        const iqns = H.extractUniqueTargetIqns(targetLabels);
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

    function openEditCloneInitiatorModal(clone) {
        if (!hasAdminAccess()) {
            showToast("Enable Administrative Access in Cockpit to change clone iSCSI initiators.", "warn");
            return;
        }
        if (!clone || !clone.clone_lv) {
            return;
        }
        if (clone.backend && clone.backend !== "lio") {
            showToast(
                `Initiator ACL editing is only supported for LIO iSCSI targets (${clone.clone_lv} uses ${clone.backend}).`,
                "warn"
            );
            return;
        }
        const targetLabels = Array.isArray(clone.targets) ? clone.targets : [];
        const iqns = H.extractUniqueTargetIqns(targetLabels);
        if (!iqns.length && !targetLabels.length) {
            showToast(`Clone ${clone.clone_lv} is not served over iSCSI yet. Serve it first.`, "warn");
            return;
        }
        const active = Array.isArray(clone.active_sessions) && clone.active_sessions.length > 0;
        const curMode = clone.acl_mode === "demo" ? "demo" : "static";
        const curInits = Array.isArray(clone.initiators) ? clone.initiators : [];
        const cloneRows = (state.status && Array.isArray(state.status.clones)) ? state.status.clones : [];
        const defaultInitiator = H.suggestCloneInitiatorIqn(
            clone.clone_lv,
            cloneRows,
            iqns[0] || targetLabels[0] || ""
        );

        state.editCloneInitiatorTarget = clone.clone_lv;
        const curInitiatorText = curInits.length ? curInits.join(", ") : "none (open / demo mode)";
        dom["edit-clone-init-summary"].textContent =
            `Clone: ${clone.vg}/${clone.clone_lv} · ` +
            `Target: ${targetLabels.join(", ") || "not served"} · ` +
            `Current Initiator: ${curInitiatorText}` +
            (active ? " · Client session is currently ACTIVE." : "");

        const opts = iqns.map((iqn) => {
            const opt = document.createElement("option");
            opt.value = iqn;
            opt.textContent = iqn;
            return opt;
        });
        if (iqns.length) {
            dom["edit-clone-init-target"].replaceChildren(...opts);
            dom["edit-clone-init-target-row"].hidden = iqns.length <= 1;
        } else {
            const opt = document.createElement("option");
            opt.value = "";
            opt.textContent = targetLabels[0] || "not served";
            dom["edit-clone-init-target"].replaceChildren(opt);
            dom["edit-clone-init-target-row"].hidden = true;
        }
        dom["edit-clone-init-acl-mode"].value = curMode;
        dom["edit-clone-init-initiators-row"].hidden = curMode !== "static";
        dom["edit-clone-init-initiators"].value = curInits.length ? curInits.join(", ") : defaultInitiator;
        dom["edit-clone-init-disconnect"].checked = false;
        setValidationMessage(dom["edit-clone-init-msg"], "");
        dom["edit-clone-initiator-modal"].hidden = false;
        if (curMode === "static") {
            dom["edit-clone-init-initiators"].focus();
        }
    }

    function closeEditCloneInitiatorModal() {
        dom["edit-clone-initiator-modal"].hidden = true;
        state.editCloneInitiatorTarget = null;
    }

    async function submitEditCloneInitiator() {
        const cloneLv = state.editCloneInitiatorTarget;
        if (!cloneLv) {
            return;
        }
        const aclMode = dom["edit-clone-init-acl-mode"].value || "static";
        const args = ["set-clone-initiator", "--clone", cloneLv, "--acl-mode", aclMode];
        if (aclMode === "static") {
            const rawInits = String(dom["edit-clone-init-initiators"].value || "")
                .split(",")
                .map((s) => s.trim())
                .filter(Boolean);
            if (!rawInits.length) {
                setValidationMessage(dom["edit-clone-init-msg"], "Enter at least one allowed initiator IQN.", "error");
                return;
            }
            let normInits;
            try {
                normInits = rawInits.map((i) => H.validateIscsiIqn(i, "Initiator IQN"));
            } catch (err) {
                setValidationMessage(dom["edit-clone-init-msg"], err.message, "error");
                return;
            }
            args.push("--initiators", normInits.join(","));
        }
        const targetIqn = dom["edit-clone-init-target"].value || "";
        if (targetIqn) {
            args.push("--target-iqn", targetIqn);
        }
        if (dom["edit-clone-init-disconnect"].checked) {
            args.push("--disconnect-clients");
        }

        state.busyAction = true;
        dom["btn-edit-clone-init-ok"].disabled = true;
        try {
            const res = await runApi(args, { requireAdmin: true });
            closeEditCloneInitiatorModal();
            showToast(res.message || "Updated clone iSCSI initiator ACLs.", "ok");
            await refreshStatus({ quiet: true });
        } catch (err) {
            setValidationMessage(dom["edit-clone-init-msg"], H.formatCockpitError(err), "error");
        } finally {
            state.busyAction = false;
            dom["btn-edit-clone-init-ok"].disabled = false;
            if (state.status) {
                renderAll();
            }
        }
    }

    function openEditMasterInitiatorModal() {
        if (!hasAdminAccess()) {
            showToast("Enable Administrative Access in Cockpit to change master iSCSI initiators.", "warn");
            return;
        }
        const st = state.status;
        if (!st || !st.master) {
            return;
        }
        const m = st.master;
        const iscsi = m.iscsi || {};
        const targets = iscsi.exposed ? (iscsi.targets || []) : (iscsi.saved_targets || []);
        const iqns = H.extractUniqueTargetIqns(targets);
        if (!iqns.length) {
            showToast("No live or saved LIO iSCSI target is configured for the master drive yet.", "warn");
            return;
        }
        const active = Array.isArray(iscsi.active_sessions) && iscsi.active_sessions.length > 0;
        const curMode = iscsi.acl_mode === "demo" ? "demo" : "static";
        const curInits = Array.isArray(iscsi.initiator_iqns) ? iscsi.initiator_iqns : [];

        dom["edit-master-init-summary"].textContent =
            `Volume: ${m.vg}/${m.lv} · Target: ${iqns.join(", ")}` +
            (active ? " · Client session is currently ACTIVE." : (iscsi.exposed ? " · Exposed" : " · Unexposed (saved backup)"));
        dom["edit-master-acl-mode"].value = curMode;
        dom["edit-master-initiators-row"].hidden = curMode !== "static";
        dom["edit-master-initiators"].value = curInits.join(", ");
        dom["edit-master-init-disconnect"].checked = false;
        setValidationMessage(dom["edit-master-init-msg"], "");
        dom["edit-master-initiator-modal"].hidden = false;
        if (curMode === "static") {
            dom["edit-master-initiators"].focus();
        }
    }

    function closeEditMasterInitiatorModal() {
        dom["edit-master-initiator-modal"].hidden = true;
    }

    async function submitEditMasterInitiator() {
        const aclMode = dom["edit-master-acl-mode"].value || "static";
        const args = ["set-master-initiator", "--acl-mode", aclMode];
        if (aclMode === "static") {
            const rawInits = String(dom["edit-master-initiators"].value || "")
                .split(",")
                .map((s) => s.trim())
                .filter(Boolean);
            if (!rawInits.length) {
                setValidationMessage(dom["edit-master-init-msg"], "Enter at least one allowed initiator IQN.", "error");
                return;
            }
            let normInits;
            try {
                normInits = rawInits.map((i) => H.validateIscsiIqn(i, "Initiator IQN"));
            } catch (err) {
                setValidationMessage(dom["edit-master-init-msg"], err.message, "error");
                return;
            }
            args.push("--initiators", normInits.join(","));
        }
        if (dom["edit-master-init-disconnect"].checked) {
            args.push("--disconnect-clients");
        }

        state.busyAction = true;
        dom["btn-edit-master-init-ok"].disabled = true;
        try {
            const res = await runApi(args, { requireAdmin: true });
            closeEditMasterInitiatorModal();
            showToast(res.message || "Updated master iSCSI initiator ACLs.", "ok");
            await refreshStatus({ quiet: true });
        } catch (err) {
            setValidationMessage(dom["edit-master-init-msg"], H.formatCockpitError(err), "error");
        } finally {
            state.busyAction = false;
            dom["btn-edit-master-init-ok"].disabled = false;
            if (state.status) {
                renderAll();
            }
        }
    }

    // --- Storage & Disks Tab ---

    function onStorageTabActivated() {
        // Combine inventory + RAID/SMART health into one API call to avoid redundant scans
        loadStorageStatus({ quiet: true, includeHealth: true });
        if (!state.storageIoPaused) {
            startStorageIoStream();
        }
    }

    async function loadStorageHealth(options) {
        const opts = options || {};
        if (state.storageHealthLoading) {
            return;
        }
        state.storageHealthLoading = true;
        if (dom["btn-storage-health-refresh"]) {
            dom["btn-storage-health-refresh"].disabled = true;
            if (opts.force) {
                dom["btn-storage-health-refresh"].textContent = "Checking SMART...";
            }
        }
        try {
            const args = ["storage-health"];
            if (opts.force) {
                args.push("--force");
            }
            const payload = await runApi(args, { requireAdmin: false });
            state.storageHealthData = payload;
            renderStorageHealthCard();
            if (state.activeTab === "dashboard" && state.status) {
                renderTabDashboard(state.status);
            }
            if (opts.force) {
                showToast("SMART and RAID health check completed.", "success");
            }
        } catch (err) {
            if (!opts.quiet) {
                showToast(`Failed to check RAID/SMART health: ${H.formatCockpitError(err)}`, "error");
            }
        } finally {
            state.storageHealthLoading = false;
            if (dom["btn-storage-health-refresh"]) {
                dom["btn-storage-health-refresh"].disabled = false;
                dom["btn-storage-health-refresh"].textContent = "Check SMART Now";
            }
        }
    }

    function renderStorageHealthCard() {
        const data = state.storageHealthData;
        const badgeEl = dom["storage-raid-overall-badge"];
        const metaEl = dom["storage-smart-cache-meta"];
        const alertEl = dom["storage-health-alert"];
        const raidTbody = dom["storage-raid-health-tbody"];
        const diskTbody = dom["storage-disk-health-tbody"];
        if (!badgeEl || !raidTbody || !diskTbody) {
            return;
        }
        if (!data) {
            return;
        }

        const activeBackend = H.normalizeStorageBackend(
            (state.storageData && state.storageData.paths && state.storageData.paths.storage_backend) ||
            (state.status && state.status.storage_backend) ||
            "lvm"
        );
        const allRaidArrays = Array.isArray(data.raid_arrays) ? data.raid_arrays : [];
        const raidFiltered = H.filterRaidHealthForBackend(allRaidArrays, activeBackend, state.storageShowHidden);
        const raidArrays = raidFiltered.visible;
        const diskRows = Array.isArray(data.disk_health) ? data.disk_health : [];

        // Recompute overall badge for visible backend arrays
        let visOverallStatus = "none";
        let visOverallLabel = activeBackend === "zfs" ? "No ZFS Pools" : "No RAID Arrays";
        if (raidArrays.length > 0) {
            if (raidArrays.some((r) => ["degraded", "failed", "inactive"].includes(String(r.health_status || "")))) {
                visOverallStatus = "degraded";
                visOverallLabel = "Degraded";
            } else if (raidArrays.some((r) => ["rebuilding", "warning"].includes(String(r.health_status || "")))) {
                visOverallStatus = "warning";
                visOverallLabel = "Warning";
            } else {
                visOverallStatus = "healthy";
                visOverallLabel = activeBackend === "zfs" ? "Pool Healthy" : "RAID Healthy";
            }
        }
        badgeEl.className = `pill pill-${H.classifyRaidHealthPillVariant(visOverallStatus)} pill-ml`;
        badgeEl.textContent = visOverallLabel;

        if (metaEl) {
            metaEl.textContent = H.formatSmartCacheSummary(data.smart_cache);
        }

        if (dom["storage-health-hidden-warn"]) {
            if (raidFiltered.hiddenDegraded.length > 0) {
                const names = raidFiltered.hiddenDegraded.map((r) => `${r.name} (${r.health_label || r.health_status})`).join(", ");
                dom["storage-health-hidden-warn"].textContent = `Hidden non-active backend array needs attention: ${names}. Click "Show hidden settings" to inspect.`;
                dom["storage-health-hidden-warn"].hidden = false;
            } else {
                dom["storage-health-hidden-warn"].hidden = true;
                dom["storage-health-hidden-warn"].textContent = "";
            }
        }

        const badRaids = raidArrays.filter((r) =>
            ["degraded", "failed", "inactive", "rebuilding", "warning"].includes(String(r.health_status || ""))
        );
        const badDisks = diskRows.filter((d) => ["failing", "warning"].includes(String(d.health_status || "")));

        if (alertEl) {
            if (badRaids.length > 0 || badDisks.length > 0) {
                const msgs = [];
                for (const r of badRaids) {
                    const reasonStr = (r.health_reasons || []).join("; ");
                    msgs.push(`RAID ${r.name} (${String(r.raid_level || "").toUpperCase()}): ${r.health_label}${reasonStr ? ` — ${reasonStr}` : ""}`);
                }
                for (const d of badDisks) {
                    const reasonStr = (d.warnings || []).join("; ");
                    const serialStr = d.serial ? ` [S/N: ${d.serial}]` : "";
                    msgs.push(`Disk ${d.device}${serialStr}: ${d.health_label}${reasonStr ? ` — ${reasonStr}` : ""}`);
                }
                const hasCritical =
                    badRaids.some((r) => ["degraded", "failed", "inactive"].includes(r.health_status)) ||
                    badDisks.some((d) => d.health_status === "failing");
                alertEl.className = `alert ${hasCritical ? "alert-danger" : "alert-warning"}`;
                alertEl.textContent = msgs.join(" | ");
                alertEl.hidden = false;
            } else {
                alertEl.hidden = true;
                alertEl.textContent = "";
            }
        }

        // 1. Unified RAID Array Health table
        if (!raidArrays.length) {
            const tr = document.createElement("tr");
            const td = document.createElement("td");
            td.colSpan = 6;
            td.className = "empty-cell";
            td.textContent = "No MD RAID or LVM RAID arrays detected.";
            tr.appendChild(td);
            raidTbody.replaceChildren(tr);
        } else {
            const rows = raidArrays.map((r) => {
                const tr = document.createElement("tr");

                const tdName = document.createElement("td");
                const code = document.createElement("code");
                code.textContent = r.name;
                tdName.appendChild(code);
                if (r.vg_name && r.kind === "mdraid") {
                    tdName.appendChild(createPill(`VG: ${r.vg_name}`, "info", "pill-ml"));
                }

                const tdType = document.createElement("td");
                const kindLabel = r.kind === "zfs" ? "ZFS" : r.kind === "mdraid" ? "MD" : "LVM";
                tdType.appendChild(
                    createPill(
                        `${kindLabel} ${String(r.raid_level || "raid").toUpperCase()}`,
                        String(r.raid_level || "").startsWith("raid0") ? "warn" : "info"
                    )
                );

                const tdStatus = document.createElement("td");
                tdStatus.appendChild(
                    createPill(
                        r.health_label || r.health_status || "Unknown",
                        H.classifyRaidHealthPillVariant(r.health_status)
                    )
                );

                const tdMembers = document.createElement("td");
                const ratioText =
                    r.raid_devices > 0
                        ? `${r.active_devices}/${r.raid_devices} active`
                        : `${(r.members || []).length} member(s)`;
                const ratioDiv = document.createElement("div");
                ratioDiv.textContent = ratioText + (r.spare_devices > 0 ? ` · ${r.spare_devices} spare` : "");
                tdMembers.appendChild(ratioDiv);
                if (r.failed_devices > 0) {
                    const fDiv = document.createElement("div");
                    fDiv.className = "helper-text";
                    fDiv.textContent = `${r.failed_devices} failed`;
                    tdMembers.appendChild(fDiv);
                }

                const tdSync = document.createElement("td");
                const syncParts = [];
                if (r.sync_action) {
                    const pct = typeof r.sync_percent === "number" ? ` ${r.sync_percent.toFixed(1)}%` : "";
                    syncParts.push(`${r.sync_action}${pct}`);
                }
                if (typeof r.mismatch_cnt === "number" && r.mismatch_cnt > 0) {
                    syncParts.push(`${r.mismatch_cnt} mismatch(es)`);
                }
                tdSync.textContent = syncParts.length ? syncParts.join(" · ") : "Clean";

                const tdDiag = document.createElement("td");
                const reasons = Array.isArray(r.health_reasons) ? r.health_reasons : [];
                if (reasons.length) {
                    tdDiag.textContent = reasons.join("; ");
                } else {
                    tdDiag.className = "helper-text";
                    tdDiag.textContent = "No faults detected";
                }

                tr.append(tdName, tdType, tdStatus, tdMembers, tdSync, tdDiag);
                return tr;
            });
            raidTbody.replaceChildren(...rows);
        }

        // 2. Predictive Disk Health (SMART / NVMe) table
        if (!diskRows.length) {
            const tr = document.createElement("tr");
            const td = document.createElement("td");
            td.colSpan = 6;
            td.className = "empty-cell";
            td.textContent = "No physical disks detected.";
            tr.appendChild(td);
            diskTbody.replaceChildren(tr);
        } else {
            const rows = diskRows.map((d) => {
                const tr = document.createElement("tr");

                const tdDisk = document.createElement("td");
                const code = document.createElement("code");
                code.textContent = d.device;
                tdDisk.appendChild(code);
                tdDisk.appendChild(createPill(String(d.media || "hdd").toUpperCase(), "neutral", "pill-ml"));
                const metaParts = [];
                if (d.model) {
                    metaParts.push(d.model);
                }
                if (d.serial) {
                    metaParts.push(`S/N ${d.serial}`);
                }
                if (metaParts.length) {
                    const sub = document.createElement("div");
                    sub.className = "helper-text";
                    sub.textContent = metaParts.join(" · ");
                    tdDisk.appendChild(sub);
                }

                const tdRole = document.createElement("td");
                const roles = Array.isArray(d.roles) ? d.roles : [];
                if (roles.length) {
                    tdRole.textContent = roles.join(", ");
                } else {
                    tdRole.className = "helper-text";
                    tdRole.textContent = "Not in LVM VG";
                }

                const tdHealth = document.createElement("td");
                tdHealth.appendChild(
                    createPill(
                        d.health_label || d.health_status || "Unavailable",
                        H.classifySmartHealthPillVariant(d.health_status)
                    )
                );

                const tdTemp = document.createElement("td");
                tdTemp.className = "col-num";
                tdTemp.textContent =
                    typeof d.temperature_c === "number" ? `${d.temperature_c} °C` : "-";

                const tdInd = document.createElement("td");
                tdInd.textContent = H.formatSmartIndicatorsSummary(d);
                if (typeof d.power_on_hours === "number" && d.power_on_hours > 0) {
                    const poh = document.createElement("div");
                    poh.className = "helper-text";
                    poh.textContent = `${d.power_on_hours.toLocaleString("en-US")} power-on hrs`;
                    tdInd.appendChild(poh);
                }

                const tdDiag = document.createElement("td");
                const warns = Array.isArray(d.warnings) ? d.warnings : [];
                if (warns.length) {
                    tdDiag.textContent = warns.join("; ");
                } else if (d.error) {
                    tdDiag.className = "helper-text";
                    tdDiag.textContent = d.error;
                } else if (d.health_status === "healthy") {
                    tdDiag.className = "helper-text";
                    tdDiag.textContent = "No predictive failure signs";
                } else {
                    tdDiag.className = "helper-text";
                    tdDiag.textContent = "-";
                }

                tr.append(tdDisk, tdRole, tdHealth, tdTemp, tdInd, tdDiag);
                return tr;
            });
            diskTbody.replaceChildren(...rows);
        }
    }

    function syncStorageIoVgOptions(vgsList, defaultVg) {
        const sel = dom["storage-io-vg-select"];
        if (!sel) {
            return;
        }
        const activeBackend = H.normalizeStorageBackend(
            (state.storageData && state.storageData.paths && state.storageData.paths.storage_backend) ||
            (state.status && state.status.storage_backend) ||
            "lvm"
        );
        const allNames = (Array.isArray(vgsList) ? vgsList : [])
            .map((v) => (typeof v === "string" ? v : v && v.vg_name ? String(v.vg_name) : ""))
            .filter(Boolean);
        const names = state.storageShowHidden
            ? allNames
            : allNames.filter((n) => (activeBackend === "zfs" ? n.startsWith("zfs:") : !n.startsWith("zfs:")));
        const unique = Array.from(new Set(names)).sort();

        let vgFilterAutoChanged = false;
        if (
            !state.storageShowHidden &&
            state.storageIoVgFilter &&
            !unique.includes(state.storageIoVgFilter)
        ) {
            state.storageIoVgFilter = defaultVg && unique.includes(defaultVg) ? defaultVg : (unique[0] || "");
            vgFilterAutoChanged = true;
        } else if (!state.storageIoVgInitialized && unique.length > 0) {
            state.storageIoVgInitialized = true;
            if (defaultVg && unique.includes(defaultVg)) {
                if (state.storageIoVgFilter !== defaultVg) {
                    vgFilterAutoChanged = true;
                }
                state.storageIoVgFilter = defaultVg;
            }
        }

        const currentValues = Array.from(sel.options).map((o) => o.value);
        const desiredValues = ["", ...unique];
        const allLabel = state.storageShowHidden
            ? "All Pools & VGs"
            : activeBackend === "zfs"
              ? "All ZFS Pools"
              : "All Volume Groups";
        if (
            currentValues.length !== desiredValues.length ||
            currentValues.some((v, idx) => v !== desiredValues[idx]) ||
            (sel.options[0] && sel.options[0].textContent !== allLabel)
        ) {
            const opts = [
                (() => {
                    const o = document.createElement("option");
                    o.value = "";
                    o.textContent = allLabel;
                    return o;
                })(),
                ...unique.map((vg) => {
                    const o = document.createElement("option");
                    o.value = vg;
                    o.textContent = vg.startsWith("zfs:") ? `ZFS: ${vg.slice(4)}` : `VG: ${vg}`;
                    return o;
                }),
            ];
            sel.replaceChildren(...opts);
        }
        sel.value = unique.includes(state.storageIoVgFilter) ? state.storageIoVgFilter : "";
        if (
            vgFilterAutoChanged &&
            state.storageIoStream &&
            state.storageIoStreamVg !== state.storageIoVgFilter
        ) {
            startStorageIoStream();
        }
    }

    function updateStorageIoStatusBadge() {
        const badge = dom["storage-io-live-badge"];
        const btn = dom["btn-storage-io-toggle"];
        if (badge) {
            if (state.storageIoPaused) {
                badge.className = "pill pill-warn pill-ml";
                badge.textContent = "Paused";
            } else if (state.storageIoStream) {
                badge.className = "pill pill-ok pill-ml";
                badge.textContent = "Live · 1s";
            } else {
                badge.className = "pill pill-neutral pill-ml";
                badge.textContent = "Stopped";
            }
        }
        if (btn) {
            btn.textContent = state.storageIoPaused ? "Resume" : "Pause";
        }
        if (window.NasDashboardUi && typeof window.NasDashboardUi.updateDiskIoHeaderBadges === "function") {
            window.NasDashboardUi.updateDiskIoHeaderBadges();
        }
    }

    function toggleStorageIoPause() {
        state.storageIoPaused = !state.storageIoPaused;
        if (state.storageIoPaused) {
            stopStorageIoStream();
        } else {
            startStorageIoStream();
        }
    }

    function stopStorageIoStream() {
        if (state.storageIoStream) {
            const proc = state.storageIoStream;
            state.storageIoStream = null;
            try {
                proc.close("terminated");
            } catch (_err) {
                // ignore
            }
        }
        state.storageIoBuffer = "";
        updateStorageIoStatusBadge();
    }

    function startStorageIoStream() {
        if ((state.activeTab !== "storage" && state.activeTab !== "dashboard") || state.storageIoPaused || document.hidden) {
            return;
        }
        if (typeof cockpit === "undefined") {
            return;
        }
        stopStorageIoStream();

        const activeBackend = H.normalizeStorageBackend(
            (state.storageData && state.storageData.paths && state.storageData.paths.storage_backend) ||
            (state.status && state.status.storage_backend) ||
            "lvm"
        );
        let effFilter = state.storageIoVgFilter || "";
        if (!effFilter && !state.storageShowHidden && !state.storageIoUserChoseAll) {
            const st = state.status || {};
            const pathsInfo = (state.storageData && state.storageData.paths) || {};
            const invVgs = Array.isArray(state.storageData && state.storageData.vgs)
                ? state.storageData.vgs.map((v) => String(v.vg_name || ""))
                : [];
            const invZfsPools = Array.isArray(state.storageData && state.storageData.zfs && state.storageData.zfs.pools)
                ? state.storageData.zfs.pools.map((p) => String(p.name || ""))
                : [];
            if (activeBackend === "zfs") {
                const zp = pathsInfo.zfs_pool || (st.system && st.system.zfs_pool) || "";
                if (zp && (!invZfsPools.length || invZfsPools.includes(zp))) {
                    effFilter = `zfs:${zp}`;
                }
            } else {
                const vg = pathsInfo.vg || (st.master && st.master.vg) || "";
                if (vg && (!invVgs.length || invVgs.includes(vg))) {
                    effFilter = vg;
                }
            }
        }

        const args = [
            state.config.pythonBin,
            state.config.apiScript,
            "--cockpit",
            "storage-disk-activity",
            "--stream",
            "--interval",
            "1.0",
        ];
        if (effFilter) {
            args.push("--vg", effFilter);
        }
        if ((state.storageIoStreamVg || "") !== effFilter) {
            state.storageIoLastSample = null;
            if (
                window.NasDashboardUi &&
                typeof window.NasDashboardUi.resetIoHistory === "function"
            ) {
                window.NasDashboardUi.resetIoHistory();
            }
        }

        const proc = cockpit.spawn(args, {
            superuser: "try",
            err: "message",
            environ: ["PYTHONDONTWRITEBYTECODE=1", "PYTHONUNBUFFERED=1"],
        });
        state.storageIoStream = proc;
        state.storageIoStreamVg = effFilter;
        state.storageIoBuffer = "";
        updateStorageIoStatusBadge();

        proc.stream((chunk) => {
            if (state.storageIoStream !== proc) {
                return;
            }
            state.storageIoBuffer += chunk;
            if (state.storageIoBuffer.length > 262144) {
                state.storageIoBuffer = state.storageIoBuffer.slice(-65536);
            }
            let nlIdx = state.storageIoBuffer.indexOf("\n");
            while (nlIdx !== -1) {
                const line = state.storageIoBuffer.slice(0, nlIdx).trim();
                state.storageIoBuffer = state.storageIoBuffer.slice(nlIdx + 1);
                if (line) {
                    try {
                        const parsed = JSON.parse(line);
                        if (parsed && parsed.ok) {
                            state.storageIoLastSample = parsed;
                            const pathsInfo = (state.storageData && state.storageData.paths) || {};
                            const isZfsNow = H.normalizeStorageBackend(
                                pathsInfo.storage_backend || (state.status && state.status.storage_backend)
                            ) === "zfs";
                            const cfgVg = isZfsNow
                                ? (pathsInfo.zfs_pool ? `zfs:${pathsInfo.zfs_pool}` : "")
                                : (pathsInfo.vg || (state.status && state.status.master && state.status.master.vg) || "");
                            syncStorageIoVgOptions(parsed.vgs, cfgVg);
                            renderStorageIoTable(parsed);
                            if (window.NasDashboardUi && typeof window.NasDashboardUi.pushDiskIoSample === "function") {
                                window.NasDashboardUi.pushDiskIoSample(parsed);
                            }
                        }
                    } catch (_parseErr) {
                        // ignore partial/non-JSON lines
                    }
                }
                nlIdx = state.storageIoBuffer.indexOf("\n");
            }
        });

        proc.catch((err) => {
            if (state.storageIoStream !== proc) {
                return;
            }
            state.storageIoStream = null;
            updateStorageIoStatusBadge();
            if (err && err.problem !== "terminated") {
                const errText = `Disk activity stream stopped: ${H.formatCockpitError(err)}`;
                if (state.activeTab === "storage") {
                    const tbody = dom["storage-io-tbody"];
                    if (tbody) {
                        const tr = document.createElement("tr");
                        const td = document.createElement("td");
                        td.colSpan = 6;
                        td.className = "empty-cell";
                        td.textContent = errText;
                        tr.appendChild(td);
                        tbody.replaceChildren(tr);
                    }
                }
                if (window.NasDashboardUi && typeof window.NasDashboardUi.showDiskIoError === "function") {
                    window.NasDashboardUi.showDiskIoError(errText);
                }
            }
        });
    }

    // -----------------------------------------------------------------------
    // Per-Client / All-Client Disk I/O & Shared Cache Stream
    // -----------------------------------------------------------------------

    function toggleCloneIoPause() {
        state.cloneIoPaused = !state.cloneIoPaused;
        if (state.cloneIoPaused) {
            stopCloneIoStream();
        } else {
            startCloneIoStream();
        }
        updateCloneIoStatusBadge();
    }

    function stopCloneIoStream() {
        if (state.cloneIoStream) {
            const proc = state.cloneIoStream;
            state.cloneIoStream = null;
            try {
                proc.close("terminated");
            } catch (_err) {
                // ignore
            }
        }
        state.cloneIoBuffer = "";
        updateCloneIoStatusBadge();
    }

    function startCloneIoStream() {
        if ((state.activeTab !== "dashboard" && state.activeTab !== "clones") || state.cloneIoPaused || document.hidden) {
            return;
        }
        if (typeof cockpit === "undefined") {
            return;
        }
        stopCloneIoStream();

        const args = [
            state.config.pythonBin,
            state.config.apiScript,
            "--cockpit",
            "clone-activity",
            "--stream",
            "--interval",
            "1.0",
        ];
        const proc = cockpit.spawn(args, {
            superuser: "try",
            err: "message",
            environ: ["PYTHONDONTWRITEBYTECODE=1", "PYTHONUNBUFFERED=1"],
        });
        state.cloneIoStream = proc;
        state.cloneIoBuffer = "";
        updateCloneIoStatusBadge();

        proc.stream((chunk) => {
            if (state.cloneIoStream !== proc) {
                return;
            }
            state.cloneIoBuffer += chunk;
            if (state.cloneIoBuffer.length > 262144) {
                state.cloneIoBuffer = state.cloneIoBuffer.slice(-65536);
            }
            let nlIdx = state.cloneIoBuffer.indexOf("\n");
            while (nlIdx !== -1) {
                const line = state.cloneIoBuffer.slice(0, nlIdx).trim();
                state.cloneIoBuffer = state.cloneIoBuffer.slice(nlIdx + 1);
                if (line) {
                    try {
                        const parsed = JSON.parse(line);
                        if (parsed && parsed.ok) {
                            state.cloneIoLastSample = parsed;
                            renderClonesIoSummary(parsed);
                            updateClonesIoTable(parsed);
                            if (window.NasDashboardUi && typeof window.NasDashboardUi.pushCloneIoSample === "function") {
                                window.NasDashboardUi.pushCloneIoSample(parsed);
                            }
                        }
                    } catch (_parseErr) {
                        // ignore partial/non-JSON lines
                    }
                }
                nlIdx = state.cloneIoBuffer.indexOf("\n");
            }
        });

        proc.catch((err) => {
            if (state.cloneIoStream !== proc) {
                return;
            }
            state.cloneIoStream = null;
            state.cloneIoBuffer = "";
            updateCloneIoStatusBadge();
            if (err && err.problem !== "terminated") {
                const msg = `Per-client I/O stream stopped: ${H.formatCockpitError(err)}`;
                showClonesIoError(msg);
                if (window.NasDashboardUi && typeof window.NasDashboardUi.showCloneIoError === "function") {
                    window.NasDashboardUi.showCloneIoError(msg);
                }
            }
        });
    }

    function renderStorageIoTable(sample) {
        const tbody = dom["storage-io-tbody"];
        const tfoot = dom["storage-io-tfoot"];
        if (!tbody) {
            return;
        }
        const disks = Array.isArray(sample && sample.disks) ? sample.disks : [];
        if (!disks.length) {
            const tr = document.createElement("tr");
            const td = document.createElement("td");
            td.colSpan = 6;
            td.className = "empty-cell";
            const activeBackend = H.normalizeStorageBackend(
                (state.storageData && state.storageData.paths && state.storageData.paths.storage_backend) ||
                (state.status && state.status.storage_backend) ||
                "lvm"
            );
            const effScope = state.storageIoStreamVg || state.storageIoVgFilter || "";
            if (effScope) {
                td.textContent = effScope.startsWith("zfs:")
                    ? `No physical disks found backing ZFS pool "${effScope.slice(4)}".`
                    : `No physical disks found backing Volume Group "${effScope}".`;
            } else {
                td.textContent = activeBackend === "zfs"
                    ? "No OpenZFS pool disks detected yet."
                    : "No LVM Volume Group disks detected yet.";
            }
            tr.appendChild(td);
            tbody.replaceChildren(tr);
            if (tfoot) {
                tfoot.hidden = true;
                tfoot.replaceChildren();
            }
            return;
        }

        const rows = disks.map((d) => {
            const tr = document.createElement("tr");

            const tdDisk = document.createElement("td");
            const code = document.createElement("code");
            code.textContent = d.device || d.disk_name;
            tdDisk.appendChild(code);
            tdDisk.appendChild(createPill(String(d.media || "disk").toUpperCase(), "neutral", "pill-ml"));
            if (d.model) {
                const sub = document.createElement("div");
                sub.className = "helper-text";
                sub.textContent = d.model;
                tdDisk.appendChild(sub);
            }

            const tdVg = document.createElement("td");
            tdVg.appendChild(createPill(d.vg_name || "-", "info"));
            if (d.role) {
                const sub = document.createElement("div");
                sub.className = "helper-text";
                sub.textContent = d.role;
                tdVg.appendChild(sub);
            }

            const tdRead = document.createElement("td");
            tdRead.className = "col-num";
            const rBps = Number(d.read_bytes_per_sec) || 0;
            const rSpan = document.createElement("span");
            rSpan.textContent = H.formatThroughput(rBps);
            if (rBps > 0) {
                rSpan.className = "io-metric-active";
            }
            tdRead.appendChild(rSpan);

            const tdWrite = document.createElement("td");
            tdWrite.className = "col-num";
            const wBps = Number(d.write_bytes_per_sec) || 0;
            const wSpan = document.createElement("span");
            wSpan.textContent = H.formatThroughput(wBps);
            if (wBps > 0) {
                wSpan.className = "io-metric-active";
            }
            tdWrite.appendChild(wSpan);

            const tdIops = document.createElement("td");
            tdIops.className = "col-num";
            const totIops = Number(d.total_iops) || 0;
            const iopsSpan = document.createElement("span");
            iopsSpan.textContent = `${H.formatIops(totIops)} IOPS`;
            if (totIops > 0) {
                iopsSpan.className = "io-metric-active";
            }
            const iopsSub = document.createElement("span");
            iopsSub.className = "io-sub-metric";
            iopsSub.textContent = `R ${H.formatIops(d.read_iops)} · W ${H.formatIops(d.write_iops)}`;
            tdIops.append(iopsSpan, iopsSub);

            const tdUtil = document.createElement("td");
            tdUtil.className = "col-num";
            const utilPct = Number(d.util_percent) || 0;
            const qd = Number(d.queue_depth) || 0;
            tdUtil.textContent = `${utilPct.toFixed(0)}%`;
            const qSub = document.createElement("span");
            qSub.className = "io-sub-metric";
            qSub.textContent = `QD ${qd}`;
            tdUtil.appendChild(qSub);

            tr.append(tdDisk, tdVg, tdRead, tdWrite, tdIops, tdUtil);
            return tr;
        });
        tbody.replaceChildren(...rows);

        if (tfoot && sample && sample.totals) {
            const t = sample.totals;
            const tr = document.createElement("tr");

            const tdLbl = document.createElement("td");
            tdLbl.colSpan = 2;
            tdLbl.textContent = `Total (${disks.length} disk${disks.length === 1 ? "" : "s"})`;

            const tdTotR = document.createElement("td");
            tdTotR.className = "col-num";
            tdTotR.textContent = H.formatThroughput(t.read_bytes_per_sec);

            const tdTotW = document.createElement("td");
            tdTotW.className = "col-num";
            tdTotW.textContent = H.formatThroughput(t.write_bytes_per_sec);

            const tdTotIops = document.createElement("td");
            tdTotIops.className = "col-num";
            tdTotIops.textContent = `${H.formatIops(t.total_iops)} IOPS`;
            const sub = document.createElement("span");
            sub.className = "io-sub-metric";
            sub.textContent = `R ${H.formatIops(t.read_iops)} · W ${H.formatIops(t.write_iops)}`;
            tdTotIops.appendChild(sub);

            const tdEmpty = document.createElement("td");
            tdEmpty.className = "col-num";
            tdEmpty.textContent = "-";

            tr.append(tdLbl, tdTotR, tdTotW, tdTotIops, tdEmpty);
            tfoot.replaceChildren(tr);
            tfoot.hidden = false;
        }
    }

    function clearStorageBusy() {
        state.busyAction = false;
        if (state.activeTab === "storage" && state.status) {
            renderTabStorage(state.status);
        }
    }

    async function loadStorageStatus(options) {
        const opts = options || {};
        if (state.storageLoading) {
            const prev = state.storagePendingOpts || { quiet: true, includeHealth: false };
            state.storagePendingOpts = {
                quiet: Boolean(prev.quiet) && Boolean(opts.quiet),
                includeHealth: Boolean(prev.includeHealth) || Boolean(opts.includeHealth),
            };
            if (!state.storagePendingPromise && state.storageInFlight) {
                const runFollowup = () => {
                    const nextOpts = state.storagePendingOpts;
                    state.storagePendingOpts = null;
                    state.storagePendingPromise = null;
                    if (nextOpts) {
                        return loadStorageStatus(nextOpts);
                    }
                    return undefined;
                };
                state.storagePendingPromise = state.storageInFlight.then(runFollowup, runFollowup);
            }
            return state.storagePendingPromise;
        }
        state.storageLoading = true;
        state.storageInFlight = (async () => {
            try {
                const args = ["storage-status"];
                if (opts.includeHealth) {
                    args.push("--include-health");
                }
                const payload = await runApi(args, { requireAdmin: false });
                state.storageData = payload;
                state.storageLoadedOnce = true;
                if (payload && payload.health && typeof payload.health === "object") {
                    state.storageHealthData = payload.health;
                }
                if (!state.storagePathsDirty) {
                    syncStoragePathsForm();
                }
                renderTabStorage(state.status);
                if (payload && payload.health) {
                    renderStorageHealthCard();
                }
                if (state.activeTab === "dashboard" && state.status) {
                    renderTabDashboard(state.status);
                }
            } catch (err) {
                if (!opts.quiet) {
                    showToast(`Failed to load storage inventory: ${H.formatCockpitError(err)}`, "error");
                }
            } finally {
                state.storageLoading = false;
                state.storageInFlight = null;
            }
        })();
        return state.storageInFlight;
    }

    function syncStoragePathsForm() {
        const p = (state.storageData && state.storageData.paths) || null;
        const st = state.status;
        if (!p && !st) {
            return;
        }
        if (dom["storage-cfg-backend"]) {
            dom["storage-cfg-backend"].value =
                (p && p.storage_backend) || (st && st.storage_backend) || "lvm";
        }
        if (dom["storage-cfg-zfs-pool"]) {
            dom["storage-cfg-zfs-pool"].value =
                (p && p.zfs_pool) || (st && st.system && st.system.zfs_pool) || "";
        }
        if (dom["storage-cfg-zfs-parent"]) {
            dom["storage-cfg-zfs-parent"].value =
                (p && p.zfs_parent_dataset) || (st && st.system && st.system.zfs_parent_dataset) || "";
        }
        if (dom["storage-cfg-zfs-max-pct"]) {
            dom["storage-cfg-zfs-max-pct"].value = String(
                (p && p.zfs_max_pool_pct) || (st && st.system && st.system.zfs_max_pool_pct) || 85
            );
        }
        if (dom["storage-cfg-zfs-snap-keep"]) {
            dom["storage-cfg-zfs-snap-keep"].value = String(
                (p && p.zfs_snap_keep) || (st && st.system && st.system.zfs_snap_keep) || 3
            );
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
        syncStoragePathsBackendFields();
    }

    function syncStoragePathsBackendFields() {
        const sel = dom["storage-cfg-backend"];
        if (!sel) return;
        const formCard = sel.closest("article, details, .card");
        if (!formCard) return;
        const draftBackend = H.normalizeStorageBackend(sel.value || "lvm");
        const isZfsDraft = draftBackend === "zfs";
        const showHidden = Boolean(state.storageShowHidden);
        const scoped = formCard.querySelectorAll("[data-backend-scope]");
        for (const node of scoped) {
            const belongs = H.isStorageElementVisibleForBackend(
                node.dataset.backendScope || "",
                draftBackend,
                false
            );
            node.hidden = !(belongs || showHidden);
            node.classList.toggle("is-revealed-hidden", showHidden && !belongs);
        }
        if (dom["storage-cfg-master-lv-label"]) {
            dom["storage-cfg-master-lv-label"].textContent = isZfsDraft ? "Master ZVOL" : "Master LV";
        }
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

    function applyStorageBackendVisibility(activeBackend) {
        const panel = dom["panel-storage"];
        if (!panel) {
            return;
        }
        const backend = H.normalizeStorageBackend(activeBackend);
        const isZfs = backend === "zfs";
        const showHidden = Boolean(state.storageShowHidden);

        let hiddenCount = 0;
        const scopedEls = panel.querySelectorAll("[data-backend-scope], [data-hidden-setting]");
        for (const node of scopedEls) {
            const scope = node.dataset.backendScope || "";
            const alwaysHiddenSetting = node.dataset.hiddenSetting === "true";
            const belongsToActive = alwaysHiddenSetting
                ? false
                : H.isStorageElementVisibleForBackend(scope, backend, false);
            if (!belongsToActive) {
                hiddenCount += 1;
            }
            const visible = belongsToActive || showHidden;
            node.hidden = !visible;
            node.classList.toggle("is-revealed-hidden", showHidden && !belongsToActive);
        }

        if (dom["storage-active-backend-pill"]) {
            setPill(
                dom["storage-active-backend-pill"],
                isZfs ? "Backend: OpenZFS" : "Backend: LVM Thin Pool",
                "info"
            );
        }
        if (dom["storage-toolbar-desc"]) {
            dom["storage-toolbar-desc"].textContent = showHidden
                ? "Showing all settings including hidden non-active backend controls."
                : isZfs
                  ? "Showing OpenZFS pools, ZVOLs, ARC/L2ARC cache, disks, and mounts."
                  : "Showing LVM VGs/LVs, software RAID, SSD cache, disks, and mounts.";
        }
        if (dom["btn-storage-toggle-hidden"]) {
            dom["btn-storage-toggle-hidden"].setAttribute("aria-pressed", showHidden ? "true" : "false");
            dom["btn-storage-toggle-hidden"].className = showHidden ? "btn btn-secondary" : "btn btn-ghost";
            const badge = dom["storage-hidden-count-badge"];
            dom["btn-storage-toggle-hidden"].textContent = showHidden
                ? "Hide extra settings"
                : "Show hidden settings";
            if (badge) {
                badge.textContent = String(hiddenCount);
                badge.hidden = showHidden || hiddenCount === 0;
                dom["btn-storage-toggle-hidden"].appendChild(badge);
            }
        }
        if (dom["storage-cfg-master-lv-label"]) {
            dom["storage-cfg-master-lv-label"].textContent = isZfs ? "Master ZVOL" : "Master LV";
        }
        if (dom["storage-io-col-vg"]) {
            dom["storage-io-col-vg"].textContent = isZfs ? "Pool / Role" : "VG / Role";
        }
        if (dom["storage-disks-col-fs"]) {
            dom["storage-disks-col-fs"].textContent = isZfs ? "FS / ZFS" : "FS / LVM";
        }
        if (dom["storage-health-title"]) {
            dom["storage-health-title"].textContent = isZfs
                ? "Health (ZFS Pools & SMART)"
                : "Health (RAID & SMART)";
        }
        if (dom["storage-raid-health-heading"]) {
            dom["storage-raid-health-heading"].textContent = showHidden
                ? "Pool & RAID Health"
                : isZfs
                  ? "ZFS Pool Health"
                  : "RAID Health";
        }
        if (state.storagePathsDirty) {
            syncStoragePathsBackendFields();
        }
    }

    function renderTabStorage(st) {
        const canEdit = hasAdminAccess();
        renderMasterIscsiControls(st);
        const actionBusy = state.busyAction;
        const gameJobBusy = state.busyAction || isJobRunning();
        const inv = state.storageData;

        const activeBackend = H.normalizeStorageBackend(
            (inv && inv.paths && inv.paths.storage_backend) || (st && st.storage_backend) || "lvm"
        );
        applyStorageBackendVisibility(activeBackend);

        dom["storage-paths-dirty-badge"].hidden = !state.storagePathsDirty;
        dom["btn-storage-paths-save"].disabled = !canEdit || gameJobBusy;
        dom["btn-storage-paths-reset"].disabled = !state.storagePathsDirty || actionBusy;
        dom["btn-storage-mount-open"].disabled = !canEdit || actionBusy;
        if (dom["btn-storage-disks-open-zfs-pool"]) {
            const zfsToolsAvail = Boolean(
                (inv && inv.zfs && inv.zfs.available) || (inv && inv.tools && inv.tools.zpool && inv.tools.zfs)
            );
            dom["btn-storage-disks-open-zfs-pool"].disabled = !canEdit || actionBusy || !zfsToolsAvail;
        }
        if (dom["btn-storage-setup-staging"]) {
            dom["btn-storage-setup-staging"].disabled = !canEdit || gameJobBusy;
        }
        if (dom["btn-storage-open-part-plan"]) {
            dom["btn-storage-open-part-plan"].disabled = !canEdit || actionBusy;
        }
        dom["btn-storage-open-create-raid"].disabled = !canEdit || actionBusy;
        dom["btn-storage-md-create-open"].disabled = !canEdit || actionBusy;
        dom["btn-storage-setup-mode-enter"].disabled = !canEdit || gameJobBusy;
        dom["btn-storage-setup-mode-exit"].disabled = !canEdit || gameJobBusy;
        dom["btn-storage-open-format"].disabled = !canEdit || actionBusy;
        dom["btn-storage-open-raid-wizard"].disabled = !canEdit || actionBusy;
        dom["btn-storage-open-vg"].disabled = !canEdit || actionBusy;
        dom["btn-storage-open-lv"].disabled = !canEdit || actionBusy;
        dom["btn-storage-open-cache"].disabled = !canEdit || actionBusy;

        renderStorageSetupModeBanner(st, inv, canEdit, gameJobBusy);

        if (!inv) {
            if (!state.storageLoading && st && state.activeTab === "storage") {
                loadStorageStatus({ quiet: true });
            }
            return;
        }

        renderStorageChecklist(st, inv, canEdit, actionBusy, gameJobBusy);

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

        renderStorageDisksTable(inv, canEdit, actionBusy, gameJobBusy);
        renderStorageMdArraysTable(inv, canEdit, actionBusy, gameJobBusy);
        renderStorageVgsAndLvs(inv, canEdit, actionBusy, gameJobBusy);
        if (window.NasZfsUi && typeof window.NasZfsUi.renderZfsStorage === "function") {
            window.NasZfsUi.renderZfsStorage(st, inv, canEdit, actionBusy, gameJobBusy);
        }
        renderStorageCacheTable(inv, canEdit, actionBusy, gameJobBusy);
        renderStorageHostMountsTable(inv, canEdit, actionBusy, gameJobBusy);
        const zfsPoolsForIo = Array.isArray(inv.zfs && inv.zfs.pools)
            ? inv.zfs.pools.map((zp) => `zfs:${zp.name}`)
            : [];
        const ioDefault =
            pathsInfo.storage_backend === "zfs" && pathsInfo.zfs_pool
                ? `zfs:${pathsInfo.zfs_pool}`
                : pathsInfo.vg || "";
        syncStorageIoVgOptions([...vgs, ...zfsPoolsForIo], ioDefault);
        if (state.storageHealthData) {
            renderStorageHealthCard();
        }
    }

    function renderStorageSetupModeBanner(st, inv, canEdit, gameJobBusy) {
        const smInfo = (inv && inv.setup_mode) || (st && st.setup_mode) || {};
        const active = Boolean(smInfo.active);
        dom["storage-setup-mode-banner"].hidden = !active;
        dom["btn-storage-setup-mode-enter"].textContent = active ? "Re-run Setup Mode..." : "Setup Mode...";
        dom["btn-storage-setup-mode-exit"].disabled = !canEdit || gameJobBusy || !active;
        if (active) {
            const parts = [];
            if (Array.isArray(smInfo.stopped_timers) && smInfo.stopped_timers.length) {
                parts.push(`${smInfo.stopped_timers.length} timer(s) paused`);
            }
            if (smInfo.stopped_watcher) {
                parts.push("clone watcher paused");
            }
            if (Array.isArray(smInfo.unexposed_targets) && smInfo.unexposed_targets.length) {
                parts.push(`${smInfo.unexposed_targets.length} iSCSI target(s) unexposed`);
            }
            if (Array.isArray(smInfo.unmounted_paths) && smInfo.unmounted_paths.length) {
                parts.push(`${smInfo.unmounted_paths.length} mount(s) released`);
            }
            if (Array.isArray(smInfo.deactivated_vgs) && smInfo.deactivated_vgs.length) {
                parts.push(`VG(s) deactivated: ${smInfo.deactivated_vgs.join(", ")}`);
            }
            if (Array.isArray(smInfo.stopped_md_arrays) && smInfo.stopped_md_arrays.length) {
                parts.push(`MD stopped: ${smInfo.stopped_md_arrays.join(", ")}`);
            }
            if (smInfo.entered_at_iso) {
                parts.push(`since ${smInfo.entered_at_iso}`);
            }
            dom["storage-setup-mode-text"].textContent =
                parts.join(" · ") || "Update schedules and active game mounts are paused for disk setup.";
        }
    }

    function renderVisualBarInto(barEl, legendEl, segments) {
        if (!barEl) {
            return;
        }
        const segs = Array.isArray(segments) ? segments : [];
        const barChildren = [];
        const legendChildren = [];
        const colorByRole = {
            os: "seg-os",
            protected: "seg-os",
            lvm: "seg-lvm",
            primary: "seg-primary",
            ext4: "seg-ext4",
            staging: "seg-staging",
            ntfs: "seg-ntfs",
            cache: "seg-cache",
            extra: "seg-extra",
            meta: "seg-meta",
            empty: "seg-empty",
            free: "seg-free",
        };
        for (const s of segs) {
            const pct = Math.max(0, Number(s.pct || 0));
            if (pct <= 0 && !s.bytes && !s.rawBytes) {
                continue;
            }
            const segCls = s.cssClass || colorByRole[s.segKind || s.role || s.kind] || "seg-empty";
            const div = document.createElement("div");
            div.className = `disk-seg ${segCls}`;
            div.style.width = `${Math.max(1.5, Math.min(100, pct)).toFixed(2)}%`;
            const bytesVal = s.rawBytes !== undefined ? s.rawBytes : s.bytes;
            const sizeText = s.sizeText || H.formatStorageSize(bytesVal);
            div.dataset.tip = `Partition / Space Segment\n\n${s.label || s.role || "segment"}: ${sizeText}`;
            if (pct >= 11) {
                div.textContent = s.shortLabel || s.label || sizeText;
            }
            barChildren.push(div);

            if (legendEl) {
                const item = document.createElement("span");
                item.className = "disk-legend-item";
                const sw = document.createElement("span");
                sw.className = `disk-legend-swatch ${segCls}`;
                const txt = document.createElement("span");
                txt.textContent = `${s.label || s.role}: ${sizeText}`;
                item.append(sw, txt);
                legendChildren.push(item);
            }
        }
        barEl.replaceChildren(...barChildren);
        if (legendEl) {
            legendEl.replaceChildren(...legendChildren);
        }
    }

    function renderStorageChecklist(st, inv, canEdit, actionBusy, gameJobBusy) {
        const toolsWarn = dom["storage-tools-warning"];
        const gridEl = dom["storage-setup-checklist"];
        if (!gridEl) {
            return;
        }
        const tools = (inv && inv.tools) || {};
        const requiredTools = ["sfdisk", "pvcreate", "vgcreate", "lvcreate", "mkfs.ntfs", "mkfs.ext4"];
        const missing = requiredTools.filter((t) => tools[t] === false);
        if (toolsWarn) {
            const notes = [];
            if (missing.length) {
                notes.push(`Missing host storage utilities: ${missing.join(", ")}. Install lvm2, fdisk, ntfs-3g, e2fsprogs, thin-provisioning-tools, and python3-rtslib-fb before provisioning.`);
            }
            if (tools.mdadm === false) {
                notes.push("Optional tool 'mdadm' is not installed (required only for mdraid arrays; LVM RAID remains available).");
            }
            toolsWarn.hidden = notes.length === 0;
            toolsWarn.textContent = notes.join(" ");
        }

        const disks = Array.isArray(inv.disks) ? inv.disks : [];
        const pvs = Array.isArray(inv.pvs) ? inv.pvs : [];
        const vgs = Array.isArray(inv.vgs) ? inv.vgs : [];
        const lvs = Array.isArray(inv.lvs) ? inv.lvs : [];
        const pathsInfo = inv.paths || {};
        const isZfsBackend = pathsInfo.storage_backend === "zfs";
        const zfsInv = inv.zfs || {};
        const zfsPools = Array.isArray(zfsInv.pools) ? zfsInv.pools : [];
        const zfsZvols = Array.isArray(zfsInv.zvols) ? zfsInv.zvols : [];
        const vgName = pathsInfo.vg || "vg_raid0";
        const poolName = pathsInfo.thinpool_lv || "thinpool_game";
        const masterName = pathsInfo.master_lv || "lv_game_master";
        const zfsMasterDs = (zfsInv.config && zfsInv.config.master_dataset) || "";
        const hasZfsPoolCfg = Boolean(pathsInfo.zfs_pool);

        const hasBlankOrReadyDisk =
            disks.some((d) => !d.protected && (d.can_partition || d.can_add_partition)) ||
            pvs.length > 0 ||
            zfsPools.length > 0;
        const hasMasterLv = isZfsBackend
            ? Boolean(zfsMasterDs) && zfsZvols.some((z) => z.name === zfsMasterDs)
            : lvs.some((l) => l.vg_name === vgName && l.lv_name === masterName);
        const hasVg = isZfsBackend
            ? zfsPools.length > 0
            : vgs.some((v) => v.vg_name === vgName) || vgs.length > 0;
        const cachedPool = isZfsBackend
            ? Boolean(zfsInv.has_l2arc) || Boolean(zfsInv.arc_stats && zfsInv.arc_stats.available)
            : lvs.some(
                  (l) => l.vg_name === vgName && (l.lv_name === poolName || l.lv_name === masterName) && (l.cached || l.pool_cached)
              );
        const stagingMount = ((pathsInfo.mounts || {}).staging) || {};
        const stagingReady = Boolean(pathsInfo.steam_download_staging) && !stagingMount.is_windows_fs;
        const mIscsi = (st && st.master && st.master.iscsi) || {};
        const masterIscsiReady = Boolean(mIscsi.exposed || mIscsi.has_saved_backup);
        const clonesList = Array.isArray(st && st.clones) ? st.clones : [];
        const unprovClones = ((inv.clone_defaults || {}).unprovisioned_clones) || [];
        const clonesReady = clonesList.length > 0 && unprovClones.length === 0 && clonesList.every((c) => c.lv_exists);

        const steps = [
            {
                title: "1. Disks",
                tip: "Detect your HDDs and SSDs, and split any blank disks into partitions if needed (for example splitting an SSD into Cache + Staging).",
                done: hasBlankOrReadyDisk,
                status: hasBlankOrReadyDisk ? `${disks.length} disk(s)` : "No drives",
                actionLabel: "Partition...",
                actionDisabled: !canEdit || actionBusy,
                onClick: () => openStoragePartPlanModal(""),
            },
            {
                title: isZfsBackend ? "2. ZFS Pool & Master" : "2. RAID & Master",
                tip: isZfsBackend
                    ? "Create your OpenZFS pool, Master ZVOL (64K + lz4), and formatted NTFS 64K game drive."
                    : "Create your LVM Volume Group, RAID Thin Pool, and formatted NTFS Master game drive.",
                done: hasMasterLv,
                status: hasMasterLv
                    ? (isZfsBackend ? zfsMasterDs || masterName : `${vgName}/${masterName}`)
                    : isZfsBackend && !hasZfsPoolCfg && zfsPools.length > 0
                      ? "Set ZFS Pool in Paths (.env)"
                      : (hasVg ? `Create ${masterName}` : "Not created"),
                actionLabel: isZfsBackend ? "Quick ZFS..." : "Quick RAID...",
                actionDisabled: !canEdit || actionBusy,
                onClick: isZfsBackend
                    ? () => window.NasZfsUi && window.NasZfsUi.openWizardModal()
                    : openStorageRaidWizardModal,
            },
            {
                title: isZfsBackend ? "3. ARC / L2ARC Cache" : "3. SSD Cache",
                tip: isZfsBackend
                    ? "ZFS shares deduplicated L1 ARC (RAM) across all PCs automatically; attach a fast SSD as L2ARC in Pool Manage for warm overflow."
                    : "Optional: attach an SSD or NVMe volume to your Thin Pool to accelerate game loading across every PC clone.",
                done: cachedPool,
                optional: true,
                status: isZfsBackend
                    ? (zfsInv.has_l2arc ? "ARC + L2ARC Active" : (zfsInv.arc_stats && zfsInv.arc_stats.available ? "L1 ARC Active" : "Optional"))
                    : (cachedPool ? "Active" : "Optional"),
                actionLabel: isZfsBackend ? "Tune ARC" : "Attach...",
                actionDisabled: isZfsBackend ? false : (!canEdit || actionBusy || !lvs.length),
                onClick: isZfsBackend
                    ? () => {
                          const c = document.getElementById("storage-zfs-cache-card");
                          if (c && c.scrollIntoView) c.scrollIntoView({ behavior: "smooth" });
                      }
                    : () => openStorageCacheModal(vgName, poolName, ""),
            },
            {
                title: "4. Steam Staging",
                tip: "Set up a fast Linux ext4 folder outside the NTFS master drive so SteamCMD downloads don't stall during large patches.",
                done: stagingReady,
                status: stagingReady ? pathsInfo.steam_download_staging : "Not set",
                actionLabel: "Setup...",
                actionDisabled: !canEdit || gameJobBusy,
                onClick: () => openStorageStagingModal({}),
            },
            {
                title: "5. Master iSCSI",
                tip: "Create and save an LIO iSCSI target for the master drive so you can expose it to a Windows PC anytime for manual maintenance.",
                done: masterIscsiReady,
                status: masterIscsiReady ? "Ready" : "Not set",
                actionLabel: "Setup...",
                actionDisabled: !canEdit || gameJobBusy || !hasMasterLv,
                onClick: openProvisionMasterModal,
            },
            {
                title: "6. PC Clones",
                tip: "Create instant writable thin clones over iSCSI for each gaming PC in your setup.",
                done: clonesReady,
                status: clonesReady ? `${clonesList.length} ready` : `${unprovClones.length || 0} missing`,
                actionLabel: "Clones",
                actionDisabled: false,
                onClick: () => switchTab("clones", true),
            },
        ];

        gridEl.replaceChildren(
            ...steps.map((step) => {
                const card = document.createElement("div");
                card.className = `setup-step-card${step.done ? " is-done" : ""}`;
                if (step.tip) {
                    card.dataset.tip = step.tip;
                }
                const head = document.createElement("div");
                head.className = "setup-step-head";
                const title = document.createElement("span");
                title.textContent = step.title;
                const pill = createPill(
                    step.done ? "Done" : step.optional ? "Optional" : "Pending",
                    step.done ? "ok" : step.optional ? "neutral" : "warn"
                );
                head.append(title, pill);
                const sub = document.createElement("div");
                sub.className = "helper-text";
                sub.textContent = step.status;
                const btn = document.createElement("button");
                btn.type = "button";
                btn.className = step.done ? "btn btn-sm btn-ghost" : "btn btn-sm btn-secondary";
                btn.textContent = step.actionLabel;
                btn.disabled = Boolean(step.actionDisabled);
                btn.addEventListener("click", step.onClick);
                card.append(head, sub, btn);
                return card;
            })
        );
    }

    function renderStorageHostMountsTable(inv, canEdit, actionBusy, gameJobBusy) {
        const tbody = dom["storage-host-mounts-tbody"];
        if (!tbody) {
            return;
        }
        const mounts = Array.isArray(inv.host_mounts) ? inv.host_mounts : [];
        if (!mounts.length) {
            const tr = document.createElement("tr");
            const td = document.createElement("td");
            td.colSpan = 6;
            td.className = "empty-cell";
            td.textContent = "No non-system host mounts active (configure ext4 Steam staging above).";
            tr.appendChild(td);
            tbody.replaceChildren(tr);
            return;
        }
        tbody.replaceChildren(
            ...mounts.map((m) => {
                const tr = document.createElement("tr");
                const tdMp = document.createElement("td");
                const mpCode = document.createElement("code");
                mpCode.textContent = m.mountpoint;
                tdMp.appendChild(mpCode);

                const tdDev = document.createElement("td");
                const dCode = document.createElement("code");
                dCode.textContent = m.vg_name && m.lv_name ? `${m.vg_name}/${m.lv_name}` : m.device;
                tdDev.appendChild(dCode);

                const tdFs = document.createElement("td");
                tdFs.appendChild(
                    createPill(
                        m.fstype || "-",
                        m.is_fast_case_sensitive ? "ok" : m.is_windows_fs ? "warn" : "neutral"
                    )
                );

                const tdSpace = document.createElement("td");
                tdSpace.textContent =
                    typeof m.free_bytes === "number" && typeof m.total_bytes === "number"
                        ? `${H.formatStorageSize(m.free_bytes)} free / ${H.formatStorageSize(m.total_bytes)}`
                        : "-";

                const tdRole = document.createElement("td");
                if (m.is_staging) {
                    tdRole.appendChild(createPill("STEAM_DOWNLOAD_STAGING", "ok"));
                } else if (m.is_master_mount) {
                    tdRole.appendChild(createPill("NAS_MOUNT_DIR", "info"));
                } else {
                    tdRole.appendChild(createPill("Host Mount", "neutral"));
                }
                if (m.in_fstab) {
                    const fsp = createPill("fstab", "ok");
                    fsp.classList.add("pill-ml");
                    tdRole.appendChild(fsp);
                }

                const tdAct = document.createElement("td");
                tdAct.className = "col-actions";
                const mntLocked = H.isStorageMountLockedByGameJob(m, inv.paths);
                const umntDisabled = !canEdit || (mntLocked ? gameJobBusy : actionBusy);
                const umntTip = (mntLocked && gameJobBusy && !actionBusy)
                    ? `Unmount Locked During Active Job\n\nCannot unmount ${m.mountpoint} while an active game install or update job is using this path.`
                    : `Unmount Host Filesystem\n\nUnmounts ${m.mountpoint} (${m.device}) from this Linux NAS${m.in_fstab ? " and removes its /etc/fstab auto-mount entry" : ""}.`;

                const primaryActions = [];
                const overflowItems = [];
                if (!m.is_staging && !m.is_master_mount && m.is_fast_case_sensitive) {
                    primaryActions.push({
                        label: "Use as Staging",
                        variant: "secondary",
                        disabled: !canEdit || gameJobBusy,
                        tip: `Assign as Steam Download Staging\n\nConfigures STEAM_DOWNLOAD_STAGING in .env to use ${m.mountpoint} so SteamCMD downloads large patches on fast Linux ext4 storage instead of NTFS.`,
                        onClick: () => openStorageStagingModal({
                            sourceKind: "existing_mount",
                            existingPath: m.mountpoint,
                        }),
                    });
                    overflowItems.push({
                        label: "Unmount",
                        desc: `Unmount ${m.mountpoint} from the host`,
                        variant: "danger",
                        disabled: umntDisabled,
                        tip: umntTip,
                        onClick: () => confirmUnmountHostFilesystem(m),
                    });
                } else {
                    primaryActions.push({
                        label: "Unmount",
                        variant: "ghost",
                        disabled: umntDisabled,
                        tip: umntTip,
                        onClick: () => confirmUnmountHostFilesystem(m),
                    });
                }
                tdAct.appendChild(
                    createRowActions(primaryActions, overflowItems, {
                        ariaLabel: `More actions for mount ${m.mountpoint}`,
                        tip: `More Actions for ${m.mountpoint}\n\nUnmount this filesystem from the NAS host.`,
                    })
                );

                tr.append(tdMp, tdDev, tdFs, tdSpace, tdRole, tdAct);
                return tr;
            })
        );
    }

    function confirmUnmountHostFilesystem(mnt) {
        openConfirmModal(
            "Unmount Host Filesystem",
            `Unmount ${mnt.mountpoint} (${mnt.device})?${mnt.in_fstab ? " Also remove its /etc/fstab entry." : ""}`,
            "Unmount",
            async () => {
                state.busyAction = true;
                try {
                    const args = ["storage-unmount", "--target", mnt.mountpoint];
                    if (mnt.in_fstab) {
                        args.push("--remove-fstab");
                    }
                    const res = await runApi(args, { requireAdmin: true });
                    showToast(res.detail || `Unmounted ${mnt.mountpoint}.`, "ok");
                    await loadStorageStatus({ quiet: true });
                    await refreshStatus({ quiet: true });
                } catch (err) {
                    showToast(`Unmount failed: ${H.formatCockpitError(err)}`, "error");
                } finally {
                    clearStorageBusy();
                }
            },
            false
        );
    }

    function renderStorageDisksTable(inv, canEdit, actionBusy, gameJobBusy) {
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
            if (disk.pttype) {
                fsParts.push(disk.pttype.toUpperCase());
            }
            if (disk.fstype) {
                fsParts.push(disk.fstype);
            }
            if (disk.md_array) {
                fsParts.push(
                    disk.md_member_state && disk.md_member_state !== "active"
                        ? `MD: ${disk.md_array} (${disk.md_member_state})`
                        : `MD: ${disk.md_array}`
                );
            }
            if (disk.vg_name) {
                fsParts.push(`PV: ${disk.vg_name}`);
            } else if (Array.isArray(disk.vgs) && disk.vgs.length) {
                fsParts.push(`VG: ${disk.vgs.join(", ")}`);
            } else if (Array.isArray(disk.partitions) && disk.partitions.length) {
                fsParts.push(`${disk.partitions.length} partition(s)`);
            }
            if (Array.isArray(disk.lvm_raid_lvs) && disk.lvm_raid_lvs.length) {
                fsParts.push(`LVM RAID: ${disk.lvm_raid_lvs.join(", ")}`);
            }
            const fsSummary = document.createElement("div");
            fsSummary.textContent = fsParts.join(" · ") || "blank / unformatted";
            tdFs.appendChild(fsSummary);
            if (Array.isArray(disk.segments) && disk.segments.length && disk.size_bytes > 0) {
                const segBar = document.createElement("div");
                segBar.className = "disk-visual-bar disk-visual-bar-inline";
                const barSegs = disk.segments.map((s) => {
                    const sb = Number(s.size_bytes || 0);
                    let segKind = "empty";
                    let label = "Unformatted";
                    if (s.kind === "free") {
                        segKind = "free";
                        label = "Free space";
                    } else if (s.protected) {
                        segKind = "os";
                        label = `${s.name} (OS/protected)`;
                    } else if (s.is_pv) {
                        segKind = "lvm";
                        label = `${s.name} (LVM PV ${s.vg_name || ""})`;
                    } else if (s.fstype === "ext4" || s.fstype === "xfs") {
                        segKind = "ext4";
                        label = `${s.name} (${s.fstype})`;
                    } else if ((s.fstype || "").includes("ntfs")) {
                        segKind = "ntfs";
                        label = `${s.name} (${s.fstype})`;
                    }
                    return {
                        segKind,
                        label,
                        shortLabel: s.kind === "free" ? "Free" : (s.name || "").split("/").pop(),
                        bytes: sb,
                        pct: (sb / disk.size_bytes) * 100,
                    };
                });
                renderVisualBarInto(segBar, null, barSegs);
                tdFs.appendChild(segBar);
            }
            if (disk.unallocated_bytes >= 16 * 1024 * 1024) {
                const freeDiv = document.createElement("div");
                freeDiv.className = "helper-text";
                freeDiv.textContent = `${H.formatStorageSize(disk.unallocated_bytes)} unallocated free space`;
                tdFs.appendChild(freeDiv);
            }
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
            const dPrimary = [];
            const dOverflow = [];

            if (disk.can_add_partition) {
                dPrimary.push({
                    label: "Add Partition",
                    variant: "primary",
                    disabled: !canEdit || actionBusy,
                    tip: `Create Partition in Unallocated Space\n\nSafely creates a new partition inside the ${H.formatStorageSize(disk.largest_free_bytes)} of free unallocated space on ${disk.name} without touching existing OS or data partitions.`,
                    onClick: () => openStoragePartAddModal(disk.name),
                });
            } else if (disk.can_partition) {
                dPrimary.push({
                    label: "Partitioner",
                    variant: "secondary",
                    disabled: !canEdit || actionBusy,
                    tip: `Open Visual Disk Partitioner\n\nVisually divide ${disk.name} into one or more custom partitions (for example splitting an SSD into an LVM Cache PV plus an ext4 Steam staging partition).`,
                    onClick: () => openStoragePartPlanModal(disk.name),
                });
            }

            if (disk.can_partition && disk.can_add_partition) {
                dOverflow.push({
                    label: "Partitioner...",
                    desc: "Visually replace layout with multiple partitions",
                    disabled: !canEdit || actionBusy,
                    tip: `Open Visual Disk Partitioner\n\nBuild a custom multi-partition layout on ${disk.name} (replaces existing partition table).`,
                    onClick: () => openStoragePartPlanModal(disk.name),
                });
            }

            dOverflow.push({
                label: "Quick Format...",
                desc: disk.can_partition
                    ? "Create a single partition and format as NTFS, ext4, or LVM"
                    : "Unavailable while active or OS partitions exist",
                disabled: !canEdit || actionBusy || !disk.can_partition,
                tip: disk.can_partition
                    ? `Quick Format ${disk.name}\n\nInitializes a single partition table and formats ${disk.name} as NTFS, ext4, or an LVM Physical Volume.`
                    : `Format Protected\n\n${(disk.reasons || []).join("; ") || "This whole disk has active or OS partitions and cannot be formatted directly."}`,
                onClick: () => openStorageFormatModal(disk.name, "gpt-ntfs"),
            });

            if (disk.can_delete_ptable) {
                const diskLocked = H.isStorageDiskLockedByGameJob(disk, inv.paths);
                dOverflow.push({
                    label: "Wipe Disk...",
                    desc: "Erase partition table and RAID/LVM signatures",
                    variant: "danger",
                    separatorBefore: true,
                    disabled: !canEdit || (diskLocked ? gameJobBusy : actionBusy),
                    tip: (diskLocked && gameJobBusy && !actionBusy)
                        ? `Disk Locked During Active Job\n\nCannot wipe ${disk.name} while an active game install or update job is using it.`
                        : `Wipe Partition Table & Signatures\n\nPermanently wipes all partition headers, filesystems, and RAID/LVM signatures on ${disk.name} so the disk returns to a blank state (requires typed confirmation).`,
                    onClick: () => openStorageDelPtableModal(disk),
                });
            }

            tdAct.appendChild(
                createRowActions(dPrimary, dOverflow, {
                    ariaLabel: `More actions for disk ${disk.name}`,
                    tip: `Disk Actions for ${disk.name}\n\nOpen options to partition, format, or wipe ${disk.name}.`,
                })
            );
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
                if (part.md_array) {
                    pFsItems.push(`MD: ${part.md_array}`);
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
                    pStat.appendChild(
                        createPill(part.on_os_disk ? "Unused (on OS disk)" : "Unused", "ok")
                    );
                }
                if (Array.isArray(part.reasons) && part.reasons.length) {
                    const prSub = document.createElement("div");
                    prSub.className = "helper-text";
                    prSub.textContent = part.reasons.join("; ");
                    pStat.appendChild(prSub);
                }
                ptr.appendChild(pStat);

                const pAct = document.createElement("td");
                pAct.className = "col-actions";
                const pPrimary = [];
                const pOverflow = [];
                const isFastMedia = disk.media === "nvme" || disk.media === "ssd";
                const hasCacheableLv = Boolean(
                    inv.lvs && inv.lvs.some((l) => !l.cached && (l.role === "thin-pool" || l.role === "thick"))
                );
                const canUseCache = part.can_pvcreate && isFastMedia && !part.vg_name;
                const canUseStaging = part.can_format || (part.fstype === "ext4" && (!part.mounts || !part.mounts.length));
                const canMountPart = part.fstype === "ext4" && (!part.mounts || !part.mounts.length);

                if (canUseCache) {
                    pPrimary.push({
                        label: "Use as Cache",
                        variant: "secondary",
                        disabled: !canEdit || actionBusy || !hasCacheableLv,
                        tip: hasCacheableLv
                            ? `Attach Partition as SSD Cache\n\nUses fast flash partition ${part.name} as an LVM dm-cache to accelerate reads on your HDD Thin Pool or RAID volume.`
                            : "No Uncached Volume Available\n\nAll eligible Thin Pools and Thick LVs already have an SSD cache attached (or none exist yet).",
                        onClick: () => openStorageCacheModal("", "", part.name),
                    });
                } else if (canMountPart) {
                    pPrimary.push({
                        label: "Mount",
                        variant: "secondary",
                        disabled: !canEdit || actionBusy,
                        tip: `Mount ext4 Partition\n\nMounts ${part.name} onto a Linux host folder (and optionally saves it in /etc/fstab).`,
                        onClick: () => openStorageMountModal(part.name),
                    });
                }

                if (canUseStaging) {
                    pOverflow.push({
                        label: "Use as Steam Staging",
                        desc: part.fstype === "ext4"
                            ? "Mount and assign as STEAM_DOWNLOAD_STAGING"
                            : "Format as ext4 and use for fast SteamCMD downloads",
                        disabled: !canEdit || gameJobBusy || part.protected || (part.mounts && part.mounts.length > 0),
                        tip: `Setup Fast Steam Staging on ${part.name}\n\nMounts ${part.name} as ext4 and assigns it to STEAM_DOWNLOAD_STAGING so large Steam downloads bypass NTFS bottlenecks.`,
                        onClick: () => openStorageStagingModal({
                            sourceKind: "partition",
                            device: part.name,
                            formatExt4: part.fstype !== "ext4",
                        }),
                    });
                }
                if (canMountPart && canUseCache) {
                    pOverflow.push({
                        label: "Mount ext4",
                        desc: "Mount this ext4 partition onto a host directory",
                        disabled: !canEdit || actionBusy,
                        tip: `Mount ext4 Partition\n\nMounts ${part.name} onto a Linux host directory (and optionally adds an /etc/fstab entry).`,
                        onClick: () => openStorageMountModal(part.name),
                    });
                }

                pOverflow.push({
                    label: "Format...",
                    desc: part.can_format
                        ? "Format partition with NTFS, ext4, or LVM"
                        : "Unavailable while mounted or protected",
                    disabled: !canEdit || actionBusy || !part.can_format,
                    tip: part.can_format
                        ? `Format Partition ${part.name}\n\nCreates a fresh filesystem (NTFS, ext4, or LVM) on ${part.name}. All existing data on this partition will be erased.`
                        : `Format Protected\n\n${(part.reasons || []).join("; ") || "Partition is currently in use or protected by the OS."}`,
                    onClick: () => openStorageFormatModal(part.name, "raw-ntfs"),
                });

                if (part.can_delete) {
                    pOverflow.push({
                        label: "Delete Partition",
                        desc: "Remove this partition and return space to unallocated",
                        variant: "danger",
                        separatorBefore: true,
                        disabled: !canEdit || actionBusy,
                        tip: `Delete Partition ${part.name}\n\nRemoves partition ${part.name} from ${disk.name} so its space becomes unallocated free space again.`,
                        onClick: () => confirmDeleteDiskPartition(part),
                    });
                }

                pAct.appendChild(
                    createRowActions(pPrimary, pOverflow, {
                        ariaLabel: `More actions for partition ${part.name}`,
                        tip: `Partition Actions for ${part.name}\n\nConfigure staging, mount, format, or delete ${part.name}.`,
                    })
                );
                ptr.appendChild(pAct);
                rows.push(ptr);
            }
        }

        tbody.replaceChildren(...rows);
    }

    function renderStorageMdArraysTable(inv, canEdit, actionBusy, gameJobBusy) {
        const tbody = dom["storage-md-tbody"];
        const mds = Array.isArray(inv && inv.md_arrays) ? inv.md_arrays : [];
        if (!mds.length) {
            const tr = document.createElement("tr");
            const td = document.createElement("td");
            td.colSpan = 7;
            td.className = "empty-cell";
            td.textContent = "No software MD RAID arrays detected. Click \"+ Create RAID Array...\" to create one.";
            tr.appendChild(td);
            tbody.replaceChildren(tr);
            return;
        }

        const rows = mds.map((md) => {
            const tr = document.createElement("tr");

            const tdName = document.createElement("td");
            const code = document.createElement("code");
            code.textContent = md.name;
            tdName.appendChild(code);
            if (md.has_nested_members) {
                tdName.appendChild(createPill("Nested RAID", "info", "pill-ml"));
            }
            if (md.is_nested_member && md.parent_md_array) {
                tdName.appendChild(createPill(`In ${md.parent_md_array}`, "info", "pill-ml"));
            }
            if (md.metadata) {
                const sub = document.createElement("div");
                sub.className = "helper-text";
                sub.textContent = `super ${md.metadata}${md.array_name && md.array_name !== md.kname ? ` · ${md.array_name}` : ""}`;
                tdName.appendChild(sub);
            }
            tr.appendChild(tdName);

            const tdLvl = document.createElement("td");
            const lvl = String(md.raid_level || "md").toUpperCase();
            tdLvl.appendChild(createPill(lvl, md.raid_level === "raid0" ? "warn" : "ok"));
            if (md.chunk_kb) {
                const cSub = document.createElement("div");
                cSub.className = "helper-text";
                cSub.textContent = `${md.chunk_kb} KiB chunks`;
                tdLvl.appendChild(cSub);
            }
            tr.appendChild(tdLvl);

            const tdCap = document.createElement("td");
            tdCap.textContent = md.size_bytes > 0 ? H.formatStorageSize(md.size_bytes) : "-";
            tr.appendChild(tdCap);

            const tdMem = document.createElement("td");
            const pills = document.createElement("div");
            pills.className = "md-member-pills";
            for (const m of md.members || []) {
                const variant = m.is_faulty ? "danger" : (m.is_spare ? "warn" : "neutral");
                const suffix = m.is_faulty ? " (F)" : (m.is_spare ? " (S)" : "");
                pills.appendChild(createPill(`${m.device}${suffix}`, variant));
            }
            tdMem.appendChild(pills);
            tr.appendChild(tdMem);

            const tdHealth = document.createElement("td");
            const hLabel = md.health_label || String(md.state || "active");
            const hVariant = md.health_status
                ? H.classifyRaidHealthPillVariant(md.health_status)
                : (/degraded|inactive|fail/.test(String(md.state || "")) ? "danger" : "ok");
            tdHealth.appendChild(createPill(hLabel, hVariant));
            if (md.sync_action && md.sync_percent !== null && md.sync_percent !== undefined) {
                const sSub = document.createElement("div");
                sSub.className = "helper-text";
                sSub.textContent = `${md.sync_action}: ${md.sync_percent}%`;
                tdHealth.appendChild(sSub);
            }
            if (Array.isArray(md.health_reasons) && md.health_reasons.length) {
                const rSub = document.createElement("div");
                rSub.className = "helper-text";
                rSub.textContent = md.health_reasons.join("; ");
                tdHealth.appendChild(rSub);
            }
            tr.appendChild(tdHealth);

            const tdUpper = document.createElement("td");
            if (md.protected) {
                tdUpper.appendChild(createPill("OS Protected", "warn"));
            } else if (md.is_nested_member) {
                tdUpper.appendChild(createPill(`Member of ${md.parent_md_array}`, "info"));
            } else if (md.vg_name) {
                tdUpper.appendChild(createPill(`VG: ${md.vg_name}`, "ok"));
            } else if (Array.isArray(md.mounts) && md.mounts.length) {
                tdUpper.appendChild(createPill(`Mounted: ${md.mounts[0]}`, "info"));
            } else if (md.is_pv) {
                tdUpper.appendChild(createPill("LVM PV (free)", "info"));
            } else {
                tdUpper.appendChild(createPill("Idle / Ready", "ok"));
            }
            if (Array.isArray(md.reasons) && md.reasons.length) {
                const uSub = document.createElement("div");
                uSub.className = "helper-text";
                uSub.textContent = md.reasons.join("; ");
                tdUpper.appendChild(uSub);
            }
            tr.appendChild(tdUpper);

            const mdLocked = H.isStorageMdLockedByGameJob(md, inv.paths);
            const mdBusy = mdLocked ? gameJobBusy : actionBusy;

            const tdAct = document.createElement("td");
            tdAct.className = "col-actions";
            const mdPrimary = [
                {
                    label: "Manage",
                    variant: "secondary",
                    disabled: !canEdit || mdBusy,
                    tip: (mdLocked && gameJobBusy && !actionBusy)
                        ? `Array Locked During Active Job\n\nCannot manage ${md.name} while an active game install or update job is using it.`
                        : `Manage Software RAID ${md.name}\n\nScrub parity/data, add a spare or replacement drive, mark a member faulty, remove a disk, or grow the array.`,
                    onClick: () => openStorageMdManageModal(md),
                },
            ];
            const mdOverflow = [];
            if (md.can_use_as_raid_member) {
                mdOverflow.push({
                    label: "Use in Nested RAID",
                    desc: "Stack this idle array inside an outer RAID or LVM array",
                    disabled: !canEdit || actionBusy,
                    tip: `Build Nested RAID with ${md.name}\n\nOpens the Create RAID wizard with ${md.name} pre-selected so you can combine multiple MD arrays into a nested RAID layout.`,
                    onClick: () => openStorageCreateRaidModal("mdraid", [md.name]),
                });
            }
            mdOverflow.push({
                label: "Delete RAID...",
                desc: md.can_delete
                    ? "Stop array and zero member superblocks"
                    : (md.is_nested_member ? `Delete outer array ${md.parent_md_array} first` : "OS array is protected"),
                variant: "danger",
                separatorBefore: mdOverflow.length > 0,
                disabled: !canEdit || mdBusy || !md.can_delete,
                tip: (mdLocked && gameJobBusy && !actionBusy)
                    ? `Array Locked During Active Job\n\nCannot delete ${md.name} while an active game install or update job is using it.`
                    : md.can_delete
                        ? `Delete Software RAID ${md.name}\n\nStops ${md.name}, optionally tears down upper LVM volumes, and zeros member superblocks so drives can be reused (requires typed confirmation).`
                        : (md.is_nested_member
                            ? `Nested Array Member\n\nDelete the outer array (${md.parent_md_array}) first before stopping ${md.name}.`
                            : "OS Array Protected\n\nSystem/boot RAID arrays cannot be deleted from this interface."),
                onClick: () => openStorageMdDeleteModal(md),
            });

            tdAct.appendChild(
                createRowActions(mdPrimary, mdOverflow, {
                    ariaLabel: `More actions for array ${md.name}`,
                    tip: `More Actions for ${md.name}\n\nUse in a nested RAID array or delete this MD RAID array.`,
                })
            );
            tr.appendChild(tdAct);
            return tr;
        });

        tbody.replaceChildren(...rows);
    }

    function renderStorageVgsAndLvs(inv, canEdit, actionBusy, gameJobBusy) {
        const vgsTbody = dom["storage-vgs-tbody"];
        const pvsTbody = dom["storage-pvs-tbody"];
        const lvsTbody = dom["storage-lvs-tbody"];
        const vgs = Array.isArray(inv.vgs) ? inv.vgs : [];
        const pvs = Array.isArray(inv.pvs) ? inv.pvs : [];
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
            td.colSpan = 6;
            td.className = "empty-cell";
            td.textContent = "No LVM Volume Groups found. Click 'Quick Setup RAID LVM...' or 'Create / Extend VG...' to create one.";
            tr.appendChild(td);
            vgsTbody.replaceChildren(tr);
        } else {
            const vgRows = vgs.map((vg) => {
                const tr = document.createElement("tr");
                const tdName = document.createElement("td");
                const code = document.createElement("code");
                code.textContent = vg.vg_name;
                tdName.appendChild(code);
                if (vg.protected) {
                    tdName.append(" ", createPill("OS Protected", "warn"));
                }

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

                const tdAct = document.createElement("td");
                tdAct.className = "col-actions";
                const vgLocked = Boolean(cfgPaths.vg && vg.vg_name === cfgPaths.vg);
                tdAct.appendChild(
                    createRowActions([], [
                        {
                            label: "Delete Volume Group...",
                            desc: vg.protected
                                ? "Protected OS Volume Group"
                                : "Remove LVs, unexport iSCSI, and wipe member PVs",
                            variant: "danger",
                            disabled: !canEdit || (vgLocked ? gameJobBusy : actionBusy) || Boolean(vg.protected),
                            tip: vg.protected
                                ? `OS Volume Group Protected\n\n${vg.vg_name} hosts active system mounts (${(vg.system_mounts || []).join(", ")}) and cannot be deleted.`
                                : (vgLocked && gameJobBusy && !actionBusy)
                                    ? `Volume Group Locked\n\nCannot delete ${vg.vg_name} while an active game install or update job is using it.`
                                    : `Delete Volume Group ${vg.vg_name}\n\nTears down Logical Volumes inside ${vg.vg_name}, removes the Volume Group, and optionally wipes member Physical Volumes (requires typed confirmation).`,
                            onClick: () => openStorageVgDeleteModal(vg),
                        },
                    ], {
                        ariaLabel: `Actions for volume group ${vg.vg_name}`,
                        tip: `Actions for VG ${vg.vg_name}\n\nOpen teardown and deletion options for ${vg.vg_name}.`,
                    })
                );

                tr.append(tdName, tdSize, tdFree, tdPvs, tdLvs, tdAct);
                return tr;
            });
            vgsTbody.replaceChildren(...vgRows);
        }

        if (!pvs.length) {
            const tr = document.createElement("tr");
            const td = document.createElement("td");
            td.colSpan = 6;
            td.className = "empty-cell";
            td.textContent = "No LVM Physical Volumes detected.";
            tr.appendChild(td);
            pvsTbody.replaceChildren(tr);
        } else {
            const pvRows = pvs.map((pv) => {
                const tr = document.createElement("tr");

                const tdDev = document.createElement("td");
                const code = document.createElement("code");
                code.textContent = pv.pv_name;
                tdDev.appendChild(code);

                const tdMedia = document.createElement("td");
                const mediaLbl = String(pv.media || "disk").toUpperCase();
                tdMedia.appendChild(
                    createPill(mediaLbl, pv.is_fast ? "info" : "neutral")
                );

                const tdVg = document.createElement("td");
                if (pv.vg_name) {
                    const vgCode = document.createElement("code");
                    vgCode.textContent = pv.vg_name;
                    tdVg.appendChild(vgCode);
                } else {
                    tdVg.textContent = "Unassigned";
                    tdVg.className = "muted";
                }

                const tdSize = document.createElement("td");
                tdSize.textContent = `${H.formatBytes(pv.pv_size_bytes)} (${H.formatBytes(pv.pv_free_bytes)} free)`;

                const tdStat = document.createElement("td");
                if (pv.protected) {
                    tdStat.appendChild(createPill("OS Protected", "warn"));
                } else if (pv.vg_name) {
                    tdStat.appendChild(createPill(pv.pv_used_bytes > 0 ? "Allocated" : "In VG (empty)", "info"));
                } else {
                    tdStat.appendChild(createPill("Unassigned", "ok"));
                }

                const tdAct = document.createElement("td");
                tdAct.className = "col-actions";
                tdAct.appendChild(
                    createRowActions([], [
                        {
                            label: "Remove / Wipe PV",
                            desc: pv.can_remove
                                ? "Clear LVM metadata and signatures from this disk"
                                : (pv.remove_reason || "Cannot remove while allocated in a VG"),
                            variant: "danger",
                            disabled: !canEdit || actionBusy || !pv.can_remove,
                            tip: pv.remove_reason
                                ? `Cannot Remove Physical Volume\n\n${pv.remove_reason}`
                                : `Remove & Wipe Physical Volume\n\nRemoves the LVM Physical Volume header and wipes signatures on ${pv.pv_name} so the device returns to Available state.`,
                            onClick: () => confirmRemovePv(pv),
                        },
                    ], {
                        ariaLabel: `Actions for physical volume ${pv.pv_name}`,
                        tip: `Actions for PV ${pv.pv_name}\n\nRemove the LVM label and wipe signatures on ${pv.pv_name}.`,
                    })
                );

                tr.append(tdDev, tdMedia, tdVg, tdSize, tdStat, tdAct);
                return tr;
            });
            pvsTbody.replaceChildren(...pvRows);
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
                : lv.raid_status
                  ? H.classifyRaidHealthPillVariant(lv.raid_status)
                  : lv.raid_health && lv.raid_health !== "ok"
                    ? "warn"
                    : "ok";
            tdRaid.appendChild(createPill(H.formatRaidBadgeLabel(lv), raidVariant));
            if (lv.raid_type && lv.raid_status_label) {
                const stSub = document.createElement("div");
                stSub.className = "helper-text";
                stSub.textContent = lv.raid_status_label;
                tdRaid.appendChild(stSub);
            }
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
            } else if (lv.pool_cached && lv.pool_cache) {
                tdCache.appendChild(createPill(`via pool (${lv.pool_cache.mode || "cached"})`, "info"));
                const cSub = document.createElement("div");
                cSub.className = "helper-text";
                cSub.textContent = `Accelerated via ${lv.pool_lv}`;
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

            const isProtectedConfigured =
                lv.vg_name === cfgPaths.vg && protectedSet.has(lv.lv_name);
            const lvLocked = H.isStorageLvLockedByGameJob(lv, cfgPaths, inv.host_mounts);
            const lvBusy = lvLocked ? gameJobBusy : actionBusy;

            const tdAct = document.createElement("td");
            tdAct.className = "col-actions";
            const lvLabel = `${lv.vg_name}/${lv.lv_name}`;
            const lvPrimary = [];
            const lvOverflow = [];
            const canMountLv = lv.role !== "thin-pool" && (lv.role === "thick" || (lv.role === "thin" && !isProtectedConfigured));

            if (lv.role === "thin-pool" || lv.role === "thick") {
                if (lv.cached) {
                    lvPrimary.push({
                        label: "Detach Cache",
                        variant: "secondary",
                        disabled: !canEdit || lvBusy,
                        tip: `Flush & Detach SSD Cache\n\nFlushes any buffered blocks back to the backing array and safely detaches the SSD cache from ${lvLabel}.`,
                        onClick: () => confirmDetachCache(lv.vg_name, lv.lv_name),
                    });
                } else {
                    lvPrimary.push({
                        label: "Add Cache",
                        variant: "secondary",
                        disabled: !canEdit || lvBusy,
                        tip: `Attach SSD / NVMe Cache\n\nAttaches a fast SSD or NVMe volume as an LVM dm-cache to ${lvLabel}${lv.role === "thin-pool" ? " (accelerates the master drive and all PC clones at once)" : ""}.`,
                        onClick: () => openStorageCacheModal(lv.vg_name, lv.lv_name),
                    });
                }
            } else if (canMountLv) {
                lvPrimary.push({
                    label: "Mount",
                    variant: "secondary",
                    disabled: !canEdit || lvBusy,
                    tip: `Mount Volume on Host\n\nMounts ${lvLabel} (${lv.dev_path}) onto a Linux directory on the NAS (and optionally saves it to /etc/fstab).`,
                    onClick: () => openStorageMountModal(lv.dev_path),
                });
            }

            if (canMountLv && (lv.role === "thin-pool" || lv.role === "thick")) {
                lvOverflow.push({
                    label: "Mount ext4",
                    desc: "Mount this volume onto a Linux host folder",
                    disabled: !canEdit || lvBusy,
                    tip: `Mount Volume on Host\n\nMounts ${lvLabel} (${lv.dev_path}) onto a host folder (and optionally adds it to /etc/fstab).`,
                    onClick: () => openStorageMountModal(lv.dev_path),
                });
            }

            if (lv.role !== "thin-pool") {
                lvOverflow.push({
                    label: "Format...",
                    desc: lv.is_open ? "Close or unmount volume before formatting" : "Format as NTFS or ext4",
                    disabled: !canEdit || lvBusy || lv.is_open,
                    tip: lv.is_open
                        ? `Volume Currently Open\n\nClose, unmount, or unexport ${lvLabel} before formatting it.`
                        : (lvLocked && gameJobBusy && !actionBusy)
                            ? `Volume Locked During Active Job\n\nCannot format ${lvLabel} while an active game install or update job uses it.`
                            : `Partition & Format ${lvLabel}\n\nCreates a fresh NTFS or ext4 filesystem on ${lv.dev_path}. Existing data on this volume will be permanently erased.`,
                    onClick: () => openStorageFormatModal(
                        lv.dev_path,
                        lv.role === "thin" ? "gpt-ntfs" : "raw-ext4"
                    ),
                });
            }

            lvOverflow.push({
                label: "Delete Volume...",
                desc: isProtectedConfigured
                    ? "Configured NAS volume (requires typed confirmation)"
                    : "Permanently delete this Logical Volume",
                variant: "danger",
                separatorBefore: lvOverflow.length > 0,
                disabled: !canEdit || lvBusy,
                tip: (lvLocked && gameJobBusy && !actionBusy)
                    ? `Volume Locked During Active Job\n\nCannot delete ${lvLabel} while an active game install or update job uses it.`
                    : isProtectedConfigured
                        ? `Delete Configured NAS Volume\n\nPermanently deletes ${lvLabel}, which is currently referenced in your NAS configuration. Requires typed confirmation.`
                        : `Delete Logical Volume ${lvLabel}\n\nPermanently removes ${lvLabel} and all data stored on it (requires typed confirmation).`,
                onClick: () => openStorageLvDeleteModal(lv, isProtectedConfigured),
            });

            tdAct.appendChild(
                createRowActions(lvPrimary, lvOverflow, {
                    ariaLabel: `More actions for volume ${lvLabel}`,
                    tip: `More Actions for ${lvLabel}\n\nMount, format, or delete this Logical Volume.`,
                })
            );
            tr.append(tdName, tdRole, tdSize, tdRaid, tdCache, tdState, tdAct);
            return tr;
        });
        lvsTbody.replaceChildren(...lvRows);
    }

    function renderStorageCacheTable(inv, canEdit, actionBusy, gameJobBusy) {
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
            const modePillVariant =
                c.mode === "writeback" || c.mode === "passthrough" ? "warn" : "ok";
            const modePill = createPill(
                `${c.type === "writecache" ? "dm-writecache" : "dm-cache"} · ${c.mode}`,
                modePillVariant
            );
            modePill.classList.add("has-tip");
            modePill.dataset.tip = H.describeCacheModeTooltip(c.mode, c.type);
            tdEngine.appendChild(modePill);
            const policyMeta = H.formatCachePolicyMeta(c);
            if (policyMeta) {
                const sub = document.createElement("div");
                sub.className = "cache-meta-sub";
                sub.textContent = policyMeta;
                tdEngine.appendChild(sub);
            }

            const tdCacheLv = document.createElement("td");
            const lvNameWrap = document.createElement("div");
            lvNameWrap.className = "cache-pill-stack";
            const lvText = document.createElement("span");
            lvText.textContent = c.cache_lv || "-";
            lvNameWrap.appendChild(lvText);
            if (c.metadata_on_hdd || c.data_on_hdd) {
                const hddDevs = Array.isArray(c.hdd_devices) && c.hdd_devices.length
                    ? c.hdd_devices.join(", ")
                    : "HDD";
                const warnLabel = c.data_on_hdd ? "Cache on HDD" : "Metadata on HDD";
                const warnPill = createPill(warnLabel, "danger");
                warnPill.classList.add("has-tip");
                warnPill.dataset.tip =
                    `Performance warning: cache ${c.data_on_hdd ? "data/metadata" : "metadata (_cmeta)"} is on spinning disk (${hddDevs}), slowing every cache lookup.\n` +
                    "Fix: click 'Flush & Detach', then re-attach with Chunk Size set to 'Auto' so both data and metadata live strictly on your SSD/NVMe.";
                lvNameWrap.appendChild(warnPill);
            }
            tdCacheLv.appendChild(lvNameWrap);
            const allCacheDevs = Array.from(
                new Set([...(c.data_devices || []), ...(c.meta_devices || [])].filter(Boolean))
            );
            if (allCacheDevs.length) {
                const devSub = document.createElement("div");
                devSub.className = "cache-meta-sub";
                devSub.textContent = allCacheDevs.join(", ");
                tdCacheLv.appendChild(devSub);
            }

            const tdUsage = document.createElement("td");
            if (c.used_percent !== null && c.used_percent !== undefined) {
                const uSpan = document.createElement("span");
                uSpan.className = "has-tip";
                uSpan.textContent = `${Number(c.used_percent).toFixed(1)}% (${c.used_blocks || 0}/${c.total_blocks || 0} blocks)`;
                uSpan.dataset.tip =
                    Number(c.used_percent) >= 90
                        ? "Healthy & normal: a warmed-up dm-cache stays ~95–100% full with your hottest blocks and automatically evicts cold blocks when needed."
                        : "Cache is warming up — usage will climb toward ~100% as hot game blocks are promoted onto the SSD.";
                tdUsage.appendChild(uSpan);
            } else {
                tdUsage.textContent = "-";
            }

            const tdHits = document.createElement("td");
            const hitParts = [];
            if (c.read_hit_percent !== null && c.read_hit_percent !== undefined) {
                hitParts.push(`R ${Number(c.read_hit_percent).toFixed(1)}%`);
            }
            if (c.write_hit_percent !== null && c.write_hit_percent !== undefined) {
                hitParts.push(`W ${Number(c.write_hit_percent).toFixed(1)}%`);
            }
            if (hitParts.length) {
                const hSpan = document.createElement("span");
                hSpan.className = "has-tip";
                hSpan.textContent = hitParts.join(" · ");
                hSpan.dataset.tip = H.describeCacheHitTooltip(c);
                tdHits.appendChild(hSpan);
            } else {
                tdHits.textContent = "-";
            }

            const tdDirty = document.createElement("td");
            if (c.dirty_blocks !== null && c.dirty_blocks !== undefined) {
                const dirtyNum = Number(c.dirty_blocks);
                if (dirtyNum > 0) {
                    const dPill = createPill(String(dirtyNum), "warn");
                    dPill.classList.add("has-tip");
                    dPill.dataset.tip =
                        `${dirtyNum} blocks are buffered on SSD and not yet flushed to HDD. Switch mode to writethrough and wait for 0 before detaching or enabling passthrough.`;
                    tdDirty.appendChild(dPill);
                } else {
                    const dSpan = document.createElement("span");
                    dSpan.className = "has-tip";
                    dSpan.textContent = "0";
                    dSpan.dataset.tip = "Clean (0 dirty blocks): all writes are safely committed to the backing array.";
                    tdDirty.appendChild(dSpan);
                }
            } else {
                tdDirty.textContent = "-";
            }

            const lvLocked = H.isStorageLvLockedByGameJob(lv, inv.paths, inv.host_mounts);
            const tdAct = document.createElement("td");
            tdAct.className = "col-actions";
            const lvLabel = `${lv.vg_name}/${lv.lv_name}`;
            const detachDisabled = !canEdit || (lvLocked ? gameJobBusy : actionBusy);
            const detachTip = (lvLocked && gameJobBusy && !actionBusy)
                ? `Cache Detach Locked\n\nCannot detach SSD cache on ${lvLabel} while an active game install or update job is using it.`
                : `Flush & Detach SSD Cache\n\nSafely flushes any dirty blocks back to the HDD array and removes the SSD cache from ${lvLabel} without losing data.`;

            const cachePrimary = [];
            const cacheOverflow = [];
            if (c.type !== "writecache") {
                cachePrimary.push({
                    label: "Tune",
                    variant: "secondary",
                    disabled: !canEdit || actionBusy,
                    tip: "Tune Live dm-cache Settings\n\nSwitch cache mode (writethrough, passthrough, or writeback) or adjust promotion throttling (migration_threshold) live with zero downtime—no unmount or PC disconnect needed.",
                    onClick: () => openStorageCacheTuneModal(lv),
                });
                cacheOverflow.push({
                    label: "Flush & Detach Cache",
                    desc: "Flush dirty blocks to HDD and remove SSD cache",
                    variant: "danger",
                    disabled: detachDisabled,
                    tip: detachTip,
                    onClick: () => confirmDetachCache(lv.vg_name, lv.lv_name),
                });
            } else {
                cachePrimary.push({
                    label: "Flush & Detach",
                    variant: "secondary",
                    disabled: detachDisabled,
                    tip: detachTip,
                    onClick: () => confirmDetachCache(lv.vg_name, lv.lv_name),
                });
            }

            tdAct.appendChild(
                createRowActions(cachePrimary, cacheOverflow, {
                    ariaLabel: `More cache actions for ${lvLabel}`,
                    tip: `Cache Actions for ${lvLabel}\n\nSafely flush and detach this SSD cache.`,
                })
            );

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
        if (dom["storage-cfg-backend"]) {
            args.push("--storage-backend", dom["storage-cfg-backend"].value || "lvm");
        }
        if (dom["storage-cfg-zfs-pool"]) {
            args.push("--zfs-pool", String(dom["storage-cfg-zfs-pool"].value || "").trim());
        }
        if (dom["storage-cfg-zfs-parent"]) {
            args.push("--zfs-parent-dataset", String(dom["storage-cfg-zfs-parent"].value || "").trim());
        }
        if (dom["storage-cfg-zfs-max-pct"] && dom["storage-cfg-zfs-max-pct"].value) {
            args.push("--zfs-max-pool-pct", String(dom["storage-cfg-zfs-max-pct"].value).trim());
        }
        if (dom["storage-cfg-zfs-snap-keep"] && dom["storage-cfg-zfs-snap-keep"].value) {
            args.push("--zfs-snap-keep", String(dom["storage-cfg-zfs-snap-keep"].value).trim());
        }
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
        for (const zv of (inv.zfs && inv.zfs.zvols) || []) {
            if (zv.dev_path) {
                options.push({
                    value: zv.dev_path,
                    label: `${zv.dev_path} — ZFS ZVOL ${H.formatBytes(zv.volsize_bytes)} (${zv.compression || "lz4"}, ${H.formatZfsBlockSize(zv.volblocksize_bytes)})`,
                });
            }
        }
        if (!options.length) {
            showToast("No unused physical disks, partitions, closed LVs, or ZFS ZVOLs are eligible for formatting.", "warn");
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
        if (dom["storage-fmt-cluster"]) {
            dom["storage-fmt-cluster"].value = dom["storage-fmt-device"].value.startsWith("/dev/zvol/") ? "65536" : "";
        }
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
        const isNtfs = scheme === "gpt-ntfs" || scheme === "mbr-ntfs" || scheme === "raw-ntfs";
        dom["storage-fmt-label-row"].hidden = scheme === "gpt-empty";
        if (dom["storage-fmt-cluster-row"]) {
            dom["storage-fmt-cluster-row"].hidden = !isNtfs;
        }
        dom["storage-fmt-init-dirs-row"].hidden = !isNtfs;
        dom["storage-fmt-expected"].textContent = dev || "-";
        dom["btn-storage-fmt-ok"].disabled =
            !dev || String(dom["storage-fmt-confirm"].value || "").trim() !== dev;
    }

    async function runStorageFormat(dryRun) {
        if (state.busyAction) {
            return;
        }
        const dev = dom["storage-fmt-device"].value;
        const scheme = dom["storage-fmt-scheme"].value;
        const isNtfs = scheme === "gpt-ntfs" || scheme === "mbr-ntfs" || scheme === "raw-ntfs";
        const label = scheme === "gpt-empty" ? "" : String(dom["storage-fmt-label"].value || "").trim();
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
        if (isNtfs && dom["storage-fmt-cluster"] && dom["storage-fmt-cluster"].value) {
            args.push("--ntfs-cluster-size", dom["storage-fmt-cluster"].value);
        }
        if (isNtfs && dom["storage-fmt-init-dirs"].checked) {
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
            clearStorageBusy();
            syncStorageFormatModalState();
        }
    }

    function collectEligibleRaidDevices(inv, options) {
        const opts = options || {};
        const groups = { md: [], disks: [], parts: [], pvs: [] };
        if (opts.includePvs) {
            for (const pv of (inv && inv.pvs) || []) {
                if (!pv.vg_name) {
                    groups.pvs.push({
                        dev: pv.pv_name,
                        group: "pv",
                        sizeBytes: Number(pv.pv_size_bytes) || 0,
                        hasPartitions: false,
                        text: `${pv.pv_name} — Unassigned LVM PV (${String(pv.media || "").toUpperCase()} ${H.formatBytes(pv.pv_size_bytes)})`,
                    });
                }
            }
        }
        for (const md of (inv && inv.md_arrays) || []) {
            if (md.can_use_as_raid_member) {
                const lvl = String(md.raid_level || "md").toUpperCase();
                groups.md.push({
                    dev: md.name,
                    group: "md",
                    sizeBytes: Number(md.size_bytes) || 0,
                    hasPartitions: false,
                    text: `${md.name} — MD ${lvl} (${H.formatStorageSize(md.size_bytes)}, ${(md.members || []).length} members) [Nested RAID]`,
                });
            }
        }
        for (const d of (inv && inv.disks) || []) {
            if (d.can_pvcreate || d.can_pvcreate_with_wipe) {
                const partCount = Array.isArray(d.partitions) ? d.partitions.length : 0;
                const suffix = partCount > 0 ? ` — has ${partCount} unused partition(s), auto-wipes if checked` : "";
                groups.disks.push({
                    dev: d.name,
                    group: "disk",
                    sizeBytes: Number(d.size_bytes) || 0,
                    hasPartitions: partCount > 0,
                    text: `${d.name} — Whole ${String(d.media || "disk").toUpperCase()} ${H.formatBytes(d.size_bytes)} (${d.model || "disk"})${suffix}`,
                });
            }
            for (const p of d.partitions || []) {
                if (p.can_pvcreate && !p.vg_name) {
                    groups.parts.push({
                        dev: p.name,
                        group: "part",
                        sizeBytes: Number(p.size_bytes) || 0,
                        hasPartitions: false,
                        text: `${p.name} — Partition ${H.formatBytes(p.size_bytes)} (${String(d.media || "disk").toUpperCase()}${p.on_os_disk ? ", on OS disk" : ""})`,
                    });
                }
            }
        }
        return groups;
    }

    function openStorageVgModal() {
        const inv = state.storageData;
        if (!inv) {
            loadStorageStatus({ quiet: false });
            return;
        }
        const groups = collectEligibleRaidDevices(inv, { includePvs: true });
        const candidates = [...groups.pvs, ...groups.md, ...groups.disks, ...groups.parts];

        const listEl = dom["storage-vg-devices-list"];
        dom["storage-vg-wipe"].checked = false;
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
                    cb.dataset.hasPartitions = item.hasPartitions ? "1" : "0";
                    cb.addEventListener("change", () => {
                        if (cb.checked && cb.dataset.hasPartitions === "1") {
                            dom["storage-vg-wipe"].checked = true;
                        }
                    });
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
        if (state.busyAction) {
            return;
        }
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
        if (dom["storage-vg-wipe"].checked) {
            args.push("--wipe-signatures");
        }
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
            clearStorageBusy();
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
        const isNtfs = fs === "gpt-ntfs" || fs === "mbr-ntfs" || fs === "ntfs";
        dom["storage-lv-init-dirs-row"].hidden =
            kind === "thinpool" || !isNtfs;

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
        if (state.busyAction) {
            return;
        }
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
            const isNtfs = fs === "gpt-ntfs" || fs === "mbr-ntfs" || fs === "ntfs";
            args.push("--filesystem", fs);
            const fsLabel = String(dom["storage-lv-fs-label"].value || "").trim();
            if (fsLabel) {
                args.push("--fs-label", fsLabel);
            }
            if (isNtfs && dom["storage-lv-init-dirs"].checked) {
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
            clearStorageBusy();
        }
    }

    function confirmRemovePv(pv) {
        const vgNote = pv.vg_name
            ? `Detach empty Physical Volume ${pv.pv_name} from VG '${pv.vg_name}' (vgreduce) and wipe its LVM PV label & disk signatures?`
            : `Remove LVM PV label and wipe disk signatures on unassigned PV ${pv.pv_name}?`;
        openConfirmModal(
            "Remove & Wipe Physical Volume",
            vgNote,
            "Remove / Wipe PV",
            async () => {
                state.busyAction = true;
                try {
                    const res = await runApi(
                        ["storage-pv-remove", "--device", pv.pv_name],
                        { requireAdmin: true }
                    );
                    showToast(res.detail || `Removed PV ${pv.pv_name}.`, "ok");
                    await loadStorageStatus({ quiet: true });
                    await refreshStatus({ quiet: true });
                } catch (err) {
                    showToast(`Remove PV failed: ${H.formatCockpitError(err)}`, "error");
                } finally {
                    clearStorageBusy();
                }
            },
            true
        );
    }

    function openStorageVgDeleteModal(vg) {
        state.deleteVgTarget = vg;
        const summaryParts = [
            `Volume Group: ${vg.vg_name} (${H.formatBytes(vg.vg_size_bytes)})`,
            `Member PVs: ${(vg.pv_names && vg.pv_names.join(", ")) || vg.pv_count}`,
            `Contained LVs: ${vg.lv_count} (${vg.snap_count} snapshots)`,
        ];
        dom["storage-vg-del-summary"].textContent = summaryParts.join(" · ");
        dom["storage-vg-del-force-lvs"].checked = true;
        dom["storage-vg-del-unexport"].checked = true;
        dom["storage-vg-del-disconnect"].checked = false;
        dom["storage-vg-del-unmount"].checked = true;
        dom["storage-vg-del-wipe-pvs"].checked = true;
        dom["storage-vg-del-preview"].hidden = true;
        dom["storage-vg-del-preview"].textContent = "";
        dom["storage-vg-del-expected"].textContent = vg.vg_name;
        dom["storage-vg-del-confirm"].value = "";
        setValidationMessage(dom["storage-vg-del-msg"], "");
        syncStorageVgDeleteState();
        dom["storage-vg-delete-modal"].hidden = false;
    }

    function closeStorageVgDeleteModal() {
        dom["storage-vg-delete-modal"].hidden = true;
        state.deleteVgTarget = null;
    }

    function syncStorageVgDeleteState() {
        const vg = state.deleteVgTarget;
        const expected = vg ? vg.vg_name : "";
        const typed = String(dom["storage-vg-del-confirm"].value || "").trim();
        dom["btn-storage-vg-del-ok"].disabled = !expected || typed !== expected || state.busyAction;
    }

    async function runStorageVgDelete(dryRun) {
        const vg = state.deleteVgTarget;
        if (!vg) {
            return;
        }
        const args = ["storage-vg-remove", "--vg", vg.vg_name];
        if (dom["storage-vg-del-force-lvs"].checked) {
            args.push("--force-remove-lvs");
        }
        if (dom["storage-vg-del-unexport"].checked) {
            args.push("--unexport-iscsi");
        }
        if (dom["storage-vg-del-disconnect"].checked) {
            args.push("--disconnect-clients");
        }
        if (dom["storage-vg-del-unmount"].checked) {
            args.push("--unmount-non-system");
        }
        if (!dom["storage-vg-del-wipe-pvs"].checked) {
            args.push("--keep-pvs");
        }
        if (dryRun) {
            args.push("--dry-run");
        }

        state.busyAction = true;
        syncStorageVgDeleteState();
        try {
            const res = await runApi(args, { requireAdmin: !dryRun });
            if (dryRun) {
                dom["storage-vg-del-preview"].textContent = (res.commands || []).join("\n");
                dom["storage-vg-del-preview"].hidden = false;
                setValidationMessage(dom["storage-vg-del-msg"], "Dry-run preview ready.", "ok");
            } else {
                closeStorageVgDeleteModal();
                showToast(res.detail || `Deleted VG ${vg.vg_name}.`, "ok");
                await loadStorageStatus({ quiet: true });
                await refreshStatus({ quiet: true });
            }
        } catch (err) {
            setValidationMessage(dom["storage-vg-del-msg"], H.formatCockpitError(err), "error");
        } finally {
            clearStorageBusy();
            syncStorageVgDeleteState();
        }
    }

    function openStorageLvDeleteModal(lv, isProtectedConfigured) {
        state.deleteLvTarget = { lv, isProtectedConfigured: Boolean(isProtectedConfigured) };
        const fullKey = `${lv.vg_name}/${lv.lv_name}`;
        dom["storage-lv-del-summary"].textContent =
            `Volume: ${fullKey} · Role: ${lv.role} · Size: ${H.formatBytes(lv.lv_size_bytes)}` +
            (lv.is_open ? " · Currently OPEN" : "");
        dom["storage-lv-del-unexport"].checked = Boolean(lv.is_open);
        dom["storage-lv-del-disconnect"].checked = false;
        dom["storage-lv-del-force-configured-row"].hidden = !isProtectedConfigured;
        dom["storage-lv-del-force-configured"].checked = false;
        dom["storage-lv-del-preview"].hidden = true;
        dom["storage-lv-del-preview"].textContent = "";
        dom["storage-lv-del-expected"].textContent = fullKey;
        dom["storage-lv-del-confirm"].value = "";
        setValidationMessage(dom["storage-lv-del-msg"], "");
        syncStorageLvDeleteState();
        dom["storage-lv-delete-modal"].hidden = false;
    }

    function closeStorageLvDeleteModal() {
        dom["storage-lv-delete-modal"].hidden = true;
        state.deleteLvTarget = null;
    }

    function syncStorageLvDeleteState() {
        const target = state.deleteLvTarget;
        const expected = target ? `${target.lv.vg_name}/${target.lv.lv_name}` : "";
        const typed = String(dom["storage-lv-del-confirm"].value || "").trim();
        const cfgOk = !target || !target.isProtectedConfigured || dom["storage-lv-del-force-configured"].checked;
        dom["btn-storage-lv-del-ok"].disabled = !expected || typed !== expected || !cfgOk || state.busyAction;
    }

    async function runStorageLvDelete(dryRun) {
        const target = state.deleteLvTarget;
        if (!target) {
            return;
        }
        const lv = target.lv;
        const args = ["storage-lv-remove", "--vg", lv.vg_name, "--lv", lv.lv_name];
        if (dom["storage-lv-del-unexport"].checked) {
            args.push("--unexport-iscsi");
        }
        if (dom["storage-lv-del-disconnect"].checked) {
            args.push("--disconnect-clients");
        }
        if (target.isProtectedConfigured && dom["storage-lv-del-force-configured"].checked) {
            args.push("--force-configured");
        }
        if (dryRun) {
            args.push("--dry-run");
        }

        state.busyAction = true;
        syncStorageLvDeleteState();
        try {
            const res = await runApi(args, { requireAdmin: !dryRun });
            if (dryRun) {
                dom["storage-lv-del-preview"].textContent = (res.commands || []).join("\n");
                dom["storage-lv-del-preview"].hidden = false;
                setValidationMessage(dom["storage-lv-del-msg"], "Dry-run preview ready.", "ok");
            } else {
                closeStorageLvDeleteModal();
                showToast(res.detail || `Removed ${lv.vg_name}/${lv.lv_name}.`, "ok");
                await loadStorageStatus({ quiet: true });
                await refreshStatus({ quiet: true });
            }
        } catch (err) {
            setValidationMessage(dom["storage-lv-del-msg"], H.formatCockpitError(err), "error");
        } finally {
            clearStorageBusy();
            syncStorageLvDeleteState();
        }
    }

    function openStorageRaidWizardModal() {
        const inv = state.storageData;
        if (!inv) {
            loadStorageStatus({ quiet: false });
            return;
        }
        const vgs = Array.isArray(inv.vgs) ? inv.vgs : [];
        const cfgPaths = inv.paths || {};
        dom["storage-rw-vg-existing"].replaceChildren(
            ...vgs.map((v) => {
                const o = document.createElement("option");
                o.value = v.vg_name;
                o.textContent = `${v.vg_name} (${H.formatBytes(v.vg_free_bytes)} free, ${v.pv_count} PVs)`;
                return o;
            })
        );

        // Count how many free whole disks / unassigned PVs exist
        const hasFreeDisks = (inv.disks || []).some((d) => d.can_pvcreate || d.can_pvcreate_with_wipe) ||
            (inv.pvs || []).some((pv) => !pv.vg_name);
        dom["storage-rw-mode"].value = (!hasFreeDisks && vgs.length > 0) ? "existing_vg" : "new_vg";

        const defVg = cfgPaths.vg || "vg_games";
        const vgNames = new Set(vgs.map((v) => v.vg_name));
        dom["storage-rw-vg"].value = vgNames.has(defVg)
            ? (defVg === "vg_games" ? "vg_raid5" : "vg_games")
            : defVg;
        if (vgs.length > 0) {
            dom["storage-rw-vg-existing"].value = vgNames.has(defVg) ? defVg : vgs[0].vg_name;
        }
        dom["storage-rw-wipe"].checked = false;
        dom["storage-rw-raid-type"].value = "raid5";
        dom["storage-rw-stripe-kb"].value = "";
        dom["storage-rw-mirrors"].value = "1";
        dom["storage-rw-layout"].value = "thinpool_master";
        dom["storage-rw-pool-name"].value = cfgPaths.thinpool_lv || "thinpool_game";
        dom["storage-rw-pool-size"].value = "80%FREE";
        dom["storage-rw-meta-size"].value = "1G";
        dom["storage-rw-lv-name"].value = cfgPaths.master_lv || "lv_game_master";
        dom["storage-rw-lv-size"].value = "2T";
        dom["storage-rw-fs"].value = "gpt-ntfs";
        dom["storage-rw-fs-label"].value = "Games";
        dom["storage-rw-init-dirs"].checked = true;
        const jobRunning = isJobRunning();
        dom["storage-rw-update-env"].checked = !jobRunning;
        dom["storage-rw-update-env"].disabled = jobRunning;
        dom["storage-rw-cache-enable"].checked = false;
        dom["storage-rw-cache-size"].value = "80%PVS";
        dom["storage-rw-cache-type"].value = "cache";
        dom["storage-rw-cache-mode"].value = "writethrough";
        dom["storage-rw-cache-wipe"].checked = false;
        dom["storage-rw-staging-enable"].checked = false;
        dom["storage-rw-staging-enable"].disabled = jobRunning;
        dom["storage-rw-staging-source"].value = "vg_lv";
        dom["storage-rw-staging-lv"].value = "lv_steam_staging";
        dom["storage-rw-staging-size"].value = "120G";
        dom["storage-rw-staging-mp"].value = cfgPaths.steam_download_staging || "/mnt/steam-staging";
        dom["storage-rw-preview"].hidden = true;
        dom["storage-rw-preview"].textContent = "";
        setValidationMessage(dom["storage-rw-msg"], "");

        populateStorageRaidWizardDevices();
        populateRaidWizardFastAndStagingDevices();
        syncStorageRaidWizardState();
        dom["storage-raid-wizard-modal"].hidden = false;
    }

    function populateRaidWizardFastAndStagingDevices() {
        const inv = state.storageData || {};
        const cacheDevs = [];
        const stgDevs = [];
        for (const pv of inv.pvs || []) {
            if (!pv.vg_name && pv.pv_free_bytes > 0) {
                cacheDevs.push({
                    value: pv.pv_name,
                    fast: Boolean(pv.is_fast),
                    hasFs: false,
                    label: `${pv.pv_name} — Unassigned ${String(pv.media || "PV").toUpperCase()} PV (${H.formatStorageSize(pv.pv_size_bytes)})`,
                });
            }
        }
        for (const d of inv.disks || []) {
            const isFast = d.media === "nvme" || d.media === "ssd";
            if (d.can_pvcreate || d.can_pvcreate_with_wipe) {
                cacheDevs.push({
                    value: d.name,
                    fast: isFast,
                    hasFs: Boolean(d.fstype || (d.partitions && d.partitions.length)),
                    label: `${d.name} — Whole ${String(d.media || "disk").toUpperCase()} ${H.formatStorageSize(d.size_bytes)} (${d.model || "disk"})`,
                });
            }
            if (d.can_partition) {
                stgDevs.push({
                    value: d.name,
                    fast: isFast,
                    label: `${d.name} — Whole ${String(d.media || "disk").toUpperCase()} ${H.formatStorageSize(d.size_bytes)}`,
                });
            }
            for (const p of d.partitions || []) {
                if (p.can_pvcreate && !p.vg_name && !cacheDevs.some((x) => x.value === p.name)) {
                    cacheDevs.push({
                        value: p.name,
                        fast: isFast,
                        hasFs: Boolean(p.fstype),
                        label: `${p.name} — Unused ${String(d.media || "disk").toUpperCase()} Partition ${H.formatStorageSize(p.size_bytes)}${p.on_os_disk ? " (on OS disk)" : ""}`,
                    });
                }
                if (p.can_format && !p.vg_name && !stgDevs.some((x) => x.value === p.name)) {
                    stgDevs.push({
                        value: p.name,
                        fast: isFast,
                        label: `${p.name} — Partition ${H.formatStorageSize(p.size_bytes)}${p.fstype ? ` (${p.fstype})` : ""}${p.on_os_disk ? " (on OS disk)" : ""}`,
                    });
                }
            }
        }
        cacheDevs.sort((a, b) => Number(b.fast) - Number(a.fast));
        stgDevs.sort((a, b) => Number(b.fast) - Number(a.fast));
        dom["storage-rw-cache-dev"].replaceChildren(
            ...(cacheDevs.length ? cacheDevs : [{ value: "", label: "(no unused SSD/partition available)" }]).map((c) => {
                const o = document.createElement("option");
                o.value = c.value;
                o.dataset.hasFs = c.hasFs ? "1" : "0";
                o.textContent = c.label;
                return o;
            })
        );
        dom["storage-rw-staging-dev"].replaceChildren(
            ...(stgDevs.length ? stgDevs : [{ value: "", label: "(no unused partition/disk available)" }]).map((c) => {
                const o = document.createElement("option");
                o.value = c.value;
                o.textContent = c.label;
                return o;
            })
        );
    }

    function closeStorageRaidWizardModal() {
        dom["storage-raid-wizard-modal"].hidden = true;
    }

    function populateStorageRaidWizardDevices() {
        const inv = state.storageData || {};
        const mode = dom["storage-rw-mode"].value;
        const listEl = dom["storage-rw-devices-list"];
        const candidates = [];

        if (mode === "new_vg") {
            dom["storage-rw-devices-label"].textContent = "Select Physical Disks, Nested MD Arrays, or Unassigned PVs";
            const groups = collectEligibleRaidDevices(inv, { includePvs: true });
            for (const item of [...groups.pvs, ...groups.md, ...groups.disks]) {
                candidates.push({
                    dev: item.dev,
                    sizeBytes: item.sizeBytes,
                    hasPartitions: item.hasPartitions,
                    checked: false,
                    text: item.text,
                });
            }
        } else {
            const selVg = dom["storage-rw-vg-existing"].value;
            dom["storage-rw-devices-label"].textContent = "PVs in Selected VG (leave all unchecked to span entire VG, or choose specific PVs)";
            for (const pv of inv.pvs || []) {
                if (pv.vg_name === selVg) {
                    candidates.push({
                        dev: pv.pv_name,
                        sizeBytes: Number(pv.pv_free_bytes) || Number(pv.pv_size_bytes) || 0,
                        hasPartitions: false,
                        checked: false,
                        text: `${pv.pv_name} — ${String(pv.media || "disk").toUpperCase()} (${H.formatBytes(pv.pv_free_bytes)} free / ${H.formatBytes(pv.pv_size_bytes)})`,
                    });
                }
            }
        }

        if (!candidates.length) {
            const p = document.createElement("p");
            p.className = "muted";
            p.textContent = mode === "new_vg"
                ? "No free physical disks detected (Delete the old VG first to free disks)."
                : "No Physical Volumes found in the selected Volume Group.";
            listEl.replaceChildren(p);
            return;
        }

        listEl.replaceChildren(
            ...candidates.map((item) => {
                const lbl = document.createElement("label");
                lbl.className = "check-label";
                const cb = document.createElement("input");
                cb.type = "checkbox";
                cb.value = item.dev;
                cb.checked = item.checked;
                cb.dataset.sizeBytes = String(item.sizeBytes);
                cb.dataset.hasPartitions = item.hasPartitions ? "1" : "0";
                cb.addEventListener("change", () => {
                    if (cb.checked && cb.dataset.hasPartitions === "1") {
                        dom["storage-rw-wipe"].checked = true;
                    }
                    syncStorageRaidWizardState();
                });
                const sp = document.createElement("span");
                sp.textContent = item.text;
                lbl.append(cb, sp);
                return lbl;
            })
        );
    }

    function syncStorageRaidWizardState() {
        const inv = state.storageData || {};
        const mode = dom["storage-rw-mode"].value;
        const layout = dom["storage-rw-layout"].value;
        const fs = dom["storage-rw-fs"].value;
        const raidType = dom["storage-rw-raid-type"].value;
        const mirrors = Math.max(1, Number(dom["storage-rw-mirrors"].value || 1));

        dom["storage-rw-vg-new-row"].hidden = mode !== "new_vg";
        dom["storage-rw-vg-existing-row"].hidden = mode !== "existing_vg";
        dom["storage-rw-wipe-row"].hidden = mode !== "new_vg";
        dom["storage-rw-mirrors-row"].hidden = raidType !== "raid1";
        dom["storage-rw-pool-row"].hidden = layout !== "thinpool_master";
        dom["storage-rw-fs-label-row"].hidden = fs === "none";
        dom["storage-rw-init-dirs-row"].hidden =
            !(fs === "gpt-ntfs" || fs === "mbr-ntfs" || fs === "raw-ntfs");

        dom["storage-rw-cache-fields"].hidden = !dom["storage-rw-cache-enable"].checked;
        dom["storage-rw-staging-fields"].hidden = !dom["storage-rw-staging-enable"].checked;
        const stgSource = dom["storage-rw-staging-source"].value || "vg_lv";
        dom["storage-rw-staging-lv-row"].hidden = stgSource !== "vg_lv" && stgSource !== "vg_lv_ssd";
        dom["storage-rw-staging-dev-row"].hidden = stgSource !== "partition";

        const checkedBoxes = Array.from(
            dom["storage-rw-devices-list"].querySelectorAll("input[type='checkbox']:checked")
        );
        let sizes = checkedBoxes.map((el) => Number(el.dataset.sizeBytes || 0)).filter((n) => n > 0);
        if (mode === "existing_vg" && !sizes.length) {
            const selVg = dom["storage-rw-vg-existing"].value;
            sizes = (inv.pvs || [])
                .filter((pv) => pv.vg_name === selVg)
                .map((pv) => Number(pv.pv_free_bytes) || Number(pv.pv_size_bytes) || 0)
                .filter((n) => n > 0);
        }

        const plan = H.computeNasSpacePlan({
            disks: sizes,
            raidType,
            mirrors,
            layout,
            poolSize: dom["storage-rw-pool-size"].value,
            metaSize: dom["storage-rw-meta-size"].value,
            lvSize: dom["storage-rw-lv-size"].value,
            stagingOnVg: dom["storage-rw-staging-enable"].checked && stgSource === "vg_lv",
            stagingSize: dom["storage-rw-staging-size"].value,
        });

        const capBox = dom["storage-rw-capacity"];
        const barEl = dom["storage-rw-space-bar"];
        const legEl = dom["storage-rw-space-legend"];
        if (!sizes.length) {
            capBox.className = "alert alert-info storage-wizard-banner";
            capBox.textContent = mode === "new_vg"
                ? `Select at least ${plan.raidInfo.minPvs} disk(s) above for ${raidType.toUpperCase()}.`
                : "Select or create a Volume Group with PVs to inspect capacity.";
            barEl.hidden = true;
            legEl.hidden = true;
            return;
        }

        if (!plan.valid || plan.warnings.length) {
            capBox.className = plan.valid
                ? "alert alert-info storage-wizard-banner"
                : "alert alert-warning storage-wizard-banner";
            capBox.textContent = plan.warnings.length
                ? plan.warnings.join(" ")
                : `${H.formatStorageSize(plan.usableArrayBytes)} usable RAID capacity.`;
        } else {
            capBox.className = "alert alert-info storage-wizard-banner";
            capBox.textContent = `Raw array: ${H.formatStorageSize(plan.rawBytes)} (${plan.pvCount} PVs) -> Usable ${raidType.toUpperCase()}: ${H.formatStorageSize(plan.usableArrayBytes)} · Game allocation: ${H.formatStorageSize(plan.primaryLogicalBytes)} usable (${H.formatStorageSize(plan.primaryRawBytes)} raw) · Remaining VG free: ${H.formatStorageSize(plan.remainingRawBytes)} raw.`;
        }
        barEl.hidden = false;
        legEl.hidden = false;
        renderVisualBarInto(barEl, legEl, plan.segments);
    }

    async function runStorageRaidWizard(dryRun) {
        if (state.busyAction) {
            return;
        }
        const mode = dom["storage-rw-mode"].value;
        const vg = mode === "existing_vg"
            ? dom["storage-rw-vg-existing"].value
            : String(dom["storage-rw-vg"].value || "").trim();
        const selected = Array.from(
            dom["storage-rw-devices-list"].querySelectorAll("input[type='checkbox']:checked")
        ).map((el) => el.value);
        const layout = dom["storage-rw-layout"].value;
        const raidType = dom["storage-rw-raid-type"].value || "raid5";
        const lvName = String(dom["storage-rw-lv-name"].value || "").trim();
        const lvSize = String(dom["storage-rw-lv-size"].value || "").trim();
        const poolName = String(dom["storage-rw-pool-name"].value || "").trim();
        const poolSize = String(dom["storage-rw-pool-size"].value || "").trim();

        if (!vg || !lvName || !lvSize || (layout === "thinpool_master" && (!poolName || !poolSize))) {
            setValidationMessage(
                dom["storage-rw-msg"],
                "Volume Group, Thin Pool name/size, and Target LV name/size are required.",
                "error"
            );
            return;
        }
        if (mode === "new_vg" && !selected.length) {
            setValidationMessage(
                dom["storage-rw-msg"],
                "Select at least one physical disk or unassigned PV.",
                "error"
            );
            return;
        }

        const planObj = {};
        if (dom["storage-rw-cache-enable"].checked) {
            const fastDev = dom["storage-rw-cache-dev"].value;
            if (!fastDev) {
                setValidationMessage(dom["storage-rw-msg"], "Select a fast SSD/NVMe device or partition for LVM cache.", "error");
                return;
            }
            planObj.cache_config = {
                fast_device: fastDev,
                cache_size: String(dom["storage-rw-cache-size"].value || "100%PVS").trim() || "100%PVS",
                cache_type: dom["storage-rw-cache-type"].value || "cache",
                cache_mode: dom["storage-rw-cache-mode"].value || "writethrough",
                wipe_signatures: dom["storage-rw-cache-wipe"].checked,
            };
        }
        if (dom["storage-rw-staging-enable"].checked) {
            const stSource = dom["storage-rw-staging-source"].value || "vg_lv";
            const stMp = String(dom["storage-rw-staging-mp"].value || "/mnt/steam-staging").trim();
            if (!stMp) {
                setValidationMessage(dom["storage-rw-msg"], "Enter a mount point for ext4 Steam staging.", "error");
                return;
            }
            const stCfg = {
                source_kind: stSource === "vg_lv_ssd" ? "vg_lv" : stSource,
                mount_point: stMp,
                persist_fstab: true,
            };
            if (stSource === "vg_lv" || stSource === "vg_lv_ssd") {
                stCfg.lv_name = String(dom["storage-rw-staging-lv"].value || "lv_steam_staging").trim();
                stCfg.lv_size = String(dom["storage-rw-staging-size"].value || "120G").trim();
                if (stSource === "vg_lv_ssd") {
                    if (!planObj.cache_config || !planObj.cache_config.fast_device) {
                        setValidationMessage(
                            dom["storage-rw-msg"],
                            "Enable 'Attach SSD / NVMe LVM Cache' and choose a cache SSD/partition to share it with ext4 Steam staging.",
                            "error"
                        );
                        return;
                    }
                    const cSize = String(planObj.cache_config.cache_size || "").trim().toUpperCase();
                    if (cSize === "100%PVS" || cSize === "100%FREE" || cSize === "100%VG") {
                        setValidationMessage(
                            dom["storage-rw-msg"],
                            "Set Cache Allocation Size below 100%PVS (e.g. 80%PVS) to leave free extents on the SSD for ext4 Steam staging.",
                            "error"
                        );
                        return;
                    }
                    stCfg.pv_devices = [planObj.cache_config.fast_device];
                }
            } else if (stSource === "partition") {
                const stDev = dom["storage-rw-staging-dev"].value;
                if (!stDev) {
                    setValidationMessage(dom["storage-rw-msg"], "Select a partition/disk for ext4 Steam staging.", "error");
                    return;
                }
                stCfg.device = stDev;
                stCfg.format_ext4 = true;
            } else {
                stCfg.existing_path = stMp;
            }
            planObj.staging_config = stCfg;
        }

        const args = [
            "storage-raid-setup",
            "--vg",
            vg,
            "--raid-type",
            raidType,
            "--layout",
            layout,
            "--lv-name",
            lvName,
            "--lv-size",
            lvSize,
            "--filesystem",
            dom["storage-rw-fs"].value || "gpt-ntfs",
        ];
        if (mode === "existing_vg") {
            args.push("--use-existing-vg");
        }
        if (selected.length) {
            args.push("--devices", selected.join(","));
        }
        if (mode === "new_vg" && dom["storage-rw-wipe"].checked) {
            args.push("--wipe-signatures");
        }
        if (raidType === "raid1") {
            const mirrors = String(dom["storage-rw-mirrors"].value || "1").trim();
            if (mirrors) {
                args.push("--mirrors", mirrors);
            }
        }
        const stripeKb = String(dom["storage-rw-stripe-kb"].value || "").trim();
        if (stripeKb) {
            args.push("--stripe-size-kb", stripeKb);
        }
        if (layout === "thinpool_master") {
            args.push(
                "--pool-name",
                poolName,
                "--pool-size",
                poolSize,
                "--meta-size",
                String(dom["storage-rw-meta-size"].value || "1G").trim() || "1G"
            );
        }
        const fs = dom["storage-rw-fs"].value || "gpt-ntfs";
        const fsLabel = String(dom["storage-rw-fs-label"].value || "").trim();
        if (fs !== "none" && fsLabel) {
            args.push("--fs-label", fsLabel);
        }
        if ((fs === "gpt-ntfs" || fs === "mbr-ntfs" || fs === "raw-ntfs") && dom["storage-rw-init-dirs"].checked) {
            args.push("--init-game-dirs");
        }
        if (dom["storage-rw-update-env"].checked) {
            args.push("--update-env-paths");
        }
        if (Object.keys(planObj).length > 0) {
            args.push("--plan-json", JSON.stringify(planObj));
        }
        if (dryRun) {
            args.push("--dry-run");
        }

        state.busyAction = true;
        try {
            const res = await runApi(args, { requireAdmin: !dryRun });
            if (dryRun) {
                dom["storage-rw-preview"].textContent = (res.commands || []).join("\n");
                dom["storage-rw-preview"].hidden = false;
                setValidationMessage(dom["storage-rw-msg"], "Dry-run preview ready.", "ok");
            } else {
                closeStorageRaidWizardModal();
                showToast(res.detail || `Provisioned RAID LVM in ${vg}.`, "ok");
                await loadStorageStatus({ quiet: true });
                await refreshStatus({ quiet: true });
            }
        } catch (err) {
            setValidationMessage(dom["storage-rw-msg"], H.formatCockpitError(err), "error");
        } finally {
            clearStorageBusy();
        }
    }

    function openStorageCacheModal(preselectVg, preselectLv, preselectFastDev) {
        const inv = state.storageData;
        if (!inv) {
            loadStorageStatus({ quiet: false });
            return;
        }
        const allTargets = (inv.lvs || []).filter(
            (l) => (l.role === "thin-pool" || l.role === "thick") && !l.cached
        );
        const jobRunning = isJobRunning();
        const targets = jobRunning
            ? allTargets.filter((l) => !H.isStorageLvLockedByGameJob(l, inv.paths, inv.host_mounts))
            : allTargets;
        if (!targets.length) {
            showToast(
                jobRunning && allTargets.length
                    ? "Only configured game volumes are uncached; wait for the active game job to finish before attaching cache to them."
                    : "No uncached Thin Pools or Thick/RAID LVs available.",
                "warn"
            );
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
        if (preselectFastDev) {
            const opts = Array.from(dom["storage-cache-fast-dev"].options);
            const matched = opts.find((o) => o.value === preselectFastDev);
            if (matched) {
                dom["storage-cache-fast-dev"].value = preselectFastDev;
            }
        }
        const selOpt = dom["storage-cache-fast-dev"].selectedOptions[0];
        dom["storage-cache-wipe"].checked = Boolean(selOpt && selOpt.dataset.hasFs === "1");
        dom["storage-cache-size"].value = "100%PVS";
        dom["storage-cache-lv"].value = "";
        dom["storage-cache-type"].value = "cache";
        dom["storage-cache-mode"].value = "writethrough";
        dom["storage-cache-chunk"].value = "auto";
        dom["storage-cache-mig"].value = "";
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
                    hasFs: false,
                    label: `${pv.pv_name} — ${tag} in ${pv.vg_name || "free"} (${H.formatBytes(pv.pv_free_bytes)} free)`,
                });
            }
        }
        for (const d of inv.disks || []) {
            const isFast = d.media === "nvme" || d.media === "ssd";
            if (d.can_pvcreate || d.can_pvcreate_with_wipe) {
                devs.push({
                    value: d.name,
                    fast: isFast,
                    hasFs: Boolean(d.fstype || (d.partitions && d.partitions.length)),
                    label: `${d.name} — Unused ${String(d.media).toUpperCase()} ${H.formatBytes(d.size_bytes)} (${d.model || "disk"})`,
                });
            }
            for (const p of d.partitions || []) {
                if (p.can_pvcreate && !p.vg_name && !devs.some((x) => x.value === p.name)) {
                    devs.push({
                        value: p.name,
                        fast: isFast,
                        hasFs: Boolean(p.fstype),
                        label: `${p.name} — Unused ${String(d.media).toUpperCase()} Partition ${H.formatBytes(p.size_bytes)}${p.on_os_disk ? " (on OS disk)" : ""}`,
                    });
                }
            }
        }
        devs.sort((a, b) => Number(b.fast) - Number(a.fast));
        dom["storage-cache-fast-dev"].replaceChildren(
            ...devs.map((d) => {
                const o = document.createElement("option");
                o.value = d.value;
                o.dataset.hasFs = d.hasFs ? "1" : "0";
                o.textContent = d.label;
                return o;
            })
        );
    }

    function syncStorageCacheModalState() {
        const ctype = dom["storage-cache-type"].value;
        const cmode = dom["storage-cache-mode"].value;
        const isDmCache = ctype === "cache";
        dom["storage-cache-mode-row"].hidden = !isDmCache;
        dom["storage-cache-tuning-row"].hidden = !isDmCache;
        dom["storage-cache-wb-warn"].hidden = !(ctype === "writecache" || cmode === "writeback");
    }

    function closeStorageCacheModal() {
        dom["storage-cache-modal"].hidden = true;
    }

    async function runStorageCacheAttach(dryRun) {
        if (state.busyAction) {
            return;
        }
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
        const ctype = dom["storage-cache-type"].value || "cache";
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
            ctype,
            "--cache-mode",
            dom["storage-cache-mode"].value || "writethrough",
        ];
        if (ctype === "cache") {
            const chunkSize = String(dom["storage-cache-chunk"].value || "auto").trim() || "auto";
            args.push("--chunk-size", chunkSize);
            const migVal = String(dom["storage-cache-mig"].value || "").trim();
            if (migVal) {
                args.push("--migration-threshold", migVal);
            }
        }
        const cacheLv = String(dom["storage-cache-lv"].value || "").trim();
        if (cacheLv) {
            args.push("--cache-lv", cacheLv);
        }
        if (!dom["storage-cache-auto-extend"].checked) {
            args.push("--no-auto-extend-vg");
        }
        if (dom["storage-cache-wipe"].checked) {
            args.push("--wipe-signatures");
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
            clearStorageBusy();
        }
    }

    function openStorageCacheTuneModal(lv) {
        if (!lv || !lv.cache) {
            return;
        }
        const c = lv.cache;
        const lvchangeTarget =
            lv.role === "thin-pool"
                ? `${lv.vg_name}/${lv.lv_name}_tdata`
                : `${lv.vg_name}/${lv.lv_name}`;
        state.cacheTuneTarget = {
            vg_name: lv.vg_name,
            lv_name: lv.lv_name,
            role: lv.role,
            lvchange_target: lvchangeTarget,
            mode: c.mode || "writethrough",
            policy: c.policy || "smq",
            chunk_size_bytes: c.chunk_size_bytes,
            migration_threshold: c.migration_threshold,
            dirty_blocks: Number(c.dirty_blocks || 0),
        };
        dom["storage-cache-tune-target-label"].textContent = lvchangeTarget;
        const curSummaryParts = [
            `Mode: ${state.cacheTuneTarget.mode}`,
            `Policy: ${state.cacheTuneTarget.policy}`,
        ];
        const chunkStr = H.formatCacheChunkSize(c.chunk_size_bytes);
        if (chunkStr) {
            curSummaryParts.push(`Chunk: ${chunkStr}`);
        }
        curSummaryParts.push(
            `migration_threshold: ${c.migration_threshold !== null && c.migration_threshold !== undefined ? c.migration_threshold : "2048 (default)"}`
        );
        curSummaryParts.push(`Dirty blocks: ${state.cacheTuneTarget.dirty_blocks}`);
        dom["storage-cache-tune-current"].textContent = `Current: ${curSummaryParts.join(" · ")}`;

        dom["storage-cache-tune-mode"].value = state.cacheTuneTarget.mode;
        dom["storage-cache-tune-mig"].value =
            c.migration_threshold !== null && c.migration_threshold !== undefined
                ? String(c.migration_threshold)
                : "";
        dom["storage-cache-tune-preview"].hidden = true;
        setValidationMessage(dom["storage-cache-tune-msg"], "");
        syncStorageCacheTuneModalState();
        dom["storage-cache-tune-modal"].hidden = false;
    }

    function syncStorageCacheTuneModalState() {
        const tgt = state.cacheTuneTarget;
        if (!tgt) {
            return;
        }
        const nextMode = dom["storage-cache-tune-mode"].value || tgt.mode;
        const nextMig = String(dom["storage-cache-tune-mig"].value || "").trim();
        const impact = H.describeCacheTuneImpact({
            currentMode: tgt.mode,
            nextMode,
            currentThreshold: tgt.migration_threshold,
            nextThreshold: nextMig,
            dirtyBlocks: tgt.dirty_blocks,
        });
        const box = dom["storage-cache-tune-impact"];
        box.className = `alert alert-${impact.level === "warn" ? "warning" : impact.level === "ok" ? "info" : impact.level}`;
        const title = document.createElement("strong");
        title.textContent =
            impact.level === "danger"
                ? "Cannot apply:"
                : impact.level === "warn"
                    ? "Trade-off / Caution:"
                    : "What this change will do:";
        const ul = document.createElement("ul");
        ul.className = "cache-impact-list";
        for (const line of impact.lines) {
            const li = document.createElement("li");
            li.textContent = line;
            ul.appendChild(li);
        }
        box.replaceChildren(title, ul);
        dom["btn-storage-cache-tune-ok"].disabled = impact.level === "danger";
    }

    function closeStorageCacheTuneModal() {
        dom["storage-cache-tune-modal"].hidden = true;
        state.cacheTuneTarget = null;
    }

    async function runStorageCacheTune(dryRun) {
        if (state.busyAction) {
            return;
        }
        const tgt = state.cacheTuneTarget;
        if (!tgt) {
            return;
        }
        const nextMode = String(dom["storage-cache-tune-mode"].value || "").trim();
        const nextMig = String(dom["storage-cache-tune-mig"].value || "").trim();
        const args = [
            "storage-cache-tune",
            "--vg",
            tgt.vg_name,
            "--target-lv",
            tgt.lv_name,
        ];
        if (nextMode && (nextMode !== tgt.mode || !nextMig)) {
            args.push("--cache-mode", nextMode);
        }
        if (nextMig) {
            args.push("--migration-threshold", nextMig);
        }
        if (dryRun) {
            args.push("--dry-run");
        }
        state.busyAction = true;
        try {
            const res = await runApi(args, { requireAdmin: !dryRun });
            if (dryRun) {
                dom["storage-cache-tune-preview"].textContent = (res.commands || []).join("\n");
                dom["storage-cache-tune-preview"].hidden = false;
                setValidationMessage(dom["storage-cache-tune-msg"], "Dry-run preview ready.", "ok");
            } else {
                closeStorageCacheTuneModal();
                showToast(res.detail || `Updated cache settings on ${tgt.vg_name}/${tgt.lv_name}.`, "ok");
                await loadStorageStatus({ quiet: true });
                await refreshStatus({ quiet: true });
            }
        } catch (err) {
            setValidationMessage(dom["storage-cache-tune-msg"], H.formatCockpitError(err), "error");
        } finally {
            clearStorageBusy();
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
                    clearStorageBusy();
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
        const cfgPaths = inv.paths || {};
        const protectedSet = new Set(
            [
                cfgPaths.master_lv,
                cfgPaths.thinpool_lv,
                ...(Array.isArray(cfgPaths.clones) ? cfgPaths.clones : []),
            ].filter(Boolean)
        );
        const candidates = [];
        for (const lv of inv.lvs || []) {
            const isProtectedConfigured =
                lv.vg_name === cfgPaths.vg && protectedSet.has(lv.lv_name);
            if (lv.role === "thick" || (lv.role === "thin" && !isProtectedConfigured)) {
                candidates.push({
                    value: lv.dev_path,
                    label: `${lv.dev_path} — LVM ${lv.role} (${H.formatBytes(lv.lv_size_bytes)})`,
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
        const jobRunning = isJobRunning();
        const curStaging = (inv.paths && inv.paths.steam_download_staging) || "/mnt/steam-staging";
        dom["storage-mnt-point"].value = jobRunning ? "/mnt/data" : curStaging;
        dom["storage-mnt-fstab"].checked = true;
        dom["storage-mnt-set-staging"].checked = !jobRunning;
        dom["storage-mnt-set-staging"].disabled = jobRunning;
        if (dom["storage-mnt-set-staging"].parentElement) {
            dom["storage-mnt-set-staging"].parentElement.dataset.tip = jobRunning
                ? "Staging Path Locked\n\nCannot change STEAM_DOWNLOAD_STAGING while a game install or update job is currently running."
                : "Use as Steam Download Staging\n\nAlso saves this mount point as STEAM_DOWNLOAD_STAGING in .env so SteamCMD immediately uses this fast ext4 folder for temporary downloads.";
        }
        setValidationMessage(dom["storage-mnt-msg"], "");
        dom["storage-mount-modal"].hidden = false;
    }

    function closeStorageMountModal() {
        dom["storage-mount-modal"].hidden = true;
    }

    async function submitStorageMount() {
        if (state.busyAction) {
            return;
        }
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
            clearStorageBusy();
        }
    }

    function confirmDeleteDiskPartition(part) {
        openConfirmModal(
            "Delete Unused Partition",
            `Delete unused partition ${part.name} (${H.formatStorageSize(part.size_bytes)}) and wipe any stale filesystem signatures on it?${part.on_os_disk ? " Sibling OS partitions on this disk are not modified." : ""}`,
            "Delete Partition",
            async () => {
                state.busyAction = true;
                try {
                    const res = await runApi(
                        ["storage-part-delete", "--device", part.name],
                        { requireAdmin: true }
                    );
                    showToast(res.detail || `Deleted partition ${part.name}.`, "ok");
                    await loadStorageStatus({ quiet: true });
                    await refreshStatus({ quiet: true });
                } catch (err) {
                    showToast(`Delete partition failed: ${H.formatCockpitError(err)}`, "error");
                } finally {
                    clearStorageBusy();
                }
            },
            true
        );
    }

    // --- Provision Master iSCSI Modal ---

    function openProvisionMasterModal() {
        if (!hasAdminAccess()) {
            showToast("Enable Administrative Access in Cockpit to setup master iSCSI.", "warn");
            return;
        }
        const st = state.status || {};
        const m = st.master || {};
        const inv = state.storageData || {};
        const defaults = inv.master_defaults || {};
        const existingTargets = collectExistingTargetLabels();
        const sugIqn = defaults.suggested_iqn || H.suggestCloneIqn(m.lv || "lv_game_master", existingTargets);
        const sugBs = defaults.suggested_backstore || H.suggestBackstoreName(m.lv || "lv_game_master");

        state.provisionMasterCustomIqn = false;
        state.provisionMasterCustomBs = false;
        dom["provision-master-summary"].textContent = `Volume: ${m.vg || "vg_raid0"}/${m.lv || "lv_game_master"}`;
        dom["provision-master-iqn"].value = sugIqn;
        dom["provision-master-backstore"].value = sugBs;
        dom["provision-master-portal-ip"].value = "0.0.0.0";
        dom["provision-master-portal-port"].value = "3260";
        dom["provision-master-acl-mode"].value = "demo";
        dom["provision-master-initiators-row"].hidden = true;
        dom["provision-master-initiators"].value = "";
        dom["provision-master-expose-now"].checked = false;
        setValidationMessage(dom["provision-master-msg"], "");
        dom["provision-master-modal"].hidden = false;
    }

    function closeProvisionMasterModal() {
        dom["provision-master-modal"].hidden = true;
    }

    async function submitProvisionMaster() {
        let normIqn;
        let normBs;
        try {
            normIqn = H.validateIscsiIqn(dom["provision-master-iqn"].value, "Master target IQN");
            normBs = H.validateBackstoreName(dom["provision-master-backstore"].value);
        } catch (err) {
            setValidationMessage(dom["provision-master-msg"], err.message, "error");
            return;
        }
        const aclMode = dom["provision-master-acl-mode"].value || "demo";
        const args = [
            "provision-master-iscsi",
            "--iqn",
            normIqn,
            "--backstore",
            normBs,
            "--portal-ip",
            String(dom["provision-master-portal-ip"].value || "0.0.0.0").trim(),
            "--portal-port",
            String(dom["provision-master-portal-port"].value || "3260").trim(),
            "--acl-mode",
            aclMode,
        ];
        if (aclMode === "static") {
            const rawInits = String(dom["provision-master-initiators"].value || "")
                .split(",")
                .map((s) => s.trim())
                .filter(Boolean);
            if (!rawInits.length) {
                setValidationMessage(dom["provision-master-msg"], "Enter at least one allowed initiator IQN.", "error");
                return;
            }
            args.push("--initiators", rawInits.join(","));
        }
        if (dom["provision-master-expose-now"].checked) {
            args.push("--expose-now");
        }

        state.busyAction = true;
        dom["btn-provision-master-ok"].disabled = true;
        try {
            const res = await runApi(args, { requireAdmin: true });
            closeProvisionMasterModal();
            showToast(res.message || `Provisioned master iSCSI target ${normIqn}.`, "ok");
            await refreshStatus({ quiet: true });
            await loadStorageStatus({ quiet: true });
        } catch (err) {
            setValidationMessage(dom["provision-master-msg"], H.formatCockpitError(err), "error");
        } finally {
            clearStorageBusy();
            dom["btn-provision-master-ok"].disabled = false;
        }
    }

    // --- Interactive Disk Partitioner Modal ---

    function openStoragePartPlanModal(preselectDev) {
        const inv = state.storageData;
        if (!inv) {
            loadStorageStatus({ quiet: false });
            return;
        }
        const candidates = (inv.disks || []).filter((d) => d.can_partition);
        if (!candidates.length) {
            showToast("No unused whole physical disks available (use 'Add Partition' for unallocated free space on existing disks).", "warn");
            return;
        }
        dom["storage-pp-device"].replaceChildren(
            ...candidates.map((d) => {
                const o = document.createElement("option");
                o.value = d.name;
                o.textContent = `${d.name} — ${String(d.media || "disk").toUpperCase()} ${H.formatStorageSize(d.size_bytes)} (${d.model || "disk"})`;
                return o;
            })
        );
        if (preselectDev && candidates.some((d) => d.name === preselectDev)) {
            dom["storage-pp-device"].value = preselectDev;
        }
        dom["storage-pp-table"].value = "gpt";
        state.partPlanRows = [{ role: "lvm", size: "remaining", label: "" }];
        dom["storage-pp-confirm"].value = "";
        dom["storage-pp-preview"].hidden = true;
        dom["storage-pp-preview"].textContent = "";
        setValidationMessage(dom["storage-pp-msg"], "");
        renderStoragePartPlanRows();
        syncStoragePartPlanState();
        dom["storage-part-plan-modal"].hidden = false;
    }

    function closeStoragePartPlanModal() {
        dom["storage-part-plan-modal"].hidden = true;
    }

    function applyStoragePartPlanPreset(preset) {
        if (preset === "lvm") {
            state.partPlanRows = [{ role: "lvm", size: "remaining", label: "" }];
        } else if (preset === "split") {
            state.partPlanRows = [
                { role: "ext4", size: "500G", label: "Data" },
                { role: "lvm", size: "remaining", label: "" },
            ];
        } else if (preset === "ssd") {
            state.partPlanRows = [
                { role: "lvm", size: "150G", label: "" },
                { role: "ext4", size: "remaining", label: "SteamStage" },
            ];
        }
        renderStoragePartPlanRows();
        syncStoragePartPlanState();
    }

    function renderStoragePartPlanRows() {
        const container = dom["storage-pp-rows"];
        container.replaceChildren(
            ...state.partPlanRows.map((rowData, idx) => {
                const row = document.createElement("div");
                row.className = "plan-row-grid";

                const fRole = document.createElement("div");
                const l1 = document.createElement("label");
                l1.className = "form-label";
                l1.textContent = `Part #${idx + 1} Role`;
                const sRole = document.createElement("select");
                sRole.className = "form-control";
                for (const [val, txt] of [
                    ["lvm", "LVM PV"],
                    ["ext4", "ext4 FS"],
                    ["ntfs", "NTFS FS"],
                    ["empty", "Empty Partition"],
                ]) {
                    const o = document.createElement("option");
                    o.value = val;
                    o.textContent = txt;
                    sRole.appendChild(o);
                }
                sRole.value = rowData.role || "lvm";
                sRole.addEventListener("change", () => {
                    rowData.role = sRole.value;
                    syncStoragePartPlanState();
                });
                fRole.append(l1, sRole);

                const fSize = document.createElement("div");
                const l2 = document.createElement("label");
                l2.className = "form-label";
                l2.textContent = "Size (or 'remaining')";
                const iSize = document.createElement("input");
                iSize.type = "text";
                iSize.className = "form-control";
                iSize.value = rowData.size || "";
                iSize.placeholder = "remaining / 200G / 512M";
                iSize.addEventListener("input", () => {
                    rowData.size = iSize.value;
                    syncStoragePartPlanState();
                });
                fSize.append(l2, iSize);

                const fLbl = document.createElement("div");
                const l3 = document.createElement("label");
                l3.className = "form-label";
                l3.textContent = "FS Label (optional)";
                const iLbl = document.createElement("input");
                iLbl.type = "text";
                iLbl.className = "form-control";
                iLbl.value = rowData.label || "";
                iLbl.addEventListener("input", () => {
                    rowData.label = iLbl.value;
                });
                fLbl.append(l3, iLbl);

                const rmBtn = document.createElement("button");
                rmBtn.type = "button";
                rmBtn.className = "btn btn-sm btn-danger";
                rmBtn.textContent = "Remove";
                rmBtn.disabled = state.partPlanRows.length <= 1;
                rmBtn.addEventListener("click", () => {
                    state.partPlanRows.splice(idx, 1);
                    renderStoragePartPlanRows();
                    syncStoragePartPlanState();
                });

                row.append(fRole, fSize, fLbl, rmBtn);
                return row;
            })
        );
    }

    function syncStoragePartPlanState() {
        const inv = state.storageData || {};
        const dev = dom["storage-pp-device"].value || "";
        const disk = (inv.disks || []).find((d) => d.name === dev);
        const totalBytes = disk ? Number(disk.size_bytes || 0) : 0;
        const preview = H.computeDiskPartitionPreview(totalBytes, state.partPlanRows);
        renderVisualBarInto(dom["storage-pp-bar"], dom["storage-pp-legend"], preview.segments);
        dom["storage-pp-summary"].textContent = preview.valid
            ? `Disk size: ${H.formatStorageSize(totalBytes)} · Planned partitions: ${state.partPlanRows.length} · Unallocated: ${H.formatStorageSize(preview.remainingBytes)}`
            : preview.error;
        dom["storage-pp-expected"].textContent = dev || "-";
        const typed = String(dom["storage-pp-confirm"].value || "").trim();
        dom["btn-storage-pp-ok"].disabled = !dev || !preview.valid || typed !== dev || state.busyAction;
    }

    async function runStoragePartPlan(dryRun) {
        const dev = dom["storage-pp-device"].value || "";
        const table = dom["storage-pp-table"].value || "gpt";
        if (!dev) {
            return;
        }
        const args = [
            "storage-disk-plan",
            "--device",
            dev,
            "--table-type",
            table,
            "--plan-json",
            JSON.stringify(state.partPlanRows),
        ];
        if (dryRun) {
            args.push("--dry-run");
        }
        state.busyAction = true;
        syncStoragePartPlanState();
        try {
            const res = await runApi(args, { requireAdmin: !dryRun });
            if (dryRun) {
                dom["storage-pp-preview"].textContent = (res.commands || []).join("\n");
                dom["storage-pp-preview"].hidden = false;
                setValidationMessage(dom["storage-pp-msg"], "Dry-run preview ready.", "ok");
            } else {
                closeStoragePartPlanModal();
                showToast(res.detail || `Applied partition plan on ${dev}.`, "ok");
                await loadStorageStatus({ quiet: true });
                await refreshStatus({ quiet: true });
            }
        } catch (err) {
            setValidationMessage(dom["storage-pp-msg"], H.formatCockpitError(err), "error");
        } finally {
            clearStorageBusy();
            syncStoragePartPlanState();
        }
    }

    // --- Add Partition in Free Space Modal ---

    function openStoragePartAddModal(preselectDev) {
        const inv = state.storageData;
        if (!inv) {
            loadStorageStatus({ quiet: false });
            return;
        }
        const candidates = (inv.disks || []).filter((d) => d.can_add_partition);
        if (!candidates.length) {
            showToast("No disks with usable unallocated free space (>= 16 MiB) found.", "warn");
            return;
        }
        dom["storage-pa-device"].replaceChildren(
            ...candidates.map((d) => {
                const o = document.createElement("option");
                o.value = d.name;
                o.textContent = `${d.name} — ${H.formatStorageSize(d.largest_free_bytes)} largest free gap${d.protected ? " (OS disk — safe append)" : ""}`;
                return o;
            })
        );
        if (preselectDev && candidates.some((d) => d.name === preselectDev)) {
            dom["storage-pa-device"].value = preselectDev;
        }
        dom["storage-pa-role"].value = "lvm";
        dom["storage-pa-size"].value = "";
        dom["storage-pa-label"].value = "";
        dom["storage-pa-preview"].hidden = true;
        dom["storage-pa-preview"].textContent = "";
        setValidationMessage(dom["storage-pa-msg"], "");
        syncStoragePartAddSummary();
        dom["storage-part-add-modal"].hidden = false;
    }

    function closeStoragePartAddModal() {
        dom["storage-part-add-modal"].hidden = true;
    }

    function syncStoragePartAddSummary() {
        const inv = state.storageData || {};
        const dev = dom["storage-pa-device"].value || "";
        const disk = (inv.disks || []).find((d) => d.name === dev);
        dom["storage-pa-summary"].textContent = disk
            ? `Unallocated space on ${disk.name}: ${H.formatStorageSize(disk.unallocated_bytes)} total (${H.formatStorageSize(disk.largest_free_bytes)} largest contiguous gap). Existing partitions remain untouched.`
            : "";
    }

    async function runStoragePartAdd(dryRun) {
        if (state.busyAction) {
            return;
        }
        const dev = dom["storage-pa-device"].value || "";
        const role = dom["storage-pa-role"].value || "lvm";
        const size = String(dom["storage-pa-size"].value || "").trim();
        const label = String(dom["storage-pa-label"].value || "").trim();
        if (!dev) {
            return;
        }
        const args = ["storage-part-add", "--device", dev, "--role", role];
        if (size) {
            args.push("--size", size);
        }
        if (label) {
            args.push("--fs-label", label);
        }
        if (dryRun) {
            args.push("--dry-run");
        }
        state.busyAction = true;
        try {
            const res = await runApi(args, { requireAdmin: !dryRun });
            if (dryRun) {
                dom["storage-pa-preview"].textContent = (res.commands || []).join("\n");
                dom["storage-pa-preview"].hidden = false;
                setValidationMessage(dom["storage-pa-msg"], "Dry-run preview ready.", "ok");
            } else {
                closeStoragePartAddModal();
                showToast(res.detail || `Created partition ${res.partition || ""} on ${dev}.`, "ok");
                await loadStorageStatus({ quiet: true });
                await refreshStatus({ quiet: true });
            }
        } catch (err) {
            setValidationMessage(dom["storage-pa-msg"], H.formatCockpitError(err), "error");
        } finally {
            clearStorageBusy();
        }
    }

    // --- Setup ext4 Steam Staging Modal ---

    function renderStorageStagingPvCheckboxes() {
        const inv = state.storageData || {};
        const selVg = dom["storage-stg-vg"].value;
        const vgPvs = (inv.pvs || []).filter((pv) => pv.vg_name === selVg);
        dom["storage-stg-pvs-list"].replaceChildren(
            ...vgPvs.map((pv) => {
                const lbl = document.createElement("label");
                lbl.className = "check-label";
                const cb = document.createElement("input");
                cb.type = "checkbox";
                cb.value = pv.pv_name;
                cb.checked = Boolean(pv.is_fast);
                const sp = document.createElement("span");
                sp.textContent = `${pv.pv_name} (${String(pv.media || "disk").toUpperCase()}, ${H.formatStorageSize(pv.pv_free_bytes)} free)`;
                lbl.append(cb, sp);
                return lbl;
            })
        );
    }

    function openStorageStagingModal(opts) {
        const inv = state.storageData;
        if (!inv) {
            loadStorageStatus({ quiet: false });
            return;
        }
        const cfg = opts || {};
        const vgs = Array.isArray(inv.vgs) ? inv.vgs : [];
        const cfgPaths = inv.paths || {};
        dom["storage-stg-vg"].replaceChildren(
            ...(vgs.length ? vgs : [{ vg_name: cfgPaths.vg || "vg_games", vg_free_bytes: 0 }]).map((v) => {
                const o = document.createElement("option");
                o.value = v.vg_name;
                o.textContent = `${v.vg_name} (${H.formatStorageSize(v.vg_free_bytes)} free)`;
                return o;
            })
        );
        if (cfgPaths.vg && vgs.some((v) => v.vg_name === cfgPaths.vg)) {
            dom["storage-stg-vg"].value = cfgPaths.vg;
        }
        renderStorageStagingPvCheckboxes();

        const partOptions = [];
        for (const d of inv.disks || []) {
            const isFast = d.media === "nvme" || d.media === "ssd";
            if (d.can_partition) {
                partOptions.push({
                    value: d.name,
                    fast: isFast,
                    label: `${d.name} — Whole ${String(d.media || "disk").toUpperCase()} ${H.formatStorageSize(d.size_bytes)}`,
                });
            }
            for (const p of d.partitions || []) {
                if ((p.can_format || p.fstype === "ext4") && !p.protected && !p.is_pv && (!p.mounts || !p.mounts.length)) {
                    partOptions.push({
                        value: p.name,
                        fast: isFast,
                        label: `${p.name} — Partition ${H.formatStorageSize(p.size_bytes)}${p.fstype ? ` (${p.fstype})` : ""}${p.on_os_disk ? " (on OS disk)" : ""}`,
                    });
                }
            }
        }
        partOptions.sort((a, b) => Number(b.fast) - Number(a.fast));
        dom["storage-stg-device"].replaceChildren(
            ...(partOptions.length ? partOptions : [{ value: "", label: "(no unused partition/disk available)" }]).map((o) => {
                const el = document.createElement("option");
                el.value = o.value;
                el.textContent = o.label;
                return el;
            })
        );

        const zfsPools = Array.isArray(inv.zfs && inv.zfs.pools) ? inv.zfs.pools : [];
        if (dom["storage-stg-zfs-pool"]) {
            dom["storage-stg-zfs-pool"].replaceChildren(
                ...(zfsPools.length ? zfsPools : [{ name: cfgPaths.zfs_pool || "", free_bytes: 0 }]).map((zp) => {
                    const o = document.createElement("option");
                    o.value = zp.name;
                    o.textContent = zp.name ? `${zp.name} (${H.formatStorageSize(zp.free_bytes)} free)` : "(no ZFS pools)";
                    return o;
                })
            );
            if (cfgPaths.zfs_pool && zfsPools.some((zp) => zp.name === cfgPaths.zfs_pool)) {
                dom["storage-stg-zfs-pool"].value = cfgPaths.zfs_pool;
            }
        }
        const activeBackend = H.normalizeStorageBackend(cfgPaths.storage_backend);
        for (const opt of Array.from(dom["storage-stg-source"].options || [])) {
            if (opt.value === "zfs_dataset") {
                opt.hidden = !H.isStorageElementVisibleForBackend("zfs", activeBackend, state.storageShowHidden);
            } else if (opt.value === "vg_lv") {
                opt.hidden = !H.isStorageElementVisibleForBackend("lvm", activeBackend, state.storageShowHidden);
            }
        }
        const sourceKind =
            cfg.sourceKind ||
            (activeBackend === "zfs" && zfsPools.length > 0
                ? "zfs_dataset"
                : activeBackend === "lvm" && vgs.length > 0
                  ? "vg_lv"
                  : partOptions.length > 0
                    ? "partition"
                    : "existing_mount");
        dom["storage-stg-source"].value = sourceKind;
        if (cfg.device && partOptions.some((o) => o.value === cfg.device)) {
            dom["storage-stg-device"].value = cfg.device;
        }
        dom["storage-stg-format"].checked = cfg.formatExt4 !== undefined ? Boolean(cfg.formatExt4) : true;
        dom["storage-stg-lv"].value = "lv_steam_staging";
        dom["storage-stg-size"].value = "120G";
        dom["storage-stg-raid-type"].value = "linear";
        dom["storage-stg-mp"].value = cfgPaths.steam_download_staging || "/mnt/steam-staging";
        dom["storage-stg-existing-path"].value = cfg.existingPath || cfgPaths.steam_download_staging || "/mnt/steam-staging";
        dom["storage-stg-fstab"].checked = true;
        dom["storage-stg-preview"].hidden = true;
        dom["storage-stg-preview"].textContent = "";
        setValidationMessage(dom["storage-stg-msg"], "");
        syncStorageStagingState();
        dom["storage-staging-modal"].hidden = false;
    }

    function closeStorageStagingModal() {
        dom["storage-staging-modal"].hidden = true;
    }

    function syncStorageStagingState() {
        const src = dom["storage-stg-source"].value || "vg_lv";
        dom["storage-stg-vg-row"].hidden = src !== "vg_lv";
        if (dom["storage-stg-zfs-row"]) {
            dom["storage-stg-zfs-row"].hidden = src !== "zfs_dataset";
        }
        dom["storage-stg-part-row"].hidden = src !== "partition";
        dom["storage-stg-existing-row"].hidden = src !== "existing_mount";
        dom["storage-stg-mp-row"].hidden = src === "existing_mount";
        dom["storage-stg-fstab-row"].hidden = src === "existing_mount" || src === "zfs_dataset";
    }

    async function runStorageStagingSetup(dryRun) {
        if (state.busyAction) {
            return;
        }
        const src = dom["storage-stg-source"].value || "vg_lv";
        const args = ["storage-setup-staging", "--source-kind", src];
        if (src === "vg_lv") {
            const vg = dom["storage-stg-vg"].value;
            const lv = String(dom["storage-stg-lv"].value || "lv_steam_staging").trim();
            const sz = String(dom["storage-stg-size"].value || "120G").trim();
            const mp = String(dom["storage-stg-mp"].value || "/mnt/steam-staging").trim();
            args.push("--vg", vg, "--lv", lv, "--size", sz, "--raid-type", dom["storage-stg-raid-type"].value || "linear", "--mount-point", mp);
            const pvs = Array.from(dom["storage-stg-pvs-list"].querySelectorAll("input[type='checkbox']:checked")).map((el) => el.value);
            if (pvs.length) {
                args.push("--pvs", pvs.join(","));
            }
        } else if (src === "zfs_dataset") {
            const zp = String((dom["storage-stg-zfs-pool"] && dom["storage-stg-zfs-pool"].value) || "").trim();
            const dsLeaf = String((dom["storage-stg-zfs-dataset"] && dom["storage-stg-zfs-dataset"].value) || "steam_staging").trim();
            const quota = String((dom["storage-stg-zfs-quota"] && dom["storage-stg-zfs-quota"].value) || "").trim();
            const mp = String(dom["storage-stg-mp"].value || "/mnt/steam-staging").trim();
            if (!zp || !dsLeaf || !mp) {
                setValidationMessage(dom["storage-stg-msg"], "Select a ZFS pool and enter dataset name + mount point.", "error");
                return;
            }
            args.push("--zfs-dataset", `${zp}/${dsLeaf}`, "--mount-point", mp);
            if (quota) {
                args.push("--zfs-quota", quota);
            }
        } else if (src === "partition") {
            const dev = dom["storage-stg-device"].value;
            const mp = String(dom["storage-stg-mp"].value || "/mnt/steam-staging").trim();
            if (!dev || !mp) {
                setValidationMessage(dom["storage-stg-msg"], "Select a partition/disk and enter a mount point.", "error");
                return;
            }
            args.push("--device", dev, "--mount-point", mp);
            if (!dom["storage-stg-format"].checked) {
                args.push("--no-format");
            }
        } else {
            const ep = String(dom["storage-stg-existing-path"].value || "").trim();
            if (!ep) {
                setValidationMessage(dom["storage-stg-msg"], "Enter the existing ext4/xfs directory path.", "error");
                return;
            }
            args.push("--existing-path", ep);
        }
        if (src !== "existing_mount" && dom["storage-stg-fstab"].checked) {
            args.push("--persist-fstab");
        }
        if (dryRun) {
            args.push("--dry-run");
        }
        state.busyAction = true;
        try {
            const res = await runApi(args, { requireAdmin: !dryRun });
            if (dryRun) {
                dom["storage-stg-preview"].textContent = (res.commands || []).join("\n");
                dom["storage-stg-preview"].hidden = false;
                setValidationMessage(dom["storage-stg-msg"], "Dry-run preview ready.", "ok");
            } else {
                closeStorageStagingModal();
                showToast(res.detail || "Configured ext4 Steam download staging.", "ok");
                state.storagePathsDirty = false;
                await loadStorageStatus({ quiet: true });
                await refreshStatus({ quiet: true });
            }
        } catch (err) {
            setValidationMessage(dom["storage-stg-msg"], H.formatCockpitError(err), "error");
        } finally {
            clearStorageBusy();
        }
    }

    // -----------------------------------------------------------------------
    // Create RAID Array Modal (mdraid vs LVM RAID + Nested RAID), Manage/Delete MD, Delete PTable, Setup Mode
    // -----------------------------------------------------------------------

    function openStorageCreateRaidModal(preselectBackend, preselectDevices) {
        const inv = state.storageData;
        if (!inv) {
            loadStorageStatus({ quiet: false }).then(() => {
                if (state.storageData) {
                    openStorageCreateRaidModal(preselectBackend, preselectDevices);
                }
            });
            return;
        }
        dom["storage-cr-backend"].value = preselectBackend || ((inv.tools && inv.tools.mdadm === false) ? "lvm" : "mdraid");
        dom["storage-cr-level"].value = "raid5";
        dom["storage-cr-wipe"].checked = false;
        dom["storage-cr-chunk"].value = "";
        dom["storage-cr-mirrors"].value = "1";
        dom["storage-cr-md-name"].value = H.suggestNextMdName(inv.md_arrays || []);
        dom["storage-cr-md-meta"].value = "1.2";
        dom["storage-cr-md-upper"].value = "none";
        dom["storage-cr-md-persist"].checked = true;
        dom["storage-cr-vg"].value = (inv.paths && inv.paths.vg) ? `${inv.paths.vg}_new` : "vg_games";
        dom["storage-cr-lvm-layout"].value = "thinpool_master";
        dom["storage-cr-pool-name"].value = (inv.paths && inv.paths.thinpool_lv) || "thinpool_game";
        dom["storage-cr-pool-size"].value = "90%FREE";
        dom["storage-cr-meta-size"].value = "1G";
        dom["storage-cr-lv-name"].value = (inv.paths && inv.paths.master_lv) || "lv_game_master";
        dom["storage-cr-lv-size"].value = "2T";
        dom["storage-cr-fs"].value = "gpt-ntfs";
        dom["storage-cr-fs-label"].value = "Games";
        const jobRunning = isJobRunning();
        dom["storage-cr-init-dirs"].checked = true;
        dom["storage-cr-update-env"].checked = !jobRunning;
        dom["storage-cr-update-env"].disabled = jobRunning;
        dom["storage-cr-preview"].hidden = true;
        setValidationMessage(dom["storage-cr-msg"], "");

        populateStorageCreateRaidDevices(Array.isArray(preselectDevices) ? preselectDevices : []);
        syncStorageCreateRaidState();
        dom["storage-create-raid-modal"].hidden = false;
    }

    function closeStorageCreateRaidModal() {
        dom["storage-create-raid-modal"].hidden = true;
    }

    function _renderGroupedChecklist(listEl, groups, preselectSet, onChangeCb, emptyMsg) {
        const nodes = [];
        for (const [heading, items] of groups) {
            if (!items || !items.length) {
                continue;
            }
            const hd = document.createElement("div");
            hd.className = "checklist-group-heading";
            hd.textContent = heading;
            nodes.push(hd);
            for (const item of items) {
                const lbl = document.createElement("label");
                lbl.className = "check-label";
                const cb = document.createElement("input");
                cb.type = "checkbox";
                cb.value = item.dev;
                cb.checked = Boolean(preselectSet && preselectSet.has(item.dev));
                cb.dataset.sizeBytes = String(item.sizeBytes || 0);
                cb.dataset.hasPartitions = item.hasPartitions ? "1" : "0";
                cb.addEventListener("change", () => onChangeCb(cb));
                const sp = document.createElement("span");
                sp.textContent = item.text;
                lbl.append(cb, sp);
                nodes.push(lbl);
            }
        }
        if (!nodes.length) {
            const p = document.createElement("p");
            p.className = "muted";
            p.textContent = emptyMsg;
            listEl.replaceChildren(p);
            return;
        }
        listEl.replaceChildren(...nodes);
    }

    function populateStorageCreateRaidDevices(preselectDevices) {
        const inv = state.storageData || {};
        const backend = dom["storage-cr-backend"].value || "mdraid";
        const prevSelected = new Set(
            Array.isArray(preselectDevices) && preselectDevices.length
                ? preselectDevices
                : Array.from(dom["storage-cr-devices-list"].querySelectorAll("input[type='checkbox']:checked")).map((el) => el.value)
        );
        const prevSpares = new Set(
            Array.from(dom["storage-cr-spares-list"].querySelectorAll("input[type='checkbox']:checked")).map((el) => el.value)
        );

        const groups = collectEligibleRaidDevices(inv, { includePvs: backend === "lvm" });
        const orderedGroups = [
            ["Existing Idle Software RAID Arrays (Nested RAID)", groups.md],
            ["Available Whole Physical Disks", groups.disks],
            ["Unused Partitions", groups.parts],
        ];
        if (backend === "lvm") {
            orderedGroups.push(["Unassigned LVM Physical Volumes", groups.pvs]);
        }

        _renderGroupedChecklist(
            dom["storage-cr-devices-list"],
            orderedGroups,
            prevSelected,
            (cb) => {
                if (cb.checked && cb.dataset.hasPartitions === "1") {
                    dom["storage-cr-wipe"].checked = true;
                }
                if (cb.checked) {
                    const matchSpare = Array.from(
                        dom["storage-cr-spares-list"].querySelectorAll("input[type='checkbox']")
                    ).find((s) => s.value === cb.value);
                    if (matchSpare) {
                        matchSpare.checked = false;
                    }
                }
                syncStorageCreateRaidState();
            },
            "No eligible free disks, unused partitions, or idle MD arrays found (enter Setup Mode or delete old arrays/VGs to free disks)."
        );

        const spareGroups = [
            ["Idle MD Arrays (Nested Spare)", groups.md],
            ["Whole Physical Disks", groups.disks],
            ["Unused Partitions", groups.parts],
        ];
        _renderGroupedChecklist(
            dom["storage-cr-spares-list"],
            spareGroups,
            prevSpares,
            (cb) => {
                if (cb.checked) {
                    const matchMain = Array.from(
                        dom["storage-cr-devices-list"].querySelectorAll("input[type='checkbox']")
                    ).find((m) => m.value === cb.value);
                    if (matchMain) {
                        matchMain.checked = false;
                    }
                    if (cb.dataset.hasPartitions === "1") {
                        dom["storage-cr-wipe"].checked = true;
                    }
                }
                syncStorageCreateRaidState();
            },
            "No additional devices available for hot spares."
        );
    }

    function syncStorageCreateRaidState() {
        const backend = dom["storage-cr-backend"].value || "mdraid";
        const isMd = backend === "mdraid";
        const levelSel = dom["storage-cr-level"];
        const lvmOnlyLevels = new Set(["raid0_meta", "striped", "linear"]);
        for (const opt of Array.from(levelSel.options)) {
            const dis = isMd && lvmOnlyLevels.has(opt.value);
            opt.disabled = dis;
            opt.hidden = dis;
        }
        if (isMd && lvmOnlyLevels.has(levelSel.value)) {
            levelSel.value = "raid5";
        }
        const level = levelSel.value;

        dom["storage-cr-mirrors-row"].hidden = isMd || level !== "raid1";
        dom["storage-cr-md-section"].hidden = !isMd;
        dom["storage-cr-spares-row"].hidden = !isMd || level === "raid0";

        const mdUpper = dom["storage-cr-md-upper"].value || "none";
        const showLvm = !isMd || mdUpper === "vg_only" || mdUpper === "thinpool_master" || mdUpper === "direct_lv";
        dom["storage-cr-lvm-section"].hidden = !showLvm;
        dom["storage-cr-lvm-layout-row"].hidden = isMd;

        const effLayout = isMd ? mdUpper : (dom["storage-cr-lvm-layout"].value || "thinpool_master");
        const isVgOnly = effLayout === "vg_only";
        const isThinpool = effLayout === "thinpool_master";
        dom["storage-cr-pool-row"].hidden = !isThinpool;
        dom["storage-cr-lv-row"].hidden = isVgOnly || !showLvm;
        dom["storage-cr-fs-row"].hidden = isVgOnly || !showLvm;
        const fs = dom["storage-cr-fs"].value || "gpt-ntfs";
        dom["storage-cr-fs-label-row"].hidden = isVgOnly || !showLvm || fs === "none";
        dom["storage-cr-init-dirs-row"].hidden =
            isVgOnly || !showLvm || !(fs === "gpt-ntfs" || fs === "mbr-ntfs" || fs === "raw-ntfs");
        dom["storage-cr-update-env-row"].hidden = isVgOnly || !showLvm;

        const checked = Array.from(
            dom["storage-cr-devices-list"].querySelectorAll("input[type='checkbox']:checked")
        );
        const sizes = checked.map((el) => Number(el.dataset.sizeBytes || 0)).filter((n) => n > 0);
        const capEl = dom["storage-cr-capacity"];
        if (!sizes.length) {
            capEl.className = "alert alert-info storage-wizard-banner";
            capEl.textContent = "Check member disks, partitions, or idle MD arrays above to estimate usable RAID capacity.";
        } else {
            const est = H.estimateRaidUsableBytes(level, sizes, { backend });
            if (!est.valid) {
                capEl.className = "alert alert-warning storage-wizard-banner";
                capEl.textContent = est.note;
            } else {
                capEl.className = "alert alert-info storage-wizard-banner";
                capEl.textContent = `Usable capacity (${backend === "mdraid" ? "mdadm" : "LVM RAID"} ${level.toUpperCase()}): ~${H.formatStorageSize(est.usableBytes)} from ${est.pvCount} member(s) (${H.formatStorageSize(est.rawBytes)} raw). ${est.note}`;
            }
        }
    }

    async function runStorageCreateRaid(dryRun) {
        if (state.busyAction) {
            return;
        }
        const backend = dom["storage-cr-backend"].value || "mdraid";
        const level = dom["storage-cr-level"].value;
        const selectedDevs = Array.from(
            dom["storage-cr-devices-list"].querySelectorAll("input[type='checkbox']:checked")
        ).map((el) => el.value);
        if (!selectedDevs.length) {
            setValidationMessage(dom["storage-cr-msg"], "Select at least one member device.", "error");
            return;
        }
        const est = H.estimateRaidUsableBytes(
            level,
            selectedDevs.map((_, idx) => Number((dom["storage-cr-devices-list"].querySelectorAll("input[type='checkbox']:checked")[idx] || {}).dataset.sizeBytes || 1)),
            { backend }
        );
        if (!est.valid) {
            setValidationMessage(dom["storage-cr-msg"], est.note, "error");
            return;
        }

        const chunkVal = String(dom["storage-cr-chunk"].value || "").trim();
        let args;
        if (backend === "mdraid") {
            const mdName = String(dom["storage-cr-md-name"].value || "").trim();
            if (!mdName) {
                setValidationMessage(dom["storage-cr-msg"], "Enter an MD RAID array name (e.g. md0).", "error");
                return;
            }
            const spares = Array.from(
                dom["storage-cr-spares-list"].querySelectorAll("input[type='checkbox']:checked")
            ).map((el) => el.value);
            const upper = dom["storage-cr-md-upper"].value || "none";
            args = [
                "storage-md-create",
                "--name", mdName,
                "--devices", selectedDevs.join(","),
                "--raid-level", level,
                "--metadata", dom["storage-cr-md-meta"].value || "1.2",
                "--lvm-layout", upper,
            ];
            if (spares.length) {
                args.push("--spares", spares.join(","));
            }
            if (chunkVal) {
                args.push("--chunk-kb", chunkVal);
            }
            if (dom["storage-cr-wipe"].checked) {
                args.push("--wipe-signatures");
            }
            if (!dom["storage-cr-md-persist"].checked) {
                args.push("--no-persist-conf");
            }
            if (upper === "vg_only" || upper === "thinpool_master" || upper === "direct_lv") {
                const vgName = String(dom["storage-cr-vg"].value || "").trim();
                if (!vgName) {
                    setValidationMessage(dom["storage-cr-msg"], "Enter a Volume Group name for the upper LVM layer.", "error");
                    return;
                }
                args.push("--vg", vgName);
            }
            if (upper === "thinpool_master" || upper === "direct_lv") {
                args.push(
                    "--pool-name", String(dom["storage-cr-pool-name"].value || "thinpool_game").trim(),
                    "--pool-size", String(dom["storage-cr-pool-size"].value || "90%FREE").trim(),
                    "--meta-size", String(dom["storage-cr-meta-size"].value || "1G").trim(),
                    "--lv-name", String(dom["storage-cr-lv-name"].value || "lv_game_master").trim(),
                    "--lv-size", String(dom["storage-cr-lv-size"].value || "2T").trim(),
                    "--filesystem", dom["storage-cr-fs"].value || "gpt-ntfs",
                    "--fs-label", String(dom["storage-cr-fs-label"].value || "").trim()
                );
                if (dom["storage-cr-init-dirs"].checked) {
                    args.push("--init-game-dirs");
                }
                if (dom["storage-cr-update-env"].checked) {
                    args.push("--update-env-paths");
                }
            }
        } else {
            const vgName = String(dom["storage-cr-vg"].value || "").trim();
            if (!vgName) {
                setValidationMessage(dom["storage-cr-msg"], "Enter a Volume Group name.", "error");
                return;
            }
            const layout = dom["storage-cr-lvm-layout"].value || "thinpool_master";
            args = [
                "storage-raid-setup",
                "--vg", vgName,
                "--devices", selectedDevs.join(","),
                "--raid-type", level,
                "--layout", layout,
                "--pool-name", String(dom["storage-cr-pool-name"].value || "thinpool_game").trim(),
                "--pool-size", String(dom["storage-cr-pool-size"].value || "90%FREE").trim(),
                "--meta-size", String(dom["storage-cr-meta-size"].value || "1G").trim(),
                "--lv-name", String(dom["storage-cr-lv-name"].value || "lv_game_master").trim(),
                "--lv-size", String(dom["storage-cr-lv-size"].value || "2T").trim(),
                "--filesystem", dom["storage-cr-fs"].value || "gpt-ntfs",
                "--fs-label", String(dom["storage-cr-fs-label"].value || "").trim(),
            ];
            if (dom["storage-cr-wipe"].checked) {
                args.push("--wipe-signatures");
            }
            if (chunkVal) {
                args.push("--stripe-size-kb", chunkVal);
            }
            if (level === "raid1") {
                args.push("--mirrors", String(Math.max(1, Number(dom["storage-cr-mirrors"].value || 1))));
            }
            if (dom["storage-cr-init-dirs"].checked) {
                args.push("--init-game-dirs");
            }
            if (dom["storage-cr-update-env"].checked) {
                args.push("--update-env-paths");
            }
        }
        if (dryRun) {
            args.push("--dry-run");
        }
        state.busyAction = true;
        try {
            const res = await runApi(args, { requireAdmin: !dryRun });
            if (dryRun) {
                dom["storage-cr-preview"].textContent = (res.commands || []).join("\n");
                dom["storage-cr-preview"].hidden = false;
                setValidationMessage(dom["storage-cr-msg"], "Dry-run preview ready.", "ok");
            } else {
                closeStorageCreateRaidModal();
                showToast(res.detail || "Created RAID array.", "ok");
                await loadStorageStatus({ quiet: true });
                await refreshStatus({ quiet: true });
            }
        } catch (err) {
            setValidationMessage(dom["storage-cr-msg"], H.formatCockpitError(err), "error");
        } finally {
            clearStorageBusy();
        }
    }

    function openStorageMdManageModal(md) {
        state.mdManageTarget = md;
        dom["storage-mdm-target"].textContent = `${md.name} (${String(md.raid_level || "md").toUpperCase()}, ${md.state || "active"})`;
        dom["storage-mdm-action"].value = md.raid_level === "raid0" ? "add_device" : "scrub";
        dom["storage-mdm-wipe"].checked = false;
        dom["storage-mdm-raid-devices"].value = String(Math.max(2, Number(md.total_devices || (md.members || []).length || 2)));
        dom["storage-mdm-preview"].hidden = true;
        setValidationMessage(dom["storage-mdm-msg"], "");
        syncStorageMdManageState();
        dom["storage-md-manage-modal"].hidden = false;
    }

    function closeStorageMdManageModal() {
        dom["storage-md-manage-modal"].hidden = true;
        state.mdManageTarget = null;
    }

    function syncStorageMdManageState() {
        const md = state.mdManageTarget;
        if (!md) {
            return;
        }
        const action = dom["storage-mdm-action"].value;
        const needsMember = action === "add_device" || action === "fail_member" || action === "remove_member";
        dom["storage-mdm-member-row"].hidden = !needsMember;
        dom["storage-mdm-wipe-row"].hidden = action !== "add_device";
        dom["storage-mdm-grow-row"].hidden = action !== "grow";

        if (needsMember) {
            const opts = [];
            if (action === "add_device") {
                const inv = state.storageData || {};
                const groups = collectEligibleRaidDevices(inv, { includePvs: false });
                const memberDevs = new Set((md.members || []).map((m) => m.device));
                for (const item of [...groups.md, ...groups.disks, ...groups.parts]) {
                    if (item.dev !== md.name && !memberDevs.has(item.dev)) {
                        opts.push({ value: item.dev, label: item.text, hasParts: item.hasPartitions });
                    }
                }
            } else {
                const members = Array.isArray(md.members) ? md.members : [];
                const filtered = action === "remove_member"
                    ? members.filter((m) => m.is_spare || m.is_faulty)
                    : members.filter((m) => !m.is_faulty);
                for (const m of filtered) {
                    opts.push({ value: m.device, label: `${m.device} (${m.state || "active"})`, hasParts: false });
                }
            }
            if (!opts.length) {
                const o = document.createElement("option");
                o.value = "";
                o.textContent = action === "add_device" ? "(no free device available)" : "(no matching member)";
                dom["storage-mdm-member"].replaceChildren(o);
            } else {
                dom["storage-mdm-member"].replaceChildren(
                    ...opts.map((item) => {
                        const o = document.createElement("option");
                        o.value = item.value;
                        o.textContent = item.label;
                        o.dataset.hasParts = item.hasParts ? "1" : "0";
                        return o;
                    })
                );
            }
        }
    }

    async function runStorageMdManage(dryRun) {
        if (state.busyAction) {
            return;
        }
        const md = state.mdManageTarget;
        if (!md) {
            return;
        }
        const action = dom["storage-mdm-action"].value;
        const args = ["storage-md-manage", "--device", md.name, "--action", action];
        if (action === "add_device" || action === "fail_member" || action === "remove_member") {
            const member = dom["storage-mdm-member"].value;
            if (!member) {
                setValidationMessage(dom["storage-mdm-msg"], "Select a target device/member.", "error");
                return;
            }
            args.push("--member", member);
            if (action === "add_device" && dom["storage-mdm-wipe"].checked) {
                args.push("--wipe-signatures");
            }
        } else if (action === "grow") {
            const cnt = Number(dom["storage-mdm-raid-devices"].value || 0);
            if (!Number.isInteger(cnt) || cnt < 2) {
                setValidationMessage(dom["storage-mdm-msg"], "Enter a valid active RAID device count (>= 2).", "error");
                return;
            }
            args.push("--raid-devices", String(cnt));
        }
        if (dryRun) {
            args.push("--dry-run");
        }
        state.busyAction = true;
        try {
            const res = await runApi(args, { requireAdmin: !dryRun });
            if (dryRun) {
                dom["storage-mdm-preview"].textContent = (res.commands || []).join("\n");
                dom["storage-mdm-preview"].hidden = false;
                setValidationMessage(dom["storage-mdm-msg"], "Dry-run preview ready.", "ok");
            } else {
                closeStorageMdManageModal();
                showToast(res.detail || `Updated ${md.name}.`, "ok");
                await loadStorageStatus({ quiet: true });
                await refreshStatus({ quiet: true });
            }
        } catch (err) {
            setValidationMessage(dom["storage-mdm-msg"], H.formatCockpitError(err), "error");
        } finally {
            clearStorageBusy();
        }
    }

    function openStorageMdDeleteModal(md) {
        state.mdDeleteTarget = md;
        const hasVg = Boolean(md.vg_name);
        dom["storage-mdd-summary"].textContent =
            `Array: ${md.name} (${String(md.raid_level || "md").toUpperCase()}, ${H.formatStorageSize(md.size_bytes)}, ${(md.members || []).length} members)` +
            (hasVg ? ` · Upper VG: ${md.vg_name}` : "");
        dom["storage-mdd-vg-row"].hidden = !hasVg;
        dom["storage-mdd-remove-vg"].checked = hasVg;
        dom["storage-mdd-force-lvs"].checked = hasVg;
        dom["storage-mdd-unmount"].checked = Array.isArray(md.mounts) && md.mounts.length > 0;
        dom["storage-mdd-unexport"].checked = hasVg;
        dom["storage-mdd-disconnect"].checked = false;
        dom["storage-mdd-zero-sb"].checked = true;
        dom["storage-mdd-update-conf"].checked = true;
        dom["storage-mdd-expected"].textContent = md.name;
        dom["storage-mdd-confirm"].value = "";
        dom["storage-mdd-preview"].hidden = true;
        setValidationMessage(dom["storage-mdd-msg"], "");
        syncStorageMdDeleteState();
        dom["storage-md-delete-modal"].hidden = false;
    }

    function closeStorageMdDeleteModal() {
        dom["storage-md-delete-modal"].hidden = true;
        state.mdDeleteTarget = null;
    }

    function syncStorageMdDeleteState() {
        const md = state.mdDeleteTarget;
        const typed = String(dom["storage-mdd-confirm"].value || "").trim();
        dom["btn-storage-mdd-ok"].disabled = !md || typed !== md.name || state.busyAction;
    }

    async function runStorageMdDelete(dryRun) {
        const md = state.mdDeleteTarget;
        if (!md) {
            return;
        }
        const args = ["storage-md-delete", "--device", md.name];
        if (dom["storage-mdd-remove-vg"].checked) {
            args.push("--remove-upper-vg");
        }
        if (dom["storage-mdd-force-lvs"].checked) {
            args.push("--force-remove-lvs");
        }
        if (dom["storage-mdd-unmount"].checked) {
            args.push("--unmount-non-system");
        }
        if (dom["storage-mdd-unexport"].checked) {
            args.push("--unexport-iscsi");
        }
        if (dom["storage-mdd-disconnect"].checked) {
            args.push("--disconnect-clients");
        }
        if (!dom["storage-mdd-zero-sb"].checked) {
            args.push("--keep-superblocks");
        }
        if (!dom["storage-mdd-update-conf"].checked) {
            args.push("--keep-mdadm-conf");
        }
        if (dryRun) {
            args.push("--dry-run");
        }
        state.busyAction = true;
        syncStorageMdDeleteState();
        try {
            const res = await runApi(args, { requireAdmin: !dryRun });
            if (dryRun) {
                dom["storage-mdd-preview"].textContent = (res.commands || []).join("\n");
                dom["storage-mdd-preview"].hidden = false;
                setValidationMessage(dom["storage-mdd-msg"], "Dry-run preview ready.", "ok");
            } else {
                closeStorageMdDeleteModal();
                showToast(res.detail || `Deleted MD RAID array ${md.name}.`, "ok");
                await loadStorageStatus({ quiet: true });
                await refreshStatus({ quiet: true });
            }
        } catch (err) {
            setValidationMessage(dom["storage-mdd-msg"], H.formatCockpitError(err), "error");
        } finally {
            clearStorageBusy();
            syncStorageMdDeleteState();
        }
    }

    function openStorageDelPtableModal(disk) {
        state.delPtableDisk = disk;
        const isRaid = Boolean(disk.is_raid_member || disk.md_array || (disk.vgs && disk.vgs.length));
        dom["storage-dpt-summary"].textContent =
            `Disk: ${disk.name} (${String(disk.media || "disk").toUpperCase()}, ${H.formatBytes(disk.size_bytes)}` +
            (disk.model ? `, ${disk.model}` : "") + ")";

        const warnEl = dom["storage-dpt-raid-warn"];
        const notes = [];
        if (disk.md_array) {
            notes.push(`Member of MD RAID array ${disk.md_array}`);
        }
        if (Array.isArray(disk.vgs) && disk.vgs.length) {
            notes.push(`Contains LVM VG(s): ${disk.vgs.join(", ")}`);
        }
        if (Array.isArray(disk.lvm_raid_lvs) && disk.lvm_raid_lvs.length) {
            notes.push(`LVM RAID volumes: ${disk.lvm_raid_lvs.join(", ")}`);
        }
        if (notes.length) {
            warnEl.hidden = false;
            warnEl.textContent = `${notes.join(" · ")}. Enable "Detach disk" (and "Stop & delete parent array/VG" if non-redundant or allocated) to cleanly tear down membership before wiping.`;
        } else {
            warnEl.hidden = true;
            warnEl.textContent = "";
        }

        dom["storage-dpt-detach"].checked = isRaid;
        dom["storage-dpt-force-stop"].checked = false;
        dom["storage-dpt-unmount"].checked = Array.isArray(disk.mounts) && disk.mounts.length > 0;
        dom["storage-dpt-unexport"].checked = isRaid;
        dom["storage-dpt-disconnect"].checked = false;
        dom["storage-dpt-expected"].textContent = disk.name;
        dom["storage-dpt-confirm"].value = "";
        dom["storage-dpt-preview"].hidden = true;
        setValidationMessage(dom["storage-dpt-msg"], "");
        syncStorageDelPtableState();
        dom["storage-del-ptable-modal"].hidden = false;
    }

    function closeStorageDelPtableModal() {
        dom["storage-del-ptable-modal"].hidden = true;
        state.delPtableDisk = null;
    }

    function syncStorageDelPtableState() {
        const disk = state.delPtableDisk;
        const typed = String(dom["storage-dpt-confirm"].value || "").trim();
        dom["btn-storage-dpt-ok"].disabled = !disk || typed !== disk.name || state.busyAction;
    }

    async function runStorageDelPtable(dryRun) {
        const disk = state.delPtableDisk;
        if (!disk) {
            return;
        }
        const args = ["storage-delete-ptable", "--device", disk.name];
        if (dom["storage-dpt-detach"].checked) {
            args.push("--detach-raid-member");
        }
        if (dom["storage-dpt-force-stop"].checked) {
            args.push("--force-stop-array");
        }
        if (dom["storage-dpt-unmount"].checked) {
            args.push("--unmount-non-system");
        }
        if (dom["storage-dpt-unexport"].checked) {
            args.push("--unexport-iscsi");
        }
        if (dom["storage-dpt-disconnect"].checked) {
            args.push("--disconnect-clients");
        }
        if (dryRun) {
            args.push("--dry-run");
        }
        state.busyAction = true;
        syncStorageDelPtableState();
        try {
            const res = await runApi(args, { requireAdmin: !dryRun });
            if (dryRun) {
                dom["storage-dpt-preview"].textContent = (res.commands || []).join("\n");
                dom["storage-dpt-preview"].hidden = false;
                setValidationMessage(dom["storage-dpt-msg"], "Dry-run preview ready.", "ok");
            } else {
                closeStorageDelPtableModal();
                showToast(res.detail || `Deleted partition table on ${disk.name}.`, "ok");
                await loadStorageStatus({ quiet: true });
                await refreshStatus({ quiet: true });
            }
        } catch (err) {
            setValidationMessage(dom["storage-dpt-msg"], H.formatCockpitError(err), "error");
        } finally {
            clearStorageBusy();
            syncStorageDelPtableState();
        }
    }

    function openStorageSetupModeModal(action) {
        const normAction = action === "exit" ? "exit" : "enter";
        state.setupModeAction = normAction;
        const isExit = normAction === "exit";
        dom["storage-sm-title"].textContent = isExit
            ? "Exit NAS Setup Mode"
            : "Enter NAS Setup Mode";
        dom["storage-sm-summary"].textContent = isExit
            ? "Re-enable and start all update timers (VM, Steam, HoYo) and the clone watcher that were paused when entering Setup Mode."
            : "Stop all update schedules (VM, Steam, HoYo) and clone watcher, unexpose iSCSI game targets, and unmount all game/data disks (never touching OS mounts) so disks are free for RAID creation or deletion.";
        dom["storage-sm-enter-opts"].hidden = isExit;
        dom["storage-sm-exit-opts"].hidden = !isExit;
        dom["btn-storage-sm-ok"].textContent = isExit
            ? "Exit Setup Mode & Restore Schedules"
            : "Enter Setup Mode";
        dom["btn-storage-sm-ok"].className = isExit ? "btn btn-primary" : "btn btn-warning";
        dom["storage-sm-preview"].hidden = true;
        setValidationMessage(dom["storage-sm-msg"], "");
        dom["storage-setup-mode-modal"].hidden = false;
    }

    function closeStorageSetupModeModal() {
        dom["storage-setup-mode-modal"].hidden = true;
    }

    async function runStorageSetupMode(dryRun) {
        if (state.busyAction) {
            return;
        }
        const action = state.setupModeAction || "enter";
        const args = ["storage-setup-mode", "--action", action];
        if (action === "enter") {
            if (dom["storage-sm-stop-vm"].checked) {
                args.push("--stop-vm");
            }
            if (dom["storage-sm-disconnect"].checked) {
                args.push("--disconnect-clients");
            }
            if (dom["storage-sm-release-arrays"].checked) {
                args.push("--release-arrays");
            }
        } else if (dom["storage-sm-restore-arrays"].checked) {
            args.push("--restore-arrays");
        }
        if (dryRun) {
            args.push("--dry-run");
        }
        state.busyAction = true;
        try {
            const res = await runApi(args, { requireAdmin: !dryRun });
            if (dryRun) {
                const lines = (res.commands || []).slice();
                if (Array.isArray(res.warnings) && res.warnings.length) {
                    lines.push("", ...res.warnings.map((w) => `# Warning: ${w}`));
                }
                dom["storage-sm-preview"].textContent = lines.join("\n") || "(no active units/mounts to change)";
                dom["storage-sm-preview"].hidden = false;
                setValidationMessage(dom["storage-sm-msg"], res.detail || "Dry-run preview ready.", "ok");
            } else {
                closeStorageSetupModeModal();
                const hasWarns = Array.isArray(res.warnings) && res.warnings.length > 0;
                showToast(
                    res.message || (action === "enter" ? "Setup Mode entered." : "Setup Mode exited."),
                    hasWarns ? "warn" : "ok"
                );
                await loadStorageStatus({ quiet: true });
                await refreshStatus({ quiet: true });
            }
        } catch (err) {
            setValidationMessage(dom["storage-sm-msg"], H.formatCockpitError(err), "error");
        } finally {
            clearStorageBusy();
        }
    }

    // -----------------------------------------------------------------------
    // AI Decisions & Mode Tab
    // -----------------------------------------------------------------------

    function currentSavedAiMode() {
        const cfgMode = state.aiData && state.aiData.config && state.aiData.config.mode;
        if (cfgMode) {
            return H.normalizeAiMode(cfgMode);
        }
        const statusMode = state.status && state.status.ai && state.status.ai.mode;
        return H.normalizeAiMode(statusMode || "off");
    }

    function setAiSaving(saving) {
        state.aiSaving = Boolean(saving);
        for (const id of ["btn-ai-mode-off", "btn-ai-mode-advisory", "btn-ai-mode-on", "btn-ai-save-config"]) {
            if (dom[id]) {
                dom[id].disabled = Boolean(saving) || !hasAdminAccess();
            }
        }
    }

    function updateAiModeSwitchVisual(mode) {
        const norm = H.normalizeAiMode(mode);
        state.aiDraftMode = norm;
        const buttons = [
            ["off", dom["btn-ai-mode-off"], "is-off"],
            ["advisory", dom["btn-ai-mode-advisory"], "is-advisory"],
            ["on", dom["btn-ai-mode-on"], "is-on"],
        ];
        for (const [m, btn, cls] of buttons) {
            if (!btn) {
                continue;
            }
            const selected = m === norm;
            btn.classList.toggle("is-selected", selected);
            btn.classList.toggle(cls, selected);
            btn.setAttribute("aria-checked", selected ? "true" : "false");
        }
        if (dom["ai-current-mode-pill"]) {
            const pill = H.classifyAiModePill(norm);
            setPill(dom["ai-current-mode-pill"], pill.text, pill.variant);
        }
        if (dom["ai-mode-desc"]) {
            if (norm === "off") {
                dom["ai-mode-desc"].textContent = "OFF: disabled.";
            } else if (norm === "advisory") {
                dom["ai-mode-desc"].textContent = "ADVISORY: logs suggestions only (no disk changes).";
            } else {
                dom["ai-mode-desc"].textContent = "ON: auto-applies high-confidence safe decisions.";
            }
        }
        if (dom["ai-mode-on-warn"]) {
            dom["ai-mode-on-warn"].hidden = norm !== "on";
        }
    }

    function populateAiConfigForm(cfg, force) {
        if (!cfg) {
            return;
        }
        const stamp = String(cfg.updated_at || cfg.source || "default");
        if (!force && state.aiFormPopulatedStamp === stamp) {
            return;
        }
        state.aiFormPopulatedStamp = stamp;
        updateAiModeSwitchVisual(cfg.mode || "off");
        dom["ai-provider"].value = cfg.provider || "ollama";
        dom["ai-model"].value = cfg.model || "qwen3.5:2b";
        syncAiModelSelectValue();
        syncAiModelPullButtonState();
        dom["ai-llm-url"].value = cfg.llm_url || "http://127.0.0.1:11434";
        dom["ai-min-confidence"].value = String(cfg.min_confidence ?? 0.85);
        dom["ai-keep-alive"].value = cfg.keep_alive || "5m";
        dom["ai-num-thread"].value = String(cfg.num_thread ?? 3);
        dom["ai-num-ctx"].value = String(cfg.num_ctx ?? 2048);
        if (dom["ai-llm-timeout"]) {
            dom["ai-llm-timeout"].value = String(cfg.llm_timeout_sec ?? 180);
        }
        if (dom["ai-num-batch"]) {
            dom["ai-num-batch"].value = String(cfg.num_batch ?? 128);
        }
        if (dom["ai-num-predict"]) {
            dom["ai-num-predict"].value = String(cfg.num_predict ?? 256);
        }
        if (dom["ai-vm-schedule-guard-min"]) {
            dom["ai-vm-schedule-guard-min"].value = String(cfg.vm_schedule_guard_minutes ?? 30);
        }
        if (dom["ai-enable-fast-rules"]) {
            dom["ai-enable-fast-rules"].checked = cfg.enable_fast_rules !== false;
        }
        if (dom["ai-defer-llm-schedule"]) {
            dom["ai-defer-llm-schedule"].checked = Boolean(cfg.defer_llm_to_schedule);
        }
        dom["ai-disable-thinking"].checked = cfg.disable_thinking !== false;
        dom["ai-skip-vm"].checked = cfg.skip_when_vm_running !== false;
        dom["ai-ludusavi-enabled"].checked = cfg.ludusavi_enabled !== false;
        dom["ai-ludusavi-url"].value = cfg.ludusavi_url || "";
        dom["ai-searxng-enabled"].checked = cfg.searxng_enabled !== false;
        dom["ai-searxng-url"].value = cfg.searxng_url || "http://127.0.0.1:8080";
        dom["ai-searxng-max"].value = String(cfg.searxng_max_results ?? 5);
        dom["ai-search-ttl"].value = String(cfg.search_cache_ttl_hours ?? 168);
        dom["ai-enable-new-games"].checked = cfg.enable_new_game_detection !== false;
        dom["ai-enable-redirects"].checked = cfg.enable_local_folder_redirects !== false;
        dom["ai-enable-merge"].checked = cfg.enable_resource_merge !== false;
    }

    function collectAiConfigDraft() {
        return {
            mode: state.aiDraftMode || "off",
            provider: dom["ai-provider"].value || "ollama",
            model: dom["ai-model"].value.trim(),
            llm_url: dom["ai-llm-url"].value.trim(),
            min_confidence: Number(dom["ai-min-confidence"].value),
            keep_alive: dom["ai-keep-alive"].value.trim() || "5m",
            num_thread: Number.parseInt(dom["ai-num-thread"].value, 10),
            num_ctx: Number.parseInt(dom["ai-num-ctx"].value, 10),
            llm_timeout_sec: dom["ai-llm-timeout"] ? Number(dom["ai-llm-timeout"].value) : 180,
            num_batch: dom["ai-num-batch"] ? Number.parseInt(dom["ai-num-batch"].value, 10) : 128,
            num_predict: dom["ai-num-predict"] ? Number.parseInt(dom["ai-num-predict"].value, 10) : 256,
            vm_schedule_guard_minutes: dom["ai-vm-schedule-guard-min"]
                ? Number.parseInt(dom["ai-vm-schedule-guard-min"].value, 10)
                : 30,
            enable_fast_rules: dom["ai-enable-fast-rules"]
                ? Boolean(dom["ai-enable-fast-rules"].checked)
                : true,
            defer_llm_to_schedule: dom["ai-defer-llm-schedule"]
                ? Boolean(dom["ai-defer-llm-schedule"].checked)
                : false,
            disable_thinking: Boolean(dom["ai-disable-thinking"].checked),
            skip_when_vm_running: Boolean(dom["ai-skip-vm"].checked),
            ludusavi_enabled: Boolean(dom["ai-ludusavi-enabled"].checked),
            ludusavi_url: dom["ai-ludusavi-url"].value.trim(),
            searxng_enabled: Boolean(dom["ai-searxng-enabled"].checked),
            searxng_url: dom["ai-searxng-url"].value.trim(),
            searxng_max_results: Number.parseInt(dom["ai-searxng-max"].value, 10) || 5,
            search_cache_ttl_hours: Number(dom["ai-search-ttl"].value) || 168,
            enable_new_game_detection: Boolean(dom["ai-enable-new-games"].checked),
            enable_local_folder_redirects: Boolean(dom["ai-enable-redirects"].checked),
            enable_resource_merge: Boolean(dom["ai-enable-merge"].checked),
        };
    }

    function updateAiModelDatalist(models) {
        const dl = dom["ai-model-datalist"];
        if (!dl) {
            return;
        }
        const defaults = [
            "qwen3.5:2b",
            "qwen3.5:0.8b",
            "qwen3:1.7b",
            "qwen3:4b",
            "phi4-mini",
            "gemma4:e2b",
        ];
        const names = [];
        const seen = new Set();
        for (const item of models || []) {
            const name = typeof item === "string" ? item : item && item.name;
            if (name && !seen.has(name)) {
                seen.add(name);
                names.push(name);
            }
        }
        for (const d of defaults) {
            if (!seen.has(d)) {
                seen.add(d);
                names.push(d);
            }
        }
        dl.textContent = "";
        for (const n of names) {
            const opt = document.createElement("option");
            opt.value = n;
            dl.appendChild(opt);
        }
    }

    function syncAiModelSelectValue() {
        const sel = dom["ai-model-select"];
        if (!sel || !dom["ai-model"]) {
            return;
        }
        const matched = H.findMatchingInstalledAiModel(
            dom["ai-model"].value,
            state.aiAvailableModels
        );
        sel.value = matched || "";
    }

    function renderAiModelSelect() {
        const sel = dom["ai-model-select"];
        if (!sel) {
            return;
        }
        const models = Array.isArray(state.aiAvailableModels) ? state.aiAvailableModels : [];
        const sig = JSON.stringify({
            c: state.aiModelsConnected,
            l: state.aiModelsLoading,
            m: models.map((item) =>
                typeof item === "string"
                    ? item
                    : `${(item && item.name) || ""}:${(item && item.size_bytes) || ""}`
            ),
        });
        if (state.aiModelSelectSignature === sig && sel.options.length > 0) {
            return;
        }
        state.aiModelSelectSignature = sig;
        sel.textContent = "";

        const placeholder = document.createElement("option");
        placeholder.value = "";
        if (state.aiModelsLoading && state.aiModelsConnected === null) {
            placeholder.textContent = "-- Loading pulled models... --";
        } else if (state.aiModelsConnected === false) {
            placeholder.textContent = "-- LLM endpoint unreachable (click Refresh) --";
        } else if (models.length === 0) {
            placeholder.textContent = "-- No pulled models yet (use Fetch Model below) --";
        } else {
            placeholder.textContent = `-- Select pulled model (${models.length} available) --`;
        }
        sel.appendChild(placeholder);

        const seen = new Set();
        for (const item of models) {
            const name = typeof item === "string" ? item.trim() : String((item && item.name) || "").trim();
            if (!name || seen.has(name)) {
                continue;
            }
            seen.add(name);
            const opt = document.createElement("option");
            opt.value = name;
            opt.textContent = H.formatAiModelOptionLabel(item) || name;
            sel.appendChild(opt);
        }

        syncAiModelSelectValue();
    }

    function setAiPullStatus(text, variant) {
        const el = dom["ai-pull-status"];
        if (!el) {
            return;
        }
        const cleaned = String(text || "").trim();
        el.hidden = !cleaned;
        el.textContent = cleaned;
        el.classList.remove("is-error", "is-ok");
        if (variant === "error") {
            el.classList.add("is-error");
        } else if (variant === "ok") {
            el.classList.add("is-ok");
        }
    }

    function syncAiModelPullButtonState() {
        const fetchBtn = dom["btn-ai-fetch-models"];
        const cancelBtn = dom["btn-ai-cancel-pull"];
        const provider = dom["ai-provider"] ? dom["ai-provider"].value : "ollama";
        const isOllama = provider === "ollama";
        const canEdit = hasAdminAccess();
        if (state.status) {
            renderMasterIscsiControls(state.status);
        }

        if (fetchBtn) {
            fetchBtn.textContent = state.aiPulling ? "Pulling..." : "Pull";
            fetchBtn.disabled = !canEdit || state.aiPulling || !isOllama;
            if (!isOllama) {
                fetchBtn.dataset.tip = "Downloading models via 'ollama pull' requires Provider = Ollama.";
            } else if (!canEdit) {
                fetchBtn.dataset.tip = "Turn on Administrative Access in Cockpit to download models.";
            } else {
                fetchBtn.dataset.tip = "Download the typed model tag from Ollama with live progress streaming.";
            }
        }
        if (cancelBtn) {
            cancelBtn.hidden = !state.aiPulling;
            cancelBtn.disabled = !state.aiPulling;
        }
    }

    async function loadAiStatus(opts) {
        const options = opts || {};
        if (state.aiLoading) {
            return;
        }
        state.aiLoading = true;
        try {
            const payload = await runApi(["ai-status", "--limit", "250"], { requireAdmin: false });
            state.aiData = payload;
            state.aiLoaded = true;
            populateAiConfigForm(payload.config, Boolean(options.forceForm));
            renderTabAiAdvisor(state.status);
            if (!state.aiModelsLoading && (state.aiModelsConnected === null || options.refreshModels)) {
                loadAvailableAiModels({ quiet: true });
            }
        } catch (err) {
            if (!options.quiet) {
                showToast(`Failed to load AI status: ${H.formatCockpitError(err)}`, "error");
            }
        } finally {
            state.aiLoading = false;
        }
    }

    function onAiAdvisorTabActivated() {
        loadAiStatus({ quiet: false, forceForm: !state.aiLoaded });
    }

    function renderAiKnownGamesTable(games) {
        const tbody = dom["ai-known-games-tbody"];
        const summaryEl = dom["ai-known-games-summary"];
        if (!tbody) {
            return;
        }
        const rows = Array.isArray(games) ? games : [];
        if (summaryEl) {
            const awaiting = rows.filter((g) => g.status === "awaiting_first_play").length;
            summaryEl.textContent = rows.length
                ? `Tracking ${rows.length} game(s) (${awaiting} awaiting first-play runtime scan).`
                : "No games tracked yet. Click 'Detect New Games' or install a game while AI Mode is ADVISORY/ON.";
        }
        tbody.textContent = "";
        if (!rows.length) {
            const tr = document.createElement("tr");
            const td = document.createElement("td");
            td.colSpan = 5;
            td.className = "empty-cell";
            td.textContent = "No tracked games yet.";
            tr.appendChild(td);
            tbody.appendChild(tr);
            return;
        }
        for (const g of rows) {
            const tr = document.createElement("tr");
            const tdName = document.createElement("td");
            const strong = document.createElement("strong");
            strong.textContent = g.name || g.scope_id || "-";
            tdName.appendChild(strong);
            if (g.appid) {
                const sub = document.createElement("span");
                sub.className = "ai-decision-meta";
                sub.textContent = `AppID ${g.appid}`;
                tdName.appendChild(sub);
            }
            tr.appendChild(tdName);

            const tdPlat = document.createElement("td");
            tdPlat.appendChild(createPill(String(g.platform || "-"), "neutral"));
            tr.appendChild(tdPlat);

            const tdPath = document.createElement("td");
            const code = document.createElement("code");
            code.textContent = g.install_rel_path || "-";
            tdPath.appendChild(code);
            tr.appendChild(tdPath);

            const tdStatus = document.createElement("td");
            const st = String(g.status || "reviewed");
            tdStatus.appendChild(
                createPill(
                    st === "awaiting_first_play" ? "Awaiting First Play" : "Reviewed",
                    st === "awaiting_first_play" ? "warn" : "ok"
                )
            );
            tr.appendChild(tdStatus);

            const tdSeen = document.createElement("td");
            tdSeen.textContent = g.first_seen_at_iso || "-";
            tr.appendChild(tdSeen);
            tbody.appendChild(tr);
        }
    }

    function renderAiDecisionsTable(decisions) {
        const tbody = dom["ai-decisions-tbody"];
        if (!tbody) {
            return;
        }
        const canEdit = hasAdminAccess();
        if (state.status) {
            renderMasterIscsiControls(state.status);
        }
        const filtered = H.filterAiDecisions(decisions, {
            status: dom["ai-filter-status"] ? dom["ai-filter-status"].value : "",
            category: dom["ai-filter-category"] ? dom["ai-filter-category"].value : "",
            query: dom["ai-filter-search"] ? dom["ai-filter-search"].value : "",
        });

        tbody.textContent = "";
        if (!filtered.length) {
            const tr = document.createElement("tr");
            const td = document.createElement("td");
            td.colSpan = 6;
            td.className = "empty-cell";
            td.textContent = (decisions && decisions.length)
                ? "No decisions match the current filters."
                : "No AI decisions logged yet. Switch AI Mode to ADVISORY or ON to start logging.";
            tr.appendChild(td);
            tbody.appendChild(tr);
            return;
        }

        for (const item of filtered) {
            const tr = document.createElement("tr");

            // Col 1: Time / Mode / Trigger
            const tdTime = document.createElement("td");
            const tsDiv = document.createElement("div");
            tsDiv.textContent = item.timestamp_iso || "-";
            tdTime.appendChild(tsDiv);
            const modeRow = document.createElement("div");
            modeRow.className = "pill-group";
            const mPill = H.classifyAiModePill(item.mode);
            modeRow.appendChild(createPill(mPill.text, mPill.variant));
            if (item.trigger) {
                modeRow.appendChild(createPill(String(item.trigger), "neutral"));
            }
            tdTime.appendChild(modeRow);
            if (item.clone) {
                const cMeta = document.createElement("span");
                cMeta.className = "ai-decision-meta";
                cMeta.textContent = `Clone: ${item.clone}`;
                tdTime.appendChild(cMeta);
            }
            tr.appendChild(tdTime);

            // Col 2: Game & Path
            const tdGame = document.createElement("td");
            const gStrong = document.createElement("strong");
            gStrong.textContent = item.game_name || item.game_scope || "-";
            tdGame.appendChild(gStrong);
            const pCode = document.createElement("code");
            pCode.className = "ai-decision-path";
            pCode.textContent = item.target_path || "-";
            tdGame.appendChild(pCode);
            const metaParts = [];
            if (Number(item.file_count || 0) > 0) {
                metaParts.push(`${item.file_count} file(s)`);
            }
            if (Number(item.total_bytes || 0) > 0) {
                metaParts.push(H.formatBytes(item.total_bytes));
            }
            if (metaParts.length) {
                const mSpan = document.createElement("span");
                mSpan.className = "ai-decision-meta";
                mSpan.textContent = metaParts.join(" · ");
                tdGame.appendChild(mSpan);
            }
            tr.appendChild(tdGame);

            // Col 3: Category / Action / Confidence / Model
            const tdDec = document.createElement("td");
            const cat = H.classifyAiCategoryBadge(item.category);
            tdDec.appendChild(createPill(cat.label, cat.variant));
            const actMeta = document.createElement("span");
            actMeta.className = "ai-decision-meta";
            const confPct = Math.round(Number(item.confidence || 0) * 100);
            actMeta.textContent = `Action: ${item.action || "-"} · Confidence: ${confPct}%`;
            tdDec.appendChild(actMeta);
            const modMeta = document.createElement("span");
            modMeta.className = "ai-decision-meta";
            modMeta.textContent = `Model: ${item.model || "-"}`;
            tdDec.appendChild(modMeta);
            tr.appendChild(tdDec);

            // Col 4: Reasoning & Grounding (Ludusavi + SearXNG)
            const tdReason = document.createElement("td");
            const rDiv = document.createElement("div");
            rDiv.textContent = item.reason || "-";
            tdReason.appendChild(rDiv);
            if (item.applied_summary) {
                const appSpan = document.createElement("span");
                appSpan.className = "ai-decision-meta";
                appSpan.textContent = item.applied_summary;
                tdReason.appendChild(appSpan);
            }
            const g = item.grounding || {};
            const gRow = document.createElement("div");
            gRow.className = "ai-grounding-list";
            if (g.fast_rule || String(g.decision_source || "").startsWith("deterministic_rule:")) {
                gRow.appendChild(createPill("Fast Rule", "ok"));
            }
            if (g.deferred || item.status === "pending_llm") {
                gRow.appendChild(createPill("Scheduled Nightly", "warn"));
            }
            if (g.ludusavi_matched) {
                gRow.appendChild(createPill("Ludusavi Hit", "ok"));
            }
            const mergedTotal = Number.isFinite(Number(item.merged_file_count)) && Number(item.merged_file_count) > 0
                ? Number(item.merged_file_count)
                : (Array.isArray(item.merged_files) ? item.merged_files.length : 0);
            if (mergedTotal > 0) {
                const bkCnt = Number.isFinite(Number(item.merged_overwritten_count))
                    ? Number(item.merged_overwritten_count)
                    : (Array.isArray(item.merged_files)
                        ? item.merged_files.filter((f) => f && f.existed_before).length
                        : 0);
                gRow.appendChild(
                    createPill(
                        bkCnt > 0
                            ? `${mergedTotal} merged (${bkCnt} backup)`
                            : `${mergedTotal} merged`,
                        "info"
                    )
                );
            }
            if (g.searxng_ok && Array.isArray(g.searxng_hits) && g.searxng_hits.length) {
                gRow.appendChild(
                    createPill(
                        `SearXNG (${g.searxng_hits.length}${g.searxng_cached ? " cached" : ""})`,
                        "info"
                    )
                );
            }
            if (g.searxng_error && g.searxng_error !== "SearXNG disabled") {
                gRow.appendChild(createPill("SearXNG offline", "warn"));
            }
            if (g.llm_cached) {
                gRow.appendChild(createPill("Cached", "neutral"));
            }
            if (gRow.childNodes.length) {
                tdReason.appendChild(gRow);
            }
            tr.appendChild(tdReason);

            // Col 5: Status
            const tdStatus = document.createElement("td");
            const stBadge = H.classifyAiStatusBadge(item.status);
            tdStatus.appendChild(createPill(stBadge.label, stBadge.variant));
            tr.appendChild(tdStatus);

            // Col 6: Actions
            const tdAct = document.createElement("td");
            tdAct.className = "col-actions";
            const isReevalRow = state.aiReevaluatingIds.has(item.id);
            const isRevertRow = state.aiRevertingIds.has(item.id);
            const canReevaluate = canEdit && H.canReevaluateAiDecision(item);
            const canRevert = canEdit && H.canRevertAiDecision(item);
            const canApprove =
                canEdit &&
                !item.applied &&
                ["advisory_logged", "skipped_low_confidence", "reverted"].includes(String(item.status || "")) &&
                ["merge_and_whitelist", "add_win_redirect", "ignore"].includes(
                    String(item.action || "")
                );
            const canDismiss =
                canEdit &&
                !item.applied &&
                !["dismissed", "approved_by_user", "applied", "reverted"].includes(String(item.status || ""));
            const canManualChoose =
                canEdit &&
                !item.applied &&
                !["approved_by_user", "applied"].includes(String(item.status || "")) &&
                Boolean(String(item.target_path || "").trim());

            if (canReevaluate || canRevert || canApprove || canDismiss || canManualChoose) {
                const primaryActions = [];
                const overflowItems = [];
                const isPending = String(item.status || "") === "pending_llm";

                if (canManualChoose) {
                    overflowItems.push({
                        label: "Add to Local folder",
                        desc: "Add path to client local paths (C:\\GameData on client)",
                        disabled: state.aiBulkReevaluating,
                        tip: "Add to Local folder\n\nAdds this path to client_local_paths.txt / win_redirects.json so each client PC stores it locally on C:\\GameData instead of merging it to master.",
                        onClick: () => handleAiDecisionAction(item.id, "local_folder"),
                    });
                    overflowItems.push({
                        label: "Merge",
                        desc: "Add path to clone_whitelist.json for auto merge",
                        disabled: state.aiBulkReevaluating,
                        tip: "Merge (Auto Merge)\n\nAdds this path to clone_whitelist.json so changes in this folder are automatically merged into the master drive.",
                        onClick: () => handleAiDecisionAction(item.id, "merge"),
                    });
                }

                if (canApprove) {
                    overflowItems.unshift({
                        label: "Approve",
                        desc: "Apply the AI recommendation now",
                        variant: "primary",
                        disabled: state.aiBulkReevaluating,
                        tip: "Approve & Apply AI Decision\n\nApproves this recommendation and applies it right away (updates the auto-merge whitelist, adds a local SSD redirect, or merges safe game assets into the master drive).",
                        onClick: () => handleAiDecisionAction(item.id, "approve"),
                    });
                } else if (canReevaluate) {
                    primaryActions.push({
                        label: isReevalRow ? "Running..." : (isPending ? "Run" : "Retry"),
                        variant: "secondary",
                        disabled: isReevalRow || state.aiBulkReevaluating || state.aiProcessingPending,
                        tip: isPending
                            ? "Classify Queued Folder Now\n\nRuns the local LLM right now on this queued folder instead of waiting for tonight's scheduled batch."
                            : "Retry Failed Classification\n\nRuns AI classification again in place for this previously failed decision.",
                        onClick: () => handleAiDecisionAction(item.id, "reevaluate"),
                    });
                } else if (canRevert) {
                    primaryActions.push({
                        label: isRevertRow ? "Reverting..." : "Revert",
                        variant: "danger",
                        disabled: isRevertRow || state.aiBulkReevaluating,
                        tip: "Undo Applied AI Decision\n\nReverts this applied decision by removing its whitelist or local redirect rule and restoring any merged or backed-up files.",
                        onClick: () => confirmRevertAiDecision(item),
                    });
                }

                if (canReevaluate && canApprove) {
                    overflowItems.push({
                        label: isReevalRow ? "Running..." : (isPending ? "Run LLM Now" : "Retry Classification"),
                        desc: isPending
                            ? "Classify now instead of waiting for nightly batch"
                            : "Re-evaluate this folder with the AI model",
                        disabled: isReevalRow || state.aiBulkReevaluating || state.aiProcessingPending,
                        tip: isPending
                            ? "Classify Queued Folder Now\n\nRuns the local LLM right now instead of waiting for tonight's scheduled batch."
                            : "Retry AI Classification\n\nRe-runs the LLM on this folder to refresh its decision.",
                        onClick: () => handleAiDecisionAction(item.id, "reevaluate"),
                    });
                }
                if (canRevert && (canApprove || canReevaluate)) {
                    overflowItems.push({
                        label: isRevertRow ? "Reverting..." : "Revert Decision",
                        desc: "Undo applied rule and restore backed-up files",
                        variant: "danger",
                        separatorBefore: true,
                        disabled: isRevertRow || state.aiBulkReevaluating,
                        tip: "Undo Applied AI Decision\n\nRemoves the applied whitelist/redirect rule and restores any merged or backed-up files.",
                        onClick: () => confirmRevertAiDecision(item),
                    });
                }
                if (canDismiss) {
                    primaryActions.push({
                        label: "Dismiss",
                        variant: "ghost",
                        disabled: isReevalRow || state.aiBulkReevaluating,
                        tip: "Dismiss Suggestion\n\nMarks this folder decision as dismissed so it is cleared from your pending review queue without applying any changes.",
                        onClick: () => handleAiDecisionAction(item.id, "dismiss"),
                    });
                }

                tdAct.appendChild(
                    createRowActions(primaryActions, overflowItems, {
                        ariaLabel: "More actions for AI decision",
                        tip: "More Decision Actions\n\nAdd to Local folder, Merge, retry classification, or revert an applied rule.",
                    })
                );
            } else {
                const doneSpan = document.createElement("span");
                doneSpan.className = "muted";
                doneSpan.textContent = item.applied ? "Applied" : "-";
                tdAct.appendChild(doneSpan);
            }
            tr.appendChild(tdAct);

            tbody.appendChild(tr);
        }
    }

    function renderTabAiAdvisor(st) {
        const canEdit = hasAdminAccess();
        renderMasterIscsiControls(st);
        const clones = (st && Array.isArray(st.clones)) ? st.clones.map((c) => c.clone_lv) : [];
        const sel = dom["ai-triage-clone-select"];
        if (sel) {
            const prev = sel.value;
            sel.textContent = "";
            for (const c of clones) {
                const opt = document.createElement("option");
                opt.value = c;
                opt.textContent = c;
                sel.appendChild(opt);
            }
            if (prev && clones.includes(prev)) {
                sel.value = prev;
            }
        }

        for (const id of [
            "btn-ai-mode-off", "btn-ai-mode-advisory", "btn-ai-mode-on",
            "btn-ai-save-config", "btn-ai-warmup", "btn-ai-sync-ludusavi",
            "btn-ai-sched-save", "btn-ai-sched-install", "btn-ai-sched-toggle", "btn-ai-process-pending",
            "btn-ai-analyze-new", "btn-ai-analyze-all", "btn-ai-triage-clone",
            "btn-ai-clear-log", "btn-ai-client-paths-save",
        ]) {
            if (dom[id]) {
                dom[id].disabled =
                    !canEdit ||
                    (state.aiSaving && ["btn-ai-mode-off", "btn-ai-mode-advisory", "btn-ai-mode-on", "btn-ai-save-config"].includes(id)) ||
                    (id === "btn-ai-warmup" && Boolean(state.aiWarmingUp)) ||
                    (id === "btn-ai-process-pending" && Boolean(state.aiProcessingPending));
            }
        }
        syncAiModelPullButtonState();
        renderAiModelSelect();

        const data = state.aiData;
        if (!data) {
            if (st && st.ai) {
                updateAiModeSwitchVisual(st.ai.mode || "off");
            }
            return;
        }
        const ludu = data.ludusavi || {};
        if (dom["ai-ludusavi-status"]) {
            dom["ai-ludusavi-status"].textContent = ludu.cached
                ? `Cached: ${ludu.game_count} games (${ludu.steam_index_count} Steam AppIDs) · Synced ${ludu.synced_at_iso || "-"}`
                : "Manifest cache: not synced yet. Click 'Sync Manifest' to download the PCGamingWiki index.";
        }

        const aiSched = data.ai_schedule || null;
        if (aiSched) {
            const pendingCnt = Number(aiSched.pending_count || 0);
            if (dom["ai-sched-pending-badge"]) {
                setPill(
                    dom["ai-sched-pending-badge"],
                    `${pendingCnt} pending`,
                    pendingCnt > 0 ? "warn" : "neutral"
                );
            }
            const tUnit = aiSched.timer || {};
            const sUnit = aiSched.service || {};
            const installed = Boolean(tUnit.exists);
            const active = tUnit.active_state === "active";
            const enabled = tUnit.unit_file_state === "enabled";
            if (dom["ai-sched-active-badge"]) {
                setPill(
                    dom["ai-sched-active-badge"],
                    installed ? (active ? "Timer Active" : (tUnit.active_state || "Inactive")) : "Not Installed",
                    active ? "ok" : "neutral"
                );
            }
            if (dom["ai-sched-enabled-badge"]) {
                setPill(
                    dom["ai-sched-enabled-badge"],
                    installed ? (enabled ? "Enabled" : (tUnit.unit_file_state || "Disabled")) : "-",
                    enabled ? "info" : "neutral"
                );
            }
            if (dom["ai-sched-times"]) {
                const stamp = String(aiSched.times || "03:15");
                if (state.aiSchedTimesStamp !== stamp) {
                    dom["ai-sched-times"].value = stamp;
                    state.aiSchedTimesStamp = stamp;
                }
            }
            updateAiSchedulePreview();
            if (dom["ai-sched-next"]) {
                dom["ai-sched-next"].textContent = tUnit.next_elapse_iso || (installed ? "-" : "Not installed");
            }
            if (dom["ai-sched-last"]) {
                dom["ai-sched-last"].textContent = tUnit.last_trigger_iso || "Never";
            }
            if (dom["ai-sched-result"]) {
                dom["ai-sched-result"].textContent = sUnit.result
                    ? `${sUnit.result} (${sUnit.active_state || "-"})`
                    : "-";
            }
            if (dom["btn-ai-sched-toggle"]) {
                dom["btn-ai-sched-toggle"].textContent = enabled ? "Disable" : "Enable";
                dom["btn-ai-sched-toggle"].disabled = !canEdit || !installed;
            }
            if (dom["btn-ai-process-pending"]) {
                dom["btn-ai-process-pending"].textContent = state.aiProcessingPending
                    ? "Processing..."
                    : (pendingCnt > 0 ? `Process Pending (${pendingCnt})` : "Process Pending");
                dom["btn-ai-process-pending"].disabled =
                    !canEdit || state.aiProcessingPending || state.aiBulkReevaluating;
            }
        }

        const statsEl = dom["ai-stats-pills"];
        if (statsEl) {
            const d = (data.summary && data.summary.decisions) || {};
            statsEl.textContent = "";
            statsEl.appendChild(createPill(`Total: ${d.total || 0}`, "neutral"));
            if ((d.pending_llm || 0) > 0) {
                statsEl.appendChild(createPill(`Pending: ${d.pending_llm}`, "warn"));
            }
            statsEl.appendChild(createPill(`Advisory: ${d.advisory_logged || 0}`, "info"));
            statsEl.appendChild(createPill(`Applied (ON): ${d.applied || 0}`, "ok"));
            statsEl.appendChild(createPill(`Approved: ${d.approved_by_user || 0}`, "ok"));
            statsEl.appendChild(createPill(`Low Conf: ${d.skipped_low_confidence || 0}`, "warn"));
            statsEl.appendChild(createPill(`Blocked: ${d.blocked_by_policy || 0}`, "danger"));
            if ((d.reverted || 0) > 0) {
                statsEl.appendChild(createPill(`Reverted: ${d.reverted}`, "neutral"));
            }
            if ((d.error || 0) > 0) {
                statsEl.appendChild(createPill(`Errors: ${d.error}`, "danger"));
            }
        }

        const retryAllBtn = dom["btn-ai-reevaluate-errors"];
        if (retryAllBtn) {
            const retryableCount = (data.decisions || []).filter(
                (item) => String(item.status || "") === "error" && H.canReevaluateAiDecision(item)
            ).length;
            retryAllBtn.hidden = retryableCount === 0 && !state.aiBulkReevaluating;
            retryAllBtn.textContent = state.aiBulkReevaluating
                ? (state.aiBulkReevalProgress || "Retrying...")
                : `Retry Errors (${retryableCount})`;
            retryAllBtn.disabled =
                !canEdit || state.aiBulkReevaluating || state.aiReevaluatingIds.size > 0 || retryableCount === 0;
        }

        renderAiKnownGamesTable(data.known_games || []);
        renderAiDecisionsTable(data.decisions || []);

        const cp = data.client_local_paths || null;
        if (cp) {
            if (dom["ai-client-paths-count"]) {
                const count = Array.isArray(cp.entries) ? cp.entries.length : 0;
                setPill(dom["ai-client-paths-count"], `${count} path(s)`, count > 0 ? "info" : "neutral");
            }
            const cpStamp = `${cp.updated_at || cp.source || "default"}:${(cp.text || "").length}`;
            if (dom["ai-client-paths-text"] && state.aiClientPathsStamp !== cpStamp) {
                dom["ai-client-paths-text"].value = cp.text || "";
                state.aiClientPathsStamp = cpStamp;
            }
        }
    }

    async function saveAiClientPathsText() {
        if (!hasAdminAccess()) {
            showToast("Enable Administrative Access in Cockpit to edit client_local_paths.txt.", "warn");
            return;
        }
        const rawText = dom["ai-client-paths-text"] ? dom["ai-client-paths-text"].value : "";
        setValidationMessage(dom["ai-client-paths-msg"], "", "");
        const btn = dom["btn-ai-client-paths-save"];
        if (btn) {
            btn.disabled = true;
        }
        try {
            const res = await runApi(["ai-save-client-paths", "--text-stdin"], {
                requireAdmin: true,
                stdinText: rawText,
            });
            state.aiClientPathsStamp = "";
            state.winRedirectsLoaded = false;
            showToast(res.message || "Saved client_local_paths.txt.", "ok");
            await loadAiStatus({ quiet: true });
            await refreshStatus({ quiet: true });
        } catch (err) {
            const msg = H.formatCockpitError(err);
            setValidationMessage(dom["ai-client-paths-msg"], msg, "error");
            showToast(`Failed to save client_local_paths.txt: ${msg}`, "error");
        } finally {
            if (btn) {
                btn.disabled = !hasAdminAccess();
            }
        }
    }

    async function saveAiConfig(overrideUpdates, quietToast) {
        if (!hasAdminAccess()) {
            showToast("Enable Administrative Access in Cockpit to change AI settings.", "warn");
            return false;
        }
        if (state.aiSaving) {
            return false;
        }
        const draft = { ...collectAiConfigDraft(), ...(overrideUpdates || {}) };
        try {
            H.validateAiConfigDraft(draft);
        } catch (err) {
            updateAiModeSwitchVisual(currentSavedAiMode());
            setValidationMessage(dom["ai-config-msg"], err.message, "error");
            return false;
        }
        setValidationMessage(dom["ai-config-msg"], "", "");
        setAiSaving(true);
        try {
            const payload = await runApi(["ai-set-config", "--config-stdin"], {
                requireAdmin: true,
                stdinText: JSON.stringify(draft),
            });
            state.aiFormPopulatedStamp = "";
            if (!quietToast) {
                showToast(payload.message || "AI Mode settings saved.", "ok");
            }
            await loadAiStatus({ quiet: true, forceForm: true });
            await refreshStatus({ quiet: true });
            return true;
        } catch (err) {
            updateAiModeSwitchVisual(currentSavedAiMode());
            const msg = H.formatCockpitError(err);
            setValidationMessage(dom["ai-config-msg"], msg, "error");
            showToast(`Failed to save AI settings: ${msg}`, "error");
            return false;
        } finally {
            setAiSaving(false);
        }
    }

    function handleAiModeSwitchClick(targetMode) {
        if (!hasAdminAccess()) {
            showToast("Enable Administrative Access in Cockpit to switch AI Mode.", "warn");
            return;
        }
        if (state.aiSaving) {
            return;
        }
        const norm = H.normalizeAiMode(targetMode);
        if (norm === "on" && state.aiDraftMode !== "on") {
            openConfirmModal(
                "Enable AI Mode: ON",
                "In ON mode, high-confidence AI decisions automatically update clone_whitelist.json, " +
                    "win_redirects.json, and merge policy-safe game assets into lv_game_master during clone triage. " +
                    "Executables, scripts, and unsafe paths remain strictly blocked, and every decision is logged. Continue?",
                "Enable AI Mode: ON",
                async () => {
                    updateAiModeSwitchVisual("on");
                    await saveAiConfig({ mode: "on" });
                },
                false
            );
            return;
        }
        updateAiModeSwitchVisual(norm);
        saveAiConfig({ mode: norm });
    }

    async function loadAvailableAiModels(opts) {
        const options = opts || {};
        if (state.aiModelsLoading) {
            const prev = state.aiModelsPendingOpts || { quiet: true };
            state.aiModelsPendingOpts = {
                quiet: Boolean(prev.quiet) && Boolean(options.quiet),
            };
            return;
        }
        state.aiModelsLoading = true;
        const reqId = ++state.aiModelsReqId;
        const provider = dom["ai-provider"] ? dom["ai-provider"].value || "ollama" : "ollama";
        const llmUrl = dom["ai-llm-url"] ? dom["ai-llm-url"].value.trim() : "";
        const refreshBtn = dom["btn-ai-refresh-models"];
        if (refreshBtn) {
            refreshBtn.disabled = true;
        }
        if (state.aiModelsConnected === null) {
            renderAiModelSelect();
        }
        try {
            const payload = await runApi(
                [
                    "ai-models",
                    "--provider",
                    provider,
                    "--llm-url",
                    llmUrl,
                ],
                { requireAdmin: false }
            );
            if (reqId !== state.aiModelsReqId) {
                return;
            }
            const currentProvider = dom["ai-provider"] ? dom["ai-provider"].value || "ollama" : "ollama";
            const currentUrl = dom["ai-llm-url"] ? dom["ai-llm-url"].value.trim() : "";
            if (provider !== currentProvider || llmUrl !== currentUrl) {
                state.aiModelsPendingOpts = state.aiModelsPendingOpts || { quiet: true };
                return;
            }
            state.aiModelsConnected = Boolean(payload.connected);
            if (!payload.connected) {
                state.aiAvailableModels = [];
                renderAiModelSelect();
                if (!options.quiet) {
                    showToast(`Could not list models: ${payload.error || "endpoint unreachable"}`, "warn");
                }
                return;
            }
            state.aiAvailableModels = Array.isArray(payload.models) ? payload.models : [];
            updateAiModelDatalist(state.aiAvailableModels);
            renderAiModelSelect();
            if (!options.quiet) {
                if (state.aiAvailableModels.length === 0) {
                    const hint =
                        payload.provider === "ollama"
                            ? "Enter a model name below and click 'Fetch Model' to run 'ollama pull'."
                            : "Make sure a model is loaded in your server (or switch Provider to Ollama).";
                    showToast(`Connected to ${payload.provider}, but 0 models found. ${hint}`, "warn");
                } else {
                    showToast(
                        `Loaded ${state.aiAvailableModels.length} pulled model(s) from ${payload.provider}.`,
                        "ok"
                    );
                }
            }
        } catch (err) {
            if (reqId !== state.aiModelsReqId) {
                return;
            }
            state.aiModelsConnected = false;
            renderAiModelSelect();
            if (!options.quiet) {
                showToast(`Refresh models failed: ${H.formatCockpitError(err)}`, "error");
            }
        } finally {
            if (reqId === state.aiModelsReqId) {
                state.aiModelsLoading = false;
                if (refreshBtn) {
                    refreshBtn.disabled = false;
                }
                const pending = state.aiModelsPendingOpts;
                state.aiModelsPendingOpts = null;
                if (pending) {
                    loadAvailableAiModels(pending);
                }
            }
        }
    }

    function cancelAiModelPull() {
        if (!state.aiPullProc) {
            return;
        }
        const proc = state.aiPullProc;
        state.aiPullProc = null;
        state.aiPulling = false;
        state.aiPullBuffer = "";
        try {
            proc.close("terminated");
        } catch (_err) {
            // ignore close races
        }
        syncAiModelPullButtonState();
        setAiPullStatus("Cancelled ollama pull.", "error");
        showToast("Cancelled model download.", "warn");
    }

    async function pullAiModel() {
        if (state.aiPulling) {
            return;
        }
        if (!hasAdminAccess()) {
            showToast("Enable Administrative Access in Cockpit to pull an Ollama model.", "warn");
            return;
        }
        const provider = dom["ai-provider"].value || "ollama";
        if (provider !== "ollama") {
            showToast("Fetch Model uses 'ollama pull' and requires LLM Provider set to Ollama.", "warn");
            return;
        }

        let modelName;
        try {
            modelName = H.validateAiModelName(dom["ai-model"].value);
        } catch (err) {
            setValidationMessage(dom["ai-config-msg"], err.message, "error");
            showToast(err.message, "warn");
            return;
        }
        const llmUrl = dom["ai-llm-url"].value.trim();
        if (!/^https?:\/\/[^/\s]+/i.test(llmUrl)) {
            const msg = "LLM endpoint URL must start with http:// or https://.";
            setValidationMessage(dom["ai-config-msg"], msg, "error");
            showToast(msg, "warn");
            return;
        }
        setValidationMessage(dom["ai-config-msg"], "", "");

        state.aiPulling = true;
        state.aiPullBuffer = "";
        syncAiModelPullButtonState();
        setAiPullStatus(`Running: ollama pull ${modelName} ...`, "");

        const cmd = [
            state.config.pythonBin,
            state.config.apiScript,
            "--cockpit",
            "ai-pull-model",
            "--model",
            modelName,
            "--provider",
            provider,
            "--llm-url",
            llmUrl,
            "--stream",
        ];

        const proc = cockpit.spawn(cmd, {
            superuser: "require",
            err: "message",
            environ: ["PYTHONDONTWRITEBYTECODE=1", "PYTHONUNBUFFERED=1"],
        });
        state.aiPullProc = proc;

        let finalEvent = null;

        const handleLine = (rawLine) => {
            const line = rawLine.trim();
            if (!line) {
                return;
            }
            let parsed;
            try {
                parsed = JSON.parse(line);
            } catch (_parseErr) {
                return;
            }
            if (!parsed || typeof parsed !== "object") {
                return;
            }
            if (parsed.event === "start") {
                setAiPullStatus(`Running: ${parsed.command || `ollama pull ${modelName}`} ...`, "");
            } else if (parsed.event === "progress" && parsed.line) {
                setAiPullStatus(`ollama pull ${modelName}: ${parsed.line}`, "");
            } else if (parsed.event === "done") {
                finalEvent = parsed;
            } else if (parsed.event === "error") {
                finalEvent = parsed;
            } else if (parsed.ok === false && parsed.message) {
                finalEvent = { event: "error", ...parsed };
            }
        };

        proc.stream((chunk) => {
            if (state.aiPullProc !== proc) {
                return;
            }
            state.aiPullBuffer += chunk;
            if (state.aiPullBuffer.length > 262144) {
                state.aiPullBuffer = state.aiPullBuffer.slice(-65536);
            }
            let nlIdx = state.aiPullBuffer.indexOf("\n");
            while (nlIdx !== -1) {
                const seg = state.aiPullBuffer.slice(0, nlIdx);
                state.aiPullBuffer = state.aiPullBuffer.slice(nlIdx + 1);
                handleLine(seg);
                nlIdx = state.aiPullBuffer.indexOf("\n");
            }
        });

        try {
            await proc;
            if (state.aiPullProc !== proc) {
                return;
            }
            if (state.aiPullBuffer.trim()) {
                handleLine(state.aiPullBuffer);
                state.aiPullBuffer = "";
            }
            if (finalEvent && finalEvent.event === "error") {
                const errMsg = finalEvent.message || `Failed to pull '${modelName}'.`;
                setAiPullStatus(errMsg, "error");
                showToast(`Pull model failed: ${errMsg}`, "error");
                return;
            }
            if (finalEvent && finalEvent.event === "done") {
                if (Array.isArray(finalEvent.models) && finalEvent.models.length > 0) {
                    state.aiAvailableModels = finalEvent.models;
                    state.aiModelsConnected = true;
                    updateAiModelDatalist(state.aiAvailableModels);
                    renderAiModelSelect();
                } else {
                    await loadAvailableAiModels({ quiet: true });
                }
                const matched = H.findMatchingInstalledAiModel(modelName, state.aiAvailableModels);
                if (matched) {
                    dom["ai-model"].value = matched;
                    syncAiModelSelectValue();
                }
                const doneMsg =
                    finalEvent.message ||
                    `Pulled '${modelName}' via ollama pull.`;
                setAiPullStatus(`${doneMsg} Click 'Save AI Settings' to use it.`, "ok");
                showToast(doneMsg, "ok");
            } else {
                await loadAvailableAiModels({ quiet: true });
                setAiPullStatus(`Finished pulling '${modelName}'.`, "ok");
                showToast(`Pulled '${modelName}'.`, "ok");
            }
        } catch (err) {
            if (state.aiPullProc !== proc) {
                return;
            }
            const errMsg = H.formatCockpitError(err);
            setAiPullStatus(`Pull failed: ${errMsg}`, "error");
            showToast(`Pull model failed: ${errMsg}`, "error");
        } finally {
            if (state.aiPullProc === proc) {
                state.aiPullProc = null;
                state.aiPulling = false;
                state.aiPullBuffer = "";
                syncAiModelPullButtonState();
            }
        }
    }

    async function testAiConnections() {
        const btn = dom["btn-ai-test"];
        const box = dom["ai-test-results"];
        if (btn) {
            btn.disabled = true;
        }
        try {
            const draft = collectAiConfigDraft();
            const res = await runApi(["ai-test", "--config-stdin"], {
                requireAdmin: false,
                stdinText: JSON.stringify(draft),
            });
            if (box) {
                box.hidden = false;
                box.textContent = "";
                const llm = res.llm || {};
                const sx = res.searxng || {};
                const lu = res.ludusavi || {};

                const mkLine = (label, ok, detail) => {
                    const row = document.createElement("div");
                    row.appendChild(createPill(ok ? "OK" : "FAIL", ok ? "ok" : "danger"));
                    const txt = document.createElement("span");
                    txt.textContent = ` ${label}: ${detail}`;
                    row.appendChild(txt);
                    return row;
                };

                box.appendChild(
                    mkLine(
                        `LLM (${llm.provider || "ollama"})`,
                        Boolean(llm.ok && llm.model_found),
                        llm.ok
                            ? (llm.model_found
                                ? `Connected — model '${llm.target_model}' available`
                                : `Connected, but model '${llm.target_model}' not pulled yet (installed: ${(llm.installed_models || []).join(", ") || "none"})`)
                            : (llm.error || "unreachable")
                    )
                );
                if (sx.enabled) {
                    box.appendChild(
                        mkLine(
                            "SearXNG JSON API",
                            Boolean(sx.ok),
                            sx.ok ? `Connected (${sx.result_count || 0} sample hit(s))` : (sx.error || "unreachable")
                        )
                    );
                }
                if (lu.enabled) {
                    box.appendChild(
                        mkLine(
                            "Ludusavi Manifest",
                            Boolean(lu.cached),
                            lu.cached
                                ? `Cached (${lu.game_count} games, ${lu.steam_index_count} Steam IDs)`
                                : "Not synced yet (click 'Sync Manifest')"
                        )
                    );
                }
                if (llm.ok && Array.isArray(llm.installed_models)) {
                    updateAiModelDatalist(llm.installed_models);
                    loadAvailableAiModels({ quiet: true });
                }
            }
        } catch (err) {
            showToast(`Connection test failed: ${H.formatCockpitError(err)}`, "error");
        } finally {
            if (btn) {
                btn.disabled = false;
            }
        }
    }

    async function runAiWarmup() {
        if (state.aiWarmingUp) {
            return;
        }
        if (!hasAdminAccess()) {
            showToast("Enable Administrative Access in Cockpit to warm up the AI model.", "warn");
            return;
        }
        const btn = dom["btn-ai-warmup"];
        const box = dom["ai-test-results"];
        state.aiWarmingUp = true;
        if (btn) {
            btn.disabled = true;
            btn.textContent = "Warming up...";
        }
        try {
            const draft = collectAiConfigDraft();
            const res = await runApi(["ai-warmup", "--config-stdin"], {
                requireAdmin: true,
                stdinText: JSON.stringify(draft),
            });
            const ok = Boolean(res && res.ok);
            const detail =
                (res && (res.message || res.error)) ||
                (ok ? "Model warmed up." : "Warm-up did not complete.");
            if (box) {
                box.hidden = false;
                box.textContent = "";
                const row = document.createElement("div");
                row.appendChild(createPill(ok ? "WARM" : (res && res.skipped ? "SKIP" : "FAIL"), ok ? "ok" : (res && res.skipped ? "warn" : "danger")));
                const txt = document.createElement("span");
                txt.textContent = ` ${detail}`;
                row.appendChild(txt);
                box.appendChild(row);
            }
            showToast(detail, ok ? "ok" : (res && res.skipped ? "warn" : "error"));
        } catch (err) {
            const msg = H.formatCockpitError(err);
            showToast(`Model warm-up failed: ${msg}`, "error");
        } finally {
            state.aiWarmingUp = false;
            if (btn) {
                btn.textContent = "Warm Up Model";
                btn.disabled = !hasAdminAccess();
            }
        }
    }

    async function syncAiLudusavi() {
        const btn = dom["btn-ai-sync-ludusavi"];
        if (btn) {
            btn.disabled = true;
        }
        try {
            const url = dom["ai-ludusavi-url"].value.trim();
            const args = ["ai-sync-ludusavi"];
            if (url) {
                args.push("--url", url);
            }
            const res = await runApi(args, { requireAdmin: true });
            showToast(res.message || "Ludusavi manifest synced.", "ok");
            await loadAiStatus({ quiet: true });
            await refreshStatus({ quiet: true });
        } catch (err) {
            showToast(`Ludusavi sync failed: ${H.formatCockpitError(err)}`, "error");
        } finally {
            if (btn) {
                btn.disabled = !hasAdminAccess();
            }
        }
    }

    async function runAiAnalyzeGames(forceAll) {
        const btn = forceAll ? dom["btn-ai-analyze-all"] : dom["btn-ai-analyze-new"];
        if (btn) {
            btn.disabled = true;
        }
        try {
            const args = ["ai-analyze-games"];
            if (forceAll) {
                args.push("--force-all");
            }
            const res = await runApi(args, { requireAdmin: true });
            showToast(res.message || "AI game analysis complete.", "ok");
            await loadAiStatus({ quiet: true });
            await refreshStatus({ quiet: true });
        } catch (err) {
            showToast(`AI game analysis failed: ${H.formatCockpitError(err)}`, "error");
        } finally {
            if (btn) {
                btn.disabled = !hasAdminAccess();
            }
        }
    }

    async function runAiTriageSelectedClone() {
        const clone = dom["ai-triage-clone-select"] ? dom["ai-triage-clone-select"].value : "";
        if (!clone) {
            showToast("Select a clone first.", "warn");
            return;
        }
        const btn = dom["btn-ai-triage-clone"];
        if (btn) {
            btn.disabled = true;
        }
        try {
            const res = await runApi(["ai-triage-scan", "--clone", clone], { requireAdmin: true });
            showToast(res.message || `AI triage complete for ${clone}.`, "ok");
            await loadAiStatus({ quiet: true });
            await refreshStatus({ quiet: true });
        } catch (err) {
            showToast(`AI triage failed: ${H.formatCockpitError(err)}`, "error");
        } finally {
            if (btn) {
                btn.disabled = !hasAdminAccess();
            }
        }
    }

    function updateAiSchedulePreview() {
        const input = dom["ai-sched-times"];
        const preview = dom["ai-sched-oncalendar"];
        if (!input || !preview) {
            return;
        }
        try {
            const times = H.parseScheduleTimes(input.value || "03:15");
            const cals = H.formatSystemdOnCalendar(times);
            preview.textContent = cals.map((c) => `OnCalendar=${c}`).join("\n");
            setValidationMessage(dom["ai-sched-msg"], "", "");
        } catch (err) {
            preview.textContent = "Invalid schedule time(s)";
            setValidationMessage(dom["ai-sched-msg"], err.message, "error");
        }
    }

    async function saveAiSchedule(action) {
        if (!hasAdminAccess()) {
            showToast("Enable Administrative Access in Cockpit to manage the AI schedule.", "warn");
            return;
        }
        const rawTimes = dom["ai-sched-times"] ? dom["ai-sched-times"].value.trim() : "03:15";
        const args = ["ai-schedule", "--action", action];
        if (action === "save" || action === "install" || action === "enable") {
            try {
                const parsed = H.parseScheduleTimes(rawTimes);
                args.push("--times", parsed.join(","));
            } catch (err) {
                setValidationMessage(dom["ai-sched-msg"], err.message, "error");
                return;
            }
        }
        setValidationMessage(dom["ai-sched-msg"], "", "");
        try {
            const res = await runApi(args, { requireAdmin: true });
            state.aiSchedTimesStamp = "";
            showToast(res.message || "AI schedule updated.", "ok");
            await loadAiStatus({ quiet: true });
        } catch (err) {
            const msg = H.formatCockpitError(err);
            setValidationMessage(dom["ai-sched-msg"], msg, "error");
            showToast(`AI schedule update failed: ${msg}`, "error");
        }
    }

    async function handleAiProcessPending() {
        if (!hasAdminAccess()) {
            showToast("Enable Administrative Access in Cockpit to run the AI pending batch.", "warn");
            return;
        }
        if (state.aiProcessingPending) {
            return;
        }
        state.aiProcessingPending = true;
        renderTabAiAdvisor(state.status);
        try {
            const res = await runApi(["ai-process-pending"], { requireAdmin: true });
            const warn = Boolean(res.skipped) || Number(res.failed || 0) > 0;
            showToast(res.message || "Processed pending AI folders.", warn ? "warn" : "ok");
            state.winRedirectsLoaded = false;
            await loadAiStatus({ quiet: true });
            await refreshStatus({ quiet: true });
        } catch (err) {
            showToast(`Pending AI batch failed: ${H.formatCockpitError(err)}`, "error");
        } finally {
            state.aiProcessingPending = false;
            renderTabAiAdvisor(state.status);
        }
    }

    function confirmRevertAiDecision(item) {
        const mergedFiles = Array.isArray(item.merged_files) ? item.merged_files : [];
        const addedCnt = Number.isFinite(Number(item.merged_added_count))
            ? Number(item.merged_added_count)
            : mergedFiles.filter((f) => f && !f.existed_before).length;
        const replacedCnt = Number.isFinite(Number(item.merged_overwritten_count))
            ? Number(item.merged_overwritten_count)
            : mergedFiles.filter((f) => f && f.existed_before).length;
        const details = [];
        if (item.action === "add_win_redirect") {
            details.push("remove the AI-added Windows redirect from win_redirects.json and client_local_paths.txt");
        } else if (item.action === "merge_and_whitelist") {
            details.push("remove the folder from clone_whitelist.json");
        } else if (item.action === "ignore") {
            details.push("clear its ephemeral-ignore status");
        }
        if (addedCnt > 0) {
            details.push(`delete ${addedCnt} newly merged file(s) from lv_game_master`);
        }
        if (replacedCnt > 0) {
            details.push(`restore ${replacedCnt} replaced file(s) from .nas_ai_backups on lv_game_master`);
        }
        details.push("suppress automatic re-apply for this folder/action until manually approved");
        openConfirmModal(
            "Revert AI Decision",
            `Revert AI decision for '${item.target_path}'? This will: ${details.join("; ")}.`,
            "Revert Decision",
            async () => {
                await handleAiDecisionAction(item.id, "revert");
            },
            true
        );
    }

    async function handleAiDecisionAction(decisionId, action) {
        const isReeval = action === "reevaluate";
        const isRevert = action === "revert";
        if (isReeval) {
            if (state.aiReevaluatingIds.has(decisionId) || state.aiBulkReevaluating) {
                return;
            }
            state.aiReevaluatingIds.add(decisionId);
            renderTabAiAdvisor(state.status);
        } else if (isRevert) {
            if (state.aiRevertingIds.has(decisionId)) {
                return;
            }
            state.aiRevertingIds.add(decisionId);
            renderTabAiAdvisor(state.status);
        }
        try {
            const res = await runApi(
                ["ai-decision-action", "--id", decisionId, "--action", action],
                { requireAdmin: true }
            );
            const stillError = isReeval && res.decision && res.decision.status === "error";
            showToast(res.message || `Decision ${action}d.`, stillError ? "warn" : "ok");
            state.winRedirectsLoaded = false;
            await loadAiStatus({ quiet: true });
            await refreshStatus({ quiet: true });
        } catch (err) {
            showToast(`Action failed: ${H.formatCockpitError(err)}`, "error");
        } finally {
            if (isReeval) {
                state.aiReevaluatingIds.delete(decisionId);
                renderTabAiAdvisor(state.status);
            } else if (isRevert) {
                state.aiRevertingIds.delete(decisionId);
                renderTabAiAdvisor(state.status);
            }
        }
    }

    async function handleAiReevaluateAllErrors() {
        if (!hasAdminAccess()) {
            showToast("Enable Administrative Access in Cockpit to re-evaluate AI errors.", "warn");
            return;
        }
        if (state.aiBulkReevaluating || state.aiReevaluatingIds.size > 0) {
            return;
        }
        const decisions = (state.aiData && Array.isArray(state.aiData.decisions))
            ? state.aiData.decisions
            : [];
        const targetIds = decisions
            .filter((item) => String(item.status || "") === "error" && H.canReevaluateAiDecision(item))
            .map((item) => item.id);
        if (!targetIds.length) {
            showToast("No AI error entries to re-evaluate.", "info");
            return;
        }
        state.aiBulkReevaluating = true;
        let succeeded = 0;
        let failed = 0;
        try {
            for (let i = 0; i < targetIds.length; i += 1) {
                const id = targetIds[i];
                state.aiBulkReevalProgress = `Re-evaluating ${i + 1}/${targetIds.length}...`;
                state.aiReevaluatingIds.add(id);
                renderTabAiAdvisor(state.status);
                try {
                    const res = await runApi(
                        ["ai-decision-action", "--id", id, "--action", "reevaluate"],
                        { requireAdmin: true }
                    );
                    if (res.decision && res.decision.status === "error") {
                        failed += 1;
                    } else {
                        succeeded += 1;
                    }
                } catch (_err) {
                    failed += 1;
                } finally {
                    state.aiReevaluatingIds.delete(id);
                }
                await loadAiStatus({ quiet: true });
            }
            state.winRedirectsLoaded = false;
            const summary = failed > 0
                ? `Re-evaluated ${targetIds.length} error(s): ${succeeded} resolved, ${failed} still errored.`
                : `Re-evaluated ${targetIds.length} AI error(s): all resolved.`;
            showToast(summary, failed > 0 ? "warn" : "ok");
            await refreshStatus({ quiet: true });
        } finally {
            state.aiBulkReevaluating = false;
            state.aiBulkReevalProgress = "";
            state.aiReevaluatingIds.clear();
            renderTabAiAdvisor(state.status);
        }
    }

    function handleAiClearDecisions() {
        openConfirmModal(
            "Clear AI Decision Log",
            "Remove all logged entries from the AI Decisions tab? Already-applied whitelist and redirect rules are preserved.",
            "Clear Log",
            async () => {
                try {
                    const res = await runApi(["ai-clear-decisions"], { requireAdmin: true });
                    showToast(res.message || "AI decision log cleared.", "ok");
                    await loadAiStatus({ quiet: true });
                    await refreshStatus({ quiet: true });
                } catch (err) {
                    showToast(`Failed to clear log: ${H.formatCockpitError(err)}`, "error");
                }
            },
            true
        );
    }

    // -----------------------------------------------------------------------
    // Event Wiring
    // -----------------------------------------------------------------------

    function bindEvents() {
        // Tabs (bind every tab button with data-tab so newly added tabs are always clickable)
        for (const tabBtn of document.querySelectorAll(".tabs-bar .tab-btn[data-tab]")) {
            tabBtn.addEventListener("click", () => {
                switchTab(tabBtn.dataset.tab, true);
            });
        }

        if (dom["hdr-ai-badge"]) {
            dom["hdr-ai-badge"].addEventListener("click", () => {
                switchTab("ai-advisor", true);
            });
        }

        // AI Mode 3-state switch & AI Decisions controls
        for (const [btnId, modeVal] of [
            ["btn-ai-mode-off", "off"],
            ["btn-ai-mode-advisory", "advisory"],
            ["btn-ai-mode-on", "on"],
        ]) {
            if (dom[btnId]) {
                dom[btnId].addEventListener("click", () => handleAiModeSwitchClick(modeVal));
            }
        }
        dom["btn-ai-save-config"].addEventListener("click", () => saveAiConfig());
        if (dom["ai-model-select"]) {
            dom["ai-model-select"].addEventListener("change", () => {
                const chosen = dom["ai-model-select"].value;
                if (chosen) {
                    dom["ai-model"].value = chosen;
                    setValidationMessage(dom["ai-config-msg"], "", "");
                }
            });
        }
        if (dom["ai-model"]) {
            dom["ai-model"].addEventListener("input", () => {
                syncAiModelSelectValue();
            });
        }
        if (dom["ai-provider"]) {
            dom["ai-provider"].addEventListener("change", () => {
                syncAiModelPullButtonState();
                loadAvailableAiModels({ quiet: true });
            });
        }
        if (dom["btn-ai-refresh-models"]) {
            dom["btn-ai-refresh-models"].addEventListener("click", () =>
                loadAvailableAiModels({ quiet: false })
            );
        }
        dom["btn-ai-fetch-models"].addEventListener("click", pullAiModel);
        if (dom["btn-ai-cancel-pull"]) {
            dom["btn-ai-cancel-pull"].addEventListener("click", cancelAiModelPull);
        }
        dom["btn-ai-test"].addEventListener("click", testAiConnections);
        if (dom["btn-ai-warmup"]) {
            dom["btn-ai-warmup"].addEventListener("click", runAiWarmup);
        }
        if (dom["ai-sched-times"]) {
            dom["ai-sched-times"].addEventListener("input", updateAiSchedulePreview);
        }
        if (dom["btn-ai-sched-save"]) {
            dom["btn-ai-sched-save"].addEventListener("click", () => saveAiSchedule("save"));
        }
        if (dom["btn-ai-sched-install"]) {
            dom["btn-ai-sched-install"].addEventListener("click", () => saveAiSchedule("install"));
        }
        if (dom["btn-ai-sched-toggle"]) {
            dom["btn-ai-sched-toggle"].addEventListener("click", () => {
                const tUnit =
                    state.aiData && state.aiData.ai_schedule && state.aiData.ai_schedule.timer;
                const isEnabled = Boolean(tUnit && tUnit.unit_file_state === "enabled");
                saveAiSchedule(isEnabled ? "disable" : "enable");
            });
        }
        if (dom["btn-ai-process-pending"]) {
            dom["btn-ai-process-pending"].addEventListener("click", handleAiProcessPending);
        }
        dom["btn-ai-sync-ludusavi"].addEventListener("click", syncAiLudusavi);
        dom["btn-ai-analyze-new"].addEventListener("click", () => runAiAnalyzeGames(false));
        dom["btn-ai-analyze-all"].addEventListener("click", () => runAiAnalyzeGames(true));
        dom["btn-ai-triage-clone"].addEventListener("click", runAiTriageSelectedClone);
        dom["btn-ai-reload"].addEventListener("click", () => {
            state.aiClientPathsStamp = "";
            loadAiStatus({ quiet: false, forceForm: true, refreshModels: true });
        });
        if (dom["btn-ai-reevaluate-errors"]) {
            dom["btn-ai-reevaluate-errors"].addEventListener("click", handleAiReevaluateAllErrors);
        }
        dom["btn-ai-clear-log"].addEventListener("click", handleAiClearDecisions);
        if (dom["btn-ai-client-paths-save"]) {
            dom["btn-ai-client-paths-save"].addEventListener("click", saveAiClientPathsText);
        }
        for (const fltId of ["ai-filter-status", "ai-filter-category"]) {
            dom[fltId].addEventListener("change", () => {
                if (state.aiData) {
                    renderAiDecisionsTable(state.aiData.decisions || []);
                }
            });
        }
        dom["ai-filter-search"].addEventListener("input", () => {
            if (state.aiData) {
                renderAiDecisionsTable(state.aiData.decisions || []);
            }
        });

        // Master iSCSI export toggles
        for (const toggleEl of [
            dom["toggle-master-expose"],
            dom["steam-toggle-master-expose"],
            dom["hoyo-toggle-master-expose"],
            dom["garena-toggle-master-expose"],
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
            dom["agl-refresh-clones"],
            dom["garena-refresh-clones"],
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

        // Anime Games Launcher (AGL) Tab toolbar actions
        if (dom["btn-agl-reload-catalog"]) {
            dom["btn-agl-reload-catalog"].addEventListener("click", () => {
                loadAglCatalog({ quiet: false });
            });
        }
        if (dom["btn-agl-scan"]) {
            dom["btn-agl-scan"].addEventListener("click", () => {
                scanAglGames({ quiet: false });
            });
        }
        if (dom["btn-agl-update-all"]) {
            dom["btn-agl-update-all"].addEventListener("click", () => {
                triggerForceUpdate({
                    phases: ["agl"],
                    dryRun: false,
                    noFstrim: false,
                    cloneMode: state.refreshClonesAfterOp ? "refresh" : "skip",
                });
            });
        }

        // Wine Tab (Standalone Legacy) Controls
        if (dom["btn-wine-goto-garena"]) {
            dom["btn-wine-goto-garena"].addEventListener("click", () => {
                switchTab("garena", true);
            });
        }
        for (const el of [dom["fco-wine-runtime"], dom["fco-wine-region"], dom["fco-wine-record-video"]]) {
            if (el) {
                el.addEventListener("change", () => {
                    state.fcoBackendDirty = true;
                });
            }
        }
        dom["btn-fco-backend-save"].addEventListener("click", () => {
            const runtime = dom["fco-wine-runtime"].value || "auto";
            const region = (dom["fco-wine-region"].value || "VN").trim() || "VN";
            const recVideo = dom["fco-wine-record-video"].checked ? "true" : "false";
            runMutatingAction(
                "Save Wine Settings",
                [
                    "fco-set-backend",
                    "--backend",
                    "wine",
                    "--runtime",
                    runtime,
                    "--region",
                    region,
                    "--record-video",
                    recVideo,
                ],
                (payload) => {
                    state.fcoBackendDirty = false;
                    state.fcoBackendSignature = "";
                    showToast(payload.message || "Saved Wine settings.", "ok");
                }
            );
        });
        if (dom["btn-wine-run-update"]) {
            dom["btn-wine-run-update"].addEventListener("click", () => {
                triggerForceUpdate({
                    phases: ["fco"],
                    fcoBackend: "wine",
                    dryRun: false,
                    noFstrim: false,
                    cloneMode: state.refreshClonesAfterOp ? "refresh" : "skip",
                });
            });
        }
        if (dom["btn-wine-dry-run"]) {
            dom["btn-wine-dry-run"].addEventListener("click", () => {
                triggerForceUpdate({
                    phases: ["fco"],
                    fcoBackend: "wine",
                    dryRun: true,
                    noFstrim: false,
                    cloneMode: state.refreshClonesAfterOp ? "refresh" : "skip",
                });
            });
        }
        dom["btn-fco-wine-setup"].addEventListener("click", () => {
            const installer = (dom["fco-wine-installer-input"].value || "").trim();
            const args = ["fco-wine-setup"];
            if (installer) {
                args.push("--installer", installer);
            }
            runMutatingAction("Launch Garena Wine Setup", args, (payload) => {
                showToast(payload.message || "Started interactive Wine setup desktop.", "ok");
                if (dom["wine-log-source"]) dom["wine-log-source"].value = "wine";
                loadWineLog({ quiet: true });
                loadFcoLiveFrame({ quiet: true });
            });
        });
        if (dom["wine-log-source"]) {
            dom["wine-log-source"].addEventListener("change", () => {
                loadWineLog({ quiet: false });
            });
        }
        if (dom["wine-log-file-select"]) {
            dom["wine-log-file-select"].addEventListener("change", () => {
                if (dom["wine-log-source"] && dom["wine-log-source"].value === "file") {
                    loadWineLog({ quiet: false });
                }
            });
        }
        if (dom["btn-wine-log-reload"]) {
            dom["btn-wine-log-reload"].addEventListener("click", () => {
                loadWineLog({ quiet: false });
            });
        }
        dom["btn-fco-wine-import"].addEventListener("click", () => {
            openConfirmModal(
                "Import Garena Metadata",
                "Mount lv_game_master safely and import E:\\_garena_pdata (and exported registry keys) into the NAS Wine prefix?",
                "Import Metadata",
                () => {
                    runMutatingAction("Import Garena Metadata", ["fco-wine-import"], (payload) => {
                        showToast(payload.message || "Started metadata import.", "ok");
                    });
                },
                false
            );
        });
        dom["btn-fco-wine-stop-setup"].addEventListener("click", () => {
            const jobModel = state.status ? H.buildJobProgressModel(state.status.active_job, state.status.job_progress) : null;
            if (jobModel && jobModel.active) {
                executeCancelActiveJob(jobModel);
            }
        });
        dom["btn-fco-copy-vnc"].addEventListener("click", async () => {
            const txt = state.fcoSshTunnelText || "";
            if (!txt) {
                return;
            }
            try {
                await navigator.clipboard.writeText(txt);
                showToast("Copied SSH VNC tunnel command to clipboard.", "ok");
            } catch (_err) {
                showToast(txt, "info");
            }
        });
        dom["btn-fco-live-refresh"].addEventListener("click", () => {
            loadFcoLiveFrame({ quiet: false });
        });
        dom["fco-live-auto-toggle"].addEventListener("change", () => {
            if (dom["fco-live-auto-toggle"].checked) {
                loadFcoLiveFrame({ quiet: true });
            } else {
                stopFcoLivePreviewTimer();
            }
        });

        // Windows VM Tab actions & logs
        if (dom["vm-allow-legacy-update"]) {
            dom["vm-allow-legacy-update"].addEventListener("change", () => {
                const enabled = dom["vm-allow-legacy-update"].checked;
                runMutatingAction(
                    "Update Legacy Windows VM Setting",
                    ["set-legacy-vm-update", "--enabled", enabled ? "true" : "false"],
                    (payload) => {
                        showToast(payload.message || "Updated legacy Windows VM setting.", "ok");
                    }
                );
            });
        }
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
                fcoBackend: "vm",
                dryRun: false,
                noFstrim: false,
                cloneMode: state.refreshClonesAfterOp ? "refresh" : "skip",
            });
        });
        dom["btn-vm-dry-run"].addEventListener("click", () => {
            triggerForceUpdate({
                phases: ["fco"],
                fcoBackend: "vm",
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
                renderModifyModalBranches({ forceCustom: true });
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
                renderDirectInstallBranches({ forceCustom: true });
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
            let bizList;
            try {
                bizList = H.parseHoyoBizList(dom["hoyo-direct-biz"].value);
            } catch (err) {
                showToast(err.message, "error");
                return;
            }
            const byBiz = new Map();
            for (const g of (state.hoyoGames || [])) {
                byBiz.set(String(g.biz || "").toLowerCase(), g);
                if (g.short_id) {
                    byBiz.set(String(g.short_id).toLowerCase(), g);
                }
            }
            const matched = bizList.map((b) => byBiz.get(b.toLowerCase()) || null);
            const resolvedIds = bizList.map((b, idx) => (matched[idx] ? matched[idx].biz : b));
            const anyVoice = bizList.some((b, idx) => (
                matched[idx] ? Boolean(matched[idx].supports_voice_packs) : !b.toLowerCase().startsWith("bh3")
            ));
            if (resolvedIds.length === 1) {
                const m = matched[0];
                openHoyoInstallModal({
                    biz: resolvedIds[0],
                    name: m ? m.name : resolvedIds[0],
                    supportsVoicePacks: anyVoice,
                    installed: Boolean(m && m.installed),
                    existingLangs: m ? (m.audio_langs || []) : [],
                });
            } else {
                openHoyoInstallModal({
                    bizList: resolvedIds,
                    name: `${resolvedIds.length} HoYoPlay games`,
                    supportsVoicePacks: anyVoice,
                    installed: false,
                    existingLangs: [],
                });
            }
        });

        // Batch selection controls — Steam Installed
        dom["steam-installed-select-all"].addEventListener("change", () => {
            const checked = dom["steam-installed-select-all"].checked;
            for (const app of (state.steamGames || [])) {
                const id = String(app.appid);
                if (!id || id === "228980") {
                    continue;
                }
                if (checked) {
                    state.steamInstalledSelected.add(id);
                } else {
                    state.steamInstalledSelected.delete(id);
                }
            }
            if (state.status) {
                renderTabSteam(state.status);
            }
        });
        dom["btn-steam-installed-batch-validate"].addEventListener("click", () => {
            const ids = Array.from(state.steamInstalledSelected);
            if (!ids.length) {
                return;
            }
            confirmInstallSteam(ids.join(","), "public", true, `${ids.length} Steam games`, "", "");
        });
        dom["btn-steam-installed-batch-uninstall"].addEventListener("click", confirmBatchUninstallSteam);
        dom["btn-steam-installed-batch-combined"].addEventListener("click", openCombinedBatchModal);
        dom["btn-steam-installed-batch-clear"].addEventListener("click", () => {
            state.steamInstalledSelected.clear();
            if (state.status) {
                renderTabSteam(state.status);
            }
        });

        // Batch selection controls — Steam Browse
        dom["steam-browse-select-all"].addEventListener("change", () => {
            const checked = dom["steam-browse-select-all"].checked;
            for (const item of (state.steamBrowseItems || [])) {
                const id = String(item.appid);
                if (!id) {
                    continue;
                }
                if (checked) {
                    state.steamBrowseSelected.set(id, { appid: id, name: item.name || `App ${id}` });
                } else {
                    state.steamBrowseSelected.delete(id);
                }
            }
            if (state.status) {
                renderTabSteam(state.status);
            }
        });
        dom["btn-steam-browse-batch-install"].addEventListener("click", () => {
            const ids = Array.from(state.steamBrowseSelected.keys());
            if (!ids.length) {
                return;
            }
            confirmInstallSteam(ids.join(","), "public", false, `${ids.length} Steam games`, "", "");
        });
        dom["btn-steam-browse-batch-combined"].addEventListener("click", openCombinedBatchModal);
        dom["btn-steam-browse-batch-clear"].addEventListener("click", () => {
            state.steamBrowseSelected.clear();
            if (state.status) {
                renderTabSteam(state.status);
            }
        });

        // Batch selection controls — HoYoPlay
        dom["hoyo-select-all"].addEventListener("change", () => {
            const checked = dom["hoyo-select-all"].checked;
            for (const g of (state.hoyoGames || [])) {
                const biz = String(g.biz || "");
                if (!biz) {
                    continue;
                }
                if (checked) {
                    state.hoyoSelected.add(biz);
                } else {
                    state.hoyoSelected.delete(biz);
                }
            }
            if (state.status) {
                renderTabHoyo(state.status);
            }
        });
        dom["btn-hoyo-batch-install"].addEventListener("click", () => {
            const selected = (state.hoyoGames || []).filter((g) => state.hoyoSelected.has(String(g.biz || "")));
            if (!selected.length) {
                return;
            }
            const bizList = selected.map((g) => g.biz);
            const anyVoice = selected.some((g) => Boolean(g.supports_voice_packs));
            openHoyoInstallModal({
                bizList,
                name: bizList.length === 1 ? (selected[0].name || bizList[0]) : `${bizList.length} HoYoPlay games`,
                supportsVoicePacks: anyVoice,
                installed: bizList.length === 1 && Boolean(selected[0].installed),
                existingLangs: bizList.length === 1 ? (selected[0].audio_langs || []) : [],
            });
        });
        dom["btn-hoyo-batch-uninstall"].addEventListener("click", confirmBatchUninstallHoyo);
        dom["btn-hoyo-batch-combined"].addEventListener("click", openCombinedBatchModal);
        dom["btn-hoyo-batch-clear"].addEventListener("click", () => {
            state.hoyoSelected.clear();
            if (state.status) {
                renderTabHoyo(state.status);
            }
        });

        // Combined batch modal
        dom["btn-batch-games-cancel"].addEventListener("click", closeCombinedBatchModal);
        dom["btn-batch-games-ok"].addEventListener("click", submitCombinedBatchModal);
        dom["batch-games-modal"].addEventListener("click", (ev) => {
            if (ev.target === dom["batch-games-modal"]) {
                closeCombinedBatchModal();
            }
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
                phases: ["hoyo", "agl", "steam", "garena"],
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
            state.cloneChangesReportErrors = Object.create(null);
            state.cloneWhitelistLoaded = false;
            state.winRedirectsLoaded = false;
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
        if (dom["btn-win-redirect-add"]) {
            dom["btn-win-redirect-add"].addEventListener("click", () => {
                addWinRedirectEntry();
            });
        }
        if (dom["btn-win-redirects-save"]) {
            dom["btn-win-redirects-save"].addEventListener("click", () => {
                saveWinRedirects();
            });
        }
        if (dom["btn-win-redirects-reset"]) {
            dom["btn-win-redirects-reset"].addEventListener("click", () => {
                resetWinRedirects();
            });
        }
        if (dom["btn-win-script-master"]) {
            dom["btn-win-script-master"].addEventListener("click", () => {
                loadWinRedirectScript("master");
            });
        }
        if (dom["btn-win-script-client"]) {
            dom["btn-win-script-client"].addEventListener("click", () => {
                loadWinRedirectScript("client");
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
        if (dom["btn-install-queue-start"]) {
            dom["btn-install-queue-start"].addEventListener("click", () => {
                startInstallQueue({ quiet: false, auto: false });
            });
        }
        if (dom["btn-install-queue-clear-finished"]) {
            dom["btn-install-queue-clear-finished"].addEventListener("click", () => {
                clearInstallQueue("finished");
            });
        }
        if (dom["btn-install-queue-clear-pending"]) {
            dom["btn-install-queue-clear-pending"].addEventListener("click", () => {
                clearInstallQueue("pending");
            });
        }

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
                const reqId = ++state.logReqId;
                try {
                    const data = await runApi(["read-log", "--name", name, "--tail", "400"], {
                        requireAdmin: false,
                    });
                    if (reqId !== state.logReqId) {
                        return;
                    }
                    dom["log-output"].textContent = data.content || "(empty log file)";
                    dom["log-meta-text"].textContent =
                        `${data.name} · ${data.lines} line(s)${data.truncated ? " (showing tail)" : ""}`;
                } catch (err) {
                    if (reqId !== state.logReqId) {
                        return;
                    }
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

        // Garena GPipe tab controls
        dom["btn-garena-check-live"].addEventListener("click", () => {
            loadGarenaLiveStatus({ quiet: false });
        });
        dom["btn-garena-scan"].addEventListener("click", () => {
            scanGarenaNas({ savePath: false });
        });
        dom["btn-garena-scan-path"].addEventListener("click", () => {
            scanGarenaNas({ savePath: true });
        });
        dom["btn-garena-save-path"].addEventListener("click", () => {
            saveGarenaPath();
        });
        dom["garena-subdir-input"].addEventListener("input", () => {
            state.garenaSubdirDirty = true;
            try {
                const norm = H.validateRelativeSubdir(dom["garena-subdir-input"].value);
                dom["garena-path-msg"].textContent = `Target folder on NAS master drive: ${norm}`;
                dom["garena-path-msg"].className = "helper-text";
            } catch (err) {
                dom["garena-path-msg"].textContent = err.message;
                dom["garena-path-msg"].className = "validation-msg is-error";
            }
        });
        dom["btn-garena-primary"].addEventListener("click", () => {
            launchGarenaAction("primary");
        });
        dom["btn-garena-install-update"].addEventListener("click", () => {
            launchGarenaAction("primary");
        });
        dom["btn-garena-verify"].addEventListener("click", () => {
            launchGarenaAction("verify");
        });
        dom["btn-garena-repair"].addEventListener("click", () => {
            launchGarenaAction("repair");
        });
        dom["btn-garena-job-cancel"].addEventListener("click", () => {
            const st = state.status || {};
            confirmCancelActiveJob(H.buildJobProgressModel(st.active_job, st.job_progress));
        });

        // Garena schedule controls
        dom["garena-sched-mode"].addEventListener("change", () => {
            state.garenaSchedMode = dom["garena-sched-mode"].value;
            state.scheduleDirty.garena = true;
            if (state.status) {
                renderGarenaScheduleCard(state.status);
            }
        });
        dom["garena-sched-interval"].addEventListener("input", () => {
            state.scheduleDirty.garena = true;
            if (state.status) {
                renderGarenaScheduleCard(state.status);
            }
        });
        dom["garena-sched-times"].addEventListener("input", () => {
            state.scheduleDirty.garena = true;
            if (state.status) {
                renderGarenaScheduleCard(state.status);
            }
        });
        for (const presetBtn of document.querySelectorAll("[data-garena-interval-preset]")) {
            presetBtn.addEventListener("click", () => {
                dom["garena-sched-mode"].value = "interval";
                dom["garena-sched-interval"].value = presetBtn.getAttribute("data-garena-interval-preset") || "30";
                state.scheduleDirty.garena = true;
                if (state.status) {
                    renderGarenaScheduleCard(state.status);
                }
            });
        }
        dom["btn-garena-sched-save"].addEventListener("click", () => {
            handleSaveSchedule("garena", "save");
        });
        dom["btn-garena-sched-install"].addEventListener("click", () => {
            handleSaveSchedule("garena", "install");
        });
        dom["btn-garena-sched-toggle"].addEventListener("click", () => {
            handleSaveSchedule("garena", dom["btn-garena-sched-toggle"].dataset.action || "enable");
        });
        dom["btn-garena-sched-reset"].addEventListener("click", () => {
            state.scheduleDirty.garena = false;
            syncGarenaScheduleFormFromStatus();
            if (state.status) {
                renderGarenaScheduleCard(state.status);
            }
        });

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
        if (dom["chk-clones-boot-autostart"]) {
            dom["chk-clones-boot-autostart"].addEventListener("change", handleCloneBootAutostartToggle);
        }
        dom["btn-clones-add"].addEventListener("click", () => {
            openAddCloneModal("");
        });
        dom["btn-add-clone-cancel"].addEventListener("click", closeAddCloneModal);
        dom["btn-add-clone-ok"].addEventListener("click", submitAddClone);
        dom["add-clone-lv"].addEventListener("input", syncAddCloneAutoFields);
        dom["add-clone-iqn"].addEventListener("input", () => {
            state.addCloneCustomIqn = true;
        });
        dom["add-clone-backstore"].addEventListener("input", () => {
            state.addCloneCustomBackstore = true;
        });
        dom["add-clone-initiators"].addEventListener("input", () => {
            state.addCloneCustomInitiator = true;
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
        if (dom["btn-master-edit-initiator"]) {
            dom["btn-master-edit-initiator"].addEventListener("click", openEditMasterInitiatorModal);
        }
        if (dom["edit-master-acl-mode"]) {
            dom["edit-master-acl-mode"].addEventListener("change", () => {
                dom["edit-master-initiators-row"].hidden = dom["edit-master-acl-mode"].value !== "static";
            });
        }
        if (dom["btn-edit-master-init-cancel"]) {
            dom["btn-edit-master-init-cancel"].addEventListener("click", closeEditMasterInitiatorModal);
        }
        if (dom["btn-edit-master-init-ok"]) {
            dom["btn-edit-master-init-ok"].addEventListener("click", submitEditMasterInitiator);
        }
        if (dom["edit-clone-init-acl-mode"]) {
            dom["edit-clone-init-acl-mode"].addEventListener("change", () => {
                dom["edit-clone-init-initiators-row"].hidden =
                    dom["edit-clone-init-acl-mode"].value !== "static";
            });
        }
        if (dom["btn-edit-clone-init-cancel"]) {
            dom["btn-edit-clone-init-cancel"].addEventListener("click", closeEditCloneInitiatorModal);
        }
        if (dom["btn-edit-clone-init-ok"]) {
            dom["btn-edit-clone-init-ok"].addEventListener("click", submitEditCloneInitiator);
        }
        if (dom["btn-master-setup-iscsi"]) {
            dom["btn-master-setup-iscsi"].addEventListener("click", openProvisionMasterModal);
        }
        dom["provision-master-acl-mode"].addEventListener("change", () => {
            dom["provision-master-initiators-row"].hidden = dom["provision-master-acl-mode"].value !== "static";
        });
        dom["btn-provision-master-cancel"].addEventListener("click", closeProvisionMasterModal);
        dom["btn-provision-master-ok"].addEventListener("click", submitProvisionMaster);

        if (dom["btn-steam-open-staging"]) {
            dom["btn-steam-open-staging"].addEventListener("click", () => {
                if (!state.storageLoadedOnce) {
                    loadStorageStatus({ quiet: true }).then(() => openStorageStagingModal({}));
                } else {
                    openStorageStagingModal({});
                }
            });
        }
        dom["btn-edit-iqn-cancel"].addEventListener("click", closeEditIqnModal);
        dom["btn-edit-iqn-ok"].addEventListener("click", submitEditIqn);
        dom["edit-iqn-old"].addEventListener("change", () => {
            dom["edit-iqn-new"].value = dom["edit-iqn-old"].value;
        });

        // Storage & Disks tab bindings
        dom["btn-storage-reload"].addEventListener("click", () => {
            loadStorageStatus({ quiet: false });
            loadStorageHealth({ quiet: true, force: false });
        });
        for (const pathInputId of [
            "storage-cfg-backend",
            "storage-cfg-zfs-pool",
            "storage-cfg-zfs-parent",
            "storage-cfg-zfs-max-pct",
            "storage-cfg-zfs-snap-keep",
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
            if (!dom[pathInputId]) continue;
            const evName = dom[pathInputId].tagName === "SELECT" ? "change" : "input";
            dom[pathInputId].addEventListener(evName, () => {
                state.storagePathsDirty = true;
                dom["storage-paths-dirty-badge"].hidden = false;
                dom["btn-storage-paths-reset"].disabled = false;
                if (pathInputId === "storage-cfg-backend") {
                    syncStoragePathsBackendFields();
                }
            });
        }
        dom["btn-storage-paths-save"].addEventListener("click", handleSaveStoragePaths);
        dom["btn-storage-paths-reset"].addEventListener("click", syncStoragePathsForm);

        dom["btn-storage-open-format"].addEventListener("click", () => {
            openStorageFormatModal("", "gpt-ntfs");
        });
        dom["storage-fmt-device"].addEventListener("change", () => {
            if (dom["storage-fmt-cluster"]) {
                dom["storage-fmt-cluster"].value = (dom["storage-fmt-device"].value || "").startsWith("/dev/zvol/")
                    ? "65536"
                    : "";
            }
            syncStorageFormatModalState();
        });
        dom["storage-fmt-scheme"].addEventListener("change", syncStorageFormatModalState);
        dom["storage-fmt-confirm"].addEventListener("input", syncStorageFormatModalState);
        dom["btn-storage-fmt-preview"].addEventListener("click", () => {
            runStorageFormat(true);
        });
        dom["btn-storage-fmt-ok"].addEventListener("click", () => {
            runStorageFormat(false);
        });
        dom["btn-storage-fmt-cancel"].addEventListener("click", closeStorageFormatModal);

        dom["btn-storage-open-raid-wizard"].addEventListener("click", openStorageRaidWizardModal);
        dom["storage-rw-mode"].addEventListener("change", () => {
            populateStorageRaidWizardDevices();
            syncStorageRaidWizardState();
        });
        dom["storage-rw-vg-existing"].addEventListener("change", () => {
            populateStorageRaidWizardDevices();
            syncStorageRaidWizardState();
        });
        dom["storage-rw-raid-type"].addEventListener("change", syncStorageRaidWizardState);
        dom["storage-rw-layout"].addEventListener("change", syncStorageRaidWizardState);
        dom["storage-rw-fs"].addEventListener("change", syncStorageRaidWizardState);
        dom["storage-rw-mirrors"].addEventListener("input", syncStorageRaidWizardState);
        dom["storage-rw-pool-size"].addEventListener("input", syncStorageRaidWizardState);
        dom["storage-rw-meta-size"].addEventListener("input", syncStorageRaidWizardState);
        dom["storage-rw-lv-size"].addEventListener("input", syncStorageRaidWizardState);
        dom["storage-rw-cache-enable"].addEventListener("change", syncStorageRaidWizardState);
        dom["storage-rw-cache-dev"].addEventListener("change", () => {
            const opt = dom["storage-rw-cache-dev"].selectedOptions[0];
            dom["storage-rw-cache-wipe"].checked = Boolean(opt && opt.dataset.hasFs === "1");
        });
        dom["storage-rw-staging-enable"].addEventListener("change", syncStorageRaidWizardState);
        dom["storage-rw-staging-source"].addEventListener("change", syncStorageRaidWizardState);
        dom["storage-rw-staging-size"].addEventListener("input", syncStorageRaidWizardState);
        dom["btn-storage-rw-preview"].addEventListener("click", () => {
            runStorageRaidWizard(true);
        });
        dom["btn-storage-rw-ok"].addEventListener("click", () => {
            runStorageRaidWizard(false);
        });
        dom["btn-storage-rw-cancel"].addEventListener("click", closeStorageRaidWizardModal);

        dom["storage-vg-del-confirm"].addEventListener("input", syncStorageVgDeleteState);
        dom["btn-storage-vg-del-preview"].addEventListener("click", () => {
            runStorageVgDelete(true);
        });
        dom["btn-storage-vg-del-ok"].addEventListener("click", () => {
            runStorageVgDelete(false);
        });
        dom["btn-storage-vg-del-cancel"].addEventListener("click", closeStorageVgDeleteModal);

        dom["storage-lv-del-confirm"].addEventListener("input", syncStorageLvDeleteState);
        dom["storage-lv-del-force-configured"].addEventListener("change", syncStorageLvDeleteState);
        dom["btn-storage-lv-del-preview"].addEventListener("click", () => {
            runStorageLvDelete(true);
        });
        dom["btn-storage-lv-del-ok"].addEventListener("click", () => {
            runStorageLvDelete(false);
        });
        dom["btn-storage-lv-del-cancel"].addEventListener("click", closeStorageLvDeleteModal);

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
        dom["storage-cache-fast-dev"].addEventListener("change", () => {
            const opt = dom["storage-cache-fast-dev"].selectedOptions[0];
            dom["storage-cache-wipe"].checked = Boolean(opt && opt.dataset.hasFs === "1");
        });
        dom["storage-cache-type"].addEventListener("change", syncStorageCacheModalState);
        dom["storage-cache-mode"].addEventListener("change", syncStorageCacheModalState);
        for (const presetBtn of document.querySelectorAll(".js-cache-size-preset")) {
            presetBtn.addEventListener("click", () => {
                dom["storage-cache-size"].value = presetBtn.dataset.size || "100%PVS";
            });
        }
        dom["btn-storage-cache-preview"].addEventListener("click", () => {
            runStorageCacheAttach(true);
        });
        dom["btn-storage-cache-ok"].addEventListener("click", () => {
            runStorageCacheAttach(false);
        });
        dom["btn-storage-cache-cancel"].addEventListener("click", closeStorageCacheModal);

        dom["storage-cache-tune-mode"].addEventListener("change", syncStorageCacheTuneModalState);
        dom["storage-cache-tune-mig"].addEventListener("input", syncStorageCacheTuneModalState);
        for (const presetBtn of document.querySelectorAll(".js-cache-tune-mig-preset")) {
            presetBtn.addEventListener("click", () => {
                dom["storage-cache-tune-mig"].value = presetBtn.dataset.mig || "";
                syncStorageCacheTuneModalState();
            });
        }
        dom["btn-storage-cache-tune-preview"].addEventListener("click", () => {
            runStorageCacheTune(true);
        });
        dom["btn-storage-cache-tune-ok"].addEventListener("click", () => {
            runStorageCacheTune(false);
        });
        dom["btn-storage-cache-tune-cancel"].addEventListener("click", closeStorageCacheTuneModal);

        dom["btn-storage-mount-open"].addEventListener("click", () => {
            openStorageMountModal("");
        });
        dom["btn-storage-mnt-ok"].addEventListener("click", submitStorageMount);
        dom["btn-storage-mnt-cancel"].addEventListener("click", closeStorageMountModal);

        dom["btn-storage-open-part-plan"].addEventListener("click", () => {
            openStoragePartPlanModal("");
        });
        dom["storage-pp-device"].addEventListener("change", syncStoragePartPlanState);
        dom["storage-pp-table"].addEventListener("change", syncStoragePartPlanState);
        dom["storage-pp-confirm"].addEventListener("input", syncStoragePartPlanState);
        dom["btn-storage-pp-preset-lvm"].addEventListener("click", () => applyStoragePartPlanPreset("lvm"));
        dom["btn-storage-pp-preset-split"].addEventListener("click", () => applyStoragePartPlanPreset("split"));
        dom["btn-storage-pp-preset-ssd"].addEventListener("click", () => applyStoragePartPlanPreset("ssd"));
        dom["btn-storage-pp-add-row"].addEventListener("click", () => {
            state.partPlanRows.push({ role: "ext4", size: "100G", label: "" });
            renderStoragePartPlanRows();
            syncStoragePartPlanState();
        });
        dom["btn-storage-pp-preview"].addEventListener("click", () => runStoragePartPlan(true));
        dom["btn-storage-pp-ok"].addEventListener("click", () => runStoragePartPlan(false));
        dom["btn-storage-pp-cancel"].addEventListener("click", closeStoragePartPlanModal);

        dom["storage-pa-device"].addEventListener("change", syncStoragePartAddSummary);
        dom["btn-storage-pa-preview"].addEventListener("click", () => runStoragePartAdd(true));
        dom["btn-storage-pa-ok"].addEventListener("click", () => runStoragePartAdd(false));
        dom["btn-storage-pa-cancel"].addEventListener("click", closeStoragePartAddModal);

        dom["btn-storage-setup-staging"].addEventListener("click", () => openStorageStagingModal({}));
        dom["storage-stg-vg"].addEventListener("change", renderStorageStagingPvCheckboxes);
        dom["storage-stg-source"].addEventListener("change", syncStorageStagingState);
        dom["btn-storage-stg-preview"].addEventListener("click", () => runStorageStagingSetup(true));
        dom["btn-storage-stg-ok"].addEventListener("click", () => runStorageStagingSetup(false));
        dom["btn-storage-stg-cancel"].addEventListener("click", closeStorageStagingModal);

        dom["btn-storage-setup-mode-enter"].addEventListener("click", () => {
            openStorageSetupModeModal("enter");
        });
        dom["btn-storage-setup-mode-exit"].addEventListener("click", () => {
            openStorageSetupModeModal("exit");
        });
        dom["btn-storage-sm-preview"].addEventListener("click", () => runStorageSetupMode(true));
        dom["btn-storage-sm-ok"].addEventListener("click", () => runStorageSetupMode(false));
        dom["btn-storage-sm-cancel"].addEventListener("click", closeStorageSetupModeModal);

        if (dom["btn-storage-toggle-hidden"]) {
            dom["btn-storage-toggle-hidden"].addEventListener("click", () => {
                state.storageShowHidden = !state.storageShowHidden;
                if (state.status) {
                    renderTabStorage(state.status);
                } else {
                    applyStorageBackendVisibility("lvm");
                }
            });
        }
        if (dom["btn-storage-open-tour"]) {
            dom["btn-storage-open-tour"].addEventListener("click", () => {
                switchTab("dashboard", true);
                if (window.NasDashboardUi && typeof window.NasDashboardUi.openTour === "function") {
                    window.NasDashboardUi.openTour(1);
                }
            });
        }
        if (dom["btn-storage-disks-open-zfs-pool"]) {
            dom["btn-storage-disks-open-zfs-pool"].addEventListener("click", () => {
                if (window.NasZfsUi && typeof window.NasZfsUi.openPoolModal === "function") {
                    window.NasZfsUi.openPoolModal();
                }
            });
        }
        dom["btn-storage-open-create-raid"].addEventListener("click", () => {
            openStorageCreateRaidModal("", []);
        });
        if (dom["btn-storage-health-refresh"]) {
            dom["btn-storage-health-refresh"].addEventListener("click", () => {
                loadStorageHealth({ quiet: false, force: true });
            });
        }
        if (dom["btn-storage-io-toggle"]) {
            dom["btn-storage-io-toggle"].addEventListener("click", () => {
                toggleStorageIoPause();
            });
        }
        if (dom["btn-clones-io-pause"]) {
            dom["btn-clones-io-pause"].addEventListener("click", () => {
                toggleCloneIoPause();
            });
        }
        if (dom["storage-io-vg-select"]) {
            dom["storage-io-vg-select"].addEventListener("change", () => {
                const chosen = dom["storage-io-vg-select"].value || "";
                state.storageIoVgFilter = chosen;
                state.storageIoUserChoseAll = chosen === "";
                if (!state.storageIoPaused && (state.activeTab === "storage" || state.activeTab === "dashboard")) {
                    startStorageIoStream();
                }
            });
        }
        dom["btn-storage-md-create-open"].addEventListener("click", () => {
            openStorageCreateRaidModal("mdraid", []);
        });
        dom["storage-cr-backend"].addEventListener("change", () => {
            populateStorageCreateRaidDevices();
            syncStorageCreateRaidState();
        });
        dom["storage-cr-level"].addEventListener("change", syncStorageCreateRaidState);
        dom["storage-cr-md-upper"].addEventListener("change", syncStorageCreateRaidState);
        dom["storage-cr-lvm-layout"].addEventListener("change", syncStorageCreateRaidState);
        dom["storage-cr-fs"].addEventListener("change", syncStorageCreateRaidState);
        dom["btn-storage-cr-preview"].addEventListener("click", () => runStorageCreateRaid(true));
        dom["btn-storage-cr-ok"].addEventListener("click", () => runStorageCreateRaid(false));
        dom["btn-storage-cr-cancel"].addEventListener("click", closeStorageCreateRaidModal);

        dom["storage-mdm-action"].addEventListener("change", syncStorageMdManageState);
        dom["storage-mdm-member"].addEventListener("change", () => {
            const opt = dom["storage-mdm-member"].selectedOptions[0];
            dom["storage-mdm-wipe"].checked = Boolean(opt && opt.dataset.hasParts === "1");
        });
        dom["btn-storage-mdm-preview"].addEventListener("click", () => runStorageMdManage(true));
        dom["btn-storage-mdm-ok"].addEventListener("click", () => runStorageMdManage(false));
        dom["btn-storage-mdm-cancel"].addEventListener("click", closeStorageMdManageModal);

        dom["storage-mdd-confirm"].addEventListener("input", syncStorageMdDeleteState);
        dom["btn-storage-mdd-preview"].addEventListener("click", () => runStorageMdDelete(true));
        dom["btn-storage-mdd-ok"].addEventListener("click", () => runStorageMdDelete(false));
        dom["btn-storage-mdd-cancel"].addEventListener("click", closeStorageMdDeleteModal);

        dom["storage-dpt-confirm"].addEventListener("input", syncStorageDelPtableState);
        dom["btn-storage-dpt-preview"].addEventListener("click", () => runStorageDelPtable(true));
        dom["btn-storage-dpt-ok"].addEventListener("click", () => runStorageDelPtable(false));
        dom["btn-storage-dpt-cancel"].addEventListener("click", closeStorageDelPtableModal);

        for (const [modalId, closeFn] of [
            ["add-clone-modal", closeAddCloneModal],
            ["remove-clone-modal", closeRemoveCloneModal],
            ["edit-iqn-modal", closeEditIqnModal],
            ["edit-master-initiator-modal", closeEditMasterInitiatorModal],
            ["edit-clone-initiator-modal", closeEditCloneInitiatorModal],
            ["provision-master-modal", closeProvisionMasterModal],
            ["storage-format-modal", closeStorageFormatModal],
            ["storage-vg-modal", closeStorageVgModal],
            ["storage-lv-modal", closeStorageLvModal],
            ["storage-cache-modal", closeStorageCacheModal],
            ["storage-mount-modal", closeStorageMountModal],
            ["storage-raid-wizard-modal", closeStorageRaidWizardModal],
            ["storage-vg-delete-modal", closeStorageVgDeleteModal],
            ["storage-lv-delete-modal", closeStorageLvDeleteModal],
            ["storage-part-plan-modal", closeStoragePartPlanModal],
            ["storage-part-add-modal", closeStoragePartAddModal],
            ["storage-staging-modal", closeStorageStagingModal],
            ["storage-create-raid-modal", closeStorageCreateRaidModal],
            ["storage-md-manage-modal", closeStorageMdManageModal],
            ["storage-md-delete-modal", closeStorageMdDeleteModal],
            ["storage-del-ptable-modal", closeStorageDelPtableModal],
            ["storage-setup-mode-modal", closeStorageSetupModeModal],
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
                } else if (!dom["edit-master-initiator-modal"].hidden) {
                    closeEditMasterInitiatorModal();
                } else if (!dom["edit-clone-initiator-modal"].hidden) {
                    closeEditCloneInitiatorModal();
                } else if (!dom["provision-master-modal"].hidden) {
                    closeProvisionMasterModal();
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
                } else if (!dom["storage-raid-wizard-modal"].hidden) {
                    closeStorageRaidWizardModal();
                } else if (!dom["storage-vg-delete-modal"].hidden) {
                    closeStorageVgDeleteModal();
                } else if (!dom["storage-lv-delete-modal"].hidden) {
                    closeStorageLvDeleteModal();
                } else if (!dom["storage-part-plan-modal"].hidden) {
                    closeStoragePartPlanModal();
                } else if (!dom["storage-part-add-modal"].hidden) {
                    closeStoragePartAddModal();
                } else if (!dom["storage-staging-modal"].hidden) {
                    closeStorageStagingModal();
                } else if (!dom["storage-create-raid-modal"].hidden) {
                    closeStorageCreateRaidModal();
                } else if (!dom["storage-md-manage-modal"].hidden) {
                    closeStorageMdManageModal();
                } else if (!dom["storage-md-delete-modal"].hidden) {
                    closeStorageMdDeleteModal();
                } else if (!dom["storage-del-ptable-modal"].hidden) {
                    closeStorageDelPtableModal();
                } else if (!dom["storage-setup-mode-modal"].hidden) {
                    closeStorageSetupModeModal();
                } else if (!dom["storage-cache-tune-modal"].hidden) {
                    closeStorageCacheTuneModal();
                } else if (window.NasZfsUi && window.NasZfsUi.closeAllModals()) {
                    // Closed an OpenZFS modal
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
                stopStorageIoStream();
                stopCloneIoStream();
                stopJournalStream();
            } else {
                refreshStatus({ quiet: true });
                if ((state.activeTab === "storage" || state.activeTab === "dashboard") && !state.storageIoPaused) {
                    startStorageIoStream();
                }
                if ((state.activeTab === "dashboard" || state.activeTab === "clones") && !state.cloneIoPaused) {
                    startCloneIoStream();
                }
                if (state.activeTab === "updates") {
                    syncActiveLogFollowState();
                }
            }
        });
        window.addEventListener("beforeunload", () => {
            stopJournalStream();
            stopStorageIoStream();
            stopCloneIoStream();
            revokeAllPreparedFcoRecs();
            if (state.aiPullProc) {
                try {
                    state.aiPullProc.close("terminated");
                } catch (_err) {
                    // ignore
                }
                state.aiPullProc = null;
            }
        });
    }

    // -----------------------------------------------------------------------
    // Bootstrap
    // -----------------------------------------------------------------------

    function setupFloatingTooltips() {
        const tipEl = dom["floating-tooltip"];
        if (!tipEl) {
            return;
        }
        let activeAnchor = null;

        function hideTip() {
            activeAnchor = null;
            tipEl.hidden = true;
            tipEl.replaceChildren();
        }

        function setTipContent(text) {
            const raw = String(text || "").trim();
            const splitIdx = raw.indexOf("\n\n");
            if (splitIdx > 0) {
                const titleStr = raw.slice(0, splitIdx).trim();
                const bodyStr = raw.slice(splitIdx + 2).trim();
                const titleDiv = document.createElement("div");
                titleDiv.className = "tip-title";
                titleDiv.textContent = titleStr;
                const bodyDiv = document.createElement("div");
                bodyDiv.className = "tip-body";
                bodyDiv.textContent = bodyStr;
                tipEl.replaceChildren(titleDiv, bodyDiv);
            } else {
                const bodyDiv = document.createElement("div");
                bodyDiv.className = "tip-body";
                bodyDiv.textContent = raw;
                tipEl.replaceChildren(bodyDiv);
            }
        }

        function showTip(anchor) {
            const text = anchor && anchor.dataset ? anchor.dataset.tip : "";
            if (!text) {
                hideTip();
                return;
            }
            activeAnchor = anchor;
            setTipContent(text);
            tipEl.hidden = false;

            const rect = anchor.getBoundingClientRect();
            const tipRect = tipEl.getBoundingClientRect();
            const margin = 10;
            const parentMenu = anchor.closest ? anchor.closest(".row-action-menu") : null;
            let top;
            let left;

            if (parentMenu) {
                const menuRect = parentMenu.getBoundingClientRect();
                // Place tooltip cleanly beside the open action menu so it never obscures sibling menu items.
                left = menuRect.left - tipRect.width - margin;
                if (left < margin) {
                    left = menuRect.right + margin;
                }
                const maxLeft = window.innerWidth - tipRect.width - margin;
                if (left > maxLeft) {
                    left = Math.max(margin, maxLeft);
                }
                top = rect.top + (rect.height - tipRect.height) / 2;
                const maxTop = window.innerHeight - tipRect.height - margin;
                if (top > maxTop) {
                    top = maxTop;
                }
                if (top < margin) {
                    top = margin;
                }
            } else {
                top = rect.top - tipRect.height - margin;
                if (top < margin) {
                    top = rect.bottom + margin;
                }
                const maxTop = window.innerHeight - tipRect.height - margin;
                if (top > maxTop) {
                    top = Math.max(margin, maxTop);
                }
                left = rect.left + (rect.width - tipRect.width) / 2;
                const maxLeft = window.innerWidth - tipRect.width - margin;
                if (left > maxLeft) {
                    left = maxLeft;
                }
                if (left < margin) {
                    left = margin;
                }
            }
            tipEl.style.top = `${Math.round(top)}px`;
            tipEl.style.left = `${Math.round(left)}px`;
        }

        document.addEventListener("mouseover", (ev) => {
            const target = ev.target && ev.target.closest ? ev.target.closest("[data-tip]") : null;
            if (target) {
                showTip(target);
            } else if (activeAnchor) {
                hideTip();
            }
        });
        document.addEventListener("mouseout", (ev) => {
            if (!activeAnchor) {
                return;
            }
            const rel = ev.relatedTarget;
            if (!rel || !rel.closest || rel.closest("[data-tip]") !== activeAnchor) {
                hideTip();
            }
        });
        document.addEventListener("focusin", (ev) => {
            const target = ev.target && ev.target.closest ? ev.target.closest("[data-tip]") : null;
            if (target) {
                showTip(target);
            }
        });
        document.addEventListener("focusout", () => {
            hideTip();
        });
        window.addEventListener("scroll", hideTip, true);
        window.addEventListener("resize", hideTip);
        document.addEventListener("keydown", (ev) => {
            if (ev.key === "Escape") {
                hideTip();
            }
        });
    }

    function init() {
        cacheDom();
        setupThemeSync();
        setupRowActionMenu();
        setupFloatingTooltips();
        bindEvents();
        if (window.NasZfsUi && typeof window.NasZfsUi.init === "function") {
            window.NasZfsUi.init({
                state,
                dom,
                runApi,
                showToast,
                setPill,
                createPill,
                createRowActions,
                setValidationMessage,
                hasAdminAccess,
                isJobRunning,
                refreshStatus,
                loadStorageStatus,
                renderTabStorage,
                openStorageFormatModal,
                openConfirmModal,
                collectExistingTargetLabels,
            });
        }
        if (window.NasDashboardUi && typeof window.NasDashboardUi.init === "function") {
            window.NasDashboardUi.init({
                state,
                dom,
                runApi,
                showToast,
                setPill,
                createPill,
                setValidationMessage,
                hasAdminAccess,
                isJobRunning,
                renderAll,
                applyJobProgressBar,
                refreshStatus,
                loadStorageStatus,
                restartStorageIoStream: startStorageIoStream,
                restartCloneIoStream: startCloneIoStream,
                toggleCloneIoPause,
                switchTab,
                openCloneServeModal: openAddCloneModal,
                toggleStorageIoPause,
                triggerForceUpdate,
                confirmForceRefresh,
                confirmCancelActiveJob,
                loadSelectedLogSource,
                openStorageSetupModeModal,
                openStoragePartPlanModal,
            });
        }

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
            if (state.activeTab === "dashboard") {
                onDashboardTabActivated();
            } else if (state.activeTab === "clones") {
                if (!state.cloneIoPaused) {
                    startCloneIoStream();
                }
            } else if (state.activeTab === "steam") {
                onSteamTabActivated();
            } else if (state.activeTab === "hoyo") {
                onHoyoTabActivated();
            } else if (state.activeTab === "agl") {
                onAglTabActivated();
            } else if (state.activeTab === "vm") {
                onVmTabActivated();
            } else if (state.activeTab === "wine") {
                onWineTabActivated();
            } else if (state.activeTab === "updates") {
                refreshLogViewIfNeeded();
            } else if (state.activeTab === "storage") {
                onStorageTabActivated();
            }
        });
    }

    document.addEventListener("DOMContentLoaded", init);
}());
