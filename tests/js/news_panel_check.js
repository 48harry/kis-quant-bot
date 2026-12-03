// 대시보드 app.js 의 '뉴스 스탠스' 칸·자산배분 위성 행을 가짜 DOM 에서 돌려 보는 점검 (tests/test_dashboard_news.py 가 부른다).
//   node tests/js/news_panel_check.js dashboard/static/app.js
// 확인: 파일 유래 문자열 이스케이프, 링크는 http(s):// 일 때만, 막대 위치(el.style), 버튼 표시, "-0.0" 안 보임, 위성 행·대상 밖 보유 계산.
// 브라우저가 아니라서 레이아웃·CSP 는 보지 못한다 (그건 화면에서 직접).
"use strict";
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[2], "utf8");
const els = {};
function mk(id) {
  return {
    id, textContent: "", innerHTML: "", hidden: false, className: "", disabled: false, dataset: {}, style: {}, open: true,
    classList: { _s: new Set(), toggle(c, on) { if (on) this._s.add(c); else this._s.delete(c); }, contains(c) { return this._s.has(c); } },
    // .news-fill 만 흉내: innerHTML 에서 data-v 를 뽑아 style 을 받을 객체로 돌려준다
    querySelectorAll() {
      const out = [];
      for (const m of this.innerHTML.matchAll(/<i class="news-fill[^"]*" data-v="([^"]*)"><\/i>/g)) out.push({ dataset: { v: m[1] }, style: {} });
      this._fills = out;
      return out;
    },
  };
}
const document = { hidden: false, getElementById(id) { return els[id] || (els[id] = mk(id)); }, addEventListener() {} };
const ctx = vm.createContext({
  document, console, localStorage: { getItem() { return null; }, setItem() {} }, fetch: async () => { throw new Error("no"); },
  AbortController, setTimeout, clearTimeout, setInterval() {}, addEventListener() {}, Date, URL, Blob: class {}, prompt() { return null; },
  window: {},
});
vm.runInContext(src, ctx);
const run = (code) => vm.runInContext(code, ctx);

// 1. 링크 규칙: http(s):// 로 시작할 때만 <a>, 아니면 이스케이프한 글자
const links = run(`[
  newsLink("javascript:alert(1)", "<img src=x onerror=alert(1)>"),
  newsLink("JAVASCRIPT:alert(1)", "x"),
  newsLink(" javascript:alert(1)", "x"),
  newsLink("data:text/html,<script>alert(1)</script>", "x"),
  newsLink("HTTP://example.com/a?b=1&c=\\"2\\"", "T"),
  newsLink("https://example.com", "ok"),
  newsLink(null, "none"),
  newsLink(undefined, "<b>u</b>"),
  newsLink("//evil.com", "x"),
  newsLink("http:/evil", "x"),
]`);
assert(!links[0].includes("<a") && links[0].includes("&lt;img src=x onerror=alert(1)&gt;"));
for (const i of [1, 2, 3, 6, 7, 8, 9]) assert(!links[i].includes("<a"), `link ${i}`);
assert(links[4].startsWith('<a href="HTTP://example.com/a?b=1&amp;c=&quot;2&quot;" target="_blank" rel="noopener noreferrer">T</a>'));
assert.strictEqual(links[5], '<a href="https://example.com" target="_blank" rel="noopener noreferrer">ok</a>');

// 2. 사건 HTML: 제목·요약·이유·출처·등급 값 어디에 태그가 들어 있어도 글자로만
const evil = "<img src=x onerror=alert(1)>";
const html = run(`newsEventHtml(${JSON.stringify({
  id: "a", title: evil, summary: "<script>alert(2)</script>", status: "active", factors: { geopolitics: 1, oil: -1 },
  severity: { grade: "high", why: "\"><svg onload=alert(3)>" }, persistence: { grade: "weeks", why: "w" },
  outlook: { grade: "<b>x</b>", why: "o" }, priced_in: { grade: "not_yet", why: "p" },
  evidence: [{ title: evil, source: "<i>S</i>", url: "javascript:alert(1)", published_at: "2026-10-23T06:10:00+09:00" },
    { title: "t2", source: "Reuters", url: "https://example.com/x", published_at: null }],
})}, { factors: { geopolitics: "지정학", oil: "유가" }, grades: { severity: { high: "높음" }, persistence: { weeks: "수주" }, outlook: {}, priced_in: { not_yet: "아직" } } })`);
assert(!/<img|<script|<svg|<b>|<i>S/.test(html), "unescaped tag");
assert(!html.includes('href="javascript'), "js link");
assert(html.includes("&lt;img src=x onerror=alert(1)&gt;") && html.includes("지정학 ▲") && html.includes("유가 ▼"));
assert(html.includes("심각성 높음") && html.includes("지속성 수주") && html.includes("전개 &lt;b&gt;x&lt;/b&gt;"));
assert(html.includes('<a href="https://example.com/x" target="_blank" rel="noopener noreferrer">t2</a>'));

// 3. renderNews: 막대 위치·버튼·텍스트
const stance = {
  created_at: "2026-10-23T09:14:05+09:00", source: "scheduled", summary: "총평 <b>x</b>",
  window: { start: "2026-10-22T15:30:00+09:00", end: "2026-10-23T09:13:00+09:00" },
  events: [{ id: "a", title: "T", summary: "", status: "active", factors: { geopolitics: 1 }, severity: { grade: "high", why: "w" },
    persistence: { grade: "weeks", why: "w" }, outlook: { grade: "escalating", why: "w" }, priced_in: { grade: "not_yet", why: "w" }, evidence: [] }],
};
const labels = {
  factors: { geopolitics: "지정학", oil: "유가", us_market: "미국 증시", rates: "금리", krw: "원/달러", korea: "한국" },
  grades: { severity: { high: "높음" }, persistence: { weeks: "수주" }, outlook: { escalating: "확대 우려" }, priced_in: { not_yet: "아직" } },
  status: {},
};
const G = { geopolitics: 1.95, oil: 1.95, us_market: 0, rates: -0.04, krw: -2.5, korea: 0 };
const base = {
  status: "active", status_label: "적용 중", reason: "", enabled: true, override: false, stance, alloc: G, preview: "골드 +3.5%p",
  satellites: {}, labels,
};
ctx.__n = base;
run("renderNewsBadge(__n); renderNews(__n)");
assert.strictEqual(els.newsBadge.textContent, "적용 중");
assert.strictEqual(els.newsBadge.className, "news-badge on");
assert.strictEqual(els.btnNewsOff.hidden, false);
assert.strictEqual(els.btnNewsOn.hidden, true);
assert.strictEqual(els.newsSummary.textContent, "총평 <b>x</b>"); // textContent 라 글자 그대로
const fills = els.newsFactors._fills;
assert.strictEqual(fills.length, 6); // 자산배분 G 한 열 (초단타 F 열 없음 - 2026-10-29 뉴스는 자산배분 전용)
assert.strictEqual(fills[0].style.left, "50%"); // geopolitics G +1.95 → 가운데에서 오른쪽으로 39%
assert(Math.abs(parseFloat(fills[0].style.width) - 39) < 0.01);
assert.strictEqual(fills[4].style.left, "0%"); // krw G -2.5 → 왼쪽 끝까지 폭 50%
assert.strictEqual(fills[4].style.width, "50%");
assert(!els.newsFactors.innerHTML.includes('val">-0.0'), "negative zero shown");
assert(els.newsFactors.innerHTML.includes('val">0.0'));
assert(els.newsFactors.innerHTML.includes("<span>지정학</span>"));
assert(!els.newsFactors.innerHTML.includes("초단타") && !("newsScalp" in els), "초단타 줄·열 없음");
assert(els.newsPreview.textContent.includes("다음 재조정(15:10)에 반영: 골드 +3.5%p"));
assert.strictEqual(els.newsFactors.classList.contains("dim"), false);

// 4. 오늘 끔: 버튼 전환, 적용 안 됨 표시
ctx.__n = { ...base, status: "disabled_today", status_label: "오늘 끔", override: true };
run("renderNewsBadge(__n); renderNews(__n)");
assert.strictEqual(els.btnNewsOff.hidden, true);
assert.strictEqual(els.btnNewsOn.hidden, false);
assert(els.newsPreview.textContent.includes("미리보기 (적용 안 됨)"));
assert(els.newsMeta.textContent.includes("지금은 적용 안 됨"));
assert.strictEqual(els.newsFactors.classList.contains("dim"), true);
assert.strictEqual(els.newsBadge.className, "news-badge warn");

// 5. 설정 꺼짐: 끄기 버튼 숨김. 없음: 막대 대신 안내
ctx.__n = { ...base, status: "disabled", status_label: "설정 꺼짐", enabled: false };
run("renderNews(__n)");
assert.strictEqual(els.btnNewsOff.hidden, true);
assert.strictEqual(els.btnNewsOn.hidden, true);
ctx.__n = { ...base, status: "none", status_label: "없음", stance: null, alloc: {}, preview: null };
run("renderNewsBadge(__n); renderNews(__n)");
assert(els.newsFactors.innerHTML.includes("반영할 스탠스가 없습니다"));
assert(els.newsEvents.innerHTML.includes("스탠스 없음"));
assert.strictEqual(els.newsHead.textContent, "");
assert.strictEqual(els.btnNewsOff.hidden, false);

// 6. 사유(파일 유래 가능)는 글자 그대로
ctx.__n = { ...base, status: "invalid", status_label: "형식 오류", reason: "<img src=x onerror=1> 사유", stance: null, alloc: {} };
run("renderNews(__n)");
assert.strictEqual(els.newsReason.hidden, false);
assert.strictEqual(els.newsReason.textContent, "형식 오류: <img src=x onerror=1> 사유");

// 7. 자산배분 표: 위성 행 + 대상 밖 보유 계산에서 위성 제외
const s = {
  settings: { alloc_assets: "069500,132030", alloc_cash_code: "", alloc_signal: "ma120", alloc_vol_target_pct: 12, alloc_band_pct: 5, alloc_exec_time: "15:10" },
  bot: { status: "running", alloc: {
    plan: { names: { "069500": "KODEX 200", "132030": "골드<b>" }, weights: { "069500": 0.5, "132030": 0.5 }, scores: {}, signals: {}, last_bar: "2026-10-22" },
    satellites: { "449450": "PLUS K방산", "261220": "KODEX WTI원유선물(H)" },
    last_result: { status: "done", day: "2026-10-23", budget: 1000000, target: { "069500": 3, "132030": 4, "449450": 5, "261220": 0 },
      weights: { "069500": 0.4, "132030": 0.4, "449450": 0.05, "261220": 0 } } } },
};
ctx.__s = s;
run(`account = { deposit: { total_eval: 1000000 }, holdings: [
  { stock_code: "069500", stock_name: "KODEX 200", quantity: 3, eval_amount: 300000 },
  { stock_code: "449450", stock_name: "PLUS K방산", quantity: 0, eval_amount: 0 },
  { stock_code: "261220", stock_name: "원유", quantity: 2, eval_amount: 100000 },
  { stock_code: "229200", stock_name: "대상 밖", quantity: 1, eval_amount: 100000 } ] }`);
run("renderAlloc(__s)");
const rows = els.allocBody.innerHTML;
assert(rows.includes("PLUS K방산") && rows.includes("KODEX WTI원유선물(H)"), "위성 행 (목표 5주 / 보유 2주)");
assert(rows.includes("5.0%"), "목표 % 는 마지막 재조정의 weights");
assert(rows.includes("골드&lt;b&gt;"));
assert(rows.includes("11.1%"), "위성은 대상 밖 보유에서 빠진다 (100000 / (1000000 - 100000))");
s.bot.alloc.satellites = {}; // 뉴스를 끈 계좌: 위성 행 없음, 위성 보유는 대상 밖
run("renderAlloc(__s)");
assert(!els.allocBody.innerHTML.includes("PLUS K방산"));
console.log("OK");
