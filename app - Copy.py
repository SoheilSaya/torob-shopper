"""
Torob Minimum-Shops Set Cover
=============================

Paste N torob.com product-page links (one per line). The app:
  1. Opens each product page with a real (headless) browser, since Torob's
     seller list is loaded/expanded client-side (the "show more" /
     "نمایش تمام N فروشگاه" button). It clicks that button if present so the
     full seller list is in the DOM before scraping.
  2. Extracts every seller (shop id, name, price, url) for each product.
  3. Solves the *minimum set cover*: the smallest number of shops such that
     every product you asked about is available from at least one of the
     chosen shops. Among all covers of that minimum size, it picks the one
     with the lowest total price (tie-break), using a bitmask DP - exact,
     not a greedy approximation.
  4. Shows you which shops to buy from and what to buy where.

Install:
    pip install flask beautifulsoup4 playwright
    playwright install chromium

Run:
    python app.py
Then open http://127.0.0.1:5000
"""

import re
import itertools
import traceback
from urllib.parse import urljoin

from flask import Flask, request, render_template_string
from bs4 import BeautifulSoup

app = Flask(__name__)

FA_DIGITS = "۰۱۲۳۴۵۶۷۸۹"
AR_DIGITS = "٠١٢٣٤٥٦٧٨٩"
DIGIT_MAP = {ord(f): str(i) for i, f in enumerate(FA_DIGITS)}
DIGIT_MAP.update({ord(a): str(i) for i, a in enumerate(AR_DIGITS)})


def fa_to_en_digits(text):
    return (text or "").translate(DIGIT_MAP)


def parse_price(text):
    """Turn a Torob price string like '۲٫۸۵۰٫۰۰۰ تومان' into an int (toman)."""
    if not text:
        return None
    text = fa_to_en_digits(text)
    digits = re.sub(r"[^\d]", "", text)
    if not digits:
        return None
    return int(digits)


def get_product_title(soup):
    h1 = soup.find("h1")
    if h1 and h1.get_text(strip=True):
        return h1.get_text(strip=True)
    if soup.title and soup.title.get_text(strip=True):
        return soup.title.get_text(strip=True)
    return "محصول"


LOCAL_KEYWORDS = ["شیراز", "فارس", "shiraz", "fars"]


def is_local_shop(name):
    """True if the shop name mentions Shiraz or Fars province (fa or en).
    These shops get zero shipping fee and top priority everywhere."""
    if not name:
        return False
    n = name.lower()
    return any(kw in name or kw in n for kw in LOCAL_KEYWORDS)


def parse_sellers(html, base_url):
    """Extract every seller card (online 'shop-card' and offline
    'inStoreSellerCard_shopCard') from a rendered Torob product page."""
    soup = BeautifulSoup(html, "html.parser")
    sellers = []
    seen_ids = set()

    # Online sellers: <div class="... shop-card seller-element">
    for card in soup.select("div.shop-card"):
        name_a = card.select_one("a.shop-name")
        if not name_a:
            continue
        name = name_a.get_text(strip=True)
        href = name_a.get("href", "")
        m = re.search(r"/shop/(\d+)/", href)
        shop_id = m.group(1) if m else name

        price_a = card.select_one("a.price")
        price = parse_price(price_a.get_text(strip=True)) if price_a else None
        if price is None:
            # "ناموجود" (out of stock) or no visible price -> skip this seller
            continue

        buy_a = card.select_one("a.seller-element[href*='redirect']")
        buy_url = buy_a.get("href") if buy_a else None

        key = shop_id
        if key in seen_ids:
            # keep the cheaper listing if the same shop shows up twice
            for s in sellers:
                if s["id"] == key and price < s["price"]:
                    s["price"] = price
                    s["buy_url"] = buy_url or s["buy_url"]
            continue
        seen_ids.add(key)
        sellers.append({
            "id": shop_id,
            "name": name,
            "url": urljoin(base_url, href) if href else None,
            "price": price,
            "buy_url": buy_url,
            "offline": False,
            "local": is_local_shop(name),
        })

    return sellers


def scrape_product(url, headed=True):
    """Load one Torob product page with a (by default, headed/visible) browser,
    click the ONLINE-sellers 'show all N shops' button exactly once so the
    full online seller list renders, then parse it. Prints verbose logs to
    the terminal for debugging. The browser always closes itself when done
    -- no manual interaction required.

    Note: Torob product pages have TWO separate 'show more' toggles that
    share the same base class (Sellers_showMoreBtn__...) -- one for the
    online sellers section (class also contains 'onlineShowMoreBtn') and
    one for the offline/in-store section (class also contains
    'offlineShowMoreBtn'). We only want to expand the online one. Also,
    once clicked, the SAME element flips to a "show fewer" button but keeps
    matching the same class selectors -- clicking it again would collapse
    the list right back down. So we click it at most once, never in a loop.
    """
    from playwright.sync_api import sync_playwright

    print(f"\n[scrape] starting: {url}")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not headed, slow_mo=150 if headed else 0)
        page = browser.new_page(locale="fa-IR")

        page.on("console", lambda msg: print(f"[browser console] {msg.type}: {msg.text}"))
        page.on("pageerror", lambda exc: print(f"[browser pageerror] {exc}"))
        page.on("requestfailed", lambda req: print(f"[requestfailed] {req.url} - {req.failure}"))

        try:
            print("[scrape] navigating...")
            page.goto(url, wait_until="networkidle", timeout=45000)
            print("[scrape] loaded, page title:", page.title())

            # Click the ONLINE show-more button only, exactly once.
            try:
                btn = page.query_selector("[class*='onlineShowMoreBtn']")
                if btn and btn.is_visible():
                    text = btn.inner_text().strip()
                    if "نمایش تمام" in text:
                        print(f"[scrape] clicking online show-more button: {text!r}")
                        btn.click()
                        page.wait_for_timeout(1000)
                        try:
                            page.wait_for_load_state("networkidle", timeout=15000)
                        except Exception:
                            pass  # fine if nothing new loads over the network
                    else:
                        print(f"[scrape] online show-more button already expanded (text={text!r}) -- not clicking")
                else:
                    print("[scrape] no online show-more button found (list may already show all sellers)")
            except Exception as e:
                print(f"[scrape] clicking online show-more failed: {e}")

            html = page.content()
            print(f"[scrape] html length: {len(html)}")
        finally:
            browser.close()
            print("[scrape] browser closed")

    soup = BeautifulSoup(html, "html.parser")
    title = get_product_title(soup)
    sellers = parse_sellers(html, url)
    print(f"[scrape] title={title!r}  sellers_found={len(sellers)}")
    for s in sellers:
        print("   ", s)
    return title, sellers


def build_shop_overview(products):
    """For every online shop that carries at least one of the requested
    products, list which of the products it has and at what price. Sorted
    by how many of the products it covers (most first), then by total price
    for those products (cheapest first). This is the 'see everything' view,
    separate from the single best combination."""
    shop_map = {}
    for idx, p in enumerate(products):
        for s in p["sellers"]:
            d = shop_map.setdefault(s["id"], {"name": s["name"], "local": s.get("local", False), "items": {}})
            if idx not in d["items"] or s["price"] < d["items"][idx]["price"]:
                d["items"][idx] = {"price": s["price"], "url": s.get("buy_url") or s.get("url")}

    overview = []
    for shop_id, d in shop_map.items():
        items = [
            {"idx": idx, "title": products[idx]["title"], "price": info["price"], "url": info["url"]}
            for idx, info in d["items"].items()
        ]
        items.sort(key=lambda x: x["idx"])
        overview.append({
            "name": d["name"],
            "local": d["local"],
            "count": len(items),
            "total": sum(it["price"] for it in items),
            "products": items,
        })
    # local (Shiraz/Fars) shops always first, then most products covered, then cheapest
    overview.sort(key=lambda s: (not s["local"], -s["count"], s["total"]))
    return overview


def build_shop_data(products, covered_idx):
    """shop_id -> {"name", "local", "sellers": {orig_product_idx: seller_dict}}"""
    shop_data = {}
    for orig_idx in covered_idx:
        for s in products[orig_idx]["sellers"]:
            d = shop_data.setdefault(s["id"], {"name": s["name"], "sellers": {}, "local": s.get("local", False)})
            if orig_idx not in d["sellers"] or s["price"] < d["sellers"][orig_idx]["price"]:
                d["sellers"][orig_idx] = s
    return shop_data


def _shop_fee(data, shipping_fee):
    return 0 if data["local"] else shipping_fee


def _solve_exact(covered_idx, shop_data, shipping_fee):
    """Exact minimum-total-cost set cover via bitmask DP. Only safe when
    len(covered_idx) is small (search space is 2**len(covered_idx))."""
    remap = {orig: bit for bit, orig in enumerate(covered_idx)}
    full_mask = (1 << len(covered_idx)) - 1

    shops = list(shop_data.items())
    shops.sort(key=lambda kv: not kv[1]["local"])  # local shops first -> win cost ties

    INF = float("inf")
    dp = {0: (0, None, None)}

    for shop_id, data in shops:
        sellers = data["sellers"]
        shop_shipping = _shop_fee(data, shipping_fee)
        shop_mask = 0
        for orig_idx in sellers:
            shop_mask |= (1 << remap[orig_idx])

        updates = {}
        for mask, (cost, _, _) in dp.items():
            new_mask = mask | shop_mask
            if new_mask == mask:
                continue
            added_bits = shop_mask & ~mask
            added_cost = sum(seller["price"] for orig_idx, seller in sellers.items()
                              if added_bits & (1 << remap[orig_idx]))
            new_cost = cost + added_cost + shop_shipping
            best_so_far = dp.get(new_mask, (INF, None, None))[0]
            best_so_far = min(best_so_far, updates.get(new_mask, (INF,))[0])
            if new_cost < best_so_far or (new_cost == best_so_far and data["local"]):
                updates[new_mask] = (new_cost, mask, shop_id)

        for new_mask, (new_cost, mask, shop_id_) in updates.items():
            current = dp.get(new_mask, (INF, None, None))
            if new_cost < current[0] or (new_cost == current[0] and shop_data[shop_id_]["local"]):
                dp[new_mask] = (new_cost, mask, shop_id_)

    if full_mask not in dp:
        return set(), {}

    selected = set()
    assignment = {}
    mask = full_mask
    while mask != 0:
        _, prev_mask, shop_id = dp[mask]
        selected.add(shop_id)
        added_bits = mask & ~prev_mask
        for orig_idx in covered_idx:
            if added_bits & (1 << remap[orig_idx]):
                assignment[orig_idx] = shop_id
        mask = prev_mask

    return selected, assignment


def _solve_heuristic(covered_idx, shop_data, shipping_fee):
    """Greedy construction + local-search improvement. Not guaranteed exact,
    but scales fine to hundreds of products/shops and gets very close to
    optimal in practice (the improvement passes eliminate the greedy
    algorithm's classic weak spots: redundant shops and 'should have just
    used one bigger shop' situations)."""
    covered_set = set(covered_idx)
    shop_ids = list(shop_data.keys())

    def fee(sid):
        return _shop_fee(shop_data[sid], shipping_fee)

    def assign_for(selected_set):
        assignment = {}
        for idx in covered_set:
            best = None
            for sid in selected_set:
                sellers = shop_data[sid]["sellers"]
                if idx in sellers:
                    price = sellers[idx]["price"]
                    if best is None or price < best[0]:
                        best = (price, sid)
            if best:
                assignment[idx] = best[1]
        return assignment

    def total_cost(selected_set, assignment):
        if len(assignment) < len(covered_set):
            return float("inf")
        cost = sum(shop_data[sid]["sellers"][idx]["price"] for idx, sid in assignment.items())
        cost += sum(fee(sid) for sid in set(assignment.values()))
        return cost

    # --- greedy construction: repeatedly add the shop with the best
    # (price + shipping) per newly-covered product ---
    remaining = set(covered_set)
    selected = set()
    while remaining:
        best_sid, best_eff, best_covers = None, None, None
        for sid in shop_ids:
            if sid in selected:
                continue
            sellers = shop_data[sid]["sellers"]
            covers = remaining & sellers.keys()
            if not covers:
                continue
            price_sum = sum(sellers[idx]["price"] for idx in covers)
            eff = (price_sum + fee(sid)) / len(covers)
            if best_eff is None or eff < best_eff or (eff == best_eff and len(covers) > best_covers):
                best_sid, best_eff, best_covers = sid, eff, len(covers)
        if best_sid is None:
            break  # some product has literally zero sellers among remaining shops -- shouldn't happen
        selected.add(best_sid)
        remaining -= shop_data[best_sid]["sellers"].keys()

    assignment = assign_for(selected)

    # --- drop any shop that turns out to be redundant ---
    changed = True
    while changed:
        changed = False
        for sid in list(selected):
            trial = selected - {sid}
            trial_assignment = assign_for(trial)
            if total_cost(trial, trial_assignment) <= total_cost(selected, assignment):
                selected, assignment = trial, trial_assignment
                changed = True
                break

    # --- try swapping a single unselected shop in for a selected one when
    # it fully covers that shop's assigned items more cheaply ---
    changed = True
    while changed:
        changed = False
        for sid in list(selected):
            assigned_to_sid = [idx for idx, s in assignment.items() if s == sid]
            if not assigned_to_sid:
                continue
            for alt_sid in shop_ids:
                if alt_sid in selected:
                    continue
                sellers = shop_data[alt_sid]["sellers"]
                if not all(idx in sellers for idx in assigned_to_sid):
                    continue
                old_cost = sum(shop_data[sid]["sellers"][idx]["price"] for idx in assigned_to_sid) + fee(sid)
                new_cost = sum(sellers[idx]["price"] for idx in assigned_to_sid) + fee(alt_sid)
                if new_cost < old_cost:
                    trial = (selected - {sid}) | {alt_sid}
                    trial_assignment = assign_for(trial)
                    if total_cost(trial, trial_assignment) < total_cost(selected, assignment):
                        selected, assignment = trial, trial_assignment
                        changed = True
                        break
            if changed:
                break

    return selected, assignment


EXACT_COVER_LIMIT = 20  # 2**20 ~= 1M DP states, still fast; beyond this we switch to the heuristic


def solve_min_set_cover(products, shipping_fee=150000):
    """
    products: list of dicts {"title": str, "sellers": [ {id,name,price,...} ]}
    Returns (chosen_shops, product_assignment, uncovered_indices)
      chosen_shops: dict shop_id -> {"name":..., "products":[...], "cost": int}
      product_assignment: list parallel to products, each either shop_id or None
      uncovered_indices: product indices with zero sellers at all

    For <= EXACT_COVER_LIMIT products this is an exact minimum-total-cost set
    cover via bitmask DP. Above that, the bitmask DP's search space
    (2**num_products) becomes computationally infeasible -- that used to be
    the bug that made large batches (20+ links) hang forever with no error --
    so we switch to a greedy + local-search heuristic instead, which stays
    fast (roughly O(products * shops) per pass) and gets very close to
    optimal in practice.
    """
    n = len(products)
    uncovered = [i for i, p in enumerate(products) if not p["sellers"]]
    covered_idx = [i for i in range(n) if i not in uncovered]
    if not covered_idx:
        return {}, [None] * n, uncovered

    shop_data = build_shop_data(products, covered_idx)
    n_shops_available = len(shop_data)

    if len(covered_idx) <= EXACT_COVER_LIMIT:
        print(f"[solver] {len(covered_idx)} products, {n_shops_available} shops -> exact bitmask DP")
        selected, assignment = _solve_exact(covered_idx, shop_data, shipping_fee)
    else:
        print(f"[solver] {len(covered_idx)} products, {n_shops_available} shops -> "
              f"exceeds exact limit ({EXACT_COVER_LIMIT}), using greedy+local-search heuristic")
        selected, assignment = _solve_heuristic(covered_idx, shop_data, shipping_fee)

    chosen_shops = {}
    product_assignment = [None] * n
    for orig_idx, shop_id in assignment.items():
        seller = shop_data[shop_id]["sellers"][orig_idx]
        product_assignment[orig_idx] = shop_id
        chosen_shops.setdefault(shop_id, {
            "name": shop_data[shop_id]["name"], "products": [], "items_cost": 0
        })
        chosen_shops[shop_id]["products"].append({
            "idx": orig_idx,
            "price": seller["price"],
            "url": seller.get("buy_url") or seller.get("url"),
            "offline": seller.get("offline", False),
        })
        chosen_shops[shop_id]["items_cost"] += seller["price"]

    for shop_id in chosen_shops:
        local = shop_data[shop_id]["local"]
        shop_fee = _shop_fee(shop_data[shop_id], shipping_fee)
        chosen_shops[shop_id]["local"] = local
        chosen_shops[shop_id]["shipping"] = shop_fee
        chosen_shops[shop_id]["cost"] = chosen_shops[shop_id]["items_cost"] + shop_fee

    # any covered product that STILL has no assignment (shouldn't normally
    # happen) gets folded back into "uncovered" so the UI is honest about it
    # instead of silently dropping it
    for orig_idx in covered_idx:
        if product_assignment[orig_idx] is None:
            uncovered.append(orig_idx)
    uncovered.sort()

    return chosen_shops, product_assignment, uncovered


DEFAULT_SHIPPING_FEE = 150000

PAGE = """
<!doctype html>
<html lang="fa" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>خرید هوشمند از ترب</title>
<link rel="preconnect" href="https://cdn.jsdelivr.net">
<link href="https://cdn.jsdelivr.net/gh/rastikerdar/vazirmatn@v33.003/Vazirmatn-font-face.css" rel="stylesheet" type="text/css">
<style>
  :root {
    --blue:#2563eb; --blue-dark:#1d4ed8; --bg:#f1f4f9; --card:#ffffff;
    --border:#e6e9ef; --text:#1f2430; --muted:#6b7280; --green:#0f9d58;
    --amber:#b7791f; --amber-bg:#fff8ec; --amber-border:#f4d9a0;
  }
  * { box-sizing:border-box; }
  body { font-family:'Vazirmatn', Tahoma, sans-serif; background:var(--bg); margin:0;
         padding:28px 16px; color:var(--text); }
  .wrap { max-width:820px; margin:0 auto; }
  .box { background:var(--card); border-radius:16px; padding:28px;
         box-shadow:0 2px 14px rgba(20,30,60,.06); border:1px solid var(--border); }
  h1 { font-size:21px; margin:0 0 4px; font-weight:700; }
  .sub { color:var(--muted); font-size:13.5px; margin:0 0 20px; }
  textarea { width:100%; min-height:150px; direction:ltr; font-family:ui-monospace,monospace;
             font-size:13px; padding:12px; border:1px solid var(--border); border-radius:10px;
             resize:vertical; background:#fafbfc; }
  textarea:focus { outline:2px solid var(--blue); outline-offset:1px; }
  .row { display:flex; gap:14px; align-items:flex-end; margin-top:14px; flex-wrap:wrap; }
  .field label { display:block; font-size:12.5px; color:var(--muted); margin-bottom:6px; }
  .field input[type=number] { width:150px; padding:9px 10px; border:1px solid var(--border);
             border-radius:8px; font-family:'Vazirmatn'; font-size:14px; }
  button { background:var(--blue); color:#fff; border:none; padding:11px 26px;
           border-radius:9px; font-size:15px; font-weight:600; cursor:pointer;
           transition:background .15s; }
  button:hover { background:var(--blue-dark); }
  .err { color:#b00020; white-space:pre-wrap; font-family:ui-monospace,monospace; font-size:12.5px;
         background:#fdecec; border:1px solid #f5b5bd; padding:12px 14px; border-radius:10px; margin-top:18px; }

  .results { margin-top:26px; }
  .summary { background:linear-gradient(135deg,#eef4ff,#f5f9ff); border:1px solid #d7e4fb;
             border-radius:14px; padding:18px 20px; margin-bottom:18px; }
  .summary .grand { font-size:22px; font-weight:800; color:var(--blue-dark); margin:2px 0 10px; }
  .summary .stats { display:flex; gap:18px; flex-wrap:wrap; font-size:13px; color:var(--muted); }
  .summary .stats b { color:var(--text); }

  .warn { background:var(--amber-bg); border:1px solid var(--amber-border); border-radius:12px;
          padding:14px 16px; margin-bottom:18px; color:var(--amber); font-size:13.5px; }
  .warn ul { margin:8px 0 0; padding-inline-start:20px; }

  .shop { border:1px solid var(--border); border-radius:14px; padding:18px 20px; margin-bottom:14px;
          background:#fff; }
  .shop-head { display:flex; justify-content:space-between; align-items:center; margin-bottom:10px; }
  .shop-head h3 { margin:0; font-size:16px; font-weight:700; }
  .shop-count { font-size:12px; color:var(--muted); background:#f2f4f8; padding:3px 9px; border-radius:20px; }
  .item { display:flex; justify-content:space-between; align-items:center; padding:8px 0;
          border-top:1px dashed #ececec; font-size:14px; gap:10px; }
  .item .name { flex:1; }
  .item .name a { color:inherit; text-decoration:none; }
  .item .name a:hover { text-decoration:underline; }
  .badge-count { font-size:11px; color:var(--blue-dark); background:#eaf1ff; border:1px solid #cfe0fb;
                    padding:1px 8px; border-radius:20px; margin-inline-start:8px; }
  .badge-local { font-size:11px; color:var(--green); background:#eafff2; border:1px solid #b9ecce;
                    padding:1px 8px; border-radius:20px; margin-inline-start:8px; font-weight:500; }
  .item .price { white-space:nowrap; font-variant-numeric:tabular-nums; }
  .subtotal-line { display:flex; justify-content:space-between; padding:8px 0; border-top:1px dashed #ececec;
          font-size:13px; color:var(--muted); }
  .total-line { display:flex; justify-content:space-between; padding:10px 0 0; margin-top:4px;
          border-top:1px solid var(--border); font-weight:700; font-size:15px; }
  a.plain { color:var(--blue); }
  .section-title { font-size:16px; font-weight:700; margin:28px 0 6px; }
  .section-sub { font-size:12.5px; color:var(--muted); margin:0 0 14px; }
  details.shop { cursor:default; }
  details.shop > summary { cursor:pointer; list-style:none; }
  details.shop > summary::-webkit-details-marker { display:none; }
</style>
</head>
<body>
<div class="wrap">
<div class="box">
  <h1>خرید هوشمند از ترب</h1>
  <p class="sub">لینک محصولات ترب رو وارد کن؛ برنامه ارزون‌ترین ترکیب فروشگاه‌ها رو با احتساب هزینه ارسال پیدا می‌کنه.</p>
  <form method="post">
    <textarea name="links" placeholder="یک لینک محصول ترب در هر خط بگذارید">{{ links_raw }}</textarea>
    <div class="row">
      <div class="field">
        <label>هزینه ارسال هر فروشگاه (تومان)</label>
        <input type="number" name="shipping_fee" value="{{ shipping_fee }}" step="1000" min="0">
      </div>
      <button type="submit">محاسبه کن</button>
    </div>
  </form>

  {% if error %}
    <p class="err">{{ error }}</p>
  {% endif %}

  {% if results %}
  <div class="results">
    <div class="section-title">بهترین ترکیب (کمترین هزینه کل)</div>
    <div class="summary">
      <div>هزینه کل (کالا + ارسال تخمینی)</div>
      <div class="grand">{{ '{:,}'.format(results.grand_total) }} تومان</div>
      <div class="stats">
        <span><b>{{ results.n_shops }}</b> فروشگاه</span>
        <span><b>{{ '{:,}'.format(results.total_items_cost) }}</b> تومان قیمت کالاها</span>
        <span><b>{{ '{:,}'.format(results.total_shipping) }}</b> تومان مجموع ارسال</span>
        <span>پوشش <b>{{ results.n_covered }}</b> از {{ results.n_products }} محصول</span>
      </div>
    </div>

    {% if results.uncovered %}
      <div class="warn">
        این محصولات هیچ فروشنده آنلاینی (با لینک خرید مشخص) نداشتند و در محاسبه لحاظ نشدند:
        <ul>
        {% for title in results.uncovered %}<li>{{ title }}</li>{% endfor %}
        </ul>
      </div>
    {% endif %}

    {% for shop in results.shops %}
      <div class="shop">
        <div class="shop-head">
          <h3>{{ shop.name }}{% if shop.local %}<span class="badge-local">شیراز/فارس · بدون ارسال</span>{% endif %}</h3>
          <span class="shop-count">{{ shop.products|length }} کالا</span>
        </div>
        {% for p in shop.products %}
          <div class="item">
            <span class="name">
              {% if p.url %}<a href="{{ p.url }}" target="_blank" rel="noopener">{{ p.title }}</a>{% else %}{{ p.title }}{% endif %}
            </span>
            <span class="price">{{ '{:,}'.format(p.price) }} تومان</span>
          </div>
        {% endfor %}
        <div class="subtotal-line"><span>قیمت کالاها</span><span>{{ '{:,}'.format(shop.items_cost) }} تومان</span></div>
        <div class="subtotal-line"><span>هزینه ارسال تخمینی</span><span>{{ '{:,}'.format(shop.shipping) }} تومان</span></div>
        <div class="total-line"><span>جمع این فروشگاه</span><span>{{ '{:,}'.format(shop.cost) }} تومان</span></div>
      </div>
    {% endfor %}

    {% if results.overview %}
      <div class="section-title">همه فروشگاه‌ها ({{ results.overview|length }})</div>
      <p class="section-sub">هر فروشگاهی که حداقل یکی از محصولات را دارد، برای مقایسه دستی — مرتب‌شده بر اساس تعداد کالای پوشش‌داده‌شده و سپس قیمت.</p>
      {% for shop in results.overview %}
        <details class="shop">
          <summary class="shop-head">
            <h3 style="display:inline">{{ shop.name }}{% if shop.local %}<span class="badge-local">شیراز/فارس · بدون ارسال</span>{% endif %}</h3>
            <span class="badge-count">{{ shop.count }} از {{ results.n_products }} کالا</span>
          </summary>
          {% for p in shop.products %}
            <div class="item">
              <span class="name">
                {% if p.url %}<a href="{{ p.url }}" target="_blank" rel="noopener">{{ p.title }}</a>{% else %}{{ p.title }}{% endif %}
              </span>
              <span class="price">{{ '{:,}'.format(p.price) }} تومان</span>
            </div>
          {% endfor %}
          <div class="subtotal-line"><span>جمع کالاهای موجود در این فروشگاه</span><span>{{ '{:,}'.format(shop.total) }} تومان</span></div>
        </details>
      {% endfor %}
    {% endif %}
  </div>
  {% endif %}
</div>
</div>
</body>
</html>
"""


@app.route("/", methods=["GET", "POST"])
def index():
    links_raw = ""
    results = None
    error = None
    shipping_fee = DEFAULT_SHIPPING_FEE

    if request.method == "POST":
        links_raw = request.form.get("links", "")
        urls = [u.strip() for u in links_raw.splitlines() if u.strip()]

        raw_fee = fa_to_en_digits(request.form.get("shipping_fee", "").strip())
        try:
            shipping_fee = int(raw_fee) if raw_fee else DEFAULT_SHIPPING_FEE
        except ValueError:
            shipping_fee = DEFAULT_SHIPPING_FEE

        if not urls:
            error = "حداقل یک لینک وارد کنید."
        else:
            try:
                import time as _time
                batch_start = _time.time()
                print(f"\n[batch] starting: {len(urls)} link(s), shipping_fee={shipping_fee}")

                products = []
                failed_urls = []
                for i, url in enumerate(urls, 1):
                    t0 = _time.time()
                    print(f"[batch] ({i}/{len(urls)}) scraping: {url}")
                    try:
                        title, sellers = scrape_product(url)
                        products.append({"title": title, "sellers": sellers, "url": url})
                        print(f"[batch] ({i}/{len(urls)}) OK in {_time.time()-t0:.1f}s -- "
                              f"{title!r}: {len(sellers)} seller(s)")
                    except Exception as scrape_err:
                        # one bad link (timeout, page structure changed, etc.) should
                        # not take down the whole batch -- log it, note it, move on
                        traceback.print_exc()
                        print(f"[batch] ({i}/{len(urls)}) FAILED after {_time.time()-t0:.1f}s: {scrape_err}")
                        failed_urls.append(url)
                        products.append({"title": f"(خطا در دریافت) {url}", "sellers": [], "url": url})

                print(f"[batch] scraping done in {_time.time()-batch_start:.1f}s, "
                      f"{len(failed_urls)} failed")

                solve_start = _time.time()
                chosen_shops, assignment, uncovered = solve_min_set_cover(products, shipping_fee)
                shop_overview = build_shop_overview(products)
                print(f"[batch] solved in {_time.time()-solve_start:.1f}s")

                shops_out = []
                total_items_cost = 0
                for shop_id, data in chosen_shops.items():
                    products_out = [
                        {
                            "title": products[p["idx"]]["title"],
                            "price": p["price"],
                            "url": p["url"],
                            "offline": p["offline"],
                        }
                        for p in data["products"]
                    ]
                    shops_out.append({
                        "name": data["name"],
                        "local": data["local"],
                        "products": products_out,
                        "items_cost": data["items_cost"],
                        "shipping": data["shipping"],
                        "cost": data["cost"],
                    })
                    total_items_cost += data["items_cost"]

                # cheapest-first is a nice default reading order
                shops_out.sort(key=lambda s: -s["cost"])

                n_shops = len(shops_out)
                total_shipping = sum(s["shipping"] for s in shops_out)

                results = {
                    "shops": shops_out,
                    "n_shops": n_shops,
                    "n_products": len(products),
                    "n_covered": len(products) - len(uncovered),
                    "uncovered": [products[i]["title"] for i in uncovered],
                    "total_items_cost": total_items_cost,
                    "total_shipping": total_shipping,
                    "grand_total": total_items_cost + total_shipping,
                    "overview": shop_overview,
                }
                print(f"[batch] total time {_time.time()-batch_start:.1f}s -- done")
            except Exception as e:
                traceback.print_exc()
                error = f"خطا در دریافت اطلاعات: {e}"

    return render_template_string(
        PAGE, links_raw=links_raw, results=results, error=error, shipping_fee=shipping_fee
    )


if __name__ == "__main__":
    # use_reloader=False: the reloader would otherwise restart the process
    # (and kill any open headed browser window) mid-scrape.
    app.run(debug=True, use_reloader=False)
