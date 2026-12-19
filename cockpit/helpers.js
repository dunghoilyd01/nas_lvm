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
    const VALID_STEAM_SORTS = new Set(["popular", "reviews", "released", "name"]);
    const VALID_STEAM_TAGS = new Set([
        "",
        "action",
        "fps",
        "rpg",
        "strategy",
        "multiplayer",
        "coop",
        "anime",
    ]);
    const VALID_TABS = new Set([
        "clones",
        "clone-changes",
        "steam",
        "hoyo",
        "vm",
        "updates",
        "settings",
        "storage",
    ]);
    const CUSTOM_STEAM_BRANCH_VALUE = "__custom__";
    const WATCHER_SLIDER_MIN_SEC = 5;
    const WATCHER_SLIDER_MAX_SEC = 900;

    function pad2(num) {
        return String(num).padStart(2, "0");
    }

    function formatCleanDecimal(num) {
        const val = Number(num);
        if (!Number.isFinite(val)) {
            return "";
        }
        const rounded = Math.round(val * 10000) / 10000;
        return Number.isInteger(rounded) ? String(rounded) : String(rounded);
    }

    function normalizeDurationUnit(unit) {
        const cleaned = String(unit === undefined || unit === null ? "sec" : unit)
            .trim()
            .toLowerCase();
        if (cleaned === "" || cleaned === "sec" || cleaned === "s" || cleaned === "second" || cleaned === "seconds") {
            return "sec";
        }
        if (cleaned === "min" || cleaned === "m" || cleaned === "minute" || cleaned === "minutes") {
            return "min";
        }
        throw new Error(`Unsupported duration unit '${unit}'. Expected 'sec' or 'min'.`);
    }

    function convertDurationToSeconds(rawValue, unit) {
        const normUnit = normalizeDurationUnit(unit);
        if (rawValue === "" || rawValue === null || rawValue === undefined) {
            return NaN;
        }
        if (typeof rawValue === "string" && rawValue.trim() === "") {
            return NaN;
        }
        const num = Number(rawValue);
        if (!Number.isFinite(num)) {
            return NaN;
        }
        if (normUnit === "min") {
            return Math.round(num * 60 * 10000) / 10000;
        }
        return num;
    }

    function splitSecondsForUnitInput(seconds) {
        const sec = Number(seconds);
        if (!Number.isFinite(sec) || sec < 0) {
            return { value: "", unit: "sec" };
        }
        if (sec >= 60 && Math.abs(sec % 60) < 1e-6) {
            return { value: String(Math.round(sec / 60)), unit: "min" };
        }
        return { value: formatCleanDecimal(sec), unit: "sec" };
    }

    function convertDurationInputBetweenUnits(rawValue, fromUnit, toUnit) {
        const srcUnit = normalizeDurationUnit(fromUnit);
        const dstUnit = normalizeDurationUnit(toUnit);
        const cleaned = String(rawValue === undefined || rawValue === null ? "" : rawValue).trim();
        if (srcUnit === dstUnit || cleaned === "") {
            return cleaned;
        }
        const sec = convertDurationToSeconds(cleaned, srcUnit);
        if (!Number.isFinite(sec)) {
            return cleaned;
        }
        if (dstUnit === "min") {
            return formatCleanDecimal(sec / 60);
        }
        return formatCleanDecimal(sec);
    }

    function clampWatcherSliderSec(seconds) {
        const sec = Number(seconds);
        if (!Number.isFinite(sec)) {
            return WATCHER_SLIDER_MIN_SEC;
        }
        return Math.min(WATCHER_SLIDER_MAX_SEC, Math.max(WATCHER_SLIDER_MIN_SEC, sec));
    }

    function formatDurationShort(seconds) {
        const sec = Number(seconds);
        if (seconds === "" || seconds === null || seconds === undefined || !Number.isFinite(sec) || sec < 0) {
            return "-";
        }
        if (sec === 0) {
            return "0s";
        }
        if (sec < 60) {
            return `${formatCleanDecimal(sec)}s`;
        }
        if (sec < 3600) {
            let mins = Math.floor(sec / 60);
            let rem = Math.round((sec - mins * 60) * 1000) / 1000;
            if (rem >= 60) {
                mins += 1;
                rem = 0;
            }
            return rem > 0 ? `${mins}m ${formatCleanDecimal(rem)}s` : `${mins}m`;
        }
        let hours = Math.floor(sec / 3600);
        const afterH = Math.round((sec - hours * 3600) * 1000) / 1000;
        let mins = Math.floor(afterH / 60);
        let rem = Math.round((afterH - mins * 60) * 1000) / 1000;
        if (rem >= 60) {
            mins += 1;
            rem = 0;
        }
        if (mins >= 60) {
            hours += 1;
            mins = 0;
        }
        const parts = [`${hours}h`];
        if (mins > 0) {
            parts.push(`${mins}m`);
        }
        if (rem > 0) {
            parts.push(`${formatCleanDecimal(rem)}s`);
        }
        return parts.join(" ");
    }

    function formatDurationWithSeconds(seconds) {
        const shortLabel = formatDurationShort(seconds);
        if (shortLabel === "-") {
            return "-";
        }
        const sec = Number(seconds);
        if (sec < 60) {
            return shortLabel;
        }
        return `${shortLabel} (${formatCleanDecimal(sec)}s)`;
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

    const ALLOWED_UPDATE_INTERVALS_MIN = Object.freeze([
        5, 10, 15, 20, 30, 60, 120, 180, 240, 360, 480, 720, 1440,
    ]);
    const INTERVAL_RE = /^(\d+)\s*(m|min|mins|minute|minutes|h|hr|hrs|hour|hours)?$/i;

    function parseIntervalMinutes(raw) {
        if (typeof raw === "boolean") {
            throw new Error(
                `Invalid update interval '${String(raw)}'. Allowed values (minutes): ${ALLOWED_UPDATE_INTERVALS_MIN.join(", ")}.`
            );
        }
        let minutes;
        if (typeof raw === "number") {
            if (!Number.isInteger(raw)) {
                throw new Error(
                    `Invalid update interval '${String(raw)}'. Allowed values (minutes): ${ALLOWED_UPDATE_INTERVALS_MIN.join(", ")}.`
                );
            }
            minutes = raw;
        } else if (typeof raw === "string") {
            const cleaned = raw.trim();
            if (!cleaned) {
                throw new Error(
                    `Invalid update interval '${raw}'. Allowed values (minutes): ${ALLOWED_UPDATE_INTERVALS_MIN.join(", ")}.`
                );
            }
            const m = INTERVAL_RE.exec(cleaned);
            if (!m) {
                throw new Error(
                    `Invalid update interval '${raw}' (expected e.g. '10', '10m', '1h'). Allowed values (minutes): ${ALLOWED_UPDATE_INTERVALS_MIN.join(", ")}.`
                );
            }
            const num = Number.parseInt(m[1], 10);
            const unit = (m[2] || "m").toLowerCase();
            minutes = unit.startsWith("h") ? num * 60 : num;
        } else {
            throw new Error(
                `Invalid update interval '${String(raw)}'. Allowed values (minutes): ${ALLOWED_UPDATE_INTERVALS_MIN.join(", ")}.`
            );
        }

        if (!ALLOWED_UPDATE_INTERVALS_MIN.includes(minutes)) {
            throw new Error(
                `Unsupported update interval ${minutes} minute(s). Allowed values (minutes): ${ALLOWED_UPDATE_INTERVALS_MIN.join(", ")}.`
            );
        }
        return minutes;
    }

    function formatSystemdIntervalCalendar(minutes) {
        const mins = parseIntervalMinutes(minutes);
        if (mins < 60) {
            return `*-*-* *:00/${String(mins).padStart(2, "0")}:00`;
        }
        if (mins === 1440) {
            return "*-*-* 00:00:00";
        }
        const hours = Math.floor(mins / 60);
        return `*-*-* 00/${String(hours).padStart(2, "0")}:00:00`;
    }

    function formatIntervalLabel(minutes) {
        const mins = parseIntervalMinutes(minutes);
        if (mins < 60) {
            return `${mins} min`;
        }
        return `${mins / 60} h`;
    }

    function validateWatcherTiming(input) {
        const errors = [];
        const rawDelay = input && input.disconnectDelay;
        const delayUnit = (input && input.disconnectDelayUnit) || "sec";
        const rawPoll = input && input.pollInterval;
        const pollUnit = (input && input.pollIntervalUnit) || "sec";
        const rawRetry = input && input.lockRetry;
        const retryUnit = (input && input.lockRetryUnit) || "sec";
        const rawClones = input && input.watchClones;

        const disconnectDelay = convertDurationToSeconds(rawDelay, delayUnit);
        if (!Number.isFinite(disconnectDelay) || disconnectDelay < 0) {
            errors.push("Disconnect delay must be a number >= 0 seconds.");
        }

        const pollInterval = convertDurationToSeconds(rawPoll, pollUnit);
        if (!Number.isFinite(pollInterval) || pollInterval <= 0) {
            errors.push("Poll interval must be a number > 0 seconds.");
        }

        const lockRetry = convertDurationToSeconds(rawRetry, retryUnit);
        if (!Number.isFinite(lockRetry) || lockRetry <= 0) {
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

    function formatRate(bytesPerSec) {
        if (bytesPerSec === null || bytesPerSec === undefined || bytesPerSec === "") {
            return "-";
        }
        const n = Number(bytesPerSec);
        if (!Number.isFinite(n) || n < 0) {
            return "-";
        }
        return `${formatBytes(n)}/s`;
    }

    function resolveTabFromLocation(pathInput) {
        let segments = [];
        if (Array.isArray(pathInput)) {
            segments = pathInput;
        } else if (typeof pathInput === "string") {
            segments = pathInput.replace(/^#?\/?/, "").split("/");
        }
        const raw = String(segments[0] || "").trim().toLowerCase();
        const first = raw === "games" ? "steam" : (raw === "disks" ? "storage" : raw);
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

    function validateSteamBetaPassword(raw) {
        const cleaned = String(raw || "").trim();
        if (!cleaned) {
            return "";
        }
        if (cleaned.length > 128 || /["\r\n\0]/.test(cleaned)) {
            throw new Error(
                "Invalid Steam beta password (must be <= 128 characters without quotes or newlines)."
            );
        }
        return cleaned;
    }

    function extractPrimarySteamAppId(raw) {
        const parts = String(raw || "")
            .split(",")
            .map((p) => p.trim())
            .filter(Boolean);
        if (parts.length === 0) {
            return null;
        }
        for (const part of parts) {
            if (!/^\d+$/.test(part) || Number(part) <= 0) {
                return null;
            }
        }
        return parts[0];
    }

    function formatSteamBranchOptionLabel(branchObj, currentBranch) {
        const b = branchObj || {};
        const name = String(b.name || "").trim();
        const details = [];
        if (b.buildid) {
            details.push(`build ${b.buildid}`);
        }
        if (b.description) {
            const desc = String(b.description).trim();
            details.push(desc.length > 44 ? `${desc.slice(0, 41)}...` : desc);
        }
        let label = details.length > 0 ? `${name} — ${details.join(" · ")}` : name;
        if (b.pwdrequired) {
            label += " [Password]";
        }
        if (currentBranch && name.toLowerCase() === String(currentBranch).trim().toLowerCase()) {
            label += " [Current]";
        }
        return label;
    }

    function formatSteamBranchSummary(branchObj) {
        if (!branchObj || !branchObj.name) {
            return "";
        }
        const parts = [`Branch: ${branchObj.name}`];
        if (branchObj.buildid) {
            parts.push(`Build: ${branchObj.buildid}`);
        }
        if (branchObj.updated_utc) {
            parts.push(`Updated: ${branchObj.updated_utc}`);
        }
        if (branchObj.description) {
            parts.push(String(branchObj.description).trim());
        }
        if (branchObj.pwdrequired) {
            parts.push("Beta password required");
        }
        return parts.join(" · ");
    }

    function buildSteamBranchSelectModel(branches, currentBranch, selectedBranch) {
        const list = Array.isArray(branches) ? branches : [];
        const seenLower = new Set();
        const normalized = [];

        for (const entry of list) {
            if (!entry || !entry.name) {
                continue;
            }
            const name = String(entry.name).trim();
            const key = name.toLowerCase();
            if (!name || seenLower.has(key)) {
                continue;
            }
            seenLower.add(key);
            normalized.push({
                name,
                buildid: entry.buildid ? String(entry.buildid) : null,
                description: entry.description ? String(entry.description) : "",
                updated_utc: entry.updated_utc ? String(entry.updated_utc) : "",
                pwdrequired: Boolean(entry.pwdrequired),
                synthetic: Boolean(entry.synthetic),
            });
        }

        if (!seenLower.has("public")) {
            seenLower.add("public");
            normalized.unshift({
                name: "public",
                buildid: null,
                description: "Default release",
                updated_utc: "",
                pwdrequired: false,
                synthetic: true,
            });
        }

        const curClean = String(currentBranch || "").trim();
        if (curClean && !seenLower.has(curClean.toLowerCase())) {
            seenLower.add(curClean.toLowerCase());
            normalized.push({
                name: curClean,
                buildid: null,
                description: "Currently installed branch",
                updated_utc: "",
                pwdrequired: false,
                synthetic: true,
            });
        }

        const options = normalized.map((branchObj) => ({
            value: branchObj.name,
            label: formatSteamBranchOptionLabel(branchObj, curClean),
            branch: branchObj,
        }));
        options.push({
            value: CUSTOM_STEAM_BRANCH_VALUE,
            label: "Custom / unlisted branch...",
            branch: null,
        });

        const desired = String(selectedBranch || curClean || "public").trim() || "public";
        const matched = normalized.find((b) => b.name.toLowerCase() === desired.toLowerCase()) || null;
        const selectValue = matched ? matched.name : CUSTOM_STEAM_BRANCH_VALUE;

        return {
            options,
            selectValue,
            matchedBranch: matched,
            isCustom: selectValue === CUSTOM_STEAM_BRANCH_VALUE,
        };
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

    function buildSteamDlcInstallAppIds(parentAppid, selectedDlcIds, parentInstalled) {
        const [parent] = parseSteamAppIds(parentAppid, { single: true });
        const rawList = Array.isArray(selectedDlcIds) ? selectedDlcIds : [];
        const dedupedDlcs = [];
        const seen = new Set();

        for (const item of rawList) {
            const cleaned = String(item || "").trim();
            if (!cleaned) {
                continue;
            }
            if (!/^\d+$/.test(cleaned) || Number(cleaned) <= 0) {
                throw new Error(`Invalid Steam DLC AppID '${cleaned}': must be a positive integer.`);
            }
            if (!seen.has(cleaned)) {
                seen.add(cleaned);
                dedupedDlcs.push(cleaned);
            }
        }

        if (parentInstalled && dedupedDlcs.length === 0) {
            throw new Error("Select at least one DLC to install.");
        }

        if (parentInstalled) {
            return dedupedDlcs;
        }

        const combined = [parent];
        for (const dlcId of dedupedDlcs) {
            if (dlcId !== parent) {
                combined.push(dlcId);
            }
        }
        return combined;
    }

    function validateSteamBrowseOptions(opts) {
        const input = opts || {};
        const query = String(input.query || "").trim();
        if (query.length > 120) {
            throw new Error("Steam Store search query must be 120 characters or fewer.");
        }

        const sort = String(input.sort || "popular").trim().toLowerCase();
        if (!VALID_STEAM_SORTS.has(sort)) {
            throw new Error(`Invalid Steam browse sort '${input.sort}'.`);
        }

        const tag = String(input.tag || "").trim().toLowerCase();
        const isNumericTag = /^\d+$/.test(tag) && Number(tag) > 0;
        if (!VALID_STEAM_TAGS.has(tag) && !isNumericTag) {
            throw new Error(`Invalid Steam genre tag '${input.tag}'.`);
        }

        const rawStart = input.start === undefined ? 0 : Number(input.start);
        if (!Number.isFinite(rawStart) || rawStart < 0) {
            throw new Error("Steam browse start offset must be >= 0.");
        }
        const start = Math.floor(rawStart);

        const rawCount = input.count === undefined ? 25 : Number(input.count);
        if (!Number.isFinite(rawCount) || rawCount < 1) {
            throw new Error("Steam browse page size must be >= 1.");
        }
        const count = Math.min(50, Math.max(1, Math.floor(rawCount)));

        return {
            query,
            freeOnly: input.freeOnly === undefined ? true : Boolean(input.freeOnly),
            sort,
            tag,
            start,
            count,
        };
    }

    function buildSteamModifyAppIds(baseAppid, extraRaw) {
        const [base] = parseSteamAppIds(baseAppid, { single: true });
        const cleanedExtra = String(extraRaw || "").trim();
        if (!cleanedExtra) {
            return [base];
        }
        const extraIds = parseSteamAppIds(cleanedExtra, { single: false });
        return buildSteamDlcInstallAppIds(base, extraIds, false);
    }

    function filterSteamDlcs(dlcs, showPaid) {
        const list = Array.isArray(dlcs) ? dlcs : [];
        if (showPaid) {
            return list;
        }
        return list.filter((d) => Boolean(d && d.is_free === true));
    }

    const STEAM_LANGUAGE_LABELS = {
        english: "English (english)",
        tchinese: "Traditional Chinese (tchinese)",
        schinese: "Simplified Chinese (schinese)",
        japanese: "Japanese (japanese)",
        koreana: "Korean (koreana)",
        french: "French (french)",
        german: "German (german)",
        spanish: "Spanish (spanish)",
        latam: "Spanish - Latin America (latam)",
        brazilian: "Portuguese - Brazil (brazilian)",
        portuguese: "Portuguese (portuguese)",
        russian: "Russian (russian)",
        thai: "Thai (thai)",
        vietnamese: "Vietnamese (vietnamese)",
        indonesian: "Indonesian (indonesian)",
    };

    function validateSteamLanguage(raw) {
        const cleaned = String(raw || "").trim().toLowerCase();
        if (!cleaned) {
            return "";
        }
        if (!/^[a-z0-9_-]{1,32}$/.test(cleaned)) {
            throw new Error(
                `Invalid Steam language "${raw}". Expected letters, digits, '-' or '_' (e.g. english, japanese, tchinese).`
            );
        }
        return cleaned;
    }

    function formatSteamLanguageLabel(code) {
        const norm = String(code || "").trim().toLowerCase();
        if (!norm) {
            return "Auto / Default";
        }
        return STEAM_LANGUAGE_LABELS[norm] || norm;
    }

    function buildSteamLanguageChoices(data, currentLang, settings) {
        const opts = settings || {};
        const source = data || {};
        const requiresLang = Boolean(source.requires_language);
        const depots = Array.isArray(source.language_depots)
            ? source.language_depots.filter((entry) => entry && entry.language)
            : [];
        const depotByLanguage = new Map();
        for (const entry of depots) {
            const lang = String(entry.language).trim().toLowerCase();
            if (lang && !depotByLanguage.has(lang)) {
                depotByLanguage.set(lang, entry);
            }
        }
        const depotLanguages = Array.from(depotByLanguage.keys());
        const declaredLanguages = (Array.isArray(source.languages) ? source.languages : [])
            .map((lang) => String(lang || "").trim().toLowerCase())
            .filter(Boolean);
        const languages = depotLanguages.length ? depotLanguages : declaredLanguages;

        // Only offer a choice when the game actually splits content across
        // language depots (or, as a fallback, when appinfo marks it as gated).
        const show = depotLanguages.length >= 2 ||
            (!depotLanguages.length && requiresLang && languages.length > 0);
        const options = [{
            value: "",
            label: requiresLang
                ? "Auto (pick a depot licensed to this account)"
                : "Auto / Default",
        }];
        if (show) {
            for (const lang of languages) {
                const depot = depotByLanguage.get(lang);
                const details = [];
                if (depot && depot.depot) {
                    details.push(`depot ${depot.depot}`);
                }
                if (depot && Number(depot.size) > 0) {
                    details.push(formatBytes(Number(depot.size)));
                }
                const baseLabel = formatSteamLanguageLabel(lang);
                options.push({
                    value: lang,
                    label: details.length ? `${baseLabel} - ${details.join(", ")}` : baseLabel,
                });
            }
        }
        const requested = String(currentLang || "").trim().toLowerCase();
        let value = "";
        if (requested && languages.includes(requested)) {
            value = requested;
        } else if (!opts.hasSelection && show) {
            // Default to English for language-gated games so the explicit
            // selection is predictable; Auto remains available as an opt-in.
            value = languages.includes("english") ? "english" : (languages[0] || "");
        }
        return {
            show,
            requiresLang,
            languages,
            options,
            value,
            hint: requiresLang
                ? "This game ships one depot per language. Defaults to English; choose Auto to let the launcher pick a depot your account owns."
                : "Optional: choose a specific depot language (default: English).",
        };
    }

    function formatJobDurationCompact(seconds) {
        if (typeof seconds !== "number" || !Number.isFinite(seconds) || seconds < 0) {
            return "";
        }
        const total = Math.floor(seconds);
        const h = Math.floor(total / 3600);
        const m = Math.floor((total % 3600) / 60);
        const s = total % 60;
        if (h > 0) {
            return `${h}h ${m}m ${s}s`;
        }
        if (m > 0) {
            return `${m}m ${s}s`;
        }
        return `${s}s`;
    }

    const JOB_STAGE_LABELS = {
        starting: "Starting",
        preflight: "Preflight checks",
        quiescing: "Detaching iSCSI",
        mounting: "Mounting drive",
        checking: "Checking updates",
        bootstrapping: "Updating SteamCMD",
        authenticating: "Signing in",
        preparing: "Preparing",
        reconfiguring: "Reconfiguring",
        preallocating: "Preallocating disk",
        downloading: "Downloading",
        verifying: "Verifying files",
        committing: "Committing",
        patching: "Applying patches",
        extracting: "Extracting files",
        refreshing: "Refreshing clones",
        booting_vm: "Starting VM",
        waiting_vm: "Waiting for VM",
        updating: "Updating",
        stopping_vm: "Stopping VM",
        uninstalling: "Removing",
        unmounting: "Syncing & unmounting",
        finalizing: "Finalizing",
        cancelling: "Cancelling & unmounting",
        done: "Done",
        cancelled: "Cancelled",
        failed: "Failed",
    };

    function buildJobProgressModel(activeJob, rawProgress) {
        const job = activeJob && typeof activeJob === "object" ? activeJob : {};
        const prog = (rawProgress && typeof rawProgress === "object")
            ? rawProgress
            : (job.progress && typeof job.progress === "object" ? job.progress : null);
        const active = Boolean(job.running);
        if (!active && !prog) {
            return {
                active: false,
                cancelling: false,
                action: "",
                phase: "",
                stage: "",
                stageLabel: "",
                targetType: "",
                targetId: "",
                targetIds: [],
                targetName: "",
                title: "",
                determinate: false,
                percent: null,
                percentText: "",
                bytesText: "",
                elapsedText: "",
                message: "",
                metaText: "",
                netRxText: "",
                netTxText: "",
                diskReadText: "",
                diskWriteText: "",
                networkText: "",
                diskText: "",
                ioText: "",
                cancellable: false,
                unit: "",
            };
        }

        const progState = String((prog && prog.state) || (job.active_state === "deactivating" ? "cancelling" : "running")).toLowerCase();
        const cancelling = progState === "cancelling" || job.active_state === "deactivating";
        const action = String((prog && prog.action) || job.kind || "");
        const phase = String((prog && prog.phase) || "");
        const stage = cancelling ? "cancelling" : String((prog && prog.stage) || "starting").toLowerCase();
        const stageLabel = JOB_STAGE_LABELS[stage] || stage.replace(/_/g, " ");
        const targetType = String((prog && prog.target_type) || "");
        const targetId = String((prog && prog.target_id) || "");
        const targetIds = targetId
            ? targetId.split(",").map((s) => s.trim()).filter(Boolean)
            : [];
        const targetName = String((prog && prog.target_name) || "");
        const unit = String(job.unit || (prog && prog.unit) || "");

        const rawPct = prog && prog.percent;
        const determinate = typeof rawPct === "number" && Number.isFinite(rawPct);
        const percent = determinate ? Math.max(0, Math.min(100, Math.round(rawPct * 10) / 10)) : null;
        const percentText = determinate ? `${percent.toFixed(1).replace(/\.0$/, "")}%` : "";

        const bDone = prog && prog.bytes_done;
        const bTotal = prog && prog.bytes_total;
        let bytesText = "";
        if (typeof bTotal === "number" && Number.isFinite(bTotal) && bTotal > 0) {
            const doneSafe = (typeof bDone === "number" && Number.isFinite(bDone) && bDone >= 0) ? bDone : 0;
            bytesText = `${formatBytes(doneSafe)} / ${formatBytes(bTotal)}`;
        }

        const nonNegativeNumber = (value) =>
            (typeof value === "number" && Number.isFinite(value) && value >= 0) ? value : null;
        const netRx = nonNegativeNumber(prog && prog.net_rx_bps);
        const netTx = nonNegativeNumber(prog && prog.net_tx_bps);
        const diskRead = nonNegativeNumber(prog && prog.disk_read_bps);
        const diskWrite = nonNegativeNumber(prog && prog.disk_write_bps);
        const hasNetwork = netRx !== null || netTx !== null;
        const hasDisk = diskRead !== null || diskWrite !== null;
        const netRxText = hasNetwork ? formatRate(netRx || 0) : "";
        const netTxText = hasNetwork ? formatRate(netTx || 0) : "";
        const diskReadText = hasDisk ? formatRate(diskRead || 0) : "";
        const diskWriteText = hasDisk ? formatRate(diskWrite || 0) : "";
        const networkText = hasNetwork ? `Network ↓ ${netRxText} ↑ ${netTxText}` : "";
        const diskText = hasDisk ? `Disk R ${diskReadText} W ${diskWriteText}` : "";
        const ioText = [networkText, diskText].filter(Boolean).join(" · ");

        const elapsedText = prog && typeof prog.elapsed_sec === "number"
            ? formatJobDurationCompact(prog.elapsed_sec)
            : "";

        let title = targetName;
        if (!title) {
            if (action === "force-refresh" || job.kind === "refresh") {
                title = "Refreshing Thin Clones";
            } else if (action === "force-update" || job.kind === "update") {
                title = "Auto Update";
            } else if (action === "install-steam") {
                title = targetId ? `Steam App ${targetId}` : "Steam Install";
            } else if (action === "uninstall-steam") {
                title = targetId ? `Remove Steam App ${targetId}` : "Steam Uninstall";
            } else if (action === "install-hoyo") {
                title = targetId ? `HoYo ${targetId}` : "HoYoPlay Install";
            } else if (action === "uninstall-hoyo") {
                title = targetId ? `Remove HoYo ${targetId}` : "HoYoPlay Uninstall";
            } else {
                title = unit || "Job in progress";
            }
        } else if (action === "install-steam" || action === "install-hoyo") {
            title = `${cancelling ? "Cancelling" : "Installing"}: ${targetName}`;
        } else if (action === "uninstall-steam" || action === "uninstall-hoyo") {
            title = `Removing: ${targetName}`;
        }

        const message = String((prog && prog.message) || "");
        const metaParts = [stageLabel];
        if (percentText) {
            metaParts.push(percentText);
        }
        if (bytesText) {
            metaParts.push(bytesText);
        }
        if (elapsedText) {
            metaParts.push(elapsedText);
        }
        if (message && !metaParts.some((p) => p.toLowerCase() === message.toLowerCase())) {
            metaParts.push(message);
        }

        return {
            active,
            cancelling,
            action,
            phase,
            stage,
            stageLabel,
            targetType,
            targetId,
            targetIds,
            targetName,
            title,
            determinate,
            percent,
            percentText,
            bytesText,
            elapsedText,
            message,
            metaText: metaParts.filter(Boolean).join(" · "),
            netRxText,
            netTxText,
            diskReadText,
            diskWriteText,
            networkText,
            diskText,
            ioText,
            cancellable: Boolean(
                active &&
                !cancelling &&
                (job.cancellable !== false) &&
                (!prog || prog.cancellable !== false)
            ),
            unit,
        };
    }

    function isSteamAppTargetedByJob(appid, jobModel) {
        if (!jobModel || !jobModel.active) {
            return false;
        }
        const idStr = String(appid || "").trim();
        if (!idStr) {
            return false;
        }
        if (jobModel.targetType === "steam" && Array.isArray(jobModel.targetIds)) {
            return jobModel.targetIds.includes(idStr);
        }
        return false;
    }

    function classifySteamRowState(app, jobModel) {
        if (app && isSteamAppTargetedByJob(app.appid, jobModel)) {
            return jobModel.cancelling ? "cancelling" : "installing";
        }
        if (app && (app.incomplete || app.clean_state === false)) {
            return "incomplete";
        }
        return "installed";
    }

    function isHoyoGameTargetedByJob(game, jobModel) {
        if (!jobModel || !jobModel.active || jobModel.targetType !== "hoyo") {
            return false;
        }
        const target = String(jobModel.targetId || "").trim().toLowerCase();
        if (!target || !game) {
            return false;
        }
        return [game.biz, game.short_id, game.game_id]
            .filter(Boolean)
            .some((v) => String(v).trim().toLowerCase() === target);
    }

    function classifyHoyoRowState(game, jobModel) {
        if (isHoyoGameTargetedByJob(game, jobModel)) {
            return jobModel.cancelling ? "cancelling" : "installing";
        }
        if (game && (game.incomplete || game.action === "INCOMPLETE")) {
            return "incomplete";
        }
        if (game && game.installed) {
            return "installed";
        }
        return "available";
    }

    const ISCSI_IQN_RE = /^iqn\.\d{4}-(0[1-9]|1[0-2])\.[a-z0-9-]+(?:\.[a-z0-9-]+)*(?::[a-z0-9.:_-]+)?$/;
    const ISCSI_EUI_NAA_RE = /^(?:eui\.[0-9a-f]{16}|naa\.[0-9a-f]{16,32})$/;
    const BACKSTORE_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;

    function validateIscsiIqn(raw, label) {
        const fieldLabel = label || "iSCSI IQN";
        const cleaned = String(raw || "").trim().toLowerCase();
        if (!cleaned || cleaned.length > 223) {
            throw new Error(
                `Invalid ${fieldLabel} '${raw}': must be 11-223 characters (e.g. 'iqn.2026-01.lan.nas-host:game-pc1').`
            );
        }
        if (!ISCSI_IQN_RE.test(cleaned) && !ISCSI_EUI_NAA_RE.test(cleaned)) {
            throw new Error(
                `Invalid ${fieldLabel} '${raw}': expected RFC 3720 format 'iqn.YYYY-MM.reverse.domain[:identifier]'.`
            );
        }
        return cleaned;
    }

    function validateBackstoreName(raw) {
        const cleaned = String(raw || "").trim();
        if (!BACKSTORE_NAME_RE.test(cleaned)) {
            throw new Error(
                `Invalid LIO backstore name '${raw}'. Use 1-64 characters matching [A-Za-z0-9._-].`
            );
        }
        return cleaned;
    }

    function suggestBackstoreName(cloneLv) {
        let base = String(cloneLv || "").trim();
        if (base.startsWith("lv_")) {
            base = base.slice(3);
        }
        const sanitized = base.replace(/[^A-Za-z0-9._-]/g, "_").replace(/^[._-]+/, "");
        return sanitized.slice(0, 64) || "game_clone";
    }

    function extractIqnFromTargetLabel(rawLabel) {
        let cleaned = String(rawLabel || "").trim();
        if (cleaned.startsWith("tgt:")) {
            cleaned = cleaned.slice(4).trim();
        }
        cleaned = cleaned.split(/\s+/)[0] || "";
        const tpgIdx = cleaned.indexOf("/tpg");
        if (tpgIdx >= 0) {
            cleaned = cleaned.slice(0, tpgIdx);
        }
        return cleaned.toLowerCase();
    }

    function suggestCloneIqn(cloneLv, existingTargets, fallbackHost) {
        let suffix = String(cloneLv || "").trim();
        if (suffix.startsWith("lv_")) {
            suffix = suffix.slice(3);
        }
        const suffixClean =
            suffix
                .toLowerCase()
                .replace(/_/g, "-")
                .replace(/[^a-z0-9.:-]/g, "-")
                .replace(/^[-._:]+|[-._:]+$/g, "") || "game-clone";

        let prefix = "";
        for (const item of Array.isArray(existingTargets) ? existingTargets : []) {
            const token = extractIqnFromTargetLabel(item);
            if (token.startsWith("iqn.") && token.includes(":")) {
                const candidate = token.split(":")[0];
                if (ISCSI_IQN_RE.test(`${candidate}:${suffixClean}`)) {
                    prefix = candidate;
                    break;
                }
            }
        }
        if (!prefix) {
            const safeHost =
                String(fallbackHost || "nas-host")
                    .trim()
                    .toLowerCase()
                    .replace(/[^a-z0-9-]/g, "-")
                    .replace(/^-+|-+$/g, "") || "nas-host";
            prefix = `iqn.2026-01.lan.${safeHost}`;
        }
        return `${prefix}:${suffixClean}`;
    }

    function formatRaidBadgeLabel(lv) {
        if (!lv || !lv.raid_type) {
            return "linear";
        }
        const parts = [String(lv.raid_type).toUpperCase()];
        if (lv.stripes && Number(lv.stripes) > 1) {
            parts.push(`${lv.stripes}p`);
        }
        if (lv.raid_health && lv.raid_health !== "ok") {
            parts.push(lv.raid_health);
        }
        return parts.join(" · ");
    }

    function formatCacheSummary(cache) {
        if (!cache) {
            return "Not cached";
        }
        const engine = cache.type === "writecache" ? "writecache" : "dm-cache";
        const parts = [`${engine} (${cache.mode || "writethrough"})`];
        if (cache.used_percent !== null && cache.used_percent !== undefined) {
            parts.push(`${Number(cache.used_percent).toFixed(1)}% used`);
        }
        if (cache.read_hit_percent !== null && cache.read_hit_percent !== undefined) {
            parts.push(`Read hit ${Number(cache.read_hit_percent).toFixed(1)}%`);
        }
        if (cache.dirty_blocks !== null && cache.dirty_blocks !== undefined) {
            parts.push(`${cache.dirty_blocks} dirty`);
        }
        return parts.join(" · ");
    }

    return {
        WATCHER_SLIDER_MIN_SEC,
        WATCHER_SLIDER_MAX_SEC,
        ALLOWED_UPDATE_INTERVALS_MIN,
        parseScheduleTimes,
        formatSystemdOnCalendar,
        parseIntervalMinutes,
        formatSystemdIntervalCalendar,
        formatIntervalLabel,
        normalizeDurationUnit,
        convertDurationToSeconds,
        splitSecondsForUnitInput,
        convertDurationInputBetweenUnits,
        clampWatcherSliderSec,
        formatDurationShort,
        formatDurationWithSeconds,
        validateWatcherTiming,
        classifyThinpoolPercent,
        formatRelativeTime,
        formatBytes,
        formatRate,
        resolveTabFromLocation,
        formatCockpitError,
        parseSteamAppIds,
        validateSteamBranch,
        validateSteamBetaPassword,
        validateSteamLanguage,
        formatSteamLanguageLabel,
        buildSteamLanguageChoices,
        extractPrimarySteamAppId,
        formatSteamBranchOptionLabel,
        formatSteamBranchSummary,
        buildSteamBranchSelectModel,
        CUSTOM_STEAM_BRANCH_VALUE,
        validateHoyoBiz,
        buildSteamDlcInstallAppIds,
        validateSteamBrowseOptions,
        buildSteamModifyAppIds,
        filterSteamDlcs,
        buildJobProgressModel,
        isSteamAppTargetedByJob,
        classifySteamRowState,
        isHoyoGameTargetedByJob,
        classifyHoyoRowState,
        validateIscsiIqn,
        validateBackstoreName,
        suggestBackstoreName,
        extractIqnFromTargetLabel,
        suggestCloneIqn,
        formatRaidBadgeLabel,
        formatCacheSummary,
    };
}));
