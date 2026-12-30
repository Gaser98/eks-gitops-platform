import http from "k6/http";
import { check, sleep } from "k6";
import { Rate, Trend } from "k6/metrics";

const errorRate = new Rate("errors");
const classifyLatency = new Trend("classify_duration_ms");

export const options = {
  stages: [
    { duration: "20s", target: 15 },
    { duration: "90s", target: 40 },
    { duration: "40s", target: 40 },
    { duration: "15s", target: 0 },
  ],
  thresholds: {
    http_req_failed: ["rate<0.01"],
    http_req_duration: ["p(95)<500"],
  },
};

const TARGET = __ENV.TARGET_URL || "http://incident-triage.incident-triage.svc.cluster.local:8000";

const PAYLOADS = [
  {
    service: "sip-gateway",
    alert_name: "HighCallDropRate",
    logs: [
      "SIP 503 Service Unavailable on trunk-carrier-01",
      "IVR session 99124 terminated unexpectedly after 420ms",
      "RTP media timeout on media-server-04",
    ],
    use_bedrock: false,
  },
  {
    service: "billing-api",
    alert_name: "PostgresConnectionPoolExhausted",
    logs: [
      "psycopg2.pool.PoolError: connection pool exhausted after 30000ms",
      "rds primary active connections at 98%",
    ],
    use_bedrock: false,
  },
  {
    service: "edge-ingress",
    alert_name: "Upstream504Timeouts",
    logs: [
      "upstream timed out (110: Connection timed out) while reading response header",
      "504 Gateway Timeout on /v1/payments/authorize",
    ],
    use_bedrock: false,
  },
];

export default function () {
  const body = JSON.stringify(PAYLOADS[Math.floor(Math.random() * PAYLOADS.length)]);
  const res = http.post(TARGET + "/api/v1/classify", body, {
    headers: { "Content-Type": "application/json" },
    timeout: "10s",
  });

  const ok = check(res, {
    "status is 200": (r) => r.status === 200,
    "has severity": (r) => r.json("severity") !== undefined,
  });

  errorRate.add(!ok);
  classifyLatency.add(res.timings.duration);
  sleep(0.05);
}
