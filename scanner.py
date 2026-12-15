import gc
import json
import os
import re
import tempfile
import time
from collections import Counter
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import requests
from bs4 import BeautifulSoup

try:
    import ijson
except ImportError:
    ijson = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STICKERS_CACHE_FILE = os.path.join(BASE_DIR, "stickers_cache.json")
BULK_PRICES_FILE = os.path.join(BASE_DIR, "bulk_prices.json")
BULK_CATALOG_FILE = os.path.join(BASE_DIR, "bulk_catalog.json")
SEEN_LISTINGS_FILE = os.path.join(BASE_DIR, "seen_listings.json")
FINDINGS_FILE = os.path.join(BASE_DIR, "findings.json")
PROXIES_FILE = os.path.join(BASE_DIR, "proxies.txt")

STEAM_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Accept-Language": "en-US,en;q=0.9",
}

CURRENCY_SYMBOLS = {
    1: "$",
    18: "₴",
}

NON_WEAPON_PREFIXES = (
    "Sticker |",
    "Sealed Graffiti |",
    "Graffiti |",
    "Patch |",
    "Music Kit |",
    "Charm |",
    "Collectible",
    "Pin",
)

VALUABLE_STICKER_MARKERS = (
    "(Holo)",
    "(Foil)",
    "(Gold)",
    "(Glitter)",
    "Katowice",
    "Cologne",
    "DreamHack",
    "Cluj-Napoca",
    "Columbus",
    "Atlanta",
    "Krakow",
    "Boston",
    "London",
    "Berlin",
    "Stockholm",
    "Antwerp",
    "Crown",
    "Howling Dawn",
    "Titan",
    "iBUYPOWER",
    "Reason",
    "Vox",
    "Dignitas",
    "Swag",
    "Flammable",
    "Headhunter",
    "Sheriff",
)


def load_json_file(path: str, default: Any) -> Any:
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json_file(path: str, data: Any, compact: bool = False) -> None:
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        if compact:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        else:
            json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)


def parse_price_string(price_str: str) -> Optional[float]:
    if not price_str:
        return None
    cleaned = price_str.replace("\u00a0", "").replace(" ", "")
    match = re.search(r"(\d+(?:[.,]\d+)?)", cleaned)
    if not match:
        return None
    val_str = match.group(1).replace(",", ".")
    try:
        return float(val_str)
    except ValueError:
        return None


def parse_stickers_from_descriptions(descriptions: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    stickers: List[Dict[str, str]] = []
    for desc in descriptions or []:
        if desc.get("name") != "sticker_info":
            continue
        html_val = desc.get("value", "")
        if not html_val:
            continue
        soup = BeautifulSoup(html_val, "html.parser")
        imgs = [img.get("src", "") for img in soup.find_all("img")]
        text = soup.get_text(" ", strip=True)
        text = re.sub(r"^(?:Sticker|Наліпка)\s*:\s*", "", text, flags=re.IGNORECASE)
        names = [n.strip() for n in text.split(",") if n.strip()]
        for idx, name in enumerate(names):
            icon = imgs[idx] if idx < len(imgs) else ""
            stickers.append({"name": name, "icon": icon})
    return stickers


def is_weapon_skin(market_hash_name: str, asset_obj: Optional[Dict[str, Any]] = None) -> bool:
    if not market_hash_name:
        return False
    if market_hash_name.startswith(NON_WEAPON_PREFIXES):
        return False
    if "Case" in market_hash_name and "|" not in market_hash_name:
        return False
    if "Capsule" in market_hash_name or "Package" in market_hash_name:
        return False
    if "Souvenir" in market_hash_name and "|" not in market_hash_name:
        return False
    if asset_obj:
        item_type = str(asset_obj.get("type", ""))
        if any(w in item_type for w in ("Sticker", "Graffiti", "Container", "Key", "Agent", "Patch", "Music Kit", "Charm")):
            return False
    return "|" in market_hash_name


def _extract_usd_from_csgotrader(entry: Dict[str, Any]) -> Optional[float]:
    if not isinstance(entry, dict):
        return None
    steam_data = entry.get("steam")
    if isinstance(steam_data, dict):
        for key in ("last_24h", "last_7d", "last_30d", "last_90d"):
            val = steam_data.get(key)
            if isinstance(val, (int, float)) and val > 0:
                return float(val)
    ct_data = entry.get("csgotrader")
    if isinstance(ct_data, dict) and isinstance(ct_data.get("price"), (int, float)):
        return float(ct_data["price"])
    buff_data = entry.get("buff163")
    if isinstance(buff_data, dict):
        sa = buff_data.get("starting_at")
        if isinstance(sa, dict) and isinstance(sa.get("price"), (int, float)):
            return float(sa["price"])
    return None


class SteamScanner:
    def __init__(self) -> None:
        self.session = requests.Session()
        self.session.headers.update(STEAM_HEADERS)
        self.stickers_cache: Dict[str, Dict[str, Any]] = load_json_file(STICKERS_CACHE_FILE, {})
        self.skin_price_cache: Dict[str, Dict[str, Any]] = {}
        self.seen_listings: List[str] = load_json_file(SEEN_LISTINGS_FILE, [])
        self.findings: List[Dict[str, Any]] = load_json_file(FINDINGS_FILE, [])
        self.rate_limited_until: float = 0.0
        self.consecutive_429: int = 0

        self.bulk_sticker_prices_usd: Dict[str, float] = {}
        self.github_skins_catalog: List[str] = []
        self.usd_to_uah: float = 41.5
        self.bulk_loaded_count: int = 0
        self.proxies: List[str] = self._load_proxies()
        self.proxy_idx: int = 0

    def initialize_databases(self) -> None:
        """Loads skin catalog and streams sticker prices with <80MB total RAM."""
        self.load_or_refresh_github_catalog()
        self.load_or_refresh_bulk_prices()

    def _load_proxies(self) -> List[str]:
        if not os.path.exists(PROXIES_FILE):
            return []
        try:
            with open(PROXIES_FILE, "r", encoding="utf-8") as f:
                return [ln.strip() for ln in f if ln.strip() and not ln.strip().startswith("#")]
        except Exception:
            return []

    def _next_proxies(self) -> Optional[Dict[str, str]]:
        if not self.proxies:
            return None
        p = self.proxies[self.proxy_idx % len(self.proxies)]
        self.proxy_idx += 1
        if "://" not in p:
            p = f"http://{p}"
        return {"http": p, "https": p}

    def _steam_get(self, target_url: str, config: Optional[Dict[str, Any]] = None, timeout: int = 15) -> requests.Response:
        cfg = config or {}
        relay_url = str(cfg.get("proxy_relay_url", "")).strip().rstrip("/")
        cookie_val = str(cfg.get("steam_login_secure", "")).strip()

        if relay_url:
            sep = "&" if "?" in relay_url else "?"
            full_url = f"{relay_url}{sep}url={quote(target_url, safe='')}"
            headers = {"X-Steam-Cookie": cookie_val} if cookie_val else {}
            return self.session.get(full_url, headers=headers, timeout=timeout)

        cookies = {"steamLoginSecure": cookie_val} if cookie_val else None
        return self.session.get(
            target_url,
            proxies=self._next_proxies(),
            cookies=cookies,
            timeout=timeout,
        )

    def load_or_refresh_bulk_prices(self) -> None:
        """Streams prices_v6.json through disk using ijson (<15MB RAM peak) for ALL stickers."""
        cached = load_json_file(BULK_PRICES_FILE, {})
        now = time.time()
        if cached and (now - cached.get("ts", 0)) < 28800 and cached.get("prices"):
            self.bulk_sticker_prices_usd = cached["prices"]
            self.usd_to_uah = float(cached.get("usd_to_uah", 41.5))
            self.bulk_loaded_count = len(self.bulk_sticker_prices_usd)
            return

        try:
            fx_resp = requests.get("https://open.er-api.com/v6/latest/USD", timeout=8)
            if fx_resp.status_code == 200:
                rate = fx_resp.json().get("rates", {}).get("UAH")
                if rate:
                    self.usd_to_uah = float(rate)
        except Exception:
            pass

        if ijson is None:
            return

        tmp_file = os.path.join(tempfile.gettempdir(), "prices_v6_stream.json")
        try:
            with requests.get(
                "https://prices.csgotrader.app/latest/prices_v6.json",
                headers={"User-Agent": STEAM_HEADERS["User-Agent"]},
                stream=True,
                timeout=45,
            ) as r:
                if r.status_code == 200:
                    with open(tmp_file, "wb") as f:
                        for chunk in r.iter_content(chunk_size=65536):
                            if chunk:
                                f.write(chunk)

            if os.path.exists(tmp_file) and os.path.getsize(tmp_file) > 1000:
                parsed: Dict[str, float] = {}
                with open(tmp_file, "rb") as f:
                    for name, entry in ijson.kvitems(f, "", use_float=True):
                        if not name.startswith("Sticker | "):
                            continue
                        usd_val = _extract_usd_from_csgotrader(entry)
                        if usd_val is not None and usd_val >= 0.15:
                            parsed[name] = round(usd_val, 3)
                if parsed:
                    self.bulk_sticker_prices_usd = parsed
                    self.bulk_loaded_count = len(parsed)
                    save_json_file(
                        BULK_PRICES_FILE,
                        {"ts": now, "usd_to_uah": self.usd_to_uah, "prices": parsed},
                        compact=True,
                    )
        except Exception:
            if cached and cached.get("prices"):
                self.bulk_sticker_prices_usd = cached["prices"]
                self.usd_to_uah = float(cached.get("usd_to_uah", 41.5))
                self.bulk_loaded_count = len(self.bulk_sticker_prices_usd)
        finally:
            if os.path.exists(tmp_file):
                try:
                    os.remove(tmp_file)
                except Exception:
                    pass
            gc.collect()

    def load_or_refresh_github_catalog(self) -> None:
        cached = load_json_file(BULK_CATALOG_FILE, {})
        now = time.time()
        if cached and (now - cached.get("ts", 0)) < 86400 and cached.get("skins"):
            self.github_skins_catalog = cached["skins"]
            return

        wears = ["Factory New", "Minimal Wear", "Field-Tested", "Well-Worn", "Battle-Scarred"]
        try:
            resp = requests.get(
                "https://raw.githubusercontent.com/ByMykel/CSGO-API/main/public/api/en/skins.json",
                timeout=20,
            )
            if resp.status_code == 200:
                items = resp.json()
                resp.close()
                del resp
                names: List[str] = []
                for item in items:
                    base_name = item.get("name", "")
                    if not base_name or "|" not in base_name or base_name.startswith("★"):
                        continue
                    item_wears = [w.get("name") for w in (item.get("wears") or []) if w.get("name")]
                    for w in (item_wears or wears):
                        names.append(f"{base_name} ({w})")
                del items
                gc.collect()
                if names:
                    self.github_skins_catalog = names
                    save_json_file(BULK_CATALOG_FILE, {"ts": now, "skins": names}, compact=True)
        except Exception:
            if cached and cached.get("skins"):
                self.github_skins_catalog = cached["skins"]

    def get_bulk_weapon_catalog(self) -> List[str]:
        return self.github_skins_catalog

    def _save_caches(self) -> None:
        save_json_file(STICKERS_CACHE_FILE, self.stickers_cache, compact=True)
        if len(self.seen_listings) > 3000:
            self.seen_listings = self.seen_listings[-3000:]
        save_json_file(SEEN_LISTINGS_FILE, self.seen_listings, compact=True)
        if len(self.findings) > 150:
            self.findings = self.findings[:150]
        save_json_file(FINDINGS_FILE, self.findings, compact=True)

    def _handle_rate_limit(self, resp: requests.Response) -> Optional[str]:
        if resp.status_code == 429:
            self.consecutive_429 += 1
            cooldown = min(600, 120 * self.consecutive_429)
            self.rate_limited_until = time.time() + cooldown
            return f"Steam повернув 429 (ліміт IP). Пауза {cooldown} сек."
        if resp.status_code == 200:
            self.consecutive_429 = 0
        return None

    def reset_rate_limit(self) -> None:
        self.rate_limited_until = 0.0
        self.consecutive_429 = 0

    def get_bulk_price(self, market_hash_name: str, currency: int) -> Optional[float]:
        usd = self.bulk_sticker_prices_usd.get(market_hash_name)
        if usd is None:
            return None
        if currency == 18:
            return round(usd * self.usd_to_uah, 2)
        return round(usd, 2)

    def get_item_price(
        self,
        market_hash_name: str,
        currency: int,
        country: str,
        is_sticker: bool = False,
        config: Optional[Dict[str, Any]] = None,
    ) -> Optional[float]:
        bulk_val = self.get_bulk_price(market_hash_name, currency)
        if bulk_val is not None:
            return bulk_val

        if is_sticker and not any(m in market_hash_name for m in VALUABLE_STICKER_MARKERS):
            return None

        cache = self.stickers_cache if is_sticker else self.skin_price_cache
        cache_key = f"{currency}:{market_hash_name}"
        now = time.time()
        ttl = 86400 if is_sticker else 1800
        cached = cache.get(cache_key)
        if cached and (now - cached.get("ts", 0)) < ttl:
            return cached.get("price")

        if now < self.rate_limited_until:
            return None

        url = (
            f"https://steamcommunity.com/market/priceoverview/"
            f"?appid=730&currency={currency}&country={country}"
            f"&market_hash_name={quote(market_hash_name)}"
        )
        try:
            time.sleep(2.0)
            resp = self._steam_get(url, config=config, timeout=12)
            if self._handle_rate_limit(resp):
                return None
            if resp.status_code != 200:
                return None
            data = resp.json()
            if not data.get("success"):
                return None
            raw_price = data.get("lowest_price") or data.get("median_price")
            price = parse_price_string(raw_price) if raw_price else None
            cache[cache_key] = {"price": price, "ts": now}
            return price
        except Exception:
            return None

    def fetch_skin_listings(
        self,
        market_hash_name: str,
        currency: int,
        country: str,
        count: int = 100,
        config: Optional[Dict[str, Any]] = None,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        if time.time() < self.rate_limited_until:
            wait_sec = int(self.rate_limited_until - time.time())
            return None, f"Ліміт запитів Steam (пауза {wait_sec}с)"

        safe_count = min(100, max(10, int(count)))
        url = (
            f"https://steamcommunity.com/market/listings/730/{quote(market_hash_name)}/render/"
            f"?query=&start=0&count={safe_count}&country={country}&language=english&currency={currency}"
        )
        try:
            resp = self._steam_get(url, config=config, timeout=15)
            rl_err = self._handle_rate_limit(resp)
            if rl_err:
                return None, rl_err
            if resp.status_code != 200:
                return None, f"HTTP {resp.status_code} для {market_hash_name}"
            data = resp.json()
            if not data.get("success"):
                return None, f"Steam не повернув дані для {market_hash_name}"
            return data, None
        except Exception as exc:
            return None, f"Помилка мережі: {exc}"

    def _extract_lots(
        self, listinginfo: Dict[str, Any], assets_730: Dict[str, Any]
    ) -> List[Dict[str, Any]]:
        parsed_lots: List[Dict[str, Any]] = []
        for listing_id, info in (listinginfo or {}).items():
            price_cents = info.get("converted_price", 0)
            fee_cents = info.get("converted_fee", 0)
            if not price_cents:
                continue
            total_price = round((price_cents + fee_cents) / 100.0, 2)

            asset_info = info.get("asset") or {}
            if str(asset_info.get("appid", "730")) != "730":
                continue
            asset_id = str(asset_info.get("id", ""))
            asset_obj = assets_730.get(asset_id, {})
            hash_name = asset_obj.get("market_hash_name", "")

            icon_url = ""
            if asset_obj.get("icon_url"):
                icon_url = f"https://community.cloudflare.steamstatic.com/economy/image/{asset_obj['icon_url']}/256fx192f"

            inspect_link = ""
            for action in asset_obj.get("market_actions") or []:
                link = action.get("link", "")
                if link:
                    inspect_link = (
                        link.replace("%listingid%", str(listing_id))
                        .replace("%assetid%", asset_id)
                    )
                    break

            stickers = parse_stickers_from_descriptions(asset_obj.get("descriptions") or [])
            parsed_lots.append(
                {
                    "listing_id": str(listing_id),
                    "hash_name": hash_name,
                    "asset_obj": asset_obj,
                    "price": total_price,
                    "icon_url": icon_url,
                    "inspect_link": inspect_link,
                    "stickers": stickers,
                }
            )
        return parsed_lots

    def _analyze_lots(
        self,
        market_hash_name: str,
        parsed_lots: List[Dict[str, Any]],
        config: Dict[str, Any],
        base_price_override: Optional[float] = None,
        check_underpriced: bool = True,
    ) -> List[Dict[str, Any]]:
        if not parsed_lots:
            return []

        currency = int(config.get("currency", 18))
        country = str(config.get("country", "UA"))
        sym = CURRENCY_SYMBOLS.get(currency, "₴")

        parsed_lots.sort(key=lambda x: x["price"])

        if base_price_override is not None:
            base_price = base_price_override
        else:
            ref_slice = parsed_lots[1:6] if len(parsed_lots) > 2 else parsed_lots
            ref_prices = [x["price"] for x in ref_slice]
            base_price = sorted(ref_prices)[len(ref_prices) // 2]

        min_discount_pct = float(config.get("min_discount_pct", 15.0))
        min_sticker_value = float(config.get("min_sticker_value", 250.0))
        min_single_sticker_value = float(config.get("min_single_sticker_value", 400.0))
        max_sticker_overpay_pct = float(config.get("max_sticker_overpay_pct", 20.0))
        detect_4x_5x = bool(config.get("detect_4x_5x_crafts", True))
        detect_holo_foil = bool(config.get("detect_holo_foil_crafts", True))
        keywords = [k.lower() for k in config.get("craft_keywords", []) if k.strip()]

        new_findings: List[Dict[str, Any]] = []
        market_url = f"https://steamcommunity.com/market/listings/730/{quote(market_hash_name)}"

        for idx, lot in enumerate(parsed_lots):
            lid = lot["listing_id"]
            if lid in self.seen_listings:
                continue

            reasons: List[str] = []
            tags: List[str] = []

            discount_pct = 0.0
            if check_underpriced and idx <= 2 and base_price > 0 and lot["price"] < base_price:
                discount_pct = round(((base_price - lot["price"]) / base_price) * 100.0, 1)
                if discount_pct >= min_discount_pct:
                    reasons.append(f"Нижче ринку на {discount_pct}% (база ~{base_price:.2f} {sym})")
                    tags.append("underpriced")

            stickers = lot["stickers"]
            total_sticker_val = 0.0
            max_single_sticker = 0.0
            enriched_stickers: List[Dict[str, Any]] = []

            if stickers:
                sticker_names = [s["name"] for s in stickers]
                counts = Counter(sticker_names)
                most_common_name, most_common_count = counts.most_common(1)[0]

                if detect_4x_5x and most_common_count >= 4:
                    reasons.append(f"Крафт {most_common_count}x {most_common_name}")
                    tags.append("craft")

                holo_foil_count = sum(
                    1 for n in sticker_names
                    if any(r in n for r in ("(Holo)", "(Foil)", "(Gold)"))
                )
                if detect_holo_foil and holo_foil_count >= 3:
                    reasons.append(f"Сет із {holo_foil_count} Holo/Foil/Gold наліпок")
                    if "craft" not in tags:
                        tags.append("craft")

                kw_hits = [
                    n for n in sticker_names
                    if any(kw in n.lower() for kw in keywords)
                ]
                if kw_hits:
                    reasons.append(f"Рідкісна наліпка: {kw_hits[0]}")
                    tags.append("expensive_sticker")

                for s in stickers:
                    s_price = self.get_item_price(
                        f"Sticker | {s['name']}", currency, country, is_sticker=True, config=config
                    )
                    if s_price:
                        total_sticker_val += s_price
                        if s_price > max_single_sticker:
                            max_single_sticker = s_price
                    enriched_stickers.append(
                        {
                            "name": s["name"],
                            "icon": s["icon"],
                            "price": s_price,
                        }
                    )

                total_sticker_val = round(total_sticker_val, 2)
                if base_price <= 0 and (total_sticker_val >= min_sticker_value or max_single_sticker >= min_single_sticker_value):
                    fetched_base = self.get_item_price(
                        market_hash_name, currency, country, is_sticker=False, config=config
                    )
                    if fetched_base:
                        base_price = fetched_base

                overpay = max(0.0, lot["price"] - base_price) if base_price > 0 else lot["price"]
                sticker_overpay_pct = (
                    round((overpay / total_sticker_val) * 100.0, 1)
                    if total_sticker_val > 0
                    else 0.0
                )

                if max_single_sticker >= min_single_sticker_value and sticker_overpay_pct <= max_sticker_overpay_pct:
                    reasons.append(
                        f"Топ-наліпка на {max_single_sticker:.0f} {sym} (переплата {sticker_overpay_pct}%)"
                    )
                    if "expensive_sticker" not in tags:
                        tags.append("expensive_sticker")
                elif total_sticker_val >= min_sticker_value and sticker_overpay_pct <= max_sticker_overpay_pct:
                    reasons.append(
                        f"Сума наліпок {total_sticker_val:.0f} {sym} (переплата {sticker_overpay_pct}%)"
                    )
                    if "expensive_sticker" not in tags:
                        tags.append("expensive_sticker")

            if reasons:
                finding = {
                    "listing_id": lid,
                    "skin_name": market_hash_name,
                    "price": lot["price"],
                    "base_price": base_price if base_price > 0 else lot["price"],
                    "currency_symbol": sym,
                    "discount_pct": discount_pct,
                    "total_sticker_value": total_sticker_val,
                    "stickers": enriched_stickers,
                    "reasons": reasons,
                    "tags": tags,
                    "icon_url": lot["icon_url"],
                    "market_url": market_url,
                    "inspect_link": lot["inspect_link"],
                    "found_at": datetime.now().strftime("%H:%M:%S %d.%m"),
                }
                self.seen_listings.append(lid)
                self.findings.insert(0, finding)
                new_findings.append(finding)

                if config.get("telegram_enabled"):
                    send_telegram_alert(config, finding)

        self._save_caches()
        return new_findings

    def analyze_skin(self, market_hash_name: str, config: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        currency = int(config.get("currency", 18))
        country = str(config.get("country", "UA"))
        count = int(config.get("listings_per_skin", 100))
        data, err = self.fetch_skin_listings(market_hash_name, currency, country, count=count, config=config)
        if err or not data:
            return [], err

        listinginfo = data.get("listinginfo") or {}
        assets_730 = (data.get("assets") or {}).get("730", {}).get("2", {})
        parsed_lots = self._extract_lots(listinginfo, assets_730)
        findings = self._analyze_lots(market_hash_name, parsed_lots, config)
        return findings, None

    def scan_recent_feed(self, config: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        if time.time() < self.rate_limited_until:
            wait_sec = int(self.rate_limited_until - time.time())
            return [], f"Ліміт запитів Steam (пауза {wait_sec}с)"

        currency = int(config.get("currency", 18))
        country = str(config.get("country", "UA"))
        min_p = float(config.get("min_skin_price", 0.0))
        max_p = float(config.get("max_skin_price", 0.0))

        url = (
            f"https://steamcommunity.com/market/recent"
            f"?country={country}&language=english&currency={currency}&norender=1"
        )
        try:
            resp = self._steam_get(url, config=config, timeout=15)
            rl_err = self._handle_rate_limit(resp)
            if rl_err:
                return [], rl_err
            if resp.status_code != 200:
                return [], f"HTTP {resp.status_code} у живій стрічці"
            data = resp.json()
            if not data.get("success"):
                return [], None

            listinginfo = data.get("listinginfo") or {}
            assets_730 = (data.get("assets") or {}).get("730", {}).get("2", {})
            lots = self._extract_lots(listinginfo, assets_730)

            all_findings: List[Dict[str, Any]] = []
            for lot in lots:
                hname = lot.get("hash_name", "")
                if not is_weapon_skin(hname, lot.get("asset_obj")):
                    continue
                if min_p > 0 and lot["price"] < min_p:
                    continue
                if max_p > 0 and lot["price"] > max_p:
                    continue
                if not lot["stickers"]:
                    continue
                found = self._analyze_lots(
                    hname,
                    [lot],
                    config,
                    base_price_override=0.0,
                    check_underpriced=False,
                )
                all_findings.extend(found)
            return all_findings, None
        except Exception as exc:
            return [], f"Помилка живої стрічки: {exc}"


def send_telegram_alert(config: Dict[str, Any], finding: Dict[str, Any]) -> Tuple[bool, str]:
    token = str(config.get("telegram_bot_token", "")).strip()
    chat_id = str(config.get("telegram_chat_id", "")).strip()
    if not token or not chat_id:
        return False, "Не вказано Bot Token або Chat ID"

    sym = finding.get("currency_symbol", "₴")
    reasons_text = "\n".join(f"• {r}" for r in finding.get("reasons", []))
    stickers = finding.get("stickers", [])
    stickers_text = ""
    if stickers:
        lines = []
        for s in stickers:
            p = f" (~{s['price']:.0f} {sym})" if s.get("price") else ""
            lines.append(f"  - {s['name']}{p}")
        stickers_text = "\n<b>Наліпки:</b>\n" + "\n".join(lines)

    message = (
        f"🎯 <b>Знайдено цікавий скін!</b>\n\n"
        f"🔫 <b>{finding['skin_name']}</b>\n"
        f"💰 Ціна: <b>{finding['price']:.2f} {sym}</b> "
        f"(ринок ~{finding['base_price']:.2f} {sym})\n\n"
        f"📌 <b>Чому цікавий:</b>\n{reasons_text}"
        f"{stickers_text}\n\n"
        f"🔗 <a href=\"{finding['market_url']}\">Відкрити на ТП Steam</a>"
    )

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        resp = requests.post(
            url,
            json={
                "chat_id": chat_id,
                "text": message,
                "parse_mode": "HTML",
                "disable_web_page_preview": False,
            },
            timeout=10,
        )
        if resp.status_code == 200:
            return True, "Надіслано"
        return False, f"Telegram API {resp.status_code}: {resp.text}"
    except Exception as exc:
        return False, f"Помилка Telegram: {exc}"
