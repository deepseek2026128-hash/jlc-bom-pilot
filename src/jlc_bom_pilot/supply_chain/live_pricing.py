"""Real-time LCSC / JLCPCB SMT price & stock client with 24-hour local disk cache.

Zero third-party dependencies (pure Python stdlib).

Architecture:
1. 24-hour atomic JSON disk cache (`~/.cache/jlc-bom-pilot/pricing_cache.json` by default).
2. Primary live API: `jlcsearch.tscircuit.com` (returns JLCPCB SMT `stock`, tiered USD
   `price` ladders, `is_basic`, `is_preferred`, `package`, `description`, `price_checked_at`).
3. Secondary fallback API: `wmsc.lcsc.com` public product detail endpoint (covers
   Extended / low-stock / out-of-stock parts absent from in-stock indexes).
4. Graceful offline fallback: any network error, timeout, or HTTP block returns `None`
   silently so unit tests, CI, and offline environments stay 100% deterministic.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
import json
import math
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

from jlc_bom_pilot import __version__
from jlc_bom_pilot.supply_chain.electrical_rules import is_fake_or_invalid_lcsc

DEFAULT_CACHE_TTL_SEC = 24 * 3600  # 24 hours
DEFAULT_USD_TO_CNY = 7.25
DEFAULT_TIMEOUT_SEC = 5.0
DEFAULT_USER_AGENT = f"jlc-bom-pilot/{__version__} (+https://github.com/deepseek2026128-hash/jlc-bom-pilot)"

JLCSEARCH_LIST_URL = "https://jlcsearch.tscircuit.com/components/list.json"
LCSC_DETAIL_URL = "https://wmsc.lcsc.com/ftps/wm/product/detail"


def default_cache_path() -> Path:
    env_path = os.environ.get("JLC_BOM_PRICING_CACHE", "").strip()
    if env_path:
        return Path(env_path)
    return Path.home() / ".cache" / "jlc-bom-pilot" / "pricing_cache.json"


def default_usd_to_cny() -> float:
    raw = os.environ.get("JLC_USD_TO_CNY", "").strip()
    if raw:
        try:
            val = float(raw)
            if math.isfinite(val) and val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_USD_TO_CNY


@dataclass
class LivePriceQuote:
    """Real-time or cached price, tiered breaks, stock, and Basic/Extended status for one LCSC part."""

    lcsc_part: str
    stock: int
    unit_price_cny: float
    price_tiers: list[dict[str, Any]] = field(default_factory=list)
    is_basic: bool | None = None
    is_preferred: bool = False
    mfr: str = ""
    manufacturer: str = ""
    package: str = ""
    description: str = ""
    category: str = ""
    subcategory: str = ""
    source: str = "live_jlcsearch"  # live_jlcsearch | live_lcsc_api | cached_24h
    price_checked_at: str = ""
    fetched_at_epoch: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def parse_jlcsearch_price_tiers(price_raw: Any, usd_to_cny: float = DEFAULT_USD_TO_CNY) -> list[dict[str, Any]]:
    """Parse jlcsearch tiered price string like `'1-999:0.0009,1000-2999:0.0007,50200-:0.0005'`."""
    if price_raw is None:
        return []
    text = str(price_raw).strip()
    if not text:
        return []

    tiers_by_qty: dict[int, dict[str, Any]] = {}
    # Single numeric price fallback (e.g. "0.02")
    if ":" not in text:
        try:
            usd = float(text)
            if math.isfinite(usd) and usd >= 0:
                return [{"min_qty": 1, "unit_price_usd": round(usd, 6), "unit_price_cny": round(usd * usd_to_cny, 6)}]
        except ValueError:
            return []

    for token in text.split(","):
        token = token.strip()
        if ":" not in token:
            continue
        qty_part, price_part = token.split(":", 1)
        m_qty = re.match(r"^\s*(\d+)", qty_part)
        if not m_qty:
            continue
        try:
            min_qty = max(1, int(m_qty.group(1)))
            usd = float(price_part.strip())
        except ValueError:
            continue
        if not math.isfinite(usd) or usd < 0:
            continue
        tiers_by_qty[min_qty] = {
            "min_qty": min_qty,
            "unit_price_usd": round(usd, 6),
            "unit_price_cny": round(usd * usd_to_cny, 6),
        }

    return [tiers_by_qty[k] for k in sorted(tiers_by_qty.keys())]


def parse_lcsc_price_tiers(price_list: Any, usd_to_cny: float = DEFAULT_USD_TO_CNY) -> list[dict[str, Any]]:
    """Parse LCSC `productPriceList` entries (`[{"ladder": 100, "usdPrice": 0.001}, ...]`)."""
    if not isinstance(price_list, list):
        return []
    tiers_by_qty: dict[int, dict[str, Any]] = {}
    for row in price_list:
        if not isinstance(row, dict):
            continue
        try:
            min_qty = max(1, int(row.get("ladder", 1)))
            usd_raw = row.get("usdPrice")
            if usd_raw is None:
                usd_raw = row.get("currencyPrice") or row.get("productPrice")
            if usd_raw is None:
                continue
            usd = float(usd_raw)
        except (ValueError, TypeError):
            continue
        if not math.isfinite(usd) or usd < 0:
            continue
        tiers_by_qty[min_qty] = {
            "min_qty": min_qty,
            "unit_price_usd": round(usd, 6),
            "unit_price_cny": round(usd * usd_to_cny, 6),
        }
    return [tiers_by_qty[k] for k in sorted(tiers_by_qty.keys())]


def select_unit_price_cny(
    price_tiers: list[dict[str, Any]],
    total_qty: int,
    fallback_price_cny: float,
) -> float:
    """Select the applicable volume-break unit price (CNY) for `total_qty`."""
    safe_fallback = fallback_price_cny if (math.isfinite(fallback_price_cny) and fallback_price_cny >= 0) else 0.0
    if not price_tiers:
        return safe_fallback
    qty = max(1, int(total_qty))
    valid_tiers: list[tuple[int, float]] = []
    for tier in price_tiers:
        if not isinstance(tier, dict):
            continue
        try:
            mq = max(1, int(tier.get("min_qty", 1)))
            val = float(tier["unit_price_cny"])
        except (KeyError, ValueError, TypeError):
            continue
        if math.isfinite(val) and val >= 0:
            valid_tiers.append((mq, val))
    if not valid_tiers:
        return safe_fallback
    valid_tiers.sort(key=lambda pair: pair[0])
    chosen_price = valid_tiers[0][1]
    for mq, val in valid_tiers:
        if mq <= qty:
            chosen_price = val
        else:
            break
    return chosen_price


def _default_http_get_json(url: str, timeout_sec: float) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "application/json",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object from {url}")
    return data


def _extract_lcsc_num(lcsc_part: str) -> int | None:
    code = (lcsc_part or "").strip().upper()
    if not code.startswith("C"):
        return None
    try:
        return int(code[1:])
    except ValueError:
        return None


class LivePriceStockClient:
    """Thread-safe, 24h-cached real-time JLCPCB/LCSC price and stock lookup client."""

    def __init__(
        self,
        cache_path: str | Path | None = None,
        cache_ttl_sec: int = DEFAULT_CACHE_TTL_SEC,
        usd_to_cny: float | None = None,
        timeout_sec: float = DEFAULT_TIMEOUT_SEC,
        http_get_json: Callable[[str, float], dict[str, Any]] | None = None,
        now_fn: Callable[[], float] | None = None,
    ) -> None:
        self.cache_path = Path(cache_path) if cache_path is not None else default_cache_path()
        self.cache_ttl_sec = int(cache_ttl_sec)
        self.usd_to_cny = float(usd_to_cny) if usd_to_cny is not None else default_usd_to_cny()
        self.timeout_sec = float(timeout_sec)
        self._http_get_json = http_get_json or _default_http_get_json
        self._now = now_fn or time.time
        self._lock = threading.Lock()
        self._cache: dict[str, dict[str, Any]] = {}
        self._cache_dirty = False
        self._load_cache()

    def _load_cache(self) -> None:
        if self.cache_ttl_sec <= 0 or not self.cache_path.exists():
            return
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("entries"), dict):
                self._cache = {
                    str(k).upper(): v
                    for k, v in data["entries"].items()
                    if isinstance(v, dict)
                }
        except (OSError, json.JSONDecodeError, ValueError):
            self._cache = {}

    def save_cache(self) -> None:
        """Persist in-memory pricing cache atomically to disk."""
        if self.cache_ttl_sec <= 0:
            return
        with self._lock:
            if not self._cache_dirty:
                return
            payload = {
                "version": 1,
                "usd_to_cny": self.usd_to_cny,
                "updated_at_epoch": self._now(),
                "entries": dict(self._cache),
            }
            self._cache_dirty = False
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=".pricing_cache_", suffix=".tmp", dir=str(self.cache_path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as tf:
                    json.dump(payload, tf, ensure_ascii=False, indent=2)
                os.replace(tmp_name, self.cache_path)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
        except OSError:
            # Non-writable cache directory must never break optimization
            pass

    def _get_cached(self, lcsc_code: str) -> LivePriceQuote | None:
        if self.cache_ttl_sec <= 0:
            return None
        with self._lock:
            entry = self._cache.get(lcsc_code)
            if not isinstance(entry, dict):
                return None
            try:
                fetched = float(entry.get("fetched_at_epoch", 0.0))
            except (ValueError, TypeError):
                return None
            if not math.isfinite(fetched) or self._now() - fetched > self.cache_ttl_sec:
                return None
            cloned = dict(entry)
        cloned["source"] = "cached_24h"
        try:
            stock = int(cloned.get("stock"))
            unit_cny = float(cloned.get("unit_price_cny"))
            if stock < 0 or not math.isfinite(unit_cny) or unit_cny < 0:
                return None
            cloned["stock"] = stock
            cloned["unit_price_cny"] = unit_cny
            cloned["fetched_at_epoch"] = fetched
            return LivePriceQuote(**cloned)
        except (TypeError, ValueError):
            return None

    def _put_cached(self, quote: LivePriceQuote) -> None:
        if self.cache_ttl_sec <= 0:
            return
        with self._lock:
            self._cache[quote.lcsc_part.upper()] = quote.to_dict()
            self._cache_dirty = True

    def _fetch_from_jlcsearch(self, lcsc_code: str) -> LivePriceQuote | None:
        num = _extract_lcsc_num(lcsc_code)
        if num is None:
            return None
        qs = urllib.parse.urlencode({"search": lcsc_code, "full": "true"})
        url = f"{JLCSEARCH_LIST_URL}?{qs}"
        data = self._http_get_json(url, self.timeout_sec)
        comps = data.get("components")
        if not isinstance(comps, list):
            return None
        match = None
        for row in comps:
            if not isinstance(row, dict):
                continue
            try:
                if int(row.get("lcsc", -1)) == num:
                    match = row
                    break
            except (ValueError, TypeError):
                continue
        if match is None:
            return None
        return self._row_to_jlcsearch_quote(match)

    def _row_to_jlcsearch_quote(self, row: dict[str, Any]) -> LivePriceQuote | None:
        try:
            lcsc_num = int(row["lcsc"])
        except (KeyError, ValueError, TypeError):
            return None
        lcsc_code = f"C{lcsc_num}"
        tiers = parse_jlcsearch_price_tiers(row.get("price"), usd_to_cny=self.usd_to_cny)
        if not tiers and row.get("price1") is not None:
            tiers = parse_jlcsearch_price_tiers(row.get("price1"), usd_to_cny=self.usd_to_cny)
        unit_cny = select_unit_price_cny(tiers, 1, fallback_price_cny=0.05)
        try:
            stock = max(0, int(row.get("stock") or 0))
        except (ValueError, TypeError):
            stock = 0
        is_basic_raw = row.get("is_basic")
        is_basic = bool(is_basic_raw) if is_basic_raw is not None else None
        return LivePriceQuote(
            lcsc_part=lcsc_code,
            stock=stock,
            unit_price_cny=round(unit_cny, 6),
            price_tiers=tiers,
            is_basic=is_basic,
            is_preferred=bool(row.get("is_preferred", False)),
            mfr=str(row.get("mfr") or "").strip(),
            manufacturer="",
            package=str(row.get("package") or "").strip(),
            description=str(row.get("description") or "").strip(),
            category=str(row.get("category") or "").strip(),
            subcategory=str(row.get("subcategory") or "").strip(),
            source="live_jlcsearch",
            price_checked_at=str(row.get("price_checked_at") or "").strip(),
            fetched_at_epoch=self._now(),
        )

    def _fetch_from_lcsc_api(self, lcsc_code: str) -> LivePriceQuote | None:
        qs = urllib.parse.urlencode({"productCode": lcsc_code})
        url = f"{LCSC_DETAIL_URL}?{qs}"
        data = self._http_get_json(url, self.timeout_sec)
        if data.get("code") != 200 or not isinstance(data.get("result"), dict):
            return None
        res = data["result"]
        if str(res.get("productCode", "")).strip().upper() != lcsc_code:
            return None
        tiers = parse_lcsc_price_tiers(res.get("productPriceList"), usd_to_cny=self.usd_to_cny)
        unit_cny = select_unit_price_cny(tiers, 1, fallback_price_cny=0.10)
        try:
            stock = max(0, int(res.get("stockNumber") or 0))
        except (ValueError, TypeError):
            stock = 0
        return LivePriceQuote(
            lcsc_part=lcsc_code,
            stock=stock,
            unit_price_cny=round(unit_cny, 6),
            price_tiers=tiers,
            is_basic=None,  # LCSC retail API does not carry JLCPCB SMT Basic flag
            is_preferred=False,
            mfr=str(res.get("productModel") or "").strip(),
            manufacturer=str(res.get("brandNameEn") or "").strip(),
            package=str(res.get("encapStandard") or "").strip(),
            description=str(res.get("productNameEn") or res.get("productKeyAttributes") or "").strip(),
            category=str(res.get("parentCatalogName") or "").strip(),
            subcategory=str(res.get("catalogName") or "").strip(),
            source="live_lcsc_api",
            price_checked_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self._now())),
            fetched_at_epoch=self._now(),
        )

    def fetch_one(self, lcsc_part: str) -> LivePriceQuote | None:
        """Fetch live or 24h-cached quote for one LCSC part code; returns `None` on offline/miss."""
        code = (lcsc_part or "").strip().upper()
        if is_fake_or_invalid_lcsc(code):
            return None

        cached = self._get_cached(code)
        if cached is not None:
            return cached

        quote: LivePriceQuote | None = None
        try:
            quote = self._fetch_from_jlcsearch(code)
        except Exception:
            quote = None

        if quote is None:
            try:
                quote = self._fetch_from_lcsc_api(code)
            except Exception:
                quote = None

        if quote is not None:
            self._put_cached(quote)
        return quote

    def fetch_batch(
        self,
        lcsc_parts: list[str],
        max_workers: int = 10,
    ) -> tuple[dict[str, LivePriceQuote], dict[str, Any]]:
        """Batch-fetch quotes in parallel using 24h disk cache first, saving cache once at the end."""
        unique_valid = sorted(
            {
                (c or "").strip().upper()
                for c in lcsc_parts
                if not is_fake_or_invalid_lcsc(c)
            }
        )
        quotes: dict[str, LivePriceQuote] = {}
        misses_to_fetch: list[str] = []
        cache_hits = 0

        for code in unique_valid:
            cached = self._get_cached(code)
            if cached is not None:
                quotes[code] = cached
                cache_hits += 1
            else:
                misses_to_fetch.append(code)

        live_jlc_hits = 0
        live_lcsc_hits = 0
        not_found_or_offline = 0

        if misses_to_fetch:
            workers = max(1, min(max_workers, len(misses_to_fetch)))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                fut_map = {pool.submit(self.fetch_one, code): code for code in misses_to_fetch}
                for fut in as_completed(fut_map):
                    code = fut_map[fut]
                    try:
                        q = fut.result()
                    except Exception:
                        q = None
                    if q is None:
                        not_found_or_offline += 1
                    else:
                        quotes[code] = q
                        if q.source == "live_jlcsearch":
                            live_jlc_hits += 1
                        elif q.source == "live_lcsc_api":
                            live_lcsc_hits += 1

        self.save_cache()
        stats = {
            "requested": len(unique_valid),
            "resolved": len(quotes),
            "cache_hits": cache_hits,
            "live_jlcsearch_hits": live_jlc_hits,
            "live_lcsc_fallback_hits": live_lcsc_hits,
            "misses_or_offline": not_found_or_offline,
            "cache_path": str(self.cache_path),
            "usd_to_cny": self.usd_to_cny,
        }
        return quotes, stats

    def search_candidates(
        self,
        query: str,
        package: str = "",
        basic_only: bool = False,
        limit: int = 8,
        save_cache: bool = True,
    ) -> list[LivePriceQuote]:
        """Search jlcsearch for live JLCPCB SMT candidates (prioritizing Basic Parts in stock)."""
        q_str = (query or "").strip()
        if not q_str:
            return []
        params: dict[str, Any] = {"search": q_str, "full": "true", "limit": max(20, limit * 4)}
        if package and package.strip():
            params["package"] = package.strip()
        url = f"{JLCSEARCH_LIST_URL}?{urllib.parse.urlencode(params)}"
        try:
            data = self._http_get_json(url, self.timeout_sec)
        except Exception:
            return []
        comps = data.get("components")
        if not isinstance(comps, list):
            return []

        results: list[LivePriceQuote] = []
        for row in comps:
            if not isinstance(row, dict):
                continue
            q = self._row_to_jlcsearch_quote(row)
            if q is None:
                continue
            if basic_only and q.is_basic is not True:
                continue
            self._put_cached(q)
            results.append(q)

        results.sort(
            key=lambda x: (
                0 if x.is_basic is True else 1,
                0 if x.stock > 0 else 1,
                x.unit_price_cny,
                -x.stock,
            )
        )
        if save_cache:
            self.save_cache()
        return results[:limit]

    def search_candidates_batch(
        self,
        specs: list[tuple[str, str]],
        basic_only: bool = True,
        limit: int = 4,
        max_workers: int = 8,
    ) -> list[LivePriceQuote]:
        """Run multiple `(query, package)` candidate searches in parallel and save cache once."""
        if not specs:
            return []
        deduped = list(dict.fromkeys((q.strip(), p.strip()) for q, p in specs if q.strip()))
        all_quotes: list[LivePriceQuote] = []
        workers = max(1, min(max_workers, len(deduped)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [
                pool.submit(
                    self.search_candidates,
                    q,
                    p,
                    basic_only,
                    limit,
                    False,
                )
                for q, p in deduped
            ]
            for fut in as_completed(futs):
                try:
                    all_quotes.extend(fut.result())
                except Exception:
                    continue
        self.save_cache()
        return all_quotes
