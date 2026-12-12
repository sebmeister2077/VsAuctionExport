#!/usr/bin/env python3
"""Preprocess the raw Auction House capture (JSONL) into compact, pre-aggregated
JSON artifacts consumed by the frontend Auction House explorer.

Run manually whenever the raw capture is refreshed:

    python backend/process_auction_data.py

Inputs
------
- Raw capture:   frontend/src/assets/Auction/auction-events.jsonl
- Item map (optional): backend/auction_item_map.json
      { "<itemId>": {"code": "game:ingot-copper", "name": "Copper ingot",
                      "category": "ingot"}, ... }
  If absent (or an id is missing), the numeric id is used as the name and a
  category is heuristically derived from the code when available.

Outputs (written to frontend/public/auction/)
--------------------------------------------
- listings.json   compact one-row-per-auction records (no RawHex)
- summary.json    precomputed aggregates (per-item stats, leaderboards, heatmap
                  bins, market totals, time series, generatedUtc)
- items.json      itemId -> {name, category, code, classType, maxStackSize}

Key data rules (see plans/auction-house-explorer-plan.md):
- Dedup to the newest row per AuctionId (raw file has partial duplicates as an
  auction moves Active -> Sold -> SoldRetrieved / Expired).
- Item.Id / Item.StackSize in the JSON are unreliable; decode Item.RawHex.
- Players identified by Uid; auctioneers clustered by rounded coordinates.
- Fair-price / medians computed from SOLD listings only.
"""

from __future__ import annotations

import argparse
import bisect
import hashlib
import json
import math
import random
import re
import struct
import zlib
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

# --------------------------------------------------------------------------- #
# Paths
# --------------------------------------------------------------------------- #
REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_INPUT = REPO_ROOT / "frontend" / "src" / "assets" / "Auction" / "auction-events.jsonl"
DEFAULT_ITEM_MAP = REPO_ROOT / "backend" / "auction_item_map.json"
# Game registry mapping numeric item/block ids to their codes (split into
# "Items" and "Blocks"). Exported from the server; used to resolve human
# readable names when an explicit item map entry is missing.
DEFAULT_REGISTRY = (
    REPO_ROOT / "frontend" / "src" / "assets" / "Auction" / "registry-tops.vintagestory.at.json"
)
# Curated known-item datasets (bare-code keyed): items with a loot rarity and items
# sold by traders. Their codes are added to the catalogue even when never auctioned,
# so the Item Search page lists them (and their rarity) before anyone lists one.
DEFAULT_ITEM_SOURCES = REPO_ROOT / "frontend" / "src" / "assets" / "GameData" / "item-sources.json"
DEFAULT_TRADER_WARES = REPO_ROOT / "frontend" / "src" / "assets" / "GameData" / "trader-wares.json"
DEFAULT_OUTPUT_DIR = REPO_ROOT / "frontend" / "public" / "auction"

# States that mean the auction actually sold.
SOLD_STATES = {"Sold", "SoldRetrieved"}
# Terminal (completed) states, preferred when deduplicating.
TERMINAL_STATES = {"Sold", "SoldRetrieved", "Expired"}

# An unsold listing that became retrievable before its natural expiry (its
# posting time plus the chosen listing duration) was pulled early by the seller
# rather than running its full term — treated as a cancellation. A small
# tolerance guards against float/capture-timing noise so a listing that ran
# essentially its whole duration isn't misflagged as cancelled.
CANCEL_TOLERANCE_HOURS = 1

# Heatmap grid resolution in world blocks.
HEATMAP_BIN = 512
# Auctioneer clustering resolution in world blocks.
AUCTIONEER_BIN = 8

# The auction event coordinates are absolute world blocks, but the webmap
# (and the in-game HUD) display coordinates relative to the map centre.
# Convert absolute -> map-relative by subtracting the map middle. 512000 is
# the default for a 1,024,000-block world (see backend/app/core/mapdb.py's
# DEFAULT_MAP_MIDDLE and config_reader.get_map_offsets).
MAP_MIDDLE = 512000


def _to_relative(value: Any) -> float:
    """Convert an absolute world coordinate to map-relative. Zero/None means
    "unknown" and is preserved as 0.0 so downstream truthiness checks (e.g.
    delivery destination present?) keep working."""
    v = float(value or 0.0)
    return v - MAP_MIDDLE if v else 0.0


# --------------------------------------------------------------------------- #
# Deposit fee
# --------------------------------------------------------------------------- #
# When a seller lists an auction they pay a non-refundable deposit (separate
# from the TraderCut sale commission and the delivery fee). It is set by the
# listing duration in weeks. The raw capture carries the duration as
# `InitialDurationHours`; one in-game week is 168 hours.
HOURS_PER_WEEK = 168
DEPOSIT_FEE_BY_WEEKS = {
    3: 1,
    5: 1,
    6: 2,
    10: 2,
    9: 3,
    15: 3,
    12: 4,
    20: 4,
    25: 5,
}

# Total price (in gears) that marks a listing as an external/barter trade: the
# item is moved over the Auction House for a token 1-gear price while the real
# payment happens off-platform. These are excluded from every price statistic.
EXTERNAL_TRADE_PRICE = 1
# Pre-arranged barter trades sell almost instantly (the buyer is standing by), so
# only 1-gear sales that concluded within this many in-game hours are treated as
# external trades — a genuinely cheap item usually sits on the board longer.
# 20 in-game hours ≈ 40 real minutes (1 real hour ≈ 30 in-game hours).
EXTERNAL_TRADE_MAX_HOURS = float("inf")


def duration_weeks_for_hours(initial_duration_hours: Any) -> Optional[int]:
    """The listing length in whole in-game weeks the seller chose, derived from
    its initial duration. Returns None when the duration is missing/unknown."""
    hours = float(initial_duration_hours or 0)
    if hours <= 0:
        return None
    return round(hours / HOURS_PER_WEEK)


def deposit_fee_for_hours(initial_duration_hours: Any) -> int:
    """Deposit (in gears) the seller paid to list the auction, derived from its
    initial duration. Returns 0 when the duration is missing or doesn't match a
    known listing-length option."""
    weeks = duration_weeks_for_hours(initial_duration_hours)
    if weeks is None:
        return 0
    return DEPOSIT_FEE_BY_WEEKS.get(weeks, 0)


# --------------------------------------------------------------------------- #
# Delivery fee
# --------------------------------------------------------------------------- #
# The delivery fee the buyer pays (in gears) mirrors
# Vintagestory.GameContent.SystemAuction.DeliveryCostsByDistance: a nonlinear curve
# ceil(3.5 * ln((distance - 200) / 10000 + 1) * mul), where `mul` is the server's
# `auctionHouseDeliveryPriceMul` worldconfig (assumed default 1). The raw capture's own
# `DeliveryFeeGears` field was computed with a wrong linear formula and is IGNORED — the
# fee is recomputed here from the src->dst trader distance.
AUCTION_DELIVERY_PRICE_MUL = 1.0


def delivery_fee_for_distance(distance: Any) -> int:
    """Delivery fee (in gears) for a src->dst trader distance, matching the game's
    log curve. Returns 0 for a missing or short distance (short deliveries are free)."""
    d = float(distance or 0)
    if d <= 0:
        return 0
    fee = math.ceil(3.5 * math.log((d - 200) / 10000 + 1) * AUCTION_DELIVERY_PRICE_MUL)
    return max(0, fee)


# --------------------------------------------------------------------------- #
# RawHex ItemStack decoding
# --------------------------------------------------------------------------- #
# Vintage Story TreeAttribute type ids (subset we can decode safely).
ATTR_INT = 1
ATTR_LONG = 2
ATTR_DOUBLE = 3
ATTR_FLOAT = 4
ATTR_STRING = 5
ATTR_TREE = 6
ATTR_ITEMSTACK = 7
ATTR_BYTES = 8
ATTR_BOOL = 9
ATTR_STRING_ARRAY = 10
ATTR_INT_ARRAY = 11
ATTR_FLOAT_ARRAY = 12
ATTR_DOUBLE_ARRAY = 13
ATTR_TREE_ARRAY = 14
ATTR_LONG_ARRAY = 15
ATTR_BOOL_ARRAY = 16


class _Reader:
    """Minimal little-endian binary reader matching .NET BinaryReader semantics."""

    def __init__(self, buf: bytes):
        self.buf = buf
        self.pos = 0

    def _take(self, n: int) -> bytes:
        if self.pos + n > len(self.buf):
            raise EOFError("unexpected end of ItemStack bytes")
        chunk = self.buf[self.pos : self.pos + n]
        self.pos += n
        return chunk

    def byte(self) -> int:
        return self._take(1)[0]

    def uint16(self) -> int:
        return struct.unpack("<H", self._take(2))[0]

    def int32(self) -> int:
        return struct.unpack("<i", self._take(4))[0]

    def int64(self) -> int:
        return struct.unpack("<q", self._take(8))[0]

    def float32(self) -> float:
        return struct.unpack("<f", self._take(4))[0]

    def double(self) -> float:
        return struct.unpack("<d", self._take(8))[0]

    def string(self) -> str:
        # .NET BinaryWriter uses a 7-bit-encoded length prefix.
        length = 0
        shift = 0
        while True:
            b = self.byte()
            length |= (b & 0x7F) << shift
            if (b & 0x80) == 0:
                break
            shift += 7
        return self._take(length).decode("utf-8", errors="replace")


def _read_tree(r: _Reader) -> Dict[str, Any]:
    """Best-effort parse of a TreeAttribute. Stops at the 0 end-marker or on an
    attribute type we don't decode (returns whatever was parsed so far)."""
    out: Dict[str, Any] = {}
    while True:
        attr_id = r.byte()
        if attr_id == 0:
            break
        key = r.string()
        if attr_id == ATTR_INT:
            out[key] = r.int32()
        elif attr_id == ATTR_LONG:
            out[key] = r.int64()
        elif attr_id == ATTR_DOUBLE:
            out[key] = r.double()
        elif attr_id == ATTR_FLOAT:
            out[key] = round(r.float32(), 6)
        elif attr_id == ATTR_STRING:
            out[key] = r.string()
        elif attr_id == ATTR_BOOL:
            out[key] = bool(r.byte())
        elif attr_id == ATTR_TREE:
            out[key] = _read_tree(r)
        elif attr_id == ATTR_BYTES:
            # ByteArrayAttribute uses a 2-byte (ushort) length prefix, unlike
            # every other array type which uses a 4-byte int length.
            n = r.uint16()
            out[key] = [r.byte() for _ in range(n)]
        elif attr_id == ATTR_INT_ARRAY:
            n = r.int32()
            out[key] = [r.int32() for _ in range(n)]
        elif attr_id == ATTR_LONG_ARRAY:
            n = r.int32()
            out[key] = [r.int64() for _ in range(n)]
        elif attr_id == ATTR_FLOAT_ARRAY:
            n = r.int32()
            out[key] = [round(r.float32(), 6) for _ in range(n)]
        elif attr_id == ATTR_DOUBLE_ARRAY:
            n = r.int32()
            out[key] = [r.double() for _ in range(n)]
        elif attr_id == ATTR_BOOL_ARRAY:
            n = r.int32()
            out[key] = [bool(r.byte()) for _ in range(n)]
        elif attr_id == ATTR_STRING_ARRAY:
            n = r.int32()
            out[key] = [r.string() for _ in range(n)]
        elif attr_id == ATTR_TREE_ARRAY:
            n = r.int32()
            out[key] = [_read_tree(r) for _ in range(n)]
        elif attr_id == ATTR_ITEMSTACK:
            # Nested ItemStack (e.g. a container's `contents` liquid). A leading
            # bool marks presence (ItemstackAttribute writes `value == null`, so
            # 0 = a stack follows); the stack itself is class/id/stackSize + tree.
            out[key] = _read_stack(r) if r.byte() == 0 else None
        else:
            # Any unknown attribute type: can't reliably advance past it, so stop
            # attribute parsing here.
            out["_partial"] = True
            break
    return out


def _read_stack(r: _Reader) -> Dict[str, Any]:
    """Read a serialized ItemStack body (int32 class, id, stackSize, then a
    TreeAttribute). Shared by the top-level decoder and nested itemstack attrs."""
    class_type = r.int32()
    item_id = r.int32()
    stack_size = r.int32()
    attrs: Dict[str, Any] = {}
    try:
        attrs = _read_tree(r)
    except EOFError:
        pass
    return {
        "classType": "Item" if class_type == 1 else "Block",
        "itemId": item_id,
        "stackSize": max(1, stack_size),
        "attributes": attrs,
    }


def decode_itemstack(raw_hex: Optional[str]) -> Optional[Dict[str, Any]]:
    """Decode a serialized ItemStack. Returns classType/itemId/stackSize plus a
    best-effort attribute dict, or None if the base header can't be read."""
    if not raw_hex:
        return None
    try:
        r = _Reader(bytes.fromhex(raw_hex))
        class_type = r.int32()  # 1 = Item, 0 = Block
        item_id = r.int32()
        stack_size = r.int32()
    except (ValueError, EOFError):
        return None

    attrs: Dict[str, Any] = {}
    try:
        attrs = _read_tree(r)
    except EOFError:
        pass

    return {
        "classType": "Item" if class_type == 1 else "Block",
        "itemId": item_id,
        "stackSize": max(1, stack_size),
        "attributes": attrs,
    }


def stack_from_item_fields(raw_item: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Fallback for events exported without ``Item.RawHex`` (the export mod's
    ``IncludeRawItemHex: false``): rebuild the stack header from the plain
    ``ClassId``/``Id``/``StackSize`` fields. Attributes come from the shallow
    ``Item.Attributes`` (flat scalars only), so nested-data splits such as
    chiseled designs and liquid contents are unavailable for these events."""
    if not isinstance(raw_item, dict):
        return None
    class_id, item_id, stack_size = (raw_item.get(k) for k in ("ClassId", "Id", "StackSize"))
    if not all(isinstance(v, int) and not isinstance(v, bool) for v in (class_id, item_id, stack_size)):
        return None
    attrs = raw_item.get("Attributes")
    return {
        "classType": "Item" if class_id == 1 else "Block",
        "itemId": item_id,
        "stackSize": max(1, stack_size),
        "attributes": dict(attrs) if isinstance(attrs, dict) else {},
    }


# --------------------------------------------------------------------------- #
# Item map / naming
# --------------------------------------------------------------------------- #
def load_item_map(path: Path) -> Dict[str, Dict[str, str]]:
    if not path.exists():
        print(f"[warn] item map not found at {path} — falling back to raw item ids")
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    # Normalise keys to str.
    return {str(k): v for k, v in data.items()}


def load_registry(path: Path) -> Dict[str, Dict[str, str]]:
    """Load the game registry keyed by class type.

    Returns ``{"Item": {"<id>": code}, "Block": {...}, "ItemNames": {"<id>":
    name}, "BlockNames": {...}}`` with string keys so lookups match the decoded
    ``classType`` ("Item"/"Block"). Item and block ids share the same numeric
    space, so they must be kept in separate maps and disambiguated by class type.

    The ``*Names`` maps carry the game's proper localized display names (e.g.
    "Sturdy leather"); the code maps are the fallback used to derive a category
    and a humanized name when no proper name exists.
    """
    if not path.exists():
        print(f"[warn] registry not found at {path} — item names will fall back to ids")
        return registry_from_dict({})
    return registry_from_dict(json.loads(path.read_text(encoding="utf-8")))


def registry_from_dict(data: Dict[str, Any]) -> Dict[str, Dict[str, str]]:
    """Shape a raw exported registry dict (``Items``/``Blocks``/``*Names``/
    ``*StackSizes``) into the class-keyed maps the decoder looks ids up in. An
    empty ``data`` yields empty maps (the id-fallback path). Shared by the file
    loader and the server-side rebuild, which fetches the registry from R2."""
    return {
        "Item": {str(k): v for k, v in (data.get("Items") or {}).items()},
        "Block": {str(k): v for k, v in (data.get("Blocks") or {}).items()},
        "ItemNames": {str(k): v for k, v in (data.get("ItemNames") or {}).items()},
        "BlockNames": {str(k): v for k, v in (data.get("BlockNames") or {}).items()},
        # Real in-game maximum stack size per id (from Packet_Item/BlockType.MaxStackSize,
        # sniffed off the join handshake). Absent ids simply have no known stack size.
        "ItemStack": {str(k): v for k, v in (data.get("ItemStackSizes") or {}).items()},
        "BlockStack": {str(k): v for k, v in (data.get("BlockStackSizes") or {}).items()},
    }


def _category_from_code(code: str) -> str:
    # e.g. "game:ingot-copper" -> "ingot"; "game:drygrass" -> "drygrass".
    tail = code.split(":", 1)[-1]
    return tail.split("-", 1)[0] or "misc"


def humanize_code(code: str) -> str:
    """Turn a bare item code into a readable display name.

    e.g. "game:ingot-copper" -> "Ingot copper"; "blade-falx-iron" ->
    "Blade falx iron". Not the exact in-game lang string (which we don't have),
    but far more useful than a numeric id.
    """
    tail = code.split(":", 1)[-1]
    words = tail.replace("_", "-").split("-")
    words = [w for w in words if w]
    if not words:
        return code
    text = " ".join(words)
    return text[:1].upper() + text[1:]


# Vintage Story registers Items and Blocks in two *separate* id spaces that both
# start near 0, so the same numeric id routinely names a Block and an Item at
# once (e.g. Block 1600 "Clay oven" vs Item 1600 "…malachite crystalized ore").
# The whole explorer keys everything by a single numeric `itemId`, so we lift
# Block ids into a high, dedicated range to keep them globally unique. Without
# this, one form silently overwrites the other in the item catalog (so it
# vanishes from the Items page) and their two unrelated listings get merged into
# one item's price stats. Must stay above every real id (< ~15k) and below the
# synthetic variant range (`VARIANT_ID_BASE` = 90M) so the three id ranges never
# overlap: real Items 0…~15k, Blocks 20M…~20.015M, variant groups 90M…99M.
BLOCK_ID_OFFSET = 20_000_000


def namespace_item_id(item_id: int, class_type: str) -> int:
    """Globally-unique itemId: Block ids are offset into a dedicated range so
    they never collide with the Item id space (see `BLOCK_ID_OFFSET`)."""
    return item_id + BLOCK_ID_OFFSET if class_type == "Block" else item_id


def resolve_item(
    stack: Dict[str, Any],
    raw_item: Dict[str, Any],
    item_map: Dict[str, Dict[str, str]],
    registry: Dict[str, Dict[str, str]],
) -> Dict[str, Any]:
    item_id = stack["itemId"]
    class_type = stack["classType"]
    key = str(item_id)
    mapped = item_map.get(key, {})
    # Each auction event now ships the item's human-readable display name and
    # code (Item.Name / Item.Code), so prefer those. Fall back to an explicit
    # item map entry, then the game registry code for this id within its class
    # type (Item vs Block), and finally a humanised code / raw id.
    event_name = (raw_item.get("Name") or "").strip() or None
    event_code = (raw_item.get("Code") or "").strip() or None
    code = event_code or mapped.get("code") or registry.get(class_type, {}).get(key)
    # The registry's proper localized display name (e.g. "Sturdy leather"),
    # preferred over a name humanized from the raw code ("Leather sturdy plain").
    registry_name = registry.get(f"{class_type}Names", {}).get(key)
    name = (
        event_name
        or mapped.get("name")
        or registry_name
        or (humanize_code(code) if code else f"#{item_id}")
    )
    category = mapped.get("category") or (_category_from_code(code) if code else "unknown")
    # Real in-game max stack size for this id (from the game registry). Keyed by the
    # original decoded id/class — before any clutter/tapestry variant remap — since the
    # underlying block/item is what actually defines the stack size.
    max_stack = registry.get(f"{class_type}Stack", {}).get(key)
    return {
        "itemId": namespace_item_id(item_id, class_type),
        "name": name,
        "code": code,
        "category": category,
        "classType": class_type,
        "maxStackSize": max_stack,
    }


# --------------------------------------------------------------------------- #
# Curated catalogue augmentation (rarity + trader items never auctioned)
# --------------------------------------------------------------------------- #
def known_codes_from_datasets(datasets: Iterable[Dict[str, Any]]) -> Set[str]:
    """Bare item codes drawn from curated datasets (item-sources / trader-wares),
    each keying its ``items`` map by bare code. Shared by the local-file loader and
    the server-side rebuild (which reads the same datasets from R2)."""
    codes: Set[str] = set()
    for data in datasets:
        codes.update((data.get("items") or {}).keys())
    return codes


def load_known_item_codes(
    item_sources_path: Path = DEFAULT_ITEM_SOURCES,
    trader_wares_path: Path = DEFAULT_TRADER_WARES,
) -> Set[str]:
    """Bare item codes that should always appear in the catalogue: everything with a
    loot rarity (item-sources) or sold by a trader (trader-wares). Both datasets key
    their ``items`` map by bare code."""
    datasets: List[Dict[str, Any]] = []
    for path in (item_sources_path, trader_wares_path):
        if not path.exists():
            print(f"[warn] known-item dataset not found at {path} — skipping")
            continue
        datasets.append(json.loads(path.read_text(encoding="utf-8")))
    return known_codes_from_datasets(datasets)


def _build_code_index(registry: Dict[str, Dict[str, str]]) -> Dict[str, Tuple[int, str]]:
    """Reverse registry: bare code -> (raw_id, classType). Items win over Blocks on a
    code collision (loot/trader items are overwhelmingly Items)."""
    index: Dict[str, Tuple[int, str]] = {}
    for class_type in ("Block", "Item"):  # Item last so it overrides on collision
        for id_str, code in (registry.get(class_type) or {}).items():
            bare = code.split(":", 1)[-1]
            try:
                index[bare] = (int(id_str), class_type)
            except (TypeError, ValueError):
                continue
    return index


def augment_catalog_with_known_items(
    items_catalog: Dict[str, Dict[str, Any]],
    registry: Dict[str, Dict[str, str]],
    known_codes: Set[str],
) -> None:
    """Add catalogue entries for curated codes not already auctioned, so the Item
    Search page lists every rarity/trader item. Mutates ``items_catalog`` in place."""
    index = _build_code_index(registry)
    added = skipped_missing = 0
    for bare in sorted(known_codes):
        # clutter/tapestry trader keys use synthetic ids, not real registry ids — defer.
        if ":" in bare:
            continue
        entry = index.get(bare)
        if entry is None:
            skipped_missing += 1
            continue
        raw_id, class_type = entry
        iid = namespace_item_id(raw_id, class_type)
        key = str(iid)
        if key in items_catalog:
            continue  # already present from an auction
        code = registry.get(class_type, {}).get(str(raw_id))
        name = registry.get(f"{class_type}Names", {}).get(str(raw_id)) or (
            humanize_code(code) if code else bare
        )
        items_catalog[key] = {
            "name": name,
            "category": _category_from_code(code) if code else "unknown",
            "code": code,
            "classType": class_type,
            "maxStackSize": registry.get(f"{class_type}Stack", {}).get(str(raw_id)),
        }
        added += 1
    print(
        f"  catalogue augmented: +{added:,} curated items "
        f"({skipped_missing:,} codes not in registry)"
    )


# --------------------------------------------------------------------------- #
# Type-variant splitting (clutter, tapestry, crate)
# --------------------------------------------------------------------------- #
# Some in-game objects are a single block id whose actual object lives in the
# stack's `type` attribute:
#   * "clutter"  — e.g. "toy7", "pile-cloth2", "chains/chain-ceiling-hook".
#   * "tapestry" — e.g. "ambush1", "rotbeast11", "schematic-c-bloody2" (big
#                  tapestries are split into numbered pieces of one artwork).
#   * "crate"    — one block id for every wood species, the real material in
#                  `type`, e.g. "wood-ebony", "wood-aged", "wood-purpleheart".
#                  (The `lidState` attribute — open/closed — is ignored: it's a
#                  per-listing state, not a distinct item.)
# The market treats each as one item ("Clutter" / "Tapestry" / "Crate"), hiding
# that they're really dozens of distinct objects. We split them into grouped
# items keyed by the variant's base name (the `type` with any trailing number
# stripped, e.g. "toy7" -> "toy", "ambush3" -> "ambush", "rotbeast11" ->
# "rotbeast", "wood-ebony" -> "wood-ebony"), so every piece of the same object
# aggregates under one item (a single median price) while each listing still
# carries its exact variant ("toy7", "ambush3", "wood-ebony").
#
# A grouped item needs a stable, collision-free numeric id (the whole explorer is
# keyed by numeric itemId). Real item/block ids are small (< ~15k), so we map each
# group into a high range via a stable hash, probing on the rare clash. Groups are
# namespaced by category so a clutter and a tapestry base of the same spelling can
# never merge into one item.
SPLIT_TYPE_CATEGORIES = {"clutter", "tapestry", "crate"}

# Categories whose split items keep the base item name in their display (so a
# crate stays recognisably a "Crate (Ebony)" rather than collapsing to the bare
# material "Wood ebony"). Clutter/tapestry types ARE the object, so they don't.
NAMED_TYPE_CATEGORIES = {"crate"}
VARIANT_ID_BASE = 90_000_000
_variant_synth_ids: Dict[str, int] = {}
_variant_used_ids: set = set()


def _variant_base(variant: str) -> str:
    """Group key for a type variant: the `type` string with any trailing number
    stripped (e.g. "toy7" -> "toy", "rotbeast11" -> "rotbeast",
    "fence/iron/empty1" -> "fence/iron/empty"). Falls back to the raw variant if
    stripping empties it."""
    base = re.sub(r"\d+$", "", variant).rstrip("-_/")
    return base or variant


def _humanize_variant(base: str) -> str:
    """Readable display name for a variant group (e.g. "pile-cloth" ->
    "Pile cloth", "chains/chain-ceiling-hook" -> "Chains chain ceiling hook")."""
    words = [w for w in re.split(r"[\-_/]+", base) if w]
    text = " ".join(words) if words else base
    return text[:1].upper() + text[1:]


def _variant_synth_id(key: str) -> int:
    """Stable synthetic numeric id for a variant group, well outside the real id
    range and de-duplicated so two groups never share an id. `key` is namespaced
    by category (e.g. "tapestry:ambush")."""
    sid = _variant_synth_ids.get(key)
    if sid is not None:
        return sid
    sid = VARIANT_ID_BASE + (zlib.crc32(key.encode("utf-8")) % 9_000_000)
    while sid in _variant_used_ids:
        sid += 1
    _variant_synth_ids[key] = sid
    _variant_used_ids.add(sid)
    return sid


def type_variant(item: Dict[str, Any], attrs: Optional[Dict[str, Any]]) -> Optional[Tuple[int, str, str]]:
    """If this item is a clutter/tapestry/crate block whose real object lives in
    `attrs.type`, return ``(synthetic_item_id, group_display_name,
    variant_label)``; else ``None``.

    Generic fallbacks that already resolve to their own id (e.g. clutter
    "art/bottle", "skull/humanoid" with no `type` attribute) are left untouched.
    For crates (and other NAMED_TYPE_CATEGORIES) the base item name is kept, so a
    "wood-ebony" crate becomes "Crate (Ebony)" instead of the bare "Wood ebony".
    """
    category = item.get("category")
    if category not in SPLIT_TYPE_CATEGORIES or not attrs:
        return None
    variant = attrs.get("type")
    if not isinstance(variant, str) or not variant.strip():
        return None
    variant = variant.strip()
    base = _variant_base(variant)
    if category in NAMED_TYPE_CATEGORIES:
        # Material types are commonly "wood-<species>"; drop the generic "wood-"
        # prefix for the label, keeping the base item name as the anchor.
        label_src = re.sub(r"^wood-", "", base) or base
        name = f"{item.get('name') or category.title()} ({_humanize_variant(label_src)})"
    else:
        name = _humanize_variant(base)
    return _variant_synth_id(f"{category}:{base}"), name, variant


# --------------------------------------------------------------------------- #
# Chiseled / microblock splitting
# --------------------------------------------------------------------------- #
# Chiseled and microblocks are all one block id (chiseledblock=648, microblock=650,
# plus -snow variants) but each carries a player-built voxel design in its
# attributes (`cuboids` = packed geometry, `materials` = block ids that skin it,
# `blockName` = an optional custom name). Collapsing every design into one market
# item is useless because their prices vary enormously by design. We split them:
#   * named designs  -> grouped by `blockName` (all "l-dungeon" aggregate together)
#   * unnamed designs -> grouped by a stable (materials, cuboids) signature so
#                        identical builds aggregate but different builds stay apart.
CHISEL_CATEGORIES = {"chiseledblock", "microblock"}


def _bare(code: Optional[str]) -> Optional[str]:
    """Strip an asset-domain prefix ("game:chiseledblock" -> "chiseledblock")."""
    if not code:
        return None
    return code.split(":", 1)[-1]


def decode_chisel(
    attrs: Optional[Dict[str, Any]],
    registry: Dict[str, Dict[str, str]],
) -> Optional[Dict[str, Any]]:
    """Decode a chiseled/microblock's render payload from its stack attributes, or
    ``None`` if the geometry is missing. `materials` block ids are resolved to
    codes via the game registry so the frontend can colour each voxel."""
    if not attrs:
        return None
    cuboids = attrs.get("cuboids")
    if not isinstance(cuboids, list) or not cuboids:
        return None
    materials = attrs.get("materials")
    mat_ids = [int(m) for m in materials] if isinstance(materials, list) else []
    block_reg = registry.get("Block", {})
    mat_codes = [_bare(block_reg.get(str(mid))) or f"#{mid}" for mid in mat_ids]

    boxes: List[Dict[str, int]] = []
    for raw in cuboids:
        v = int(raw) & 0xFFFFFFFF
        boxes.append(
            {
                "x0": v & 0xF,
                "y0": (v >> 4) & 0xF,
                "z0": (v >> 8) & 0xF,
                "x1": ((v >> 12) & 0xF) + 1,
                "y1": ((v >> 16) & 0xF) + 1,
                "z1": ((v >> 20) & 0xF) + 1,
                "mat": (v >> 24) & 0xFF,
            }
        )

    block_name = attrs.get("blockName")
    block_name = block_name.strip() if isinstance(block_name, str) and block_name.strip() else None
    rotation = attrs.get("rotation")
    rotation_y = ((int(rotation) >> 10) - 360) % 360 if isinstance(rotation, int) else 0

    return {
        "blockName": block_name,
        "rotationY": rotation_y,
        "materials": mat_codes,
        "boxes": boxes,
    }


def _chisel_signature(chisel: Dict[str, Any]) -> str:
    """Stable short id for a chisel design (materials + geometry), used to group
    identical unnamed builds and to label them on the item page."""
    payload = "|".join(chisel["materials"]) + "#" + ",".join(
        f"{b['x0']}{b['y0']}{b['z0']}{b['x1']}{b['y1']}{b['z1']}.{b['mat']}"
        for b in chisel["boxes"]
    )
    return f"{zlib.crc32(payload.encode('utf-8')) & 0xFFFFFFFF:08x}"


# Reverse registry index (bare block code -> display name), cached per registry
# object so a chisel material can be named without rescanning the whole registry.
_block_name_by_code_cache: Dict[int, Dict[str, str]] = {}


def _material_label(code: str, registry: Dict[str, Dict[str, str]]) -> str:
    """Readable name for a chisel material block code (e.g. "rock-travertine" ->
    "Travertine"). Prefers the game registry's display name, dropping a trailing
    "rock"/"block" noise word; falls back to humanizing the code."""
    cache = _block_name_by_code_cache.get(id(registry))
    if cache is None:
        cache = {}
        block_reg = registry.get("Block", {})
        names = registry.get("BlockNames", {})
        for id_str, c in block_reg.items():
            bare = _bare(c)
            if bare and bare not in cache and names.get(id_str):
                cache[bare] = names[id_str]
        _block_name_by_code_cache[id(registry)] = cache
    name = cache.get(code)
    if name:
        cleaned = re.sub(r"\s+(rock|block)$", "", name.strip(), flags=re.IGNORECASE)
        return cleaned or name.strip()
    return humanize_code(code)


def chisel_variant(
    item: Dict[str, Any],
    attrs: Optional[Dict[str, Any]],
    registry: Dict[str, Dict[str, str]],
) -> Optional[Tuple[int, str, Dict[str, Any]]]:
    """If this item is a chiseled/microblock, return ``(synthetic_item_id,
    group_display_name, chisel_payload)``; else ``None``. Named designs keep their
    custom name; unnamed single-material designs group by their material (e.g.
    "Chiseled Travertine"); other unnamed designs group by a (materials, cuboids)
    signature."""
    if item.get("category") not in CHISEL_CATEGORIES:
        return None
    chisel = decode_chisel(attrs, registry)
    if chisel is None:
        return None

    base_kind = item.get("category")  # "chiseledblock" | "microblock"
    name_line = None
    if chisel["blockName"]:
        name_line = chisel["blockName"].splitlines()[0].strip() or None

    # Only the special creative "l-dungeon" block is collapsed by name (per user
    # request). Every other design groups by its exact geometry so distinct builds
    # stay separate; identical builds still aggregate. Named designs keep their
    # name as the display label but are NOT merged just for sharing a name.
    label = "Microblock" if base_kind == "microblock" else "Chiseled"
    unique_mats = list(dict.fromkeys(chisel["materials"]))
    if name_line and name_line.lower() == "l-dungeon":
        key = f"{base_kind}:name:l-dungeon"
        name = name_line
        # if in the list of unique materials there is an entry like "creativeglow-{number}", we might want to handle it specially
    elif any(re.match(r"creativeglow-\d+", mat) for mat in unique_mats) and any(re.match(r"pumpkin-fruit-\d+", mat) for mat in unique_mats) and len(unique_mats) == 2:
        key = f"{base_kind}:creativeglow"
        name = "Creative Glow"
    elif name_line:
        sig = _chisel_signature(chisel)
        key = f"{base_kind}:sig:{sig}"
        name = name_line
    elif len(unique_mats) == 1:
        # Unnamed design made of a single material: name it after that material
        # (e.g. "Chiseled Travertine") and group every such block of the same
        # material together, so simple chisels aggregate into one comparable item.
        mat = unique_mats[0]
        key = f"{base_kind}:mat:{mat}"
        name = f"{label} {_material_label(mat, registry)}"
    else:
        sig = _chisel_signature(chisel)
        key = f"{base_kind}:sig:{sig}"
        name = f"{label} design #{sig[:6]}"
    return _variant_synth_id(key), name, chisel


# --------------------------------------------------------------------------- #
# Liquid / container splitting
# --------------------------------------------------------------------------- #
# In Vintage Story a liquid (honey, alcohol, oil, water, ...) is never its own
# market item on the Auction House — it is sold *inside* a container: a wooden
# bucket, a fired bowl, a jug, etc. The container's stack carries the liquid in
# its `contents` attribute (a nested ItemStack whose code always contains
# "portion", e.g. "game:honeyportion"). A liquid can also be listed on its own
# (an in-game quirk where a raw portion stack is auctioned with no container).
#
# Collapsing every "bucket of honey" / "bowl of honey" / bare honey portion into
# their container item is useless: you can't see what honey itself is worth. We
# split the liquid out and aggregate every listing of the same liquid under one
# synthetic item (keyed by the liquid code) regardless of its container, and
# price it per litre.
#
# Every sellable liquid in the base game defines `itemsPerLitre: 100`, so a
# liquid stack's item count converts to litres by dividing by 100 (a full 10 L
# bucket = 1000 items, a 1 L bowl = 100 items). Litres is the natural market
# unit, so a liquid listing's quantity is its litres and its price-per-unit is
# gears per litre.
ITEMS_PER_LITRE = 100


def _container_kind(code: Optional[str]) -> str:
    """Human label for the vessel a liquid was sold in, from the container's
    bare code (e.g. "woodbucket" -> "bucket", "bowl-blue-fired" -> "bowl")."""
    bare = _bare(code) or ""
    if "bucket" in bare:
        return "bucket"
    if bare.startswith("bowl"):
        return "bowl"
    if bare.startswith("jug"):
        return "jug"
    if bare.startswith("crock"):
        return "crock"
    if bare.startswith("pot") or "cookingpot" in bare:
        return "pot"
    return "container"


def _humanize_liquid(code: Optional[str]) -> str:
    """Readable name for a liquid from its code, dropping the "portion" marker
    and moving any variant ahead of the base (e.g. "game:honeyportion" ->
    "Honey"; "spiritportion-pear" -> "Pear spirit"; "oilportion-olive" ->
    "Olive oil"; "saltwaterportion" -> "Saltwater")."""
    bare = _bare(code) or ""
    left, _, right = bare.partition("portion")
    base_words = [w for w in re.split(r"[\-_]+", left) if w]
    variant_words = [w for w in re.split(r"[\-_]+", right) if w]
    words = variant_words + base_words  # "pear" + "spirit" -> "Pear spirit"
    text = " ".join(words) if words else bare
    return text[:1].upper() + text[1:]


def _first_content_stack(contents: Any) -> Optional[Dict[str, Any]]:
    """The single content ItemStack inside a container's decoded `contents`
    tree (slots keyed "0", "1", ...), or None when empty/undecodable."""
    if not isinstance(contents, dict):
        return None
    for key in sorted(contents.keys()):
        value = contents[key]
        if isinstance(value, dict) and "itemId" in value:
            return value
    return None


def liquid_variant(
    item: Dict[str, Any],
    attrs: Optional[Dict[str, Any]],
    stack: Dict[str, Any],
    registry: Dict[str, Dict[str, str]],
) -> Optional[Tuple[int, str, Dict[str, Any]]]:
    """Split a liquid out from the container it was sold in. Returns
    ``(synthetic_item_id, liquid_display_name, liquid_payload)`` where the
    payload carries the liquid code, its container, litres and raw item count;
    else ``None`` for non-liquid listings.

    Two shapes are handled: a liquid stored in a bucket/bowl/jug/crock (the
    liquid lives in ``attrs.contents``) and a bare liquid portion listed on its
    own (the item itself is the liquid). Both aggregate under one synthetic item
    per liquid code so a liquid's price is visible independent of its vessel.
    """
    self_code = item.get("code")
    # (a) A raw liquid portion auctioned directly (no container): the whole
    # top-level stack is the liquid, its stackSize the item count.
    if self_code and "portion" in (_bare(self_code) or ""):
        liquid_code = self_code
        container_kind = "none"
        container_code = None
        items = stack["stackSize"]
    else:
        # (b) A liquid inside a container: the nested `contents` stack is the
        # liquid; the container's own stackSize is how many such containers.
        content = _first_content_stack((attrs or {}).get("contents"))
        if content is None:
            return None
        liquid_code = registry.get(content["classType"], {}).get(str(content["itemId"]))
        if not liquid_code or "portion" not in (_bare(liquid_code) or ""):
            return None
        container_kind = _container_kind(self_code)
        container_code = self_code
        items = content["stackSize"] * max(1, stack["stackSize"])

    litres = round(items / ITEMS_PER_LITRE, 3)
    name = _humanize_liquid(liquid_code)
    sid = _variant_synth_id(f"liquid:{_bare(liquid_code)}")
    payload = {
        "liquidCode": liquid_code,
        "container": container_kind,
        "containerCode": container_code,
        "items": items,
        "litres": litres,
    }
    return sid, name, payload


# --------------------------------------------------------------------------- #
# Caught-animal splitting (baskets / crates / henboxes carrying a live creature)
# --------------------------------------------------------------------------- #
# Some containers can hold a captured live animal: a stationary basket, a
# reinforced crate trap, a henbox, etc. When one is auctioned WITH an animal
# inside, the container's stack carries the caught entity in its attributes:
#   * `creaturecode`     — the entity code minus the "creature-" prefix, e.g.
#                          "pig-eurasian-baby-female" or "chicken-hen".
#   * `classname`        — usually "EntityAgent".
#   * `animalSerialized` — the full serialized entity tree (ignored here).
# The container item itself (e.g. "Crate") is useless as a market item once it
# holds an animal — the value is the animal, not the vessel. We split these out
# and aggregate every caught animal of the same SPECIES under one synthetic item
# (all pigs together, all chickens together, ...), priced per animal, while each
# listing keeps its exact breed / age / sex so the item page can filter by them.
# Empty containers (no `creaturecode`) are left untouched, so the crate/chest/
# basket pages only ever show empties.
_ANIMAL_SEXES = {"male", "female"}
_ANIMAL_AGES = {"baby", "adult", "elder", "senior"}


def parse_creature_code(code: str) -> Dict[str, Optional[str]]:
    """Break a creature code into ``species`` / ``breed`` / ``age`` / ``sex``.

    Handles the two in-game shapes: the common
    ``<species>-<breed…>-<age>-<sex>`` (e.g. "pig-eurasian-baby-female",
    "goat-angora-adult-male") and the chicken special case, where sex/age are
    encoded in words ("chicken-rooster" = adult male, "chicken-hen" = adult
    female, "chicken-baby" = chick). A leading "creature-" prefix is tolerated.
    Unknown segments accumulate into the breed.
    """
    bare = re.sub(r"^creature-", "", code.strip().lower())
    segments = [s for s in bare.split("-") if s]
    if not segments:
        return {"species": None, "breed": None, "age": None, "sex": None}
    species = segments[0]
    rest = segments[1:]
    sex: Optional[str] = None
    age: Optional[str] = None
    breed_parts: List[str] = []
    if species == "chicken":
        if "rooster" in rest:
            sex, age = "male", "adult"
        elif "hen" in rest:
            sex, age = "female", "adult"
        elif "baby" in rest or "chick" in rest:
            age = "baby"
    else:
        for seg in rest:
            if seg in _ANIMAL_SEXES:
                sex = seg
            elif seg in _ANIMAL_AGES:
                age = seg
            else:
                breed_parts.append(seg)
    breed = "-".join(breed_parts) or None
    return {"species": species, "breed": breed, "age": age, "sex": sex}


def animal_variant(
    item: Dict[str, Any], attrs: Optional[Dict[str, Any]]
) -> Optional[Tuple[int, str, Dict[str, Any]]]:
    """Split a caught live animal out of the container it was auctioned in.

    Returns ``(synthetic_item_id, species_display_name, animal_payload)`` keyed
    by the animal's species so every caught animal of that species aggregates
    under one item; else ``None`` when the listing is not a container holding a
    creature. The payload carries the creature code, its parsed species / breed /
    age / sex and the container it shipped in.
    """
    if not attrs:
        return None
    raw = attrs.get("creaturecode")
    if not isinstance(raw, str) or not raw.strip():
        return None
    parsed = parse_creature_code(raw)
    species = parsed["species"]
    if not species:
        return None
    sid = _variant_synth_id(f"animal:{species}")
    name = species[:1].upper() + species[1:]
    payload = {
        "creatureCode": raw.strip(),
        "species": species,
        "breed": parsed["breed"],
        "age": parsed["age"],
        "sex": parsed["sex"],
        "containerCode": item.get("code"),
    }
    return sid, name, payload


# --------------------------------------------------------------------------- #
# Stats helpers (pure python; no numpy dependency)
# --------------------------------------------------------------------------- #
def percentile(sorted_vals: List[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    idx = q * (len(sorted_vals) - 1)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return float(sorted_vals[lo])
    frac = idx - lo
    return float(sorted_vals[lo] * (1 - frac) + sorted_vals[hi] * frac)


def price_stats(prices: List[float]) -> Dict[str, float]:
    s = sorted(prices)
    return {
        "count": len(s),
        "min": s[0] if s else 0,
        "p10": round(percentile(s, 0.10), 2),
        "p25": round(percentile(s, 0.25), 2),
        "median": round(percentile(s, 0.50), 2),
        "p75": round(percentile(s, 0.75), 2),
        "p90": round(percentile(s, 0.90), 2),
        "max": s[-1] if s else 0,
        "mean": round(sum(s) / len(s), 2) if s else 0,
    }


def weighted_median(pairs: List[Tuple[float, float]]) -> Optional[float]:
    """Quantity-weighted median of (value, weight) pairs — the value at which the
    cumulative weight crosses half the total weight. Used for the "quantity-
    weighted" fair price: each sold listing's per-unit price counts in proportion
    to the quantity it moved, so a single bulk trade outweighs many one-off sales
    while staying robust to outlier prices (unlike a volume-weighted average).
    Returns None when no positive-weight sample exists.
    """
    valid = [(v, w) for v, w in pairs if w > 0]
    if not valid:
        return None
    valid.sort(key=lambda p: p[0])
    total = sum(w for _, w in valid)
    half = total / 2
    cum = 0.0
    for i, (v, w) in enumerate(valid):
        cum += w
        if cum >= half:
            if cum == half and i + 1 < len(valid):
                return (v + valid[i + 1][0]) / 2
            return v
    return valid[-1][0]


def _has_written_text(rec: Dict[str, Any]) -> bool:
    """Whether a listing carries written content — a parchment/book someone wrote
    a story, note, or advert on (stored in the stack's `text`/`title` attrs).
    Such items are priced for their content, not as the raw commodity, so they're
    excluded from fair-price aggregation while still shown in the listing tables.
    """
    attrs = rec.get("attrs") or {}
    text = attrs.get("text")
    title = attrs.get("title")
    return bool(
        (isinstance(text, str) and text.strip())
        or (isinstance(title, str) and title.strip())
    )


def _sale_time_key(r: Dict[str, Any]) -> str:
    """Best wall-clock timestamp for ordering a sale by recency. ISO-8601
    strings compare correctly lexicographically, so no parsing needed."""
    return r.get("lastObservedUtc") or r.get("observedUtc") or ""


def price_trend(sold_recs: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Flag whether an item's per-unit price is trending up, down, or holding
    steady by comparing the most-recent sales against older ones.

    Uses real-world observation time (not in-game hours) so it reacts to live
    market shifts — e.g. a game update that makes an item rarer and pushes its
    price up. Returns ``None`` when there aren't enough dated sales on both
    sides to make a non-noisy call.
    """
    dated = [r for r in sold_recs if _sale_time_key(r)]
    # Need a reasonable sample so the indicator doesn't flip-flop on 1-2 sales.
    if len(dated) < 8:
        return None
    dated.sort(key=_sale_time_key)
    # Recent window = most-recent third of sales (min 3); older = the rest.
    recent_n = max(3, len(dated) // 3)
    recent = dated[-recent_n:]
    older = dated[:-recent_n]
    if len(older) < 3:
        return None
    recent_med = percentile(sorted(r["pricePerUnit"] for r in recent), 0.50)
    older_med = percentile(sorted(r["pricePerUnit"] for r in older), 0.50)
    if older_med <= 0:
        return None
    change = (recent_med - older_med) / older_med
    # ±8% dead-band so small wobbles read as "steady".
    if change > 0.08:
        direction = "up"
    elif change < -0.08:
        direction = "down"
    else:
        direction = "flat"
    return {
        "direction": direction,
        "changePct": round(change * 100, 1),
        "recentMedian": round(recent_med, 3),
        "olderMedian": round(older_med, 3),
        "recentCount": len(recent),
        "olderCount": len(older),
    }


# --------------------------------------------------------------------------- #
# Deduplication
# --------------------------------------------------------------------------- #
def dedup_latest(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Collapse to one row per AuctionId, keeping the most-recently-observed one.
    Terminal states win ties over Active."""
    best: Dict[int, Dict[str, Any]] = {}
    for row in rows:
        aid = row.get("AuctionId")
        if aid is None:
            continue
        prev = best.get(aid)
        if prev is None:
            best[aid] = row
            continue
        cur_key = (
            row.get("lastObservedUtc") or "",
            1 if row.get("State") in TERMINAL_STATES else 0,
        )
        prev_key = (
            prev.get("lastObservedUtc") or "",
            1 if prev.get("State") in TERMINAL_STATES else 0,
        )
        if cur_key > prev_key:
            best[aid] = row
    return list(best.values())


# --------------------------------------------------------------------------- #
# Point-in-time market reference price
# --------------------------------------------------------------------------- #
# To judge whether a listing was priced above or below the prevailing market
# (for the player-profile pricing history / fairness charts) we need a
# *point-in-time* reference: the median per-unit price the same item was selling
# for around the moment this listing was posted. It must be time-consistent
# (independent of whatever window a viewer later selects) so it's computed once
# here and stored per listing.
#
# Rules:
#  - Reference is drawn from SOLD, non-spam, non-written-text listings of the
#    same item (mirrors the fair-price exclusions elsewhere).
#  - It EXCLUDES the listing's own seller, so a seller who dominates an item's
#    supply is compared against the rest of the market, not against themselves.
#  - Trailing/leading in-game window around the posting time; falls back to the
#    item-wide sold median (still excluding the own seller) when the local window
#    is too sparse. Null when the market never priced the item from anyone else.

# Half-width of the in-game window (hours) around a listing's posting time from
# which comparable sold prices are drawn. 1440h = ±2 in-game months (720h/month).
REF_WINDOW_HOURS = 1440
# Minimum comparable sold listings required inside the local window before we
# trust it; below this we fall back to the item-wide sold median.
REF_MIN_SAMPLE = 5


def _median(sorted_vals: List[float]) -> Optional[float]:
    n = len(sorted_vals)
    if n == 0:
        return None
    mid = n // 2
    if n % 2:
        return float(sorted_vals[mid])
    return (sorted_vals[mid - 1] + sorted_vals[mid]) / 2


def compute_reference_prices(records: List[Dict[str, Any]]) -> None:
    """Attach `refPricePerUnit`, `refSampleSize` and `pricePremiumPct` to every
    record (mutates in place). See the section header for the methodology.

    Run AFTER `flag_spam` so spam listings are excluded from the reference pool.
    """
    # Build the comparable-sold pool per item, sorted by posting time so a
    # window slice is a contiguous range we can locate with bisect.
    by_item: Dict[int, List[Tuple[float, float, Optional[str]]]] = defaultdict(list)
    for rec in records:
        if (
            not rec["sold"]
            or rec["spam"]
            or rec["externalTrade"]
            or _has_written_text(rec)
            or rec.get("postedTotalHours") is None
        ):
            continue
        ppu = rec["pricePerUnit"]
        if ppu is None or ppu <= 0:
            continue
        by_item[rec["itemId"]].append((rec["postedTotalHours"], ppu, rec["sellerUid"]))

    for arr in by_item.values():
        arr.sort(key=lambda t: t[0])
    # Parallel arrays of just the posting times for bisect lookups.
    times_by_item = {iid: [t for t, _, _ in arr] for iid, arr in by_item.items()}

    for rec in records:
        rec["refPricePerUnit"] = None
        rec["refSampleSize"] = 0
        rec["pricePremiumPct"] = None

        posted = rec.get("postedTotalHours")
        ppu = rec["pricePerUnit"]
        if posted is None or ppu is None or ppu <= 0:
            continue
        pool = by_item.get(rec["itemId"])
        if not pool:
            continue
        own = rec["sellerUid"]

        times = times_by_item[rec["itemId"]]
        lo = bisect.bisect_left(times, posted - REF_WINDOW_HOURS)
        hi = bisect.bisect_right(times, posted + REF_WINDOW_HOURS)
        local = [p for _, p, uid in pool[lo:hi] if uid != own]

        if len(local) >= REF_MIN_SAMPLE:
            sample = local
        else:
            # Fall back to the whole item's sold history (still excluding the
            # own seller) so sparsely-traded items still get a reference.
            sample = [p for _, p, uid in pool if uid != own]
        if not sample:
            continue

        ref = _median(sorted(sample))
        if ref is None or ref <= 0:
            continue
        rec["refPricePerUnit"] = round(ref, 3)
        rec["refSampleSize"] = len(sample)
        rec["pricePremiumPct"] = round((ppu - ref) / ref * 100, 1)


# --------------------------------------------------------------------------- #
# Spam / outlier heuristic
# --------------------------------------------------------------------------- #
def flag_spam(records: List[Dict[str, Any]]) -> None:
    """Mark listings from sellers that post large volumes at flat, never-selling
    prices (test spam). Mutates each record's `spam` flag."""
    by_seller: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for rec in records:
        if rec.get("sellerUid"):
            by_seller[rec["sellerUid"]].append(rec)

    spammy_sellers = set()
    for uid, recs in by_seller.items():
        if len(recs) < 25:
            continue
        sold = sum(1 for r in recs if r["sold"])
        sell_through = sold / len(recs)
        price_counts = Counter(r["price"] for r in recs)
        top_share = price_counts.most_common(1)[0][1] / len(recs)
        # High volume, almost never sells, dominated by one flat price.
        if sell_through < 0.05 and top_share > 0.5:
            spammy_sellers.add(uid)

    for rec in records:
        rec["spam"] = rec.get("sellerUid") in spammy_sellers


def flag_external_trades(records: List[Dict[str, Any]]) -> None:
    """Mark listings as external/barter trades so they are kept out of every price
    statistic. A record qualifies only when it SOLD (not cancelled) at the token
    `EXTERNAL_TRADE_PRICE` and concluded within `EXTERNAL_TRADE_MAX_HOURS` in-game
    hours — the near-instant sell that a pre-arranged off-platform swap produces.
    Mutates each record's `externalTrade` flag."""
    for rec in records:
        tts = rec.get("timeToSellHours")
        rec["externalTrade"] = bool(
            rec["sold"]
            and not rec["cancelled"]
            and rec["price"] == EXTERNAL_TRADE_PRICE
            and tts is not None
            and tts < EXTERNAL_TRADE_MAX_HOURS
        )


# --------------------------------------------------------------------------- #
# Main transform
# --------------------------------------------------------------------------- #
def build_records(
    rows: List[Dict[str, Any]],
    item_map: Dict[str, Dict[str, str]],
    registry: Dict[str, Dict[str, str]],
    known_codes: Optional[Set[str]] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    records: List[Dict[str, Any]] = []
    items_catalog: Dict[str, Dict[str, Any]] = {}
    skipped_unpriced = 0

    for row in rows:
        # Exported with IncludePrices=false: a priced record is the unit of every
        # statistic (and `price` is non-nullable for consumers), so skip it rather
        # than count it as a 0-gear sale.
        if row.get("Price") is None:
            skipped_unpriced += 1
            continue
        raw_item = row.get("Item") or {}
        stack = decode_itemstack(raw_item.get("RawHex")) or stack_from_item_fields(raw_item)
        if stack is None:
            continue
        item = resolve_item(stack, raw_item, item_map, registry)
        attrs = stack["attributes"] or None

        # Clutter, tapestry and crate are one block id hiding many distinct
        # objects (the real one is in `attrs.type`: an object for clutter/
        # tapestry, a wood species for a crate). Split them into per-object
        # groups so each aggregates separately, while the listing keeps its exact
        # variant label.
        variant = None
        cv = type_variant(item, attrs)
        if cv is not None:
            item["itemId"], item["name"], variant = cv
            # Crates share one block id (and so one `block-crate` icon) across
            # every wood species. Keep the real `code` ("crate") so recipe/trader/
            # category lookups still resolve, but tag the group with a per-wood
            # `iconCode` so it gets its own recoloured icon (built by
            # build_item_icons) wherever icons are shown.
            if item.get("category") == "crate":
                item["iconCode"] = f"crate-{_variant_base(variant)}"

        # Chiseled/microblocks are one block id hiding player-built voxel designs.
        # Split them per design (named designs group by name, unnamed by geometry
        # signature) and carry the decoded render payload for the 3D viewer.
        chisel = None
        ch = chisel_variant(item, attrs, registry)
        if ch is not None:
            item["itemId"], item["name"], chisel = ch

        # Liquids (honey, alcohol, oil, ...) are always sold inside a bucket/bowl/
        # jug or, rarely, on their own. Split the liquid out from its container so
        # every listing of the same liquid aggregates under one item priced per
        # litre, independent of the vessel it shipped in.
        liquid = None
        lv = liquid_variant(item, attrs, stack, registry)
        if lv is not None:
            item["itemId"], item["name"], liquid = lv
            item["category"] = "liquid"
            item["code"] = liquid["liquidCode"]

        # Baskets/crates/henboxes auctioned with a live animal inside carry the
        # caught creature in `attrs.creaturecode`. Split the animal out so every
        # caught animal of the same species aggregates under one item (priced per
        # animal), while the listing keeps its exact breed / age / sex. Empty
        # containers have no `creaturecode`, so they remain their own item.
        animal = None
        av = animal_variant(item, attrs)
        if av is not None:
            item["itemId"], item["name"], animal = av
            item["category"] = "animal"
            # Species-level creature code drives the item image (build_item_icons
            # ingests creature renders); each listing's breed gets its own image.
            item["code"] = f"creature-{animal['species']}"
            item["classType"] = "Item"
            # A caught animal is one creature per container, never a stack, so
            # force a stack size of 1 (the container's own stack size is
            # irrelevant) to keep every price figure strictly per-animal.
            item["maxStackSize"] = 1
            # The serialized entity tree is a large byte array of no use to the
            # frontend — drop it so listings.json stays compact.
            if isinstance(attrs, dict):
                attrs.pop("animalSerialized", None)

        items_catalog[str(item["itemId"])] = {
            "name": item["name"],
            "category": item["category"],
            "code": item["code"],
            "classType": item["classType"],
            "maxStackSize": item.get("maxStackSize"),
        }
        if chisel is not None:
            items_catalog[str(item["itemId"])]["chisel"] = chisel
        if liquid is not None:
            items_catalog[str(item["itemId"])]["liquid"] = True
        if animal is not None:
            items_catalog[str(item["itemId"])]["animal"] = True
        if item.get("iconCode"):
            items_catalog[str(item["itemId"])]["iconCode"] = item["iconCode"]

        price = float(row.get("Price") or 0)
        stack_size = stack["stackSize"]
        state = row.get("State")
        sold = state in SOLD_STATES
        posted = row.get("PostedTotalHours")
        retrievable = row.get("RetrievableTotalHours")
        time_to_sell = None
        if sold and posted and retrievable and retrievable > 0:
            time_to_sell = round(retrievable - posted, 2)

        # Seller cancellation: an unsold listing that became retrievable before
        # its natural expiry (posting time + chosen listing duration) was pulled
        # early rather than running its full, weeks-long term. Needs a known
        # duration to place the expiry; the tolerance ignores listings that ran
        # essentially their whole term.
        duration_hours = float(row.get("InitialDurationHours") or 0)
        cancelled = bool(
            not sold
            and posted is not None
            and retrievable is not None
            and retrievable > 0
            and duration_hours > 0
            and (retrievable - posted) < (duration_hours - CANCEL_TOLERANCE_HOURS)
        )

        src = (_to_relative(row.get("SrcX")), _to_relative(row.get("SrcZ")))
        dst = (_to_relative(row.get("DstX")), _to_relative(row.get("DstZ")))
        delivered = bool(row.get("WithDelivery"))
        trade_distance = None
        if delivered and dst[0] and dst[1]:
            trade_distance = round(math.hypot(src[0] - dst[0], src[1] - dst[1]), 1)
        # Delivery fee the buyer paid (in gears), recomputed from the trader-to-
        # trader distance via the game's log curve. The raw `DeliveryFeeGears`
        # field used a wrong linear formula and is deliberately ignored.
        delivery_fee = float(
            delivery_fee_for_distance(trade_distance) if delivered else 0
        )

        # For a liquid the market unit is litres, not the container count, so its
        # quantity (and thus price-per-unit) is expressed per litre. Everything
        # else keeps its stack size.
        qty = liquid["litres"] if liquid is not None else stack_size

        records.append(
            {
                "auctionId": row.get("AuctionId"),
                "itemId": item["itemId"],
                "name": item["name"],
                "category": item["category"],
                "classType": item["classType"],
                # Exact clutter object for this listing (e.g. "toy7"); null for
                # non-clutter items and generic clutter without a `type` attr.
                "variant": variant,
                # Decoded chiseled/microblock render payload (geometry + material
                # codes + name); null for everything else.
                "chisel": chisel,
                # Liquid split out from its container (code, vessel, litres); null
                # for non-liquid listings. `qty` is this listing's litres.
                "liquid": liquid,
                # Caught live animal split out of its container (species, breed,
                # age, sex); null for everything else.
                "animal": animal,
                "attrs": attrs,
                "price": price,
                "qty": qty,
                "pricePerUnit": round(price / qty, 3) if qty else price,
                "traderCut": row.get("TraderCut") or 0,
                # Non-refundable deposit the seller paid to list this auction,
                # set by its duration in weeks (independent of sale outcome).
                "depositFee": deposit_fee_for_hours(row.get("InitialDurationHours")),
                # How many in-game weeks the seller chose to list the auction
                # for (drives the deposit above). None when the duration is
                # unknown.
                "durationWeeks": duration_weeks_for_hours(
                    row.get("InitialDurationHours")
                ),
                "state": state,
                "sold": sold,
                # An unsold listing the seller pulled early (retrievable before
                # its natural expiry) rather than a natural expiry.
                "cancelled": cancelled,
                # Whether we ever captured a *terminal* verdict for this auction.
                # False means the listing is only known as "Active" because it
                # stopped being observed before selling/expiring — so its state is
                # a last-known guess, not a confirmed live listing.
                "verdictObserved": state in TERMINAL_STATES,
                "delivered": delivered,
                "deliveryFee": delivery_fee,
                "sellerName": row.get("SellerName"),
                "sellerUid": row.get("SellerUid"),
                "buyerName": row.get("BuyerName"),
                "buyerUid": row.get("BuyerUid"),
                "srcX": round(src[0], 1),
                "srcZ": round(src[1], 1),
                "dstX": round(dst[0], 1),
                "dstZ": round(dst[1], 1),
                "tradeDistance": trade_distance,
                "timeToSellHours": time_to_sell,
                "postedTotalHours": posted,
                "observedUtc": row.get("observedUtc"),
                "lastObservedUtc": row.get("lastObservedUtc"),
            }
        )

    if skipped_unpriced:
        print(f"[warn] skipped {skipped_unpriced:,} auction(s) without a Price (exported with IncludePrices=false)")
    flag_spam(records)
    flag_external_trades(records)
    compute_reference_prices(records)
    if known_codes is None:
        known_codes = load_known_item_codes()
    augment_catalog_with_known_items(items_catalog, registry, known_codes)
    return records, items_catalog


# In-game calendar: 24 hours per day, 30 days per month. The auction time
# series is bucketed by the month (since world start) in which each auction was
# posted, giving ~100 points across this world's history — a clean "market
# activity over time" curve. Each auction (and its eventual outcome) is
# attributed to its posting month.
GAME_HOURS_PER_DAY = 24
GAME_DAYS_PER_MONTH = 30
TIME_SERIES_BUCKET_HOURS = GAME_HOURS_PER_DAY * GAME_DAYS_PER_MONTH  # 720

# The capture begins with a one-off backlog dump of every auction currently on
# the board (posted at all sorts of past in-game times), after which only newly
# posted auctions stream in live. To mark "when recording started" on the
# in-game timeline we take the newest auction posting time seen during that
# initial dump window — i.e. the game clock at the moment capture began.
RECORDING_START_WINDOW_MINUTES = 60


def _parse_observed(ts: Optional[str]) -> Optional[datetime]:
    """Parse an ISO-8601 `observedUtc` timestamp (7-digit fractional seconds
    with a trailing ``Z``) into an aware datetime, or None when unparseable."""
    if not ts:
        return None
    s = ts.strip().replace("Z", "+00:00")
    # .NET writes 100-ns precision (7 fractional digits); trim to microseconds
    # so it round-trips through datetime.fromisoformat on all Python versions.
    m = re.match(r"^(.*\.\d{6})\d*(\+\d{2}:\d{2})$", s)
    if m:
        s = m.group(1) + m.group(2)
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def recording_start_game_hours(clean: List[Dict[str, Any]]) -> Optional[float]:
    """Estimate the in-game clock (total hours) at the moment capture began.

    The earliest `observedUtc` is when recording started; during the first
    ``RECORDING_START_WINDOW_MINUTES`` the whole existing auction board was
    dumped. The newest posting time seen in that window is the game clock then,
    which the frontend draws as a "Started recording" marker on the trend
    chart. Returns None if there aren't enough dated observations.
    """
    dated = [
        (obs, r.get("postedTotalHours") or 0)
        for r in clean
        if (obs := _parse_observed(r.get("observedUtc"))) is not None
        and (r.get("postedTotalHours") or 0) > 0
    ]
    if not dated:
        return None
    t0 = min(obs for obs, _ in dated)
    cutoff = t0.timestamp() + RECORDING_START_WINDOW_MINUTES * 60
    in_window = [ph for obs, ph in dated if obs.timestamp() <= cutoff]
    if not in_window:
        return None
    return round(max(in_window), 2)


# The gap between two Auction House scans is far larger than the spread of
# observation timestamps within a single scan, so any two observations closer
# together than this are treated as belonging to the same scan session.
SCAN_SESSION_GAP_MINUTES = 5


def _last_scan_session_start(records: List[Dict[str, Any]]) -> str:
    """Return the ``lastObservedUtc`` marking the start of the most recent scan
    session, as an ISO-8601 string suitable for lexicographic comparison.

    A scan streams the whole board over up to a minute, so its observations
    carry slightly different timestamps, while consecutive scans are ~30–60 min
    apart. Walking back from the newest observation, every timestamp within
    ``SCAN_SESSION_GAP_MINUTES`` of the previous one belongs to the same final
    session; the earliest such timestamp is its start. Returns ``""`` when there
    are no dated observations (so every non-terminal listing counts).
    """
    stamps = sorted(
        {r.get("lastObservedUtc") for r in records if r.get("lastObservedUtc")}
    )
    parsed = [(s, _parse_observed(s)) for s in stamps]
    parsed = [(s, dt) for s, dt in parsed if dt is not None]
    if not parsed:
        return ""
    start = parsed[-1][0]
    for i in range(len(parsed) - 1, 0, -1):
        gap = (parsed[i][1] - parsed[i - 1][1]).total_seconds() / 60
        if gap <= SCAN_SESSION_GAP_MINUTES:
            start = parsed[i - 1][0]
        else:
            break
    return start


def build_time_series(
    clean: List[Dict[str, Any]], records: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """Aggregate (non-spam) auctions into monthly in-game buckets keyed by
    posting time, so the frontend can chart how market activity evolved.

    Buckets are keyed by ``monthIndex = floor(postedTotalHours / 720)``.
    Every metric is attributed to the auction's posting month, except
    ``gearsTraded``, which is attributed to the month the auction was *bought*
    (its retrievable moment) so the curve reflects when money actually changed
    hands. Auctions without a known posting time are skipped.

    ``missing`` counts auctions we never captured: auction ids are assigned
    sequentially and (verified) strictly increase with posting time, so every
    gap between two consecutive captured ids is a run of auctions that were
    posted and resolved between our scans. Each gap is attributed to the month
    of the captured auction that follows it. ``records`` (all captured rows,
    including spam) is the "present" set for this — spam auctions were still
    captured, so they are not missing.
    """
    buckets: Dict[int, Dict[str, Any]] = {}
    sellers_by_bucket: Dict[int, set] = defaultdict(set)
    buyers_by_bucket: Dict[int, set] = defaultdict(set)
    items_by_bucket: Dict[int, set] = defaultdict(set)
    # The earliest in-game month a player was ever seen selling / buying, so each
    # is counted once — in the month they first appeared (keyed by posting month,
    # matching how unique sellers/buyers are attributed above).
    first_seller_month: Dict[str, int] = {}
    first_buyer_month: Dict[str, int] = {}

    # Start of the most recent Auction House scan. A scan isn't instantaneous —
    # it streams over up to a minute, so listings in the same scan get slightly
    # different `lastObservedUtc` values — while scans themselves are ~30–60 min
    # apart. A non-terminal listing last seen in this final scan is simply still
    # live, so it must NOT count as "unrecorded". Only listings that dropped off
    # the board in an earlier scan are genuinely a missed outcome.
    last_scan_start = _last_scan_session_start(records)

    def ensure_bucket(month: int) -> Dict[str, Any]:
        b = buckets.get(month)
        if b is None:
            b = buckets[month] = {
                "monthIndex": month,
                "gameHours": month * TIME_SERIES_BUCKET_HOURS,
                "posted": 0,
                "sold": 0,
                "expired": 0,
                "unitsSold": 0,
                "gearsTraded": 0.0,
                "feesPaid": 0.0,
                "depositFeesPaid": 0.0,
                "deliveryFeesPaid": 0.0,
                "deliveredCount": 0,
                "missing": 0,
                "unrecorded": 0,
                "firstTimeSellers": 0,
                "firstTimeBuyers": 0,
            }
        return b

    for r in clean:
        posted = r.get("postedTotalHours")
        if not posted or posted <= 0:
            continue
        month = int(posted // TIME_SERIES_BUCKET_HOURS)
        b = ensure_bucket(month)
        b["posted"] += 1
        b["depositFeesPaid"] += r.get("depositFee") or 0
        items_by_bucket[month].add(r["itemId"])
        su = r.get("sellerUid")
        if su:
            sellers_by_bucket[month].add(su)
            prev = first_seller_month.get(su)
            if prev is None or month < prev:
                first_seller_month[su] = month
        # Auctions we only ever saw as "Active" — capture stopped before a
        # terminal verdict, so we never learned whether they sold or expired.
        # Exclude listings seen in the final scan session: those are simply
        # still live, not a missed outcome. A missing timestamp sorts as a
        # far-future sentinel so it's treated as "still current" (never counted).
        if (
            not r.get("verdictObserved")
            and (r.get("lastObservedUtc") or "9999-12-31T23:59:59Z") < last_scan_start
        ):
            b["unrecorded"] += 1
        if r["state"] == "Expired":
            b["expired"] += 1
        if r["sold"]:
            b["sold"] += 1
            b["unitsSold"] += r["qty"]
            b["feesPaid"] += r["traderCut"] or 0
            # Gears traded belong to when the auction was bought, not posted.
            # The sale moment is the posting time plus how long it took to sell;
            # fall back to the posting bucket when we never captured a sale time.
            tts = r.get("timeToSellHours")
            sold_hours = posted + tts if tts is not None else posted
            sold_month = int(sold_hours // TIME_SERIES_BUCKET_HOURS)
            ensure_bucket(sold_month)["gearsTraded"] += r["price"]
            if r.get("buyerUid"):
                buyers_by_bucket[month].add(r["buyerUid"])
                prev = first_buyer_month.get(r["buyerUid"])
                if prev is None or month < prev:
                    first_buyer_month[r["buyerUid"]] = month
            if r["delivered"]:
                b["deliveredCount"] += 1
                b["deliveryFeesPaid"] += r.get("deliveryFee") or 0

    # Count each first-time participant once, in the month they debuted.
    for month in first_seller_month.values():
        ensure_bucket(month)["firstTimeSellers"] += 1
    for month in first_buyer_month.values():
        ensure_bucket(month)["firstTimeBuyers"] += 1

    # Missing auctions from sequential-id gaps, attributed by posting month.
    present = sorted(
        (
            (r["auctionId"], r.get("postedTotalHours") or 0)
            for r in records
            if r.get("auctionId") is not None and (r.get("postedTotalHours") or 0) > 0
        ),
        key=lambda t: t[0],
    )
    prev_id: Optional[int] = None
    for aid, posted in present:
        if prev_id is not None and aid > prev_id + 1:
            month = int(posted // TIME_SERIES_BUCKET_HOURS)
            ensure_bucket(month)["missing"] += aid - prev_id - 1
        prev_id = aid

    series = []
    for month in sorted(buckets):
        b = buckets[month]
        resolved = b["sold"] + b["expired"]
        series.append(
            {
                **b,
                "gearsTraded": round(b["gearsTraded"], 2),
                "feesPaid": round(b["feesPaid"], 2),
                "depositFeesPaid": round(b["depositFeesPaid"], 2),
                "deliveryFeesPaid": round(b["deliveryFeesPaid"], 2),
                "sellThrough": round(b["sold"] / resolved, 3) if resolved else None,
                "uniqueSellers": len(sellers_by_bucket[month]),
                "uniqueBuyers": len(buyers_by_bucket[month]),
                "uniqueItems": len(items_by_bucket[month]),
            }
        )
    return series


# A player's wealth is their net seller revenue plus buyer spend, so both sides
# of the market count. Rather than baking a fixed "elite" cutoff into the data,
# we ship the full ranked wealth distribution plus compact, cutoff-independent
# trade-flow arrays, so the frontend can let the viewer choose how the "elite"
# are defined (top N% of players, or everyone worth at least X gears) and
# recompute the whole breakdown live.


def _gini(values: List[float]) -> Optional[float]:
    """Gini coefficient (0 = perfectly equal, →1 = one player holds it all) over
    positive wealth values. None when there's nothing to measure."""
    vals = sorted(v for v in values if v > 0)
    n = len(vals)
    if n == 0:
        return None
    total = sum(vals)
    if total <= 0:
        return None
    cum = sum(i * v for i, v in enumerate(vals, start=1))
    return round((2 * cum) / (n * total) - (n + 1) / n, 3)


def build_wealth_concentration(
    sold: List[Dict[str, Any]],
    sellers: Dict[str, Dict[str, Any]],
    buyers: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    """Summarise how concentrated the market is and how much value flows between
    the wealthiest players.

    Wealth per player = net seller revenue + buyer spend. Instead of committing
    to a single "elite" cutoff, we emit the full ranked wealth distribution and
    two compact, cutoff-independent flow arrays. The frontend can then define the
    elite however it likes — the top ``k`` players (a percentile) or everyone
    worth at least ``X`` gears (an absolute threshold, stable as the server
    population grows) — and recover the trade-flow breakdown for that cutoff.

    For each sold auction with a distinct known seller and buyer we bin its gears
    by the *richer* party's rank (``saleGearsByMaxRank``) and the *poorer*
    party's rank (``saleGearsByMinRank``), where rank 0 is the richest trader.
    Given any elite cutoff of the top ``k`` traders, the client recovers:

        elite ↔ elite       = sum(saleGearsByMaxRank[:k])   (both ranks < k)
        rest  ↔ rest        = sum(saleGearsByMinRank[k:])   (both ranks >= k)
        elite ↔ everyone     = matchedGears − the two above

    The ``elite ↔ everyone`` flow is split by direction via one more cutoff-
    independent array, ``saleGearsEliteSoldDelta`` (a difference array). Prefix-
    summing it to ``k`` gives the gears the elite *sold* to non-elite
    (sellerRank < k <= buyerRank); the elite-*bought* half is the remainder:

        elite sold to rest  = prefixsum(saleGearsEliteSoldDelta)[k]
        elite bought        = (elite ↔ everyone) − elite sold to rest

    Self-trades (same player on both sides) and sales with an unknown party are
    counted in ``unmatchedGears`` and excluded from the flows.
    """
    wealth: Dict[str, float] = defaultdict(float)
    for uid, s in sellers.items():
        wealth[uid] += s["revenue"]
    for uid, b in buyers.items():
        wealth[uid] += b["spent"]

    # Rank every trader by wealth, richest first (rank 0 = the richest).
    order = sorted(wealth.items(), key=lambda kv: kv[1], reverse=True)
    n = len(order)
    total_wealth = sum(w for _, w in order)
    rank_by_uid: Dict[str, int] = {uid: i for i, (uid, _) in enumerate(order)}

    # Display name pulled from whichever side of the market we last saw them on.
    def display_name(uid: str) -> Optional[str]:
        return (sellers.get(uid, {}).get("name")) or (buyers.get(uid, {}).get("name"))

    # Full roster, richest first — powers the elite list and every derived count
    # for whatever cutoff the viewer picks.
    players = [
        {"uid": uid, "name": display_name(uid), "wealth": round(w, 2)}
        for uid, w in order
    ]

    # Cutoff-independent flow bins (see the docstring). Length == trader count.
    by_max_rank = [0.0] * n
    by_min_rank = [0.0] * n
    # Difference array for the directional (elite-sold) split of the mixed flow;
    # see the matched-sale loop below. Prefix-summed on the client.
    elite_sold_delta = [0.0] * n
    matched_gears = 0.0
    unmatched_gears = 0.0

    # Per-in-game-month buckets, so the frontend can chart how the flow split
    # evolved over time. Each bucket carries its own rank-binned flow arrays
    # (same scheme as the totals above), so the viewer's chosen elite cutoff
    # recomputes the per-month split live. `wealth_delta` accumulates each
    # month's contribution to every trader's wealth (seller net revenue + buyer
    # spend, exactly as the totals are built) so the frontend can recover each
    # month's per-rank wealth and derive windowed wealth share / Gini.
    month_bins: Dict[int, Dict[str, Any]] = {}
    wealth_delta: Dict[int, Dict[str, float]] = defaultdict(lambda: defaultdict(float))

    def ensure_month(month: int) -> Dict[str, Any]:
        b = month_bins.get(month)
        if b is None:
            b = month_bins[month] = {
                "by_max": [0.0] * n,
                "by_min": [0.0] * n,
                "elite_sold": [0.0] * n,
                "matched": 0.0,
            }
        return b

    for r in sold:
        su, bu = r.get("sellerUid"), r.get("buyerUid")
        posted = r.get("postedTotalHours")
        month = (
            int(posted // TIME_SERIES_BUCKET_HOURS) if posted and posted > 0 else None
        )
        # Cumulative-Gini bookkeeping runs for every sold auction with a known
        # party and posting month, independent of the matched/rank filter, so
        # the final cumulative Gini converges to the overall `gini` above.
        if month is not None:
            if su:
                wealth_delta[month][su] += r["price"] - (r.get("traderCut") or 0)
            if bu:
                wealth_delta[month][bu] += r["price"]
        if (
            not su
            or not bu
            or su == bu
            or su not in rank_by_uid
            or bu not in rank_by_uid
        ):
            unmatched_gears += r["price"]
            continue
        rs, rb = rank_by_uid[su], rank_by_uid[bu]
        by_max_rank[max(rs, rb)] += r["price"]
        by_min_rank[min(rs, rb)] += r["price"]
        matched_gears += r["price"]
        # Directional split of the "elite ↔ everyone else" flow, as a difference
        # array: prefix-summing to cutoff k yields the gears the elite (top k)
        # SOLD to non-elite (sellerRank < k <= buyerRank). Only sales where the
        # seller outranks the buyer can be elite-sold; the buyer-elite half is
        # recovered client-side as mixed − this.
        if rs < rb:
            elite_sold_delta[rs] += r["price"]
            elite_sold_delta[rb] -= r["price"]
        if month is not None:
            b = ensure_month(month)
            b["by_max"][max(rs, rb)] += r["price"]
            b["by_min"][min(rs, rb)] += r["price"]
            b["matched"] += r["price"]
            if rs < rb:
                b["elite_sold"][rs] += r["price"]
                b["elite_sold"][rb] -= r["price"]

    # Emit one point per month in chronological order, carrying a running
    # Emit one point per month in chronological order. Each bucket carries its
    # own rank-binned flow arrays plus `wealthByRank` — the wealth every trader
    # *earned that month*, indexed by their global wealth rank (0 = richest).
    # That lets the frontend restrict the whole panel (flows, elite share, Gini)
    # to any time window by summing the buckets it wants.
    time_series: List[Dict[str, Any]] = []
    for month in sorted(set(month_bins) | set(wealth_delta)):
        wealth_by_rank = [0.0] * n
        for uid, dv in wealth_delta.get(month, {}).items():
            wealth_by_rank[rank_by_uid[uid]] += dv
        b = month_bins.get(month)
        time_series.append(
            {
                "monthIndex": month,
                "gameHours": month * TIME_SERIES_BUCKET_HOURS,
                "matchedGears": round(b["matched"], 2) if b else 0.0,
                "saleGearsByMaxRank": [round(x, 2) for x in b["by_max"]] if b else [],
                "saleGearsByMinRank": [round(x, 2) for x in b["by_min"]] if b else [],
                "saleGearsEliteSoldDelta": (
                    [round(x, 2) for x in b["elite_sold"]] if b else []
                ),
                "wealthByRank": [round(x, 2) for x in wealth_by_rank],
            }
        )

    return {
        "traderCount": n,
        "totalWealth": round(total_wealth, 2),
        "gini": _gini([w for _, w in order]),
        "matchedGears": round(matched_gears, 2),
        "unmatchedGears": round(unmatched_gears, 2),
        "players": players,
        "saleGearsByMaxRank": [round(x, 2) for x in by_max_rank],
        "saleGearsByMinRank": [round(x, 2) for x in by_min_rank],
        "saleGearsEliteSoldDelta": [round(x, 2) for x in elite_sold_delta],
        "timeSeries": time_series,
    }


def _parse_utc(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


# Gap (seconds) that separates one board-capture sweep from the next. The
# exporter re-dumps the whole live board in a burst (seconds/minutes apart);
# real gaps between sweeps are hours/days. 30 min cleanly splits them.
BOARD_SWEEP_GAP_SECONDS = 30 * 60


def latest_board_cutoff(records: List[Dict[str, Any]]) -> Optional[datetime]:
    """Start time of the most recent board sweep. Auctions last observed at/after
    this are still on the live board; older ones have since left it (resolved),
    so their last-known "Sold" state is stale and must not be trusted."""
    times = sorted(
        t for t in (_parse_utc(r.get("lastObservedUtc")) for r in records) if t
    )
    if not times:
        return None
    cutoff = times[-1]
    for prev, cur in zip(times[-1:0:-1], times[-2::-1]):
        if (prev - cur).total_seconds() > BOARD_SWEEP_GAP_SECONDS:
            break
        cutoff = cur
    return cutoff


# --------------------------------------------------------------------------- #
# Price index (inflation)
# --------------------------------------------------------------------------- #
# A Consumer-Price-Index-style measure of how much Auction House prices (in Rusty
# Gears) rose over the recorded window. Per-item inflation is unreliable — many
# sellers never adjust prices and thin items are noisy — so we never trust one
# item. Instead we build a *matched-model* index: for items that traded in both
# periods, take each period's MEDIAN per-unit price, form price relatives, and
# aggregate them with a weighted TRIMMED mean (robust to a few volatile big-ticket
# goods). Sticky items contribute ~no change, correctly. The headline compares a
# first-vs-last window directly (no chain drift); a biweekly chained series gives
# the trend shape. Confidence = bootstrap 95% interval + basket-size / coverage.
# backend/analyze_price_index.py is the exploratory tool behind these choices.
PRICE_INDEX_BIN_DAYS = 14          # biweekly trend buckets
PRICE_INDEX_WINDOW_DAYS = 30       # first-vs-last window for the headline number
PRICE_INDEX_MIN_SALES = 3          # min sales for an item to enter a basket, per side
PRICE_INDEX_TRIM = 0.16            # weight trimmed from each tail before averaging
PRICE_INDEX_BOOTSTRAP = 600        # resamples for the confidence interval
PRICE_INDEX_CATEGORY_MIN_ITEMS = 1  # matched items a category needs to be listed
PRICE_INDEX_CATEGORY_LIMIT = 60     # most categories to emit (sorted by market share)


class _PICell:
    """Per-(period, item) price sample: per-unit prices, total gears, sale count."""

    __slots__ = ("prices", "gears", "count")

    def __init__(self) -> None:
        self.prices: List[float] = []
        self.gears = 0.0
        self.count = 0

    def add(self, ppu: float, price: float) -> None:
        self.prices.append(ppu)
        self.gears += price
        self.count += 1

    @property
    def median(self) -> float:
        return percentile(sorted(self.prices), 0.5)


def price_index_sale_time(rec: Dict[str, Any]) -> Optional[datetime]:
    """Real-world moment a sale was confirmed (`lastObservedUtc`, else first-seen)."""
    return _parse_utc(rec.get("lastObservedUtc")) or _parse_utc(rec.get("observedUtc"))


def price_index_clean_sold(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Sold listings usable for the index: exclude spam, barter, and written
    parchments/books; require a positive per-unit price, quantity and sale time."""
    out = []
    for r in records:
        if not r.get("sold") or r.get("spam") or r.get("externalTrade"):
            continue
        if _has_written_text(r):
            continue
        if not r.get("pricePerUnit") or r["pricePerUnit"] <= 0 or not r.get("qty"):
            continue
        if price_index_sale_time(r) is None:
            continue
        out.append(r)
    return out


def _pi_window_cells(
    recs: List[Dict[str, Any]], lo: datetime, hi: datetime
) -> Dict[int, _PICell]:
    """itemId -> price sample over every sale whose time is in [lo, hi)."""
    cells: Dict[int, _PICell] = defaultdict(_PICell)
    for r in recs:
        ts = price_index_sale_time(r)
        if lo <= ts < hi:
            cells[r["itemId"]].add(r["pricePerUnit"], r["price"])
    return cells


# One matched item between two periods: (log price relative, gears before, gears after).
_PIRel = Tuple[float, float, float]


def _pi_matched(
    prev: Dict[int, _PICell], now: Dict[int, _PICell], min_sales: int
) -> List[Tuple[int, _PIRel]]:
    """(itemId, relative) for items that traded >= min_sales times in BOTH."""
    out: List[Tuple[int, _PIRel]] = []
    for item_id, c_now in now.items():
        c_prev = prev.get(item_id)
        if c_prev is None or c_prev.count < min_sales or c_now.count < min_sales:
            continue
        m_prev, m_now = c_prev.median, c_now.median
        if m_prev <= 0 or m_now <= 0:
            continue
        out.append((item_id, (math.log(m_now / m_prev), c_prev.gears, c_now.gears)))
    return out


def _pi_relatives(
    prev: Dict[int, _PICell], now: Dict[int, _PICell], min_sales: int
) -> List[_PIRel]:
    """Matched-model relatives for items that traded >= min_sales times in BOTH."""
    return [rel for _, rel in _pi_matched(prev, now, min_sales)]


def _pi_weights(rels: List[_PIRel]) -> List[float]:
    """Törnqvist weight per item = mean of its gears-share across the two periods."""
    tp = sum(gp for _, gp, _ in rels) or 1.0
    tn = sum(gn for _, _, gn in rels) or 1.0
    return [0.5 * (gp / tp + gn / tn) for _, gp, gn in rels]


def _pi_weighted_mean(vals: List[float], w: List[float]) -> float:
    return sum(v * wi for v, wi in zip(vals, w)) / (sum(w) or 1.0)


def _pi_weighted_median(vals: List[float], w: List[float]) -> float:
    pairs = sorted(zip(vals, w))
    total = sum(w)
    if total <= 0:
        return 0.0
    half, cum = total / 2, 0.0
    for v, wi in pairs:
        cum += wi
        if cum >= half:
            return v
    return pairs[-1][0]


def _pi_weighted_trimmed_mean(
    vals: List[float], w: List[float], trim: float = PRICE_INDEX_TRIM
) -> float:
    """Weighted mean after discarding `trim` of the weight from each tail; boundary
    weights split fractionally so the trim is exact."""
    pairs = sorted(zip(vals, w))
    total = sum(w)
    if total <= 0:
        return 0.0
    lo_cut, hi_cut = total * trim, total * (1 - trim)
    cum = num = wsum = 0.0
    for v, wi in pairs:
        seg_lo, seg_hi = max(cum, lo_cut), min(cum + wi, hi_cut)
        cum += wi
        if seg_hi > seg_lo:
            num += v * (seg_hi - seg_lo)
            wsum += seg_hi - seg_lo
    return num / wsum if wsum > 0 else _pi_weighted_median(vals, w)


def _pi_factors(rels: List[_PIRel]) -> Dict[str, float]:
    """Aggregate multiplicative price factors for a relative-set (1.0 = no change)."""
    if not rels:
        return {"trimmed": 1.0, "tornqvist": 1.0, "jevons": 1.0, "median": 1.0}
    logs = [lr for lr, _, _ in rels]
    w = _pi_weights(rels)
    return {
        "trimmed": math.exp(_pi_weighted_trimmed_mean(logs, w)),
        "tornqvist": math.exp(_pi_weighted_mean(logs, w)),
        "jevons": math.exp(sum(logs) / len(logs)),
        "median": math.exp(_pi_weighted_median(logs, w)),
    }


def _pi_bootstrap(
    step_rels: List[List[_PIRel]],
    method: str,
    iterations: int = PRICE_INDEX_BOOTSTRAP,
    seed: int = 12345,
) -> List[Tuple[float, float]]:
    """Per-point 95% CI for the chained index by resampling each step's basket of
    item relatives with replacement. Returns [(lo, hi)] aligned to the index path
    (including the fixed base point)."""
    rng = random.Random(seed)
    paths: List[List[float]] = [[] for _ in range(len(step_rels) + 1)]
    for _ in range(iterations):
        val = 100.0
        paths[0].append(val)
        for i, rels in enumerate(step_rels, start=1):
            if rels:
                sample = [rels[rng.randrange(len(rels))] for _ in range(len(rels))]
                val *= _pi_factors(sample)[method]
            paths[i].append(val)
    return [
        (percentile(sorted(p), 0.025), percentile(sorted(p), 0.975)) if p else (0.0, 0.0)
        for p in paths
    ]


def _pi_pct(factor: float) -> float:
    return round((factor - 1.0) * 100, 2)


def _pi_confidence(ci_width_pp: float, basket: int, coverage: float) -> str:
    """Plain confidence grade from headline CI width, basket size and coverage."""
    if basket >= 60 and coverage >= 0.5 and ci_width_pp <= 12:
        return "high"
    if basket >= 25 and coverage >= 0.35 and ci_width_pp <= 22:
        return "medium"
    return "low"


# Broad, human-friendly "Cairn" categories. The raw per-item `category` (derived
# from the item code in `_category_from_code`, e.g. "ingot") yields 300+ granular
# buckets — far too many for a readable breakdown. This folds those raw categories
# into a small set of broad display groups, mirroring the frontend's
# CUSTOM_CATEGORY_MEMBERS in frontend/src/lib/item-categories.ts. Keep the two in
# sync: any raw category not listed here rolls up into CUSTOM_OTHER_CATEGORY.
CUSTOM_OTHER_CATEGORY = "Other"

CUSTOM_CATEGORY_MEMBERS: Dict[str, List[str]] = {
    "Tools & Weapons": [
        "axe", "axehead", "pickaxe", "pickaxehead", "shovel", "shovelhead",
        "hoe", "hoehead", "scythe", "scythehead", "saw", "sawblade",
        "hammer", "hammerhead", "chisel", "knife", "knifeblade", "cleaverhead",
        "blade", "bladehead", "spear", "spearhead", "sword", "club", "mace",
        "bow", "sling", "arrow", "arrowhead", "javelin", "halberd", "poleaxe",
        "paxel", "flail", "file", "rollingpin", "shield", "bomb", "beenade",
        "blastingpowder", "prospectingpick", "prospectingpickhead", "shears",
        "wrench", "crowbar", "solderingiron", "firestarter", "bugnet",
        "fishingpole","tongsmetal", "wateringcan", "sewingkit",
        "trapcrate",
    ],
    "Metals & Ore": [
        "ore", "crystalizedore", "ingot", "nugget", "metalplate", "crushed",
        "metal", "metalbit", "ironbloom", "solderbar", "metalnailsandstrips",
        "powder", "crucible", "toolmold", "ingotmold", "workitem", "meteorite",
        "charcoal", "coal", "coke", "rod", 
    ],
    "Stone & Masonry": [
        "rock", "rockpolished", "polishedrockold", "stone", "stonebricks",
        "stonebrick", "crackedstonebricks", "agedstonebricks", "cobblestone",
        "cobblestonefan", "crackedrock", "drystone", "brickcourse", "burnedbrick",
        "rawbrick", "refractorybrick", "refractorybricks", "claybricks",
        "brickslabs", "claytile", "tile", "shingle", "sand", "gravel",
        "dirtygravel", "muddygravel", "sludgygravel", "clay", "lime", "quicklime",
        "flint", "peatbrick", "ice", "snowblock", "packeddirt", "stonepath",
        "stonepathslab", "stonepathstairs", "mortar",
    ],
    "Wood & Lumber": [
        "log", "logsection", "logquad", "carvedlog", "planks", "plank",
        "plankslab", "burnedplanks", "firewood", "agedfirewood", "stick",
        "stackedbamboo",
    ],
    "Building & Mechanisms": [
        "chiseledblock", "microblock", "door", "metaldoor", "irondoor",
        "trapdoor", "cokeovendoor", "ladder", "glass", "glassslab", "glasspane",
        "daub", "daubraw", "wattle", "plaster", "thatch", "slantedroofingtip",
        "supportbeam", "claybrickchimney", "refractorybrickgrating",
        "woodenfence", "ironfence", "drystonefence", "fencebamboo",
        "bamboostakes", "metalchain", "padlock", "chute", "chutesection",
        "hopper", "trough", "gear", "largegear3", "angledgears", "windmillrotor",
        "waterwheel", "grindingwheel", "woodenaxle", "woodentoggle",
        "pulverizerframe", "pulverizertoggle", "pounder", "poundercap",
        "helvehammer", "helvehammerhead", "helvehammerbase", "hub", "quern",
        "bellows", "forge", "anvil", "clayoven", "lightningrod", "fruitpress",
    ],
    "Containers & Storage": [
        "storagevessel", "lootvessel", "basket", "stationarybasket", "barrel",
        "crate", "chest", "trunk", "bowl", "jug", "crock", "claypot",
        "dirtyclaypot", "backpack", "hunterbackpack", "linensack", "miningbag",
        "miningbagsturdy", "woodbucket",
    ],
    "Clothing & Armor": [
        "clothes", "armor", "hoovedwearables", "hide", "leather", "cloth",
        "linen", "flaxfibers", "flaxtwine",
    ],
    "Food & Cooking": [
        "fruit", "vegetable", "pickledvegetable", "redmeat", "bushmeat",
        "fishraw", "poultry", "cheese", "bread", "pie", "pressedmash",
        "honeymash", "mushroom", "egg", "fat", "spice", "salt", "pineapple",
        "pumpkin", "grain", "flour", "legume", "tuleroot", "cattailroot",
    ],
    "Farming & Plants": [
        "seeds", "treeseed", "sapling", "fruitingbushcutting", "fruittree",
        "clayplanter", "flowerpot", "soil", "bonysoil", "compost", "potash",
        "bonemeal", "hay", "drygrass", "rot", "skep", "honeycomb", "beeswax",
        "papyrusroot", "papyrustops", "cattailtops","resin"
    ],
    "Decoration & Furniture": [
        "clutter", "tapestry", "taxidermy", "wallpaper", "smallcarpet", "rushmat",
        "bed", "table", "chair", "shelf", "bookshelf", "clutteredbookshelf",
        "displaycase", "talldisplaycase", "chandelier", "candle", "lantern",
        "oillamp", "torch", "torchholder", "plaque", "sign", "antlermount",
        "omokpiece", "omoktabletop", "instrument", "altar", "armorstand",
        "cobbleskull", "quartzpillar", "resonator", "tuningcylinder",
        "jonasframes",
    ],
    "Books & Art": [
        "book", "lore", "painting", "letter", "paper", "inkandquill",
        "schematic", "locatormap",
    ],
    "Gems & Minerals": [
        "crystal", "gem", "amethyst", "smokyquartz", "rosequartz", "clearquartz",
        "diamond",
    ],
    "Animals & Nature": [
        "flower", "seashell", "coral", "coralchunk", "antler", "butterfly",
        "bone", "bonyremains", "feather", "animal", "creature", "aquaticplant",
        "waterlily", "fern", "tallfern", "silvertorchcactus", "barrelcactus",
        "attachingplant", "locustnest", "spiderweb", "reefledge", "boss",
    ],
    "Jonas Machines": [
        'corpsereturnteleporter', "nightvisiondevice", "jonasparts", "riftward", "tobtlocatorpart", "nightvisionupgrades",
        "tobtlocator", "basereturnteleporter"
    ]
}

# raw category (lowercase) -> broad custom category.
_RAW_TO_CUSTOM_CATEGORY: Dict[str, str] = {
    raw: group for group, members in CUSTOM_CATEGORY_MEMBERS.items() for raw in members
}


def custom_category_for(raw_category: Optional[str]) -> str:
    """Broad human-friendly category a raw in-game category rolls up into. Unknown
    or empty categories fall back to CUSTOM_OTHER_CATEGORY."""
    if not raw_category:
        return CUSTOM_OTHER_CATEGORY
    return _RAW_TO_CUSTOM_CATEGORY.get(raw_category.lower(), CUSTOM_OTHER_CATEGORY)


def _pi_bin_span(
    t0: datetime, bin_w: timedelta, b: int, tmax: datetime
) -> Dict[str, Any]:
    """Start/end of trend bin `b`. The bin holding the latest sale is still filling
    up, so it ends at `tmax` and is flagged `partial` (an early "so far" reading)."""
    start, end = t0 + b * bin_w, t0 + (b + 1) * bin_w
    partial = end > tmax
    return {
        "startUtc": start.isoformat(),
        "endUtc": (tmax if partial else end).isoformat(),
        "partial": partial,
    }


def _pi_category_index_trend(
    recs: List[Dict[str, Any]],
    t0: datetime,
    bin_w: timedelta,
    n_bins: int,
    tmax: datetime,
    min_sales: int = PRICE_INDEX_MIN_SALES,
) -> List[Dict[str, Any]]:
    """Biweekly matched-model price index for one category, over the same bins as
    the headline trend. Each step compares items that traded in BOTH adjacent
    fortnights (so the category's changing mix cancels out), chained from a base of
    100 at `t0`. `index` is composition-neutral (100 = category prices at the
    start); a step with no matched items leaves the index unchanged (factor 1.0)."""
    cells = [
        _pi_window_cells(recs, t0 + b * bin_w, t0 + (b + 1) * bin_w)
        for b in range(n_bins)
    ]
    series: List[Dict[str, Any]] = []
    idx = 100.0
    for b in range(n_bins):
        basket = 0
        if b > 0:
            rels = _pi_relatives(cells[b - 1], cells[b], min_sales)
            basket = len(rels)
            idx *= _pi_factors(rels)["trimmed"]
        series.append(
            {
                "binIndex": b,
                **_pi_bin_span(t0, bin_w, b, tmax),
                "index": round(idx, 2),
                "basketItems": basket,
                "sales": sum(c.count for c in cells[b].values()),
            }
        )
    return series


def build_price_index(records: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Inflation index for summary.json: a drift-free first-vs-last headline, a
    biweekly chained trend line with a bootstrap confidence band, and a per-category
    breakdown (grouped by broad human-friendly Cairn categories). Returns None when
    there isn't enough sold data to measure change."""
    sold = price_index_clean_sold(records)
    if len(sold) < 100:
        return None
    t0 = min(price_index_sale_time(r) for r in sold)
    tmax = max(price_index_sale_time(r) for r in sold)
    span_days = (tmax - t0).days
    if span_days < PRICE_INDEX_BIN_DAYS * 2:
        return None

    # --- Trend: biweekly chained trimmed index --------------------------------- #
    # The last bin (holding the latest sale) is still filling up; it's kept as a
    # `partial` point so the line reaches the newest data instead of lagging up to
    # two weeks behind the headline's recent window.
    bin_w = timedelta(days=PRICE_INDEX_BIN_DAYS)
    n_bins = int((tmax - t0) / bin_w) + 1
    bin_cells = [
        _pi_window_cells(sold, t0 + b * bin_w, t0 + (b + 1) * bin_w)
        for b in range(n_bins)
    ]
    step_rels, basket_sizes, coverages = [], [], []
    for a in range(1, len(bin_cells)):
        rels = _pi_relatives(bin_cells[a - 1], bin_cells[a], PRICE_INDEX_MIN_SALES)
        step_rels.append(rels)
        basket_sizes.append(len(rels))
        total = sum(c.gears for c in bin_cells[a].values()) or 1.0
        coverages.append(sum(g for _, _, g in rels) / total)
    factors = [_pi_factors(r)["trimmed"] for r in step_rels]
    ci = _pi_bootstrap(step_rels, "trimmed")
    trend, idx = [], 100.0
    for i in range(len(bin_cells)):
        if i > 0:
            idx *= factors[i - 1]
        trend.append(
            {
                "binIndex": i,
                **_pi_bin_span(t0, bin_w, i, tmax),
                "index": round(idx, 2),
                "ciLow": round(ci[i][0], 2),
                "ciHigh": round(ci[i][1], 2),
                "basketItems": basket_sizes[i - 1] if i > 0 else 0,
                "gearsCoverage": round(coverages[i - 1], 3) if i > 0 else 0.0,
            }
        )

    # --- Headline: drift-free first vs last window --------------------------- #
    win = min(PRICE_INDEX_WINDOW_DAYS, max(7, span_days // 3))
    base = _pi_window_cells(sold, t0, t0 + timedelta(days=win))
    recent = _pi_window_cells(
        sold, tmax - timedelta(days=win), tmax + timedelta(seconds=1)
    )
    tw = _pi_relatives(base, recent, PRICE_INDEX_MIN_SALES)
    tw_ci = _pi_bootstrap([tw], "trimmed")
    f = _pi_factors(tw)
    coverage = sum(g for _, _, g in tw) / (sum(c.gears for c in recent.values()) or 1.0)
    ci_low_pct = round(tw_ci[-1][0] - 100.0, 2)
    ci_high_pct = round(tw_ci[-1][1] - 100.0, 2)
    headline = {
        "inflationPct": _pi_pct(f["trimmed"]),
        "ciLowPct": ci_low_pct,
        "ciHighPct": ci_high_pct,
        "confidence": _pi_confidence(ci_high_pct - ci_low_pct, len(tw), coverage),
        "spanDays": span_days,
        "windowDays": win,
        "baseWindowSales": sum(c.count for c in base.values()),
        "recentWindowSales": sum(c.count for c in recent.values()),
        "basketItems": len(tw),
        "gearsCoverage": round(coverage, 3),
        "crossChecks": {
            "tornqvist": _pi_pct(f["tornqvist"]),
            "jevons": _pi_pct(f["jevons"]),
            "median": _pi_pct(f["median"]),
        },
    }

    # --- Per-category breakdown (first vs last window) ----------------------- #
    # Group by the broad, human-friendly Cairn category rather than the raw
    # in-game category (there are 300+ of those — far too many to be readable).
    by_cat: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in sold:
        by_cat[custom_category_for(r.get("category"))].append(r)
    categories = []
    for cat, recs in by_cat.items():
        b = _pi_window_cells(recs, t0, t0 + timedelta(days=win))
        rc = _pi_window_cells(recs, tmax - timedelta(days=win), tmax + timedelta(seconds=1))
        matched = _pi_matched(b, rc, PRICE_INDEX_MIN_SALES)
        rels = [rel for _, rel in matched]
        if len(rels) < PRICE_INDEX_CATEGORY_MIN_ITEMS:
            continue
        names: Dict[int, str] = {}
        for r in recs:
            names.setdefault(r["itemId"], r.get("name") or "")
        # The matched basket behind this category's figure, biggest movers of
        # gears first, so users can see what the percentage is built from.
        items = [
            {
                "itemId": item_id,
                "name": names.get(item_id, ""),
                "inflationPct": round((math.exp(log_rel) - 1.0) * 100.0, 2),
                "gears": round(gp + gn),
            }
            for item_id, (log_rel, gp, gn) in sorted(
                matched, key=lambda m: m[1][1] + m[1][2], reverse=True
            )
        ]
        categories.append(
            {
                "category": cat,
                "inflationPct": _pi_pct(_pi_factors(rels)["trimmed"]),
                "basketItems": len(rels),
                "gears": round(sum(g for _, _, g in rels)),
                "salesCount": len(recs),
                "gearsTraded": round(sum(r["price"] for r in recs)),
                "priceTrend": _pi_category_index_trend(recs, t0, bin_w, n_bins, tmax),
                "items": items,
            }
        )
    categories.sort(key=lambda c: c["gears"], reverse=True)

    return {
        "method": "matched-model trimmed-mean; headline compares first vs last window",
        "currency": "Rusty Gears",
        "startUtc": t0.isoformat(),
        "endUtc": tmax.isoformat(),
        "binDays": PRICE_INDEX_BIN_DAYS,
        "minSales": PRICE_INDEX_MIN_SALES,
        "headline": headline,
        "trend": trend,
        "categories": categories[:PRICE_INDEX_CATEGORY_LIMIT],
    }


def build_summary(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    clean = [r for r in records if not r["spam"] and not r["externalTrade"]]
    sold = [r for r in clean if r["sold"]]

    # --- Per-item stats (fair-price from sold listings only) -------------- #
    by_item: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    for r in clean:
        by_item[r["itemId"]].append(r)

    item_stats = []
    for item_id, recs in by_item.items():
        sold_recs = [r for r in recs if r["sold"]]
        expired = sum(1 for r in recs if r["state"] == "Expired")
        # Written parchments/books are priced for their story, not the raw item,
        # so drop them from the fair-price figures (median / percentiles / trend)
        # while still counting them toward sold volume below.
        priced_sold = [r for r in sold_recs if not _has_written_text(r)]
        ppu_sold = [r["pricePerUnit"] for r in priced_sold]
        tts = [r["timeToSellHours"] for r in sold_recs if r["timeToSellHours"] is not None]
        weighted_ppu = weighted_median(
            [(r["pricePerUnit"], r["qty"]) for r in priced_sold]
        )
        item_stats.append(
            {
                "itemId": item_id,
                "name": recs[0]["name"],
                "category": recs[0]["category"],
                "listings": len(recs),
                "soldCount": len(sold_recs),
                "sellThrough": round(len(sold_recs) / (len(sold_recs) + expired), 3)
                if (len(sold_recs) + expired)
                else None,
                "medianTimeToSell": round(sorted(tts)[len(tts) // 2], 2) if tts else None,
                "unitsSold": sum(r["qty"] for r in sold_recs),
                "gearsTraded": sum(r["price"] for r in sold_recs),
                "priceStats": price_stats(ppu_sold) if ppu_sold else None,
                "weightedPricePerUnit": round(weighted_ppu, 2)
                if weighted_ppu is not None
                else None,
                "trend": price_trend(priced_sold),
            }
        )
    item_stats.sort(key=lambda x: x["gearsTraded"], reverse=True)

    # --- Leaderboards ----------------------------------------------------- #
    sellers: Dict[str, Dict[str, Any]] = defaultdict(
        lambda: {"name": None, "revenue": 0.0, "sold": 0, "listed": 0}
    )
    buyers: Dict[str, Dict[str, Any]] = defaultdict(
        lambda: {"name": None, "spent": 0.0, "bought": 0}
    )
    # Buyers who bought but haven't collected the item yet. An item is only
    # genuinely uncollected if it's STILL on the live board: state "Sold" (not
    # "SoldRetrieved") on an auction re-observed in the latest board sweep. Once
    # an auction leaves the board its last-known "Sold" state is stale (the buyer
    # has since collected), so restrict to the current sweep.
    board_cutoff = latest_board_cutoff(clean)
    uncollected: Dict[str, Dict[str, Any]] = defaultdict(
        lambda: {"name": None, "count": 0, "gears": 0.0, "delivered": 0,
                 "oldestPostedHours": None}
    )
    for r in clean:
        if r["sellerUid"]:
            s = sellers[r["sellerUid"]]
            s["name"] = r["sellerName"]
            s["listed"] += 1
            if r["sold"]:
                s["sold"] += 1
                s["revenue"] += r["price"] - (r["traderCut"] or 0)  # net of fee
        if r["sold"] and r["buyerUid"]:
            b = buyers[r["buyerUid"]]
            b["name"] = r["buyerName"]
            b["bought"] += 1
            b["spent"] += r["price"]
        if r["state"] == "Sold" and r["buyerUid"]:
            observed = _parse_utc(r.get("lastObservedUtc"))
            on_board = board_cutoff is not None and observed is not None and observed >= board_cutoff
            if on_board:
                u = uncollected[r["buyerUid"]]
                u["name"] = r["buyerName"]
                u["count"] += 1
                u["gears"] += r["price"]
                if r["delivered"]:
                    u["delivered"] += 1
                posted = r["postedTotalHours"]
                if posted is not None and (
                    u["oldestPostedHours"] is None or posted < u["oldestPostedHours"]
                ):
                    u["oldestPostedHours"] = posted

    top_sellers = sorted(
        ({"uid": k, **v} for k, v in sellers.items()),
        key=lambda x: x["revenue"],
        reverse=True,
    )[:50]
    top_buyers = sorted(
        ({"uid": k, **v} for k, v in buyers.items()),
        key=lambda x: x["spent"],
        reverse=True,
    )[:50]
    top_uncollected = sorted(
        ({"uid": k, **v} for k, v in uncollected.items()),
        key=lambda x: x["count"],
        reverse=True,
    )[:50]
    biggest_sales = sorted(sold, key=lambda r: r["price"], reverse=True)[:50]

    # --- Wealth concentration & rich-to-rich trade flows ------------------ #
    wealth = build_wealth_concentration(sold, sellers, buyers)

    # --- Heatmap bins ----------------------------------------------------- #
    def bin_counts(pairs: List[Tuple[float, float]]) -> List[Dict[str, Any]]:
        grid: Counter = Counter()
        for x, z in pairs:
            if not x and not z:
                continue
            gx = int(x // HEATMAP_BIN) * HEATMAP_BIN
            gz = int(z // HEATMAP_BIN) * HEATMAP_BIN
            grid[(gx, gz)] += 1
        return [{"x": k[0], "z": k[1], "count": v} for k, v in grid.items()]

    sell_bins = bin_counts([(r["srcX"], r["srcZ"]) for r in sold])
    buy_bins = bin_counts(
        [(r["dstX"], r["dstZ"]) for r in sold if r["delivered"] and r["dstX"]]
    )

    # Auctioneer locations clustered by rounded coords (entity ids not stable).
    auctioneers: Counter = Counter()
    for r in clean:
        if r["srcX"] or r["srcZ"]:
            ax = round(r["srcX"] / AUCTIONEER_BIN) * AUCTIONEER_BIN
            az = round(r["srcZ"] / AUCTIONEER_BIN) * AUCTIONEER_BIN
            auctioneers[(ax, az)] += 1
    auctioneer_list = sorted(
        ({"x": k[0], "z": k[1], "listings": v} for k, v in auctioneers.items()),
        key=lambda a: a["listings"],
        reverse=True,
    )[:200]

    # --- Market totals ---------------------------------------------------- #
    total_gears = sum(r["price"] for r in sold)
    delivered_sold = [r for r in sold if r["delivered"]]
    delivery_fees_paid = sum(r.get("deliveryFee") or 0 for r in sold)
    totals = {
        "totalAuctions": len(clean),
        "activeListings": sum(1 for r in clean if r["state"] == "Active"),
        "soldCount": len(sold),
        "expiredCount": sum(1 for r in clean if r["state"] == "Expired"),
        "gearsTraded": round(total_gears, 2),
        "feesPaid": round(sum(r["traderCut"] or 0 for r in sold), 2),
        # Deposit is paid up-front to list, regardless of whether the auction
        # sells or expires, so sum it across every (non-spam) listing.
        "depositFeesPaid": round(sum(r.get("depositFee") or 0 for r in clean), 2),
        # Delivery: total fees buyers paid for delivered sales, how many sales
        # used delivery, and that share of all sales.
        "deliveryFeesPaid": round(delivery_fees_paid, 2),
        "deliveredCount": len(delivered_sold),
        "deliveryRate": round(len(delivered_sold) / len(sold), 3) if sold else 0,
        "uniqueSellers": len(sellers),
        "uniqueBuyers": len(buyers),
        "uniqueItems": len(by_item),
        "sellThrough": round(
            len(sold) / (len(sold) + sum(1 for r in clean if r["state"] == "Expired")), 3
        )
        if sold
        else 0,
        "spamFiltered": sum(1 for r in records if r["spam"]),
        "externalTradesFiltered": sum(1 for r in records if r["externalTrade"]),
    }

    # --- Time series (bucketed by in-game posting month) ------------------ #
    time_series = build_time_series(clean, records)

    return {
        "generatedUtc": datetime.now(timezone.utc).isoformat(),
        "totals": totals,
        "timeSeries": time_series,
        "timeSeriesBucketHours": TIME_SERIES_BUCKET_HOURS,
        "recordingStartGameHours": recording_start_game_hours(clean),
        "itemStats": item_stats,
        "topSellers": top_sellers,
        "topBuyers": top_buyers,
        "topUncollected": top_uncollected,
        "biggestSales": [
            {
                "auctionId": r["auctionId"],
                "itemId": r["itemId"],
                "name": r["name"],
                "variant": r.get("variant"),
                "price": r["price"],
                "qty": r["qty"],
                "sellerName": r["sellerName"],
                "buyerName": r["buyerName"],
            }
            for r in biggest_sales
        ],
        "sellHeatmap": sell_bins,
        "buyHeatmap": buy_bins,
        "auctioneers": auctioneer_list,
        "heatmapBin": HEATMAP_BIN,
        "wealth": wealth,
        "priceIndex": build_price_index(records),
    }


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Stream the encode straight to disk — json.dumps() on a 20+MB document
    # would build the whole string in RAM first (doubling peak memory).
    with path.open("w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
    size_kb = path.stat().st_size / 1024
    try:
        shown = path.relative_to(REPO_ROOT)
    except ValueError:
        # Output dir may live outside the repo (e.g. the proxy's local scratch
        # dir when publishing R2-only). Fall back to the absolute path.
        shown = path
    print(f"  wrote {shown}  ({size_kb:,.1f} KB)")


def _content_version(paths: List[Path]) -> str:
    """Short content hash over the given files. Stable across runs when the
    underlying data is unchanged, so republishing identical data keeps the
    frontend's ``?v=`` cache-buster (and therefore the CDN cache) stable."""
    h = hashlib.sha256()
    for p in sorted(paths, key=lambda x: x.name):
        if p.is_file():
            h.update(p.name.encode("utf-8"))
            # Read in chunks so hashing a 20+MB file doesn't load it all at once.
            with p.open("rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    h.update(chunk)
    return h.hexdigest()[:12]


def write_manifest(out_dir: Path, files: List[Path]) -> Path:
    """Write ``manifest.json`` — the invalidation pointer the frontend reads to
    discover the current dataset ``version`` and bust its cache with ``?v=``."""
    existing = [p for p in files if p.is_file()]
    manifest = {
        "version": _content_version(existing),
        "generatedUtc": datetime.now(timezone.utc).isoformat(),
        "files": sorted(p.name for p in existing),
    }
    path = out_dir / "manifest.json"
    write_json(path, manifest)
    return path


def build_artifacts(
    rows: List[Dict[str, Any]],
    *,
    item_map: Optional[Dict[str, Dict[str, str]]] = None,
    registry: Optional[Dict[str, Dict[str, str]]] = None,
    known_codes: Optional[Set[str]] = None,
) -> "tuple[List[Dict[str, Any]], Dict[str, Any], Dict[str, Any]]":
    """Dedup + decode + summarise raw auction-event rows into the published
    artifacts. Returns ``(records, summary, items_catalog)``. Reused by both the
    CLI and the server-side rebuild so both produce byte-identical output.

    ``known_codes`` are the curated bare item codes (loot/trader) to add to the
    catalogue even when never auctioned. When None, they're loaded from the local
    GameData files; the server-side rebuild passes codes read from R2 instead,
    because those files aren't deployed to the API host."""
    deduped = dedup_latest(rows)
    if item_map is None:
        item_map = load_item_map(DEFAULT_ITEM_MAP)
    if registry is None:
        registry = load_registry(DEFAULT_REGISTRY)
    records, items_catalog = build_records(deduped, item_map, registry, known_codes)
    summary = build_summary(records)
    return records, summary, items_catalog


def _merge_external_sources(args) -> List[Dict[str, Any]]:
    """Publish-time safety: fold every other contributor's events (from the
    private R2 bucket) into the local capture so ``--publish-r2`` can't drop other
    users. Uploads the local file as the trusted ``seed`` (so future server-side
    rebuilds include it too), then reuses the server's DB-aware merge, giving a
    result identical to a server rebuild. Aborts rather than falling back to a
    local-only publish if the private sources can't be reached."""
    import gzip
    import os
    import sys as _sys

    # The merge's contributor filter reads the backend DB where contributor keys
    # are registered (prod), so pin APP_ENV before app.config loads its env file.
    os.environ["APP_ENV"] = args.merge_env
    if args.private_bucket:
        os.environ["R2_PRIVATE_BUCKET_NAME"] = args.private_bucket
    _sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        from app.core import auction_raw_store, auction_rebuild, database

        database.init_db()
        auction_raw_store.put_raw(
            auction_raw_store.SEED_ID, gzip.compress(args.input.read_bytes(), mtime=0)
        )
        merged = auction_rebuild._merge()
    except Exception as exc:  # noqa: BLE001 — surface + abort, never publish local-only
        raise SystemExit(
            f"[abort] pre-publish merge failed ({exc.__class__.__name__}: {exc}). "
            "Not publishing, to avoid overwriting the public data with your local-only "
            "file. Fix the connection (R2/DB creds, DB not paused), or pass "
            "--no-merge-private to deliberately publish local-only (drops other contributors)."
        )
    return merged


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--input", type=Path, default=DEFAULT_INPUT)
    ap.add_argument("--item-map", type=Path, default=DEFAULT_ITEM_MAP)
    ap.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUTPUT_DIR)
    ap.add_argument(
        "--publish-r2",
        action="store_true",
        help="After writing the artifacts, upload them (plus the raw capture, "
        "CSV and manifest) to both the dev and prod public R2 buckets.",
    )
    ap.add_argument(
        "--publish-r2-dev",
        action="store_true",
        help="Like --publish-r2, but upload only to the dev (local) R2 bucket, "
        "leaving prod untouched.",
    )
    ap.add_argument(
        "--no-merge-private",
        action="store_true",
        help="When publishing, do NOT first merge other contributors' events from "
        "the private R2 bucket. WARNING: this publishes your local file ONLY, which "
        "overwrites the public data and drops every other contributor until the next "
        "server-side rebuild. Only use for an isolated local test.",
    )
    ap.add_argument(
        "--merge-env",
        default="prod",
        help="Backend env (APP_ENV) whose DB + private bucket the pre-publish merge "
        "uses. Must be where the contributor keys are registered (default: prod).",
    )
    ap.add_argument(
        "--private-bucket",
        default="",
        help="Override R2_PRIVATE_BUCKET_NAME for the pre-publish merge.",
    )
    args = ap.parse_args()

    print(f"Reading {args.input}…")
    raw_lines = [l for l in args.input.read_text(encoding="utf-8").splitlines() if l.strip()]
    rows = [json.loads(l) for l in raw_lines]
    print(f"  {len(rows):,} raw rows")

    if (args.publish_r2 or args.publish_r2_dev) and not args.no_merge_private:
        rows = _merge_external_sources(args)
        print(f"  merged with {args.merge_env} private contributors -> {len(rows):,} rows")

    deduped = dedup_latest(rows)
    print(f"  {len(deduped):,} unique auctions after dedup")

    item_map = load_item_map(args.item_map)
    registry = load_registry(args.registry)
    print(
        f"  registry: {len(registry['Item']):,} items, {len(registry['Block']):,} blocks"
    )
    records, items_catalog = build_records(deduped, item_map, registry)
    print(f"  {len(records):,} decoded records, {len(items_catalog):,} distinct items")

    summary = build_summary(records)
    print(f"  spam-filtered {summary['totals']['spamFiltered']:,} listings")
    print(
        f"  external-trade-filtered {summary['totals']['externalTradesFiltered']:,} listings"
    )
    print("Writing artifacts…")
    listings_path = args.out / "listings.json"
    summary_path = args.out / "summary.json"
    items_path = args.out / "items.json"
    write_json(listings_path, records)
    write_json(summary_path, summary)
    write_json(items_path, items_catalog)

    # The raw capture and the CSV snapshot live next to the input JSONL (the C#
    # auto-publisher copies both there). Include them so the download button and
    # any raw consumers can pull them straight from R2.
    events_path = args.input
    csv_path = args.input.parent / "auctions.csv"

    # The manifest fingerprints the computed data (what the explorer renders);
    # the raw capture/CSV are the same underlying data, so they don't affect it.
    manifest_path = write_manifest(args.out, [listings_path, summary_path, items_path])

    if args.publish_r2 or args.publish_r2_dev:
        dev_only = args.publish_r2_dev and not args.publish_r2
        print(
            "Publishing to R2 (dev only)…" if dev_only else "Publishing to R2 (dev + prod)…"
        )
        import sys

        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from auction_r2_publish import publish_auction_files

        publish_auction_files(
            [
                listings_path,
                summary_path,
                items_path,
                events_path,
                csv_path,
                manifest_path,
            ],
            envs=("local",) if dev_only else ("local", "prod"),
        )

    print("Done.")


if __name__ == "__main__":
    main()
