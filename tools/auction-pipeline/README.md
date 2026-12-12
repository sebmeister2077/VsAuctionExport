# Auction pipeline (reference implementation)

The code in this folder turns vintagestory-auction-export snapshot envelopes into a computed auction-analytics
dataset. It is the same code the reference receiving backend runs. Any host that accepts the mod's
webhook can run it as-is or adapt it. See [../../DATA_PROCESSING.md](../../DATA_PROCESSING.md) for
the full description.

| File | What it is |
| --- | --- |
| `convert_snapshot.py` | Standalone converter: envelope(s) from **one** server → `listings.json`, `summary.json`, `items.json`, `manifest.json`. Reproduces the receiver plus the rebuild. |
| `auction_merge.py` | N-way lattice merge of auction records. |
| `process_auction_data.py` | Dedup, item decoding (`Item.RawHex`, or `ClassId`/`Id`/`StackSize` when absent) and statistics. |

Requires Python 3.9+ and no third-party packages.

```powershell
python convert_snapshot.py snapshot.json --history history.jsonl --out out
```

Each server's economy is independent. Keep a separate `--history` file and `--out` folder per
server; the converter refuses envelopes from more than one `serverId` in a single run.

`process_auction_data.py` also has `--publish-r2*` options. Those only work inside the backend
repository it was copied from, with that host's storage credentials.
