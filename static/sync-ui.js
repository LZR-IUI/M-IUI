/* M-IUI 数据同步 · 界面与控制（电脑端 / 手机端共用）
   依赖：/static/sync-bundle.js（暴露 window.MIUI_SYNC）
   依赖后端：GET /api/sync/export、POST /api/sync/apply、GET|POST /api/sync/state、GET /api/sync/token */
(function () {
  'use strict';

  // 哪些设置跟着走：逻辑名 → 本端 localStorage 键（由页面在加载前声明）
  // 值统一按 JSON 字符串存，两端同名同结构的设置才能互通
  var SETTING_MAP = window.MIUI_SYNC_SETTINGS || {
    theme: 'miui_theme',
    glass: 'miui_glass',
    weight: 'miui_fw',
    favview: 'miui_favview',
    autofav: 'miui_autofav'
  };
  var AUTO_EVERY = 3 * 60 * 1000;   // 开启后每 3 分钟自动同步一次
  var BOOT_DELAY = 6000;            // 启动后延迟一次

  var cfg = { token: '', repo: '', code: 'main', branch: 'main' };
  var baseline = { doc: null, rev: null };
  var lastAt = 0;
  var running = false;
  var timer = null;

  function $(id) { return document.getElementById(id); }
  function toastOn(msg) {
    try { if (window.toast) window.toast(msg); } catch (e) { /* ignore */ }
  }
  async function jget(url) {
    const r = await fetch(url, { cache: 'no-store' });
    return r.json();
  }
  async function jpost(url, body) {
    const r = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {}),
    });
    return r.json();
  }

  /* ---------------- 本地读写 ---------------- */

  async function pullLocal() {
    const r = await jget('/api/sync/export');
    const settings = {};
    for (const logical of Object.keys(SETTING_MAP)) {
      const v = localStorage.getItem(SETTING_MAP[logical]);
      if (v !== null) settings[logical] = v;
    }
    // 本端没有的设置项：沿用基线里的值，免得被当成「刚刚删掉了」
    const baseSettings = (baseline.doc && baseline.doc.settings) || {};
    for (const k of Object.keys(baseSettings)) {
      const e = baseSettings[k];
      if (!(k in settings) && e && e.s !== 0) settings[k] = e.v;
    }
    return {
      favorites: r.favorites || [],
      folders: r.folders || [],
      playlists: r.playlists || [],
      settings,
    };
  }

  function applySettingsPatch(settings) {
    let touched = false;
    for (const logical of Object.keys(settings || {})) {
      const physical = SETTING_MAP[logical];
      if (!physical) continue;
      const v = settings[logical];
      if (typeof v !== 'string') continue;
      if (localStorage.getItem(physical) === v) continue;
      try { localStorage.setItem(physical, v); touched = true; } catch (e) { /* ignore */ }
    }
    if (!touched) return;
    try {
      if (window.applyTheme) {
        const raw = localStorage.getItem(SETTING_MAP.theme || 'miui_theme');
        const th = raw ? JSON.parse(raw) : null;
        if (th && th.a) window.applyTheme(th.a, th.b, false);
      }
      if (window.applyWeight && SETTING_MAP.weight) {
        const fw = localStorage.getItem(SETTING_MAP.weight);
        if (fw !== null) window.applyWeight(Number(fw), false);
      }
      if (window.applyGlass && SETTING_MAP.glass) {
        const gl = localStorage.getItem(SETTING_MAP.glass);
        if (gl !== null) window.applyGlass(Number(gl), false);
      }
      if (window.applyFavView && SETTING_MAP.favview) {
        const fv = localStorage.getItem(SETTING_MAP.favview);
        if (fv) window.applyFavView(fv, false);
      }
      if (window.applySyncedSettings) window.applySyncedSettings();
    } catch (e) { /* ignore */ }
  }

  async function pushLocal(lists) {
    await jpost('/api/sync/apply', {
      favorites: lists.favorites,
      folders: lists.folders,
      playlists: lists.playlists,
    });
    applySettingsPatch(lists.settings);
    try { if (window.loadFavorites) await window.loadFavorites(); } catch (e) { /* ignore */ }
    try { if (window.loadPlaylists) await window.loadPlaylists(); } catch (e) { /* ignore */ }
  }

  /* ---------------- 状态显示 ---------------- */

  function ago(ts) {
    if (!ts) return '还没同步过';
    const d = Math.max(0, Date.now() - ts);
    if (d < 60000) return '刚刚同步';
    if (d < 3600000) return Math.floor(d / 60000) + ' 分钟前';
    if (d < 86400000) return Math.floor(d / 3600000) + ' 小时前';
    return Math.floor(d / 86400000) + ' 天前';
  }

  function render() {
    const st = $('syncState');
    const note = $('syncNote');
    const on = !!(cfg.token && cfg.repo);
    if (st) {
      st.textContent = on ? '已开启 · ' + ago(lastAt) : '未开启';
      st.dataset.on = on ? '1' : '0';
    }
    if (note) {
      note.textContent = on
        ? cfg.repo + ' · 同步码 ' + cfg.code
        : '收藏、歌单和外观设置存到你自己的 GitHub 私有仓库，换设备填同一个仓库就自动恢复。';
    }
    const tok = $('syncToken');
    if (tok) tok.value = cfg.token ? '（已保存，不改就留空）' : '';
    const rp = $('syncRepo');
    if (rp) rp.value = cfg.repo || '';
    const cd = $('syncCode');
    if (cd) cd.value = cfg.code || 'main';
    const off = $('syncOff');
    if (off) off.hidden = !on;
  }

  /* ---------------- 云端配置 ---------------- */

  async function gh(path, opts) {
    const res = await fetch('https://api.github.com' + path, {
      ...(opts || {}),
      headers: {
        Accept: 'application/vnd.github+json',
        Authorization: 'Bearer ' + cfg.token,
        'X-GitHub-Api-Version': '2022-11-28',
        ...((opts && opts.headers) || {}),
      },
    });
    return res;
  }

  /** 确保仓库存在：返回最终的 owner/repo */
  async function ensureRepo(wanted) {
    let repo = (wanted || '').trim().replace(/^https?:\/\/github\.com\//i, '').replace(/\.git$/i, '').replace(/^\/+|\/+$/g, '');
    if (!repo) {
      const me = await gh('/user');
      if (me.status === 401) throw new Error('令牌无效，请重新生成');
      if (!me.ok) throw new Error('读取账号失败 HTTP ' + me.status);
      const login = (await me.json()).login;
      repo = login + '/M-IUI-Sync';
    } else if (repo.split('/').length === 1) {
      const me = await gh('/user');
      const login = (await me.json()).login;
      repo = login + '/' + repo;
    }

    const head = await gh('/repos/' + repo);
    if (head.status === 200) return repo;
    if (head.status !== 404) throw new Error('访问仓库失败 HTTP ' + head.status);

    const create = await gh('/user/repos', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        name: repo.split('/')[1],
        private: true,
        auto_init: true,
        description: 'M-IUI 跨设备同步（收藏 / 歌单 / 设置）',
      }),
    });
    if (create.status === 422) throw new Error('同名仓库已存在但没有权限，请手动填写完整仓库名');
    if (!create.ok) throw new Error('创建私有仓库失败 HTTP ' + create.status);
    return repo;
  }

  /* ---------------- 同步 ---------------- */

  async function saveState(patch) {
    await jpost('/api/sync/state', patch || {});
  }

  async function runSync(reason) {
    if (running) return null;
    if (!cfg.token || !cfg.repo) { toastOn('同步还没开启'); return null; }
    const S = window.MIUI_SYNC;
    if (!S) { toastOn('同步模块没加载'); return null; }
    running = true;
    try {
      const transport = S.createGithubTransport({
        token: cfg.token,
        repo: cfg.repo,
        path: 'sync/' + S.codePath(cfg.code || 'main') + '.json',
        branch: cfg.branch || 'main',
      });
      const r = await S.syncOnce({
        transport,
        pullLocal,
        pushLocal,
        state: baseline,
      });
      baseline = { doc: r.doc, rev: r.rev };
      lastAt = Date.now();
      await saveState({ doc: r.doc, rev: r.rev, lastAt: lastAt, repo: cfg.repo, code: cfg.code });
      render();
      const bits = [];
      if (r.wroteRemote) bits.push('已上传本机改动');
      if (r.wroteLocal) bits.push('已拉取云端改动');
      if (reason === 'manual') bits.push(bits.length ? '完成' : '已是最新');
      if (bits.length) toastOn('同步' + bits.join('，'));
      return r;
    } catch (e) {
      const msg = (e && e.message) || String(e);
      if (reason === 'manual' || reason === 'save') toastOn('同步失败：' + msg);
      else console.warn('[sync]', msg);
      return null;
    } finally {
      running = false;
    }
  }

  function startTimer() {
    if (timer) clearInterval(timer);
    if (!cfg.token || !cfg.repo) return;
    timer = setInterval(function () {
      if (document.visibilityState === 'visible') runSync('auto');
    }, AUTO_EVERY);
  }

  /* ---------------- 初始化 ---------------- */

  async function boot() {
    let st = {};
    try { st = (await jget('/api/sync/state')).state || {}; } catch (e) { return; }
    cfg.repo = st.repo || '';
    cfg.code = st.code || 'main';
    cfg.branch = st.branch || 'main';
    baseline = { doc: st.doc || null, rev: st.rev || null };
    lastAt = st.lastAt || 0;

    let tok = '';
    try { tok = (await jget('/api/sync/token')).token || ''; } catch (e) { /* ignore */ }
    cfg.token = tok;
    render();

    if (cfg.token && cfg.repo) {
      setTimeout(function () { runSync('boot'); }, BOOT_DELAY);
      startTimer();
    }

    document.addEventListener('visibilitychange', function () {
      if (document.visibilityState === 'visible' && cfg.token && cfg.repo && Date.now() - lastAt > 60000) {
        runSync('visible');
      }
    });
  }

  /* ---------------- 交互 ---------------- */

  function openModal() {
    const m = $('syncModal');
    if (!m) return;
    m.hidden = false;
    requestAnimationFrame(function () { m.classList.add('show'); });
    render();
  }

  function closeModal() {
    const m = $('syncModal');
    if (!m) return;
    m.classList.remove('show');
    setTimeout(function () { m.hidden = true; }, 180);
  }

  async function onSave() {
    const btn = $('syncSave');
    const tokInput = ($('syncToken') && $('syncToken').value || '').trim();
    const repoInput = ($('syncRepo') && $('syncRepo').value || '').trim();
    const codeInput = ($('syncCode') && $('syncCode').value || '').trim() || 'main';
    const token = (tokInput && tokInput.indexOf('（') !== 0) ? tokInput : cfg.token;
    if (!token) { toastOn('先填一个 GitHub 令牌'); return; }

    const prev = btn && btn.textContent;
    if (btn) { btn.disabled = true; btn.textContent = '连接中…'; }
    try {
      cfg.token = token;
      cfg.code = codeInput;
      await saveState({ token: token, code: codeInput, branch: cfg.branch || 'main' });
      const repo = await ensureRepo(repoInput);
      cfg.repo = repo;
      await saveState({ repo: repo, enabled: true });
      // 换了仓库或同步码，基线要重来
      baseline = { doc: null, rev: null };
      await saveState({ doc: null, rev: null });
      const r = await runSync('save');
      if (r) {
        closeModal();
        startTimer();
      } else {
        toastOn('连上了仓库，但首次同步失败，稍后再点立即同步');
      }
    } catch (e) {
      toastOn('失败：' + ((e && e.message) || e));
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = prev || '保存并同步'; }
      render();
    }
  }

  async function onOff() {
    cfg = { token: '', repo: '', code: 'main', branch: 'main' };
    baseline = { doc: null, rev: null };
    lastAt = 0;
    await saveState({ repo: '', code: 'main', rev: null, doc: null, lastAt: 0, clearToken: true });
    if (timer) { clearInterval(timer); timer = null; }
    render();
    toastOn('同步已关闭，令牌已从本机删除');
  }

  function bind() {
    const b = $('syncCfg');
    if (b) b.addEventListener('click', openModal);
    const n = $('syncNow');
    if (n) n.addEventListener('click', function () {
      if (!cfg.token || !cfg.repo) { openModal(); return; }
      n.disabled = true;
      runSync('manual').finally(function () { n.disabled = false; });
    });
    const c = $('syncCancel');
    if (c) c.addEventListener('click', closeModal);
    const s = $('syncSave');
    if (s) s.addEventListener('click', onSave);
    const o = $('syncOff');
    if (o) o.addEventListener('click', onOff);
    const m = $('syncModal');
    if (m) m.addEventListener('click', function (e) { if (e.target === m) closeModal(); });
  }

  window.MIUI_SYNC_UI = { runSync: runSync, open: openModal, cfg: cfg };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', function () { bind(); boot(); });
  } else {
    bind(); boot();
  }
})();