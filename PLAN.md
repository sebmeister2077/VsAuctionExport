# vintagestory-auction-export — Implementation Plan

A standalone **server-side** Vintage Story mod that, once per day (configurable), takes a
**full snapshot of every auction** on the server — including terminal `Expired` /
`SoldRetrieved` states the public API omits — applies field-level privacy config, and
HTTP-POSTs a signed, gzipped JSON envelope to a webhook. All network I/O runs off the tick
thread with retry + disk-spool fallback so it never stalls or crashes the server.

Separate from VsClayProxy (the client-side MITM proxy). This mod runs on a server the
operator controls.

## Goal

- One-per-day (configurable) full snapshot of all auctions (active + terminal states).
- HTTP POST to a webhook.
- Highly configurable field inclusion (anonymize users, hide trader locations, etc.).
- Secure TLS + auth; robust error fallbacks (retry + spool); never blocks/crashes the tick.

## Grounding facts (verified against source)

- `ModSystemAuction` (`vssurvivalmod/Systems/Auction/Auction.cs`): `protected AuctionsData auctionsData`.
- `AuctionsData` (`AuctionPackets.cs`): **public** field `auctions` = `OrderedDictionary<long, Auction>`,
  plus `nextAuctionId`, `DebtToTraderByPlayer`. => Reflect one protected field `auctionsData`,
  then read the public `.auctions` dictionary directly.
- `Auction` fields: `AuctionId`, `Price`, `TraderCut`, `PostedTotalHours`, `ExpireTotalHours`,
  `RetrievableTotalHours`, `State` (`EnumAuctionState` Active/Sold/SoldRetrieved/Expired/…),
  `MoneyCollected`, `WithDelivery`, `SellerUid`/`SellerName`/`SellerEntityId`,
  `BuyerUid`/`BuyerName`, `Src`/`DstAuctioneerEntityPos` (`Vec3d`) + `EntityId`,
  `ItemStack` (resolvable server-side: `GetName()`, `Collectible.Code`, `StackSize`, `Attributes`).
- Public `GetActiveAuctions()` only returns Active + Sold → NOT enough (misses Expired /
  SoldRetrieved) → reflection required for the full set.
- Target consumer schema: `the-cairn/backend/process_auction_data.py` reads
  `auction-events.jsonl` with PascalCase fields + `observedUtc` / `lastObservedUtc`. Mirror it so
  the existing pipeline works. Reference DTO: `vintagestory-midm/src/Auction/AuctionModels.cs`
  (`AuctionRecord`).
- Backend FastAPI has a `contribute_*` upload pattern (auth `require_active_user` /
  `verify_api_key`, feature flags, R2). Receiver endpoint can be modeled on
  `backend/app/routes/contribute_traders.py`.
- VS 1.22 targets `net10.0`. Reference game DLLs with `<Private>false</Private>`.
- Config: `api.LoadModConfig<T>(name)` / `api.StoreModConfig` → writes `ModConfig/<name>.json`.

## Design decisions

- **Auth (default HMAC-SHA256)** over `(timestamp + body)` with a shared secret; headers
  `X-Signature`, `X-Timestamp`, `X-Snapshot-Id`. Also support Bearer token, and None.
  **HTTPS enforced** (`AllowInsecureHttp` opt-in). TLS certificate validation stays ON —
  never disabled.
- **Payload** = envelope
  `{ schemaVersion, serverId, snapshotUtc, snapshotId, count, configFingerprint, auctions: [ DTO ] }`.
  DTO fields gated by config. Anonymize = HMAC/salt hash of UID (stable but unlinkable) or drop.
- **Threading**: all network I/O on a background `Task`; scheduler via
  `RegisterGameTickListener` polling the UTC clock; persist `lastPostUtc` to a small state file so
  a restart doesn't double-post.
- **Failure fallback**: exponential backoff + jitter, then spool the payload to disk; drain the
  spool next cycle / on startup; cap spool count (drop oldest). Everything wrapped in try/catch →
  `api.Logger`; never throw into the tick.
- **Compression**: gzip the body (`Content-Encoding: gzip`).
- **Location**: new repo `vintagestory-auction-export/`.

## Steps

### Phase 1 — Project scaffold
1. `.csproj` (net10.0; refs VintagestoryAPI / VintagestoryLib / VSSurvivalMod + Newtonsoft, all
   `Private=false`), `modinfo.json` (`type: code`, `side: Server`, dependency `survival`),
   `.gitignore`, `README`.

### Phase 2 — Config
2. `Config/ExportConfig.cs` POCO: `Enabled`, `WebhookUrl`, `AllowInsecureHttp`, `ServerId`,
   `IntervalHours` (=24) / `PostAtUtcHour`, `Auth { Mode, BearerToken, HmacSecret }`,
   `Net { TimeoutSeconds, MaxRetries, BackoffSeconds, MaxJitterSeconds }`,
   `Spool { Dir, MaxFiles }`,
   `Fields { IncludeSellerIdentity, IncludeBuyerIdentity, AnonymizeUsers, AnonymizationSalt,
   IncludeTraderLocations, IncludePrices, IncludeTimestamps, IncludeItemAttributes,
   IncludeRawItemHex, States[] }`.
   Load via `LoadModConfig`; write defaults back if missing; validate + clamp on load.

### Phase 3 — Collection
3. `Collection/AuctionReflection.cs`: cache `FieldInfo` for the protected `auctionsData`; `GetAll()`
   returns `IReadOnlyCollection<Auction>`. Null-safe; logs + disables if type/field missing.
4. `Dto/AuctionDto.cs` + `Collection/SnapshotBuilder.cs`: map `Auction` → DTO applying the `Fields`
   config; resolve item name/code via `ItemStack`; anonymize UIDs; produce the envelope. Mirror
   `AuctionRecord` field names for jsonl compatibility.

### Phase 4 — Networking
5. `Net/WebhookClient.cs`: single static `HttpClient`; gzip body; build auth headers (HMAC / Bearer);
   POST; treat 2xx = success; retry with backoff + jitter on network / 5xx; honor timeout; HTTPS guard.
6. `Net/Spooler.cs`: on final failure write envelope to `Spool.Dir`; `DrainAsync()` reposts spooled
   files oldest-first; enforce `MaxFiles`.

### Phase 5 — Orchestration
7. `AuctionExportModSystem.cs`: `ShouldLoad = Server` only; `StartServerSide` loads config, resolves
   `ModSystemAuction`, registers a tick listener (e.g. every 60s) checking the schedule + draining the
   spool; `RunSnapshotAsync` builds + posts off-thread; persists `lastPostUtc` state file; admin
   command `/auctionexport now|status` for manual trigger + diagnostics; `Dispose` flushes.

### Phase 6 — (optional) Receiver
8. Add `backend/app/routes/contribute_auctions.py` (FastAPI) verifying HMAC / token, unwrapping the
   envelope → append to `auction-events.jsonl`, feature-flagged; register in `main.py`. OR just
   document the payload contract for the operator's own webhook.

## Relevant files

- `vssurvivalmod/Systems/Auction/Auction.cs` — `ModSystemAuction`, `auctionsData` (reflection
  target), `StartServerSide` pattern, `GetActiveAuctions`.
- `vssurvivalmod/Systems/Auction/AuctionPackets.cs` — `Auction` + `AuctionsData` shapes (map source).
- `vintagestory-midm/src/Auction/AuctionModels.cs` — `AuctionRecord` = target DTO field names.
- `the-cairn/backend/process_auction_data.py` — consumer schema (jsonl keys, dedup rules).
- `the-cairn/backend/app/routes/contribute_traders.py` — receiver endpoint template.
- `vintagestory-auction-export/*` — this mod.

## Verification

1. `dotnet build` VsAuctionExport.csproj (net10.0) clean; drop into `Mods/`, server starts, logs
   `[auctionexport] loaded, next post at …`.
2. `/auctionexport now` → local receiver (netcat / webhook.site / `python -m http.server`) shows the
   POST with the correct envelope, gzip, and an HMAC header that verifies against the secret.
3. Toggle `Fields.AnonymizeUsers` / `IncludeTraderLocations` off → confirm UIDs hashed/absent and
   Src/Dst dropped in the payload.
4. Point `WebhookUrl` at an unreachable host → confirm retries then a spool file written; restore
   host → next cycle drains the spool.
5. Feed a produced envelope's `auctions` array (as jsonl) through `process_auction_data.py` → runs.
6. Confirm no server tick hitch (network on background task); server survives bad config
   (missing/invalid) without crash.

## Open considerations

1. **Receiver**: build the FastAPI `/api/contribute-auctions` endpoint now (A) or just document the
   contract for the operator's own webhook (B)? Recommended: B first (webhook), A optional.
2. **Anonymization**: HMAC-hash UIDs (stable, irreversible) [recommended] vs fully drop identity vs
   plaintext. Configurable; default hash.
3. **Snapshot cadence**: fixed UTC hour (`PostAtUtcHour`) vs rolling `IntervalHours`. Recommended:
   support both, default rolling 24h from last successful post.
