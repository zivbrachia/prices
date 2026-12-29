#!/usr/bin/env python3
"""
Israeli Supermarket Price Transparency Fetcher (On-Demand via GitHub Actions).
Uses only Python standard library so no pip install is needed.
Reads BARCODES_JSON and BRANCHES_JSON from environment variables and writes market-prices.json.
"""

import datetime
import gzip
import http.cookiejar
import io
import json
import os
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"

CERBERUS_USERS = {
    "ramilevy": "RamiLevi",
    "yohananof": "Yohananof",
    "osherad": "osherad",
    "tivtaam": "TivTaam",
    "keshet": "Keshet",
    "freshmarket": "freshmarket",
    "doralon": "doralon",
}

LAIB_CHAINS = {
    "victory": "7290696200003",
    "mahsanei_hashuk": "7290661400001",
    "hazi_hinam": "7290700100008",
}


def make_opener():
    cj = http.cookiejar.CookieJar()
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(cj),
        urllib.request.HTTPSHandler(context=ctx),
    )
    opener.addheaders = [("User-Agent", USER_AGENT)]
    return opener


def decompress_bytes(raw: bytes) -> bytes:
    # GZIP magic: 1f 8b
    if raw[:2] == b"\x1f\x8b":
        return gzip.decompress(raw)
    # ZIP magic: PK
    if raw[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            for name in zf.namelist():
                if name.lower().endswith(".xml"):
                    return zf.read(name)
            return zf.read(zf.namelist()[0])
    return raw


def parse_price_xml(xml_bytes: bytes, target_barcodes: set) -> dict:
    """Parse Israeli price transparency XML and return {barcode: {price, name}}."""
    results = {}
    # Strip UTF-8 BOM if present
    if xml_bytes.startswith(b"\xef\xbb\xbf"):
        xml_bytes = xml_bytes[3:]

    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        # Fallback: decode with replacement and re-encode clean UTF-8
        text = xml_bytes.decode("utf-8", errors="ignore")
        root = ET.fromstring(text.encode("utf-8"))

    # Items can be under <Items><Item> or <Products><Product>
    for elem in root.iter():
        tag = elem.tag.split("}")[-1]
        if tag not in ("Item", "Product"):
            continue

        code = ""
        price_str = ""
        name = ""
        for child in elem:
            ctag = child.tag.split("}")[-1]
            val = (child.text or "").strip()
            if ctag == "ItemCode":
                code = val
            elif ctag == "ItemPrice":
                price_str = val
            elif ctag in ("ItemName", "ItemNm") and not name:
                name = val

        if not code:
            continue

        # Match exact barcode or stripped leading zeros
        matched_code = None
        if code in target_barcodes:
            matched_code = code
        elif code.lstrip("0") in target_barcodes:
            matched_code = code.lstrip("0")

        if matched_code and price_str:
            try:
                price_val = round(float(price_str.replace(",", ".")), 2)
                results[matched_code] = {
                    "price": price_val,
                    "name": name,
                }
            except ValueError:
                pass

    return results


def fetch_shufersal(store_id: str, target_barcodes: set) -> dict:
    opener = make_opener()
    sid = str(store_id).strip().lstrip("0") or "0"
    # catID=2 is PricesFull
    url = f"https://prices.shufersal.co.il/FileObject/UpdateCategory?catID=2&storeId={urllib.parse.quote(sid)}"
    html = opener.open(url, timeout=25).read().decode("utf-8", errors="ignore")

    # Find download links to PriceFull .gz files
    links = re.findall(r'href="(https?://[^"]+PriceFull[^"]+\.gz[^"]*)"', html, re.IGNORECASE)
    if not links:
        # Fallback: try unescaped / relative or single-quoted
        links = re.findall(r"href='(https?://[^']+PriceFull[^']+\.gz[^']*)'", html, re.IGNORECASE)
    if not links:
        raise RuntimeError(f"לא נמצא קובץ מחירים לשופרסל סניף {store_id}")

    dl_url = links[0].replace("&amp;", "&")
    raw = opener.open(dl_url, timeout=45).read()
    xml_bytes = decompress_bytes(raw)
    return parse_price_xml(xml_bytes, target_barcodes)


def fetch_cerberus(chain: str, store_id: str, target_barcodes: set) -> dict:
    username = CERBERUS_USERS[chain]
    opener = make_opener()

    # Step 1: Load login page to obtain CSRF token & session cookie
    login_html = opener.open("https://url.publishedprices.co.il/login", timeout=20).read().decode("utf-8", errors="ignore")
    csrf_m = re.search(r'name="csrftoken"\s+value="([^"]+)"', login_html)
    form_data = {"username": username, "password": ""}
    if csrf_m:
        form_data["csrftoken"] = csrf_m.group(1)

    encoded = urllib.parse.urlencode(form_data).encode("utf-8")
    req = urllib.request.Request(
        "https://url.publishedprices.co.il/login/user",
        data=encoded,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Referer": "https://url.publishedprices.co.il/login",
        },
    )
    opener.open(req, timeout=20).read()

    # Step 2: Fetch directory listing JSON
    sid_clean = str(store_id).strip().lstrip("0") or "0"
    sid_3 = sid_clean.zfill(3)

    dir_req = urllib.request.Request(
        "https://url.publishedprices.co.il/file/json/dir",
        data=urllib.parse.urlencode({"cd": "/"}).encode("utf-8"),
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": "https://url.publishedprices.co.il/file",
        },
    )
    dir_raw = opener.open(dir_req, timeout=25).read().decode("utf-8", errors="ignore")
    files = []
    try:
        parsed = json.loads(dir_raw)
        entries = parsed.get("aaData", parsed) if isinstance(parsed, dict) else parsed
        for entry in entries:
            fname = ""
            if isinstance(entry, dict):
                fname = str(entry.get("fname") or entry.get("name") or "")
            elif isinstance(entry, list) and entry:
                fname = str(entry[0])
            if fname:
                files.append(fname)
    except Exception:
        files = re.findall(r"(PriceFull[0-9A-Za-z_\-\.]+\.(?:gz|zip|xml))", dir_raw, re.IGNORECASE)

    # Filter for PriceFull matching this storeId
    pattern = re.compile(rf"PriceFull\d+-0*{re.escape(sid_clean)}-\d+", re.IGNORECASE)
    matches = [f for f in files if pattern.search(f)]
    if not matches:
        pattern_alt = re.compile(rf"PriceFull[^\-]*-{re.escape(sid_3)}-", re.IGNORECASE)
        matches = [f for f in files if pattern_alt.search(f)]
    if not matches:
        raise RuntimeError(f"לא נמצא קובץ PriceFull עבור {username} סניף {store_id}")

    # Pick latest by filename timestamp
    matches.sort(reverse=True)
    chosen = matches[0]
    dl_url = f"https://url.publishedprices.co.il/file/d/{urllib.parse.quote(chosen)}"
    raw = opener.open(dl_url, timeout=45).read()
    xml_bytes = decompress_bytes(raw)
    return parse_price_xml(xml_bytes, target_barcodes)


def fetch_laib(chain: str, store_id: str, target_barcodes: set) -> dict:
    chain_code = LAIB_CHAINS[chain]
    opener = make_opener()
    sid_clean = str(store_id).strip().lstrip("0") or "0"

    html = opener.open("https://laibcatalog.co.il/", timeout=25).read().decode("utf-8", errors="ignore")
    # Look for links matching PriceFull + chain_code + store_id
    pattern = re.compile(
        rf'(https?://[^"\'\s<>]*PriceFull{chain_code}-0*{re.escape(sid_clean)}-\d+[^"\'\s<>]*\.(?:gz|zip|xml))',
        re.IGNORECASE,
    )
    links = pattern.findall(html)
    if not links:
        # Also check relative paths
        rel_pattern = re.compile(
            rf'href=["\']([^"\']*PriceFull{chain_code}-0*{re.escape(sid_clean)}-\d+[^"\']*\.(?:gz|zip|xml))["\']',
            re.IGNORECASE,
        )
        rels = rel_pattern.findall(html)
        links = [urllib.parse.urljoin("https://laibcatalog.co.il/", r) for r in rels]

    if not links:
        raise RuntimeError(f"לא נמצא קובץ מחירים עבור {chain} סניף {store_id}")

    links.sort(reverse=True)
    raw = opener.open(links[0].replace("&amp;", "&"), timeout=45).read()
    xml_bytes = decompress_bytes(raw)
    return parse_price_xml(xml_bytes, target_barcodes)


def fetch_carrefour(store_id: str, target_barcodes: set) -> dict:
    opener = make_opener()
    sid_clean = str(store_id).strip().lstrip("0") or "0"
    today_str = datetime.datetime.utcnow().strftime("%Y%m%d")
    base = f"https://prices.carrefour.co.il/{today_str}/"
    try:
        html = opener.open(base, timeout=20).read().decode("utf-8", errors="ignore")
    except Exception:
        html = opener.open("https://prices.carrefour.co.il/", timeout=20).read().decode("utf-8", errors="ignore")
        base = "https://prices.carrefour.co.il/"

    pattern = re.compile(
        rf'href=["\']([^"\']*PriceFull\d+-0*{re.escape(sid_clean)}-\d+[^"\']*\.(?:gz|zip|xml))["\']',
        re.IGNORECASE,
    )
    matches = pattern.findall(html)
    if not matches:
        raise RuntimeError(f"לא נמצא קובץ מחירים לקרפור סניף {store_id}")

    matches.sort(reverse=True)
    dl_url = urllib.parse.urljoin(base, matches[0])
    raw = opener.open(dl_url, timeout=45).read()
    xml_bytes = decompress_bytes(raw)
    return parse_price_xml(xml_bytes, target_barcodes)


def fetch_branch(branch: dict, target_barcodes: set) -> dict:
    chain = str(branch.get("chain", "")).strip().lower()
    store_id = str(branch.get("storeId", "")).strip()
    if not chain or not store_id:
        raise RuntimeError("חסרה רשת או מספר סניף")

    if chain == "shufersal":
        return fetch_shufersal(store_id, target_barcodes)
    if chain in CERBERUS_USERS:
        return fetch_cerberus(chain, store_id, target_barcodes)
    if chain in LAIB_CHAINS:
        return fetch_laib(chain, store_id, target_barcodes)
    if chain == "carrefour":
        return fetch_carrefour(store_id, target_barcodes)
    raise RuntimeError(f"רשת לא נתמכת: {chain}")


def main():
    barcodes_raw = os.environ.get("BARCODES_JSON", "[]").strip() or "[]"
    branches_raw = os.environ.get("BRANCHES_JSON", "[]").strip() or "[]"

    barcodes_list = [str(b).strip() for b in json.loads(barcodes_raw) if str(b).strip()]
    branches_list = json.loads(branches_raw)

    # Support matching both exact and stripped leading zeros
    target_set = set(barcodes_list) | {b.lstrip("0") for b in barcodes_list if b.lstrip("0")}
    canon_map = {}
    for b in barcodes_list:
        canon_map[b] = b
        if b.lstrip("0"):
            canon_map[b.lstrip("0")] = b

    now_iso = datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    today_il = datetime.datetime.utcnow().strftime("%d.%m.%Y")

    prices_out = {}
    branches_status = []

    for br in branches_list:
        label = str(br.get("label") or f"{br.get('chain')} {br.get('storeId')}").strip()
        chain = str(br.get("chain", "")).strip()
        store_id = str(br.get("storeId", "")).strip()
        try:
            found = fetch_branch(br, target_set)
            for code, info in found.items():
                canon = canon_map.get(code, code)
                prices_out.setdefault(canon, {})[label] = {
                    "price": info["price"],
                    "name": info.get("name", ""),
                    "updatedAt": today_il,
                }
            branches_status.append({
                "chain": chain,
                "storeId": store_id,
                "label": label,
                "status": "ok",
                "matched": len(found),
            })
            print(f"[OK] {label}: matched {len(found)} items")
        except Exception as e:
            err_msg = str(e)[:180]
            branches_status.append({
                "chain": chain,
                "storeId": store_id,
                "label": label,
                "status": "error",
                "error": err_msg,
                "matched": 0,
            })
            print(f"[ERR] {label}: {err_msg}")

    output = {
        "updatedAt": now_iso,
        "barcodesRequested": len(barcodes_list),
        "branches": branches_status,
        "prices": prices_out,
    }

    with open("market-prices.json", "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    print(f"Saved market-prices.json with {len(prices_out)} matched barcodes.")


if __name__ == "__main__":
    main()
