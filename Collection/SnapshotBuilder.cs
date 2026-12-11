using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Security.Cryptography;
using System.Text;
using Vintagestory.API.Common;
using Vintagestory.API.Datastructures;
using Vintagestory.GameContent;
using VsAuctionExport.Config;
using VsAuctionExport.Dto;

namespace VsAuctionExport.Collection
{
    /// <summary>
    /// Maps in-memory <see cref="Auction"/> objects to the privacy-filtered <see cref="AuctionDto"/>
    /// and assembles the <see cref="SnapshotEnvelope"/>.
    /// </summary>
    public sealed class SnapshotBuilder
    {
        private readonly IWorldAccessor _world;
        private readonly ExportConfig _config;
        private readonly ILogger _logger;
        private readonly string _configFingerprint;
        private readonly string _serverName;

        public SnapshotBuilder(IWorldAccessor world, ExportConfig config, ILogger logger, string serverName = "")
        {
            _world = world;
            _config = config;
            _logger = logger;
            _serverName = serverName ?? "";
            _configFingerprint = ComputeConfigFingerprint(config.Fields);
        }

        public static string FormatUtc(DateTime utc) =>
            utc.ToString("yyyy-MM-ddTHH:mm:ss.fffffffZ", CultureInfo.InvariantCulture);

        /// <summary>
        /// Wrap already-mapped auctions in an envelope, applying the <c>Fields.States</c> filter.
        /// </summary>
        public SnapshotEnvelope Build(IEnumerable<AuctionDto> auctions, DateTime snapshotUtc, string snapshotId)
        {
            var states = BuildStateFilter(_config.Fields.States);

            var envelope = new SnapshotEnvelope
            {
                ServerId = _config.ServerId,
                ServerName = _serverName,
                SnapshotUtc = FormatUtc(snapshotUtc),
                SnapshotId = snapshotId,
                ConfigFingerprint = _configFingerprint,
            };

            foreach (var dto in auctions)
            {
                if (dto == null) continue;
                if (states != null && !states.Contains(dto.State)) continue;
                envelope.Auctions.Add(dto);
            }

            envelope.Count = envelope.Auctions.Count;
            return envelope;
        }

        public string ConfigFingerprint => _configFingerprint;

        /// <summary>
        /// Map one live auction to its privacy-filtered DTO. Both observation timestamps are set to
        /// <paramref name="utc"/>; the tracker overrides <c>observedUtc</c> with the first-seen time.
        /// </summary>
        public AuctionDto MapAuction(Auction a, string utc)
        {
            var f = _config.Fields;
            var dto = new AuctionDto
            {
                AuctionId = a.AuctionId,
                State = a.State.ToString(),
                MoneyCollected = a.MoneyCollected,
                WithDelivery = a.WithDelivery,
                ObservedUtc = utc,
                LastObservedUtc = utc,
            };

            if (f.IncludePrices)
            {
                dto.Price = a.Price;
                dto.TraderCut = a.TraderCut;
            }

            if (f.IncludeTimestamps)
            {
                dto.PostedTotalHours = a.PostedTotalHours;
                dto.ExpireTotalHours = a.ExpireTotalHours;
                dto.RetrievableTotalHours = a.RetrievableTotalHours;
                dto.InitialDurationHours = a.ExpireTotalHours - a.PostedTotalHours;
            }

            if (f.IncludeSellerIdentity)
            {
                dto.SellerName = f.AnonymizeUsers ? Anonymize(a.SellerName) : a.SellerName;
                dto.SellerUid = f.AnonymizeUsers ? Anonymize(a.SellerUid) : a.SellerUid;
                dto.SellerEntityId = f.AnonymizeUsers ? null : a.SellerEntityId;
            }

            if (f.IncludeBuyerIdentity)
            {
                dto.BuyerName = f.AnonymizeUsers ? Anonymize(a.BuyerName) : a.BuyerName;
                dto.BuyerUid = f.AnonymizeUsers ? Anonymize(a.BuyerUid) : a.BuyerUid;
            }

            if (f.IncludeTraderLocations)
            {
                if (a.SrcAuctioneerEntityPos != null)
                {
                    dto.SrcX = a.SrcAuctioneerEntityPos.X;
                    dto.SrcY = a.SrcAuctioneerEntityPos.Y;
                    dto.SrcZ = a.SrcAuctioneerEntityPos.Z;
                }
                dto.SrcAuctioneerEntityId = a.SrcAuctioneerEntityId;

                if (a.DstAuctioneerEntityPos != null)
                {
                    dto.DstX = a.DstAuctioneerEntityPos.X;
                    dto.DstY = a.DstAuctioneerEntityPos.Y;
                    dto.DstZ = a.DstAuctioneerEntityPos.Z;
                }
                dto.DstAuctioneerEntityId = a.DstAuctioneerEntityId;
            }

            dto.Item = MapItem(a.ItemStack);
            return dto;
        }

        private AuctionItemDto? MapItem(ItemStack? stack)
        {
            if (stack == null) return null;

            // Resolve so Collectible / Code / GetName() are available server-side.
            if (stack.Collectible == null)
            {
                try { stack.ResolveBlockOrItem(_world); } catch { /* best effort */ }
            }

            var item = new AuctionItemDto
            {
                ClassId = (int)stack.Class,
                Id = stack.Id,
                StackSize = stack.StackSize,
                Code = stack.Collectible?.Code?.ToShortString(),
            };

            try { item.Name = stack.GetName(); } catch { /* localization may be unavailable */ }

            if (_config.Fields.IncludeRawItemHex)
            {
                try { item.RawHex = ToHex(stack.ToBytes()); }
                catch (Exception ex) { _logger.Warning("[vsauctionexport] ItemStack.ToBytes failed: {0}", ex.Message); }
            }

            if (_config.Fields.IncludeItemAttributes)
            {
                item.Attributes = ShallowAttributes(stack.Attributes);
            }

            return item;
        }

        private static Dictionary<string, string>? ShallowAttributes(ITreeAttribute? tree)
        {
            if (tree == null || tree.Count == 0) return null;
            var result = new Dictionary<string, string>();
            foreach (var kv in tree)
            {
                if (kv.Value == null) continue;
                object? val;
                try { val = kv.Value.GetValue(); } catch { continue; }
                if (val == null) continue;
                // Only keep flat scalars; skip nested trees / arrays.
                if (val is ITreeAttribute || val is Array) continue;
                result[kv.Key] = Convert.ToString(val, CultureInfo.InvariantCulture) ?? "";
            }
            return result.Count > 0 ? result : null;
        }

        private string? Anonymize(string? value)
        {
            if (string.IsNullOrEmpty(value)) return null;
            using var hmac = new HMACSHA256(Encoding.UTF8.GetBytes(_config.Fields.AnonymizationSalt ?? ""));
            byte[] hash = hmac.ComputeHash(Encoding.UTF8.GetBytes(value));
            // 12 bytes (24 hex chars) is plenty to avoid collisions while staying compact.
            var sb = new StringBuilder(24);
            for (int i = 0; i < 12; i++) sb.Append(hash[i].ToString("x2", CultureInfo.InvariantCulture));
            return sb.ToString();
        }

        private static HashSet<string>? BuildStateFilter(List<string>? states)
        {
            if (states == null || states.Count == 0) return null;
            return new HashSet<string>(states, StringComparer.OrdinalIgnoreCase);
        }

        private static string ToHex(byte[] bytes)
        {
            var sb = new StringBuilder(bytes.Length * 2);
            foreach (byte b in bytes) sb.Append(b.ToString("x2", CultureInfo.InvariantCulture));
            return sb.ToString();
        }

        /// <summary>
        /// A short hash over the privacy-relevant field toggles so a consumer can detect when the
        /// export policy changed between snapshots.
        /// </summary>
        private static string ComputeConfigFingerprint(FieldsConfig f)
        {
            string canonical = string.Join("|",
                f.IncludeSellerIdentity, f.IncludeBuyerIdentity, f.AnonymizeUsers,
                f.IncludeTraderLocations, f.IncludePrices, f.IncludeTimestamps,
                f.IncludeItemAttributes, f.IncludeRawItemHex,
                string.Join(",", f.States ?? new List<string>()));

            using var sha = SHA256.Create();
            byte[] hash = sha.ComputeHash(Encoding.UTF8.GetBytes(canonical));
            var sb = new StringBuilder(16);
            for (int i = 0; i < 8; i++) sb.Append(hash[i].ToString("x2", CultureInfo.InvariantCulture));
            return sb.ToString();
        }
    }
}
