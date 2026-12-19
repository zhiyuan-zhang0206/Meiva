# EmbeddingGemma 2 HTTP Provider

`--embedding-backend embeddinggemma` selects the text-only, 768-dimensional provider on the
memory-indexer and memory-search sidecars (the installed plist carries the flag; `gemini`
remains the default). The indexer and search services use HTTP only; neither imports a model
runtime or downloads weights. The inference server is either an external, operator-run service
(the explicit `MEIVA_EMBEDDINGGEMMA_ENDPOINT` launch-environment form) or the
[managed sidecar](#managed-hosting): the `embeddinggemma` host sidecar launched by launchd from
its installed plist, whose argv carries the model path, device, revision, model locator, cache,
bind host, port, optional LiteRT path, `--credentials-file` and `--require-api-key`.

## Configuration and artifact identity

The hosting machine's sidecar argv and every client unit's launch spec must carry the same pinned
values. There is no cluster-wide configuration plane or bootstrap packet; each unit carries its
own launch spec:

- `MEIVA_EMBEDDINGGEMMA_ENDPOINT` (host unit launch environment; `--embedding-url` on the
  memory-indexer sidecar): the full HTTP(S) URL ending in `/v1/embeddings`. URLs carrying
  credentials, a query, or a fragment are rejected.
- `MEIVA_EMBEDDINGGEMMA_MODEL` (host unit launch environment; `--embedding-model` on the
  memory-indexer sidecar; `--model` on the EmbeddingGemma sidecar): the exact model locator the
  server accepts and echoes in its response, for example `/models/pinned-text.litertlm,gpu`.
- `MEIVA_EMBEDDINGGEMMA_REVISION` (host unit launch environment; `--embedding-revision` on the
  memory-indexer and memory-search sidecars; `--revision` on the EmbeddingGemma sidecar): a
  lowercase 64-hex artifact SHA256 or a lowercase 40-hex immutable checkpoint commit. A
  LiteRT/quantized artifact needs its own identity; it must not borrow the identity of different
  reference weights.
- `MEIVA_EMBEDDINGGEMMA_API_KEY`: optional bearer token, kept separate from Gemini's
  credential. It lives in the host credentials file named by `host.json`
  `credentials_file`. The EmbeddingGemma sidecar takes `--credentials-file <absolute path>` and
  reads only this key with the shared strict reader (`base/host/credentials.py`); the
  memory-indexer sidecar takes the same flag for its own keys. The key never appears in argv or
  logs.

The revision is an **operator declaration** that must match the actual served
artifact. The standard embedding response echoes a model locator; it does not
attest the remote weights' hash. The client verifies that echoed locator, response
shape, indices and numerical validity, but does not claim remote artifact
attestation. Pin the service's weights and verify their identity independently.

The semantic fingerprint hashes the revision, retrieval prefixes, 768-dimensional
output and normalization protocol. Endpoint and server-side locator changes do not
change the space when the pinned artifact and protocol stay the same. A changed
artifact, including quantization, needs a new revision and derived index.
Metadata readers (store startup, health and pgvector provisioning) receive this
revision without constructing a provider that can make network or billing calls.

## Managed hosting

The `embeddinggemma` sidecar runs on the hosting machine from its installed launchd plist. The
sidecar's argv is its launch spec, and each client unit's launch environment or argv is its
own. There is no cluster bootstrap packet and no placement setting:
`MEIVA_EMBEDDINGGEMMA_HOST` is a retired subject read by no production process; do not set it.
The former `MEIVA_EMBEDDINGGEMMA_*` `.env` settings are not read either; put each value directly
in the unit's argv or launch environment.

### Launch spec

The `embeddinggemma` sidecar unit (`services.derived.embeddinggemma.daemon`) reads only its argv:

| Argument | Meaning |
|---|---|
| `--model-path` | LiteRT-LM model file |
| `--device` | `cpu` or `gpu`; anything else fails validation at startup |
| `--revision` | The pinned artifact; the lowercase 64-hex SHA256 of the model file |
| `--model` | Exact model locator the server accepts and echoes (opaque label) |
| `--cache-dir` | LiteRT compiled-program and weight caches |
| `--max-input-length` | Maximum tokens per input; longer input is rejected |
| `--bind-host` | Listen address; use `127.0.0.1` when every client is on the hosting machine |
| `--port` | Listen port (for example `9379`) |
| `--litert-path` | Optional directory holding `litert_lm`, appended to the server's `sys.path` |
| `--credentials-file` | Absolute path to the host credentials file named by `host.json`; reads only `MEIVA_EMBEDDINGGEMMA_API_KEY` |
| `--require-api-key` | Fail the start fast when `MEIVA_EMBEDDINGGEMMA_API_KEY` is absent |

The installed plist's `ProgramArguments[0]` is the interpreter that runs the server. **The sidecar
takes `--credentials-file` (and `--require-api-key`); until `host_deploy` renders sidecar units,
the installed plist must carry them.** Client units carry the endpoint, model locator and revision
in their own launch specs: the host unit's launch environment (`MEIVA_EMBEDDINGGEMMA_ENDPOINT`,
`MEIVA_EMBEDDINGGEMMA_MODEL`, `MEIVA_EMBEDDINGGEMMA_REVISION`); the memory-indexer sidecar flags
(`--embedding-backend embeddinggemma`, `--embedding-url`, `--embedding-model`,
`--embedding-revision`, and `--credentials-file` for its API keys); and the memory-search sidecar
flags (`--embedding-backend embeddinggemma`, `--embedding-revision`).

`MEIVA_EMBEDDINGGEMMA_API_KEY` is optional: it lives in the host credentials file named by
`host.json` and never in a unit's environment, argv or logs. When it is set, add
`--credentials-file <absolute path>` and `--require-api-key` to the installed EmbeddingGemma
sidecar plist argv; the server then requires the bearer token.

### Switching `cpu` and `gpu`

Change `--device` in the hosting machine's installed `embeddinggemma` sidecar plist and restart
that sidecar. Only the `--device` argument of the unit changes. The served artifact, the model
locator, the endpoint and the embedding-space fingerprint (which hashes the revision and the retrieval
protocol, never the device, host or locator) are unchanged, so the gateway, the indexer and
memory-search need no change and no index is rebuilt; a different fingerprint would be an HTTP
409 and a forced reindex. The tests pin this: the fingerprint is identical for legacy `,cpu`,
legacy `,gpu`, managed `cpu`, managed `gpu` and a moved host. The probe reads the device from
`/healthz`, so a process left from the other device reads as down.

The two devices run the same artifact but not bit-identical arithmetic: on the reference machine
(RTX 4060 Laptop, WebGPU) GPU vectors differ from CPU vectors by a cosine of about 0.998.
Both stay in one space by the revision contract; a deployment that wants strictly uniform
vectors should re-run the indexer's patrol after a device change.

### The LiteRT-LM runtime stays out of the repository environment

`litert-lm` is not a dependency of the repository and is not installed by `uv sync`. The server
imports it lazily, when it starts, from the interpreter that runs it:

- install `litert-lm`, `fastapi` and `uvicorn` into a dedicated virtualenv and make that
  virtualenv's interpreter the sidecar plist's `ProgramArguments[0]`; or
- keep the checkout's interpreter and pass `--litert-path` with a directory holding the
  `litert_lm` package (for example a `pip install --target` directory). The path is appended
  after the interpreter's own packages.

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
- It has no authentication of its own except an optional bearer token. When
  `MEIVA_EMBEDDINGGEMMA_API_KEY` is set in the host credentials file named by
  `host.json`, the sidecar takes `--credentials-file <absolute path>` and
  `--require-api-key`. The sidecar reads only that key with the shared strict
  credentials reader (0600, owned by the host user, allowlisted name); a missing
  key with `--require-api-key` fails the start fast, and the key never appears in
  argv or logs. **The sidecar takes `--credentials-file` (and `--require-api-key`); until
  `host_deploy` renders sidecar units, the installed plist must carry them.** Semantic recall
  receives the key from the host credentials file, and the memory-indexer sidecar reads its
  keys from its own `--credentials-file`. Prefer `--bind-host` on a private address, or
  `127.0.0.1` when every client is on the hosting machine.
- The supervisor gives the process `SHUTDOWN_CEILING_S` (30 s) to stop. Uvicorn
  spends up to `DRAIN_S` (25 s) draining HTTP handlers. Lifespan teardown then
  waits up to 5 s for the inference worker to finish its active native call
  and close the engine. The supervisor can force-stop the process when the
  30 s window expires.

A macOS hosting machine with the application firewall on prompts for, or blocks, inbound
connections to the interpreter that serves the port; allow it (or bind to loopback when every
client is local) before relying on a remote host there.

### Migrating from a hand-run service

1. Put the model file on the hosting machine, point the sidecar plist's `--model-path` at it,
   and set `--revision` to its SHA256. Install or locate `litert_lm` as above; the plist's
   interpreter and `--litert-path` select it.
2. Write the hosting machine's installed `embeddinggemma` sidecar plist with its full argv
   (`--model-path`, `--device`, `--revision`, `--model`, `--cache-dir`, `--max-input-length`,
   `--bind-host`, `--port`, optional `--litert-path`, and `--credentials-file <absolute path>`
   plus `--require-api-key` when the host credentials file carries the bearer token). Set each
   client unit's launch spec to the same endpoint, model locator and revision.
3. Stop the old unit, then restart the `embeddinggemma` sidecar on the hosting machine. (Both
   bind the same port, so the old unit must stop first; the managed unit's probe also rejects
   an old server that reports a `backend` instead of a `device`.)
4. The `embeddinggemma` unit passes its readiness probe on the hosting machine; memory search
   keeps its index.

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

Each operation makes one HTTP attempt under the configured timeout (`--embed-timeout` on the
memory-indexer sidecar; host semantic recall uses its own three-second bound) cancellation
deadline, including response-body reads.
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
width matches. The normal patrol rebuilds the derived cache. pgvector searches
filter by the configured `embedder`, so old-space rows cannot become candidates
while reconciliation is still in progress. A dimension change retains the
existing pgvector provisioning requirement.

This provider adds no personal-memory indexing, changes no chunking policy, and
retains the existing decision-model rerank step. Local embeddings alone do not
make the whole memory search offline. Resource use, cold load, latency and useful
batch size require measurements of the separately deployed model service.
