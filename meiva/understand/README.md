# meiva.understand — Multimodal Understanding Primitive

## What it is

`meiva.understand` is the core SDK's single multimodal LLM primitive—asks the model to answer a `prompt` based on given material. `meiva.web.fetch` also uses it internally to 'read' web pages.

## Core API

- `understand(targets: list[dict[str, str | list[str]]], effort=None, max_concurrent=12) → list[str]` — Batch-only. Each target is a dict with `prompt` plus exactly one of `text` / `paths`. Answers come back in input order.
  - `paths`: non-empty list of file paths (relative path resolution same as other file operations) — a single file is a one-element list. Text files are read as UTF-8; images/video/audio/PDF are classified by suffix (the shared `ATTACH_MEDIA_MIME` table, one owner for suffix → type) and sent as the provider-native blocks of the shared attach packing; the per-file size limits (shared 20 MiB ceiling, then the provider's own) and `AttachPolicy.image_dimension_tiers` pixel-dimension limits apply. Every file is sent in ONE model call as separate parts, so the model can compare them (e.g. a design frame plus a page screenshot); the content types present pick that one model ([Routing](#routing)).
  - `text`: material itself (literal string).

There is no single-call form — one question is a one-element list:

```python
[answer] = meiva.understand([{"prompt": "summarize this", "paths": ["notes.md"]}])
```

Targets run with a default ceiling of 12; pass a positive `max_concurrent=N` to choose another in-flight limit. The shared DeepSeek cap queues excess provider calls. Same batch shape as [meiva.web — Web Access](../web/docs/web.md)'s `search` / `fetch`.

## Constraints & Errors
- `TypeError` — `targets` is not a list, or an element is not a dict.
- `ValueError` — a target is missing `prompt`, does not carry exactly one of `text` / `paths`, or `paths` is an empty list.
- `TypeError` — `targets[i]['paths']` is not a list, or an element is not a path string.
- `UnderstandError` — no target got an answer. A target gets none when a `paths` entry does not point to an existing file, a typed provider call failed permanently or exhausted its retries, a file in `paths` is binary, cannot be read as UTF-8, and its extension is not in supported media suffixes, a media file is over a size or image-dimension limit of the chosen model (or an image's dimensions cannot be read), a configured model does not accept its own type (named by its `MODELS.<type>` field), or no configured model accepts every type present.

Validation runs over every target before any model call, so a malformed batch fails before spending tokens. After that a target fails alone: its place in the
returned list holds `[failed] <reason>`, and the other targets keep their answers. Only when
every target failed is `UnderstandError` raised, with the reason of each.
A provider's refusal is reported by its HTTP status and its own `message`. The response body,
which may quote the request, is left out, and every key the call carried is removed.
Unknown model-invocation errors are not retried; the caller sees only that the model operation
failed and the type of the error. Error wording alone never grants provider retry authority.

## Key Dependencies
- [meiva.files — File System](../docs/files.md) — `paths` uses the same path resolution (workspace-relative)
- [Language Model Provider Layer](../../meiva_harness/docs/lm/lm/lm.md) — underlying chat model factory (the model of each content type is `wiring.MODELS`)

## Routing

Each content type has its own model, a constant in `wiring.py` (`MODELS`); the media-type vocabulary is the catalog's `ModelSpec.media_types` (image / pdf / audio / video), and text files count as `text`.

| Type | Model |
|---|---|
| text | `deepseek-flash` |
| image | `deepseek-flash` |
| pdf | `gemini-3.8-flash` |
| audio | `gemini-3.8-flash` |
| video | `gemini-3.8-flash` |

One target (all its `paths`) is one call, decided by `routing.route` from values before any model is built:

1. The set of types present is computed. Every present media type's configured model must declare that type in the catalog; otherwise the call fails naming the setting (a configuration error, not a fallback).
2. The candidates are the configured models of the present types in the order video, audio, pdf, image, text. The first whose catalog `media_types` covers every non-text type present answers; text needs no capability, so an all-text target goes to the text model.
3. When no candidate covers the set, `UnderstandError` names the types and the configured models.

The usage source of the call is `understand` for text and `understand.<type>` (`image`, `pdf`, `audio`, `video`; the richest type present) for media.

## Notes

Without an `effort`, a target runs at the one `wiring.EFFORTS` configures for its richest content type: `max` for text and images, `medium` for PDF, audio and video. A caller that names one chooses the effort while `MODELS` chooses the model, so an effort the model does not have becomes the nearest level it has (`ModelCatalog.effort_for`): the strongest level not above the request, else the weakest. On `deepseek-flash` (`high` / `max`) `low` runs at `high`. The answer then ends with a line such as `[effort: deepseek-flash has no 'low', so it ran at 'high']`. `none` turns thinking off, or selects the lowest level on a Gemini media call.

Each model's provider is picked by its prefix through the same model factory every LLM path uses (`meiva_harness/lm/factory.py`).

Images go as standard `image_url` data-URI blocks, which every provider client decodes (DeepSeek, Gemini, Claude, OpenAI …). PDF, audio and video go as the block the shared packing builds for the model's provider: a `document` block for a Claude model, an inline `media` part for Gemini. Audio and video exist in the catalog only on Gemini models, so only a Gemini model can answer them.

The Gemini-only knob `MEDIA_RESOLUTION` (`high`) applies only when the chosen model is a Gemini model. Media goes inline; a file over a size or image-dimension limit fails its target, naming the path, the model and the limit.

`meiva.understand` and `meiva.self.attach` ([meiva.self — Agent Self](../self/README.md)) are the agent's two ways to use a media file: attach puts the pixels in the agent's own context (it sees them itself, and they stay in the conversation); `understand` has a separate model answer in text and keeps the context small.

## Structure
`meiva/understand/__init__.py` is the namespace function: it validates through `plans.normalize` (no ambient reads), builds this process's `UnderstandDeps` in `wiring.py` (the only place that reads the configured model of each type and the knobs, the model catalog, the bound agent's workspace and output site) and calls `answer.run`. The deps are plain values; `understand_deps_for` takes the configuration and the process facts as arguments, `understand_deps` reads them once. What a target becomes is decided from values: `routing.py` holds the configured model of each type and picks the one model of a target, `content.py` classifies the files read as parts and builds the content blocks that model receives, `calls.py` plans the model call (build options, which configuration is refused before a model is built, how a suffix classifies a file) and `outputs.py` renders the saved copy of an answer and names the files that fall out of the ring. `answer.py` is the shell: it reads the files, builds the planned model through the real provider factory, invokes it and writes the saved files. Tests build the deps with `understand_deps_for`, give files under `tmp_path` and script the models through `llm_override`; the plans are asserted on values.
