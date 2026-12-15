# local-agent-swap

On-demand, OpenAI-compatible proxy for local inference servers (llama.cpp, vLLM, any Python
`server.py`, ...). It starts a model server on the first request, **never swaps a model away
from a coding agent that is still using it**, checks free **VRAM and RAM** before loading, and
unloads idle models after a TTL.

Inspired by [llama-swap](https://github.com/mostlygeek/llama-swap), built for agents.

## Why not just llama-swap?

llama-swap swaps whenever a request for another model arrives. That is fine for chat, but a
coding agent works in bursts: request, tool call (seconds to minutes), next request. If another
client asks for a different model in that gap, the agent's model is unloaded and its next turn
pays a full cold start - or worse, the two clients thrash the GPU.

local-agent-swap adds:

- **Busy guard** - while requests are in flight, or within `busy_cooldown` seconds after the
  last one finished, a request for a *different* model gets `409 Conflict` instead of
  unloading the active one.
- **Memory preflight** - before starting a model it checks free VRAM/RAM, so a running game,
  ComfyUI or Ollama instance produces a clean `503` instead of an OOM'd backend.
- **Full process-tree stop** - wrappers like `server.py -> engine` are killed as a tree, so no
  orphaned child keeps holding VRAM.

## Features

- OpenAI-compatible: `/v1/models` lists every configured model immediately (nothing needs to
  be running); every other `/v1/*` request is forwarded to the model named in its JSON body.
- True unbuffered streaming (SSE `text/event-stream` passes through chunk by chunk).
- One model loaded at a time; concurrent cold starts of the same model share a single start.
- `ttl` idle unload, per-model overrides for all policies, aliases, `upstream_model` rewrite.
- AMD, NVIDIA and Intel aware VRAM measurement on Linux and Windows, with manual overrides.
- Small: five modules, no database, no UI.

## Quickstart

```bash
# run without installing
uvx local-agent-swap --config config.yaml

# or install the CLI
uv tool install local-agent-swap        # or: pip install local-agent-swap
local-agent-swap --config config.yaml

# from a checkout
uv run local-agent-swap --config examples/minimal.yaml
```

(Until it is published on PyPI, install from git:
`uv tool install git+https://github.com/TimOverkamp/local-agent-swap`.)

Minimal `config.yaml`:

```yaml
models:
  qwen-coder:
    cmd: llama-server --port ${PORT} -m /path/to/model.gguf -ngl 99
```

Point any OpenAI client at `http://127.0.0.1:8080/v1`:

```bash
curl http://127.0.0.1:8080/v1/chat/completions -H 'Content-Type: application/json' \
  -d '{"model": "qwen-coder", "messages": [{"role": "user", "content": "hi"}], "stream": true}'
```

See [`examples/`](examples/) for a multi-backend config.

## Swap behaviour

When model **A** is loaded and a request for model **B** arrives, A's `swap_policy` decides:

| `swap_policy` of A           | A busy\*          | A idle            |
|------------------------------|-------------------|-------------------|
| `reject_when_busy` (default) | `409 model_busy`  | stop A, start B   |
| `reject_always`              | `409 model_busy`  | `409 model_busy`  |
| `auto_swap`                  | wait for A's in-flight requests, then swap | stop A, start B |

\* busy = requests in flight, A still starting, or less than `busy_cooldown` seconds since A's
last request finished. A stream counts as in flight until it ends or the client disconnects.

With `reject_always`, A is only unloaded by its `ttl`. The `409` body is OpenAI-shaped and the
response carries a `Retry-After` header:

```json
{"error": {"message": "model 'coder' is loaded and busy (0 request(s) in flight, 42s busy_cooldown remaining, swap_policy=reject_when_busy); not swapping to 'chat'",
           "type": "conflict_error", "code": "model_busy"}}
```

Before starting a model, free memory is compared against `min_free_vram_mb` /
`min_free_ram_mb`. Right after stopping another model the check is retried for a few seconds,
because drivers release VRAM asynchronously. If memory stays short:

```json
{"error": {"message": "not enough memory to start 'coder': VRAM free 6120 MB < required 20000 MB",
           "type": "service_unavailable_error", "code": "insufficient_resources"}}
```

Other errors: `404 model_not_found`, `400 model_required`, `502 model_start_failed`
(backend exited during startup), `504 model_start_timeout`, `502 upstream_error`.

## Endpoints

| Endpoint      | Description |
|---------------|-------------|
| `GET /v1/models` | All configured models (ids, not aliases) |
| `* /v1/...`   | Forwarded to the model in the JSON body's `model` field (chat, completions, embeddings, ...) |
| `GET /health` | Health of the proxy itself |
| `GET /status` | `model`, `state` (`idle\|starting\|running\|stopping`), `in_flight`, `busy_cooldown_remaining`, `ttl_remaining`, `free_ram_mb`, `free_vram_mb` |

## Configuration reference

The config file comes from `--config <path>`, else `$LOCAL_AGENT_SWAP_CONFIG`, else
`./config.yaml`. Unknown keys are rejected, so typos fail at startup.

```yaml
server:
  host: 127.0.0.1             # default; 0.0.0.0 exposes it to the network (there is no auth)
  port: 8080                  # default
  health_check_timeout: 300   # seconds a model may take to become healthy
  shutdown_timeout: 15        # seconds of graceful stop before the tree is force-killed

defaults:                     # every model inherits these; all but the last two are overridable
  ttl: 0                      # idle seconds before unload, 0 = never
  busy_cooldown: 90           # seconds a model stays protected after its last request ended
  swap_policy: reject_when_busy   # reject_when_busy | reject_always | auto_swap
  min_free_vram_mb: 0         # 0 = no check
  min_free_ram_mb: 0
  total_vram_mb: 24576        # global: VRAM total to use instead of the detected one
  vram_probe_cmd: "..."       # global: command printing free VRAM in MiB (replaces detection)

macros:                       # ${NAME} substitution in cmd, cmd_stop, cwd, env, proxy
  MODELS: /path/to/models

models:
  my-model:                   # the id clients send as "model"
    cmd: llama-server --port ${PORT} -m ${MODELS}/${MODEL_ID}.gguf   # string or list
    cmd_stop: docker stop my-model      # optional graceful stop; ${PID} and ${PORT} available
    cwd: /path/to/workdir
    env: {CUDA_VISIBLE_DEVICES: "0"}
    proxy: http://127.0.0.1:${PORT}     # default; where the backend listens
    upstream_model: real-name           # rewrite the request's "model" field for the backend
    aliases: [coder]
    check_endpoint: /health             # default; any path, or "none" to skip the check
    check_timeout: 600                  # default: server.health_check_timeout
    ttl: 600                            # per-model overrides of the defaults above
    busy_cooldown: 120
    swap_policy: auto_swap
    min_free_vram_mb: 20000
    min_free_ram_mb: 4096
```

Built-in macros: `${PORT}` (a free port chosen at each start), `${MODEL_ID}`, `${PID}` (only in
`cmd_stop`). Unknown macros are a config error.

A string `cmd` is split shell-style on Linux/macOS (no shell is involved - use a list or
`sh -c` for pipes) and passed as a command line on Windows. `vram_probe_cmd` as a string *is*
run through the shell; the first number in its output is used.

## Platform notes

### Linux

- **RAM**: `MemAvailable` from `/proc/meminfo`.
- **VRAM**: AMD (amdgpu) via `/sys/class/drm/card*/device/mem_info_vram_{total,used}` - the
  same source `rocm-smi` reads; NVIDIA via `nvidia-smi`. With several GPUs the largest one is
  used. Intel GPUs have no common sysfs counter: set `vram_probe_cmd`.
- Backends start in their own session; stopping runs `cmd_stop` (if set) or sends `SIGTERM` to
  the whole process group,
  waits `shutdown_timeout`, then `SIGKILL`s whatever is left of the group.

### Windows

- **RAM**: `GlobalMemoryStatusEx` via `ctypes`.
- **VRAM** (any vendor): used memory from the `GPU Adapter Memory` performance counter
  (via the non-localized CIM class, so it works on German/other-language Windows), total from
  the display adapter's `HardwareInformation.qwMemorySize` registry value. One PowerShell call
  per check (~0.5 s). If the total is missing or wrong, set `total_vram_mb`; for full control,
  set `vram_probe_cmd`.
- Used VRAM is `max(DedicatedUsage, TotalCommitted - SharedUsage)`, not just `DedicatedUsage`:
  Windows pages the VRAM of an idle process out to system RAM (observed with Vulkan llama.cpp
  and Ollama on AMD about 40 s after their last request). Task Manager then shows that VRAM
  as free, but the allocations still exist and come back with the next request, so the
  preflight counts them as used. Side effect for such backends: the first request after an
  idle pause pays the page-in (seconds), and system RAM holds the paged-out copy meanwhile.
- Stopping runs `cmd_stop` if set, then always `taskkill /F /T /PID <pid>` to remove the tree.
  Processes that were already orphaned before that (the leader exited but a child lives on)
  are not found by `taskkill /T`; give such backends a `cmd_stop` that stops the child too.

If a VRAM/RAM value cannot be measured, the check is skipped with a warning in the log
(`/status` shows `null`) rather than blocking every start.

## Development

```bash
uv sync
uv run ruff check
uv run pytest
```

The tests start real local dummy backends (`tests/fake_backend.py`, HTTP + SSE) and inject a
fake memory probe, so no GPU is needed.

## License

MIT
