#!/usr/bin/env python3
"""
ec2-socks5-proxy: launch a cheap EC2 spot instance and tunnel browser
traffic through it via SSH dynamic port forwarding (SOCKS5).

Subcommands:
    up         Launch spot instance + security group + key pair if needed.
    status     Show state of the managed instance.
    tunnel     Open SSH -D SOCKS5 tunnel to the instance (foreground).
    down       Terminate instance + clean security group/key (optional).
    cheapest   Print the current cheapest candidate spot type + price.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import boto3
import yaml
from botocore.exceptions import ClientError

ROOT = Path(__file__).resolve().parent
STATE_PATH = ROOT / ".state.json"
KEYS_DIR = ROOT / ".keys"

ARM64_TYPE_PREFIXES = ("t4g.", "a1.", "c6g", "c7g", "m6g", "m7g", "r6g", "r7g")


# ---------- config + state ----------

def load_config(path: Path) -> dict:
    if not path.exists():
        sys.exit(f"config not found: {path} (copy config.example.yaml to config.yaml)")
    with path.open() as f:
        return yaml.safe_load(f)


def load_state() -> dict:
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text())
    return {}


def save_state(state: dict) -> None:
    STATE_PATH.write_text(json.dumps(state, indent=2))


# ---------- aws helpers ----------

def aws_session(cfg: dict) -> boto3.Session:
    return boto3.Session(
        region_name=cfg["aws"]["region"],
        profile_name=cfg["aws"].get("profile") or None,
    )


def arch_for_type(instance_type: str) -> str:
    return "arm64" if instance_type.startswith(ARM64_TYPE_PREFIXES) else "x86_64"


def resolve_ami(ssm, cfg: dict, instance_type: str) -> str:
    arch = arch_for_type(instance_type)
    param = (cfg["ami"]["ssm_parameter_arm64"] if arch == "arm64"
             else cfg["ami"]["ssm_parameter_x86_64"])
    return ssm.get_parameter(Name=param)["Parameter"]["Value"]


def detect_public_ip() -> str:
    with urllib.request.urlopen("https://checkip.amazonaws.com", timeout=5) as r:
        return r.read().decode().strip()


def rank_candidates(ec2, cfg: dict) -> list[tuple[str, str, float]]:
    """Return a list of (instance_type, az, price) sorted cheapest-first,
    filtered by the optional price cap. Spot *price* doesn't guarantee
    capacity — callers should iterate and retry on InsufficientInstanceCapacity."""
    candidates = cfg["instance"]["cheapest"]["candidates"]
    cap = cfg["instance"]["cheapest"].get("max_price_usd_per_hour")
    resp = ec2.describe_spot_price_history(
        InstanceTypes=candidates,
        ProductDescriptions=["Linux/UNIX"],
        StartTime=time.time() - 60,
    )
    latest: dict[tuple[str, str], dict] = {}
    for p in resp["SpotPriceHistory"]:
        key = (p["InstanceType"], p["AvailabilityZone"])
        if key not in latest or p["Timestamp"] > latest[key]["Timestamp"]:
            latest[key] = p
    if not latest:
        sys.exit("no spot price data returned for candidates")
    options = sorted(latest.values(), key=lambda p: float(p["SpotPrice"]))
    if cap is not None:
        options = [p for p in options if float(p["SpotPrice"]) <= cap]
        if not options:
            sys.exit(f"no candidate under cap ${cap}/hr — raise max_price_usd_per_hour")
    return [(p["InstanceType"], p["AvailabilityZone"], float(p["SpotPrice"]))
            for p in options]


def _lock_down_key(pem: Path) -> None:
    """Make the private key readable only by the current user.

    Windows OpenSSH ignores Unix mode bits and checks NTFS ACLs instead — so
    `chmod 600` isn't enough. We use icacls to strip inheritance and grant
    only the current user."""
    if os.name == "nt":
        user = os.environ.get("USERNAME") or ""
        # /inheritance:r removes inherited ACEs; /grant:r replaces any existing
        # ACE for the user with read-only.
        for args in (
            ["icacls", str(pem), "/inheritance:r"],
            ["icacls", str(pem), "/grant:r", f"{user}:(R)"],
        ):
            r = subprocess.run(args, capture_output=True, text=True)
            if r.returncode != 0:
                print(f"warning: {' '.join(args)} failed: {r.stderr.strip()}")
    else:
        try:
            os.chmod(pem, stat.S_IRUSR | stat.S_IWUSR)  # 0600
        except OSError as e:
            print(f"warning: chmod 600 failed: {e}")


def ensure_key_pair(ec2, cfg: dict, state: dict) -> str:
    configured = cfg["key_pair"].get("name")
    if configured:
        return configured
    if state.get("key_name"):
        return state["key_name"]
    name = f"socks5-proxy-{int(time.time())}"
    resp = ec2.create_key_pair(KeyName=name, KeyType="ed25519", KeyFormat="pem")
    KEYS_DIR.mkdir(exist_ok=True)
    pem = KEYS_DIR / f"{name}.pem"
    pem.write_text(resp["KeyMaterial"])
    _lock_down_key(pem)
    state["key_name"] = name
    state["key_path"] = str(pem)
    state["key_created_by_us"] = True
    print(f"created key pair {name} -> {pem}")
    return name


def ensure_security_group(ec2, cfg: dict, state: dict) -> str:
    if state.get("security_group_id"):
        return state["security_group_id"]
    cidr = cfg["network"].get("ssh_cidr") or f"{detect_public_ip()}/32"
    # Find default VPC.
    vpcs = ec2.describe_vpcs(Filters=[{"Name": "isDefault", "Values": ["true"]}])["Vpcs"]
    if not vpcs:
        sys.exit("no default VPC; set network.subnet_id and create SG manually")
    vpc_id = vpcs[0]["VpcId"]
    name = f"socks5-proxy-{int(time.time())}"
    sg = ec2.create_security_group(
        GroupName=name,
        Description="SSH ingress for SOCKS5 proxy",
        VpcId=vpc_id,
    )
    sg_id = sg["GroupId"]
    ec2.authorize_security_group_ingress(
        GroupId=sg_id,
        IpPermissions=[{
            "IpProtocol": "tcp", "FromPort": 22, "ToPort": 22,
            "IpRanges": [{"CidrIp": cidr, "Description": "ssh-from-me"}],
        }],
    )
    state["security_group_id"] = sg_id
    state["security_group_created_by_us"] = True
    print(f"created security group {sg_id} allowing SSH from {cidr}")
    return sg_id


def subnet_for_az(ec2, cfg: dict, az: str) -> str:
    if cfg["network"].get("subnet_id"):
        return cfg["network"]["subnet_id"]
    subs = ec2.describe_subnets(Filters=[
        {"Name": "availability-zone", "Values": [az]},
        {"Name": "default-for-az", "Values": ["true"]},
    ])["Subnets"]
    if not subs:
        sys.exit(f"no default subnet in {az}; set network.subnet_id")
    return subs[0]["SubnetId"]


def tag_list(cfg: dict) -> list[dict]:
    return [{"Key": k, "Value": str(v)} for k, v in cfg.get("tags", {}).items()]


# ---------- commands ----------

def cmd_cheapest(cfg: dict) -> None:
    sess = aws_session(cfg)
    ec2 = sess.client("ec2")
    ranked = rank_candidates(ec2, cfg)
    print("rank  type            az              $/hr")
    for i, (t, az, price) in enumerate(ranked[:10], 1):
        print(f"{i:>4}  {t:<14}  {az:<14}  {price:.5f}")
    print("\nnote: price is not capacity — `up` will try these in order.")


# Errors where it's worth skipping to the next (type, AZ) candidate.
_RETRY_ERROR_CODES = {
    "InsufficientInstanceCapacity",
    "Unsupported",
    "SpotMaxPriceTooLow",
    "InstanceLimitExceeded",
    "MaxSpotInstanceCountExceeded",
}


def _try_run_instance(ec2, *, ami, itype, key_name, subnet_id, sg_id, tags):
    return ec2.run_instances(
        ImageId=ami,
        InstanceType=itype,
        MinCount=1, MaxCount=1,
        KeyName=key_name,
        NetworkInterfaces=[{
            "DeviceIndex": 0,
            "SubnetId": subnet_id,
            "Groups": [sg_id],
            "AssociatePublicIpAddress": True,
        }],
        InstanceMarketOptions={
            "MarketType": "spot",
            "SpotOptions": {
                "SpotInstanceType": "one-time",
                "InstanceInterruptionBehavior": "terminate",
            },
        },
        TagSpecifications=[{
            "ResourceType": "instance",
            "Tags": tags + [{"Key": "Name", "Value": "socks5-proxy"}],
        }],
    )


def cmd_up(cfg: dict) -> None:
    state = load_state()
    if state.get("instance_id"):
        sys.exit(f"instance already tracked: {state['instance_id']} (run `down` first)")

    sess = aws_session(cfg)
    ec2 = sess.client("ec2")
    ssm = sess.client("ssm")

    forced = cfg["instance"].get("type")
    if forced:
        # Rank only AZs for the forced type so we still fall back across AZs.
        resp = ec2.describe_spot_price_history(
            InstanceTypes=[forced],
            ProductDescriptions=["Linux/UNIX"],
            StartTime=time.time() - 60,
        )["SpotPriceHistory"]
        if not resp:
            sys.exit(f"no spot price for {forced}")
        candidates = sorted(
            ((p["InstanceType"], p["AvailabilityZone"], float(p["SpotPrice"]))
             for p in resp),
            key=lambda x: x[2],
        )
    else:
        candidates = rank_candidates(ec2, cfg)

    key_name = ensure_key_pair(ec2, cfg, state)
    sg_id = ensure_security_group(ec2, cfg, state)
    # Persist key+SG immediately so a partial failure still allows `down` cleanup.
    save_state(state)

    ami_cache: dict[str, str] = {}
    last_err: Exception | None = None
    iid = itype = az = None
    price = 0.0

    for itype, az, price in candidates:
        arch = arch_for_type(itype)
        ami = ami_cache.get(arch) or resolve_ami(ssm, cfg, itype)
        ami_cache[arch] = ami
        try:
            subnet_id = subnet_for_az(ec2, cfg, az)
        except SystemExit as e:
            print(f"skip {itype}@{az}: {e}")
            continue
        print(f"trying {itype} @ {az} (spot ~${price:.5f}/hr, AMI {ami})...")
        try:
            resp = _try_run_instance(
                ec2, ami=ami, itype=itype, key_name=key_name,
                subnet_id=subnet_id, sg_id=sg_id, tags=tag_list(cfg),
            )
            iid = resp["Instances"][0]["InstanceId"]
            break
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "")
            if code in _RETRY_ERROR_CODES:
                print(f"  -> {code}: {e.response['Error'].get('Message', '')}")
                last_err = e
                continue
            raise

    if iid is None:
        sys.exit(f"all {len(candidates)} candidates failed; last error: {last_err}")
    print(f"requested spot instance {iid}; waiting for running state...")
    waiter = ec2.get_waiter("instance_running")
    waiter.wait(InstanceIds=[iid], WaiterConfig={"Delay": 5, "MaxAttempts": 60})
    info = ec2.describe_instances(InstanceIds=[iid])["Reservations"][0]["Instances"][0]
    public_ip = info.get("PublicIpAddress")
    state.update({
        "instance_id": iid,
        "instance_type": itype,
        "az": az,
        "public_ip": public_ip,
        "ami": ami,
    })
    save_state(state)
    print(f"instance {iid} running at {public_ip}")
    print("waiting ~20s for sshd to be reachable...")
    time.sleep(20)
    print(f"run:  python proxy.py tunnel")


def cmd_status(cfg: dict) -> None:
    state = load_state()
    if not state.get("instance_id"):
        print("no tracked instance")
        return
    sess = aws_session(cfg)
    ec2 = sess.client("ec2")
    try:
        info = ec2.describe_instances(InstanceIds=[state["instance_id"]])
        inst = info["Reservations"][0]["Instances"][0]
        print(json.dumps({
            "instance_id": inst["InstanceId"],
            "state": inst["State"]["Name"],
            "type": inst["InstanceType"],
            "public_ip": inst.get("PublicIpAddress"),
            "az": inst["Placement"]["AvailabilityZone"],
            "launch_time": inst["LaunchTime"].isoformat(),
        }, indent=2))
    except ClientError as e:
        print(f"describe failed: {e}")


def cmd_tunnel(cfg: dict) -> None:
    state = load_state()
    if not state.get("public_ip"):
        sys.exit("no instance up — run `up` first")
    ssh = shutil.which("ssh")
    if not ssh:
        sys.exit("ssh not found in PATH")
    key_path = state.get("key_path")
    cmd: list[str] = [
        ssh, "-N",
        "-D", f"{cfg['tunnel']['bind_address']}:{cfg['tunnel']['local_port']}",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "ServerAliveInterval=30",
        "-o", "ExitOnForwardFailure=yes",
    ]
    if key_path:
        cmd += ["-i", key_path]
    cmd += cfg["tunnel"].get("extra_args", [])
    cmd += [f"ec2-user@{state['public_ip']}"]
    print(f"SOCKS5 listening on {cfg['tunnel']['bind_address']}:{cfg['tunnel']['local_port']}")
    print("Ctrl-C to stop. Configure your browser to use SOCKS5 at the above address.")
    print(f"$ {' '.join(cmd)}")
    try:
        subprocess.run(cmd, check=False)
    except KeyboardInterrupt:
        pass


def cmd_down(cfg: dict, keep_sg: bool, keep_key: bool) -> None:
    state = load_state()
    if not state:
        print("nothing to tear down")
        return
    sess = aws_session(cfg)
    ec2 = sess.client("ec2")

    iid = state.get("instance_id")
    if iid:
        print(f"terminating {iid}...")
        try:
            ec2.terminate_instances(InstanceIds=[iid])
            ec2.get_waiter("instance_terminated").wait(
                InstanceIds=[iid], WaiterConfig={"Delay": 5, "MaxAttempts": 60})
        except ClientError as e:
            print(f"terminate failed (ignoring): {e}")

    sg_id = state.get("security_group_id")
    if sg_id and state.get("security_group_created_by_us") and not keep_sg:
        try:
            ec2.delete_security_group(GroupId=sg_id)
            print(f"deleted security group {sg_id}")
        except ClientError as e:
            print(f"sg delete failed (ignoring): {e}")

    key_name = state.get("key_name")
    if key_name and state.get("key_created_by_us") and not keep_key:
        try:
            ec2.delete_key_pair(KeyName=key_name)
            print(f"deleted key pair {key_name}")
        except ClientError as e:
            print(f"key delete failed (ignoring): {e}")
        kp = state.get("key_path")
        if kp and Path(kp).exists():
            Path(kp).unlink()

    STATE_PATH.unlink(missing_ok=True)
    print("done.")


# ---------- entry ----------

def main() -> None:
    p = argparse.ArgumentParser(prog="proxy")
    p.add_argument("--config", default=str(ROOT / "config.yaml"))
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("up")
    sub.add_parser("status")
    sub.add_parser("tunnel")
    sub.add_parser("cheapest")
    down = sub.add_parser("down")
    down.add_argument("--keep-sg", action="store_true")
    down.add_argument("--keep-key", action="store_true")
    args = p.parse_args()
    cfg = load_config(Path(args.config))

    if args.cmd == "up":
        cmd_up(cfg)
    elif args.cmd == "status":
        cmd_status(cfg)
    elif args.cmd == "tunnel":
        cmd_tunnel(cfg)
    elif args.cmd == "cheapest":
        cmd_cheapest(cfg)
    elif args.cmd == "down":
        cmd_down(cfg, keep_sg=args.keep_sg, keep_key=args.keep_key)


if __name__ == "__main__":
    main()
