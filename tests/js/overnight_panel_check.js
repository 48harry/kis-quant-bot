// 대시보드 app.js 의 오버나잇 카드(renderOvernight)·경고 칩(computeAlerts)을 가짜 DOM 에서 돌려 보는 점검
// (tests/test_dashboard_overnight.py 가 부른다).
//   node tests/js/overnight_panel_check.js dashboard/static/app.js
// 확인: 정지면 사유 글자와 재개 버튼(봇이 멈춰 있을 때만 - 실행 중 재개는 409), dry run·정지·상태 파일 깨짐 칩,
// 꺼짐·자산배분이면 카드·칩 없음, 종목 이름·정지 사유의 HTML 은 글자로. 브라우저가 아니라 레이아웃은 보지 못한다.
"use strict";
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[2], "utf8");
const els = {};
function mk(id) {
  return {
    id, textContent: "", innerHTML: "", hidden: false, className: "", disabled: false, dataset: {}, style: {}, open: true,
    classList: { toggle() {}, contains() { return false; } }, querySelectorAll() { return []; },
  };
}
const document = { hidden: false, getElementById(id) { return els[id] || (els[id] = mk(id)); }, addEventListener() {} };
const ctx = vm.createContext({
  document, console, localStorage: { getItem() { return null; }, setItem() {} }, fetch: async () => { throw new Error("no"); },
  AbortController, setTimeout, clearTimeout, setInterval() {}, addEventListener() {}, Date, URL, Blob: class {}, prompt() { return null; },
  window: {},
});
vm.runInContext(src, ctx);

const NOW = "2026-10-30T15:20:00+09:00";
function status({ enabled = true, strategy = "scalp", running = false, dry = false, o = {} } = {}) {
  return {
    running, server_time: NOW, is_real: false,
    settings: {
      strategy, overnight_enabled: enabled, overnight_codes: "102110", overnight_budget: 1000000,
      overnight_max_drawdown_pct: 15, overnight_dry_run: dry, daily_loss_limit: 0, scalp_max_spread_pct: 0.04,
      scalp_regime_ref: "069500", scalp_stance: false,
    },
    bot: { status: running ? "running" : "stopped", status_since: NOW, strategy, alerts: [], stocks: [], kill_switch: {},
           overnight: o },
  };
}
function render(s) {
  ctx.__s = s;
  vm.runInContext("renderOvernight(__s)", ctx);
  return { panel: els.overnightPanel.hidden, button: els.btnOvernightResume.hidden, body: els.overnightBody.innerHTML,
           info: els.overnightInfo.textContent };
}
function chips(s) {
  ctx.__s = s;
  // 다른 realm(vm) 의 배열이라 JSON 으로 이쪽 배열로 옮겨 비교한다
  return JSON.parse(JSON.stringify(vm.runInContext("computeAlerts(__s)", ctx).filter(([, t]) => t.includes("오버나잇"))));
}

const HALTED = {
  codes: ["102110"], names: { 102110: "<b>TIGER</b> 200" }, held: { 102110: 10 }, cum_pnl: -160000, peak_pnl: 0,
  drawdown: 16, dd_limit: 15, halted: true, halt_reason: "누적 -160,000원 <script>", dry_run: false, broken: false,
  last_sell: { status: "done", sold: { 102110: 10 }, proceeds: 840000, pnl: -160000, left: {} }, last_buy: null,
};

// 1. 정지 + 봇 멈춤: 카드·재개 버튼 보임, 사유·이름은 글자로
let r = render(status({ o: HALTED }));
assert.strictEqual(r.panel, false);
assert.strictEqual(r.button, false);
assert(r.body.includes("누적 -160,000원 &lt;script&gt;"), r.body);
assert(r.body.includes("&lt;b&gt;TIGER&lt;/b&gt; 200 10주") && !r.body.includes("<b>TIGER"), r.body);
assert(r.body.includes("16.0% / 한도 15.0%"), r.body);
assert(r.body.includes("지난밤") && r.body.includes("160,000원"), r.body);
// 2. 정지라도 봇이 돌면 재개 버튼 숨김 (실행 중 재개는 서버가 409 - 정지한 뒤)
assert.strictEqual(render(status({ o: HALTED, running: true })).button, true);
// 3. 칩: 정지는 경고(사유 포함), 깨짐은 경고, dry run 은 정보
let c = chips(status({ o: HALTED }));
assert.strictEqual(c.length, 1);
assert.strictEqual(c[0][0], "warning");
assert(c[0][1].includes("오버나잇 낙폭 한도 정지") && c[0][1].includes("누적 -160,000원 <script>"), c[0][1]);
c = chips(status({ o: { broken: true } }));
assert.deepStrictEqual(c.map(([lvl]) => lvl), ["warning"]);
assert(c[0][1].includes("상태 파일이 깨져"), c[0][1]);
assert.deepStrictEqual(chips(status({ dry: true })),
  [["info", "오버나잇 dry run - 주문하지 않고 계획만 기록합니다 (설정 › 초단타 › 오버나잇)"]]);
// 4. 꺼짐·자산배분: 카드 숨김, 칩 없음 (옛 스냅샷이 정지를 들고 있어도)
assert.strictEqual(render(status({ enabled: false, o: HALTED })).panel, true);
assert.strictEqual(render(status({ strategy: "alloc", o: HALTED })).panel, true);
assert.deepStrictEqual(chips(status({ enabled: false, dry: true, o: HALTED })), []);
assert.deepStrictEqual(chips(status({ strategy: "alloc", dry: true, o: HALTED })), []);
// 5. 정상: 지난밤 손익·오늘 매수(일부·못 산 몫·사유)·누적, 재개 버튼 없음
const OK = {
  codes: ["102110"], names: { 102110: "TIGER 200" }, held: { 102110: 7 }, cum_pnl: 9663, peak_pnl: 9663, drawdown: 0,
  dd_limit: 15, halted: false, halt_reason: "", dry_run: false, broken: false,
  last_sell: { status: "done", sold: { 102110: 10 }, proceeds: 959950, pnl: 9663.4, left: {} },
  last_buy: { status: "partial", budget: 1000000, targets: { 102110: 10 }, bought: { 102110: 7 }, cost: 665035,
              left: { 102110: 3 }, notes: { 102110: "스프레드 0.62%" } },
};
r = render(status({ o: OK }));
assert.strictEqual(r.button, true);
assert(r.body.includes("TIGER 200 10주") && r.body.includes("9,663원"), r.body);
assert(r.body.includes("[일부]") && r.body.includes("TIGER 200 7주") && r.body.includes("665,035원"), r.body);
assert(r.body.includes("못 산 TIGER 200 3주") && r.body.includes("스프레드 0.62%"), r.body);
assert(r.info.includes("TIGER 200") && r.info.includes("1,000,000원"), r.info);
assert.deepStrictEqual(chips(status({ o: OK })), []);
// 6. dry run 결과·세션 전(스냅샷 없음)
r = render(status({ dry: true, o: { ...OK, last_sell: { status: "dry_run", held: { 102110: 10 } },
                                    last_buy: { status: "dry_run", targets: { 102110: 10 }, budget: 1000000 } } }));
assert(r.body.includes("dry run - 계획 TIGER 200 10주"), r.body);
r = render(status({ o: {} }));
assert.strictEqual(r.panel, false);
assert.strictEqual(r.button, true);
assert(r.body.includes("세션 시작 전"), r.body);
assert(r.info.includes("102110"), r.info);
console.log("OK");
