"""Inbound OTLP metric ingestion.

Accepts OTLP JSON and protobuf ``ExportMetricsServiceRequest`` payloads and stores
each data point (gauge, sum, histogram, exponential histogram, summary) with its
resource and attributes. Deduplication uses a content hash so collectors can retry
safely.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ..config import Settings
from ..ids import new_id
from ..models import OtlpMetricPoint, utcnow
from .otlp_ingest import (
    _SESSION_KEYS,
    _as_float,
    _as_int,
    _first,
    _json_attributes,
    _json_get,
    _proto_attributes,
)


@dataclass
class NormalizedMetricPoint:
    name: str
    description: str
    unit: str
    metric_type: str
    aggregation_temporality: int
    is_monotonic: bool
    attributes: dict[str, Any]
    resource: dict[str, Any]
    scope: str
    time_ns: int
    start_ns: int
    value: float | None = None
    count: int | None = None
    sum_value: float | None = None
    min_value: float | None = None
    max_value: float | None = None
    bucket_counts: list[int] | None = None
    explicit_bounds: list[float] | None = None
    extra_json: dict[str, Any] = field(default_factory=dict)
    trace_id: str = ""
    span_id: str = ""


@dataclass
class OtlpMetricsIngestResult:
    accepted_points: int = 0
    points_created: int = 0
    points_deduped: int = 0
    error_message: str = ""


_METRIC_TYPES = (
    (("gauge",), "gauge"),
    (("sum",), "sum"),
    (("histogram",), "histogram"),
    (("exponentialHistogram", "exponential_histogram"), "exponential_histogram"),
    (("summary",), "summary"),
)


def _point_base(
    raw: dict[str, Any],
    *,
    name: str,
    description: str,
    unit: str,
    metric_type: str,
    aggregation_temporality: int,
    is_monotonic: bool,
    resource: dict[str, Any],
    scope: str,
) -> NormalizedMetricPoint:
    return NormalizedMetricPoint(
        name=name[:200],
        description=description,
        unit=unit,
        metric_type=metric_type,
        aggregation_temporality=aggregation_temporality,
        is_monotonic=is_monotonic,
        attributes=_json_attributes(raw.get("attributes")),
        resource=resource,
        scope=scope,
        time_ns=_as_int(raw.get("timeUnixNano") or raw.get("time_unix_nano")),
        start_ns=_as_int(raw.get("startTimeUnixNano") or raw.get("start_time_unix_nano")),
        trace_id=str(raw.get("traceId") or raw.get("trace_id") or "").lower(),
        span_id=str(raw.get("spanId") or raw.get("span_id") or "").lower(),
    )


def _parse_json_point(
    raw: dict[str, Any],
    *,
    name: str,
    description: str,
    unit: str,
    metric_type: str,
    aggregation_temporality: int,
    is_monotonic: bool,
    resource: dict[str, Any],
    scope: str,
) -> NormalizedMetricPoint:
    point = _point_base(
        raw,
        name=name,
        description=description,
        unit=unit,
        metric_type=metric_type,
        aggregation_temporality=aggregation_temporality,
        is_monotonic=is_monotonic,
        resource=resource,
        scope=scope,
    )
    if metric_type in {"gauge", "sum"}:
        raw_value = _json_get(raw, "asDouble", "as_double")
        if raw_value is None:
            raw_value = _json_get(raw, "asInt", "as_int")
        point.value = _as_float(raw_value)
    elif metric_type == "histogram":
        point.count = _as_int(_json_get(raw, "count", "count"))
        point.sum_value = _as_float(_json_get(raw, "sum", "sum"))
        point.min_value = _as_float(_json_get(raw, "min", "min"))
        point.max_value = _as_float(_json_get(raw, "max", "max"))
        point.bucket_counts = [_as_int(item) for item in _json_get(raw, "bucketCounts", "bucket_counts") or []]
        point.explicit_bounds = [_as_float(item) for item in _json_get(raw, "explicitBounds", "explicit_bounds") or []]
    elif metric_type == "exponential_histogram":
        positive = _json_get(raw, "positive", "positive") or {}
        negative = _json_get(raw, "negative", "negative") or {}
        point.count = _as_int(raw.get("count"))
        point.sum_value = _as_float(raw.get("sum"))
        point.min_value = _as_float(raw.get("min"))
        point.max_value = _as_float(raw.get("max"))
        point.extra_json = {
            "scale": _as_int(raw.get("scale")),
            "zero_count": _as_int(_json_get(raw, "zeroCount", "zero_count")),
            "positive": {
                "offset": _as_int(positive.get("offset")),
                "bucket_counts": [
                    _as_int(item) for item in positive.get("bucketCounts") or positive.get("bucket_counts") or []
                ],
            },
            "negative": {
                "offset": _as_int(negative.get("offset")),
                "bucket_counts": [
                    _as_int(item) for item in negative.get("bucketCounts") or negative.get("bucket_counts") or []
                ],
            },
        }
    elif metric_type == "summary":
        point.count = _as_int(raw.get("count"))
        point.sum_value = _as_float(raw.get("sum"))
        point.extra_json = {
            "quantiles": [
                {
                    "quantile": _as_float(item.get("quantile")),
                    "value": _as_float(item.get("value")),
                }
                for item in _json_get(raw, "quantileValues", "quantile_values") or []
                if isinstance(item, dict)
            ]
        }
    return point


def parse_otlp_metrics_json(payload: Any) -> list[NormalizedMetricPoint]:
    if not isinstance(payload, dict):
        raise ValueError("OTLP JSON body must be an object")
    resource_metrics = _json_get(payload, "resourceMetrics", "resource_metrics")
    if resource_metrics is None:
        raise ValueError("OTLP JSON body is missing resourceMetrics")
    if not isinstance(resource_metrics, list):
        raise ValueError("resourceMetrics must be an array")
    points: list[NormalizedMetricPoint] = []
    for resource_metric in resource_metrics:
        if not isinstance(resource_metric, dict):
            continue
        resource = _json_attributes(
            (resource_metric.get("resource") or {}).get("attributes")
            if isinstance(resource_metric.get("resource"), dict)
            else []
        )
        for scope_metric in _json_get(resource_metric, "scopeMetrics", "scope_metrics") or []:
            if not isinstance(scope_metric, dict):
                continue
            scope_value = scope_metric.get("scope")
            scope = str(scope_value.get("name") or "") if isinstance(scope_value, dict) else ""
            for metric in scope_metric.get("metrics") or []:
                if not isinstance(metric, dict):
                    continue
                name = str(metric.get("name") or "metric")
                description = str(metric.get("description") or "")
                unit = str(metric.get("unit") or "")
                for raw_keys, metric_type in _METRIC_TYPES:
                    container = next(
                        (metric[key] for key in raw_keys if isinstance(metric.get(key), dict)),
                        None,
                    )
                    if container is None:
                        continue
                    data_points = _json_get(container, "dataPoints", "data_points") or []
                    aggregation_temporality = _as_int(
                        _json_get(container, "aggregationTemporality", "aggregation_temporality")
                    )
                    is_monotonic = bool(_json_get(container, "isMonotonic", "is_monotonic"))
                    for raw in data_points:
                        if not isinstance(raw, dict):
                            continue
                        points.append(
                            _parse_json_point(
                                raw,
                                name=name,
                                description=description,
                                unit=unit,
                                metric_type=metric_type,
                                aggregation_temporality=aggregation_temporality,
                                is_monotonic=is_monotonic,
                                resource=resource,
                                scope=scope,
                            )
                        )
                    break
    return points


def _proto_value(point: Any) -> float | None:
    kind = point.WhichOneof("value")
    if kind == "as_double":
        return float(point.as_double)
    if kind == "as_int":
        return float(point.as_int)
    return None


def parse_otlp_metrics_protobuf(body: bytes) -> list[NormalizedMetricPoint]:
    try:
        from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
    except ImportError as exc:  # pragma: no cover - dependency is pinned in requirements
        raise ValueError("OTLP protobuf support is not installed") from exc
    message = ExportMetricsServiceRequest()
    try:
        message.ParseFromString(body)
    except Exception as exc:
        raise ValueError(f"invalid OTLP protobuf payload: {exc}") from exc
    points: list[NormalizedMetricPoint] = []
    for resource_metric in message.resource_metrics:
        resource = _proto_attributes(resource_metric.resource.attributes)
        for scope_metric in resource_metric.scope_metrics:
            scope = scope_metric.scope.name
            for metric in scope_metric.metrics:
                containers = (
                    ("gauge", "gauge", 0, False, metric.gauge),
                    ("sum", "sum", int(metric.sum.aggregation_temporality), bool(metric.sum.is_monotonic), metric.sum),
                    (
                        "histogram",
                        "histogram",
                        int(metric.histogram.aggregation_temporality),
                        False,
                        metric.histogram,
                    ),
                    (
                        "exponential_histogram",
                        "exponential_histogram",
                        0,
                        False,
                        metric.exponential_histogram,
                    ),
                    ("summary", "summary", 0, False, metric.summary),
                )
                for _key, metric_type, temporality, monotonic, container in containers:
                    if not container.ListFields():
                        continue
                    for raw in container.data_points:
                        point = NormalizedMetricPoint(
                            name=(metric.name or "metric")[:200],
                            description=metric.description or "",
                            unit=metric.unit or "",
                            metric_type=metric_type,
                            aggregation_temporality=temporality,
                            is_monotonic=monotonic,
                            attributes=_proto_attributes(raw.attributes),
                            resource=resource,
                            scope=scope,
                            time_ns=int(raw.time_unix_nano),
                            start_ns=int(raw.start_time_unix_nano),
                            trace_id=getattr(raw, "trace_id", b"").hex(),
                            span_id=getattr(raw, "span_id", b"").hex(),
                        )
                        if metric_type in {"gauge", "sum"}:
                            point.value = _proto_value(raw)
                        elif metric_type == "histogram":
                            point.count = int(raw.count)
                            point.sum_value = float(raw.sum) if raw.HasField("sum") else None
                            point.min_value = float(raw.min) if raw.HasField("min") else None
                            point.max_value = float(raw.max) if raw.HasField("max") else None
                            point.bucket_counts = [int(item) for item in raw.bucket_counts]
                            point.explicit_bounds = [float(item) for item in raw.explicit_bounds]
                        elif metric_type == "exponential_histogram":
                            point.count = int(raw.count)
                            point.sum_value = float(raw.sum) if raw.HasField("sum") else None
                            point.min_value = float(raw.min) if raw.HasField("min") else None
                            point.max_value = float(raw.max) if raw.HasField("max") else None
                            point.extra_json = {
                                "scale": int(raw.scale),
                                "zero_count": int(raw.zero_count),
                                "positive": {
                                    "offset": int(raw.positive.offset),
                                    "bucket_counts": [int(item) for item in raw.positive.bucket_counts],
                                },
                                "negative": {
                                    "offset": int(raw.negative.offset),
                                    "bucket_counts": [int(item) for item in raw.negative.bucket_counts],
                                },
                            }
                        elif metric_type == "summary":
                            point.count = int(raw.count)
                            point.sum_value = float(raw.sum)
                            point.extra_json = {
                                "quantiles": [
                                    {"quantile": float(item.quantile), "value": float(item.value)}
                                    for item in raw.quantile_values
                                ]
                            }
                        points.append(point)
                    break
    return points


def _session_id(point: NormalizedMetricPoint) -> str | None:
    value = _first(point.attributes, _SESSION_KEYS) or _first(point.resource, _SESSION_KEYS)
    if value:
        return str(value)[:120]
    return None


def _source_key(point: NormalizedMetricPoint) -> str:
    material = json.dumps(
        {
            "name": point.name,
            "type": point.metric_type,
            "time": point.time_ns,
            "start": point.start_ns,
            "service": point.resource.get("service.name"),
            "attributes": point.attributes,
            "resource": point.resource,
            "value": point.value,
            "count": point.count,
            "sum": point.sum_value,
            "min": point.min_value,
            "max": point.max_value,
            "buckets": point.bucket_counts,
            "bounds": point.explicit_bounds,
            "extra": point.extra_json,
        },
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha1(material.encode("utf-8")).hexdigest()


def ingest_otlp_metrics(
    factory: sessionmaker[Session],
    settings: Settings,
    points: list[NormalizedMetricPoint],
    *,
    workspace_id: str = "ws_default",
) -> OtlpMetricsIngestResult:
    result = OtlpMetricsIngestResult(accepted_points=len(points))
    if not points:
        return result
    prepared: list[tuple[str, NormalizedMetricPoint]] = []
    for point in points:
        prepared.append((_source_key(point), point))
    keys = [key for key, _ in prepared]
    existing: set[str] = set()
    with factory() as db:
        for start in range(0, len(keys), 400):
            existing.update(
                db.scalars(
                    select(OtlpMetricPoint.source_key).where(OtlpMetricPoint.source_key.in_(keys[start : start + 400]))
                )
            )
        for key, point in prepared:
            if key in existing:
                result.points_deduped += 1
                continue
            existing.add(key)
            db.add(
                OtlpMetricPoint(
                    id=new_id("met"),
                    workspace_id=workspace_id,
                    name=point.name,
                    description=point.description,
                    unit=point.unit,
                    metric_type=point.metric_type,
                    aggregation_temporality=point.aggregation_temporality,
                    is_monotonic=point.is_monotonic,
                    value=point.value,
                    count=point.count,
                    sum_value=point.sum_value,
                    min_value=point.min_value,
                    max_value=point.max_value,
                    bucket_counts=point.bucket_counts,
                    explicit_bounds=point.explicit_bounds,
                    extra_json=point.extra_json,
                    attributes=point.attributes,
                    resource=point.resource,
                    scope=point.scope,
                    service_name=(
                        str(point.resource.get("service.name"))[:200] if point.resource.get("service.name") else None
                    ),
                    session_id=_session_id(point),
                    trace_id=point.trace_id or None,
                    span_id=point.span_id or None,
                    start_time_unix_nano=point.start_ns,
                    time_unix_nano=point.time_ns,
                    source_key=key,
                    created_at=utcnow(),
                )
            )
            result.points_created += 1
        db.commit()
    return result


def metric_point_public(row: OtlpMetricPoint) -> dict[str, Any]:
    return {
        "id": row.id,
        "name": row.name,
        "description": row.description,
        "unit": row.unit,
        "metric_type": row.metric_type,
        "aggregation_temporality": row.aggregation_temporality,
        "is_monotonic": row.is_monotonic,
        "value": row.value,
        "count": row.count,
        "sum": row.sum_value,
        "min": row.min_value,
        "max": row.max_value,
        "bucket_counts": row.bucket_counts,
        "explicit_bounds": row.explicit_bounds,
        "extra": row.extra_json,
        "attributes": row.attributes,
        "resource": row.resource,
        "scope": row.scope,
        "service_name": row.service_name,
        "session_id": row.session_id,
        "trace_id": row.trace_id,
        "span_id": row.span_id,
        "time_unix_nano": row.time_unix_nano,
        "start_time_unix_nano": row.start_time_unix_nano,
        "created_at": row.created_at.replace(tzinfo=None).isoformat() + "Z",
    }
