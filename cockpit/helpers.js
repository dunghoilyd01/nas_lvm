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
        "dashboard",
        "clones",
        "clone-changes",
        "ai-advisor",
        "steam",
        "hoyo",
        "agl",
        "garena",
        "vm",
        "wine",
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

    const MIN_CUSTOM_INTERVAL_MIN = 1;
    const MAX_CUSTOM_INTERVAL_MIN = 10080;

    function parseCustomIntervalMinutes(raw) {
        if (typeof raw === "boolean") {
            throw new Error(
                `Invalid interval '${String(raw)}'. Enter a positive integer (${MIN_CUSTOM_INTERVAL_MIN}..${MAX_CUSTOM_INTERVAL_MIN} min).`
            );
        }
        let minutes;
        if (typeof raw === "number") {
            if (!Number.isInteger(raw)) {
                throw new Error(
                    `Invalid interval '${String(raw)}'. Enter a whole number of minutes.`
                );
            }
            minutes = raw;
        } else if (typeof raw === "string") {
            const cleaned = raw.trim();
            if (!cleaned) {
                throw new Error(
                    `Interval cannot be empty (${MIN_CUSTOM_INTERVAL_MIN}..${MAX_CUSTOM_INTERVAL_MIN} min).`
                );
            }
            const m = INTERVAL_RE.exec(cleaned);
            if (!m) {
                throw new Error(
                    `Invalid interval '${raw}' (expected minutes or hours like '25', '45m', or '2h').`
                );
            }
            const num = Number.parseInt(m[1], 10);
            const unit = (m[2] || "m").toLowerCase();
            minutes = unit.startsWith("h") ? num * 60 : num;
        } else {
            throw new Error("Invalid interval value.");
        }
        if (minutes < MIN_CUSTOM_INTERVAL_MIN || minutes > MAX_CUSTOM_INTERVAL_MIN) {
            throw new Error(
                `Interval ${minutes} min is out of range (${MIN_CUSTOM_INTERVAL_MIN}..${MAX_CUSTOM_INTERVAL_MIN} min).`
            );
        }
        return minutes;
    }

    function formatSystemdCustomIntervalLines(minutes) {
        const mins = parseCustomIntervalMinutes(minutes);
        if (ALLOWED_UPDATE_INTERVALS_MIN.includes(mins)) {
            return [`OnCalendar=${formatSystemdIntervalCalendar(mins)}`];
        }
        return ["OnBootSec=2min", `OnUnitActiveSec=${mins}min`];
    }

    function formatCustomIntervalLabel(minutes) {
        const mins = parseCustomIntervalMinutes(minutes);
        if (mins < 60) {
            return `${mins} min`;
        }
        const hours = Math.floor(mins / 60);
        const rem = mins % 60;
        if (rem === 0) {
            return hours === 1 ? "1 h" : `${hours} h`;
        }
        return `${hours}h ${rem}m`;
    }

    function validateRelativeSubdir(raw) {
        if (typeof raw !== "string") {
            throw new Error("Folder path must be a string.");
        }
        const cleaned = raw.trim().replace(/\\/g, "/");
        if (/[\x00\r\n]/.test(cleaned)) {
            throw new Error("Folder path cannot contain control characters.");
        }
        if (cleaned.startsWith("/") || /^[A-Za-z]:/.test(cleaned)) {
            throw new Error("Use a relative path inside the NAS drive (e.g. '32837').");
        }
        const parts = cleaned.split("/").filter((p) => p && p !== ".");
        if (parts.length === 0) {
            throw new Error("Folder path cannot be empty (default is '32837').");
        }
        for (const part of parts) {
            if (part === ".." || part.startsWith("-")) {
                throw new Error("Path traversal ('..') and leading '-' are not allowed.");
            }
        }
        const norm = parts.join("/");
        if (norm.length > 200) {
            throw new Error("Folder path is too long (max 200 characters).");
        }
        return norm;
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
        const rawLimit =
            limitPct === null || limitPct === undefined || limitPct === ""
                ? NaN
                : Number(limitPct);
        const limit = Number.isFinite(rawLimit) && rawLimit > 0 ? rawLimit : 95;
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
        const first =
            raw === "home" || raw === "overview"
                ? "dashboard"
                : raw === "games"
                    ? "steam"
                    : raw === "disks"
                        ? "storage"
                        : raw === "windows-vm"
                            ? "vm"
                            : (raw === "ai" || raw === "ai-decisions")
                                ? "ai-advisor"
                                : raw;
        return VALID_TABS.has(first) ? first : "dashboard";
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

    function parseHoyoBizList(raw, options) {
        const opts = options || {};
        const parts = String(raw || "")
            .split(",")
            .map((p) => p.trim())
            .filter(Boolean);
        if (!parts.length) {
            throw new Error("Enter at least one HoYoPlay game ID (e.g. nap_global, hkrpg_global).");
        }
        if (opts.single && parts.length !== 1) {
            throw new Error("Expected a single HoYoPlay game ID.");
        }
        const deduped = [];
        const seen = new Set();
        for (const part of parts) {
            const valid = validateHoyoBiz(part);
            const key = valid.toLowerCase();
            if (!seen.has(key)) {
                seen.add(key);
                deduped.push(valid);
            }
        }
        return deduped;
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
        cleaning: "Cleaning files",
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

        const iDone = prog && prog.items_done;
        const iTotal = prog && prog.items_total;
        let itemsText = "";
        if (typeof iTotal === "number" && Number.isFinite(iTotal) && iTotal > 0) {
            const iDoneSafe = (typeof iDone === "number" && Number.isFinite(iDone) && iDone >= 0) ? iDone : 0;
            itemsText = `${iDoneSafe.toLocaleString()} / ${iTotal.toLocaleString()} files`;
        }

        const rawSpeed = prog && prog.speed_bps;
        const speedText = (typeof rawSpeed === "number" && Number.isFinite(rawSpeed) && rawSpeed > 0)
            ? formatRate(rawSpeed)
            : "";
        const rawEta = prog && prog.eta_sec;
        const etaText = (typeof rawEta === "number" && Number.isFinite(rawEta) && rawEta >= 0)
            ? `ETA ${formatJobDurationCompact(rawEta)}`
            : "";
        const currentFile = String((prog && prog.current_file) || "");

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
            } else if (action === "install-agl") {
                title = targetId ? `AGL ${targetId}` : "AGL Install";
            } else if (action === "uninstall-agl") {
                title = targetId ? `Remove AGL ${targetId}` : "AGL Uninstall";
            } else if (action === "garena-install") {
                title = "Installing: FC Online (Garena)";
            } else if (action === "garena-update") {
                title = "Updating: FC Online (Garena)";
            } else if (action === "garena-verify") {
                title = "Verifying: FC Online (Garena)";
            } else if (action === "garena-repair") {
                title = "Repairing: FC Online (Garena)";
            } else {
                title = unit || "Job in progress";
            }
        } else if (action === "install-steam" || action === "install-hoyo" || action === "install-agl" || action === "garena-install") {
            title = `${cancelling ? "Cancelling" : "Installing"}: ${targetName}`;
        } else if (action === "garena-update") {
            title = `${cancelling ? "Cancelling" : "Updating"}: ${targetName}`;
        } else if (action === "garena-verify") {
            title = `${cancelling ? "Cancelling" : "Verifying"}: ${targetName}`;
        } else if (action === "garena-repair") {
            title = `${cancelling ? "Cancelling" : "Repairing"}: ${targetName}`;
        } else if (action === "uninstall-steam" || action === "uninstall-hoyo" || action === "uninstall-agl") {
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
        if ((phase === "garena" || targetType === "garena") && itemsText) {
            metaParts.push(itemsText);
        }
        if (speedText) {
            metaParts.push(speedText);
        }
        if (etaText) {
            metaParts.push(etaText);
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
            itemsText,
            speedText,
            etaText,
            currentFile,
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
            queueItemId: String((prog && prog.queue_item_id) || ""),
        };
    }

    function _extractBatchTargets(targetIdRaw, prefix) {
        const raw = String(targetIdRaw || "");
        const targetPrefix = prefix.toLowerCase();
        const out = [];
        let activePrefix = "";
        for (const part of raw.split(",")) {
            const trimmed = part.trim();
            if (!trimmed) {
                continue;
            }
            const colonIdx = trimmed.indexOf(":");
            let val = trimmed;
            if (colonIdx > 0) {
                activePrefix = trimmed.slice(0, colonIdx).trim().toLowerCase();
                val = trimmed.slice(colonIdx + 1).trim();
            }
            if (activePrefix === targetPrefix && val) {
                out.push(val);
            }
        }
        return out;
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
        if (jobModel.targetType === "batch") {
            return _extractBatchTargets(jobModel.targetId, "steam").includes(idStr);
        }
        return false;
    }

    function buildInstallQueueModel(rawQueue) {
        const q = rawQueue && typeof rawQueue === "object" ? rawQueue : {};
        const items = Array.isArray(q.items) ? q.items : [];
        const pendingItems = [];
        const finishedItems = [];
        let runningItem = null;
        let pendingPos = 0;

        const normalizedItems = items.map((entry) => {
            const item = Object.assign({}, entry || {});
            const status = String(item.status || "pending").toLowerCase();
            item.status = status;
            if (status === "pending") {
                pendingPos += 1;
                item.position = typeof item.position === "number" && item.position > 0
                    ? item.position
                    : pendingPos;
                pendingItems.push(item);
            } else {
                item.position = null;
                if (status === "running") {
                    runningItem = item;
                } else if (status === "completed" || status === "failed" || status === "cancelled") {
                    finishedItems.push(item);
                }
            }
            return item;
        });

        const pendingCount = pendingItems.length;
        const finishedCount = finishedItems.length;
        const runningCount = runningItem ? 1 : 0;
        return {
            workerState: String(q.worker_state || "idle"),
            workerActive: Boolean(q.worker_active),
            workerUnit: String(q.worker_unit || ""),
            pendingCount,
            runningCount,
            finishedCount,
            completedCount: finishedItems.filter((it) => it.status === "completed").length,
            failedCount: finishedItems.filter((it) => it.status === "failed").length,
            cancelledCount: finishedItems.filter((it) => it.status === "cancelled").length,
            totalCount: normalizedItems.length,
            hasItems: normalizedItems.length > 0,
            items: normalizedItems,
            pendingItems,
            runningItem,
            finishedItems,
        };
    }

    function _itemTargetsSteamApp(item, appidStr) {
        if (!item || !appidStr) {
            return false;
        }
        const tType = String(item.target_type || "").toLowerCase();
        const tId = String(item.target_id || "");
        if (tType === "steam") {
            return tId.split(",").map((s) => s.trim()).filter(Boolean).includes(appidStr);
        }
        if (tType === "batch") {
            return _extractBatchTargets(tId, "steam").includes(appidStr);
        }
        return false;
    }

    function findQueueItemForSteam(appid, queueModel) {
        if (!queueModel || !Array.isArray(queueModel.pendingItems)) {
            return null;
        }
        const idStr = String(appid || "").trim();
        if (!idStr) {
            return null;
        }
        return queueModel.pendingItems.find((item) => _itemTargetsSteamApp(item, idStr)) || null;
    }

    function _itemTargetsHoyoGame(item, game) {
        if (!item || !game) {
            return false;
        }
        const tType = String(item.target_type || "").toLowerCase();
        const tId = String(item.target_id || "");
        let targets = [];
        if (tType === "hoyo") {
            targets = tId.split(",").map((v) => v.trim().toLowerCase()).filter(Boolean);
        } else if (tType === "batch") {
            targets = _extractBatchTargets(tId, "hoyo").map((v) => v.toLowerCase());
        } else {
            return false;
        }
        if (!targets.length) {
            return false;
        }
        const targetSet = new Set(targets);
        return [game.biz, game.short_id, game.game_id]
            .filter(Boolean)
            .some((v) => targetSet.has(String(v).trim().toLowerCase()));
    }

    function findQueueItemForHoyo(game, queueModel) {
        if (!queueModel || !Array.isArray(queueModel.pendingItems) || !game) {
            return null;
        }
        return queueModel.pendingItems.find((item) => _itemTargetsHoyoGame(item, game)) || null;
    }

    function mapGameActionToQueueArgs(args) {
        if (!Array.isArray(args) || !args.length) {
            throw new Error("Missing game manager action arguments.");
        }
        const action = String(args[0] || "").trim();
        const kindMap = {
            "install-steam": "install-steam",
            "uninstall-steam": "uninstall-steam",
            "install-hoyo": "install-hoyo",
            "uninstall-hoyo": "uninstall-hoyo",
            "batch-games": "batch-manage",
            "batch-manage": "batch-manage",
        };
        if (action === "queue-add") {
            return args.slice();
        }
        const kind = kindMap[action];
        if (!kind) {
            throw new Error(`Unsupported queued game action '${action}'.`);
        }
        return ["queue-add", "--kind", kind, ...args.slice(1)];
    }

    function classifySteamRowState(app, jobModel, queueModel) {
        if (app && isSteamAppTargetedByJob(app.appid, jobModel)) {
            return jobModel.cancelling ? "cancelling" : "installing";
        }
        if (app && findQueueItemForSteam(app.appid, queueModel)) {
            return "queued";
        }
        if (app && (app.incomplete || app.clean_state === false)) {
            return "incomplete";
        }
        return "installed";
    }

    function isHoyoGameTargetedByJob(game, jobModel) {
        if (!jobModel || !jobModel.active || !game) {
            return false;
        }
        let targets = [];
        if (jobModel.targetType === "hoyo") {
            targets = String(jobModel.targetId || "")
                .split(",")
                .map((v) => v.trim().toLowerCase())
                .filter(Boolean);
        } else if (jobModel.targetType === "batch") {
            targets = _extractBatchTargets(jobModel.targetId, "hoyo").map((v) => v.toLowerCase());
        } else {
            return false;
        }
        if (!targets.length) {
            return false;
        }
        const targetSet = new Set(targets);
        return [game.biz, game.short_id, game.game_id]
            .filter(Boolean)
            .some((v) => targetSet.has(String(v).trim().toLowerCase()));
    }

    function classifyHoyoRowState(game, jobModel, queueModel) {
        if (isHoyoGameTargetedByJob(game, jobModel)) {
            return jobModel.cancelling ? "cancelling" : "installing";
        }
        if (findQueueItemForHoyo(game, queueModel)) {
            return "queued";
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

    function extractUniqueTargetIqns(targetLabels) {
        const iqns = [];
        for (const lbl of Array.isArray(targetLabels) ? targetLabels : []) {
            const iqn = extractIqnFromTargetLabel(lbl);
            if (
                iqn &&
                (iqn.startsWith("iqn.") || iqn.startsWith("eui.") || iqn.startsWith("naa.")) &&
                !iqns.includes(iqn)
            ) {
                iqns.push(iqn);
            }
        }
        return iqns;
    }

    function isCloneServed(clone) {
        const c = clone || {};
        if (typeof c.served === "boolean") {
            return c.served;
        }
        // Backward-compatible fallback for older status payloads
        return (
            (Array.isArray(c.targets) && c.targets.length > 0) ||
            c.backend === "lio" ||
            c.backend === "tgt"
        );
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

    const DEFAULT_CLONE_INITIATOR_PREFIX = "iqn.1991-05.com.microsoft:pc";

    function cloneIndexFromLv(cloneLv) {
        const m = /^lv_game_pc(\d+)$/i.exec(String(cloneLv || "").trim());
        return m ? parseInt(m[1], 10) || 0 : 0;
    }

    function cloneIndexFromTargetIqn(targetIqn) {
        const token = extractIqnFromTargetLabel(targetIqn);
        const m = /(\d+)$/.exec(token);
        return m ? parseInt(m[1], 10) || 0 : 0;
    }

    function suggestCloneInitiatorIqn(cloneLv, cloneRows, targetIqn) {
        let idx = cloneIndexFromTargetIqn(targetIqn);
        if (!idx) {
            idx = cloneIndexFromLv(cloneLv);
        }
        if (!idx) {
            let highest = 0;
            for (const row of Array.isArray(cloneRows) ? cloneRows : []) {
                const lv = typeof row === "string" ? row : row && row.clone_lv;
                const labels = row && typeof row === "object" ? row.targets : null;
                const rowTarget = Array.isArray(labels) && labels.length ? labels[0] : "";
                highest = Math.max(highest, cloneIndexFromTargetIqn(rowTarget), cloneIndexFromLv(lv));
            }
            idx = highest + 1;
        }
        return `${DEFAULT_CLONE_INITIATOR_PREFIX}${idx}`;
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

    function formatCacheChunkSize(chunkBytes) {
        const n = Number(chunkBytes);
        if (!Number.isFinite(n) || n <= 0) {
            return "";
        }
        if (n >= 1024 * 1024 && n % (1024 * 1024) === 0) {
            return `${n / (1024 * 1024)}m`;
        }
        if (n >= 1024 && n % 1024 === 0) {
            return `${n / 1024}k`;
        }
        return `${n}B`;
    }

    function formatCachePolicyMeta(cache) {
        if (!cache) {
            return "";
        }
        const parts = [];
        if (cache.policy) {
            parts.push(String(cache.policy));
        }
        const chunkStr = formatCacheChunkSize(cache.chunk_size_bytes);
        if (chunkStr) {
            parts.push(`chunk ${chunkStr}`);
        }
        if (cache.settings) {
            parts.push(String(cache.settings));
        } else if (cache.type !== "writecache") {
            parts.push("migration_threshold=2048 (default)");
        }
        return parts.join(" · ");
    }

    function describeCacheModeTooltip(mode, engine) {
        const normEngine = String(engine || "cache").toLowerCase();
        const normMode = String(mode || "writethrough").toLowerCase();
        if (normEngine === "writecache") {
            return (
                "dm-writecache (Write-Only Cache)\n" +
                "• Good: absorbs bursty random/small writes onto SSD first.\n" +
                "• Caution: ALL writes (including huge files) go to SSD before flushing to HDD, and unflushed dirty blocks are at risk if the single cache SSD fails."
            );
        }
        if (normMode === "passthrough") {
            return (
                "Passthrough Mode (SSD Bypass Active)\n" +
                "• Good for temporary huge bulk copies: new reads & writes skip the SSD completely (0 new cache promotions).\n" +
                "• Caution: game reads are NOT accelerated while in passthrough — switch back to writethrough when your bulk copy finishes."
            );
        }
        if (normMode === "writeback") {
            return (
                "Writeback Mode (Higher Risk / Faster Writes)\n" +
                "• Good: absorbs bursts of writes on the SSD before flushing to HDD.\n" +
                "• Bad/Risk: unflushed dirty blocks live only on the cache SSD (data corruption if a single cache SSD fails) and causes higher SSD write wear."
            );
        }
        return (
            "Writethrough Mode (Recommended Default)\n" +
            "• Good: zero dirty blocks (safe if the cache SSD fails) and strong read acceleration.\n" +
            "• With smq policy, most one-off large sequential writes automatically bypass the SSD."
        );
    }

    function describeCacheHitTooltip(cache) {
        if (!cache) {
            return "";
        }
        const lines = [];
        const r = cache.read_hit_percent;
        const w = cache.write_hit_percent;
        if (r !== null && r !== undefined && Number.isFinite(Number(r))) {
            const rn = Number(r);
            if (rn >= 40) {
                lines.push(`Read Hit ${rn.toFixed(1)}% — Good: hot game files are actively served from SSD.`);
            } else if (rn >= 15) {
                lines.push(`Read Hit ${rn.toFixed(1)}% — Warming up: hit rate climbs as games are launched repeatedly.`);
            } else {
                lines.push(`Read Hit ${rn.toFixed(1)}% — Low (normal on a freshly attached cache or after large cold reads).`);
            }
        }
        if (w !== null && w !== undefined && Number.isFinite(Number(w))) {
            const wn = Number(w);
            if (wn <= 30) {
                lines.push(`Write Hit ${wn.toFixed(1)}% — Good for SSD wear: most new/bulk writes are bypassing the SSD and going straight to HDD.`);
            } else if (wn <= 70) {
                lines.push(`Write Hit ${wn.toFixed(1)}% — Moderate: updating already-cached blocks on SSD.`);
            } else {
                lines.push(`Write Hit ${wn.toFixed(1)}% — High: many writes are hitting cached blocks; consider lowering migration_threshold (e.g. 512) if SSD wear is a concern.`);
            }
        }
        if (!lines.length) {
            return "Hit rates populate automatically as reads and writes flow through the cached volume.";
        }
        return lines.join("\n");
    }

    function describeCacheTuneImpact(opts) {
        const o = opts || {};
        const curMode = String(o.currentMode || "writethrough").toLowerCase();
        const nextMode = String(o.nextMode || curMode).toLowerCase();
        const curMigRaw = o.currentThreshold;
        const curMig = curMigRaw !== null && curMigRaw !== undefined && curMigRaw !== "" ? Number(curMigRaw) : 2048;
        const nextMigStr = String(o.nextThreshold === undefined || o.nextThreshold === null ? "" : o.nextThreshold).trim().toLowerCase();
        const dirty = Number(o.dirtyBlocks || 0);

        const lines = [];
        let level = "info";

        if (nextMode === "passthrough" && dirty > 0) {
            level = "danger";
            lines.push(`Blocked while ${dirty} dirty blocks remain: switch to writethrough first and wait until dirty blocks drop to 0.`);
        } else if (nextMode !== curMode) {
            if (nextMode === "passthrough") {
                level = "warn";
                lines.push("Switching to passthrough: new reads & writes bypass the SSD (great for a huge bulk copy, but pauses SSD read acceleration until switched back).");
            } else if (nextMode === "writeback") {
                level = "warn";
                lines.push("Switching to writeback: faster writes, but unflushed dirty blocks live on the cache SSD (risk of data loss if a single SSD fails).");
            } else if (nextMode === "writethrough") {
                level = "ok";
                if (curMode === "writeback") {
                    lines.push("Switching to writethrough: safe default; existing dirty blocks will flush cleanly to HDD.");
                } else {
                    lines.push("Switching to writethrough: restores normal SSD read acceleration with zero dirty-block risk.");
                }
            }
        }

        if (nextMigStr === "default") {
            if (curMig !== 2048) {
                lines.push("Resetting migration_threshold to kernel default (2048 sectors = 1 MiB balanced promotion rate).");
            } else {
                lines.push("migration_threshold will stay at kernel default (2048 sectors).");
            }
        } else if (nextMigStr !== "") {
            const nextNum = Number(nextMigStr);
            if (!Number.isInteger(nextNum) || nextNum < 64 || nextNum > 1048576) {
                level = "danger";
                lines.push("migration_threshold must be an integer between 64 and 1048576 (or 'default').");
            } else if (nextNum !== curMig) {
                if (nextNum <= 1024) {
                    if (level === "info") level = "ok";
                    lines.push(`Lowering migration_threshold to ${nextNum}: slower SSD promotion → less SSD wear & less big-file churn during large downloads.`);
                } else if (nextNum >= 4096) {
                    if (level === "info") level = "warn";
                    lines.push(`Raising migration_threshold to ${nextNum}: faster cache warmup, but causes more SSD write wear during bursts.`);
                } else {
                    lines.push(`Setting migration_threshold to ${nextNum}: balanced promotion rate (kernel default is 2048).`);
                }
            }
        }

        if (!lines.length) {
            lines.push("No changes selected yet. Changes take effect live via lvchange without unmounting or disconnecting PCs.");
        }
        return { level, lines };
    }

    const RAID_MIN_PVS = {
        linear: 1,
        striped: 2,
        raid0: 2,
        raid0_meta: 2,
        raid1: 2,
        raid5: 3,
        raid6: 5,
        raid10: 4,
    };

    const MD_RAID_MIN_DEVICES = {
        raid0: 2,
        raid1: 2,
        raid5: 3,
        raid6: 4,
        raid10: 4,
    };

    function estimateRaidUsableBytes(raidType, diskSizesBytes, options) {
        const opts = options || {};
        const backend = String(opts.backend || "lvm").trim().toLowerCase() === "mdraid" ? "mdraid" : "lvm";
        const minMap = backend === "mdraid" ? MD_RAID_MIN_DEVICES : RAID_MIN_PVS;
        const norm = String(raidType || "linear").trim().toLowerCase();
        const sizes = (Array.isArray(diskSizesBytes) ? diskSizesBytes : [])
            .map((v) => Number(v))
            .filter((n) => Number.isFinite(n) && n > 0);
        const pvCount = sizes.length;
        const rawBytes = sizes.reduce((sum, n) => sum + n, 0);

        if (!Object.prototype.hasOwnProperty.call(minMap, norm)) {
            return {
                valid: false,
                backend,
                raidType: norm,
                minPvs: 1,
                pvCount,
                rawBytes,
                usableBytes: 0,
                faultTolerance: 0,
                note: `Unsupported ${backend} RAID type '${norm}'.`,
            };
        }

        const minPvs = minMap[norm];
        if (pvCount < minPvs) {
            return {
                valid: false,
                backend,
                raidType: norm,
                minPvs,
                pvCount,
                rawBytes,
                usableBytes: 0,
                faultTolerance: 0,
                note: `${norm.toUpperCase()} (${backend}) requires at least ${minPvs} disk(s)/member(s) (${pvCount} selected).`,
            };
        }

        const minSize = Math.min(...sizes);
        const maxSize = Math.max(...sizes);
        let usableBytes = 0;
        let faultTolerance = 0;
        let note = "";

        if (norm === "linear") {
            usableBytes = rawBytes;
            note = `Concatenates ${pvCount} disk(s) for maximum capacity (no redundancy).`;
        } else if (norm === "striped" || norm === "raid0" || norm === "raid0_meta") {
            if (backend === "mdraid") {
                usableBytes = rawBytes;
                note = `mdadm RAID 0 striped across ${pvCount} device(s) (no redundancy).`;
            } else {
                usableBytes = minSize * pvCount;
                note = `Striped across ${pvCount} disk(s) for maximum throughput (no redundancy).`;
            }
        } else if (norm === "raid1") {
            usableBytes = minSize;
            faultTolerance = pvCount - 1;
            note = `2-way/N-way mirror across ${pvCount} device(s) (tolerates ${faultTolerance} failure(s)).`;
        } else if (norm === "raid5") {
            usableBytes = minSize * (pvCount - 1);
            faultTolerance = 1;
            note = `RAID 5 single parity (${pvCount - 1} data + 1 parity; tolerates 1 disk failure).`;
        } else if (norm === "raid6") {
            usableBytes = minSize * (pvCount - 2);
            faultTolerance = 2;
            note = `RAID 6 dual parity (${pvCount - 2} data + 2 parity; tolerates 2 disk failures).`;
        } else if (norm === "raid10") {
            if (backend === "mdraid") {
                usableBytes = Math.floor((minSize * pvCount) / 2);
                faultTolerance = 1;
                note = `mdadm RAID 10 across ${pvCount} device(s) (2 copies; tolerates 1+ disk failure).`;
            } else {
                const pairs = Math.floor(pvCount / 2);
                usableBytes = minSize * pairs;
                faultTolerance = 1;
                note = `RAID 10 (${pairs} mirrored pair(s); tolerates 1+ disk failure).`;
            }
        }

        if (norm !== "linear" && maxSize > minSize) {
            if (backend === "mdraid" && norm === "raid0") {
                note += " Mixed disk sizes use full raw capacity (striped across equal zones, linear tail).";
            } else {
                note += ` Mixed disk sizes cap ${backend === "mdraid" ? "array" : "LVM RAID"} members at ${formatBytes(minSize)}/disk.`;
            }
        }

        return {
            valid: true,
            backend,
            raidType: norm,
            minPvs,
            pvCount,
            rawBytes,
            usableBytes,
            faultTolerance,
            note,
        };
    }

    function suggestNextMdName(existingMdArrays) {
        const list = Array.isArray(existingMdArrays) ? existingMdArrays : [];
        const used = new Set();
        for (const md of list) {
            const k = String((md && (md.kname || md.name)) || "").trim().replace(/^\/dev\/(?:md\/)?/, "");
            if (k) {
                used.add(k.toLowerCase());
            }
            const arr = String((md && md.array_name) || "").trim();
            if (arr) {
                used.add(arr.toLowerCase());
            }
        }
        let n = 0;
        while (used.has(`md${n}`)) {
            n += 1;
        }
        return `md${n}`;
    }

    const VM_QUIESCENT_STATES = new Set([
        "STOPPED",
        "NOT_FOUND",
        "NOT_INSTALLED",
        "NOT_CONFIGURED",
    ]);

    function isVmQuiescentState(vmState) {
        const norm = String(vmState || "").trim().toUpperCase();
        return VM_QUIESCENT_STATES.has(norm);
    }

    function formatStorageSize(bytes) {
        if (bytes === null || bytes === undefined || bytes === "") {
            return "-";
        }
        const n = Number(bytes);
        if (!Number.isFinite(n) || n < 0) {
            return "-";
        }
        if (n >= 1024 ** 4) {
            return `${(n / (1024 ** 4)).toFixed(2)} TiB`;
        }
        return formatBytes(n);
    }

    const SIZE_PARSE_RE = /^\s*(\d+(?:\.\d+)?)\s*([bkmgtpe])?(?:i?b)?\s*$/i;
    const PCT_PARSE_RE = /^\s*(\d{1,3}(?:\.\d+)?)\s*%(?:FREE|VG|PVS|ORIGIN)?\s*$/i;
    const SIZE_MULT = {
        b: 1,
        k: 1024,
        m: 1024 ** 2,
        g: 1024 ** 3,
        t: 1024 ** 4,
        p: 1024 ** 5,
        e: 1024 ** 6,
    };

    function parseSizeInputToBytes(raw, referenceBytes) {
        const text = String(raw || "").trim();
        if (!text) {
            return null;
        }
        const lower = text.toLowerCase();
        if (lower === "remaining" || lower === "max") {
            const ref = Number(referenceBytes);
            return Number.isFinite(ref) && ref > 0 ? Math.floor(ref) : null;
        }
        const pctMatch = PCT_PARSE_RE.exec(text);
        if (pctMatch) {
            const pct = Number(pctMatch[1]);
            const ref = Number(referenceBytes);
            if (!Number.isFinite(pct) || pct <= 0 || pct > 100 || !Number.isFinite(ref) || ref <= 0) {
                return null;
            }
            return Math.floor((ref * pct) / 100);
        }
        const match = SIZE_PARSE_RE.exec(text);
        if (!match) {
            return null;
        }
        const num = Number(match[1]);
        const unit = (match[2] || "b").toLowerCase();
        const mult = SIZE_MULT[unit] || 1;
        if (!Number.isFinite(num) || num <= 0) {
            return null;
        }
        return Math.floor(num * mult);
    }

    function computeDiskPartitionPreview(totalBytes, partitions) {
        const total = Math.max(0, Number(totalBytes) || 0);
        const list = Array.isArray(partitions) ? partitions : [];
        if (!list.length) {
            return {
                valid: false,
                error: "Add at least one partition entry.",
                totalBytes: total,
                usedBytes: 0,
                remainingBytes: total,
                remainingPct: total > 0 ? 100 : 0,
                segments: total > 0
                    ? [{ kind: "free", isFree: true, role: "free", label: "Unallocated", bytes: total, pct: 100 }]
                    : [],
            };
        }

        let error = "";
        let fixedBytes = 0;
        const parsed = [];
        for (let i = 0; i < list.length; i++) {
            const item = list[i] || {};
            const role = String(item.role || "lvm").trim().toLowerCase() || "lvm";
            const label = String(item.label || item.partlabel || "").trim();
            const rawSize = String(item.size || "").trim();
            const isFill = !rawSize || ["remaining", "max", "100%", "100%free"].includes(rawSize.toLowerCase());
            if (isFill) {
                if (i < list.length - 1 && !error) {
                    error = `Partition #${i + 1} uses remaining space; only the final partition may omit an explicit size.`;
                }
                parsed.push({ index: i + 1, role, label, bytes: 0, isFill: true, isFree: false });
            } else {
                const bytes = parseSizeInputToBytes(rawSize);
                if (bytes === null || bytes < 16 * 1024 * 1024) {
                    if (!error) {
                        error = `Partition #${i + 1} size '${rawSize}' must be valid and at least 16 MiB (e.g. 200G, 512M).`;
                    }
                    parsed.push({ index: i + 1, role, label, bytes: 0, isFill: false, isFree: false });
                } else {
                    fixedBytes += bytes;
                    parsed.push({ index: i + 1, role, label, bytes, isFill: false, isFree: false });
                }
            }
        }

        if (total > 0 && fixedBytes > total && !error) {
            error = `Fixed partitions (${formatStorageSize(fixedBytes)}) exceed disk capacity (${formatStorageSize(total)}).`;
        }

        let usedBytes = fixedBytes;
        const hasTailFill = parsed.some((p) => p.isFill);
        if (hasTailFill) {
            const tail = parsed.find((p) => p.isFill);
            const fillBytes = total > 0 ? Math.max(0, total - fixedBytes) : 0;
            tail.bytes = fillBytes;
            usedBytes += fillBytes;
        }

        const remainingBytes = total > 0 ? Math.max(0, total - usedBytes) : 0;
        const segments = parsed.map((seg) => ({
            ...seg,
            kind: "part",
        }));
        if (total > 0 && remainingBytes > 0) {
            segments.push({
                kind: "free",
                isFree: true,
                role: "free",
                label: "Unallocated",
                bytes: remainingBytes,
            });
        }

        const denom = Math.max(total, usedBytes, 1);
        for (const seg of segments) {
            seg.pct = Math.max(0, (seg.bytes / denom) * 100);
        }

        return {
            valid: !error && (total === 0 || fixedBytes <= total),
            error,
            totalBytes: total,
            usedBytes,
            remainingBytes,
            remainingPct: total > 0 ? (remainingBytes / denom) * 100 : 0,
            segments,
        };
    }

    function _raidPhysicalMultiplier(raidType, pvCount, mirrors) {
        const norm = String(raidType || "linear").trim().toLowerCase();
        const n = Math.max(0, Number(pvCount) || 0);
        if (norm === "raid1") {
            const m = Math.max(1, Number(mirrors) || 1);
            return n > 0 ? Math.min(n, m + 1) : (m + 1);
        }
        if (norm === "raid5") {
            return n >= 3 ? n / (n - 1) : 1;
        }
        if (norm === "raid6") {
            return n >= 5 ? n / (n - 2) : 1;
        }
        if (norm === "raid10") {
            return 2;
        }
        return 1;
    }

    function computeNasSpacePlan(options) {
        const opts = options || {};
        const rawDisks = Array.isArray(opts.disks) ? opts.disks : [];
        const diskSizes = rawDisks
            .map((d) => {
                if (typeof d === "number") {
                    return d;
                }
                if (d && typeof d === "object") {
                    return Number(d.size_bytes ?? d.pv_free_bytes ?? d.pv_size_bytes ?? d.size ?? 0);
                }
                return 0;
            })
            .filter((n) => Number.isFinite(n) && n > 0);

        const raidType = String(opts.raidType || "raid5").trim().toLowerCase();
        const mirrors = opts.mirrors !== undefined && opts.mirrors !== null ? Number(opts.mirrors) : 1;
        const layout = String(opts.layout || "thinpool_master").trim().toLowerCase();
        const raidInfo = estimateRaidUsableBytes(raidType, diskSizes);
        const pvCount = raidInfo.pvCount;
        const rawBytes = raidInfo.rawBytes;
        const minSize = pvCount > 0 ? Math.min(...diskSizes) : 0;
        const raidCapRawBytes = raidType === "linear" ? rawBytes : minSize * pvCount;
        const primaryMult = _raidPhysicalMultiplier(raidType, pvCount, mirrors);

        let usableArrayBytes = raidInfo.usableBytes;
        if (raidType === "raid1" && raidInfo.valid) {
            usableArrayBytes = minSize;
        }

        const warnings = [];
        if (!raidInfo.valid) {
            warnings.push(raidInfo.note);
        } else if (raidType === "raid1" && (mirrors + 1) > pvCount) {
            warnings.push(`RAID 1 with ${mirrors} extra mirror copy (-m ${mirrors}) requires at least ${mirrors + 1} PVs.`);
        }

        const isThinpool = layout === "thinpool_master";
        const redundantMeta = isThinpool && ["raid1", "raid5", "raid6", "raid10"].includes(raidType) && pvCount >= 2;
        const parsedMeta = isThinpool ? (parseSizeInputToBytes(opts.metaSize || "1G", rawBytes) || 0) : 0;
        const metaRawBytes = isThinpool ? parsedMeta * (redundantMeta ? 2 : 1) : 0;

        let primaryRawBytes = 0;
        let primaryLogicalBytes = 0;
        const primaryInput = String((isThinpool ? opts.poolSize : opts.lvSize) || "").trim();
        const pctMatch = PCT_PARSE_RE.exec(primaryInput);
        if (pctMatch) {
            const pct = Number(pctMatch[1]);
            const peBytes = 4 * 1024 * 1024;
            const rmetaBytes = ["raid0_meta", "raid1", "raid5", "raid6", "raid10"].includes(raidType) ? peBytes : 0;
            const metaPerPvBytes = isThinpool && raidType !== "linear"
                ? parsedMeta + (redundantMeta ? peBytes : 0)
                : 0;
            const raidReserveRawBytes = (rmetaBytes + metaPerPvBytes) * pvCount;
            const baseRaw = Math.max(
                0,
                raidType !== "linear" && raidCapRawBytes > 0
                    ? raidCapRawBytes - raidReserveRawBytes
                    : rawBytes - metaRawBytes
            );
            primaryRawBytes = Math.floor((baseRaw * pct) / 100);
            primaryLogicalBytes = Math.floor(primaryRawBytes / primaryMult);
        } else {
            const explicitLogical = parseSizeInputToBytes(primaryInput, usableArrayBytes) || 0;
            primaryLogicalBytes = explicitLogical;
            primaryRawBytes = Math.round(explicitLogical * primaryMult);
        }

        let usedRaw = metaRawBytes + primaryRawBytes;

        let stagingRawBytes = 0;
        let stagingLogicalBytes = 0;
        if (opts.stagingOnVg) {
            const stRaid = String(opts.stagingRaidType || "linear").trim().toLowerCase();
            const stMult = _raidPhysicalMultiplier(stRaid, pvCount, 1);
            const remRaw = Math.max(0, rawBytes - usedRaw);
            stagingLogicalBytes = parseSizeInputToBytes(opts.stagingSize || "120G", remRaw) || 0;
            stagingRawBytes = Math.round(stagingLogicalBytes * stMult);
            usedRaw += stagingRawBytes;
        }

        const remainingRawBytes = rawBytes > 0 ? Math.max(0, rawBytes - usedRaw) : 0;
        const remainingUsableBytes = Math.floor(remainingRawBytes / primaryMult);
        const overflow = rawBytes > 0 && usedRaw > rawBytes;
        if (overflow) {
            warnings.push(
                `Allocated VG extents (${formatStorageSize(usedRaw)}) exceed selected PV raw capacity (${formatStorageSize(rawBytes)}).`
            );
        }
        if (raidType !== "linear" && raidCapRawBytes > 0 && primaryRawBytes + metaRawBytes > raidCapRawBytes) {
            warnings.push(
                `Primary ${raidType.toUpperCase()} allocation exceeds symmetric stripe capacity (${formatStorageSize(raidCapRawBytes)}).`
            );
        }

        const thinVirtualBytes = isThinpool
            ? (parseSizeInputToBytes(opts.lvSize || "", primaryLogicalBytes) || 0)
            : primaryLogicalBytes;
        if (isThinpool && primaryLogicalBytes > 0 && thinVirtualBytes > primaryLogicalBytes) {
            warnings.push(
                `Note: Thin Master virtual size (${formatStorageSize(thinVirtualBytes)}) is thinly over-provisioned beyond Thin Pool data size (${formatStorageSize(primaryLogicalBytes)}).`
            );
        }

        const denom = Math.max(rawBytes, usedRaw, 1);
        const segments = [];
        if (primaryRawBytes > 0) {
            segments.push({
                kind: "primary",
                label: isThinpool ? "Thin Pool (Games)" : "Master LV (Games)",
                rawBytes: primaryRawBytes,
                logicalBytes: primaryLogicalBytes,
                sizeText: primaryRawBytes !== primaryLogicalBytes
                    ? `${formatStorageSize(primaryLogicalBytes)} usable (${formatStorageSize(primaryRawBytes)} raw)`
                    : formatStorageSize(primaryRawBytes),
                pct: (primaryRawBytes / denom) * 100,
            });
        }
        if (metaRawBytes > 0) {
            segments.push({
                kind: "meta",
                label: "Pool Metadata",
                rawBytes: metaRawBytes,
                logicalBytes: parsedMeta,
                sizeText: redundantMeta
                    ? `${formatStorageSize(parsedMeta)} (${formatStorageSize(metaRawBytes)} raw)`
                    : formatStorageSize(metaRawBytes),
                pct: (metaRawBytes / denom) * 100,
            });
        }
        if (stagingRawBytes > 0) {
            segments.push({
                kind: "staging",
                label: "ext4 Steam Staging",
                rawBytes: stagingRawBytes,
                logicalBytes: stagingLogicalBytes,
                sizeText: stagingRawBytes !== stagingLogicalBytes
                    ? `${formatStorageSize(stagingLogicalBytes)} usable (${formatStorageSize(stagingRawBytes)} raw)`
                    : formatStorageSize(stagingRawBytes),
                pct: (stagingRawBytes / denom) * 100,
            });
        }
        if (remainingRawBytes > 0) {
            segments.push({
                kind: "free",
                label: "Free VG Space",
                rawBytes: remainingRawBytes,
                logicalBytes: remainingUsableBytes,
                sizeText: `${formatStorageSize(remainingRawBytes)} raw`,
                pct: (remainingRawBytes / denom) * 100,
            });
        }

        return {
            valid: raidInfo.valid && !overflow,
            raidInfo,
            pvCount,
            rawBytes,
            usableArrayBytes,
            metaRawBytes,
            primaryLogicalBytes,
            primaryRawBytes,
            thinVirtualBytes,
            stagingRawBytes,
            stagingLogicalBytes,
            usedRawBytes: usedRaw,
            remainingRawBytes,
            remainingUsableBytes,
            overflow,
            warnings,
            segments,
        };
    }

    function normalizePosixPath(raw) {
        const trimmed = String(raw || "").trim();
        if (!trimmed) {
            return "";
        }
        const collapsed = trimmed.replace(/\/+/g, "/");
        if (collapsed.length > 1 && collapsed.endsWith("/")) {
            return collapsed.slice(0, -1);
        }
        return collapsed;
    }

    function pathsOverlapOrParent(pathA, pathB) {
        const a = normalizePosixPath(pathA);
        const b = normalizePosixPath(pathB);
        if (!a || !b) {
            return false;
        }
        if (a === b) {
            return true;
        }
        if (a !== "/" && b.startsWith(`${a}/`)) {
            return true;
        }
        if (b !== "/" && a.startsWith(`${b}/`)) {
            return true;
        }
        return false;
    }

    function isStorageMountLockedByGameJob(mnt, cfgPaths) {
        if (!mnt || typeof mnt !== "object") {
            return false;
        }
        const cfg = cfgPaths && typeof cfgPaths === "object" ? cfgPaths : {};
        if (mnt.is_master_mount || mnt.is_staging) {
            return true;
        }
        return Boolean(
            pathsOverlapOrParent(mnt.mountpoint, cfg.mount_dir) ||
                pathsOverlapOrParent(mnt.mountpoint, cfg.steam_download_staging)
        );
    }

    function isStorageLvLockedByGameJob(lv, cfgPaths, hostMounts) {
        if (!lv || typeof lv !== "object") {
            return false;
        }
        const cfg = cfgPaths && typeof cfgPaths === "object" ? cfgPaths : {};
        const protectedSet = new Set(
            [
                cfg.master_lv,
                cfg.thinpool_lv,
                ...(Array.isArray(cfg.clones) ? cfg.clones : []),
            ].filter(Boolean)
        );
        if (lv.vg_name && cfg.vg && lv.vg_name === cfg.vg && protectedSet.has(lv.lv_name)) {
            return true;
        }
        for (const m of Array.isArray(hostMounts) ? hostMounts : []) {
            if (
                m &&
                m.vg_name === lv.vg_name &&
                m.lv_name === lv.lv_name &&
                isStorageMountLockedByGameJob(m, cfg)
            ) {
                return true;
            }
        }
        return false;
    }

    function _mountsOverlapGamePaths(mountsList, cfgPaths) {
        const cfg = cfgPaths && typeof cfgPaths === "object" ? cfgPaths : {};
        for (const mp of Array.isArray(mountsList) ? mountsList : []) {
            if (
                pathsOverlapOrParent(mp, cfg.mount_dir) ||
                pathsOverlapOrParent(mp, cfg.steam_download_staging)
            ) {
                return true;
            }
        }
        return false;
    }

    function isStorageDiskLockedByGameJob(disk, cfgPaths) {
        if (!disk || typeof disk !== "object") {
            return false;
        }
        const cfg = cfgPaths && typeof cfgPaths === "object" ? cfgPaths : {};
        if (
            cfg.vg &&
            (disk.vg_name === cfg.vg || (Array.isArray(disk.vgs) && disk.vgs.includes(cfg.vg)))
        ) {
            return true;
        }
        if (_mountsOverlapGamePaths(disk.mounts, cfg)) {
            return true;
        }
        for (const part of Array.isArray(disk.partitions) ? disk.partitions : []) {
            if (part && _mountsOverlapGamePaths(part.mounts, cfg)) {
                return true;
            }
        }
        return false;
    }

    function isStorageMdLockedByGameJob(md, cfgPaths) {
        if (!md || typeof md !== "object") {
            return false;
        }
        const cfg = cfgPaths && typeof cfgPaths === "object" ? cfgPaths : {};
        if (cfg.vg && md.vg_name === cfg.vg) {
            return true;
        }
        return _mountsOverlapGamePaths(md.mounts, cfg);
    }

    function formatThroughput(bytesPerSec) {
        const num = Number(bytesPerSec);
        if (!Number.isFinite(num) || num <= 0) {
            return "0 B/s";
        }
        const units = ["B/s", "KB/s", "MB/s", "GB/s", "TB/s"];
        let val = num;
        let idx = 0;
        while (val >= 1024 && idx < units.length - 1) {
            val /= 1024;
            idx += 1;
        }
        const decimals = idx === 0 ? 0 : val >= 100 ? 0 : val >= 10 ? 1 : 2;
        return `${val.toFixed(decimals)} ${units[idx]}`;
    }

    function formatIops(iops) {
        const num = Number(iops);
        if (!Number.isFinite(num) || num <= 0) {
            return "0";
        }
        if (num >= 10000) {
            return `${(num / 1000).toFixed(1)}k`;
        }
        if (num >= 100) {
            return Math.round(num).toLocaleString("en-US");
        }
        return num >= 10 ? num.toFixed(0) : num.toFixed(1);
    }

    function formatLatencyMs(ms) {
        if (ms === null || ms === undefined || ms === "") {
            return "—";
        }
        const num = Number(ms);
        if (!Number.isFinite(num)) {
            return "—";
        }
        const val = Math.max(0, num);
        if (val >= 1000) {
            return `${(val / 1000).toFixed(2)} s`;
        }
        if (val >= 100) {
            return `${val.toFixed(0)} ms`;
        }
        if (val >= 10) {
            return `${val.toFixed(1)} ms`;
        }
        if (val >= 1) {
            return `${val.toFixed(2)} ms`;
        }
        return `${val.toFixed(3)} ms`;
    }

    function formatLatencyPair(readMs, writeMs) {
        return `R ${formatLatencyMs(readMs)} · W ${formatLatencyMs(writeMs)}`;
    }

    function buildCloneIoDisplay(rec) {
        if (!rec || typeof rec !== "object") {
            return null;
        }
        if (rec.available === false) {
            return {
                available: false,
                error: rec.error || "I/O statistics unavailable",
                rwText: "—",
                iopsText: "—",
                iopsBreakdown: "",
                latencyText: "—",
                latencyBreakdown: "",
                avg1mText: "—",
                queueText: "—",
            };
        }
        const avg = rec.avg_1m && typeof rec.avg_1m === "object" ? rec.avg_1m : null;
        return {
            available: true,
            error: "",
            rwText: `R ${formatThroughput(rec.read_bytes_per_sec)} · W ${formatThroughput(rec.write_bytes_per_sec)}`,
            iopsText: formatIops(rec.total_iops),
            iopsBreakdown: `R ${formatIops(rec.read_iops)} · W ${formatIops(rec.write_iops)}`,
            latencyText: formatLatencyMs(rec.avg_total_latency_ms),
            latencyBreakdown: formatLatencyPair(rec.avg_read_latency_ms, rec.avg_write_latency_ms),
            avg1mText: avg
                ? `R ${formatThroughput(avg.read_bytes_per_sec)} · W ${formatThroughput(avg.write_bytes_per_sec)}`
                : "—",
            queueText: String(Math.max(0, Number(rec.queue_depth) || 0)),
        };
    }

    function formatSharedCacheTelemetry(cache) {
        if (!cache || typeof cache !== "object") {
            return "Shared cache telemetry unavailable.";
        }
        const backend = String(cache.backend || "none");
        const intervalReady = Boolean(cache.interval_ready);
        const scopeNote = "Shared by all clients — not attributable to one PC.";
        if (backend === "none") {
            return "No shared read cache attached. " + scopeNote;
        }
        if (cache.available === false) {
            const label = cache.label ? `${cache.label}. ` : "";
            const err = cache.error ? ` (${cache.error})` : "";
            return `${label}Cache telemetry unavailable${err}.`;
        }
        const hit = (v) => (typeof v === "number" && Number.isFinite(v) ? `${v.toFixed(1)}%` : "—");
        const count = (v) => {
            const n = Number(v);
            return Number.isFinite(n) ? Math.max(0, Math.round(n)).toLocaleString("en-US") : "—";
        };
        const parts = [];
        if (backend === "zfs-arc") {
            parts.push(`L1 ARC read hit ${hit(cache.read_hit_percent)}`);
            if (typeof cache.demand_data_hit_percent === "number") {
                parts.push(`demand-data ${hit(cache.demand_data_hit_percent)}`);
            }
            parts.push(`misses ${count(cache.read_misses)}`);
            if (cache.l2_present) {
                parts.push(`L2ARC hit ${hit(cache.l2_hit_percent)}`);
            } else {
                parts.push("no L2ARC attached");
            }
        } else if (backend === "lvm-dm-cache") {
            const mode = cache.mode ? `${cache.mode} ` : "";
            parts.push(`LVM dm-cache (${mode.trim() || "active"})`);
            parts.push(`read hit ${hit(cache.read_hit_percent)}`);
            parts.push(`write hit ${hit(cache.write_hit_percent)}`);
            if (cache.dirty_blocks !== null && cache.dirty_blocks !== undefined) {
                parts.push(`${count(cache.dirty_blocks)} dirty blocks`);
            }
        } else if (backend === "lvm-writecache") {
            parts.push(`LVM dm-writecache (${cache.mode || "writeback"})`);
            parts.push("write-only cache — no read hit rate");
            if (cache.dirty_blocks !== null && cache.dirty_blocks !== undefined) {
                parts.push(`${count(cache.dirty_blocks)} dirty blocks`);
            }
        } else {
            parts.push(cache.label || backend);
        }
        const source = intervalReady ? "live interval" : "cumulative";
        return `${parts.join(" · ")} · ${source}. ${scopeNote}`;
    }

    function classifyRaidHealthPillVariant(status) {
        const s = String(status || "").toLowerCase();
        if (s === "healthy") {
            return "ok";
        }
        if (s === "rebuilding" || s === "warning") {
            return "warn";
        }
        if (s === "degraded" || s === "failed" || s === "inactive") {
            return "danger";
        }
        return "neutral";
    }

    function classifySmartHealthPillVariant(status) {
        const s = String(status || "").toLowerCase();
        if (s === "healthy") {
            return "ok";
        }
        if (s === "warning") {
            return "warn";
        }
        if (s === "failing") {
            return "danger";
        }
        return "neutral";
    }

    function formatSmartCacheSummary(cacheInfo) {
        if (!cacheInfo || typeof cacheInfo !== "object") {
            return "SMART health not checked yet";
        }
        if (cacheInfo.smartctl_available === false) {
            return "smartctl not installed (install smartmontools for predictive disk health)";
        }
        const ageSec = Math.max(0, Number(cacheInfo.age_sec) || 0);
        const nextSec = Math.max(0, Number(cacheInfo.next_check_in_sec) || 0);
        const ageLabel =
            ageSec < 60
                ? "just now"
                : `${Math.floor(ageSec / 60)}m ago`;
        const nextLabel =
            nextSec <= 0
                ? "due now"
                : nextSec < 60
                  ? `${nextSec}s`
                  : `${Math.ceil(nextSec / 60)}m`;
        const origin = cacheInfo.cached
            ? `Cached (${ageLabel})`
            : cacheInfo.boot_fresh
              ? "Checked after boot"
              : "Checked just now";
        return `${origin} · Auto-polls every 30m (next in ${nextLabel})`;
    }

    function formatSmartIndicatorsSummary(diskHealth) {
        const ind = (diskHealth && diskHealth.indicators) || {};
        if (!ind || typeof ind !== "object" || Object.keys(ind).length === 0) {
            return "-";
        }
        if (
            ind.percentage_used !== undefined ||
            ind.available_spare !== undefined ||
            ind.media_errors !== undefined
        ) {
            const parts = [];
            if (ind.percentage_used !== undefined) {
                parts.push(`Wear ${ind.percentage_used}%`);
            }
            if (ind.available_spare !== undefined) {
                parts.push(`Spare ${ind.available_spare}%`);
            }
            if (ind.media_errors !== undefined) {
                parts.push(`Media Err ${ind.media_errors}`);
            }
            return parts.join(" · ") || "-";
        }
        const parts = [
            `Pending ${ind.current_pending_sectors ?? 0}`,
            `Realloc ${ind.reallocated_sectors ?? 0}`,
            `Uncorr ${ind.offline_uncorrectable ?? 0}`,
            `CRC ${ind.udma_crc_errors ?? 0}`,
        ];
        return parts.join(" · ");
    }

    /**
     * Split a string into chunks guaranteed to stay well under Cockpit's 128 KiB
     * WebSocket frame limit (even for multi-byte UTF-8 characters), without
     * splitting UTF-16 surrogate pairs across chunk boundaries.
     */
    function chunkStringForCockpit(text, maxChunkChars) {
        const str = String(text == null ? "" : text);
        const limit =
            Number.isInteger(maxChunkChars) && maxChunkChars >= 2
                ? maxChunkChars
                : 16384;
        if (!str.length) {
            return [];
        }
        if (str.length <= limit) {
            return [str];
        }
        const chunks = [];
        let offset = 0;
        while (offset < str.length) {
            let end = Math.min(offset + limit, str.length);
            if (end < str.length) {
                const code = str.charCodeAt(end - 1);
                // Avoid splitting a high surrogate (0xD800..0xDBFF) from its low surrogate.
                if (code >= 0xd800 && code <= 0xdbff) {
                    end -= 1;
                }
            }
            chunks.push(str.slice(offset, end));
            offset = end;
        }
        return chunks;
    }

    /**
     * Collapse full-subtree selections into their topmost fully-selected directory
     * paths (matching merge_clone_changes._expand_selection semantics) so folder
     * merges transmit a handful of directory prefixes instead of thousands of files.
     */
    function compressCloneSelectionPaths(reportFiles, selectedPaths) {
        const list = Array.from(selectedPaths || []).filter(
            (p) => typeof p === "string" && p.length > 0
        );
        if (!Array.isArray(reportFiles) || !reportFiles.length || list.length <= 1) {
            return Array.from(new Set(list));
        }

        const selectedSet = new Set(list);
        const allPathsSet = new Set();
        const eligibleSet = new Set();
        const totalEligibleByDir = new Map();
        const selectedEligibleByDir = new Map();

        for (const item of reportFiles) {
            if (!item || typeof item.path !== "string" || !item.path) {
                continue;
            }
            const rel = item.path;
            allPathsSet.add(rel);
            if (item.status !== "eligible") {
                continue;
            }
            eligibleSet.add(rel);
            const isSel = selectedSet.has(rel);
            let slash = rel.indexOf("/");
            while (slash > 0) {
                const dir = rel.slice(0, slash);
                totalEligibleByDir.set(dir, (totalEligibleByDir.get(dir) || 0) + 1);
                if (isSel) {
                    selectedEligibleByDir.set(
                        dir,
                        (selectedEligibleByDir.get(dir) || 0) + 1
                    );
                }
                slash = rel.indexOf("/", slash + 1);
            }
        }

        const out = [];
        const seenOut = new Set();
        for (const rel of selectedSet) {
            let emitted = rel;
            if (eligibleSet.has(rel)) {
                let slash = rel.indexOf("/");
                while (slash > 0) {
                    const dir = rel.slice(0, slash);
                    const total = totalEligibleByDir.get(dir) || 0;
                    const selCount = selectedEligibleByDir.get(dir) || 0;
                    if (total >= 2 && total === selCount && !allPathsSet.has(dir)) {
                        emitted = dir;
                        break;
                    }
                    slash = rel.indexOf("/", slash + 1);
                }
            }
            if (!seenOut.has(emitted)) {
                seenOut.add(emitted);
                out.push(emitted);
            }
        }
        return out;
    }

    const VALID_AI_MODES = new Set(["off", "advisory", "on"]);
    const AI_MODEL_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9._:/+-]{0,127}$/;
    const AI_KEEP_ALIVE_RE = /^(?:-1|0|\d+(?:ms|s|m|h))$/;

    function normalizeAiMode(raw) {
        const val = String(raw || "off").trim().toLowerCase();
        return VALID_AI_MODES.has(val) ? val : "off";
    }

    function classifyAiModePill(mode) {
        const norm = normalizeAiMode(mode);
        if (norm === "on") {
            return { text: "AI: ON", variant: "ok" };
        }
        if (norm === "advisory") {
            return { text: "AI: ADVISORY", variant: "warn" };
        }
        return { text: "AI: OFF", variant: "neutral" };
    }

    function classifyAiCategoryBadge(category) {
        const cat = String(category || "").trim().toLowerCase();
        if (cat === "shared_game_asset") {
            return { label: "Shared Resource", variant: "ok" };
        }
        if (cat === "shader_cache") {
            return { label: "Shader Cache", variant: "info" };
        }
        if (cat === "user_config") {
            return { label: "User Config", variant: "info" };
        }
        if (cat === "ephemeral_junk") {
            return { label: "Ephemeral Junk", variant: "neutral" };
        }
        return { label: "Manual Review", variant: "warn" };
    }

    function classifyAiStatusBadge(status) {
        const st = String(status || "").trim().toLowerCase();
        if (st === "pending_llm") {
            return { label: "Pending LLM", variant: "warn" };
        }
        if (st === "applied" || st === "approved_by_user") {
            return {
                label: st === "applied" ? "Applied (ON)" : "Approved",
                variant: "ok",
            };
        }
        if (st === "applied_ignored") {
            return { label: "Ignored (ON)", variant: "neutral" };
        }
        if (st === "advisory_logged") {
            return { label: "Advisory Logged", variant: "info" };
        }
        if (st === "skipped_low_confidence") {
            return { label: "Low Confidence", variant: "warn" };
        }
        if (st === "blocked_by_policy") {
            return { label: "Policy Blocked", variant: "danger" };
        }
        if (st === "reverted") {
            return { label: "Reverted", variant: "neutral" };
        }
        if (st === "dismissed") {
            return { label: "Dismissed", variant: "neutral" };
        }
        if (st === "error") {
            return { label: "AI Error", variant: "danger" };
        }
        return { label: st || "-", variant: "neutral" };
    }

    function canReevaluateAiDecision(decision) {
        if (!decision || typeof decision !== "object") {
            return false;
        }
        if (decision.applied) {
            return false;
        }
        const st = String(decision.status || "").trim().toLowerCase();
        if (st !== "error" && st !== "pending_llm") {
            return false;
        }
        return Boolean(String(decision.target_path || "").trim());
    }

    function canRevertAiDecision(decision) {
        if (!decision || typeof decision !== "object") {
            return false;
        }
        const st = String(decision.status || "").trim().toLowerCase();
        if (st === "reverted") {
            return false;
        }
        return Boolean(
            decision.applied ||
            st === "applied" ||
            st === "approved_by_user" ||
            st === "applied_ignored"
        );
    }

    function filterAiDecisions(decisions, filters) {
        const items = Array.isArray(decisions) ? decisions : [];
        const f = filters || {};
        const status = String(f.status || "").trim().toLowerCase();
        const category = String(f.category || "").trim().toLowerCase();
        const query = String(f.query || "").trim().toLowerCase();
        return items.filter((item) => {
            if (!item || typeof item !== "object") {
                return false;
            }
            if (status && String(item.status || "").toLowerCase() !== status) {
                return false;
            }
            if (category && String(item.category || "").toLowerCase() !== category) {
                return false;
            }
            if (query) {
                const hay = [
                    item.game_name,
                    item.game_scope,
                    item.target_path,
                    item.reason,
                    item.action,
                    item.clone,
                    item.model,
                    item.applied_summary,
                ]
                    .map((v) => String(v || "").toLowerCase())
                    .join(" ");
                if (!hay.includes(query)) {
                    return false;
                }
            }
            return true;
        });
    }

    function validateAiModelName(raw) {
        const model = String(raw || "").trim();
        if (!model || !AI_MODEL_NAME_RE.test(model)) {
            throw new Error("Invalid model name. Example: qwen3:0.6b, qwen3:1.7b, or gemma3:1b.");
        }
        return model;
    }

    function formatAiModelOptionLabel(item) {
        const name = typeof item === "string" ? item.trim() : String((item && item.name) || "").trim();
        if (!name) {
            return "";
        }
        const sizeBytes = item && typeof item === "object" ? Number(item.size_bytes) : NaN;
        if (Number.isFinite(sizeBytes) && sizeBytes > 0) {
            return `${name} (${formatBytes(sizeBytes)})`;
        }
        return name;
    }

    function findMatchingInstalledAiModel(typedName, models) {
        const needle = String(typedName || "").trim().toLowerCase();
        if (!needle || !Array.isArray(models) || !models.length) {
            return "";
        }
        const names = models
            .map((item) => (typeof item === "string" ? item : item && item.name))
            .map((n) => String(n || "").trim())
            .filter(Boolean);
        for (const n of names) {
            if (n.toLowerCase() === needle) {
                return n;
            }
        }
        const needleHasTag = needle.includes(":");
        for (const n of names) {
            const lower = n.toLowerCase();
            if (!needleHasTag && lower === `${needle}:latest`) {
                return n;
            }
            if (needleHasTag && needle.endsWith(":latest") && `${lower}:latest` === needle) {
                return n;
            }
        }
        return "";
    }

    function validateAiConfigDraft(draft) {
        const d = draft || {};
        const mode = String(d.mode || "off").trim().toLowerCase();
        if (!VALID_AI_MODES.has(mode)) {
            throw new Error(`Invalid AI mode '${d.mode}'. Expected off, advisory, or on.`);
        }
        const model = String(d.model || "").trim();
        if (!model || !AI_MODEL_NAME_RE.test(model)) {
            throw new Error("Invalid model name. Example: qwen3.5:2b or qwen3:4b.");
        }
        const llmUrl = String(d.llm_url || "").trim();
        if (!/^https?:\/\/[^/\s]+/i.test(llmUrl)) {
            throw new Error("LLM endpoint URL must start with http:// or https://.");
        }
        const keepAlive = String(d.keep_alive || "5m").trim();
        if (!AI_KEEP_ALIVE_RE.test(keepAlive)) {
            throw new Error("Invalid keep_alive value (examples: 5m, 0, 60s, 2m, -1).");
        }
        const minConf = Number(d.min_confidence);
        if (!Number.isFinite(minConf) || minConf < 0.5 || minConf > 0.99) {
            throw new Error("Min confidence must be between 0.50 and 0.99.");
        }
        const numCtx = Number(d.num_ctx);
        if (!Number.isInteger(numCtx) || numCtx < 512 || numCtx > 65536) {
            throw new Error("Context length (num_ctx) must be an integer between 512 and 65536.");
        }
        const numThread = Number(d.num_thread);
        if (!Number.isInteger(numThread) || numThread < 1 || numThread > 64) {
            throw new Error("CPU threads (num_thread) must be an integer between 1 and 64.");
        }
        if (d.llm_timeout_sec !== undefined) {
            const timeoutSec = Number(d.llm_timeout_sec);
            if (!Number.isFinite(timeoutSec) || timeoutSec < 5 || timeoutSec > 600) {
                throw new Error("LLM timeout (llm_timeout_sec) must be between 5 and 600 seconds.");
            }
        }
        if (d.num_batch !== undefined) {
            const numBatch = Number(d.num_batch);
            if (!Number.isInteger(numBatch) || numBatch < 16 || numBatch > 2048) {
                throw new Error("Prompt batch (num_batch) must be an integer between 16 and 2048.");
            }
        }
        if (d.num_predict !== undefined) {
            const numPredict = Number(d.num_predict);
            if (!Number.isInteger(numPredict) || numPredict < 64 || numPredict > 2048) {
                throw new Error("Max output tokens (num_predict) must be an integer between 64 and 2048.");
            }
        }
        if (d.vm_schedule_guard_minutes !== undefined) {
            const guardMin = Number(d.vm_schedule_guard_minutes);
            if (!Number.isInteger(guardMin) || guardMin < 0 || guardMin > 180) {
                throw new Error("VM schedule guard (vm_schedule_guard_minutes) must be an integer between 0 and 180.");
            }
        }
        if (d.searxng_enabled) {
            const sx = String(d.searxng_url || "").trim();
            if (!/^https?:\/\/[^/\s]+/i.test(sx)) {
                throw new Error("SearXNG URL must start with http:// or https://.");
            }
        }
        if (d.ludusavi_enabled) {
            const lu = String(d.ludusavi_url || "").trim();
            if (!/^https?:\/\/[^/\s]+/i.test(lu)) {
                throw new Error("Ludusavi manifest URL must start with http:// or https://.");
            }
        }
        return true;
    }

    function shouldOfferForceMaintenanceUnmount(err, options) {
        const opts = options || {};
        if (opts.enabled || opts.force) {
            return false;
        }
        if (!err || typeof err !== "object") {
            return false;
        }
        if (err.can_force_unmount === false) {
            return false;
        }
        if (err.can_force_unmount === true) {
            return true;
        }
        return err.code === "MAINTENANCE_UNMOUNT_FAILED";
    }

    function buildForceMaintenanceUnmountDialog(target, err) {
        const info = err && typeof err === "object" ? err : {};
        const targetLabel =
            target === "master"
                ? "lv_game_master"
                : String(target || "maintenance volume");
        const mountDir = info.mount_dir ? ` (${info.mount_dir})` : "";
        const reason = info.error || formatCockpitError(err);
        const lines = [
            `Failed to unmount ${targetLabel}${mountDir}:`,
            reason,
        ];
        const procs = Array.isArray(info.busy_processes) ? info.busy_processes : [];
        if (procs.length > 0) {
            lines.push("");
            lines.push("Processes currently keeping this mount point busy:");
            const shown = procs.slice(0, 8);
            for (const p of shown) {
                const pid = p && p.pid !== undefined ? String(p.pid) : "?";
                const comm = p && p.comm ? String(p.comm) : "process";
                const user = p && p.user ? `, user ${p.user}` : "";
                const cmd =
                    p && p.cmdline && p.cmdline !== comm ? ` — ${p.cmdline}` : "";
                lines.push(`• ${comm} (PID ${pid}${user})${cmd}`);
            }
            if (procs.length > shown.length) {
                lines.push(`• ...and ${procs.length - shown.length} more process(es)`);
            }
        }
        lines.push("");
        lines.push(
            procs.length > 0
                ? "Retry with Force Unmount? This will terminate the processes making the mount point busy (SIGTERM, then SIGKILL if needed), unmount the volume, and restore its iSCSI export."
                : "Retry with Force Unmount? This will kill any process making the mount point busy (SIGTERM, then SIGKILL if needed), unmount the volume, and restore its iSCSI export."
        );
        return {
            title: "Unmount Failed — Retry Force Unmount?",
            body: lines.join("\n"),
            confirmLabel: "Force Unmount",
            isDanger: true,
        };
    }

    // -----------------------------------------------------------------------
    // OpenZFS Formatting, Validation & Capacity Estimation Helpers
    // -----------------------------------------------------------------------

    const ZFS_POOL_NAME_RE = /^[A-Za-z][A-Za-z0-9_.:-]{0,63}$/;
    const ZFS_RESERVED_POOL_NAMES = new Set([
        "mirror", "raidz", "raidz1", "raidz2", "raidz3", "draid", "draid1", "draid2", "draid3",
        "spare", "spares", "log", "logs", "cache", "special", "dedup",
    ]);
    const ZFS_SNAP_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,126}$/;

    function validateZfsPoolName(raw) {
        const cleaned = String(raw || "").trim();
        if (!cleaned || !ZFS_POOL_NAME_RE.test(cleaned)) {
            throw new Error("Pool name must start with a letter and use only [A-Za-z0-9_.:-] (1-64 chars).");
        }
        if (ZFS_RESERVED_POOL_NAMES.has(cleaned.toLowerCase())) {
            throw new Error(`'${cleaned}' is a reserved ZFS keyword.`);
        }
        return cleaned;
    }

    function validateZfsDatasetName(raw) {
        const cleaned = String(raw || "").trim().replace(/^\/+|\/+$/g, "");
        if (!cleaned || cleaned.includes("@") || cleaned.includes("#") || cleaned.includes("..")) {
            throw new Error("Invalid ZFS dataset/ZVOL path.");
        }
        const parts = cleaned.split("/");
        validateZfsPoolName(parts[0]);
        for (let i = 1; i < parts.length; i += 1) {
            if (!ZFS_SNAP_NAME_RE.test(parts[i]) || parts[i] === "." || parts[i] === "..") {
                throw new Error(`Invalid dataset path component '${parts[i]}'.`);
            }
        }
        return parts.join("/");
    }

    function validateZfsSnapshotName(raw) {
        const cleaned = String(raw || "").trim().replace(/^@/, "");
        if (!cleaned || !ZFS_SNAP_NAME_RE.test(cleaned)) {
            throw new Error("Snapshot name must match [A-Za-z0-9][A-Za-z0-9_.:-]* (no spaces or '/').");
        }
        return cleaned;
    }

    function formatZfsBlockSize(bytesVal) {
        const n = Number(bytesVal);
        if (!Number.isFinite(n) || n <= 0) {
            return "-";
        }
        if (n >= 1024 * 1024 && n % (1024 * 1024) === 0) {
            return `${n / (1024 * 1024)}M`;
        }
        if (n >= 1024 && n % 1024 === 0) {
            return `${n / 1024}K`;
        }
        return `${n}B`;
    }

    function classifyZfsPoolHealthVariant(healthStatus, rawHealth) {
        const st = String(healthStatus || "").toLowerCase();
        if (st === "failed" || st === "degraded") {
            return "danger";
        }
        if (st === "rebuilding" || st === "warning") {
            return "warn";
        }
        if (st === "healthy") {
            return "ok";
        }
        const raw = String(rawHealth || "").toUpperCase();
        if (raw === "ONLINE") {
            return "ok";
        }
        if (raw === "DEGRADED") {
            return "warn";
        }
        if (raw === "FAULTED" || raw === "UNAVAIL" || raw === "SUSPENDED") {
            return "danger";
        }
        return "neutral";
    }

    const ZFS_RAID_MIN_DEVICES = Object.freeze({
        stripe: 1,
        mirror: 2,
        raidz1: 3,
        raidz2: 4,
        raidz3: 5,
    });

    function validateZfsCustomVdevs(customVdevs) {
        if (!Array.isArray(customVdevs) || customVdevs.length === 0) {
            throw new Error("Custom topology requires at least one vdev group.");
        }
        const seenDevices = new Set();
        return customVdevs.map((spec, idx) => {
            const label = `Custom vdev #${idx + 1}`;
            if (!spec || typeof spec !== "object" || Array.isArray(spec)) {
                throw new Error(`${label} must define a vdev type and devices.`);
            }
            const type = String(spec.type || "").trim().toLowerCase();
            if (!Object.prototype.hasOwnProperty.call(ZFS_RAID_MIN_DEVICES, type)) {
                throw new Error(
                    `${label}: unsupported type '${type || "(empty)"}'. Use stripe, mirror, raidz1, raidz2, or raidz3.`
                );
            }
            const rawDevices = Array.isArray(spec.devices) ? spec.devices : [];
            const devices = [];
            for (const raw of rawDevices) {
                const dev = String(raw || "").trim();
                if (!dev) continue;
                if (!dev.startsWith("/dev/")) {
                    throw new Error(`${label}: invalid device path '${dev}'.`);
                }
                if (seenDevices.has(dev)) {
                    throw new Error(`Device '${dev}' is assigned to more than one custom vdev group.`);
                }
                seenDevices.add(dev);
                devices.push(dev);
            }
            const minDevices = ZFS_RAID_MIN_DEVICES[type];
            if (devices.length < minDevices) {
                throw new Error(
                    `${label} (${type}) requires at least ${minDevices} device(s) (got ${devices.length}).`
                );
            }
            return { type, devices };
        });
    }

    function lookupZfsDeviceSize(sizesByDevice, dev) {
        if (!sizesByDevice) {
            return 0;
        }
        if (typeof sizesByDevice === "function") {
            return Number(sizesByDevice(dev)) || 0;
        }
        if (sizesByDevice instanceof Map) {
            return Number(sizesByDevice.get(dev)) || 0;
        }
        if (Array.isArray(sizesByDevice)) {
            const found = sizesByDevice.find(
                (it) => it && (it.value === dev || it.name === dev || it.device === dev)
            );
            return Number(found && found.sizeBytes) || 0;
        }
        return Number(sizesByDevice[dev]) || 0;
    }

    function estimateZfsUsableBytes(raidType, deviceSizesBytes) {
        const sizes = (Array.isArray(deviceSizesBytes) ? deviceSizesBytes : [])
            .map((x) => Number(x) || 0)
            .filter((x) => x > 0);
        const n = sizes.length;
        if (!n) {
            return { rawBytes: 0, usableBytes: 0, comfortableBytes: 0, warning: "" };
        }
        const total = sizes.reduce((a, b) => a + b, 0);
        const minSize = Math.min(...sizes);
        const maxSize = Math.max(...sizes);
        const mismatched = maxSize > minSize * 1.05;
        const wastedRaw = Math.max(0, total - minSize * n);
        const rt = String(raidType || "raidz1").toLowerCase();
        let usable = 0;
        let warning = "";
        const mismatchNote =
            wastedRaw > 0 ? ` (wastes ~${formatStorageSize(wastedRaw)} raw)` : "";

        if (rt === "stripe") {
            usable = total;
            warning = "No redundancy — losing any single disk loses the entire pool.";
            if (mismatched) {
                warning = "Mismatched disk sizes in a stripe use full capacity, but no disk can fail without losing the pool.";
            }
        } else if (rt === "mirror") {
            if (n < 2) {
                return { rawBytes: total, usableBytes: 0, comfortableBytes: 0, warning: "Mirror needs >= 2 disks." };
            }
            if (n >= 4 && n % 2 === 0) {
                for (let i = 0; i < n; i += 2) {
                    usable += Math.min(sizes[i], sizes[i + 1]);
                }
            } else {
                usable = minSize;
            }
            if (mismatched) {
                warning =
                    `Mismatched disk sizes in mirror pairs truncate larger drives to the smaller member's size${mismatchNote}. ` +
                    "Use Custom Mixed Vdevs to put equal-size disks together.";
            }
        } else if (rt === "raidz1") {
            if (n < 3) {
                return { rawBytes: total, usableBytes: 0, comfortableBytes: 0, warning: "RAIDZ1 needs >= 3 disks." };
            }
            usable = minSize * (n - 1);
            if (mismatched) {
                warning =
                    `Mismatched disk sizes in RAIDZ1 truncate larger drives to the smallest drive's size${mismatchNote}. ` +
                    "Consider Custom Mixed Vdevs (e.g. RAIDZ1 on equal-size disks + mirror/stripe for the rest).";
            }
        } else if (rt === "raidz2") {
            if (n < 4) {
                return { rawBytes: total, usableBytes: 0, comfortableBytes: 0, warning: "RAIDZ2 needs >= 4 disks." };
            }
            usable = minSize * (n - 2);
            if (mismatched) {
                warning =
                    `Mismatched disk sizes in RAIDZ2 truncate larger drives to the smallest drive's size${mismatchNote}. ` +
                    "Consider Custom Mixed Vdevs (e.g. RAIDZ2 on equal-size disks + mirror/stripe for the rest).";
            }
        } else if (rt === "raidz3") {
            if (n < 5) {
                return { rawBytes: total, usableBytes: 0, comfortableBytes: 0, warning: "RAIDZ3 needs >= 5 disks." };
            }
            usable = minSize * (n - 3);
            if (mismatched) {
                warning =
                    `Mismatched disk sizes in RAIDZ3 truncate larger drives to the smallest drive's size${mismatchNote}. ` +
                    "Consider Custom Mixed Vdevs (e.g. RAIDZ3 on equal-size disks + mirror/stripe for the rest).";
            }
        }
        return {
            rawBytes: total,
            usableBytes: usable,
            comfortableBytes: Math.floor(usable * 0.8),
            warning,
        };
    }

    function estimateZfsCustomVdevs(customVdevs, sizesByDevice) {
        const vdevs = validateZfsCustomVdevs(customVdevs);
        let rawBytes = 0;
        let usableBytes = 0;
        const warnings = [];
        const groups = vdevs.map((vdev, idx) => {
            const sizes = vdev.devices.map((dev) => lookupZfsDeviceSize(sizesByDevice, dev));
            const est = estimateZfsUsableBytes(vdev.type, sizes);
            rawBytes += est.rawBytes;
            usableBytes += est.usableBytes;
            const missing = sizes.filter((s) => !(s > 0)).length;
            if (missing > 0) {
                warnings.push(`Vdev ${idx + 1} (${vdev.type}): missing size for ${missing} device(s).`);
            }
            if (est.warning) {
                warnings.push(`Vdev ${idx + 1} (${vdev.type}): ${est.warning}`);
            }
            return {
                type: vdev.type,
                devices: vdev.devices.slice(),
                deviceCount: vdev.devices.length,
                rawBytes: est.rawBytes,
                usableBytes: est.usableBytes,
                warning: est.warning || "",
            };
        });
        return {
            rawBytes,
            usableBytes,
            comfortableBytes: Math.floor(usableBytes * 0.8),
            warning: warnings.join(" "),
            groups,
        };
    }

    function formatZfsArcSummary(arcStats) {
        if (!arcStats || !arcStats.available) {
            return "ZFS ARC telemetry unavailable";
        }
        const sizeStr = formatBytes(arcStats.size_bytes || 0);
        const maxStr = formatBytes(arcStats.c_max_bytes || 0);
        const hitStr =
            typeof arcStats.hit_ratio_percent === "number"
                ? `${arcStats.hit_ratio_percent.toFixed(1)}% hit`
                : "hit N/A";
        const ratioStr =
            typeof arcStats.compression_ratio === "number"
                ? ` · ${arcStats.compression_ratio.toFixed(2)}x comp`
                : "";
        return `ARC ${sizeStr} / ${maxStr} (${hitStr}${ratioStr})`;
    }

    function buildZfsTuningPayload(form) {
        const mib = 1024 * 1024;
        const params = {};
        if (form.arcMaxMb !== "" && form.arcMaxMb !== undefined && form.arcMaxMb !== null) {
            const v = Number(form.arcMaxMb);
            if (!Number.isFinite(v) || v < 0) {
                throw new Error("zfs_arc_max (MiB) must be 0 (auto) or >= 256.");
            }
            params.zfs_arc_max = Math.round(v) * mib;
        }
        if (form.arcMinMb !== "" && form.arcMinMb !== undefined && form.arcMinMb !== null) {
            const v = Number(form.arcMinMb);
            if (!Number.isFinite(v) || v < 0) {
                throw new Error("zfs_arc_min (MiB) must be 0 (auto) or >= 256.");
            }
            params.zfs_arc_min = Math.round(v) * mib;
        }
        if (form.compressedArc !== undefined && form.compressedArc !== null) {
            params.zfs_compressed_arc_enabled = form.compressedArc ? 1 : 0;
        }
        if (form.l2arcNoprefetch !== undefined && form.l2arcNoprefetch !== null) {
            params.l2arc_noprefetch = Number(form.l2arcNoprefetch) ? 1 : 0;
        }
        if (form.l2arcWriteMaxMb !== "" && form.l2arcWriteMaxMb !== undefined && form.l2arcWriteMaxMb !== null) {
            const v = Number(form.l2arcWriteMaxMb);
            if (!Number.isFinite(v) || v < 1 || v > 2048) {
                throw new Error("l2arc_write_max must be 1–2048 MiB/s.");
            }
            params.l2arc_write_max = Math.round(v) * mib;
        }
        if (form.l2arcWriteBoostMb !== "" && form.l2arcWriteBoostMb !== undefined && form.l2arcWriteBoostMb !== null) {
            const v = Number(form.l2arcWriteBoostMb);
            if (!Number.isFinite(v) || v < 1 || v > 2048) {
                throw new Error("l2arc_write_boost must be 1–2048 MiB/s.");
            }
            params.l2arc_write_boost = Math.round(v) * mib;
        }
        if (form.l2arcRebuild !== undefined && form.l2arcRebuild !== null) {
            params.l2arc_rebuild_enabled = form.l2arcRebuild ? 1 : 0;
        }
        if (form.txgTimeout !== "" && form.txgTimeout !== undefined && form.txgTimeout !== null) {
            const v = Number(form.txgTimeout);
            if (!Number.isFinite(v) || v < 1 || v > 60) {
                throw new Error("zfs_txg_timeout must be 1–60 seconds.");
            }
            params.zfs_txg_timeout = Math.round(v);
        }
        return params;
    }

    // -----------------------------------------------------------------------
    // UI Revamp Helpers: Backend Visibility, Schedule Filtering, Setup Tour
    // -----------------------------------------------------------------------

    function normalizeStorageBackend(raw) {
        return String(raw || "").trim().toLowerCase() === "zfs" ? "zfs" : "lvm";
    }

    function isStorageElementVisibleForBackend(elementBackend, activeBackend, showHidden) {
        const elB = String(elementBackend || "").trim().toLowerCase();
        if (!elB || elB === "all" || elB === "shared") {
            return true;
        }
        if (Boolean(showHidden)) {
            return true;
        }
        return elB === normalizeStorageBackend(activeBackend);
    }

    function filterRaidHealthForBackend(raidArrays, activeBackend, showHidden) {
        const list = Array.isArray(raidArrays) ? raidArrays : [];
        const active = normalizeStorageBackend(activeBackend);
        const visible = [];
        const hiddenDegraded = [];
        let hiddenCount = 0;

        for (const r of list) {
            const kind = String((r && r.kind) || "").toLowerCase();
            const isZfsRow = kind === "zfs";
            const matches = active === "zfs" ? isZfsRow : !isZfsRow;
            if (matches || Boolean(showHidden)) {
                visible.push(r);
            } else {
                hiddenCount += 1;
                if (["degraded", "failed", "inactive", "rebuilding", "warning"].includes(String(r.health_status || ""))) {
                    hiddenDegraded.push(r);
                }
            }
        }
        return {
            visible,
            hiddenCount,
            hiddenDegraded,
        };
    }

    function filterScheduleTargets(defs, allowLegacyVmUpdate) {
        const list = Array.isArray(defs) ? defs : [];
        if (Boolean(allowLegacyVmUpdate)) {
            return list.slice();
        }
        return list.filter((item) => {
            const target = typeof item === "string" ? item : (item && item.target);
            return String(target || "").toLowerCase() !== "vm";
        });
    }

    function generateDefaultCloneNames(count, prefix) {
        const n = Math.max(0, Math.min(16, Number.parseInt(String(count || 0), 10) || 0));
        const pfx = String(prefix || "lv_game_pc").trim() || "lv_game_pc";
        const out = [];
        for (let i = 1; i <= n; i += 1) {
            out.push(`${pfx}${i}`);
        }
        return out;
    }

    function recommendTourLayout(selectedDisks, backend) {
        const disks = Array.isArray(selectedDisks) ? selectedDisks : [];
        const b = normalizeStorageBackend(backend);
        const sizes = disks.map((d) => Number(d && d.sizeBytes) || 0);
        const count = disks.length;

        if (count === 0) {
            return {
                raid: b === "zfs" ? "raidz1" : "raid5",
                mixedSizes: false,
                useCustomVdevs: false,
                rawBytes: 0,
                usableBytes: 0,
                comfortableBytes: 0,
                note: "Select one or more available disks to see recommended layout and capacity.",
            };
        }

        const positiveSizes = sizes.filter((s) => s > 0);
        const minSize = positiveSizes.length ? Math.min(...positiveSizes) : 0;
        const maxSize = positiveSizes.length ? Math.max(...positiveSizes) : 0;
        const mixedSizes = positiveSizes.length >= 2 && minSize > 0 && (maxSize - minSize) / maxSize > 0.08;

        let raid;
        let note;
        let useCustomVdevs = false;

        if (b === "zfs") {
            if (count === 1) {
                raid = "stripe";
                note = "Single disk ZFS pool (no redundancy). Good for testing or single large SSD/HDD.";
            } else if (count === 2) {
                raid = mixedSizes ? "stripe" : "mirror";
                note = mixedSizes
                    ? "2 mixed-size disks: Stripe uses full capacity (no redundancy); Mirror limits capacity to the smaller disk."
                    : "2 equal disks: ZFS Mirror (RAID 1) recommended for high random read IOPS and 1-disk fault tolerance.";
            } else if (count === 3) {
                raid = "raidz1";
                useCustomVdevs = mixedSizes;
                note = mixedSizes
                    ? "Mixed disk sizes detected: custom vdev grouping can maximize usable space."
                    : "3 disks: RAIDZ1 recommended (1-disk fault tolerance with ~67% usable capacity).";
            } else if (count === 4) {
                raid = mixedSizes ? "raidz1" : "mirror";
                useCustomVdevs = mixedSizes;
                note = mixedSizes
                    ? "Mixed disk sizes detected: custom vdev groups recommended to pair equal-size drives."
                    : "4 equal disks: Striped Mirrors (RAID 10) gives the fastest multi-PC gaming IOPS, or choose RAIDZ1 for more space.";
            } else {
                raid = "raidz1";
                useCustomVdevs = mixedSizes;
                note = mixedSizes
                    ? "Mixed disk sizes detected: custom vdev groups recommended to pair equal-size drives."
                    : `${count} disks: RAIDZ1 (or RAIDZ2 for 2-disk fault tolerance) gives balanced capacity and protection.`;
            }
            const est = estimateZfsUsableBytes(raid, sizes);
            return {
                raid,
                mixedSizes,
                useCustomVdevs,
                rawBytes: est.rawBytes,
                usableBytes: est.usableBytes,
                comfortableBytes: est.comfortableBytes,
                warning: est.warning || "",
                note,
            };
        }

        // LVM backend
        if (count === 1) {
            raid = "linear";
            note = "Single disk LVM Volume Group + Thin Pool (no redundancy).";
        } else if (count === 2) {
            raid = mixedSizes ? "linear" : "raid1";
            note = mixedSizes
                ? "2 mixed-size disks: Linear spans full space; RAID 1/0 limits each leg to the smaller disk."
                : "2 equal disks: LVM RAID 1 (mirrored) for fault tolerance, or RAID 0/Striped for maximum speed & capacity.";
        } else if (count === 3) {
            raid = "raid5";
            note = "3 disks: LVM RAID 5 recommended (1-disk fault tolerance with ~67% usable space).";
        } else if (count === 4) {
            raid = mixedSizes ? "raid5" : "raid10";
            note = mixedSizes
                ? "4 mixed-size disks: LVM RAID 5 (or Linear) recommended."
                : "4 equal disks: LVM RAID 10 gives the best multi-PC IOPS, or choose RAID 5 for more capacity.";
        } else {
            raid = "raid5";
            note = `${count} disks: LVM RAID 5 (or RAID 6 for 2-disk fault tolerance) balances capacity and protection.`;
        }

        const estLvm = estimateRaidUsableBytes(raid, sizes, { mirrors: 1 });
        return {
            raid,
            mixedSizes,
            useCustomVdevs: false,
            rawBytes: estLvm.rawBytes,
            usableBytes: estLvm.usableBytes,
            comfortableBytes: Math.floor(estLvm.usableBytes * 0.9),
            warning: estLvm.warning || "",
            note,
        };
    }

    const LVM_RAID_MIN_DEVICES = Object.freeze({
        linear: 1,
        raid0: 2,
        striped: 2,
        raid1: 2,
        raid5: 3,
        raid10: 4,
        raid6: 5,
    });

    function isRaidValidForDiskCount(raid, diskCount, backend) {
        const b = normalizeStorageBackend(backend);
        const rt = String(raid || "").trim().toLowerCase();
        const n = Math.max(0, Number(diskCount) || 0);
        const table = b === "zfs" ? ZFS_RAID_MIN_DEVICES : LVM_RAID_MIN_DEVICES;
        if (!Object.prototype.hasOwnProperty.call(table, rt)) {
            return {
                valid: false,
                minDevices: 1,
                reason: `Unsupported ${b.toUpperCase()} RAID level '${raid || ""}'.`,
            };
        }
        const minDevices = table[rt];
        if (n < minDevices) {
            return {
                valid: false,
                minDevices,
                reason: `${rt.toUpperCase()} requires at least ${minDevices} disk${minDevices === 1 ? "" : "s"} (currently ${n}).`,
            };
        }
        if (b === "lvm" && rt === "raid10" && n % 2 !== 0) {
            return {
                valid: false,
                minDevices: 4,
                reason: `LVM RAID 10 requires an even number of disks (>= 4; currently ${n}).`,
            };
        }
        return { valid: true, minDevices, reason: "" };
    }

    function computeTourLvmPlanSizing(opts) {
        const o = opts || {};
        const GiB = 1024 * 1024 * 1024;
        const dataUsableBytes = Math.max(0, Number(o.dataUsableBytes) || 0);
        const ssdSizeBytes = Math.max(0, Number(o.ssdSizeBytes) || 0);
        const enableCache = Boolean(o.enableCache);
        const enableStaging = Boolean(o.enableStaging);
        const dataGib = dataUsableBytes / GiB;
        const ssdGib = ssdSizeBytes / GiB;

        let metaSize = "1G";
        if (dataUsableBytes > 0) {
            if (dataGib < 20) metaSize = "64M";
            else if (dataGib < 100) metaSize = "256M";
            else if (dataGib < 500) metaSize = "512M";
        }

        let poolSize = "95%FREE";
        let cacheSize = "90%PVS";
        let stagingSize = "";
        let stagingOnSsd = false;

        if (enableStaging) {
            if (enableCache && ssdGib >= 64) {
                const stGib = Math.min(120, Math.max(20, Math.floor(ssdGib * 0.35)));
                const remPct = Math.floor(((ssdGib - stGib) / ssdGib) * 90);
                const cachePct = Math.max(50, Math.min(80, remPct));
                stagingOnSsd = true;
                stagingSize = `${stGib}G`;
                cacheSize = `${cachePct}%PVS`;
                poolSize = "95%FREE";
            } else {
                stagingOnSsd = false;
                if (enableCache) {
                    cacheSize = "90%PVS";
                }
                if (dataUsableBytes > 0) {
                    const poolPct = dataGib >= 1000 ? 85 : dataGib >= 300 ? 80 : 75;
                    poolSize = `${poolPct}%FREE`;
                    const freeForStagingGib = dataGib * (1 - poolPct / 100) * 0.75;
                    const targetGib = dataGib < 30
                        ? Math.max(2, Math.floor(dataGib * 0.15))
                        : Math.min(120, Math.max(10, Math.floor(dataGib * 0.12)));
                    const safeGib = Math.max(2, Math.floor(Math.min(targetGib, freeForStagingGib)));
                    stagingSize = `${safeGib}G`;
                } else {
                    poolSize = "80%FREE";
                    stagingSize = "60G";
                }
            }
        } else if (enableCache) {
            cacheSize = "95%PVS";
        }

        return {
            poolSize,
            metaSize,
            cacheSize,
            stagingSize,
            stagingOnSsd,
        };
    }

    function assignTourCloneInitiators(cloneNames, customInitiatorsCsv) {
        const clones = Array.isArray(cloneNames)
            ? cloneNames.map((c) => String(c || "").trim()).filter(Boolean)
            : [];
        const customRaw = String(customInitiatorsCsv || "")
            .split(",")
            .map((s) => s.trim())
            .filter(Boolean);

        const perClone = Object.create(null);
        if (customRaw.length > 0) {
            const norm = [];
            const seen = new Set();
            for (const rawIqn of customRaw) {
                const validated = validateIscsiIqn(rawIqn, "Initiator IQN");
                if (!seen.has(validated)) {
                    seen.add(validated);
                    norm.push(validated);
                }
            }
            for (const cname of clones) {
                perClone[cname] = norm.slice();
            }
            return {
                perClone,
                masterInitiators: norm.slice(),
            };
        }

        const prefix = "iqn.1991-05.com.microsoft:";
        const usedNumbers = new Set();
        const masterList = [];
        const seenMaster = new Set();

        for (const cname of clones) {
            let num = null;
            const mPc = /(?:^|[^a-z0-9])pc0*([1-9]\d*)(?:[^a-z0-9]|$)/i.exec(cname);
            const mTail = /(\d+)$/.exec(cname);
            if (mPc) {
                const cand = Number.parseInt(mPc[1], 10);
                if (Number.isFinite(cand) && cand > 0 && !usedNumbers.has(cand)) {
                    num = cand;
                }
            } else if (mTail) {
                const cand = Number.parseInt(mTail[1], 10);
                if (Number.isFinite(cand) && cand > 0 && !usedNumbers.has(cand)) {
                    num = cand;
                }
            }
            if (num === null) {
                let seq = 1;
                while (usedNumbers.has(seq)) {
                    seq += 1;
                }
                num = seq;
            }
            usedNumbers.add(num);
            const iqn = `${prefix}pc${num}`;
            perClone[cname] = [iqn];
            if (!seenMaster.has(iqn)) {
                seenMaster.add(iqn);
                masterList.push(iqn);
            }
        }

        if (masterList.length === 0) {
            masterList.push(`${prefix}pc1`);
        }

        return {
            perClone,
            masterInitiators: masterList,
        };
    }

    function validateTourPlan(plan, selectedDevicesInfo) {
        const p = plan || {};
        const errors = [];
        const warnings = [];
        const backend = normalizeStorageBackend(p.backend);
        const isZfs = backend === "zfs";
        const devices = Array.isArray(p.devices) ? p.devices.filter(Boolean) : [];
        const devInfoList = Array.isArray(selectedDevicesInfo) ? selectedDevicesInfo : [];

        if (devices.length === 0) {
            errors.push("Select at least one available disk or partition.");
        }

        // Check parent disk + child partition conflict and same-disk redundancy
        const wholeDisks = new Set();
        const parentDiskCounts = new Map();
        for (const info of devInfoList) {
            if (!info || !info.value) continue;
            if (!info.isPartition) {
                wholeDisks.add(info.value);
            }
            const rootDisk = info.parentDisk || info.value;
            parentDiskCounts.set(rootDisk, (parentDiskCounts.get(rootDisk) || 0) + 1);
        }
        for (const info of devInfoList) {
            if (info && info.isPartition && info.parentDisk && wholeDisks.has(info.parentDisk)) {
                errors.push(
                    `Cannot select both whole disk ${info.parentDisk} and its partition ${info.value}.`
                );
            }
        }

        const poolName = String(p.poolName || "").trim();
        if (!poolName) {
            errors.push(isZfs ? "ZFS pool name is required." : "LVM Volume Group name is required.");
        } else if (isZfs) {
            try {
                validateZfsPoolName(poolName);
            } catch (err) {
                errors.push(err.message);
            }
        } else if (!CLONE_NAME_RE.test(poolName) || poolName.length > 64) {
            errors.push(
                `Invalid LVM Volume Group name '${poolName}'. Use letters, digits, '.', '_', '+', or '-' (not starting with '-').`
            );
        }

        if (p.customVdevs) {
            try {
                validateZfsCustomVdevs(p.customVdevs);
            } catch (err) {
                errors.push(err.message);
            }
        } else if (devices.length > 0) {
            const raidCheck = isRaidValidForDiskCount(p.raid, devices.length, backend);
            if (!raidCheck.valid) {
                errors.push(raidCheck.reason);
            }
        }

        const isRedundantRaid = !["stripe", "linear", "raid0", "striped"].includes(
            String(p.raid || "").toLowerCase()
        );
        if (isRedundantRaid) {
            const sharedParents = Array.from(parentDiskCounts.entries())
                .filter(([, cnt]) => cnt > 1)
                .map(([disk]) => disk);
            if (sharedParents.length > 0) {
                warnings.push(
                    `Multiple partitions from ${sharedParents.join(", ")} are in the same ${String(p.raid || "").toUpperCase()} array — if that physical disk fails, redundancy is lost.`
                );
            }
        }

        const masterName = String(p.masterName || "").trim();
        if (!masterName) {
            errors.push("Master volume name is required.");
        } else if (!CLONE_NAME_RE.test(masterName) || masterName.length > 64) {
            errors.push(`Invalid master volume name '${masterName}'.`);
        } else if (masterName === "thinpool_game" || masterName === "lv_steam_staging") {
            errors.push(`Master volume name '${masterName}' is reserved.`);
        }

        const masterSize = String(p.masterSize || "").trim();
        const masterBytes = parseSizeInputToBytes(masterSize);
        if (!masterSize || !Number.isFinite(masterBytes) || masterBytes < 1024 * 1024 * 1024) {
            errors.push("Master virtual size must be a valid size >= 1G (for example: 2T or 500G).");
        }

        const cloneNames = Array.isArray(p.cloneNames) ? p.cloneNames : [];
        const seenClones = new Set();
        for (const cname of cloneNames) {
            const clean = String(cname || "").trim();
            if (!clean) continue;
            if (!CLONE_NAME_RE.test(clean) || clean.length > 64) {
                errors.push(`Invalid clone name '${clean}'.`);
            } else if (clean === masterName || clean === "thinpool_game" || clean === "lv_steam_staging") {
                errors.push(`Clone name '${clean}' conflicts with a reserved volume name.`);
            } else if (seenClones.has(clean)) {
                errors.push(`Duplicate clone name '${clean}'.`);
            } else {
                seenClones.add(clean);
            }
        }

        const aclMode = String(p.aclMode || "demo").trim().toLowerCase();
        if (aclMode !== "demo" && aclMode !== "static") {
            errors.push(`Unsupported iSCSI ACL mode '${p.aclMode}'.`);
        } else if (aclMode === "static" && String(p.initiators || "").trim()) {
            try {
                assignTourCloneInitiators(cloneNames, p.initiators);
            } catch (err) {
                errors.push(err.message);
            }
        }

        return {
            ok: errors.length === 0,
            errors,
            warnings,
        };
    }

    function computeSetupReadiness(st, inv) {
        const status = st || {};
        const storage = inv || null;
        const pathsInfo = (storage && storage.paths) || {};
        const backend = normalizeStorageBackend(
            pathsInfo.storage_backend || status.storage_backend || "lvm"
        );
        const master = status.master || {};
        const mIscsi = master.iscsi || {};
        const clones = Array.isArray(status.clones) ? status.clones : [];
        const units = status.units || {};

        const hasMaster = Boolean(master.exists);
        const masterIscsiReady = Boolean(mIscsi.exposed || mIscsi.has_saved_backup);
        const existingClones = clones.filter((c) => Boolean(c && c.lv_exists));
        const unprovClones = (storage && storage.clone_defaults && Array.isArray(storage.clone_defaults.unprovisioned_clones))
            ? storage.clone_defaults.unprovisioned_clones
            : [];
        const servedClones = existingClones.filter((c) => isCloneServed(c));
        const unservedClones = existingClones.filter(
            (c) => !isCloneServed(c) && Boolean(c.serving_known)
        );
        const clonesReady =
            clones.length > 0 &&
            unprovClones.length === 0 &&
            existingClones.length === clones.length;
        const cloneServingReady =
            existingClones.length > 0 && unservedClones.length === 0;
        const cloneServingDetail = !existingClones.length
            ? "No clone volumes yet"
            : unservedClones.length > 0
                ? `${unservedClones.length} of ${existingClones.length} clone(s) not served`
                : servedClones.length > 0
                    ? `${servedClones.length}/${existingClones.length} clone(s) served`
                    : "Serving status unavailable (read-only)";

        const stagingPath = pathsInfo.steam_download_staging || (status.system && status.system.steam_download_staging) || "";
        const stagingMount = (pathsInfo.mounts && pathsInfo.mounts.staging) || {};
        const stagingReady = Boolean(stagingPath) && !stagingMount.is_windows_fs;

        const watcherUnit = units["nas-clone-watcher.service"] || {};
        const watcherReady = Boolean(watcherUnit.installed && (watcherUnit.running || watcherUnit.enabled));

        const anyTimerInstalled = ["steam", "hoyo", "garena"].some((t) => {
            const info = status.schedule && status.schedule.targets && status.schedule.targets[t];
            return Boolean(info && info.timer_installed);
        });

        const steps = [
            {
                id: "master",
                label: backend === "zfs" ? "ZFS Pool & Master ZVOL" : "RAID & Master Volume",
                done: hasMaster,
                required: true,
                detail: hasMaster ? `${master.vg}/${master.lv}` : "Not created yet",
            },
            {
                id: "master_iscsi",
                label: "Master iSCSI Standby",
                done: masterIscsiReady,
                required: true,
                detail: masterIscsiReady ? "Target saved" : "Not configured",
            },
            {
                id: "clones",
                label: "PC Clones",
                done: clonesReady,
                required: true,
                detail: clonesReady
                    ? `${existingClones.length} clone${existingClones.length === 1 ? "" : "s"} provisioned`
                    : existingClones.length > 0
                        ? `${existingClones.length}/${clones.length} clone(s) provisioned`
                        : "No PC clones yet",
            },
            {
                id: "clone_serving",
                label: "iSCSI Serving",
                done: cloneServingReady,
                required: true,
                detail: cloneServingDetail,
            },
            {
                id: "staging",
                label: "Fast Steam Staging",
                done: stagingReady,
                required: false,
                detail: stagingReady ? stagingPath : "Optional (recommended)",
            },
            {
                id: "automation",
                label: "Watcher & Update Timers",
                done: watcherReady && anyTimerInstalled,
                required: false,
                detail:
                    watcherReady && anyTimerInstalled
                        ? "Watcher & timers active"
                        : watcherReady
                            ? "Watcher active; timers optional"
                            : "Not installed yet",
            },
        ];

        const requiredSteps = steps.filter((s) => s.required);
        const requiredDone = requiredSteps.filter((s) => s.done).length;
        const doneCount = steps.filter((s) => s.done).length;
        const configured = requiredDone === requiredSteps.length;
        const percent = Math.round((doneCount / steps.length) * 100);

        return {
            backend,
            configured,
            requiredDone,
            requiredTotal: requiredSteps.length,
            doneCount,
            totalCount: steps.length,
            percent,
            steps,
            summaryText: configured
                ? `NAS ready (${doneCount}/${steps.length} checks complete)`
                : `Setup incomplete (${requiredDone}/${requiredSteps.length} core steps done)`,
        };
    }

    function summarizeCloneBootAutostart(bootStatus, cloneRows, canEdit, busy) {
        const clones = Array.isArray(cloneRows) ? cloneRows : [];
        const hasAnyClone = clones.some((c) => Boolean(c && c.lv_exists));
        if (!hasAnyClone) {
            return {
                visible: false,
                checked: false,
                disabled: true,
                pillText: "-",
                pillVariant: "neutral",
                detailText: "",
            };
        }

        const boot = bootStatus && typeof bootStatus === "object" ? bootStatus : null;
        if (!boot) {
            return {
                visible: true,
                checked: false,
                disabled: true,
                pillText: "Unknown",
                pillVariant: "neutral",
                detailText: "Reboot auto-serve status could not be checked.",
            };
        }

        const supported = boot.supported !== false;
        const ready = Boolean(boot.ready);
        const userDisabled = Boolean(boot.user_disabled);
        const issues = Array.isArray(boot.issues) ? boot.issues.filter(Boolean) : [];
        const warnings = Array.isArray(boot.warnings) ? boot.warnings.filter(Boolean) : [];
        const unitLabel = boot.service_unit || "LIO service";
        const backendLabel = boot.storage_backend === "zfs" ? "OpenZFS" : "LVM";

        let pillText = "Needs setup";
        let pillVariant = "warn";
        let detailText = issues.join("; ");

        if (!supported) {
            pillText = "Unavailable";
            pillVariant = "neutral";
            if (!detailText) {
                detailText = "systemd LIO restore service was not found on this host.";
            }
        } else if (ready) {
            pillText = "Enabled";
            pillVariant = "ok";
            detailText = `${unitLabel} + ${backendLabel} boot ordering + saveconfig.json active.`;
            if (warnings.length > 0) {
                detailText += ` Note: ${warnings.join("; ")}`;
            }
        } else if (userDisabled && !issues.some((m) => /activation-skip|inactive|volmode=none/i.test(m))) {
            pillText = "Disabled";
            pillVariant = "neutral";
            detailText = "Disabled by user (existing sessions stay active; check to auto-serve on every reboot).";
        } else if (!detailText) {
            detailText = "Check to enable LIO service, storage boot ordering, and saveconfig.json.";
        }

        return {
            visible: true,
            checked: ready,
            disabled: !canEdit || Boolean(busy) || !supported,
            pillText,
            pillVariant,
            detailText,
        };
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
        parseCustomIntervalMinutes,
        formatSystemdCustomIntervalLines,
        formatCustomIntervalLabel,
        validateRelativeSubdir,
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
        parseHoyoBizList,
        buildSteamDlcInstallAppIds,
        validateSteamBrowseOptions,
        buildSteamModifyAppIds,
        filterSteamDlcs,
        buildJobProgressModel,
        buildInstallQueueModel,
        findQueueItemForSteam,
        findQueueItemForHoyo,
        mapGameActionToQueueArgs,
        isSteamAppTargetedByJob,
        classifySteamRowState,
        isHoyoGameTargetedByJob,
        classifyHoyoRowState,
        validateIscsiIqn,
        validateBackstoreName,
        suggestBackstoreName,
        extractIqnFromTargetLabel,
        extractUniqueTargetIqns,
        isCloneServed,
        suggestCloneIqn,
        suggestCloneInitiatorIqn,
        MD_RAID_MIN_DEVICES,
        formatRaidBadgeLabel,
        formatCacheSummary,
        formatCacheChunkSize,
        formatCachePolicyMeta,
        describeCacheModeTooltip,
        describeCacheHitTooltip,
        describeCacheTuneImpact,
        estimateRaidUsableBytes,
        suggestNextMdName,
        isVmQuiescentState,
        formatStorageSize,
        parseSizeInputToBytes,
        computeDiskPartitionPreview,
        computeNasSpacePlan,
        normalizePosixPath,
        pathsOverlapOrParent,
        isStorageMountLockedByGameJob,
        isStorageLvLockedByGameJob,
        isStorageDiskLockedByGameJob,
        isStorageMdLockedByGameJob,
        formatThroughput,
        formatIops,
        formatLatencyMs,
        formatLatencyPair,
        formatSharedCacheTelemetry,
        buildCloneIoDisplay,
        classifyRaidHealthPillVariant,
        classifySmartHealthPillVariant,
        formatSmartCacheSummary,
        formatSmartIndicatorsSummary,
        chunkStringForCockpit,
        compressCloneSelectionPaths,
        normalizeAiMode,
        classifyAiModePill,
        classifyAiCategoryBadge,
        classifyAiStatusBadge,
        canReevaluateAiDecision,
        canRevertAiDecision,
        filterAiDecisions,
        validateAiModelName,
        formatAiModelOptionLabel,
        findMatchingInstalledAiModel,
        validateAiConfigDraft,
        shouldOfferForceMaintenanceUnmount,
        buildForceMaintenanceUnmountDialog,
        validateZfsPoolName,
        validateZfsDatasetName,
        validateZfsSnapshotName,
        formatZfsBlockSize,
        classifyZfsPoolHealthVariant,
        ZFS_RAID_MIN_DEVICES,
        validateZfsCustomVdevs,
        estimateZfsUsableBytes,
        estimateZfsCustomVdevs,
        formatZfsArcSummary,
        buildZfsTuningPayload,
        normalizeStorageBackend,
        isStorageElementVisibleForBackend,
        filterRaidHealthForBackend,
        filterScheduleTargets,
        generateDefaultCloneNames,
        recommendTourLayout,
        LVM_RAID_MIN_DEVICES,
        isRaidValidForDiskCount,
        computeTourLvmPlanSizing,
        assignTourCloneInitiators,
        validateTourPlan,
        computeSetupReadiness,
        summarizeCloneBootAutostart,
    };
}));
