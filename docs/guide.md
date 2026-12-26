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

[Start both services](#self-hosting)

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
        # Pass result.masked_text to an authorized reviewer.

asyncio.run(main())
~~~

Use `await client.documents.sanitize("sample.pdf")` for the combined operation. Character precision increases metadata size. Block precision is the default. Review empty or approximate locations manually.

> **Review before publication.** Masked Markdown, an overlay and `target.pdf` do not permanently redact a document. Review the exact target digest, apply approved removals in a separate publisher and independently verify visible pixels, hidden content and metadata.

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

The gateway meters text per started 1,000 Unicode code points, uploads per started MiB and submitted jobs per document. Status and downloads use the submitting actor and workspace. Rotating invalidates the old key immediately. Unset the key and both URLs before returning to localhost.

# HTTP reference

Use the service base directly for local access. On the managed base add `Authorization: Bearer <key>`. JSON is the default except uploads and artifact bodies. The self-hosted services expose OpenAPI at `/openapi.json`.

[Recognizer API on localhost](http://127.0.0.1:8001/docs) [Documents API on localhost](http://127.0.0.1:8000/docs)

| Method and path | Request and result |
| --- | --- |
| `POST` `/v1/detect` | `text` and optional `entities`. Returns `entities` with `label`, `start`, `end`, `value`, `source` and optional `confidence`. |
| `POST` `/v1/mask` | Same input and optional `strategy` `label`, `numbered` or `redact`. Returns `text`. |
| `POST` `/v1/documents?filename=upload.pdf` | Raw `application/octet-stream`. 201 with `document_id` and `sha256`. |
| `POST` `/v1/jobs` | `document_ids` (1–100 unique UUIDs), `operation` `extract` or `normalize`, `precision` `block` or `character`, optional `notify` (`false` on managed). 202 returns `batch_id` and `jobs` with `job_id` and `document_id`. |
| `GET` `/v1/batches/{id}` | Batch status with `jobs`. |
| `GET` `/v1/jobs/{id}` | `queued`, `running`, `failed` or `succeeded`. Success includes `artifacts` and `target_sha256`. |
| `GET` `/v1/jobs/{id}/artifacts/{name}` | `target.pdf` for normalization or extraction. Extraction also supplies `document.md` and `metadata.json`. |

~~~sh
curl -fsS http://127.0.0.1:8001/v1/mask -H 'Content-Type: application/json' \
  -d '{"text":"demo@example.nl","strategy":"redact"}'
~~~

# Troubleshooting

| Symptom | What to check |
| --- | --- |
| Connection refused | Check port `8001` for text and `8000` for documents. Use service DNS names inside containers. |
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
