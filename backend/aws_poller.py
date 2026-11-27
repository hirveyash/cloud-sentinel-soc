"""Read AWS Security Hub findings and push them into Cloud Sentinel.

    python aws_poller.py            # local Moto simulator (default)
    python aws_poller.py --real     # a real AWS account, using your AWS credentials
"""

import argparse
import logging
import time
from typing import Callable

import boto3
import botocore.session
from botocore.config import Config
from botocore.exceptions import BotoCoreError

from inject import post
from schemas import EventIn

SIM_ENDPOINT = "http://127.0.0.1:5000"
REGION = "us-east-1"
INTERVAL = 15  # seconds between polls

log = logging.getLogger("aws_poller")

# First match wins, searched in the lower-cased finding Types and Title.
CATEGORY_WORDS = [
    ("ddos", ("denial of service", "ddos")),
    ("brute_force", ("brute force", "bruteforce")),
    ("malware", ("malware", "trojan", "cryptocurrency")),
    ("misconfiguration", ("software and configuration checks",)),
    ("anomalous_access", ("unusual behaviors", "unauthorized access", "anomalous")),
]


def _actor_ip(finding: dict) -> str | None:
    action = finding.get("Action", {})
    probes = action.get("PortProbeAction", {}).get("PortProbeDetails") or [{}]
    return (
        action.get("NetworkConnectionAction", {}).get("RemoteIpDetails", {}).get("IpAddressV4")
        or probes[0].get("RemoteIpDetails", {}).get("IpAddressV4")
        or finding.get("Network", {}).get("SourceIpV4")
    )


def to_event(finding: dict) -> EventIn | None:
    """Normalize one ASFF finding. None means skipped on purpose; bad input raises."""
    if finding.get("RecordState") == "ARCHIVED":
        return None
    if finding.get("Workflow", {}).get("Status") in ("RESOLVED", "SUPPRESSED"):
        return None

    severity = finding["Severity"]["Label"].lower()
    text = " ".join([*finding.get("Types", []), finding["Title"]]).lower()
    category = next((c for c, words in CATEGORY_WORDS if any(w in text for w in words)), "other")
    resource = finding["Resources"][0]
    return EventIn(
        provider="aws",
        source="Security Hub",
        category=category,
        severity="low" if severity == "informational" else severity,
        title=finding["Title"],
        description=finding.get("Description", ""),
        resource=resource["Id"],
        region=resource.get("Region") or finding.get("Region"),
        # A flood has many source IPs; keying on them would split one attack into several incidents.
        actor_ip=None if category == "ddos" else _actor_ip(finding),
        native_id=finding["Id"],
        observed_at=finding.get("FirstObservedAt") or finding["CreatedAt"],
        raw=finding,
    )


def make_client(real: bool = False, endpoint: str = SIM_ENDPOINT):
    # Short timeouts so a dead endpoint is reported within one interval.
    config = Config(connect_timeout=3, read_timeout=10, retries={"total_max_attempts": 2})
    if real:
        return boto3.client("securityhub", config=config)
    # Explicit dummy keys: real credentials on this machine are never sent to the simulator.
    # Stop botocore reading AWS_PROFILE: a stale one raises ProfileNotFound despite the explicit keys.
    core = botocore.session.get_session({"profile": (None, None, None, None)})
    return boto3.session.Session(botocore_session=core).client(
        "securityhub", config=config, endpoint_url=endpoint, region_name=REGION,
        aws_access_key_id="test", aws_secret_access_key="test")


def poll_once(client, send: Callable[[str, dict], dict | None], mode: str = "simulated") -> int:
    """Read every finding, send the convertible ones, then report success. Returns events stored."""
    # shortcut: re-reads everything each time (get_findings filters are unimplemented in Moto);
    # filter on UpdatedAt when a real account holds thousands of findings.
    events = []
    for page in client.get_paginator("get_findings").paginate(PaginationConfig={"PageSize": 100}):
        for finding in page["Findings"]:
            try:
                event = to_event(finding)
            except (KeyError, IndexError, TypeError, AttributeError, ValueError) as exc:
                log.warning("Skipped finding %s: %r", finding.get("Id"), exc)
                continue
            if event:
                events.append(event)

    # Oldest first, so correlation sees them in the order they happened.
    events.sort(key=lambda e: e.observed_at.timestamp())
    accepted = 0
    for start in range(0, len(events), 500):
        batch = [e.model_dump(mode="json") for e in events[start:start + 500]]
        accepted += send("/api/events", {"channel": "poll", "events": batch})["accepted"]
    send("/api/providers/aws/status", {"mode": mode})
    return accepted


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--real", action="store_true", help="poll a real AWS account instead of the simulator")
    parser.add_argument("--api", default="http://127.0.0.1:8000")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")

    mode = "live" if args.real else "simulated"
    try:
        client = make_client(args.real)
    except BotoCoreError as exc:  # no region, unknown profile
        parser.error(f"cannot create the AWS client: {exc}")
    log.info("Polling %s every %s s. Ctrl+C stops.", "REAL AWS" if args.real else SIM_ENDPOINT, INTERVAL)
    try:
        while True:
            try:
                new = poll_once(client, lambda path, body: post(args.api, path, body), mode)
                log.info("Poll ok, %s new event(s)", new)
            except Exception as exc:  # keep polling through any outage
                log.error("Poll failed, retrying: %s", exc)
            time.sleep(INTERVAL)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
