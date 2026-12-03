"""Modal load test: llm-slo-bench -> gateway -> vLLM on one GPU (L40S by default).

Nothing is exposed on a public URL. Each step is a separate bench run at one
fixed rate.

CPU-only runs (smoke, mock_steps) use two containers in LOADTEST_REGION that
talk over Modal's private IPv6 network (i6pn):

    bench     CPU container running the llm-slo-bench release binary
    gateway   CPU container running the published gateway image

The gateway publishes its private address in a Modal Dict once healthy,
samples its container CPU into it every second, and stops when the local
entrypoint sets the run's stop key.

GPU runs (gpu_max, gpu_steps) use one container in LOADTEST_GPU_REGION, the
GpuStack class: vLLM, the gateway (built from this checkout) and the bench run
side by side and talk over localhost. In "eu" the L40S lands on OCI, where CPU
containers never do, so separate containers couldn't reach it over i6pn.

Run every command through Doppler so the Modal token and VLLM_API_KEY come from
there (see loadtest/README.md):

    doppler run -- modal run loadtest/modal_app.py::smoke
    doppler run -- modal run loadtest/modal_app.py::mock_steps --rates 100,200,400,800
    doppler run -- modal run loadtest/modal_app.py::gpu_max
"""

import json
import os
import resource
import socket
import subprocess
import sys
import time
import urllib.request
import uuid
from pathlib import Path

import modal

REPO_ROOT = Path(__file__).resolve().parent.parent
# Modal region name (see modal.com/docs/guide/region-selection). "uk" is the
# broad United Kingdom region; Modal rejects cloud-specific names like "eu-west-2".
REGION = os.environ.get("LOADTEST_REGION", "uk")
# A broad region can span clouds (seen: AWS and Azure in "uk"), i6pn only connects
# containers on the same cloud network, and this workspace can't pin a cloud or a
# narrower region. So the first server's cloud is the anchor: every later container
# checks it at startup and exits if it landed elsewhere, and the run retries it.
PLACEMENT_ATTEMPTS = 8
# The image CI pushes on main: <dockerhub-user>/sre-inference-gateway:<git sha>.
GATEWAY_IMAGE = os.environ.get("LOADTEST_GATEWAY_IMAGE", "")

BENCH_VERSION = "0.1.0"
BENCH_URL = (
    "https://github.com/crypticseeds/llm-slo-bench/releases/download/"
    f"v{BENCH_VERSION}/llm-slo-bench_{BENCH_VERSION}_linux_amd64.tar.gz"
)
BENCH_SHA256 = "3ee68c72ae5db4aefb79aa740fc6f395cad6998b063ee2786732a641678e11d7"

VLLM_VERSION = "0.21.0"  # Same as the 2026-10-18 A10 run.
MODEL = "Qwen/Qwen3-8B"
SERVED_MODEL = "qwen3-8b"
GPU = os.environ.get("LOADTEST_GPU", "L40S")  # Modal GPU type, e.g. L40S, H100, A100-80GB
# Where GPU runs go. "uk" had no L40S or A100-80GB capacity for hours; "eu" had an L40S in 30 s.
GPU_REGION = os.environ.get("LOADTEST_GPU_REGION", "eu")
# CPU and memory *reservations* for the all-in-one GPU container, shared by vLLM,
# the gateway and the bench. They are floors, not limits, and are billed alongside
# the GPU. A saturation run used about 2 cores for vLLM and under 0.5 for the bench;
# each step still reports per-process-tree CPU, so contention stays visible.
STACK_CPU = 6.0
STACK_MEMORY_MB = 16384
STEP_TIMEOUT_S = 15 * 60  # Server-side cap on one step (a step is ~70 s plus queue drain).
GATEWAY_PORT = 8001  # In the GPU container; vLLM has PORT.

GATEWAY_CPU = 4.0
# 4 cores schedule quickly; use 16 for saturation runs with ~1,000 open streams
# so the client stays off the critical path (check the "bench cores" column).
BENCH_CPU = float(os.environ.get("LOADTEST_BENCH_CPU", "4"))
# /metrics lines the bench keeps while sampling vLLM; parsed locally by loadtest.steps.parse_vllm_metrics.
VLLM_SAMPLED = (
    "vllm:num_requests_running",
    "vllm:num_requests_waiting",
    "vllm:kv_cache_usage_perc",
    "vllm:gpu_cache_usage_perc",
    "vllm:generation_tokens_total",
)
PORT = 8000
STARTUP_TIMEOUT_S = 25 * 60  # First vLLM start downloads ~16 GB of weights.
SERVER_LIFETIME_S = 3 * 3600  # Hard cap so a lost client can't leave a GPU running.

if modal.is_local() and not GATEWAY_IMAGE:
    sys.exit("Set LOADTEST_GATEWAY_IMAGE, e.g. <dockerhub-user>/sre-inference-gateway:<git sha>")

# Three apps under one name, because `modal run` builds every image in the app that
# owns the entrypoint. This way CPU-only runs never build the large vLLM image, and
# gpu_check builds neither.
app = modal.App("sre-gateway-loadtest")  # smoke, mock_steps
gpu_app = modal.App("sre-gateway-loadtest")  # gpu_steps, gpu_max, gpu_compare
probe_app = modal.App("sre-gateway-loadtest")  # gpu_check
coord = modal.Dict.from_name("sre-gateway-loadtest", create_if_missing=True)
cache = modal.Volume.from_name("sre-gateway-loadtest-cache", create_if_missing=True)
# Copied from the local environment that `doppler run` populated. Empty in containers.
vllm_secret = modal.Secret.from_local_environ(["VLLM_API_KEY"])

gateway_image = modal.Image.from_registry(
    GATEWAY_IMAGE or "python:3.13-slim",
    # The gateway image runs as UID 10001; Modal's image setup needs root.
    setup_dockerfile_commands=["USER root"],
)
BENCH_INSTALL = [
    f"curl -fsSL -o /tmp/bench.tgz {BENCH_URL}",
    f"echo '{BENCH_SHA256}  /tmp/bench.tgz' | sha256sum -c -",
    "tar -xzf /tmp/bench.tgz -C /usr/local/bin llm-slo-bench",
    "rm /tmp/bench.tgz",
]
bench_image = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install("curl", "ca-certificates")
    .run_commands(*BENCH_INSTALL)
)
gpu_stack_image = (
    modal.Image.debian_slim(python_version="3.12")
    .uv_pip_install(f"vllm[bench]=={VLLM_VERSION}")  # [bench]: pandas etc. for `vllm bench serve`.
    .env({
        "HF_HUB_CACHE": "/cache/huggingface",
        "VLLM_CACHE_ROOT": "/cache/vllm",
        # FlashInfer's top-k/top-p sampler JIT-compiles CUDA at first use and needs
        # nvcc, which this slim image doesn't have. Use vLLM's PyTorch sampler.
        "VLLM_USE_FLASHINFER_SAMPLER": "0",
    })
    .apt_install("curl", "ca-certificates")
    .run_commands(*BENCH_INSTALL)
    # The gateway, built from this checkout: its own Python 3.13 env from uv.lock,
    # separate from vLLM's Python 3.12. The Docker Hub image's venv is tied to
    # that image's Python, so it can't be reused here.
    .uv_pip_install("uv")
    .add_local_file(REPO_ROOT / "pyproject.toml", "/gateway/pyproject.toml", copy=True)
    .add_local_file(REPO_ROOT / "uv.lock", "/gateway/uv.lock", copy=True)
    .run_commands(
        "cd /gateway && UV_PYTHON_INSTALL_DIR=/opt/uv-python "
        "uv sync --frozen --no-dev --no-install-project --python 3.13"
    )
    .add_local_dir(REPO_ROOT / "app", "/gateway/app")
    .add_local_file(REPO_ROOT / "loadtest" / "gateway" / "vllm.yaml", "/gateway/vllm.yaml")
)


# ---------------------------------------------------------------------------
# In-container helpers
# ---------------------------------------------------------------------------


def _private_address() -> str:
    """This container's i6pn address as an http base URL."""
    ip = socket.getaddrinfo("i6pn.modal.local", None, socket.AF_INET6)[0][4][0]
    return f"http://[{ip}]:{PORT}"


def _placement() -> str:
    """Where Modal put this container, for diagnosing i6pn reachability."""
    return f"cloud={os.environ.get('MODAL_CLOUD_PROVIDER', '?')} region={os.environ.get('MODAL_REGION', '?')}"


def _check_reachable(run_id: str, role: str, address: str, timeout_s: float = 60.0) -> None:
    """Fail fast, with both placements, when a server's private address is unreachable."""
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            _http_get(f"{address}/health", timeout=5.0)
            return
        except OSError as exc:
            if time.monotonic() > deadline:
                raise RuntimeError(
                    f"{role} at {address} is unreachable from the bench ({exc}). "
                    f"bench: {_placement()}; {role}: {coord.get(f'{run_id}:{role}:placement', '?')}. "
                    "Both report the same cloud, so this is not a placement split."
                ) from exc
            time.sleep(2)


def _container_cpu_seconds() -> float:
    """User + system CPU of every process in this container (its own PID namespace)."""
    ticks = os.sysconf("SC_CLK_TCK")
    total = 0
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            fields = stat.read_text().rsplit(")", 1)[1].split()
        except (OSError, IndexError):
            continue  # Process exited while scanning.
        total += int(fields[11]) + int(fields[12])  # utime, stime
    return total / ticks


def _tree_cpu_seconds(root_pid: int) -> float:
    """User + system CPU of a process and all its live descendants.

    Separates vLLM, the gateway and the bench when they share one container.
    """
    ticks = os.sysconf("SC_CLK_TCK")
    procs = {}
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            fields = stat.read_text().rsplit(")", 1)[1].split()
        except (OSError, IndexError):
            continue  # Process exited while scanning.
        procs[int(stat.parent.name)] = (int(fields[1]), int(fields[11]) + int(fields[12]))  # ppid, utime+stime
    tree, frontier = {root_pid}, [root_pid]
    while frontier:
        parent = frontier.pop()
        for pid, (ppid, _) in procs.items():
            if ppid == parent and pid not in tree:
                tree.add(pid)
                frontier.append(pid)
    return sum(procs[pid][1] for pid in tree if pid in procs) / ticks


def _http_get(url: str, timeout: float = 5.0) -> str:
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return response.read().decode()


def _wait_healthy(process: subprocess.Popen, health_url: str) -> None:
    """Block until a server answers its health check; fail if it exits or takes too long."""
    deadline = time.monotonic() + STARTUP_TIMEOUT_S
    while True:
        if process.poll() is not None:
            raise RuntimeError(f"exited with code {process.returncode} during startup")
        if time.monotonic() > deadline:
            raise TimeoutError(f"not healthy after {STARTUP_TIMEOUT_S}s")
        try:
            _http_get(health_url)
            return
        except OSError:
            time.sleep(2)


def _vllm_command(max_num_seqs: int, host: str) -> list[str]:
    # vLLM reads VLLM_API_KEY from the environment (a Modal Secret); it never goes on argv.
    return [
        "vllm", "serve", MODEL,
        "--served-model-name", SERVED_MODEL,
        "--host", host,
        "--port", str(PORT),
        "--max-num-seqs", str(max_num_seqs),
        "--max-model-len", "4096",  # Prompts are ~20 tokens and outputs <= 128.
        "--gpu-memory-utilization", "0.92",
        "--enable-prefix-caching",
        "--uvicorn-log-level", "warning",
    ]


def _wait_for_address(run_id: str, role: str) -> str:
    deadline = time.monotonic() + STARTUP_TIMEOUT_S
    while time.monotonic() < deadline:
        if error := coord.get(f"{run_id}:{role}:error"):
            raise RuntimeError(f"{role} failed to start: {error}")
        if address := coord.get(f"{run_id}:{role}:address"):
            return address
        time.sleep(2)
    raise TimeoutError(f"{role} did not become healthy within {STARTUP_TIMEOUT_S}s")


def _cloud() -> str:
    return os.environ.get("MODAL_CLOUD_PROVIDER", "unknown")


def _set_anchor(run_id: str) -> None:
    """The first server records its cloud; every other container must match it."""
    coord[f"{run_id}:anchor_cloud"] = _cloud()


def _matches_anchor(run_id: str, role: str) -> bool:
    """True when this container shares the anchor's cloud. Otherwise record the mismatch."""
    deadline = time.monotonic() + STARTUP_TIMEOUT_S
    while (anchor := coord.get(f"{run_id}:anchor_cloud")) is None:
        if time.monotonic() > deadline:
            raise TimeoutError("the anchor server never recorded its cloud")
        time.sleep(1)
    if _cloud() == anchor:
        return True
    coord[f"{run_id}:{role}:mismatch"] = _cloud()
    print(f"{role} landed on {_cloud()}, the anchor is on {anchor}; exiting for a new placement", flush=True)
    return False


def _serve(run_id: str, role: str, command: list[str], health_path: str, cwd: str | None = None) -> None:
    """Start a server, publish its address once healthy, run until told to stop."""
    process = subprocess.Popen(command, cwd=cwd)
    address = _private_address()
    try:
        _wait_healthy(process, f"http://[::1]:{PORT}{health_path}")
        coord[f"{run_id}:{role}:placement"] = _placement()  # Before the address, so readers see both.
        coord[f"{run_id}:{role}:address"] = address
        print(f"{role} healthy at {address} ({_placement()})", flush=True)

        stop_at = time.monotonic() + SERVER_LIFETIME_S
        while not coord.get(f"{run_id}:stop") and time.monotonic() < stop_at:
            if process.poll() is not None:
                raise RuntimeError(f"exited with code {process.returncode} during the run")
            coord[f"{run_id}:{role}:cpu"] = _container_cpu_seconds()
            time.sleep(1)
    except Exception as exc:
        coord[f"{run_id}:{role}:error"] = str(exc)
        raise
    finally:
        process.terminate()
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()


# ---------------------------------------------------------------------------
# Modal functions
# ---------------------------------------------------------------------------


@gpu_app.cls(
    image=gpu_stack_image,
    gpu=GPU,
    cpu=STACK_CPU,
    memory=STACK_MEMORY_MB,
    region=GPU_REGION,
    volumes={"/cache": cache},
    secrets=[vllm_secret],
    startup_timeout=STARTUP_TIMEOUT_S,  # @enter loads the model; the first start downloads ~16 GB.
    timeout=STEP_TIMEOUT_S,
    # Warm between back-to-back steps, but not idling for long if the client is lost.
    scaledown_window=120,
    max_containers=1,
)
class GpuStack:
    """vLLM, optionally the gateway, and the bench in one GPU container, over localhost."""

    max_num_seqs: int = modal.parameter(default=1024)
    with_gateway: bool = modal.parameter(default=False)
    workers: int = modal.parameter(default=1)
    tracing: bool = modal.parameter(default=False)

    @modal.enter()
    def start(self) -> None:
        self.processes = {"vllm": subprocess.Popen(_vllm_command(self.max_num_seqs, "127.0.0.1"))}
        self.addresses = {"vllm": f"http://127.0.0.1:{PORT}"}
        _wait_healthy(self.processes["vllm"], f"{self.addresses['vllm']}/health")
        if self.with_gateway:
            config = Path("/gateway/vllm.yaml").read_text()
            Path("/gateway/config.yaml").write_text(
                config.replace("__VLLM_BASE_URL__", f"{self.addresses['vllm']}/v1")
            )
            env = dict(os.environ)
            if not self.tracing:
                # The gateway exports every span to stdout (ConsoleSpanExporter), about
                # 10 KB per request. The OTel SDK turns every tracer into a no-op with this.
                env["OTEL_SDK_DISABLED"] = "true"
            self.processes["gateway"] = subprocess.Popen(
                [
                    "/gateway/.venv/bin/python", "-m", "uvicorn", "app.main:app",
                    "--host", "127.0.0.1",
                    "--port", str(GATEWAY_PORT),
                    "--workers", str(self.workers),
                    "--no-access-log",
                    "--log-level", "warning",
                ],
                cwd="/gateway",
                env=env,
            )
            self.addresses["gateway"] = f"http://127.0.0.1:{GATEWAY_PORT}"
            _wait_healthy(self.processes["gateway"], f"{self.addresses['gateway']}/health")
        print(f"stack ready on {_placement()}: {sorted(self.addresses)}", flush=True)

    def _cpu(self) -> dict:
        return {role: _tree_cpu_seconds(process.pid) for role, process in self.processes.items()}

    @modal.method()
    def step(self, target_role: str, config: dict) -> dict:
        for role, process in self.processes.items():
            if process.poll() is not None:
                raise RuntimeError(f"{role} exited with code {process.returncode}")
        result = _bench_step(target_role, config, self.addresses, self._cpu)
        result["placement"] = _placement()
        return result

    @modal.method()
    def vllm_bench(self, rate: float, hold_s: int, prompt: str, max_tokens: int) -> dict:
        """`vllm bench serve` against the same warm vLLM, matched to an llm-slo-bench step.

        Same prompt, same max_completion_tokens, same chat endpoint, no sampling
        overrides (server defaults for both), and evenly spaced arrivals
        (--burstiness inf) like llm-slo-bench's schedule.
        """
        work = Path("/tmp/vllm-bench")
        work.mkdir(exist_ok=True)
        dataset = work / "prompt.jsonl"
        dataset.write_text(json.dumps({"prompt": prompt}) + "\n")
        result_path = work / "result.json"
        result_path.unlink(missing_ok=True)
        command = [
            "vllm", "bench", "serve",
            "--backend", "openai-chat",
            "--base-url", self.addresses["vllm"],
            "--endpoint", "/v1/chat/completions",
            "--model", MODEL,
            "--served-model-name", SERVED_MODEL,
            "--tokenizer", MODEL,
            "--dataset-name", "custom",
            "--dataset-path", str(dataset),
            "--custom-output-len", str(max_tokens),
            # The chat endpoint applies the template; applying it here too would double it.
            "--skip-chat-template",
            "--num-prompts", str(round(rate * hold_s)),
            "--request-rate", str(rate),
            "--burstiness", "inf",
            "--percentile-metrics", "ttft,tpot,itl,e2el",
            "--metric-percentiles", "50,90,99",
            "--save-result",
            "--result-dir", str(work),
            "--result-filename", result_path.name,
        ]
        # vllm bench sends OPENAI_API_KEY as the bearer token.
        env = {**os.environ, "OPENAI_API_KEY": os.environ["VLLM_API_KEY"]}
        result = _run_measured(command, env, work / "stderr.txt", {"vllm": self.addresses["vllm"]}, self._cpu)
        result["result"] = json.loads(result_path.read_text()) if result_path.exists() else None
        result["command"] = command
        return result

    @modal.exit()
    def stop(self) -> None:
        for process in self.processes.values():
            process.terminate()
        for process in self.processes.values():
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()


@app.function(
    image=gateway_image,
    cpu=GATEWAY_CPU,
    memory=8192,
    region=REGION,
    i6pn=True,
    secrets=[vllm_secret],
    timeout=SERVER_LIFETIME_S + STARTUP_TIMEOUT_S,
    single_use_containers=True,  # A placement retry must get a fresh container, not this one.
)
def gateway(run_id: str, config_yaml: str, workers: int, tracing: bool, anchor: bool) -> None:
    if anchor:
        _set_anchor(run_id)
    elif not _matches_anchor(run_id, "gateway"):
        return
    if not tracing:
        # The gateway exports every span to stdout (ConsoleSpanExporter), about
        # 10 KB per request. The OTel SDK turns every tracer into a no-op with this.
        os.environ["OTEL_SDK_DISABLED"] = "true"
    Path("/app/config.yaml").write_text(config_yaml)
    _serve(
        run_id,
        "gateway",
        [
            "/app/.venv/bin/python", "-m", "uvicorn", "app.main:app",
            "--host", "::",
            "--port", str(PORT),
            "--workers", str(workers),
            "--no-access-log",
            "--log-level", "warning",
        ],
        health_path="/health",
        cwd="/app",
    )


@app.function(
    image=bench_image,
    cpu=BENCH_CPU,
    memory=4096,
    region=REGION,
    i6pn=True,
    secrets=[vllm_secret],
    timeout=STARTUP_TIMEOUT_S + 3600,
    single_use_containers=True,  # A placement retry must get a fresh container, not this one.
)
def run_step(run_id: str, target_role: str, config: dict, sample_roles: list[str]) -> dict:
    """Run one llm-slo-bench ramp against a target and collect the evidence."""
    if not _matches_anchor(run_id, "bench"):
        return {"placement_mismatch": _cloud()}
    addresses = {role: _wait_for_address(run_id, role) for role in sample_roles}
    print(f"bench placement: {_placement()}", flush=True)
    for role, address in addresses.items():
        _check_reachable(run_id, role, address)
    # Servers in other containers sample their own CPU into the Dict every second.
    return _bench_step(
        target_role, config, addresses, lambda: {role: coord.get(f"{run_id}:{role}:cpu") for role in addresses}
    )


def _bench_step(target_role: str, config: dict, addresses: dict, cpu_probe) -> dict:
    """Run one llm-slo-bench ramp against addresses[target_role] and collect the evidence.

    cpu_probe() returns cumulative CPU seconds per server role (None when unknown).
    """
    config["target"]["base_url"] = f"{addresses[target_role]}/v1"
    work = Path("/tmp/step")
    work.mkdir(exist_ok=True)
    config_path, summary_path, html_path = work / "config.yaml", work / "summary.json", work / "report.html"
    config_path.write_text(json.dumps(config, indent=2))  # JSON is valid YAML.
    # The gateway ignores client auth, but the bench requires a key env for
    # non-loopback targets. This keeps the vLLM key off the gateway hop.
    env = {**os.environ, "LOADTEST_CLIENT_TOKEN": "loadtest-not-a-secret"}
    result = _run_measured(
        ["llm-slo-bench", "ramp", "--config", str(config_path), "--out", str(summary_path), "--html", str(html_path)],
        env, work / "stderr.txt", addresses, cpu_probe,
    )
    result.update(
        summary=json.loads(summary_path.read_text()) if summary_path.exists() else None,
        html=html_path.read_text() if html_path.exists() else None,
        config=config,
    )
    return result


def _run_measured(command: list[str], env: dict, stderr_path: Path, addresses: dict, cpu_probe) -> dict:
    """Run a load-generator process while sampling vLLM, and measure every side's CPU.

    Shared by llm-slo-bench and `vllm bench serve`, so both are measured the same way.
    """
    target_cpu_before = cpu_probe()
    usage_before = resource.getrusage(resource.RUSAGE_CHILDREN)
    started = time.monotonic()
    vllm_samples = []
    with stderr_path.open("w") as stderr:
        process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=stderr, env=env)
        # Poll vLLM once a second for running/waiting requests, KV cache and
        # generated tokens: concurrency is only visible on the server side.
        while process.poll() is None:
            if "vllm" in addresses:
                try:
                    text = _http_get(f"{addresses['vllm']}/metrics", timeout=2.0)
                    vllm_samples.append("\n".join(line for line in text.splitlines() if line.startswith(VLLM_SAMPLED)))
                except OSError:
                    pass  # A missed sample under load is fine; peaks come from the rest.
            time.sleep(1)
    wall_s = time.monotonic() - started
    usage_after = resource.getrusage(resource.RUSAGE_CHILDREN)
    time.sleep(1.5)  # Let 1 s CPU samples from other containers catch up with the end of the run.
    target_cpu_after = cpu_probe()
    target_cpu_s = {}
    for role, before in target_cpu_before.items():
        after = target_cpu_after.get(role)
        target_cpu_s[role] = None if before is None or after is None else after - before

    metrics = {}
    for role in addresses:
        try:
            metrics[role] = _http_get(f"{addresses[role]}/metrics")
        except OSError as exc:
            metrics[role] = f"# scrape failed: {exc}\n"

    return {
        "exit_code": process.returncode,
        "stderr_tail": "\n".join(stderr_path.read_text().splitlines()[-40:]),
        "vllm_samples": vllm_samples,
        "wall_s": wall_s,
        "bench_cpu_s": (usage_after.ru_utime + usage_after.ru_stime) - (usage_before.ru_utime + usage_before.ru_stime),
        "target_cpu_s": target_cpu_s,
        "metrics": metrics,
    }


# ---------------------------------------------------------------------------
# Local orchestration
# ---------------------------------------------------------------------------

TARGET_ROLES = {"gateway": "gateway", "direct": "vllm"}
API_KEY_ENVS = {"gateway": "LOADTEST_CLIENT_TOKEN", "direct": "VLLM_API_KEY"}


def _wait_for_anchor(run_id: str, role: str, max_wait_s: float) -> None:
    """Wait for the anchor to be scheduled and record its cloud.

    A GPU can queue for a long time when the region has no capacity. Nothing
    else starts until then, so a queued GPU costs nothing.
    """
    started = time.monotonic()
    next_note_s = 300
    while (cloud := coord.get(f"{run_id}:anchor_cloud")) is None:
        if error := coord.get(f"{run_id}:{role}:error"):
            raise RuntimeError(f"{role} failed to start: {error}")
        waited_s = time.monotonic() - started
        if waited_s > max_wait_s:
            raise TimeoutError(f"{role} was not scheduled within {max_wait_s / 60:.0f} min")
        if waited_s >= next_note_s:
            print(f"still waiting for {role} to be scheduled ({waited_s / 60:.0f} min)", flush=True)
            next_note_s += 300
        time.sleep(5)
    print(f"{role} scheduled on {cloud} after {(time.monotonic() - started) / 60:.1f} min", flush=True)


def _start_server(run_id: str, function, kwargs: dict, role: str, follower: bool):
    """Spawn a server. A follower is respawned until it lands on the anchor's cloud."""
    if not follower:
        return function.spawn(run_id, **kwargs)
    for attempt in range(1, PLACEMENT_ATTEMPTS + 1):
        coord.pop(f"{run_id}:{role}:mismatch", None)
        call = function.spawn(run_id, **kwargs)
        deadline = time.monotonic() + 2 * STARTUP_TIMEOUT_S
        while time.monotonic() < deadline:
            if (cloud := coord.get(f"{run_id}:{role}:mismatch")) is not None:
                print(f"{role} attempt {attempt}: landed on {cloud}; retrying", flush=True)
                break
            if coord.get(f"{run_id}:{role}:address") or coord.get(f"{run_id}:{role}:error"):
                return call  # Placed on the anchor's cloud; startup errors surface in run_step.
            time.sleep(2)
        else:
            return call
    raise RuntimeError(f"{role} never landed on the anchor's cloud in {PLACEMENT_ATTEMPTS} attempts")


def _run_step(run_id: str, target_role: str, config: dict, sample_roles: list[str]) -> dict:
    """run_step, retried in a fresh container until the bench shares the anchor's cloud."""
    for attempt in range(1, PLACEMENT_ATTEMPTS + 1):
        result = run_step.remote(run_id, target_role, config, sample_roles)
        if "placement_mismatch" not in result:
            return result
        print(f"bench attempt {attempt}: landed on {result['placement_mismatch']}; retrying", flush=True)
    raise RuntimeError(f"bench never landed on the anchor's cloud in {PLACEMENT_ATTEMPTS} attempts")


def _git_sha() -> str:
    result = subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, capture_output=True, text=True)
    return result.stdout.strip() or "unknown"


def _run(scenario: str, servers: list, targets: list[str], profile: str, options: dict, roles: list[str] | None = None, step_fn=None) -> None:
    sys.path.insert(0, str(REPO_ROOT))
    from loadtest import steps

    rates = steps.parse_rates(options["rates"])
    run_id = f"{scenario}-{uuid.uuid4().hex[:8]}"
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out_dir = Path(options["out"]) if options["out"] else REPO_ROOT / "loadtest" / "runs" / f"{stamp}-{scenario}"
    out_dir.mkdir(parents=True, exist_ok=True)
    sample_roles = roles or sorted({role for _, _, role in servers})
    (out_dir / "run.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "scenario": scenario,
                "started": stamp,
                "region": GPU_REGION if "vllm" in sample_roles else REGION,
                "gateway_image": GATEWAY_IMAGE,
                "local_git_sha": _git_sha(),
                "bench_version": BENCH_VERSION,
                "vllm_version": VLLM_VERSION if "vllm" in sample_roles else None,
                "model": MODEL if "vllm" in sample_roles else None,
                "gpu": GPU if "vllm" in sample_roles else None,
                "gateway_cpu": GATEWAY_CPU,
                "bench_cpu": BENCH_CPU,
                "options": options,
            },
            indent=2,
        )
    )
    print(f"run {run_id} -> {out_dir}", flush=True)

    calls = []
    rows: list[dict] = []
    stopper = steps.EarlyStop(targets, patience=options.get("patience", 2), mode=options.get("stop_on", "slo"))
    try:
        # servers[0] is the anchor; the rest must share its cloud for i6pn to connect them.
        for index, (function, kwargs, role) in enumerate(servers):
            calls.append(_start_server(run_id, function, kwargs, role, follower=index > 0))
            if index == 0:
                _wait_for_anchor(run_id, role, max_wait_s=options.get("anchor_wait_min", 30) * 60)

        def run_one(target_role: str, config: dict) -> dict:
            if step_fn:
                return step_fn(target_role, config)
            return _run_step(run_id, target_role, config, sample_roles)

        # A freshly started server pays one-off costs on its first requests (lazy
        # init, kernel autotuning, cold caches). On the first L40S run that put
        # p99 TTFT at 5.5 s on the first step while p50 was 76 ms. Warm every
        # target at the first rate before anything is scored; the result is kept
        # under warmup-*/ for transparency but never enters the results table.
        if options.get("warmup_s", 0) > 0:
            for target in targets:
                warmup = steps.Step(rate=rates[0], target=target, ramp_s=5, hold_s=options["warmup_s"])
                print(f"warmup {target}: {options['warmup_s']}s at {rates[0]:g} req/s (not scored)", flush=True)
                result = run_one(TARGET_ROLES[target], steps.bench_config(
                    warmup, profile=profile, api_key_env=API_KEY_ENVS[target],
                    max_in_flight=options["max_in_flight"], p99_ttft_ms=options["p99_ttft_ms"],
                ))
                warmup_dir = out_dir / f"warmup-{warmup.name}"
                warmup_dir.mkdir(exist_ok=True)
                (warmup_dir / "bench-stderr.txt").write_text(result["stderr_tail"] + "\n")
                if result["summary"] is not None:
                    (warmup_dir / "summary.json").write_text(json.dumps(result["summary"], indent=2))

        for rate in rates:
            for target in targets:
                if not stopper.active(target):
                    continue
                step = steps.Step(rate=rate, target=target, ramp_s=options["ramp_s"], hold_s=options["hold_s"])
                config = steps.bench_config(
                    step,
                    profile=profile,
                    api_key_env=API_KEY_ENVS[target],
                    max_in_flight=options["max_in_flight"],
                    p99_ttft_ms=options["p99_ttft_ms"],
                )
                print(f"step {step.name}: running", flush=True)
                result = run_one(TARGET_ROLES[target], config)

                step_dir = out_dir / step.name
                step_dir.mkdir(exist_ok=True)
                (step_dir / "config.json").write_text(json.dumps(result["config"], indent=2))
                (step_dir / "bench-stderr.txt").write_text(result["stderr_tail"] + "\n")
                if result["summary"] is not None:
                    (step_dir / "summary.json").write_text(json.dumps(result["summary"], indent=2))
                if result["html"] is not None:
                    (step_dir / "report.html").write_text(result["html"])
                for role, text in result["metrics"].items():
                    (step_dir / f"{role}-metrics.prom").write_text(text)
                result["vllm_samples"] = [steps.parse_vllm_metrics(text) for text in result["vllm_samples"]]
                if result["vllm_samples"]:
                    (step_dir / "vllm-samples.json").write_text(json.dumps(result["vllm_samples"]))

                row = steps.summarize(step, result)
                rows.append(row)
                stopper.record(target, row)
                print(f"step {step.name}: {row['verdict']} (bench exit {row['exit_code']})", flush=True)
                print(result["stderr_tail"], flush=True)
                print(steps.render_table([row]).splitlines()[-1], flush=True)
            if stopper.done():
                print(f"every target missed {stopper.patience} steps in a row ({stopper.mode}); stopping", flush=True)
                break
    finally:
        coord[f"{run_id}:stop"] = True
        for call in calls:
            try:
                call.get(timeout=120)
            except Exception as exc:  # noqa: BLE001 - shutdown is best effort; cancel whatever is left
                print(f"server shutdown: {exc!r}; cancelling", flush=True)
                call.cancel()
        (out_dir / "results.json").write_text(json.dumps(rows, indent=2))
        maxima = {target: steps.max_passing_rate(rows, target) for target in targets}
        peaks = {}
        for target in targets:
            peak = steps.peak_goodput_row(rows, target)
            peaks[target] = None if peak is None else {
                key: peak.get(key)
                for key in ("rate", "goodput_rps", "completion_tokens_per_s", "vllm_running_peak", "ttft_p99_ms")
            }
        footer = f"Highest offered rate passing the SLO: {maxima}\nPeak goodput step: {peaks}\n"
        table = steps.render_table(rows)
        (out_dir / "results.md").write_text(f"{table}\n\n{footer}")
        print(table)
        print(footer)
        print(f"artifacts: {out_dir}")


@probe_app.function(image=modal.Image.debian_slim(python_version="3.12"), gpu=GPU, region=REGION, timeout=120)
def gpu_probe() -> dict:
    """Seconds of GPU time: report where Modal placed the GPU, then exit."""
    smi = subprocess.run(
        ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"], capture_output=True, text=True
    )
    return {"cloud": _cloud(), "region": os.environ.get("MODAL_REGION", "unknown"), "gpu": smi.stdout.strip()}


@probe_app.local_entrypoint()
def gpu_check(wait_min: int = 20):
    """Is LOADTEST_GPU available in LOADTEST_REGION? Queued time costs nothing."""
    started = time.monotonic()
    call = gpu_probe.spawn()
    try:
        result = call.get(timeout=wait_min * 60)
    except (TimeoutError, modal.exception.TimeoutError):
        call.cancel()
        print(f"UNAVAILABLE: no {GPU} in {REGION} within {wait_min} min")
        return
    print(f"AVAILABLE: {GPU} in {REGION} after {(time.monotonic() - started) / 60:.1f} min: {result}")


@app.local_entrypoint()
def smoke(workers: int = 1, tracing: bool = True, out: str = ""):
    """Cheap CPU-only end-to-end check: bench -> gateway (mock providers), 5 rps for 20 s."""
    config_yaml = (REPO_ROOT / "loadtest" / "gateway" / "mock.yaml").read_text()
    _run(
        "smoke",
        servers=[(gateway, {"config_yaml": config_yaml, "workers": workers, "tracing": tracing, "anchor": True}, "gateway")],
        targets=["gateway"],
        profile="mock",
        options=dict(
            rates="5", ramp_s=5, hold_s=20, max_in_flight=100, p99_ttft_ms=250.0,
            workers=workers, tracing=tracing, out=out,
        ),
    )


@app.local_entrypoint()
def mock_steps(
    rates: str = "100,200,400,800,1200,1600",
    workers: int = 1,
    ramp_s: int = 10,
    hold_s: int = 60,
    max_in_flight: int = 4000,
    p99_ttft_ms: float = 250.0,
    tracing: bool = True,
    out: str = "",
):
    """Gateway processing ceiling on the mock lane (no GPU)."""
    config_yaml = (REPO_ROOT / "loadtest" / "gateway" / "mock.yaml").read_text()
    _run(
        "mock-steps",
        servers=[(gateway, {"config_yaml": config_yaml, "workers": workers, "tracing": tracing, "anchor": True}, "gateway")],
        targets=["gateway"],
        profile="mock",
        options=dict(
            rates=rates, ramp_s=ramp_s, hold_s=hold_s, max_in_flight=max_in_flight,
            p99_ttft_ms=p99_ttft_ms, workers=workers, tracing=tracing, out=out,
        ),
    )


@gpu_app.local_entrypoint()
def gpu_steps(
    rates: str = "20,60,90,100",  # Around the L40S ceiling of ~95 req/s; widen for bigger GPUs.
    targets: str = "direct,gateway",
    workers: int = 1,
    max_num_seqs: int = 256,
    ramp_s: int = 10,
    hold_s: int = 60,
    max_in_flight: int = 4000,
    p99_ttft_ms: float = 2000.0,
    tracing: bool = True,
    warmup_s: int = 60,
    max_minutes: int = 30,
    out: str = "",
):
    """Highest req/s within the SLO for vLLM on one GPU, direct and through the gateway."""
    _run_gpu(f"{GPU.lower()}-steps", dict(
        rates=rates, targets=targets, ramp_s=ramp_s, hold_s=hold_s, max_in_flight=max_in_flight,
        p99_ttft_ms=p99_ttft_ms, workers=workers, max_num_seqs=max_num_seqs, tracing=tracing,
        stop_on="slo", patience=2, warmup_s=warmup_s, max_minutes=max_minutes, out=out,
    ))


@gpu_app.local_entrypoint()
def gpu_max(
    rates: str = "40,80,100,120",  # Around the L40S ceiling of ~95 req/s; widen for bigger GPUs.
    targets: str = "direct",
    workers: int = 1,
    max_num_seqs: int = 1024,
    ramp_s: int = 10,
    hold_s: int = 60,
    max_in_flight: int = 8000,
    p99_ttft_ms: float = 2000.0,
    tracing: bool = False,
    patience: int = 2,
    warmup_s: int = 60,
    max_minutes: int = 30,
    out: str = "",
):
    """Push the GPU to saturation: keep raising the rate until goodput stops growing.

    Latency is still recorded and gated per step, but a failed SLO doesn't stop
    the run; only flat goodput or >5% errors for `patience` steps in a row do.
    """
    _run_gpu(f"{GPU.lower()}-max", dict(
        rates=rates, targets=targets, ramp_s=ramp_s, hold_s=hold_s, max_in_flight=max_in_flight,
        p99_ttft_ms=p99_ttft_ms, workers=workers, max_num_seqs=max_num_seqs, tracing=tracing,
        stop_on="saturation", patience=patience, warmup_s=warmup_s, max_minutes=max_minutes, out=out,
    ))


def _within(call, deadline: float):
    """Result of a spawned GPU call, or stop the run once its time budget is spent.

    This is the cost backstop: it covers a hung step and a container that crash-loops
    during startup. Leaving the entrypoint stops the app. It needs a live client;
    server-side, STEP_TIMEOUT_S and the scaledown window apply.
    """
    try:
        return call.get(timeout=max(0.0, deadline - time.monotonic()))
    except (TimeoutError, modal.exception.TimeoutError) as exc:
        call.cancel(terminate_containers=True)
        raise SystemExit(f"stopping: the run's --max-minutes budget or a step timeout was hit ({exc!r})") from exc


@gpu_app.local_entrypoint()
def gpu_compare(
    rates: str = "40,80,100,120",
    hold_s: int = 60,
    warmup_s: int = 60,
    max_num_seqs: int = 1024,
    max_in_flight: int = 8000,
    max_minutes: int = 30,
    out: str = "",
):
    """llm-slo-bench vs `vllm bench serve`, back to back at each rate, on one warm vLLM.

    Both send the same request with evenly spaced arrivals. vLLM's own metrics,
    sampled during each run, are the neutral reference for throughput and
    concurrency. TTFT is defined differently: vllm bench stops the clock at the
    first chunk with `choices`, even an empty one; llm-slo-bench at the first
    non-empty content.
    """
    sys.path.insert(0, str(REPO_ROOT))
    from loadtest import steps

    rate_list = steps.parse_rates(rates)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out_dir = Path(out) if out else REPO_ROOT / "loadtest" / "runs" / f"{stamp}-{GPU.lower()}-compare"
    out_dir.mkdir(parents=True, exist_ok=True)
    profile = steps.PROFILES["vllm"]
    (out_dir / "run.json").write_text(json.dumps({
        "scenario": "compare", "started": stamp, "region": GPU_REGION, "gpu": GPU, "model": MODEL,
        "vllm_version": VLLM_VERSION, "bench_version": BENCH_VERSION, "local_git_sha": _git_sha(),
        "options": dict(rates=rates, hold_s=hold_s, warmup_s=warmup_s, max_num_seqs=max_num_seqs,
                        max_in_flight=max_in_flight),
    }, indent=2))
    print(f"compare -> {out_dir}", flush=True)
    stack = GpuStack(max_num_seqs=max_num_seqs, with_gateway=False, workers=1, tracing=False)
    deadline = time.monotonic() + max_minutes * 60

    def ours(rate: float, ramp_s: int, hold: int) -> dict:
        config = steps.bench_config(
            steps.Step(rate=rate, target="direct", ramp_s=ramp_s, hold_s=hold),
            profile="vllm", api_key_env=API_KEY_ENVS["direct"], max_in_flight=max_in_flight,
            p99_ttft_ms=2000.0,
        )
        return _within(stack.step.spawn("vllm", config), deadline)

    if warmup_s > 0:
        print(f"warmup: {warmup_s}s at {rate_list[0]:g} req/s (not scored)", flush=True)
        warm = ours(rate_list[0], 5, warmup_s)
        if warm["summary"] is not None:
            (out_dir / "warmup-summary.json").write_text(json.dumps(warm["summary"], indent=2))

    rows = []
    for rate in rate_list:
        # A 1 s ramp makes llm-slo-bench hold the rate for hold_s, like vllm bench.
        print(f"rate {rate:g}: llm-slo-bench", flush=True)
        mine = ours(rate, 1, hold_s)
        (out_dir / f"llm-slo-bench-{rate:g}rps.json").write_text(json.dumps(
            {k: mine.get(k) for k in ("exit_code", "stderr_tail", "summary", "config", "wall_s", "bench_cpu_s",
                                      "target_cpu_s")}, indent=2))
        # The container returns raw /metrics lines; parse them like _run does.
        mine["vllm_samples"] = [steps.parse_vllm_metrics(text) for text in mine["vllm_samples"]]
        rows.append(steps.compare_row_ours(rate, mine))
        print(f"rate {rate:g}: vllm bench serve", flush=True)
        theirs = _within(
            stack.vllm_bench.spawn(rate, hold_s, profile["prompt"], profile["max_completion_tokens"]), deadline
        )
        (out_dir / f"vllm-bench-{rate:g}rps.json").write_text(json.dumps(
            {k: theirs.get(k) for k in ("exit_code", "stderr_tail", "result", "command", "wall_s", "bench_cpu_s",
                                        "target_cpu_s")}, indent=2))
        theirs["vllm_samples"] = [steps.parse_vllm_metrics(text) for text in theirs["vllm_samples"]]
        rows.append(steps.compare_row_vllm_bench(rate, theirs))
        # Rewritten after every rate, so a run cut short keeps its table.
        (out_dir / "compare.json").write_text(json.dumps(rows, indent=2))
        (out_dir / "compare.md").write_text(steps.render_compare_table(rows) + "\n")
        print(steps.render_compare_table(rows[-2:]), flush=True)
        if theirs["exit_code"] != 0:
            print(theirs["stderr_tail"], flush=True)

    print(steps.render_compare_table(rows))
    print(f"artifacts: {out_dir}")


def _run_gpu(scenario: str, options: dict) -> None:
    target_list = [target.strip() for target in options["targets"].split(",") if target.strip()]
    unknown = set(target_list) - set(TARGET_ROLES)
    if unknown:
        raise SystemExit(f"unknown targets {sorted(unknown)}; choose from {sorted(TARGET_ROLES)}")
    with_gateway = "gateway" in target_list
    stack = GpuStack(
        max_num_seqs=options["max_num_seqs"],
        with_gateway=with_gateway,
        workers=options["workers"],
        tracing=options["tracing"],
    )
    # Every step runs in the same warm GPU container; the first call waits for
    # Modal to schedule the GPU and for vLLM to load. The budget starts now.
    deadline = time.monotonic() + options["max_minutes"] * 60
    _run(
        scenario,
        servers=[],
        targets=target_list,
        profile="vllm",
        options=options,
        roles=["vllm", "gateway"] if with_gateway else ["vllm"],
        step_fn=lambda target_role, config: _within(stack.step.spawn(target_role, config), deadline),
    )
