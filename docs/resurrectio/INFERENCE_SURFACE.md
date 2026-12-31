# Inference entry points and native protocol

The isolated campaign runtime is entered with `python -m harness resurrectio`. Its launcher
selects the Resurrectio CLI before loading the historical harness. The runtime constructs a
native `OllamaClient` for the pinned model, with a shared request lease and an exact-path tool
router. Its run manifest has no provider chain. Discovery, each chat request and every nested
session use that same client interface. The CLI status, cancel, doctor and admission-clear paths
do not call inference.

## Reachability inventory

| Surface | Inference path and disposition |
| --- | --- |
| `harness resurrectio` | Strict manifest CLI and direct native Ollama. Includes the installed console entry point, which can load historical modules before dispatch. No historical provider is invoked by this command. |
| `harness do`, `dispatch`, `dispatch_async` | Historical factory and routing. With `AGY_OLLAMA_ONLY=1` the dispatcher rejects other chains, benchmark substitution, web search and publication, restricts modes, and uses the bootstrap worker. Its legacy verifier is unsuitable for untrusted code. |
| `harness serve`, broker and job queue | Legacy broker forwards queued calls to `dispatch_async`. Bootstrap CLI refuses broker commands. The strict CLI uses its own durable journal and admission. |
| Historical dashboard | The dispatch POST delegates to legacy `dispatch`. Read endpoints expose legacy artifacts/events. The strict runtime exposes status and optional structured events via its own CLI. |
| `harness spec` and programmatic spec | Legacy architect/critic orchestration uses the role factory, including the bootstrap chain gate. The strict task manifest is a different, operator-authored input contract. |
| `harness ask`, `chat`, passthrough and Telegram | Historical CLI parses legacy provider chains and the passthrough runner uses the historical role factory. Bootstrap CLI rejects these commands. No corresponding strict actuator. |
| Standalone `agy-orchestrator` and computer-use adapters | Historical standalone CLI can start multiple provider-specific agents and refuses execution under the bootstrap environment flag. Computer-use also has its own legacy reasoner. Neither is an isolated runtime route. |
| Model sweep, historical calibration and benchmark scripts | Developer entry points. `model_sweep.py` instantiates legacy provider CLIs directly. The historical mock benchmark swaps factory classes. Strict protocol and replay tests instead use real HTTP with a scripted loopback peer. |

The bootstrap environment flag does not sandbox independently invoked legacy Python tools or
scripts. The fully isolated command is the runtime boundary. Legacy entry points remain for
historical regression and rollback.

## Native contract

The strict client requires `GET /api/version`, `GET /api/tags` containing the exact pinned tag,
and `POST /api/show` advertising completion plus tools when the role receives them. It records
the version, advertised capabilities, and tag digest and serving context limit when present.
Discovery proves what the daemon advertises. Actual Flash behavior and remote account access
require the live operator probe.

`POST /api/chat` has bounded native NDJSON framing, an absolute per-request deadline, a
session deadline, separate tool/repair/turn budgets, and a bounded sum of requested output
tokens. Numeric reported usage is tracked independently per field, including unknown values.
The client requests that Ollama preserve the full context. It stops at its own byte bound and
preserves the original task and message history without semantic compaction. Whether the cloud
daemon honors context options and output bounds requires live observation.

The client dispatches complete valid tool batches after a stop frame. It preserves thinking
and assistant content in memory, preserves ordered tool results with native `tool_name` and
`tool_call_id` when available, and records content-free progress and receipt metadata. Native
structured argument objects are accepted. Unknown fragments and malformed completed tool
batches produce bounded protocol repair without effects from the invalid batches. A broken
transport does not replay a turn. Cancellation closes the local connection. Its uncertain-
remote-compute classification is visible to admission. No live remote cancellation was tested.

Native message, tool-call, show and chat structures were checked against Ollama upstream
[`api/types.go`](https://github.com/ollama/ollama/blob/21bd9615e6079ce4325217650ee3537eeef00e16/api/types.go)
and [`server/routes.go`](https://github.com/ollama/ollama/blob/21bd9615e6079ce4325217650ee3537eeef00e16/server/routes.go).

## Local checks

```bash
python -m unittest discover -s tests -p test_resurrectio_ollama_protocol.py -v
python -m unittest discover -s tests -p test_resurrectio_bootstrap.py -v
```

The first suite's nine loopback fixtures passed. The second suite's fourteen existing bootstrap
fixtures passed. These checks establish local protocol, metadata and cancellation behavior.
Real Flash requests, authentication, account limits and remote cancellation are `NOT_RUN`.
