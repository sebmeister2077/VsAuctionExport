# VsAuctionExport

A standalone **server-side** Vintage Story mod (1.22, `net10.0`) that periodically snapshots
**every** Auction House listing — including the terminal `Expired` / `SoldRetrieved` states the
public API omits — applies field-level privacy controls, and POSTs a signed, gzipped JSON envelope
to a configurable webhook. All network I/O runs off the tick thread with retry + disk-spool
fallback so it never stalls or crashes the server.

> **All listings are recorded on every snapshot**, even ones already collected (retrieved). The
> full auction dictionary is read via reflection because the public `GetActiveAuctions()` only
> returns `Active` + `Sold`.

See [PLAN.md](PLAN.md) for design rationale and grounding facts.

## How it works

1. On `StartServerSide` it loads/creates `ModConfig/VsAuctionExport.json`, resolves
   `ModSystemAuction`, and reflects its protected `auctionsData.auctions` dictionary.
2. A 60s tick listener checks the schedule (rolling `IntervalHours`, default 24h, or a fixed
   `PostAtUtcHour`) and drains any spooled payloads.
3. When due, it builds the snapshot **on the game thread** (safe access to auction/world data),
   then serializes + gzips + POSTs it **off-thread** with retries. On final failure the payload is
   spooled to disk and re-posted next cycle / on startup.

## Payload

The gzipped (`Content-Encoding: gzip`) body is an envelope:

```jsonc
{
  "schemaVersion": 1,
  "serverId": "…",
  "snapshotUtc": "2026-07-28T12:00:00.0000000Z",
  "snapshotId": "…",
  "count": 123,
  "configFingerprint": "…",      // hash of the privacy toggles
  "auctions": [
    {
      "AuctionId": 42, "State": "Expired", "MoneyCollected": false, "WithDelivery": true,
      "Price": 120, "TraderCut": 6,
      "PostedTotalHours": 1000.0, "ExpireTotalHours": 1168.0, "RetrievableTotalHours": 1200.0,
      "SellerName": "…", "SellerUid": "…", "BuyerName": "…", "BuyerUid": "…",
      "SrcX": 512000, "SrcY": 110, "SrcZ": 512000, "SrcAuctioneerEntityId": 1,
      "DstX": 0, "DstY": 0, "DstZ": 0, "DstAuctioneerEntityId": 0,
      "Item": { "ClassId": 1, "Id": 55, "StackSize": 4, "Code": "game:ingot-copper",
                "Name": "Copper ingot", "RawHex": "…", "Attributes": { } },
      "observedUtc": "…", "lastObservedUtc": "…"
    }
  ]
}
```

Field names mirror `Vintagestory.GameContent.Auction` and the consumer JSONL schema
(`extract-VS-waypoints/backend/process_auction_data.py`), so the `auctions` array can be appended
to `auction-events.jsonl` and processed unchanged.

## Authentication

Configured under `Auth.Mode`:

- `Hmac` (default) — headers `X-Timestamp`, `X-Signature: sha256=<hex>`, `X-Snapshot-Id`. The
  signature is `HMAC-SHA256(HmacSecret, "<X-Timestamp>." + <uncompressed JSON body>)`.
- `Bearer` — `Authorization: Bearer <BearerToken>`.
- `None`.

HTTPS is required unless `AllowInsecureHttp: true`. TLS certificate validation is never disabled.

## Configuring the mod

1. Install the mod and **start the server once**. On first start it writes a fully-populated default
   config with an auto-generated `ServerId` and anonymization salt to:

   ```
   <server data folder>/ModConfig/VsAuctionExport.json
   ```

   (`<server data folder>` is your Vintage Story data path — the same place that holds `Saves/` and
   `Logs/`, set by `--dataPath` or the `VINTAGE_STORY_DATA` env var; run `/auctionexport status` to
   see the exact path.)
2. Edit that JSON file — set `WebhookUrl`, `Auth.HmacSecret`, and any privacy toggles.
3. Apply the changes **without restarting** by running `/auctionexport reload` in the server console
   (or as an admin in chat). The config is re-read, validated/clamped, and applied immediately; the
   schedule, webhook, auth, and privacy settings all take effect on the next sync.

Secrets (`Auth.HmacSecret` / `Auth.BearerToken`) should be set **in the file**, not via chat — chat
input can be logged. `reload` is the intended way to pick them up.

## Config (`ModConfig/VsAuctionExport.json`)

| Key | Default | Notes |
| --- | --- | --- |
| `Enabled` | `true` | Master switch. Toggle it live with `/auctionexport reload`. |
| `WebhookUrl` | `""` | Destination. HTTPS required by default. |
| `AllowInsecureHttp` | `false` | Opt-in to plain HTTP. |
| `ServerId` | auto | Included in the envelope. |
| `IntervalHours` | `24` | Rolling interval between posts. |
| `PostAtUtcHour` | `-1` | `0..23` = fixed daily UTC hour instead of the interval. |
| `Auth.Mode` | `Hmac` | `None` / `Hmac` / `Bearer`. |
| `Auth.HmacSecret` / `Auth.BearerToken` | `""` | Shared secret / token. |
| `Net.*` | | `TimeoutSeconds` 30, `MaxRetries` 4, `BackoffSeconds` 2, `MaxJitterSeconds` 1.5, `FailureCooldownSeconds` 300. |
| `Spool.Dir` / `Spool.MaxFiles` | `VsAuctionExport/spool` / 200 | Disk fallback (under `ModConfig`). Oldest files dropped past the cap. |
| `Spool.MaxBytes` | `268435456` (256 MB) | Total spool byte budget; oldest dropped when exceeded. `0` = no byte cap. |
| `Spool.CompressOnDisk` | `true` | Gzip spooled payloads on disk. |
| `Spool.DeadLetterMaxFiles` | `100` | Cap on the `dead/` folder (permanently-rejected payloads). |
| `Fields.Include*` | `true` | Per-column toggles (identity, prices, timestamps, trader locations, item attributes, raw item hex). |
| `Fields.AnonymizeUsers` | `true` | Replace UIDs/names with a stable salted HMAC hash. |
| `Fields.AnonymizationSalt` | auto | Auto-generated on first run. |
| `Fields.States` | `[]` (all) | Restrict to e.g. `["Sold","Expired"]`. |

## Reliability & failure handling

Delivery never blocks or crashes the server tick — the snapshot is built on the game thread, then
serialized, gzipped, and POSTed on a background task.

- **Retries** — each post makes `MaxRetries + 1` attempts with exponential backoff + jitter.
- **Spool** — a payload that still fails (network down, 5xx, timeout) is written to `Spool.Dir`
  (optionally gzipped) and re-posted oldest-first on later ticks / on startup.
- **Bounded disk** — the spool is capped by **both** a file count (`MaxFiles`) and a byte budget
  (`MaxBytes`); the oldest files are dropped first, so disk use can never grow unbounded. During a
  permanent outage you keep the most recent snapshots up to those caps (200 daily snapshots ≈ 200
  days of history by default).
- **Dead-letter** — a payload the webhook *permanently* rejects (a persistent `4xx`) or a corrupt
  spool file is moved to `Spool.Dir/dead/` instead of blocking the queue. This prevents one poison
  payload from wedging every newer snapshot behind it (head-of-line blocking).
- **Drain cooldown** — after a drain stalls (webhook unreachable), further drains are suppressed for
  `FailureCooldownSeconds` so a long outage doesn't hammer the endpoint every tick.

## Commands

All require the `controlserver` privilege.

- `/auctionexport now` — build and post a snapshot immediately (runs in the background).
- `/auctionexport status` — enabled/active flags, webhook + auth mode, schedule, **last attempt**,
  **last success**, last result, **next sync + time until**, whether a snapshot is in flight, spool
  pending count/size, dead-letter count, and any active drain cooldown.
- `/auctionexport drain` — force an immediate spool drain (clears any cooldown and retries
  undelivered snapshots now).
- `/auctionexport reload` — re-read `ModConfig/VsAuctionExport.json` from disk and apply it live
  (no server restart), including toggling `Enabled`.


## Build

```powershell
dotnet build -c Debug
```

References the local game DLLs under `%APPDATA%\Vintagestory` (override with the `VintagestoryDir`
MSBuild property). Copy the built `VsAuctionExport.dll` + `modinfo.json` into the server's `Mods/`.
