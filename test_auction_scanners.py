import tempfile
import unittest
from pathlib import Path
from datetime import date
from contextlib import closing

from auction_house import AuctionHouse, EPOCH
from auction_scanners import scan, report


class ScannerTests(unittest.TestCase):
    def test_crate_quantity_cost_and_realm(self):
        with tempfile.TemporaryDirectory() as tmp:
            ah = AuctionHouse(Path(tmp)/"test.db")
            ah.import_catalog([{"id":2447,"name":"Peacebloom"}])
            day = (date.today()-EPOCH).days
            rows = [
                ("PvE Horde","248682",248682,day,100,100,10),
                ("PvE Horde","2447",2447,day,10,10,100),
                ("PvE Horde","2447",2447,day-1,1,1,100),
                ("PvE Alliance","2447",2447,day,1,1,100),
                ("PvE Horde","765",765,day,1,1,5),
            ]
            with closing(ah.connect()) as db, db:
                db.executemany("INSERT INTO prices VALUES (?,?,?,?,?,?,?)",rows)
            result = scan(ah,"crate")
            self.assertEqual(len(result["rows"]),1)
            self.assertEqual(result["rows"][0]["total"],300)
            self.assertIn("20× Peacebloom",report(result))

    def test_writ_quantity_and_faction(self):
        with tempfile.TemporaryDirectory() as tmp:
            ah = AuctionHouse(Path(tmp)/"test.db")
            ah.import_catalog([{"id":264037,"name":"Craftsman's Writ: Crafted Solid Shot"},
                               {"id":8069,"name":"Crafted Solid Shot"},
                               {"id":264011,"name":"Alliance writ"},
                               {"id":3391,"name":"Potion"}])
            day = (date.today()-EPOCH).days
            with closing(ah.connect()) as db, db:
                db.executemany("INSERT INTO prices VALUES (?,?,?,?,?,?,?)",
                    [("PvE Horde",str(i),i,day,p,p,500)
                     for i,p in [(264037,100),(8069,2),(264011,1),(3391,1)]])
            result=scan(ah,"writ")
            self.assertEqual(len(result["rows"]),1)
            self.assertEqual(result["rows"][0]["total"],500)
            self.assertEqual(result["rows"][0]["quantity"],200)


if __name__ == "__main__":
    unittest.main()
