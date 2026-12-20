# Twin model access

Twin makes one text-only [Responses request](https://developers.openai.com/api/docs/guides/text) per model step. It sends the instructions and the current, authorized packet to `https://api.openai.com/v1/responses`. There is no Codex process, chat thread, credential discovery, fallback model, redirect, tool execution or automatic retry in this adapter.

## Before enabling a project

1. Choose an OpenAI API project authorized to process the selected data. Check the organization's [billing and available credits](https://developers.openai.com/api/docs/quickstart) and [data controls](https://developers.openai.com/api/docs/guides/your-data). The request sets `store: false`. Abuse monitoring and other retention controls still depend on the project agreement.
2. Give the Twin process its own project key through `MARLOW_TWIN_API_KEY`. Keep it out of commands, chats, configuration committed to Git and shared logs. Select an accessible model that supports [strict structured outputs](https://developers.openai.com/api/docs/guides/structured-outputs). Pin the evaluated snapshot when available. The API project pays for these requests.
3. Use synthetic data for the first call. Confirm the authorized recipient, project and visible sources in an isolated profile before allowing customer or colleague data out of the host. Network access requires a direct TLS route to the API. The default HTTP client ignores ambient proxy and certificate overrides.

### Which text leaves the host

A private review can include the request, the active case facts and **all active project judgments in the owner's view**, including conditions, exceptions, private instructions and reasons. This includes judgments the owner has confirmed from a Feishu source. Disabling `history_to_model` only disables a separate lookup of original teaching text. If enabled, the second request can include up to four short historical excerpts. A guest review uses that guest's own case and the approved conditions, exceptions and wording for that reader.

Structured teaching with separators, memory listings, local search, progress and confirmations work offline. Freeform teaching sends the text to the selected model. Extracting a Feishu passage requires confirmation of the exact excerpt before processing and another approval before saving. Do not enable model review for material that cannot leave the host.

### Verify credentials separately from memory

The optional probe below sends one synthetic request to the **paid API**. Run it from the installed environment with the API key already injected. Set `PROBE_MODEL_ID` to an approved model. The probe prints the result of the check and reports usage. It opens no memory database and sends no messages to colleagues.

```sh
python - <<'PY'
import os
from marlow_twin.provider import ProviderError, Responses

model = os.environ["PROBE_MODEL_ID"]
api = Responses(model, os.environ["MARLOW_TWIN_API_KEY"])
try:
    result = api.complete(
        instructions="Return the input code exactly, preserving leading zeroes.",
        payload={"code": "007"},
        schema={
            "type": "object",
            "properties": {"code": {"type": "string"}},
            "required": ["code"],
            "additionalProperties": False,
        },
    )
except ProviderError as error:
    raise SystemExit(error.code)
finally:
    print("Usage", api.last_usage)
if result != {"code": "007"}:
    raise SystemExit("Unexpected result")
print("Probe passed")
PY
```

## What the adapter checks

- The server receives one JSON-encoded user message with a separate trusted instruction. The host supplies the schema and controls permissions. The JSON subset is closed objects with all fields required, arrays, booleans and strings, including string enums. Unknown schema constraints fail before network access.
- The adapter requires completion, accepts one final assistant message with a single text part and ignores reasoning content. A refusal, tool call, truncated message, malformed JSON, duplicate key or shape mismatch produces no proposal. The caller must independently check semantics, evidence, scope, version and recipient before committing any change.
- Each call allows 192 KiB for the encoded request and 512 KiB for the uncompressed response. These are byte safeguards. The default output budget is 4,096 tokens including [reasoning tokens](https://developers.openai.com/api/docs/guides/reasoning). The host may set 16–16,384. The default HTTP timeout is 45 seconds per operation, configurable to at most 120 seconds. Late response chunks are rejected. Blocking name resolution or network I/O can take longer, so the host must also reject cancelled or superseded turns.
- Read `last_usage` on the calling thread before its next call. It contains the returned model and input, output and total token counts when reported, including for an incomplete result or refusal. Missing usage is unknown. A timeout can still incur a charge.

| Local error code | Operator action |
| --- | --- |
| `config`, `request`, `schema` | Check credentials format, model name, input and closed schema locally. |
| `auth`, `rejected` | Check the API project, model access and supported request fields. |
| `rate_limit`, `upstream`, `transport`, `timeout` | Keep the turn pending for review. Check availability, budget and network before an explicit new attempt. |
| `too_large`, `incomplete` | Narrow the question or adjust the authorized output budget. Preserve all applicable constraints. |
| `refusal`, `malformed`, `output_schema` | Withhold the result. Escalate if needed, without publishing raw provider output. |

## ChatGPT plan access

The [Sign in with ChatGPT preview](https://developers.openai.com/siwc/token-sharing-open-source) documents a separate flow for eligible open-source, locally hosted applications. The application must register a client, persist its own opaque host identifier, collect consent, verify scopes and manage account-bound tokens. [Model discovery and inference](https://developers.openai.com/siwc/token-sharing-open-source/models-and-inference) depend on that account. [Preview HTTP restrictions](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations) require streaming and omit `max_output_tokens`. Paid or remotely hosted products have a separate eligibility process.

This adapter implements the API-key flow only. Do not substitute a ChatGPT or Codex token, assume a personal plan covers team traffic or silently change billing paths.

## Offline checks

Run `scripts/run_tests.sh tests/twin/test_provider.py`. The suite drives a loopback HTTP server with synthetic twenty-record packets and uses a transport double for failures. The successful request body and response fixture were also checked offline against the published [OpenAPI 3.1 document](https://github.com/openai/openai-openapi/blob/a87fd4c77133a1d3142804403c8c277d9bfe85e4/openapi.json), using its `CreateResponse` and `Response` schemas. These checks exercise the wire format. Account access and live model quality require independent validation.

## Context capacity

The default path uses one review request with up to 36 whole judgments and at most 24 KiB of compact JSON. An authorized private review may use a second request for history. If the complete judgments do not fit, the first request instead lists **every** visible condition and exception, without the actions or reasons. Up to 160 such entries must all fit in 24 KiB. Each identifier must occur exactly once in the proposed partition. The host includes sibling conditions together and rechecks the selected entries in the normal full review. The two steps must agree on continuation. That second step cannot request history or initiate a third call.

An incomplete inventory, excess size or missing evidence prevents an automatic answer. No entry is silently truncated to meet these limits. This is a byte and coverage check. The model can still misclassify a condition as unrelated. Validate large projects with subject-matter reviewers. The engine can store and search more material than fits a single review. Use separate project profiles when appropriate.
