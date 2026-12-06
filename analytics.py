"""usage-meter: аналитика — активность (heatmap/часы/стрики), инструменты, фоновые задачи, сравнение моделей, экономия кэша.

Источники: state.db Hermes (messages, session_model_usage — полная история) и наша events.sqlite3 (точные замеры
скорости/TTFT с момента установки). Только чтение.
"""
from __future__ import annotations

import logging
import sys
import time
from contextlib import closing
from datetime import datetime, timedelta
from typing import Any, Optional

core = sys.modules["usage_meter_core"]
log = logging.getLogger("usage_meter")


def _since(range_name: str) -> float:
    now = time.time()
    today0 = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    return {"5h": now - 5 * 3600, "day": today0, "week": now - 7 * 86400, "month": now - 30 * 86400,
            "year": now - 365 * 86400, "all": 0.0}.get(range_name, today0)


def _pct(vals: list, p: float) -> Optional[float]:
    if not vals:
        return None
    s = sorted(vals)
    return s[min(len(s) - 1, int(round((len(s) - 1) * p)))]


# ------------------------------------------------------------------ тарифы (для экономии кэша)
def rates(model: str, provider: Optional[str]) -> Optional[tuple[float, float, float]]:
    """(вход, выход, чтение кэша) USD за 1 млн: сначала штатный прайс Hermes, затем наша таблица/настройки."""
    own = core._price_for(model)
    if own:
        return own
    try:
        from agent.usage_pricing import get_pricing_entry
        e = get_pricing_entry(model, provider=provider)
        if e and e.input_cost_per_million is not None and e.output_cost_per_million is not None:
            cr = e.cache_read_cost_per_million if e.cache_read_cost_per_million is not None else e.input_cost_per_million
            return (float(e.input_cost_per_million), float(e.output_cost_per_million), float(cr))
    except Exception:
        pass
    return None


# ------------------------------------------------------------------ активность
def activity(days: int = 365) -> dict:
    """Heatmap по дням (токены и сообщения), распределение по часам и дням недели, стрики."""
    now = time.time()
    since = now - days * 86400
    out: dict = {"days": [], "hours": [0] * 24, "weekdays": [0] * 7, "streak": 0, "longest_streak": 0,
                 "active_days": 0, "best_day": None, "best_hour": None}
    msg_by_day: dict[str, int] = {}
    try:
        with closing(core._state_db()) as db:
            for r in db.execute(
                    "SELECT strftime('%Y-%m-%d', timestamp, 'unixepoch', 'localtime') d, "
                    "CAST(strftime('%H', timestamp, 'unixepoch', 'localtime') AS INTEGER) h, "
                    "CAST(strftime('%w', timestamp, 'unixepoch', 'localtime') AS INTEGER) w, COUNT(*) n "
                    "FROM messages WHERE role='user' AND timestamp >= ? GROUP BY d, h, w", (since,)):
                msg_by_day[r["d"]] = msg_by_day.get(r["d"], 0) + r["n"]
                out["hours"][r["h"]] += r["n"]
                out["weekdays"][(r["w"] + 6) % 7] += r["n"]  # 0 = понедельник
    except Exception:
        log.debug("usage-meter: activity messages failed", exc_info=True)

    # токены по дням: события (точно) + итоги сессий, размазанные по времени активности
    tok_by_day: dict[str, float] = {}
    try:
        with closing(core._state_db()) as sdb:
            sessions = core._load_sessions(sdb, since, None)
        records = core._build_records(sessions, core._read_events(since, None), now)
        for r in records:
            t0, t1, total = r["t0"], max(r["t1"], r["t0"]), core.tsum(r["tok"])
            if t1 <= t0:
                k = datetime.fromtimestamp(t0).strftime("%Y-%m-%d")
                tok_by_day[k] = tok_by_day.get(k, 0) + total
                continue
            d = datetime.fromtimestamp(t0).replace(hour=0, minute=0, second=0, microsecond=0)
            while d.timestamp() < t1:
                nxt = d + timedelta(days=1)
                f = max(0.0, min(t1, nxt.timestamp()) - max(t0, d.timestamp())) / (t1 - t0)
                if f > 0:
                    k = d.strftime("%Y-%m-%d")
                    tok_by_day[k] = tok_by_day.get(k, 0) + total * f
                d = nxt
    except Exception:
        log.debug("usage-meter: activity tokens failed", exc_info=True)

    start = datetime.fromtimestamp(since).date()
    today = datetime.now().date()
    cur = start
    while cur <= today:
        k = cur.isoformat()
        out["days"].append({"d": k, "tokens": round(tok_by_day.get(k, 0)), "msgs": msg_by_day.get(k, 0)})
        cur += timedelta(days=1)
    active = [x for x in out["days"] if x["msgs"] > 0]
    out["active_days"] = len(active)
    run = best = 0
    for x in out["days"]:
        run = run + 1 if x["msgs"] > 0 else 0
        best = max(best, run)
    out["longest_streak"] = best
    s = 0
    for x in reversed(out["days"]):
        if x["msgs"] > 0:
            s += 1
        elif x["d"] == today.isoformat():
            continue  # сегодня ещё может не быть сообщений
        else:
            break
    out["streak"] = s
    if active:
        b = max(out["days"], key=lambda x: x["tokens"])
        out["best_day"] = b if b["tokens"] else None
    if any(out["hours"]):
        out["best_hour"] = max(range(24), key=lambda h: out["hours"][h])
    return out


# ------------------------------------------------------------------ инструменты и фоновые задачи
def tools(range_name: str, limit: int = 15) -> list[dict]:
    since = _since(range_name)
    try:
        with closing(core._state_db()) as db:
            rows = db.execute("SELECT tool_name, COUNT(*) n FROM messages WHERE role='tool' AND tool_name IS NOT NULL "
                              "AND timestamp >= ? GROUP BY tool_name ORDER BY n DESC LIMIT ?", (since, limit)).fetchall()
        total = sum(r["n"] for r in rows) or 1
        return [{"tool": r["tool_name"], "calls": r["n"], "share": r["n"] / total * 100} for r in rows]
    except Exception:
        return []


def aux_tasks(range_name: str) -> dict:
    """Фоновая работа Hermes (title, compression, review, cache_warm...) против основных ходов."""
    since = _since(range_name)
    res: dict = {"tasks": [], "aux_tokens": 0, "main_tokens": 0}
    try:
        with closing(core._state_db()) as db:
            for r in db.execute("SELECT task, SUM(api_call_count) calls, SUM(input_tokens+output_tokens+cache_write_tokens) tok "
                                "FROM session_model_usage WHERE COALESCE(last_seen, 0) >= ? GROUP BY task", (since,)):
                tok = r["tok"] or 0
                if r["task"]:
                    res["tasks"].append({"task": r["task"], "calls": r["calls"] or 0, "tokens": tok})
                    res["aux_tokens"] += tok
                else:
                    res["main_tokens"] += tok
        res["tasks"].sort(key=lambda x: -x["tokens"])
    except Exception:
        pass
    return res


# ------------------------------------------------------------------ сравнение моделей
def models_table(range_name: str) -> list[dict]:
    """Модели: вызовы, токены, доля кэша, скорость (ток/с), TTFT, ошибки, цена и экономия от кэша."""
    since = _since(range_name)
    fx = core.get_fx()["usd_rub"]
    rows: dict[tuple, dict] = {}
    try:
        with closing(core._state_db()) as db:
            for r in db.execute("SELECT model, billing_provider p, SUM(api_call_count) calls, SUM(input_tokens) i, SUM(output_tokens) o, "
                                "SUM(cache_read_tokens) cr, SUM(cache_write_tokens) cw, SUM(estimated_cost_usd) est, SUM(actual_cost_usd) act "
                                "FROM session_model_usage WHERE COALESCE(last_seen, 0) >= ? AND task = '' GROUP BY model, billing_provider", (since,)):
                rows[(r["p"], r["model"])] = {"provider": r["p"], "model": r["model"], "calls": r["calls"] or 0,
                    "input": r["i"] or 0, "output": r["o"] or 0, "cache_read": r["cr"] or 0, "cache_write": r["cw"] or 0,
                    "usd_hermes": (r["act"] or r["est"] or 0.0), "tps": None, "ttft_p50": None, "ttft_p90": None, "errors": 0}
    except Exception:
        log.debug("usage-meter: models_table sessions failed", exc_info=True)
    try:
        with closing(core._events_conn(readonly=True)) as db:
            speed: dict[tuple, list] = {}
            for r in db.execute("SELECT provider, model, output, duration, ttft FROM events WHERE ts >= ?", (since,)):
                k = (r["provider"], r["model"])
                s = speed.setdefault(k, [0, 0.0, []])
                if r["duration"] and r["duration"] > 0 and r["output"]:
                    s[0] += r["output"]; s[1] += r["duration"]
                if r["ttft"] is not None:
                    s[2].append(r["ttft"])
            for k, (o, d, tt) in speed.items():
                m = rows.get(k)
                if m is None:
                    continue
                m["tps"] = o / d if d > 0 else None
                m["ttft_p50"], m["ttft_p90"] = _pct(tt, 0.5), _pct(tt, 0.9)
            for r in db.execute("SELECT provider, model, COUNT(*) n FROM errors WHERE ts >= ? GROUP BY provider, model", (since,)):
                m = rows.get((r["provider"], r["model"]))
                if m:
                    m["errors"] = r["n"]
    except Exception:
        pass
    out = []
    for m in rows.values():
        prompt = m["input"] + m["cache_read"] + m["cache_write"]
        m["cache_hit"] = m["cache_read"] / prompt * 100 if prompt else None
        rt = rates(m["model"], m["provider"])
        m["usd_est"] = None
        m["cache_saved_usd"] = None
        if rt:
            pin, pout, pcr = rt
            m["usd_est"] = ((m["input"] + m["cache_write"]) * pin + m["output"] * pout + m["cache_read"] * pcr) / 1e6
            m["cache_saved_usd"] = m["cache_read"] * max(0.0, pin - pcr) / 1e6
            m["usd_per_call"] = m["usd_est"] / m["calls"] if m["calls"] else None
            m["rub_est"] = m["usd_est"] * fx
            m["cache_saved_rub"] = m["cache_saved_usd"] * fx
        m["tokens_per_call"] = (m["input"] + m["output"] + m["cache_read"] + m["cache_write"]) / m["calls"] if m["calls"] else None
        out.append(m)
    out.sort(key=lambda x: -(x["input"] + x["output"] + x["cache_read"] + x["cache_write"]))
    return out[:25]


def cache_summary(models: list[dict]) -> dict:
    saved = sum(m.get("cache_saved_usd") or 0 for m in models)
    cr = sum(m["cache_read"] for m in models)
    prompt = sum(m["input"] + m["cache_read"] + m["cache_write"] for m in models)
    fx = core.get_fx()["usd_rub"]
    return {"hit_percent": cr / prompt * 100 if prompt else None, "saved_usd": saved, "saved_rub": saved * fx, "cache_read": cr}


def bundle(range_name: str) -> dict:
    core.ensure_schema()
    models = models_table(range_name)
    return {"range": range_name, "models": models, "cache": cache_summary(models), "tools": tools(range_name),
            "aux": aux_tasks(range_name), "errors": core.error_summary(86400.0)}
