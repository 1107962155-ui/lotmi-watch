#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""每日利润日报（早晚各一次）：新增签收 / 累计利润 / 冲销退款（含部分退款）/ 未签收预估净利。

防重复：累计全量重算、按货件编号去重；新增签收按「签收日期（应计日期）」+ 已上报日期清单去重。
部分退款：收入取退款后净值；成本只算剩余商品（全额退款且被平台销毁/移交的，货损计入成本）。
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
from collections import Counter, defaultdict
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

import cloud_watch as cw  # noqa: E402

BJ = dt.timezone(dt.timedelta(hours=8))
STATE = BASE / "daily_state.json"
SUMMARY = BASE / "daily_summary.json"

# 后台状态：这些一律默认货损（成本按全部数量扣除）
LOSS_STATES = {"Деньги возвращены", "Утилизирован", "На утилизации", "На складе",
               "Передан партнёру", "Утилизирован маркетплейсом", "В пути", "Уточняем статус"}
MONEY_STATES = {"Деньги возвращены", "Вы вернули часть денег", "Компенсировали покупателю"}


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def fetch_all_active(since: dt.datetime) -> list[dict]:
    out, cursor = [], ""
    while True:
        payload = {"filter": {"since": since.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                              "to": now_utc().strftime("%Y-%m-%dT%H:%M:%SZ"),
                              "statuses": ["awaiting_packaging", "awaiting_deliver", "delivering"]},
                   "limit": 100, "sort_dir": "DESC"}
        if cursor:
            payload["cursor"] = cursor
        resp = cw.api_post("/v4/posting/fbs/list", payload)
        batch = resp.get("postings") or []
        out.extend(batch)
        cursor = resp.get("cursor") or ""
        if not resp.get("has_next") or not batch or len(out) >= 1000:
            break
    return out


def fetch_return_states() -> dict:
    """货件号 → 退货状态名（优先退款/销毁类）。"""
    out: dict = defaultdict(list)
    last_id = 0
    while True:
        payload = {"filter": {"created_at": {"from": "2026-06-01T00:00:00Z",
                                             "to": now_utc().strftime("%Y-%m-%dT%H:%M:%SZ")}},
                   "limit": 1000}
        if last_id:
            payload["last_id"] = last_id
        resp = cw.api_post("/v2/returns/rfbs/list", payload)
        batch = resp.get("returns") or []
        for r in batch:
            st = (r.get("state") or {}).get("state_name") or ""
            out[r.get("posting_number")].append(st)
        if not batch or len(batch) < 1000:
            break
        last_id = batch[-1].get("return_id") or 0
    primary = {}
    for pn, states in out.items():
        for pref in (MONEY_STATES, LOSS_STATES):
            hit = [s for s in states if s in pref]
            if hit:
                primary[pn] = hit[0]
                break
        else:
            primary[pn] = states[0]
    return primary


def load_push_token() -> str:
    token = os.environ.get("PUSHPLUS_TOKEN", "").strip()
    if token:
        return token
    cfg = BASE.parent / "监听配置.json"
    if cfg.exists():
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
            return str((data.get("push") or {}).get("token") or "").strip()
        except Exception:
            pass
    return ""


def load_costs_any() -> dict:
    costs = cw.load_costs()
    if costs:
        return costs
    report = BASE.parent / "利润报表-已签收实算+未签收预估.xlsx"
    if report.exists():
        try:
            from openpyxl import load_workbook
            wb = load_workbook(report, data_only=True)
            ws = wb["SKU成本表"]
            out = {}
            for r in range(2, ws.max_row + 1):
                sku = ws.cell(row=r, column=2).value
                v = ws.cell(row=r, column=7).value
                if sku and isinstance(v, (int, float)):
                    out[str(sku)] = float(v)
            return out
        except Exception as exc:  # noqa: BLE001
            print(f"读本地成本失败：{exc}")
    return {}


def ad_cny_for(posting: dict, order_date: dt.date, rate) -> float:
    """该订单应付广告费（CNY）：优先用广告归因报表的实际扣费，其次近 7 天单均。"""
    ctx = getattr(cw, "AD_CTX", None)
    if ctx is None or not rate:
        return 0.0
    exact = ctx.lookup_order_charge(posting.get("order_number") or "",
                                    posting.get("posting_number") or "")
    if exact and exact.get("charge"):
        return float(exact["charge"]) / rate
    offers = [pr.get("offer_id") or "" for pr in posting.get("products") or []]
    ad_rub, _est = ctx.ad_fee_for_order(offers, order_date, 7)
    return ad_rub / rate


def main() -> None:
    cw.PUSHPLUS_TOKEN = load_push_token()
    costs = load_costs_any()
    cw.init_ads()
    now = dt.datetime.now(BJ)
    print(f"日报时间：{now:%Y-%m-%d %H:%M}，成本 {len(costs)} 个货号")

    postings = cw.fetch_delivered()
    accruals = cw.fetch_accruals([p["posting_number"] for p in postings])
    types = cw.fetch_types()
    return_states = fetch_return_states()
    stats, gstats, _ = cw.build_stats(postings, accruals, types)

    # 汇率（RUB/CNY）按下单日反推
    rates_by_date: dict = {}
    for p in postings:
        listed = sum(float(pr["price"]["amount"]) * int(pr.get("quantity") or 1)
                     for pr in p.get("products") or [] if pr.get("price"))
        rev = sum(float((a.get("seller_price") or {}).get("amount") or 0) * int(a.get("quantity") or 1)
                  for a in accruals.get(p["posting_number"], [])
                  if types.get(a.get("type_id")) == "SaleCommission")
        if listed > 0 and 8 <= rev / listed <= 16:
            day = dt.datetime.fromisoformat(p["in_process_at"].replace("Z", "+00:00")).astimezone(BJ).date()
            rates_by_date[day] = max(rates_by_date.get(day, 0), rev / listed)

    def rate_for(day: dt.date):
        best = None
        for d in sorted(rates_by_date):
            if d <= day:
                best = rates_by_date[d]
        return best or (max(rates_by_date.values()) if rates_by_date else 12.4)

    rows = []
    for p in postings:
        pn = p["posting_number"]
        acc = accruals.get(pn, [])
        order_dt = dt.datetime.fromisoformat(p["in_process_at"].replace("Z", "+00:00")).astimezone(BJ)
        acc_dates = [a.get("accrual_date") for a in acc if a.get("accrual_date")]
        sign_date = dt.date.fromisoformat(Counter(acc_dates).most_common(1)[0][0]) if acc_dates else None

        sale_by_sku: dict = defaultdict(float)
        comm = deliv = other = 0.0
        has_neg = False
        for a in acc:
            name = types.get(a.get("type_id"))
            amt = float(a.get("accrued", {}).get("amount") or 0)
            sp = a.get("seller_price") or {}
            if name == "SaleCommission":
                if sp.get("amount") is not None:
                    sale_by_sku[a.get("sku")] += float(sp["amount"]) * int(a.get("quantity") or 1)
                    if float(sp["amount"]) < 0:
                        has_neg = True
                comm += amt
            elif name == "RfbsGlobalDelivery":
                deliv += amt
            else:
                other += amt
        sale = sum(sale_by_sku.values())
        rate = rate_for(order_dt.date())
        net_rub = sale + comm + deliv + other
        net_cny = net_rub / rate if rate else None
        state = return_states.get(pn, "")
        loss = state in LOSS_STATES          # 严格按后台状态：默认货损
        full_reversal = has_neg and net_rub <= 0.5
        reversal_flag = full_reversal or (has_neg and state in MONEY_STATES)
        partial_refund = has_neg and not reversal_flag and bool(state)

        # 成本：正常按全部数量；部分退款按剩余（有净销售）的商品；全额退款且销毁的算货损
        cost_sum = 0.0
        missing = False
        kept_qty = 0
        for pr in p.get("products") or []:
            offer = pr.get("offer_id") or ""
            sku = pr.get("sku")
            qty = int(pr.get("quantity") or 1)
            if reversal_flag or loss:
                keep = qty                      # 默认货损，全部数量计成本
            elif partial_refund:
                keep = qty if sale_by_sku.get(sku, 0) > 0.5 else 0
            else:
                keep = qty
            kept_qty += keep
            if keep:
                c = costs.get(str(offer))
                if c is None:
                    missing = True
                else:
                    cost_sum += c * keep
        ad_cny = ad_cny_for(p, order_dt.date(), rate)
        profit = (net_cny - cost_sum - ad_cny) if (net_cny is not None and not missing) else None
        rows.append({"posting": pn, "sign_date": sign_date, "net_cny": net_cny, "cost": cost_sum,
                     "ad_cny": ad_cny, "profit": profit, "reversal": reversal_flag,
                     "full_reversal": full_reversal,
                     "partial": partial_refund, "missing": missing, "kept_qty": kept_qty,
                     "items": [{"offer": pr.get("offer_id") or "", "sku": str(pr.get("sku"))}
                               for pr in p.get("products") or []]})

    normal = [r for r in rows if not r["reversal"]]
    cb = [r for r in rows if r["reversal"]]

    # 新增签收：已上报签收日期去重
    state = {"reported_sign_dates": [], "last_run": None}
    if STATE.exists():
        try:
            state = json.loads(STATE.read_text(encoding="utf-8"))
        except Exception:
            pass
    reported = set(state.get("reported_sign_dates") or [])
    sign_dates = {r["sign_date"] for r in normal if r["sign_date"]}
    first_run = not reported
    unreported = set() if first_run else {d for d in sign_dates if d.isoformat() not in reported}
    unreported = {d for d in unreported if (now.date() - d).days <= 60}
    new_dates = sorted(unreported)
    new_rows = [r for r in normal if r["sign_date"] in unreported]
    state["reported_sign_dates"] = sorted(reported | {d.isoformat() for d in sign_dates})
    state["last_run"] = now.strftime("%Y-%m-%dT%H:%M:%S%z")
    STATE.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")

    def agg(items):
        ok = [r for r in items if r["profit"] is not None]
        return {"count": len(items), "net": sum(r["net_cny"] or 0 for r in items),
                "cost": sum(r["cost"] for r in items if r["profit"] is not None),
                "ad": sum(r.get("ad_cny") or 0 for r in items if r["profit"] is not None),
                "profit": sum(r["profit"] for r in ok), "missing": len(items) - len(ok)}

    new_agg = agg(new_rows)
    total = agg(normal)
    cb_agg = agg(cb)
    partial_count = sum(1 for r in cb if not r.get("full_reversal"))

    # 未签收预估净利
    active = fetch_all_active(now - dt.timedelta(days=30))
    est_net = est_profit = 0.0
    est_missing = 0
    stat_map = stats
    for p in active:
        order_dt = dt.datetime.fromisoformat(p["in_process_at"].replace("Z", "+00:00")).astimezone(BJ)
        rate = rate_for(order_dt.date())
        weight = sum(float(pr.get("weight") or 0) * int(pr.get("quantity") or 1) for pr in p.get("products") or [])
        p_net = p_cost = 0.0
        p_missing = False
        for pr in p.get("products") or []:
            offer = pr.get("offer_id") or ""
            qty = int(pr.get("quantity") or 1)
            listed = float(pr["price"]["amount"]) * qty if pr.get("price") else 0.0
            st = stat_map.get(offer)
            if st:
                factor = st.get("factor") if st.get("factor") is not None else gstats["factor"]
                cr = st.get("comm") if st.get("comm") is not None else gstats["comm"]
                orr = st.get("other") if st.get("other") is not None else gstats["other"]
                du = st.get("deliv") if st.get("deliv") is not None else gstats["deliv"]
                rev = listed * (rate or 0) * factor
                p_net += rev + rev * cr + rev * orr + du * qty
            else:
                rev = listed * (rate or 0)
                p_net += rev + rev * gstats["comm"] + rev * gstats["other"] + gstats["deliv"]
            c = costs.get(str(offer))
            if c is None:
                p_missing = True
            else:
                p_cost += c * qty
        if p_net:
            est_net += p_net / rate if rate else 0
        if p_missing:
            est_missing += 1
        else:
            est_profit += ((p_net / rate if rate else 0) - p_cost
                           - ad_cny_for(p, order_dt.date(), rate))
    active_cost_ok = len(active) - est_missing

    # 新增签收明细（带图片）+ 月度/回款
    new_skus = [it["sku"] for r in new_rows for it in r.get("items", [])]
    try:
        images = cw.fetch_image_urls(new_skus) if new_skus else {}
    except Exception:
        images = {}

    today = now.date()
    cur_m = today.strftime("%Y-%m")
    prev_m = (today.replace(day=1) - dt.timedelta(days=1)).strftime("%Y-%m")
    month_stats = {}
    for r in normal:
        if not r["sign_date"]:
            continue
        m = r["sign_date"].strftime("%Y-%m")
        st = month_stats.setdefault(m, {"count": 0, "net": 0.0, "cost": 0.0, "profit": 0.0})
        st["count"] += 1
        st["net"] += r["net_cny"] or 0
        if r["profit"] is not None:
            st["cost"] += r["cost"]
            st["profit"] += r["profit"]
    cash = [{"month": r["sign_date"].strftime("%Y-%m"), "day": r["sign_date"].day, "net": r["net_cny"] or 0}
            for r in rows if r["sign_date"]]
    def cash_sum(month, dmin, dmax):
        return sum(c["net"] for c in cash if c["month"] == month and dmin <= c["day"] <= dmax)
    cur_1_15 = cash_sum(cur_m, 1, 15)
    cur_16 = cash_sum(cur_m, 16, 31)
    prev_16 = cash_sum(prev_m, 16, 31)
    payout_cur = cur_1_15 + prev_16
    payout_next = cur_16
    cur_st = month_stats.get(cur_m, {"count": 0, "profit": 0.0})
    prev_st = month_stats.get(prev_m, {"count": 0, "profit": 0.0})

    # 今日出单利润 + 平台待结余额
    start_today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start_yest = start_today - dt.timedelta(days=1)
    try:
        resp = cw.api_post("/v4/posting/fbs/list", {"filter": {
            "since": start_yest.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "to": now.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "statuses": ["awaiting_packaging", "awaiting_deliver", "delivering", "delivered"]},
            "limit": 100, "sort_dir": "DESC"})
        today_posts = resp.get("postings") or []
    except Exception:
        today_posts = []
    today_cnt = 0
    today_profit = 0.0
    today_missing = 0
    yest_cnt = 0
    yest_profit = 0.0
    yest_missing = 0
    for p in today_posts:
        od = dt.datetime.fromisoformat(p["in_process_at"].replace("Z", "+00:00")).astimezone(BJ)
        if od.date() == start_today.date():
            today_cnt += 1
        elif od.date() == start_yest.date():
            yest_cnt += 1
        else:
            continue
        rate = rate_for(od.date())
        p_net = p_cost = 0.0
        miss = False
        for pr in p.get("products") or []:
            offer = pr.get("offer_id") or ""
            qty = int(pr.get("quantity") or 1)
            listed = float(pr["price"]["amount"]) * qty if pr.get("price") else 0.0
            st = stats.get(offer) or {}
            factor = st.get("factor") if st.get("factor") is not None else gstats["factor"]
            cr = st.get("comm") if st.get("comm") is not None else gstats["comm"]
            orr = st.get("other") if st.get("other") is not None else gstats["other"]
            du = st.get("deliv") if st.get("deliv") is not None else gstats["deliv"]
            rev = listed * (rate or 0) * factor
            p_net += rev + rev * cr + rev * orr + du * qty
            c = costs.get(str(offer))
            if c is None:
                miss = True
            else:
                p_cost += c * qty
        if miss:
            if od.date() == start_today.date():
                today_missing += 1
            else:
                yest_missing += 1
        elif od.date() == start_today.date():
            today_profit += (p_net / (rate or 1)) - p_cost - ad_cny_for(p, od.date(), rate)
        else:
            yest_profit += (p_net / (rate or 1)) - p_cost - ad_cny_for(p, od.date(), rate)

    # 余额报告只认 1-15 / 16-月末 周期，必须按周期窗口查
    ws_start = today.replace(day=1) if today.day <= 15 else today.replace(day=16)
    prev_end = ws_start - dt.timedelta(days=1)
    prev_start = prev_end.replace(day=1) if prev_end.day <= 15 else prev_end.replace(day=16)
    closing_rub, pays = 0.0, []
    bal = {}
    for dfrom, dto in ((ws_start, today), (prev_start, prev_end)):
        try:
            bals = cw.api_post("/v1/finance/balance", {
                "date_from": dfrom.isoformat(), "date_to": dto.isoformat()})
            bt = bals.get("total") or {}
            closing_rub = float((bt.get("closing_balance") or {}).get("value") or 0)
            pays = [abs(float(x.get("value") or 0)) for x in (bt.get("payments") or [])
                    if float(x.get("value") or 0) != 0]
            if closing_rub or pays:
                bal = bals
                break
        except Exception:
            continue

    def _v(obj) -> float:
        return float((obj or {}).get("value") or 0)

    _bt = bal.get("total") or {}
    opening_rub = _v(_bt.get("opening_balance"))
    accrued_rub = _v(_bt.get("accrued"))
    paid_rub = sum(_v(x) for x in (_bt.get("payments") or []))
    _cf = bal.get("cashflows") or {}
    sales_rub = _v((_cf.get("sales") or {}).get("amount"))
    sales_fee_rub = _v((_cf.get("sales") or {}).get("fee"))
    returns_rub = _v((_cf.get("returns") or {}).get("amount"))
    _svc = {s.get("name"): _v(s.get("amount")) for s in (_cf.get("services") or [])}
    ad_cpo_rub = _svc.get("promotion_with_cost_per_order", 0.0)
    ad_other_rub = sum(v for k, v in _svc.items()
                       if ("promotion" in str(k) or "advert" in str(k))
                       and k != "promotion_with_cost_per_order")

    last_pay = max(pays) if pays else 0.0
    fx = rate_for(today)
    closing_cny = closing_rub / fx if fx else 0
    last_pay_cny = last_pay / fx if fx else 0
    opening_cny = opening_rub / fx if fx else 0
    accrued_cny = accrued_rub / fx if fx else 0
    paid_cny = paid_rub / fx if fx else 0
    reach = closing_cny >= 6500
    # 新增签收固定按“前一天”统计
    yday = now.date() - dt.timedelta(days=1)
    new_dates = [yday]
    new_rows = [r for r in normal if r["sign_date"] == yday]
    new_agg = agg(new_rows)
    y_cb = [r for r in cb if r["sign_date"] == yday]
    y_cb_profit = sum(r["profit"] for r in y_cb if r["profit"] is not None)
    y_cb_missing = sum(1 for r in y_cb if r["profit"] is None)
    y_net = new_agg["profit"] + y_cb_profit
    first_run = False
    _sd = [r["sign_date"] for r in normal if r["sign_date"]]
    sign_range = f"{min(_sd):%m-%d} ~ {max(_sd):%m-%d}" if _sd else "-"
    _cd = [r["sign_date"] for r in cb if r["sign_date"]]
    cb_range = f"{min(_cd):%m-%d} ~ {max(_cd):%m-%d}" if _cd else "-"

    _slot = "noon" if now.hour < 18 else "night"
    _sent_path = BASE / "daily_sent.json"
    try:
        _sent = json.loads(_sent_path.read_text(encoding="utf-8"))
    except Exception:
        _sent = {}
    if _sent.get("date") == now.date().isoformat() and _sent.get("slot") == _slot:
        print("本时段日报已发送过，跳过")
        return
    _rl = {}
    for _cand in (BASE / "退货损失.json", BASE.parent / "退货损失.json"):
        try:
            _rl = json.loads(_cand.read_text(encoding="utf-8"))
            break
        except Exception:
            continue

    ad_all = (total.get("ad") or 0) + (cb_agg.get("ad") or 0)
    lines = [f"**📊 Lotmi 利润日报 {now:%Y-%m-%d %H:%M}**", "",
             f"昨日出单：{yest_cnt} 笔，预估净利合计 **{yest_profit:,.2f} 元**" +
             (f"（缺成本 {yest_missing} 笔未计入）" if yest_missing else ""),
             f"今日出单：{today_cnt} 笔，预估净利合计 **{today_profit:,.2f} 元**" +
             (f"（缺成本 {today_missing} 笔未计入）" if today_missing else ""),
             (f"累计广告费（已从利润扣除）：{ad_all:,.2f} 元" if ad_all else "广告费：未接入"),
             ""]
    if first_run:
        lines += [f"**首次运行：已记录 {len(sign_dates)} 个签收日、{total['count']} 笔已签收作为基线**", ""]
    elif new_dates:
        if new_agg["count"] == 0 and not y_cb:
            lines.append(f"**{yday:%m-%d} 无新增签收**")
            lines.append("")
        else:
            lines.append(f"**{yday:%m-%d} 新增签收：{new_agg['count']} 笔，签收毛利 {new_agg['profit']:,.2f} 元**")
            if y_cb:
                lines.append(f"退款/销毁/拒收：{len(y_cb)} 笔，亏损 {y_cb_profit:,.2f} 元" +
                             (f"（缺成本 {y_cb_missing} 笔未计入）" if y_cb_missing else ""))
                lines.append(f"**{yday:%m-%d} 净毛利：{y_net:,.2f} 元**")
        # 每笔新签收的货件编号 / 货号 / 图片（最多列 15 笔）
        for r in new_rows[:15]:
            it = r.get("items") or [{}]
            offer = "、".join(i.get("offer", "") for i in it if i.get("offer")) or "、".join(str(i.get("sku", "")) for i in it if i.get("sku"))
            profit_txt = f"{r['profit']:,.2f} 元" if r["profit"] is not None else "缺成本"
            lines.append("")
            lines.append(f"📦 {r['posting']}｜{offer}｜净利 {profit_txt}")
            url = images.get(it[0].get("sku", ""))
            if url:
                lines.append(f"   ![图]({url})")
        if len(new_rows) > 15:
            lines.append(f"   …其余 {len(new_rows) - 15} 笔略")
        if new_agg["count"]:
            lines += [f"新增净结算：{new_agg['net']:,.2f} 元 · 新增成本：{new_agg['cost']:,.2f} 元"
                      + (f" · 新增广告费：{new_agg['ad']:,.2f} 元" if new_agg.get("ad") else ""),
                      f"新增净利：**{new_agg['profit']:,.2f} 元**", ""]
    else:
        lines += [f"**{yday:%m-%d} 无新增签收**", ""]
    lines += [
        f"**累计已签收（{sign_range}）：{total['count']} 笔**",
        "",
        f"累计净利润（已扣广告）：**{total['profit']:,.2f} 元**" + (f"（缺成本 {total['missing']} 笔未计入）" if total['missing'] else ""),
        f"有成本覆盖：{total['count'] - total['missing']}/{total['count']} 笔",

        "",
        f"冲销/退款（{cb_range}）：{cb_agg['count']} 笔（含部分退款 {partial_count} 笔），实际净利 **{cb_agg['profit']:,.2f} 元**"
        f"（净结算 {cb_agg['net']:,.2f} 元，剩余成本 {cb_agg['cost']:,.2f} 元）"
        + (f"；缺成本 {cb_agg['missing']} 笔未计入" if cb_agg['missing'] else ""),
        "",
        f"未签收退货货损：{_rl.get('未签收退货货损', 0):,.2f} 元（{_rl.get('未签收笔数', 0)} 笔，缺成本 {_rl.get('未签收缺成本', 0)} 笔）",
        f"已签收待冲销货损：{_rl.get('已签收待冲销货损', 0):,.2f} 元（{_rl.get('已签收待冲销笔数', 0)} 笔）",
        "",
        f"**未签收预估净利（已扣广告）：{est_profit:,.2f} 元**",
        f"进行中：{len(active)} 笔（有成本 {active_cost_ok} 笔，缺成本 {est_missing} 笔）",
        "",
        f"本月利润：{cur_st['profit']:,.2f} 元（{cur_st['count']} 笔）",
        f"上月利润：{prev_st['profit']:,.2f} 元（{prev_st['count']} 笔）",
        "",
        f"平台余额：期初 {opening_rub:,.0f}｜本期应计 {accrued_rub:+,.0f}｜本期打款 {paid_rub:+,.0f}"
        f"｜期末 **{closing_rub:,.0f} RUB ≈ {closing_cny:,.0f} 元**",
        f"本期流水：销售额 {sales_rub:,.0f}｜平台佣金 {sales_fee_rub:,.0f}｜退货 {returns_rub:,.0f}"
        f"｜按订单广告佣金 {ad_cpo_rub:,.0f}"
        + (f"｜其他广告 {ad_other_rub:,.0f}" if ad_other_rub else ""),
        *(("（期末为负＝本期的广告佣金/退款先扣款，对应销售收入要等签收后才结算，属时间差，不是欠款）",)
          if closing_rub < 0 else ()),
        f"打款门槛 6,500 元：{'✅ 已达标，等平台打款' if reach else '❌ 未达标，继续累计'}"
        + ("（余额为负时需先由后续销售补平）" if closing_rub < 0 else ""),
        f"上次实际打款：{last_pay:,.2f} RUB ≈ {last_pay_cny:,.2f} 元",
        "",
        "口径：签收日期=应计日期；全量重算、按货件编号去重，不重复统计。",
    ]
    msg = "\n".join(lines)
    cw.push_wechat(f"Lotmi 利润日报 {now:%Y-%m-%d}", msg)
    _sent_path.write_text(json.dumps({"date": now.date().isoformat(), "slot": _slot}, ensure_ascii=False), encoding="utf-8")
    SUMMARY.write_text(json.dumps({
        "date": now.strftime("%Y-%m-%d"), "first_run": first_run,
        "new_dates": [d.isoformat() for d in new_dates], "new": new_agg,
        "total": total, "chargeback": cb_agg, "partial_refund": partial_count,
        "pending_est_profit": round(est_profit, 2), "pending": len(active),
        "pending_missing_cost": est_missing, "cost_skus": len(costs),
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    print(msg)


if __name__ == "__main__":
    main()
