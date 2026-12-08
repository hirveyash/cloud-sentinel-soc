"""Steps every cloud poller shares: convert findings, send them, report status, repeat."""

import json
import logging
import shutil
import subprocess
import time
from typing import Callable, Iterable
from urllib import request

from schemas import EventIn

INTERVAL = 15  # seconds between polls

Send = Callable[[str, dict], dict | None]


def convert(findings: Iterable[dict], to_event: Callable[[dict], EventIn | None],
            log: logging.Logger, id_key: str) -> list[EventIn]:
    """Normalize findings, skipping (and logging) the ones that cannot be converted."""
    events = []
    for finding in findings:
        try:
            event = to_event(finding)
        except (KeyError, IndexError, TypeError, AttributeError, ValueError) as exc:
            log.warning("Skipped finding %s: %r", finding.get(id_key) if isinstance(finding, dict) else None, exc)
            continue
        if event:
            events.append(event)
    return events


def push(provider: str, events: list[EventIn], send: Send, mode: str) -> int:
    """Send events to the backend, then report a successful poll. Returns events stored."""
    # Oldest first, so correlation sees them in the order they happened.
    events = sorted(events, key=lambda e: e.observed_at.timestamp())
    accepted = 0
    for start in range(0, len(events), 500):
        batch = [e.model_dump(mode="json") for e in events[start:start + 500]]
        accepted += send("/api/events", {"channel": "poll", "events": batch})["accepted"]
    send(f"/api/providers/{provider}/status", {"mode": mode})
    return accepted


def run(log: logging.Logger, target: str, poll: Callable[[], int]) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    log.info("Polling %s every %s s. Ctrl+C stops.", target, INTERVAL)
    try:
        while True:
            try:
                log.info("Poll ok, %s new event(s)", poll())
            except Exception as exc:  # keep polling through any outage
                log.error("Poll failed, retrying: %s", exc)
            time.sleep(INTERVAL)
    except KeyboardInterrupt:
        pass


def get_json(url: str, token: str) -> dict:
    req = request.Request(url)
    # Unredirected: the token is not forwarded if the server redirects elsewhere.
    req.add_unredirected_header("Authorization", f"Bearer {token}")
    with request.urlopen(req, timeout=10) as res:
        return json.loads(res.read())


def cli_token(*command: str) -> str:
    """Access token from an installed, signed-in cloud CLI (gcloud or az)."""
    exe = shutil.which(command[0])
    if not exe:
        raise RuntimeError(f"'{command[0]}' is not installed or not on PATH")
    done = subprocess.run([exe, *command[1:]], capture_output=True, text=True, timeout=30)
    if done.returncode or not done.stdout.strip():
        raise RuntimeError(f"'{command[0]}' returned no token: {done.stderr.strip()}")
    return done.stdout.strip()
