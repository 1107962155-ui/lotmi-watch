#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""云监听：在 GitHub Actions 上定时检查 Lotmi 新订单，用 PushPlus 推到微信。

特点：
- 只用 Python 标准库，无需安装依赖；
- 每次运行自己从 API 重新计算「同货号已签收历史比例」（实收率/佣金率/物流费/其他费率），
  不依赖本地 Excel；
- 新订单按货件编号去重（状态文件 cloud_state.json 提交回仓库）；
- 算不出利润时照样推送，并注明原因（无同货号历史 / 没填成本）。

环境变量（GitHub Secrets）：
  LOTMI_CLIENT_ID   卖家 Client ID
  LOTMI_API_KEY     API Key
  PUSHPLUS_TOKEN    PushPlus token（不填则只打印到日志）
  COSTS_JSON        可选，JSON 字符串：{"货号": 单件成本CNY, ...}
  INIT              可选，"1" 表示首次运行只初始化不推送

本地测试：
  set LOTMI_CLIENT_ID=... & set LOTMI_API_KEY=... & python cloud_watch.py
"""
from __future__ import annotations

import datetime as dt
import json
import os
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from pathlib import Path

API = "https://api-seller.lotmi.cn"
CLIENT_ID = os.environ.get("LOTMI_CLIENT_ID") or "5340743"
API_KEY = os.environ.get("LOTMI_API_KEY") or "b3616b3a-a05c-4ab6-ac25-9d045cdfed73"
PUSHPLUS_TOKEN = os.environ.get("PUSHPLUS_TOKEN", "").strip()
COSTS_JSON = os.environ.get("COSTS_JSON", "").strip()
INIT_FLAG = os.environ.get("INIT", "").strip() == "1"
NOW_AD = os.environ.get("ADS_ENABLED", "1").strip() != "0"
BASE = Path(__file__).resolve().parent
STATE_PATH = BASE / "cloud_state.json"
BJ = dt.timezone(dt.timedelta(hours=8))
DELIVERED_SINCE = "2026-06-30T16:00:00Z"

# 广告费模块：本目录（独立部署）或上级目录（主仓库）都能找到
for _p in (str(BASE), str(BASE.parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)
try:
    import ads_attribution
except Exception as _exc:  # noqa: BLE001
    ads_attribution = None
    print(f"广告模块未加载（利润不含广告费）：{_exc}")

AD_CTX = None


def init_ads() -> None:
    """加载/刷新广告费上下文；失败不影响推送。"""
    global AD_CTX
    if not NOW_AD or ads_attribution is None:
        return
    try:
        ctx = ads_attribution.load_ads()
        # 独立部署没有本地日数据，用 Performance API 现刷最近 7 天
        if ads_attribution._creds()[0]:
            ctx.refresh_daily(7)
            ctx.load_order_charges(30, 60)
        AD_CTX = ctx if ctx.available else None
        if AD_CTX:
            print(f"广告费已接入：{len(AD_CTX.sku_day)} 个(货号,日期) 桶｜"
                  f"广告订单扣费缓存 {len(AD_CTX.order_charges)} 笔"
                  f"（{AD_CTX.charges_age_minutes():.0f} 分钟前）")
        else:
            print("广告费未接入：无映射快照/凭据，利润不含广告")
    except Exception as exc:  # noqa: BLE001
        print(f"广告费初始化失败（忽略）：{exc}")
STATUS_CN = {
    "awaiting_packaging": "等待备货",
    "awaiting_deliver": "等待发运",
    "delivering": "运输中",
    "delivered": "已签收",
}


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(d: dt.datetime) -> str:
    return d.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def api_post(path: str, payload: dict, retries: int = 8) -> dict:
    req = urllib.request.Request(API + path,
                                 data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                                 method="POST")
    req.add_header("Client-Id", CLIENT_ID)
    req.add_header("Api-Key", API_KEY)
    req.add_header("Content-Type", "application/json")
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=90) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                time.sleep(1.5)
                return data
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")[:200]
            # 429/5xx 自动重试（限流时退避）
            if exc.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                wait = 8 + 4 * attempt
                print(f"  {path} 返回 {exc.code}，{wait}s 后重试")
                time.sleep(wait)
                continue
            raise RuntimeError(f"HTTP {exc.code} {path}: {body}") from exc
        except (urllib.error.URLError, TimeoutError):
            if attempt == retries - 1:
                raise
            time.sleep(2 * (attempt + 1))
    raise RuntimeError("unreachable")


def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            pass
    return {"seen": [], "initialized": False}


def save_state(state: dict) -> None:
    state["seen"] = sorted(set(state.get("seen") or []))[-5000:]
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


def load_costs() -> dict:
    for raw, src in ((COSTS_JSON, "COSTS_JSON"), (None, "costs.json")):
        try:
            if raw is None:
                p = BASE / "costs.json"
                if not p.exists():
                    continue
                data = json.loads(p.read_text(encoding="utf-8"))
            else:
                if not raw:
                    continue
                data = json.loads(raw)
            return {str(k): float(v) for k, v in data.items()}
        except Exception as exc:  # noqa: BLE001
            print(f"{src} 解析失败：{exc}")
    return {}


# --------------------------- 历史统计 ---------------------------

def fetch_image_urls(skus: list[str]) -> dict:
    """SKU → 主图 URL（用于推送消息里带商品图片）。"""
    out = {}
    skus = [str(x) for x in skus if x]
    if not skus:
        return out
    try:
        resp = api_post("/v3/product/info/list", {"sku": skus})
        for it in resp.get("items") or []:
            imgs = it.get("primary_image") or it.get("images") or []
            url = imgs[0] if isinstance(imgs, list) and imgs else (imgs if isinstance(imgs, str) else "")
            if url:
                out[str(it.get("sku"))] = url
    except Exception as exc:  # noqa: BLE001
        print("  图片获取失败：", exc)
    return out


def _local_online() -> bool:
    """本地监听在线时（心跳 < 240 秒），云端不再推送，避免重复。"""
    import base64, time, urllib.request
    try:
        req = urllib.request.Request(
            "https://api.github.com/repos/1107962155-ui/lotmi-watch/contents/%E5%BF%83%E8%B7%B3.json",
            headers={"User-Agent": "lotmi-cloud"})
        data = json.loads(urllib.request.urlopen(req, timeout=20).read().decode())
        content = base64.b64decode(data.get("content") or "").decode()
        ts = json.loads(content).get("ts") or 0
        return (time.time() - float(ts)) < 900
    except Exception:
        return True  # 读不到心跳时宁可跳过，避免重复推送


def fetch_delivered() -> list[dict]:
    out, cursor = [], ""
    while True:
        payload = {"filter": {"since": DELIVERED_SINCE, "to": iso(now_utc()), "statuses": ["delivered"]},
                   "limit": 100, "sort_dir": "ASC", "with": {"financial_data": True}}
        if cursor:
            payload["cursor"] = cursor
        resp = api_post("/v4/posting/fbs/list", payload)
        batch = resp.get("postings") or []
        out.extend(batch)
        cursor = resp.get("cursor") or ""
        if not resp.get("has_next") or not batch:
            break
        time.sleep(0.4)
    return out


def fetch_accruals(numbers: list[str]) -> dict:
    out = {}
    for start in range(0, len(numbers), 200):
        batch = numbers[start:start + 200]
        resp = api_post("/v1/finance/accrual/postings", {"posting_numbers": batch})
        for row in resp.get("posting_accruals") or []:
            out[row["posting_number"]] = row.get("accruals") or []
        time.sleep(1.0)
    return out


def fetch_types() -> dict:
    resp = api_post("/v1/finance/accrual/types", {})
    return {t["id"]: t["name"] for t in resp.get("accrual_types") or []}


def build_stats(postings: list[dict], accruals: dict, types: dict):
    """返回 (sku_stats, global_stats, rate_map)。"""
    records = []
    rates_by_date: dict = {}
    for p in postings:
        pn = p["posting_number"]
        products = p.get("products") or []
        listed = sum(float(pr["price"]["amount"]) * int(pr.get("quantity") or 1)
                     for pr in products if pr.get("price"))
        sale_by_sku = defaultdict(float)
        comm_by_sku = defaultdict(float)
        delivery_total = other_total = 0.0
        has_reversal = False
        for a in accruals.get(pn, []):
            name = types.get(a.get("type_id"))
            amt = float(a.get("accrued", {}).get("amount") or 0)
            sp = a.get("seller_price") or {}
            if name == "SaleCommission":
                if sp.get("amount") is not None:
                    sku = a.get("sku")
                    sale_by_sku[sku] += float(sp["amount"]) * int(a.get("quantity") or 1)
                    if float(sp["amount"]) < 0:
                        has_reversal = True
                comm_by_sku[a.get("sku")] += amt
            elif name == "RfbsGlobalDelivery":
                delivery_total += amt
            else:
                other_total += amt
        if has_reversal:
            continue
        sale_total = sum(sale_by_sku.values())
        if listed > 0 and sale_total > 0:
            ratio = sale_total / listed
            if 8 <= ratio <= 16:
                day = dt.datetime.fromisoformat(p["in_process_at"].replace("Z", "+00:00")).astimezone(BJ).date()
                rates_by_date[day] = max(rates_by_date.get(day, 0), ratio)
        records.append((p, products, listed, sale_by_sku, comm_by_sku, delivery_total, other_total))

    def rate_for_day(day: dt.date) -> float | None:
        best = None
        for d in sorted(rates_by_date):
            if d <= day:
                best = rates_by_date[d]
        if best is None and rates_by_date:
            best = rates_by_date[min(rates_by_date)]
        return best

    rows = []
    for p, products, listed, sale_by_sku, comm_by_sku, delivery_total, other_total in records:
        sale_total = sum(sale_by_sku.values())
        if sale_total <= 0:
            continue
        day = dt.datetime.fromisoformat(p["in_process_at"].replace("Z", "+00:00")).astimezone(BJ).date()
        rate = rate_for_day(day) or 12.4
        qty_total = sum(int(pr.get("quantity") or 1) for pr in products) or 1
        for pr in products:
            sku_id = pr.get("sku")
            offer = pr.get("offer_id") or ""
            qty = int(pr.get("quantity") or 1)
            rev = sale_by_sku.get(sku_id, 0.0)
            share = (rev / sale_total) if sale_total else qty / qty_total
            row_listed = float(pr["price"]["amount"]) * qty if pr.get("price") else 0.0
            rows.append({
                "offer": offer, "qty": qty, "rev": rev or share * sale_total,
                "listed": row_listed, "rate": rate,
                "comm": comm_by_sku.get(sku_id, 0.0) * (share if sku_id not in comm_by_sku else 1),
                "deliv": delivery_total * share,
                "other": other_total * share,
            })

    by_offer = defaultdict(list)
    for r in rows:
        by_offer[r["offer"]].append(r)

    stats, all_factor, all_comm, all_other, all_deliv = {}, [], [], [], []
    for offer, items in by_offer.items():
        factors = [i["rev"] / (i["listed"] * i["rate"]) for i in items if i["listed"] > 0 and i["rev"] > 0]
        comms = [i["comm"] / i["rev"] for i in items if i["rev"] > 0]
        others = [i["other"] / i["rev"] for i in items if i["rev"] > 0]
        delivs = [i["deliv"] / i["qty"] for i in items if i["qty"] > 0]
        st = {
            "n": len(items),
            "factor": statistics.median(factors) if factors else None,
            "comm": statistics.median(comms) if comms else None,
            "other": statistics.median(others) if others else None,
            "deliv": statistics.median(delivs) if delivs else None,
        }
        stats[offer] = st
        for lst, key in ((all_factor, "factor"), (all_comm, "comm"), (all_other, "other"), (all_deliv, "deliv")):
            if st[key] is not None:
                lst.append(st[key])

    gstats = {
        "factor": statistics.median(all_factor) if all_factor else 0.98,
        "comm": statistics.median(all_comm) if all_comm else -0.12,
        "other": statistics.median(all_other) if all_other else -0.05,
        "deliv": statistics.median(all_deliv) if all_deliv else -150.0,
    }
    return stats, gstats, rates_by_date


# --------------------------- 新订单 ---------------------------

def fetch_active(since: dt.datetime) -> list[dict]:
    resp = api_post("/v4/posting/fbs/list", {
        "filter": {"since": iso(since), "to": iso(now_utc()),
                   "statuses": ["awaiting_packaging", "awaiting_deliver", "delivering"]},
        "limit": 100, "sort_dir": "DESC", "with": {"financial_data": True},
    })
    return resp.get("postings") or []


def rate_for_date(rate_map: dict, day: dt.date) -> float | None:
    best = None
    for d in sorted(rate_map):
        if d <= day:
            best = rate_map[d]
    if best is None and rate_map:
        best = rate_map[min(rate_map)]
    return best


def estimate(p: dict, stats: dict, gstats: dict, rate_map: dict, costs: dict) -> dict:
    order_dt = dt.datetime.fromisoformat(p["in_process_at"].replace("Z", "+00:00")).astimezone(BJ)
    rate = rate_for_date(rate_map, order_dt.date())
    reasons, lines = [], []
    net_rub = cost_sum = 0.0
    for pr in p.get("products") or []:
        offer = pr.get("offer_id") or ""
        qty = int(pr.get("quantity") or 1)
        listed = float(pr["price"]["amount"]) * qty if pr.get("price") else 0.0
        st = stats.get(offer)
        cost = costs.get(offer)
        if st is None:
            reasons.append(f"货号 {offer} 无已签收历史（新货号），佣金/物流无法估算")
            continue
        if cost is None:
            reasons.append(f"货号 {offer} 还没填采购成本")
            cost = 0.0
        factor = st.get("factor") if st.get("factor") is not None else gstats["factor"]
        comm_r = st.get("comm") if st.get("comm") is not None else gstats["comm"]
        other_r = st.get("other") if st.get("other") is not None else gstats["other"]
        deliv_u = st.get("deliv") if st.get("deliv") is not None else gstats["deliv"]
        rev = listed * (rate or 0) * factor
        net_rub += rev + rev * comm_r + rev * other_r + deliv_u * qty
        cost_sum += cost * qty
        lines.append({"offer": offer, "qty": qty, "listed": listed, "sku": str(pr.get("sku"))})
    net_cny = net_rub / rate if rate else None
    ad_rub = ad_cny = 0.0
    ad_note = ""
    ad_est = False
    ad_src = ""
    ad_ref_rub = 0.0
    if AD_CTX is not None:
        exact = AD_CTX.lookup_order_charge(p.get("order_number") or "",
                                           p.get("posting_number") or "")
        if exact and exact.get("charge"):
            ad_rub = float(exact["charge"])
            ad_src = str(exact.get("source") or "")
        elif AD_CTX.charges_age_minutes() <= 120:
            ad_rub = 0.0
            age_days = (dt.date.today() - order_dt.date()).days
            if age_days <= 1:
                ad_note = "新单尚未进入广告归因报表，暂不扣广告费（以实际结算为准）"
                ad_ref_rub, _ = AD_CTX.ad_fee_for_order([ln["offer"] for ln in lines],
                                                        order_dt.date(), 7)
            else:
                ad_note = "广告归因报表里没有此单，判定为非广告单"
        else:
            ad_rub, ad_est = AD_CTX.ad_fee_for_order([ln["offer"] for ln in lines],
                                                     order_dt.date(), 7)
            if not ad_rub:
                ad_note = "当日无数据，近 7 天该货号也无广告花费"
        ad_cny = (ad_rub / rate) if (rate and ad_rub) else 0.0
    else:
        ad_note = "未接入广告数据"
    ok = not reasons and net_cny is not None
    return {"ok": ok, "net_cny": net_cny, "cost": cost_sum,
            "ad_rub": ad_rub, "ad_cny": ad_cny, "ad_note": ad_note,
            "ad_est": ad_est, "ad_src": ad_src,
            "ad_ref_rub": ad_ref_rub,
            "ad_ref_cny": (ad_ref_rub / rate) if (rate and ad_ref_rub) else 0.0,
            "profit": (net_cny - cost_sum - ad_cny) if ok else None,
            "rate": rate, "order_dt": order_dt, "reasons": reasons, "lines": lines}


def format_msg(p: dict, est: dict, images: dict | None = None) -> tuple[str, str]:
    pn = p.get("posting_number", "")
    title = f"新订单 {pn}"
    lines = [
        f"状态：{STATUS_CN.get(p.get('status'), p.get('status'))}",
        f"下单：{est['order_dt'].strftime('%Y-%m-%d %H:%M')}",
        f"货件：{pn}",
    ]
    for ln in est["lines"]:
        lines.append(f"· {ln['offer']} × {ln['qty']}｜挂牌 {ln['listed']:.0f} CNY")
        url = (images or {}).get(ln.get("sku", ""))
        if url:
            lines.append(f"![商品图]({url})")
    if est["ok"]:
        lines += ["", f"**预估利润：{est['profit']:,.2f} CNY**",
                  f"预估净结算：{est['net_cny']:,.2f} CNY（汇率 {est['rate']:.4f}）",
                  f"预估成本：{est['cost']:,.2f} CNY"]
        if est.get("ad_cny"):
            if est.get("ad_src"):
                tag = f"广告单·{est['ad_src']}，按该单实际扣费"
            elif est.get("ad_est"):
                tag = "按近 7 天单均估算，当日广告未结算"
            else:
                tag = "当日该货号均摊"
            lines.append(f"已扣广告费：{est['ad_cny']:,.2f} CNY（{est['ad_rub']:,.0f} RUB，{tag}）")
        elif est.get("ad_ref_cny"):
            lines.append(f"广告费：{est.get('ad_note') or '尚未归因'}"
                         f"；若为 CPA 广告单预计约 {est['ad_ref_cny']:,.2f} CNY"
                         f"（{est['ad_ref_rub']:,.0f} RUB）")
        elif est.get("ad_note"):
            lines.append(f"广告费：{est['ad_note']}")
        lines.append("（按同货号已签收历史比例估算，签收后以实际结算为准）")
    else:
        lines += ["", "**⚠️ 无法计算利润**", "原因："] + [f"· {r}" for r in est["reasons"]]
        if est["net_cny"]:
            lines.append(f"已知预估净结算：{est['net_cny']:,.2f} CNY（数据不全）")
    return title, "\n".join(lines)


def push_wechat(title: str, content: str) -> None:
    if not PUSHPLUS_TOKEN:
        print("（未配置 PUSHPLUS_TOKEN，仅打印）")
        print(title)
        print(content)
        return
    payload = urllib.parse.urlencode({"token": PUSHPLUS_TOKEN, "title": title,
                                      "content": content, "template": "markdown"}).encode("utf-8")
    req = urllib.request.Request("http://www.pushplus.plus/send", data=payload, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    with urllib.request.urlopen(req, timeout=30) as resp:
        print("PushPlus 返回：", resp.read().decode("utf-8", "replace")[:150])


# --------------------------- 主流程 ---------------------------

def main() -> None:
    state = load_state()
    costs = load_costs()
    init_ads()

    print("拉取已签收历史 ...")
    delivered = fetch_delivered()
    accruals = fetch_accruals([p["posting_number"] for p in delivered])
    types = fetch_types()
    stats, gstats, rate_map = build_stats(delivered, accruals, types)
    print(f"已签收 {len(delivered)} 笔，货号 {len(stats)} 个，汇率日期 {len(rate_map)} 个，成本 {len(costs)} 个")
    print(f"全局兜底：实收率 {gstats['factor']:.4f}，佣金率 {gstats['comm']:.4f}，"
          f"其他费率 {gstats['other']:.4f}，单件物流 {gstats['deliv']:.2f}")

    active = fetch_active(now_utc() - dt.timedelta(days=7))
    seen = set(state.get("seen") or [])

    if not state.get("initialized") and not INIT_FLAG:
        for p in active:
            seen.add(p["posting_number"])
        state["seen"] = sorted(seen)
        state["initialized"] = True
        save_state(state)
        print(f"首次运行：初始化 {len(seen)} 笔进行中订单（不补推）")
        return

    new = [p for p in active if p["posting_number"] not in seen]
    print(f"进行中 {len(active)} 笔，新订单 {len(new)} 笔")
    new_skus = [str(pr.get("sku")) for p in new for pr in p.get("products") or []]
    images = fetch_image_urls(new_skus) if new else {}
    local_online = _local_online()
    _seen_now = set()
    for p in new:
        _pn = p.get("posting_number")
        if _pn in _seen_now:
            continue
        _seen_now.add(_pn)
        if local_online:
            print('  本地监听在线，云端跳过推送')
            continue
        est = estimate(p, stats, gstats, rate_map, costs)
        title, msg = format_msg(p, est, images)
        push_wechat(title, msg)
        seen.add(p["posting_number"])
    state["seen"] = sorted(seen)
    state["last_check"] = iso(now_utc())
    save_state(state)


if __name__ == "__main__":
    main()
