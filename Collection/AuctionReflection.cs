using System;
using System.Collections.Generic;
using System.Reflection;
using Vintagestory.API.Common;
using Vintagestory.GameContent;

namespace VsAuctionExport.Collection
{
    /// <summary>
    /// Reads the full set of auctions off <see cref="ModSystemAuction"/>. The public
    /// <c>GetActiveAuctions()</c> only returns Active + Sold listings, so we reflect the
    /// protected <c>auctionsData</c> field and read its public <c>auctions</c> dictionary,
    /// which contains EVERY auction including terminal Expired / SoldRetrieved states.
    /// </summary>
    public sealed class AuctionReflection
    {
        private readonly ModSystemAuction _auctionMod;
        private readonly FieldInfo? _auctionsDataField;
        private readonly FieldInfo? _auctionsDictField;
        private readonly ILogger _logger;

        public bool IsUsable { get; }

        public AuctionReflection(ModSystemAuction auctionMod, ILogger logger)
        {
            _auctionMod = auctionMod;
            _logger = logger;

            _auctionsDataField = typeof(ModSystemAuction).GetField(
                "auctionsData",
                BindingFlags.Instance | BindingFlags.NonPublic | BindingFlags.Public);

            if (_auctionsDataField == null)
            {
                _logger.Error("[vsauctionexport] ModSystemAuction.auctionsData field not found — mod disabled.");
                return;
            }

            _auctionsDictField = typeof(AuctionsData).GetField(
                "auctions",
                BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic);

            if (_auctionsDictField == null)
            {
                _logger.Error("[vsauctionexport] AuctionsData.auctions field not found — mod disabled.");
                return;
            }

            IsUsable = true;
        }

        /// <summary>
        /// Snapshot every auction currently held by the server. Returns an empty list on any
        /// failure (never throws).
        /// </summary>
        public IReadOnlyList<Auction> GetAll()
        {
            TryGetAll(out var result);
            return result;
        }

        /// <summary>
        /// Like <see cref="GetAll"/>, but reports whether the dictionary was actually read, so a
        /// failed read is not mistaken for "every auction was removed".
        /// </summary>
        public bool TryGetAll(out IReadOnlyList<Auction> auctions)
        {
            var result = new List<Auction>();
            auctions = result;
            var dict = GetDictionary();
            if (dict == null) return false;

            try
            {
                foreach (var kv in dict)
                {
                    if (kv.Value != null) result.Add(kv.Value);
                }
                return true;
            }
            catch (Exception ex)
            {
                _logger.Warning("[vsauctionexport] Failed to read auctions via reflection: {0}", ex);
                result.Clear();
                return false;
            }
        }

        /// <summary>Look up one auction by id. Returns null if absent or unreadable.</summary>
        public Auction? TryGet(long auctionId)
        {
            var dict = GetDictionary();
            try { return dict != null && dict.TryGetValue(auctionId, out var a) ? a : null; }
            catch { return null; }
        }

        /// <summary>Whether the server still holds the auction. Null if the dictionary is unreadable.</summary>
        public bool? Contains(long auctionId)
        {
            var dict = GetDictionary();
            try { return dict?.ContainsKey(auctionId); }
            catch { return null; }
        }

        private Vintagestory.API.Datastructures.OrderedDictionary<long, Auction>? GetDictionary()
        {
            if (!IsUsable || _auctionsDataField == null || _auctionsDictField == null) return null;
            try
            {
                if (_auctionsDataField.GetValue(_auctionMod) is not AuctionsData data) return null;
                return _auctionsDictField.GetValue(data) as Vintagestory.API.Datastructures.OrderedDictionary<long, Auction>;
            }
            catch (Exception ex)
            {
                _logger.Warning("[vsauctionexport] Failed to read auctions via reflection: {0}", ex.Message);
                return null;
            }
        }
    }
}
