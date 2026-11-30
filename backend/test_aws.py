import io
import logging
import os
import socket
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.request import Request, urlopen

from moto.server import ThreadedMotoServer

import aws_poller
import aws_seed
import store
from schemas import DecisionIn, EventIn, IngestRequest


def event(**kw):
    base = dict(provider="aws", source="Security Hub", category="ddos", severity="high",
                title="t", resource="r", native_id="f-1")
    return EventIn(**(base | kw))


class TempDb(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        patcher = mock.patch.object(store, "DB_PATH", Path(tmp.name) / "t.db")
        patcher.start()
        self.addCleanup(patcher.stop)
        store._feeds.clear()
        store.init_db()


class BackendTest(TempDb):
    def test_same_finding_stored_once(self):
        self.assertEqual(store.ingest([event(), event()], "poll").accepted, 1)
        again = store.ingest([event()], "poll")
        self.assertEqual((again.accepted, again.incidents_updated), (0, 0))
        self.assertEqual(len(store.list_events(10)), 1)

    def test_database_rejects_duplicate_native_id(self):
        # The index, not a prior SELECT, is what holds when two pollers write at once.
        store.ingest([event()], "poll")
        with self.assertRaises(sqlite3.IntegrityError), store.connect() as conn:
            conn.execute("INSERT INTO events SELECT 'copy', provider, source, category, severity, title,"
                         " description, resource, region, actor_ip, native_id, correlation_key, observed_at,"
                         " ingested_at, channel, incident_id, raw FROM events")

    def test_old_duplicates_do_not_block_startup(self):
        store.ingest([event()], "poll")
        with store.connect() as conn:
            conn.execute("DROP INDEX events_native")
            conn.execute("INSERT INTO events SELECT 'copy', provider, source, category, severity, title,"
                         " description, resource, region, actor_ip, native_id, correlation_key, observed_at,"
                         " ingested_at, channel, incident_id, raw FROM events")
        store.init_db()
        self.assertEqual(sorted(e.native_id or "" for e in store.list_events(10)), ["", "f-1"])
        self.assertEqual(store.ingest([event()], "poll").accepted, 0)

    def test_events_without_native_id_are_all_kept(self):
        store.ingest([event(native_id=None), event(native_id=None)], "injection")
        self.assertEqual(len(store.list_events(10)), 2)

    def test_empty_native_id_is_not_an_id(self):
        self.assertEqual(store.ingest([event(native_id=""), event(native_id="")], "injection").accepted, 2)

    def test_same_id_from_another_provider_is_kept(self):
        self.assertEqual(store.ingest([event(), event(provider="gcp")], "poll").accepted, 2)

    def test_feed_status_expires(self):
        self.assertFalse(store.summary()["providers"]["aws"]["connected"])
        with mock.patch("store.time.monotonic", return_value=100.0):
            store.report_feed("aws", "simulated")
        with mock.patch("store.time.monotonic", return_value=145.0):
            aws = store.summary()["providers"]["aws"]
            self.assertEqual((aws["connected"], aws["mode"]), (True, "simulated"))
        with mock.patch("store.time.monotonic", return_value=145.1):
            aws = store.summary()["providers"]["aws"]
            self.assertEqual((aws["connected"], aws["mode"]), (False, None))


class AuditTest(TempDb):
    def setUp(self):
        super().setUp()
        self.incident = store.ingest([event()], "poll").incident_ids[0]
        store.record_decision(self.incident, DecisionIn(action="investigate", comment="looking into it now",
                                                     analyst="Analyst"))

    def test_decisions_cannot_be_changed_or_removed(self):
        for sql in ("DELETE FROM decisions", "UPDATE decisions SET analyst = 'x'",
                    "INSERT OR REPLACE INTO decisions SELECT * FROM decisions"):
            with self.assertRaisesRegex(sqlite3.IntegrityError, "append-only"), store.connect() as conn:
                conn.execute(sql)
        self.assertEqual(len(store.list_decisions()), 1)

    def test_reset_keeps_the_audit_log(self):
        before = store.list_decisions()
        store.reset_db()
        store.reset_db()
        self.assertEqual(store.list_decisions(), before)
        self.assertEqual((store.list_events(10), store.list_incidents(False)), ([], []))
        self.assertEqual(store.ingest([event()], "poll").accepted, 1)


class ConvertTest(unittest.TestCase):
    def setUp(self):
        self.all = aws_seed.findings()
        self.events = [e for e in map(aws_poller.to_event, self.all) if e]

    def test_seed_set(self):
        self.assertEqual((len(self.all), len(self.events)), (9, 8))
        cats = [e.category for e in self.events]
        self.assertEqual((cats.count("ddos"), cats.count("brute_force"),
                          cats.count("misconfiguration"), cats.count("other")), (5, 1, 1, 1))

    def test_actor_ip_only_outside_ddos(self):
        self.assertEqual({e.actor_ip for e in self.events if e.category == "ddos"}, {None})
        self.assertEqual([e.actor_ip for e in self.events if e.category == "brute_force"], ["203.0.113.47"])

    def test_informational_is_low(self):
        self.assertEqual([e.severity for e in self.events if e.category == "other"], ["low"])

    def test_resolved_and_suppressed_skipped(self):
        for status in ("RESOLVED", "SUPPRESSED"):
            self.assertIsNone(aws_poller.to_event(self.all[0] | {"Workflow": {"Status": status}}))

    def test_unconvertible_raises(self):
        for bad in ({}, self.all[0] | {"Severity": {}}, self.all[0] | {"Resources": []}):
            with self.assertRaises((KeyError, IndexError, ValueError)):
                aws_poller.to_event(bad)


logging.getLogger("werkzeug").setLevel(logging.ERROR)  # Moto's per-request log


class PollTest(TempDb):
    def setUp(self):
        super().setUp()
        self.server = ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
        self.server.start()
        self.addCleanup(self.server.stop)
        # Moto state is process-global and survives server restarts.
        url = "http://127.0.0.1:%s" % self.server.get_host_and_port()[1]
        urlopen(Request(url + "/moto-api/reset", method="POST"))
        self.client = aws_poller.make_client(endpoint=url)
        aws_seed.seed(self.client)
        self.statuses = []

    def send(self, path, body):
        if path == "/api/events":
            request = IngestRequest.model_validate(body)
            return store.ingest(request.events, request.channel).model_dump()
        self.statuses.append((path, body))

    def test_poll_twice_adds_nothing(self):
        self.assertEqual(aws_poller.poll_once(self.client, self.send), 8)
        self.assertEqual(aws_poller.poll_once(self.client, self.send), 0)
        self.assertEqual(sorted(i.event_count for i in store.list_incidents(False)), [1, 1, 5])
        self.assertEqual(self.statuses[-1], ("/api/providers/aws/status", {"mode": "simulated"}))

    def test_reads_every_page_and_skips_bad_finding(self):
        base = aws_seed.findings()[6]
        extra = [base | {"Id": f"extra-{n}"} for n in range(150)]
        for start in (0, 100):
            self.client.batch_import_findings(Findings=extra[start:start + 100])
        real = aws_poller.to_event

        def flaky(finding):
            if finding["Id"] == "extra-0":
                raise KeyError("x")
            return real(finding)

        with mock.patch.object(aws_poller, "to_event", flaky), self.assertLogs("aws_poller", "WARNING") as logs:
            self.assertEqual(aws_poller.poll_once(self.client, self.send), 157)
        self.assertIn("extra-0", logs.output[0])

    def test_simulator_down_sends_no_status(self):
        with socket.socket() as held:  # bound but not listening: nothing else can answer here
            held.bind(("127.0.0.1", 0))
            dead = aws_poller.make_client(endpoint="http://127.0.0.1:%s" % held.getsockname()[1])
            with self.assertRaises(Exception) as caught:
                aws_poller.poll_once(dead, self.send)
        self.assertIn("EndpointConnectionError", type(caught.exception).__name__)
        self.assertEqual(self.statuses, [])


class ClientTest(unittest.TestCase):
    def test_default_never_targets_real_aws(self):
        with mock.patch.dict("os.environ", {"AWS_ACCESS_KEY_ID": "AKIAREAL", "AWS_SECRET_ACCESS_KEY": "s"}):
            client = aws_poller.make_client()
        self.assertEqual(client.meta.endpoint_url, "http://127.0.0.1:5000")
        self.assertEqual(client._request_signer._credentials.access_key, "test")

    def test_simulator_ignores_missing_profile(self):
        for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE"):
            with mock.patch.dict("os.environ", {name: "no-such-profile"}):
                self.assertEqual(aws_poller.make_client().meta.endpoint_url, "http://127.0.0.1:5000")

    def test_real_mode_without_region_exits_cleanly(self):
        env = {"AWS_CONFIG_FILE": os.devnull, "AWS_SHARED_CREDENTIALS_FILE": os.devnull}
        with mock.patch.dict("os.environ", env, clear=True), mock.patch("sys.argv", ["aws_poller.py", "--real"]),                 mock.patch("boto3.DEFAULT_SESSION", None), mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            with self.assertRaises(SystemExit) as caught:
                aws_poller.main()
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("region", err.getvalue())


if __name__ == "__main__":
    unittest.main()
