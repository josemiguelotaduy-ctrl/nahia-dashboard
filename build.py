#!/usr/bin/env python3
"""Nahia Home P&L & Stock Coverage dashboard builder.

Fetches Shopify, PayPal, Meta, Google Ads (Sheet CSV), live Shopify inventory,
ShopifyQL historical inventory/sales, and optional Klaviyo Back-in-Stock events.
Aggregates daily P&L + rolling 365-day stock coverage/loss/buying intelligence
and writes dashboard/index.html (self-contained), dashboard/public/index.html,
and dashboard/data.json.
Run daily:  python3 dashboard/build.py
"""
import csv, hashlib, io, json, math, os, sys, time, urllib.parse, urllib.request
import datetime as dt
from collections import defaultdict
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.abspath(__file__))
TZ = ZoneInfo("Europe/Madrid")
START = os.environ.get("DASH_START", "2022-08-01")


def load_env():
    env = dict(os.environ)
    for path in (os.path.join(ROOT, "..", ".env"), os.path.join(ROOT, ".env")):
        if os.path.exists(path):
            for line in open(path):
                line = line.strip()
                if "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    env.setdefault(k, v.strip().strip('"').strip("'"))
    return env


ENV = load_env()
days = defaultdict(lambda: defaultdict(float))
orders_out = []
stock_out = {}


def http_json(url, data=None, headers=None, auth=None):
    req = urllib.request.Request(url, data=data, headers=headers or {})
    if auth:
        import base64
        req.add_header("Authorization", "Basic " + base64.b64encode(auth.encode()).decode())
    return json.load(urllib.request.urlopen(req, timeout=60))


def local_date(iso):
    d = dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(TZ)
    return d.date().isoformat()


def infer_pack_size(title, product_type, unit_cost):
    """Estimate realistic B2B wholesale carton/pack size for replenishment."""
    t = f"{title or ''} {product_type or ''}".lower()
    table_kw = (
        "plato", "vaso", "copa", "bol ", "bol,", "taza", "cuchara",
        "cucharilla", "tenedor", "cuchillo", "servilleta", "mantel individual",
    )
    if unit_cost < 18.0 and any(kw in t for kw in table_kw):
        return 6
    if unit_cost < 16.0:
        return 4
    if unit_cost < 45.0:
        return 2
    return 1


def fetch_bis_waitlist(since_365):
    """Fetch Klaviyo Back-in-Stock (W4DcFk) counts per variant; cache to bis_history.json."""
    cache_path = os.path.join(ROOT, "bis_history.json")
    cached = {}
    if os.path.exists(cache_path):
        try:
            cached = json.load(open(cache_path, encoding="utf-8"))
        except Exception as e:
            print(f"BIS cache read warning: {e}", file=sys.stderr)

    api_key = (ENV.get("KLAVIYO_API_KEY") or "").strip()
    if not api_key:
        if cached.get("by_variant"):
            print(f"Klaviyo BIS: using cached bis_history.json ({cached.get('total_365d', 0)} events in 365d)")
        else:
            print("Klaviyo BIS: KLAVIYO_API_KEY not set and no cache found; continuing with 0 alerts")
        return cached.get("by_variant", {})

    try:
        headers = {
            "Authorization": f"Klaviyo-API-Key {api_key}",
            "revision": "2024-10-15",
            "Accept": "application/json",
        }
        url = 'https://a.klaviyo.com/api/events/?filter=equals(metric_id,"W4DcFk")&page[size]=100'
        by_var = defaultdict(lambda: {"365d": 0, "all": 0})
        total_all = 0
        total_365 = 0
        pages = 0
        while url and pages < 25:
            req = urllib.request.Request(url, headers=headers)
            d = json.load(urllib.request.urlopen(req, timeout=25))
            for ev in d.get("data", []):
                attrs = ev.get("attributes") or {}
                ev_date = (attrs.get("datetime") or "")[:10]
                props = attrs.get("event_properties") or {}
                vid = str(props.get("VariantId") or "").strip()
                if not vid:
                    continue
                by_var[vid]["all"] += 1
                total_all += 1
                if ev_date >= since_365:
                    by_var[vid]["365d"] += 1
                    total_365 += 1
            url = (d.get("links") or {}).get("next")
            pages += 1

        payload = {
            "updated": dt.datetime.now(TZ).strftime("%Y-%m-%d %H:%M"),
            "since_365": since_365,
            "total_365d": total_365,
            "total_all": total_all,
            "by_variant": dict(by_var),
        }
        with open(cache_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=1)
        print(f"Klaviyo BIS: {total_365} alerts in 365d ({total_all} all-time) across {len(by_var)} variants")
        return payload["by_variant"]
    except Exception as e:
        print(f"Klaviyo BIS warning (falling back to cache): {e}", file=sys.stderr)
        return cached.get("by_variant", {})


def shopifyql_rows(gql, query_str):
    """Run a ShopifyQL query via Admin GraphQL and return its row dicts."""
    q = f"{{ shopifyqlQuery(query: {json.dumps(query_str)}) {{ parseErrors tableData {{ rows }} }} }}"
    res = (gql(q, {}) or {}).get("shopifyqlQuery") or {}
    errs = res.get("parseErrors") or []
    if errs:
        print(f"ShopifyQL parseErrors for [{query_str[:70]}...]: {errs}", file=sys.stderr)
    return ((res.get("tableData") or {}).get("rows")) or []


def build_stock_data(gql, cfg):
    """Compute live stock coverage, rolling 365d stockout losses, and 2-tier buying planner data."""
    params = (cfg or {}).get("params") or {}
    baseline_target_stock = float(params.get("stock_target_eur", 26000))
    lead_time_days = int(params.get("lead_time_days", 25))
    optimal_horizon_days = int(params.get("optimal_coverage_days", 90))

    today_d = dt.datetime.now(TZ).date()
    yest_d = today_d - dt.timedelta(days=1)
    since_365 = (yest_d - dt.timedelta(days=364)).isoformat()
    mid_d = yest_d - dt.timedelta(days=182)
    mid_next = (mid_d + dt.timedelta(days=1)).isoformat()
    d_30_start = (yest_d - dt.timedelta(days=29)).isoformat()
    yest_str = yest_d.isoformat()

    bis_map = fetch_bis_waitlist(since_365)

    # 1. Fetch all active products and variants via Admin GraphQL (read-only)
    q_prods = """query($c:String){
      products(first:100, after:$c, query:"status:active") {
        pageInfo { hasNextPage endCursor }
        nodes {
          id title handle vendor productType status createdAt publishedAt
          variants(first:100) {
            nodes {
              id title sku price compareAtPrice inventoryQuantity inventoryPolicy
              inventoryItem { tracked unitCost { amount } }
            }
          }
        }
      }
    }"""
    variants = {}
    active_products_count = 0
    cur = None
    while True:
        res = gql(q_prods, {"c": cur})["products"]
        for p in res["nodes"]:
            if p.get("status") != "ACTIVE":
                continue
            active_products_count += 1
            pid = p["id"].split("/")[-1]
            p_title = (p.get("title") or "").strip()
            p_type = (p.get("productType") or "").strip()
            vendor = (p.get("vendor") or "Sin marca").strip()
            created = (p.get("createdAt") or today_d.isoformat())[:10]
            handle = p.get("handle") or ""
            for v in (p.get("variants") or {}).get("nodes", []):
                vid = v["id"].split("/")[-1]
                vt = (v.get("title") or "").strip()
                full_t = p_title if (not vt or vt == "Default Title") else f"{p_title} — {vt}"
                uc_obj = (v.get("inventoryItem") or {}).get("unitCost")
                uc = float(uc_obj["amount"]) if uc_obj and uc_obj.get("amount") is not None else 0.0
                pr = float(v.get("price") or 0.0)
                qty = max(0, int(v.get("inventoryQuantity") or 0))
                bis_info = bis_map.get(vid) or {}
                variants[vid] = {
                    "vid": vid,
                    "pid": pid,
                    "handle": handle,
                    "title": full_t,
                    "vendor": vendor,
                    "ptype": p_type,
                    "sku": (v.get("sku") or "").strip(),
                    "created": created,
                    "qty": qty,
                    "uc": round(uc, 4),
                    "price": round(pr, 2),
                    "stock_cost": round(qty * uc, 2),
                    "stock_retail": round(qty * pr, 2),
                    "pack_size": infer_pack_size(full_t, p_type, uc),
                    "bis_365": int(bis_info.get("365d", 0)),
                    "bis_all": int(bis_info.get("all", 0)),
                    "inv_w": {},
                    "sales_m": {},
                    "u90": 0,
                    "u30": 0,
                    "rev90": 0.0,
                }
        if not res["pageInfo"]["hasNextPage"]:
            break
        cur = res["pageInfo"]["endCursor"]

    # 2. Fetch rolling 365d weekly inventory (2 x 26-week queries) & variant sales
    inv_h1 = shopifyql_rows(
        gql,
        f"FROM inventory SHOW starting_inventory_units, ending_inventory_units, inventory_units_sold "
        f"GROUP BY product_variant_id, week SINCE {since_365} UNTIL {mid_d.isoformat()} LIMIT 10000",
    )
    inv_h2 = shopifyql_rows(
        gql,
        f"FROM inventory SHOW starting_inventory_units, ending_inventory_units, inventory_units_sold "
        f"GROUP BY product_variant_id, week SINCE {mid_next} UNTIL today LIMIT 10000",
    )
    sal_m_rows = shopifyql_rows(
        gql,
        f"FROM sales SHOW net_items_sold, gross_sales, net_sales, total_sales, cost_of_goods_sold "
        f"GROUP BY product_variant_id, month SINCE {since_365} UNTIL today LIMIT 10000",
    )
    s90_rows = shopifyql_rows(
        gql,
        "FROM sales SHOW net_items_sold, total_sales, cost_of_goods_sold "
        "GROUP BY product_variant_id SINCE -90d UNTIL today LIMIT 5000",
    )
    s30_rows = shopifyql_rows(
        gql,
        "FROM sales SHOW net_items_sold, total_sales, cost_of_goods_sold "
        "GROUP BY product_variant_id SINCE -30d UNTIL today LIMIT 5000",
    )

    all_weeks_set = set()
    for r in (inv_h1 + inv_h2):
        vid = str(r.get("product_variant_id") or "")
        w = (r.get("week") or "")[:10]
        if not w:
            continue
        all_weeks_set.add(w)
        if vid in variants:
            variants[vid]["inv_w"][w] = {
                "start": int(float(r.get("starting_inventory_units") or 0)),
                "end": int(float(r.get("ending_inventory_units") or 0)),
                "sold": int(float(r.get("inventory_units_sold") or 0)),
            }

    for r in sal_m_rows:
        vid = str(r.get("product_variant_id") or "")
        m = (r.get("month") or "")[:7]
        if vid in variants and m:
            variants[vid]["sales_m"][m] = {
                "u": int(float(r.get("net_items_sold") or 0)),
                "tot": float(r.get("total_sales") or 0.0),
                "net": float(r.get("net_sales") or 0.0),
                "cogs": float(r.get("cost_of_goods_sold") or 0.0),
            }

    for r in s90_rows:
        vid = str(r.get("product_variant_id") or "")
        if vid in variants:
            variants[vid]["u90"] = max(0, int(float(r.get("net_items_sold") or 0)))
            variants[vid]["rev90"] = float(r.get("total_sales") or 0.0)

    for r in s30_rows:
        vid = str(r.get("product_variant_id") or "")
        if vid in variants:
            variants[vid]["u30"] = max(0, int(float(r.get("net_items_sold") or 0)))

    # 3. Effective store VAT ratio & trailing 30d COGS burn from P&L days
    gross_365 = sum(v.get("gross", 0.0) for d, v in days.items() if since_365 <= d <= yest_str)
    tax_365 = sum(v.get("tax", 0.0) for d, v in days.items() if since_365 <= d <= yest_str)
    eff_net_ratio = ((gross_365 - tax_365) / gross_365) if gross_365 > 0 else 0.835

    cogs_30d = sum(v.get("cogs", 0.0) for d, v in days.items() if d_30_start <= d <= yest_str)
    net_rev_30d = sum(v.get("gross", 0.0) - v.get("tax", 0.0) for d, v in days.items() if d_30_start <= d <= yest_str)

    all_weeks = sorted(all_weeks_set)
    recent_12_weeks = set(all_weeks[-12:]) if all_weeks else set()

    # Build 12-month axis for lost sales timeline
    months_axis = []
    m_cur = dt.date.fromisoformat(since_365).replace(day=1)
    m_end = yest_d.replace(day=1)
    while m_cur <= m_end:
        months_axis.append(m_cur.strftime("%Y-%m"))
        next_m = (m_cur.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
        m_cur = next_m

    lost_by_month = {m: {"net": 0.0, "gm": 0.0, "units": 0.0} for m in months_axis}
    buckets = defaultdict(lambda: {"count": 0, "units": 0, "cost": 0.0, "monthly_cogs_vel": 0.0})
    items_out = []

    for v in variants.values():
        age_days = max(1, (today_d - dt.date.fromisoformat(v["created"])).days)
        is_new_launch = age_days <= 45

        u365_m = sum(max(0, x["u"]) for x in v["sales_m"].values())
        u365_w = sum(max(0, x["sold"]) for x in v["inv_w"].values())
        u365 = max(u365_m, u365_w)
        rev365 = round(sum(max(0.0, x["tot"]) for x in v["sales_m"].values()), 2)

        inv_w = v["inv_w"]
        first_active_week = next(
            (w for w in all_weeks if inv_w.get(w, {}).get("start", 0) > 0 or inv_w.get(w, {}).get("end", 0) > 0 or inv_w.get(w, {}).get("sold", 0) > 0),
            v["created"],
        )

        full_in_weeks = []
        partial_oos_weeks = []
        full_oos_weeks = []
        for w in all_weeks:
            if w < first_active_week:
                continue
            iw = inv_w.get(w)
            if not iw:
                # If ShopifyQL returned no row for a week after first active, skip rather than inventing OOS
                continue
            st_u, en_u, so_u = iw["start"], iw["end"], iw["sold"]
            if st_u > 0 and en_u > 0:
                full_in_weeks.append(w)
            elif (st_u > 0 and en_u <= 0) or (st_u <= 0 and en_u > 0):
                partial_oos_weeks.append(w)
            elif st_u <= 0 and en_u <= 0 and so_u <= 0:
                full_oos_weeks.append(w)

        # Check continuous stock over recent 12 weeks
        recent_rows = [inv_w[w] for w in recent_12_weeks if w in inv_w]
        in_stock_last_90d = len(recent_rows) >= 8 and all(rw["end"] > 0 for rw in recent_rows)

        # Unconstrained in-stock daily velocity
        if u365 > 0:
            active_stock_equiv_weeks = max(1.0, len(full_in_weeks) + 0.5 * len(partial_oos_weeks))
            if len(full_in_weeks) >= 2:
                vel_full = sum(max(0, inv_w[w]["sold"]) for w in full_in_weeks) / (len(full_in_weeks) * 7.0)
                vel_active = u365 / (active_stock_equiv_weeks * 7.0)
                instock_daily_vel = max(vel_full, vel_active)
            elif len(full_in_weeks) + len(partial_oos_weeks) > 0:
                instock_daily_vel = u365 / (active_stock_equiv_weeks * 7.0)
            else:
                instock_daily_vel = u365 / min(365.0, max(14.0, float(age_days)))
        else:
            instock_daily_vel = 0.0

        # Current daily demand velocity
        r30 = v["u30"] / 30.0
        r90 = v["u90"] / 90.0
        qty = v["qty"]
        bis_365 = v["bis_365"]
        if qty == 0:
            if u365 > 0:
                daily_vel = max(r30, r90, instock_daily_vel)
            elif bis_365 > 0:
                daily_vel = min(0.15, bis_365 / 120.0)
            else:
                daily_vel = 0.0
        elif v["u90"] == 0 and in_stock_last_90d and u365 > 0:
            daily_vel = 0.30 * instock_daily_vel
        elif u365 > 0:
            daily_vel = max(0.50 * r90 + 0.50 * instock_daily_vel, 0.55 * r30 + 0.45 * r90)
        else:
            daily_vel = 0.0

        cov_days = round(qty / daily_vel, 1) if daily_vel > 0 else (9999.0 if qty > 0 else 0.0)

        # Coverage status bucket
        if qty == 0 and (u365 > 0 or bis_365 > 0):
            status = "oos_demand"
        elif qty == 0:
            status = "oos_idle"
        elif u365 == 0 and daily_vel == 0:
            status = "new_launch" if is_new_launch else "no_sales"
        elif cov_days < 30:
            status = "critical"
        elif cov_days < 60:
            status = "soon"
        elif cov_days <= 180:
            status = "healthy"
        else:
            status = "overstock"

        buckets[status]["count"] += 1
        buckets[status]["units"] += qty
        buckets[status]["cost"] += v["stock_cost"]
        buckets[status]["monthly_cogs_vel"] += daily_vel * 30.0 * v["uc"]

        # Rolling 365d stockout loss estimation
        oos_weeks = round(len(full_oos_weeks) + 0.5 * len(partial_oos_weeks), 1)
        lost_units = 0.0
        lost_net_eur = 0.0
        lost_gross_eur = 0.0
        lost_margin_eur = 0.0
        unit_net_price = v["price"] * eff_net_ratio
        unit_gm = max(0.0, unit_net_price - v["uc"])

        has_oos_period = (len(full_oos_weeks) + len(partial_oos_weeks)) > 0
        if (u365 >= 2 or bis_365 >= 2) and (has_oos_period or (qty == 0 and bis_365 >= 2)):
            weekly_rate = instock_daily_vel * 7.0
            raw_lost_by_m = defaultdict(float)
            if weekly_rate > 0 and has_oos_period:
                for w in full_oos_weeks:
                    lost_units += weekly_rate
                    raw_lost_by_m[w[:7]] += weekly_rate
                for w in partial_oos_weeks:
                    wl = max(0.0, weekly_rate - max(0, inv_w[w]["sold"]))
                    if wl > 0:
                        lost_units += wl
                        raw_lost_by_m[w[:7]] += wl

            # Waitlist floor: 40% of explicit Klaviyo Back-in-Stock signups represent missed unit sales
            floor_u = 0.4 * bis_365 if bis_365 >= 2 else 0.0
            if floor_u > lost_units:
                extra = floor_u - lost_units
                lost_units = floor_u
                target_m = months_axis[-1]
                raw_lost_by_m[target_m] += extra

            # Statistical outlier cap: prevent tiny-sample items from distorting annual totals
            cap_u = max(u365 * 2.5, bis_365 * 1.0)
            if cap_u > 0 and lost_units > cap_u:
                scale = cap_u / lost_units
                lost_units = cap_u
                for mk in list(raw_lost_by_m.keys()):
                    raw_lost_by_m[mk] *= scale

            if lost_units >= 0.5:
                lost_units = round(lost_units, 1)
                lost_gross_eur = round(lost_units * v["price"], 2)
                lost_net_eur = round(lost_gross_eur * eff_net_ratio, 2)
                lost_margin_eur = round(lost_units * unit_gm, 2)
                for mk, lu_m in raw_lost_by_m.items():
                    if mk in lost_by_month and lu_m > 0:
                        lost_by_month[mk]["units"] += lu_m
                        lost_by_month[mk]["net"] += lu_m * unit_net_price
                        lost_by_month[mk]["gm"] += lu_m * unit_gm

        # Budget-constrained buying priority score
        uc = v["uc"]
        gm_roi = max(0.1, (unit_net_price - uc) / uc) if uc > 0 else 1.0
        if qty == 0:
            urg = 3.5 + (0.5 if (v["u90"] > 0 or bis_365 >= 3) else 0.0)
        elif cov_days < lead_time_days:
            urg = 2.8
        elif cov_days < 45:
            urg = 1.9
        elif cov_days < 60:
            urg = 1.3
        elif cov_days < 90:
            urg = 0.8
        else:
            urg = 0.2
        pscore = round(urg * gm_roi * (1.0 + math.log1p(daily_vel * 30.0 * v["price"])), 3) if daily_vel > 0 else 0.0

        # Active restock eligibility flag (used by Optimal 90d & planner)
        active_restock = bool(daily_vel > 0 and cov_days < 75 and (v["u90"] > 0 or v["u30"] > 0 or bis_365 >= 2 or qty == 0))

        items_out.append({
            "vid": v["vid"],
            "h": v["handle"],
            "t": v["title"],
            "vn": v["vendor"],
            "sku": v["sku"],
            "cr": v["created"],
            "age": age_days,
            "new": 1 if is_new_launch else 0,
            "q": qty,
            "uc": round(uc, 2),
            "pr": v["price"],
            "sc": v["stock_cost"],
            "sr": v["stock_retail"],
            "ps": v["pack_size"],
            "u30": v["u30"],
            "u90": v["u90"],
            "u365": u365,
            "r365": rev365,
            "iv": round(instock_daily_vel, 4),
            "dv": round(daily_vel, 4),
            "cd": cov_days,
            "st": status,
            "bis": bis_365,
            "bisa": v["bis_all"],
            "ow": oos_weeks,
            "lu": lost_units,
            "lg": lost_gross_eur,
            "ln": lost_net_eur,
            "lm": lost_margin_eur,
            "psc": pscore,
            "ar": 1 if active_restock else 0,
        })

    # 4. Pre-compute Executive Summary & 2-Tier Buying Scenarios
    current_stock_cost = round(sum(x["sc"] for x in items_out), 2)
    current_stock_retail = round(sum(x["sr"] for x in items_out), 2)
    total_units = sum(x["q"] for x in items_out)
    projected_30d_no_buy = round(current_stock_cost - cogs_30d, 2)
    baseline_buy_budget = round(max(0.0, baseline_target_stock - projected_30d_no_buy), 2)

    # Optimal short-term buy: 90d coverage (65d demand + 25d lead time), pack-rounded, active restock SKUs
    opt_skus = []
    optimal_buy_cost = 0.0
    optimal_buy_units = 0
    optimal_rev_unlock = 0.0
    optimal_gm_unlock = 0.0
    for x in items_out:
        if x["ar"] and x["dv"] > 0 and x["uc"] > 0:
            need_raw = max(0, math.ceil(x["dv"] * optimal_horizon_days - x["q"]))
            if need_raw > 0:
                ps = max(1, x["ps"])
                need_pack = math.ceil(need_raw / ps) * ps
                cost_add = need_pack * x["uc"]
                optimal_buy_cost += cost_add
                optimal_buy_units += need_pack
                net_p = x["pr"] * eff_net_ratio
                optimal_rev_unlock += need_pack * net_p
                optimal_gm_unlock += need_pack * max(0.0, net_p - x["uc"])
                opt_skus.append((x, need_pack, cost_add, net_p))

    optimal_buy_cost = round(optimal_buy_cost, 2)
    optimal_rev_unlock = round(optimal_rev_unlock, 2)
    optimal_gm_unlock = round(optimal_gm_unlock, 2)
    recommended_short_term_stock = float(round((projected_30d_no_buy + optimal_buy_cost) / 100.0) * 100)

    # Baseline priority allocation simulation (exact same logic used by the browser planner)
    opt_skus_sorted = sorted(opt_skus, key=lambda item: -item[0]["psc"])
    spent_base = 0.0
    baseline_covered = 0
    baseline_deferred = 0
    baseline_rev_unlock = 0.0
    baseline_gm_unlock = 0.0
    for x, qty_buy, cost_add, net_p in opt_skus_sorted:
        if spent_base + cost_add <= baseline_buy_budget + 1e-6:
            spent_base += cost_add
            baseline_covered += 1
            baseline_rev_unlock += qty_buy * net_p
            baseline_gm_unlock += qty_buy * max(0.0, net_p - x["uc"])
        else:
            baseline_deferred += 1

    # Self-funded structural rotation (excess >120d on overstock + >45d no-sales)
    excess_overstock_cost = 0.0
    for x in items_out:
        if x["st"] == "overstock":
            excess_u = max(0.0, x["q"] - x["dv"] * 120.0)
            excess_overstock_cost += excess_u * x["uc"]
        elif x["st"] == "no_sales":
            excess_overstock_cost += x["sc"]
    excess_overstock_cost = round(excess_overstock_cost, 2)
    liquidatable_30pct_cost = round(0.30 * excess_overstock_cost, 2)
    liquidatable_cash_net = round(liquidatable_30pct_cost * 1.75, 2)
    structural_steady_stock = float(round((recommended_short_term_stock - liquidatable_30pct_cost) / 100.0) * 100)

    # Round lost_by_month & buckets
    lost_m_clean = {
        m: {"net": round(v["net"], 2), "gm": round(v["gm"], 2), "units": round(v["units"], 1)}
        for m, v in lost_by_month.items()
    }
    buckets_clean = {
        k: {
            "count": v["count"],
            "units": v["units"],
            "cost": round(v["cost"], 2),
            "monthly_cogs_vel": round(v["monthly_cogs_vel"], 2),
        }
        for k, v in buckets.items()
    }

    impacted_items = [x for x in items_out if x["lu"] > 0]
    summary = {
        "as_of": dt.datetime.now(TZ).strftime("%Y-%m-%d %H:%M"),
        "window_start": since_365,
        "window_end": yest_str,
        "active_products": active_products_count,
        "active_variants": len(items_out),
        "total_units": total_units,
        "current_stock_cost": current_stock_cost,
        "current_stock_retail": current_stock_retail,
        "cogs_30d": round(cogs_30d, 2),
        "net_rev_30d": round(net_rev_30d, 2),
        "eff_net_ratio": round(eff_net_ratio, 4),
        "projected_30d_no_buy": projected_30d_no_buy,
        "baseline_target_stock": baseline_target_stock,
        "baseline_buy_budget": baseline_buy_budget,
        "lead_time_days": lead_time_days,
        "optimal_horizon_days": optimal_horizon_days,
        "optimal_buy_cost": optimal_buy_cost,
        "optimal_buy_skus": len(opt_skus),
        "optimal_buy_units": optimal_buy_units,
        "optimal_rev_unlock": optimal_rev_unlock,
        "optimal_gm_unlock": optimal_gm_unlock,
        "recommended_short_term_stock": recommended_short_term_stock,
        "baseline_covered_skus": baseline_covered,
        "baseline_deferred_skus": baseline_deferred,
        "baseline_allocated_cost": round(spent_base, 2),
        "baseline_rev_unlock": round(baseline_rev_unlock, 2),
        "baseline_gm_unlock": round(baseline_gm_unlock, 2),
        "excess_overstock_cost": excess_overstock_cost,
        "liquidatable_30pct_cost": liquidatable_30pct_cost,
        "liquidatable_cash_net": liquidatable_cash_net,
        "structural_steady_stock": structural_steady_stock,
        "buckets": buckets_clean,
        "lost_365": {
            "impacted_skus": len(impacted_items),
            "lost_units": round(sum(x["lu"] for x in impacted_items), 1),
            "lost_gross_eur": round(sum(x["lg"] for x in impacted_items), 2),
            "lost_net_eur": round(sum(x["ln"] for x in impacted_items), 2),
            "lost_margin_eur": round(sum(x["lm"] for x in impacted_items), 2),
            "bis_365_total": sum(x["bis"] for x in items_out),
            "by_month": lost_m_clean,
        },
    }
    print(
        f"Stock Intelligence: {len(items_out)} variants, stock={current_stock_cost:,.2f}€, "
        f"30d COGS={cogs_30d:,.2f}€, proj={projected_30d_no_buy:,.2f}€, "
        f"lost_365_net={summary['lost_365']['lost_net_eur']:,.2f}€, "
        f"optimal_buy={optimal_buy_cost:,.2f}€ -> target {recommended_short_term_stock:,.0f}€"
    )
    return {"summary": summary, "items": items_out}


# ---------------------------------------------------------------- Shopify
def shopify(cfg):
    global stock_out
    store = ENV["SHOPIFY_STORE"]
    tok = http_json(
        f"https://{store}/admin/oauth/access_token",
        urllib.parse.urlencode({
            "grant_type": "client_credentials",
            "client_id": ENV["SHOPIFY_CLIENT_ID"],
            "client_secret": ENV["SHOPIFY_CLIENT_SECRET"]}).encode())["access_token"]

    def gql(q, v):
        for attempt in range(8):
            d = http_json(f"https://{store}/admin/api/2025-10/graphql.json",
                          json.dumps({"query": q, "variables": v}).encode(),
                          {"X-Shopify-Access-Token": tok, "Content-Type": "application/json"})
            if "errors" in d:
                err_str = json.dumps(d["errors"])
                if "THROTTLED" in err_str or "Rate limited" in err_str:
                    wait_sec = 10.0
                    try:
                        ext = d["errors"][0].get("extensions", {})
                        reset_str = ext.get("cost", {}).get("windowResetAt")
                        if reset_str:
                            reset_dt = dt.datetime.fromisoformat(reset_str.replace("Z", "+00:00"))
                            now_utc = dt.datetime.now(dt.timezone.utc)
                            wait_sec = max(2.0, (reset_dt - now_utc).total_seconds() + 1.5)
                    except Exception:
                        pass
                    print(f"Shopify throttled, waiting {wait_sec:.1f}s before retry (attempt {attempt+1})...")
                    time.sleep(wait_sec)
                    continue
                raise RuntimeError(d["errors"])
            return d["data"]
        raise RuntimeError("Shopify rate limit exceeded after retries")

    q = """query($c:String,$f:String){orders(first:50,after:$c,query:$f){
      pageInfo{hasNextPage endCursor}
      nodes{id createdAt email customerJourneySummary{customerOrderIndex}
        shippingAddress{countryCodeV2}
        currentTotalPriceSet{shopMoney{amount}} currentTotalTaxSet{shopMoney{amount}}
        totalShippingPriceSet{shopMoney{amount}} totalDiscountsSet{shopMoney{amount}}
        totalRefundedSet{shopMoney{amount}} paymentGatewayNames
        lineItems(first:100){nodes{title quantity currentQuantity discountedTotalSet{shopMoney{amount}} variant{inventoryItem{unitCost{amount}}}}}}}}"""
    hist_path = os.path.join(ROOT, "orders_history.json")
    hist = {o["id"]: o for o in json.load(open(hist_path))} if os.path.exists(hist_path) else {}
    cur, fetched = None, 0
    while True:
        d = gql(q, {"c": cur, "f": f"created_at:>={START}"})["orders"]
        for o in d["nodes"]:
            m = lambda k: float(o[k]["shopMoney"]["amount"])
            items, ocogs = [], 0.0
            for li in o["lineItems"]["nodes"]:
                uc = ((li["variant"] or {}).get("inventoryItem") or {}).get("unitCost")
                cost = li["currentQuantity"] * float(uc["amount"]) if uc else 0
                ocogs += cost
                rev = float(li["discountedTotalSet"]["shopMoney"]["amount"]) * li["currentQuantity"] / (li["quantity"] or 1)
                items.append([li["title"], li["currentQuantity"], round(rev, 2), round(cost, 2)])
            email = (o.get("email") or "").strip().lower()
            gw = ",".join(o["paymentGatewayNames"]).lower()
            hist[o["id"]] = {
                "id": o["id"], "created": o["createdAt"], "d": local_date(o["createdAt"]),
                "cancelled": bool(o.get("cancelledAt")),
                "c": (o.get("shippingAddress") or {}).get("countryCodeV2") or "??",
                "g": round(m("currentTotalPriceSet"), 2), "tax": round(m("currentTotalTaxSet"), 2),
                "s": round(m("totalShippingPriceSet"), 2), "disc": round(m("totalDiscountsSet"), 2),
                "ref": round(m("totalRefundedSet"), 2), "k": round(ocogs, 2),
                "pp": "paypal" in gw,
                "u": hashlib.sha1(email.encode()).hexdigest()[:8] if email else None,
                "idx": (o.get("customerJourneySummary") or {}).get("customerOrderIndex") or 1,
                "i": items}
            fetched += 1
        if not d["pageInfo"]["hasNextPage"]:
            break
        cur = d["pageInfo"]["endCursor"]
    allo = sorted(hist.values(), key=lambda x: x["created"])
    json.dump(allo, open(hist_path, "w"))
    seen = set()
    vat_by_country = (cfg.get("params") or {}).get("vat_by_country", {})
    for o in allo:
        if o["d"] < START:
            continue
        if o.get("cancelled"):
            continue
        rep = 1 if (o["u"] and o["u"] in seen) or o["idx"] >= 2 else 0
        if o["u"]:
            seen.add(o["u"])
        cc = o.get("c") or "??"
        vat_rate = vat_by_country.get(cc, vat_by_country.get("??", 0))
        order_tax = round(o["g"] * vat_rate / (100 + vat_rate), 4) if vat_rate else 0.0
        day = days[o["d"]]
        day["orders"] += 1
        day["gross"] += o["g"]; day["tax"] += order_tax; day["shipping_charged"] += o["s"]
        day["discounts"] += o["disc"]; day["refunds"] += o["ref"]; day["cogs"] += o["k"]
        day["repeat_orders"] += rep
        key = "paypal" if o["pp"] else "shopify_payments"
        day[f"{key}_amount"] += o["g"]; day[f"{key}_orders"] += 1
        orders_out.append({"d": o["d"], "c": o["c"], "g": o["g"], "s": o["s"], "k": o["k"], "u": o["u"], "r": rep, "i": o["i"]})
    print(f"Shopify: {fetched} fetched, {len(orders_out)} in history, {sum(o['r'] for o in orders_out)} from returning customers")

    # Single ShopifyQL query for all daily sales (frees rate-limit budget for stock queries)
    sql_rows = 0
    def apply_sales_rows(rows_list):
        cnt = 0
        for r in rows_list:
            d_str = r["day"]
            if d_str < START:
                continue
            tot_s = float(r["total_sales"])
            ord_c = float(r["orders"])
            ship_c = float(r["shipping_charges"])
            disc_c = abs(float(r["discounts"]))
            ret_c = abs(float(r["returns"]))
            cogs_c = float(r.get("cost_of_goods_sold", 0) or 0)
            day = days[d_str]
            if tot_s or ord_c or ship_c or ret_c or cogs_c or d_str in days:
                day["orders"] = ord_c
                day["gross"] = tot_s
                day["shipping_charged"] = ship_c
                day["discounts"] = disc_c
                day["refunds"] = ret_c
                day["cogs"] = cogs_c
                cnt += 1
        return cnt

    all_rows = shopifyql_rows(
        gql,
        f"FROM sales SHOW orders, gross_sales, discounts, returns, net_sales, shipping_charges, taxes, total_sales, cost_of_goods_sold "
        f"TIMESERIES day SINCE {START} UNTIL today LIMIT 5000",
    )
    if len(all_rows) < 4900 and all_rows:
        sql_rows = apply_sales_rows(all_rows)
    else:
        for yr in range(2022, dt.date.today().year + 1):
            end = "today" if yr == dt.date.today().year else f"{yr}-12-31"
            yr_rows = shopifyql_rows(
                gql,
                f"FROM sales SHOW orders, gross_sales, discounts, returns, net_sales, shipping_charges, taxes, total_sales, cost_of_goods_sold "
                f"TIMESERIES day SINCE {yr}-01-01 UNTIL {end}",
            )
            sql_rows += apply_sales_rows(yr_rows)
    print(f"ShopifyQL: {sql_rows} daily sales rows synced")

    # Shopify Payments real fees (balance transactions, newest first)
    bq = """query($c:String){shopifyPaymentsAccount{balanceTransactions(first:100,after:$c,reverse:true){
      pageInfo{hasNextPage endCursor} nodes{type fee{amount} transactionDate}}}}"""
    cur, nf, done = None, 0, False
    while not done:
        d = gql(bq, {"c": cur})["shopifyPaymentsAccount"]["balanceTransactions"]
        for t in d["nodes"]:
            day = local_date(t["transactionDate"])
            if day < START:
                done = True
                break
            fee = float(t["fee"]["amount"])
            if fee:
                days[day]["sp_fees"] += fee
                nf += 1
        if not d["pageInfo"]["hasNextPage"]:
            break
        cur = d["pageInfo"]["endCursor"]
    print(f"Shopify Payments: {nf} fee lines")

    # Build Stock Intelligence snapshot (non-fatal if transient error)
    try:
        stock_out = build_stock_data(gql, cfg)
    except Exception as e:
        print(f"WARNING stock_intelligence failed: {e}", file=sys.stderr)
        stock_out = {}


# ----------------------------------------------------------------- PayPal
def paypal():
    cid, sec = ENV["PAYPAL_CLIENT_ID"], ENV["PAYPAL_CLIENT_SECRET"]
    tok = http_json("https://api-m.paypal.com/v1/oauth2/token", b"grant_type=client_credentials", auth=f"{cid}:{sec}")["access_token"]
    start = max(dt.datetime.fromisoformat(START).replace(tzinfo=dt.timezone.utc),
                dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1090))
    end, n = dt.datetime.now(dt.timezone.utc), 0
    fmt = lambda d: d.strftime("%Y-%m-%dT%H:%M:%S-0000")
    while start < end:
        stop = min(start + dt.timedelta(days=30), end)
        page = 1
        while True:
            qs = urllib.parse.urlencode({"start_date": fmt(start), "end_date": fmt(stop),
                                         "fields": "transaction_info", "page_size": 500, "page": page})
            d = http_json("https://api-m.paypal.com/v1/reporting/transactions?" + qs, headers={"Authorization": "Bearer " + tok})
            for t in d.get("transaction_details", []):
                i = t["transaction_info"]
                fee = i.get("fee_amount")
                if fee:
                    days[local_date(i["transaction_initiation_date"])]["paypal_fees"] += abs(float(fee["value"]))
                    n += 1
            if page >= d.get("total_pages", 1):
                break
            page += 1
        start = stop
    print(f"PayPal: {n} fee lines")


# ------------------------------------------------------------------- Meta
meta_campaigns_out = []
google_campaigns_out = []


def meta():
    since = max(START, (dt.date.today() - dt.timedelta(days=1090)).isoformat())
    rng = json.dumps({"since": since, "until": dt.date.today().isoformat()})
    qs = urllib.parse.urlencode({"fields": "spend,impressions,clicks,actions,action_values", "time_increment": 1, "time_range": rng,
                                 "limit": 500, "access_token": ENV["META_ACCESS_TOKEN"]})
    url = f"https://graph.facebook.com/v21.0/{ENV['META_AD_ACCOUNT_ID']}/insights?" + qs
    rows = []
    while url:
        d = http_json(url)
        rows += d["data"]
        url = d.get("paging", {}).get("next")
    for r in rows:
        day = days[r["date_start"]]
        day["meta_spend"] += float(r["spend"])
        day["meta_clicks"] += float(r["clicks"])
        day["meta_impr"] += float(r["impressions"])
        for ac in r.get("actions", []):
            at = ac["action_type"]
            if at == "omni_view_content":
                day["meta_vc"] += float(ac["value"])
            elif at == "omni_add_to_cart":
                day["meta_atc"] += float(ac["value"])
            elif at == "omni_initiated_checkout":
                day["meta_ic"] += float(ac["value"])
            elif at == "omni_purchase":
                day["meta_conv"] += float(ac["value"])
        for av in r.get("action_values", []):
            if av["action_type"] == "omni_purchase":
                day["meta_value"] += float(av["value"])
    try:
        qs_c = urllib.parse.urlencode({"fields": "campaign_name,spend,impressions,clicks,actions,action_values",
                                       "level": "campaign", "time_increment": 1, "time_range": rng,
                                       "limit": 500, "access_token": ENV["META_ACCESS_TOKEN"]})
        url_c = f"https://graph.facebook.com/v21.0/{ENV['META_AD_ACCOUNT_ID']}/insights?" + qs_c
        while url_c:
            dc = http_json(url_c)
            for r in dc.get("data", []):
                act = {a["action_type"]: float(a["value"]) for a in r.get("actions", [])}
                av = {a["action_type"]: float(a["value"]) for a in r.get("action_values", [])}
                meta_campaigns_out.append({
                    "d": r["date_start"],
                    "n": r.get("campaign_name", ""),
                    "sp": round(float(r.get("spend", 0)), 2),
                    "cl": int(float(r.get("clicks", 0))),
                    "vc": int(act.get("omni_view_content", 0)),
                    "atc": int(act.get("omni_add_to_cart", 0)),
                    "ic": int(act.get("omni_initiated_checkout", 0)),
                    "cv": int(act.get("omni_purchase", 0)),
                    "val": round(av.get("omni_purchase", 0.0), 2),
                })
            url_c = dc.get("paging", {}).get("next")
    except Exception as e:
        print(f"Meta campaign-level warning: {e}", file=sys.stderr)
    print(f"Meta: {len(rows)} days, {len(meta_campaigns_out)} campaign-day rows")


# ----------------------------------------------------------------- Google
def google():
    raw = urllib.request.urlopen(ENV["GOOGLE_ADS_SHEET_CSV"], timeout=60).read().decode()
    n = 0
    for r in csv.DictReader(io.StringIO(raw)):
        if r["date"] < START:
            continue
        day = days[r["date"]]
        day["google_spend"] += float(r["cost"])
        day["google_clicks"] += float(r["clicks"])
        day["google_conv"] += float(r["conversions"])
        day["google_value"] += float(r["conversions_value"])
        day["google_impr"] += float(r["impressions"])
        google_campaigns_out.append({
            "d": r["date"],
            "n": r.get("campaign", ""),
            "sp": round(float(r["cost"]), 2),
            "cl": int(float(r["clicks"])),
            "cv": round(float(r["conversions"]), 2),
            "val": round(float(r["conversions_value"]), 2),
        })
        n += 1
    print(f"Google: {n} rows")


def main():
    global stock_out
    cfg_path = os.path.join(ROOT, "config.json")
    cfg = json.load(open(cfg_path)) if os.path.exists(cfg_path) else {"params": {}, "expenses": []}

    prev_meta = {}
    prev_data = {}
    dp = os.path.join(ROOT, "data.json")
    if os.path.exists(dp):
        try:
            prev_data = json.load(open(dp))
            for d, row in prev_data.get("days", {}).items():
                prev_meta[d] = {
                    "meta_spend": row.get("meta_spend", 0),
                    "meta_clicks": row.get("meta_clicks", 0),
                    "meta_impr": row.get("meta_impr", 0),
                    "meta_value": row.get("meta_value", 0),
                }
        except Exception:
            pass

    for fn in (lambda: shopify(cfg), paypal, meta, google):
        try:
            fn()
        except Exception as e:
            fn_name = getattr(fn, "__name__", "step")
            print(f"WARNING {fn_name} failed: {e}", file=sys.stderr)
            if fn is meta and prev_meta:
                print("Restoring cached Meta numbers from previous run")
                for d, m_dict in prev_meta.items():
                    for mk, mv in m_dict.items():
                        if mv:
                            days[d][mk] = mv

    if not stock_out and prev_data.get("stock"):
        print("Restoring cached stock snapshot from previous data.json")
        stock_out = prev_data["stock"]

    payload = {
        "generated": dt.datetime.now(TZ).strftime("%Y-%m-%d %H:%M"),
        "start": START,
        "orders": orders_out,
        "days": {k: {m: round(v, 4) for m, v in d.items()} for k, d in sorted(days.items())},
        "meta_campaigns": meta_campaigns_out or prev_data.get("meta_campaigns", []),
        "google_campaigns": google_campaigns_out or prev_data.get("google_campaigns", []),
        "stock": stock_out,
        "config": cfg,
    }
    json.dump(payload, open(os.path.join(ROOT, "data.json"), "w"), indent=1)
    html = open(os.path.join(ROOT, "template.html")).read().replace("__DATA__", json.dumps(payload))
    os.makedirs(os.path.join(ROOT, "public"), exist_ok=True)
    open(os.path.join(ROOT, "public", "index.html"), "w").write(html)
    open(os.path.join(ROOT, "index.html"), "w").write(html)
    print("OK -> dashboard/index.html & public/index.html")
    # Auto-push to GitHub if remote exists (generated files: our fresh build always wins)
    if os.environ.get("NO_GIT_PUSH") != "1":
        try:
            import subprocess
            sh = lambda *c: subprocess.run(c, cwd=ROOT, capture_output=True)
            sh("git", "fetch", "origin", "main")
            sh("git", "reset", "--soft", "origin/main")
            sh("git", "add", "-A")
            sh("git", "commit", "-m", f"Auto-update {dt.datetime.now(TZ).strftime('%Y-%m-%d %H:%M')}")
            p_res = sh("git", "push", "origin", "main")
            if p_res.returncode == 0:
                print("Synced and pushed to GitHub Pages successfully")
            else:
                print(f"Git push warning: {p_res.stderr.decode()[:200]}")
        except Exception as e:
            print(f"Git auto-sync skipped: {e}")


if __name__ == "__main__":
    main()
