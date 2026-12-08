#!/usr/bin/env python3
"""SQLite tracker DB for 591 listings.

Tracks every crawled listing so re-runs only pull NEW or CHANGED listings:
a listing is "changed" when its list-card hash (title/price/layout/area/floor/
address/MRT/agent/updated) or its detail data (lat/lng/address/build area)
differs from what is stored. Unchanged listings reuse stored details and skip
the slow BFF detail API call.

Also imports the legacy JSON cache (cache_591_details.json) so earlier crawl
progress is not lost.

The `scans` table tags every run with a `location` code (default 'TPE'), so
the scan history stays attributable once a second location runs against its
own DB file (scrape_591.LOCATIONS: TPE -> listings.db, HSU ->
listings_hsu.db). DBs written before that column existed are migrated with
ALTER TABLE ... DEFAULT 'TPE', so old history reads back as TPE.

Stdlib only (sqlite3). Safe to import while a crawl is running (separate file).

Per-row writes commit once per row (upsert/adopt/touch_seen, the original
API). A scan writes thousands of rows in a row, so the same work is also
available as `upsert_many` / `adopt_many` / `touch_seen_many`, which share
the identical SQL through the private no-commit helpers and commit once per
`chunk` rows instead (WRITE_CHUNK = 500) — chunked, not one transaction for
the whole scan, so the rollback journal stays bounded and readers are only
blocked for one chunk.
"""
from __future__ import annotations
import hashlib
import json
import os
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS listings (
  id TEXT PRIMARY KEY,
  title TEXT, price_raw TEXT, layout TEXT, bedrooms INTEGER,
  area TEXT, build_area REAL, build_area_raw TEXT, floor TEXT,
  address_detail TEXT, district_street TEXT, mrt TEXT, agent TEXT,
  updated TEXT, url TEXT, lat REAL, lng REAL, section INTEGER,
  card_hash TEXT, distance_km REAL,
  first_seen TEXT, last_seen TEXT, last_changed TEXT,
  removed INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS scans (
  scan_id INTEGER PRIMARY KEY AUTOINCREMENT,
  mode TEXT, started TEXT, finished TEXT,
  listed INTEGER, new INTEGER, changed INTEGER,
  removed INTEGER, matched INTEGER,
  location TEXT DEFAULT 'TPE'
);
"""

# Each location runs against its own DB file (TPE: listings.db, HSU:
# listings_hsu.db), so a scan row is always attributable to one center. The
# default keeps DBs written before the multi-location change readable as TPE.
DEFAULT_LOCATION = "TPE"

CARD_FIELDS = ("title", "price_raw", "layout", "area", "floor",
               "district_street", "mrt", "agent")
# NOTE: 'updated' is deliberately excluded: 591 shows relative times
# ("25分鐘內更新") that tick over every few minutes, which would otherwise
# flag nearly every listing as changed on each diff scan. Genuine updates
# (price/layout/title edits) still change the hash via the other fields.


def card_hash(item):
    """Stable hash of list-card fields; change => listing needs detail refetch."""
    blob = "|".join(str(item.get(k, "") or "") for k in CARD_FIELDS)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()


def detail_sig(lat, lng, addr, build_area):
    return json.dumps([lat, lng, addr, build_area], ensure_ascii=False)


def region_of(item):
    """`region` column value for a list card, int-coerced, default 3.

    3 = New Taipei, the default region when a section has no region
    prefix. A missing/blank/garbage region falls back to 3 so a bad card
    can never write a non-int (or NULL) region.
    """
    region = item.get("region", 3)
    try:
        return int(region) if region is not None else 3
    except (TypeError, ValueError):
        return 3


# Rows per commit in the bulk writes below. A scan writes thousands of
# rows; one commit is an fsync (~28ms on this box, ext4) while the SQL
# itself is ~0.02ms, so per-row commits cost ~90s of a 3.2k-row TPE diff
# scan for nothing. The *_many methods amortize the commit over this many
# rows. Chunked rather than one transaction for the whole scan: a single
# write transaction held for the ~6-minute detail phase would block
# readers and grow the rollback journal without bound.
WRITE_CHUNK = 500


class TrackerDB:
    def __init__(self, path="listings.db"):
        self.path = path
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        # region-aware scope migration: older DBs only have section.
        # New scans store (region, section) so Taipei section 6 (Wanhua)
        # does not collide with any New Taipei section 6.
        try:
            cols = [r[1] for r in self.conn.execute("PRAGMA table_info(listings)").fetchall()]
            if "region" not in cols:
                self.conn.execute("ALTER TABLE listings ADD COLUMN region INTEGER")
                self.conn.commit()
        except Exception:
            pass
        # location-aware scan history: older DBs predate the multi-location
        # split, when every scan was a TPE (Banqiao) run — default them to it.
        try:
            cols = [r[1] for r in self.conn.execute("PRAGMA table_info(scans)").fetchall()]
            if "location" not in cols:
                self.conn.execute(
                    "ALTER TABLE scans ADD COLUMN location TEXT DEFAULT '"
                    + DEFAULT_LOCATION + "'")
                self.conn.commit()
        except Exception:
            pass
        self.conn.commit()

    def close(self):
        self.conn.close()

    # ---- maintenance ----
    def clear(self):
        self.conn.execute("DELETE FROM listings")
        self.conn.commit()

    def count(self):
        return self.conn.execute("SELECT COUNT(*) FROM listings").fetchone()[0]

    # ---- reads ----
    def get(self, hid):
        r = self.conn.execute("SELECT * FROM listings WHERE id=?", (hid,)).fetchone()
        return dict(r) if r else None

    # ---- writes ----
    # The public upsert()/adopt()/touch_seen() keep their original
    # signatures and commit immediately, so every existing caller and QA
    # script behaves exactly as before. The real work lives in the
    # private no-commit helpers below, so the SQL and the change-detection
    # logic exist in exactly ONE place; the *_many bulk methods reuse the
    # same helpers and commit once per chunk (see WRITE_CHUNK).
    def _card_params(self, item, lat, lng, addr, build_area, dist, chash, now):
        """Shared column->value list for the listings INSERT and UPDATE.

        Order matches both statements: title..url, lat, lng, section,
        region, card_hash, distance_km, then the timestamp (the INSERT
        reuses it for first_seen/last_seen/last_changed, the UPDATE for
        last_seen). `build_area` is split numeric-vs-raw: a number goes
        to build_area, anything else (e.g. '見使照', '') to
        build_area_raw, so the both-areas filter can still read the raw
        string back.
        """
        is_num = isinstance(build_area, (int, float))
        return [item.get("title", ""), item.get("price_raw", ""),
                item.get("layout", ""), item.get("bedrooms"), item.get("area", ""),
                build_area if is_num else None,
                "" if is_num else (build_area or ""),
                item.get("floor", ""), addr, item.get("district_street", ""),
                item.get("mrt", ""), item.get("agent", ""), item.get("updated", ""),
                item.get("url", ""), lat, lng, item.get("section"),
                region_of(item), chash, dist, now]

    def _upsert_row(self, item, lat, lng, addr, build_area, dist, chash, now):
        """Body of upsert() with no commit. Returns 'new'/'changed'/'same'.

        The change check reads through this same connection, so a row
        written earlier in the current (uncommitted) chunk is visible
        here exactly as it is when callers run upsert() per row.
        """
        row = self.get(item["id"])
        params = self._card_params(item, lat, lng, addr, build_area, dist, chash, now)
        if row is None:
            self.conn.execute(
                """INSERT INTO listings
                (id,title,price_raw,layout,bedrooms,area,build_area,build_area_raw,
                 floor,address_detail,district_street,mrt,agent,updated,url,lat,lng,
                 section,region,card_hash,distance_km,first_seen,last_seen,last_changed,removed)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)""",
                [item["id"]] + params[:-1] + [now, now, now])
            return "new"
        old_sig = detail_sig(row["lat"], row["lng"], row["address_detail"],
                             row["build_area"] if row["build_area"] is not None
                             else row["build_area_raw"])
        changed = (row["card_hash"] != chash) or (old_sig != detail_sig(lat, lng, addr, build_area))
        sql = ("""UPDATE listings SET title=?,price_raw=?,layout=?,bedrooms=?,area=?,
               build_area=?,build_area_raw=?,floor=?,address_detail=?,district_street=?,
               mrt=?,agent=?,updated=?,url=?,lat=?,lng=?,section=?,region=?,card_hash=?,
               distance_km=?,last_seen=?"""
               + (",last_changed=?" if changed else "") + ",removed=0 WHERE id=?")
        out = list(params)
        if changed:
            out.append(now)          # last_changed only moves on a real change
        out.append(item["id"])
        self.conn.execute(sql, out)
        return "changed" if changed else "same"

    def _adopt_row(self, item, lat, lng, addr, build_area, dist, chash, now):
        """Body of adopt() with no commit. Returns 'adopted'."""
        self.conn.execute(
            """UPDATE listings SET title=?,price_raw=?,layout=?,bedrooms=?,area=?,
               build_area=?,build_area_raw=?,floor=?,address_detail=?,district_street=?,
               mrt=?,agent=?,updated=?,url=?,lat=?,lng=?,section=?,region=?,card_hash=?,
               distance_km=?,last_seen=?,removed=0 WHERE id=?""",
            self._card_params(item, lat, lng, addr, build_area, dist, chash, now)
            + [item["id"]])
        return "adopted"

    def _touch_seen_row(self, hid, now, dist=None):
        """Body of touch_seen() with no commit (two UPDATE forms)."""
        if dist is None:
            self.conn.execute("UPDATE listings SET last_seen=?,removed=0 WHERE id=?", (now, hid))
        else:
            self.conn.execute("UPDATE listings SET last_seen=?,distance_km=?,removed=0 WHERE id=?",
                              (now, dist, hid))

    def upsert(self, item, lat, lng, addr, build_area, dist, chash, now):
        """Insert or update a listing. Returns 'new', 'changed' or 'same'."""
        status = self._upsert_row(item, lat, lng, addr, build_area, dist, chash, now)
        self.conn.commit()
        return status

    def upsert_many(self, entries, chunk=WRITE_CHUNK):
        """upsert() for a batch of rows, committing once per `chunk` rows.

        entries: iterable of (item, lat, lng, addr, build_area, dist,
        chash, now) — the same tuple upsert() takes. Returns the
        'new'/'changed'/'same' statuses in INPUT order. Writes, statuses
        and stored content are identical to calling upsert() per entry;
        only the commit is deferred. Duplicate ids inside one chunk are
        applied in input order (the change check reads this connection,
        so it sees the row the previous entry just wrote).
        """
        return self._bulk_many(entries, chunk, self._upsert_row)

    def adopt(self, item, lat, lng, addr, build_area, dist, chash, now):
        """Adopt current list cards + previously cached details as the baseline
        without any API call. Used once for rows migrated from the legacy JSON
        cache (which has coords but no card hash). Keeps first_seen/last_changed
        untouched so adoption is not misreported as a listing change."""
        status = self._adopt_row(item, lat, lng, addr, build_area, dist, chash, now)
        self.conn.commit()
        return status

    def adopt_many(self, entries, chunk=WRITE_CHUNK):
        """adopt() for a batch of rows, committing once per `chunk` rows.

        Same entry shape as upsert_many(); returns 'adopted' per entry in
        input order. Writes identical to calling adopt() per entry.
        """
        return self._bulk_many(entries, chunk, self._adopt_row)

    def touch_seen(self, hid, now, dist=None):
        self._touch_seen_row(hid, now, dist)
        self.conn.commit()

    def touch_seen_many(self, rows, now, chunk=WRITE_CHUNK):
        """touch_seen() for a batch of rows, committing once per `chunk` rows.

        rows: iterable of (hid, dist); dist None uses touch_seen's
        no-distance UPDATE form. One `now` for the batch (a scan stamps
        every row with the same run timestamp). Rows are applied in input
        order within a chunk, so a repeated id ends up with the last
        row's values exactly as per-row calls would.
        """
        chunk = self._chunk_size(chunk)
        buf = []
        for hid, dist in rows:
            buf.append((hid, dist))
            if len(buf) >= chunk:
                self._touch_chunk(buf, now)
                buf = []
        if buf:
            self._touch_chunk(buf, now)

    # ---- bulk-write plumbing ----
    @staticmethod
    def _chunk_size(chunk):
        """`chunk` keyword as a usable row count (None/0 -> default)."""
        try:
            n = int(chunk)
        except (TypeError, ValueError):
            return WRITE_CHUNK
        return max(1, n) if n else WRITE_CHUNK

    def _touch_chunk(self, buf, now):
        """Write one chunk with no intermediate commit, then commit once."""
        for hid, dist in buf:
            self._touch_seen_row(hid, now, dist)
        self.conn.commit()

    def _bulk_many(self, entries, chunk, row_fn):
        """Run row_fn over entries, committing once per `chunk` rows.

        Returns the per-entry statuses in input order. `entries` is
        materialized to a list first (a generator is fine) so the chunk
        boundary lands on the same rows for the whole call, and each
        chunk is committed before the next one starts, bounding the
        rollback journal to one chunk.
        """
        chunk = self._chunk_size(chunk)
        rows = list(entries)
        out = []
        for start in range(0, len(rows), chunk):
            statuses = [row_fn(*e) for e in rows[start:start + chunk]]
            self.conn.commit()
            out.extend(statuses)
        return out

    def mark_removed_not_seen(self, seen_ids, sections):
        """Flag rows in scanned scope that no longer appear. Returns count.

        sections accepts both legacy [26, 38] (assumed region 3) and new
        [(3, 26), (1, 6)] pairs. Legacy rows with NULL region are treated
        as region 3 so old DBs keep working.
        """
        if not sections:
            return 0
        pairs = []
        for s in sections:
            if isinstance(s, (list, tuple)):
                pairs.append((int(s[0]), int(s[1])))
            else:
                pairs.append((3, int(s)))
        conds, params = [], []
        for rg, sc in pairs:
            if rg == 3:
                conds.append("(section=? AND (region=? OR region IS NULL))")
                params += [sc, rg]
            else:
                conds.append("(section=? AND region=?)")
                params += [sc, rg]
        q = ("UPDATE listings SET removed=1 WHERE removed=0 AND ("
             + " OR ".join(conds) + ")")
        if seen_ids:
            seen_ids = list(seen_ids)
            q += f" AND id NOT IN ({','.join('?' * len(seen_ids))})"
            params += seen_ids
        cur = self.conn.execute(q, params)
        self.conn.commit()
        return cur.rowcount

    # ---- export ----
    def active(self):
        rows = self.conn.execute("SELECT * FROM listings WHERE removed=0").fetchall()
        return [dict(r) for r in rows]

    # ---- scans log ----
    def record_scan(self, mode, started, finished, listed, new, changed, removed,
                    matched, location=DEFAULT_LOCATION):
        """Append one scan-summary row, tagged with the location it belongs to.

        One DB file per location (see scrape_591.LOCATIONS), so the tag makes
        the history self-describing and keeps it attributable when the two
        DBs are compared or merged. Defaults to DEFAULT_LOCATION so callers
        written before the multi-location split keep working.
        """
        self.conn.execute(
            "INSERT INTO scans(mode,started,finished,listed,new,changed,removed,"
            "matched,location) VALUES (?,?,?,?,?,?,?,?,?)",
            (mode, started, finished, listed, new, changed, removed, matched,
             location or DEFAULT_LOCATION))
        self.conn.commit()

    def last_scan(self):
        """Most recent scan row as a dict (includes `location`), or None."""
        r = self.conn.execute("SELECT * FROM scans ORDER BY scan_id DESC LIMIT 1").fetchone()
        return dict(r) if r else None

    # ---- migration ----
    def import_cache(self, cache):
        """Import legacy cache_591_details.json {id: {lat,lng,addr(,build_area)}}.

        Card fields are unknown so card_hash is left NULL -> the next diff scan
        refetches each entry's detail exactly once to normalize, then steadies.
        Returns number imported.
        """
        n = 0
        for hid, e in cache.items():
            if self.get(str(hid)) is not None:
                continue
            ba = e.get("build_area", "")
            self.conn.execute(
                """INSERT OR IGNORE INTO listings
                (id,lat,lng,address_detail,build_area,build_area_raw,card_hash,
                 first_seen,last_seen,removed)
                VALUES (?,?,?,?,?,?,?,?,?,0)""",
                (str(hid), e.get("lat"), e.get("lng"), e.get("addr", ""),
                 ba if isinstance(ba, (int, float)) else None,
                 "" if isinstance(ba, (int, float)) else (ba or ""),
                 None, "cache-import", "cache-import"))
            n += 1
        self.conn.commit()
        return n


def import_cache_file(db_path="listings.db", cache_path="cache_591_details.json"):
    if not os.path.exists(cache_path):
        return 0
    with open(cache_path, encoding="utf-8") as f:
        cache = json.load(f)
    db = TrackerDB(db_path)
    try:
        return db.import_cache(cache)
    finally:
        db.close()
