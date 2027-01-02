/* global NasUpdaterHelpers */
(function () {
    "use strict";

    const H = window.NasUpdaterHelpers;
    let ctx = null;

    const IO_HISTORY_MAX = 60;
    const TASK_SPARK_MAX = 40;
    const DONUT_CIRCUMFERENCE = 2 * Math.PI * 46; // r=46 in viewBox 120x120

    const dState = {
        ioMode: "bw", // "bw" | "iops"
        ioHistory: [],
        ioHoverIdx: -1,
        tourOpen: false,
        tourAutoEvaluated: false,
        tourStep: 1,
        tourRunning: false,
        tourSelectedDevices: [],
        tourSsdDevice: "",
        tourBackend: "zfs",
        tourBackendUserChosen: false,
        tourRaidUserChosen: false,
        tourLastDiskSignature: "",
        tourMasterIqn: "",
        tourCreatedIqns: [],
        tourLastPoolSummary: "",
        taskSparkHistory: [],
        taskSparkJobId: "",
        cloneIoSample: null,
    };

    function el(id) {
        return document.getElementById(id);
    }

    function cssVar(name, fallback) {
        try {
            const val = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
            return val || fallback;
        } catch (_err) {
            return fallback;
        }
    }

    function getStatus() {
        return (ctx && ctx.state && ctx.state.status) || null;
    }

    function getInv() {
        return (ctx && ctx.state && ctx.state.storageData) || null;
    }

    function getHealth() {
        return (ctx && ctx.state && ctx.state.storageHealthData) || null;
    }

    // -----------------------------------------------------------------------
    // Dashboard Rendering: Setup Banner, Storage Donut, Cache, Health, Task, Clones
    // -----------------------------------------------------------------------

    function renderSetupBanner(st, inv) {
        const banner = el("dash-setup-banner");
        if (!banner) {
            return;
        }
        const readiness = H.computeSetupReadiness(st, inv);
        banner.classList.toggle("is-ready", readiness.configured);

        const titleEl = el("dash-setup-title");
        const pillEl = el("dash-setup-pill");
        const sumEl = el("dash-setup-summary");
        const progEl = el("dash-setup-progress");
        const pillsEl = el("dash-setup-step-pills");
        const openBtn = el("btn-dash-open-tour");

        if (titleEl) {
            titleEl.textContent = readiness.configured
                ? "NAS Setup Ready"
                : "Welcome! Set Up Your Gaming NAS";
        }
        if (pillEl) {
            ctx.setPill(
                pillEl,
                readiness.configured
                    ? `Ready (${readiness.doneCount}/${readiness.totalCount})`
                    : `${readiness.requiredDone}/${readiness.requiredTotal} Core Steps`,
                readiness.configured ? "ok" : "warn"
            );
        }
        if (sumEl) {
            sumEl.textContent = readiness.configured
                ? `Active backend: ${readiness.backend === "zfs" ? "OpenZFS" : "LVM Thin Pool"}. Everything is configured for installing games and serving PC clones.`
                : "Follow the hands-on guided tour to pick disks, choose OpenZFS or LVM, build the master game volume, and start serving iSCSI clones.";
        }
        if (progEl) {
            progEl.value = readiness.percent;
        }
        if (pillsEl) {
            pillsEl.replaceChildren(
                ...readiness.steps.map((step) => {
                    const p = ctx.createPill(
                        `${step.done ? "✓" : step.required ? "•" : "○"} ${step.label}`,
                        step.done ? "ok" : step.required ? "warn" : "neutral"
                    );
                    p.dataset.tip = `${step.label}\n\n${step.detail}`;
                    return p;
                })
            );
        }
        if (openBtn) {
            openBtn.textContent = dState.tourOpen
                ? "Hide Setup Tour"
                : readiness.configured
                  ? "Re-run Setup Tour"
                  : "Start Guided Setup Tour";
            openBtn.className = readiness.configured ? "btn btn-sm btn-secondary" : "btn btn-primary";
        }

        // Auto-open the guided setup tour once on fresh/unconfigured NAS hosts
        if (!dState.tourAutoEvaluated && st && st.master) {
            dState.tourAutoEvaluated = true;
            if (!readiness.configured && !st.master.exists) {
                openTour(1);
            }
        }
    }

    function renderStorageDonutAndCache(st, inv, healthData) {
        const backend = H.normalizeStorageBackend(
            (inv && inv.paths && inv.paths.storage_backend) || (st && st.storage_backend) || "lvm"
        );
        const isZfs = backend === "zfs";
        const tp = (st && st.thinpool) || {};

        const backendBadge = el("dash-backend-badge");
        if (backendBadge) {
            ctx.setPill(backendBadge, isZfs ? "OpenZFS" : "LVM Thin", "info");
        }

        const pctNum = typeof tp.data_percent === "number" ? Math.max(0, Math.min(100, tp.data_percent)) : null;
        const limitPct = Number(tp.max_data_pct) || (isZfs ? 85 : 95);

        const arcEl = el("dash-pool-donut-arc");
        const pctEl = el("dash-pool-donut-pct");
        const subEl = el("dash-pool-donut-sub");
        if (arcEl) {
            const offset =
                pctNum === null
                    ? DONUT_CIRCUMFERENCE
                    : DONUT_CIRCUMFERENCE * (1 - pctNum / 100);
            arcEl.setAttribute("stroke-dasharray", DONUT_CIRCUMFERENCE.toFixed(2));
            arcEl.setAttribute("stroke-dashoffset", offset.toFixed(2));
            const cls =
                pctNum === null
                    ? "is-ok"
                    : pctNum >= limitPct
                      ? "is-danger"
                      : pctNum >= limitPct - 10
                        ? "is-warn"
                        : "is-ok";
            arcEl.setAttribute("class", `dash-donut-arc ${cls}`);
        }
        if (pctEl) {
            pctEl.textContent = pctNum === null ? "-" : `${pctNum.toFixed(0)}%`;
        }
        if (subEl) {
            subEl.textContent = tp.exists ? "used" : "not set";
        }

        const poolNameEl = el("dash-pool-name");
        const usedEl = el("dash-pool-used-text");
        const freeEl = el("dash-pool-free-text");
        const limitEl = el("dash-pool-limit-text");
        if (poolNameEl) {
            poolNameEl.textContent = tp.exists ? (isZfs ? tp.lv : `${tp.vg}/${tp.lv}`) : "Not configured";
        }
        if (usedEl) {
            if (isZfs && tp.size_bytes > 0) {
                usedEl.textContent = `${H.formatStorageSize(tp.alloc_bytes)} / ${H.formatStorageSize(tp.size_bytes)}`;
            } else if (pctNum !== null) {
                usedEl.textContent = `${pctNum.toFixed(1)}% allocated`;
            } else {
                usedEl.textContent = "-";
            }
        }
        if (freeEl) {
            if (isZfs && tp.size_bytes > 0) {
                freeEl.textContent = H.formatStorageSize(tp.free_bytes);
            } else if (inv && Array.isArray(inv.vgs)) {
                const vgObj = inv.vgs.find((v) => v.vg_name === tp.vg);
                freeEl.textContent = vgObj ? H.formatStorageSize(vgObj.vg_free_bytes) : "-";
            } else {
                freeEl.textContent = "-";
            }
        }
        if (limitEl) {
            limitEl.textContent = `Safety stop at ${limitPct}%`;
        }

        // Cache gauges
        const titleEl = el("dash-cache-title");
        const lbl1 = el("dash-cache-label-1");
        const val1 = el("dash-cache-val-1");
        const bar1 = el("dash-cache-bar-1");
        const lbl2 = el("dash-cache-label-2");
        const val2 = el("dash-cache-val-2");
        const bar2 = el("dash-cache-bar-2");
        const detailEl = el("dash-cache-detail");
        const l2Wrap = el("dash-cache-l2-wrap");
        const lbl3 = el("dash-cache-label-3");
        const val3 = el("dash-cache-val-3");
        const bar3 = el("dash-cache-bar-3");
        const lbl4 = el("dash-cache-label-4");
        const val4 = el("dash-cache-val-4");
        const bar4 = el("dash-cache-bar-4");
        const l2DetailEl = el("dash-cache-l2-detail");

        if (isZfs) {
            const zfsArc = (st && st.zfs && st.zfs.arc_stats) || (inv && inv.zfs && inv.zfs.arc_stats) || {};
            if (titleEl) titleEl.textContent = "OpenZFS ARC & L2ARC Cache";
            const hitPct = typeof zfsArc.hit_ratio_percent === "number" ? zfsArc.hit_ratio_percent : null;
            const arcPct =
                zfsArc.c_max_bytes > 0
                    ? Math.min(100, (Number(zfsArc.size_bytes || 0) / Number(zfsArc.c_max_bytes)) * 100)
                    : 0;
            if (lbl1) lbl1.textContent = "L1 ARC Hit Rate";
            if (val1) val1.textContent = hitPct === null ? "-" : `${hitPct.toFixed(1)}%`;
            if (bar1) bar1.value = hitPct === null ? 0 : hitPct;

            if (lbl2) lbl2.textContent = "L1 ARC RAM";
            if (val2) {
                val2.textContent = zfsArc.available
                    ? `${H.formatBytes(zfsArc.size_bytes || 0)} / ${H.formatBytes(zfsArc.c_max_bytes || 0)}`
                    : "Unavailable";
            }
            if (bar2) bar2.value = arcPct;

            const l2Present = Boolean(zfsArc.l2_present);
            const l2HitPct = typeof zfsArc.l2_hit_ratio_percent === "number" ? zfsArc.l2_hit_ratio_percent : null;
            if (l2Wrap) l2Wrap.hidden = false;
            if (lbl3) lbl3.textContent = "L2ARC Hit Rate";
            if (val3) {
                if (!zfsArc.available) val3.textContent = "-";
                else if (!l2Present) val3.textContent = "Not attached";
                else val3.textContent = l2HitPct === null ? "Warming" : `${l2HitPct.toFixed(1)}%`;
            }
            if (bar3) bar3.value = l2Present && l2HitPct !== null ? l2HitPct : 0;
            if (lbl4) lbl4.textContent = "L2ARC SSD";
            if (val4) {
                if (!zfsArc.available) val4.textContent = "Unavailable";
                else if (!l2Present) val4.textContent = "Not attached";
                else val4.textContent = H.formatBytes(zfsArc.l2_size_bytes || 0);
            }
            if (bar4) bar4.value = l2Present ? 100 : 0;
            if (l2DetailEl) {
                if (!zfsArc.available) {
                    l2DetailEl.textContent = "Waiting for OpenZFS L2ARC statistics.";
                } else if (!l2Present) {
                    l2DetailEl.textContent = "No L2ARC SSD attached. Optional persistent read cache for large game files (Storage → ZFS Pool Manage).";
                } else {
                    const l2Parts = [];
                    l2Parts.push(`Allocated ${H.formatBytes(zfsArc.l2_asize_bytes || 0)}`);
                    if (zfsArc.l2_hdr_size_bytes) {
                        l2Parts.push(`header ${H.formatBytes(zfsArc.l2_hdr_size_bytes)}`);
                    }
                    if (zfsArc.l2_read_bytes || zfsArc.l2_write_bytes) {
                        l2Parts.push(`read ${H.formatBytes(zfsArc.l2_read_bytes || 0)} · written ${H.formatBytes(zfsArc.l2_write_bytes || 0)}`);
                    }
                    l2DetailEl.textContent = l2Parts.join(" · ");
                }
            }

            if (detailEl) {
                if (zfsArc.available && zfsArc.l2_present) {
                    const l2Hit =
                        l2HitPct === null ? "warming" : `${l2HitPct.toFixed(1)}% hit`;
                    detailEl.textContent = `L1 RAM ARC + L2ARC SSD active across all PC clones (${H.formatBytes(zfsArc.l2_size_bytes || 0)}, ${l2Hit}).`;
                } else {
                    detailEl.textContent = zfsArc.available
                        ? "L1 RAM ARC active across all PC clones (no L2ARC SSD attached)."
                        : "Waiting for OpenZFS ARC statistics.";
                }
            }
        } else {
            if (l2Wrap) l2Wrap.hidden = true;
            if (titleEl) titleEl.textContent = "Thin Pool Metadata & SSD Cache";
            const metaPct = typeof tp.metadata_percent === "number" ? tp.metadata_percent : null;
            if (lbl1) lbl1.textContent = "Thin Metadata";
            if (val1) val1.textContent = metaPct === null ? "-" : `${metaPct.toFixed(1)}%`;
            if (bar1) bar1.value = metaPct === null ? 0 : metaPct;

            const lvs = (inv && Array.isArray(inv.lvs)) ? inv.lvs : [];
            const cachedLv = lvs.find((l) => l.cached || l.pool_cached);
            const rHit = cachedLv && typeof cachedLv.cache_read_hit_percent === "number"
                ? cachedLv.cache_read_hit_percent
                : null;
            if (lbl2) lbl2.textContent = "SSD Cache Read Hit";
            if (val2) val2.textContent = rHit === null ? (cachedLv ? "Active" : "None") : `${rHit.toFixed(1)}%`;
            if (bar2) bar2.value = rHit === null ? 0 : rHit;
            if (detailEl) {
                if (cachedLv) {
                    const wHit = typeof cachedLv.cache_write_hit_percent === "number"
                        ? ` · Write hit ${cachedLv.cache_write_hit_percent.toFixed(0)}%`
                        : "";
                    detailEl.textContent = `${cachedLv.vg_name}/${cachedLv.lv_name} (${cachedLv.cache_mode || "dm-cache"}${wHit})`;
                } else {
                    detailEl.textContent = "No LVM SSD cache attached. Optional: attach an SSD in Storage.";
                }
            }
        }

        // Health strip
        const raidPill = el("dash-raid-health-pill");
        const smartSum = el("dash-smart-summary");
        if (healthData) {
            const filtered = H.filterRaidHealthForBackend(healthData.raid_arrays || [], backend, false);
            const visibleRaids = filtered.visible;
            let status = "none";
            let label = isZfs ? "No ZFS Pool" : "No RAID";
            if (visibleRaids.length > 0) {
                if (visibleRaids.some((r) => ["degraded", "failed", "inactive"].includes(r.health_status))) {
                    status = "degraded";
                    label = "Degraded";
                } else if (visibleRaids.some((r) => ["rebuilding", "warning"].includes(r.health_status))) {
                    status = "warning";
                    label = "Attention";
                } else {
                    status = "healthy";
                    label = isZfs ? "Pool Healthy" : "RAID Healthy";
                }
            }
            if (raidPill) {
                ctx.setPill(raidPill, label, H.classifyRaidHealthPillVariant(status));
            }
            if (smartSum) {
                const disks = Array.isArray(healthData.disk_health) ? healthData.disk_health : [];
                const bad = disks.filter((d) => ["failing", "warning"].includes(d.health_status)).length;
                const temps = disks
                    .map((d) => Number(d.temperature_c))
                    .filter((t) => Number.isFinite(t) && t > 0);
                const maxTemp = temps.length ? `${Math.max(...temps)}°C max` : "";
                if (bad > 0) {
                    smartSum.textContent = `${bad} disk warning(s)${maxTemp ? ` · ${maxTemp}` : ""}`;
                } else if (disks.length > 0) {
                    smartSum.textContent = `${disks.length} disks OK${maxTemp ? ` · ${maxTemp}` : ""}`;
                } else {
                    smartSum.textContent = "SMART pending";
                }
            }
        } else if (raidPill) {
            ctx.setPill(raidPill, "Checking...", "neutral");
        }
    }

    function extractNumericTaskRateBps(jobProg, jobModel) {
        if (jobProg && typeof jobProg === "object") {
            const netRx = Number(jobProg.net_rx_bps) || 0;
            const netTx = Number(jobProg.net_tx_bps) || 0;
            const diskR = Number(jobProg.disk_read_bps) || 0;
            const diskW = Number(jobProg.disk_write_bps) || 0;
            const combined = Math.max(netRx + netTx, diskR + diskW);
            if (Number.isFinite(combined) && combined > 0) {
                return combined;
            }
            const cands = [
                jobProg.rate_bps,
                jobProg.bytes_per_sec,
                jobProg.download_bps,
                jobProg.io_read_bps,
                jobProg.io_write_bps,
            ];
            for (const c of cands) {
                const n = Number(c);
                if (Number.isFinite(n) && n > 0) {
                    return n;
                }
            }
        }
        if (jobModel && jobModel.ioText) {
            const m = String(jobModel.ioText).match(/([\d.]+)\s*(KiB|MiB|GiB|KB|MB|GB|B)\/s/i);
            if (m) {
                const val = Number(m[1]);
                const u = m[2].toLowerCase();
                const mult =
                    u === "gib" || u === "gb" ? 1024 * 1024 * 1024
                    : u === "mib" || u === "mb" ? 1024 * 1024
                    : u === "kib" || u === "kb" ? 1024
                    : 1;
                if (Number.isFinite(val) && val > 0) {
                    return val * mult;
                }
            }
        }
        return 0;
    }

    function drawTaskSparkline() {
        const canvas = el("dash-task-sparkline");
        const wrap = el("dash-task-sparkline-wrap");
        if (!canvas || !wrap) {
            return;
        }
        const pts = dState.taskSparkHistory;
        const hasSignal = pts.some((v) => v > 0);
        wrap.hidden = !hasSignal;
        if (!hasSignal) {
            return;
        }
        const dpr = window.devicePixelRatio || 1;
        const rect = canvas.getBoundingClientRect();
        const w = Math.max(200, Math.floor(rect.width || 420));
        const h = Math.max(48, Math.floor(rect.height || 54));
        if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
            canvas.width = Math.round(w * dpr);
            canvas.height = Math.round(h * dpr);
        }
        const g = canvas.getContext("2d");
        if (!g) {
            return;
        }
        g.save();
        g.scale(dpr, dpr);
        g.clearRect(0, 0, w, h);

        const maxVal = Math.max(1024, ...pts) * 1.15;
        const padX = 6;
        const padY = 6;
        const plotW = w - padX * 2;
        const plotH = h - padY * 2;
        const accent = cssVar("--accent", "#0969da");
        const count = pts.length;
        const xFor = (idx) => {
            const offset = TASK_SPARK_MAX - count + idx;
            return padX + (offset / (TASK_SPARK_MAX - 1)) * plotW;
        };
        const yFor = (val) => padY + plotH - Math.min(1, Math.max(0, val / maxVal)) * plotH;

        if (count === 1) {
            const px = xFor(0);
            const py = yFor(pts[0]);
            g.fillStyle = accent;
            g.beginPath();
            g.arc(px, py, 3.5, 0, Math.PI * 2);
            g.fill();
            g.restore();
            return;
        }

        g.beginPath();
        for (let i = 0; i < count; i += 1) {
            const x = xFor(i);
            const y = yFor(pts[i]);
            if (i === 0) g.moveTo(x, y);
            else g.lineTo(x, y);
        }
        g.strokeStyle = accent;
        g.lineWidth = 2;
        g.stroke();

        g.lineTo(xFor(count - 1), padY + plotH);
        g.lineTo(xFor(0), padY + plotH);
        g.closePath();
        g.fillStyle = accent;
        g.globalAlpha = 0.14;
        g.fill();
        g.restore();
    }

    function renderCurrentTaskCard(st) {
        const canEdit = ctx.hasAdminAccess();
        const job = (st && st.active_job) || {};
        const lock = (st && st.lock) || {};
        const running = Boolean(job.running || lock.busy);

        const statusPill = el("dash-task-status-pill");
        const activeBox = el("dash-task-active");
        const idleBox = el("dash-task-idle");

        if (running) {
            const jobModel = H.buildJobProgressModel(job, st.job_progress);
            if (statusPill) {
                ctx.setPill(statusPill, jobModel.cancelling ? "Cancelling" : "Running", jobModel.cancelling ? "warn" : "info");
            }
            if (activeBox) activeBox.hidden = false;
            if (idleBox) idleBox.hidden = true;

            const titleEl = el("dash-task-title");
            const detailEl = el("dash-task-detail");
            const ioEl = el("dash-task-io");
            const cancelBtn = el("btn-dash-task-cancel");

            if (titleEl) titleEl.textContent = jobModel.title || "Running NAS Task";
            const parts = [];
            if (job.unit) parts.push(job.unit);
            if (jobModel.elapsedText) parts.push(`elapsed ${jobModel.elapsedText}`);
            if (jobModel.metaText) parts.push(jobModel.metaText);
            if (detailEl) detailEl.textContent = parts.join(" · ") || "Working...";

            ctx.applyJobProgressBar(el("dash-task-progress"), el("dash-task-pct"), jobModel);
            if (ioEl) {
                ioEl.textContent = jobModel.ioText || "";
                ioEl.hidden = !jobModel.ioText;
            }
            if (cancelBtn) {
                cancelBtn.disabled = !canEdit || !jobModel.cancellable || ctx.state.cancelInFlight;
                cancelBtn.textContent = (jobModel.cancelling || ctx.state.cancelInFlight) ? "Cancelling..." : "Cancel";
            }

            // Track live speed sparkline
            const jid = `${job.unit || ""}:${job.pid || ""}:${job.started_iso || ""}`;
            if (dState.taskSparkJobId !== jid) {
                dState.taskSparkJobId = jid;
                dState.taskSparkHistory = [];
            }
            const rateBps = extractNumericTaskRateBps(st.job_progress, jobModel);
            dState.taskSparkHistory.push(rateBps);
            if (dState.taskSparkHistory.length > TASK_SPARK_MAX) {
                dState.taskSparkHistory.shift();
            }
            drawTaskSparkline();
        } else {
            if (statusPill) ctx.setPill(statusPill, "Idle", "ok");
            if (activeBox) activeBox.hidden = true;
            if (idleBox) idleBox.hidden = false;
            dState.taskSparkJobId = "";
            dState.taskSparkHistory = [];

            const lastEl = el("dash-task-last-run");
            if (lastEl) {
                const last = st && st.last_job_progress;
                if (last && (last.target_name || last.action || last.message || last.label)) {
                    const who = last.target_name || last.label || last.action || "Task";
                    const stRaw = last.state || last.status || "";
                    const stStr = stRaw ? ` (${stRaw})` : "";
                    const rawTs = last.finished_at || last.updated_at || last.updated_epoch_ms;
                    const tsMs = typeof rawTs === "number" && Number.isFinite(rawTs)
                        ? (rawTs < 1e12 ? rawTs * 1000 : rawTs)
                        : null;
                    const when = tsMs
                        ? ` · ${H.formatRelativeTime(tsMs, st.generated_at_epoch_ms || Date.now())}`
                        : "";
                    lastEl.textContent = `Last task: ${who}${stStr}${last.message ? ` — ${last.message}` : ""}${when}`;
                } else {
                    lastEl.textContent = "No task running. Master game drive is free for updates, installs, or clone refreshes.";
                }
            }
            const busy = ctx.state.busyAction || running;
            const uBtn = el("btn-dash-update-now");
            const rBtn = el("btn-dash-refresh-clones");
            if (uBtn) uBtn.disabled = !canEdit || busy;
            if (rBtn) rBtn.disabled = !canEdit || busy;
        }

        // Queue preview
        const qWrap = el("dash-task-queue-wrap");
        const qSum = el("dash-task-queue-summary");
        const qList = el("dash-task-queue-list");
        const qModel = H.buildInstallQueueModel(st && st.install_queue);
        if (qWrap && qList) {
            const items = [
                ...(qModel.runningItem ? [qModel.runningItem] : []),
                ...qModel.pendingItems,
            ];
            qWrap.hidden = items.length === 0;
            if (qSum) {
                qSum.textContent = `${qModel.pendingCount} pending${qModel.runningItem ? " · 1 running" : ""}`;
            }
            if (items.length > 0) {
                qList.replaceChildren(
                    ...items.slice(0, 5).map((item) => {
                        const li = document.createElement("li");
                        li.className = `install-queue-item is-${item.status}`;
                        const main = document.createElement("div");
                        main.className = "install-queue-item-main";
                        main.appendChild(
                            ctx.createPill(
                                item.status === "running" ? "Running" : `#${item.position || "?"}`,
                                "info"
                            )
                        );
                        const strong = document.createElement("strong");
                        strong.textContent = item.target_name || item.target_id || item.id;
                        main.appendChild(strong);
                        li.appendChild(main);
                        return li;
                    })
                );
            }
        }
    }

    function renderMasterClonesAndAutomation(st) {
        const m = (st && st.master) || {};
        const clones = Array.isArray(st && st.clones) ? st.clones : [];
        const changeStates = (st && st.clone_changes && Array.isArray(st.clone_changes.clones))
            ? st.clone_changes.clones
            : [];
        const heldSet = new Set(
            changeStates.filter((c) => c && c.held).map((c) => c.clone)
        );
        const canEdit = ctx.hasAdminAccess();
        const busy = ctx.state.busyAction || ctx.isJobRunning();

        const qPill = el("dash-master-quiescent-pill");
        if (qPill) {
            ctx.setPill(
                qPill,
                !m.exists ? "Missing" : m.quiescent ? "QUIESCENT" : "BUSY",
                !m.exists ? "warn" : m.quiescent ? "ok" : "warn"
            );
        }
        const volEl = el("dash-master-vol");
        if (volEl) volEl.textContent = m.vg && m.lv ? `${m.vg}/${m.lv}` : "-";

        const mntPill = el("dash-master-mount-pill");
        if (mntPill) {
            ctx.setPill(mntPill, m.host_mounted ? "Mount: ON" : "Mount: OFF", m.host_mounted ? "warn" : "neutral");
        }
        const iscsi = m.iscsi || {};
        const iscsiPill = el("dash-master-iscsi-pill");
        if (iscsiPill) {
            ctx.setPill(
                iscsiPill,
                iscsi.exposed ? "iSCSI: Exposed" : iscsi.has_saved_backup ? "iSCSI: Standby" : "iSCSI: Unset",
                iscsi.exposed ? "info" : iscsi.has_saved_backup ? "ok" : "neutral"
            );
        }

        // Stacked PC Clones status bar
        let activeCnt = 0;
        let idleCnt = 0;
        let heldCnt = 0;
        let missingCnt = 0;
        for (const c of clones) {
            if (!c.lv_exists) {
                missingCnt += 1;
            } else if (c.state === "ACTIVE" || (c.active_sessions && c.active_sessions.length > 0)) {
                activeCnt += 1;
            } else if (heldSet.has(c.clone_lv)) {
                heldCnt += 1;
            } else {
                idleCnt += 1;
            }
        }
        const total = Math.max(1, clones.length);
        const barEl = el("dash-clones-bar");
        const legEl = el("dash-clones-legend");
        const segments = [
            { cls: "seg-active", label: "Active", count: activeCnt, color: "var(--accent)" },
            { cls: "seg-idle", label: "Idle", count: idleCnt, color: "var(--ok-fg)" },
            { cls: "seg-held", label: "Held", count: heldCnt, color: "var(--warn-accent)" },
            { cls: "seg-missing", label: "Missing", count: missingCnt, color: "var(--danger-fg)" },
        ];
        if (barEl) {
            if (!clones.length) {
                barEl.replaceChildren();
            } else {
                barEl.replaceChildren(
                    ...segments
                        .filter((s) => s.count > 0)
                        .map((s) => {
                            const div = document.createElement("div");
                            div.className = `dash-stacked-seg ${s.cls}`;
                            div.style.width = `${(s.count / total) * 100}%`;
                            div.title = `${s.label}: ${s.count}`;
                            return div;
                        })
                );
            }
        }
        if (legEl) {
            if (!clones.length) {
                const span = document.createElement("span");
                span.className = "helper-text";
                span.textContent = "No PC clones configured yet. Use the Setup Tour or Clones tab to create clones.";
                legEl.replaceChildren(span);
            } else {
                legEl.replaceChildren(
                    ...segments.map((s) => {
                        const item = document.createElement("span");
                        item.className = "dash-legend-item";
                        const sw = document.createElement("span");
                        sw.className = "dash-legend-swatch";
                        sw.style.background = s.color;
                        const txt = document.createElement("span");
                        txt.textContent = `${s.label}: ${s.count}`;
                        item.append(sw, txt);
                        return item;
                    })
                );
            }
        }

        // iSCSI serving summary (separate from PC clone existence)
        const existingClones = clones.filter((c) => c && c.lv_exists);
        const servedClones = existingClones.filter((c) => H.isCloneServed(c));
        const unservedClones = existingClones.filter(
            (c) => !H.isCloneServed(c) && Boolean(c.serving_known)
        );
        const unknownServing = existingClones.filter(
            (c) => !H.isCloneServed(c) && !c.serving_known
        );

        const cCountPill = el("dash-clones-pill");
        if (cCountPill) {
            ctx.setPill(
                cCountPill,
                clones.length ? `${clones.length} clone${clones.length === 1 ? "" : "s"}` : "None",
                clones.length ? (existingClones.length === clones.length ? "ok" : "warn") : "neutral"
            );
        }

        const servingPill = el("dash-iscsi-pill");
        if (servingPill) {
            if (!clones.length) {
                ctx.setPill(servingPill, "No clones", "neutral");
            } else if (existingClones.length === 0) {
                ctx.setPill(servingPill, "No clone volumes", "warn");
            } else if (unservedClones.length > 0) {
                ctx.setPill(
                    servingPill,
                    `${unservedClones.length} not served`,
                    "warn"
                );
            } else if (unknownServing.length > 0) {
                ctx.setPill(servingPill, `Check ${unknownServing.length}`, "neutral");
            } else {
                ctx.setPill(servingPill, "All served", "ok");
            }
        }

        const iscsiDetail = el("dash-iscsi-detail");
        if (iscsiDetail) {
            if (!clones.length) {
                iscsiDetail.textContent =
                    "No PC clones yet. Create a clone first, then serve it over iSCSI.";
            } else if (!existingClones.length) {
                iscsiDetail.textContent =
                    "No clone volumes exist yet. Create the PC clones before iSCSI serving.";
            } else {
                let text = `${servedClones.length}/${existingClones.length} existing clone${
                    existingClones.length === 1 ? "" : "s"
                } served over iSCSI`;
                if (unknownServing.length > 0) {
                    text += ` · ${unknownServing.length} status unavailable (read-only Cockpit)`;
                }
                if (unservedClones.length > 0) {
                    text += " · click a clone below to serve it";
                }
                iscsiDetail.textContent = text;
            }
        }

        const missingList = el("dash-iscsi-missing-list");
        if (missingList) {
            const items = unservedClones.map((c) => {
                const btn = document.createElement("button");
                btn.type = "button";
                btn.className = "dash-iscsi-missing-item";
                btn.dataset.cloneLv = c.clone_lv;
                btn.dataset.tip = `Missing iSCSI Serving\n\n${c.clone_lv} exists but is not exposed over iSCSI. Click to open the Clones tab and serve it (you can set its initiator IQN there).`;
                btn.textContent = `${c.clone_lv} — not served`;
                return btn;
            });
            if (!items.length && unknownServing.length > 0) {
                const span = document.createElement("span");
                span.className = "helper-text";
                span.textContent = `${unknownServing.length} clone(s) could not be inspected; open the Clones tab to check.`;
                items.push(span);
            }
            missingList.replaceChildren(...items);
        }

        const rIdleBtn = el("btn-dash-refresh-idle");
        if (rIdleBtn) {
            rIdleBtn.disabled = !canEdit || busy || idleCnt === 0;
        }

        // Watcher, Next Scheduled Update & AI
        const units = (st && st.units) || {};
        const watcherUnit = units["nas-clone-watcher.service"] || {};
        const wPill = el("dash-watcher-pill");
        const wDelay = el("dash-watcher-delay");
        if (wPill) {
            ctx.setPill(
                wPill,
                !watcherUnit.installed ? "Not Installed" : watcherUnit.running ? "Running" : "Stopped",
                !watcherUnit.installed ? "neutral" : watcherUnit.running ? "ok" : "warn"
            );
        }
        if (wDelay) {
            const dSec = st && st.watcher ? st.watcher.disconnect_delay_sec : null;
            wDelay.textContent = dSec !== null && dSec !== undefined ? ` · delay ${H.formatDurationShort(dSec)}` : "";
        }

        const nextSchedEl = el("dash-next-sched-text");
        if (nextSchedEl) {
            const allowLegacyVm = Boolean(st && st.vm && st.vm.allow_legacy_update);
            const activeTargets = H.filterScheduleTargets(
                [
                    { target: "steam", label: "Steam" },
                    { target: "hoyo", label: "HoYoPlay" },
                    { target: "garena", label: "Garena" },
                    { target: "vm", label: "Windows VM" },
                ],
                allowLegacyVm
            );
            const nowMs = (st && st.generated_at_epoch_ms) || Date.now();
            let soonest = null;
            for (const { target, label } of activeTargets) {
                const info = st && st.schedule && st.schedule.targets && st.schedule.targets[target];
                const tUnit = info && units[info.timer_unit];
                if (tUnit && tUnit.installed && tUnit.enabled && tUnit.next_elapse_epoch_ms) {
                    if (!soonest || tUnit.next_elapse_epoch_ms < soonest.ms) {
                        soonest = { label, ms: tUnit.next_elapse_epoch_ms };
                    }
                }
            }
            nextSchedEl.textContent = soonest
                ? `${soonest.label} (${H.formatRelativeTime(soonest.ms, nowMs)})`
                : "No timers enabled";
        }

        const aiPill = el("dash-ai-pill");
        if (aiPill) {
            const ai = (st && st.ai) || {};
            const mode = H.normalizeAiMode(ai.mode);
            const pending = Number(
                (ai.decisions && ai.decisions.advisory_logged) ||
                (ai.counts && ai.counts.pending_advisory) ||
                0
            );
            ctx.setPill(
                aiPill,
                mode === "off"
                    ? "OFF"
                    : `${mode.toUpperCase()}${pending > 0 ? ` (${pending} pending)` : ""}`,
                mode === "on" ? "ok" : mode === "advisory" ? "info" : "neutral"
            );
        }
    }

    function renderDashboard(st, inv, healthData) {
        if (!st) {
            return;
        }
        renderSetupBanner(st, inv);
        renderStorageDonutAndCache(st, inv, healthData);
        renderCurrentTaskCard(st);
        renderMasterClonesAndAutomation(st);
        updateDiskIoHeaderBadges();
        // Non-destructive refresh during background polls: never wipe user inputs,
        // validation messages, or Dry Run previews in Steps 2-5.
        if (dState.tourOpen && !dState.tourRunning) {
            if (dState.tourStep === 1) {
                renderTourStep1();
            } else if (dState.tourStep === 5) {
                renderTourStepper();
            }
        }
    }

    // -----------------------------------------------------------------------
    // Real-Time 60s Disk Activity Graph + Mini Per-Disk Table
    // -----------------------------------------------------------------------

    function updateDiskIoHeaderBadges() {
        const liveBadge = el("dash-io-live-badge");
        const scopeBadge = el("dash-io-scope-badge");
        const toggleBtn = el("btn-dash-io-toggle");
        if (!ctx) {
            return;
        }
        const paused = Boolean(ctx.state.storageIoPaused);
        const streaming = Boolean(ctx.state.storageIoStream);
        if (liveBadge) {
            if (paused) {
                ctx.setPill(liveBadge, "Paused", "warn");
            } else if (streaming) {
                ctx.setPill(liveBadge, "Live · 1s", "ok");
            } else {
                ctx.setPill(liveBadge, "Idle", "neutral");
            }
        }
        if (toggleBtn) {
            toggleBtn.textContent = paused ? "Resume" : "Pause";
        }
        if (scopeBadge) {
            const filter = ctx.state.storageIoStreamVg !== undefined
                ? (ctx.state.storageIoStreamVg || "")
                : (ctx.state.storageIoVgFilter || "");
            const st = getStatus();
            const isZfs = H.normalizeStorageBackend(st && st.storage_backend) === "zfs";
            const label = filter
                ? (filter.startsWith("zfs:") ? `ZFS: ${filter.slice(4)}` : `VG: ${filter}`)
                : (isZfs ? "All ZFS Pools" : "All Volume Groups");
            scopeBadge.textContent = label;
        }
    }

    function showDiskIoError(message) {
        updateDiskIoHeaderBadges();
        const tbody = el("dash-io-tbody");
        if (!tbody) return;
        const tr = document.createElement("tr");
        const td = document.createElement("td");
        td.colSpan = 6;
        td.className = "empty-cell";
        const span = document.createElement("span");
        span.textContent = message || "Live disk stream disconnected.";
        const retryBtn = document.createElement("button");
        retryBtn.type = "button";
        retryBtn.className = "btn btn-xs btn-secondary pill-ml";
        retryBtn.textContent = "Retry";
        retryBtn.addEventListener("click", () => {
            if (ctx && typeof ctx.restartStorageIoStream === "function") {
                ctx.state.storageIoPaused = false;
                ctx.restartStorageIoStream();
            }
        });
        td.append(span, retryBtn);
        tr.appendChild(td);
        tbody.replaceChildren(tr);
    }

    function pushDiskIoSample(sample) {
        if (!sample || !sample.ok) {
            return;
        }
        const totals = sample.totals || {};
        const point = {
            ts: Date.now(),
            readBps: Number(totals.read_bytes_per_sec) || 0,
            writeBps: Number(totals.write_bytes_per_sec) || 0,
            readIops: Number(totals.read_iops) || 0,
            writeIops: Number(totals.write_iops) || 0,
            totalIops: Number(totals.total_iops) || 0,
        };
        dState.ioHistory.push(point);
        if (dState.ioHistory.length > IO_HISTORY_MAX) {
            dState.ioHistory.shift();
        }
        updateDiskIoHeaderBadges();
        renderDiskIoKpis(point);
        renderDashboardDiskTable(sample);
        drawDiskIoChart();
    }

    function renderDiskIoKpis(latest) {
        const rEl = el("dash-io-read-now");
        const wEl = el("dash-io-write-now");
        const iopsEl = el("dash-io-iops-now");
        const peakEl = el("dash-io-peak-now");
        if (rEl) rEl.textContent = H.formatThroughput(latest.readBps);
        if (wEl) wEl.textContent = H.formatThroughput(latest.writeBps);
        if (iopsEl) iopsEl.textContent = `${H.formatIops(latest.totalIops)}`;
        if (peakEl) {
            if (dState.ioMode === "iops") {
                const maxI = Math.max(0, ...dState.ioHistory.map((p) => Math.max(p.readIops, p.writeIops, p.totalIops)));
                peakEl.textContent = `${H.formatIops(maxI)} IOPS`;
            } else {
                const maxBw = Math.max(0, ...dState.ioHistory.map((p) => Math.max(p.readBps, p.writeBps)));
                peakEl.textContent = H.formatThroughput(maxBw);
            }
        }
    }

    function renderDashboardDiskTable(sample) {
        const tbody = el("dash-io-tbody");
        if (!tbody) {
            return;
        }
        const disks = Array.isArray(sample && sample.disks) ? sample.disks : [];
        if (!disks.length) {
            const tr = document.createElement("tr");
            const td = document.createElement("td");
            td.colSpan = 6;
            td.className = "empty-cell";
            td.textContent = "No active backend backing disks detected yet.";
            tr.appendChild(td);
            tbody.replaceChildren(tr);
            return;
        }

        const rows = disks.map((d) => {
            const tr = document.createElement("tr");
            const tdDisk = document.createElement("td");
            const code = document.createElement("code");
            code.textContent = d.device || d.disk_name;
            tdDisk.appendChild(code);
            tdDisk.appendChild(ctx.createPill(String(d.media || "disk").toUpperCase(), "neutral", "pill-ml"));

            const tdRole = document.createElement("td");
            tdRole.className = "helper-text";
            tdRole.textContent = d.role || d.vg_name || "-";

            const tdRead = document.createElement("td");
            tdRead.className = "col-num";
            tdRead.textContent = H.formatThroughput(d.read_bytes_per_sec);

            const tdWrite = document.createElement("td");
            tdWrite.className = "col-num";
            tdWrite.textContent = H.formatThroughput(d.write_bytes_per_sec);

            const tdIops = document.createElement("td");
            tdIops.className = "col-num";
            tdIops.textContent = H.formatIops(d.total_iops);

            const tdUtil = document.createElement("td");
            tdUtil.className = "col-num";
            const utilPct = Math.max(0, Math.min(100, Number(d.util_percent) || 0));
            const wrap = document.createElement("span");
            wrap.className = "dash-util-bar-wrap";
            const bar = document.createElement("span");
            bar.className = "dash-util-bar";
            const fill = document.createElement("span");
            fill.className = `dash-util-fill${utilPct >= 85 ? " is-danger" : utilPct >= 60 ? " is-warn" : ""}`;
            fill.style.width = `${utilPct.toFixed(0)}%`;
            bar.appendChild(fill);
            const lbl = document.createElement("span");
            lbl.textContent = `${utilPct.toFixed(0)}%`;
            wrap.append(bar, lbl);
            tdUtil.appendChild(wrap);

            tr.append(tdDisk, tdRole, tdRead, tdWrite, tdIops, tdUtil);
            return tr;
        });
        tbody.replaceChildren(...rows);
    }

    // -----------------------------------------------------------------------
    // Per-Client Disk Activity, Latency, Shared Cache & Suggestions
    // -----------------------------------------------------------------------

    function makeCloneIoLine(label, value, cls) {
        const div = document.createElement("div");
        div.className = `clone-io-line${cls ? ` ${cls}` : ""}`;
        const r = document.createElement("span");
        r.textContent = label;
        const v = document.createElement("span");
        v.textContent = value;
        div.append(r, v);
        return div;
    }

    function renderCloneSuggestions(container, suggestions, allClients) {
        if (!container) {
            return;
        }
        container.hidden = false;
        container.replaceChildren();
        const items = Array.isArray(suggestions) ? suggestions : [];
        if (!items.length) {
            const ok = document.createElement("div");
            ok.className = "clone-io-suggestion is-ok";
            const totalIops = Number(allClients && allClients.total_iops) || 0;
            ok.textContent = totalIops > 0
                ? "No performance concerns detected in the current averaging window."
                : "No active client I/O. Performance suggestions appear when load is observed.";
            container.appendChild(ok);
            return;
        }
        for (const item of items) {
            const box = document.createElement("div");
            box.className = `clone-io-suggestion ${item.severity === "warn" ? "is-warn" : "is-info"}`;
            const head = document.createElement("div");
            head.className = "clone-io-suggestion-head";
            const title = document.createElement("strong");
            title.textContent = item.title || "Performance suggestion";
            head.appendChild(title);
            if (item.action_tab) {
                const btn = document.createElement("button");
                btn.type = "button";
                btn.className = "btn btn-xs btn-ghost";
                btn.textContent = item.action_label || "Open";
                btn.addEventListener("click", () => {
                    if (ctx && typeof ctx.switchTab === "function") {
                        ctx.switchTab(item.action_tab, true);
                    }
                });
                head.appendChild(btn);
            }
            const detail = document.createElement("p");
            detail.className = "helper-text";
            detail.textContent = item.detail || "";
            box.append(head, detail);
            container.appendChild(box);
        }
    }

    function fillDashboardCloneIoRow(tr, rec) {
        const disp = H.buildCloneIoDisplay(rec);
        const tdClient = document.createElement("td");
        const code = document.createElement("code");
        code.textContent = rec.clone_lv || "-";
        tdClient.appendChild(code);
        const sub = document.createElement("div");
        sub.className = "game-cell-sub";
        if (!rec.available) {
            sub.textContent = rec.error || "I/O statistics unavailable";
            sub.dataset.tip = rec.error || "I/O statistics unavailable";
        } else {
            sub.textContent = rec.kname ? `${rec.kname}${rec.major_minor ? ` · ${rec.major_minor}` : ""}` : "diskstats";
        }
        tdClient.appendChild(sub);
        tr.appendChild(tdClient);

        const tdRw = document.createElement("td");
        tdRw.className = "col-num";
        if (rec.available) {
            tdRw.append(
                makeCloneIoLine("Read", H.formatThroughput(rec.read_bytes_per_sec), "clone-io-read"),
                makeCloneIoLine("Write", H.formatThroughput(rec.write_bytes_per_sec), "clone-io-write")
            );
        } else {
            tdRw.textContent = "—";
        }
        tr.appendChild(tdRw);

        const tdIops = document.createElement("td");
        tdIops.className = "col-num";
        const iopsMain = document.createElement("div");
        iopsMain.className = "clone-io-main";
        iopsMain.textContent = disp ? disp.iopsText : "—";
        const iopsSub = document.createElement("div");
        iopsSub.className = "clone-io-sub";
        iopsSub.textContent = disp && disp.iopsBreakdown ? disp.iopsBreakdown : "";
        tdIops.append(iopsMain, iopsSub);
        tr.appendChild(tdIops);

        const tdLat = document.createElement("td");
        tdLat.className = "col-num";
        const latMain = document.createElement("div");
        latMain.className = "clone-io-main";
        latMain.textContent = disp ? disp.latencyText : "—";
        const latSub = document.createElement("div");
        latSub.className = "clone-io-sub";
        latSub.textContent = disp && disp.latencyBreakdown ? disp.latencyBreakdown : "";
        tdLat.append(latMain, latSub);
        tr.appendChild(tdLat);

        const tdAvg = document.createElement("td");
        tdAvg.className = "col-num";
        if (rec.available && rec.avg_1m) {
            tdAvg.append(
                makeCloneIoLine("Read", H.formatThroughput(rec.avg_1m.read_bytes_per_sec), "clone-io-read"),
                makeCloneIoLine("Write", H.formatThroughput(rec.avg_1m.write_bytes_per_sec), "clone-io-write")
            );
            const win = Number(rec.avg_1m.window_sec);
            if (Number.isFinite(win)) {
                tdAvg.dataset.tip = `Rolling average over the last ${win.toFixed(0)}s of available samples.`;
            }
        } else {
            tdAvg.textContent = "—";
        }
        tr.appendChild(tdAvg);

        const tdQueue = document.createElement("td");
        tdQueue.className = "col-num";
        tdQueue.textContent = disp ? disp.queueText : "—";
        tr.appendChild(tdQueue);
    }

    function pushCloneIoSample(sample) {
        if (!sample || !sample.ok) {
            return;
        }
        dState.cloneIoSample = sample;
        const all = sample.all_clients || {};
        const setText = (id, value) => {
            const node = el(id);
            if (node) node.textContent = value;
        };
        setText("dash-clone-io-read-now", H.formatThroughput(all.read_bytes_per_sec));
        setText("dash-clone-io-write-now", H.formatThroughput(all.write_bytes_per_sec));
        setText("dash-clone-io-iops-now", H.formatIops(all.total_iops));
        setText("dash-clone-io-latency-now", H.formatLatencyMs(all.avg_total_latency_ms));
        const cacheEl = el("dash-clone-io-cache");
        if (cacheEl) cacheEl.textContent = H.formatSharedCacheTelemetry(sample.cache);

        const tbody = el("dash-clone-io-tbody");
        if (tbody) {
            const clones = Array.isArray(sample.clones) ? sample.clones : [];
            if (!clones.length) {
                const tr = document.createElement("tr");
                const td = document.createElement("td");
                td.colSpan = 6;
                td.className = "empty-cell";
                td.textContent = "No PC clones configured yet. Create clones to see per-client I/O.";
                tr.appendChild(td);
                tbody.replaceChildren(tr);
            } else {
                const rows = clones.map((rec) => {
                    const tr = document.createElement("tr");
                    fillDashboardCloneIoRow(tr, rec);
                    return tr;
                });
                tbody.replaceChildren(...rows);
            }
        }
        renderCloneSuggestions(el("dash-clone-io-suggestions"), sample.suggestions, all);
    }

    function showCloneIoError(message) {
        const errText = message || "Per-client I/O stream disconnected.";
        const tbody = el("dash-clone-io-tbody");
        if (tbody) {
            const tr = document.createElement("tr");
            const td = document.createElement("td");
            td.colSpan = 6;
            td.className = "empty-cell";
            const span = document.createElement("span");
            span.textContent = errText;
            td.appendChild(span);
            if (ctx && typeof ctx.restartCloneIoStream === "function") {
                const retryBtn = document.createElement("button");
                retryBtn.type = "button";
                retryBtn.className = "btn btn-xs btn-secondary pill-ml";
                retryBtn.textContent = "Retry";
                retryBtn.addEventListener("click", () => {
                    ctx.state.cloneIoPaused = false;
                    ctx.restartCloneIoStream();
                });
                td.appendChild(retryBtn);
            }
            tr.appendChild(td);
            tbody.replaceChildren(tr);
        }
        const cacheEl = el("dash-clone-io-cache");
        if (cacheEl) cacheEl.textContent = "Shared cache telemetry unavailable.";
        const sug = el("dash-clone-io-suggestions");
        if (sug) sug.hidden = true;
    }

    function drawDiskIoChart() {
        const canvas = el("dash-io-canvas");
        if (!canvas) {
            return;
        }
        const rect = canvas.getBoundingClientRect();
        if (!rect.width || !rect.height) {
            return;
        }
        const dpr = window.devicePixelRatio || 1;
        const w = Math.floor(rect.width);
        const h = Math.floor(rect.height);
        if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
            canvas.width = Math.round(w * dpr);
            canvas.height = Math.round(h * dpr);
        }

        const g = canvas.getContext("2d");
        if (!g) {
            return;
        }
        g.save();
        g.scale(dpr, dpr);
        g.clearRect(0, 0, w, h);

        const padL = 62;
        const padR = 12;
        const padT = 14;
        const padB = 22;
        const plotW = Math.max(40, w - padL - padR);
        const plotH = Math.max(40, h - padT - padB);

        const borderCol = cssVar("--border-color", "#dde2ea");
        const fgSec = cssVar("--fg-secondary", "#57606f");
        const readCol = cssVar("--accent", "#0969da");
        const writeCol = cssVar("--warn-accent", "#d97706");

        const isIops = dState.ioMode === "iops";
        const seriesRead = dState.ioHistory.map((p) => (isIops ? p.readIops : p.readBps));
        const seriesWrite = dState.ioHistory.map((p) => (isIops ? p.writeIops : p.writeBps));

        const minScale = isIops ? 20 : 1024 * 1024; // 20 IOPS or 1 MiB/s floor
        const rawMax = Math.max(minScale, ...seriesRead, ...seriesWrite);
        const yMax = rawMax * 1.15;

        // Gridlines + Y-axis labels
        const gridSteps = 4;
        g.font = "11px system-ui, -apple-system, sans-serif";
        g.textAlign = "right";
        g.textBaseline = "middle";
        for (let i = 0; i <= gridSteps; i += 1) {
            const frac = i / gridSteps;
            const y = padT + plotH - frac * plotH;
            g.strokeStyle = borderCol;
            g.lineWidth = 1;
            g.beginPath();
            g.moveTo(padL, y);
            g.lineTo(padL + plotW, y);
            g.stroke();

            const val = frac * yMax;
            g.fillStyle = fgSec;
            const label = isIops ? `${Math.round(val)}` : H.formatThroughput(val);
            g.fillText(label, padL - 6, y);
        }

        // X-axis time markers
        g.textAlign = "center";
        g.textBaseline = "top";
        g.fillStyle = fgSec;
        g.fillText("-60s", padL + 12, padT + plotH + 6);
        g.fillText("-30s", padL + plotW / 2, padT + plotH + 6);
        g.fillText("now", padL + plotW - 10, padT + plotH + 6);

        const count = dState.ioHistory.length;
        if (count > 0) {
            const xForIdx = (idx) => {
                const offset = IO_HISTORY_MAX - count + idx;
                return padL + (offset / (IO_HISTORY_MAX - 1)) * plotW;
            };
            const yForVal = (val) => padT + plotH - Math.min(1, Math.max(0, val / yMax)) * plotH;

            const drawSeries = (vals, color, fillAlpha) => {
                if (vals.length === 1) {
                    const px = xForIdx(0);
                    const py = yForVal(vals[0]);
                    g.fillStyle = color;
                    g.beginPath();
                    g.arc(px, py, 3.5, 0, Math.PI * 2);
                    g.fill();
                    return;
                }
                g.beginPath();
                for (let i = 0; i < vals.length; i += 1) {
                    const x = xForIdx(i);
                    const y = yForVal(vals[i]);
                    if (i === 0) g.moveTo(x, y);
                    else g.lineTo(x, y);
                }
                g.strokeStyle = color;
                g.lineWidth = 2;
                g.stroke();

                // Soft area fill
                g.lineTo(xForIdx(vals.length - 1), padT + plotH);
                g.lineTo(xForIdx(0), padT + plotH);
                g.closePath();
                g.fillStyle = color;
                g.globalAlpha = fillAlpha;
                g.fill();
                g.globalAlpha = 1;
            };

            drawSeries(seriesWrite, writeCol, 0.14);
            drawSeries(seriesRead, readCol, 0.16);

            // Hover crosshair
            if (dState.ioHoverIdx >= 0 && dState.ioHoverIdx < count) {
                const hx = xForIdx(dState.ioHoverIdx);
                g.strokeStyle = fgSec;
                g.lineWidth = 1;
                g.setLineDash([3, 3]);
                g.beginPath();
                g.moveTo(hx, padT);
                g.lineTo(hx, padT + plotH);
                g.stroke();
                g.setLineDash([]);

                const ry = yForVal(seriesRead[dState.ioHoverIdx]);
                const wy = yForVal(seriesWrite[dState.ioHoverIdx]);
                g.fillStyle = readCol;
                g.beginPath();
                g.arc(hx, ry, 3.5, 0, Math.PI * 2);
                g.fill();
                g.fillStyle = writeCol;
                g.beginPath();
                g.arc(hx, wy, 3.5, 0, Math.PI * 2);
                g.fill();
            }
        }
        g.restore();
    }

    function bindChartHover() {
        const canvas = el("dash-io-canvas");
        const tip = el("dash-io-tooltip");
        if (!canvas || !tip) {
            return;
        }
        canvas.addEventListener("mousemove", (ev) => {
            const count = dState.ioHistory.length;
            if (!count) {
                tip.hidden = true;
                return;
            }
            const rect = canvas.getBoundingClientRect();
            const padL = 62;
            const padR = 12;
            const plotW = Math.max(40, rect.width - padL - padR);
            const relX = Math.max(0, Math.min(plotW, ev.clientX - rect.left - padL));
            const slot = Math.round((relX / plotW) * (IO_HISTORY_MAX - 1));
            const idx = slot - (IO_HISTORY_MAX - count);
            if (idx < 0 || idx >= count) {
                dState.ioHoverIdx = -1;
                tip.hidden = true;
                drawDiskIoChart();
                return;
            }
            dState.ioHoverIdx = idx;
            const p = dState.ioHistory[idx];
            const agoSec = Math.max(0, count - 1 - idx);
            tip.textContent =
                `${agoSec === 0 ? "Now" : `-${agoSec}s`} · Read ${H.formatThroughput(p.readBps)} · Write ${H.formatThroughput(p.writeBps)} · ${H.formatIops(p.totalIops)} IOPS`;
            tip.hidden = false;
            const maxLeft = Math.max(8, rect.width - tip.offsetWidth - 12);
            tip.style.left = `${Math.min(maxLeft, Math.max(8, ev.clientX - rect.left + 12))}px`;
            drawDiskIoChart();
        });
        canvas.addEventListener("mouseleave", () => {
            dState.ioHoverIdx = -1;
            tip.hidden = true;
            drawDiskIoChart();
        });
        window.addEventListener("resize", () => {
            if (ctx && ctx.state && ctx.state.activeTab === "dashboard") {
                drawDiskIoChart();
                drawTaskSparkline();
            }
        });
    }

    // -----------------------------------------------------------------------
    // Guided Hands-On New-NAS Setup Tour (6 Steps)
    // -----------------------------------------------------------------------

    function collectTourEligibleDevices(inv) {
        const list = [];
        const disks = Array.isArray(inv && inv.disks) ? inv.disks : [];
        for (const d of disks) {
            const media = String(d.media || "hdd").toLowerCase();
            const isFast = media === "nvme" || media === "ssd";
            const available = !d.protected && !d.in_use && !d.zfs_pool && Boolean(d.can_partition);
            list.push({
                value: d.name,
                parentDisk: d.name,
                sizeBytes: Number(d.size_bytes) || 0,
                media,
                fast: isFast,
                model: d.model || "",
                isPartition: false,
                isMd: false,
                available,
                reason: d.protected
                    ? "OS / Protected"
                    : d.zfs_pool
                      ? `In ZFS pool ${d.zfs_pool}`
                      : d.in_use
                        ? "In Use"
                        : !d.can_partition
                          ? "Has partitions"
                          : "Available",
            });
            for (const p of d.partitions || []) {
                const pAvail = !p.protected && !p.in_use && !p.zfs_pool && !p.is_pv && Boolean(p.can_format);
                if (pAvail) {
                    list.push({
                        value: p.name,
                        parentDisk: d.name,
                        sizeBytes: Number(p.size_bytes) || 0,
                        media,
                        fast: isFast,
                        model: `${d.model || d.name} (partition${p.on_os_disk ? " · OS disk free space" : ""})`,
                        isPartition: true,
                        isMd: false,
                        available: true,
                        reason: "Free Partition",
                    });
                }
            }
        }
        const mdArrays = Array.isArray(inv && inv.md_arrays) ? inv.md_arrays : [];
        for (const md of mdArrays) {
            const mdAvail = !md.protected && !md.in_use && !md.zfs_pool && !md.is_pv && md.state !== "inactive";
            if (mdAvail && md.name) {
                list.push({
                    value: md.name,
                    parentDisk: md.name,
                    sizeBytes: Number(md.size_bytes) || 0,
                    media: "raid",
                    fast: false,
                    model: `Linux MD ${String(md.level || "RAID").toUpperCase()} (${(md.members || []).length} member(s))`,
                    isPartition: false,
                    isMd: true,
                    available: true,
                    reason: "Unused MD Array",
                });
            }
        }
        return list;
    }

    function resetTourWipeConfirmation() {
        const confirmCb = el("tour-confirm-wipe");
        if (confirmCb) {
            confirmCb.checked = false;
        }
    }

    function openTour(startStep) {
        dState.tourOpen = true;
        dState.tourStep = startStep || 1;
        resetTourWipeConfirmation();
        const card = el("dash-tour-card");
        if (card) {
            card.hidden = false;
        }
        if (!getInv() && ctx && typeof ctx.loadStorageStatus === "function") {
            ctx.loadStorageStatus({ quiet: true }).then(() => {
                if (dState.tourOpen && !dState.tourRunning) {
                    if (!dState.tourBackendUserChosen) {
                        const loadedInv = getInv();
                        const loadedTools = (loadedInv && loadedInv.tools) || {};
                        const zfsAvail = Boolean(
                            (loadedInv && loadedInv.zfs && loadedInv.zfs.available) ||
                            (loadedTools.zpool && loadedTools.zfs)
                        );
                        dState.tourBackend = zfsAvail ? "zfs" : "lvm";
                    }
                    renderTourStep(dState.tourStep);
                }
            });
        }
        const st = getStatus();
        const inv = getInv();
        if (!dState.tourBackendUserChosen) {
            const tools = (inv && inv.tools) || {};
            const zfsAvail = Boolean((inv && inv.zfs && inv.zfs.available) || (tools.zpool && tools.zfs));
            dState.tourBackend = zfsAvail ? "zfs" : "lvm";
        }
        renderTourStep(dState.tourStep);
        if (st) {
            renderSetupBanner(st, inv);
        }
    }

    function closeTour() {
        if (dState.tourRunning) {
            return;
        }
        dState.tourOpen = false;
        const card = el("dash-tour-card");
        if (card) {
            card.hidden = true;
        }
        const st = getStatus();
        if (st) {
            renderSetupBanner(st, getInv());
        }
    }

    function renderTourStepper() {
        const badge = el("dash-tour-step-badge");
        if (badge) {
            badge.textContent = `Step ${dState.tourStep} of 6`;
        }
        const items = document.querySelectorAll("#dash-tour-stepper .tour-step-item");
        for (const li of items) {
            const n = Number(li.dataset.tourStep);
            const isDone = n < dState.tourStep;
            const clickable = isDone && !dState.tourRunning && dState.tourStep < 6;
            li.classList.toggle("is-active", n === dState.tourStep);
            li.classList.toggle("is-done", isDone);
            li.classList.toggle("is-clickable", clickable);
            if (clickable) {
                li.setAttribute("tabindex", "0");
                li.setAttribute("role", "button");
            } else {
                li.removeAttribute("tabindex");
                li.removeAttribute("role");
            }
        }
        for (let i = 1; i <= 6; i += 1) {
            const pane = el(`dash-tour-step-${i}`);
            if (pane) pane.hidden = i !== dState.tourStep;
        }
        const closeBtn = el("btn-tour-close");
        const prevBtn = el("btn-tour-prev");
        const nextBtn = el("btn-tour-next");
        const runBtn = el("btn-tour-run");
        const dryBtn = el("btn-tour-dry-run");
        const confirmBox = el("tour-confirm-wipe");
        if (closeBtn) {
            closeBtn.disabled = dState.tourRunning;
        }
        if (prevBtn) {
            prevBtn.disabled = dState.tourStep <= 1 || dState.tourStep === 6 || dState.tourRunning;
            prevBtn.hidden = dState.tourStep === 6;
        }
        if (nextBtn) {
            nextBtn.hidden = dState.tourStep >= 5;
            nextBtn.disabled = dState.tourRunning;
        }
        if (dryBtn) {
            dryBtn.disabled = dState.tourRunning;
        }
        if (confirmBox) {
            confirmBox.disabled = dState.tourRunning;
        }
        if (runBtn) {
            runBtn.hidden = dState.tourStep !== 5;
            const confirmed = !confirmBox || confirmBox.checked;
            runBtn.disabled = dState.tourRunning || ctx.state.busyAction || !ctx.hasAdminAccess() || !confirmed;
            runBtn.textContent = dState.tourRunning ? "Building NAS..." : "Build & Prepare NAS";
        }
    }

    function renderTourStep1() {
        const grid = el("dash-tour-preflight-list");
        if (!grid) return;
        const inv = getInv();
        const tools = (inv && inv.tools) || {};
        const canEdit = ctx.hasAdminAccess();
        const zfsOk = Boolean((inv && inv.zfs && inv.zfs.available) || (tools.zpool && tools.zfs));
        const lvmOk = Boolean(tools.pvcreate !== false && tools.vgcreate !== false && tools.lvcreate !== false);
        const ntfsOk = tools["mkfs.ntfs"] !== false;
        const iscsiOk = tools.targetcli !== false;

        const checks = [
            {
                name: "Administrative Access",
                ok: canEdit,
                detail: canEdit ? "Cockpit Admin unlocked" : "Enable 'Administrative Access' in Cockpit top bar",
            },
            {
                name: "OpenZFS Tools",
                ok: zfsOk,
                optional: true,
                detail: zfsOk ? "zpool & zfs ready" : "Optional — install zfsutils-linux for OpenZFS",
            },
            {
                name: "LVM2 & Thin Tools",
                ok: lvmOk,
                detail: lvmOk ? "lvm2 ready" : "Install lvm2 & thin-provisioning-tools",
            },
            {
                name: "NTFS Formatter",
                ok: ntfsOk,
                detail: ntfsOk ? "mkfs.ntfs ready" : "Install ntfs-3g",
            },
            {
                name: "LIO iSCSI Target",
                ok: iscsiOk,
                detail: iscsiOk ? "Ready to serve PC clones" : "Install targetcli-fb / python3-rtslib-fb",
            },
            {
                name: "Available Drives",
                ok: collectTourEligibleDevices(inv).some((d) => d.available),
                detail: inv
                    ? `${collectTourEligibleDevices(inv).filter((d) => d.available).length} unused device(s) detected`
                    : "Scanning host disks...",
            },
        ];

        grid.replaceChildren(
            ...checks.map((c) => {
                const div = document.createElement("div");
                div.className = "tour-preflight-item";
                const head = document.createElement("div");
                head.className = "tour-preflight-head";
                const strong = document.createElement("strong");
                strong.textContent = c.name;
                head.append(
                    strong,
                    ctx.createPill(
                        c.ok ? "Ready" : c.optional ? "Optional" : "Action Needed",
                        c.ok ? "ok" : c.optional ? "neutral" : "warn"
                    )
                );
                const sub = document.createElement("span");
                sub.className = "helper-text";
                sub.textContent = c.detail;
                div.append(head, sub);
                return div;
            })
        );

        const smRow = el("dash-tour-setup-mode-row");
        const st = getStatus();
        if (smRow && st) {
            const hasActiveServices =
                Boolean(st.master && st.master.exists) ||
                Boolean(st.setup_mode && st.setup_mode.active);
            smRow.hidden = !hasActiveServices;
        }
    }

    function renderTourStep2() {
        const grid = el("dash-tour-disks-grid");
        const ssdSel = el("dash-tour-ssd-select");
        const hintEl = el("dash-tour-disk-hint");
        const inv = getInv();
        if (!grid) return;

        if (!inv) {
            const span = document.createElement("span");
            span.className = "helper-text";
            span.textContent = "Loading host disk inventory...";
            grid.replaceChildren(span);
            return;
        }

        const devices = collectTourEligibleDevices(inv);
        const byValue = new Map(devices.map((d) => [d.value, d]));
        const availValues = new Set(devices.filter((d) => d.available).map((d) => d.value));
        dState.tourSelectedDevices = dState.tourSelectedDevices.filter((v) => availValues.has(v));

        const selectedInfos = dState.tourSelectedDevices.map((v) => byValue.get(v)).filter(Boolean);
        const selectedWholeDisks = new Set(
            selectedInfos.filter((d) => !d.isPartition).map((d) => d.parentDisk)
        );
        const selectedPartitionParents = new Set(
            selectedInfos.filter((d) => d.isPartition).map((d) => d.parentDisk)
        );
        const selectedParents = new Set(selectedInfos.map((d) => d.parentDisk));

        if (dState.tourSsdDevice) {
            const ssdInfo = byValue.get(dState.tourSsdDevice);
            const ssdConflict =
                !ssdInfo ||
                !availValues.has(dState.tourSsdDevice) ||
                dState.tourSelectedDevices.includes(dState.tourSsdDevice) ||
                (!ssdInfo.isPartition && selectedPartitionParents.has(ssdInfo.parentDisk)) ||
                (ssdInfo.isPartition && selectedWholeDisks.has(ssdInfo.parentDisk));
            if (ssdConflict) {
                dState.tourSsdDevice = "";
            }
        }

        if (!devices.length) {
            const span = document.createElement("span");
            span.className = "helper-text";
            span.textContent = "No disks detected. Click Reload Disks or check Setup Mode.";
            grid.replaceChildren(span);
        } else {
            grid.replaceChildren(
                ...devices.map((d) => {
                    const selected = dState.tourSelectedDevices.includes(d.value);
                    const blockedByParent =
                        !selected && d.isPartition && selectedWholeDisks.has(d.parentDisk);
                    const blockedByChild =
                        !selected && !d.isPartition && selectedPartitionParents.has(d.parentDisk);
                    const canPick = d.available && !blockedByParent && !blockedByChild;
                    const btn = document.createElement("button");
                    btn.type = "button";
                    btn.className = `tour-disk-card${selected ? " is-selected" : ""}`;
                    btn.disabled = !canPick;

                    const head = document.createElement("div");
                    head.className = "tour-disk-card-head";
                    const code = document.createElement("code");
                    code.textContent = d.value;
                    const pills = document.createElement("span");
                    pills.className = "pill-group";
                    pills.appendChild(ctx.createPill(d.media.toUpperCase(), d.fast ? "info" : "neutral"));
                    const statusLabel = selected
                        ? "✓ Selected"
                        : blockedByParent
                          ? "Parent Selected"
                          : blockedByChild
                            ? "Partition Selected"
                            : d.reason;
                    const statusVariant = selected
                        ? "ok"
                        : canPick
                          ? "neutral"
                          : "warn";
                    pills.appendChild(ctx.createPill(statusLabel, statusVariant));
                    head.append(code, pills);

                    const sizeLine = document.createElement("strong");
                    sizeLine.textContent = H.formatStorageSize(d.sizeBytes);
                    const modelLine = document.createElement("span");
                    modelLine.className = "helper-text";
                    modelLine.textContent = d.model || (d.isPartition ? "Free partition" : "Physical disk");

                    btn.append(head, sizeLine, modelLine);
                    btn.addEventListener("click", () => {
                        if (!canPick) return;
                        if (dState.tourSelectedDevices.includes(d.value)) {
                            dState.tourSelectedDevices = dState.tourSelectedDevices.filter((x) => x !== d.value);
                        } else {
                            dState.tourSelectedDevices.push(d.value);
                            if (dState.tourSsdDevice === d.value) {
                                dState.tourSsdDevice = "";
                            }
                        }
                        dState.tourRaidUserChosen = false;
                        resetTourWipeConfirmation();
                        renderTourStep2();
                    });
                    return btn;
                })
            );
        }

        // Populate optional SSD select (available devices not conflicting with picked data disks, fast-first)
        if (ssdSel) {
            const ssdCandidates = devices
                .filter((d) => {
                    if (!d.available || dState.tourSelectedDevices.includes(d.value)) return false;
                    if (d.isPartition && selectedWholeDisks.has(d.parentDisk)) return false;
                    if (!d.isPartition && selectedPartitionParents.has(d.parentDisk)) return false;
                    return true;
                })
                .sort((a, b) => Number(b.fast) - Number(a.fast) || b.sizeBytes - a.sizeBytes);
            const opts = [
                { value: "", label: "(None — skip dedicated cache SSD)" },
                ...ssdCandidates.map((d) => ({
                    value: d.value,
                    label: `${d.value} — ${d.media.toUpperCase()} ${H.formatStorageSize(d.sizeBytes)}${d.model ? ` (${d.model})` : ""}`,
                })),
            ];
            ssdSel.replaceChildren(
                ...opts.map((o) => {
                    const opt = document.createElement("option");
                    opt.value = o.value;
                    opt.textContent = o.label;
                    return opt;
                })
            );
            ssdSel.value = dState.tourSsdDevice || "";
        }

        if (hintEl) {
            const picked = devices.filter((d) => dState.tourSelectedDevices.includes(d.value));
            if (!picked.length) {
                hintEl.className = "alert alert-info";
                hintEl.textContent = "Select one or more available drives above for your game storage pool.";
            } else {
                const rawTotal = picked.reduce((acc, d) => acc + d.sizeBytes, 0);
                const ssdNote = dState.tourSsdDevice ? ` + SSD cache (${dState.tourSsdDevice})` : "";
                const parentCounts = new Map();
                for (const d of picked) {
                    parentCounts.set(d.parentDisk, (parentCounts.get(d.parentDisk) || 0) + 1);
                }
                const sharedParents = Array.from(parentCounts.entries())
                    .filter(([, cnt]) => cnt > 1)
                    .map(([p]) => p);
                if (sharedParents.length > 0) {
                    hintEl.className = "alert alert-warning";
                    hintEl.textContent = `Selected ${picked.length} device(s) (${H.formatStorageSize(rawTotal)} raw${ssdNote}). Warning: multiple partitions from ${sharedParents.join(", ")} share one physical disk — RAID redundancy across them will not survive a physical disk failure.`;
                } else {
                    hintEl.className = "alert alert-info";
                    hintEl.textContent = `Selected ${picked.length} data device(s) totaling ${H.formatStorageSize(rawTotal)} raw${ssdNote} across ${selectedParents.size} physical disk(s). Click Next to choose your storage backend.`;
                }
            }
        }
    }

    function renderTourStep3() {
        const inv = getInv();
        const tools = (inv && inv.tools) || {};
        const zfsAvail = Boolean((inv && inv.zfs && inv.zfs.available) || (tools.zpool && tools.zfs));
        const zfsBtn = el("btn-tour-backend-zfs");
        const lvmBtn = el("btn-tour-backend-lvm");
        const zfsPill = el("tour-backend-zfs-pill");
        const lvmPill = el("tour-backend-lvm-pill");
        const noteEl = el("dash-tour-backend-note");

        if (!zfsAvail && dState.tourBackend === "zfs") {
            dState.tourBackend = "lvm";
        }
        if (zfsPill) {
            ctx.setPill(
                zfsPill,
                zfsAvail ? "Recommended · Installed" : "Install zfsutils-linux",
                zfsAvail ? "ok" : "warn"
            );
        }
        if (lvmPill) {
            ctx.setPill(lvmPill, "Ready", "ok");
        }
        if (zfsBtn) {
            zfsBtn.disabled = !zfsAvail;
            zfsBtn.classList.toggle("is-selected", dState.tourBackend === "zfs");
        }
        if (lvmBtn) {
            lvmBtn.classList.toggle("is-selected", dState.tourBackend === "lvm");
        }
        if (noteEl) {
            noteEl.textContent = zfsAvail
                ? `Selected backend: ${dState.tourBackend === "zfs" ? "OpenZFS ZVOLs" : "LVM Thin Pool"}.`
                : "OpenZFS tools (zfsutils-linux) are not installed on this host, so LVM Thin Pool is selected. Run 'sudo apt install -y zfsutils-linux' and reload disks if you want OpenZFS.";
        }
    }

    function renderTourStep4() {
        const isZfs = dState.tourBackend === "zfs";
        const inv = getInv();
        const allDevs = collectTourEligibleDevices(inv);
        const picked = allDevs.filter((d) => dState.tourSelectedDevices.includes(d.value));
        const rec = H.recommendTourLayout(picked, dState.tourBackend);
        const diskSig = `${dState.tourBackend}|${dState.tourSelectedDevices.slice().sort().join(",")}`;
        const disksChanged = dState.tourLastDiskSignature !== diskSig;
        dState.tourLastDiskSignature = diskSig;

        const poolLabel = el("tour-pool-name-label");
        const poolInput = el("tour-pool-name");
        const masterLabel = el("tour-master-name-label");
        const stagingLabel = el("tour-staging-label");
        const raidSel = el("tour-raid-select");
        const raidNote = el("tour-raid-note");
        const customRow = el("tour-zfs-custom-row");
        const customCb = el("tour-zfs-custom-autogroup");
        const cacheRow = el("tour-enable-cache-row");
        const cacheLbl = el("tour-enable-cache-label");

        if (poolLabel) poolLabel.textContent = isZfs ? "New ZFS Pool Name" : "New LVM Volume Group Name";
        if (masterLabel) masterLabel.textContent = isZfs ? "Master ZVOL Name" : "Master Thin LV Name";
        if (stagingLabel) {
            stagingLabel.textContent = isZfs
                ? "Create ZFS Steam Staging dataset (/mnt/steam-staging)"
                : "Create ext4 Steam Staging LV (/mnt/steam-staging)";
        }
        if (poolInput && (!poolInput.dataset.userEdited || poolInput.dataset.lastBackend !== dState.tourBackend)) {
            poolInput.value = isZfs ? "zpool_games" : "vg_raid0";
            poolInput.dataset.lastBackend = dState.tourBackend;
        }

        if (raidSel) {
            const opts = isZfs
                ? [
                      { value: "raidz1", label: "RAIDZ1 (RAID 5 — 3+ disks)" },
                      { value: "mirror", label: "Mirror / Striped Mirrors (2, 4, 6+ disks)" },
                      { value: "stripe", label: "Stripe (RAID 0 — 1+ disks)" },
                      { value: "raidz2", label: "RAIDZ2 (RAID 6 — 4+ disks)" },
                      { value: "raidz3", label: "RAIDZ3 (5+ disks)" },
                  ]
                : [
                      { value: "raid5", label: "LVM RAID 5 (3+ disks)" },
                      { value: "raid1", label: "LVM RAID 1 Mirror (2+ disks)" },
                      { value: "raid10", label: "LVM RAID 10 (4+ even disks)" },
                      { value: "raid0", label: "LVM RAID 0 (2+ disks)" },
                      { value: "striped", label: "LVM Striped (2+ disks)" },
                      { value: "raid6", label: "LVM RAID 6 (5+ disks)" },
                      { value: "linear", label: "Linear / Single Disk (1+ disk)" },
                  ];
            const prevBackend = raidSel.dataset.backend;
            const prevVal = raidSel.value;
            raidSel.replaceChildren(
                ...opts.map((o) => {
                    const opt = document.createElement("option");
                    opt.value = o.value;
                    const validity = H.isRaidValidForDiskCount(o.value, picked.length, dState.tourBackend);
                    opt.disabled = picked.length > 0 && !validity.valid;
                    opt.textContent = opt.disabled ? `${o.label} (needs ${validity.minDevices}+)` : o.label;
                    return opt;
                })
            );
            raidSel.dataset.backend = dState.tourBackend;
            const prevStillValid =
                prevBackend === dState.tourBackend &&
                prevVal &&
                H.isRaidValidForDiskCount(prevVal, picked.length, dState.tourBackend).valid;
            if (!prevStillValid || (!dState.tourRaidUserChosen && disksChanged)) {
                raidSel.value = rec.raid;
                dState.tourRaidUserChosen = false;
            } else {
                raidSel.value = prevVal;
            }
        }

        if (customRow) {
            customRow.hidden = !(isZfs && rec.mixedSizes && picked.length >= 2);
            if (customCb && (!customCb.dataset.userTouched || disksChanged)) {
                customCb.checked = Boolean(rec.useCustomVdevs);
            }
        }

        if (cacheRow) {
            cacheRow.hidden = !dState.tourSsdDevice;
            if (cacheLbl && dState.tourSsdDevice) {
                cacheLbl.textContent = isZfs
                    ? `Attach ${dState.tourSsdDevice} as OpenZFS L2ARC SSD Read Cache`
                    : `Attach ${dState.tourSsdDevice} as LVM dm-cache (writethrough)`;
            }
        }

        if (raidNote) {
            raidNote.textContent = rec.note;
        }
        updateTourCapacityPreview();
        syncTourAclVisibility();
    }

    function updateTourCapacityPreview() {
        const capBox = el("tour-capacity-summary");
        const raidSel = el("tour-raid-select");
        if (!capBox || !raidSel) return;
        const isZfs = dState.tourBackend === "zfs";
        const allDevs = collectTourEligibleDevices(getInv());
        const picked = allDevs.filter((d) => dState.tourSelectedDevices.includes(d.value));
        const sizes = picked.map((d) => d.sizeBytes);
        if (!sizes.length) {
            capBox.className = "alert alert-info tour-capacity-box";
            capBox.textContent = "No disks selected. Go back to Step 2 to choose drives.";
            return;
        }
        const est = isZfs
            ? H.estimateZfsUsableBytes(raidSel.value, sizes)
            : H.estimateRaidUsableBytes(raidSel.value, sizes, { mirrors: 1 });
        const parts = [
            `${picked.length} disk${picked.length === 1 ? "" : "s"}`,
            `Raw: ${H.formatStorageSize(est.rawBytes)}`,
            `Est. Usable: ~${H.formatStorageSize(est.usableBytes)}`,
        ];
        if (isZfs && est.comfortableBytes) {
            parts.push(`80% ZFS target: ~${H.formatStorageSize(est.comfortableBytes)}`);
        }
        if (!isZfs) {
            const ssdDev = allDevs.find((d) => d.value === dState.tourSsdDevice);
            const enableStaging = Boolean(el("tour-enable-staging") && el("tour-enable-staging").checked);
            const enableCache = Boolean(dState.tourSsdDevice && el("tour-enable-cache") && el("tour-enable-cache").checked);
            const sizing = H.computeTourLvmPlanSizing({
                dataUsableBytes: est.usableBytes,
                ssdSizeBytes: ssdDev ? ssdDev.sizeBytes : 0,
                enableCache,
                enableStaging,
            });
            parts.push(`Thin Pool: ${sizing.poolSize} (meta ${sizing.metaSize})`);
            if (enableStaging) {
                parts.push(`Staging: ${sizing.stagingSize}${sizing.stagingOnSsd ? " on SSD" : " on VG"}`);
            }
        }
        if (est.warning) {
            parts.push(`⚠ ${est.warning}`);
        }
        capBox.className = est.warning
            ? "alert alert-warning tour-capacity-box"
            : "alert alert-info tour-capacity-box";
        capBox.textContent = parts.join(" · ");
    }

    function updateTourInitiatorsPreview() {
        const prevEl = el("tour-initiators-preview");
        const aclSel = el("tour-acl-mode");
        if (!prevEl || !aclSel) return;
        if (aclSel.value !== "static") {
            prevEl.hidden = true;
            return;
        }
        const cloneNames = String((el("tour-clone-names") && el("tour-clone-names").value) || "")
            .split(",")
            .map((s) => s.trim())
            .filter(Boolean);
        const customRaw = String((el("tour-initiators") && el("tour-initiators").value) || "").trim();
        try {
            const assigned = H.assignTourCloneInitiators(cloneNames, customRaw);
            prevEl.hidden = false;
            if (cloneNames.length === 0) {
                prevEl.textContent = `Master standby initiator: ${assigned.masterInitiators.join(", ")}`;
            } else {
                const pairs = cloneNames.slice(0, 6).map(
                    (c) => `${c} → ${(assigned.perClone[c] || []).join(", ")}`
                );
                if (cloneNames.length > 6) {
                    pairs.push(`+${cloneNames.length - 6} more`);
                }
                prevEl.textContent = `Assigned initiators: ${pairs.join(" · ")}`;
            }
        } catch (err) {
            prevEl.hidden = false;
            prevEl.textContent = `Invalid initiator IQN: ${err.message}`;
        }
    }

    function syncTourAclVisibility() {
        const aclSel = el("tour-acl-mode");
        const initRow = el("tour-initiators-row");
        if (aclSel && initRow) {
            initRow.hidden = aclSel.value !== "static";
        }
        updateTourInitiatorsPreview();
    }

    function buildTourPlan() {
        const isZfs = dState.tourBackend === "zfs";
        const poolName = String((el("tour-pool-name") && el("tour-pool-name").value) || (isZfs ? "zpool_games" : "vg_raid0")).trim();
        const raid = String((el("tour-raid-select") && el("tour-raid-select").value) || (isZfs ? "raidz1" : "raid5")).trim();
        const masterName = String((el("tour-master-name") && el("tour-master-name").value) || "lv_game_master").trim();
        const masterSize = String((el("tour-master-size") && el("tour-master-size").value) || "2T").trim();
        const fsLabel = String((el("tour-fs-label") && el("tour-fs-label").value) || "Games").trim();
        const enableStaging = Boolean(el("tour-enable-staging") && el("tour-enable-staging").checked);
        const enableCache = Boolean(dState.tourSsdDevice && el("tour-enable-cache") && el("tour-enable-cache").checked);
        const wipe = Boolean(el("tour-wipe-signatures") && el("tour-wipe-signatures").checked);
        const autoGroupMixed = Boolean(isZfs && el("tour-zfs-custom-autogroup") && el("tour-zfs-custom-autogroup").checked && !el("tour-zfs-custom-row").hidden);
        const cloneNames = String((el("tour-clone-names") && el("tour-clone-names").value) || "")
            .split(",")
            .map((s) => s.trim())
            .filter(Boolean);
        const aclMode = String((el("tour-acl-mode") && el("tour-acl-mode").value) || "demo").trim();
        const initiators = String((el("tour-initiators") && el("tour-initiators").value) || "").trim();
        const provisionMasterIscsi = Boolean(el("tour-provision-master-iscsi") && el("tour-provision-master-iscsi").checked);
        const enableAutomation = Boolean(el("tour-enable-automation") && el("tour-enable-automation").checked);

        let customVdevs = null;
        if (autoGroupMixed && dState.tourSelectedDevices.length >= 2) {
            const allDevs = collectTourEligibleDevices(getInv());
            const chosen = allDevs
                .filter((d) => dState.tourSelectedDevices.includes(d.value))
                .sort((a, b) => b.sizeBytes - a.sizeBytes);
            const buckets = [];
            for (const d of chosen) {
                let b = buckets.find((x) => Math.abs(x.ref - d.sizeBytes) <= Math.max(x.ref, d.sizeBytes) * 0.05);
                if (!b) {
                    b = { ref: d.sizeBytes, items: [] };
                    buckets.push(b);
                }
                b.items.push(d.value);
            }
            if (buckets.length > 1) {
                customVdevs = buckets.map((b) => ({
                    type: b.items.length >= 3 ? "raidz1" : b.items.length === 2 ? "mirror" : "stripe",
                    devices: b.items,
                }));
            }
        }

        const allDevs = collectTourEligibleDevices(getInv());
        const pickedDevs = allDevs.filter((d) => dState.tourSelectedDevices.includes(d.value));
        const ssdDevInfo = allDevs.find((d) => d.value === dState.tourSsdDevice) || null;
        const dataSizes = pickedDevs.map((d) => d.sizeBytes);
        const lvmEst = !isZfs && dataSizes.length
            ? H.estimateRaidUsableBytes(raid, dataSizes, { mirrors: 1 })
            : { usableBytes: 0 };
        const lvmSizing = !isZfs
            ? H.computeTourLvmPlanSizing({
                  dataUsableBytes: lvmEst.usableBytes || 0,
                  ssdSizeBytes: ssdDevInfo ? ssdDevInfo.sizeBytes : 0,
                  enableCache,
                  enableStaging,
              })
            : null;

        return {
            backend: dState.tourBackend,
            isZfs,
            devices: dState.tourSelectedDevices.slice(),
            selectedDevicesInfo: pickedDevs,
            ssdDevice: enableCache ? dState.tourSsdDevice : "",
            ssdSizeBytes: ssdDevInfo ? ssdDevInfo.sizeBytes : 0,
            lvmSizing,
            poolName,
            raid,
            customVdevs,
            masterName,
            masterSize,
            fsLabel,
            enableStaging,
            enableCache,
            wipe,
            cloneNames,
            aclMode,
            initiators,
            provisionMasterIscsi,
            enableAutomation,
        };
    }

    function buildTourStackApiArgs(plan, dryRun) {
        if (plan.isZfs) {
            const payload = {
                use_existing_pool: false,
                pool_name: plan.poolName,
                devices: plan.customVdevs ? [] : plan.devices,
                raid_type: plan.raid,
                custom_vdevs: plan.customVdevs,
                ashift: 12,
                autotrim: "on",
                pool_compression: "lz4",
                cache_devices: plan.ssdDevice ? [plan.ssdDevice] : [],
                wipe_signatures: plan.wipe,
                force: Boolean(plan.customVdevs),
                parent_dataset: "",
                master_name: plan.masterName,
                master_size: plan.masterSize,
                master_sparse: true,
                volblocksize: "64k",
                master_compression: "lz4",
                master_sync: "standard",
                master_volmode: "full",
                filesystem: "gpt-ntfs",
                fs_label: plan.fsLabel,
                ntfs_cluster_size: 65536,
                init_game_dirs: true,
                create_staging_dataset: plan.enableStaging,
                staging_dataset_name: "steam_staging",
                staging_mount_point: "/mnt/steam-staging",
                initial_clones: [], // Clones are provisioned with LIO iSCSI targets in step 3
                save_env_paths: true,
            };
            const args = ["storage-zfs-setup-stack", "--plan-json", JSON.stringify(payload)];
            if (dryRun) args.push("--dry-run");
            return args;
        }

        const sizing = plan.lvmSizing || H.computeTourLvmPlanSizing({
            dataUsableBytes: 0,
            ssdSizeBytes: plan.ssdSizeBytes || 0,
            enableCache: plan.enableCache,
            enableStaging: plan.enableStaging,
        });
        const extraPlan = {};
        if (plan.enableCache && plan.ssdDevice) {
            extraPlan.cache_config = {
                fast_device: plan.ssdDevice,
                cache_size: sizing.cacheSize,
                cache_type: "cache",
                cache_mode: "writethrough",
                wipe_signatures: plan.wipe,
            };
        }
        if (plan.enableStaging) {
            extraPlan.staging_config = {
                source_kind: "vg_lv",
                lv_name: "lv_steam_staging",
                lv_size: sizing.stagingSize,
                mount_point: "/mnt/steam-staging",
                persist_fstab: true,
            };
            if (sizing.stagingOnSsd && plan.ssdDevice) {
                extraPlan.staging_config.pv_devices = [plan.ssdDevice];
            }
        }
        const args = [
            "storage-raid-setup",
            "--vg", plan.poolName,
            "--devices", plan.devices.join(","),
            "--raid-type", plan.raid,
            "--layout", "thinpool_master",
            "--pool-name", "thinpool_game",
            "--pool-size", sizing.poolSize,
            "--meta-size", sizing.metaSize,
            "--lv-name", plan.masterName,
            "--lv-size", plan.masterSize,
            "--filesystem", "gpt-ntfs",
            "--fs-label", plan.fsLabel,
            "--init-game-dirs",
            "--update-env-paths",
        ];
        if (plan.wipe) args.push("--wipe-signatures");
        if (Object.keys(extraPlan).length > 0) {
            args.push("--plan-json", JSON.stringify(extraPlan));
        }
        if (dryRun) args.push("--dry-run");
        return args;
    }

    function renderTourStep5() {
        const plan = buildTourPlan();
        const grid = el("dash-tour-review-summary");
        if (grid) {
            let aclSummary = plan.aclMode === "static" ? "Static initiator ACL" : "Open (LAN demo) mode";
            if (plan.aclMode === "static") {
                try {
                    const assigned = H.assignTourCloneInitiators(plan.cloneNames, plan.initiators);
                    aclSummary = plan.initiators
                        ? `Static ACL (${assigned.masterInitiators.join(", ")})`
                        : `Static ACL (auto per-PC: ${assigned.masterInitiators.slice(0, 3).join(", ")}${assigned.masterInitiators.length > 3 ? ", ..." : ""})`;
                } catch (_err) {
                    aclSummary = "Static ACL (check IQN)";
                }
            }
            const stagingDesc = !plan.enableStaging
                ? "Disabled"
                : plan.isZfs
                  ? "ZFS dataset (/mnt/steam-staging)"
                  : `ext4 LV ${plan.lvmSizing ? plan.lvmSizing.stagingSize : ""} (${plan.lvmSizing && plan.lvmSizing.stagingOnSsd ? "on SSD" : "on VG"})`;
            const items = [
                ["Storage Backend", plan.isZfs ? "OpenZFS ZVOLs (zfs)" : "LVM Thin Pool (lvm)"],
                ["Selected Disks", `${plan.devices.join(", ") || "(none)"}${plan.ssdDevice ? ` + SSD ${plan.ssdDevice}` : ""}`],
                ["Pool / Topology", `${plan.poolName} · ${plan.customVdevs ? "Custom mixed vdevs" : plan.raid.toUpperCase()}`],
                ["Master Game Drive", `${plan.masterName} (${plan.masterSize}, GPT + NTFS '${plan.fsLabel}')`],
                ["Steam Staging & Cache", `${stagingDesc} · ${plan.enableCache ? "SSD Cache ON" : (plan.isZfs ? "L1 RAM ARC" : "No SSD Cache")}`],
                ["PC Clones", plan.cloneNames.length ? `${plan.cloneNames.length} clone(s): ${plan.cloneNames.join(", ")}` : "None (create later)"],
                ["iSCSI Serving", `${plan.provisionMasterIscsi ? "Master standby + " : ""}${plan.cloneNames.length ? `${plan.cloneNames.length} clone target(s) (auto-serve on reboot)` : "no clone targets"} · ${aclSummary}`],
            ];
            grid.replaceChildren(
                ...items.map(([k, v]) => {
                    const div = document.createElement("div");
                    div.className = "tour-review-item";
                    const stEl = document.createElement("strong");
                    stEl.textContent = k;
                    const valEl = document.createElement("div");
                    valEl.textContent = v;
                    div.append(stEl, valEl);
                    return div;
                })
            );
        }
        const preview = el("dash-tour-preview-box");
        if (preview) {
            preview.hidden = true;
            preview.textContent = "";
        }
        const execList = el("dash-tour-exec-steps");
        if (execList && !dState.tourRunning) {
            execList.hidden = true;
            execList.replaceChildren();
        }
    }

    function renderTourStep6() {
        const sumEl = el("dash-tour-done-summary");
        const portalEl = el("dash-tour-portal-addr");
        const listEl = el("dash-tour-iqns-list");
        const hostName = window.location.hostname || "<NAS-IP>";
        if (portalEl) portalEl.textContent = `${hostName}:3260`;
        if (sumEl && dState.tourLastPoolSummary) {
            sumEl.textContent = dState.tourLastPoolSummary;
        }
        if (listEl) {
            const entries = [];
            if (dState.tourMasterIqn) {
                entries.push({
                    clone: "Master (Standby)",
                    iqn: dState.tourMasterIqn,
                    initiators: "",
                    isMaster: true,
                });
            }
            for (const entry of dState.tourCreatedIqns) {
                entries.push(entry);
            }
            if (!entries.length) {
                const p = document.createElement("span");
                p.className = "helper-text";
                p.textContent = "Master volume is ready. You can add PC clones anytime from the Clones tab.";
                listEl.replaceChildren(p);
            } else {
                listEl.replaceChildren(
                    ...entries.map((entry) => {
                        const row = document.createElement("div");
                        row.className = "tour-iqn-row";
                        const left = document.createElement("div");
                        const strong = document.createElement("strong");
                        strong.textContent = entry.clone;
                        const sep = document.createTextNode(" → ");
                        const code = document.createElement("code");
                        code.textContent = entry.iqn;
                        left.append(strong, sep, code);
                        if (entry.initiators) {
                            const initNote = document.createElement("div");
                            initNote.className = "helper-text";
                            initNote.textContent = `Allowed Initiator: ${entry.initiators}`;
                            left.appendChild(initNote);
                        }
                        const copyBtn = document.createElement("button");
                        copyBtn.type = "button";
                        copyBtn.className = "btn btn-xs btn-secondary";
                        copyBtn.textContent = "Copy IQN";
                        copyBtn.addEventListener("click", async () => {
                            try {
                                await navigator.clipboard.writeText(entry.iqn);
                                ctx.showToast(`Copied ${entry.iqn}`, "ok");
                            } catch (_err) {
                                ctx.showToast(entry.iqn, "info");
                            }
                        });
                        row.append(left, copyBtn);
                        return row;
                    })
                );
            }
        }
    }

    function renderTourStep(step) {
        dState.tourStep = Math.max(1, Math.min(6, step));
        ctx.setValidationMessage(el("dash-tour-msg"), "");
        renderTourStepper();
        if (dState.tourStep === 1) renderTourStep1();
        else if (dState.tourStep === 2) renderTourStep2();
        else if (dState.tourStep === 3) renderTourStep3();
        else if (dState.tourStep === 4) renderTourStep4();
        else if (dState.tourStep === 5) renderTourStep5();
        else if (dState.tourStep === 6) renderTourStep6();
    }

    function validateCurrentTourStep() {
        if (dState.tourStep === 2 && !dState.tourSelectedDevices.length) {
            ctx.setValidationMessage(el("dash-tour-msg"), "Select at least one available disk or partition before continuing.", "error");
            return false;
        }
        if (dState.tourStep === 4) {
            const plan = buildTourPlan();
            const check = H.validateTourPlan(plan, plan.selectedDevicesInfo);
            if (!check.ok) {
                ctx.setValidationMessage(el("dash-tour-msg"), check.errors[0], "error");
                return false;
            }
        }
        return true;
    }

    async function previewTourCommands() {
        const plan = buildTourPlan();
        const check = H.validateTourPlan(plan, plan.selectedDevicesInfo);
        const preview = el("dash-tour-preview-box");
        ctx.setValidationMessage(el("dash-tour-msg"), "");
        if (!check.ok) {
            ctx.setValidationMessage(el("dash-tour-msg"), `Configuration invalid: ${check.errors[0]}`, "error");
            return;
        }
        try {
            const res = await ctx.runApi(buildTourStackApiArgs(plan, true), { requireAdmin: false });
            const lines = Array.isArray(res.commands) ? res.commands.slice() : [];
            const assigned = plan.aclMode === "static"
                ? H.assignTourCloneInitiators(plan.cloneNames, plan.initiators)
                : null;
            if (plan.provisionMasterIscsi) {
                const initNote = assigned ? ` (initiators: ${assigned.masterInitiators.join(",")})` : "";
                lines.push(`# Step 2: Provision & save Master LIO iSCSI target (${plan.masterName}, unexposed standby${initNote})`);
            }
            for (const c of plan.cloneNames) {
                const cInitNote = assigned ? `, initiator: ${(assigned.perClone[c] || []).join(",")}` : "";
                lines.push(`# Step 3: Create clone '${c}' & serve over LIO iSCSI (ACL: ${plan.aclMode}${cInitNote})`);
            }
            if (plan.enableAutomation) {
                if (plan.cloneNames.length) {
                    lines.push(`# Step 4a: Install & enable nas-clone-watcher.service for ${plan.cloneNames.join(",")}`);
                } else {
                    lines.push("# Step 4a: Skip nas-clone-watcher.service (0 clones configured)");
                }
                lines.push("# Step 4b: Install & enable split update timers (steam, hoyo, garena)");
            }
            if (preview) {
                preview.textContent = lines.join("\n") || "(no commands)";
                preview.hidden = false;
            }
        } catch (err) {
            ctx.setValidationMessage(el("dash-tour-msg"), `Preview failed: ${H.formatCockpitError(err)}`, "error");
        }
    }

    async function executeTourBuild() {
        if (dState.tourRunning || ctx.state.busyAction) {
            return;
        }
        const plan = buildTourPlan();
        const check = H.validateTourPlan(plan, plan.selectedDevicesInfo);
        if (!check.ok) {
            ctx.setValidationMessage(el("dash-tour-msg"), `Cannot build: ${check.errors[0]}`, "error");
            return;
        }
        const assignedInitiators = plan.aclMode === "static"
            ? H.assignTourCloneInitiators(plan.cloneNames, plan.initiators)
            : null;

        const execList = el("dash-tour-exec-steps");
        const stepDefs = [
            {
                id: "stack",
                label: plan.isZfs
                    ? `Create ZFS Pool '${plan.poolName}', Master ZVOL & NTFS`
                    : `Create LVM RAID VG '${plan.poolName}', Thin Pool & Master NTFS`,
            },
        ];
        if (plan.provisionMasterIscsi) {
            stepDefs.push({ id: "master-iscsi", label: "Provision Master LIO iSCSI Target (standby)" });
        }
        for (const cname of plan.cloneNames) {
            stepDefs.push({ id: `clone:${cname}`, label: `Create & Serve PC Clone '${cname}' over iSCSI` });
        }
        if (plan.enableAutomation) {
            stepDefs.push({ id: "watcher", label: "Install & Enable Disconnect Watcher" });
            stepDefs.push({ id: "timers", label: "Install & Enable Split Update Timers (Steam, HoYoPlay, Garena)" });
        }

        const stepEls = Object.create(null);
        const stepStates = Object.create(null);
        if (execList) {
            execList.hidden = false;
            execList.replaceChildren(
                ...stepDefs.map((sd) => {
                    const li = document.createElement("li");
                    li.className = "tour-exec-item";
                    const lbl = document.createElement("span");
                    lbl.textContent = sd.label;
                    const pill = ctx.createPill("Pending", "neutral");
                    li.append(lbl, pill);
                    stepEls[sd.id] = { li, pill };
                    stepStates[sd.id] = "pending";
                    return li;
                })
            );
        }

        const markStep = (id, text, variant, stateTag) => {
            if (stateTag) stepStates[id] = stateTag;
            if (stepEls[id] && stepEls[id].pill) {
                ctx.setPill(stepEls[id].pill, text, variant);
            }
        };

        let currentStepId = "";
        dState.tourRunning = true;
        ctx.state.busyAction = true;
        dState.tourCreatedIqns = [];
        dState.tourMasterIqn = "";
        ctx.setValidationMessage(el("dash-tour-msg"), "");
        renderTourStepper();
        if (typeof ctx.renderAll === "function") {
            ctx.renderAll();
        }

        try {
            // 1. Provision storage stack + master NTFS + staging + cache + .env
            currentStepId = "stack";
            markStep("stack", "Running...", "info", "running");
            await ctx.runApi(buildTourStackApiArgs(plan, false), { requireAdmin: true });
            markStep("stack", "Done", "ok", "done");

            // 2. Master iSCSI standby
            if (plan.provisionMasterIscsi) {
                currentStepId = "master-iscsi";
                markStep("master-iscsi", "Running...", "info", "running");
                const mArgs = [
                    "provision-master-iscsi",
                    "--acl-mode", plan.aclMode,
                ];
                if (assignedInitiators && assignedInitiators.masterInitiators.length > 0) {
                    mArgs.push("--initiators", assignedInitiators.masterInitiators.join(","));
                }
                const mRes = await ctx.runApi(mArgs, { requireAdmin: true });
                dState.tourMasterIqn = (mRes && (mRes.target_iqn || (mRes.iscsi && mRes.iscsi.target_iqn))) || "";
                markStep("master-iscsi", "Done", "ok", "done");
            }

            // 3. Create & serve each PC clone (replace default list on first clone to prevent phantom clones)
            for (let idx = 0; idx < plan.cloneNames.length; idx += 1) {
                const cname = plan.cloneNames[idx];
                currentStepId = `clone:${cname}`;
                markStep(currentStepId, "Running...", "info", "running");
                const cArgs = [
                    "add-clone",
                    "--clone", cname,
                    "--acl-mode", plan.aclMode,
                ];
                if (idx === 0) {
                    cArgs.push("--replace-clones");
                }
                const cloneInitList = assignedInitiators ? (assignedInitiators.perClone[cname] || []) : [];
                if (cloneInitList.length > 0) {
                    cArgs.push("--initiators", cloneInitList.join(","));
                }
                const cRes = await ctx.runApi(cArgs, { requireAdmin: true });
                const iqn = (cRes && cRes.iscsi && cRes.iscsi.target_iqn) || "(served)";
                dState.tourCreatedIqns.push({
                    clone: cname,
                    iqn,
                    initiators: cloneInitList.join(", "),
                });
                markStep(currentStepId, "Serving", "ok", "done");
            }

            // 4. Enable Disconnect Watcher & Split Update Timers
            if (plan.enableAutomation) {
                currentStepId = "watcher";
                if (plan.cloneNames.length > 0) {
                    markStep("watcher", "Running...", "info", "running");
                    const wArgs = [
                        "save-watcher",
                        "--action", "install",
                        "--clones", plan.cloneNames.join(","),
                    ];
                    await ctx.runApi(wArgs, { requireAdmin: true });
                    markStep("watcher", "Done", "ok", "done");
                } else {
                    markStep("watcher", "Skipped (no clones)", "neutral", "done");
                }

                currentStepId = "timers";
                markStep("timers", "Running...", "info", "running");
                for (const t of ["steam", "hoyo", "garena"]) {
                    await ctx.runApi(["save-schedule", "--target", t, "--action", "install"], { requireAdmin: true });
                }
                markStep("timers", "Done", "ok", "done");
            }

            dState.tourLastPoolSummary = `${plan.isZfs ? "OpenZFS" : "LVM"} pool '${plan.poolName}' with Master '${plan.masterName}' and ${dState.tourCreatedIqns.length} PC clone(s) ready!`;
            ctx.showToast("Guided NAS setup completed successfully!", "ok");
            await ctx.refreshStatus({ quiet: true });
            await ctx.loadStorageStatus({ quiet: true });
            if (typeof ctx.restartStorageIoStream === "function") {
                ctx.state.storageIoVgInitialized = false;
                ctx.restartStorageIoStream();
            }
            dState.tourRunning = false;
            ctx.state.busyAction = false;
            renderTourStep(6);
            if (typeof ctx.renderAll === "function") {
                ctx.renderAll();
            }
        } catch (err) {
            if (currentStepId) {
                markStep(currentStepId, "Failed", "danger", "failed");
            }
            for (const sd of stepDefs) {
                if (stepStates[sd.id] === "pending") {
                    markStep(sd.id, "Aborted", "neutral", "aborted");
                }
            }
            dState.tourRunning = false;
            ctx.state.busyAction = false;
            await Promise.allSettled([
                ctx.refreshStatus({ quiet: true }),
                ctx.loadStorageStatus({ quiet: true }),
            ]);
            renderTourStepper();
            if (typeof ctx.renderAll === "function") {
                ctx.renderAll();
            }
            const msg = H.formatCockpitError(err);
            ctx.setValidationMessage(el("dash-tour-msg"), `Setup stopped: ${msg}`, "error");
            ctx.showToast(`Guided setup failed: ${msg}`, "error");
        }
    }

    // -----------------------------------------------------------------------
    // Event Binding & Initialization
    // -----------------------------------------------------------------------

    function bindDashboardEvents() {
        const openTourBtn = el("btn-dash-open-tour");
        if (openTourBtn) {
            openTourBtn.addEventListener("click", () => {
                if (dState.tourOpen) closeTour();
                else openTour(1);
            });
        }
        const closeTourBtn = el("btn-tour-close");
        if (closeTourBtn) closeTourBtn.addEventListener("click", closeTour);

        const prevBtn = el("btn-tour-prev");
        if (prevBtn) {
            prevBtn.addEventListener("click", () => {
                if (dState.tourStep > 1) renderTourStep(dState.tourStep - 1);
            });
        }
        const nextBtn = el("btn-tour-next");
        if (nextBtn) {
            nextBtn.addEventListener("click", () => {
                if (!validateCurrentTourStep()) return;
                if (dState.tourStep < 5) renderTourStep(dState.tourStep + 1);
            });
        }
        const runBtn = el("btn-tour-run");
        if (runBtn) runBtn.addEventListener("click", executeTourBuild);

        const dryBtn = el("btn-tour-dry-run");
        if (dryBtn) dryBtn.addEventListener("click", previewTourCommands);

        const confirmCb = el("tour-confirm-wipe");
        if (confirmCb) {
            confirmCb.addEventListener("change", () => renderTourStepper());
        }

        const setupModeBtn = el("btn-tour-setup-mode");
        if (setupModeBtn) {
            setupModeBtn.addEventListener("click", () => {
                if (ctx && typeof ctx.openStorageSetupModeModal === "function") {
                    ctx.openStorageSetupModeModal("enter");
                }
            });
        }
        const partBtn = el("btn-tour-open-partitioner");
        if (partBtn) {
            partBtn.addEventListener("click", () => {
                if (ctx && typeof ctx.openStoragePartPlanModal === "function") {
                    ctx.openStoragePartPlanModal("");
                }
            });
        }
        const reloadDisksBtn = el("btn-tour-reload-disks");
        if (reloadDisksBtn) {
            reloadDisksBtn.addEventListener("click", async () => {
                await ctx.loadStorageStatus({ quiet: false });
                renderTourStep2();
            });
        }
        const stepper = el("dash-tour-stepper");
        if (stepper) {
            const jumpToStep = (target) => {
                if (dState.tourRunning || dState.tourStep >= 6) return;
                const li = target && target.closest ? target.closest(".tour-step-item") : null;
                if (!li) return;
                const stepNum = Number(li.dataset.tourStep);
                if (Number.isFinite(stepNum) && stepNum >= 1 && stepNum < dState.tourStep) {
                    renderTourStep(stepNum);
                }
            };
            stepper.addEventListener("click", (ev) => jumpToStep(ev.target));
            stepper.addEventListener("keydown", (ev) => {
                if (ev.key === "Enter" || ev.key === " ") {
                    ev.preventDefault();
                    jumpToStep(ev.target);
                }
            });
        }

        const ssdSel = el("dash-tour-ssd-select");
        if (ssdSel) {
            ssdSel.addEventListener("change", () => {
                dState.tourSsdDevice = ssdSel.value || "";
                resetTourWipeConfirmation();
                renderTourStep2();
            });
        }

        const zfsCard = el("btn-tour-backend-zfs");
        if (zfsCard) {
            zfsCard.addEventListener("click", () => {
                dState.tourBackend = "zfs";
                dState.tourBackendUserChosen = true;
                dState.tourRaidUserChosen = false;
                resetTourWipeConfirmation();
                renderTourStep3();
            });
        }
        const lvmCard = el("btn-tour-backend-lvm");
        if (lvmCard) {
            lvmCard.addEventListener("click", () => {
                dState.tourBackend = "lvm";
                dState.tourBackendUserChosen = true;
                dState.tourRaidUserChosen = false;
                resetTourWipeConfirmation();
                renderTourStep3();
            });
        }

        const poolInput = el("tour-pool-name");
        if (poolInput) {
            poolInput.addEventListener("input", () => {
                poolInput.dataset.userEdited = "1";
            });
        }
        const raidSel = el("tour-raid-select");
        if (raidSel) {
            raidSel.addEventListener("change", () => {
                dState.tourRaidUserChosen = true;
                updateTourCapacityPreview();
            });
        }
        const stagingCb = el("tour-enable-staging");
        if (stagingCb) stagingCb.addEventListener("change", updateTourCapacityPreview);
        const cacheCb = el("tour-enable-cache");
        if (cacheCb) cacheCb.addEventListener("change", updateTourCapacityPreview);

        const customCb = el("tour-zfs-custom-autogroup");
        if (customCb) {
            customCb.addEventListener("change", () => {
                customCb.dataset.userTouched = "1";
            });
        }

        const cloneCount = el("tour-clone-count");
        const cloneNames = el("tour-clone-names");
        if (cloneCount && cloneNames) {
            cloneCount.addEventListener("input", () => {
                cloneNames.value = H.generateDefaultCloneNames(cloneCount.value, "lv_game_pc").join(",");
                updateTourInitiatorsPreview();
            });
            cloneNames.addEventListener("input", () => {
                const count = cloneNames.value
                    .split(",")
                    .map((s) => s.trim())
                    .filter(Boolean).length;
                cloneCount.value = String(Math.min(16, count));
                updateTourInitiatorsPreview();
            });
        }
        const aclSel = el("tour-acl-mode");
        if (aclSel) aclSel.addEventListener("change", syncTourAclVisibility);
        const initInput = el("tour-initiators");
        if (initInput) initInput.addEventListener("input", updateTourInitiatorsPreview);

        // Tour step 6 navigation buttons
        const navMap = [
            ["btn-tour-go-steam", "steam"],
            ["btn-tour-go-hoyo", "hoyo"],
            ["btn-tour-go-garena", "garena"],
            ["btn-tour-go-clones", "clones"],
            ["btn-dash-open-storage", "storage"],
            ["btn-dash-open-clones", "clones"],
            ["btn-dash-open-ai", "ai-advisor"],
            ["btn-dash-open-logs", "updates"],
        ];
        for (const [btnId, tab] of navMap) {
            const btn = el(btnId);
            if (btn) {
                btn.addEventListener("click", () => {
                    if (btnId.startsWith("btn-tour-")) closeTour();
                    ctx.switchTab(tab, true);
                });
            }
        }
        const finishBtn = el("btn-tour-finish");
        if (finishBtn) finishBtn.addEventListener("click", closeTour);

        const missingServingList = el("dash-iscsi-missing-list");
        if (missingServingList) {
            missingServingList.addEventListener("click", (ev) => {
                const target = ev.target && ev.target.closest
                    ? ev.target.closest("[data-clone-lv]")
                    : null;
                if (!target) return;
                const cloneLv = target.dataset.cloneLv || "";
                ctx.switchTab("clones", true);
                if (cloneLv && typeof ctx.openCloneServeModal === "function") {
                    ctx.openCloneServeModal(cloneLv, { preferInitiator: true });
                }
            });
        }

        const openHealthBtn = el("btn-dash-open-health");
        if (openHealthBtn) {
            openHealthBtn.addEventListener("click", () => {
                ctx.switchTab("storage", true);
                window.setTimeout(() => {
                    const card = el("storage-health-card");
                    if (card && card.scrollIntoView) card.scrollIntoView({ behavior: "smooth" });
                }, 120);
            });
        }

        // Disk IO chart controls
        const bwBtn = el("btn-dash-io-mode-bw");
        const iopsBtn = el("btn-dash-io-mode-iops");
        const setIoMode = (mode) => {
            dState.ioMode = mode;
            if (bwBtn) bwBtn.classList.toggle("is-active", mode === "bw");
            if (iopsBtn) iopsBtn.classList.toggle("is-active", mode === "iops");
            if (dState.ioHistory.length) {
                renderDiskIoKpis(dState.ioHistory[dState.ioHistory.length - 1]);
            }
            drawDiskIoChart();
        };
        if (bwBtn) bwBtn.addEventListener("click", () => setIoMode("bw"));
        if (iopsBtn) iopsBtn.addEventListener("click", () => setIoMode("iops"));

        const ioToggle = el("btn-dash-io-toggle");
        if (ioToggle) {
            ioToggle.addEventListener("click", () => {
                ctx.toggleStorageIoPause();
                updateDiskIoHeaderBadges();
            });
        }
        const cloneIoToggle = el("btn-dash-clone-io-pause");
        if (cloneIoToggle) {
            cloneIoToggle.addEventListener("click", () => {
                if (ctx && typeof ctx.toggleCloneIoPause === "function") {
                    ctx.toggleCloneIoPause();
                }
            });
        }
        const cloneIoClonesBtn = el("btn-dash-clone-io-open-clones");
        if (cloneIoClonesBtn) {
            cloneIoClonesBtn.addEventListener("click", () => {
                if (ctx && typeof ctx.switchTab === "function") {
                    ctx.switchTab("clones", true);
                }
            });
        }

        // Task & quick action buttons
        const dashUpdateBtn = el("btn-dash-update-now");
        if (dashUpdateBtn) {
            dashUpdateBtn.addEventListener("click", () => {
                ctx.triggerForceUpdate({
                    phases: ["hoyo", "steam", "garena"],
                    dryRun: false,
                    noFstrim: false,
                    cloneMode: "follow",
                });
            });
        }
        const dashRefreshBtn = el("btn-dash-refresh-clones");
        if (dashRefreshBtn) {
            dashRefreshBtn.addEventListener("click", () => ctx.confirmForceRefresh(null, false));
        }
        const dashRefreshIdleBtn = el("btn-dash-refresh-idle");
        if (dashRefreshIdleBtn) {
            dashRefreshIdleBtn.addEventListener("click", () => ctx.confirmForceRefresh(null, false));
        }
        const dashTaskLogs = el("btn-dash-task-logs");
        if (dashTaskLogs) {
            dashTaskLogs.addEventListener("click", () => {
                ctx.switchTab("updates", true);
                if (ctx.dom["log-source-select"]) ctx.dom["log-source-select"].value = "active";
                if (ctx.dom["log-follow-toggle"]) ctx.dom["log-follow-toggle"].checked = true;
                ctx.loadSelectedLogSource();
            });
        }
        const dashTaskCancel = el("btn-dash-task-cancel");
        if (dashTaskCancel) {
            dashTaskCancel.addEventListener("click", () => {
                const st = getStatus() || {};
                ctx.confirmCancelActiveJob(H.buildJobProgressModel(st.active_job, st.job_progress));
            });
        }

        bindChartHover();
    }

    function init(context) {
        ctx = context;
        bindDashboardEvents();
    }

    window.NasDashboardUi = {
        init,
        renderDashboard,
        pushDiskIoSample,
        showDiskIoError,
        updateDiskIoHeaderBadges,
        pushCloneIoSample,
        showCloneIoError,
        renderCloneSuggestions,
        openTour,
        closeTour,
        resetIoHistory() {
            dState.ioHistory = [];
            dState.ioHoverIdx = -1;
            drawDiskIoChart();
        },
    };
}());
