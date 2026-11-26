/* 前端逻辑：认证、聊天、文件槽位（多文件）、处理（多输出）、按天使用记录。
   统一 {ok, error} 分支，永不白屏。 */
"use strict";

const state = {
  branding: null,
  user: null,
  convId: null,
  slots: [],       // [{id, fileId, name, status, error}] 文件槽位，可动态增删
  slotSeq: 0,
  busy: false,
  sessionTabs: [], // [{id, convId, label}] 顶部“会话N”标签
  sessionSeq: 0,   // 会话标签编号（递增）
  activeTabId: null, // 当前激活的会话标签（null = 主“会话”视图）
  view: "chat",      // 当前视图：chat / usage（用于顶部高亮互斥）
};

/* ---------- 基础工具 ---------- */
function $(id) { return document.getElementById(id); }

function toast(msg, isError) {
  const el = $("toast");
  el.textContent = msg;
  el.classList.toggle("error", !!isError);
  el.classList.remove("hidden");
  clearTimeout(el._t);
  el._t = setTimeout(() => el.classList.add("hidden"), 3500);
}

async function api(path, opts = {}) {
  const init = { headers: {}, ...opts };
  if (init.body && !(init.body instanceof FormData)) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(init.body);
  }
  let resp;
  try {
    resp = await fetch(path, init);
  } catch (e) {
    // 主动中断（语音通话打断等传 signal 的场景）不是网络故障，不打扰用户
    if (e && e.name !== "AbortError") toast("网络错误，请检查连接后重试", true);
    throw e;
  }
  let data = null;
  try { data = await resp.json(); } catch (e) { /* 非 JSON → 下面统一处理 */ }

  if (!data || data.ok !== true) {
    if (resp.status === 401 && path !== "/api/auth/me") {
      showAuth();
      toast("登录已过期，请重新登录", true);
    }
    const message = (data && data.error && data.error.message) || `请求失败（${resp.status}）`;
    const err = new Error(message);
    err.code = data && data.error && data.error.code;
    err.detail = data && data.error && data.error.detail;
    throw err;
  }
  return data;
}

/* ---------- 品牌 ---------- */
function applyBranding(b) {
  state.branding = b;
  document.title = b.title || "智能表格助手";
  $("brand-title").textContent = b.title || "";
  $("auth-logo").textContent = b.logo_text || b.title || "";
  const logo = b.logo_url
    ? `<img src="${b.logo_url}" alt="logo">`
    : (b.logo_text || "AI").slice(0, 2);
  $("brand-logo").innerHTML = logo;
  if (b.primary_color) document.documentElement.style.setProperty("--primary", b.primary_color);
  $("footer").textContent = b.footer || "";
  const showBanner = b.llm_mode === "api" && !b.llm_configured;
  $("llm-banner").classList.toggle("hidden", !showBanner);
  // 注册收口：closed 模式整个注册入口隐藏
  const regTab = document.querySelector('.auth-tab[data-tab="register"]');
  if (regTab) regTab.classList.toggle("hidden", (b.register_mode || "open") === "closed");
}

/* ---------- 视图切换 ---------- */
function showAuth() {
  $("auth-view").classList.remove("hidden");
  $("app-view").classList.add("hidden");
  state.user = null;
}

/* 刷新/重新登录后从后端恢复会话标签。
   消息、文件本就存在服务端数据库，刷新只丢前端标签条；这里拉回来按旧→新排列，
   停在主“会话”视图（不自动进任何会话），点哪个标签进哪个会话。 */
async function restoreSessionTabs() {
  try {
    const data = await api("/api/conversations");
    const convs = (data.conversations || []).slice().reverse(); // 服务端新→旧，标签要旧→新
    state.sessionTabs = [];
    state.sessionSeq = 0;
    convs.forEach(c => {
      const seq = ++state.sessionSeq;
      const raw = String(c.title || "").trim();
      state.sessionTabs.push({
        id: "st-" + seq,
        convId: c.id,
        label: (!raw || raw === "新会话") ? ("会话" + seq) : raw.slice(0, 24),
        auto: !raw || raw === "新会话",  // 未命名过的会话，首条消息仍可自动生成名
      });
    });
    state.activeTabId = null;
    state.convId = null;      // 主视图：文件列表显示全部
    renderSessionTabs();
    switchView("chat");
  } catch (e) { /* 兜底：恢复失败不影响正常使用 */ }
}

async function showApp(user) {
  state.user = user;
  $("auth-view").classList.add("hidden");
  $("app-view").classList.remove("hidden");
  $("user-name").textContent = user.username;
  // 管理入口仅对管理员显示
  $("tab-admin").classList.toggle("hidden", user.role !== "admin");
  if (!state.slots.length) addSlot();  // 至少一个上传位置
  await restoreSessionTabs();  // 刷新后把已有会话标签恢复出来
  await loadFiles();
  initReminders();  // 到点提醒：进应用即查一次，之后每分钟一轮
}

function switchView(name) {
  state.view = name;  // 记录当前视图，供会话标签高亮互斥判断
  document.querySelectorAll(".tab").forEach(t => {
    // 主“会话”tab：仅在聊天视图且没有激活会话标签时高亮（点使用记录时也熄灭）
    if (t.dataset.view === "chat") t.classList.toggle("active", name === "chat" && !state.activeTabId);
    else t.classList.toggle("active", t.dataset.view === name);
  });
  ["chat", "usage", "admin"].forEach(v => $("view-" + v).classList.toggle("hidden", v !== name));
  renderSessionTabs();  // 使用记录视图下熄灭所有会话标签
  if (name === "usage") { loadRecords(); loadClosedConvs(); }
  if (name === "admin") { loadAdminLLM(); loadAdminRegister(); loadAdminBackup(); loadAdminUsers(); }
}

/* ---------- 记事提醒：到点站内弹窗（是否到期由后端按北京时间判定） ----------
   客户选择只做站内提醒：页面开着时每分钟查一次，到点立即弹；关着页面则下次打开时补弹。 */
const remindState = { shown: {}, timer: null };

async function pollReminders() {
  if (!state.user) return;
  try {
    const data = await api("/api/reminders/due");
    (data.reminders || []).forEach(r => {
      if (remindState.shown[r.id]) return;
      remindState.shown[r.id] = true;
      showRemindCard(r);
    });
  } catch (e) { /* 静默：提醒失败绝不影响聊天与处理 */ }
}

function showRemindCard(r) {
  const box = $("remind-box");
  if (!box) return;
  const el = document.createElement("div");
  el.className = "remind-card";
  const at = String(r.remind_at || "")
    .replace(/^\d{4}-/, "").replace("-", "月").replace(" ", "日 ");
  el.innerHTML = `<div class="rt">提醒 · ${at}</div><div class="rc"></div>`
    + `<button type="button">知道了</button>`;
  el.querySelector(".rc").textContent = r.content || "";
  el.querySelector("button").addEventListener("click", async () => {
    const btn = el.querySelector("button");
    btn.disabled = true;
    try { await api(`/api/reminders/${r.id}/done`, { method: "POST" }); }
    catch (e) { /* 兜底：接口失败也从界面移除，避免反复打扰 */ }
    el.remove();
    if (!box.children.length) box.classList.add("hidden");
  });
  box.classList.remove("hidden");
  box.appendChild(el);
}

function initReminders() {
  pollReminders();
  if (remindState.timer) return;  // 登录/切视图可能多次进入，定时器只建一个
  remindState.timer = setInterval(pollReminders, 60000);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) pollReminders();  // 切回页面立刻补查，不用等下一分钟
  });
}

/* ---------- 认证 ---------- */
let authMode = "login";

function setAuthMode(mode) {
  authMode = mode;
  document.querySelectorAll(".auth-tab").forEach(t => t.classList.toggle("active", t.dataset.tab === mode));
  $("auth-submit").textContent = mode === "login" ? "登录" : "注册";
  $("auth-msg").textContent = "";
  // 注册收口：closed 隐藏注册入口提示；invite 显示邀请码输入框
  const rmode = (state.branding && state.branding.register_mode) || "open";
  $("auth-invite-wrap").classList.toggle("hidden", !(mode === "register" && rmode === "invite"));
}

async function initAuth() {
  document.querySelectorAll(".auth-tab").forEach(t =>
    t.addEventListener("click", () => setAuthMode(t.dataset.tab)));

  $("auth-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const username = $("auth-username").value.trim();
    const password = $("auth-password").value;
    const body = { username, password };
    if (authMode === "register") {
      const code = ($("auth-invite").value || "").trim();
      if (code) body.invite_code = code;
    }
    try {
      const data = await api(`/api/auth/${authMode}`, {
        method: "POST",
        body,
      });
      await showApp(data.user);
      $("auth-password").value = "";
    } catch (err) {
      $("auth-msg").textContent = err.message;
    }
  });

  $("btn-logout").addEventListener("click", async () => {
    try { await api("/api/auth/logout", { method: "POST" }); } catch (e) { /* 兜底：本地也退出 */ }
    showAuth();
  });

  initChangePwd();
  initPwaInstall();
}

/* ---------- PWA：站内常驻「添加到桌面」入口（浏览器菜单会藏，站内按钮不藏） ----------
   平台限制：浏览器隐私策略不允许网页检测桌面是否已有图标，按业界三态处理：
   ①以桌面图标打开（standalone）或本次会话已装 → 提示「桌面上已经存在」；
   ②浏览器给出安装通道（beforeinstallprompt）→ 点击弹原生安装，同意后提示「已经添加到桌面」；
   ③两样都没有（iOS、或浏览器把菜单藏了的场景）→ 弹手动引导，文案先说「桌面已有可直接用」。 */
let _deferredPrompt = null;
let _justInstalled = false;
function initPwaInstall() {
  window.addEventListener("beforeinstallprompt", (e) => { e.preventDefault(); _deferredPrompt = e; });
  window.addEventListener("appinstalled", () => {
    _deferredPrompt = null;
    if (!_justInstalled) { _justInstalled = true; toast("已经添加到桌面"); }
  });
  const btn = $("btn-install");
  if (!btn) return;
  btn.addEventListener("click", async () => {
    const standalone = window.matchMedia("(display-mode: standalone)").matches
      || window.navigator.standalone === true;
    if (standalone || _justInstalled) {
      toast("桌面上已经存在，直接点桌面图标打开即可");
      return;
    }
    if (_deferredPrompt) {
      try {
        _deferredPrompt.prompt();
        const choice = await _deferredPrompt.userChoice;
        if (choice && choice.outcome === "accepted" && !_justInstalled) {
          _justInstalled = true;
          toast("已经添加到桌面");
        }
      } catch (e) { showInstallGuide(); }
      _deferredPrompt = null;
      return;
    }
    showInstallGuide();
  });
  $("install-close").addEventListener("click", () => $("install-modal").classList.add("hidden"));
}
function showInstallGuide() {
  const isIOS = /iPhone|iPad|iPod/.test(navigator.userAgent);
  $("install-title").textContent = isIOS ? "添加到桌面（iPhone）" : "添加到桌面";
  $("install-text").innerHTML = isIOS
    ? "<p>① 桌面上已有「表格助手」图标？直接用即可。</p>"
      + "<p>② 没有的话：点 Safari 底部中间的 <b>分享</b> 按钮（方框＋向上箭头），"
      + "下滑找到 <b>添加到主屏幕</b> → 点<b>添加</b>，桌面就会出现图标。</p>"
    : "<p>① 桌面上已有「表格助手」图标？直接用即可。</p>"
      + "<p>② 没有的话：点浏览器右上角 <b>⋮ 菜单</b>，找 <b>添加到桌面</b>"
      + "（有的版本在 ⋮ → 分享 里）→ 确认即可。</p>";
  $("install-modal").classList.remove("hidden");
}

/* ---------- 修改我的密码（顶栏入口，管理员与客户同用，需验原密码） ---------- */
function initChangePwd() {
  const mask = $("chpwd-modal");
  if (!mask) return;
  const save = $("chpwd-save");
  $("btn-chpwd").onclick = () => {
    $("chpwd-old").value = ""; $("chpwd-new").value = ""; $("chpwd-new2").value = "";
    save.disabled = false;
    mask.classList.remove("hidden");
  };
  $("chpwd-cancel").onclick = () => mask.classList.add("hidden");
  save.onclick = async () => {
    const oldPwd = $("chpwd-old").value;
    const newPwd = $("chpwd-new").value;
    if (newPwd.length < 6) { toast("新密码至少 6 位", true); return; }
    if (newPwd !== $("chpwd-new2").value) { toast("两次输入的新密码不一致", true); return; }
    save.disabled = true;  // 防连点
    try {
      await api("/api/auth/password", {
        method: "POST",
        body: { old_password: oldPwd, new_password: newPwd },
      });
      toast("密码修改成功，下次登录请使用新密码");
      mask.classList.add("hidden");
    } catch (err) { toast(err.message, true); save.disabled = false; }
  };
}

/* ---------- 会话标签（顶部：会话 / ＋新会话 / 会话1 / 会话2 …，可关闭、可改名） ---------- */
/* 手机端聊天区高度占位实测：顶栏(可能折两行)+横幅+导航条(会话标签换行会变高)+页脚。
   写死像素在这些条变高时会把页脚顶出视口，故每次布局变化后重算。 */
function syncViewOffset() {
  const h = (sel) => {
    const el = document.querySelector(sel);
    return (el && !el.classList.contains("hidden")) ? el.offsetHeight : 0;
  };
  // 20 = main 上下 padding，18 = 原写死 156px 里除元素实测外的固定间隙（宁可略留白，不可把页脚顶出视口）
  // 手机端导航条下方还有一条会话横条，也要算进占位
  const offset = h(".topbar") + h("#llm-banner") + h(".tabs") + h("#conv-rail")
               + h(".footer") + 38;
  document.body.style.setProperty("--view-offset", offset + "px");
}

function renderSessionTabs() {
  const box = $("session-tabs");
  if (!box) return;
  box.innerHTML = "";
  state.sessionTabs.forEach(t => {
    const span = document.createElement("span");
    const active = state.view === "chat" && t.id === state.activeTabId;
    span.className = "session-tab" + (active ? " active" : "");
    // 点击标签任意位置（含 padding 区域）都切换到该会话
    span.onclick = () => activateSessionTab(t.id);
    span.ondblclick = (e) => { e.stopPropagation(); renameSessionTab(t.id); };
    const label = document.createElement("span");
    label.className = "session-tab-label";
    label.textContent = t.label;
    label.title = "双击重命名";
    const close = document.createElement("button");
    close.type = "button";
    close.className = "session-tab-close";
    close.textContent = "×";
    close.title = "关闭会话";
    close.onclick = (e) => { e.stopPropagation(); closeSessionTab(t.id); };
    span.appendChild(label);
    span.appendChild(close);
    box.appendChild(span);
  });
  renderConvRail();  // 手机端左侧常驻会话栏与顶部标签同源，保持一致
  syncViewOffset();  // 标签行数变化（手机端换行）→ 重算聊天区顶部占位
}

/* ---------- 手机端会话抽屉：左侧滑出，会话列表 + 新建 + 使用记录/管理 ---------- */
function renderConvRail() {
  const list = $("conv-rail-list");
  if (!list) return;
  list.innerHTML = "";
  if (!state.sessionTabs.length) {
    const p = document.createElement("div");
    p.className = "conv-rail-empty";
    p.textContent = "暂无会话";
    list.appendChild(p);
    return;
  }
  state.sessionTabs.forEach(t => {
    const item = document.createElement("button");
    item.type = "button";
    const active = state.view === "chat" && t.id === state.activeTabId;
    item.className = "conv-rail-item" + (active ? " active" : "");
    const name = document.createElement("span");
    name.className = "rail-name";
    name.textContent = t.label;
    const close = document.createElement("span");
    close.className = "rail-close";
    close.textContent = "×";
    close.title = "关闭会话";
    close.onclick = async (e) => {
      e.stopPropagation();
      // 手机横条空间小，先确认一次，避免又误点（关闭可恢复，但少打扰）
      const ok = await confirmModal("关闭会话",
        `确定关闭《${t.label}》吗？消息和文件都会保留，可在「使用记录 → 已关闭的会话」里恢复。`);
      if (ok) closeSessionTab(t.id);
    };
    item.appendChild(name);
    item.appendChild(close);
    item.title = t.label;
    item.onclick = () => activateSessionTab(t.id);
    list.appendChild(item);
  });
  // 手机横条：当前会话自动滑到可见区域（桌面隐藏时此调用无副作用）
  const act = list.querySelector(".conv-rail-item.active");
  if (act && act.scrollIntoView) {
    act.scrollIntoView({ block: "nearest", inline: "center" });
  }
}

function initConvRail() {
  const nw = $("conv-rail-new");
  if (nw) nw.onclick = () => createConversation();
}

/* 新建后端会话 → 追加标签并激活；有会话名用会话名，否则默认“会话N” */
function addSessionTab(conv) {
  try {
    const seq = ++state.sessionSeq;
    const raw = String((conv && conv.title) || "").trim();
    const tab = {
      id: "st-" + seq,
      convId: conv.id,
      label: (!raw || raw === "新会话") ? ("会话" + seq) : raw.slice(0, 24),
      auto: !raw || raw === "新会话",  // 尚未生成过名字 → 首条消息可自动生成
    };
    state.sessionTabs.push(tab);
    state.activeTabId = tab.id;
    state.convId = conv.id;
    renderSessionTabs();
    // 新标签追加在最右，自动滚动让它可见
    requestAnimationFrame(() => {
      const box = $("session-tabs");
      if (box) box.scrollLeft = box.scrollWidth;
    });
    return tab;
  } catch (e) { return null; }  // 兜底：标签失败不阻断聊天
}

/* 双击标签改名（持久化到后端，失败仅提示不中断） */
async function renameSessionTab(id) {
  const tab = state.sessionTabs.find(t => t.id === id);
  if (!tab) return;
  try {
    const name = (window.prompt("会话名称：", tab.label) || "").trim();
    if (!name || name === tab.label) return;
    const data = await api(`/api/conversations/${tab.convId}`, { method: "PUT", body: { title: name } });
    tab.label = data.title || name;
    tab.auto = false;  // 手动改过名后不再自动覆盖
    renderSessionTabs();
  } catch (err) { toast(err.message || "重命名失败", true); }
}

/* 首条消息自动生成会话名（仅当标签仍为默认名，失败静默不影响聊天） */
async function autoTitleSession(text) {
  try {
    const tab = state.sessionTabs.find(t => t.convId === state.convId);
    if (!tab || !tab.auto) return;
    const title = String(text || "").trim().slice(0, 20);
    if (!title) return;
    const data = await api(`/api/conversations/${state.convId}`, { method: "PUT", body: { title } });
    tab.label = data.title || title;
    tab.auto = false;
    renderSessionTabs();
  } catch (e) { /* 兜底：命名失败不影响聊天 */ }
}

async function activateSessionTab(id) {
  const tab = state.sessionTabs.find(t => t.id === id);
  if (!tab) return;
  state.activeTabId = tab.id;
  renderSessionTabs();
  switchView("chat");
  await openConversation(tab.convId);
}

async function closeSessionTab(id) {
  try {
    const idx = state.sessionTabs.findIndex(t => t.id === id);
    if (idx < 0) return;
    const tab = state.sessionTabs[idx];
    // 先持久化到服务端（closed=1）：关闭后刷新不再恢复；失败则保留标签并提示
    try {
      await api(`/api/conversations/${tab.convId}`, { method: "DELETE" });
    } catch (err) {
      toast("关闭会话失败，请重试：" + err.message, true);
      return;
    }
    state.sessionTabs.splice(idx, 1);
    toast("会话已关闭，可在「使用记录 → 已关闭的会话」里恢复");
    if (state.activeTabId === id) {
      state.activeTabId = null;
      const neighbor = state.sessionTabs[idx] || state.sessionTabs[idx - 1];
      if (neighbor) {
        renderSessionTabs();
        activateSessionTab(neighbor.id);  // 关闭当前 → 激活相邻会话
        return;
      }
      // 没有剩余标签 → 回到主“会话”视图（空聊天 + 全部文件）
      showMainChat();
      return;
    }
    renderSessionTabs();
  } catch (e) { renderSessionTabs(); }  // 兜底：关闭失败不中断
}

async function openConversation(id) {
  state.convId = id;
  try {
    const data = await api(`/api/conversations/${id}/messages`);
    const box = $("chat-messages");
    box.innerHTML = "";
    if (!data.messages.length) {
      addBubble("assistant", "这是一个新会话，请描述你的需求。");
    }
    data.messages.forEach(m => addBubble(m.role, m.content));
    // r48：会话最后一条是“待确认”回复 → 刷新/切会话后恢复确认卡（摘要已随消息持久化）
    const lastMsg = data.messages[data.messages.length - 1];
    if (lastMsg && lastMsg.confirm) addConfirmCard(lastMsg.confirm);
    scrollChat();
    checkJobStatus();  // 上次的处理可能在后台还没跑完 → 显示「处理中/已中断」
  } catch (err) { toast(err.message, true); }
  const files = (await loadFiles()) || [];  // 切到该会话 → 文件列表刷新为该会话的文件
  // 槽位绑定本会话：只预填该会话自己的输入文件（防止文件跨会话串显）。
  // 列表接口按 id 降序返回 → 恢复槽位前转回升序（先上传=文件A=FILE_1），
  // 与聊天侧映射口径一致；曾直接用降序导致处理时 FILE_N 与聊天完全错位（r43 事故）
  setSlots(files.filter(f => f.kind === "input" && f.status === "ok")
    .reverse()  // 降序 → 升序：文件A=最先上传=FILE_1，与聊天映射一致
    .map(f => ({ fileId: f.id, name: f.original_name, status: `✅ ${f.original_name}` })));
}

/* 回到主“会话”视图：无激活会话、文件列表显示全部、欢迎语 */
function showMainChat() {
  state.activeTabId = null;
  state.convId = null;
  renderSessionTabs();
  switchView("chat");
  $("chat-messages").innerHTML = "";
  addBubble("assistant", "你好，请描述你的表格处理需求；上传文件、与 AI 聊清楚需求并确认后，将自动生成结果文件。");
  loadFiles();
  setSlots([]);  // 主视图不属于任何会话 → 槽位回到一个空位（防串显）
}

/* 新建后端会话并激活标签（新会话按钮 / 无会话时上传文件共用） */
async function createConversation() {
  const c = await api("/api/conversations", { method: "POST", body: {} });
  addSessionTab(c);  // 在“会话”右侧追加“会话N”标签
  switchView("chat");
  $("chat-messages").innerHTML = "";
  addBubble("assistant", "新会话已创建，请描述你的需求。");
  await loadFiles();  // 新会话的文件列表为空
  return c;
}

function addBubble(role, text) {
  const box = $("chat-messages");
  const div = document.createElement("div");
  div.className = "msg " + (role === "user" ? "user" : role === "error" ? "error" : "assistant");
  const bub = document.createElement("div");
  bub.className = "bubble";
  if (role === "assistant") bub.innerHTML = renderMarkdown(text);  // AI 回复渲染 Markdown
  else bub.textContent = text;
  div.appendChild(bub);
  box.appendChild(div);
  scrollChat();
  return div;
}

function scrollChat() {
  const box = $("chat-messages");
  box.scrollTop = box.scrollHeight;
}

/* 多行输入框自动增高（发送后回缩到一行） */
function autoGrow() {
  const ta = $("chat-text");
  if (!ta) return;
  ta.style.height = "auto";
  ta.style.height = Math.min(ta.scrollHeight, 170) + "px";
}

/* 流式标记裁剪：增量渲染时先不显示 [[CONFIRM]]/[[QUERY]] 标记块（权威结果由 final 事件整体替换） */
function stripMarkers(s) {
  const i1 = s.indexOf("[[CONFIRM]]");
  const i2 = s.indexOf("[[QUERY]]");
  let cut = -1;
  if (i1 >= 0) cut = i1;
  if (i2 >= 0 && (cut < 0 || i2 < cut)) cut = i2;
  return cut >= 0 ? s.slice(0, cut) : s;
}

/* 流式发消息（SSE）：成功返回 {reply, confirm}；期间每个增量回调 onDelta(delta)。
   opts（可选）：{signal, mode} —— signal 供语音通话打断；mode=voice_call 走通话风格回复。
   回退与兜底（只能向好处发展）：
   - 后端还是旧版（404/405，请求未被处理）→ 自动回退旧非流式端点，结果结构一致；
   - 门禁/校验等权威错误（非200 JSON）→ 与旧路径一样抛错，不重复提交（消息可能已落库）；
   - 流断开且没拿到 final → 抛“回复不完整”错误，绝不静默吞掉。 */
async function postChatStream(convId, content, onDelta, opts) {
  const signal = opts && opts.signal;
  const body = { content };
  if (opts && opts.mode) body.mode = opts.mode;
  if (opts && opts.voice) body.voice = true;  // 语音来源标记（后端对文本做同音字纠正引导）
  const fallbackOld = () =>
    api(`/api/conversations/${convId}/messages`, { method: "POST", body, signal });
  let resp;
  try {
    resp = await fetch(`/api/conversations/${convId}/messages/stream`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
      signal,
    });
  } catch (e) {
    if (e && e.name !== "AbortError") toast("网络错误，请检查连接后重试", true);
    throw e;
  }
  if (resp.status === 404 || resp.status === 405) return fallbackOld();
  const ctype = resp.headers.get("content-type") || "";
  if (!resp.ok || !ctype.includes("text/event-stream")) {
    let data = null;
    try { data = await resp.json(); } catch (e) { /* 非 JSON 走统一错误 */ }
    if (data && data.ok === true) return data;  // 意外返回了普通成功 JSON，直接用
    const message = (data && data.error && data.error.message) || `请求失败（${resp.status}）`;
    const err = new Error(message);
    err.code = data && data.error && data.error.code;
    err.detail = data && data.error && data.error.detail;
    throw err;
  }
  const reader = resp.body.getReader();
  const dec = new TextDecoder();
  let buf = "";
  let reply = null, confirm = null, errored = null, autoProc = false;
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += dec.decode(value, { stream: true });
    let idx;
    while ((idx = buf.indexOf("\n\n")) >= 0) {
      const frame = buf.slice(0, idx);
      buf = buf.slice(idx + 2);
      const line = frame.split("\n").find(l => l.startsWith("data:"));
      if (!line) continue;
      let obj = null;
      try { obj = JSON.parse(line.slice(5).trim()); } catch (e) { continue; }
      if (obj && typeof obj.delta === "string") onDelta(obj.delta);
      else if (obj && obj.final) { reply = obj.final.reply; confirm = obj.final.confirm; autoProc = !!obj.final.auto_process; }
      else if (obj && obj.error) errored = obj.error;
    }
  }
  if (errored) {
    const err = new Error(errored.message || "请求失败");
    err.code = errored.code;
    throw err;
  }
  if (reply == null) throw new Error("连接中断，回复不完整，请重试");
  return { reply, confirm, auto_process: autoProc };
}

async function sendChat() {
  const input = $("chat-text");
  const content = input.value.trim();
  if (!content || state.busy) return;
  input.value = "";
  autoGrow();  // 清空后回缩
  addBubble("user", content);

  if (!state.convId) {
    try {
      const created = await api("/api/conversations", {
        method: "POST",
        body: { title: content.slice(0, 20) || "新会话" },
      });
      addSessionTab(created);  // 首条消息时自动补一个“会话N”标签
      loadFiles();  // 文件列表切换为该会话（新会话为空）
    } catch (err) { return; }
  }

  state.busy = true;
  $("chat-send").disabled = true;
  // 需求确认信号：用户回复“是/可以/开始…”这类明确同意的短语 → 回复到达后弹出需求确认框
  const confirmWord = /^\s*(是|是的|好的?|可以|确认|确认开始|开始|开始吧|开始处理|可以开始|直接开始|没问题|行)[!！。.~～\s]*$/.test(content);
  const wasVoice = voice.pendingSend;  // 本条是否语音识别来的（传给后端做同音字纠正引导）
  voice.pendingSend = false;
  const thinking = addBubble("assistant", "思考中…");
  thinking.classList.add("thinking");
  const bub = thinking.querySelector(".bubble");
  let streamText = "";
  let gotDelta = false;
  try {
    const data = await postChatStream(state.convId, content, (d) => {
      streamText += d;
      if (!gotDelta) {
        gotDelta = true;
        thinking.classList.remove("thinking");
      }
      bub.innerHTML = renderMarkdown(stripMarkers(streamText));
      scrollChat();
    }, { voice: wasVoice });
    thinking.remove();
    addBubble("assistant", data.reply);
    if (data.confirm) {
      const card = addConfirmCard(data.confirm);  // AI 判定需求明确 → 弹确认卡
      if (data.auto_process && card) {
        // 深思判定事实清楚 → 自动开始处理（800ms 内仍可点取消）
        card.querySelector(".confirm-title").textContent = "✅ 需求明确，自动开始处理（如需调整请点取消）";
        setTimeout(() => { if (card.isConnected) runProcess(card.querySelector(".confirm-text").value.trim(), card); }, 800);
      }
    }
    else if (confirmWord && uploadedFileIds().length && !document.querySelector(".confirm-card")) {
      // 客户已在聊天里同意（“是”等）→ 弹出确认框继续（AI 没给现成摘要时用聊天原话做需求）
      const instr = fallbackInstruction();
      if (instr) addConfirmCard(instr);
    }
    autoTitleSession(content);  // 首条消息自动生成会话名（标签仍为默认名时）
    speakReply(data.reply);  // 语音播报开着就念回复（内部自判断开关，未接=空函数）
  } catch (err) {
    thinking.remove();
    addBubble("error", "⚠️ " + err.message + (err.detail ? "\n" + tidyDetail(err.detail) : ""));
  } finally {
    state.busy = false;
    $("chat-send").disabled = false;
    $("chat-text").focus();
  }
}

/* ---------- 文件槽位（多文件上传） ---------- */
function fmtSize(n) {
  if (n < 1024) return n + " B";
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
  return (n / 1024 / 1024).toFixed(1) + " MB";
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, c =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

/* ---------- Markdown 轻量渲染（仅助手消息用；先整体转义再拼标签，杜绝注入） ---------- */
function renderMarkdown(src) {
  const fences = [];  // 代码块先抠出占位保护，避免被行级规则拆坏
  let s = escapeHtml(String(src == null ? "" : src));
  s = s.replace(/```[^\n]*\n([\s\S]*?)```/g, (m, code) => {
    fences.push("<pre><code>" + code.replace(/\n+$/, "") + "</code></pre>");
    return "\u0000" + (fences.length - 1) + "\u0000";
  });
  s = s.replace(/`([^`\n]+)`/g, "<code>$1</code>");
  s = s.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");

  const lines = s.split("\n");
  const out = [];
  let ul = false, ol = false;
  let para = [];  // 连续普通行缓冲：单换行=段内换行(<br>)，空行才分段（避免行行都撑大间隔）
  const closePara = () => {
    if (para.length) { out.push("<p>" + para.join("<br>") + "</p>"); para = []; }
  };
  const closeLists = () => {
    if (ul) { out.push("</ul>"); ul = false; }
    if (ol) { out.push("</ol>"); ol = false; }
  };
  const flush = () => { closePara(); closeLists(); };
  const isRow = t => /^\|.*\|$/.test(t);
  const isSep = t => /^\|[\s:|-]+\|$/.test(t);
  const cells = t => t.replace(/^\||\|$/g, "").split("|").map(c => c.trim());

  for (let i = 0; i < lines.length; i++) {
    const t = lines[i].trim();
    if (!t) { flush(); continue; }
    if (/^\u0000\d+\u0000$/.test(t)) { flush(); out.push(t); continue; }
    // 表格：当前行 |…| 且下一行是 |---| 分隔行
    if (isRow(t) && i + 1 < lines.length && isSep(lines[i + 1].trim())) {
      flush();
      const head = cells(t);
      i += 2;
      const rows = [];
      while (i < lines.length && isRow(lines[i].trim())) { rows.push(cells(lines[i].trim())); i++; }
      i--;
      out.push('<table><thead><tr>' + head.map(c => "<th>" + c + "</th>").join("") +
        "</tr></thead><tbody>" +
        rows.map(r => "<tr>" + r.map(c => "<td>" + c + "</td>").join("") + "</tr>").join("") +
        "</tbody></table>");
      continue;
    }
    const h = t.match(/^(#{1,6})\s+(.*)$/);
    if (h) { flush(); out.push(h[1].length <= 2 ? "<h4>" + h[2] + "</h4>" : "<h5>" + h[2] + "</h5>"); continue; }
    if (/^[-*+]\s+/.test(t)) {
      closePara();
      if (ol) { out.push("</ol>"); ol = false; }
      if (!ul) { out.push("<ul>"); ul = true; }
      out.push("<li>" + t.replace(/^[-*+]\s+/, "") + "</li>");
      continue;
    }
    if (/^\d+[.、)]\s+/.test(t)) {
      closePara();
      if (ul) { out.push("</ul>"); ul = false; }
      if (!ol) { out.push("<ol>"); ol = true; }
      out.push("<li>" + t.replace(/^\d+[.、)]\s+/, "") + "</li>");
      continue;
    }
    closeLists();
    para.push(t);  // 普通行进段缓冲，flush 时合并成一个 <p>
  }
  flush();
  return out.join("\n").replace(/\u0000(\d+)\u0000/g, (m, idx) => fences[+idx] || "");
}

/* 错误详情净化：整段 Traceback 只留最后一行报错，短文本原样（截 600 字） */
function tidyDetail(d) {
  if (d === undefined || d === null || d === "") return "";
  let s = String(d);
  if (s.includes("Traceback (most recent call last)")) {
    const rows = s.split(/\r?\n/).map(x => x.trim()).filter(Boolean);
    s = rows[rows.length - 1] || "程序内部错误";
    return s.length > 300 ? s.slice(0, 300) + "…" : s;
  }
  return s.length > 600 ? s.slice(0, 600) + "…" : s;
}

function addSlot() {
  if (state.slots.length >= 26) {  // 标签到 Z 为止
    toast("最多可添加 26 个文件位置（文件A ~ 文件Z）", true);
    return;
  }
  state.slots.push({ id: ++state.slotSeq, fileId: null, name: "", status: "", error: false });
  renderSlots();
}

function removeSlot(id) {
  state.slots = state.slots.filter(s => s.id !== id);
  if (!state.slots.length) addSlot();  // 至少保留一个位置
  else renderSlots();
}

/* 重建整个槽位列表（切换/新建会话时调用）：槽位只属于当前会话，
   防止文件跨会话串显；descs 为空时补一个空槽位 */
function setSlots(descs) {
  state.slots = (descs || []).map(d => ({
    id: ++state.slotSeq,
    fileId: d.fileId != null ? d.fileId : null,
    name: d.name || "",
    status: d.status || "",
    error: false,
  }));
  if (!state.slots.length) {
    state.slots.push({ id: ++state.slotSeq, fileId: null, name: "", status: "", error: false });
  }
  renderSlots();  // renderSlots 内部会刷新确认条
}

function renderSlots() {
  const box = $("slot-list");
  box.innerHTML = "";
  state.slots.forEach((s, i) => {
    const row = document.createElement("div");
    row.className = "slot-row" + (s.error ? " err" : "");
    row.innerHTML = `
      <div class="slot-head">
        <span class="slot-no">文件 ${String.fromCharCode(65 + i)}</span>
        <button type="button" class="btn sm danger slot-del">移除</button>
      </div>
      <input type="file" accept=".xlsx">
      <div class="slot-status muted">${escapeHtml(s.status)}</div>`;
    row.querySelector(".slot-del").onclick = () => removeSlot(s.id);
    row.querySelector("input").onchange = (e) => uploadSlot(s.id, e.target);
    box.appendChild(row);
  });
  $("btn-add-slot").classList.toggle("hidden", state.slots.length >= 26);
}

async function uploadSlot(id, inputEl) {
  const s = state.slots.find(x => x.id === id);
  const file = inputEl.files && inputEl.files[0];
  if (!s || !file) return;
  s.fileId = null;
  s.name = file.name;
  s.status = "上传中…";
  s.error = false;
  renderSlots();

  // 无会话时上传 → 自动开一个新会话（文件必须有所属会话才能按会话隔离显示）
  try {
    if (!state.convId) await createConversation();
  } catch (err) {
    s.fileId = null;
    s.status = `❌ ${err.message}`;
    s.error = true;
    renderSlots();
    toast(err.message, true);
    return;
  }

  const fd = new FormData();
  fd.append("file", file);
  if (state.convId) fd.append("conv_id", state.convId);  // 归属当前会话
  try {
    const data = await api("/api/files/upload", { method: "POST", body: fd });
    s.fileId = data.file_id;
    s.name = data.original_name;
    s.status = `✅ ${data.original_name}`;
    s.error = false;
    await loadFiles();
  } catch (err) {
    s.fileId = null;
    s.status = `❌ ${err.message}`;
    s.error = true;
    toast(err.message, true);
  }
  renderSlots();
}

function uploadedFileIds() {
  return state.slots.filter(s => s.fileId).map(s => s.fileId);
}

async function loadFiles() {
  try {
    // 会话隔离：只显示当前会话的文件。主视图（无会话）不列任何文件——
    // 曾按“全部”显示导致文件跨会话串显的观感（客户看到别的会话的文件）
    if (!state.convId) {
      const mbox = $("file-list");
      mbox.innerHTML = '<div class="muted">点击上方任一会话，在其中查看该会话的文件</div>';
      return [];
    }
    const url = `/api/files?conv_id=${state.convId}`;
    const data = await api(url);
    const box = $("file-list");
    box.innerHTML = "";
    if (!data.files.length) {
      box.innerHTML = '<div class="muted">暂无文件</div>';
      return data.files;
    }
    data.files.forEach(f => {
      const div = document.createElement("div");
      div.className = "file-item";
      div.innerHTML = `
        <span class="kind ${f.kind}">${f.kind === "input" ? "原始" : "结果"}</span>
        <span class="name" title="${escapeHtml(f.original_name)}">${escapeHtml(f.original_name)}</span>
        <span class="muted">${fmtSize(f.size || 0)}</span>
        <span class="file-actions">
          <button class="btn sm">预览</button>
          <button class="btn sm">下载</button>
          <button class="btn sm danger">删除</button>
        </span>`;
      const [btnPrev, btnDl, btnDel] = div.querySelectorAll(".file-actions button");
      btnPrev.onclick = () => openPreview(f.id, f.original_name);
      btnDl.onclick = () => downloadFile(f.id, f.original_name);
      btnDel.onclick = async () => {
        if (!confirm(`确定删除「${f.original_name}」？`)) return;
        try {
          await api(`/api/files/${f.id}`, { method: "DELETE" });
          await loadFiles();
          toast("已删除");
        } catch (err) { toast(err.message, true); }
      };
      box.appendChild(div);
    });
    return data.files;
  } catch (err) { return []; }  /* toast 已弹 */
}

async function downloadFile(id, name) {
  try {
    const resp = await fetch(`/api/files/${id}/download`);
    if (!resp.ok) {
      let msg = "下载失败";
      try { msg = (await resp.json()).error.message || msg; } catch (e) { /* 忽略 */ }
      toast(msg, true);
      return;
    }
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = name || "result.xlsx";
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 5000);
  } catch (err) {
    toast("下载失败，请重试", true);
  }
}

/* ---------- 文件预览（只读：后端复用确定性读取器，全部行 + 列类型，
   每次 300 行分片渲染、滚动到底自动续，避免大表卡死页面） ---------- */
const PV_CHUNK = 300;
let pvData = null;   // 当前预览数据（后端返回全量）
let pvShown = 0;     // 已渲染行数

function pvMetaText() {
  const d = pvData;
  let meta = d.columns.length
    ? `共 ${d.total_rows} 行 · 已显示 ${pvShown} 行`
    : "（空工作表，无表头与数据）";
  if (d.warnings && d.warnings.length) meta += `\n⚠️ ${d.warnings.join("；")}`;
  return meta;
}

function renderPvChunk() {
  const d = pvData;
  if (!d) return;
  const tbody = document.querySelector("#pv-table tbody");
  if (!tbody) return;
  const end = Math.min(pvShown + PV_CHUNK, d.rows.length);
  const frag = document.createDocumentFragment();
  for (let i = pvShown; i < end; i++) {
    const tr = document.createElement("tr");
    d.rows[i].forEach(v => {
      const td = document.createElement("td");
      const txt = v == null ? "" : String(v);
      td.textContent = txt.length > 80 ? txt.slice(0, 80) + "…" : txt;
      if (txt) td.title = txt;  // 悬停看未截断全文
      tr.appendChild(td);
    });
    frag.appendChild(tr);
  }
  tbody.appendChild(frag);
  pvShown = end;
  $("pv-meta").textContent = pvMetaText();
}

async function openPreview(fileId, name) {
  const mask = $("preview-modal");
  $("pv-title").textContent = `预览：${name}`;
  $("pv-tabs").innerHTML = "";
  $("pv-tabs").classList.add("hidden");
  $("pv-meta").textContent = "加载中…";
  $("pv-table").innerHTML = "";
  mask.classList.remove("hidden");
  $("pv-close").onclick = () => mask.classList.add("hidden");
  // 滚动到底 → 续渲染下一片（on* 赋值天然不重复绑定）
  const sc = $("pv-scroll");
  sc.onscroll = () => {
    if (!pvData || pvShown >= pvData.rows.length) return;
    if (sc.scrollTop + sc.clientHeight >= sc.scrollHeight - 80) renderPvChunk();
  };
  await loadPreview(fileId, null, name);
}

async function loadPreview(fileId, sheet, name) {
  try {
    const q = sheet ? `?sheet=${encodeURIComponent(sheet)}` : "";
    const d = await api(`/api/files/${fileId}/preview${q}`);
    pvData = d;
    pvShown = 0;

    // sheet 切换标签（多于 1 个 sheet 才显示）
    const tabs = $("pv-tabs");
    tabs.innerHTML = "";
    tabs.classList.toggle("hidden", d.sheets.length <= 1);
    d.sheets.forEach(s => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "pv-tab" + (s === d.sheet ? " on" : "");
      b.textContent = s;
      b.onclick = () => loadPreview(fileId, s, name);
      tabs.appendChild(b);
    });

    // 表头（列名 + 列类型小字）
    const t = $("pv-table");
    t.innerHTML = "";
    const thead = document.createElement("thead");
    const htr = document.createElement("tr");
    d.columns.forEach(c => {
      const th = document.createElement("th");
      th.textContent = c.name;
      const it = document.createElement("i");
      it.textContent = c.dtype;
      th.appendChild(it);
      htr.appendChild(th);
    });
    thead.appendChild(htr);
    const tbody = document.createElement("tbody");
    t.appendChild(thead);
    t.appendChild(tbody);

    renderPvChunk();  // 首片
    // 内容不足一屏时直接补满，避免矮表还要手动滚
    const sc = $("pv-scroll");
    while (pvShown < d.rows.length && sc.scrollHeight <= sc.clientHeight + 80) {
      renderPvChunk();
    }
    $("pv-meta").textContent = pvMetaText();
  } catch (err) {
    pvData = null;
    $("pv-meta").textContent = `预览失败：${err.message}`;
  }
}

/* ---------- 需求确认 + 处理（全程在聊天里完成） ---------- */
// 需求确认框（唯一确认入口）：与聊天输入框同宽、按钮在框内右下角（像发送键）。
// 取消 = 整个框消失，回到聊天继续聊；聊到客户确认需求（AI 再给确认 / 客户回复“是”）再弹出来。
function addConfirmCard(summary) {
  try {
    const box = $("chat-messages");
    box.querySelectorAll(".msg.confirm-wrap").forEach(w => w.remove());  // 只保留最新一张
    const wrap = document.createElement("div");
    wrap.className = "msg assistant confirm-wrap";
    const card = document.createElement("div");
    card.className = "confirm-card";
    card.innerHTML = `
      <div class="confirm-title">📋 请确认处理需求</div>
      <textarea class="confirm-text" rows="4"></textarea>
      <div class="confirm-actions">
        <button type="button" class="btn ghost">取消</button>
        <button type="button" class="btn primary">确认开始处理</button>
      </div>`;
    card.querySelector(".confirm-text").value = summary || "";
    // 绑定「出卡时的会话」：自动开跑有 800ms 延迟，期间客户切会话也不能把任务写到别的会话
    card.dataset.convId = state.convId ? String(state.convId) : "";
    const [btnCancel, btnOk] = card.querySelectorAll("button");
    btnOk.onclick = () => runProcess(card.querySelector(".confirm-text").value.trim(), card);
    btnCancel.onclick = () => wrap.remove();  // 取消 → 框消失，继续在聊天框聊，直到再次确认需求
    wrap.appendChild(card);
    box.appendChild(wrap);
    scrollChat();
    return card;
  } catch (e) {  // 兜底：卡片渲染失败不阻断聊天
    if (summary) addBubble("assistant", "需求摘要：" + summary + "（确认组件异常，请稍后重发确认消息）");
    return null;
  }
}

// 结果卡：摘要 + 下载按钮（生成的计算代码不展示给客户）
function addResultBubble(summary, outputs) {
  try {
    const box = $("chat-messages");
    const wrap = document.createElement("div");
    wrap.className = "msg assistant";
    const card = document.createElement("div");
    card.className = "result-card";
    const s = document.createElement("div");
    s.className = "result-summary";
    s.textContent = "✅ " + (summary || "结果文件已生成")
      + (outputs.length > 1 ? `（${outputs.length} 个结果文件）` : "");
    card.appendChild(s);
    outputs.forEach(o => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn primary";
      btn.textContent = `下载 ${o.name}`;
      btn.onclick = () => downloadFile(o.file_id, o.name);
      card.appendChild(btn);
    });
    wrap.appendChild(card);
    box.appendChild(wrap);
    scrollChat();
  } catch (e) { toast("结果展示异常，可在左侧「我的文件」中下载", true); }
}

/* 处理完成后以服务端为准刷新聊天与文件列表。
   场景：长请求/轮询正好赶上服务重启（网关 502），前端拿不到完成状态，
   本地也没渲染结果——这里直接拉一次消息和文件，保证结果一定出现在当前会话。 */
async function syncAfterProcess(convId) {
  if (!convId || Number(state.convId) !== Number(convId)) return;
  try {
    const data = await api(`/api/conversations/${convId}/messages`);
    const box = $("chat-messages");
    box.innerHTML = "";
    (data.messages || []).forEach(m => addBubble(m.role, m.content));
    const last = (data.messages || [])[data.messages.length - 1];
    if (last && last.confirm) addConfirmCard(last.confirm);
    scrollChat();
  } catch (e) { /* 服务暂不可用：保留本地结果卡，下次切会话会补上 */ }
  try { await loadFiles(); } catch (e) { /* 同上：文件列表下次刷新 */ }
}

/* 处理进度气泡：阶段文字 + 进度条 + 百分比，每秒平滑推进。
   后端阶段目标只在阶段切换时更新（勘察/计算/校验/对账），本地在目标下缓慢爬升，
   保证客户始终看到「还在动」，不会停在某个数字上像卡死。 */
function addProgressBubble() {
  const box = $("chat-messages");
  const div = document.createElement("div");
  div.className = "msg assistant";
  const bub = document.createElement("div");
  bub.className = "bubble progress-bubble";
  bub.innerHTML = '<div class="prog-text"></div>'
    + '<div class="prog-track"><div class="prog-bar"></div></div>';
  div.appendChild(bub);
  box.appendChild(div);
  scrollChat();
  const txt = bub.querySelector(".prog-text");
  const bar = bub.querySelector(".prog-bar");
  let shown = 3, target = 5, stage = "正在准备";
  const paint = () => {
    txt.textContent = `${stage}……已进行 ${Math.max(1, Math.floor(shown))}%`;
    bar.style.width = shown.toFixed(1) + "%";
  };
  paint();
  const timer = setInterval(() => {
    if (shown < target - 12) shown = target - 12;              // 阶段跳变：快速追到目标附近
    else if (shown < target) shown = Math.min(target, shown + 1.2);
    else if (shown < 97) shown = Math.min(97, shown + 0.35);   // 阶段内缓慢爬，始终在动
    paint();
  }, 1000);
  return {
    set(pct, s) {
      if (s) stage = s;
      if (typeof pct === "number" && pct > target) target = Math.min(99, pct);
      paint();
    },
    done() { clearInterval(timer); shown = 100; paint(); },
    remove() { clearInterval(timer); div.remove(); },
  };
}

/* 轮询任务状态：页面等待被网关掐断、或客户切走再回来，任务跑完也能自动把结果推出来。
   返回停止函数。 */
function watchJob(convId, onUpdate, onDone, onFail) {
  let stopped = false;
  let timer = null;
  const tick = async () => {
    if (stopped) return;
    try {
      const data = await api(`/api/job/${convId}`);
      const job = data.job;
      if (!job) return;
      if (job.status === "running") {
        onUpdate(job.progress ? job.progress.pct : null,
                 job.progress ? job.progress.stage : null);
      } else {
        stopped = true;
        clearInterval(timer);
        if (job.status === "done") onDone(job);
        else onFail(job);
      }
    } catch (e) { /* 网络抖动忽略，下一轮再试 */ }
  };
  timer = setInterval(tick, 2500);
  return () => { stopped = true; clearInterval(timer); };
}

// 兜底需求文本：聊天里用户说过的原话拼接（file/mock 模式没有 AI 摘要时用）
function fallbackInstruction() {
  const els = document.querySelectorAll("#chat-messages .msg.user .bubble");
  const parts = [];
  els.forEach(e => { const t = (e.textContent || "").trim(); if (t) parts.push(t); });
  let s = parts.join("\n");
  if (s.length > 2000) s = s.slice(-2000);
  return s.trim();
}

async function runProcess(instruction, card) {
  const fileIds = uploadedFileIds();
  // r49：AI 确认卡（card）允许空文件发起——无中生有建文件/自动挂载目标文件由后端处理；
  // 无确认卡的旧路径仍要求先传文件（防御，正常到不了）
  if (!fileIds.length && !card) { toast("请先在左侧上传至少一个文件", true); return; }
  if (!instruction) { toast("请先在聊天中描述你的处理需求", true); return; }
  if (state.busy) return;

  if (card) card.querySelectorAll("button").forEach(b => { b.disabled = true; });
  state.busy = true;
  $("chat-send").disabled = true;
  const prog = addProgressBubble();

  // 会话归属以「出卡时绑定的会话」为准（而不是运行时读 state.convId）：
  // 自动开跑有延迟，期间客户切了会话，也绝不把任务和结果写到别的会话
  // （线上实锤：新会话出卡后切回旧会话，任务/结果全落到旧会话，客户在新会话看不到）
  let targetConv = (card && card.dataset && card.dataset.convId)
    ? Number(card.dataset.convId) : (state.convId || 0);
  // 无会话时先建会话（结果摘要需要落到会话历史）
  if (!targetConv) {
    try {
      const created = await api("/api/conversations", {
        method: "POST",
        body: { title: instruction.slice(0, 20) || "文件处理" },
      });
      addSessionTab(created);
      targetConv = created.id;
      loadFiles();  // 文件列表切换为该会话
    } catch (err) {
      prog.remove();
      addBubble("error", "⚠️ " + err.message);
      if (card) card.querySelectorAll("button").forEach(b => { b.disabled = false; });
      state.busy = false;
      $("chat-send").disabled = false;
      return;
    }
  }

  // 进度轮询（与主请求并行）：主请求被网关 504 掐断时后台仍在跑，轮询到 done 会自动出结果，
  // 不再要求客户切会话再切回来才看到完成。
  let settled = false;
  let stopWatch = null;
  const finishFromJob = (job) => {
    if (settled) return;
    settled = true;
    prog.done();
    setTimeout(() => prog.remove(), 900);
    const sameConv = (Number(state.convId) || 0) === Number(targetConv);
    const summary = job.summary || "处理完成";
    const outputs = job.outputs || [];
    if (sameConv) {
      // 切回历史里已显示过同一条摘要时不重复出文字卡，只补下载按钮
      const dup = [...document.querySelectorAll("#chat-messages .msg.assistant .bubble")]
        .some(b => (b.textContent || "").includes(summary.slice(0, 20)));
      if (dup) { if (outputs.length) addResultBubble("", outputs); }
      else addResultBubble(summary, outputs);
      syncAfterProcess(targetConv);  // 再以服务端为准刷新，防止轮询期间服务重启导致漏显示
      loadFiles();
    }
    toast(sameConv ? "处理完成" : "处理完成，结果在原来的会话里");
    if (card) card.querySelectorAll("button").forEach(b => { b.disabled = false; });
  };
  const failFromJob = (job) => {
    if (settled) return;
    settled = true;
    prog.remove();
    addBubble("error", "⚠️ " + (job.error || "处理失败，请重试"));
    toast("处理失败", true);
    if (card) card.querySelectorAll("button").forEach(b => { b.disabled = false; });
  };
  stopWatch = watchJob(targetConv,
    (pct, stage) => { if (pct != null) prog.set(pct, stage); },
    finishFromJob, failFromJob);

  try {
    const body = { file_ids: fileIds, instruction, conversation_id: targetConv };
    const data = await api("/api/process", { method: "POST", body });
    if (settled) return;  // 轮询已先一步展示结果（正常不会发生，防重复出卡）
    settled = true;
    if (stopWatch) stopWatch();
    const outputs = (data.outputs && data.outputs.length)
      ? data.outputs
      : [{ file_id: data.output_file_id, name: data.output_name }];
    prog.remove();
    addResultBubble(data.summary, outputs);  // 聊天内出结果卡（摘要已由服务端入库，不整页刷新以免丢卡）
    if (card) {
      const acts = card.querySelector(".confirm-actions");
      if (acts) {
        acts.innerHTML = "";
        const note = document.createElement("span");
        note.className = "muted";
        note.textContent = "✅ 已按该需求完成处理";
        acts.appendChild(note);
      }
    }
    syncAfterProcess(targetConv);  // 以服务端为准再刷一次：结果消息/文件一定可见
    await loadFiles();
    if (state.convId && Number(state.convId) !== Number(targetConv)) {
      toast("处理完成，结果在原来的会话里");
    } else {
      toast("处理完成");
    }
  } catch (err) {
    // 页面等待超时 / 服务重启（网关 5xx）/ 网络闪断都不代表任务失败：后端同步任务在线程池里
    // 会继续跑完并落库。进度气泡保留、轮询继续，跑完自动出结果（不再要求客户切会话刷新）。
    if (err.code ? /50[0-9]|timeout|超时/i.test(String(err.message || ""))
                 : true) {
      prog.set(null, "后台仍在处理");
      toast("页面等待超时，但后台仍在处理，完成后结果会自动出现");
    } else {
      settled = true;
      if (stopWatch) stopWatch();
      prog.remove();
      addBubble("error", "⚠️ " + err.message + (err.detail ? "\n" + tidyDetail(err.detail) : ""));
      toast(err.message, true);
      if (card) card.querySelectorAll("button").forEach(b => { b.disabled = false; });  // 失败可原卡重试
    }
  } finally {
    state.busy = false;
    $("chat-send").disabled = false;
  }
}

async function refreshConversation() {
  if (!state.convId) return;
  try {
    const data = await api(`/api/conversations/${state.convId}/messages`);
    const box = $("chat-messages");
    box.innerHTML = "";
    data.messages.forEach(m => addBubble(m.role, m.content));
    const lastMsg = data.messages[data.messages.length - 1];
    if (lastMsg && lastMsg.confirm) addConfirmCard(lastMsg.confirm);  // r48：同 openConversation
    scrollChat();
    checkJobStatus();
  } catch (e) { /* 兜底：刷新失败不影响处理结果展示 */ }
}

/* 会话最近一次处理任务状态：running → 提示可以关页面；interrupted → 提示重来。
   done 不额外提示（结果摘要已作为 assistant 消息落库，刷新历史就能看到）。 */
async function checkJobStatus() {
  if (!state.convId) return;
  try {
    const data = await api(`/api/job/${state.convId}`);
    const job = data.job;
    if (!job || document.querySelector(".job-bubble")) return;
    if (job.status === "running") {
      const mins = Math.max(1, Math.round(job.minutes || 0));
      const b = addBubble("assistant", `⏳ 正在处理中（已 ${mins} 分钟）——可以先关掉页面去忙，`
        + "完成后回到这个会话就能看到结果。");
      if (b) b.classList.add("job-bubble");
    } else if (job.status === "interrupted") {
      const b = addBubble("error", "⚠️ 上次处理中断了（服务重启或等待超时），结果没出来。"
        + "请重新点一次开始处理。");
      if (b) b.classList.add("job-bubble");
    }
  } catch (e) { /* 状态查询失败不影响正常聊天 */ }
}

/* ---------- 使用记录（按天） ---------- */
function renderDay(day, isFirst) {
  const det = document.createElement("details");
  det.className = "record-day";
  det.open = isFirst;

  const sum = document.createElement("summary");
  const nMsg = day.conversations.reduce((n, c) => n + c.messages.length, 0);
  sum.innerHTML = `<b>${escapeHtml(day.date)}</b>
    <span class="muted">· ${day.conversations.length} 个会话 / ${nMsg} 条消息 · ${day.files.length} 个文件</span>`;
  det.appendChild(sum);

  const body = document.createElement("div");
  body.className = "record-body";

  day.conversations.forEach(c => {
    const block = document.createElement("div");
    block.className = "record-conv";
    const h = document.createElement("div");
    h.className = "record-conv-title";
    h.textContent = `💬 ${c.title}（${c.created_at}）`;
    block.appendChild(h);
    if (!c.messages.length) {
      const p = document.createElement("div");
      p.className = "muted";
      p.textContent = "（无消息）";
      block.appendChild(p);
    }
    c.messages.forEach(m => {
      const line = document.createElement("div");
      line.className = "record-msg " + (m.role === "user" ? "user" : "assistant");
      const who = m.role === "user" ? "我" : m.role === "error" ? "错误" : "AI";
      line.innerHTML = `<span class="who">${who}</span><span class="txt">${escapeHtml(m.content)}</span>`;
      if (m.file_id) {
        const btn = document.createElement("button");
        btn.className = "btn sm";
        btn.textContent = "下载附件";
        btn.onclick = () => downloadFile(m.file_id, "file.xlsx");
        line.appendChild(btn);
      }
      block.appendChild(line);
    });
    body.appendChild(block);
  });

  if (day.files.length) {
    const h = document.createElement("div");
    h.className = "record-conv-title";
    h.textContent = "📁 当天文件";
    body.appendChild(h);
    day.files.forEach(f => {
      const line = document.createElement("div");
      line.className = "record-file";
      line.innerHTML = `
        <span class="kind ${f.kind}">${f.kind === "input" ? "输入" : "输出"}</span>
        <span class="name">${escapeHtml(f.name)}</span>
        <span class="muted">${fmtSize(f.size || 0)} · ${f.created_at}</span>`;
      const btn = document.createElement("button");
      btn.className = "btn sm";
      btn.textContent = "下载";
      btn.onclick = () => downloadFile(f.id, f.name);
      line.appendChild(btn);
      body.appendChild(line);
    });
  }

  det.appendChild(body);
  return det;
}

/* 已关闭的会话：关闭只是收起（closed=1），消息和文件都还在。
   误点 × 后可在这里一键恢复，恢复后标签和左侧会话栏立即回来。 */
async function loadClosedConvs() {
  const box = $("closed-convs");
  if (!box) return;
  try {
    const data = await api("/api/conversations/closed");
    const list = data.conversations || [];
    box.innerHTML = "";
    if (!list.length) {
      box.innerHTML = '<div class="muted">没有已关闭的会话</div>';
      return;
    }
    list.forEach(c => {
      const row = document.createElement("div");
      row.className = "closed-row";
      const name = document.createElement("span");
      name.className = "closed-name";
      name.textContent = c.title || ("会话" + c.id);
      const meta = document.createElement("span");
      meta.className = "muted closed-meta";
      meta.textContent = (c.msgs || 0) + " 条消息";
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn sm";
      btn.textContent = "恢复";
      btn.onclick = async () => {
        btn.disabled = true;
        try {
          await api(`/api/conversations/${c.id}/reopen`, { method: "POST" });
          toast("已恢复会话：" + name.textContent);
          await restoreSessionTabs();   // 重新拉回顶部标签与左侧会话栏
          switchView("usage");          // 恢复后留在当前页
          await loadClosedConvs();
        } catch (err) {
          toast("恢复失败：" + err.message, true);
          btn.disabled = false;
        }
      };
      row.appendChild(name);
      row.appendChild(meta);
      row.appendChild(btn);
      box.appendChild(row);
    });
  } catch (e) {
    box.innerHTML = '<div class="muted">加载失败，请稍后重试</div>';
  }
}

async function loadRecords() {
  const box = $("records-days");
  box.innerHTML = '<div class="muted">加载中…</div>';
  try {
    const data = await api("/api/records");
    box.innerHTML = "";
    if (!data.days.length) {
      box.innerHTML = '<div class="muted">暂无记录</div>';
      return;
    }
    data.days.forEach((d, i) => box.appendChild(renderDay(d, i === 0)));
  } catch (err) {
    box.innerHTML = `<div class="muted">加载失败：${escapeHtml(err.message)}</div>`;
  }
}

/* ---------- 管理后台（仅管理员可见）：统一 API 配置卡 ---------- */
async function loadAdminLLM() {
  const box = $("admin-llm");
  if (!box) return;
  box.innerHTML = '<div class="muted">加载中…</div>';
  try {
    const data = await api("/api/admin/llm");
    const c = data.config || {};
    box.innerHTML = "";
    const form = document.createElement("div");
    form.className = "llm-form";
    form.innerHTML = `
      <label class="llm-field">接口地址
        <input id="llm-base" type="text" placeholder="https://api.example.com/v1"
               value="${escapeHtml(c.api_base_url || "")}"></label>
      <label class="llm-field">模型名
        <input id="llm-model" type="text" placeholder="模型名称"
               value="${escapeHtml(c.model_name || "")}"></label>
      <label class="llm-field">API Key
        <span class="key-wrap">
          <input id="llm-key" type="password"
                 placeholder="${c.api_key_set ? "已配置（留空保持不变）" : "sk-…"}"
                 value="${escapeHtml(c.api_key || "")}">
          <button type="button" class="eye-btn" id="llm-key-eye" title="显示 Key">👁</button>
        </span></label>
      <button class="btn" id="llm-save" type="button">保存</button>`;
    box.appendChild(form);
    bindEye($("llm-key-eye"), $("llm-key"));

    const status = document.createElement("div");
    status.className = "muted";
    if (data.mode !== "api") {
      status.textContent = `当前运行模式为 ${data.mode}（离线演示，不调用公网 API），无需配置即可体验。`;
    } else if (data.configured) {
      status.textContent = `已生效（来源：${data.source === "settings" ? "后台配置" : "config.yaml"}）——「统一API」客户可用。`;
    } else {
      status.textContent = "尚未配置：API 地址 / 模型名 / Key 三者填齐后，「统一API」客户才能使用。";
      status.classList.add("admin-warn");
    }
    box.appendChild(status);

    const origKey = c.api_key || "";  // 明文原值：未改动不回传，保持后端“掩码=不改/留空=清空”语义
    $("llm-save").onclick = async () => {
      try {
        const body = {
          api_base_url: $("llm-base").value.trim(),
          model_name: $("llm-model").value.trim(),
        };
        const kv = $("llm-key").value.trim();
        if (kv !== origKey) body.api_key = kv;  // 改了才传（含显式清空）
        const r = await api("/api/admin/llm", { method: "PUT", body });
        toast(r.configured ? "统一 API 配置已保存" : "已保存，但三件套未填齐，暂不生效");
        loadAdminLLM();
      } catch (err) { toast(err.message, true); }
    };
  } catch (err) {
    box.innerHTML = `<div class="muted">加载失败：${escapeHtml(err.message)}</div>`;
  }
}

/* ---------- 管理后台：注册设置（自由/邀请码/关闭 + 邀请码管理） ---------- */
async function loadAdminRegister() {
  const box = $("admin-register");
  if (!box) return;
  box.innerHTML = '<div class="muted">加载中…</div>';
  try {
    const data = await api("/api/admin/register");
    box.innerHTML = "";
    const form = document.createElement("div");
    form.className = "llm-form";
    form.innerHTML = `
      <label class="llm-field">注册方式
        <select id="reg-mode">
          <option value="open">自由注册（任何人可注册）</option>
          <option value="invite">邀请码注册（需要邀请码才能注册）</option>
          <option value="closed">关闭注册（仅管理员建号）</option>
        </select></label>
      <label class="llm-field" id="reg-code-field">邀请码
        <span class="key-wrap">
          <input id="reg-code" type="text" placeholder="启用邀请码注册时必填"
                 value="${escapeHtml(data.invite_code || "")}">
          <button type="button" class="eye-btn" id="reg-gen" title="随机生成邀请码">🎲</button>
        </span></label>
      <button class="btn" id="reg-save" type="button">保存</button>`;
    box.appendChild(form);

    const modeSel = $("reg-mode");
    const codeField = $("reg-code-field");
    const syncField = () => codeField.classList.toggle("hidden", modeSel.value !== "invite");
    modeSel.value = ["open", "invite", "closed"].includes(data.register_mode)
      ? data.register_mode : "open";
    syncField();
    modeSel.onchange = syncField;

    $("reg-gen").onclick = () => {
      // 6 位易口述字母数字码（去易混淆的 0/O/1/I）
      const chars = "abcdefghjkmnpqrstuvwxyz23456789";
      let s = "";
      for (let i = 0; i < 6; i++) s += chars[Math.floor(Math.random() * chars.length)];
      $("reg-code").value = s;
    };

    $("reg-save").onclick = async () => {
      try {
        await api("/api/admin/register", {
          method: "PUT",
          body: {
            register_mode: modeSel.value,
            invite_code: $("reg-code").value.trim(),
          },
        });
        toast("注册设置已保存，立即生效");
        loadAdminRegister();
      } catch (err) { toast(err.message, true); }
    };

    const note = document.createElement("div");
    note.className = "muted";
    note.textContent = data.source === "settings"
      ? "当前生效来源：后台配置（覆盖 config.yaml）。"
      : "当前生效来源：config.yaml。保存后以后台配置为准。";
    box.appendChild(note);
  } catch (err) {
    box.innerHTML = `<div class="muted">加载失败：${escapeHtml(err.message)}</div>`;
  }
}

/* ---------- 管理后台：数据备份（整站迁移包 / 客户数据包） ---------- */
function fmtSize(n) {
  if (n < 1024) return n + " B";
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
  return (n / 1024 / 1024).toFixed(1) + " MB";
}

async function loadAdminBackup() {
  const box = $("admin-backup");
  if (!box) return;
  try {
    const data = await api("/api/admin/backups");
    const items = data.backups || [];
    box.innerHTML = "";

    const actions = document.createElement("div");
    actions.className = "backup-actions";
    const mkBtn = (label, scope, title) => {
      const b = document.createElement("button");
      b.className = "btn primary";
      b.type = "button";
      b.textContent = label;
      b.title = title;
      b.onclick = async () => {
        if (b.disabled) return;  // 防连点
        const yes = await confirmModal(
          scope === "site" ? "备份整个网站" : "备份客户数据",
          scope === "site"
            ? "将打包全部代码、配置（含 API Key）、数据库与客户文件，生成 site_xxx.zip，"
              + "下载后解压到新服务器即可部署。确定备份？"
            : "只打包客户的聊天记录与上传/输出文件（不含代码与配置），"
              + "生成 data_xxx.zip。确定备份？");
        if (!yes) return;
        b.disabled = true;
        b.textContent = "备份中…";
        try {
          const r = await api("/api/admin/backup", { method: "POST", body: { scope } });
          toast(`备份完成：${r.name}（${fmtSize(r.size)}），请在下方列表下载`);
        } catch (err) { toast(err.message, true); }
        b.disabled = false;
        b.textContent = label;
        loadAdminBackup();
      };
      return b;
    };
    actions.appendChild(mkBtn("备份整个网站", "site", "代码+配置+数据库+客户文件，用于迁移部署"));
    actions.appendChild(mkBtn("备份客户数据", "data", "只含聊天记录与客户文件"));
    box.appendChild(actions);

    if (!items.length) {
      const empty = document.createElement("div");
      empty.className = "muted";
      empty.textContent = "暂无备份，点上方按钮创建。";
      box.appendChild(empty);
      return;
    }
    const list = document.createElement("div");
    list.className = "backup-list";
    items.forEach(it => {
      const row = document.createElement("div");
      row.className = "file-item";
      const kind = document.createElement("span");
      kind.className = "kind" + (it.name.startsWith("site_") ? " output" : "");
      kind.textContent = it.kind;
      const name = document.createElement("span");
      name.className = "name";
      name.textContent = it.name;
      name.title = it.name;
      const meta = document.createElement("span");
      meta.className = "muted";
      meta.style.flexShrink = "0";
      meta.textContent = `${fmtSize(it.size)} · ${it.mtime}`;
      const dl = document.createElement("a");
      dl.className = "btn sm";
      dl.textContent = "下载";
      dl.href = `/api/admin/backup/download?name=${encodeURIComponent(it.name)}`;
      row.appendChild(kind);
      row.appendChild(name);
      row.appendChild(meta);
      row.appendChild(dl);
      list.appendChild(row);
    });
    box.appendChild(list);
  } catch (err) {
    box.innerHTML = `<div class="muted">加载失败：${escapeHtml(err.message)}</div>`;
  }
}

/* ---------- 管理后台（仅管理员可见）：用户列表 + AI开通/停用/重置密码/角色/删除 ---------- */
const LLM_MODE_LABEL = { none: "未开通", global: "统一API", custom: "单独API" };

async function setAdminUserLLM(u, mode, sel) {
  if (mode === "custom") {
    // 单独 API：弹窗输入（一个框填三件套），取消则恢复原选项
    openUserLLMModal(u);
    return;
  }
  if (sel && sel.disabled) return;  // 防连点：上一次操作还在进行中
  if (mode !== "none") {
    // 自绘确认弹窗（不阻塞主线程，避免原生 confirm 卡死页面/F5）
    const yes = await confirmModal(
      `开通「${LLM_MODE_LABEL[mode]}」`,
      `确定把「${u.username}」开通为「${LLM_MODE_LABEL[mode]}」？开通后即可使用 AI 功能。`);
    if (!yes) { loadAdminUsers(); return; }  // 取消 → 恢复列表原选项
  }
  if (sel) sel.disabled = true;  // 提交期间锁住，防重复请求
  try {
    await api(`/api/admin/users/${u.id}/llm`, { method: "POST", body: { mode } });
    toast(mode === "none" ? `已关闭「${u.username}」的 AI` : `「${u.username}」已开通「${LLM_MODE_LABEL[mode]}」`);
  } catch (err) { toast(err.message, true); }
  loadAdminUsers();
}

/* 密钥「眼睛」：点击在 明文/密文 间切换 */
function bindEye(btn, input) {
  if (!btn || !input) return;
  btn.onclick = () => {
    const show = input.type === "password";
    input.type = show ? "text" : "password";
    btn.textContent = show ? "🙈" : "👁";
    btn.title = show ? "隐藏 Key" : "显示 Key";
  };
}

/* 通用自绘确认弹窗：Promise 化，替代原生 confirm（原生模态阻塞主线程，
   阻塞期间 F5 刷新无效、页面像“卡死/乱码”）。元素缺失时兜底用原生 confirm。 */
function confirmModal(title, text) {
  return new Promise(resolve => {
    const mask = $("confirm-modal");
    if (!mask) { resolve(window.confirm(text)); return; }
    $("cfm-title").textContent = title;
    $("cfm-text").textContent = text;
    mask.classList.remove("hidden");
    const done = v => {
      mask.classList.add("hidden");
      $("cfm-ok").onclick = null;
      $("cfm-cancel").onclick = null;
      resolve(v);
    };
    $("cfm-ok").onclick = () => done(true);
    $("cfm-cancel").onclick = () => done(false);
  });
}

/* 单独 API 配置弹窗：回显现有配置便于维护修改。
   base/model 留空 = 回落统一配置；Key 必填（已有配置时留空 = 保持原 Key 不变） */
function openUserLLMModal(u) {
  const mask = $("llm-modal");
  if (!mask) return;
  const cfg = u.custom_cfg || {};
  const editing = !!u.custom_set;  // 已有配置 = 维护模式
  $("llm-modal-title").textContent = editing
    ? `修改「${u.username}」的单独 API`
    : `为「${u.username}」配置单独 API`;
  $("llm-modal-hint").textContent = editing
    ? "已回显现有配置，直接改后保存即可。接口地址/模型名留空 = 回落统一配置；API Key 留空 = 保持原 Key。"
    : "接口地址与模型名留空 = 使用统一 API 配置；API Key 必填。";
  $("mllm-base").value = cfg.api_base_url || "";
  $("mllm-model").value = cfg.model_name || "";
  $("mllm-key").value = cfg.api_key || "";
  $("mllm-key").type = "password";  // 每次打开默认密文
  const eye = $("mllm-key-eye");
  if (eye) { eye.textContent = "👁"; eye.title = "显示 Key"; }
  bindEye(eye, $("mllm-key"));
  const save = $("mllm-save");
  save.disabled = false;
  save.textContent = editing ? "保存" : "开通";
  mask.classList.remove("hidden");

  const close = () => { mask.classList.add("hidden"); loadAdminUsers(); };
  $("mllm-cancel").onclick = close;  // 取消 → 恢复列表原选项
  save.onclick = async () => {
    const key = $("mllm-key").value.trim();
    if (!key && !editing) { toast("单独 API 必须填写 Key 才算开通", true); return; }
    save.disabled = true;  // 防连点重复提交
    try {
      const config = {
        api_base_url: $("mllm-base").value.trim(),
        model_name: $("mllm-model").value.trim(),
      };
      if (key) config.api_key = key;  // 留空不传 → 后端合并时保留原 Key
      await api(`/api/admin/users/${u.id}/llm`, {
        method: "POST",
        body: { mode: "custom", config },
      });
      toast(editing ? `「${u.username}」的单独 API 配置已保存` : `「${u.username}」已开通单独 API`);
      mask.classList.add("hidden");
      loadAdminUsers();
    } catch (err) {
      toast(err.message, true);
      save.disabled = false;  // 失败可改后重试
    }
  };
}

/* 重置客户密码弹窗：手动输入或随机生成，保存成功后弹窗切换为结果页，
   明确回显「重置成了什么」，管理员照着复制发给客户。 */
function openResetPwdModal(u) {
  const mask = $("reset-modal");
  if (!mask) return;
  $("reset-title").textContent = `重置「${u.username}」的密码`;
  $("reset-new").value = "";
  $("reset-form").classList.remove("hidden");
  $("reset-done").classList.add("hidden");
  const save = $("reset-save");
  save.disabled = false;
  mask.classList.remove("hidden");

  $("reset-cancel").onclick = () => mask.classList.add("hidden");
  $("reset-gen").onclick = () => { $("reset-new").value = genPassword(); };
  $("reset-close").onclick = () => mask.classList.add("hidden");
  save.onclick = async () => {
    const pwd = $("reset-new").value.trim();
    if (pwd.length < 6) { toast("新密码至少 6 位", true); return; }
    save.disabled = true;  // 防连点
    try {
      await api(`/api/admin/users/${u.id}/password`, { method: "POST", body: { password: pwd } });
      $("reset-pwd-text").textContent = pwd;
      $("reset-form").classList.add("hidden");
      $("reset-done").classList.remove("hidden");  // 结果回显：密码已重置成什么
    } catch (err) { toast(err.message, true); save.disabled = false; }
  };
}

/* 随机密码：10 位，去掉易混淆的 0/O/1/l/I，用 crypto 安全随机 */
function genPassword() {
  const chars = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789";
  const buf = new Uint32Array(10);
  crypto.getRandomValues(buf);
  let s = "";
  for (let i = 0; i < 10; i++) s += chars[buf[i] % chars.length];
  return s;
}

async function loadAdminUsers() {
  const box = $("admin-users");
  if (!box) return;
  box.innerHTML = '<div class="muted">加载中…</div>';
  try {
    const data = await api("/api/admin/users");
    const rows = data.users || [];
    const fmtTok = n => Number(n || 0).toLocaleString("en-US");
    box.innerHTML = "";
    if (!rows.length) { box.innerHTML = '<div class="muted">暂无用户</div>'; return; }

    const table = document.createElement("table");
    table.className = "admin-table";
    table.innerHTML = `<thead><tr>
      <th>用户名</th><th>角色</th><th>AI开通</th><th>TOKEN用量/限额</th><th>状态</th><th>会话/消息/文件</th>
      <th>注册时间</th><th>最后活动</th><th>操作</th></tr></thead>`;
    const tb = document.createElement("tbody");
    rows.forEach(u => {
      const tr = document.createElement("tr");
      if (u.disabled) tr.className = "admin-row-disabled";
      const me = data.admin_id === u.id;
      tr.innerHTML = `
        <td>${escapeHtml(u.username)}${u.protected ? ' <span class="kind output" title="受保护账号：任何管理员都不能停用/删除/重置密码/调整角色">受保护</span>' : ""}${me ? ' <span class="muted">（我）</span>' : ""}</td>
        <td><span class="kind ${u.role === "admin" ? "output" : "input"}">${u.role === "admin" ? "管理员" : "用户"}</span></td>
        <td class="admin-llm-cell"></td>
        <td class="admin-token-cell"></td>
        <td>${u.disabled ? '<span class="admin-warn">已停用</span>' : "正常"}</td>
        <td>${u.conversations} / ${u.messages} / ${u.files}</td>
        <td class="muted">${u.created_at || "-"}</td>
        <td class="muted">${u.last_active || "-"}</td>
        <td class="admin-actions"></td>`;
      const acts = tr.querySelector(".admin-actions");

      // AI 开通三态：未开通 / 统一API / 单独API（管理员本身豁免，无需开通）
      const llmCell = tr.querySelector(".admin-llm-cell");
      if (me) {
        llmCell.innerHTML = '<span class="muted">豁免</span>';
      } else {
        const sel = document.createElement("select");
        sel.className = "admin-llm-select";
        ["none", "global", "custom"].forEach(m => {
          const opt = document.createElement("option");
          opt.value = m;
          opt.textContent = LLM_MODE_LABEL[m] + (m === "custom" && u.custom_set ? "✓" : "");
          sel.appendChild(opt);
        });
        sel.value = u.llm_mode || "none";
        sel.disabled = !!u.protected;  // 受保护账号：AI开通也不可被后台改
        sel.onchange = () => setAdminUserLLM(u, sel.value, sel);
        llmCell.appendChild(sel);
        // 已开通单独 API 的行：下拉选同值不触发 onchange，提供独立入口维护修改
        if (u.llm_mode === "custom" && u.custom_set && !u.protected) {
          const btnEdit = document.createElement("button");
          btnEdit.className = "btn sm ghost";
          btnEdit.textContent = "改配置";
          btnEdit.title = "查看/修改该账号的单独 API 配置";
          btnEdit.onclick = () => openUserLLMModal(u);
          llmCell.appendChild(btnEdit);
        }
      }

      // TOKEN 用量/限额：管理员豁免（不限量）；普通用户可看用量、设限额（0=不限）、清零
      const tokCell = tr.querySelector(".admin-token-cell");
      if (u.role === "admin") {
        tokCell.innerHTML = '<span class="muted" title="管理员不限制 TOKEN 用量">豁免</span>';
      } else {
        const over = u.token_limit > 0 && u.tokens_used >= u.token_limit;
        const info = document.createElement("span");
        info.className = over ? "admin-warn" : "";
        info.title = over
          ? "已达上限：该用户 AI 已自动停用，调高限额即恢复"
          : "已用 / 限额（限额 0 或留空 = 不限制）";
        info.textContent = `${fmtTok(u.tokens_used)} / ${u.token_limit > 0 ? fmtTok(u.token_limit) : "不限"}`;
        const inp = document.createElement("input");
        inp.type = "number"; inp.min = "0"; inp.step = "1000";
        inp.value = u.token_limit > 0 ? u.token_limit : "";
        inp.placeholder = "不限";
        inp.title = "TOKEN 限额（用满自动停 AI）";
        const btnSave = document.createElement("button");
        btnSave.className = "btn sm ghost"; btnSave.textContent = "设定";
        const btnReset = document.createElement("button");
        btnReset.className = "btn sm ghost"; btnReset.textContent = "清零";
        btnReset.title = "把已用计数清 0（调额周期重新计量）";
        const lock = !!u.protected;  // 受保护账号不可被后台限额（后端也有兜底）
        inp.disabled = btnSave.disabled = btnReset.disabled = lock;
        const saveTok = async () => {
          const v = inp.value.trim() === "" ? 0 : parseInt(inp.value, 10);
          if (Number.isNaN(v) || v < 0) { toast("限额请输入不小于 0 的整数", true); return; }
          btnSave.disabled = true;  // 防连点
          try {
            const r = await api(`/api/admin/users/${u.id}/tokens`, { method: "POST", body: { limit: v } });
            toast(v > 0 ? `限额已设为 ${fmtTok(v)} TOKEN，用满自动停` : "已取消限额（不限量）");
            u.tokens_used = r.tokens_used; u.token_limit = r.token_limit;
            info.classList.toggle("over", v > 0 && r.tokens_used >= v);
            loadAdminUsers();
          } catch (err) { toast(err.message, true); btnSave.disabled = lock; }
        };
        btnSave.onclick = saveTok;
        inp.onkeydown = e => { if (e.key === "Enter") saveTok(); };
        btnReset.onclick = async () => {
          btnReset.disabled = true;  // 防连点
          try {
            await api(`/api/admin/users/${u.id}/tokens`, { method: "POST", body: { reset_used: true } });
            toast("用量计数已清零");
            loadAdminUsers();
          } catch (err) { toast(err.message, true); btnReset.disabled = lock; }
        };
        const edit = document.createElement("span");
        edit.className = "admin-token-edit";
        edit.appendChild(inp); edit.appendChild(btnSave); edit.appendChild(btnReset);
        tokCell.appendChild(info);
        tokCell.appendChild(edit);
      }

      // 使用记录：只读弹窗查看该客户的聊天内容与上传/产出文件
      const btnActivity = document.createElement("button");
      btnActivity.className = "btn sm ghost";
      btnActivity.textContent = "使用记录";
      btnActivity.title = "查看该客户的聊天内容与上传/产出文件";
      btnActivity.onclick = () => openActivity(u);

      const btnDisable = document.createElement("button");
      btnDisable.className = "btn sm" + (u.disabled ? "" : " danger");
      btnDisable.textContent = u.disabled ? "启用" : "停用";
      btnDisable.disabled = me || !!u.protected;  // 不能停用自己/受保护账号（后端也有兜底）
      btnDisable.onclick = async () => {
        // 自绘确认（原生 confirm 阻塞主线程会卡死页面/刷新无效，见 #confirm-modal）
        if (!u.disabled) {
          const yes = await confirmModal("停用账号", `确定停用「${u.username}」？停用后其立即无法登录。`);
          if (!yes) return;
        }
        btnDisable.disabled = true;  // 请求中防连点（成功后整表重渲染，无需恢复）
        try {
          await api(`/api/admin/users/${u.id}/disable`, { method: "POST", body: { disabled: !u.disabled } });
          toast(u.disabled ? "已启用" : "已停用");
          loadAdminUsers();
        } catch (err) {
          toast(err.message, true);
          btnDisable.disabled = me || !!u.protected;  // 失败可重试（自己/受保护行保持禁用）
        }
      };

      const btnPwd = document.createElement("button");
      btnPwd.className = "btn sm";
      btnPwd.textContent = "重置密码";
      btnPwd.disabled = !!u.protected;  // 受保护账号不可被后台重置密码（自己改密码走顶栏「修改密码」）
      btnPwd.onclick = () => openResetPwdModal(u);  // 弹窗输入/生成，保存后回显新密码

      const btnRole = document.createElement("button");
      btnRole.className = "btn sm ghost";
      btnRole.textContent = u.role === "admin" ? "撤销管理员" : "设为管理员";
      btnRole.disabled = me || !!u.protected;  // 不能撤销自己/受保护账号的管理员
      btnRole.onclick = async () => {
        try {
          await api(`/api/admin/users/${u.id}/role`, {
            method: "POST", body: { role: u.role === "admin" ? "user" : "admin" },
          });
          toast("角色已更新");
          loadAdminUsers();
        } catch (err) { toast(err.message, true); }
      };

      // 删除账号：第一问确定删账号；第二问勾选是否连客户数据一起物理删除
      const btnDel = document.createElement("button");
      btnDel.className = "btn sm danger";
      btnDel.textContent = "删除";
      btnDel.disabled = me || !!u.protected;  // 不能删除自己/受保护账号（后端也有兜底）
      btnDel.onclick = async () => {
        // 两段自绘确认（同停用：原生 confirm 阻塞会卡死页面）
        const first = await confirmModal("删除账号", `确定删除账号「${u.username}」？删除后其立即无法登录，且不可恢复。`);
        if (!first) return;
        const purge = await confirmModal(
          "是否连数据一起删除",
          `删除「${u.username}」的全部数据（会话/消息/文件/使用记录）？\n\n` +
          `点「确定」= 连数据一起物理删除（不可恢复）\n点「取消」= 只删账号，数据留在服务器`);
        btnDel.disabled = true;  // 防连点重复提交（成功后整表重渲染，无需恢复）
        try {
          await api(`/api/admin/users/${u.id}/delete`, { method: "POST", body: { purge } });
          toast(purge ? "账号与数据已删除" : "账号已删除（数据保留）");
          loadAdminUsers();
        } catch (err) {
          toast(err.message, true);
          btnDel.disabled = me;  // 失败可重试（自己那行保持禁用）
        }
      };

      acts.appendChild(btnActivity);
      acts.appendChild(btnDisable);
      acts.appendChild(btnPwd);
      acts.appendChild(btnRole);
      acts.appendChild(btnDel);
      tb.appendChild(tr);
    });
    table.appendChild(tb);
    box.appendChild(table);
  } catch (err) {
    box.innerHTML = `<div class="muted">加载失败：${escapeHtml(err.message)}</div>`;
  }
}

/* ---------- 客户使用记录（管理员只读弹窗：聊天内容 + 上传/产出文件） ----------
   数据来源：/api/admin/users/{id}/activity（概览+会话+文件）、
   /api/admin/conversations/{id}/messages（点开会话按需加载）、
   /api/admin/files/{id}/download（下载原件/产出）。 */
function openActivity(u) {
  const mask = $("activity-modal");
  if (!mask) return;
  $("activity-title").textContent = `使用记录 · ${u.username}`;
  const body = $("activity-body");
  body.innerHTML = '<div class="muted">加载中…</div>';
  mask.classList.remove("hidden");

  api(`/api/admin/users/${u.id}/activity`).then(data => {
    const convs = data.conversations || [];
    const files = data.files || [];
    const tot = data.total || {};
    const me = data.user || {};
    body.innerHTML = "";

    // 概览
    const sum = document.createElement("div");
    sum.className = "act-sum";
    sum.innerHTML = `
      <div><span class="muted">注册时间</span><br>${escapeHtml(me.created_at || "-")}</div>
      <div><span class="muted">最后活动</span><br>${escapeHtml(tot.last_msg || "-")}</div>
      <div><span class="muted">会话 / 消息 / 文件</span><br>${convs.length} / ${tot.messages || 0} / ${files.length}</div>
      <div><span class="muted">TOKEN 已用</span><br>${Number(me.tokens_used || 0).toLocaleString("en-US")}</div>`;
    body.appendChild(sum);

    // 会话列表：点「查看聊天」展开该会话的全部消息
    const h1 = document.createElement("div");
    h1.className = "act-sec-title";
    h1.textContent = "会话与聊天内容";
    body.appendChild(h1);
    if (!convs.length) {
      body.insertAdjacentHTML("beforeend", '<div class="muted">该客户还没有任何会话（尚未开始使用）。</div>');
    } else {
      const t = document.createElement("table");
      t.className = "act-table";
      t.innerHTML = `<thead><tr><th>会话</th><th>消息</th><th>最后一条</th><th>操作</th></tr></thead>`;
      const tb = document.createElement("tbody");
      convs.forEach(c => {
        const tr = document.createElement("tr");
        tr.innerHTML = `<td>${escapeHtml(c.title || "新会话")}</td>
          <td>${Number(c.msgs || 0)}</td>
          <td class="muted">${escapeHtml(c.last_msg || c.created_at || "-")}</td>
          <td><button class="btn sm ghost" type="button">查看聊天</button></td>`;
        const msgRow = document.createElement("tr");
        msgRow.className = "act-msg-row hidden";
        msgRow.innerHTML = '<td colspan="4"><div class="act-msgs"><span class="muted">加载中…</span></div></td>';
        const btn = tr.querySelector("button");
        btn.onclick = async () => {
          const opening = msgRow.classList.contains("hidden");
          msgRow.classList.toggle("hidden", !opening);
          btn.textContent = opening ? "收起聊天" : "查看聊天";
          if (!opening) return;
          const box = msgRow.querySelector(".act-msgs");
          if (box.dataset.loaded) return;  // 已加载过，收起再展开不重复请求
          try {
            const r = await api(`/api/admin/conversations/${c.id}/messages`);
            const msgs = r.messages || [];
            box.innerHTML = msgs.length ? "" : '<span class="muted">（该会话没有消息）</span>';
            msgs.forEach(m => {
              const el = document.createElement("div");
              el.className = "act-msg " + (m.role === "user" ? "user" : "ai");
              el.innerHTML = `<div class="act-msg-head"></div><div class="act-msg-body"></div>`;
              el.querySelector(".act-msg-head").textContent =
                (m.role === "user" ? "客户" : (m.role === "assistant" ? "AI" : (m.role || "系统")))
                + "  " + (m.created_at || "");
              el.querySelector(".act-msg-body").textContent = m.content || "";
              box.appendChild(el);
            });
            box.dataset.loaded = "1";
          } catch (err) {
            box.innerHTML = `<span class="muted">加载失败：${escapeHtml(err.message)}</span>`;
          }
        };
        tb.appendChild(tr);
        tb.appendChild(msgRow);
      });
      t.appendChild(tb);
      body.appendChild(t);
    }

    // 文件列表：上传原件 + 产出结果，可下载
    const h2 = document.createElement("div");
    h2.className = "act-sec-title";
    h2.textContent = "上传与产出文件";
    body.appendChild(h2);
    if (!files.length) {
      body.insertAdjacentHTML("beforeend", '<div class="muted">该客户没有上传或产出的文件。</div>');
    } else {
      const convTitle = {};
      convs.forEach(c => { convTitle[c.id] = c.title || "新会话"; });
      const t = document.createElement("table");
      t.className = "act-table";
      t.innerHTML = `<thead><tr><th>文件名</th><th>类型</th><th>大小</th><th>时间</th><th>所属会话</th><th>操作</th></tr></thead>`;
      const tb = document.createElement("tbody");
      files.forEach(f => {
        const tr = document.createElement("tr");
        tr.innerHTML = `<td>${escapeHtml(f.original_name || "-")}</td>
          <td><span class="kind ${f.kind === "output" ? "output" : "input"}">${f.kind === "output" ? "产出" : "上传"}</span></td>
          <td>${fmtSize(Number(f.size || 0))}</td>
          <td class="muted">${escapeHtml(f.created_at || "-")}</td>
          <td class="muted">${escapeHtml(convTitle[f.conv_id] || "-")}</td>
          <td><a class="btn sm ghost" href="/api/admin/files/${f.id}/download">下载</a></td>`;
        tb.appendChild(tr);
      });
      t.appendChild(tb);
      body.appendChild(t);
    }
  }).catch(err => {
    body.innerHTML = `<div class="muted">加载失败：${escapeHtml(err.message)}</div>`;
  });
}

/* ---------- 手机端文件栏抽屉（☰ 呼出/收起，遮罩点按关闭；桌面两者均隐藏） ---------- */
function initMobileMenu() {
  const btn = $("btn-menu"), mask = $("menu-mask");
  if (!btn) return;
  // 抽屉/左侧会话栏的顶部让位高度 = 顶栏 + 导航条实际高度
  // （窄屏顶栏会折行变高，写死像素会遮住第一个上传按钮或盖住导航按钮）
  const syncTopbarH = () => {
    const tb = document.querySelector(".topbar");
    if (tb) document.body.style.setProperty("--topbar-h", tb.offsetHeight + "px");
    const tabs = document.querySelector(".tabs");
    if (tabs) document.body.style.setProperty("--tabs-h", tabs.offsetHeight + "px");
  };
  btn.onclick = () => {
    syncTopbarH();  // 开抽屉前量一次，保证内容起点一定在顶栏之下
    document.body.classList.toggle("menu-open");
  };
  if (mask) mask.onclick = () => document.body.classList.remove("menu-open");
  window.addEventListener("resize", () => { syncTopbarH(); syncViewOffset(); });
  syncTopbarH();
}

/* ---------- 语音（电脑/手机网页版通用）：🎤 录音→服务端识别→自动发送；🔊 回复朗读 ---------- */
const voice = {
  on: false,        // 回复朗读开关（localStorage 持久化）
  rec: null,        // MediaRecorder（非 null = 正在录音）
  stream: null,     // 麦克风流
  chunks: [],
  stopTimer: null,  // 最长 60s 自动停止
  audio: null,      // 正在播放的朗读音频
};

function setVoiceBtn() {
  const b = $("btn-voice");
  if (!b) return;
  b.textContent = voice.on ? "🔊 语音开" : "🔇 语音关";
  b.classList.toggle("active", voice.on);
}

function initVoice() {
  try { voice.on = localStorage.getItem("voiceOn") === "1"; } catch (e) { /* 隐私模式忽略 */ }
  setVoiceBtn();
  const vb = $("btn-voice");
  if (vb) vb.onclick = () => {
    voice.on = !voice.on;
    try { localStorage.setItem("voiceOn", voice.on ? "1" : "0"); } catch (e) {}
    setVoiceBtn();
    if (!voice.on) stopSpeak();
    toast(voice.on ? "已开启语音播报：AI 回复会朗读出来" : "已关闭语音播报");
  };
  const mb = $("btn-mic");
  if (mb) mb.onclick = toggleMic;
}

function stopSpeak() {
  if (voice.audio) {
    try { voice.audio.pause(); } catch (e) {}
    voice.audio = null;
  }
  try { if (window.speechSynthesis) speechSynthesis.cancel(); } catch (e) {}
}

/* 朗读回复：优先服务端 Edge TTS（音色自然），失败自动切浏览器自带语音，再失败静默 */
async function speakReply(text) {
  if (!voice.on || !text) return;
  const clean = String(text)
    .replace(/\[\[[\s\S]*?\]\]/g, "")
    .replace(/```[\s\S]*?```/g, "。")
    .replace(/\s+/g, " ")
    .trim();
  if (!clean) return;
  stopSpeak();
  try {
    const r = await fetch("/api/voice/speak", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text: clean.slice(0, 2000) }),
    });
    if (!r.ok) throw new Error("tts " + r.status);
    const blob = await r.blob();
    if (!blob.size) throw new Error("empty audio");
    const a = new Audio(URL.createObjectURL(blob));
    voice.audio = a;
    a.onended = () => { if (voice.audio === a) voice.audio = null; };
    await a.play();
    return;
  } catch (e) { /* 服务端合成不可用 → 浏览器兜底 */ }
  try {
    const u = new SpeechSynthesisUtterance(clean.slice(0, 500));
    u.lang = "zh-CN";
    speechSynthesis.speak(u);
  } catch (e) { /* 兜底也失败：静默，绝不影响聊天 */ }
}

async function toggleMic() {
  if (voice.rec && voice.rec.state === "recording") { stopRec(); return; }
  if (!navigator.mediaDevices || !window.MediaRecorder) {
    toast("当前浏览器不支持录音，请使用 Chrome / Edge / 系统自带浏览器打开", true);
    return;
  }
  try {
    voice.stream = await navigator.mediaDevices.getUserMedia({ audio: true });
  } catch (e) {
    toast("无法访问麦克风，请在浏览器设置里允许麦克风权限后重试", true);
    return;
  }
  stopSpeak();
  voice.chunks = [];
  let rec;
  try {
    const mime = ["audio/webm;codecs=opus", "audio/webm", "audio/mp4", "audio/ogg;codecs=opus"]
      .find(m => MediaRecorder.isTypeSupported && MediaRecorder.isTypeSupported(m));
    rec = mime ? new MediaRecorder(voice.stream, { mimeType: mime }) : new MediaRecorder(voice.stream);
  } catch (e) {
    toast("录音启动失败，请重试", true);
    voice.stream.getTracks().forEach(t => t.stop());
    voice.stream = null;
    return;
  }
  voice.rec = rec;
  rec.ondataavailable = (e) => { if (e.data && e.data.size) voice.chunks.push(e.data); };
  rec.onstop = () => onRecStopped(rec);
  rec.start();
  const mb = $("btn-mic");
  if (mb) mb.classList.add("recording");
  toast("正在录音…说完再点一次麦克风发送（最长 60 秒）");
  clearTimeout(voice.stopTimer);
  voice.stopTimer = setTimeout(stopRec, 60000);
}

function stopRec() {
  clearTimeout(voice.stopTimer);
  if (voice.rec && voice.rec.state === "recording") {
    try { voice.rec.stop(); } catch (e) {}
  }
  const mb = $("btn-mic");
  if (mb) mb.classList.remove("recording");
}

async function onRecStopped(rec) {
  if (voice.rec !== rec) return;   // 已被新一轮替换
  voice.rec = null;
  if (voice.stream) { voice.stream.getTracks().forEach(t => t.stop()); voice.stream = null; }
  const blob = new Blob(voice.chunks, { type: rec.mimeType || "audio/webm" });
  voice.chunks = [];
  if (!blob.size) { toast("没有录到声音，请重试", true); return; }

  const ta = $("chat-text");
  const prev = ta.value;
  ta.value = "识别中…";
  ta.disabled = true;
  try {
    const fd = new FormData();
    fd.append("file", blob, "rec." + (String(rec.mimeType).includes("mp4") ? "mp4" : "webm"));
    const data = await api("/api/voice/transcribe", { method: "POST", body: fd });
    const text = String(data.text || "").trim();
    if (!text) {
      ta.value = prev;
      toast("没听清，请再试一次", true);
      return;
    }
    ta.value = prev ? (prev.replace(/[，,。\s]+$/, "") + "，" + text) : text;
    autoGrow();
    voice.pendingSend = true;  // 标记本条来自语音识别（后端按同音错字容错处理）
    sendChat();  // 识别完成 → 自动发送（说话 → 出字 → 发出去）
  } catch (err) {
    ta.value = prev;
    toast(err.message || "识别失败，请重试", true);
  } finally {
    ta.disabled = false;
  }
}

/* ---------- 语音通话（打电话）：持续聆听 → 停顿自动识别 → 流式回答 → 逐句朗读，随时可插话打断 ----------
   纯增量：只新增 overlay 与循环逻辑，普通聊天/🎤 按钮路径一行未动。
   回声防护：朗读期间插话阈值显著高于闲时说话阈值（回声被 echoCancellation 压低后到不了高阈值）。 */
const call = {
  on: false, state: "idle",
  stream: null, actx: null, analyser: null, buf: null, tickTimer: 0,
  rec: null, recFailed: false,
  speaking: false, silentSince: 0, hiSince: 0,
  turn: 0, ctrl: null, sttCtrl: null, sttTimedOut: false,
  // 分段合并：一次发言可能被停顿切成多段，各段识别结果先累积在 acc，
  // 直到「用户已沉默 && 所有分段识别完成」才合成一轮发给 AI（否则会只发半句话）。
  acc: "", sttCount: 0, sttChain: Promise.resolve(),
  queue: [], pumping: false, stopPump: false, audio: null, resolvePlay: null,
  full: "", cutIdx: 0, pending: "", confirm: null, eagerDone: false,
};
const CALL_TH_SPEAK = 0.035;    // 闲时说话音量阈值（RMS）
const CALL_SILENCE_MS = 1300;   // 停顿多久算说完一段（900ms 实测会把句中思考停顿切成半句——客户
                                // 反馈「都是半句话」，回退 1300；整轮提交另由合并逻辑兜底）
const CALL_TH_INT = 0.16;       // AI 说话期间插话阈值（远高于回声）
const CALL_INT_HOLD_MS = 250;   // 插话需持续时长
const CALL_STT_TIMEOUT_MS = 25000; // 识别超时兜底（服务器 CPU 忙时实测最长 14s）

function callSetState(s) {
  call.state = s;
  const orb = $("call-orb");
  if (orb) orb.className = "call-orb" + (s === "idle" ? "" : " state-" + s);
  const st = $("call-status");
  if (st) {
    st.textContent = ({
      listening: "聆听中 — 直接说话，停一下我来回答",
      transcribing: "识别中…",
      thinking: "思考中…",
      speaking: "正在回答 — 插话可打断",
    })[s] || "";
  }
}

function callLine(cls, text) {
  const box = $("call-lines");
  if (!box) return null;
  const div = document.createElement("div");
  div.className = "call-line " + cls;
  div.textContent = text;
  box.appendChild(div);
  box.scrollTop = box.scrollHeight;
  return div;
}

function callRms() {
  const a = call.analyser;
  if (!a || !call.buf) return 0;
  a.getByteTimeDomainData(call.buf);
  let sum = 0;
  for (let i = 0; i < call.buf.length; i++) {
    const v = (call.buf[i] - 128) / 128;
    sum += v * v;
  }
  return Math.sqrt(sum / call.buf.length);
}

function callTick() {
  if (!call.on) return;
  const rms = callRms();
  const now = Date.now();
  // 聆听 + 识别中都跑分段逻辑：识别期间用户接着说话要能开新分段（合并进同一轮），
  // 而不是被当成插话打断——打断会把正在识别的半句直接作废（实测「说了没反应」）。
  if (call.state === "listening" || call.state === "transcribing") {
    if (!call.speaking) {
      if (rms > CALL_TH_SPEAK) { call.speaking = true; call.silentSince = 0; callSegStart(); }
    } else if (rms > CALL_TH_SPEAK) {
      call.silentSince = 0;
    } else if (!call.silentSince) {
      call.silentSince = now;
    } else if (now - call.silentSince >= CALL_SILENCE_MS) {
      call.speaking = false;
      callSegStop();
    }
  } else if (call.state === "thinking" || call.state === "speaking") {
    if (rms > CALL_TH_INT) {
      if (!call.hiSince) call.hiSince = now;
      else if (now - call.hiSince >= CALL_INT_HOLD_MS) { call.hiSince = 0; callInterrupt(); }
    } else call.hiSince = 0;
  }
}

function callPickMime() {
  const list = ["audio/webm;codecs=opus", "audio/webm", "audio/mp4", "audio/ogg;codecs=opus"];
  for (const m of list) {
    try { if (window.MediaRecorder && MediaRecorder.isTypeSupported(m)) return m; } catch (e) { /* 逐个尝试 */ }
  }
  return "";
}

function callSegStart() {
  try {
    const mime = callPickMime();
    const rec = new MediaRecorder(call.stream, mime ? { mimeType: mime } : undefined);
    rec.chunks = [];  // 每个录音器自带缓冲：上一段还没收尾时又开口，两段音频绝不能混在一起
    rec.ondataavailable = (e) => { if (e.data && e.data.size) rec.chunks.push(e.data); };
    rec.onstop = () => callSegDone(rec);  // 无条件处理：快速续说时旧段不许被丢弃（实测「说的丢了」）
    rec.start();
    call.rec = rec;
    if (call.state === "transcribing") callSetState("listening");  // 识别期间续说 → 回聆听态继续录
  } catch (e) {
    if (!call.recFailed) { call.recFailed = true; callLine("sys", "本浏览器无法录音，建议用 Chrome/Edge 打开"); }
    callSetState("listening");
  }
}

function callSegStop() {
  if (call.rec && call.rec.state !== "inactive") {
    try { call.rec.stop(); } catch (e) { if (call.on) callSetState("listening"); }
  } else if (call.on) {
    // 没有在录的段（录音器启动失败等）：有待提交内容照常提交，否则回聆听
    if (call.acc) callTryCommit(); else callSetState("listening");
  }
}

/* 段收尾：建 blob → 排队识别（串行链，保证多段按顺序合并）。不再直接发给 AI。 */
function callSegDone(rec) {
  if (call.rec === rec) call.rec = null;
  const blob = new Blob(rec.chunks || [], { type: rec.mimeType || "audio/webm" });
  rec.chunks = [];
  if (!call.on) return;
  const myTurn = call.turn;
  if (blob.size < 600) {  // 太短=环境噪声，忽略；但可能有已累积的半句等着提交
    if (!call.speaking) { if (call.acc) callTryCommit(); else callSetState("listening"); }
    return;
  }
  if (!call.speaking) callSetState("transcribing");
  call.sttCount++;
  // catch 兜底：识别链上任何意外异常都不许让后续段卡死（链断 = 麦克风永久失灵）
  call.sttChain = call.sttChain.then(() => runStt(blob, myTurn)).catch(() => {
    if (call.on && !call.speaking && !call.sttCount && call.state === "transcribing") callSetState("listening");
  });
}

/* 识别一段并并入当前发言；所有段识别完且用户已沉默 → 合成完整一轮提交。
   识别中用户继续说话（call.speaking=true）时不提交，等下一段合并——这正是
   「半句话」的根治点：AI 只会收到完整的一轮，而不是停顿处的前半截。 */
async function runStt(blob, myTurn) {
  let text = "";
  let errMsg = "";
  const fd = new FormData();
  const isMp4 = blob.type && blob.type.includes("mp4");
  fd.append("file", blob, "rec." + (isMp4 ? "mp4" : "webm"));
  const ctrl = new AbortController();
  call.sttCtrl = ctrl;
  call.sttTimedOut = false;
  const timer = setTimeout(() => {
    call.sttTimedOut = true;
    try { ctrl.abort(); } catch (e) { /* 兜底 */ }
  }, CALL_STT_TIMEOUT_MS);
  try {
    const data = await api("/api/voice/transcribe", { method: "POST", body: fd, signal: ctrl.signal });
    text = String(data.text || "").trim();
  } catch (e) {
    if (e && e.name === "AbortError" && !call.sttTimedOut) errMsg = "";  // 挂断/打断：状态由那边负责
    else errMsg = call.sttTimedOut ? "识别超时，请再说一次" : "识别失败，请再说一次";
  } finally {
    clearTimeout(timer);
    if (call.sttCtrl === ctrl) call.sttCtrl = null;
    call.sttCount = Math.max(0, call.sttCount - 1);
  }
  if (!call.on || myTurn !== call.turn) return;  // 已挂断/被打断：丢弃过期识别结果
  if (text) call.acc += text;
  if (call.speaking) { callSetState("listening"); return; }  // 用户又开口 → 等下一段合并
  if (call.sttCount > 0) return;  // 后面还有段在排队：等它们合并完再提交
  if (errMsg) callLine("sys", errMsg);
  if (call.acc) { callTryCommit(); return; }
  if (!errMsg) callLine("sys", "没听清，请再说一次");
  callSetState("listening");
}

/* 满足「无在途识别 && 已沉默 && 有内容」才提交整轮；否则继续等合并 */
function callTryCommit() {
  if (!call.on || call.sttCount > 0 || call.speaking) return;
  const text = (call.acc || "").trim();
  call.acc = "";
  if (!text) return;
  callAnswer(++call.turn, text);
}

function callAnswer(turn, text) {
  callLine("user", text);
  callSetState("thinking");
  call.full = ""; call.cutIdx = 0; call.pending = ""; call.confirm = null;
  call.queue = []; call.stopPump = false; call.eagerDone = false;  // 每轮首段重新抢跑
  $("call-confirm").classList.add("hidden");
  const ac = new AbortController();
  call.ctrl = ac;
  postChatStream(state.convId, text, (d) => {
    if (turn !== call.turn) return;
    call.full += d;
    callFeed();
  }, { signal: ac.signal, mode: "voice_call" }).then((data) => {
    if (turn !== call.turn) return;
    call.ctrl = null;
    const cut = stripMarkers(call.full);
    if (cut.length > call.cutIdx) { call.pending += cut.slice(call.cutIdx); call.cutIdx = cut.length; }
    if (call.pending.trim()) { call.queue.push(call.pending.trim()); call.pending = ""; callPump(); }
    if (data.confirm) {
      call.confirm = data.confirm;
      $("call-confirm-text").textContent = "需求：" + data.confirm;
      $("call-confirm").classList.remove("hidden");
    }
    autoTitleSession(text);
    callMaybeDone();
  }).catch((e) => {
    if (turn !== call.turn) return;
    call.ctrl = null;
    if (e && e.name === "AbortError") return;  // 主动打断
    if (call.on && turn === call.turn) {
      callLine("sys", "⚠️ " + (e.message || "出错了") + "，请重试");
      callSetState("listening");
    }
  });
}

/* 增量切句：攒到句末标点（。！？!?；;…换行）就送朗读队列，让第一句尽快出声。
   提速：每一轮回答的【首段】允许在逗号处抢切（≥6字），不用等整句句号
   （首句常见 15~30 字，等句号要多等 0.5~1.5s 生成）；首段出声后恢复句号级，
   保证后面朗读节奏完整不碎。 */
function callFeed() {
  const cut = stripMarkers(call.full);
  if (cut.length <= call.cutIdx) return;
  call.pending += cut.slice(call.cutIdx);
  call.cutIdx = cut.length;
  for (;;) {
    // 首段抢跑：逗号级、且至少 6 字（防碎片）；首段出声后恢复句号级至少 3 字。
    // 按位置扫标点：跳过太短的前缀标点，避免卡在第一个逗号前等后续增量。
    const eager = !call.eagerDone;
    const puncts = eager ? "。！？!?；;…，,\n" : "。！？!?；;…\n";
    const minLen = eager ? 6 : 3;
    let end = -1;
    for (let i = minLen - 1; i < call.pending.length; i++) {
      if (puncts.indexOf(call.pending[i]) >= 0) { end = i + 1; break; }
    }
    if (end > 0) {
      call.queue.push(call.pending.slice(0, end).trim());
      call.pending = call.pending.slice(end);
      call.eagerDone = true;  // 只有首段抢跑，后续等句号
      callPump();
      if (!call.pending) break;
      continue;
    }
    break;
  }
  if (call.pending.length > 90) {  // 无句界长段强制切，避免一直不念
    call.queue.push(call.pending.slice(0, 60));
    call.pending = call.pending.slice(60);
    call.eagerDone = true;
    callPump();
  }
}

async function callPump() {
  if (call.pumping || !call.on) return;
  call.pumping = true;
  try {
    while (call.on && !call.stopPump && call.queue.length) {
      const sent = call.queue.shift();
      if (!sent) continue;
      callSetState("speaking");
      const ok = await callSpeak(sent);
      if (!ok) break;
    }
  } finally {
    call.pumping = false;
  }
  callMaybeDone();
}

/* 逐句朗读：服务端 Edge TTS 优先，失败用浏览器内置语音，再失败跳过该句（绝不影响通话循环） */
function callSpeak(text) {
  return new Promise((resolve) => {
    call.resolvePlay = resolve;
    callDoSpeak(text).then((ok) => {
      if (call.resolvePlay === resolve) { call.resolvePlay = null; resolve(ok); }
    });
  });
}

async function callDoSpeak(text) {
  let url = null;
  try {
    const r = await fetch("/api/voice/speak", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text: text.slice(0, 2000) }),
    });
    if (r.ok) url = URL.createObjectURL(await r.blob());
  } catch (e) { /* 服务端不可用 → 浏览器兜底 */ }
  if (!call.on || call.stopPump) { if (url) URL.revokeObjectURL(url); return false; }
  if (url) {
    return await new Promise((resolve) => {
      const a = new Audio(url);
      call.audio = a;
      const done = () => { if (call.audio === a) call.audio = null; URL.revokeObjectURL(url); resolve(true); };
      a.onended = done;
      a.onerror = done;
      a.play().catch(done);
    });
  }
  if (!window.speechSynthesis) return false;
  return await new Promise((resolve) => {
    try {
      const u = new SpeechSynthesisUtterance(text);
      u.lang = "zh-CN";
      u.rate = 1.05;
      u.onend = () => resolve(true);
      u.onerror = () => resolve(false);
      window.speechSynthesis.speak(u);
    } catch (e) { resolve(false); }
  });
}

function stopCallAudio() {
  if (call.audio) { try { call.audio.pause(); } catch (e) {} call.audio = null; }
  try { if (window.speechSynthesis) window.speechSynthesis.cancel(); } catch (e) { /* 兜底 */ }
}

function callMaybeDone() {
  if (!call.on || call.stopPump) return;
  if (call.ctrl || call.queue.length || call.pumping) return;
  if (call.state === "thinking" || call.state === "speaking") callSetState("listening");
}

/* 协作式打断：通知服务端【立即】落库已生成的部分回复。
   不能只靠断开连接触发——服务端可能阻塞在 LLM 读取，要等下一个 yield 点才感知
   断开（延迟可达数十秒），打断后马上开下一轮会造成历史乱序。fire-and-forget。 */
function callNotifyInterrupt(convId) {
  if (!convId) return;
  try {
    fetch("/api/conversations/" + convId + "/messages/interrupt",
      { method: "POST", keepalive: true }).catch(() => {});
  } catch (e) { /* 兜底：通知失败不打断通话流程 */ }
}

/* 插话打断：作废在途回调（turn++）、通知服务端落库、停流、停播，立刻回到聆听 */
function callInterrupt() {
  if (!call.on) return;
  if (call.state !== "thinking" && call.state !== "speaking" && call.state !== "transcribing") return;
  call.turn++;
  call.stopPump = true;
  call.queue = [];
  call.pending = "";
  call.acc = "";  // 打断时清掉未提交的发言（正常情况下提交后才会进入可打断态）
  stopCallAudio();
  if (call.resolvePlay) { const r = call.resolvePlay; call.resolvePlay = null; r(false); }
  const hadStream = !!call.ctrl;
  if (hadStream) callNotifyInterrupt(state.convId);  // 通知服务端立即同步落库，再断开
  if (call.ctrl) { try { call.ctrl.abort(); } catch (e) {} call.ctrl = null; }
  if (call.sttCtrl) { try { call.sttCtrl.abort(); } catch (e) {} call.sttCtrl = null; }
  call.speaking = false;
  call.silentSince = 0;
  call.hiSince = 0;
  callSetState("listening");
}

function callCleanupMedia() {
  if (call.stream) { call.stream.getTracks().forEach((t) => { try { t.stop(); } catch (e) {} }); call.stream = null; }
  if (call.actx) { try { call.actx.close(); } catch (e) {} call.actx = null; }
  call.analyser = null;
  call.buf = null;
}

async function startCall() {
  if (call.on) return;
  $("call-view").classList.remove("hidden");
  $("call-lines").innerHTML = "";
  $("call-confirm").classList.add("hidden");
  $("call-orb").className = "call-orb";
  $("call-status").textContent = "正在接通…";
  try {
    if (!state.convId) {
      const created = await api("/api/conversations", { method: "POST", body: { title: "语音通话" } });
      addSessionTab(created);
      loadFiles();
    }
  } catch (e) {
    $("call-view").classList.add("hidden");
    toast(e.message || "无法创建会话", true);
    return;
  }
  try {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) throw new Error("当前浏览器不支持录音");
    call.stream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    });
    const AC = window.AudioContext || window.webkitAudioContext;
    call.actx = new AC();
    if (call.actx.state === "suspended") await call.actx.resume();
    const src = call.actx.createMediaStreamSource(call.stream);
    call.analyser = call.actx.createAnalyser();
    call.analyser.fftSize = 1024;
    src.connect(call.analyser);
    call.buf = new Uint8Array(call.analyser.fftSize);
  } catch (e) {
    callCleanupMedia();
    $("call-view").classList.add("hidden");
    toast("无法开启麦克风：" + ((e && (e.message || e.name)) || "请检查权限"), true);
    return;
  }
  call.on = true;
  call.turn = 0;
  call.speaking = false; call.silentSince = 0; call.hiSince = 0;
  call.stopPump = false; call.queue = [];
  call.acc = ""; call.sttCount = 0; call.sttChain = Promise.resolve();
  callSetState("listening");
  callLine("sys", "通话已接通 — 直接说话，停一下我来回答");
  clearInterval(call.tickTimer);
  call.tickTimer = setInterval(callTick, 60);
}

function endCall() {
  clearInterval(call.tickTimer);
  const wasOn = call.on;
  call.on = false;
  call.turn++;
  call.stopPump = true;
  call.queue = [];
  stopCallAudio();
  if (call.resolvePlay) { const r = call.resolvePlay; call.resolvePlay = null; r(false); }
  if (call.ctrl) {
    if (state.convId) callNotifyInterrupt(state.convId);  // 挂断时若还在生成，同样立即落库
    try { call.ctrl.abort(); } catch (e) {}
    call.ctrl = null;
  }
  if (call.sttCtrl) { try { call.sttCtrl.abort(); } catch (e) {} call.sttCtrl = null; }
  if (call.rec && call.rec.state !== "inactive") { try { call.rec.stop(); } catch (e) {} }
  call.rec = null;
  call.acc = ""; call.sttCount = 0;  // 挂断丢弃未提交的发言，下次接通从零开始
  call.speaking = false;
  callCleanupMedia();
  $("call-view").classList.add("hidden");
  if (wasOn && state.convId) openConversation(state.convId);  // 回聊天页刷新通话消息（确认卡随 lastMsg.confirm 自动恢复）
}

function initCall() {
  const b = $("btn-call");
  if (b) b.addEventListener("click", () => { startCall(); });
  const h = $("btn-call-hang");
  if (h) h.addEventListener("click", endCall);
  const c = $("btn-call-confirm");
  // 通话中确认需求 → 挂断回聊天页，确认卡由 openConversation 自动恢复，接着走原确认流程
  if (c) c.addEventListener("click", endCall);
  // 关页/切走时兜底：sendBeacon 不受卸载影响，通知服务端立即落库部分回复
  window.addEventListener("pagehide", () => {
    if (call.on && call.ctrl && state.convId) {
      try {
        navigator.sendBeacon("/api/conversations/" + state.convId + "/messages/interrupt");
      } catch (e) { /* 兜底：发不出去还有服务端断开感知兜底 */ }
    }
  });
}

/* ---------- 启动 ---------- */
async function boot() {
  // 品牌信息（失败用默认值兜底，不阻断启动）
  try {
    applyBranding(await api("/api/branding"));
  } catch (e) {
    applyBranding({ title: "智能表格助手", logo_text: "AI", primary_color: "#2563eb", llm_mode: "api", llm_configured: false });
  }

  await initAuth();
  initMobileMenu();
  initConvRail();
  initVoice();
  initCall();
  // 使用记录弹窗关闭（管理员查看客户聊天/文件）
  const actClose = $("activity-close");
  if (actClose) actClose.addEventListener("click", () => $("activity-modal").classList.add("hidden"));

  document.querySelectorAll(".tab").forEach(t =>
    t.addEventListener("click", () => {
      // 从会话标签点回主“会话” → 干净的欢迎页 + 全部文件
      if (t.dataset.view === "chat" && state.activeTabId) { showMainChat(); return; }
      switchView(t.dataset.view);
    }));
  $("btn-new-conv").addEventListener("click", async () => {
    try {
      await createConversation();
      setSlots([]);  // 新会话从干净槽位开始（不带上一个会话已选的文件）
    } catch (err) { toast(err.message, true); }
  });
  $("chat-form").addEventListener("submit", (e) => { e.preventDefault(); sendChat(); });
  $("chat-text").addEventListener("input", autoGrow);
  $("chat-text").addEventListener("keydown", (e) => {
    // Enter 发送；Shift+Enter 换行；输入法回车上屏不触发发送
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      $("chat-form").requestSubmit();
    }
  });
  $("btn-add-slot").addEventListener("click", addSlot);

  // 已登录则直接进主界面
  try {
    const me = await api("/api/auth/me");
    await showApp(me.user);
  } catch (e) {
    showAuth();
  }
}

boot();
