using System;
using HarmonyLib;
using Vintagestory.API.Common;
using Vintagestory.GameContent;

namespace VsAuctionExport.Collection
{
    /// <summary>
    /// Hooks <c>ModSystemAuction.RetrieveAuction</c>: the only place vanilla deletes auctions. Every
    /// successful collection (buyer picks up the item, seller cancels / retrieves an expired item /
    /// collects the money) is reported to <see cref="Sink"/> with the auction's final state, so a
    /// settled auction is saved the moment it is collected rather than discovered later by polling.
    /// </summary>
    public static class RetrieveAuctionPatch
    {
        public const string HarmonyId = "vsauctionexport.retrieve";

        /// <summary>Receives (auction, removedFromServer). Null while the export is inactive.</summary>
        public static Action<Auction, bool>? Sink;

        private static AuctionReflection? _reflection;
        private static ILogger? _logger;

        public static Harmony? Apply(AuctionReflection reflection, ILogger logger)
        {
            _reflection = reflection;
            _logger = logger;
            try
            {
                var original = AccessTools.Method(typeof(ModSystemAuction), nameof(ModSystemAuction.RetrieveAuction));
                if (original == null)
                {
                    logger.Warning("[vsauctionexport] ModSystemAuction.RetrieveAuction not found; collections are captured by polling only.");
                    return null;
                }
                var harmony = new Harmony(HarmonyId);
                harmony.Patch(original,
                    prefix: new HarmonyMethod(typeof(RetrieveAuctionPatch), nameof(Prefix)),
                    postfix: new HarmonyMethod(typeof(RetrieveAuctionPatch), nameof(Postfix)));
                return harmony;
            }
            catch (Exception ex)
            {
                logger.Warning("[vsauctionexport] Could not patch RetrieveAuction ({0}); collections are captured by polling only.", ex.Message);
                return null;
            }
        }

        // The auction object is grabbed before the call because vanilla may delete it.
        private static void Prefix(long auctionId, out Auction? __state)
        {
            __state = null;
            try
            {
                if (Sink != null) __state = _reflection?.TryGet(auctionId);
            }
            catch { /* never break vanilla */ }
        }

        private static void Postfix(long auctionId, ref string failureCode, Auction? __state)
        {
            if (__state == null || failureCode != null) return;
            try
            {
                bool removed = _reflection?.Contains(auctionId) == false;
                Sink?.Invoke(__state, removed);
            }
            catch (Exception ex)
            {
                _logger?.Warning("[vsauctionexport] Failed to record collection of auction {0}: {1}", auctionId, ex.Message);
            }
        }
    }
}
