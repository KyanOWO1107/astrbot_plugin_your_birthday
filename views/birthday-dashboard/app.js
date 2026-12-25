(() => {
  "use strict";

  const PLUGIN_NAME = "astrbot_plugin_your_birthday";
  const MONTHS = ["1月", "2月", "3月", "4月", "5月", "6月", "7月", "8月", "9月", "10月", "11月", "12月"];

  const state = {
    overview: null,
    activeTab: "all", // all | friends | groups | manage-groups
    selectedMonth: null, // 1..12 or null
    search: "",
    groupId: "",
    zodiac: "",
    statusFilter: "all",
    groupSearch: "",
    drawerUserId: null,
    syncPollTimer: null,
    userOverrodeTheme: false,
  };

  // ---- Sandbox-safe Storage & Confirm Modal ----
  function safeStorageGet(key) {
    try {
      return window.localStorage ? window.localStorage.getItem(key) : null;
    } catch (_) {
      return null;
    }
  }

  function safeStorageSet(key, value) {
    try {
      if (window.localStorage) window.localStorage.setItem(key, value);
    } catch (_) {
      // Sandboxed iframe without allow-same-origin blocks localStorage; ignore safely.
    }
  }

  function askConfirm(title, message) {
    return new Promise((resolve) => {
      const backdrop = document.getElementById("confirmModalBackdrop");
      const titleEl = document.getElementById("confirmModalTitle");
      const msgEl = document.getElementById("confirmModalMessage");
      const btnOk = document.getElementById("btnConfirmOk");
      const btnCancel = document.getElementById("btnConfirmCancel");

      titleEl.textContent = title;
      msgEl.textContent = message;
      backdrop.classList.remove("hidden");

      const cleanup = (result) => {
        backdrop.classList.add("hidden");
        btnOk.removeEventListener("click", onOk);
        btnCancel.removeEventListener("click", onCancel);
        backdrop.removeEventListener("click", onBackdrop);
        resolve(result);
      };
      const onOk = () => cleanup(true);
      const onCancel = () => cleanup(false);
      const onBackdrop = (ev) => {
        if (ev.target === backdrop) cleanup(false);
      };
      btnOk.addEventListener("click", onOk);
      btnCancel.addEventListener("click", onCancel);
      backdrop.addEventListener("click", onBackdrop);
    });
  }

  // ---- AstrBot Plugin View Bridge (compatible with AstrBotPluginView & AstrBotPluginPage) ----
  function getBridge() {
    return window.AstrBotPluginView || window.AstrBotPluginPage || null;
  }

  function unwrapEnvelope(raw) {
    if (raw && typeof raw === "object") {
      if (raw.status === "error") {
        throw new Error(raw.message || raw.error || "请求失败");
      }
      if (raw.status === "ok" && "data" in raw) {
        return raw.data;
      }
    }
    return raw;
  }

  async function apiGet(endpoint) {
    const bridge = getBridge();
    if (bridge && typeof bridge.apiGet === "function") {
      return unwrapEnvelope(await bridge.apiGet(endpoint));
    }
    const resp = await fetch(`/api/v1/plugins/extensions/${PLUGIN_NAME}/${endpoint}`, { credentials: "same-origin" });
    if (!resp.ok) {
      throw new Error(`HTTP ${resp.status}`);
    }
    return unwrapEnvelope(await resp.json());
  }

  async function apiPost(endpoint, body = {}) {
    const bridge = getBridge();
    if (bridge && typeof bridge.apiPost === "function") {
      return unwrapEnvelope(await bridge.apiPost(endpoint, body));
    }
    const resp = await fetch(`/api/v1/plugins/extensions/${PLUGIN_NAME}/${endpoint}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      body: JSON.stringify(body),
    });
    if (!resp.ok) {
      throw new Error(`HTTP ${resp.status}`);
    }
    return unwrapEnvelope(await resp.json());
  }

  // ---- Helpers ----
  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function showToast(message, isError = false) {
    const container = document.getElementById("toastContainer");
    const el = document.createElement("div");
    el.className = "toast" + (isError ? " error" : "");
    el.textContent = message;
    container.appendChild(el);
    setTimeout(() => {
      el.remove();
    }, 3000);
  }

  function formatRelativeTime(ts) {
    if (!ts || ts <= 0) return "暂无活跃记录";
    const diff = Math.max(0, Math.floor(Date.now() / 1000) - ts);
    if (diff < 60) return "刚刚活跃";
    if (diff < 3600) return `${Math.floor(diff / 60)} 分钟前`;
    if (diff < 86400) return `${Math.floor(diff / 3600)} 小时前`;
    const days = Math.floor(diff / 86400);
    if (days < 365) return `${days} 天前`;
    return `${Math.floor(days / 365)} 年前`;
  }

  function avatarMarkup(user, sizeClass = "avatar") {
    const initial = escapeHtml((user.display_name || user.user_id || "?").slice(0, 1).toUpperCase());
    const url = escapeHtml(user.avatar_url || "");
    return `
      <div class="${sizeClass}">
        <img src="${url}" alt="${escapeHtml(user.display_name)}" loading="lazy"
             onerror="this.remove(); this.parentElement.textContent='${initial}';" />
      </div>
    `;
  }

  function listModeLabel(mode) {
    if (mode === "whitelist") return "仅白名单";
    if (mode === "blacklist") return "排除黑名单";
    return "全部开放";
  }

  function resolveNameDisplay(user, selectedGroupId = "") {
    let groupCard = "";
    if (selectedGroupId && Array.isArray(user.groups)) {
      const matched = user.groups.find((g) => g.group_id === selectedGroupId);
      if (matched && matched.card) groupCard = matched.card;
    }
    if (!groupCard) {
      groupCard = user.card || (Array.isArray(user.groups) ? (user.groups.find((g) => g.card)?.card || "") : "");
    }
    const qqNick = user.nickname || "";
    const remark = user.remark || "";
    const primary = qqNick || remark || groupCard || user.display_name || user.user_id;
    const secondary = [];
    if (groupCard && groupCard !== primary) {
      secondary.push({ tag: "群昵称", text: groupCard });
    }
    if (remark && remark !== primary && remark !== groupCard) {
      secondary.push({ tag: "备注", text: remark });
    }
    return { primary, groupCard, qqNick, remark, secondary };
  }

  // ---- Theme ----
  function initTheme() {
    const saved = safeStorageGet("your_birthday_theme");
    const preferDark = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
    const theme = saved || (preferDark ? "dark" : "light");
    applyTheme(theme, false);
  }

  function applyTheme(theme, persist = true) {
    document.documentElement.setAttribute("data-theme", theme);
    if (persist) {
      safeStorageSet("your_birthday_theme", theme);
    }
    const icon = document.getElementById("themeIcon");
    if (!icon) return;
    if (theme === "dark") {
      icon.innerHTML = '<path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"/>';
    } else {
      icon.innerHTML = '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/>';
    }
  }

  function syncThemeFromHostContext(ctx) {
    if (!ctx || typeof ctx !== "object" || state.userOverrodeTheme) return;
    if (typeof ctx.isDark === "boolean") {
      applyTheme(ctx.isDark ? "dark" : "light", false);
    } else if (ctx.theme === "dark" || ctx.theme === "light") {
      applyTheme(ctx.theme, false);
    }
  }

  // ---- Rendering ----
  function renderHeader() {
    const ov = state.overview;
    if (!ov) return;
    const cfg = ov.config;
    document.getElementById("todayPill").textContent = ov.today;
    document.getElementById("modePill").textContent = cfg.wish_mode === "llm" ? "LLM 智能祝福" : "固定文本模板";

    const groupText = cfg.enable_group_wish ? `群聊(${listModeLabel(cfg.group_list_mode)})` : "群聊关闭";
    const privText = cfg.enable_private_wish ? `私聊(${listModeLabel(cfg.private_list_mode)})` : "私聊关闭";
    const actText = cfg.enable_activity_filter ? `近 ${cfg.active_days} 天活跃` : "不限活跃度";
    const sched = ov.scheduler || {};
    const schedText = sched.running ? "调度运行中" : "调度未运行";
    document.getElementById("scheduleSummary").textContent =
      `每日 ${cfg.wish_time} (${cfg.timezone}) · ${groupText} · ${privText} · ${actText} · ${schedText}`;

    const btn = document.getElementById("btnAutoWish");
    const lbl = document.getElementById("autoWishLabel");
    if (cfg.enable_auto_wish) {
      btn.classList.add("on");
      lbl.textContent = "自动祝福已开启";
    } else {
      btn.classList.remove("on");
      lbl.textContent = "自动祝福已关闭";
    }
  }

  function renderSyncBanner(sync) {
    const banner = document.getElementById("syncBanner");
    const msg = document.getElementById("syncMessage");
    const counter = document.getElementById("syncCounter");
    const fill = document.getElementById("syncProgressFill");
    const spinner = document.getElementById("syncSpinner");
    const btnInc = document.getElementById("btnSyncIncremental");
    const btnForce = document.getElementById("btnSyncForce");

    if (!sync || (!sync.running && sync.phase === "idle")) {
      banner.classList.add("hidden");
      btnInc.disabled = false;
      btnForce.disabled = false;
      return;
    }

    banner.classList.remove("hidden");
    msg.textContent = sync.message || "正在同步...";
    const pct = Number(sync.progress_pct || 0);
    fill.style.width = `${Math.min(100, Math.max(sync.running ? 8 : 0, pct))}%`;
    counter.textContent = sync.profiles_total > 0
      ? `${sync.profiles_done} / ${sync.profiles_total} (${pct}%)`
      : (sync.running ? "拉取列表中..." : "已完成");

    if (sync.running) {
      spinner.classList.remove("hidden");
      btnInc.disabled = true;
      btnForce.disabled = true;
    } else {
      spinner.classList.add("hidden");
      btnInc.disabled = false;
      btnForce.disabled = false;
    }
  }

  function renderHeroAndKPIs() {
    const ov = state.overview;
    if (!ov) return;
    const { stats, today_birthdays, contacts } = ov;

    // KPIs
    document.getElementById("kpiUpcoming7").textContent = String(stats.upcoming_7_count);
    document.getElementById("kpiUpcoming30").textContent = `30 天内共 ${stats.upcoming_30_count} 位`;
    document.getElementById("kpiCoverage").textContent = `${stats.coverage_pct}%`;
    document.getElementById("kpiCoverageBar").style.width = `${stats.coverage_pct}%`;
    document.getElementById("kpiCoverageHint").textContent = `${stats.with_birthday} / ${stats.total_contacts} 位已收录`;
    document.getElementById("kpiRelations").textContent = `${stats.friends_count} / ${stats.groups_count}`;
    document.getElementById("kpiActiveHint").textContent = `满足活跃条件 ${stats.active_count} 位`;

    // Spotlight
    const card = document.getElementById("spotlightCard");
    const eyebrow = document.getElementById("spotlightEyebrow");
    const badge = document.getElementById("spotlightBadge");
    const body = document.getElementById("spotlightBody");

    if (today_birthdays.length > 0) {
      card.classList.add("celebrate");
      eyebrow.textContent = "🎂 今日寿星";
      badge.textContent = `${today_birthdays.length} 位过生日`;
      body.innerHTML = `<div class="today-list">${today_birthdays.map((u) => {
        const ageText = u.turning_age ? `${u.turning_age} 岁` : "";
        const nameInfo = resolveNameDisplay(u);
        const sub = [u.birthday_text, ageText, u.zodiac].filter(Boolean).join(" · ");
        const cardBadge = nameInfo.groupCard && nameInfo.groupCard !== nameInfo.primary
          ? `<div class="contact-card-line"><span class="name-tag">群昵称</span><span class="card-val">${escapeHtml(nameInfo.groupCard)}</span></div>`
          : "";
        return `
          <div class="today-chip" data-open-user="${escapeHtml(u.user_id)}">
            ${avatarMarkup(u, "avatar")}
            <div style="min-width:0">
              <div class="contact-name">${escapeHtml(nameInfo.primary)}</div>
              ${cardBadge}
              <div class="contact-qq">${escapeHtml(sub)}</div>
            </div>
          </div>
        `;
      }).join("")}</div>`;
    } else {
      card.classList.remove("celebrate");
      const nextPerson = contacts.find((c) => c.has_birthday && c.days_until !== null && c.days_until > 0);
      if (nextPerson) {
        eyebrow.textContent = "下一位寿星预告";
        badge.textContent = nextPerson.next_birthday_date;
        const nameInfo = resolveNameDisplay(nextPerson);
        const sub = [nextPerson.birthday_text, nextPerson.turning_age ? `将满 ${nextPerson.turning_age} 岁` : "", nextPerson.zodiac]
          .filter(Boolean)
          .join(" · ");
        const cardBadge = nameInfo.groupCard && nameInfo.groupCard !== nameInfo.primary
          ? `<div class="contact-card-line"><span class="name-tag">群昵称</span><span class="card-val">${escapeHtml(nameInfo.groupCard)}</span></div>`
          : "";
        body.innerHTML = `
          <div class="next-preview">
            <div class="next-preview-left" style="cursor:pointer" data-open-user="${escapeHtml(nextPerson.user_id)}">
              ${avatarMarkup(nextPerson, "avatar-lg")}
              <div>
                <div class="contact-name" style="font-size:17px">${escapeHtml(nameInfo.primary)}</div>
                ${cardBadge}
                <div class="muted small">${escapeHtml(sub)}</div>
              </div>
            </div>
            <div class="next-days-badge tabular">还有 ${nextPerson.days_until} 天</div>
          </div>
        `;
      } else {
        eyebrow.textContent = "今日寿星";
        badge.textContent = "暂无记录";
        body.innerHTML = `<p class="muted" style="margin:4px 0 0">尚未收录到生日数据。请先在「群聊名单管理」中勾选白名单群或直接点击右上角「增量同步」。</p>`;
      }
    }
  }

  function renderMonthStrip() {
    const ov = state.overview;
    if (!ov) return;
    const counts = ov.month_counts || [];
    const maxCount = Math.max(1, ...counts);
    const el = document.getElementById("monthStrip");
    const btnClear = document.getElementById("btnClearMonth");
    btnClear.classList.toggle("hidden", state.selectedMonth === null);

    el.innerHTML = MONTHS.map((label, idx) => {
      const m = idx + 1;
      const c = counts[idx] || 0;
      const heightPct = c > 0 ? Math.max(22, Math.round((c / maxCount) * 100)) : 12;
      const cls = [
        "month-cell",
        c > 0 ? "has-items" : "",
        state.selectedMonth === m ? "active" : "",
      ].filter(Boolean).join(" ");
      return `
        <button class="${cls}" type="button" data-month="${m}">
          <div class="month-bar-wrap">
            <div class="month-bar" style="height:${heightPct}%"></div>
          </div>
          <span class="month-name">${label}</span>
          <span class="month-count tabular">${c}人</span>
        </button>
      `;
    }).join("");
  }

  function renderTabCountsAndGroupOptions() {
    const ov = state.overview;
    if (!ov) return;
    const contacts = ov.contacts || [];
    const friendsCount = contacts.filter((c) => c.is_friend).length;
    const groupMembersCount = contacts.filter((c) => c.group_ids.length > 0).length;

    document.getElementById("countAll").textContent = String(contacts.length);
    document.getElementById("countFriends").textContent = String(friendsCount);
    document.getElementById("countGroupsView").textContent = String(groupMembersCount);
    document.getElementById("countManageGroups").textContent = String((ov.groups || []).length);

    const select = document.getElementById("groupSelect");
    const prev = state.groupId;
    select.innerHTML = `<option value="">全部群聊</option>` + (ov.groups || []).map((g) => {
      const tag = g.in_whitelist ? " [白]" : (g.in_blacklist ? " [黑]" : "");
      return `<option value="${escapeHtml(g.group_id)}">${escapeHtml(g.group_name)} (${escapeHtml(g.group_id)})${tag}</option>`;
    }).join("");
    select.value = prev;
  }

  function getFilteredContacts() {
    const ov = state.overview;
    if (!ov) return [];
    const q = state.search.trim().toLowerCase();

    return (ov.contacts || []).filter((c) => {
      if (state.activeTab === "friends" && !c.is_friend) return false;
      if (state.activeTab === "groups" && c.group_ids.length === 0) return false;
      if (state.groupId && !c.group_ids.includes(state.groupId)) return false;
      if (state.selectedMonth !== null && c.birthday_month !== state.selectedMonth) return false;
      if (state.zodiac && c.zodiac !== state.zodiac) return false;

      if (state.statusFilter === "has_bday" && !c.has_birthday) return false;
      if (state.statusFilter === "missing_bday" && c.has_birthday) return false;
      if (state.statusFilter === "active" && !c.is_active) return false;
      if (state.statusFilter === "whitelisted" && !c.in_user_whitelist && !c.in_private_whitelist) return false;
      if (state.statusFilter === "blacklisted" && !c.in_user_blacklist && !c.in_private_blacklist) return false;

      if (q) {
        const groupCards = (c.groups || []).map((g) => g.card || "").join(" ");
        const hay = `${c.display_name} ${c.nickname} ${c.remark} ${c.user_id} ${groupCards}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }

  function renderContacts() {
    const filtered = getFilteredContacts();
    const grid = document.getElementById("contactsGrid");
    const empty = document.getElementById("contactsEmpty");
    const meta = document.getElementById("contactsMeta");

    const monthHint = state.selectedMonth ? ` · 已筛选 ${state.selectedMonth} 月` : "";
    meta.textContent = `共匹配 ${filtered.length} 位联系人${monthHint}（按距离下次生日排序）`;

    if (filtered.length === 0) {
      grid.innerHTML = "";
      empty.classList.remove("hidden");
      return;
    }

    empty.classList.add("hidden");
    const renderList = filtered.slice(0, 300);
    grid.innerHTML = renderList.map((c) => {
      let badgeHtml = `<span class="countdown-badge missing">未收录</span>`;
      if (c.has_birthday && c.days_until !== null) {
        if (c.days_until === 0) {
          badgeHtml = `<span class="countdown-badge today">🎂 今天!</span>`;
        } else if (c.days_until <= 7) {
          badgeHtml = `<span class="countdown-badge soon tabular">${c.days_until} 天后</span>`;
        } else {
          badgeHtml = `<span class="countdown-badge tabular">${c.days_until} 天后</span>`;
        }
      }

      const bdayLine = c.has_birthday
        ? `
          <div class="bday-line">
            <strong class="tabular">${escapeHtml(c.birthday_text)}</strong>
            ${c.turning_age ? `<span class="muted tabular">将满 ${c.turning_age} 岁</span>` : ""}
            ${c.zodiac ? `<span class="muted">· ${escapeHtml(c.zodiac)}</span>` : ""}
            <span class="source-tag ${c.birthday_source === "manual" ? "manual" : ""}">${c.birthday_source === "manual" ? "手动" : "QQ"}</span>
          </div>
        `
        : `<div class="bday-line muted">未公开生日 · 点击可手动补录</div>`;

      const chips = [];
      if (c.is_friend) chips.push(`<span class="chip friend">好友</span>`);
      const showGroups = (c.groups || []).slice(0, 2);
      for (const g of showGroups) {
        chips.push(`<span class="chip" title="${escapeHtml(g.group_name)}">${escapeHtml(g.group_name)}</span>`);
      }
      if ((c.groups || []).length > 2) {
        chips.push(`<span class="chip">+${c.groups.length - 2} 群</span>`);
      }

      if (c.in_user_blacklist) {
        chips.push(`<span class="chip blacklist">全局黑名单</span>`);
      } else if (c.in_user_whitelist) {
        chips.push(`<span class="chip whitelist">白名单豁免</span>`);
      } else if (c.is_active) {
        chips.push(`<span class="chip active">近期活跃</span>`);
      } else {
        chips.push(`<span class="chip">近期沉默</span>`);
      }

      const nameInfo = resolveNameDisplay(c, state.groupId);
      const secondaryLines = nameInfo.secondary
        .map(
          (item) =>
            `<div class="contact-card-line" title="${escapeHtml(item.tag)}：${escapeHtml(item.text)}"><span class="name-tag">${escapeHtml(item.tag)}</span><span class="card-val">${escapeHtml(item.text)}</span></div>`
        )
        .join("");

      return `
        <article class="contact-card" data-open-user="${escapeHtml(c.user_id)}">
          <div class="contact-top">
            <div class="contact-id">
              ${avatarMarkup(c, "avatar")}
              <div class="contact-name-wrap">
                <div class="contact-name" title="${escapeHtml(nameInfo.primary)}">${escapeHtml(nameInfo.primary)}</div>
                ${secondaryLines}
                <div class="contact-qq tabular">QQ ${escapeHtml(c.user_id)}</div>
              </div>
            </div>
            ${badgeHtml}
          </div>
          ${bdayLine}
          <div class="chip-row">${chips.join("")}</div>
        </article>
      `;
    }).join("");

    if (filtered.length > 300) {
      meta.textContent += `（当前仅渲染前 300 条，可使用搜索或筛选缩小范围）`;
    }
  }

  function renderManageGroups() {
    const ov = state.overview;
    if (!ov) return;
    const cfg = ov.config;
    const banner = document.getElementById("groupModeBanner");
    banner.innerHTML = `当前群聊名单模式：<strong>${escapeHtml(listModeLabel(cfg.group_list_mode))}</strong>`
      + (cfg.respect_whitelist_on_sync && cfg.group_list_mode === "whitelist"
        ? ` · 白名单同步优化已开启：仅会拉取白名单群的成员生日资料。勾选群后可点击「同步此群」或右上角「增量同步」。`
        : ` · 可在此快捷管理群白名单与黑名单，变更将实时保存到插件配置。`);

    const q = state.groupSearch.trim().toLowerCase();
    const list = (ov.groups || []).filter((g) => {
      if (!q) return true;
      return `${g.group_name} ${g.group_id}`.toLowerCase().includes(q);
    });

    const container = document.getElementById("groupsManageList");
    if (list.length === 0) {
      container.innerHTML = `<div class="empty-state"><p>暂无群列表数据，请先点击右上角「增量同步」拉取机器人所在群聊。</p></div>`;
      return;
    }

    container.innerHTML = list.map((g) => {
      const statusChip = g.allowed
        ? `<span class="chip active">当前允许祝福</span>`
        : `<span class="chip">当前跳过</span>`;
      return `
        <div class="group-card">
          <div class="group-card-head">
            <div>
              <div class="group-card-name">${escapeHtml(g.group_name)}</div>
              <div class="contact-qq tabular">群号 ${escapeHtml(g.group_id)} · 成员 ${g.member_count} · 已同步 ${g.synced_member_count}</div>
            </div>
            ${statusChip}
          </div>
          <div class="group-card-actions">
            <button class="btn btn-ghost btn-sm ${g.in_whitelist ? "is-on" : ""}" type="button"
                    data-toggle-list="group_whitelist" data-target="${escapeHtml(g.group_id)}" data-present="${!g.in_whitelist}">
              ${g.in_whitelist ? "✓ 已在白名单" : "+ 加入白名单"}
            </button>
            <button class="btn btn-ghost btn-sm ${g.in_blacklist ? "is-block" : ""}" type="button"
                    data-toggle-list="group_blacklist" data-target="${escapeHtml(g.group_id)}" data-present="${!g.in_blacklist}">
              ${g.in_blacklist ? "✕ 已在黑名单" : "加入黑名单"}
            </button>
            <button class="btn btn-ghost btn-sm" type="button" data-sync-group="${escapeHtml(g.group_id)}">
              同步此群
            </button>
          </div>
        </div>
      `;
    }).join("");
  }

  function renderWorkspaceVisibility() {
    const isManage = state.activeTab === "manage-groups";
    document.getElementById("contactsFilterBar").classList.toggle("hidden", isManage);
    document.getElementById("contactsPanel").classList.toggle("hidden", isManage);
    document.getElementById("manageGroupsPanel").classList.toggle("hidden", !isManage);

    document.querySelectorAll(".tab").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.tab === state.activeTab);
    });

    if (isManage) {
      renderManageGroups();
    } else {
      renderContacts();
    }
  }

  // ---- Slide-over Member Drawer ----
  function openDrawer(userId) {
    const ov = state.overview;
    if (!ov) return;
    const user = (ov.contacts || []).find((c) => c.user_id === userId);
    if (!user) return;
    state.drawerUserId = userId;

    const nameInfo = resolveNameDisplay(user, state.groupId);
    document.getElementById("drawerAvatar").outerHTML = avatarMarkup(user, "avatar-lg").replace('<div class="avatar-lg">', '<div id="drawerAvatar" class="avatar-lg">');
    document.getElementById("drawerName").textContent = nameInfo.primary;
    const subParts = [`QQ ${user.user_id}`];
    if (nameInfo.groupCard && nameInfo.groupCard !== nameInfo.primary) subParts.push(`群昵称 ${nameInfo.groupCard}`);
    if (nameInfo.remark && nameInfo.remark !== nameInfo.primary) subParts.push(`备注 ${nameInfo.remark}`);
    document.getElementById("drawerSub").textContent = subParts.join(" · ");

    // Status chips
    const chips = [];
    if (user.has_birthday) {
      chips.push(`<span class="chip friend">🎂 ${escapeHtml(user.birthday_text)}${user.zodiac ? " · " + escapeHtml(user.zodiac) : ""}</span>`);
      chips.push(`<span class="chip">${user.birthday_source === "manual" ? "来源：手动覆写" : "来源：QQ 资料"}</span>`);
    } else {
      chips.push(`<span class="chip">未公开生日</span>`);
    }
    if (user.is_active) {
      chips.push(`<span class="chip active">活跃校验通过（${formatRelativeTime(user.last_active)}）</span>`);
    } else {
      chips.push(`<span class="chip">近期未活跃（${formatRelativeTime(user.last_active)}）</span>`);
    }
    if (user.will_wish_group) chips.push(`<span class="chip active">将触发群聊祝福</span>`);
    if (user.will_wish_private) chips.push(`<span class="chip active">将触发私聊祝福</span>`);
    if (!ov.config.enable_auto_wish) chips.push(`<span class="chip">总开关未开启</span>`);
    document.getElementById("drawerStatusChips").innerHTML = chips.join("");

    const bio = document.getElementById("drawerBio");
    const qqBday = user.onebot_birthday && user.onebot_birthday.month
      ? `QQ 原始生日：${user.onebot_birthday.year ? user.onebot_birthday.year + "年" : ""}${user.onebot_birthday.month}月${user.onebot_birthday.day}日`
      : "QQ 原始资料未返回生日";
    bio.textContent = user.long_nick ? `${qqBday} ｜ 个性签名：${user.long_nick}` : qqBday;

    // Pre-fill manual birthday form
    const mb = user.manual_birthday || {};
    document.getElementById("inputYear").value = mb.year || user.birthday_year || "";
    document.getElementById("inputMonth").value = mb.month || user.birthday_month || "";
    document.getElementById("inputDay").value = mb.day || user.birthday_day || "";
    document.getElementById("inputNote").value = mb.note || "";
    document.getElementById("btnClearManual").disabled = !(mb.month && mb.day);

    // Populate manual wish target dropdown
    const targetSelect = document.getElementById("drawerWishTarget");
    const targetOpts = [];
    if (user.is_friend) {
      targetOpts.push({ value: "private:", label: `私聊好友 · ${user.display_name}` });
    }
    for (const g of (user.groups || [])) {
      targetOpts.push({ value: `group:${g.group_id}`, label: `群聊 · ${g.group_name} (${g.group_id})` });
    }
    if (targetOpts.length === 0) {
      targetOpts.push({ value: "private:", label: `私聊 · QQ ${user.user_id}` });
    }
    targetSelect.innerHTML = targetOpts
      .map((o) => `<option value="${escapeHtml(o.value)}">${escapeHtml(o.label)}</option>`)
      .join("");
    const previewBox = document.getElementById("drawerWishPreviewBox");
    previewBox.classList.add("hidden");
    previewBox.textContent = "";

    // List toggle buttons
    const listButtons = [
      {
        key: "user_whitelist",
        active: user.in_user_whitelist,
        labelOn: "✓ 已在全局白名单",
        labelOff: "+ 加入全局白名单（豁免活跃）",
        cls: "is-on",
      },
      {
        key: "user_blacklist",
        active: user.in_user_blacklist,
        labelOn: "✕ 已在全局黑名单",
        labelOff: "加入全局黑名单（屏蔽）",
        cls: "is-block",
      },
    ];
    if (user.is_friend) {
      listButtons.push(
        {
          key: "private_whitelist",
          active: user.in_private_whitelist,
          labelOn: "✓ 私聊白名单",
          labelOff: "+ 加入私聊白名单",
          cls: "is-on",
        },
        {
          key: "private_blacklist",
          active: user.in_private_blacklist,
          labelOn: "✕ 私聊黑名单",
          labelOff: "加入私聊黑名单",
          cls: "is-block",
        }
      );
    }

    document.getElementById("drawerListActions").innerHTML = listButtons.map((b) => `
      <button class="btn btn-ghost btn-sm ${b.active ? b.cls : ""}" type="button"
              data-toggle-list="${b.key}" data-target="${escapeHtml(user.user_id)}" data-present="${!b.active}">
        ${b.active ? b.labelOn : b.labelOff}
      </button>
    `).join("");

    // Groups list
    const groupsEl = document.getElementById("drawerGroupsList");
    if (!user.groups || user.groups.length === 0) {
      groupsEl.innerHTML = `<p class="muted small" style="margin:0">${user.is_friend ? "仅 Bot 好友，暂无已同步的共同群聊。" : "暂无共同群聊记录。"}</p>`;
    } else {
      groupsEl.innerHTML = user.groups.map((g) => `
        <div class="drawer-group-row">
          <div>
            <strong>${escapeHtml(g.group_name)}</strong>
            <div class="contact-qq tabular">群号 ${escapeHtml(g.group_id)}${g.card ? " · 群名片 " + escapeHtml(g.card) : ""}</div>
          </div>
          <span class="muted small">${formatRelativeTime(g.last_active)}</span>
        </div>
      `).join("");
    }

    document.getElementById("drawerBackdrop").classList.remove("hidden");
    document.getElementById("memberDrawer").classList.remove("hidden");
  }

  function closeDrawer() {
    state.drawerUserId = null;
    document.getElementById("drawerBackdrop").classList.add("hidden");
    document.getElementById("memberDrawer").classList.add("hidden");
  }

  // ---- Data Loading & Polling ----
  async function loadOverview() {
    try {
      const data = await apiGet("overview");
      if (!data || typeof data !== "object" || !data.stats) {
        throw new Error("后端返回的概览数据格式异常");
      }
      state.overview = data;
      renderHeader();
      renderSyncBanner(state.overview.sync);
      renderHeroAndKPIs();
      renderMonthStrip();
      renderTabCountsAndGroupOptions();
      renderWorkspaceVisibility();
      if (state.drawerUserId) {
        openDrawer(state.drawerUserId);
      }
      if (state.overview.sync && state.overview.sync.running) {
        startSyncPolling();
      }
    } catch (err) {
      console.error(err);
      document.getElementById("scheduleSummary").textContent = `加载失败：${err.message || err}`;
      showToast(`加载失败：${err.message || err}`, true);
    }
  }

  function startSyncPolling() {
    if (state.syncPollTimer) return;
    state.syncPollTimer = setInterval(async () => {
      try {
        const sync = await apiGet("sync/status");
        if (sync && typeof sync === "object") {
          renderSyncBanner(sync);
          if (!sync.running) {
            clearInterval(state.syncPollTimer);
            state.syncPollTimer = null;
            showToast(sync.phase === "error" ? sync.message : "生日资料同步完成", sync.phase === "error");
            await loadOverview();
          }
        }
      } catch (err) {
        clearInterval(state.syncPollTimer);
        state.syncPollTimer = null;
      }
    }, 1200);
  }

  async function triggerSync({ force = false, groupId = "" } = {}) {
    try {
      const data = await apiPost("sync/start", { force, group_id: groupId });
      const sync = (data && data.sync) ? data.sync : data;
      renderSyncBanner(sync);
      startSyncPolling();
      showToast(groupId ? `开始同步群 ${groupId}...` : (force ? "已开始强制刷新同步..." : "已开始增量同步..."));
    } catch (err) {
      showToast(`同步失败：${err.message || err}`, true);
    }
  }

  function openTriggerModal() {
    document.getElementById("chkTriggerForce").checked = false;
    const area = document.getElementById("triggerResultArea");
    area.classList.add("hidden");
    area.innerHTML = "";
    document.getElementById("triggerModalBackdrop").classList.remove("hidden");
  }

  function closeTriggerModal() {
    document.getElementById("triggerModalBackdrop").classList.add("hidden");
  }

  function renderTriggerResult(summary) {
    const area = document.getElementById("triggerResultArea");
    area.classList.remove("hidden");
    const items = summary.items || [];
    const skipped = summary.skipped || [];
    const errors = summary.errors || [];
    const title = summary.dry_run
      ? `预览结果（${summary.wish_date}，未实际发送）：群聊 ${summary.sent_groups} 条、私聊 ${summary.sent_privates} 条（共 ${summary.sent_users} 人次）`
      : `触发完成（${summary.wish_date}）：已发送群聊 ${summary.sent_groups} 条、私聊 ${summary.sent_privates} 条（共 ${summary.sent_users} 人次）`;

    let html = `<div class="trigger-summary">${escapeHtml(title)}</div>`;
    if (items.length === 0 && errors.length === 0) {
      html += `<p class="muted small" style="margin:0">当前没有符合名单、活跃度与防重条件的今日待发寿星。</p>`;
    } else {
      html += items.map((item) => {
        const ch = item.channel_type === "group"
          ? `群聊 · ${item.target_name} (${item.target_id})`
          : `私聊 · ${item.target_name} (${item.target_id})`;
        const names = (item.names || []).join("、");
        return `
          <div class="trigger-item">
            <div class="trigger-item-head">
              <strong>${escapeHtml(ch)}</strong>
              <span class="source-tag ${item.mode === "llm" ? "manual" : ""}">${item.mode === "llm" ? "LLM" : "固定模板"}</span>
            </div>
            <div class="muted small">寿星：${escapeHtml(names)}</div>
            <div class="trigger-item-msg">${escapeHtml(item.message)}</div>
          </div>
        `;
      }).join("");
    }
    if (skipped.length > 0) {
      html += `
        <div class="trigger-item">
          <div class="trigger-item-head"><strong>今日被跳过寿星（${skipped.length} 条）</strong></div>
          <div class="small muted">${skipped.map((s) => {
            const ch = s.channel_type === "group" ? `群 ${s.target_name}` : "私聊";
            return `• ${escapeHtml(s.display_name)}（${escapeHtml(ch)}）：${escapeHtml(s.reason_text)}`;
          }).join("<br/>")}</div>
        </div>
      `;
    }
    if (errors.length > 0) {
      html += `<div class="trigger-item"><strong style="color:#d64545">异常信息</strong><div class="small">${errors.map(escapeHtml).join("<br/>")}</div></div>`;
    }
    area.innerHTML = html;
  }

  async function runManualTrigger({ dryRun }) {
    const force = document.getElementById("chkTriggerForce").checked;
    if (!dryRun) {
      const ok = await askConfirm(
        "确认立即手动触发今日祝福？",
        force
          ? "已勾选「强制重发」，将忽略今日防重记录并立即向符合条件的群/好友发送祝福消息。"
          : "将立即向今日尚未发送且符合黑白名单与活跃条件的群/好友发送祝福消息。"
      );
      if (!ok) return;
    }

    const btnPrev = document.getElementById("btnTriggerPreview");
    const btnSend = document.getElementById("btnTriggerSend");
    btnPrev.disabled = true;
    btnSend.disabled = true;
    try {
      const summary = await apiPost("wish/trigger", { dry_run: dryRun, force });
      renderTriggerResult(summary);
      showToast(dryRun ? "已生成今日待发预览" : `手动触发完成（共 ${summary.sent_users || 0} 人次）`);
      if (!dryRun) {
        await loadOverview();
      }
    } catch (err) {
      showToast(`手动触发失败：${err.message || err}`, true);
    } finally {
      btnPrev.disabled = false;
      btnSend.disabled = false;
    }
  }

  async function runDrawerManualWish({ dryRun }) {
    if (!state.drawerUserId) return;
    const rawTarget = document.getElementById("drawerWishTarget").value || "private:";
    const [channel, groupId = ""] = rawTarget.split(":");
    if (!dryRun) {
      const label = document.getElementById("drawerWishTarget").selectedOptions[0]?.textContent || rawTarget;
      const ok = await askConfirm(
        "确认手动发送生日祝福？",
        `将立即向「${label}」发送一条生日祝福消息。`
      );
      if (!ok) return;
    }

    const btnPrev = document.getElementById("btnDrawerWishPreview");
    const btnSend = document.getElementById("btnDrawerWishSend");
    const box = document.getElementById("drawerWishPreviewBox");
    btnPrev.disabled = true;
    btnSend.disabled = true;
    try {
      const res = await apiPost("wish/user", {
        user_id: state.drawerUserId,
        channel,
        group_id: groupId,
        dry_run: dryRun,
      });
      box.classList.remove("hidden");
      const modeTag = res.mode === "llm" ? "LLM" : "固定模板";
      const header = dryRun ? `【预览 · ${modeTag}】` : `【已发送 · ${modeTag}】`;
      box.textContent = `${header}\n${res.message || ""}`;
      showToast(dryRun ? "祝福文案预览已生成" : "已手动发送生日祝福");
    } catch (err) {
      showToast(`操作失败：${err.message || err}`, true);
    } finally {
      btnPrev.disabled = false;
      btnSend.disabled = false;
    }
  }

  // ---- Event Bindings ----
  function bindEvents() {
    document.getElementById("btnTheme").addEventListener("click", () => {
      state.userOverrodeTheme = true;
      const curr = document.documentElement.getAttribute("data-theme") || "light";
      applyTheme(curr === "dark" ? "light" : "dark", true);
    });

    document.getElementById("btnOpenTriggerModal").addEventListener("click", openTriggerModal);
    document.getElementById("btnCloseTriggerModal").addEventListener("click", closeTriggerModal);
    document.getElementById("triggerModalBackdrop").addEventListener("click", (e) => {
      if (e.target === e.currentTarget) closeTriggerModal();
    });
    document.getElementById("btnTriggerPreview").addEventListener("click", () => runManualTrigger({ dryRun: true }));
    document.getElementById("btnTriggerSend").addEventListener("click", () => runManualTrigger({ dryRun: false }));
    document.getElementById("btnDrawerWishPreview").addEventListener("click", () => runDrawerManualWish({ dryRun: true }));
    document.getElementById("btnDrawerWishSend").addEventListener("click", () => runDrawerManualWish({ dryRun: false }));

    document.getElementById("btnSyncIncremental").addEventListener("click", () => triggerSync({ force: false }));
    document.getElementById("btnSyncForce").addEventListener("click", async () => {
      const ok = await askConfirm(
        "确认强制刷新资料？",
        "强制刷新将忽略本地缓存，重新向 OneBot 拉取当前允许范围内的用户生日资料，可能需要较长时间。"
      );
      if (ok) {
        triggerSync({ force: true });
      }
    });

    document.getElementById("btnAutoWish").addEventListener("click", async () => {
      if (!state.overview) return;
      const nextState = !state.overview.config.enable_auto_wish;
      if (nextState) {
        const ok = await askConfirm(
          "确认开启自动生日祝福？",
          "开启后将在每日设定时间窗口内，向符合黑白名单与活跃条件的寿星自动发送生日祝福。"
        );
        if (!ok) return;
      }
      try {
        await apiPost("settings/auto_wish", { enabled: nextState });
        showToast(nextState ? "已开启自动生日祝福" : "已关闭自动生日祝福");
        await loadOverview();
      } catch (err) {
        showToast(`切换失败：${err.message || err}`, true);
      }
    });

    // Month filter
    document.getElementById("monthStrip").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-month]");
      if (!btn) return;
      const m = Number(btn.dataset.month);
      state.selectedMonth = state.selectedMonth === m ? null : m;
      if (state.activeTab === "manage-groups") state.activeTab = "all";
      renderMonthStrip();
      renderWorkspaceVisibility();
    });

    document.getElementById("btnClearMonth").addEventListener("click", () => {
      state.selectedMonth = null;
      renderMonthStrip();
      renderWorkspaceVisibility();
    });

    // Tabs
    document.querySelectorAll(".tab").forEach((tab) => {
      tab.addEventListener("click", () => {
        state.activeTab = tab.dataset.tab;
        renderWorkspaceVisibility();
      });
    });

    // Filters
    document.getElementById("searchInput").addEventListener("input", (e) => {
      state.search = e.target.value;
      renderContacts();
    });
    document.getElementById("groupSelect").addEventListener("change", (e) => {
      state.groupId = e.target.value;
      renderContacts();
    });
    document.getElementById("zodiacSelect").addEventListener("change", (e) => {
      state.zodiac = e.target.value;
      renderContacts();
    });
    document.getElementById("statusSelect").addEventListener("change", (e) => {
      state.statusFilter = e.target.value;
      renderContacts();
    });
    document.getElementById("groupSearchInput").addEventListener("input", (e) => {
      state.groupSearch = e.target.value;
      renderManageGroups();
    });

    // Delegated clicks: open drawer / toggle lists / sync single group
    document.addEventListener("click", async (e) => {
      const openBtn = e.target.closest("[data-open-user]");
      if (openBtn) {
        openDrawer(openBtn.dataset.openUser);
        return;
      }

      const toggleBtn = e.target.closest("[data-toggle-list]");
      if (toggleBtn) {
        const listKey = toggleBtn.dataset.toggleList;
        const targetId = toggleBtn.dataset.target;
        const present = toggleBtn.dataset.present === "true";
        try {
          await apiPost("lists/toggle", { list_key: listKey, target_id: targetId, present });
          showToast("名单已更新并保存");
          await loadOverview();
        } catch (err) {
          showToast(`更新名单失败：${err.message || err}`, true);
        }
        return;
      }

      const syncGroupBtn = e.target.closest("[data-sync-group]");
      if (syncGroupBtn) {
        triggerSync({ force: false, groupId: syncGroupBtn.dataset.syncGroup });
      }
    });

    // Drawer controls
    document.getElementById("btnCloseDrawer").addEventListener("click", closeDrawer);
    document.getElementById("drawerBackdrop").addEventListener("click", closeDrawer);
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        if (!document.getElementById("triggerModalBackdrop").classList.contains("hidden")) {
          closeTriggerModal();
        } else if (state.drawerUserId) {
          closeDrawer();
        }
      }
    });

    document.getElementById("btnRefreshSingle").addEventListener("click", async () => {
      if (!state.drawerUserId) return;
      try {
        showToast("正在从 OneBot 拉取最新资料...");
        await apiPost("user/refresh", { user_id: state.drawerUserId });
        showToast("资料已刷新");
        await loadOverview();
      } catch (err) {
        showToast(`刷新失败：${err.message || err}`, true);
      }
    });

    document.getElementById("manualBdayForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!state.drawerUserId) return;
      const yearRaw = document.getElementById("inputYear").value.trim();
      const month = Number(document.getElementById("inputMonth").value);
      const day = Number(document.getElementById("inputDay").value);
      const note = document.getElementById("inputNote").value.trim();
      try {
        await apiPost("user/birthday", {
          user_id: state.drawerUserId,
          year: yearRaw ? Number(yearRaw) : 0,
          month,
          day,
          note,
        });
        showToast("手动生日已保存");
        await loadOverview();
      } catch (err) {
        showToast(`保存失败：${err.message || err}`, true);
      }
    });

    document.getElementById("btnClearManual").addEventListener("click", async () => {
      if (!state.drawerUserId) return;
      try {
        await apiPost("user/birthday", { user_id: state.drawerUserId, clear: true });
        showToast("已清除手动覆写，恢复 QQ 原始资料");
        await loadOverview();
      } catch (err) {
        showToast(`清除失败：${err.message || err}`, true);
      }
    });
  }

  // ---- Init ----
  function reportFatal(err) {
    const msg = (err && err.message) ? err.message : String(err || "未知错误");
    const el = document.getElementById("scheduleSummary");
    if (el) el.textContent = `初始化失败：${msg}`;
    try {
      showToast(`初始化失败：${msg}`, true);
    } catch (_) {}
  }

  window.addEventListener("error", (ev) => reportFatal(ev.error || ev.message));
  window.addEventListener("unhandledrejection", (ev) => reportFatal(ev.reason));

  async function waitForBridge(timeoutMs = 3000) {
    const existing = getBridge();
    if (existing) return existing;
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      await new Promise((r) => setTimeout(r, 50));
      const found = getBridge();
      if (found) return found;
    }
    return null;
  }

  async function boot() {
    try {
      initTheme();
      bindEvents();
      const bridge = await waitForBridge(2000);
      if (bridge && typeof bridge.ready === "function") {
        try {
          const ctx = await Promise.race([
            bridge.ready(),
            new Promise((_, reject) => setTimeout(() => reject(new Error("AstrBot Bridge 初始化超时")), 8000)),
          ]);
          syncThemeFromHostContext(ctx);
          if (typeof bridge.onContext === "function") {
            bridge.onContext((nextCtx) => syncThemeFromHostContext(nextCtx));
          }
        } catch (err) {
          console.warn("Bridge ready warning:", err);
        }
      } else if (window.location.origin === "null") {
        throw new Error("未检测到 AstrBot PluginView Bridge SDK，请重载插件并强制刷新页面");
      }
      await loadOverview();
    } catch (err) {
      reportFatal(err);
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => { void boot(); }, { once: true });
  } else {
    void boot();
  }
})();
