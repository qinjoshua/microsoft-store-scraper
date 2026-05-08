"""
Microsoft Store Package Downloader

Downloads app packages (.appx/.appxbundle/.msix) from the Microsoft Store
using the Windows Update SOAP protocol.

Flow:
    1. Fetch product metadata (WuCategoryId, PackageFamilyName)
    2. SOAP GetCookie → authentication cookie
    3. SOAP SyncUpdates → file metadata + update identities
    4. SOAP GetExtendedUpdateInfo2 → CDN download URLs
    5. Stream-download the package files

Usage:
    py download.py <productId> [output_dir]
    py download.py 9WZDNCRFJB13
    py download.py 9WZDNCRFJB13 ./packages
"""

import base64
import json
import os
import sys
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from xml.etree import ElementTree as ET

import certifi
import requests

STOREEDGE_URL = "https://storeedgefd.dsx.mp.microsoft.com/v9.0/products"
DISPLAYCATALOG_URL = "https://displaycatalog.mp.microsoft.com/v7.0/products"

FE3_URL = "https://fe3.delivery.mp.microsoft.com/ClientWebService/client.asmx"
FE3CR_URL = "https://fe3cr.delivery.mp.microsoft.com/ClientWebService/client.asmx"

SOAP_HEADERS = {"Content-Type": "application/soap+xml; charset=utf-8"}

# Microsoft root certificate URLs needed for WU endpoint TLS
MS_ROOT_CERTS = [
    "https://www.microsoft.com/pki/certs/MicRooCerAut2011_2011_03_22.crt",
    "https://www.microsoft.com/pkiops/certs/Microsoft%20ECC%20Product%20Root%20Certificate%20Authority%202018.crt",
]

_ca_bundle_path: str | None = None


def _get_ca_bundle() -> str:
    """Build a CA bundle that includes both certifi's CAs and Microsoft's root CAs."""
    global _ca_bundle_path
    if _ca_bundle_path and os.path.exists(_ca_bundle_path):
        return _ca_bundle_path

    bundle_dir = tempfile.gettempdir()
    bundle_path = os.path.join(bundle_dir, "ms_store_ca_bundle.pem")

    # Copy the certifi bundle
    with open(certifi.where(), "r") as src, open(bundle_path, "w") as dst:
        dst.write(src.read())

        # Append Microsoft root certificates (downloaded as DER, converted to PEM)
        for cert_url in MS_ROOT_CERTS:
            try:
                resp = requests.get(cert_url, timeout=10)
                resp.raise_for_status()
                b64 = base64.b64encode(resp.content).decode()
                lines = [b64[i:i+64] for i in range(0, len(b64), 64)]
                pem = "-----BEGIN CERTIFICATE-----\n" + "\n".join(lines) + "\n-----END CERTIFICATE-----\n"
                dst.write(f"\n{pem}")
            except requests.RequestException:
                pass  # Best-effort; the cert may already be in certifi

    _ca_bundle_path = bundle_path
    return bundle_path


# These update IDs signalto the WU server what "baseline" the client has.
# They're a fixed set of well-known non-leaf update categories.
INSTALLED_NON_LEAF_IDS = [
    1, 2, 3, 11, 19, 544, 549, 2359974, 2359977, 5169044, 8788830,
    23110993, 23110994, 54341900, 54343656, 59830006, 59830007, 59830008,
    60484010, 62450018, 62450019, 62450020, 66027979, 66053150, 97657898,
    98822896, 98959022, 98959023, 98959024, 98959025, 98959026, 104433538,
    104900364, 105489019, 117765322, 129905029, 130040031, 132387090,
    132393049, 133399034, 138537048, 140377312, 143747671, 158941041,
    158941042, 158941043, 158941044, 159123858, 159130928, 164836897,
    164847386, 164848327, 164852241, 164852246, 164852252, 164852253,
]

OTHER_CACHED_IDS = [
    10, 17, 2359977, 5143990, 5169043, 5169047, 8806526, 9125350,
    9154769, 10809856, 23110995, 23110996, 23110999, 23111000, 23111001,
    23111002, 23111003, 23111004, 24513870, 28880263,
]


# ---------------------------------------------------------------------------
# Step 1 — resolve product metadata
# ---------------------------------------------------------------------------

def get_fulfillment_data(product_id: str) -> dict:
    """
    Fetch WuCategoryId and PackageFamilyName for a product.
    Tries DisplayCatalog first, falls back to StoreEdge.
    Returns dict with keys: WuCategoryId, PackageFamilyName, ProductId, title.
    """
    fd = _try_displaycatalog(product_id)
    if fd:
        return fd

    fd = _try_storeedge(product_id)
    if fd:
        return fd

    raise LookupError(
        f"Product '{product_id}' not found or has no fulfillment data. "
        "Win32 apps (non-UWP) cannot be downloaded through this method."
    )


def _try_displaycatalog(product_id: str) -> dict | None:
    params = {
        "bigIds": product_id,
        "market": "US",
        "languages": "en-us",
        "MS-CV": "DGU1mcuYo0WMMp+F.1",
    }
    resp = requests.get(DISPLAYCATALOG_URL, params=params, timeout=15)
    resp.raise_for_status()
    products = resp.json().get("Products", [])
    if not products:
        return None

    product = products[0]
    title = ""
    loc_props = product.get("LocalizedProperties", [])
    if loc_props:
        title = loc_props[0].get("ProductTitle", "")

    for dsa in product.get("DisplaySkuAvailabilities", []):
        sku = dsa.get("Sku", {})
        fd_raw = sku.get("Properties", {}).get("FulfillmentData")
        if not fd_raw:
            continue
        fd = json.loads(fd_raw) if isinstance(fd_raw, str) else fd_raw
        if fd.get("WuCategoryId"):
            fd["title"] = title
            return fd

    return None


def _try_storeedge(product_id: str) -> dict | None:
    url = f"{STOREEDGE_URL}/{product_id}"
    params = {"market": "US", "locale": "en-us", "deviceFamily": "Windows.Desktop"}
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    resp = requests.get(url, params=params, headers=headers, timeout=15)
    if resp.status_code in (400, 404):
        return None
    resp.raise_for_status()

    payload = resp.json().get("Payload")
    if not payload:
        return None

    title = payload.get("Title", "")
    skus = payload.get("Skus", [])
    for sku in skus:
        fd_raw = sku.get("FulfillmentData")
        if not fd_raw:
            continue
        fd = json.loads(fd_raw) if isinstance(fd_raw, str) else fd_raw
        if fd.get("WuCategoryId"):
            fd["title"] = title
            return fd

    return None


# ---------------------------------------------------------------------------
# Step 2 — SOAP GetCookie
# ---------------------------------------------------------------------------

def _soap_post(url: str, body: str) -> ET.Element:
    """Post a SOAP envelope and return the parsed XML root."""
    ca_bundle = _get_ca_bundle()
    resp = requests.post(url, data=body.encode("utf-8"), headers=SOAP_HEADERS,
                         verify=ca_bundle, timeout=120)
    resp.raise_for_status()
    return ET.fromstring(resp.text)


def _soap_post_raw(url: str, body: str) -> str:
    """Post a SOAP envelope and return the raw response text."""
    ca_bundle = _get_ca_bundle()
    resp = requests.post(url, data=body.encode("utf-8"), headers=SOAP_HEADERS,
                         verify=ca_bundle, timeout=120)
    resp.raise_for_status()
    return resp.text


def get_cookie() -> str:
    """Obtain an encrypted authentication cookie from the WU service."""
    envelope = """<Envelope xmlns="http://www.w3.org/2003/05/soap-envelope"
 xmlns:a="http://www.w3.org/2005/08/addressing"
 xmlns:u="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd">
<Header>
    <a:Action mustUnderstand="1">http://www.microsoft.com/SoftwareDistribution/Server/ClientWebService/GetCookie</a:Action>
    <a:To mustUnderstand="1">https://fe3cr.delivery.mp.microsoft.com/ClientWebService/client.asmx</a:To>
    <Security mustUnderstand="1"
     xmlns="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd">
        <WindowsUpdateTicketsToken
         xmlns="http://schemas.microsoft.com/msus/2014/10/WindowsUpdateAuthorization"
         u:id="ClientMSA">
        </WindowsUpdateTicketsToken>
    </Security>
</Header>
<Body></Body>
</Envelope>"""

    root = _soap_post(FE3CR_URL, envelope)
    # Find EncryptedData anywhere in the response
    for elem in root.iter():
        if elem.tag.endswith("}EncryptedData") or elem.tag == "EncryptedData":
            if elem.text and elem.text.strip():
                return elem.text.strip()

    raise RuntimeError("GetCookie response did not contain EncryptedData")


# ---------------------------------------------------------------------------
# Step 3 — SOAP SyncUpdates
# ---------------------------------------------------------------------------

def sync_updates(cookie: str, category_id: str, package_family_name: str) -> list[dict]:
    """
    Call SyncUpdates to discover available packages for the given category.
    Returns a list of dicts: {filename, update_id, revision_number}
    """
    now = datetime.now(timezone.utc)
    expires = now + timedelta(minutes=5)
    msg_id = str(uuid.uuid4())

    installed_ids = "\n".join(f"<int>{i}</int>" for i in INSTALLED_NON_LEAF_IDS)
    cached_ids = "\n".join(f"<int>{i}</int>" for i in OTHER_CACHED_IDS)

    envelope = f"""<s:Envelope xmlns:a="http://www.w3.org/2005/08/addressing"
 xmlns:s="http://www.w3.org/2003/05/soap-envelope">
<s:Header>
    <a:Action s:mustUnderstand="1">http://www.microsoft.com/SoftwareDistribution/Server/ClientWebService/SyncUpdates</a:Action>
    <a:MessageID>urn:uuid:{msg_id}</a:MessageID>
    <a:To s:mustUnderstand="1">https://fe3.delivery.mp.microsoft.com/ClientWebService/client.asmx</a:To>
    <o:Security s:mustUnderstand="1"
     xmlns:o="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd">
        <Timestamp xmlns="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd">
            <Created>{now.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]}Z</Created>
            <Expires>{expires.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]}Z</Expires>
        </Timestamp>
        <wuws:WindowsUpdateTicketsToken wsu:id="ClientMSA"
         xmlns:wsu="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd"
         xmlns:wuws="http://schemas.microsoft.com/msus/2014/10/WindowsUpdateAuthorization">
            <TicketType Name="MSA" Version="1.0" Policy="MBI_SSL">
                Retail
            </TicketType>
        </wuws:WindowsUpdateTicketsToken>
    </o:Security>
</s:Header>
<s:Body>
    <SyncUpdates xmlns="http://www.microsoft.com/SoftwareDistribution/Server/ClientWebService">
        <cookie>
            <Expiration>2045-03-11T02:02:48Z</Expiration>
            <EncryptedData>{cookie}</EncryptedData>
        </cookie>
        <parameters>
            <ExpressQuery>false</ExpressQuery>
            <InstalledNonLeafUpdateIDs>
                {installed_ids}
            </InstalledNonLeafUpdateIDs>
            <OtherCachedUpdateIDs>
                {cached_ids}
            </OtherCachedUpdateIDs>
            <SkipSoftwareSync>false</SkipSoftwareSync>
            <NeedTwoGroupOutOfScopeUpdates>true</NeedTwoGroupOutOfScopeUpdates>
            <FilterAppCategoryIds>
                <CategoryIdentifier>
                    <Id>{category_id}</Id>
                </CategoryIdentifier>
            </FilterAppCategoryIds>
            <TreatAppCategoryIdsAsInstalled>true</TreatAppCategoryIdsAsInstalled>
            <AlsoPerformRegularSync>false</AlsoPerformRegularSync>
            <ComputerSpec/>
            <ExtendedUpdateInfoParameters>
                <XmlUpdateFragmentTypes>
                    <XmlUpdateFragmentType>Extended</XmlUpdateFragmentType>
                </XmlUpdateFragmentTypes>
                <Locales>
                    <string>en-US</string>
                    <string>en</string>
                </Locales>
            </ExtendedUpdateInfoParameters>
            <ClientPreferredLanguages>
                <string>en-US</string>
            </ClientPreferredLanguages>
            <ProductsParameters>
                <SyncCurrentVersionOnly>false</SyncCurrentVersionOnly>
                <DeviceAttributes>BranchReadinessLevel=CB;CurrentBranch=rs_prerelease;FlightRing=Retail;FlightingBranchName=external;IsFlightingEnabled=1;InstallLanguage=en-US;OSUILocale=en-US;InstallationType=Client;DeviceFamily=Windows.Desktop;</DeviceAttributes>
                <CallerAttributes>Interactive=1;IsSeeker=0;</CallerAttributes>
                <Products/>
            </ProductsParameters>
        </parameters>
    </SyncUpdates>
</s:Body>
</s:Envelope>"""

    raw_text = _soap_post_raw(FE3_URL, envelope)
    return _parse_sync_response(raw_text, package_family_name)


def _parse_sync_response(raw_xml: str, package_family_name: str) -> list[dict]:
    """
    Parse the SyncUpdates response using regex on the raw (HTML-escaped) XML.

    The response has two sections that share numeric IDs:
      - NewUpdates: contains UpdateIdentity (UpdateID, RevisionNumber) and
        SecuredFragment per package
      - ExtendedUpdateInfo: contains Files elements with filenames and
        InstallerSpecificIdentifier

    We extract filenames from ExtendedUpdateInfo and identities from
    NewUpdates, then join on the shared numeric ID.
    """
    import re
    import html as html_mod

    pfn_prefix = "_".join(package_family_name.split("_")[:-1])

    # --- Extract filenames from ExtendedUpdateInfo section ---
    # Each <Update> has <ID>num</ID> and escaped inner XML containing
    # <Files><File InstallerSpecificIdentifier="..." FileName="..."/>...</Files>
    # There can be multiple File elements per Update (e.g. .appx and .cab).
    id_to_filenames: dict[str, list[str]] = {}

    ext_section_start = raw_xml.find("<ExtendedUpdateInfo>")
    ext_section_end = raw_xml.find("</ExtendedUpdateInfo>")
    if ext_section_start >= 0 and ext_section_end >= 0:
        ext_section = raw_xml[ext_section_start:ext_section_end]

        for m in re.finditer(r"<Update><ID>(\d+)</ID><Xml>(.*?)</Xml></Update>", ext_section, re.DOTALL):
            num_id = m.group(1)
            inner_escaped = m.group(2)

            # Find each File element and extract FileName + InstallerSpecificIdentifier
            # Attributes can appear in any order within the element.
            for fm in re.finditer(r'&lt;File\s(.*?)/&gt;', inner_escaped, re.DOTALL):
                attrs = html_mod.unescape(fm.group(1))
                fn_match = re.search(r'FileName="([^"]+)"', attrs)
                isi_match = re.search(r'InstallerSpecificIdentifier="([^"]+)"', attrs)
                if fn_match and isi_match:
                    fname = fn_match.group(1)
                    inst_id = isi_match.group(1)
                    full_name = f"{inst_id}_{fname}"
                    if full_name.startswith(pfn_prefix):
                        id_to_filenames.setdefault(num_id, []).append(full_name)

    # --- Extract UpdateIdentity from NewUpdates section ---
    # Each <UpdateInfo> in NewUpdates has <ID>num</ID> and escaped inner XML
    # containing <UpdateIdentity UpdateID="..." RevisionNumber="..."/>
    # and <SecuredFragment>FileUrl</SecuredFragment>
    id_to_identity: dict[str, tuple[str, str]] = {}

    nu_section_start = raw_xml.find("<NewUpdates>")
    nu_section_end = raw_xml.find("</NewUpdates>")
    if nu_section_start >= 0 and nu_section_end >= 0:
        nu_section = raw_xml[nu_section_start:nu_section_end]

        for m in re.finditer(r"<UpdateInfo><ID>(\d+)</ID>.*?<Xml>(.*?)</Xml></UpdateInfo>", nu_section, re.DOTALL):
            num_id = m.group(1)
            inner_escaped = m.group(2)

            # Only consider blocks that have SecuredFragment (actual packages)
            if "SecuredFragment" not in inner_escaped:
                continue

            # Extract UpdateIdentity
            uid_match = re.search(
                r'UpdateIdentity\s+UpdateID=(?:&quot;|")([^"&]+)(?:&quot;|")'
                r'\s+RevisionNumber=(?:&quot;|")([^"&]+)(?:&quot;|")',
                inner_escaped
            )
            if uid_match:
                id_to_identity[num_id] = (uid_match.group(1), uid_match.group(2))

    # --- Merge on shared numeric ID ---
    # Prefer .appx/.appxbundle/.msix over .cab block-map files
    results = []
    for num_id, filenames in id_to_filenames.items():
        if num_id not in id_to_identity:
            continue
        uid, rev = id_to_identity[num_id]
        # Pick the best file: prefer .appx > .appxbundle > .msix > .msixbundle > others
        # Skip .cab block-map files unless no other option exists
        app_files = [f for f in filenames if not f.lower().endswith(".cab")]
        chosen = app_files if app_files else filenames
        for filename in chosen:
            results.append({
                "filename": filename,
                "update_id": uid,
                "revision_number": rev,
            })

    return results


# ---------------------------------------------------------------------------
# Step 4 — SOAP GetExtendedUpdateInfo2  →  download URLs
# ---------------------------------------------------------------------------

def get_download_urls(update_id: str, revision_number: str) -> list[str]:
    """Get CDN download URLs for a specific update identity."""
    envelope = f"""<Envelope xmlns="http://www.w3.org/2003/05/soap-envelope"
 xmlns:a="http://www.w3.org/2005/08/addressing"
 xmlns:u="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd">
<Header>
    <a:Action mustUnderstand="1">http://www.microsoft.com/SoftwareDistribution/Server/ClientWebService/GetExtendedUpdateInfo2</a:Action>
    <a:To mustUnderstand="1">https://fe3cr.delivery.mp.microsoft.com/ClientWebService/client.asmx/secured</a:To>
    <Security mustUnderstand="1"
     xmlns="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd">
        <WindowsUpdateTicketsToken
         xmlns="http://schemas.microsoft.com/msus/2014/10/WindowsUpdateAuthorization"
         u:id="ClientMSA">
        </WindowsUpdateTicketsToken>
    </Security>
</Header>
<Body>
    <GetExtendedUpdateInfo2 xmlns="http://www.microsoft.com/SoftwareDistribution/Server/ClientWebService">
        <updateIDs>
            <UpdateIdentity>
                <UpdateID>{update_id}</UpdateID>
                <RevisionNumber>{revision_number}</RevisionNumber>
            </UpdateIdentity>
        </updateIDs>
        <infoTypes>
            <XmlUpdateFragmentType>FileUrl</XmlUpdateFragmentType>
            <XmlUpdateFragmentType>FileDecryption</XmlUpdateFragmentType>
        </infoTypes>
        <deviceAttributes>FlightRing=Retail;</deviceAttributes>
    </GetExtendedUpdateInfo2>
</Body>
</Envelope>"""

    root = _soap_post(f"{FE3CR_URL}/secured", envelope)

    urls = []
    for elem in root.iter():
        tag = elem.tag.split("}")[-1] if "}" in elem.tag else elem.tag
        if tag == "Url" and elem.text:
            url = elem.text.strip()
            # Filter out placeholder URLs (length 99 in the reference impl)
            if len(url) != 99:
                urls.append(url)

    return urls


# ---------------------------------------------------------------------------
# Step 5 — download files
# ---------------------------------------------------------------------------

def download_file(url: str, dest_path: str) -> None:
    """Stream-download a file from a URL to disk."""
    ca_bundle = _get_ca_bundle()
    with requests.get(url, stream=True, timeout=300, verify=ca_bundle) as resp:
        resp.raise_for_status()
        total = int(resp.headers.get("content-length", 0))
        downloaded = 0
        with open(dest_path, "wb") as f:
            for chunk in resp.iter_content(chunk_size=1024 * 1024):
                f.write(chunk)
                downloaded += len(chunk)
                if total:
                    pct = downloaded * 100 // total
                    print(f"\r  Downloading: {pct}% ({downloaded:,} / {total:,} bytes)", end="", flush=True)
        if total:
            print()


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def download_packages(product_id: str, output_dir: str = ".") -> list[str]:
    """
    Download all available packages for a Microsoft Store product.
    Returns list of downloaded file paths.
    """
    # Step 1: get metadata
    print(f"[1/4] Fetching product metadata for '{product_id}'...")
    fd = get_fulfillment_data(product_id)
    title = fd.get("title", product_id)
    cat_id = fd["WuCategoryId"]
    pfn = fd["PackageFamilyName"]
    print(f"  Title: {title}")
    print(f"  WuCategoryId: {cat_id}")
    print(f"  PackageFamilyName: {pfn}")

    # Step 2: get cookie
    print(f"[2/4] Authenticating with Windows Update service...")
    cookie = get_cookie()
    print(f"  Cookie obtained ({len(cookie)} chars)")

    # Step 3: sync updates
    print(f"[3/4] Querying available packages...")
    updates = sync_updates(cookie, cat_id, pfn)
    if not updates:
        print("  No packages found for this product.")
        return []
    print(f"  Found {len(updates)} package(s):")
    for u in updates:
        print(f"    - {u['filename']}")

    # Step 4+5: get URLs and download
    print(f"[4/4] Downloading packages...")
    os.makedirs(output_dir, exist_ok=True)
    downloaded = []

    for u in updates:
        filename = u["filename"]
        print(f"\n  Fetching download URL for {filename}...")
        urls = get_download_urls(u["update_id"], u["revision_number"])
        if not urls:
            print(f"  WARNING: No download URL found for {filename}, skipping.")
            continue

        dest = os.path.join(output_dir, filename)
        print(f"  Downloading from CDN...")
        try:
            download_file(urls[0], dest)
            size = os.path.getsize(dest)
            print(f"  Saved: {dest} ({size:,} bytes)")
            downloaded.append(dest)
        except requests.RequestException as e:
            print(f"  ERROR downloading {filename}: {e}")

    return downloaded


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    if len(sys.argv) < 2:
        print("Usage: py download.py <productId> [output_dir]")
        print("  e.g. py download.py 9WZDNCRFJB13")
        print("       py download.py 9WZDNCRFJB13 ./packages")
        sys.exit(1)

    product_id = sys.argv[1].strip()
    output_dir = sys.argv[2].strip() if len(sys.argv) > 2 else "."

    print(f"\n{'=' * 60}")
    print(f"  Microsoft Store Package Downloader")
    print(f"  Product: {product_id}")
    print(f"  Output:  {os.path.abspath(output_dir)}")
    print(f"{'=' * 60}\n")

    try:
        files = download_packages(product_id, output_dir)
    except LookupError as e:
        print(f"\nError: {e}")
        sys.exit(1)
    except requests.RequestException as e:
        print(f"\nNetwork error: {e}")
        sys.exit(1)

    if files:
        print(f"\nDone! Downloaded {len(files)} file(s):")
        for f in files:
            print(f"  {f}")
    else:
        print("\nNo files were downloaded.")
    print()


if __name__ == "__main__":
    main()
