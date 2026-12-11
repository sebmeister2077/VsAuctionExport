using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text;
using Newtonsoft.Json;
using Vintagestory.API.Common;
using Vintagestory.GameContent;
using VsAuctionExport.Dto;

namespace VsAuctionExport.Collection
{
    /// <summary>
    /// Keeps the latest mapped state of every auction between snapshots.
    /// <para>
    /// Vanilla <c>ModSystemAuction</c> deletes an auction from its dictionary once it is fully
    /// settled (sold and both item + money collected, or expired/cancelled and the item retrieved).
    /// A periodic snapshot of the dictionary alone would therefore never see most completed sales.
    /// The tracker is fed the live dictionary every tick; when an auction disappears, its last
    /// observed record is moved to a "settled" set (persisted to disk) and included in the next
    /// payload, then dropped once that payload has been delivered or spooled.
    /// </para>
    /// <para>All methods are thread-safe (game thread observes, the post task acknowledges).</para>
    /// </summary>
    public sealed class AuctionTracker
    {
        private sealed class Tracked
        {
            public AuctionDto? Dto;
            public Signature Sig;
            public string FirstSeenUtc = "";
        }

        // Mutable Auction fields; any change triggers a re-map of the DTO.
        private readonly record struct Signature(
            EnumAuctionState State, bool MoneyCollected, double RetrievableTotalHours,
            string? BuyerUid, bool WithDelivery, long DstAuctioneerEntityId);

        private readonly object _lock = new object();
        private readonly Dictionary<long, Tracked> _live = new Dictionary<long, Tracked>();
        private readonly Dictionary<long, AuctionDto> _settled = new Dictionary<long, AuctionDto>();
        private readonly string _settledFile;
        private readonly ILogger _logger;

        public AuctionTracker(string settledFile, ILogger logger)
        {
            _settledFile = settledFile;
            _logger = logger;
            LoadSettled();
        }

        public int LiveCount { get { lock (_lock) return _live.Count; } }
        public int PendingSettledCount { get { lock (_lock) return _settled.Count; } }

        /// <summary>
        /// Reconcile with the server's current auction dictionary. Call on the game thread. This is
        /// the fallback path; collections are normally captured immediately by
        /// <see cref="RecordRetrieval"/>.
        /// </summary>
        public void Observe(IReadOnlyList<Auction> auctions, SnapshotBuilder builder, DateTime nowUtc)
        {
            string utc = SnapshotBuilder.FormatUtc(nowUtc);
            var seen = new HashSet<long>();
            List<AuctionDto>? newlySettled = null;
            bool resurrected = false;

            lock (_lock)
            {
                foreach (var a in auctions)
                {
                    if (a == null) continue;
                    seen.Add(a.AuctionId);
                    // Defensive: an id we considered settled is live again, so the live record wins.
                    if (_settled.Remove(a.AuctionId)) resurrected = true;
                    Upsert(a, builder, utc);
                }

                foreach (var id in _live.Keys.Where(id => !seen.Contains(id)).ToList())
                {
                    var dto = _live[id].Dto;
                    _live.Remove(id);
                    if (dto == null) continue;
                    MarkSettled(dto);
                    _settled[id] = dto;
                    (newlySettled ??= new List<AuctionDto>()).Add(dto);
                }

                if (resurrected) RewriteSettled();
                else if (newlySettled != null) AppendSettled(newlySettled);
            }
        }

        /// <summary>
        /// Capture an auction right after a player collected from it (item or money). If vanilla
        /// deleted it (<paramref name="removed"/>), its final record is saved to the settled set
        /// and disk immediately, to be included in the next export. Otherwise the live record is
        /// refreshed. Call on the game thread.
        /// </summary>
        public void RecordRetrieval(Auction a, bool removed, SnapshotBuilder builder, DateTime nowUtc)
        {
            string utc = SnapshotBuilder.FormatUtc(nowUtc);
            lock (_lock)
            {
                var t = Upsert(a, builder, utc);
                if (!removed || t?.Dto == null) return;

                _live.Remove(a.AuctionId);
                _settled[a.AuctionId] = t.Dto;
                AppendSettled(new List<AuctionDto> { t.Dto });
            }
        }

        // Caller holds _lock. Returns null if the auction couldn't be mapped.
        private Tracked? Upsert(Auction a, SnapshotBuilder builder, string utc)
        {
            var sig = new Signature(a.State, a.MoneyCollected, a.RetrievableTotalHours,
                a.BuyerUid, a.WithDelivery, a.DstAuctioneerEntityId);

            if (!_live.TryGetValue(a.AuctionId, out var t))
            {
                t = new Tracked { FirstSeenUtc = utc };
                _live[a.AuctionId] = t;
            }

            if (t.Dto == null || t.Sig != sig)
            {
                try
                {
                    var dto = builder.MapAuction(a, utc);
                    dto.ObservedUtc = t.FirstSeenUtc;
                    t.Dto = dto;
                    t.Sig = sig;
                }
                catch (Exception ex)
                {
                    _logger.Warning("[vsauctionexport] Failed to map auction {0}: {1}", a.AuctionId, ex.Message);
                    return null;
                }
            }
            t.Dto!.LastObservedUtc = utc;
            return t;
        }

        /// <summary>
        /// Force every live auction to be re-mapped on the next <see cref="Observe"/> (e.g. after a
        /// config reload changed the privacy toggles). First-seen times are kept.
        /// </summary>
        public void Invalidate()
        {
            lock (_lock)
            {
                foreach (var t in _live.Values) t.Dto = null;
            }
        }

        /// <summary>
        /// Everything to export now: the live auctions plus settled ones not yet handed off.
        /// <paramref name="settledIds"/> must be passed to <see cref="Acknowledge"/> once the payload
        /// is safely delivered or spooled.
        /// </summary>
        public List<AuctionDto> Collect(out List<long> settledIds)
        {
            lock (_lock)
            {
                var result = new List<AuctionDto>(_live.Count + _settled.Count);
                foreach (var t in _live.Values)
                    if (t.Dto != null) result.Add(t.Dto);
                result.AddRange(_settled.Values);
                settledIds = _settled.Keys.ToList();
                return result;
            }
        }

        /// <summary>Drop settled auctions that are now contained in a delivered or spooled payload.</summary>
        public void Acknowledge(IReadOnlyCollection<long> settledIds)
        {
            if (settledIds.Count == 0) return;
            lock (_lock)
            {
                foreach (var id in settledIds) _settled.Remove(id);
                RewriteSettled();
            }
        }

        // Vanilla only deletes an auction once it is fully settled: a sale whose item AND money were
        // both collected, or an expired/cancelled listing whose item was retrieved.
        private static void MarkSettled(AuctionDto dto)
        {
            if (dto.State == nameof(EnumAuctionState.Sold) || dto.State == nameof(EnumAuctionState.SoldRetrieved))
            {
                dto.State = nameof(EnumAuctionState.SoldRetrieved);
                dto.MoneyCollected = true;
            }
        }

        private void LoadSettled()
        {
            try
            {
                if (!File.Exists(_settledFile)) return;
                foreach (var line in File.ReadAllLines(_settledFile, Encoding.UTF8))
                {
                    if (string.IsNullOrWhiteSpace(line)) continue;
                    try
                    {
                        var dto = JsonConvert.DeserializeObject<AuctionDto>(line);
                        if (dto != null) _settled[dto.AuctionId] = dto;
                    }
                    catch (JsonException) { /* skip a torn line from a crash mid-append */ }
                }
                if (_settled.Count > 0)
                    _logger.Notification("[vsauctionexport] Restored {0} settled auction(s) awaiting export.", _settled.Count);
            }
            catch (Exception ex)
            {
                _logger.Warning("[vsauctionexport] Could not read {0}: {1}", _settledFile, ex.Message);
            }
        }

        private void AppendSettled(List<AuctionDto> dtos)
        {
            try
            {
                Directory.CreateDirectory(Path.GetDirectoryName(_settledFile)!);
                var sb = new StringBuilder();
                foreach (var dto in dtos) sb.Append(JsonConvert.SerializeObject(dto, Formatting.None)).Append('\n');
                File.AppendAllText(_settledFile, sb.ToString(), new UTF8Encoding(false));
            }
            catch (Exception ex)
            {
                _logger.Warning("[vsauctionexport] Could not persist settled auctions: {0}", ex.Message);
            }
        }

        private void RewriteSettled()
        {
            try
            {
                if (_settled.Count == 0)
                {
                    if (File.Exists(_settledFile)) File.Delete(_settledFile);
                    return;
                }
                Directory.CreateDirectory(Path.GetDirectoryName(_settledFile)!);
                string tmp = _settledFile + ".tmp";
                var sb = new StringBuilder();
                foreach (var dto in _settled.Values) sb.Append(JsonConvert.SerializeObject(dto, Formatting.None)).Append('\n');
                File.WriteAllText(tmp, sb.ToString(), new UTF8Encoding(false));
                File.Move(tmp, _settledFile, overwrite: true);
            }
            catch (Exception ex)
            {
                _logger.Warning("[vsauctionexport] Could not rewrite {0}: {1}", _settledFile, ex.Message);
            }
        }
    }
}
