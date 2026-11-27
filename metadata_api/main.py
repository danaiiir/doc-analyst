"""
HR Document Metadata API
------------------------
Microservice for the n8n + Gemini "Intelligent Cloud Document Analyst" project.
Scenario: HR and ticket summaries (employee complaints, support tickets, onboarding docs).

Endpoints
  GET  /health        -> {"status": "ok"}
  GET  /categories    -> HR document categories and the department each routes to
  POST /extract       -> upload a PDF / DOCX / TXT file, get its plain text back
  POST /sensitivity   -> classify text as public / internal / confidential
  POST /enrich        -> take Gemini's JSON output, return enriched metadata

Run (from the metadata_api folder, with the venv active):
  uvicorn main:app --host 0.0.0.0 --port 8010 --reload
"""

import io
import uuid
from datetime import datetime, timezone

import pymupdf as fitz  # PyMuPDF (the old "fitz" import name is deprecated)
from docx import Document
from fastapi import FastAPI, File, HTTPException, UploadFile
from pydantic import BaseModel, Field

app = FastAPI(title="HR Document Metadata API", version="1.0.0")


# ---------------------------------------------------------------------------
# HR domain knowledge
# ---------------------------------------------------------------------------

# Gemini must return one of these keys as "classification".
CATEGORIES = {
    "complaint":          {"department": "Employee Relations",  "description": "Employee grievance or complaint about a colleague, manager or workplace issue"},
    "support_ticket":     {"department": "HR Service Desk",     "description": "Employee request or question raised as a ticket (payroll, access, benefits, equipment)"},
    "onboarding":         {"department": "People Operations",   "description": "New-hire paperwork, onboarding checklists, welcome packs"},
    "leave_request":      {"department": "HR Administration",   "description": "Annual, sick, parental or unpaid leave requests"},
    "performance_review": {"department": "Talent Management",   "description": "Appraisals, performance improvement plans, review notes"},
    "policy":             {"department": "HR Compliance",       "description": "Company policies, handbooks, HR announcements"},
    "other":              {"department": "General HR",          "description": "Anything that does not fit the categories above"},
}

# Words that make a document confidential when they appear in the text or entities.
CONFIDENTIAL_KEYWORDS = [
    "harassment", "discrimination", "bullying", "misconduct", "disciplinary",
    "termination", "dismissal", "grievance", "whistleblow", "retaliation",
    "salary", "compensation", "medical", "sick note", "diagnosis",
    "investigation", "legal action", "lawsuit", "threat",
]

# Words that should push a document straight to a human with high priority.
ESCALATION_KEYWORDS = [
    "harassment", "discrimination", "retaliation", "threat", "violence",
    "unsafe", "whistleblow", "legal action", "lawsuit",
]

# Categories that are confidential by nature, whatever words they contain.
CONFIDENTIAL_CATEGORIES = {"complaint", "performance_review"}

# Categories that can be public when nothing sensitive is found.
PUBLIC_CATEGORIES = {"policy"}

REVIEW_THRESHOLD = 0.7  # below this adjusted confidence -> needs-review

# Categories that only make sense with an identifiable employee behind them.
REQUESTER_CATEGORIES = {"complaint", "support_ticket", "leave_request"}


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

class Entities(BaseModel):
    people: list[str] = Field(default_factory=list)
    organizations: list[str] = Field(default_factory=list)
    dates: list[str] = Field(default_factory=list)
    amounts: list[str] = Field(default_factory=list)


class GeminiResult(BaseModel):
    classification: str
    sentiment: str
    confidence_score: float = Field(ge=0.0, le=1.0)
    entities: Entities = Field(default_factory=Entities)
    summary: str = ""
    action_items: list[str] = Field(default_factory=list)


class SensitivityRequest(BaseModel):
    text: str
    classification: str | None = None


# ---------------------------------------------------------------------------
# Logic
# ---------------------------------------------------------------------------

def find_keywords(text: str, keywords: list[str]) -> list[str]:
    lowered = text.lower()
    return [k for k in keywords if k in lowered]


def classify_sensitivity(text: str, classification: str | None = None) -> dict:
    matched = find_keywords(text, CONFIDENTIAL_KEYWORDS)
    category = (classification or "").lower()

    if matched or category in CONFIDENTIAL_CATEGORIES:
        level = "confidential"
        reason = (f"matched keywords: {', '.join(matched)}" if matched
                  else f"category '{category}' is confidential by default")
    elif category in PUBLIC_CATEGORIES:
        level = "public"
        reason = f"category '{category}' with no sensitive keywords"
    else:
        level = "internal"
        reason = "no sensitive keywords found"

    return {"sensitivity": level, "matched_keywords": matched, "reason": reason}


def entity_completeness(entities: Entities) -> float:
    """Share of entity lists (people, orgs, dates, amounts) that are non-empty."""
    lists = [entities.people, entities.organizations, entities.dates, entities.amounts]
    return sum(1 for lst in lists if lst) / len(lists)


def adjust_confidence(score: float, completeness: float) -> float:
    """Shift Gemini's score by -0.1 .. +0.1 depending on entity completeness."""
    adjustment = (completeness - 0.5) * 0.2
    return round(min(1.0, max(0.0, score + adjustment)), 3)


def routing_tag(sentiment: str, confidence: float, escalation_hits: list[str],
                keyword_confidential: bool, missing_requester: bool) -> str:
    # Escalate only on real red flags, not on confidentiality by category alone
    if escalation_hits or (keyword_confidential and sentiment == "negative"):
        return "escalate"
    if confidence < REVIEW_THRESHOLD or missing_requester:
        return "needs-review"  # HR cannot act on a request with no identifiable person
    return "auto-approved"


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/categories")
def categories():
    return {
        "scenario": "HR and ticket summaries",
        "categories": [{"name": name, **info} for name, info in CATEGORIES.items()],
    }


@app.post("/extract")
async def extract(file: UploadFile = File(...)):
    filename = file.filename or "unknown"
    extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    data = await file.read()

    if not data:
        raise HTTPException(status_code=400, detail="Uploaded file is empty")

    try:
        if extension == "pdf":
            with fitz.open(stream=data, filetype="pdf") as pdf:
                pages = [page.get_text() for page in pdf]
                image_count = sum(len(page.get_images()) for page in pdf)
            text, page_count = "\n".join(pages), len(pages)
        elif extension == "docx":
            doc = Document(io.BytesIO(data))
            text = "\n".join(p.text for p in doc.paragraphs)
            page_count, image_count = None, len(doc.inline_shapes)
        elif extension in ("txt", "md", "csv", "log"):
            text = data.decode("utf-8", errors="replace")
            page_count, image_count = None, 0
        else:
            raise HTTPException(status_code=415, detail=f"Unsupported file type: .{extension}")
    except HTTPException:
        raise
    except Exception as exc:  # corrupt or unreadable file
        raise HTTPException(status_code=422, detail=f"Could not read {filename}: {exc}")

    text = text.strip()
    return {
        "filename": filename,
        "file_type": extension,
        "page_count": page_count,
        "image_count": image_count,
        "char_count": len(text),
        "extracted_text": text,
    }


@app.post("/sensitivity")
def sensitivity(req: SensitivityRequest):
    return classify_sensitivity(req.text, req.classification)


@app.post("/enrich")
def enrich(data: GeminiResult):
    classification = data.classification.lower().strip()
    if classification not in CATEGORIES:
        classification = "other"

    # Text the keyword rules look at: summary + action items + all entities.
    searchable = " ".join([
        data.summary,
        " ".join(data.action_items),
        " ".join(data.entities.people + data.entities.organizations
                 + data.entities.dates + data.entities.amounts),
    ])

    sens = classify_sensitivity(searchable, classification)
    escalation_hits = find_keywords(searchable, ESCALATION_KEYWORDS)
    completeness = entity_completeness(data.entities)
    adjusted = adjust_confidence(data.confidence_score, completeness)

    return {
        "document_id": str(uuid.uuid4()),
        "processed_at": datetime.now(timezone.utc).isoformat(),
        "classification": classification,
        "department": CATEGORIES[classification]["department"],
        "sensitivity": sens["sensitivity"],
        "sensitivity_reason": sens["reason"],
        "routing_tag": routing_tag(
            data.sentiment.lower(), adjusted, escalation_hits,
            keyword_confidential=bool(sens["matched_keywords"]),
            missing_requester=classification in REQUESTER_CATEGORIES and not data.entities.people,
        ),
        "escalation_keywords": escalation_hits,
        "entity_completeness": completeness,
        "original_confidence": data.confidence_score,
        "adjusted_confidence": adjusted,
    }