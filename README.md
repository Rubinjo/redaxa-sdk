# Redaxa Python SDK

Python 3.12 client for Redaxa Recognizer, Document Processing and Publisher. Use it for text
masking, document review and PDF export, policy checks, short-lived pseudonyms, buffered agent
middleware and privacy-conscious OpenTelemetry export.

## Run locally

Keep the `redaxa-recognizer` checkout beside this repository for development.
The uv workspace source points there for tests and the local extra. The base
wheel only needs HTTPX, Pydantic and PyYAML. From this checkout run

```sh
uv sync --locked --all-extras
uv run --locked --all-extras python examples/local.py
uv run --locked --all-extras pytest
uv run --locked --all-extras ruff check src tests examples
uv build
```

For HTTP-only applications install this checkout with `pip install .`. Add extras
as needed, for example `pip install ".[otel,langchain]"`. Install Deep Agents
separately in your application. The `azure` extra installs Microsoft Agent
Framework core. For local inference before the Recognizer is published, install
both projects together with `pip install ../redaxa-recognizer ".[local]"`.
Use `../redaxa-recognizer[model]` instead for full model support.

## Text

```python
from redaxa import Redaxa

with Redaxa() as client:
    text = "Email customer@example.nl"
    print(client.mask(text, strategy="numbered"))
    safe = client.guard(text, target="model.input", destination="external").require()
```

The client defaults to Recognizer on http://127.0.0.1:8001 and Document
Processing on http://127.0.0.1:8000. Override with `recognizer_url` and
`documents_url` or `REDAXA_RECOGNIZER_URL` and `REDAXA_DOCUMENTS_URL`.
Use the same synchronous context manager inside async functions. The async
methods `adetect`, `amask` and `aguard` offload work to threads. Cancellation
does not cancel an in-flight HTTP request or inference.

* `detect(text).entities` contains raw values. Treat results as confidential.
* `mask` forwards the Recognizer's configured masking policy, optionally
  overriding the strategy with `label`, `numbered` or `redact`.
* By default `guard` calls detection once and applies SDK rules independently of the
  service's exclusions and replacements. It returns counts, action, policy
  name and content. Call `require()` to raise `PrivacyViolation` on denial.
  Recognition failures block protected operations and drop telemetry.
* HTTP recognition accepts at most 250,000 Unicode code points. Use
  `Redaxa.local(engine)` for larger texts. The local example uses rules only.
  `Redaxa.local()` needs the model dependencies and weights. Reuse an engine
  per process. Document extraction always uses the document service.

`detect_batch(texts)`, `mask_batch(texts)` and `guard_batch(texts, target=...)`
return ordered lists of the same result types as their single-text counterparts.
Supply 1–100 nonempty strings totaling at most 250,000 Unicode code points.
Each HTTP batch is one request. Async equivalents are `adetect_batch`,
`amask_batch` and `aguard_batch`.

For the active workspace policy use `managed_guard` or `managed_guard_batch`
on a keyed HTTP client. To use it for all guard calls, including telemetry,
construct `Redaxa(managed_policy=True)` with the gateway URL and key configured.
Do not pass a local policy in this mode. An API key alone does **not** switch
policies. [Batch and workspace examples](docs/guide.md#batches-and-workspace-policies)

### Policies

[View the policy file](examples/policy.yaml)

Pass `policy="examples/policy.yaml"` or a typed `Policy`. For each finding
the first matching rule wins. Put denials first. Each rule has a name, targets,
optional destinations and entities (lists or `"*"`), action and optional
strategy. Actions are `allow`, `detect` (both preserve content), `mask`,
`redact`, `block` and `drop`. One denial suppresses the complete string.
Unmatched findings are masked by label, or redacted for telemetry.
Overlapping masked findings form one region. Redaction takes precedence there.
Numbering resets per string. Detection can miss sensitive information.

Targets include `agent.input`, `agent.output`, `model.input`, `model.output`,
`tool.input`, `tool.output`, `document` and `telemetry`. Call `guard` yourself
at `memory.read`, `memory.write`, `retrieval.output`, `vectorstore.write`
and `subagent.input` boundaries. Earlier masking changes what a later rule sees.
Apply mandatory denials at the earliest boundary where the original is visible.

## Documents

```python
async def review(client, path):
    doc = await client.documents.extract(path, precision="character")
    result = await doc.recognize()
    for finding in result.findings:
        for location in finding.locations:
            print(finding.label, location.page, location.anchor.bbox)
    return result.masked_text
```

`await client.documents.sanitize(path)` combines both steps. It returns
policy-processed Markdown and review locations. A permissive policy can retain
sensitive text. Raw Markdown and metadata contain original content and may
include untrusted HTML. All offsets index the original Unicode string, with
exclusive ends. Locations include all intersecting anchor levels and may be
empty or approximate. They are unsuitable as automatic proof of coverage.

For resumable work use `upload(path)`, `submit([upload.document_id])`, save
the returned batch and job IDs, then call `resume(job_id)` for an extraction.
Use `batch(batch_id)` for batch progress. `wait(job_id)` returns a terminal
job including failures. Polling defaults to 300 seconds with a one-second
interval. A timeout does not cancel the job. Avoid blind retries of submissions.
For normalization submit with `operation="normalize"` and use
`artifact(job, "target.pdf")` after success. This checks the PDF's SHA-256.
Uploads and downloaded artifacts are buffered in memory.

### Publish approved rectangles

After review, use `await client.documents.publish(review)` with a
`PublicationReview` containing the job UUID, reviewed target digest and approved
`Region` objects. For private HTTP publishing, set `REDAXA_PUBLISHER_URL` or
`publisher_url`. Keyed clients use the documents gateway. The SDK verifies
the returned PDF digest. Set `searchable=True` on `PublicationReview` for OCR
of masked pages, numbered bookmarks and supported internal page links. The
SDK requires confirmation from the publisher. Image-only output is the default.
The separate publisher library also supports local rendering.

[Review and publish a PDF](docs/guide.md#document-publication) [Publication API](docs/guide.md#publication-api)

## Agent integrations

[Deep Agents documentation](https://docs.langchain.com/oss/python/deepagents/overview) [Microsoft Agent Framework](https://learn.microsoft.com/en-us/agent-framework/overview/)

```python
from deepagents import create_deep_agent
from redaxa.integrations.langchain import RedaxaMiddleware

def build_agent(client, model, tools):
    return create_deep_agent(model=model, tools=tools,
        middleware=[RedaxaMiddleware(client, destination="external")])
```

LangChain and Deep Agents support sync and async model and tool wrappers.
Explicit agent input or output rules enable corresponding state updates.
Model messages include the system message. Tool destinations are tool names.
Tool arguments are inspected before dispatch and results before returning.
The adapter strips auxiliary message metadata and tool artifacts. It rejects
unsupported content, structured responses and tool commands that update state.
Some built-in Deep Agents tools return such commands. A rejected result cannot
undo a side effect. Register protection separately for subagents and stores.

```python
from agent_framework import Agent
from redaxa.integrations.microsoft import middleware, guarded_run

def hosted_agent(client, chat_client):
    return Agent(client=chat_client, middleware=middleware(client))

async def managed_agent(client, send_text, prompt):
    return await guarded_run(client, send_text, prompt)
```

For hosted Microsoft Agent Framework code the middleware covers agent,
chat and function calls. For managed Foundry prompt agents provide an async
function accepting text and returning buffered text. Only the application
boundary is covered. Internal managed calls and storage remain outside it.

Use buffered text only. Microsoft streaming is rejected. LangChain streaming,
callbacks, checkpoints, model-specific options, tool schemas, identifiers,
dictionary keys and independent logging paths are outside these guarantees.
Use trusted structural fields and guard input before invoking an agent when
the framework may persist the initial state. Each text leaf is checked
separately, so matches split across fields may be missed.

## Session pseudonyms

```python
with client.session(tenant_id="acme", session_id="case-7",
                    destinations={"crm"}, ttl=900) as session:
    token = session.pseudonymize("customer@example.nl")
    original = session.restore(token, destination="crm")
```

A session object owns its own random mapping. IDs never reopen an existing
mapping. Restore only trusted fields after authorizing the caller and destination
in your application. Never allow the model to select a destination. Tokens
can be replayed within the same session. Unknown or forged tokens fail closed.
Expiry is checked on access and closing clears the mapping. This is process
memory, with no persistent vault or automatic tool restoration.

## Protect logs and traces

```python
import logging
from redaxa import Redaxa
from redaxa.integrations.logging import RedaxaLoggingHandler

with Redaxa() as client:
    logger = logging.Logger("support")
    logger.addHandler(RedaxaLoggingHandler(client))
    logger.info("Reply to %s", "demo@example.nl")
```

Filter UTF-8 lines with `redaxa-logs --format jsonl` or `redaxa-logs --format text`.
Install `redaxa[otel]` to wrap log exporters with `RedaxaLogExporter`, or run
`redaxa-otlp --service-name support --collector-url http://127.0.0.1:5318`
for applications using OTLP/HTTP protobuf. Both OTel signals default to metadata
only. [Examples and failure behavior](docs/guide.md#observability-privacy)

## OpenTelemetry

[Set up the Collector](https://opentelemetry.io/docs/collector/) [Open the example](examples/telemetry.py)

Install the `otel` extra. The example accepts an
application-owned tracer provider. Pass the returned object to
`Redaxa(telemetry=...)`. It records operations, decisions, findings, errors and
duration. Configure a meter provider in the application to export metrics.
Flush or shut down the provider before closing any client used for export.

Choose a trusted OTLP/HTTP Collector via `COLLECTOR_TRACES_URL` or configure
direct exports using full HTTPS trace URLs including the signal path.

* [LangSmith](https://docs.langchain.com/langsmith/trace-with-opentelemetry)
  uses `LANGSMITH_TRACES_URL` (for example
  `https://api.smith.langchain.com/otel/v1/traces`) and `LANGSMITH_API_KEY`.
* [Datadog](https://docs.datadoghq.com/llm_observability/instrument/otel_instrumentation/)
  uses the site's direct OTLP HTTP trace URL in `DATADOG_TRACES_URL` and
  `DD_API_KEY`. The example sets the LLM Observability header for direct export.

The wrapper rebuilds spans with trace relationships, timing, status code,
a fixed service name and selected operation names, counts and actions. It
removes free-form names, resource metadata, events, links and exceptions.
This reduces vendor-specific UI detail. To inspect selected GenAI message and
tool fields pass `client=client, include_content=True` to `RedaxaSpanExporter`.
This sends those fields to the configured recognizer. Use a trusted backend.
Unsupported or failed content processing drops that span. Other exporters,
native LangSmith callbacks, metrics and separately configured logs bypass the wrapper. Disable
duplicate raw tracing. Use distinct credentials per backend.

## Cloud access

The optional `api_key` argument or `REDAXA_API_KEY` sends a bearer token to
both configured services. Only configure trusted destinations. The SDK
disallows plaintext keyed requests outside loopback and follows no redirects.
Existing local services do not validate keys. Keep the public endpoints behind
an authenticating gateway. The managed gateway can issue random keys,
display each secret once and store a keyed digest, prefix, tenant, scopes and
expiry. The gateway should check revocation, quotas and tenant ownership of
every job and artifact. Keep gateway secrets out of browser bundles. No
website or key issuer is included in this package. See [the guide](docs/guide.md) for setup.

## Publishing documentation

Edit docs/guide.md and the README. Run `python scripts/build_docs.py sdk.json`
from this checkout with Python 3.12. The script checks snippet syntax and reads
the Python AST and example scripts directly. CI uploads the schema-1 bundle
and signals the website after tests pass on main. Set WEBSITE_DISPATCH_TOKEN
only in trusted CI with repository dispatch access to the website. Never put
this credential in the wheel or in client configuration.
