#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""把 Performance API 广告数据换算成「按货号 + 按天」的广告费，供利润报表分摊。

核心口径：
- 活动日花费(ads_daily) × 活动内各 SKU 花费占比(ads_sku_report) → 落到 (货号, 日期)
- 订单行按 (货号, 下单日期) 归集；同一天同一货号有多单时，按收入占比分摊
- 广告费口径 = Ozon 实际扣费（含 CPC 点击费 + CPA 按订单佣金）

只读模块，不写任何外部数据。
"""
from __future__ import annotations

import datetime as dt
import json
import time
from collections import defaultdict
from pathlib import Path

BASE = Path(__file__).resolve().parent
API = BASE / "数据源" / "api"

FILES = {
    "campaigns": "ads_campaigns.json",
    "daily": "ads_daily.json",
    "expense": "ads_expense.json",
    "sku_report": "ads_sku_report.json",
    "sku_cpa": "ads_sku_cpa.json",
    "cpa_orders": "ads_cpa_orders.json",
    "meta": "ads_meta.json",
}


def _num(value) -> float:
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).replace("\xa0", "").replace(" ", "").replace(",", ".")
    try:
        return float(text)
    except ValueError:
        return 0.0


def _date_key(value) -> str:
    if isinstance(value, dt.datetime):
        return value.date().isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    text = str(value or "").strip()
    return text[:10]


def _read(name: str):
    path = API / FILES[name]
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _creds() -> tuple[str, str]:
    import os
    cid = os.environ.get("PERF_CLIENT_ID", "").strip()
    secret = os.environ.get("PERF_CLIENT_SECRET", "").strip()
    if cid and secret:
        return cid, secret
    env_file = BASE.parent / "ozon_ads" / "performance.env"
    if env_file.exists():
        env = {}
        for raw in env_file.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
        return env.get("PERF_CLIENT_ID", ""), env.get("PERF_CLIENT_SECRET", "")
    return "", ""


MAPPING_NAME = "ads_mapping.json"
CHARGES_NAME = "ads_order_charges.json"


def _cache_dir() -> Path:
    """缓存目录：有 数据源/api 就用它，独立部署（云监听）退回脚本目录。"""
    api_dir = API
    try:
        api_dir.mkdir(parents=True, exist_ok=True)
        return api_dir
    except OSError:
        return BASE


class AdContext:
    """广告数据索引。available=False 时所有分摊返回 0，报表可照常生成。"""

    def __init__(self) -> None:
        self.available = False
        self.campaigns: dict[str, dict] = {}
        self.sku_offer: dict[str, str] = {}
        self.campaign_sku: dict[str, list[tuple[str, float]]] = {}
        self.sku_day: dict[tuple[str, str], dict] = {}
        self.sku_meta: dict[str, dict] = {}
        self.campaign_total: dict[str, dict] = {}
        self.day_total: dict[str, dict] = {}
        self.cpa_orders: list[dict] = []
        self.order_charges: dict[str, dict] = {}
        self.charges_at: str = ""
        self.meta: dict = {}
        self.notes: list[str] = []

    # ---------- 载入 ----------
    def load(self) -> "AdContext":
        daily = _read("daily")
        sku_report = _read("sku_report") or {}
        sku_cpa = _read("sku_cpa") or []
        campaigns = _read("campaigns") or []
        self.meta = _read("meta") or {}
        if not daily and not sku_report:
            # 独立部署：没有本地广告数据，用映射快照 + refresh_daily() 实时换算
            self.load_mapping()
            self.available = bool(self.campaign_sku)
            self.notes.append("无本地广告数据" + ("，已加载映射快照" if self.campaign_sku else ""))
            return self
        if not daily:
            self.notes.append("没有广告日数据（先运行 fetch_ads_api.py）")
            self.load_mapping()
            self.available = bool(self.campaign_sku)
            return self

        self.campaigns = {str(c.get("id")): c for c in campaigns if c.get("id")}

        products = json.loads((API / "products_all.json").read_text(encoding="utf-8")) \
            if (API / "products_all.json").exists() else []
        for it in products:
            sku = str(it.get("sku") or it.get("id") or "")
            if sku and it.get("offer_id"):
                self.sku_offer[sku] = it["offer_id"]

        # 活动内 SKU 花费占比
        spend_by_campaign: dict[str, dict[str, float]] = defaultdict(dict)
        for key, row in sku_report.items():
            cid, _, sku = str(key).partition("|")
            if not sku:
                continue
            spend = _num(row.get("moneySpent"))
            spend_by_campaign[cid][sku] = spend_by_campaign[cid].get(sku, 0.0) + spend
            self.sku_meta.setdefault(sku, {"title": row.get("title") or "",
                                           "price": _num(row.get("price"))})
        for cid, per_sku in spend_by_campaign.items():
            total = sum(per_sku.values())
            if total > 0:
                self.campaign_sku[cid] = [(sku, v / total) for sku, v in per_sku.items()]
            else:
                self.campaign_sku[cid] = [(sku, 1.0 / len(per_sku)) for sku in per_sku]

        # CPA 活动（不在 sku_report 里）：按 CPA 商品报表的 SKU 归属
        cpa_skus = [str(r.get("SKU")) for r in sku_cpa if r.get("SKU")]
        for r in sku_cpa:
            sku = str(r.get("SKU"))
            self.sku_meta.setdefault(sku, {"title": r.get("Title") or "",
                                           "price": _num(r.get("Price"))})
        cpa_spend = {str(r.get("SKU")): _num(r.get("MoneySpent")) for r in sku_cpa}
        cpa_total = sum(cpa_spend.values())
        for cid in self.campaigns:
            if cid in self.campaign_sku or not cpa_skus:
                continue
            if cpa_total > 0:
                self.campaign_sku[cid] = [(s, cpa_spend[s] / cpa_total) for s in cpa_skus]
            else:
                self.campaign_sku[cid] = [(s, 1.0 / len(cpa_skus)) for s in cpa_skus]

        # 日 × 活动 → 日 × 货号
        for row in daily:
            cid = str(row.get("id"))
            date = _date_key(row.get("date"))
            spend = _num(row.get("moneySpent"))
            views = _num(row.get("views"))
            clicks = _num(row.get("clicks"))
            orders = _num(row.get("orders"))
            revenue = _num(row.get("ordersMoney"))

            c = self.campaign_total.setdefault(cid, {"spend": 0.0, "views": 0.0, "clicks": 0.0,
                                                    "orders": 0.0, "revenue": 0.0, "days": set()})
            c["spend"] += spend
            c["views"] += views
            c["clicks"] += clicks
            c["orders"] += orders
            c["revenue"] += revenue
            c["days"].add(date)

            d = self.day_total.setdefault(date, {"spend": 0.0, "views": 0.0, "clicks": 0.0,
                                                 "orders": 0.0, "revenue": 0.0})
            d["spend"] += spend
            d["views"] += views
            d["clicks"] += clicks
            d["orders"] += orders
            d["revenue"] += revenue

            for sku, share in self.campaign_sku.get(cid, []):
                offer = self.sku_offer.get(sku)
                if not offer:
                    continue
                bucket = self.sku_day.setdefault((offer, date),
                                                 {"spend": 0.0, "revenue": 0.0, "orders": 0.0})
                bucket["spend"] += spend * share
                bucket["revenue"] += revenue * share
                bucket["orders"] += orders * share

        self.cpa_orders = _read("cpa_orders") or []
        if not self.campaign_sku:
            # 独立部署（如云监听仓库）没有 ads_sku_report，用映射快照
            self.load_mapping()
        self.available = bool(self.sku_day)
        mapped = sum(1 for cid in self.campaign_total if self.campaigns.get(cid, {}).get("id"))
        self.notes.append(f"活动 {len(self.campaign_total)} 个映射到货号 "
                          f"{len({o for o, _ in self.sku_day})} 个")
        if self.campaign_sku:
            try:
                self.save_mapping()
            except OSError:
                pass
        return self

    # ---------- 映射快照（供独立部署复用） ----------
    def save_mapping(self) -> None:
        data = {
            "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
            "note": "活动→SKU 花费占比 + SKU→货号；独立部署（云监听）用它换算广告费",
            "sku_offer": self.sku_offer,
            "campaign_sku": {cid: [[sku, share] for sku, share in pairs]
                             for cid, pairs in self.campaign_sku.items()},
            "sku_meta": self.sku_meta,
        }
        (API / MAPPING_NAME).write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")

    def load_mapping(self) -> bool:
        path = API / MAPPING_NAME
        if not path.exists():
            path = BASE / MAPPING_NAME
        if not path.exists():
            return False
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        for sku, offer in (data.get("sku_offer") or {}).items():
            self.sku_offer.setdefault(sku, offer)
        for cid, pairs in (data.get("campaign_sku") or {}).items():
            if cid not in self.campaign_sku and pairs:
                self.campaign_sku[cid] = [(str(s), float(w)) for s, w in pairs]
        self.sku_meta = {**data.get("sku_meta", {}), **self.sku_meta}
        return bool(self.campaign_sku)

    # ---------- 当日轻量刷新（单次 GET，独立部署用） ----------
    def refresh_daily(self, days: int = 7) -> bool:
        """只刷最近 N 天的活动日花费（不做异步报表），用于新订单/日报的实时广告费。"""
        cid, secret = _creds()
        if not cid or not secret:
            return False
        import urllib.error
        import urllib.request
        host = "https://api-performance.ozon.ru"
        try:
            payload = json.dumps({"client_id": cid, "client_secret": secret,
                                  "grant_type": "client_credentials"}).encode()
            req = urllib.request.Request(host + "/api/client/token", data=payload, method="POST")
            req.add_header("Content-Type", "application/json")
            with urllib.request.urlopen(req, timeout=30) as resp:
                token = json.loads(resp.read().decode())["access_token"]
            today = dt.date.today()
            start = today - dt.timedelta(days=days)
            url = f"{host}/api/client/statistics/daily/json?dateFrom={start}&dateTo={today}"
            req = urllib.request.Request(url)
            req.add_header("Authorization", "Bearer " + token)
            with urllib.request.urlopen(req, timeout=60) as resp:
                rows = json.loads(resp.read().decode()).get("rows", [])
        except Exception:  # noqa: BLE001 —— 拉不到就用已有快照
            return False
        if not rows:
            return False
        cutoff = start.isoformat()
        for key in [k for k in self.sku_day if k[1] >= cutoff]:
            del self.sku_day[key]
        for row in rows:
            cid_ = str(row.get("id"))
            date = _date_key(row.get("date"))
            spend = _num(row.get("moneySpent"))
            orders = _num(row.get("orders"))
            revenue = _num(row.get("ordersMoney"))
            for sku, share in self.campaign_sku.get(cid_, []):
                offer = self.sku_offer.get(sku)
                if not offer:
                    continue
                bucket = self.sku_day.setdefault((offer, date),
                                                 {"spend": 0.0, "revenue": 0.0, "orders": 0.0})
                bucket["spend"] += spend * share
                bucket["revenue"] += revenue * share
                bucket["orders"] += orders * share
        self.available = bool(self.sku_day)
        self.notes.append(f"已刷新 {len(rows)} 条日广告（{start}~{today}）")
        return True

    # ---------- 单笔订单精确扣费（广告归因报表） ----------
    def _perf_token(self) -> str:
        cid, secret = _creds()
        if not cid or not secret:
            return ""
        import urllib.request
        payload = json.dumps({"client_id": cid, "client_secret": secret,
                              "grant_type": "client_credentials"}).encode()
        req = urllib.request.Request("https://api-performance.ozon.ru/api/client/token",
                                     data=payload, method="POST")
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode())["access_token"]
        except Exception:  # noqa: BLE001
            return ""

    def load_order_charges(self, days: int = 14, ttl_min: int = 60, force: bool = False) -> dict:
        """拉「按订单广告」报表，得到每笔订单的实际扣费与来源；带 TTL 缓存。"""
        path = _cache_dir() / CHARGES_NAME
        if not force and path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                self.charges_at = data.get("generated_at", "")
                self.order_charges = data.get("orders") or {}
                age = (dt.datetime.now()
                       - dt.datetime.fromisoformat(self.charges_at)).total_seconds() / 60
                if age <= ttl_min and int(data.get("days") or 0) >= days:
                    return self.order_charges
            except Exception:  # noqa: BLE001
                pass
        token = self._perf_token()
        if not token:
            return self.order_charges
        import urllib.request
        host = "https://api-performance.ozon.ru"
        today = dt.date.today()
        start = today - dt.timedelta(days=days)
        try:
            req = urllib.request.Request(
                host + "/api/client/statistic/orders/generate/json",
                data=json.dumps({"from": f"{start}T00:00:00Z",
                                 "to": f"{today + dt.timedelta(days=1)}T00:00:00Z"}).encode(),
                method="POST")
            req.add_header("Authorization", "Bearer " + token)
            req.add_header("Content-Type", "application/json")
            with urllib.request.urlopen(req, timeout=60) as resp:
                uuid = json.loads(resp.read().decode()).get("UUID")
            if not uuid:
                return self.order_charges
            state = ""
            for _ in range(40):
                time.sleep(3)
                req = urllib.request.Request(host + f"/api/client/statistics/{uuid}")
                req.add_header("Authorization", "Bearer " + token)
                with urllib.request.urlopen(req, timeout=30) as resp:
                    info = json.loads(resp.read().decode())
                state = info.get("state", "")
                if state in {"OK", "ERROR"}:
                    break
            if state != "OK":
                return self.order_charges
            req = urllib.request.Request(host + f"/api/client/statistics/report?UUID={uuid}")
            req.add_header("Authorization", "Bearer " + token)
            with urllib.request.urlopen(req, timeout=120) as resp:
                rows = json.loads(resp.read().decode("utf-8-sig", "replace")).get("rows", [])
        except Exception:  # noqa: BLE001
            return self.order_charges

        charges: dict[str, dict] = {}
        for row in rows:
            no = str(row.get("orderNumber") or "").strip()
            if not no:
                continue
            charges[no] = {"charge": _num(row.get("bidValue")),
                           "source": row.get("ordersSource") or "",
                           "sku": str(row.get("sku") or ""),
                           "date": row.get("date") or ""}
        self.order_charges = charges
        self.charges_at = dt.datetime.now().isoformat(timespec="seconds")
        try:
            path.write_text(json.dumps({"generated_at": self.charges_at, "days": days,
                                        "orders": charges}, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
        self.notes.append(f"广告订单扣费缓存已更新：{len(charges)} 笔")
        return charges

    def lookup_order_charge(self, order_number: str = "", posting_number: str = "") -> dict | None:
        """按订单号查该笔订单的广告扣费；查不到返回 None（即不在广告归因报表里）。"""
        cands = [str(order_number or "").strip()]
        pn = str(posting_number or "").strip()
        if pn:
            cands.append(pn.rsplit("-", 1)[0])
        for c in cands:
            if c and c in self.order_charges:
                return self.order_charges[c]
        return None

    def charges_age_minutes(self) -> float:
        if not self.charges_at:
            return 9e9
        try:
            return (dt.datetime.now() - dt.datetime.fromisoformat(self.charges_at)).total_seconds() / 60
        except ValueError:
            return 9e9

    def order_ad_rub(self, offers: list[str], day) -> float:
        """单笔订单的广告费（该货号当日均摊）。多货号订单按货号各算一份。"""
        if not self.available:
            return 0.0
        date = _date_key(day)
        total = 0.0
        for offer in {o for o in offers if o}:
            bucket = self.sku_day.get((offer, date))
            if not bucket or bucket["spend"] <= 0:
                continue
            n = bucket["orders"] if bucket["orders"] > 0 else 1.0
            total += bucket["spend"] / n
        return total

    def recent_avg_order_fee(self, offers: list[str], days: int = 7, ref_date=None) -> float:
        """近 N 天该货号的单均广告费。用于当日广告还没结算时的估算。"""
        if not self.available:
            return 0.0
        ref = ref_date or dt.date.today()
        if isinstance(ref, str):
            ref = dt.date.fromisoformat(ref[:10])
        cutoff = (ref - dt.timedelta(days=days)).isoformat()
        wanted = {o for o in offers if o}
        spend = orders = 0.0
        for (offer, date), b in self.sku_day.items():
            if offer in wanted and date >= cutoff:
                spend += b["spend"]
                orders += b["orders"]
        return (spend / orders) if orders > 0 else 0.0

    def ad_fee_for_order(self, offers: list[str], day, days: int = 7) -> tuple[float, bool]:
        """返回 (广告费RUB, 是否为估算)。当日无数据时用近 N 天单均兜底。"""
        fee = self.order_ad_rub(offers, day)
        if fee > 0:
            return fee, False
        est = self.recent_avg_order_fee(offers, days, day)
        return est, est > 0

    # ---------- 分摊 ----------
    def allocate(self, df, date_col: str, offer_col: str, rev_col: str) -> list[float]:
        """按 (货号, 下单日期) 把当天该货号的广告费全额分到订单行。

        同组内按收入占比；该组订单收入为 0 时按行数均摊。
        组内合计恒等于该组广告费，避免口径差异造成漏摊。
        """
        if not self.available or df is None or len(df) == 0:
            return [0.0] * (0 if df is None else len(df))
        rows = [(str(getattr(r, offer_col, "") or ""),
                 _date_key(getattr(r, date_col, "")),
                 float(getattr(r, rev_col, 0) or 0))
                for r in df.itertuples(index=False)]
        groups: dict[tuple[str, str], list[int]] = defaultdict(list)
        for i, (offer, date, _rev) in enumerate(rows):
            groups[(offer, date)].append(i)
        out = [0.0] * len(rows)
        for key, idxs in groups.items():
            bucket = self.sku_day.get(key)
            if not bucket or bucket["spend"] <= 0:
                continue
            total_rev = sum(rows[i][2] for i in idxs)
            if total_rev > 0:
                for i in idxs:
                    out[i] = bucket["spend"] * rows[i][2] / total_rev
            else:
                share = bucket["spend"] / len(idxs)
                for i in idxs:
                    out[i] = share
        return out

    # ---------- 报表数据 ----------
    def sku_summary(self) -> list[dict]:
        acc: dict[str, dict] = defaultdict(lambda: {"spend": 0.0, "revenue": 0.0, "orders": 0.0})
        for (offer, _date), b in self.sku_day.items():
            a = acc[offer]
            a["spend"] += b["spend"]
            a["revenue"] += b["revenue"]
            a["orders"] += b["orders"]
        rows = []
        for offer, a in acc.items():
            meta = next((v for k, v in self.sku_meta.items()
                         if self.sku_offer.get(k) == offer), {})
            rows.append({
                "货号": offer,
                "商品名称": meta.get("title", ""),
                "广告费RUB": round(a["spend"], 2),
                "广告归因订单": round(a["orders"], 2),
                "广告归因销售额RUB": round(a["revenue"], 2),
                "ACOS": (a["spend"] / a["revenue"]) if a["revenue"] else None,
            })
        return sorted(rows, key=lambda r: -r["广告费RUB"])

    def day_summary(self) -> list[dict]:
        rows = []
        cum = 0.0
        for date in sorted(self.day_total):
            d = self.day_total[date]
            cum += d["spend"]
            rows.append({"日期": date, "广告费RUB": round(d["spend"], 2),
                         "曝光": int(d["views"]), "点击": int(d["clicks"]),
                         "CTR": (d["clicks"] / d["views"]) if d["views"] else None,
                         "PC": round(d["spend"] / d["clicks"], 2) if d["clicks"] else None,
                         "广告归因订单": int(d["orders"]),
                         "广告归因销售额RUB": round(d["revenue"], 2),
                         "ACOS": (d["spend"] / d["revenue"]) if d["revenue"] else None,
                         "累计广告费RUB": round(cum, 2)})
        return rows

    def campaign_summary(self) -> list[dict]:
        rows = []
        for cid, c in self.campaign_total.items():
            meta = self.campaigns.get(cid, {})
            rows.append({
                "活动ID": cid,
                "活动名称": meta.get("title", ""),
                "付费方式": meta.get("PaymentType", ""),
                "状态": meta.get("state", ""),
                "有数据天数": len(c["days"]),
                "曝光": int(c["views"]),
                "点击": int(c["clicks"]),
                "CTR": (c["clicks"] / c["views"]) if c["views"] else None,
                "CPC": round(c["spend"] / c["clicks"], 2) if c["clicks"] else None,
                "广告费RUB": round(c["spend"], 2),
                "广告归因订单": int(c["orders"]),
                "广告归因销售额RUB": round(c["revenue"], 2),
                "ACOS": (c["spend"] / c["revenue"]) if c["revenue"] else None,
            })
        return sorted(rows, key=lambda r: -r["广告费RUB"])

    def totals(self) -> dict:
        spend = sum(c["spend"] for c in self.campaign_total.values())
        revenue = sum(c["revenue"] for c in self.campaign_total.values())
        clicks = sum(c["clicks"] for c in self.campaign_total.values())
        views = sum(c["views"] for c in self.campaign_total.values())
        return {"spend": spend, "revenue": revenue, "views": views, "clicks": clicks,
                "acos": (spend / revenue) if revenue else None,
                "cpc": (spend / clicks) if clicks else None}


def load_ads() -> AdContext:
    return AdContext().load()


if __name__ == "__main__":
    ctx = load_ads()
    print("广告数据可用:", ctx.available)
    print("说明:", "；".join(ctx.notes))
    print("合计:", json.dumps({k: (round(v, 2) if isinstance(v, float) else v)
                              for k, v in ctx.totals().items()}, ensure_ascii=False))
    print("\n按货号:")
    for r in ctx.sku_summary():
        print(" ", json.dumps(r, ensure_ascii=False))
    print("\n按活动:")
    for r in ctx.campaign_summary():
        print(" ", json.dumps(r, ensure_ascii=False))
