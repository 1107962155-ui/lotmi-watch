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

    # 全店每日花费（用于异常检测）
    day_total: dict[str, float] = defaultdict(float)
    for cid, days in by_camp.items():
        for d, cell in days.items():
            day_total[d] += cell["spend"]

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
        }
    return {"today": today, "stats": stats, "day_total": dict(day_total)}


def advise(data: dict) -> dict:
    C = CONFIG
    today = data["today"]
    stats = data["stats"]
    actions: list[dict] = []
    watch: list[str] = []

    active = [s for s in stats.values() if s["d7"]["spend"] > 0 or s["d1"]["spend"] > 0]
    total_d1 = sum(s["d1"]["spend"] for s in stats.values())
    total_d7 = sum(s["d7"]["spend"] for s in stats.values())
    rev_d7 = sum(s["d7"]["revenue"] for s in stats.values())
    cpc_orders_7 = [s for s in stats.values() if s["payment"] == "CPC" and s["d7"]["orders"] > 0]
    cpc_per_order = None
    if cpc_orders_7:
        sp = sum(s["d7"]["spend"] for s in cpc_orders_7)
        od = sum(s["d7"]["orders"] for s in cpc_orders_7)
        cpc_per_order = sp / od if od else None

    def acos(w: dict) -> float | None:
        return (w["spend"] / w["revenue"]) if w["revenue"] > 0 else None

    for s in active:
        w7, w3, w1 = s["d7"], s["d3"], s["d1"]
        a7, a3 = acos(w7), acos(w3)
        per_order = (w7["spend"] / w7["orders"]) if w7["orders"] > 0 else None
        base = {"id": s["id"], "title": s["title"], "payment": PAY_CN.get(s["payment"], s["payment"]),
                "spend7": round(w7["spend"], 2), "acos7": a7, "orders7": int(w7["orders"]),
                "cpo": round(per_order, 2) if per_order else None}

        # CPA 渠道：单均成本远高于 CPC → 压缩
        if s["payment"] == "CPO" and per_order and cpc_per_order \
                and per_order > cpc_per_order * C["cpo_vs_cpc_max_ratio"]:
            actions.append({**base, "level": "high", "type": "压缩",
                            "why": f"CPA 单均 {per_order:,.0f} RUB，是 CPC 单均 {cpc_per_order:,.0f} RUB 的 "
                                   f"{per_order / cpc_per_order:.1f} 倍",
                            "do": "暂停 7 天做对照测试；若订单掉幅 <15% 就永久关，只留点击广告"})
            continue

        if a7 is None:
            if w7["spend"] == 0 and w7["views"] == 0:
                if s["raw_state"] != "CAMPAIGN_STATE_ARCHIVED":
                    actions.append({**base, "level": "low", "type": "归档",
                                    "why": "近 7 天零曝光零花费",
                                    "do": "检查出价/审核状态；确认不投就归档，减少误操作"})
            continue

        if a7 > C["break_even_acos"] and w7["spend"] >= C["min_spend_to_judge"]:
            actions.append({**base, "level": "high", "type": "关停",
                            "why": f"7 日 ACOS {a7 * 100:.1f}% 已超盈亏平衡 {C['break_even_acos'] * 100:.0f}%",
                            "do": "立即暂停，排查落地价/主图/关键词后再开"})
        elif (a3 or a7) > C["break_even_acos"] * 0.75 and w7["spend"] >= C["min_spend_to_judge"]:
            actions.append({**base, "level": "mid", "type": "降价",
                            "why": f"3 日 ACOS {(a3 or a7) * 100:.1f}% 接近平衡线",
                            "do": "出价下调 15%，观察 3 天；同时核对转化率"})
        elif a7 <= C["good_acos"] and w7["spend"] > 0:
            actions.append({**base, "level": "high", "type": "加投",
                            "why": f"7 日 ACOS 仅 {a7 * 100:.2f}%，远低于平衡线，钱没花够",
                            "do": "日预算 +100%，出价 +15%；3 天后看 ACOS 是否仍 <15%"})
        else:
            watch.append(f"{s['title'][:18]}：ACOS {a7 * 100:.1f}%（{w7['spend']:,.0f} RUB / "
                         f"{int(w7['orders'])} 单）")

        ctr = (w7["clicks"] / w7["views"]) if w7["views"] > 0 else None
        if s["payment"] == "CPC" and ctr is not None and ctr < C["ctr_floor"] and w7["views"] > 500:
            actions.append({**base, "level": "mid", "type": "换素材",
                            "why": f"7 日 CTR {ctr * 100:.1f}% 低于 {C['ctr_floor'] * 100:.0f}% 底线",
                            "do": "换主图/标题前 2 张，别先加价"})

    actions.sort(key=lambda a: {"high": 0, "mid": 1, "low": 2}[a["level"]])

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
            "total_d1": total_d1, "total_d7": total_d7,
            "acos7": (total_d7 / rev_d7) if rev_d7 else None,
            "cpc_per_order": cpc_per_order}


def build_message(data: dict, adv: dict) -> tuple[str, str]:
    today = data["today"]
    lines = [f"**📈 Ozon 广告日报 {today:%m-%d}**", "",
             f"昨日花费 **{adv['total_d1']:,.0f} RUB**｜7 日 {adv['total_d7']:,.0f} RUB"
             + (f"｜7 日 ACOS **{adv['acos7'] * 100:.1f}%**" if adv["acos7"] else ""),
             ""]
    if adv["anomaly"]:
        lines += [f"⚠️ **花费异常**：{adv['anomaly']}", ""]

    if adv["actions"]:
        lines.append("**今日动作（按优先级）**")
        icon = {"high": "🔴", "mid": "🟡", "low": "⚪"}
        for i, a in enumerate(adv["actions"][:8], start=1):
            a_s = f"{a['acos7'] * 100:.1f}%" if a.get("acos7") else "无成交"
            lines += [f"{icon[a['level']]} {i}. **{a['type']}**｜{a['title'][:20]}",
                      f"   · {a['why']}",
                      f"   · 做法：{a['do']}"]
    else:
        lines.append("**今日无需调整**：各活动指标都在阈值内。")

    if adv["watch"]:
        lines += ["", "**观察区**"] + [f"· {w}" for w in adv["watch"][:6]]

    # 各活动 7 日表现
    perf_rows = []
    for s in sorted(data["stats"].values(), key=lambda x: -x["d7"]["spend"]):
        w = s["d7"]
        if w["spend"] <= 0:
            continue
        a = (w["spend"] / w["revenue"] * 100) if w["revenue"] > 0 else None
        per = (w["spend"] / w["orders"]) if w["orders"] > 0 else None
        perf_rows.append(
            f"· {s['title'][:16]}｜{w['spend']:,.0f} RUB｜"
            f"{'ACOS %.1f%%' % a if a is not None else '无成交'}"
            f"｜{int(w['orders'])} 单" + (f"｜单均 {per:,.0f}" if per else ""))
    if perf_rows:
        lines += ["", "**7 日表现**"] + perf_rows

    lines += ["", "**阈值**：盈亏平衡 ACOS "
              f"{CONFIG['break_even_acos'] * 100:.0f}%，优质 <{CONFIG['good_acos'] * 100:.0f}%；"
              f"单笔广告费上限约 1,381 RUB",
              "", "口径：广告费=Performance API 实际扣费；只读建议，不会自动改后台。"]
    return f"Ozon 广告日报 {today:%m-%d}", "\n".join(lines)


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
