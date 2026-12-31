/* global cockpit, IncusCockpitHelpers */
(function () {
    "use strict";

    const H = window.IncusCockpitHelpers;

    const DEFAULT_CONFIG = {
        apiScript: "/usr/share/cockpit/incus-ui/incus_cockpit_api.py",
        pythonBin: "/usr/bin/python3",
    };

    const STORAGE_KEY_CUSTOM_URL = "incusCockpit.customUrl";
    const STORAGE_KEY_BANNER_DISMISSED = "incusCockpit.firstTimeBannerDismissed";

    const QUICK_REMOTES = {
        docker: { name: "docker", url: "https://docker.io", protocol: "oci", label: "Docker Hub" },
        ghcr: { name: "ghcr", url: "https://ghcr.io", protocol: "oci", label: "GHCR" },
        quay: { name: "quay", url: "https://quay.io", protocol: "oci", label: "Quay.io" },
    };

    const state = {
        config: Object.assign({}, DEFAULT_CONFIG),
        adminAllowed: false,
        status: null,
        statusLoading: false,
        statusError: "",
        refreshSeq: 0,
        customUrl: "",
        bannerDismissed: false,
        loadedFrameUrl: "",
        busy: false,
        certTab: "pem",
    };

    const els = {};

    function byId(id) {
        return document.getElementById(id);
    }

    function bindElements() {
        const ids = [
            "status-badge",
            "status-badge-text",
            "count-vms",
            "count-containers",
            "count-oci",
            "btn-toggle-drawer",
            "btn-reload",
            "btn-fullscreen",
            "btn-open-tab",
            "first-time-banner",
            "btn-banner-setup",
            "btn-banner-dismiss",
            "error-banner",
            "error-banner-text",
            "btn-error-dismiss",
            "main-stage",
            "incus-frame",
            "setup-card-wrap",
            "setup-card-pill",
            "setup-card-title",
            "setup-card-message",
            "setup-card-extra",
            "setup-card-actions",
            "setup-card-note",
            "drawer-backdrop",
            "settings-drawer",
            "btn-close-drawer",
            "admin-notice",
            "input-https-address",
            "btn-save-https",
            "btn-disable-https",
            "svc-state-service",
            "svc-state-socket",
            "btn-svc-start",
            "btn-svc-restart",
            "input-custom-url",
            "btn-save-custom-url",
            "btn-reset-custom-url",
            "resolved-ui-url",
            "cert-tab-pem",
            "cert-tab-token",
            "cert-panel-pem",
            "cert-panel-token",
            "input-cert-name",
            "input-cert-file",
            "input-cert-pem",
            "btn-add-cert",
            "input-token-name",
            "btn-gen-token",
            "token-output-wrap",
            "token-output",
            "btn-copy-token",
            "certs-count",
            "certs-list",
            "btn-quick-docker",
            "btn-quick-ghcr",
            "btn-quick-quay",
            "input-remote-name",
            "select-remote-protocol",
            "input-remote-url",
            "btn-add-remote",
            "remotes-count",
            "remotes-list",
            "meta-version",
            "meta-fingerprint",
            "meta-pools",
            "meta-networks",
            "meta-profiles",
            "meta-default-profile",
            "btn-toggle-nesting",
            "toast-container",
            "floating-tooltip",
        ];
        for (const id of ids) {
            els[id] = byId(id);
        }
    }

    function readLocalStorage(key) {
        try {
            return window.localStorage.getItem(key) || "";
        } catch (_err) {
            return "";
        }
    }

    function writeLocalStorage(key, value) {
        try {
            if (value === null || value === "") {
                window.localStorage.removeItem(key);
            } else {
                window.localStorage.setItem(key, value);
            }
        } catch (_err) {
            // Ignore storage errors (private browsing / restricted context).
        }
    }

    function showToast(message, tone) {
        const el = document.createElement("div");
        const safeTone = tone === "ok" || tone === "warn" || tone === "danger" ? tone : "info";
        el.className = `toast toast-${safeTone}`;
        el.textContent = String(message || "");
        els["toast-container"].appendChild(el);
        window.setTimeout(() => {
            el.remove();
        }, 4200);
    }

    function setErrorBanner(message) {
        if (!message) {
            els["error-banner"].hidden = true;
            els["error-banner-text"].textContent = "";
            return;
        }
        els["error-banner-text"].textContent = String(message);
        els["error-banner"].hidden = false;
    }

    async function loadPluginConfig() {
        let loaded = false;
        try {
            const resp = await fetch("plugin-config.json", { cache: "no-store" });
            if (resp.ok) {
                const data = await resp.json();
                if (data && typeof data === "object") {
                    if (typeof data.apiScript === "string" && data.apiScript.trim()) {
                        state.config.apiScript = data.apiScript.trim();
                        loaded = true;
                    }
                    if (typeof data.pythonBin === "string" && data.pythonBin.trim()) {
                        state.config.pythonBin = data.pythonBin.trim();
                    }
                }
            }
        } catch (_err) {
            // Symlink dev mode or missing plugin-config.json falls back below.
        }
        if (!loaded && typeof cockpit !== "undefined" && typeof cockpit.user === "function") {
            try {
                const user = await cockpit.user();
                if (user && typeof user.home === "string" && user.home) {
                    const userApi = `${user.home.replace(/\/+$/, "")}/.local/share/cockpit/incus-ui/incus_cockpit_api.py`;
                    await cockpit.spawn(["test", "-f", userApi], { err: "ignore" });
                    state.config.apiScript = userApi;
                }
            } catch (_err) {
                // Keep system DEFAULT_CONFIG.apiScript
            }
        }
    }

    function watchAdminPermission() {
        if (typeof cockpit === "undefined" || typeof cockpit.permission !== "function") {
            state.adminAllowed = false;
            applyAdminState();
            return;
        }
        const perm = cockpit.permission({ admin: true });
        const update = () => {
            state.adminAllowed = Boolean(perm.allowed);
            applyAdminState();
            renderSetupCard();
        };
        perm.addEventListener("changed", update);
        update();
    }

    function applyAdminState() {
        const allowed = state.adminAllowed;
        els["admin-notice"].hidden = allowed;
        const nodes = document.querySelectorAll("[data-admin-only='true']");
        for (const node of nodes) {
            node.disabled = !allowed || state.busy;
        }
        if (els["btn-disable-https"]) {
            const hasHttps = Boolean(state.status && state.status.https_address);
            els["btn-disable-https"].disabled = !allowed || state.busy || !hasHttps;
        }
    }

    function setBusy(busy) {
        state.busy = Boolean(busy);
        applyAdminState();
    }

    function spawnApi(args, stdinText) {
        return new Promise((resolve, reject) => {
            const cmd = [state.config.pythonBin, state.config.apiScript, "--cockpit"].concat(args);
            const opts = { err: "message", superuser: "try" };
            let proc;
            try {
                proc = cockpit.spawn(cmd, opts);
            } catch (err) {
                reject(err);
                return;
            }
            if (typeof stdinText === "string") {
                proc.input(stdinText, false);
            }
            const onDone = (output) => {
                let parsed;
                try {
                    parsed = JSON.parse(output || "{}");
                } catch (_err) {
                    reject(new Error(`Invalid JSON from backend: ${String(output || "").slice(0, 200)}`));
                    return;
                }
                if (parsed && parsed.ok === false) {
                    reject(new Error(parsed.error || "Backend command failed."));
                    return;
                }
                resolve(parsed);
            };
            const onFail = (err, output) => {
                if (output) {
                    try {
                        const parsed = JSON.parse(output);
                        if (parsed && parsed.error) {
                            reject(new Error(parsed.error));
                            return;
                        }
                    } catch (_e) {
                        // Fall through to generic error message.
                    }
                }
                reject(new Error((err && (err.message || String(err))) || "Failed to execute backend command."));
            };
            if (typeof proc.done === "function" && typeof proc.fail === "function") {
                proc.done(onDone).fail(onFail);
            } else {
                proc.then(onDone, onFail);
            }
        });
    }

    function getResolvedUiUrl() {
        const payload = state.status || {};
        return H.buildIncusUiUrl({
            windowHostname: window.location.hostname || "localhost",
            httpsAddress: payload.https_address || ":8443",
            customUrl: state.customUrl,
        });
    }

    function openDrawer(open) {
        const show = Boolean(open);
        els["settings-drawer"].hidden = !show;
        els["drawer-backdrop"].hidden = !show;
        els["btn-toggle-drawer"].setAttribute("aria-expanded", String(show));
    }

    function selectCertTab(tab) {
        state.certTab = tab === "token" ? "token" : "pem";
        const isPem = state.certTab === "pem";
        els["cert-tab-pem"].classList.toggle("is-active", isPem);
        els["cert-tab-pem"].setAttribute("aria-selected", String(isPem));
        els["cert-tab-token"].classList.toggle("is-active", !isPem);
        els["cert-tab-token"].setAttribute("aria-selected", String(!isPem));
        els["cert-panel-pem"].hidden = !isPem;
        els["cert-panel-token"].hidden = isPem;
    }

    function clearElement(el) {
        while (el.firstChild) {
            el.removeChild(el.firstChild);
        }
    }

    function renderCertificatesList(certs) {
        const list = Array.isArray(certs) ? certs : [];
        els["certs-count"].textContent = String(list.length);
        clearElement(els["certs-list"]);

        if (list.length === 0) {
            const empty = document.createElement("div");
            empty.className = "empty-state";
            empty.textContent = "No trusted client certificates yet.";
            els["certs-list"].appendChild(empty);
            return;
        }

        for (const cert of list) {
            const row = document.createElement("div");
            row.className = "item-row";

            const main = document.createElement("div");
            main.className = "item-main";

            const titleLine = document.createElement("div");
            titleLine.className = "item-title-line";
            const nameEl = document.createElement("span");
            nameEl.className = "item-title";
            nameEl.textContent = cert.name || "(unnamed)";
            titleLine.appendChild(nameEl);

            if (cert.type) {
                const badge = document.createElement("span");
                badge.className = "pill pill-meta";
                badge.textContent = cert.type;
                titleLine.appendChild(badge);
            }
            if (cert.restricted) {
                const rBadge = document.createElement("span");
                rBadge.className = "pill pill-warn";
                rBadge.textContent = "restricted";
                titleLine.appendChild(rBadge);
            }

            const sub = document.createElement("div");
            sub.className = "item-sub mono";
            sub.textContent = H.formatFingerprintShort(cert.fingerprint);
            if (cert.fingerprint) {
                sub.dataset.tip = `Full Certificate Fingerprint\n\n${cert.fingerprint}`;
            }

            main.appendChild(titleLine);
            main.appendChild(sub);

            const revokeBtn = document.createElement("button");
            revokeBtn.type = "button";
            revokeBtn.className = "btn btn-sm btn-danger";
            revokeBtn.textContent = "Revoke";
            revokeBtn.dataset.tip = `Revoke Trusted Certificate\n\nRemoves "${cert.name || "this client"}" from Incus's trust store so this browser or CLI can no longer authenticate without re-trusting.`;
            revokeBtn.setAttribute("data-admin-only", "true");
            revokeBtn.disabled = !state.adminAllowed || state.busy;
            revokeBtn.addEventListener("click", () => handleRemoveCert(cert));

            row.appendChild(main);
            row.appendChild(revokeBtn);
            els["certs-list"].appendChild(row);
        }
    }

    function renderRemotesList(remotes) {
        const list = Array.isArray(remotes) ? remotes : [];
        els["remotes-count"].textContent = String(list.length);
        clearElement(els["remotes-list"]);

        if (list.length === 0) {
            const empty = document.createElement("div");
            empty.className = "empty-state";
            empty.textContent = "No remotes reported.";
            els["remotes-list"].appendChild(empty);
            return;
        }

        for (const rem of list) {
            const row = document.createElement("div");
            row.className = "item-row";

            const main = document.createElement("div");
            main.className = "item-main";

            const titleLine = document.createElement("div");
            titleLine.className = "item-title-line";

            const nameEl = document.createElement("span");
            nameEl.className = "item-title mono";
            nameEl.textContent = rem.name || "-";
            titleLine.appendChild(nameEl);

            const protoBadge = document.createElement("span");
            const isOci = rem.protocol === "oci";
            protoBadge.className = isOci ? "pill pill-info" : "pill pill-meta";
            protoBadge.textContent = isOci ? "OCI" : (rem.protocol || "incus");
            titleLine.appendChild(protoBadge);

            if (rem.static) {
                const stBadge = document.createElement("span");
                stBadge.className = "pill pill-neutral";
                stBadge.textContent = "built-in";
                titleLine.appendChild(stBadge);
            }

            const sub = document.createElement("div");
            sub.className = "item-sub mono";
            sub.textContent = rem.addr || "-";

            main.appendChild(titleLine);
            main.appendChild(sub);

            row.appendChild(main);

            if (!rem.static && rem.name !== "local") {
                const rmBtn = document.createElement("button");
                rmBtn.type = "button";
                rmBtn.className = "btn btn-sm btn-danger";
                rmBtn.textContent = "Remove";
                rmBtn.dataset.tip = `Remove Image Remote\n\nRemoves "${rem.name}" (${rem.addr || ""}) from Incus's configured image registries. Existing containers and VMs are unaffected.`;
                rmBtn.setAttribute("data-admin-only", "true");
                rmBtn.disabled = !state.adminAllowed || state.busy;
                rmBtn.addEventListener("click", () => handleRemoveRemote(rem.name));
                row.appendChild(rmBtn);
            }

            els["remotes-list"].appendChild(row);
        }
    }

    function renderReadiness(payload) {
        els["meta-version"].textContent = payload.server_version || "-";
        els["meta-fingerprint"].textContent = H.formatFingerprintShort(payload.certificate_fingerprint);
        if (payload.certificate_fingerprint) {
            els["meta-fingerprint"].dataset.tip = `Incus Server Certificate Fingerprint\n\n${payload.certificate_fingerprint}`;
        } else {
            delete els["meta-fingerprint"].dataset.tip;
        }
        els["meta-pools"].textContent = (payload.storage_pools && payload.storage_pools.length > 0)
            ? payload.storage_pools.join(", ")
            : "None";
        els["meta-networks"].textContent = (payload.networks && payload.networks.length > 0)
            ? payload.networks.join(", ")
            : "None";
        els["meta-profiles"].textContent = (payload.profiles && payload.profiles.length > 0)
            ? payload.profiles.join(", ")
            : "None";

        const dp = payload.default_profile || {};
        if (!dp.exists) {
            els["meta-default-profile"].textContent = "Missing";
        } else {
            const parts = [];
            parts.push(dp.has_root_disk ? `root: ${dp.root_pool || "ok"}` : "no root disk");
            parts.push(dp.has_nic ? `nic: ${dp.network || "ok"}` : "no nic");
            els["meta-default-profile"].textContent = parts.join(" · ");
        }

        const nestingOn = Boolean(dp.nesting);
        els["btn-toggle-nesting"].textContent = nestingOn ? "Disable" : "Enable";
        els["btn-toggle-nesting"].className = nestingOn ? "btn btn-sm btn-danger" : "btn btn-sm btn-primary";
    }

    function renderSetupCard() {
        const payload = state.status;
        if (!payload) {
            els["incus-frame"].hidden = true;
            els["setup-card-wrap"].hidden = false;
            els["setup-card-extra"].hidden = true;
            clearElement(els["setup-card-actions"]);
            els["setup-card-note"].hidden = true;

            if (state.statusError && !state.statusLoading) {
                els["status-badge"].className = "pill pill-danger";
                els["status-badge-text"].textContent = "Error";
                els["setup-card-pill"].className = "pill pill-danger";
                els["setup-card-pill"].textContent = "Error";
                els["setup-card-title"].textContent = "Unable to check Incus status";
                els["setup-card-message"].textContent = state.statusError;
                const retryBtn = document.createElement("button");
                retryBtn.type = "button";
                retryBtn.className = "btn btn-primary";
                retryBtn.textContent = "Retry Status Check";
                retryBtn.addEventListener("click", () => refreshStatus(false));
                els["setup-card-actions"].appendChild(retryBtn);
            } else {
                els["setup-card-pill"].className = "pill pill-neutral";
                els["setup-card-pill"].textContent = "Loading";
                els["setup-card-title"].textContent = "Checking Incus status...";
                els["setup-card-message"].textContent = "Inspecting the local Incus daemon, Web UI assets, remotes, and certificates.";
            }
            return;
        }

        const summary = H.classifyStatus(payload);
        const showFrame = Boolean(state.customUrl) || summary.state === "ready" || summary.state === "ui_unreachable";
        const resolvedUrl = getResolvedUiUrl();
        els["btn-open-tab"].href = resolvedUrl;
        els["resolved-ui-url"].textContent = resolvedUrl;

        // If user has a custom reverse-proxy URL override, show the iframe even if local :8443 is disabled.
        if (showFrame && summary.state === "ready") {
            els["setup-card-wrap"].hidden = true;
            els["incus-frame"].hidden = false;
            if (state.loadedFrameUrl !== resolvedUrl) {
                els["incus-frame"].src = resolvedUrl;
                state.loadedFrameUrl = resolvedUrl;
            }
            return;
        }

        if (state.customUrl && summary.state !== "not_installed") {
            els["setup-card-wrap"].hidden = true;
            els["incus-frame"].hidden = false;
            if (state.loadedFrameUrl !== resolvedUrl) {
                els["incus-frame"].src = resolvedUrl;
                state.loadedFrameUrl = resolvedUrl;
            }
            return;
        }

        // Otherwise show the guided Setup Card instead of a blank iframe.
        els["incus-frame"].hidden = true;
        els["setup-card-wrap"].hidden = false;

        const toneClass = summary.tone === "ok"
            ? "pill-ok"
            : summary.tone === "danger"
                ? "pill-danger"
                : "pill-warn";
        els["setup-card-pill"].className = `pill ${toneClass}`;
        els["setup-card-pill"].textContent = summary.label;
        els["setup-card-message"].textContent = summary.message;

        const extra = els["setup-card-extra"];
        const actions = els["setup-card-actions"];
        const note = els["setup-card-note"];
        clearElement(extra);
        clearElement(actions);
        extra.hidden = true;
        note.hidden = true;

        if (summary.state === "not_installed") {
            els["setup-card-title"].textContent = "Incus is not installed";
            const pre = document.createElement("pre");
            pre.textContent = "# Debian / Ubuntu (Zabbly repository recommended)\nsudo apt update && sudo apt install -y incus incus-ui-canonical\nsudo incus admin init";
            extra.appendChild(pre);
            extra.hidden = false;
        } else if (summary.state === "daemon_stopped") {
            els["setup-card-title"].textContent = payload.permission_denied
                ? "Administrative access required"
                : "Incus daemon is not running";
            if (!payload.permission_denied) {
                const startBtn = document.createElement("button");
                startBtn.type = "button";
                startBtn.setAttribute("data-admin-only", "true");
                startBtn.className = "btn btn-primary";
                startBtn.textContent = "Start incus.service";
                startBtn.disabled = !state.adminAllowed || state.busy;
                startBtn.addEventListener("click", () => handleServiceAction("start"));
                actions.appendChild(startBtn);
            }
            note.textContent = "Enable Administrative Access in Cockpit's top bar if needed.";
            note.hidden = false;
        } else if (summary.state === "ui_missing") {
            els["setup-card-title"].textContent = "Incus Web UI assets not found";
            const pre = document.createElement("pre");
            pre.textContent = "# Install the canonical Incus Web UI package:\nsudo apt update && sudo apt install -y incus-ui-canonical\n\n# Or check custom INCUS_UI location if installed elsewhere.\nsudo systemctl restart incus.service";
            extra.appendChild(pre);
            extra.hidden = false;
        } else if (summary.state === "https_disabled") {
            els["setup-card-title"].textContent = "Enable the Incus Web UI listener";
            const enableBtn = document.createElement("button");
            enableBtn.type = "button";
            enableBtn.setAttribute("data-admin-only", "true");
            enableBtn.className = "btn btn-primary";
            enableBtn.textContent = "Enable Web UI on :8443";
            enableBtn.disabled = !state.adminAllowed || state.busy;
            enableBtn.addEventListener("click", () => handleSetHttpsAddress(":8443"));
            actions.appendChild(enableBtn);
            note.textContent = "This sets core.https_address=:8443 on the local Incus daemon.";
            note.hidden = false;
        } else if (summary.state === "ui_unreachable") {
            els["setup-card-title"].textContent = "Incus Web UI could not be probed locally";
            const tryBtn = document.createElement("button");
            tryBtn.type = "button";
            tryBtn.className = "btn btn-primary";
            tryBtn.textContent = "Load Iframe Anyway";
            tryBtn.addEventListener("click", () => {
                els["setup-card-wrap"].hidden = true;
                els["incus-frame"].hidden = false;
                els["incus-frame"].src = resolvedUrl;
                state.loadedFrameUrl = resolvedUrl;
            });
            actions.appendChild(tryBtn);

            const restartBtn = document.createElement("button");
            restartBtn.type = "button";
            restartBtn.setAttribute("data-admin-only", "true");
            restartBtn.className = "btn btn-secondary";
            restartBtn.textContent = "Restart incus.service";
            restartBtn.disabled = !state.adminAllowed || state.busy;
            restartBtn.addEventListener("click", () => handleServiceAction("restart"));
            actions.appendChild(restartBtn);
        }

        const openSettingsBtn = document.createElement("button");
        openSettingsBtn.type = "button";
        openSettingsBtn.className = "btn btn-secondary";
        openSettingsBtn.textContent = "Open Settings & Setup";
        openSettingsBtn.addEventListener("click", () => openDrawer(true));
        actions.appendChild(openSettingsBtn);

        const recheckBtn = document.createElement("button");
        recheckBtn.type = "button";
        recheckBtn.className = "btn btn-ghost";
        recheckBtn.textContent = "Re-check Status";
        recheckBtn.addEventListener("click", () => refreshStatus(false));
        actions.appendChild(recheckBtn);
    }

    function renderAll() {
        const payload = state.status;
        if (!payload) {
            renderSetupCard();
            return;
        }

        const summary = H.classifyStatus(payload);
        const toneClass = summary.tone === "ok"
            ? "pill-ok"
            : summary.tone === "danger"
                ? "pill-danger"
                : "pill-warn";
        els["status-badge"].className = `pill ${toneClass}`;
        els["status-badge-text"].textContent = summary.label;

        const inst = payload.instances || {};
        els["count-vms"].textContent = String(inst.vms || 0);
        els["count-containers"].textContent = String(inst.containers || 0);
        const ociCount = (payload.remotes || []).filter((r) => r.protocol === "oci").length;
        els["count-oci"].textContent = String(ociCount);

        els["svc-state-service"].textContent = payload.service_state || "unknown";
        els["svc-state-socket"].textContent = payload.socket_state || "unknown";

        if (document.activeElement !== els["input-https-address"]) {
            els["input-https-address"].value = payload.https_address || ":8443";
        }
        els["btn-disable-https"].disabled = !state.adminAllowed || state.busy || !payload.https_address;

        const certs = payload.certificates || [];
        const showFirstTime = Boolean(
            payload.daemon_reachable &&
            payload.https_address &&
            certs.length === 0 &&
            !state.bannerDismissed
        );
        els["first-time-banner"].hidden = !showFirstTime;

        renderCertificatesList(certs);
        renderRemotesList(payload.remotes || []);
        renderReadiness(payload);
        renderSetupCard();
    }

    async function refreshStatus(reloadIframe) {
        const seq = ++state.refreshSeq;
        state.statusLoading = true;
        if (!state.status) {
            renderSetupCard();
        }
        try {
            const data = await spawnApi(["status"]);
            if (seq !== state.refreshSeq) {
                return;
            }
            state.status = data;
            state.statusLoading = false;
            state.statusError = "";
            setErrorBanner("");
            renderAll();
            if (reloadIframe && !els["incus-frame"].hidden) {
                const url = getResolvedUiUrl();
                els["incus-frame"].src = url;
                state.loadedFrameUrl = url;
            }
        } catch (err) {
            if (seq !== state.refreshSeq) {
                return;
            }
            state.statusLoading = false;
            state.statusError = err && err.message ? err.message : String(err || "Unknown error");
            setErrorBanner(`Failed to query Incus backend: ${state.statusError}`);
            renderAll();
        }
    }

    async function runMutation(label, args, stdinText, onSuccess) {
        if (state.busy) {
            return;
        }
        if (!state.adminAllowed) {
            showToast("Enable Administrative Access in Cockpit first.", "warn");
            return;
        }
        setBusy(true);
        try {
            const result = await spawnApi(args, stdinText);
            if (typeof onSuccess === "function") {
                onSuccess(result);
            } else {
                showToast(`${label} succeeded.`, "ok");
            }
            await refreshStatus(false);
        } catch (err) {
            showToast(`${label} failed: ${err.message}`, "danger");
        } finally {
            setBusy(false);
        }
    }

    async function handleSetHttpsAddress(addr) {
        const cleaned = String(addr || "").trim();
        if (!H.validateHttpsAddress(cleaned)) {
            showToast("Invalid HTTPS address. Example: :8443 or 0.0.0.0:8443.", "warn");
            return;
        }
        await runMutation("Enable HTTPS Web UI", ["set-https-address", "--address", cleaned], undefined, () => {
            state.loadedFrameUrl = "";
            showToast(`Set core.https_address to ${cleaned}.`, "ok");
        });
    }

    async function handleDisableHttps() {
        await runMutation("Disable HTTPS Web UI", ["set-https-address", "--disable"], undefined, () => {
            state.loadedFrameUrl = "";
            showToast("Disabled core.https_address.", "ok");
        });
    }

    async function handleServiceAction(action) {
        await runMutation(
            action === "start" ? "Start incus.service" : "Restart incus.service",
            ["service-action", "--action", action],
            undefined,
            () => {
                state.loadedFrameUrl = "";
                showToast(`incus.service ${action} completed.`, "ok");
            }
        );
    }

    async function handleAddCert() {
        const name = els["input-cert-name"].value.trim();
        const pem = els["input-cert-pem"].value.trim();
        if (!H.validateClientName(name)) {
            showToast("Enter a valid client name (letters, digits, '.', '_', '-').", "warn");
            return;
        }
        if (!pem.includes("-----BEGIN CERTIFICATE-----") || !pem.includes("-----END CERTIFICATE-----")) {
            showToast("Upload or paste a valid PEM certificate.", "warn");
            return;
        }
        await runMutation("Trust certificate", ["trust-add-cert", "--name", name], pem, () => {
            els["input-cert-pem"].value = "";
            els["input-cert-file"].value = "";
            showToast(`Trusted client certificate '${name}'.`, "ok");
        });
    }

    async function handleGenerateToken() {
        const name = els["input-token-name"].value.trim();
        if (!H.validateClientName(name)) {
            showToast("Enter a valid client name (letters, digits, '.', '_', '-').", "warn");
            return;
        }
        await runMutation("Generate trust token", ["trust-add-token", "--name", name], undefined, (res) => {
            els["token-output"].value = res.token || res.raw || "";
            els["token-output-wrap"].hidden = false;
            showToast(`Generated trust token for '${name}'.`, "ok");
        });
    }

    async function handleRemoveCert(cert) {
        if (!cert || !cert.fingerprint) {
            return;
        }
        await runMutation("Revoke certificate", ["trust-remove", "--fingerprint", cert.fingerprint], undefined, () => {
            showToast(`Revoked certificate '${cert.name || H.formatFingerprintShort(cert.fingerprint)}'.`, "ok");
        });
    }

    async function handleAddRemote(name, url, protocol) {
        const cleanName = String(name || "").trim();
        const cleanUrl = String(url || "").trim();
        const cleanProto = String(protocol || "oci").trim().toLowerCase();
        if (!H.validateRemoteName(cleanName)) {
            showToast("Enter a valid remote alias (letters, digits, '_', '-').", "warn");
            return;
        }
        if (!H.validateCustomUrl(cleanUrl)) {
            showToast("Enter a valid http:// or https:// remote URL.", "warn");
            return;
        }
        await runMutation(
            `Add remote '${cleanName}'`,
            ["remote-add", "--name", cleanName, "--url", cleanUrl, "--protocol", cleanProto],
            undefined,
            () => {
                els["input-remote-name"].value = "";
                els["input-remote-url"].value = "";
                showToast(`Added ${cleanProto.toUpperCase()} remote '${cleanName}'.`, "ok");
            }
        );
    }

    async function handleRemoveRemote(name) {
        await runMutation(`Remove remote '${name}'`, ["remote-remove", "--name", name], undefined, () => {
            showToast(`Removed remote '${name}'.`, "ok");
        });
    }

    async function handleToggleNesting() {
        const current = Boolean(state.status && state.status.default_profile && state.status.default_profile.nesting);
        const next = !current;
        await runMutation(
            next ? "Enable security.nesting" : "Disable security.nesting",
            ["set-profile-nesting", "--profile", "default", "--enabled", next ? "true" : "false"],
            undefined,
            () => {
                showToast(`Container nesting ${next ? "enabled" : "disabled"} on default profile.`, "ok");
            }
        );
    }

    function handleCertFileChange(event) {
        const file = event.target.files && event.target.files[0];
        if (!file) {
            return;
        }
        if (!els["input-cert-name"].value.trim()) {
            const guessed = file.name.replace(/\.(crt|pem|cer)$/i, "").replace(/[^A-Za-z0-9._-]/g, "-");
            if (H.validateClientName(guessed)) {
                els["input-cert-name"].value = guessed;
            }
        }
        const reader = new FileReader();
        reader.onload = () => {
            els["input-cert-pem"].value = String(reader.result || "");
        };
        reader.onerror = () => {
            showToast("Failed to read certificate file.", "danger");
        };
        reader.readAsText(file);
    }

    function handleApplyCustomUrl() {
        const val = els["input-custom-url"].value.trim();
        if (val && !H.validateCustomUrl(val)) {
            showToast("Custom URL must start with http:// or https://.", "warn");
            return;
        }
        state.customUrl = val;
        state.loadedFrameUrl = "";
        writeLocalStorage(STORAGE_KEY_CUSTOM_URL, val);
        renderAll();
        showToast(val ? "Applied custom iframe URL override." : "Cleared custom iframe URL override.", "ok");
    }

    function handleFullscreen() {
        const target = els["incus-frame"];
        if (document.fullscreenElement) {
            document.exitFullscreen().catch(() => {});
        } else if (target && !target.hidden && typeof target.requestFullscreen === "function") {
            target.requestFullscreen().catch(() => {
                showToast("Fullscreen is not available in this browser context.", "warn");
            });
        } else if (els["main-stage"] && typeof els["main-stage"].requestFullscreen === "function") {
            els["main-stage"].requestFullscreen().catch(() => {});
        }
    }

    async function handleCopyToken() {
        const token = els["token-output"].value;
        if (!token) {
            return;
        }
        try {
            await navigator.clipboard.writeText(token);
            showToast("Trust token copied to clipboard.", "ok");
        } catch (_err) {
            els["token-output"].select();
            showToast("Select and copy the token manually.", "warn");
        }
    }

    function bindEvents() {
        els["btn-toggle-drawer"].addEventListener("click", () => {
            const isHidden = els["settings-drawer"].hidden;
            openDrawer(isHidden);
        });
        els["btn-close-drawer"].addEventListener("click", () => openDrawer(false));
        els["drawer-backdrop"].addEventListener("click", () => openDrawer(false));

        els["btn-reload"].addEventListener("click", () => refreshStatus(true));
        els["btn-fullscreen"].addEventListener("click", handleFullscreen);

        els["btn-banner-setup"].addEventListener("click", () => openDrawer(true));
        els["btn-banner-dismiss"].addEventListener("click", () => {
            state.bannerDismissed = true;
            writeLocalStorage(STORAGE_KEY_BANNER_DISMISSED, "1");
            els["first-time-banner"].hidden = true;
        });
        els["btn-error-dismiss"].addEventListener("click", () => setErrorBanner(""));

        els["btn-save-https"].addEventListener("click", () => handleSetHttpsAddress(els["input-https-address"].value));
        els["btn-disable-https"].addEventListener("click", handleDisableHttps);
        els["btn-svc-start"].addEventListener("click", () => handleServiceAction("start"));
        els["btn-svc-restart"].addEventListener("click", () => handleServiceAction("restart"));

        els["btn-save-custom-url"].addEventListener("click", handleApplyCustomUrl);
        els["btn-reset-custom-url"].addEventListener("click", () => {
            els["input-custom-url"].value = "";
            handleApplyCustomUrl();
        });

        els["cert-tab-pem"].addEventListener("click", () => selectCertTab("pem"));
        els["cert-tab-token"].addEventListener("click", () => selectCertTab("token"));
        els["input-cert-file"].addEventListener("change", handleCertFileChange);
        els["btn-add-cert"].addEventListener("click", handleAddCert);
        els["btn-gen-token"].addEventListener("click", handleGenerateToken);
        els["btn-copy-token"].addEventListener("click", handleCopyToken);

        for (const [key, preset] of Object.entries(QUICK_REMOTES)) {
            const btnId = `btn-quick-${key}`;
            els[btnId].addEventListener("click", () => handleAddRemote(preset.name, preset.url, preset.protocol));
        }
        els["btn-add-remote"].addEventListener("click", () => {
            handleAddRemote(
                els["input-remote-name"].value,
                els["input-remote-url"].value,
                els["select-remote-protocol"].value
            );
        });

        els["btn-toggle-nesting"].addEventListener("click", handleToggleNesting);

        document.addEventListener("keydown", (event) => {
            if (event.key === "Escape" && !els["settings-drawer"].hidden) {
                openDrawer(false);
            }
        });
    }

    function setupFloatingTooltips() {
        const tipEl = els["floating-tooltip"];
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
                const titleDiv = document.createElement("div");
                titleDiv.className = "tip-title";
                titleDiv.textContent = raw.slice(0, splitIdx).trim();
                const bodyDiv = document.createElement("div");
                bodyDiv.className = "tip-body";
                bodyDiv.textContent = raw.slice(splitIdx + 2).trim();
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
            let top = rect.top - tipRect.height - margin;
            if (top < margin) {
                top = rect.bottom + margin;
            }
            const maxTop = window.innerHeight - tipRect.height - margin;
            if (top > maxTop) {
                top = Math.max(margin, maxTop);
            }
            let left = rect.left + (rect.width - tipRect.width) / 2;
            const maxLeft = window.innerWidth - tipRect.width - margin;
            if (left > maxLeft) {
                left = maxLeft;
            }
            if (left < margin) {
                left = margin;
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

    async function init() {
        bindElements();
        setupFloatingTooltips();
        const storedCustomUrl = readLocalStorage(STORAGE_KEY_CUSTOM_URL);
        if (storedCustomUrl) {
            if (H.validateCustomUrl(storedCustomUrl)) {
                state.customUrl = storedCustomUrl.trim();
            } else {
                state.customUrl = "";
                writeLocalStorage(STORAGE_KEY_CUSTOM_URL, "");
            }
        } else {
            state.customUrl = "";
        }
        state.bannerDismissed = readLocalStorage(STORAGE_KEY_BANNER_DISMISSED) === "1";
        els["input-custom-url"].value = state.customUrl;

        bindEvents();
        selectCertTab("pem");
        await loadPluginConfig();
        watchAdminPermission();
        state.statusLoading = true;
        state.statusError = "";
        renderSetupCard();
        await refreshStatus(false);
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }
}());
