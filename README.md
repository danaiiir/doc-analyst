# HR Document Analyst — n8n + Gemini 3

An automated pipeline that reads HR documents (complaints, support tickets, onboarding docs, leave requests, performance reviews, policies), analyzes them with Gemini 3 Flash, enriches the result with a Python metadata API, and delivers it to Google Sheets, report files and email.

**Scenario:** HR and ticket summaries.

## How it works

```
incoming_docs/  →  Local File Trigger (polling)
                →  Read file
                →  Metadata API  POST /extract      (PDF / DOCX / TXT → text)
                →  Build Gemini request (prompt + JSON schema)
                →  Gemini 3 Flash  generateContent   (retry loop on 429 / 503)
                →  Parse Gemini response
                →  Metadata API  POST /enrich        (department, sensitivity, routing tag)
                →  Combine results
                    ├─ Is sensitive? → high-priority alert email
                    └─ Google Sheets (Results tab)
                         ├─ JSON + Markdown reports → output_docs/
                         └─ Email notification → move file to incoming_docs/processed/
Any failure → Error Handler workflow → Errors tab + error email
```

## Project structure

| Path | What it is |
|---|---|
| `docker-compose.yml` | n8n 2.38.1 container with folder mounts |
| `metadata_api/main.py` | FastAPI microservice: `/health`, `/categories`, `/extract`, `/sensitivity`, `/enrich` |
| `metadata_api/requirements.txt` | Python dependencies |
| `workflows/` | n8n workflow exports (main pipeline + error handler) |
| `sample_docs/` | 8 fictional HR test documents (PDF, DOCX, TXT) |
| `incoming_docs/` | Drop files here to process them |
| `output_docs/` | Generated JSON and Markdown reports |

## Setup

### 1. Python metadata API

```powershell
cd metadata_api
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
uvicorn main:app --host 0.0.0.0 --port 8010 --reload
```

Check: http://localhost:8010/health → `{"status":"ok"}`. Interactive docs: http://localhost:8010/docs

### 2. n8n

```powershell
docker volume create n8n_data   # first time only
docker compose up -d
```

Open http://localhost:5678.

Notes on `docker-compose.yml`:
- `NODES_EXCLUDE=[]` re-enables the Local File Trigger and Execute Command nodes, which n8n 2.x disables by default.
- `N8N_CONCURRENCY_PRODUCTION_LIMIT=1` processes one file at a time, to stay within Gemini's rate limits.
- `incoming_docs` and `output_docs` are mounted inside `/home/node/.n8n-files`, the only folder n8n 2.x file nodes may access.

### 3. Credentials (n8n → Credentials)

| Credential | Type | Value |
|---|---|---|
| Gemini API Key | Header Auth | Name `x-goog-api-key`, value: key from Google AI Studio |
| Google Sheets account | Google Sheets OAuth2 API | OAuth client from Google Cloud Console |
| Gmail account | Gmail OAuth2 API | Same OAuth client |

Google Cloud setup: enable the Sheets, Drive and Gmail APIs; create an OAuth consent screen (External, add yourself as test user) and a Web OAuth client with redirect URI `http://localhost:5678/rest/oauth2-credential/callback`.

### 4. Google Sheet

Create a spreadsheet with two tabs:

- **Results:** `document_id, filename, file_type, processed_at, classification, department, sentiment, confidence_score, adjusted_confidence, sensitivity, routing_tag, summary, action_items`
- **Errors:** `timestamp, workflow, failed_node, error_message, execution_id, execution_url`

### 5. Import the workflows

1. Import `workflows/HR_Document_Analyst_Error_Handler.json`, select your credentials in its nodes, set the recipient email and spreadsheet, and **Publish** it.
2. Import `workflows/HR_Document_Analyst.json`, do the same for its Gemini, Sheets and Gmail nodes, update the sheet URL in `Send email notification`, set **Settings → Error Workflow** to the error handler, and **Publish**.

## Usage

Copy any file from `sample_docs/` into `incoming_docs/`. Within seconds you get a new row in Google Sheets, `<name>_<id>.json` and `.md` reports in `output_docs/`, a notification email (plus a high-priority alert for confidential or escalated documents), and the file is moved to `incoming_docs/processed/`.

## Metadata API rules (HR scenario)

| Category | Department |
|---|---|
| complaint | Employee Relations |
| support_ticket | HR Service Desk |
| onboarding | People Operations |
| leave_request | HR Administration |
| performance_review | Talent Management |
| policy | HR Compliance |
| other | General HR |

**Sensitivity**
- *confidential*: sensitive keywords (harassment, salary, medical, disciplinary, …), or a complaint or performance review.
- *public*: a policy with no sensitive keywords.
- *internal*: everything else.

**Routing tag**
- *escalate*: red-flag words (harassment, discrimination, retaliation, threat, …), or sensitive keywords with negative sentiment.
- *needs-review*: adjusted confidence below 0.7, or a complaint, ticket or leave request with no identifiable person.
- *auto-approved*: everything else.

**Confidence adjustment:** Gemini's score ±0.1 based on how many of the entity lists (people, organizations, dates, amounts) are filled.

## Deviations from the brief, and why

| Brief | Implementation | Reason |
|---|---|---|
| Model `gemini-3-flash` | `gemini-3-flash-preview` | The exact model ID the API accepts. |
| `{{ $credentials.geminiApiKey }}` in the header | Header Auth credential | That expression is not valid n8n syntax; the credential keeps the key out of the workflow. |
| Document text inserted directly into the JSON body | Request built in a Code node, sent with `JSON.stringify` | Quotes or line breaks in documents would break the hand-written JSON. |
| `temperature: 0.2` | Default (1.0) + `thinkingLevel: low` | Google advises keeping the default for Gemini 3; consistency comes from the schema instead. |
| Categories listed in the prompt only | `responseJsonSchema` with enums | Without it Gemini invented labels like "IT Support / Equipment Issue". |
| Extraction script via Execute Command | `/extract` endpoint in the API | The n8n Docker image has no Python; one service handles all Python work. |

## Test results

All 8 sample documents were classified correctly, and their routing matches the test plan:

| File | Classification | Sensitivity | Routing |
|---|---|---|---|
| 01_complaint_harassment.pdf | complaint | confidential | escalate |
| 02_ticket_payroll_overtime.txt | support_ticket | internal | auto-approved |
| 03_ticket_laptop_access.txt | support_ticket | internal | needs-review |
| 04_onboarding_checklist.docx | onboarding | internal | auto-approved |
| 05_leave_request_december.docx | leave_request | internal | auto-approved |
| 06_performance_improvement_plan.pdf | performance_review | confidential | auto-approved |
| 07_policy_remote_work_2027.pdf | policy | public | auto-approved |
| 08_complaint_coffee_machine.txt | support_ticket / complaint | internal / confidential | auto-approved |

**Observations**
- Gemini's `confidence_score` is almost always 1.0, so routing relies on business rules rather than the model's confidence.
- The same document can get a different category in different runs (the coffee machine file came back as support_ticket and as complaint), so the rules are designed to give a sensible result either way.
- Dropping 8 files at once triggered Gemini 429 rate limits. This was fixed with one-at-a-time processing and a 30-second retry loop.

## Bonus challenges implemented

- **Retry logic:** a 429 or 503 from Gemini waits 30 s and retries, up to 4 extra attempts. Other errors fail immediately and go to the error handler.
- **Sensitivity alerting:** a separate high-priority email for confidential or escalated documents.

## Security

- No API keys or secrets are stored in this repository or in the workflow exports; n8n exports only credential names and IDs.
- File paths passed to the shell (archive step) are single-quote escaped to prevent command injection.
- Do not commit the n8n data volume or its backups: they contain the encryption key together with the stored credentials.
