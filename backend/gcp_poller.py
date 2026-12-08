"""Read GCP Security Command Center findings and push them into Cloud Sentinel.

    python gcp_poller.py                          # local simulator, cloud_sim.py (default)
    python gcp_poller.py --real --project ID      # a real project, using your gcloud sign-in
"""

import argparse
import logging
from urllib.parse import quote, urlencode

import poller
from inject import post
from schemas import EventIn

SIM_ENDPOINT = "http://127.0.0.1:5001"
REAL_ENDPOINT = "https://securitycenter.googleapis.com"
SIM_PROJECT = "sentinel-demo-prod"

log = logging.getLogger("gcp_poller")

# First match wins, searched in the lower-cased category and finding class.
CATEGORY_WORDS = [
    ("ddos", ("denial of service", "ddos")),
    ("brute_force", ("brute force", "brute_force", "bruteforce")),
    ("malware", ("malware", "cryptomining")),
    ("misconfiguration", ("misconfiguration",)),
    ("anomalous_access", ("anomalous", "initial access", "unauthorized")),
]


def to_event(result: dict) -> EventIn | None:
    """Normalize one list result. None means skipped on purpose; bad input raises."""
    finding = result["finding"]
    if finding.get("state") == "INACTIVE" or finding.get("mute") == "MUTED":
        return None

    severity = finding.get("severity", "").lower()
    text = f"{finding['category']} {finding.get('findingClass', '')}".lower()
    category = next((c for c, words in CATEGORY_WORDS if any(w in text for w in words)), "other")
    resource = finding["resourceName"]
    return EventIn(
        provider="gcp",
        source="Security Command Center",
        category=category,
        severity="low" if severity in ("", "severity_unspecified") else severity,
        title=f"{finding['category']} on {resource.rsplit('/', 1)[-1]}",
        description=finding.get("description", ""),
        resource=resource,
        region=result.get("resource", {}).get("location"),
        # A flood has many source IPs; keying on them would split one attack into several incidents.
        actor_ip=None if category == "ddos" else finding.get("access", {}).get("callerIp"),
        native_id=finding["name"],
        observed_at=finding.get("eventTime") or finding["createTime"],
        raw=finding,
    )


def fetch(endpoint: str, project: str, token: str):
    """Yield every list result, following page tokens."""
    # shortcut: re-reads everything each time; add a filter on eventTime when a project holds thousands.
    url = f"{endpoint}/v2/projects/{quote(project, safe='')}/sources/-/findings"
    query = {"pageSize": 1000}
    while True:
        page = poller.get_json(f"{url}?{urlencode(query)}", token)
        yield from page.get("listFindingsResults", [])
        if not page.get("nextPageToken"):
            return
        query["pageToken"] = page["nextPageToken"]


def poll_once(send: poller.Send, endpoint: str = SIM_ENDPOINT, project: str = SIM_PROJECT,
              token: str = "test", mode: str = "simulated") -> int:
    results = fetch(endpoint, project, token)
    return poller.push("gcp", poller.convert(results, to_event, log, "finding"), send, mode)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--real", action="store_true", help="poll a real GCP project instead of the simulator")
    parser.add_argument("--project", help="GCP project ID (required with --real)")
    parser.add_argument("--api", default="http://127.0.0.1:8000")
    args = parser.parse_args()
    if args.real and not args.project:
        parser.error("--real needs --project")

    def poll() -> int:
        send = lambda path, body: post(args.api, path, body)
        if not args.real:
            return poll_once(send)
        # shortcut: asks gcloud for a token on every poll; cache it if that gets slow.
        token = poller.cli_token("gcloud", "auth", "print-access-token")
        return poll_once(send, REAL_ENDPOINT, args.project, token, "live")

    poller.run(log, f"REAL GCP project {args.project}" if args.real else SIM_ENDPOINT, poll)


if __name__ == "__main__":
    main()
