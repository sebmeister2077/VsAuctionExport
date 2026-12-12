# Data processing — from vintagestory-auction-export snapshots to an auction-analytics dataset

This document describes how the reference receiving backend (`/api/contribute-auctions`, run by The
Cairn) processes the snapshot envelope (see [README.md](README.md#payload)) into the public datasets
consumed by the **Auction Cairn Analytics** client mod (modid `auctioncairn`). Any other host can run
the same pipeline. The reference backend currently publishes data for the TOPS server
(`tops.vintagestory.at`).

**Each game server is an independent economy.** Its snapshots are stored, merged, computed and
published on their own. Data from different servers is never combined.

A verbatim copy of the processing code is in [`tools/auction-pipeline/`](tools/auction-pipeline/),
with a standalone converter that reproduces the whole server-side pipeline offline.

---

## 1. Overview

```text
 vintagestory-auction-export (game server)
   │  on every collection (RetrieveAuction hook): save the auction's final record
   │  every 60 s: reconcile all auctions (fallback)
   │  every IntervalHours / PostAtUtcHour: POST gzipped, HMAC-signed envelope
   │  (serverId + serverName + auctions)
   ▼
 Receiving backend   POST /api/contribute-auctions[?mode=append|full]
   │  1. verify auth, gunzip, validate schema (serverId required)
   │  2. convert each auction to the shared record schema, sanity-check
   │  3. store into THIS server's private cumulative history
   │       auction/raw/mod-<serverId>.jsonl.gz      (auctions)
   │       auction/servers/mod-<serverId>.json      (serverId, serverName, last snapshot)
   ▼
 Debounced rebuild of THIS server's dataset only (45 s quiet window, at most every 10 min)
   │  4. merge only this dataset's sources (see §1.1)
   │  5. process_auction_data.build_artifacts: dedup, decode items, stats
   ▼
 PUBLIC bucket, one folder per dataset
      manifest.json (incl. serverId + serverName)  summary.json  items.json  listings.json
   ▼
 Auction Cairn Analytics (client mod, data URL = the dataset folder)
```

The raw history (step 3) never leaves the private bucket. Only the computed files from step 5 are
public.

### 1.1 Datasets

| Dataset | Sources merged | Published at |
| --- | --- | --- |
| **Primary** (the pinned server, TOPS) | the historical seed, the VSProxy contributions for that server (`/api/contribute-auction-events`, locked to `tops.vintagestory.at`), and the snapshots of the ServerId set in `AUCTION_PRIMARY_SERVER_ID` | `auction/` (`https://cdn.the-cairn.com/auction/`) |
| **Any other server** | only that server's own snapshots (`mod-<serverId>`) | `auction/servers/<serverId>/` |

An `AuctionId` therefore only ever meets records from the same world, so two servers' auction #1
can't be confused. The client mod reads one dataset: the one its data URL points to.

## 2. Where the code lives

| Step | Source (The Cairn backend repo, `extract-VS-waypoints` on GitHub) | Copy in this repo |
| --- | --- | --- |
| Receiver: auth, conversion, cumulative merge, server metadata | `backend/app/routes/contribute_auctions.py` | reproduced in `tools/auction-pipeline/convert_snapshot.py` (`to_record`, `plausible`) |
| N-way lattice merge | `backend/app/core/auction_merge.py` | [`tools/auction-pipeline/auction_merge.py`](tools/auction-pipeline/auction_merge.py) |
| Per-dataset rebuild orchestration + publish | `backend/app/core/auction_rebuild.py`, `backend/auction_r2_publish.py` | not copied (storage/DB plumbing only) |
| Processing: dedup, item decoding, stats | `backend/process_auction_data.py` | [`tools/auction-pipeline/process_auction_data.py`](tools/auction-pipeline/process_auction_data.py) |

The copies were taken from backend commit `780b139` (`process_auction_data.py` last changed in
`5ee2b50`, 2026-12-10). They are a reference snapshot; the live backend may evolve.

## 3. Step by step

### 3.1 Receiver (`/api/contribute-auctions`)

- **Auth:** HMAC (`X-Timestamp`, `X-Signature: sha256=<hex>` over `"<ts>." + uncompressed JSON`,
  max ±300 s clock skew) or Bearer, matching the mod's `Auth.Mode`. Body limit 64 MB (uncompressed).
- **Schema:** the envelope is validated against the same fields as `Dto/AuctionDto.cs`; unknown
  fields are ignored. A non-empty `serverId` is required (**400** otherwise); it selects the
  server's history and dataset.
- **Server record:** `serverId`, `serverName`, first-seen time, and the last snapshot's id, time and
  stored count are kept in `auction/servers/mod-<serverId>.json`. A missing `serverName` keeps the
  previously recorded one. The rebuild copies `serverId` and `serverName` into the dataset's public
  `manifest.json` (`"server": {...}`).
- **Conversion** (`to_record`): each auction is dumped with null fields dropped. If
  `InitialDurationHours` is missing (older mod builds), it is derived as
  `ExpireTotalHours − PostedTotalHours` (vanilla sets `ExpireTotalHours` once, at creation).
- **Sanity gate** (`plausible`): `AuctionId` must be an integer, and `Src/Dst X/Z` within
  ±1,100,000 blocks. Anything else is dropped.
- **Store mode** — query parameter `mode` on the endpoint URL (e.g.
  `https://<backend>/api/contribute-auctions?mode=full`):

  | `mode` | Effect on this server's stored history |
  | --- | --- |
  | `append` (default) | The snapshot is lattice-merged into the stored history (§3.2). History accumulates, so an auction that vanilla has deleted (fully settled) stays in the dataset. Use this with this mod. |
  | `full` | The stored history is **replaced** by this snapshot. Only use this when the payload is the complete history, e.g. to reset the source or re-upload a cleaned dataset. With a normal snapshot from this mod, every auction settled before the last export would be lost. |

  Any other value is rejected with **400**. The mode is part of the URL, so it is not covered by the
  HMAC signature. With `append`, if the stored history can't be read, or a rebuild holds the memory
  lock for more than 20 s, the receiver answers **503**. The mod treats this as transient, so it
  spools and retries without losing any history.

### 3.2 Merge rules (`auction_merge.py`)

The merge works per `AuctionId`. It is order-independent and idempotent, so re-sending a spooled
snapshot is harmless.

| Field(s) | Rule |
| --- | --- |
| `observedUtc` | earliest seen |
| `lastObservedUtc` | latest seen |
| `State`, `MoneyCollected`, buyer, `Retrievable…` | from the record with the highest `(terminal state?, lastObservedUtc)`. A terminal state (`Sold`, `SoldRetrieved`, `Expired`) always beats `Active`. |
| Listing fields (`Price`, `TraderCut`, `Posted/Expire…Hours`, `InitialDurationHours`, seller, `Src*`, `Dst*`, `Item`) | first non-null value; never overwritten with null |
| `Bought`, `VerdictObserved` | sticky OR |

### 3.3 Processing (`process_auction_data.build_artifacts`)

1. **Dedup** to one row per `AuctionId` (`dedup_latest`). **A record without `Price` is skipped**
   (a warning reports how many), so it is never counted as a 0-gear sale.
2. **Decode the item from `Item.RawHex`** (`decode_itemstack`). The hex is the serialized
   `ItemStack` (`int32 class`, `int32 id`, `int32 stackSize`, then the attribute tree). Without
   `RawHex`, the stack is rebuilt from `Item.ClassId` / `Id` / `StackSize` with the flat
   `Item.Attributes` (`stack_from_item_fields`); nested attributes are then unavailable, so chiseled
   designs and liquids are not split (step 4).
3. **Resolve the item:** the name and code come from the envelope's `Item.Name` / `Item.Code`, then
   the game registry. Block ids are offset by 20,000,000 so they never collide with item ids.
4. **Split composite items:**
   - Clutter, tapestries and crates are split by `type` (synthetic ids ≥ 90,000,000).
   - Chiseled blocks are split by design.
   - Liquids are split from their container and priced per litre.
   - Caught animals are split from their basket and priced per animal.
5. **Per-listing fields** (see §4): price per unit, time to sell, cancellation, deposit fee,
   delivery fee, and trade distance. Coordinates are made relative to the map middle (512,000).
6. **Flags:**
   - **spam:** a seller with ≥ 25 listings, < 5 % sold, and > 50 % at one price.
   - **external trade:** sold for exactly 1 gear (off-platform swaps).
   - Both flags are excluded from price statistics.
7. **Point-in-time reference price:** the median of comparable sales within ±1,440 in-game hours,
   excluding the listing's own seller.
8. **Aggregates** (`build_summary`): per-item stats, leaderboards, heatmaps, market totals, time
   series, wealth concentration, and the price index.

## 4. Field mapping (envelope → `listings.json`)

| Envelope (`auctions[]`) | `listings.json` | Notes |
| --- | --- | --- |
| `AuctionId` | `auctionId` | |
| `Item.RawHex` | `itemId`, `classType`, `qty`, `attrs`, `variant`, `chisel`, `liquid`, `animal` | preferred; fallback `Item.ClassId`/`Id`/`StackSize` + `Item.Attributes` |
| `Item.Name`, `Item.Code` | `name`, `category` (+ `items.json` `code`) | |
| `Price` | `price`, `pricePerUnit` (= price / qty) | missing ⇒ record skipped |
| `TraderCut` | `traderCut` | |
| `State` | `state`, `sold` (`Sold`/`SoldRetrieved`), `verdictObserved` | |
| `PostedTotalHours` | `postedTotalHours` | drives windowed analytics |
| `RetrievableTotalHours − PostedTotalHours` | `timeToSellHours` (sold only) | |
| `InitialDurationHours` | `durationWeeks`, `depositFee`, `cancelled` | |
| `WithDelivery`, `Src*`/`Dst*` | `delivered`, `deliveryFee`, `tradeDistance`, `srcX/Z`, `dstX/Z` | |
| `SellerName`, `SellerUid` | `sellerName`, `sellerUid` | **public** |
| `BuyerName`, `BuyerUid` | `buyerName`, `buyerUid` | **public** |
| `observedUtc`, `lastObservedUtc` | same | |
| `ExpireTotalHours`, `MoneyCollected`, `SrcY`/`DstY`, entity ids | — | used for merging only, or not used |
| `Item.Attributes` | `attrs` | only when `Item.RawHex` is absent |

The **Auction Cairn Analytics** mod downloads `manifest.json` (version pointer), then
`summary.json` (`itemStats[]`), `items.json` (`itemId → code/name/category`) and `listings.json`. It
uses `listings.json` to recompute per-item stats for its "last N days" / "last N trades" windows.

## 5. Mod settings the pipeline relies on

| Setting | Needed value | Why |
| --- | --- | --- |
| `Fields.IncludeRawItemHex` | `true` recommended | without it items are rebuilt from `ClassId`/`Id`/`StackSize`: chiseled designs and liquids are no longer split, and clutter/animal splits also need `IncludeItemAttributes` (step 3.3.2) |
| `Fields.IncludePrices` | `true` | records without a price are skipped, so nothing is published |
| `Fields.IncludeTimestamps` | `true` | needed for time to sell, the analytics windows, duration/deposit, and the price index |
| `Fields.States` | `[]` (all) | expired listings are needed for sell-through and sell likelihood |
| `Fields.IncludeSellerIdentity` / `IncludeBuyerIdentity` | `true` recommended | spam detection and the own-seller exclusion need a stable seller id; leaderboards need both |
| `Fields.AnonymizeUsers` | either | hashed ids are stable, so all statistics still work; the hash is then shown instead of a name |
| `Fields.IncludeTraderLocations` | either | only the heatmaps and delivery stats use it |

## 6. Privacy — what becomes public

Everything in §4 marked **public** is published in `listings.json`. Player names also appear in
`summary.json` (`topSellers`, `topBuyers`, `biggestSales`, wealth stats).

- With the default `Fields.AnonymizeUsers: false`, these are **real player names and UIDs**.
- With `AnonymizeUsers: true`, a salted 24-hex-character hash appears instead.
- With `Include…Identity: false`, the fields are absent.

The raw envelopes and cumulative history (including `Item.RawHex` and entity ids) are kept only in the
private bucket.

## 7. Running the pipeline yourself

```powershell
cd tools\auction-pipeline
# One or more envelopes from ONE server (plain or gzipped, e.g. from ModConfig\VsAuctionExport\spool\):
python convert_snapshot.py snapshot.json --history history.jsonl --out out
```

This writes `out\listings.json`, `summary.json`, `items.json` and `manifest.json` in exactly the
published dataset format. `--history` keeps a cumulative JSONL so repeated runs accumulate like the
backend. Use a separate `--history` and `--out` per server; the converter refuses envelopes from more
than one `serverId`. It needs Python 3.9+ and no third-party packages.

`--registry` is optional, because this mod already sends `Item.Name` / `Item.Code`. The
`--publish-r2*` flags of `process_auction_data.py` need the backend repo and its credentials, so they
don't work from this copy.

## 8. Limitations

- **Duplicate `AuctionId`s.** Within a dataset, records are keyed only by `AuctionId`. Datasets are
  separate per server, so ids from different servers never meet. Vanilla assigns ids as
  `++nextAuctionId`, saved with the world, so within one world save an id is never reused and every
  duplicate is the same auction seen more than once (several snapshots, or the mod and VSProxy on
  the primary server). Those are combined by the merge rules in §3.2, then `dedup_latest` keeps one
  row per id. There is **no detection** of an id reused for a *different* auction on the same
  server, which happens if:
  - the world is reset or a new save is started under the same `ServerId` (ids restart at 1);
  - the server is rolled back to a backup (ids issued after the backup are reissued).

  The records are then silently fused into one: a terminal state beats `Active`, and listing fields
  missing on the winner are filled from the other record, so a new listing can be shown as an old
  sale. After a reset, either give the new world a new `ServerId` (a fresh dataset) or clear the
  stored history, e.g. with one `?mode=full` upload. After a rollback, clear the history.
- **Map coordinates** are made relative to a 1,024,000-block world (middle 512,000).
- **Capture.** Collections are recorded by a hook on `RetrieveAuction`, the only place vanilla
  deletes auctions. If the hook can't be applied (`/auctionexport status` shows it), the 60 s poll
  still catches deleted auctions, in their last observed state.
