"""usage-meter: защита от перерасхода (стоп ходов/инструментов/субагентов) и уведомления (Telegram, в чат).

Хуки вызываются на каждом ходе и каждом инструменте, поэтому здесь НЕТ сетевых запросов и тяжёлых
расчётов на горячем пути: лимиты берутся из кэша (память / общий файл), остальное кэшируется на секунды.
Любая ошибка внутри хука = «не блокируем» (защита не должна ломать работу агента).
"""
from __future__ import annotations

import json
import logging
import os
import random
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from typing import Any, Optional

core = sys.modules["usage_meter_core"]
log = logging.getLogger("usage_meter")

DELEGATE_HINTS = ("delegate", "subagent", "spawn")
LIMITS_MAX_AGE = 20 * 60  # старее — данным о лимитах не доверяем и не блокируем по ним


# ------------------------------------------------------------------ вспомогательное
def _ttl_cache(ttl: float):
    store: dict = {}

    def deco(fn):
        def wrapper(*a):
            now = time.time()
            hit = store.get(a)
            if hit and now - hit[0] < ttl:
                return hit[1]
            val = fn(*a)
            if len(store) > 300:
                store.clear()
            store[a] = (now, val)
            return val
        wrapper.cache = store
        return wrapper
    return deco


def is_delegate_tool(name: Optional[str]) -> bool:
    n = (name or "").lower()
    return any(h in n for h in DELEGATE_HINTS)


def snoozed(g: dict) -> bool:
    return bool(g.get("snooze_until") and g["snooze_until"] > time.time())


# ------------------------------------------------------------------ провайдер / сессия
@_ttl_cache(60)
def _provider_by_model(model: str) -> Optional[str]:
    if not model:
        return None
    try:
        with closing(core._events_conn(readonly=True)) as db:
            r = db.execute("SELECT provider FROM events WHERE model=? AND provider!='' ORDER BY ts DESC LIMIT 1", (model,)).fetchone()
            return r[0] if r else None
    except Exception:
        return None


@_ttl_cache(30)
def _session_row(sid: str) -> Optional[dict]:
    if not sid:
        return None
    try:
        with closing(core._state_db()) as db:
            r = db.execute(
                "SELECT billing_provider, source, parent_session_id, input_tokens, output_tokens, cache_write_tokens, "
                "estimated_cost_usd, actual_cost_usd FROM sessions WHERE id=?", (sid,)).fetchone()
            return dict(r) if r else None
    except Exception:
        return None


def provider_of(sid: str, model: str) -> Optional[str]:
    return _provider_by_model(model) or ((_session_row(sid) or {}).get("billing_provider")) or None


def is_subagent(sid: str, parent: str = "") -> bool:
    if parent:
        return True
    r = _session_row(sid) or {}
    return r.get("source") == "subagent" or bool(r.get("parent_session_id"))


def limits_view() -> Optional[dict]:
    """Кэш лимитов без сети. None — данных нет/устарели (тогда запускаем фоновое обновление)."""
    d = core._limits_cache.get("data")
    if not d or time.time() - d["fetched_at"] > 60:
        sh = core._load_shared_limits(LIMITS_MAX_AGE)
        if sh and (not d or sh["fetched_at"] > d["fetched_at"]):
            core._limits_cache.update(ts=sh["fetched_at"], data=sh)
            d = sh
    if not d or time.time() - d["fetched_at"] > LIMITS_MAX_AGE:
        core._bg_refresh()
        return None
    if time.time() - d["fetched_at"] > core.LIMITS_TTL:
        core._bg_refresh()
    return d


def _entry(lim: Optional[dict], provider: Optional[str]) -> Optional[dict]:
    if not lim or not provider:
        return None
    for e in lim["providers"]:
        if e["provider"] == provider:
            return e
    return None


@_ttl_cache(30)
def _budget_cached() -> dict:
    try:
        return core.budget_status()
    except Exception:
        log.debug("usage-meter: budget_status failed", exc_info=True)
        return {}


@_ttl_cache(5)
def session_usage(sid: str) -> dict:
    """«Новые» токены сессии (без чтения кэша) и стоимость в USD (по событиям, иначе по итогам сессии)."""
    new_tok, cost = 0, 0.0
    try:
        with closing(core._events_conn(readonly=True)) as db:
            for r in db.execute("SELECT model, SUM(input), SUM(output), SUM(cache_read), SUM(cache_write) FROM events "
                                "WHERE session_id=? GROUP BY model", (sid,)):
                t = {"input": r[1] or 0, "output": r[2] or 0, "cache_read": r[3] or 0, "cache_write": r[4] or 0}
                new_tok += t["input"] + t["output"] + t["cache_write"]
                c = core._own_cost_usd(r[0], t)
                cost += c or 0.0
    except Exception:
        pass
    row = _session_row(sid)
    if row:
        st_new = (row["input_tokens"] or 0) + (row["output_tokens"] or 0) + (row["cache_write_tokens"] or 0)
        new_tok = max(new_tok, st_new)
        cost = max(cost, row["actual_cost_usd"] or row["estimated_cost_usd"] or 0.0)
    return {"new_tokens": new_tok, "usd": cost}


@_ttl_cache(5)
def session_tool_calls(sid: str) -> int:
    try:
        with closing(core._state_db()) as db:
            return db.execute("SELECT COUNT(*) FROM messages WHERE session_id=? AND role='tool'", (sid,)).fetchone()[0]
    except Exception:
        return 0


@_ttl_cache(30)
def day_tool_calls(day: str) -> int:
    from datetime import datetime
    since = datetime.strptime(day, "%Y-%m-%d").timestamp()
    try:
        with closing(core._state_db()) as db:
            return db.execute("SELECT COUNT(*) FROM messages WHERE role='tool' AND timestamp >= ?", (since,)).fetchone()[0]
    except Exception:
        return 0


# ------------------------------------------------------------------ правила
def _provider_rules(g: dict, prov: str, lim: Optional[dict]) -> list[dict]:
    out: list[dict] = []
    e = _entry(lim, prov)
    kind = (e or {}).get("kind")
    label = (e or {}).get("label") or prov
    snapshot = (e or {}).get("snapshot") or {}
    fetched_at = snapshot.get("fetched_at")
    if kind == "subscription" and isinstance(fetched_at, (int, float)) and 0 <= time.time() - fetched_at <= LIMITS_MAX_AGE:
        wins = [w for w in (snapshot.get("windows") or []) if w.get("used_percent") is not None
                and (not w.get("resets_at") or w["resets_at"] > time.time())]
        if wins:
            w = max(wins, key=lambda x: x["used_percent"])
            pct = w["used_percent"]
            when = core._fmt_dur((w["resets_at"] - time.time()) if w.get("resets_at") else None)
            if g.get("stop_all_percent") and pct >= g["stop_all_percent"]:
                out.append({"rule": "stop_all", "scope": "all", "provider": prov,
                            "text": f"{label}: лимит «{core._win_ru(w['label'])}» израсходован на {pct:.0f}% "
                                    f"(порог остановки {g['stop_all_percent']:g}%), сброс через {when}"})
            if g.get("stop_delegation_percent") and pct >= g["stop_delegation_percent"]:
                out.append({"rule": "stop_delegation", "scope": "delegation", "provider": prov,
                            "text": f"{label}: лимит «{core._win_ru(w['label'])}» {pct:.0f}% "
                                    f"(порог запрета субагентов {g['stop_delegation_percent']:g}%), сброс через {when}"})
    elif kind == "api" and g.get("budget_block"):
        for key, b in _budget_cached().items():
            if b["percent"] >= 100:
                out.append({"rule": "budget", "scope": "all", "provider": prov,
                            "text": f"Бюджет API на {'день' if key == 'day_rub' else 'месяц'} исчерпан: "
                                    f"{b['spent']:.2f} из {b['limit']:.0f} ₽"})
    return out


def evaluate(session_id: str, model: str, parent: str = "", platform: str = "", provider: str = "") -> list[dict]:
    st = core.get_settings()
    g = st["guard"]
    if g["mode"] == "off" or snoozed(g):
        return []
    prov = provider or provider_of(session_id, model)
    lim = limits_view()
    out = _provider_rules(g, prov, lim) if prov else []
    # резерв для интерактива: фоновые запуски (cron) не заходят за N% окна подписки
    reserve = g.get("cron_reserve_percent")
    if reserve and (platform or "").lower() == "cron" and prov:
        e = _entry(lim, prov)
        snap = (e or {}).get("snapshot") or {}
        fetched = snap.get("fetched_at")
        wins = [w for w in (snap.get("windows") or []) if w.get("used_percent") is not None
                and (not w.get("resets_at") or w["resets_at"] > time.time())] if (
                    isinstance(fetched, (int, float)) and 0 <= time.time() - fetched <= LIMITS_MAX_AGE) else []
        if (e or {}).get("kind") == "subscription" and wins:
            w = max(wins, key=lambda x: x["used_percent"])
            if w["used_percent"] >= reserve:
                out.append({"rule": "cron_reserve", "scope": "all", "provider": prov,
                            "text": f"{e['label']}: фоновые запуски остановлены на {w['used_percent']:.0f}% лимита "
                                    f"(резерв для интерактива: {reserve:g}%)"})
    tcap, dcap = g.get("session_tool_cap"), g.get("day_tool_cap")
    if session_id and tcap and session_tool_calls(session_id) >= tcap:
        out.append({"rule": "tool_cap", "scope": "all", "provider": prov, "session": session_id,
                    "text": f"Лимит вызовов инструментов на сессию: {session_tool_calls(session_id)} из {tcap:,.0f}".replace(",", " ")})
    if dcap:
        from datetime import datetime
        n = day_tool_calls(datetime.now().strftime("%Y-%m-%d"))
        if n >= dcap:
            out.append({"rule": "day_tool_cap", "scope": "all", "provider": prov,
                        "text": f"Лимит вызовов инструментов за сутки: {n} из {dcap:,.0f}".replace(",", " ")})
    sub = is_subagent(session_id, parent)
    cap = g.get("subagent_token_cap") if sub else g.get("session_token_cap")
    rub_cap = g.get("session_rub_cap")
    if session_id and (cap or rub_cap):
        u = session_usage(session_id)
        who = "субагента" if sub else "сессии"
        if cap and u["new_tokens"] >= cap:
            out.append({"rule": "token_cap", "scope": "all", "provider": prov, "session": session_id,
                        "text": f"Лимит токенов {who} достигнут: {u['new_tokens']:,} из {cap:,.0f} (без чтения кэша)".replace(",", " ")})
        if rub_cap and (_entry(lim, prov) or {}).get("kind") == "api":
            rub = u["usd"] * core.get_fx()["usd_rub"]
            if rub >= rub_cap:
                out.append({"rule": "rub_cap", "scope": "all", "provider": prov, "session": session_id,
                            "text": f"Лимит расхода {who} достигнут: {rub:.2f} из {rub_cap:g} ₽"})
    return out


def status() -> dict:
    """Состояние защиты для интерфейса: режим, пауза, нарушения на уровне провайдеров/бюджета."""
    g = core.get_settings()["guard"]
    viol: list[dict] = []
    if g["mode"] != "off":
        lim = limits_view()
        for e in (lim or {}).get("providers", []):
            viol += _provider_rules(g, e["provider"], lim)
    return {"mode": g["mode"], "snoozed": snoozed(g), "snooze_until": g.get("snooze_until"), "violations": viol}


# ------------------------------------------------------------------ блокировка перед отправкой провайдеру
def _blocked_response(mode: str, model: str, text: str):
    from types import SimpleNamespace as NS
    if mode == "codex_responses":
        return NS(usage_guard_blocked=True, id="usage-meter-block", object="response", created_at=int(time.time()),
                  model=model, status="completed", output=[{"type": "message", "role": "assistant",
                  "content": [{"type": "output_text", "text": text}]}], output_text=text)
    if mode == "anthropic_messages":
        return NS(usage_guard_blocked=True, id="usage-meter-block", model=model, role="assistant",
                  content=[NS(type="text", text=text)], stop_reason="end_turn",
                  usage=NS(input_tokens=0, output_tokens=0))
    return NS(usage_guard_blocked=True, id="usage-meter-block", object="chat.completion", created=int(time.time()),
              model=model, choices=[NS(index=0, finish_reason="stop",
              message=NS(role="assistant", content=text, tool_calls=None))],
              usage=NS(prompt_tokens=0, completion_tokens=0, total_tokens=0,
                       prompt_tokens_details=None, completion_tokens_details=None))


def on_llm_execution(**kw: Any):
    """Проверка каждого основного запроса; не перехватывает вспомогательные вызовы Hermes."""
    next_call, request = kw["next_call"], kw.get("request")
    try:
        mode = core.get_settings()["guard"]["mode"]
        if mode == "block":
            hits = evaluate(kw.get("session_id") or "", kw.get("model") or "",
                            kw.get("parent_session_id") or "", kw.get("platform") or "",
                            kw.get("provider") or "")
            hits = [v for v in hits if v.get("scope") == "all"]
            if hits:
                _notify_violations(hits, True)
                text = "🛑 usage-meter: запрос не отправлен. " + "; ".join(v["text"] for v in hits)
                return _blocked_response(kw.get("api_mode"), kw.get("model") or "", text)
    except Exception:
        log.exception("usage-meter: ошибка проверки перед запросом; запрос будет продолжен")
    return next_call(request)


# ------------------------------------------------------------------ хуки
_BLOCK_TAIL = " Скажи об этом пользователю и не повторяй попытки. Снять: /limits snooze 60 или ⚙ Настройки в «Расход»."


def _notify_violations(viol: list[dict], blocked: bool) -> None:
    for v in viol:
        eid = f"guard|{v['rule']}|{v.get('provider')}|{v.get('session', '')}"
        prefix = "🛑 Остановлено" if blocked else "⚠️ Превышение (режим «только предупреждать»)"
        threading.Thread(target=notify_event, args=(eid, f"{prefix}: {v['text']}"), daemon=True).start()


_sid_model: dict = {}  # session_id -> модель последнего хода (в pre_tool_call модель не передаётся)
_sid_platform: dict = {}


def on_pre_llm_call(**kw: Any):
    try:
        sid = kw.get("session_id") or ""
        model = kw.get("model") or ""
        if sid and model:
            if len(_sid_model) > 500:
                _sid_model.clear()
            _sid_model[sid] = model
            _sid_platform[sid] = kw.get("platform") or ""
        mode = core.get_settings()["guard"]["mode"]
        viol = evaluate(sid, model, kw.get("parent_session_id") or "", kw.get("platform") or "") if mode != "off" else []
        blocking = [v for v in viol if v["scope"] == "all"]
        if viol:
            _notify_violations(viol, blocked=(mode == "block" and bool(blocking)))
        if mode == "block" and blocking:
            return {"action": "block", "message": "🛑 usage-meter: " + "; ".join(v["text"] for v in blocking) + "."}
        return chat_notice(sid)
    except Exception:
        log.debug("usage-meter: pre_llm_call failed", exc_info=True)
        return None


def on_pre_tool_call(**kw: Any):
    try:
        mode = core.get_settings()["guard"]["mode"]
        if mode != "block":
            return None
        sid = kw.get("session_id") or ""
        viol = evaluate(sid, kw.get("model") or _sid_model.get(sid, ""), kw.get("parent_session_id") or "",
                        kw.get("platform") or _sid_platform.get(sid, ""))
        if not viol:
            return None
        tool = kw.get("tool_name") or kw.get("name")
        hit = [v for v in viol if v["scope"] == "all" or (v["scope"] == "delegation" and is_delegate_tool(tool))]
        if hit:
            return {"action": "block", "message": "🛑 usage-meter: " + "; ".join(v["text"] for v in hit) + "." + _BLOCK_TAIL}
    except Exception:
        log.debug("usage-meter: pre_tool_call failed", exc_info=True)
    return None


# ------------------------------------------------------------------ уведомления
_chat_sent: dict = {}


@_ttl_cache(60)
def _alerts_cached() -> list:
    try:
        return core.alerts(limits_view() or {"providers": []})
    except Exception:
        return []


def chat_notice(sid: str):
    """Канал «в чат»: короткая вставка в контекст хода — агент сам сообщит пользователю (работает и в Telegram)."""
    cfg = core.get_settings()["alerts"]
    if not (cfg["enabled"] and cfg["channels"]["chat"]):
        return None
    now = time.time()
    fresh = []
    crit = False
    for a in _alerts_cached():
        key = (sid, a["id"])
        if now - _chat_sent.get(key, 0) > cfg["cooldown_hours"] * 3600:
            _chat_sent[key] = now
            fresh.append(a["text"])
            crit = crit or a.get("level") == "crit"
    if len(_chat_sent) > 500:
        _chat_sent.clear()
    if not fresh:
        return None
    tail = " Заверши текущий шаг, сохрани прогресс (заметки/коммит) и не начинай крупных новых задач." if crit else ""
    return {"context": "[usage-meter] Кратко сообщи пользователю в начале ответа: " + " | ".join(fresh) + "." + tail}


def _state_path():
    return core.data_dir() / "alert_state.json"


def notify_event(eid: str, text: str) -> bool:
    """Внешнее уведомление (Telegram) с общим на все процессы cooldown. True — отправлено."""
    try:
        cfg = core.get_settings()["alerts"]
        chat_id = cfg["telegram"]["chat_id"]
        if not (cfg["enabled"] and cfg["channels"]["telegram"] and chat_id):
            return False
        cooldown = cfg["cooldown_hours"] * 3600
        now = time.time()
        with core._file_lock("alert_state.lock"):
            try:
                st = json.loads(_state_path().read_text("utf-8"))
            except Exception:
                st = {}
            if now - st.get(eid, 0) < cooldown:
                return False
            st[eid] = now
            st = {k: v for k, v in st.items() if now - v < 7 * 86400}
            _state_path().write_text(json.dumps(st), "utf-8")
        ok, err = send_telegram("📊 Hermes · " + text, chat_id)
        if not ok:
            log.warning("usage-meter: telegram send failed: %s", err)
            with core._file_lock("alert_state.lock"):  # повтор через ~10 минут, а не через весь cooldown
                st = json.loads(_state_path().read_text("utf-8"))
                st[eid] = now - cooldown + 600
                _state_path().write_text(json.dumps(st), "utf-8")
        return ok
    except Exception:
        log.debug("usage-meter: notify_event failed", exc_info=True)
        return False


def send_telegram(text: str, chat_id: Optional[str] = None) -> tuple[bool, str]:
    """Отправка через бота Hermes (TELEGRAM_BOT_TOKEN берётся из окружения Hermes, в настройки плагина не копируется)."""
    chat_id = chat_id or core.get_settings()["alerts"]["telegram"]["chat_id"]
    if not chat_id:
        return False, "не указан chat id"
    token = None
    try:
        from agent.secret_scope import get_secret
        token = get_secret("TELEGRAM_BOT_TOKEN")
    except Exception:
        token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        return False, "у Hermes не настроен Telegram-бот (нет TELEGRAM_BOT_TOKEN)"
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": text[:3500], "disable_web_page_preview": "true"}).encode()
    try:
        req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data)
        with urllib.request.urlopen(req, timeout=10) as r:
            body = json.loads(r.read().decode("utf-8"))
        return bool(body.get("ok")), "" if body.get("ok") else str(body.get("description"))
    except urllib.error.HTTPError as exc:
        try:
            desc = json.loads(exc.read().decode("utf-8")).get("description", "")
        except Exception:
            desc = ""
        return False, f"Telegram ответил {exc.code}: {desc}"
    except Exception as exc:  # не включаем сообщение исключения: в URL — токен
        return False, f"сеть недоступна ({type(exc).__name__})"


# ------------------------------------------------------------------ фоновый монитор
_monitor = {"started": False}


def tick() -> None:
    cfg = core.get_settings()["alerts"]
    if not (cfg["enabled"] and cfg["channels"]["telegram"] and cfg["telegram"]["chat_id"]):
        return
    for a in core.alerts(core.get_limits()):
        notify_event(a["id"], a["text"])
    for v in status()["violations"]:
        notify_event(f"guard|{v['rule']}|{v.get('provider')}|", "🛡 " + v["text"])


def start_monitor(interval: float = 180.0) -> None:
    """Раз в несколько минут проверяет предупреждения и шлёт их в Telegram, даже если интерфейс закрыт."""
    if _monitor["started"]:
        return
    _monitor["started"] = True

    def loop():
        time.sleep(20 + random.random() * 20)
        while True:
            try:
                tick()
            except Exception:
                log.debug("usage-meter: monitor tick failed", exc_info=True)
            time.sleep(interval)
    threading.Thread(target=loop, daemon=True, name="usage-meter-monitor").start()


# ------------------------------------------------------------------ команды
def snooze(minutes: float) -> dict:
    return core.save_settings({"guard": {"snooze_until": time.time() + minutes * 60 if minutes > 0 else None}})["guard"]


def command(raw: str) -> str:
    parts = (raw or "").strip().split()
    cmd = parts[0].lower() if parts else "status"
    if cmd in ("status", "digest", ""):
        return core.digest()
    if cmd == "snooze":
        try:
            m = float(parts[1]) if len(parts) > 1 else 60.0
        except ValueError:
            return "Использование: /limits snooze [минуты]"
        snooze(m)
        return f"🛡 Защита приостановлена на {m:g} мин. Вернуть: /limits resume"
    if cmd == "resume":
        snooze(0)
        return "🛡 Защита снова включена."
    if cmd == "guard":
        mode = parts[1].lower() if len(parts) > 1 else ""
        if mode not in ("off", "warn", "block"):
            return "Использование: /limits guard off|warn|block"
        core.save_settings({"guard": {"mode": mode}})
        return f"🛡 Режим защиты: {mode}"
    if cmd == "test":
        ok, err = send_telegram("✅ usage-meter: тестовое уведомление")
        return "Тест отправлен в Telegram." if ok else f"Не удалось отправить: {err}"
    return "Команды: /limits [status] · snooze [мин] · resume · guard off|warn|block · test"
