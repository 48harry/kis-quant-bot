"use strict";

// ─────────────────────────────────────────────────────────────
// 유틸
// ─────────────────────────────────────────────────────────────
const $ = (id) => document.getElementById(id);
const memStore = {};  // 저장소가 막힌 환경에서도 이 페이지 동안은 기억 (토큰을 매번 다시 묻지 않게)
const store = {
  get(k) { try { return localStorage.getItem(k) ?? memStore[k] ?? null; } catch { return memStore[k] ?? null; } },
  set(k, v) { memStore[k] = v; try { localStorage.setItem(k, v); } catch { /* 저장소 차단 환경 */ } },
};
const won = (v) => (v == null || isNaN(v) ? "–" : Math.round(v).toLocaleString("ko-KR") + "원");
const num = (v, d = 0) => (v == null || isNaN(v) ? "–" : Number(v).toLocaleString("ko-KR", { maximumFractionDigits: d, minimumFractionDigits: d }));
const compactWon = (v) => {
  if (v == null || isNaN(v)) return "–";
  const a = Math.abs(v);
  if (a >= 1e8) return (v / 1e8).toFixed(2) + "억";
  if (a >= 1e4) return Math.round(v / 1e4).toLocaleString("ko-KR") + "만";
  return Math.round(v).toLocaleString("ko-KR");
};
const hm = (iso) => (iso ? iso.slice(11, 19) : "–");
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
function signed(v, suffix, digits = 2) {
  if (v == null || isNaN(v)) return { text: "–", cls: "" };
  if (v > 0) return { text: `▲ ${Math.abs(v).toFixed(digits)}${suffix}`, cls: "up" };
  if (v < 0) return { text: `▼ ${Math.abs(v).toFixed(digits)}${suffix}`, cls: "down" };
  return { text: `– 0${suffix}`, cls: "" };
}
const updown = (v) => (v > 0 ? "up" : v < 0 ? "down" : "");
const arrow = (v) => (v > 0 ? "▲ " : v < 0 ? "▼ " : "");
function toast(msg, ms = 3500) {
  const t = $("toast");
  t.textContent = msg; t.hidden = false;
  clearTimeout(toast._t); toast._t = setTimeout(() => (t.hidden = true), ms);
}
// 내용이 바뀐 때만 DOM 을 고친다 (2초 폴링마다 같은 표를 다시 그리면 스크롤·선택·hover 가 튀고 CPU 를 쓴다)
function setHTML(el, html) {
  if (typeof el === "string") el = $(el);
  if (el._html === html) return false;
  el.innerHTML = html; el._html = html;
  return true;
}
function setText(id, text) {
  const el = $(id);
  if (el.textContent !== text) el.textContent = text;
  el._html = null;  // 이 요소를 setHTML 로도 쓰므로, 다음 setHTML 이 같은 문자열이어도 다시 그리게
}
// 동시에 여러 번 불려도 요청은 하나만 (페이지를 열 때 펼친 칸의 toggle·초기 조회가 겹치는 경우 등).
// 실행 중에 다시 불리면 버리지 않고 끝난 뒤 마지막 인자로 한 번 더 - 조회 중 바꾼 기간 선택이 사라지지 않게
function single(fn) {
  let busy = false, queued = null;
  const run = async (...args) => {
    if (busy) { queued = args; return; }
    busy = true;
    try { await fn(...args); } finally {
      busy = false;
      if (queued) { const next = queued; queued = null; run(...next); }
    }
  };
  return run;
}

// ─────────────────────────────────────────────────────────────
// API (선택적 토큰)
// ─────────────────────────────────────────────────────────────
let tokenPrompt = null;   // 여러 요청이 동시에 401 이면 토큰은 한 번만 묻는다
let authPausedUntil = 0;  // 입력을 취소하면 1분 동안 자동 폴링은 다시 묻지 않는다 (2초마다 창이 뜨지 않게)
// opts.background: 자동 폴링 요청 - 인증 일시 중지 중이면 보내지 않고, 401 이어도 토큰 창을 띄우지 않는다.
// 사용자 동작(킬 스위치·시작·정지·설정 저장)은 항상 보내고 필요하면 토큰을 묻는다.
async function api(path, opts = {}, retried = false) {
  const background = !!opts.background;
  if (background && Date.now() < authPausedUntil) throw new Error("인증 필요");
  // X-Dashboard-Client: 서버가 /api 요청에 요구하는 화면 표시 (다른 사이트의 <img>·<form> 요청을 걸러 낸다)
  const headers = { "Content-Type": "application/json", "X-Dashboard-Client": "1", ...(opts.headers || {}) };
  const token = store.get("dashboardToken");
  if (token) headers["X-Dashboard-Token"] = token;
  // 응답이 없으면 끊는다 - 안 그러면 폴링 플래그가 영원히 켜져 '연결 끊김'도 표시되지 않는다
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), opts.timeoutMs || 15000);
  let res;
  const { background: _bg, timeoutMs: _to, ...fetchOpts } = opts;
  try { res = await fetch(path, { ...fetchOpts, headers, signal: ctrl.signal }); }
  catch (e) { throw new Error(e.name === "AbortError" ? "응답 시간 초과" : "서버에 연결할 수 없음"); }
  finally { clearTimeout(timer); }
  if (res.status === 401) {
    if (!retried && !(background && Date.now() < authPausedUntil)) {
      tokenPrompt = tokenPrompt || new Promise((resolve) => resolve(prompt("대시보드 토큰을 입력하세요 (DASHBOARD_TOKEN)")))
        .finally(() => { setTimeout(() => { tokenPrompt = null; }, 0); });
      const t = await tokenPrompt;
      if (t) { store.set("dashboardToken", t); return api(path, opts, true); }
      authPausedUntil = Date.now() + 60000;
    }
    throw new Error("인증 필요");
  }
  let body = null;
  try { body = await res.json(); } catch { /* 빈 응답 */ }
  const d0 = Array.isArray(body?.detail) ? body.detail[0] : null;  // 검증 오류 목록 / 문자열 detail
  const msg = d0 ? `${(d0.loc || []).slice(-1)[0] || ""} ${d0.msg}`.trim() : body?.detail;
  if (!res.ok) {
    const err = new Error(msg || `HTTP ${res.status}`);
    err.field = res.headers.get("X-Error-Field");  // 설정 검증 오류의 필드 이름 (그 탭·칸으로 이동)
    throw err;
  }
  return body;
}

// ─────────────────────────────────────────────────────────────
// 상태 (증분 폴링: 이벤트·자산 추이는 새것만 받아 화면 쪽에 쌓는다)
// ─────────────────────────────────────────────────────────────
const STATUS_STYLE = {
  running: ["good", "●"], waiting_market: ["warning", "◔"], starting: ["warning", "◔"], stopping: ["warning", "◔"],
  stopped: ["", "■"], kill_switch: ["critical", "⚠"], error: ["critical", "✕"], drawdown_halt: ["critical", "⚠"],
};
const EVENTS_KEEP = 80;
const EQUITY_KEEP = 2500;   // 화면이 보관하는 자산 점 (서버는 2000점, 10초 간격)
const EQUITY_DRAW = 400;    // 그릴 때 줄이는 점 수 (처음·마지막·최저점 유지 - 서버 _thin_equity 와 같은 규칙)
let lastStatus = null;
let account = null;
const feed = { synced: false, eventSeq: 0, startedAt: null, instance: null, events: [], equity: [] };

function statusUrl() {
  if (!feed.synced) return "/api/status";
  const lastTs = feed.equity.length ? feed.equity[feed.equity.length - 1][0] : 0;
  return `/api/status?events_after=${feed.eventSeq}&equity_after=${lastTs}`;
}

// 응답을 쌓아 둔 이벤트·자산 추이에 합친다. 봇 상태가 초기화됐으면(새 세션·서버 재시작) false - 처음부터 다시 받는다
function mergeFeed(s) {
  const b = s.bot;
  if (feed.synced && (b.event_seq < feed.eventSeq || b.started_at !== feed.startedAt || s.instance_id !== feed.instance)) {
    feed.synced = false; feed.eventSeq = 0; feed.events = []; feed.equity = [];
    return false;
  }
  feed.events = feed.synced ? [...b.events, ...feed.events].slice(0, EVENTS_KEEP) : b.events.slice(0, EVENTS_KEEP);
  feed.equity = feed.synced ? feed.equity.concat(b.equity) : b.equity.slice();
  if (feed.equity.length > EQUITY_KEEP) feed.equity.splice(0, feed.equity.length - EQUITY_KEEP);
  feed.eventSeq = b.event_seq;
  feed.startedAt = b.started_at;
  feed.instance = s.instance_id;
  feed.synced = true;
  return true;
}

function thinPoints(eq, limit = EQUITY_DRAW) {
  if (eq.length <= limit) return eq;
  const step = eq.length / (limit - 2);
  let lo = 0;
  for (let i = 1; i < eq.length; i++) if (eq[i][1] < eq[lo][1]) lo = i;
  const keep = new Set([0, eq.length - 1, lo]);
  for (let i = 0; i < limit - 2; i++) keep.add(Math.floor(i * step));
  return [...keep].sort((a, b) => a - b).map((i) => eq[i]);
}

// 종목 행은 시세가 들어올 때만 갱신되므로, 오늘 시세가 없는 행의 '오늘' 값(손익·거래 수·국면)은 어제 것이다
const todayRow = (s, r) => !!r.last_tick && r.last_tick.slice(0, 10) === s.server_time.slice(0, 10);
function scalpPnlToday(s) { return s.bot.stocks.reduce((a, r) => a + (todayRow(s, r) ? r.pnl_today || 0 : 0), 0); }
// 화면이 따를 전략: 실행 중이면 세션이 실제로 쓰는 값 (설정의 전략은 저장 즉시 바뀌지만 재시작해야 적용된다)
const activeStrategy = (s) => (s.running && s.bot.strategy) || s.settings.strategy;
// 킬 스위치 정보: 실행 중이거나 발동으로 멈춘 경우만 - 정지·장 마감 뒤 남은 지난 세션 값으로 경고·총평가를 그리지 않게
const activeKill = (s) => (s.running || s.bot.status === "kill_switch" ? s.bot.kill_switch || {} : {});
// 오늘 거래(초단타 신규 진입) / 매수(스윙) 수 - 이벤트 목록(최근 300건)이 아니라 종목 행의 오늘 카운터 합
function tradesToday(s) {
  const key = activeStrategy(s) === "scalp" ? "trades_today" : "buys_today";
  return s.bot.stocks.reduce((a, r) => a + (todayRow(s, r) ? r[key] || 0 : 0), 0);
}

function renderStatus(s) {
  lastStatus = s;
  setText("tabSelf", s.profile_label);
  setText("peerLabel", s.peer_label);
  if (s.peer_url) $("tabPeer").href = s.peer_url;
  document.body.classList.toggle("env-real", s.is_real);
  document.title = `${s.is_real ? "🔴 실전 - " : ""}자동매매 대시보드`;
  const banner = $("realBanner");
  banner.hidden = !s.is_real;
  if (s.is_real) {
    setText("realBanner", `⚠ 실전 계좌 - 실제 돈으로 주문됩니다` +
      (s.max_order_amount ? ` · 1회 주문 상한 ${won(s.max_order_amount)}` : " · 주문 상한 없음"));
  }

  const b = s.bot;
  const [cls, icon] = STATUS_STYLE[b.status] || ["", "•"];
  $("statusIcon").className = "status-icon " + cls;
  setText("statusIcon", icon);
  setText("statusLabel", b.status_label);
  setText("statusMsg", b.status_msg ? `· ${b.status_msg}` : (b.status_since ? `· ${hm(b.status_since)}부터` : ""));

  $("btnStart").disabled = s.running;
  $("btnStop").disabled = !s.running;

  // 킬 스위치 / 손익
  const ks = activeKill(s);
  const total = (s.running ? ks.total_eval : null) ?? account?.deposit?.total_eval;
  setText("kpiTotal", won(total));
  if (ks.baseline) {
    const pnl = (ks.total_eval ?? total) - ks.baseline;
    const d = signed((ks.loss_rate ?? 0) * 100, "%");
    setHTML("kpiPnl", `<span class="${updown(pnl)}">${arrow(pnl)}${won(Math.abs(pnl))}</span>`);
    setText("kpiBaseline", `기준 ${won(ks.baseline)} · ${d.text}`);
    setHTML("kpiTotalDelta", `<span class="${d.cls}">${d.text}</span> <span class="muted">세션 시작 대비</span>`);
    const { thr, used, ratio } = killUsage(ks);
    setText("kpiKill", ks.triggered || b.status === "kill_switch" ? "발동됨" : `${Math.max(0, thr - used).toFixed(2)}%p`);
    const m = $("killMeter");
    m.style.width = (ratio * 100).toFixed(1) + "%";
    m.className = "meter-fill" + (ratio >= 0.8 ? " critical" : ratio >= 0.5 ? " warning" : "");
    setText("kpiKillSub", `손실 ${used.toFixed(2)}% / 한도 ${thr.toFixed(1)}%`);
  } else {
    setText("kpiPnl", "–");
    setText("kpiBaseline", "세션 시작 후 표시");
    setText("kpiTotalDelta", "");
    setText("kpiKill", `한도 ${s.settings.kill_switch_loss_pct}%`);
    $("killMeter").style.width = "0";
    setText("kpiKillSub", "기준 자산 설정 전");
  }
  const alloc = activeStrategy(s) === "alloc";
  setText("kpiPnlLabel", alloc ? "자산배분 자산 (고점 대비)" : "세션 손익 (기준 자산 대비)");
  setText("kpiKillLabel", alloc ? "낙폭 한도 여유" : "킬 스위치 여유");
  if (alloc) renderAllocTiles(s);
  renderToday(s);
  renderAlerts(s);
  renderWatch(s);
  renderOvernight(s);
  renderEvents(feed.events);
  renderChart(feed.equity, b.kill_switch || {});
}

// 자산배분 타일: 자산·고점 대비, 낙폭 한도 게이지 (봇이 10분마다·마감 때 기록한 값)
function renderAllocTiles(s) {
  const a = s.bot.alloc || {}, lim = a.dd_limit ?? s.settings.alloc_max_drawdown_pct;
  if (a.equity == null) {
    setText("kpiPnl", "–");
    setText("kpiBaseline", "세션 시작 후 표시");
    setText("kpiKill", `한도 ${lim}%`);
    $("killMeter").style.width = "0";
    setText("kpiKillSub", "고점 기록 전");
    return;
  }
  const dd = a.drawdown || 0, ratio = lim ? Math.min(1, dd / lim) : 0;
  setText("kpiPnl", won(a.equity));
  setText("kpiBaseline", `고점 ${won(a.peak)} · 낙폭 ${dd.toFixed(2)}%`);
  setText("kpiKill", s.bot.status === "drawdown_halt" ? "정지됨" : `${Math.max(0, lim - dd).toFixed(2)}%p`);
  const m = $("killMeter");
  m.style.width = (ratio * 100).toFixed(1) + "%";
  m.className = "meter-fill" + (ratio >= 0.8 ? " critical" : ratio >= 0.5 ? " warning" : "");
  setText("kpiKillSub", `낙폭 ${dd.toFixed(2)}% / 한도 ${lim}%`);
}

function killUsage(ks) {
  const thr = Math.abs(ks.threshold ?? 0.03) * 100;
  const used = Math.max(0, -(ks.loss_rate ?? 0) * 100);
  return { thr, used, ratio: thr ? Math.min(1, used / thr) : 0 };
}

// 오늘 실현손익 타일: 초단타는 손익 + 하루 손실 한도 사용량, 스윙은 주문 수
function renderToday(s) {
  const st = s.settings;
  const rv = s.bot.reviewer || st.trade_reviewer;
  const rvText = `검토기 ${rv}`;
  const track = $("dailyMeterTrack");
  if (activeStrategy(s) === "alloc") {
    const a = s.bot.alloc || {}, r = a.last_result;
    const today = r && r.day === s.server_time.slice(0, 10);
    setText("kpiTodayLabel", "오늘 재조정");
    setText("kpiToday", today ? ALLOC_STATUS[r.status] || r.status : "아직");
    setText("kpiTodaySub", `실행 ${a.exec_time || st.alloc_exec_time} · 시그널 ${st.alloc_signal}` +
      ((a.dry_run ?? st.alloc_dry_run) ? " · dry run" : ""));
    track.hidden = true;
    return;
  }
  if (activeStrategy(s) !== "scalp") {
    setText("kpiTodayLabel", "오늘 매수");
    setText("kpiToday", `${tradesToday(s)}건`);
    setText("kpiTodaySub", rvText);
    track.hidden = true;
    return;
  }
  const pnl = scalpPnlToday(s);
  setText("kpiTodayLabel", "오늘 실현손익");
  setHTML("kpiToday", `<span class="${updown(pnl)}">${arrow(pnl)}${won(Math.abs(pnl))}</span>`);  // 한도와 비교하는 값이라 원 단위
  const lim = st.daily_loss_limit || 0;
  track.hidden = !lim;
  if (lim) {
    const ratio = Math.min(1, Math.max(0, -pnl) / lim);
    const m = $("dailyMeter");
    m.style.width = (ratio * 100).toFixed(1) + "%";
    m.className = "meter-fill" + (ratio >= 0.8 ? " critical" : ratio >= 0.5 ? " warning" : "");
  }
  setText("kpiTodaySub", `거래 ${tradesToday(s)}회 · 손실 한도 ${lim ? won(lim) : "꺼짐"} · ${rvText}`);
}

// 경고 줄: 지금 조치가 필요하거나 위험한 설정 (없으면 숨김)
function computeAlerts(s) {
  const out = [];
  const b = s.bot, st = s.settings, ks = activeKill(s);
  // 봇이 띄운 경고(남은 포지션·결과 확인 안 된 주문 등) - 해결될 때까지 세션이 바뀌어도 남는다
  for (const a of b.alerts || []) out.push([a.level, a.message]);
  if (b.status === "kill_switch") out.push(["critical", "킬 스위치 발동 - 봇이 멈췄습니다. 원인을 확인한 뒤 다시 시작하세요"]);
  if (b.status === "drawdown_halt") out.push(["critical", "자산배분 낙폭 한도 정지 - 계좌를 확인한 뒤 자산배분 칸의 '재개'를 누르고 봇을 시작하세요"]);
  if (activeStrategy(s) === "alloc" && st.alloc_dry_run) out.push(["info", "자산배분 dry run - 주문하지 않고 계획만 기록합니다 (설정 › 자산배분)"]);
  else if (ks.triggered) out.push(["critical", "킬 스위치 발동 - 전량 매도·세션 정리 중입니다"]);
  if (b.status === "error") out.push(["critical", `봇 오류: ${b.status_msg || "로그를 확인하세요"}`]);
  if (s.running && st.strategy !== activeStrategy(s)) {
    out.push(["info", `전략 변경(${st.strategy})은 재시작 후 적용 - 지금 세션은 ${activeStrategy(s)} 로 매매 중`]);
  }
  if (s.running && ks.baseline && !ks.triggered) {
    const { thr, used, ratio } = killUsage(ks);
    if (ratio >= 0.5) out.push([ratio >= 0.8 ? "critical" : "warning", `킬 스위치 한도의 ${(ratio * 100).toFixed(0)}% 사용 (손실 ${used.toFixed(2)}% / ${thr.toFixed(1)}%)`]);
  }
  if (activeStrategy(s) === "scalp") {
    const lim = st.daily_loss_limit || 0, pnl = scalpPnlToday(s);
    if (lim && -pnl >= lim) out.push(["critical", `하루 손실 한도 도달 (${won(pnl)} / -${won(lim)}) - 오늘 신규 매수 중지`]);
    else if (lim && -pnl >= lim * 0.5) out.push(["warning", `하루 손실 한도의 ${(-pnl / lim * 100).toFixed(0)}% 사용 (${won(pnl)} / -${won(lim)})`]);
    const down = s.running ? b.stocks.filter((r) => r.regime && todayRow(s, r)) : [];
    if (down.length) out.push(["warning", `하락 국면 - 신규 매수 중지: ${down.map((r) => r.name).join(", ")}`]);
    // 시장 스탠스(켜져 있을 때만 행에 실린다): 효과가 있는 등급만 - 급락은 경고, 약세는 정보. 등급은 기준 종목 행에서만
    // 읽는다 - 다른 행은 자기 틱 때 받은 값이라 시세가 멈춘 행은 옛 등급을 들고 있다. 설정을 끄면 행이 바뀌기 전에도 바로 없앤다
    const ref = b.stocks.find((r) => r.code === st.scalp_regime_ref);
    const ms = s.running && st.scalp_stance && ref && todayRow(s, ref) ? ref.stance : null;
    if (ms && ms.mult !== 1) {
      const what = `시장 스탠스 ${ms.grade} (${ref.name} 전일 대비 ${ms.day_pct >= 0 ? "+" : ""}${ms.day_pct.toFixed(2)}%)`;
      out.push(ms.mult === 0 ? ["warning", `${what} - 신규·추가 매수 중지`] : ["info", `${what} - 1회 매수 ×${ms.mult}`]);
    }
  }
  if (b.status === "running") {
    // 시세를 한 번도 못 받은 종목은 장중 운영(running) 시작부터 잰다 (오타·상장폐지 코드, 처음부터 조회 실패)
    const now = Date.parse(s.server_time), since = Date.parse(b.status_since);
    const age = (r) => now - (r.last_tick ? Date.parse(r.last_tick) : since);
    const stale = b.stocks.filter((r) => age(r) > 30000);
    if (stale.length) out.push(["warning", `시세 지연 30초↑: ${stale.map((r) => `${r.name}(${r.last_tick ? `${Math.round(age(r) / 1000)}초` : "시세 없음"})`).join(", ")}`]);
  }
  if (overnightOn(s)) {
    const o = b.overnight || {};
    if (o.halted) out.push(["warning", `오버나잇 낙폭 한도 정지 - ${o.halt_reason || "사유 없음"}. 매수하지 않습니다 (봇을 정지한 뒤 오버나잇 칸의 '재개')`]);
    if (o.broken) out.push(["warning", "오버나잇 상태 파일이 깨져 매수하지 않습니다 (아침 매도는 함) - 파일을 고치세요"]);
    if (st.overnight_dry_run) out.push(["info", "오버나잇 dry run - 주문하지 않고 계획만 기록합니다 (설정 › 초단타 › 오버나잇)"]);
  }
  if (s.is_real && activeStrategy(s) === "scalp") {
    if (!st.daily_loss_limit) out.push(["info", "하루 손실 한도가 꺼져 있습니다 (설정 › 위험 관리)"]);
    if (st.scalp_max_spread_pct > 0.1) out.push(["info", `스프레드 상한 ${st.scalp_max_spread_pct}% - 호가 차이가 넓을 때도 삽니다 (실틱 분석 권장 0.04%, 설정 › 위험 관리)`]);
  }
  return out;
}
function renderAlerts(s) {
  const list = computeAlerts(s);
  const box = $("alerts");
  box.hidden = !list.length;
  const icon = { critical: "⚠", warning: "◔", info: "ⓘ" };
  setHTML(box, list.map(([lvl, text]) => `<div class="alert ${lvl}"><span aria-hidden="true">${icon[lvl]}</span> ${esc(text)}</div>`).join(""));
}

const ALLOC_STATUS = { none: "폭 안 - 주문 없음", dry_run: "dry run (계획만)", done: "완료", partial: "일부 (내일 다시)",
  retry: "계좌 조회 재시도" };
const SIGNAL_LABELS = { ma60: "60일선", ma120: "120일선", ma200: "200일선", mom63: "3개월", mom126: "6개월", mom252: "12개월" };

// 자산배분 표: 신호(●○)·점수·목표/현재 비중·목표 주/보유 (봇 계획 + 계좌 조회)
function renderAlloc(s) {
  const st = s.settings, a = s.bot.alloc || {}, plan = a.plan || {}, r = a.last_result || {};
  const codes = st.alloc_assets.split(",").filter(Boolean);
  const names = plan.names || {};
  const hold = Object.fromEntries((account?.holdings || []).map((h) => [h.stock_code, h]));
  const total = account?.deposit?.total_eval || 0;
  const sats = a.satellites || {};  // 뉴스 스탠스 위성 (뉴스를 켠 계좌에서만 채워짐) - 자산배분 대상이라 '대상 밖'이 아니다
  const outside = (account?.holdings || []).filter((h) => !codes.includes(h.stock_code) && h.stock_code !== st.alloc_cash_code && !(h.stock_code in sats))
    .reduce((x, h) => x + (h.eval_amount || 0), 0);
  const eq = total ? total - outside : 0;
  // 모드는 계획의 것 - 그날 재조정이 계획의 모드를 따르고 설정 변경은 다음 계획부터라, 바꾼 날은 아침 계획이 예전 모드다
  // (계획 전·signal 이 없는 예전 계획은 설정)
  const mode = plan.signal || st.alloc_signal;
  const rotation = mode === "rotation";
  const execAt = a.exec_time || st.alloc_exec_time;
  setText("allocInfo", rotation
    ? `rotation · 상위 2 · 결정 ${plan.decided_on || "–"} 종가 (매달 마지막 거래일) · 폭 ${st.alloc_band_pct}%p · 실행 ${execAt}` + (plan.last_bar ? "" : " · 계획 전")
    : `${mode} · 변동성 ${st.alloc_vol_target_pct}% · 폭 ${st.alloc_band_pct}%p · 실행 ${execAt}` +
      (plan.last_bar ? ` · ${plan.last_bar} 종가 기준` : " · 계획 전"));
  const pct1 = (v) => (typeof v === "number" && isFinite(v) ? (v * 100).toFixed(1) + "%" : "–");
  const coreRows = codes.map((c) => {
    const sig = (plan.signals || {})[c] || {};
    let dots = Object.entries(sig).map(([k, v]) => `<span title="${esc(SIGNAL_LABELS[k] || k)}">${v ? "●" : "○"}</span>`).join("") || '<span class="muted">–</span>';
    const w = (plan.weights || {})[c], sc = (plan.scores || {})[c], h = hold[c];
    let scoreCell = sc == null ? "–" : num(sc, 2);
    if (rotation) {
      const m = (plan.momentum || {})[c];
      dots = m ? `3개월 ${pct1(m.m63)} · 6개월 ${pct1(m.m126)} · 12개월 ${pct1(m.m252)}` : '<span class="muted">–</span>';
      const rk = (plan.rank || {})[c];
      scoreCell = rk == null ? "–" : `#${num(rk)} (평균 ${pct1(m ? m.blend : sc)})`;
    }
    const cur = h && eq ? h.eval_amount / eq * 100 : 0;
    const tgt = (r.target || {})[c];
    return `<tr><td>${esc(names[c] || h?.stock_name || c)} <span class="muted small">${esc(c)}</span></td>
      <td>${dots}</td><td class="num">${scoreCell}</td>
      <td class="num">${w == null ? "–" : (w * 100).toFixed(1) + "%"}</td><td class="num">${eq ? cur.toFixed(1) + "%" : "–"}</td>
      <td class="num">${tgt == null ? "–" : num(tgt)} / ${num(h?.quantity || 0)}</td></tr>`;
  }).join("");
  // 뉴스 위성: 보유 중이거나 마지막 재조정에 목표(주)가 있는 것만. 신호·점수는 없고(뉴스로만 들고 난다) 목표 %는 마지막 재조정에서
  const satRows = Object.entries(sats).filter(([c]) => !codes.includes(c) && c !== st.alloc_cash_code
      && ((hold[c]?.quantity || 0) > 0 || ((r.target || {})[c] || 0) > 0)).map(([c, nm]) => {
    const h = hold[c], tgt = (r.target || {})[c], w = (r.weights || {})[c];
    const cur = h && eq ? h.eval_amount / eq * 100 : 0;
    return `<tr><td>${esc(nm || h?.stock_name || c)} <span class="muted small">${esc(c)}</span> <span class="pair-tag" title="뉴스 스탠스 위성 - 뉴스로만 들고 납니다">뉴스</span></td>
      <td><span class="muted">–</span></td><td class="num">–</td>
      <td class="num">${w == null ? "–" : (w * 100).toFixed(1) + "%"}</td><td class="num">${eq ? cur.toFixed(1) + "%" : "–"}</td>
      <td class="num">${tgt == null ? "–" : num(tgt)} / ${num(h?.quantity || 0)}</td></tr>`;
  }).join("");
  setHTML("allocBody", coreRows + satRows || '<tr><td colspan="6" class="empty-row">위험자산 없음</td></tr>');
  const notes = Object.entries({ ...(r.skipped || {}), ...(r.notes || {}) }).map(([c, why]) => `${names[c] || sats[c] || c}: ${why}`);
  setText("allocResult", r.status ? `마지막 재조정 ${r.day || ""} [${ALLOC_STATUS[r.status] || r.status}] 예산 ${won(r.budget)}` +
    (notes.length ? ` · ${notes.join(" · ")}` : "") : "오늘 재조정 전");
  $("btnAllocResume").hidden = s.bot.status !== "drawdown_halt";
}

// 오버나잇(초단타 세션에 붙음): 설정에서 켜고 초단타일 때만 카드·칩
const overnightOn = (s) => !!s.settings.overnight_enabled && activeStrategy(s) === "scalp";
const OVERNIGHT_BUY = { done: "완료", partial: "일부", stopped: "정지로 중단", retry: "다시 시도 중", none: "살 수 있는 주식 없음",
  trend_off: "120일선 아래 - 사지 않음", disabled: "설정에서 꺼짐 - 사지 않음", halted: "낙폭 한도 정지 - 사지 않음",
  blocked: "상태 파일 깨짐 - 사지 않음", done_today: "오늘 이미 삼" };

// 오버나잇 카드: 상태·보유 기록·누적 손익·낙폭, 지난밤(아침 매도)·오늘 매수 결과 (봇 스냅샷, 이름·사유는 글자로)
function renderOvernight(s) {
  const panel = $("overnightPanel");
  panel.hidden = !overnightOn(s);
  if (panel.hidden) return;
  const st = s.settings, o = s.bot.overnight || {};
  const nm = (c) => (o.names || {})[c] || c;
  const desc = (m) => Object.entries(m || {}).filter(([, q]) => q > 0).map(([c, q]) => `${esc(nm(c))} ${num(q)}주`).join(", ") || "없음";
  const codes = o.codes || st.overnight_codes.split(",").filter(Boolean);
  setText("overnightInfo", `${codes.map(nm).join(", ")} · 예산 ${won(st.overnight_budget)} · 낙폭 한도 ${st.overnight_max_drawdown_pct}%` +
    (st.overnight_dry_run ? " · dry run" : ""));
  $("btnOvernightResume").hidden = !(o.halted && !s.running);
  if (o.codes == null) {
    setHTML("overnightBody", '<tr><td class="empty-row">세션 시작 전 - 봇이 시작하면 지난밤 결과·오늘 매수가 여기에 나옵니다</td></tr>');
    return;
  }
  const signedWon = (v) => (v == null || isNaN(v) ? "–" : `<span class="${updown(v)}">${v < 0 ? "-" : v > 0 ? "+" : ""}${won(Math.abs(v))}</span>`);
  const state = o.broken ? "상태 파일이 깨져 매수하지 않습니다 (아침 매도는 함)"
    : o.halted ? `낙폭 한도 정지 - ${esc(o.halt_reason || "사유 없음")}` : o.enabled === false ? "설정에서 꺼짐 - 오늘 사지 않음" : "정상";
  const ls = o.last_sell, lb = o.last_buy;
  let sell = "아직";
  if (ls && ls.status === "dry_run") sell = `dry run - 계획 ${desc(ls.held)}`;
  else if (ls && ls.status === "none") sell = "팔 것 없음";
  else if (ls && Object.keys(ls.sold || {}).length) {
    sell = `${desc(ls.sold)} 매도 · ${signedWon(ls.pnl)}` + (Object.keys(ls.left || {}).length ? ` · 못 판 ${desc(ls.left)}` : "")
      + (ls.status === "retry" ? " · 체결 확인 중" : "");
  } else if (ls) sell = `체결 없음 - ${desc(ls.left || ls.held)} 다시 시도`;
  let buy = "15:12 매수 전";
  if (lb && lb.status === "dry_run") buy = `dry run - 계획 ${desc(lb.targets)} (예산 ${won(lb.budget)})`;
  else if (lb && (lb.status === "done" || lb.status === "partial" || lb.status === "stopped")) {
    const notes = Object.entries(lb.notes || {}).map(([c, n]) => `${esc(nm(c))}: ${esc(n)}`);
    buy = `[${OVERNIGHT_BUY[lb.status]}] ${desc(lb.bought)} · ${won(lb.cost)}` +
      (Object.keys(lb.left || {}).length ? ` · 못 산 ${desc(lb.left)}` : "") + (notes.length ? ` · ${notes.join(", ")}` : "");
  } else if (lb && lb.status === "trend_off") {
    const why = Object.entries(lb.trend || {}).map(([c, t]) => t.ma == null ? `${esc(nm(c))} ${esc(t.reason || "판단 못 함")}`
      : `${esc(nm(c))} ${num(t.price)}원 ${t.above ? ">" : "≤"} 120일 평균 ${num(t.ma)}원`);
    buy = `${OVERNIGHT_BUY.trend_off}${why.length ? ` (${why.join(", ")})` : ""}`;
  } else if (lb) buy = esc(OVERNIGHT_BUY[lb.status] || lb.status);
  const row = (k, v) => `<tr><th>${k}</th><td>${v}</td></tr>`;
  setHTML("overnightBody", [
    row("상태", state),
    row("보유 기록", desc(o.held)),
    row("누적 손익", `${signedWon(o.cum_pnl)} · 고점 ${won(o.peak_pnl)} · 낙폭 ${num(o.drawdown, 1)}% / 한도 ${num(o.dd_limit ?? st.overnight_max_drawdown_pct, 1)}%`),
    row("지난밤", sell),
    row("오늘 매수", buy),
  ].join(""));
}

function renderWatch(s) {
  const alloc = activeStrategy(s) === "alloc";
  $("allocPanel").hidden = !alloc;
  $("watchCard").hidden = alloc;
  if (alloc) return renderAlloc(s);
  const rows = s.bot.stocks.length ? s.bot.stocks
    : Object.entries(s.settings.watchlist).map(([code, name]) => ({ code, name }));
  if (activeStrategy(s) === "scalp") return renderWatchScalp(s, rows);
  setHTML("watchHead", '<tr><th>종목</th><th class="num">현재가</th><th class="num">RSI</th><th class="num">오늘 매수</th><th>최근 검토</th><th>최근 틱</th></tr>');
  const thr = s.settings.rsi_buy_threshold;
  const lim = s.settings.max_buys_per_stock_per_day;
  setText("watchInfo", `RSI ≤ ${thr} 매수 · 하루 ${lim}회 · 비중 ${s.settings.max_position_pct}%`);
  setHTML("watchBody", rows.map((r) => {
    const rv = r.last_review;
    const review = rv ? `<span class="pill ${rv.approved ? "ok" : "no"}">${rv.approved ? "승인" : "거절"} ${num(rv.confidence, 2)}</span> <span class="muted small">${hm(rv.ts)}</span>` : '<span class="muted">–</span>';
    const hot = r.rsi != null && r.rsi <= thr;
    return `<tr>
      <td>${esc(r.name)} <span class="muted small">${esc(r.code)}</span>${pairTag(s, r.code)}</td>
      <td class="num">${num(r.price)}</td>
      <td class="num ${hot ? "rsi-hot" : ""}">${hot ? "▼ " : ""}${num(r.rsi, 1)}</td>
      <td class="num">${todayRow(s, r) ? r.buys_today ?? 0 : 0} / ${lim}</td>
      <td>${review}</td>
      <td class="muted">${hm(r.last_tick)}${r.fetch_ms != null ? ` · ${r.fetch_ms}ms` : ""}</td></tr>`;
  }).join("") || '<tr><td colspan="6" class="empty-row">관심종목 없음</td></tr>');
}

function renderWatchScalp(s, rows) {
  const st = s.settings;
  const widths = st.scalp_vol_window_min > 0
    ? `변동성 폭(${st.scalp_vol_window_min}분 1분 폭 × 익절 ${st.scalp_vol_tp_mult} / 손절 ${st.scalp_vol_sl_mult})`
    : `익절 ${st.scalp_take_profit_pct}%·${st.scalp_min_tp_ticks}칸↑ / 손절 ${st.scalp_stop_loss_pct}%·${st.scalp_min_sl_ticks}칸↑`;
  setText("watchInfo", `초단타 ${st.scalp_mode} · ${widths} · 1회 ${compactWon(st.scalp_order_amount)}원`);
  setHTML("watchHead", '<tr><th>종목</th><th class="num">현재가</th><th>포지션</th><th class="num">오늘 거래</th><th class="num">오늘 실현손익</th><th>상태</th><th>최근 틱</th></tr>');
  // 보유 중인 종목을 위로 (표가 길어도 지금 돈이 걸린 줄이 먼저 보이게), 나머지는 원래 순서
  const ordered = rows.map((r, i) => [r, i]).sort((a, b) => (!!b[0].position - !!a[0].position) || a[1] - b[1]).map(([r]) => r);
  setHTML("watchBody", ordered.map((r) => {
    const p = r.position;
    const pos = p ? (() => { const d = signed(p.pnl_pct, "%"); const tg = p.stop_floor != null ? ` <span class="muted small">손절선 ${num(p.stop_floor)}(본전)</span>`
        : p.tp_pct != null ? ` <span class="muted small">익절 +${p.tp_pct.toFixed(2)} / 손절 −${p.sl_pct.toFixed(2)}${p.vol_pct != null ? ` (1분 폭 ${p.vol_pct.toFixed(2)})` : ""}</span>` : "";
      const tags = `${p.adds ? ` <span class="pair-tag">추가 ${p.adds}회</span>` : ""}${p.riding ? ' <span class="pair-tag">추세 보유</span>' : ""}`;
      return `${num(p.qty)}주 @ ${num(p.entry)} <span class="${d.cls}">${d.text}</span>${tags}${tg}`; })() : '<span class="muted">없음</span>';
    const fresh = todayRow(s, r);
    const pnl = fresh ? r.pnl_today ?? 0 : 0;
    const live = fresh && s.running;  // 상태·국면은 지금 도는 세션 값만 (정지 뒤 '보유 중·하락 국면'이 남지 않게)
    return `<tr class="${p ? "has-pos" : ""}">
      <td>${esc(r.name)} <span class="muted small">${esc(r.code)}</span>${pairTag(s, r.code)}${live && r.regime ? ` <span class="pair-tag warn-tag" title="${esc(r.regime)}">하락 국면</span>` : ""}</td>
      <td class="num">${num(r.price)}</td>
      <td>${pos}</td>
      <td class="num">${fresh ? r.trades_today ?? 0 : 0} / ${st.scalp_max_trades_per_day}</td>
      <td class="num ${updown(pnl)}">${arrow(pnl)}${num(Math.abs(pnl))}</td>
      <td class="small muted">${esc((live || s.bot.status === "kill_switch") && r.waiting || "–")}</td>
      <td class="muted">${hm(r.last_tick)}${r.fetch_ms != null ? ` · ${r.fetch_ms}ms` : ""}</td></tr>`;
  }).join("") || '<tr><td colspan="7" class="empty-row">관심종목 없음</td></tr>');
}

const FLOAT_FIELDS = ["rsi_buy_threshold", "max_position_pct", "kill_switch_loss_pct", "scalp_take_profit_pct", "scalp_max_spread_pct",
  "scalp_add_trigger_pct", "scalp_add_ratio", "scalp_commission_pct", "scalp_sell_tax_pct",
  "scalp_stop_loss_pct", "scalp_trailing_pct", "scalp_min_imbalance",
  "scalp_vol_tp_mult", "scalp_vol_sl_mult", "scalp_vol_trail_mult", "scalp_max_tick_pct",
  "scalp_regime_day_pct", "scalp_regime_hour_pct",
  "scalp_max_chase_pct", "scalp_reversion_z", "scalp_trail_activate_pct", "scalp_trend_hold_mult",
  "alloc_vol_target_pct", "alloc_band_pct", "alloc_max_trade_pct", "alloc_max_drawdown_pct",
  "news_tilt_max_pct", "news_sat_each_pct", "news_sat_max_pct", "overnight_max_drawdown_pct"];
const INT_FIELDS = ["max_order_amount", "daily_loss_limit", "min_order_interval_sec", "max_buys_per_stock_per_day", "review_cooldown_sec", "scalp_order_amount",
  "scalp_max_hold_sec", "scalp_max_trades_per_day", "scalp_breakout_sec", "scalp_trend_sec", "scalp_cooldown_sec",
  "scalp_min_tp_ticks", "scalp_min_sl_ticks", "scalp_max_adds", "scalp_max_position_amount", "scalp_vol_window_min",
  "scalp_breakout_min_ticks", "scalp_min_range_ticks", "scalp_fast_sec", "scalp_slow_sec", "scalp_window_sec",
  "scalp_max_consecutive_losses", "scalp_pause_after_losses_sec", "alloc_cov_days", "alloc_budget", "alloc_max_order_amount",
  "overnight_budget"];
const STR_FIELDS = ["trade_reviewer", "strategy", "scalp_mode", "scalp_regime_ref",
  "scalp_no_entry_after", "alloc_assets", "alloc_cash_code", "alloc_signal", "alloc_exec_time", "overnight_codes"];
const BOOL_FIELDS = ["scalp_trend_hold", "shadow_presets", "scalp_regime_exit", "scalp_stance", "alloc_dry_run", "news_enabled", "news_auto",
  "overnight_enabled", "overnight_dry_run"];
const ALL_FIELDS = [...FLOAT_FIELDS, ...INT_FIELDS, ...STR_FIELDS, ...BOOL_FIELDS];

function renderEvents(events) {
  setHTML("eventFeed", events.map((e) =>
    `<li><span class="ts">${hm(e.ts)}</span><span class="kind ${esc(e.kind)}">${esc(e.kind)}</span><span>${esc(e.message)}</span></li>`
  ).join("") || '<li class="empty-row">이벤트 없음</li>');
}

// ─────────────────────────────────────────────────────────────
// 계좌
// ─────────────────────────────────────────────────────────────
function renderAccount(a) {
  account = a;
  setText("kpiCash", won(a.deposit.deposit));
  setText("kpiAccountAt", `조회 ${hm(a.fetched_at)}`);
  if (!(lastStatus?.running && lastStatus.bot.kill_switch?.total_eval)) setText("kpiTotal", won(a.deposit.total_eval));
  setHTML("holdBody", a.holdings.map((h) => {
    const pl = signed(h.profit_rate, "%");
    const plAmt = h.profit_loss;
    return `<tr><td>${esc(h.stock_name)} <span class="muted small">${esc(h.stock_code)}</span></td>
      <td class="num">${num(h.quantity)}</td><td class="num">${num(h.avg_price)}</td><td class="num">${num(h.current_price)}</td>
      <td class="num ${updown(plAmt)}">${arrow(plAmt)}${num(Math.abs(plAmt))}</td>
      <td class="num ${pl.cls}">${pl.text}</td></tr>`;
  }).join("") || '<tr><td colspan="6" class="empty-row">보유 종목 없음</td></tr>');
  setText("pendingCount", a.pending_ok ? `${a.pending.length}건` : "(조회 실패)");
  setHTML("pendBody", a.pending.map((p) => `<tr><td>${esc(p.order_time || "")}</td><td>${esc(p.stock_name)}</td>
      <td>${esc(p.order_type)}</td><td class="num">${num(p.order_qty)}</td><td class="num">${num(p.unfilled_qty)}</td>
      <td class="num">${num(p.order_price)}</td></tr>`).join("") || '<tr><td colspan="6" class="empty-row">미체결 없음</td></tr>');
}

async function refreshAccount(force = false) {
  try { renderAccount(await api(`/api/account${force ? "?force=true" : ""}`, { background: !force })); }
  catch (e) { setText("kpiAccountAt", `계좌 조회 실패: ${e.message}`); }
}

// ─────────────────────────────────────────────────────────────
// 접는 분석 칸: 펼쳐져 있을 때만 조회 (펼침 상태는 브라우저에 기억)
// ─────────────────────────────────────────────────────────────
const isOpen = (id) => $(id).open && !document.hidden;

const refreshReviews = single(async () => {
  if (!isOpen("foldReviews")) return;
  try {
    const { items } = await api("/api/reviews?limit=50", { background: true });
    setHTML("reviewBody", items.map((r) => `<tr><td>${esc((r.ts || "").replace("T", " ").slice(5, 19))}</td>
      <td>${esc(r.name)} <span class="muted small">${esc(r.code)}</span></td>
      <td class="num">${num(r.price)}</td><td class="num">${num(r.rsi, 1)}</td>
      <td><span class="pill ${r.approved ? "ok" : "no"}">${r.approved ? "승인" : "거절"}</span></td>
      <td class="num">${num(r.confidence, 2)}</td><td>${esc(r.source)}</td>
      <td class="wrap small">${esc((r.reasons || []).join(" · "))}</td></tr>`).join("")
      || '<tr><td colspan="8" class="empty-row">아직 판단 기록이 없습니다</td></tr>');
  } catch { /* 다음 주기에 재시도 */ }
});

let logSeq = 0;
let logsBusy = false;
const logLines = [];
async function refreshLogs() {
  if (logsBusy) return;  // 응답이 3초보다 늦으면 같은 줄을 두 번 받지 않게
  logsBusy = true;
  try {
    const { lines, last_seq } = await api(`/api/logs?after=${logSeq}`, { background: true });
    if (last_seq < logSeq) logSeq = 0;  // 서버 재시작
    if (!lines.length) return;
    logSeq = last_seq;
    logLines.push(...lines);
    if (logLines.length > 600) logLines.splice(0, logLines.length - 600);
    renderLogs();
  } catch { /* 무시 */ } finally { logsBusy = false; }
}
function renderLogs() {
  const box = $("logBox");
  const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 30;
  const warnOnly = $("logWarnOnly").checked;
  setHTML(box, logLines
    .filter((l) => !warnOnly || l.level !== "INFO")
    .map((l) => `<span class="${l.level}">${l.ts.slice(11)} ${l.level.padEnd(7)} ${esc(l.name)}: ${esc(l.message)}</span>`)
    .join("\n"));
  if (atBottom) box.scrollTop = box.scrollHeight;
}

// ─────────────────────────────────────────────────────────────
// 오류 요약 (로그 파일 분석) / 보고서
// ─────────────────────────────────────────────────────────────
const refreshLogSummary = single(async (always = false) => {
  if (!always && !isOpen("foldErrors")) return;
  const days = $("lsDays").value;
  try {
    const r = await api(`/api/log-summary?days=${days}`, { background: true });
    const p = r.period;
    setText("lsPeriod", p.days === 1 ? `(${p.end})` : `(${p.start} ~ ${p.end})`);
    const lv = r.levels;
    const errs = (lv.ERROR || 0) + (lv.CRITICAL || 0);
    setText("lsBadge", errs ? `· 오류 ${num(errs)}건` : "");
    setText("lsLevels", `로그 INFO ${lv.INFO || 0} · 경고 ${lv.WARNING || 0} · 오류 ${errs} · 오류 유형 ${r.error_groups_total}종`);
    setHTML("lsSuggestions", r.suggestions.map((s) => `<li>${esc(s)}</li>`).join(""));
    setHTML("lsErrors", r.errors.slice(0, 10).map((g) => `<tr>
        <td><span class="lvl ${esc(g.level)}">${esc(g.level)}</span></td>
        <td class="num">${num(g.count)}</td>
        <td class="muted">${esc(String(g.last || "").replace("T", " ").slice(5, 19))}</td>
        <td class="wrap small" title="${esc(g.where)}">${esc(g.fingerprint)}${g.exc_type ? ` <strong>[${esc(g.exc_type)}]</strong>` : ""}</td></tr>`).join("")
      || '<tr><td colspan="4" class="empty-row">오류 없음</td></tr>');
    const apiRows = Object.entries(r.api);
    setHTML("lsApi", apiRows.map(([url, c]) => {
      const rf = Object.entries(c).filter(([k]) => k.startsWith("request_failed")).reduce((a, [, v]) => a + v, 0);
      const he = Object.entries(c).filter(([k]) => k.startsWith("http_")).map(([k, v]) => `${k.slice(5)}×${v}`).join(", ") || "0";
      return `<tr><td class="small">${esc(url.replace("/uapi/domestic-stock/v1/", ""))}</td>
        <td class="num">${num(c.rate_limited || 0)}</td><td class="num">${num(c.rate_exhausted || 0)}</td>
        <td class="num">${num(rf)}</td><td class="num">${esc(he)}</td></tr>`;
    }).join("") || '<tr><td colspan="5" class="empty-row">실패 없음</td></tr>');
  } catch (e) { setText("lsLevels", `로그 분석 실패: ${e.message}`); }
});

// 부호 있는 숫자 (+1,234 / -0.12) - 표 안에서는 ▲▼ 대신 부호로 간결하게
const plus = (v, d = 0, suffix = "") => (v == null || isNaN(v) ? "–" : (v > 0 ? "+" : "") + num(v, d) + suffix);

function shadowRow(r, actual = false) {
  const reasons = Object.entries(r.reasons || {}).slice(0, 4).map(([k, v]) => `${k} ${v}`).join(", ") || "–";
  const label = actual ? `<strong>${esc(r.label)}</strong>` : esc(r.label);
  if (!r.trades) {
    return `<tr><td>${label}</td><td class="num">0</td><td colspan="5" class="muted small">거래 없음</td></tr>`;
  }
  return `<tr class="${actual ? "actual-row" : ""}"><td>${label}</td>
    <td class="num">${num(r.trades)}</td><td class="num">${num(r.win_rate)}%</td>
    <td class="num ${updown(r.total_pnl)}">${plus(r.total_pnl, 0, "원")}</td>
    <td class="num">${plus(r.avg_net_pct, 3, "%")}</td>
    <td class="num">${plus(r.avg_mfe_pct, 2, "%")} / ${plus(r.avg_mae_pct, 2, "%")}</td>
    <td class="small">${esc(reasons)}</td></tr>`;
}

const refreshShadow = single(async () => {
  if (!isOpen("foldShadow")) return;
  const days = $("shDays").value;
  try {
    const r = await api(`/api/shadow?days=${days}`, { background: true });
    const p = r.period;
    setText("shPeriod", (p.days === 1 ? `(${p.end})` : `(${p.start} ~ ${p.end})`) +
      (r.shadow_days ? ` · 기록 ${r.shadow_days}일` : ""));
    setHTML("shBody", r.variants.length
      ? r.variants.map((v) => shadowRow(v)).join("") + shadowRow(r.actual, true)
      : '<tr><td colspan="7" class="empty-row">아직 가상 거래가 없습니다 (봇 실행 중 청산이 생기면 쌓입니다)</td></tr>');
  } catch (e) {
    setHTML("shBody", `<tr><td colspan="7" class="empty-row">가상 비교 조회 실패: ${esc(e.message)}</td></tr>`);
  }
});

async function makeReport() {
  const days = $("lsDays").value;
  try {
    const r = await api(`/api/log-report?days=${days}`, { method: "POST" });
    const blob = new Blob([r.markdown], { type: "text/markdown;charset=utf-8" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = r.path.split(/[\\/]/).pop();
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 5000);
    toast(`보고서 저장: ${r.path}`, 6000);
  } catch (e) { toast(`보고서 생성 실패: ${e.message}`, 6000); }
}

// ─────────────────────────────────────────────────────────────
// 뉴스 스탠스 (스탠스 파일·끄기 상태를 읽을 뿐 KIS 호출 없음). 파일 유래 문자열(제목·요약·이유·출처·주소·사유)은 전부 esc() 를 거치고,
// 근거 주소는 http(s):// 로 시작할 때만 링크다. 막대 너비는 인라인 style 속성(CSP)이 아니라 삽입 뒤 el.style 로 정한다.
// ─────────────────────────────────────────────────────────────
const NEWS_BADGE = { active: "on", disabled_today: "warn", disabled: "off", none: "off", stale: "warn", invalid: "bad" };
const NEWS_CLIP = 2.5;  // 요인 세기 한계 (서버 FACTOR_CLIP) - 막대 눈금 ±
const NEWS_GRADES = [["severity", "심각성"], ["persistence", "지속성"], ["outlook", "전개"], ["priced_in", "반영"]];
const isHttpUrl = (u) => typeof u === "string" && /^https?:\/\//i.test(u);
function newsLink(url, text) {
  const t = esc(text);
  return isHttpUrl(url) ? `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${t}</a>` : t;
}
const newsTime = (iso) => String(iso || "").slice(0, 16).replace("T", " ");  // 서버가 서울 시각으로 보낸 "2026-10-23T09:14:05+09:00"

function renderNewsBadge(n) {
  const b = $("newsBadge");
  b.className = `news-badge ${NEWS_BADGE[n.status] || "off"}`;
  if (b.textContent !== n.status_label) b.textContent = n.status_label;
  const st = n.stance;
  setText("newsHead", st ? `${newsTime(st.created_at).slice(5)} 작성 · 사건 ${st.events.length}건` : "");
}

function newsEventHtml(ev, L) {
  const fl = L.factors || {}, gl = L.grades || {};
  const resolved = ev.status === "resolved";
  const factors = Object.entries(ev.factors || {}).map(([k, d]) =>
    `<span class="news-chip ${d > 0 ? "up" : "down"}">${esc(fl[k] || k)} ${d > 0 ? "▲" : "▼"}</span>`).join("");
  const grades = NEWS_GRADES.map(([k, name]) => {
    const a = ev[k] || {};
    return `<span class="news-chip">${name} ${esc((gl[k] || {})[a.grade] || a.grade)}</span>`;
  }).join("");
  const why = NEWS_GRADES.map(([k, name]) => `<dt>${name}</dt><dd>${esc((ev[k] || {}).why)}</dd>`).join("");
  const evidence = (ev.evidence || []).map((x) => `<li>${newsLink(x.url, x.title)}
    <span class="muted">${esc(x.source)}${x.published_at ? ` · ${esc(newsTime(x.published_at).slice(5))}` : ""}</span></li>`).join("");
  return `<li class="news-event${resolved ? " resolved" : ""}">
    <h4>${esc(ev.title)}${resolved ? ' <span class="news-chip">종료</span>' : ""}</h4>
    <div class="news-chips">${factors}</div>
    <div class="news-chips">${grades}</div>
    ${ev.summary ? `<p class="small muted">${esc(ev.summary)}</p>` : ""}
    <details><summary>이유·근거</summary>
      <dl>${why}</dl>
      <ul class="news-evidence">${evidence || '<li class="muted">근거 없음</li>'}</ul>
    </details></li>`;
}

// 소수 1자리 부호 표기 (서버 format_intensities 와 같은 반올림) - 반올림해 0 이 되는 값이 "-0.0" 이 되지 않게
function news1(v, suffix = "") {
  const s = (Number(v) || 0).toFixed(1);
  const z = Number(s) === 0 ? "0.0" : s;
  return (Number(z) > 0 ? "+" : "") + z + suffix;
}

function newsBarCell(v) {
  const x = Number(v) || 0;
  return `<div class="news-cell"><div class="news-bar"><i class="news-fill${x < 0 ? " neg" : ""}" data-v="${x.toFixed(4)}"></i></div>
    <span class="val">${news1(x)}</span></div>`;
}

function renderNews(n) {
  const st = n.stance, L = n.labels || {};
  const applied = n.status === "active";
  $("btnNewsOff").hidden = !(n.enabled && n.status !== "disabled_today");
  $("btnNewsOn").hidden = n.status !== "disabled_today";
  setText("newsMeta", st
    ? `${newsTime(st.created_at)} 작성 (${st.source === "scheduled" ? "예약" : "직접"}) · 훑은 구간 ${newsTime(st.window.start).slice(5)} ~ ${newsTime(st.window.end).slice(5)}` +
      (applied ? "" : ` · 지금은 적용 안 됨 (${n.status_label})`)
    : `뉴스 스탠스 ${n.status_label}`);
  const a = n.auto;
  setText("newsAuto", a ? `자동 분석: ${a.state_label}${a.message ? " - " + a.message : ""}` : "");
  const reason = $("newsReason");
  reason.hidden = !n.reason;
  setText("newsReason", n.reason ? `${n.status_label}: ${n.reason}` : "");
  setText("newsSummary", st ? st.summary || "총평 없음" : "");

  // 뉴스 스탠스는 자산배분 전용 (2026-10-29 - 초단타는 그날 시세로 정하는 시장 스탠스)
  const G = n.alloc || {};
  const keys = Object.keys(L.factors || {});
  const hasIntensity = Object.keys(G).length > 0;
  const fbox = $("newsFactors");
  fbox.classList.toggle("dim", hasIntensity && !applied);
  const changed = setHTML(fbox, hasIntensity
    ? keys.map((k) => `<span>${esc(L.factors[k])}</span>${newsBarCell(G[k])}`).join("")
    : '<div class="empty-row">반영할 스탠스가 없습니다 (요인 세기 0)</div>');
  if (changed) {  // 막대 위치는 삽입 뒤 el.style 로 (CSP 가 style 속성을 막는다)
    for (const f of fbox.querySelectorAll(".news-fill")) {
      const v = Number(f.dataset.v) || 0;
      const w = Math.min(Math.abs(v) / NEWS_CLIP, 1) * 50;
      f.style.width = `${w}%`;
      f.style.left = `${v >= 0 ? 50 : 50 - w}%`;
    }
  }

  setText("newsPreview", n.preview
    ? `자산배분 ${applied ? "다음 재조정(15:10)에 반영" : "미리보기 (적용 안 됨)"}: ${n.preview}`
    : "자산배분 미리보기: 오늘 계획이 아직 없거나 반영할 스탠스가 없습니다");

  const events = st ? st.events : [];
  setText("newsCount", st ? `(${events.length}건)` : "");
  setHTML("newsEvents", events.length ? events.map((ev) => newsEventHtml(ev, L)).join("")
    : `<li class="empty-row">${st ? "사건 없음" : "스탠스 없음"}</li>`);
}

// 요약줄의 상태 배지는 접혀 있어도 필요하다 - 30초마다(init) 조회하고, 본문은 펼쳐져 있을 때만 그린다 (파일 읽기뿐이라 가볍다)
const refreshNews = single(async () => {
  const fold = $("foldNews");
  try {
    const n = await api("/api/news", { background: true });
    renderNewsBadge(n);
    if (fold.open) renderNews(n);
  } catch (e) {
    const b = $("newsBadge");
    b.className = "news-badge bad";
    b.textContent = "조회 실패";
    if (fold.open) setText("newsMeta", `뉴스 스탠스 조회 실패: ${e.message}`);
  }
});

async function newsOverride(disabled) {
  const btn = $(disabled ? "btnNewsOff" : "btnNewsOn");
  btn.disabled = true;
  try {
    const r = await api("/api/news/override", { method: "POST", body: JSON.stringify({ disabled }) });
    toast(r.message);
  } catch (e) { toast(`뉴스 스탠스 변경 실패: ${e.message}`, 6000); }
  finally { btn.disabled = false; refreshNews(); }
}

const FOLDS = { foldShadow: () => refreshShadow(), foldErrors: () => refreshLogSummary(), foldReviews: () => refreshReviews(),
  foldNews: () => refreshNews() };
function initFolds() {
  for (const [id, refresh] of Object.entries(FOLDS)) {
    const d = $(id);
    d.open = store.get(`fold:${id}`) === "1";
    d.addEventListener("toggle", () => { store.set(`fold:${id}`, d.open ? "1" : "0"); if (d.open) refresh(); });
  }
}

// ─────────────────────────────────────────────────────────────
// 차트: 총평가금액 추이 (단일 시리즈 + 기준/킬 스위치 참조선, 크로스헤어 툴팁)
// ─────────────────────────────────────────────────────────────
const SVGNS = "http://www.w3.org/2000/svg";
let chartModel = null;
let chartKey = "";

function el(tag, attrs, parent) {
  const n = document.createElementNS(SVGNS, tag);
  for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
  parent?.appendChild(n);
  return n;
}

function niceTicks(min, max, count = 4) {
  const span = max - min || Math.abs(max) || 1;
  const step0 = span / count;
  const mag = 10 ** Math.floor(Math.log10(step0));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => span / s <= count) || 10 * mag;
  const ticks = [];
  for (let v = Math.ceil(min / step) * step; v <= max + 1e-9; v += step) ticks.push(v);
  return ticks;
}

// 점·기준선·크기가 그대로면 다시 그리지 않는다 (자산 점은 10초에 하나, 폴링은 2초)
function renderChart(allPoints, ks, force = false) {
  const svg = $("equityChart");
  const W = svg.clientWidth || 800, H = svg.clientHeight || 260;
  const last = allPoints[allPoints.length - 1];
  const key = `${allPoints.length}:${last ? last.join(",") : ""}:${ks.baseline}:${ks.threshold}:${W}x${H}`;
  if (!force && key === chartKey) return;
  chartKey = key;
  const points = thinPoints(allPoints);
  const empty = points.length < 2;
  $("chartEmpty").hidden = !empty;
  svg.innerHTML = "";
  if (empty) { chartModel = null; return; }

  const m = { l: 64, r: 16, t: 12, b: 24 };
  const xs = points.map((p) => p[0]), ys = points.map((p) => p[1]);
  const refs = [];
  if (ks.baseline) refs.push({ v: ks.baseline, cls: "", label: "기준" });
  if (ks.baseline && ks.threshold) refs.push({ v: ks.baseline * (1 + ks.threshold), cls: "kill", label: "킬 스위치" });
  let yMin = Math.min(...ys, ...refs.map((r) => r.v)), yMax = Math.max(...ys, ...refs.map((r) => r.v));
  const pad = (yMax - yMin) * 0.08 || yMax * 0.001 || 1;
  yMin -= pad; yMax += pad;
  const x0 = xs[0], x1 = xs[xs.length - 1];
  const sx = (x) => m.l + ((x - x0) / (x1 - x0 || 1)) * (W - m.l - m.r);
  const sy = (y) => m.t + (1 - (y - yMin) / (yMax - yMin)) * (H - m.t - m.b);
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`);

  const axis = el("g", { class: "axis" }, svg);
  for (const t of niceTicks(yMin, yMax)) {
    el("line", { class: "gridline", x1: m.l, x2: W - m.r, y1: sy(t), y2: sy(t) }, axis);
    const tx = el("text", { x: m.l - 6, y: sy(t) + 4, "text-anchor": "end" }, axis);
    tx.textContent = compactWon(t);
  }
  const nx = Math.min(5, points.length);
  for (let i = 0; i < nx; i++) {
    const x = x0 + ((x1 - x0) * i) / Math.max(1, nx - 1);
    const tx = el("text", { x: sx(x), y: H - 6, "text-anchor": i === 0 ? "start" : i === nx - 1 ? "end" : "middle" }, axis);
    tx.textContent = new Date(x).toTimeString().slice(0, 5);
  }
  for (const r of refs) {
    el("line", { class: `ref-line ${r.cls}`, x1: m.l, x2: W - m.r, y1: sy(r.v), y2: sy(r.v) }, svg);
    const t = el("text", { class: "ref-label", x: W - m.r - 2, y: sy(r.v) - 4, "text-anchor": "end" }, svg);
    t.textContent = `${r.label} ${compactWon(r.v)}`;
  }
  el("path", { class: "series-line", d: points.map((p, i) => `${i ? "L" : "M"}${sx(p[0]).toFixed(1)},${sy(p[1]).toFixed(1)}`).join("") }, svg);
  const cross = el("line", { class: "crosshair", y1: m.t, y2: H - m.b, visibility: "hidden" }, svg);
  const dot = el("circle", { class: "hover-dot", r: 4, visibility: "hidden" }, svg);
  chartModel = { points, sx, sy, cross, dot, m, W, baseline: ks.baseline };
}

function onChartMove(ev) {
  if (!chartModel) return;
  const svg = $("equityChart");
  const rect = svg.getBoundingClientRect();
  const x = ((ev.clientX - rect.left) / rect.width) * chartModel.W;
  const { points, sx, sy, cross, dot, baseline } = chartModel;
  let best = 0, bd = Infinity;
  points.forEach((p, i) => { const d = Math.abs(sx(p[0]) - x); if (d < bd) { bd = d; best = i; } });
  const p = points[best];
  const px = sx(p[0]), py = sy(p[1]);
  cross.setAttribute("x1", px); cross.setAttribute("x2", px); cross.setAttribute("visibility", "visible");
  dot.setAttribute("cx", px); dot.setAttribute("cy", py); dot.setAttribute("visibility", "visible");
  const tip = $("chartTip");
  const d = baseline ? signed((p[1] / baseline - 1) * 100, "%") : null;
  tip.innerHTML = `<div class="muted">${new Date(p[0]).toTimeString().slice(0, 8)}</div><strong>${won(p[1])}</strong>${d ? ` <span class="${d.cls}">${d.text}</span>` : ""}`;
  tip.hidden = false;
  const left = (px / chartModel.W) * rect.width;
  tip.style.left = Math.min(rect.width - tip.offsetWidth - 4, Math.max(4, left + 10)) + "px";
  tip.style.top = Math.max(4, (py / (svg.clientHeight || 260)) * rect.height - 40) + "px";
}
function onChartLeave() {
  if (!chartModel) return;
  chartModel.cross.setAttribute("visibility", "hidden");
  chartModel.dot.setAttribute("visibility", "hidden");
  $("chartTip").hidden = true;
}

// ─────────────────────────────────────────────────────────────
// 동작 버튼
// ─────────────────────────────────────────────────────────────
async function startBot() {
  let confirmText = null;
  if (lastStatus?.is_real) {
    confirmText = prompt("⚠ 실전투자 모드입니다. 실제 자금으로 주문이 나갑니다.\n계속하려면 '실전 시작' 을 입력하세요.");
    if (confirmText == null) return;
  }
  try { toast((await api("/api/bot/start", { method: "POST", body: JSON.stringify({ confirm: confirmText }) })).message); }
  catch (e) { toast(`시작 실패: ${e.message}`, 6000); }
  poll();
}
async function stopBot() {
  if (!confirm("봇을 정지할까요? (보유 종목은 그대로 유지됩니다)")) return;
  $("btnStop").disabled = true;
  try { toast((await api("/api/bot/stop", { method: "POST" })).message); }
  catch (e) { toast(`정지 실패: ${e.message}`, 6000); $("btnStop").disabled = false; }
  poll();
}
async function resumeAlloc() {
  const t = prompt("자산배분 낙폭 정지를 풉니다. 고점을 지금 자산으로 다시 잡습니다(봇은 따로 시작).\n" +
    "계좌를 확인했으면 '재개' 를 입력하세요.");
  if (t == null) return;
  try { toast((await api("/api/alloc/resume", { method: "POST", body: JSON.stringify({ confirm: t }) })).message, 6000); }
  catch (e) { toast(`재개 실패: ${e.message}`, 6000); }
  poll();
}
async function resumeOvernight() {
  const t = prompt("오버나잇 낙폭 정지를 풉니다. 지금 누적 손익을 새 고점으로 잡습니다(봇은 따로 시작).\n" +
    "계좌·지난밤 손익을 확인했으면 '재개' 를 입력하세요.");
  if (t == null) return;
  try { toast((await api("/api/overnight/resume", { method: "POST", body: JSON.stringify({ confirm: t }) })).message, 6000); }
  catch (e) { toast(`재개 실패: ${e.message}`, 6000); }
  poll();
}
async function killSwitch() {
  const env = lastStatus?.is_real ? "실전" : "모의";
  const t = prompt(`⚠ [${env}] 보유 종목 전량을 시장가 매도하고 봇을 멈춥니다.\n계속하려면 '전량매도' 를 입력하세요.`);
  if (t == null) return;
  try { toast((await api("/api/kill-switch", { method: "POST", body: JSON.stringify({ confirm: t }) })).message, 6000); }
  catch (e) { toast(`킬 스위치 실패: ${e.message}`, 6000); }
  poll(); refreshAccount(true);
}

// ─────────────────────────────────────────────────────────────
// 설정
// ─────────────────────────────────────────────────────────────
// 관심종목 표: 짝(반대 방향) 종목 표시
function pairTag(s, code) {
  const p = (s.pairs_effective || {})[code];
  if (!p) return "";
  const name = (s.settings.watchlist || {})[p] || p;
  return ` <span class="pair-tag" title="짝 종목 - 한쪽을 보유하는 동안 다른 쪽은 사지 않습니다">↔ ${esc(name)}</span>`;
}

function watchRow(code = "", name = "", pair = "") {
  const div = document.createElement("div");
  div.className = "watch-row";
  div.innerHTML = `<input placeholder="종목코드" maxlength="6" value="${esc(code)}" aria-label="종목코드">
    <input placeholder="종목명" value="${esc(name)}" aria-label="종목명">
    <input placeholder="짝 코드(선택)" maxlength="6" value="${esc(pair)}" aria-label="짝 종목코드 (반대 방향, 선택)"
      title="반대 방향 종목(예: KODEX 200 ↔ KODEX 인버스 114800). 한쪽 보유 중엔 다른 쪽을 사지 않습니다">
    <button type="button" class="btn small" aria-label="삭제">삭제</button>`;
  div.querySelector("button").onclick = () => { div.remove(); updateUniCount(); trackChanges(); };
  div.querySelector("input").oninput = updateUniCount;
  return div;
}
let savedCap = 0;  // 설정 창을 열 때의 1회 주문 상한 (올리는지 판단용)
let savedSettings = {};  // 설정 창을 열 때의 설정 (실전 확인 문구가 필요한 변경 판단용)

// ── 관심종목 후보 (체크해서 고르기) ──
let universe = { items: [], max_watchlist: 10 };
let uniQuotes = {};
function uniCodes() { return new Set(universe.items.map((i) => i.code)); }
function renderUniverse(selected) {
  const cap = parseInt($("settingsForm").elements.max_order_amount.value, 10) || 0;
  const groups = [];
  for (const it of universe.items) {
    let g = groups.find((x) => x.name === it.category);
    if (!g) groups.push(g = { name: it.category, items: [] });
    g.items.push(it);
  }
  $("universeList").innerHTML = groups.map((g) => `<div class="uni-group"><h4>${esc(g.name)}</h4><div class="uni-items">${
    g.items.map((it) => {
      const q = uniQuotes[it.code];
      const quote = q ? `${num(q.price)}원 · <span class="${updown(q.change_rate)}">${
        q.change_rate > 0 ? "+" : ""}${Number(q.change_rate).toFixed(2)}%</span> · 거래대금 ${compactWon(q.trade_value || 0)}원` : esc(it.note);
      const over = q && cap && q.price > cap ? ' · <span class="warn">1주가 상한 초과</span>' : "";
      return `<label class="uni-item"><input type="checkbox" value="${esc(it.code)}"${selected.has(it.code) ? " checked" : ""}>
        <span><span class="nm">${esc(it.name)} <span class="muted small">${esc(it.code)}</span></span>
        <span class="sub">${quote}${over}</span></span></label>`;
    }).join("")}</div></div>`).join("");
  for (const cb of $("universeList").querySelectorAll("input")) cb.onchange = () => { updateUniCount(); trackChanges(); };
  updateUniCount();
}
function selectedUniverse() {
  return [...$("universeList").querySelectorAll("input:checked")].map((cb) => cb.value);
}
function customRowCount() {
  return [...$("watchRows").children].filter((r) => r.querySelector("input").value.trim()).length;
}
function updateUniCount() {
  const n = selectedUniverse().length + customRowCount();
  const max = universe.max_watchlist || 10;
  const demo = lastStatus && !lastStatus.is_real;
  const c = $("uniCount");
  c.textContent = `· ${n}/${max}개 선택${demo && n > 3 ? " (모의투자는 3개 이하 권장 - 호출 한도가 낮음)" : ""}`;
  c.classList.toggle("over", n > max || n === 0);
  const k = customRowCount();
  $("customCount").textContent = k ? `(${k}개)` : "";
}
async function loadUniverseQuotes() {
  const btn = $("btnLoadQuotes");
  btn.disabled = true; btn.textContent = "불러오는 중…";
  try {
    const r = await api("/api/universe/quotes?force=1", { timeoutMs: 90000 });  // 현재가 20회 (모의 약 10초)
    uniQuotes = r.quotes || {};
    const keep = new Set(selectedUniverse());
    renderUniverse(keep);
    $("uniMeta").textContent = `${universe.verified} · 시세 ${hm(r.fetched_at)} 기준 (거래대금은 오늘 누적)`;
  } catch (e) {
    $("uniMeta").textContent = `시세를 불러오지 못했습니다: ${e.message}`;
  } finally { btn.disabled = false; btn.textContent = "현재가·거래대금 불러오기"; }
}

// ── 탭 ──
function showTab(name) {
  for (const b of document.querySelectorAll(".dlg-tabs [data-tab]")) {
    const on = b.dataset.tab === name;
    b.classList.toggle("active", on);
    b.setAttribute("aria-selected", on ? "true" : "false");
  }
  for (const p of document.querySelectorAll(".tab-panel")) p.hidden = p.dataset.panel !== name;
}
function tabOf(el) { return el.closest(".tab-panel")?.dataset.panel; }

// ── 조건부 칸: 지금 설정에서 쓰지 않는 칸은 흐리게 (값은 그대로 저장) ──
function applyWhen() {
  const f = $("settingsForm").elements;
  const scalp = f.strategy.value === "scalp";
  const cond = {
    scalp, swing: f.strategy.value === "swing_rsi", alloc: f.strategy.value === "alloc",
    momentum: scalp && f.scalp_mode.value === "momentum",
    reversion: scalp && f.scalp_mode.value === "reversion",
    vol: scalp && Number(f.scalp_vol_window_min.value) > 0,
    adds: scalp && f.scalp_mode.value === "momentum" && Number(f.scalp_max_adds.value) > 0,
    regime: scalp && (Number(f.scalp_regime_day_pct.value) > 0 || Number(f.scalp_regime_hour_pct.value) > 0),
  };
  cond.ref = scalp && (cond.regime || f.scalp_stance.checked);  // 시장 기준 종목: 하락 국면·시장 스탠스 공용
  for (const n of document.querySelectorAll("[data-when]")) n.classList.toggle("inactive", !cond[n.dataset.when]);
  for (const n of document.querySelectorAll("[data-when-not]")) n.hidden = cond[n.dataset.whenNot];
}

// ── 변경 추적: 연 시점 값과 비교해 바뀐 칸 표시, 탭 배지, 저장 전 요약 ──
let initialValues = {};
let initialWatch = "";
function fieldValue(el) { return el.type === "checkbox" ? el.checked : String(el.value).trim(); }
function fieldLabel(el) {
  const label = el.closest("label");
  if (!label) return el.name;
  const text = [...label.childNodes].filter((n) => n.nodeType === Node.TEXT_NODE).map((n) => n.textContent).join(" ").trim();
  return text.replace(/\s+/g, " ") || el.name;
}
function watchKey() {
  const rows = [...$("watchRows").children].map((r) => [...r.querySelectorAll("input")].map((i) => i.value.trim()))
    .filter(([code]) => code);
  return JSON.stringify([selectedUniverse().sort(), rows]);
}
// rotation 이면 변동성·공분산 칸은 쓰지 않는다는 안내 (폼의 현재 선택 기준)
function syncRotationHint() {
  const sel = $("settingsForm").elements.alloc_signal;
  $("allocRotationHint").hidden = !(sel && sel.value === "rotation");
}
function snapshotForm() {
  const f = $("settingsForm");
  syncRotationHint();
  initialValues = Object.fromEntries(ALL_FIELDS.filter((k) => f.elements[k]).map((k) => [k, fieldValue(f.elements[k])]));
  initialWatch = watchKey();
}
function trackChanges() {
  const f = $("settingsForm");
  syncRotationHint();
  const changes = [];
  const perTab = {};
  for (const k of ALL_FIELDS) {
    const e = f.elements[k];
    if (!e) continue;
    const now = fieldValue(e), was = initialValues[k];
    const changed = now !== was;
    e.classList.toggle("changed", changed);
    if (changed) {
      const show = (v) => (typeof v === "boolean" ? (v ? "켬" : "끔") : v === "" ? "(빈 값)" : v);
      changes.push(`${fieldLabel(e)} ${show(was)} → ${show(now)}`);
      const t = tabOf(e); perTab[t] = (perTab[t] || 0) + 1;
    }
  }
  if (watchKey() !== initialWatch) { changes.unshift("관심종목"); perTab.basic = (perTab.basic || 0) + 1; }
  for (const b of document.querySelectorAll(".dlg-tabs [data-tab]")) {
    const n = perTab[b.dataset.tab] || 0, badge = b.querySelector(".badge");
    badge.hidden = !n; badge.textContent = n;
  }
  const box = $("changeSummary");
  box.textContent = changes.length
    ? `변경 ${changes.length}개: ${changes.slice(0, 4).join(" · ")}${changes.length > 4 ? ` 외 ${changes.length - 4}개` : ""}`
    : "바뀐 값 없음";
  box.classList.toggle("has-changes", changes.length > 0);
  applyWhen();
  return changes.length;
}

// 프리셋: 폼에 값만 채운다 (저장은 사용자가 확인 후 '저장')
let presetList = [];
let loadedPairs = {};  // 설정 창을 열 때의 짝 (직접 입력 행에 없는 짝 유지용)
function renderPresets(current) {
  $("presetCurrent").textContent = current
    ? `· 현재 ${presetList.find((p) => p.key === current)?.label || current}` : "· 현재 사용자 정의";
  $("presetGrid").innerHTML = presetList.map((p) =>
    `<button type="button" class="preset-btn${p.key === current ? " active" : ""}" data-key="${esc(p.key)}"
       title="${esc(p.inspired_by)}"><b>${esc(p.label)}</b><span>${esc(p.summary)}</span></button>`).join("");
  for (const b of $("presetGrid").querySelectorAll(".preset-btn")) b.onclick = () => applyPreset(b.dataset.key);
  $("presetNote").textContent = "";
}
function applyPreset(key) {
  const p = presetList.find((x) => x.key === key);
  if (!p) return;
  const f = $("settingsForm");
  let filled = 0;
  for (const [k, v] of Object.entries(p.values)) {
    const e = f.elements[k];
    if (!e) continue;
    if (e.type === "checkbox") { if (e.checked !== !!v) { e.checked = !!v; filled++; } }
    else if (String(e.value) !== String(v)) { e.value = v; filled++; }
  }
  for (const b of $("presetGrid").querySelectorAll(".preset-btn")) b.classList.toggle("active", b.dataset.key === key);
  trackChanges();
  $("presetNote").textContent = filled
    ? `${p.label} (${p.inspired_by}) 값 ${filled}개를 채웠습니다. 탭의 숫자 표시와 아래 요약을 확인하고 저장하세요.`
    : `${p.label} 값과 이미 같습니다.`;
}

async function openSettings() {
  const [{ settings }, pr, uni] = await Promise.all([api("/api/settings"), api("/api/presets").catch(() => null),
    api("/api/universe").catch(() => null)]);
  presetList = pr?.presets || [];
  if (uni) universe = uni;
  loadedPairs = settings.pairs || {};
  const f = $("settingsForm");
  const ceiling = lastStatus?.max_order_ceiling || 0;
  $("ceilHint").textContent = ceiling ? `(최대 ${won(ceiling)}${lastStatus?.is_real ? "" : ", 0=제한 없음"})`
    : (lastStatus?.is_real ? "" : "(0=제한 없음)");
  if (ceiling) f.elements.max_order_amount.max = ceiling; else f.elements.max_order_amount.removeAttribute("max");
  f.elements.max_order_amount.min = lastStatus?.is_real ? 10000 : 0;
  savedCap = settings.max_order_amount || 0;
  savedSettings = settings;
  const syncCap = () => {
    const cap = parseInt(f.elements.max_order_amount.value, 10) || 0;
    $("capHint").textContent = cap ? `(상한 ${won(cap)} 이하)` : "";
    if (cap) f.elements.scalp_order_amount.max = cap; else f.elements.scalp_order_amount.removeAttribute("max");
  };
  f.elements.max_order_amount.oninput = syncCap;
  $("watchRows").innerHTML = "";
  const pairs = settings.pairs || {};
  const inUni = uniCodes();
  for (const [c, n] of Object.entries(settings.watchlist)) {
    if (!inUni.has(c)) $("watchRows").appendChild(watchRow(c, n, pairs[c] || ""));
  }
  $("customBox").open = $("watchRows").children.length > 0;
  for (const k of [...FLOAT_FIELDS, ...INT_FIELDS, ...STR_FIELDS]) {
    if (f.elements[k] && settings[k] != null) f.elements[k].value = settings[k];
  }
  for (const k of BOOL_FIELDS) if (f.elements[k]) f.elements[k].checked = !!settings[k];
  syncCap();
  renderUniverse(new Set(Object.keys(settings.watchlist)));
  $("uniMeta").textContent = universe.verified || "";
  renderPresets(pr?.current || null);
  $("settingsError").textContent = "";
  snapshotForm();
  trackChanges();
  showTab("basic");
  $("settingsDlg").showModal();
  document.activeElement?.blur();  // 첫 프리셋 버튼에 포커스 테두리가 생겨 '선택됨'처럼 보이지 않게
}

// 서버가 알려 준 오류 필드(X-Error-Field)의 탭을 열고 칸에 포커스. 관심종목 오류는 기본 탭의 후보 목록으로
function focusErrorField(err) {
  const f = $("settingsForm");
  const name = err.field || ALL_FIELDS.find((k) => err.message.includes(k));
  if (name === "watchlist") { showTab("basic"); $("universeList").scrollIntoView({ block: "nearest" }); return; }
  const e = name && f.elements[name];
  if (!e) return;
  showTab(tabOf(e));
  e.focus();
}

async function saveSettings(ev) {
  ev.preventDefault();
  const f = $("settingsForm");
  const watchlist = {};
  for (const code of selectedUniverse()) watchlist[code] = universe.items.find((i) => i.code === code)?.name || code;
  const pairsOut = {};
  for (const row of $("watchRows").children) {
    const [c, n, pr] = row.querySelectorAll("input");
    const code = c.value.trim().toUpperCase();
    if (!code) continue;
    watchlist[code] = n.value.trim();
    if (pr.value.trim()) pairsOut[code] = pr.value.trim().toUpperCase();
  }
  // 직접 입력 행이 아닌 종목의 기존 짝은 둘 다 아직 선택돼 있으면 유지
  for (const [a, b] of Object.entries(loadedPairs)) {
    if (!(a in pairsOut) && !Object.values(pairsOut).includes(a) && a in watchlist && b in watchlist) pairsOut[a] = b;
  }
  const body = { watchlist, pairs: pairsOut };
  for (const k of STR_FIELDS) body[k] = f.elements[k].value;
  for (const k of BOOL_FIELDS) body[k] = f.elements[k].checked;
  const bad = [];
  for (const k of [...FLOAT_FIELDS, ...INT_FIELDS]) {
    const e = f.elements[k], v = Number(e.value);
    const ok = e.value.trim() !== "" && Number.isFinite(v) && (!INT_FIELDS.includes(k) || Number.isInteger(v));
    if (!ok) bad.push(e);
    body[k] = v;
  }
  if (bad.length) {
    $("settingsError").textContent = `숫자를 확인하세요: ${bad.map(fieldLabel).join(", ")}`;
    showTab(tabOf(bad[0])); bad[0].focus();
    return;
  }
  if (lastStatus?.is_real) {  // 실전 확인 문구 (서버가 같은 규칙으로 다시 검사)
    const old = savedSettings, need = [];
    if (body.max_order_amount > savedCap) need.push([`1회 주문 상한 ${won(savedCap)} → ${won(body.max_order_amount)}`, "상한 변경"]);
    if (body.alloc_max_order_amount > (old.alloc_max_order_amount ?? Infinity)) {
      need.push([`자산배분 1회 주문 상한 ${won(old.alloc_max_order_amount)} → ${won(body.alloc_max_order_amount)}`, "상한 변경"]);
    }
    if (body.alloc_budget > (old.alloc_budget ?? Infinity)) need.push([`자산배분 예산 ${won(old.alloc_budget)} → ${won(body.alloc_budget)}`, "예산 변경"]);
    if (body.overnight_budget > (old.overnight_budget ?? Infinity)) need.push([`오버나잇 예산 ${won(old.overnight_budget)} → ${won(body.overnight_budget)}`, "예산 변경"]);
    if (body.overnight_enabled && !old.overnight_enabled) {
      need.push(["오버나잇 켜기 - 낮 초단타 + 밤 남은 돈 전체로 ETF, 120일선 위일 때만 (다음 시작부터)", "오버나잇 켜기"]);
    }
    for (const [k, label] of [["news_tilt_max_pct", "스탠스 기울기 한도"], ["news_sat_each_pct", "위성 종목당 상한"],
                              ["news_sat_max_pct", "위성 합계 상한"]]) {
      if (body[k] > (old[k] ?? Infinity)) need.push([`${label} ${old[k]} → ${body[k]}`, "스탠스 한도 변경"]);
    }
    if (body.strategy === "alloc" && old.strategy !== "alloc") {
      need.push(["전략을 자산배분으로 전환 - 킬 스위치(-3%)가 낙폭 한도로 바뀌고 오버나잇 보유합니다", "자산배분 전환"]);
    }
    if (body.alloc_signal === "rotation" && old.alloc_signal !== "rotation") {
      need.push(["자산배분 시그널을 추세 순환으로 - 늘 100% 투자, 하락장에서도 현금으로 피하지 않습니다", "순환 전환"]);
    }
    if (need.length) {
      const phrases = [...new Set(need.map(([, p]) => p))];
      const t = prompt(`⚠ 실전 계좌 설정 변경\n${need.map(([m]) => "· " + m).join("\n")}\n` +
        `계속하려면 ${phrases.map((p) => `'${p}'`).join(", ")} 을 입력하세요${phrases.length > 1 ? " (쉼표로 구분)" : ""}.`);
      if (t == null) return;
      body.confirm = t;
    }
  }
  try {
    const r = await api("/api/settings", { method: "PUT", body: JSON.stringify(body) });
    $("settingsDlg").close();
    toast(r.restart_required ? "저장했습니다. 관심종목·전략·검토기·오버나잇 켜기/종목 변경은 봇 재시작 후 적용됩니다" : "저장·적용했습니다");
    poll();
  } catch (e) { $("settingsError").textContent = e.message; focusErrorField(e); }
}
function cancelSettings() {
  const n = trackChanges();
  if (n && !confirm(`바뀐 값 ${n}개를 저장하지 않고 닫을까요?`)) return;
  $("settingsDlg").close();
}

// ─────────────────────────────────────────────────────────────
// 테마 / 폴링
// ─────────────────────────────────────────────────────────────
function applyTheme(t) {
  if (t) document.documentElement.setAttribute("data-theme", t);
  else document.documentElement.removeAttribute("data-theme");
}
function toggleTheme() {
  const cur = document.documentElement.getAttribute("data-theme")
    || (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
  const next = cur === "dark" ? "light" : "dark";
  applyTheme(next); store.set("theme", next);
  if (lastStatus) renderChart(feed.equity, lastStatus.bot.kill_switch || {}, true);
}

// 반대편(모의↔실전) 대시보드 상태 - 별도 프로세스라 /api/health 만 교차 조회
async function refreshPeer() {
  const url = lastStatus?.peer_url;
  if (!url || document.hidden) return;
  const dot = $("peerDot");
  try {
    const ctrl = new AbortController();
    const t = setTimeout(() => ctrl.abort(), 3000);
    const r = await fetch(`${url}/api/health`, { signal: ctrl.signal });
    clearTimeout(t);
    const h = await r.json();
    dot.className = "peer-dot" + (h.running ? " good" : "");
    $("tabPeer").title = `${h.label}: ${h.status} - 클릭하면 이동`;
  } catch {
    dot.className = "peer-dot off";
    $("tabPeer").title = `${lastStatus.peer_label} 대시보드가 꺼져 있습니다 (run_dashboard.bat ${lastStatus.profile === "real" ? "demo" : "real"})`;
  }
}

let polling = false;
async function poll() {
  if (polling) return;
  polling = true;
  let again = false;
  try {
    const s = await api(statusUrl(), { background: true });
    if (mergeFeed(s)) renderStatus(s); else again = true;  // 상태 초기화 → 바로 전체 다시 받기
  } catch (e) {
    $("statusIcon").className = "status-icon critical";
    setText("statusIcon", "✕");
    setText("statusLabel", "서버 연결 끊김");
    setText("statusMsg", `· ${e.message}`);
  } finally { polling = false; }
  if (again) poll();
}

function init() {
  applyTheme(store.get("theme"));
  initFolds();
  $("btnStart").onclick = startBot;
  $("btnStop").onclick = stopBot;
  $("btnKill").onclick = killSwitch;
  $("btnAllocResume").onclick = resumeAlloc;
  $("btnOvernightResume").onclick = resumeOvernight;
  $("btnSettings").onclick = () => openSettings().catch((e) => toast(e.message));
  $("btnTheme").onclick = toggleTheme;
  $("btnRefreshAccount").onclick = () => refreshAccount(true);
  $("btnAddWatch").onclick = () => { $("watchRows").appendChild(watchRow()); updateUniCount(); };
  $("btnLoadQuotes").onclick = loadUniverseQuotes;
  $("btnSaveSettings").onclick = saveSettings;
  $("btnCancelSettings").onclick = cancelSettings;
  // Esc 도 확인: keydown 에서 막는다. cancel 이벤트만 막으면 Chromium 이 연속 Esc 를 취소 불가 cancel 로 보내
  // '취소(머무르기)'를 골라도 창이 닫히고 고친 값이 사라진다. cancel 은 그 밖의 닫기 경로용으로 남긴다
  $("settingsDlg").addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") { ev.preventDefault(); ev.stopPropagation(); cancelSettings(); }
  });
  $("settingsDlg").addEventListener("cancel", (ev) => { ev.preventDefault(); cancelSettings(); });
  for (const b of document.querySelectorAll(".dlg-tabs [data-tab]")) b.onclick = () => showTab(b.dataset.tab);
  $("settingsForm").addEventListener("input", trackChanges);
  $("settingsForm").addEventListener("change", trackChanges);
  $("logWarnOnly").onchange = renderLogs;
  $("lsDays").onchange = () => refreshLogSummary();
  $("shDays").onchange = refreshShadow;
  $("btnReport").onclick = makeReport;
  $("btnNewsOff").onclick = () => newsOverride(true);
  $("btnNewsOn").onclick = () => newsOverride(false);
  const wrap = $("chartWrap");
  wrap.addEventListener("pointermove", onChartMove);
  wrap.addEventListener("pointerleave", onChartLeave);
  addEventListener("resize", () => lastStatus && renderChart(feed.equity, lastStatus.bot.kill_switch || {}));
  document.addEventListener("visibilitychange", () => {  // 탭으로 돌아오면 밀린 것부터
    if (!document.hidden) { poll(); refreshLogs(); for (const f of Object.values(FOLDS)) f(); }
  });

  // 펼친 칸은 initFolds 의 toggle 이벤트가 조회한다. 오류 건수 배지는 접혀 있어도 처음 한 번 + 5분마다
  poll(); refreshAccount(); refreshLogs(); refreshLogSummary(true); refreshNews();
  setTimeout(refreshPeer, 1500);
  setInterval(refreshPeer, 10000);
  setInterval(() => { refreshLogSummary(); refreshShadow(); }, 30000);
  setInterval(() => { if (!document.hidden) refreshNews(); }, 30000);  // 상태 배지 때문에 접혀 있어도 (파일 읽기뿐)
  setInterval(() => { if (!document.hidden && !$("foldErrors").open) refreshLogSummary(true); }, 300000);
  let lastPoll = 0;
  setInterval(() => {
    if (!document.hidden || Date.now() - lastPoll > 10000) { lastPoll = Date.now(); poll(); }
  }, 2000);
  setInterval(() => { if (!document.hidden) refreshLogs(); }, 3000);
  setInterval(() => { if (!document.hidden) { refreshAccount(); refreshReviews(); } }, 15000);
}
document.addEventListener("DOMContentLoaded", init);
