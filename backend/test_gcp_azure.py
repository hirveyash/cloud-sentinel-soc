import io
import threading
import unittest
from unittest import mock

import azure_poller
import cloud_sim
import gcp_poller
import poller
import store
from schemas import IngestRequest
from test_aws import TempDb


class ConvertTest(unittest.TestCase):
    def test_gcp(self):
        events = [e for e in map(gcp_poller.to_event, cloud_sim.gcp_results()) if e]
        self.assertEqual([(e.category, e.severity) for e in events], [
            ("brute_force", "high"), ("misconfiguration", "high"), ("malware", "low"),
            ("misconfiguration", "medium")])
        self.assertEqual((events[0].actor_ip, events[0].region), ("203.0.113.47", "us-central1"))
        self.assertIsNone(events[3].region)

    def test_azure(self):
        events = [e for e in map(azure_poller.to_event, cloud_sim.azure_alerts()) if e]
        self.assertEqual([(e.category, e.severity) for e in events],
                         [("brute_force", "medium")] * 5 + [("anomalous_access", "low")])
        first = events[0]
        self.assertEqual((first.actor_ip, first.region), ("203.0.113.47", "eastus"))
        self.assertTrue(first.resource.endswith("/virtualMachines/jump-host-01"))

    def test_muted_gcp_finding_skipped(self):
        result = cloud_sim.gcp_results()[0]
        result["finding"]["mute"] = "MUTED"
        self.assertIsNone(gcp_poller.to_event(result))

    def test_unconvertible_raises(self):
        for to_event in (gcp_poller.to_event, azure_poller.to_event):
            with self.assertRaises(KeyError):
                to_event({})


class PollTest(TempDb):
    def setUp(self):
        super().setUp()
        httpd = cloud_sim.server(0)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        self.url = "http://127.0.0.1:%s" % httpd.server_address[1]

    def send(self, path, body):
        if path == "/api/events":
            request = IngestRequest.model_validate(body)
            return store.ingest(request.events, request.channel).model_dump()
        store.report_feed(path.split("/")[3], body["mode"])

    def test_every_page_stored_once_and_clouds_correlate(self):
        self.assertEqual(azure_poller.poll_once(self.send, self.url), 6)
        self.assertEqual(gcp_poller.poll_once(self.send, self.url), 4)
        self.assertEqual(azure_poller.poll_once(self.send, self.url), 0)
        self.assertEqual(gcp_poller.poll_once(self.send, self.url), 0)
        shared = [i for i in store.list_incidents(False) if i.correlation_key == "ip:203.0.113.47"]
        self.assertEqual([(i.event_count, i.providers) for i in shared], [(6, ["azure", "gcp"])])
        providers = store.summary()["providers"]
        for name in ("azure", "gcp"):
            self.assertEqual((providers[name]["connected"], providers[name]["mode"]), (True, "simulated"))

    def test_failed_poll_sends_no_status(self):
        sent = []
        for module in (gcp_poller, azure_poller):
            with self.assertRaises(Exception):
                module.poll_once(lambda *a: sent.append(a), self.url, "no-such-account")
        self.assertEqual(sent, [])


class SafetyTest(unittest.TestCase):
    def test_token_never_follows_foreign_next_link(self):
        page = {"value": [], "nextLink": "https://management.azure.com.evil.example/x"}
        with mock.patch.object(poller, "get_json", return_value=page) as get:
            with self.assertRaisesRegex(ValueError, "refusing"):
                list(azure_poller.fetch(azure_poller.REAL_ENDPOINT, "sub", "secret"))
        self.assertEqual(get.call_count, 1)

    def test_real_mode_needs_an_account(self):
        for module, flag in ((gcp_poller, "--project"), (azure_poller, "--subscription")):
            with mock.patch("sys.argv", ["x", "--real"]), mock.patch("sys.stderr", new_callable=io.StringIO) as err:
                with self.assertRaises(SystemExit):
                    module.main()
            self.assertIn(flag, err.getvalue())

    def test_missing_cli_is_explained(self):
        with mock.patch("poller.shutil.which", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "not installed"):
                poller.cli_token("gcloud", "auth", "print-access-token")


if __name__ == "__main__":
    unittest.main()
