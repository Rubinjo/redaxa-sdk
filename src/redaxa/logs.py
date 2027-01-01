"""Streaming UTF-8 text/JSONL filter. Diagnostic output is counts only."""

import argparse
import json
import sys
from typing import BinaryIO

from .client import Redaxa
from .integrations._telemetry import parse_json, protect_content

_MAX_LINE = 1_000_000


def filter_logs(
    client, source: BinaryIO, sink: BinaryIO, *, jsonl: bool, destination: str | None = None
) -> int:
    dropped = 0
    while raw := source.readline(_MAX_LINE + 1):
        if len(raw) > _MAX_LINE:
            while raw and not raw.endswith(b"\n"):
                raw = source.readline(_MAX_LINE + 1)
            dropped += 1
            continue
        try:
            text = raw.decode("utf-8").removesuffix("\n").removesuffix("\r")
            if jsonl:
                safe = protect_content(client, parse_json(text), destination)
                output = json.dumps(safe, ensure_ascii=False, allow_nan=False)
            else:
                output = protect_content(client, text, destination)
                if "\n" in output or "\r" in output:
                    raise ValueError("Invalid line")
            line = (output + "\n").encode("utf-8")
        except Exception:
            dropped += 1
            continue
        sink.write(line)
        sink.flush()
    return dropped


def client_options(parser):
    policy = parser.add_mutually_exclusive_group()
    policy.add_argument("--policy", help="Local YAML policy path")
    policy.add_argument(
        "--managed-policy", action="store_true", help="Use the keyed gateway policy"
    )
    parser.add_argument("--destination", help="Policy destination")
    parser.add_argument("--local", action="store_true", help="Use the in-process recognizer")


def open_client(args):
    if args.local and args.managed_policy:
        raise ValueError("Managed policy requires HTTP")
    create = Redaxa.local if args.local else Redaxa
    return create(policy=args.policy, managed_policy=args.managed_policy)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--format", choices=["jsonl", "text"], default="jsonl")
    client_options(parser)
    args = parser.parse_args()
    try:
        with open_client(args) as client:
            dropped = filter_logs(
                client,
                sys.stdin.buffer,
                sys.stdout.buffer,
                jsonl=args.format == "jsonl",
                destination=args.destination,
            )
    except Exception:
        print("Log filter failed", file=sys.stderr)
        return 2
    print(f"dropped={dropped}", file=sys.stderr)
    return int(bool(dropped))


if __name__ == "__main__":
    sys.exit(main())
