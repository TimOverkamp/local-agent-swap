# local-agent-swap

OpenAI-compatible proxy that starts local inference servers (llama.cpp, vLLM, any `server.py`)
on demand, one at a time. Inspired by [llama-swap](https://github.com/mostlygeek/llama-swap),
but safe for coding agents: it won't unload a model an agent is still using.

- Starts the model named in a request; unloads it after `ttl` seconds idle.
- Answers `409` instead of swapping while the loaded model is busy or within its `busy_cooldown`.
- Checks free VRAM/RAM before a start and answers `503` if it's too low.
- Stops backends with their whole process tree, so no child keeps holding VRAM.
- Unbuffered SSE streaming; `/v1/models` lists all models without starting any.

## Quickstart

```bash
uv tool install git+https://github.com/TimOverkamp/local-agent-swap   # or: pip install git+...
local-agent-swap --config config.yaml
```

```yaml
# config.yaml
models:
  qwen-coder:
    cmd: llama-server --port ${PORT} -m /path/to/model.gguf -ngl 99
```

Point any OpenAI client at `http://127.0.0.1:8080/v1`. More in [`examples/`](examples/).

## Configuration

Loaded from `--config`, `$LOCAL_AGENT_SWAP_CONFIG` or `./config.yaml`. Unknown keys are errors.

```yaml
server:
  host: 127.0.0.1               # no auth - keep it local or firewalled
  port: 8080
  health_check_timeout: 300     # seconds a model may take to become healthy
  shutdown_timeout: 15          # graceful stop before force-kill

defaults:                       # overridable per model, except the last two
  ttl: 0                        # idle unload in seconds, 0 = never
  busy_cooldown: 90             # protection window after the last request ended
  swap_policy: reject_when_busy # reject_when_busy | reject_always | auto_swap
  min_free_vram_mb: 0
  min_free_ram_mb: 0
  total_vram_mb: 24576          # override the detected VRAM total
  vram_probe_cmd: "..."         # command printing free VRAM in MiB, replaces detection

macros:                         # ${NAME} in cmd, cmd_stop, cwd, env, proxy
  MODELS: /path/to/models

models:
  my-model:
    cmd: llama-server --port ${PORT} -m ${MODELS}/${MODEL_ID}.gguf  # string or list
    cmd_stop: docker stop my-model   # optional; ${PID} and ${PORT} available
    cwd: /path/to/workdir
    env: {CUDA_VISIBLE_DEVICES: "0"}
    proxy: http://127.0.0.1:${PORT}  # default
    upstream_model: real-name        # rewrites "model" in the forwarded request
    aliases: [coder]
    check_endpoint: /health          # default; or "none"
    check_timeout: 600
```

`${PORT}` is a free port picked at each start. A string `cmd` is split shell-style, not run
through a shell (on Windows it is passed as-is).

## Swapping

When model A is loaded and a request for model B arrives, A's `swap_policy` decides:

| A's `swap_policy`            | A busy                  | A idle         |
|------------------------------|-------------------------|----------------|
| `reject_when_busy` (default) | `409`                   | swap           |
| `reject_always`              | `409`                   | `409`          |
| `auto_swap`                  | wait for requests, swap | swap           |

Busy means requests in flight (a stream counts until it ends or the client disconnects), A
still starting, or A's last request ended less than `busy_cooldown` seconds ago. Errors are
OpenAI-shaped, e.g. `{"error": {"message": "...", "type": "conflict_error", "code": "model_busy"}}`
with a `Retry-After` header.

## Endpoints

- `GET /v1/models` - all configured models
- `/v1/*` - forwarded to the model in the JSON body's `model` field
- `GET /health` - the proxy itself
- `GET /status` - loaded model, state, `in_flight`, cooldown/ttl remaining, free RAM/VRAM

## Platform notes

- **Linux**: RAM from `/proc/meminfo`; VRAM from amdgpu sysfs or `nvidia-smi`. Intel: use
  `vram_probe_cmd`. Stop = `cmd_stop` or `SIGTERM` to the process group, then `SIGKILL`.
- **Windows**: RAM via `GlobalMemoryStatusEx`; VRAM (any vendor) from GPU performance counters
  plus the registry total, including VRAM that Windows paged out from idle processes. Stop =
  `cmd_stop`, then `taskkill /F /T`.
- With several GPUs the largest is measured. Unmeasurable values skip the check with a warning.

## Development

```bash
uv run ruff check && uv run pytest
```

Tests use local dummy backends and a fake memory probe; no GPU needed.

## License

MIT
