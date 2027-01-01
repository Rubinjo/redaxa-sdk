# Quick start

Detect personal data in a string, then replace it with numbered labels using the Redaxa Python SDK.

## 1. Install the SDK

Use `Python 3.12` in a virtual environment. From a source checkout, replace the last command with `python -m pip install .`.

[Download Python](https://www.python.org/downloads/) [View SDK on GitHub](https://github.com/Rubinjo/redaxa-sdk)

~~~sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install redaxa
~~~

## 2. Choose where data runs

| Option | What you need | Where text goes |
| --- | --- | --- |
| Self-hosted | A running recognizer | Your own HTTP service |
| Redaxa Cloud | An API key with text access | The managed API |
| In-process | The `local` extra and a configured engine | Your Python process |

[Run the services](#self-hosting) [Connect to Cloud](#cloud-access)

## 3. Detect and mask

Try this synthetic example once the recognizer or Cloud endpoint is configured.

~~~python
from redaxa import Redaxa

with Redaxa(timeout=30) as client:
    sample = "Reply to demo@example.nl"
    findings = client.detect(sample).entities
    print([(e.label, e.start, e.end) for e in findings])
    print(client.mask(sample, strategy="numbered"))
    # Reply to [EMAIL_1]
~~~

> **Keep input private.** HTTP requests send the entire input to the selected host. Keep findings and exception payloads out of logs. Review output before sharing it.

To stay inside the Python process, use `Redaxa.local(engine)`.

[Run the local example](https://github.com/Rubinjo/redaxa-sdk/blob/main/examples/local.py)

# Self-hosting

Start with just the recognizer for logs and AI. Run these commands from a common parent directory with Git, Docker Compose v2 and Linux containers. Build from the checked-out revisions or substitute pinned images from your own registry.

[Install Git](https://git-scm.com/downloads/) [Install Docker Compose](https://docs.docker.com/compose/install/)

## Start the recognizer

[Recognizer on GitHub](https://github.com/Rubinjo/redaxa-recognizer)

~~~sh
git clone https://github.com/Rubinjo/redaxa-recognizer.git
docker build -t redaxa-recognizer:local redaxa-recognizer
docker run -d --name redaxa-text -p 127.0.0.1:8001:8001 \
  -e REDAXA_CONFIG=/app/regex-only.json redaxa-recognizer:local
curl -fsS http://127.0.0.1:8001/health
~~~

Rules-only mode covers structured values such as Dutch phone numbers and IBANs. Omit `REDAXA_CONFIG` to load the default model for names and other unstructured data. Cache weights, pin a model revision and allow time for first start. The model and runtime may require additional memory.

## Add document processing

[Document processing on GitHub](https://github.com/Rubinjo/redaxa-document-processing)

Start the processing stack separately. Save secrets securely for subsequent starts. Regenerating them against existing volumes can break access.

~~~sh
git clone https://github.com/Rubinjo/redaxa-document-processing.git
cd redaxa-document-processing
umask 077
for key in DB_PASSWORD STORAGE_SECRET BROKER_PASSWORD; do
  printf '%s=%s\n' "$key" "$(openssl rand -hex 24)"
done > .env.local
docker compose --env-file .env.local up --build -d
docker compose --env-file .env.local ps --all
curl -fsS http://127.0.0.1:8000/openapi.json >/dev/null
~~~

Compose runs the API, PostgreSQL, an outbox relay, RabbitMQ, S3-compatible storage, an initializer and a worker. Expect the initializer to exit successfully.

## Add the publisher

Run this from the common parent directory if you want to produce anonymized PDFs. The publisher accepts reviewed PDFs from the SDK. It needs no database, queue, model or storage credentials.

~~~sh
git clone https://github.com/Rubinjo/redaxa-publisher.git
docker compose -f redaxa-publisher/docker-compose.yml up --build -d publisher
curl -fsS http://127.0.0.1:8002/health
export REDAXA_PUBLISHER_URL=http://127.0.0.1:8002
~~~

The API binds to loopback in Compose. Keep it private. When using the SDK against these services, unset `REDAXA_API_KEY` and check that the documents URL points to your own processor.

[Publish a document](#document-publication) [Publisher on GitHub](https://github.com/Rubinjo/redaxa-publisher)

## Configure the services

Set each variable only on the roles that need it.

| Component | Settings |
| --- | --- |
| OCR | Start with `PADDLE_EXTRACTION_MODE=auto` and `PADDLE_RENDER_DPI=144` |
| PostgreSQL | `PGHOST`, `PGDATABASE`, `PGUSER`, `PGPASSWORD` |
| Queue | `BROKER_URL` |
| Storage | `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `S3_BUCKET`, `S3_ENDPOINT_URL` |
| Optional completion callbacks | `WEBHOOK_URL`, `WEBHOOK_SECRET` |

> **Deployment checklist.** Keep unauthenticated services, broker, storage and databases private. Isolate converters, set retention limits and disable access logs with filenames.

# Full document pipeline

[Start the services](#self-hosting)

Place a synthetic PDF named `sample.pdf` next to the script. Office files (DOC, DOCX, PPT, PPTX), EPUB, XPS and OXPS are also supported. Conversion preserves a target PDF for review. OCR extracts content from scans without adding an invisible text layer.

~~~python
import asyncio
from redaxa import Redaxa

async def main():
    with Redaxa() as client:
        doc = await client.documents.extract("sample.pdf", precision="character")
        result = await doc.recognize()
        print(len(result.findings), "findings")
        for finding in result.findings:
            print(finding.label, len(finding.locations), "review locations")
        # Save these identifiers with the review, alongside the exact target PDF.
        job = await client.documents.status(result.job_id)
        target = await client.documents.artifact(job, "target.pdf")

asyncio.run(main())
~~~

Use `await client.documents.sanitize("sample.pdf")` for the combined operation. Character precision increases metadata size. Block precision is the default. Review empty or approximate locations manually.

**Next step** — use the verified target for review. Masking the Markdown leaves the original PDF unchanged.

[Review and publish a PDF](#document-publication) [Resume a job](#documents)

# Document publication

Redaxa Publisher takes the exact PDF a reviewer inspected and a list of rectangles they approved. It returns a separate PDF with those pixels replaced by solid black. The original stays unchanged. Your application decides who can download or release the result.

## Choose where to publish

| Where the PDF is rendered | How to connect | What leaves the client |
| --- | --- | --- |
| Your private HTTP service | Set `REDAXA_PUBLISHER_URL` or pass `publisher_url` to `Redaxa` | The SDK downloads the reviewed PDF and sends it with approved rectangles to your publisher. |
| Redaxa Cloud | Use a key with `documents` access and the original gateway URL | The SDK sends the review as JSON. The gateway retrieves the PDF for the same workspace and actor. |
| Your Python process | Install the publisher library alongside the SDK | Rendering stays local. The SDK still contacts the configured processor to retrieve the target. |

[Self-hosting](#self-hosting) [Cloud access](#cloud-access) [Publication API](#publication-api)

## 1. Review the correct PDF

Start with the `result` returned by `await doc.recognize()` in the [document pipeline](#full-document-pipeline). Retrieve `target.pdf` from that job. The SDK checks its SHA-256 digest on download. Review the converted PDF even if the original was a Word file or slide deck. A later conversion can move the text.

A finding can match a whole line, a word and several characters at once. Select the boxes that cover exactly what you intend to remove. Inspect scanned pages, photos and repeated values. Draw manual rectangles for missing or approximate locations. A Markdown policy does not approve any boxes.

## 2. Record the approved regions

Use **one-based** pages and `[x0, y0, x1, y1]` in points from the top left of the **unrotated visible page**. The y axis points down. Pass SDK anchor boxes directly. If a viewer supplies screen pixels, first undo zoom and rotation and convert to page points.

The example takes locations explicitly selected from this result and any additional rectangles the reviewer drew. Save the review in protected storage with the approved revision. Invalidate it when edits change the decision.

~~~python
from pathlib import Path
from redaxa import PublicationReview, Region

def save_review(result, selected_locations, manual_regions=()):
    approved = [
        Region(page=loc.page, bbox=loc.anchor.bbox)
        for loc in selected_locations
    ]
    review = PublicationReview(
        job_id=result.job_id,
        target_sha256=result.target_sha256,
        regions=[*approved, *manual_regions],
        searchable=True,  # Optional. Omit for image-only output.
    )
    with Path("review.json").open("x", encoding="utf-8") as file:
        file.write(review.model_dump_json())
~~~

For example, `Region(page=2, bbox=(40, 72.5, 176, 93))` covers a rectangle on page two. For a successful `normalize` job, review the PDF manually and use `job.id` and `job.target_sha256` with those rectangles. At least one approved rectangle is required.

## Choose the output

Every mode burns masks into a fresh 144 DPI image of each page, even on digital originals. This removes hidden text, original image streams, scripts, attachments and source metadata. Visible content outside the masks stays visible. File size can increase.

| Review option | What readers can do |
| --- | --- |
| Omit `searchable` or set it to `False` | Read and print the masked page images. This default requires no OCR. |
| Set `searchable=True` | Search, select and copy recognized words. Navigate multi-page files with numbered bookmarks and follow supported internal page links. |

The searchable option runs Dutch and English OCR **after masking**. It excludes words that touch a mask, low-confidence results and unsupported characters. Scans, rotated text and complex layouts can produce mistakes. Some pages may have no text. A request fails if no words survive anywhere in the document.

Only explicit page jumps with a visible link area outside the masks are rebuilt. External URLs, named destinations, original bookmark titles, scripts, editable forms and signatures are discarded. Form appearances can remain visible as pixels. Mask any sensitive values they show.

## 3. Generate the PDF

Once the reviewer confirms their selection, call `save_review(result, selected_locations)` in your review application. Use the resulting `review.json` with the same job and workspace. The following script works for self-hosted HTTP and Cloud. A keyed client always uses the documents gateway. Never send a Cloud key to a private publisher.

~~~python
import asyncio
from pathlib import Path
from redaxa import PublicationReview, Redaxa

async def main():
    review = PublicationReview.model_validate_json(Path("review.json").read_bytes())
    with Redaxa(timeout=90) as client:
        pdf = await client.documents.publish(review)
    with Path("anonymized.pdf").open("xb") as output:
        output.write(pdf)

asyncio.run(main())
~~~

The SDK checks the PDF response and its output digest before returning bytes. The example creates a new file and refuses to overwrite an existing one. Keep the output private until verification is complete.

## Alternative for local rendering

Install the [publisher checkout](https://github.com/Rubinjo/redaxa-publisher) from its parent directory. For the searchable example, run `python -m pip install "./redaxa-publisher[searchable]"` and point `TESSDATA_PREFIX` at a directory containing [Dutch and English model files](https://github.com/tesseract-ocr/tessdata_fast/tree/4.1.0) named `nld.traineddata` and `eng.traineddata`. Official publisher Docker builds include both. For image-only rendering, install `./redaxa-publisher` without extras. Use the same review JSON.

~~~python
from pathlib import Path
from redaxa import Redaxa
from redaxa_publisher import Review, publish_job

async def render_locally():
    review = Review.model_validate_json(Path("review.json").read_bytes())
    with Redaxa(timeout=90) as client:
        return await publish_job(client.documents, review)
~~~

If your application already has the verified bytes, use `redaxa_publisher.publish(target, review, job_id=job.id)` offline. Supply the job ID from the trusted target record.

## 4. Verify before release

- Open the new PDF in a second viewer. Compare page count, orientation, legibility and the edges of every approved region.
- Check extracted text, embedded images, attachments and document properties. Run OCR against the rendered pages to catch visible values outside the masks.
- For searchable exports, search for known visible words and masked values, copy text from several pages, and follow the internal links.
- For archival use, validate each file against PDF/A-2b using [veraPDF](https://docs.verapdf.org/cli/validation/). Self-hosted publishers can require this check by configuring `VERAPDF_JAR`.
- If accessibility is required, review reading order, language, headings, tables and image descriptions separately. The output has no accessibility tags and makes no PDF/UA claim.

> **A digest verifies file identity.** It cannot tell whether a reviewer missed a name or selected the wrong area. If verification fails, withhold the output and correct the review.

[Request format and errors](#publication-api) [Python API](#python-api)

# Classes and policies

Select 1–128 normalized, case-sensitive labels for `detect` and `mask`. Omit `entities` to keep all classes.

| Operation | How selection works |
| --- | --- |
| `detect` | Return findings for the selected classes |
| `mask` | Replace values for the selected classes |
| `guard` | Detect all classes and apply policy rules for the current target |

> **Check the labels.** Unselected classes, unknown names and configured exclusions can leave raw content visible.

## Define a policy

~~~python
from redaxa import Redaxa, Policy, Rule

policy = Policy(policies=(
    Rule(name="stop", targets=("model.input",), entities=("BSN",), action="block"),
    Rule(name="logs", targets=("telemetry",), action="redact"),
))
with Redaxa(policy=policy) as client:
    text = "a@b.nl KvK: 12345678"
    print(client.mask(text, entities=["EMAIL"]))
    safe_log = client.guard(text, target="telemetry").require()
    safe_input = client.guard(text, target="model.input", destination="external").require()
~~~

Never log the input as a fallback. Guard buffered output before display and guard tool input before dispatch. A blocked decision raises `PrivacyViolation` on `require()`. Redaction can miss values split between fields.

## Select document redactions

For document review, keep all findings and select which classes to redact with a document policy. Rules run in order. Here only email and BSN values are removed from the Markdown. The final rule deliberately leaves every other finding visible to reviewers. Omit that rule to mask remaining classes by default.

~~~python
import asyncio
from redaxa import Redaxa, Policy, Rule

policy = Policy(policies=(
    Rule(name="remove", targets=("document",), entities=("EMAIL", "BSN"), action="redact"),
    Rule(name="review", targets=("document",), action="detect"),
))
with Redaxa(policy=policy) as client:
    reviewed = asyncio.run(client.documents.sanitize("sample.pdf"))
    print(len(reviewed.findings))
~~~

## Add a custom class

Install the `local` extra and implement a detector. This example needs no model.

~~~python
import re
from redaxa import Redaxa
from redaxa_recognizer import Recognizer, Settings
from redaxa_recognizer.entities import Entity

class Cases:
    def detect(self, text):
        for m in re.finditer(r"\bCASE-\d{5}\b", text):
            yield Entity(label="CASE_ID", start=m.start(), end=m.end(),
                         value=m.group(), source="custom")

engine = Recognizer(Settings(model=None), extra=[Cases()])
with Redaxa.local(engine) as client:
    assert client.mask("Review CASE-12345") == "Review [CASE_ID]"
~~~

To expose this engine privately, pass it to `redaxa_recognizer.api.create_app(engine)` in your ASGI entrypoint. A JSON config at `REDAXA_CONFIG` can also set `model.labels`, `rules`, `aliases`, `thresholds` and `masking`. This example uses only two rules.

~~~json
{"model":null,"rules":["email","kvk"],"masking":{"strategy":"redact"}}
~~~

# Batches and workspace policies

Pass a list of **1–100 nonempty strings**, at most **250,000 Unicode code points in total**. In-process and HTTP clients enforce the same batch limits. Results follow input order; offsets and numbering restart for each string. Selection and masking options match the single calls. Do not concatenate records or split a sensitive value across records.

~~~python
from redaxa import Redaxa

with Redaxa() as client:
    texts = ["Contact demo@example.nl", "No address"]
    findings = client.detect_batch(texts, entities=["EMAIL"])
    masked = client.mask_batch(texts, "numbered", entities=["EMAIL"])
    decisions = client.guard_batch(texts, target="telemetry", destination="support")
    approved = [d.require() for d in decisions if not d.blocked]
~~~

By default `guard` and `guard_batch` apply **local SDK policy**, even with an API key. HTTP clients call `/v1/detect` or `/v1/detect/batch` once and decide locally. To use the **active workspace policy** instead, configure [Cloud access](#cloud-access) and choose either approach:

~~~python
from redaxa import Redaxa

with Redaxa() as client:
    one = client.managed_guard("demo@example.nl", target="model.input")
    many = client.managed_guard_batch(["demo@example.nl", "OK"], target="telemetry")

with Redaxa(managed_policy=True) as client:
    decision = client.guard("demo@example.nl", target="telemetry", destination="support")
    revision = decision.policy_revision
~~~

The explicit methods ignore any SDK policy. `managed_policy=True` routes `guard` and `guard_batch` (including calls from telemetry integrations) through those methods and rejects a simultaneous `policy=`. Managed calls require a keyed HTTP client, not `Redaxa.local`. They never submit caller rules. The gateway sends the revision in the `X-Redaxa-Policy-Revision` response **header**, not JSON. The SDK copies it to each decision as an optional string. No revision is cached between requests.

The switch does not change `detect`, `mask` or session operations. With `managed_policy=True`, `Document.recognize()` sends the original Markdown once to `POST /v1/guard/document` for a document decision and review spans. This requires text access as well as documents access for extraction. It never falls back to local policy. Recognition, transport or invalid response failures deny the operation (`drop` for telemetry, otherwise `block`) without falling back to another policy. A failed batch response denies the whole batch; normal policy denials apply per item. Invalid arguments raise `ValueError`. Async variants use `adetect_batch`, `amask_batch`, `aguard_batch`, `amanaged_guard` and `amanaged_guard_batch`.

# Observability privacy

Use one protected path per sink. Remove parallel raw exporters, handlers, propagation to parent loggers, debug dumps and callbacks. Configure a trusted recognizer or use `Redaxa.local(engine)` for in-process protection. HTTP sends **original** fields to the configured text service. Guarded content uses `target="telemetry"`; pass a trusted `destination` for matching rules. Detection is imperfect, and `allow` or `detect` rules intentionally retain values.

## Python logging and pipelines

`RedaxaLoggingHandler(client, stream=..., destination="support")` writes JSON lines with just numeric `level` and protected `message` (stderr by default). It interpolates arguments before checking, accepts structured messages, ignores formatters, extras, stack and exception metadata, and leaves the original record unchanged. It does not call the standard error handler on failure. Monitor `handler.dropped`. Logging is synchronous.

~~~sh
redaxa-logs --format jsonl --destination support < events.jsonl > safe.jsonl
redaxa-logs --format text < events.txt > safe.txt
~~~

Use UTF-8 and one complete record per line. Text mode checks each line as plain text; use JSONL for escaped or structured data. Nonempty keys, string leaves and numbers are checked together. Colliding keys, sensitive numbers, unsupported content, malformed JSON, lines over 1,000,000 bytes (including newline), denials and service failures drop the entire record. Structured records must fit one text batch. No raw retry occurs. The CLI reports a drop count on stderr; exit codes are 0 for success, 1 for drops and 2 for fatal errors. Both CLIs accept `--policy path.yaml`, `--local` (requires local model setup) or `--managed-policy` with the Cloud environment. Do not combine managed mode with local settings.

## OpenTelemetry for Python

Install `redaxa[otel]`. Wrap the **only** log and trace exporters in `RedaxaLogExporter` and `RedaxaSpanExporter` from `redaxa.integrations.opentelemetry`. Register them on the application's log and span processors. By default both rebuild records with a trusted fixed service name, timing, trace IDs and selected operational metadata. They omit log bodies, free-form names, scopes, original resources, events, links, status messages and exception data. Treat retained IDs and counts as trusted structural data.

Pass `client=client, include_content=True` to inspect log bodies and the string attributes `gen_ai.input.messages`, `gen_ai.output.messages`, `gen_ai.tool.call.arguments` and `gen_ai.tool.call.result`. JSON objects and arrays are parsed before checking. Unsupported or denied content drops the affected record. Export failures count the affected safe records and return failure. Monitor `dropped_count` and the `redaxa.telemetry.dropped` metric. Shut providers down before closing the policy client.

[Logging example](https://github.com/Rubinjo/redaxa-sdk/blob/main/examples/observability.py) [Trace example](https://github.com/Rubinjo/redaxa-sdk/blob/main/examples/telemetry.py)

## Other languages: local OTLP/HTTP

Run a trusted Collector on a **different** port, then start the SDK sidecar on the same host as your application. It accepts OTLP/HTTP **binary protobuf** at `127.0.0.1:4318` and sends rebuilt records to the corresponding Collector paths. Metadata only is the default. Add `--include-content` to inspect content as above and `--managed-policy` to guard it at the gateway.

~~~sh
python -m pip install 'redaxa[otel]'
redaxa-otlp --service-name support --collector-url http://127.0.0.1:5318
~~~

In the application environment enable the language SDK's OTLP log and trace exporters. Remove signal-specific endpoint overrides.

~~~sh
export OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
export OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318
export OTEL_LOGS_EXPORTER=otlp
export OTEL_TRACES_EXPORTER=otlp
export OTEL_METRICS_EXPORTER=none
~~~

This synchronous, unauthenticated loopback helper is for trusted local workloads, not public ingress. Only `POST /v1/logs` and `/v1/traces` with `application/x-protobuf`, Content-Length and identity or gzip encoding are supported. Limit requests to 4 MiB compressed **and** decoded. No gRPC, OTLP JSON, chunked transfer or metrics. Incoming headers are not forwarded. Use HTTPS outside loopback. Record drops are reported via OTLP partial success; Collector failures return 502. Monitor `RedaxaOTLPServer.dropped` and `failed_requests` or the CLI's shutdown summary. Collector retries can duplicate previously accepted records; no raw spool is kept.

# Cloud access

Create a workspace key and select `text`, `documents` or both. A combined document workflow needs both scopes.

1. Store the key in a secret manager as `REDAXA_API_KEY`.
2. Set both URLs to your trusted gateway base including `/api`, without `/v1`.
3. Replace `YOUR-HOST` with your host and test the connection.

> **Protect your key.** Never embed it in browser code. Use HTTPS outside loopback.

~~~sh
export REDAXA_RECOGNIZER_URL=https://YOUR-HOST/api
export REDAXA_DOCUMENTS_URL="$REDAXA_RECOGNIZER_URL"
python -c 'from redaxa import Redaxa; print(Redaxa().mask("a@b.nl"))'
~~~

When an API key is set, the SDK sends a generic filename with only the supported extension to avoid exposing the original name in logs. Unauthenticated local uploads retain the original filename.

The gateway charges one credit per started 1,000 Unicode code points **across the entire text request** (e.g. a 600 + 400 batch costs one credit; 600 + 401 costs two). Document pricing is unchanged: uploads per started MiB and submitted jobs per document. Status and downloads use the submitting actor and workspace. Rotating invalidates the old key immediately. Unset the key and both URLs before returning to localhost.

For PDF export, use the same actor and workspace that submitted the document job. The operator must enable the publisher on the gateway. A documents key suffices for publication. Add text access to detect entities as well.

[Publish a reviewed PDF](#document-publication)

# HTTP reference

Use the service base directly for local access. On the managed base add `Authorization: Bearer <key>`. JSON is the default except uploads, artifact bodies and direct multipart publication. The self-hosted services expose OpenAPI at `/openapi.json`.

[Recognizer API on localhost](http://127.0.0.1:8001/docs) [Documents API on localhost](http://127.0.0.1:8000/docs)

| Method and path | Request and result |
| --- | --- |
| `POST` `/v1/detect` | `text` and optional `entities`. Returns `entities` with `label`, `start`, `end`, `value`, `source` and optional `confidence`. |
| `POST` `/v1/mask` | Same input and optional `strategy` `label`, `numbered` or `redact`. Returns `text`. |
| `POST` `/v1/detect/batch` | `texts` array, optional `entities`. Returns `results` containing one detect response per text. |
| `POST` `/v1/mask/batch` | `texts` array, optional `entities` and `strategy`. Returns `results` containing one mask response per text. |
| `POST` `/v1/guard` | `text`, SDK `target` and optional `destination` (string or null). Returns `action`, nullable `content`, `entity_counts`, `policy_name` and nullable `reason_code`. |
| `POST` `/v1/guard/batch` | Replace `text` with `texts`. Returns `results` containing one guard decision per text. |
| `POST` `/v1/documents?filename=upload.pdf` | Raw `application/octet-stream`. 201 with `document_id` and `sha256`. |
| `POST` `/v1/jobs` | `document_ids` (1–100 unique UUIDs), `operation` `extract` or `normalize`, `precision` `block` or `character`, optional `notify` (`false` on managed). 202 returns `batch_id` and `jobs` with `job_id` and `document_id`. |
| `GET` `/v1/batches/{id}` | Batch status with `jobs`. |
| `GET` `/v1/jobs/{id}` | `queued`, `running`, `failed` or `succeeded`. Success includes `artifacts` and `target_sha256`. |
| `GET` `/v1/jobs/{id}/artifacts/{name}` | `target.pdf` for normalization or extraction. Extraction also supplies `document.md` and `metadata.json`. |
| `POST` `/v1/jobs/{id}/publish` | [Publication API](#publication-api). Returns a new PDF for a reviewed job. |

The private recognizer also accepts an optional `policy` on guard requests: send the parsed YAML **object**, not a path or YAML string. The managed gateway never accepts caller policy. See [batch limits and workspace policy](#batches-and-workspace-policies).

~~~sh
curl -fsS http://127.0.0.1:8001/v1/mask -H 'Content-Type: application/json' \
  -d '{"text":"demo@example.nl","strategy":"redact"}'
~~~

# Publication API

`POST /v1/jobs/{job_id}/publish` generates one PDF synchronously. Choose the [SDK workflow](#document-publication) for Python applications. Use the requests below when integrating another client.

## Review JSON

Use the approved job UUID and the lowercase SHA-256 of that job’s `target.pdf`. The values below are illustrative. Store only approved geometry in the request. Omit text, labels, notes, filenames, URLs and tenant identifiers.

~~~json
{
  "schema_version": 1,
  "coordinates": "pymupdf-unrotated-crop-points",
  "job_id": "bfdb09e2-50d5-46c9-9822-90e09455f952",
  "target_sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
  "searchable": true,
  "regions": [
    {"page": 1, "bbox": [40, 72.5, 176, 93]}
  ]
}
~~~

The optional `searchable` boolean defaults to `false`. Set it to `true` for OCR and internal navigation as described in [Document publication](#document-publication). Configure OCR on the publisher host only. The SDK and gateway reject an unconfirmed searchable export.

The path and body job IDs must match. Supply 1–10,000 rectangles on pages 1–2,000. Coordinates must be finite and inside the unrotated crop, with `x0 < x1` and `y0 < y1`. A single invalid region rejects the entire request.

## Direct publisher

Set `JOB_ID` to the reviewed job UUID. Send `review.json` as a text field and the exact `target.pdf` as an `application/pdf` file. Do not send an API key. The direct service has no authentication and must stay private.

~~~sh
curl --fail --output anonymized.pdf \
  -F 'review=<review.json' -F 'target=@target.pdf;type=application/pdf' \
  "http://127.0.0.1:8002/v1/jobs/$JOB_ID/publish"
~~~

The direct publisher accepts PDFs up to 256 MiB each for input and output. Use a known Content-Length, a review up to 1 MiB and a total multipart body up to 258 MiB. Rendering is limited to 16 megapixels per page and 300 megapixels in total.

[Publisher OpenAPI on localhost](http://127.0.0.1:8002/docs) [Deployment guide](https://github.com/Rubinjo/redaxa-publisher)

## Managed gateway

Use the [Cloud environment variables](#cloud-access). Send only the JSON review to the gateway. It verifies ownership, the succeeded job and its artifact digest, then supplies the tenant and PDF to the private publisher. The gateway limits both the target and output to 32 MiB. Export returns bytes to the caller. It does not publish to a public URL or change a dossier’s review status.

~~~sh
curl --fail --output anonymized.pdf \
  -H "Authorization: Bearer $REDAXA_API_KEY" \
  -H "Content-Type: application/json" --data-binary @review.json \
  "$REDAXA_DOCUMENTS_URL/v1/jobs/$JOB_ID/publish"
~~~

## Responses and recovery

Success returns `200 application/pdf`, attachment name `anonymized.pdf` and `X-Redaxa-Output-SHA256`. Compare that header to the SHA-256 of the response bytes. Treat a missing or mismatched digest as failure. When requesting search, also require `X-Redaxa-Searchable: true`. This confirms that the document contains recognized text. It gives no guarantee about individual pages or OCR accuracy.

| Response | Action |
| --- | --- |
| 401, 403 or 404 | Check the key, documents scope, job ID, workspace and submitting actor. |
| 409 | Wait for a successful job or retrieve the matching review. Never replace a stale digest to force a match. |
| 411, 413 or 415 | Check Content-Length, file size and the request format for the chosen endpoint. |
| 400 or 422 | Inspect the JSON, page frame, bounds and PDF. Check that the input is readable and unencrypted. The direct service reports `no_searchable_text` for an empty OCR result and `pdfa_validation_failed` for failed archival validation. |
| 502 or 503 | Withhold the output. Check job artifacts, private publisher configuration and service health. On the direct service, check model files for `ocr_unavailable` and Java and veraPDF for `validator_unavailable`. |

# Troubleshooting

| Symptom | What to check |
| --- | --- |
| Connection refused | Check port `8001` for text and `8000` for documents and `8002` for publishing. Use service DNS names inside containers. |
| `401` or `403` | Verify credentials, key scope and workspace membership. |
| `402` | Check the balance and spending limit. |
| `404` | Confirm the submitting user and workspace. |
| `413` or `415` | Check the extension and size. The processor allows 256 MiB and the gateway allows 32 MiB. |
| `422` | Check the 250,000 code point HTTP limit, labels and job fields. Upgrade the recognizer before sending `entities`. |
| `429` or `503` | Back off before retrying. Avoid resubmitting billable jobs blindly. |

## Recover a document job

- **Timeout.** Save the job ID and call `resume(job_id)`. Inspect the relay, queue, worker, storage permissions and model cache.
- **Digest mismatch.** Discard the download and fetch the matching job again. Never publish mismatched artifacts. Treat Markdown as untrusted text.

[Review the pipeline](#full-document-pipeline) [Check the endpoints](#http-reference)
