using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using Newtonsoft.Json;
using Vintagestory.API.Common;
using Vintagestory.API.Server;
using Vintagestory.GameContent;
using VsAuctionExport.Collection;
using VsAuctionExport.Config;
using VsAuctionExport.Dto;
using VsAuctionExport.Net;

namespace VsAuctionExport
{
    /// <summary>
    /// Server-side entry point. Tracks EVERY auction (all states, including the terminal Expired /
    /// SoldRetrieved listings the public API omits, and settled ones vanilla deletes between
    /// snapshots) and periodically POSTs a signed, gzipped envelope to a webhook. All network I/O
    /// runs off the tick thread with retry + disk spool.
    /// </summary>
    public sealed class AuctionExportModSystem : ModSystem
    {
        private const string ConfigFile = "VsAuctionExport.json";
        private const string StateFile = "VsAuctionExport.state.json";
        private const string SettledFile = "VsAuctionExport/settled-pending.jsonl";
        private const long TickIntervalMs = 60_000;

        private ICoreServerAPI _api = null!;
        private ExportConfig _config = null!;
        private AuctionReflection _reflection = null!;
        private WebhookClient _client = null!;
        private Spooler _spooler = null!;
        private SnapshotBuilder _builder = null!;
        private AuctionTracker _tracker = null!;
        private HarmonyLib.Harmony? _harmony;

        private long _tickListenerId;
        private DateTime? _lastAttemptUtc;        // last time a snapshot post was attempted
        private DateTime? _lastSuccessUtc;        // last time a snapshot was actually delivered
        private DateTime? _drainCooldownUntilUtc; // suppress spool drains until this time after a stall
        private volatile string _lastResult = "none"; // human-readable outcome of the last attempt
        private int _running; // 0 = idle, 1 = a snapshot task is in flight
        private int _draining; // 0 = idle, 1 = a spool drain is in flight
        private readonly CancellationTokenSource _cts = new CancellationTokenSource();
        private bool _enabled; // config.Enabled AND successfully bound
        private bool _bound;   // auction data reflection is usable (independent of the Enabled toggle)

        public override bool ShouldLoad(EnumAppSide side) => side == EnumAppSide.Server;

        public override void StartServerSide(ICoreServerAPI api)
        {
            _api = api;

            _config = LoadConfig(api);

            // Bind to the auction data once. Binding does NOT depend on the Enabled toggle, so a
            // later '/auctionexport reload' can flip Enabled on/off without a server restart.
            var auctionMod = api.ModLoader.GetModSystem<ModSystemAuction>();
            if (auctionMod != null)
            {
                _reflection = new AuctionReflection(auctionMod, api.Logger);
                _bound = _reflection.IsUsable;
            }
            else
            {
                api.Logger.Error("[vsauctionexport] ModSystemAuction not found (survival mod missing?). Export cannot run.");
                _bound = false;
            }

            RebuildClients();
            _tracker = new AuctionTracker(
                Path.Combine(api.GetOrCreateDataPath("ModConfig"), SettledFile.Replace('/', Path.DirectorySeparatorChar)),
                api.Logger);
            if (_bound)
            {
                _harmony = RetrieveAuctionPatch.Apply(_reflection, api.Logger);
                RetrieveAuctionPatch.Sink = OnAuctionRetrieved;
            }
            LoadState(api);
            _enabled = _config.Enabled && _bound;

            _tickListenerId = api.Event.RegisterGameTickListener(OnTick, (int)TickIntervalMs);
            RegisterCommand();

            if (_enabled)
                api.Logger.Notification("[vsauctionexport] Loaded. Schedule:{0}. Next sync {1}.", DescribeSchedule(), DescribeNextPost());
            else if (!_config.Enabled)
                api.Logger.Notification("[vsauctionexport] Loaded but disabled via config. Edit ModConfig/{0} then run '/auctionexport reload'.", ConfigFile);
            else
                api.Logger.Warning("[vsauctionexport] Loaded but inactive (could not bind to auction data).");
        }

        private void RebuildClients()
        {
            _client = new WebhookClient(_config, _api.Logger);
            _spooler = new Spooler(_config, _client, _api.Logger, _api.GetOrCreateDataPath("ModConfig"));
            _builder = new SnapshotBuilder(_api.World, _config, _api.Logger, ResolveServerName());
        }

        private string ResolveServerName()
        {
            if (!string.IsNullOrWhiteSpace(_config.ServerName)) return _config.ServerName.Trim();
            try { return _api.Server?.Config?.ServerName ?? ""; }
            catch { return ""; }
        }

        /// <summary>Reconcile the tracker with the live auction dictionary. Game thread only.</summary>
        private void ObserveAuctions()
        {
            // Skip on a failed read; an empty result would otherwise mark every auction settled.
            if (_reflection.TryGetAll(out var auctions))
                _tracker.Observe(auctions, _builder, DateTime.UtcNow);
        }

        /// <summary>Called by the RetrieveAuction hook right after a player collected (game thread).</summary>
        private void OnAuctionRetrieved(Auction auction, bool removed)
        {
            if (!_enabled) return;
            _tracker.RecordRetrieval(auction, removed, _builder, DateTime.UtcNow);
        }

        private void OnTick(float dt)
        {
            if (!_enabled) return;
            try
            {
                // Runs every tick (not just when a post is due) so auctions settled and deleted by
                // vanilla between posts are still captured.
                ObserveAuctions();

                // Drain any previously-spooled payloads regardless of schedule.
                KickSpoolDrain();

                if (IsDue(DateTime.UtcNow))
                {
                    TriggerSnapshot(manual: false);
                }
            }
            catch (Exception ex)
            {
                _api.Logger.Warning("[vsauctionexport] Tick error: {0}", ex.Message);
            }
        }

        private bool IsDue(DateTime nowUtc)
        {
            if (_config.PostAtUtcHour >= 0)
            {
                var scheduledToday = new DateTime(nowUtc.Year, nowUtc.Month, nowUtc.Day,
                    _config.PostAtUtcHour, 0, 0, DateTimeKind.Utc);
                if (nowUtc < scheduledToday) return false;
                return _lastAttemptUtc == null || _lastAttemptUtc.Value < scheduledToday;
            }

            // Rolling interval. First run (no state) is due immediately.
            if (_lastAttemptUtc == null) return true;
            return (nowUtc - _lastAttemptUtc.Value).TotalHours >= _config.IntervalHours;
        }

        /// <summary>
        /// Build the snapshot on the game thread (safe access to world/auction data), then post it
        /// off-thread. Guarded so only one snapshot is in flight at a time.
        /// </summary>
        private bool TriggerSnapshot(bool manual)
        {
            if (Interlocked.CompareExchange(ref _running, 1, 0) != 0)
            {
                if (manual) _api.Logger.Notification("[vsauctionexport] A snapshot is already running.");
                return false;
            }

            SnapshotEnvelope envelope;
            byte[] rawJson;
            List<long> settledIds;
            try
            {
                DateTime snapshotUtc = DateTime.UtcNow;
                string snapshotId = Guid.NewGuid().ToString("N");
                ObserveAuctions();
                var auctions = _tracker.Collect(out settledIds);
                envelope = _builder.Build(auctions, snapshotUtc, snapshotId);
                rawJson = Encoding.UTF8.GetBytes(JsonConvert.SerializeObject(envelope, Formatting.None));
            }
            catch (Exception ex)
            {
                _api.Logger.Error("[vsauctionexport] Failed to build snapshot: {0}", ex);
                Interlocked.Exchange(ref _running, 0);
                return false;
            }

            _api.Logger.Notification("[vsauctionexport] Snapshot {0}: {1} auctions ({2} settled since last export, {3} bytes json). Posting...",
                envelope.SnapshotId, envelope.Count, settledIds.Count, rawJson.Length);

            // Record the attempt time immediately so a delivery failure doesn't cause a hot retry
            // loop every tick; the spool handles redelivery.
            _lastAttemptUtc = DateTime.UtcNow;
            _lastResult = "posting";
            SaveState(_api);

            _ = Task.Run(async () =>
            {
                // Settled auctions only leave the tracker once this payload is persisted somewhere
                // (delivered, spooled for retry, or dead-lettered for inspection).
                bool handedOff = false;
                try
                {
                    PostOutcome outcome = await _client.PostAsync(rawJson, envelope.SnapshotId, _cts.Token);
                    switch (outcome)
                    {
                        case PostOutcome.Delivered:
                            handedOff = true;
                            _lastSuccessUtc = DateTime.UtcNow;
                            _lastResult = "delivered";
                            SaveState(_api);
                            _api.Logger.Notification("[vsauctionexport] Snapshot {0} delivered.", envelope.SnapshotId);
                            await DrainSpoolGuardedAsync();
                            break;

                        case PostOutcome.Rejected:
                            _lastResult = "rejected (dead-lettered)";
                            handedOff = _spooler.DeadLetter(rawJson, envelope.SnapshotId);
                            break;

                        default: // TransientFailure
                            _lastResult = "spooled (webhook unreachable)";
                            handedOff = _spooler.Spool(rawJson, envelope.SnapshotId);
                            _drainCooldownUntilUtc = DateTime.UtcNow.AddSeconds(_config.Net.FailureCooldownSeconds);
                            break;
                    }
                }
                catch (Exception ex)
                {
                    _lastResult = "error (spooled)";
                    _api.Logger.Error("[vsauctionexport] Post task failed: {0}", ex);
                    if (!handedOff)
                    {
                        try { handedOff = _spooler.Spool(rawJson, envelope.SnapshotId); } catch { /* last resort */ }
                    }
                }
                finally
                {
                    if (handedOff) _tracker.Acknowledge(settledIds);
                    Interlocked.Exchange(ref _running, 0);
                }
            }, _cts.Token);

            return true;
        }

        private void KickSpoolDrain()
        {
            if (_spooler == null) return;
            if (_running != 0) return; // avoid overlapping with an active post
            if (_drainCooldownUntilUtc != null && DateTime.UtcNow < _drainCooldownUntilUtc.Value) return; // backing off
            _ = Task.Run(DrainSpoolGuardedAsync, _cts.Token);
        }

        /// <summary>
        /// Drain the spool, guaranteeing only one drain runs at a time. Without this guard two
        /// consecutive ticks (or a post-success drain plus a tick drain) could enumerate the same
        /// spool files concurrently and deliver / delete them twice. On a stall (webhook down) it
        /// arms a cooldown so a permanent outage doesn't hammer the endpoint every tick.
        /// </summary>
        private async Task DrainSpoolGuardedAsync()
        {
            if (_spooler == null) return;
            if (Interlocked.CompareExchange(ref _draining, 1, 0) != 0) return;
            try
            {
                DrainResult result = await _spooler.DrainAsync(_cts.Token);
                if (result == DrainResult.Stalled)
                    _drainCooldownUntilUtc = DateTime.UtcNow.AddSeconds(_config.Net.FailureCooldownSeconds);
                else if (result == DrainResult.AllDelivered)
                    _drainCooldownUntilUtc = null;
            }
            catch (Exception ex) { _api.Logger.Warning("[vsauctionexport] Spool drain error: {0}", ex.Message); }
            finally { Interlocked.Exchange(ref _draining, 0); }
        }

        private void RegisterCommand()
        {
            _api.ChatCommands.Create("auctionexport")
                .WithDescription("Manage the auction export mod")
                .RequiresPrivilege(Privilege.controlserver)
                .WithAdditionalInformation("Snapshots every auction and POSTs it to the configured webhook.")
                .BeginSubCommand("now")
                    .WithDescription("Take and post a snapshot immediately")
                    .HandleWith(OnCmdNow)
                .EndSubCommand()
                .BeginSubCommand("status")
                    .WithDescription("Show export status, schedule, and spool state")
                    .HandleWith(OnCmdStatus)
                .EndSubCommand()
                .BeginSubCommand("drain")
                    .WithDescription("Force a spool drain now (retry undelivered snapshots)")
                    .HandleWith(OnCmdDrain)
                .EndSubCommand()
                .BeginSubCommand("reload")
                    .WithDescription("Re-read the config file from disk and apply it without a restart")
                    .HandleWith(OnCmdReload)
                .EndSubCommand();
        }

        private TextCommandResult OnCmdNow(TextCommandCallingArgs args)
        {
            if (!_enabled) return TextCommandResult.Error("Auction export is not active (disabled or failed to load).");
            bool started = TriggerSnapshot(manual: true);
            return started
                ? TextCommandResult.Success("Snapshot started; posting in the background. Use '/auctionexport status' to see the result.")
                : TextCommandResult.Success("A snapshot is already running.");
        }

        private TextCommandResult OnCmdDrain(TextCommandCallingArgs args)
        {
            if (!_enabled) return TextCommandResult.Error("Auction export is not active (disabled or failed to load).");
            _drainCooldownUntilUtc = null; // manual override of any active cooldown
            _ = Task.Run(DrainSpoolGuardedAsync, _cts.Token);
            return TextCommandResult.Success("Spool drain requested; retrying undelivered snapshots in the background.");
        }

        private TextCommandResult OnCmdReload(TextCommandCallingArgs args)
        {
            try
            {
                _config = LoadConfig(_api);
                RebuildClients();
                _tracker.Invalidate(); // re-map live auctions under the new privacy settings
                _enabled = _config.Enabled && _bound;

                string msg = _enabled
                    ? "Config reloaded and applied. Active. Schedule:" + DescribeSchedule() + "."
                    : !_config.Enabled
                        ? "Config reloaded. Mod is disabled (Enabled=false)."
                        : "Config reloaded, but inactive: auction data is unavailable.";
                _api.Logger.Notification("[vsauctionexport] {0}", msg);
                return TextCommandResult.Success(msg);
            }
            catch (Exception ex)
            {
                return TextCommandResult.Error("Reload failed: " + ex.Message);
            }
        }

        private TextCommandResult OnCmdStatus(TextCommandCallingArgs args)
        {
            var now = DateTime.UtcNow;
            var sb = new StringBuilder();
            sb.AppendLine("Auction export status:");
            sb.AppendLine("  Enabled (config):  " + _config.Enabled);
            sb.AppendLine("  Active:            " + _enabled);
            sb.AppendLine("  Webhook:           " + (string.IsNullOrWhiteSpace(_config.WebhookUrl) ? "(unset)" : _config.WebhookUrl));
            sb.AppendLine("  Auth mode:         " + _config.Auth.Mode);
            sb.AppendLine("  Server:            " + _config.ServerId + " (" + (ResolveServerName() is { Length: > 0 } n ? n : "unnamed") + ")");
            sb.AppendLine("  Config file:       " + Path.Combine(_api.GetOrCreateDataPath("ModConfig"), ConfigFile));
            sb.AppendLine("  Schedule:         " + DescribeSchedule());
            sb.AppendLine("  Last attempt:      " + FormatAgo(_lastAttemptUtc, now));
            sb.AppendLine("  Last success:      " + FormatAgo(_lastSuccessUtc, now));
            sb.AppendLine("  Last result:       " + _lastResult);
            sb.AppendLine("  Next sync:         " + DescribeNextPost());
            sb.AppendLine("  Time until sync:   " + DescribeTimeUntilNext(now));
            sb.AppendLine("  Snapshot in flight:" + (_running != 0));
            sb.AppendLine($"  Tracked auctions:  {_tracker.LiveCount} live, {_tracker.PendingSettledCount} settled awaiting export");
            sb.AppendLine("  Collection hook:   " + (_harmony != null ? "active (saved on collect)" : "unavailable (60s polling only)"));
            if (_enabled && _spooler != null)
            {
                var stats = _spooler.GetStats();
                sb.AppendLine($"  Spool pending:     {stats.PendingCount} file(s), {FormatBytes(stats.PendingBytes)}");
                sb.AppendLine("  Dead-lettered:     " + stats.DeadLetterCount);
                if (_drainCooldownUntilUtc != null && now < _drainCooldownUntilUtc.Value)
                    sb.AppendLine("  Drain cooldown:    " + FormatDuration(_drainCooldownUntilUtc.Value - now) + " remaining");
            }
            return TextCommandResult.Success(sb.ToString());
        }

        private string DescribeSchedule()
        {
            return _config.PostAtUtcHour >= 0
                ? $" daily at {_config.PostAtUtcHour:00}:00 UTC"
                : $" every {_config.IntervalHours:0.##}h";
        }

        private DateTime? NextPostUtc()
        {
            var now = DateTime.UtcNow;
            if (_config.PostAtUtcHour >= 0)
            {
                var scheduledToday = new DateTime(now.Year, now.Month, now.Day, _config.PostAtUtcHour, 0, 0, DateTimeKind.Utc);
                return (now < scheduledToday && (_lastAttemptUtc == null || _lastAttemptUtc.Value < scheduledToday))
                    ? scheduledToday
                    : scheduledToday.AddDays(1);
            }
            if (_lastAttemptUtc == null) return null; // due on next tick
            return _lastAttemptUtc.Value.AddHours(_config.IntervalHours);
        }

        private string DescribeNextPost()
        {
            var next = NextPostUtc();
            return next?.ToString("u", CultureInfo.InvariantCulture) ?? "on next tick";
        }

        private string DescribeTimeUntilNext(DateTime now)
        {
            var next = NextPostUtc();
            if (next == null) return "imminent (next tick)";
            var delta = next.Value - now;
            return delta <= TimeSpan.Zero ? "due now" : FormatDuration(delta);
        }

        private static string FormatAgo(DateTime? utc, DateTime now)
        {
            if (utc == null) return "never";
            return utc.Value.ToString("u", CultureInfo.InvariantCulture) + " (" + FormatDuration(now - utc.Value) + " ago)";
        }

        private static string FormatDuration(TimeSpan d)
        {
            if (d < TimeSpan.Zero) d = TimeSpan.Zero;
            if (d.TotalDays >= 1) return $"{(int)d.TotalDays}d {d.Hours}h {d.Minutes}m";
            if (d.TotalHours >= 1) return $"{(int)d.TotalHours}h {d.Minutes}m";
            if (d.TotalMinutes >= 1) return $"{(int)d.TotalMinutes}m {d.Seconds}s";
            return $"{(int)d.TotalSeconds}s";
        }

        private static string FormatBytes(long bytes)
        {
            if (bytes < 1024) return bytes + " B";
            double kb = bytes / 1024.0;
            if (kb < 1024) return kb.ToString("0.#", CultureInfo.InvariantCulture) + " KB";
            double mb = kb / 1024.0;
            return mb.ToString("0.#", CultureInfo.InvariantCulture) + " MB";
        }

        private ExportConfig LoadConfig(ICoreServerAPI api)
        {
            ExportConfig? cfg = null;
            try { cfg = api.LoadModConfig<ExportConfig>(ConfigFile); }
            catch (Exception ex) { api.Logger.Error("[vsauctionexport] Failed to read config, using defaults: {0}", ex.Message); }

            cfg ??= new ExportConfig();
            bool changed = cfg.Sanitize();

            // Always (re)write so a freshly-generated default file / salt / serverId is persisted.
            try { api.StoreModConfig(cfg, ConfigFile); }
            catch (Exception ex) { api.Logger.Warning("[vsauctionexport] Could not persist config: {0}", ex.Message); }

            if (changed) api.Logger.Notification("[vsauctionexport] Config normalized and saved.");
            return cfg;
        }

        private sealed class StateData
        {
            public string? LastAttemptUtc { get; set; }
            public string? LastSuccessUtc { get; set; }
        }

        private void LoadState(ICoreServerAPI api)
        {
            try
            {
                var state = api.LoadModConfig<StateData>(StateFile);
                _lastAttemptUtc = ParseUtc(state?.LastAttemptUtc);
                _lastSuccessUtc = ParseUtc(state?.LastSuccessUtc);
            }
            catch (Exception ex)
            {
                api.Logger.Warning("[vsauctionexport] Could not read state: {0}", ex.Message);
            }
        }

        private static DateTime? ParseUtc(string? s)
        {
            if (s != null && DateTime.TryParse(s, CultureInfo.InvariantCulture,
                    DateTimeStyles.AdjustToUniversal | DateTimeStyles.AssumeUniversal, out var dt))
            {
                return dt;
            }
            return null;
        }

        private void SaveState(ICoreServerAPI api)
        {
            try
            {
                api.StoreModConfig(new StateData
                {
                    LastAttemptUtc = _lastAttemptUtc?.ToString("o", CultureInfo.InvariantCulture),
                    LastSuccessUtc = _lastSuccessUtc?.ToString("o", CultureInfo.InvariantCulture),
                }, StateFile);
            }
            catch (Exception ex)
            {
                api.Logger.Warning("[vsauctionexport] Could not persist state: {0}", ex.Message);
            }
        }

        public override void Dispose()
        {
            try
            {
                RetrieveAuctionPatch.Sink = null;
                _harmony?.UnpatchAll(RetrieveAuctionPatch.HarmonyId);
                if (_api != null && _tickListenerId != 0)
                {
                    _api.Event.UnregisterGameTickListener(_tickListenerId);
                }
                _cts.Cancel();
                _cts.Dispose();
            }
            catch { /* shutdown best effort */ }
            base.Dispose();
        }
    }
}
