"""Read Microsoft Defender for Cloud alerts and push them into Cloud Sentinel.

    python azure_poller.py                             # local simulator, cloud_sim.py (default)
    python azure_poller.py --real --subscription ID    # a real subscription, using your az sign-in
"""

import argparse
import logging
import re
from urllib.parse import quote

import poller
from inject import post
from schemas import EventIn

SIM_ENDPOINT = "http://127.0.0.1:5001"
REAL_ENDPOINT = "https://management.azure.com"
SIM_SUBSCRIPTION = "00000000-0000-4000-8000-000000000001"
API_VERSION = "2022-01-01"

log = logging.getLogger("azure_poller")

# First match wins, searched in the lower-cased alert type, display name and intent.
CATEGORY_WORDS = [
    ("ddos", ("denial of service", "ddos")),
    ("brute_force", ("brute force", "brute-force", "bruteforce")),
    ("malware", ("malware", "trojan", "eicar", "mining")),
    ("misconfiguration", ("publicaccess", "misconfiguration")),
    ("anomalous_access", ("anomal", "unusual", "unauthorized")),
]


def to_event(alert: dict) -> EventIn | None:
    """Normalize one alert. None means skipped on purpose; bad input raises."""
    props = alert["properties"]
    if props.get("status") in ("Resolved", "Dismissed"):
        return None

    severity = props["severity"].lower()
    title = props["alertDisplayName"]
    text = f"{props.get('alertType', '')} {title} {props.get('intent', '')}".lower()
    category = next((c for c, words in CATEGORY_WORDS if any(w in text for w in words)), "other")
    resource = next((r["azureResourceId"] for r in props.get("resourceIdentifiers", [])
                     if r.get("type") == "AzureResource"), None) or props["compromisedEntity"]
    # shortcut: takes the first IP entity; choose by role if alerts list the victim's IP first.
    ip = next((e.get("address") for e in props.get("entities", []) if e.get("type") == "ip"), None)
    region = re.search(r"/locations/([^/]+)/", alert["id"])
    return EventIn(
        provider="azure",
        source="Defender for Cloud",
        category=category,
        severity="low" if severity == "informational" else severity,
        title=title,
        description=props.get("description", ""),
        resource=resource,
        region=region.group(1) if region else None,
        # A flood has many source IPs; keying on them would split one attack into several incidents.
        actor_ip=None if category == "ddos" else ip,
        native_id=alert["id"],
        observed_at=props.get("startTimeUtc") or props["timeGeneratedUtc"],
        raw=alert,
    )


def fetch(endpoint: str, subscription: str, token: str):
    """Yield every alert, following nextLink."""
    # shortcut: re-reads everything each time; filter by time when a subscription holds thousands.
    url = (f"{endpoint}/subscriptions/{quote(subscription, safe='')}"
           f"/providers/Microsoft.Security/alerts?api-version={API_VERSION}")
    while url:
        # nextLink comes from the response: never send the token to another host.
        if not url.startswith(endpoint + "/"):
            raise ValueError(f"refusing to follow nextLink outside {endpoint}")
        page = poller.get_json(url, token)
        yield from page.get("value", [])
        url = page.get("nextLink")


def poll_once(send: poller.Send, endpoint: str = SIM_ENDPOINT, subscription: str = SIM_SUBSCRIPTION,
              token: str = "test", mode: str = "simulated") -> int:
    alerts = fetch(endpoint, subscription, token)
    return poller.push("azure", poller.convert(alerts, to_event, log, "id"), send, mode)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--real", action="store_true", help="poll a real Azure subscription instead of the simulator")
    parser.add_argument("--subscription", help="Azure subscription ID (required with --real)")
    parser.add_argument("--api", default="http://127.0.0.1:8000")
    args = parser.parse_args()
    if args.real and not args.subscription:
        parser.error("--real needs --subscription")

    def poll() -> int:
        send = lambda path, body: post(args.api, path, body)
        if not args.real:
            return poll_once(send)
        # shortcut: asks az for a token on every poll; cache it if that gets slow.
        token = poller.cli_token("az", "account", "get-access-token", "--resource", REAL_ENDPOINT,
                                 "--query", "accessToken", "--output", "tsv")
        return poll_once(send, REAL_ENDPOINT, args.subscription, token, "live")

    poller.run(log, f"REAL Azure subscription {args.subscription}" if args.real else SIM_ENDPOINT, poll)


if __name__ == "__main__":
    main()
