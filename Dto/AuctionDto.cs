using System.Collections.Generic;
using Newtonsoft.Json;

namespace VsAuctionExport.Dto
{
    /// <summary>
    /// Decoded item contents of an auction. Mirrors the consumer's <c>Item</c> object
    /// (see <c>process_auction_data.py</c> / VsClayProxy <c>AuctionItemStack</c>).
    /// </summary>
    public sealed class AuctionItemDto
    {
        [JsonProperty("ClassId")] public int ClassId { get; set; }
        [JsonProperty("Id")] public int Id { get; set; }
        [JsonProperty("StackSize")] public int StackSize { get; set; }

        /// <summary>Resolved item/block code, e.g. <c>game:ingot-copper</c> (server-side bonus).</summary>
        [JsonProperty("Code", NullValueHandling = NullValueHandling.Ignore)]
        public string? Code { get; set; }

        /// <summary>Localized display name (server-side bonus).</summary>
        [JsonProperty("Name", NullValueHandling = NullValueHandling.Ignore)]
        public string? Name { get; set; }

        [JsonProperty("RawHex", NullValueHandling = NullValueHandling.Ignore)]
        public string? RawHex { get; set; }

        [JsonProperty("Attributes", NullValueHandling = NullValueHandling.Ignore)]
        public Dictionary<string, string>? Attributes { get; set; }
    }

    /// <summary>
    /// One auction listing. Field names mirror <c>Vintagestory.GameContent.Auction</c> and the
    /// consumer JSONL schema so the existing pipeline ingests it unchanged. Nullable properties
    /// with <see cref="NullValueHandling.Ignore"/> are omitted when disabled by config.
    /// </summary>
    public sealed class AuctionDto
    {
        [JsonProperty("AuctionId")] public long AuctionId { get; set; }
        [JsonProperty("State")] public string State { get; set; } = "";

        [JsonProperty("MoneyCollected")] public bool MoneyCollected { get; set; }
        [JsonProperty("WithDelivery")] public bool WithDelivery { get; set; }

        [JsonProperty("Price", NullValueHandling = NullValueHandling.Ignore)]
        public int? Price { get; set; }
        [JsonProperty("TraderCut", NullValueHandling = NullValueHandling.Ignore)]
        public int? TraderCut { get; set; }

        [JsonProperty("PostedTotalHours", NullValueHandling = NullValueHandling.Ignore)]
        public double? PostedTotalHours { get; set; }
        [JsonProperty("ExpireTotalHours", NullValueHandling = NullValueHandling.Ignore)]
        public double? ExpireTotalHours { get; set; }
        [JsonProperty("RetrievableTotalHours", NullValueHandling = NullValueHandling.Ignore)]
        public double? RetrievableTotalHours { get; set; }

        /// <summary>
        /// Listing duration the seller chose (<c>ExpireTotalHours - PostedTotalHours</c>). Vanilla sets
        /// <c>ExpireTotalHours</c> once at creation, so this is stable for the life of the auction.
        /// </summary>
        [JsonProperty("InitialDurationHours", NullValueHandling = NullValueHandling.Ignore)]
        public double? InitialDurationHours { get; set; }

        [JsonProperty("SellerName", NullValueHandling = NullValueHandling.Ignore)]
        public string? SellerName { get; set; }
        [JsonProperty("SellerUid", NullValueHandling = NullValueHandling.Ignore)]
        public string? SellerUid { get; set; }
        [JsonProperty("SellerEntityId", NullValueHandling = NullValueHandling.Ignore)]
        public long? SellerEntityId { get; set; }

        [JsonProperty("BuyerName", NullValueHandling = NullValueHandling.Ignore)]
        public string? BuyerName { get; set; }
        [JsonProperty("BuyerUid", NullValueHandling = NullValueHandling.Ignore)]
        public string? BuyerUid { get; set; }

        [JsonProperty("SrcX", NullValueHandling = NullValueHandling.Ignore)]
        public double? SrcX { get; set; }
        [JsonProperty("SrcY", NullValueHandling = NullValueHandling.Ignore)]
        public double? SrcY { get; set; }
        [JsonProperty("SrcZ", NullValueHandling = NullValueHandling.Ignore)]
        public double? SrcZ { get; set; }
        [JsonProperty("SrcAuctioneerEntityId", NullValueHandling = NullValueHandling.Ignore)]
        public long? SrcAuctioneerEntityId { get; set; }

        [JsonProperty("DstX", NullValueHandling = NullValueHandling.Ignore)]
        public double? DstX { get; set; }
        [JsonProperty("DstY", NullValueHandling = NullValueHandling.Ignore)]
        public double? DstY { get; set; }
        [JsonProperty("DstZ", NullValueHandling = NullValueHandling.Ignore)]
        public double? DstZ { get; set; }
        [JsonProperty("DstAuctioneerEntityId", NullValueHandling = NullValueHandling.Ignore)]
        public long? DstAuctioneerEntityId { get; set; }

        [JsonProperty("Item", NullValueHandling = NullValueHandling.Ignore)]
        public AuctionItemDto? Item { get; set; }

        // Snapshot provenance (lowercase-first to match the consumer schema).
        [JsonProperty("observedUtc")] public string ObservedUtc { get; set; } = "";
        [JsonProperty("lastObservedUtc")] public string LastObservedUtc { get; set; } = "";
    }

    /// <summary>
    /// The signed, POSTed payload wrapping a full snapshot of all auctions.
    /// </summary>
    public sealed class SnapshotEnvelope
    {
        [JsonProperty("schemaVersion")] public int SchemaVersion { get; set; } = 1;
        [JsonProperty("serverId")] public string ServerId { get; set; } = "";
        [JsonProperty("serverName")] public string ServerName { get; set; } = "";
        [JsonProperty("snapshotUtc")] public string SnapshotUtc { get; set; } = "";
        [JsonProperty("snapshotId")] public string SnapshotId { get; set; } = "";
        [JsonProperty("count")] public int Count { get; set; }
        [JsonProperty("configFingerprint")] public string ConfigFingerprint { get; set; } = "";
        [JsonProperty("auctions")] public List<AuctionDto> Auctions { get; set; } = new List<AuctionDto>();
    }
}
