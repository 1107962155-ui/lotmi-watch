#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""每日利润日报：按「签收日期」统计新增签收 / 累计已签收 / 冲销退款利润，PushPlus 推到微信。

口径（重要）：
- 签收日期 = 财务应计日期 accrual_date，和平台页面「已签收」列一致；
- 下单日期 = in_process_at（汇率按它取）；
- 累计数据每次全量拉取、按货件编号去重、全量重算，不累加 → 不会重复统计；
- 新增签收 = 签收日期不在「已上报日期」列表里的那些日期（状态存在 daily_state.json），
  漏跑会补报、跑多次也不会重复；
- 退款/冲销订单会从“正常已签收”挪到“冲销”，累计以最新为准。

环境变量：LOTMI_CLIENT_ID / LOTMI_API_KEY / PUSHPLUS_TOKEN / COSTS_JSON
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


def fetch_all_active(since: dt.datetime) -> list[dict]:
    out, cursor = [], ""
    while True:
        payload = {
            "filter": {"since": since.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                       "to": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                       "statuses": ["awaiting_packaging", "awaiting_deliver", "delivering"]},
            "limit": 100, "sort_dir": "DESC",
        }
        if cursor:
            payload["cursor"] = cursor
        resp = cw.api_post("/v4/posting/fbs/list", payload)
        batch = resp.get("postings") or []
        out.extend(batch)
        cursor = resp.get("cursor") or ""
        if not resp.get("has_next") or not batch or len(out) >= 1000:
            break
    return out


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


def main() -> None:
    cw.PUSHPLUS_TOKEN = load_push_token()
    costs = load_costs_any()
    now = dt.datetime.now(BJ)
    print(f"日报时间：{now:%Y-%m-%d %H:%M}，成本 {len(costs)} 个货号")

    postings = cw.fetch_delivered()
    accruals = cw.fetch_accruals([p["posting_number"] for p in postings])
    types = cw.fetch_types()

    # 汇率：按下单日期用已签收订单反推（RUB/CNY）
    rates_by_date: dict = {}
    for p in postings:
        listed = sum(float(pr["price"]["amount"]) * int(pr.get("quantity") or 1)
                     for pr in p.get("products") or [] if pr.get("price"))
        rev = sum(float((a.get("seller_price") or {}).get("amount") or 0)
                  for a in accruals.get(p["posting_number"], [])
                  if types.get(a.get("type_id")) == "SaleCommission")
        if listed > 0:
            ratio = rev / listed
            if 8 <= ratio <= 16:
                day = dt.datetime.fromisoformat(p["in_process_at"].replace("Z", "+00:00")).astimezone(BJ).date()
                rates_by_date[day] = max(rates_by_date.get(day, 0), ratio)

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
        sale = comm = deliv = other = 0.0
        reversal = False
        for a in acc:
            name = types.get(a.get("type_id"))
            amt = float(a.get("accrued", {}).get("amount") or 0)
            sp = a.get("seller_price") or {}
            if name == "SaleCommission":
                if sp.get("amount") is not None:
                    sale += float(sp["amount"])
                    if float(sp["amount"]) < 0:
                        reversal = True
                comm += amt
            elif name == "RfbsGlobalDelivery":
                deliv += amt
            else:
                other += amt
        rate = rate_for(order_dt.date())
        net_rub = sale + comm + deliv + other
        if net_rub > 0.5:
            reversal = False  # 只是佣金冲销后重收的修正单
        net_cny = net_rub / rate if rate else None
        cost_sum = 0.0
        missing_cost = False
        for pr in p.get("products") or []:
            offer = pr.get("offer_id") or ""
            qty = int(pr.get("quantity") or 1)
            c = costs.get(str(offer))
            if c is None:
                missing_cost = True
            else:
                cost_sum += c * qty
        rows.append({"posting": pn, "sign_date": sign_date, "net_cny": net_cny,
                     "cost": cost_sum,
                     "profit": (net_cny - cost_sum) if (net_cny is not None and not missing_cost) else None,
                     "reversal": reversal, "missing_cost": missing_cost})

    normal = [r for r in rows if not r["reversal"]]
    cb = [r for r in rows if r["reversal"]]

    # 已上报签收日期（去重）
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
                "profit": sum(r["profit"] for r in ok), "missing": len(items) - len(ok)}

    new_agg = agg(new_rows)
    total = agg(normal)
    cb_agg = agg(cb)
    pend = fetch_all_active(now - dt.timedelta(days=30))

    lines = [f"**📊 Lotmi 利润日报 {now:%Y-%m-%d}**", ""]
    if first_run:
        lines += [f"**首次运行：已记录 {len(sign_dates)} 个签收日、{total['count']} 笔已签收作为基线（之后自动统计新增）**", ""]
    elif new_dates:
        lines.append(f"**新增签收（{len(new_dates)} 个签收日）：{new_agg['count']} 笔**")
        by_date = defaultdict(list)
        for r in new_rows:
            by_date[r["sign_date"]].append(r)
        for d in new_dates:
            a = agg(by_date[d])
            lines.append(f"· {d:%m-%d}：{a['count']} 笔，毛利 {a['profit']:,.2f} 元" +
                         (f"（缺成本 {a['missing']} 笔）" if a['missing'] else ""))
        lines += [f"新增净结算：{new_agg['net']:,.2f} 元 · 新增成本：{new_agg['cost']:,.2f} 元",
                  f"新增毛利：**{new_agg['profit']:,.2f} 元**", ""]
    else:
        lines += ["**本次无新增签收（自上次运行以来）**", ""]
    lines += [
        f"**累计已签收：{total['count']} 笔**",
        f"累计净利润：**{total['profit']:,.2f} 元**" + (f"（缺成本 {total['missing']} 笔未计入）" if total['missing'] else ""),
        f"有成本覆盖：{total['count'] - total['missing']}/{total['count']} 笔",
        "",
        f"冲销/退款：{cb_agg['count']} 笔，影响 **{cb_agg['net']:,.2f} 元**",
        f"进行中订单：{len(pend)} 笔（等待备货/等待发运/运输中）",
        "",
        "口径：签收日期取应计日期；全量重算、按货件编号去重，不重复统计。",
    ]
    msg = "\n".join(lines)
    cw.push_wechat(f"Lotmi 利润日报 {now:%Y-%m-%d}", msg)
    SUMMARY.write_text(json.dumps({
        "date": now.strftime("%Y-%m-%d"), "first_run": first_run,
        "new_dates": [d.isoformat() for d in new_dates], "new": new_agg,
        "total": total, "chargeback": cb_agg, "pending": len(pend), "cost_skus": len(costs),
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    print(msg)


if __name__ == "__main__":
    main()
