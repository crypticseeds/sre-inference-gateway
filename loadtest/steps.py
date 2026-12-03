"""Step-test planning and reporting for the Modal load test.

Pure functions with no Modal dependency, so they run in the local entrypoint
and in the unit tests. The Modal app lives in ``loadtest/modal_app.py``.

A step is one llm-slo-bench ``ramp`` run at a fixed arrival rate: a short
linear ramp from zero to the rate, then a hold at that rate. llm-slo-bench only
reports whole-run aggregates, so a separate run per rate is what makes the
"highest rate that still passes the SLO" readable from the results.
"""

import math
from dataclasses import dataclass

# Workload profiles. They match the earlier published runs so results stay
# comparable: the mock lane (2026-08-16) and the vLLM run (2026-10-18).
PROFILES = {
    "mock": {
        "model": "mock-model",
        "prompt": "Explain why p99 latency matters.",
        "max_completion_tokens": 16,
        "timeout": "10s",
        "stream_idle_timeout": "5s",
    },
    "vllm": {
        "model": "qwen3-8b",
        # /no_think keeps Qwen3 from streaming reasoning text as content.
        "prompt": "Explain KV caching in three sentences. /no_think",
        "max_completion_tokens": 128,
        "timeout": "60s",
        "stream_idle_timeout": "10s",
    },
}


@dataclass(frozen=True)
class Step:
    """One fixed-rate run against one target."""

    rate: float
    target: str
    ramp_s: int
    hold_s: int

    @property
    def name(self) -> str:
        rate = f"{self.rate:g}".replace(".", "p")
        return f"{self.target}-{rate}rps"


def parse_rates(rates: str) -> list[float]:
    """Parse "10,20,40" into ascending positive floats."""
    values = [float(part) for part in rates.split(",") if part.strip()]
    if not values or any(value <= 0 for value in values):
        raise ValueError(f"rates must be positive numbers, got {rates!r}")
    return sorted(values)


def bench_config(
    step: Step,
    profile: str,
    api_key_env: str,
    max_in_flight: int,
    p99_ttft_ms: float,
    max_error_rate: float = 0.01,
    max_dropped_rate: float = 0.01,
) -> dict:
    """Build an llm-slo-bench v1 config for one step.

    The result is serialised as JSON, which llm-slo-bench's strict YAML
    decoder accepts. ``target.base_url`` is filled in inside the bench
    container, once the target's private address is known.
    """
    stage_total_s = step.ramp_s + step.hold_s
    return {
        "version": 1,
        "target": {"base_url": "", "model": PROFILES[profile]["model"], "api_key_env": api_key_env},
        "request": {
            "prompt": PROFILES[profile]["prompt"],
            "max_completion_tokens": PROFILES[profile]["max_completion_tokens"],
            "timeout": PROFILES[profile]["timeout"],
            "stream_idle_timeout": PROFILES[profile]["stream_idle_timeout"],
        },
        "load": {
            "max_in_flight": max_in_flight,
            "stages": [
                {"duration": f"{step.ramp_s}s", "target_rps": step.rate},
                {"duration": f"{step.hold_s}s", "target_rps": step.rate},
            ],
        },
        "slo": {
            "p99_ttft_ms": p99_ttft_ms,
            "max_error_rate": max_error_rate,
            "max_dropped_rate": max_dropped_rate,
        },
        "safety": {
            # Upper bound on arrivals with headroom; the ramp makes the real count lower.
            "max_requests": math.ceil(step.rate * stage_total_s) + 10,
            "max_duration": f"{stage_total_s}s",
            # Pricing is zero (self-hosted or mock), so cost admission only
            # caps requests at max_cost_usd / reserve = 1,000,000.
            "max_cost_usd": 1,
            "reserve_cost_per_request_usd": 0.000001,
        },
        "pricing": {"input_usd_per_million_tokens": 0, "output_usd_per_million_tokens": 0},
    }


def summarize(step: Step, result: dict) -> dict:
    """Reduce one bench result to a results-table row.

    ``result`` is what the bench function returns: ``exit_code``, ``summary``
    (parsed summary JSON or None), ``wall_s``, ``bench_cpu_s`` and
    ``target_cpu_s`` (role -> seconds, or None when not sampled).
    """
    row = {"target": step.target, "rate": step.rate, "exit_code": result["exit_code"]}
    summary = result.get("summary")
    if summary is None or result["exit_code"] not in (0, 1):
        # Exit 2/3/130 or no summary: the run is not a verdict either way.
        row["verdict"] = "invalid"
        return row

    counts = summary["counts"]
    metrics = summary["metrics"]
    failures = counts["timeout"] + counts["stream_error"] + counts["http_error"] + counts["canceled"]
    # Throughput is completed work per second of the whole run, as `vllm bench`
    # reports it. Dividing by the send window instead overstates it under
    # overload, because the queue keeps draining after the last request is sent.
    wall_s = result["wall_s"]
    row.update(
        {
            "verdict": "pass" if all(o["pass"] for o in summary["slo_outcomes"]) else "fail",
            "scheduled": counts["scheduled"],
            "success": counts["success"],
            "failed": failures,
            "dropped": counts["dropped"],
            "error_rate": counts["error_rate"],
            "dropped_rate": counts["dropped_rate"],
            "ttft_p50_ms": metrics["ttft"]["p50"],
            "ttft_p99_ms": metrics["ttft"]["p99"],
            "chunk_itl_p99_ms": metrics["chunk_itl"]["p99"],
            "duration_p50_ms": metrics["request_duration"]["p50"],
            "goodput_rps": counts["success"] / wall_s,
            "completion_tokens_per_s": summary["usage"]["completion_tokens"] / wall_s,
            "bench_cores": result["bench_cpu_s"] / result["wall_s"],
        }
    )
    for role, cpu_s in (result.get("target_cpu_s") or {}).items():
        if cpu_s is not None:
            row[f"{role}_cores"] = cpu_s / result["wall_s"]
    row.update(vllm_step_stats(result.get("vllm_samples") or [], result["wall_s"]))
    return row


def compare_row_ours(rate: float, result: dict) -> dict:
    """llm-slo-bench step, reduced to the columns shared with `vllm bench serve`.

    Throughput uses vllm bench's definition for both tools: completed work
    divided by the whole run's duration, including the drain after the last send.
    """
    row = {"tool": "llm-slo-bench", "rate": rate, "exit_code": result["exit_code"]}
    summary = result.get("summary")
    if summary is not None:
        counts, metrics = summary["counts"], summary["metrics"]
        row.update(
            ok=counts["success"],
            failed=counts["timeout"] + counts["stream_error"] + counts["http_error"] + counts["canceled"],
            achieved_rps=counts["success"] / result["wall_s"],
            out_tok_s=summary["usage"]["completion_tokens"] / result["wall_s"],
            ttft_p50_ms=metrics["ttft"]["p50"],
            ttft_p99_ms=metrics["ttft"]["p99"],
            itl_p50_ms=metrics["chunk_itl"]["p50"],
            itl_p99_ms=metrics["chunk_itl"]["p99"],
        )
    row.update(vllm_step_stats(result.get("vllm_samples") or [], result["wall_s"]))
    return row


def compare_row_vllm_bench(rate: float, result: dict) -> dict:
    """`vllm bench serve` result JSON, reduced to the same columns, using its own throughput."""
    row = {"tool": "vllm bench serve", "rate": rate, "exit_code": result["exit_code"]}
    bench = result.get("result")
    if bench is not None:
        row.update(
            ok=bench["completed"],
            failed=bench.get("failed", 0),
            achieved_rps=bench["request_throughput"],
            out_tok_s=bench["output_throughput"],
            ttft_p50_ms=bench["median_ttft_ms"],
            ttft_p99_ms=bench["p99_ttft_ms"],
            itl_p50_ms=bench["median_itl_ms"],
            itl_p99_ms=bench["p99_itl_ms"],
        )
    row.update(vllm_step_stats(result.get("vllm_samples") or [], result["wall_s"]))
    return row


COMPARE_COLUMNS = [
    ("rate", "offered rps", "{:g}"),
    ("tool", "tool", "{}"),
    ("ok", "ok", "{}"),
    ("failed", "failed", "{}"),
    ("achieved_rps", "achieved rps", "{:.1f}"),
    ("out_tok_s", "out tok/s (client)", "{:.0f}"),
    ("vllm_generation_tokens_per_s", "gen tok/s (vLLM)", "{:.0f}"),
    ("ttft_p50_ms", "TTFT p50 ms", "{:.1f}"),
    ("ttft_p99_ms", "TTFT p99 ms", "{:.1f}"),
    ("itl_p50_ms", "ITL p50 ms", "{:.1f}"),
    ("itl_p99_ms", "ITL p99 ms", "{:.1f}"),
    ("vllm_running_peak", "vLLM running peak", "{:.0f}"),
]


def render_compare_table(rows: list[dict]) -> str:
    """Markdown table of paired tool results; missing values print as "-"."""
    lines = [
        "| " + " | ".join(header for _, header, _ in COMPARE_COLUMNS) + " |",
        "|" + "---|" * len(COMPARE_COLUMNS),
    ]
    for row in rows:
        cells = ["-" if row.get(key) is None else fmt.format(row[key]) for key, _, fmt in COMPARE_COLUMNS]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def peak_goodput_row(rows: list[dict], target: str) -> dict | None:
    """The valid step with the highest goodput for a target."""
    valid = [row for row in rows if row["target"] == target and row["verdict"] != "invalid"]
    return max(valid, key=lambda row: row["goodput_rps"]) if valid else None


VLLM_GAUGES = {
    "running": ("vllm:num_requests_running",),
    "waiting": ("vllm:num_requests_waiting",),
    # Renamed across vLLM versions; take whichever the server exports.
    "kv_cache_usage": ("vllm:kv_cache_usage_perc", "vllm:gpu_cache_usage_perc"),
    "generation_tokens_total": ("vllm:generation_tokens_total",),
}


def parse_vllm_metrics(text: str) -> dict:
    """Read the gauges and counters the max test tracks from vLLM's /metrics.

    Values are summed across label sets (one per model or engine). Metrics
    the server doesn't export are left out.
    """
    values: dict[str, float] = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        name = line.split("{", 1)[0].split(" ", 1)[0]
        for key, names in VLLM_GAUGES.items():
            if name in names:
                try:
                    values[key] = values.get(key, 0.0) + float(line.rsplit(" ", 1)[1])
                except (IndexError, ValueError):
                    pass
    return values


def vllm_step_stats(samples: list[dict], wall_s: float) -> dict:
    """Peak concurrency and server-side throughput from per-second /metrics samples."""
    stats: dict[str, float] = {}
    for key in ("running", "waiting", "kv_cache_usage"):
        seen = [sample[key] for sample in samples if key in sample]
        if seen:
            stats[f"vllm_{key}_peak"] = max(seen)
    running = [sample["running"] for sample in samples if "running" in sample]
    if running:
        stats["vllm_running_mean"] = sum(running) / len(running)
    tokens = [sample["generation_tokens_total"] for sample in samples if "generation_tokens_total" in sample]
    if len(tokens) >= 2 and wall_s > 0:
        stats["vllm_generation_tokens_per_s"] = (tokens[-1] - tokens[0]) / wall_s
    return stats


class EarlyStop:
    """Decide when a target has nothing more to show at higher rates.

    Rates run in ascending order. In ``slo`` mode a miss is any step that
    doesn't pass the SLO. In ``saturation`` mode, which looks for the most
    the target can serve regardless of latency, a miss is a broken step, an
    error rate above 5%, or goodput less than 5% above the best so far. A
    target stops after ``patience`` consecutive misses.
    """

    def __init__(self, targets: list[str], patience: int = 2, mode: str = "slo"):
        if mode not in ("slo", "saturation"):
            raise ValueError(f"unknown stop mode {mode!r}")
        self.patience = patience
        self.mode = mode
        self.misses = {target: 0 for target in targets}
        self.best_goodput = {target: 0.0 for target in targets}

    def _missed(self, target: str, row: dict) -> bool:
        if self.mode == "slo":
            return row["verdict"] != "pass"
        if row["verdict"] == "invalid" or row["error_rate"] > 0.05:
            return True
        improved = row["goodput_rps"] >= self.best_goodput[target] * 1.05
        self.best_goodput[target] = max(self.best_goodput[target], row["goodput_rps"])
        return not improved

    def record(self, target: str, row: dict) -> None:
        self.misses[target] = self.misses[target] + 1 if self._missed(target, row) else 0

    def active(self, target: str) -> bool:
        return self.misses[target] < self.patience

    def done(self) -> bool:
        return not any(self.active(target) for target in self.misses)


def max_passing_rate(rows: list[dict], target: str) -> float | None:
    """Highest rate that passed for a target, or None when none passed."""
    passing = [row["rate"] for row in rows if row["target"] == target and row["verdict"] == "pass"]
    return max(passing) if passing else None


COLUMNS = [
    ("target", "target", "{}"),
    ("rate", "offered rps", "{:g}"),
    ("verdict", "verdict", "{}"),
    ("goodput_rps", "goodput rps", "{:.1f}"),
    ("success", "ok", "{}"),
    ("failed", "failed", "{}"),
    ("dropped", "dropped", "{}"),
    ("ttft_p50_ms", "TTFT p50 ms", "{:.1f}"),
    ("ttft_p99_ms", "TTFT p99 ms", "{:.1f}"),
    ("chunk_itl_p99_ms", "ITL p99 ms", "{:.1f}"),
    ("completion_tokens_per_s", "out tok/s", "{:.0f}"),
    ("vllm_running_peak", "vLLM running peak", "{:.0f}"),
    ("vllm_waiting_peak", "vLLM waiting peak", "{:.0f}"),
    ("vllm_kv_cache_usage_peak", "KV cache peak", "{:.0%}"),
    ("vllm_generation_tokens_per_s", "vLLM gen tok/s", "{:.0f}"),
    ("vllm_cores", "vllm cores", "{:.2f}"),
    ("gateway_cores", "gateway cores", "{:.2f}"),
    ("bench_cores", "bench cores", "{:.2f}"),
]


def render_table(rows: list[dict]) -> str:
    """Render rows as a markdown table; missing values print as "-"."""
    lines = [
        "| " + " | ".join(header for _, header, _ in COLUMNS) + " |",
        "|" + "---|" * len(COLUMNS),
    ]
    for row in rows:
        cells = []
        for key, _, fmt in COLUMNS:
            value = row.get(key)
            cells.append("-" if value is None else fmt.format(value))
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)
