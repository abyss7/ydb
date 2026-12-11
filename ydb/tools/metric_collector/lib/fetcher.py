"""HTTP(S) client for fetching YDB monlib JSON counters."""

from __future__ import annotations

import json
import ssl
import time
from dataclasses import dataclass
from typing import Any, Mapping, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import HTTPSHandler, ProxyHandler, Request, build_opener

from ydb.tools.metric_collector.lib.spec import MetricSpec, TargetSpec


class FetchError(RuntimeError):
    """Failed to fetch or parse monitoring counters from a YDB node."""


@dataclass(frozen=True)
class SensorSample:
    kind: str
    labels: dict[str, str]
    value: int | float | None = None
    hist: dict[str, Any] | None = None
    summary: dict[str, Any] | None = None
    log_hist: dict[str, Any] | None = None

    def identity(self) -> tuple[tuple[str, str], ...]:
        return tuple(sorted(self.labels.items()))


@dataclass(frozen=True)
class TargetSnapshot:
    target: TargetSpec
    timestamp_unix: float
    timestamp_monotonic: float
    sensors: list[SensorSample]
    failed: bool = False


def required_counter_groups(metrics: Sequence[MetricSpec]) -> list[str] | None:
    """Return deduplicated list of `counters` subgroups to query, or None for full dump."""
    if not metrics:
        return None
    groups: list[str] = []
    seen: set[str] = set()
    for spec in metrics:
        group = spec.exact_counters_group()
        if group is None:
            return None
        if group not in seen:
            seen.add(group)
            groups.append(group)
    return groups


def build_counters_url(base_url: str, group: str | None = None, *, private: bool = False) -> str:
    base = base_url.rstrip("/")
    if group is not None:
        encoded = quote(group, safe="")
        path = f"/counters/counters={encoded}/json"
    else:
        path = "/counters/json"
    if private:
        path += "?@private=1"
    return base + path


def parse_monlib_json(payload: bytes | str, *, injected_group: str | None = None) -> list[SensorSample]:
    if not payload or not payload.strip():
        return []
    try:
        data = json.loads(payload)
    except ValueError as exc:
        raise FetchError(f"Invalid JSON in monitoring response: {exc}") from exc

    if not isinstance(data, Mapping):
        raise FetchError("Monitoring response root must be a JSON object")

    raw_sensors = data.get("sensors")
    if raw_sensors is None:
        raw_sensors = data.get("metrics")
    if not isinstance(raw_sensors, list):
        raise FetchError("Monitoring response has no 'sensors' list")

    result: list[SensorSample] = []
    for item in raw_sensors:
        if not isinstance(item, Mapping):
            continue
        raw_labels = item.get("labels")
        if not isinstance(raw_labels, Mapping):
            continue
        labels = {str(k): str(v) for k, v in raw_labels.items()}
        if injected_group is not None:
            # TDynamicCountersPage::Output traverses into the subgroup and calls
            # Accept({}, {}, *encoder), which omits the subgroup's own label.
            labels.setdefault("counters", injected_group)

        kind = str(item.get("kind") or _infer_kind(item)).upper()
        value = item.get("value")
        if isinstance(value, bool):
            value = None
        elif isinstance(value, str):
            try:
                value = float(value)
            except ValueError:
                value = None

        hist = item.get("hist") if isinstance(item.get("hist"), dict) else None
        summary = item.get("summary") if isinstance(item.get("summary"), dict) else None
        log_hist = item.get("log_hist") if isinstance(item.get("log_hist"), dict) else None

        result.append(
            SensorSample(
                kind=kind,
                labels=labels,
                value=value,
                hist=hist,
                summary=summary,
                log_hist=log_hist,
            )
        )
    return result


def _infer_kind(item: Mapping[str, Any]) -> str:
    if "hist" in item:
        return "HIST"
    if "summary" in item:
        return "DSUMMARY"
    if "log_hist" in item:
        return "LOGHIST"
    return "GAUGE"


class CountersFetcher:
    """Stateless HTTP(S) client for YDB monitoring endpoints."""

    def __init__(
        self,
        *,
        timeout: float = 5.0,
        headers: Mapping[str, str] | None = None,
        insecure: bool = False,
        ca_file: str | None = None,
    ) -> None:
        self.timeout = timeout
        self.headers = dict(headers or {})
        handlers: list[Any] = [ProxyHandler({})]
        if insecure or ca_file:
            ctx = ssl.create_default_context(cafile=ca_file)
            if insecure:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            handlers.append(HTTPSHandler(context=ctx))
        self._opener = build_opener(*handlers)

    def fetch_url(self, url: str) -> bytes:
        req = Request(url, headers=self.headers)
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                status = getattr(resp, "status", 200)
                if status == 204:
                    return b""
                return resp.read()
        except HTTPError as exc:
            code, reason = exc.code, exc.reason
            exc.close()
            if code == 204:
                return b""
            raise FetchError(f"HTTP {code} from {url}: {reason}") from None
        except (URLError, TimeoutError, OSError) as exc:
            raise FetchError(f"Request to {url} failed: {exc}") from exc

    def fetch_target(
        self,
        target: TargetSpec,
        *,
        groups: Sequence[str] | None = None,
        private: bool = False,
    ) -> TargetSnapshot:
        sensors: list[SensorSample] = []
        if groups is None:
            url = build_counters_url(target.url, None, private=private)
            payload = self.fetch_url(url)
            sensors.extend(parse_monlib_json(payload))
        else:
            for group in groups:
                url = build_counters_url(target.url, group, private=private)
                payload = self.fetch_url(url)
                sensors.extend(parse_monlib_json(payload, injected_group=group))
        now_unix = time.time()
        now_mono = time.monotonic()
        return TargetSnapshot(
            target=target,
            timestamp_unix=now_unix,
            timestamp_monotonic=now_mono,
            sensors=sensors,
        )
