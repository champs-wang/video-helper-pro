from __future__ import annotations

from sqlalchemy.orm import Session

from core.db.models.app_settings import AppSetting


def get_app_setting(session: Session, key: str) -> str | None:
    row = session.get(AppSetting, key)
    return row.value if row else None


def upsert_app_setting(session: Session, key: str, value: str, now_ms: int) -> None:
    row = session.get(AppSetting, key)
    if row:
        row.value = value
        row.updated_at_ms = now_ms
    else:
        session.add(AppSetting(key=key, value=value, updated_at_ms=now_ms))
