"""Тесты usage-meter на синтетическом HERMES_HOME. Запуск: python -m unittest discover -s tests
(нужен интерпретатор окружения Hermes, чтобы импортировался agent.account_usage; без него лимиты пустые)."""
import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

CORE = Path(__file__).resolve().parents[1] / "core.py"


def load_core(home: str):
    os.environ["HERMES_HOME"] = home
    for n in ("usage_meter_core", "usage_meter_guard"):
        sys.modules.pop(n, None)
    spec = importlib.util.spec_from_file_location("usage_meter_core", CORE)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["usage_meter_core"] = mod
    spec.loader.exec_module(mod)
    return mod


def make_state_db(home: Path, now: float):
    db = sqlite3.connect(home / "state.db")
    db.execute("""CREATE TABLE sessions(id TEXT PRIMARY KEY, source TEXT, model TEXT, model_config TEXT,
        parent_session_id TEXT, started_at REAL, ended_at REAL, last_activity_at REAL, input_tokens INT, output_tokens INT,
        cache_read_tokens INT, cache_write_tokens INT, reasoning_tokens INT, cwd TEXT, git_repo_root TEXT,
        billing_provider TEXT, billing_mode TEXT, estimated_cost_usd REAL, actual_cost_usd REAL, cost_status TEXT,
        title TEXT, api_call_count INT, message_count INT)""")
    rows = [
        ("s1", "desktop", "claude-sonnet-5-5", "{}", None, now - 3600, None, now - 600, 1000, 5000, 100000, 2000, 0,
         "/w/proj", "/w/proj", "anthropic", None, 1.5, None, "estimated", "main", 10, 5),
        ("s2", "subagent", "deepseek-v4.1-flash", json.dumps({"_subagent_id": "sa-1"}), "s1", now - 3000, None, now - 1000,
         10_000, 2_000, 0, 0, 0, "/w/proj", None, "plusvibe", None, 0.0, None, "unknown", "sub", 3, 2),
    ]
    db.executemany("INSERT INTO sessions VALUES(" + ",".join("?" * 23) + ")", rows)
    db.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, tool_name TEXT, timestamp REAL)")
    db.executemany("INSERT INTO messages(session_id, role, tool_name, timestamp) VALUES(?,?,?,?)",
                   [("s1", "user", None, now - 500)] + [("s1", "tool", "terminal", now - 400 + i) for i in range(5)] +
                   [("s2", "tool", "read_file", now - 300)])
    db.execute("""CREATE TABLE session_model_usage(session_id TEXT, model TEXT, billing_provider TEXT DEFAULT '', billing_base_url TEXT DEFAULT '',
        billing_mode TEXT DEFAULT '', task TEXT DEFAULT '', api_call_count INT DEFAULT 0, input_tokens INT DEFAULT 0, output_tokens INT DEFAULT 0,
        cache_read_tokens INT DEFAULT 0, cache_write_tokens INT DEFAULT 0, reasoning_tokens INT DEFAULT 0, estimated_cost_usd REAL DEFAULT 0,
        actual_cost_usd REAL DEFAULT 0, cost_status TEXT, cost_source TEXT, first_seen REAL, last_seen REAL)""")
    db.executemany("INSERT INTO session_model_usage(session_id, model, billing_provider, task, api_call_count, input_tokens, output_tokens, cache_read_tokens, last_seen) VALUES(?,?,?,?,?,?,?,?,?)",
                   [("s1", "claude-sonnet-5-5", "anthropic", "", 10, 1000, 5000, 100000, now - 600),
                    ("s1", "claude-haiku-5-5", "anthropic", "title_generation", 1, 100, 20, 0, now - 600)])
    db.commit()
    db.close()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.now = time.time()
        make_state_db(self.home, self.now)
        self.c = load_core(str(self.home))
        # без сети: фиксированный курс, пустые лимиты
        (self.c.data_dir() / "config.json").write_text(json.dumps({"usd_rub": 100}))
        self.c._limits_cache.update(ts=time.time(), data={"fetched_at": self.now, "providers": [
            {"provider": "anthropic", "label": "Claude", "kind": "subscription", "snapshot": None},
            {"provider": "plusvibe", "label": "DeepSeek", "kind": "api", "snapshot": None}]})
        self.c._shared_limits_path().unlink(missing_ok=True)
        self.c._bg_refresh = lambda: None  # фоновые потоки не должны писать в каталог, который тест удаляет

    def tearDown(self):
        self.tmp.cleanup()


class CoreTests(Base):

    def test_day_totals_and_split(self):
        d = self.c.collect("day")
        self.assertGreater(d["totals"]["tokens"]["total"], 0)
        by = {p["provider"]: p for p in d["providers"]}
        self.assertIn("anthropic", by)
        self.assertEqual(by["plusvibe"]["sub"]["tokens"]["total"], by["plusvibe"]["tokens"]["total"])
        self.assertEqual(by["anthropic"]["sub"]["tokens"]["total"], 0)

    def test_deepseek_priced_by_builtin_table_in_rub(self):
        d = self.c.collect("week")
        p = next(x for x in d["providers"] if x["provider"] == "plusvibe")
        self.assertGreater(p["rub"], 0)
        # 10000*0.15 + 2000*0.6 = 2700 -> $0.0027 -> 0.27 ₽ при курсе 100
        self.assertAlmostEqual(p["rub"], 0.27, places=2)

    def test_event_recording_is_exact_and_idempotent(self):
        kw = dict(session_id="s1", provider="anthropic", model="claude-sonnet-5-5", api_request_id="r1",
                  usage={"input_tokens": 10, "output_tokens": 20, "cache_read_tokens": 30}, ended_at=self.now)
        self.c.record_event(**kw)
        self.c.record_event(**kw)
        evs = self.c._read_events(0, None)
        self.assertEqual(len(evs), 1)
        d = self.c.collect("session", "s1")
        # события + остаток сессии не должны удваивать итоги
        self.assertEqual(d["totals"]["tokens"]["input"], 1000 + 10_000)

    def test_subagent_included_in_session_tree(self):
        d = self.c.collect("session", "s1")
        self.assertEqual(d["totals"]["sessions"], 2)

    def test_previous_period(self):
        d = self.c.stats("day")
        self.assertIn("previous", d)

    def test_settings_validation(self):
        with self.assertRaises(ValueError):
            self.c.save_settings({"usd_rub": "abc"})
        s = self.c.save_settings({"budgets": {"day_rub": 50}, "alerts": {"thresholds": [90, 70]}})
        self.assertEqual(s["budgets"]["day_rub"], 50.0)
        self.assertEqual(s["alerts"]["thresholds"], [70, 90])

    def test_forecast_flags_fast_burn(self):
        ra = self.now + 4 * 3600
        lim = {"providers": [{"provider": "anthropic", "label": "Claude", "kind": "subscription", "snapshot": {"windows": [
            {"label": "Current session", "used_percent": 60.0, "resets_at": ra, "resets_in": 4 * 3600}]}}]}
        f = self.c.forecast(lim)[0]
        self.assertTrue(f["run_out_before_reset"])  # 60% за 1ч -> кончится через ~40 мин
        self.assertLess(f["eta_seconds"], 4 * 3600)

    def test_budget_alert(self):
        self.c.save_settings({"budgets": {"day_rub": 0.01}})
        a = self.c.alerts({"providers": []})
        self.assertTrue(any(x["id"].startswith("budget|day_rub") for x in a))

    def test_export_csv(self):
        e = self.c.export_data("week", None, "csv")
        self.assertTrue(e["filename"].endswith(".csv"))
        self.assertIn("session_id", e["content"])

    def test_empty_home_does_not_crash(self):
        with tempfile.TemporaryDirectory() as t:
            c = load_core(t)
            sqlite3.connect(Path(t) / "state.db").execute("CREATE TABLE sessions(id TEXT)").connection.close()
            with self.assertRaises(Exception):
                c.collect("day")  # нет колонок — честная ошибка, а не молчаливый мусор


def sub_limits(c, now, pct):
    return {"fetched_at": time.time(), "providers": [
        {"provider": "anthropic", "label": "Claude", "kind": "subscription", "snapshot": {
            "fetched_at": time.time(), "windows": [{"label": "Current session", "used_percent": pct,
                                                    "resets_at": now + 3600, "resets_in": 3600}]}},
        {"provider": "plusvibe", "label": "DeepSeek", "kind": "api", "snapshot": None}]}


class NewFeatureTests(Base):
    def test_deepseek_peak_schedule_and_cost_doubling(self):
        import datetime as dt
        peak = dt.datetime(2026, 12, 7, 2, 0, tzinfo=dt.timezone.utc).timestamp()       # понедельник 02:00 UTC
        off = dt.datetime(2026, 12, 7, 12, 0, tzinfo=dt.timezone.utc).timestamp()
        sat = dt.datetime(2026, 12, 5, 2, 0, tzinfo=dt.timezone.utc).timestamp()        # суббота
        self.assertTrue(self.c.deepseek_peak(peak))
        self.assertFalse(self.c.deepseek_peak(off))
        self.assertFalse(self.c.deepseek_peak(sat))
        tok = {"input": 10000, "output": 2000, "cache_read": 0, "cache_write": 0}
        base = self.c._own_cost_usd("deepseek-v4.1-flash", tok, off)
        self.assertAlmostEqual(self.c._own_cost_usd("deepseek-v4.1-flash", tok, peak), base * 2)
        self.assertAlmostEqual(self.c._own_cost_usd("deepseek-v4.1-flash", tok), base)
        self.assertAlmostEqual(self.c._own_cost_usd("claude-sonnet-5-5", tok, peak) or 0, 0)  # пик только для DeepSeek

    def test_error_hook_and_summary(self):
        self.c.record_error(provider="anthropic", model="m", status_code=429, reason="rate_limit", retryable=True, session_id="s1")
        self.c.record_error(provider="anthropic", model="m", status_code=529, reason="overloaded", session_id="s1",
                            ended_at=time.time() - 3600)
        e = self.c.error_summary(900)["anthropic"]
        self.assertEqual(e["recent"], 1)
        self.assertEqual(e["day"], 2)
        self.assertIn("429 rate_limit", e["reasons"])

    def test_event_records_ttft_finish_ctx(self):
        self.c.record_event(session_id="s1", provider="anthropic", model="m", api_request_id="t1", ended_at=self.now,
                            started_at=self.now - 3.0, first_chunk_at=self.now - 2.5, finish_reason="stop", context_length=200000,
                            api_duration=3.0, usage={"input_tokens": 1, "output_tokens": 30})
        r = self.c._read_events(0, None)[0]
        self.assertAlmostEqual(r["ttft"], 0.5)
        self.assertEqual((r["finish"], r["ctx"]), ("stop", 200000))

    def test_old_schema_is_migrated(self):
        import sqlite3 as sq
        with tempfile.TemporaryDirectory() as t:
            c = load_core(t)
            db = sq.connect(c.events_db_path())
            db.execute("CREATE TABLE events(id INTEGER PRIMARY KEY AUTOINCREMENT, req TEXT UNIQUE, ts REAL NOT NULL, session_id TEXT, "
                       "provider TEXT, model TEXT, platform TEXT, input INTEGER DEFAULT 0, output INTEGER DEFAULT 0, "
                       "cache_read INTEGER DEFAULT 0, cache_write INTEGER DEFAULT 0, reasoning INTEGER DEFAULT 0, duration REAL)")
            db.commit(); db.close()
            c._MIGRATED["done"] = False
            c.ensure_schema()
            cols = {r[1] for r in sq.connect(c.events_db_path()).execute("PRAGMA table_info(events)")}
            self.assertTrue({"ttft", "finish", "ctx"} <= cols)

    def test_analytics_bundle(self):
        b = self.c.analytics().bundle("week")
        self.assertEqual({m["model"] for m in b["models"]}, {"claude-sonnet-5-5"})
        self.assertEqual(b["tools"][0]["tool"], "terminal")
        self.assertEqual(b["aux"]["tasks"][0]["task"], "title_generation")
        self.assertGreater(b["cache"]["hit_percent"], 90)

    def test_activity(self):
        a = self.c.analytics().activity(30)
        self.assertEqual(a["active_days"], 1)
        self.assertEqual(a["streak"], 1)
        self.assertEqual(len(a["hours"]), 24)
        self.assertGreater(sum(d["tokens"] for d in a["days"]), 0)


class ProviderBackoffTests(Base):
    def test_codex_real_hermes_fetch_and_dashboard(self):
        from unittest.mock import patch
        from types import SimpleNamespace
        from agent import account_usage
        from agent.credential_pool import PooledCredential
        entries = [PooledCredential.from_dict('openai-codex', {'id': 'one', 'label': 'openai-codex-oauth-2', 'access_token': 'token-one', 'priority': 0}),
                   PooledCredential.from_dict('openai-codex', {'id': 'two', 'label': 'openai-codex-oauth-1', 'access_token': 'token-two', 'priority': 1})]
        def fake_json(url, headers, *, timeout):
            value = 17 if headers['Authorization'].endswith('token-one') else 73
            return {'rate_limit': {'primary_window': {'used_percent': value}}}
        self.c.candidate_providers = lambda: ['openai-codex']
        self.c._codex_entries = lambda: entries
        self.c._limits_cache.update(ts=0, data=None)
        with patch.object(account_usage, '_get_json', side_effect=fake_json), \
             patch.object(account_usage, 'resolve_codex_runtime_credentials', side_effect=AssertionError('rotation')):
            result = self.c.get_limits(force=True)
        self.assertEqual([x['snapshot']['windows'][0]['used_percent'] for x in result['providers']], [17, 73])
        self.assertEqual([x['account_number'] for x in result['providers']], [2, 1])
        spec = importlib.util.spec_from_file_location('usage_meter_api_test', CORE.parent / 'dashboard/plugin_api.py')
        api = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(api)
        with patch.object(api, '_core', return_value=SimpleNamespace(limits_full=lambda refresh: result)):
            self.assertEqual(api.limits()['providers'], result['providers'])

    def test_codex_pool_distinct_stable_and_failure(self):
        from types import ModuleType, SimpleNamespace
        from unittest.mock import patch
        from datetime import datetime, timezone
        account = ModuleType("agent.account_usage")
        cache = ModuleType("agent.account_usage_cache")
        auth = ModuleType("hermes_cli.auth_codex")
        cache._identity_id_for = lambda provider, entry: entry.id
        auth._codex_pool_route_base_url = lambda url: url
        calls = []
        def fetch(provider, **kw):
            calls.append(kw)
            if kw['api_key'] == 'bad':
                return None
            w = SimpleNamespace(label='Session', used_percent=23, reset_at=None, detail=None)
            return SimpleNamespace(windows=[w], fetched_at=datetime.now(timezone.utc), details=[])
        account.fetch_account_usage = fetch
        entries = [SimpleNamespace(id='a', runtime_api_key='good', runtime_base_url='route'),
                   SimpleNamespace(id='b', runtime_api_key='bad', runtime_base_url='route')]
        with patch.dict(sys.modules, {'agent.account_usage': account, 'agent.account_usage_cache': cache,
                                      'hermes_cli.auth_codex': auth}):
            first = self.c._codex_pool_limits(entries)
            second = self.c._codex_pool_limits(entries[::-1])
        self.assertEqual([x['account_number'] for x in first], [1, 2])
        self.assertEqual([x['account_number'] for x in second], [2, 1])
        self.assertEqual(first[0]['snapshot']['windows'][0]['used_percent'], 23)
        self.assertIsNone(first[1]['snapshot'])
        self.assertEqual(first[1]['fetch_state']['fail'], 1)
        self.assertTrue(all(c['read_only'] for c in calls))
        self.assertEqual(len(calls), 2)
        self.assertNotIn('good', self.c._prov_state_path().read_text())

    def test_failure_backs_off_and_keeps_last_snapshot(self):
        calls = []
        good = {"provider": "anthropic", "windows": [{"label": "x", "used_percent": 5.0}], "fetched_at": time.time()}
        seq = [good, None, None]

        def fake(provider):
            calls.append(provider)
            return seq.pop(0)
        self.c._fetch_one = fake
        self.assertEqual(self.c._fetch_cached("anthropic"), good)
        # внутри интервала сетевой запрос не повторяется
        self.assertEqual(self.c._fetch_cached("anthropic"), good)
        self.assertEqual(len(calls), 1)
        # интервал прошёл -> запрос; он падает -> отдаём прошлый снимок и уходим в паузу
        st = self.c._load_prov_state()
        st["anthropic"]["next"] = 0
        self.c._prov_state_path().write_text(json.dumps(st))
        self.assertEqual(self.c._fetch_cached("anthropic"), good)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.c._fetch_cached("anthropic"), good)  # пауза после сбоя: без запроса
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.c._load_prov_state()["anthropic"]["fail"], 1)

    def test_old_snapshot_dropped(self):
        old = {"provider": "p", "windows": [], "fetched_at": time.time() - 2 * 3600}
        self.c._prov_state_path().write_text(json.dumps({"p": {"snap": old, "fail": 2, "next": time.time() + 999}}))
        self.assertIsNone(self.c._fetch_cached("p"))


class GuardTests(Base):

    def setUp(self):
        super().setUp()
        self.g = self.c.guard()
        for cache in (self.g._provider_by_model.cache, self.g._session_row.cache, self.g.session_usage.cache,
                      self.g._budget_cached.cache, self.g._alerts_cached.cache):
            cache.clear()

    def set_limits(self, pct):
        self.c._limits_cache.update(ts=time.time(), data=sub_limits(self.c, self.now, pct))

    def test_off_never_blocks(self):
        self.set_limits(99)
        self.assertEqual(self.g.evaluate("s1", "claude-sonnet-5-5"), [])
        self.assertIsNone(self.g.on_pre_llm_call(session_id="s1", model="claude-sonnet-5-5"))

    def test_block_mode_blocks_turn_and_tools(self):
        self.c.save_settings({"guard": {"mode": "block", "stop_all_percent": 95}})
        self.set_limits(97)
        r = self.g.on_pre_llm_call(session_id="s1", model="claude-sonnet-5-5")
        self.assertEqual(r["action"], "block")
        t = self.g.on_pre_tool_call(session_id="s1", tool_name="terminal")
        self.assertEqual(t["action"], "block")

    def test_below_threshold_passes(self):
        self.c.save_settings({"guard": {"mode": "block", "stop_all_percent": 95}})
        self.set_limits(50)
        self.assertIsNone(self.g.on_pre_llm_call(session_id="s1", model="claude-sonnet-5-5"))

    def test_warn_mode_does_not_block(self):
        self.c.save_settings({"guard": {"mode": "warn", "stop_all_percent": 95}})
        self.set_limits(99)
        self.assertEqual(len(self.g.evaluate("s1", "claude-sonnet-5-5")), 1)
        self.assertIsNone(self.g.on_pre_llm_call(session_id="s1", model="claude-sonnet-5-5"))
        self.assertIsNone(self.g.on_pre_tool_call(session_id="s1", tool_name="terminal"))

    def test_delegation_rule_blocks_only_delegate_tool(self):
        self.c.save_settings({"guard": {"mode": "block", "stop_delegation_percent": 80}})
        self.set_limits(85)
        self.assertIsNone(self.g.on_pre_llm_call(session_id="s1", model="claude-sonnet-5-5"))
        self.assertIsNone(self.g.on_pre_tool_call(session_id="s1", tool_name="terminal"))
        self.assertEqual(self.g.on_pre_tool_call(session_id="s1", tool_name="delegate_task")["action"], "block")

    def test_snooze_and_resume(self):
        self.c.save_settings({"guard": {"mode": "block", "stop_all_percent": 95}})
        self.set_limits(99)
        self.g.snooze(30)
        self.assertEqual(self.g.evaluate("s1", "claude-sonnet-5-5"), [])
        self.g.snooze(0)
        self.assertTrue(self.g.evaluate("s1", "claude-sonnet-5-5"))

    def test_token_cap_and_subagent_cap(self):
        self.c.save_settings({"guard": {"mode": "block", "session_token_cap": 1e9, "subagent_token_cap": 5000}})
        self.assertEqual(self.g.evaluate("s1", "claude-sonnet-5-5"), [])  # основная сессия: 8.1k < 1e9
        v = self.g.evaluate("s2", "deepseek-v4.1-flash")  # субагент: 12k >= 5000
        self.assertTrue(any(x["rule"] == "token_cap" for x in v))

    def test_stale_limits_do_not_block(self):
        self.c.save_settings({"guard": {"mode": "block", "stop_all_percent": 95}})
        d = sub_limits(self.c, self.now, 99)
        d["fetched_at"] = time.time() - 3 * 3600
        self.c._limits_cache.update(ts=time.time(), data=d)
        self.g.core._bg_refresh = lambda: None
        self.assertEqual(self.g.evaluate("s1", "claude-sonnet-5-5"), [])

    def test_unknown_setting_rejected(self):
        with self.assertRaises(ValueError):
            self.c.save_settings({"guard": {"nonsense": 1}})
        with self.assertRaises(ValueError):
            self.c.save_settings({"guard": {"mode": "explode"}})
        with self.assertRaises(ValueError):
            self.c.save_settings({"guard": {"stop_all_percent": 500}})

    def test_notify_cooldown_shared(self):
        self.c.save_settings({"alerts": {"channels": {"telegram": True}, "telegram": {"chat_id": "123"}, "cooldown_hours": 1}})
        sent = []
        self.g.send_telegram = lambda text, chat_id=None: (sent.append(text) or (True, ""))
        self.assertTrue(self.g.notify_event("x", "a"))
        self.assertFalse(self.g.notify_event("x", "a"))  # cooldown
        self.assertTrue(self.g.notify_event("y", "b"))
        self.assertEqual(len(sent), 2)

    def test_notify_disabled_without_chat_id(self):
        self.c.save_settings({"alerts": {"channels": {"telegram": True}}})
        self.assertFalse(self.g.notify_event("x", "a"))

    def test_failed_send_retries_soon(self):
        self.c.save_settings({"alerts": {"channels": {"telegram": True}, "telegram": {"chat_id": "1"}, "cooldown_hours": 6}})
        self.g.send_telegram = lambda text, chat_id=None: (False, "boom")
        self.assertFalse(self.g.notify_event("x", "a"))
        st = json.loads(self.g._state_path().read_text())
        self.assertLess(st["x"] + 6 * 3600 - time.time(), 700)  # повтор примерно через 10 минут

    def test_chat_notice_once_per_session(self):
        self.c.save_settings({"alerts": {"channels": {"chat": True}}, "budgets": {"day_rub": 0.0001}})
        self.g._chat_sent.clear()
        self.g._alerts_cached.cache.clear()
        r1 = self.g.chat_notice("s1")
        self.assertIsNotNone(r1)
        self.assertIsNone(self.g.chat_notice("s1"))

    def test_slash_commands(self):
        self.assertIn("защиты", self.g.command("guard block"))
        self.assertEqual(self.c.get_settings()["guard"]["mode"], "block")
        self.assertIn("приостановлена", self.g.command("snooze 5"))
        self.assertIn("включена", self.g.command("resume"))
        self.assertIn("Команды", self.g.command("wat"))

    def test_execution_gate_blocks_each_response_shape(self):
        self.c.save_settings({"guard": {"mode": "block", "stop_all_percent": 60}})
        self.set_limits(70)
        calls = []
        for mode in ("chat_completions", "anthropic_messages", "codex_responses"):
            r = self.g.on_llm_execution(next_call=lambda req: calls.append(req), request={},
                                        session_id="s1", model="claude-sonnet-5-5",
                                        provider="anthropic", api_mode=mode)
            self.assertTrue(r.usage_guard_blocked)
        self.assertEqual(calls, [])

    def test_execution_gate_through_hermes_middleware_chain(self):
        from hermes_cli.middleware import run_llm_execution_middleware
        from unittest.mock import patch
        from types import SimpleNamespace
        self.c.save_settings({"guard": {"mode": "block", "stop_all_percent": 60}})
        self.set_limits(70)
        calls = []
        manager = SimpleNamespace(_middleware={"llm_execution": [self.g.on_llm_execution]})
        with patch("hermes_cli.plugins._delivery_manager", return_value=manager):
            for mode in ("chat_completions", "anthropic_messages", "codex_responses"):
                response = run_llm_execution_middleware({}, lambda req: calls.append(req),
                    session_id="s1", model="claude-sonnet-5-5", provider="anthropic", api_mode=mode)
                self.assertTrue(response.usage_guard_blocked)
                if mode == "chat_completions":
                    self.assertIn("запрос не отправлен", response.choices[0].message.content)
                elif mode == "anthropic_messages":
                    self.assertIn("запрос не отправлен", response.content[0].text)
                else:
                    self.assertIn("запрос не отправлен", response.output_text)
        self.assertEqual(calls, [])

    def test_stale_snapshot_and_expired_window_do_not_block(self):
        self.c.save_settings({"guard": {"mode": "block", "stop_all_percent": 60, "cron_reserve_percent": 60}})
        self.set_limits(90)
        snap = self.c._limits_cache["data"]["providers"][0]["snapshot"]
        snap["fetched_at"] = time.time() - self.g.LIMITS_MAX_AGE - 1
        self.assertEqual(self.g.evaluate("s1", "claude-sonnet-5-5", platform="cron"), [])
        snap["fetched_at"] = time.time()
        snap["windows"][0]["resets_at"] = time.time() - 1
        self.assertEqual(self.g.evaluate("s1", "claude-sonnet-5-5", platform="cron"), [])

    def test_execution_gate_off_passes_once_and_propagates_error(self):
        self.c.save_settings({"guard": {"mode": "off"}})
        calls = []
        def dispatch(req):
            calls.append(req)
            raise RuntimeError("provider error")
        with self.assertRaises(RuntimeError):
            self.g.on_llm_execution(next_call=dispatch, request={"x": 1})
        self.assertEqual(calls, [{"x": 1}])

    def test_tool_call_caps(self):
        self.c.save_settings({"guard": {"mode": "block", "session_tool_cap": 5}})
        v = self.g.evaluate("s1", "claude-sonnet-5-5")
        self.assertTrue(any(x["rule"] == "tool_cap" for x in v))
        self.assertFalse(any(x["rule"] == "tool_cap" for x in self.g.evaluate("s2", "deepseek-v4.1-flash")))
        self.c.save_settings({"guard": {"session_tool_cap": None, "day_tool_cap": 6}})
        self.g.day_tool_calls.cache.clear()
        self.assertTrue(any(x["rule"] == "day_tool_cap" for x in self.g.evaluate("s1", "claude-sonnet-5-5")))

    def test_cron_reserve_only_for_cron(self):
        self.c.save_settings({"guard": {"mode": "block", "cron_reserve_percent": 60}})
        self.set_limits(70)
        self.assertEqual(self.g.evaluate("s1", "claude-sonnet-5-5", "", "cli"), [])
        v = self.g.evaluate("s1", "claude-sonnet-5-5", "", "cron")
        self.assertEqual([x["rule"] for x in v], ["cron_reserve"])
        r = self.g.on_pre_llm_call(session_id="s1", model="claude-sonnet-5-5", platform="cron")
        self.assertEqual(r["action"], "block")
        self.assertIsNone(self.g.on_pre_llm_call(session_id="s1", model="claude-sonnet-5-5", platform="cli"))

    def test_crit_chat_notice_asks_to_save_progress(self):
        self.c.save_settings({"alerts": {"channels": {"chat": True}}, "budgets": {"day_rub": 0.0001}})
        self.g._chat_sent.clear(); self.g._alerts_cached.cache.clear()
        # бюджет уже превышен локально (расходы DeepSeek > 0.0001 ₽) -> крит
        r = self.g.chat_notice("s9")
        self.assertIsNotNone(r)
        self.assertIn("сохрани прогресс", r["context"])

    def test_status_reports_violations(self):
        self.c.save_settings({"guard": {"mode": "warn", "stop_all_percent": 90}})
        self.set_limits(95)
        st = self.g.status()
        self.assertEqual(st["mode"], "warn")
        self.assertEqual(len(st["violations"]), 1)


if __name__ == "__main__":
    unittest.main()
