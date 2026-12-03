// 대시보드 app.js 의 자산배분 표(renderAlloc)를 가짜 DOM 에서 돌려 보는 점검 (tests/test_dashboard_alloc.py 가 부른다).
//   node tests/js/alloc_rotation_check.js dashboard/static/app.js
// 확인: rotation 이면 결정일·모멘텀·순위가 나오고 추세 모드는 ●○ 그대로, 종목 이름의 HTML 은 글자로.
//       모드는 계획의 것 (계획 전·signal 이 없는 예전 계획은 설정).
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

const A = "069500", B = "133690";
function status(signal, plan) {
  return {
    running: false, server_time: "2026-11-02T10:00:00+09:00", is_real: false,
    settings: { strategy: "alloc", alloc_signal: signal, alloc_assets: `${A},${B}`, alloc_cash_code: "", alloc_vol_target_pct: 10,
                alloc_band_pct: 5, alloc_exec_time: "15:10" },
    bot: { status: "stopped", alerts: [], stocks: [], kill_switch: {}, alloc: { plan, last_result: {}, satellites: {} } },
  };
}
function render(s) {
  ctx.__s = s;
  vm.runInContext("renderAlloc(__s)", ctx);
  return { info: els.allocInfo.textContent, body: els.allocBody.innerHTML };
}

const NAMES = { [A]: "<b>KODEX</b> 200", [B]: "나스닥" };
const ROT = {
  signal: "rotation", decided_on: "2026-10-30", last_bar: "2026-11-01", names: NAMES, signals: {},
  momentum: { [A]: { m63: 0.0421, m126: 0.1, m252: -0.05, blend: 0.0307 }, [B]: { m63: 0.01, m126: 0.02, m252: 0.03, blend: 0.02 } },
  rank: { [A]: 1, [B]: 2 }, scores: { [A]: 0.0307, [B]: 0.02 }, weights: { [A]: 0.5, [B]: 0.5 },
};
let r = render(status("rotation", ROT));
assert(r.info.includes("rotation · 상위 2 · 결정 2026-10-30 종가"), r.info);
assert(r.info.includes("폭 5%p") && r.info.includes("실행 15:10"), r.info);
assert(r.body.includes("3개월 4.2%") && r.body.includes("6개월 10.0%") && r.body.includes("12개월 -5.0%"), r.body);
assert(r.body.includes("#1") && r.body.includes("평균 3.1%"), r.body);
assert(r.body.includes("&lt;b&gt;KODEX&lt;/b&gt; 200") && !r.body.includes("<b>KODEX"), r.body);
assert(!r.body.includes("●"), r.body);
// 계획 전
r = render(status("rotation", {}));
assert(r.info.includes("rotation") && r.info.includes("계획 전"), r.info);

const MA = { signal: "ma120", last_bar: "2026-11-01", names: NAMES, signals: { [A]: { ma120: 1 }, [B]: { ma120: 0 } },
             momentum: {}, rank: {}, scores: { [A]: 1, [B]: 0 }, weights: { [A]: 0.5, [B]: 0 } };
r = render(status("ma120", MA));
assert(r.body.includes("●") && r.body.includes("○") && !r.body.includes("3개월"), r.body);
assert(r.info.includes("변동성 10%") && r.info.includes("2026-11-01 종가 기준"), r.info);
// 모드를 바꾼 날: 표·정보 줄은 설정이 아니라 계획(그날 재조정이 따르는 것)의 모드를 따른다
r = render(status("rotation", MA));
assert(r.body.includes("●") && r.body.includes("○") && !r.body.includes("3개월") && !r.body.includes("#1"), r.body);
assert(r.info.startsWith("ma120 · 변동성 10%") && r.info.includes("2026-11-01 종가 기준") && !r.info.includes("결정"), r.info);
r = render(status("ma120", ROT));
assert(r.body.includes("3개월 4.2%") && r.body.includes("#1") && r.body.includes("평균 3.1%") && !r.body.includes("●"), r.body);
assert(r.info.includes("rotation · 상위 2 · 결정 2026-10-30 종가") && !r.info.includes("변동성"), r.info);
console.log("OK");
