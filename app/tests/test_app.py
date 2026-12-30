import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["BEDROCK_ENABLED"] = "true"

from src.main import IncidentRequest, deterministic_classify, invoke_bedrock_triage  # noqa: E402


class TestIncidentTriage(unittest.TestCase):
    def test_deterministic_voice_p1(self):
        req = IncidentRequest(
            service="sip-gateway",
            alert_name="HighCallDropRate",
            logs=["SIP 503 Service Unavailable on trunk-carrier-01", "IVR session aborted"],
        )
        res = deterministic_classify(req, work_rounds=10)
        self.assertEqual(res.severity, "P1")
        self.assertEqual(res.category, "telecom-voice")
        self.assertEqual(res.escalate_to, "voice-sre")
        self.assertEqual(len(res.fingerprint), 16)

    def test_deterministic_database_p2(self):
        req = IncidentRequest(
            service="billing-api",
            alert_name="PostgresPoolExhausted",
            logs=["connection pool timeout after 30s on rds primary"],
        )
        res = deterministic_classify(req, work_rounds=10)
        self.assertEqual(res.severity, "P2")
        self.assertEqual(res.category, "database")

    @patch("src.main.get_bedrock_client")
    def test_bedrock_triage_parses_json(self, mock_get_client):
        mock_client = MagicMock()
        mock_client.converse.return_value = {
            "output": {
                "message": {
                    "content": [
                        {
                            "text": json.dumps(
                                {
                                    "severity": "P1",
                                    "category": "telecom-voice",
                                    "summary": "SIP trunk outage causing call drops.",
                                    "probable_root_cause": "Upstream carrier returning 503.",
                                    "recommended_actions": ["Fail over SIP trunk", "Check SBC logs", "Notify carrier"],
                                    "escalate_to": "voice-sre",
                                }
                            )
                        }
                    ]
                }
            },
            "usage": {"inputTokens": 80, "outputTokens": 65},
        }
        mock_get_client.return_value = mock_client

        req = IncidentRequest(
            service="sip-gateway",
            alert_name="HighCallDropRate",
            logs=["SIP 503 on trunk-carrier-01"],
            use_bedrock=True,
        )
        res = invoke_bedrock_triage(req)
        self.assertEqual(res.source, "amazon-bedrock")
        self.assertEqual(res.severity, "P1")
        self.assertEqual(res.tokens, {"input": 80, "output": 65})


if __name__ == "__main__":
    unittest.main()
