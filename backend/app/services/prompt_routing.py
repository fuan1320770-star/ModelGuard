from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from ..config import Settings
from ..ids import new_id
from ..models import AssetUsage, PromptAsset, PromptRelease, PromptSessionBinding, PromptVersion, iso, utcnow
from ..schemas import PromptClearOverrideIn, PromptPromoteIn, PromptRollbackIn, PromptRolloutIn
from .gate_service import (
    GateReportError,
    GateValidationError,
    find_rollout_release_for_experiment,
    gate_report_summary,
    online_config_for_rollout,
    resolve_gate_report,
    validate_online_promotion,
)
from .prompt_service import (
    PromptConflictError,
    PromptNotFoundError,
    PromptValidationError,
    estimate_tokens,
    find_version,
    record_asset_usage,
)

_ROUTING_KEYS = ("session_id", "user_id")
_VARIABLE_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
_RESOLVE_ATTEMPTS = 5
_STABLE_ACTIONS = ("initial", "promote", "rollback", "emergency_rollback")


class PromptTemplateError(PromptValidationError):
    """Raised when a prompt template variable has no value in the request."""


def bucket_for(workspace_id: str, asset_id: str, experiment_id: str, routing_key_value: str) -> int:
    """Deterministic 0..99 bucket from SHA-256 of the canonical JSON routing tuple."""
    payload = json.dumps(
        [workspace_id, asset_id, experiment_id, routing_key_value],
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return int.from_bytes(hashlib.sha256(payload).digest(), "big") % 100


def find_asset_by_ref(db: Session, workspace_id: str, ref: str) -> PromptAsset:
    asset = db.scalar(
        select(PromptAsset).where(
            PromptAsset.workspace_id == workspace_id,
            (PromptAsset.id == ref) | (PromptAsset.name == ref),
        )
    )
    if not asset:
        raise PromptNotFoundError(f"Prompt asset not found: {ref}")
    return asset


def _get_asset(db: Session, asset_id: str, workspace_id: str | None) -> PromptAsset:
    asset = db.get(PromptAsset, asset_id)
    if not asset or (workspace_id is not None and asset.workspace_id != workspace_id):
        raise PromptNotFoundError("Prompt asset not found")
    return asset


def _require_version(db: Session, asset: PromptAsset, ref: str) -> PromptVersion:
    version = find_version(db, asset.id, ref)
    if not version:
        raise PromptValidationError(f"version not found for asset: {ref}")
    return version


def _load_version(db: Session, asset: PromptAsset, version_id: str | None) -> PromptVersion | None:
    if not version_id:
        return None
    version = db.get(PromptVersion, version_id)
    if not version or version.asset_id != asset.id:
        return None
    return version


def _binding_key(workspace_id: str, raw: str) -> str:
    return f"{workspace_id}:{raw}"[:160]


def _expiry(now, settings: Settings):
    minutes = settings.prompt_binding_idle_timeout_minutes
    if minutes is None or minutes <= 0:
        return None
    return now + timedelta(minutes=minutes)


def _active_binding(
    db: Session,
    asset: PromptAsset,
    scope: str,
    key: str,
    experiment_id: str | None = None,
) -> PromptSessionBinding | None:
    stmt = select(PromptSessionBinding).where(
        PromptSessionBinding.workspace_id == asset.workspace_id,
        PromptSessionBinding.asset_id == asset.id,
        PromptSessionBinding.binding_scope == scope,
        PromptSessionBinding.binding_key == key,
        PromptSessionBinding.ended_at.is_(None),
    )
    if scope == "user":
        stmt = stmt.where(PromptSessionBinding.experiment_id == experiment_id)
    stmt = stmt.order_by(PromptSessionBinding.bound_at.desc())
    return db.scalar(stmt)


def _close_binding(binding: PromptSessionBinding, now, reason: str) -> None:
    binding.ended_at = now
    binding.end_reason = reason


def _touch_binding(binding: PromptSessionBinding, now, settings: Settings) -> None:
    binding.last_seen_at = now
    binding.expires_at = _expiry(now, settings)


def _create_binding(
    db: Session,
    asset: PromptAsset,
    *,
    scope: str,
    key: str,
    experiment_id: str | None,
    release_id: str | None,
    version_id: str,
    variant: str,
    now,
    settings: Settings,
) -> PromptSessionBinding:
    binding = PromptSessionBinding(
        id=new_id("psb"),
        workspace_id=asset.workspace_id,
        asset_id=asset.id,
        binding_scope=scope,
        binding_key=key,
        release_id=release_id,
        experiment_id=experiment_id,
        routing_revision=asset.routing_revision,
        version_id=version_id,
        variant=variant,
        bound_at=now,
        last_seen_at=now,
        expires_at=_expiry(now, settings),
    )
    try:
        with db.begin_nested():
            db.add(binding)
            db.flush()
        return binding
    except IntegrityError:
        existing = _active_binding(db, asset, scope, key, experiment_id)
        if existing:
            return existing
        raise


def _resolution(
    asset: PromptAsset,
    version: PromptVersion,
    *,
    variant: str,
    experiment_id: str | None,
    release_id: str | None,
    binding_id: str | None = None,
    bound: bool = False,
) -> dict[str, Any]:
    return {
        "asset": asset,
        "version": version,
        "variant": variant,
        "experiment_id": experiment_id,
        "release_id": release_id,
        "binding_id": binding_id,
        "bound": bound,
        "experiment_traffic": bool(experiment_id),
        "non_experiment": not bool(experiment_id),
        "routing_revision": asset.routing_revision,
    }


def _resolve_once(
    db: Session,
    settings: Settings,
    asset: PromptAsset,
    *,
    session_id: str | None,
    user_id: str | None,
    now,
    pinned_version_id: str | None = None,
) -> dict[str, Any]:
    if asset.status != "active":
        raise PromptConflictError("asset is archived")
    if asset.emergency_override_version_id:
        version = _load_version(db, asset, asset.emergency_override_version_id)
        if not version:
            raise PromptConflictError("emergency override version is missing")
        return _resolution(
            asset,
            version,
            variant="override",
            experiment_id=None,
            release_id=asset.current_release_id,
        )
    if pinned_version_id:
        # Explicit request-level pin wins over stable / canary / session binding but still
        # respects an active emergency override above.
        pinned = find_version(db, asset.id, str(pinned_version_id).strip())
        if pinned is None:
            raise PromptValidationError(f"pinned version not found for asset '{asset.name}': {pinned_version_id}")
        return _resolution(
            asset,
            pinned,
            variant="pinned",
            experiment_id=None,
            release_id=asset.current_release_id,
        )

    routing_key = asset.routing_key if asset.routing_key in _ROUTING_KEYS else "session_id"
    raw_identity = session_id if routing_key == "session_id" else user_id
    identity = str(raw_identity).strip() if raw_identity else ""
    stable = _load_version(db, asset, asset.active_version_id)
    if not stable:
        raise PromptConflictError("asset has no active stable version")
    if not identity:
        # Missing trusted routing identity: serve Stable as non-experiment traffic, never bind anonymously.
        return _resolution(
            asset,
            stable,
            variant="stable",
            experiment_id=None,
            release_id=asset.current_release_id,
        )

    session_key = _binding_key(asset.workspace_id, str(session_id).strip()) if session_id else None
    user_key = _binding_key(asset.workspace_id, str(user_id).strip()) if user_id else None

    # Existing session binding always wins so multi-turn conversations never drift.
    if session_key:
        binding = _active_binding(db, asset, "session", session_key)
        if binding:
            if binding.expires_at and binding.expires_at <= now:
                _close_binding(binding, now, "expired")
                db.flush()
            else:
                version = _load_version(db, asset, binding.version_id)
                if version:
                    _touch_binding(binding, now, settings)
                    db.flush()
                    return _resolution(
                        asset,
                        version,
                        variant=binding.variant,
                        experiment_id=binding.experiment_id,
                        release_id=binding.release_id,
                        binding_id=binding.id,
                        bound=True,
                    )
                _close_binding(binding, now, "invalid_version")
                db.flush()

    experiment_id = None
    canary = None
    if asset.current_experiment_id and asset.canary_version_id and (asset.canary_percent or 0) > 0:
        canary = _load_version(db, asset, asset.canary_version_id)
        if canary:
            experiment_id = asset.current_experiment_id

    if routing_key == "user_id":
        version = stable
        variant = "stable"
        group = None
        if experiment_id:
            group = _active_binding(db, asset, "user", user_key, experiment_id)
            if group and group.expires_at and group.expires_at <= now:
                _close_binding(group, now, "expired")
                db.flush()
                group = None
            if group:
                if _load_version(db, asset, group.version_id):
                    _touch_binding(group, now, settings)
                    db.flush()
                else:
                    _close_binding(group, now, "invalid_version")
                    db.flush()
                    group = None
            if not group:
                bucket = bucket_for(asset.workspace_id, asset.id, experiment_id, identity)
                if bucket < (asset.canary_percent or 0):
                    chosen, chosen_variant = canary, "canary"
                else:
                    chosen, chosen_variant = stable, "stable"
                group = _create_binding(
                    db,
                    asset,
                    scope="user",
                    key=user_key,
                    experiment_id=experiment_id,
                    release_id=asset.current_release_id,
                    version_id=chosen.id,
                    variant=chosen_variant,
                    now=now,
                    settings=settings,
                )
            version = _load_version(db, asset, group.version_id) or stable
            variant = group.variant
            if session_key:
                session_binding = _create_binding(
                    db,
                    asset,
                    scope="session",
                    key=session_key,
                    experiment_id=group.experiment_id,
                    release_id=group.release_id or asset.current_release_id,
                    version_id=version.id,
                    variant=variant,
                    now=now,
                    settings=settings,
                )
                return _resolution(
                    asset,
                    version,
                    variant=session_binding.variant,
                    experiment_id=session_binding.experiment_id,
                    release_id=session_binding.release_id,
                    binding_id=session_binding.id,
                    bound=True,
                )
            return _resolution(
                asset,
                version,
                variant=variant,
                experiment_id=group.experiment_id,
                release_id=group.release_id,
                binding_id=group.id,
                bound=True,
            )
        if session_key:
            session_binding = _create_binding(
                db,
                asset,
                scope="session",
                key=session_key,
                experiment_id=None,
                release_id=asset.current_release_id,
                version_id=stable.id,
                variant="stable",
                now=now,
                settings=settings,
            )
            return _resolution(
                asset,
                stable,
                variant="stable",
                experiment_id=None,
                release_id=session_binding.release_id,
                binding_id=session_binding.id,
                bound=True,
            )
        return _resolution(
            asset,
            stable,
            variant="stable",
            experiment_id=None,
            release_id=asset.current_release_id,
        )

    # session_id routing mode (identity is the session id, so session_key is present here).
    version = stable
    variant = "stable"
    if experiment_id:
        bucket = bucket_for(asset.workspace_id, asset.id, experiment_id, identity)
        if bucket < (asset.canary_percent or 0):
            version, variant = canary, "canary"
    if session_key:
        session_binding = _create_binding(
            db,
            asset,
            scope="session",
            key=session_key,
            experiment_id=experiment_id,
            release_id=asset.current_release_id,
            version_id=version.id,
            variant=variant,
            now=now,
            settings=settings,
        )
        bound_version = _load_version(db, asset, session_binding.version_id) or version
        return _resolution(
            asset,
            bound_version,
            variant=session_binding.variant,
            experiment_id=session_binding.experiment_id,
            release_id=session_binding.release_id,
            binding_id=session_binding.id,
            bound=True,
        )
    return _resolution(
        asset,
        version,
        variant=variant,
        experiment_id=experiment_id,
        release_id=asset.current_release_id,
    )


def resolve_prompt(
    db: Session,
    settings: Settings,
    asset_id: str,
    *,
    session_id: str | None = None,
    user_id: str | None = None,
    now=None,
    commit: bool = True,
    pinned_version_id: str | None = None,
) -> dict[str, Any]:
    """Resolve the version for a request, creating/updating sticky bindings atomically.

    ``pinned_version_id`` (version label such as ``v2`` or a version id) pins the request to
    that exact version (variant ``pinned``) without touching stable/canary routing or session
    bindings; it still respects an active emergency override.
    """
    last_error: Exception | None = None
    for attempt in range(_RESOLVE_ATTEMPTS):
        asset = db.get(PromptAsset, asset_id)
        if not asset:
            raise PromptNotFoundError("Prompt asset not found")
        try:
            result = _resolve_once(
                db,
                settings,
                asset,
                session_id=session_id,
                user_id=user_id,
                now=now or utcnow(),
                pinned_version_id=pinned_version_id,
            )
            if commit:
                db.commit()
            else:
                db.flush()
            return result
        except IntegrityError as exc:
            db.rollback()
            last_error = exc
            time.sleep(0.02 * (attempt + 1))
        except OperationalError as exc:
            db.rollback()
            message = str(exc).lower()
            if "locked" not in message and "busy" not in message:
                raise
            last_error = exc
            time.sleep(0.03 * (attempt + 1))
    raise PromptConflictError("could not resolve a stable binding under concurrent writes") from last_error


def _close_bindings(
    db: Session,
    asset_id: str,
    *,
    reason: str,
    now,
    scope: str | None = None,
    experiment_id: str | None = None,
    except_version_id: str | None = None,
) -> int:
    stmt = update(PromptSessionBinding).where(
        PromptSessionBinding.asset_id == asset_id,
        PromptSessionBinding.ended_at.is_(None),
    )
    if scope is not None:
        stmt = stmt.where(PromptSessionBinding.binding_scope == scope)
    if experiment_id is not None:
        stmt = stmt.where(PromptSessionBinding.experiment_id == experiment_id)
    if except_version_id is not None:
        stmt = stmt.where(PromptSessionBinding.version_id != except_version_id)
    result = db.execute(stmt.values(ended_at=now, end_reason=reason))
    return int(result.rowcount or 0)


def _commit_release(
    db: Session,
    asset: PromptAsset,
    *,
    expected_revision: int,
    action: str,
    asset_updates: dict[str, Any],
    release_fields: dict[str, Any],
    now,
) -> PromptRelease:
    if expected_revision != asset.routing_revision:
        raise PromptConflictError(
            f"routing_revision mismatch: expected {expected_revision}, current {asset.routing_revision}"
        )
    previous_release_id = asset.current_release_id
    new_revision = expected_revision + 1
    release_id = new_id("prl")
    values = {
        **asset_updates,
        "routing_revision": new_revision,
        "current_release_id": release_id,
        "updated_at": now,
    }
    result = db.execute(
        update(PromptAsset)
        .where(PromptAsset.id == asset.id, PromptAsset.routing_revision == expected_revision)
        .values(**values)
    )
    if int(result.rowcount or 0) != 1:
        db.rollback()
        raise PromptConflictError("routing configuration changed concurrently; refresh and retry")
    release = PromptRelease(
        id=release_id,
        asset_id=asset.id,
        action=action,
        experiment_id=release_fields.get("experiment_id"),
        previous_release_id=previous_release_id,
        rollback_target_release_id=release_fields.get("rollback_target_release_id"),
        routing_revision=new_revision,
        from_active_version_id=release_fields.get("from_active_version_id"),
        to_active_version_id=release_fields.get("to_active_version_id"),
        canary_version_id=release_fields.get("canary_version_id"),
        canary_percent=release_fields.get("canary_percent", 0),
        routing_key=release_fields.get("routing_key") or asset.routing_key,
        emergency_override_version_id=release_fields.get("emergency_override_version_id"),
        gate_report_id=release_fields.get("gate_report_id"),
        eval_experiment_id=release_fields.get("eval_experiment_id"),
        gate_report=release_fields.get("gate_report"),
        online_config=release_fields.get("online_config") or {},
        operator=release_fields.get("operator") or "",
        note=release_fields.get("note") or "",
        created_at=now,
    )
    db.add(release)
    db.commit()
    db.refresh(asset)
    db.refresh(release)
    return release


def _parse_iso_dt(value: Any):
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    return parsed


def _gate_fields(
    payload: PromptRolloutIn | PromptPromoteIn | PromptRollbackIn | PromptClearOverrideIn,
) -> dict[str, Any]:
    return {
        "gate_report_id": payload.gate_report_id,
        "gate_report": payload.gate_report,
        "eval_experiment_id": payload.eval_experiment_id,
        "operator": payload.operator,
        "note": payload.note,
    }


def _check_expected_revision(asset: PromptAsset, expected: int) -> None:
    if expected != asset.routing_revision:
        raise PromptConflictError(f"routing_revision mismatch: expected {expected}, current {asset.routing_revision}")


def rollout_prompt(
    db: Session,
    asset_id: str,
    payload: PromptRolloutIn,
    *,
    workspace_id: str = "ws_default",
    settings: Settings | None = None,
) -> tuple[PromptRelease, dict[str, Any]]:
    settings = settings or Settings()
    asset = _get_asset(db, asset_id, workspace_id)
    _check_expected_revision(asset, payload.expected_routing_revision)
    if asset.emergency_override_version_id:
        raise PromptConflictError("emergency override is active; clear it before rolling out")
    if not asset.active_version_id:
        raise PromptValidationError("asset has no active stable version")
    target = _require_version(db, asset, payload.version)
    if target.id == asset.active_version_id:
        raise PromptValidationError("cannot roll out the current active version")
    now = utcnow()
    routing_key = payload.routing_key or asset.routing_key
    percent = payload.canary_percent
    old_experiment_id = asset.current_experiment_id
    closed = 0
    if percent == 0:
        if not old_experiment_id:
            raise PromptValidationError("canary_percent=0 only ends an active canary experiment")
        closed = _close_bindings(
            db, asset.id, scope="user", experiment_id=old_experiment_id, reason="experiment_ended", now=now
        )
        asset_updates = {"canary_version_id": None, "canary_percent": 0, "current_experiment_id": None}
        release_fields = {
            "experiment_id": old_experiment_id,
            "from_active_version_id": asset.active_version_id,
            "to_active_version_id": asset.active_version_id,
            "canary_version_id": None,
            "canary_percent": 0,
            "routing_key": asset.routing_key,
        }
    else:
        same_combo = (
            bool(old_experiment_id) and asset.canary_version_id == target.id and asset.routing_key == routing_key
        )
        if old_experiment_id and not same_combo:
            closed = _close_bindings(
                db, asset.id, scope="user", experiment_id=old_experiment_id, reason="experiment_ended", now=now
            )
        experiment_id = old_experiment_id if same_combo else new_id("exp")
        asset_updates = {
            "canary_version_id": target.id,
            "canary_percent": percent,
            "current_experiment_id": experiment_id,
            "routing_key": routing_key,
        }
        release_fields = {
            "experiment_id": experiment_id,
            "from_active_version_id": asset.active_version_id,
            "to_active_version_id": asset.active_version_id,
            "canary_version_id": target.id,
            "canary_percent": percent,
            "routing_key": routing_key,
        }
    release_fields.update(_gate_fields(payload))
    if percent > 0:
        experiment = None
        report_row = None
        if settings.prompt_gate_enforce:
            try:
                experiment, report_row = resolve_gate_report(
                    db,
                    settings,
                    payload,
                    asset,
                    target,
                    stage="rollout",
                )
            except GateReportError as exc:
                raise PromptConflictError(str(exc)) from exc
        existing_release = None
        if same_combo and old_experiment_id:
            existing_release = find_rollout_release_for_experiment(db, asset.id, old_experiment_id)
            if (
                existing_release is not None
                and (asset.canary_percent or 0) > 0
                and percent > (asset.canary_percent or 0)
            ):
                existing_cfg = (
                    existing_release.online_config if isinstance(existing_release.online_config, dict) else {}
                )
                observation_minutes = int(existing_cfg.get("observation_minutes") or 0)
                started_at = _parse_iso_dt(existing_cfg.get("started_at")) or existing_release.created_at
                elapsed_minutes = (now - started_at).total_seconds() / 60.0
                if observation_minutes > 0 and elapsed_minutes < observation_minutes:
                    raise PromptConflictError(
                        "online observation window is incomplete "
                        f"({elapsed_minutes:.2f}/{observation_minutes} minutes); "
                        "cannot increase canary traffic before the frozen window completes"
                    )
        existing_cfg = (
            existing_release.online_config
            if existing_release is not None
            and isinstance(existing_release.online_config, dict)
            and existing_release.online_config
            else None
        )
        online_cfg = online_config_for_rollout(experiment, payload, settings, existing=existing_cfg)
        if not online_cfg.get("started_at"):
            online_cfg["started_at"] = iso(now)
        release_fields["online_config"] = online_cfg
        if settings.prompt_gate_enforce and report_row is not None:
            release_fields["gate_report_id"] = report_row.id
            release_fields["eval_experiment_id"] = (
                experiment.id if experiment is not None else release_fields.get("eval_experiment_id")
            )
            if payload.gate_report is None:
                release_fields["gate_report"] = gate_report_summary(report_row)
    else:
        release_fields["online_config"] = {}
    release = _commit_release(
        db,
        asset,
        expected_revision=payload.expected_routing_revision,
        action="rollout",
        asset_updates=asset_updates,
        release_fields=release_fields,
        now=now,
    )
    return release, {"affects_existing_sessions": False, "closed_bindings": closed}


def promote_prompt(
    db: Session,
    asset_id: str,
    payload: PromptPromoteIn,
    *,
    workspace_id: str = "ws_default",
    settings: Settings | None = None,
) -> tuple[PromptRelease, dict[str, Any]]:
    settings = settings or Settings()
    asset = _get_asset(db, asset_id, workspace_id)
    _check_expected_revision(asset, payload.expected_routing_revision)
    if asset.emergency_override_version_id:
        raise PromptConflictError("emergency override is active; clear it before promoting")
    if not asset.current_experiment_id or not asset.canary_version_id:
        raise PromptValidationError("no active canary experiment to promote")
    target = _require_version(db, asset, asset.canary_version_id)
    now = utcnow()
    old_experiment_id = asset.current_experiment_id
    closed = _close_bindings(
        db, asset.id, scope="user", experiment_id=old_experiment_id, reason="experiment_ended", now=now
    )
    release_fields = {
        "experiment_id": old_experiment_id,
        "from_active_version_id": asset.active_version_id,
        "to_active_version_id": target.id,
        "canary_version_id": None,
        "canary_percent": 0,
        "routing_key": asset.routing_key,
        **_gate_fields(payload),
    }
    if settings.prompt_gate_enforce:
        try:
            experiment, report_row = resolve_gate_report(
                db,
                settings,
                payload,
                asset,
                target,
                stage="promote",
            )
            rollout_release = find_rollout_release_for_experiment(db, asset.id, old_experiment_id or "")
            if rollout_release is None:
                raise GateValidationError(
                    "no canary rollout release with frozen online observation policy exists for this experiment"
                )
            if rollout_release.eval_experiment_id and rollout_release.eval_experiment_id != experiment.id:
                raise GateValidationError(
                    "gate report experiment does not match the offline experiment approved at rollout"
                )
            existing_cfg = (
                rollout_release.online_config
                if isinstance(rollout_release.online_config, dict) and rollout_release.online_config
                else None
            )
            online_cfg = online_config_for_rollout(experiment, payload, settings, existing=existing_cfg)
            started_at = _parse_iso_dt((existing_cfg or {}).get("started_at")) or rollout_release.created_at
            online_cfg["started_at"] = iso(started_at)
            online_summary = validate_online_promotion(
                db,
                settings,
                asset,
                experiment,
                report_row,
                target,
                online_config=online_cfg,
                started_at=started_at,
            )
        except GateValidationError as exc:
            raise PromptConflictError(str(exc)) from exc
        except GateReportError as exc:
            raise PromptConflictError(str(exc)) from exc
        release_fields["gate_report_id"] = report_row.id
        release_fields["eval_experiment_id"] = experiment.id
        if payload.gate_report is None:
            summary = gate_report_summary(report_row)
            summary["online_gate"] = {
                key: online_summary.get(key)
                for key in (
                    "status",
                    "experiment_id",
                    "started_at",
                    "elapsed_minutes",
                    "failed_checks",
                    "insufficient_checks",
                )
            }
            release_fields["gate_report"] = summary
    release = _commit_release(
        db,
        asset,
        expected_revision=payload.expected_routing_revision,
        action="promote",
        asset_updates={
            "active_version_id": target.id,
            "canary_version_id": None,
            "canary_percent": 0,
            "current_experiment_id": None,
        },
        release_fields=release_fields,
        now=now,
    )
    return release, {"affects_existing_sessions": False, "closed_bindings": closed}


def _default_rollback_target(db: Session, asset: PromptAsset) -> PromptVersion | None:
    history = list(
        db.scalars(
            select(PromptRelease)
            .where(PromptRelease.asset_id == asset.id)
            .order_by(PromptRelease.created_at.desc(), PromptRelease.id.desc())
        )
    )
    for row in history:
        if (
            row.action in _STABLE_ACTIONS
            and row.to_active_version_id
            and row.to_active_version_id != asset.active_version_id
        ):
            version = _load_version(db, asset, row.to_active_version_id)
            if version:
                return version
    return None


def rollback_prompt(
    db: Session,
    asset_id: str,
    payload: PromptRollbackIn,
    *,
    workspace_id: str = "ws_default",
) -> tuple[PromptRelease, dict[str, Any]]:
    asset = _get_asset(db, asset_id, workspace_id)
    _check_expected_revision(asset, payload.expected_routing_revision)
    if payload.mode == "normal" and asset.emergency_override_version_id:
        raise PromptConflictError("emergency override is active; clear it or use an emergency rollback")
    if payload.target_version:
        target = _require_version(db, asset, payload.target_version)
    else:
        target = _default_rollback_target(db, asset)
        if target is None:
            raise PromptValidationError("no previous stable version is available for rollback")
    if target.id == asset.active_version_id:
        raise PromptValidationError("target version is already the active stable version")

    now = utcnow()
    target_release = db.scalar(
        select(PromptRelease)
        .where(
            PromptRelease.asset_id == asset.id,
            PromptRelease.to_active_version_id == target.id,
            PromptRelease.action.in_(_STABLE_ACTIONS),
        )
        .order_by(PromptRelease.created_at.desc(), PromptRelease.id.desc())
    )
    old_experiment_id = asset.current_experiment_id
    closed = 0
    if old_experiment_id:
        closed += _close_bindings(
            db, asset.id, scope="user", experiment_id=old_experiment_id, reason="experiment_ended", now=now
        )
    asset_updates: dict[str, Any] = {
        "active_version_id": target.id,
        "canary_version_id": None,
        "canary_percent": 0,
        "current_experiment_id": None,
    }
    if payload.mode == "emergency":
        affected = _close_bindings(db, asset.id, reason="emergency_rollback", now=now, except_version_id=target.id)
        closed += affected
        asset_updates["emergency_override_version_id"] = target.id
        action = "emergency_rollback"
        affects_existing = True
    else:
        action = "rollback"
        affects_existing = False
    release_fields = {
        "experiment_id": old_experiment_id,
        "rollback_target_release_id": target_release.id if target_release else None,
        "from_active_version_id": asset.active_version_id,
        "to_active_version_id": target.id,
        "canary_version_id": None,
        "canary_percent": 0,
        "routing_key": asset.routing_key,
        "emergency_override_version_id": target.id if payload.mode == "emergency" else None,
        **_gate_fields(payload),
    }
    release = _commit_release(
        db,
        asset,
        expected_revision=payload.expected_routing_revision,
        action=action,
        asset_updates=asset_updates,
        release_fields=release_fields,
        now=now,
    )
    return release, {"affects_existing_sessions": affects_existing, "closed_bindings": closed}


def clear_override_prompt(
    db: Session,
    asset_id: str,
    payload: PromptClearOverrideIn,
    *,
    workspace_id: str = "ws_default",
) -> tuple[PromptRelease, dict[str, Any]]:
    asset = _get_asset(db, asset_id, workspace_id)
    _check_expected_revision(asset, payload.expected_routing_revision)
    if not asset.emergency_override_version_id:
        raise PromptValidationError("no emergency override is active")
    now = utcnow()
    release_fields = {
        "experiment_id": None,
        "from_active_version_id": asset.active_version_id,
        "to_active_version_id": asset.active_version_id,
        "canary_version_id": None,
        "canary_percent": 0,
        "routing_key": asset.routing_key,
        "emergency_override_version_id": None,
        **_gate_fields(payload),
    }
    release = _commit_release(
        db,
        asset,
        expected_revision=payload.expected_routing_revision,
        action="clear_override",
        asset_updates={"emergency_override_version_id": None},
        release_fields=release_fields,
        now=now,
    )
    return release, {"affects_existing_sessions": False, "closed_bindings": 0}


def close_session_bindings(
    db: Session,
    asset_id: str,
    session_id: str,
    *,
    reason: str = "session_end",
    workspace_id: str | None = None,
) -> int:
    asset = _get_asset(db, asset_id, workspace_id)
    key = _binding_key(asset.workspace_id, session_id.strip())
    now = utcnow()
    result = db.execute(
        update(PromptSessionBinding)
        .where(
            PromptSessionBinding.asset_id == asset.id,
            PromptSessionBinding.binding_scope == "session",
            PromptSessionBinding.binding_key == key,
            PromptSessionBinding.ended_at.is_(None),
        )
        .values(ended_at=now, end_reason=reason)
    )
    db.commit()
    return int(result.rowcount or 0)


def render_prompt_template(content: str, variables: dict[str, Any]) -> str:
    missing = sorted({name for name in _VARIABLE_RE.findall(content or "") if variables.get(name) is None})
    if missing:
        raise PromptTemplateError(f"missing template variable(s): {', '.join(missing)}")

    def replace(match: re.Match[str]) -> str:
        value = variables[match.group(1)]
        if isinstance(value, (dict, list)):
            return json.dumps(value, ensure_ascii=False)
        return str(value)

    return _VARIABLE_RE.sub(replace, content or "")


_SKILL_VERSION_CLAUSE_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)\s*[=@]\s*([A-Za-z0-9][A-Za-z0-9._-]*)$")


def parse_skill_headers(values: list[str]) -> list[str]:
    refs: list[str] = []
    for raw in values or []:
        for part in str(raw).split(","):
            name = part.strip()
            if not name:
                continue
            match = _SKILL_VERSION_CLAUSE_RE.match(name)
            if match:
                name = match.group(1)
            if name not in refs:
                refs.append(name)
    return refs


def parse_skill_version_headers(values: list[str]) -> dict[str, str]:
    """Parse ``name=v1,other=v2`` style version clauses (also accepts ``name@v1``)."""
    versions: dict[str, str] = {}
    for raw in values or []:
        for part in str(raw).split(","):
            text = part.strip()
            if not text:
                continue
            match = _SKILL_VERSION_CLAUSE_RE.match(text)
            if not match:
                raise PromptValidationError(f"invalid skill version clause '{text}'; expected name=version")
            name, version = match.groups()
            existing = versions.get(name)
            if existing is not None and existing != version:
                raise PromptValidationError(f"conflicting skill versions for '{name}': {existing} vs {version}")
            versions[name] = version
    return versions


def parse_skill_inline_versions(values: list[str]) -> dict[str, str]:
    """Extract inline ``name@v1`` / ``name=v1`` clauses from X-ModelGuard-Skill values."""
    versions: dict[str, str] = {}
    for raw in values or []:
        for part in str(raw).split(","):
            text = part.strip()
            if not text:
                continue
            match = _SKILL_VERSION_CLAUSE_RE.match(text)
            if not match:
                continue
            name, version = match.groups()
            existing = versions.get(name)
            if existing is not None and existing != version:
                raise PromptValidationError(f"conflicting skill versions for '{name}': {existing} vs {version}")
            versions[name] = version
    return versions


def _usage_row(asset: PromptAsset, resolution: dict[str, Any], usage_kind: str, tokens: int) -> dict[str, Any]:
    return {
        "workspace_id": asset.workspace_id,
        "asset_id": asset.id,
        "version_id": resolution["version"].id,
        "usage_kind": usage_kind,
        "release_id": resolution.get("release_id"),
        "experiment_id": resolution.get("experiment_id"),
        "variant": resolution["variant"],
        "token_overhead": tokens,
    }


def plan_gateway_injection(
    db: Session,
    settings: Settings,
    *,
    workspace_id: str,
    prompt_ref: str | None = None,
    prompt_version: str | None = None,
    skill_refs: list[str] | None = None,
    skill_versions: dict[str, str] | None = None,
    session_id: str | None = None,
    user_id: str | None = None,
    variables: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve requested prompt/skill assets and build the system messages to inject.

    ``prompt_version`` and ``skill_versions`` pin exact versions (variant ``pinned``) for this
    request only; they take precedence over stable/canary/session bindings (an active emergency
    override still wins). A pin naming a version that does not belong to the asset, or a skill
    version clause for a skill not requested in the same call, is rejected with a validation error.
    """
    variables = variables or {}
    prompt_info: dict[str, Any] | None = None
    skills: list[dict[str, Any]] = []
    system_messages: list[str] = []
    usage_rows: list[dict[str, Any]] = []
    response_headers: dict[str, str] = {}
    trace_fields: dict[str, Any] = {}
    pins = {str(key).strip(): str(value).strip() for key, value in (skill_versions or {}).items() if str(key).strip()}
    if prompt_version and not prompt_ref:
        raise PromptValidationError("X-ModelGuard-Prompt-Version requires X-ModelGuard-Prompt")

    if prompt_ref:
        asset = find_asset_by_ref(db, workspace_id, prompt_ref)
        if asset.asset_type != "prompt":
            raise PromptValidationError(f"asset is not a prompt: {prompt_ref}")
        resolution = resolve_prompt(
            db,
            settings,
            asset.id,
            session_id=session_id,
            user_id=user_id,
            pinned_version_id=prompt_version or None,
        )
        rendered = render_prompt_template(resolution["version"].content or "", variables)
        tokens = estimate_tokens(rendered)
        prompt_info = {"asset": asset, "resolution": resolution, "rendered": rendered, "tokens": tokens}
        system_messages.append(rendered)
        response_headers["X-ModelGuard-Prompt-Version"] = resolution["version"].version
        response_headers["X-ModelGuard-Prompt-Variant"] = resolution["variant"]
        trace_fields.update(
            {
                "prompt_asset_id": asset.id,
                "prompt_name": asset.name,
                "prompt_version_id": resolution["version"].id,
                "prompt_version": resolution["version"].version,
                "prompt_variant": resolution["variant"],
            }
        )
        usage_rows.append(_usage_row(asset, resolution, "injected", tokens))

    matched_pins: set[str] = set()
    for ref in skill_refs or []:
        asset = find_asset_by_ref(db, workspace_id, ref)
        if asset.asset_type != "skill":
            raise PromptValidationError(f"asset is not a skill: {ref}")
        pinned = next(
            (pins[key] for key in (asset.name, ref, asset.id) if key in pins),
            None,
        )
        if pinned:
            matched_pins.update(key for key in (asset.name, ref, asset.id) if key in pins)
        resolution = resolve_prompt(
            db,
            settings,
            asset.id,
            session_id=session_id,
            user_id=user_id,
            pinned_version_id=pinned,
        )
        content = resolution["version"].content or ""
        tokens = estimate_tokens(content)
        skills.append({"asset": asset, "resolution": resolution, "content": content, "tokens": tokens})
        system_messages.append(content)
        usage_rows.append(_usage_row(asset, resolution, "injected", tokens))

    unknown_pins = sorted(set(pins) - matched_pins)
    if unknown_pins:
        raise PromptValidationError(
            f"X-ModelGuard-Skill-Version references skills that are not requested: {', '.join(unknown_pins)}"
        )

    if skills:
        trace_fields["skills_loaded"] = [entry["asset"].name for entry in skills]
        trace_fields["skill_versions"] = [
            {
                "asset": entry["asset"].name,
                "version": entry["resolution"]["version"].version,
                "version_id": entry["resolution"]["version"].id,
                "variant": entry["resolution"]["variant"],
            }
            for entry in skills
        ]
        trace_fields["skill_token_overhead"] = sum(entry["tokens"] for entry in skills)

    return {
        "prompt": prompt_info,
        "skills": skills,
        "system_messages": system_messages,
        "response_headers": response_headers,
        "trace_fields": trace_fields,
        "usage_rows": usage_rows,
    }


def apply_injection_to_payload(payload: dict[str, Any], plan: dict[str, Any], settings: Settings) -> dict[str, Any]:
    """Insert managed system messages ahead of caller messages, skipping exact duplicates."""
    messages = list(payload.get("messages") or [])
    seen: set[Any] = {
        item.get("content")
        for item in messages
        if isinstance(item, dict) and item.get("role") == "system" and isinstance(item.get("content"), str)
    }
    additions: list[dict[str, Any]] = []
    for content in plan.get("system_messages") or []:
        if content in seen:
            continue
        seen.add(content)
        additions.append({"role": "system", "content": content})
    if not additions:
        return payload
    if settings.prompt_system_merge == "replace":
        kept = [item for item in messages if not (isinstance(item, dict) and item.get("role") == "system")]
    else:
        kept = messages
    new_payload = dict(payload)
    new_payload["messages"] = additions + kept
    return new_payload


def record_injection_usage(
    db: Session,
    plan: dict[str, Any],
    *,
    trace_id: str,
    session_id: str | None,
) -> list[AssetUsage]:
    rows: list[AssetUsage] = []
    for item in plan.get("usage_rows") or []:
        usage, _ = record_asset_usage(
            db,
            workspace_id=item["workspace_id"],
            asset_id=item["asset_id"],
            version_id=item["version_id"],
            source_event_type="trace",
            source_event_id=trace_id,
            usage_kind=item["usage_kind"],
            evidence_source="gateway",
            release_id=item.get("release_id"),
            experiment_id=item.get("experiment_id"),
            variant=item.get("variant"),
            trace_id=trace_id,
            session_id=session_id,
            token_overhead=int(item.get("token_overhead") or 0),
        )
        rows.append(usage)
    return rows
