"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const H = require("./helpers.js");

test("parseScheduleTimes matches nas_common.py semantics", () => {
    assert.deepEqual(H.parseScheduleTimes("04:00,06:00,08:00"), ["04:00", "06:00", "08:00"]);
    assert.deepEqual(H.parseScheduleTimes("8, 4, 6, 4"), ["04:00", "06:00", "08:00"]);
    assert.deepEqual(
        H.parseScheduleTimes("12am, 4AM, 12pm, 6:30pm, 11:05 PM"),
        ["00:00", "04:00", "12:00", "18:30", "23:05"]
    );
    assert.deepEqual(H.parseScheduleTimes("04:00,"), ["04:00"]);

    for (const bad of ["", "   ", ",", "04:00,,06:00", "25:00", "04:60", "0AM", "13PM", "abc", "4:5"]) {
        assert.throws(() => H.parseScheduleTimes(bad), /Invalid|empty/i);
    }
});

test("formatSystemdOnCalendar groups hours by minute", () => {
    assert.deepEqual(
        H.formatSystemdOnCalendar(["04:00", "06:00", "08:00"]),
        ["*-*-* 04,06,08:00:00"]
    );
    assert.deepEqual(
        H.formatSystemdOnCalendar(["04:00", "06:30", "08:00"]),
        ["*-*-* 04,08:00:00", "*-*-* 06:30:00"]
    );
    assert.throws(() => H.formatSystemdOnCalendar([]), /required/i);
});

test("parseIntervalMinutes, formatSystemdIntervalCalendar, and formatIntervalLabel match nas_common.py", () => {
    assert.equal(H.parseIntervalMinutes(10), 10);
    assert.equal(H.parseIntervalMinutes("10"), 10);
    assert.equal(H.parseIntervalMinutes(" 15m "), 15);
    assert.equal(H.parseIntervalMinutes("30min"), 30);
    assert.equal(H.parseIntervalMinutes("1h"), 60);
    assert.equal(H.parseIntervalMinutes("2H"), 120);
    assert.equal(H.parseIntervalMinutes("24h"), 1440);

    for (const bad of ["", "  ", "0", "7", "45", "10s", "-5", "1.5h", "abc", 7, 1.5, true]) {
        assert.throws(() => H.parseIntervalMinutes(bad), /Invalid|Unsupported/i);
    }

    assert.equal(H.formatSystemdIntervalCalendar(5), "*-*-* *:00/05:00");
    assert.equal(H.formatSystemdIntervalCalendar(10), "*-*-* *:00/10:00");
    assert.equal(H.formatSystemdIntervalCalendar(60), "*-*-* 00/01:00:00");
    assert.equal(H.formatSystemdIntervalCalendar(120), "*-*-* 00/02:00:00");
    assert.equal(H.formatSystemdIntervalCalendar(1440), "*-*-* 00:00:00");

    assert.equal(H.formatIntervalLabel(5), "5 min");
    assert.equal(H.formatIntervalLabel(10), "10 min");
    assert.equal(H.formatIntervalLabel(60), "1 h");
    assert.equal(H.formatIntervalLabel(1440), "24 h");
});

test("validateWatcherTiming enforces bounds and clone LV names", () => {
    const ok = H.validateWatcherTiming({
        disconnectDelay: "0",
        pollInterval: "2.5",
        lockRetry: "15",
        watchClones: "lv_game_pc1, lv_game_pc2, lv_game_pc1",
    });
    assert.equal(ok.ok, true);
    assert.deepEqual(ok.errors, []);
    assert.equal(ok.normalized.disconnectDelay, 0);
    assert.equal(ok.normalized.pollInterval, 2.5);
    assert.equal(ok.normalized.lockRetry, 15);
    assert.deepEqual(ok.normalized.watchClones, ["lv_game_pc1", "lv_game_pc2"]);

    const bad = H.validateWatcherTiming({
        disconnectDelay: "-1",
        pollInterval: "0",
        lockRetry: "abc",
        watchClones: "-bad, vg/lv",
    });
    assert.equal(bad.ok, false);
    assert.equal(bad.errors.length, 5);

    const minsOk = H.validateWatcherTiming({
        disconnectDelay: "15",
        disconnectDelayUnit: "min",
        pollInterval: "0.5",
        pollIntervalUnit: "min",
        lockRetry: "1",
        lockRetryUnit: "min",
        watchClones: "lv_game_pc1",
    });
    assert.equal(minsOk.ok, true);
    assert.equal(minsOk.normalized.disconnectDelay, 900);
    assert.equal(minsOk.normalized.pollInterval, 30);
    assert.equal(minsOk.normalized.lockRetry, 60);
});

test("watcher duration formatting and unit conversion cover 5s to 15m and custom values", () => {
    assert.equal(H.formatDurationShort(0), "0s");
    assert.equal(H.formatDurationShort(5), "5s");
    assert.equal(H.formatDurationShort(60), "1m");
    assert.equal(H.formatDurationShort(90), "1m 30s");
    assert.equal(H.formatDurationShort(900), "15m");
    assert.equal(H.formatDurationShort(3665), "1h 1m 5s");
    assert.equal(H.formatDurationShort(-1), "-");

    assert.equal(H.formatDurationWithSeconds(5), "5s");
    assert.equal(H.formatDurationWithSeconds(90), "1m 30s (90s)");
    assert.equal(H.formatDurationWithSeconds(900), "15m (900s)");

    assert.equal(H.convertDurationToSeconds("15", "min"), 900);
    assert.equal(H.convertDurationToSeconds("5", "sec"), 5);
    assert.ok(Number.isNaN(H.convertDurationToSeconds("   ", "sec")));
    assert.throws(() => H.convertDurationToSeconds("5", "hours"), /Unsupported duration unit/i);

    assert.deepEqual(H.splitSecondsForUnitInput(5), { value: "5", unit: "sec" });
    assert.deepEqual(H.splitSecondsForUnitInput(90), { value: "90", unit: "sec" });
    assert.deepEqual(H.splitSecondsForUnitInput(300), { value: "5", unit: "min" });
    assert.deepEqual(H.splitSecondsForUnitInput(900), { value: "15", unit: "min" });

    assert.equal(H.convertDurationInputBetweenUnits("900", "sec", "min"), "15");
    assert.equal(H.convertDurationInputBetweenUnits("15", "min", "sec"), "900");
    assert.equal(H.convertDurationInputBetweenUnits("1.5", "min", "sec"), "90");
    assert.equal(H.convertDurationInputBetweenUnits("", "sec", "min"), "");

    assert.equal(H.clampWatcherSliderSec(0), 5);
    assert.equal(H.clampWatcherSliderSec(300), 300);
    assert.equal(H.clampWatcherSliderSec(1800), 900);
});

test("classifyThinpoolPercent thresholds", () => {
    assert.equal(H.classifyThinpoolPercent(null, 95), "unknown");
    assert.equal(H.classifyThinpoolPercent(47.5, 95), "ok");
    assert.equal(H.classifyThinpoolPercent(80, 95), "warn");
    assert.equal(H.classifyThinpoolPercent(94.9, 95), "warn");
    assert.equal(H.classifyThinpoolPercent(95.0, 95), "danger");
    assert.equal(H.classifyThinpoolPercent(88.0, 85), "danger");
    assert.equal(H.classifyThinpoolPercent(0, null), "ok");
    assert.equal(H.classifyThinpoolPercent(0, ""), "ok");
    assert.equal(H.classifyThinpoolPercent(96, null), "danger");
});

test("formatRelativeTime and formatBytes", () => {
    const base = 1_700_000_000_000;
    assert.equal(H.formatRelativeTime(null, base), "-");
    assert.equal(H.formatRelativeTime(base + 25_000, base), "in < 1m");
    assert.equal(H.formatRelativeTime(base - 25_000, base), "< 1m ago");
    assert.equal(H.formatRelativeTime(base + 195 * 60_000, base), "in 3h 15m");
    assert.equal(H.formatRelativeTime(base - 12 * 60_000, base), "12m ago");
    assert.equal(H.formatRelativeTime(base + 26 * 3_600_000, base), "in 1d 2h");

    assert.equal(H.formatBytes(null), "-");
    assert.equal(H.formatBytes(512), "512 B");
    assert.equal(H.formatBytes(1536), "1.5 KiB");
    assert.equal(H.formatBytes(2 * 1024 * 1024), "2.0 MiB");
});

test("resolveTabFromLocation and formatCockpitError", () => {
    assert.equal(H.resolveTabFromLocation([]), "dashboard");
    assert.equal(H.resolveTabFromLocation(["dashboard"]), "dashboard");
    assert.equal(H.resolveTabFromLocation(["home"]), "dashboard");
    assert.equal(H.resolveTabFromLocation(["clones"]), "clones");
    assert.equal(H.resolveTabFromLocation(["steam"]), "steam");
    assert.equal(H.resolveTabFromLocation(["hoyo"]), "hoyo");
    assert.equal(H.resolveTabFromLocation(["vm"]), "vm");
    assert.equal(H.resolveTabFromLocation(["windows-vm"]), "vm");
    assert.equal(H.resolveTabFromLocation(["wine"]), "wine");
    assert.equal(H.resolveTabFromLocation(["games"]), "steam");
    assert.equal(H.resolveTabFromLocation(["updates"]), "updates");
    assert.equal(H.resolveTabFromLocation(["settings"]), "settings");
    assert.equal(H.resolveTabFromLocation(["unknown"]), "dashboard");
    assert.equal(H.resolveTabFromLocation("#/games"), "steam");
    assert.equal(H.resolveTabFromLocation("#/vm"), "vm");
    assert.equal(H.resolveTabFromLocation("#/wine"), "wine");
    assert.equal(H.resolveTabFromLocation("#/settings"), "settings");

    assert.match(H.formatCockpitError({ problem: "access-denied" }), /Administrative privileges/);
    assert.match(H.formatCockpitError({ problem: "not-found" }), /not found/);
    assert.equal(H.formatCockpitError({ error: "Busy", detail: "Locked" }), "Busy (Locked)");
});

test("parseSteamAppIds, validateSteamBranch, and validateHoyoBiz", () => {
    assert.deepEqual(H.parseSteamAppIds("570, 476580, 570"), ["570", "476580"]);
    assert.deepEqual(H.parseSteamAppIds("730", { single: true, forbidSharedRedist: true }), ["730"]);

    assert.throws(() => H.parseSteamAppIds(""), /at least one/i);
    assert.throws(() => H.parseSteamAppIds("abc"), /Invalid Steam AppID/i);
    assert.throws(() => H.parseSteamAppIds("570,476580", { single: true }), /single/i);
    assert.throws(
        () => H.parseSteamAppIds("228980", { single: true, forbidSharedRedist: true }),
        /228980/
    );

    assert.equal(H.validateSteamBranch(" public "), "public");
    assert.equal(H.validateSteamBranch("beta_1.2"), "beta_1.2");
    assert.throws(() => H.validateSteamBranch(""), /Invalid Steam branch/i);
    assert.throws(() => H.validateSteamBranch("bad branch"), /Invalid Steam branch/i);

    assert.equal(H.validateHoyoBiz(" nap_global "), "nap_global");
    assert.throws(() => H.validateHoyoBiz(""), /Invalid HoYoPlay/i);
    assert.throws(() => H.validateHoyoBiz("nap/global"), /Invalid HoYoPlay/i);
});

test("buildSteamDlcInstallAppIds and validateSteamBrowseOptions", () => {
    // Installed parent requires at least 1 DLC and omits base parent ID
    assert.deepEqual(
        H.buildSteamDlcInstallAppIds("570", ["476580", "476580", "1001"], true),
        ["476580", "1001"]
    );
    assert.throws(
        () => H.buildSteamDlcInstallAppIds("570", [], true),
        /at least one DLC/i
    );

    // Uninstalled parent includes base parent ID first without duplicates
    assert.deepEqual(
        H.buildSteamDlcInstallAppIds("570", ["476580", "570"], false),
        ["570", "476580"]
    );
    assert.deepEqual(
        H.buildSteamDlcInstallAppIds("730", [], false),
        ["730"]
    );
    assert.throws(
        () => H.buildSteamDlcInstallAppIds("570", ["notanid"], false),
        /Invalid Steam DLC AppID/i
    );

    // Browse option validation & clamping
    assert.deepEqual(
        H.validateSteamBrowseOptions({ query: " dota ", count: 99, sort: "reviews", tag: "fps" }),
        { query: "dota", freeOnly: true, sort: "reviews", tag: "fps", start: 0, count: 50 }
    );
    assert.deepEqual(
        H.validateSteamBrowseOptions({ tag: "113", freeOnly: false, start: 25 }),
        { query: "", freeOnly: false, sort: "popular", tag: "113", start: 25, count: 25 }
    );
    assert.throws(() => H.validateSteamBrowseOptions({ sort: "bogus" }), /Invalid Steam browse sort/i);
    assert.throws(() => H.validateSteamBrowseOptions({ tag: "badtag" }), /Invalid Steam genre tag/i);
    assert.throws(() => H.validateSteamBrowseOptions({ start: -1 }), /start offset/i);
    assert.throws(() => H.validateSteamBrowseOptions({ query: "x".repeat(121) }), /120 characters/i);
});

test("buildSteamModifyAppIds combines base app and optional DLCs", () => {
    assert.deepEqual(H.buildSteamModifyAppIds("730", ""), ["730"]);
    assert.deepEqual(H.buildSteamModifyAppIds("730", "   "), ["730"]);
    assert.deepEqual(
        H.buildSteamModifyAppIds("570", "476580, 570, 1001"),
        ["570", "476580", "1001"]
    );
    assert.throws(() => H.buildSteamModifyAppIds("abc", ""), /Invalid Steam AppID/i);
    assert.throws(() => H.buildSteamModifyAppIds("570", "476580,bad"), /Invalid Steam AppID/i);
});

test("filterSteamDlcs filters client-side free vs paid DLCs", () => {
    const sample = [
        { appid: "476580", name: "Vulkan", is_free: true },
        { appid: "1001", name: "Paid Pack", is_free: false },
        { appid: "1002", name: "Unknown Price", is_free: null },
    ];
    assert.deepEqual(
        H.filterSteamDlcs(sample, false).map((d) => d.appid),
        ["476580"]
    );
    assert.deepEqual(
        H.filterSteamDlcs(sample, true).map((d) => d.appid),
        ["476580", "1001", "1002"]
    );
    assert.deepEqual(H.filterSteamDlcs(null, false), []);
});

test("extractPrimarySteamAppId, validateSteamBetaPassword, and buildSteamBranchSelectModel", () => {
    assert.equal(H.extractPrimarySteamAppId("730"), "730");
    assert.equal(H.extractPrimarySteamAppId(" 570 , 476580 "), "570");
    assert.equal(H.extractPrimarySteamAppId(""), null);
    assert.equal(H.extractPrimarySteamAppId("abc"), null);
    assert.equal(H.extractPrimarySteamAppId("570,bad"), null);

    assert.equal(H.validateSteamBetaPassword(""), "");
    assert.equal(H.validateSteamBetaPassword("  secret123  "), "secret123");
    assert.throws(() => H.validateSteamBetaPassword('bad"pw'), /Invalid Steam beta password/i);
    assert.throws(() => H.validateSteamBetaPassword("line1\nline2"), /Invalid Steam beta password/i);

    const branches = [
        {
            name: "public",
            buildid: "27217480",
            description: "",
            updated_utc: "2026-12-01 00:00 UTC",
            pwdrequired: false,
        },
        {
            name: "beta",
            buildid: "27219111",
            description: "Public Beta",
            updated_utc: "2026-12-09 00:00 UTC",
            pwdrequired: true,
        },
    ];

    const modelBeta = H.buildSteamBranchSelectModel(branches, "public", "BETA");
    assert.equal(modelBeta.selectValue, "beta");
    assert.equal(modelBeta.isCustom, false);
    assert.equal(modelBeta.matchedBranch.name, "beta");
    assert.equal(modelBeta.options[0].value, "public");
    assert.match(modelBeta.options[0].label, /build 27217480.*\[Current\]/);
    assert.match(modelBeta.options[1].label, /Public Beta.*\[Password\]/);
    assert.equal(modelBeta.options[2].value, H.CUSTOM_STEAM_BRANCH_VALUE);

    const summary = H.formatSteamBranchSummary(modelBeta.matchedBranch);
    assert.match(summary, /Branch: beta/);
    assert.match(summary, /Build: 27219111/);
    assert.match(summary, /Beta password required/);

    const modelCustom = H.buildSteamBranchSelectModel(branches, "public", "unlisted_branch");
    assert.equal(modelCustom.selectValue, H.CUSTOM_STEAM_BRANCH_VALUE);
    assert.equal(modelCustom.isCustom, true);
    assert.equal(modelCustom.matchedBranch, null);

    // Current custom branch not present in public list is preserved as a selectable option
    const modelPrivateCurrent = H.buildSteamBranchSelectModel(branches, "private_cur", "private_cur");
    assert.equal(modelPrivateCurrent.selectValue, "private_cur");
    assert.equal(modelPrivateCurrent.isCustom, false);
    assert.match(modelPrivateCurrent.options[2].label, /private_cur.*\[Current\]/);
});

test("validateSteamLanguage, buildJobProgressModel, and row state classification", () => {
    assert.equal(H.validateSteamLanguage(""), "");
    assert.equal(H.validateSteamLanguage("  Japanese "), "japanese");
    assert.throws(() => H.validateSteamLanguage("bad lang!"), /Invalid Steam language/);
    assert.equal(H.formatSteamLanguageLabel("tchinese"), "Traditional Chinese (tchinese)");

    const job = {
        running: true,
        unit: "nas-game-manager-manual.service",
        active_state: "activating",
        cancellable: true,
    };
    const prog = {
        unit: "nas-game-updater.service",
        action: "install-steam",
        target_type: "steam",
        target_id: "4125930",
        target_name: "Punishing: Gray Raven",
        state: "running",
        stage: "downloading",
        percent: 42.3,
        bytes_done: 1024 ** 3,
        bytes_total: 4 * 1024 ** 3,
        net_rx_bps: 5 * 1024 ** 2,
        net_tx_bps: 1024 ** 2,
        disk_read_bps: 2 * 1024 ** 2,
        disk_write_bps: 10 * 1024 ** 2,
        elapsed_sec: 75,
        cancellable: true,
    };
    const model = H.buildJobProgressModel(job, prog);
    assert.equal(model.active, true);
    assert.equal(model.determinate, true);
    assert.equal(model.percent, 42.3);
    assert.equal(model.title, "Installing: Punishing: Gray Raven");
    assert.equal(model.elapsedText, "1m 15s");
    assert.equal(model.cancellable, true);
    assert.equal(H.formatRate(5 * 1024 ** 2), "5.0 MiB/s");
    assert.equal(model.networkText, "Network ↓ 5.0 MiB/s ↑ 1.0 MiB/s");
    assert.equal(model.diskText, "Disk R 2.0 MiB/s W 10.0 MiB/s");
    assert.equal(
        model.ioText,
        "Network ↓ 5.0 MiB/s ↑ 1.0 MiB/s · Disk R 2.0 MiB/s W 10.0 MiB/s"
    );
    // The active systemd unit wins over a stale unit name in progress.json.
    assert.equal(model.unit, "nas-game-manager-manual.service");
    assert.equal(
        H.classifySteamRowState({ appid: "4125930", clean_state: true, incomplete: false }, model),
        "installing"
    );
    assert.equal(
        H.classifySteamRowState({ appid: "730", clean_state: true, incomplete: true }, model),
        "incomplete"
    );
    assert.equal(
        H.classifySteamRowState({ appid: "730", clean_state: true, incomplete: false }, model),
        "installed"
    );

    const cancellingModel = H.buildJobProgressModel(
        { running: true, active_state: "deactivating" },
        { ...prog, state: "cancelling", percent: null }
    );
    assert.equal(cancellingModel.cancelling, true);
    assert.equal(cancellingModel.cancellable, false);
    assert.equal(cancellingModel.determinate, false);
    assert.equal(
        H.classifySteamRowState({ appid: "4125930" }, cancellingModel),
        "cancelling"
    );

    const hoyoJobModel = H.buildJobProgressModel(job, {
        action: "install-hoyo",
        target_type: "hoyo",
        target_id: "nap_global",
        target_name: "Zenless Zone Zero",
        stage: "downloading",
    });
    assert.equal(
        H.classifyHoyoRowState({ biz: "nap_global", installed: false }, hoyoJobModel),
        "installing"
    );
    const cleaningJobModel = H.buildJobProgressModel(job, {
        action: "install-hoyo",
        target_type: "hoyo",
        target_id: "hkrpg_global",
        target_name: "Honkai Star Rail",
        stage: "cleaning",
    });
    assert.equal(cleaningJobModel.stageLabel, "Cleaning files");
    assert.equal(
        H.classifyHoyoRowState({ biz: "hk4e_global", installed: false, incomplete: true }, hoyoJobModel),
        "incomplete"
    );
    assert.equal(
        H.classifyHoyoRowState({ biz: "hkrpg_global", installed: true }, hoyoJobModel),
        "installed"
    );
});

test("buildSteamLanguageChoices lists real language depots and defaults to English", () => {
    const model = H.buildSteamLanguageChoices({
        requires_language: true,
        languages: ["english", "japanese"],
        language_depots: [
            { language: "english", depot: "4125931", size: 68418932663 },
            { language: "japanese", depot: "4125934", size: 68370425868 },
        ],
    }, "");
    assert.equal(model.show, true);
    assert.equal(model.value, "english");
    assert.equal(model.options.length, 3);
    assert.equal(model.options[0].value, "");
    assert.match(model.options[0].label, /licensed to this account/i);
    const japanese = model.options.find((option) => option.value === "japanese");
    assert.ok(japanese);
    assert.match(japanese.label, /depot 4125934/);
    assert.match(japanese.label, /GiB/);
    assert.equal(H.buildSteamLanguageChoices({
        requires_language: true,
        language_depots: [
            { language: "english", depot: "4125931", size: 1 },
            { language: "japanese", depot: "4125934", size: 1 },
        ],
    }, "JAPANESE").value, "japanese");
    // An explicit "Auto" choice is preserved across re-renders.
    assert.equal(H.buildSteamLanguageChoices({
        requires_language: true,
        language_depots: [
            { language: "english", depot: "4125931", size: 1 },
            { language: "japanese", depot: "4125934", size: 1 },
        ],
    }, "", { hasSelection: true }).value, "");
});

test("buildSteamLanguageChoices hides the picker when there are no language depots", () => {
    const model = H.buildSteamLanguageChoices({
        requires_language: false,
        languages: ["english", "french"],
        language_depots: [],
    }, "");
    assert.equal(model.show, false);
    assert.deepEqual(model.options, [{ value: "", label: "Auto / Default" }]);
    assert.equal(model.value, "");
});

test("storage tab routing, iSCSI IQN validation/suggestion, and RAID/cache formatting", () => {
    assert.equal(H.resolveTabFromLocation(["storage"]), "storage");
    assert.equal(H.resolveTabFromLocation("#/disks"), "storage");

    assert.equal(
        H.validateIscsiIqn("IQN.2026-01.LAN.NAS-HOST:Game-PC4"),
        "iqn.2026-01.lan.nas-host:game-pc4"
    );
    assert.throws(() => H.validateIscsiIqn("bad_iqn"));

    assert.equal(H.suggestBackstoreName("lv_game_pc4"), "game_pc4");
    assert.equal(
        H.extractIqnFromTargetLabel("iqn.2026-01.lan.nas-host:game-pc1/tpg1"),
        "iqn.2026-01.lan.nas-host:game-pc1"
    );
    assert.deepEqual(
        H.extractUniqueTargetIqns([
            "iqn.2026-01.lan.nas-host:game-master/tpg1",
            "tgt:IQN.2026-01.LAN.NAS-HOST:GAME-MASTER/tpg2",
            "iqn.2026-01.lan.nas-host:game-master-alt (1 lun)",
            "eui.02004567a425678d/tpg1",
            "not-an-iqn",
            "",
            null,
        ]),
        [
            "iqn.2026-01.lan.nas-host:game-master",
            "iqn.2026-01.lan.nas-host:game-master-alt",
            "eui.02004567a425678d",
        ]
    );
    assert.deepEqual(H.extractUniqueTargetIqns(null), []);
    assert.equal(
        H.suggestCloneIqn("lv_game_pc4", ["iqn.2026-01.lan.my-box:game-pc1/tpg1"]),
        "iqn.2026-01.lan.my-box:game-pc4"
    );

    // Default per-clone initiator follows the target IQN number, then the LV number.
    assert.equal(
        H.suggestCloneInitiatorIqn(
            "lv_game_pc9",
            [],
            "iqn.2026-01.lan.nas:game-pc3"
        ),
        "iqn.1991-05.com.microsoft:pc3"
    );
    assert.equal(
        H.suggestCloneInitiatorIqn(
            "lv_game_pc9",
            [],
            "iqn.2026-01.lan.nas:game-pc3/tpg1"
        ),
        "iqn.1991-05.com.microsoft:pc3"
    );
    assert.equal(
        H.suggestCloneInitiatorIqn("lv_game_pc2", []),
        "iqn.1991-05.com.microsoft:pc2"
    );
    assert.equal(
        H.suggestCloneInitiatorIqn("custom_clone", ["lv_game_pc1", "lv_game_pc3"]),
        "iqn.1991-05.com.microsoft:pc4"
    );
    assert.equal(
        H.suggestCloneInitiatorIqn("custom_clone", []),
        "iqn.1991-05.com.microsoft:pc1"
    );

    assert.equal(H.formatRaidBadgeLabel({ raid_type: null }), "linear");
    assert.equal(
        H.formatRaidBadgeLabel({ raid_type: "raid5", stripes: 3, raid_health: "ok" }),
        "RAID5 · 3p"
    );
    assert.equal(
        H.formatCacheSummary({
            type: "cache",
            mode: "writethrough",
            used_percent: 64.25,
            read_hit_percent: 91.5,
            dirty_blocks: 0,
        }),
        "dm-cache (writethrough) · 64.3% used · Read hit 91.5% · 0 dirty"
    );
});

test("estimateRaidUsableBytes computes usable capacity and validation constraints", () => {
    const tb = 1000 * 1000 * 1000 * 1000;
    const r5 = H.estimateRaidUsableBytes("raid5", [4 * tb, 4 * tb, 4 * tb]);
    assert.equal(r5.valid, true);
    assert.equal(r5.usableBytes, 8 * tb);
    assert.equal(r5.faultTolerance, 1);

    const r5Short = H.estimateRaidUsableBytes("raid5", [4 * tb, 4 * tb]);
    assert.equal(r5Short.valid, false);
    assert.equal(r5Short.minPvs, 3);

    const r1 = H.estimateRaidUsableBytes("raid1", [2 * tb, 4 * tb]);
    assert.equal(r1.valid, true);
    assert.equal(r1.usableBytes, 2 * tb);
    assert.equal(r1.faultTolerance, 1);

    const r10 = H.estimateRaidUsableBytes("raid10", [2 * tb, 2 * tb, 2 * tb, 2 * tb]);
    assert.equal(r10.valid, true);
    assert.equal(r10.usableBytes, 4 * tb);

    const lin = H.estimateRaidUsableBytes("linear", [2 * tb, 4 * tb]);
    assert.equal(lin.valid, true);
    assert.equal(lin.usableBytes, 6 * tb);
});

test("isVmQuiescentState allows STOPPED and absent VM states while blocking RUNNING/UNKNOWN", () => {
    assert.equal(H.isVmQuiescentState("STOPPED"), true);
    assert.equal(H.isVmQuiescentState("NOT_FOUND"), true);
    assert.equal(H.isVmQuiescentState("NOT_INSTALLED"), true);
    assert.equal(H.isVmQuiescentState("NOT_CONFIGURED"), true);
    assert.equal(H.isVmQuiescentState("RUNNING"), false);
    assert.equal(H.isVmQuiescentState("UNKNOWN"), false);
    assert.equal(H.isVmQuiescentState(""), false);
});

test("parseSizeInputToBytes, formatStorageSize, and computeDiskPartitionPreview handle multi-partition splits", () => {
    const gib = 1024 ** 3;
    const tib = 1024 ** 4;
    assert.equal(H.parseSizeInputToBytes("500G"), 500 * gib);
    assert.equal(H.parseSizeInputToBytes("1.5TiB"), Math.floor(1.5 * tib));
    assert.equal(H.parseSizeInputToBytes("50%", 400 * gib), 200 * gib);
    assert.equal(H.parseSizeInputToBytes("remaining", 400 * gib), 400 * gib);
    assert.equal(H.formatStorageSize(2 * tib), "2.00 TiB");

    const okPlan = H.computeDiskPartitionPreview(1000 * gib, [
        { role: "lvm", size: "200G", label: "" },
        { role: "ext4", size: "remaining", label: "SteamStage" },
    ]);
    assert.equal(okPlan.valid, true);
    assert.equal(okPlan.remainingBytes, 0);
    assert.equal(okPlan.segments[0].bytes, 200 * gib);
    assert.equal(okPlan.segments[1].bytes, 800 * gib);

    const badFillOrder = H.computeDiskPartitionPreview(1000 * gib, [
        { role: "lvm", size: "remaining" },
        { role: "ext4", size: "100G" },
    ]);
    assert.equal(badFillOrder.valid, false);

    const overflowPlan = H.computeDiskPartitionPreview(500 * gib, [
        { role: "lvm", size: "600G" },
    ]);
    assert.equal(overflowPlan.valid, false);
});

test("computeNasSpacePlan accurately models RAID capacity and overcommit", () => {
    const tib = 1024 ** 4;
    const gib = 1024 ** 3;
    const plan = H.computeNasSpacePlan({
        disks: [4 * tib, 4 * tib, 4 * tib, 4 * tib],
        raidType: "raid5",
        layout: "thinpool_master",
        poolSize: "8T",
        metaSize: "1G",
        lvSize: "4T",
        stagingOnVg: true,
        stagingSize: "120G",
    });
    assert.equal(plan.valid, true);
    assert.equal(plan.usableArrayBytes, 12 * tib);
    assert.ok(plan.remainingRawBytes > 2 * tib);

    const shortRaid6 = H.computeNasSpacePlan({
        disks: [4 * tib, 4 * tib, 4 * tib, 4 * tib],
        raidType: "raid6",
        layout: "thinpool_master",
        poolSize: "4T",
    });
    assert.equal(shortRaid6.valid, false);

    const overcommit = H.computeNasSpacePlan({
        disks: [1000 * gib, 1000 * gib, 1000 * gib],
        raidType: "raid5",
        layout: "thinpool_master",
        poolSize: "2500G",
    });
    assert.equal(overcommit.valid, false);
    assert.equal(overcommit.overflow, true);

    // mulberry (192.168.1.200) 80%FREE RAID5 topology: reserve per-PV rmeta + meta headroom and show both usable & raw
    const pe = 4 * 1024 * 1024;
    const mulberryPlan = H.computeNasSpacePlan({
        disks: [238404 * pe, 238467 * pe, 238467 * pe, 238467 * pe],
        raidType: "raid5",
        layout: "thinpool_master",
        poolSize: "80%FREE",
        metaSize: "1G",
        lvSize: "2T",
    });
    assert.equal(mulberryPlan.valid, true);
    assert.ok(mulberryPlan.primaryLogicalBytes >= 2232 * gib && mulberryPlan.primaryLogicalBytes <= 2233 * gib);
    const primSeg = mulberryPlan.segments.find((s) => s.kind === "primary");
    const metaSeg = mulberryPlan.segments.find((s) => s.kind === "meta");
    const freeSeg = mulberryPlan.segments.find((s) => s.kind === "free");
    assert.ok(primSeg && primSeg.sizeText.includes("usable") && primSeg.sizeText.includes("raw"));
    assert.ok(metaSeg && metaSeg.sizeText.includes("raw"));
    assert.ok(freeSeg && freeSeg.sizeText.includes("raw"));
});

test("estimateRaidUsableBytes supports mdraid vs lvm backends and suggestNextMdName picks lowest free mdN", () => {
    const gb = 1000 * 1000 * 1000;
    const tb = 1000 * gb;

    // mdadm RAID 6 allows 4+ devices (LVM RAID 6 requires 5+)
    const mdR6 = H.estimateRaidUsableBytes("raid6", [2 * tb, 2 * tb, 2 * tb, 2 * tb], { backend: "mdraid" });
    assert.equal(mdR6.valid, true);
    assert.equal(mdR6.minPvs, 4);
    assert.equal(mdR6.usableBytes, 4 * tb);
    assert.equal(mdR6.faultTolerance, 2);

    const lvmR6 = H.estimateRaidUsableBytes("raid6", [2 * tb, 2 * tb, 2 * tb, 2 * tb], { backend: "lvm" });
    assert.equal(lvmR6.valid, false);
    assert.equal(lvmR6.minPvs, 5);

    // Mixed-disk mdadm RAID 0 sums full raw capacity (mulberry topology: 500G + 1T + 500G + 1T = 3T)
    const mdR0 = H.estimateRaidUsableBytes("raid0", [500 * gb, 1000 * gb, 500 * gb, 1000 * gb], { backend: "mdraid" });
    assert.equal(mdR0.valid, true);
    assert.equal(mdR0.usableBytes, 3000 * gb);

    // suggestNextMdName finds lowest unused md<N>
    assert.equal(H.suggestNextMdName([]), "md0");
    assert.equal(H.suggestNextMdName([{ name: "/dev/md0", kname: "md0" }]), "md1");
    assert.equal(
        H.suggestNextMdName([{ name: "/dev/md0", kname: "md0" }, { name: "/dev/md2", kname: "md2" }]),
        "md1"
    );
});

test("parseHoyoBizList and batch job targeting handle comma-separated and mixed batch jobs", () => {
    assert.deepEqual(
        H.parseHoyoBizList("nap_global, hkrpg_global, NAP_GLOBAL"),
        ["nap_global", "hkrpg_global"]
    );
    assert.throws(() => H.parseHoyoBizList(""));
    assert.throws(() => H.parseHoyoBizList("bad id!"));

    const hoyoBatchJob = {
        active: true,
        targetType: "hoyo",
        targetId: "nap_global,hkrpg_global",
        targetIds: [],
        cancelling: false,
    };
    assert.equal(H.isHoyoGameTargetedByJob({ biz: "nap_global" }, hoyoBatchJob), true);
    assert.equal(H.isHoyoGameTargetedByJob({ biz: "hkrpg_global" }, hoyoBatchJob), true);
    assert.equal(H.isHoyoGameTargetedByJob({ biz: "hk4e_global" }, hoyoBatchJob), false);

    const mixedBatchJob = {
        active: true,
        targetType: "batch",
        targetId: "steam:570,730,hoyo:nap_global,hkrpg_global",
        targetIds: [],
        cancelling: false,
    };
    assert.equal(H.isSteamAppTargetedByJob("570", mixedBatchJob), true);
    assert.equal(H.isSteamAppTargetedByJob("730", mixedBatchJob), true);
    assert.equal(H.isSteamAppTargetedByJob("440", mixedBatchJob), false);
    assert.equal(H.isHoyoGameTargetedByJob({ biz: "nap_global" }, mixedBatchJob), true);
    assert.equal(H.isHoyoGameTargetedByJob({ biz: "hkrpg_global" }, mixedBatchJob), true);
    assert.equal(H.isHoyoGameTargetedByJob({ biz: "hk4e_global" }, mixedBatchJob), false);
});

test("buildInstallQueueModel, queued row classification, and mapGameActionToQueueArgs", () => {
    const queue = H.buildInstallQueueModel({
        worker_state: "running",
        worker_active: true,
        worker_unit: "nas-game-manager-manual.service",
        items: [
            { id: "q1", kind: "install-steam", target_type: "steam", target_id: "570", target_name: "Dota 2", status: "running" },
            { id: "q2", kind: "install-steam", target_type: "steam", target_id: "730,440", target_name: "2 Steam games", status: "pending" },
            { id: "q3", kind: "batch-manage", target_type: "batch", target_id: "steam:550,hoyo:nap_global", target_name: "Batch", status: "pending" },
            { id: "q4", kind: "install-hoyo", target_type: "hoyo", target_id: "hkrpg_global", target_name: "HSR", status: "completed" },
        ],
    });
    assert.equal(queue.workerActive, true);
    assert.equal(queue.runningCount, 1);
    assert.equal(queue.pendingCount, 2);
    assert.equal(queue.completedCount, 1);
    assert.equal(queue.pendingItems[0].position, 1);
    assert.equal(queue.pendingItems[1].position, 2);

    const activeJob = {
        active: true,
        cancelling: false,
        targetType: "steam",
        targetId: "570",
        targetIds: ["570"],
    };
    assert.equal(H.classifySteamRowState({ appid: "570" }, activeJob, queue), "installing");
    assert.equal(H.classifySteamRowState({ appid: "730" }, activeJob, queue), "queued");
    assert.equal(H.classifySteamRowState({ appid: "550" }, activeJob, queue), "queued");
    assert.equal(H.classifySteamRowState({ appid: "1234", clean_state: true }, activeJob, queue), "installed");
    assert.equal(H.findQueueItemForSteam("730", queue).id, "q2");

    assert.equal(H.classifyHoyoRowState({ biz: "nap_global", installed: false }, activeJob, queue), "queued");
    assert.equal(H.findQueueItemForHoyo({ biz: "nap_global" }, queue).id, "q3");
    assert.equal(H.classifyHoyoRowState({ biz: "hk4e_global", installed: false }, activeJob, queue), "available");

    assert.deepEqual(
        H.mapGameActionToQueueArgs(["install-steam", "--appid", "570", "--branch", "public"]),
        ["queue-add", "--kind", "install-steam", "--appid", "570", "--branch", "public"]
    );
    assert.deepEqual(
        H.mapGameActionToQueueArgs(["batch-games", "--install-hoyo", "nap_global"]),
        ["queue-add", "--kind", "batch-manage", "--install-hoyo", "nap_global"]
    );
    assert.deepEqual(
        H.mapGameActionToQueueArgs(["queue-add", "--kind", "install-steam", "--appid", "570"]),
        ["queue-add", "--kind", "install-steam", "--appid", "570"]
    );
    assert.throws(() => H.mapGameActionToQueueArgs(["force-update"]));
});

test("storage targeted lock classification helpers identify game vs independent resources", () => {
    const cfgPaths = {
        vg: "vg_raid0",
        master_lv: "lv_game_master",
        thinpool_lv: "thinpool_game",
        clones: ["lv_game_pc1", "lv_game_pc2"],
        mount_dir: "/mnt/game_master",
        steam_download_staging: "/mnt/media/hdd/steam-staging",
    };

    assert.equal(H.pathsOverlapOrParent("/mnt/media", "/mnt/media/hdd/steam-staging"), true);
    assert.equal(H.pathsOverlapOrParent("/mnt/media/hdd/steam-staging", "/mnt/media"), true);
    assert.equal(H.pathsOverlapOrParent("/mnt/media2", "/mnt/media/hdd/steam-staging"), false);
    assert.equal(H.pathsOverlapOrParent("/", "/mnt/media/hdd/steam-staging"), false);

    assert.equal(
        H.isStorageMountLockedByGameJob({ mountpoint: "/mnt/media", is_master_mount: false, is_staging: false }, cfgPaths),
        true
    );
    assert.equal(
        H.isStorageMountLockedByGameJob({ mountpoint: "/mnt/archive", is_master_mount: false, is_staging: false }, cfgPaths),
        false
    );

    const hostMounts = [
        { mountpoint: "/mnt/media", vg_name: "vg_raid0", lv_name: "media_mounted" },
        { mountpoint: "/mnt/archive", vg_name: "vg_raid0", lv_name: "archive" },
    ];
    assert.equal(H.isStorageLvLockedByGameJob({ vg_name: "vg_raid0", lv_name: "media" }, cfgPaths, hostMounts), false);
    assert.equal(H.isStorageLvLockedByGameJob({ vg_name: "vg_raid0", lv_name: "archive" }, cfgPaths, hostMounts), false);
    assert.equal(H.isStorageLvLockedByGameJob({ vg_name: "vg_raid0", lv_name: "lv_game_master" }, cfgPaths, hostMounts), true);
    assert.equal(H.isStorageLvLockedByGameJob({ vg_name: "vg_raid0", lv_name: "thinpool_game" }, cfgPaths, hostMounts), true);
    assert.equal(H.isStorageLvLockedByGameJob({ vg_name: "vg_raid0", lv_name: "lv_game_pc1" }, cfgPaths, hostMounts), true);
    assert.equal(H.isStorageLvLockedByGameJob({ vg_name: "vg_raid0", lv_name: "media_mounted" }, cfgPaths, hostMounts), true);

    assert.equal(
        H.isStorageDiskLockedByGameJob({ vg_name: "vg_raid0", vgs: ["vg_raid0"], mounts: [], partitions: [] }, cfgPaths),
        true
    );
    assert.equal(
        H.isStorageDiskLockedByGameJob(
            { vg_name: "", vgs: [], mounts: [], partitions: [{ mounts: ["/mnt/media"] }] },
            cfgPaths
        ),
        true
    );
    assert.equal(
        H.isStorageDiskLockedByGameJob(
            { vg_name: "vg_extra", vgs: ["vg_extra"], mounts: ["/mnt/archive"], partitions: [] },
            cfgPaths
        ),
        false
    );

    assert.equal(H.isStorageMdLockedByGameJob({ vg_name: "vg_raid0", mounts: [] }, cfgPaths), true);
    assert.equal(H.isStorageMdLockedByGameJob({ vg_name: "vg_media", mounts: [] }, cfgPaths), false);
});

test("disk activity throughput/IOPS and RAID/SMART health formatters work correctly", () => {
    assert.equal(H.formatThroughput(0), "0 B/s");
    assert.equal(H.formatThroughput(512), "512 B/s");
    assert.equal(H.formatThroughput(1024 * 12.5), "12.5 KB/s");
    assert.equal(H.formatThroughput(1024 * 1024 * 150), "150 MB/s");

    assert.equal(H.formatIops(0), "0");
    assert.equal(H.formatIops(4.5), "4.5");
    assert.equal(H.formatIops(42), "42");
    assert.equal(H.formatIops(12500), "12.5k");

    assert.equal(H.classifyRaidHealthPillVariant("healthy"), "ok");
    assert.equal(H.classifyRaidHealthPillVariant("rebuilding"), "warn");
    assert.equal(H.classifyRaidHealthPillVariant("degraded"), "danger");
    assert.equal(H.classifyRaidHealthPillVariant("none"), "neutral");

    assert.equal(H.classifySmartHealthPillVariant("healthy"), "ok");
    assert.equal(H.classifySmartHealthPillVariant("warning"), "warn");
    assert.equal(H.classifySmartHealthPillVariant("failing"), "danger");

    const cacheMsg = H.formatSmartCacheSummary({
        cached: true,
        age_sec: 600,
        next_check_in_sec: 1200,
        smartctl_available: true,
    });
    assert.match(cacheMsg, /Cached \(10m ago\)/);
    assert.match(cacheMsg, /next in 20m/);

    assert.equal(
        H.formatSmartIndicatorsSummary({
            indicators: { current_pending_sectors: 2, reallocated_sectors: 1, offline_uncorrectable: 0, udma_crc_errors: 3 },
        }),
        "Pending 2 · Realloc 1 · Uncorr 0 · CRC 3"
    );
    assert.equal(
        H.formatSmartIndicatorsSummary({
            indicators: { percentage_used: 5, available_spare: 100, media_errors: 0 },
        }),
        "Wear 5% · Spare 100% · Media Err 0"
    );
});

test("chunkStringForCockpit splits large payloads below Cockpit 128KiB frame limit", () => {
    assert.deepEqual(H.chunkStringForCockpit(""), []);
    assert.deepEqual(H.chunkStringForCockpit("abc", 10), ["abc"]);
    const big = "x".repeat(60000);
    const chunks = H.chunkStringForCockpit(big);
    assert.equal(chunks.length, 4);
    assert.ok(chunks.every((c) => c.length <= 16384));
    assert.equal(chunks.join(""), big);

    // Surrogate pair boundary check: '😀' is 2 UTF-16 code units (0xD83D 0xDE00)
    const emojiStr = "abc😀def";
    const splitAtSurrogate = H.chunkStringForCockpit(emojiStr, 4);
    assert.deepEqual(splitAtSurrogate, ["abc", "😀de", "f"]);
    assert.equal(splitAtSurrogate.join(""), emojiStr);
});

test("compressCloneSelectionPaths collapses fully-selected subtrees safely", () => {
    const reportFiles = [
        { path: "Games/PGR/CrashSightLog/a.log", status: "eligible" },
        { path: "Games/PGR/PGR_Data/Bin/game.exe", status: "blocked" },
        { path: "Games/PGR/PGR_Data/StreamingAssets/doc/1.ab", status: "eligible" },
        { path: "Games/PGR/PGR_Data/StreamingAssets/doc/2.ab", status: "eligible" },
        { path: "Games/PGR/PGR_Data/StreamingAssets/matrix/m1.ab", status: "eligible" },
        { path: "Games/PGR/PGR_Data/StreamingAssets/matrix/m2.ab", status: "eligible" },
        { path: "Games/PGR/PGR_Data/StreamingAssets/matrix/m3.ab", status: "eligible" },
    ];
    // Select all PGR_Data eligible files, leave CrashSightLog unselected
    const selected = [
        "Games/PGR/PGR_Data/StreamingAssets/doc/1.ab",
        "Games/PGR/PGR_Data/StreamingAssets/doc/2.ab",
        "Games/PGR/PGR_Data/StreamingAssets/matrix/m1.ab",
        "Games/PGR/PGR_Data/StreamingAssets/matrix/m2.ab",
        "Games/PGR/PGR_Data/StreamingAssets/matrix/m3.ab",
    ];
    assert.deepEqual(H.compressCloneSelectionPaths(reportFiles, selected), [
        "Games/PGR/PGR_Data",
    ]);

    // Partial selection inside doc prevents PGR_Data/StreamingAssets collapse, but matrix still collapses
    const partial = [
        "Games/PGR/PGR_Data/StreamingAssets/doc/1.ab",
        "Games/PGR/PGR_Data/StreamingAssets/matrix/m1.ab",
        "Games/PGR/PGR_Data/StreamingAssets/matrix/m2.ab",
        "Games/PGR/PGR_Data/StreamingAssets/matrix/m3.ab",
    ];
    assert.deepEqual(H.compressCloneSelectionPaths(reportFiles, partial), [
        "Games/PGR/PGR_Data/StreamingAssets/doc/1.ab",
        "Games/PGR/PGR_Data/StreamingAssets/matrix",
    ]);
});

test("AI Mode tab routing, badge classifiers, decision filtering, and config validation", () => {
    assert.equal(H.resolveTabFromLocation(["ai-advisor"]), "ai-advisor");
    assert.equal(H.resolveTabFromLocation("#/ai"), "ai-advisor");
    assert.equal(H.resolveTabFromLocation("#/ai-decisions"), "ai-advisor");

    assert.equal(H.normalizeAiMode("ADVISORY"), "advisory");
    assert.equal(H.normalizeAiMode("on"), "on");
    assert.equal(H.normalizeAiMode("invalid"), "off");

    assert.deepEqual(H.classifyAiModePill("off"), { text: "AI: OFF", variant: "neutral" });
    assert.deepEqual(H.classifyAiModePill("advisory"), { text: "AI: ADVISORY", variant: "warn" });
    assert.deepEqual(H.classifyAiModePill("on"), { text: "AI: ON", variant: "ok" });

    assert.equal(H.classifyAiCategoryBadge("shader_cache").label, "Shader Cache");
    assert.equal(H.classifyAiCategoryBadge("shared_game_asset").variant, "ok");
    assert.equal(H.classifyAiStatusBadge("blocked_by_policy").variant, "danger");
    assert.equal(H.classifyAiStatusBadge("advisory_logged").variant, "info");
    assert.equal(
        H.canReevaluateAiDecision({
            id: "e1",
            status: "error",
            applied: false,
            target_path: "hoyo/Star Rail Games/StarRail_Data/Persistent/Asb",
        }),
        true
    );
    assert.equal(
        H.canReevaluateAiDecision({
            id: "e2",
            status: "advisory_logged",
            applied: false,
            target_path: "hoyo/Star Rail Games/StarRail_Data/Persistent/Asb",
        }),
        false
    );
    assert.equal(
        H.canReevaluateAiDecision({
            id: "e3",
            status: "error",
            applied: true,
            target_path: "hoyo/Star Rail Games/StarRail_Data/Persistent/Asb",
        }),
        false
    );
    assert.equal(
        H.canReevaluateAiDecision({
            id: "e4",
            status: "error",
            applied: false,
            target_path: "",
        }),
        false
    );

    const sampleDecisions = [
        {
            id: "1",
            status: "advisory_logged",
            category: "shader_cache",
            game_name: "Wuthering Waves",
            target_path: "SteamLibrary/steamapps/common/Wuthering Waves/Client/Saved/PSO",
            reason: "Compiled shader cache",
            model: "qwen3:1.7b",
        },
        {
            id: "2",
            status: "applied",
            category: "shared_game_asset",
            game_name: "Punishing Gray Raven",
            target_path: "SteamLibrary/steamapps/common/PGR/PGR_Data/Resources",
            reason: "Voice pack download",
            model: "qwen3:4b",
        },
    ];
    assert.equal(H.filterAiDecisions(sampleDecisions, { status: "applied" }).length, 1);
    assert.equal(H.filterAiDecisions(sampleDecisions, { category: "shader_cache" }).length, 1);
    assert.equal(H.filterAiDecisions(sampleDecisions, { query: "qwen3:4b" }).length, 1);
    assert.equal(H.filterAiDecisions(sampleDecisions, { query: "nonexistent" }).length, 0);

    assert.equal(
        H.validateAiConfigDraft({
            mode: "advisory",
            model: "qwen3.5:2b",
            llm_url: "http://127.0.0.1:11434",
            keep_alive: "-1",
            min_confidence: 0.85,
            num_ctx: 2048,
            num_thread: 3,
            llm_timeout_sec: 180,
            num_batch: 128,
            num_predict: 256,
            vm_schedule_guard_minutes: 30,
            enable_fast_rules: true,
            searxng_enabled: true,
            searxng_url: "http://127.0.0.1:8080",
            ludusavi_enabled: true,
            ludusavi_url: "https://raw.githubusercontent.com/mtkennerly/ludusavi-manifest/master/data/manifest.yaml",
        }),
        true
    );
    assert.throws(() =>
        H.validateAiConfigDraft({
            mode: "advisory",
            model: "qwen3:1.7b",
            llm_url: "http://127.0.0.1:11434",
            keep_alive: "2m",
            min_confidence: 0.85,
            num_ctx: 2048,
            num_thread: 3,
            llm_timeout_sec: 2,
        })
    );
    assert.throws(() =>
        H.validateAiConfigDraft({
            mode: "advisory",
            model: "qwen3:1.7b",
            llm_url: "http://127.0.0.1:11434",
            keep_alive: "2m",
            min_confidence: 0.85,
            num_ctx: 2048,
            num_thread: 3,
            num_batch: 8,
        })
    );
    assert.throws(() =>
        H.validateAiConfigDraft({
            mode: "advisory",
            model: "qwen3:1.7b",
            llm_url: "http://127.0.0.1:11434",
            keep_alive: "2m",
            min_confidence: 0.85,
            num_ctx: 2048,
            num_thread: 3,
            num_predict: 16,
        })
    );
    assert.throws(() =>
        H.validateAiConfigDraft({
            mode: "advisory",
            model: "qwen3:1.7b",
            llm_url: "http://127.0.0.1:11434",
            keep_alive: "2m",
            min_confidence: 0.85,
            num_ctx: 2048,
            num_thread: 3,
            vm_schedule_guard_minutes: -5,
        })
    );
    assert.throws(() =>
        H.validateAiConfigDraft({
            mode: "advisory",
            model: "qwen3:1.7b",
            llm_url: "http://127.0.0.1:11434",
            keep_alive: "2m",
            min_confidence: 0.85,
            num_ctx: 2048,
            num_thread: 3,
            vm_schedule_guard_minutes: 181,
        })
    );
    assert.throws(() =>
        H.validateAiConfigDraft({
            mode: "on",
            model: "bad model name with spaces",
            llm_url: "http://127.0.0.1:11434",
            keep_alive: "2m",
            min_confidence: 0.85,
            num_ctx: 4096,
            num_thread: 3,
        })
    );
    assert.throws(() =>
        H.validateAiConfigDraft({
            mode: "advisory",
            model: "qwen3:1.7b",
            llm_url: "file:///etc/passwd",
            keep_alive: "2m",
            min_confidence: 0.85,
            num_ctx: 4096,
            num_thread: 3,
        })
    );

    assert.equal(H.validateAiModelName(" qwen3:0.6b "), "qwen3:0.6b");
    assert.equal(H.validateAiModelName("hf.co/LiquidAI/LFM2.5-1.2B-GGUF:Q4_K_M"), "hf.co/LiquidAI/LFM2.5-1.2B-GGUF:Q4_K_M");
    assert.throws(() => H.validateAiModelName(""));
    assert.throws(() => H.validateAiModelName("-badflag"));
    assert.throws(() => H.validateAiModelName("qwen3; rm -rf /"));

    assert.equal(
        H.formatAiModelOptionLabel({ name: "qwen3:0.6b", size_bytes: 548405248 }),
        "qwen3:0.6b (523.0 MiB)"
    );
    assert.equal(H.formatAiModelOptionLabel({ name: "gemma3:1b", size_bytes: null }), "gemma3:1b");
    assert.equal(H.formatAiModelOptionLabel("granite4:350m-h"), "granite4:350m-h");

    const installed = [
        { name: "qwen3:0.6b", size_bytes: 548405248 },
        { name: "phi4-mini:latest", size_bytes: 2500000000 },
        { name: "gemma3:1b", size_bytes: 845152256 },
    ];
    assert.equal(H.findMatchingInstalledAiModel("qwen3:0.6b", installed), "qwen3:0.6b");
    assert.equal(H.findMatchingInstalledAiModel("QWEN3:0.6B", installed), "qwen3:0.6b");
    assert.equal(H.findMatchingInstalledAiModel("phi4-mini", installed), "phi4-mini:latest");
    assert.equal(H.findMatchingInstalledAiModel("lfm2.5:1.2b", installed), "");

    assert.equal(H.classifyAiStatusBadge("pending_llm").label, "Pending LLM");
    assert.equal(H.classifyAiStatusBadge("reverted").label, "Reverted");
    assert.equal(H.canReevaluateAiDecision({ status: "error", applied: false, target_path: "a/b" }), true);
    assert.equal(H.canReevaluateAiDecision({ status: "pending_llm", applied: false, target_path: "a/b" }), true);
    assert.equal(H.canReevaluateAiDecision({ status: "reverted", applied: false, target_path: "a/b" }), false);
    assert.equal(H.canRevertAiDecision({ status: "applied", applied: true }), true);
    assert.equal(H.canRevertAiDecision({ status: "approved_by_user", applied: true }), true);
    assert.equal(H.canRevertAiDecision({ status: "applied_ignored", applied: true }), true);
    assert.equal(H.canRevertAiDecision({ status: "reverted", applied: false }), false);
    assert.equal(H.canRevertAiDecision({ status: "advisory_logged", applied: false }), false);
});

test("maintenance force-unmount dialog decision and formatting helpers", () => {
    const busyErr = {
        ok: false,
        code: "MAINTENANCE_UNMOUNT_FAILED",
        error: "umount /mnt/game_master failed: umount: /mnt/game_master: target is busy.",
        can_force_unmount: true,
        mount_dir: "/mnt/game_master",
        busy_processes: [
            { pid: 4242, comm: "bash", cmdline: "-bash", user: "huynguyen" },
            { pid: 4300, comm: "rsync", cmdline: "rsync -a /mnt/game_master /tmp/out", user: "root" },
        ],
    };

    assert.equal(H.shouldOfferForceMaintenanceUnmount(busyErr, { enabled: false, force: false }), true);
    assert.equal(H.shouldOfferForceMaintenanceUnmount(busyErr, { enabled: true, force: false }), false);
    assert.equal(H.shouldOfferForceMaintenanceUnmount(busyErr, { enabled: false, force: true }), false);
    assert.equal(
        H.shouldOfferForceMaintenanceUnmount({ code: "LOCK_BUSY", error: "Lock is busy" }, { enabled: false, force: false }),
        false
    );
    assert.equal(
        H.shouldOfferForceMaintenanceUnmount({ code: "MAINTENANCE_UNMOUNT_FAILED", can_force_unmount: false }, { enabled: false, force: false }),
        false
    );

    const masterDlg = H.buildForceMaintenanceUnmountDialog("master", busyErr);
    assert.equal(masterDlg.confirmLabel, "Force Unmount");
    assert.equal(masterDlg.isDanger, true);
    assert.match(masterDlg.body, /lv_game_master \(\/mnt\/game_master\)/);
    assert.match(masterDlg.body, /bash \(PID 4242, user huynguyen\)/);
    assert.match(masterDlg.body, /rsync \(PID 4300, user root\) — rsync -a \/mnt\/game_master \/tmp\/out/);
    assert.match(masterDlg.body, /SIGTERM, then SIGKILL/);

    const cloneDlg = H.buildForceMaintenanceUnmountDialog("lv_game_pc1", {
        code: "MAINTENANCE_UNMOUNT_FAILED",
        error: "umount /mnt/game_pc1 failed: target is busy",
        mount_dir: "/mnt/game_pc1",
        busy_processes: [],
    });
    assert.match(cloneDlg.body, /lv_game_pc1 \(\/mnt\/game_pc1\)/);
    assert.match(cloneDlg.body, /kill any process making the mount point busy/);
});

test("dm-cache metadata formatting, tooltips, and live tune impact helpers", () => {
    assert.equal(H.formatCacheChunkSize(262144), "256k");
    assert.equal(H.formatCacheChunkSize(1048576), "1m");
    assert.equal(H.formatCacheChunkSize(0), "");

    assert.equal(
        H.formatCachePolicyMeta({
            type: "cache",
            policy: "smq",
            chunk_size_bytes: 262144,
            settings: "migration_threshold=512",
        }),
        "smq · chunk 256k · migration_threshold=512"
    );
    assert.match(
        H.describeCacheModeTooltip("passthrough", "cache"),
        /Bypass Active.*switch back to writethrough/s
    );
    assert.match(
        H.describeCacheHitTooltip({ read_hit_percent: 62.5, write_hit_percent: 11.7 }),
        /Good.*SSD wear/s
    );

    const blocked = H.describeCacheTuneImpact({
        currentMode: "writeback",
        nextMode: "passthrough",
        dirtyBlocks: 12,
    });
    assert.equal(blocked.level, "danger");
    assert.match(blocked.lines[0], /12 dirty blocks/);

    const passthroughWarn = H.describeCacheTuneImpact({
        currentMode: "writethrough",
        nextMode: "passthrough",
        currentThreshold: 2048,
        nextThreshold: "512",
        dirtyBlocks: 0,
    });
    assert.equal(passthroughWarn.level, "warn");
    assert.equal(passthroughWarn.lines.length, 2);
    assert.match(passthroughWarn.lines[1], /less SSD wear/);
});

test("OpenZFS validation, formatting, capacity estimation, and tuning payload helpers", () => {
    assert.equal(H.validateZfsPoolName("zpool_games"), "zpool_games");
    assert.throws(() => H.validateZfsPoolName("raidz1"), /reserved/i);
    assert.throws(() => H.validateZfsPoolName("1badpool"), /must start with a letter/i);

    assert.equal(H.validateZfsDatasetName("zpool_games/lv_game_master"), "zpool_games/lv_game_master");
    assert.throws(() => H.validateZfsDatasetName("zpool_games/bad@snap"), /Invalid ZFS dataset/);

    assert.equal(H.validateZfsSnapshotName("@gen_42"), "gen_42");
    assert.throws(() => H.validateZfsSnapshotName("bad/snap"), /Snapshot name/);

    assert.equal(H.formatZfsBlockSize(65536), "64K");
    assert.equal(H.formatZfsBlockSize(1048576), "1M");
    assert.equal(H.formatZfsBlockSize(0), "-");

    assert.equal(H.classifyZfsPoolHealthVariant("healthy", "ONLINE"), "ok");
    assert.equal(H.classifyZfsPoolHealthVariant("warning", "ONLINE"), "warn");
    assert.equal(H.classifyZfsPoolHealthVariant("degraded", "DEGRADED"), "danger");

    const tb = 1000 * 1000 * 1000 * 1000;
    const rz1 = H.estimateZfsUsableBytes("raidz1", [tb, tb, tb, tb]);
    assert.equal(rz1.usableBytes, 3 * tb);
    assert.equal(rz1.comfortableBytes, Math.floor(3 * tb * 0.8));
    assert.equal(rz1.warning, "");

    const rz1Mismatch = H.estimateZfsUsableBytes("raidz1", [500e9, tb, tb, tb]);
    assert.match(rz1Mismatch.warning, /Mismatched disk sizes/);

    const stripedMirrors = H.estimateZfsUsableBytes("mirror", [tb, tb, tb, tb]);
    assert.equal(stripedMirrors.usableBytes, 2 * tb);

    const arcTxt = H.formatZfsArcSummary({
        available: true,
        size_bytes: 4 * 1024 ** 3,
        c_max_bytes: 11 * 1024 ** 3,
        hit_ratio_percent: 94.3,
        compression_ratio: 1.22,
    });
    assert.match(arcTxt, /94\.3% hit/);
    assert.match(arcTxt, /1\.22x comp/);

    const tune = H.buildZfsTuningPayload({
        arcMaxMb: 5632,
        arcMinMb: 512,
        compressedArc: true,
        l2arcNoprefetch: 0,
        l2arcWriteMaxMb: 64,
        l2arcWriteBoostMb: 128,
        l2arcRebuild: true,
        txgTimeout: 5,
    });
    assert.equal(tune.zfs_arc_max, 5632 * 1024 * 1024);
    assert.equal(tune.l2arc_noprefetch, 0);
    assert.equal(tune.l2arc_write_max, 64 * 1024 * 1024);
    assert.equal(tune.zfs_compressed_arc_enabled, 1);
});

test("OpenZFS custom mixed vdev validation and capacity estimation", () => {
    const tb = 1000 * 1000 * 1000 * 1000;
    const gb = 500 * 1000 * 1000 * 1000;
    const custom = [
        { type: "raidz1", devices: ["/dev/sdb", "/dev/sdc", "/dev/sdd"] },
        { type: "mirror", devices: ["/dev/sde", "/dev/sdf"] },
    ];
    const validated = H.validateZfsCustomVdevs(custom);
    assert.deepEqual(validated, custom);

    const sizes = {
        "/dev/sdb": tb,
        "/dev/sdc": tb,
        "/dev/sdd": tb,
        "/dev/sde": gb,
        "/dev/sdf": gb,
    };
    const est = H.estimateZfsCustomVdevs(custom, sizes);
    assert.equal(est.rawBytes, 4 * tb);
    assert.equal(est.usableBytes, 2 * tb + gb);
    assert.equal(est.comfortableBytes, Math.floor((2 * tb + gb) * 0.8));
    assert.equal(est.groups.length, 2);
    assert.equal(est.warning, "");

    const stripeEst = H.estimateZfsCustomVdevs(
        [
            { type: "raidz1", devices: ["/dev/sdb", "/dev/sdc", "/dev/sdd"] },
            { type: "stripe", devices: ["/dev/sde", "/dev/sdf"] },
        ],
        sizes
    );
    assert.equal(stripeEst.usableBytes, 3 * tb);
    assert.match(stripeEst.warning, /No redundancy/);

    const mismatched = H.estimateZfsCustomVdevs(
        [{ type: "raidz1", devices: ["/dev/sdb", "/dev/sdc", "/dev/sde"] }],
        { "/dev/sdb": tb, "/dev/sdc": tb, "/dev/sde": gb }
    );
    assert.match(mismatched.warning, /Mismatched disk sizes/);
    assert.match(mismatched.warning, /wastes/i);

    const rzMix = H.estimateZfsUsableBytes("raidz1", [gb, tb, tb, tb, tb]);
    assert.match(rzMix.warning, /Mismatched disk sizes/);
    assert.match(rzMix.warning, /Custom Mixed Vdevs/);
    assert.match(rzMix.warning, /1\.5 TB|1,5|wastes/i);

    assert.throws(() => H.validateZfsCustomVdevs([]), /at least one/i);
    assert.throws(
        () => H.validateZfsCustomVdevs([{ type: "raidz1", devices: ["/dev/sdb", "/dev/sdc"] }]),
        /requires at least 3/i
    );
    assert.throws(
        () => H.validateZfsCustomVdevs([{ type: "bogus", devices: ["/dev/sda"] }]),
        /unsupported/i
    );
    assert.throws(
        () =>
            H.validateZfsCustomVdevs([
                { type: "stripe", devices: ["/dev/sda"] },
                { type: "stripe", devices: ["/dev/sda"] },
            ]),
        /more than one/i
    );
    assert.throws(
        () => H.validateZfsCustomVdevs([{ type: "stripe", devices: ["sda"] }]),
        /invalid device path/i
    );
});

test("Garena helpers validate subdirs, custom X-minute intervals, tab routing, and progress model", () => {
    assert.equal(H.resolveTabFromLocation(["garena"]), "garena");
    assert.equal(H.validateRelativeSubdir("32837"), "32837");
    assert.equal(H.validateRelativeSubdir("Garena\\Games\\32837/"), "Garena/Games/32837");
    assert.throws(() => H.validateRelativeSubdir("/etc/passwd"), /relative/i);
    assert.throws(() => H.validateRelativeSubdir("../32837"), /traversal/i);

    assert.equal(H.parseCustomIntervalMinutes("25"), 25);
    assert.equal(H.parseCustomIntervalMinutes("45m"), 45);
    assert.equal(H.parseCustomIntervalMinutes("2h"), 120);
    assert.deepEqual(H.formatSystemdCustomIntervalLines(30), ["OnCalendar=*-*-* *:00/30:00"]);
    assert.deepEqual(H.formatSystemdCustomIntervalLines(45), [
        "OnBootSec=2min",
        "OnUnitActiveSec=45min",
    ]);
    assert.equal(H.formatCustomIntervalLabel(45), "45 min");
    assert.equal(H.formatCustomIntervalLabel(90), "1h 30m");
    assert.throws(() => H.parseCustomIntervalMinutes(0), /out of range/i);

    const model = H.buildJobProgressModel(
        { running: true, unit: "nas-game-manager-manual.service", kind: "manage" },
        {
            state: "running",
            action: "garena-repair",
            phase: "garena",
            stage: "downloading",
            target_type: "garena",
            target_id: "32837",
            target_name: "FC Online (Garena)",
            percent: 50.5,
            bytes_done: 500 * 1024 * 1024,
            bytes_total: 1000 * 1024 * 1024,
            items_done: 10,
            items_total: 20,
            speed_bps: 25 * 1024 * 1024,
            eta_sec: 20,
            current_file: "data/test.big",
            message: "Downloading data/test.big",
        }
    );
    assert.equal(model.title, "Repairing: FC Online (Garena)");
    assert.equal(model.determinate, true);
    assert.equal(model.percent, 50.5);
    assert.equal(model.itemsText, "10 / 20 files");
    assert.equal(model.currentFile, "data/test.big");
    assert.match(model.metaText, /50\.5%/);
    assert.match(model.metaText, /10 \/ 20 files/);
});

test("UI revamp helpers: backend visibility, schedule filtering, setup readiness, and tour recommendations", () => {
    assert.equal(H.normalizeStorageBackend("zfs"), "zfs");
    assert.equal(H.normalizeStorageBackend("ZFS"), "zfs");
    assert.equal(H.normalizeStorageBackend("lvm"), "lvm");
    assert.equal(H.normalizeStorageBackend(""), "lvm");

    assert.equal(H.isStorageElementVisibleForBackend("zfs", "zfs", false), true);
    assert.equal(H.isStorageElementVisibleForBackend("lvm", "zfs", false), false);
    assert.equal(H.isStorageElementVisibleForBackend("lvm", "zfs", true), true);
    assert.equal(H.isStorageElementVisibleForBackend("shared", "zfs", false), true);

    const raidHealth = H.filterRaidHealthForBackend(
        [
            { kind: "zfs", name: "zpool:tank", health_status: "healthy" },
            { kind: "mdraid", name: "/dev/md0", health_status: "degraded" },
            { kind: "lvm-raid", name: "vg/lv", health_status: "healthy" },
        ],
        "zfs",
        false
    );
    assert.equal(raidHealth.visible.length, 1);
    assert.equal(raidHealth.visible[0].kind, "zfs");
    assert.equal(raidHealth.hiddenCount, 2);
    assert.equal(raidHealth.hiddenDegraded.length, 1);
    assert.equal(raidHealth.hiddenDegraded[0].name, "/dev/md0");

    const raidHealthShown = H.filterRaidHealthForBackend(
        [
            { kind: "zfs", name: "zpool:tank", health_status: "healthy" },
            { kind: "mdraid", name: "/dev/md0", health_status: "degraded" },
        ],
        "zfs",
        true
    );
    assert.equal(raidHealthShown.visible.length, 2);
    assert.equal(raidHealthShown.hiddenDegraded.length, 0);

    const schedDefs = [
        { target: "steam", label: "Steam" },
        { target: "hoyo", label: "HoYo" },
        { target: "garena", label: "Garena" },
        { target: "vm", label: "Windows VM" },
    ];
    assert.deepEqual(
        H.filterScheduleTargets(schedDefs, false).map((d) => d.target),
        ["steam", "hoyo", "garena"]
    );
    assert.deepEqual(
        H.filterScheduleTargets(schedDefs, true).map((d) => d.target),
        ["steam", "hoyo", "garena", "vm"]
    );

    assert.deepEqual(H.generateDefaultCloneNames(3, "lv_game_pc"), [
        "lv_game_pc1",
        "lv_game_pc2",
        "lv_game_pc3",
    ]);

    const tb = 1000 * 1000 * 1000 * 1000;
    const zfsRec = H.recommendTourLayout(
        [{ sizeBytes: tb }, { sizeBytes: tb }, { sizeBytes: tb }],
        "zfs"
    );
    assert.equal(zfsRec.raid, "raidz1");
    assert.equal(zfsRec.mixedSizes, false);
    assert.ok(zfsRec.usableBytes > 0);

    const zfsMixedRec = H.recommendTourLayout(
        [{ sizeBytes: tb }, { sizeBytes: tb }, { sizeBytes: tb / 2 }],
        "zfs"
    );
    assert.equal(zfsMixedRec.mixedSizes, true);
    assert.equal(zfsMixedRec.useCustomVdevs, true);

    const lvmRec = H.recommendTourLayout(
        [{ sizeBytes: tb }, { sizeBytes: tb }],
        "lvm"
    );
    assert.equal(lvmRec.raid, "raid1");

    const unready = H.computeSetupReadiness(
        { storage_backend: "zfs", master: { exists: false }, clones: [], units: {} },
        null
    );
    assert.equal(unready.configured, false);
    assert.equal(unready.requiredDone, 0);

    const ready = H.computeSetupReadiness(
        {
            storage_backend: "zfs",
            master: { exists: true, vg: "zpool_games", lv: "lv_game_master", iscsi: { has_saved_backup: true } },
            clones: [{ clone_lv: "lv_game_pc1", lv_exists: true, targets: ["iqn.2026:pc1"], backend: "lio" }],
            system: { steam_download_staging: "/mnt/steam-staging" },
            units: { "nas-clone-watcher.service": { installed: true, running: true } },
            schedule: { targets: { steam: { timer_installed: true } } },
        },
        null
    );
    assert.equal(ready.configured, true);
    assert.equal(ready.percent, 100);
    assert.equal(ready.requiredDone, 4);

    // Existing clone that the server could inspect but is not served over iSCSI
    const unserved = H.computeSetupReadiness(
        {
            storage_backend: "zfs",
            master: { exists: true, vg: "zpool_games", lv: "lv_game_master", iscsi: { has_saved_backup: true } },
            clones: [
                { clone_lv: "lv_game_pc1", lv_exists: true, targets: [], backend: "standalone", serving_known: true },
            ],
            system: { steam_download_staging: "/mnt/steam-staging" },
            units: { "nas-clone-watcher.service": { installed: true, running: true } },
            schedule: { targets: { steam: { timer_installed: true } } },
        },
        null
    );
    assert.equal(unserved.configured, false);
    const cloneStep = unserved.steps.find((s) => s.id === "clones");
    const servingStep = unserved.steps.find((s) => s.id === "clone_serving");
    assert.equal(cloneStep.done, true);
    assert.equal(servingStep.done, false);

    // Read-only Cockpit mode (non-root) cannot enumerate LIO targets, so backend='standalone' with lv_exists=true
    const readyReadOnly = H.computeSetupReadiness(
        {
            storage_backend: "zfs",
            master: { exists: true, vg: "zpool_games", lv: "lv_game_master", iscsi: { has_saved_backup: true } },
            clones: [
                { clone_lv: "lv_game_pc1", lv_exists: true, targets: [], backend: "standalone" },
                { clone_lv: "lv_game_pc2", lv_exists: true, targets: [], backend: "standalone" },
            ],
            system: { steam_download_staging: "/mnt/steam-staging" },
            units: { "nas-clone-watcher.service": { installed: true, running: true } },
            schedule: { targets: { garena: { timer_installed: true } } },
        },
        null
    );
    assert.equal(readyReadOnly.configured, true);
    assert.equal(readyReadOnly.requiredDone, 4);
});

test("all H.* helper references in app.js, zfs_ui.js, and dashboard_ui.js are exported by helpers.js", () => {
    const exported = new Set(Object.keys(H));
    for (const file of ["app.js", "zfs_ui.js", "dashboard_ui.js"]) {
        const src = fs.readFileSync(path.join(__dirname, file), "utf8");
        const missing = [];
        src.split("\n").forEach((line, idx) => {
            for (const m of line.matchAll(/\bH\.([A-Za-z_$][A-Za-z0-9_$]*)/g)) {
                if (!exported.has(m[1])) {
                    missing.push(`${file}:${idx + 1}: H.${m[1]}`);
                }
            }
        });
        assert.deepEqual(missing, [], `Missing helper exports referenced in ${file}`);
    }
});

test("every tab button in index.html resolves cleanly and is registered in switchTab", () => {
    const html = fs.readFileSync(path.join(__dirname, "index.html"), "utf8");
    const appSrc = fs.readFileSync(path.join(__dirname, "app.js"), "utf8");
    const tabMatches = [...html.matchAll(/class="tab-btn[^"]*"[\s\S]*?data-tab="([^"]+)"/g)].map((m) => m[1]);
    assert.ok(tabMatches.includes("dashboard"), "index.html should include dashboard tab");
    assert.ok(tabMatches.includes("wine"), "index.html should include wine tab");
    for (const tabName of tabMatches) {
        assert.equal(
            H.resolveTabFromLocation([tabName]),
            tabName,
            `resolveTabFromLocation should recognize tab '${tabName}'`
        );
        assert.ok(
            appSrc.includes(`["${tabName}", dom["tab-${tabName}"], dom["panel-${tabName}"]]`),
            `switchTab in app.js should register tab '${tabName}'`
        );
    }
    assert.ok(
        appSrc.includes('document.querySelectorAll(".tabs-bar .tab-btn[data-tab]")'),
        "bindEvents should bind click listeners for all .tabs-bar .tab-btn[data-tab] buttons"
    );
});

test("Tour Guide helpers: RAID validation, LVM dynamic sizing, initiator assignment, and plan validation", () => {
    // RAID disk-count checks
    assert.equal(H.isRaidValidForDiskCount("raidz1", 2, "zfs").valid, false);
    assert.equal(H.isRaidValidForDiskCount("raidz1", 3, "zfs").valid, true);
    assert.equal(H.isRaidValidForDiskCount("mirror", 1, "zfs").valid, false);
    assert.equal(H.isRaidValidForDiskCount("stripe", 1, "zfs").valid, true);
    assert.equal(H.isRaidValidForDiskCount("raid10", 3, "lvm").valid, false);
    assert.equal(H.isRaidValidForDiskCount("raid10", 4, "lvm").valid, true);
    assert.equal(H.isRaidValidForDiskCount("raid10", 5, "lvm").valid, false);
    assert.equal(H.isRaidValidForDiskCount("linear", 1, "lvm").valid, true);

    // LVM dynamic sizing never overflows SSD or small VGs
    const GiB = 1024 * 1024 * 1024;
    const bigSsd = H.computeTourLvmPlanSizing({
        dataUsableBytes: 4000 * GiB,
        ssdSizeBytes: 500 * GiB,
        enableCache: true,
        enableStaging: true,
    });
    assert.equal(bigSsd.stagingOnSsd, true);
    assert.equal(bigSsd.stagingSize, "120G");
    assert.equal(bigSsd.poolSize, "95%FREE");
    assert.equal(bigSsd.metaSize, "1G");
    assert.match(bigSsd.cacheSize, /^\d+%PVS$/);
    const bigCachePct = Number.parseInt(bigSsd.cacheSize, 10);
    assert.ok(bigCachePct >= 50 && bigCachePct <= 80);

    const smallSsd = H.computeTourLvmPlanSizing({
        dataUsableBytes: 2000 * GiB,
        ssdSizeBytes: 256 * GiB,
        enableCache: true,
        enableStaging: true,
    });
    assert.equal(smallSsd.stagingOnSsd, true);
    const smallStGib = Number.parseInt(smallSsd.stagingSize, 10);
    const smallCachePct = Number.parseInt(smallSsd.cacheSize, 10);
    assert.ok(smallStGib + (256 * smallCachePct) / 100 < 256, "SSD cache + staging must fit within 256 GiB");

    const tinyVgNoSsd = H.computeTourLvmPlanSizing({
        dataUsableBytes: 40 * GiB,
        ssdSizeBytes: 0,
        enableCache: false,
        enableStaging: true,
    });
    assert.equal(tinyVgNoSsd.stagingOnSsd, false);
    assert.equal(tinyVgNoSsd.metaSize, "256M");
    assert.equal(tinyVgNoSsd.poolSize, "75%FREE");
    assert.ok(Number.parseInt(tinyVgNoSsd.stagingSize, 10) <= 8);

    // Static ACL initiator assignment (numbered, custom unnumbered, 0 clones, explicit CSV)
    const numbered = H.assignTourCloneInitiators(["lv_game_pc1", "lv_game_pc3"], "");
    assert.deepEqual(numbered.perClone.lv_game_pc1, ["iqn.1991-05.com.microsoft:pc1"]);
    assert.deepEqual(numbered.perClone.lv_game_pc3, ["iqn.1991-05.com.microsoft:pc3"]);
    assert.deepEqual(numbered.masterInitiators, [
        "iqn.1991-05.com.microsoft:pc1",
        "iqn.1991-05.com.microsoft:pc3",
    ]);

    const unnumbered = H.assignTourCloneInitiators(["pc_living", "pc_bedroom"], "");
    assert.deepEqual(unnumbered.perClone.pc_living, ["iqn.1991-05.com.microsoft:pc1"]);
    assert.deepEqual(unnumbered.perClone.pc_bedroom, ["iqn.1991-05.com.microsoft:pc2"]);
    assert.equal(new Set(unnumbered.masterInitiators).size, 2);

    const zeroClones = H.assignTourCloneInitiators([], "");
    assert.deepEqual(zeroClones.masterInitiators, ["iqn.1991-05.com.microsoft:pc1"]);

    const custom = H.assignTourCloneInitiators(
        ["pc_a", "pc_b"],
        "iqn.1991-05.com.microsoft:desk1, iqn.1991-05.com.microsoft:desk1"
    );
    assert.deepEqual(custom.perClone.pc_a, ["iqn.1991-05.com.microsoft:desk1"]);
    assert.deepEqual(custom.masterInitiators, ["iqn.1991-05.com.microsoft:desk1"]);

    // Full tour plan validation
    const conflict = H.validateTourPlan(
        {
            backend: "zfs",
            devices: ["/dev/sdb", "/dev/sdb1"],
            poolName: "zpool_games",
            raid: "mirror",
            masterName: "lv_game_master",
            masterSize: "2T",
            cloneNames: ["lv_game_pc1"],
            aclMode: "demo",
        },
        [
            { value: "/dev/sdb", parentDisk: "/dev/sdb", isPartition: false },
            { value: "/dev/sdb1", parentDisk: "/dev/sdb", isPartition: true },
        ]
    );
    assert.equal(conflict.ok, false);
    assert.ok(conflict.errors.some((e) => /whole disk/i.test(e)));

    const sameDiskWarn = H.validateTourPlan(
        {
            backend: "zfs",
            devices: ["/dev/sdb1", "/dev/sdb2"],
            poolName: "zpool_games",
            raid: "mirror",
            masterName: "lv_game_master",
            masterSize: "2T",
            cloneNames: ["lv_game_pc1"],
            aclMode: "demo",
        },
        [
            { value: "/dev/sdb1", parentDisk: "/dev/sdb", isPartition: true },
            { value: "/dev/sdb2", parentDisk: "/dev/sdb", isPartition: true },
        ]
    );
    assert.equal(sameDiskWarn.ok, true);
    assert.ok(sameDiskWarn.warnings.some((w) => /physical disk/i.test(w)));

    const badRaid = H.validateTourPlan({
        backend: "zfs",
        devices: ["/dev/sdb"],
        poolName: "zpool_games",
        raid: "raidz1",
        masterName: "lv_game_master",
        masterSize: "2T",
        cloneNames: ["lv_game_pc1", "lv_game_pc1"],
        aclMode: "static",
        initiators: "not-an-iqn",
    });
    assert.equal(badRaid.ok, false);
    assert.ok(badRaid.errors.length >= 3);
});

test("dashboard_ui.js uses valid storage-raid-setup JSON schema, real telemetry keys, and valid HTML IDs", () => {
    const dashSrc = fs.readFileSync(path.join(__dirname, "dashboard_ui.js"), "utf8");
    const html = fs.readFileSync(path.join(__dirname, "index.html"), "utf8");

    // LVM tour build must send exact storage_manager.py schema keys
    assert.ok(dashSrc.includes("fast_device:"), "dashboard_ui.js must pass fast_device in cache_config");
    assert.ok(dashSrc.includes("cache_size:"), "dashboard_ui.js must pass cache_size in cache_config");
    assert.ok(dashSrc.includes('source_kind: "vg_lv"'), "dashboard_ui.js must pass source_kind in staging_config");
    assert.ok(dashSrc.includes("lv_size:"), "dashboard_ui.js must pass lv_size in staging_config");
    assert.ok(!dashSrc.includes('"vg_lv_ssd"'), "dashboard_ui.js must not send invalid source 'vg_lv_ssd'");
    assert.ok(dashSrc.includes('"--replace-clones"'), "dashboard_ui.js must replace default clones on initial tour add-clone");

    // Real telemetry field names from nas_cockpit_api.py
    assert.ok(dashSrc.includes("jobProg.net_rx_bps"), "sparkline extractor must read net_rx_bps");
    assert.ok(dashSrc.includes("jobProg.disk_read_bps"), "sparkline extractor must read disk_read_bps");
    assert.ok(dashSrc.includes("last.state"), "idle task summary must read last.state");
    assert.ok(dashSrc.includes("ai.decisions"), "AI dashboard pill must read ai.decisions.advisory_logged");

    // Every static el("...") ID referenced in dashboard_ui.js must exist in index.html
    const missingIds = [];
    for (const m of dashSrc.matchAll(/\bel\("([a-zA-Z0-9_-]+)"\)/g)) {
        const id = m[1];
        if (!html.includes(`id="${id}"`)) {
            missingIds.push(id);
        }
    }
    assert.deepEqual(missingIds, [], "All static element IDs in dashboard_ui.js must exist in index.html");
});

test("per-client I/O display and shared cache summaries are consistent", () => {
    assert.equal(H.formatLatencyMs(null), "—");
    assert.equal(H.formatLatencyMs(0), "0.000 ms");
    assert.equal(H.formatLatencyMs(0.42), "0.420 ms");
    assert.equal(H.formatLatencyMs(4.2), "4.20 ms");
    assert.equal(H.formatLatencyMs(42), "42.0 ms");
    assert.equal(H.formatLatencyMs(1200), "1.20 s");
    assert.equal(H.formatLatencyPair(3.2, null), "R 3.20 ms · W —");

    const disp = H.buildCloneIoDisplay({
        available: true,
        read_bytes_per_sec: 1024 * 1024,
        write_bytes_per_sec: 512 * 1024,
        read_iops: 120,
        write_iops: 30,
        total_iops: 150,
        avg_read_latency_ms: 2.5,
        avg_write_latency_ms: 8,
        avg_total_latency_ms: 3.6,
        queue_depth: 4,
        avg_1m: {
            read_bytes_per_sec: 1024,
            write_bytes_per_sec: 2048,
            window_sec: 42,
        },
    });
    assert.match(disp.rwText, /R 1\.00 MB\/s/);
    assert.match(disp.rwText, /W 512 KB\/s/);
    assert.equal(disp.iopsText, "150");
    assert.equal(disp.latencyText, "3.60 ms");
    assert.match(disp.avg1mText, /R 1\.00 KB\/s/);
    assert.equal(disp.queueText, "4");

    const missing = H.buildCloneIoDisplay({ available: false, error: "missing" });
    assert.equal(missing.available, false);
    assert.equal(missing.rwText, "—");
    assert.equal(missing.error, "missing");

    assert.match(
        H.formatSharedCacheTelemetry({
            backend: "zfs-arc",
            available: true,
            read_hit_percent: 93.2,
            read_misses: 1200,
            l2_present: true,
            l2_hit_percent: 42.5,
            interval_ready: true,
        }),
        /L2ARC hit 42\.5%/
    );
    assert.match(
        H.formatSharedCacheTelemetry({ backend: "none", available: false }),
        /No shared read cache/
    );
    assert.match(
        H.formatSharedCacheTelemetry({
            backend: "lvm-dm-cache",
            available: true,
            mode: "writethrough",
            read_hit_percent: 88.0,
            write_hit_percent: 10.0,
            dirty_blocks: 0,
        }),
        /LVM dm-cache \(writethrough\)/
    );
});

test("app.js renderMasterIscsiControls calls cannot recurse or use undefined st", () => {
    const src = fs.readFileSync(path.join(__dirname, "app.js"), "utf8");
    const lines = src.split(/\r?\n/);
    let currentFn = "";
    let currentParams = "";
    const errors = [];

    for (const line of lines) {
        const fnMatch = line.match(/^\s*(?:async\s+)?function\s+(\w+)\s*\(([^)]*)\)/);
        if (fnMatch) {
            currentFn = fnMatch[1];
            currentParams = fnMatch[2];
            continue;
        }
        if (!line.includes("renderMasterIscsiControls(")) continue;
        if (currentFn === "renderMasterIscsiControls") {
            errors.push(`recursive call inside renderMasterIscsiControls: ${line.trim()}`);
        }
        if (/\brenderMasterIscsiControls\s*\(\s*st\s*\)/.test(line) && !/\bst\b/.test(currentParams)) {
            errors.push(`${currentFn || "<top-level>"} references undefined st: ${line.trim()}`);
        }
    }
    assert.deepEqual(errors, []);

    const iscsiFn = src.match(/function renderMasterIscsiControls\(st\) \{[\s\S]{0,120}/);
    assert.ok(iscsiFn && /if \(!st\)/.test(iscsiFn[0]), "renderMasterIscsiControls must guard null status");
});

test("summarizeCloneBootAutostart hides when no clones exist and reflects reboot readiness when clones exist", () => {
    const html = fs.readFileSync(path.join(__dirname, "index.html"), "utf8");
    const appSrc = fs.readFileSync(path.join(__dirname, "app.js"), "utf8");
    for (const id of [
        "clones-boot-autostart-bar",
        "chk-clones-boot-autostart",
        "clones-boot-autostart-pill",
        "clones-boot-autostart-detail",
    ]) {
        assert.ok(html.includes(`id="${id}"`), `index.html missing #${id}`);
        assert.ok(appSrc.includes(`"${id}"`), `app.js dom list missing "${id}"`);
    }

    const noClones = H.summarizeCloneBootAutostart(
        { supported: true, ready: false },
        [{ clone_lv: "lv_game_pc1", lv_exists: false }],
        true,
        false
    );
    assert.equal(noClones.visible, false);

    const readyLvm = H.summarizeCloneBootAutostart(
        {
            supported: true,
            ready: true,
            service_unit: "rtslib-fb-targetctl.service",
            storage_backend: "lvm",
            issues: [],
            warnings: [],
        },
        [{ clone_lv: "lv_game_pc1", lv_exists: true }],
        true,
        false
    );
    assert.equal(readyLvm.visible, true);
    assert.equal(readyLvm.checked, true);
    assert.equal(readyLvm.disabled, false);
    assert.equal(readyLvm.pillText, "Enabled");
    assert.equal(readyLvm.pillVariant, "ok");

    const needsSetupZfs = H.summarizeCloneBootAutostart(
        {
            supported: true,
            ready: false,
            user_disabled: false,
            service_unit: "rtslib-fb-targetctl.service",
            storage_backend: "zfs",
            issues: ["rtslib-fb-targetctl.service is disabled (not enabled at boot)"],
            warnings: [],
        },
        [{ clone_lv: "pc1", lv_exists: true }],
        true,
        false
    );
    assert.equal(needsSetupZfs.visible, true);
    assert.equal(needsSetupZfs.checked, false);
    assert.equal(needsSetupZfs.pillText, "Needs setup");
    assert.equal(needsSetupZfs.pillVariant, "warn");
    assert.match(needsSetupZfs.detailText, /rtslib-fb-targetctl\.service/);

    const userOff = H.summarizeCloneBootAutostart(
        {
            supported: true,
            ready: false,
            user_disabled: true,
            service_unit: "rtslib-fb-targetctl.service",
            storage_backend: "lvm",
            issues: ["rtslib-fb-targetctl.service is disabled"],
            warnings: [],
        },
        [{ clone_lv: "lv_game_pc1", lv_exists: true }],
        false,
        false
    );
    assert.equal(userOff.visible, true);
    assert.equal(userOff.checked, false);
    assert.equal(userOff.disabled, true);
    assert.equal(userOff.pillText, "Disabled");
    assert.equal(userOff.pillVariant, "neutral");
});
