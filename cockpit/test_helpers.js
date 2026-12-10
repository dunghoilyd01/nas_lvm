"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");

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
});

test("classifyThinpoolPercent thresholds", () => {
    assert.equal(H.classifyThinpoolPercent(null, 95), "unknown");
    assert.equal(H.classifyThinpoolPercent(47.5, 95), "ok");
    assert.equal(H.classifyThinpoolPercent(80, 95), "warn");
    assert.equal(H.classifyThinpoolPercent(94.9, 95), "warn");
    assert.equal(H.classifyThinpoolPercent(95.0, 95), "danger");
    assert.equal(H.classifyThinpoolPercent(88.0, 85), "danger");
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
    assert.equal(H.resolveTabFromLocation([]), "clones");
    assert.equal(H.resolveTabFromLocation(["steam"]), "steam");
    assert.equal(H.resolveTabFromLocation(["hoyo"]), "hoyo");
    assert.equal(H.resolveTabFromLocation(["vm"]), "vm");
    assert.equal(H.resolveTabFromLocation(["games"]), "steam");
    assert.equal(H.resolveTabFromLocation(["updates"]), "updates");
    assert.equal(H.resolveTabFromLocation(["settings"]), "settings");
    assert.equal(H.resolveTabFromLocation(["unknown"]), "clones");
    assert.equal(H.resolveTabFromLocation("#/games"), "steam");
    assert.equal(H.resolveTabFromLocation("#/vm"), "vm");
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
