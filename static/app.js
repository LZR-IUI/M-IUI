'use strict';

/* ------------------------------------------------------------------ */
/* state + refs                                                        */
/* ------------------------------------------------------------------ */
const $ = (s) => document.querySelector(s);
const audio = $('#audio');
const tracks = new Map();          // token -> payload
let queue = [];                    // ordered tokens (play order)
let currentToken = null;
let currentTrack = null;          // 当前这首的完整数据（搜索结果重置后仍要用它显示列表）
let playSource = 'search';        // 当前播放来自：search 搜索结果 / pl 歌单 / fav 收藏
let skipCount = 0;                // 连续跳过坏源的次数，防止来回死跳
const qReady = new Set();         // 已探活成功、切过去就能响的 token
const qDead = new Set();          // 探活失败（上游地址挂了）的 token
const plResolved = new Map();     // 歌单曲目解析缓存：`歌单id:下标` → {res, at}
const favResolved = new Map();    // 收藏解析缓存：收藏 id → {res, at}
const plInflight = new Map();     // 正在解析中的请求，避免预取和点击重复发
const favInflight = new Map();
let searchES = null;
let sources = [];
const PAGE_SIZE = 6;      // 首屏先给 6 条，剩下的点「查看更多」再放出来
let shownLimit = PAGE_SIZE;

/* ------------------------------------------------------------------ */
/* sources（整合成一个「音乐源」按钮 + 小窗多选）                        */
/* ------------------------------------------------------------------ */
const srcSel = new Set();      // 已选中的音源 id

async function loadSources() {
  sources = await fetch('/api/sources').then(r => r.json());
  const list = $('#srcList');
  list.innerHTML = '';
  srcSel.clear();
  sources.forEach(src => {
    // 启动时默认全选：一次搜索就能同时覆盖所有音源
    srcSel.add(src.id);
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'src-item on';
    b.dataset.id = src.id;
    b.innerHTML = `<span><span class="si-name">${src.label}</span></span><span class="sw"></span>`;
    b.onclick = () => {
      if (srcSel.has(src.id)) {
        if (srcSel.size <= 1) { toast('至少保留一个音乐源'); return; }
        srcSel.delete(src.id);
        b.classList.remove('on');
      } else {
        srcSel.add(src.id);
        b.classList.add('on');
      }
      syncSrcBtn();
    };
    list.appendChild(b);
  });
  syncSrcBtn();
}

function syncSrcBtn() {
  const n = $('#srcCount');
  if (n) n.textContent = srcSel.size + '/' + sources.length;
}

function activeSources() {
  return sources.filter(s => srcSel.has(s.id)).map(s => s.id);
}

function openSource() {
  const m = $('#sourceModal');
  if (!m) return;
  m.hidden = false;
  requestAnimationFrame(() => m.classList.add('show'));
  $('#sourceBtn').classList.add('open');
}
function closeSource() {
  const m = $('#sourceModal');
  if (!m) return;
  m.classList.remove('show');
  $('#sourceBtn').classList.remove('open');
  setTimeout(() => { m.hidden = true; }, 180);
}
$('#sourceBtn').onclick = () => openSource();
$('#srcDone').onclick = () => closeSource();
$('#srcAll').onclick = () => {
  srcSel.clear();
  document.querySelectorAll('#srcList .src-item').forEach(it => {
    it.classList.add('on');
    srcSel.add(it.dataset.id);
  });
  syncSrcBtn();
};
$('#sourceModal').addEventListener('click', (e) => {
  if (e.target === $('#sourceModal')) closeSource();
});

/* ------------------------------------------------------------------ */
/* search (real-time SSE stream)                                       */
/* ------------------------------------------------------------------ */
$('#searchForm').addEventListener('submit', (e) => { e.preventDefault(); runSearch(); });

/* 点结果里的歌手名：填进搜索框 → 直接开搜 → 切到结果页 */
function searchArtist(name) {
  let n = String(name || '').trim();
  // "周杰伦 / 费玉清" 这种多歌手整串搜不出结果，只取第一位
  const first = (n.split(/\s*(?:\/|、|;|；|feat\.?|ft\.?)\s*/i)[0] || '').trim();
  if (first) n = first;
  if (!n) return;
  const input = $('#searchInput');
  if (input) input.value = n;
  if (!document.body.classList.contains('search-open')) {
    document.body.classList.add('search-open');
    $('#railSearch').classList.add('on');
  }
  closeRailMenu();
  runSearch();
  toast(`正在搜「${n}」`);
}

function runSearch() {
  const q = $('#searchInput').value.trim();
  if (!q) return;
  if (searchES) { searchES.close(); searchES = null; }
  setView('search');

  tracks.clear(); queue = [];
  plCurrent = null; plQueue = []; plPos = -1;   // 新搜索回到普通队列，别沿用旧歌单
  $('#results').innerHTML = '';
  $('#placeholder').hidden = true;
  $('#resultsHead').hidden = false;
  $('#searchBtn').disabled = true;

  const srcs = activeSources();
  const pending = new Set(srcs);
  let count = 0;
  let finished = false;
  setStatus(true, '搜索中…');

  const url = `/api/search?q=${encodeURIComponent(q)}&sources=${srcs.join(',')}`;
  const es = new EventSource(url);
  searchES = es;

  es.addEventListener('result', (ev) => {
    const t = JSON.parse(ev.data);
    tracks.set(t.token, t);
    queue.push(t.token);
    addRow(t);
    count++;
    setStatus(true, `已找到 ${count} 首…`);
  });
  es.addEventListener('source_start', () => {});
  es.addEventListener('source_done', (ev) => {
    const d = JSON.parse(ev.data);
    pending.delete(d.source);
  });
  es.addEventListener('source_error', (ev) => {
    const d = JSON.parse(ev.data);
    pending.delete(d.source);
  });
  es.addEventListener('done', () => {
    finished = true;
    es.close(); searchES = null;
    $('#searchBtn').disabled = false;
    if (count === 0) {
      $('#resultsHead').hidden = true;
      $('#placeholder').hidden = false;
      $('#placeholder').querySelector('h2').textContent = '没有找到结果';
      $('#placeholder').querySelector('p').textContent = '换个关键词，或在上方启用更多音乐源。';
      setStatus(false, '');
    } else {
      setStatus(false, `共 ${count} 首`);
    }
  });
  es.onerror = () => {
    if (finished) return;
    es.close(); searchES = null;
    $('#searchBtn').disabled = false;
    setStatus(false, count ? `共 ${count} 首` : '');
    if (count === 0) toast('搜索连接中断，请重试');
  };
}

function setStatus(busy, text) {
  const el = $('#searchStatus');
  el.innerHTML = (busy ? '<span class="spin"></span>' : '') + (text || '');
}

/* ------------------------------------------------------------------ */
/* result rows                                                         */
/* ------------------------------------------------------------------ */
function addRow(t) {
  const li = document.createElement('li');
  li.className = 'row';
  li.dataset.token = t.token;
  if ($('#results').children.length >= shownLimit) li.hidden = true;
  const cover = t.cover_url
    ? `<img src="/api/cover/${t.token}" loading="lazy" onerror="this.style.display='none';this.nextElementSibling.style.display='grid'"><span class="ph" style="display:none">♪</span>`
    : `<span class="ph">♪</span>`;
  li.innerHTML = `
    <div class="r-cover">
      ${cover}
      <span class="eq"><i></i><i></i><i></i></span>
    </div>
    <div class="r-title">
      <div class="name">${esc(t.song_name)}</div>
      <div class="artist" title="搜索这位歌手的歌">${esc(t.singers)}</div>
    </div>
    <div class="r-album">${esc(nz(t.album))}</div>
    <div class="r-dur">${esc(nz(t.duration))}</div>
    <div class="r-size ${t.lossless ? 'lossless' : ''}">${esc(nz(t.file_size))}</div>
    <div class="r-src"><span class="tag">${esc(t.source)}</span></div>
    <div class="r-act">
      <button class="a-fav" title="收藏">${ICON_HEART}</button>
      <button class="a-play" title="播放">${ICON_PLAY}</button>
      <button class="a-dl" title="下载">${ICON_DL}</button>
    </div>`;
  li.querySelector('.a-fav').onclick = (e) => { e.stopPropagation(); toggleFavorite(t, e.currentTarget); };
  li.querySelector('.a-play').onclick = (e) => { e.stopPropagation(); play(t.token); };
  li.querySelector('.a-dl').onclick = (e) => { e.stopPropagation(); startDownload(t.token, e.currentTarget); };
  const art = li.querySelector('.artist');
  if (art && String(t.singers || '').trim()) {
    art.onclick = (e) => { e.stopPropagation(); searchArtist(t.singers); };
    art.ondblclick = (e) => e.stopPropagation();
  }
  li.ondblclick = () => play(t.token);
  paintFavButton(li.querySelector('.a-fav'), t);
  $('#results').appendChild(li);
  updateMore();
}

/* 「查看更多」：首屏只露 6 条，点一次再放 6 条（搜索结果仍然全部在播放队列里） */
function updateMore() {
  const wrap = $('#moreWrap');
  const btn = $('#moreBtn');
  if (!wrap || !btn) return;
  const total = [...$('#results').children].filter(r => !r.dataset.pl).length;
  const rest = total - shownLimit;
  if (rest > 0) {
    wrap.hidden = false;
    btn.innerHTML = `查看更多<span class="mb-n">还有 ${rest} 首</span>`;
  } else {
    wrap.hidden = true;
  }
}
$('#moreBtn').onclick = () => {
  shownLimit += PAGE_SIZE;
  let k = 0;
  [...$('#results').children].forEach((r) => {
    if (r.dataset.pl !== undefined) return;
    r.hidden = k >= shownLimit;
    k++;
  });
  updateMore();
};

const ICON_PLAY = `<svg viewBox="0 0 24 24" width="16" height="16"><path d="M8 5v14l11-7z" fill="currentColor"/></svg>`;
const ICON_DL = `<svg viewBox="0 0 24 24" width="16" height="16"><path d="M12 3v10m0 0l-4-4m4 4l4-4M5 19h14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
const ICON_HEART = `<svg viewBox="0 0 24 24" width="16" height="16"><path d="M12 20s-7-4.4-7-9.3A3.9 3.9 0 0 1 12 8a3.9 3.9 0 0 1 7 2.7C19 15.6 12 20 12 20z" fill="currentColor"/></svg>`;
const esc = (s) => (s || '').replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
// 有些源会回 "NULL"、全角问号之类的脏字段，统一显示成破折号
const BADV = /^(null|none|undefined|n\/a|nan)$/i;
const nz = (s) => {
  const v = (s == null ? '' : String(s)).trim();
  if (!v || BADV.test(v) || /^[?？\s]{1,6}$/.test(v)) return '—';
  return v;
};

/* ------------------------------------------------------------------ */
/* playback + Web Audio visualizer                                     */
/* ------------------------------------------------------------------ */
let audioCtx = null, analyser = null, srcNode = null, vizData = null, vizRAF = null;

function ensureAudioGraph() {
  if (audioCtx) return;
  const AC = window.AudioContext || window.webkitAudioContext;
  audioCtx = new AC();
  srcNode = audioCtx.createMediaElementSource(audio);
  analyser = audioCtx.createAnalyser();
  analyser.fftSize = 128;
  analyser.smoothingTimeConstant = 0.8;
  srcNode.connect(analyser);
  analyser.connect(audioCtx.destination);
  vizData = new Uint8Array(analyser.frequencyBinCount);
  drawViz();
}

function play(token, src) {
  const t = tracks.get(token);
  if (!t) return;
  if (src) playSource = src;
  else if (queue.indexOf(token) >= 0) playSource = 'search';   // 搜索结果里的歌
  currentToken = token;
  currentTrack = t;
  ensureAudioGraph();
  if (audioCtx.state === 'suspended') audioCtx.resume();

  audio.src = `/api/stream/${token}`;
  audio.play().catch(() => { if (!qDead.has(token)) toast('无法播放该曲目'); });

  // now-playing meta
  $('#player').dataset.empty = 'false';
  $('#npTitle').textContent = t.song_name;
  $('#npArtist').textContent = t.singers;
  updateHome(t);
  const cv = $('#npCover');
  cv.innerHTML = `<div class="np-cover-fallback">♪</div>`;
  if (t.cover_url) {
    const img = new Image();
    img.onload = () => { cv.innerHTML = ''; cv.appendChild(img); };
    img.src = `/api/cover/${token}`;
  }

  document.querySelectorAll('.row.playing').forEach(r => r.classList.remove('playing'));
  const row = document.querySelector(`.row[data-token="${token}"]`);
  if (row) row.classList.add('playing');

  loadLyrics(token);
  queueTick();          // 播放列表跟着换行，并预取后面三首
  syncNpFav();
}

function step(dir) {
  // 歌单模式：按歌单顺序走
  if (playSource === 'pl' && plCurrent && plPos >= 0) {
    const n = plPos + dir;
    if (n >= 0 && n < plQueue.length) { playPlIndex(plQueue[n]); return; }
    return;
  }
  // 收藏模式：按收藏顺序走
  if (playSource === 'fav' && favQueue.length && favIndex >= 0) {
    const n = favIndex + dir;
    if (n >= 0 && n < favQueue.length) { playFavIndex(n); return; }
    return;
  }
  if (!currentToken) return;
  const i = queue.indexOf(currentToken);
  const next = queue[i + dir];
  if (next) play(next, 'search');
}

$('#playBtn').onclick = () => {
  if (!currentToken) { if (queue.length) play(queue[0]); return; }
  if (audio.paused) { if (audioCtx?.state === 'suspended') audioCtx.resume(); audio.play(); }
  else audio.pause();
};
$('#prevBtn').onclick = () => step(-1);
$('#nextBtn').onclick = () => step(1);
audio.addEventListener('ended', () => {
  if (playSource === 'pl' && plCurrent && plPos >= 0 && plPos < plQueue.length - 1) {
    playPlIndex(plQueue[plPos + 1]);
    return;
  }
  if (playSource === 'fav' && favQueue.length && favIndex >= 0 && favIndex < favQueue.length - 1) {
    playFavIndex(favIndex + 1);
    return;
  }
  step(1);
});
// 源失效（令牌过期 / 上游挂掉）：标记死源，自动往下一首跳，最多连跳 3 次防死循环
audio.addEventListener('error', () => {
  if (!currentToken) return;
  qDead.add(currentToken);
  qReady.delete(currentToken);
  if (skipCount >= 3) return;
  skipCount++;
  toast('这首源已失效，自动跳到下一首');
  setTimeout(() => step(1), 60);
});
audio.addEventListener('playing', () => { skipCount = 0; });
audio.addEventListener('play', () => syncPlayIcon(true));
audio.addEventListener('pause', () => syncPlayIcon(false));

function syncPlayIcon(playing) {
  const pl = $('#player');
  if (pl) pl.dataset.playing = playing ? 'true' : 'false';
  const vz = $('#vizBg');
  if (vz) vz.classList.toggle('idle', !playing);
}
syncPlayIcon(false);   // 初始态：显示播放三角，而不是暂停图标
drawViz();             // 背景律动先跑起来（没在播时是一层很淡的静态波）

/* time + seek */
audio.addEventListener('loadedmetadata', () => { $('#durTime').textContent = fmt(audio.duration); });
audio.addEventListener('timeupdate', () => {
  const d = audio.duration || 0, c = audio.currentTime || 0;
  $('#curTime').textContent = fmt(c);
  const p = d ? (c / d) * 100 : 0;
  $('#seekFill').style.width = p + '%';
  $('#seekKnob').style.left = p + '%';
  syncLyric(c);
});
function fmt(s) { if (!isFinite(s)) return '0:00'; s = Math.floor(s); return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`; }

dragControl($('#seekTrack'), (ratio) => { if (audio.duration) audio.currentTime = ratio * audio.duration; });
const volFill = $('#volFill');
audio.volume = 0.75;
dragControl($('#volTrack'), (ratio) => { audio.volume = ratio; volFill.style.width = (ratio * 100) + '%'; });

function dragControl(track, onSet) {
  const handle = (e) => {
    const rect = track.getBoundingClientRect();
    const x = (e.touches ? e.touches[0].clientX : e.clientX) - rect.left;
    onSet(Math.min(1, Math.max(0, x / rect.width)));
  };
  let dragging = false;
  const down = (e) => { dragging = true; handle(e); e.preventDefault(); };
  track.addEventListener('mousedown', down);
  track.addEventListener('touchstart', down, { passive: false });
  window.addEventListener('mousemove', (e) => dragging && handle(e));
  window.addEventListener('touchmove', (e) => dragging && handle(e), { passive: false });
  window.addEventListener('mouseup', () => dragging = false);
  window.addEventListener('touchend', () => dragging = false);
}

/* visualizer：横铺在播放条背景层的律动 */
function drawViz() {
  if (vizRAF) return;                 // 只跑一个循环
  const canvas = $('#vizBg');
  if (!canvas) return;
  const ctx = canvas.getContext('2d');
  const dpr = window.devicePixelRatio || 1;
  let W = 0, H = 0;
  const fit = () => {
    const w = Math.max(2, Math.round(canvas.clientWidth * dpr));
    const h = Math.max(2, Math.round(canvas.clientHeight * dpr));
    if (w !== W || h !== H) { W = canvas.width = w; H = canvas.height = h; }
  };
  const render = () => {
    vizRAF = requestAnimationFrame(render);
    fit();
    if (!W || !H) return;
    ctx.clearRect(0, 0, W, H);
    const barW = 10 * dpr;
    const bars = Math.max(10, Math.floor(W / barW));
    const bw = (W / bars) * 0.46;
    let data = null;
    if (analyser && !audio.paused) { analyser.getByteFrequencyData(vizData); data = vizData; }
    const grad = ctx.createLinearGradient(0, 0, W, 0);
    // 律动带统一走中性灰阶：暗壁纸白条、亮壁纸深灰条，不带主题色
    const vizDark = document.body.classList.contains('bg-dark');
    grad.addColorStop(0, vizDark ? 'rgba(255,255,255,.95)' : 'rgba(30,24,40,.55)');
    grad.addColorStop(.5, vizDark ? 'rgba(226,222,236,.70)' : 'rgba(30,24,40,.35)');
    grad.addColorStop(1, vizDark ? 'rgba(255,255,255,.95)' : 'rgba(30,24,40,.55)');
    ctx.fillStyle = grad;
    for (let i = 0; i < bars; i++) {
      let v;
      if (data) {
        // 左右对称：中间低频、两侧高频，整条看起来像一道声波，不会一半空一半满
        const half = bars / 2;
        const k = i < half ? i / half : (bars - 1 - i) / half;
        const idx = Math.floor(Math.pow(k, 1.2) * (data.length - 1));
        const raw = data[idx] / 255;
        v = Math.min(1, Math.pow(raw, .72) * 1.55) + 0.04;
      } else {
        v = 0.05 + 0.035 * Math.abs(Math.sin(Date.now() / 780 + i * .32));
      }
      const bh = Math.max(2 * dpr, v * H * 0.9);
      const cx = (i + .5) * (W / bars);
      const x = cx - bw / 2, y = (H - bh) / 2;
      roundRect(ctx, x, y, bw, bh, Math.min(bw / 2, 3 * dpr));
      ctx.fill();
    }
  };
  render();
}
function roundRect(ctx, x, y, w, h, r) {
  ctx.beginPath();
  ctx.moveTo(x + r, y);
  ctx.arcTo(x + w, y, x + w, y + h, r);
  ctx.arcTo(x + w, y + h, x, y + h, r);
  ctx.arcTo(x, y + h, x, y, r);
  ctx.arcTo(x, y, x + w, y, r);
  ctx.closePath();
}

/* ------------------------------------------------------------------ */
/* lyrics (synced LRC)                                                 */
/* ------------------------------------------------------------------ */
let lyricLines = [];   // {t, text}
let lyricActive = -1;

async function loadLyrics(token) {
  lyricLines = []; lyricActive = -1;
  const scroll = $('#lyricsScroll');
  scroll.innerHTML = '<div class="empty">加载歌词…</div>';
  try {
    const { lyric } = await fetch(`/api/lyric/${token}`).then(r => r.json());
    lyricLines = parseLRC(lyric);
    if (!lyricLines.length) { scroll.innerHTML = '<div class="empty">暂无歌词</div>'; renderHomeLyrics(); return; }
    scroll.innerHTML = '';
    lyricLines.forEach((l, i) => {
      const d = document.createElement('div');
      d.className = 'lr'; d.dataset.i = i; d.textContent = l.text;
      d.onclick = () => { if (audio.duration) audio.currentTime = l.t; };
      scroll.appendChild(d);
    });
  } catch { scroll.innerHTML = '<div class="empty">暂无歌词</div>'; }
  renderHomeLyrics();
}
function parseLRC(text) {
  if (!text) return [];
  const out = [];
  for (const line of text.split('\n')) {
    const times = [...line.matchAll(/\[(\d{1,2}):(\d{2})(?:[.:](\d{1,3}))?\]/g)];
    const content = line.replace(/\[[^\]]*\]/g, '').trim();
    if (!content) continue;
    for (const m of times) {
      const t = (+m[1]) * 60 + (+m[2]) + (m[3] ? (+('0.' + m[3])) : 0);
      out.push({ t, text: content });
    }
  }
  return out.sort((a, b) => a.t - b.t);
}
function syncLyric(c) {
  if (!lyricLines.length) return;
  let idx = -1;
  for (let i = 0; i < lyricLines.length; i++) { if (lyricLines[i].t <= c + 0.2) idx = i; else break; }
  if (idx === lyricActive) return;
  lyricActive = idx;
  const scroll = $('#lyricsScroll');
  scroll.querySelectorAll('.lr.active').forEach(e => e.classList.remove('active'));
  const el = scroll.querySelector(`.lr[data-i="${idx}"]`);
  if (el) {
    el.classList.add('active');
    // 用户手动翻歌词时不抢滚动条，停手 0.5 秒后由 lyrHold 跳回来
    if ($('#lyricsPanel').classList.contains('open') && !lyrManual) {
      const top = el.offsetTop - scroll.clientHeight / 2 + el.clientHeight / 2;
      scroll.scrollTo({ top, behavior: 'smooth' });
    }
  }
  syncHomeLyric(idx);
}

/* 歌词面板：手一停 0.5 秒，自动跳回当前唱到的那一行 */
let lyrManual = false;
let lyrManualTimer = null;
function lyrJumpToActive() {
  const scroll = $('#lyricsScroll');
  if (!scroll || lyricActive < 0) return;
  const el = scroll.querySelector(`.lr[data-i="${lyricActive}"]`);
  if (!el) return;
  const top = el.offsetTop - scroll.clientHeight / 2 + el.clientHeight / 2;
  scroll.scrollTo({ top: Math.max(0, top), behavior: 'smooth' });
}
(function bindLyricManual() {
  const scroll = $('#lyricsScroll');
  if (!scroll) return;
  const hold = () => {
    lyrManual = true;
    clearTimeout(lyrManualTimer);
    lyrManualTimer = setTimeout(() => { lyrManual = false; lyrJumpToActive(); }, 500);
  };
  ['wheel', 'pointerdown', 'touchstart', 'touchmove', 'keydown'].forEach(
    ev => scroll.addEventListener(ev, hold, { passive: true })
  );
})();

/* ------------------------------------------------------------------ */
/* 主页：当前歌曲 + 大屏歌词                                            */
/* ------------------------------------------------------------------ */
function setView(v) {
  document.body.dataset.view = v;
  // 主页是最底层：不在主页时才显示「返回」
  const back = $('#backBtn');
  if (back) back.hidden = (v === 'home');
  // 从搜索结果退回主页时，歌词可能因为容器尺寸变化没画准，重画一次
  if (v === 'home') requestAnimationFrame(() => {
    if (lyricActive >= 0 && $('#hlList').querySelector('.hl')) syncHomeLyric(lyricActive);
    else paintHome();
  });
}
$('#backBtn').onclick = () => setView('home');

/* ------------------------------------------------------------------ */
/* 右侧竖排圆钮：搜索展开 / 库菜单（收藏·歌单·下载）                    */
/* ------------------------------------------------------------------ */
function syncRailMenu() {
  $('#railFav').classList.toggle('on', $('#favDrawer').classList.contains('open'));
  $('#railPl').classList.toggle('on', $('#plDrawer').classList.contains('open'));
  $('#railDl').classList.toggle('on', $('#dlDrawer').classList.contains('open'));
}
function closeRailMenu() {
  $('#railMenu').classList.remove('open');
  $('#railLib').classList.remove('on');
}
$('#railLib').onclick = () => {
  const open = !$('#railMenu').classList.contains('open');
  $('#railMenu').classList.toggle('open', open);
  $('#railLib').classList.toggle('on', open);
};
$('#railSearch').onclick = () => {
  const open = !document.body.classList.contains('search-open');
  document.body.classList.toggle('search-open', open);
  $('#railSearch').classList.toggle('on', open);
  closeRailMenu();
  if (open) setTimeout(() => { const i = $('#searchInput'); if (i) i.focus(); }, 140);
};
document.addEventListener('click', (e) => {
  if (!$('#railMenu').classList.contains('open')) return;
  if (e.target.closest('#railMenu') || e.target.closest('#railLib')) return;
  closeRailMenu();
});

/* ------------------------------------------------------------------ */
/* 主页歌词：鱼眼（离中心越远越缩小、越淡、越向后倒）                     */
/* ------------------------------------------------------------------ */
let homeCenter = 0;        // 当前行中心在列表里的纵向位置
let homeExtra = 0;         // 滚轮手动翻歌词时叠加的位移
let homeManual = false;    // 正在手动看歌词：这期间不跟着进度跳
let homeManualTimer = null;

function homeReset() {
  homeCenter = 0;
  homeExtra = 0;
  homeManual = false;
  clearTimeout(homeManualTimer);
  $('#homeLyrics').classList.remove('browsing');
  const box = $('#hlList');
  if (box) { box.style.transition = ''; box.style.transform = 'translateY(0)'; }
}

function homeApply(animate) {
  const box = $('#hlList');
  if (!box) return;
  box.style.transition = animate ? '' : 'none';
  box.style.transform = `translateY(${-(homeCenter + homeExtra)}px)`;
  requestAnimationFrame(paintHome);
}

function paintHome() {
  const box = $('#hlList');
  const wrap = $('#homeLyrics');
  if (!box || !wrap) return;
  const nodes = box.querySelectorAll('.hl');
  if (!nodes.length) return;
  const H = wrap.clientHeight;
  if (!H) return;
  const mid = H / 2;
  const half = H / 2;
  const base = H / 2;                 // 列表顶边在容器正中的位置（top:50%）
  const shift = homeCenter + homeExtra;
  const act = box.querySelector('.hl.active');
  nodes.forEach(el => {
    const cy = base + el.offsetTop + el.offsetHeight / 2 - shift;
    const rel = Math.max(-1, Math.min(1, (cy - mid) / half));   // -1 顶部 → +1 底部
    const k = Math.abs(rel);
    const e = k * k;
    const txt = (el.textContent || '').trim();
    // 很长的句子放大后会顶出左右边界，按字数收一档
    const shrink = txt.length > 18 ? Math.max(0.74, 18 / txt.length) : 1;
    const on = el === act;
    const sc = (on ? 1 : 1 - 0.22 * e) * shrink;
    el.style.transform = `rotateX(${(-rel * 22).toFixed(2)}deg) scale(${sc.toFixed(3)})`;
    el.style.opacity = on ? '1' : (1 - 0.68 * e).toFixed(3);
  });
}

function updateHome(t) {
  // 主页只剩歌词：切歌时先把上一首清掉，等歌词到位再填
  const box = $('#hlList');
  if (!t || !box) return;
  homeReset();
  box.innerHTML = '<div class="hl-empty">正在载入歌词…</div>';
}

function renderHomeLyrics() {
  const box = $('#hlList');
  if (!box) return;
  homeReset();
  box.innerHTML = '';
  if (!lyricLines.length) {
    box.innerHTML = '<div class="hl-empty">这首歌还没有歌词<br>换一首试试，或者稍后再看</div>';
    return;
  }
  lyricLines.forEach((l, i) => {
    const d = document.createElement('div');
    d.className = 'hl'; d.dataset.i = i; d.textContent = l.text;
    d.onclick = () => {
      homeExtra = 0; homeManual = false; clearTimeout(homeManualTimer);
      $('#homeLyrics').classList.remove('browsing');
      if (audio.duration) audio.currentTime = l.t;
      homeApply(true);
    };
    box.appendChild(d);
  });
  syncHomeLyric(0);
}

function syncHomeLyric(idx) {
  const box = $('#hlList');
  if (!box || !box.querySelector('.hl')) return;
  box.querySelectorAll('.hl.active').forEach(e => e.classList.remove('active'));
  const el = box.querySelector(`.hl[data-i="${idx}"]`);
  if (!el) return;
  el.classList.add('active');
  // 手动翻看歌词时先不抢位置，停手 0.5 秒后再回到当前唱到的那句
  if (homeManual) { paintHome(); return; }
  homeCenter = el.offsetTop + el.offsetHeight / 2;
  homeExtra = 0;
  homeApply(true);
}

/* 滚轮翻歌词：手一停 0.5 秒，自动跳回当前播放到的那一行 */
(function bindHomeBrowse() {
  const wrap = $('#homeLyrics');
  if (!wrap) return;
  wrap.addEventListener('wheel', (e) => {
    const box = $('#hlList');
    if (!box || !box.querySelector('.hl')) return;
    e.preventDefault();
    const H = wrap.clientHeight;
    const total = box.scrollHeight;
    homeExtra += e.deltaY;          // 向下滚=看后面的句子
    const minE = -homeCenter;
    const maxE = Math.max(minE, total - H * 0.5 - homeCenter);
    homeExtra = Math.max(minE, Math.min(maxE, homeExtra));
    wrap.classList.add('browsing');
    homeManual = true;
    clearTimeout(homeManualTimer);
    homeManualTimer = setTimeout(() => {
      homeManual = false;
      homeExtra = 0;
      wrap.classList.remove('browsing');
      // 回位前按当前句重新算一次中心（翻看期间唱到别的句子了）
      const act = box.querySelector('.hl.active');
      if (act) homeCenter = act.offsetTop + act.offsetHeight / 2;
      homeApply(true);
    }, 500);
    homeApply(false);
  }, { passive: false });
})();

window.addEventListener('resize', () => {
  if (lyricActive >= 0) syncHomeLyric(lyricActive); else requestAnimationFrame(paintHome);
});

// 英文字体（Space Grotesk）是外链的，晚到时行高会变，回来重算一次
if (document.fonts && document.fonts.ready) {
  document.fonts.ready.then(() => {
    if (lyricActive >= 0 && $('#hlList').querySelector('.hl')) syncHomeLyric(lyricActive);
  });
}

$('#lyricsClose').onclick = () => { $('#lyricsPanel').classList.remove('open'); };

/* ------------------------------------------------------------------ */
/* downloads                                                           */
/* ------------------------------------------------------------------ */
let dlCount = 0;

/* 面板以点击处为原点放大淡入 + 背景遮罩 */
function spreadFrom(panel, ev) {
  if (!panel) return;
  if (ev && typeof ev.clientX === 'number') {
    const w = Math.min(880, window.innerWidth * 0.92);
    const h = Math.min(660, window.innerHeight * 0.84);
    panel.style.setProperty('--ox', (ev.clientX - (window.innerWidth - w) / 2) + 'px');
    panel.style.setProperty('--oy', (ev.clientY - (window.innerHeight - h) / 2) + 'px');
  }
}
function anyPanelOpen() {
  return ['#dlDrawer', '#favDrawer', '#plDrawer'].some(s => $(s) && $(s).classList.contains('open'));
}
function showScrim(on) {
  const s = $('#panelScrim');
  if (!s) return;
  document.body.classList.toggle('panel-open', !!on);
  if (on) {
    s.hidden = false;
    requestAnimationFrame(() => s.classList.add('show'));
  } else {
    s.classList.remove('show');
    setTimeout(() => { if (!s.classList.contains('show')) s.hidden = true; }, 300);
  }
}
function openPanel(sel, ev) {
  const p = $(sel);
  if (!p) return;
  const willOpen = !p.classList.contains('open');
  if (willOpen) spreadFrom(p, ev);
  p.classList.toggle('open', willOpen);
  showScrim(anyPanelOpen());
  syncRailMenu();
}
function closeAllPanels() {
  ['#dlDrawer', '#favDrawer', '#plDrawer'].forEach(s => { const p = $(s); if (p) p.classList.remove('open'); });
  showScrim(false);
  syncRailMenu();
}
$('#panelScrim').onclick = () => closeAllPanels();

const railDl = $('#railDl');
railDl.onclick = (e) => {
  const others = ['#favDrawer', '#plDrawer', '#lyricsPanel'];
  others.forEach(s => $(s).classList.remove('open'));
  openPanel('#dlDrawer', e);
};
$('#dlClose').onclick = () => openPanel('#dlDrawer');

async function startDownload(token, btn) {
  const t = tracks.get(token);
  if (!t) return;
  if (btn) btn.classList.add('busy');
  try {
    const res = await fetch('/api/download', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ token })
    }).then(r => r.json());
    if (res.error) { toast(res.error); if (btn) btn.classList.remove('busy'); return; }
    const item = addDlItem(t);
    trackDownload(res.download_id, item, btn);
  } catch {
    toast('下载启动失败'); if (btn) btn.classList.remove('busy');
  }
}

function addDlItem(t) {
  const list = $('#dlList');
  const empty = list.querySelector('.dl-empty'); if (empty) empty.remove();
  const li = document.createElement('li');
  li.className = 'dl-item';
  li.innerHTML = `
    <div class="dl-name">${esc(t.song_name)} · ${esc(t.singers)}</div>
    <div class="dl-bar"><i></i></div>
    <div class="dl-stat"><span class="prog">准备中…</span><span class="s"></span></div>`;
  list.prepend(li);
  dlCount++; $('#railDlCount').textContent = dlCount; $('#railDot').hidden = false;
  return li;
}

function trackDownload(id, item, btn) {
  const es = new EventSource(`/api/download/${id}/progress`);
  es.addEventListener('progress', (ev) => {
    const d = JSON.parse(ev.data);
    const bar = item.querySelector('.dl-bar i');
    const prog = item.querySelector('.prog');
    const s = item.querySelector('.s');
    if (d.status === 'error') {
      item.classList.add('error'); prog.textContent = '失败';
      s.textContent = (d.message || '').slice(0, 24);
      es.close(); if (btn) btn.classList.remove('busy'); return;
    }
    const total = d.total || 0, done = d.downloaded || 0;
    const pct = total ? Math.min(100, done / total * 100) : 0;
    bar.style.width = (total ? pct : 8) + '%';
    prog.textContent = mb(done) + (total ? ' / ' + mb(total) : '');
    if (d.status === 'downloading' && d.speed) s.textContent = mb(d.speed) + '/s';
    if (d.status === 'done') {
      item.classList.add('done');
      bar.style.width = '100%';
      prog.textContent = mb(d.total || done);
      s.textContent = '完成';
      const a = document.createElement('a');
      a.className = 'dl-save'; a.href = `/api/file/${id}`; a.textContent = '↓ 保存到本地';
      a.setAttribute('download', '');
      item.appendChild(a);
      es.close(); if (btn) btn.classList.remove('busy');
      toast('下载完成：' + (d.name || ''));
    }
  });
  es.onerror = () => { es.close(); if (btn) btn.classList.remove('busy'); };
}
function mb(b) { return (b / 1048576).toFixed(1) + 'MB'; }

/* ------------------------------------------------------------------ */
/* favorites / playlist                                                */
/* ------------------------------------------------------------------ */
let favs = [];                 // 收藏（服务端 favorites.json 的 items）
let favFolders = [];           // 收藏文件夹 [{id,name}]
let favFilter = 'all';         // all | none | <folderId>
let favQuery = '';             // 收藏内的搜索词
let favQueue = [];             // 正在按歌单播放的收藏 id
let favIndex = -1;

const favKey = (t) => `${t.source}|${t.song_name}|${t.singers}`;
const isFav = (t) => favs.some(f => favKey(f) === favKey(t));

function paintFavButton(btn, t) {
  if (!btn || !t) return;
  const on = isFav(t);
  btn.classList.toggle('on', on);
  btn.title = on ? '取消收藏' : '收藏';
}

/* 控制栏（播放条右侧）上的收藏键：跟着当前曲目和收藏列表的状态走 */
function syncNpFav() {
  const b = $('#npFavBtn');
  if (!b) return;
  const t = currentToken ? tracks.get(currentToken) : null;
  const on = !!t && isFav(t);
  b.classList.toggle('on', on);
  b.disabled = !t;
  b.title = !t ? '收藏当前歌曲' : (on ? '取消收藏' : '收藏');
  b.setAttribute('aria-label', b.title);
}
const npFavBtn = $('#npFavBtn');
if (npFavBtn) {
  npFavBtn.onclick = () => {
    const t = currentToken ? tracks.get(currentToken) : null;
    if (!t) { toast('先播放一首歌再收藏'); return; }
    toggleFavorite(t);
  };
}

async function loadFavorites() {
  try {
    const data = await fetch('/api/favorites').then(r => r.json());
    if (Array.isArray(data)) {
      favs = data;
      favFolders = [];
    } else {
      favs = Array.isArray(data.items) ? data.items : [];
      favFolders = Array.isArray(data.folders) ? data.folders : [];
    }
  } catch { favs = []; favFolders = []; }
  if (favFilter !== 'all' && favFilter !== 'none'
      && !favFolders.some(f => f.id === favFilter)) favFilter = 'all';
  $('#favCount').textContent = favs.length;
  const badge = $('#railFavCount');
  if (badge) badge.textContent = favs.length;
  renderFavFolders();
  renderFavList();
  document.querySelectorAll('.row').forEach(row => {
    paintFavButton(row.querySelector('.a-fav'), tracks.get(row.dataset.token));
  });
  syncNpFav();
}

/* ---------- 收藏文件夹 ---------- */
const folderName = (id) => (favFolders.find(f => f.id === id) || {}).name || '';

function visibleFavs() {
  let rows = favs;
  if (favFilter === 'none') rows = rows.filter(f => !f.folder);
  else if (favFilter !== 'all') rows = rows.filter(f => f.folder === favFilter);
  const q = favQuery.trim().toLowerCase();
  if (q) {
    rows = rows.filter(f => `${f.song_name || ''} ${f.singers || ''} ${f.album || ''}`
      .toLowerCase().includes(q));
  }
  return rows;
}

function renderFavFolders() {
  const box = $('#favFolders');
  if (!box) return;
  box.innerHTML = '';
  const mk = (id, label, n) => {
    const b = document.createElement('button');
    b.className = 'fav-chip' + (favFilter === id ? ' on' : '');
    b.dataset.id = id;
    b.innerHTML = `${esc(label)}<span class="fc-n">${n}</span>`;
    b.onclick = () => { favFilter = id; renderFavFolders(); renderFavList(); };
    if (id !== 'all' && id !== 'none') {
      b.title = '双击重命名 · 右键删除';
      b.ondblclick = (e) => { e.preventDefault(); renameFolder(id); };
      b.oncontextmenu = (e) => { e.preventDefault(); deleteFolder(id); };
    }
    box.appendChild(b);
  };
  mk('all', '全部', favs.length);
  mk('none', '未分类', favs.filter(f => !f.folder).length);
  favFolders.forEach(f => mk(f.id, f.name, favs.filter(x => x.folder === f.id).length));
}

async function toggleFavorite(t, btn) {
  if (!t || !t.token) { toast('曲目已过期，请重新搜索'); return; }
  if (isFav(t)) {
    const hit = favs.find(f => favKey(f) === favKey(t));
    if (!hit) return;
    try {
      await fetch(`/api/favorites/${hit.id}`, { method: 'DELETE' });
      toast('已取消收藏');
      await loadFavorites();
    } catch { toast('操作失败，请重试'); }
    return;
  }
  try {
    const res = await fetch('/api/favorites', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ token: t.token })
    }).then(r => r.json());
    if (res.error) { toast(res.error); return; }
    toast(res.duplicate ? '这首歌已经在收藏里了' : '已加入收藏 ♥');
    await loadFavorites();
  } catch { toast('操作失败，请重试'); }
}

function renderFavList() {
  const list = $('#favList');
  list.innerHTML = '';
  const rows = visibleFavs();
  if (!rows.length) {
    list.innerHTML = favQuery.trim()
      ? `<li class="fav-empty">这个范围里没有「${esc(favQuery.trim())}」。换个关键词，或点上面的「全部」再找找。</li>`
      : favs.length
        ? '<li class="fav-empty">这个文件夹还是空的。点收藏条目上的 ⇢ 可以把歌移进来。</li>'
        : '<li class="fav-empty">还没有收藏。搜索后点每行的 ♥ 就能收藏，这里可顺序或随机播放。</li>';
    return;
  }
  rows.forEach((f) => {
    const li = document.createElement('li');
    li.className = 'dl-item fav-item';
    const fname = folderName(f.folder);
    li.innerHTML = `
      <div class="fav-row">
        <div class="fav-cover">${f.cover_url ? `<img src="${esc(f.cover_url)}" loading="lazy" onerror="this.remove()">` : '♪'}</div>
        <div class="fav-meta">
          <div class="dl-name">${esc(f.song_name)}</div>
          <div class="fav-sub"><span class="fav-artist" title="搜索这位歌手的歌">${esc(f.singers)}</span> · ${esc(f.source)}</div>
          ${fname ? `<div class="fav-tagline">${esc(fname)}</div>` : ''}
        </div>
        <button class="fav-move" title="移动到文件夹">⇢</button>
        <button class="fav-play" title="播放">${ICON_PLAY}</button>
        <button class="fav-del" title="移除">✕</button>
      </div>`;
    li.querySelector('.fav-play').onclick = () => {
      favQueue = rows.map(x => x.id);
      playFavIndex(rows.indexOf(f));
    };
    li.querySelector('.fav-move').onclick = (e) => {
      e.stopPropagation();
      openPick(f);
    };
    const fa = li.querySelector('.fav-artist');
    if (fa && String(f.singers || '').trim()) {
      fa.onclick = (e) => { e.stopPropagation(); searchArtist(f.singers); };
    }
    li.querySelector('.fav-del').onclick = async (e) => {
      e.stopPropagation();
      await fetch(`/api/favorites/${f.id}`, { method: 'DELETE' });
      await loadFavorites();
      toast('已移除收藏');
    };
    list.appendChild(li);
  });
}

/* 新建 / 重命名 / 删除文件夹 */
let inputCb = null;
function askName(title, hint, value, cb) {
  const m = $('#inputModal');
  $('#inputTitle').textContent = title;
  $('#inputHint').textContent = hint || '';
  const field = $('#inputField');
  field.value = value || '';
  inputCb = cb;
  m.hidden = false;
  requestAnimationFrame(() => { m.classList.add('show'); field.focus(); field.select(); });
}
function closeInput() {
  const m = $('#inputModal');
  m.classList.remove('show');
  setTimeout(() => { m.hidden = true; }, 160);
}
$('#inputCancel').onclick = closeInput;
$('#inputOk').onclick = async () => {
  const name = $('#inputField').value.trim();
  if (!name) { toast('名称不能为空'); return; }
  const cb = inputCb;
  closeInput();
  if (cb) await cb(name);
};
$('#inputField').addEventListener('keydown', (e) => {
  if (e.key === 'Enter') { e.preventDefault(); $('#inputOk').click(); }
});

async function newFolder() {
  askName('新建文件夹', '给这个收藏文件夹起个名字（最多 20 字）', '', async (name) => {
    const res = await fetch('/api/fav-folders', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name }),
    }).then(r => r.json()).catch(() => ({ error: '网络错误' }));
    if (res.error) { toast(res.error); return; }
    favFilter = res.folder.id;
    await loadFavorites();
    toast(`已新建文件夹「${res.folder.name}」`);
  });
}
function renameFolder(id) {
  const cur = folderName(id);
  askName('重命名文件夹', '改个更好记的名字', cur, async (name) => {
    const res = await fetch(`/api/fav-folders/${id}`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name }),
    }).then(r => r.json()).catch(() => ({ error: '网络错误' }));
    if (res.error) { toast(res.error); return; }
    await loadFavorites();
    toast('已重命名');
  });
}
async function deleteFolder(id) {
  const name = folderName(id);
  askName('删除文件夹', `「${name}」里的收藏会回到「未分类」，不会被删掉。输入 ok 确认`, '', async (v) => {
    if (v.toLowerCase() !== 'ok') { toast('已取消'); return; }
    await fetch(`/api/fav-folders/${id}`, { method: 'DELETE' });
    if (favFilter === id) favFilter = 'all';
    await loadFavorites();
    toast(`已删除「${name}」`);
  });
}
$('#favNewFolder').onclick = newFolder;

/* 把收藏移到某个文件夹 */
let pickTarget = null;
function openPick(f) {
  pickTarget = f;
  const box = $('#pickList');
  box.innerHTML = '';
  const mk = (id, label, n) => {
    const b = document.createElement('button');
    b.className = 'pick-item' + ((f.folder || '') === id ? ' on' : '');
    b.innerHTML = `<span class="pi-ico">${id ? '▸' : '○'}</span><span class="pi-name">${esc(label)}</span><span class="pi-n">${n}</span>`;
    b.onclick = async () => {
      const res = await fetch(`/api/favorites/${f.id}/folder`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ folder: id }),
      }).then(r => r.json()).catch(() => ({ error: '网络错误' }));
      closePick();
      if (res.error) { toast(res.error); return; }
      await loadFavorites();
      toast(id ? `已移到「${label}」` : '已移回未分类');
    };
    box.appendChild(b);
  };
  mk('', '未分类', favs.filter(x => !x.folder).length);
  favFolders.forEach(fo => mk(fo.id, fo.name, favs.filter(x => x.folder === fo.id).length));
  const add = document.createElement('button');
  add.className = 'pick-item';
  add.innerHTML = '<span class="pi-ico">＋</span><span class="pi-name">新建文件夹…</span><span class="pi-n"></span>';
  add.onclick = () => {
    closePick();
    askName('新建文件夹', '会同时把这首歌移进去', '', async (name) => {
      const res = await fetch('/api/fav-folders', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name }),
      }).then(r => r.json()).catch(() => ({ error: '网络错误' }));
      if (res.error) { toast(res.error); return; }
      await fetch(`/api/favorites/${f.id}/folder`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ folder: res.folder.id }),
      });
      await loadFavorites();
      toast(`已移到「${res.folder.name}」`);
    });
  };
  box.appendChild(add);
  const m = $('#pickModal');
  m.hidden = false;
  requestAnimationFrame(() => m.classList.add('show'));
}
function closePick() {
  const m = $('#pickModal');
  m.classList.remove('show');
  setTimeout(() => { m.hidden = true; }, 160);
}
$('#pickCancel').onclick = closePick;
$('#pickModal').addEventListener('click', (e) => { if (e.target === $('#pickModal')) closePick(); });

/* 解析收藏的真实播放地址；quiet=true 时是预取在后台跑，不打扰界面 */
async function resolveFavorite(f, quiet) {
  const key = f.id;
  const hit = favResolved.get(key);
  if (hit && Date.now() - hit.at < 8 * 60000) { tracks.set(hit.res.token, hit.res); return hit.res; }
  const running = favInflight.get(key);
  if (running) { if (!quiet) toast(`正在解析《${f.song_name}》…`); return running; }   // 预取正在解析，别重复发请求
  if (!quiet) toast(`正在解析《${f.song_name}》…`);
  const p = (async () => {
    const res = await fetch(`/api/favorites/${f.id}/resolve`, { method: 'POST' })
      .then(r => r.json()).catch(() => ({ error: '网络错误' }));
    if (res.error) { if (!quiet) toast(res.error); return null; }
    tracks.set(res.token, res);
    favResolved.set(key, { res, at: Date.now() });
    qDead.delete(res.token);
    return res;
  })();
  favInflight.set(key, p);
  try { return await p; } finally { favInflight.delete(key); }
}

async function playFavIndex(i) {
  if (i < 0 || i >= favQueue.length) return;
  favIndex = i;
  const f = favs.find(x => x.id === favQueue[i]);
  if (!f) return;
  playSource = 'fav';
  const t = await resolveFavorite(f);
  if (t) play(t.token, 'fav');
}

function shuffle(arr) {
  const a = arr.slice();
  for (let i = a.length - 1; i > 0; i--) {
    const j = Math.floor(Math.random() * (i + 1));
    [a[i], a[j]] = [a[j], a[i]];
  }
  return a;
}

$('#favPlayAll').onclick = () => {
  const rows = visibleFavs();
  if (!rows.length) { toast(favs.length ? '这个文件夹是空的' : '收藏夹是空的'); return; }
  favQueue = rows.map(f => f.id);
  playFavIndex(0);
};
$('#favShuffle').onclick = () => {
  const rows = visibleFavs();
  if (!rows.length) { toast(favs.length ? '这个文件夹是空的' : '收藏夹是空的'); return; }
  favQueue = shuffle(rows.map(f => f.id));
  playFavIndex(0);
};
$('#favClose').onclick = () => openPanel('#favDrawer');

/* 收藏视图：竖向列表（默认）/ 两列网格，切换后记住 */
const FAV_VIEW_KEY = 'miui_favview';
const ICON_VIEW_LIST = '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M5 7h14M5 12h14M5 17h14"/></svg>';
const ICON_VIEW_GRID = '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"><rect x="4" y="4" width="7" height="7" rx="2"/><rect x="13" y="4" width="7" height="7" rx="2"/><rect x="4" y="13" width="7" height="7" rx="2"/><rect x="13" y="13" width="7" height="7" rx="2"/></svg>';

function applyFavView(v, persist) {
  const grid = v === 'grid';
  $('#favDrawer').classList.toggle('grid', grid);
  const btn = $('#favView');
  if (btn) {
    btn.innerHTML = grid ? ICON_VIEW_LIST : ICON_VIEW_GRID;
    btn.title = grid ? '切换成竖向列表' : '切换成网格';
  }
  if (persist) { try { localStorage.setItem(FAV_VIEW_KEY, grid ? 'grid' : 'list'); } catch (e) { /* ignore */ } }
}

$('#favView').onclick = () => {
  applyFavView($('#favDrawer').classList.contains('grid') ? 'list' : 'grid', true);
};
try { applyFavView(localStorage.getItem(FAV_VIEW_KEY) === 'grid' ? 'grid' : 'list', false); }
catch (e) { applyFavView('list', false); }

/* 收藏分享：导出成一条自带数据的链接，换设备粘贴即可恢复 */
let shareMode = 'export';

function openShareBox(mode) {
  shareMode = mode;
  const ta = $('#shareText');
  const ok = $('#shareOk');
  if (mode === 'export') {
    $('#shareTitle').textContent = '收藏分享链接';
    $('#shareHint').textContent = '复制下面这条链接，在另一台设备（或重装后）的收藏面板点「导入」粘贴，就能把收藏和文件夹一起搬过去。';
    ta.readOnly = true;
    ta.value = '生成中…';
    ok.textContent = '复制链接';
    ok.disabled = true;
    $('#shareModal').hidden = false;
    $('#shareModal').classList.add('show');
    fetch('/api/favorites/share').then(r => r.json()).then(res => {
      if (res.error) { ta.value = res.error; return; }
      ta.value = res.link;
      ok.disabled = false;
      $('#shareHint').textContent = `共 ${res.count} 首 / ${res.folders} 个文件夹 · 链接约 ${res.chars} 个字符。复制后到另一台设备粘贴导入即可。`;
    }).catch(() => { ta.value = '生成失败，请重试'; });
  } else {
    $('#shareTitle').textContent = '导入收藏';
    $('#shareHint').textContent = '把另一台设备导出的链接整条粘进来，点「导入」。已经在收藏里的歌会自动跳过。';
    ta.readOnly = false;
    ta.value = '';
    ok.textContent = '导入';
    ok.disabled = false;
    $('#shareModal').hidden = false;
    $('#shareModal').classList.add('show');
    setTimeout(() => ta.focus(), 60);
  }
}

function closeShareBox() {
  $('#shareModal').classList.remove('show');
  $('#shareModal').hidden = true;
}

$('#favShare').onclick = () => openShareBox('export');
$('#favImport').onclick = () => openShareBox('import');
$('#shareCancel').onclick = closeShareBox;
$('#shareModal').onclick = (e) => { if (e.target.id === 'shareModal') closeShareBox(); };

$('#shareOk').onclick = async () => {
  const ta = $('#shareText');
  const ok = $('#shareOk');
  if (shareMode === 'export') {
    const txt = ta.value || '';
    let copied = false;
    try {
      ta.removeAttribute('readonly');
      ta.select();
      ta.setSelectionRange(0, txt.length);
      copied = document.execCommand('copy');
      ta.setAttribute('readonly', 'readonly');
    } catch (e) { /* ignore */ }
    if (!copied) { toast('已全选，按 Ctrl+C 复制'); return; }
    toast('链接已复制，去另一台设备粘贴导入吧');
    return;
  }

  const link = (ta.value || '').trim();
  if (!link) { toast('先粘贴一条分享链接'); return; }
  if (ok.dataset.busy === '1') return;
  ok.dataset.busy = '1';
  ok.disabled = true;
  try {
    const res = await fetch('/api/favorites/import', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ link })
    }).then(r => r.json());
    if (res.error) { toast(res.error); return; }
    await loadFavorites();
    closeShareBox();
    toast(res.added
      ? `导入完成：新增 ${res.added} 首${res.skipped ? `，跳过 ${res.skipped} 首重复` : ''}`
      : '这些歌都已经在收藏里了');
  } catch {
    toast('导入失败，检查一下链接是否完整');
  } finally {
    ok.disabled = false;
    delete ok.dataset.busy;
  }
};

$('#railFav').onclick = (e) => {
  ['#dlDrawer', '#plDrawer', '#lyricsPanel'].forEach(s => $(s).classList.remove('open'));
  openPanel('#favDrawer', e);
};

/* 收藏内搜索：边打边筛，回车直接播第一首 */
(function bindFavSearch() {
  const box = $('#favSearch');
  const clr = $('#favSearchClear');
  if (!box) return;
  const sync = () => {
    favQuery = box.value;
    if (clr) clr.hidden = !box.value;
    renderFavList();
  };
  box.addEventListener('input', sync);
  box.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      e.stopPropagation();
      box.value = ''; sync(); box.blur();
    } else if (e.key === 'Enter') {
      e.preventDefault();
      const rows = visibleFavs();
      if (!rows.length) { toast('没有匹配的收藏'); return; }
      favQueue = rows.map(f => f.id);
      playFavIndex(0);
    }
  });
  if (clr) clr.onclick = () => { box.value = ''; sync(); box.focus(); };
})();

/* ------------------------------------------------------------------ */
/* imported playlists (网易云 / QQ音乐)                                 */
/* ------------------------------------------------------------------ */
let pls = [];            // 已导入的歌单元数据
let plCurrent = null;    // 当前打开的歌单（含 tracks）
let plQueue = [];        // 当前歌单的播放顺序（track 下标）
let plPos = -1;          // 在当前顺序里的位置

const ICON_LIST = `<svg viewBox="0 0 24 24" width="17" height="17"><path d="M4 7h11M4 12h11M4 17h7" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"/><circle cx="18" cy="14" r="2.4" fill="none" stroke="currentColor" stroke-width="1.8"/><path d="M20.4 14V7l-3.2 1" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>`;

async function loadPlaylists() {
  try {
    const data = await fetch('/api/playlists').then(r => r.json());
    pls = Array.isArray(data) ? data : [];
  } catch { pls = []; }
  $('#plCount').textContent = pls.length;
  const badge = $('#railPlCount');
  if (badge) badge.textContent = pls.length;
  renderPlList();
}

function renderPlList() {
  const list = $('#plList');
  list.innerHTML = '';
  if (!pls.length) {
    list.innerHTML = '<li class="fav-empty">还没有导入歌单。<br>把网易云或 QQ 音乐歌单的分享链接粘到上面，点「导入」，整张歌单就会搬到这儿，可以直接顺序或随机播放。</li>';
    return;
  }
  pls.forEach((p) => {
    const li = document.createElement('li');
    li.className = 'dl-item fav-item';
    li.innerHTML = `
      <div class="fav-row">
        <div class="fav-cover">${p.cover ? `<img src="${esc(p.cover)}" loading="lazy" onerror="this.remove()">` : '♪'}</div>
        <div class="fav-meta">
          <div class="dl-name">${esc(p.name)}</div>
          <div class="fav-sub">${p.platform === 'qq' ? 'QQ音乐' : '网易云'} · ${p.count} 首</div>
        </div>
        <button class="fav-play" title="打开">${ICON_PLAY}</button>
        <button class="fav-del" title="删除">✕</button>
      </div>`;
    li.querySelector('.fav-cover').onclick = () => openPlaylist(p.id);
    li.querySelector('.dl-name').onclick = () => openPlaylist(p.id);
    li.querySelector('.fav-play').onclick = (e) => { e.stopPropagation(); openPlaylist(p.id); };
    li.querySelector('.fav-del').onclick = async (e) => {
      e.stopPropagation();
      await fetch(`/api/playlists/${p.id}`, { method: 'DELETE' });
      if (plCurrent && plCurrent.id === p.id) { plCurrent = null; plQueue = []; plPos = -1; }
      await loadPlaylists();
      toast('已删除歌单');
    };
    list.appendChild(li);
  });
}

async function importPlaylist() {
  const input = $('#plUrl');
  const url = (input.value || '').trim();
  if (!url) { toast('先粘贴歌单链接'); input.focus(); return; }
  const btn = $('#plImportBtn');
  btn.disabled = true; btn.textContent = '导入中…';
  try {
    const res = await fetch('/api/playlists/import', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ url })
    }).then(r => r.json());
    if (res.error) { toast(res.error); return; }
    input.value = '';
    await loadPlaylists();
    toast(`已导入《${res.playlist.name}》·${res.playlist.count} 首`);
    openPlaylist(res.playlist.id);
  } catch { toast('导入失败，请检查网络或链接'); }
  finally { btn.disabled = false; btn.textContent = '导入'; }
}

function fmtMs(ms) {
  if (!ms) return '—';
  const s = Math.floor(ms / 1000);
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
}

async function openPlaylist(id) {
  const pl = await fetch(`/api/playlists/${id}`).then(r => r.json()).catch(() => ({ error: '网络错误' }));
  if (!pl || pl.error) { toast((pl && pl.error) || '打不开这个歌单'); return; }
  plCurrent = pl;
  plQueue = pl.tracks.map((_, i) => i);
  plPos = -1;
  ['#dlDrawer', '#favDrawer', '#plDrawer', '#lyricsPanel'].forEach(s => $(s)?.classList.remove('open'));
  showScrim(false);
  syncRailMenu();

  tracks.clear(); queue = [];
  $('#results').innerHTML = '';
  $('#placeholder').hidden = true;
  $('#resultsHead').hidden = false;

  pl.tracks.forEach((tr, i) => addPlRow(tr, i, pl));
  $('#results').scrollTop = 0;
  setView('search');          // 关键：切到列表视图，否则列表被主页盖住
  toast(`已打开《${pl.name}》·${pl.count} 首，点 ▷ 或双击任意一首播放`);
}

function addPlRow(tr, i, pl) {
  const li = document.createElement('li');
  li.className = 'row';
  li.dataset.pl = String(i);
  li.innerHTML = `
    <div class="r-cover">
      <span class="ph">♪</span>
      <span class="eq"><i></i><i></i><i></i></span>
    </div>
    <div class="r-title">
      <div class="name">${esc(tr.song_name)}</div>
      <div class="artist">${esc(tr.singers)}</div>
    </div>
    <div class="r-album">${esc(nz(tr.album))}</div>
    <div class="r-dur">${fmtMs(tr.duration)}</div>
    <div class="r-size">—</div>
    <div class="r-src"><span class="tag">${pl.platform === 'qq' ? 'QQ' : '163'}</span></div>
    <div class="r-act">
      <button class="a-play" title="播放">${ICON_PLAY}</button>
    </div>`;
  li.querySelector('.a-play').onclick = (e) => { e.stopPropagation(); playPlIndex(i); };
  const plArt = li.querySelector('.artist');
  if (plArt && String(tr.singers || '').trim()) {
    plArt.onclick = (e) => { e.stopPropagation(); searchArtist(tr.singers); };
    plArt.ondblclick = (e) => e.stopPropagation();
  }
  li.ondblclick = () => playPlIndex(i);
  $('#results').appendChild(li);
}

/* 解析歌单里某一首的真实地址，成功就缓存，预取和播放共用 */
async function resolvePlTrack(i, quiet) {
  if (!plCurrent) return null;
  const key = `${plCurrent.id}:${i}`;
  const hit = plResolved.get(key);
  if (hit && Date.now() - hit.at < 8 * 60000) { tracks.set(hit.res.token, hit.res); return hit.res; }
  const running = plInflight.get(key);
  if (running) {
    const tr0 = plCurrent.tracks[i];
    if (!quiet && tr0) toast(`正在解析《${tr0.song_name}》…`);
    return running;
  }
  const tr = plCurrent.tracks[i];
  if (!tr) return null;
  if (!quiet) toast(`正在解析《${tr.song_name}》…`);
  const p = (async () => {
    const res = await fetch(`/api/playlists/${plCurrent.id}/tracks/${i}/resolve`, { method: 'POST' })
      .then(r => r.json()).catch(() => ({ error: '网络错误' }));
    if (res.error) { if (!quiet) toast(res.error); return null; }
    tracks.set(res.token, res);
    plResolved.set(key, { res, at: Date.now() });
    qDead.delete(res.token);
    return res;
  })();
  plInflight.set(key, p);
  try { return await p; } finally { plInflight.delete(key); }
}

async function playPlIndex(i) {
  if (!plCurrent) return;
  const tr = plCurrent.tracks[i];
  if (!tr) return;
  plPos = plQueue.indexOf(i);
  if (plPos < 0) { plQueue = [i]; plPos = 0; }
  playSource = 'pl';
  const row = document.querySelector(`.row[data-pl="${i}"]`);
  document.querySelectorAll('.row.playing').forEach(r => { if (r !== row) r.classList.remove('playing'); });
  if (row) row.classList.add('playing');
  const res = await resolvePlTrack(i);
  if (!res) {
    if (row) row.classList.remove('playing');
    // 解析不出来（源挂了）：往后跳一首，最多连跳 3 次
    if (skipCount < 3 && plQueue.length > 1) {
      skipCount++;
      const n = plPos + 1;
      toast('这首解析失败，自动跳下一首');
      if (n < plQueue.length) setTimeout(() => playPlIndex(plQueue[n]), 400);
    }
    return;
  }
  play(res.token, 'pl');
  if (row) row.classList.add('playing');
}

$('#plImportBtn').onclick = importPlaylist;
$('#plUrl').addEventListener('keydown', (e) => { if (e.key === 'Enter') importPlaylist(); });
$('#plClose').onclick = () => openPanel('#plDrawer');
$('#plPlayAll').onclick = () => {
  if (!plCurrent) { toast('先在列表里打开一张歌单'); return; }
  plQueue = plCurrent.tracks.map((_, i) => i);
  playPlIndex(plQueue[0]);
};
$('#plShuffle').onclick = () => {
  if (!plCurrent) { toast('先在列表里打开一张歌单'); return; }
  plQueue = shuffle(plCurrent.tracks.map((_, i) => i));
  playPlIndex(plQueue[0]);
};

$('#railPl').onclick = (e) => {
  ['#dlDrawer', '#favDrawer', '#lyricsPanel'].forEach(s => $(s).classList.remove('open'));
  openPanel('#plDrawer', e);
};

/* ------------------------------------------------------------------ */
/* 无边框标题栏 · 窗口控制                                             */
/* ------------------------------------------------------------------ */
const pvApi = () => (window.pywebview && window.pywebview.api) || null;

$('#minBtn').onclick = () => { const a = pvApi(); if (a && a.minimize) a.minimize(); };
$('#maxBtn').onclick = async () => {
  const a = pvApi();
  if (!a || !a.maximize) return;
  const zoomed = await a.maximize();
  $('#maxBtn').textContent = zoomed ? '❐' : '☐';
};

/* 关闭：先弹确认，确认后才真正退出（防止误点 ✕ 把播放中的歌关掉） */
function openQuit() {
  const m = $('#quitModal');
  if (!m) return;
  m.hidden = false;
  requestAnimationFrame(() => m.classList.add('show'));
}
function closeQuit() {
  const m = $('#quitModal');
  if (!m) return;
  m.classList.remove('show');
  setTimeout(() => { m.hidden = true; }, 180);
}
$('#closeBtn').onclick = () => openQuit();
$('#quitMin').onclick = () => {
  closeQuit();
  const a = pvApi();
  if (a && a.minimize) a.minimize();
  toast('已缩小到任务栏，音乐继续播放');
};
$('#quitCancel').onclick = () => closeQuit();
$('#quitOk').onclick = () => {
  const a = pvApi();
  if (a && a.close) a.close();
};
$('#quitModal').addEventListener('click', (e) => {
  if (e.target === $('#quitModal')) closeQuit();
});
document.addEventListener('keydown', (e) => {
  if (e.key !== 'Escape') return;
  const pop = $('#themePop');
  if (pop && !pop.hidden) { pop.hidden = true; const b = $('#setBtn'); if (b) b.classList.remove('on'); return; }
  if (!$('#sourceModal').hidden) { closeSource(); return; }
  if (!$('#pickModal').hidden) { closePick(); return; }
  if (!$('#inputModal').hidden) { closeInput(); return; }
  if (!$('#quitModal').hidden) { closeQuit(); return; }
  if ($('#railMenu').classList.contains('open')) { closeRailMenu(); return; }
  if (anyPanelOpen()) { closeAllPanels(); return; }
  if (document.body.classList.contains('search-open')) {
    document.body.classList.remove('search-open');
    $('#railSearch').classList.remove('on');
  }
});
document.querySelector('.titlebar').addEventListener('dblclick', (e) => {
  if (e.target.closest('button')) return;
  $('#maxBtn').click();
});

/* ------------------------------------------------------------------ */
/* 主题配色（自由编辑，写 localStorage）                                */
/* ------------------------------------------------------------------ */
const THEME_PRESETS = [
  { a: '#F2709C', b: '#FFB067' },   // 樱粉
  { a: '#3F8AE0', b: '#6FD3E6' },   // 海盐
  { a: '#2FB59A', b: '#8FE3B0' },   // 薄荷
  { a: '#F0773F', b: '#FFC861' },   // 落日
  { a: '#9A6CF0', b: '#D98BE0' },   // 紫罗兰
  { a: '#4B6CD6', b: '#7EA0F5' },   // 墨蓝
  { a: '#7FCFE0', b: '#E8F7FC' },   // 冰川玻璃
];
const DEFAULT_THEME = { a: '#F2709C', b: '#FFB067' };

function hexToRgb(hex) {
  let h = String(hex || '').replace('#', '');
  if (h.length === 3) h = h.split('').map(c => c + c).join('');
  if (h.length !== 6) return [242, 112, 156];
  return [parseInt(h.slice(0, 2), 16), parseInt(h.slice(2, 4), 16), parseInt(h.slice(4, 6), 16)];
}

function applyTheme(a, b, persist = true) {
  const r = document.documentElement.style;
  r.setProperty('--accent', a);
  r.setProperty('--accent2', b);
  r.setProperty('--coral', a);
  r.setProperty('--amber', b);
  r.setProperty('--accent-rgb', hexToRgb(a).join(','));
  r.setProperty('--accent2-rgb', hexToRgb(b).join(','));
  $('#tpA').value = a;
  $('#tpB').value = b;
  document.querySelectorAll('.tp-swatch').forEach(el => {
    el.classList.toggle('on', el.dataset.a === a && el.dataset.b === b);
  });
  if (persist) localStorage.setItem('miui_theme', JSON.stringify({ a, b }));
}

function loadTheme() {
  let t = null;
  try { t = JSON.parse(localStorage.getItem('miui_theme') || 'null'); } catch { t = null; }
  applyTheme((t && t.a) || DEFAULT_THEME.a, (t && t.b) || DEFAULT_THEME.b, false);
}

(function buildSwatches() {
  const box = $('#tpSwatches');
  THEME_PRESETS.forEach(p => {
    const el = document.createElement('div');
    el.className = 'tp-swatch';
    el.dataset.a = p.a; el.dataset.b = p.b;
    el.title = p.a + ' / ' + p.b;
    el.style.background = 'linear-gradient(158deg,rgba(255,255,255,.66) 4%,rgba(255,255,255,.10) 42%,rgba(255,255,255,0) 68%),linear-gradient(135deg,' + p.b + ',' + p.a + ')';
    el.onclick = () => applyTheme(p.a, p.b);
    box.appendChild(el);
  });
})();

/* 设置入口：控制栏右侧的小齿轮（1.2.12 起从左上角 logo 挪下来） */
function toggleSettings(force) {
  const pop = $('#themePop');
  if (!pop) return;
  pop.hidden = typeof force === 'boolean' ? !force : !pop.hidden;
  const b = $('#setBtn');
  if (b) b.classList.toggle('on', !pop.hidden);
}
const $setBtn = $('#setBtn');
if ($setBtn) {
  $setBtn.onclick = (e) => {
    e.stopPropagation();
    toggleSettings();
  };
}
document.addEventListener('click', (e) => {
  const pop = $('#themePop');
  if (!pop || pop.hidden) return;
  if (e.target.closest('#themePop') || e.target.closest('#setBtn')) return;
  pop.hidden = true;
  const b = $('#setBtn');
  if (b) b.classList.remove('on');
});
$('#tpA').oninput = (e) => applyTheme(e.target.value, $('#tpB').value);
$('#tpB').oninput = (e) => applyTheme($('#tpA').value, e.target.value);
/* 音源：版本显示 / 体检 / 一键更新 */
async function loadSrcVersion() {
  const box = $('#srcVer');
  if (!box) return;
  try {
    const v = await fetch('/api/sources/version').then(r => r.json());
    box.textContent = `musicdl ${v.version}`;
    if (v.patched) $('#srcNote').textContent = `已热更新到 ${v.version}（内置 ${v.builtin}），点右边「还原内置」可回退。`;
    box.title = v.patched ? `内置版本 ${v.builtin}，当前用 ${v.patch_dir} 里的新版` : '当前使用 exe 内置的 musicdl';
    const btn = $('#srcUpdate');
    if (btn) {
      btn.dataset.version = v.version;
      btn.dataset.mode = v.patched ? 'reset' : '';
      btn.textContent = v.patched ? '还原内置' : '检查更新';
    }
  } catch { box.textContent = 'musicdl —'; }
}

function renderSrcHealth(list) {
  const box = $('#srcHealth');
  if (!box) return;
  box.innerHTML = '';
  list.forEach(s => {
    const row = document.createElement('div');
    row.className = 'tp-src-item ' + (s.ok ? 'ok' : 'bad');
    const ms = s.ms ? `${(s.ms / 1000).toFixed(1)}s` : '';
    row.innerHTML = `<i></i><span>${esc(s.label)}</span><em>${s.ok ? `${s.count} 条 · ${ms}` : (s.error ? esc(s.error) : '没有结果')}</em>`;
    box.appendChild(row);
  });
}

$('#srcProbe').onclick = async () => {
  const btn = $('#srcProbe');
  if (btn.dataset.busy === '1') return;
  btn.dataset.busy = '1';
  btn.disabled = true;
  btn.textContent = '体检中…';
  $('#srcHealth').innerHTML = '<div class="tp-src-item"><i></i><span>正在拿「晴天」试四个音源，最多 20 秒…</span></div>';
  try {
    const res = await fetch('/api/sources/probe', { method: 'POST' }).then(r => r.json());
    if (res.error) { toast(res.error); return; }
    renderSrcHealth(res.sources || []);
    const bad = (res.sources || []).filter(s => !s.ok);
    toast(bad.length ? `${bad.length} 个音源暂时没结果：${bad.map(s => s.label).join('、')}` : '四个音源都能出结果');
  } catch {
    toast('体检失败，请重试');
  } finally {
    btn.disabled = false;
    btn.textContent = '体检';
    delete btn.dataset.busy;
  }
};

$('#srcUpdate').onclick = async () => {
  const btn = $('#srcUpdate');
  if (btn.dataset.busy === '1') return;

  // 已经热更新过：这个按钮变成「还原内置」
  if (btn.dataset.mode === 'reset') {
    try {
      await fetch('/api/sources/update', { method: 'DELETE' });
      toast('已还原成内置音源，重启 M-IUI 生效');
      btn.dataset.mode = '';
      btn.textContent = '检查更新';
      loadSrcVersion();
    } catch { toast('还原失败，请重试'); }
    return;
  }

  btn.dataset.busy = '1';
  btn.disabled = true;
  btn.textContent = '检查中…';
  try {
    const res = await fetch('/api/sources/update', { method: 'POST' }).then(r => r.json());
    if (res.error) { toast(res.error); return; }
    if (!res.updated) {
      toast(`已经是最新的 ${res.latest}`);
      $('#srcNote').textContent = `当前 ${res.latest} 已是 PyPI 最新。如果哪天某个平台改版导致搜不到，找我重新打包一次就行。`;
      return;
    }
    toast(`音源已更新到 ${res.to}，重启 M-IUI 生效`);
    $('#srcNote').textContent = `已把 musicdl ${res.to} 下载到本地，重启 M-IUI 后生效。想回退就点上面的「还原内置」。`;
    btn.textContent = '还原内置';
    btn.dataset.mode = 'reset';
    loadSrcVersion();
  } catch {
    toast('检查更新失败，检查一下网络');
  } finally {
    btn.disabled = false;
    delete btn.dataset.busy;
    if (btn.dataset.mode !== 'reset') btn.textContent = '检查更新';
  }
};

loadSrcVersion();

/* 材质：玻璃 / 毛玻璃；按键：玻璃 / 纯色 */
const GLASS_MODE_KEY = 'miui_glass_mode';
const BTN_STYLE_KEY = 'miui_btn_style';
const BTN_GLOW_KEY = 'miui_btn_glow';

function applyGlassMode(mode, persist) {
  const m = mode === 'clear' ? 'clear' : 'frost';
  document.body.classList.toggle('glass-clear', m === 'clear');
  document.querySelectorAll('#glassMode button').forEach((b) => {
    b.classList.toggle('on', b.dataset.glass === m);
  });
  const note = $('#glassNote');
  if (note) {
    note.textContent = m === 'clear'
      ? '玻璃：透出壁纸原样，只留一层清透薄片和边缘高光。'
      : '毛玻璃：磨砂虚化，背景柔成一片，字更清楚。';
  }
  if (persist) { try { localStorage.setItem(GLASS_MODE_KEY, m); } catch (e) { /* ignore */ } }
}

function applyBtnStyle(style, persist) {
  // 按键统一走"透明玻璃"，不再提供实心纯色
  const s = 'clear';
  document.body.classList.add('btn-clear');
  document.body.classList.remove('btn-solid');
  const row = $('#btnGlowRow');
  if (row) row.hidden = false;
  if (persist) { try { localStorage.setItem(BTN_STYLE_KEY, s); } catch (e) { /* ignore */ } }
}

// 按键的字和图标恒为黑/白（跟着壁纸明暗自动切），这里只调"光边"的颜色
function applyBtnGlow(color, persist) {
  const c = /^#[0-9a-f]{6}$/i.test(String(color || '')) ? color : '#ffffff';
  document.documentElement.style.setProperty('--btn-glow', c);
  const inp = $('#btnGlow');
  if (inp && inp.value.toLowerCase() !== c.toLowerCase()) inp.value = c;
  if (persist) { try { localStorage.setItem(BTN_GLOW_KEY, c); } catch (e) { /* ignore */ } }
}

function loadLookExtras() {
  let mode = 'frost';
  let glow = '#ffffff';
  try {
    const m = localStorage.getItem(GLASS_MODE_KEY);
    if (m === 'clear' || m === 'frost') mode = m;
    const c = localStorage.getItem(BTN_GLOW_KEY);
    if (c) glow = c;
  } catch (e) { /* ignore */ }
  applyGlassMode(mode, false);
  applyBtnStyle('clear', false);
  applyBtnGlow(glow, false);
}

/* 窗口背板：统一成「Acrylic 真模糊 + 深色底纱 + 玻璃扭曲」，页面上不再提供背板选项 */
let glassAlphaPct = 30;

function pushGlassBackdrop(alpha) {
  const api = (typeof pvApi === 'function') ? pvApi() : null;
  if (api && api.set_glass) {
    try { api.set_glass('acrylic', alpha); } catch (e) { /* ignore */ }
  }
  fetch('/api/glass', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ alpha }),
  }).catch(() => {});
}
// 外壳就绪后再下发一次（页面可能比 pywebview.api 先跑起来）
if (!window.__glassMatHooked) {
  window.__glassMatHooked = true;
  const push = () => {
    try { pushGlassBackdrop(Math.max(1, Math.round(glassAlphaPct * 2.55))); } catch (e) { /* ignore */ }
  };
  window.addEventListener('pywebviewready', push);
  setTimeout(push, 1200);
}

$('#themePop').addEventListener('click', (e) => {
  const g = e.target.closest('#glassMode button');
  if (g) { applyGlassMode(g.dataset.glass, true); return; }
});
document.addEventListener('input', (e) => {
  if (e.target && e.target.id === 'btnGlow') applyBtnGlow(e.target.value, true);
});
loadLookExtras();


$('#tpReset').onclick = () => {
  applyTheme(DEFAULT_THEME.a, DEFAULT_THEME.b);
  applySub('');
  try { localStorage.removeItem('miui_sub'); } catch (e) { /* ignore */ }
  const inp = $('#tpSubtitle'); if (inp) inp.value = '';
  applyGlassMode('frost', true);
  applyBtnStyle('clear', true);
  applyBtnGlow('#ffffff', true);
};

/* 字体粗细：用文字描边统一加粗，滑块 0~100 映射 0~0.8px */
const FW_KEY = 'miui_fw';
function applyWeight(v, persist) {
  v = Math.max(0, Math.min(100, Number(v) || 0));
  const px = (v / 100 * 0.8);
  document.documentElement.style.setProperty('--fw-stroke', px.toFixed(2) + 'px');
  const lab = $('#tpWeightVal');
  if (lab) {
    lab.textContent = v <= 10 ? '细' : v <= 40 ? '标准' : v <= 70 ? '偏粗' : '很粗';
  }
  const sl = $('#tpWeight');
  if (sl && Number(sl.value) !== v) sl.value = String(v);
  if (persist) { try { localStorage.setItem(FW_KEY, String(Math.round(v))); } catch (e) { /* ignore */ } }
}
document.addEventListener('input', (e) => {
  if (e.target && e.target.id === 'tpWeight') applyWeight(Number(e.target.value), true);
});
try {
  const w = localStorage.getItem(FW_KEY);
  applyWeight(w === null ? 35 : Number(w), false);
} catch (e) { applyWeight(35, false); }

/* 左侧副标题：可在「设置」里自己改 */
const SUB_KEY = 'miui_sub';
const SUB_DEFAULT = 'M-IUI · powered by musicdl';
function renderSub(v) {
  const el = $('#brandSub');
  if (el) el.textContent = (v || '').trim() || SUB_DEFAULT;
}
function applySub(v) { renderSub(v); }
try {
  const s = localStorage.getItem(SUB_KEY);
  if (s !== null && s !== '') {
    renderSub(s);
    const inp = $('#tpSubtitle'); if (inp) inp.value = s;
  }
} catch (e) { /* ignore */ }
document.addEventListener('input', (e) => {
  if (!e.target || e.target.id !== 'tpSubtitle') return;
  const v = e.target.value;
  renderSub(v);
  try {
    if (v.trim()) localStorage.setItem(SUB_KEY, v); else localStorage.removeItem(SUB_KEY);
  } catch (err) { /* ignore */ }
});

/* 窗口透明度：0=几乎全黑（看得清楚）  100=几乎全透（后面什么都看到）
   它控制的是深色底纱有多厚：page 底纱与系统 Acrylic 染色共用同一个值。 */
const TP_KEY = 'miui_tp';
function loadTp() {
  let saved = 70;                       // 默认 70% 透明 = 30% 深色底纱
  try {
    const v = localStorage.getItem(TP_KEY);
    if (v !== null && v !== '') saved = Number(v);
  } catch (e) { saved = 70; }
  try {
    const q = new URLSearchParams(location.search).get('tp');
    if (q !== null && q !== '') saved = Number(q);
  } catch (e) { /* ignore */ }
  if (!Number.isFinite(saved)) saved = 70;
  applyTp(saved, false);
  const s = $('#tpTp');
  if (s) s.value = String(Math.round(saved));
}
function applyTp(v, persist) {
  v = Math.max(0, Math.min(100, v));
  const veil = (100 - v) / 100 * 0.92;   // 页面深色底纱的厚度（0 ~ 0.92）
  // 100% = 真的全透：一点底纱都不上，后面开什么就看什么
  glassAlphaPct = v;
  document.documentElement.style.setProperty('--glass', String(veil));
  // 文字暗光边：底纱越薄越强（压在白色窗口上也能读），底纱一厚就归零
  const halo = Math.max(0, Math.min(1, (0.56 - veil) / 0.50));
  document.documentElement.style.setProperty('--halo', String(halo.toFixed(3)));
  // 底纱改画在 #winVeil 上（普通元素，圆角 + clip-path 才真的生效）。
  // body 自己必须保持透明，否则它的底色会被提升到 canvas 上画成方块，
  // 四个圆角外面就会露一圈浅色楔形。
  const _veilEl = document.getElementById('winVeil');
  if (_veilEl) _veilEl.style.backgroundColor = `rgba(11,10,15,${veil})`;
  else document.body.style.backgroundColor = `rgba(11,10,15,${veil})`;
  const lab = $('#tpTpVal');
  if (lab) lab.textContent = Math.round(v) + '%';
  if (persist) {
    try { localStorage.setItem(TP_KEY, String(Math.round(v))); } catch (e) { /* ignore */ }
  }
  // 系统那层只负责"模糊"，染色压到很薄（越透越薄），不在背后再加一层灰。
  pushGlassBackdrop(Math.max(8, Math.round(8 + veil * 40)));
  try { detectBgTone(''); } catch (e) { /* ignore */ }
  refreshTone();
}

/* 背后画面是白的还是黑的：透得越厉害越要看这个，
   亮画面配深字、暗画面配浅字，保证任何时候都读得清（只用黑白灰）。 */
let toneTimer = null;
let toneBusy = false;
async function refreshTone() {
  const veil = parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--glass')) || 0;
  if (veil >= 0.45) {           // 底纱够厚，背后亮不亮都压得住，维持浅字
    document.body.classList.remove('bg-bright');
    return;
  }
  if (toneBusy) return;
  toneBusy = true;
  try {
    const r = await fetch('/api/tone', { cache: 'no-store' }).then((x) => x.json());
    if (r && r.ok && typeof r.luma === 'number') {
      // 带回差：亮过 0.55 换深字，暗到 0.42 以下才换回浅字，避免在临界值上来回闪
      const on = document.body.classList.contains('bg-bright');
      if (!on && r.luma > 0.55) document.body.classList.add('bg-bright');
      else if (on && r.luma < 0.42) document.body.classList.remove('bg-bright');
    }
  } catch (e) { /* 采不到就维持现状 */ }
  toneBusy = false;
}
if (!toneTimer) toneTimer = setInterval(refreshTone, 4000);
// 事件委托，避免控件因时序问题没绑上
document.addEventListener('input', (e) => {
  if (e.target && e.target.id === 'tpTp') applyTp(Number(e.target.value), true);
});

/* ------------------------------------------------------------------ */
/* 自定义背景：本地图 + 毛玻璃模糊 + 底色浓度                            */
/* ------------------------------------------------------------------ */
const BG_KEY = 'miui_bg';
const bgState = { url: '', blur: 18, alpha: 100, blurOn: true };

function saveBg() {
  try { localStorage.setItem(BG_KEY, JSON.stringify(bgState)); } catch (e) { /* ignore */ }
}
/* 按壁纸亮度决定字用深色还是浅色：中间那片（歌词所在）权重更高 */
let bgToneUrl = null;
function detectBgTone(url) {
  // 窗口底色已经统一改成深色玻璃：不论壁纸/自定义背景多亮，
  // 字都走浅色（中性灰白），否则深底上黑字直接糊掉。
  document.body.classList.add('bg-dark');
  return;
}

function applyBg() {
  const el = $('#bgLayer');
  if (!el) return;
  const has = !!bgState.url;
  document.body.dataset.bg = has ? 'bg' : 'none';
  el.style.setProperty('--bg-src', has ? `url("${bgState.url}")` : 'none');
  // 液态玻璃要做"折射副本"：把壁纸同时挂到 :root，玻璃片可以拿它当背景再放大一层
  document.documentElement.style.setProperty('--bg-src', has ? `url("${bgState.url}")` : 'none');
  el.style.setProperty('--bg-blur', (bgState.blurOn ? bgState.blur : 0) + 'px');
  el.style.setProperty('--bg-alpha', String(bgState.alpha / 100));
  const b = $('#bgBlur'); if (b) b.checked = bgState.blurOn;
  const r1 = $('#tpBlur'); if (r1) r1.value = String(bgState.blur);
  const l1 = $('#tpBlurVal'); if (l1) l1.textContent = bgState.blur + 'px';
  const r2 = $('#tpBgAlpha'); if (r2) r2.value = String(bgState.alpha);
  const l2 = $('#tpBgAlphaVal'); if (l2) l2.textContent = bgState.alpha + '%';
  detectBgTone(has ? bgState.url : '');
}
async function initBg() {
  try {
    const s = JSON.parse(localStorage.getItem(BG_KEY) || '{}');
    if (typeof s.blur === 'number') bgState.blur = s.blur;
    if (typeof s.alpha === 'number') bgState.alpha = s.alpha;
    if (typeof s.blurOn === 'boolean') bgState.blurOn = s.blurOn;
  } catch (e) { /* ignore */ }
  try {
    const info = await fetch('/api/background?info=1').then(r => r.json());
    bgState.url = info && info.exists ? '/api/background?v=' + (info.mtime || Date.now()) : '';
  } catch (e) { bgState.url = ''; }
  applyBg();
}
document.addEventListener('change', (e) => {
  if (e.target && e.target.id === 'bgBlur') { bgState.blurOn = e.target.checked; saveBg(); applyBg(); }
});
document.addEventListener('input', (e) => {
  if (!e.target) return;
  if (e.target.id === 'tpBlur') { bgState.blur = Number(e.target.value); saveBg(); applyBg(); }
  if (e.target.id === 'tpBgAlpha') { bgState.alpha = Number(e.target.value); saveBg(); applyBg(); }
});
document.addEventListener('click', (e) => {
  const t = e.target;
  if (!t) return;
  if (t.closest('#bgPick')) { const f = $('#bgFile'); if (f) f.click(); }
  if (t.closest('#bgClear')) {
    fetch('/api/background', { method: 'DELETE' }).catch(() => {});
    bgState.url = ''; saveBg(); applyBg();
    toast('已清除背景');
  }
});
document.addEventListener('change', async (e) => {
  if (!e.target || e.target.id !== 'bgFile') return;
  const f = e.target.files && e.target.files[0];
  if (!f) return;
  const fd = new FormData();
  fd.append('file', f);
  try {
    const r = await fetch('/api/background', { method: 'POST', body: fd }).then(x => x.json());
    if (r && r.error) { toast(r.error); return; }
    bgState.url = '/api/background?v=' + Date.now();
    saveBg(); applyBg();
    toast('背景已更新');
  } catch (err) { toast('上传失败'); }
  e.target.value = '';
});
initBg();

/* ------------------------------------------------------------------ */
/* 桌面歌词：把播放进度同步给独立歌词窗口                              */
/* ------------------------------------------------------------------ */
let deskOn = false;

function pushPlayback() {
  const t = currentToken ? tracks.get(currentToken) : null;
  fetch('/api/playback', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      token: currentToken || '',
      time: audio.currentTime || 0,
      playing: !!currentToken && !audio.paused,
      title: t ? t.song_name : '',
      artist: t ? t.singers : '',
    }),
  }).catch(() => {});
}
setInterval(() => { if (currentToken && !audio.paused) pushPlayback(); }, 900);
['play', 'pause', 'seeked', 'emptied', 'ended'].forEach(ev =>
  audio.addEventListener(ev, () => setTimeout(pushPlayback, 60)));

async function setDeskLyrics(on, quiet) {
  deskOn = !!on;
  const btn = $('#deskLyricBtn');
  if (btn) btn.classList.toggle('on', deskOn);
  const sw = $('#dlOn');
  if (sw) sw.checked = deskOn;
  try {
    await fetch('/api/desktop-lyrics', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ on: deskOn }),
    });
    if (!quiet) toast(deskOn ? '桌面歌词已开启，可拖动摆放' : '桌面歌词已关闭');
  } catch { if (!quiet) toast('操作失败，请重试'); }
  if (deskOn) pushPlayback();
}
$('#deskLyricBtn').onclick = () => setDeskLyrics(!deskOn);
fetch('/api/desktop-lyrics').then(r => r.json()).then(s => {
  deskOn = !!s.on;
  $('#deskLyricBtn').classList.toggle('on', deskOn);
  const sw = $('#dlOn');
  if (sw) sw.checked = deskOn;
}).catch(() => {});

/* 桌面歌词外观：字号 / 颜色 / 锁定。写进 localStorage，歌词窗靠 storage 事件即时同步 */
const DL_KEY = 'miui_dl';
const DL_DEF = { size: 34, color: '#ffffff', lock: false };
const DL_SWATCH = ['#ffffff', '#ffe9a8', '#ffd0e3', '#c5ecff', '#dcf7cf', '#d9ccff', '#221a28'];

function readDlCfg() {
  try {
    const raw = localStorage.getItem(DL_KEY);
    return Object.assign({}, DL_DEF, raw ? JSON.parse(raw) : {});
  } catch (e) { return Object.assign({}, DL_DEF); }
}
function renderDlCfg(cfg) {
  const sl = $('#dlSize');
  if (sl && Number(sl.value) !== Number(cfg.size)) sl.value = String(cfg.size);
  const lab = $('#dlSizeVal');
  if (lab) lab.textContent = cfg.size + 'px';
  const lk = $('#dlLock');
  if (lk) lk.checked = !!cfg.lock;
  document.querySelectorAll('#dlColors .dl-sw').forEach(b => {
    b.classList.toggle('on', String(b.dataset.c).toLowerCase() === String(cfg.color).toLowerCase());
  });
  const cp = $('#dlColorPick');
  if (cp && /^#[0-9a-f]{6}$/i.test(cfg.color) && cp.value.toLowerCase() !== cfg.color.toLowerCase()) {
    cp.value = cfg.color;
  }
}
function writeDlCfg(patch) {
  const next = Object.assign(readDlCfg(), patch);
  try { localStorage.setItem(DL_KEY, JSON.stringify(next)); } catch (e) { /* ignore */ }
  renderDlCfg(next);
  return next;
}
(function initDlPanel() {
  const box = $('#dlColors');
  if (box && !box.childElementCount) {
    const lab = document.createElement('span');
    lab.className = 'dl-lab';
    lab.textContent = '颜色';
    box.appendChild(lab);
    DL_SWATCH.forEach(c => {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'dl-sw';
      b.dataset.c = c;
      b.style.background = c;
      b.title = c;
      b.onclick = () => writeDlCfg({ color: c });
      box.appendChild(b);
    });
    const cp = document.createElement('input');
    cp.type = 'color';
    cp.id = 'dlColorPick';
    cp.value = readDlCfg().color;
    cp.title = '自定义颜色';
    cp.addEventListener('input', () => writeDlCfg({ color: cp.value }));
    box.appendChild(cp);
  }
  renderDlCfg(readDlCfg());
})();
const dlSizeEl = $('#dlSize');
if (dlSizeEl) dlSizeEl.addEventListener('input', e => writeDlCfg({ size: Number(e.target.value) }));
const dlLockEl = $('#dlLock');
if (dlLockEl) dlLockEl.addEventListener('change', e => writeDlCfg({ lock: e.target.checked }));
const dlOnEl = $('#dlOn');
if (dlOnEl) dlOnEl.addEventListener('change', e => setDeskLyrics(e.target.checked));
/* 歌词窗那边改了配置（或同源其它窗口写了），设置面板跟着刷新 */
window.addEventListener('storage', (e) => {
  if (!e.key || e.key === DL_KEY) renderDlCfg(readDlCfg());
});

/* ------------------------------------------------------------------ */
/* misc                                                                */
/* ------------------------------------------------------------------ */
let toastTimer = null;
function toast(msg) {
  const el = $('#toast'); el.textContent = msg; el.classList.add('show');
  clearTimeout(toastTimer); toastTimer = setTimeout(() => el.classList.remove('show'), 2600);
}
document.addEventListener('keydown', (e) => {
  if (e.target.tagName === 'INPUT') return;
  if (e.code === 'Space') { e.preventDefault(); $('#playBtn').click(); }
  if (e.code === 'ArrowRight' && e.altKey) step(1);
  if (e.code === 'ArrowLeft' && e.altKey) step(-1);
});

/* 启动后自动随机播放收藏（同一次运行只触发一次） */
const AUTOPLAY_KEY = 'miui_autoplay_fav';
const AUTOFAV_CFG = 'miui_autofav';       // '1' 开（默认）/ '0' 关
const autoFavOn = () => { try { return localStorage.getItem(AUTOFAV_CFG) !== '0'; } catch (e) { return true; } };
async function autoPlayFavorites() {
  if (!autoFavOn()) return;
  try {
    if (sessionStorage.getItem(AUTOPLAY_KEY)) return;
    sessionStorage.setItem(AUTOPLAY_KEY, '1');
  } catch (e) { return; }
  if (!favs.length) return;
  await new Promise(r => setTimeout(r, 1200));      // 等首屏渲染完再起播
  if (favQueue.length) return;                     // 用户已经先点了别的歌
  if (!autoFavOn()) return;
  const rows = favs.slice();
  favQueue = shuffle(rows.map(f => f.id));
  toast(`随机播放收藏：共 ${rows.length} 首`);
  playFavIndex(0);
}

/* 设置面板里的开关 */
(() => {
  const box = $('#autoFav');
  if (!box) return;
  box.checked = autoFavOn();
  box.addEventListener('change', () => {
    try { localStorage.setItem(AUTOFAV_CFG, box.checked ? '1' : '0'); } catch (e) { /* ignore */ }
    toast(box.checked ? '已开启：启动后随机播放收藏' : '已关闭启动自动播放');
  });
})();

loadSources();
loadFavorites().then(autoPlayFavorites);
loadPlaylists();
loadTheme();
loadTp();

/* ---------- 无边框窗口：拖四边四角缩放 ---------- */
(function () {
  var wapi = function () { return (window.pywebview && window.pywebview.api) || null; };
  document.querySelectorAll('.rz').forEach(function (el) {
    el.addEventListener('mousedown', function (ev) {
      if (ev.button !== 0) return;
      var a = wapi();
      if (!a || !a.resize_begin) return;
      ev.preventDefault();
      ev.stopPropagation();
      var dir = el.dataset.dir;
      a.resize_begin(dir, ev.screenX, ev.screenY);
      var raf = 0, lx = ev.screenX, ly = ev.screenY;
      function up() {
        document.removeEventListener('mousemove', move);
        document.removeEventListener('mouseup', up);
        if (raf) { cancelAnimationFrame(raf); raf = 0; }
        a.resize_move(lx, ly);
        a.resize_end();
        document.body.style.cursor = '';
      }
      function move(e) {
        lx = e.screenX; ly = e.screenY;
        if (e.buttons === 0) { up(); return; }
        if (!raf) {
          raf = requestAnimationFrame(function () { raf = 0; a.resize_move(lx, ly); });
        }
      }
      document.body.style.cursor = getComputedStyle(el).cursor;
      document.addEventListener('mousemove', move);
      document.addEventListener('mouseup', up);
    });
  });
})();
/* ------------------------------------------------------------------ */
/* 播放列表面板 + 提前预取（对齐手机版的播放队列）                       */
/*   · 列表固定显示：上一首 · 正在播放 · 接下来三首                        */
/*   · 切歌前先把后面三首的地址解析好、探活好，轮到它时直接响               */
/* ------------------------------------------------------------------ */
const QPUP = 3;      // 往后看几首 / 预取几首

/* 把「当前播放来源」摊平成一条统一的播放链：items + 当前下标 */
function queueChain() {
  if (playSource === 'pl' && plCurrent && plPos >= 0 && plQueue.length) {
    const items = plQueue.map((ti) => {
      const tr = plCurrent.tracks[ti] || {};
      const hit = plResolved.get(`${plCurrent.id}:${ti}`);
      return {
        title: tr.song_name || '未知曲目',
        artist: tr.singers || '未知艺人',
        token: hit ? hit.res.token : '',
        resolve: () => resolvePlTrack(ti, true),
        play: () => playPlIndex(ti),
      };
    });
    return { items, at: plPos, name: `歌单《${plCurrent.name || '未命名'}》` };
  }
  if (playSource === 'fav' && favQueue.length && favIndex >= 0) {
    const items = favQueue.map((id, k) => {
      const f = favs.find(x => x.id === id) || { id, song_name: '未知曲目', singers: '未知艺人' };
      const hit = favResolved.get(id);
      return {
        title: f.song_name || '未知曲目',
        artist: f.singers || '未知艺人',
        token: hit ? hit.res.token : '',
        resolve: () => resolveFavorite(f, true),
        play: () => playFavIndex(k),
      };
    });
    return { items, at: favIndex, name: '收藏列表' };
  }
  const items = queue.map(tok => {
    const t = tracks.get(tok) || {};
    return {
      title: t.song_name || '未知曲目',
      artist: t.singers || '未知艺人',
      token: tok,
      play: () => play(tok, 'search'),
    };
  });
  const at = currentToken ? queue.indexOf(currentToken) : -1;
  // 正在放的这首已经不在搜索结果里了（比如换了关键词）：至少把它自己列出来
  const t = (currentToken && (tracks.get(currentToken) || currentTrack)) || null;
  if (at < 0 && t) {
    return {
      at: 0,
      name: '正在播放',
      items: [{
        title: t.song_name || '未知曲目',
        artist: t.singers || '未知艺人',
        token: currentToken,
        play: () => play(currentToken, 'search'),
      }],
    };
  }
  return { items, at, name: '搜索结果' };
}

/* 一首歌准备到「随时能放」：没有地址就先解析，然后只取两个字节探活
   —— 探活成功等于上游连接、地址都验过一遍，切过去不用再从零等 */
async function prepareTrack(it) {
  try {
    if (it.token && qReady.has(it.token)) return true;
    if (it.token && qDead.has(it.token)) return false;
    let token = it.token;
    if (!token && it.resolve) {
      const res = await it.resolve();
      token = res && res.token;
      if (!token) return false;
      it.token = token;
    }
    if (qReady.has(token)) return true;
    const r = await fetch('/api/stream/' + token, {
      headers: { Range: 'bytes=0-1' }, cache: 'no-store',
    }).catch(() => null);
    return !!(r && r.ok);
  } catch (e) { return false; }
}

let pfSeq = 0;      // 预取批次号：一换歌，上一批没跑完的直接作废
function prefetchNext(n) {
  n = n || QPUP;
  if (!currentToken) return;
  const ch = queueChain();
  if (ch.at < 0) return;
  const my = ++pfSeq;
  const targets = [];
  for (let k = 1; k <= n; k++) {
    const i = ch.at + k;
    if (i >= ch.items.length) break;
    targets.push(ch.items[i]);
  }
  if (!targets.length) return;
  // 两路并发：单路解析一首要好几秒，串行排三首可能赶不上手动切歌
  const todo = targets.slice();
  let active = 0;
  const pump = () => {
    if (my !== pfSeq) return;
    while (active < 2 && todo.length) {
      const it = todo.shift();
      active++;
      prepareTrack(it)
        .then(ok => {
          if (my === pfSeq && it.token) {
            if (ok) qReady.add(it.token); else qDead.add(it.token);
            paintQueue();                     // 小绿点实时亮起来
          }
        })
        .catch(() => {})
        .then(() => { active--; pump(); });
    }
  };
  pump();
}

/* 徽标 / 按钮态 / 面板（面板开着才重绘） */
function paintQueue() {
  const ch = currentToken ? queueChain() : null;
  const left = (ch && ch.at >= 0) ? Math.min(QPUP, ch.items.length - ch.at - 1) : 0;
  const badge = $('#queueBadge');
  if (badge) { badge.hidden = left <= 0; badge.textContent = String(left); }
  const btn = $('#queueBtn');
  if (btn) btn.disabled = !currentToken;
  const pop = $('#queuePop');
  if (pop && !pop.hidden) renderQueue(ch || undefined);
}

function queueTick() { paintQueue(); prefetchNext(QPUP); }

function renderQueue(ch) {
  const pop = $('#queuePop');
  if (!pop || pop.hidden) return;
  const list = $('#qpList');
  const sub = $('#qpSub');
  ch = ch || queueChain();
  list.innerHTML = '';

  if (ch.at < 0 || !ch.items.length) {
    sub.textContent = '';
    const e = document.createElement('div');
    e.className = 'qp-empty';
    e.textContent = '列表里还没有歌。先搜索一首，或从歌单 / 收藏里点播放。';
    list.appendChild(e);
    return;
  }
  sub.textContent = `${ch.name} · 第 ${ch.at + 1}/${ch.items.length} 首`;

  const sec = (txt) => {
    const d = document.createElement('div');
    d.className = 'qp-sec';
    d.textContent = txt;
    list.appendChild(d);
  };

  const mk = (i, tag) => {
    const it = ch.items[i];
    if (!it) return;
    const r = document.createElement('div');
    r.className = 'qp-row' + (i === ch.at ? ' cur' : '');

    const c = document.createElement('div');
    c.className = 'c';
    c.textContent = '♪';
    if (it.token) {
      const img = new Image();
      img.onload = () => { c.textContent = ''; c.appendChild(img); };
      img.src = '/api/cover/' + it.token;
    }

    const m = document.createElement('div');
    m.className = 'm';
    const nm = document.createElement('div');
    nm.className = 'qp-name';
    nm.textContent = it.title;
    const ar = document.createElement('div');
    ar.className = 'qp-art';
    ar.textContent = it.artist;
    m.append(nm, ar);

    const dot = document.createElement('i');
    dot.className = 'qp-dot' + (it.token ? (qDead.has(it.token) ? ' dead' : (qReady.has(it.token) ? ' ok' : '')) : '');
    if (i === ch.at) dot.hidden = true;      // 正在播的这行不显示预取状态点

    r.append(c, m, dot);
    if (tag) {
      const t = document.createElement('div');
      t.className = 'qp-tag';
      t.textContent = tag;
      r.appendChild(t);
    }
    r.onclick = () => { if (i !== ch.at) it.play(); };
    list.appendChild(r);
  };

  const prev = ch.at - 1;
  if (prev >= 0) { sec('上一首'); mk(prev, '上一首'); }
  sec('正在播放'); mk(ch.at, '');
  const nxt = [];
  for (let k = 1; k <= QPUP; k++) if (ch.at + k < ch.items.length) nxt.push(ch.at + k);
  sec('接下来播放');
  if (nxt.length) nxt.forEach((i, k) => mk(i, k === 0 ? '下一首' : ''));
  else {
    const e = document.createElement('div');
    e.className = 'qp-empty';
    e.style.padding = '4px 14px 12px';
    e.textContent = '这已经是列表里的最后一首';
    list.appendChild(e);
  }
}

function openQueue() {
  const pop = $('#queuePop');
  if (!pop) return;
  pop.hidden = false;
  $('#queueBtn').classList.add('on');
  renderQueue();
  prefetchNext(QPUP);          // 打开时顺手把接下来三首备好
}
function closeQueue() {
  const pop = $('#queuePop');
  if (!pop) return;
  pop.hidden = true;
  $('#queueBtn').classList.remove('on');
}
$('#queueBtn').onclick = (e) => {
  e.stopPropagation();
  if ($('#queuePop').hidden) openQueue(); else closeQueue();
};
$('#queuePop').addEventListener('click', (e) => e.stopPropagation());
document.addEventListener('click', () => { if (!$('#queuePop').hidden) closeQueue(); });
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && !$('#queuePop').hidden) closeQueue();
});
paintQueue();

/* ------------------------------------------------------------------ */
/* 版本 / 自动更新（GitHub Releases）                                   */
/* ------------------------------------------------------------------ */
let updInfo = null;      // 最近一次检查结果

async function checkUpdate(force) {
  const st = $('#verNow'), btn = $('#updBtn'), note = $('#updNote');
  if (!btn) return null;
  if (force) { btn.disabled = true; note.textContent = '正在检查…'; }
  let r = null;
  try {
    r = await fetch('/api/update/check' + (force ? '?force=1' : ''), { cache: 'no-store' }).then(x => x.json());
  } catch (e) {
    if (force) note.textContent = '网络不通，稍后再试';
    btn.disabled = false;
    return null;
  }
  updInfo = r;
  st.textContent = 'v' + (r.version || r.current || '—');
  st.dataset.on = r.has_update ? '1' : '0';
  if (r.has_update) {
    btn.textContent = '更新到 v' + r.latest;
    btn.classList.add('hot');
    note.innerHTML = `发现新版本 <b>v${esc(r.latest)}</b>（当前 v${esc(r.current)}）`;
    if (!force) toast('发现新版本 v' + r.latest + '，点左上角 logo 里的一键更新');
  } else {
    btn.textContent = '检查更新';
    btn.classList.remove('hot');
    if (force) note.textContent = r.error ? ('检查失败：' + r.error) : ('已经是最新版本（v' + (r.version || r.current) + '）');
  }
  btn.disabled = false;
  return r;
}

async function doUpdate() {
  const info = updInfo;
  if (!info || !info.has_update) { checkUpdate(true); return; }
  const btn = $('#updBtn'), note = $('#updNote');
  if (!info.can_apply) { note.textContent = '源码模式不自动替换，请到 Release 页面手动下载。'; return; }
  if (!info.download) { note.textContent = '这个版本没有可下载的 exe。'; return; }

  btn.disabled = true;
  btn.textContent = '下载中…';
  const mb = info.size ? Math.round(info.size / 1048576) : 0;
  note.textContent = '正在下载更新包' + (mb ? `（约 ${mb} MB）` : '') + '…';
  const timer = setInterval(async () => {
    try {
      const p = await fetch('/api/update/progress', { cache: 'no-store' }).then(r => r.json());
      if (!p.total) { note.textContent = '已下载 ' + (p.got / 1048576).toFixed(1) + ' MB…'; return; }
      const pct = Math.min(100, p.percent || 0);
      note.textContent = `正在下载 ${pct}%（${(p.got / 1048576).toFixed(1)}/${(p.total / 1048576).toFixed(1)} MB`
        + (p.speed ? `，${p.speed} KB/s` : '') + '）…';
    } catch (e) { /* 忽略 */ }
  }, 800);
  const d = await fetch('/api/update/download', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ urls: info.downloads || [info.download], size: info.size || 0 }),
  }).then(r => r.json()).catch(() => ({ ok: false, error: '网络错误' }));
  clearInterval(timer);
  if (!d.ok) {
    btn.disabled = false; btn.textContent = '更新到 v' + info.latest;
    note.textContent = '下载失败：' + (d.error || '未知原因');
    return;
  }
  note.textContent = '下载完成，正在替换并重启…';
  const a = await fetch('/api/update/apply', { method: 'POST' })
    .then(r => r.json()).catch(() => ({ ok: false, error: '网络错误' }));
  if (!a.ok) {
    btn.disabled = false; btn.textContent = '更新到 v' + info.latest;
    note.textContent = '替换失败：' + (a.error || '未知原因');
    return;
  }
  toast('更新已就绪，即将自动重启');
}

if ($('#updBtn')) {
  $('#updBtn').onclick = () => {
    if (updInfo && updInfo.has_update) doUpdate();
    else checkUpdate(true);
  };
  setTimeout(() => checkUpdate(false), 3500);     // 启动后静默查一次
}


/* ---- 最小化 / 托盘放回来之后的自愈 ----
   症状：最小化到任务栏（或托盘）再放出来，WebView2 有时还按最小化前的尺寸画，
   窗口却被系统缩了一点，右下角（齿轮、音量、进度条）就被裁掉一截。
   做法：重新可见 / 获得焦点时，先把可能残留的缩放清掉、派发一次 resize，
   再把页面自己的视口尺寸报给宿主（Bridge.sync_window），由宿主把窗口摆回去。 */
(function bindRestoreHeal(){
  var timer = null, wasHidden = document.visibilityState === 'hidden';

  function heal(){
    try { document.documentElement.style.zoom = ''; } catch(e) {}
    try { document.body.style.zoom = ''; } catch(e) {}
    try { window.dispatchEvent(new Event('resize')); } catch(e) {}
    var api = window.pywebview && window.pywebview.api;
    if (api && typeof api.sync_window === 'function') {
      try { api.sync_window(window.innerWidth, window.innerHeight); } catch(e) {}
    }
    if (typeof refreshTone === 'function') { try { refreshTone(); } catch(e) {} }
  }
  function schedule(delay){
    clearTimeout(timer);
    timer = setTimeout(heal, delay || 280);
  }

  document.addEventListener('visibilitychange', function(){
    if (document.visibilityState === 'visible') {
      wasHidden = false;
      schedule(320);
    } else {
      wasHidden = true;
    }
  });
  window.addEventListener('focus', function(){ schedule(340); });
  window.addEventListener('pageshow', function(){ schedule(150); });
})();

/* 拖动改窗口大小之后重新切窗口圆角区域（只切形状，不动尺寸，避免 resize 抖动） */(function bindRoundFollow(){
  var t = null;
  window.addEventListener('resize', function(){
    clearTimeout(t);
    t = setTimeout(function(){
      var api = window.pywebview && window.pywebview.api;
      if (api && typeof api.refresh_round === 'function') {
        try { api.refresh_round(); } catch(e) {}
      }
    }, 220);
  });
})();

/* 首帧出来之后告诉宿主「页面起来了」。宿主在那之前不做任何透明度复位——那时
   页面本来就还在加载，任何「透没透/画没画」的判断都会得到"不正常"，于是窗口
   被搬来搬去，就是用户说的"每次打开之后应用都会在跳"。 */
(function bindPageReady(){
  var sent = false;
  function ping(){
    if (sent) return;
    var api = window.pywebview && window.pywebview.api;
    if (!api || typeof api.page_ready !== 'function') return;
    sent = true;
    try { api.page_ready(); } catch(e) {}
  }
  function afterPaint(){
    requestAnimationFrame(function(){
      requestAnimationFrame(function(){ setTimeout(ping, 60); });
    });
  }
  if (document.readyState === 'complete') afterPaint();
  else window.addEventListener('load', afterPaint);
  window.addEventListener('pywebviewready', function(){ setTimeout(ping, 500); });
  setTimeout(ping, 5000);   /* 兜底：别让宿主永远等 */
})();
