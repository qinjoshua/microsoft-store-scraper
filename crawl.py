"""
Microsoft Store Crawler

Discovers apps from the Microsoft Store and checks their platform
compatibility, with a focus on finding Windows 8 / 8.1 / RT apps.

Discovery strategies:
  1. Reco API   – Browse ranked lists across all categories
  2. Search API – Alphabetical / keyword search for broader coverage

All results are persisted to a local SQLite database (`store_crawl.db`)
so the crawl is resumable and results are queryable.

Usage:
    py crawl.py                  # Run full crawl (discover + analyze)
    py crawl.py --discover-only  # Only discover product IDs
    py crawl.py --analyze-only   # Only analyze already-discovered IDs
    py crawl.py --stats          # Print crawl statistics
"""

import argparse
import json
import logging
import os
import sqlite3
import sys
import time

import requests

from main import (
    decode_version,
    version_str,
    friendly_os_name,
    WIN8_PLATFORM_NAMES,
)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

DB_PATH = os.path.join(os.path.dirname(__file__), "store_crawl.db")

RECO_URL = "https://apps.microsoft.com/api/Reco/GetComputedProductsList"
SEARCH_URL = "https://storeedgefd.dsx.mp.microsoft.com/v9.0/search"
DISPLAYCATALOG_URL = "https://displaycatalog.mp.microsoft.com/v7.0/products"

HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "application/json",
}

# Delay between API calls (seconds) to be polite
REQUEST_DELAY = 0.5

# DisplayCatalog supports up to ~20 IDs per batch request
BATCH_SIZE = 20

RECO_LIST_NAMES = [
    "TopFree", "TopPaid", "New", "BestRated",
    "MostPopular", "Featured", "Collection",
]

RECO_CATEGORIES = [
    "AllProducts", "Productivity", "Entertainment", "Education",
    "Lifestyle", "Social", "PhotoAndVideo", "Music",
    "Sports", "Kids", "Books", "Business",
    "Shopping", "Travel", "HealthAndFitness", "FoodAndDining",
    "News", "Finance", "Weather", "Navigation",
    "Government", "Security",
    "Developer tools", "Utilities %26 tools",
]

# Single characters + 2-char combos for search-based discovery
SEARCH_QUERIES = list("abcdefghijklmnopqrstuvwxyz0123456789")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("crawl")


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

def init_db(db_path: str = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS products (
            product_id   TEXT PRIMARY KEY,
            title        TEXT,
            publisher    TEXT,
            category     TEXT,
            source       TEXT,
            discovered   TEXT DEFAULT (datetime('now')),
            analyzed     INTEGER DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS platforms (
            product_id    TEXT,
            platform_name TEXT,
            min_version   TEXT,
            max_tested    TEXT,
            architectures TEXT,
            friendly_os   TEXT,
            FOREIGN KEY (product_id) REFERENCES products(product_id)
        );

        CREATE TABLE IF NOT EXISTS compatibility (
            product_id      TEXT PRIMARY KEY,
            win8_compat     INTEGER DEFAULT 0,
            win81_compat    INTEGER DEFAULT 0,
            rt_compat       INTEGER DEFAULT 0,
            has_fulfillment INTEGER DEFAULT 0,
            product_kind    TEXT,
            product_family  TEXT,
            FOREIGN KEY (product_id) REFERENCES products(product_id)
        );

        CREATE TABLE IF NOT EXISTS crawl_state (
            key   TEXT PRIMARY KEY,
            value TEXT
        );
    """)
    conn.commit()
    return conn


def upsert_product(conn: sqlite3.Connection, product_id: str, title: str = "",
                    publisher: str = "", category: str = "", source: str = ""):
    conn.execute("""
        INSERT INTO products (product_id, title, publisher, category, source)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(product_id) DO UPDATE SET
            title     = CASE WHEN excluded.title != '' THEN excluded.title ELSE products.title END,
            publisher = CASE WHEN excluded.publisher != '' THEN excluded.publisher ELSE products.publisher END,
            category  = CASE WHEN excluded.category != '' THEN excluded.category ELSE products.category END
    """, (product_id, title, publisher, category, source))


def get_crawl_state(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM crawl_state WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def set_crawl_state(conn: sqlite3.Connection, key: str, value: str):
    conn.execute(
        "INSERT OR REPLACE INTO crawl_state (key, value) VALUES (?, ?)",
        (key, value),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Discovery — Reco API
# ---------------------------------------------------------------------------

def discover_reco(conn: sqlite3.Connection):
    """Browse all Reco list × category combinations to discover product IDs."""
    total_new = 0
    combos = [(ln, cat) for ln in RECO_LIST_NAMES for cat in RECO_CATEGORIES]
    log.info(f"Reco discovery: {len(combos)} list×category combos")

    for i, (list_name, category) in enumerate(combos):
        state_key = f"reco:{list_name}:{category}"
        if get_crawl_state(conn, state_key) == "done":
            continue

        page = 1
        discovered = 0
        while True:
            params = {
                "gl": "US",
                "hl": "en-us",
                "listName": list_name,
                "pgNo": str(page),
                "noItems": "25",
                "filteredCategories": category,
                "mediaType": "apps",
            }
            try:
                resp = requests.get(RECO_URL, params=params,
                                    headers=HTTP_HEADERS, timeout=15)
                if resp.status_code != 200:
                    break
                data = resp.json()
            except (requests.RequestException, ValueError):
                break

            products = data.get("productsList", [])
            if not products:
                break

            for p in products:
                pid = p.get("productId", "")
                if not pid:
                    continue
                upsert_product(
                    conn, pid,
                    title=p.get("title", ""),
                    publisher=p.get("publisherName", ""),
                    category=category,
                    source="reco",
                )
                discovered += 1

            conn.commit()
            has_more = data.get("hasMorePages", False)
            if not has_more:
                break
            page += 1
            time.sleep(REQUEST_DELAY)

        total_new += discovered
        set_crawl_state(conn, state_key, "done")

        if discovered > 0:
            log.info(f"  [{i+1}/{len(combos)}] {list_name}/{category}: {discovered} products")

        time.sleep(REQUEST_DELAY)

    log.info(f"Reco discovery complete. Total products found this run: {total_new}")


# ---------------------------------------------------------------------------
# Discovery — Search API
# ---------------------------------------------------------------------------

def discover_search(conn: sqlite3.Connection):
    """Search with single-character queries and follow pagination."""
    total_new = 0
    log.info(f"Search discovery: {len(SEARCH_QUERIES)} queries")

    for qi, query in enumerate(SEARCH_QUERIES):
        state_key = f"search:{query}"
        if get_crawl_state(conn, state_key) == "done":
            continue

        discovered = 0
        search_params = {
            "market": "US",
            "locale": "en-us",
            "deviceFamily": "Windows.Desktop",
            "query": query,
            "mediaType": "apps",
            "count": "25",
        }

        next_url = None
        page = 0
        max_pages = 40  # safety limit per query

        while page < max_pages:
            try:
                if next_url:
                    full_url = f"https://storeedgefd.dsx.mp.microsoft.com{next_url}"
                    resp = requests.get(full_url, headers=HTTP_HEADERS, timeout=15)
                else:
                    resp = requests.get(SEARCH_URL, params=search_params,
                                        headers=HTTP_HEADERS, timeout=15)
                if resp.status_code != 200:
                    break
                data = resp.json()
            except (requests.RequestException, ValueError):
                break

            payload = data.get("Payload", {})
            results = payload.get("SearchResults", [])
            if not results:
                break

            for r in results:
                pid = r.get("ProductId", "")
                if not pid:
                    continue
                upsert_product(
                    conn, pid,
                    title=r.get("Title", ""),
                    source="search",
                )
                discovered += 1

            conn.commit()

            next_url = payload.get("NextUri")
            if not next_url:
                break
            page += 1
            time.sleep(REQUEST_DELAY)

        total_new += discovered
        set_crawl_state(conn, state_key, "done")

        if discovered > 0:
            log.info(f"  [{qi+1}/{len(SEARCH_QUERIES)}] query='{query}': {discovered} products")

        time.sleep(REQUEST_DELAY)

    log.info(f"Search discovery complete. Total products found this run: {total_new}")


# ---------------------------------------------------------------------------
# Analysis — batch-query DisplayCatalog for platform compatibility
# ---------------------------------------------------------------------------

def analyze_products(conn: sqlite3.Connection):
    """Look up platform compatibility for all un-analyzed products."""
    rows = conn.execute(
        "SELECT product_id FROM products WHERE analyzed = 0 AND product_id LIKE '9%'"
    ).fetchall()
    pending_ids = [r[0] for r in rows]
    log.info(f"Analysis: {len(pending_ids)} un-analyzed 9-prefix products")

    # XP-prefix products can't be batch-queried via DisplayCatalog
    xp_rows = conn.execute(
        "SELECT product_id FROM products WHERE analyzed = 0 AND product_id NOT LIKE '9%'"
    ).fetchall()
    if xp_rows:
        log.info(f"  Skipping {len(xp_rows)} non-9-prefix IDs (no detailed platform data available)")
        for r in xp_rows:
            conn.execute("UPDATE products SET analyzed = 1 WHERE product_id = ?", (r[0],))
        conn.commit()

    total = len(pending_ids)
    for batch_start in range(0, total, BATCH_SIZE):
        batch = pending_ids[batch_start:batch_start + BATCH_SIZE]
        batch_num = batch_start // BATCH_SIZE + 1
        total_batches = (total + BATCH_SIZE - 1) // BATCH_SIZE

        try:
            ids_str = ",".join(batch)
            params = {
                "bigIds": ids_str,
                "market": "US",
                "languages": "en-us",
                "MS-CV": "DGU1mcuYo0WMMp+F.1",
            }
            resp = requests.get(DISPLAYCATALOG_URL, params=params, timeout=30)
            resp.raise_for_status()
            data = resp.json()
        except (requests.RequestException, ValueError) as e:
            log.warning(f"  Batch {batch_num} failed: {e}")
            time.sleep(2)
            continue

        products = data.get("Products", [])
        returned_ids = set()

        for product in products:
            pid = product.get("ProductId", "")
            returned_ids.add(pid)
            _analyze_one_product(conn, pid, product)

        # Mark IDs that weren't returned (delisted?) as analyzed
        for pid in batch:
            if pid not in returned_ids:
                conn.execute("UPDATE products SET analyzed = 1 WHERE product_id = ?", (pid,))
                conn.execute("""
                    INSERT OR IGNORE INTO compatibility (product_id) VALUES (?)
                """, (pid,))

        conn.commit()

        if batch_num % 10 == 0 or batch_num == total_batches:
            win8_count = conn.execute(
                "SELECT COUNT(*) FROM compatibility WHERE win8_compat = 1 OR win81_compat = 1"
            ).fetchone()[0]
            log.info(
                f"  Batch {batch_num}/{total_batches} done. "
                f"Win8/8.1 apps found so far: {win8_count}"
            )

        time.sleep(REQUEST_DELAY)

    log.info("Analysis complete.")


def _analyze_one_product(conn: sqlite3.Connection, pid: str, product: dict):
    """Analyze a single product from a DisplayCatalog response."""
    title = ""
    loc_props = product.get("LocalizedProperties", [])
    if loc_props:
        title = loc_props[0].get("ProductTitle", "")

    product_kind = product.get("ProductKind", "")
    product_family = product.get("ProductFamily", "")

    # Check if it has fulfillment data (downloadable via WU)
    has_fulfillment = 0
    for dsa in product.get("DisplaySkuAvailabilities", []):
        fd = dsa.get("Sku", {}).get("Properties", {}).get("FulfillmentData")
        if fd:
            if isinstance(fd, str):
                try:
                    fd = json.loads(fd)
                except ValueError:
                    fd = {}
            if fd.get("WuCategoryId"):
                has_fulfillment = 1
                break

    win8 = False
    win81 = False
    rt = False

    # Walk packages for platform dependencies
    for dsa in product.get("DisplaySkuAvailabilities", []):
        sku = dsa.get("Sku", {})
        packages = sku.get("Properties", {}).get("Packages", [])
        for pkg in packages:
            pkg_archs = set(pkg.get("Architectures", []))
            for dep in pkg.get("PlatformDependencies", []):
                pname = dep.get("PlatformName", "")
                min_ver = dep.get("MinVersion", 0)
                max_tested = dep.get("MaxTested", 0)
                min_decoded = decode_version(min_ver)

                # Insert platform record
                conn.execute("""
                    INSERT INTO platforms (product_id, platform_name, min_version,
                                          max_tested, architectures, friendly_os)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, (
                    pid, pname, version_str(min_ver), version_str(max_tested),
                    ",".join(sorted(pkg_archs)),
                    friendly_os_name(min_decoded[0], min_decoded[1]),
                ))

                if pname in WIN8_PLATFORM_NAMES:
                    if min_decoded[:2] <= (6, 2):
                        win8 = True
                    if min_decoded[:2] <= (6, 3):
                        win81 = True
                    if "arm" in pkg_archs or "ARM" in pkg_archs:
                        rt = True

    # Update product record
    if title:
        conn.execute("UPDATE products SET title = ?, analyzed = 1 WHERE product_id = ?",
                      (title, pid))
    else:
        conn.execute("UPDATE products SET analyzed = 1 WHERE product_id = ?", (pid,))

    conn.execute("""
        INSERT OR REPLACE INTO compatibility
            (product_id, win8_compat, win81_compat, rt_compat,
             has_fulfillment, product_kind, product_family)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (pid, int(win8), int(win81), int(rt),
          has_fulfillment, product_kind, product_family))


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

def print_stats(conn: sqlite3.Connection):
    total = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
    analyzed = conn.execute("SELECT COUNT(*) FROM products WHERE analyzed = 1").fetchone()[0]
    win8 = conn.execute("SELECT COUNT(*) FROM compatibility WHERE win8_compat = 1").fetchone()[0]
    win81 = conn.execute("SELECT COUNT(*) FROM compatibility WHERE win81_compat = 1").fetchone()[0]
    rt = conn.execute("SELECT COUNT(*) FROM compatibility WHERE rt_compat = 1").fetchone()[0]
    downloadable = conn.execute(
        "SELECT COUNT(*) FROM compatibility WHERE has_fulfillment = 1 AND (win8_compat = 1 OR win81_compat = 1)"
    ).fetchone()[0]

    print(f"\n{'=' * 55}")
    print(f"  Microsoft Store Crawl Statistics")
    print(f"{'=' * 55}")
    print(f"  Total products discovered:   {total:>6}")
    print(f"  Products analyzed:           {analyzed:>6}")
    print(f"  Pending analysis:            {total - analyzed:>6}")
    print(f"{'─' * 55}")
    print(f"  Windows 8 compatible:        {win8:>6}")
    print(f"  Windows 8.1 compatible:      {win81:>6}")
    print(f"  Windows RT compatible:       {rt:>6}")
    print(f"  Downloadable (UWP + Win8):   {downloadable:>6}")
    print(f"{'=' * 55}")

    if win8 or win81:
        print(f"\n  Top Windows 8/8.1 apps:")
        rows = conn.execute("""
            SELECT p.product_id, p.title, p.publisher,
                   c.win8_compat, c.win81_compat, c.rt_compat, c.has_fulfillment
            FROM compatibility c
            JOIN products p ON c.product_id = p.product_id
            WHERE c.win8_compat = 1 OR c.win81_compat = 1
            ORDER BY p.title
            LIMIT 30
        """).fetchall()
        for r in rows:
            flags = []
            if r[3]: flags.append("Win8")
            if r[4]: flags.append("Win8.1")
            if r[5]: flags.append("RT")
            if r[6]: flags.append("DL")
            flag_str = ",".join(flags)
            print(f"    {r[0]:14s}  [{flag_str:16s}]  {r[1] or '(untitled)'}")
    print()


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Microsoft Store Crawler")
    parser.add_argument("--discover-only", action="store_true",
                        help="Only discover product IDs, skip analysis")
    parser.add_argument("--analyze-only", action="store_true",
                        help="Only analyze already-discovered products")
    parser.add_argument("--stats", action="store_true",
                        help="Print crawl statistics and exit")
    parser.add_argument("--db", default=DB_PATH,
                        help="Path to SQLite database")
    args = parser.parse_args()

    conn = init_db(args.db)

    if args.stats:
        print_stats(conn)
        conn.close()
        return

    if not args.analyze_only:
        log.info("=== Phase 1: Discovery ===")
        discover_reco(conn)
        discover_search(conn)

        total = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
        log.info(f"Total unique products in database: {total}")

    if not args.discover_only:
        log.info("=== Phase 2: Analysis ===")
        analyze_products(conn)
        print_stats(conn)

    conn.close()


if __name__ == "__main__":
    main()
