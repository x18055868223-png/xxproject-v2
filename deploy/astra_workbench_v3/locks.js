// Lock tracking: the list of locked contracts and, per contract, what it looked
// like when locked (t0), how it has changed since, and how the sampling went.
// The cost of the book (payout at expiry, maximum loss) is read here, after a
// contract is locked, rather than on the candidate cards.
import { h, s, get, isNum, isV2PlanId, numOrNull, usd, usdtSigned, clock, dur } from "./format.js";
import { actualExitCn } from "./execution.js";

const SIDE_CN = { put: "Put", call: "Call" };
const STATUS_CN = { active: "追踪中", expired: "已到期", stopped: "已停止" };
const STOP_CN = {
  expired: "合约到期",
  observation_stopped_not_position_close: "手动停止观察（不是平仓）",
  shadow_revoked_terminal: "AI 撤销 · 影子已退出（已停止主动追踪）",
  live_episode_settled: "实盘已结清（停止采样）",
};
const GAP_CN = {
  locked_packet_unavailable: "该时刻没有可用的冻结快照",
  locked_sampling_paused: "采样暂停",
  locked_quote_unavailable: "锁定合约报价不可用",
  locked_capture_failed: "采样失败",
  contract_expired_settlement_unverified: "合约已到期，结算结果未核实",
  close_fee_unavailable: "平仓费不可用",
  close_fee_unknown: "平仓费未知",
  close_fee_missing: "平仓费缺失",
  close_debit_missing: "平仓报价缺失",
  entry_short_missing: "锁定时短腿成交价缺失",
  entry_long_missing: "锁定时长腿成交价缺失",
  short_mark_missing: "短腿标记价缺失",
  long_mark_missing: "长腿标记价缺失",
  quantity_missing: "数量缺失",
  // near expiry a deep OTM leg often has no book at all; holding to expiry does not need it
  long_depth_insufficient: "保护腿盘口深度不足（临近到期的深度价外期权常见，做市商撤单；持有到期不受影响）",
  short_depth_insufficient: "短腿盘口深度不足（临近到期常见；持有到期不受影响）",
  baseline_entry_after_fee_missing: "锁定时扣费后信用缺失",
  baseline_entry_credit_missing: "锁定时信用缺失",
  baseline_entry_fee_missing: "锁定时入场费缺失",
  quote_clock_missing: "报价时钟缺失",
  risk_identity_missing: "风险参考身份缺失",
  short_book_missing: "短腿盘口缺失",
  long_book_missing: "保护腿盘口缺失",
  short_book_stale: "短腿盘口已过期",
  long_book_stale: "保护腿盘口已过期",
  short_book_stale_or_future: "短腿盘口过期或时间异常",
  long_book_stale_or_future: "保护腿盘口过期或时间异常",
  short_quote_stale_at_revoke: "撤销时短腿报价已过期",
  long_quote_stale_at_revoke: "撤销时保护腿报价已过期",
  short_buyback_quote_unavailable: "撤销时无可用短腿买回报价",
  two_leg_quote_unavailable: "撤销时双腿可成交报价不可用",
  revoke_quote_missing: "撤销时报价快照缺失",
  latest_point_unavailable: "最新采样点不可用",
  missing_taker_commission: "缺少吃单费率",
  short_ask_missing: "短腿买回卖一价缺失",
  long_bid_missing: "保护腿卖出买一价缺失",
  short_book_timestamp_missing: "短腿盘口时钟缺失",
  long_book_timestamp_missing: "保护腿盘口时钟缺失",
  short_crossed_book: "短腿盘口买卖倒挂",
  long_crossed_book: "保护腿盘口买卖倒挂",
  short_book_not_open: "短腿合约未处于可交易状态",
  long_book_not_open: "保护腿合约未处于可交易状态",
  short_book_instrument_mismatch: "短腿盘口合约标识不匹配",
  long_book_instrument_mismatch: "保护腿盘口合约标识不匹配",
  leg_book_time_skew: "两腿报价时间差超限",
  leg_skew_exceeded: "两腿报价时间差超限",
  local_receipt_missing: "本地接收时钟缺失",
  local_receipt_outside_freshness: "本地接收时钟超新鲜度窗口",
  short_receipt_missing: "短腿接收时钟缺失",
  long_receipt_missing: "保护腿接收时钟缺失",
  leg_index_mismatch: "两腿指数参考价不一致",
  leg_index_missing: "指数参考价缺失",
  mark_stale: "标记价已过期",
  sample_budget_exhausted: "热样本点预算已满",
  byte_budget_exhausted: "索引字节预算已满",
  point_byte_budget_exhausted: "磁盘快照字节预算已满",
  gap_storage_exhausted: "缺口存储预算已满",
  gap_index_budget_exhausted: "缺口索引预算已满",
};
export const gapCn = (code) => {
  const base = String(code || "").split(":")[0];
  return GAP_CN[base] || (base ? "其他采样问题" : "原因未记录");
};
const ROW_STATUS_CN = {
  changed: "有变化", unchanged: "未变", same_clock: "来源未更新", stale: "数据偏旧·未确认", not_precise: "口径不同，只并列",
  missing: "两端缺失", new_fact: "锁定后才出现", latest_missing: "最新缺失", reference_only: "参考估算", unknown: "无法估算",
  not_recorded_at_lock: "锁定时未生成",
};
// A lock-time value recomputed from that point's own market facts (the WPEM layer was not composed then).
const BACKFILL_HINT = "（由锁定时市场事实重算）";
const TREND_CN = { strong_bullish_bias: "强偏多", bullish_bias: "偏多", neutral: "中性", bearish_bias: "偏空", strong_bearish_bias: "强偏空" };
const FLOW_DIR_CN = { bullish: "主动买方占优", bearish: "主动卖方占优", neutral: "均衡",
  neutral_to_bullish: "略偏主动买方", neutral_to_bearish: "略偏主动卖方" };
// Readings only, as in the fact layer (docs/opus/23 §1.1): no pinning, no tailwind / headwind.
const GAMMA_CN = { POSITIVE_GAMMA_PINNING: "正 Gamma", NEGATIVE_GAMMA_AMPLIFYING: "负 Gamma", TRANSITION: "过渡", UNKNOWN: "未知" };
const GATE_CN = { STRUCTURE_BLOCKED: "FMZ 空间门关闭（仅参考）", STRUCTURE_ELIGIBLE: "FMZ 空间门放行（仅参考）" };

const btcText = (v, d = 8) => (isNum(v) ? `${v < 0 ? "−" : ""}${Math.abs(v).toFixed(d).replace(/0+$/, "").replace(/\.$/, "") || "0"} BTC` : "—");
const signedBtc = (v, d = 8) => (isNum(v) ? `${v > 0 ? "+" : ""}${btcText(v, d)}` : "—");
const signedPct = (v, d = 2) => (isNum(v) ? `${v > 0 ? "+" : v < 0 ? "−" : ""}${Math.abs(v).toFixed(d)}%` : "—");
const fmtQty = (v) => {
  const n = numOrNull(v);
  return n === null ? "—" : n.toFixed(6).replace(/0+$/, "").replace(/\.$/, "");
};

const LIVE_MODES = new Set(["LIVE", "MAINNET"]);

export function isLiveFilledEpisode(e) {
  const le = e?.live_execution;
  if (!le || typeof le !== "object") return false;
  const mode = String(le.mode || le.env || "").trim().toUpperCase();
  if (!LIVE_MODES.has(mode)) return false;
  return (
    Number(le.ep_filled_btc) > 0
    || Number(le.es_filled_btc) > 0
    || Number(le.matched_qty_btc) > 0
    || le.has_real_fill === true
  );
}

export function isLiveEpisodeActive(e) {
  return isLiveFilledEpisode(e) && e.live_execution.cashflow_settled !== true;
}

const V2_ERA_CUTOFF_MS = 1796227200000; // 2026-12-02T16:00:00Z (daily_r16@5)

export function isV1SettledEpisode(e) {
  if (!e || typeof e !== "object" || isLiveEpisodeActive(e)) return false;
  if (e.era === "v1") return true;
  if (e.era === "v2") return false;
  const planId = e.ai_shadow?.plan_id;
  if (isV2PlanId(planId)) return false;
  if (planId && !isV2PlanId(planId)) return true;
  return isNum(e.created_at_ms) && e.created_at_ms < V2_ERA_CUTOFF_MS;
}

export function liveTrackingEpisodes(episodes) {
  return (Array.isArray(episodes) ? episodes : []).filter(isLiveFilledEpisode);
}

export function contractTitle(c = {}) {
  const side = SIDE_CN[c.side] || "价差";
  return `${side} 卖 ${usd(c.short_strike_usd)} / 买 ${usd(c.long_strike_usd)}`;
}

function liveSettledLabel(le) {
  const exit = String(le.actual_exit_reason || "").trim().toUpperCase();
  const latch = String(le.exit_latch_reason || le.revoke?.exit_latch_reason || "").trim().toUpperCase();
  const outcome = String(le.terminal_outcome || "").trim().toUpperCase();
  const exitCn = actualExitCn(exit);
  if (exitCn) return `已结清 · ${exitCn}`;
  if (!exit) {
    const latchCn = actualExitCn(latch);
    if (latchCn) return `已结清 · ${latchCn}`;
  }
  if (outcome === "EXPIRY_SETTLED") return "已结清 · 到期";
  if (outcome === "EARLY_FLAT_SETTLED") return latch ? "已结清 · 提前平仓" : "已结清 · 止盈";
  if (outcome === "ABORTED_ZERO_FILL") return "已结清 · 零成交中止";
  return "已结清";
}

function episodeState(e) {
  const le = e?.live_execution;
  if (le && typeof le === "object") {
    if (le.cashflow_settled === true) {
      const text = liveSettledLabel(le);
      return {
        text,
        tone: text.includes("REVOKE") || text.includes("强平") || text.includes("纠错") || text.includes("中止") ? "" : "ok",
        why: "",
      };
    }
    const phase = String(le.phase || "").toUpperCase();
    const shortOpen = (numOrNull(le.short_pos_btc) || 0) !== 0 || le.short_liability_cleared === false;
    const exitLatched = Boolean(le.exit_latched || le.revoke?.exit_latched || phase === "EXIT_LATCHED");
    const latchReason = le.exit_latch_reason || le.revoke?.exit_latch_reason;
    if (exitLatched && shortOpen && !le.short_liability_cleared) {
      const text = latchReason === "AI_REVOKE" ? "REVOKE 退出中"
        : latchReason === "M1_MECHANICAL" ? "M1 机械退出中"
        : latchReason === "OPERATOR_EXIT_ALL" ? "强平退出中" : "退出中";
      return { text, tone: "bad", why: "" };
    }
    const hasStage2 = Array.isArray(le.alerts) && le.alerts.some((a) => /^STAGE2_DELIVERY_FUTURE_PENDING/.test(String(a)));
    if (hasStage2) return { text: "已到期 · 交割期货待结算", tone: "warn", why: "" };
    if (phase === "EXPIRY_PENDING" || phase === "EXPIRED_PENDING_SETTLEMENT") {
      return { text: "已到期 · 待交割落账", tone: "warn", why: "" };
    }
    if (le.short_liability_cleared === true && le.inventory_cleared !== true) {
      const hold = le.residual?.status === "RESIDUAL_HOLD";
      return { text: hold ? "短腿已清 · 保护腿持有" : "短腿已清 · 回收保护腿", tone: "", why: "" };
    }
    if (le.short_liability_cleared === true && le.inventory_cleared === true) {
      return { text: "库存已清 · 待交割落账", tone: "", why: "" };
    }
    if (phase === "ENTRY") {
      const epF = numOrNull(le.ep_filled_btc) || 0;
      const esF = numOrNull(le.es_filled_btc) || 0;
      return { text: epF > 0 && esF <= 0 ? "建仓中 · 保护腿部分成交" : "建仓中", tone: "ok", why: "" };
    }
    if (phase === "TP_MANAGED" || phase === "ENTRY_CLOSED") {
      return { text: "持仓 · 止盈托管", tone: "ok", why: "" };
    }
    return { text: STATUS_CN[e.status] || "实盘追踪中", tone: "ok", why: "" };
  }
  const text = STATUS_CN[e.status] || "状态未知";
  const tone = e.status === "active" ? "ok" : e.status in STATUS_CN ? "" : "bad";
  const why = e.status === "stopped" && e.stop_reason !== "expired" ? STOP_CN[e.stop_reason] || "" : "";
  return { text, tone, why };
}

const TRIGGER_CAT_CN = {
  A: "A · 责任边界变化",
  B: "B · 责任余量恶化",
  C: "C · ARD/结构实质变化",
  D: "D · 量价反转",
};

function aiVerdictChip(verdict, extraCls = "") {
  const v = String(verdict || "").toUpperCase();
  const cls = extraCls ? ` ${extraCls}` : "";
  if (v === "HOLD" || v === "AI_HOLD") return h("span", { class: `chip ok${cls}`, text: "AI · HOLD" });
  if (v === "REVOKE" || v === "AI_REVOKE") return h("span", { class: `chip bad${cls}`, text: "AI · REVOKE" });
  if (v === "HOLD_REVIEW_FAILED" || v === "FAILED" || v === "ERROR" || v === "TIMEOUT") {
    return h("span", { class: `chip warn${cls}`, text: "AI · 复核失败" });
  }
  if (v === "UNKNOWN" || v === "AI_HOLD_UNKNOWN") {
    return h("span", { class: `chip warn${cls}`, text: "AI · UNKNOWN" });
  }
  return null;
}

function protocolChip(status, extraCls = "") {
  const cls = extraCls ? ` ${extraCls}` : "";
  if (status === "CONFLICT_WITH_FROZEN_INVALIDATION") {
    return h("span", { class: `chip bad${cls}`, text: "与冻结规则冲突" });
  }
  if (status === "DISCRETIONARY_REVOKE") {
    return h("span", { class: `chip warn${cls}`, text: "主动撤销" });
  }
  return null;
}

function aiMgmtChips(mgmt, { liveMode = false, shortCleared = false } = {}) {
  if (!mgmt) return [];
  const chips = [];
  const sm = mgmt.shadow_management || {};
  const v = mgmt.latest_verdict ?? mgmt.latest_review?.verdict ?? mgmt.verdict
    ?? (isNum(mgmt.ai_revoked_at_ms) || mgmt.ai_revoked ? "REVOKE" : null);
  const vUpper = String(v || "").toUpperCase();
  if (liveMode && shortCleared && (vUpper === "HOLD_REVIEW_FAILED" || vUpper === "FAILED" || vUpper === "ERROR" || vUpper === "TIMEOUT")) {
    chips.push(h("span", { class: "chip ld-mgmt-chip", text: "历史复核记录" }));
  } else {
    const vChip = aiVerdictChip(v, "ld-mgmt-chip");
    if (vChip) chips.push(vChip);
  }
  const mechState = mgmt.mechanical_condition_state ?? sm.mechanical_condition_state;
  if (mechState === "TRIGGERED" || mgmt.condition_triggered || isNum(mgmt.condition_triggered_at_ms) || isNum(sm.condition_triggered_at_ms)) {
    chips.push(h("span", { class: "chip bad ld-mgmt-chip", text: "规则已触发" }));
  } else if (mechState === "DATA_GAP") {
    chips.push(h("span", { class: (liveMode && shortCleared) ? "chip ld-mgmt-chip" : "chip warn ld-mgmt-chip", text: (liveMode && shortCleared) ? "历史网格缺口" : "网格缺口" }));
  }
  const protoStatus = mgmt.protocol_status ?? sm.protocol_status ?? mgmt.latest_review?.protocol_status;
  const pChip = protocolChip(protoStatus, "ld-mgmt-chip");
  if (pChip) chips.push(pChip);
  if (!liveMode && (mgmt.exit_terminal || sm.exit_terminal || mgmt.exit_state === "SHADOW_EXITED" || sm.exit_state === "SHADOW_EXITED")) {
    chips.push(h("span", { class: "chip warn ld-mgmt-chip", text: "影子已退出" }));
  }
  return chips;
}

// ── list ─────────────────────────────────────────
/** Most recent first. By default only the latest `limit` are listed; a tracking (active)
 * contract and the open one are always shown, so a long history never crowds the page. */
export const LOCK_LIST_LIMIT = 5;

export function visibleLocks(episodes, { selected, showAll = false, limit = LOCK_LIST_LIMIT } = {}) {
  const all = episodes.slice().sort((a, b) => (b.created_at_ms || 0) - (a.created_at_ms || 0));
  if (showAll || all.length <= limit) return { rows: all, hidden: 0 };
  const recent = new Set(all.slice(0, limit).map((e) => e.episode_id));
  const isAct = (e) => (isLiveFilledEpisode(e) ? isLiveEpisodeActive(e) : e.status === "active");
  const rows = all.filter((e) => recent.has(e.episode_id) || isAct(e) || e.episode_id === selected);
  return { rows, hidden: all.length - rows.length };
}

export function lockList(episodes, { selected, onOpen, renderDetail, showAll = false, onToggleAll }) {
  const { rows, hidden } = visibleLocks(episodes, { selected, showAll });
  const t = h("table", { class: "t locks" }, h("thead", {}, h("tr", {},
    // headers align with their cells: times and counts are right-aligned (td.n)
    ...[["合约"], ["到期", "n"], ["状态"], ["盈亏"], ["锁定于", "n"], ["采样", "n"], ["最近一点", "n"]]
      .map(([x, cls]) => h("th", { class: cls || null, text: x })))));
  const tb = h("tbody");
  for (const e of rows) {
    const c = e.contract || {};
    const st = episodeState(e);
    const liveMode = Boolean(e.live_execution);
    const open = selected === e.episode_id;
    const tr = h("tr", { id: `lock-${e.episode_id}`, class: `lock-row${open ? " sel" : ""}`, tabindex: 0, "aria-expanded": String(open),
      "aria-label": `${contractTitle(c)}，${open ? "收起" : "展开"}锁定对照`,
      onclick: () => onOpen(e.episode_id),
      onkeydown: (ev) => { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); onOpen(e.episode_id); } } },
      h("td", {}, h("span", { class: `caret${open ? " open" : ""}`, "aria-hidden": "true" }), h("b", { text: contractTitle(c) }),
        h("span", { class: "chip lock-actor", title: e.ai_shadow?.model,
          text: e.ai_shadow ? (e.ai_shadow.model ? `AI · ${e.ai_shadow.model}` : "AI") : "用户" }),
        e.verification_id ? h("span", { class: "chip verified", title: "由 Decision Path 核验结论创建", text: "经核验" }) : null),
      h("td", { class: "n", text: clock(c.expiry_ms) }),
      h("td", {}, h("span", { class: `chip ${st.tone}`, text: st.text }), st.why ? h("span", { class: "muted small", text: ` ${st.why}` }) : null, ...aiMgmtChips(e.ai_dossier_management, { liveMode, shortCleared: Boolean(e.live_execution?.short_liability_cleared || e.live_execution?.cashflow_settled) })),
      h("td", {}, outcomeChip(e.outcome, e)),
      h("td", { class: "n", text: clock(e.created_at_ms) }),
      h("td", { class: "n", text: liveMode && e.synthesized ? "实盘直连" : `${e.point_count ?? 0} 点${e.gap_count ? `，缺口 ${e.gap_count}` : ""}${isNum(e.cold_archived_at_ms) ? " · 冷归档" : ""}` }),
      h("td", { class: "n", text: clock(e.latest_decision_asof_ms) }));
    tb.append(tr);
    if (open) tb.append(h("tr", { class: "lock-detail-row" }, h("td", { colspan: 7 }, renderDetail(e))));
  }
  if (onToggleAll && (hidden || showAll) && episodes.length > LOCK_LIST_LIMIT) {
    tb.append(h("tr", { class: "lock-more-row" }, h("td", { colspan: 7 },
      h("button", { class: "link", type: "button", onclick: onToggleAll,
        text: showAll ? `只看最近 ${LOCK_LIST_LIMIT} 条` : `还有 ${hidden} 条更早的记录，显示全部` }))));
  }
  t.append(tb);
  return h("div", { class: "scroll-x" }, t);
}

/** Profit / loss / flat only, no amount: expired = settlement result, otherwise the latest
 * floating PnL (at stop, or now while tracking). Within ±10 USD counts as flat. */
const OUTCOME_CN = { profit: "盈利", loss: "亏损", flat: "持平" };
const OUTCOME_TONE = { profit: "ok", loss: "bad", flat: "" };
const OUTCOME_BASIS = {
  settlement: "按到期结算",
  floating_at_stop: "按停止时浮动盈亏相对锁定时的变化",
  floating_now: "按当前浮动盈亏相对锁定时的变化（未到期）",
  floating_at_expiry: "按到期前最后浮动盈亏相对锁定时的变化",
  shadow_exit_frozen: "按撤销时冻结双腿影子报价",
  shadow_exit_indicative_only: "指示估值 · 非实盘",
  shadow_exit_unpriced: "退出价不可核实",
  live_realized: "实盘已实现盈亏",
  live_total_mtm_mark: "实盘累计盈亏（已实现净盈亏 + 剩余持仓标记价未实现，不重复计入净信用与手续费）",
  live_total_mtm_executable: "实盘累计盈亏（已实现净盈亏 + 剩余持仓可执行盘口）",
  live_realized_partial: "实盘已实现部分净盈亏（剩余持仓估值暂缺）",
  live_unrealized_mark: "实盘净未实现盈亏（标记价）",
  live_unrealized_executable: "实盘净未实现盈亏（可执行盘口，含预估平仓费）",
  live_valuation_stale: "实时估值或执行状态已过期",
  live_valuation_missing: "实时估值报价缺失",
};
const FALLBACK_CN = { credit_missing: "到期结算无法计算（锁定时信用缺失）", delivery_unavailable: "交割价未取得",
  settlement_pending: "到期结算尚未完成" };
function outcomeChip(o, e = null) {
  const le = e?.live_execution;
  if (le || o?.basis?.startsWith("live_")) {
    const basis = o?.basis;
    if (basis === "live_valuation_stale") {
      return h("span", { class: "chip warn", text: "估值滞后", title: OUTCOME_BASIS.live_valuation_stale });
    }
    if (basis === "live_valuation_missing") {
      const reasons = (o?.missing_reasons || le?.valuation?.missing_reasons || []).join("、");
      return h("span", { class: "chip warn", text: "估值缺失", title: reasons || OUTCOME_BASIS.live_valuation_missing });
    }
    const val = numOrNull(o?.pnl_btc)
      ?? (basis === "live_realized" ? numOrNull(o?.realized_pnl_btc ?? le?.realized_pnl_btc)
        : basis === "live_total_mtm_mark" ? numOrNull(o?.total_mtm_mark_pnl_btc ?? le?.total_mtm_mark_pnl_btc)
        : basis === "live_total_mtm_executable" ? numOrNull(o?.total_mtm_executable_pnl_btc ?? le?.total_mtm_executable_pnl_btc)
        : basis === "live_realized_partial" ? numOrNull(o?.realized_closed_pnl_btc ?? le?.realized_closed_pnl_btc)
        : basis === "live_unrealized_executable" ? numOrNull(o?.unrealized_executable_pnl_btc ?? le?.unrealized_executable_pnl_btc)
        : numOrNull(o?.unrealized_mark_pnl_btc ?? le?.unrealized_mark_pnl_btc));
    if (val === null) {
      return h("span", { class: "chip warn", text: "估值缺失", title: OUTCOME_BASIS.live_valuation_missing });
    }
    const convRate = numOrNull(o?.usdt_conversion?.rate) ?? numOrNull(le?.valuation?.spot_usd) ?? numOrNull(le?.entry_spot_usd);
    const usdtVal = numOrNull(o?.pnl_usdt) ?? (convRate && convRate > 0 ? val * convRate : null);
    const tag = basis === "live_realized" ? "已实现"
      : basis === "live_total_mtm_mark" ? "累计·标记"
      : basis === "live_total_mtm_executable" ? "累计·盘口"
      : basis === "live_realized_partial" ? "已实现部分"
      : basis === "live_unrealized_executable" ? "浮动·盘口"
      : "浮动·标记";
    const tone = val > 0 ? "ok" : val < 0 ? "bad" : (OUTCOME_TONE[o?.verdict] || "");
    const chipLabel = usdtVal !== null ? `${usdtSigned(usdtVal)} · ${signedBtc(val, 8)}` : signedBtc(val, 8);
    return h("span", {},
      h("span", { class: `chip ${tone}`, text: chipLabel, title: OUTCOME_BASIS[basis] || "" }),
      h("span", { class: "muted small", text: ` ${tag}` }));
  }
  if (!o || !o.verdict) {
    if (o?.basis === "shadow_exit_indicative_only") {
      return h("span", { class: "muted small", text: "指示估值", title: OUTCOME_BASIS.shadow_exit_indicative_only });
    }
    if (o?.basis?.startsWith("shadow_exit_")) {
      return h("span", { class: "muted small", text: "价不可核实", title: OUTCOME_BASIS[o.basis] || "退出价不可核实" });
    }
    return h("span", { class: "muted small", text: "—", title: o?.basis === "settlement" ? "到期结算结果不可用" : "盈亏不可用" });
  }
  return h("span", {},
    h("span", {
      class: `chip ${OUTCOME_TONE[o.verdict]}`,
      text: OUTCOME_CN[o.verdict],
      title: `${o.fallback_reason ? `${FALLBACK_CN[o.fallback_reason] || ""}，` : ""}${OUTCOME_BASIS[o.basis] || ""}；±${o.flat_band_usd ?? 10} 美元以内算持平`,
    }),
    o.basis === "floating_now" ? h("span", { class: "muted small", text: " 浮动" })
      : o.basis === "shadow_exit_frozen" ? h("span", { class: "muted small", text: " 影子退出" })
      : null);
}

// ── detail ───────────────────────────────────────
/** Static payout of an inverse (BTC-settled) vertical at settlement price S, in BTC. */
function payoutBtc(side, ks, kl, S) {
  const intrinsic = side === "put" ? Math.max(ks - S, 0) - Math.max(kl - S, 0) : Math.max(S - ks, 0) - Math.max(S - kl, 0);
  return intrinsic / S;
}

/** Spot implied by the backend's signed boundary distance, which is a percent of the strike
 * (tools/astra_underwriting_v20.py signed_boundary_distance): put (S − K)/K, call (K − S)/K. */
function spotFrom(side, strike, dPct) {
  if (!isNum(strike) || !isNum(dPct)) return null;
  const k = dPct / 100;
  return side === "put" ? strike * (1 + k) : strike * (1 - k);
}

export function lockDetail(d, { loading, error, session, confirm, onStop, onAskStop, onCancel, onRelock, series, seriesError, refresh, onHoldReview, holdBusy, onPlayerAudit }) {
  const box = h("div", { class: "lock-detail" });
  if (!d) { box.append(h("p", { class: "empty", text: loading ? "正在读取锁定对照…" : error ? `读取失败：${error}` : "" })); return box; }
  if (error) box.append(h("p", { class: "banner", text: `刷新失败，显示的是上一次读取的结果（${error}）。` }));

  const e = d.episode || {};
  const le = d.live_execution || e.live_execution || null;
  const c = d.fixed_contract || e.contract || {};
  const side = c.side;
  const rows = Object.fromEntries((d.rows || []).map((r) => [r.key, r]));
  const ov = d.overview || {};
  const ref = ov.reference_result || {};

  // header
  const remaining = le?.cashflow_settled === true ? "已结清"
    : isNum(ov.remaining_to_expiry_ms) && ov.remaining_to_expiry_ms > 0 ? `剩余 ${dur(ov.remaining_to_expiry_ms)}` : "已到期";
  const matchedQty = le ? numOrNull(le.matched_qty_btc) : null;
  const epFilled = le ? (numOrNull(le.ep_filled_btc) || 0) : 0;
  const esFilled = le ? (numOrNull(le.es_filled_btc) || 0) : 0;
  const qtyText = le
    ? (matchedQty && matchedQty > 0 ? `${fmtQty(matchedQty)} BTC` : `保护腿 ${fmtQty(epFilled)} / 短腿 ${fmtQty(esFilled)} BTC`)
    : `${c.quantity_btc ?? 1} BTC`;
  const widthPart = isNum(c.width_usd) ? `，宽 ${usd(c.width_usd)} 美元` : "";
  const execPart = le?.exec_episode_id ? `，执行局 ${le.exec_episode_id}` : "";
  const timeSpan = le
    ? `实盘开仓 ${clock(le.entry_started_at_ms ?? get(d, "baseline.asof_ms"))} → 最新 ${clock(le.valuation?.valuation_asof_ms ?? le.updated_at_ms ?? get(d, "latest.asof_ms"))}，${remaining}`
    : `锁定 ${clock(get(d, "baseline.asof_ms"))} → 最新 ${clock(get(d, "latest.asof_ms"))}，${remaining}`;
  box.append(h("div", { class: "ld-head" },
    h("h4", { text: `${contractTitle(c)}${widthPart}，${qtyText}${execPart}` }),
    h("span", { class: "muted", text: timeSpan }),
    loading ? h("span", { class: "muted", text: "更新中…" }) : null));
  if (e.ai_shadow) {
    const a = e.ai_shadow;
    const hand = `#player-hand/${encodeURIComponent(a.dossier_id)}/${encodeURIComponent(a.hand_id)}`;
    const counter = a.counter_excerpt;
    const actor = a.model ? `AI · ${a.model}` : "AI";
    const mgmtChips = aiMgmtChips(d.ai_dossier_management || e.ai_dossier_management, { liveMode: Boolean(le), shortCleared: Boolean(le?.short_liability_cleared || le?.cashflow_settled) });
    box.append(h("div", { class: "ld-sec small" },
      h("div", { class: "ld-ai-head" },
        h("span", { class: "muted", text: `${actor} · Accept · 发牌 ${clock(a.hand_frozen_at_ms)} · 作答 ${clock(a.decided_at_ms)}` }),
        ...mgmtChips),
      counter ? h("p", { class: "muted", text: `最强反证摘录：${counter}` }) : null,
      h("p", { class: "muted", text: le
        ? `实盘主网成交 · 执行局 ${le.exec_episode_id || "—"} · 手牌 ${a.hand_id || "—"}（${le.mode || "LIVE"}）`
        : "理论信用与浮动估值，实际成交未发生。停止追踪只停止观察。" }),
      h("a", { href: hand, class: "dp-jump", onclick: onPlayerAudit ? (ev) => { ev.preventDefault(); onPlayerAudit(a); } : null }, "本局推理审计与卷宗")));
  }
  const mgmtDetail = d.ai_dossier_management;
  const smDetail = mgmtDetail?.shadow_management || mgmtDetail || {};
  const sx = smDetail.shadow_exit || mgmtDetail?.shadow_exit || null;
  const isShadowExited = !le && Boolean(
    mgmtDetail?.exit_terminal
    || smDetail.exit_terminal
    || mgmtDetail?.exit_state === "SHADOW_EXITED"
    || smDetail.exit_state === "SHADOW_EXITED"
  );
  if (mgmtDetail) {
    const checkCount = mgmtDetail.frozen_check_count ?? mgmtDetail.grid_check_count ?? mgmtDetail.check_count ?? 0;
    const sm = smDetail;
    const mechState = mgmtDetail.mechanical_condition_state ?? sm.mechanical_condition_state;
    const trigAt = mgmtDetail.condition_triggered_at_ms ?? sm.condition_triggered_at_ms;
    const trigFlag = mechState === "TRIGGERED" || mgmtDetail.condition_triggered || isNum(trigAt);
    const latest = mgmtDetail.latest_review || mgmtDetail;
    const verdict = latest.verdict ?? mgmtDetail.latest_verdict;
    const rawCats = Array.isArray(latest.trigger_categories) ? latest.trigger_categories
      : Array.isArray(latest.triggers) ? latest.triggers.map((t) => (typeof t === "string" ? t : t?.category)).filter(Boolean)
      : Array.isArray(mgmtDetail.latest_trigger_categories) ? mgmtDetail.latest_trigger_categories
      : latest.trigger_category ? [latest.trigger_category] : [];
    const cats = [...new Set(rawCats)];
    const trigItems = Array.isArray(latest.triggers)
      ? latest.triggers.filter((t) => t && (typeof t === "string" || t.summary_cn || t.code))
      : [];
    const revAt = latest.reviewed_at_ms ?? latest.decided_at_ms ?? latest.recorded_at_ms ?? mgmtDetail.latest_reviewed_at_ms;
    const reply = latest.public_reply ?? mgmtDetail.latest_public_reply;
    const revErr = latest.error ?? mgmtDetail.latest_error;
    const exitStatus = sm.exit_status;
    const checkStateText = isNum(trigAt)
      ? ` · 已触发于 ${clock(trigAt)}`
      : trigFlag
        ? " · 规则已触发"
        : mechState === "DATA_GAP"
          ? " · 网格检查存在数据缺口"
          : " · 未触发";
    const mgmtBox = h("div", { class: "ld-sec small ld-ai-mgmt" },
      h("h5", { text: le ? "历史 AI 持仓复核记录（已退役 · 只读审计）" : "AI 持仓复核与影子管理摘要" }),
      isShadowExited ? h("p", { class: "banner warn", text: "AI 撤销 → 影子已退出（终态）→ 已停止主动追踪" }) : null,
      h("p", { class: "muted num",
        text: `冻结规则固定检查：${checkCount} 次${checkStateText}` }));
    const vChip = aiVerdictChip(verdict);
    const revProto = latest.protocol_status ?? (mgmtDetail.latest_review ? null : mgmtDetail.protocol_status ?? sm.protocol_status);
    const revProtoChip = revProto === "CONFLICT_WITH_FROZEN_INVALIDATION"
      ? h("span", { class: "chip bad", text: "与冻结规则冲突" })
      : revProto === "DISCRETIONARY_REVOKE"
        ? h("span", { class: "chip warn", text: "规则外主动撤销" })
        : revProto && revProto !== "ALIGNED"
          ? h("span", { class: "chip warn", text: revProto })
          : null;
    const revUnmappedChip = latest.condition_id_mapping_status === "UNMAPPED_CONDITION_ID"
      ? h("span", { class: "chip warn", text: "条件 ID 未映射" })
      : null;
    const revModel = latest.model
      ? `AI · ${latest.model}${latest.reasoning_effort ? ` · ${latest.reasoning_effort}` : ""}`
      : null;
    const hasReview = Boolean(
      mgmtDetail.latest_review || vChip || cats.length || trigItems.length || isNum(revAt) || reply || revErr,
    );
    if (hasReview && (vChip || revProtoChip || revUnmappedChip || cats.length || trigItems.length || revModel || isNum(revAt) || reply || revErr)) {
      mgmtBox.append(h("div", { class: "ld-ai-rev" },
        h("div", { class: "ld-ai-head" },
          vChip,
          revProtoChip,
          revUnmappedChip,
          ...cats.map((cat) => h("span", { class: "chip", text: TRIGGER_CAT_CN[cat] || cat })),
          revModel ? h("span", { class: "chip muted-chip", text: revModel }) : null,
          isNum(revAt) ? h("span", { class: "muted small num", text: clock(revAt) }) : null),
        trigItems.length ? h("ul", { class: "pa-trig-list" }, ...trigItems.map((t) => {
          if (typeof t === "string") return h("li", { text: t });
          const codeText = t.code || t.category || "";
          const summaryText = t.summary_cn || t.summary || "";
          return h("li", {},
            codeText ? h("span", { text: codeText }) : null,
            summaryText ? h("span", { text: summaryText }) : null);
        })) : null,
        reply ? h("p", { class: "ld-ai-reply", text: reply }) : (revErr ? h("p", { class: "ld-ai-reply muted", text: `复核失败：${revErr}` }) : null)));
    }
    if (!le && !isShadowExited) {
      if (exitStatus === "SIMULATED_BUY_BACK_SHORT") {
        const cost = sm.buyback_cost_btc ?? sm.short_buyback_cost_btc ?? sm.simulated_order?.cost_btc;
        const fee = sm.buyback_fee_btc ?? sm.simulated_order?.fee_btc ?? sm.fees_btc?.buyback;
        const qAt = sm.buyback_quote_at_ms ?? sm.quote_at_ms ?? sm.quoted_at_ms ?? sm.simulated_order?.quoted_at_ms;
        const longInst = sm.retained_long_instrument ?? sm.long_instrument ?? c.long_instrument;
        mgmtBox.append(h("p", { class: "muted num",
          text: `影子模拟买回短腿（非实盘成交）：买回成本 ${isNum(cost) ? btcText(cost, 6) : "—"}${isNum(fee) ? `，手续费 ${btcText(fee, 6)}` : ""}${isNum(qAt) ? `，报价 ${clock(qAt)}` : ""}；保留保护腿${longInst ? `（${longInst}）` : ""}至到期。` }));
      } else if (exitStatus === "REVOKE_NO_QUOTE") {
        const longInst = sm.retained_long_instrument ?? sm.long_instrument ?? c.long_instrument;
        mgmtBox.append(h("p", { class: "muted",
          text: `REVOKE 时无可靠卖腿报价，仅记录撤销事实，未虚构止损收益；保留保护腿${longInst ? `（${longInst}）` : ""}至到期。` }));
      }
    }
    box.append(mgmtBox);
  }

  const settlement = d.settlement;
  if (le) {
    box.append(section("现在", liveResultView(le, series, seriesError, d), pathNowView(ov.path_now)));
  } else if (isShadowExited) {
    box.append(section("影子退出（终态）", shadowExitView(sx, c)));
    box.append(h("details", { class: "ld-more ld-counterfactual" },
      h("summary", { text: "反事实对照：若未撤销持有至到期（仅供研究，不计入本局影子退出盈亏）" }),
      h("p", { class: "muted small", text: "以下为撤销后假设继续持有至到期的行情与结算对照，不影响上述已冻结的影子退出状态或盈亏。" }),
      settlement ? settlementView(settlement, c) : null,
      floatView(series, seriesError),
      pathNowView(ov.path_now)));
  } else {
    // 0. settlement at expiry, from the exchange delivery price
    if (settlement) box.append(settlementView(settlement, c));

    // Now first: floating P&L, share of max profit and time left; the lock-time row follows.
    box.append(section("现在", floatView(series, seriesError), pathNowView(ov.path_now)));
  }

  // The lock-time reasons, re-decided by fixed rules at every sample, and the hold review.
  if (series?.thesis_ledger && series.thesis_ledger.status !== "NO_SAMPLES") {
    box.append(section(e.ai_shadow ? "工作台对照 · 仅作参考" : "锁定时的依据，现在怎样",
      ledgerView(series.thesis_ledger, series.hold_review, { session, busy: holdBusy, onHoldReview, aiShadow: Boolean(e.ai_shadow) })));
  }

  // 1. at lock (t0)
  const sd = rows["liability.short_distance"] || {};
  const t0Spot = (le ? numOrNull(le.entry_spot_usd) : null) ?? numOrNull(d.baseline?.entry_spot_usd) ?? spotFrom(side, c.short_strike_usd, get(sd, "t0.value"));
  const t1Spot = numOrNull(d.latest?.spot_usd) ?? numOrNull(le?.valuation?.spot_usd) ?? spotFrom(side, c.short_strike_usd, get(sd, "t1.value"));
  const be = isNum(ov.baseline_breakeven_usd)
    ? ov.baseline_breakeven_usd
    : (Array.isArray(ov.baseline_breakeven_usd) ? ov.baseline_breakeven_usd.find(isNum) : null)
      ?? numOrNull(d.baseline?.actual_breakeven_usd);
  const t0BufPct = numOrNull(get(sd, "t0.value")) ?? numOrNull(d.baseline?.entry_buffer_pct);
  const t0BufUsd = numOrNull(d.baseline?.entry_buffer_usd) ?? numOrNull(ov.entry_buffer_usd);
  const beRow = rows["liability.baseline_breakeven_1_distance"] || {};
  const beDistPct = numOrNull(get(beRow, "t0.value")) ?? (isNum(be) && isNum(t0Spot) && t0Spot > 0 ? ((side === "call" ? (be - t0Spot) : (t0Spot - be)) / t0Spot) * 100 : null);
  const livePartialEpOnly = Boolean(le && !(matchedQty > 0) && epFilled > 0);
  const netT0 = le ? (matchedQty > 0 ? numOrNull(le.matched_net_credit_btc) : null) : ref.entry_after_fee_btc;
  const scaleQty = le ? (matchedQty && matchedQty > 0 ? matchedQty : 1) : 1;
  const width = isNum(c.width_usd) ? c.width_usd : (isNum(c.short_strike_usd) && isNum(c.long_strike_usd) ? Math.abs(c.short_strike_usd - c.long_strike_usd) : null);
  const lossAtLongBtc = isNum(netT0) && isNum(c.long_strike_usd)
    ? netT0 - payoutBtc(side, c.short_strike_usd, c.long_strike_usd, c.long_strike_usd) * scaleQty : null;
  const maxLossUsd = isNum(netT0) && isNum(width) && isNum(t0Spot) ? width * scaleQty - netT0 * t0Spot : null;
  const laArchive = d.ai_dossier_management?.live_execution_archive || null;
  const twoStage = d.two_stage_settlement ?? laArchive?.two_stage_settlement;
  const liveSettlePrice = numOrNull(twoStage?.crosscheck?.settlement_price_usd ?? twoStage?.delivery_price_usd);
  const settlePrice = le ? liveSettlePrice : (settlement && settlement.status === "settled" ? settlement.delivery.delivery_price_usd : null);
  const fa = d.fill_averages || d.baseline?.fill_averages || null;
  const obsInfo = d.observations || d.baseline?.observations || le?.observations || null;
  const fillSub = fa
    ? [
        numOrNull(fa.avg_es_btc) !== null ? `卖短腿 ${btcText(fa.avg_es_btc, 8)}` : null,
        numOrNull(fa.avg_ep_btc) !== null ? `买保护 ${btcText(fa.avg_ep_btc, 8)}` : null,
        numOrNull(fa.avg_tp_btc) !== null ? `TP ${btcText(fa.avg_tp_btc, 8)}` : null,
        numOrNull(obsInfo?.credit_retention_ratio) !== null ? `信用保留 ${(Number(obsInfo.credit_retention_ratio) * 100).toFixed(1)}%` : null,
      ].filter(Boolean).join(" · ")
    : "";
  const figs = h("div", { class: "figures ld-figs" },
    fig(t0BufPct !== null ? signedPct(t0BufPct) : "—", le ? "入场短腿缓冲" : "锁定时短腿距现价",
      [t0BufUsd !== null ? `余量 $${usd(t0BufUsd, 2)}` : null, isNum(t0Spot) ? `入场约 $${usd(t0Spot, 2)}` : null,
        isNum(ov.entry_sigma) ? `${ov.entry_sigma.toFixed(2)}σ` : null].filter(Boolean).join(" · ")),
    fig(isNum(be) ? `$${usd(be, 2)}` : "—", le ? "实盘盈亏平衡价（逆向）" : "盈亏平衡价（固定）",
      beDistPct !== null ? `入场距现价 ${signedPct(beDistPct)}` : "锁定时未形成"),
    fig(btcText(netT0, le ? 8 : 5), le ? "实盘配对净信用" : "扣入场费后信用",
      le ? (livePartialEpOnly ? "保护腿部分成交，尚未形成卖方价差" : ([isNum(netT0) ? `配对量 ${fmtQty(matchedQty)} BTC` : "配对净信用缺失", fillSub].filter(Boolean).join(" · ")))
        : (isNum(ref.entry_credit_btc) ? `信用 ${btcText(ref.entry_credit_btc)}，入场费 ${isNum(ref.entry_fee_btc) ? btcText(ref.entry_fee_btc) : "缺失"}` : "锁定时信用缺失")),
    fig(isNum(maxLossUsd) ? `$${usd(maxLossUsd, 2)}` : "—", "最坏到期亏损",
      isNum(lossAtLongBtc) ? (side === "put"
        ? `美元口径近似封顶；按 BTC 计在保护腿处亏 ${btcText(Math.abs(lossAtLongBtc), 6)}，继续下跌 BTC 数还会增加`
        : `美元口径近似封顶；按 BTC 计在保护腿处亏 ${btcText(Math.abs(lossAtLongBtc), 6)}，为 BTC 口径最大值`) : ""));
  const frozenMeta = d.synthesized && d.baseline
    ? [
        isNum(d.baseline.frozen_at_ms) ? `冻结时间 ${clock(d.baseline.frozen_at_ms)}` : null,
        isNum(d.baseline.frozen_index_usd) ? `冻结指数 $${usd(d.baseline.frozen_index_usd, 2)}` : null,
        isNum(d.baseline.expected_move_usd) ? `预期波动 1σ = $${usd(d.baseline.expected_move_usd, 1)}` : null,
        e.ai_shadow?.model ? `模型 ${e.ai_shadow.model}` : null,
        e.ai_shadow?.plan_id ? `计划 ${e.ai_shadow.plan_id}` : null,
      ].filter(Boolean).join(" · ")
    : "";
  box.append(section(le ? "入场冻结快照与责任边界" : "锁定时", figs,
    frozenMeta ? h("p", { class: "muted small num", text: frozenMeta }) : null,
    e.ai_shadow?.counter_excerpt ? h("p", { class: "muted small", text: `入场最强反证：${e.ai_shadow.counter_excerpt}` }) : null,
    livePartialEpOnly
      ? h("p", { class: "muted small", text: "保护腿部分成交，尚未形成卖方价差，暂不绘制双腿到期赔付曲线。" })
      : payoffChart({ side, ks: c.short_strike_usd, kl: c.long_strike_usd, qty: scaleQty, net: netT0, be, t0Spot, t1Spot, settle: settlePrice })));

  // 1a. what the Decision Path verification committed to (limit price, plan when touched)
  const commit = commitmentView(d.verification_commitments, series, { t0: get(d, "baseline.asof_ms") ?? e.created_at_ms,
    expiry: c.expiry_ms, error: seriesError });
  if (commit) box.append(section("核验时的承诺", commit));

  // 1b. the whole path since lock, not just the two ends
  if (!d.synthesized || (series?.points || []).length >= 2) {
    box.append(section("锁定后过程", series ? processView(series, c, { be })
      : h("p", { class: "muted small", text: seriesError ? `过程读取失败：${seriesError}` : "正在读取过程…" })));
  }

  // 2. since lock (legacy compare rows OR synthesized V2.2+ entry-vs-current objective compare rows)
  const keyRows = ["liability.short_distance", "liability.protection_distance", "liability.baseline_breakeven_1_distance",
    "liability.baseline_breakeven_2_distance", "quote.visible_credit_btc", "quote.net_credit_after_entry_fee_btc",
    "fee.entry_fee_btc"].map((k) => rows[k]).filter(Boolean);
  const synthCompareRows = d.synthesized
    ? (Array.isArray(d.rows) ? d.rows.filter((r) => r && typeof r.baseline_text === "string") : [])
    : [];
  if (synthCompareRows.length) {
    const ct = h("table", { class: "t compact ld-cmp-table" },
      h("thead", {}, h("tr", {}, ...["对照项", "入场 / 冻结", "当前最新", "变化 / 状态"].map((x) => h("th", { text: x })))),
      h("tbody", {}, ...synthCompareRows.map((r) => h("tr", {},
        h("td", { text: r.label || r.key || "—" }),
        h("td", { class: "num small", text: r.baseline_text || "—" }),
        h("td", { class: "num small", text: r.latest_text || "—" }),
        h("td", { class: `num small st-${r.status || "same"}`, text: r.delta_text || "—" })))));
    box.append(section("入场证据 vs 当前证据对照", h("div", { class: "scroll-x" }, ct)));
  } else if (!d.synthesized || keyRows.length) {
    const t = h("table", { class: "t compact" }, h("thead", {}, h("tr", {}, ...["项目", "锁定时", "最新", "变化"].map((x) => h("th", { text: x })))));
    const tb = h("tbody");
    for (const r of keyRows) tb.append(changeRow(r));
    t.append(tb);
    box.append(section("之后的变化（明细）", h("div", { class: "scroll-x" }, t)));
  }

  // 2a. M1 mechanical grid checks & objective trades/events timeline for live episodes
  if (d.synthesized && d.m1_history) {
    const mh = d.m1_history;
    const gs = mh.grid_stats || {};
    const checks = Array.isArray(mh.checks) ? mh.checks : [];
    const bar = h("div", { class: "m1-stats-bar num" },
      h("span", { class: "chip", text: `到期网格 ${gs.due_total ?? checks.length}` }),
      h("span", { class: "chip ok", text: `核验通过 ${gs.checked_ok ?? 0}` }),
      (gs.triggered || 0) > 0 ? h("span", { class: "chip bad", text: `触发 ${gs.triggered}` }) : null,
      (gs.uncheckable || 0) > 0 ? h("span", { class: le?.short_liability_cleared ? "chip" : "chip bad", text: `不可核验 ${gs.uncheckable}` }) : null,
      (gs.awaiting_finalization || 0) > 0 ? h("span", { class: "chip warn", text: `待终结 ${gs.awaiting_finalization}` }) : null,
      h("span", { class: "muted small", text: `轮询 ${gs.poll_attempts ?? 0} 次 · 补采重试 ${gs.retry_polls ?? 0} 次${mh.bar_count != null ? ` · 1m 终结条 ${mh.bar_count}` : ""}` }),
      gs.stopped_reason ? h("span", { class: "chip ok", text: `已停止：${gs.stopped_reason}` }) : null,
      mh.had_historical_uncheckable ? h("span", { class: "chip", text: "含历史不可核验记录（非当前风险）" }) : null);
    let checkDet = null;
    if (checks.length) {
      const recentChecks = checks.slice(-30).reverse();
      const mt = h("table", { class: "t compact" },
        h("thead", {}, h("tr", {}, ...["网格时刻", "状态", "指数价", "距短腿", "重试", "备注"].map((x) => h("th", { text: x })))),
        h("tbody", {}, ...recentChecks.map((ck) => h("tr", {},
          h("td", { class: "num small", text: clock(ck.check_at_ms) }),
          h("td", { class: "small", text: ck.status === "not_triggered" ? "通过" : ck.status === "triggered" ? "触发" : ck.status === "awaiting_finalization" ? "待终结" : "不可核验" }),
          h("td", { class: "num small", text: isNum(ck.index_price_usd) ? `$${usd(ck.index_price_usd, 2)}` : "—" }),
          h("td", { class: "num small", text: isNum(ck.distance_usd) ? `$${usd(ck.distance_usd, 2)}` : "—" }),
          h("td", { class: "num small", text: String(ck.retry_count ?? 0) }),
          h("td", { class: "small muted", text: ck.gap_kind || ck.reason || (ck.had_uncheckable ? "曾补采恢复" : "—") })))));
      checkDet = h("details", { class: "ld-more" },
        h("summary", { text: `展开最近 ${recentChecks.length} 条网格核验记录（共 ${checks.length} 条）` }),
        h("div", { class: "scroll-x" }, mt));
    }
    box.append(section("M1 机械网格核验记录", bar, checkDet));
  }
  const liveTrades = Array.isArray(d.trades) ? d.trades : [];
  if (d.synthesized && liveTrades.length) {
    const tt = h("table", { class: "t compact" },
      h("thead", {}, h("tr", {}, ...["时刻", "用途", "合约", "方向", "数量", "成交价 (BTC)", "手续费 (BTC)", "流水"].map((x) => h("th", { text: x })))),
      h("tbody", {}, ...liveTrades.map((tr) => h("tr", {},
        h("td", { class: "num small", text: clock(tr.timestamp_ms ?? tr.ts_ms ?? tr.executed_at_ms) }),
        h("td", { class: "small", text: String(tr.purpose || "—") }),
        h("td", { class: "num small", text: String(tr.instrument_name || "—") }),
        h("td", { class: "small", text: tr.direction === "buy" ? "买入" : tr.direction === "sell" ? "卖出" : String(tr.direction || "—") }),
        h("td", { class: "num small", text: fmtQty(tr.amount ?? tr.qty_btc) }),
        h("td", { class: "num small", text: btcText(numOrNull(tr.price ?? tr.price_btc), 8) }),
        h("td", { class: "num small", text: btcText(numOrNull(tr.fee ?? tr.fee_btc), 8) }),
        h("td", { class: "small", text: tr.tx_confirmed ? "✓ 已对账" : "待流水" })))));
    box.append(section(`关键成交与金融事件（${liveTrades.length} 笔）`, h("div", { class: "scroll-x" }, tt)));
  }
  if (d.synthesized && series?.series_note_cn) {
    box.append(h("p", { class: "muted small", text: series.series_note_cn }));
  }

  // 2b. this expiry's structure at lock and now
  const levelRows = (d.rows || []).filter((r) => r.group === "levels");
  if (levelRows.length) box.append(section("本期结构（锁定时 vs 最新）", levelsView(levelRows)));

  // 3. market context and the program's two-question summary
  const ctx = (d.rows || []).filter((r) => (r.group === "context" || r.group === "opinion" || r.group === "risk") && ctxShown(r));
  if (ctx.length) {
    // the space/Gamma row names the same flip as the structure table (BTC MAP effective flip)
    const flipRow = rows["levels.flip"] || {};
    const extra = { t0: { flip: get(flipRow, "t0.value"), spot: t0Spot }, t1: { flip: get(flipRow, "t1.value"), spot: t1Spot } };
    const cells = ctx.map((r) => contextRow(r, extra));
    const changed = cells.filter((x) => x.moved).length;
    const det = h("details", { class: "ld-more" }, h("summary", { text: `市场背景与两问摘要（${changed} 项有变化）` }));
    const ct = h("table", { class: "t compact ld-ctx" }, h("thead", {}, h("tr", {}, ...["项目", "锁定时", "最新", "变化"].map((x) => h("th", { text: x })))));
    const cb = h("tbody");
    for (const [i, r] of ctx.entries()) {
      const x = cells[i];
      const t0Cell = x.backfilled
        ? h("td", { title: "锁定时未组合证据层；该值由锁定时的市场事实按同一读法重算，来源时点未留存" }, x.t0, h("span", { class: "bf-hint", text: BACKFILL_HINT }))
        : h("td", { text: x.t0 });
      cb.append(h("tr", { title: r.meaning_cn || "" }, h("td", { text: x.label }), t0Cell, h("td", { text: x.t1 }),
        h("td", { class: `st ${r.status}`, text: x.status })));
    }
    ct.append(cb);
    det.append(h("div", { class: "scroll-x" }, ct));
    box.append(det);
  }

  // 4. sampling
  if (!d.synthesized) {
    const p = d.process || {};
    const gapsByReason = {};
    for (const g of p.gaps || []) { const k = gapCn(get(g, "gap.reason")); gapsByReason[k] = (gapsByReason[k] || 0) + 1; }
    const gapText = Object.entries(gapsByReason).map(([k, n]) => `${k} ${n} 次`).join("；");
    const span = isNum(p.post_lock_span_ms) ? `，锁定后覆盖 ${dur(p.post_lock_span_ms)}` : "";
    const sampling = [
      `共记录 ${p.observed_count ?? e.point_count ?? 0} 个点${span}`,
      isNum(p.max_gap_ms) ? `最长间隔 ${dur(p.max_gap_ms)}` : null,
      e.gap_count ? `缺口 ${e.gap_count} 次${gapText ? `（${gapText}${e.gap_storage_truncated ? "，部分明细未保留" : ""}）` : ""}` : "没有缺口",
      get(d, "sampling.collector_error") ? "后台采样出错，最新点可能滞后" : null,
    ].filter(Boolean).join("；");
    // With its own sampler thread the cadence is the setting; without it, sampling rides on the refresh cycle.
    const every = dur(get(d, "sampling.interval_ms") ?? 60000);
    const cycleMs = isNum(refresh?.total_ms) ? refresh.total_ms + (refresh.loop_wait_s ?? 30) * 1000 : null;
    const cadence = get(d, "sampling.sampler_thread")
      ? `由独立采样线程每 ${every}采一次（同时追踪多条或抓取较慢时会略长）`
      : `设定最短每 ${every}一次，实际随后台刷新进行${cycleMs ? `，最近一轮约 ${Math.round(cycleMs / 1000)} 秒` : ""}`;
    const r = get(d, "sampling.retention");
    const coldNote = isNum(e.cold_archived_at_ms)
      ? `已于 ${clock(e.cold_archived_at_ms)} 转入冷归档（不占用热槽位与热样本预算，保留期内仍可读，完整轨迹已封存至卷宗）。`
      : "";
    const keep = r ? `完整证据保留：最近 ${dur(r.full_window_ms)}逐个保留，更早每 ${dur(r.dense_bucket_ms)}留 1 个；结束后 ${dur(r.dense_until_ms)}内每 ${dur(r.dense_bucket_ms)}、${dur(r.sparse_until_ms)}内每 ${dur(r.sparse_bucket_ms)}留 1 个，之后只留锁定时与最后一点，${dur(r.drop_after_ms)}后移除。过程曲线保留每个采样点。`
      : "";
    box.append(section("采样过程", h("p", { class: "muted", text: `${sampling}。${cadence}。` }),
      coldNote ? h("p", { class: "muted small", text: coldNote }) : null,
      keep ? h("p", { class: "muted small", text: keep }) : null));
  }

  // 5. how to read
  if ((d.limitations_cn || []).length) {
    box.append(h("details", { class: "ld-more" }, h("summary", { text: "读法说明" }),
      h("ul", { class: "q" }, ...d.limitations_cn.map((x) => h("li", { text: x.replace(/（[a-z_, ]+）/g, "")
        .replace(/[a-z]+(?:_[a-z]+)+(?:、[a-z]+(?:_[a-z]+)+)*/g, (m) => m.split("、").map(gapCn).join("、")) })))));
  }

  // 6. actions (only for non-live shadow trackers)
  const acts = h("div", { class: "actions" });
  if (!le) {
    if (session) {
      if (e.status === "active") {
        if (confirm === "stop") acts.append(h("span", { class: "confirm", text: "停止后这条追踪不再采样；之后可以用已记录的点重新开始一条新的追踪。" }),
          h("button", { class: "btn", type: "button", onclick: onStop }, "确认停止"),
          h("button", { class: "btn secondary", type: "button", onclick: onCancel }, "取消"));
        else acts.append(h("button", { class: "btn secondary", type: "button", onclick: onAskStop }, "停止追踪"));
      } else if (e.status === "stopped" && e.stop_reason !== "expired" && e.stop_reason !== "shadow_revoked_terminal" && e.stop_reason !== "live_episode_settled" && !isShadowExited && isNum(c.expiry_ms) && c.expiry_ms > Date.now() && e.latest_snapshot_id) {
        if (confirm === "relock") acts.append(h("span", { class: "confirm", text: `以最近一点（${clock(e.latest_decision_asof_ms)}）为新的锁定时，开始一条新追踪。` }),
          h("button", { class: "btn", type: "button", onclick: onRelock }, "确认重新追踪"),
          h("button", { class: "btn secondary", type: "button", onclick: onCancel }, "取消"));
        else acts.append(h("button", { class: "btn secondary", type: "button", onclick: () => onRelock("ask") }, "以最近一点重新追踪"));
      }
    } else if (e.status === "active") acts.append(h("span", { class: "why", text: "登录后可停止追踪" }));
  }
  if (acts.childNodes.length) box.append(acts);
  return box;
}

function liveResultView(le, series, seriesError, d) {
  if (le.cashflow_settled === true) {
    const realized = numOrNull(le.realized_pnl_btc);
    const fees = numOrNull(le.actual_fees_btc);
    const settlePnl = numOrNull(le.settlement_pnl_btc);
    const cashflow = numOrNull(le.cashflow_btc);
    const la = d?.ai_dossier_management?.live_execution_archive || null;
    const twoStage = d?.two_stage_settlement ?? la?.two_stage_settlement;
    const settlePx = numOrNull(twoStage?.crosscheck?.settlement_price_usd ?? twoStage?.delivery_price_usd);
    const conv = d?.usdt_conversion || d?.episode?.outcome?.usdt_conversion || {};
    const spot = numOrNull(conv.rate) ?? settlePx ?? numOrNull(le.valuation?.spot_usd) ?? numOrNull(le.entry_spot_usd);
    const convLabel = conv.rate_label || (settlePx ? "到期交割价（≈USDT）" : "参考指数（≈USDT）");
    const convTs = conv.rate_asof_ms ?? le.updated_at_ms;
    const exitLabel = liveSettledLabel(le).replace(/^已结清 · /, "");
    const revokeNoRx = le.exit_latch_reason === "AI_REVOKE" && le.actual_exit_reason && le.actual_exit_reason !== "AI_REVOKE_EXIT";
    const tradesCount = Array.isArray(d?.trades) && d.trades.length
      ? d.trades.length : (Array.isArray(la?.trades) ? la.trades.length : 0);
    const revNote = isNum(la?.revision_count) && la.revision_count > 0
      ? `已修订 ${la.revision_count} 次（第 ${la.revision_seq} 版 · ${clock(la.revised_at_ms)}）` : null;
    const detailParts = [
      isNum(cashflow) ? `净现金流 ${signedBtc(cashflow, 8)}` : null,
      tradesCount ? `实际成交 ${tradesCount} 笔` : null,
      isNum(settlePx) ? `交割价 $${usd(settlePx, 2)}` : null,
      isNum(spot) ? `折算率 ${usd(spot, 2)}（${convLabel} · ${clock(convTs)}）` : null,
      revNote,
      `结清时间 ${clock(le.updated_at_ms)}`,
    ].filter(Boolean).join("；");
    return h("div", { class: `ld-result settle${isNum(realized) ? (realized >= 0 ? " ok" : " bad") : ""}` },
      h("b", { text: "已实现净盈亏" }),
      h("span", { class: "num", text: isNum(realized)
        ? (isNum(spot) ? `${usdtSigned(realized * spot)}（${signedBtc(realized, 8)}）` : signedBtc(realized, 8))
        : "未知" }),
      h("span", { class: "ld-cap", text: [
        `退出方式：${exitLabel}${revokeNoRx ? "（AI 曾发 REVOKE，未买回短腿）" : ""}`,
        isNum(fees) ? `实付手续费 ${btcText(fees, 8)}` : null,
        isNum(settlePnl) ? `交割现金流 ${signedBtc(settlePnl, 8)}` : null,
      ].filter(Boolean).join(" · ") }),
      h("small", { text: detailParts }));
  }

  const val = le.valuation || {};
  const uMark = numOrNull(le.unrealized_mark_pnl_btc);
  const uExec = numOrNull(le.unrealized_executable_pnl_btc);
  const realizedClosed = numOrNull(le.realized_closed_pnl_btc);
  const hasRealizedClosed = isNum(realizedClosed) && Math.abs(realizedClosed) > 1e-12;
  const tMark = numOrNull(le.total_mtm_mark_pnl_btc) ?? (hasRealizedClosed && isNum(uMark) ? realizedClosed + uMark : null);
  const tExec = numOrNull(le.total_mtm_executable_pnl_btc) ?? (hasRealizedClosed && isNum(uExec) ? realizedClosed + uExec : null);
  const conv = d?.usdt_conversion || d?.episode?.outcome?.usdt_conversion || {};
  const convRate = numOrNull(conv.rate) ?? numOrNull(val.spot_usd) ?? numOrNull(le.entry_spot_usd);
  const convLabel = conv.rate_label || "Deribit BTC/USD 指数（≈USDT）";
  const convTs = conv.rate_asof_ms ?? val.valuation_asof_ms ?? le.updated_at_ms;
  const protQ = numOrNull(le.prot_pos_btc) ?? 0;
  const longBidEmpty = val.long_bid_empty === true || (protQ > 0 && val.long_bid_btc == null && val.long_mark_btc != null);
  const isStale = val.stale === true;
  const missing = Array.isArray(val.missing_reasons) ? val.missing_reasons.filter(Boolean) : [];
  const asofMs = val.valuation_asof_ms ?? le.updated_at_ms;
  const basisTxt = val.preferred_basis === "EXECUTABLE" ? "优先可执行盘口" : "标记价为主（盘口并列）";
  const matchedNet = numOrNull(le.matched_net_credit_btc);
  const fees = numOrNull(le.actual_fees_btc);
  const tpLimit = numOrNull(le.tp?.active_limit_price_btc);
  const tpFilled = String(le.tp?.order_status || "").toUpperCase() === "FILLED";
  const stText = episodeState({ live_execution: le }).text;
  const primary = hasRealizedClosed
    ? (val.preferred_basis === "EXECUTABLE" ? (tExec ?? tMark ?? realizedClosed) : (tMark ?? tExec ?? realizedClosed))
    : (val.preferred_basis === "EXECUTABLE" ? (uExec ?? uMark) : (uMark ?? uExec));
  const missingWarn = isStale
    ? `实时估值滞后：状态或报价已过期${missing.length ? `（${missing.join("、")}）` : ""}`
    : (!isNum(uMark) && !isNum(uExec) && !hasRealizedClosed)
      ? `实时估值缺失${missing.length ? `（${missing.join("、")}）` : ""}`
      : null;
  const pairTxt = (b) => isNum(b) ? (isNum(convRate) && convRate > 0 ? `${usdtSigned(b * convRate)}（${signedBtc(b, 8)}）` : signedBtc(b, 8)) : "缺失";

  return h("div", { class: `ld-result${!isStale && isNum(primary) ? (primary >= 0 ? " ok" : " bad") : ""}` },
    h("b", { text: hasRealizedClosed ? "实盘累计盈亏（已实现 + 残余未实现）" : "实盘浮动盈亏" }),
    missingWarn ? h("span", { class: "warn-text", text: missingWarn }) : null,
    isNum(primary) ? h("div", { class: "pnl-hero-line" },
      h("span", { class: "pnl-usdt-main", text: isNum(convRate) && convRate > 0 ? usdtSigned(primary * convRate) : signedBtc(primary, 8) }),
      h("span", { class: "pnl-btc-orig", text: signedBtc(primary, 8) })) : null,
    h("span", { class: "num small", text: hasRealizedClosed
      ? `累计（标记价）：${pairTxt(tMark)} · 已实现净盈亏：${pairTxt(realizedClosed)} · 残余未实现（标记）：${pairTxt(uMark)} · 可执行经济结果（下限）：${pairTxt(tExec)}${longBidEmpty ? "（保护腿无买盘，非真实零价值）" : ""}`
      : `浮动盈亏（标记价）：${isNum(uMark) ? signedBtc(uMark, 8) : "缺失"} · 浮动盈亏（可执行盘口，含预估平仓费）：${isNum(uExec) ? signedBtc(uExec, 8) : "缺失"}${longBidEmpty ? "（保护腿无买盘，非真实零价值）" : ""}` }),
    h("span", { class: "ld-cap", text: `口径：${basisTxt} · 截至 ${clock(asofMs)}${isNum(convRate) ? ` · 折算价 ${usd(convRate, 2)}（${convLabel} · ${clock(convTs)}）` : " · USDT 换算价缺失"}` }),
    h("small", { text: [
      `当前持仓：短腿 ${le.short_pos_btc ?? "0"} / 保护腿 ${le.prot_pos_btc ?? "0"} BTC`,
      `${stText}${tpFilled ? "（TP85 已成交）" : isNum(tpLimit) ? `（止盈限价 ${tpLimit}）` : ""}`,
      isNum(matchedNet) ? `入场配对净信用 ${btcText(matchedNet, 8)}（参考，不重复计入）` : null,
      isNum(fees) ? `累计实付手续费 ${btcText(fees, 8)}（已内扣）` : null,
      protQ > 0 ? `保护腿报价 标记 ${btcText(numOrNull(val.long_mark_btc), 8)} / 买一 ${longBidEmpty ? "无买盘" : btcText(numOrNull(val.long_bid_btc), 8)} / 卖一 ${btcText(numOrNull(val.long_ask_btc), 8)}` : null,
    ].filter(Boolean).join("；") }));
}

function shadowGapText(code) {
  const base = String(code || "").split(":")[0];
  return GAP_CN[base] || (base ? `${gapCn(code)}（${base}）` : "原因未记录");
}

export function shadowExitView(sx, c) {
  if (!sx || typeof sx !== "object") {
    return h("div", { class: "ld-result" },
      h("b", { text: "影子已退出（终态 · 已停止主动追踪）" }),
      h("span", { class: "muted small", text: "暂无冻结退出估值明细。" }));
  }
  const tier = sx.valuation_tier
    || (isNum(sx.exit_pnl_btc) ? "EXECUTABLE_TWO_LEG_QUOTE"
      : isNum(sx.indicative_exit_pnl_btc) ? "INDICATIVE_MARK_ONLY" : "UNPRICED");
  const q = sx.exit_quote || {};
  const entry = sx.entry || {};
  const contract = sx.contract || c || {};
  const gaps = Array.isArray(sx.quote_gap_reasons) ? sx.quote_gap_reasons.filter(Boolean) : [];
  const gapsText = gaps.length ? [...new Set(gaps.map(shadowGapText))].join("、") : "";
  const exitAt = sx.shadow_exit_at_ms;
  const spotUsd = sx.spot_usd;

  if (tier === "EXECUTABLE_TWO_LEG_QUOTE") {
    const pnl = sx.exit_pnl_btc;
    const pnlUsd = isNum(sx.exit_pnl_usd) ? sx.exit_pnl_usd : (isNum(pnl) && isNum(spotUsd) ? pnl * spotUsd : null);
    const usdPart = isNum(pnlUsd)
      ? `（约 ${pnlUsd > 0 ? "+" : pnlUsd < 0 ? "−" : ""}${usd(Math.abs(pnlUsd))} 美元${isNum(spotUsd) ? `，冻结现货 ${usd(spotUsd)} USD` : ""}）`
      : (isNum(spotUsd) ? `（冻结现货 ${usd(spotUsd)} USD）` : "");
    const shortBuy = q.short_buy_btc ?? q.short_buyback_ask_btc;
    const longSale = q.long_sale_btc ?? q.long_sale_bid_btc;
    const closeDebit = q.close_debit_btc ?? q.debit_btc;
    const entryAfterFee = entry.entry_after_fee_btc ?? entry.net_credit_after_entry_fee_btc;
    const shortTs = q.short_ts_ms ?? q.exchange_times_ms?.short;
    const longTs = q.long_ts_ms ?? q.exchange_times_ms?.long;
    const legSkew = isNum(q.leg_skew_ms) ? q.leg_skew_ms
      : (isNum(shortTs) && isNum(longTs) ? Math.abs(shortTs - longTs) : null);
    const quoteTs = q.valuation_ts_ms
      ?? (isNum(shortTs) && isNum(longTs) ? Math.max(shortTs, longTs) : (shortTs ?? longTs));
    const ageAtRevoke = isNum(q.age_at_revoke_ms) ? q.age_at_revoke_ms
      : (isNum(exitAt) && isNum(quoteTs) ? Math.max(0, exitAt - quoteTs) : null);
    const detailParts = [
      `买回短腿（Ask） ${btcText(shortBuy, 6)}`,
      `卖出保护腿（Bid） ${btcText(longSale, 6)}`,
      `双腿平仓借记 ${btcText(closeDebit, 6)}`,
      `平仓费 ${btcText(q.close_fee_btc, 6)}`,
      isNum(entryAfterFee) ? `入场扣费后信用 ${btcText(entryAfterFee, 6)}` : null,
      isNum(legSkew) ? `两腿时差 ${legSkew} ms` : null,
      `报价时钟 ${clock(quoteTs)} vs 撤销时钟 ${clock(exitAt)}`,
      isNum(ageAtRevoke) ? `报价距撤销 ${Math.round(ageAtRevoke / 1000)} 秒` : null,
      (sx.historical_compat_closure || sx.historical_compat) ? "历史兼容收敛补建终态" : null,
    ].filter(Boolean).join("；");
    return h("div", { class: `ld-result${isNum(pnl) ? (pnl >= 0 ? " ok" : " bad") : ""}` },
      h("b", { text: "影子模拟双腿退出估值（非实盘成交）" }),
      h("span", { class: "num", text: `${signedBtc(pnl, 6)}${usdPart}` }),
      h("span", { class: "ld-cap", text: `退出时刻 ${clock(exitAt)} · 已冻结终态` }),
      h("small", { text: detailParts }));
  }

  if (tier === "INDICATIVE_MARK_ONLY") {
    const ind = sx.indicative_exit_pnl_btc;
    const indUsd = isNum(sx.indicative_exit_pnl_usd) ? sx.indicative_exit_pnl_usd
      : (isNum(ind) && isNum(spotUsd) ? ind * spotUsd : null);
    const usdPart = isNum(indUsd)
      ? `（约 ${indUsd > 0 ? "+" : indUsd < 0 ? "−" : ""}${usd(Math.abs(indUsd))} 美元${isNum(spotUsd) ? `，现货 ${usd(spotUsd)} USD` : ""}）`
      : "";
    const shortMark = q.short_mark_btc ?? sx.indicative_marks?.short_mark_btc;
    const longMark = q.long_mark_btc ?? sx.indicative_marks?.long_mark_btc;
    const markAsof = q.mark_asof_ms ?? sx.indicative_marks?.asof_ms ?? q.valuation_ts_ms;
    const detailParts = [
      isNum(shortMark) || isNum(longMark)
        ? `短腿标记价 ${btcText(shortMark, 6)}，保护腿标记价 ${btcText(longMark, 6)}${isNum(markAsof) ? `（标记时钟 ${clock(markAsof)}）` : ""}`
        : null,
      `双腿可执行报价缺口：${gapsText || "缺少完整双腿可成交盘口"}`,
      "仅作指示性标记参考，不构成可执行退出成交或实盘盈亏。",
    ].filter(Boolean).join("；");
    return h("div", { class: "ld-result" },
      h("b", { text: "影子退出（指示性标记估值 · 非可执行报价）" }),
      h("span", { class: "num", text: `指示性净盈亏（非成交）：${signedBtc(ind, 6)}${usdPart}` }),
      h("span", { class: "ld-cap", text: `退出时刻 ${clock(exitAt)} · 无可执行退出盈亏` }),
      h("small", { text: detailParts }));
  }

  const ref = sx.last_indicative_reference;
  const wrap = h("div", { class: "ld-shadow-exit-wrap" },
    h("div", { class: "ld-result" },
      h("b", { text: "影子退出，退出价/收益暂不可核实（UNPRICED）" }),
      h("span", { class: "ld-cap", text: `退出时刻 ${clock(exitAt)} · 退出净盈亏：不可核实` }),
      h("small", { text: [
        `缺口原因：${gapsText || "撤销时无可用双腿报价"}`,
        `保留保护腿${contract.long_instrument ? `（${contract.long_instrument}）` : ""}，未虚构平仓成交盈亏`,
        (sx.historical_compat_closure || sx.historical_compat) ? "历史兼容收敛补建终态" : null,
      ].filter(Boolean).join("；") })));
  if (ref && typeof ref === "object") {
    wrap.append(h("p", {
      class: "muted small num",
      text: `撤销前最后有效指示值（非退出成交价）：${clock(ref.asof_ms)} · 现货 ${isNum(ref.spot_usd) ? usd(ref.spot_usd) : "—"} USD · 标记浮盈亏 ${isNum(ref.float_pnl_btc) ? signedBtc(ref.float_pnl_btc, 6) : "—"}`,
    }));
  }
  return wrap;
}

function settlementView(st, c) {
  if (st.status !== "settled") {
    return h("div", { class: "ld-result" }, h("b", { text: "到期结算" }),
      h("span", { text: "交易所未公布可用的交割价，无法计算到期结果。" }));
  }
  const res = st.settlement_result_btc;
  const usdText = isNum(st.settlement_result_usd) ? `，约 ${st.settlement_result_usd < 0 ? "−" : ""}${usd(Math.abs(st.settlement_result_usd))} 美元` : "";
  const where = c.side === "put"
    ? (st.delivery.delivery_price_usd >= c.short_strike_usd ? "在短腿之上，未进入责任区" : st.delivery.delivery_price_usd <= c.long_strike_usd ? "越过保护腿" : "落在短腿与保护腿之间")
    : (st.delivery.delivery_price_usd <= c.short_strike_usd ? "在短腿之下，未进入责任区" : st.delivery.delivery_price_usd >= c.long_strike_usd ? "越过保护腿" : "落在短腿与保护腿之间");
  return h("div", { class: `ld-result settle${isNum(res) ? (res >= 0 ? " ok" : " bad") : ""}` },
    h("b", { text: "到期结算" }),
    h("span", { class: "num", text: isNum(res) ? `${btcText(res)}${usdText}` : "结果无法计算（锁定时信用缺失）" }),
    h("small", { text: `交割价 ${usd(st.delivery.delivery_price_usd)}（${st.delivery.date}，${where}）；到期赔付 ${btcText(st.payout_btc)}；锁定时扣费后信用 ${isNum(st.entry_after_fee_btc) ? btcText(st.entry_after_fee_btc) : "缺失"}。按交易所交割价计算的静态结果，不是成交记录。` }));
}

// ── conditional remaining risk while held (docs/opus/23 §2.2 ③) ───
const hh = (x) => String(((Math.round(x) % 24) + 24) % 24).padStart(2, "0");
const pctText = (v) => (isNum(v) ? `${v < 10 ? v.toFixed(1).replace(/\.0$/, "") : Math.round(v)}%` : "—");

/** overview.path_now in words: {text, muted, basis}, or null when the detail has none. */
export function pathNowModel(pn) {
  if (!pn || typeof pn !== "object") return null;
  const basis = pn.basis_cn || null;
  if (pn.applicable === false) return { text: pn.why_cn || "条件剩余风险不适用于本合约", muted: true, basis };
  if (pn.touched) return { text: pn.touch_cn ? `已触及短腿：${pn.touch_cn}` : "短腿已被触及", muted: false, basis };
  const sv = pn.survival;
  if (sv && isNum(sv.hour_utc)) {
    return { text: `若到 ${hh(sv.hour_utc)}:00 UTC（北京 ${hh(sv.hour_utc + 8)}:00）仍未触及：之后触及约 ${pctText(sv.later_touch_pct)}，到期越过约 ${pctText(sv.beyond_pct)}`,
      muted: false, basis };
  }
  return { text: `尚未触及短腿；${pn.why_cn || "条件剩余风险读数暂缺"}`, muted: true, basis };
}

function pathNowView(pn) {
  const m = pathNowModel(pn);
  if (!m) return null;
  return h("div", { class: "ld-pathnow" }, h("p", { class: m.muted ? "muted small" : "", text: m.text }),
    m.basis ? h("p", { class: "muted small", text: m.basis }) : null);
}

// ── lock-time reasons (thesis ledger) and the hold review ─────────
const TONE_CLASS = { ok: "ok", warn: "warn", bad: "bad", muted: "skip" };
const HOLD_BLOCK_CN = {
  v22_legacy_path_retired: "AI 盘中持仓复核已退役（现由 M1 机械止损与 TP85 托管）",
  ai_shadow_hold_review_unified: "AI 盘中持仓复核已退役（历史记录可在牌手审计查看）",
  manual_review_service_not_configured: "模型复核未配置",
  lock_not_active: "锁定已结束",
  hold_review_inflight: "复核进行中",
  hold_review_cooldown: "刚复核过",
  hold_review_too_early: "锁定不足 15 分钟，过程太短",
};
const HOLD_FAIL_CN = {
  ERROR: "复核出错，未完成",
  INVALID_RESPONSE: "模型回答未通过校验，未采用",
  CALL_FAILED: "模型调用失败",
  BUDGET_EXHAUSTED: "今日模型额度已用完",
};

// Only the reasons with evidence (buffer, breakeven, compensation) are lock-time reasons; Gamma,
// anchor and flow are background (C/X readings, docs/opus/23 §1.1). Ledgers without roles read
// L1–L3 as the basis and L4–L6 as background.
const BASIS_IDS = new Set(["L1", "L2", "L3"]);
export const thesisRole = (t) => (t && (t.role === "basis" || t.role === "background") ? t.role : BASIS_IDS.has(t && t.id) ? "basis" : "background");

/** {basis, background, headline, backgroundCn} from a ledger, old or new. */
export function splitTheses(led) {
  const theses = (led && led.theses) || [];
  const p = (led && led.projection_cn) || {};
  const basis = theses.filter((t) => thesisRole(t) === "basis");
  const background = theses.filter((t) => thesisRole(t) === "background");
  const legacy = !theses.some((t) => t && t.role);
  // an old headline speaks for every lane, so it is rebuilt from the basis alone
  const headline = !legacy && p.headline_cn ? p.headline_cn
    : basis.length ? basis.map((t) => `${t.label_cn}：${t.state_now_cn || "—"}`).join("；") + "。" : "";
  // a 1.1 ledger lists only the background lanes that moved; an older one lists them all
  const backgroundCn = Array.isArray(p.background_cn)
    ? (p.background_cn.length ? p.background_cn : background.length ? ["锁定以来背景读数没有变化"] : [])
    : background.map((t) => `${t.label_cn}：锁定时${String(t.claim_cn || "—").replace(/^锁定时已不利：/, "")} → 现在${t.state_now_cn || "—"}`);
  return { basis, background, headline, backgroundCn };
}

/** The lock-time reasons, each judged by fixed rules at every sample: what was assumed,
 * where it stands now, and what happened in between (lowest point, time in a worse state). */
export function ledgerView(led, hold, { session, busy, onHoldReview, aiShadow = false } = {}) {
  const box = h("div", { class: "ledger" });
  if (!led || led.status !== "OK") {
    box.append(h("p", { class: "muted small", text: led?.status === "NO_SAMPLES" ? "还没有采样。" : "依据暂不可用。" }));
    return box;
  }
  const p = led.projection_cn || {};
  const split = splitTheses(led);
  box.append(h("p", { class: "ledger-head", text: split.headline }));
  const lines = [["位置", p.where_cn], ["节奏", (p.rhythm_cn || []).join("；")]].filter(([, v]) => v);
  box.append(h("dl", { class: "ledger-qa" }, ...lines.flatMap(([k, v]) => [h("dt", { text: k }), h("dd", { text: v })])));

  const t = h("table", { class: "t compact ledger-t" }, h("thead", {}, h("tr", {},
    ...["依据", "锁定时", "现在", "期间"].map((x) => h("th", { text: x })))));
  const tb = h("tbody");
  for (const th of split.basis) {
    const recorded = th.state_now !== "NOT_RECORDED";
    tb.append(h("tr", { class: recorded ? "" : "muted" },
      h("td", { title: th.rule_cn || "" }, h("b", { text: th.label_cn })),
      h("td", { text: th.claim_cn || "" }),
      h("td", {},
        h("span", { class: `chip ${TONE_CLASS[th.tone] || "skip"}`, text: th.state_now_cn || "—" }),
        recorded && th.now_value_cn && th.now_value_cn !== "—" ? h("span", { class: "n small", text: ` ${th.now_value_cn}` }) : null,
        th.pending_cn ? h("div", { class: "muted small", text: th.pending_cn }) : null),
      h("td", { class: "small", text: recorded ? th.experience_cn || "" : "" })));
  }
  t.append(tb);
  box.append(h("div", { class: "scroll-x" }, t));

  const gaps = led.gap_ledger || {};
  const unknown = [...(p.unknown_cn || [])];
  if ((gaps.new || []).length) unknown.push(`锁定后新出现的数据缺口：${gaps.new.map(gapCn).join("、")}`);
  if (unknown.length) box.append(h("ul", { class: "ledger-unknown muted small" }, ...unknown.map((x) => h("li", { text: x }))));
  if (split.backgroundCn.length) box.append(h("details", { class: "ctx-note ledger-bg" },
    h("summary", { text: "背景变化（不作依据）" }),
    h("ul", { class: "small" }, ...split.backgroundCn.map((x) => h("li", { text: x }))),
    h("p", { class: "small muted", text: "Gamma 体制、锚定与流向是 C/X 级读数（17 号），只记录变化，不作锁定依据；新状态需持续 30 分钟才记为变化。" })));
  const rules = split.basis.filter((x) => x.rule_cn);
  box.append(h("details", { class: "ctx-note" }, h("summary", { text: "判定规则" }),
    h("ul", { class: "small" }, ...rules.map((x) => h("li", { text: `${x.label_cn}：${x.rule_cn}` }))),
    h("p", { class: "small", text: `${p.note_cn || ""} 数值依据回到更好状态需多越过 10%。` })));

  if (hold) box.append(holdView(led, hold, { session, busy, onHoldReview, aiShadow }));
  return box;
}

function holdView(led, hold, { session, busy, onHoldReview, aiShadow = false }) {
  const box = h("div", { class: "hold" });
  box.append(h("h6", { text: "持有中复核（模型解读）" }));
  const last = hold.last;
  const reasons = hold.reasons || [];
  const unified = Boolean(aiShadow || reasons.includes("ai_shadow_hold_review_unified"));
  if (last && last.answer) {
    const a = last.answer;
    const byId = Object.fromEntries((led.theses || []).map((x) => [x.id, x.label_cn]));
    box.append(h("p", { class: "hold-sum", text: a.summary }));
    if ((a.points || []).length) box.append(h("ul", { class: "hold-points" },
      ...a.points.map((pt) => h("li", {}, h("b", { text: `${byId[pt.thesis_id] || pt.thesis_id}：` }), pt.text))));
    if ((a.watch || []).length) box.append(h("div", { class: "hold-watch" }, h("span", { class: "muted small", text: "到期前盯住" }),
      h("ul", {}, ...a.watch.map((w) => h("li", { text: w })))));
    const moved = isNum(last.ledger_at_ms) && isNum(get(led, "coverage.latest_ms")) && led.coverage.latest_ms - last.ledger_at_ms > 10 * 60000;
    box.append(h("p", { class: "muted small", text: `基于 ${clock(last.ledger_at_ms)} 的依据，${clock(last.finished_at_ms)} 生成。${moved ? "之后依据已有更新。" : ""}只解读上面的判定，不改判、不给概率或交易建议。` }));
  } else if (reasons.includes("lock_not_active")) {
    box.append(h("p", { class: "muted small", text: "锁定已结束；持有中复核只用于仍在追踪的锁定。" }));
  } else if (!unified) {
    box.append(h("p", { class: "muted small", text: "还没有复核。复核让模型用几句话说明上面的依据现在怎样、到期前要盯什么，每次消耗 1 次模型额度。" }));
  }
  const failed = hold.last_failed;
  if (failed && (!last || (failed.finished_at_ms || 0) > (last.finished_at_ms || 0))) {
    box.append(h("p", { class: "muted small", text: `${clock(failed.finished_at_ms)} 的复核：${HOLD_FAIL_CN[failed.status] || "未完成"}。` }));
  }
  const retired = Boolean(reasons.includes("v22_legacy_path_retired") || unified);
  if (retired) {
    box.append(h("p", { class: "muted small ld-ai-unified-note", text: "AI 盘中持仓复核已退役；持仓期间由机械 M1 止损与 TP85 止盈管理，历史复核记录保留在「每日交割卷宗与 AI 牌手审计」供只读查阅。" }));
    return box;
  }
  if (reasons.includes("lock_not_active")) return box;
  const why = !session ? "登录后可复核" : busy ? "复核中…（约半分钟）"
    : reasons.includes("hold_review_too_early") ? `锁定满 15 分钟后可复核（还差约 ${Math.max(1, Math.ceil((hold.history_needed_ms || 0) / 60000))} 分钟）`
    : reasons.includes("hold_review_cooldown") ? `${Math.max(1, Math.ceil((hold.cooldown_remaining_ms || 0) / 60000))} 分钟后可再次复核`
    : reasons.map((r) => HOLD_BLOCK_CN[r] || "暂不可用").join("、");
  const enabled = session && !busy && hold.enabled;
  box.append(h("div", { class: "hold-act" },
    h("button", { class: "btn", type: "button", disabled: !enabled, onclick: () => onHoldReview && onHoldReview(),
      text: last ? "重新复核" : "请求持有中复核" }),
    !enabled && why ? h("span", { class: "muted small", text: ` ${why}` }) : null));
  return box;
}

// ── this expiry's structure and the verification's commitments ─────
/** Lock-time vs latest levels of the contract's own expiry, with the distance to the short strike. */
export function levelsView(rows) {
  const t = h("table", { class: "t compact ld-levels" }, h("thead", {}, h("tr", {},
    ...[["项目"], ["锁定时", "n"], ["最新", "n"], ["变化", "n"], ["距短腿（最新）", "n"]].map(([x, cls]) => h("th", { class: cls || null, text: x })))));
  const tb = h("tbody");
  let stale = false, backfilled = false;
  for (const r of rows) {
    const a = get(r, "t0.value"), b = get(r, "t1.value");
    const notAtLock = r.status === "not_recorded_at_lock";
    const why = LEVEL_MISSING_CN[r.t0_missing_reason];
    const t1Stale = r.status === "stale" || Boolean(r.stale && r.stale.t1) || Boolean(get(r, "t1.stale"));
    const blockedStatus = r.status === "same_clock" || r.status === "stale" || r.status === "missing" || r.status === "latest_missing";
    const change = notAtLock ? (why ? why[1] : "锁定时未记录")
      : t1Stale ? ROW_STATUS_CN.stale
      : blockedStatus ? (ROW_STATUS_CN[r.status] || "—")
      : isNum(a) && isNum(b) ? (Math.round(b) === Math.round(a) ? "未变" : `${b > a ? "+" : "−"}${usd(Math.abs(b - a))}`)
      : ROW_STATUS_CN[r.status] || "—";
    const dt = get(r, "to_short_pct.t1"), d0 = get(r, "to_short_pct.t0");
    if (t1Stale || get(r, "stale.t0")) stale = true;
    const bf = !notAtLock && get(r, "t0.compat_backfill_applied") && isNum(a);
    if (bf) backfilled = true;
    const t1Clock = get(r, "t1.asof_ms");
    const t1Age = get(r, "raw.t1.age_ms");
    const t1MetaParts = [isNum(t1Clock) ? clock(t1Clock) : null, isNum(t1Age) ? `龄 ${dur(t1Age)}` : null].filter(Boolean);
    const t1Meta = t1MetaParts.length ? `（${t1MetaParts.join(" · ")}）` : "";
    const latestCell = !r.t1 ? h("td", { class: "n", text: "未记录" })
      : !isNum(b) ? h("td", { class: "n", text: "缺失" })
      : h("td", { class: "n", title: t1MetaParts.join(" · ") || null },
          usd(b),
          t1Meta ? h("span", { class: "muted small", text: ` ${t1Meta}` }) : null);
    tb.append(h("tr", { title: r.change_cn || "" },
      h("td", { text: r.label_cn || "其他价位" }),
      bf ? h("td", { class: "n", title: "由锁定时同源快照或本局冻结案卷按同一方法回填重算" }, usd(a), h("span", { class: "bf-hint", text: "（重算）" }))
        : h("td", { class: "n", text: notAtLock ? (why ? why[0] : "未记录") : isNum(a) ? usd(a) : "缺失" }),
      latestCell,
      h("td", { class: `n${notAtLock || t1Stale || r.status === "same_clock" ? " muted" : ""}`, text: change }),
      h("td", { class: "n", text: isNum(dt) ? `${signedPct(dt)}${isNum(d0) && d0 !== dt ? `（锁定时 ${signedPct(d0)}）` : ""}` : "—" })));
  }
  t.append(tb);
  return h("div", {}, h("div", { class: "scroll-x" }, t),
    h("p", { class: "muted small", text: `本期 = 本合约到期日的期权：Pin 与墙按 Deribit 公开数据计算（Gamma 不区分做市商方向），最大痛点与磁吸位为 gexmonitor 口径；翻转位为 BTC MAP 全期限有效翻转位，持有者成本为链上口径。距短腿 =（价位 − 短腿行权价）/ 短腿行权价。${backfilled ? "标“重算”的锁定时读数：由锁定时同源快照或本局冻结案卷数据按同一方法回填重算。" : ""}${stale ? "部分读数采集时数据偏旧。" : ""}` }));
}
// t0 cell, change cell for a level the lock time cannot give
const LEVEL_MISSING_CN = {
  expiry_profile_not_saved: ["未保存", "锁定时未保存本期期权分布，无法重算"],
  source_not_covering_expiry: ["未覆盖", "当时数据源未覆盖本到期日"],
};

/** Whether the market bid reached the committed limit price inside its validity, from the
 * lock's 1-minute samples (visible credit = short bid − long ask): reached / open / missed. */
export function commitmentFill(cm, points, { t0, expiry, now = Date.now() } = {}) {
  const lim = cm && cm.limit;
  if (!lim || !isNum(lim.credit_btc)) return null;
  const until = isNum(expiry) && isNum(lim.valid_until_ms) ? Math.min(lim.valid_until_ms, expiry) : lim.valid_until_ms;
  const setAt = lim.set_at_ms;
  // from the lock's own t0, but never before the limit existed (a verification that joined an older
  // lock); the lock point may be taken up to a minute before the conclusion, hence the minute of slack
  const start = isNum(setAt) ? Math.max(isNum(t0) ? t0 : -Infinity, setAt - 60_000) : t0;
  const T = (p) => p.asof_ms ?? p.recorded_at_ms;
  const inWin = (points || []).filter((p) => isNum(T(p)) && isNum(p.visible_credit_btc)
    && (!isNum(start) || T(p) >= start) && (!isNum(until) || T(p) <= until))
    .sort((x, y) => T(x) - T(y));
  const hit = inWin.find((p) => p.visible_credit_btc >= lim.credit_btc);
  if (hit) return { state: "reached", at: T(hit), best: hit.visible_credit_btc };
  const best = inWin.length ? Math.max(...inWin.map((p) => p.visible_credit_btc)) : null;
  return { state: isNum(until) && now < until ? "open" : "missed", best, samples: inWin.length };
}

export function commitmentView(cm, series, { t0, expiry, now, error } = {}) {
  if (!cm || (!cm.limit && !cm.plan)) return null;
  const box = h("div", { class: "ld-commit" });
  const lim = cm.limit;
  if (lim && isNum(lim.credit_btc)) {
    const extra = [isNum(lim.reservation_btc) ? `保留价 ${btcText(lim.reservation_btc)}` : null,
      isNum(lim.valid_until_ms) ? `有效至 ${(isNum(lim.set_at_ms) && mdOf(lim.valid_until_ms) !== mdOf(lim.set_at_ms)
        ? mdhm : hhmm).format(new Date(lim.valid_until_ms))}` : null].filter(Boolean).join("，");
    box.append(h("p", { text: `挂单价 ${btcText(lim.credit_btc)}${extra ? `（${extra}）` : ""}` }));
    const f = series ? commitmentFill(cm, series.points, { t0, expiry, now }) : null;
    // a long episode's series is thinned for display: a brief touch may be missing from it
    const thin = series && series.thinned ? "（采样已抽稀，短暂触及可能未显示）" : "";
    const text = !series ? (error ? `采样读取失败：${error}` : "正在读取采样…")
      : f.state === "reached" ? `按采样，市场买价在 ${hhmm.format(new Date(f.at))} 达到挂单价（按买价可成交）`
      : f.state === "open" ? `有效期内，尚未达到${isNum(f.best) ? `（目前最高 ${btcText(f.best)}）` : ""}${thin}`
      : isNum(f.best) ? `有效期内市场买价最高 ${btcText(f.best)}，未达到挂单价（被动成交无法确认）${thin}`
      : "有效期内没有可读的采样，无法确认是否成交";
    box.append(h("p", { class: f && f.state === "reached" ? "hit" : "muted small", text }));
  }
  if (cm.plan && cm.plan.label_cn) box.append(h("p", { text: `被触及时：${cm.plan.label_cn}` }));
  return box;
}

function section(title, ...children) {
  return h("div", { class: "ld-sec" }, h("h5", { text: title }), ...children);
}

function fig(value, label, sub = "") {
  return h("div", { class: "fig" }, h("div", { class: "v", text: value }), h("div", { class: "k", text: label }),
    sub ? h("div", { class: "k", text: sub }) : null);
}

// Rows of the main change table: values come from value+unit, never raw text.
const LABEL = {
  "liability.short_distance": "短腿距现价", "liability.protection_distance": "保护腿距现价",
  "liability.baseline_breakeven_1_distance": "盈亏平衡距现价", "liability.baseline_breakeven_2_distance": "第二盈亏平衡距现价",
  "quote.visible_credit_btc": "同合约新开信用", "quote.net_credit_after_entry_fee_btc": "新开扣费后信用",
  "close.debit_btc": "平仓借记", "close.net_debit_after_close_fee_btc": "平仓借记（含平仓费）", "fee.entry_fee_btc": "入场费",
};
// Direction that is worse for the seller: distances shrinking, close cost rising.
const WORSE = { "liability.short_distance": -1, "liability.protection_distance": -1, "liability.baseline_breakeven_1_distance": -1,
  "liability.baseline_breakeven_2_distance": -1, "close.debit_btc": 1, "close.net_debit_after_close_fee_btc": 1 };

function cell(point, unit) {
  const v = point && point.value;
  if (!point) return "未记录";
  if (!isNum(v)) return v == null ? "缺失" : "—";
  return unit === "pct" ? signedPct(v) : unit === "BTC" ? btcText(v) : unit === "USD" ? usd(v) : String(v);
}

export function changeRow(r) {
  const unit = get(r, "t1.unit") || get(r, "t0.unit");
  const a = get(r, "t0.value"), b = get(r, "t1.value");
  const t1Stale = r.status === "stale" || Boolean(r.stale && r.stale.t1) || Boolean(get(r, "t1.stale"));
  const blockedStatus = r.status === "same_clock" || r.status === "stale" || r.status === "missing" || r.status === "latest_missing";
  let text = t1Stale ? ROW_STATUS_CN.stale : (ROW_STATUS_CN[r.status] || "—"), tone = "";
  if (!t1Stale && !blockedStatus && isNum(a) && isNum(b)) {
    const dlt = b - a;
    text = dlt === 0 ? "未变" : unit === "pct" ? `${dlt > 0 ? "+" : "−"}${Math.abs(dlt).toFixed(2)} 个百分点` : `${dlt > 0 ? "+" : "−"}${btcText(Math.abs(dlt))}`;
    const worse = WORSE[r.key];
    if (worse && dlt !== 0) tone = Math.sign(dlt) === worse ? "bad" : "ok";
  }
  const t1Clock = get(r, "t1.asof_ms");
  const t1Age = get(r, "raw.t1.age_ms");
  const t1MetaParts = [isNum(t1Clock) ? clock(t1Clock) : null, isNum(t1Age) ? `龄 ${dur(t1Age)}` : null].filter(Boolean);
  const t1Meta = t1MetaParts.length ? `（${t1MetaParts.join(" · ")}）` : "";
  return h("tr", { title: r.meaning_cn || "" },
    h("td", { text: LABEL[r.key] || r.label_cn || "其他项目" }),
    h("td", { class: "n", text: cell(r.t0, unit) }),
    h("td", { class: "n", title: t1MetaParts.join(" · ") || null },
      cell(r.t1, unit),
      r.t1 && t1Meta ? h("span", { class: "muted small", text: ` ${t1Meta}` }) : null),
    h("td", { class: `n ${tone}`, text }));
}

const CTX_LABEL = {
  "context.latest_window": "同一保单观察窗口", "context.tmv_price_path": "TMV 价格路径", "context.funding": "资金费",
  "context.skew": "期权偏斜", "context.active_flow": "主动成交", "context.option_space": "空间门与 Gamma",
  "context.macro": "宏观", "context.routing_relations": "证据关系", "opinion.q1.direct_refs": "Q1 程序摘要",
  "opinion.q2.direct_refs": "Q2 程序摘要", "risk.status": "风险参考 μ",
};
const ctxLabel = (r) => CTX_LABEL[r.key] || r.label_cn || "其他背景";

// ── market background: "reading · key numbers" per end, the change of the headline numbers ──
const NEG = "−";
const sgnOf = (v) => (v > 0 ? "+" : v < 0 ? NEG : "");
const sn = (v, d = 2) => (isNum(v) ? `${sgnOf(v)}${Math.abs(v).toFixed(d)}` : "—");
const plain = (v, d = 1) => (isNum(v) ? `${v < 0 ? NEG : ""}${Math.abs(v).toFixed(d)}` : "—");
const btcInt = (v) => (isNum(v) ? `${sgnOf(Math.round(v))}${usd(Math.abs(v))} BTC` : "—");
const musd = (v) => {
  if (!isNum(v)) return "—";
  const a = Math.abs(v) / 1e6;
  return `${sgnOf(v)}${a.toFixed(a >= 100 ? 0 : a >= 10 ? 1 : 2)}M 美元`;
};
const parts = (...xs) => xs.filter((x) => x && !/—/.test(x)).join("，");
const FUND_STATE_CN = { crowded_long: "多头拥挤", extreme_crowded_long: "多头极度拥挤", healthy_long_bias: "多头温和",
  crowded_short: "空头拥挤", extreme_crowded_short: "空头极度拥挤", healthy_short_bias: "空头温和", neutral: "中性" };
// the latest rate against the crowding threshold; the 24h/48h states read the cumulative rate
const CROWD_CN = { NOT_CROWDED: "费率未拥挤", MILD_CROWDED: "费率轻度拥挤", CROWDED_LONGS: "费率多头拥挤", CROWDED_LONG: "费率多头拥挤",
  CROWDED_SHORTS: "费率空头拥挤", CROWDED_SHORT: "费率空头拥挤" };
const FAST_CN = { bullish: "偏买", bearish: "偏卖", neutral: "均衡", neutral_to_bullish: "略偏买", neutral_to_bearish: "略偏卖" };
const MACRO_CN = { VOLQ: "纳指波动率", VIX: "VIX", DXY: "美元指数", US10Y: "美债 10 年", US2Y: "美债 2 年" };
const macroName = (k) => MACRO_CN[k] || (/^[A-Z0-9]{2,8}$/.test(k || "") ? k : null);

/** One end of a context row: {label, nums, head}. head = headline numbers the change column compares. */
const CTX_READ = {
  "context.tmv_price_path": (v) => ({
    label: TREND_CN[v.tmv_state] || TREND_CN[get(v, "tmvf_24h.final_state")],
    nums: parts(isNum(v.tmv_blend) ? `综合 ${sn(v.tmv_blend)}${isNum(get(v, "tmvf_24h.tmv_final")) || isNum(get(v, "tmvf_48h.tmv_final"))
      ? `（24h ${sn(get(v, "tmvf_24h.tmv_final"))} / 48h ${sn(get(v, "tmvf_48h.tmv_final"))}）` : ""}` : "",
    isNum(get(v, "tmvf_24h.core.trend_strength_pct")) ? `24h 趋势强度 ${plain(v.tmvf_24h.core.trend_strength_pct, 2)}%` : ""),
    head: [{ name: "综合", v: v.tmv_blend, d: 2 }],
  }),
  "context.funding": (v) => ({
    label: CROWD_CN[get(v, "semantics.crowding_state")],
    nums: parts(isNum(v.last_rate) ? `最新 ${signedPct(v.last_rate * 100, 4)}` : "",
      isNum(get(v, "tmvf_24h.funding_cum")) ? `24h 累计 ${signedPct(v.tmvf_24h.funding_cum * 100, 4)}` : "",
      FUND_STATE_CN[get(v, "tmvf_48h.funding_state")] ? `48h ${FUND_STATE_CN[v.tmvf_48h.funding_state]}` : ""),
    head: [{ name: "最新费率", v: isNum(v.last_rate) ? v.last_rate * 1e4 : null, d: 2, unit: " bp" }],
  }),
  "context.skew": (v) => ({
    label: isNum(v.rr_blend) ? (v.rr_blend < 0 ? "看跌期权更贵" : v.rr_blend > 0 ? "看涨期权更贵" : "均衡") : null,
    nums: parts(isNum(v.rr_blend) ? `RR ${sn(v.rr_blend, 3)}` : "", isNum(v.rr_z) ? `z ${sn(v.rr_z)}` : "",
      isNum(v.delta_rr) ? `较基线 ${sn(v.delta_rr, 4)}` : ""),
    head: [{ name: "RR", v: v.rr_blend, d: 3 }],
  }),
  "context.active_flow": (v) => {
    const fast = v.fast_4h || {}, slow = v.slow_12h || {};
    return {
      label: get(v, "combined.data_ready") === false ? "未就绪" : FLOW_DIR_CN[get(v, "combined.direction")],
      nums: parts(isNum(get(v, "combined.score")) ? `综合 ${sn(v.combined.score)}` : "",
        isNum(slow.cvd_sum) ? `12h CVD ${btcInt(slow.cvd_sum)}${isNum(slow.momentum_return_pct) ? `（价格 ${signedPct(slow.momentum_return_pct)}）` : ""}` : "",
        isNum(fast.cvd_sum) ? `4h CVD ${btcInt(fast.cvd_sum)}${FAST_CN[fast.direction] ? `（${FAST_CN[fast.direction]}）` : ""}` : ""),
      head: [{ name: "综合", v: get(v, "combined.score"), d: 2 }, { name: "12h CVD", v: slow.cvd_sum, fmt: btcInt }],
    };
  },
  "context.option_space": (v, x = {}) => {
    const anchorFlip = get(v, "space_context_anchor.effective_flip_point");
    const flip = isNum(x.flip) ? x.flip : anchorFlip;
    // signed from the page's own spot; the producer's distance_to_flip_pct is unsigned and on its own price
    const dist = isNum(flip) && isNum(x.spot) ? (x.spot - flip) / flip * 100 : null;
    const loose = get(v, "space_context_gamma.distance_to_flip_pct");
    const gamma = get(v, "space_gate_net_gamma.value");
    return {
      label: [GATE_CN[get(v, "space_gate.state")], GAMMA_CN[get(v, "gamma_regime.regime")]].filter(Boolean).join("，"),
      nums: parts(isNum(get(v, "space_gate_anchor.score")) ? `锚定分 ${plain(v.space_gate_anchor.score)}` : "",
        isNum(gamma) ? `净 Gamma ${musd(gamma)}` : "",
        isNum(flip) ? `翻转位${isNum(x.flip) ? "" : "（锚点口径）"} ${usd(flip)}${isNum(dist) ? `（现价在${dist >= 0 ? "上方" : "下方"} ${Math.abs(dist).toFixed(2)}%）`
          : isNum(loose) ? `（相距 ${Math.abs(loose).toFixed(2)}%）` : ""}` : ""),
      head: [{ name: "锚定分", v: get(v, "space_gate_anchor.score"), d: 1, arrow: true }, { name: "净 Gamma", v: gamma, fmt: musd }],
    };
  },
  "context.macro": (v) => {
    const comps = (Array.isArray(v.component_summaries) ? v.component_summaries : [])
      .filter((c) => c && macroName(c.key) && isNum(c.scoring_value)).slice(0, 4)
      .map((c) => `${macroName(c.key)} ${c.scoring_unit === "bps" ? `${sn(c.scoring_value)} bp` : signedPct(c.scoring_value)}`);
    return { label: isNum(v.macro_score) ? `得分 ${sn(v.macro_score)}` : null, nums: comps.join("，"),
      head: [{ name: "得分", v: v.macro_score, d: 2 }] };
  },
};

/** Context rows shown on the page: not trace-only rows, not a risk reference missing at both ends. */
export function ctxShown(r) {
  if (r.display === "trace") return false;
  if (r.key === "risk.status") return [r.t0, r.t1].some((p) => p && p.value != null && p.value !== "missing");
  return true;
}

function ctxEnd(key, point, x) {
  if (!point) return { text: "未记录" };
  const v = point.value;
  if (v == null) return { text: "缺失" };
  const read = CTX_READ[key];
  if (read && typeof v === "object") {
    const o = read(v, x || {});
    return { text: [o.label, o.nums].filter(Boolean).join(" · ") || "—", head: o.head };
  }
  switch (key) {
    case "risk.status": return { text: v === "missing" ? "缺失" : v === "qualified" ? "合格" : "其他状态" };
    case "opinion.q1.direct_refs": case "opinion.q2.direct_refs": return { text: (v.summary_cn || "—").replace(/(\d+\.\d{4})\d+/g, "$1") };
    case "context.latest_window": return { text: point.text_cn && !/[=_]/.test(point.text_cn) ? point.text_cn : "—" };
    default: return { text: "—" };
  }
}

const shown = (item, v) => (item.fmt ? item.fmt(v) : sn(v, item.d) + (item.unit || ""));
const sameShown = (item, a, b) => (item.fmt ? item.fmt(a) === item.fmt(b) : sn(a, item.d) === sn(b, item.d));

/** The change column from the headline numbers: deltas (or a → b), "主读数未变", or the row status. */
function headChange(h0, h1) {
  if (!h0 || !h1) return null;
  const out = [];
  let compared = 0;
  h0.forEach((item, i) => {
    const a = item.v, b = h1[i] && h1[i].v;
    if (!isNum(a) || !isNum(b)) return;
    compared += 1;
    if (sameShown(item, a, b)) return;
    out.push(item.arrow ? `${item.name} ${plain(a, item.d)} → ${plain(b, item.d)}` : `${item.name} ${shown(item, b - a)}`);
  });
  if (!compared) return null;
  return out.length ? out.join("；") : "主读数未变";
}

/** {label, t0, t1, status, moved, backfilled} for one context / opinion / risk row. */
export function contextRow(r, extra = {}) {
  const notAtLock = r.status === "not_recorded_at_lock";
  const a = notAtLock && !r.t0 ? { text: "—" } : ctxEnd(r.key, r.t0, extra.t0);
  const b = ctxEnd(r.key, r.t1, extra.t1);
  const change = notAtLock ? null : headChange(a.head, b.head);
  const status = change || (r.status === "changed" && a.text === b.text ? "主读数未变" : ROW_STATUS_CN[r.status] || "—");
  return { label: ctxLabel(r), t0: a.text, t1: b.text, status, backfilled: !!get(r, "t0.compat_backfill_applied"),
    moved: !!change && change !== "主读数未变" };
}

/** Static payout at expiry for the locked book: x = settlement price, y = net BTC. */
function payoffChart({ side, ks, kl, qty = 1, net, be, t0Spot, t1Spot, settle }) {
  const wrap = h("div", { class: "payoff" });
  if (![ks, kl, net].every(isNum)) { wrap.append(h("p", { class: "muted small", text: "锁定时信用缺失，无法画出到期赔付。" })); return wrap; }
  const W = 560, H = 150, PL = 56, PR = 12, PT = 30, PB = 22;
  const w = Math.abs(ks - kl);
  const pts = [ks, kl, t0Spot, t1Spot, be, settle].filter(isNum);
  let lo = Math.min(...pts) - 0.6 * w, hi = Math.max(...pts) + 0.6 * w;
  const N = 80, data = [];
  for (let i = 0; i <= N; i++) { const S = lo + (hi - lo) * i / N; data.push([S, net - payoutBtc(side, ks, kl, S) * qty]); }
  const ys = data.map((d) => d[1]);
  const yMax = Math.max(net, 0) * 1.15, yMin = Math.min(...ys) * 1.1;
  const X = (p) => PL + (p - lo) / (hi - lo) * (W - PL - PR);
  const Y = (v) => PT + (yMax - v) / (yMax - yMin) * (H - PT - PB);
  const svg = s("svg", { viewBox: `0 0 ${W} ${H}`, class: "payoff-svg", role: "img", "aria-label": "到期赔付" });
  const zero = Y(0);
  const path = data.map(([S, v], i) => `${i ? "L" : "M"}${X(S).toFixed(1)} ${Y(v).toFixed(1)}`).join(" ");
  svg.append(s("clipPath", { id: "pay-up" }, s("rect", { x: 0, y: 0, width: W, height: zero })));
  svg.append(s("clipPath", { id: "pay-dn" }, s("rect", { x: 0, y: zero, width: W, height: H })));
  const area = `${path} L${X(hi)} ${zero} L${X(lo)} ${zero} Z`;
  svg.append(s("path", { d: area, fill: "var(--ok)", "fill-opacity": 0.14, "clip-path": "url(#pay-up)" }));
  svg.append(s("path", { d: area, fill: "var(--liability)", "fill-opacity": 0.12, "clip-path": "url(#pay-dn)" }));
  svg.append(s("line", { x1: PL, x2: W - PR, y1: zero, y2: zero, stroke: "var(--rule)" }));
  svg.append(s("path", { d: path, fill: "none", stroke: `var(--${side})`, "stroke-width": 2 }));
  for (const [v, lab] of [[net, btcText(net, 4)], [Math.min(...ys), btcText(Math.min(...ys), 4)]]) {
    svg.append(s("text", { x: PL - 6, y: Y(v) + 4, "text-anchor": "end", class: "tick", text: lab }));
  }
  // Strikes label below the plot; breakeven and prices label above, on two rows when close.
  const rows = [[], []];
  const mark = (p, lab, cls, top) => {
    if (!isNum(p) || p < lo || p > hi) return;
    const x = X(p);
    svg.append(s("line", { x1: x, x2: x, y1: top ? PT - 4 : PT, y2: H - PB, class: cls }));
    let y = H - 6;
    if (top) {
      const row = rows[0].every((o) => Math.abs(o - x) > 64) ? 0 : 1;
      rows[row].push(x);
      y = row === 0 ? 10 : 22;
    }
    svg.append(s("text", { x, y, "text-anchor": "middle", class: "tick", text: lab }));
  };
  mark(ks, `短腿 ${usd(ks)}`, "pm strike", false);
  mark(kl, `保护腿 ${usd(kl)}`, "pm strike", false);
  mark(t0Spot, "锁定时价格", "pm t0", true);
  if (isNum(t1Spot) && Math.abs(t1Spot - (t0Spot || 0)) > (hi - lo) * 0.01) mark(t1Spot, "最新价格", "pm t1", true);
  mark(be, "盈亏平衡", "pm be", true);
  mark(settle, "交割价", "pm settle", true);
  wrap.append(svg, h("p", { class: "muted small", text: `到期静态赔付（币本位，按锁定时扣费后信用）：到期价在短腿外收下全部信用；${side === "put"
    ? "越过保护腿后美元亏损封顶，但 BTC 数随价格下行继续增加。" : "越过保护腿后美元亏损封顶，BTC 数随价格上行逐步减少。"}` }));
  return wrap;
}

// ── process over time ────────────────────────────
const FLOW_SIGN = { bullish: 1, neutral_to_bullish: 1, bearish: -1, neutral_to_bearish: -1 };
const GAMMA_TONE = { POSITIVE_GAMMA_PINNING: "var(--depth)", NEGATIVE_GAMMA_AMPLIFYING: "var(--neg-gamma)", TRANSITION: "var(--ink-3)" };   // a regime word, not a caution (docs/opus/23 §1.1)
const hhmm = new Intl.DateTimeFormat("zh-CN", { timeZone: "Asia/Shanghai", hour: "2-digit", minute: "2-digit", hour12: false });
const mdOf = (ms) => new Intl.DateTimeFormat("zh-CN", { timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit" }).format(new Date(ms));
const mdhm = new Intl.DateTimeFormat("zh-CN", { timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false });

/**
 * Floating PnL the way Deribit shows an open option position: per leg (mark − entry)
 * × signed size, summed; no fees, no close cost (a held spread is settled, not closed).
 * A credit spread's profit is capped at its entry credit, so what is left to earn is
 * the spread's current mark value.
 */
function floatView(series, seriesError) {
  const pts = series?.points || [];
  const p = [...pts].reverse().find((x) => isNum(x.float_pnl_btc));
  if (!p) {
    const last = pts[pts.length - 1];
    const why = last?.float_gaps?.length ? [...new Set(last.float_gaps.map(gapCn))].join("、")
      : series ? "标记价不可用" : seriesError ? `过程读取失败：${seriesError}` : "正在读取…";
    return h("div", { class: "ld-result" }, h("b", { text: "锁定以来浮动盈亏" }), h("span", { text: why }));
  }
  const v = p.float_pnl_btc, spot = p.spot_usd;
  const captured = isNum(p.max_profit_btc) && p.max_profit_btc > 0 ? v / p.max_profit_btc : null;
  return h("div", { class: `ld-result${v >= 0 ? " ok" : " bad"}` },
    h("b", { text: "锁定以来浮动盈亏" }),
    h("span", { class: "num", text: `${signedBtc(v)}${isNum(spot) ? `，约 ${v < 0 ? "−" : "+"}${usd(Math.abs(v * spot))} 美元` : ""}` }),
    h("span", { class: "ld-cap", text: [
      `最大盈利 ${btcText(p.max_profit_btc)}（锁定时开仓信用）`,
      `剩余可赚 ${btcText(p.remaining_credit_btc)}`,
      isNum(captured) ? `浮动盈亏占最大盈利 ${(captured * 100).toFixed(0)}%` : null].filter(Boolean).join(" · ") }),
    h("small", { text: `＝ 每条腿（当前标记价 − 锁定时成交价）× 方向，相加；与 Deribit 组合浮动盈亏同口径，不含手续费和平仓价差。截至 ${clock(p.asof_ms ?? p.recorded_at_ms)}；持有到期按交割价结算。` }));
}

/** Median of the sampling intervals, so the page states the real cadence. */
export function cadence(points) {
  const t = points.map((p) => p.asof_ms ?? p.recorded_at_ms).filter(isNum).sort((a, b) => a - b);
  const gaps = t.slice(1).map((v, i) => v - t[i]).sort((a, b) => a - b);
  return gaps.length ? gaps[Math.floor(gaps.length / 2)] : null;
}

/**
 * Three lanes sharing one time axis: price against the fixed liability lines,
 * the floating PnL (Deribit marks) under its capped maximum, and state strips
 * (space gate, active flow relative to this side, gamma regime).
 */
export function processView(series, c, { be }) {
  const wrap = h("div", { class: "process" });
  const pts = (series?.points || []).filter((p) => isNum(p.asof_ms ?? p.recorded_at_ms));
  if (pts.length < 2) {
    wrap.append(h("p", { class: "muted small", text: pts.length ? "只有锁定时一个点，第二个采样点到来后显示过程。" : "还没有可读的采样点。" }));
    return wrap;
  }
  const side = c.side, ks = c.short_strike_usd, kl = c.long_strike_usd;
  const T = (p) => p.asof_ms ?? p.recorded_at_ms;
  const t0 = T(pts[0]), t1 = T(pts[pts.length - 1]);
  const W = 720, PL = 78, PR = 14;
  const lanes = { price: [14, 150], result: [182, 244], strips: [258, 300] };
  const H = 322;
  const X = (t) => PL + (t - t0) / Math.max(1, t1 - t0) * (W - PL - PR);
  const svg = s("svg", { viewBox: `0 0 ${W} ${H}`, class: "process-svg", role: "img", "aria-label": "锁定后过程" });

  // lane 1: price vs fixed lines
  const prices = pts.map((p) => p.spot_usd).filter(isNum);
  const levels = [ks, kl, be].filter(isNum);
  let lo = Math.min(...prices, ...levels), hi = Math.max(...prices, ...levels);
  const pad = (hi - lo) * 0.08 || 50; lo -= pad; hi += pad;
  const [py0, py1] = lanes.price;
  const Y = (v) => py1 - (v - lo) / (hi - lo) * (py1 - py0);
  if (isNum(ks) && isNum(kl)) {
    const top = Y(Math.max(ks, kl)), bottom = Y(Math.min(ks, kl));
    svg.append(s("rect", { x: PL, y: top, width: W - PL - PR, height: bottom - top, fill: `var(--${side}-soft)` }));
  }
  const labelYs = [];
  for (const [v, dash] of [[ks, ""], [kl, "4 3"], [be, "2 3"]]) {
    if (!isNum(v)) continue;
    svg.append(s("line", { x1: PL, x2: W - PR, y1: Y(v), y2: Y(v), stroke: `var(--${side})`, "stroke-dasharray": dash, "stroke-width": 1.2 }));
    // Keep axis labels at least 11px apart when two lines sit close together.
    let ly = Y(v) + 3;
    while (labelYs.some((o) => Math.abs(o - ly) < 11)) ly += (ly < (py0 + py1) / 2 ? -11 : 11);
    labelYs.push(ly);
    svg.append(s("text", { x: PL - 4, y: ly, "text-anchor": "end", class: "tick", text: usd(v) }));
  }
  const line = (rows, val, Yf) => rows.filter((p) => isNum(val(p)))
    .map((p, i) => `${i ? "L" : "M"}${X(T(p)).toFixed(1)} ${Yf(val(p)).toFixed(1)}`).join(" ");
  svg.append(s("path", { d: line(pts, (p) => p.spot_usd, Y), fill: "none", stroke: "var(--depth)", "stroke-width": 1.8 }));
  svg.append(s("text", { x: PL, y: py0 - 4, class: "lane", text: "现价（蓝）与锁定时的短腿、保护腿（虚线）、盈亏平衡（点线）" }));

  // lane 2: reference result
  const [ry0, ry1] = lanes.result;
  const res = pts.filter((p) => isNum(p.float_pnl_btc));
  const cap = res.map((p) => p.max_profit_btc).find(isNum);
  const lane2Title = series.real_pnl_aligned
    ? "实盘入场以来浮动盈亏（实盘成本 + 标记价口径，BTC；虚线为实盘最大盈利）"
    : "锁定以来浮动盈亏（Deribit 标记价口径，BTC；虚线为最大盈利）";
  svg.append(s("text", { x: PL, y: ry0 - 4, class: "lane", text: lane2Title }));
  if (res.length) {
    const rv = res.map((p) => p.float_pnl_btc);
    const rmax = Math.max(0, ...rv, isNum(cap) ? cap : 0), rmin = Math.min(0, ...rv);
    const span = (rmax - rmin) || 0.001;
    const RY = (v) => ry1 - (v - rmin) / span * (ry1 - ry0);
    svg.append(s("line", { x1: PL, x2: W - PR, y1: RY(0), y2: RY(0), stroke: "var(--rule)" }));
    if (isNum(cap)) svg.append(s("line", { x1: PL, x2: W - PR, y1: RY(cap), y2: RY(cap), stroke: "var(--ok)", "stroke-dasharray": "4 3" }));
    svg.append(s("text", { x: PL - 4, y: RY(rmax) + 3, "text-anchor": "end", class: "tick", text: rmax.toFixed(4) }));
    if (rmin < 0) svg.append(s("text", { x: PL - 4, y: RY(rmin) + 3, "text-anchor": "end", class: "tick", text: rmin.toFixed(4) }));
    svg.append(s("path", { d: line(res, (p) => p.float_pnl_btc, RY), fill: "none", stroke: "var(--ink-2)", "stroke-width": 1.4 }));
    for (const p of res) svg.append(s("circle", { cx: X(T(p)), cy: RY(p.float_pnl_btc), r: 1.7,
      fill: p.float_pnl_btc >= 0 ? "var(--ok)" : "var(--liability)" }));
  } else {
    svg.append(s("text", { x: PL + 8, y: (ry0 + ry1) / 2, class: "tick", text: "两腿标记价不可用，无法计算浮动盈亏" }));
  }

  // lane 3: state strips
  const strips = [
    ["FMZ 门（参）", (p) => (p.space_gate_state === "STRUCTURE_ELIGIBLE" ? "var(--ok)" : p.space_gate_state ? "var(--warn)" : null)],
    ["主动成交", (p) => {
      if (p.flow_ready === false || !p.flow_direction) return null;
      const sgn = FLOW_SIGN[p.flow_direction];
      return !sgn ? "var(--ink-3)" : sgn > 0 ? "var(--depth)" : "var(--ink-2)";
    }],
    ["Gamma", (p) => GAMMA_TONE[p.gamma_regime] || (p.gamma_regime ? "var(--ink-3)" : null)],
  ];
  strips.forEach(([label, tone], i) => {
    const y = lanes.strips[0] + i * 14;
    svg.append(s("text", { x: PL - 4, y: y + 9, "text-anchor": "end", class: "tick", text: label }));
    pts.forEach((p, j) => {
      const color = tone(p);
      const x0 = X(T(p)), x1 = j + 1 < pts.length ? X(T(pts[j + 1])) : W - PR;
      svg.append(s("rect", { x: x0, y, width: Math.max(1, x1 - x0), height: 10, fill: color || "var(--paper-2)", "fill-opacity": color ? 0.75 : 1 }));
    });
  });

  // gaps and time axis
  for (const g of series.gaps || []) {
    if (!isNum(g.recorded_at_ms) || g.recorded_at_ms < t0 || g.recorded_at_ms > t1) continue;
    svg.append(s("line", { x1: X(g.recorded_at_ms), x2: X(g.recorded_at_ms), y1: py1 + 2, y2: py1 + 8,
      stroke: "var(--liability)", "stroke-width": 1.5 }));
  }
  const fmt = t1 - t0 > 20 * 3.6e6 ? mdhm : hhmm;
  for (let i = 0; i <= 5; i++) {
    const t = t0 + (t1 - t0) * i / 5;
    svg.append(s("text", { x: X(t), y: H - 2, "text-anchor": i === 0 ? "start" : i === 5 ? "end" : "middle", class: "tick",
      text: fmt.format(new Date(t)) }));
  }

  // hover read-out
  const cross = s("line", { y1: py0, y2: lanes.strips[1], stroke: "var(--ink-3)", "stroke-dasharray": "2 2", visibility: "hidden" });
  svg.append(cross);
  const tip = h("div", { class: "process-tip", hidden: true });
  const hit = s("rect", { x: PL, y: 0, width: W - PL - PR, height: H, fill: "transparent" });
  hit.addEventListener("mousemove", (ev) => {
    const box = svg.getBoundingClientRect();
    const vx = (ev.clientX - box.left) / box.width * W;
    const t = t0 + (vx - PL) / (W - PL - PR) * (t1 - t0);
    const p = pts.reduce((a, b) => (Math.abs(T(b) - t) < Math.abs(T(a) - t) ? b : a));
    cross.setAttribute("x1", X(T(p))); cross.setAttribute("x2", X(T(p))); cross.setAttribute("visibility", "visible");
    const gate = p.space_gate_state === "STRUCTURE_ELIGIBLE" ? "放行" : p.space_gate_state ? "关闭" : "未知";
    tip.textContent = [mdhm.format(new Date(T(p))),
      `现价 ${usd(p.spot_usd)}，短腿距离 ${signedPct(p.short_distance_pct)}`,
      isNum(p.float_pnl_btc) ? `浮动盈亏 ${signedBtc(p.float_pnl_btc)}，剩余可赚 ${btcText(p.remaining_credit_btc)}` : "浮动盈亏无法计算（早期样本已精简或缺标记价）",
      `FMZ 空间门${gate}（仅参考），${p.flow_ready === false ? "主动成交未就绪" : FLOW_DIR_CN[p.flow_direction] || "主动成交方向不明"}`].join("\n");
    tip.hidden = false;
    tip.style.left = `${Math.min(box.width - 230, Math.max(0, ev.clientX - box.left + 12))}px`;
    tip.style.top = `${ev.clientY - box.top + 12}px`;
  });
  hit.addEventListener("mouseleave", () => { tip.hidden = true; cross.setAttribute("visibility", "hidden"); });
  svg.append(hit);

  const med = cadence(pts);
  wrap.append(svg, tip, h("p", { class: "muted small", text: [
    `${pts.length} 个点${series.thinned ? "（已均匀抽样显示）" : ""}`,
    isNum(med) ? `实测采样间隔中位数 ${dur(med)}` : null,
    (series.gaps || []).length ? `红色刻度为采样缺口（${series.gaps.length} 次）` : null,
    "状态条只记读数：FMZ 原生门绿为放行、琥珀为关闭（只作参考，不是准入）；主动成交蓝为买方占优、深灰为卖方占优、浅灰为均衡；Gamma 蓝为正、紫为负、琥珀为过渡；空白为缺数据",
  ].filter(Boolean).join("；") + "。" }));
  return wrap;
}
