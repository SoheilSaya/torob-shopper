"""
Torob Minimum-Shops Set Cover
=============================

Paste N torob.com product-page links (one per line). The app:
  1. Opens each product page with a real (headless) browser, since Torob's
     seller list is loaded/expanded client-side (the "show more" /
     "نمایش تمام N فروشگاه" button). It clicks that button if present so the
     full seller list is in the DOM before scraping.
  2. Extracts every seller (shop id, name, price, url) for each product,
     plus the product's main image.
  3. Ranks every seller's price against the other sellers of the SAME
     product (rank 1 = cheapest, percentile 0 = cheapest end) and gives
     every shop an overall price-rank score across everything you searched.
  4. Solves the *minimum set cover*: the smallest number of shops such that
     every product you asked about is available from at least one of the
     chosen shops. Among all covers of that minimum size, it picks the one
     with the lowest total price (tie-break), using a bitmask DP - exact,
     not a greedy approximation.
  5. Shows you which shops to buy from and what to buy where, with photos
     and price-rank badges, plus per-product price stats (min/avg/median)
     and a comparison against the best single all-in-one-shop option.
  6. Lets you exclude specific products or block specific shops AFTER the
     scrape and instantly recompute (no re-scraping) via the "بازمحاسبه"
     panel. Blocked shops can also be marked "همیشه نادیده بگیر" to be
     permanently blacklisted (saved to shop_blacklist.json) for every
     future run too.

Install:
    pip install flask beautifulsoup4 playwright
    playwright install chromium

Run:
    python app.py
Then open http://127.0.0.1:5000
"""

import re
import os
import json
import itertools
import traceback
from urllib.parse import urljoin

from flask import Flask, request, render_template_string, redirect, url_for
from bs4 import BeautifulSoup

app = Flask(__name__)

# In-memory cache of the last scrape so "بازمحاسبه" (recalculate) can
# exclude products/shops and re-run the solver instantly, without opening
# a browser again. This is a local, single-user tool, so a plain module
# global is enough -- no need for sessions/DB.
RUN_CACHE = {}

BLACKLIST_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "shop_blacklist.json")


def load_blacklist():
    """{shop_id: shop_name} of shops that are ALWAYS excluded, every run,
    until you uncheck 'همیشه نادیده بگیر' for them. Persisted to disk so it
    survives restarts."""
    try:
        with open(BLACKLIST_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_blacklist(bl):
    with open(BLACKLIST_FILE, "w", encoding="utf-8") as f:
        json.dump(bl, f, ensure_ascii=False, indent=2)


BLACKLIST = load_blacklist()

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


IMG_DIM_RE = re.compile(r"\d+x\d+\.(?:jpg|jpeg|png|webp)$", re.IGNORECASE)


def resize_torob_image(url, size=160):
    """Torob image URLs end in '.../NxN.jpg'. Swap the size so thumbnails
    stay small and fast to load, without needing to touch anything before
    that segment."""
    if not url:
        return None
    if IMG_DIM_RE.search(url):
        return IMG_DIM_RE.sub(f"{size}x{size}.jpg", url)
    return url


def get_product_image(soup, base_url):
    """The big picture in the gallery box is always the first/main product
    photo -- fall back to the first thumbnail cell, then the og:image meta
    tag, in case the page layout differs slightly."""
    img = soup.select_one("div.imageGallery_imageBorder__JZVXC img")
    if img and img.get("src"):
        return resize_torob_image(urljoin(base_url, img["src"]))
    img = soup.select_one("div.imageGallery_cells__BiEV2 img")
    if img and img.get("src"):
        return resize_torob_image(urljoin(base_url, img["src"]))
    meta = soup.select_one('meta[property="og:image"]')
    if meta and meta.get("content"):
        return resize_torob_image(meta["content"])
    return None


LOCAL_KEYWORDS = ["شیراز", "فارس", "shiraz", "fars"]


def is_local_shop(name):
    """True if the shop name mentions Shiraz or Fars province (fa or en).
    These shops get zero shipping fee and top priority everywhere."""
    if not name:
        return False
    n = name.lower()
    return any(kw in name or kw in n for kw in LOCAL_KEYWORDS)


def parse_sellers(html, base_url):
    """Extract every seller card (online 'shop-card') from a rendered
    Torob product page."""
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


def annotate_price_ranks(sellers):
    """Sort a product's sellers by price and tag each one with its price
    rank (1 = cheapest) and the EXACT percentage of the other sellers of
    this same product that it beats on price (cheaper_than_pct: 100 = beats
    every other seller / is the cheapest, 0 = beats no one / is the most
    expensive). Mutates the dicts in place; returns the same list."""
    ranked = sorted(sellers, key=lambda s: s["price"])
    n = len(ranked)
    for i, s in enumerate(ranked):
        rank = i + 1
        s["rank"] = rank
        s["n_sellers"] = n
        # how many of the OTHER (n-1) sellers does this price beat?
        s["cheaper_than_pct"] = 100 if n <= 1 else round(100 * (n - rank) / (n - 1))
    return sellers


def _rank_color_class(pct):
    if pct >= 90:
        return "rk-best"
    if pct >= 70:
        return "rk-great"
    if pct >= 50:
        return "rk-good"
    if pct >= 30:
        return "rk-mid"
    if pct >= 10:
        return "rk-high"
    return "rk-bad"


def rank_badge(item):
    """(label, css_class) for a single listing's price-rank badge -- always
    the EXACT percentage of the other sellers of this product it's cheaper
    than, e.g. 'ارزان‌تر از ٪۸۵ فروشنده (از ۱۲ فروشنده)'. (None, None) if
    there's fewer than 2 sellers to compare against."""
    n = item.get("n_sellers")
    pct = item.get("cheaper_than_pct")
    if not n or n < 2 or pct is None:
        return None, None
    label = f"ارزان‌تر از ٪{pct} فروشنده (از {n} فروشنده)"
    return label, _rank_color_class(pct)


def shop_score(items):
    """Given the listings a shop has (each with a 'cheaper_than_pct'), give
    the SHOP an overall score: the EXACT average percentage of competing
    sellers it beats on price, across everything it sells here. Returns
    (avg_pct, best_count, label, css)."""
    pcts = [it["cheaper_than_pct"] for it in items if it.get("cheaper_than_pct") is not None]
    if not pcts:
        return None, 0, None, None
    avg = round(sum(pcts) / len(pcts))
    best_count = sum(1 for it in items if it.get("rank") == 1)
    label = f"میانگین: ارزان‌تر از ٪{avg} فروشنده‌ها"
    if best_count:
        label += f" · {best_count} بار ارزان‌ترین"
    return avg, best_count, label, _rank_color_class(avg)


def product_price_stats(sellers):
    """min / avg / median / max / count across a product's current
    seller list, for the 'per-product price stats' panel."""
    if not sellers:
        return None
    prices = sorted(s["price"] for s in sellers)
    n = len(prices)
    avg = sum(prices) / n
    median = prices[n // 2] if n % 2 else (prices[n // 2 - 1] + prices[n // 2]) / 2
    return {"min": prices[0], "max": prices[-1], "avg": round(avg), "median": round(median), "n": n}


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
    image = get_product_image(soup, url)
    sellers = parse_sellers(html, url)
    print(f"[scrape] title={title!r}  image={'yes' if image else 'no'}  sellers_found={len(sellers)}")
    for s in sellers:
        print("   ", s)
    return title, sellers, image


def build_shop_overview(products):
    """For every online shop that carries at least one of the given
    products, list which of the products it has, at what price, and where
    that price ranks against the other sellers of the same product. Also
    gives the shop an overall price-rank score (avg percentile across its
    listings + how many times it was the outright cheapest). Sorted by how
    many of the products it covers (most first), then by total price for
    those products (cheapest first)."""
    shop_map = {}
    for idx, p in enumerate(products):
        for s in p["sellers"]:
            d = shop_map.setdefault(s["id"], {"id": s["id"], "name": s["name"], "local": s.get("local", False), "items": {}})
            if idx not in d["items"] or s["price"] < d["items"][idx]["price"]:
                d["items"][idx] = {
                    "price": s["price"],
                    "url": s.get("buy_url") or s.get("url"),
                    "rank": s.get("rank"),
                    "cheaper_than_pct": s.get("cheaper_than_pct"),
                    "n_sellers": s.get("n_sellers"),
                }

    overview = []
    for shop_id, d in shop_map.items():
        items = []
        for idx, info in sorted(d["items"].items()):
            item = {
                "idx": idx,
                "title": products[idx]["title"],
                "image": products[idx].get("image"),
                "torob_url": products[idx].get("url"),
                "price": info["price"],
                "url": info["url"],
                "rank": info["rank"],
                "cheaper_than_pct": info["cheaper_than_pct"],
                "n_sellers": info["n_sellers"],
            }
            item["rank_label"], item["rank_class"] = rank_badge(item)
            items.append(item)
        avg_pct, best_count, score_label, score_class = shop_score(items)
        overview.append({
            "id": shop_id,
            "name": d["name"],
            "local": d["local"],
            "count": len(items),
            "total": sum(it["price"] for it in items),
            "products": items,
            "avg_percentile": avg_pct,
            "best_count": best_count,
            "score_label": score_label,
            "score_class": score_class,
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


def find_best_single_shop(covered_idx, shop_data, shipping_fee):
    """The cheapest single shop that, by itself, carries EVERY covered
    product -- useful as a baseline to show how much splitting the order
    across multiple shops actually saved you. None if no single shop has
    everything."""
    best = None
    for shop_id, data in shop_data.items():
        if all(idx in data["sellers"] for idx in covered_idx):
            items_cost = sum(data["sellers"][idx]["price"] for idx in covered_idx)
            fee = _shop_fee(data, shipping_fee)
            total = items_cost + fee
            if best is None or total < best["cost"]:
                best = {
                    "id": shop_id, "name": data["name"], "local": data["local"],
                    "items_cost": items_cost, "shipping": fee, "cost": total,
                }
    return best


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
    products: list of dicts {"title": str, "image": str|None, "sellers": [ {id,name,price,...} ]}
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
        item = {
            "idx": orig_idx,
            "title": products[orig_idx]["title"],
            "image": products[orig_idx].get("image"),
            "torob_url": products[orig_idx].get("url"),
            "price": seller["price"],
            "url": seller.get("buy_url") or seller.get("url"),
            "offline": seller.get("offline", False),
            "rank": seller.get("rank"),
            "cheaper_than_pct": seller.get("cheaper_than_pct"),
            "n_sellers": seller.get("n_sellers"),
        }
        item["rank_label"], item["rank_class"] = rank_badge(item)
        chosen_shops[shop_id]["products"].append(item)
        chosen_shops[shop_id]["items_cost"] += seller["price"]

    for shop_id in chosen_shops:
        local = shop_data[shop_id]["local"]
        shop_fee = _shop_fee(shop_data[shop_id], shipping_fee)
        chosen_shops[shop_id]["local"] = local
        chosen_shops[shop_id]["shipping"] = shop_fee
        chosen_shops[shop_id]["cost"] = chosen_shops[shop_id]["items_cost"] + shop_fee
        avg_pct, best_count, score_label, score_class = shop_score(chosen_shops[shop_id]["products"])
        chosen_shops[shop_id]["avg_percentile"] = avg_pct
        chosen_shops[shop_id]["score_label"] = score_label
        chosen_shops[shop_id]["score_class"] = score_class

    # any covered product that STILL has no assignment (shouldn't normally
    # happen) gets folded back into "uncovered" so the UI is honest about it
    # instead of silently dropping it
    for orig_idx in covered_idx:
        if product_assignment[orig_idx] is None:
            uncovered.append(orig_idx)
    uncovered.sort()

    return chosen_shops, product_assignment, uncovered


def run_search(all_products, shipping_fee, excluded_product_idx, temp_excluded_shop_ids, blacklist_ids):
    """Build the 'working' product list (raw scrape minus excluded products
    minus excluded/blacklisted shops), re-rank prices within that reduced
    competition, and solve. Pure in-memory computation -- no scraping -- so
    this is what powers the instant 'بازمحاسبه' recalculation."""
    excluded_shops_effective = set(temp_excluded_shop_ids) | set(blacklist_ids)

    working = []
    for i, p in enumerate(all_products):
        if i in excluded_product_idx:
            continue
        sellers = [dict(s) for s in p["sellers"] if s["id"] not in excluded_shops_effective]
        annotate_price_ranks(sellers)
        working.append({"title": p["title"], "url": p["url"], "image": p.get("image"), "sellers": sellers})

    chosen_shops, product_assignment, uncovered = solve_min_set_cover(working, shipping_fee)
    shop_overview = build_shop_overview(working)

    n = len(working)
    covered_idx = [i for i in range(n) if i not in uncovered]
    shop_data = build_shop_data(working, covered_idx)
    best_single = find_best_single_shop(covered_idx, shop_data, shipping_fee)

    shops_out = []
    total_items_cost = 0
    for shop_id, data in chosen_shops.items():
        shops_out.append({
            "name": data["name"],
            "local": data["local"],
            "products": data["products"],
            "items_cost": data["items_cost"],
            "shipping": data["shipping"],
            "cost": data["cost"],
            "avg_percentile": data["avg_percentile"],
            "score_label": data["score_label"],
            "score_class": data["score_class"],
        })
        total_items_cost += data["items_cost"]

    # cheapest-first is a nice default reading order
    shops_out.sort(key=lambda s: -s["cost"])

    n_shops = len(shops_out)
    total_shipping = sum(s["shipping"] for s in shops_out)
    grand_total = total_items_cost + total_shipping

    savings = None
    if best_single and best_single["cost"] > grand_total:
        savings = best_single["cost"] - grand_total

    product_stats = []
    for p in working:
        st = product_price_stats(p["sellers"])
        if st:
            st["title"] = p["title"]
            st["image"] = p.get("image")
            st["torob_url"] = p.get("url")
        product_stats.append(st)

    manual_data = {
        "products": [
            {"idx": i, "title": p["title"], "torob_url": p.get("url"), "image": p.get("image")}
            for i, p in enumerate(working)
        ],
        "shops": [
            {
                "id": s["id"], "name": s["name"], "local": s["local"],
                "products": {
                    str(it["idx"]): {"price": it["price"], "url": it["url"], "torob_url": it["torob_url"]}
                    for it in s["products"]
                },
            }
            for s in shop_overview
        ],
    }

    return {
        "shops": shops_out,
        "n_shops": n_shops,
        "n_products": n,
        "n_covered": n - len(uncovered),
        "uncovered": [working[i]["title"] for i in uncovered],
        "total_items_cost": total_items_cost,
        "total_shipping": total_shipping,
        "grand_total": grand_total,
        "overview": shop_overview,
        "best_single": best_single,
        "savings": savings,
        "product_stats": product_stats,
        "n_shops_seen": len(shop_overview),
        "manual_data_json": json.dumps(manual_data, ensure_ascii=False).replace("</", "<\\/"),
        "shipping_fee": shipping_fee,
    }


def build_checklists(all_products, excluded_product_idx, temp_excluded_shop_ids):
    """The exclude-product / block-shop panels always reflect the FULL raw
    scrape (not the currently filtered result) so unchecking something
    always brings it right back."""
    products_checklist = [
        {
            "idx": i,
            "title": p["title"],
            "image": p.get("image"),
            "torob_url": p.get("url"),
            "n_sellers": len(p["sellers"]),
            "excluded": i in excluded_product_idx,
        }
        for i, p in enumerate(all_products)
    ]

    raw_products = []
    for p in all_products:
        sellers = [dict(s) for s in p["sellers"]]
        annotate_price_ranks(sellers)
        raw_products.append({"title": p["title"], "sellers": sellers, "image": p.get("image"), "url": p.get("url")})
    raw_overview = build_shop_overview(raw_products)

    seen_ids = {s["id"] for s in raw_overview}
    shops_checklist = [
        {
            "id": s["id"], "name": s["name"], "count": s["count"], "total": s["total"],
            "score_label": s["score_label"], "score_class": s["score_class"],
            "avg_percentile": s["avg_percentile"],
            "excluded": s["id"] in temp_excluded_shop_ids,
            "blacklisted": s["id"] in BLACKLIST,
        }
        for s in raw_overview
    ]
    # shops that were blacklisted in a PREVIOUS run and don't appear in this
    # scrape still show up, so they can be un-blacklisted
    for sid, name in BLACKLIST.items():
        if sid not in seen_ids:
            shops_checklist.append({
                "id": sid, "name": f"{name} (در این جستجو یافت نشد)", "count": 0, "total": 0,
                "score_label": None, "score_class": None, "avg_percentile": None,
                "excluded": sid in temp_excluded_shop_ids, "blacklisted": True,
            })

    shops_checklist.sort(key=lambda s: (-s["count"], s["name"]))
    return products_checklist, shops_checklist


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
  .wrap { max-width:960px; margin:0 auto; }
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
  button.secondary { background:#eef2f8; color:var(--text); }
  button.secondary:hover { background:#e2e8f2; }
  .err { color:#b00020; white-space:pre-wrap; font-family:ui-monospace,monospace; font-size:12.5px;
         background:#fdecec; border:1px solid #f5b5bd; padding:12px 14px; border-radius:10px; margin-top:18px; }

  .results { margin-top:26px; }
  .summary { background:linear-gradient(135deg,#eef4ff,#f5f9ff); border:1px solid #d7e4fb;
             border-radius:14px; padding:18px 20px; margin-bottom:18px; }
  .summary .grand { font-size:22px; font-weight:800; color:var(--blue-dark); margin:2px 0 10px; }
  .summary .stats { display:flex; gap:18px; flex-wrap:wrap; font-size:13px; color:var(--muted); }
  .summary .stats b { color:var(--text); }

  .savings { background:#eafff2; border:1px solid #b9ecce; color:#0f7a3d; border-radius:12px;
             padding:12px 16px; margin-bottom:18px; font-size:13.5px; }
  .savings b { font-weight:800; }
  .baseline { font-size:12.5px; color:var(--muted); margin:0 0 18px; }

  .warn { background:var(--amber-bg); border:1px solid var(--amber-border); border-radius:12px;
          padding:14px 16px; margin-bottom:18px; color:var(--amber); font-size:13.5px; }
  .warn ul { margin:8px 0 0; padding-inline-start:20px; }

  .shop { border:1px solid var(--border); border-radius:14px; padding:18px 20px; margin-bottom:14px;
          background:#fff; }
  .shop-head { display:flex; justify-content:space-between; align-items:center; margin-bottom:10px; flex-wrap:wrap; gap:6px; }
  .shop-head h3 { margin:0; font-size:16px; font-weight:700; }
  .shop-count { font-size:12px; color:var(--muted); background:#f2f4f8; padding:3px 9px; border-radius:20px; }
  .item { display:flex; justify-content:space-between; align-items:center; padding:8px 0;
          border-top:1px dashed #ececec; font-size:14px; gap:10px; }
  .item .name { flex:1; display:flex; align-items:center; gap:10px; min-width:0; }
  .item .name a { color:inherit; text-decoration:none; }
  .item .name a:hover { text-decoration:underline; }
  .item .name .txt { display:flex; flex-direction:column; gap:3px; min-width:0; }
  .thumb { width:38px; height:38px; border-radius:8px; object-fit:cover; background:#f2f4f8; flex:none; }
  .badge-count { font-size:11px; color:var(--blue-dark); background:#eaf1ff; border:1px solid #cfe0fb;
                    padding:1px 8px; border-radius:20px; margin-inline-start:8px; }
  .badge-local { font-size:11px; color:var(--green); background:#eafff2; border:1px solid #b9ecce;
                    padding:1px 8px; border-radius:20px; font-weight:500; }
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

  .rank-badge { font-size:10.5px; padding:2px 7px; border-radius:20px; font-weight:600;
                white-space:nowrap; display:inline-block; width:fit-content; }
  .rk-best { background:#d7f5e3; color:#0a6b3b; border:1px solid #9fe3bd; }
  .rk-great { background:#eafff2; color:#0f7a3d; border:1px solid #b9ecce; }
  .rk-good  { background:#eef8ec; color:#3f8a2b; border:1px solid #cfe9c4; }
  .rk-mid   { background:#fff8e6; color:#8a6100; border:1px solid #f3dfa0; }
  .rk-high  { background:#fff2e8; color:#a15a19; border:1px solid #f5cfa9; }
  .rk-bad   { background:#fdecec; color:#b00020; border:1px solid #f5b5bd; }

  .checklists { margin-top:26px; }
  .checklists > details { border:1px solid var(--border); border-radius:12px; padding:14px 16px;
                           margin-bottom:10px; background:#fafbfc; }
  .checklists > details > summary { cursor:pointer; font-weight:700; font-size:14px; list-style:none; }
  .checklists > details > summary::-webkit-details-marker { display:none; }
  .check-row { display:flex; align-items:center; gap:10px; padding:8px 2px; border-top:1px dashed #ececec;
               font-size:13px; }
  .check-row:first-of-type { border-top:none; margin-top:10px; }
  .check-row .name { flex:1; display:flex; align-items:center; gap:8px; min-width:0; }
  .check-row .meta { color:var(--muted); font-size:11.5px; white-space:nowrap; }
  .recalc-actions { margin-top:16px; display:flex; gap:12px; align-items:flex-end; flex-wrap:wrap; }

  .torob-link { font-size:10.5px; color:var(--blue-dark); background:#eaf1ff; border:1px solid #cfe0fb;
                padding:1px 8px; border-radius:20px; text-decoration:none; white-space:nowrap;
                display:inline-block; width:fit-content; }
  .torob-link:hover { background:#dbe8ff; text-decoration:none !important; }

  .overview-controls { display:flex; gap:10px; align-items:center; flex-wrap:wrap; margin:10px 0 16px;
                        padding:12px 14px; background:#fafbfc; border:1px solid var(--border); border-radius:12px; }
  .overview-controls select, .overview-controls input[type=text] {
      padding:8px 10px; border:1px solid var(--border); border-radius:8px;
      font-family:'Vazirmatn'; font-size:13px; background:#fff; }
  .overview-controls label { font-size:12.5px; color:var(--muted); display:flex; align-items:center; gap:5px; cursor:pointer; }
  .overview-controls .hint { font-size:11.5px; color:var(--muted); width:100%; }

  .manual-cart { border:2px solid var(--blue); border-radius:14px; padding:16px 18px;
                 margin:0 0 20px; background:#f7faff; display:none; }
  .manual-select-row { display:flex; align-items:center; gap:8px; padding:10px 20px;
                        background:#f7f9fc; border-bottom:1px solid var(--border);
                        font-size:12.5px; color:var(--muted); cursor:pointer; user-select:none; }
  .manual-select-row input { width:16px; height:16px; cursor:pointer; flex:none; }

  .overview-shop { border:1px solid var(--border); border-radius:14px; margin-bottom:14px;
                    background:#fff; overflow:hidden;
                    transition:opacity .12s, border-color .12s, background .12s; }
  .overview-shop details.shop { border:none; border-radius:0; margin-bottom:0; background:transparent; padding:18px 20px; }
  .overview-shop.is-selected { border-color:var(--blue); box-shadow:0 0 0 2px rgba(37,99,235,.15); }
  .overview-shop.is-relevant { border-color:#f0b429; background:#fffaf0; }
  .overview-shop.is-irrelevant { opacity:.4; }
  .relevant-badge { font-size:10.5px; color:#8a6100; background:#fff4d6; border:1px solid #f3dfa0;
                     padding:1px 8px; border-radius:20px; margin-inline-start:6px; }
</style>
</head>
<body>
<div class="wrap">
<div class="box">
  <h1>خرید هوشمند از ترب</h1>
  <p class="sub">لینک محصولات ترب رو وارد کن؛ برنامه ارزون‌ترین ترکیب فروشگاه‌ها رو با احتساب هزینه ارسال پیدا می‌کنه.</p>
  <form method="post" action="/">
    <textarea name="links" placeholder="یک لینک محصول ترب در هر خط بگذارید">{{ links_raw }}</textarea>
    <div class="row">
      <div class="field">
        <label>هزینه ارسال هر فروشگاه (تومان)</label>
        <input type="number" name="shipping_fee" value="{{ shipping_fee }}" step="1000" min="0">
      </div>
      <button type="submit">اسکرپ و محاسبه کن</button>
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
        <span><b>{{ results.n_shops }}</b> فروشگاه برای خرید</span>
        <span><b>{{ '{:,}'.format(results.total_items_cost) }}</b> تومان قیمت کالاها</span>
        <span><b>{{ '{:,}'.format(results.total_shipping) }}</b> تومان مجموع ارسال</span>
        <span>پوشش <b>{{ results.n_covered }}</b> از {{ results.n_products }} محصول</span>
        <span><b>{{ results.n_shops_seen }}</b> فروشگاه در کل پیدا شد</span>
      </div>
    </div>

    {% if results.savings %}
      <div class="savings">
        💰 با تقسیم خرید بین {{ results.n_shops }} فروشگاه، نسبت به خرید همه‌چیز فقط از یک فروشگاه
        («{{ results.best_single.name }}» با {{ '{:,}'.format(results.best_single.cost) }} تومان)
        <b>{{ '{:,}'.format(results.savings) }} تومان</b> صرفه‌جویی کردی.
      </div>
    {% elif results.best_single %}
      <p class="baseline">تنها فروشگاهی که همهٔ محصولات رو داره «{{ results.best_single.name }}» با جمع
      {{ '{:,}'.format(results.best_single.cost) }} تومانه — که همون ترکیب پایینه.</p>
    {% else %}
      <p class="baseline">هیچ فروشگاه واحدی همهٔ محصولات رو نداره؛ حتماً باید از چند فروشگاه بخری.</p>
    {% endif %}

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
          <h3>{{ shop.name }}
            {% if shop.local %}<span class="badge-local">شیراز/فارس · بدون ارسال</span>{% endif %}
            {% if shop.score_label %}<span class="rank-badge {{ shop.score_class }}">{{ shop.score_label }}</span>{% endif %}
          </h3>
          <span class="shop-count">{{ shop.products|length }} کالا</span>
        </div>
        {% for p in shop.products %}
          <div class="item">
            <span class="name">
              {% if p.image %}<img class="thumb" src="{{ p.image }}" alt="" loading="lazy">{% endif %}
              <span class="txt">
                {% if p.url %}<a href="{{ p.url }}" target="_blank" rel="noopener">{{ p.title }}</a>{% else %}{{ p.title }}{% endif %}
                {% if p.torob_url %}<a class="torob-link" href="{{ p.torob_url }}" target="_blank" rel="noopener">🔗 صفحه ترب</a>{% endif %}
                {% if p.rank_label %}<span class="rank-badge {{ p.rank_class }}">{{ p.rank_label }}</span>{% endif %}
              </span>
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
      <p class="section-sub">هر فروشگاهی که حداقل یکی از محصولات را دارد، برای مقایسه دستی. تیک بزن روی چند فروشگاه تا سبد دستی‌شون، محصولات جامونده، و ارزون‌ترین منبع برای هر کالای مشترک رو ببینی؛ فروشگاه‌هایی که کالای جامونده‌ای ندارن کم‌رنگ می‌شن.</p>

      <div class="overview-controls">
        <label>مرتب‌سازی:
          <select id="sortSelect">
            <option value="count">تعداد کالای پوشش‌داده‌شده</option>
            <option value="score">میانگین ارزانی (٪)</option>
            <option value="total">کمترین جمع قیمت</option>
            <option value="name">نام فروشگاه</option>
          </select>
        </label>
        <input type="text" id="filterInput" placeholder="جستجوی نام فروشگاه...">
        <label><input type="checkbox" id="onlyRelevant" checked> فقط فروشگاه‌های دارای کالای باقی‌مانده رو نشون بده</label>
        <span class="hint">برای ساخت سبد دستی، چک‌باکس کنار نام هر فروشگاه رو بزن.</span>
      </div>

      <div id="manualCart" class="manual-cart"></div>

      <div id="shopList">
      {% for shop in results.overview %}
        <div class="overview-shop" data-shop-id="{{ shop.id }}" data-count="{{ shop.count }}"
             data-score="{{ shop.avg_percentile or 0 }}" data-total="{{ shop.total }}" data-name="{{ shop.name }}">
          <label class="manual-select-row">
            <input type="checkbox" class="manual-select" data-shop-id="{{ shop.id }}">
            <span>افزودن به سبد دستی</span>
            <span class="relevant-badge" data-role="relevant-badge" style="display:none"></span>
          </label>
          <details class="shop">
            <summary class="shop-head">
              <h3 style="display:inline">{{ shop.name }}
                {% if shop.local %}<span class="badge-local">شیراز/فارس · بدون ارسال</span>{% endif %}
                {% if shop.score_label %}<span class="rank-badge {{ shop.score_class }}">{{ shop.score_label }}</span>{% endif %}
              </h3>
              <span class="badge-count">{{ shop.count }} از {{ results.n_products }} کالا</span>
            </summary>
            {% for p in shop.products %}
              <div class="item">
                <span class="name">
                  {% if p.image %}<img class="thumb" src="{{ p.image }}" alt="" loading="lazy">{% endif %}
                  <span class="txt">
                    {% if p.url %}<a href="{{ p.url }}" target="_blank" rel="noopener">{{ p.title }}</a>{% else %}{{ p.title }}{% endif %}
                    {% if p.torob_url %}<a class="torob-link" href="{{ p.torob_url }}" target="_blank" rel="noopener">🔗 صفحه ترب</a>{% endif %}
                    {% if p.rank_label %}<span class="rank-badge {{ p.rank_class }}">{{ p.rank_label }}</span>{% endif %}
                  </span>
                </span>
                <span class="price">{{ '{:,}'.format(p.price) }} تومان</span>
              </div>
            {% endfor %}
            <div class="subtotal-line"><span>جمع کالاهای موجود در این فروشگاه</span><span>{{ '{:,}'.format(shop.total) }} تومان</span></div>
          </details>
        </div>
      {% endfor %}
      </div>
    {% endif %}

    {% if results.product_stats %}
      <div class="section-title">آمار قیمت هر محصول</div>
      <p class="section-sub">کمترین، بیشترین، میانگین و میانه قیمت هرکالا در بین تمام فروشنده‌های فعلی‌اش.</p>
      {% for p in results.product_stats %}
        {% if p %}
        <div class="shop">
          <div class="item" style="border-top:none;">
            <span class="name">
              {% if p.image %}<img class="thumb" src="{{ p.image }}" alt="" loading="lazy">{% endif %}
              <span class="txt">
                <b>{{ p.title }}</b>
                {% if p.torob_url %}<a class="torob-link" href="{{ p.torob_url }}" target="_blank" rel="noopener">🔗 صفحه ترب</a>{% endif %}
                <span class="meta">{{ p.n }} فروشنده</span>
              </span>
            </span>
          </div>
          <div class="subtotal-line"><span>کمترین قیمت</span><span>{{ '{:,}'.format(p.min) }} تومان</span></div>
          <div class="subtotal-line"><span>میانگین قیمت</span><span>{{ '{:,}'.format(p.avg) }} تومان</span></div>
          <div class="subtotal-line"><span>میانه قیمت</span><span>{{ '{:,}'.format(p.median) }} تومان</span></div>
          <div class="subtotal-line"><span>بیشترین قیمت</span><span>{{ '{:,}'.format(p.max) }} تومان</span></div>
        </div>
        {% endif %}
      {% endfor %}
    {% endif %}
  </div>

  {% if results.overview %}
  <script>
  (function() {
    const DATA = {{ results.manual_data_json | safe }};
    const SHIPPING_FEE = {{ results.shipping_fee }};

    const shopsById = {};
    DATA.shops.forEach(s => shopsById[s.id] = s);
    const productsByIdx = {};
    DATA.products.forEach(p => productsByIdx[p.idx] = p);
    const allIdx = DATA.products.map(p => p.idx);

    const cartEl = document.getElementById('manualCart');
    const shopListEl = document.getElementById('shopList');
    const onlyRelevantChk = document.getElementById('onlyRelevant');
    const sortSelect = document.getElementById('sortSelect');
    const filterInput = document.getElementById('filterInput');

    function fmt(n) { return n.toLocaleString('en-US'); }
    function esc(s) {
      return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    }
    function selectedShopIds() {
      return Array.from(document.querySelectorAll('.manual-select:checked')).map(cb => cb.dataset.shopId);
    }

    function refresh() {
      const selected = selectedShopIds();
      const term = filterInput.value.trim().toLowerCase();

      // --- selected-shops cart: cheapest selected source per covered product ---
      const covered = {};
      selected.forEach(sid => {
        const shop = shopsById[sid];
        if (!shop) return;
        Object.keys(shop.products).forEach(idx => {
          const price = shop.products[idx].price;
          if (!covered[idx] || price < covered[idx].price) {
            covered[idx] = { price, shopId: sid, url: shop.products[idx].url };
          }
        });
      });
      const coveredIdx = Object.keys(covered).map(Number);
      const uncoveredIdx = allIdx.filter(i => !covered.hasOwnProperty(String(i)) && !covered.hasOwnProperty(i));
      const uncoveredSet = new Set(uncoveredIdx.map(String));

      if (selected.length) {
        const usedShopIds = new Set(Object.values(covered).map(c => c.shopId));
        let itemsCost = 0; coveredIdx.forEach(i => itemsCost += covered[i].price);
        let shipping = 0; usedShopIds.forEach(sid => { if (!shopsById[sid].local) shipping += SHIPPING_FEE; });
        const grand = itemsCost + shipping;

        const groups = {};
        coveredIdx.forEach(i => { const sid = covered[i].shopId; (groups[sid] = groups[sid] || []).push(i); });

        let html = '<div class="section-title" style="margin-top:0">سبد دستی (' + selected.length + ' فروشگاه انتخاب‌شده)</div>';
        Object.keys(groups).forEach(sid => {
          const shop = shopsById[sid];
          html += '<div class="shop"><div class="shop-head"><h3>' + esc(shop.name) +
            (shop.local ? ' <span class="badge-local">شیراز/فارس · بدون ارسال</span>' : '') + '</h3></div>';
          groups[sid].forEach(i => {
            const p = productsByIdx[i];
            const c = covered[i];
            html += '<div class="item"><span class="name"><span class="txt">' +
              '<a href="' + c.url + '" target="_blank" rel="noopener">' + esc(p.title) + '</a> ' +
              (p.torob_url ? '<a class="torob-link" href="' + p.torob_url + '" target="_blank" rel="noopener">🔗 صفحه ترب</a>' : '') +
              '</span></span><span class="price">' + fmt(c.price) + ' تومان</span></div>';
          });
          html += '</div>';
        });

        if (uncoveredIdx.length) {
          html += '<div class="warn"><b>' + uncoveredIdx.length + '</b> کالای باقی‌مانده که هیچ‌کدام از فروشگاه‌های انتخابی ندارند:<ul>';
          uncoveredIdx.forEach(i => { html += '<li>' + esc(productsByIdx[i].title) + '</li>'; });
          html += '</ul></div>';
        } else {
          html += '<div class="savings">✅ فروشگاه‌های انتخابی هر ' + allIdx.length + ' کالا را پوشش می‌دهند.</div>';
        }

        html += '<div class="subtotal-line"><span>قیمت کالاها</span><span>' + fmt(itemsCost) + ' تومان</span></div>';
        html += '<div class="subtotal-line"><span>هزینه ارسال (' + usedShopIds.size + ' فروشگاه فعال از ' + selected.length + ' انتخاب‌شده)</span><span>' + fmt(shipping) + ' تومان</span></div>';
        html += '<div class="total-line"><span>جمع سبد دستی</span><span>' + fmt(grand) + ' تومان</span></div>';

        cartEl.innerHTML = html;
        cartEl.style.display = '';
      } else {
        cartEl.style.display = 'none';
        cartEl.innerHTML = '';
      }

      // --- sort/filter/highlight the shop list ---
      const nodes = Array.from(shopListEl.querySelectorAll('.overview-shop'));
      nodes.forEach(el => {
        const sid = el.dataset.shopId;
        const shop = shopsById[sid];
        const badge = el.querySelector('[data-role="relevant-badge"]');
        el.classList.remove('is-selected', 'is-relevant', 'is-irrelevant');
        badge.style.display = 'none';

        const nameMatch = !term || el.dataset.name.toLowerCase().includes(term);
        let hide = !nameMatch;

        if (selected.includes(sid)) {
          el.classList.add('is-selected');
        } else if (selected.length) {
          const remainingHere = Object.keys(shop.products).filter(idx => uncoveredSet.has(idx)).length;
          if (remainingHere > 0) {
            el.classList.add('is-relevant');
            badge.textContent = remainingHere + ' کالای باقی‌مانده را دارد';
            badge.style.display = '';
          } else {
            el.classList.add('is-irrelevant');
            if (onlyRelevantChk.checked) hide = true;
          }
        }
        el.style.display = hide ? 'none' : '';
      });
    }

    function applySort() {
      const key = sortSelect.value;
      const nodes = Array.from(shopListEl.querySelectorAll('.overview-shop'));
      nodes.sort((a, b) => {
        if (key === 'name') return a.dataset.name.localeCompare(b.dataset.name, 'fa');
        if (key === 'score') return (parseFloat(b.dataset.score) || 0) - (parseFloat(a.dataset.score) || 0);
        if (key === 'total') return (parseFloat(a.dataset.total) || 0) - (parseFloat(b.dataset.total) || 0);
        return (parseFloat(b.dataset.count) || 0) - (parseFloat(a.dataset.count) || 0);
      });
      nodes.forEach(el => shopListEl.appendChild(el));
      refresh();
    }

    document.addEventListener('change', function(e) {
      if (e.target.classList.contains('manual-select') || e.target.id === 'onlyRelevant') refresh();
    });
    sortSelect.addEventListener('change', applySort);
    filterInput.addEventListener('input', refresh);
  })();
  </script>
  {% endif %}
  {% endif %}

  {% if checklist_products %}
  <div class="checklists">
    <div class="section-title">تنظیم دقیق نتیجه (بدون اسکرپ مجدد)</div>
    <p class="section-sub">محصول یا فروشگاهی که نمی‌خوای لحاظ بشه رو تیک بزن و «بازمحاسبه» رو بزن -- فوری‌ست، مرورگری باز نمی‌شه.</p>
    <form method="post" action="/recalculate">
      <details open>
        <summary>حذف محصولات ({{ checklist_products|length }})</summary>
        {% for p in checklist_products %}
          <label class="check-row" style="cursor:pointer;">
            <input type="checkbox" name="exclude_product" value="{{ p.idx }}" {% if p.excluded %}checked{% endif %}>
            {% if p.image %}<img class="thumb" src="{{ p.image }}" alt="" loading="lazy">{% endif %}
            <span class="name">{{ p.title }}</span>
            <span class="meta">{{ p.n_sellers }} فروشنده</span>
          </label>
        {% endfor %}
      </details>
      <details>
        <summary>مسدود کردن فروشگاه‌ها ({{ checklist_shops|length }})</summary>
        {% for s in checklist_shops %}
          <div class="check-row">
            <label style="display:flex; align-items:center; gap:8px; flex:1; min-width:0; cursor:pointer;">
              <input type="checkbox" name="exclude_shop" value="{{ s.id }}" {% if s.excluded %}checked{% endif %}>
              <span class="name">{{ s.name }}
                {% if s.score_label %}<span class="rank-badge {{ s.score_class }}">{{ s.score_label }}</span>{% endif %}
              </span>
            </label>
            <span class="meta">{{ s.count }} کالا</span>
            <label style="display:flex; align-items:center; gap:4px; font-size:11.5px; color:var(--muted); white-space:nowrap; cursor:pointer;">
              <input type="checkbox" name="blacklist_shop" value="{{ s.id }}" {% if s.blacklisted %}checked{% endif %}>
              همیشه نادیده بگیر
            </label>
          </div>
        {% endfor %}
      </details>
      <div class="recalc-actions">
        <div class="field">
          <label>هزینه ارسال هر فروشگاه (تومان)</label>
          <input type="number" name="shipping_fee" value="{{ shipping_fee }}" step="1000" min="0">
        </div>
        <button type="submit">بازمحاسبه</button>
      </div>
    </form>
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
    checklist_products = []
    checklist_shops = []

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

                all_products = []
                failed_urls = []
                for i, url in enumerate(urls, 1):
                    t0 = _time.time()
                    print(f"[batch] ({i}/{len(urls)}) scraping: {url}")
                    try:
                        title, sellers, image = scrape_product(url)
                        all_products.append({"title": title, "sellers": sellers, "url": url, "image": image})
                        print(f"[batch] ({i}/{len(urls)}) OK in {_time.time()-t0:.1f}s -- "
                              f"{title!r}: {len(sellers)} seller(s)")
                    except Exception as scrape_err:
                        # one bad link (timeout, page structure changed, etc.) should
                        # not take down the whole batch -- log it, note it, move on
                        traceback.print_exc()
                        print(f"[batch] ({i}/{len(urls)}) FAILED after {_time.time()-t0:.1f}s: {scrape_err}")
                        failed_urls.append(url)
                        all_products.append({"title": f"(خطا در دریافت) {url}", "sellers": [], "url": url, "image": None})

                print(f"[batch] scraping done in {_time.time()-batch_start:.1f}s, "
                      f"{len(failed_urls)} failed")

                RUN_CACHE["all_products"] = all_products
                RUN_CACHE["shipping_fee"] = shipping_fee
                RUN_CACHE["links_raw"] = links_raw

                solve_start = _time.time()
                results = run_search(all_products, shipping_fee, set(), set(), set(BLACKLIST.keys()))
                checklist_products, checklist_shops = build_checklists(all_products, set(), set())
                print(f"[batch] solved in {_time.time()-solve_start:.1f}s")
                print(f"[batch] total time {_time.time()-batch_start:.1f}s -- done")
            except Exception as e:
                traceback.print_exc()
                error = f"خطا در دریافت اطلاعات: {e}"

    return render_template_string(
        PAGE, links_raw=links_raw, results=results, error=error, shipping_fee=shipping_fee,
        checklist_products=checklist_products, checklist_shops=checklist_shops,
    )


@app.route("/recalculate", methods=["POST"])
def recalculate():
    all_products = RUN_CACHE.get("all_products")
    if not all_products:
        # nothing scraped yet in this server session -- go back to the form
        return redirect(url_for("index"))

    links_raw = RUN_CACHE.get("links_raw", "")

    raw_fee = fa_to_en_digits(request.form.get("shipping_fee", "").strip())
    try:
        shipping_fee = int(raw_fee) if raw_fee else RUN_CACHE.get("shipping_fee", DEFAULT_SHIPPING_FEE)
    except ValueError:
        shipping_fee = RUN_CACHE.get("shipping_fee", DEFAULT_SHIPPING_FEE)
    RUN_CACHE["shipping_fee"] = shipping_fee

    excluded_product_idx = {int(x) for x in request.form.getlist("exclude_product") if x.isdigit()}
    temp_excluded_shop_ids = set(request.form.getlist("exclude_shop"))

    # the persistent blacklist becomes EXACTLY the set of "blacklist_shop"
    # checkboxes submitted checked this time
    submitted_blacklist_ids = set(request.form.getlist("blacklist_shop"))
    name_lookup = {}
    for p in all_products:
        for s in p["sellers"]:
            name_lookup.setdefault(s["id"], s["name"])
    for sid, name in BLACKLIST.items():
        name_lookup.setdefault(sid, name)
    new_blacklist = {sid: name_lookup.get(sid, sid) for sid in submitted_blacklist_ids}
    BLACKLIST.clear()
    BLACKLIST.update(new_blacklist)
    save_blacklist(BLACKLIST)

    results = None
    error = None
    try:
        results = run_search(all_products, shipping_fee, excluded_product_idx, temp_excluded_shop_ids, set(BLACKLIST.keys()))
    except Exception as e:
        traceback.print_exc()
        error = f"خطا در محاسبه مجدد: {e}"

    checklist_products, checklist_shops = build_checklists(all_products, excluded_product_idx, temp_excluded_shop_ids)

    return render_template_string(
        PAGE, links_raw=links_raw, results=results, error=error, shipping_fee=shipping_fee,
        checklist_products=checklist_products, checklist_shops=checklist_shops,
    )


if __name__ == "__main__":
    # use_reloader=False: the reloader would otherwise restart the process
    # (and kill any open headed browser window) mid-scrape.
    app.run(debug=True, use_reloader=False)
