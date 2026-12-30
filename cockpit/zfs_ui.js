/* global NasUpdaterHelpers */
(function () {
    "use strict";

    const H = window.NasUpdaterHelpers;
    let ctx = null;

    const zState = {
        tuningPopulatedStamp: "",
        poolManageTarget: null,
        propsTarget: null,
        cloneCustomIqn: false,
        cloneCustomBs: false,
        destroyTarget: null, // { kind: "pool" | "dataset", name: string, isZvol: boolean }
        customVdevBuilders: {
            pool: { enabled: false, items: [], groups: [] },
            wiz: { enabled: false, items: [], groups: [] },
        },
    };

    function el(id) {
        return document.getElementById(id);
    }

    function getInv() {
        return (ctx && ctx.state && ctx.state.storageData) || null;
    }

    function getZfs() {
        const inv = getInv();
        return (inv && inv.zfs) || null;
    }

    function clearZfsBusy() {
        if (!ctx || !ctx.state) {
            return;
        }
        ctx.state.busyAction = false;
        if (
            ctx.state.activeTab === "storage" &&
            ctx.state.status &&
            typeof ctx.renderTabStorage === "function"
        ) {
            ctx.renderTabStorage(ctx.state.status);
        }
    }

    function collectEligibleZfsDevices(inv) {
        const items = [];
        const mds = Array.isArray(inv && inv.md_arrays) ? inv.md_arrays : [];
        for (const md of mds) {
            if (!md.protected && !md.in_use && !md.zfs_pool && !md.is_pv) {
                items.push({
                    value: md.name,
                    sizeBytes: Number(md.size_bytes) || 0,
                    media: md.media || "md",
                    fast: md.media === "nvme" || md.media === "ssd",
                    label: `${md.name} — MD ${String(md.raid_level || "").toUpperCase()} ${H.formatStorageSize(md.size_bytes)}`,
                });
            }
        }
        const lvs = Array.isArray(inv && inv.lvs) ? inv.lvs : [];
        for (const lv of lvs) {
            const mounted = Array.isArray(lv.mountpoints) && lv.mountpoints.length > 0;
            if (
                lv.protected ||
                lv.in_use ||
                lv.zfs_pool ||
                mounted ||
                lv.role === "thin-pool" ||
                lv.is_open ||
                lv.is_active === false
            ) {
                continue;
            }
            const devPath = lv.dev_path || `/dev/${lv.vg_name}/${lv.lv_name}`;
            const sizeBytes = Number(lv.lv_size_bytes) || 0;
            const lvMedia = lv.media || "lv";
            const extras = [];
            if (lv.raid_type) extras.push(String(lv.raid_type).toUpperCase());
            if (lv.role === "thin") extras.push("thin");
            items.push({
                value: devPath,
                sizeBytes,
                media: lvMedia,
                fast: lvMedia === "nvme" || lvMedia === "ssd",
                label:
                    `${devPath} — LVM LV ${H.formatStorageSize(sizeBytes)}` +
                    ` (${lv.vg_name}/${lv.lv_name}${extras.length ? `, ${extras.join(", ")}` : ""})`,
            });
        }
        const disks = Array.isArray(inv && inv.disks) ? inv.disks : [];
        for (const d of disks) {
            const isFast = d.media === "nvme" || d.media === "ssd";
            if (!d.protected && !d.in_use && !d.zfs_pool && d.can_partition) {
                items.push({
                    value: d.name,
                    sizeBytes: Number(d.size_bytes) || 0,
                    media: d.media || "hdd",
                    fast: isFast,
                    label: `${d.name} — ${String(d.media || "disk").toUpperCase()} ${H.formatStorageSize(d.size_bytes)}${d.model ? ` (${d.model})` : ""}`,
                });
            }
            for (const p of d.partitions || []) {
                if (!p.protected && !p.in_use && !p.zfs_pool && !p.is_pv && p.can_format) {
                    items.push({
                        value: p.name,
                        sizeBytes: Number(p.size_bytes) || 0,
                        media: d.media || "hdd",
                        fast: isFast,
                        label: `${p.name} — Partition ${String(d.media || "").toUpperCase()} ${H.formatStorageSize(p.size_bytes)}${p.on_os_disk ? " (OS disk)" : ""}`,
                    });
                }
            }
        }
        return items;
    }

    function renderDeviceCheckboxes(container, items, onChange) {
        if (!container) {
            return;
        }
        if (!items.length) {
            const span = document.createElement("span");
            span.className = "helper-text";
            span.textContent = "No unused disks, partitions, LVM logical volumes, or MD arrays detected.";
            container.replaceChildren(span);
            return;
        }
        container.replaceChildren(
            ...items.map((item) => {
                const lbl = document.createElement("label");
                lbl.className = "check-label";
                const cb = document.createElement("input");
                cb.type = "checkbox";
                cb.value = item.value;
                cb.dataset.sizeBytes = String(item.sizeBytes || 0);
                if (typeof onChange === "function") {
                    cb.addEventListener("change", onChange);
                }
                const txt = document.createElement("span");
                txt.textContent = item.label;
                lbl.append(cb, txt);
                return lbl;
            })
        );
    }

    function populateOptionalDeviceSelect(selectEl, items, preferFast) {
        if (!selectEl) {
            return;
        }
        const sorted = items.slice().sort((a, b) => (preferFast ? Number(b.fast) - Number(a.fast) : 0));
        const opts = [{ value: "", label: "(none)" }, ...sorted];
        selectEl.replaceChildren(
            ...opts.map((o) => {
                const opt = document.createElement("option");
                opt.value = o.value;
                opt.textContent = o.label;
                return opt;
            })
        );
    }

    function updateCapacityEstimate(containerEl, raidSelectEl, outEl) {
        if (!containerEl || !raidSelectEl || !outEl) {
            return;
        }
        const checked = Array.from(containerEl.querySelectorAll("input[type='checkbox']:checked"));
        const sizes = checked.map((c) => Number(c.dataset.sizeBytes) || 0);
        const est = H.estimateZfsUsableBytes(raidSelectEl.value, sizes);
        if (!checked.length) {
            outEl.textContent = "Select devices to estimate usable capacity.";
            return;
        }
        const parts = [
            `${checked.length} selected`,
            `Raw: ${H.formatStorageSize(est.rawBytes)}`,
            `Usable: ~${H.formatStorageSize(est.usableBytes)}`,
            `80% ZFS comfortable target: ~${H.formatStorageSize(est.comfortableBytes)}`,
        ];
        if (est.warning) {
            parts.push(`⚠ ${est.warning}`);
        }
        outEl.textContent = parts.join(" · ");
    }

    // -----------------------------------------------------------------------
    // Custom Mixed Vdev Builder (pool create + setup wizard)
    // -----------------------------------------------------------------------

    const ZFS_CUSTOM_VDEV_TYPES = [
        { value: "stripe", label: "Stripe (1+ devices, no redundancy)" },
        { value: "mirror", label: "Mirror (2+ devices)" },
        { value: "raidz1", label: "RAIDZ1 (3+ devices, 1-disk tolerance)" },
        { value: "raidz2", label: "RAIDZ2 (4+ devices, 2-disk tolerance)" },
        { value: "raidz3", label: "RAIDZ3 (5+ devices, 3-disk tolerance)" },
    ];

    function customBuilderIds(prefix) {
        if (prefix === "wiz") {
            return {
                toggle: "zfs-wiz-custom-toggle",
                builder: "zfs-wiz-custom-builder",
                groups: "zfs-wiz-custom-groups",
                addBtn: "btn-zfs-wiz-custom-add",
                autoBtn: "btn-zfs-wiz-custom-autogroup",
                devicesList: "zfs-wiz-devices-list",
                raidSelect: "zfs-wiz-raid",
                capacity: "zfs-wiz-capacity",
            };
        }
        return {
            toggle: "zfs-pool-custom-toggle",
            builder: "zfs-pool-custom-builder",
            groups: "zfs-pool-custom-groups",
            addBtn: "btn-zfs-pool-custom-add",
            autoBtn: "btn-zfs-pool-custom-autogroup",
            devicesList: "zfs-pool-devices-list",
            raidSelect: "zfs-pool-raid",
            capacity: "zfs-pool-capacity",
        };
    }

    function getCustomBuilder(prefix) {
        return zState.customVdevBuilders[prefix === "wiz" ? "wiz" : "pool"];
    }

    function resetCustomBuilder(prefix, items) {
        const b = getCustomBuilder(prefix);
        b.enabled = false;
        b.items = Array.isArray(items) ? items.slice() : [];
        b.groups = [];
        const ids = customBuilderIds(prefix);
        const toggle = el(ids.toggle);
        if (toggle) toggle.checked = false;
        const builder = el(ids.builder);
        if (builder) builder.hidden = true;
        const devicesList = el(ids.devicesList);
        if (devicesList) devicesList.hidden = false;
        renderCustomBuilder(prefix);
    }

    function autoGroupDevicesBySize(selectedValues, items) {
        const selectedSet = new Set(selectedValues || []);
        const chosen = (items || [])
            .filter((it) => selectedSet.has(it.value))
            .slice()
            .sort((a, b) => (Number(b.sizeBytes) || 0) - (Number(a.sizeBytes) || 0) || String(a.value).localeCompare(String(b.value)));
        if (!chosen.length) {
            return [];
        }
        const buckets = [];
        for (const it of chosen) {
            const size = Number(it.sizeBytes) || 0;
            let bucket = buckets.find((b) => {
                const ref = b.avgSize || Number(b.items[0].sizeBytes) || 0;
                if (!ref || !size) return false;
                return Math.abs(size - ref) <= Math.max(size, ref) * 0.05;
            });
            if (!bucket) {
                bucket = { avgSize: size, items: [] };
                buckets.push(bucket);
            }
            bucket.items.push(it);
        }
        return buckets.map((b) => {
            const n = b.items.length;
            const type = n >= 3 ? "raidz1" : n === 2 ? "mirror" : "stripe";
            return { type, devices: b.items.map((it) => it.value) };
        });
    }

    function readCustomVdevsFromBuilder(prefix) {
        const b = getCustomBuilder(prefix);
        const groups = b.groups
            .map((g) => ({ type: g.type, devices: (g.devices || []).slice() }))
            .filter((g) => g.devices.length > 0);
        return H.validateZfsCustomVdevs(groups);
    }

    function builderSizeMap(prefix) {
        const b = getCustomBuilder(prefix);
        const sizes = {};
        for (const it of b.items || []) {
            sizes[it.value] = Number(it.sizeBytes) || 0;
        }
        return sizes;
    }

    function updateCustomBuilderGroupEstimate(prefix, group, outEl) {
        const b = getCustomBuilder(prefix);
        const sizes = (group.devices || []).map((dev) => Number(builderSizeMap(prefix)[dev]) || 0);
        if (!sizes.length) {
            outEl.textContent = "No devices checked in this vdev group.";
            return;
        }
        const est = H.estimateZfsUsableBytes(group.type, sizes);
        const parts = [
            `${sizes.length} device${sizes.length === 1 ? "" : "s"}`,
            `Raw: ${H.formatStorageSize(est.rawBytes)}`,
            `Usable: ~${H.formatStorageSize(est.usableBytes)}`,
        ];
        if (est.warning) parts.push(`⚠ ${est.warning}`);
        outEl.textContent = parts.join(" · ");
    }

    function renderCustomBuilder(prefix) {
        const ids = customBuilderIds(prefix);
        const b = getCustomBuilder(prefix);
        const container = el(ids.groups);
        if (!container) {
            return;
        }
        if (!b.groups.length) {
            const note = document.createElement("div");
            note.className = "helper-text";
            note.textContent = "No vdev groups yet. Click 'Add Vdev Group' to define a custom mixed topology.";
            container.replaceChildren(note);
            return;
        }
        container.replaceChildren(
            ...b.groups.map((group, idx) => {
                const wrap = document.createElement("div");
                wrap.className = "zfs-custom-vdev-group";

                const head = document.createElement("div");
                head.className = "zfs-custom-vdev-head";
                const title = document.createElement("span");
                title.className = "form-label";
                title.textContent = `Vdev Group ${idx + 1}`;
                head.appendChild(title);

                const controls = document.createElement("div");
                controls.className = "btn-row";
                const typeSelect = document.createElement("select");
                typeSelect.className = "form-control";
                typeSelect.setAttribute("aria-label", `Vdev group ${idx + 1} type`);
                for (const t of ZFS_CUSTOM_VDEV_TYPES) {
                    const opt = document.createElement("option");
                    opt.value = t.value;
                    opt.textContent = t.label;
                    typeSelect.appendChild(opt);
                }
                typeSelect.value = group.type || "stripe";
                typeSelect.addEventListener("change", () => {
                    group.type = typeSelect.value;
                    renderCustomBuilder(prefix);
                    updateModalCapacity(prefix);
                });
                controls.appendChild(typeSelect);

                const removeBtn = document.createElement("button");
                removeBtn.type = "button";
                removeBtn.className = "btn btn-sm btn-ghost";
                removeBtn.textContent = "Remove";
                removeBtn.disabled = b.groups.length <= 1;
                removeBtn.addEventListener("click", () => {
                    if (b.groups.length <= 1) return;
                    b.groups.splice(idx, 1);
                    renderCustomBuilder(prefix);
                    updateModalCapacity(prefix);
                });
                controls.appendChild(removeBtn);
                head.appendChild(controls);
                wrap.appendChild(head);

                const checklist = document.createElement("div");
                checklist.className = "pv-checklist";
                for (const item of b.items || []) {
                    const ownerIdx = b.groups.findIndex((g) => (g.devices || []).includes(item.value));
                    const checked = ownerIdx === idx;
                    const lbl = document.createElement("label");
                    lbl.className = "check-label";
                    const cb = document.createElement("input");
                    cb.type = "checkbox";
                    cb.value = item.value;
                    cb.checked = checked;
                    cb.disabled = ownerIdx !== -1 && ownerIdx !== idx;
                    cb.addEventListener("change", () => {
                        if (cb.checked) {
                            if (!group.devices.includes(item.value)) group.devices.push(item.value);
                        } else {
                            group.devices = group.devices.filter((v) => v !== item.value);
                        }
                        renderCustomBuilder(prefix);
                        updateModalCapacity(prefix);
                    });
                    const txt = document.createElement("span");
                    txt.textContent =
                        item.label +
                        (cb.disabled ? ` (assigned to group ${ownerIdx + 1})` : "");
                    lbl.append(cb, txt);
                    checklist.appendChild(lbl);
                }
                if (!(b.items || []).length) {
                    const empty = document.createElement("span");
                    empty.className = "helper-text";
                    empty.textContent = "No eligible devices detected.";
                    checklist.appendChild(empty);
                }
                wrap.appendChild(checklist);

                const estEl = document.createElement("div");
                estEl.className = "helper-text";
                updateCustomBuilderGroupEstimate(prefix, group, estEl);
                wrap.appendChild(estEl);
                return wrap;
            })
        );
    }

    function updateModalCapacity(prefix) {
        const ids = customBuilderIds(prefix);
        const b = getCustomBuilder(prefix);
        const outEl = el(ids.capacity);
        if (!outEl) {
            return;
        }
        if (!b.enabled) {
            updateCapacityEstimate(el(ids.devicesList), el(ids.raidSelect), outEl);
            return;
        }
        if (b.groups.every((g) => !(g.devices || []).length)) {
            outEl.textContent = "Select devices in the custom vdev groups to estimate usable capacity.";
            return;
        }
        let groups;
        try {
            groups = readCustomVdevsFromBuilder(prefix);
        } catch (err) {
            outEl.textContent = `⚠ ${err && err.message ? err.message : String(err)}`;
            return;
        }
        if (!groups.length) {
            outEl.textContent = "Select devices in custom vdev groups to estimate usable capacity.";
            return;
        }
        const est = H.estimateZfsCustomVdevs(groups, builderSizeMap(prefix));
        const devCount = groups.reduce((sum, g) => sum + g.devices.length, 0);
        const parts = [
            `${groups.length} custom vdev group${groups.length === 1 ? "" : "s"} · ${devCount} selected`,
            `Raw: ${H.formatStorageSize(est.rawBytes)}`,
            `Usable: ~${H.formatStorageSize(est.usableBytes)}`,
            `80% ZFS comfortable target: ~${H.formatStorageSize(est.comfortableBytes)}`,
        ];
        if (est.warning) parts.push(`⚠ ${est.warning}`);
        outEl.textContent = parts.join(" · ");
    }

    function setCustomMode(prefix, enabled) {
        const b = getCustomBuilder(prefix);
        const ids = customBuilderIds(prefix);
        b.enabled = Boolean(enabled);
        const toggle = el(ids.toggle);
        if (toggle) toggle.checked = b.enabled;
        const builder = el(ids.builder);
        if (builder) builder.hidden = !b.enabled;
        const devicesList = el(ids.devicesList);
        if (devicesList) devicesList.hidden = b.enabled;
        if (b.enabled) {
            if (!b.groups.length) {
                const checked = devicesList
                    ? Array.from(devicesList.querySelectorAll("input[type='checkbox']:checked")).map((c) => c.value)
                    : [];
                b.groups = autoGroupDevicesBySize(checked, b.items);
                if (!b.groups.length) {
                    b.groups = [{ type: "stripe", devices: [] }];
                }
            }
            renderCustomBuilder(prefix);
        }
        updateModalCapacity(prefix);
    }

    function autoGroupCustomBuilder(prefix) {
        const b = getCustomBuilder(prefix);
        const ids = customBuilderIds(prefix);
        const devicesList = el(ids.devicesList);
        const groupsEl = el(ids.groups);
        const checked = new Set();
        const groupBoxes = groupsEl
            ? Array.from(groupsEl.querySelectorAll("input[type='checkbox']"))
            : [];
        if (groupBoxes.length) {
            // In custom mode every eligible device is rendered in each group's
            // checklist, so use those selections instead of the hidden standard list.
            for (const c of groupBoxes) {
                if (c.checked) checked.add(c.value);
            }
        } else if (devicesList) {
            for (const c of devicesList.querySelectorAll("input[type='checkbox']:checked")) {
                checked.add(c.value);
            }
        }
        if (!checked.size) {
            const outEl = el(ids.capacity);
            if (outEl) outEl.textContent = "⚠ Select at least one device before auto-grouping.";
            return;
        }
        b.groups = autoGroupDevicesBySize(Array.from(checked), b.items);
        renderCustomBuilder(prefix);
        updateModalCapacity(prefix);
    }

    function addCustomBuilderGroup(prefix) {
        const b = getCustomBuilder(prefix);
        b.groups.push({ type: "stripe", devices: [] });
        renderCustomBuilder(prefix);
        updateModalCapacity(prefix);
    }

    // -----------------------------------------------------------------------
    // Render OpenZFS Storage Card & ARC/L2ARC Cache Tuning Card
    // -----------------------------------------------------------------------

    function renderZfsStorage(st, inv, canEdit, actionBusy, gameJobBusy) {
        const zfs = (inv && inv.zfs) || null;
        const tools = (inv && inv.tools) || {};
        const available = Boolean(zfs && zfs.available) || Boolean(tools.zpool && tools.zfs);
        const isActiveBackend = ((inv && inv.paths && inv.paths.storage_backend) || (st && st.storage_backend)) === "zfs";

        const badge = el("storage-zfs-backend-badge");
        if (badge) {
            ctx.setPill(
                badge,
                isActiveBackend ? "Active Backend" : available ? "Available" : "Not Installed",
                isActiveBackend ? "ok" : available ? "info" : "neutral"
            );
        }

        const missingNotice = el("storage-zfs-missing-notice");
        if (missingNotice) {
            missingNotice.hidden = available;
        }

        const pools = Array.isArray(zfs && zfs.pools) ? zfs.pools : [];
        const zvols = Array.isArray(zfs && zfs.zvols) ? zfs.zvols : [];
        const datasets = Array.isArray(zfs && zfs.datasets) ? zfs.datasets : [];
        const snapshots = Array.isArray(zfs && zfs.snapshots) ? zfs.snapshots : [];

        // Populate pool datalist in Paths (.env)
        const poolDl = el("storage-zpools-datalist");
        if (poolDl) {
            poolDl.replaceChildren(
                ...pools.map((p) => {
                    const o = document.createElement("option");
                    o.value = p.name;
                    return o;
                })
            );
        }

        const wizBtn = el("btn-zfs-open-wizard");
        const poolBtn = el("btn-zfs-open-pool");
        const volBtn = el("btn-zfs-open-vol");
        const snapBtn = el("btn-zfs-open-snaps");
        if (wizBtn) wizBtn.disabled = !canEdit || actionBusy || !available;
        if (poolBtn) poolBtn.disabled = !canEdit || actionBusy || !available;
        if (volBtn) volBtn.disabled = !canEdit || actionBusy || !available || !pools.length;
        if (snapBtn) snapBtn.disabled = !available || (!zvols.length && !datasets.length);

        renderZfsPoolsTable(pools, canEdit, actionBusy, gameJobBusy);
        renderZfsVolsTable(zvols, datasets, canEdit, actionBusy, gameJobBusy);
        renderZfsCacheCard(zfs, canEdit, actionBusy);
    }

    function renderZfsPoolsTable(pools, canEdit, actionBusy, gameJobBusy) {
        const tbody = el("storage-zfs-pools-tbody");
        if (!tbody) {
            return;
        }
        if (!pools.length) {
            const tr = document.createElement("tr");
            const td = document.createElement("td");
            td.colSpan = 5;
            td.className = "empty-cell";
            td.textContent = "No imported OpenZFS pools found. Click '+ ZFS Pool...' or 'Quick ZFS Setup...' to create one.";
            tr.replaceChildren(td);
            tbody.replaceChildren(tr);
            return;
        }

        const rows = pools.map((p) => {
            const tr = document.createElement("tr");

            const tdName = document.createElement("td");
            const code = document.createElement("code");
            code.textContent = p.name;
            tdName.appendChild(code);
            if (p.uses_md_member) {
                const mdPill = ctx.createPill("mdadm leg", "info", "pill-ml");
                mdPill.dataset.tip = "This ZFS pool uses an mdadm RAID member device (e.g. 2x500GB RAID0 + 3x1TB).";
                tdName.appendChild(mdPill);
            }
            tr.appendChild(tdName);

            const tdTopo = document.createElement("td");
            const topoMain = document.createElement("div");
            topoMain.textContent = p.topology || "zfs";
            tdTopo.appendChild(topoMain);
            const pills = document.createElement("div");
            pills.className = "zfs-vdev-pills";
            if ((p.data_devices || []).length) {
                pills.appendChild(ctx.createPill(`${p.data_devices.length} data`, "neutral"));
            }
            if ((p.cache_devices || []).length) {
                pills.appendChild(ctx.createPill(`${p.cache_devices.length} L2ARC`, "ok"));
            }
            if ((p.log_devices || []).length) {
                pills.appendChild(ctx.createPill(`${p.log_devices.length} SLOG`, "info"));
            }
            if ((p.special_devices || []).length) {
                pills.appendChild(ctx.createPill(`${p.special_devices.length} special`, "info"));
            }
            if ((p.spare_devices || []).length) {
                pills.appendChild(ctx.createPill(`${p.spare_devices.length} spare`, "neutral"));
            }
            tdTopo.appendChild(pills);
            tr.appendChild(tdTopo);

            const tdCap = document.createElement("td");
            const capPct = typeof p.cap_percent === "number" ? `${p.cap_percent.toFixed(1)}%` : "-";
            const capMain = document.createElement("div");
            capMain.textContent = `${H.formatStorageSize(p.alloc_bytes)} / ${H.formatStorageSize(p.size_bytes)} (${capPct})`;
            tdCap.appendChild(capMain);
            const capSub = document.createElement("div");
            capSub.className = "game-cell-sub";
            const fragStr = typeof p.frag_percent === "number" ? ` · Frag ${p.frag_percent.toFixed(0)}%` : "";
            capSub.textContent = `Free ${H.formatStorageSize(p.free_bytes)}${fragStr}`;
            tdCap.appendChild(capSub);
            tr.appendChild(tdCap);

            const tdHealth = document.createElement("td");
            const hVar = H.classifyZfsPoolHealthVariant(p.health_status, p.health);
            tdHealth.appendChild(ctx.createPill(p.health_label || p.health || "UNKNOWN", hVar));
            const hSub = document.createElement("div");
            hSub.className = "game-cell-sub";
            const ashiftStr = p.ashift ? `ashift=${p.ashift}` : "";
            const trimStr = p.autotrim ? `autotrim=${p.autotrim}` : "";
            const errCount = (p.total_read_errors || 0) + (p.total_write_errors || 0) + (p.total_cksum_errors || 0);
            hSub.textContent = [ashiftStr, trimStr, errCount ? `errors=${errCount}` : ""].filter(Boolean).join(" · ");
            tdHealth.appendChild(hSub);
            tr.appendChild(tdHealth);

            const tdAct = document.createElement("td");
            tdAct.className = "col-actions";
            tdAct.appendChild(
                ctx.createRowActions(
                    [
                        {
                            label: "Manage...",
                            variant: "secondary",
                            disabled: !canEdit || actionBusy,
                            onClick: () => openPoolManageModal(p),
                        },
                    ],
                    [
                        {
                            label: "+ Create ZVOL / Dataset...",
                            disabled: !canEdit || actionBusy,
                            onClick: () => openVolModal(p.name),
                        },
                        {
                            label: "Start Scrub",
                            disabled: !canEdit || actionBusy,
                            onClick: () => runQuickPoolAction(p.name, "scrub"),
                        },
                        {
                            label: "Run TRIM",
                            disabled: !canEdit || actionBusy,
                            onClick: () => runQuickPoolAction(p.name, "trim"),
                        },
                        ...((p.cache_devices || []).length
                            ? [
                                  {
                                      label: "Flush L2ARC Cache",
                                      disabled: !canEdit || actionBusy,
                                      onClick: () => confirmFlushL2arc([p]),
                                  },
                              ]
                            : []),
                        {
                            label: "Destroy Pool...",
                            variant: "danger",
                            disabled: !canEdit || gameJobBusy,
                            onClick: () => openDestroyModal("pool", p.name, false),
                        },
                    ]
                )
            );
            tr.appendChild(tdAct);
            return tr;
        });
        tbody.replaceChildren(...rows);
    }

    function renderZfsVolsTable(zvols, datasets, canEdit, actionBusy, gameJobBusy) {
        const tbody = el("storage-zfs-vols-tbody");
        if (!tbody) {
            return;
        }
        const combined = [
            ...zvols.map((z) => Object.assign({ _kind: "zvol" }, z)),
            ...datasets.filter((d) => d.role !== "pool-root").map((d) => Object.assign({ _kind: "dataset" }, d)),
        ];
        if (!combined.length) {
            const tr = document.createElement("tr");
            const td = document.createElement("td");
            td.colSpan = 5;
            td.className = "empty-cell";
            td.textContent = "No ZFS ZVOLs or child datasets yet. Click '+ ZVOL / Dataset...' to create your Master ZVOL or Steam Staging dataset.";
            tr.replaceChildren(td);
            tbody.replaceChildren(tr);
            return;
        }

        const rows = combined.map((item) => {
            const isZvol = item._kind === "zvol";
            const tr = document.createElement("tr");

            const tdName = document.createElement("td");
            const code = document.createElement("code");
            code.textContent = item.name;
            tdName.appendChild(code);
            const sub = document.createElement("div");
            sub.className = "game-cell-sub";
            if (isZvol) {
                sub.textContent = item.dev_path + (item.origin ? ` · origin: ${item.origin}` : "");
            } else {
                sub.textContent = item.resolved_mountpoint
                    ? `mount: ${item.resolved_mountpoint}${item.mounted ? " (mounted)" : ""}`
                    : `mountpoint: ${item.mountpoint || "-"}`;
            }
            tdName.appendChild(sub);
            tr.appendChild(tdName);

            const tdRole = document.createElement("td");
            const roleMap = {
                master: ["Master ZVOL", "ok"],
                clone: ["PC Clone", "info"],
                staging: ["Steam Staging", "ok"],
                zvol: ["ZVOL", "neutral"],
                dataset: ["Dataset", "neutral"],
            };
            const [rLbl, rVar] = roleMap[item.role] || [isZvol ? "ZVOL" : "Dataset", "neutral"];
            tdRole.appendChild(ctx.createPill(rLbl, rVar));
            if (item.snapshot_count > 0) {
                tdRole.appendChild(ctx.createPill(`${item.snapshot_count} snap`, "neutral", "pill-ml"));
            }
            tr.appendChild(tdRole);

            const tdSize = document.createElement("td");
            const sMain = document.createElement("div");
            if (isZvol) {
                sMain.textContent = `${H.formatStorageSize(item.volsize_bytes)} (${item.sparse ? "thin" : "thick"})`;
            } else {
                sMain.textContent = `${H.formatStorageSize(item.used_bytes)} used`;
            }
            tdSize.appendChild(sMain);
            const sSub = document.createElement("div");
            sSub.className = "game-cell-sub";
            const writtenStr =
                typeof item.written_bytes === "number"
                    ? ` · written ${H.formatBytes(item.written_bytes)}`
                    : "";
            sSub.textContent = `Refer ${H.formatStorageSize(item.refer_bytes)}${writtenStr}`;
            tdSize.appendChild(sSub);
            tr.appendChild(tdSize);

            const tdProps = document.createElement("td");
            const pWrap = document.createElement("div");
            pWrap.className = "zfs-prop-pills";
            if (item.compression) {
                const ratio = item.compressratio ? ` (${item.compressratio})` : "";
                pWrap.appendChild(ctx.createPill(`${item.compression}${ratio}`, item.compression === "off" ? "neutral" : "ok"));
            }
            if (isZvol && item.volblocksize_bytes) {
                pWrap.appendChild(ctx.createPill(`bs=${H.formatZfsBlockSize(item.volblocksize_bytes)}`, "info"));
            } else if (!isZvol && item.recordsize_bytes) {
                pWrap.appendChild(ctx.createPill(`rec=${H.formatZfsBlockSize(item.recordsize_bytes)}`, "neutral"));
            }
            if (item.sync) {
                pWrap.appendChild(ctx.createPill(`sync=${item.sync}`, item.sync === "disabled" ? "warn" : "neutral"));
            }
            if (isZvol && item.volmode) {
                pWrap.appendChild(ctx.createPill(`mode=${item.volmode}`, "neutral"));
            }
            if (item.primarycache && item.primarycache !== "all") {
                pWrap.appendChild(ctx.createPill(`arc=${item.primarycache}`, "warn"));
            }
            if (item.secondarycache && item.secondarycache !== "all") {
                pWrap.appendChild(ctx.createPill(`l2=${item.secondarycache}`, "warn"));
            }
            tdProps.appendChild(pWrap);
            tr.appendChild(tdProps);

            const tdAct = document.createElement("td");
            tdAct.className = "col-actions";
            const overflow = [
                {
                    label: "Snapshots & Rollback...",
                    onClick: () => openSnapshotsModal(item.name),
                },
            ];
            if (isZvol) {
                overflow.unshift(
                    {
                        label: "Format NTFS / ext4...",
                        disabled: !canEdit || gameJobBusy,
                        onClick: () => ctx.openStorageFormatModal(item.dev_path, "gpt-ntfs"),
                    },
                    {
                        label: "Clone & Serve over iSCSI...",
                        disabled: !canEdit || gameJobBusy,
                        onClick: () => openCloneModal(item.name),
                    }
                );
            }
            overflow.push({
                label: "Destroy...",
                variant: "danger",
                disabled: !canEdit || gameJobBusy || Boolean(item.protected),
                onClick: () => openDestroyModal("dataset", item.name, isZvol),
            });

            tdAct.appendChild(
                ctx.createRowActions(
                    [
                        {
                            label: "Properties...",
                            variant: "secondary",
                            disabled: !canEdit || actionBusy,
                            onClick: () => openPropsModal(item),
                        },
                    ],
                    overflow
                )
            );
            tr.appendChild(tdAct);
            return tr;
        });
        tbody.replaceChildren(...rows);
    }

    function renderZfsCacheCard(zfs, canEdit, actionBusy) {
        const arc = (zfs && zfs.arc_stats) || {};
        const tuning = (zfs && zfs.tuning) || {};
        const dyn = (zfs && zfs.dynamic_arc) || {};
        const presets = Array.isArray(zfs && zfs.presets) ? zfs.presets : [];
        const available = Boolean(zfs && zfs.available);

        const dynBadge = el("zfs-arc-dynamic-badge");
        if (dynBadge) {
            if (dyn.currently_shrunk) {
                ctx.setPill(dynBadge, "Shrunk for VM", "warn");
            } else if (dyn.vm_mb > 0) {
                ctx.setPill(dynBadge, `Auto-Shrink (${dyn.vm_mb} MiB)`, "info");
            } else {
                ctx.setPill(dynBadge, arc.available ? "Active" : "Idle", arc.available ? "ok" : "neutral");
            }
        }

        if (el("zfs-stat-ram-total")) {
            el("zfs-stat-ram-total").textContent = arc.host_ram_total_bytes
                ? `Host RAM: ${H.formatBytes(arc.host_ram_total_bytes)}`
                : "-";
        }
        if (el("zfs-stat-arc-size")) {
            el("zfs-stat-arc-size").textContent = arc.available
                ? `${H.formatBytes(arc.size_bytes || 0)} / ${H.formatBytes(arc.c_max_bytes || 0)}`
                : "Unavailable";
        }
        if (el("zfs-stat-arc-sub")) {
            el("zfs-stat-arc-sub").textContent = arc.available
                ? `Target ${H.formatBytes(arc.target_bytes || 0)} · Meta ${H.formatBytes(arc.meta_used_bytes || 0)}`
                : "ZFS kernel module not loaded";
        }
        if (el("zfs-stat-arc-hit")) {
            el("zfs-stat-arc-hit").textContent =
                typeof arc.hit_ratio_percent === "number" ? `${arc.hit_ratio_percent.toFixed(1)}% Hit` : "-";
        }
        if (el("zfs-stat-arc-comp")) {
            const compRatio =
                typeof arc.compression_ratio === "number" ? `${arc.compression_ratio.toFixed(2)}x ratio` : "N/A";
            el("zfs-stat-arc-comp").textContent = arc.available
                ? `Compressed ARC: ${compRatio}`
                : "-";
        }
        if (el("zfs-stat-l2-size")) {
            el("zfs-stat-l2-size").textContent = arc.l2_present
                ? `${H.formatBytes(arc.l2_size_bytes || 0)} (${H.formatBytes(arc.l2_asize_bytes || 0)} on SSD)`
                : zfs && zfs.has_l2arc
                  ? "Warming up..."
                  : "No L2ARC";
        }
        if (el("zfs-stat-l2-sub")) {
            const l2Hit =
                typeof arc.l2_hit_ratio_percent === "number" ? `${arc.l2_hit_ratio_percent.toFixed(1)}% hit` : "0 hits";
            const hdr = arc.l2_hdr_size_bytes ? `RAM headers: ${H.formatBytes(arc.l2_hdr_size_bytes)}` : "RAM headers: 0 B";
            el("zfs-stat-l2-sub").textContent = arc.l2_present ? `${l2Hit} · ${hdr}` : "Attach SSD cache vdev in Pool Manage";
        }
        if (el("zfs-stat-dyn-val")) {
            el("zfs-stat-dyn-val").textContent =
                dyn.vm_mb > 0 ? `${dyn.daytime_mb || "Auto"} → ${dyn.vm_mb} MiB` : "Disabled";
        }
        if (el("zfs-stat-dyn-sub")) {
            el("zfs-stat-dyn-sub").textContent =
                dyn.vm_mb > 0
                    ? "Auto-shrinks before tiny10 starts, restores on stop"
                    : "Configure below for 8 GB RAM + tiny10 VM";
        }

        // Render preset buttons
        const presetBox = el("zfs-tuning-presets");
        if (presetBox && presets.length) {
            presetBox.replaceChildren(
                ...presets.map((pr) => {
                    const btn = document.createElement("button");
                    btn.type = "button";
                    btn.className = pr.recommended ? "btn btn-sm btn-secondary" : "btn btn-sm btn-ghost";
                    btn.textContent = pr.recommended ? `★ ${pr.label}` : pr.label;
                    btn.dataset.tip = `${pr.label}\n\n${pr.summary}`;
                    btn.addEventListener("click", () => applyPresetToForm(pr));
                    return btn;
                })
            );
        }

        // Populate tuning form inputs once when live/persisted data changes
        const live = tuning.live || {};
        const persisted = tuning.persisted || {};
        const stamp = JSON.stringify({ live, persisted, dyn: { d: dyn.daytime_mb, v: dyn.vm_mb } });
        if (stamp !== zState.tuningPopulatedStamp) {
            zState.tuningPopulatedStamp = stamp;
            const mib = 1024 * 1024;
            const pick = (k, fallback) =>
                live[k] !== null && live[k] !== undefined
                    ? live[k]
                    : persisted[k] !== undefined
                      ? persisted[k]
                      : fallback;
            const arcMaxB = pick("zfs_arc_max", 0);
            const arcMinB = pick("zfs_arc_min", 0);
            const l2WMax = pick("l2arc_write_max", 64 * mib);
            const l2WBoost = pick("l2arc_write_boost", 128 * mib);
            if (el("zfs-tune-arc-max-mb")) el("zfs-tune-arc-max-mb").value = arcMaxB ? String(Math.round(arcMaxB / mib)) : "0";
            if (el("zfs-tune-arc-min-mb")) el("zfs-tune-arc-min-mb").value = arcMinB ? String(Math.round(arcMinB / mib)) : "0";
            if (el("zfs-tune-compressed-arc")) el("zfs-tune-compressed-arc").value = String(pick("zfs_compressed_arc_enabled", 1));
            if (el("zfs-tune-l2-noprefetch")) el("zfs-tune-l2-noprefetch").value = String(pick("l2arc_noprefetch", 0));
            if (el("zfs-tune-l2-write-max")) el("zfs-tune-l2-write-max").value = String(Math.max(1, Math.round(l2WMax / mib)));
            if (el("zfs-tune-l2-write-boost")) el("zfs-tune-l2-write-boost").value = String(Math.max(1, Math.round(l2WBoost / mib)));
            if (el("zfs-tune-l2-rebuild")) el("zfs-tune-l2-rebuild").value = String(pick("l2arc_rebuild_enabled", 1));
            if (el("zfs-tune-txg-timeout")) el("zfs-tune-txg-timeout").value = String(pick("zfs_txg_timeout", 5));
            if (el("zfs-tune-daytime-mb")) el("zfs-tune-daytime-mb").value = String(dyn.daytime_mb || 0);
            if (el("zfs-tune-vm-mb")) el("zfs-tune-vm-mb").value = String(dyn.vm_mb || 0);
        }

        syncTuningWarnings();
        if (el("btn-zfs-tune-apply")) el("btn-zfs-tune-apply").disabled = !canEdit || actionBusy;
        if (el("btn-zfs-tune-shrink-now")) el("btn-zfs-tune-shrink-now").disabled = !canEdit || actionBusy || !available;
        if (el("btn-zfs-tune-restore-now")) el("btn-zfs-tune-restore-now").disabled = !canEdit || actionBusy || !available;
        if (el("btn-zfs-flush-l2arc")) {
            const hasL2 = Boolean(zfs && zfs.has_l2arc);
            el("btn-zfs-flush-l2arc").disabled = !canEdit || actionBusy || !hasL2;
            el("btn-zfs-flush-l2arc").dataset.tip = hasL2
                ? "Clear all cached read blocks on the L2ARC SSD by safely detaching, wiping ZFS cache labels, and re-attaching it (online-safe, zero data loss)."
                : "No L2ARC cache SSD is attached to any ZFS pool.";
        }
    }

    function syncTuningWarnings() {
        const zfs = getZfs();
        const vmMb = Number(el("zfs-tune-vm-mb") && el("zfs-tune-vm-mb").value) || 0;
        const warnEl = el("zfs-tune-l2-warn");
        if (warnEl) {
            warnEl.hidden = !(Boolean(zfs && zfs.has_l2arc) && vmMb > 0 && vmMb < 1024);
        }
    }

    function applyPresetToForm(preset) {
        const mib = 1024 * 1024;
        const p = preset.params || {};
        const d = preset.dynamic_arc || {};
        el("zfs-tune-arc-max-mb").value = p.zfs_arc_max ? String(Math.round(p.zfs_arc_max / mib)) : "0";
        el("zfs-tune-arc-min-mb").value = p.zfs_arc_min ? String(Math.round(p.zfs_arc_min / mib)) : "0";
        el("zfs-tune-compressed-arc").value = String(p.zfs_compressed_arc_enabled !== undefined ? p.zfs_compressed_arc_enabled : 1);
        el("zfs-tune-l2-noprefetch").value = String(p.l2arc_noprefetch !== undefined ? p.l2arc_noprefetch : 0);
        el("zfs-tune-l2-write-max").value = String(Math.round((p.l2arc_write_max || 64 * mib) / mib));
        el("zfs-tune-l2-write-boost").value = String(Math.round((p.l2arc_write_boost || 128 * mib) / mib));
        el("zfs-tune-l2-rebuild").value = String(p.l2arc_rebuild_enabled !== undefined ? p.l2arc_rebuild_enabled : 1);
        el("zfs-tune-txg-timeout").value = String(p.zfs_txg_timeout || 5);
        el("zfs-tune-daytime-mb").value = String(d.daytime_mb || 0);
        el("zfs-tune-vm-mb").value = String(d.vm_mb || 0);
        syncTuningWarnings();
        ctx.setValidationMessage(el("zfs-tune-msg"), `Loaded preset "${preset.label}". Click Apply Live & Save to activate.`, "ok");
    }

    async function runZfsTuning(dryRun) {
        if (ctx.state.busyAction) return;
        const applyBtn = el("btn-zfs-tune-apply");
        const previewBtn = el("btn-zfs-tune-preview");
        try {
            const params = H.buildZfsTuningPayload({
                arcMaxMb: el("zfs-tune-arc-max-mb").value,
                arcMinMb: el("zfs-tune-arc-min-mb").value,
                compressedArc: el("zfs-tune-compressed-arc").value === "1",
                l2arcNoprefetch: Number(el("zfs-tune-l2-noprefetch").value),
                l2arcWriteMaxMb: el("zfs-tune-l2-write-max").value,
                l2arcWriteBoostMb: el("zfs-tune-l2-write-boost").value,
                l2arcRebuild: el("zfs-tune-l2-rebuild").value === "1",
                txgTimeout: el("zfs-tune-txg-timeout").value,
            });
            const daytimeMb = Math.max(0, Math.round(Number(el("zfs-tune-daytime-mb").value) || 0));
            const vmMb = Math.max(0, Math.round(Number(el("zfs-tune-vm-mb").value) || 0));
            const args = [
                "storage-zfs-tuning",
                "--action",
                "apply",
                "--params-json",
                JSON.stringify(params),
                "--daytime-mb",
                String(daytimeMb),
                "--vm-mb",
                String(vmMb),
            ];
            if (el("zfs-tune-persist").checked) {
                args.push("--persist-modprobe");
            }
            if (dryRun) {
                args.push("--dry-run");
            }
            ctx.state.busyAction = true;
            if (applyBtn) applyBtn.disabled = true;
            if (previewBtn) previewBtn.disabled = true;
            const res = await ctx.runApi(args, { requireAdmin: !dryRun });
            if (dryRun) {
                el("zfs-tune-preview").textContent = (res.commands || []).join("\n");
                el("zfs-tune-preview").hidden = false;
                ctx.setValidationMessage(el("zfs-tune-msg"), "Dry-run preview ready.", "ok");
            } else {
                el("zfs-tune-preview").hidden = true;
                zState.tuningPopulatedStamp = "";
                ctx.setValidationMessage(el("zfs-tune-msg"), res.message || "Applied ZFS cache tuning.", "ok");
                ctx.showToast(res.message || "Applied ZFS cache tuning.", "ok");
                await ctx.loadStorageStatus({ quiet: true });
                await ctx.refreshStatus({ quiet: true });
            }
        } catch (err) {
            ctx.setValidationMessage(el("zfs-tune-msg"), H.formatCockpitError(err), "error");
        } finally {
            clearZfsBusy();
            if (applyBtn) applyBtn.disabled = !ctx.hasAdminAccess();
            if (previewBtn) previewBtn.disabled = false;
        }
    }

    async function runZfsDynamicArcNow(action) {
        if (ctx.state.busyAction) return;
        const shrinkBtn = el("btn-zfs-tune-shrink-now");
        const restoreBtn = el("btn-zfs-tune-restore-now");
        const daytimeMb = Math.max(0, Math.round(Number(el("zfs-tune-daytime-mb").value) || 0));
        const vmMb = Math.max(0, Math.round(Number(el("zfs-tune-vm-mb").value) || 0));
        const args = ["storage-zfs-tuning", "--action", action];
        if (daytimeMb > 0) args.push("--daytime-mb", String(daytimeMb));
        if (vmMb > 0) args.push("--vm-mb", String(vmMb));
        ctx.state.busyAction = true;
        if (shrinkBtn) shrinkBtn.disabled = true;
        if (restoreBtn) restoreBtn.disabled = true;
        try {
            const res = await ctx.runApi(args, { requireAdmin: true });
            ctx.showToast(res.message || "Updated live ZFS ARC.", "ok");
            zState.tuningPopulatedStamp = "";
            await ctx.loadStorageStatus({ quiet: true });
            await ctx.refreshStatus({ quiet: true });
        } catch (err) {
            ctx.showToast(H.formatCockpitError(err), "error");
        } finally {
            clearZfsBusy();
            if (shrinkBtn) shrinkBtn.disabled = !ctx.hasAdminAccess();
            if (restoreBtn) restoreBtn.disabled = !ctx.hasAdminAccess();
        }
    }

    // -----------------------------------------------------------------------
    // Modal 1: Quick ZFS Setup Wizard
    // -----------------------------------------------------------------------

    function openWizardModal() {
        const inv = getInv();
        if (!inv) {
            ctx.loadStorageStatus({ quiet: false });
            return;
        }
        const zfs = inv.zfs || {};
        const pools = Array.isArray(zfs.pools) ? zfs.pools : [];
        const items = collectEligibleZfsDevices(inv);
        resetCustomBuilder("wiz", items);

        el("zfs-wiz-pool-existing").replaceChildren(
            ...(pools.length ? pools : [{ name: "", free_bytes: 0 }]).map((p) => {
                const o = document.createElement("option");
                o.value = p.name;
                o.textContent = p.name ? `${p.name} (${H.formatStorageSize(p.free_bytes)} free)` : "(no existing pools)";
                return o;
            })
        );
        el("zfs-wiz-pool-mode").value = pools.length && !items.length ? "existing" : "new";
        renderDeviceCheckboxes(el("zfs-wiz-devices-list"), items, () => updateModalCapacity("wiz"));
        populateOptionalDeviceSelect(el("zfs-wiz-l2arc"), items, true);
        populateOptionalDeviceSelect(el("zfs-wiz-spare"), items, false);
        el("zfs-wiz-preview").hidden = true;
        ctx.setValidationMessage(el("zfs-wiz-msg"), "");
        syncWizardState();
        el("storage-zfs-wizard-modal").hidden = false;
    }

    function syncWizardState() {
        const isExisting = el("zfs-wiz-pool-mode").value === "existing";
        el("zfs-wiz-pool-new-row").hidden = isExisting;
        el("zfs-wiz-pool-existing-row").hidden = !isExisting;
        el("zfs-wiz-new-pool-fields").hidden = isExisting;
        if (!isExisting) {
            updateModalCapacity("wiz");
        }
    }

    async function runWizard(dryRun) {
        if (ctx.state.busyAction) return;
        const okBtn = el("btn-zfs-wiz-ok");
        const prevBtn = el("btn-zfs-wiz-preview");
        try {
            const isExisting = el("zfs-wiz-pool-mode").value === "existing";
            const poolName = isExisting ? el("zfs-wiz-pool-existing").value : H.validateZfsPoolName(el("zfs-wiz-pool-name").value);
            if (!poolName) {
                throw new Error("Select or enter a ZFS pool name.");
            }
            const devs = Array.from(el("zfs-wiz-devices-list").querySelectorAll("input[type='checkbox']:checked")).map((c) => c.value);
            const customEnabled = getCustomBuilder("wiz").enabled;
            const customVdevs = !isExisting && customEnabled ? readCustomVdevsFromBuilder("wiz") : null;
            if (!isExisting && !customVdevs && !devs.length) {
                throw new Error("Select at least one data vdev device for the new ZFS pool.");
            }
            const l2arc = el("zfs-wiz-l2arc").value;
            const spare = el("zfs-wiz-spare").value;
            const clones = String(el("zfs-wiz-clones").value || "")
                .split(",")
                .map((s) => s.trim())
                .filter(Boolean);
            const plan = {
                pool_name: poolName,
                use_existing_pool: isExisting,
                devices: customVdevs ? [] : devs,
                raid_type: el("zfs-wiz-raid").value,
                ashift: Number(el("zfs-wiz-ashift").value) || 12,
                autotrim: el("zfs-wiz-autotrim").value,
                pool_compression: el("zfs-wiz-comp").value,
                cache_devices: l2arc ? [l2arc] : [],
                spare_devices: spare ? [spare] : [],
                wipe_signatures: el("zfs-wiz-wipe").checked,
                force: el("zfs-wiz-force").checked,
                parent_dataset: String(el("zfs-wiz-parent").value || "").trim(),
                master_name: String(el("zfs-wiz-master-name").value || "lv_game_master").trim(),
                master_size: String(el("zfs-wiz-master-size").value || "2T").trim(),
                master_sparse: true,
                volblocksize: el("zfs-wiz-vbs").value,
                master_compression: el("zfs-wiz-comp").value,
                master_sync: el("zfs-wiz-sync").value,
                master_volmode: "full",
                filesystem: el("zfs-wiz-fs").value,
                fs_label: String(el("zfs-wiz-fs-label").value || "Games").trim(),
                ntfs_cluster_size: 65536,
                init_game_dirs: el("zfs-wiz-init-dirs").checked,
                create_staging_dataset: el("zfs-wiz-staging").checked,
                initial_clones: clones,
                save_env_paths: el("zfs-wiz-save-env").checked,
            };
            if (customVdevs) {
                plan.custom_vdevs = customVdevs;
            }
            const args = ["storage-zfs-setup-stack", "--plan-json", JSON.stringify(plan)];
            if (dryRun) args.push("--dry-run");
            ctx.state.busyAction = true;
            if (okBtn) okBtn.disabled = true;
            if (prevBtn) prevBtn.disabled = true;
            const res = await ctx.runApi(args, { requireAdmin: !dryRun });
            if (dryRun) {
                el("zfs-wiz-preview").textContent = (res.commands || []).join("\n");
                el("zfs-wiz-preview").hidden = false;
                ctx.setValidationMessage(el("zfs-wiz-msg"), "Dry-run preview ready.", "ok");
            } else {
                el("storage-zfs-wizard-modal").hidden = true;
                ctx.showToast(res.message || "Provisioned OpenZFS Gaming NAS stack.", "ok");
                ctx.state.storagePathsDirty = false;
                await ctx.loadStorageStatus({ quiet: true, includeHealth: true });
                await ctx.refreshStatus({ quiet: true });
            }
        } catch (err) {
            ctx.setValidationMessage(el("zfs-wiz-msg"), H.formatCockpitError(err), "error");
        } finally {
            clearZfsBusy();
            if (okBtn) okBtn.disabled = false;
            if (prevBtn) prevBtn.disabled = false;
        }
    }

    // -----------------------------------------------------------------------
    // Modal 2: Create ZFS Pool
    // -----------------------------------------------------------------------

    function openPoolModal() {
        const inv = getInv();
        if (!inv) {
            ctx.loadStorageStatus({ quiet: false });
            return;
        }
        const items = collectEligibleZfsDevices(inv);
        resetCustomBuilder("pool", items);
        renderDeviceCheckboxes(el("zfs-pool-devices-list"), items, () => updateModalCapacity("pool"));
        populateOptionalDeviceSelect(el("zfs-pool-cache-dev"), items, true);
        populateOptionalDeviceSelect(el("zfs-pool-log-dev"), items, true);
        populateOptionalDeviceSelect(el("zfs-pool-spare-dev"), items, false);
        updateModalCapacity("pool");
        el("zfs-pool-preview").hidden = true;
        ctx.setValidationMessage(el("zfs-pool-msg"), "");
        el("storage-zfs-pool-modal").hidden = false;
    }

    async function runPoolCreate(dryRun) {
        if (ctx.state.busyAction) return;
        const okBtn = el("btn-zfs-pool-ok");
        const prevBtn = el("btn-zfs-pool-preview");
        try {
            const pname = H.validateZfsPoolName(el("zfs-pool-name").value);
            const devs = Array.from(el("zfs-pool-devices-list").querySelectorAll("input[type='checkbox']:checked")).map((c) => c.value);
            const customEnabled = getCustomBuilder("pool").enabled;
            const customVdevs = customEnabled ? readCustomVdevsFromBuilder("pool") : null;
            if (!customVdevs && !devs.length) {
                throw new Error("Select at least one data vdev device.");
            }
            const args = [
                "storage-zfs-pool-create",
                "--pool", pname,
                "--devices", customVdevs ? "" : devs.join(","),
                "--raid-type", el("zfs-pool-raid").value,
                "--ashift", el("zfs-pool-ashift").value,
                "--autotrim", el("zfs-pool-autotrim").value,
                "--compression", el("zfs-pool-comp").value,
                "--atime", el("zfs-pool-atime").value,
            ];
            if (customVdevs) {
                args.push("--custom-vdevs-json", JSON.stringify(customVdevs));
            }
            if (el("zfs-pool-cache-dev").value) args.push("--cache-devices", el("zfs-pool-cache-dev").value);
            if (el("zfs-pool-log-dev").value) args.push("--log-devices", el("zfs-pool-log-dev").value);
            if (el("zfs-pool-spare-dev").value) args.push("--spare-devices", el("zfs-pool-spare-dev").value);
            if (el("zfs-pool-wipe").checked) args.push("--wipe-signatures");
            if (el("zfs-pool-force").checked) args.push("--force");
            if (dryRun) args.push("--dry-run");
            ctx.state.busyAction = true;
            if (okBtn) okBtn.disabled = true;
            if (prevBtn) prevBtn.disabled = true;
            const res = await ctx.runApi(args, { requireAdmin: !dryRun });
            if (dryRun) {
                el("zfs-pool-preview").textContent = (res.commands || []).join("\n");
                el("zfs-pool-preview").hidden = false;
                ctx.setValidationMessage(el("zfs-pool-msg"), "Dry-run preview ready.", "ok");
            } else {
                el("storage-zfs-pool-modal").hidden = true;
                ctx.showToast(res.message || `Created ZFS pool '${pname}'.`, "ok");
                await ctx.loadStorageStatus({ quiet: true, includeHealth: true });
                await ctx.refreshStatus({ quiet: true });
            }
        } catch (err) {
            ctx.setValidationMessage(el("zfs-pool-msg"), H.formatCockpitError(err), "error");
        } finally {
            clearZfsBusy();
            if (okBtn) okBtn.disabled = false;
            if (prevBtn) prevBtn.disabled = false;
        }
    }

    // -----------------------------------------------------------------------
    // Modal 3: Manage ZFS Pool
    // -----------------------------------------------------------------------

    function openPoolManageModal(poolObj) {
        const inv = getInv();
        zState.poolManageTarget = poolObj;
        el("zfs-pm-title").textContent = `Manage ZFS Pool: ${poolObj.name}`;
        el("zfs-pm-summary").textContent =
            `Topology: ${poolObj.topology || "-"} · Health: ${poolObj.health || "-"} · ` +
            `Cap: ${typeof poolObj.cap_percent === "number" ? poolObj.cap_percent.toFixed(1) + "%" : "-"}` +
            (poolObj.scan ? ` · Scan: ${poolObj.scan}` : "");
        const items = collectEligibleZfsDevices(inv);
        renderDeviceCheckboxes(el("zfs-pm-add-devices"), items);
        populateOptionalDeviceSelect(el("zfs-pm-new-dev"), items, false);

        const poolMembers = [];
        for (const vd of poolObj.vdevs || []) {
            for (const m of vd.members || []) {
                poolMembers.push({
                    value: m.canonical_device || m.device,
                    label: `${m.device} (${vd.kind}/${vd.vdev_type} — ${m.state})`,
                });
            }
        }
        el("zfs-pm-old-dev").replaceChildren(
            ...(poolMembers.length ? poolMembers : [{ value: "", label: "(none)" }]).map((m) => {
                const o = document.createElement("option");
                o.value = m.value;
                o.textContent = m.label;
                return o;
            })
        );
        el("zfs-pm-action").value = "scrub";
        el("zfs-pm-preview").hidden = true;
        ctx.setValidationMessage(el("zfs-pm-msg"), "");
        syncPoolManageState();
        el("storage-zfs-pool-manage-modal").hidden = false;
    }

    function syncPoolManageState() {
        const act = el("zfs-pm-action").value;
        el("zfs-pm-add-row").hidden = act !== "add_vdev";
        el("zfs-pm-member-row").hidden = !["remove_vdev", "replace_device", "offline_device", "online_device"].includes(act);
        el("zfs-pm-replace-row").hidden = act !== "replace_device";
        el("zfs-pm-online-row").hidden = act !== "online_device";
        el("zfs-pm-prop-row").hidden = act !== "set_property";
    }

    async function runPoolManage(dryRun) {
        if (ctx.state.busyAction || !zState.poolManageTarget) return;
        const okBtn = el("btn-zfs-pm-ok");
        const prevBtn = el("btn-zfs-pm-preview");
        const pname = zState.poolManageTarget.name;
        const act = el("zfs-pm-action").value;
        const args = ["storage-zfs-pool-manage", "--pool", pname, "--action", act];
        if (act === "add_vdev") {
            const devs = Array.from(el("zfs-pm-add-devices").querySelectorAll("input[type='checkbox']:checked")).map((c) => c.value);
            if (!devs.length) {
                ctx.setValidationMessage(el("zfs-pm-msg"), "Select at least one device to add.", "error");
                return;
            }
            args.push("--vdev-role", el("zfs-pm-vdev-role").value, "--vdev-raid-type", el("zfs-pm-vdev-raid").value, "--devices", devs.join(","));
            if (el("zfs-pm-wipe").checked) args.push("--wipe-signatures");
            if (el("zfs-pm-force").checked) args.push("--force");
        } else if (["remove_vdev", "replace_device", "offline_device", "online_device"].includes(act)) {
            args.push("--old-device", el("zfs-pm-old-dev").value);
            if (act === "replace_device") {
                args.push("--new-device", el("zfs-pm-new-dev").value);
            }
            if (act === "online_device" && el("zfs-pm-expand").checked) {
                args.push("--expand");
            }
        } else if (act === "set_property") {
            args.push("--prop-name", el("zfs-pm-prop-name").value, "--prop-value", String(el("zfs-pm-prop-val").value || "").trim());
        }
        if (dryRun) args.push("--dry-run");
        ctx.state.busyAction = true;
        if (okBtn) okBtn.disabled = true;
        if (prevBtn) prevBtn.disabled = true;
        try {
            const res = await ctx.runApi(args, { requireAdmin: !dryRun });
            if (dryRun) {
                el("zfs-pm-preview").textContent = (res.commands || []).join("\n");
                el("zfs-pm-preview").hidden = false;
                ctx.setValidationMessage(el("zfs-pm-msg"), "Dry-run preview ready.", "ok");
            } else {
                el("storage-zfs-pool-manage-modal").hidden = true;
                ctx.showToast(res.message || `Executed ${act} on '${pname}'.`, "ok");
                await ctx.loadStorageStatus({ quiet: true, includeHealth: true });
                await ctx.refreshStatus({ quiet: true });
            }
        } catch (err) {
            ctx.setValidationMessage(el("zfs-pm-msg"), H.formatCockpitError(err), "error");
        } finally {
            clearZfsBusy();
            if (okBtn) okBtn.disabled = false;
            if (prevBtn) prevBtn.disabled = false;
        }
    }

    async function runQuickPoolAction(poolName, action) {
        if (ctx.state.busyAction) return;
        ctx.state.busyAction = true;
        try {
            const res = await ctx.runApi(["storage-zfs-pool-manage", "--pool", poolName, "--action", action], { requireAdmin: true });
            ctx.showToast(res.message || `Executed ${action} on '${poolName}'.`, "ok");
            await ctx.loadStorageStatus({ quiet: true, includeHealth: true });
        } catch (err) {
            ctx.showToast(H.formatCockpitError(err), "error");
        } finally {
            clearZfsBusy();
        }
    }

    function confirmFlushL2arc(poolsWithL2) {
        if (!ctx.hasAdminAccess()) {
            ctx.showToast("Enable Administrative Access in Cockpit first.", "warn");
            return;
        }
        const targets = (poolsWithL2 || []).filter((p) => p && (p.cache_devices || []).length > 0);
        if (!targets.length) {
            ctx.showToast("No ZFS pool has an L2ARC cache SSD attached.", "warn");
            return;
        }
        const summaryLines = targets.map(
            (p) => `• ${p.name}: ${(p.cache_devices || []).join(", ")}`
        );
        ctx.openConfirmModal(
            "Flush L2ARC Cache",
            `Clear all cached read data from L2ARC by safely detaching, wiping ZFS cache labels, and re-attaching:\n\n${summaryLines.join("\n")}\n\nL2ARC is a read-only cache, so this is online-safe with zero data loss. Cache hit rate will temporarily reset until warm.`,
            "Flush L2ARC",
            async () => {
                ctx.state.busyAction = true;
                try {
                    const messages = [];
                    for (const p of targets) {
                        const res = await ctx.runApi(
                            ["storage-zfs-pool-manage", "--pool", p.name, "--action", "flush_l2arc"],
                            { requireAdmin: true }
                        );
                        messages.push(res.message || `Flushed L2ARC on '${p.name}'.`);
                    }
                    ctx.showToast(messages.join(" "), "ok");
                    await ctx.loadStorageStatus({ quiet: true, includeHealth: true });
                    await ctx.refreshStatus({ quiet: true });
                } catch (err) {
                    ctx.showToast(H.formatCockpitError(err), "error");
                } finally {
                    clearZfsBusy();
                }
            },
            false
        );
    }

    // -----------------------------------------------------------------------
    // Modal 4: Create ZVOL / Dataset
    // -----------------------------------------------------------------------

    function openVolModal(preselectPool) {
        const zfs = getZfs();
        const pools = Array.isArray(zfs && zfs.pools) ? zfs.pools : [];
        if (!pools.length) {
            ctx.showToast("Create a ZFS pool first before creating ZVOLs or datasets.", "warn");
            return;
        }
        const cfgContainer = (zfs && zfs.config && zfs.config.container) || "";
        const parents = [...pools.map((p) => p.name)];
        if (cfgContainer && !parents.includes(cfgContainer)) {
            parents.push(cfgContainer);
        }
        el("zfs-vol-pool").replaceChildren(
            ...parents.map((name) => {
                const o = document.createElement("option");
                o.value = name;
                o.textContent = name;
                return o;
            })
        );
        if (preselectPool && parents.includes(preselectPool)) {
            el("zfs-vol-pool").value = preselectPool;
        }
        el("zfs-vol-kind").value = "zvol";
        el("zfs-vol-name").value = "lv_game_master";
        el("zfs-vol-preview").hidden = true;
        ctx.setValidationMessage(el("zfs-vol-msg"), "");
        syncVolModalState();
        el("storage-zfs-vol-modal").hidden = false;
    }

    function syncVolModalState() {
        const isZvol = el("zfs-vol-kind").value === "zvol";
        el("zfs-vol-zvol-fields").hidden = !isZvol;
        el("zfs-vol-ds-fields").hidden = isZvol;
        const fs = el("zfs-vol-fs").value;
        const isNtfs = fs.includes("ntfs");
        el("zfs-vol-cluster-row").hidden = !isNtfs;
        el("zfs-vol-init-dirs-row").hidden = !isNtfs;
    }

    async function runVolCreate(dryRun) {
        if (ctx.state.busyAction) return;
        const okBtn = el("btn-zfs-vol-ok");
        const prevBtn = el("btn-zfs-vol-preview");
        try {
            const isZvol = el("zfs-vol-kind").value === "zvol";
            const parent = el("zfs-vol-pool").value;
            const leaf = String(el("zfs-vol-name").value || "").trim().replace(/^\/+|\/+$/g, "");
            if (!leaf) throw new Error("Enter a volume or dataset name.");
            const fullDs = H.validateZfsDatasetName(`${parent}/${leaf}`);
            let args;
            if (isZvol) {
                args = [
                    "storage-zfs-zvol-create",
                    "--dataset", fullDs,
                    "--size", String(el("zfs-vol-size").value || "2T").trim(),
                    "--volblocksize", el("zfs-vol-vbs").value,
                    "--compression", el("zfs-vol-comp").value,
                    "--volmode", el("zfs-vol-volmode").value,
                    "--sync", el("zfs-vol-sync").value,
                    "--primarycache", el("zfs-vol-pcache").value,
                    "--secondarycache", el("zfs-vol-scache").value,
                    "--filesystem", el("zfs-vol-fs").value,
                ];
                if (!el("zfs-vol-sparse").checked) args.push("--thick");
                if (el("zfs-vol-label").value.trim()) args.push("--fs-label", el("zfs-vol-label").value.trim());
                if (el("zfs-vol-fs").value.includes("ntfs")) {
                    if (el("zfs-vol-cluster").value) args.push("--ntfs-cluster-size", el("zfs-vol-cluster").value);
                    if (el("zfs-vol-init-dirs").checked) args.push("--init-game-dirs");
                }
            } else {
                args = [
                    "storage-zfs-dataset-create",
                    "--dataset", fullDs,
                    "--compression", el("zfs-vol-comp").value,
                    "--sync", el("zfs-vol-sync").value,
                    "--primarycache", el("zfs-vol-pcache").value,
                    "--secondarycache", el("zfs-vol-scache").value,
                    "--recordsize", el("zfs-ds-rec").value,
                    "--casesensitivity", el("zfs-ds-case").value,
                    "--atime", el("zfs-ds-atime").value,
                ];
                if (el("zfs-ds-mp").value.trim()) args.push("--mountpoint", el("zfs-ds-mp").value.trim());
                if (el("zfs-ds-quota").value.trim()) args.push("--quota", el("zfs-ds-quota").value.trim());
                if (el("zfs-ds-staging").checked) args.push("--set-steam-staging");
            }
            if (dryRun) args.push("--dry-run");
            ctx.state.busyAction = true;
            if (okBtn) okBtn.disabled = true;
            if (prevBtn) prevBtn.disabled = true;
            const res = await ctx.runApi(args, { requireAdmin: !dryRun });
            if (dryRun) {
                el("zfs-vol-preview").textContent = (res.commands || []).join("\n");
                el("zfs-vol-preview").hidden = false;
                ctx.setValidationMessage(el("zfs-vol-msg"), "Dry-run preview ready.", "ok");
            } else {
                el("storage-zfs-vol-modal").hidden = true;
                ctx.showToast(res.message || `Created '${fullDs}'.`, "ok");
                await ctx.loadStorageStatus({ quiet: true });
                await ctx.refreshStatus({ quiet: true });
            }
        } catch (err) {
            ctx.setValidationMessage(el("zfs-vol-msg"), H.formatCockpitError(err), "error");
        } finally {
            clearZfsBusy();
            if (okBtn) okBtn.disabled = false;
            if (prevBtn) prevBtn.disabled = false;
        }
    }

    // -----------------------------------------------------------------------
    // Modal 5: Tune ZFS Properties
    // -----------------------------------------------------------------------

    function openPropsModal(item) {
        zState.propsTarget = item;
        const isZvol = item._kind === "zvol";
        el("zfs-props-title").textContent = `Tune Properties: ${item.name}`;
        el("zfs-props-summary").textContent = isZvol
            ? `ZVOL ${item.dev_path} · volblocksize=${H.formatZfsBlockSize(item.volblocksize_bytes)} (immutable) · Current ratio=${item.compressratio || "-"}`
            : `ZFS Dataset mounted at ${item.resolved_mountpoint || item.mountpoint || "-"} · Current ratio=${item.compressratio || "-"}`;
        el("zfs-prop-comp").value = item.compression || "lz4";
        el("zfs-prop-sync").value = item.sync || "standard";
        el("zfs-prop-logbias").value = item.logbias || "latency";
        el("zfs-prop-pcache").value = item.primarycache || "all";
        el("zfs-prop-scache").value = item.secondarycache || "all";
        el("zfs-prop-volmode-row").hidden = !isZvol;
        el("zfs-prop-volsize-row").hidden = !isZvol;
        el("zfs-prop-atime-row").hidden = isZvol;
        el("zfs-prop-rec-row").hidden = isZvol;
        el("zfs-prop-quota-row").hidden = isZvol;
        if (isZvol) {
            el("zfs-prop-volmode").value = item.volmode || "full";
            el("zfs-prop-volsize").value = "";
        } else {
            el("zfs-prop-atime").value = item.atime || "off";
            el("zfs-prop-rec").value = H.formatZfsBlockSize(item.recordsize_bytes).toLowerCase() || "128k";
            el("zfs-prop-quota").value = item.quota_bytes ? H.formatStorageSize(item.quota_bytes).replace(/\s+/g, "") : "";
        }
        el("zfs-props-preview").hidden = true;
        ctx.setValidationMessage(el("zfs-props-msg"), "");
        el("storage-zfs-props-modal").hidden = false;
    }

    async function runSetProps(dryRun) {
        if (ctx.state.busyAction || !zState.propsTarget) return;
        const okBtn = el("btn-zfs-props-ok");
        const prevBtn = el("btn-zfs-props-preview");
        const item = zState.propsTarget;
        const isZvol = item._kind === "zvol";
        const props = {
            compression: el("zfs-prop-comp").value,
            sync: el("zfs-prop-sync").value,
            logbias: el("zfs-prop-logbias").value,
            primarycache: el("zfs-prop-pcache").value,
            secondarycache: el("zfs-prop-scache").value,
        };
        if (isZvol) {
            props.volmode = el("zfs-prop-volmode").value;
            const vs = String(el("zfs-prop-volsize").value || "").trim();
            if (vs) props.volsize = vs;
        } else {
            props.atime = el("zfs-prop-atime").value;
            props.recordsize = el("zfs-prop-rec").value;
            const q = String(el("zfs-prop-quota").value || "").trim();
            if (q) props.quota = q;
        }
        const args = ["storage-zfs-set-props", "--dataset", item.name, "--props-json", JSON.stringify(props)];
        if (dryRun) args.push("--dry-run");
        ctx.state.busyAction = true;
        if (okBtn) okBtn.disabled = true;
        if (prevBtn) prevBtn.disabled = true;
        try {
            const res = await ctx.runApi(args, { requireAdmin: !dryRun });
            if (dryRun) {
                el("zfs-props-preview").textContent = (res.commands || []).join("\n");
                el("zfs-props-preview").hidden = false;
                ctx.setValidationMessage(el("zfs-props-msg"), "Dry-run preview ready.", "ok");
            } else {
                el("storage-zfs-props-modal").hidden = true;
                ctx.showToast(res.message || `Updated properties on '${item.name}'.`, "ok");
                await ctx.loadStorageStatus({ quiet: true });
                await ctx.refreshStatus({ quiet: true });
            }
        } catch (err) {
            ctx.setValidationMessage(el("zfs-props-msg"), H.formatCockpitError(err), "error");
        } finally {
            clearZfsBusy();
            if (okBtn) okBtn.disabled = false;
            if (prevBtn) prevBtn.disabled = false;
        }
    }

    // -----------------------------------------------------------------------
    // Modal 6: Clone ZVOL & Serve over iSCSI
    // -----------------------------------------------------------------------

    function openCloneModal(masterDataset) {
        zState.cloneCustomIqn = false;
        zState.cloneCustomBs = false;
        el("zfs-cl-master").value = masterDataset;
        const st = ctx.state.status || {};
        const curClones = (Array.isArray(st.clones) ? st.clones : []).map((c) => c.clone_lv);
        let idx = curClones.length + 1;
        while (curClones.includes(`lv_game_pc${idx}`)) idx += 1;
        const suggested = `lv_game_pc${idx}`;
        el("zfs-cl-name").value = suggested;
        el("zfs-cl-snap").value = "";
        el("zfs-cl-volmode").value = "dev";
        el("zfs-cl-sync").value = "disabled";
        el("zfs-cl-serve").checked = true;
        el("zfs-cl-register").checked = true;
        el("zfs-cl-iscsi-fields").hidden = false;
        el("zfs-cl-acl").value = "demo";
        el("zfs-cl-inits-row").hidden = true;
        el("zfs-cl-inits").value = "";
        syncCloneAutoFields();
        el("zfs-cl-preview").hidden = true;
        ctx.setValidationMessage(el("zfs-cl-msg"), "");
        el("storage-zfs-clone-modal").hidden = false;
    }

    function syncCloneAutoFields() {
        const name = String(el("zfs-cl-name").value || "lv_game_pc").trim();
        const existing = ctx.collectExistingTargetLabels ? ctx.collectExistingTargetLabels() : [];
        if (!zState.cloneCustomIqn) el("zfs-cl-iqn").value = H.suggestCloneIqn(name, existing);
        if (!zState.cloneCustomBs) el("zfs-cl-bs").value = H.suggestBackstoreName(name);
    }

    async function runCloneCreate(dryRun) {
        if (ctx.state.busyAction) return;
        const okBtn = el("btn-zfs-cl-ok");
        const prevBtn = el("btn-zfs-cl-preview");
        try {
            const masterDs = el("zfs-cl-master").value;
            const leaf = String(el("zfs-cl-name").value || "").trim().replace(/^\/+|\/+$/g, "");
            if (!leaf) throw new Error("Enter a new clone name.");
            const parent = masterDs.includes("/") ? masterDs.slice(0, masterDs.lastIndexOf("/")) : masterDs;
            const cloneDs = H.validateZfsDatasetName(`${parent}/${leaf}`);
            const args = [
                "storage-zfs-clone-create",
                "--master-dataset", masterDs,
                "--clone-dataset", cloneDs,
                "--volmode", el("zfs-cl-volmode").value,
                "--sync", el("zfs-cl-sync").value,
            ];
            if (el("zfs-cl-snap").value.trim()) args.push("--snapshot", el("zfs-cl-snap").value.trim());
            if (el("zfs-cl-serve").checked) {
                args.push(
                    "--serve-iscsi",
                    "--iqn", H.validateIscsiIqn(el("zfs-cl-iqn").value, "Target IQN"),
                    "--backstore", H.validateBackstoreName(el("zfs-cl-bs").value),
                    "--portal-ip", el("zfs-cl-ip").value.trim() || "0.0.0.0",
                    "--portal-port", el("zfs-cl-port").value.trim() || "3260",
                    "--acl-mode", el("zfs-cl-acl").value
                );
                if (el("zfs-cl-acl").value === "static") {
                    const inits = el("zfs-cl-inits").value.split(",").map((s) => s.trim()).filter(Boolean);
                    if (!inits.length) throw new Error("Static ACL mode requires at least one initiator IQN.");
                    args.push("--initiators", inits.join(","));
                }
            }
            if (el("zfs-cl-register").checked) args.push("--register-clone");
            if (dryRun) args.push("--dry-run");
            ctx.state.busyAction = true;
            if (okBtn) okBtn.disabled = true;
            if (prevBtn) prevBtn.disabled = true;
            const res = await ctx.runApi(args, { requireAdmin: !dryRun });
            if (dryRun) {
                el("zfs-cl-preview").textContent = (res.commands || []).join("\n");
                el("zfs-cl-preview").hidden = false;
                ctx.setValidationMessage(el("zfs-cl-msg"), "Dry-run preview ready.", "ok");
            } else {
                el("storage-zfs-clone-modal").hidden = true;
                ctx.showToast(res.message || `Created clone '${cloneDs}'.`, "ok");
                await ctx.loadStorageStatus({ quiet: true });
                await ctx.refreshStatus({ quiet: true });
            }
        } catch (err) {
            ctx.setValidationMessage(el("zfs-cl-msg"), H.formatCockpitError(err), "error");
        } finally {
            clearZfsBusy();
            if (okBtn) okBtn.disabled = false;
            if (prevBtn) prevBtn.disabled = false;
        }
    }

    // -----------------------------------------------------------------------
    // Modal 7: Snapshots & Atomic Rollback
    // -----------------------------------------------------------------------

    async function openSnapshotsModal(preselectDataset) {
        if (!getInv()) {
            await ctx.loadStorageStatus({ quiet: true });
        }
        const zfs = getZfs() || {};
        const targets = [
            ...(zfs.zvols || []).map((z) => z.name),
            ...(zfs.datasets || []).map((d) => d.name),
        ];
        if (preselectDataset && !targets.includes(preselectDataset)) {
            targets.unshift(preselectDataset);
        }
        el("zfs-snap-dataset").replaceChildren(
            ...(targets.length ? targets : [""]).map((ds) => {
                const o = document.createElement("option");
                o.value = ds;
                o.textContent = ds || "(no datasets)";
                return o;
            })
        );
        if (preselectDataset) {
            el("zfs-snap-dataset").value = preselectDataset;
        } else if (zfs.config && zfs.config.master_dataset && targets.includes(zfs.config.master_dataset)) {
            el("zfs-snap-dataset").value = zfs.config.master_dataset;
        }
        el("zfs-snap-new-name").value = "";
        el("zfs-snap-rollback-r").checked = false;
        ctx.setValidationMessage(el("zfs-snap-msg"), "");
        renderSnapshotsTable();
        el("storage-zfs-snap-modal").hidden = false;
    }

    function renderSnapshotsTable() {
        const tbody = el("zfs-snap-tbody");
        const ds = el("zfs-snap-dataset").value;
        const zfs = getZfs() || {};
        const snaps = (zfs.snapshots || []).filter((s) => !ds || s.dataset === ds).slice().reverse();
        const canEdit = ctx.hasAdminAccess();
        if (!snaps.length) {
            const tr = document.createElement("tr");
            const td = document.createElement("td");
            td.colSpan = 5;
            td.className = "empty-cell";
            td.textContent = "No snapshots found for this volume.";
            tr.replaceChildren(td);
            tbody.replaceChildren(tr);
            return;
        }
        tbody.replaceChildren(
            ...snaps.map((sn) => {
                const tr = document.createElement("tr");
                const tdName = document.createElement("td");
                const code = document.createElement("code");
                code.textContent = `@${sn.snapshot}`;
                tdName.appendChild(code);
                tr.appendChild(tdName);

                const tdUsed = document.createElement("td");
                tdUsed.textContent = H.formatStorageSize(sn.used_bytes);
                tr.appendChild(tdUsed);

                const tdRef = document.createElement("td");
                tdRef.textContent = H.formatStorageSize(sn.refer_bytes);
                tr.appendChild(tdRef);

                const tdClones = document.createElement("td");
                const cl = sn.clones || [];
                tdClones.textContent = cl.length ? cl.join(", ") : "None";
                tr.appendChild(tdClones);

                const tdAct = document.createElement("td");
                tdAct.className = "col-actions";
                tdAct.appendChild(
                    ctx.createRowActions(
                        [
                            {
                                label: "Rollback",
                                variant: "warning",
                                disabled: !canEdit || ctx.state.busyAction,
                                onClick: () => confirmRollbackSnapshot(sn),
                            },
                        ],
                        [
                            {
                                label: "Destroy Snapshot",
                                variant: "danger",
                                disabled: !canEdit || ctx.state.busyAction || cl.length > 0,
                                onClick: () => runDestroySnapshot(sn.name),
                            },
                        ]
                    )
                );
                tr.appendChild(tdAct);
                return tr;
            })
        );
    }

    async function runCreateSnapshot() {
        if (ctx.state.busyAction) return;
        const btn = el("btn-zfs-snap-create");
        try {
            const ds = el("zfs-snap-dataset").value;
            const sn = H.validateZfsSnapshotName(el("zfs-snap-new-name").value);
            ctx.state.busyAction = true;
            if (btn) btn.disabled = true;
            const res = await ctx.runApi(
                ["storage-zfs-snapshot-create", "--dataset", ds, "--snapshot", sn],
                { requireAdmin: true }
            );
            el("zfs-snap-new-name").value = "";
            ctx.setValidationMessage(el("zfs-snap-msg"), res.message || `Created snapshot ${ds}@${sn}.`, "ok");
            await ctx.loadStorageStatus({ quiet: true });
            renderSnapshotsTable();
            await ctx.refreshStatus({ quiet: true });
        } catch (err) {
            ctx.setValidationMessage(el("zfs-snap-msg"), H.formatCockpitError(err), "error");
        } finally {
            clearZfsBusy();
            if (btn) btn.disabled = false;
        }
    }

    function confirmRollbackSnapshot(sn) {
        if (ctx.state.busyAction) return;
        const destroyLater = el("zfs-snap-rollback-r").checked;
        ctx.openConfirmModal(
            `Roll Back to @${sn.snapshot}?`,
            `Atomically revert '${sn.dataset}' to snapshot '@${sn.snapshot}'.\n\nAll writes made after this snapshot will be permanently discarded${destroyLater ? " (and intermediate newer snapshots will be destroyed)" : ""}.`,
            "Roll Back Now",
            async () => {
                if (ctx.state.busyAction) return;
                const args = ["storage-zfs-snapshot-rollback", "--dataset", sn.dataset, "--snapshot", sn.snapshot];
                if (destroyLater) args.push("--destroy-later-snaps");
                ctx.state.busyAction = true;
                try {
                    const res = await ctx.runApi(args, { requireAdmin: true });
                    ctx.setValidationMessage(el("zfs-snap-msg"), res.message || "Rollback complete.", "ok");
                    ctx.showToast(res.message || "Rollback complete.", "ok");
                    await ctx.loadStorageStatus({ quiet: true });
                    renderSnapshotsTable();
                    await ctx.refreshStatus({ quiet: true });
                } catch (err) {
                    ctx.setValidationMessage(el("zfs-snap-msg"), H.formatCockpitError(err), "error");
                } finally {
                    clearZfsBusy();
                }
            },
            true
        );
    }

    async function runDestroySnapshot(fullName) {
        if (ctx.state.busyAction) return;
        ctx.state.busyAction = true;
        try {
            const res = await ctx.runApi(["storage-zfs-snapshot-destroy", "--full-name", fullName], { requireAdmin: true });
            ctx.setValidationMessage(el("zfs-snap-msg"), res.message || `Destroyed ${fullName}.`, "ok");
            await ctx.loadStorageStatus({ quiet: true });
            renderSnapshotsTable();
            await ctx.refreshStatus({ quiet: true });
        } catch (err) {
            ctx.setValidationMessage(el("zfs-snap-msg"), H.formatCockpitError(err), "error");
        } finally {
            clearZfsBusy();
        }
    }

    async function runSnapshotGc() {
        if (ctx.state.busyAction) return;
        const btn = el("btn-zfs-snap-gc");
        const ds = el("zfs-snap-dataset").value;
        ctx.state.busyAction = true;
        if (btn) btn.disabled = true;
        try {
            const res = await ctx.runApi(["storage-zfs-snapshot-gc", "--dataset", ds], { requireAdmin: true });
            ctx.setValidationMessage(el("zfs-snap-msg"), res.message || "Snapshot GC complete.", "ok");
            await ctx.loadStorageStatus({ quiet: true });
            renderSnapshotsTable();
            await ctx.refreshStatus({ quiet: true });
        } catch (err) {
            ctx.setValidationMessage(el("zfs-snap-msg"), H.formatCockpitError(err), "error");
        } finally {
            clearZfsBusy();
            if (btn) btn.disabled = false;
        }
    }

    // -----------------------------------------------------------------------
    // Modal 8: Destroy ZFS Pool or Dataset/ZVOL
    // -----------------------------------------------------------------------

    function openDestroyModal(kind, name, isZvol) {
        zState.destroyTarget = { kind, name, isZvol };
        const isPool = kind === "pool";
        el("zfs-del-title").textContent = isPool ? `Destroy ZFS Pool: ${name}` : `Destroy ZFS ${isZvol ? "ZVOL" : "Dataset"}: ${name}`;
        el("zfs-del-summary").textContent = isPool
            ? `Permanently destroys pool '${name}' and all ZVOLs, datasets, and snapshots inside it.`
            : `Permanently destroys '${name}'.`;
        el("zfs-del-recursive-row").hidden = isPool;
        el("zfs-del-clear-labels-row").hidden = !isPool;
        el("zfs-del-unexport").checked = true;
        el("zfs-del-disconnect").checked = false;
        el("zfs-del-recursive").checked = false;
        el("zfs-del-clear-labels").checked = false;
        el("zfs-del-force").checked = false;
        el("zfs-del-expected").textContent = name;
        el("zfs-del-confirm").value = "";
        el("zfs-del-preview").hidden = true;
        ctx.setValidationMessage(el("zfs-del-msg"), "");
        syncDestroyState();
        el("storage-zfs-destroy-modal").hidden = false;
    }

    function syncDestroyState() {
        const expected = zState.destroyTarget ? zState.destroyTarget.name : "";
        el("btn-zfs-del-ok").disabled = !expected || String(el("zfs-del-confirm").value || "").trim() !== expected;
    }

    async function runDestroy(dryRun) {
        if (ctx.state.busyAction || !zState.destroyTarget) return;
        const okBtn = el("btn-zfs-del-ok");
        const prevBtn = el("btn-zfs-del-preview");
        const { kind, name } = zState.destroyTarget;
        const args =
            kind === "pool"
                ? ["storage-zfs-pool-destroy", "--pool", name]
                : ["storage-zfs-dataset-destroy", "--dataset", name];
        if (el("zfs-del-unexport").checked) args.push("--unexport-iscsi");
        if (el("zfs-del-disconnect").checked) args.push("--disconnect-clients");
        if (kind === "pool") {
            if (el("zfs-del-clear-labels").checked) args.push("--clear-labels");
            if (el("zfs-del-force").checked) args.push("--force");
        } else {
            if (el("zfs-del-recursive").checked) args.push("--recursive");
            if (el("zfs-del-force").checked) args.push("--force-configured");
        }
        if (dryRun) args.push("--dry-run");
        ctx.state.busyAction = true;
        if (okBtn) okBtn.disabled = true;
        if (prevBtn) prevBtn.disabled = true;
        try {
            const res = await ctx.runApi(args, { requireAdmin: !dryRun });
            if (dryRun) {
                el("zfs-del-preview").textContent = (res.commands || []).join("\n");
                el("zfs-del-preview").hidden = false;
                ctx.setValidationMessage(el("zfs-del-msg"), "Dry-run preview ready.", "ok");
            } else {
                el("storage-zfs-destroy-modal").hidden = true;
                ctx.showToast(res.message || `Destroyed '${name}'.`, "ok");
                await ctx.loadStorageStatus({ quiet: true, includeHealth: true });
                await ctx.refreshStatus({ quiet: true });
            }
        } catch (err) {
            ctx.setValidationMessage(el("zfs-del-msg"), H.formatCockpitError(err), "error");
        } finally {
            clearZfsBusy();
            syncDestroyState();
            if (prevBtn) prevBtn.disabled = false;
        }
    }

    function closeAllModals() {
        if (ctx && ctx.state && ctx.state.busyAction) {
            return false;
        }
        for (const id of [
            "storage-zfs-wizard-modal",
            "storage-zfs-pool-modal",
            "storage-zfs-pool-manage-modal",
            "storage-zfs-vol-modal",
            "storage-zfs-props-modal",
            "storage-zfs-clone-modal",
            "storage-zfs-snap-modal",
            "storage-zfs-destroy-modal",
        ]) {
            const m = el(id);
            if (m && !m.hidden) {
                m.hidden = true;
                return true;
            }
        }
        return false;
    }

    function bindEvents() {
        const on = (id, ev, fn) => {
            const node = el(id);
            if (node) node.addEventListener(ev, fn);
        };
        on("btn-zfs-open-wizard", "click", openWizardModal);
        on("btn-zfs-open-pool", "click", openPoolModal);
        on("btn-zfs-open-vol", "click", () => openVolModal(""));
        on("btn-zfs-open-snaps", "click", () => openSnapshotsModal(""));
        on("btn-master-zfs-snaps", "click", () => {
            const st = ctx.state.status || {};
            const mds = (st.zfs && st.zfs.master_dataset) || "";
            openSnapshotsModal(mds);
        });

        // Tuning card
        on("zfs-tune-vm-mb", "input", syncTuningWarnings);
        on("btn-zfs-tune-preview", "click", () => runZfsTuning(true));
        on("btn-zfs-tune-apply", "click", () => runZfsTuning(false));
        on("btn-zfs-tune-shrink-now", "click", () => runZfsDynamicArcNow("shrink-now"));
        on("btn-zfs-tune-restore-now", "click", () => runZfsDynamicArcNow("restore-now"));
        on("btn-zfs-flush-l2arc", "click", () => {
            const zfs = getZfs();
            const pools = (zfs && zfs.pools) || [];
            confirmFlushL2arc(pools.filter((p) => (p.cache_devices || []).length > 0));
        });

        // Wizard modal
        on("zfs-wiz-pool-mode", "change", syncWizardState);
        on("zfs-wiz-raid", "change", () => updateModalCapacity("wiz"));
        on("zfs-wiz-custom-toggle", "change", (ev) => setCustomMode("wiz", ev.target.checked));
        on("btn-zfs-wiz-custom-add", "click", () => addCustomBuilderGroup("wiz"));
        on("btn-zfs-wiz-custom-autogroup", "click", () => autoGroupCustomBuilder("wiz"));
        on("btn-zfs-wiz-preview", "click", () => runWizard(true));
        on("btn-zfs-wiz-ok", "click", () => runWizard(false));
        on("btn-zfs-wiz-cancel", "click", () => { el("storage-zfs-wizard-modal").hidden = true; });

        // Pool create modal
        on("zfs-pool-raid", "change", () => updateModalCapacity("pool"));
        on("zfs-pool-custom-toggle", "change", (ev) => setCustomMode("pool", ev.target.checked));
        on("btn-zfs-pool-custom-add", "click", () => addCustomBuilderGroup("pool"));
        on("btn-zfs-pool-custom-autogroup", "click", () => autoGroupCustomBuilder("pool"));
        on("btn-zfs-pool-preview", "click", () => runPoolCreate(true));
        on("btn-zfs-pool-ok", "click", () => runPoolCreate(false));
        on("btn-zfs-pool-cancel", "click", () => { el("storage-zfs-pool-modal").hidden = true; });

        // Pool manage modal
        on("zfs-pm-action", "change", syncPoolManageState);
        on("btn-zfs-pm-preview", "click", () => runPoolManage(true));
        on("btn-zfs-pm-ok", "click", () => runPoolManage(false));
        on("btn-zfs-pm-cancel", "click", () => { el("storage-zfs-pool-manage-modal").hidden = true; });

        // Vol / Dataset create modal
        on("zfs-vol-kind", "change", syncVolModalState);
        on("zfs-vol-fs", "change", syncVolModalState);
        on("btn-zfs-vol-preview", "click", () => runVolCreate(true));
        on("btn-zfs-vol-ok", "click", () => runVolCreate(false));
        on("btn-zfs-vol-cancel", "click", () => { el("storage-zfs-vol-modal").hidden = true; });

        // Props tune modal
        on("btn-zfs-props-preview", "click", () => runSetProps(true));
        on("btn-zfs-props-ok", "click", () => runSetProps(false));
        on("btn-zfs-props-cancel", "click", () => { el("storage-zfs-props-modal").hidden = true; });

        // Clone modal
        on("zfs-cl-name", "input", syncCloneAutoFields);
        on("zfs-cl-iqn", "input", () => { zState.cloneCustomIqn = true; });
        on("zfs-cl-bs", "input", () => { zState.cloneCustomBs = true; });
        on("zfs-cl-serve", "change", () => { el("zfs-cl-iscsi-fields").hidden = !el("zfs-cl-serve").checked; });
        on("zfs-cl-acl", "change", () => { el("zfs-cl-inits-row").hidden = el("zfs-cl-acl").value !== "static"; });
        on("btn-zfs-cl-preview", "click", () => runCloneCreate(true));
        on("btn-zfs-cl-ok", "click", () => runCloneCreate(false));
        on("btn-zfs-cl-cancel", "click", () => { el("storage-zfs-clone-modal").hidden = true; });

        // Snapshots modal
        on("zfs-snap-dataset", "change", renderSnapshotsTable);
        on("btn-zfs-snap-create", "click", runCreateSnapshot);
        on("btn-zfs-snap-gc", "click", runSnapshotGc);
        on("btn-zfs-snap-close", "click", () => { el("storage-zfs-snap-modal").hidden = true; });

        // Destroy modal
        on("zfs-del-confirm", "input", syncDestroyState);
        on("btn-zfs-del-preview", "click", () => runDestroy(true));
        on("btn-zfs-del-ok", "click", () => runDestroy(false));
        on("btn-zfs-del-cancel", "click", () => { el("storage-zfs-destroy-modal").hidden = true; });

        // Backdrop click dismiss
        for (const id of [
            "storage-zfs-wizard-modal",
            "storage-zfs-pool-modal",
            "storage-zfs-pool-manage-modal",
            "storage-zfs-vol-modal",
            "storage-zfs-props-modal",
            "storage-zfs-clone-modal",
            "storage-zfs-snap-modal",
            "storage-zfs-destroy-modal",
        ]) {
            const modal = el(id);
            if (modal) {
                modal.addEventListener("click", (ev) => {
                    if (ev.target === modal && !(ctx && ctx.state && ctx.state.busyAction)) {
                        modal.hidden = true;
                    }
                });
            }
        }
    }

    window.NasZfsUi = {
        init(bridge) {
            ctx = bridge;
            bindEvents();
        },
        renderZfsStorage,
        openWizardModal,
        openPoolModal,
        openVolModal,
        openSnapshotsModal,
        openCloneModal,
        closeAllModals,
    };
}());
