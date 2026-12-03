# Modal load test

Finds the highest request rate the gateway sustains within an SLO: first on the mock lane (gateway processing only, no GPU), then in front of vLLM on one GPU (an L40S by default). Plan: [`docs/plans/2026-11-27-modal-h100-load-test.md`](../docs/plans/2026-11-27-modal-h100-load-test.md).

Nothing gets a public URL in either design. The Pi only runs `doppler run -- modal run loadtest/modal_app.py::<entrypoint>` and collects the artifacts.

**CPU-only runs** (`smoke`, `mock_steps`) use two containers in `LOADTEST_REGION` (default `uk`):

```
bench    Modal CPU (LOADTEST_BENCH_CPU, default 4)   llm-slo-bench v0.1.0 release binary, sha256-pinned
        |  private IPv6 (i6pn), same cloud
        v
gateway  Modal CPU (8 cores)    published Docker Hub image + loadtest/gateway/mock.yaml
```

**GPU runs** (`gpu_max`, `gpu_steps`) use one container, the `GpuStack` class, in `LOADTEST_GPU_REGION` (default `eu`):

```
GPU container: L40S (48 GB) + 16 CPU cores
    bench    llm-slo-bench v0.1.0 release binary
      |  localhost
    gateway  127.0.0.1:8001, built from this checkout (uv.lock + app/), only with --targets gateway
      |  localhost
    vllm     127.0.0.1:8000, vLLM 0.21.0, Qwen/Qwen3-8B BF16, served as qwen3-8b
```

**Why two designs.** Private IPv6 only connects containers on the same cloud. Modal's broad regions span clouds, and this workspace can't pin a cloud or a narrower region (`eu-west-1`, `eu-west-2` and `cloud="aws"` were all rejected).
- **CPU-only runs:** the gateway is the anchor and records its cloud. The bench checks that cloud at startup, exits on a mismatch, and the run retries in a fresh single-use container, up to 8 times. Retries print as `bench attempt N: landed on <cloud>; retrying`.
- **GPU runs:** the L40S is only available in `eu`, where it lands on OCI. CPU containers never land on OCI, so the bench and gateway run inside the GPU container instead.

Each GPU step reports `vllm cores`, `gateway cores` and `bench cores` from per-process-tree CPU, so contention for the 16 shared cores is visible in every row.

## Method: step test

llm-slo-bench reports whole-run aggregates only, so each rate is a separate run. Each run is a 10 s linear ramp to the rate, then a 60 s hold, with open-loop arrivals. A step **passes** when every gate holds: p99 semantic TTFT under the threshold, error rate at most 1%, and drop rate at most 1%. The result is the **highest offered rate that passes**. Rates run in ascending order. A target stops after two consecutive steps that don't pass.

- **`goodput rps`** is successes divided by the bench process's whole run time, including the drain after the last request is sent. This matches `vllm bench serve`'s request throughput. An earlier version divided by the send window, which overstated capacity under overload by ~25% (it reported a 117 req/s L40S ceiling; the cross-check against `vllm bench serve` showed ~95).
- **`gateway cores` and `bench cores`** are CPU-seconds per wall-second for that container. If bench cores approach 16, the load generator is the bottleneck and the step proves nothing about the gateway.
- **Aggregates include the 10 s ramp**, so they slightly flatter the hold-phase numbers.

## Secrets and settings (all from Doppler)

`modal_app.py` reads these from the environment that `doppler run` provides:

| Name | What | Secret |
|---|---|---|
| `MODAL_TOKEN_ID`, `MODAL_TOKEN_SECRET` | Optional when the Modal CLI is already logged in (`~/.modal.toml`). When set, they override that file. Use them for CI, other machines, or to keep the token in Doppler | yes |
| `VLLM_API_KEY` | Any long random string. vLLM requires it on `/v1`. It reaches containers through `modal.Secret.from_local_environ`, never argv or files | yes |
| `LOADTEST_GATEWAY_IMAGE` | `<dockerhub-user>/sre-inference-gateway:<full git sha>`, an image pushed by `.github/workflows/image.yml` | no |
| `LOADTEST_REGION` | Optional. [Modal region](https://modal.com/docs/guide/region-selection) for CPU-only runs and `gpu_check`, default `uk`. Modal rejects cloud-specific names such as `eu-west-2` | no |
| `LOADTEST_GPU_REGION` | Optional. Modal region for `gpu_max` and `gpu_steps`, default `eu` | no |
| `LOADTEST_BENCH_CPU` | Optional. Bench container cores for CPU-only runs, default `4`, which schedules quickly. GPU runs share the GPU container's 16 cores instead | no |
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

# 3. Push the GPU to saturation (vLLM direct, --max-num-seqs 1024, 20 up to 400 req/s).
doppler run -- modal run loadtest/modal_app.py::gpu_max
doppler run -- modal run loadtest/modal_app.py::gpu_max --rates 300,400,500,600 --max-num-seqs 2048

# 4. Highest req/s within the SLO: vLLM direct and through the gateway, paired at each rate.
doppler run -- modal run loadtest/modal_app.py::gpu_steps --no-tracing
doppler run -- modal run loadtest/modal_app.py::gpu_steps --no-tracing --workers 4
```

**When the region has no GPU capacity**, Modal queues the GPU container, and the first step waits until it is scheduled. Nothing bills while it is queued. To check capacity first, use `gpu_check`: it asks for one GPU, reports the cloud and card, and exits (`LOADTEST_GPU=A100-80GB LOADTEST_REGION=uk ... modal run loadtest/modal_app.py::gpu_check --wait-min 20`). On 2026-11-28 and -29, neither an L40S nor an A100-80GB was available in `uk` within 20 minutes; an L40S in `eu` took 30 seconds.

`gpu_max` doesn't stop on SLO failure. It keeps raising the rate until goodput grows less than 5% over its best, or errors pass 5%, for two steps in a row. The bench polls vLLM's `/metrics` every second, so each row also shows the server's peak concurrency (`vLLM running peak`), its queue (`waiting peak`), KV cache usage and generated tokens/s. The footer names the peak-goodput step next to the highest rate that still passed the SLO.

Useful flags: `--rates 50,100,150`, `--hold-s 60`, `--p99-ttft-ms 1000`, `--max-num-seqs 512` (GPU runs only), `--targets direct,gateway` (GPU runs only). Run `modal run loadtest/modal_app.py::gpu_max --help` for all of them.

**L40S sizing.** The L40S has 48 GB and ~0.86 TB/s of memory bandwidth, about a quarter of an H100's. Decode is bandwidth-bound, so expect roughly a quarter of the H100's throughput. Qwen3-8B BF16 takes ~16 GB, leaving ~28 GB of KV cache at 0.92 utilisation. At ~144 KB per token that's ~190,000 tokens, about 1,000+ sequences of this ~150-token workload. So KV cache, not `--max-num-seqs`, may cap concurrency here. Watch the `KV cache peak` column: at ~100% with requests waiting, the GPU is memory-bound.

Artifacts land in `loadtest/runs/<timestamp>-<scenario>/` (git-ignored):

- `run.json`: images, versions, region, options and the local git SHA
- `results.md` and `results.json`: one row per step
- per step: `config.json`, `summary.json`, `report.html`, `bench-stderr.txt`, and the gateway's and vLLM's `/metrics` at the end of the step

Publish a run worth keeping by copying it to `docs/measurements/<date>-<name>/` with a README, as earlier runs did.

## Cost and teardown

- **GPU:** an L40S is roughly $2/hour, an H100 roughly $4/hour, before Modal's regional pricing multiplier. Check Modal's pricing page for current rates. `gpu_max` is at most 10 rates x ~75 s, about 13 minutes plus startup. `gpu_steps` is at most 9 rates x 2 targets, about 23 minutes. The first start downloads ~16 GB of weights into the `sre-gateway-loadtest-cache` Volume; later starts reuse it.
- **CPU containers:** cents per run.
- **Teardown:** `modal run` apps are ephemeral and stop when the command exits, including on Ctrl-C. As a backstop, every server stops itself after 3 hours. Check for leftovers with `modal app list`, and stop them with `modal app stop sre-gateway-loadtest`.

## Known limits, measured rather than fixed here

- **Tracing writes every span to stdout.** `app/observability/tracing.py` uses an unconditional `ConsoleSpanExporter`, about 10 KB and 11 spans per request. On the Pi at 150 rps it moved p99 TTFT from 150 ms (`--no-tracing`) to 394 ms and used 29% more gateway CPU. `--no-tracing` sets `OTEL_SDK_DISABLED=true`.
- **The upstream pool is capped at 100 connections per gateway process.** The provider httpx clients use httpx's default pool. Past that, requests wait in the pool for up to the provider timeout instead of being shed.
- **Breaker, shedding and metrics state is per worker.** With `--workers N` there are N breakers, the effective in-flight limit is N x the configured limit, and `/metrics` shows only the worker that answered the scrape.
