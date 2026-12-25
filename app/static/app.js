(() => {
  const state = {
    cases: [],
    selectedId: null,
    detail: null,
    viewMode: "raw", // "raw" | "redacted"
    searchTimer: null,
  };

  const $ = (id) => document.getElementById(id);

  function showToast(message, duration = 3000) {
    const el = $("toast");
    el.textContent = message;
    el.classList.remove("hidden");
    clearTimeout(showToast._timer);
    showToast._timer = setTimeout(() => el.classList.add("hidden"), duration);
  }

  function escapeHtml(text) {
    return String(text ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function highlightRedactionTokens(text) {
    return escapeHtml(text).replace(
      /&lt;(PHONE|ADDR_LINE1|LANDMARK|PINCODE)&gt;/g,
      '<span class="pii-token">&lt;$1&gt;</span>'
    );
  }

  async function api(url, opts = {}) {
    const res = await fetch(url, {
      headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
      ...opts,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.detail || `Request failed (${res.status})`);
    }
    return data;
  }

  function formatStatus(status) {
    const labels = {
      new: "New",
      awaiting_customer: "Awaiting Reply",
      awaiting_confirmation: "Confirm Pending",
      rescued: "Rescued",
      rto_marked: "RTO Marked",
      opted_out: "Opted Out",
      closed_polite: "Closed Polite",
      escalated_ops: "Escalated Ops",
    };
    return labels[status] || status;
  }

  async function refreshHealthAndMetrics() {
    const [health, metrics] = await Promise.all([api("/api/health"), api("/api/metrics")]);

    $("tms-mode-label").textContent = `TMS: ${health.tms_mode.toUpperCase()}`;
    const rl = health.rate_limit || {};
    $("ratelimit-label").textContent = `${rl.used_last_min ?? 0}/${rl.limit_per_min ?? 25} rpm`;
    $("llm-mode-label").textContent = health.llm_mode === "gemini" ? `LLM: ${health.llm_model}` : "LLM: local fallback";
    $("pii-leak-label").textContent = `${health.pii_leaks_detected} PII leaks`;

    const c = metrics.counts;
    const k = metrics.kpis;
    const u = metrics.unit_economics;

    $("kpi-rescued").textContent = `${c.rescued} / ${c.total_cases}`;
    $("kpi-counts-sub").textContent = `${c.awaiting} active · ${c.rto_marked} RTO · ${c.opted_out} STOP`;

    $("kpi-rto").textContent = `${k.projected_rto_pct.toFixed(1)}%`;
    $("kpi-sla").textContent = `${k.outreach_sla_pct.toFixed(0)}% <30m`;
    $("kpi-res-time").textContent = `Median resolve: ${k.median_resolution_min.toFixed(1)} min`;

    $("kpi-cost-rescue").textContent = `₹${u.projected_cost_per_rescue_inr.toFixed(2)}`;
    $("kpi-cost-rescue").classList.toggle("text-teal", u.within_cap);
    $("kpi-cost-rescue").classList.toggle("text-red", !u.within_cap);
    $("kpi-cost-breakdown").textContent = `LLM ₹${u.projected_llm_cost_inr.toFixed(2)} + WA ₹${u.whatsapp_unit_inr.toFixed(2)} + ₹${u.infra_unit_inr.toFixed(2)} infra`;

    $("kpi-savings").textContent = `₹${Math.round(u.freight_saved_inr).toLocaleString("en-IN")}`;
    if (metrics.eval_summary) {
      const es = metrics.eval_summary;
      $("kpi-eval-badge").textContent = `Eval: ${es.passed_cases}/${es.total_cases} (${es.accuracy_pct}%) · ₹${Number(es.projected_cost_per_rescue_inr).toFixed(2)}/rescue`;
    } else {
      $("kpi-eval-badge").textContent = "Run eval/run_eval.py to populate";
    }
  }

  async function refreshQueue() {
    const params = new URLSearchParams();
    const status = $("filter-status").value;
    const lang = $("filter-lang").value;
    const reason = $("filter-reason").value;
    const q = $("filter-search").value.trim();
    if (status && status !== "all") params.set("status", status);
    if (lang && lang !== "all") params.set("language", lang);
    if (reason && reason !== "all") params.set("reason_code", reason);
    if (q) params.set("q", q);

    const data = await api(`/api/cases?${params.toString()}`);
    state.cases = data.cases || [];
    $("queue-count").textContent = String(state.cases.length);

    const list = $("queue-list");
    if (!state.cases.length) {
      list.innerHTML = `<div class="empty-state">No matching NDR cases. Click <strong>Sync TMS Feed</strong> or <strong>+ Spawn Sandbox NDR</strong>.</div>`;
      return;
    }

    list.innerHTML = state.cases
      .map((c) => {
        const selected = c.ndr_id === state.selectedId ? "selected" : "";
        const lang = (c.detected_language || c.preferred_language || "en").toUpperCase();
        const reasonShort = (c.reason_code || "").replace("CUSTOMER_", "").replace("_REQUESTED", "");
        return `
          <button type="button" class="queue-item ${selected}" data-ndr-id="${escapeHtml(c.ndr_id)}">
            <div class="q-top">
              <span class="q-name">${escapeHtml(c.customer_name || "Customer")}</span>
              <span class="status-pill pill-${escapeHtml(c.status)}">${escapeHtml(formatStatus(c.status))}</span>
            </div>
            <div class="q-sub mono">
              <span>${escapeHtml(c.awb)}</span>
              <span>₹${Math.round(c.cod_amount || 0)}</span>
            </div>
            <div class="q-tags">
              <span class="tag-pill">${escapeHtml(lang)}</span>
              <span class="tag-pill">${escapeHtml(reasonShort)}</span>
              <span class="tag-pill">${escapeHtml(c.address_city || "")}</span>
              ${c.source === "sandbox_spawn" ? '<span class="tag-pill tag-spawn">LIVE SPAWN</span>' : ""}
              ${c.human_takeover ? '<span class="tag-pill tag-takeover">HUMAN</span>' : ""}
            </div>
          </button>`;
      })
      .join("");

    list.querySelectorAll(".queue-item").forEach((btn) => {
      btn.addEventListener("click", () => selectCase(btn.dataset.ndrId));
    });

    if (!state.selectedId && state.cases.length) {
      selectCase(state.cases[0].ndr_id);
    }
  }

  async function selectCase(ndrId) {
    state.selectedId = ndrId;
    document.querySelectorAll(".queue-item").forEach((el) => {
      el.classList.toggle("selected", el.dataset.ndrId === ndrId);
    });
    const detail = await api(`/api/cases/${encodeURIComponent(ndrId)}`);
    state.detail = detail;
    renderDetail();
  }

  function renderDetail() {
    const d = state.detail;
    if (!d) return;
    const c = d.case;

    $("active-customer-name").textContent = c.customer_name || "Customer";
    const statusPill = $("active-status-pill");
    statusPill.textContent = formatStatus(c.status);
    statusPill.className = `status-pill pill-${c.status}`;

    const langPill = $("active-lang-pill");
    langPill.textContent = (c.detected_language || c.preferred_language || "en").toUpperCase();
    langPill.classList.remove("hidden");

    $("active-case-meta").textContent = `${c.awb} · ${c.brand || "Brand"} · ${c.reason_code} · ${c.payment_mode} ₹${Math.round(c.cod_amount || 0)}`;

    $("btn-takeover").classList.toggle("hidden", c.human_takeover);
    $("btn-handback").classList.toggle("hidden", !c.human_takeover);
    $("takeover-banner").classList.toggle("hidden", !c.human_takeover);
    $("optout-banner").classList.toggle("hidden", !c.opted_out);
    $("audit-banner").classList.toggle("hidden", state.viewMode !== "redacted");

    const canSendOp = !c.opted_out;
    $("operator-input").disabled = !canSendOp;
    $("btn-operator-send").disabled = !canSendOp;
    $("btn-sim-send").disabled = false;
    $("btn-sim-noreply").disabled = false;

    // Messages
    const msgWrap = $("chat-messages");
    const msgs = d.messages || [];
    if (!msgs.length) {
      msgWrap.innerHTML = `<div class="empty-state">No messages recorded yet.</div>`;
    } else {
      msgWrap.innerHTML = msgs
        .map((m) => {
          const content = state.viewMode === "redacted" ? m.redacted_text : m.raw_text;
          const rendered = state.viewMode === "redacted" ? highlightRedactionTokens(content) : escapeHtml(content);
          const who = m.sender === "ai" ? "AI Agent" : m.sender === "operator" ? "Desk Operator" : m.sender === "customer" ? "Customer" : "System";
          const intentTag = m.intent ? ` · ${m.intent}` : "";
          const ts = (m.created_at || "").slice(11, 19);
          return `
            <div class="msg-row ${escapeHtml(m.sender)}">
              <div class="msg-bubble">${rendered}</div>
              <div class="msg-meta">${escapeHtml(who)}${escapeHtml(intentTag)} · ${escapeHtml(ts)}</div>
            </div>`;
        })
        .join("");
      msgWrap.scrollTop = msgWrap.scrollHeight;
    }

    // Shipment KV in manual actions tab
    $("shipment-kv").innerHTML = `
      <div><strong>NDR ID:</strong> <span class="mono">${escapeHtml(c.ndr_id)}</span></div>
      <div><strong>Phone:</strong> <span class="mono">${escapeHtml(state.viewMode === "redacted" ? "<PHONE>" : c.customer_phone || "—")}</span></div>
      <div><strong>Address:</strong> ${escapeHtml(state.viewMode === "redacted" ? "<ADDR_LINE1>, " + (c.address_city || "") + " <PINCODE>" : `${c.address_line1 || ""}, ${c.address_city || ""} ${c.address_pincode || ""}`)}</div>
      <div><strong>Resolution:</strong> ${escapeHtml(c.resolution_action || "Pending")} ${c.rejected_pincodes?.length ? `· Rejected pins: ${escapeHtml(c.rejected_pincodes.join(", "))}` : ""}</div>
    `;

    // Audit lists
    const writes = d.tms_writes || [];
    $("tms-writes-list").innerHTML = writes.length
      ? writes
          .map(
            (w) => `
          <div class="audit-card">
            <div class="q-top">
              <strong>${escapeHtml(w.operation.toUpperCase())}</strong>
              <span class="status-pill ${w.status === "succeeded" ? "pill-rescued" : "pill-opted_out"}">${escapeHtml(w.status)} (HTTP ${w.http_status ?? "—"})</span>
            </div>
            <div class="mono" style="margin-top:3px;font-size:10px;color:#64748b">Key: ${escapeHtml(w.idempotency_key)} · Attempts: ${w.attempts}</div>
            <pre>${escapeHtml(JSON.stringify(w.request, null, 2))}</pre>
          </div>`
          )
          .join("")
      : `<div class="empty-state">No TMS writes for this case yet.</div>`;

    const audits = d.llm_audits || [];
    $("llm-audits-list").innerHTML = audits.length
      ? audits
          .map(
            (a) => `
          <div class="audit-card">
            <div class="q-top">
              <strong>${escapeHtml(a.provider)}</strong>
              <span class="status-pill ${a.pii_leak_detected ? "pill-opted_out" : "pill-rescued"}">${a.pii_leak_detected ? "PII LEAK!" : "ZERO PII"}</span>
            </div>
            <div class="mono" style="margin-top:3px;font-size:10px;color:#64748b">Proj tokens: ${a.input_tokens || "—"}in/${a.output_tokens || "—"}out · ₹${Number(a.projected_cost_inr).toFixed(5)}</div>
            <pre>${highlightRedactionTokens(a.prompt_redacted)}</pre>
          </div>`
          )
          .join("")
      : `<div class="empty-state">No LLM prompts logged yet.</div>`;
  }

  async function reloadAll(keepSelection = true) {
    await Promise.all([refreshHealthAndMetrics(), refreshQueue()]);
    if (keepSelection && state.selectedId) {
      await selectCase(state.selectedId);
    }
  }

  function wireEvents() {
    // Filter listeners
    ["filter-status", "filter-lang", "filter-reason"].forEach((id) =>
      $(id).addEventListener("change", refreshQueue)
    );
    $("filter-search").addEventListener("input", () => {
      clearTimeout(state.searchTimer);
      state.searchTimer = setTimeout(refreshQueue, 200);
    });

    // PII Audit Toggle
    $("toggle-raw").addEventListener("click", () => {
      state.viewMode = "raw";
      $("toggle-raw").classList.add("active");
      $("toggle-redacted").classList.remove("active");
      renderDetail();
    });
    $("toggle-redacted").addEventListener("click", () => {
      state.viewMode = "redacted";
      $("toggle-redacted").classList.add("active");
      $("toggle-raw").classList.remove("active");
      renderDetail();
    });

    // Tabs
    document.querySelectorAll(".side-tab").forEach((tab) => {
      tab.addEventListener("click", () => {
        document.querySelectorAll(".side-tab").forEach((t) => t.classList.remove("active"));
        document.querySelectorAll(".side-panel").forEach((p) => p.classList.remove("active"));
        tab.classList.add("active");
        $(`panel-${tab.dataset.tab}`).classList.add("active");
      });
    });

    // Sync TMS feed
    $("btn-sync-tms").addEventListener("click", async () => {
      $("btn-sync-tms").disabled = true;
      $("btn-sync-tms").textContent = "Syncing…";
      try {
        const res = await api("/api/tms/sync?max_pages=1&auto_outreach_limit=15", { method: "POST" });
        showToast(`Synced ${res.events_seen} events (${res.new_cases_inserted} new, ${res.outreach_sent} outreach sent)`);
        await reloadAll(true);
      } catch (err) {
        showToast(`Sync failed: ${err.message}`, 4500);
      } finally {
        $("btn-sync-tms").disabled = false;
        $("btn-sync-tms").textContent = "Sync TMS Feed";
      }
    });

    // Spawn Sandbox NDR modal
    const modal = $("spawn-modal");
    $("btn-open-spawn").addEventListener("click", () => modal.showModal());
    $("btn-close-spawn").addEventListener("click", () => modal.close());
    $("btn-cancel-spawn").addEventListener("click", () => modal.close());
    $("spawn-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      $("btn-submit-spawn").disabled = true;
      try {
        const res = await api("/api/tms/spawn-ndr", {
          method: "POST",
          body: JSON.stringify({
            customer_name: $("spawn-name").value.trim() || "Aarav Mehta",
            reason_code: $("spawn-reason").value,
            language: $("spawn-lang").value,
          }),
        });
        modal.close();
        showToast(`Spawned live NDR ${res.ndr_id} (${res.awb})`);
        state.selectedId = res.ndr_id;
        await reloadAll(true);
      } catch (err) {
        showToast(`Spawn failed: ${err.message}`, 4500);
      } finally {
        $("btn-submit-spawn").disabled = false;
      }
    });

    // Takeover / Handback
    $("btn-takeover").addEventListener("click", async () => {
      if (!state.selectedId) return;
      await api(`/api/cases/${encodeURIComponent(state.selectedId)}/takeover`, { method: "POST" });
      showToast("Human takeover active — AI paused");
      await reloadAll(true);
    });
    $("btn-handback").addEventListener("click", async () => {
      if (!state.selectedId) return;
      await api(`/api/cases/${encodeURIComponent(state.selectedId)}/handback`, { method: "POST" });
      showToast("Conversation handed back to AI");
      await reloadAll(true);
    });

    // Operator reply
    $("operator-composer").addEventListener("submit", async (e) => {
      e.preventDefault();
      const text = $("operator-input").value.trim();
      if (!text || !state.selectedId) return;
      try {
        await api(`/api/cases/${encodeURIComponent(state.selectedId)}/operator-reply`, {
          method: "POST",
          body: JSON.stringify({ text }),
        });
        $("operator-input").value = "";
        await reloadAll(true);
      } catch (err) {
        showToast(err.message, 4000);
      }
    });

    // Customer simulator presets
    document.querySelectorAll("#sim-presets .chip-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        $("sim-input").value = btn.dataset.msg;
      });
    });

    $("sim-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const text = $("sim-input").value.trim();
      if (!text || !state.selectedId) return;
      $("btn-sim-send").disabled = true;
      try {
        const res = await api(`/api/cases/${encodeURIComponent(state.selectedId)}/simulate-customer`, {
          method: "POST",
          body: JSON.stringify({ text }),
        });
        $("sim-input").value = "";
        showToast(`Agent outcome: ${res.action}`);
        await reloadAll(true);
      } catch (err) {
        showToast(`Simulation error: ${err.message}`, 4500);
      } finally {
        $("btn-sim-send").disabled = false;
      }
    });

    $("btn-sim-noreply").addEventListener("click", async () => {
      if (!state.selectedId) return;
      const res = await api(`/api/cases/${encodeURIComponent(state.selectedId)}/simulate-customer`, {
        method: "POST",
        body: JSON.stringify({ trigger_no_reply: true }),
      });
      showToast(`No-reply handler: ${res.action}`);
      await reloadAll(true);
    });

    // Manual TMS Actions
    $("manual-reattempt-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!state.selectedId) return;
      try {
        const res = await api(`/api/cases/${encodeURIComponent(state.selectedId)}/manual-action`, {
          method: "POST",
          body: JSON.stringify({
            action: "reattempt",
            day_offset: Number($("man-day-offset").value),
            slot: $("man-slot").value,
          }),
        });
        showToast(`Re-attempt written: ${res.case.resolution_payload.date} (${res.case.resolution_payload.slot})`);
        await reloadAll(true);
      } catch (err) {
        showToast(err.message, 4500);
      }
    });

    $("btn-check-pin").addEventListener("click", async () => {
      const pin = $("man-pincode").value.trim();
      if (!pin) return;
      const out = $("pin-check-result");
      try {
        const res = await api(`/api/pincodes/${encodeURIComponent(pin)}`);
        out.textContent = res.valid && res.serviceable ? `✓ ${pin} serviceable` : `✕ ${pin} invalid/unserviceable`;
        out.style.color = res.valid && res.serviceable ? "#15803d" : "#b91c1c";
      } catch (err) {
        out.textContent = err.message;
        out.style.color = "#b91c1c";
      }
    });

    $("manual-address-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!state.selectedId) return;
      try {
        await api(`/api/cases/${encodeURIComponent(state.selectedId)}/manual-action`, {
          method: "POST",
          body: JSON.stringify({
            action: "address_update",
            line1: $("man-line1").value.trim(),
            landmark: $("man-landmark").value.trim(),
            pincode: $("man-pincode").value.trim(),
          }),
        });
        showToast("Address updated in TMS");
        await reloadAll(true);
      } catch (err) {
        showToast(err.message, 4500);
      }
    });

    [
      ["btn-man-prepaid", "prepaid", "Switched shipment to prepaid"],
      ["btn-man-rto", "rto", "Marked shipment for RTO"],
      ["btn-man-optout", "opt_out", "Enforced STOP opt-out in TMS"],
    ].forEach(([id, action, msg]) => {
      $(id).addEventListener("click", async () => {
        if (!state.selectedId) return;
        try {
          await api(`/api/cases/${encodeURIComponent(state.selectedId)}/manual-action`, {
            method: "POST",
            body: JSON.stringify({ action }),
          });
          showToast(msg);
          await reloadAll(true);
        } catch (err) {
          showToast(err.message, 4500);
        }
      });
    });
  }

  wireEvents();
  reloadAll(false).catch((err) => showToast(`Init error: ${err.message}`, 5000));
})();
