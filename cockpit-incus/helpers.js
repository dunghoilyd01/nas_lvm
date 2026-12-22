(function (root, factory) {
    "use strict";
    if (typeof module === "object" && module.exports) {
        module.exports = factory();
    } else {
        root.IncusCockpitHelpers = factory();
    }
}(typeof self !== "undefined" ? self : this, function () {
    "use strict";

    const NAME_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;
    const REMOTE_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/;
    const HOSTNAME_RE = /^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$/;
    const IPV4_RE = /^(?:25[0-5]|2[0-4]\d|1?\d?\d)(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){3}$/;

    function isWildcardHost(host) {
        const h = (host || "").trim().toLowerCase();
        return h === "" || h === "0.0.0.0" || h === "::" || h === "*";
    }

    function isValidIpv6Literal(value) {
        if (!value || !value.includes(":")) {
            return false;
        }
        return /^[0-9a-fA-F:]+$/.test(value);
    }

    function parseHttpsAddress(addr) {
        const raw = typeof addr === "string" ? addr.trim() : "";
        if (!raw || /\s/.test(raw)) {
            return { valid: false, host: "", port: null };
        }

        let host = "";
        let portStr = "";

        if (raw.startsWith("[")) {
            const match = raw.match(/^\[([^\]]+)\]:([0-9]{1,5})$/);
            if (!match) {
                return { valid: false, host: "", port: null };
            }
            host = match[1];
            portStr = match[2];
            if (!isValidIpv6Literal(host)) {
                return { valid: false, host: "", port: null };
            }
        } else {
            const parts = raw.split(":");
            if (parts.length !== 2) {
                return { valid: false, host: "", port: null };
            }
            host = parts[0];
            portStr = parts[1];
            if (!/^[0-9]{1,5}$/.test(portStr)) {
                return { valid: false, host: "", port: null };
            }
            if (host !== "") {
                if (/^[0-9.]+$/.test(host)) {
                    if (!IPV4_RE.test(host)) {
                        return { valid: false, host: "", port: null };
                    }
                } else if (!HOSTNAME_RE.test(host)) {
                    return { valid: false, host: "", port: null };
                }
            }
        }

        const port = Number(portStr);
        if (!Number.isInteger(port) || port < 1 || port > 65535) {
            return { valid: false, host: "", port: null };
        }

        return { valid: true, host, port };
    }

    function validateHttpsAddress(addr) {
        return parseHttpsAddress(addr).valid;
    }

    function validateCustomUrl(url) {
        const raw = typeof url === "string" ? url.trim() : "";
        if (!raw || /\s/.test(raw)) {
            return false;
        }
        try {
            const parsed = new URL(raw);
            return (parsed.protocol === "https:" || parsed.protocol === "http:") && Boolean(parsed.hostname);
        } catch (_err) {
            return false;
        }
    }

    function ensureUiSuffix(urlStr) {
        const parsed = new URL(urlStr);
        const path = parsed.pathname || "/";
        if (path === "/" || path === "") {
            parsed.pathname = "/ui/";
        } else if (path === "/ui") {
            parsed.pathname = "/ui/";
        }
        return parsed.toString();
    }

    function formatUrlHost(host) {
        const clean = (host || "").trim();
        if (!clean) {
            return "localhost";
        }
        if (clean.includes(":") && !clean.startsWith("[")) {
            return `[${clean}]`;
        }
        return clean;
    }

    function buildIncusUiUrl(options) {
        const opts = options || {};
        const customUrl = typeof opts.customUrl === "string" ? opts.customUrl.trim() : "";
        if (customUrl && validateCustomUrl(customUrl)) {
            return ensureUiSuffix(customUrl);
        }

        const parsed = parseHttpsAddress(opts.httpsAddress || "");
        const port = parsed.valid ? parsed.port : 8443;
        const bindHost = parsed.valid ? parsed.host : "";
        const targetHost = isWildcardHost(bindHost) ? (opts.windowHostname || "localhost") : bindHost;

        return `https://${formatUrlHost(targetHost)}:${port}/ui/`;
    }

    function validateClientName(name) {
        const raw = typeof name === "string" ? name.trim() : "";
        return NAME_RE.test(raw);
    }

    function validateRemoteName(name) {
        const raw = typeof name === "string" ? name.trim() : "";
        return REMOTE_NAME_RE.test(raw);
    }

    function extractTrustToken(output) {
        const lines = String(output || "")
            .split(/\r?\n/)
            .map((line) => line.trim())
            .filter(Boolean);
        if (lines.length === 0) {
            return "";
        }
        for (let i = lines.length - 1; i >= 0; i -= 1) {
            if (!/\s/.test(lines[i]) && lines[i].length >= 32) {
                return lines[i];
            }
        }
        return lines[lines.length - 1];
    }

    function formatFingerprintShort(fp) {
        const raw = typeof fp === "string" ? fp.trim() : "";
        if (!raw) {
            return "-";
        }
        if (raw.length <= 16) {
            return raw;
        }
        return `${raw.slice(0, 12)}…${raw.slice(-4)}`;
    }

    function classifyStatus(payload) {
        const p = payload || {};
        if (!p.installed) {
            return {
                state: "not_installed",
                label: "Not Installed",
                tone: "danger",
                message: "The incus CLI binary was not found on this host.",
            };
        }
        if (!p.daemon_reachable) {
            return {
                state: "daemon_stopped",
                label: p.permission_denied ? "Access Denied" : "Daemon Stopped",
                tone: p.permission_denied ? "warn" : "danger",
                message: p.permission_denied
                    ? "Enable Administrative Access in Cockpit or add your user to incus-admin."
                    : "Incus daemon is not responding on the local socket.",
            };
        }
        if (!p.ui_assets_present) {
            return {
                state: "ui_missing",
                label: "UI Missing",
                tone: "warn",
                message: "Incus Web UI static assets (incus-ui-canonical) were not found.",
            };
        }
        if (!p.https_address) {
            return {
                state: "https_disabled",
                label: "Setup Needed",
                tone: "warn",
                message: "core.https_address is unset, so the Incus Web UI is not listening on the network.",
            };
        }
        if (!p.ui_reachable) {
            const port = p.https_port || "8443";
            return {
                state: "ui_unreachable",
                label: `Unreachable :${port}`,
                tone: "warn",
                message: p.ui_error || `Could not reach https://127.0.0.1:${port}/ui/ from the host.`,
            };
        }
        const port = p.https_port || "8443";
        return {
            state: "ready",
            label: `Ready :${port}`,
            tone: "ok",
            message: `Incus Web UI is live on port ${port}.`,
        };
    }

    return {
        parseHttpsAddress,
        validateHttpsAddress,
        validateCustomUrl,
        buildIncusUiUrl,
        validateClientName,
        validateRemoteName,
        extractTrustToken,
        formatFingerprintShort,
        classifyStatus,
    };
}));
