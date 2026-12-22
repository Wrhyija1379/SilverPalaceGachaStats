# -*- coding: utf-8 -*-
"""Statistics for Silver Palace Revelation Records.

Rules used (official 1.0 / community-verified):
  * 限时剧目 2001: hard pity 100 for the UP 5★; an off-banner 5★ does not reset the 100 counter.
    base 5★ 0.4%, consolidated 1.4%.
  * 限时独白 3001: hard pity 80 for the UP 5★; consolidated 1.5%.
  * 固定剧目 1001 / 固定独白 1002: hard pity 80 (any 5★).
  * 首演剧目 4001: hard pity 50 (any 5★).
  * 160 Reactor Crystals per pull (version 1.0).
"""
from __future__ import annotations

from fractions import Fraction

from .he_sdk import POOL_DEFS, POOL_ORDER

CRYSTALS_PER_PULL = 160


def _safe_pct(num: int, den: int):
    return round(num / den * 100, 1) if den else None


def compute_pool(pool_id: str, pulls: list[dict]) -> dict:
    """pulls must be in chronological order (oldest first, same-second API order preserved)."""
    defn = POOL_DEFS.get(pool_id, {"name": pool_id, "hard_pity": None, "basis": "any", "rate": None, "up": False})
    hard = defn.get("hard_pity")
    basis = defn.get("basis", "any")
    rate = defn.get("rate")
    counts = {"5": 0, "4": 0, "3": 0}
    five: list[dict] = []
    up_count = off_count = 0
    pity_any = 0
    pity_up = 0
    history_error = False
    uncertain = None
    any_unknown = False
    # A partial restore may flag only one occurrence in an ambiguous second.
    conflicts = {r.get("pulled_at"): set() for r in pulls if r.get("order_unknown")}
    if conflicts:
        for r in pulls:
            kinds = conflicts.get(r.get("pulled_at"))
            if kinds is not None:
                gold = int(r.get("rarity") or 3) == 5
                kinds.add("other" if not gold else "reset" if basis != "up" or r.get("is_up") else "off")
    for idx, row in enumerate(pulls, 1):
        rarity = int(row.get("rarity") or 3)
        is_up = bool(defn.get("up") and row.get("is_up"))
        if rarity in (3, 4, 5):
            counts[str(rarity)] += 1
        second = row.get("pulled_at")
        kinds = conflicts.get(second, ())
        # Use zero as a lower bound through a possible reset, then count
        # every subsequent draw, even while the exact value is unknown.
        if "reset" in kinds or "off" in kinds:
            any_unknown = True
            pity_any = 0
        else:
            pity_any += 1
        if "reset" in kinds:
            uncertain = "order_unknown"
            pity_up = 0
        elif basis == "up":
            pity_up += 1
        reset = rarity == 5 and (basis != "up" or is_up)
        counter = pity_up if basis == "up" else pity_any
        over_limit = bool(hard and (counter > hard or (counter == hard and not reset)))
        history_error |= over_limit
        if rarity == 5:
            ev = {
                "id": row.get("id"), "pullNo": idx, "name": row.get("item_name"), "itemType": row.get("item_type"),
                "date": row.get("pulled_at"), "isUp": is_up, "pity": None if any_unknown else pity_any,
                "first": not five, "overLimit": over_limit,
            }
            if basis == "up":
                ev["upPity"] = None if uncertain or kinds else pity_up
            five.append(ev)
            if defn.get("up"):
                if is_up:
                    up_count += 1
                    pity_up = 0
                else:
                    off_count += 1
            pity_any = 0
            # If every draw resets a counter, its final value is certain.
            if "other" not in kinds:
                any_unknown = False
            if reset and "other" not in kinds and "off" not in kinds:
                uncertain = None

    current = pity_up if basis == "up" else pity_any
    anchored = bool(up_count if basis == "up" else five)
    if not pulls:
        status = "empty"
    elif uncertain:
        status = uncertain
        current = None
    elif hard and current >= hard:
        status = "invalid"
    elif pool_id == "4001" and len(pulls) >= hard:
        status = "debut_limit"
    else:
        status = "known" if anchored else "lower_bound"
    remaining = hard - current if hard and status in ("known", "lower_bound") else None
    five_count = counts["5"]
    avg5 = round(len(pulls) / five_count, 2) if five_count else None
    expected_avg = round(1 / rate, 1) if rate else None
    rating = None
    if expected_avg and avg5 is not None:
        ratio = Fraction(len(pulls), five_count) * Fraction(str(rate))
        if ratio <= Fraction(4, 5):
            rating = "欧"
        elif ratio <= Fraction(6, 5):
            rating = "正常"
        else:
            rating = "非"

    return {
        "poolId": str(pool_id),
        "poolName": defn.get("name") or (pulls[0].get("pool_name") if pulls else str(pool_id)),
        "kind": defn.get("kind", "character"),
        "hardPity": hard,
        "basis": basis,
        "hasUp": bool(defn.get("up")),
        "rate": rate,
        "total": len(pulls),
        "counts": counts,
        "fiveStars": five,
        "currentPity": current,
        "pityStatus": status,
        "historyError": history_error,
        "sinceAny": None if any_unknown else pity_any,
        "remaining": remaining,
        "spentCrystals": len(pulls) * CRYSTALS_PER_PULL,
        "remainingCrystals": remaining * CRYSTALS_PER_PULL if remaining is not None else None,
        "avg5": avg5,
        "expectedAvg": expected_avg,
        "rating": rating,
        "upCount": up_count,
        "offCount": off_count,
        "upRate": _safe_pct(up_count, up_count + off_count) if (up_count + off_count) else None,
    }


def compute_all(pulls: list[dict], pool_ids: list[str] | None = None) -> dict:
    """Compute full stats for one account. pulls are chronological."""
    ids = list(pool_ids or POOL_ORDER)
    for p in pulls:
        pid = str(p.get("pool_id"))
        if pid not in ids:
            ids.append(pid)

    pools = []
    for pid in ids:
        subset = [p for p in pulls if str(p.get("pool_id")) == pid]
        pools.append(compute_pool(pid, subset))

    counts = {"5": 0, "4": 0, "3": 0}
    for p in pulls:
        r = int(p.get("rarity") or 3)
        if str(r) in counts:
            counts[str(r)] += 1
    five_all = []
    limited_up = limited_off = 0
    for st in pools:
        for f in st["fiveStars"]:
            f = dict(f)
            f["poolId"] = st["poolId"]
            f["poolName"] = st["poolName"]
            five_all.append(f)
        if st["hasUp"]:
            limited_up += st["upCount"]
            limited_off += st["offCount"]
    five_all.reverse()  # Same-second pull numbers are comparable only within one pool.
    five_all.sort(key=lambda x: x.get("date") or "", reverse=True)

    total = len(pulls)
    overall = {
        "total": total,
        "counts": counts,
        "spentCrystals": total * CRYSTALS_PER_PULL,
        "avg5": round(total / counts["5"], 2) if counts["5"] else None,
        "limitedUp": limited_up,
        "limitedOff": limited_off,
        "limitedUpRate": _safe_pct(limited_up, limited_up + limited_off) if (limited_up + limited_off) else None,
    }
    return {"pools": pools, "overall": overall, "fiveStars": five_all}
