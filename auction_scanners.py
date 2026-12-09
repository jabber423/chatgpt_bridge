"""Rank WoW Forever turn-ins using the shared local Auctionator database."""
import argparse
import json
import os
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

from auction_house import AuctionHouse, EPOCH, money

DATA = Path(__file__).with_name("auction_turnins.json")


def scan(ah, kind, realm="PvE Horde", max_age=3):
    if kind not in ("writ", "crate"):
        raise ValueError("Unknown scanner")
    if not 0 <= max_age <= 30:
        raise ValueError("max_age must be between 0 and 30 days")
    data = json.loads(DATA.read_text(encoding="utf-8"))
    ah.ensure_catalog()
    today = (date.today() - EPOCH).days
    # Use the latest observed day for each exact base item, never an older
    # cheaper day or a differently suffixed gear variant.
    with closing(ah.connect()) as db:
        names = dict(db.execute("SELECT item_id,name FROM items"))
        prices = {
            r[0]: (r[1], r[2], r[3])
            for r in db.execute("""
                SELECT item_id,low,day,quantity FROM prices
                WHERE realm=? AND item_key=CAST(item_id AS TEXT)
                  AND day BETWEEN ? AND ? AND low>0
                ORDER BY day ASC
            """, (realm, today-max_age, today))
        }
    side = "Alliance" if "alliance" in realm.casefold() else "Horde" if "horde" in realm.casefold() else None
    results = []
    missing = 0
    candidates = []
    if kind == "writ":
        for w in data["writs"]:
            if w["side"] and w["side"] != side:
                continue
            candidates.append((w["id"], names.get(w["id"]), w["item"], names.get(w["item"]), w["qty"], w["location"]))
    else:
        for c in data["crates"]:
            for b in c["bundles"]:
                candidates.append((c["id"], c["name"], b["item"], b["name"], b["qty"], None))
    for cid, label, iid, item, qty, location in candidates:
        first, second = prices.get(cid), prices.get(iid)
        if not label or not item or not first or not second:
            missing += 1
            continue
        # Quantity is the recorded daily maximum, not current inventory.
        if (first[2] is not None and first[2] < 1) or (second[2] is not None and second[2] < qty):
            missing += 1
            continue
        results.append({
            "container": label, "container_id": cid, "item": item, "item_id": iid,
            "quantity": qty, "container_cost": first[0], "item_cost": second[0]*qty,
            "total": first[0]+second[0]*qty, "location": location,
            "oldest_date": (EPOCH+timedelta(days=min(first[1],second[1]))).isoformat(),
        })
    results.sort(key=lambda r: (r["total"],r["container_id"],r["item_id"]))
    return {"kind":kind,"realm":realm,"max_age":max_age,"evaluated":len(candidates),
            "eligible":len(results),"excluded":missing,
            "rows":results[:20 if kind=="writ" else 10]}


def report(result):
    kind = result["kind"]
    lines = [f"**{kind.title()} check — {result['realm']}**",
             f"Cheapest {len(result['rows'])} of {result['eligible']} priced combinations; {result['excluded']} excluded (missing/stale prices, names or insufficient recorded quantity).",
             f"AH daily lows within {result['max_age']} days; estimated purchase cost, not live quotes or guaranteed stock."]
    for i,r in enumerate(result["rows"],1):
        label = r["container"].split(": ",1)[-1]
        line = (f"{i}. **{money(r['total'])}** | {label} ({money(r['container_cost'])})"
                f" | {r['quantity']}× {r['item']} ({money(r['item_cost'])})")
        if kind == "writ":
            line += f" | {r['location'] or 'Turn-in unknown'}"
        line += f" | {r['oldest_date']}"
        lines.append(line)
    if not result["rows"]:
        lines.append("No eligible combinations. Run a fresh AH scan and /reload, then refresh the database.")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=["writ","crate"])
    parser.add_argument("--db",default="auction_house.db")
    parser.add_argument("--realm",default=os.getenv("MUSK_GPT_AH_SCAN_REALM","PvE Horde"))
    parser.add_argument("--max-age",type=int,default=3)
    parser.add_argument("--no-refresh",action="store_true")
    args=parser.parse_args()
    ah=AuctionHouse(args.db)
    if not args.no_refresh:
        ah.check_local_folder()
    print(report(scan(ah,args.kind,args.realm,args.max_age)))


if __name__ == "__main__":
    main()
