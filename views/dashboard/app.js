/* Paper Gate · 门禁与大脑面板
 * 纯原生 ES6+，无构建、无外部依赖。
 * 安全约定：任何写入 innerHTML 的动态字符串一律经过 esc() 转义；弹窗/Toast 文本使用 textContent。
 */
(() => {
  'use strict';

  const PLUGIN_NAME = 'paper_gate';
  const API_BASE = `/api/v1/plugins/extensions/${PLUGIN_NAME}`;

  const PAGE_META = {
    overview: { title: '总览', subtitle: '门禁、大脑与附属模块运行态势' },
    stats: { title: '统计中心', subtitle: '查看模型调用、Token 用量与工具使用情况' },
    rules: { title: '门禁与群规则', subtitle: '按全局、群号或精确 UMO 配置黑白名单、大脑开关与管理员' },
    modules: { title: '附属模块', subtitle: '配置、重载或卸载 Paper Gate 内置模块' },
    brain: { title: '大脑与人设', subtitle: '全局大脑开关、门禁全局策略与在线人设文件编辑' },
    memory: { title: '记忆库', subtitle: '查看与维护长期记忆，回顾会话短期上下文与触发反思' },
    layered: { title: '分层记忆', subtitle: '私聊与群内印象独立保存，群档与事件在群内共享' },
    kb: { title: '知识库', subtitle: '知识库绑定与检索策略' },
    air: { title: '读空气', subtitle: '管理群聊氛围旁听、插话白名单与节奏参数' },
  };

  const GATE_FLAGS = [
    { key: 'admin_bypass', label: '管理员豁免', desc: 'AstrBot 管理员不受黑白名单与用户黑名单限制，可直接使用被禁功能。' },
    { key: 'protect_builtin_commands', label: '保护内置指令', desc: '始终放行 AstrBot 内置指令（builtin_commands），避免门禁把自己锁死。' },
    { key: 'block_llm_when_blocked', label: '拦截时阻断 LLM', desc: '当用户命中黑名单或处于白名单拦截态时，同时阻断默认 LLM 闲聊兜底。' },
    { key: 'enable_third_party_guard', label: '第三方插件硬拦截总开关', desc: '关闭后第三方插件拦截层立即全部透传（仅保留规则记录），请谨慎关闭。' },
    { key: 'module_error_reply', label: '模块异常回复提示', desc: '附属模块执行出错时向群内回复错误提示，关闭则静默记录日志。' },
  ];

  const AIR_PARAMS = [
    { key: 'quiet_seconds', label: '静默触发等待', unit: '秒', step: '0.5', min: 0.1, desc: '群聊安静多少秒后触发一次插话判定（防抖攒批）' },
    { key: 'max_batch_size', label: '最大攒批消息数', unit: '条', step: '1', min: 1, desc: '未等到静默时长但攒满该条数时立即触发判定' },
    { key: 'min_reply_interval', label: '两次发言最小间隔', unit: '秒', step: '1', min: 1, desc: '同一群内机器人两次主动插话之间的最短间隔' },
    { key: 'max_replies_per_hour', label: '每小时最多插话', unit: '条/小时', step: '1', min: 1, desc: '同一群一小时内允许的最多主动插话条数' },
    { key: 'bot_cooldown_after_reply', label: '发言后冷却观察期', unit: '秒', step: '1', min: 0, desc: '机器人刚发言后保持安静旁听的秒数，避免自嗨刷屏' },
    { key: 'max_records', label: '群缓冲容量上限', unit: '条', step: '1', min: 1, desc: '每个群在内存中保留的最近群聊消息条数上限' },
  ];

  // ------------------------------ 全局状态 ------------------------------
  const state = {
    tab: 'overview',
    bridge: null,
    mode: 'init', // init | bridge | direct | unavailable
    collapsed: false,
    globalSearch: '',
    policy: null,
    knownGroups: {},
    overview: {
      data: null,
      loading: false,
      loaded: false,
      error: null,
      previewType: 'global',
      previewGroup: '',
      previewUmo: '',
      previewLabel: '全局默认作用域',
      tpQuery: '',
    },
    rules: {
      data: null,
      loading: false,
      loaded: false,
      scopeType: 'global',
      scopeGroup: '',
      scopeUmo: '',
      matrixQuery: '',
      matrixFilter: 'all',
      gadminInput: '',
      gBlackInput: '',
      uBlackInput: '',
      knownExpanded: false,
      scopeOv: null,
      scopeOvKey: '',
      scopeOvLoading: false,
      scopeOvSeq: 0,
    },
    modules: { editor: null, render: new Map() },
    stats: { days: 7, group: '', source: '', model: '', filters: {}, seq: 0 },
    brain: {
      persona: null,
      personaLoading: false,
      personaLoaded: false,
      anchorBusy: false,
      disableGroupInput: '',
    },
    memory: {
      scopes: [],
      umos: [],
      scopesLoaded: false,
      subTab: 'long',
      scopeFilter: '',
      longItems: [],
      longStats: null,
      longLoading: false,
      shortUmo: '',
      shortInput: '',
      shortData: null,
      shortStats: null,
      shortLoading: false,
      organizeUseLlm: true,
      organizeBusy: '', // '' | 'preview' | 'apply'
      organizeReport: null,
    },
    air: {
      seq: 0,
      data: null,
      loading: false,
      loaded: false,
      groupInput: '',
      savingConfig: false,
      toggling: {},
    },
    kb: {
      data: null,
      loading: false,
      loaded: false,
      error: null,
      groupInput: '',
      groupLoadedGid: '',
      groupSelected: [],
      globalSelected: [],
      globalDirty: false,
      savingConfig: false,
      savingGlobal: false,
      groupSaving: false,
      knownExpanded: false,
    },
  };

  // 读空气群状态 15 秒自动轮询定时器（仅 air 标签页激活且页面可见时工作）
  let airPollTimer = null;

  const inflight = new Map();
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  // ------------------------------ 工具函数 ------------------------------
  function esc(value) {
    return String(value == null ? '' : value)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function icon(id, cls = '') {
    return `<svg class="icon ${cls}" aria-hidden="true"><use href="#i-${esc(id)}"></use></svg>`;
  }

  function unwrap(res) {
    if (res?.status === 'error') throw new Error(res.message || '请求失败');
    if (res && typeof res === 'object' && res.status === 'ok' && 'data' in res) {
      return res.data;
    }
    return res;
  }

  function fmtTime(ts) {
    if (!ts || Number(ts) <= 0) return '—';
    try {
      const num = Number(ts);
      const ms = num < 1e12 ? num * 1000 : num;
      return new Date(ms).toLocaleString('zh-CN', { hour12: false });
    } catch {
      return String(ts);
    }
  }

  function normalizePluginName(name) {
    const n = String(name || '').trim().toLowerCase();
    if (n === 'astrbot' || n === 'group_context') return 'group_context';
    return n;
  }

  function listHas(list, name) {
    if (!Array.isArray(list)) return false;
    return list.includes(name) || list.includes('*');
  }

  // ------------------------------ Bridge 与 API 封装 ------------------------------
  function whenBridgeReady(cb, timeoutMs = 5000) {
    const started = Date.now();
    let finished = false;

    const tryBridge = async () => {
      if (finished) return true;
      const bridge = window.AstrBotPluginView || window.AstrBotPluginPage;
      if (bridge) {
        try {
          if (typeof bridge.ready === 'function') await bridge.ready();
          finished = true;
          state.bridge = bridge;
          state.mode = 'bridge';
          cb('bridge', bridge);
          return true;
        } catch (err) {
          console.warn('[PaperGate] bridge.ready() 失败:', err);
        }
      }
      return false;
    };

    tryBridge().then((ok) => {
      if (ok || finished) return;
      const timer = setInterval(async () => {
        if (finished || (await tryBridge())) {
          clearInterval(timer);
          return;
        }
        if (Date.now() - started >= timeoutMs) {
          finished = true;
          clearInterval(timer);
          state.mode = 'unavailable';
          cb('unavailable', null);
        }
      }, 100);
    });
  }

  function cleanParams(params) {
    const out = {};
    for (const [k, v] of Object.entries(params || {})) {
      if (v === undefined || v === null || v === '') continue;
      out[k] = v;
    }
    return out;
  }

  async function directFetch(method, endpoint, paramsOrBody) {
    const token = localStorage.getItem('token');
    if (!token) {
      throw new Error('未获取到登录 Token，请在 AstrBot WebUI 内打开本面板');
    }
    const ep = String(endpoint || '').replace(/^\/+/, '');
    let url = `${API_BASE}/${ep}`;
    const headers = { Authorization: `Bearer ${token}` };
    const opts = { method, headers };
    if (method === 'GET') {
      const qs = new URLSearchParams(cleanParams(paramsOrBody)).toString();
      if (qs) url += `?${qs}`;
    } else {
      headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(paramsOrBody || {});
    }
    const resp = await fetch(url, opts);
    let body = null;
    try {
      body = await resp.json();
    } catch {
      throw new Error(`HTTP ${resp.status}：响应不是有效 JSON`);
    }
    if (!resp.ok || body?.status === 'error') {
      throw new Error(body?.message || `请求失败 (HTTP ${resp.status})`);
    }
    return unwrap(body);
  }

  async function apiGet(endpoint, params = {}) {
    if (state.bridge) {
      return unwrap(await state.bridge.apiGet(endpoint, cleanParams(params)));
    }
    if (state.mode === 'direct' || state.mode === 'unavailable') {
      return directFetch('GET', endpoint, params);
    }
    throw new Error('Bridge 尚未就绪');
  }

  async function apiPost(endpoint, body = {}) {
    if (state.bridge) {
      return unwrap(await state.bridge.apiPost(endpoint, body));
    }
    if (state.mode === 'direct' || state.mode === 'unavailable') {
      return directFetch('POST', endpoint, body);
    }
    throw new Error('Bridge 尚未就绪');
  }

  function errText(err) {
    if (!err) return '未知错误';
    return String(err.message || err);
  }

  // ------------------------------ Toast & 确认弹窗 ------------------------------
  function showToast(message, type = 'success') {
    const stack = $('#toast-stack');
    const el = document.createElement('div');
    el.className = `toast toast-${type}`;
    const iconWrap = document.createElement('span');
    iconWrap.innerHTML = icon(type === 'error' ? 'alert' : type === 'info' ? 'info' : 'check');
    const body = document.createElement('div');
    body.className = 'toast-body';
    body.textContent = String(message || '');
    el.append(iconWrap, body);
    stack.appendChild(el);
    setTimeout(() => {
      el.style.opacity = '0';
      el.style.transition = 'opacity 0.25s';
      setTimeout(() => el.remove(), 260);
    }, type === 'error' ? 6000 : 3600);
  }

  let modalResolve = null;
  function confirmDialog({ title, message, confirmText = '确认', danger = false }) {
    const root = $('#modal-root');
    root.innerHTML = '';
    if (modalResolve) {
      modalResolve(false);
      modalResolve = null;
    }

    const backdrop = document.createElement('div');
    backdrop.className = 'modal-backdrop';
    const modal = document.createElement('div');
    modal.className = 'modal';
    modal.setAttribute('role', 'dialog');
    modal.setAttribute('aria-modal', 'true');

    const head = document.createElement('div');
    head.className = 'modal-head';
    const iconBox = document.createElement('div');
    iconBox.className = `modal-icon${danger ? ' danger' : ''}`;
    iconBox.innerHTML = icon(danger ? 'trash' : 'alert');
    const h3 = document.createElement('h3');
    h3.className = 'modal-title';
    h3.textContent = title || '请确认操作';
    head.append(iconBox, h3);

    const p = document.createElement('p');
    p.className = 'modal-msg';
    p.textContent = message || '';

    const actions = document.createElement('div');
    actions.className = 'modal-actions';
    const cancelBtn = document.createElement('button');
    cancelBtn.className = 'btn btn-secondary';
    cancelBtn.textContent = '取消';
    const okBtn = document.createElement('button');
    okBtn.className = `btn ${danger ? 'btn-danger' : 'btn-primary'}`;
    okBtn.textContent = confirmText;

    const close = (result) => {
      root.innerHTML = '';
      document.removeEventListener('keydown', onKey);
      const r = modalResolve;
      modalResolve = null;
      if (r) r(result);
    };
    const onKey = (e) => {
      if (e.key === 'Escape') close(false);
    };

    cancelBtn.addEventListener('click', () => close(false));
    okBtn.addEventListener('click', () => close(true));
    backdrop.addEventListener('click', (e) => {
      if (e.target === backdrop) close(false);
    });
    document.addEventListener('keydown', onKey);

    actions.append(cancelBtn, okBtn);
    modal.append(head, p, actions);
    backdrop.appendChild(modal);
    root.appendChild(backdrop);
    cancelBtn.focus();

    return new Promise((resolve) => {
      modalResolve = resolve;
    });
  }

  function withBtnLoading(btn, promise) {
    if (!btn) return promise;
    const original = btn.innerHTML;
    const wasDisabled = btn.disabled;
    btn.disabled = true;
    btn.innerHTML = `<span class="spinner"></span><span>处理中…</span>`;
    return Promise.resolve(promise).finally(() => {
      btn.disabled = wasDisabled;
      btn.innerHTML = original;
    });
  }

  // ------------------------------ 数据加载器 ------------------------------
  function loadOverview(force = false, params = {}) {
    const isDefaultPreview = !params.group_id && !params.umo;
    if (!force && state.overview.data && isDefaultPreview) {
      if (state.overview.data.policy) state.policy = state.overview.data.policy;
      if (state.overview.data.known_groups) state.knownGroups = state.overview.data.known_groups;
      return Promise.resolve(state.overview.data);
    }
    if (!force && inflight.has('overview')) return inflight.get('overview');
    state.overview.loading = true;
    const p = apiGet('overview', params)
      .then((data) => {
        const prevGroupNames = state.overview.data?.group_names;
        state.overview.data = data || {};
        if (data?.group_names) {
          state.overview.data.group_names = { ...(prevGroupNames || {}), ...data.group_names };
        } else if (prevGroupNames) {
          state.overview.data.group_names = prevGroupNames;
        }
        if (data?.policy) state.policy = data.policy;
        if (data?.known_groups) state.knownGroups = data.known_groups || {};
        state.overview.error = null;
        state.overview.loaded = true;
        return state.overview.data;
      })
      .catch((err) => {
        state.overview.error = errText(err);
        throw err;
      })
      .finally(() => {
        state.overview.loading = false;
        inflight.delete('overview');
      });
    inflight.set('overview', p);
    return p;
  }

  function getPolicy() {
    const ovPolicy = state.overview.data?.policy;
    const base = ovPolicy || state.policy || {};
    return {
      default_group_mode: base.default_group_mode === 'normal' ? 'normal' : (base.default_group_mode === 'silent' ? 'silent' : 'normal'),
      private_default_brain: base.private_default_brain !== false,
    };
  }

  function knownGroupsSorted() {
    const entries = Object.entries(state.knownGroups || {}).map(([gid, info]) => ({
      gid: String(gid),
      platform: String(info?.platform || '').trim(),
      last_seen: Number(info?.last_seen || 0),
    }));
    return entries.sort((a, b) => b.last_seen - a.last_seen);
  }

  // 把 scopeOv 等接口返回的 group_names 合并进全局 overview，避免切换群号后丢群名
  function mergeGroupNames(data) {
    const names = data?.group_names;
    if (!names || typeof names !== 'object' || Array.isArray(names)) return false;
    if (!state.overview.data || typeof state.overview.data !== 'object') {
      state.overview.data = {};
    }
    const prev = state.overview.data.group_names;
    const target = prev && typeof prev === 'object' && !Array.isArray(prev) ? { ...prev } : {};
    let changed = false;
    for (const [gid, raw] of Object.entries(names)) {
      const text = String(raw == null ? '' : raw).trim();
      if (text && target[gid] !== text) {
        target[gid] = text;
        changed = true;
      }
    }
    state.overview.data.group_names = target;
    return changed;
  }

  function groupNameOf(gid) {
    const key = String(gid == null ? '' : gid).trim();
    if (!key) return '';
    const pick = (v) => (typeof v === 'string' && v.trim() ? v.trim() : '');
    const ovData = state.overview.data || {};
    return (
      pick(ovData.group_names?.[key]) ||
      pick(state.overview.group_names?.[key]) ||
      pick(ovData.known_groups?.[key]?.label) ||
      pick(state.knownGroups?.[key]?.label) ||
      pick(state.rules.scopeOv?.group_names?.[key]) ||
      pick(state.rules.scopeOv?.known_groups?.[key]?.label) ||
      ''
    );
  }

  // 纯文本「群名（群号）」；无群名时回退纯群号
  function groupLabel(gid) {
    const key = String(gid == null ? '' : gid).trim();
    const name = groupNameOf(key);
    return name ? `${name}（${key}）` : key;
  }

  // datalist option 的 value 保持纯群号，显示文本带群名
  function formatGroupOption(gid) {
    const key = String(gid == null ? '' : gid).trim();
    return `<option value="${esc(key)}">${esc(groupLabel(key))}</option>`;
  }

  function renderScopeGroupHintHTML(gid) {
    const key = String(gid || '').trim();
    if (!key) return '';
    const name = groupNameOf(key);
    if (name) {
      return `<span class="scope-group-name-badge badge badge-primary" title="${esc(groupLabel(key))}">${icon('users')}<span class="scope-group-name-text">群名：${esc(name)}</span><span class="scope-group-name-gid mono">（${esc(key)}）</span></span>`;
    }
    return `<span class="scope-group-name-unknown small muted">未知群名（可直接输入群号）</span>`;
  }

  function groupInlineSuffixHTML(type, id) {
    if (type !== 'group' || !id) return '';
    const name = groupNameOf(id);
    return name ? ` <span class="group-inline-name" title="${esc(groupLabel(id))}">（${esc(name)}）</span>` : '';
  }

  function refreshGroupNameUI() {
    const rulesDl = $('#rules-group-datalist');
    if (rulesDl) rulesDl.innerHTML = buildGroupDatalistOptions();
    const ovDl = $('#ov-group-datalist');
    if (ovDl) ovDl.innerHTML = buildGroupDatalistOptions();
    const kbDl = $('#kb-group-datalist');
    if (kbDl) kbDl.innerHTML = buildGroupDatalistOptions();
    if (state.tab === 'kb' && state.kb.loaded) renderKbGroupKnownChips();
    const hint = $('#rules-scope-group-name');
    if (hint) hint.innerHTML = renderScopeGroupHintHTML(state.rules.scopeGroup);
    const ovHint = $('#ov-preview-group-name');
    if (ovHint) ovHint.innerHTML = renderScopeGroupHintHTML(state.overview.previewGroup);
  }

  function buildGroupDatalistOptions() {
    const set = new Set(knownGroupsSorted().map((g) => g.gid));
    Object.keys(state.overview.data?.group_names || {}).forEach((g) => { if (g) set.add(String(g)); });
    const r = state.rules.data || {};
    Object.keys(r.group_rules || {}).forEach((g) => set.add(g));
    Object.keys(r.group_admins || {}).forEach((g) => set.add(g));
    Object.keys(r.user_blacklist_group || {}).forEach((g) => set.add(g));
    (r.brain_disabled_scopes || []).forEach((s) => {
      if (String(s).startsWith('group:')) set.add(String(s).slice(6));
    });
    const ag = state.air.data?.config?.allowed_groups;
    if (Array.isArray(ag)) ag.forEach((g) => { if (g && g !== '*') set.add(String(g)); });
    return Array.from(set).map((g) => formatGroupOption(g)).join('');
  }

  async function fetchRulesScopeOverview() {
    const { type, id } = currentRuleScope();
    const r = state.rules;
    const key = type === 'group' && id ? `group:${id}` : '';
    if (!key) {
      r.scopeOv = null;
      r.scopeOvKey = '';
      return;
    }
    if (r.scopeOvKey === key && r.scopeOv) return;
    const seq = ++r.scopeOvSeq;
    r.scopeOvLoading = true;
    try {
      const data = await apiGet('overview', { group_id: id });
      if (seq !== r.scopeOvSeq) return;
      r.scopeOv = data || null;
      r.scopeOvKey = key;
      if (data?.policy) state.policy = data.policy;
      if (data?.known_groups) state.knownGroups = data.known_groups;
      if (mergeGroupNames(data)) refreshGroupNameUI();
    } catch (err) {
      if (seq === r.scopeOvSeq) console.warn('[PaperGate] 读取群能力概览失败:', err);
    } finally {
      if (seq === r.scopeOvSeq) r.scopeOvLoading = false;
    }
  }

  async function refreshRulesScopeOverview(force = false) {
    const { type, id } = currentRuleScope();
    const key = type === 'group' && id ? `group:${id}` : '';
    if (!force && state.rules.scopeOvKey === key && state.rules.scopeOv) return;
    if (!key) {
      state.rules.scopeOv = null;
      state.rules.scopeOvKey = '';
      return;
    }
    const seq = ++state.rules.scopeOvSeq;
    state.rules.scopeOvLoading = true;
    try {
      const data = await apiGet('overview', { group_id: id });
      if (seq !== state.rules.scopeOvSeq) return;
      state.rules.scopeOv = data || null;
      state.rules.scopeOvKey = key;
      if (data?.policy) state.policy = data.policy;
      if (data?.known_groups) state.knownGroups = data.known_groups;
      if (mergeGroupNames(data)) refreshGroupNameUI();
    } catch (err) {
      if (seq === state.rules.scopeOvSeq) showToast(errText(err), 'error');
    } finally {
      if (seq === state.rules.scopeOvSeq) state.rules.scopeOvLoading = false;
    }
  }

  function loadRules(force = false) {
    if (!force && state.rules.data) return Promise.resolve(state.rules.data);
    if (!force && inflight.has('rules')) return inflight.get('rules');
    state.rules.loading = true;
    const p = apiGet('rules')
      .then((data) => {
        state.rules.data = data || {};
        state.rules.loaded = true;
        return state.rules.data;
      })
      .finally(() => {
        state.rules.loading = false;
        inflight.delete('rules');
      });
    inflight.set('rules', p);
    return p;
  }

  function updateSidebarStatus() {
    const el = $('#sidebar-status');
    if (!el) return;
    const ov = state.overview.data;
    const brainOn = Boolean(ov?.brain?.enable);
    const guardOn = Boolean(ov?.config?.enable_third_party_guard ?? true);
    const modCount = Array.isArray(ov?.modules) ? ov.modules.length : 0;
    const failCount = ov?.failed_modules ? Object.keys(ov.failed_modules).length : 0;
    const modeText =
      state.mode === 'bridge' ? 'Bridge 已连接' : state.mode === 'direct' ? '直接 API 模式' : '连接中…';

    el.innerHTML = `
      <div class="status-title">
        <span class="status-title-text">运行状态</span>
        <button class="icon-btn" data-action="refresh-all" title="刷新全部状态" aria-label="刷新全部状态">${icon('refresh')}</button>
      </div>
      <div class="status-body">
        <div class="status-row"><span><i class="dot ok"></i>Paper Gate</span><span>${esc(modeText)}</span></div>
        <div class="status-row"><span><i class="dot ${brainOn ? 'ok' : 'off'}"></i>AI 大脑</span><span>${ov ? (brainOn ? '已开启' : '已关闭') : '—'}</span></div>
        <div class="status-row"><span><i class="dot ${guardOn ? 'ok' : 'warn'}"></i>第三方守护</span><span>${ov ? (guardOn ? '拦截中' : '已透传') : '—'}</span></div>
        <div class="status-row"><span><i class="dot ${failCount ? 'err' : 'ok'}"></i>附属模块</span><span>${ov ? `${modCount} 正常 / ${failCount} 失败` : '—'}</span></div>
      </div>`;
  }

  function showBridgeBanner(htmlContent) {
    const banner = $('#bridge-banner');
    banner.hidden = false;
    banner.innerHTML = htmlContent;
  }

  // ------------------------------ 页面切换与刷新 ------------------------------
  function setTab(tab, skipRender = false) {
    if ($('#layered-dialog')?.open) return;
    if (!PAGE_META[tab]) tab = 'overview';
    state.tab = tab;
    syncAirPolling();
    try {
      history.replaceState(null, '', `#${tab}`);
    } catch {}
    $$('.nav-item').forEach((b) => b.classList.toggle('active', b.dataset.tab === tab));
    $('#page-title').textContent = PAGE_META[tab].title;
    $('#page-subtitle').textContent = PAGE_META[tab].subtitle;
    if (!skipRender) {
      renderCurrentPage();
      ensureTabData(tab);
    }
  }

  async function ensureTabData(tab) {
    try {
      if (tab === 'overview') {
        if (!state.overview.data) await loadOverview(true);
        if (!state.rules.data) await loadRules(false);
        renderOverviewResults();
      } else if (tab === 'stats') {
        await loadStats();
      } else if (tab === 'rules') {
        await Promise.all([loadRules(false), loadOverview(false)]);
        await fetchRulesScopeOverview();
        renderRulesPanels();
      } else if (tab === 'modules' && !state.overview.data) {
        await loadOverview(false);
        renderModulesGrid();
      } else if (tab === 'brain') {
        await Promise.all([loadOverview(false), loadRules(false)]);
        renderBrainStaticSections();
        if (!state.brain.personaLoaded && !state.brain.personaLoading) {
          await loadPersona();
        } else {
          renderPersonaEditor();
        }
      } else if (tab === 'memory') {
        if (!state.memory.scopesLoaded) await loadMemoryScopes();
        if (state.memory.subTab === 'long') await loadLongMemory();
        else await loadShortMemory(state.memory.shortUmo || state.memory.shortInput);
      } else if (tab === 'kb') {
        await Promise.all([loadKnowledgeBase(false), loadOverview(false)]);
        // 群名可能晚于知识库返回，避免重绘已开始输入的调试表单。
        refreshKbGroupSubviews();
        const bindings = $('#kb-group-bindings-table');
        if (bindings) bindings.innerHTML = renderKbGroupBindingsTableHTML();
      } else if (tab === 'air') {
        await loadAirReader(false);
        if (!state.overview.data) {
          loadOverview(false)
            .then(() => {
              if (state.tab === 'air') renderAirGroupStatesTable();
            })
            .catch(() => {});
        }
      }
    } catch (err) {
      showToast(errText(err), 'error');
    }
  }

  async function refreshCurrentPage(btn) {
    const task = async () => {
      try {
        if (state.tab === 'overview') {
          await Promise.all([loadOverview(true, currentOverviewParams()), loadRules(true)]);
          renderOverviewResults();
        } else if (state.tab === 'stats') {
          return loadStats();
        } else if (state.tab === 'layered') {
          return renderLayeredPage();
        } else if (state.tab === 'rules') {
          const { type, id } = currentRuleScope();
          const scopeOvPromise = type === 'group' && id
            ? apiGet('overview', { group_id: id }).then((d) => {
              state.rules.scopeOv = d || null;
              state.rules.scopeOvKey = `group:${id}`;
              if (d?.policy) state.policy = d.policy;
              if (d?.known_groups) state.knownGroups = d.known_groups;
              mergeGroupNames(d);
            })
            : Promise.resolve();
          await Promise.all([loadRules(true), loadOverview(true), scopeOvPromise]);
          renderRulesPanels();
        } else if (state.tab === 'modules') {
          await loadOverview(true);
          renderModulesGrid();
        } else if (state.tab === 'brain') {
          await Promise.all([loadOverview(true), loadRules(true), loadPersona()]);
          renderBrainStaticSections();
        } else if (state.tab === 'memory') {
          await loadMemoryScopes(true);
          if (state.memory.subTab === 'long') await loadLongMemory();
          else await loadShortMemory(state.memory.shortUmo || state.memory.shortInput);
        } else if (state.tab === 'kb') {
          await Promise.all([loadKnowledgeBase(true), loadOverview(true)]);
          renderKbContent();
        } else if (state.tab === 'air') {
          await loadAirReader(true);
        }
        updateSidebarStatus();
        showToast('已刷新最新数据');
      } catch (err) {
        showToast(errText(err), 'error');
        renderCurrentPage();
      }
    };
    return btn ? withBtnLoading(btn, task()) : task();
  }

  function renderCurrentPage() {
    updateSidebarStatus();
    const container = $('#page-content');
    if (state.mode === 'unavailable' && !state.overview.data) {
      container.innerHTML = `
        <div class="card">
          <div class="empty-state">
            正在尝试连接 AstrBot Bridge，或点击顶部「启用直接 API 模式」使用登录 Token 直接请求接口。<br>
            若直接打开本页，请确保当前浏览器已在 AstrBot WebUI 登录（localStorage 中存在 token）。
          </div>
        </div>`;
      return;
    }

    if (state.tab === 'overview') return renderOverviewPage();
    if (state.tab === 'stats') return renderStatsPage();
    if (state.tab === 'rules') return renderRulesPage();
    if (state.tab === 'modules') return renderModulesPage();
    if (state.tab === 'brain') return renderBrainPage();
    if (state.tab === 'memory') return renderMemoryPage();
    if (state.tab === 'layered') return renderLayeredPage();
    if (state.tab === 'kb') return renderKnowledgeBasePage();
    if (state.tab === 'air') return renderAirPage();
  }

  function loadingBlock(text = '正在加载数据…') {
    return `<div class="loading-block"><span class="spinner"></span><span>${esc(text)}</span></div>`;
  }

  function emptyBlock(text) {
    return `<div class="empty-state">${esc(text)}</div>`;
  }

  // ------------------------------ 统计中心 ------------------------------
  const sourceNames = new Map(Object.entries({
    chat: '大脑对话', air_judge: '读空气判定', air_reply: '读空气回复', summary: '摘要',
    reflection: '反思', organize: '记忆整理', embedding: '向量化', rerank: '记忆重排序', other: '其他',
  }));
  const statNumber = (value) => Number.isFinite(value) ? value.toLocaleString('zh-CN') : '未上报';

  function renderStatsPage() {
    $('#page-content').innerHTML = `
      <section class="card" id="stats-filters">
        <div class="card-header">
          <h2 class="card-title">${icon('stats')} 统计范围</h2>
          <div class="segmented">${[1, 7, 30].map(days => `
            <button data-action="stats-days" data-days="${days}">${days === 1 ? '今日' : `近 ${days} 天`}</button>`).join('')}
          </div>
        </div>
        <div class="form-grid">
          <label>群<select class="select" name="group"></select></label>
          <label>来源<select class="select" name="source"></select></label>
          <label>模型<select class="select" name="model"></select></label>
        </div>
      </section>
      <div id="stats-results"></div>`;
    syncStatsFilters();
  }

  function syncStatsFilters() {
    const s = state.stats;
    const { groups = [], sources = [], models = [] } = s.filters;
    // 复合键避免跨平台同号串群。某轮无匹配时仍保留当前选项，让用户可以单独撤销。
    const options = {
      group: groups.map(g => JSON.stringify([g.platform, g.group_id])), source: sources, model: models,
    };
    const labels = { group: '全部群与私聊', source: '全部来源', model: '全部模型' };
    for (const el of $$('#stats-filters select')) {
      const key = el.name;
      el.replaceChildren(new Option(labels[key], ''));
      for (const value of new Set([...options[key], s[key]])) {
        if (!value) continue;
        let label = value;
        if (key === 'group') label = JSON.parse(value).join(' · ');
        if (key === 'source') label = sourceNames.get(value) || value;
        el.add(new Option(label, value));
      }
      el.value = s[key];
    }
    for (const btn of $$('#stats-filters button')) {
      const selected = Number(btn.dataset.days) === s.days;
      btn.classList.toggle('active', selected);
      btn.setAttribute('aria-pressed', String(selected));
    }
  }

  async function loadStats() {
    const s = state.stats;
    const seq = ++s.seq;
    const wrap = $('#stats-results');
    if (!wrap) return;
    const [platform, group_id] = s.group ? JSON.parse(s.group) : [];
    syncStatsFilters();
    wrap.innerHTML = loadingBlock('正在读取统计…');
    try {
      const data = await apiGet('stats', { days: s.days, platform, group_id, source: s.source, model: s.model });
      if (seq !== s.seq || !wrap.isConnected) return;
      if (!data?.totals || !['daily', 'sources', 'models', 'groups', 'tools'].every(k => Array.isArray(data[k]))) {
        throw new Error('统计数据不完整');
      }
      s.filters = data.filters || {};
      syncStatsFilters();
      const t = data.totals;
      const n = statNumber;
      if (!t.calls && !t.turns && !t.tool_calls && !t.reported && !data.tools.length) {
        wrap.innerHTML = `<div class="card">${emptyBlock('这个范围内还没有记录，试试更长的时间或减少筛选条件。')}</div>`;
        return;
      }
      const cards = [
        ['已知模型调用', t.calls, `回合 ${n(t.turns)} · 重试 ${n(t.retries)}`],
        ['成功回合', t.success, `错误 ${n(t.errors)} · 超时 ${n(t.timeouts)} · 取消 ${n(t.cancelled)}`],
        ['已知 Token 合计', t.total_tokens, `已上报总 Token 的样本数：${n(t.reported)}`],
        ['工具调用', t.tool_calls, `使用工具 ${n(data.tools.length)} 种`],
      ];
      wrap.innerHTML = `
        <div class="grid-4">${cards.map(([title, value, sub]) => `
          <article class="stat-card"><div class="stat-top">${title}</div>
            <div class="stat-value">${n(value)}</div><div class="stat-sub">${sub}</div></article>`).join('')}
        </div>
        <section class="card">
          <div class="form-row"><strong>已知 Token</strong> 输入 ${n(t.input_tokens)} · 输出 ${n(t.output_tokens)} · 缓存 ${n(t.cached_tokens)}</div>
          <p class="card-desc">未上报不等于 0。只统计已上报的数值，不能作为完整账单。缓存单列，不重复计入合计。</p>
        </section>
        ${statsBreakdown('每日趋势', data.daily, 'daily')}
        <div class="grid-2">
          ${statsBreakdown('来源分布', data.sources, 'sources')}
          ${statsBreakdown('模型分布', data.models, 'models')}
          ${statsBreakdown('群分布', data.groups, 'groups')}
          ${statsBreakdown('工具分布', data.tools, 'tools')}
        </div>`;
    } catch (err) {
      if (seq !== s.seq || !wrap.isConnected) return;
      wrap.innerHTML = `<div class="card form-row" role="alert">统计读取失败：${esc(errText(err))}
        <button class="btn btn-secondary" data-action="stats-retry">重试</button></div>`;
    }
  }

  function statsBreakdown(title, rows, kind) {
    const tools = kind === 'tools';
    // 调用次数可能未上报，用始终有记录的回合数比较活跃度。
    const measure = tools ? 'count' : 'turns';
    const peak = rows.reduce((max, r) => Math.max(max, Number(r[measure]) || 0), 1);
    const sorted = kind === 'daily' ? rows : [...rows].sort((a, b) => b[measure] - a[measure]);
    return `<section class="card stats-breakdown">
      <h3 class="card-title">${title}</h3><p class="card-desc">横条表示${tools ? '工具调用次数' : '回合数'}</p>
      <div class="stats-rows">${sorted.map(r => {
        const name = kind === 'sources' ? sourceNames.get(r.name) || r.name : r.name;
        const count = r[measure];
        const width = Number.isFinite(count) ? 100 * count / peak : 0;
        return `<div class="stats-row">
          <strong>${esc(name)}</strong><span>${statNumber(count)}${tools ? ' 次' : ' 回合'}</span>
          <div class="stats-bar" aria-hidden="true"><div style="width:${width}%"></div></div>
          ${tools ? '' : `<span class="small muted">调用：${statNumber(r.calls)} · 已知 Token：${statNumber(r.total_tokens)} · 已上报样本：${statNumber(r.reported)}</span>`}
        </div>`;
      }).join('') || emptyBlock('暂无记录')}</div></section>`;
  }

  // ------------------------------ 全局默认策略卡片 ------------------------------
  function renderPolicyBannerHTML(variant = 'card') {
    const policy = getPolicy();
    const isSilent = policy.default_group_mode === 'silent';
    const privateOn = policy.private_default_brain;
    const isCompact = variant === 'compact';

    return `
      <div class="policy-banner ${isSilent ? 'policy-banner-safe' : 'policy-banner-warn'} ${isCompact ? 'policy-banner-compact' : ''}" id="policy-banner-${variant}">
        <div class="policy-banner-icon ${isSilent ? '' : 'warn'}">${icon(isSilent ? 'shield' : 'alert')}</div>
        <div class="policy-banner-main">
          <div class="policy-banner-title-row">
            <strong class="policy-banner-title">${isSilent ? '默认全群静默已启用' : '当前为默认放行模式（未配置的群可能回复消息）'}</strong>
            <span class="badge ${isSilent ? 'badge-success' : 'badge-warn'}">${isSilent ? '新群默认全静默' : '默认放行'}</span>
          </div>
          ${isSilent
            ? `<p class="policy-banner-desc">所有未单独配置的群一律不回复（大脑、插件、默认 LLM 均关闭，连管理员也不豁免；<span class="mono">/gate</span> 管理指令始终可用）。私聊默认${privateOn ? '开启大脑回复' : '回复已关闭（见右侧私聊开关）'}。</p>`
            : `<p class="policy-banner-desc">未单独配置的群将按全局黑白名单规则放行，可能触发大脑或第三方插件回复。建议开启全群默认静默，再按需为每个群授权。</p>`}
          <div class="policy-banner-controls">
            ${isSilent
              ? `<div class="policy-switch-mini">
                   <span class="small muted">切回默认放行</span>
                   <label class="switch">
                     <input type="checkbox" data-change="toggle-default-group-mode" ${isSilent ? 'checked' : ''} aria-label="默认全群静默开关">
                     <span class="switch-slider"></span>
                   </label>
                 </div>`
              : `<button class="btn btn-primary btn-sm" data-action="enable-silent-policy">${icon('shield')} 一键开启全群默认静默</button>`}
            <div class="policy-switch-mini">
              <span class="small">私聊默认回复</span>
              <label class="switch">
                <input type="checkbox" data-change="toggle-private-default-brain" ${privateOn ? 'checked' : ''} aria-label="私聊默认回复">
                <span class="switch-slider"></span>
              </label>
            </div>
          </div>
        </div>
      </div>`;
  }

  function refreshPolicyBanners() {
    const rulesSlot = $('#rules-policy-banner');
    if (rulesSlot) rulesSlot.innerHTML = renderPolicyBannerHTML('rules');
    const ovSlot = $('#ov-policy-banner');
    if (ovSlot) ovSlot.innerHTML = renderPolicyBannerHTML('compact');
    const ovPolicyLine = $('#ov-gate-policy-line');
    if (ovPolicyLine) {
      const isSilent = getPolicy().default_group_mode === 'silent';
      ovPolicyLine.innerHTML = isSilent
        ? `新群默认策略：<strong class="policy-safe-text">全群静默（需按群授权）</strong>`
        : `新群默认策略：<strong class="policy-warn-text">默认放行</strong>`;
    }
  }

  async function applyDefaultPolicy(body, confirmCfg) {
    if (confirmCfg) {
      const ok = await confirmDialog(confirmCfg);
      if (!ok) {
        refreshPolicyBanners();
        return;
      }
    }
    try {
      await postRulesUpdate({ action: 'set_default_policy', ...body }, null);
      state.policy = { ...getPolicy(), ...body };
      showToast(body.default_group_mode === 'silent'
        ? '已开启默认全群静默（未配置的群一律不回复）'
        : body.default_group_mode === 'normal'
          ? '已切换为默认放行模式'
          : `私聊默认大脑回复已${body.private_default_brain ? '开启' : '关闭'}`);
      await loadOverview(true);
      refreshPolicyBanners();
      if (state.tab === 'rules') {
        refreshRulesScopeOverview(true).then(() => renderRulesPanels());
      }
      updateSidebarStatus();
    } catch (err) {
      showToast(errText(err), 'error');
      refreshPolicyBanners();
    }
  }

  async function applyScopeItem(item, enabled, inputEl) {
    const { type, id } = currentRuleScope();
    if (type !== 'group' || !id) {
      if (inputEl) inputEl.checked = !enabled;
      return showToast('请先选择或输入群号', 'info');
    }
    const gid = String(id);
    const prevChecked = !enabled;
    if (inputEl) inputEl.disabled = true;
    try {
      await postRulesUpdate(
        { action: 'set_scope_item', scope_type: 'group', scope_id: gid, item: String(item), enabled: Boolean(enabled) },
        `已${enabled ? '开启' : '关闭'}「${item}」`
      );
      // 串行拉取该群的最新预览，避免切换期间旧响应覆盖新状态
      await refreshRulesScopeOverview(true);
      await loadOverview(true);
      refreshPolicyBanners();
      if (state.tab === 'rules') renderRulesPanels();
      updateSidebarStatus();
    } catch (err) {
      if (inputEl) inputEl.checked = prevChecked;
      showToast(errText(err), 'error');
    } finally {
      if (inputEl) inputEl.disabled = false;
    }
  }

  // ==========================================================================
  // 1. 总览 Overview
  // ==========================================================================
  function currentOverviewParams() {
    const o = state.overview;
    if (o.previewType === 'group' && o.previewGroup.trim()) return { group_id: o.previewGroup.trim() };
    if (o.previewType === 'umo' && o.previewUmo.trim()) return { umo: o.previewUmo.trim() };
    return {};
  }

  function renderOverviewPage() {
    const container = $('#page-content');
    container.innerHTML = `
      <div id="ov-policy-banner">${state.overview.data ? renderPolicyBannerHTML('compact') : ''}</div>
      <div id="ov-stats-wrap">${loadingBlock('正在读取运行概览…')}</div>
      <div class="card">
        <div class="card-header">
          <div>
            <h3 class="card-title">${icon('link')} 当前作用域规则预览</h3>
            <p class="card-desc">实时模拟某个群或会话的生效规则，不会修改任何配置</p>
          </div>
        </div>
        <div class="scope-bar">
          <div class="field-group">
            <label class="field-label" for="ov-preview-type">预览类型</label>
            <select class="select" id="ov-preview-type" data-input="ov-preview-type">
              <option value="global" ${state.overview.previewType === 'global' ? 'selected' : ''}>全局默认规则 (global)</option>
              <option value="group" ${state.overview.previewType === 'group' ? 'selected' : ''}>指定群号规则 (group)</option>
              <option value="umo" ${state.overview.previewType === 'umo' ? 'selected' : ''}>精确会话 UMO (umo)</option>
            </select>
          </div>
          <div class="scope-field" id="ov-preview-group-wrap" ${state.overview.previewType === 'group' ? '' : 'hidden'}>
            <label class="field-label" for="ov-preview-group">群号</label>
            <input class="input" id="ov-preview-group" data-input="ov-preview-group" placeholder="输入群号，如 123456789" value="${esc(state.overview.previewGroup)}" list="ov-group-datalist">
            <div class="scope-group-name-hint" id="ov-preview-group-name">${renderScopeGroupHintHTML(state.overview.previewGroup)}</div>
          </div>
          <div class="scope-field" id="ov-preview-umo-wrap" ${state.overview.previewType === 'umo' ? '' : 'hidden'}>
            <label class="field-label" for="ov-preview-umo">UMO（unified_msg_origin）</label>
            <input class="input" id="ov-preview-umo" data-input="ov-preview-umo" placeholder="如 aiocqhttp:GroupMessage:123456" value="${esc(state.overview.previewUmo)}">
          </div>
          <button class="btn btn-primary" data-action="apply-ov-preview">${icon('search')} 预览生效规则</button>
        </div>
        <datalist id="ov-group-datalist">${buildGroupDatalistOptions()}</datalist>
        <div class="mt-16" id="ov-preview-result"></div>
      </div>

      <div class="card">
        <div class="card-header">
          <div>
            <h3 class="card-title">${icon('grid')} 第三方插件放行速览</h3>
            <p class="card-desc" id="ov-tp-desc">列表中的放行状态对应上方当前预览作用域</p>
          </div>
          <div style="width:250px;max-width:100%">
            <input class="input" data-input="ov-tp-query" placeholder="搜索插件名或显示名…" value="${esc(state.overview.tpQuery)}">
          </div>
        </div>
        <div id="ov-tp-body"></div>
      </div>
    `;
    renderOverviewResults();
  }

  function renderOverviewResults() {
    const statsWrap = $('#ov-stats-wrap');
    if (!statsWrap) return;
    const ov = state.overview.data;
    if (!ov) {
      statsWrap.innerHTML = state.overview.loading
        ? loadingBlock()
        : `<div class="callout callout-warn">${icon('alert')}<div>概览加载失败：${esc(state.overview.error || '未知错误')}</div></div>`;
      return;
    }

    const brainOn = Boolean(ov.brain?.enable);
    const providerId = ov.brain?.provider_id || ov.brain?.chat_provider_id || '未单独指定（用会话默认模型）';
    const guardOn = Boolean(ov.config?.enable_third_party_guard ?? true);
    const mods = Array.isArray(ov.modules) ? ov.modules : [];
    const failed = ov.failed_modules ? Object.keys(ov.failed_modules) : [];
    const stats = ov.memory?.stats || {};
    const ltCount = stats.long_term_count ?? 0;
    const stCount = stats.short_term_sessions ?? 0;

    statsWrap.innerHTML = `
      <div class="grid-4">
        <div class="stat-card">
          <div class="stat-top"><span>大脑全局状态</span><span class="stat-icon">${icon('brain')}</span></div>
          <div class="stat-value"><span class="badge ${brainOn ? 'badge-success' : 'badge-neutral'}">${brainOn ? '已开启' : '已关闭'}</span></div>
          <div class="stat-sub">Provider：${esc(providerId)}</div>
        </div>
        <div class="stat-card">
          <div class="stat-top"><span>门禁拦截模式</span><span class="stat-icon">${icon('shield')}</span></div>
          <div class="stat-value"><span class="badge ${guardOn ? 'badge-primary' : 'badge-warn'}">${guardOn ? '硬拦截开启' : '全部透传'}</span></div>
          <div class="stat-sub">第三方守护：${guardOn ? 'enable_third_party_guard = true' : 'enable_third_party_guard = false'}</div>
          <button type="button" class="policy-stat-link" id="ov-gate-policy-line" data-action="goto-rules" title="点击前往「门禁与群规则」配置">
            ${getPolicy().default_group_mode === 'silent'
              ? '新群默认策略：<strong class="policy-safe-text">全群静默（需按群授权）</strong>'
              : '新群默认策略：<strong class="policy-warn-text">默认放行</strong>'}
          </button>
        </div>
        <div class="stat-card">
          <div class="stat-top"><span>附属模块</span><span class="stat-icon">${icon('grid')}</span></div>
          <div class="stat-value">${mods.length} <span class="small muted" style="font-weight:400">已加载</span>${failed.length ? `<span class="badge badge-danger">${failed.length} 失败</span>` : ''}</div>
          <div class="stat-sub">${failed.length ? `失败：${esc(failed.join('、'))}` : '全部模块加载正常'}</div>
        </div>
        <div class="stat-card">
          <div class="stat-top"><span>记忆库规模</span><span class="stat-icon">${icon('db')}</span></div>
          <div class="stat-value">${esc(ltCount)} <span class="small muted" style="font-weight:400">条长期记忆</span></div>
          <div class="stat-sub">短期活跃会话：${esc(stCount)} 个 · 向量索引：${esc(stats.vector_index_size ?? ltCount)}</div>
        </div>
      </div>`;

    const policySlot = $('#ov-policy-banner');
    if (policySlot) policySlot.innerHTML = renderPolicyBannerHTML('compact');

    // 生效作用域预览
    const previewBox = $('#ov-preview-result');
    const active = ov.active_scope || {};
    const rule = active.rule || state.rules.data?.global_rule || { mode: 'blacklist', plugins: [] };
    const mode = rule.mode === 'whitelist' ? 'whitelist' : 'blacklist';
    const plugins = Array.isArray(rule.plugins) ? rule.plugins : [];
    state.overview.previewLabel = active.scope || (state.overview.previewType === 'global' ? 'global' : '');

    const semanticsText =
      mode === 'whitelist'
        ? '白名单模式：下方列出的名称是本作用域【放行】的功能；未列入的第三方插件、附属模块以及默认大脑闲聊（brain 需显式加入）都会被拦截。'
        : '黑名单模式：下方列出的名称是本作用域【禁用】的功能；未列出的功能默认放行（仍受全局规则与其他开关约束）。';

    previewBox.innerHTML = `
      <div class="callout ${mode === 'whitelist' ? 'callout-warn' : ''} mb-12">
        ${icon('info')}
        <div><strong>名单语义说明：</strong>${esc(semanticsText)}</div>
      </div>
      <div class="form-row mb-12">
        <span class="muted small">生效作用域：</span>
        <span class="badge badge-primary mono">${esc(active.scope || 'global')}</span>
        ${state.overview.previewType === 'group' && (state.overview.previewGroup.trim() || String(active.scope || '').replace(/^group:/, ''))
          ? (() => {
              const gid = state.overview.previewGroup.trim() || String(active.scope || '').replace(/^group:/, '');
              const gn = groupNameOf(gid);
              return gn ? `<span class="badge badge-info scope-group-inline-badge" title="${esc(groupLabel(gid))}">${icon('users')} ${esc(gn)}</span>` : '';
            })()
          : ''}
        <span class="badge ${mode === 'whitelist' ? 'badge-warn' : 'badge-neutral'}">${mode === 'whitelist' ? '白名单模式 (whitelist)' : '黑名单模式 (blacklist)'}</span>
        <span class="muted small">名单项数：${plugins.length}</span>
      </div>
      <div class="chip-list">
        ${plugins.length
          ? plugins.map((p) => `<span class="chip ${mode === 'whitelist' ? 'chip-allow' : 'chip-block'}">${esc(p)}<span class="small muted">${mode === 'whitelist' ? '放行' : '禁用'}</span></span>`).join('')
          : `<span class="muted small">${mode === 'whitelist' ? '白名单为空：当前作用域下普通成员的第三方功能与默认闲聊均会被拦截。' : '黑名单为空：未禁用任何功能。'}</span>`}
      </div>`;

    renderOverviewTpTable();
  }

  function renderOverviewTpTable() {
    const body = $('#ov-tp-body');
    if (!body) return;
    const ov = state.overview.data;
    if (!ov) {
      body.innerHTML = loadingBlock('加载第三方插件…');
      return;
    }
    const q = (state.overview.tpQuery || state.globalSearch || '').trim().toLowerCase();
    const all = Array.isArray(ov.third_party_plugins) ? ov.third_party_plugins : [];
    const filtered = all.filter((p) => {
      if (!q) return true;
      return String(p.name || '').toLowerCase().includes(q) || String(p.display_name || '').toLowerCase().includes(q);
    });
    const canGroupAction = state.overview.previewType === 'group' && Boolean(state.overview.previewGroup.trim());

    if (!filtered.length) {
      body.innerHTML = emptyBlock(all.length ? '没有匹配的第三方插件' : '当前没有已安装的第三方插件');
      return;
    }

    body.innerHTML = `
      <div class="table-wrap">
        <table class="pg-table">
          <thead><tr><th>插件</th><th>运行状态</th><th>预览作用域下状态</th><th>快捷操作</th></tr></thead>
          <tbody>
            ${filtered.map((p) => `
              <tr>
                <td>
                  <div style="font-weight:600">${esc(p.display_name || p.name)}</div>
                  <div class="small muted mono">${esc(p.name)}</div>
                </td>
                <td>
                  <span class="badge ${p.activated ? 'badge-success' : 'badge-neutral'}">${p.activated ? '已激活' : '未激活'}</span>
                  ${p.reserved ? '<span class="badge badge-info">保留插件</span>' : ''}
                </td>
                <td><span class="badge ${p.allowed ? 'badge-success' : 'badge-danger'}">${p.allowed ? '放行可用' : '已拦截'}</span></td>
                <td>
                  ${canGroupAction
                    ? `<div class="row-actions">
                        <button class="btn btn-sm btn-success-soft" data-action="ov-quick-plugin" data-name="${esc(p.name)}" data-allowed="true" ${p.allowed ? 'disabled' : ''}>在本群放行</button>
                        <button class="btn btn-sm btn-danger-soft" data-action="ov-quick-plugin" data-name="${esc(p.name)}" data-allowed="false" ${!p.allowed ? 'disabled' : ''}>在本群禁用</button>
                      </div>`
                    : '<span class="small muted">选择「指定群号规则」后可按群快捷放行/禁用</span>'}
                </td>
              </tr>`).join('')}
          </tbody>
        </table>
      </div>`;
  }

  async function applyOverviewPreview() {
    const o = state.overview;
    const params = currentOverviewParams();
    if (o.previewType === 'group' && !params.group_id) {
      showToast('请输入要预览的群号', 'info');
      return;
    }
    if (o.previewType === 'umo' && !params.umo) {
      showToast('请输入要预览的 UMO', 'info');
      return;
    }
    const btn = $('[data-action="apply-ov-preview"]');
    try {
      await withBtnLoading(btn, loadOverview(true, params));
      renderOverviewResults();
    } catch (err) {
      showToast(errText(err), 'error');
    }
  }

  // ==========================================================================
  // 2. 门禁与群规则 Rules
  // ==========================================================================
  function currentRuleScope() {
    const r = state.rules;
    const type = r.scopeType;
    const id = type === 'global' ? '' : type === 'group' ? r.scopeGroup.trim() : r.scopeUmo.trim();
    return { type, id };
  }

  function renderRulesPage() {
    const container = $('#page-content');
    container.innerHTML = `
      <div id="rules-policy-banner">${renderPolicyBannerHTML('rules')}</div>
      <div class="card">
        <div class="scope-bar">
          <div class="field-group" style="min-width:200px">
            <label class="field-label" for="rules-scope-type">规则作用域</label>
            <select class="select" id="rules-scope-type" data-input="rules-scope-type">
              <option value="global" ${state.rules.scopeType === 'global' ? 'selected' : ''}>全局规则 (global)</option>
              <option value="group" ${state.rules.scopeType === 'group' ? 'selected' : ''}>群号规则 (group)</option>
              <option value="umo" ${state.rules.scopeType === 'umo' ? 'selected' : ''}>精确 UMO 规则 (umo)</option>
            </select>
          </div>
          <div class="scope-field" id="rules-scope-group-wrap" ${state.rules.scopeType === 'group' ? '' : 'hidden'}>
            <label class="field-label" for="rules-scope-group">目标群号</label>
            <input class="input" id="rules-scope-group" data-input="rules-scope-group" list="rules-group-datalist" placeholder="输入群号（支持搜索已有群）" value="${esc(state.rules.scopeGroup)}">
            <div class="scope-group-name-hint" id="rules-scope-group-name">${renderScopeGroupHintHTML(state.rules.scopeGroup)}</div>
          </div>
          <div class="scope-field" id="rules-scope-umo-wrap" ${state.rules.scopeType === 'umo' ? '' : 'hidden'}>
            <label class="field-label" for="rules-scope-umo">目标 UMO</label>
            <input class="input" id="rules-scope-umo" data-input="rules-scope-umo" placeholder="如 aiocqhttp:GroupMessage:123456" value="${esc(state.rules.scopeUmo)}">
          </div>
          <div class="field-group" style="flex:0;min-width:0">
            <button class="btn btn-soft" data-action="apply-rules-scope">${icon('check')} 切换到此作用域</button>
          </div>
        </div>
        <datalist id="rules-group-datalist">${buildGroupDatalistOptions()}</datalist>
        <div id="rules-known-groups">${renderKnownGroupsHTML()}</div>
      </div>
      <div id="rules-panels" style="display:flex;flex-direction:column;gap:18px">
        ${state.rules.data ? '' : loadingBlock('正在加载门禁规则…')}
      </div>
    `;
    if (state.rules.data) renderRulesPanels();
  }

  function renderKnownGroupsHTML() {
    if (state.rules.scopeType !== 'group') return '';
    const all = knownGroupsSorted();
    const expanded = state.rules.knownExpanded;
    const shown = expanded ? all.slice(0, 48) : all.slice(0, 12);
    const currentGid = state.rules.scopeGroup.trim();
    return `
      <div class="known-groups-box">
        <div class="known-groups-head">
          <span class="field-label" style="margin:0">${icon('users')} 已知活跃群（点击直接切换）</span>
          <div class="form-row" style="gap:8px">
            <span class="small muted">${all.length ? `共 ${all.length} 个最近收到过消息的群` : '机器人收到群消息后，这里会自动出现对应群号'}</span>
            ${all.length > 12 ? `<button type="button" class="btn btn-sm btn-ghost" data-action="toggle-known-groups">${expanded ? '收起' : `展开更多（+${all.length - 12}）`}</button>` : ''}
          </div>
        </div>
        ${all.length
          ? `<div class="chip-list mt-8">
              ${shown.map((g) => `
                <button type="button" class="known-group-chip ${g.gid === currentGid ? 'active' : ''}" data-action="pick-known-group" data-gid="${esc(g.gid)}" title="${esc(groupLabel(g.gid))} · 最近活跃：${esc(fmtTime(g.last_seen))}">
                  ${groupNameOf(g.gid) ? `<span class="kg-name">${esc(groupNameOf(g.gid))}</span> <span class="kg-gid mono">${esc(g.gid)}</span>` : `<span class="kg-gid mono">${esc(g.gid)}</span>`}
                  ${g.platform ? `<span class="known-group-platform">${esc(g.platform)}</span>` : ''}
                  ${(state.rules.data?.group_rules || {})[g.gid] ? '<i class="dot ok" title="已配置独立规则"></i>' : ''}
                </button>`).join('')}
            </div>`
          : ''}
        ${renderGroupRulesSummaryHTML()}
      </div>`;
  }

  function renderGroupRulesSummaryHTML() {
    if (state.rules.scopeType !== 'group') return '';
    const groupRules = state.rules.data?.group_rules || {};
    const gids = Object.keys(groupRules);
    if (!gids.length) return '';
    return `
      <div class="group-rules-summary mt-8">
        <span class="small muted">已配置群规则（${gids.length}）：</span>
        <div class="chip-list mt-4">
          ${gids.map((gid) => {
            const name = groupNameOf(gid);
            const modeText = groupRules[gid]?.mode === 'whitelist' ? '白名单' : '黑名单';
            return `<button type="button" class="badge ${gid === state.rules.scopeGroup.trim() ? 'badge-primary' : 'badge-neutral'} group-rule-bucket-chip" data-action="pick-known-group" data-gid="${esc(gid)}" title="${esc(groupLabel(gid))} · ${modeText}模式">
              ${name ? `<span class="group-rule-bucket-name">${esc(name)}</span><span class="mono group-rule-bucket-gid">${esc(gid)}</span>` : `<span class="mono">${esc(gid)}</span>`}
              <span class="muted group-rule-bucket-mode">${modeText}</span>
            </button>`;
          }).join('')}
        </div>
      </div>`;
  }

  function selectGroupScope(gid) {
    state.rules.scopeType = 'group';
    state.rules.scopeGroup = String(gid || '').trim();
    const typeSel = $('#rules-scope-type');
    if (typeSel) typeSel.value = 'group';
    const groupWrap = $('#rules-scope-group-wrap');
    if (groupWrap) groupWrap.hidden = false;
    const umoWrap = $('#rules-scope-umo-wrap');
    if (umoWrap) umoWrap.hidden = true;
    const groupInput = $('#rules-scope-group');
    if (groupInput) groupInput.value = state.rules.scopeGroup;
    const groupNameHint = $('#rules-scope-group-name');
    if (groupNameHint) groupNameHint.innerHTML = renderScopeGroupHintHTML(state.rules.scopeGroup);
    const kgWrap = $('#rules-known-groups');
    if (kgWrap) kgWrap.innerHTML = renderKnownGroupsHTML();
  }

  function scopeRuleInfo(rules, type, id) {
    const globalRule = rules.global_rule || { mode: 'blacklist', plugins: [] };
    if (type === 'global') {
      return { rule: globalRule, exists: true, inheritedMode: false, label: 'global' };
    }
    const bucket = type === 'group' ? (rules.group_rules || {}) : (rules.umo_rules || {});
    const found = bucket[id];
    const groupText = type === 'group' && groupNameOf(id) ? `group:${groupLabel(id)}` : `${type}:${id}`;
    if (found) return { rule: found, exists: true, inheritedMode: false, label: groupText };
    return {
      rule: { mode: globalRule.mode || 'blacklist', plugins: [] },
      exists: false,
      inheritedMode: true,
      label: id ? groupText : type,
    };
  }

  function isImplicitSilentGroup(rules, type, id, scopeActive) {
    if (type !== 'group' || !id) return false;
    if (scopeActive && scopeActive.is_implicit_silent !== undefined) {
      return Boolean(scopeActive.is_implicit_silent);
    }
    const bucket = (rules && rules.group_rules) || {};
    return !bucket[id] && getPolicy().default_group_mode === 'silent';
  }

  // 本地推算指定群作用域下某项能力的放行状态（普通成员视角，排除 protected/管理员豁免）
  function computeScopeRuleItemStatus(rule, itemName, opts = {}) {
    const name = normalizePluginName(itemName);
    const mode = rule && rule.mode === 'whitelist' ? 'whitelist' : 'blacklist';
    const plugins = Array.isArray(rule && rule.plugins) ? rule.plugins : [];
    const matched = listHas(plugins, name);
    let allowed = mode === 'whitelist' ? matched : !matched;
    if (opts.implicitSilent) allowed = false;
    if (name === 'brain' && opts.brainDisabled) allowed = false;
    if (name !== 'brain' && name !== 'paper_gate' && opts.protectedSet && opts.protectedSet.has(name) && !opts.implicitSilent) {
      allowed = true;
    }
    if (name === 'builtin_commands' && !opts.implicitSilent) allowed = true;
    return { allowed, mode, matched };
  }

  function computeItemStatus(rules, type, id, name) {
    const n = normalizePluginName(name);
    const globalRule = rules.global_rule || { mode: 'blacklist', plugins: [] };
    const gIn = listHas(globalRule.plugins, n);
    const globalAllowed = globalRule.mode === 'whitelist' ? gIn : !gIn;

    if (type === 'global') {
      return { allowed: globalAllowed, origin: '全局规则', originClass: 'badge-primary' };
    }
    if (!id) return { allowed: globalAllowed, origin: '继承全局', originClass: 'badge-neutral' };

    const bucket = type === 'group' ? (rules.group_rules || {}) : (rules.umo_rules || {});
    const local = bucket[id];
    // 隐式静默群：无论黑白名单形式，普通成员一律不放行（paper_gate/builtin 防自锁除外）
    const silent = isImplicitSilentGroup(rules, type, id, type === 'group' && state.rules.scopeOvKey === `group:${id}` ? state.rules.scopeOv?.active_scope : null);
    const protectedSet = new Set((rules.protected_plugins || []).map((p) => normalizePluginName(p)));
    protectedSet.add('paper_gate');

    const disabledSet = new Set(rules.brain_disabled_scopes || []);
    const brainDisabled = disabledSet.has(`group:${id}`) || (type === 'group' && disabledSet.has(`umo:${id}`));
    const brainGlobalOn = Boolean(state.overview.data?.brain?.enable ?? state.rules.scopeOv?.brain?.enable ?? true);

    // 若已有旧的 group_capabilities 简档且与当前桶并存，以桶规则为主展示
    if (local) {
      const r = computeScopeRuleItemStatus(local, n, { implicitSilent: silent, brainDisabled: brainDisabled || (n === 'brain' && !brainGlobalOn), protectedSet });
      const localIn = listHas(local.plugins, n);
      return {
        allowed: r.allowed,
        origin: localIn ? (type === 'group' ? '本群设置' : '本会话设置') : '本群名单未列入',
        originClass: localIn ? 'badge-warn' : 'badge-neutral',
      };
    }

    if (silent) {
      return { allowed: n === 'paper_gate' || n === 'builtin_commands', origin: '默认全群静默', originClass: 'badge-info' };
    }
    return { allowed: globalAllowed, origin: '继承全局', originClass: 'badge-neutral' };
  }

  function renderRulesPanels() {
    const wrap = $('#rules-panels');
    if (!wrap) return;
    const rules = state.rules.data;
    const ov = state.overview.data;
    if (!rules) {
      wrap.innerHTML = loadingBlock('正在加载门禁规则…');
      return;
    }

    const { type, id } = currentRuleScope();
    const scopeReady = type === 'global' || Boolean(id);
    const info = scopeRuleInfo(rules, type, id);
    const mode = info.rule.mode === 'whitelist' ? 'whitelist' : 'blacklist';
    const scopeKey = type === 'global' ? '' : `${type}:${id}`;
    const disabledScopes = rules.brain_disabled_scopes || [];
    const brainDisabledHere = scopeKey ? disabledScopes.includes(scopeKey) : false;
    const brainGlobalOn = Boolean(ov?.brain?.enable);
    const scopeNoun = type === 'group' ? '本群' : '本会话';
    const listNoun = type === 'global' ? '全局名单' : type === 'group' ? '本群名单' : '该会话名单';

    const modeExplanation = mode === 'whitelist'
      ? `当前为白名单模式：${listNoun}内的功能对普通成员放行，未列入的第三方功能与默认 LLM 闲聊均被拦截；大脑需显式加入白名单（放行 brain）才会回复。`
      : `当前为黑名单模式：${listNoun}内的功能会被禁用，其余功能默认放行；注意大脑是否开启还受「大脑与人设」全局开关和单独关闭列表控制。`;

    const admins = (type === 'group' && id && rules.group_admins?.[id]) || [];
    const globalUb = rules.user_blacklist_global || [];
    const groupUb = (type === 'group' && id && rules.user_blacklist_group?.[id]) || [];

    const scopeOv = type === 'group' && id && state.rules.scopeOvKey === `group:${id}` ? state.rules.scopeOv : null;
    const scopeActive = scopeOv?.active_scope || {};
    const isImplicitSilent = isImplicitSilentGroup(rules, type, id, scopeOv ? scopeActive : null);
    const scopeRule = scopeActive.rule || (type === 'group' && isImplicitSilent ? { mode: 'whitelist', plugins: [] } : info.rule);
    const scopeDisabledSet = new Set(rules.brain_disabled_scopes || []);
    const scopeBrainDisabled = scopeDisabledSet.has(`group:${id}`);
    const protectedSet = new Set((rules.protected_plugins || []).map((p) => normalizePluginName(p)));
    protectedSet.add('paper_gate');

    // 大脑开关：优先 scopeActive.brain_allowed，未就绪时本地按有效桶与关闭名单推算
    let brainOn;
    if (typeof scopeActive.brain_allowed === 'boolean') {
      brainOn = scopeActive.brain_allowed;
    } else if (scopeActive.capabilities && typeof scopeActive.capabilities.brain === 'boolean' && !isImplicitSilent && scopeActive.rule) {
      brainOn = Boolean(scopeActive.capabilities.brain);
    } else {
      brainOn = computeScopeRuleItemStatus(scopeRule, 'brain', { implicitSilent: isImplicitSilent, brainDisabled: scopeBrainDisabled }).allowed;
    }

    // 附属模块列表：优先当前群预览 scopeOv.modules，未加载完前用全局列表骨架 + 本地推算，避免闪错状态
    const globalModules = Array.isArray(ov?.modules) ? ov.modules : [];
    const scopeModules = Array.isArray(scopeOv?.modules) && scopeOv.modules.length ? scopeOv.modules : null;
    const displayModules = scopeModules || globalModules;
    const moduleAllowedMap = new Map();
    if (scopeModules) {
      scopeModules.forEach((m) => {
        const key = normalizePluginName(m.name || m.stem || '');
        if (key && typeof m.allowed === 'boolean') moduleAllowedMap.set(key, m.allowed);
      });
    }
    const moduleTiles = displayModules.map((m) => {
      const mName = m.name || m.stem || m.display_name || '';
      if (!mName) return '';
      const norm = normalizePluginName(mName);
      const fallback = computeScopeRuleItemStatus(scopeRule, mName, { implicitSilent: isImplicitSilent, protectedSet }).allowed;
      const allowed = moduleAllowedMap.has(norm) ? moduleAllowedMap.get(norm) : fallback;
      const desc = m.description || (m.version ? `版本 v${m.version}` : '附属模块');
      const subText = m.description ? `${mName} · ${m.description}` : mName;
      return `
        <div class="capability-tile capability-tile-module ${allowed ? 'on' : ''}">
          <div class="capability-tile-icon module">${icon('puzzle')}</div>
          <div class="capability-tile-body">
            <div class="capability-tile-title">${esc(m.display_name || mName)}</div>
            <div class="capability-tile-sub mono">${esc(mName)}</div>
            <div class="capability-tile-desc ellipsis" title="${esc(desc)}">${esc(desc)}</div>
          </div>
          <label class="switch">
            <input type="checkbox" data-change="toggle-group-capability" data-capability="item" data-item="${esc(mName)}" ${allowed ? 'checked' : ''} ${!scopeReady ? 'disabled' : ''} aria-label="${esc(m.display_name || mName)}">
            <span class="switch-slider"></span>
          </label>
        </div>`;
    }).join('');

    // 第三方独立插件：优先 scopeOv 的实时 allowed，否则本地推算；统计已放行 X / N
    const globalTp = Array.isArray(ov?.third_party_plugins) ? ov.third_party_plugins : [];
    const scopeTp = Array.isArray(scopeOv?.third_party_plugins) ? scopeOv.third_party_plugins : null;
    const displayTp = scopeTp || globalTp;
    const tpAllowedMap = new Map();
    if (scopeTp) {
      scopeTp.forEach((p) => {
        const key = normalizePluginName(p.name || '');
        if (key && typeof p.allowed === 'boolean') tpAllowedMap.set(key, p.allowed);
      });
    }
    let tpAllowedCount = 0;
    const tpNames = new Set();
    displayTp.forEach((p) => {
      const pName = normalizePluginName(p.name || '');
      if (!pName || pName === 'paper_gate' || tpNames.has(pName)) return;
      tpNames.add(pName);
      const fallback = computeScopeRuleItemStatus(scopeRule, pName, { implicitSilent: isImplicitSilent, protectedSet }).allowed;
      const allowed = tpAllowedMap.has(pName) ? tpAllowedMap.get(pName) : fallback;
      if (allowed) tpAllowedCount += 1;
    });
    const tpTotal = tpNames.size;
    const enabledCount = (brainOn ? 1 : 0) + displayModules.filter((m) => {
      const mName = normalizePluginName(m.name || m.stem || '');
      if (!mName) return false;
      const fallback = computeScopeRuleItemStatus(scopeRule, mName, { implicitSilent: isImplicitSilent, protectedSet }).allowed;
      return moduleAllowedMap.has(mName) ? moduleAllowedMap.get(mName) : fallback;
    }).length + tpAllowedCount;

    wrap.innerHTML = `
      ${!scopeReady ? `<div class="callout callout-warn">${icon('alert')}<div>请先输入${type === 'group' ? '群号' : 'UMO'}，再配置此作用域的规则。</div></div>` : ''}

      ${type === 'group' && id ? `
        <div class="card capability-card">
          <div class="card-header">
            <div>
              <h3 class="card-title">${icon('shield')} 本群能力快捷开关</h3>
              <p class="card-desc">当前群：<span class="mono">${esc(id)}</span>${groupInlineSuffixHTML(type, id)} · 各项能力独立授权，互不串味，立即生效</p>
            </div>
            <div class="card-actions">
              ${isImplicitSilent
                ? `<span class="badge badge-info implicit-silent-badge">${icon('shield')} 未配置 · 默认全群静默中（该群任何消息都不会触发回复）</span>`
                : `<span class="badge ${enabledCount > 0 ? 'badge-success' : 'badge-neutral'}">${enabledCount > 0 ? `已开启 ${enabledCount} 项能力` : '未开启任何能力'}</span>`}
              <button class="btn btn-danger-soft btn-sm" data-action="reset-scope" ${!scopeReady ? 'disabled' : ''}>${icon('trash')} 重置此作用域规则</button>
            </div>
          </div>

          <div class="capability-grid capability-grid-brain">
            <div class="capability-tile ${brainOn ? 'on' : ''}">
              <div class="capability-tile-icon brain">${icon('brain')}</div>
              <div class="capability-tile-body">
                <div class="capability-tile-title">大脑对话</div>
                <div class="capability-tile-desc">允许本群通过 @ 或唤醒词触发大脑回复</div>
              </div>
              <label class="switch">
                <input type="checkbox" data-change="toggle-group-capability" data-capability="item" data-item="brain" ${brainOn ? 'checked' : ''} ${!scopeReady ? 'disabled' : ''} aria-label="大脑对话">
                <span class="switch-slider"></span>
              </label>
            </div>
          </div>

          <div class="capability-section">
            <div class="capability-section-title">附属模块（逐个独立授权）</div>
            ${moduleTiles
              ? `<div class="capability-grid capability-grid-modules">${moduleTiles}</div>`
              : `<div class="small muted capability-empty-hint">${ov ? '当前没有已加载的附属模块' : '正在读取附属模块列表…'}</div>`}
          </div>

          <div class="capability-section">
            <div class="capability-section-title">第三方独立插件</div>
            <div class="capability-tile capability-tile-thirdparty ${tpAllowedCount > 0 ? 'on' : ''}">
              <div class="capability-tile-icon plugin">${icon('grid')}</div>
              <div class="capability-tile-body">
                <div class="capability-tile-title">第三方插件（共 ${esc(tpTotal)} 个）</div>
                <div class="capability-tile-desc">当前群已放行 <strong>${esc(tpAllowedCount)}</strong> / ${esc(tpTotal)} 个第三方插件，可在下方矩阵中逐个独立放行或禁用</div>
              </div>
              <button class="btn btn-sm btn-soft" data-action="jump-matrix-thirdparty">${icon('grid')} 在下方矩阵配置第三方插件</button>
            </div>
          </div>

          <div class="field-hint mt-12">所有开关与下方矩阵实时同步：开启任一项会将该项加入本群放行名单；默认静默群首次开启任意能力后即转为按群独立规则。点击右上角「重置此作用域规则」可恢复默认全群静默。</div>
        </div>
      ` : ''}

      <div class="grid-2">
        <div class="card">
          <div class="card-header">
            <div>
              <h3 class="card-title">${icon('shield')} 模式与大脑控制</h3>
              <p class="card-desc">目标：<span class="mono">${esc(info.label)}</span></p>
            </div>
            <span class="badge ${isImplicitSilent ? 'badge-info' : info.exists ? 'badge-primary' : 'badge-neutral'}">${isImplicitSilent ? '默认全群静默中（未单独配置）' : info.exists ? '已配置独立规则' : '尚未单独配置（回退全局）'}</span>
          </div>
          <div class="field-group mb-12">
            <span class="field-label">黑白名单模式</span>
            <div class="segmented">
              <button class="${mode === 'blacklist' ? 'active' : ''}" data-action="set-scope-mode" data-mode="blacklist" ${!scopeReady ? 'disabled' : ''}>黑名单模式</button>
              <button class="${mode === 'whitelist' ? 'active' : ''}" data-action="set-scope-mode" data-mode="whitelist" ${!scopeReady ? 'disabled' : ''}>白名单模式</button>
            </div>
          </div>
          <div class="callout ${mode === 'whitelist' ? 'callout-warn' : ''} mb-12">${icon('info')}<div>${esc(modeExplanation)}</div></div>

          ${type !== 'global' ? `
            <div class="switch-row">
              <div class="switch-text">
                <div class="switch-name">大脑在${type === 'group' ? '本群' : '此 UMO'}启用</div>
                <div class="switch-desc">${brainDisabledHere ? `已被单独关闭${!brainGlobalOn ? '（且全局大脑也处于关闭状态）' : ''}` : '未被单独关闭'}${!brainGlobalOn ? ' · 全局大脑当前为关闭' : ''}</div>
              </div>
              <label class="switch">
                <input type="checkbox" data-change="toggle-scope-brain" ${!brainDisabledHere && brainGlobalOn ? 'checked' : ''} ${!brainGlobalOn || !scopeReady ? 'disabled' : ''}>
                <span class="switch-slider"></span>
              </label>
            </div>
            ${!brainGlobalOn ? '<div class="small muted">提示：全局大脑已关闭，需先在「大脑与人设」开启全局大脑。</div>' : ''}
          ` : `
            <div class="switch-row">
              <div class="switch-text">
                <div class="switch-name">全局大脑开关</div>
                <div class="switch-desc">当前全局大脑${brainGlobalOn ? '已开启' : '已关闭'}，请到「大脑与人设」页面切换全局总开关</div>
              </div>
              <button class="btn btn-sm btn-soft" data-action="goto-brain">前往设置</button>
            </div>
          `}
          <hr class="divider">
          <div class="form-row" style="justify-content:space-between">
            <span class="small muted">重置后恢复默认${type === 'global' ? '黑名单空列表' : getPolicy().default_group_mode === 'silent' ? '全群静默（默认策略）' : '继承全局规则'}</span>
            <button class="btn btn-danger-soft btn-sm" data-action="reset-scope" ${!scopeReady ? 'disabled' : ''}>${icon('trash')} 重置此作用域规则</button>
          </div>
        </div>

        <div style="display:flex;flex-direction:column;gap:18px">
          ${type === 'group' && id ? `
            <div class="card">
              <div class="card-header">
                <div>
                  <h3 class="card-title">${icon('users')} 群管理员（L0.5）</h3>
                  <p class="card-desc">群 ${esc(id)}${groupInlineSuffixHTML(type, id)} 的 L0.5 管理员可自助调整本群功能放行，但无权任免其他群管理员</p>
                </div>
                <span class="badge badge-info">${admins.length} 人</span>
              </div>
              <div class="chip-list mb-12">
                ${admins.length
                  ? admins.map((u) => `<span class="chip mono">${esc(u)}<button class="chip-remove" data-action="remove-gadmin" data-uid="${esc(u)}" title="移除群管理员">${icon('x')}</button></span>`).join('')
                  : '<span class="small muted">尚未设置群管理员</span>'}
              </div>
              <div class="form-row">
                <input class="input" style="flex:1" data-input="gadmin-input" placeholder="用户 ID（可加平台前缀如 telegram:123）" value="${esc(state.rules.gadminInput)}">
                <button class="btn btn-primary" data-action="add-gadmin">${icon('plus')} 添加管理员</button>
              </div>
            </div>
          ` : ''}

          <div class="card">
            <div class="card-header">
              <div>
                <h3 class="card-title">${icon('shield')} 用户黑名单</h3>
                <p class="card-desc">黑名单用户的消息会被门禁直接拦截；支持 <span class="mono">platform:用户ID</span> 防止 QQ 与 Telegram 撞号</p>
              </div>
            </div>
            <div class="mb-16">
              <div class="form-row mb-8" style="justify-content:space-between">
                <strong class="small">全局黑名单（对所有群与私聊生效）</strong>
                <span class="badge badge-neutral">${globalUb.length}</span>
              </div>
              <div class="chip-list mb-8">
                ${globalUb.length
                  ? globalUb.map((u) => `<span class="chip chip-block mono">${esc(u)}<button class="chip-remove" data-action="remove-user-black" data-uid="${esc(u)}" data-gid="" title="移出全局黑名单">${icon('x')}</button></span>`).join('')
                  : '<span class="small muted">全局黑名单为空</span>'}
              </div>
              <div class="form-row">
                <input class="input" style="flex:1;min-width:180px" data-input="uBlack-input" placeholder="用户ID 或 平台:用户ID" value="${esc(state.rules.uBlackInput)}">
                <button class="btn btn-secondary btn-sm" data-action="add-user-black" data-gid="">拉黑到全局</button>
              </div>
            </div>
            ${type === 'group' && id ? `
              <hr class="divider">
              <div class="form-row mb-8" style="justify-content:space-between">
                <strong class="small">群级黑名单（仅群 ${esc(id)}${groupInlineSuffixHTML(type, id)}）</strong>
                <span class="badge badge-neutral">${groupUb.length}</span>
              </div>
              <div class="chip-list mb-8">
                ${groupUb.length
                  ? groupUb.map((u) => `<span class="chip chip-block mono">${esc(u)}<button class="chip-remove" data-action="remove-user-black" data-uid="${esc(u)}" data-gid="${esc(id)}" title="移出本群黑名单">${icon('x')}</button></span>`).join('')
                  : '<span class="small muted">本群黑名单为空</span>'}
              </div>
              <div class="form-row">
                <input class="input" style="flex:1;min-width:180px" data-input="gBlack-input" placeholder="用户ID 或 平台:用户ID" value="${esc(state.rules.gBlackInput)}">
                <button class="btn btn-danger-soft btn-sm" data-action="add-user-black" data-gid="${esc(id)}">拉黑到本群</button>
              </div>
            ` : ''}
          </div>
        </div>
      </div>

      <div class="card" id="rules-matrix-card">
        <div class="card-header">
          <div>
            <h3 class="card-title">${icon('grid')} 插件与附属模块放行矩阵</h3>
            <p class="card-desc">针对作用域：<span class="mono">${esc(info.label)}</span>（普通成员视角，未启用管理员豁免）</p>
          </div>
          <div class="form-row">
            <input class="input input-inline" data-input="matrix-query" placeholder="搜索名称或描述…" value="${esc(state.rules.matrixQuery)}">
            <div class="filter-tabs">
              ${[
                ['all', '全部'], ['allowed', '仅看放行'], ['blocked', '仅看禁用'],
                ['module', '仅模块'], ['plugin', '仅第三方'], ['brain', '大脑'],
              ].map(([k, label]) => `<button class="filter-tab ${state.rules.matrixFilter === k ? 'active' : ''}" data-action="matrix-filter" data-filter="${k}">${label}</button>`).join('')}
            </div>
          </div>
        </div>
        <div class="callout mb-12">${icon('info')}<div>${esc(modeExplanation)}${type !== 'global' ? ' 状态标签「本群设置 / 本会话设置」表示名单已显式包含该名称；「继承全局」表示回退按全局规则判定。' : ''}</div></div>
        <div id="matrix-table-wrap">${renderMatrixTableHTML(scopeReady)}</div>
      </div>
    `;
  }

  function buildMatrixItems() {
    const items = [
      { name: 'brain', display: '统一 AI 大脑', desc: '自研大脑闲聊回复（目标名 brain，白名单模式下需显式放行）', kind: 'brain', kindLabel: '大脑' },
    ];
    const ov = state.overview.data || {};
    // 模块/第三方列表优先取当前群预览 scopeOv（保证列表新鲜度一致），回退全局 overview
    const scopeOv = state.rules.scopeOvKey && state.rules.scopeOv ? state.rules.scopeOv : null;
    const modsSource = scopeOv && Array.isArray(scopeOv.modules) ? scopeOv.modules : (Array.isArray(ov.modules) ? ov.modules : []);
    const tpSource = scopeOv && Array.isArray(scopeOv.third_party_plugins) ? scopeOv.third_party_plugins : (Array.isArray(ov.third_party_plugins) ? ov.third_party_plugins : []);
    modsSource.forEach((m) => {
      const name = m.name || m.stem || m.display_name;
      items.push({
        name,
        display: m.display_name || m.name || m.stem,
        desc: m.description || (m.version ? `版本 v${m.version}` : '附属模块'),
        kind: 'module',
        kindLabel: '模块',
        commands: Array.isArray(m.commands) ? m.commands : [],
      });
    });
    tpSource.forEach((p) => {
      items.push({
        name: p.name,
        display: p.display_name || p.name,
        desc: `${p.activated ? '已激活' : '未激活'}${p.reserved ? ' · 框架保留插件' : ''}`,
        kind: 'plugin',
        kindLabel: '插件',
        activated: p.activated,
      });
    });
    return items;
  }

  function renderMatrixTableHTML(scopeReady) {
    const rules = state.rules.data;
    if (!rules) return loadingBlock();
    const { type, id } = currentRuleScope();
    const q = (state.rules.matrixQuery || state.globalSearch || '').trim().toLowerCase();
    const filter = state.rules.matrixFilter;

    const rows = buildMatrixItems().filter((it) => {
      if (!it.name) return false;
      if (filter === 'module' && it.kind !== 'module') return false;
      if (filter === 'plugin' && it.kind !== 'plugin') return false;
      if (filter === 'brain' && it.kind !== 'brain') return false;
      const st = computeItemStatus(rules, type, id, it.name);
      if (filter === 'allowed' && !st.allowed) return false;
      if (filter === 'blocked' && st.allowed) return false;
      if (q) {
        const hay = `${it.name} ${it.display} ${it.desc}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    if (!rows.length) return emptyBlock('没有符合当前筛选条件的项目');

    return `
      <div class="table-wrap">
        <table class="pg-table">
          <thead><tr><th>类型</th><th>名称与说明</th><th>当前状态</th><th>来源</th><th style="width:160px">放行 / 禁用</th></tr></thead>
          <tbody>
            ${rows.map((it) => {
              const st = computeItemStatus(rules, type, id, it.name);
              const kindBadge = it.kind === 'brain' ? 'badge-primary' : it.kind === 'module' ? 'badge-info' : 'badge-neutral';
              return `
                <tr>
                  <td><span class="badge ${kindBadge}">${esc(it.kindLabel)}</span></td>
                  <td style="min-width:220px">
                    <div style="font-weight:600">${esc(it.display || it.name)} <span class="muted mono small">${esc(it.name)}</span></div>
                    <div class="small muted">${esc(it.desc)}</div>
                  </td>
                  <td><span class="badge ${st.allowed ? 'badge-success' : 'badge-danger'}">${st.allowed ? '已放行' : '已禁用'}</span></td>
                  <td><span class="badge ${st.originClass}">${esc(st.origin)}</span></td>
                  <td>
                    ${scopeReady
                      ? `<div class="row-actions">
                          <button class="btn btn-sm ${st.allowed ? 'btn-success-soft' : 'btn-secondary'}" data-action="matrix-set" data-name="${esc(it.name)}" data-allowed="true" ${st.allowed ? 'disabled' : ''}>放行</button>
                          <button class="btn btn-sm ${!st.allowed ? 'btn-danger-soft' : 'btn-secondary'}" data-action="matrix-set" data-name="${esc(it.name)}" data-allowed="false" ${!st.allowed ? 'disabled' : ''}>禁用</button>
                        </div>`
                      : '<span class="small muted">先填写作用域 ID</span>'}
                  </td>
                </tr>`;
            }).join('')}
          </tbody>
        </table>
      </div>`;
  }

  function refreshMatrixOnly() {
    const wrap = $('#matrix-table-wrap');
    if (!wrap) return;
    const { type, id } = currentRuleScope();
    wrap.innerHTML = renderMatrixTableHTML(type === 'global' || Boolean(id));
  }

  async function postRulesUpdate(body, successMsg) {
    const res = await apiPost('rules/update', body);
    // 后端 update_rules 返回最新规则文档；若返回其他结构则重新拉取
    if (res && typeof res === 'object' && res.global_rule) {
      state.rules.data = res;
    } else {
      state.rules.data = null;
      await loadRules(true);
    }
    if (successMsg) showToast(successMsg);
    return res;
  }

  async function ensureScopeBucket(type, id) {
    if (type === 'global' || !id) return;
    if (!state.rules.data) {
      try { state.rules.data = await loadRules(true); } catch {}
    }
    const rules = state.rules.data || {};
    const bucket = type === 'group' ? rules.group_rules : rules.umo_rules;
    // 非全局作用域尚未建桶时，先补齐当前全局模式，避免后端默认按 blacklist 创建空桶
    const curMode = bucket?.[id]?.mode || rules.global_rule?.mode || 'blacklist';
    if (!bucket || !bucket[id]) {
      await apiPost('rules/update', { action: 'set_mode', scope_type: type, scope_id: id, mode: curMode });
    }
  }

  async function handleMatrixSet(btn, pluginName, allowed) {
    const { type, id } = currentRuleScope();
    const scopeId = type === 'global' ? null : id;
    if (type !== 'global' && !id) return showToast('请先填写群号或 UMO', 'info');

    const action = async () => {
      await ensureScopeBucket(type, id);
      await postRulesUpdate(
        { action: 'set_plugin', scope_type: type, scope_id: scopeId, plugin_name: pluginName, allowed },
        `已${allowed ? '放行' : '禁用'}「${pluginName}」`
      );
      if (type === 'group') await refreshRulesScopeOverview(true);
      renderRulesPanels();
      updateSidebarStatus();
    };
    try {
      await withBtnLoading(btn, action());
    } catch (err) {
      showToast(errText(err), 'error');
    }
  }

  // ==========================================================================
  // 3. 附属模块 Modules
  // ==========================================================================
  function renderModulesPage() {
    const container = $('#page-content');
    container.innerHTML = `
      <div class="card">
        <div class="card-header" style="margin-bottom:0">
          <div>
            <h3 class="card-title">${icon('grid')} 附属模块生命周期管理</h3>
            <p class="card-desc">图片开关只控制本模块的文本回复，不转换普通对话或非文本消息。</p>
            <p class="card-desc">/help、/stats、/gate 分别由插件配置中的独立开关控制。</p>
          </div>
          <div class="card-actions">
            <button class="btn btn-secondary" data-action="modules-action" data-module-action="reload" data-module="">${icon('refresh')} 重载全部模块</button>
            <button class="btn btn-primary" data-action="modules-action" data-module-action="load_all">${icon('plus')} 全部重载并扫描新模块</button>
          </div>
        </div>
      </div>
      <div id="modules-content">${loadingBlock()}</div>
    `;
    if (state.overview.data) renderModulesGrid();
  }

  function renderModulesGrid() {
    const wrap = $('#modules-content');
    if (!wrap) return;
    const ov = state.overview.data;
    if (!ov) {
      wrap.innerHTML = loadingBlock();
      return;
    }
    const mods = Array.isArray(ov.modules) ? ov.modules : [];
    const failedEntries = Object.entries(ov.failed_modules || {});

    const cards = mods.map((m) => {
      const name = m.name || m.stem || '';
      const cmds = Array.isArray(m.commands) ? m.commands : [];
      const previewCmds = cmds.slice(0, 8).map((c) => `<span class="badge badge-neutral mono">/${esc(c.name)}</span>`).join(' ');
      return `
        <div class="card" style="display:flex;flex-direction:column;justify-content:space-between;gap:12px">
          <div>
            <div class="form-row mb-8" style="justify-content:space-between">
              <span class="badge badge-success">运行中</span>
              <span class="small muted mono">v${esc(m.version || '1.0.0')}</span>
            </div>
            <h3 style="margin:0 0 4px;font-size:16px">${esc(m.display_name || m.name || m.stem)}</h3>
            <div class="small muted mono mb-8">${esc(name)}</div>
            <p class="small muted" style="margin:0 0 10px">${esc(m.description || '暂无模块描述')}</p>
            <div class="small muted mb-8">指令 ${cmds.length} 个 · 监听器 ${esc(m.listener_count ?? 0)} 个</div>
            ${previewCmds ? `<div class="chip-list">${previewCmds}</div>` : ''}
          </div>
          <button type="button" class="module-render" role="switch" aria-checked="false" disabled
            aria-label="${esc(name)} 文本转图片" data-action="module-render" data-module="${esc(name)}">
            <span>文本转图片</span><span class="small" aria-live="polite">读取中…</span>
            <span class="switch" aria-hidden="true"><span class="switch-slider"></span></span>
          </button>
          <div class="form-row" style="justify-content:flex-end">
            <button class="btn btn-sm btn-soft" data-action="settings-open" data-module="${esc(name)}" style="margin-right:auto">模块配置</button>
            <button class="btn btn-sm btn-secondary" data-action="modules-action" data-module-action="reload" data-module="${esc(name)}">${icon('refresh')} 重载</button>
            <button class="btn btn-sm btn-danger-soft" data-action="modules-unload" data-module="${esc(name)}">卸载</button>
          </div>
        </div>`;
    });

    const failedCards = failedEntries.map(([stem, reason]) => `
      <div class="card" style="border-color:var(--pg-danger-border);display:flex;flex-direction:column;justify-content:space-between;gap:12px">
        <div>
          <div class="form-row mb-8" style="justify-content:space-between">
            <span class="badge badge-danger">加载失败</span>
          </div>
          <h3 style="margin:0 0 6px;font-size:16px">${esc(stem)}</h3>
          <p class="small" style="margin:0;color:var(--pg-danger);white-space:pre-wrap;word-break:break-word">${esc(reason)}</p>
        </div>
        <div class="form-row" style="justify-content:flex-end">
          <button class="btn btn-sm btn-soft" data-action="modules-action" data-module-action="reload" data-module="${esc(stem)}">${icon('refresh')} 尝试重载</button>
        </div>
      </div>`);

    wrap.innerHTML = (cards.length || failedCards.length)
      ? `<div class="grid-modules">${cards.join('')}${failedCards.join('')}</div>`
      : `<div class="card">${emptyBlock('当前未加载任何附属模块，可点击右上角「全部重载并扫描新模块」扫描 modules/ 目录')}</div>`;
    if (mods.length) loadRenderSettings();
  }

  // 卡片只持有已确认的快照；刷新不覆盖进行中的保存，也不触碰弹窗草稿。
  function syncRenderSettings() {
    const { render, editor } = state.modules;
    for (const btn of $$('[data-action="module-render"]')) {
      const name = btn.dataset.module;
      const item = render.get(name);
      const enabled = item?.row?.values?.render_markdown;
      const ready = typeof enabled === 'boolean' && typeof item.row.revision === 'string' && item.row.revision.trim();
      btn.disabled = !ready || item.loading || item.saving || item.stale || editor?.name === name;
      btn.setAttribute('aria-checked', String(enabled === true));
      btn.querySelector('.small').textContent = item?.saving ? '保存中…' : item?.loading ? '读取中…'
        : !ready ? '未读取，请刷新' : item.stale ? '待刷新' : enabled ? '已开启' : '已关闭';
      const settings = btn.parentElement.querySelector('[data-action="settings-open"]');
      settings.disabled = !!item?.saving;
      const fields = item?.row?.fields;
      settings.hidden = !!item?.loading || (Array.isArray(fields) && fields.length === 1 && fields[0].key === 'render_markdown');
    }
  }

  async function loadRenderSettings() {
    const { render } = state.modules;
    const pending = new Map();
    for (const btn of $$('[data-action="module-render"]')) {
      const name = btn.dataset.module;
      if (render.get(name)?.saving) continue;
      const item = { loading: true };
      render.set(name, item);
      pending.set(name, item);
    }
    syncRenderSettings();
    if (!pending.size) return;
    try {
      const data = await apiGet('modules/config');
      for (const row of data.modules) {
        const item = pending.get(row.name);
        if (item) item.row = row;
      }
    } catch (err) {
      showToast(`图片配置读取失败：${errText(err)}`, 'error');
    } finally {
      for (const item of pending.values()) item.loading = false;
      syncRenderSettings();
    }
  }

  async function toggleModuleRender(btn) {
    const name = btn.dataset.module;
    const item = state.modules.render.get(name);
    const { revision, values } = item.row;
    item.saving = true;
    syncRenderSettings();
    try {
      const result = await apiPost('modules/config', {
        name, revision, values: { render_markdown: !values.render_markdown },
      });
      if (result?.name !== name || !result.revision || typeof result.values?.render_markdown !== 'boolean') {
        throw new Error('未收到新版配置');
      }
      item.row = result;
    } catch (err) {
      showToast(`${name} 图片配置保存失败：${errText(err)}`, 'error');
      // 校验失败和版本冲突共用错误信封，重新读取，不自动重放修改。
      try {
        const data = await apiGet('modules/config');
        item.row = data.modules.find(m => m.name === name);
      } catch (readErr) {
        item.stale = true;
        showToast(`无法确认最新配置，请刷新：${errText(readErr)}`, 'error');
      }
    } finally {
      item.saving = false;
      syncRenderSettings();
      if (document.activeElement === document.body && btn.isConnected) btn.focus({ preventScroll: true });
    }
  }

  // 配置表单置于页面容器外，刷新列表不会替换正在编辑的字段。
  async function openSettings(name) {
    if (state.modules.editor || state.modules.render.get(name)?.saving) return;
    const editor = { name, dirty: false, saving: false };
    state.modules.editor = editor;
    syncRenderSettings();
    const fields = $('#settings-fields');
    fields.disabled = false;
    fields.innerHTML = loadingBlock('正在读取模块配置…');
    $('#settings-title').textContent = `${name} · 模块配置`;
    $('#settings-status').textContent = '';
    $('#settings-discard').hidden = true;
    $('#settings-save').hidden = true;
    $('#module-settings').showModal();
    try {
      const data = await apiGet('modules/config');
      if (state.modules.editor !== editor) return;
      const row = data.modules.find(m => m.name === name);
      state.modules.render.set(name, { row });
      syncRenderSettings();
      if (!row) {
        fields.innerHTML = `<p>这个模块没有可配置的参数，或配置暂时无法读取。</p>
          <button type="button" class="btn btn-secondary" data-action="settings-retry">重新检查</button>`;
        return;
      }
      if (!Array.isArray(row.fields)) throw new Error('模块配置格式不正确');
      $('#settings-title').textContent = `${row.display_name || name} · 模块配置`;
      const editable = row.fields.filter(field => field.key !== 'render_markdown');
      if (!editable.length) {
        fields.textContent = '这个模块没有可配置的其他参数。';
        return;
      }
      if (!row.revision || !row.values) throw new Error('配置不完整，无法安全保存');
      fields.replaceChildren(...editable.map(field => settingsField(field, row.values[field.key] ?? field.default)));
      editor.row = { ...row, fields: editable };
      $('#settings-save').disabled = true;
      $('#settings-save').hidden = false;
      $('#settings-status').textContent = '配置对整个模块生效，不会修改群门禁规则。';
    } catch (err) {
      if (state.modules.editor !== editor) return;
      fields.innerHTML = `<div role="alert">读取失败：${esc(errText(err))}</div>
        <button type="button" class="btn btn-secondary" data-action="settings-retry">重试</button>`;
    }
  }

  function settingsField(field, value) {
    const { type, label, key, min, max, options } = field;
    const box = document.createElement('label');
    box.className = 'field-group';
    const title = document.createElement('strong');
    title.textContent = label || key;
    const help = document.createElement('span');
    help.className = 'field-hint';
    let initial = field.default;
    let input;
    if (type === 'select') {
      input = document.createElement('select');
      input.className = 'select';
      options.forEach((o, index) => input.add(new Option(o.label, String(index))));
      input.selectedIndex = options.findIndex(o => o.value === value);
      input.required = true;
      initial = options.find(o => o.value === initial)?.label ?? initial;
    } else if (type === 'string_list' || type === 'string') {
      input = document.createElement('textarea');
      input.className = 'textarea';
      input.rows = type === 'string_list' ? 4 : 2;
      input.value = type === 'string_list' ? value.join('\n') : value;
      if (type === 'string_list') initial = initial.join('、');
    } else if (type === 'boolean') {
      input = document.createElement('input');
      input.type = 'checkbox';
      input.checked = value;
      initial = initial ? '开启' : '关闭';
    } else if (type === 'number' || type === 'integer') {
      input = document.createElement('input');
      input.type = 'number';
      input.className = 'input';
      input.required = true;
      if (min != null) input.min = min;
      if (max != null) input.max = max;
      input.step = type === 'integer' ? '1' : 'any';
      input.value = value;
    } else {
      throw new Error(`不支持的字段类型：${type}`);
    }
    help.textContent = [field.description, type === 'string_list' && '每行一项，空行忽略',
      min != null && `最小 ${min}`, max != null && `最大 ${max}`,
      `默认值：${initial === '' ? '空' : initial}`].filter(Boolean).join(' · ');
    input.dataset.field = key;
    box.append(title, input, help);
    return box;
  }

  function closeSettings(discard = false) {
    const editor = state.modules.editor;
    if (!editor || editor.saving) return;
    if (editor.dirty && !discard) {
      $('#settings-status').textContent = '还有未保存的修改。要放弃修改吗？';
      $('#settings-discard').hidden = false;
      return;
    }
    state.modules.editor = null;
    syncRenderSettings();
    $('#module-settings').close();
    $('#settings-fields').replaceChildren();
  }

  async function saveSettings(e) {
    e.preventDefault();
    const editor = state.modules.editor;
    if (!editor?.dirty || editor.saving || !e.target.reportValidity()) return;
    const { name, row } = editor;
    const status = $('#settings-status');
    const inputs = $$('#settings-fields [data-field]');
    const values = Object.create(null);
    for (const [index, field] of row.fields.entries()) {
      const input = inputs[index];
      let value = input.value;
      if (field.type === 'boolean') value = input.checked;
      if (field.type === 'select') value = field.options[input.selectedIndex].value;
      if (field.type === 'string_list') value = value.split('\n').map(s => s.trim()).filter(Boolean);
      if (field.type === 'number' || field.type === 'integer') {
        value = input.valueAsNumber;
        if (!Number.isFinite(value) || (field.type === 'integer' && !Number.isSafeInteger(value))) {
          status.textContent = `请检查「${field.label}」的数值范围和格式`;
          input.focus();
          return;
        }
      }
      values[field.key] = value;
    }
    if (name === 'air_reader' && values.allowed_groups?.includes('*') && !row.values.allowed_groups?.includes('*') && !editor.confirmAll) {
      editor.confirmAll = true;
      status.textContent = '「*」会对所有符合门禁规则的群开放插话，可能增加模型费用。确定要开放，请再次点保存。';
      return;
    }
    editor.saving = true;
    status.textContent = '正在保存…';
    $('#settings-fields').disabled = true;
    const buttons = $$('#module-settings button');
    buttons.forEach(btn => { btn.disabled = true; });
    try {
      const result = await apiPost('modules/config', { name, values, revision: row.revision });
      if (result?.name !== name || !result.revision) throw new Error('没有收到新版配置，请重新打开确认');
      state.modules.render.set(name, { row: result });
      if (name === 'air_reader') {
        // 丢弃旧面板离开前尚未返回的轮询结果。
        state.air.seq++;
        state.air.loading = state.air.loaded = false;
        state.air.data = null;
      }
      editor.dirty = false;
      showToast('模块配置已保存');
    } catch (err) {
      status.textContent = `保存失败：${errText(err)}。修改已保留。如果配置已变更，请先复制修改，再关闭并重新打开。`;
      loadRenderSettings();
    } finally {
      editor.saving = false;
      $('#settings-fields').disabled = false;
      buttons.forEach(btn => { btn.disabled = false; });
      if (!editor.dirty) closeSettings();
    }
  }

  async function handleModuleAction(action, moduleName, btn) {
    try {
      const res = await withBtnLoading(btn, apiPost('modules/control', { action, module: moduleName || undefined })) || {};
      if (Array.isArray(res.modules) && state.overview.data) {
        state.overview.data.modules = res.modules;
        state.overview.data.failed_modules = res.failed_modules || {};
      } else {
        await loadOverview(true);
      }
      showToast(action === 'unload' ? `模块 ${moduleName} 已卸载` : action === 'load_all' ? '已重新扫描并加载全部模块' : `模块${moduleName ? '「' + moduleName + '」' : '组'}重载完成`);
      renderModulesGrid();
      updateSidebarStatus();
    } catch (err) {
      showToast(errText(err), 'error');
    }
  }

  // ==========================================================================
  // 4. 大脑与人设 Brain & Persona
  // ==========================================================================
  function renderBrainPage() {
    const container = $('#page-content');
    container.innerHTML = `
      <div class="grid-2">
        <div class="card" id="brain-global-card">${loadingBlock('加载大脑配置…')}</div>
        <div class="card" id="brain-disabled-card"></div>
      </div>
      <div class="card">
        <div class="card-header">
          <div>
            <h3 class="card-title">${icon('shield')} 门禁全局开关</h3>
            <p class="card-desc">修改后立即保存到插件配置并生效（失败自动回滚开关）</p>
          </div>
        </div>
        <div id="gate-flags-wrap"></div>
      </div>

      <div class="card">
        <div class="card-header" style="margin-bottom:0">
          <div>
            <h3 class="card-title">${icon('shield')} 身份锚点记忆</h3>
            <p class="card-desc" id="anchor-desc">确认后将内置身份摘要写入全局长期记忆（重要度 5），供跨会话召回。不会提交人设草稿，也不会覆盖已有锚点。</p>
          </div>
          <button type="button" class="btn btn-sm btn-soft" data-action="identity-anchor" aria-describedby="anchor-desc" ${state.brain.anchorBusy ? 'disabled' : ''}>写入身份锚点记忆</button>
        </div>
      </div>

      <div class="card">
        <div class="card-header">
          <div>
            <h3 class="card-title">${icon('brain')} 在线人设编辑器</h3>
            <p class="card-desc" id="persona-path-label">外部人设卡文件（persona.md）</p>
          </div>
          <div class="card-actions">
            <button class="btn btn-secondary" data-action="persona-reload">${icon('refresh')} 放弃修改重新加载</button>
            <button class="btn btn-primary" data-action="persona-save">${icon('save')} 保存人设</button>
          </div>
        </div>
        <div id="persona-warning-wrap"></div>
        <div id="persona-editor-wrap">${loadingBlock('读取人设文件…')}</div>
        <div class="callout mt-12">${icon('info')}<div><strong>安全说明：</strong>身份保护规则（防越狱、平台身份与底线约束）由代码在发送前自动追加，无需在此重复编写；此处专注撰写角色性格、口吻、背景与对话风格即可。</div></div>
      </div>
    `;
    if (state.overview.data) renderBrainStaticSections();
    if (state.brain.personaLoaded && state.brain.persona) renderPersonaEditor();
  }

  function renderBrainStaticSections() {
    const ov = state.overview.data;
    const rules = state.rules.data;
    const globalCard = $('#brain-global-card');
    if (!globalCard || !ov) return;

    const brain = ov.brain || {};
    const mem = ov.memory || {};
    const providerId = brain.provider_id || brain.chat_provider_id || '默认对话模型';
    globalCard.innerHTML = `
      <div class="card-header">
        <div>
          <h3 class="card-title">${icon('brain')} 全局大脑控制</h3>
          <p class="card-desc">关闭后所有群与会话均不会进入自研大脑对话</p>
        </div>
        <span class="badge ${brain.enable ? 'badge-success' : 'badge-neutral'}">${brain.enable ? '全局开启' : '全局关闭'}</span>
      </div>
      <div class="switch-row">
        <div class="switch-text">
          <div class="switch-name">启用 AI 大脑（brain.enable）</div>
          <div class="switch-desc">关闭属危险操作，会同时停止自研大脑对全局消息的接管</div>
        </div>
        <label class="switch">
          <input type="checkbox" data-change="toggle-global-brain" ${brain.enable ? 'checked' : ''}>
          <span class="switch-slider"></span>
        </label>
      </div>
      <div class="mt-12 small muted">
        <div>对话模型 Provider：<span class="mono">${esc(providerId)}</span></div>
        <div class="mt-8">旧记忆共享范围 shared_scope：<span class="badge badge-info mono">${esc(mem.shared_scope || 'per_group')}</span>${mem.shared_scope === 'global' ? '（仅自动召回已确认的身份锚点）' : ''}</div>
        <div class="mt-8">长期记忆启用：${mem.enable_long_term !== false ? '是' : '否'} · 记忆总开关：${mem.enable_memory !== false ? '开启' : '关闭'}</div>
      </div>
      ${brain.enable ? '' : '<div class="callout callout-warn mt-12">' + icon('alert') + '<div>当前全局大脑处于关闭状态，下方所有群的单独开关不会生效。</div></div>'}
    `;

    const disabledCard = $('#brain-disabled-card');
    const scopes = rules?.brain_disabled_scopes || [];
    disabledCard.innerHTML = `
      <div class="card-header">
        <div>
          <h3 class="card-title">${icon('users')} 被单独关闭大脑的群/会话</h3>
          <p class="card-desc">这些群或 UMO 即使在大脑全局开启时也不会回复闲聊</p>
        </div>
        <span class="badge badge-neutral">${scopes.length}</span>
      </div>
      <div class="chip-list mb-12">
        ${scopes.length
          ? scopes.map((s) => {
              const gid = String(s).startsWith('group:') ? String(s).slice(6) : '';
              const gn = gid ? groupNameOf(gid) : '';
              return `<span class="chip" title="${esc(s)}">${gn ? `<span>${esc(gn)}</span> <span class="mono small muted">${esc(gid)}</span>` : `<span class="mono">${esc(s)}</span>`}<button class="chip-remove" data-action="restore-brain-scope" data-scope="${esc(s)}" title="恢复开启大脑">${icon('check')}</button></span>`;
            }).join('')
          : '<span class="small muted">没有单独关闭大脑的群或会话</span>'}
      </div>
      ${scopes.length ? `<div class="mb-12"><button class="btn btn-sm btn-soft" data-action="restore-all-brain">一键恢复全部单独关闭项</button></div>` : ''}
      <div class="field-label">按群号添加「单独关闭大脑」</div>
      <div class="form-row">
        <input class="input" style="flex:1" data-input="brain-disable-group" placeholder="输入群号，如 123456" value="${esc(state.brain.disableGroupInput)}">
        <button class="btn btn-danger-soft" data-action="disable-brain-group">单独关闭该群大脑</button>
      </div>
      ${scopes.length ? '<div class="field-hint">提示：点击标签右侧 ✓ 图标即可恢复该项大脑开启。</div>' : ''}
    `;

    const flagsWrap = $('#gate-flags-wrap');
    flagsWrap.innerHTML = GATE_FLAGS.map((f) => {
      const val = Boolean(ov.config?.[f.key] ?? true);
      return `
        <div class="switch-row">
          <div class="switch-text">
            <div class="switch-name">${esc(f.label)} <span class="mono small muted">${esc(f.key)}</span></div>
            <div class="switch-desc">${esc(f.desc)}</div>
          </div>
          <label class="switch">
            <input type="checkbox" data-change="toggle-gate-flag" data-flag="${esc(f.key)}" ${val ? 'checked' : ''}>
            <span class="switch-slider"></span>
          </label>
        </div>`;
    }).join('');
  }

  async function loadPersona() {
    state.brain.personaLoading = true;
    const wrap = $('#persona-editor-wrap');
    if (wrap) wrap.innerHTML = loadingBlock('读取人设文件…');
    try {
      const data = await apiGet('persona');
      state.brain.persona = data || { content: '', path: '', exists: false, using_file: false };
      state.brain.personaLoaded = true;
      renderPersonaEditor();
    } catch (err) {
      if (wrap) wrap.innerHTML = `<div class="callout callout-danger">${icon('alert')}<div>人设接口读取失败：${esc(errText(err))}</div></div>`;
      state.brain.personaLoaded = false;
      throw err;
    } finally {
      state.brain.personaLoading = false;
    }
  }

  function renderPersonaEditor() {
    const p = state.brain.persona;
    const wrap = $('#persona-editor-wrap');
    if (!wrap || !p) return;
    const pathLabel = $('#persona-path-label');
    if (pathLabel) pathLabel.textContent = `文件路径：${p.path || 'persona/persona.md'} · ${p.exists ? '文件已存在' : '文件尚未创建'}`;
    const warn = $('#persona-warning-wrap');
    if (warn) {
      warn.innerHTML = p.using_file
        ? `<div class="callout callout-success mb-12">${icon('check')}<div>当前正在使用外部人设文件，保存后下轮对话自动生效。</div></div>`
        : `<div class="callout callout-warn mb-12">${icon('alert')}<div>当前未使用外部人设文件（文件不存在或为空），大脑将回退使用配置里的 system_prompt；保存非空内容后将自动启用文件人设。</div></div>`;
    }
    const content = String(p.content || '');
    const lines = content.split('\n').length;
    wrap.innerHTML = `
      <div class="editor-shell">
        <div class="editor-meta">
          <span>UTF-8 纯文本 · Markdown / 自由格式均可</span>
          <span id="editor-stats">${lines} 行 · ${content.length} 字符</span>
        </div>
        <div class="editor-body">
          <div class="editor-gutter" id="editor-gutter">${Array.from({ length: lines }, (_, i) => i + 1).join('\n')}</div>
          <textarea id="persona-editor" class="persona-editor" spellcheck="false" placeholder="在此编写人设卡内容，例如角色身份、性格特点、说话风格、爱好与习惯…">${esc(content)}</textarea>
        </div>
      </div>
    `;
    const ta = $('#persona-editor');
    const gutter = $('#editor-gutter');
    ta.addEventListener('input', () => {
      const text = ta.value;
      const count = text.split('\n').length;
      const last = Number(gutter.dataset.lastLines || count);
      if (count !== last) {
        gutter.textContent = Array.from({ length: count }, (_, i) => i + 1).join('\n');
        gutter.dataset.lastLines = String(count);
      }
      $('#editor-stats').textContent = `${count} 行 · ${text.length} 字符`;
    });
    ta.addEventListener('scroll', () => {
      gutter.scrollTop = ta.scrollTop;
    });
  }

  // ------------------------------ 分层记忆 ------------------------------
  // 档案与筛选只留在当前页面闭包。切页后不回填旧响应；重新进入时等待上次写入结束。
  let layeredWrite = null;
  async function renderLayeredPage() {
    if ($('#layered-dialog')?.open) return;
    const labels = { users: '私聊印象', members: '本群成员印象', facts: '群档', events: '群事件' };
    $('#page-content').innerHTML = `
      <fieldset id="layered-page" aria-label="分层记忆">
        <section class="card" id="layered-summary">${loadingBlock('正在读取容量与清理预览…')}</section>
        <section class="card">
          <div class="card-header">
            <div><h2 class="card-title">${icon('search')} 查找记录</h2>
              <p class="card-desc">选择类型后点击查询才会读取正文。筛选项留空表示不限。</p></div>
            <div class="card-actions">
              <button class="btn btn-secondary btn-sm" id="layered-reset">清空并收起</button>
              <button class="btn btn-secondary btn-sm" id="layered-create" disabled>${icon('plus')} 新增记录</button>
            </div>
          </div>
          <form id="layered-filters" autocomplete="off">
            <label>记录类型<select class="select" name="kind" required>
              <option value="">请选择</option>
              ${Object.entries(labels).map(([k, label]) => `<option value="${k}">${label}</option>`).join('')}
            </select></label>
            <label>平台实例<input class="input" name="platform"></label>
            <label>群号<input class="input" name="group_id"></label>
            <label>用户 ID<input class="input" name="user_id"></label>
            <label>关键词<input class="input" name="keyword" placeholder="最多 200 字"></label>
            <button class="btn btn-primary" type="submit">查询</button>
          </form>
        </section>
        <section id="layered-results" aria-label="查询结果"></section>
        <dialog id="layered-dialog" aria-labelledby="layered-title"></dialog>
      </fieldset>`;
    const root = $('#layered-page'), summary = $('#layered-summary'), dialog = $('#layered-dialog');
    const filters = $('#layered-filters'), results = $('#layered-results');
    const fields = filters.elements;
    const create = $('#layered-create');
    let seq = 0, previewSeq = 0, query = null;
    create.onclick = () => openDialog({ action: 'create', kind: fields.kind.value }, '请核对归属信息，保存后不可更改。');

    function clearResults() {
      seq++;
      query = null;
      results.replaceChildren();
      const kind = fields.kind.value;
      create.disabled = !kind;
      fields.group_id.disabled = kind === 'users';
      fields.user_id.disabled = kind === 'facts' || kind === 'events';
      for (const input of [fields.group_id, fields.user_id]) {
        input.parentElement.hidden = input.disabled;
        if (input.disabled) input.value = '';
      }
    }
    filters.oninput = clearResults;
    filters.onchange = clearResults;
    $('#layered-reset').onclick = () => { filters.reset(); clearResults(); };
    filters.onsubmit = (e) => {
      e.preventDefault();
      if (root.disabled || !fields.kind.value) return;
      const params = {};
      for (const [key, value] of new FormData(filters)) params[key] = value.trim();
      if ([...params.keyword].length > 200) return showToast('关键词最多 200 字。', 'error');
      list({ action: 'list', ...cleanParams(params), page: 1 });
    };

    async function preview() {
      const token = ++previewSeq;
      summary.innerHTML = loadingBlock('正在读取容量与清理预览…');
      try {
        const s = await apiPost('memory/layered', { action: 'preview' });
        if (!root.isConnected || token !== previewSeq) return;
        const enabled = s.retention_enabled === true;
        const canClean = enabled && s.expired > 0 && Number.isSafeInteger(s.revision);
        const limit = s.hard_limit ? '已达硬限额' : s.soft_limit ? '已达软限额' : '容量正常';
        summary.innerHTML = `
          <div class="card-header">
            <div><h2 class="card-title">${icon('db')} 容量与维护
              <span class="badge badge-${s.hard_limit ? 'danger' : s.soft_limit ? 'warn' : 'success'}">${limit}</span></h2>
              <p class="card-desc">占用 ${statNumber(s.bytes)} 字节 · 已置顶 ${statNumber(s.pinned)} 条 · 待复核档案 ${statNumber(s.stale_profiles)} 份</p></div>
            <button class="btn btn-secondary btn-sm" id="layered-preview">${icon('refresh')} 更新预览</button>
          </div>
          <div class="grid-4">${Object.entries(labels).map(([k, label]) => `
            <div class="stat-card"><span class="stat-top">${label}</span><strong class="stat-value">${statNumber(s[k])}</strong></div>`).join('')}</div>
          <div class="memory-meta">
            <div><strong>${enabled ? '' : '预估'}过期事件 ${statNumber(s.expired)} 条</strong> · 每次最多清理 500 条，保留置顶事件和档案
              <p class="card-desc">自动维护${enabled ? '已开启，查询不含过期事件' : '已关闭，仅预览，不能清理'}。可在「附属模块 → layered_memory」中设置。</p></div>
            <button class="btn btn-danger-soft btn-sm" id="layered-cleanup" ${canClean ? '' : 'disabled'}>清理过期事件</button>
          </div>`;
        $('#layered-preview').onclick = () => preview();
        if (!canClean) return;
        $('#layered-cleanup').onclick = () => openDialog({ action: 'cleanup', revision: s.revision },
          `全部平台共 ${s.expired} 条过期事件，本次最多清理 ${Math.min(500, s.expired)} 条。此操作不受下方筛选影响，无法撤销。`);
      } catch {
        if (!root.isConnected || token !== previewSeq) return;
        summary.innerHTML = `${emptyBlock('无法读取清理预览，请检查分层记忆模块。')}<button class="btn btn-secondary">重试</button>`;
        summary.querySelector('button').onclick = () => preview();
      }
    }

    async function list(params) {
      const token = ++seq;
      query = params;
      results.innerHTML = loadingBlock('正在查询…');
      try {
        const { kind, rows, page, page_size, total } = await apiPost('memory/layered', params);
        if (!root.isConnected || token !== seq) return;
        if (kind !== params.kind || page !== params.page || page_size !== 20) throw Error();
        const pages = Math.max(1, Math.ceil(total / page_size));
        if (page > pages) return list({ ...params, page: pages });
        results.innerHTML = `<div class="memory-meta">
          <strong>${labels[kind]} · ${statNumber(total)} 条</strong>
          <div class="card-actions">
            <button class="btn btn-secondary btn-sm" id="layered-prev" ${page <= 1 ? 'disabled' : ''}>上一页</button>
            <span class="small muted">第 ${statNumber(page)} / ${statNumber(pages)} 页</span>
            <button class="btn btn-secondary btn-sm" id="layered-next" ${page >= pages ? 'disabled' : ''}>下一页</button>
          </div></div>${rows.length ? '' : emptyBlock('没有符合条件的记录')}`;
        $('#layered-prev').onclick = () => list({ ...params, page: page - 1 });
        $('#layered-next').onclick = () => list({ ...params, page: page + 1 });
        for (const row of rows) {
          const identity = [row.platform, row.group_id && `群 ${row.group_id}`, row.user_id && `用户 ${row.user_id}`,
            row.topic && `主题 ${row.topic}`, row.id && `事件 ${row.id}`].filter(Boolean).join(' · ');
          const profile = kind === 'users' || kind === 'members';
          const body = profile ? `本人自述：${row.impression || '未设置'}\n称呼：${row.name || '未设置'}\n偏好：${row.likes.join('、') || '未设置'}` : row.text;
          const card = document.createElement('article');
          card.className = 'memory-item';
          card.innerHTML = `
            <div class="memory-tags"><strong>${esc(identity)}</strong>
              ${row.pinned ? '<span class="badge badge-primary">置顶</span>' : ''}
              ${row.minor ? '<span class="badge badge-neutral">小事</span>' : ''}</div>
            <div class="memory-text">${esc(body)}</div>
            ${profile ? `<div class="layered-dynamic"><div class="small muted">动态印象 · 模型归纳，非事实</div>
              <div class="memory-text">${esc(row.dynamic_impression || '未设置')}</div></div>` : ''}
            <div class="memory-meta"><span class="small muted">更新于 ${esc(fmtTime(row.updated_at))}</span>
              <div class="card-actions">
                <button class="btn btn-secondary btn-sm">编辑</button>
                <button class="btn btn-danger-soft btn-sm">删除</button>
              </div></div>`;
          card.querySelector('.btn-secondary').onclick = () => openDialog({ action: 'update', kind, row }, identity);
          card.querySelector('.btn-danger-soft').onclick = () => openDialog({ action: 'delete', kind, row }, identity);
          results.append(card);
        }
      } catch {
        if (token === seq) results.innerHTML = emptyBlock('查询失败，请检查筛选条件后重试。');
      }
    }

    function closeDialog() {
      dialog.close();
      dialog.oncancel = null;
      dialog.replaceChildren();
      delete dialog.dataset.dirty;
    }

    function openDialog(request, identity) {
      if (dialog.open || root.disabled || !root.isConnected) return;
      const { action, row = {}, kind } = request;
      const creating = action === 'create', editing = creating || action === 'update', cleanup = action === 'cleanup';
      const profile = kind === 'users' || kind === 'members';
      const title = cleanup ? '清理过期事件' : `${creating ? '新增' : editing ? '编辑' : '删除'}${labels[kind]}`;
      let inputs = '';
      if (creating) {
        const keys = { platform: '平台实例' };
        if (kind !== 'users') keys.group_id = '群号';
        if (profile) keys.user_id = '用户 ID';
        if (kind === 'facts') keys.topic = '主题（最多 32 字）';
        inputs = `<div class="form-grid">${Object.entries(keys).map(([key, label]) => `
          <label>${label}<input class="input" name="${key}" value="${esc(fields[key]?.value)}" required data-key></label>`).join('')}</div>`;
      }
      if (editing) {
        inputs += profile ? `
          <label>本人自述（最多 160 字）<textarea class="textarea" name="impression" rows="3">${esc(row.impression)}</textarea></label>
          <label>称呼<input class="input" name="nickname" value="${esc(row.name)}"></label>
          <label>偏好（每行一项，最多 20 项）<textarea class="textarea" name="likes" rows="3">${esc(row.likes?.join('\n'))}</textarea></label>
          <div class="small muted">称呼与每项偏好最多 32 字，以上三项合计限 ${kind === 'users' ? 2048 : 512} 字节。</div>
          <div class="layered-dynamic">
            <div class="memory-meta"><label for="layered-dynamic">动态印象（选填，最多 160 字）</label>
              <button type="button" class="btn btn-ghost btn-sm" id="layered-clear-dynamic">清空动态印象</button></div>
            <textarea class="textarea" id="layered-dynamic" name="dynamic_impression" rows="3" aria-describedby="layered-dynamic-hint">${esc(row.dynamic_impression)}</textarea>
            <div class="small muted" id="layered-dynamic-hint">模型归纳，非事实。可直接纠正或清空后保存。修改本人自述、称呼或偏好时，未纠正的旧印象会自动清空。</div>
          </div>` : `
          <label>正文（最多 200 字）<textarea class="textarea" name="text" rows="5" required>${esc(row.text)}</textarea></label>`;
        if (kind === 'events') inputs += `<div class="memory-tags">
          <label><input type="checkbox" name="pinned" ${row.pinned ? 'checked' : ''}> 置顶</label>
          <label><input type="checkbox" name="minor" ${row.minor ? 'checked' : ''}> 小事</label></div>`;
      }
      dialog.innerHTML = `<form autocomplete="off">
        <h2 id="layered-title" class="card-title">${title}</h2>
        <div class="memory-text">${esc(identity)}${action === 'delete' ? '。将永久删除这条记录，无法撤销。' : ''}</div>
        ${inputs}<div class="small" role="alert" id="layered-error"></div>
        <div class="card-actions">
          <button type="button" class="btn btn-secondary" ${editing ? '' : 'autofocus'}>取消</button>
          <button type="button" class="btn btn-danger-soft" hidden>放弃修改并关闭</button>
          <button type="submit" class="btn ${editing ? 'btn-primary' : 'btn-danger'}">${editing ? '保存' : cleanup ? '确认清理' : '确认删除'}</button>
        </div></form>`;
      const form = dialog.querySelector('form'), f = form.elements, error = $('#layered-error');
      const discard = form.querySelector('.btn-danger-soft'), submit = form.querySelector('[type="submit"]');
      let confirmed = false;
      function cancel(e) {
        e.preventDefault();
        if (root.disabled) return;
        if (!dialog.dataset.dirty) return closeDialog();
        confirmed = false;
        submit.textContent = '保存';
        discard.hidden = false;
        error.textContent = '有未保存的修改，确定放弃吗？';
      }
      dialog.oncancel = cancel;
      if (editing && profile) $('#layered-clear-dynamic').onclick = () => {
        f.dynamic_impression.value = '';
        f.dynamic_impression.dispatchEvent(new Event('input', { bubbles: true }));
        f.dynamic_impression.focus();
      };
      form.querySelector('.btn-secondary').onclick = cancel;
      discard.onclick = closeDialog;
      form.oninput = () => {
        dialog.dataset.dirty = 'true';
        discard.hidden = true;
        confirmed = false;
        submit.textContent = '保存';
        error.textContent = '有未保存的修改';
      };
      function invalid(message) {
        error.textContent = message;
      }
      form.onsubmit = async (e) => {
        e.preventDefault();
        if (root.disabled || submit.disabled || !form.isConnected || !dialog.open) return;
        const body = { ...request, confirm: true };
        if (editing) body.row = { ...row };
        for (const input of form.querySelectorAll('[data-key]')) {
          const value = input.value.trim();
          if (!value) return invalid('请填写完整归属信息。');
          if (input.name === 'topic' && [...value].length > 32) return invalid('群档主题最多 32 字。');
          body.row[input.name] = value;
        }
        if (editing && profile) {
          const name = f.nickname.value.trim(), likes = f.likes.value.split('\n').map(v => v.trim()).filter(Boolean);
          const impression = f.impression.value.trim();
          const dynamic = f.dynamic_impression.value.trim();
          if (!name && !likes.length && !impression) return invalid('请填写本人自述、称呼或偏好，不能仅保留动态印象。');
          if ([...impression].length > 160) return invalid('本人自述最多 160 字。');
          if ([...dynamic].length > 160) return invalid('动态印象最多 160 字。');
          if (new Set(likes).size !== likes.length) return invalid('偏好有重复项，请合并后再保存。');
          if (likes.length > 20 || [name, ...likes].some(v => [...v].length > 32)) return invalid('称呼与每项偏好最多 32 字，偏好最多 20 项。');
          if (new Blob([name, ...likes, impression]).size > (kind === 'users' ? 2048 : 512)) return invalid('档案超出字节限制，请精简印象、称呼或偏好。');
          Object.assign(body.row, { name, likes, impression });
          if (dynamic || 'dynamic_impression' in row) body.row.dynamic_impression = dynamic;
        } else if (editing) {
          const text = f.text.value.trim();
          if (!text || [...text].length > 200) return invalid('请输入 1 至 200 字正文。');
          body.row.text = text;
          if (kind === 'events') Object.assign(body.row, { pinned: f.pinned.checked, minor: f.minor.checked });
        }
        if (editing && !confirmed) {
          confirmed = true;
          discard.hidden = true;
          submit.textContent = creating ? '确认新增' : '确认修改';
          error.textContent = '请再次核对记录归属与内容。';
          return;
        }
        root.disabled = true;
        error.textContent = '正在提交…';
        let data;
        try {
          layeredWrite = apiPost('memory/layered', body);
          data = await layeredWrite;
          if (!root.isConnected) return;
          if (cleanup ? !Number.isSafeInteger(data?.revision) : !data?.changed) throw Error();
          showToast(cleanup ? `已清理 ${statNumber(data.removed)} 条过期事件` : creating ? '已新增记录' : editing ? '已保存修改' : '已删除记录');
        } catch (err) {
          if (!root.isConnected) return;
          if (!/冲突|刷新|变更|409/.test(errText(err))) {
            confirmed = false;
            if (editing) submit.textContent = '保存';
            error.textContent = '提交失败，请检查内容、容量或重复记录后重试。';
            return;
          }
          if (editing) {
            error.textContent = '版本冲突，已请求最新数据。请先复制草稿，再关闭并重新核对。';
            submit.disabled = true;
            discard.hidden = false;
          } else showToast('版本冲突，正在刷新。请核对最新数据后重新操作。', 'error');
        } finally {
          layeredWrite = null;
          root.disabled = false;
        }
        if (!submit.disabled) closeDialog();
        preview();
        if (query) list(query);
      };
      dialog.showModal();
    }

    if (layeredWrite) {
      root.disabled = true;
      await Promise.allSettled([layeredWrite]);
      if (!root.isConnected) return;
      root.disabled = false;
    }
    return preview();
  }

  // ==========================================================================
  // 5. 记忆库 Memory
  // ==========================================================================
  function renderMemoryPage() {
    const m = state.memory;
    const container = $('#page-content');
    container.innerHTML = `
      <div class="grid-4" id="memory-stats-row"></div>
      <div class="card">
        <div class="card-header">
          <div class="segmented">
            <button class="${m.subTab === 'long' ? 'active' : ''}" data-action="memory-subtab" data-sub="long">长期记忆</button>
            <button class="${m.subTab === 'short' ? 'active' : ''}" data-action="memory-subtab" data-sub="short">短期会话</button>
          </div>
          <div class="card-actions">
            ${m.subTab === 'long'
              ? `<select class="select" style="width:auto;min-width:190px" data-change="memory-scope-filter">
                   <option value="" ${!m.scopeFilter ? 'selected' : ''}>全部作用域 (scope)</option>
                   ${m.scopes.map((s) => `<option value="${esc(s.key)}" ${m.scopeFilter === s.key ? 'selected' : ''}>${esc(s.label)}</option>`).join('')}
                 </select>
                 <button class="btn btn-secondary btn-sm" data-action="memory-refresh">${icon('refresh')} 刷新</button>`
              : '<button class="btn btn-secondary btn-sm" data-action="memory-refresh">' + icon('refresh') + ' 刷新会话</button>'}
          </div>
        </div>

        ${m.subTab === 'long' ? `
          <div class="callout mb-12">${icon('info')}<div>
            <strong>旧记忆库：</strong>global 模式仅自动召回已确认的身份锚点。模型不再自动读写普通全局记忆，原有记录保留，管理员仍可维护。<br>
            <strong>印象、群档与群事件：</strong>请到「分层记忆」查看和维护。召回受附属模块 layered_memory 的门禁和配置控制。语义检索和重排序默认关闭，管理员可用 <span class="mono">/记忆诊断</span> 查看状态。
          </div></div>
          <div class="card" style="background:var(--pg-surface-2);box-shadow:none;margin-bottom:16px">
            <div class="field-label">手动添加长期记忆</div>
            <textarea class="textarea mb-8" rows="2" data-input="mem-add-text" placeholder="输入要记住的事实、喜好或约定…">${esc(m.addText || '')}</textarea>
            <div class="form-row">
              <input class="input input-inline" data-input="mem-add-scope" placeholder="scope_key，默认 global" value="${esc(m.addScope || m.scopeFilter || 'global')}">
              <label class="small muted">重要度
                <select class="select input-inline" style="min-width:72px;margin-left:4px" data-change="mem-add-importance">
                  ${[1, 2, 3, 4, 5].map((n) => `<option value="${n}" ${Number(m.addImportance || 3) === n ? 'selected' : ''}>${n}</option>`).join('')}
                </select>
              </label>
              <button class="btn btn-primary btn-sm" data-action="mem-add-submit">${icon('plus')} 添加记忆</button>
            </div>
          </div>
          <div class="organize-bar" style="background:var(--pg-surface-2);border:1px solid var(--pg-border);border-radius:10px;padding:13px 15px;margin-bottom:16px">
            <div class="switch-row" style="border:none;padding:0;margin-bottom:10px">
              <div class="switch-text">
                <div class="switch-name">使用模型深度合并（语义重复/矛盾消解）</div>
                <div class="switch-desc">关闭则仅做本地相似度去重，速度更快、不消耗 token${m.scopeFilter ? `；当前仅整理筛选作用域 <span class="mono">${esc(m.scopeFilter)}</span>` : '；未选筛选作用域时将整理全库长期记忆'}</div>
              </div>
              <label class="switch">
                <input type="checkbox" data-change="memory-organize-use-llm" ${m.organizeUseLlm !== false ? 'checked' : ''} ${m.organizeBusy ? 'disabled' : ''} aria-label="使用模型深度合并">
                <span class="switch-slider"></span>
              </label>
            </div>
            <div class="form-row" style="margin-bottom:0">
              <button class="btn btn-soft btn-sm" data-action="mem-organize-preview" ${m.organizeBusy ? 'disabled' : ''}>${m.organizeBusy === 'preview' ? '<span class="spinner"></span><span>正在生成预览…</span>' : `${icon('search')} 预览整理结果`}</button>
              <button class="btn btn-secondary btn-sm" data-action="mem-organize-direct" ${m.organizeBusy ? 'disabled' : ''}>${m.organizeBusy === 'apply' ? '<span class="spinner"></span><span>正在整理…</span>' : `${icon('spark')} 直接整理`}</button>
            </div>
          </div>
          <div id="memory-organize-report">${renderMemoryOrganizeReport()}</div>
          <div id="memory-long-list">${loadingBlock()}</div>
        ` : `
          <div class="form-row mb-16">
            <div class="scope-field" style="max-width:none">
              <input class="input mono" data-input="mem-short-umo" list="mem-umo-datalist" placeholder="输入或选择会话 UMO（如 aiocqhttp:GroupMessage:123456）" value="${esc(m.shortInput || m.shortUmo)}">
              <datalist id="mem-umo-datalist">${m.umos.map((u) => `<option value="${esc(u)}"></option>`).join('')}</datalist>
            </div>
            <button class="btn btn-primary" data-action="mem-load-short">查询会话</button>
            <button class="btn btn-soft" data-action="mem-reflect" ${!(m.shortUmo || m.shortInput) ? 'disabled' : ''}>${icon('spark')} 触发反思提炼长期记忆</button>
            <button class="btn btn-danger-soft" data-action="mem-clear-short" ${!(m.shortUmo || m.shortInput) ? 'disabled' : ''}>清空该会话短期记忆</button>
          </div>
          <div id="memory-short-view">${loadingBlock()}</div>
        `}
      </div>
    `;
    renderMemoryStats();
    if (m.subTab === 'long') {
      if (!m.longItems && !m.longLoading) loadLongMemory();
      else renderLongMemoryList();
    } else {
      renderShortMemoryView();
    }
  }

  function renderMemoryStats() {
    const row = $('#memory-stats-row');
    if (!row) return;
    const stats = (state.memory.subTab === 'long' ? state.memory.longStats : state.memory.shortStats) || state.overview.data?.memory?.stats || {};
    row.innerHTML = `
      <div class="stat-card"><div class="stat-top"><span>长期记忆条数</span></div><div class="stat-value">${esc(stats.long_term_count ?? '—')}</div></div>
      <div class="stat-card"><div class="stat-top"><span>向量索引规模</span></div><div class="stat-value">${esc(stats.vector_index_size ?? '—')}</div></div>
      <div class="stat-card"><div class="stat-top"><span>短期会话数</span></div><div class="stat-value">${esc(stats.short_term_sessions ?? '—')}</div></div>
      <div class="stat-card"><div class="stat-top"><span>短期对话轮数</span></div><div class="stat-value">${esc(stats.short_term_turns ?? '—')}</div></div>
    `;
  }

  function renderMemoryOrganizeReport() {
    const report = state.memory.organizeReport;
    if (!report) return '';
    const beforeCount = Number(report.before_count ?? 0);
    const afterCount = Number(report.after_count ?? 0);
    const removedCount = Number(report.removed_count ?? Math.max(0, beforeCount - afterCount));
    const groups = Array.isArray(report.merged_groups) ? report.merged_groups : [];
    const isPreview = report.dry_run !== false;
    const skipped = String(report.llm_skipped_reason || '').trim();

    return `
      <div class="card organize-report-card" style="border-color:var(--pg-primary-border);margin-bottom:16px">
        <div class="card-header">
          <div>
            <h4 class="card-title" style="font-size:14px">${icon(isPreview ? 'search' : 'check')} ${isPreview ? '记忆整理预览报告（尚未修改数据）' : '记忆整理结果报告（已执行）'}</h4>
            <p class="card-desc">作用域：${state.memory.scopeFilter ? `<span class="mono">${esc(state.memory.scopeFilter)}</span>` : '全部作用域'} · 当前共 <strong>${esc(beforeCount)}</strong> 条 → ${isPreview ? '预计合并为' : '整理后为'} <strong>${esc(afterCount)}</strong> 条（减少 ${esc(removedCount)} 条）</p>
          </div>
          <span class="badge ${report.llm_used ? 'badge-primary' : 'badge-neutral'}">${report.llm_used ? '已使用模型合并' : '本地相似度整理'}</span>
        </div>
        ${skipped ? `<div class="callout callout-warn small mb-12">${icon('alert')}<div>模型合并未执行：${esc(skipped)}</div></div>` : ''}
        ${!isPreview && removedCount === 0 ? `<div class="small muted mb-8">本次整理没有发现需要合并的重复或冲突记忆。</div>` : ''}
        ${groups.length ? `
          <div class="organize-groups-list" style="max-height:320px;overflow-y:auto;display:flex;flex-direction:column;gap:8px;padding-right:4px">
            ${groups.map((g) => {
              const dropCount = Array.isArray(g.drop_ids) ? g.drop_ids.length : 0;
              const mergedTotal = dropCount + 1;
              return `<div class="memory-item" style="padding:10px 12px">
                <div class="memory-text" style="font-size:13px">${esc(g.text || '')}</div>
                <div class="memory-tags">
                  <span class="badge badge-info mono">${esc(g.scope_key || 'global')}</span>
                  <span class="badge badge-warn">合并 ${esc(mergedTotal)} 条</span>
                  ${dropCount ? `<span class="small muted">移除 ${esc(dropCount)} 条重复/冲突项</span>` : ''}
                </div>
              </div>`;
            }).join('')}
          </div>` : `<div class="small muted">没有需要合并的条目。</div>`}
        <div class="form-row mt-12" style="margin-bottom:0;justify-content:flex-end">
          ${isPreview ? `<button class="btn btn-primary btn-sm" data-action="mem-organize-apply" ${state.memory.organizeBusy ? 'disabled' : ''}>${state.memory.organizeBusy === 'apply' ? '<span class="spinner"></span><span>正在执行…</span>' : `${icon('check')} 确认执行此整理`}</button>` : ''}
          <button class="btn btn-secondary btn-sm" data-action="mem-organize-close" ${state.memory.organizeBusy ? 'disabled' : ''}>关闭预览</button>
        </div>
      </div>
    `;
  }

  function refreshMemoryOrganizeUI() {
    const box = $('#memory-organize-report');
    if (box) box.innerHTML = renderMemoryOrganizeReport();
    const useLlmInput = $('[data-change="memory-organize-use-llm"]');
    if (useLlmInput) useLlmInput.disabled = Boolean(state.memory.organizeBusy);
  }

  async function runMemoryOrganize(dryRun, btn) {
    const m = state.memory;
    if (m.organizeBusy) return;
    m.organizeBusy = dryRun ? 'preview' : 'apply';
    const buttons = $$('[data-action="mem-organize-preview"], [data-action="mem-organize-direct"]');
    buttons.forEach((b) => { b.disabled = true; });
    if (dryRun && btn) {
      btn.dataset.origHtml = btn.innerHTML;
      btn.innerHTML = '<span class="spinner"></span><span>正在生成预览…</span>';
    } else if (!dryRun && btn) {
      btn.dataset.origHtml = btn.innerHTML;
      btn.innerHTML = '<span class="spinner"></span><span>正在整理…</span>';
    }
    try {
      const body = {
        action: 'organize',
        dry_run: Boolean(dryRun),
        use_llm: m.organizeUseLlm !== false,
      };
      const scopeKey = String(m.scopeFilter || '').trim();
      if (scopeKey) body.scope_key = scopeKey;
      const report = await apiPost('memory/update', body);
      m.organizeReport = report || null;
      if (!dryRun) {
        const removed = Number(report?.removed_count ?? 0);
        showToast(`整理完成，减少 ${removed} 条重复/冲突记忆`);
        await loadLongMemory();
      }
      if (!dryRun && m.subTab === 'long') {
        m.organizeBusy = '';
        renderMemoryPage();
      } else {
        refreshMemoryOrganizeUI();
      }
    } catch (err) {
      showToast(errText(err), 'error');
    } finally {
      m.organizeBusy = '';
      buttons.forEach((b) => {
        b.disabled = false;
        if (b.dataset.origHtml) {
          b.innerHTML = b.dataset.origHtml;
          delete b.dataset.origHtml;
        }
      });
      refreshMemoryOrganizeUI();
    }
  }

  async function loadMemoryScopes(force = false) {
    if (state.memory.scopesLoaded && !force) return;
    try {
      const data = await apiGet('memory/scopes');
      const rawScopes = Array.isArray(data?.scopes) ? data.scopes : [];
      state.memory.scopes = rawScopes.map((s) => {
        if (typeof s === 'string') return { key: s, label: s };
        const key = s.scope_key || s.key || s.value || '';
        return { key, label: s.label ? `${s.label} (${key})` : key };
      }).filter((s) => s.key);
      state.memory.umos = Array.isArray(data?.umos) ? data.umos.map(String) : [];
      state.memory.scopesLoaded = true;
    } catch (err) {
      showToast(`作用域列表加载失败：${errText(err)}`, 'error');
    }
  }

  async function loadLongMemory() {
    state.memory.longLoading = true;
    const box = $('#memory-long-list');
    if (box) box.innerHTML = loadingBlock('检索长期记忆中…');
    try {
      const data = await apiGet('memory', { scope: state.memory.scopeFilter || undefined, limit: 300 });
      state.memory.longItems = Array.isArray(data?.long_term) ? data.long_term : [];
      if (data?.stats) state.memory.longStats = data.stats;
      renderLongMemoryList();
      renderMemoryStats();
    } catch (err) {
      if (box) box.innerHTML = `<div class="callout callout-danger">${icon('alert')}<div>${esc(errText(err))}</div></div>`;
      showToast(errText(err), 'error');
    } finally {
      state.memory.longLoading = false;
    }
  }

  function renderLongMemoryList() {
    const box = $('#memory-long-list');
    if (!box) return;
    const items = state.memory.longItems || [];
    if (!items.length) {
      box.innerHTML = emptyBlock('当前筛选条件下暂无长期记忆');
      return;
    }
    const impBadge = (imp) => {
      const n = Number(imp || 3);
      const cls = n >= 4 ? 'badge-danger' : n >= 3 ? 'badge-warn' : 'badge-neutral';
      return `<span class="badge ${cls}" title="重要度">重要度 ${esc(n)}</span>`;
    };
    box.innerHTML = `<div style="display:flex;flex-direction:column;gap:10px">${items.map((it, idx) => `
      <div class="memory-item">
        <div class="memory-text">${esc(it.text || it.content || '')}</div>
        <div class="memory-meta">
          <div class="memory-tags">
            <span class="badge badge-info mono">${esc(it.scope_key || 'global')}</span>
            ${impBadge(it.importance)}
            <span class="small muted">来源：${esc(it.source_name || '对话沉淀')}</span>
            <span class="small muted">${fmtTime(it.created_at)}</span>
          </div>
          <button class="btn btn-sm btn-danger-soft" data-action="mem-delete" data-id="${esc(it.id)}">删除</button>
        </div>
      </div>`).join('')}</div>`;
  }

  async function loadShortMemory(umo) {
    const target = String(umo || '').trim();
    if (!target) {
      const box = $('#memory-short-view');
      if (box) box.innerHTML = emptyBlock('请输入或选择要查看的会话 UMO');
      return;
    }
    state.memory.shortLoading = true;
    const box = $('#memory-short-view');
    if (box) box.innerHTML = loadingBlock('加载短期会话…');
    try {
      const data = await apiGet('memory', { umo: target });
      state.memory.shortUmo = target;
      state.memory.shortInput = target;
      state.memory.shortData = data?.short_term || { summary: '', messages: [] };
      if (data?.stats) state.memory.shortStats = data.stats;
      renderShortMemoryView();
      renderMemoryStats();
    } catch (err) {
      if (box) box.innerHTML = `<div class="callout callout-danger">${icon('alert')}<div>${esc(errText(err))}</div></div>`;
      showToast(errText(err), 'error');
    } finally {
      state.memory.shortLoading = false;
    }
  }

  function renderShortMemoryView() {
    const box = $('#memory-short-view');
    if (!box) return;
    if (state.memory.shortLoading) {
      box.innerHTML = loadingBlock('加载短期会话…');
      return;
    }
    if (!state.memory.shortData || !state.memory.shortUmo) {
      box.innerHTML = emptyBlock('输入 UMO 并点击「查询会话」，即可查看滚动摘要与最近对话气泡');
      return;
    }
    const st = state.memory.shortData;
    const msgs = Array.isArray(st.messages) ? st.messages : [];
    box.innerHTML = `
      <div class="mb-12 form-row" style="justify-content:space-between">
        <span class="small muted">当前会话：<span class="mono">${esc(state.memory.shortUmo)}</span></span>
        <span class="badge badge-neutral">${msgs.length} 条消息</span>
      </div>
      ${st.summary ? `<div class="callout mb-16">${icon('spark')}<div><strong>历史滚动摘要：</strong><br>${esc(st.summary)}</div></div>` : ''}
      ${msgs.length
        ? `<div class="chat-timeline">${msgs.map((m) => {
            const role = m.role === 'assistant' ? 'assistant' : 'user';
            return `<div class="bubble-row ${role}">
              <div class="bubble-role">${role === 'user' ? '用户 / 群友' : '大脑'}</div>
              <div class="bubble ${role}">${esc(m.content || '')}</div>
            </div>`;
          }).join('')}</div>`
        : emptyBlock('该会话暂无未压缩的短期对话消息（若有摘要请见上方，或尚未产生对话）')}
    `;
  }

  // ==========================================================================
  // 6. 读空气 Air Reader
  // ==========================================================================
  function renderAirPage() {
    const container = $('#page-content');
    container.innerHTML = `<div id="air-content">${loadingBlock('读取读空气模块状态…')}</div>`;
    if (state.air.loaded && state.air.data) renderAirContent();
    syncAirPolling();
  }

  async function loadAirReader(force = false) {
    if (state.air.loading) return;
    if (state.air.loaded && !force) {
      renderAirContent();
      return;
    }
    state.air.loading = true;
    const seq = ++state.air.seq;
    try {
      const data = await apiGet('air_reader');
      if (seq !== state.air.seq) return;
      state.air.data = data || { loaded: false, config: {}, groups: [] };
      state.air.loaded = true;
      // 若当前焦点在输入框内（如正在填群号或节奏参数），仅局部刷新避免打断输入或跳变
      const activeEl = document.activeElement;
      const isTypingInput = Boolean(
        activeEl &&
        $('#air-content')?.contains(activeEl) &&
        (activeEl.tagName === 'INPUT' || activeEl.tagName === 'TEXTAREA' || activeEl.tagName === 'SELECT')
      );
      if (isTypingInput) {
        const bannerBox = $('#air-banner-box');
        if (bannerBox) bannerBox.innerHTML = renderAirBanners();
        renderAirGroupStatesTable();
      } else {
        renderAirContent();
      }
    } catch (err) {
      const wrap = $('#air-content');
      if (wrap && !state.air.loaded) wrap.innerHTML = `<div class="card"><div class="callout callout-danger">${icon('alert')}<div>读空气接口加载失败：${esc(errText(err))}</div></div></div>`;
      throw err;
    } finally {
      if (seq === state.air.seq) state.air.loading = false;
    }
  }

  // 同步读空气 15s 自动轮询：只在当前 tab 为 air 且页面可见时计时
  function syncAirPolling() {
    const shouldPoll = state.tab === 'air' && (typeof document.hidden === 'boolean' ? !document.hidden : true);
    if (shouldPoll && !airPollTimer) {
      airPollTimer = setInterval(() => {
        if (state.tab !== 'air' || document.hidden || state.air.loading) return;
        const activeEl = document.activeElement;
        if (activeEl && $('#air-content')?.contains(activeEl) && (activeEl.tagName === 'INPUT' || activeEl.tagName === 'TEXTAREA')) return;
        loadAirReader(true).catch(() => {});
      }, 15000);
    } else if (!shouldPoll && airPollTimer) {
      clearInterval(airPollTimer);
      airPollTimer = null;
    }
  }

  function formatRemainShort(seconds) {
    const sec = Math.max(0, Math.ceil(Number(seconds || 0)));
    const m = Math.floor(sec / 60);
    const s = sec % 60;
    return m > 0 ? `${m}m ${s}s` : `${s}s`;
  }

  function renderAirBanners() {
    const data = state.air.data || { loaded: false, config: {}, groups: [] };
    const cfg = data.config || {};
    const allowed = Array.isArray(cfg.allowed_groups) ? cfg.allowed_groups.map(String) : [];
    const hasStar = allowed.includes('*');
    const groupStates = Array.isArray(data.group_states) ? data.group_states : [];
    const anyGroupAirEnabled = groupStates.some((g) => Boolean(g.air_enabled));
    const policyNote = String(data.policy_note || '').trim();

    let banner = '';
    if (hasStar) {
      banner = `<div class="callout callout-warn">${icon('alert')}<div><strong>已对所有群开放插话（*），请谨慎使用！</strong> 机器人会在满足节奏条件时主动加入任意群聊对话，建议优先按具体群号白名单开放。</div></div>`;
    } else if (!allowed.length && !anyGroupAirEnabled) {
      banner = `<div class="callout callout-success">${icon('shield')}<div><strong>当前没有任何群开启插话（只记录群聊缓冲）。</strong> 未开启的群仅保留群聊上下文旁听，绝不会主动发言。</div></div>`;
    } else if (!allowed.length && anyGroupAirEnabled) {
      const enabledCount = groupStates.filter((g) => g.air_enabled).length;
      banner = `<div class="callout">${icon('info')}<div>模块附加白名单（allowed_groups）为空，但已通过门禁桶/群开关为 <strong>${esc(enabledCount)}</strong> 个群开启插话；未开启的群仅做旁听缓冲。</div></div>`;
    } else {
      banner = `<div class="callout">${icon('info')}<div>模块附加白名单已对 <strong>${allowed.length}</strong> 个指定群开放插话（各群实际开关另以门禁桶设置为准）；未开启插话的群仅做旁听缓冲。</div></div>`;
    }

    return `
      ${!data.loaded ? `<div class="card"><div class="callout callout-warn">${icon('alert')}<div>读空气附属模块当前未加载（loaded = false）。请先在「附属模块」页面加载或重载 <span class="mono">air_reader</span>。</div></div></div>` : ''}
      ${policyNote ? `<div class="callout small air-policy-note">${icon('info')}<div>${esc(policyNote)}</div></div>` : ''}
      <div class="mt-8">${banner}</div>
    `;
  }

  function renderAirGroupStatesTable() {
    const box = $('#air-group-states-box');
    if (!box) return;
    const data = state.air.data || {};
    const groupStates = Array.isArray(data.group_states) ? data.group_states : [];
    const toggling = state.air.toggling || {};

    if (!groupStates.length) {
      box.innerHTML = emptyBlock('暂无已知群聊（可先在上方输入群号开启，或等待收到群消息后自动出现）');
      return;
    }

    const rows = groupStates.map((g) => {
      const gid = String(g.group_id ?? '');
      const airEnabled = Boolean(g.air_enabled);
      const moduleAllowed = Boolean(g.module_allowed);
      const busy = Boolean(toggling[gid]);
      const replies = Number(g.replies_this_hour ?? 0);
      const maxReplies = Number(g.max_replies_per_hour ?? 0);
      const mutedRem = Number(g.muted_remaining || 0);
      const cooldownRem = Number(g.cooldown_remaining || 0);
      const bufferSize = Number(g.buffer_size ?? 0);
      const pendingCount = Number(g.pending_count ?? 0);
      const inFlight = Boolean(g.in_flight);
      const reason = String(g.last_reason || '').trim() || '尚未触发判定';
      const name = groupNameOf(gid);

      let statusHtml = '';
      if (mutedRem > 0) {
        statusHtml = `<span class="badge badge-purple">捂嘴禁言中 · 剩余 ${esc(formatRemainShort(mutedRem))}</span>`;
      } else if (cooldownRem > 0) {
        statusHtml = `<span class="badge badge-warn">冷却中 · 剩余 ${esc(Math.ceil(cooldownRem))}s</span>`;
      } else {
        statusHtml = `<span class="small" style="color:var(--pg-success);font-weight:600"><i class="dot ok"></i>可插话</span>`;
      }

      return `
        <tr${busy ? ' class="air-row-busy"' : ''}>
          <td>
            <div class="mono" style="font-weight:600">${esc(gid)}</div>
            ${name ? `<div class="small muted" style="margin-top:2px;max-width:200px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(name)}">${esc(name)}</div>` : ''}
          </td>
          <td>
            <div style="display:flex;align-items:center;gap:8px">
              <label class="switch">
                <input type="checkbox" data-change="toggle-air-group" data-gid="${esc(gid)}" ${airEnabled ? 'checked' : ''} ${busy ? 'disabled' : ''} aria-label="开启群 ${esc(gid)} 插话">
                <span class="switch-slider"></span>
              </label>
              ${busy ? '<span class="spinner spinner-xs"></span>' : ''}
            </div>
          </td>
          <td><span class="badge ${moduleAllowed ? 'badge-success' : 'badge-warn'}">${moduleAllowed ? '模块已放行' : '模块被门禁拦截'}</span></td>
          <td class="mono">${esc(replies)} / ${esc(maxReplies)}</td>
          <td>${statusHtml}</td>
          <td>
            <div class="mono">${esc(bufferSize)} / <span title="待判定新消息">${esc(pendingCount)}</span></div>
            <div class="small muted" style="max-width:260px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;margin-top:3px" title="${esc(reason)}">
              ${inFlight ? '<span class="badge badge-primary" style="margin-right:4px"><span class="spinner spinner-xs"></span>判定中</span>' : ''}${esc(reason)}
            </div>
          </td>
        </tr>`;
    }).join('');

    box.innerHTML = `<div class="table-wrap"><table class="pg-table air-state-table"><thead><tr>
      <th>群号</th><th>插话开关</th><th>门禁模块状态</th><th>本小时插话</th><th>冷却 / 禁言状态</th><th>缓冲 / 待判定 · 最近判定原因</th>
    </tr></thead><tbody>${rows}</tbody></table></div>`;
  }

  function renderAirContent() {
    const wrap = $('#air-content');
    if (!wrap) return;
    const data = state.air.data || { loaded: false, config: {}, groups: [] };
    const cfg = data.config || {};
    const allowed = Array.isArray(cfg.allowed_groups) ? cfg.allowed_groups.map(String) : [];
    const rawGroups = data.groups || [];
    const groupList = Array.isArray(rawGroups)
      ? rawGroups
      : Object.entries(rawGroups).map(([gid, v]) => ({ group_id: gid, ...(v || {}) }));

    const groupRows = groupList.map((g) => {
      const gid = g.group_id ?? g.gid ?? g.id ?? '';
      const buf = g.buffer_count ?? g.buffer_size ?? (Array.isArray(g.records) ? g.records.length : (g.records ?? 0));
      const pending = g.pending_count ?? g.pending ?? 0;
      const judging = Boolean(g.in_flight ?? g.judging ?? g.is_judging);
      const reason = g.last_reason ?? g.reason ?? '尚未触发判定';
      const lastTs = g.last_reply_at ?? g.last_reply_ts ?? g.last_bot_ts ?? g.last_reply_time ?? 0;
      const statesArr = Array.isArray(data.group_states) ? data.group_states : [];
      const stItem = statesArr.find((s) => String(s.group_id) === String(gid));
      const isOpen = stItem ? Boolean(stItem.air_enabled) : (allowed.includes('*') || allowed.includes(String(gid)));
      return `
        <tr>
          <td>
            <div class="mono" style="font-weight:600">${esc(gid)}</div>
            <span class="badge ${isOpen ? 'badge-success' : 'badge-neutral'}" style="margin-top:3px">${isOpen ? '允许插话' : '仅旁听'}</span>
          </td>
          <td>${esc(buf)}</td>
          <td>${esc(pending)}</td>
          <td><span class="badge ${judging ? 'badge-warn' : 'badge-neutral'}">${judging ? '判定中' : '空闲'}</span></td>
          <td style="max-width:340px;white-space:normal">${esc(reason)}</td>
          <td class="small">${lastTs ? esc(fmtTime(lastTs)) : '从未插话'}</td>
        </tr>`;
    }).join('');

    wrap.innerHTML = `
      <div id="air-banner-box">${renderAirBanners()}</div>

      <div class="card mt-16">
        <div class="card-header">
          <div>
            <h3 class="card-title">${icon('ear')} 各群读空气开关与实时状态</h3>
            <p class="card-desc">统一联动门禁 <span class="mono">air_reader</span> 模块开关与附加白名单；若门禁模块被拦截（或全局大脑未开启），插话不会真正发出</p>
          </div>
          <div class="card-actions" style="align-items:center">
            <span class="small muted">每 15 秒自动刷新读空气状态</span>
            <button class="btn btn-secondary btn-sm" data-action="air-refresh">${icon('refresh')} 刷新状态</button>
          </div>
        </div>
        <div class="form-row mb-12">
          <input class="input" style="max-width:300px" data-input="air-group-input" placeholder="输入群号（或 * 表示全部群）" value="${esc(state.air.groupInput)}">
          <button class="btn btn-primary" data-action="air-add-group">${icon('plus')} 开启插话</button>
        </div>
        <div id="air-group-states-box"></div>
      </div>

      <details class="card mt-16 air-allowlist-details">
        <summary class="air-allowlist-summary">
          <span>手动维护附加白名单（仅未建桶群生效）· 当前 ${allowed.length} 项</span>
          <span class="small muted">展开查看与编辑</span>
        </summary>
        <div class="mt-12">
          <p class="card-desc mb-12">附加白名单（allowed_groups）主要约束未在门禁单独建桶的群；对已建桶群优先受上方「门禁模块状态」与各群开关控制。点击群号右侧 × 可从附加白名单移除（不会关闭已建桶群的门禁开关，建桶群请用上方开关）。</p>
          <div class="chip-list mb-12">
            ${allowed.length
              ? allowed.map((gid) => `<span class="chip ${gid === '*' ? 'chip-block' : 'chip-allow'} mono">${gid === '*' ? '*（所有群）' : esc(gid)}<button class="chip-remove" data-action="air-remove-group" data-gid="${esc(gid)}" title="从附加白名单移除该群">${icon('x')}</button></span>`).join('')
              : '<span class="small muted">附加白名单为空</span>'}
          </div>
        </div>
      </details>

      <div class="card mt-16">
        <div class="card-header">
          <div>
            <h3 class="card-title">${icon('save')} 插话节奏参数</h3>
            <p class="card-desc">参数保存后持久化到模块配置文件，并立即作用于当前运行实例</p>
          </div>
          <button class="btn btn-primary" data-action="air-save-config">${icon('save')} 保存参数配置</button>
        </div>
        <div class="form-grid">
          ${AIR_PARAMS.map((p) => `
            <div class="field-group">
              <label class="field-label" for="air-param-${p.key}">${esc(p.label)}</label>
              <div style="display:flex;align-items:center;gap:8px">
                <input class="input" type="number" id="air-param-${p.key}" data-air-param="${p.key}" value="${esc(cfg[p.key] ?? '')}" min="${p.min}" step="${p.step}">
                <span class="small muted" style="white-space:nowrap">${esc(p.unit)}</span>
              </div>
              <div class="field-hint">${esc(p.desc)}</div>
            </div>`).join('')}
        </div>
      </div>

      <div class="card mt-16">
        <div class="card-header">
          <div>
            <h3 class="card-title">${icon('overview')} 运行时缓冲与判定状态</h3>
            <p class="card-desc">展示内存中已有群缓冲的实时统计（随收到群消息而变化）</p>
          </div>
          <button class="btn btn-secondary btn-sm" data-action="air-refresh">${icon('refresh')} 刷新运行状态</button>
        </div>
        ${groupList.length
          ? `<div class="table-wrap"><table class="pg-table"><thead><tr><th>群号 / 模式</th><th>缓冲条数</th><th>待判定新消息</th><th>判定状态</th><th>最近判定原因</th><th>最近插话时间</th></tr></thead><tbody>${groupRows}</tbody></table></div>`
          : emptyBlock('暂无群聊缓冲记录（还没有收到群消息或模块未加载）')}
      </div>
    `;
    renderAirGroupStatesTable();
  }

  async function airSetGroup(gid, enabled, btn, mode = 'toggle') {
    const key = String(gid || '').trim();
    if (!key) return;
    state.air.toggling[key] = true;
    renderAirGroupStatesTable();
    const action = mode === 'set' ? 'set_group' : 'toggle_group';
    try {
      const req = apiPost('air_reader/update', { action, group_id: key, enabled: Boolean(enabled) });
      const data = btn ? await withBtnLoading(btn, req) : await req;
      if (data && typeof data === 'object' && (Array.isArray(data.group_states) || data.config)) {
        state.air.data = data;
        state.air.loaded = true;
        const bannerBox = $('#air-banner-box');
        if (bannerBox) bannerBox.innerHTML = renderAirBanners();
        renderAirGroupStatesTable();
      } else {
        await loadAirReader(true);
      }
      showToast(enabled ? `已开启群 ${key} 读空气插话` : `已关闭群 ${key} 读空气插话`);
    } catch (err) {
      showToast(errText(err), 'error');
      try {
        state.air.loaded = false;
        await loadAirReader(true);
      } catch (reloadErr) {
        showToast(errText(reloadErr), 'error');
      }
    } finally {
      delete state.air.toggling[key];
      renderAirGroupStatesTable();
    }
  }

  // ==========================================================================
  // 6.5 知识库 Knowledge Base（桥接 AstrBot 原生知识库）
  // ==========================================================================
  function kbModel() {
    const raw = state.kb.data || {};
    const bindings = raw.bindings || {};
    const cfg = raw.config || {};
    const groups = {};
    if (bindings.groups && typeof bindings.groups === 'object' && !Array.isArray(bindings.groups)) {
      for (const [gid, list] of Object.entries(bindings.groups)) {
        groups[String(gid)] = Array.isArray(list) ? list.map(String) : [];
      }
    }
    return {
      kbs: Array.isArray(raw.kbs) ? raw.kbs : [],
      global: Array.isArray(bindings.global) ? bindings.global.map(String) : [],
      groups,
      config: {
        kb_enabled: cfg.kb_enabled !== false,
        kb_mode: cfg.kb_mode === 'auto_inject' ? 'auto_inject' : 'agentic',
        kb_top_k: Math.min(10, Math.max(1, Number(cfg.kb_top_k) || 5)),
      },
    };
  }

  function kbSameNames(a, b) {
    const sa = new Set((a || []).map(String));
    const sb = new Set((b || []).map(String));
    if (sa.size !== sb.size) return false;
    for (const x of sa) if (!sb.has(x)) return false;
    return true;
  }

  function kbGroupStatus(gid) {
    const key = String(gid || '').trim();
    const model = kbModel();
    const hasOverride = Boolean(key) && Object.prototype.hasOwnProperty.call(model.groups, key);
    const explicitList = hasOverride ? model.groups[key] : [];
    return {
      gid: key,
      hasOverride,
      explicitList,
      effectiveList: hasOverride ? explicitList : model.global,
      mode: !hasOverride ? 'inherit' : explicitList.length ? 'custom' : 'off',
    };
  }

  function syncKbGroupSelection(gid) {
    const st = kbGroupStatus(gid);
    state.kb.groupLoadedGid = st.gid;
    state.kb.groupSelected = [...st.effectiveList];
    state.kb.groupDirty = false;
    return st;
  }

  function applyKbData(data, { resetGroup = true } = {}) {
    state.kb.data = data && typeof data === 'object' ? data : {};
    state.kb.error = null;
    state.kb.loaded = true;
    const model = kbModel();
    state.kb.globalSelected = [...model.global];
    state.kb.globalDirty = false;
    if (resetGroup || state.kb.groupLoadedGid !== state.kb.groupInput.trim()) {
      syncKbGroupSelection(state.kb.groupInput.trim());
    } else if (!state.kb.groupDirty && !state.kb.groupSelected.length && model.global.length) {
      const st = kbGroupStatus(state.kb.groupLoadedGid);
      if (st.mode === 'inherit') state.kb.groupSelected = [...st.effectiveList];
    }
  }

  async function loadKnowledgeBase(force = false) {
    if (!force && state.kb.loaded) {
      renderKbContent();
      return state.kb.data;
    }
    if (inflight.has('kb')) return inflight.get('kb');
    state.kb.loading = true;
    renderKbContent();
    const p = apiGet('kb')
      .then((data) => {
        applyKbData(data);
        renderKbContent();
        return state.kb.data;
      })
      .catch((err) => {
        state.kb.error = errText(err);
        renderKbContent();
        throw err;
      })
      .finally(() => {
        state.kb.loading = false;
        inflight.delete('kb');
      });
    inflight.set('kb', p);
    return p;
  }

  function renderKnowledgeBasePage() {
    const container = $('#page-content');
    container.innerHTML = `<div id="kb-content" style="display:flex;flex-direction:column;gap:18px">${loadingBlock('正在加载知识库绑定配置…')}</div>`;
    if (state.kb.loaded) renderKbContent();
    else if (state.kb.error) renderKbContent();
  }

  function renderKbKbListHTML(scope, checkedNames) {
    const model = kbModel();
    if (!model.kbs.length) {
      return emptyBlock('暂无可绑定的知识库。请先在 AstrBot 原生「知识库」页面创建并上传文档。');
    }
    const changeKey = scope === 'global' ? 'kb-toggle-global' : 'kb-toggle-group';
    return `<div class="kb-list-grid"${scope === 'global' ? ' id="kb-global-list"' : ' id="kb-group-list"'}>${model.kbs.map((kb) => {
      const name = String(kb.name ?? '');
      const checked = checkedNames.includes(name);
      const desc = String(kb.description || '').trim();
      const docs = Number(kb.doc_count) || 0;
      const chunks = Number(kb.chunk_count) || 0;
      return `
        <label class="kb-check-item${checked ? ' checked' : ''}">
          <input type="checkbox" data-change="${changeKey}" data-name="${esc(name)}" ${checked ? 'checked' : ''}>
          <div style="flex:1;min-width:0">
            <div class="kb-check-name">${esc(name || '（未命名知识库）')}</div>
            ${desc ? `<div class="kb-check-desc" title="${esc(desc)}">${esc(desc)}</div>` : ''}
            <div class="kb-check-stats">${esc(docs)} 篇文档 · ${esc(chunks)} 个片段</div>
          </div>
        </label>`;
    }).join('')}</div>`;
  }

  function renderKbGroupKnownChips() {
    const known = knownGroupsSorted().map((g) => g.gid);
    const set = new Set(known);
    Object.keys(state.overview.data?.group_names || {}).forEach((g) => { if (g && !set.has(String(g))) { set.add(String(g)); known.push(String(g)); } });
    Object.keys(kbModel().groups).forEach((g) => { if (g && !set.has(String(g))) { set.add(String(g)); known.push(String(g)); } });
    const all = known;
    const current = state.kb.groupInput.trim();
    const shown = state.kb.knownExpanded ? all.slice(0, 48) : all.slice(0, 12);
    const groups = kbModel().groups;
    return `
      <div class="known-groups-box">
        <div class="known-groups-head">
          <span class="field-label" style="margin:0">${icon('users')} 已知活跃群（点击快速填入并查看绑定）</span>
          <div class="form-row" style="gap:8px">
            <span class="small muted">${all.length ? `共 ${all.length} 个候选群` : '收到群消息后会自动记录活跃群，也可直接输入群号'}</span>
            ${all.length > 12 ? `<button type="button" class="btn btn-sm btn-ghost" data-action="kb-toggle-known">${state.kb.knownExpanded ? '收起' : `展开更多（+${all.length - 12}）`}</button>` : ''}
          </div>
        </div>
        ${all.length
          ? `<div class="chip-list mt-8">${shown.map((gid) => {
              const name = groupNameOf(gid);
              const custom = Object.prototype.hasOwnProperty.call(groups, gid);
              return `<button type="button" class="known-group-chip ${gid === current ? 'active' : ''}" data-action="kb-pick-group" data-gid="${esc(gid)}" title="${esc(groupLabel(gid))}${custom ? '（已配置群级专属绑定）' : '（继承全局）'}">
                ${name ? `<span class="kg-name">${esc(name)}</span> <span class="kg-gid mono">${esc(gid)}</span>` : `<span class="kg-gid mono">${esc(gid)}</span>`}
                ${custom ? `<i class="dot ${groups[gid].length ? 'ok' : 'warn'}" title="已配置群级绑定"></i>` : ''}
              </button>`;
            }).join('')}</div>`
          : ''}
      </div>`;
  }

  function renderKbGroupEditorHTML() {
    const st = kbGroupStatus(state.kb.groupInput);
    if (!st.gid) {
      return `<div class="callout mt-16">${icon('info')}<div>输入群号或点击上方「已知活跃群」标签后，这里会立即显示该群当前的知识库绑定继承状态与可勾选的专属知识库列表。</div></div>`;
    }

    let badgeHtml = '';
    if (st.mode === 'inherit') {
      const effText = st.effectiveList.length ? st.effectiveList.join('、') : '无（全局暂未绑定知识库）';
      badgeHtml = `<span class="badge badge-info kb-badge-wrap">继承全局绑定（当前生效：${esc(effText)}）</span>`;
    } else if (st.mode === 'custom') {
      badgeHtml = `<span class="badge badge-success">本群专属绑定</span><span class="small muted">当前生效：${esc(st.explicitList.join('、'))}</span>`;
    } else {
      badgeHtml = `<span class="badge badge-warn">本群已显式关闭知识库（不继承全局）</span>`;
    }

    const busy = state.kb.groupSaving;
    return `
      <div class="form-row mb-12" style="gap:8px">
        <span class="small muted">目标群：<strong class="mono">${esc(st.gid)}</strong></span>
        ${badgeHtml}
      </div>
      ${renderKbKbListHTML('group', state.kb.groupSelected)}
      <div class="field-hint mt-8">
        ${st.mode === 'inherit'
          ? '提示：该群当前继承全局默认。若修改上方勾选后点击「保存本群绑定」，将生成覆盖全局的本群专属配置，此后全局变更不再影响本群。'
          : st.mode === 'off'
            ? '该群当前被设置为「不绑定任何知识库」。如需恢复默认，可点击「恢复继承全局」；如需指定库，请勾选后保存。'
            : '该群使用专属绑定列表；全局默认绑定调整不会影响本群，除非点击「恢复继承全局」。'}
      </div>
      <div class="form-row mt-12" style="gap:10px;justify-content:space-between">
        <div class="form-row" style="gap:10px">
          <button class="btn btn-primary" data-action="kb-save-group" ${busy ? 'disabled' : ''}>${icon('save')} 保存本群绑定</button>
          <button class="btn btn-secondary" data-action="kb-disable-group" ${busy || st.mode === 'off' ? 'disabled' : ''} title="将该群绑定设为空列表，既不绑定库也不继承全局">${icon('x')} 为该群关闭知识库</button>
        </div>
        <button class="btn btn-ghost" data-action="kb-reset-group" ${busy || !st.hasOverride ? 'disabled' : ''} title="${st.hasOverride ? '删除本群专属覆盖，重新跟随全局默认绑定' : '当前已是继承全局状态'}">${icon('refresh')} 恢复继承全局</button>
      </div>`;
  }

  function renderKbGroupBindingsTableHTML() {
    const groups = kbModel().groups;
    const entries = Object.entries(groups);
    if (!entries.length) {
      return emptyBlock('暂无群级专属绑定，所有群均继承全局设置');
    }
    const busy = state.kb.groupSaving;
    const rows = entries.map(([gid, names]) => {
      const name = groupNameOf(gid);
      const modeHtml = names.length
        ? `<div class="chip-list">${names.map((n) => `<span class="chip">${esc(n)}</span>`).join('')}</div>`
        : `<span class="badge badge-warn">不绑定知识库（已关闭继承）</span>`;
      return `<tr>
        <td>
          ${name ? `<div style="font-weight:600">${esc(name)}</div><div class="mono small muted">${esc(gid)}</div>` : `<div class="mono" style="font-weight:600">${esc(gid)}</div>`}
        </td>
        <td>${modeHtml}</td>
        <td>
          <div class="row-actions">
            <button class="btn btn-sm btn-soft" data-action="kb-edit-group-row" data-gid="${esc(gid)}" ${busy ? 'disabled' : ''}>编辑</button>
            <button class="btn btn-sm btn-ghost" data-action="kb-reset-group-row" data-gid="${esc(gid)}" ${busy ? 'disabled' : ''}>恢复继承全局</button>
          </div>
        </td>
      </tr>`;
    }).join('');
    return `<div class="table-wrap"><table class="pg-table"><thead><tr><th style="width:230px">群名（群号）</th><th>绑定模式 / 知识库</th><th style="width:200px">操作</th></tr></thead><tbody>${rows}</tbody></table></div>`;
  }

  function renderKbContent() {
    const wrap = $('#kb-content');
    if (!wrap || state.tab !== 'kb') return;
    if (!state.kb.loaded && !state.kb.data) {
      if (state.kb.error) {
        wrap.innerHTML = `<div class="card"><div class="callout callout-danger">${icon('alert')}<div>知识库配置加载失败：${esc(state.kb.error)}</div></div><div class="form-row mt-12"><button class="btn btn-primary" data-action="kb-refresh">${icon('refresh')} 重新加载</button></div></div>`;
      } else {
        wrap.innerHTML = loadingBlock('正在加载知识库绑定配置…');
      }
      return;
    }

    const model = kbModel();
    const cfg = model.config;
    const topKOptions = Array.from({ length: 10 }, (_, i) => i + 1)
      .map((n) => `<option value="${n}" ${cfg.kb_top_k === n ? 'selected' : ''}>${n} 个片段</option>`).join('');
    const savingCfg = state.kb.savingConfig;

    wrap.innerHTML = `
      <div class="policy-banner policy-banner-compact">
        <div class="policy-banner-icon" style="background:var(--pg-primary-soft);color:var(--pg-primary);border-color:var(--pg-primary-border)">${icon('book')}</div>
        <div class="policy-banner-main">
          <div class="policy-banner-title-row">
            <span class="policy-banner-title">桥接 AstrBot 原生知识库</span>
            <span class="badge ${cfg.kb_enabled ? 'badge-success' : 'badge-neutral'}">${cfg.kb_enabled ? '知识库检索已启用' : '知识库检索未启用'}</span>
          </div>
          <p class="policy-banner-desc" style="margin-bottom:0">
            知识库的创建、文档上传（PDF / TXT / MD / 网页等）与切片请先在 <strong>AstrBot 原生「知识库」页面</strong> 完成。在这里把建好的知识库分配给 Paper Gate 大脑使用——支持全局共享或按群定制。
          </p>
        </div>
        <div class="card-actions" style="align-self:center">
          <button class="btn btn-secondary btn-sm" data-action="kb-refresh">${icon('refresh')} 刷新知识库列表</button>
        </div>
      </div>

      ${!model.kbs.length ? `
        <div class="card kb-empty-guide">
          <div class="card-header" style="margin-bottom:8px">
            <h3 class="card-title">${icon('alert')} 暂未检测到 AstrBot 原生知识库</h3>
          </div>
          <p class="card-desc" style="font-size:13px;color:var(--pg-text);line-height:1.7">
            请先到 <strong>AstrBot 左侧菜单 → 知识库</strong> 创建一个知识库并上传文档，创建完成后回到本页点击右上角「刷新」（或上方「刷新知识库列表」按钮）即可绑定。
          </p>
        </div>` : ''}

      <div class="card">
        <div class="card-header">
          <div>
            <h3 class="card-title">${icon('spark')} 检索模式与总开关</h3>
            <p class="card-desc">控制 Paper Gate 大脑是否以及如何使用已绑定的知识库；切换后立即保存生效</p>
          </div>
          ${savingCfg ? `<span class="small muted"><span class="spinner spinner-xs" style="width:13px;height:13px;display:inline-block;vertical-align:-2px;margin-right:4px"></span>正在保存…</span>` : ''}
        </div>
        <div class="switch-row" style="padding-top:0">
          <div class="switch-text">
            <div class="switch-name">启用知识库检索</div>
            <div class="switch-desc">总开关。关闭后 Paper Gate 不会检索或注入任何已绑定的知识库（绑定关系仍会保留）。</div>
          </div>
          <label class="switch">
            <input type="checkbox" data-change="kb-toggle-enabled" ${cfg.kb_enabled ? 'checked' : ''} ${savingCfg ? 'disabled' : ''} aria-label="启用知识库检索">
            <span class="switch-slider"></span>
          </label>
        </div>
        <div class="kb-modes-grid mt-12">
          <label class="kb-mode-card ${cfg.kb_mode === 'agentic' ? 'on' : ''} ${savingCfg ? 'disabled' : ''}">
            <input type="radio" name="kb-mode" value="agentic" data-change="kb-set-mode" ${cfg.kb_mode === 'agentic' ? 'checked' : ''} ${savingCfg ? 'disabled' : ''}>
            <div>
              <div class="kb-mode-title">模型按需查询（工具模式 · 推荐）</div>
              <div class="kb-mode-desc">挂载 <span class="mono">paper_gate_kb_search</span> 工具，模型觉得需要查资料时才主动检索。最省 token，日常闲聊不受干扰。</div>
            </div>
          </label>
          <label class="kb-mode-card ${cfg.kb_mode === 'auto_inject' ? 'on' : ''} ${savingCfg ? 'disabled' : ''}">
            <input type="radio" name="kb-mode" value="auto_inject" data-change="kb-set-mode" ${cfg.kb_mode === 'auto_inject' ? 'checked' : ''} ${savingCfg ? 'disabled' : ''}>
            <div>
              <div class="kb-mode-title">每轮自动检索注入</div>
              <div class="kb-mode-desc">每轮对话自动用提问内容检索绑定的知识库，把相关资料临时注入给模型参考（最多约 2500 字），不占用工具调用轮次。</div>
            </div>
          </label>
        </div>
        <hr class="divider">
        <div class="form-row" style="justify-content:space-between;gap:16px">
          <div>
            <div class="switch-name">检索片段数量（kb_top_k）</div>
            <div class="switch-desc">每次检索最多返回的知识片段数（1~10，默认 5）。片段越多上下文越全，但消耗 token 也越多。</div>
          </div>
          <select class="select input-inline" data-change="kb-set-topk" ${savingCfg ? 'disabled' : ''} aria-label="检索片段数量">${topKOptions}</select>
        </div>
      </div>

      <form class="card" id="kb-debug" autocomplete="off">
        <div class="card-header">
          <div>
            <h3 class="card-title">${icon('search')} 检索调试</h3>
            <p class="card-desc">按已保存的绑定检索，不调用对话模型。可能调用 Embedding / Rerank 服务并产生费用，请勿输入敏感信息。</p>
          </div>
          <button class="btn btn-secondary btn-sm" type="reset">清空</button>
        </div>
        <div class="form-row">
          <label class="field-label">测试问题（最多 300 字）<input class="input" name="query" placeholder="输入要在知识库中查找的内容" required></label>
          <label class="field-label">群号（留空使用全局绑定）<input class="input" name="group_id" list="kb-group-datalist" placeholder="输入或选择群号"></label>
          <button class="btn btn-primary" type="submit">开始检索</button>
        </div>
        <div id="kb-debug-results" aria-live="polite"></div>
      </form>

      <div class="card" id="kb-global-card">
        <div class="card-header">
          <div>
            <h3 class="card-title">${icon('db')} 全局默认绑定</h3>
            <p class="card-desc">私聊以及未单独指定绑定的群，默认使用这里的全局知识库列表；留空则表示默认不绑定任何知识库。</p>
          </div>
          <span id="kb-global-dirty-badge" class="badge ${state.kb.globalDirty ? 'badge-warn' : 'badge-neutral'}">${state.kb.globalDirty ? '有未保存更改' : '已与服务器配置同步'}</span>
        </div>
        ${renderKbKbListHTML('global', state.kb.globalSelected)}
        <div id="kb-global-missing-hint"></div>
        <div class="form-row mt-16" style="justify-content:space-between">
          <span class="small muted">已勾选 <strong id="kb-global-count">${state.kb.globalSelected.length}</strong> 个知识库 · 修改勾选后需点击保存生效</span>
          <div class="form-row" style="gap:8px">
            <button class="btn btn-ghost btn-sm" data-action="kb-prune-global" id="kb-global-prune-btn" style="display:none">清理失效项</button>
            <button class="btn btn-primary" id="kb-global-save-btn" data-action="kb-save-global" ${!state.kb.globalDirty || state.kb.savingGlobal ? 'disabled' : ''}>${icon('save')} 保存全局绑定</button>
          </div>
        </div>
      </div>

      <div class="card" id="kb-group-card">
        <div class="card-header">
          <div>
            <h3 class="card-title">${icon('users')} 按群绑定（覆盖全局默认）</h3>
            <p class="card-desc">为特定群指定专属知识库、强制不绑定知识库，或恢复跟随全局默认。三种状态互斥，一目了然。</p>
          </div>
        </div>
        <div class="scope-bar" style="align-items:flex-end">
          <div class="scope-field kb-group-picker" style="max-width:360px">
            <label class="field-label" for="kb-group-input">目标群号</label>
            <input class="input" id="kb-group-input" data-input="kb-group-input" list="kb-group-datalist" placeholder="输入群号或从下拉选择（如 123456）" value="${esc(state.kb.groupInput)}">
            <div class="scope-group-name-hint" id="kb-group-name-hint">${renderScopeGroupHintHTML(state.kb.groupInput)}</div>
          </div>
          <div class="field-group" style="flex:0;min-width:0">
            <button class="btn btn-soft" data-action="kb-load-group">${icon('check')} 加载该群绑定</button>
          </div>
        </div>
        <datalist id="kb-group-datalist">${buildGroupDatalistOptions()}</datalist>
        <div id="kb-group-known-chips">${renderKbGroupKnownChips()}</div>
        <div id="kb-group-editor">${renderKbGroupEditorHTML()}</div>
        <hr class="divider" style="margin:20px 0 16px">
        <div class="field-label" style="font-size:13px;color:var(--pg-text);margin-bottom:10px">已配置群绑定清单（${Object.keys(model.groups).length}）</div>
        <div id="kb-group-bindings-table">${renderKbGroupBindingsTableHTML()}</div>
      </div>
    `;
    refreshKbGlobalFooterUI();

    // 输入与结果只保留在当前表单；切页、重绘或编辑条件后丢弃在途响应。
    const form = $('#kb-debug'), output = $('#kb-debug-results');
    const submit = form.querySelector('[type="submit"]');
    let seq = 0;
    form.oninput = form.onreset = () => {
      seq++;
      submit.disabled = false;
      output.replaceChildren();
    };
    form.onsubmit = async (event) => {
      event.preventDefault();
      if (submit.disabled || !form.isConnected) return;
      const query = form.elements.query.value.trim(), group_id = form.elements.group_id.value.trim();
      if (!query || [...query].length > 300) {
        output.textContent = '请输入 1 至 300 字的测试问题。';
        return;
      }
      if ([...group_id].length > 128 || /[\s\p{C}]/u.test(group_id)) {
        output.textContent = '群号最多 128 字，不能包含空白或不可打印字符。';
        return;
      }
      const token = ++seq;
      submit.disabled = true;
      output.innerHTML = loadingBlock('正在检索…');
      try {
        const data = await apiPost('kb/debug', { query, group_id });
        if (token !== seq || !form.isConnected) return;
        const { status, message, mode, kb_names, top_k, elapsed_ms, context_chars, results } = data;
        const states = {
          hit: ['success', '命中'], empty: ['neutral', '未命中'], unbound: ['warn', '未绑定知识库'],
          disabled: ['warn', '检索未启用'], timeout: ['danger', '检索超时'],
          error: ['danger', '检索失败'], unavailable: ['danger', '检索服务不可用'],
        };
        if (!Object.hasOwn(states, status)) throw Error();
        const [tone, label] = states[status];
        const summary = [group_id ? `群 ${group_id}` : '全局',
          mode === 'agentic' ? '模型按需查询' : mode === 'auto_inject' ? '自动注入' : '',
          kb_names?.length && `知识库：${kb_names.join('、')}`, Number.isFinite(top_k) && `Top K：${top_k}`,
          Number.isFinite(elapsed_ms) && `${elapsed_ms} ms`, Number.isFinite(context_chars) && `上下文 ${context_chars} 字`,
        ].filter(Boolean).join(' · ');
        const hits = status === 'hit' ? results : [];
        if (status === 'hit' && (!hits.length || hits.some(r => !r.text?.trim()))) throw Error();
        output.innerHTML = `<div class="memory-tags"><span class="badge badge-${tone}">${label}</span>${esc(message)}</div>
          <div class="small muted">${esc(summary)}</div>${hits.map((r, i) => {
            const meta = [r.kb_name, r.source && `来源：${r.source}`,
              (r.chunk_id || r.chunk_id === 0) && `编号：${r.chunk_id}`, Number.isFinite(r.score) && `分数：${r.score}`,
            ].filter(Boolean).join(' · ');
            return `<details ${i === 0 ? 'open' : ''}><summary>结果 ${i + 1}${meta ? ` · ${esc(meta)}` : ''}</summary>
              <div class="memory-text">${esc(r.text)}</div></details>`;
          }).join('')}`;
      } catch {
        if (token === seq && form.isConnected) output.textContent = '检索失败，请检查服务状态后重试。';
      } finally {
        if (token === seq) submit.disabled = false;
      }
    };
  }

  function refreshKbGlobalFooterUI() {
    const model = kbModel();
    state.kb.globalDirty = !kbSameNames(state.kb.globalSelected, model.global);
    const knownNames = new Set(model.kbs.map((k) => String(k.name ?? '')));
    const missing = state.kb.globalSelected.filter((n) => !knownNames.has(n));
    const badge = $('#kb-global-dirty-badge');
    const btn = $('#kb-global-save-btn');
    const count = $('#kb-global-count');
    const pruneBtn = $('#kb-global-prune-btn');
    const box = $('#kb-global-missing-hint');
    if (badge) {
      badge.className = state.kb.globalDirty ? 'badge badge-warn' : 'badge badge-neutral';
      badge.textContent = state.kb.globalDirty ? '有未保存更改' : '已与服务器配置同步';
    }
    if (btn) btn.disabled = !state.kb.globalDirty || state.kb.savingGlobal;
    if (count) count.textContent = String(state.kb.globalSelected.length);
    if (pruneBtn) pruneBtn.style.display = missing.length ? '' : 'none';
    if (box) {
      box.innerHTML = missing.length
        ? `<div class="callout callout-warn mt-12">${icon('alert')}<div>全局绑定中包含 ${esc(missing.length)} 个当前列表未找到的知识库：${esc(missing.join('、'))}（保存时会保留；如需移除可点下方「清理失效项」并保存）。</div></div>`
        : '';
    }
  }

  function refreshKbGroupSubviews() {
    const hint = $('#kb-group-name-hint');
    if (hint) hint.innerHTML = renderScopeGroupHintHTML(state.kb.groupInput);
    const editor = $('#kb-group-editor');
    if (editor) editor.innerHTML = renderKbGroupEditorHTML();
    const chips = $('#kb-group-known-chips');
    if (chips) chips.innerHTML = renderKbGroupKnownChips();
  }

  function selectKbGroup(gid, { notify = false } = {}) {
    const key = String(gid || '').trim();
    state.kb.groupInput = key;
    const input = $('#kb-group-input');
    if (input && input.value !== key) input.value = key;
    syncKbGroupSelection(key);
    refreshKbGroupSubviews();
    if (notify && key) {
      const st = kbGroupStatus(key);
      const label = st.mode === 'inherit' ? '继承全局绑定' : st.mode === 'custom' ? '本群专属绑定' : '已显式关闭知识库';
      showToast(`已加载群 ${key} 的绑定（当前：${label}）`, 'info');
    }
  }

  async function kbApplyServerResult(res, { resetGroup = true } = {}) {
    if (res && typeof res === 'object' && (res.bindings || res.config || Array.isArray(res.kbs))) {
      applyKbData(res, { resetGroup });
    } else {
      await loadKnowledgeBase(true);
    }
    if (state.tab === 'kb') renderKbContent();
  }

  async function kbUpdateConfig(patch) {
    if (state.kb.savingConfig) return;
    const model = kbModel();
    const prevCfg = { ...model.config };
    state.kb.data = state.kb.data || {};
    state.kb.data.config = { ...(state.kb.data.config || {}), ...prevCfg, ...patch };
    state.kb.savingConfig = true;
    renderKbContent();
    try {
      const res = await apiPost('kb/update', { action: 'set_config', ...patch });
      if (res && typeof res === 'object' && res.config) {
        state.kb.data = res;
        if (state.kb.groupLoadedGid) syncKbGroupSelection(state.kb.groupLoadedGid);
      } else {
        await loadKnowledgeBase(true);
      }
    } catch (err) {
      state.kb.data = state.kb.data || {};
      state.kb.data.config = prevCfg;
      showToast(`检索配置保存失败，已回滚：${errText(err)}`, 'error');
    } finally {
      state.kb.savingConfig = false;
      renderKbContent();
    }
  }

  async function kbSaveGroupBindings(gid, kbNames, btn, inherit = false, customMsg = '') {
    const key = String(gid || '').trim();
    if (!key) {
      showToast('请先输入目标群号', 'info');
      return;
    }
    const body = inherit
      ? { action: 'set_bindings', scope_type: 'group', group_id: key, inherit: true }
      : { action: 'set_bindings', scope_type: 'group', group_id: key, kb_names: kbNames };
    state.kb.groupSaving = true;
    const req = apiPost('kb/update', body).then(async (res) => {
      await kbApplyServerResult(res);
      const st = kbGroupStatus(key);
      const defaultMsg = inherit
        ? `群 ${key} 已恢复继承全局知识库`
        : kbNames.length
          ? `群 ${key} 专属知识库绑定已更新（${kbNames.length} 个）`
          : `群 ${key} 已保存为空绑定：本群不绑定知识库，也不继承全局`;
      showToast(customMsg || defaultMsg, customMsg ? 'success' : inherit || kbNames.length ? 'success' : 'info');
      return st;
    });
    try {
      if (btn) await withBtnLoading(btn, req);
      else await req;
    } catch (err) {
      showToast(errText(err), 'error');
    } finally {
      state.kb.groupSaving = false;
      if (state.tab === 'kb') renderKbContent();
    }
  }

  // ------------------------------ 事件处理：点击 ------------------------------
  async function onActionClick(e) {
    const btn = e.target.closest('[data-action]');
    if (!btn || btn.disabled) return;
    const action = btn.dataset.action;

    switch (action) {
      case 'stats-days':
        state.stats.days = Number(btn.dataset.days);
        return loadStats();
      case 'stats-retry':
        return loadStats();
      case 'module-render':
        return toggleModuleRender(btn);
      case 'settings-open':
        return openSettings(btn.dataset.module);
      case 'settings-retry': {
        const name = state.modules.editor.name;
        closeSettings();
        return openSettings(name);
      }
      case 'settings-close':
      case 'settings-discard':
        return closeSettings(action === 'settings-discard');
      case 'refresh-current':
        return refreshCurrentPage(btn);
      case 'refresh-all':
      case 'enable-direct-mode':
        return handleGlobalRefresh(btn, action === 'enable-direct-mode');
      case 'goto-brain':
        return setTab('brain');
      case 'goto-rules':
        return setTab('rules');
      case 'enable-silent-policy':
        return applyDefaultPolicy({ default_group_mode: 'silent' });
      case 'toggle-known-groups':
        state.rules.knownExpanded = !state.rules.knownExpanded;
        if ($('#rules-known-groups')) $('#rules-known-groups').innerHTML = renderKnownGroupsHTML();
        return;
      case 'pick-known-group': {
        selectGroupScope(btn.dataset.gid || '');
        renderRulesPanels();
        try {
          await fetchRulesScopeOverview();
          renderRulesPanels();
          showToast(`已切换到群作用域：${state.rules.scopeGroup}`, 'info');
        } catch (err) {
          showToast(errText(err), 'error');
        }
        return;
      }

      // Overview
      case 'apply-ov-preview':
        return applyOverviewPreview();
      case 'ov-quick-plugin': {
        const gid = state.overview.previewGroup.trim();
        if (!gid) return showToast('请先选择具体群号', 'info');
        const allowed = btn.dataset.allowed === 'true';
        const name = btn.dataset.name;
        try {
          await withBtnLoading(btn, (async () => {
            await ensureScopeBucket('group', gid);
            await postRulesUpdate(
              { action: 'set_plugin', scope_type: 'group', scope_id: gid, plugin_name: name, allowed },
              `已在群 ${gid} ${allowed ? '放行' : '禁用'}「${name}」`
            );
          })());
          await loadOverview(true, currentOverviewParams());
          renderOverviewResults();
          if ($('#rules-panels')) renderRulesPanels();
        } catch (err) {
          showToast(errText(err), 'error');
        }
        return;
      }

      // Rules
      case 'apply-rules-scope': {
        const st = state.rules.scopeType;
        if (st !== 'global') {
          const val = st === 'group' ? state.rules.scopeGroup.trim() : state.rules.scopeUmo.trim();
          if (!val) return showToast(st === 'group' ? '请输入群号' : '请输入 UMO', 'info');
        }
        renderRulesPanels();
        fetchRulesScopeOverview(true).then(() => renderRulesPanels());
        showToast(`已切换到作用域：${st === 'global' ? 'global' : `${st}:${state.rules[st === 'group' ? 'scopeGroup' : 'scopeUmo'].trim()}`}`, 'info');
        return;
      }
      case 'set-scope-mode': {
        const { type, id } = currentRuleScope();
        if (type !== 'global' && !id) return showToast('请先填写群号或 UMO', 'info');
        const newMode = btn.dataset.mode;
        try {
          await withBtnLoading(btn, postRulesUpdate(
            { action: 'set_mode', scope_type: type, scope_id: type === 'global' ? null : id, mode: newMode },
            `已切换为${newMode === 'whitelist' ? '白名单' : '黑名单'}模式`
          ));
          if (type === 'group') await refreshRulesScopeOverview(true);
          renderRulesPanels();
        } catch (err) {
          showToast(errText(err), 'error');
        }
        return;
      }
      case 'reset-scope': {
        const { type, id } = currentRuleScope();
        if (type !== 'global' && !id) return;
        const ok = await confirmDialog({
          title: '重置此作用域规则',
          message: `确定要重置作用域「${type === 'global' ? 'global（全局规则将恢复默认黑名单空列表）' : `${type}:${id}（删除独立名单，回退全局规则）`}」吗？\n\n此操作立即生效并写入持久化存储。`,
          confirmText: '确认重置',
          danger: true,
        });
        if (!ok) return;
        try {
          await postRulesUpdate({ action: 'reset_scope', scope_type: type, scope_id: type === 'global' ? null : id }, '已重置该作用域规则');
          if (type === 'group') await refreshRulesScopeOverview(true);
          renderRulesPanels();
          updateSidebarStatus();
        } catch (err) {
          showToast(errText(err), 'error');
        }
        return;
      }
      case 'matrix-filter':
        state.rules.matrixFilter = btn.dataset.filter || 'all';
        refreshMatrixOnly();
        $$('.filter-tab', btn.parentElement).forEach((b) => b.classList.toggle('active', b === btn));
        return;
      case 'jump-matrix-thirdparty': {
        state.rules.matrixFilter = 'plugin';
        const card = $('#rules-matrix-card');
        if (card) {
          // 重渲染整个面板让筛选 tab 高亮同步，再平滑滚动定位到矩阵
          renderRulesPanels();
          const freshCard = $('#rules-matrix-card');
          if (freshCard && typeof freshCard.scrollIntoView === 'function') {
            freshCard.scrollIntoView({ behavior: 'smooth', block: 'start' });
          }
        }
        return;
      }
      case 'matrix-set':
        return handleMatrixSet(btn, btn.dataset.name, btn.dataset.allowed === 'true');

      // 群管理员
      case 'add-gadmin': {
        const uid = state.rules.gadminInput.trim();
        const { id } = currentRuleScope();
        if (!id || !uid) return showToast('请输入用户 ID', 'info');
        try {
          await withBtnLoading(btn, postRulesUpdate({ action: 'gadmin', group_id: id, user_id: uid, enabled: true }, `已添加群管理员 ${uid}`));
          state.rules.gadminInput = '';
          renderRulesPanels();
        } catch (err) {
          showToast(errText(err), 'error');
        }
        return;
      }
      case 'remove-gadmin': {
        const { id } = currentRuleScope();
        try {
          await postRulesUpdate({ action: 'gadmin', group_id: id, user_id: btn.dataset.uid, enabled: false }, '已移除群管理员');
          renderRulesPanels();
        } catch (err) {
          showToast(errText(err), 'error');
        }
        return;
      }

      // 用户黑名单
      case 'add-user-black': {
        const gid = btn.dataset.gid || '';
        const inputSel = gid ? 'gBlack-input' : 'uBlack-input';
        const uid = (state.rules[gid ? 'gBlackInput' : 'uBlackInput'] || '').trim();
        if (!uid) return showToast('请输入用户 ID', 'info');
        try {
          await withBtnLoading(btn, postRulesUpdate(
            { action: 'user_blacklist', user_id: uid, group_id: gid || null, blacklisted: true },
            `已将 ${uid} 加入${gid ? '本群' : '全局'}黑名单`
          ));
          state.rules[gid ? 'gBlackInput' : 'uBlackInput'] = '';
          renderRulesPanels();
        } catch (err) {
          showToast(errText(err), 'error');
        }
        return;
      }
      case 'remove-user-black': {
        const gid = btn.dataset.gid || '';
        try {
          await postRulesUpdate(
            { action: 'user_blacklist', user_id: btn.dataset.uid, group_id: gid || null, blacklisted: false },
            `已将 ${btn.dataset.uid} 移出黑名单`
          );
          renderRulesPanels();
        } catch (err) {
          showToast(errText(err), 'error');
        }
        return;
      }

      // Modules
      case 'modules-action':
        return handleModuleAction(btn.dataset.moduleAction, btn.dataset.module || '', btn);
      case 'modules-unload': {
        const name = btn.dataset.module;
        const ok = await confirmDialog({
          title: '卸载附属模块',
          message: `确定要卸载附属模块「${name}」吗？\n卸载后其指令与监听器立即停止分发，可通过「全部重载并扫描新模块」恢复。`,
          confirmText: '确认卸载',
          danger: true,
        });
        if (!ok) return;
        return handleModuleAction('unload', name, btn);
      }

      // Brain
      case 'restore-brain-scope': {
        const scope = btn.dataset.scope || '';
        const idx = scope.indexOf(':');
        const st = idx > 0 ? scope.slice(0, idx) : 'group';
        const sid = idx > 0 ? scope.slice(idx + 1) : scope;
        try {
          await postRulesUpdate({ action: 'brain_scope', scope_type: st, scope_id: sid, enabled: true }, `已恢复 ${scope} 的大脑回复`);
          renderBrainStaticSections();
        } catch (err) {
          showToast(errText(err), 'error');
        }
        return;
      }
      case 'restore-all-brain': {
        const ok = await confirmDialog({
          title: '恢复全部被单独关闭的会话',
          message: '确定要清空「单独关闭大脑」列表吗？所有被单独关闭的群与 UMO 在全局大脑开启时都将恢复回复。',
          confirmText: '全部恢复',
        });
        if (!ok) return;
        try {
          await postRulesUpdate({ action: 'brain_scope', scope_type: 'global', scope_id: null, enabled: true }, '已恢复全部单独关闭的大脑');
          renderBrainStaticSections();
        } catch (err) {
          showToast(errText(err), 'error');
        }
        return;
      }
      case 'disable-brain-group': {
        const gid = state.brain.disableGroupInput.trim();
        if (!gid) return showToast('请输入要单独关闭大脑的群号', 'info');
        try {
          await withBtnLoading(btn, postRulesUpdate({ action: 'brain_scope', scope_type: 'group', scope_id: gid, enabled: false }, `已单独关闭群 ${gid} 的大脑`));
          state.brain.disableGroupInput = '';
          renderBrainStaticSections();
        } catch (err) {
          showToast(errText(err), 'error');
        }
        return;
      }
      case 'identity-anchor': {
        if (state.brain.anchorBusy) return;
        state.brain.anchorBusy = true;
        btn.disabled = true;
        try {
          const ok = await confirmDialog({
            title: '写入身份锚点记忆？',
            message: $('#anchor-desc').textContent,
            confirmText: '确认写入',
          });
          if (!ok) return;
          const anchor = await withBtnLoading(btn, apiPost('memory/update', { action: 'ensure_identity_anchor' }));
          showToast(`全局身份锚点已就绪（重要度 ${anchor.importance}），已有锚点会保留原样。`);
        } catch (err) {
          showToast(`身份锚点写入失败：${errText(err)}`, 'error');
        } finally {
          state.brain.anchorBusy = false;
          const current = $('[data-action="identity-anchor"]');
          if (current) current.disabled = false;
          if (current === btn && document.activeElement === document.body) btn.focus();
        }
        return;
      }
      case 'persona-save': {
        const ta = $('#persona-editor');
        const content = ta ? ta.value : '';
        try {
          await withBtnLoading(btn, apiPost('persona', { content }));
          showToast('人设文件已保存，下轮对话自动生效');
          await loadPersona();
        } catch (err) {
          showToast(errText(err), 'error');
        }
        return;
      }
      case 'persona-reload': {
        try {
          await withBtnLoading(btn, loadPersona());
          showToast('已重新加载人设文件，未保存的修改已放弃', 'info');
        } catch (err) {
          showToast(errText(err), 'error');
        }
        return;
      }

      // Memory
      case 'memory-subtab': {
        state.memory.subTab = btn.dataset.sub || 'long';
        renderMemoryPage();
        try {
          if (state.memory.subTab === 'long') await loadLongMemory();
          else if (state.memory.shortUmo) await loadShortMemory(state.memory.shortUmo);
        } catch (err) {
          showToast(errText(err), 'error');
        }
        return;
      }
      case 'memory-refresh':
        if (state.memory.subTab === 'long') return loadLongMemory();
        return loadShortMemory(state.memory.shortInput || state.memory.shortUmo);
      case 'mem-add-submit': {
        const text = (state.memory.addText || '').trim();
        if (!text) return showToast('请输入记忆内容', 'info');
        const rawScope = state.memory.addScope !== undefined ? state.memory.addScope : (state.memory.scopeFilter || 'global');
        const scopeKey = String(rawScope).trim() || 'global';
        const importance = Number(state.memory.addImportance || 3);
        try {
          await withBtnLoading(btn, apiPost('memory/update', { action: 'add', text, scope_key: scopeKey, importance }));
          showToast('已添加长期记忆');
          state.memory.addText = '';
          renderMemoryPage();
          await loadLongMemory();
        } catch (err) {
          showToast(errText(err), 'error');
        }
        return;
      }
      case 'mem-delete': {
        const id = btn.dataset.id;
        const ok = await confirmDialog({
          title: '删除这条长期记忆',
          message: '确定要从长期记忆库与向量索引中删除这条记忆吗？删除后不可恢复。',
          confirmText: '确认删除',
          danger: true,
        });
        if (!ok) return;
        try {
          await apiPost('memory/update', { action: 'delete', id });
          showToast('记忆已删除');
          await loadLongMemory();
        } catch (err) {
          showToast(errText(err), 'error');
        }
        return;
      }
      case 'mem-load-short':
        return loadShortMemory(state.memory.shortInput);
      case 'mem-clear-short': {
        const umo = (state.memory.shortInput || state.memory.shortUmo).trim();
        if (!umo) return;
        const ok = await confirmDialog({
          title: '清空该会话短期记忆',
          message: `确定要清空会话「${umo}」的短期上下文与滚动摘要吗？长期记忆不受影响。\n此操作不可撤销。`,
          confirmText: '确认清空',
          danger: true,
        });
        if (!ok) return;
        try {
          await withBtnLoading(btn, apiPost('memory/update', { action: 'clear_short', umo }));
          showToast('已清空该会话短期记忆');
          await loadShortMemory(umo);
        } catch (err) {
          showToast(errText(err), 'error');
        }
        return;
      }
      case 'mem-reflect': {
        const umo = (state.memory.shortInput || state.memory.shortUmo).trim();
        if (!umo) return;
        try {
          const res = await withBtnLoading(btn, apiPost('memory/update', { action: 'reflect', umo }));
          const added = Number(res?.added ?? 0);
          showToast(`反思完成，新增 ${added} 条长期记忆`);
          if (state.memory.subTab === 'short' && state.memory.shortUmo === umo) await loadShortMemory(umo);
        } catch (err) {
          showToast(errText(err), 'error');
        }
        return;
      }
      case 'mem-organize-preview':
        return runMemoryOrganize(true, btn);
      case 'mem-organize-apply':
        return runMemoryOrganize(false, btn);
      case 'mem-organize-close':
        state.memory.organizeReport = null;
        refreshMemoryOrganizeUI();
        return;
      case 'mem-organize-direct': {
        const scopeLabel = state.memory.scopeFilter
          ? `当前筛选作用域「${state.memory.scopeFilter}」内的`
          : '全库范围内的';
        const ok = await confirmDialog({
          title: '直接执行记忆整理？',
          message: `将合并${scopeLabel}重复或冲突的长期记忆条目，此操作不可撤销。建议先点「预览整理结果」查看将合并哪些条目。确定继续吗？`,
          confirmText: '确定执行整理',
          danger: false,
        });
        if (!ok) return;
        return runMemoryOrganize(false, btn);
      }

      // Air Reader
      case 'air-refresh':
        return loadAirReader(true);
      case 'air-add-group': {
        const gid = state.air.groupInput.trim();
        if (!gid) return showToast('请输入群号或 *', 'info');
        if (gid === '*') {
          const ok = await confirmDialog({
            title: '对所有群开放插话？',
            message: '「*」代表所有群都允许读空气主动插话！\n\n这可能会打扰到不希望被打扰的群聊，并显著增加模型调用开销。确定继续吗？',
            confirmText: '我了解风险，开放全部群',
            danger: true,
          });
          if (!ok) return;
          state.air.groupInput = '';
          return airSetGroup(gid, true, btn, 'set');
        }
        state.air.groupInput = '';
        return airSetGroup(gid, true, btn, 'toggle');
      }
      case 'air-remove-group':
        return airSetGroup(btn.dataset.gid, false, btn, 'toggle');
      case 'air-save-config': {
        const cfg = {};
        AIR_PARAMS.forEach((p) => {
          const input = $(`[data-air-param="${p.key}"]`);
          const num = Number(input?.value);
          cfg[p.key] = Number.isFinite(num) ? num : Number(state.air.data?.config?.[p.key]);
        });
        try {
          await withBtnLoading(btn, apiPost('air_reader/update', { action: 'save_config', config: cfg }));
          showToast('读空气参数已保存并生效');
          await loadAirReader(true);
        } catch (err) {
          showToast(errText(err), 'error');
        }
        return;
      }
      // Knowledge Base
      case 'kb-refresh':
        return refreshCurrentPage(btn);
      case 'kb-load-group': {
        const key = state.kb.groupInput.trim();
        if (!key) return showToast('请先输入或选择目标群号', 'info');
        return selectKbGroup(key, { notify: true });
      }
      case 'kb-pick-group':
        return selectKbGroup(btn.dataset.gid || '', { notify: false });
      case 'kb-toggle-known':
        state.kb.knownExpanded = !state.kb.knownExpanded;
        { const chips = $('#kb-group-known-chips'); if (chips) chips.innerHTML = renderKbGroupKnownChips(); }
        return;
      case 'kb-save-global': {
        if (state.kb.savingGlobal) return;
        state.kb.savingGlobal = true;
        const kbNames = [...state.kb.globalSelected];
        try {
          const req = apiPost('kb/update', { action: 'set_bindings', scope_type: 'global', kb_names: kbNames });
          const res = await withBtnLoading(btn, req);
          await kbApplyServerResult(res);
          showToast('全局知识库绑定已更新');
        } catch (err) {
          showToast(errText(err), 'error');
        } finally {
          state.kb.savingGlobal = false;
          refreshKbGlobalFooterUI();
        }
        return;
      }
      case 'kb-prune-global': {
        const known = new Set(kbModel().kbs.map((k) => String(k.name ?? '')));
        state.kb.globalSelected = state.kb.globalSelected.filter((n) => known.has(n));
        $$('[data-change="kb-toggle-global"]', $('#kb-global-list') || document).forEach((cb) => {
          const checked = state.kb.globalSelected.includes(cb.dataset.name || '');
          cb.checked = checked;
          cb.closest('.kb-check-item')?.classList.toggle('checked', checked);
        });
        refreshKbGlobalFooterUI();
        showToast('已勾选区移除失效项，请点击「保存全局绑定」提交', 'info');
        return;
      }
      case 'kb-save-group': {
        const key = state.kb.groupInput.trim();
        if (!key) return showToast('请先输入目标群号', 'info');
        return kbSaveGroupBindings(key, [...state.kb.groupSelected], btn, false);
      }
      case 'kb-disable-group': {
        const key = state.kb.groupInput.trim();
        if (!key) return showToast('请先输入目标群号', 'info');
        const ok = await confirmDialog({
          title: '为该群关闭知识库',
          message: `确定让群「${groupLabel(key)}」不绑定任何知识库，也不再继承全局默认吗？\n（如果之后想恢复默认，点击「恢复继承全局」即可。）`,
          confirmText: '确认关闭',
          danger: true,
        });
        if (!ok) return;
        return kbSaveGroupBindings(key, [], btn, false, `群 ${key} 已关闭知识库绑定（不继承全局）`);
      }
      case 'kb-reset-group':
        return kbSaveGroupBindings(state.kb.groupInput.trim(), [], btn, true);
      case 'kb-edit-group-row': {
        const gid = btn.dataset.gid || '';
        selectKbGroup(gid, { notify: true });
        const card = $('#kb-group-card');
        if (card && typeof card.scrollIntoView === 'function') card.scrollIntoView({ behavior: 'smooth', block: 'start' });
        $('#kb-group-input')?.focus();
        return;
      }
      case 'kb-reset-group-row':
        return kbSaveGroupBindings(btn.dataset.gid || '', [], btn, true);

      default:
        break;
    }
  }

  async function handleGlobalRefresh(btn, forceDirect = false) {
    if (forceDirect) {
      state.bridge = null;
      state.mode = 'direct';
      hideOrUpdateBridgeBannerForDirect();
    }
    try {
      await withBtnLoading(btn, (async () => {
        await Promise.all([loadOverview(true), loadRules(true)]);
        state.air.loaded = false;
        state.kb.loaded = false;
        state.brain.personaLoaded = false;
        state.memory.scopesLoaded = false;
      })());
      showToast('全局状态已刷新');
    } catch (err) {
      showToast(errText(err), 'error');
    }
    renderCurrentPage();
    if (state.tab === 'stats') await loadStats();
  }

  function hideOrUpdateBridgeBannerForDirect() {
    const banner = $('#bridge-banner');
    banner.hidden = false;
    banner.innerHTML = `<span>当前使用<strong>直接 API 模式</strong>（携带本地登录 Token 请求 /api/v1/plugins/extensions/paper_gate/...）。</span>`;
  }

  // ------------------------------ 事件处理：输入与变更 ------------------------------
  function onInputEvent(e) {
    const el = e.target;
    const key = el.dataset?.input;
    if (!key) return;
    const val = el.value;
    switch (key) {
      case 'ov-preview-group':
        state.overview.previewGroup = val;
        { const hint = $('#ov-preview-group-name'); if (hint) hint.innerHTML = renderScopeGroupHintHTML(val); }
        return;
      case 'ov-preview-umo':
        state.overview.previewUmo = val;
        return;
      case 'ov-tp-query':
        state.overview.tpQuery = val;
        renderOverviewTpTable();
        return;
      case 'rules-scope-group':
        state.rules.scopeGroup = val;
        { const hint = $('#rules-scope-group-name'); if (hint) hint.innerHTML = renderScopeGroupHintHTML(val); }
        renderRulesPanels();
        if ($('#rules-known-groups')) $('#rules-known-groups').innerHTML = renderKnownGroupsHTML();
        return;
      case 'rules-scope-umo':
        state.rules.scopeUmo = val;
        renderRulesPanels();
        return;
      case 'matrix-query':
        state.rules.matrixQuery = val;
        refreshMatrixOnly();
        return;
      case 'gadmin-input':
        state.rules.gadminInput = val;
        return;
      case 'gBlack-input':
        state.rules.gBlackInput = val;
        return;
      case 'uBlack-input':
        state.rules.uBlackInput = val;
        return;
      case 'brain-disable-group':
        state.brain.disableGroupInput = val;
        return;
      case 'mem-add-text':
        state.memory.addText = val;
        return;
      case 'mem-add-scope':
        state.memory.addScope = val;
        return;
      case 'mem-short-umo':
        state.memory.shortInput = val;
        return;
      case 'air-group-input':
        state.air.groupInput = val;
        return;
      case 'kb-group-input': {
        const prevGid = state.kb.groupLoadedGid;
        state.kb.groupInput = val;
        if (val.trim() !== prevGid) {
          syncKbGroupSelection(val);
          const editor = $('#kb-group-editor');
          if (editor) editor.innerHTML = renderKbGroupEditorHTML();
        }
        const hint = $('#kb-group-name-hint');
        if (hint) hint.innerHTML = renderScopeGroupHintHTML(val);
        return;
      }
      default:
        break;
    }
  }

  function onChangeEvent(e) {
    const el = e.target;
    if (el.matches('#stats-filters select')) {
      state.stats[el.name] = el.value;
      return loadStats();
    }
    const inputKey = el.dataset?.input;
    if (inputKey === 'ov-preview-type') {
      state.overview.previewType = el.value;
      $('#ov-preview-group-wrap').hidden = el.value !== 'group';
      $('#ov-preview-umo-wrap').hidden = el.value !== 'umo';
      if (el.value === 'global') applyOverviewPreview();
      return;
    }
    if (inputKey === 'rules-scope-type') {
      state.rules.scopeType = el.value;
      $('#rules-scope-group-wrap').hidden = el.value !== 'group';
      $('#rules-scope-umo-wrap').hidden = el.value !== 'umo';
      if ($('#rules-known-groups')) $('#rules-known-groups').innerHTML = renderKnownGroupsHTML();
      renderRulesPanels();
      fetchRulesScopeOverview().then(() => {
        if (state.tab === 'rules') renderRulesPanels();
      });
      return;
    }
    if (inputKey === 'rules-scope-group') {
      state.rules.scopeGroup = el.value;
      fetchRulesScopeOverview(true).then(() => {
        if (state.tab === 'rules') renderRulesPanels();
      });
    }

    const changeKey = el.dataset?.change;
    if (!changeKey) return;

    if (changeKey === 'toggle-default-group-mode') {
      // 开关打开 = 全群静默(silent)；关闭 = 默认放行(normal)，需二次确认
      const nextMode = el.checked ? 'silent' : 'normal';
      applyDefaultPolicy(
        { default_group_mode: nextMode },
        nextMode === 'normal'
          ? {
              title: '切换为默认放行模式？',
              message: '切回默认放行后，未配置的群将按全局黑白名单允许回复。确定继续？',
              confirmText: '确认切回默认放行',
              danger: true,
            }
          : null
      );
      return;
    }

    if (changeKey === 'toggle-private-default-brain') {
      applyDefaultPolicy({ private_default_brain: Boolean(el.checked) });
      return;
    }

    if (changeKey === 'toggle-group-capability') {
      const item = el.dataset.item || (el.dataset.capability === 'plugins' ? '*' : 'brain');
      applyScopeItem(item, Boolean(el.checked), el);
      return;
    }

    if (changeKey === 'toggle-scope-brain') {
      const enabled = el.checked;
      const { type, id } = currentRuleScope();
      const prev = !enabled;
      apiPost('rules/update', { action: 'brain_scope', scope_type: type, scope_id: id, enabled })
        .then(async () => {
          await loadRules(true);
          if (type === 'group') await refreshRulesScopeOverview(true);
          showToast(enabled ? '已在此作用域开启大脑' : '已在此作用域单独关闭大脑');
          renderRulesPanels();
        })
        .catch((err) => {
          el.checked = prev;
          showToast(errText(err), 'error');
        });
      return;
    }

    if (changeKey === 'toggle-global-brain') {
      const enabled = el.checked;
      const prev = !enabled;
      const applyGlobalBrain = async () => {
        await postRulesUpdate({ action: 'set_global_brain', enabled }, enabled ? '全局大脑已开启' : '全局大脑已关闭');
        await loadOverview(true);
        renderBrainStaticSections();
        updateSidebarStatus();
      };
      if (!enabled) {
        confirmDialog({
          title: '关闭全局 AI 大脑',
          message: '确定要关闭全局大脑吗？关闭后所有群与会话的自研大脑均不会回复消息。',
          confirmText: '确认关闭大脑',
          danger: true,
        }).then((ok) => {
          if (!ok) {
            el.checked = true;
            return;
          }
          applyGlobalBrain().catch((err) => {
            el.checked = prev;
            showToast(errText(err), 'error');
          });
        });
        return;
      }
      el.disabled = true;
      applyGlobalBrain().catch((err) => {
        el.checked = prev;
        showToast(errText(err), 'error');
      }).finally(() => {
        el.disabled = false;
      });
      return;
    }

    if (changeKey === 'toggle-gate-flag') {
      const key = el.dataset.flag;
      const val = el.checked;
      const prev = !val;
      el.disabled = true;
      apiPost('gate/config', { flags: { [key]: val } })
        .then(async () => {
          if (state.overview.data?.config) state.overview.data.config[key] = val;
          showToast(`已${val ? '开启' : '关闭'}开关 ${key}`);
          updateSidebarStatus();
        })
        .catch((err) => {
          el.checked = prev;
          showToast(`开关切换失败已回滚：${errText(err)}`, 'error');
        })
        .finally(() => {
          el.disabled = false;
        });
      return;
    }

    if (changeKey === 'memory-scope-filter') {
      state.memory.scopeFilter = el.value;
      state.memory.addScope = el.value || 'global';
      state.memory.organizeReport = null;
      refreshMemoryOrganizeUI();
      loadLongMemory();
      return;
    }
    if (changeKey === 'mem-add-importance') {
      state.memory.addImportance = Number(el.value);
      return;
    }
    if (changeKey === 'memory-organize-use-llm') {
      state.memory.organizeUseLlm = Boolean(el.checked);
      return;
    }
    if (changeKey === 'toggle-air-group') {
      const gid = el.dataset.gid || '';
      const enabled = Boolean(el.checked);
      if (!gid || state.air.toggling[gid]) {
        el.checked = !enabled;
        return;
      }
      airSetGroup(gid, enabled, null, 'toggle');
      return;
    }
    if (changeKey === 'kb-toggle-enabled') {
      kbUpdateConfig({ kb_enabled: Boolean(el.checked) });
      return;
    }
    if (changeKey === 'kb-set-mode') {
      const mode = el.value === 'auto_inject' ? 'auto_inject' : 'agentic';
      kbUpdateConfig({ kb_mode: mode });
      return;
    }
    if (changeKey === 'kb-set-topk') {
      const num = Math.min(10, Math.max(1, Number(el.value) || 5));
      kbUpdateConfig({ kb_top_k: num });
      return;
    }
    if (changeKey === 'kb-toggle-global') {
      const name = el.dataset.name || '';
      if (!name) return;
      const set = new Set(state.kb.globalSelected);
      if (el.checked) set.add(name);
      else set.delete(name);
      // 保持与模型列表顺序一致，界面更稳定
      const order = kbModel().kbs.map((k) => String(k.name ?? ''));
      state.kb.globalSelected = Array.from(set).sort((a, b) => {
        const ia = order.indexOf(a);
        const ib = order.indexOf(b);
        return (ia < 0 ? 999 : ia) - (ib < 0 ? 999 : ib);
      });
      el.closest('.kb-check-item')?.classList.toggle('checked', el.checked);
      refreshKbGlobalFooterUI();
      return;
    }
    if (changeKey === 'kb-toggle-group') {
      const name = el.dataset.name || '';
      if (!name) return;
      const set = new Set(state.kb.groupSelected);
      if (el.checked) set.add(name);
      else set.delete(name);
      state.kb.groupSelected = Array.from(set);
      state.kb.groupDirty = true;
      el.closest('.kb-check-item')?.classList.toggle('checked', el.checked);
      return;
    }
  }

  function onGlobalSearchInput(e) {
    const val = e.target.value;
    state.globalSearch = val;
    if (state.tab === 'overview') {
      state.overview.tpQuery = val;
      renderOverviewTpTable();
    } else if (state.tab === 'rules') {
      state.rules.matrixQuery = val;
      refreshMatrixOnly();
    }
  }

  function onGlobalSearchEnter(e) {
    if (e.key !== 'Enter') return;
    const q = e.target.value.trim();
    const pageName = PAGE_META[state.tab].title;
    showToast(q ? `已在「${pageName}」应用搜索筛选：${q}` : '已清除搜索筛选', 'info');
  }

  // ------------------------------ 启动 ------------------------------
  function bindEvents() {
    $('#module-settings').addEventListener('cancel', (e) => {
      e.preventDefault();
      closeSettings();
    });
    $('#settings-form').addEventListener('submit', saveSettings);
    $('#settings-form').addEventListener('input', () => {
      const editor = state.modules.editor;
      if (!editor?.row || editor.saving) return;
      editor.dirty = true;
      editor.confirmAll = false;
      $('#settings-discard').hidden = true;
      $('#settings-save').disabled = false;
      $('#settings-status').textContent = '有修改尚未保存';
    });
    window.addEventListener('beforeunload', (e) => {
      if (!state.modules.editor?.dirty && !$('#layered-dialog[data-dirty]')) return;
      e.preventDefault();
      e.returnValue = true;
    });
    document.addEventListener('click', (e) => {
      const nav = e.target.closest('.nav-item[data-tab]');
      if (nav) {
        setTab(nav.dataset.tab);
        return;
      }
      onActionClick(e);
    });
    document.addEventListener('input', onInputEvent);
    document.addEventListener('change', onChangeEvent);
    document.addEventListener('visibilitychange', syncAirPolling);
    $('#global-search-input').addEventListener('input', onGlobalSearchInput);
    $('#global-search-input').addEventListener('keydown', onGlobalSearchEnter);
    $('#collapse-btn').addEventListener('click', () => {
      state.collapsed = !state.collapsed;
      $('#app').classList.toggle('collapsed', state.collapsed);
    });
  }

  function start() {
    bindEvents();
    const hash = location.hash.replace('#', '').trim();
    if (PAGE_META[hash]) setTab(hash, true);

    whenBridgeReady((mode, bridge) => {
      if (mode === 'bridge' && bridge) {
        $('#bridge-banner').hidden = true;
        updateSidebarStatus();
        renderCurrentPage();
        ensureTabData(state.tab);
        if (bridge.onContext && typeof bridge.onContext === 'function') {
          bridge.onContext(() => updateSidebarStatus());
        }
      } else {
        showBridgeBanner(
          '<span>未检测到 AstrBot Bridge（桥接超时 5 秒）。若你在 iframe 内打开，可能是桥接加载延迟；若为独立窗口打开，可使用直接 API 模式。</span>' +
          '<button class="btn btn-sm btn-primary" data-action="enable-direct-mode">启用直接 API 模式</button>'
        );
        renderCurrentPage();
      }
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', start, { once: true });
  } else {
    start();
  }
})();
