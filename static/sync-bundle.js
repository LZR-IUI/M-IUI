/* M-IUI 同步内核：由 cloud-sync/build-sync.mjs 自动生成，请勿手改 */
(function () {
"use strict";

/* ===== merge.js ===== */
/**
 * 同步文档的合并规则（电脑端 / 手机端共用同一份）
 *
 * 文档结构：
 *   {
 *     v: 1,
 *     favorites: { <收藏id>: entry },
 *     folders:   { <文件夹id>: entry },
 *     playlists: { <歌单id>: entry },
 *     settings:  { <设置项>:  entry }
 *   }
 *   entry = { t: 改动时间(ms), s: 1|0(在/已删), v: 内容 }
 *
 * 合并原则：同一条按 t 取更晚的；s=0 是墓碑，防止「这台删了那台又给复活」。
 * 所有函数都是纯函数，不碰网络、不碰文件，方便直接跑测试。
 */

const TOMB_KEEP_MS = 90 * 24 * 3600 * 1000;

function emptyDoc() {
  return { v: 1, favorites: {}, folders: {}, playlists: {}, settings: {} };
}

const COLLECTIONS = ['favorites', 'folders', 'playlists', 'settings'];

function entriesOf(doc, name) {
  const m = doc && doc[name];
  return m && typeof m === 'object' && !Array.isArray(m) ? m : {};
}

function toMs(x) {
  const n = Number(x) || 0;
  if (!n) return 0;
  // 统一取整到秒：秒级时间戳 → 毫秒；毫秒级 → 抹掉秒以下的零头
  // （必须整秒，否则「写回文件再读回来」会差几十毫秒，被误判成有改动）
  return n > 1e12 ? Math.floor(n / 1000) * 1000 : Math.round(n) * 1000;
}

function docFromLists({ favorites = [], folders = [], playlists = [], settings = {} }) {
  // 只有内容、没有时间戳的老数据，用同一时刻兜底（首次接入时由调用方传 now）
  const out = emptyDoc();
  for (const it of favorites) {
    if (!it || !it.id) continue;
    out.favorites[it.id] = { t: toMs(it.updated_at || it.added_at || it.created_at), s: 1, v: it };
  }
  for (const it of folders) {
    if (!it || !it.id) continue;
    out.folders[it.id] = { t: toMs(it.updated_at || it.created_at), s: 1, v: it };
  }
  for (const it of playlists) {
    if (!it || !it.id) continue;
    out.playlists[it.id] = { t: toMs(it.updated_at || it.created_at), s: 1, v: it };
  }
  for (const k of Object.keys(settings)) {
    const s = settings[k];
    out.settings[k] = {
      t: toMs(s && s.t),
      s: 1,
      v: s && typeof s === 'object' && 'v' in s ? s.v : s,
    };
  }
  return out;
}

/** 把文档摊平成 { favorites: {id: entry}, ... } 的原始列表（s=1 的才算） */
function listsFromDoc(doc) {
  const out = { favorites: [], folders: [], playlists: [], settings: {} };
  // 写回文件时把「这条什么时候改的」一起写进 updated_at，
  // 这样下次读回来能对上，不会被当成新改动
  const withTs = (e) => {
    const v = e.v;
    if (!v || typeof v !== 'object' || Array.isArray(v)) return v;
    return { ...v, updated_at: Math.round((e.t || 0) / 1000) };
  };
  for (const id of Object.keys(entriesOf(doc, 'favorites'))) {
    const e = doc.favorites[id];
    if (e && e.s !== 0 && e.v) out.favorites.push(withTs(e));
  }
  for (const id of Object.keys(entriesOf(doc, 'folders'))) {
    const e = doc.folders[id];
    if (e && e.s !== 0 && e.v) out.folders.push(withTs(e));
  }
  for (const id of Object.keys(entriesOf(doc, 'playlists'))) {
    const e = doc.playlists[id];
    if (e && e.s !== 0 && e.v) out.playlists.push(withTs(e));
  }
  for (const k of Object.keys(entriesOf(doc, 'settings'))) {
    const e = doc.settings[k];
    if (e && e.s !== 0) out.settings[k] = e.v;
  }
  return out;
}

/** 稳定序列化：键排序后比较，免得两端字段顺序不同被当成内容改动 */
function stable(o) {
  if (o === null || o === undefined) return 'null';
  if (typeof o !== 'object') return JSON.stringify(o);
  if (Array.isArray(o)) return '[' + o.map(stable).join(',') + ']';
  return '{' + Object.keys(o).sort().map(k => JSON.stringify(k) + ':' + stable(o[k])).join(',') + '}';
}

function sameJSON(a, b) {
  if (a === b) return true;
  if (a === null || b === null) return a === b;
  if (typeof a !== typeof b) return false;
  if (typeof a !== 'object') return a === b;
  return stable(a) === stable(b);
}

/**
 * 比内容时：去掉 updated_at 本身、忽略空值（''/null/undefined/false），并按排序后的键比较。
 * 两端对同一条收藏存的字段集不完全一样（有的多空字符串、有的少 has_lyric），
 * 不做归一化会永远判成「改过了」，同步就会反复刷新时间戳，把别的设备的删除又顶回来。
 */
function stripTs(v) {
  if (!v || typeof v !== 'object' || Array.isArray(v)) return v;
  const out = {};
  for (const k of Object.keys(v)) {
    if (k === 'updated_at') continue;
    const val = v[k];
    if (val === '' || val === null || val === undefined || val === false) continue;
    out[k] = val;
  }
  return out;
}

/**
 * 用「上次同步的基线」和「现在的本地内容」对比，得出一组带时间戳的改动。
 * 这样不用在每一处增删改的地方埋时间戳，只要比对快照。
 */
function diffOps(baseDoc, curDoc, now) {
  const ops = emptyDoc();
  const t = Math.floor((now || Date.now()) / 1000) * 1000;   // 整秒，和时间戳精度对齐
  for (const name of COLLECTIONS) {
    const base = entriesOf(baseDoc, name);
    const cur = entriesOf(curDoc, name);
    const keys = new Set([...Object.keys(base), ...Object.keys(cur)]);
    for (const k of keys) {
      const b = base[k];
      const c = cur[k];
      const hasB = !!b && b.s !== 0;
      const hasC = !!c && c.s !== 0;
      if (hasC && !hasB) {
        // 新增：优先用它自己的时间（首次接入时不会把本地老数据全打成「刚刚」，
        // 否则新设备一接入就会盖掉云端更新的版本）
        ops[name][k] = { t: c.t || t, s: 1, v: c.v };
      } else if (!hasC && hasB) {
        // 设置项不做删除：本端读不到某个设置只代表这台设备没设过，
        // 不代表用户要把它从所有设备上抹掉；真删会两台设备来回拉锯。
        if (name === 'settings') continue;
        // 删除：墓碑必须严格晚于被删那条，否则和别处同秒的时间戳撞车会被判成平手
        const own = (b && b.t) || 0;
        ops[name][k] = { t: own + 1000 > t ? own + 1000 : t, s: 0, v: null };
      } else if (hasC && hasB && !sameJSON(stripTs(b.v), stripTs(c.v))) {
        ops[name][k] = { t, s: 1, v: c.v };
      }
    }
  }
  return ops;
}

/** 把一组改动盖到文档上（就地修改副本） */
function applyOps(doc, ops) {
  const out = cloneDoc(doc);
  for (const name of COLLECTIONS) {
    const add = entriesOf(ops, name);
    for (const k of Object.keys(add)) {
      const cur = out[name][k];
      const op = add[k];
      // 同一条只保留时间更晚的那次改动；平手时删除优先，免得删掉的又被顶回来
      if (!cur || !(cur.t > op.t)) {
        if (cur && cur.t === op.t && cur.s === 0 && op.s !== 0) continue;
        out[name][k] = { t: op.t, s: op.s, v: op.v };
      }
    }
  }
  return out;
}

function cloneDoc(doc) {
  return JSON.parse(JSON.stringify(doc && doc.v === 1 ? doc : emptyDoc()));
}

/**
 * 三方合并：远端文档 + 本地文档（都已含时间戳），逐条取时间更晚的那份。
 * 返回 { doc, changed, stats }
 */
function mergeDocs(remoteDoc, localDoc) {
  const out = emptyDoc();
  const stats = { localWins: 0, remoteWins: 0, same: 0, };
  let changed = false;

  for (const name of COLLECTIONS) {
    const r = entriesOf(remoteDoc, name);
    const l = entriesOf(localDoc, name);
    const keys = new Set([...Object.keys(r), ...Object.keys(l)]);
    for (const k of keys) {
      const re = r[k];
      const le = l[k];
      let pick;
      if (re && !le) { pick = re; stats.remoteWins++; changed = true; }
      else if (le && !re) { pick = le; stats.localWins++; changed = true; }
      else if (re && le) {
        const lt = le.t || 0, rt = re.t || 0;
        if (lt > rt) { pick = le; stats.localWins++; changed = changed || !sameJSON(le, re); }
        else if (rt > lt) { pick = re; stats.remoteWins++; changed = changed || !sameJSON(le, re); }
        else if (re.s === 0 && le.s !== 0) {
          // 同一时刻：删除优先。宁可少一首，也别让「这台删了那台又给复活」反复来回
          pick = re; stats.remoteWins++; changed = true;
        } else if (le.s === 0 && re.s !== 0) {
          pick = le; stats.localWins++; changed = true;
        } else {
          pick = le; stats.same++;
          if (!sameJSON(le, re)) { changed = true; }
        }
      }
      if (!pick) continue;
      // 设置项没有「删除」语义：墓碑直接丢掉，别让它占着位置挡住恢复
      if (name === 'settings' && pick.s === 0) continue;
      out[name][k] = { t: pick.t || 0, s: pick.s === 0 ? 0 : 1, v: pick.s === 0 ? null : pick.v };
    }
  }
  prune(out);
  return { doc: out, changed, stats };
}

/** 清掉很久以前删掉的东西，别让文档无限变大 */
function prune(doc, now) {
  const cut = (now || Date.now()) - TOMB_KEEP_MS;
  for (const name of COLLECTIONS) {
    const m = doc[name];
    for (const k of Object.keys(m)) {
      const e = m[k];
      if (!e) { delete m[k]; continue; }
      if (e.s === 0 && (e.t || 0) < cut) delete m[k];
    }
  }
  return doc;
}

/** 文档指纹，用来判断「本地和远端到底是不是一样」 */
function fingerprint(doc) {
  return JSON.stringify(doc);
}

/** 摘要，显示在界面上给人看 */
function summarize(doc) {
  let fav = 0, pl = 0, set = 0;
  for (const k of Object.keys(entriesOf(doc, 'favorites'))) if (doc.favorites[k].s !== 0) fav++;
  for (const k of Object.keys(entriesOf(doc, 'playlists'))) if (doc.playlists[k].s !== 0) pl++;
  for (const k of Object.keys(entriesOf(doc, 'settings'))) if (doc.settings[k].s !== 0) set++;
  return { favorites: fav, playlists: pl, settings: set };
}

/* ===== github.js ===== */
/**
 * 同步传输层：GitHub 私有仓库 + contents API
 *
 * 为什么不用 Cloudflare Worker：实测本机网络到 *.workers.dev 的 TLS 直接被断
 * （TCP 70ms 能通，HTTPS 8s 超时，DNS 返回的是 Cloudflare 真 IP），
 * 而 api.github.com 一直可用。所以同步走 GitHub 仓库，Worker 版代码保留，
 * 将来有自定义域名可以切过去（接口一致）。
 *
 * 一次「同步」= 读一个文件 + 写一个文件，附带 sha 做乐观锁。
 */

class SyncError extends Error {
  constructor(msg, code) {
    super(msg);
    this.code = code || 'error';
  }
}

class ConflictError extends SyncError {
  constructor(doc, rev) {
    super('远端已被其他设备更新', 'conflict');
    this.doc = doc;
    this.rev = rev;
  }
}

const API = 'https://api.github.com';

function utf8ToBase64(str) {
  const bytes = new TextEncoder().encode(str);
  let bin = '';
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {
    bin += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
  }
  return btoa(bin);
}

function base64ToUtf8(b64) {
  const bin = atob(b64.replace(/\s/g, ''));
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return new TextDecoder().decode(bytes);
}

function createGithubTransport({ token, repo, path, branch }) {
  const filePath = (path || 'sync/main.json').replace(/^\/+/, '');
  const br = branch || 'main';

  async function call(url, opts = {}) {
    const res = await fetch(url, {
      ...opts,
      headers: {
        Accept: 'application/vnd.github+json',
        Authorization: `Bearer ${token}`,
        'X-GitHub-Api-Version': '2022-11-28',
        ...(opts.headers || {}),
      },
    });
    return res;
  }

  /** 读远端文档；没有就返回 null */
  async function read() {
    const url = `${API}/repos/${repo}/contents/${filePath}?ref=${encodeURIComponent(br)}&t=${Date.now()}`;
    const res = await call(url);
    if (res.status === 404) return null;
    if (res.status === 401) throw new SyncError('令牌无效或已过期', 'auth');
    if (res.status === 403) {
      const j = await res.json().catch(() => ({}));
      throw new SyncError(j.message || '没有权限（仓库是否私有、令牌是否授权该仓库）', 'forbidden');
    }
    if (!res.ok) throw new SyncError(`读取失败 HTTP ${res.status}`, 'http');
    const j = await res.json();
    if (!j.content) throw new SyncError('远端文件为空', 'empty');
    let doc;
    try {
      doc = JSON.parse(base64ToUtf8(j.content));
    } catch (e) {
      throw new SyncError('远端文件已损坏，不是合法 JSON', 'corrupt');
    }
    return { doc, rev: j.sha };
  }

  /** 写远端文档；sha 不匹配时抛 ConflictError */
  async function write(doc, baseSha) {
    const text = JSON.stringify(doc);
    const bytes = new TextEncoder().encode(text).length;
    if (bytes > 900 * 1024) {
      throw new SyncError(`数据 ${(bytes / 1024).toFixed(0)}KB 超出单次同步上限（900KB）`, 'too_large');
    }
    const body = {
      message: `sync ${new Date().toISOString()}`,
      content: utf8ToBase64(text),
      branch: br,
    };
    if (baseSha) body.sha = baseSha;

    const res = await call(`${API}/repos/${repo}/contents/${filePath}`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });

    if (res.status === 409 || res.status === 422) {
      // 别人刚写过：把最新的一份抓回来，交给上层重新合并
      const fresh = await read().catch(() => null);
      throw new ConflictError(fresh ? fresh.doc : null, fresh ? fresh.rev : null);
    }
    if (res.status === 401) throw new SyncError('令牌无效或已过期', 'auth');
    if (!res.ok) {
      const j = await res.json().catch(() => ({}));
      throw new SyncError(j.message || `写入失败 HTTP ${res.status}`, 'http');
    }
    const j = await res.json();
    return { rev: j.content && j.content.sha };
  }

  return { read, write, kind: 'github', describe: `${repo}/${filePath}` };
}

/** 校验同步码：8-64 位字母数字，用来在同一仓库里隔离不同身份 */
function codePath(code) {
  const c = String(code || '').trim();
  if (!/^[A-Za-z0-9_-]{4,64}$/.test(c)) throw new SyncError('同步码只能是 4-64 位字母、数字、下划线或短横线', 'bad_code');
  return c;
}

/* ===== sync-core.js ===== */
/**
 * 同步主流程（与传输层无关，电脑端 / 手机端共用）
 *
 * 一次同步：
 *   1. 读本地 → 和"上次同步的基线"比对，得出这次本地改了什么（带时间戳）
 *   2. 拉远端
 *   3. 三方合并（逐条取时间更晚的）
 *   4. 远端缺东西 / 合并结果更新 → 推上去（sha 冲突就重新拉、重新并、再推）
 *   5. 合并结果比本地新 → 写回本地
 *   6. 把合并结果当作新基线
 */

/** 稳定序列化：键排序，避免"内容一样但顺序不同"被当成有变化 */
function canonical(v) {
  if (Array.isArray(v)) return '[' + v.map(canonical).join(',') + ']';
  if (v && typeof v === 'object') {
    const keys = Object.keys(v).sort();
    return '{' + keys.map((k) => JSON.stringify(k) + ':' + canonical(v[k])).join(',') + '}';
  }
  return JSON.stringify(v === undefined ? null : v);
}

function normalize(doc) {
  const d = JSON.parse(JSON.stringify(doc && doc.v === 1 ? doc : emptyDoc()));
  prune(d);
  return d;
}

/**
 * @param {object} o
 * @param {object} o.transport            传输层（github.js 返回的对象）
 * @param {Function} o.pullLocal          读本地 -> {favorites, folders, playlists, settings}
 * @param {Function} o.pushLocal          写本地 <- {favorites, folders, playlists, settings}
 * @param {object} [o.state]              上次基线 {doc, rev}
 * @param {number} [o.now]
 * @param {number} [o.retries]
 */
async function syncOnce({ transport, pullLocal, pushLocal, state, now, retries = 3 }) {
  const t = now || Date.now();
  const base = normalize(state && state.doc ? state.doc : emptyDoc());

  const cur = docFromLists((await pullLocal()) || {});
  const localDoc = applyOps(base, diffOps(base, cur, t));

  let remote = await transport.read();
  let remoteDoc = normalize(remote ? remote.doc : emptyDoc());
  let remoteRev = remote ? remote.rev : null;

  let merged = null;
  let wroteRemote = false;
  let conflictRetries = 0;

  for (let i = 0; i < retries; i++) {
    merged = normalize(mergeDocs(remoteDoc, localDoc).doc);

    if (canonical(merged) === canonical(remoteDoc)) break;   // 远端已经是最新的

    try {
      const r = await transport.write(merged, remoteRev);
      remoteRev = r.rev || remoteRev;
      remoteDoc = merged;
      wroteRemote = true;
      break;
    } catch (e) {
      if (!(e instanceof ConflictError) || i === retries - 1) throw e;
      conflictRetries++;
      const fresh = await transport.read();
      remoteDoc = normalize(fresh ? fresh.doc : emptyDoc());
      remoteRev = fresh ? fresh.rev : null;
    }
  }

  const mergedLists = listsFromDoc(merged);
  const wroteLocal = canonical(docFromLists(mergedLists)) !== canonical(cur);
  if (wroteLocal) await pushLocal(mergedLists);

  return {
    doc: merged,
    rev: remoteRev,
    wroteRemote,
    wroteLocal,
    conflictRetries,
    summary: {
      favorites: mergedLists.favorites.length,
      playlists: mergedLists.playlists.length,
      folders: mergedLists.folders.length,
      settings: Object.keys(mergedLists.settings).length,
    },
  };
}

window.MIUI_SYNC = {
  emptyDoc, docFromLists, listsFromDoc, diffOps, applyOps, mergeDocs, prune,
  summarize, canonical, syncOnce, createGithubTransport, codePath,
  SyncError, ConflictError,
};
})();
