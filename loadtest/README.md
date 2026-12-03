# Modal load test

Finds the highest request rate the gateway sustains within an SLO: first on the mock lane (gateway processing only, no GPU), then in front of vLLM on one GPU (an L40S by default). Plan: [`docs/plans/2026-11-27-modal-h100-load-test.md`](../docs/plans/2026-11-27-modal-h100-load-test.md).

Nothing gets a public URL in either design. The Pi only runs `doppler run -- modal run loadtest/modal_app.py::<entrypoint>` and collects the artifacts.

**CPU-only runs** (`smoke`, `mock_steps`) use two containers in `LOADTEST_REGION` (default `uk`):

```
bench    Modal CPU (LOADTEST_BENCH_CPU, default 4)   llm-slo-bench v0.1.0 release binary, sha256-pinned
        |  private IPv6 (i6pn), same cloud
        v
gateway  Modal CPU (4 cores)    published Docker Hub image + loadtest/gateway/mock.yaml
```

**GPU runs** (`gpu_max`, `gpu_steps`, `gpu_compare`) use one container, the `GpuStack` class, in `LOADTEST_GPU_REGION` (default `eu`):

```
GPU container: L40S (48 GB), reserving 6 CPU cores and 16 GB RAM
    bench    llm-slo-bench v0.1.0 release binary
      |  localhost
    gateway  127.0.0.1:8001, built from this checkout (uv.lock + app/), only with --targets gateway
      |  localhost
    vllm     127.0.0.1:8000, vLLM 0.21.0, Qwen/Qwen3-8B BF16, served as qwen3-8b
```

**Why two designs.** Private IPv6 only connects containers on the same cloud. Modal's broad regions span clouds, and this workspace can't pin a cloud or a narrower region (`eu-west-1`, `eu-west-2` and `cloud="aws"` were all rejected).
- **CPU-only runs:** the gateway is the anchor and records its cloud. The bench checks that cloud at startup, exits on a mismatch, and the run retries in a fresh single-use container, up to 8 times. Retries print as `bench attempt N: landed on <cloud>; retrying`.
- **GPU runs:** the L40S is only available in `eu`, where it lands on OCI. CPU containers never land on OCI, so the bench and gateway run inside the GPU container instead.

Each GPU step reports `vllm cores`, `gateway cores` and `bench cores` from per-process-tree CPU, so contention for the shared cores is visible in every row. The 6-core reservation is a floor, not a limit.

## Method: step test

llm-slo-bench reports whole-run aggregates only, so each rate is a separate run. Each run is a 10 s linear ramp to the rate, then a 60 s hold, with open-loop arrivals. A step **passes** when every gate holds: p99 semantic TTFT under the threshold, error rate at most 1%, and drop rate at most 1%. The result is the **highest offered rate that passes**. Rates run in ascending order. A target stops after two consecutive steps that don't pass.

- **`goodput rps`** is successes divided by the bench process's whole run time, including the drain after the last request is sent. This matches `vllm bench serve`'s request throughput. An earlier version divided by the send window, which overstated capacity under overload by ~25% (it reported a 117 req/s L40S ceiling; the cross-check against `vllm bench serve` showed ~95).
- **`gateway cores` and `bench cores`** are CPU-seconds per wall-second for that container. If bench cores approach the container's reservation, the load generator is the bottleneck and the step proves nothing about the gateway.
- **Aggregates include the 10 s ramp**, so they slightly flatter the hold-phase numbers.

## Secrets and settings (all from Doppler)

`modal_app.py` reads these from the environment that `doppler run` provides:

| Name | What | Secret |
|---|---|---|
| `MODAL_TOKEN_ID`, `MODAL_TOKEN_SECRET` | Optional when the Modal CLI is already logged in (`~/.modal.toml`). When set, they override that file. Use them for CI, other machines, or to keep the token in Doppler | yes |
| `VLLM_API_KEY` | Any long random string. vLLM requires it on `/v1`. It reaches containers through `modal.Secret.from_local_environ`, never argv or files | yes |
| `LOADTEST_GATEWAY_IMAGE` | `<dockerhub-user>/sre-inference-gateway:<full git sha>`, an image pushed by `.github/workflows/image.yml` | no |
| `LOADTEST_REGION` | Optional. [Modal region](https://modal.com/docs/guide/region-selection) for CPU-only runs and `gpu_check`, default `uk`. Modal rejects cloud-specific names such as `eu-west-2` | no |
| `LOADTEST_GPU_REGION` | Optional. Modal region for `gpu_max`, `gpu_steps` and `gpu_compare`, default `eu` | no |
| `LOADTEST_BENCH_CPU` | Optional. Bench container cores for CPU-only runs, default `4`, which schedules quickly. GPU runs share the GPU container's cores instead | no |
| `LOADTEST_GPU` | Optional. Modal GPU type for vLLM, defaults to `L40S`. `H100` or `A100-80GB` also work; widen `--rates` to match | no |

Every entrypoint needs `VLLM_API_KEY` and `LOADTEST_GATEWAY_IMAGE`. The Modal token comes from these variables or from the CLI login. The app refuses to start without `LOADTEST_GATEWAY_IMAGE` or `VLLM_API_KEY`.

## Runs, cheapest first

```sh
# 1. ~1 min, CPU only, cents. Proves images, i6pn addressing, region and secrets.
doppler run -- modal run loadtest/modal_app.py::smoke

# 2. Gateway ceiling on the mock lane, as shipped and with tracing off. CPU only.
doppler run -- modal run loadtest/modal_app.py::mock_steps
doppler run -- modal run loadtest/modal_app.py::mock_steps --no-tracing
doppler run -- modal run loadtest/modal_app.py::mock_steps --no-tracing --workers 4

# 3. Push the GPU to saturation (vLLM direct, --max-num-seqs 1024, 40 to 120 req/s).
doppler run -- modal run loadtest/modal_app.py::gpu_max
doppler run -- modal run loadtest/modal_app.py::gpu_max --rates 150,200 --max-num-seqs 2048

# 4. Highest req/s within the SLO: vLLM direct and through the gateway, paired at each rate.
doppler run -- modal run loadtest/modal_app.py::gpu_steps --no-tracing
doppler run -- modal run loadtest/modal_app.py::gpu_steps --no-tracing --workers 4

# 5. Cross-check llm-slo-bench against `vllm bench serve` on the same warm vLLM.
doppler run -- modal run loadtest/modal_app.py::gpu_compare
```

**When the region has no GPU capacity**, Modal queues the GPU container, and the first step waits until it is scheduled. Nothing bills while it is queued. To check capacity first, use `gpu_check`: it asks for one GPU, reports the cloud and card, and exits (`LOADTEST_GPU=A100-80GB LOADTEST_REGION=uk ... modal run loadtest/modal_app.py::gpu_check --wait-min 20`). On 2026-11-28 and -29, neither an L40S nor an A100-80GB was available in `uk` within 20 minutes; an L40S in `eu` took 30 seconds.

`gpu_max` doesn't stop on SLO failure. It keeps raising the rate until goodput grows less than 5% over its best, or errors pass 5%, for two steps in a row. The bench polls vLLM's `/metrics` every second, so each row also shows the server's peak concurrency (`vLLM running peak`), its queue (`waiting peak`), KV cache usage and generated tokens/s. The footer names the peak-goodput step next to the highest rate that still passed the SLO.

Useful flags: `--rates 40,80,100`, `--hold-s 60`, `--max-minutes 30` (GPU runs only), `--p99-ttft-ms 1000`, `--max-num-seqs 512` (GPU runs only), `--targets direct,gateway` (GPU runs only). Run `modal run loadtest/modal_app.py::gpu_max --help` for all of them.

**L40S sizing, as measured.** With Qwen3-8B and this ~92-token workload the ceiling is about 95 req/s. The limit is compute: the KV cache was only about a third full at ~1,000 running requests, so more memory would not help. See [the cross-checked run](../docs/measurements/2026-11-29-l40s-vllm-bench/README.md).

Artifacts land in `loadtest/runs/<timestamp>-<scenario>/` (git-ignored):

- `run.json`: images, versions, region, options and the local git SHA
- `results.md` and `results.json`: one row per step
- per step: `config.json`, `summary.json`, `report.html`, `bench-stderr.txt`, and the gateway's and vLLM's `/metrics` at the end of the step

Publish a run worth keeping by copying it to `docs/measurements/<date>-<name>/` with a README, as earlier runs did.

## Cost and teardown

- **GPU:** an L40S is roughly $2/hour, an H100 roughly $4/hour, before Modal's regional pricing multiplier, and the container's CPU and memory are billed on top. These are not measured figures: check Modal's billing page. The default rate lists are four steps (`gpu_steps` runs each twice), plus startup and a 60 s warmup per target. The first start downloads ~16 GB of weights into the `sre-gateway-loadtest-cache` Volume; later starts reuse it.
- **Time limit:** GPU runs stop after `--max-minutes` (default 30, counted from launch, including any GPU queue time). The running call is cancelled and its container terminated. A single step is also capped server-side at 15 minutes.
- **CPU containers:** cents per run.
- **Teardown:** `modal run` apps are ephemeral and stop when the command exits, including on Ctrl-C. **Killing the client process outright has left an app running**, and then `--max-minutes` no longer applies: after any interrupted run, check `modal app list` and stop leftovers with `modal app stop <app-id>`. CPU servers also stop themselves after 3 hours.

## Known limits, measured rather than fixed here

- **Tracing writes every span to stdout.** `app/observability/tracing.py` uses an unconditional `ConsoleSpanExporter`, about 10 KB and 11 spans per request. On the Pi at 150 rps it moved p99 TTFT from 150 ms (`--no-tracing`) to 394 ms and used 29% more gateway CPU. `--no-tracing` sets `OTEL_SDK_DISABLED=true`.
- **The upstream pool is capped at 100 connections per gateway process.** The provider httpx clients use httpx's default pool. Past that, requests wait in the pool for up to the provider timeout instead of being shed.
- **Breaker, shedding and metrics state is per worker.** With `--workers N` there are N breakers, the effective in-flight limit is N x the configured limit, and `/metrics` shows only the worker that answered the scrape.
