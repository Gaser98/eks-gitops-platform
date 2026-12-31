import hashlib
import json
import os
import re
import socket
import time
from typing import List, Optional

import boto3
from botocore.config import Config
from fastapi import FastAPI, HTTPException, Response
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)
from pydantic import BaseModel, Field

APP_VERSION = os.getenv("APP_VERSION", "1.0.0")
AWS_REGION = os.getenv("AWS_REGION", "us-east-1")
BEDROCK_MODEL_ID = os.getenv("BEDROCK_MODEL_ID", "amazon.nova-micro-v1:0")
BEDROCK_ENABLED = os.getenv("BEDROCK_ENABLED", "true").lower() == "true"
POD_NAME = os.getenv("HOSTNAME", socket.gethostname())

app = FastAPI(
    title="Incident Triage & Alert Classifier",
    version=APP_VERSION,
    description="AI-powered incident triage service running on Amazon EKS with IRSA + Amazon Bedrock.",
)

REQUESTS_TOTAL = Counter(
    "incident_triage_requests_total",
    "Total HTTP requests handled by incident-triage",
    ["endpoint", "status", "severity"],
)
REQUEST_DURATION = Histogram(
    "incident_triage_request_duration_seconds",
    "HTTP request latency in seconds",
    ["endpoint"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)
BEDROCK_LATENCY = Histogram(
    "incident_triage_bedrock_latency_seconds",
    "Amazon Bedrock converse latency in seconds",
    buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0),
)
BEDROCK_TOKENS = Counter(
    "incident_triage_bedrock_tokens_total",
    "Total tokens consumed via Amazon Bedrock",
    ["direction"],
)
IN_FLIGHT = Gauge(
    "incident_triage_in_flight_requests",
    "Number of requests currently in flight",
)

_bedrock_client = None


def get_bedrock_client():
    global _bedrock_client
    if _bedrock_client is None:
        _bedrock_client = boto3.client(
            "bedrock-runtime",
            region_name=AWS_REGION,
            config=Config(retries={"max_attempts": 2, "mode": "standard"}, read_timeout=15),
        )
    return _bedrock_client


class IncidentRequest(BaseModel):
    service: str = Field(..., min_length=1, max_length=128)
    alert_name: str = Field(..., min_length=1, max_length=128)
    logs: List[str] = Field(default_factory=list, max_length=50)
    severity_hint: Optional[str] = Field(default=None, max_length=32)
    use_bedrock: bool = Field(default=True)


class TriageResponse(BaseModel):
    service: str
    alert_name: str
    severity: str
    category: str
    summary: str
    probable_root_cause: str
    recommended_actions: List[str]
    escalate_to: str
    fingerprint: str
    source: str
    model_id: Optional[str] = None
    bedrock_latency_ms: Optional[float] = None
    tokens: Optional[dict] = None
    pod_name: str
    app_version: str


KEYWORD_RULES = [
    ("telecom-voice", ["sip", "ivr", "call drop", "rtp", "trunk", "dtmf", "media"], "voice-sre"),
    ("database", ["deadlock", "connection pool", "postgres", "rds", "replica lag", "sql", "timeout"], "data-platform"),
    ("network", ["502", "504", "dns", "nat", "packet loss", "tls", "reset by peer", "bgp"], "netops"),
    ("auth", ["401", "403", "oidc", "jwt", "token expired", "iam", "accessdenied"], "security-ops"),
    ("compute", ["oomkilled", "crashloop", "cpu throttling", "evicted", "node notready", "disk pressure"], "platform-sre"),
]


def compute_fingerprint(service: str, alert_name: str, logs: List[str], work_rounds: int = 800) -> str:
    """Compute a normalized incident fingerprint with deterministic feature hashing."""
    normalized = f"{service.lower()}|{alert_name.lower()}|" + "|".join(
        re.sub(r"\d+", "N", line.strip().lower()) for line in logs[:20]
    )
    digest = normalized.encode("utf-8")
    for _ in range(work_rounds):
        digest = hashlib.sha256(digest).digest()
    return digest.hex()[:16]


def deterministic_classify(req: IncidentRequest, work_rounds: int = 800) -> TriageResponse:
    blob = f"{req.service} {req.alert_name} " + " ".join(req.logs)
    blob_lower = blob.lower()

    category = "other"
    escalate_to = "oncall-sre"
    for cat, keywords, team in KEYWORD_RULES:
        if any(kw in blob_lower for kw in keywords):
            category = cat
            escalate_to = team
            break

    if any(k in blob_lower for k in ["outage", "critical", "p1", "oomkilled", "call drop", "503", "down"]):
        severity = "P1"
    elif any(k in blob_lower for k in ["high", "p2", "timeout", "502", "504", "lag", "crashloop"]):
        severity = "P2"
    elif any(k in blob_lower for k in ["warn", "p3", "degraded", "retry", "throttl"]):
        severity = "P3"
    else:
        severity = "P4"

    fingerprint = compute_fingerprint(req.service, req.alert_name, req.logs, work_rounds=work_rounds)
    return TriageResponse(
        service=req.service,
        alert_name=req.alert_name,
        severity=severity,
        category=category,
        summary=f"{severity} {category} alert '{req.alert_name}' on {req.service} ({len(req.logs)} log lines analyzed).",
        probable_root_cause=f"Matched {category} failure pattern in {req.service} telemetry.",
        recommended_actions=[
            f"Check recent deployments and Argo CD sync history for {req.service}.",
            f"Inspect Prometheus metrics and pod events in namespace for {category} anomalies.",
            f"Escalate to {escalate_to} if error budget burn exceeds threshold.",
        ],
        escalate_to=escalate_to,
        fingerprint=fingerprint,
        source="deterministic-classifier",
        pod_name=POD_NAME,
        app_version=APP_VERSION,
    )


def _strip_code_fence(text: str) -> str:
    fence = "`" * 3
    cleaned = text.strip()
    if cleaned.startswith(fence):
        cleaned = cleaned[len(fence):]
        if cleaned.startswith("json"):
            cleaned = cleaned[4:]
    if cleaned.endswith(fence):
        cleaned = cleaned[:-len(fence)]
    return cleaned.strip()


def invoke_bedrock_triage(req: IncidentRequest) -> TriageResponse:
    prompt = (
        "You are a senior SRE incident triage assistant. Analyze this alert and return ONLY valid JSON "
        "with keys: severity (P1|P2|P3|P4), category (telecom-voice|database|network|auth|compute|other), "
        "summary (1 sentence), probable_root_cause (1 sentence), recommended_actions (array of 3 concise strings), "
        "escalate_to (team slug).\n\n"
        f"Service: {req.service}\n"
        f"Alert: {req.alert_name}\n"
        f"Severity Hint: {req.severity_hint or 'none'}\n"
        "Logs:\n" + "\n".join(f"- {line}" for line in req.logs[:15])
    )
    client = get_bedrock_client()
    t0 = time.perf_counter()
    resp = client.converse(
        modelId=BEDROCK_MODEL_ID,
        messages=[{"role": "user", "content": [{"text": prompt}]}],
        inferenceConfig={"maxTokens": 300, "temperature": 0.1},
    )
    elapsed_s = time.perf_counter() - t0
    BEDROCK_LATENCY.observe(elapsed_s)

    usage = resp.get("usage", {})
    in_tok = usage.get("inputTokens", 0)
    out_tok = usage.get("outputTokens", 0)
    BEDROCK_TOKENS.labels(direction="input").inc(in_tok)
    BEDROCK_TOKENS.labels(direction="output").inc(out_tok)

    raw_text = _strip_code_fence(resp["output"]["message"]["content"][0]["text"])
    parsed = json.loads(raw_text)
    fingerprint = compute_fingerprint(req.service, req.alert_name, req.logs, work_rounds=50)
    return TriageResponse(
        service=req.service,
        alert_name=req.alert_name,
        severity=str(parsed.get("severity", "P2")),
        category=str(parsed.get("category", "other")),
        summary=str(parsed.get("summary", "Incident triaged by Amazon Bedrock.")),
        probable_root_cause=str(parsed.get("probable_root_cause", "Requires deeper inspection.")),
        recommended_actions=[str(a) for a in parsed.get("recommended_actions", [])][:5],
        escalate_to=str(parsed.get("escalate_to", "oncall-sre")),
        fingerprint=fingerprint,
        source="amazon-bedrock",
        model_id=BEDROCK_MODEL_ID,
        bedrock_latency_ms=round(elapsed_s * 1000, 2),
        tokens={"input": in_tok, "output": out_tok},
        pod_name=POD_NAME,
        app_version=APP_VERSION,
    )


@app.get("/healthz")
def healthz():
    return {"status": "ok", "pod": POD_NAME, "version": APP_VERSION}


@app.get("/readyz")
def readyz():
    return {
        "status": "ready",
        "pod": POD_NAME,
        "version": APP_VERSION,
        "bedrock_enabled": BEDROCK_ENABLED,
        "bedrock_model": BEDROCK_MODEL_ID,
    }


@app.get("/metrics")
def metrics():
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.post("/api/v1/classify", response_model=TriageResponse)
def classify(req: IncidentRequest):
    IN_FLIGHT.inc()
    t0 = time.perf_counter()
    status = "200"
    severity = "unknown"
    try:
        result = deterministic_classify(req, work_rounds=3000)
        severity = result.severity
        return result
    except Exception as exc:
        status = "500"
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    finally:
        REQUEST_DURATION.labels(endpoint="/api/v1/classify").observe(time.perf_counter() - t0)
        REQUESTS_TOTAL.labels(endpoint="/api/v1/classify", status=status, severity=severity).inc()
        IN_FLIGHT.dec()


@app.post("/api/v1/triage", response_model=TriageResponse)
def triage(req: IncidentRequest):
    IN_FLIGHT.inc()
    t0 = time.perf_counter()
    status = "200"
    severity = "unknown"
    try:
        if req.use_bedrock and BEDROCK_ENABLED:
            result = invoke_bedrock_triage(req)
        else:
            result = deterministic_classify(req, work_rounds=200)
        severity = result.severity
        return result
    except Exception as exc:
        status = "500"
        raise HTTPException(status_code=502, detail=f"Triage failed: {exc}") from exc
    finally:
        REQUEST_DURATION.labels(endpoint="/api/v1/triage").observe(time.perf_counter() - t0)
        REQUESTS_TOTAL.labels(endpoint="/api/v1/triage", status=status, severity=severity).inc()
        IN_FLIGHT.dec()

# CI/CD verification marker: end-to-end GitOps timing run (2026-12-31T00:37:58Z)
