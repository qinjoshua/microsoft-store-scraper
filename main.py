"""
Microsoft Store Platform Compatibility Checker

Queries the Microsoft Store APIs to determine what platforms a given app
supports, with a focus on identifying Windows 8 / 8.1 / RT compatibility.

Usage:
    py main.py <productId>
    py main.py 9WZDNCRFJB13
    py main.py xp99j3kp4xz4vv
"""

import sys
import requests

# Windows version -> friendly name mapping
WINDOWS_VERSIONS = {
    (6, 2): "Windows 8 / RT",
    (6, 3): "Windows 8.1 / RT 8.1",
    (6, 4): "Windows 10 (Preview)",
    (10, 0): "Windows 10/11",
}

# Platform names of interest for Windows 8/RT archiving
WIN8_PLATFORM_NAMES = {"Windows.Windows8x"}
WINPHONE8_PLATFORM_NAMES = {"Windows.WindowsPhone8x"}

DISPLAYCATALOG_URL = "https://displaycatalog.mp.microsoft.com/v7.0/products"
STOREEDGE_URL = "https://storeedgefd.dsx.mp.microsoft.com/v9.0/products"


def decode_version(packed: int) -> tuple[int, int, int, int]:
    """Decode a 64-bit packed Windows version into (major, minor, build, rev)."""
    major = (packed >> 48) & 0xFFFF
    minor = (packed >> 32) & 0xFFFF
    build = (packed >> 16) & 0xFFFF
    rev = packed & 0xFFFF
    return (major, minor, build, rev)


def version_str(packed: int) -> str:
    return ".".join(str(x) for x in decode_version(packed))


def friendly_os_name(major: int, minor: int) -> str:
    return WINDOWS_VERSIONS.get((major, minor), f"Windows {major}.{minor}")


def query_displaycatalog(product_id: str) -> dict | None:
    """Query the DisplayCatalog API. Works with 9-prefix Store IDs."""
    params = {
        "bigIds": product_id,
        "market": "US",
        "languages": "en-us",
        "MS-CV": "DGU1mcuYo0WMMp+F.1",
    }
    resp = requests.get(DISPLAYCATALOG_URL, params=params, timeout=15)
    resp.raise_for_status()
    data = resp.json()
    products = data.get("Products", [])
    return products[0] if products else None


def query_storeedge(product_id: str) -> dict | None:
    """Query the StoreEdge API. Works with both 9-prefix and XP-prefix IDs."""
    url = f"{STOREEDGE_URL}/{product_id}"
    params = {
        "market": "US",
        "locale": "en-us",
        "deviceFamily": "Windows.Desktop",
    }
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    resp = requests.get(url, params=params, headers=headers, timeout=15)
    if resp.status_code in (400, 404):
        return None
    resp.raise_for_status()
    return resp.json().get("Payload")


def parse_displaycatalog(product: dict) -> dict:
    """Extract structured platform info from a DisplayCatalog product."""
    result = {
        "product_id": product.get("ProductId", ""),
        "product_kind": product.get("ProductKind", ""),
        "product_family": product.get("ProductFamily", ""),
        "title": "",
        "alternate_ids": {},
        "platforms": [],
        "architectures": set(),
        "win8_compatible": False,
        "win81_compatible": False,
        "rt_compatible": False,
        "source": "displaycatalog",
    }

    # Extract title
    loc_props = product.get("LocalizedProperties", [])
    if loc_props:
        result["title"] = loc_props[0].get("ProductTitle", "")

    # Extract alternate IDs for cross-referencing
    for alt in product.get("AlternateIds", []):
        result["alternate_ids"][alt["IdType"]] = alt["Value"]

    # Walk all SKUs and their packages
    seen_platforms = set()
    for dsa in product.get("DisplaySkuAvailabilities", []):
        sku = dsa.get("Sku", {})
        packages = sku.get("Properties", {}).get("Packages", [])
        for pkg in packages:
            for arch in pkg.get("Architectures", []):
                result["architectures"].add(arch)

            for dep in pkg.get("PlatformDependencies", []):
                platform_name = dep.get("PlatformName", "")
                min_ver = dep.get("MinVersion", 0)
                max_tested = dep.get("MaxTested", 0)
                pkg_archs = frozenset(pkg.get("Architectures", []))

                key = (platform_name, min_ver, max_tested, pkg_archs)
                if key in seen_platforms:
                    continue
                seen_platforms.add(key)

                min_decoded = decode_version(min_ver)
                max_decoded = decode_version(max_tested)

                platform_entry = {
                    "platform_name": platform_name,
                    "min_version": version_str(min_ver),
                    "min_version_tuple": min_decoded,
                    "max_tested": version_str(max_tested),
                    "max_tested_tuple": max_decoded,
                    "friendly_os": friendly_os_name(min_decoded[0], min_decoded[1]),
                    "architectures": list(pkg_archs),
                }
                result["platforms"].append(platform_entry)

                # Check Windows 8/8.1/RT compatibility
                if platform_name in WIN8_PLATFORM_NAMES:
                    if min_decoded[:2] <= (6, 2):
                        result["win8_compatible"] = True
                    if min_decoded[:2] <= (6, 3):
                        result["win81_compatible"] = True
                    if "arm" in pkg_archs or "ARM" in pkg_archs:
                        result["rt_compatible"] = True

    result["architectures"] = sorted(result["architectures"])
    return result


def parse_storeedge(payload: dict) -> dict:
    """Extract platform info from a StoreEdge payload (less detailed)."""
    result = {
        "product_id": payload.get("ProductId", ""),
        "product_kind": "",
        "product_family": payload.get("NavId", ""),
        "title": "",
        "alternate_ids": {},
        "platforms": [],
        "architectures": sorted(payload.get("Platforms", [])),
        "win8_compatible": False,
        "win81_compatible": False,
        "rt_compatible": False,
        "source": "storeedge",
    }

    # Extract title from localized data
    title = payload.get("Title", "")
    if not title:
        desc = payload.get("Description", "")
        title = desc[:60] + "..." if len(desc) > 60 else desc
    result["title"] = title

    # Parse SystemRequirements for OS info
    sys_reqs = payload.get("SystemRequirements", {})
    for section_key in ("Minimum", "Recommended"):
        section = sys_reqs.get(section_key, {})
        for item in section.get("Items", []):
            if item.get("ItemCode") == "ops":
                desc = item.get("Description", "")
                result["platforms"].append({
                    "platform_name": "OS Requirement",
                    "description": desc,
                    "section": section_key,
                })

                desc_lower = desc.lower()
                if "windows 8.1" in desc_lower:
                    result["win8_compatible"] = True
                    result["win81_compatible"] = True
                elif "windows 8" in desc_lower:
                    result["win8_compatible"] = True

    # Check if ARM architecture is present (RT indicator)
    arch_lower = [a.lower() for a in result["architectures"]]
    if result["win8_compatible"] or result["win81_compatible"]:
        if "arm" in arch_lower:
            result["rt_compatible"] = True

    return result


def lookup_product(product_id: str) -> dict:
    """
    Look up platform compatibility for a Microsoft Store product.
    Tries DisplayCatalog first (structured data), falls back to StoreEdge.
    """
    # Try DisplayCatalog API first (best structured data)
    product = query_displaycatalog(product_id)
    if product:
        return parse_displaycatalog(product)

    # Fall back to StoreEdge API (works with XP-prefix IDs)
    payload = query_storeedge(product_id)
    if payload:
        return parse_storeedge(payload)

    return None


def print_report(info: dict) -> None:
    """Print a human-readable compatibility report."""
    print(f"{'=' * 60}")
    print(f"  Product: {info['title']}")
    print(f"  ID:      {info['product_id']}")
    if info["product_family"]:
        print(f"  Family:  {info['product_family']}")
    if info["product_kind"]:
        print(f"  Kind:    {info['product_kind']}")
    print(f"  Source:  {info['source']} API")
    print(f"{'=' * 60}")

    print(f"\n  Architectures: {', '.join(info['architectures']) or 'N/A'}")

    print(f"\n  --- Platform Support ---")
    if not info["platforms"]:
        print("  No platform data available.")
    else:
        for plat in info["platforms"]:
            if "description" in plat:
                # StoreEdge format
                print(f"  [{plat['section']}] {plat['description']}")
            else:
                # DisplayCatalog format
                archs = ", ".join(plat["architectures"]) if plat["architectures"] else "any"
                print(
                    f"  {plat['platform_name']}"
                    f"  min={plat['min_version']}"
                    f"  max_tested={plat['max_tested']}"
                    f"  ({plat['friendly_os']})"
                    f"  [{archs}]"
                )

    # Windows 8/RT summary
    print(f"\n  --- Windows 8 / RT Compatibility ---")
    print(f"  Windows 8 compatible:     {'YES' if info['win8_compatible'] else 'no'}")
    print(f"  Windows 8.1 compatible:   {'YES' if info['win81_compatible'] else 'no'}")
    print(f"  Windows RT compatible:    {'YES' if info['rt_compatible'] else 'no'}")
    print()


def main():
    if len(sys.argv) < 2:
        print("Usage: py main.py <productId>")
        print("  e.g. py main.py 9WZDNCRFJB13")
        print("       py main.py xp99j3kp4xz4vv")
        sys.exit(1)

    product_id = sys.argv[1].strip()
    print(f"\nLooking up product: {product_id}\n")

    try:
        info = lookup_product(product_id)
    except requests.RequestException as e:
        print(f"Error querying Microsoft Store API: {e}")
        sys.exit(1)

    if info is None:
        print(f"Product '{product_id}' not found in Microsoft Store.")
        sys.exit(1)

    print_report(info)


if __name__ == "__main__":
    main()
