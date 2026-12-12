# vintagestory-auction-export

> The repository was renamed from `VsAuctionExport`. The mod itself keeps its original identifiers
> (modid `vsauctionexport`, `VsAuctionExport.dll`, `ModConfig/VsAuctionExport.json`) so existing
> server installs and configs keep working.

A standalone **server-side** Vintage Story mod (1.22, `net10.0`) that tracks **every** Auction
House listing — including the terminal `Expired` / `SoldRetrieved` states the public API omits,
and completed auctions the game deletes between snapshots — applies field-level privacy controls,
and periodically POSTs a signed, gzipped JSON envelope to a configurable webhook. All network I/O
runs off the tick thread with retry + disk-spool fallback so it never stalls or crashes the server.

> **No completed auction is missed.** Vanilla deletes an auction from memory once it is fully
> settled (item + money collected, or an expired/cancelled item retrieved), and it does so only
> inside `ModSystemAuction.RetrieveAuction`. The mod hooks that method (Harmony): **every time a
> player collects** — buyer picks up the item, seller cancels, retrieves an expired item, or
> collects the money — the auction's exact final record is saved immediately to
> `ModConfig/VsAuctionExport/settled-pending.jsonl`. It stays there (surviving restarts) until it
> has been included in an export. As a fallback, the full auction dictionary (read via reflection;
> the public `GetActiveAuctions()` only returns `Active` + `Sold`) is also reconciled every 60
> seconds.

> **Privacy notice for server owners:** by default the export includes **player names and UIDs in
> plaintext** (`Fields.AnonymizeUsers: false`). If the receiving service publishes the data, those
> names become public. Tell your players, or set `AnonymizeUsers: true` or disable the identity
> fields. See [Fields](#fields--what-data-leaves-the-server-privacy).

See [PLAN.md](PLAN.md) for design rationale and grounding facts.

## How it works

1. On `StartServerSide` it loads/creates `ModConfig/VsAuctionExport.json`, resolves
   `ModSystemAuction`, reflects its protected `auctionsData.auctions` dictionary, and patches
   `RetrieveAuction` so each collection is recorded the moment it happens.
2. A 60s tick listener reconciles its tracker with the auction dictionary (fallback for the hook),
   checks the schedule (rolling `IntervalHours`, default 24h, or a fixed `PostAtUtcHour`), and
   drains any spooled payloads.
3. When due, it builds the snapshot **on the game thread** (safe access to auction/world data). The
   snapshot holds every current auction plus every auction settled since the last export. It is
   then serialized, gzipped, and POSTed **off-thread** with retries. On final failure the payload is
   spooled to disk and re-posted next cycle or on startup.

## Payload

The gzipped (`Content-Encoding: gzip`) body is an envelope:

```jsonc
{
  "schemaVersion": 1,
  "serverId": "…",
  "serverName": "…",
  "snapshotUtc": "2026-07-28T12:00:00.0000000Z",
  "snapshotId": "…",
  "count": 123,
  "configFingerprint": "…",      // hash of the privacy toggles
  "auctions": [
    {
      "AuctionId": 42, "State": "Expired", "MoneyCollected": false, "WithDelivery": true,
      "Price": 120, "TraderCut": 6,
      "PostedTotalHours": 1000.0, "ExpireTotalHours": 1168.0, "RetrievableTotalHours": 1200.0,
      "InitialDurationHours": 168.0,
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
(The Cairn backend's `backend/process_auction_data.py`, copied to
[tools/auction-pipeline/process_auction_data.py](tools/auction-pipeline/process_auction_data.py)), so the `auctions` array can be appended
to `auction-events.jsonl` and processed unchanged. `observedUtc` is when the mod first saw the
auction (since the last server start), and `lastObservedUtc` is the last time it was seen.

## Data processing

[DATA_PROCESSING.md](DATA_PROCESSING.md) documents how the reference receiving backend processes
these snapshots: per-server datasets, conversion, cumulative merge, item decoding, statistics, the
published schema, and which fields become public. The processing scripts, plus an offline converter
any host can use, are in [tools/auction-pipeline/](tools/auction-pipeline/).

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

## Configuration reference (`ModConfig/VsAuctionExport.json`)

The file is plain JSON. **Enums are written as numbers** (e.g. `Auth.Mode: 1`), so the exact numeric
values are listed below. After editing, run `/auctionexport reload` to apply without a restart.
Out-of-range values are automatically clamped on load and written back.

### Top level

| Key | Type | Default | What it does |
| --- | --- | --- | --- |
| `Enabled` | bool | `true` | Master on/off switch. When `false`, no snapshots are taken or posted (the `/auctionexport` commands still respond). Can be toggled live via `reload`. |
| `WebhookUrl` | string | `""` | The HTTP(S) endpoint each snapshot is POSTed to. Must be an absolute URL. Empty = nothing is sent (snapshots are skipped with a log warning). |
| `AllowInsecureHttp` | bool | `false` | If `false`, a non-`https://` `WebhookUrl` is refused. Set `true` only to allow plain `http://` (e.g. a localhost receiver). TLS certificate validation is never disabled either way. |
| `ServerId` | string | auto | Identifier for this server, included in every envelope. A receiver keeps each ServerId's data as a separate economy, so keep it stable for the life of a world. Use a new one when you start a new world, so its auction ids don't collide with the old world's. Auto-generated (random) on first run; you can change it to something friendly before the first export. |
| `ServerName` | string | `""` | Display name sent as `serverName` with every snapshot. Empty = the server's own configured name (`ServerName` in `serverconfig.json`). |
| `IntervalHours` | number | `24` | **Rolling** schedule: post this many real-time hours after the last *attempt*. Used only when `PostAtUtcHour` is `-1`. Minimum `0.1`. |
| `PostAtUtcHour` | int | `-1` | **Fixed-hour** schedule: `0`–`23` = post once per day at that UTC hour (e.g. `3` = 03:00 UTC daily). `-1` disables fixed-hour mode and uses `IntervalHours` instead. If the server is down at the scheduled hour it posts as soon as it's back up that day. |

> **Scheduling in short:** set `PostAtUtcHour` to a number `0–23` for "once a day at a set time", or
> leave it `-1` and use `IntervalHours` for "every N hours". You use one or the other, not both.

### `Auth` — how the POST is authenticated

| Key | Type | Default | What it does |
| --- | --- | --- | --- |
| `Auth.Mode` | enum (int) | `1` (Hmac) | `0` = **None** (no auth headers). `1` = **Hmac** — adds `X-Timestamp` and `X-Signature: sha256=<hex>` (HMAC-SHA256 over `"<timestamp>." + body`) plus `X-Snapshot-Id`. `2` = **Bearer** — adds `Authorization: Bearer <token>`. |
| `Auth.HmacSecret` | string | `""` | Shared secret used when `Mode` is `1`. Set a long random value; the receiver verifies with the same secret. Keep it out of chat/logs. |
| `Auth.BearerToken` | string | `""` | Token sent when `Mode` is `2`. |

### `Net` — delivery timing and retries

| Key | Type | Default | What it does |
| --- | --- | --- | --- |
| `Net.TimeoutSeconds` | int | `30` | Per-attempt HTTP timeout. Min `1`. |
| `Net.MaxRetries` | int | `4` | Extra attempts after the first on a transient failure (so `4` = up to 5 tries total). Min `0`. |
| `Net.BackoffSeconds` | number | `2` | Base for exponential backoff between retries (`2 → ~2s, 4s, 8s, …`). Min `0`. |
| `Net.MaxJitterSeconds` | number | `1.5` | Random extra delay (0..this) added to each backoff to avoid thundering-herd. Min `0`. |
| `Net.FailureCooldownSeconds` | int | `300` | After a spool drain stalls (webhook unreachable), wait at least this long before retrying the spool, so a long outage doesn't hammer the endpoint every tick. Min `0`. |

### `Spool` — disk fallback for undelivered snapshots

| Key | Type | Default | What it does |
| --- | --- | --- | --- |
| `Spool.Dir` | string | `VsAuctionExport/spool` | Folder for payloads that couldn't be delivered. Relative paths are under `ModConfig/`; absolute paths are used as-is. A `dead/` sub-folder holds permanently-rejected payloads. |
| `Spool.MaxFiles` | int | `200` | Max pending spooled files; the oldest are dropped past this. Min `1`. |
| `Spool.MaxBytes` | long | `268435456` (256 MB) | Total byte budget for the spool; oldest files dropped when exceeded. `0` = no byte cap (only the file-count cap applies). |
| `Spool.CompressOnDisk` | bool | `true` | Gzip spooled payloads on disk to save space. |
| `Spool.DeadLetterMaxFiles` | int | `100` | Max files kept in `dead/` (payloads the webhook permanently rejected, kept for inspection, never retried). Min `0`. |

### `Fields` — what data leaves the server (privacy)

Every auction (all states) is always captured; these toggles decide which *columns* are included.

| Key | Type | Default | What it does |
| --- | --- | --- | --- |
| `Fields.IncludeSellerIdentity` | bool | `true` | Include the seller's name/UID. When `false`, all seller identity fields are omitted entirely. |
| `Fields.IncludeBuyerIdentity` | bool | `true` | Include the buyer's name/UID. When `false`, buyer identity is omitted. |
| `Fields.AnonymizeUsers` | bool | `false` | When identity is included, replace names/UIDs with a stable salted HMAC hash (comparable across snapshots but not reversible) instead of plaintext. Default `false` emits real names/UIDs — see the privacy notice above. |
| `Fields.AnonymizationSalt` | string | auto | Salt for the anonymization hash. Generated automatically when anonymization is first enabled. Changing it makes new hashes incomparable with previously exported data. |
| `Fields.IncludeTraderLocations` | bool | `true` | Include the source/destination auctioneer coordinates and entity ids. `false` drops all `Src*`/`Dst*` fields. |
| `Fields.IncludePrices` | bool | `true` | Include `Price` and `TraderCut`. The reference pipeline skips auctions without a price. |
| `Fields.IncludeTimestamps` | bool | `true` | Include the in-game hour fields (`PostedTotalHours`, `ExpireTotalHours`, `RetrievableTotalHours`, `InitialDurationHours`). |
| `Fields.IncludeItemAttributes` | bool | `true` | Include the item's flat top-level NBT attributes (durability, etc.). `Item.RawHex` also contains every attribute, so disable both to keep attributes on the server. |
| `Fields.IncludeRawItemHex` | bool | `true` | Include the full serialized `ItemStack` as hex (`Item.RawHex`) — needed for exact offline item resolution by the consumer pipeline. Without it the pipeline falls back to `ClassId`/`Id`/`StackSize` and the flat attributes, losing chiseled-design and liquid detail. |
| `Fields.States` | string[] | `[]` (all) | Restrict which auction states are exported. Empty = every state. Otherwise list any of `"Active"`, `"Sold"`, `"SoldRetrieved"`, `"Expired"` (case-insensitive), e.g. `["Sold","Expired"]`. |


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
- `/auctionexport status` — enabled/active flags, ServerId + server name, webhook + auth mode, schedule, **last attempt**,
  **last success**, last result, **next sync + time until**, whether a snapshot is in flight, how
  many auctions are tracked (live + settled awaiting export), whether the collection hook is
  active, spool pending count/size, dead-letter count, and any active drain cooldown.
- `/auctionexport drain` — force an immediate spool drain (clears any cooldown and retries
  undelivered snapshots now).
- `/auctionexport reload` — re-read `ModConfig/VsAuctionExport.json` from disk and apply it live
  (no server restart), including toggling `Enabled`.


## Build

```powershell
dotnet build -c Release
```

References the local game DLLs under `%APPDATA%\Vintagestory` (override with the `VintagestoryDir`
MSBuild property). Every build writes a drop-in package, `dist\VsAuctionExport_<version>.zip`,
containing `VsAuctionExport.dll` and `modinfo.json`, where `<version>` is read from `modinfo.json`.
Put it in the **server's** `Mods/` folder; clients don't need it.

Release builds also bump the patch number in `modinfo.json` (skip with `-p:NoBump=true`) and copy
the zip into `%APPDATA%\VintagestoryData\Mods`, replacing older builds (skip with `-p:NoDeploy=true`;
override the target with `ModsDeployDir`).
