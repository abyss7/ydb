"""Metric specifications, label matchers, target definitions, and JSON config loading."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

VALID_MODES = ("auto", "raw", "rate", "delta")
VALID_AGGREGATIONS = ("sum", "avg", "min", "max")
VALID_FORMATS = ("csv", "tsv")
VALID_LAYOUTS = ("wide", "long")
VALID_SUMMARY_FIELDS = ("sum", "min", "max", "last", "count")

_ALIAS_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
_MATCHER_RE = re.compile(r"^([^=!~]+)(=~|!~|!=|=)(.*)$")
_QUANTILE_TAG_RE = re.compile(r"^p(\d+(?:\.\d+)?)$")
_INLINE_OP_RE = re.compile(
    r"^(raw|rate|delta|auto|count|sum|avg|min|max|last|p\d+(?:\.\d+)?)$"
)


class ConfigError(ValueError):
    """Invalid CLI option, metric selector, or JSON configuration."""


@dataclass(frozen=True)
class TargetSpec:
    name: str
    url: str

    def normalized_base_url(self) -> str:
        return self.url.rstrip("/")


@dataclass(frozen=True)
class LabelMatcher:
    key: str
    op: str  # "=", "!=", "=~", "!~"
    value: str
    regex: re.Pattern[str] | None = field(default=None, compare=False, repr=False)

    def matches(self, labels: Mapping[str, str]) -> bool:
        actual = labels.get(self.key)
        if self.op == "=":
            return actual == self.value
        if self.op == "!=":
            return actual != self.value
        if self.op == "=~":
            return actual is not None and self.regex is not None and self.regex.fullmatch(actual) is not None
        if self.op == "!~":
            return actual is None or self.regex is None or self.regex.fullmatch(actual) is None
        raise ConfigError(f"Unsupported matcher operator: {self.op}")

    def format_selector(self) -> str:
        return f"{self.key}{self.op}{self.value}"


@dataclass(frozen=True)
class MetricSpec:
    name: str
    matchers: tuple[LabelMatcher, ...]
    mode: str = "auto"  # auto | raw | rate | delta
    scale: float = 1.0
    aggregate: str | None = None  # sum | avg | min | max | None
    quantiles: tuple[float, ...] = (0.5, 0.95, 0.99)
    include_count: bool = True
    summary_field: str | None = None
    explicit_name: bool = False

    def matches(self, labels: Mapping[str, str]) -> bool:
        return all(m.matches(labels) for m in self.matchers)

    def exact_counters_group(self) -> str | None:
        """Return exact top-level `counters` subgroup if uniquely constrained."""
        groups = [m.value for m in self.matchers if m.key == "counters" and m.op == "="]
        if len(groups) == 1 and groups[0]:
            return groups[0]
        return None


@dataclass
class CollectorConfig:
    targets: list[TargetSpec] = field(default_factory=list)
    metrics: list[MetricSpec] = field(default_factory=list)
    interval: float = 1.0
    duration: float | None = None
    count: int | None = None
    timeout: float = 5.0
    private: bool = False
    output: str = "-"
    fmt: str | None = None
    layout: str = "wide"
    rate_mode: str = "auto"
    quantiles: tuple[float, ...] = (0.5, 0.95, 0.99)
    include_count: bool = True
    headers: dict[str, str] = field(default_factory=dict)
    insecure: bool = False
    ca_file: str | None = None


def make_matcher(key: str, op: str, value: str) -> LabelMatcher:
    key = key.strip()
    if not key:
        raise ConfigError("Empty label key in metric matcher")
    if op not in ("=", "!=", "=~", "!~"):
        raise ConfigError(f"Unsupported matcher operator '{op}' for label '{key}'")
    compiled = None
    if op in ("=~", "!~"):
        try:
            compiled = re.compile(value)
        except re.error as exc:
            raise ConfigError(f"Invalid regex '{value}' for label '{key}': {exc}") from exc
    return LabelMatcher(key=key, op=op, value=value, regex=compiled)


def parse_target_spec(raw: str, index: int = 0) -> TargetSpec:
    text = raw.strip()
    if not text:
        raise ConfigError("Empty target URL")
    if "=" in text and not text.startswith(("http://", "https://")):
        name, url = text.split("=", 1)
        name = name.strip()
        url = url.strip()
        if not name or not url:
            raise ConfigError(f"Invalid target specification: {raw!r}")
    else:
        url = text
        name = _default_target_name(url, index)
    if not url.startswith(("http://", "https://")):
        url = "http://" + url
    return TargetSpec(name=name, url=url.rstrip("/"))


def _default_target_name(url: str, index: int) -> str:
    stripped = re.sub(r"^https?://", "", url).split("/", 1)[0]
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", stripped).strip("_")
    return cleaned or f"target_{index}"


def parse_quantiles(raw: str | Sequence[float]) -> tuple[float, ...]:
    if isinstance(raw, str):
        items = [part.strip() for part in raw.split(",") if part.strip()]
        values = []
        for item in items:
            m = _QUANTILE_TAG_RE.match(item)
            if m:
                q = float(m.group(1)) / 100.0
            else:
                try:
                    q = float(item)
                except ValueError as exc:
                    raise ConfigError(f"Invalid quantile value: {item!r}") from exc
            values.append(q)
    else:
        values = [float(item) for item in raw]
    result = []
    for q in values:
        if not (0.0 <= q <= 1.0):
            raise ConfigError(f"Quantile must be in [0, 1], got {q}")
        result.append(q)
    return tuple(result)


def format_quantile_label(q: float) -> str:
    pct = q * 100.0
    if abs(pct - round(pct)) < 1e-9:
        return f"p{int(round(pct))}"
    return f"p{pct:g}"


def _auto_metric_name(matchers: Sequence[LabelMatcher]) -> str:
    exact = {m.key: m.value for m in matchers if m.op == "="}
    parts: list[str] = []
    if "counters" in exact:
        parts.append(exact["counters"])
    for key in sorted(exact):
        if key in ("counters", "sensor", "name"):
            continue
        parts.append(exact[key])
    for primary in ("sensor", "name"):
        if primary in exact:
            parts.append(exact[primary])
    if parts:
        return ".".join(parts)
    return ",".join(m.format_selector() for m in matchers)


def _split_matchers(selector: str) -> list[str]:
    """Split comma-separated label matchers, supporting backslash escapes."""
    parts: list[str] = []
    current: list[str] = []
    escaped = False
    for ch in selector:
        if escaped:
            current.append(ch)
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == ",":
            token = "".join(current).strip()
            if token:
                parts.append(token)
            current = []
        else:
            current.append(ch)
    if escaped:
        current.append("\\")
    token = "".join(current).strip()
    if token:
        parts.append(token)
    return parts


def parse_matcher_expr(expr: str) -> LabelMatcher:
    m = _MATCHER_RE.match(expr.strip())
    if not m:
        raise ConfigError(
            f"Invalid label matcher {expr!r}; expected key=value, key!=value, key=~regex, or key!~regex"
        )
    key, op, value = m.group(1), m.group(2), m.group(3)
    return make_matcher(key, op, value)


def parse_metric_spec(
    raw: str,
    *,
    default_mode: str = "auto",
    default_quantiles: tuple[float, ...] = (0.5, 0.95, 0.99),
    default_include_count: bool = True,
) -> MetricSpec:
    """Parse a CLI metric selector string.

    Syntax:
        [alias:]key1=val1,key2=val2[,...][@op1[@op2...]]

    Supported trailing @ops:
        @auto, @raw, @rate, @delta       - value mode
        @sum, @avg, @min, @max           - aggregation across multiple matching sensors
        @p50, @p95, @p99, ...            - histogram quantile(s)
        @count, @last                    - histogram count or summary field
    """
    text = raw.strip()
    if not text:
        raise ConfigError("Empty metric specification")

    alias: str | None = None
    explicit_name = False
    colon_idx = text.find(":")
    if colon_idx > 0:
        prefix = text[:colon_idx].strip()
        rest = text[colon_idx + 1 :].strip()
        if _ALIAS_RE.match(prefix) and "=" in rest:
            alias = prefix
            text = rest
            explicit_name = True

    mode = default_mode
    aggregate: str | None = None
    inline_quantiles: list[float] = []
    include_count = default_include_count
    count_explicit = False
    summary_field: str | None = None

    # Peel trailing @<op> tags only when they match known operators.
    ops: list[str] = []
    while "@" in text:
        head, tail = text.rsplit("@", 1)
        if _INLINE_OP_RE.match(tail):
            ops.append(tail)
            text = head
        else:
            break
    ops.reverse()

    for op in ops:
        if op in VALID_MODES:
            mode = op
        elif op in VALID_AGGREGATIONS:
            aggregate = op
        elif op == "count":
            count_explicit = True
            include_count = True
            summary_field = "count"
        elif op == "last":
            summary_field = "last"
        else:
            qm = _QUANTILE_TAG_RE.match(op)
            if qm:
                q = float(qm.group(1)) / 100.0
                if not (0.0 <= q <= 1.0):
                    raise ConfigError(f"Quantile out of range in {raw!r}: @{op}")
                inline_quantiles.append(q)

    raw_matchers = _split_matchers(text)
    if not raw_matchers:
        raise ConfigError(f"Metric specification has no label matchers: {raw!r}")
    matchers = tuple(parse_matcher_expr(token) for token in raw_matchers)

    if inline_quantiles:
        quantiles = tuple(inline_quantiles)
        if not count_explicit:
            include_count = False
    elif count_explicit:
        quantiles = ()
        include_count = True
    else:
        quantiles = default_quantiles

    name = alias if alias is not None else _auto_metric_name(matchers)
    return MetricSpec(
        name=name,
        matchers=matchers,
        mode=mode,
        scale=1.0,
        aggregate=aggregate,
        quantiles=quantiles,
        include_count=include_count,
        summary_field=summary_field,
        explicit_name=explicit_name,
    )


def _parse_metric_dict(
    entry: Mapping[str, Any],
    *,
    default_mode: str,
    default_quantiles: tuple[float, ...],
    default_include_count: bool,
) -> MetricSpec:
    if not isinstance(entry, Mapping):
        raise ConfigError("Each metric in config must be a JSON object")

    matchers: list[LabelMatcher] = []
    if "selector" in entry:
        base = parse_metric_spec(
            str(entry["selector"]),
            default_mode=default_mode,
            default_quantiles=default_quantiles,
            default_include_count=default_include_count,
        )
        matchers.extend(base.matchers)
    else:
        base = None

    if "labels" in entry:
        labels_obj = entry["labels"]
        if not isinstance(labels_obj, Mapping):
            raise ConfigError("metric.labels must be a JSON object")
        for key, val in labels_obj.items():
            if isinstance(val, Mapping):
                if len(val) != 1:
                    raise ConfigError(f"metric.labels[{key!r}] object must have one operator key")
                op, target_val = next(iter(val.items()))
                matchers.append(make_matcher(str(key), str(op), str(target_val)))
            else:
                matchers.append(make_matcher(str(key), "=", str(val)))

    if "matchers" in entry:
        matchers_list = entry["matchers"]
        if not isinstance(matchers_list, list):
            raise ConfigError("metric.matchers must be a list of strings")
        for expr in matchers_list:
            matchers.append(parse_matcher_expr(str(expr)))

    if not matchers:
        raise ConfigError("Metric entry in config must define 'labels', 'matchers', or 'selector'")

    mode = str(entry.get("mode", base.mode if base else default_mode))
    if mode not in VALID_MODES:
        raise ConfigError(f"Unsupported metric mode {mode!r}; expected one of {VALID_MODES}")

    scale = float(entry.get("scale", 1.0))

    aggregate = entry.get("aggregate", base.aggregate if base else None)
    if aggregate is not None:
        aggregate = str(aggregate)
        if aggregate not in VALID_AGGREGATIONS:
            raise ConfigError(
                f"Unsupported aggregate {aggregate!r}; expected one of {VALID_AGGREGATIONS}"
            )

    if "quantiles" in entry:
        quantiles = parse_quantiles(entry["quantiles"])
    elif base is not None:
        quantiles = base.quantiles
    else:
        quantiles = default_quantiles

    include_count = bool(
        entry.get("include_count", base.include_count if base else default_include_count)
    )
    summary_field = entry.get("summary_field", base.summary_field if base else None)
    if summary_field is not None:
        summary_field = str(summary_field)
        if summary_field not in VALID_SUMMARY_FIELDS:
            raise ConfigError(
                f"Unsupported summary_field {summary_field!r}; expected one of {VALID_SUMMARY_FIELDS}"
            )

    explicit_name = "name" in entry or (base.explicit_name if base else False)
    if "name" in entry:
        name = str(entry["name"]).strip()
        if not name:
            raise ConfigError("metric.name must not be empty")
    elif base is not None and base.explicit_name:
        name = base.name
    else:
        name = _auto_metric_name(matchers)

    return MetricSpec(
        name=name,
        matchers=tuple(matchers),
        mode=mode,
        scale=scale,
        aggregate=aggregate,
        quantiles=quantiles,
        include_count=include_count,
        summary_field=summary_field,
        explicit_name=explicit_name,
    )


def load_json_config(path: str | Path) -> CollectorConfig:
    config_path = Path(path)
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"Cannot read config file {config_path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Invalid JSON in config file {config_path}: {exc}") from exc

    if not isinstance(raw, Mapping):
        raise ConfigError("Config file root must be a JSON object")

    cfg = CollectorConfig()

    if "rate_mode" in raw:
        cfg.rate_mode = str(raw["rate_mode"])
        if cfg.rate_mode not in VALID_MODES:
            raise ConfigError(f"Unsupported rate_mode {cfg.rate_mode!r}")

    if "quantiles" in raw:
        cfg.quantiles = parse_quantiles(raw["quantiles"])
    if "include_count" in raw:
        cfg.include_count = bool(raw["include_count"])

    if "interval" in raw:
        cfg.interval = float(raw["interval"])
    if "duration" in raw and raw["duration"] is not None:
        cfg.duration = float(raw["duration"])
    if "count" in raw and raw["count"] is not None:
        cfg.count = int(raw["count"])
    if "timeout" in raw:
        cfg.timeout = float(raw["timeout"])
    if "private" in raw:
        cfg.private = bool(raw["private"])
    if "output" in raw and raw["output"] is not None:
        cfg.output = str(raw["output"])
    if "format" in raw and raw["format"] is not None:
        cfg.fmt = str(raw["format"]).lower()
        if cfg.fmt not in VALID_FORMATS:
            raise ConfigError(f"Unsupported format {cfg.fmt!r}")
    if "layout" in raw and raw["layout"] is not None:
        cfg.layout = str(raw["layout"]).lower()
        if cfg.layout not in VALID_LAYOUTS:
            raise ConfigError(f"Unsupported layout {cfg.layout!r}")
    if "insecure" in raw:
        cfg.insecure = bool(raw["insecure"])
    if "ca_file" in raw and raw["ca_file"] is not None:
        cfg.ca_file = str(raw["ca_file"])
    if "headers" in raw:
        headers_obj = raw["headers"]
        if not isinstance(headers_obj, Mapping):
            raise ConfigError("config.headers must be a JSON object")
        cfg.headers = {str(k): str(v) for k, v in headers_obj.items()}

    if "targets" in raw:
        targets_raw = raw["targets"]
        if not isinstance(targets_raw, list):
            raise ConfigError("config.targets must be a list")
        for idx, item in enumerate(targets_raw):
            if isinstance(item, str):
                cfg.targets.append(parse_target_spec(item, idx))
            elif isinstance(item, Mapping):
                url = str(item.get("url", "")).strip()
                if not url:
                    raise ConfigError("Each target object must define a non-empty 'url'")
                if not url.startswith(("http://", "https://")):
                    url = "http://" + url
                name = str(item.get("name") or _default_target_name(url, idx)).strip()
                cfg.targets.append(TargetSpec(name=name, url=url.rstrip("/")))
            else:
                raise ConfigError("Each target must be a string or object")
    elif "url" in raw:
        cfg.targets.append(parse_target_spec(str(raw["url"]), 0))

    if "metrics" in raw:
        metrics_raw = raw["metrics"]
        if not isinstance(metrics_raw, list):
            raise ConfigError("config.metrics must be a list")
        for item in metrics_raw:
            if isinstance(item, str):
                cfg.metrics.append(
                    parse_metric_spec(
                        item,
                        default_mode=cfg.rate_mode,
                        default_quantiles=cfg.quantiles,
                        default_include_count=cfg.include_count,
                    )
                )
            else:
                cfg.metrics.append(
                    _parse_metric_dict(
                        item,
                        default_mode=cfg.rate_mode,
                        default_quantiles=cfg.quantiles,
                        default_include_count=cfg.include_count,
                    )
                )

    return cfg
