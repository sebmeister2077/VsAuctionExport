#!/usr/bin/env python3
"""Convert vintagestory-auction-export snapshot envelopes into an auction-analytics dataset.

This reproduces, offline, what the reference receiving backend does with every
POST to its webhook (``/api/contribute-auctions``) and on the rebuild that
follows, for ONE server (each server's economy is independent):

1. ``to_record`` / ``plausible``  -- per-auction conversion and sanity gate.
2. ``auction_merge.merge_events`` -- lattice-merge each snapshot into the
   server's cumulative history.
3. ``process_auction_data.build_artifacts`` -- dedup, decode ``Item.RawHex``,
   compute per-listing and aggregate stats.
4. ``write_json`` / ``write_manifest`` -- write ``listings.json``,
   ``summary.json``, ``items.json`` and ``manifest.json`` (the format read by
   the Auction Cairn Analytics client mod).

Usage::

    python convert_snapshot.py snapshot1.json [snapshot2.json.gz ...] \
        [--history history.jsonl] [--registry registry.json] [--out out/]

Inputs may be plain or gzipped envelope JSON (e.g. files from the mod's
``spool/`` or ``spool/dead/`` folders), all from the same ``serverId``.
``--history`` is that server's cumulative JSONL; when given it is read first and
written back merged, so successive runs accumulate history like the backend.

Requires Python 3.9+, no third-party packages.
"""

from __future__ import annotations

import argparse
import gzip
import json
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List

sys.path.insert(0, str(Path(__file__).resolve().parent))

import auction_merge  # noqa: E402
import process_auction_data as pad  # noqa: E402

# Backend default for AUCTION_MAX_WORLD_COORD (configurable there via env).
MAX_WORLD_COORD = 1_100_000


def to_record(a: Dict[str, Any]) -> Dict[str, Any]:
    """One envelope auction -> shared record schema (nulls dropped)."""
    rec = {k: v for k, v in a.items() if v is not None}
    if "InitialDurationHours" not in rec:
        posted, expire = rec.get("PostedTotalHours"), rec.get("ExpireTotalHours")
        if posted is not None and expire is not None and expire > posted:
            rec["InitialDurationHours"] = expire - posted
    return rec


def plausible(rec: Dict[str, Any]) -> bool:
    if not isinstance(rec.get("AuctionId"), int):
        return False
    for k in ("SrcX", "SrcZ", "DstX", "DstZ"):
        v = rec.get(k)
        if v is not None and (not isinstance(v, (int, float)) or abs(v) > MAX_WORLD_COORD):
            return False
    return True


def read_envelope(path: Path) -> Dict[str, Any]:
    data = path.read_bytes()
    if data[:2] == b"\x1f\x8b":
        data = gzip.decompress(data)
    return json.loads(data.decode("utf-8"))


def read_jsonl(path: Path) -> Iterable[Dict[str, Any]]:
    if not path.exists():
        return []
    return auction_merge.iter_json_lines(path.read_text(encoding="utf-8").splitlines())


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("snapshots", nargs="+", type=Path, help="Envelope JSON files (optionally gzipped)")
    ap.add_argument("--history", type=Path, help="Cumulative JSONL to merge into and update")
    ap.add_argument("--registry", type=Path, help="Optional game registry JSON (only needed for item names when Item.Name/Code are absent)")
    ap.add_argument("--out", type=Path, default=Path("out"), help="Output directory (default: ./out)")
    args = ap.parse_args()

    sources: List[Iterable[Dict[str, Any]]] = []
    if args.history:
        sources.append(read_jsonl(args.history))

    envelopes = sorted(
        ((p, read_envelope(p)) for p in args.snapshots), key=lambda pe: pe[1].get("snapshotUtc", "")
    )
    server_ids = {env.get("serverId") or "" for _, env in envelopes}
    if len(server_ids) > 1:
        raise SystemExit(
            f"[abort] envelopes come from {len(server_ids)} servers ({', '.join(sorted(server_ids))}). "
            "Each server's economy is independent: run once per server with its own --history/--out."
        )

    for path, env in envelopes:
        recs = [to_record(a) for a in env.get("auctions") or []]
        accepted = [r for r in recs if plausible(r)]
        print(f"{path.name}: serverId={env.get('serverId')} serverName={env.get('serverName') or '-'} "
              f"snapshotUtc={env.get('snapshotUtc')} auctions={len(recs)} accepted={len(accepted)}")
        sources.append(accepted)

    merged = auction_merge.merge_events(sources)
    print(f"merged -> {len(merged):,} unique auctions")

    if args.history:
        args.history.parent.mkdir(parents=True, exist_ok=True)
        with args.history.open("w", encoding="utf-8") as fh:
            for rec in merged:
                fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
        print(f"updated history {args.history}")

    registry = pad.load_registry(args.registry) if args.registry else pad.registry_from_dict({})
    records, summary, items = pad.build_artifacts(merged, item_map={}, registry=registry, known_codes=set())
    print(f"{len(records):,} listings, {len(items):,} items")

    out = args.out
    files = [out / "listings.json", out / "summary.json", out / "items.json"]
    pad.write_json(files[0], records)
    pad.write_json(files[1], summary)
    pad.write_json(files[2], items)
    pad.write_manifest(out, files)


if __name__ == "__main__":
    main()
