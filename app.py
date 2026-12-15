import os
import threading
import time
from typing import Any, Dict

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse

from scanner import (
    BASE_DIR,
    SteamScanner,
    load_json_file,
    save_json_file,
    send_telegram_alert,
)

DEFAULT_CONFIG_FILE = os.path.join(BASE_DIR, "config.json")
USER_SETTINGS_FILE = os.path.join(BASE_DIR, "user_settings.json")
CATALOG_STATE_FILE = os.path.join(BASE_DIR, "catalog_state.json")
TEMPLATE_FILE = os.path.join(BASE_DIR, "templates", "index.html")

app = FastAPI(title="CS2 Steam Market Scanner")
scanner = SteamScanner()
config_lock = threading.Lock()


def _env_overrides() -> Dict[str, Any]:
    overrides: Dict[str, Any] = {}
    env_map = {
        "TELEGRAM_BOT_TOKEN": ("telegram_bot_token", str),
        "TELEGRAM_CHAT_ID": ("telegram_chat_id", str),
        "STEAM_LOGIN_SECURE": ("steam_login_secure", str),
        "PROXY_RELAY_URL": ("proxy_relay_url", str),
        "SCAN_MODE": ("scan_mode", str),
        "CURRENCY": ("currency", int),
        "SCAN_INTERVAL_SEC": ("scan_interval_sec", float),
        "MIN_DISCOUNT_PCT": ("min_discount_pct", float),
        "MIN_STICKER_VALUE": ("min_sticker_value", float),
        "MIN_SINGLE_STICKER_VALUE": ("min_single_sticker_value", float),
        "MAX_STICKER_OVERPAY_PCT": ("max_sticker_overpay_pct", float),
    }
    for env_key, (cfg_key, caster) in env_map.items():
        val = os.getenv(env_key, "").strip()
        if val:
            try:
                overrides[cfg_key] = caster(val)
            except Exception:
                pass
    tg_enabled = os.getenv("TELEGRAM_ENABLED", "").strip().lower()
    if tg_enabled in ("true", "1", "yes"):
        overrides["telegram_enabled"] = True
    elif tg_enabled in ("false", "0", "no"):
        overrides["telegram_enabled"] = False
    return overrides


def ensure_user_settings() -> Dict[str, Any]:
    with config_lock:
        if os.path.exists(USER_SETTINGS_FILE):
            return load_json_file(USER_SETTINGS_FILE, {})
        defaults = load_json_file(DEFAULT_CONFIG_FILE, {})
        defaults.setdefault("scan_interval_sec", 10.0)
        defaults.setdefault("steam_login_secure", "")
        defaults.setdefault("proxy_relay_url", "")
        save_json_file(USER_SETTINGS_FILE, defaults)
        return defaults


ensure_user_settings()

scan_state: Dict[str, Any] = {
    "running": True,
    "current_skin": "Завантаження бази цін...",
    "scanned_count": 0,
    "catalog_offset": 0,
    "catalog_total": 0,
    "bulk_prices_count": 0,
    "last_error": None,
    "rate_limited_sec": 0,
}

wake_event = threading.Event()


def get_config() -> Dict[str, Any]:
    with config_lock:
        base = load_json_file(DEFAULT_CONFIG_FILE, {})
        user = load_json_file(USER_SETTINGS_FILE, {})
        base.update(user)
        base.update(_env_overrides())
        return base


def _wait_if_rate_limited() -> bool:
    now = time.time()
    if now < scanner.rate_limited_until:
        scan_state["rate_limited_sec"] = int(scanner.rate_limited_until - now)
        scan_state["current_skin"] = f"Пауза через ліміт Steam ({scan_state['rate_limited_sec']}с)"
        wake_event.wait(timeout=2.0)
        wake_event.clear()
        return True
    scan_state["rate_limited_sec"] = 0
    return False


def background_scanner_loop() -> None:
    scan_state["current_skin"] = "Завантаження бази цін і каталогу..."
    scanner.initialize_databases()
    scan_state["bulk_prices_count"] = scanner.bulk_loaded_count

    cat_state = load_json_file(CATALOG_STATE_FILE, {"bulk_idx": 0})
    bulk_idx = int(cat_state.get("bulk_idx", 0))

    while True:
        if not scan_state["running"]:
            wake_event.wait(timeout=1.0)
            wake_event.clear()
            continue

        cfg = get_config()
        mode = cfg.get("scan_mode", "all_weapons")
        interval = max(4.0, float(cfg.get("scan_interval_sec", 10.0)))
        cycle_pause = max(5.0, float(cfg.get("pause_between_cycles_sec", 20.0)))
        include_recent = bool(cfg.get("include_recent_feed", True))

        if mode == "recent_feed":
            if _wait_if_rate_limited():
                continue
            scan_state["current_skin"] = "Жива стрічка нових лотів (/market/recent)"
            _, err = scanner.scan_recent_feed(cfg)
            scan_state["scanned_count"] += 1
            scan_state["last_error"] = err
            wake_event.wait(timeout=interval)
            wake_event.clear()
            continue

        if mode == "all_weapons":
            currency = int(cfg.get("currency", 18))
            min_p = float(cfg.get("min_skin_price", 0.0))
            max_p = float(cfg.get("max_skin_price", 0.0))

            bulk_catalog = scanner.get_bulk_weapon_catalog(min_p, max_p, currency)
            if not bulk_catalog:
                bulk_catalog = cfg.get("skins", [])

            total_bulk = len(bulk_catalog)
            scan_state["catalog_total"] = total_bulk
            if total_bulk == 0:
                scan_state["current_skin"] = "Каталог порожній"
                wake_event.wait(timeout=5.0)
                wake_event.clear()
                continue

            if bulk_idx >= total_bulk:
                bulk_idx = 0

            while bulk_idx < total_bulk and scan_state["running"]:
                if _wait_if_rate_limited():
                    continue
                cfg = get_config()
                if cfg.get("scan_mode", "all_weapons") != "all_weapons":
                    break
                interval = max(4.0, float(cfg.get("scan_interval_sec", 10.0)))
                include_recent = bool(cfg.get("include_recent_feed", True))

                skin = bulk_catalog[bulk_idx]
                scan_state["catalog_offset"] = bulk_idx + 1
                scan_state["current_skin"] = skin
                _, s_err = scanner.analyze_skin(skin, cfg)
                scan_state["scanned_count"] += 1
                scan_state["last_error"] = s_err

                if s_err is None:
                    bulk_idx += 1
                    save_json_file(CATALOG_STATE_FILE, {"bulk_idx": bulk_idx})

                wake_event.wait(timeout=interval)
                wake_event.clear()

                if include_recent and bulk_idx % 10 == 0 and scan_state["running"]:
                    if not _wait_if_rate_limited():
                        scan_state["current_skin"] = "Перевірка нових лотів (/market/recent)..."
                        scanner.scan_recent_feed(cfg)
                        wake_event.wait(timeout=interval)
                        wake_event.clear()

            if bulk_idx >= total_bulk:
                bulk_idx = 0
                save_json_file(CATALOG_STATE_FILE, {"bulk_idx": bulk_idx})
                scan_state["current_skin"] = f"Цикл по всіх {total_bulk} скінах завершено! Пауза..."
                wake_event.wait(timeout=cycle_pause)
                wake_event.clear()
            continue

        # custom_list mode
        skins = cfg.get("skins", [])
        if not skins:
            scan_state["current_skin"] = "Список скінів порожній"
            wake_event.wait(timeout=5.0)
            wake_event.clear()
            continue

        for skin in skins:
            if not scan_state["running"]:
                break
            if _wait_if_rate_limited():
                continue

            scan_state["current_skin"] = skin
            _, err = scanner.analyze_skin(skin, cfg)
            scan_state["scanned_count"] += 1
            scan_state["last_error"] = err

            wake_event.wait(timeout=interval)
            wake_event.clear()

        scan_state["current_skin"] = f"Очікування наступного циклу ({int(cycle_pause)}с)..."
        wake_event.wait(timeout=cycle_pause)
        wake_event.clear()


@app.on_event("startup")
def start_background_thread() -> None:
    t = threading.Thread(target=background_scanner_loop, daemon=True)
    t.start()


@app.get("/health")
def health() -> JSONResponse:
    return JSONResponse({"status": "ok"})


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    with open(TEMPLATE_FILE, "r", encoding="utf-8") as f:
        return HTMLResponse(content=f.read())


@app.get("/api/status")
def api_status() -> JSONResponse:
    now = time.time()
    rl = max(0, int(scanner.rate_limited_until - now))
    return JSONResponse(
        {
            "running": scan_state["running"],
            "current_skin": scan_state["current_skin"],
            "scanned_count": scan_state["scanned_count"],
            "catalog_offset": scan_state["catalog_offset"],
            "catalog_total": scan_state["catalog_total"],
            "bulk_prices_count": scanner.bulk_loaded_count,
            "findings_count": len(scanner.findings),
            "last_error": scan_state["last_error"],
            "rate_limited_sec": rl,
        }
    )


@app.get("/api/findings")
def api_findings(tag: str = "all") -> JSONResponse:
    items = scanner.findings
    if tag != "all":
        items = [x for x in items if tag in x.get("tags", [])]
    return JSONResponse({"findings": items})


@app.post("/api/clear-findings")
def api_clear_findings() -> JSONResponse:
    scanner.findings.clear()
    scanner._save_caches()
    return JSONResponse({"ok": True})


@app.post("/api/toggle-scan")
def api_toggle_scan() -> JSONResponse:
    scan_state["running"] = not scan_state["running"]
    wake_event.set()
    return JSONResponse({"running": scan_state["running"]})


@app.post("/api/reset-pause")
def api_reset_pause() -> JSONResponse:
    scanner.reset_rate_limit()
    scan_state["last_error"] = None
    wake_event.set()
    return JSONResponse({"ok": True})


@app.get("/api/config")
def api_get_config() -> JSONResponse:
    return JSONResponse(get_config())


@app.post("/api/config")
async def api_save_config(request: Request) -> JSONResponse:
    payload = await request.json()
    with config_lock:
        current = get_config()
        current.update(payload)
        save_json_file(USER_SETTINGS_FILE, current)
    wake_event.set()
    return JSONResponse({"ok": True, "config": current})


@app.post("/api/test-telegram")
def api_test_telegram() -> JSONResponse:
    cfg = get_config()
    sample = {
        "skin_name": "P250 | Sand Dune (Field-Tested) [ТЕСТ]",
        "price": 12.50,
        "base_price": 1.80,
        "currency_symbol": "₴" if int(cfg.get("currency", 18)) == 18 else "$",
        "reasons": ["Тестове сповіщення від CS2 Steam Scanner"],
        "stickers": [{"name": "Natus Vincere (Holo) | Stockholm 2021", "price": 420.0}],
        "market_url": "https://steamcommunity.com/market/listings/730/P250%20%7C%20Sand%20Dune%20(Field-Tested)",
    }
    ok, msg = send_telegram_alert(cfg, sample)
    return JSONResponse({"ok": ok, "message": msg})
