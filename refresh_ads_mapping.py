#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""重建 ads_mapping.json（活动→SKU 花费占比 + SKU→货号），供云监听换算广告费。

数据来源：
- Ozon Performance API：活动列表 + 近 60 天 SKU 级报表（异步）
- Lotmi Seller API：/v3/product/info/list 拿 SKU→货号

无凭据时安全退出（不影响 workflow）。建议由 daily.yml 每天跑一次。
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

BASE = Path(__file__).resolve().parent
OUT = BASE / "ads_mapping.json"
PERF_HOST = "https://api-performance.ozon.ru"
LOTMI_HOST = "https://api-seller.lotmi.cn"
DAYS = 60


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


def perf_token() -> str:
    cid = os.environ.get("PERF_CLIENT_ID", "").strip()
    secret = os.environ.get("PERF_CLIENT_SECRET", "").strip()
    if not cid or not secret:
        return ""
    payload = json.dumps({"client_id": cid, "client_secret": secret,
                          "grant_type": "client_credentials"}).encode()
    req = urllib.request.Request(PERF_HOST + "/api/client/token", data=payload, method="POST")
    req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode())["access_token"]


def perf_call(token: str, method: str, path: str, payload: dict | None = None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(PERF_HOST + path, data=data, method=method)
    req.add_header("Authorization", "Bearer " + token)
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def async_report(token: str, path: str, payload: dict) -> str:
    code, body = perf_call(token, "POST", path, payload)
    if code != 200:
        print(f"  提交失败 {code}: {body[:160]}")
        return ""
    uuid = json.loads(body).get("UUID")
    if not uuid:
        return ""
    for _ in range(60):
        time.sleep(3)
        code, b2 = perf_call(token, "GET", f"/api/client/statistics/{uuid}")
        info = json.loads(b2) if b2.strip().startswith("{") else {}
        if info.get("state") in {"OK", "ERROR"}:
            break
    if info.get("state") != "OK":
        print(f"  报表失败 state={info.get('state')} {info.get('error')}")
        return ""
    req = urllib.request.Request(PERF_HOST + f"/api/client/statistics/report?UUID={uuid}")
    req.add_header("Authorization", "Bearer " + token)
    with urllib.request.urlopen(req, timeout=180) as resp:
        return resp.read().decode("utf-8-sig", "replace")


def seller_post(path: str, payload: dict) -> dict:
    cid = os.environ.get("LOTMI_CLIENT_ID", "").strip() or "5340743"
    key = os.environ.get("LOTMI_API_KEY", "").strip() or "b3616b3a-a05c-4ab6-ac25-9d045cdfed73"
    data = json.dumps(payload).encode()
    req = urllib.request.Request(LOTMI_HOST + path, data=data, method="POST")
    req.add_header("Client-Id", cid)
    req.add_header("Api-Key", key)
    req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=90) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def main() -> None:
    token = perf_token()
    if not token:
        print("未配置 PERF_CLIENT_ID / PERF_CLIENT_SECRET，跳过映射重建（保留现有 ads_mapping.json）")
        return

    code, body = perf_call(token, "GET", "/api/client/campaign")
    campaigns = json.loads(body).get("list", []) if code == 200 else []
    ids = [str(c["id"]) for c in campaigns if c.get("id")]
    print(f"活动 {len(ids)} 个")

    start = date.today() - timedelta(days=DAYS)
    text = async_report(token, "/api/client/statistics/json",
                        {"campaigns": ids, "dateFrom": str(start),
                         "dateTo": str(date.today()), "groupBy": "NO_GROUP_BY"})
    if not text:
        print("拿不到 SKU 报表，保留现有映射")
        return

    payload = json.loads(text)
    campaign_sku: dict[str, list[list]] = {}
    sku_meta: dict[str, dict] = {}
    all_skus: set[str] = set()
    for cid, rep in payload.items():
        per_sku: dict[str, float] = {}
        for row in (rep.get("report") or {}).get("rows", []):
            sku = str(row.get("sku") or "")
            if not sku:
                continue
            per_sku[sku] = per_sku.get(sku, 0.0) + num(row.get("moneySpent"))
            sku_meta[sku] = {"title": row.get("title") or "", "price": num(row.get("price"))}
            all_skus.add(sku)
        if per_sku:
            total = sum(per_sku.values())
            pairs = ([[s, v / total] for s, v in per_sku.items()] if total > 0
                     else [[s, 1.0 / len(per_sku)] for s in per_sku])
            campaign_sku[str(cid)] = pairs

    sku_offer: dict[str, str] = {}
    sku_list = sorted(all_skus)

    # CPA（按订单付费）活动不在 SKU 报表里，用商品报表补齐归属
    missing = [cid for cid in ids if cid not in campaign_sku]
    if missing:
        rfc_from = datetime.combine(start, datetime.min.time()).isoformat() + "Z"
        rfc_to = datetime.combine(date.today() + timedelta(days=1), datetime.min.time()).isoformat() + "Z"
        cpa_text = async_report(token, "/api/client/statistic/products/generate/json",
                                {"from": rfc_from, "to": rfc_to})
        if cpa_text:
            rows = json.loads(cpa_text).get("rows", [])
            cpa_spend: dict[str, float] = {}
            for row in rows:
                sku = str(row.get("SKU") or "")
                if not sku:
                    continue
                cpa_spend[sku] = cpa_spend.get(sku, 0.0) + num(row.get("MoneySpent"))
                if row.get("OfferID"):
                    sku_offer.setdefault(sku, str(row["OfferID"]))
                sku_meta.setdefault(sku, {"title": row.get("Title") or "",
                                          "price": num(row.get("Price"))})
                all_skus.add(sku)
            if cpa_spend:
                total = sum(cpa_spend.values())
                pairs = ([[s, v / total] for s, v in cpa_spend.items()] if total > 0
                         else [[s, 1.0 / len(cpa_spend)] for s in cpa_spend])
                for cid in missing:
                    campaign_sku[cid] = [list(p) for p in pairs]
                print(f"  CPA 活动补齐 {len(missing)} 个 → SKU {len(cpa_spend)} 个")
        else:
            print("  CPA 商品报表没拿到，CPA 活动可能换算不到广告费")

    sku_list = sorted(all_skus)
    for i in range(0, len(sku_list), 1000):
        try:
            resp = seller_post("/v3/product/info/list", {"sku": [int(s) for s in sku_list[i:i + 1000]]})
            for it in resp.get("items") or []:
                sku = str(it.get("sku") or it.get("id") or "")
                if sku and it.get("offer_id"):
                    sku_offer[sku] = it["offer_id"]
        except Exception as exc:  # noqa: BLE001
            print(f"  取商品信息失败：{exc}")

    data = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "note": "由 refresh_ads_mapping.py 自动重建（活动→SKU 占比 + SKU→货号）",
        "period": f"{start} ~ {date.today()}",
        "sku_offer": sku_offer,
        "campaign_sku": campaign_sku,
        "sku_meta": sku_meta,
    }
    old = OUT.read_text(encoding="utf-8") if OUT.exists() else ""
    new = json.dumps(data, ensure_ascii=False, indent=1)
    if old.strip() == new.strip():
        print("映射无变化")
        return
    OUT.write_text(new, encoding="utf-8")
    print(f"映射已更新：活动 {len(campaign_sku)} 个｜SKU {len(sku_offer)} 个→货号｜{OUT.name}")


if __name__ == "__main__":
    main()
