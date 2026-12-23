import json
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as FuturesTimeout
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

_TZ = ZoneInfo("Asia/Taipei")

from config import REPORTS_DIR, FORCE_REBUILD
from fetcher import twse_client, tpex_client
from fetcher.market_calendar import roc_to_date, is_trading_day
from processor import index_stats, market_breadth, movers, institutional, ai_summary, market_trend, sector_flow, sector_breadth, summary_viz
from fetcher import price_cache, exrights, inst_flow_cache, shares
from generator import renderer, index_builder, today_builder

logger = logging.getLogger(__name__)


def _safe(fn, *args, **kwargs) -> dict:
    try:
        return {"ok": True, "data": fn(*args, **kwargs)}
    except Exception as e:
        logger.error(f"{fn.__name__} failed: {e}", exc_info=True)
        return {"ok": False, "error": str(e)}


def _build_price_lookup(stock_list: list[dict], code_field: str, price_field: str) -> dict:
    result = {}
    for s in stock_list:
        try:
            code = str(s.get(code_field, "")).strip()
            val  = str(s.get(price_field, "0")).replace(",", "").strip()
            result[code] = float(val) if val and val not in ("---", "--", "") else 0.0
        except (ValueError, TypeError):
            pass
    return result


def _parallel_fetch(tasks: dict) -> dict:
    raw = {}
    with ThreadPoolExecutor(max_workers=5) as pool:
        future_map = {pool.submit(fn, *args): key for key, (fn, args) in tasks.items()}
        try:
            for future in as_completed(future_map, timeout=90):
                key = future_map[future]
                try:
                    raw[key] = future.result(timeout=30)
                except Exception as e:
                    logger.error(f"Fetch {key} failed: {e}")
                    raw[key] = None
        except FuturesTimeout:
            # Some API calls didn't finish — mark them as None and continue
            for future, key in future_map.items():
                if key not in raw:
                    logger.error(f"Fetch {key} timed out (global 90s limit)")
                    raw[key] = None
    return raw


def _detect_data_date(twse_stocks: list | None, twse_index: list | None) -> date | None:
    """Read actual data date from STOCK_DAY_ALL or MI_INDEX response."""
    for source in (twse_stocks, twse_index):
        if source:
            raw_date = source[0].get("Date") or source[0].get("日期")
            if raw_date:
                try:
                    return roc_to_date(str(raw_date).strip())
                except Exception:
                    pass
    return None


def _refresh_prev_day(actual_date: date) -> None:
    """15:00 那輪的 STOCK_DAY_ALL / T86 是初版：常還沒併入鉅額交易、投信欄事後會更正，
    但 price/inst 快取只在當天第一次完整建置時寫一次（2026-10-04 稽核：14 天裡 8 天
    量值偏差、投信市場合計單日差到 42 億）。隔天用吃日期的端點（終版）覆蓋前一交易日。"""
    import time
    from backfill_prices import _fetch_day, _fetch_tpex_day
    from backfill_inst import _fetch_t86, _fetch_tpex

    prev = next((d for d in (actual_date - timedelta(days=i) for i in range(1, 11))
                 if price_cache.load(d)), None)
    if prev is None:
        return
    tw = _fetch_day(prev)
    tp = _fetch_tpex_day(prev)
    if tw and tp:
        n = price_cache.refresh_volume(prev, {**tw, **tp})
        logger.info(f"{prev} price v/a 終版覆蓋 {n} 檔")
    time.sleep(2)
    t86 = _fetch_t86(prev)
    tpex = _fetch_tpex(prev)
    if t86 and tpex:
        prices = {c: px["c"] for c, px in price_cache.load(prev).items()}
        if inst_flow_cache.save(prev, t86, tpex, prices, prices):
            logger.info(f"{prev} 法人快取終版覆蓋")


def build(target_date: date) -> "bool | str":
    """回傳 True（完整報告）/ "partial"（只寫了 today.json）/ False（沒東西可部署）。"""
    # 當天報告已完成 → 不必再打 13 個 API 才發現沒事做。cron-job.org 19:00 之後每小時
    # 一班，報告多半第一班就建好，後面幾班原本每班都白打一輪（TPEX 有請求數上限）。
    # 兩個條件都要：報告在但 today.json 沒標 complete 代表上一輪收尾沒走完，照常重跑。
    if not FORCE_REBUILD and (REPORTS_DIR / f"{target_date.isoformat()}.html").exists():
        try:
            tj = json.loads(today_builder.TODAY_JSON.read_text(encoding="utf-8"))
        except Exception:
            tj = {}
        if tj.get("date") == target_date.isoformat() and tj.get("complete"):
            logger.info(f"Report for {target_date.isoformat()} already complete — skipping fetch")
            return False

    logger.info(f"Fetching market data (requested date: {target_date.isoformat()})")

    today_str = target_date.strftime("%Y%m%d")

    # ── Fetch all endpoints in parallel ────────────────────────────────────
    # All TWSE legacy endpoints return current-day data without a date param.
    raw = _parallel_fetch({
        "twse_index":  (twse_client.fetch_taiex_index,  [today_str]),
        "twse_stocks": (twse_client.fetch_stock_day_all, [today_str]),
        "twse_bfi82u": (twse_client.fetch_bfi82u,        []),
        "twse_t86":    (twse_client.fetch_t86,           []),
        "twse_twt84u":    (twse_client.fetch_twt84u,         [today_str]),
        "tpex_daily":     (tpex_client.fetch_daily_quotes,   [target_date]),
        "tpex_daily_lite": (tpex_client.fetch_daily_quotes_lite, [target_date]),
        "tpex_highlight": (tpex_client.fetch_highlight,       [target_date]),
        "tpex_3sum":   (tpex_client.fetch_3insti_summary,[target_date]),
        "tpex_qfii":   (tpex_client.fetch_3insti_qfii,   [target_date]),
        "tpex_trust":  (tpex_client.fetch_3insti_trust,  [target_date]),
        "tpex_all":    (tpex_client.fetch_3insti_all,    [target_date]),
        "tpex_esb":    (tpex_client.fetch_esb_quotes,    [target_date]),
        "fmtqik":      (twse_client.fetch_fmtqik,        [today_str]),
    })

    # tpex_daily 含權證 5.4MB，GitHub runner 連 TPEX 慢時常撞 90s 上限（2026-12-23 連四班）
    if not raw.get("tpex_daily") and raw.get("tpex_daily_lite"):
        logger.warning("tpex_daily 沒抓到，改用 tpex_daily_lite（量值不含零股/盤後）")
        raw["tpex_daily"] = raw["tpex_daily_lite"]

    # Determine actual data date from STOCK_DAY_ALL / MI_5MINS_HIST response
    actual_date = _detect_data_date(raw.get("twse_stocks"), raw.get("twse_index"))
    if actual_date is None:
        actual_date = target_date
        logger.warning("Could not detect data date from API; using requested date")
    else:
        logger.info(f"Actual data date from API: {actual_date.isoformat()}")

    today_tw = datetime.now(_TZ).date()

    # ── Garbage-date guard ──────────────────────────────────────────────────
    # TWSE legacy APIs occasionally return junk dates (e.g. 2017-12-18). A date
    # far from the requested one means the whole payload is unreliable — don't
    # build a report from it, and don't pass it to other endpoints (TWT84U
    # rejects pre-2005 dates with "查詢日期小於94年12月19日").
    if abs((actual_date - target_date).days) > 7:
        logger.error(f"Implausible data date {actual_date.isoformat()} (requested {target_date.isoformat()}) — treating fetch as failed")
        if is_trading_day(today_tw):
            updated = today_builder.build(today_tw, {}, complete=False)
            if updated:
                renderer.copy_static()
                index_builder.rebuild()
            return "partial" if updated else False
        return False

    # If API returned a different date than requested, re-fetch date-sensitive
    # endpoints for the actual date. (target_date may be today while stocks are
    # still yesterday's data, e.g. when force-rebuilding yesterday's report.)
    actual_date_str = actual_date.strftime("%Y%m%d")
    if actual_date_str != today_str:
        logger.info(f"Re-fetching TWT84U/FMTQIK/index for actual date {actual_date_str}")
        try:
            raw["twse_twt84u"] = twse_client.fetch_twt84u(actual_date_str)
        except Exception as e:
            logger.warning(f"Re-fetch TWT84U failed: {e}")
            raw["twse_twt84u"] = {}
        try:
            raw["fmtqik"] = twse_client.fetch_fmtqik(actual_date_str)
        except Exception as e:
            logger.warning(f"Re-fetch FMTQIK failed: {e}")
            raw["fmtqik"] = None
        try:
            raw["twse_index"] = twse_client.fetch_taiex_index(actual_date_str)
        except Exception as e:
            logger.warning(f"Re-fetch index failed: {e}")
            raw["twse_index"] = None

    # ── Today-is-trading-day but data still yesterday? → show "更新中" for today ──
    if actual_date < today_tw and is_trading_day(today_tw) and not FORCE_REBUILD:
        logger.info(f"API still returning {actual_date.isoformat()} but today {today_tw.isoformat()} is a trading day — writing partial today.json")
        updated = today_builder.build(today_tw, {}, complete=False)
        if updated:
            renderer.copy_static()
            index_builder.rebuild()
        return "partial" if updated else False

    # ── Completeness gate ───────────────────────────────────────────────────
    # Institutional data must exist AND be dated to actual_date before full report.
    def _inst_date_ok() -> tuple[bool, list[str]]:
        stale = []
        # TWSE T86 / BFI82U: top-level 'date' field in YYYYMMDD
        for key in ("twse_t86", "twse_bfi82u"):
            d = raw.get(key)
            if not d:
                stale.append(f"{key}=missing")
                continue
            raw_d = str(d.get("date", "")).strip()
            try:
                inst_date = date.fromisoformat(f"{raw_d[:4]}-{raw_d[4:6]}-{raw_d[6:8]}")
            except Exception:
                stale.append(f"{key}=bad_date({raw_d})")
                continue
            if inst_date != actual_date:
                stale.append(f"{key}={inst_date.isoformat()}")
        # TPEX 3sum / 3all: per-row 'Date' in ROC compact
        for key in ("tpex_3sum", "tpex_all"):
            rows = raw.get(key)
            if not rows:
                stale.append(f"{key}=missing")
                continue
            inst_date = tpex_client.get_tpex_data_date(rows)
            if inst_date is None:
                stale.append(f"{key}=no_date")
            elif inst_date != actual_date:
                stale.append(f"{key}={inst_date.isoformat()}")
        # TPEX daily quotes: _filter_date already enforces the date — empty means stale/missing
        if not raw.get("tpex_daily"):
            stale.append("tpex_daily=missing")
        # TWSE STOCK_DAY_ALL: required for 上市 breadth/movers AND for twse_prices
        # (closing prices that convert institutional 張 → 億). A transient fetch
        # failure here zeroes 上市 breadth and all TWSE institutional 億 amounts,
        # so gate on it rather than shipping a hollow "complete" report.
        if not raw.get("twse_stocks"):
            stale.append("twse_stocks=missing")
        return (len(stale) == 0, stale)

    ok, stale = _inst_date_ok()
    if not ok:
        logger.info(f"Institutional data not ready for {actual_date.isoformat()}: {stale} — writing partial today.json")
        # twse_stocks 缺席時這份 raw 是空殼：breadth / movers 全歸零，寫進 today.json
        # 就是「加權有指數、上市 0 家」的半殘快照。更糟的是它跟上一輪不同 → 回
        # "partial" → update.py exit 0（宣稱有新產出）→ 觸發 Tier A → 過了 17:00
        # 寬限線就是紅燈。2026-08-20 實際發生：TWSE 個股檔延到 21:00 才更新，但
        # MI_5MINS_HIST（大盤）19:00 就翻到當日，_detect_data_date 的 fallback 因此
        # 樂觀採信新日期，走進這個分支。
        # 這種輪次沒有任何比上一輪多的東西，所以退化成 date-only placeholder，交給
        # today_builder 的「不覆蓋更好的快照」守則吃掉 → False → exit 2 安靜重試。
        payload_raw = raw if raw.get("twse_stocks") else {}
        updated = today_builder.build(actual_date, payload_raw, complete=False)
        if updated:
            renderer.copy_static()
            index_builder.rebuild()
        return "partial" if updated else False

    output_path = REPORTS_DIR / f"{actual_date.isoformat()}.html"
    if output_path.exists() and not FORCE_REBUILD:
        logger.info(f"Report already exists: {output_path}, skipping (set FORCE_REBUILD=True to override)")
        return False

    # 除權息參考價: build 當下自抓(今天+回補7天),還原鏈才不會有跨專案時間差。
    # 失敗只降級為未還原,不擋報告。market_trend 的還原鏈與 movers/breadth
    # 的除息日基準都吃這份 cache,所以必須排在 sections 之前。
    try:
        exrights.update(actual_date)
    except Exception as e:
        logger.warning(f"exrights.update failed: {e}")
    try:
        ex_refs = exrights.load_refs().get(actual_date.isoformat(), {})
    except Exception as e:
        logger.warning(f"exrights.load_refs failed: {e}")
        ex_refs = {}

    # ── Price lookups ───────────────────────────────────────────────────────
    twse_prices = _build_price_lookup(raw.get("twse_stocks") or [], "Code", "ClosingPrice")
    tpex_prices = _build_price_lookup(raw.get("tpex_daily") or [],  "SecuritiesCompanyCode", "Close")

    # ── Process sections ────────────────────────────────────────────────────
    sections = {}

    sections["taiex"] = _safe(
        index_stats.build,
        raw.get("twse_index") or [],
        raw.get("twse_stocks") or [],
        raw.get("fmtqik"),
    )
    sections["breadth"] = _safe(
        market_breadth.build,
        raw.get("twse_stocks") or [],
        raw.get("tpex_daily") or [],
        raw.get("tpex_esb") or [],
        raw.get("twse_twt84u") or {},
        raw.get("tpex_highlight") or {},
        ex_refs,
    )
    sections["institutional"] = _safe(
        institutional.build,
        raw.get("twse_bfi82u") or {},
        raw.get("tpex_3sum") or [],
    )
    sections["movers"] = _safe(
        movers.build,
        raw.get("twse_stocks") or [],
        raw.get("tpex_daily") or [],
        ex_refs,
    )
    # 單日法人買賣超個股/子類股（foreign/trust/combined/dealer/sector_merged）2026-09-13 起
    # 不再算：那兩個區塊已併進 sector_flow 的「今日」欄。
    try:
        _refresh_prev_day(actual_date)
    except Exception as e:
        logger.warning(f"前一交易日終版覆蓋失敗（沿用初版）: {e}")

    # ── Price cache: save today → compute trend metrics ─────────────────────
    try:
        price_cache.save(actual_date, raw.get("twse_stocks") or [], raw.get("tpex_daily") or [])
    except Exception as e:
        logger.warning(f"price_cache.save failed: {e}")

    sections["market_trend"] = _safe(market_trend.build, actual_date)

    # ── 法人流向快取: 存今天 → 算 5/20 日子類股資金流向 ──────────────────────
    # 只在 completeness gate 過關的路徑上跑（partial 那條在上面就 return 了），
    # 半份資料寫進去不會報錯，只會讓 5/20 日累計安靜偏小。
    try:
        inst_flow_cache.save(actual_date, raw.get("twse_t86") or {},
                             raw.get("tpex_all") or [], twse_prices, tpex_prices)
    except Exception as e:
        logger.warning(f"inst_flow_cache.save failed: {e}")

    # 發行股數（市值比用）。只有最新快照，抓失敗沿用舊檔，不擋報告。
    try:
        shares.update()
    except Exception as e:
        logger.warning(f"shares.update failed: {e}")

    sections["sector_flow"] = _safe(sector_flow.build, actual_date)
    sections["sector_breadth"] = _safe(sector_breadth.build, actual_date)
    # 漲跌幅前 100 補脈絡欄 + 52 週新高低清單（吃上面兩個 section；哪個沒好就少哪幾欄）
    if sections["movers"]["ok"]:
        movers.enrich(
            sections["movers"]["data"],
            sections["sector_breadth"]["data"].get("stocks") if sections["sector_breadth"]["ok"] else None,
            sections["sector_flow"]["data"].get("by_code") if sections["sector_flow"]["ok"] else None,
        )

    # 盤勢總覽：圖表吃結構化資料，AI 只寫結論
    sections["summary_viz"] = _safe(summary_viz.build, sections)
    # AI summary last so its prompt can draw on every other section
    sections["ai_summary"] = _safe(
        ai_summary.build,
        sections,
        actual_date.isoformat(),
    )

    # ── Render & save ───────────────────────────────────────────────────────
    generated_at = datetime.now(_TZ).strftime("%Y-%m-%d %H:%M:%S")
    renderer.render_report(actual_date, sections, output_path, generated_at)
    today_builder.build(actual_date, raw, complete=True)
    renderer.copy_static()
    index_builder.rebuild()

    logger.info(f"Report saved: {output_path}")
    return True
