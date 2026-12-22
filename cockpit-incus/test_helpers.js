"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");

const H = require("./helpers.js");

test("parseHttpsAddress parses valid addresses and rejects invalid ones", () => {
    assert.deepEqual(H.parseHttpsAddress(":8443"), { valid: true, host: "", port: 8443 });
    assert.deepEqual(H.parseHttpsAddress("0.0.0.0:8443"), { valid: true, host: "0.0.0.0", port: 8443 });
    assert.deepEqual(H.parseHttpsAddress("192.168.1.200:9443"), { valid: true, host: "192.168.1.200", port: 9443 });
    assert.deepEqual(H.parseHttpsAddress("[::]:8443"), { valid: true, host: "::", port: 8443 });
    assert.deepEqual(H.parseHttpsAddress("[::1]:8443"), { valid: true, host: "::1", port: 8443 });
    assert.deepEqual(H.parseHttpsAddress("nas.local:8443"), { valid: true, host: "nas.local", port: 8443 });

    for (const bad of ["", "8443", ":0", ":65536", "bad host:8443", "999.1.1.1:8443", "::1:8443", "[::1]8443", "host:abc"]) {
        assert.equal(H.validateHttpsAddress(bad), false, `expected invalid: ${bad}`);
    }
});

test("validateCustomUrl allows http/https URLs only", () => {
    assert.equal(H.validateCustomUrl("https://incus.nas.local"), true);
    assert.equal(H.validateCustomUrl("http://192.168.1.200:8443/ui/"), true);
    assert.equal(H.validateCustomUrl("javascript:alert(1)"), false);
    assert.equal(H.validateCustomUrl("ftp://nas.local/ui"), false);
    assert.equal(H.validateCustomUrl("not-a-url"), false);
    assert.equal(H.validateCustomUrl(""), false);
});

test("buildIncusUiUrl handles wildcard hosts, IPv6, explicit hosts, and custom overrides", () => {
    assert.equal(
        H.buildIncusUiUrl({ windowHostname: "nas-host", httpsAddress: ":8443" }),
        "https://nas-host:8443/ui/"
    );
    assert.equal(
        H.buildIncusUiUrl({ windowHostname: "nas-host", httpsAddress: "0.0.0.0:9443" }),
        "https://nas-host:9443/ui/"
    );
    assert.equal(
        H.buildIncusUiUrl({ windowHostname: "nas-host", httpsAddress: "[::]:8443" }),
        "https://nas-host:8443/ui/"
    );
    assert.equal(
        H.buildIncusUiUrl({ windowHostname: "nas-host", httpsAddress: "192.168.1.200:8443" }),
        "https://192.168.1.200:8443/ui/"
    );
    assert.equal(
        H.buildIncusUiUrl({ windowHostname: "nas-host", httpsAddress: "[2001:db8::1]:8443" }),
        "https://[2001:db8::1]:8443/ui/"
    );
    assert.equal(
        H.buildIncusUiUrl({ windowHostname: "fd00::10", httpsAddress: ":8443" }),
        "https://[fd00::10]:8443/ui/"
    );
    assert.equal(
        H.buildIncusUiUrl({ windowHostname: "nas-host", httpsAddress: ":8443", customUrl: "https://incus.example.com" }),
        "https://incus.example.com/ui/"
    );
    assert.equal(
        H.buildIncusUiUrl({ windowHostname: "nas-host", httpsAddress: ":8443", customUrl: "https://incus.example.com/ui" }),
        "https://incus.example.com/ui/"
    );
    assert.equal(
        H.buildIncusUiUrl({ windowHostname: "nas-host", httpsAddress: ":8443", customUrl: "https://incus.example.com/custom/" }),
        "https://incus.example.com/custom/"
    );
});

test("validateClientName and validateRemoteName enforce safe identifiers", () => {
    assert.equal(H.validateClientName("laptop-chrome"), true);
    assert.equal(H.validateClientName("my.browser_1"), true);
    assert.equal(H.validateClientName("-bad"), false);
    assert.equal(H.validateClientName("bad name"), false);
    assert.equal(H.validateClientName("bad;rm"), false);

    assert.equal(H.validateRemoteName("docker"), true);
    assert.equal(H.validateRemoteName("my_reg-2"), true);
    assert.equal(H.validateRemoteName("bad.name"), false);
    assert.equal(H.validateRemoteName(""), false);
});

test("extractTrustToken finds standalone token line", () => {
    const sample = [
        "Client my-browser trust token:",
        "eyJjbGllbnRfbmFtZSI6Im15LWJyb3dzZXIiLCJmaW5nZXJwcmludCI6ImFiY2RlZjAxMjM0NTY3ODkwIn0=",
    ].join("\n");
    assert.equal(
        H.extractTrustToken(sample),
        "eyJjbGllbnRfbmFtZSI6Im15LWJyb3dzZXIiLCJmaW5nZXJwcmludCI6ImFiY2RlZjAxMjM0NTY3ODkwIn0="
    );
    assert.equal(H.extractTrustToken(""), "");
});

test("formatFingerprintShort truncates long fingerprints", () => {
    assert.equal(H.formatFingerprintShort(""), "-");
    assert.equal(H.formatFingerprintShort("abcdef123456"), "abcdef123456");
    assert.equal(
        H.formatFingerprintShort("0123456789abcdef0123456789abcdef9999"),
        "0123456789ab…9999"
    );
});

test("classifyStatus maps payloads to expected states", () => {
    assert.equal(H.classifyStatus({ installed: false }).state, "not_installed");
    assert.equal(H.classifyStatus({ installed: true, daemon_reachable: false }).state, "daemon_stopped");
    assert.equal(
        H.classifyStatus({ installed: true, daemon_reachable: false, permission_denied: true }).label,
        "Access Denied"
    );
    assert.equal(
        H.classifyStatus({ installed: true, daemon_reachable: true, ui_assets_present: false }).state,
        "ui_missing"
    );
    assert.equal(
        H.classifyStatus({
            installed: true,
            daemon_reachable: true,
            ui_assets_present: true,
            https_address: "",
        }).state,
        "https_disabled"
    );
    assert.equal(
        H.classifyStatus({
            installed: true,
            daemon_reachable: true,
            ui_assets_present: true,
            https_address: ":8443",
            https_port: 8443,
            ui_reachable: false,
            ui_error: "Connection refused",
        }).state,
        "ui_unreachable"
    );
    assert.equal(
        H.classifyStatus({
            installed: true,
            daemon_reachable: true,
            ui_assets_present: true,
            https_address: ":8443",
            https_port: 8443,
            ui_reachable: true,
        }).state,
        "ready"
    );
});
