"""Metric matching, rate/delta calculation, histogram quantiles, and aggregation."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from ydb.tools.metric_collector.lib.fetcher import SensorSample, TargetSnapshot
from ydb.tools.metric_collector.lib.spec import MetricSpec, format_quantile_label


@dataclass(frozen=True)
class MetricPoint:
    target: str
    column: str
    labels: dict[str, str]
    kind: str
    value: int | float | None


def is_finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value)


def histogram_quantile(
    bounds: Sequence[float],
    buckets: Sequence[int | float],
    inf: int | float,
    q: float,
) -> float | None:
    """Compute linear-interpolated quantile from non-cumulative monlib histogram buckets."""
    if not bounds or len(bounds) != len(buckets):
        return None
    total = float(sum(buckets) + inf)
    if total <= 0.0 or not math.isfinite(total):
        return None
    if q <= 0.0:
        for idx, count in enumerate(buckets):
            if count > 0:
                return 0.0 if idx == 0 else float(bounds[idx - 1])
        return float(bounds[-1])
    if q >= 1.0:
        if inf > 0:
            return float(bounds[-1])
        for idx in range(len(buckets) - 1, -1, -1):
            if buckets[idx] > 0:
                return float(bounds[idx])
        return float(bounds[-1])

    rank = q * total
    prev_cum = 0.0
    prev_bound = 0.0
    for idx, (bound, count) in enumerate(zip(bounds, buckets)):
        cum = prev_cum + float(count)
        if cum >= rank and count > 0:
            fraction = (rank - prev_cum) / float(count)
            lower = 0.0 if idx == 0 and bound >= 0.0 else prev_bound
            return lower + (float(bound) - lower) * fraction
        prev_cum = cum
        prev_bound = float(bound)
    return float(bounds[-1])


def _apply_scale(value: int | float, scale: float) -> int | float:
    if scale == 1.0:
        return value
    return float(value) * scale


def _aggregate_values(values: Sequence[int | float], op: str) -> int | float | None:
    if not values:
        return None
    if op == "sum":
        return sum(values)
    if op == "avg":
        return sum(values) / float(len(values))
    if op == "min":
        return min(values)
    if op == "max":
        return max(values)
    return None


def _distinguishing_suffix(
    sensors: Sequence[SensorSample],
    sensor: SensorSample,
    spec: MetricSpec,
) -> str:
    """Build a short deterministic suffix using only labels that differ among matched sensors."""
    all_keys: set[str] = set()
    for item in sensors:
        all_keys.update(item.labels.keys())
    varying_keys = sorted(
        key for key in all_keys if len({item.labels.get(key) for item in sensors}) > 1
    )
    if not varying_keys:
        exact_keys = {m.key for m in spec.matchers if m.op == "="}
        varying_keys = sorted(k for k in sensor.labels if k not in exact_keys)
    parts = [f"{k}={sensor.labels.get(k, '')}" for k in varying_keys]
    return "[" + ",".join(parts) + "]" if parts else ""


def _with_target_prefix(column: str, target_name: str, multi_target: bool) -> str:
    if multi_target:
        return f"{target_name}.{column}"
    return column


class MetricEvaluator:
    """Stateful evaluator that turns raw monlib snapshots into flat metric points."""

    def __init__(self, specs: Sequence[MetricSpec]) -> None:
        self.specs = list(specs)
        self._scalar_state: dict[tuple[str, int, tuple[tuple[str, str], ...]], tuple[float, int | float]] = {}
        self._hist_state: dict[
            tuple[str, int, tuple[tuple[str, str], ...]],
            tuple[float, tuple[float, ...], tuple[int | float, ...], int | float],
        ] = {}

    def evaluate(self, snapshots: Sequence[TargetSnapshot]) -> list[MetricPoint]:
        multi_target = len(snapshots) > 1
        points: list[MetricPoint] = []
        for snapshot in snapshots:
            for spec_idx, spec in enumerate(self.specs):
                matched = [s for s in snapshot.sensors if spec.matches(s.labels)]
                matched.sort(key=lambda s: s.identity())
                points.extend(
                    self._evaluate_spec(
                        snapshot=snapshot,
                        spec_idx=spec_idx,
                        spec=spec,
                        matched=matched,
                        multi_target=multi_target,
                    )
                )
        return points

    def _evaluate_spec(
        self,
        *,
        snapshot: TargetSnapshot,
        spec_idx: int,
        spec: MetricSpec,
        matched: Sequence[SensorSample],
        multi_target: bool,
    ) -> list[MetricPoint]:
        target_name = snapshot.target.name
        if not matched:
            col = _with_target_prefix(spec.name, target_name, multi_target)
            return [
                MetricPoint(
                    target=target_name,
                    column=col,
                    labels={},
                    kind="UNKNOWN",
                    value=None,
                )
            ]

        if spec.aggregate is not None:
            return self._evaluate_aggregated(
                snapshot=snapshot,
                spec_idx=spec_idx,
                spec=spec,
                matched=matched,
                multi_target=multi_target,
            )

        points: list[MetricPoint] = []
        single = len(matched) == 1
        for sensor in matched:
            base_name = spec.name if single else spec.name + _distinguishing_suffix(matched, sensor, spec)
            points.extend(
                self._evaluate_single_sensor(
                    snapshot=snapshot,
                    spec_idx=spec_idx,
                    spec=spec,
                    sensor=sensor,
                    base_name=base_name,
                    multi_target=multi_target,
                )
            )
        return points

    def _evaluate_aggregated(
        self,
        *,
        snapshot: TargetSnapshot,
        spec_idx: int,
        spec: MetricSpec,
        matched: Sequence[SensorSample],
        multi_target: bool,
    ) -> list[MetricPoint]:
        target_name = snapshot.target.name
        assert spec.aggregate is not None

        if all(s.hist is not None for s in matched) and spec.aggregate == "sum":
            return self._evaluate_merged_histograms(
                snapshot=snapshot,
                spec_idx=spec_idx,
                spec=spec,
                matched=matched,
                multi_target=multi_target,
            )

        # Evaluate each sensor individually first (so counter resets are isolated),
        # then aggregate by relative sub-metric suffix (e.g. "", ".p95", ".count").
        grouped: dict[str, list[int | float]] = {}
        suffix_order: list[str] = []
        kind = matched[0].kind
        for sensor in matched:
            sub_points = self._evaluate_single_sensor(
                snapshot=snapshot,
                spec_idx=spec_idx,
                spec=spec,
                sensor=sensor,
                base_name="",
                multi_target=False,
            )
            for pt in sub_points:
                if pt.column not in grouped:
                    grouped[pt.column] = []
                    suffix_order.append(pt.column)
                if pt.value is not None:
                    grouped[pt.column].append(pt.value)

        result: list[MetricPoint] = []
        for suffix in suffix_order:
            col = _with_target_prefix(spec.name + suffix, target_name, multi_target)
            agg_val = _aggregate_values(grouped[suffix], spec.aggregate)
            result.append(
                MetricPoint(
                    target=target_name,
                    column=col,
                    labels={},
                    kind=kind,
                    value=agg_val,
                )
            )
        return result

    def _evaluate_merged_histograms(
        self,
        *,
        snapshot: TargetSnapshot,
        spec_idx: int,
        spec: MetricSpec,
        matched: Sequence[SensorSample],
        multi_target: bool,
    ) -> list[MetricPoint]:
        target_name = snapshot.target.name
        kind = matched[0].kind
        merged_bounds: list[float] | None = None
        merged_buckets: list[float] | None = None
        merged_inf = 0.0
        dt_sum = 0.0
        dt_count = 0
        any_valid = False

        for sensor in matched:
            active = self._extract_histogram_buckets(snapshot, spec_idx, spec, sensor)
            if active is None:
                continue
            bounds, buckets, inf, dt = active
            if merged_bounds is None:
                merged_bounds = list(bounds)
                merged_buckets = [float(b) for b in buckets]
                merged_inf = float(inf)
                any_valid = True
            elif list(bounds) == merged_bounds:
                assert merged_buckets is not None
                merged_buckets = [a + float(b) for a, b in zip(merged_buckets, buckets)]
                merged_inf += float(inf)
            if dt is not None:
                dt_sum += dt
                dt_count += 1

        effective_dt = (dt_sum / dt_count) if dt_count else None
        return self._emit_histogram_points(
            target_name=target_name,
            base_name=spec.name,
            labels={},
            kind=kind,
            spec=spec,
            multi_target=multi_target,
            active=(merged_bounds, merged_buckets, merged_inf, effective_dt)
            if any_valid and merged_bounds is not None and merged_buckets is not None
            else None,
        )

    def _evaluate_single_sensor(
        self,
        *,
        snapshot: TargetSnapshot,
        spec_idx: int,
        spec: MetricSpec,
        sensor: SensorSample,
        base_name: str,
        multi_target: bool,
    ) -> list[MetricPoint]:
        target_name = snapshot.target.name
        if sensor.hist is not None:
            active = self._extract_histogram_buckets(snapshot, spec_idx, spec, sensor)
            return self._emit_histogram_points(
                target_name=target_name,
                base_name=base_name,
                labels=sensor.labels,
                kind=sensor.kind,
                spec=spec,
                multi_target=multi_target,
                active=active,
            )

        if sensor.summary is not None:
            return self._evaluate_summary(
                target_name=target_name,
                base_name=base_name,
                spec=spec,
                sensor=sensor,
                multi_target=multi_target,
            )

        val = self._evaluate_scalar(snapshot, spec_idx, spec, sensor)
        col = _with_target_prefix(base_name, target_name, multi_target)
        return [
            MetricPoint(
                target=target_name,
                column=col,
                labels=sensor.labels,
                kind=sensor.kind,
                value=val,
            )
        ]

    def _evaluate_scalar(
        self,
        snapshot: TargetSnapshot,
        spec_idx: int,
        spec: MetricSpec,
        sensor: SensorSample,
    ) -> int | float | None:
        if not is_finite_number(sensor.value):
            return None
        assert sensor.value is not None
        value = sensor.value

        mode = spec.mode
        if mode == "auto":
            mode = "rate" if sensor.kind == "RATE" else "raw"

        if mode == "raw":
            return _apply_scale(value, spec.scale)

        state_key = (snapshot.target.name, spec_idx, sensor.identity())
        prev = self._scalar_state.get(state_key)
        self._scalar_state[state_key] = (snapshot.timestamp_monotonic, value)

        if prev is None:
            return None
        prev_ts, prev_val = prev
        dt = snapshot.timestamp_monotonic - prev_ts
        if dt <= 0.0 or value < prev_val:
            return None

        diff = value - prev_val
        if mode == "delta":
            return _apply_scale(diff, spec.scale)
        # mode == "rate"
        return (float(diff) / dt) * spec.scale

    def _extract_histogram_buckets(
        self,
        snapshot: TargetSnapshot,
        spec_idx: int,
        spec: MetricSpec,
        sensor: SensorSample,
    ) -> tuple[list[float], list[int | float], int | float, float | None] | None:
        hist = sensor.hist
        if not isinstance(hist, Mapping):
            return None
        raw_bounds = hist.get("bounds")
        raw_buckets = hist.get("buckets")
        if not isinstance(raw_bounds, list) or not isinstance(raw_buckets, list):
            return None
        if len(raw_bounds) != len(raw_buckets) or not raw_bounds:
            return None
        bounds = [float(b) for b in raw_bounds]
        buckets = [int(c) if isinstance(c, int) and not isinstance(c, bool) else float(c) for c in raw_buckets]
        raw_inf = hist.get("inf", 0)
        inf = int(raw_inf) if isinstance(raw_inf, int) and not isinstance(raw_inf, bool) else float(raw_inf)

        mode = spec.mode
        if mode == "auto":
            mode = "delta" if sensor.kind == "HIST_RATE" else "raw"

        if mode == "raw":
            return bounds, buckets, inf, None

        state_key = (snapshot.target.name, spec_idx, sensor.identity())
        prev = self._hist_state.get(state_key)
        self._hist_state[state_key] = (
            snapshot.timestamp_monotonic,
            tuple(bounds),
            tuple(buckets),
            inf,
        )

        if prev is None:
            return None
        prev_ts, prev_bounds, prev_buckets, prev_inf = prev
        dt = snapshot.timestamp_monotonic - prev_ts
        if dt <= 0.0 or len(prev_bounds) != len(bounds) or list(prev_bounds) != bounds:
            return None
        diff_buckets: list[int | float] = []
        for cur_c, prev_c in zip(buckets, prev_buckets):
            if cur_c < prev_c:
                return None
            diff_buckets.append(cur_c - prev_c)
        if inf < prev_inf:
            return None
        diff_inf = inf - prev_inf
        return bounds, diff_buckets, diff_inf, dt

    def _emit_histogram_points(
        self,
        *,
        target_name: str,
        base_name: str,
        labels: dict[str, str],
        kind: str,
        spec: MetricSpec,
        multi_target: bool,
        active: tuple[list[float], list[int | float], int | float, float | None] | None,
    ) -> list[MetricPoint]:
        points: list[MetricPoint] = []
        effective_mode = ("delta" if kind == "HIST_RATE" else "raw") if spec.mode == "auto" else spec.mode

        if spec.include_count:
            if active is None:
                count_val: int | float | None = None
            else:
                _, buckets, inf, dt = active
                total = sum(buckets) + inf
                if effective_mode == "rate" and dt is not None and dt > 0.0:
                    count_val = float(total) / dt
                else:
                    count_val = total
            col_name = f"{base_name}.count" if base_name else ".count"
            points.append(
                MetricPoint(
                    target=target_name,
                    column=_with_target_prefix(col_name, target_name, multi_target),
                    labels=labels,
                    kind=kind,
                    value=count_val,
                )
            )

        for q in spec.quantiles:
            q_label = format_quantile_label(q)
            if active is None:
                q_val: float | None = None
            else:
                bounds, buckets, inf, _ = active
                raw_q = histogram_quantile(bounds, buckets, inf, q)
                q_val = _apply_scale(raw_q, spec.scale) if raw_q is not None else None
            col_name = f"{base_name}.{q_label}" if base_name else f".{q_label}"
            points.append(
                MetricPoint(
                    target=target_name,
                    column=_with_target_prefix(col_name, target_name, multi_target),
                    labels=labels,
                    kind=kind,
                    value=q_val,
                )
            )
        return points

    def _evaluate_summary(
        self,
        *,
        target_name: str,
        base_name: str,
        spec: MetricSpec,
        sensor: SensorSample,
        multi_target: bool,
    ) -> list[MetricPoint]:
        summary = sensor.summary or {}
        if spec.summary_field is not None:
            raw = summary.get(spec.summary_field)
            if is_finite_number(raw):
                val = raw if spec.summary_field == "count" else _apply_scale(raw, spec.scale)
            else:
                val = None
            col = _with_target_prefix(base_name, target_name, multi_target)
            return [MetricPoint(target=target_name, column=col, labels=sensor.labels, kind=sensor.kind, value=val)]

        points: list[MetricPoint] = []
        for field in ("count", "min", "max", "last", "sum"):
            if field not in summary:
                continue
            raw = summary[field]
            if is_finite_number(raw):
                val = raw if field == "count" else _apply_scale(raw, spec.scale)
            else:
                val = None
            col_name = f"{base_name}.{field}" if base_name else f".{field}"
            points.append(
                MetricPoint(
                    target=target_name,
                    column=_with_target_prefix(col_name, target_name, multi_target),
                    labels=sensor.labels,
                    kind=sensor.kind,
                    value=val,
                )
            )
        return points
