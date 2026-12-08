"""Local stand-in for the GCP and Azure findings APIs, for gcp_poller.py and azure_poller.py.

    python cloud_sim.py      # serves http://127.0.0.1:5001 until Ctrl+C

It only imitates the two list calls with made-up findings; it checks no credentials and detects
nothing. All IPs come from the RFC 5737 documentation ranges.
"""

import json
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from inject import ATTACKER_IP, AZURE_SUB, GCP_PROJECT

PORT = 5001
PAGE = 3  # small, so every poll exercises pagination


def _ago(minutes: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def gcp_results() -> list[dict]:
    def result(n, category, severity, finding_class, resource, location, minutes, **extra):
        return {"finding": {
            "name": f"projects/{GCP_PROJECT}/sources/1/findings/sim-{n}",
            "category": category, "severity": severity, "findingClass": finding_class,
            "resourceName": resource, "state": "ACTIVE", "eventTime": _ago(minutes), **extra,
        }, "resource": {"location": location}}

    bastion = f"//compute.googleapis.com/projects/{GCP_PROJECT}/zones/us-central1-a/instances/bastion-gcp"
    bucket = f"//storage.googleapis.com/{GCP_PROJECT}-customer-exports"
    return [
        result(1, "Brute Force: SSH", "HIGH", "THREAT", bastion, "us-central1", 2,
               description=f"Successful SSH login after repeated failures from {ATTACKER_IP}.",
               access={"callerIp": ATTACKER_IP}),
        result(2, "PUBLIC_BUCKET_ACL", "HIGH", "MISCONFIGURATION", bucket, "us", 30,
               description="Bucket is publicly readable."),
        result(3, "Malware: Cryptomining Bad IP", "LOW", "THREAT", bastion, "us-central1", 20),
        result(4, "OPEN_SSH_PORT", "MEDIUM", "MISCONFIGURATION", bastion, "us-central1", 40)
        | {"resource": {}},
        {"finding": result(5, "PUBLIC_BUCKET_ACL", "HIGH", "MISCONFIGURATION", bucket, "us", 90)["finding"]
         | {"state": "INACTIVE"}},
    ]


def azure_alerts() -> list[dict]:
    group = f"/subscriptions/{AZURE_SUB}/resourceGroups/prod-rg/providers"
    vm = f"{group}/Microsoft.Compute/virtualMachines/jump-host-01"

    def alert(n, alert_type, name, severity, minutes, status="Active", ip=None):
        return {
            "id": f"/subscriptions/{AZURE_SUB}/providers/Microsoft.Security/locations/eastus/alerts/sim-{n}",
            "properties": {
                "alertType": alert_type, "alertDisplayName": name, "severity": severity, "status": status,
                "compromisedEntity": "jump-host-01",
                "resourceIdentifiers": [{"type": "AzureResource", "azureResourceId": vm}],
                "entities": [{"type": "ip", "address": ip}] if ip else [],
                # Azure writes seven fractional digits.
                "startTimeUtc": _ago(minutes).replace("Z", "0Z"),
            },
        }

    # Five medium alerts from one IP build a burst; the GCP SSH login from that IP then joins it.
    rdp = [alert(n, "VM_RdpBruteForce", "Failed RDP brute force attack", "Medium", 9 - n, ip=ATTACKER_IP)
           for n in range(1, 6)]
    return rdp + [
        alert(6, "VM_SuspiciousProcess", "Unusual process execution", "Informational", 25),
        alert(7, "VM_EICAR", "Malware test file detected", "High", 80, status="Dismissed"),
    ]


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        if url.path == f"/v2/projects/{GCP_PROJECT}/sources/-/findings":
            start = int(query.get("pageToken", ["0"])[0])
            items = self.server.gcp
            body = {"listFindingsResults": items[start:start + PAGE]}
            if start + PAGE < len(items):
                body["nextPageToken"] = str(start + PAGE)
        elif url.path == f"/subscriptions/{AZURE_SUB}/providers/Microsoft.Security/alerts":
            start = int(query.get("skip", ["0"])[0])
            items = self.server.azure
            body = {"value": items[start:start + PAGE]}
            if start + PAGE < len(items):
                host, port = self.server.server_address[:2]
                body["nextLink"] = (f"http://{host}:{port}{url.path}"
                                    f"?api-version=2022-01-01&skip={start + PAGE}")
        else:
            return self.send_error(404)
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):  # one line per poll is noise
        pass


def server(port: int = PORT) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    # Built once, so timestamps stay fixed between polls.
    httpd.gcp, httpd.azure = gcp_results(), azure_alerts()
    return httpd


if __name__ == "__main__":
    print(f"GCP and Azure simulator on http://127.0.0.1:{PORT}. Ctrl+C stops.")
    try:
        server().serve_forever()
    except KeyboardInterrupt:
        pass
