# Plan: Modal H100 load test for the gateway

Date: 2026-11-27
Status: code done. Run on Modal: `smoke`, `gpu_max` and the `vllm bench serve` comparison on an L40S. Not yet run: `mock_steps`, `gpu_steps`. Task 5 done for the L40S comparison; task 4 still open

## Goal

Replace the current headline numbers (8-10 rps, mock providers, macOS localhost, client capped at `max_in_flight: 4`) with **the highest request rate sustained within an SLO**:

1. The gateway's own ceiling on the mock lane, by pushing it until it fails the SLO.
2. The same for vLLM on one H100, both directly and through the gateway.
3. The gateway's overhead: the difference between "bench -> vLLM" and "bench -> gateway -> vLLM" at the same rate.

## Decisions

- **GPU (changed 2026-11-28):** the GPU is configurable through `LOADTEST_GPU`, default **L40S** instead of the H100. Entrypoints are `gpu_max` (push to saturation) and `gpu_steps` (highest rate within the SLO, direct vs gateway). Where this plan says H100, read "the configured GPU".
- **Region (changed 2026-11-29):** CPU-only runs use Modal's `uk` region (Modal rejects `eu-west-2`). GPU runs use `eu` with the bench, gateway and vLLM in one container over localhost, because `uk` had no L40S capacity and the `eu` L40S landed on a cloud where CPU containers never did.
- **Secrets:** always from Doppler. The Modal token comes from the existing CLI login, or from `MODAL_TOKEN_ID`/`MODAL_TOKEN_SECRET` in Doppler, which override it, when running elsewhere. `VLLM_API_KEY` reaches containers through `modal.Secret.from_local_environ`.
- **Headline metric:** max req/s within the SLO, measured as a step test (one fixed-rate run per rate). llm-slo-bench reports whole-run aggregates only, so one ramp across rates couldn't show where the SLO breaks.
- **No public endpoints:** services talk over Modal i6pn (private IPv6), and servers publish their addresses in a Modal Dict. This replaced the earlier proxy-auth idea, because llm-slo-bench can only send `Authorization: Bearer`, not Modal's proxy-auth headers.
- **Results:** runs go to git-ignored `loadtest/runs/`. Runs worth keeping are published under `docs/measurements/<date>-<name>/`, following the repo's existing convention.
- **Gateway image:** the published Docker Hub image (`LOADTEST_GATEWAY_IMAGE`), so the test exercises exactly what CI built.

## Why the current numbers are low

- The 20 rps headroom run dropped 74 requests at the **bench** cap (`max_in_flight: 4`). At about 0.25-0.3 s per mock request, that caps out at 13-16 rps.
- The gateway allows 200 in flight globally and 100 per provider, and runs a single uvicorn process.
- The October A10 run (`docs/measurements/2026-10-18-vllm-modal/`) ran at 0-2 rps from the Pi over the public internet and never saturated anything.

## Implemented

| File | Purpose |
|---|---|
| `loadtest/modal_app.py` | Modal app: `GpuStack` (all-in-one GPU container), `gateway` and `run_step` (CPU-only runs), plus entrypoints `smoke`, `mock_steps`, `gpu_check`, `gpu_steps`, `gpu_max`, `gpu_compare` |
| `loadtest/steps.py` | Pure step planning and reporting: bench config per rate, row summary, early stop, markdown table |
| `loadtest/gateway/mock.yaml`, `vllm.yaml` | Gateway configs mounted as `/app/config.yaml`. Shedding limits are raised above the test load |
| `loadtest/README.md` | How to run, Doppler names, cost, teardown, known limits |
| `tests/test_loadtest_steps.py` | Unit tests for `steps.py` |

How to run it is in `loadtest/README.md`.

## Findings so far (local, Raspberry Pi, before any Modal run)

1. **Every span is printed to stdout.** `app/observability/tracing.py` attaches a `ConsoleSpanExporter` unconditionally: about 11 spans and 10 KB of JSON per request. At 150 rps on the Pi, the same step **failed** with tracing on and **passed** with it off:

   | | tracing on | tracing off |
   |---|---|---|
   | p99 TTFT | 394 ms | 150 ms |
   | chunk ITL p99 | 105 ms | 59 ms |
   | gateway CPU | 22.8 s | 16.2 s |
   | log volume | 37 MB | 0 |

   The test can measure both (`--tracing/--no-tracing`, via `OTEL_SDK_DISABLED`).
2. **The upstream pool caps at 100 connections per process.** Neither provider's `httpx.AsyncClient` sets `Limits`, so each gateway process holds at most 100 upstream connections per provider. The rest wait in httpx's pool, which silently contradicts the "shed, don't queue" design. Expect this to cap gateway-path concurrency at about 100 x workers on the H100.

Neither is fixed in this branch. Each is a candidate follow-up PR once the Modal numbers show its real cost.

## Tasks

### Task 1: mock-lane capacity on Modal (CPU only) - implemented; `smoke` passed, `mock_steps` pending

Acceptance:
- `smoke` passes, which proves images, i6pn addressing, region and secrets.
- `mock_steps`, `mock_steps --no-tracing` and `mock_steps --no-tracing --workers 4` each produce `results.md`, with the highest passing rate per run.
- The bench's `bench cores` stay well under 8 at the highest passing step. Otherwise the result is the bench's limit, not the gateway's.

### Task 2 + 3: H100 direct vs through the gateway - implemented; direct runs done, gateway path pending

`gpu_steps` runs each rate against vLLM directly and through the gateway, back to back on the same vLLM instance.

Acceptance:
- `results.md` gives the highest passing rate for `direct` and for `gateway`.
- The paired rows give the gateway overhead per percentile at each rate.
- If the gateway path fails before the direct path, the failing row's `gateway cores` and the gateway metrics show whether CPU or the connection pool caused it.

### Task 4: multi-worker trade-off write-up - after results

Rerun the top passing gateway rate with 1, 2 and 4 workers. Record the per-process breaker, shedding and metrics trade-off in `docs/design-decisions.md`.

### Task 5: publish - after results

Copy the chosen runs to `docs/measurements/`. Update the README benchmark section so every number traces to a committed `summary.json`.

## Out of scope

- Fixing the tracing exporter or the httpx pool limits. These are separate PRs, decided after the numbers.
- Failover under real-GPU load, multi-GPU, distributed load generation.

## Run status (2026-11-29)

- `smoke` passed on Modal (CPU only, gateway with mock providers).
- L40S, Qwen3-8B, direct to vLLM, compared with `vllm bench serve`: both put the ceiling at about 95 req/s and 6.9k output tokens/s. Below saturation, TTFT and inter-token latency agree within 2 ms at p50 and p99.
- The earlier `gpu_max` run overstated throughput, because it divided by the send window. Use the comparison run for throughput. The comparison is published in `docs/measurements/2026-11-29-l40s-vllm-bench/`.
- Never run on Modal: `mock_steps`, and the gateway inside the GPU container (`gpu_steps`).
