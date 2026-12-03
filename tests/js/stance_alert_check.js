// 대시보드 app.js 경고 줄(computeAlerts)의 시장 스탠스 칩을 가짜 DOM 에서 돌려 보는 점검 (tests/test_dashboard.py 가 부른다).
//   node tests/js/stance_alert_check.js dashboard/static/app.js
// 확인: 급락은 경고(신규·추가 매수 중지), 약세는 정보(1회 매수 ×0.75), 효과 없는 등급(×1)·꺼짐·정지 중·지난 날 행은 칩 없음.
// 등급은 기준 종목 행에서만 읽는다(시세가 멈춘 다른 행의 옛 등급 무시), 설정을 끄면 바로 없앤다.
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

const NOW = "2026-10-29T10:00:00+09:00";
const row = (code, name, stance, lastTick = NOW) => ({ code, name, last_tick: lastTick, pnl_today: 0, regime: false, stance });
function chips(stocks, { running = true, ref = "069500", on = true } = {}) {
  ctx.__s = {
    running, server_time: NOW, is_real: false,
    settings: { strategy: "scalp", daily_loss_limit: 0, scalp_max_spread_pct: 0.04, scalp_regime_ref: ref, scalp_stance: on },
    bot: { status: "running", status_since: NOW, strategy: "scalp", alerts: [], stocks, kill_switch: {} },
  };
  // 다른 realm(vm) 의 배열이라 JSON 으로 이쪽 배열로 옮겨 비교한다 (deepStrictEqual 은 프로토타입도 본다)
  return JSON.parse(JSON.stringify(vm.runInContext("computeAlerts(__s)", ctx).filter(([, text]) => text.includes("시장 스탠스"))));
}

const CRASH = { grade: "급락", mult: 0, day_pct: -3.1 };
const WEAK = { grade: "약세", mult: 0.75, day_pct: -1.2 };
const inverse = row("114800", "KODEX 인버스", null); // 인버스에는 적용하지 않아 행에 스탠스가 없다

// 1. 급락: 경고 하나 (종목마다 같은 값이라 한 번만), 기준 종목 이름
assert.deepStrictEqual(chips([row("069500", "KODEX 200", CRASH), row("229200", "KODEX 코스닥150", CRASH), inverse]),
  [["warning", "시장 스탠스 급락 (KODEX 200 전일 대비 -3.10%) - 신규·추가 매수 중지"]]);
// 2. 약세: 정보
assert.deepStrictEqual(chips([inverse, row("229200", "KODEX 코스닥150", WEAK), row("069500", "KODEX 200", WEAK)]),
  [["info", "시장 스탠스 약세 (KODEX 200 전일 대비 -1.20%) - 1회 매수 ×0.75"]]);
// 3. 등급은 기준 종목 행에서만 읽는다 - 다른 행은 자기 틱 때 받은 값이라 시세가 멈춘 행은 옛 등급을 들고 있다
//    (2026-10-30 리뷰: 첫 행이 10:05 에 멈춰 급락을 들고 있으면 기준 종목이 보합으로 돌아와도 경고가 남았다)
const STALE = "2026-10-29T09:40:00+09:00";
assert.deepStrictEqual(chips([row("229200", "KODEX 코스닥150", CRASH, STALE), row("069500", "KODEX 200", { grade: "보합", mult: 1, day_pct: -0.2 })]), []);
assert.deepStrictEqual(chips([row("229200", "KODEX 코스닥150", WEAK)], { ref: "" }), []);  // 기준 종목 행 없음
assert.deepStrictEqual(chips([row("229200", "KODEX 코스닥150", WEAK), row("069500", "KODEX 200", WEAK, "2026-10-28T15:19:00+09:00")]), []);
// 4. 설정을 끄면 행이 아직 옛 등급을 들고 있어도 바로 칩 없음
assert.deepStrictEqual(chips([row("069500", "KODEX 200", CRASH)], { on: false }), []);
// 5. 효과 없는 등급(보합·강세 ×1), 꺼짐(행에 스탠스 없음), 정지 중, 지난 날 행은 칩 없음
for (const grade of ["보합", "강세"]) {
  assert.deepStrictEqual(chips([row("069500", "KODEX 200", { grade, mult: 1, day_pct: 2.5 })]), []);
}
assert.deepStrictEqual(chips([row("069500", "KODEX 200", null), inverse]), []);
assert.deepStrictEqual(chips([row("069500", "KODEX 200", CRASH)], { running: false }), []);
assert.deepStrictEqual(chips([row("069500", "KODEX 200", CRASH, "2026-10-28T15:19:00+09:00")]), []);
console.log("OK");
