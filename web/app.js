/* PeerQuad Real-App Frontend (PWA + Desktop/Mobile Responsive Shell) */

const state = {
  overview: null,
  currentUser: null,
  studentProfile: null,
  trustScoreDetail: null,
  consents: [],
  loans: [],
  notifications: [],
  shortlistPreview: [],
  recon: null,
  makerChecker: [],
  grievances: [],
  incidents: null,
  ledger: null,
  activeTab: "overview",
  deferredInstallPrompt: null,
};

const GRADE_APR_BPS = { A: 1400, B: 1800, C: 2100, D: 2400 };
const LIFECYCLE_STEPS = ["REQUESTED", "MATCHED", "LENDER_APPROVED", "ESIGNED", "ESCROW_FUNDED", "DISBURSED", "REPAID"];

const KYC_TIER_INFO = {
  TIER_1_LIGHT: { label: "Tier 1 Light", short: "Tier 1 · UPI Only", maxPaise: 300000, badgeClass: "badge-amber" },
  TIER_2_BANK: { label: "Tier 2 Bank", short: "Tier 2 · Bank Verified", maxPaise: 1000000, badgeClass: "badge-blue" },
  TIER_3_FULL: { label: "Tier 3 Full", short: "Tier 3 · Full AA", maxPaise: 5000000, badgeClass: "badge-green" },
};

function getKycTierMeta(tier) {
  return KYC_TIER_INFO[tier] || KYC_TIER_INFO.TIER_2_BANK;
}

function formatINR(paise) {
  const num = Number(paise || 0);
  const sign = num < 0 ? "-" : "";
  const abs = Math.abs(num);
  const rupees = Math.floor(abs / 100);
  const rem = abs % 100;
  const formatted = rupees.toLocaleString("en-IN");
  return rem === 0 ? `${sign}₹${formatted}` : `${sign}₹${formatted}.${String(rem).padStart(2, "0")}`;
}

function showToast(message, type = "info") {
  const el = document.getElementById("toast");
  el.textContent = message;
  el.className = `toast show ${type === "error" ? "error" : type === "success" ? "success" : ""}`;
  clearTimeout(window.__toastTimer);
  window.__toastTimer = setTimeout(() => {
    el.className = "toast";
  }, 4800);
}

async function apiFetch(url, options = {}) {
  const res = await fetch(url, {
    credentials: "same-origin",
    headers: {
      "Content-Type": "application/json",
      ...(options.headers || {}),
    },
    ...options,
  });
  const text = await res.text();
  let data = {};
  try {
    data = text ? JSON.parse(text) : {};
  } catch {
    data = { raw: text };
  }
  if (!res.ok) {
    throw new Error(data?.error?.message || data?.error || `HTTP ${res.status} error`);
  }
  return data;
}

/* ---------------- NAVIGATION & THEME & PWA ---------------- */

function switchTab(tabName) {
  state.activeTab = tabName;
  document.querySelectorAll(".side-nav-btn, .mobile-nav-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === tabName);
  });
  document.querySelectorAll(".tab-panel").forEach((p) => {
    p.classList.toggle("hidden", p.id !== `tab-${tabName}`);
  });
  renderCurrentTab();
}

document.querySelectorAll(".side-nav-btn, .mobile-nav-btn").forEach((btn) => {
  btn.addEventListener("click", () => switchTab(btn.dataset.tab));
});

(function initThemeAndPWA() {
  if (localStorage.getItem("pq_theme") === "dark") {
    document.body.classList.add("dark-theme");
  }
  document.getElementById("theme-toggle-btn").addEventListener("click", () => {
    document.body.classList.toggle("dark-theme");
    localStorage.setItem("pq_theme", document.body.classList.contains("dark-theme") ? "dark" : "light");
  });

  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("/sw.js").catch(() => {});
  }

  window.addEventListener("beforeinstallprompt", (e) => {
    e.preventDefault();
    state.deferredInstallPrompt = e;
    document.getElementById("pwa-install-btn").classList.remove("hidden");
  });

  document.getElementById("pwa-install-btn").addEventListener("click", async () => {
    if (!state.deferredInstallPrompt) return;
    state.deferredInstallPrompt.prompt();
    await state.deferredInstallPrompt.userChoice;
    state.deferredInstallPrompt = null;
    document.getElementById("pwa-install-btn").classList.add("hidden");
  });
})();

/* ---------------- DATA LOADING ---------------- */

async function loadPublicOverview() {
  state.overview = await apiFetch("/api/public/overview");
  const meta = state.overview.meta;
  document.getElementById("top-nbfc-pill").textContent = `${meta.partner_nbfc} · ${meta.cor}`;
  document.getElementById("top-region-pill").textContent = `India Residency: ${meta.cloud_region}`;
  const lh = state.overview.ledger_health;
  document.getElementById("top-ledger-status").textContent = `Zero-Sum: ${lh.is_zero_sum ? "VERIFIED (₹0)" : "ALERT"} · ${lh.entry_count} rows`;
  document.getElementById("footer-caveat").textContent = meta.rbi_caveat;
  document.getElementById("footer-gro").innerHTML =
    `GRO: <strong>${meta.gro.name}</strong> (${meta.gro.email} · ${meta.gro.phone}) · ` +
    `CIMS DLA: <span class="mono">${meta.cims_dla_id}</span> · ` +
    `RBI Ombudsman: <a href="${meta.gro.rbi_ombudsman_url}" target="_blank" rel="noopener" style="color:#93c5fd;">cms.rbi.org.in</a>`;
  populatePersonaSelect();
}

function populatePersonaSelect() {
  const select = document.getElementById("persona-select");
  const users = state.overview?.demo_directory || [];
  const currentId = state.currentUser?.id;
  select.innerHTML = users
    .map((u) => {
      const roleTag = u.role === "BORROWER" ? "Student" : u.role === "LENDER" ? "Lender" : u.role === "ADMIN" ? "Admin" : "Auditor";
      return `<option value="${u.id}" ${u.id === currentId ? "selected" : ""}>[${roleTag}] ${u.full_name}</option>`;
    })
    .join("");
}

async function loginAsPersona(userId) {
  const res = await apiFetch("/api/auth/demo-login", {
    method: "POST",
    body: JSON.stringify({ user_id: userId }),
  });
  state.currentUser = res.user;
  state.shortlistPreview = [];
  await refreshAuthenticatedData();
}

async function refreshAuthenticatedData() {
  if (!state.currentUser) return;
  const me = await apiFetch("/api/auth/me");
  state.currentUser = me.user;
  state.studentProfile = me.student_profile;
  state.trustScoreDetail = me.trust_score_detail;
  state.consents = me.consents || [];
  populatePersonaSelect();
  updateSidebarUserCard();

  const [loansData, ledgerData, grvData, notifData] = await Promise.all([
    apiFetch("/api/loans"),
    apiFetch("/api/ledger/summary"),
    apiFetch("/api/grievances"),
    apiFetch("/api/notifications"),
  ]);
  state.loans = loansData.loans || [];
  state.ledger = ledgerData;
  state.grievances = grvData.grievances || [];
  state.notifications = notifData.notifications || [];
  document.getElementById("notif-badge").textContent = String(state.notifications.length);

  if (["ADMIN", "AUDITOR"].includes(state.currentUser.role)) {
    const [reconData, mcData, incData] = await Promise.all([
      apiFetch("/api/admin/reconcile"),
      apiFetch("/api/admin/maker-checker"),
      apiFetch("/api/admin/incidents"),
    ]);
    state.recon = reconData;
    state.makerChecker = mcData.requests || [];
    state.incidents = incData;
  } else {
    state.recon = null;
    state.makerChecker = [];
    state.incidents = null;
  }

  renderCurrentTab();
}

function updateSidebarUserCard() {
  const u = state.currentUser;
  if (!u) return;
  const kycMeta = getKycTierMeta(u.kyc_tier);
  document.getElementById("sb-user-name").textContent = u.full_name;
  const extra =
    u.role === "BORROWER" && state.trustScoreDetail
      ? `${kycMeta.label} · Grade ${state.trustScoreDetail.grade} · Cap ${formatINR(Math.min(state.trustScoreDetail.unlocked_limit_paise, kycMeta.maxPaise))}`
      : `${u.role} · ${kycMeta.label}`;
  document.getElementById("sb-user-meta").textContent = extra;
}

async function refreshAll() {
  try {
    await loadPublicOverview();
    await refreshAuthenticatedData();
  } catch (err) {
    showToast(err.message, "error");
  }
}

document.getElementById("persona-select").addEventListener("change", async (e) => {
  try {
    await loginAsPersona(e.target.value);
    const role = state.currentUser.role;
    showToast(`Switched to ${state.currentUser.full_name} (${role})`, "success");
    if (role === "BORROWER" && state.activeTab === "lender") switchTab("borrower");
    if (role === "LENDER" && state.activeTab === "borrower") switchTab("lender");
    if (["ADMIN", "AUDITOR"].includes(role) && ["borrower", "lender"].includes(state.activeTab)) switchTab("compliance");
  } catch (err) {
    showToast(err.message, "error");
  }
});

/* ---------------- RENDERERS ---------------- */

function renderCurrentTab() {
  if (state.activeTab === "overview") renderOverviewTab();
  if (state.activeTab === "borrower") renderBorrowerTab();
  if (state.activeTab === "lender") renderLenderTab();
  if (state.activeTab === "compliance") renderComplianceTab();
  if (state.activeTab === "ledger") renderLedgerTab();
}

function renderOverviewTab() {
  if (!state.overview) return;
  const npa = state.overview.npa_and_returns;
  const r = npa.quarterly_rbi_return;
  const buckets = npa.npa_buckets;
  const lh = state.overview.ledger_health;
  document.getElementById("overview-zero-sum-badge").textContent = lh.is_zero_sum ? "Ledger Zero-Sum: ₹0 Diff" : "Mismatch";

  document.getElementById("overview-npa-panel").innerHTML = `
    <div class="grid grid-2" style="gap:10px;margin-bottom:12px;">
      <div style="background:var(--surface-alt);padding:10px;border-radius:10px;">
        <div style="font-size:11.5px;color:var(--text-soft);">Total Disbursed</div>
        <div class="mono" style="font-size:17px;font-weight:800;">${formatINR(r.total_disbursed_paise)}</div>
      </div>
      <div style="background:var(--surface-alt);padding:10px;border-radius:10px;">
        <div style="font-size:11.5px;color:var(--text-soft);">90+ Day NPA Rate</div>
        <div class="mono" style="font-size:17px;font-weight:800;">${npa.npa_90_plus_pct}%</div>
      </div>
      <div style="background:var(--surface-alt);padding:10px;border-radius:10px;">
        <div style="font-size:11.5px;color:var(--text-soft);">Lenders' Escrow Held</div>
        <div class="mono" style="font-size:15px;font-weight:700;">${formatINR(lh.lenders_escrow_balance_paise)}</div>
      </div>
      <div style="background:var(--surface-alt);padding:10px;border-radius:10px;">
        <div style="font-size:11.5px;color:var(--text-soft);">Borrowers' Escrow Held</div>
        <div class="mono" style="font-size:15px;font-weight:700;">${formatINR(lh.borrowers_escrow_balance_paise)}</div>
      </div>
    </div>
    <div style="font-size:12.5px;color:var(--text-muted);">
      <strong>Aging Buckets:</strong>
      0–30d: ${buckets["0-30"].count} (${formatINR(buckets["0-30"].principal_paise)}) ·
      31–60d: ${buckets["31-60"].count} · 61–90d: ${buckets["61-90"].count} · 90+d: ${buckets["90+"].count}
    </div>
  `;
}

function updateKfsPreview() {
  const amtInr = Math.max(1000, Math.min(50000, Number(document.getElementById("loan-amount-inr").value || 1500)));
  const days = Math.max(15, Math.min(180, Number(document.getElementById("loan-tenure-days").value || 30)));
  document.getElementById("loan-amount-slider").value = Math.min(50000, Math.max(1000, amtInr));
  document.getElementById("loan-tenure-slider").value = Math.min(180, Math.max(15, days));

  const emiSelect = document.getElementById("loan-emi-count");
  if (days < 45 && Number(emiSelect.value) > 1) {
    emiSelect.value = "1";
  }
  const emiCount = Number(emiSelect.value || 1);

  const grade = state.studentProfile?.risk_grade || "B";
  const aprBps = GRADE_APR_BPS[grade] || 1800;

  const principal = Math.round(amtInr) * 100;
  const fee = Math.floor((principal * 300) / 10000);
  const interest = Math.floor((principal * aprBps * days + Math.floor((10000 * 365) / 2)) / (10000 * 365));
  const total = principal + fee + interest;
  const perEmi = Math.round(total / emiCount);

  document.getElementById("kfs-principal").textContent = formatINR(principal);
  document.getElementById("kfs-fee").textContent = formatINR(fee);
  document.getElementById("kfs-apr").textContent = `${(aprBps / 100).toFixed(2)}%`;
  document.getElementById("kfs-interest").textContent = formatINR(interest);
  document.getElementById("kfs-emi").textContent = `${emiCount} × ${formatINR(perEmi)}`;
  document.getElementById("kfs-total").textContent = formatINR(total);

  // Affordability meter based on student's monthly allowance + stipend
  const monthlyInflow = (state.studentProfile?.monthly_allowance_paise || 800000) + (state.studentProfile?.stipend_paise || 0);
  const ratio = monthlyInflow > 0 ? Math.round((perEmi / monthlyInflow) * 100) : 0;
  const affEl = document.getElementById("kfs-affordability");
  if (ratio <= 35) {
    affEl.className = "badge badge-green";
    affEl.textContent = `Healthy (${ratio}% of monthly inflow)`;
  } else if (ratio <= 65) {
    affEl.className = "badge badge-amber";
    affEl.textContent = `Moderate (${ratio}% of monthly inflow)`;
  } else {
    affEl.className = "badge badge-rose";
    affEl.textContent = `Stretched (${ratio}% — consider 2–3 EMIs)`;
  }
}

function applyLoanPreset(inr, days, purpose, note, emiCount = 1) {
  document.getElementById("loan-amount-inr").value = inr;
  document.getElementById("loan-tenure-days").value = days;
  document.getElementById("loan-purpose").value = purpose;
  document.getElementById("loan-note").value = note;
  document.getElementById("loan-emi-count").value = String(emiCount);
  toggleOtherReasonInput();
  updateKfsPreview();
}

function applyGroupSplit() {
  const bill = Number(document.getElementById("split-total-bill").value || 0);
  const friends = Math.max(2, Number(document.getElementById("split-friends-cnt").value || 2));
  if (bill < 1000) {
    showToast("Enter a group bill of at least ₹1,000 to split.", "error");
    return;
  }
  const share = Math.max(1000, Math.min(50000, Math.round(bill / friends / 100) * 100));
  document.getElementById("loan-amount-inr").value = share;
  document.getElementById("loan-note").value = `My 1/${friends} share of ₹${bill.toLocaleString("en-IN")} group plan`;
  updateKfsPreview();
  showToast(`Group share set to ₹${share.toLocaleString("en-IN")} (1/${friends} of ₹${bill.toLocaleString("en-IN")})`, "success");
}

function toggleOtherReasonInput() {
  const isOther = document.getElementById("loan-purpose").value === "Other";
  document.getElementById("other-reason-wrap").classList.toggle("hidden", !isOther);
}

document.getElementById("loan-purpose").addEventListener("change", toggleOtherReasonInput);
document.getElementById("loan-emi-count").addEventListener("change", updateKfsPreview);
document.getElementById("loan-amount-inr").addEventListener("input", updateKfsPreview);
document.getElementById("loan-tenure-days").addEventListener("input", updateKfsPreview);
document.getElementById("loan-amount-slider").addEventListener("input", (e) => {
  document.getElementById("loan-amount-inr").value = e.target.value;
  updateKfsPreview();
});
document.getElementById("loan-tenure-slider").addEventListener("input", (e) => {
  document.getElementById("loan-tenure-days").value = e.target.value;
  updateKfsPreview();
});

function renderBorrowerTab() {
  const user = state.currentUser;
  const banner = document.getElementById("borrower-role-banner");
  if (!user || user.role !== "BORROWER") {
    banner.innerHTML = `<div class="alert alert-warn">Viewing as <strong>${user?.full_name || "Guest"} (${user?.role || "—"})</strong>. Switch to a Student Borrower in the top bar (or register via "+ Verify New Account") to request or repay loans.</div>`;
  } else {
    banner.innerHTML = "";
  }

  const ts = state.trustScoreDetail;
  const prof = state.studentProfile;
  if (ts && prof) {
    const kycMeta = getKycTierMeta(user.kyc_tier);
    const effectiveCap = Math.min(ts.unlocked_limit_paise, kycMeta.maxPaise);
    const canUpgradeKyc = user.kyc_tier !== "TIER_3_FULL";

    document.getElementById("ts-grade-badge").textContent = `Grade ${ts.grade} · ${(ts.apr_bps / 100).toFixed(2)}% APR`;
    document.getElementById("ts-subtitle").textContent = `${user.college_name} · Year ${prof.academic_year} · ${prof.on_time_repayments_count} clean cycle(s)`;
    const lim = ts.unlocked_limit_paise;
    document.getElementById("trust-score-body").innerHTML = `
      <div style="display:flex;justify-content:space-between;align-items:baseline;margin-bottom:8px;flex-wrap:wrap;gap:6px;">
        <div><span class="metric-val">${ts.score}</span><span style="color:var(--text-soft);font-size:13px;"> / 100</span></div>
        <div class="mono" style="font-size:15px;font-weight:800;color:var(--emerald);">Effective Cap: ${formatINR(effectiveCap)}</div>
      </div>
      <div class="progress-track" style="margin-bottom:12px;"><div class="progress-fill" style="width:${ts.score}%"></div></div>

      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;background:var(--surface-alt);padding:10px 12px;border-radius:10px;margin-bottom:12px;">
        <div>
          <span class="badge ${kycMeta.badgeClass}">${kycMeta.label}</span>
          <span style="font-size:12px;color:var(--text-muted);margin-left:6px;">KYC Ceiling: <strong>${formatINR(kycMeta.maxPaise)}</strong></span>
        </div>
        ${
          canUpgradeKyc
            ? `<button type="button" class="btn btn-primary btn-sm" onclick="openKycUpgradeModal()">Upgrade KYC Tier</button>`
            : `<span class="badge badge-green">Max KYC Unlocked</span>`
        }
      </div>

      <div class="grid grid-3" style="gap:8px;margin-bottom:10px;">
        <div style="background:var(--surface-alt);padding:9px;border-radius:9px;">
          <div style="font-size:11px;color:var(--text-soft);">Academic</div>
          <div class="mono" style="font-weight:700;">${ts.breakdown.academic_standing} / 25</div>
        </div>
        <div style="background:var(--surface-alt);padding:9px;border-radius:9px;">
          <div style="font-size:11px;color:var(--text-soft);">Allowance / AA</div>
          <div class="mono" style="font-weight:700;">${ts.breakdown.cashflow_stability} / 35</div>
        </div>
        <div style="background:var(--surface-alt);padding:9px;border-radius:9px;">
          <div style="font-size:11px;color:var(--text-soft);">Repayments</div>
          <div class="mono" style="font-weight:700;">${ts.breakdown.repayment_track} / 40</div>
        </div>
      </div>
      <div class="ladder-grid">
        <div class="ladder-step ${lim >= 200000 ? "unlocked" : ""}">Cycle 1<br/>₹2,000</div>
        <div class="ladder-step ${lim >= 1000000 ? "unlocked" : ""}">1 Clean<br/>₹10,000</div>
        <div class="ladder-step ${lim >= 2500000 ? "unlocked" : ""}">2 Clean<br/>₹25,000</div>
        <div class="ladder-step ${lim >= 5000000 ? "unlocked" : ""}">3+ Clean<br/>₹50,000</div>
      </div>
      <div class="alert alert-info" style="margin-top:10px;margin-bottom:0;font-size:12px;">
        <strong>Next Unlock:</strong> ${ts.next_unlock_hint}
      </div>
    `;
  } else {
    document.getElementById("ts-grade-badge").textContent = "Student Only";
    document.getElementById("trust-score-body").innerHTML = `<p style="color:var(--text-soft);font-size:13.5px;">Switch to a Student Borrower persona to inspect the Campus Trust Score &amp; ₹50k limit ladder.</p>`;
  }

  updateKfsPreview();

  const myLoans = user?.role === "BORROWER" ? state.loans : [];
  const container = document.getElementById("borrower-loans-list");
  if (!myLoans.length) {
    container.innerHTML = `<p style="color:var(--text-soft);font-size:13.5px;">No loans yet. Choose a preset or custom reason above to request ₹1,000–₹50,000.</p>`;
  } else {
    container.innerHTML = myLoans
      .map((l) => {
        const pct = Math.min(100, Math.round((l.funded_paise / l.principal_paise) * 100));
        const canEsign = l.status === "LENDER_APPROVED" && !l.borrower_esigned_at;
        const canRepay = ["DISBURSED", "OVERDUE"].includes(l.status);
        const totalDue = l.inst_total_paise || l.total_repayment_paise;
        const remainingDue = totalDue - (l.paid_paise || 0);
        const nextEmi = l.next_emi_paise && l.next_emi_paise < remainingDue ? l.next_emi_paise : remainingDue;
        const reminderBadge =
          l.reminder_stage && l.reminder_stage !== "NONE"
            ? `<span class="badge badge-amber">Reminder: ${l.reminder_stage}</span>`
            : "";

        // RBI Cooling-Off eligibility (24h post-disbursal with 0 installments paid)
        const coolingDeadline = l.cooling_off_until || l.cooling_off_expires_at || null;
        const within24hDisbursal =
          l.disbursed_at && Date.now() - new Date(l.disbursed_at).getTime() <= 24 * 60 * 60 * 1000;
        const inCoolingOff =
          l.status === "DISBURSED" &&
          Number(l.paid_paise || 0) === 0 &&
          (typeof l.in_cooling_off === "boolean"
            ? l.in_cooling_off
            : coolingDeadline
              ? Date.now() <= new Date(coolingDeadline).getTime()
              : Boolean(within24hDisbursal));

        // UPI Autopay / eNACH Mandate controls for active/approved loans
        const showMandateControls = ["LENDER_APPROVED", "ESIGNED", "ESCROW_FUNDED", "DISBURSED", "OVERDUE"].includes(
          l.status
        );
        const autopayEnabled = Boolean(l.autopay_enabled);
        const autopayRail = l.autopay_rail || "UPI_AUTOPAY";

        const mandateControlsHtml = showMandateControls
          ? `
            <div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;margin-top:10px;padding-top:10px;border-top:1px solid var(--border);font-size:12.5px;">
              <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
                <label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer;font-weight:600;">
                  <input
                    type="checkbox"
                    ${autopayEnabled ? "checked" : ""}
                    onchange="toggleLoanAutopay('${l.id}', this.checked, document.getElementById('autopay-rail-${l.id}').value)"
                    style="width:auto;"
                  />
                  <span>Autopay Mandate</span>
                </label>
                <select
                  id="autopay-rail-${l.id}"
                  onchange="toggleLoanAutopay('${l.id}', ${autopayEnabled}, this.value)"
                  style="width:auto;padding:4px 8px;font-size:12px;"
                >
                  <option value="UPI_AUTOPAY" ${autopayRail === "UPI_AUTOPAY" ? "selected" : ""}>UPI Autopay</option>
                  <option value="ENACH" ${autopayRail === "ENACH" ? "selected" : ""}>eNACH</option>
                </select>
                <span class="badge ${autopayEnabled ? "badge-green" : "badge-slate"}">${
                  autopayEnabled ? `ACTIVE (${autopayRail})` : "PAUSED"
                }</span>
              </div>
              ${
                inCoolingOff
                  ? `<button type="button" class="btn btn-danger btn-sm" onclick="cancelCoolingOff('${l.id}')">Cooling-Off Cancel (0% Penalty)</button>`
                  : ""
              }
            </div>
          `
          : "";

        return `
          <div style="border:1px solid var(--border);border-radius:12px;padding:14px;margin-bottom:12px;">
            <div style="display:flex;flex-wrap:wrap;justify-content:space-between;gap:10px;align-items:center;">
              <div>
                <span class="mono" style="font-weight:700;">${l.id}</span> · <strong>${l.purpose_category}</strong>
                <span class="badge badge-blue">${l.status}</span> ${reminderBadge}
                ${inCoolingOff ? `<span class="badge badge-amber">Cooling-Off Active</span>` : ""}
                <div style="font-size:12.5px;color:var(--text-soft);margin-top:2px;">${l.purpose_note}</div>
              </div>
              <div style="text-align:right;">
                <div class="mono" style="font-size:16px;font-weight:800;">${formatINR(l.principal_paise)}</div>
                <div style="font-size:12px;color:var(--text-soft);">${l.tenure_days}d · ${l.installment_count || 1} EMI(s) · ${(l.apr_bps / 100).toFixed(2)}% APR</div>
              </div>
            </div>
            <div style="margin:10px 0 5px;font-size:12px;color:var(--text-muted);">Matched Funding: ${formatINR(l.funded_paise)} / ${formatINR(l.principal_paise)} (${pct}%)</div>
            <div class="progress-track"><div class="progress-fill" style="width:${pct}%"></div></div>
            <div style="display:flex;flex-wrap:wrap;gap:8px;margin-top:12px;">
              <button class="btn btn-outline btn-sm" onclick="openLoanDetailModal('${l.id}')">View Details &amp; Schedule</button>
              <a class="btn btn-outline btn-sm" href="/api/loans/${l.id}/agreement.pdf" target="_blank" rel="noopener">PDF KFS</a>
              ${canEsign ? `<button class="btn btn-primary btn-sm" onclick="esignLoan('${l.id}')">Review KFS &amp; e-Sign</button>` : ""}
              ${canRepay && nextEmi < remainingDue ? `<button class="btn btn-emerald btn-sm" onclick="repayLoan('${l.id}', ${nextEmi})">Pay Next EMI (${formatINR(nextEmi)})</button>` : ""}
              ${canRepay ? `<button class="btn btn-emerald btn-sm" onclick="repayLoan('${l.id}', ${remainingDue})">Pay Full (${formatINR(remainingDue)})</button>` : ""}
            </div>
            ${mandateControlsHtml}
          </div>
        `;
      })
      .join("");
  }

  const consentsEl = document.getElementById("user-consents-panel");
  consentsEl.innerHTML = state.consents.length
    ? state.consents
        .map(
          (c) => `
          <div style="border-bottom:1px solid var(--border);padding:8px 0;font-size:12.5px;">
            <strong>${c.purpose_code}</strong> <span class="badge badge-green">${c.notice_version}</span>
            <div style="color:var(--text-muted);">${c.consent_text_summary}</div>
            <div class="mono" style="font-size:11px;color:var(--text-soft);">Signed: ${c.consent_timestamp}</div>
          </div>`
        )
        .join("")
    : `<p style="color:var(--text-soft);font-size:13px;">No active DPDP consent receipts.</p>`;
}

function renderShortlistPreviewCart() {
  const container = document.getElementById("shortlist-preview-container");
  if (!container) return;

  if (!state.shortlistPreview || !state.shortlistPreview.length) {
    container.classList.add("hidden");
    container.innerHTML = "";
    return;
  }

  container.classList.remove("hidden");
  const totalSelectedPaise = state.shortlistPreview
    .filter((item) => item.selected)
    .reduce((sum, item) => sum + Number(item.slice_paise || 0), 0);

  container.innerHTML = `
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;flex-wrap:wrap;gap:6px;">
      <strong style="font-size:13px;">Candidate Shortlist (${state.shortlistPreview.length} loan(s))</strong>
      <button type="button" class="btn btn-outline btn-sm" onclick="clearShortlistPreview()">Clear</button>
    </div>
    <div style="font-size:12px;color:var(--text-muted);margin-bottom:10px;">
      Review and check the exact loans you want to fund. No funds are committed until you confirm.
    </div>
    <div style="display:flex;flex-direction:column;gap:8px;margin-bottom:12px;">
      ${state.shortlistPreview
        .map(
          (item, idx) => `
          <label style="display:flex;align-items:flex-start;justify-content:space-between;gap:10px;background:var(--surface-alt);padding:10px 12px;border-radius:10px;cursor:pointer;">
            <div style="display:flex;gap:9px;align-items:flex-start;">
              <input type="checkbox" ${item.selected ? "checked" : ""} onchange="toggleShortlistItem(${idx}, this.checked)" style="width:auto;margin-top:3px;" />
              <div>
                <div style="font-size:13px;font-weight:700;">
                  ${item.borrower_name || item.loan_request_id} · <span class="badge badge-blue">Grade ${item.risk_grade || "B"}</span>
                </div>
                <div style="font-size:12px;color:var(--text-muted);">${item.purpose_category || "Student Loan"} · ${item.tenure_days || 30}d</div>
              </div>
            </div>
            <div class="mono" style="font-weight:800;font-size:13.5px;white-space:nowrap;">${formatINR(item.slice_paise)}</div>
          </label>`
        )
        .join("")}
    </div>
    <button type="button" class="btn btn-primary" style="width:100%;" onclick="confirmShortlistSelection()" ${totalSelectedPaise <= 0 ? "disabled" : ""}>
      Confirm Selected Slices (${formatINR(totalSelectedPaise)})
    </button>
  `;
}

function toggleShortlistItem(idx, checked) {
  if (state.shortlistPreview[idx]) {
    state.shortlistPreview[idx].selected = checked;
    renderShortlistPreviewCart();
  }
}

function clearShortlistPreview() {
  state.shortlistPreview = [];
  renderShortlistPreviewCart();
}

async function confirmShortlistSelection() {
  const selected = (state.shortlistPreview || []).filter((item) => item.selected && Number(item.slice_paise) >= 100000);
  if (!selected.length) {
    showToast("Select at least one loan slice (minimum ₹1,000) to confirm.", "error");
    return;
  }
  try {
    const selections = selected.map((item) => ({
      loan_request_id: String(item.loan_request_id),
      slice_paise: Number(item.slice_paise),
    }));
    const res = await apiFetch("/api/lender/shortlist-confirm", {
      method: "POST",
      headers: { "Idempotency-Key": `SL-CONF-${Date.now()}` },
      body: JSON.stringify({ selections }),
    });
    state.shortlistPreview = [];
    const deployed = res.total_deployed_paise || selections.reduce((s, x) => s + x.slice_paise, 0);
    const count = res.allocated_count || selections.length;
    showToast(`Confirmed & matched ${formatINR(deployed)} across ${count} selected loan(s)!`, "success");
    await refreshAll();
  } catch (err) {
    showToast(err.message, "error");
  }
}

function renderLenderTab() {
  const user = state.currentUser;
  const isLender = user && user.role === "LENDER";
  const banner = document.getElementById("lender-role-banner");
  banner.innerHTML = !isLender
    ? `<div class="alert alert-warn">Switch to a <strong>Peer Lender</strong> persona in the top bar to fund slices, preview shortlists, or fund LENDERS_ESCROW.</div>`
    : "";

  const badge = document.getElementById("lender-risk-status-badge");
  if (isLender && user.risk_declaration_signed_at) {
    badge.className = "badge badge-green";
    badge.textContent = `Risk Signed (${user.risk_declaration_signed_at.slice(0, 10)})`;
  } else {
    badge.className = "badge badge-amber";
    badge.textContent = "Signature Required";
  }

  // Lender Portfolio KPIs
  const myActiveSlices = (state.loans || []).filter((l) => l.my_slice_paise);
  const deployed = myActiveSlices.reduce((acc, l) => acc + Number(l.my_slice_paise || 0), 0);
  const repaidCnt = myActiveSlices.filter((l) => l.status === "REPAID").length;
  const kycMeta = isLender ? getKycTierMeta(user.kyc_tier) : null;
  document.getElementById("lender-portfolio-kpis").innerHTML = `
    <div class="grid grid-3" style="gap:10px;">
      <div style="background:var(--surface-alt);padding:10px;border-radius:10px;">
        <div style="font-size:11px;color:var(--text-soft);">Total Slices Deployed</div>
        <div class="mono" style="font-size:17px;font-weight:800;">${formatINR(deployed)}</div>
      </div>
      <div style="background:var(--surface-alt);padding:10px;border-radius:10px;">
        <div style="font-size:11px;color:var(--text-soft);">Participated Loans</div>
        <div class="mono" style="font-size:17px;font-weight:800;">${myActiveSlices.length}</div>
      </div>
      <div style="background:var(--surface-alt);padding:10px;border-radius:10px;">
        <div style="font-size:11px;color:var(--text-soft);">Repaid Cleanly</div>
        <div class="mono" style="font-size:17px;font-weight:800;color:var(--emerald);">${repaidCnt}</div>
      </div>
    </div>
    ${
      isLender && kycMeta
        ? `<div style="display:flex;justify-content:space-between;align-items:center;margin-top:10px;font-size:12px;">
            <span>KYC Status: <span class="badge ${kycMeta.badgeClass}">${kycMeta.label}</span></span>
            ${user.kyc_tier !== "TIER_3_FULL" ? `<button type="button" class="btn btn-outline btn-sm" onclick="openKycUpgradeModal()">Upgrade to Tier 3</button>` : ""}
          </div>`
        : ""
    }
  `;

  renderShortlistPreviewCart();

  const gFilter = document.getElementById("grade-filter").value;
  const pFilter = document.getElementById("purpose-filter").value;
  const loans = (state.overview?.marketplace_loans || []).filter((l) => {
    if (gFilter !== "ALL" && l.risk_grade !== gFilter) return false;
    if (pFilter !== "ALL" && l.purpose_category !== pFilter) return false;
    return true;
  });

  const lenderLoansById = new Map((state.loans || []).map((l) => [l.id, l]));
  const grid = document.getElementById("marketplace-grid");

  if (!loans.length) {
    grid.innerHTML = `<p style="color:var(--text-soft);">No student loan requests match the selected filters.</p>`;
    return;
  }

  grid.innerHTML = loans
    .map((l) => {
      const rem = l.principal_paise - l.funded_paise;
      const pct = Math.min(100, Math.round((l.funded_paise / l.principal_paise) * 100));
      const myInfo = lenderLoansById.get(l.id);
      const isOpen = ["REQUESTED", "MATCHED"].includes(l.status) && rem > 0;
      const canLenderEsign = isLender && myInfo?.my_slice_paise && l.status === "LENDER_APPROVED" && !myInfo.my_esigned_at;
      const canFundEscrow = isLender && myInfo?.my_slice_paise && l.status === "ESIGNED";
      const canDisburse = isLender && myInfo?.my_slice_paise && l.status === "ESCROW_FUNDED";

      return `
        <div class="card" style="padding:16px;">
          <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:10px;">
            <div>
              <span class="badge badge-blue">Grade ${l.risk_grade || "B"} (${l.campus_trust_score || "—"})</span>
              <span class="badge badge-slate">${l.status}</span>
              <h4 style="margin:8px 0 2px;font-size:15px;">${l.borrower_name} · ${l.college_name || "Campus"}</h4>
              <div style="font-size:12.5px;color:var(--text-muted);"><strong>${l.purpose_category}:</strong> ${l.purpose_note}</div>
            </div>
            <div style="text-align:right;">
              <div class="mono" style="font-size:17px;font-weight:800;">${formatINR(l.principal_paise)}</div>
              <div class="mono" style="font-size:12px;color:var(--emerald);">${(l.apr_bps / 100).toFixed(2)}% APR · ${l.tenure_days}d</div>
            </div>
          </div>

          <div style="margin:10px 0 5px;font-size:12px;color:var(--text-muted);">
            Funded: ${formatINR(l.funded_paise)} / ${formatINR(l.principal_paise)} · Clean Cycles: ${l.on_time_repayments_count || 0}
          </div>
          <div class="progress-track"><div class="progress-fill" style="width:${pct}%"></div></div>

          <div style="display:flex;flex-wrap:wrap;gap:7px;margin-top:12px;">
            ${
              isLender && isOpen
                ? `
                ${rem >= 100000 ? `<button class="btn btn-primary btn-sm" onclick="fundSlice('${l.id}', 100000)">₹1,000 Slice</button>` : ""}
                ${rem >= 200000 ? `<button class="btn btn-outline btn-sm" onclick="fundSlice('${l.id}', 200000)">₹2,000</button>` : ""}
                ${rem >= 500000 ? `<button class="btn btn-outline btn-sm" onclick="fundSlice('${l.id}', 500000)">₹5,000</button>` : ""}
                <button class="btn btn-emerald btn-sm" onclick="fundSlice('${l.id}', ${rem})">Fund Remaining (${formatINR(rem)})</button>
              `
                : ""
            }
            ${canLenderEsign ? `<button class="btn btn-primary btn-sm" onclick="esignLoan('${l.id}')">e-Sign as Lender</button>` : ""}
            ${canFundEscrow ? `<button class="btn btn-emerald btn-sm" onclick="fundEscrow('${l.id}')">Fund LENDERS_ESCROW</button>` : ""}
            ${canDisburse ? `<button class="btn btn-primary btn-sm" onclick="disburseLoan('${l.id}')">Disburse (T+1)</button>` : ""}
            ${myInfo?.my_slice_paise ? `<button class="btn btn-outline btn-sm" onclick="openLoanDetailModal('${l.id}')">Inspect</button><span class="badge badge-green">Your Slice: ${formatINR(myInfo.my_slice_paise)}</span>` : ""}
          </div>
        </div>
      `;
    })
    .join("");
}

function renderComplianceTab() {
  const user = state.currentUser;
  const banner = document.getElementById("admin-role-banner");
  if (!user || !["ADMIN", "AUDITOR"].includes(user.role)) {
    banner.innerHTML = `<div class="alert alert-warn">Switch to <strong>Admin Maker</strong>, <strong>Admin Checker</strong>, or <strong>CISA Auditor</strong> in the top bar to view reconciliation, Maker-Checker controls, and CERT-In logs.</div>`;
    ["recon-summary-box", "admin-npa-box", "maker-checker-list", "admin-grievances-list", "incidents-panel"].forEach(
      (id) => (document.getElementById(id).innerHTML = "Admin / Auditor role required.")
    );
    return;
  }
  banner.innerHTML = "";

  const latestRecon = state.recon?.reconciliation_runs?.[0];
  document.getElementById("recon-summary-box").innerHTML = latestRecon
    ? `
      <span class="badge ${latestRecon.status === "MATCHED" ? "badge-green" : "badge-rose"}">${latestRecon.status} (Mismatch: ${formatINR(latestRecon.mismatch_paise)})</span>
      <div class="mono" style="font-size:11.5px;color:var(--text-muted);margin-top:8px;">
        LENDERS_ESCROW: ${formatINR(latestRecon.ledger_lenders_escrow_paise)}<br/>
        BORROWERS_ESCROW: ${formatINR(latestRecon.ledger_borrowers_escrow_paise)}
      </div>
    `
    : "No reconciliation run yet.";

  const npa = state.overview?.npa_and_returns;
  if (npa) {
    const b = npa.npa_buckets;
    document.getElementById("admin-npa-box").innerHTML = `
      <div style="font-size:13px;">
        <div><strong>0–30d:</strong> ${b["0-30"].count} (${formatINR(b["0-30"].principal_paise)})</div>
        <div><strong>31–60d:</strong> ${b["31-60"].count} · <strong>61–90d:</strong> ${b["61-90"].count} · <strong>90+d:</strong> ${b["90+"].count}</div>
        <div style="margin-top:8px;color:var(--text-muted);font-size:12px;"><strong>Anti-CUG Sources:</strong> ${npa.acquisition_diversity.map((a) => `${a.acquisition_source} (${a.cnt})`).join(", ")}</div>
      </div>
    `;
  }

  document.getElementById("maker-checker-list").innerHTML = state.makerChecker.length
    ? state.makerChecker
        .map(
          (mc) => `
          <div style="border-bottom:1px solid var(--border);padding:9px 0;">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
              <div>
                <span class="mono" style="font-weight:700;">${mc.id}</span> · <strong>${mc.action_type}</strong>
                <span class="badge ${mc.status === "APPROVED" ? "badge-green" : mc.status === "REJECTED" ? "badge-rose" : "badge-amber"}">${mc.status}</span>
              </div>
              ${
                mc.status === "PENDING" && user.role === "ADMIN"
                  ? `<div style="display:flex;gap:6px;">
                      <button class="btn btn-emerald btn-sm" onclick="decideMakerChecker('${mc.id}', 'APPROVED')">Approve</button>
                      <button class="btn btn-danger btn-sm" onclick="decideMakerChecker('${mc.id}', 'REJECTED')">Reject</button>
                    </div>`
                  : ""
              }
            </div>
            <div style="font-size:12.5px;color:var(--text-muted);">${mc.reason}</div>
            <div class="mono" style="font-size:11px;color:var(--text-soft);">Maker: ${mc.maker_id} · Checker: ${mc.checker_id || "Pending"}</div>
          </div>`
        )
        .join("")
    : "No Maker-Checker requests.";

  document.getElementById("admin-grievances-list").innerHTML = state.grievances.length
    ? state.grievances
        .map(
          (g) => `
          <div style="border-bottom:1px solid var(--border);padding:9px 0;">
            <span class="mono" style="font-weight:700;">${g.id}</span> · <strong>${g.subject}</strong>
            <span class="badge ${g.status === "ESCALATED_21D" ? "badge-rose" : g.status === "RESOLVED" ? "badge-green" : "badge-amber"}">${g.status} (${g.age_days || 0}d / 30d)</span>
            <div style="font-size:12.5px;color:var(--text-muted);">${g.description}</div>
          </div>`
        )
        .join("")
    : "No grievance tickets.";

  const incs = state.incidents?.incidents || [];
  const logs = state.incidents?.ict_logs || [];
  document.getElementById("incidents-panel").innerHTML = `
    <div class="grid grid-2">
      <div>
        <h4 style="margin:0 0 8px;">CERT-In (6h) &amp; DPDP (72h) Incidents (${incs.length})</h4>
        ${
          incs.length
            ? incs
                .map(
                  (i) => `<div style="border-bottom:1px solid var(--border);padding:6px 0;font-size:12.5px;">
                    <span class="badge badge-rose">${i.severity}</span> <strong>${i.incident_type}</strong>: ${i.summary}
                    <div class="mono" style="font-size:11px;color:var(--text-soft);">CERT-In 6h Deadline: ${i.cert_in_deadline_utc}</div>
                  </div>`
                )
                .join("")
            : `<p style="color:var(--text-soft);font-size:13px;">Zero active security incidents.</p>`
        }
      </div>
      <div>
        <h4 style="margin:0 0 8px;">Recent 180-Day WORM ICT Logs (${logs.length})</h4>
        ${logs
          .slice(0, 5)
          .map(
            (l) => `<div style="border-bottom:1px solid var(--border);padding:5px 0;font-size:12px;">
              <span class="mono">${l.event_type}</span> (${l.status_code}) · ${l.region}
              <div class="mono" style="font-size:11px;color:var(--text-soft);">Retain until ${l.retain_until_utc}</div>
            </div>`
          )
          .join("")}
      </div>
    </div>
  `;
}

function renderLedgerTab() {
  if (!state.ledger) return;
  const s = state.ledger.summary;
  document.getElementById("ledger-kpis").innerHTML = `
    <div class="card"><div style="font-size:12px;color:var(--text-soft);">Total Debits</div><div class="metric-val mono">${formatINR(s.total_debits_paise)}</div></div>
    <div class="card"><div style="font-size:12px;color:var(--text-soft);">Total Credits</div><div class="metric-val mono">${formatINR(s.total_credits_paise)}</div></div>
    <div class="card"><div style="font-size:12px;color:var(--text-soft);">Zero-Sum Imbalance</div><div class="metric-val mono" style="color:${s.is_zero_sum ? "var(--emerald)" : "var(--rose)"};">${formatINR(s.imbalance_paise)}</div></div>
    <div class="card"><div style="font-size:12px;color:var(--text-soft);">Escrow Held (L / B)</div><div class="mono" style="font-size:16px;font-weight:800;margin-top:6px;">${formatINR(s.lenders_escrow_balance_paise)} / ${formatINR(s.borrowers_escrow_balance_paise)}</div></div>
  `;

  document.getElementById("ledger-table-wrap").innerHTML = `
    <table>
      <thead><tr><th>Entry ID</th><th>Tx ID</th><th>Loan</th><th>Account</th><th>Type</th><th>Amount</th><th>Narration</th></tr></thead>
      <tbody>
        ${state.ledger.recent_entries
          .map(
            (e) => `<tr>
              <td class="mono">${e.id}</td>
              <td class="mono">${e.transaction_id}</td>
              <td class="mono">${e.loan_request_id || "—"}</td>
              <td class="mono">${e.account_code}</td>
              <td><span class="badge ${e.entry_type === "DEBIT" ? "badge-blue" : "badge-green"}">${e.entry_type}</span></td>
              <td class="mono"><strong>${formatINR(e.amount_paise)}</strong></td>
              <td>${e.narration}</td>
            </tr>`
          )
          .join("")}
      </tbody>
    </table>
  `;

  document.getElementById("audit-table-wrap").innerHTML = `
    <table>
      <thead><tr><th>Audit ID</th><th>NTP UTC</th><th>Actor</th><th>Action</th><th>Entity</th><th>Transition</th></tr></thead>
      <tbody>
        ${state.ledger.recent_audits
          .map(
            (a) => `<tr>
              <td class="mono">${a.id}</td>
              <td class="mono">${a.ntp_synced_utc}</td>
              <td class="mono">${a.actor_id} (${a.actor_role})</td>
              <td><strong>${a.action}</strong></td>
              <td class="mono">${a.entity_type}:${a.entity_id}</td>
              <td class="mono">${a.from_state || "—"} → ${a.to_state || "—"}</td>
            </tr>`
          )
          .join("")}
      </tbody>
    </table>
  `;
}

/* ---------------- LOAN INSPECTOR & NOTIFICATIONS ---------------- */

async function openLoanDetailModal(loanId) {
  try {
    const detail = await apiFetch(`/api/loans/${loanId}`);
    const l = detail.loan;
    document.getElementById("ld-title").textContent = `${l.id} · ${l.purpose_category}`;
    document.getElementById("ld-subtitle").textContent = `${l.purpose_note}`;

    const curIdx = LIFECYCLE_STEPS.indexOf(l.status);
    const stepperHtml = LIFECYCLE_STEPS.map((st, idx) => {
      const cls = st === l.status ? "current" : curIdx > idx ? "done" : "";
      return `<span class="step-chip ${cls}">${st}</span>`;
    }).join("");

    const insts = detail.repayment_installments || [];
    const instHtml = insts.length
      ? `<table>
          <thead><tr><th>EMI #</th><th>Due Date</th><th>Total</th><th>Paid</th><th>Status</th><th>Reminder</th></tr></thead>
          <tbody>
            ${insts
              .map(
                (i) => `<tr>
                  <td class="mono">#${i.installment_no}</td>
                  <td class="mono">${i.due_date}</td>
                  <td class="mono">${formatINR(i.total_paise)}</td>
                  <td class="mono">${formatINR(i.paid_paise)}</td>
                  <td><span class="badge badge-blue">${i.status}</span></td>
                  <td class="mono">${i.reminder_stage}</td>
                </tr>`
              )
              .join("")}
          </tbody>
        </table>`
      : `<p style="font-size:13px;color:var(--text-soft);">Schedule generated upon disbursal from LENDERS_ESCROW.</p>`;

    const escrows = detail.escrow_instructions || [];
    const escHtml = escrows.length
      ? escrows
          .map(
            (e) => `<div style="font-size:12px;border-bottom:1px solid var(--border);padding:5px 0;">
              <span class="badge badge-slate">${e.escrow_account_type}</span> <strong>${e.direction}</strong> ·
              <span class="mono">${formatINR(e.amount_paise)}</span> · UTR <span class="mono">${e.bank_utr_ref}</span> (${e.status})
            </div>`
          )
          .join("")
      : `<p style="font-size:13px;color:var(--text-soft);">No escrow movements yet (just-in-time rule: match &amp; e-Sign first).</p>`;

    document.getElementById("ld-body").innerHTML = `
      <div class="steps-strip">${stepperHtml}</div>
      <div class="kfs-box" style="margin:12px 0;">
        <div class="kfs-row"><span>Principal</span><span class="mono">${formatINR(l.principal_paise)}</span></div>
        <div class="kfs-row"><span>Upfront Platform Fee (Fixed 3%)</span><span class="mono">${formatINR(l.platform_fee_paise)}</span></div>
        <div class="kfs-row"><span>Interest (${(l.apr_bps / 100).toFixed(2)}% APR · ${l.tenure_days}d)</span><span class="mono">${formatINR(l.interest_paise)}</span></div>
        <div class="kfs-row"><span>Total Repayment</span><span class="mono">${formatINR(l.total_repayment_paise)}</span></div>
      </div>
      <h4 style="margin:12px 0 6px;">Installment Schedule</h4>
      <div class="table-wrap">${instHtml}</div>
      <h4 style="margin:14px 0 6px;">Dual-Escrow Audit Trail</h4>
      <div>${escHtml}</div>
      <div style="margin-top:14px;display:flex;gap:8px;flex-wrap:wrap;">
        <a class="btn btn-primary btn-sm" href="/api/loans/${l.id}/agreement.pdf" target="_blank" rel="noopener">Download KFS &amp; Agreement PDF</a>
      </div>
    `;
    document.getElementById("loan-detail-modal").classList.add("open");
  } catch (err) {
    showToast(err.message, "error");
  }
}

function closeLoanDetailModal() {
  document.getElementById("loan-detail-modal").classList.remove("open");
}

function openNotifDrawer() {
  const listEl = document.getElementById("notif-list");
  listEl.innerHTML = state.notifications.length
    ? state.notifications
        .map(
          (n) => `
          <div class="alert alert-${n.level === "danger" ? "danger" : n.level === "warn" ? "warn" : "info"}">
            <strong>${n.title}</strong>
            <div style="font-size:12.5px;margin-top:3px;">${n.body}</div>
            <button class="btn btn-outline btn-sm" style="margin-top:7px;" onclick="closeNotifDrawer();switchTab('${n.tab}');">Open</button>
          </div>`
        )
        .join("")
    : `<p style="color:var(--text-soft);font-size:13.5px;">All caught up! Zero pending notifications.</p>`;
  document.getElementById("notif-drawer").classList.add("open");
}

function closeNotifDrawer() {
  document.getElementById("notif-drawer").classList.remove("open");
}

document.getElementById("open-notif-btn").addEventListener("click", openNotifDrawer);

/* ---------------- FORM & ACTION HANDLERS ---------------- */

document.getElementById("loan-request-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const purpose = document.getElementById("loan-purpose").value;
    let note = document.getElementById("loan-note").value.trim();
    if (purpose === "Other") {
      const customOther = document.getElementById("loan-other-reason").value.trim();
      if (customOther.length < 4) {
        showToast("Please specify your 'Other' loan reason (at least 4 characters).", "error");
        return;
      }
      note = `${customOther}${note ? " — " + note : ""}`;
    }

    const amountPaise = Math.round(Number(document.getElementById("loan-amount-inr").value) * 100);
    const res = await apiFetch("/api/loans", {
      method: "POST",
      body: JSON.stringify({
        purpose_category: purpose,
        purpose_note: note,
        principal_paise: amountPaise,
        tenure_days: Number(document.getElementById("loan-tenure-days").value),
        installment_count: Number(document.getElementById("loan-emi-count").value),
        preferred_repayment_day: Number(document.getElementById("loan-inflow-day").value),
      }),
    });
    showToast(`Loan ${res.id} submitted to Campus Marketplace!`, "success");
    await refreshAll();
  } catch (err) {
    showToast(err.message, "error");
  }
});

document.getElementById("risk-declaration-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const extPaise = Math.round(Number(document.getElementById("lender-ext-exp").value || 0) * 100);
    await apiFetch("/api/lender/risk-declaration", {
      method: "POST",
      body: JSON.stringify({ accepted_principal_loss_risk: true, external_p2p_exposure_paise: extPaise }),
    });
    showToast("RBI Risk Declaration & Cross-Platform Self-Certification signed!", "success");
    await refreshAll();
  } catch (err) {
    showToast(err.message, "error");
  }
});

document.getElementById("auto-diversify-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const budgetPaise = Math.round(Number(document.getElementById("div-budget").value) * 100);
    const maxSlicePaise = Math.round(Number(document.getElementById("div-max-slice").value) * 100);
    const minGrade = document.getElementById("div-min-grade").value;
    const res = await apiFetch("/api/lender/shortlist-preview", {
      method: "POST",
      body: JSON.stringify({
        total_budget_paise: budgetPaise,
        max_slice_per_loan_paise: maxSlicePaise,
        min_grade: minGrade,
      }),
    });
    const rawItems = res.shortlist || res.candidates || res.recommendations || res.items || [];
    if (!rawItems.length) {
      state.shortlistPreview = [];
      renderShortlistPreviewCart();
      showToast("No open student loans match your shortlist filters.", "info");
      return;
    }
    state.shortlistPreview = rawItems.map((item) => ({
      loan_request_id: item.loan_request_id || item.id,
      borrower_name: item.borrower_name || "Verified Student",
      risk_grade: item.risk_grade || "B",
      purpose_category: item.purpose_category || "Student Loan",
      tenure_days: item.tenure_days || 30,
      slice_paise: Number(item.slice_paise || item.recommended_slice_paise || maxSlicePaise),
      selected: true,
    }));
    renderShortlistPreviewCart();
    showToast(`Preview ready: review and confirm ${state.shortlistPreview.length} candidate loan(s).`, "success");
  } catch (err) {
    showToast(err.message, "error");
  }
});

async function fundSlice(loanId, slicePaise) {
  try {
    const res = await apiFetch(`/api/loans/${loanId}/match`, {
      method: "POST",
      headers: { "Idempotency-Key": `MATCH-${loanId}-${Date.now()}` },
      body: JSON.stringify({ slice_paise: slicePaise }),
    });
    showToast(`Matched ${formatINR(slicePaise)} on ${loanId} (${res.status})`, "success");
    await refreshAll();
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function esignLoan(loanId) {
  try {
    const res = await apiFetch(`/api/loans/${loanId}/esign`, {
      method: "POST",
      body: JSON.stringify({ accepted_kfs: true }),
    });
    showToast(`e-Signed ${loanId}. All parties e-signed: ${res.all_parties_esigned ? "YES" : "Waiting on counterparty"}`, "success");
    await refreshAll();
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function fundEscrow(loanId) {
  try {
    await apiFetch(`/api/loans/${loanId}/escrow-fund`, {
      method: "POST",
      headers: { "Idempotency-Key": `ESC-${loanId}-${Date.now()}` },
      body: JSON.stringify({}),
    });
    showToast(`Funded LENDERS_ESCROW just-in-time for ${loanId}!`, "success");
    await refreshAll();
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function disburseLoan(loanId) {
  try {
    await apiFetch(`/api/loans/${loanId}/disburse`, {
      method: "POST",
      headers: { "Idempotency-Key": `DISB-${loanId}-${Date.now()}` },
      body: JSON.stringify({}),
    });
    showToast(`Disbursed ${loanId} from LENDERS_ESCROW & created EMI schedule!`, "success");
    await refreshAll();
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function repayLoan(loanId, amountPaise) {
  try {
    const res = await apiFetch(`/api/loans/${loanId}/repay`, {
      method: "POST",
      headers: { "Idempotency-Key": `REP-${loanId}-${Date.now()}` },
      body: JSON.stringify({ amount_paise: amountPaise }),
    });
    showToast(`Repayment settled via BORROWERS_ESCROW (${res.status})!`, "success");
    await refreshAll();
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function cancelCoolingOff(loanId) {
  if (!confirm(`Cancel loan ${loanId} under the RBI cooling-off window? Principal will be returned with 0% prepayment penalty.`)) {
    return;
  }
  try {
    const res = await apiFetch(`/api/loans/${encodeURIComponent(loanId)}/cooling-off-cancel`, {
      method: "POST",
      headers: { "Idempotency-Key": `COOL-${loanId}-${Date.now()}` },
      body: JSON.stringify({ reason: "Borrower cooling-off exit" }),
    });
    const returned = res.principal_to_return_paise != null ? formatINR(res.principal_to_return_paise) : "principal";
    showToast(`Loan ${loanId} cancelled under cooling-off period (${returned} returned · ₹0 penalty).`, "success");
    await refreshAll();
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function toggleLoanAutopay(loanId, enabled, rail = "UPI_AUTOPAY") {
  try {
    const res = await apiFetch(`/api/loans/${encodeURIComponent(loanId)}/autopay`, {
      method: "POST",
      headers: { "Idempotency-Key": `AUTO-${loanId}-${Date.now()}` },
      body: JSON.stringify({ enabled: Boolean(enabled), rail }),
    });
    showToast(
      `Mandate for ${loanId}: ${res.autopay_enabled ? `ACTIVE (${res.autopay_rail})` : "PAUSED"}`,
      "success"
    );
    await refreshAll();
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function triggerAutopaySweep() {
  const simDate = document.getElementById("autopay-sim-date")?.value || "";
  const btn = document.getElementById("autopay-sweep-btn");
  const statusEl = document.getElementById("autopay-sweep-status");

  if (btn) btn.disabled = true;
  if (statusEl) statusEl.textContent = "Sweeping due UPI Autopay & eNACH mandates into BORROWERS_ESCROW...";

  try {
    const res = await apiFetch("/api/admin/autopay/sweep", {
      method: "POST",
      headers: { "Idempotency-Key": `SWEEP-${Date.now()}` },
      body: JSON.stringify({ simulated_date: simDate || null }),
    });
    const msg = `Swept ${res.swept_count ?? 0} installment(s) (${formatINR(res.total_swept_paise || 0)}) via BORROWERS_ESCROW.`;
    if (statusEl) statusEl.textContent = msg;
    showToast(msg, "success");
    await refreshAll();
  } catch (err) {
    if (statusEl) statusEl.textContent = `Sweep failed: ${err.message}`;
    showToast(err.message, "error");
  } finally {
    if (btn) btn.disabled = false;
  }
}

document.getElementById("grievance-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const res = await apiFetch("/api/grievances", {
      method: "POST",
      body: JSON.stringify({
        category: document.getElementById("grv-category").value,
        subject: document.getElementById("grv-subject").value,
        description: document.getElementById("grv-desc").value,
      }),
    });
    document.getElementById("grv-subject").value = "";
    document.getElementById("grv-desc").value = "";
    showToast(`Grievance ${res.id} submitted to GRO (${res.gro_contact.name})!`, "success");
    await refreshAll();
  } catch (err) {
    showToast(err.message, "error");
  }
});

document.getElementById("erase-account-btn").addEventListener("click", async () => {
  if (!state.currentUser) return;
  if (!confirm(`Confirm DPDP Act 2023 Right to Erasure for ${state.currentUser.full_name}?`)) return;
  try {
    const res = await apiFetch(`/api/users/${state.currentUser.id}/erase`, { method: "POST", body: JSON.stringify({}) });
    showToast(`Personal data erased (Vault ID: ${res.statutory_vault_id})`, "success");
    await loadPublicOverview();
    const firstUser = state.overview.demo_directory[0];
    if (firstUser) await loginAsPersona(firstUser.id);
  } catch (err) {
    showToast(err.message, "error");
  }
});

async function triggerThreeWayRecon() {
  try {
    const res = await apiFetch("/api/admin/reconcile", { method: "POST", body: JSON.stringify({}) });
    showToast(`3-Way Recon ${res.id}: ${res.status}`, "success");
    await refreshAll();
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function triggerT1Sweep() {
  try {
    const res = await apiFetch("/api/admin/t1-sweep", { method: "POST", body: JSON.stringify({}) });
    showToast(`T+1 Sweep complete: ${res.t1_sweep.expired_flagged_count} expired flagged.`, "success");
    await refreshAll();
  } catch (err) {
    showToast(err.message, "error");
  }
}

document.getElementById("maker-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const res = await apiFetch("/api/admin/maker-checker", {
      method: "POST",
      body: JSON.stringify({
        action_type: document.getElementById("mc-action").value,
        target_id: "PLATFORM_POLICY",
        payload: { fee_bps: 300 },
        reason: document.getElementById("mc-reason").value,
      }),
    });
    document.getElementById("mc-reason").value = "";
    showToast(`Maker request ${res.id} raised for independent Checker review.`, "success");
    await refreshAll();
  } catch (err) {
    showToast(err.message, "error");
  }
});

async function decideMakerChecker(reqId, decision) {
  try {
    await apiFetch(`/api/admin/maker-checker/${reqId}/decide`, {
      method: "POST",
      body: JSON.stringify({ decision }),
    });
    showToast(`Maker-Checker ${reqId} ${decision}!`, "success");
    await refreshAll();
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function triggerGrievanceSweep() {
  try {
    const res = await apiFetch("/api/admin/grievances/sweep", { method: "POST", body: JSON.stringify({}) });
    showToast(`SLA Sweep: ${res.auto_escalated_ids.length} ticket(s) auto-escalated at 21d.`, "success");
    await refreshAll();
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function raiseTestIncident() {
  try {
    const res = await apiFetch("/api/admin/incidents", {
      method: "POST",
      body: JSON.stringify({
        incident_type: "ANOMALOUS_AUTH_PROBE",
        severity: "HIGH",
        summary: "Simulated CERT-In 6-hour incident drill triggered by Compliance Admin.",
      }),
    });
    showToast(`Incident ${res.id} logged! CERT-In 6h deadline: ${res.cert_in_deadline_utc}`, "success");
    await refreshAll();
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function downloadAuditBundle() {
  try {
    const bundle = await apiFetch("/api/audit/export");
    const blob = new Blob([JSON.stringify(bundle, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `PeerQuad_CISA_BCP_Audit_${new Date().toISOString().slice(0, 10)}.json`;
    a.click();
    URL.revokeObjectURL(url);
    showToast("CISA IS Audit & BCP Backup Servicer Bundle downloaded!", "success");
  } catch (err) {
    showToast(err.message, "error");
  }
}

/* ---------------- REGISTRATION KYC MODAL ---------------- */

function syncRegistrationModalFields() {
  const role = document.getElementById("reg-role").value;
  const tierSelect = document.getElementById("reg-kyc-tier");
  const tier1Opt = tierSelect.querySelector('option[value="TIER_1_LIGHT"]');

  if (role === "LENDER") {
    if (tier1Opt) tier1Opt.disabled = true;
    if (tierSelect.value === "TIER_1_LIGHT") {
      tierSelect.value = "TIER_2_BANK";
    }
  } else {
    if (tier1Opt) tier1Opt.disabled = false;
  }

  document.getElementById("student-extra-fields").classList.toggle("hidden", role !== "BORROWER");
  document.getElementById("bank-fields-row").classList.toggle("hidden", tierSelect.value === "TIER_1_LIGHT");
}

function openKycModal() {
  syncRegistrationModalFields();
  document.getElementById("kyc-modal").classList.add("open");
}
function closeKycModal() {
  document.getElementById("kyc-modal").classList.remove("open");
}

document.getElementById("open-kyc-modal-btn").addEventListener("click", openKycModal);
document.getElementById("mobile-kyc-btn").addEventListener("click", openKycModal);
document.getElementById("reg-role").addEventListener("change", syncRegistrationModalFields);
document.getElementById("reg-kyc-tier").addEventListener("change", syncRegistrationModalFields);

document.getElementById("send-otp-btn").addEventListener("click", async () => {
  try {
    const email = document.getElementById("reg-email").value.trim();
    const res = await apiFetch("/api/auth/otp/request", {
      method: "POST",
      body: JSON.stringify({ email }),
    });
    document.getElementById("reg-otp").value = res.demo_otp_preview;
    showToast(`OTP sent to ${res.email} (Sandbox Preview: ${res.demo_otp_preview})`, "success");
  } catch (err) {
    showToast(err.message, "error");
  }
});

document.getElementById("kyc-register-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const role = document.getElementById("reg-role").value;
    const kycTier = document.getElementById("reg-kyc-tier").value;
    const allowanceInr = Number(document.getElementById("reg-allowance").value || 0);
    const upiVal = document.getElementById("reg-upi").value.trim();
    const bankVal = document.getElementById("reg-bank").value.trim();
    const ifscVal = document.getElementById("reg-ifsc").value.trim().toUpperCase();

    const payload = {
      email: document.getElementById("reg-email").value,
      role,
      full_name: document.getElementById("reg-name").value,
      dob: document.getElementById("reg-dob").value,
      college_name: document.getElementById("reg-college").value,
      pan_number: document.getElementById("reg-pan").value.trim().toUpperCase(),
      kyc_tier: kycTier,
      otp_code: document.getElementById("reg-otp").value,
      aa_consent: kycTier === "TIER_3_FULL",
    };

    if (upiVal) payload.upi_vpa = upiVal;
    if (kycTier !== "TIER_1_LIGHT") {
      if (bankVal) payload.bank_account_number = bankVal;
      if (ifscVal) payload.bank_ifsc = ifscVal;
    }
    if (role === "BORROWER") {
      payload.academic_year = Number(document.getElementById("reg-year").value);
      payload.monthly_allowance_paise = Math.round(allowanceInr * 100);
    }

    const res = await apiFetch("/api/auth/register", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    closeKycModal();
    state.currentUser = res.user;
    showToast(`Welcome ${res.user.full_name}! Verified under ${getKycTierMeta(res.user.kyc_tier).label}.`, "success");
    await refreshAll();
    switchTab(role === "BORROWER" ? "borrower" : "lender");
  } catch (err) {
    showToast(err.message, "error");
  }
});

/* ---------------- STEP-UP KYC UPGRADE MODAL ---------------- */

function syncKycUpgradeFields() {
  const user = state.currentUser;
  if (!user) return;
  const targetTier = document.getElementById("ku-target-tier").value;
  const needsBank = user.kyc_tier === "TIER_1_LIGHT";
  document.getElementById("ku-bank-row").classList.toggle("hidden", !needsBank);
  document.getElementById("ku-aa-row").classList.toggle("hidden", targetTier !== "TIER_3_FULL");
  document.getElementById("ku-aa-consent").checked = targetTier === "TIER_3_FULL";
}

function openKycUpgradeModal() {
  const user = state.currentUser;
  if (!user) return;
  const curMeta = getKycTierMeta(user.kyc_tier);
  document.getElementById("ku-current-banner").innerHTML =
    `Current Status: <strong>${curMeta.label}</strong> (Ceiling: <strong>${formatINR(curMeta.maxPaise)}</strong>). Select your next verification tier below.`;

  const targetSelect = document.getElementById("ku-target-tier");
  const tier2Opt = targetSelect.querySelector('option[value="TIER_2_BANK"]');
  if (user.kyc_tier === "TIER_2_BANK") {
    if (tier2Opt) tier2Opt.disabled = true;
    targetSelect.value = "TIER_3_FULL";
  } else {
    if (tier2Opt) tier2Opt.disabled = false;
    targetSelect.value = "TIER_2_BANK";
  }

  syncKycUpgradeFields();
  document.getElementById("kyc-upgrade-modal").classList.add("open");
}

function closeKycUpgradeModal() {
  document.getElementById("kyc-upgrade-modal").classList.remove("open");
}

document.getElementById("ku-target-tier").addEventListener("change", syncKycUpgradeFields);

document.getElementById("kyc-upgrade-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const user = state.currentUser;
    const targetTier = document.getElementById("ku-target-tier").value;
    const payload = { target_tier: targetTier };

    if (user?.kyc_tier === "TIER_1_LIGHT") {
      const bank = document.getElementById("ku-bank").value.trim();
      const ifsc = document.getElementById("ku-ifsc").value.trim().toUpperCase();
      if (!bank || !ifsc) {
        showToast("Bank Account Number and IFSC are required for ₹1 penny-drop verification.", "error");
        return;
      }
      payload.bank_account_number = bank;
      payload.bank_ifsc = ifsc;
    }

    if (targetTier === "TIER_3_FULL") {
      const aaChecked = document.getElementById("ku-aa-consent").checked;
      if (!aaChecked) {
        showToast("Please grant Account Aggregator consent to upgrade to Tier 3 Full.", "error");
        return;
      }
      payload.aa_consent = true;
    }

    const res = await apiFetch("/api/auth/kyc-upgrade", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    closeKycUpgradeModal();
    const newTier = res.kyc_tier || res.user?.kyc_tier || targetTier;
    showToast(`KYC upgraded to ${getKycTierMeta(newTier).label}!`, "success");
    await refreshAll();
  } catch (err) {
    showToast(err.message, "error");
  }
});

/* ---------------- BOOTSTRAP ---------------- */
(async function init() {
  try {
    await loadPublicOverview();
    const firstStudent = (state.overview.demo_directory || []).find((u) => u.role === "BORROWER");
    if (firstStudent) {
      await loginAsPersona(firstStudent.id);
    }
    renderOverviewTab();
  } catch (err) {
    showToast(err.message, "error");
  }
})();