#!/usr/bin/env python3
"""Read config values with secrets redacted.

  config_get.py get <dotted.key>                 from config.json
  config_get.py yaml <service> <dotted.key>      from the service's src/main/resources/application.yaml
Values that look secret print as <redacted>. Use --json for JSON output.
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import zmlib  # noqa: E402


def lookup(cfg, args):
    if args.source == "get":
        return args.key, zmlib.yaml_get(cfg, args.key) if args.key else cfg
    path = zmlib.service_yaml_path(args.service, cfg)
    try:
        data = zmlib.parse_yaml(path.read_text())
    except OSError:
        raise FileNotFoundError(f"application.yaml for {args.service}")
    return args.key, zmlib.yaml_get(data, args.key)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="config_get.py", description="redacted config reader")
    ap.add_argument("--json", action="store_true")
    sp = ap.add_subparsers(dest="source", required=True)
    g = sp.add_parser("get")
    g.add_argument("key")
    y = sp.add_parser("yaml")
    y.add_argument("service")
    y.add_argument("key")
    args = ap.parse_args(argv)
    try:
        cfg = zmlib.load_config()
    except zmlib.ConfigMissing as e:
        return e.code
    try:
        key, val = lookup(cfg, args)
    except FileNotFoundError as e:
        print(f"config_get: not found: {e}", file=sys.stderr)
        return zmlib.EXIT_USAGE
    zmlib.append_event(cfg=cfg, event="config_get", tool="config_get.py", detail=f"{args.source} {key}")
    if val is None:
        print(f"config_get: {key} not set (or unsupported list/anchor)", file=sys.stderr)
        return zmlib.EXIT_FINDINGS
    red = zmlib.redact_tree(val, key)
    if args.json or isinstance(red, (dict, list)):
        print(json.dumps(red, indent=2))
    else:
        print(red)
    return zmlib.EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
