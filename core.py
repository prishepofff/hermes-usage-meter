"""usage-meter core: сбор событий, лимиты провайдеров, агрегация токенов/стоимости.

Универсальность: провайдеры не зашиты. Список берётся из state.db Hermes (billing_provider
сессий) + текущий провайдер из config.yaml. «Подписка» = у провайдера есть окна лимитов
(agent.account_usage.fetch_account_usage) -> показываем проценты; иначе «API» -> рубли.
"""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import sys
import sqlite3
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutTimeout
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger("usage_meter")

PLUGIN_ID = "usage-meter"
WINDOW_5H = 5 * 3600
LIMITS_TTL = 45.0
SNAPSHOT_EVERY = 300.0
FX_TTL = 6 * 3600
DEFAULT_USD_RUB = 95.0
DEFAULT_CNY_RUB = 13.0

# Цены USD за 1M токенов: (input, output, cache_read). Только для API-моделей, у которых
# Hermes не смог оценить стоимость (cost_status=unknown). Переопределяются в config.json -> "prices".
BUILTIN_PRICES: list[tuple[str, tuple[float, float, float]]] = [
    ("deepseek-v4-pro", (0.66, 1.98, 0.022)),
    ("deepseek-pro", (0.66, 1.98, 0.022)),
    ("deepseek", (0.15, 0.60, 0.003)),  # flash / chat / reasoner
]

PROVIDER_LABELS = {
    "anthropic": "Claude",
    "openai-codex": "ChatGPT",
    "openai": "OpenAI API",
    "openrouter": "OpenRouter",
    "deepseek": "DeepSeek",
    "gemini": "Gemini",
    "google": "Gemini",
}
SKIP_LIMIT_PROVIDERS = {"", "custom", "auto", "none", "unknown"}


# ------------------------------------------------------------------ paths / config
def hermes_home() -> Path:
    try:
        from hermes_constants import get_hermes_home
        return Path(get_hermes_home())
    except Exception:
        import os
        return Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")


def data_dir() -> Path:
    d = hermes_home() / "plugin-data" / PLUGIN_ID
    d.mkdir(parents=True, exist_ok=True)
    return d


def events_db_path() -> Path:
    return data_dir() / "events.sqlite3"


def load_config() -> dict:
    p = data_dir() / "config.json"
    try:
        return json.loads(p.read_text("utf-8"))
    except Exception:
        return {}


_SCHEMA = """
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, req TEXT UNIQUE, ts REAL NOT NULL,
  session_id TEXT, provider TEXT, model TEXT, platform TEXT,
  input INTEGER DEFAULT 0, output INTEGER DEFAULT 0, cache_read INTEGER DEFAULT 0,
  cache_write INTEGER DEFAULT 0, reasoning INTEGER DEFAULT 0, duration REAL,
  ttft REAL, finish TEXT, ctx INTEGER);
CREATE INDEX IF NOT EXISTS ev_ts ON events(ts);
CREATE INDEX IF NOT EXISTS ev_sid ON events(session_id);
CREATE TABLE IF NOT EXISTS errors(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, session_id TEXT, provider TEXT, model TEXT,
  status INTEGER, reason TEXT, retryable INTEGER);
CREATE INDEX IF NOT EXISTS er_ts ON errors(ts);
CREATE TABLE IF NOT EXISTS snapshots(
  ts REAL NOT NULL, provider TEXT, label TEXT, used_percent REAL, resets_at REAL);
CREATE INDEX IF NOT EXISTS sn_ts ON snapshots(ts);
"""


def _events_conn(readonly: bool = False) -> sqlite3.Connection:
    path = events_db_path()
    if readonly:
        if not path.exists():
            raise FileNotFoundError(path)
        conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)
    else:
        conn = sqlite3.connect(path, timeout=1.5)  # хук не должен надолго блокировать агента
        try:
            conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.Error:
            pass
        conn.executescript(_SCHEMA)
        _migrate(conn)
    conn.row_factory = sqlite3.Row
    return conn


_MIGRATED = {"done": False}


def _migrate(conn: sqlite3.Connection) -> None:
    """Старые базы (до 0.5) дополняются колонками ttft/finish/ctx."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(events)")}
    for name, typ in (("ttft", "REAL"), ("finish", "TEXT"), ("ctx", "INTEGER")):
        if name not in cols:
            conn.execute(f"ALTER TABLE events ADD COLUMN {name} {typ}")
    conn.commit()
    _MIGRATED["done"] = True


def ensure_schema() -> None:
    """Один раз на процесс: создать/обновить базу событий, даже если процесс только читает."""
    if _MIGRATED["done"]:
        return
    try:
        with closing(_events_conn()):
            pass
    except Exception:
        log.debug("usage-meter: ensure_schema failed", exc_info=True)


# ------------------------------------------------------------------ запись событий (hook)
def record_event(**kw: Any) -> None:
    usage = kw.get("usage") or {}
    if not isinstance(usage, dict):
        return
    inp = int(usage.get("input_tokens") or 0)
    out = int(usage.get("output_tokens") or 0)
    cr = int(usage.get("cache_read_tokens") or 0)
    cw = int(usage.get("cache_write_tokens") or 0)
    rs = int(usage.get("reasoning_tokens") or 0)
    if not (inp or out or cr or cw):
        return
    sid = kw.get("session_id") or ""
    if not sid and kw.get("aux_task"):
        sid = "aux:" + str(kw["aux_task"])
    ended = kw.get("ended_at") or time.time()
    req = kw.get("api_request_id") or f"{sid}:{kw.get('api_call_count')}:{ended}"
    ttft = None
    try:  # время до первого токена; нет чанка = нет замера (не ноль)
        if kw.get("first_chunk_at") and kw.get("started_at"):
            ttft = max(0.0, float(kw["first_chunk_at"]) - float(kw["started_at"]))
    except (TypeError, ValueError):
        ttft = None
    ctxlen = kw.get("context_length")
    try:
        with closing(_events_conn()) as db, db:
            db.execute(
                "INSERT OR IGNORE INTO events(req,ts,session_id,provider,model,platform,input,output,"
                "cache_read,cache_write,reasoning,duration,ttft,finish,ctx) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (str(req), float(ended), sid, str(kw.get("provider") or ""), str(kw.get("model") or ""),
                 str(kw.get("platform") or ""), inp, out, cr, cw, rs, kw.get("api_duration"), ttft,
                 str(kw.get("finish_reason") or "")[:40] or None, int(ctxlen) if isinstance(ctxlen, (int, float)) else None))
    except Exception:
        log.debug("usage-meter: record_event failed", exc_info=True)
    _maybe_prune()
    if time.time() - _limits_cache["ts"] > SNAPSHOT_EVERY:  # копим историю лимитов и без открытого UI
        _bg_refresh()


_prune = {"ts": 0.0}


def _maybe_prune() -> None:
    """Раз в сутки (на процесс) чистим события старше 400 дней."""
    if time.time() - _prune["ts"] < 86400:
        return
    _prune["ts"] = time.time()
    try:
        with closing(_events_conn()) as db, db:
            db.execute("DELETE FROM events WHERE ts < ?", (time.time() - 400 * 86400,))
    except Exception:
        log.debug("usage-meter: prune failed", exc_info=True)


def record_error(**kw: Any) -> None:
    """Хук api_request_error: каждая неудачная попытка запроса (429, перегрузка, таймаут...)."""
    try:
        err = kw.get("error") if isinstance(kw.get("error"), dict) else {}
        with closing(_events_conn()) as db, db:
            db.execute("INSERT INTO errors(ts,session_id,provider,model,status,reason,retryable) VALUES(?,?,?,?,?,?,?)",
                       (float(kw.get("ended_at") or time.time()), str(kw.get("session_id") or ""),
                        str(kw.get("provider") or ""), str(kw.get("model") or ""),
                        kw.get("status_code") if isinstance(kw.get("status_code"), int) else None,
                        str(kw.get("reason") or err.get("type") or "")[:60],
                        1 if kw.get("retryable") else 0))
            db.execute("DELETE FROM errors WHERE ts < ?", (time.time() - 90 * 86400,))
    except Exception:
        log.debug("usage-meter: record_error failed", exc_info=True)


def error_summary(window_s: float = 900.0) -> dict:
    """Ошибки провайдеров за окно (по умолчанию 15 мин) и за сутки — сигнал «провайдер сейчас плохо отвечает»."""
    out: dict = {}
    try:
        now = time.time()
        with closing(_events_conn(readonly=True)) as db:
            for r in db.execute("SELECT provider, reason, status, COUNT(*) n, MAX(ts) last FROM errors WHERE ts >= ? "
                                "GROUP BY provider, reason, status", (now - 86400,)):
                p = out.setdefault(r["provider"] or "?", {"recent": 0, "day": 0, "reasons": {}, "last_ts": 0.0, "last": None})
                p["day"] += r["n"]
                key = f"{r['status'] or ''} {r['reason'] or ''}".strip() or "error"
                p["reasons"][key] = p["reasons"].get(key, 0) + r["n"]
                if r["last"] > p["last_ts"]:
                    p["last_ts"], p["last"] = r["last"], key
            for r in db.execute("SELECT provider, COUNT(*) n FROM errors WHERE ts >= ? GROUP BY provider", (now - window_s,)):
                out.setdefault(r["provider"] or "?", {"recent": 0, "day": 0, "reasons": {}, "last_ts": 0.0, "last": None})["recent"] = r["n"]
    except Exception:
        pass
    return out


# ------------------------------------------------------------------ курс валют
_fx_lock = threading.Lock()


def get_fx() -> dict:
    cfg = load_config()
    if cfg.get("usd_rub"):
        return {"usd_rub": float(cfg["usd_rub"]), "cny_rub": float(cfg.get("cny_rub") or DEFAULT_CNY_RUB),
                "source": "config", "date": None}
    cache = data_dir() / "fx.json"
    cached: Optional[dict] = None
    try:
        cached = json.loads(cache.read_text("utf-8"))
    except Exception:
        pass
    if cached and time.time() - cached.get("fetched", 0) < FX_TTL:
        return cached
    with _fx_lock:
        try:
            req = urllib.request.Request("https://www.cbr-xml-daily.ru/daily_json.js",
                                         headers={"User-Agent": "hermes-usage-meter"})
            with urllib.request.urlopen(req, timeout=5) as r:
                d = json.loads(r.read().decode("utf-8"))
            v = d["Valute"]
            fx = {"usd_rub": float(v["USD"]["Value"]) / float(v["USD"].get("Nominal") or 1),
                  "cny_rub": float(v["CNY"]["Value"]) / float(v["CNY"].get("Nominal") or 1),
                  "source": "cbr", "date": d.get("Date"), "fetched": time.time()}
            cache.write_text(json.dumps(fx), "utf-8")
            return fx
        except Exception:
            log.debug("usage-meter: fx fetch failed", exc_info=True)
            if cached:
                cached["source"] = "cbr-stale"
                return cached
            return {"usd_rub": DEFAULT_USD_RUB, "cny_rub": DEFAULT_CNY_RUB, "source": "default", "date": None}


# ------------------------------------------------------------------ лимиты провайдеров
_limits_cache: dict = {"ts": 0.0, "data": None}
_limits_lock = threading.Lock()


def _kinds_path() -> Path:
    return data_dir() / "kinds.json"


def _load_kinds() -> dict:
    try:
        return json.loads(_kinds_path().read_text("utf-8"))
    except Exception:
        return {}


def _save_kinds(k: dict) -> None:
    try:
        _kinds_path().write_text(json.dumps(k), "utf-8")
    except Exception:
        pass


def _state_db() -> sqlite3.Connection:
    p = hermes_home() / "state.db"
    conn = sqlite3.connect(p.as_uri() + "?mode=ro", uri=True, timeout=3)
    conn.row_factory = sqlite3.Row
    return conn


def candidate_providers() -> list[str]:
    provs: list[str] = []
    try:
        with closing(_state_db()) as db:
            for r in db.execute(
                "SELECT billing_provider p, MAX(COALESCE(last_activity_at,started_at)) t FROM sessions "
                "WHERE billing_provider IS NOT NULL AND started_at > ? GROUP BY p ORDER BY t DESC",
                (time.time() - 60 * 86400,)):
                provs.append(r["p"])
    except Exception:
        log.debug("usage-meter: candidate_providers/state.db", exc_info=True)
    try:
        import yaml
        cfg = yaml.safe_load((hermes_home() / "config.yaml").read_text("utf-8")) or {}
        cur = (cfg.get("model") or {}).get("provider") if isinstance(cfg.get("model"), dict) else None
        if cur:
            provs.append(str(cur))
    except Exception:
        pass
    seen, out = set(), []
    for p in provs:
        p = (p or "").strip().lower()
        if p and p not in seen and p not in SKIP_LIMIT_PROVIDERS:
            seen.add(p)
            out.append(p)
    return out


def _ser_snapshot(provider: str, snap: Any) -> dict:
    now = time.time()
    wins = []
    for w in getattr(snap, "windows", ()) or ():
        ra = getattr(w, "reset_at", None)
        rts = ra.timestamp() if ra else None
        wins.append({"label": w.label, "used_percent": w.used_percent, "resets_at": rts,
                     "resets_in": (rts - now) if rts else None, "detail": w.detail,
                     "scope": getattr(w, "scope", "account")})
    return {"provider": provider, "plan": getattr(snap, "plan", None), "source": getattr(snap, "source", None),
            "windows": wins, "details": list(getattr(snap, "details", ()) or ()),
            "unavailable_reason": getattr(snap, "unavailable_reason", None),
            "fetched_at": snap.fetched_at.timestamp() if getattr(snap, "fetched_at", None) else now}


def _codex_entries():
    """Читаем сохранённый пул без load_pool: тот может изменять auth store."""
    from agent.credential_pool import PooledCredential
    from hermes_cli.auth import read_credential_pool
    raw = read_credential_pool("openai-codex")
    return sorted((PooledCredential.from_dict("openai-codex", r) for r in raw),
                  key=lambda e: e.priority)


def _codex_pool_limits(entries):
    """Независимые read-only снимки. В хранилище плагина нет токенов или identity."""
    import hashlib
    from agent.account_usage import fetch_account_usage
    from agent.account_usage_cache import _identity_id_for
    from hermes_cli.auth_codex import _codex_pool_route_base_url

    state = _load_prov_state()
    numbers = state.get("_codex_numbers", {})
    seen, out = set(), []
    for entry in entries:
        identity = _identity_id_for("openai-codex", entry)
        route = _codex_pool_route_base_url(entry.runtime_base_url)
        key = hashlib.sha256((str(route) + "\0" + str(identity)).encode()).hexdigest()
        if key in seen:
            continue
        seen.add(key)
        if key not in numbers:
            import re
            match = re.fullmatch(r"openai-codex-oauth-([1-9][0-9]{0,5})", getattr(entry, "label", "") or "")
            preferred = int(match[1]) if match else None
            numbers[key] = preferred if preferred and preferred not in numbers.values() else max(numbers.values(), default=0) + 1
        number = numbers[key]
        slot = "openai-codex:" + key
        st = state.get(slot, {})
        now = time.time()
        snap = st.get("snap")
        if now >= st.get("next", 0):
            try:
                token = entry.runtime_api_key
                result = fetch_account_usage("openai-codex", api_key=token, base_url=route,
                                             read_only=True, identity_id=identity) if token else None
                fresh = _ser_snapshot(slot, result) if result else None
            except Exception:
                fresh = None
            if fresh and fresh.get("windows"):
                snap = fresh
                st = {"snap": snap, "fail": 0, "next": now + MIN_PROVIDER_INTERVAL}
            else:
                fail = st.get("fail", 0) + 1
                st = {"snap": snap, "fail": fail, "next": now + min(MAX_BACKOFF, 60 * 2 ** fail)}
            state[slot] = st
        if snap and now - snap.get("fetched_at", 0) >= SNAP_MAX_AGE:
            snap = None
        out.append({"provider": slot, "base_provider": "openai-codex", "account_number": number,
                    "label": f"ChatGPT · аккаунт {number}", "kind": "subscription", "snapshot": snap,
                    "stale": bool(snap and (st.get("fail") or now - snap.get("fetched_at", now) > 300)),
                    "fetch_state": {"fail": st["fail"], "retry_in": max(0, st.get("next", 0) - now)} if st.get("fail") else None})
    state["_codex_numbers"] = numbers
    try:
        tmp = _prov_state_path().with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(state), "utf-8")
        tmp.replace(_prov_state_path())
    except Exception:
        log.debug("usage-meter: pool state write failed")
    return out


def _fetch_one(provider: str) -> Optional[dict]:
    try:
        from agent.account_usage import fetch_account_usage
        snap = fetch_account_usage(provider)
    except Exception:
        log.debug("usage-meter: fetch_account_usage(%s) failed", provider, exc_info=True)
        return None
    return _ser_snapshot(provider, snap) if snap else None


MIN_PROVIDER_INTERVAL = 100.0   # не чаще раза в ~100 с на провайдера (у Anthropic жёсткий rate limit)
MAX_BACKOFF = 1800.0
SNAP_MAX_AGE = 3600.0           # снимок старше часа не показываем


def _prov_state_path() -> Path:
    return data_dir() / "provider_state.json"


def _load_prov_state() -> dict:
    try:
        return json.loads(_prov_state_path().read_text("utf-8"))
    except Exception:
        return {}


def _hermes_cached(provider: str, max_age: float = 150.0) -> Optional[dict]:
    try:
        from agent.account_usage_cache import cached_account_usage, snapshot_is_stale
        snap = cached_account_usage(provider)
        if snap and not snapshot_is_stale(snap) and time.time() - snap.fetched_at.timestamp() < max_age:
            ser = _ser_snapshot(provider, snap)
            return ser if ser["windows"] else None
    except Exception:
        log.debug("usage-meter: hermes account cache unavailable", exc_info=True)
    return None


def _fetch_cached(provider: str) -> Optional[dict]:
    """Запрос лимитов с общим на все процессы интервалом и экспоненциальной паузой после сбоя (429 и т.п.).
    Пока пауза не истекла, отдаём последний удачный снимок (он помечается устаревшим выше по стеку)."""
    shared = _hermes_cached(provider)
    if shared:  # Hermes сам недавно получил эти лимиты (после хода / в выборе модели) — лишний запрос к API не нужен
        return shared
    st_all = _load_prov_state()
    st = st_all.get(provider, {})
    now = time.time()
    if now < st.get("next", 0):
        snap = st.get("snap")
        return snap if snap and now - snap.get("fetched_at", 0) < SNAP_MAX_AGE else None
    snap = _fetch_one(provider)
    if snap:
        st_all[provider] = {"snap": snap, "fail": 0, "next": now + MIN_PROVIDER_INTERVAL}
    else:
        fail = st.get("fail", 0) + 1
        st_all[provider] = {"snap": st.get("snap"), "fail": fail, "next": now + min(MAX_BACKOFF, 60 * 2 ** fail)}
        old = st.get("snap")
        snap = old if old and now - old.get("fetched_at", 0) < SNAP_MAX_AGE else None
    try:
        tmp = _prov_state_path().with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(st_all), "utf-8")
        tmp.replace(_prov_state_path())
    except Exception:
        pass
    return snap


def _secret(name: str) -> Optional[str]:
    """Ключ провайдера через область секретов Hermes (учитывает профиль), а не напрямую из окружения."""
    try:
        from agent.secret_scope import get_secret
        return get_secret(name) or None
    except Exception:
        return None


_balance_cache: dict = {}


def _http_json(url: str, key: str, timeout: float = 8.0) -> dict:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _cached_balance(name: str, fetch) -> Optional[dict]:
    """Баланс с кэшем 60 с; при сбое — последний удачный снимок с пометкой stale."""
    hit = _balance_cache.get(name)
    if hit and time.time() - hit["ts"] < 60:
        return hit["val"]
    try:
        val = fetch()
    except Exception as exc:
        log.debug("usage-meter: balance %s failed: %s", name, type(exc).__name__)
        if hit and hit["val"]:
            stale = dict(hit["val"], stale=True, error=type(exc).__name__)
            return stale
        return None
    _balance_cache[name] = {"ts": time.time(), "val": val}
    return val


def _deepseek_balance() -> Optional[dict]:
    """Баланс прямого DeepSeek API: всего / подаренный (сгорает) / пополненный; в рублях по курсу."""
    key = _secret("DEEPSEEK_API_KEY")
    if not key:
        return None

    def fetch():
        d = _http_json("https://api.deepseek.com/user/balance", key)
        fx = get_fx()
        infos = []
        for b in d.get("balance_infos", []):
            cur = b.get("currency")
            rate = fx["cny_rub"] if cur == "CNY" else fx["usd_rub"] if cur == "USD" else 0
            f = lambda k: float(b.get(k) or 0)  # noqa: E731
            infos.append({"currency": cur, "amount": f("total_balance"), "granted": f("granted_balance"),
                          "topped_up": f("topped_up_balance"), "rub": f("total_balance") * rate or None})
        return {"kind": "deepseek", "available": d.get("is_available"), "infos": infos, "stale": False}
    return _cached_balance("deepseek", fetch)


def _openrouter_balance() -> Optional[dict]:
    """OpenRouter: расход по периодам и остаток лимита ключа (счётчики включают другие приложения на том же ключе)."""
    key = _secret("OPENROUTER_API_KEY")
    if not key:
        return None

    def fetch():
        d = (_http_json("https://openrouter.ai/api/v1/key", key) or {}).get("data") or {}
        fx = get_fx()
        num = lambda k: (float(d[k]) if isinstance(d.get(k), (int, float)) else None)  # noqa: E731
        usd = {k: num(k) for k in ("usage", "usage_daily", "usage_weekly", "usage_monthly", "limit", "limit_remaining")}
        return {"kind": "openrouter", "usd": usd, "rub": {k: (v * fx["usd_rub"] if v is not None else None) for k, v in usd.items()},
                "stale": False}
    return _cached_balance("openrouter", fetch)


_bg_flag = {"running": False}


def _bg_refresh() -> None:
    if _bg_flag["running"]:
        return
    _bg_flag["running"] = True

    def run():
        try:
            get_limits(force=True)
        except Exception:
            log.debug("usage-meter: bg refresh failed", exc_info=True)
        finally:
            _bg_flag["running"] = False
    threading.Thread(target=run, daemon=True).start()


def _shared_limits_path() -> Path:
    return data_dir() / "limits_cache.json"


def _load_shared_limits(max_age: float) -> Optional[dict]:
    """Снимок, который уже получил другой процесс Hermes (не дёргаем API провайдеров повторно)."""
    try:
        d = json.loads(_shared_limits_path().read_text("utf-8"))
        if time.time() - d["fetched_at"] <= max_age:
            return d
    except Exception:
        pass
    return None


def get_limits(force: bool = False) -> dict:
    """Лимиты провайдеров. Без force: stale-while-revalidate (старое отдаём сразу, обновляем в фоне).
    С force: не чаще раза в 10 с на все процессы вместе."""
    d = _limits_cache["data"]
    if not force:
        if d:
            if time.time() - _limits_cache["ts"] >= LIMITS_TTL:
                sh = _load_shared_limits(LIMITS_TTL)
                if sh:
                    _limits_cache.update(ts=sh["fetched_at"], data=sh)
                    return sh
                _bg_refresh()
            return d
        sh = _load_shared_limits(10 * 60)
        if sh:  # холодный старт: берём чужой снимок мгновенно, свежий подтянется в фоне
            _limits_cache.update(ts=sh["fetched_at"], data=sh)
            if time.time() - sh["fetched_at"] >= LIMITS_TTL:
                _bg_refresh()
            return sh
    with _limits_lock:
        if not force and _limits_cache["data"] and time.time() - _limits_cache["ts"] < LIMITS_TTL:
            return _limits_cache["data"]
        sh = _load_shared_limits(10.0)
        if sh and (force or not _limits_cache["data"]):
            _limits_cache.update(ts=sh["fetched_at"], data=sh)
            return sh
        provs = candidate_providers()
        codex_entries = []
        codex_pool_error = False
        if "openai-codex" in provs:
            try:
                codex_entries = _codex_entries()
            except Exception:
                log.debug("usage-meter: Codex pool unavailable")
                codex_pool_error = True
        multi_codex = len(codex_entries) > 1
        results: dict[str, Optional[dict]] = {}
        ex = ThreadPoolExecutor(max_workers=max(1, min(8, len(provs))))
        futs = {p: ex.submit(_fetch_cached, p) for p in provs
                if not (p == "openai-codex" and (multi_codex or codex_pool_error))}
        deadline = time.time() + 14
        for p, f in futs.items():
            try:
                results[p] = f.result(timeout=max(0.1, deadline - time.time()))
            except (FutTimeout, Exception):
                results[p] = None
        ex.shutdown(wait=False)
        kinds = _load_kinds()
        models_by_prov: dict[str, list] = {}
        try:
            with closing(_state_db()) as db:
                for r in db.execute("SELECT DISTINCT billing_provider p, model m FROM sessions WHERE model IS NOT NULL"):
                    models_by_prov.setdefault((r["p"] or "").lower(), []).append(r["m"])
        except Exception:
            log.debug("usage-meter: models_by_prov failed", exc_info=True)
        now = time.time()
        out = []
        for p in provs:
            if p == "openai-codex" and codex_pool_error:
                out.append({"provider": p, "label": "ChatGPT", "kind": "subscription",
                            "snapshot": None, "stale": False,
                            "fetch_state": {"fail": 1, "retry_in": 0}})
                continue
            if p == "openai-codex" and multi_codex:
                try:
                    out.extend(_codex_pool_limits(codex_entries))
                except Exception:
                    log.debug("usage-meter: Codex pool fetch unavailable")
                    out.append({"provider": p, "label": "ChatGPT", "kind": "subscription",
                                "snapshot": None, "stale": False})
                kinds[p] = "subscription"
                continue
            snap = results.get(p)
            stale = bool(snap and now - snap.get("fetched_at", now) > 300)  # сбой/пауза: показываем последний удачный
            has_windows = bool(snap and snap["windows"])
            if has_windows:
                kinds[p] = "subscription"
            entry = {"provider": p, "label": _label(p, models_by_prov.get(p, [])),
                     "kind": kinds.get(p) or ("subscription" if has_windows else "api"),
                     "snapshot": snap, "stale": stale}
            if p == "deepseek":
                entry["balance"] = _deepseek_balance()
            elif p == "openrouter":
                entry["balance"] = _openrouter_balance()
            if any("deepseek" in (m or "").lower() for m in models_by_prov.get(p, [])):
                entry["peak_now"] = deepseek_peak(now)
            out.append(entry)
        _save_kinds(kinds)
        try:  # история снимков для прогноза и калибровки (устаревшие не пишем)
            with closing(_events_conn()) as db, db:
                for e in out:
                    if e["stale"]:
                        continue
                    for w in (e["snapshot"] or {}).get("windows", []):
                        if w.get("used_percent") is not None:
                            db.execute("INSERT INTO snapshots VALUES(?,?,?,?,?)",
                                       (now, e["provider"], w["label"], w["used_percent"], w.get("resets_at")))
                db.execute("DELETE FROM snapshots WHERE ts < ?", (now - 100 * 86400,))
        except Exception:
            log.debug("usage-meter: snapshot save failed", exc_info=True)
        data = {"fetched_at": time.time(), "providers": out}
        _limits_cache.update(ts=data["fetched_at"], data=data)
        try:
            tmp = _shared_limits_path().with_suffix(f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(data), "utf-8")
            tmp.replace(_shared_limits_path())
        except Exception:
            log.debug("usage-meter: shared limits write failed", exc_info=True)
        return data


# ------------------------------------------------------------------ цены / веса
def weight(t: dict) -> float:
    """Условный «вес» запроса для распределения лимита (относительные цены токенов)."""
    return t["input"] + 1.25 * t["cache_write"] + 0.1 * t["cache_read"] + 5.0 * t["output"]


def _price_for(model: str) -> Optional[tuple[float, float, float]]:
    m = (model or "").lower()
    custom = load_config().get("prices") or {}
    for key, v in custom.items():
        if key.lower() in m and isinstance(v, (list, tuple)) and len(v) >= 2:
            return (float(v[0]), float(v[1]), float(v[2]) if len(v) > 2 else float(v[0]))
    for key, v in BUILTIN_PRICES:
        if key in m:
            return v
    return None


def deepseek_peak(ts: float) -> bool:
    """Пиковое окно DeepSeek (цена ×2): пн–пт 01:00–04:00 и 06:00–10:00 UTC (по таблице тарифов Hermes)."""
    d = datetime.utcfromtimestamp(ts)
    return d.weekday() < 5 and (1 <= d.hour < 4 or 6 <= d.hour < 10)


def _own_cost_usd(model: str, t: dict, ts: Optional[float] = None) -> Optional[float]:
    pr = _price_for(model)
    if not pr:
        return None
    pin, pout, pcr = pr
    # cache_write оцениваем как обычный input
    cost = ((t["input"] + t["cache_write"]) * pin + t["output"] * pout + t["cache_read"] * pcr) / 1e6
    if ts and "deepseek" in (model or "").lower() and deepseek_peak(ts):
        cost *= 2  # пиковый тариф считаем по моменту каждого запроса
    return cost


def zero() -> dict:
    return {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "reasoning": 0}


def tsum(t: dict) -> int:
    return t["input"] + t["output"] + t["cache_read"] + t["cache_write"]


# ------------------------------------------------------------------ сбор записей
def _load_sessions(db: sqlite3.Connection, since: Optional[float], session_id: Optional[str]) -> dict[str, dict]:
    cols = ("id,source,model,billing_provider,billing_mode,parent_session_id,started_at,ended_at,"
            "last_activity_at,input_tokens,output_tokens,cache_read_tokens,cache_write_tokens,"
            "reasoning_tokens,cwd,git_repo_root,estimated_cost_usd,actual_cost_usd,cost_status,title,api_call_count,"
            "message_count,model_config")
    if session_id:
        rows = db.execute(
            f"WITH RECURSIVE t(id) AS (SELECT ? UNION SELECT s.id FROM sessions s JOIN t ON s.parent_session_id=t.id) "
            f"SELECT {cols} FROM sessions WHERE id IN (SELECT id FROM t)", (session_id,)).fetchall()
    else:
        rows = db.execute(
            f"SELECT {cols} FROM sessions WHERE COALESCE(last_activity_at, ended_at, started_at) >= ?",
            (since or 0,)).fetchall()
    out = {}
    for r in rows:
        d = dict(r)
        try:
            mc = json.loads(d.pop("model_config") or "{}")
        except Exception:
            mc = {}
        d["subagent_id"] = mc.get("_subagent_id")
        out[d["id"]] = d
    return out


def _session_is_sub(s: dict) -> bool:
    return s.get("source") == "subagent" or bool(s.get("subagent_id"))


def _read_events(since: Optional[float], sids: Optional[list]) -> list:
    try:
        with closing(_events_conn(readonly=True)) as edb:
            if sids is not None:
                q = ",".join("?" * len(sids))
                return edb.execute(f"SELECT * FROM events WHERE session_id IN ({q}) ORDER BY ts", sids).fetchall()
            return edb.execute("SELECT * FROM events WHERE ts >= ? ORDER BY ts", (since or 0,)).fetchall()
    except FileNotFoundError:
        return []
    except sqlite3.Error:
        log.debug("usage-meter: events read failed", exc_info=True)
        return []


def _build_records(sessions: dict, events: list, now: float) -> list[dict]:
    ev_by_sid: dict[str, list] = {}
    for e in events:
        ev_by_sid.setdefault(e["session_id"] or "", []).append(e)
    records: list[dict] = []
    for sid in set(sessions) | set(ev_by_sid):
        s = sessions.get(sid)
        evs = ev_by_sid.get(sid, [])
        ev_tot = zero()
        for e in evs:
            for k in ev_tot:
                ev_tot[k] += e[k] or 0
        sess_provider = (s or {}).get("billing_provider") or ""
        sess_model = (s or {}).get("model") or ""
        for e in evs:
            records.append({"t0": e["ts"], "t1": e["ts"], "sid": sid,
                            "provider": e["provider"] or sess_provider, "model": e["model"] or sess_model,
                            "tok": {k: e[k] or 0 for k in ev_tot}, "calls": 1, "approx": False})
        if s:
            rem = {"input": (s["input_tokens"] or 0) - ev_tot["input"],
                   "output": (s["output_tokens"] or 0) - ev_tot["output"],
                   "cache_read": (s["cache_read_tokens"] or 0) - ev_tot["cache_read"],
                   "cache_write": (s["cache_write_tokens"] or 0) - ev_tot["cache_write"],
                   "reasoning": (s["reasoning_tokens"] or 0) - ev_tot["reasoning"]}
            rem = {k: max(0, v) for k, v in rem.items()}
            if tsum(rem) > 0:
                t0 = s["started_at"] or now
                t1 = s["last_activity_at"] or s["ended_at"] or t0
                if evs:  # «хвост» до первого события (плагин ещё не стоял)
                    t1 = min(t1, evs[0]["ts"])
                t1 = max(t1, t0)
                records.append({"t0": t0, "t1": t1, "sid": sid, "provider": sess_provider, "model": sess_model,
                                "tok": rem, "calls": max(0, (s["api_call_count"] or 0) - len(evs)), "approx": True})
    return records


def _allocate_cost(records: list[dict], sessions: dict) -> None:
    """Стоимость сессии (Hermes, иначе своя таблица цен) -> по записям пропорционально весу."""
    by_sid: dict[str, list] = {}
    for r in records:
        by_sid.setdefault(r["sid"], []).append(r)
    for sid, rs in by_sid.items():
        s = sessions.get(sid) or {}
        c = s.get("actual_cost_usd")
        if c is None:
            c = s.get("estimated_cost_usd")
        status = (s.get("cost_status") or "").lower()
        if (c is None or c == 0) and status != "included":
            own = [_own_cost_usd(r["model"], r["tok"], r["t0"] if not r.get("approx") else None) for r in rs]
            if any(o is not None for o in own):
                for r, o in zip(rs, own):  # точная цена каждого запроса, без размазывания по весу
                    r["usd"] = o
                continue
        wsum = sum(weight(r["tok"]) for r in rs) or 1.0
        for r in rs:
            r["usd"] = (c * weight(r["tok"]) / wsum) if c is not None else None


def collect(range_name: str, session_id: Optional[str] = None, _shift: bool = False) -> dict:
    ensure_schema()
    now = time.time()
    fx = get_fx()
    limits = get_limits()
    kind_of = {e.get("base_provider", e["provider"]): e["kind"] for e in limits["providers"]}
    snap_of = {e["provider"]: e["snapshot"] for e in limits["providers"]}

    today0 = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    ranges = {"5h": now - 5 * 3600, "day": today0, "week": now - 7 * 86400, "month": now - 30 * 86400}
    if range_name == "session":
        since = None
    elif range_name == "all":
        since = 0.0
    else:
        since = ranges.get(range_name, today0)
    b_end = now
    if _shift and since:
        delta = 86400.0 if range_name == "day" else (now - since)
        since -= delta
        b_end = now - delta
    load_from = now - 8 * 86400 if since is None else min(since, now - 8 * 86400)

    with closing(_state_db()) as sdb:
        glob_sessions = _load_sessions(sdb, load_from, None)
        sessions = _load_sessions(sdb, None, session_id) if session_id else glob_sessions
    glob_events = _read_events(load_from if since != 0.0 else 0.0, None)
    records_glob = _build_records(glob_sessions, glob_events, now)
    if session_id:
        records = _build_records(sessions, _read_events(None, list(sessions) or [session_id]), now)
    else:
        records = records_glob
    for rs_ in (records, records_glob):
        _allocate_cost(rs_, sessions if rs_ is records else glob_sessions)

    def frac(r: dict, a: float, b: float) -> float:
        if r["t1"] <= r["t0"]:
            return 1.0 if a <= r["t0"] <= b else 0.0
        lo, hi = max(a, r["t0"]), min(b, r["t1"])
        return max(0.0, hi - lo) / (r["t1"] - r["t0"])

    def scaled(r: dict, f: float) -> dict:
        return {"tok": {k: v * f for k, v in r["tok"].items()}, "calls": r["calls"] * f,
                "usd": (r["usd"] * f) if r.get("usd") is not None else None, "w": weight(r["tok"]) * f}

    # --- калибровка % лимита: сколько % даёт единица веса (по текущим окнам провайдера)
    calib: dict[str, dict] = {}
    for p, snap in snap_of.items():
        if not snap or not snap["windows"]:
            continue
        for w in snap["windows"]:
            if w.get("used_percent") is None or not w.get("resets_at"):
                continue
            lab = w["label"].lower()
            if "week" in lab or "7" in lab:
                span, key = 7 * 86400, "week"
            elif "session" in lab or "5" in lab:
                span, key = WINDOW_5H, "5h"
            else:
                continue
            start = w["resets_at"] - span
            ws = sum(weight(r["tok"]) * frac(r, start, now) for r in records_glob if r["provider"] == p)
            # события и сессии могли не попасть в выборку для недели при коротком range — окно берём из БД отдельно
            if ws > 0 and w["used_percent"] > 0:
                calib.setdefault(p, {})[key] = w["used_percent"] / ws
                if w["used_percent"] >= 3 and not _shift:
                    _remember_calib(p, key, w["used_percent"] / ws)
    for p_, ks in _load_calib().items():  # окно только что сбросилось -> берём запомненный коэффициент
        for key_, v_ in ks.items():
            calib.setdefault(p_, {}).setdefault(key_, v_)

    # --- агрегаты
    a, b = (0.0, now) if since is None else (since, b_end)
    providers: dict[str, dict] = {}
    sessions_out: dict[str, dict] = {}
    by_source: dict[str, dict] = {}
    by_project: dict[str, dict] = {}
    split = {"main": {"tok": zero(), "calls": 0.0, "usd": 0.0, "w": 0.0}, "subagent": {"tok": zero(), "calls": 0.0, "usd": 0.0, "w": 0.0}}

    def acc(dst: dict, sc: dict) -> None:
        for k in dst["tok"]:
            dst["tok"][k] += sc["tok"][k]
        dst["calls"] += sc["calls"]
        dst["w"] += sc["w"]
        if sc["usd"] is not None:
            dst["usd"] += sc["usd"]
        else:
            dst["unpriced"] = dst.get("unpriced", 0) + tsum(sc["tok"])

    def newagg() -> dict:
        return {"tok": zero(), "calls": 0.0, "usd": 0.0, "w": 0.0}

    for r in records:
        f = 1.0 if since is None else frac(r, a, b)
        if f <= 0:
            continue
        sc = scaled(r, f)
        s = sessions.get(r["sid"]) or {}
        is_sub = _session_is_sub(s)
        prov = r["provider"] or "unknown"
        P = providers.setdefault(prov, {"provider": prov, **newagg(), "main": newagg(), "sub": newagg(),
                                         "models": {}, "sessions": set()})
        acc(P, sc)
        acc(P["sub"] if is_sub else P["main"], sc)
        M = P["models"].setdefault(r["model"] or "?", newagg())
        acc(M, sc)
        P["sessions"].add(r["sid"])
        acc(split["subagent" if is_sub else "main"], sc)
        src = s.get("source") or ("aux" if r["sid"].startswith("aux:") else "unknown")
        acc(by_source.setdefault(src, newagg()), sc)
        BP = by_project.setdefault(_project_name(s), newagg())
        acc(BP, sc)
        if kind_of.get(prov) != "subscription" and sc["usd"] is not None:
            BP["api_usd"] = BP.get("api_usd", 0.0) + sc["usd"]
        S = sessions_out.setdefault(r["sid"], {
            "id": r["sid"], "title": s.get("title") or r["sid"], "source": src, "is_subagent": is_sub,
            "subagent_id": s.get("subagent_id"), "parent": s.get("parent_session_id"),
            "provider": prov, "model": r["model"], "started_at": s.get("started_at"),
            "last_activity_at": s.get("last_activity_at"), **newagg(), "approx": False})
        acc(S, sc)
        S["approx"] = S["approx"] or r["approx"]

    # --- таймлайн
    span = (b - a) if since is not None else 0
    if since is None:
        ts_all = [r["t0"] for r in records] + [r["t1"] for r in records]
        a_t = min(ts_all) if ts_all else now - 3600
        b_t = max(ts_all) if ts_all else now
        span_t = b_t - a_t
        step = 300 if span_t <= 3 * 3600 else 3600
    else:
        a_t, b_t = a, b
        step = {"5h": 900, "day": 3600, "week": 86400, "month": 86400}.get(range_name, 3600)
        if range_name == "all":
            step = 86400
    a_t = int(a_t // step * step)
    n = int((b_t - a_t) // step) + 1
    n = min(n, 400)
    buckets = [{"t": a_t + i * step, "tokens": 0.0, "usd": 0.0, "by_provider": {}} for i in range(n)]
    for r in records:
        for i in range(n):
            lo, hi = buckets[i]["t"], buckets[i]["t"] + step
            f = frac(r, lo, hi) if r["t1"] > r["t0"] else (1.0 if lo <= r["t0"] < hi else 0.0)
            if f <= 0:
                continue
            sc = scaled(r, f)
            bk = buckets[i]
            bk["tokens"] += tsum(sc["tok"])
            bk["usd"] += sc["usd"] or 0.0
            pp = bk["by_provider"].setdefault(r["provider"] or "unknown", {"tokens": 0.0, "usd": 0.0})
            pp["tokens"] += tsum(sc["tok"])
            pp["usd"] += sc["usd"] or 0.0

    # --- финализация
    usd_rub = fx["usd_rub"]
    prov_out = []
    for prov, P in providers.items():
        kind = kind_of.get(prov) or ("subscription" if any(
            (sessions.get(sid) or {}).get("billing_mode", "") and "subscription" in ((sessions.get(sid) or {}).get("billing_mode") or "")
            for sid in P["sessions"]) else "api")
        models = [{"model": m, "tokens": _tok(M["tok"]), "calls": round(M["calls"]), "usd": M["usd"],
                   "rub": M["usd"] * usd_rub, "unpriced": M.get("unpriced", 0)} for m, M in P["models"].items()]
        models.sort(key=lambda x: -x["tokens"]["total"])
        k5 = calib.get(prov, {}).get("5h")
        kw = calib.get(prov, {}).get("week")
        entry = {
            "provider": prov, "label": _label(prov, [m["model"] for m in models]), "kind": kind,
            "tokens": _tok(P["tok"]), "calls": round(P["calls"]), "sessions": len(P["sessions"]),
            "usd": P["usd"], "rub": P["usd"] * usd_rub, "unpriced": P.get("unpriced", 0),
            "main": _pack(P["main"], usd_rub, k5, kw), "sub": _pack(P["sub"], usd_rub, k5, kw),
            "models": models,
            "pct_5h": (P["w"] * k5) if k5 else None, "pct_week": (P["w"] * kw) if kw else None,
        }
        prov_out.append(entry)
    prov_out.sort(key=lambda x: -x["tokens"]["total"])

    def pct_for(prov: str, w: float, key: str) -> Optional[float]:
        k = calib.get(prov, {}).get(key)
        return w * k if k else None

    sess_list = []
    for S in sessions_out.values():
        sess_list.append({
            "id": S["id"], "title": S["title"], "source": S["source"], "is_subagent": S["is_subagent"],
            "subagent_id": S["subagent_id"], "parent": S["parent"], "provider": S["provider"],
            "model": S["model"], "started_at": S["started_at"], "last_activity_at": S["last_activity_at"],
            "tokens": _tok(S["tok"]), "calls": round(S["calls"]), "usd": S["usd"], "rub": S["usd"] * usd_rub,
            "pct_5h": pct_for(S["provider"], S["w"], "5h"), "pct_week": pct_for(S["provider"], S["w"], "week"),
            "approx": S["approx"], "unpriced": S.get("unpriced", 0)})
    sess_list.sort(key=lambda x: -x["tokens"]["total"])

    total_tok = zero()
    for P in providers.values():
        for k in total_tok:
            total_tok[k] += P["tok"][k]
    api_rub = sum(p["rub"] for p in prov_out if p["kind"] != "subscription")
    return {
        "range": range_name, "session_id": session_id, "since": since, "until": now, "fx": fx,
        "totals": {"tokens": _tok(total_tok), "calls": sum(p["calls"] for p in prov_out),
                   "sessions": len(sess_list), "api_rub": api_rub},
        "providers": prov_out,
        "split": {"main": _pack(split["main"], usd_rub, None, None), "subagent": _pack(split["subagent"], usd_rub, None, None)},
        "by_source": [{"source": k, "tokens": _tok(v["tok"]), "calls": round(v["calls"]), "usd": v["usd"],
                       "rub": v["usd"] * usd_rub} for k, v in sorted(by_source.items(), key=lambda kv: -tsum(kv[1]["tok"]))],
        "timeline": {"step": step, "buckets": [{"t": x["t"], "tokens": round(x["tokens"]), "rub": x["usd"] * usd_rub,
                                                 "by_provider": {k: {"tokens": round(v["tokens"]), "rub": v["usd"] * usd_rub}
                                                                 for k, v in x["by_provider"].items()}} for x in buckets]},
        "by_project": [{"project": k, "tokens": _tok(v["tok"]), "calls": round(v["calls"]), "usd": v["usd"],
                        "rub": v.get("api_usd", 0.0) * usd_rub} for k, v in sorted(by_project.items(), key=lambda kv: -tsum(kv[1]["tok"]))[:30]],
        "sessions": sess_list[:200],
        "calibration": calib,
        "events_since": _events_first_ts(),
    }


def _project_name(s: dict) -> str:
    root = (s or {}).get("git_repo_root") or (s or {}).get("cwd") or ""
    if not root:
        return "— без проекта"
    root = root.rstrip("/\\")
    return root.replace("\\", "/").split("/")[-1] or root


def _events_first_ts() -> Optional[float]:
    try:
        with closing(_events_conn(readonly=True)) as db:
            r = db.execute("SELECT MIN(ts) m FROM events").fetchone()
            return r["m"]
    except Exception:
        return None


def _tok(t: dict) -> dict:
    o = {k: round(v) for k, v in t.items()}
    o["total"] = o["input"] + o["output"] + o["cache_read"] + o["cache_write"]
    return o


def _pack(g: dict, usd_rub: float, k5: Optional[float], kw: Optional[float]) -> dict:
    return {"tokens": _tok(g["tok"]), "calls": round(g["calls"]), "usd": g["usd"], "rub": g["usd"] * usd_rub,
            "pct_5h": (g["w"] * k5) if k5 else None, "pct_week": (g["w"] * kw) if kw else None}


def _label(provider: str, models: list[str]) -> str:
    if provider in PROVIDER_LABELS:
        return PROVIDER_LABELS[provider]
    if models and all("deepseek" in (m or "").lower() for m in models):
        return f"DeepSeek ({provider})" if provider not in ("custom",) else "DeepSeek"
    return provider


def text_report() -> str:
    """Короткий текстовый отчёт для слэш-команды /limits."""
    return digest()


# ====================================================================== калибровка (память)
def _load_calib() -> dict:
    try:
        return json.loads((data_dir() / "calib.json").read_text("utf-8"))
    except Exception:
        return {}


def _remember_calib(provider: str, key: str, k: float) -> None:
    try:
        d = _load_calib()
        old = d.get(provider, {}).get(key)
        d.setdefault(provider, {})[key] = k if not old else 0.5 * old + 0.5 * k
        (data_dir() / "calib.json").write_text(json.dumps(d), "utf-8")
    except Exception:
        pass


# ====================================================================== настройки
DEFAULT_SETTINGS: dict = {
    "usd_rub": None, "cny_rub": None, "prices": {},
    "budgets": {"day_rub": None, "month_rub": None},
    "alerts": {
        "enabled": True, "forecast": True, "thresholds": [80, 95], "cooldown_hours": 6,
        "channels": {"toast": True, "os": False, "telegram": False, "chat": False},
        "telegram": {"chat_id": ""},
    },
    "guard": {
        "mode": "off",                 # off | warn | block
        "stop_all_percent": None,      # окно лимита подписки >= N% -> стоп ходов и инструментов
        "stop_delegation_percent": None,  # >= N% -> запрет запуска субагентов
        "budget_block": True,          # API-провайдер при превышении бюджета -> стоп
        "session_token_cap": None,     # токены сессии (без чтения кэша)
        "subagent_token_cap": None,    # то же для субагента
        "session_rub_cap": None,       # ₽ на сессию (только API)
        "session_tool_cap": None,      # вызовов инструментов на сессию
        "day_tool_cap": None,          # вызовов инструментов за сутки (все сессии)
        "cron_reserve_percent": None,  # cron/фон не заходят за N% окна подписки: остаток — для интерактива
        "snooze_until": None,          # unix-время, до которого защита выключена
    },
}

# схема проверки: "num"(lo,hi) | "bool" | "str"(maxlen) | ("enum", [...]) | "pctlist" | "prices" | dict (вложенно)
_NUM = lambda lo, hi: ("num", lo, hi)  # noqa: E731
SETTINGS_SPEC: dict = {
    "usd_rub": _NUM(1, 10000), "cny_rub": _NUM(0.1, 10000), "prices": "prices",
    "budgets": {"day_rub": _NUM(0, 1e9), "month_rub": _NUM(0, 1e9)},
    "alerts": {
        "enabled": "bool", "forecast": "bool", "thresholds": "pctlist", "cooldown_hours": _NUM(0.1, 168),
        "channels": {"toast": "bool", "os": "bool", "telegram": "bool", "chat": "bool"},
        "telegram": {"chat_id": ("str", 64)},
    },
    "guard": {
        "mode": ("enum", ["off", "warn", "block"]),
        "stop_all_percent": _NUM(1, 100), "stop_delegation_percent": _NUM(1, 100), "budget_block": "bool",
        "session_token_cap": _NUM(1, 1e13), "subagent_token_cap": _NUM(1, 1e13), "session_rub_cap": _NUM(0.01, 1e8),
        "session_tool_cap": _NUM(1, 1e7), "day_tool_cap": _NUM(1, 1e8), "cron_reserve_percent": _NUM(1, 100),
        "snooze_until": _NUM(0, 4e9),
    },
}


def _coerce(spec: Any, v: Any) -> Any:
    if spec == "bool":
        if isinstance(v, str):
            return v.strip().lower() in ("1", "true", "yes", "on")
        return bool(v)
    if spec == "pctlist":
        if not isinstance(v, (list, tuple)):
            raise ValueError("пороги: ожидается список чисел")
        return sorted({int(_coerce(_NUM(1, 100), x)) for x in v if x not in (None, "")})[:5]
    if spec == "prices":
        if not isinstance(v, dict):
            raise ValueError("цены: ожидается объект")
        out = {}
        for k, val in v.items():
            if not (isinstance(val, (list, tuple)) and 2 <= len(val) <= 3):
                raise ValueError(f"цены: «{k}» — нужен список [вход, выход, кэш]")
            nums = [float(x) for x in val]
            if any(x < 0 or x > 10000 for x in nums):
                raise ValueError(f"цены: «{k}» вне диапазона")
            out[str(k)[:80]] = nums
        return out
    if isinstance(spec, tuple):
        kind = spec[0]
        if kind == "num":
            if v in (None, ""):
                return None
            x = float(v)
            if not (spec[1] <= x <= spec[2]):
                raise ValueError(f"значение {x:g} вне диапазона {spec[1]:g}…{spec[2]:g}")
            return x
        if kind == "str":
            return str(v or "").strip()[: spec[1]]
        if kind == "enum":
            if v not in spec[1]:
                raise ValueError(f"допустимо: {', '.join(spec[1])}")
            return v
    raise ValueError("неизвестная настройка")


def _merge_known(base: dict, over: dict, spec: dict) -> dict:
    for k, sp in spec.items():
        if k not in over:
            continue
        if isinstance(sp, dict):
            if isinstance(over[k], dict):
                _merge_known(base[k] if isinstance(base.get(k), dict) else base.setdefault(k, {}), over[k], sp)
        else:
            try:
                base[k] = _coerce(sp, over[k])
            except (ValueError, TypeError):
                continue  # битое значение в файле игнорируем, берём дефолт
    return base


_settings_cache: dict = {"mtime": None, "data": None}


def get_settings() -> dict:
    p = data_dir() / "config.json"
    try:
        stt = p.stat()
        mt = (stt.st_mtime_ns, stt.st_ino, stt.st_size)  # inode меняется при атомарной замене файла — mtime один его не ловит
    except OSError:
        mt = None
    if _settings_cache["data"] is not None and _settings_cache["mtime"] == mt:
        return json.loads(json.dumps(_settings_cache["data"]))
    out = json.loads(json.dumps(DEFAULT_SETTINGS))
    _merge_known(out, load_config(), SETTINGS_SPEC)
    _settings_cache.update(mtime=mt, data=out)
    return json.loads(json.dumps(out))


def _validate_patch(patch: dict, spec: dict, path: str = "") -> dict:
    """Строго: неизвестные ключи и плохие значения -> ValueError (в отличие от чтения файла)."""
    out: dict = {}
    for k, v in patch.items():
        if k not in spec:
            raise ValueError(f"неизвестная настройка: {path}{k}")
        sp = spec[k]
        if isinstance(sp, dict):
            if not isinstance(v, dict):
                raise ValueError(f"{path}{k}: ожидается объект")
            out[k] = _validate_patch(v, sp, f"{path}{k}.")
        else:
            try:
                out[k] = _coerce(sp, v)
            except (ValueError, TypeError) as exc:
                raise ValueError(f"{path}{k}: {exc}") from exc
    return out


def _deep_update(dst: dict, src: dict) -> None:
    for k, v in src.items():
        if isinstance(v, dict):
            _deep_update(dst.setdefault(k, {}), v)
        else:
            dst[k] = v


def save_settings(patch: dict) -> dict:
    clean = _validate_patch(patch, SETTINGS_SPEC)
    with _file_lock("config.lock"):
        cfg = load_config()
        _deep_update(cfg, clean)
        tmp = data_dir() / "config.json.tmp"
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=1), "utf-8")
        tmp.replace(data_dir() / "config.json")
    for f in ("fx.json",):
        try:
            (data_dir() / f).unlink()
        except FileNotFoundError:
            pass
    _settings_cache["data"] = None
    _limits_cache["ts"] = 0.0  # пороги/бюджеты изменились — пересчитать
    return get_settings()


from contextlib import contextmanager  # noqa: E402


@contextmanager
def _file_lock(name: str):
    """Межпроцессная блокировка (несколько процессов Hermes пишут одни файлы)."""
    f = open(data_dir() / name, "a+")
    locked = False
    try:
        try:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX)
            locked = True
        except ImportError:
            try:
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
                locked = True
            except Exception:
                pass
        yield
    finally:
        if locked:
            try:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_UN)
            except ImportError:
                try:
                    import msvcrt
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                except Exception:
                    pass
        f.close()


# ====================================================================== прогноз и оповещения
def _win_span(label: str) -> Optional[tuple[float, str]]:
    lab = (label or "").lower()
    if "week" in lab or "7" in lab:
        return 7 * 86400, "week"
    if "session" in lab or "5" in lab:
        return WINDOW_5H, "5h"
    return None


def forecast(limits: Optional[dict] = None) -> list[dict]:
    """По каждому окну лимита: темп расхода, когда кончится, хватит ли до сброса."""
    limits = limits or get_limits()
    now = time.time()
    hist: list = []
    try:
        with closing(_events_conn(readonly=True)) as db:
            hist = db.execute("SELECT ts,provider,label,used_percent,resets_at FROM snapshots WHERE ts >= ? ORDER BY ts",
                              (now - 8 * 86400,)).fetchall()
    except Exception:
        pass
    out = []
    for e in limits["providers"]:
        for w in (e.get("snapshot") or {}).get("windows", []):
            pc, ra = w.get("used_percent"), w.get("resets_at")
            ws = _win_span(w["label"])
            if pc is None or not ra or not ws:
                continue
            span, key = ws
            start = ra - span
            elapsed = max(60.0, now - start)
            rate_avg = pc / elapsed  # %/сек в среднем по окну
            pts = [(r["ts"], r["used_percent"]) for r in hist
                   if r["provider"] == e["provider"] and r["label"] == w["label"]
                   and r["resets_at"] and abs(r["resets_at"] - ra) < 900 and r["ts"] >= max(start, now - 3 * 3600)]
            rate, basis = rate_avg, "avg"
            if len(pts) >= 2 and pts[-1][0] - pts[0][0] >= 600:
                d = (pts[-1][1] - pts[0][1]) / (pts[-1][0] - pts[0][0])
                if d > 0:
                    # смешиваем недавний темп со средним: меньше шума
                    rate, basis = 0.6 * d + 0.4 * rate_avg, "recent"
            reliable = basis == "recent" or elapsed >= 0.15 * span
            eta = (100 - pc) / rate if rate > 0 else None
            resets_in = ra - now
            will_run_out = bool(reliable and eta is not None and eta < resets_in and pc < 100)
            out.append({"provider": e["provider"], "label": e["label"], "window": w["label"], "key": key,
                        "used_percent": pc, "resets_in": resets_in, "rate_per_hour": rate * 3600,
                        "eta_seconds": eta, "reliable": reliable, "run_out_before_reset": will_run_out, "basis": basis,
                        "projected_at_reset": min(999.0, pc + rate * max(resets_in, 0)), "resets_at": ra})
    return out


def _alert_state() -> dict:
    try:
        return json.loads((data_dir() / "alert_state.json").read_text("utf-8"))
    except Exception:
        return {}


def budget_status() -> dict:
    st = get_settings()["budgets"]
    res = {}
    for key, rng in (("day_rub", "day"), ("month_rub", "month")):
        limit = st.get(key)
        if not limit:
            continue
        d = collect("day" if rng == "day" else "month")
        spent = d["totals"]["api_rub"]
        res[key] = {"limit": limit, "spent": spent, "percent": spent / limit * 100 if limit else 0, "range": rng}
    return res


def alerts(limits: Optional[dict] = None) -> list[dict]:
    cfg = get_settings()["alerts"]
    if not cfg.get("enabled"):
        return []
    limits = limits or get_limits()
    out: list[dict] = []
    th = sorted(cfg.get("thresholds") or [80, 95])
    for f in forecast(limits):
        reached = [t for t in th if f["used_percent"] >= t]
        if reached:
            t = reached[-1]
            lvl = "crit" if t == th[-1] else "warn"
            out.append({"id": f"{f['provider']}|{f['window']}|th{t}|{int(f['resets_at'] // 900)}",
                        "level": lvl, "provider": f["provider"],
                        "text": f"{f['label']}: {_win_ru(f['window'])} — {f['used_percent']:.0f}% (порог {t}%), сброс через {_fmt_dur(f['resets_in'])}"})
        if cfg.get("forecast") and f["run_out_before_reset"] and f["eta_seconds"] is not None and f["used_percent"] >= 20:
            out.append({"id": f"{f['provider']}|{f['window']}|forecast|{int(f['resets_at'] // 900)}", "level": "warn", "provider": f["provider"],
                        "text": f"{f['label']}: {_win_ru(f['window'])} кончится через {_fmt_dur(f['eta_seconds'])} — раньше сброса "
                                f"(через {_fmt_dur(f['resets_in'])}) при текущем темпе {f['rate_per_hour']:.1f}%/ч"})
    try:
        for key, b in budget_status().items():
            name = "день" if key == "day_rub" else "месяц"
            if b["percent"] >= 100:
                out.append({"id": f"budget|{key}|100|{_period_tag(key)}", "level": "crit", "provider": None,
                            "text": f"Бюджет на {name} превышен: {b['spent']:.2f} из {b['limit']:.0f} ₽"})
            elif b["percent"] >= 80:
                out.append({"id": f"budget|{key}|80|{_period_tag(key)}", "level": "warn", "provider": None,
                            "text": f"Бюджет на {name}: потрачено {b['spent']:.2f} из {b['limit']:.0f} ₽ ({b['percent']:.0f}%)"})
    except Exception:
        log.debug("usage-meter: budget alert failed", exc_info=True)
    return out


def _period_tag(key: str) -> str:
    d = datetime.now()
    return d.strftime("%Y%m%d") if key == "day_rub" else d.strftime("%Y%m")


def _fmt_dur(sec: Optional[float]) -> str:
    if sec is None:
        return "—"
    sec = max(0, int(sec))
    m = sec // 60
    h, m = divmod(m, 60)
    d, h = divmod(h, 24)
    if d:
        return f"{d} д {h} ч"
    if h:
        return f"{h} ч {m:02d} м"
    return f"{m} м"


# ====================================================================== подсказки по экономии
def insights(stats: dict) -> list[dict]:
    tips: list[dict] = []
    t = stats["totals"]["tokens"]
    if not t["total"]:
        return tips
    prompt_side = t["input"] + t["cache_read"] + t["cache_write"]
    if prompt_side > 100_000:
        hit = t["cache_read"] / prompt_side * 100
        if hit < 60:
            tips.append({"level": "warn", "text": f"Низкая доля кэша: {hit:.0f}% входных токенов читается из кэша. "
                         "Частая смена модели, правки начала промпта или паузы >5 мин сбрасывают кэш."})
        else:
            tips.append({"level": "ok", "text": f"Кэш работает хорошо: {hit:.0f}% входных токенов — чтение из кэша."})
    subs = [s for s in stats["sessions"] if s["is_subagent"]]
    if subs:
        top = sorted(subs, key=lambda s: -s["tokens"]["total"])[:3]
        tot_sub = sum(s["tokens"]["total"] for s in subs) or 1
        for s in top:
            share = s["tokens"]["total"] / tot_sub * 100
            if share >= 15 and s["tokens"]["total"] > 500_000:
                tips.append({"level": "info", "text": f"Субагент «{(s['title'] or s['id'])[:60]}» ({s['model']}) — {share:.0f}% токенов субагентов "
                             f"({s['tokens']['total'] / 1e6:.1f} млн). Если задача механическая — отдайте её дешёвой модели (deepseek / light)."})
    for p in stats["providers"]:
        if p["kind"] != "subscription":
            continue
        for m in p["models"]:
            ml = m["model"].lower()
            if "opus" in ml or "-sol" in ml or "pro" in ml:
                share = m["tokens"]["total"] / (t["total"] or 1) * 100
                if share >= 20:
                    tips.append({"level": "info", "text": f"Старшая модель {m['model']} даёт {share:.0f}% токенов периода. "
                                 "Для рутины хватает младшей — это экономит лимит."})
    out_share = t["output"] / (t["input"] + t["output"] + t["cache_write"] or 1) * 100
    if t["output"] > 200_000 and out_share > 40:
        tips.append({"level": "info", "text": f"Выходные токены — {out_share:.0f}% от новых токенов. Они дороже входных в ~5 раз: просите короче ответы/патчи вместо полных файлов."})
    if stats["totals"]["api_rub"] > 0 and stats.get("previous"):
        pr = stats["previous"]["api_rub"]
        if pr > 0 and stats["totals"]["api_rub"] > pr * 1.5:
            tips.append({"level": "warn", "text": f"Расход по API вырос на {(stats['totals']['api_rub'] / pr - 1) * 100:.0f}% к прошлому периоду."})
    for p in stats["providers"]:
        if p["kind"] != "subscription" and p["unpriced"] > 0:
            tips.append({"level": "warn", "text": f"{p['label']}: для {p['unpriced']:,} токенов цена неизвестна — задайте её в Настройках (цены моделей).".replace(",", " ")})
    return tips


# ====================================================================== публичные обёртки
def stats(range_name: str, session_id: Optional[str] = None) -> dict:
    d = collect(range_name, session_id)
    if range_name in ("5h", "day", "week", "month") and not session_id:
        try:
            pv = collect(range_name, None, _shift=True)
            d["previous"] = {"tokens": pv["totals"]["tokens"], "calls": pv["totals"]["calls"],
                             "api_rub": pv["totals"]["api_rub"],
                             "providers": {p["provider"]: {"tokens": p["tokens"]["total"], "rub": p["rub"]} for p in pv["providers"]}}
        except Exception:
            log.debug("usage-meter: previous failed", exc_info=True)
    d["insights"] = insights(d)
    if range_name in ("5h", "day", "week", "month") and not session_id:
        try:
            d["insights"] += _findings(range_name, d)
        except Exception:
            log.debug("usage-meter: findings failed", exc_info=True)
    return d


def _findings(range_name: str, d: dict) -> list[dict]:
    """Детекторы с порогом материальности: фоновые задачи, ошибки провайдеров."""
    tips: list[dict] = []
    ax = analytics().aux_tasks(range_name)
    total = ax["aux_tokens"] + ax["main_tokens"]
    if total > 200_000 and ax["aux_tokens"] / total >= 0.10:
        top = ax["tasks"][0]["task"] if ax["tasks"] else "?"
        tips.append({"level": "info", "text": f"Фоновая работа Hermes ({top} и др.) — {ax['aux_tokens'] / total * 100:.0f}% токенов. "
                     f"Если она идёт на дорогой модели, задайте дешёвую: auxiliary.{top}.model в config.yaml."})
    for prov, e in error_summary(86400.0).items():
        if e["day"] >= 5:
            top = max(e["reasons"].items(), key=lambda kv: kv[1])[0]
            tips.append({"level": "warn", "text": f"{prov}: {e['day']} неудачных запросов за сутки (чаще всего: {top}). "
                         "Проверьте лимит/доступность провайдера или настройте fallback."})
    return tips


def _agent_max_turns() -> Optional[int]:
    """Потолок итераций за ход из config.yaml (agent.max_turns) — для счётчика N/макс в интерфейсе."""
    try:
        import yaml
        cfg = yaml.safe_load((hermes_home() / "config.yaml").read_text("utf-8")) or {}
        v = (cfg.get("agent") or {}).get("max_turns")
        return int(v) if isinstance(v, (int, float)) and v > 0 else None
    except Exception:
        return None


def analytics():
    """Модуль аналитики (analytics.py рядом с core.py), загружается лениво."""
    mod = sys.modules.get("usage_meter_analytics")
    if mod is None:
        spec = importlib.util.spec_from_file_location("usage_meter_analytics", Path(__file__).resolve().parent / "analytics.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["usage_meter_analytics"] = mod
        sys.modules.setdefault("usage_meter_core", sys.modules.get(__name__))
        spec.loader.exec_module(mod)
    return mod


def guard():
    """Модуль защиты/уведомлений (guard.py рядом с core.py), загружается лениво."""
    mod = sys.modules.get("usage_meter_guard")
    if mod is None:
        spec = importlib.util.spec_from_file_location("usage_meter_guard", Path(__file__).resolve().parent / "guard.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["usage_meter_guard"] = mod
        sys.modules.setdefault("usage_meter_core", sys.modules.get(__name__))
        spec.loader.exec_module(mod)
    return mod


def limits_full(refresh: bool = False) -> dict:
    d = json.loads(json.dumps(get_limits(force=refresh)))  # копия: ниже правим resets_in под текущий момент
    now = time.time()
    for e in d["providers"]:
        for w in (e.get("snapshot") or {}).get("windows", []):
            if w.get("resets_at"):
                w["resets_in"] = w["resets_at"] - now
    ensure_schema()
    for e in d["providers"]:
        if "peak_now" in e:
            e["peak_now"] = deepseek_peak(now)
    d["errors"] = error_summary()
    ps = _load_prov_state()
    for e in d["providers"]:  # состояние опроса: почему данные устарели и когда повтор
        st = ps.get(e["provider"]) or {}
        if st.get("fail") and e["kind"] == "subscription":
            e["fetch_state"] = {"fail": st["fail"], "retry_in": max(0.0, st.get("next", 0) - now)}
    d["agent_max_turns"] = _agent_max_turns()
    d["forecast"] = forecast(d)
    d["alerts"] = alerts(d)
    d["budgets"] = budget_status()
    d["settings"] = get_settings()
    try:
        d["guard"] = guard().status()
    except Exception:
        log.debug("usage-meter: guard status failed", exc_info=True)
        d["guard"] = {"mode": d["settings"]["guard"]["mode"], "violations": [], "snoozed": False}
    return d


def export_data(range_name: str, session_id: Optional[str] = None, fmt: str = "csv") -> dict:
    import csv
    import io
    d = collect(range_name, session_id)
    name = f"usage-{range_name}-{datetime.now():%Y%m%d-%H%M}"
    if fmt == "json":
        return {"filename": name + ".json", "mime": "application/json", "content": json.dumps(d, ensure_ascii=False, indent=1)}
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["session_id", "title", "source", "subagent", "subagent_id", "provider", "model", "input", "output", "cache_read",
                "cache_write", "reasoning", "total", "requests", "usd", "rub", "pct_5h", "pct_week", "last_activity"])
    for s in d["sessions"]:
        t = s["tokens"]
        w.writerow([s["id"], s["title"], s["source"], int(s["is_subagent"]), s["subagent_id"] or "", s["provider"], s["model"],
                    t["input"], t["output"], t["cache_read"], t["cache_write"], t["reasoning"], t["total"], s["calls"],
                    f"{s['usd']:.4f}", f"{s['rub']:.2f}", "" if s["pct_5h"] is None else f"{s['pct_5h']:.2f}",
                    "" if s["pct_week"] is None else f"{s['pct_week']:.2f}",
                    datetime.fromtimestamp(s["last_activity_at"]).isoformat(" ", "seconds") if s["last_activity_at"] else ""])
    return {"filename": name + ".csv", "mime": "text/csv", "content": "\ufeff" + buf.getvalue()}


def digest() -> str:
    """Сводка для Telegram/cron: лимиты, прогноз, сегодня и вчера, бюджет."""
    lim = limits_full()
    lines = ["📊 Сводка по лимитам"]
    for e in lim["providers"]:
        s = e["snapshot"]
        if s and s["windows"]:
            lines.append(f"{e['label']}: " + "; ".join(
                f"{_win_ru(w['label'])} {w['used_percent']:.0f}% (сброс {_fmt_dur(w.get('resets_in'))})" for w in s["windows"]))
    for f in lim["forecast"]:
        if f["run_out_before_reset"]:
            lines.append(f"⚠️ {f['label']}: {_win_ru(f['window'])} кончится через {_fmt_dur(f['eta_seconds'])}, до сброса {_fmt_dur(f['resets_in'])}")
    d = stats("day")
    t = d["totals"]["tokens"]
    prev = (d.get("previous") or {})
    lines.append(f"Сегодня: {t['total']:,} ток., запросов {d['totals']['calls']}, API {d['totals']['api_rub']:.2f} ₽".replace(",", " ")
                 + (f" (вчера к этому часу {prev['api_rub']:.2f} ₽)" if prev else ""))
    for k, b in lim["budgets"].items():
        lines.append(f"Бюджет {'день' if k == 'day_rub' else 'месяц'}: {b['spent']:.2f}/{b['limit']:.0f} ₽ ({b['percent']:.0f}%)")
    g = lim.get("guard") or {}
    if g.get("mode") and g["mode"] != "off":
        lines.append(f"🛡 Защита: {g['mode']}" + (" (приостановлена)" if g.get("snoozed") else "")
                     + "".join(f"\n  🛑 {v['text']}" for v in g.get("violations", [])))
    return "\n".join(lines)


def _win_ru(label: str) -> str:
    ws = _win_span(label)
    return {"week": "неделя", "5h": "5 часов"}.get(ws[1], label) if ws else label
