# EmbeddingGemma 2 HTTP Provider

`MEIVA_EMBEDDING_BACKEND=embeddinggemma` selects the text-only, 768-dimensional
provider. `gemini` remains the default. The gateway and indexer use HTTP only;
neither imports a model runtime or downloads weights. The inference server is either an
external, operator-run service (the explicit `MEIVA_EMBEDDINGGEMMA_ENDPOINT` form) or the
[managed service](#managed-hosting) that the `embeddinggemma` launchd sidecar runs on one
machine of the cluster.

## Configuration and artifact identity

The gateway and all memory services must start with the same cluster-pinned values. With
[managed hosting](#managed-hosting) the endpoint and model locator may be left unset and are
derived; the explicit form below always wins:

- `MEIVA_EMBEDDINGGEMMA_ENDPOINT`: the full HTTP(S) URL ending in `/v1/embeddings`.
  URLs carrying credentials, a query, or a fragment are rejected.
- `MEIVA_EMBEDDINGGEMMA_MODEL`: the exact model locator the server accepts and
  echoes in its response, for example `/models/pinned-text.litertlm,gpu`.
- `MEIVA_EMBEDDINGGEMMA_REVISION`: a lowercase 64-hex artifact SHA256 or a
  lowercase 40-hex immutable checkpoint commit. A LiteRT/quantized artifact needs
  its own identity; it must not borrow the identity of different reference weights.
- `MEIVA_EMBEDDINGGEMMA_API_KEY`: optional bearer token, kept separate from Gemini's
  credential and excluded from config representations.

The revision is an **operator declaration** that must match the actual served
artifact. The standard embedding response echoes a model locator; it does not
attest the remote weights' hash. The client verifies that echoed locator, response
shape, indices and numerical validity, but does not claim remote artifact
attestation. Pin the service's weights and verify their identity independently.

The semantic fingerprint hashes the revision, retrieval prefixes, 768-dimensional
output and normalization protocol. Endpoint and server-side locator changes do not
change the space when the pinned artifact and protocol stay the same. A changed
artifact, including quantization, needs a new revision and derived index.
Metadata readers (store startup and health) receive this
revision without constructing a provider that can make network or billing calls.

## Managed hosting

The `embeddinggemma` sidecar can run the inference server itself; its plist is
installed outside this repo, and `host_deploy` discovers and reloads the installed
sidecar like any other sidecar. The server daemon takes every setting as a launch
flag (`services.derived.embeddinggemma.config.parse_args`) and does not read
`MEIVA_EMBEDDINGGEMMA_HOST`. With `MEIVA_EMBEDDINGGEMMA_HOST` empty no placement
endpoint is derived; clients need an explicit endpoint and model.

### Placement: one setting names the host

`MEIVA_EMBEDDINGGEMMA_HOST` (cluster-pinned) is the reachable address of the hosting machine,
written exactly as that machine's `MEIVA_MACHINE_HOST`.
`services/derived/embeddinggemma/placement.py` uses it as the placement host for
client endpoint derivation; there is no registry lookup in configuration code:

- **Which machine runs the service.** The sidecar runs on whichever machine has its
  plist installed; no code in this repo starts it or gates it on
  `MEIVA_EMBEDDINGGEMMA_HOST`. A loopback alias (`localhost`, `127.0.0.1`, `::1`) is
  the same address as any other for endpoint derivation (`hosted_here`). The daemon
  validates its own launch flags at start: a revision that is not a 64-hex SHA256,
  an empty path, an unknown device, a non-positive input length or a port out of
  range ends the launch with the validation error.
- **Where clients dial.** `factory.embeddinggemma_config` calls
  `placement.client_target` with its placement arguments: a non-empty placement
  host and no explicit endpoint derive
  `http://<host>:<MEIVA_EMBEDDINGGEMMA_PORT>/v1/embeddings` (default port `9379`);
  when the host is this machine's own address, the host becomes `127.0.0.1`. An
  explicit endpoint always wins. The current `memory_indexer.cli:parse_explicit_launch`
  call passes explicit `--embedding-url`/`--embedding-model`/`--embedding-revision`
  values and no placement host, and the host's semantic memory reads
  `MEIVA_EMBEDDINGGEMMA_ENDPOINT`/`_MODEL`/`_REVISION` from its environment; set
  those explicitly for those clients.
- **Model locator.** With placement values and `MEIVA_EMBEDDINGGEMMA_MODEL` unset,
  `placement.client_target` supplies the device-independent locator
  `embeddinggemma-2`. The server receives its locator as `--model` and accepts
  exactly the locator it is told, including the legacy `<path>,cpu` /
  `<path>,gpu` form, as an opaque label.

### Settings

| Setting | Scope | Default | Meaning |
|---|---|---|---|
| `MEIVA_EMBEDDINGGEMMA_HOST` | cluster | empty (no managed service) | Placement host, as above |
| `MEIVA_EMBEDDINGGEMMA_PORT` | cluster | `9379` | Listen port and derived-endpoint port |
| `MEIVA_EMBEDDINGGEMMA_DEVICE` | host | `cpu` | `cpu` or `gpu`; anything else fails validation at startup |
| `MEIVA_EMBEDDINGGEMMA_MODEL_PATH` | host | `$MEIVA_HOME/embeddinggemma/model.litertlm` | LiteRT-LM model file |
| `MEIVA_EMBEDDINGGEMMA_PYTHON` | host | empty (the checkout's `.venv/bin/python`) | Interpreter that runs the server |
| `MEIVA_EMBEDDINGGEMMA_LITERT_PATH` | host | empty | Directory holding `litert_lm`, appended to the server's `sys.path` |
| `MEIVA_EMBEDDINGGEMMA_CACHE_DIR` | host | `$MEIVA_HOME/embeddinggemma/cache` | LiteRT compiled-program and weight caches |
| `MEIVA_EMBEDDINGGEMMA_BIND_HOST` | host | `0.0.0.0` | Listen address; use `127.0.0.1` on a single machine |
| `MEIVA_EMBEDDINGGEMMA_MAX_INPUT_LENGTH` | host | `8192` | Maximum tokens per input; longer input is rejected |
| `MEIVA_EMBEDDINGGEMMA_REVISION` | cluster | none | The pinned artifact; for the managed server it must be the 64-hex SHA256 of the model file |

The server daemon reads its configuration from launch flags (`--model-path`,
`--device`, `--revision`, `--model`, `--cache-dir`, `--max-input-length`,
`--bind-host`, `--port`, optional `--litert-path`, `--require-api-key`), not these
environment names. The table records the corresponding fields declared in
`base/config/domains/services/runtime.py`.

### Switching `cpu` and `gpu`

Change the `--device` flag in the installed unit and restart the `embeddinggemma`
sidecar there. The served artifact, the model locator, the endpoint and the
embedding-space fingerprint (which hashes the revision and the retrieval protocol,
never the device, host or locator) are unchanged, so the gateway, the indexer and
memory-search need no change and no index is rebuilt; a different fingerprint
would be an HTTP 409 and a forced reindex. The tests pin this: the fingerprint is
identical for legacy `,cpu`, legacy `,gpu`, managed `cpu`, managed `gpu` and a
moved host. `/healthz` reports the running `device`.

The two devices run the same artifact but not bit-identical arithmetic: on the reference machine
(RTX 4060 Laptop, WebGPU) GPU vectors differ from CPU vectors by a cosine of about 0.998.
Both stay in one space by the revision contract; a deployment that wants strictly uniform
vectors should re-run the indexer's patrol after a device change.

### The LiteRT-LM runtime stays out of the repository environment

`litert-lm` is not a dependency of the repository and is not installed by `uv sync`. The server
imports it lazily, when it starts, from the interpreter that runs it:

- install `litert-lm`, `fastapi` and `uvicorn` into a dedicated virtualenv and point
  `MEIVA_EMBEDDINGGEMMA_PYTHON` at its interpreter; or
- keep the checkout's interpreter and set `MEIVA_EMBEDDINGGEMMA_LITERT_PATH` to a directory
  holding the `litert_lm` package (for example a `pip install --target` directory). The path is
  appended after the interpreter's own packages.

A missing runtime fails the start with a message naming both settings. Tests cover backend
selection, the overflow policy and error mapping with an injected runtime, so CI never needs
the package.

### What the server does

- `POST /v1/embeddings` follows the raw-input contract above: no task prefix, `float`
  encoding, `dimensions == 768`, `input_overflow_strategy=ERROR` (an over-long input is HTTP
  400, never truncated), one worker thread and one request at a time. A request naming another
  model locator is HTTP 400.
- `GET /healthz` reports `status`, `model`, `revision`, `device`, `max_input_length`, the
  model's `signature_selection` and `open_ms`. It names no path.
- At startup the server hashes the model file and refuses to serve unless it equals the
  revision, then opens the engine on the chosen device and computes one warm-up embedding
  before it listens. `SIGTERM` runs a graceful shutdown that closes the engine.
- It has no authentication of its own except an optional bearer token.
  `daemon.load_api_key` reads `MEIVA_EMBEDDINGGEMMA_API_KEY` from the process
  environment or else `$MEIVA_HOME/.env`; when a key is present, `/v1/embeddings`
  requires it as a Bearer token. When the unit passes `--require-api-key`,
  `create_app` refuses to start if no key is found. No code in this repo renders
  the sidecar's argv, so the installed unit supplies `--require-api-key`; the key
  itself never appears in the command line or logs. Prefer
  `MEIVA_EMBEDDINGGEMMA_BIND_HOST` on a private address, or `127.0.0.1` when every
  client is on the hosting machine.
- Uvicorn drains HTTP handlers for up to `DRAIN_S` (25 s) on SIGTERM. Lifespan
  teardown then waits at most `SHUTDOWN_CEILING_S - DRAIN_S` (5 s) for the
  inference worker's active native call and `engine.close()`; after that deadline
  the close is reported late and the process continues shutdown.
  `SHUTDOWN_CEILING_S` is 30 s. If the process has not exited, launchd acts per
  the installed unit's `ExitTimeOut`.

A macOS hosting machine with the application firewall on prompts for, or blocks, inbound
connections to the interpreter that serves the port; allow it (or bind to loopback when every
client is local) before relying on a remote host there.

### Migrating from a hand-run service

1. Put the model file at `MEIVA_EMBEDDINGGEMMA_MODEL_PATH` (or point the setting at it) and keep
   `MEIVA_EMBEDDINGGEMMA_REVISION` at its SHA256. Install or locate `litert_lm` as above.
2. On the hosting machine, run `services.derived.embeddinggemma.daemon` with the launch
   flags naming the model path, device, revision, model locator, cache directory,
   max input length, bind host and port (and `--litert-path` when needed). Set
   `MEIVA_EMBEDDINGGEMMA_HOST` to its `MEIVA_MACHINE_HOST` for clients that use
   placement; clients with explicit endpoint/model values keep them, and either way
   the fingerprint is unchanged.
3. Stop the old unit, then restart the `embeddinggemma` sidecar on the hosting machine.
   (Both bind the same port, so the old unit must stop first; the server's `/healthz`
   reports `device`.)
4. The `embeddinggemma` server answers `GET /healthz` after startup; memory search keeps
   its index.

## Raw-input HTTP contract

The supported wire behavior follows
[LiteRT-LM v0.18.0 `openai_embeddings.py`](https://github.com/google-ai-edge/LiteRT-LM/blob/v0.18.0/python/litert_lm_cli/commands/serve/openai_embeddings.py).
That handler sends `input` directly to `compute_embedding_batch`; it does not
add task prefixes. A compatible server must preserve this raw-input behavior.
A server that adds its own prefixes is incompatible with this adapter.

Inference runs on one LiteRT worker. Pending single-input requests (a string
or a one-element list) and multi-input requests each run in arrival order
within their queue. When both queues first contend, a single input runs next.
The queues then alternate while both have work, so a steady stream of single
inputs still leaves slots for batches. A native call already in progress runs
to completion. A client disconnect or handler cancellation removes queued
work. On shutdown the server rejects any work still queued after the HTTP
drain and closes the engine on the same worker, subject to the supervisor's
shutdown ceiling.

The adapter owns the checkpoint model card's two text templates:

- Query: `task: search result | query: {text}`.
- Document: `title: none | text: {text}`.

These templates follow the
[EmbeddingGemma 2 model card](https://ai.google.dev/gemma/docs/embeddinggemma/model_card_2),
which differs from the LiteRT guide's prefix table. Do not prepend a second
template in the server. The request asks for `encoding_format=float`,
`dimensions=768`, `normalize=true` and `insert_special_tokens=true`.
The response must identify the configured model and contain every requested
integer index exactly once. Results are restored to input order. Wrong widths,
non-finite numbers and zero vectors fail the call; valid vectors are L2-normalized
and returned as float32.

Each operation makes one HTTP attempt under the configured
`MEIVA_EMBED_TIMEOUT_SECONDS` cancellation deadline, including response-body reads.
The indexer's patrol retries failed paths; the search caller owns query retries.
This avoids replaying expensive local work inside the request. The provider's
batch budget is exactly one attempt timeout. The indexer's liveness ceiling covers
the larger of that budget and the shared batch-commit budget, plus scheduling
slack; a fast local embedder must not make a legitimate 300-second NumPy commit
look wedged. Synchronous calls require a worker thread without a running event loop;
async queries use native asynchronous HTTP. No remote API billing is emitted for
this local provider.

## Effective input capacity

The model card's 8,192-token window is not proof that a particular server
instance accepts that many tokens. The adapter does not load a tokenizer or
attest the remote runtime's effective `max_input_length`, tokenizer, or truncation
policy. The existing query builder can send up to 2,000 characters, whose token
count depends on the actual text and includes the query prefix and special tokens.
Before deployment acceptance, record the served artifact, tokenizer, effective
input limit, prefix/special-token overhead and truncation policy in the deployment
manifest, and probe the boundary with real inputs. A compatible deployment must
reject over-limit input rather than silently truncate it. The HTTP adapter alone
cannot establish that capacity guarantee; quality/resource experiments must not
claim an 8K serving limit merely from the model card.

## Switching an index safely

The internal NumPy index API uses `/v1` paths, and every operation carries `x-meiva-embedding-space`. The
service rejects a missing or mismatched fingerprint with HTTP 409 before reading
or mutating the index. This includes metadata, deletes and batch writes. Health
probes carry the configured fingerprint too. Legacy unversioned paths do not exist on the new service. New clients get 404
from old services before connecting or writing; old clients get 404 from the new
service. A versioned request without this header fails with 409. Update/restart the gateway, indexer and
memory-search together; a partially updated deployment can be unavailable rather
than comparing or labelling vectors from different spaces.

At startup, a NumPy cache containing another fingerprint is ignored, even if its
width matches. The normal patrol rebuilds the derived cache.

This provider adds no personal-memory indexing, changes no chunking policy, and
retains the existing decision-model rerank step. Local embeddings alone do not
make the whole memory search offline. Resource use, cold load, latency and useful
batch size require measurements of the separately deployed model service.
