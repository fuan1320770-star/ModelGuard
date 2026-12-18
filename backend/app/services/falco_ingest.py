"""Falco runtime-alert ingestion adapter.

Falco writes JSON alerts (``json_output: true``) or POSTs them to a webhook.
This adapter maps each alert into a ModelGuard ``AuditEvent`` with
``source="falco"`` and ``type="falco.alert"``, classifies it through the audit
rule engine into a ``falco-alert`` finding whose severity follows the Falco
priority, and correlates it with an agent session:

- ``mg.session`` / ``modelguard.session`` (or ``session_id``) in
  ``output_fields`` links the alert to an existing agent session and its model
  traces; the ``?session_id=`` query / ``--session-id`` CLI flag overrides it;
- without either, the session falls back to ``falco:<container.name>`` (or
  ``falco:<container.id[:12]>`` / ``falco-host``);
- ``mg.agent`` / ``modelguard.agent`` names the agent on new sessions, with
  ``container.name`` and the Falco hostname as fallbacks.

Supported payloads: one alert object, a JSON array, ``{"alerts": [...]}`` (also
``events`` / ``items`` / ``data``) or JSONL text (one alert per line).
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from ..config import Settings
from ..models import AuditEvent, AuditFinding, iso, utcnow
from .audit_rules import FALCO_PRIORITY_SEVERITY
from .audit_service import ingest_event
from .notifications import kick_dispatchers

FALCO_EVENT_TYPE = "falco.alert"
FALCO_SOURCE = "falco"
FALCO_SESSION_KEYS = (
    "mg.session",
    "modelguard.session",
    "modelguard_session",
    "session_id",
    "session.id",
    "trace.session_id",
)
FALCO_AGENT_KEYS = ("mg.agent", "modelguard.agent")
EMPTY_VALUES = {None, "", "<NA>", "N/A", "n/a", "unknown"}
_NANO_TS_RE = re.compile(r"^(.*\.\d{6})\d+(.*)$")


@dataclass
class FalcoAlert:
    ts: datetime
    rule: str
    priority: str
    severity: str
    source: str
    output: str
    output_fields: dict[str, Any]
    hostname: str | None
    tags: list[str]
    session_id: str | None
    agent: str | None


@dataclass
class FalcoReport:
    alerts: list[FalcoAlert] = field(default_factory=list)
    skipped: int = 0


def _parse_ts(value: Any) -> datetime | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        if not math.isfinite(float(value)):
            return None
        seconds = float(value)
        if seconds > 100_000_000_000_000_000:  # epoch nanoseconds
            seconds /= 1_000_000_000
        elif seconds > 100_000_000_000_000:  # epoch microseconds
            seconds /= 1_000_000
        elif seconds > 100_000_000_000:  # epoch milliseconds
            seconds /= 1000
        try:
            return datetime.fromtimestamp(seconds, tz=UTC).replace(tzinfo=None)
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    text = _NANO_TS_RE.sub(r"\1\2", text)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        return parsed.astimezone(UTC).replace(tzinfo=None)
    return parsed


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _clean(value: Any) -> str:
    text = _text(value)
    return "" if text in EMPTY_VALUES else text


def _unwrap(raw: Any) -> tuple[list[Any], int]:
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise ValueError("Falco alert body is empty")
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        if parsed is not None:
            return _unwrap(parsed)
        entries: list[Any] = []
        malformed = 0
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except ValueError:
                malformed += 1
        if not entries:
            raise ValueError("No JSON alert entries could be parsed from the Falco payload")
        return entries, malformed
    if isinstance(raw, list):
        return raw, 0
    if isinstance(raw, dict):
        for key in ("alerts", "events", "items", "data"):
            value = raw.get(key)
            if isinstance(value, list):
                return value, 0
        if "rule" in raw and ("output" in raw or "priority" in raw or "output_fields" in raw):
            return [raw], 0
        raise ValueError(
            'Unsupported Falco payload: expected an alert object, a JSON array, {"alerts": [...]} or JSONL text'
        )
    raise ValueError("Falco payload must be JSON text, a JSON array or an object")


def _output_fields(entry: dict[str, Any]) -> dict[str, Any]:
    fields = entry.get("output_fields")
    if isinstance(fields, str):
        try:
            fields = json.loads(fields)
        except ValueError:
            fields = {}
    if not isinstance(fields, dict):
        fields = {}
    merged: dict[str, Any] = {}
    for key, value in entry.items():
        if "." in str(key):
            merged[str(key)] = value
    merged.update({str(key): value for key, value in fields.items()})
    labels = merged.get("container.labels") or merged.get("container.label")
    if isinstance(labels, str):
        try:
            labels = json.loads(labels)
        except ValueError:
            labels = None
    if isinstance(labels, dict):
        for key, value in labels.items():
            merged.setdefault(str(key), value)
    return merged


def _first_field(fields: dict[str, Any], keys: tuple[str, ...]) -> str:
    lowered = {str(key).lower(): value for key, value in fields.items()}
    for key in keys:
        value = lowered.get(key.lower())
        cleaned = _clean(value)
        if cleaned:
            return cleaned
    return ""


def _parse_alert(entry: dict[str, Any]) -> FalcoAlert | None:
    rule = _clean(entry.get("rule"))
    if not rule:
        return None
    fields = _output_fields(entry)
    priority = (_clean(entry.get("priority") or entry.get("level")) or "warning").lower()
    severity = FALCO_PRIORITY_SEVERITY.get(priority, "medium")
    output = _text(entry.get("output") or entry.get("message"))
    raw_time = entry.get("time") or entry.get("ts") or entry.get("timestamp") or entry.get("utc_time")
    ts = _parse_ts(raw_time) or utcnow()
    falco_source = _clean(entry.get("source")) or "syscall"
    hostname = _clean(entry.get("hostname")) or None
    raw_tags = entry.get("tags")
    tags = [str(tag) for tag in raw_tags] if isinstance(raw_tags, list) else []
    session_id = _first_field(fields, FALCO_SESSION_KEYS) or None
    agent = (
        _first_field(fields, FALCO_AGENT_KEYS)
        or _clean(fields.get("container.name"))
        or _clean(fields.get("k8s.pod.name"))
        or hostname
        or None
    )
    return FalcoAlert(
        ts=ts,
        rule=rule[:200],
        priority=priority[:30],
        severity=severity,
        source=falco_source[:40],
        output=output[:4000],
        output_fields=fields,
        hostname=hostname,
        tags=tags,
        session_id=session_id[:120] if session_id else None,
        agent=agent[:120] if agent else None,
    )


def parse_falco_alerts(raw: Any, *, max_alerts: int = 500) -> FalcoReport:
    entries, skipped = _unwrap(raw)
    alerts: list[FalcoAlert] = []
    for entry in entries:
        if not isinstance(entry, dict):
            skipped += 1
            continue
        alert = _parse_alert(entry)
        if alert is None:
            skipped += 1
            continue
        alerts.append(alert)
        if len(alerts) > max_alerts:
            raise ValueError(f"Falco payload exceeds the {max_alerts} alert import limit")
    if not alerts:
        raise ValueError("No Falco alerts were found in the payload")
    return FalcoReport(alerts=alerts, skipped=skipped)


def _fallback_session(fields: dict[str, Any]) -> str:
    container_name = _clean(fields.get("container.name")) or _clean(fields.get("k8s.pod.name"))
    if container_name:
        return f"falco:{container_name}"[:120]
    container_id = _clean(fields.get("container.id"))
    if container_id:
        return f"falco:{container_id[:12]}"[:120]
    return "falco-host"


def _build_detail(alert: FalcoAlert) -> dict[str, Any]:
    fields = alert.output_fields
    command = _clean(fields.get("proc.cmdline")) or _clean(fields.get("proc.exe"))
    path = _clean(fields.get("fd.name"))
    detail: dict[str, Any] = {
        "command": command or None,
        "path": path or None,
        "container": _clean(fields.get("container.name")) or _clean(fields.get("k8s.pod.name")) or None,
        "container_id": _clean(fields.get("container.id")) or None,
        "process": _clean(fields.get("proc.name")) or None,
        "pid": fields.get("proc.pid"),
        "user": _clean(fields.get("user.name")) or None,
        "event_type": _clean(fields.get("evt.type")) or None,
        "falco": {
            "rule": alert.rule,
            "priority": alert.priority,
            "severity": alert.severity,
            "source": alert.source,
            "output": alert.output,
            "output_fields": alert.output_fields,
            "hostname": alert.hostname,
            "tags": alert.tags,
        },
    }
    return {key: value for key, value in detail.items() if value is not None or key == "falco"}


def ingest_falco_alert(
    db: Session,
    settings: Settings,
    factory: sessionmaker[Session],
    alert: FalcoAlert,
    *,
    session_id: str | None = None,
    agent: str | None = None,
    notify: bool = True,
) -> tuple[AuditEvent, list[AuditFinding]]:
    fields = alert.output_fields
    resolved_session = (session_id or alert.session_id or _fallback_session(fields))[:120]
    resolved_agent = (agent or alert.agent or "").strip()[:120] or None
    detail = _build_detail(alert)
    target = detail.get("path") or detail.get("command") or alert.rule
    actor = detail.get("user") or detail.get("process") or None
    return ingest_event(
        db,
        session_id=resolved_session,
        event_type=FALCO_EVENT_TYPE,
        ts=alert.ts,
        source=FALCO_SOURCE,
        actor=actor,
        target=str(target)[:500],
        detail=detail,
        severity=alert.severity,
        agent=resolved_agent,
        settings=settings,
        factory=factory,
        notify=notify,
    )


def import_falco_alerts(
    factory: sessionmaker[Session],
    settings: Settings,
    raw: Any,
    *,
    session_id: str | None = None,
    agent: str | None = None,
    notify: bool = True,
) -> dict[str, Any]:
    report = parse_falco_alerts(raw, max_alerts=settings.falco_ingest_max_alerts)
    sessions: set[str] = set()
    priorities: dict[str, int] = {}
    findings_created = 0
    with factory() as db:
        for alert in report.alerts:
            event, findings = ingest_falco_alert(
                db,
                settings,
                factory,
                alert,
                session_id=session_id,
                agent=agent,
                notify=notify,
            )
            sessions.add(event.session_id)
            priorities[alert.priority] = priorities.get(alert.priority, 0) + 1
            findings_created += len(findings)
        db.commit()
    if notify and findings_created:
        kick_dispatchers()
    return {
        "ingested": len(report.alerts),
        "findings_created": findings_created,
        "skipped": report.skipped,
        "sessions": sorted(sessions),
        "priorities": dict(sorted(priorities.items())),
    }


def falco_status(db: Session, settings: Settings) -> dict[str, Any]:
    falco_events = select(AuditEvent.id).where(AuditEvent.source == FALCO_SOURCE)
    alerts = db.scalar(select(func.count()).select_from(AuditEvent).where(AuditEvent.source == FALCO_SOURCE)) or 0
    sessions = (
        db.scalar(select(func.count(func.distinct(AuditEvent.session_id))).where(AuditEvent.source == FALCO_SOURCE))
        or 0
    )
    findings = (
        db.scalar(select(func.count()).select_from(AuditFinding).where(AuditFinding.event_id.in_(falco_events))) or 0
    )
    last = db.scalar(select(func.max(AuditEvent.ts)).where(AuditEvent.source == FALCO_SOURCE))
    return {
        "enabled": settings.falco_ingest_enabled,
        "ingest_path": "/api/integrations/falco/alerts",
        "alerts": int(alerts),
        "sessions": int(sessions),
        "findings": int(findings),
        "last_alert_at": iso(last),
    }
