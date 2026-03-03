import json
import os
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import BrowserContext
from playwright.sync_api import Page
from playwright.sync_api import sync_playwright

try:
    from camoufox.sync_api import NewBrowser
except ModuleNotFoundError:
    NewBrowser = None

EARN_URL = "https://hylo.so/earn"
HYLO_STATS_URL = "https://hylo.so/api/hylo-stats"
METRICS_URL = "https://hylo.so/api/metrics"
DEFAULT_PROFILE_DIR = "camoufox_profile"
DEFAULT_STATE_FILE = "hylo-alert-state.json"


class CheckpointRequired(RuntimeError):
    pass


@dataclass
class Snapshot:
    timestamp: str
    collateral_pct: float
    shyusd_price: float
    apy_pct: float
    tvl: float
    xsol_in_pool_amount: float
    xsol_in_pool_value: float
    xsol_pool_share_pct: float


@dataclass
class BotConfig:
    interval_seconds: int
    run_once: bool
    headless: bool
    allow_extra_alerts: bool
    state_file: Path
    profile_dir: str
    verify_timeout_seconds: int
    telegram_poll_interval_seconds: int
    telegram_long_poll_timeout_seconds: int


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return

    try:
        content = path.read_text(encoding="utf-8")
    except OSError:
        return

    for line in content.splitlines():
        raw = line.strip()
        if not raw or raw.startswith("#"):
            continue
        if raw.startswith("export "):
            raw = raw[len("export ") :].strip()
        if "=" not in raw:
            continue

        key, value = raw.split("=", 1)
        key = key.strip()
        value = value.strip()

        if not key:
            continue

        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]

        os.environ.setdefault(key, value)


def env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default

    low = value.strip().lower()
    if low in {"1", "true", "yes", "on", "y"}:
        return True
    if low in {"0", "false", "no", "off", "n"}:
        return False
    return default


def env_int(name: str, default: int, minimum: int = 0) -> int:
    value = os.getenv(name)
    if value is None:
        return default

    try:
        parsed = int(value.strip())
    except ValueError:
        return default

    if parsed < minimum:
        return default
    return parsed


def parse_chat_ids(raw: str | None) -> set[str]:
    if raw is None:
        return set()

    normalized = raw.replace(";", ",").replace("\n", ",")
    parsed: set[str] = set()
    for part in normalized.split(","):
        item = part.strip()
        if not item:
            continue
        if item.lower() in {"none", "null", "-"}:
            continue
        parsed.add(item)
    return parsed


def load_config() -> BotConfig:
    load_dotenv(Path(".env"))
    return BotConfig(
        interval_seconds=env_int("ALERT_INTERVAL", 60, minimum=1),
        run_once=env_bool("RUN_ONCE", False),
        headless=env_bool("HEADLESS", False),
        allow_extra_alerts=env_bool("ALLOW_EXTRA_ALERTS", False),
        state_file=Path(os.getenv("STATE_FILE", DEFAULT_STATE_FILE)),
        profile_dir=os.getenv("PROFILE_DIR", DEFAULT_PROFILE_DIR),
        verify_timeout_seconds=env_int("VERIFY_TIMEOUT", 300, minimum=10),
        telegram_poll_interval_seconds=env_int("TELEGRAM_POLL_INTERVAL", 2, minimum=1),
        telegram_long_poll_timeout_seconds=env_int("TELEGRAM_LONG_POLL_TIMEOUT", 20, minimum=0),
    )


def to_float(value: Any, field_name: str, default: float | None = None) -> float:
    if value is None:
        if default is not None:
            return default
        raise ValueError(f"Missing numeric field: {field_name}")

    if isinstance(value, str):
        value = value.strip()
        if value == "":
            if default is not None:
                return default
            raise ValueError(f"Empty numeric field: {field_name}")

    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        if default is not None:
            return default
        raise ValueError(f"Invalid numeric field {field_name}: {value!r}") from exc


def pct_change(new: float, old: float) -> float:
    if old == 0:
        return 0.0 if new == 0 else 100.0
    return abs((new - old) / old) * 100.0


def is_checkpoint_text(text: str) -> bool:
    low = (text or "").lower()
    return "vercel security checkpoint" in low or "we're verifying your browser" in low


def is_checkpoint_page(page: Page) -> bool:
    title = (page.title() or "").lower()
    html = (page.content() or "").lower()
    return "vercel security checkpoint" in title or "we're verifying your browser" in html


def browser_fetch(page: Page, url: str) -> dict[str, Any]:
    last_exc: Exception | None = None
    for _ in range(4):
        try:
            page.wait_for_load_state("domcontentloaded")
            return page.evaluate(
                """async (targetUrl) => {
                    const r = await fetch(targetUrl, { credentials: 'include' });
                    const text = await r.text();
                    return {
                        status: r.status,
                        contentType: r.headers.get('content-type') || '',
                        text
                    };
                }""",
                url,
            )
        except Exception as exc:  # noqa: BLE001
            msg = str(exc).lower()
            if "execution context was destroyed" in msg or "most likely because of a navigation" in msg:
                last_exc = exc
                page.wait_for_timeout(350)
                continue
            if "failed to fetch" in msg:
                last_exc = exc
                page.wait_for_timeout(500)
                continue
            raise

    raise RuntimeError(f"Page context unstable while fetching {url}: {last_exc}")


def fetch_json(page: Page, url: str) -> dict[str, Any]:
    try:
        response = browser_fetch(page, url)
    except RuntimeError as exc:
        msg = str(exc).lower()
        if "page context unstable while fetching" in msg and "failed to fetch" in msg:
            raise CheckpointRequired(f"Fetch failed during checkpoint flow for {url}") from exc
        raise

    text = str(response.get("text", ""))

    if response["status"] == 429 or is_checkpoint_text(text):
        raise CheckpointRequired(f"Checkpoint while fetching {url}")

    if response["status"] >= 400:
        snippet = text[:300].replace("\n", " ")
        raise RuntimeError(f"HTTP {response['status']} from {url}: {snippet}")

    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        snippet = text[:300].replace("\n", " ")
        raise RuntimeError(f"Invalid JSON from {url}: {snippet}") from exc


def wait_for_verification(page: Page, timeout_ms: int, headless: bool) -> None:
    print(f"Open page: {EARN_URL}")
    page.goto(EARN_URL, wait_until="domcontentloaded")
    page.wait_for_timeout(2500)

    if is_checkpoint_page(page):
        if headless:
            print("Vercel checkpoint detected in headless mode (browser window unavailable).")
            print(f"Waiting up to {timeout_ms // 1000} seconds for automatic pass...")
        else:
            print("Vercel checkpoint opened. Pass it in browser window.")
            print(f"Waiting up to {timeout_ms // 1000} seconds...")
        page.wait_for_function(
            """() => {
                const title = (document.title || '').toLowerCase();
                const text = (document.body?.innerText || '').toLowerCase();
                return !title.includes('vercel security checkpoint')
                    && !text.includes("we're verifying your browser");
            }""",
            timeout=timeout_ms,
        )
        page.wait_for_timeout(1000)


def fetch_payloads(
    page: Page,
    verify_timeout_ms: int,
    headless: bool,
) -> tuple[dict[str, Any], dict[str, Any]]:
    for attempt in range(2):
        try:
            stats = fetch_json(page, HYLO_STATS_URL)
            metrics = fetch_json(page, METRICS_URL)
            return stats, metrics
        except CheckpointRequired:
            if attempt == 1:
                raise
            print("API returned checkpoint, trying browser verification...")
            wait_for_verification(page, verify_timeout_ms, headless=headless)
        except RuntimeError as exc:
            if attempt == 1:
                raise
            msg = str(exc).lower()
            if "page context unstable while fetching" in msg:
                print("Page was navigating during API fetch, retrying verification...")
                wait_for_verification(page, verify_timeout_ms, headless=headless)
                continue
            raise

    raise RuntimeError("Could not fetch payloads")


def cleanup_chromium_profile_locks(profile_dir: Path) -> None:
    lock_names = (
        "SingletonLock",
        "SingletonSocket",
        "SingletonCookie",
        "SingletonStartupLock",
    )
    for name in lock_names:
        path = profile_dir / name
        try:
            if path.exists() or path.is_symlink():
                path.unlink()
        except OSError as exc:
            print(f"Could not remove Chromium lock file {path}: {exc}")


def start_browser_context(playwright: Any, config: BotConfig) -> BrowserContext:
    engine = os.getenv("BROWSER_ENGINE", "auto").strip().lower()
    if engine not in {"auto", "camoufox", "chromium"}:
        raise RuntimeError(
            f"Unsupported BROWSER_ENGINE={engine!r}. Use: auto, camoufox, chromium."
        )

    if engine in {"auto", "camoufox"}:
        if NewBrowser is not None:
            try:
                context = NewBrowser(
                    playwright,
                    persistent_context=True,
                    user_data_dir=config.profile_dir,
                    headless=config.headless,
                    disable_coop=True,
                    i_know_what_im_doing=True,
                )
                print("Browser engine: Camoufox")
                return context
            except Exception as exc:  # noqa: BLE001
                print(f"Failed to start Camoufox: {type(exc).__name__}: {exc}")
                if engine == "camoufox":
                    raise
                print("Falling back to Chromium (Playwright).")
        elif engine == "camoufox":
            raise RuntimeError("BROWSER_ENGINE=camoufox, but camoufox is not installed.")

    chromium_executable = os.getenv("CHROMIUM_EXECUTABLE", "/usr/bin/chromium")
    if not Path(chromium_executable).exists():
        raise RuntimeError(
            f"Chromium executable not found: {chromium_executable}. "
            "Install chromium in image or set CHROMIUM_EXECUTABLE."
        )

    chromium_profile_dir = Path(
        os.getenv("CHROMIUM_PROFILE_DIR", str(Path(config.profile_dir) / "_chromium"))
    )
    chromium_profile_dir.mkdir(parents=True, exist_ok=True)
    cleanup_chromium_profile_locks(chromium_profile_dir)

    for attempt in range(2):
        try:
            context = playwright.chromium.launch_persistent_context(
                user_data_dir=str(chromium_profile_dir),
                headless=config.headless,
                executable_path=chromium_executable,
                args=[
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                ],
            )
            print(f"Browser engine: Chromium ({chromium_executable})")
            return context
        except Exception as exc:  # noqa: BLE001
            if attempt == 0 and "profile appears to be in use" in str(exc).lower():
                print("Chromium profile is locked, cleaning stale lock files and retrying.")
                cleanup_chromium_profile_locks(chromium_profile_dir)
                time.sleep(0.5)
                continue
            raise


def build_snapshot(stats: dict[str, Any], metrics: dict[str, Any]) -> Snapshot:
    exchange = stats.get("exchangeStats") or {}
    pool = stats.get("stabilityPoolStats") or {}
    staked_hyusd = metrics.get("staked_hyusd") or {}
    hyusd = metrics.get("hyusd") or {}

    collateral_ratio = to_float(
        exchange.get("collateralRatio", hyusd.get("collateral_ratio")),
        "collateralRatio",
    )
    collateral_pct = collateral_ratio * 100.0

    shyusd_price = to_float(staked_hyusd.get("price"), "staked_hyusd.price")
    apy_pct = to_float(staked_hyusd.get("projected_apy"), "staked_hyusd.projected_apy")
    tvl = to_float(exchange.get("totalValueLocked"), "exchangeStats.totalValueLocked")

    xsol_in_pool_amount = to_float(pool.get("levercoinInPool"), "stabilityPoolStats.levercoinInPool", default=0.0)
    xsol_nav = to_float(pool.get("levercoinNav"), "stabilityPoolStats.levercoinNav", default=0.0)

    stable_in_pool_amount = to_float(pool.get("stablecoinInPool"), "stabilityPoolStats.stablecoinInPool", default=0.0)
    stable_nav = to_float(pool.get("stablecoinNav"), "stabilityPoolStats.stablecoinNav", default=1.0)

    xsol_in_pool_value = xsol_in_pool_amount * xsol_nav
    stable_in_pool_value = stable_in_pool_amount * stable_nav

    pool_cap = to_float(pool.get("stabilityPoolCap"), "stabilityPoolStats.stabilityPoolCap", default=0.0)
    if pool_cap <= 0:
        pool_cap = stable_in_pool_value + xsol_in_pool_value

    xsol_pool_share_pct = (xsol_in_pool_value / pool_cap * 100.0) if pool_cap > 0 else 0.0

    timestamp = str(
        staked_hyusd.get("timestamp")
        or hyusd.get("timestamp")
        or metrics.get("timestamp")
        or now_iso()
    )

    return Snapshot(
        timestamp=timestamp,
        collateral_pct=collateral_pct,
        shyusd_price=shyusd_price,
        apy_pct=apy_pct,
        tvl=tvl,
        xsol_in_pool_amount=xsol_in_pool_amount,
        xsol_in_pool_value=xsol_in_pool_value,
        xsol_pool_share_pct=xsol_pool_share_pct,
    )


def collateral_zone(collateral_pct: float) -> str:
    if collateral_pct < 130.0:
        return "bad"
    if collateral_pct < 150.0:
        return "ok"
    return "super"


def collateral_zone_ru(zone: str | None) -> str:
    if zone == "bad":
        return "критично"
    if zone == "ok":
        return "норма"
    if zone == "super":
        return "отлично"
    return "неизвестно"


def collateral_band(collateral_pct: float) -> str:
    if collateral_pct >= 150.0:
        return "150+"
    if collateral_pct >= 140.0:
        return "140-150"
    if collateral_pct >= 135.0:
        return "135-140"
    if collateral_pct >= 130.0:
        return "130-135"
    return "<130"


def collateral_step(collateral_pct: float) -> float:
    if collateral_pct >= 150.0:
        return 5.0
    if collateral_pct >= 140.0:
        return 3.5
    return 1.0


def normal_price_step(collateral_pct: float) -> float:
    # 1-3% dynamic step for normal mode
    if collateral_pct >= 150.0:
        return 3.0
    if collateral_pct >= 130.0:
        return 2.0
    return 1.0


def load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


@dataclass
class AlertEvent:
    key: str
    reason: str


def ensure_baselines(state: dict[str, Any], snap: Snapshot) -> None:
    state.setdefault("price_anchor", snap.shyusd_price)
    state.setdefault("price_stress_anchor", snap.shyusd_price)
    state.setdefault("tvl_anchor", snap.tvl)
    state.setdefault("apy_anchor", snap.apy_pct)
    state.setdefault("xsol_share_anchor", snap.xsol_pool_share_pct)


def detect_events(snap: Snapshot, state: dict[str, Any]) -> list[AlertEvent]:
    ensure_baselines(state, snap)

    events: list[AlertEvent] = []

    band = collateral_band(snap.collateral_pct)
    zone = collateral_zone(snap.collateral_pct)
    step = collateral_step(snap.collateral_pct)

    collateral_anchor = state.get("collateral_anchor")
    last_band = state.get("collateral_band")
    last_zone = state.get("collateral_zone")

    if collateral_anchor is None:
        events.append(AlertEvent("collateral", "первичная инициализация"))
    else:
        delta_pp = abs(snap.collateral_pct - float(collateral_anchor))
        if zone != last_zone:
            events.append(
                AlertEvent(
                    "collateral",
                    f"смена зоны {collateral_zone_ru(str(last_zone))} -> {collateral_zone_ru(zone)}",
                )
            )
        elif band != last_band:
            events.append(AlertEvent("collateral", f"смена диапазона коллатерала {last_band} -> {band}"))
        elif delta_pp >= step:
            events.append(
                AlertEvent(
                    "collateral",
                    f"коллатерал изменился на {delta_pp:.2f} п.п. (шаг {step:.2f} п.п.)",
                )
            )

    price_anchor = float(state["price_anchor"])
    price_delta_pct = pct_change(snap.shyusd_price, price_anchor)
    price_step = normal_price_step(snap.collateral_pct)
    if price_delta_pct >= price_step:
        events.append(
            AlertEvent(
                "price",
                f"цена sHYUSD изменилась на {price_delta_pct:.2f}% (шаг {price_step:.2f}%)",
            )
        )

    if snap.collateral_pct < 130.0:
        stress_anchor = float(state["price_stress_anchor"])
        stress_delta_pct = pct_change(snap.shyusd_price, stress_anchor)
        if stress_delta_pct >= 0.3:
            events.append(
                AlertEvent(
                    "price_stress",
                    f"стресс-режим: цена sHYUSD изменилась на {stress_delta_pct:.2f}% (шаг 0.30%)",
                )
            )

    tvl_anchor = float(state["tvl_anchor"])
    tvl_delta_pct = pct_change(snap.tvl, tvl_anchor)
    if tvl_delta_pct >= 10.0:
        events.append(AlertEvent("tvl", f"TVL изменился на {tvl_delta_pct:.2f}% (шаг 10.00%)"))

    apy_anchor = float(state["apy_anchor"])
    apy_delta_pct = pct_change(snap.apy_pct, apy_anchor)
    if apy_delta_pct >= 2.999:
        events.append(AlertEvent("apy", f"APY изменился на {apy_delta_pct:.2f}% (шаг 3.00%)"))

    xsol_anchor = float(state["xsol_share_anchor"])
    xsol_delta_pp = abs(snap.xsol_pool_share_pct - xsol_anchor)
    if snap.collateral_pct <= 135.0 and xsol_delta_pp >= 1.0:
        events.append(
            AlertEvent(
                "xsol_share",
                f"доля xSOL в пуле изменилась на {xsol_delta_pp:.2f} п.п. (шаг 1.00 п.п., коллатерал <= 135%)",
            )
        )

    return events


def select_events_to_send(events: list[AlertEvent], allow_extra_alerts: bool) -> list[AlertEvent]:
    if not events:
        return []

    has_collateral = any(e.key == "collateral" for e in events)
    stress_events = [e for e in events if e.key == "price_stress"]

    if has_collateral:
        return events
    if stress_events:
        return stress_events
    if allow_extra_alerts:
        return events

    return []


def apply_sent_events(state: dict[str, Any], snap: Snapshot, sent_events: list[AlertEvent]) -> None:
    sent_keys = {event.key for event in sent_events}

    if "collateral" in sent_keys:
        state["collateral_anchor"] = snap.collateral_pct
        state["collateral_zone"] = collateral_zone(snap.collateral_pct)
        state["collateral_band"] = collateral_band(snap.collateral_pct)

    if "price" in sent_keys:
        state["price_anchor"] = snap.shyusd_price

    if "price_stress" in sent_keys:
        state["price_stress_anchor"] = snap.shyusd_price

    if "tvl" in sent_keys:
        state["tvl_anchor"] = snap.tvl

    if "apy" in sent_keys:
        state["apy_anchor"] = snap.apy_pct

    if "xsol_share" in sent_keys:
        state["xsol_share_anchor"] = snap.xsol_pool_share_pct


def format_alert_message(snap: Snapshot, prev: Snapshot | None, sent_events: list[AlertEvent]) -> str:
    zone = collateral_zone(snap.collateral_pct)
    _ = prev  # keep signature stable; detailed deltas are intentionally omitted

    lines = [
        "Алерт Hylo",
        f"Время: {snap.timestamp}",
        f"Причина: {'; '.join(e.reason for e in sent_events)}",
        f"Коллатерал: {snap.collateral_pct:.3f}% ({collateral_zone_ru(zone)})",
        f"Цена sHYUSD: {snap.shyusd_price:.6f}",
        f"APY: {snap.apy_pct:.2f}%",
        f"TVL: {snap.tvl:,.2f}",
        f"Доля xSOL в пуле: {snap.xsol_pool_share_pct:.3f}%",
    ]

    return "\n".join(lines)


class Notifier:
    def __init__(self) -> None:
        self.telegram_token = os.getenv("TELEGRAM_BOT_TOKEN")
        static_ids = parse_chat_ids(os.getenv("TELEGRAM_CHAT_ID"))
        static_ids.update(parse_chat_ids(os.getenv("TELEGRAM_CHAT_IDS")))
        self.static_chat_ids = static_ids
        self.subscribers_file = Path(os.getenv("TELEGRAM_SUBSCRIBERS_FILE", "telegram-subscribers.json"))
        self.subscribers: set[str] = set()
        self.last_update_id = 0
        self._warned_no_recipients = False
        self._lock = threading.Lock()
        self._load_subscribers_state()
        self._print_telegram_status()

    def _print_telegram_status(self) -> None:
        if not self.telegram_token:
            print("Telegram disabled: TELEGRAM_BOT_TOKEN is empty.")
            return

        recipients = self._collect_recipients()
        print(
            "Telegram enabled | "
            f"static_chat_ids={len(self.static_chat_ids)} | "
            f"subscribers={len(self.subscribers)} | "
            f"recipients={len(recipients)} | "
            f"subscribers_file={self.subscribers_file}"
        )
        if not recipients:
            print(
                "Telegram recipients are empty. "
                "Set TELEGRAM_CHAT_ID/TELEGRAM_CHAT_IDS or send /start to your bot."
            )

    def _collect_recipients(self) -> set[str]:
        with self._lock:
            recipients = set(self.subscribers)
        recipients.update(self.static_chat_ids)
        return {chat_id.strip() for chat_id in recipients if str(chat_id).strip()}

    def _load_subscribers_state(self) -> None:
        if not self.subscribers_file.exists():
            return

        try:
            payload = json.loads(self.subscribers_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return

        subscribers = payload.get("subscribers")
        parsed_subscribers = set()
        if isinstance(subscribers, list):
            parsed_subscribers = {str(item) for item in subscribers if str(item).strip()}

        parsed_last_update_id = payload.get("last_update_id")
        if not isinstance(parsed_last_update_id, int):
            parsed_last_update_id = 0

        with self._lock:
            self.subscribers = parsed_subscribers
            self.last_update_id = parsed_last_update_id

    def _save_subscribers_state(self) -> None:
        with self._lock:
            data = {
                "subscribers": sorted(self.subscribers),
                "last_update_id": self.last_update_id,
            }
        self.subscribers_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def _telegram_post(self, method: str, payload: dict[str, Any], timeout_seconds: int = 20) -> dict[str, Any] | None:
        if not self.telegram_token:
            return None

        endpoint = f"https://api.telegram.org/bot{self.telegram_token}/{method}"
        encoded = urllib.parse.urlencode(payload).encode("utf-8")
        request = urllib.request.Request(endpoint, data=encoded, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
                raw = response.read().decode("utf-8", errors="replace")
            return json.loads(raw)
        except Exception as exc:  # noqa: BLE001
            print(f"Telegram API call failed ({method}): {type(exc).__name__}: {exc}")
            return None

    def _send_to_chat(self, chat_id: str, text: str) -> None:
        result = self._telegram_post(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": text,
                "disable_web_page_preview": "true",
            },
        )
        if result and not result.get("ok", False):
            print(f"Telegram sendMessage rejected for chat {chat_id}: {result}")

    def process_subscriptions(self, long_poll_timeout_seconds: int = 20) -> None:
        if not self.telegram_token:
            return

        payload: dict[str, Any] = {"timeout": max(0, long_poll_timeout_seconds), "limit": 100}
        with self._lock:
            local_last_update_id = self.last_update_id
        if local_last_update_id > 0:
            payload["offset"] = local_last_update_id + 1

        result = self._telegram_post(
            "getUpdates",
            payload,
            timeout_seconds=max(20, long_poll_timeout_seconds + 10),
        )
        if not result or not result.get("ok", False):
            return

        updates = result.get("result", [])
        if not isinstance(updates, list):
            return

        changed = False
        max_update_id = local_last_update_id

        for update in updates:
            if not isinstance(update, dict):
                continue

            update_id = update.get("update_id")
            if isinstance(update_id, int):
                max_update_id = max(max_update_id, update_id)

            message = update.get("message") or update.get("edited_message")
            if not isinstance(message, dict):
                continue

            chat = message.get("chat")
            if not isinstance(chat, dict):
                continue

            chat_id_raw = chat.get("id")
            if chat_id_raw is None:
                continue
            chat_id = str(chat_id_raw)

            text = str(message.get("text") or "").strip()
            command = text.split(maxsplit=1)[0].lower() if text.startswith("/") else ""
            if "@" in command:
                command = command.split("@", 1)[0]

            if command in {"/start", "/subscribe"}:
                with self._lock:
                    is_new = chat_id not in self.subscribers
                    self.subscribers.add(chat_id)
                if is_new:
                    changed = True
                self._send_to_chat(
                    chat_id,
                    "Подписка на Hylo Alerts включена.\n"
                    "Команды:\n"
                    "/subscribe - включить\n"
                    "/unsubscribe - выключить\n"
                    "/status - статус подписки\n"
                    "/id - показать chat_id",
                )
            elif command == "/unsubscribe":
                with self._lock:
                    if chat_id in self.subscribers:
                        self.subscribers.remove(chat_id)
                        changed = True
                self._send_to_chat(chat_id, "Подписка отключена.")
            elif command in {"/status", "/help"}:
                with self._lock:
                    is_active = chat_id in self.subscribers
                status = "активна" if is_active else "не активна"
                self._send_to_chat(
                    chat_id,
                    f"Подписка {status}.\n"
                    "Команды:\n"
                    "/subscribe - включить\n"
                    "/unsubscribe - выключить\n"
                    "/id - показать chat_id",
                )
            elif command == "/id":
                self._send_to_chat(chat_id, f"Ваш chat_id: {chat_id}")

        if updates:
            with self._lock:
                self.last_update_id = max_update_id
        if updates or changed:
            self._save_subscribers_state()

    def send(self, text: str) -> None:
        print("\n" + text + "\n")

        if not self.telegram_token:
            return

        recipients = self._collect_recipients()
        if not recipients:
            if not self._warned_no_recipients:
                print(
                    "Telegram message skipped: no recipients configured. "
                    "Set TELEGRAM_CHAT_ID/TELEGRAM_CHAT_IDS or send /start to your bot."
                )
                self._warned_no_recipients = True
            return

        self._warned_no_recipients = False
        for chat_id in sorted(recipients):
            self._send_to_chat(chat_id, text)


def subscription_loop(
    notifier: Notifier,
    stop_event: threading.Event,
    poll_interval_seconds: int,
    long_poll_timeout_seconds: int,
) -> None:
    while not stop_event.is_set():
        try:
            notifier.process_subscriptions(long_poll_timeout_seconds=long_poll_timeout_seconds)
        except Exception as exc:  # noqa: BLE001
            print(f"Subscription loop error: {type(exc).__name__}: {exc}")

        if stop_event.wait(max(1, poll_interval_seconds)):
            return


def main() -> int:
    config = load_config()
    state_path = config.state_file
    state = load_state(state_path)
    notifier = Notifier()
    stop_event = threading.Event()
    subscription_thread: threading.Thread | None = None

    if notifier.telegram_token:
        subscription_thread = threading.Thread(
            target=subscription_loop,
            args=(
                notifier,
                stop_event,
                config.telegram_poll_interval_seconds,
                config.telegram_long_poll_timeout_seconds,
            ),
            daemon=True,
            name="telegram-subscription-loop",
        )
        subscription_thread.start()

    try:
        with sync_playwright() as p:
            try:
                context = start_browser_context(p, config)
            except Exception as exc:  # noqa: BLE001
                print(f"Failed to start browser context: {type(exc).__name__}: {exc}")
                return 1

            page = context.new_page()

            try:
                wait_for_verification(
                    page,
                    config.verify_timeout_seconds * 1000,
                    headless=config.headless,
                )
            except PWTimeout:
                if config.headless:
                    print("Checkpoint was not passed automatically in headless mode.")
                    print(
                        "Run once outside Docker with HEADLESS=false to warm profile, "
                        "then reuse PROFILE_DIR in Docker."
                    )
                else:
                    print("Checkpoint was not passed in time.")
                    print("Bot will continue and retry verification in background.")

            while True:
                try:
                    stats, metrics = fetch_payloads(
                        page,
                        config.verify_timeout_seconds * 1000,
                        headless=config.headless,
                    )
                    snap = build_snapshot(stats, metrics)
                except PWTimeout:
                    print("Checkpoint wait timeout while fetching payloads.")
                    if config.run_once:
                        break
                    time.sleep(config.interval_seconds)
                    continue
                except CheckpointRequired:
                    if config.headless:
                        print("Checkpoint is still active in headless mode.")
                        print(
                            "To unblock: run once outside Docker with HEADLESS=false "
                            "and reuse the same PROFILE_DIR."
                        )
                    else:
                        print("Checkpoint is still active. Pass verification in browser.")
                    if config.run_once:
                        break
                    time.sleep(config.interval_seconds)
                    continue
                except Exception as exc:  # noqa: BLE001
                    print(f"Fetch error: {type(exc).__name__}: {exc}")
                    if config.run_once:
                        break
                    time.sleep(config.interval_seconds)
                    continue

                prev_data = state.get("last_snapshot")
                prev_snap = Snapshot(**prev_data) if isinstance(prev_data, dict) else None

                events = detect_events(snap, state)
                sent_events = select_events_to_send(events, config.allow_extra_alerts)

                if sent_events:
                    message = format_alert_message(snap, prev_snap, sent_events)
                    notifier.send(message)
                    apply_sent_events(state, snap, sent_events)
                    state["last_alert_at"] = now_iso()
                else:
                    print(
                        f"[{now_iso()}] no alert | collateral={snap.collateral_pct:.3f}% | "
                        f"price={snap.shyusd_price:.6f} | apy={snap.apy_pct:.2f}% | tvl={snap.tvl:,.2f}"
                    )

                state["last_snapshot"] = asdict(snap)
                save_state(state_path, state)

                if config.run_once:
                    break

                time.sleep(config.interval_seconds)

            context.close()
    finally:
        stop_event.set()
        if subscription_thread is not None:
            subscription_thread.join(timeout=3)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
