# metric_collector

Lightweight Python 3 (stdlib-only) CLI tool for passively polling selected monitoring counters from one or more running `ydbd` nodes and streaming them into flat **CSV** or **TSV** files ready for plotting (pandas, matplotlib, gnuplot, Excel, Jupyter).

## Quick start

No build step is required — run directly with `python3`:

```bash
# 1. Discover exact counter labels on a running local ydbd
python3 ydb/tools/metric_collector/metric_collector.py list \
  --url http://localhost:8765 \
  --group utils \
  --grep Elapsed

# 2. Collect selected metrics for 30s at 0.5s interval into CSV
python3 ydb/tools/metric_collector/metric_collector.py collect \
  --url http://localhost:8765 \
  --interval 0.5 \
  --duration 30 \
  -m 'user_cpu:counters=utils,execpool=User,sensor=ElapsedMicrosec@rate' \
  -m 'rss_bytes:counters=utils,sensor=Process/AnonRssSize' \
  -o run.csv

# 3. Or run with a JSON config file until Ctrl+C
python3 ydb/tools/metric_collector/metric_collector.py collect \
  -c ydb/tools/metric_collector/examples/execpool_and_memory.json \
  -o run.csv
```

If the subcommand (`collect` / `list`) is omitted, `collect` is assumed.

## Metric selector syntax (`-m / --metric`)

```text
[alias:]key1=val1,key2=val2[,...][@op1[@op2...]]
```

- **Operators**: `=` (exact), `!=` (not equal), `=~` (full-string regex), `!~` (negated regex). Escape literal commas in values with `\,`.
- **Optional alias**: prefix with `name:` to set the CSV column name (e.g. `user_cpu:counters=utils,...`).
- **Optional trailing `@op` modifiers**:
  - Value mode: `@auto` (default: `RATE` → per-second rate, `HIST_RATE` → interval delta, `GAUGE`/`COUNTER`/`HIST` → raw), `@raw`, `@rate`, `@delta`
  - Aggregation across multiple matched sensors: `@sum`, `@avg`, `@min`, `@max`
  - Histogram quantiles / count: `@p50`, `@p95`, `@p99`, `@count`
  - Summary field: `@min`, `@max`, `@last`, `@sum`, `@count`

### Subgroup fetch optimization

When every configured metric constrains `counters=<group>` with exact equality (e.g. `counters=utils`, `counters=kqp`), `metric_collector` fetches only `/counters/counters=<group>/json` instead of the full `/counters/json` tree, keeping scrapes fast and low-overhead. Pass `--private` to include private counters (`?@private=1`).

## JSON config file (`-c / --config`)

See [examples/execpool_and_memory.json](examples/execpool_and_memory.json).

Supported metric fields:
- `name`: output column name (optional)
- `labels`: object of `{"key": "value"}` or `{"key": {"=~": "regex"}}`
- `matchers`: list of selector expressions (`"execpool=~User|System"`)
- `selector`: CLI-style selector string (can be combined with `labels`/`matchers`)
- `mode`: `"auto"` | `"raw"` | `"rate"` | `"delta"`
- `scale`: numeric multiplier applied to scalar values and histogram quantiles (e.g. `1e-6` to convert microseconds/sec to CPU cores)
- `aggregate`: `"sum"` | `"avg"` | `"min"` | `"max"` | `null`
- `quantiles`: list of quantiles in `[0, 1]` for histograms (default `[0.5, 0.95, 0.99]`)
- `include_count`: boolean for histogram `.count` column (default `true`)
- `summary_field`: `"count"` | `"min"` | `"max"` | `"last"` | `"sum"`

CLI flags override values from the config file; `-m` entries on the CLI are appended to config metrics.

## Output layouts

- **`--layout wide` (default)**: one row per polling tick (`timestamp,elapsed_s,<metric1>,<metric2>,...`), flushed after every sample. `elapsed_s` starts at `0.000`, making A/B overlays of two runs straightforward.
- **`--layout long`**: tidy rows (`timestamp,elapsed_s,target,metric,labels,kind,value`), useful when wildcard selectors match dynamically appearing sensors.
- **`--format csv|tsv`**: inferred from `.tsv` extension if omitted, otherwise `csv`. Use `-o -` (default) to write to `stdout`.

## Multiple nodes on one host

Pass `--url` multiple times with optional target names:

```bash
python3 ydb/tools/metric_collector/metric_collector.py collect \
  --url static=http://localhost:8765 \
  --url dynamic=http://localhost:8766 \
  -m 'rss:counters=utils,sensor=Process/AnonRssSize' \
  -o cluster.csv
```

Columns in wide mode are prefixed as `static.rss`, `dynamic.rss`.

## Running unit tests

```bash
python3 -m unittest discover -s ydb/tools/metric_collector/tests -v
```
