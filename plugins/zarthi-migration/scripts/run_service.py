#!/usr/bin/env python3
"""Plan or run the active service's packaged Spring Boot app on loopback."""
import argparse
import hashlib
import json
import re
import socket
import subprocess
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import zmlib  # noqa: E402


def service_plan(cfg, args):
    active = zmlib.active_endpoint(cfg)
    if not active or not re.fullmatch(r"[a-z0-9-]+", active[0]):
        raise ValueError("activate a service migration unit first")
    service = active[0]
    if "/" in args.jar or "\\" in args.jar or not args.jar.endswith(".jar"):
        raise ValueError("--jar must be a filename in the active service's target folder")
    root = zmlib.app_repo(cfg)
    folder = root / "backend" / "services" / service / "target"
    artifact = folder / args.jar
    if artifact.resolve().parent != folder or not artifact.is_file():
        raise ValueError("build the service package and choose its JAR in the target folder")
    with zipfile.ZipFile(artifact) as bundle:
        if "BOOT-INF/classes/" not in bundle.namelist():
            raise ValueError("choose an executable Spring Boot JAR")
    digest = hashlib.sha256()
    with artifact.open("rb") as file:
        for block in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(block)
    return {"service": service, "profile": args.profile, "port": args.port, "jar": str(artifact),
            "sha256": digest.hexdigest(), "host": "127.0.0.1"}


def start_service(cfg, plan, digest):
    zmlib.require_approval("local_service", env="dev", action_hash=digest, cfg=cfg)
    with socket.socket() as check:
        check.bind((plan["host"], plan["port"]))
    zmlib.require_approval("local_service", env="dev", action_hash=digest, consume=True, cfg=cfg)
    command = ["java", "-jar", plan["jar"], f"--server.address={plan['host']}",
               f"--server.port={plan['port']}", f"--spring.profiles.active={plan['profile']}"]
    # The service keeps its normal environment. Suppress its console output because it may log credentials.
    return subprocess.run(command, cwd=zmlib.app_repo(cfg), stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan", "start"))
    parser.add_argument("--jar", required=True, help="executable JAR filename in the active service target folder")
    parser.add_argument("--port", required=True, type=int, metavar="1024-65535")
    parser.add_argument("--profile", required=True, choices=("local", "dev"))
    args = parser.parse_args(argv)
    if not 1024 <= args.port <= 65535:
        parser.error("--port must be between 1024 and 65535")
    try:
        cfg = zmlib.load_config()
        plan = service_plan(cfg, args)
        digest = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
        if args.action == "plan":
            request = zmlib.create_pending("local_service", env="dev", action_hash=digest, cfg=cfg, dedupe=True,
                                          summary=f"start {plan['service']} on loopback:{args.port}, {args.profile} profile, "
                                                  f"JAR {plan['sha256'][:12]}")
            print(json.dumps({**plan, "approval": "approve " + request["id"]}, indent=2))
            return 0
        return start_service(cfg, plan, digest)
    except zmlib.ApprovalMissing as exc:
        print(f"{exc}; run run_service.py plan for this build", file=sys.stderr)
        return zmlib.EXIT_APPROVAL
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        print(f"local service: {exc}", file=sys.stderr)
        return zmlib.EXIT_ENV
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
