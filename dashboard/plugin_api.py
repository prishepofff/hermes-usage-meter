"""Эндпоинты usage-meter: /api/plugins/usage-meter/{limits,stats,settings,export,digest}."""
import importlib.util
import sys
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Body, HTTPException, Query

router = APIRouter()


def _core():
    name = "usage_meter_core"
    mod = sys.modules.get(name)
    if mod is None:
        spec = importlib.util.spec_from_file_location(name, Path(__file__).resolve().parents[1] / "core.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return mod


_SID = r"^[A-Za-z0-9_:\-]*$"


@router.get("/limits")
def limits(refresh: bool = False):
    try:
        return _core().limits_full(refresh=refresh)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(503, f"limits unavailable: {exc}") from exc


@router.get("/stats")
def stats(range: str = Query("day", pattern="^(session|5h|day|week|month|all)$"),
          session_id: str = Query("", max_length=128, pattern=_SID)):
    if range == "session" and not session_id:
        raise HTTPException(400, "session_id required for range=session")
    try:
        return _core().stats(range, session_id or None)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(503, f"stats unavailable: {exc}") from exc


@router.get("/export")
def export(range: str = Query("day", pattern="^(session|5h|day|week|month|all)$"),
           session_id: str = Query("", max_length=128, pattern=_SID),
           format: str = Query("csv", pattern="^(csv|json)$")):
    if range == "session" and not session_id:
        raise HTTPException(400, "session_id required for range=session")
    try:
        return _core().export_data(range, session_id or None, format)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(503, f"export unavailable: {exc}") from exc


@router.get("/settings")
def get_settings():
    return _core().get_settings()


@router.post("/settings")
def set_settings(patch: dict[str, Any] = Body(...)):
    try:
        return _core().save_settings(patch)
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/digest")
def digest():
    return {"text": _core().digest()}


@router.post("/guard/snooze")
def guard_snooze(body: dict[str, Any] = Body(...)):
    """minutes > 0 — приостановить защиту; 0 — вернуть."""
    try:
        minutes = float(body.get("minutes", 60))
    except (TypeError, ValueError) as exc:
        raise HTTPException(400, "minutes: число") from exc
    if not (0 <= minutes <= 7 * 24 * 60):
        raise HTTPException(400, "minutes: 0…10080")
    return _core().guard().snooze(minutes)


@router.post("/telegram/test")
def telegram_test():
    ok, err = _core().guard().send_telegram("✅ usage-meter: тестовое уведомление")
    return {"ok": ok, "error": err}


@router.get("/analytics")
def analytics(range: str = Query("week", pattern="^(5h|day|week|month|year|all)$")):
    try:
        return _core().analytics().bundle(range)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(503, f"analytics unavailable: {exc}") from exc


@router.get("/activity")
def activity(days: int = Query(365, ge=7, le=730)):
    try:
        return _core().analytics().activity(days)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(503, f"activity unavailable: {exc}") from exc
