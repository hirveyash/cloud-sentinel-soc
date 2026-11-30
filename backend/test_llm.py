import unittest

import llm
from schemas import Event, Incident

AT = "2026-01-02T03:04:05+00:00"


class PromptTest(unittest.TestCase):
    def prompt(self, category="brute_force"):
        incident = Incident(id="i", title="t", category=category, severity="high", status="new",
                            providers=["gcp"], correlation_key="ip:192.0.2.1", event_count=1,
                            first_seen=AT, last_seen=AT, created_at=AT, updated_at=AT)
        event = Event(id="e", provider="gcp", source="s", category="brute_force", severity="high", title="t",
                      description="d", resource="r", observed_at=AT, ingested_at=AT, channel="injection",
                      incident_id="i")
        return llm._prompt(incident, [event])

    def test_prompt_lists_vetted_steps_for_the_category(self):
        text = self.prompt()
        self.assertIn("Isolate any host that reports a successful login (reversible=true)", text)
        self.assertIn("Reset credentials for accounts targeted by the attempts (reversible=false)", text)
        self.assertNotIn("Scale out", text)

    def test_shared_playbooks_fit_any_cloud_and_resource(self):
        # These categories cover firewalls, IAM and every provider, not only AWS storage.
        for category, words in (("misconfiguration", ("storage", "allusers", "blob", "anonymous")),
                                ("ddos", ("aws", "shield", "target group"))):
            steps = " ".join(a for a, _, _ in llm.TEMPLATE_PLAYBOOKS[category]).lower()
            for word in words:
                self.assertNotIn(word, steps)

    def test_prompt_gives_the_model_no_timestamps(self):
        self.assertNotIn("03:04", self.prompt())

    def test_system_prompt_holds_no_demo_data(self):
        for value in ("203.0.113.47", "jump-host-01", "455"):
            self.assertNotIn(value, llm.SYSTEM_PROMPT)


if __name__ == "__main__":
    unittest.main()
