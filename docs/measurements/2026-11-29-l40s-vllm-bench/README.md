# L40S capacity, cross-checked against `vllm bench serve` (2026-11-29)

llm-slo-bench and `vllm bench serve` run back to back at each rate against the same warm vLLM server on one L40S. This run goes **direct to vLLM**. The gateway was not in the path.

## Result

- **Ceiling:** about 95 req/s and 6.9k output tokens/s, by both tools.
- **Below saturation (40 and 80 req/s):** TTFT differs by at most 2 ms at p50 and p99, and chunk inter-token latency by at most 0.3 ms.
- **Throughput:** the two tools are within 3.3% of each other at every rate.
- **Concurrency:** vLLM peaked at about 1,020 running requests, at the `--max-num-seqs 1024` limit.

## Setup

| | |
|---|---|
| Backend | vLLM 0.21.0, `Qwen/Qwen3-8B` BF16 served as `qwen3-8b`, one NVIDIA L40S on Modal (`eu` region) |
| vLLM flags | `--max-num-seqs 1024 --max-model-len 4096 --gpu-memory-utilization 0.92 --enable-prefix-caching`, `VLLM_USE_FLASHINFER_SAMPLER=0` |
| Placement | Load generator and vLLM in the same container (16 CPU cores, 32 GB), over localhost |
| Load generators | llm-slo-bench v0.1.0 release binary; `vllm bench serve` from vLLM 0.21.0, `openai-chat` backend |
| Request | One fixed prompt (20 prompt tokens), `max_completion_tokens: 128`, about 72 output tokens per request |
| Arrivals | Evenly spaced in both tools (`--burstiness inf` for `vllm bench`), 60 s per rate. llm-slo-bench adds a 1 s ramp |
| Warmup | 60 s at 40 req/s, not scored. Its p99 TTFT was 5.7 s against a p50 of 89 ms |
| Harness | [`loadtest/modal_app.py::gpu_compare`](../../../loadtest/modal_app.py) |

## Comparison

| offered rps | tool | ok | failed | achieved rps | out tok/s (client) | TTFT p50 ms | TTFT p99 ms | ITL p50 ms | ITL p99 ms | vLLM running peak |
|---|---|---|---|---|---|---|---|---|---|---|
| 40 | llm-slo-bench | 2419 | 0 | 38.1 | 2744 | 86.1 | 101.3 | 29.6 | 33.1 | 89 |
| 40 | vllm bench serve | 2400 | 0 | 38.7 | 2787 | 87.4 | 102.8 | 29.6 | 33.0 | 88 |
| 80 | llm-slo-bench | 4839 | 0 | 75.8 | 5460 | 125.3 | 148.9 | 40.5 | 47.3 | 244 |
| 80 | vllm bench serve | 4800 | 0 | 77.0 | 5548 | 124.4 | 146.8 | 40.5 | 47.0 | 241 |
| 100 | llm-slo-bench | 6049 | 0 | 91.0 | 6563 | 291.1 | 423.4 | 93.3 | 130.0 | 840 |
| 100 | vllm bench serve | 6000 | 0 | 93.3 | 6724 | 267.3 | 407.3 | 82.4 | 120.1 | 790 |
| 120 | llm-slo-bench | 7097 | 162 | 92.9 | 6692 | 3657.7 | 10018.8 | 140.7 | 265.7 | 1018 |
| 120 | vllm bench serve | 7200 | 0 | 95.4 | 6868 | 3653.2 | 10676.5 | 139.8 | 261.4 | 1018 |
| 150 | llm-slo-bench | 7033 | 2041 | 92.5 | 6664 | 8667.1 | 10379.3 | 141.8 | 359.4 | 1020 |
| 150 | vllm bench serve | 9000 | 0 | 95.6 | 6887 | 12027.4 | 29254.0 | 141.7 | 419.0 | 1019 |

`achieved rps` is successful requests divided by the whole run's duration, including the drain after the last request is sent. That is why it sits slightly below the offered rate even without saturation.

## Reading it

- **Overload is where the tools differ, by design.** llm-slo-bench applies a 60 s request timeout, so at 150 req/s it reports 2,041 failures (22.5%). `vllm bench serve` waits for every request and reports none, with a p99 TTFT of 29 s.
- **Latency percentiles exclude failed requests** in llm-slo-bench, so its p99 under overload must be read together with the failure count.
- **TTFT is defined differently.** llm-slo-bench stops the clock at the first non-empty content; `vllm bench serve` at the first chunk with `choices`.
- **At 100 req/s, near saturation,** the tools drift further apart: 24 ms in p50 TTFT and 11 ms in p50 inter-token latency. They ran one after the other, not simultaneously.

## Limits

- One run per rate; no repeats, so run-to-run variance is unknown.
- One fixed prompt with prefix caching on. Prompt processing is nearly free, so real traffic with varied prompts would be slower.
- The harness was not yet committed when this ran (`run.json` records the base commit `df63ae1`). It was committed afterwards in `afd0189`, together with the corrected throughput definition.
- `compare.json` and `compare.md` were regenerated from the per-rate files with that definition. vLLM running peaks are carried over from the table written at run time, because the per-rate files don't keep the server samples.

## Files

- `llm-slo-bench-<rate>rps.json`, `vllm-bench-<rate>rps.json`: per-run results as written by the harness
- `warmup-summary.json`: the unscored warmup
- `run.json`: run options and versions
- `compare.json`, `compare.md`: the table above
