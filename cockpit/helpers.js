(function (root, factory) {
    if (typeof module === "object" && module.exports) {
        module.exports = factory();
    } else {
        root.NasUpdaterHelpers = factory();
    }
}(typeof globalThis !== "undefined" ? globalThis : this, function () {
    "use strict";

    const TIME_12H_RE = /^(\d{1,2})(?::(\d{2}))?\s*([aApP][mM])$/;
    const TIME_24H_RE = /^(\d{1,2})(?::(\d{2}))?$/;
    const CLONE_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9._+-]*$/;
    const STEAM_BRANCH_RE = /^[A-Za-z0-9._+-]{1,64}$/;
    const HOYO_BIZ_RE = /^[A-Za-z0-9_+-]{2,64}$/;
    const VALID_TABS = new Set(["clones", "games", "updates", "settings"]);

    function pad2(num) {
        return String(num).padStart(2, "0");
    }

    function parseSingleTime(token) {
        const cleaned = String(token || "").trim();
        if (!cleaned) {
            throw new Error("Empty time entry in schedule list.");
        }

        const m12 = TIME_12H_RE.exec(cleaned);
        if (m12) {
            let hour = Number.parseInt(m12[1], 10);
            const minute = Number.parseInt(m12[2] || "0", 10);
            const ampm = m12[3].toLowerCase();

            if (hour < 1 || hour > 12) {
                throw new Error(
                    `Invalid 12-hour time '${token}': hour must be between 1 and 12.`
                );
            }
            if (minute < 0 || minute > 59) {
                throw new Error(
                    `Invalid time '${token}': minute must be between 00 and 59.`
                );
            }
            if (ampm === "am") {
                hour = hour === 12 ? 0 : hour;
            } else {
                hour = hour === 12 ? 12 : hour + 12;
            }
            return `${pad2(hour)}:${pad2(minute)}`;
        }

        const m24 = TIME_24H_RE.exec(cleaned);
        if (m24) {
            const hour = Number.parseInt(m24[1], 10);
            const minute = Number.parseInt(m24[2] || "0", 10);
            if (hour < 0 || hour > 23) {
                throw new Error(
                    `Invalid 24-hour time '${token}': hour must be between 0 and 23.`
                );
            }
            if (minute < 0 || minute > 59) {
                throw new Error(
                    `Invalid time '${token}': minute must be between 00 and 59.`
                );
            }
            return `${pad2(hour)}:${pad2(minute)}`;
        }

        throw new Error(
            `Invalid schedule time '${token}' (expected e.g. '04:00', '4', '4AM', or '6:30 PM').`
        );
    }

    function parseScheduleTimes(raw) {
        if (typeof raw !== "string") {
            throw new Error("Schedule times must be a string.");
        }
        const parts = raw.split(",").map((p) => p.trim());
        while (parts.length > 0 && parts[parts.length - 1] === "") {
            parts.pop();
        }
        if (parts.length === 0 || parts.some((p) => p === "")) {
            throw new Error(
                `Invalid schedule times '${raw}': expected comma-separated times like '04:00,06:00,08:00'.`
            );
        }
        const unique = new Set(parts.map(parseSingleTime));
        return Array.from(unique).sort();
    }

    function formatSystemdOnCalendar(times) {
        if (!Array.isArray(times) || times.length === 0) {
            throw new Error("At least one schedule time is required.");
        }
        const normalized = Array.from(new Set(times.map(parseSingleTime))).sort();
        const byMin = new Map();
        for (const item of normalized) {
            const parts = item.split(":");
            const hh = parts[0];
            const mm = parts[1];
            if (!byMin.has(mm)) {
                byMin.set(mm, []);
            }
            byMin.get(mm).push(hh);
        }
        const sortedEntries = Array.from(byMin.entries()).sort((a, b) => {
            const minDiff = Number.parseInt(a[0], 10) - Number.parseInt(b[0], 10);
            if (minDiff !== 0) {
                return minDiff;
            }
            return a[1].join(",").localeCompare(b[1].join(","));
        });
        return sortedEntries.map(([mm, hours]) => `*-*-* ${hours.join(",")}:${mm}:00`);
    }

    function validateWatcherTiming(input) {
        const errors = [];
        const rawDelay = input && input.disconnectDelay;
        const rawPoll = input && input.pollInterval;
        const rawRetry = input && input.lockRetry;
        const rawClones = input && input.watchClones;

        const disconnectDelay = Number(rawDelay);
        if (
            rawDelay === "" ||
            rawDelay === null ||
            rawDelay === undefined ||
            !Number.isFinite(disconnectDelay) ||
            disconnectDelay < 0
        ) {
            errors.push("Disconnect delay must be a number >= 0 seconds.");
        }

        const pollInterval = Number(rawPoll);
        if (
            rawPoll === "" ||
            rawPoll === null ||
            rawPoll === undefined ||
            !Number.isFinite(pollInterval) ||
            pollInterval <= 0
        ) {
            errors.push("Poll interval must be a number > 0 seconds.");
        }

        const lockRetry = Number(rawRetry);
        if (
            rawRetry === "" ||
            rawRetry === null ||
            rawRetry === undefined ||
            !Number.isFinite(lockRetry) ||
            lockRetry <= 0
        ) {
            errors.push("Lock retry interval must be a number > 0 seconds.");
        }

        const cloneTokens = Array.isArray(rawClones)
            ? rawClones.map((c) => String(c || "").trim()).filter(Boolean)
            : String(rawClones || "")
                .split(",")
                .map((c) => c.trim())
                .filter(Boolean);

        const dedupedClones = [];
        const seenClones = new Set();
        if (cloneTokens.length === 0) {
            errors.push("Watch clones must specify at least one LV name.");
        } else {
            for (const name of cloneTokens) {
                if (!CLONE_NAME_RE.test(name)) {
                    errors.push(
                        `Invalid clone LV name '${name}'. Use letters, digits, '.', '_', '+', or '-' (not starting with '-').`
                    );
                } else if (!seenClones.has(name)) {
                    seenClones.add(name);
                    dedupedClones.push(name);
                }
            }
        }

        return {
            ok: errors.length === 0,
            errors,
            normalized: {
                disconnectDelay,
                pollInterval,
                lockRetry,
                watchClones: dedupedClones,
            },
        };
    }

    function classifyThinpoolPercent(pct, limitPct) {
        if (pct === null || pct === undefined || pct === "") {
            return "unknown";
        }
        const val = Number(pct);
        if (!Number.isFinite(val)) {
            return "unknown";
        }
        const limit = Number.isFinite(Number(limitPct)) ? Number(limitPct) : 95;
        if (val >= limit) {
            return "danger";
        }
        if (val >= 80) {
            return "warn";
        }
        return "ok";
    }

    function formatRelativeTime(targetEpochMs, nowEpochMs) {
        if (targetEpochMs === null || targetEpochMs === undefined || targetEpochMs === "") {
            return "-";
        }
        const target = Number(targetEpochMs);
        const now = nowEpochMs === undefined ? Date.now() : Number(nowEpochMs);
        if (!Number.isFinite(target) || !Number.isFinite(now)) {
            return "-";
        }

        const diff = target - now;
        const absMs = Math.abs(diff);
        const totalMinutes = Math.floor(absMs / 60000);
        const isFuture = diff >= 0;

        if (totalMinutes < 1) {
            return isFuture ? "in < 1m" : "< 1m ago";
        }

        let label;
        if (totalMinutes < 60) {
            label = `${totalMinutes}m`;
        } else if (totalMinutes < 1440) {
            const hours = Math.floor(totalMinutes / 60);
            const mins = totalMinutes % 60;
            label = mins > 0 ? `${hours}h ${mins}m` : `${hours}h`;
        } else {
            const days = Math.floor(totalMinutes / 1440);
            const hours = Math.floor((totalMinutes % 1440) / 60);
            label = hours > 0 ? `${days}d ${hours}h` : `${days}d`;
        }

        return isFuture ? `in ${label}` : `${label} ago`;
    }

    function formatBytes(bytes) {
        if (bytes === null || bytes === undefined || bytes === "") {
            return "-";
        }
        const n = Number(bytes);
        if (!Number.isFinite(n) || n < 0) {
            return "-";
        }
        if (n < 1024) {
            return `${Math.round(n)} B`;
        }
        if (n < 1024 * 1024) {
            return `${(n / 1024).toFixed(1)} KiB`;
        }
        if (n < 1024 * 1024 * 1024) {
            return `${(n / (1024 * 1024)).toFixed(1)} MiB`;
        }
        return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GiB`;
    }

    function resolveTabFromLocation(pathInput) {
        let segments = [];
        if (Array.isArray(pathInput)) {
            segments = pathInput;
        } else if (typeof pathInput === "string") {
            segments = pathInput.replace(/^#?\/?/, "").split("/");
        }
        const first = String(segments[0] || "").trim().toLowerCase();
        return VALID_TABS.has(first) ? first : "clones";
    }

    function formatCockpitError(err) {
        if (!err) {
            return "Unknown error";
        }
        if (typeof err === "string") {
            return err;
        }
        if (err.problem === "access-denied") {
            return "Administrative privileges required. Enable Administrative Access in Cockpit and try again.";
        }
        if (err.problem === "not-found") {
            return "Required backend command or script was not found on the host.";
        }
        if (err.problem === "terminated") {
            return "The background command was terminated before finishing.";
        }
        if (err.error) {
            return err.detail ? `${err.error} (${err.detail})` : String(err.error);
        }
        if (err.message) {
            return String(err.message);
        }
        if (err.problem) {
            return String(err.problem);
        }
        return String(err);
    }

    function parseSteamAppIds(raw, options) {
        const opts = options || {};
        const parts = String(raw || "")
            .split(",")
            .map((p) => p.trim())
            .filter(Boolean);
        if (parts.length === 0) {
            throw new Error("Enter at least one numeric Steam AppID.");
        }
        if (opts.single && parts.length !== 1) {
            throw new Error("Expected a single numeric Steam AppID.");
        }
        const deduped = [];
        const seen = new Set();
        for (const part of parts) {
            if (!/^\d+$/.test(part) || Number(part) <= 0) {
                throw new Error(`Invalid Steam AppID '${part}': must be a positive integer.`);
            }
            if (opts.forbidSharedRedist && part === "228980") {
                throw new Error(
                    "Refusing to uninstall Steamworks Common Redistributables (AppID 228980)."
                );
            }
            if (!seen.has(part)) {
                seen.add(part);
                deduped.push(part);
            }
        }
        return deduped;
    }

    function validateSteamBranch(raw) {
        const cleaned = String(raw || "").trim();
        if (!STEAM_BRANCH_RE.test(cleaned)) {
            throw new Error(
                `Invalid Steam branch '${raw}'. Use 1-64 characters (letters, digits, '.', '_', '+', '-').`
            );
        }
        return cleaned;
    }

    function validateHoyoBiz(raw) {
        const cleaned = String(raw || "").trim();
        if (!HOYO_BIZ_RE.test(cleaned)) {
            throw new Error(
                `Invalid HoYoPlay game ID '${raw}' (e.g. nap_global, hk4e_global, hkrpg_global).`
            );
        }
        return cleaned;
    }

    return {
        parseScheduleTimes,
        formatSystemdOnCalendar,
        validateWatcherTiming,
        classifyThinpoolPercent,
        formatRelativeTime,
        formatBytes,
        resolveTabFromLocation,
        formatCockpitError,
        parseSteamAppIds,
        validateSteamBranch,
        validateHoyoBiz,
    };
}));
