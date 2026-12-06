"""usage-meter: учёт токенов и лимитов, защита от перерасхода, уведомления, команда /limits."""
import importlib.util
import logging
import sys
from pathlib import Path

log = logging.getLogger("usage_meter")


def _core():
    name = "usage_meter_core"
    mod = sys.modules.get(name)
    if mod is None:
        spec = importlib.util.spec_from_file_location(name, Path(__file__).resolve().parent / "core.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return mod


def _on_api_call(**kwargs):
    try:
        _core().record_event(**kwargs)
    except Exception:
        log.debug("usage-meter hook failed", exc_info=True)


def _on_api_error(**kwargs):
    try:
        _core().record_error(**kwargs)
    except Exception:
        log.debug("usage-meter api_request_error hook failed", exc_info=True)


def _pre_llm_call(**kwargs):
    try:
        return _core().guard().on_pre_llm_call(**kwargs)
    except Exception:
        log.debug("usage-meter pre_llm_call failed", exc_info=True)


def _pre_tool_call(**kwargs):
    try:
        return _core().guard().on_pre_tool_call(**kwargs)
    except Exception:
        log.debug("usage-meter pre_tool_call failed", exc_info=True)


def _limits_command(raw_args: str = "", **_):
    try:
        return _core().guard().command(raw_args)
    except Exception as exc:  # noqa: BLE001
        return f"usage-meter: ошибка: {exc}"


def _llm_execution(**kwargs):
    return _core().guard().on_llm_execution(**kwargs)


def register(ctx):
    ctx.register_middleware("llm_execution", _llm_execution)
    ctx.register_hook("post_api_request", _on_api_call)
    ctx.register_hook("post_auxiliary_call", _on_api_call)
    ctx.register_hook("api_request_error", _on_api_error)
    ctx.register_hook("pre_llm_call", _pre_llm_call)
    ctx.register_hook("pre_tool_call", _pre_tool_call)
    try:
        ctx.register_command("limits", _limits_command,
                             description="Лимиты и расход: /limits [snooze N | resume | guard off|warn|block | test]")
    except Exception:
        log.debug("usage-meter: register_command unavailable", exc_info=True)
    try:
        _core().ensure_schema()
        _core().guard().start_monitor()
    except Exception:
        log.debug("usage-meter: monitor not started", exc_info=True)
