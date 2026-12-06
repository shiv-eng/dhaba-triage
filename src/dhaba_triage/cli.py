"""``dhaba-triage run-all`` - push every ticket in a file through POST /triage.

Goes through the real HTTP app (in-process), not the service object, so the
output is exactly what a support tool would receive. Uses a throwaway database
unless ``--db`` is given, and posts every ticket twice to show the second
call is a replay.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

from fastapi.testclient import TestClient

from .app import create_app
from .config import Settings


def _row(r: dict) -> str:
    refund = r["refund"]
    money = f"{refund['decision']} Rs {refund['amount_inr']}" if refund["amount_inr"] else refund["decision"]
    return (f"| {r['ticket_id']} | {r['category']} | {r['severity']} | {money} (`{refund['policy_rule']}`) "
            f"| {'yes' if r['needs_human'] else 'no'} | {r['confidence']['score']:.2f} | {r['source']} |")


def run_all(tickets_path: Path, out_dir: Path, db_path: Path | None) -> int:
    tickets = json.loads(tickets_path.read_text(encoding="utf-8"))["tickets"]
    with tempfile.TemporaryDirectory() as tmp:
        settings = replace(Settings.from_env(), db_path=db_path or Path(tmp) / "run.sqlite3")
        with TestClient(create_app(settings)) as client:
            results, replays_ok = [], True
            for ticket in tickets:
                first = client.post("/triage", json=ticket)
                first.raise_for_status()
                second = client.post("/triage", json=ticket)
                second.raise_for_status()
                a, b = first.json(), second.json()
                replays_ok &= b["idempotent_replay"] and {**b, "idempotent_replay": False} == a
                results.append(a)

    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    table = ["| ticket | category | severity | refund | human | conf | source |",
             "|---|---|---|---|---|---|---|", *map(_row, results)]
    (out_dir / "results.md").write_text("\n".join(table) + "\n", encoding="utf-8", newline="\n")
    print("\n".join(table))
    print(f"\nsecond POST of every ticket was an identical replay: {replays_ok}", file=sys.stderr)
    return 0 if replays_ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="dhaba-triage")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run-all", help="triage every ticket in a file")
    run.add_argument("tickets", type=Path, nargs="?", default=Path("data/dhaba_tickets.json"))
    run.add_argument("--out", type=Path, default=Path("results"))
    run.add_argument("--db", type=Path, default=None, help="persist to this sqlite file instead of a temp one")
    args = parser.parse_args(argv)
    return run_all(args.tickets, args.out, args.db)


if __name__ == "__main__":
    raise SystemExit(main())
