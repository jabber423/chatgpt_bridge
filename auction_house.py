"""Standalone Auctionator v8 importer and price lookup (Python 3.9+)."""
import argparse
import sys
import hashlib
import json
import urllib.request
import os
import re
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

DEFAULT_SOURCE = Path(r'C:\Program Files (x86)\World of Warcraft\_forever_\WTF\Account\JABBER8809\SavedVariables\Auctionator.lua')
EPOCH = date(2020, 1, 1)
LIMIT = 32 * 1024 * 1024
CATALOG_URL = 'https://gblaku.github.io/wow-forever-kb/api/items.json'
CATALOG_LIMIT = 128 * 1024 * 1024
UPLOAD_LIMIT = 8 * 1024 * 1024
MAX_OBSERVATIONS = 250_000
MAX_PRICE = 1_000_000_000  # 100,000 gold
MAX_QUANTITY = 1_000_000
MAX_DB_BYTES = 512 * 1024 * 1024


def default_source():
    return Path(os.environ.get('AUCTIONATOR_FILE') or DEFAULT_SOURCE)


def unescape(raw):
    escapes = {b'n': b'\n', b'r': b'\r', b't': b'\t', b'a': b'\a', b'b': b'\b', b'f': b'\f', b'v': b'\v', b'\\': b'\\', b'"': b'"', b"'": b"'"}
    def replace(m):
        x = m.group(1)
        if x.isdigit():
            return bytes([int(x)])
        if x not in escapes:
            raise ValueError('Unsupported Lua escape')
        return escapes[x]
    return re.sub(rb'\\([0-9]{1,3}|.)', replace, raw, flags=re.S)


class CBOR:
    """Restricted decoder for definite-length CBOR maps, arrays, bytes and integers."""
    def __init__(self, data):
        self.data, self.pos = data, 0
        self.nodes = 0

    def take(self, n):
        if n > len(self.data) - self.pos:
            raise ValueError('Truncated CBOR')
        out = self.data[self.pos:self.pos+n]
        self.pos += n
        return out

    def read(self, depth=0):
        self.nodes += 1
        if self.nodes > 2_000_000:
            raise ValueError('CBOR node limit')
        if depth > 24:
            raise ValueError('CBOR nesting limit')
        b = self.take(1)[0]
        kind, n = b >> 5, b & 31
        if n in (24, 25, 26, 27):
            n = int.from_bytes(self.take(1 << (n-24)), 'big')
        elif n >= 28:
            raise ValueError('Unsupported CBOR length')
        if kind == 0: return n
        if kind == 1: return -1-n
        if kind == 2: return self.take(n)
        if kind == 3: return self.take(n).decode('utf-8')
        if kind in (4, 5):
            if n > 250_000 or n > len(self.data)-self.pos:
                raise ValueError('Invalid CBOR container size')
            if kind == 4: return [self.read(depth+1) for _ in range(n)]
            return {self.read(depth+1): self.read(depth+1) for _ in range(n)}
        if kind == 7 and n in (20, 21, 22): return {20:False,21:True,22:None}[n]
        raise ValueError('Unsupported CBOR type')


def decode(data):
    section = re.search(rb'^AUCTIONATOR_PRICE_DATABASE\s*=\s*\{(.*?)(?=^\w+\s*=|\Z)', data, re.M|re.S)
    if not section or not re.search(rb'\["__dbversion"\]\s*=\s*8\s*,', section[1]):
        raise ValueError('Expected Auctionator price database version 8')
    pattern = rb'\["([^"\r\n]+)"\]\s*=\s*\{\s*((?:"(?:[^"\\]|\\.)*"\s*,\s*)+)\["serialized"\]\s*=\s*true\s*,?\s*\}'
    realms = list(re.finditer(pattern, section[1], re.S))
    if not realms: raise ValueError('No serialized realm data')
    for realm in realms:
        name = realm[1].decode('utf-8')
        parts = re.findall(rb'"((?:[^"\\]|\\.)*)"', realm[2], re.S)
        for part in parts:
            reader = CBOR(unescape(part))
            obj = reader.read()
            if reader.pos != len(reader.data) or not isinstance(obj, dict):
                raise ValueError('Unexpected CBOR chunk')
            for key, value in obj.items():
                if isinstance(key, bytes): key = key.decode('ascii')
                if not isinstance(key, str) or not re.fullmatch(r'(?:gr?:)?\d+(?::\d+)*', key): continue
                item_id = int(key.split(':')[1] if ':' in key and key.startswith('g') else key.split(':')[0])
                if not isinstance(value, dict): raise ValueError('Invalid item data')
                def field(k):
                    v = value.get(k.encode(), value.get(k, {}))
                    return {(x.decode() if isinstance(x,bytes) else str(x)): y for x,y in v.items()} if isinstance(v,dict) else {}
                highs, lows, amounts = field('h'), field('l'), field('a')
                for day, high in highs.items():
                    low = lows.get(day, high)
                    qty = amounts.get(day)
                    if not day.isdigit() or not isinstance(low,int) or not isinstance(high,int) or not 0 <= low <= high: raise ValueError('Invalid price history')
                    yield name, key, item_id, int(day), low, high, qty


def normalize(name):
    return ''.join(c for c in name.casefold() if c.isalnum())


def money(copper):
    return f'{copper//10000}g {copper//100%100:02d}s {copper%100:02d}c'


class AuctionHouse:
    def __init__(self, db_path='auction_house.db', source=None):
        self.db_path = Path(db_path)
        self.source = Path(source) if source is not None else None
        with closing(self.connect()) as db, db:
            db.executescript('''CREATE TABLE IF NOT EXISTS imports (hash TEXT PRIMARY KEY, size INTEGER NOT NULL, imported_at TEXT DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE IF NOT EXISTS prices (realm TEXT NOT NULL, item_key TEXT NOT NULL, item_id INTEGER NOT NULL, day INTEGER NOT NULL, low INTEGER NOT NULL, high INTEGER NOT NULL, quantity INTEGER, PRIMARY KEY(realm,item_key,day));
            CREATE INDEX IF NOT EXISTS prices_item ON prices(item_id,day);
            CREATE TABLE IF NOT EXISTS items (item_id INTEGER PRIMARY KEY, name TEXT NOT NULL, normalized TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS items_normalized ON items(normalized);
            CREATE TABLE IF NOT EXISTS catalog_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS upload_audit (id INTEGER PRIMARY KEY, hash TEXT NOT NULL, contributor_id TEXT NOT NULL, status TEXT NOT NULL, observations INTEGER NOT NULL, recorded_at TEXT DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE IF NOT EXISTS upload_baseline (realm TEXT, item_key TEXT, day INTEGER, existed INTEGER NOT NULL, low INTEGER, high INTEGER, quantity INTEGER, PRIMARY KEY(realm,item_key,day));
            CREATE TABLE IF NOT EXISTS upload_observations (hash TEXT, realm TEXT, item_key TEXT, item_id INTEGER, day INTEGER, low INTEGER, high INTEGER, quantity INTEGER, PRIMARY KEY(hash,realm,item_key,day));
            CREATE INDEX IF NOT EXISTS upload_observation_key ON upload_observations(realm,item_key,day);''')

    def connect(self):
        db = sqlite3.connect(self.db_path, timeout=30)
        db.row_factory = sqlite3.Row
        return db

    def check_local_folder(self):
        source = self.source or default_source()
        if source is None or not source.exists(): return {'status':'missing', 'path':str(source or DEFAULT_SOURCE)}
        return self.import_file(source)

    def import_file(self, path):
        path = Path(path)
        before = path.stat()
        with path.open('rb') as f: data = f.read(LIMIT+1)
        after = path.stat()
        if len(data)>LIMIT: raise ValueError('File exceeds size limit')
        if (before.st_size,before.st_mtime_ns)!=(after.st_size,after.st_mtime_ns): raise ValueError('File changed during read; retry after /reload')
        return self.import_bytes(data)

    def import_bytes(self, data, contributor_id=None):
        remote = contributor_id is not None
        if len(data) > (UPLOAD_LIMIT if remote else LIMIT):
            raise ValueError('File exceeds size limit')
        digest = hashlib.sha256(data).hexdigest()
        with closing(self.connect()) as db, db:
            page_size = db.execute('PRAGMA page_size').fetchone()[0]
            if db.execute('PRAGMA page_count').fetchone()[0] > MAX_DB_BYTES // page_size:
                raise ValueError('Database storage limit exceeded')
            db.execute(f'PRAGMA max_page_count={MAX_DB_BYTES // page_size}')
            db.execute('BEGIN IMMEDIATE')
            def audit(status, count):
                if remote:
                    db.execute('INSERT INTO upload_audit(hash,contributor_id,status,observations) VALUES (?,?,?,?)',
                               (digest, str(contributor_id), status, count))
            if db.execute('SELECT 1 FROM imports WHERE hash=?',(digest,)).fetchone():
                audit('unchanged', 0)
                return {'status':'unchanged','sha256':digest,'observations':0}
            allowed = {v.strip() for v in os.getenv('AUCTIONATOR_ALLOWED_REALMS','PvE Horde').split(',') if v.strip()}
            today = (date.today()-EPOCH).days
            catalog = {r[0] for r in db.execute('SELECT item_id FROM items')} if remote else set()
            if remote and not catalog:
                raise ValueError('Item catalog must be populated before accepting uploads')
            count = 0
            skipped = 0
            for row in decode(data):
                realm,key,iid,day,low,high,qty = row
                count += 1
                if count > MAX_OBSERVATIONS:
                    raise ValueError('Observation limit exceeded')
                if (len(realm)>100 or len(key)>80 or type(iid) is not int or not 0<iid<=10_000_000
                    or type(day) is not int or not 0<=day<=today+2
                    or type(low) is not int or type(high) is not int or not 0<=low<=high<=MAX_PRICE
                    or (qty is not None and (type(qty) is not int or not 0<=qty<=MAX_QUANTITY))):
                    raise ValueError('Invalid observation bounds')
                if remote and (realm not in allowed or day<today-30 or iid not in catalog):
                    skipped += 1
                    continue
                if remote:
                    db.execute('''INSERT OR IGNORE INTO upload_baseline
                        SELECT ?,?,?,CASE WHEN p.item_key IS NULL THEN 0 ELSE 1 END,p.low,p.high,p.quantity
                        FROM (SELECT 1) LEFT JOIN prices p ON p.realm=? AND p.item_key=? AND p.day=?''',
                        (realm,key,day,realm,key,day))
                    db.execute('''INSERT INTO upload_observations VALUES (?,?,?,?,?,?,?,?)
                        ON CONFLICT(hash,realm,item_key,day) DO UPDATE SET
                        low=min(low,excluded.low),high=max(high,excluded.high),
                        quantity=coalesce(max(quantity,excluded.quantity),quantity,excluded.quantity)''',
                        (digest,*row))
                else:
                    # Preserve independently imported local prices as a trusted baseline.
                    db.execute('''UPDATE upload_baseline SET existed=1,
                        low=coalesce(min(low,?),?),high=coalesce(max(high,?),?),
                        quantity=coalesce(max(quantity,?),quantity,?)
                        WHERE realm=? AND item_key=? AND day=?''',
                        (low,low,high,high,qty,qty,realm,key,day))
                db.execute('''INSERT INTO prices VALUES (?,?,?,?,?,?,?) ON CONFLICT(realm,item_key,day) DO UPDATE SET low=min(low,excluded.low), high=max(high,excluded.high), quantity=coalesce(max(quantity,excluded.quantity),quantity,excluded.quantity)''',row)
            if count == skipped:
                raise ValueError('No eligible price observations decoded')
            db.execute('INSERT INTO imports(hash,size) VALUES (?,?)',(digest,len(data)))
            audit('imported', count-skipped)
            return {'status':'imported','sha256':digest,'observations':count-skipped,'skipped':skipped}

    def rollback_upload(self, digest):
        if not re.fullmatch(r'[0-9a-f]{64}', digest):
            raise ValueError('Expected SHA-256 hash')
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            keys = db.execute('SELECT realm,item_key,day,item_id FROM upload_observations WHERE hash=?',(digest,)).fetchall()
            if not keys:
                raise ValueError('No reversible upload found')
            db.execute('DELETE FROM upload_observations WHERE hash=?',(digest,))
            for realm,key,day,iid in keys:
                args=(realm,key,day)
                base=db.execute('SELECT existed,low,high,quantity FROM upload_baseline WHERE realm=? AND item_key=? AND day=?',args).fetchone()
                remaining=db.execute('SELECT count(*),min(low),max(high),max(quantity) FROM upload_observations WHERE realm=? AND item_key=? AND day=?',args).fetchone()
                if base is None:
                    raise ValueError('Missing rollback baseline')
                values=[tuple(base[1:])] if base[0] else []
                if remaining[0]: values.append(tuple(remaining[1:]))
                if values:
                    quantities=[v[2] for v in values if v[2] is not None]
                    db.execute('UPDATE prices SET low=?,high=?,quantity=? WHERE realm=? AND item_key=? AND day=?',
                               (min(v[0] for v in values),max(v[1] for v in values),max(quantities) if quantities else None,*args))
                else:
                    db.execute('DELETE FROM prices WHERE realm=? AND item_key=? AND day=?',args)
                if not remaining[0]:
                    db.execute('DELETE FROM upload_baseline WHERE realm=? AND item_key=? AND day=?',args)
            # Retain the original hash to prevent accidental re-import.
            db.execute("INSERT INTO upload_audit(hash,contributor_id,status,observations) VALUES (?, 'local-admin','rolled_back',?)",(digest,len(keys)))
            return {'status':'rolled_back','observations':len(keys)}

    def import_catalog(self, records, source='local'):
        if not isinstance(records, list):
            raise ValueError('Expected a JSON array of item records')
        rows = {}
        for record in records:
            if not isinstance(record, dict):
                raise ValueError('Invalid catalog record')
            iid, name = record.get('id'), record.get('name')
            if type(iid) is not int or iid <= 0 or not isinstance(name, str) or not normalize(name):
                continue
            rows[iid] = (iid, name, normalize(name))
        if not rows:
            raise ValueError('No valid item names in catalog')
        with closing(self.connect()) as db, db:
            db.executemany('INSERT INTO items VALUES (?,?,?) ON CONFLICT(item_id) DO UPDATE SET name=excluded.name, normalized=excluded.normalized', rows.values())
            db.execute("INSERT OR REPLACE INTO catalog_metadata VALUES ('source',?)", (source,))
            db.execute("INSERT OR REPLACE INTO catalog_metadata VALUES ('updated_at',CURRENT_TIMESTAMP)")
        return {'status':'catalog_imported','items':len(rows),'source':source}

    def refresh_catalog(self, path=None):
        if path is None:
            req = urllib.request.Request(CATALOG_URL, headers={'User-Agent':'MuskGPT-AuctionHouse/1.0'})
            with urllib.request.urlopen(req, timeout=60) as response:
                data = response.read(CATALOG_LIMIT+1)
            source = CATALOG_URL
        else:
            with Path(path).open('rb') as f:
                data = f.read(CATALOG_LIMIT+1)
            source = str(path)
        if len(data) > CATALOG_LIMIT:
            raise ValueError('Catalog exceeds size limit')
        return self.import_catalog(json.loads(data), source)

    def ensure_catalog(self):
        with closing(self.connect()) as db:
            populated = db.execute('SELECT 1 FROM items LIMIT 1').fetchone()
        if not populated:
            return self.refresh_catalog()
        return {'status':'catalog_cached'}

    def find_items(self, name):
        needle = normalize(name)
        if not needle:
            raise ValueError('Empty item name')
        self.ensure_catalog()
        with closing(self.connect()) as db:
            rows = db.execute('SELECT item_id,name FROM items WHERE normalized=? ORDER BY item_id', (needle,)).fetchall()
            if not rows:
                rows = db.execute('SELECT item_id,name FROM items WHERE normalized LIKE ? ORDER BY name,item_id LIMIT 30', ('%'+needle+'%',)).fetchall()
            return [(r[0],r[1]) for r in rows]

    def price_check(self, item_name=None, item_id=None, realm=None):
        items=[(item_id,None)] if item_id is not None else self.find_items(item_name)
        out=[]
        with closing(self.connect()) as db:
            for iid,name in items:
                if name is None:
                    known = db.execute('SELECT name FROM items WHERE item_id=?',(iid,)).fetchone()
                    name = known[0] if known else None
                rows=db.execute('''SELECT p.* FROM prices p WHERE item_id=? AND (? IS NULL OR realm=?) AND day=(SELECT max(day) FROM prices WHERE realm=p.realm AND item_key=p.item_key) ORDER BY day DESC,low''',(iid,realm,realm))
                for row in rows:
                    r=dict(row); r['name']=name; r['date']=(EPOCH+timedelta(days=r['day'])).isoformat(); out.append(r)
        return out


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--source',type=Path)
    p.add_argument('--db',default='auction_house.db')
    p.add_argument('--refresh-catalog',action='store_true')
    p.add_argument('--catalog-file',type=Path,help='Import a local items.json instead of downloading')
    g=p.add_mutually_exclusive_group(); g.add_argument('--item-name'); g.add_argument('--item-id',type=int)
    p.add_argument('--realm'); p.add_argument('--no-refresh',action='store_true')
    p.add_argument('--upload-worker', metavar='DISCORD_USER_ID')
    p.add_argument('--rollback-upload')
    args=p.parse_args()
    try:
        ah=AuctionHouse(args.db,args.source)
        if args.upload_worker is not None:
            if not re.fullmatch(r'[0-9]{1,20}', args.upload_worker):
                raise ValueError('Invalid contributor ID')
            print(json.dumps(ah.import_bytes(sys.stdin.buffer.read(UPLOAD_LIMIT+1), contributor_id=args.upload_worker)))
            return
        if args.rollback_upload:
            print(ah.rollback_upload(args.rollback_upload))
            return
        if args.refresh_catalog or args.catalog_file:
            print(ah.refresh_catalog(args.catalog_file))
        if not args.no_refresh: print(ah.check_local_folder())
        if args.item_name or args.item_id is not None:
            rows=ah.price_check(args.item_name,args.item_id,args.realm)
            if not rows: print('No matching price observations.')
            for r in rows: print(f"{r['name'] or r['item_id']} [{r['item_key']}] | {r['realm']} | {r['date']} | low {money(r['low'])} | high {money(r['high'])} | max listed {r['quantity']}")
    except (OSError,ValueError,sqlite3.Error) as e: p.exit(1,f'Error: {e}\n')

if __name__=='__main__': main()
