#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Ozon 广告每日监测 + 次日策略建议（只读，不自动改后台）。

每天跑一次：
1. 拉 Performance API 活动/日数据/商品级数据（近 30 天）
2. 按单位经济算：花费、ACOS、CTR、CPC、单均广告费、趋势、异常
3. 生成「关 / 开 / 加 / 减 / 改」建议，按优先级排序
4. 通过 PushPlus 推到微信；同时写 ads_advice.json 供报表引用

阈值都在 CONFIG 里，改这里不用动逻辑。
"""
from __future__ import annotations

import datetime as dt
import json
import os
import urllib.error
import urllib.request
from collections import defaultdict
from pathlib import Path

BASE = Path(__file__).resolve().parent
OUT_JSON = BASE / "ads_advice.json"
HOST = "https://api-performance.ozon.ru"
BJ = dt.timezone(dt.timedelta(hours=8))

CONFIG = {
    "break_even_acos": 0.278,      # 盈亏平衡 ACOS（按当前售价/成本实测）
    "good_acos": 0.10,             # 低于此值 = 优质，可加投
    "watch_acos": 0.15,            # 15%~27.8% = 观察区
    "min_spend_to_judge": 300.0,   # 花费低于此值不做"暂停"判断（样本不足）
    "spend_anomaly_ratio": 1.8,    # 今日花费 > 近7天均值×1.8 → 异常提醒
    "cpo_vs_cpc_max_ratio": 6.0,   # CPA 单均广告费 > CPC 单均 ×6 → 建议压缩
    "ctr_floor": 0.03,             # CPC 活动 CTR 低于 3% → 换素材
    "zero_days_to_archive": 7,     # 连续 7 天零花费零曝光 → 建议归档
    "daily_budget_cap": 6000.0,    # 全店广告日预算上限（RUB）
    "min_spend_to_scale": 150.0,   # 7 天花费低于此值 → 先判断为"跑不动"，不按 ACOS 建议加钱
    "min_cpc_spend_benchmark": 150.0,  # CPC 7 天花费低于此值 → 单均成本不可信，用历史参考值
    "cpc_reference_per_order": 41.0,   # CPC 历史单均成本参考（RUB/单）
    "closed_by_user": {},  # 2027-01-01 新 SKU 又开了「按订单付费」（searchPromoStatus=true，12%），旧标记失效
}

STATE_CN = {
    "CAMPAIGN_STATE_RUNNING": "运行中",
    "CAMPAIGN_STATE_INACTIVE": "已暂停",
    "CAMPAIGN_STATE_ARCHIVED": "已归档",
    "CAMPAIGN_STATE_PLANNED": "待启动",
}
PAY_CN = {"CPC": "CPC 按点击", "CPO": "CPA 按订单", "CPM": "CPM 按曝光"}


def num(v) -> float:
    if v is None:
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    t = str(v).replace("\xa0", "").replace(" ", "").replace(",", ".")
    try:
        return float(t)
    except ValueError:
        return 0.0


def creds() -> tuple[str, str]:
    cid = os.environ.get("PERF_CLIENT_ID", "").strip()
    secret = os.environ.get("PERF_CLIENT_SECRET", "").strip()
    if cid and secret:
        return cid, secret
    env_file = BASE.parent / "ozon_ads" / "performance.env"
    if env_file.exists():
        d = {}
        for raw in env_file.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                d[k.strip()] = v.strip()
        return d.get("PERF_CLIENT_ID", ""), d.get("PERF_CLIENT_SECRET", "")
    return "", ""


class Perf:
    def __init__(self, cid: str, secret: str) -> None:
        payload = json.dumps({"client_id": cid, "client_secret": secret,
                              "grant_type": "client_credentials"}).encode()
        req = urllib.request.Request(HOST + "/api/client/token", data=payload, method="POST")
        req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=30) as resp:
            self.token = json.loads(resp.read().decode())["access_token"]

    def get(self, path: str) -> dict:
        req = urllib.request.Request(HOST + path)
        req.add_header("Authorization", "Bearer " + self.token)
        try:
            with urllib.request.urlopen(req, timeout=90) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            print(f"  GET {path} -> {exc.code}: {exc.read().decode()[:200]}")
            return {}

    def post(self, path: str, payload: dict | None = None) -> dict:
        data = json.dumps(payload or {}).encode()
        req = urllib.request.Request(HOST + path, data=data, method="POST")
        req.add_header("Authorization", "Bearer " + self.token)
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=90) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            print(f"  POST {path} -> {exc.code}: {exc.read().decode()[:200]}")
            return {}


def push_wechat(title: str, content: str) -> None:
    token = os.environ.get("PUSHPLUS_TOKEN", "").strip()
    if not token:
        cfg = BASE.parent / "监听配置.json"
        if cfg.exists():
            try:
                token = str((json.loads(cfg.read_text(encoding="utf-8")).get("push") or {})
                            .get("token") or "").strip()
            except Exception:  # noqa: BLE001
                token = ""
    if not token:
        print("（未配置 PushPlus，仅打印）")
        print(content)
        return
    payload = urllib.parse.urlencode({"token": token, "title": title,
                                      "content": content, "template": "markdown"}).encode()
    req = urllib.request.Request("http://www.pushplus.plus/send", data=payload, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    with urllib.request.urlopen(req, timeout=30) as resp:
        print("PushPlus:", resp.read().decode("utf-8", "replace")[:120])


import urllib.parse  # noqa: E402  (放在 push_wechat 之后仍可用)


def analyze(perf: Perf) -> dict:
    today = dt.datetime.now(BJ).date()   # 统一按北京时间，避免 runner 用 UTC 差一天
    start = today - dt.timedelta(days=30)
    campaigns = perf.get("/api/client/campaign").get("list", [])
    daily = perf.get(f"/api/client/statistics/daily/json?dateFrom={start}&dateTo={today}").get("rows", [])
    prod = perf.get(f"/api/client/statistics/campaign/product/json?dateFrom={start}&dateTo={today}").get("rows", [])

    camp_meta = {str(c["id"]): c for c in campaigns if c.get("id")}
    # 按活动 × 日期
    by_camp: dict[str, dict[str, dict]] = defaultdict(dict)
    for r in daily:
        cid = str(r.get("id"))
        d = str(r.get("date"))
        by_camp[cid][d] = {"spend": num(r.get("moneySpent")), "views": num(r.get("views")),
                           "clicks": num(r.get("clicks")), "orders": num(r.get("orders")),
                           "revenue": num(r.get("ordersMoney"))}
    prod_map = {str(r.get("id")): r for r in prod}

    def window(cid: str, days: int, offset: int = 0) -> dict:
        """offset=1 表示从昨天往前数（昨天是最近一个完整日）。"""
        agg = {"spend": 0.0, "views": 0.0, "clicks": 0.0, "orders": 0.0, "revenue": 0.0, "days": 0}
        for i in range(offset, offset + days):
            d = str(today - dt.timedelta(days=i))
            cell = by_camp.get(cid, {}).get(d)
            if not cell:
                continue
            for k in ("spend", "views", "clicks", "orders", "revenue"):
                agg[k] += cell[k]
            agg["days"] += 1
        return agg

    # 全店每日花费/订单/销售额（用于异常检测和"最新数据日"汇总）
    day_total: dict[str, float] = defaultdict(float)
    by_day: dict[str, dict] = defaultdict(lambda: {"spend": 0.0, "orders": 0.0, "revenue": 0.0})
    for cid, days in by_camp.items():
        for d, cell in days.items():
            day_total[d] += cell["spend"]
            by_day[d]["spend"] += cell["spend"]
            by_day[d]["orders"] += cell["orders"]
            by_day[d]["revenue"] += cell["revenue"]

    # 运行中的 CPC 活动：查商品出价/出价（出价=0 在自动出价策略下是正常的）
    bids: dict[str, list[float]] = {}
    skus_map: dict[str, list[str]] = {}
    for cid, meta in camp_meta.items():
        if meta.get("PaymentType") == "CPC" and meta.get("state") == "CAMPAIGN_STATE_RUNNING":
            try:
                resp = perf.get(f"/api/client/campaign/{cid}/v2/products") or {}
                prods = resp.get("products") or []
                vals = [num(p.get("bid")) for p in prods]
                if vals:
                    bids[cid] = vals
                    skus_map[cid] = [str(p.get("sku") or "") for p in prods if p.get("sku")]
            except Exception:  # noqa: BLE001
                pass

    stats = {}
    for cid, meta in camp_meta.items():
        w1, w3, w7 = window(cid, 1, 1), window(cid, 3, 1), window(cid, 7, 1)
        p = prod_map.get(cid) or {}
        stats[cid] = {
            "id": cid,
            "title": meta.get("title", ""),
            "payment": meta.get("PaymentType", ""),
            "state": STATE_CN.get(meta.get("state", ""), meta.get("state", "")),
            "raw_state": meta.get("state", ""),
            "weekly_budget": num(meta.get("weeklyBudget")),
            "d1": w1, "d3": w3, "d7": w7,
            "drr": num(p.get("drr")) / 100 if p.get("drr") is not None else None,
            "placement": "、".join(meta.get("placement") or []),
            "bids": bids.get(cid, []),
            "skus": skus_map.get(cid, []),
            "strategy": meta.get("productAutopilotStrategy", "") or "",
            "created_at": meta.get("createdAt", "") or "",
            "last_spend_day": (max(d for d, c in by_camp.get(cid, {}).items() if c["spend"] > 0)
                               if any(c["spend"] > 0 for c in by_camp.get(cid, {}).values()) else None),
            "last_spend_amount": (by_camp.get(cid, {}).get(
                max(d for d, c in by_camp.get(cid, {}).items() if c["spend"] > 0), {}).get("spend", 0.0)
                if any(c["spend"] > 0 for c in by_camp.get(cid, {}).values()) else 0.0),
            "daily_spend": {d: c["spend"] for d, c in by_camp.get(cid, {}).items() if c["spend"] > 0},
        }
    latest_day = max(by_day) if by_day else None

    # 按订单付费（search promo）当前开了哪些 SKU、多少佣金
    search_promo = []
    try:
        sp = perf.post("/api/client/campaign/search_promo/v2/products", {}) or {}
        for p in sp.get("products") or []:
            search_promo.append({"sku": str(p.get("sku") or ""),
                                 "sourceSku": p.get("sourceSku") or "",
                                 "bid": num(p.get("bid")),
                                 "bidPrice": num(p.get("bidPrice")),
                                 "active": bool(p.get("searchPromoStatus"))})
    except Exception:  # noqa: BLE001
        pass

    return {"today": today, "stats": stats, "day_total": dict(day_total),
            "by_day": {k: dict(v) for k, v in by_day.items()}, "latest_day": latest_day,
            "search_promo": search_promo}


def advise(data: dict) -> dict:
    C = CONFIG
    today = data["today"]
    stats = data["stats"]
    actions: list[dict] = []
    watch: list[str] = []

    ref_day = data.get("latest_day") or str(today - dt.timedelta(days=1))
    ref = (data.get("by_day") or {}).get(ref_day) or {"spend": 0.0, "orders": 0.0, "revenue": 0.0}
    total_d1 = ref["spend"]
    total_d1_orders = ref["orders"]
    total_d1_rev = ref["revenue"]
    total_d7 = sum(s["d7"]["spend"] for s in stats.values())
    rev_d7 = sum(s["d7"]["revenue"] for s in stats.values())
    # "运行中"不等于还在花钱：以最近 2 个数据日是否仍有花费为准
    ref_date = dt.date.fromisoformat(ref_day)
    recent_cut = str(ref_date - dt.timedelta(days=1))
    running = [s for s in stats.values() if s["raw_state"] == "CAMPAIGN_STATE_RUNNING"]

    def _is_new_campaign(s: dict) -> bool:
        c = str(s.get("created_at") or "")[:10]
        return bool(c) and c >= str(today - dt.timedelta(days=2))

    new_campaigns = [s for s in running if _is_new_campaign(s)]
    new_ids = [s["id"] for s in new_campaigns]
    new_note = [f"{_campaign_label({'payment': s['payment'], 'title': s['title']})}(#{s['id']})："
                f"新活动（{str(s.get('created_at') or '')[:16].replace('T', ' ')} 创建），还没数据"
                for s in new_campaigns]

    def _recently_spending(s: dict) -> bool:
        ls = s.get("last_spend_day")
        return bool(ls) and ls >= recent_cut

    active = [s for s in running if _recently_spending(s)]
    quiet = [s for s in running if not _recently_spending(s) and s["id"] not in new_ids]
    quiet_ids = [s["id"] for s in quiet]
    quiet_note = [f"{_campaign_label({'payment': s['payment'], 'title': s['title']})}(#{s['id']})："
                  f"最近数据日 {ref_day[5:]} 没有花费（最后花费 {s.get('last_spend_day') or '无'}）"
                  for s in quiet]
    paused = []
    for s in stats.values():
        if s["raw_state"] == "CAMPAIGN_STATE_INACTIVE" and s["d7"]["spend"] > 0:
            paused.append(f"{_campaign_label({'payment': s['payment'], 'title': s['title']})}"
                          f"：已暂停（7 天内还有 {s['d7']['spend']:,.0f} 卢布历史花费）")
    cpc_orders_7 = [s for s in stats.values() if s["payment"] == "CPC" and s["d7"]["orders"] > 0]
    cpc_per_order = None
    if cpc_orders_7:
        sp = sum(s["d7"]["spend"] for s in cpc_orders_7)
        od = sum(s["d7"]["orders"] for s in cpc_orders_7)
        # 花费太小（活动停跑只剩归因订单）时单均成本不可信，改用历史参考值
        if od and sp >= C["min_cpc_spend_benchmark"]:
            cpc_per_order = sp / od
    bench = cpc_per_order if cpc_per_order else C["cpc_reference_per_order"]
    bench_note = "近 7 天 CPC 实际" if cpc_per_order else "历史 CPC 参考"

    def acos(w: dict) -> float | None:
        return (w["spend"] / w["revenue"]) if w["revenue"] > 0 else None

    for s in active:
        w7, w3, w1 = s["d7"], s["d3"], s["d1"]
        a7, a3 = acos(w7), acos(w3)
        per_order = (w7["spend"] / w7["orders"]) if w7["orders"] > 0 else None
        base = {"id": s["id"], "title": s["title"], "payment": PAY_CN.get(s["payment"], s["payment"]),
                "spend7": round(w7["spend"], 2), "acos7": a7, "orders7": int(w7["orders"]),
                "cpo": round(per_order, 2) if per_order else None,
                "cpc": round(w7["spend"] / w7["clicks"], 2) if w7["clicks"] else None,
                "skus": s.get("skus", [])}

        # 用户手动关过的活动：如果关闭后还在扣费 → 报警；没有新扣费 → 只是观察
        closed_map = {str(k): str(v) for k, v in (C.get("closed_by_user") or {}).items()}
        if str(s["id"]) in closed_map:
            label = _campaign_label({"payment": s["payment"], "title": s["title"]})
            since = closed_map[str(s["id"])]
            after = {d: v for d, v in (s.get("daily_spend") or {}).items() if d > since and v > 0}
            total_after = sum(after.values())
            if total_after > 0:
                days = "、".join(f"{d[5:]} 花 {v:,.0f}" for d, v in sorted(after.items())[-5:])
                actions.append({**base, "level": "high", "type": "归因尾单",
                                "why": f"暂停后仍在扣费：{days}，合计 {total_after:,.0f} RUB",
                                "plain": f"你 {since} 已暂停，但之后又被扣了 {total_after:,.0f} 卢布（{days}）。"
                                         f"这是归因尾单：暂停前点过/加过购物车的买家，30 天内下单仍收 12%。",
                                "do": "无需再关（工具已关）。归因窗口到期会自然停止；可找客服核对这两单的触点时间",
                                "do_plain": "不用再操作，这是尾单会自然停。若想申诉：找 Ozon 客服要这两单的归因触点时间，"
                                            "确认是暂停后才点击的才可退。"})
            else:
                watch.append(f"✅ {label}(#{s['id']})：{since} 暂停后无新扣费")
            continue

        # CPA 渠道：单均成本远高于 CPC → 压缩
        if s["payment"] == "CPO" and per_order and per_order > bench * C["cpo_vs_cpc_max_ratio"]:
            actions.append({**base, "level": "high", "type": "关掉",
                            "why": f"CPA 单均 {per_order:,.0f} RUB，是 CPC 单均 {bench:,.0f} RUB 的 "
                                   f"{per_order / bench:.1f} 倍（{bench_note}）",
                            "plain": f"它每天约花 {w7['spend'] / 7:,.0f} 卢布，每单成本 {per_order:,.0f} 卢布；"
                                     f"点击广告每单只要 {bench:,.0f} 卢布，贵 {per_order / bench:.0f} 倍。",
                            "do": "暂停 7 天做对照测试；若订单掉幅 <15% 就永久关，只留点击广告",
                            "do_plain": "在广告后台暂停这个活动，先停 7 天；\n"
                                        "　订单掉不到 15% → 永久关掉；掉很多 → 再开回来。"})
            continue

        # 活动开着但几乎不花钱/没曝光 → 先让它跑起来，别按 ACOS 建议加钱
        # 注意：出价=0 在自动出价策略（TOP_MAX_CLICKS 等）下是正常的，不能据此判断"没投放"
        autopilot = bool(s.get("strategy")) and s.get("strategy") != "NO_AUTO_STRATEGY"
        if s["raw_state"] == "CAMPAIGN_STATE_RUNNING" and w7["spend"] < C["min_spend_to_scale"] \
                and w7["views"] < 200:
            bid_zero = bool(s.get("bids")) and all(b <= 0 for b in s["bids"])
            no_delivery = w7["views"] < 1
            bid_note = ""
            if s.get("bids") and not bid_zero:
                bid_note = f"（出价 {min(s['bids']):g}~{max(s['bids']):g} 卢布）"
            actions.append({**base, "level": "high", "type": "跑不动",
                            "why": f"7 日仅花 {w7['spend']:.0f} RUB、曝光 {w7['views']:.0f}、"
                                   f"点击 {w7['clicks']:.0f}，活动在跑但基本没花钱",
                            "plain": ((f"活动是开着的，但 7 天只花了 {w7['spend']:,.0f} 卢布、"
                                       f"曝光 {w7['views']:,.0f} 次、点击 {w7['clicks']:,.0f} 次——没跑起来。")
                                      + bid_note),
                            "do": "检查 SKU 是否还在活动里；出价 +30%；再复制一个活动投「搜索+类目」",
                            "do_plain": ("把出价设成 3~5 卢布/点击（现在没有出价），3 天后看有没有曝光和点击。"
                                         if (bid_zero and not autopilot) else
                                         "1) 看活动里商品还在不在；2) 出价 +30%；"
                                         "3) 复制一个活动投「搜索+类目」。")})
            continue

        if a7 is None:
            if w7["spend"] == 0 and w7["views"] == 0:
                if s["raw_state"] != "CAMPAIGN_STATE_ARCHIVED":
                    actions.append({**base, "level": "low", "type": "归档",
                                    "why": "近 7 天零曝光零花费",
                                    "plain": "近 7 天一次曝光都没有、一分钱没花。",
                                    "do": "检查出价/审核状态；确认不投就归档，减少误操作",
                                    "do_plain": "不打算投就归档；想投就先提高出价看能不能跑起来。"})
            continue

        if a7 > C["break_even_acos"] and w7["spend"] >= C["min_spend_to_judge"]:
            actions.append({**base, "level": "high", "type": "暂停",
                            "why": f"7 日 ACOS {a7 * 100:.1f}% 已超盈亏平衡 {C['break_even_acos'] * 100:.0f}%",
                            "plain": f"广告费占了销售额的 {a7 * 100:.0f}%，已经超过你的盈亏线"
                                     f"（{C['break_even_acos'] * 100:.0f}%），越投越亏。",
                            "do": "立即暂停，排查落地价/主图/关键词后再开",
                            "do_plain": "先暂停，别再加钱；回头检查价格和主图，改好再开。"})
        elif (a3 or a7) > C["break_even_acos"] * 0.75 and w7["spend"] >= C["min_spend_to_judge"]:
            actions.append({**base, "level": "mid", "type": "降出价",
                            "why": f"3 日 ACOS {(a3 or a7) * 100:.1f}% 接近平衡线",
                            "plain": f"广告费占销售额 {(a3 or a7) * 100:.0f}%，正在靠近盈亏线，再涨就亏。",
                            "do": "出价下调 15%，观察 3 天；同时核对转化率",
                            "do_plain": "把出价下调 15%，跑 3 天看订单掉不掉。"})
        elif a7 <= C["good_acos"] and w7["spend"] >= C["min_spend_to_scale"] \
                and s["raw_state"] == "CAMPAIGN_STATE_RUNNING":
            per_day = w7["spend"] / 7
            cpc_now = base.get("cpc")
            actions.append({**base, "level": "high", "type": "加钱",
                            "why": f"7 日 ACOS 仅 {a7 * 100:.2f}%，远低于平衡线，钱没花够",
                            "plain": f"7 天花 {w7['spend']:,.0f} 卢布带来 {int(w7['orders'])} 单，"
                                     f"广告费只占销售额 {a7 * 100:.1f}%——钱根本没花够。",
                            "do": "日预算 +100%，出价 +15%；3 天后看 ACOS 是否仍 <15%",
                            "do_plain": (f"出价 +15%" +
                                         (f"（现在平均 {cpc_now:.2f} 卢布/点击）" if cpc_now else "") +
                                         "，再复制一个活动投「搜索+类目」；"
                                         "3 天后看广告费占比有没有超过 15%。")})
        else:
            watch.append(f"{s['title'][:18]}：广告费占销售额 {a7 * 100:.1f}%"
                         f"（{w7['spend']:,.0f} 卢布 / {int(w7['orders'])} 单）")

        ctr = (w7["clicks"] / w7["views"]) if w7["views"] > 0 else None
        if s["payment"] == "CPC" and ctr is not None and ctr < C["ctr_floor"] and w7["views"] > 500:
            actions.append({**base, "level": "mid", "type": "换素材",
                            "why": f"7 日 CTR {ctr * 100:.1f}% 低于 {C['ctr_floor'] * 100:.0f}% 底线",
                            "plain": f"有 {w7['views']:,.0f} 次曝光，但点击率只有 {ctr * 100:.1f}%——"
                                     f"是主图/标题的问题，不是出价问题。",
                            "do": "换主图/标题前 2 张，别先加价",
                            "do_plain": "换主图前两张 + 标题前 40 字，先别加价。"})

    # 「按订单付费」当前是否开着（searchPromoStatus）→ 之前就是因为 12% 太贵才关的
    sp_active = [p for p in (data.get("search_promo") or []) if p.get("active")]
    if sp_active:
        sk_txt = "、".join(f"{p['sku']}（{p['bid']:g}%，约 {p['bidPrice']:,.0f} 卢布/单）" for p in sp_active)
        actions.append({"id": "34716745", "title": "Оплата за заказ", "payment": "CPA 按订单",
                        "level": "high", "type": "注意",
                        "why": "searchPromoStatus=true，按订单付费 12% 已对新 SKU 开启",
                        "plain": f"「按订单付费」对 {sk_txt} 开着——每出一单按 12% 扣佣。"
                                 f"这就是之前积木那个 12% 佣金活动（现在换成了这两个新 SKU）。",
                        "do_plain": "如果是有意用「按点击+按订单」组合就保留、但要盯着单均成本；"
                                    "不想付就 推广 → Оплата за заказ → 把这两个 SKU 关掉。"})

    type_rank = {"归因尾单": 0, "又扣费了": 0, "关掉": 0, "暂停": 1, "跑不动": 2, "降出价": 3, "换素材": 4, "加钱": 5, "归档": 6, "注意": 7}
    actions.sort(key=lambda a: ({"high": 0, "mid": 1, "low": 2}[a["level"]],
                                type_rank.get(a["type"], 9)))

    day_total = data.get("day_total") or {}
    dstr = lambda off: str(today - dt.timedelta(days=off))  # noqa: E731
    prev7 = sum(day_total.get(dstr(i), 0.0) for i in range(2, 9))
    avg_prev = prev7 / 7 if prev7 else 0
    anomaly = None
    if avg_prev > 0 and total_d1 > avg_prev * C["spend_anomaly_ratio"]:
        anomaly = (f"昨日花费 {total_d1:,.0f} RUB，是前 7 天日均 {avg_prev:,.0f} 的 "
                   f"{total_d1 / avg_prev:.1f} 倍")
    if total_d1 > C["daily_budget_cap"]:
        anomaly = (anomaly + "；" if anomaly else "") + \
                  f"已超日预算上限 {C['daily_budget_cap']:,.0f} RUB"

    return {"actions": actions, "watch": watch, "anomaly": anomaly,
            "paused": paused, "ref_day": ref_day,
            "quiet_ids": quiet_ids, "quiet_note": quiet_note,
            "new_ids": new_ids, "new_note": new_note,
            "total_d1": total_d1, "total_d1_orders": total_d1_orders,
            "total_d1_rev": total_d1_rev,
            "total_d7": total_d7,
            "acos7": (total_d7 / rev_d7) if rev_d7 else None,
            "cpc_per_order": cpc_per_order,
            "cpo_per_order": next((s["d7"]["spend"] / s["d7"]["orders"]
                                   for s in stats.values()
                                   if s["payment"] == "CPO" and s["d7"]["orders"] > 0), None)}


def _campaign_label(a: dict) -> str:
    """把活动名翻成看得懂的说法。"""
    pay = str(a.get("payment") or "")
    pay = PAY_CN.get(pay, pay)
    if pay.startswith("CPA") or pay.startswith("CPO") or "按订单" in pay:
        return "按订单广告（12% 佣金）"
    t = a.get("title") or ""
    for kw in ("积木", "磁条", "磁力"):
        if kw in t:
            return f"{kw} · 点击广告"
    if "电机" in t:
        sk = (a.get("skus") or [])
        return f"电机马达 {sk[0]} · 点击广告" if sk else "电机马达 · 点击广告"
    return "点击广告" if (pay.startswith("CPC") or "按点击" in pay) else (t[:10] or "广告活动")


def build_message(data: dict, adv: dict) -> tuple[str, str]:
    today = data["today"]
    yday = today - dt.timedelta(days=1)
    ref_day = adv.get("ref_day") or str(yday)
    lagging = ref_day != str(yday)
    lines = [f"**📈 广告日报 {today:%m-%d}**", ""]

    spend = adv["total_d1"]
    orders = adv.get("total_d1_orders") or 0
    rev = adv.get("total_d1_rev") or 0
    share = (spend / rev * 100) if rev else None
    day_label = f"最新数据日（{ref_day[5:]}）" if lagging else f"昨天（{yday:%m-%d}）"
    summary = f"{day_label}花了 **{spend:,.0f} 卢布**，带来 {orders:.0f} 单"
    if share is not None:
        summary += f"，广告费占销售额 {share:.0f}%"
    lines.append(summary)
    if lagging:
        lines.append(f"（{ref_day[5:]} 之后的日期还没有数据：可能未结算或当天无花费，先看 {ref_day[5:]}）")

    # 后台当前状态
    stats = data.get("stats") or {}
    running = [s for s in stats.values() if s["raw_state"] == "CAMPAIGN_STATE_RUNNING"]
    inactive = [s for s in stats.values() if s["raw_state"] == "CAMPAIGN_STATE_INACTIVE"]
    lines += ["", "**后台状态（刚同步）**"]
    quiet_ids = set(adv.get("quiet_ids") or [])
    new_ids = set(adv.get("new_ids") or [])
    closed_ids = set(map(str, CONFIG.get("closed_by_user") or {}))
    user_paused = []
    shown_running = 0
    for s in running:
        if str(s["id"]) in closed_ids:
            user_paused.append(s)
            continue
        bid_txt = ""
        strat = s.get("strategy") or ""
        autopilot = bool(strat) and strat != "NO_AUTO_STRATEGY"
        if s.get("payment") == "CPC" and s.get("bids"):
            bids = s.get("bids") or []
            if bids:
                if all(b <= 0 for b in bids):
                    bid_txt = "，自动出价" if autopilot else "，未设出价"
                else:
                    bid_txt = f"，出价 {min(bids):g}~{max(bids):g}"
        if s["id"] in new_ids:
            lines.append(f"· 新活动：{_campaign_label(s)}（#{s['id']}）{bid_txt}，刚建暂无数据")
        elif s["id"] in quiet_ids:
            lines.append(f"· 已无花费：{_campaign_label(s)}（#{s['id']}）{bid_txt}")
        else:
            lines.append(f"· 运行中：{_campaign_label(s)}（#{s['id']}）{bid_txt}")
        shown_running += 1
    if user_paused:
        lines.append("· 已暂停（界面确认）：" +
                     "、".join(f"{_campaign_label(s)}(#{s['id']})" for s in user_paused))
    if shown_running == 0 and not user_paused:
        lines.append("· **没有正在投放的广告**")
    if inactive:
        lines.append("· 已暂停：" + "、".join(f"{_campaign_label(s)}(#{s['id']})" for s in inactive[:4]))
    if adv.get("paused"):
        lines += [f"  - {p}" for p in adv["paused"]]

    sp_active = [p for p in (data.get("search_promo") or []) if p.get("active")]
    if sp_active:
        parts = "、".join(f"{p['sku']}（{p['bid']:g}%，约 {p['bidPrice']:,.0f} 卢布/单）" for p in sp_active)
        lines.append(f"· ⚠️ 「按订单付费」又开了：{parts} —— 每出一单按 12% 扣佣")

    if adv["anomaly"]:
        lines += ["", f"⚠️ 花费异常：{adv['anomaly']}"]

    acts = adv["actions"][:3]
    if not acts:
        lines += ["", "**今天不用动。** 各活动都在安全线内。"]
    else:
        notice_only = all(a["type"] in ("归因尾单", "注意") for a in acts)
        lines += ["", "**需要你知道：**" if notice_only else f"**今天做这 {len(acts)} 件事：**"]
        icons = ["1️⃣", "2️⃣", "3️⃣"]
        for i, a in enumerate(acts):
            lines += ["", f"{icons[i]} **{a['type']}「{_campaign_label(a)}」（#{a['id']}）**",
                      f"　{a.get('plain') or a.get('why', '')}",
                      f"　→ {a.get('do_plain') or a.get('do', '')}"]

    if adv["watch"]:
        lines += ["", "**先观察，不动：**"] + [f"· {w}" for w in adv["watch"][:3]]

    lines += ["", "改完明天我再看数据。想调松/调紧规则直接说。",
              "（改动位置：Ozon 卖家后台 → Реклама / 推广）"]
    return f"广告日报 {today:%m-%d}", "\n".join(lines)


def main() -> None:
    cid, secret = creds()
    if not cid:
        print("未配置 PERF 凭据，跳过")
        return
    dry = "--dry-run" in os.sys.argv
    perf = Perf(cid, secret)
    data = analyze(perf)
    adv = advise(data)
    title, msg = build_message(data, adv)
    result = {
        "generated_at": dt.datetime.now(BJ).isoformat(timespec="seconds"),
        "today": str(data["today"]),
        "total_spend_today": round(adv["total_d1"], 2),
        "total_spend_7d": round(adv["total_d7"], 2),
        "acos_7d": adv["acos7"],
        "cpc_per_order": adv["cpc_per_order"],
        "anomaly": adv["anomaly"],
        "actions": adv["actions"],
        "watch": adv["watch"],
    }
    OUT_JSON.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    if not dry:
        push_wechat(title, msg)
    print(msg)
    print(f"\n已保存：{OUT_JSON}")


if __name__ == "__main__":
    main()
