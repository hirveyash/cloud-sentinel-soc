"""Load synthetic AWS Security Hub findings (ASFF) into the local Moto simulator.

    python aws_seed.py      # once per Moto start; reseeding adds nothing new

All account IDs, resource names and IPs are synthetic (RFC 5737 documentation ranges).
"""

from datetime import datetime, timedelta, timezone

ACCOUNT = "123456789012"
REGION = "us-east-1"
ALB = f"arn:aws:elasticloadbalancing:{REGION}:{ACCOUNT}:loadbalancer/app/storefront-alb/50dc6c495c0c9188"
EC2 = f"arn:aws:ec2:{REGION}:{ACCOUNT}:instance/i-0abc123def4567890"
BUCKET = f"arn:aws:s3:::acme-payroll-archive-{ACCOUNT}"
TRAIL = f"arn:aws:cloudtrail:{REGION}:{ACCOUNT}:trail/management-events"

DOS = "TTPs/Impact/Network Denial of Service"
PRACTICES = "Software and Configuration Checks/AWS Security Best Practices"


def findings(now: datetime | None = None) -> list[dict]:
    now = now or datetime.now(timezone.utc)
    out = []

    def add(key, severity, kind, title, description, resource_type, resource, **extra):
        # 1 s apart in list order, so the critical DDoS finding is the earliest.
        stamp = (now - timedelta(seconds=30 - len(out))).isoformat()
        out.append({
            "SchemaVersion": "2018-10-08",
            "Id": f"arn:aws:securityhub:{REGION}:{ACCOUNT}:finding/sentinel-{key}",
            "ProductArn": f"arn:aws:securityhub:{REGION}:{ACCOUNT}:product/{ACCOUNT}/default",
            "GeneratorId": "cloud-sentinel-seed",
            "AwsAccountId": ACCOUNT,
            "Types": [kind],
            "CreatedAt": stamp,
            "UpdatedAt": stamp,
            "Severity": {"Label": severity},
            "Title": title,
            "Description": description,
            "Resources": [{"Type": resource_type, "Id": resource, "Region": REGION}],
        } | extra)

    add("ddos-0", "CRITICAL", DOS, "DDoS attack detected on storefront-alb",
        "Volumetric HTTP flood against the storefront load balancer, 40x baseline.",
        "AwsElbv2LoadBalancer", ALB)
    for i, ip in enumerate(["198.51.100.12", "198.51.100.87", "203.0.113.201", "198.51.100.140"], start=1):
        add(f"ddos-{i}", "MEDIUM", DOS, "WAF rate-based rule blocked flood traffic",
            f"WAF rule RateLimit-2000 blocked {9_000 + i * 3_100} requests in 5 minutes.",
            "AwsElbv2LoadBalancer", ALB, Network={"SourceIpV4": ip})
    add("ssh", "HIGH", "TTPs/Credential Access/Brute Force", "SSH brute force against an EC2 instance",
        "212 failed SSH logins from 203.0.113.47.", "AwsEc2Instance", EC2,
        Network={"SourceIpV4": "203.0.113.47"})
    add("s3", "CRITICAL", PRACTICES, "S3 bucket allows public read: acme-payroll-archive",
        "Block Public Access is disabled and the bucket policy grants s3:GetObject to '*'.",
        "AwsS3Bucket", BUCKET)
    add("archived", "HIGH", PRACTICES, "Security group allowed 0.0.0.0/0 (since fixed)",
        "Archived finding; the poller must skip it.", "AwsEc2Instance", EC2, RecordState="ARCHIVED")
    add("info", "INFORMATIONAL", "Other", "CloudTrail configuration reviewed",
        "Informational record only.", "AwsCloudTrailTrail", TRAIL)
    return out


def seed(client) -> int:
    try:
        client.enable_security_hub()
    except client.exceptions.ResourceConflictException:
        pass  # already enabled
    result = client.batch_import_findings(Findings=findings())
    if result["FailedCount"]:
        raise RuntimeError(f"Import failed: {result['FailedFindings']}")
    return result["SuccessCount"]


def main() -> None:
    from aws_poller import SIM_ENDPOINT, make_client

    print(f"Imported {seed(make_client())} findings into the simulator at {SIM_ENDPOINT}")


if __name__ == "__main__":
    main()
