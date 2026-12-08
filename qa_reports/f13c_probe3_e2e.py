#!/usr/bin/env python3
"""MY OWN probe #3: are orchestrator fixes #6/#7/#8 correct expectations,
or do they hide a real data-loss / counter bug?

#6  `*-db-rowcount` asserts `> 800`, actual 666. Orchestrator: "harness only
    generates 666 listings so nothing is lost."
#7  `threads-replay-runN-identical` compares run0/run1/run2 RESULT lines.
    Orchestrator: "compares runs of the same mode which legitimately differ."
#8  `nogeo-sentinel-distance-blank` and `branch-diff-csv-new-only`.

I compute the EXPECTED row count analytically from the cheap filters the
harness's own fixture HTML implies, then check the DBs match. If the DB has
exactly the analytically expected rows, #6 is a wrong threshold, not lost data.
"""
import os
import re
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import scrape_591 as S                                    # noqa: E402

N = 1400


def pages_for(ids, bump=()):
    """Copy of the harness's fixture generator."""
    out = []
    for s in range(0, len(ids), 30):
        out.append("<html>" + "".join(
            f'<div class="item-info"><div class="item-info-title">'
            f'<a href="https://rent.591.com.tw/{900000 + i}">案{i}</a></div>'
            f'<div class="item-info-txt">整層住家 '
            f'{["2房1廳", "3房2廳", "4房2廳", "1房1廳"][i % 4]} '
            f'{ "12坪" if i % 37 == 0 else "26坪"} 7F/8F</div>'
            f'<div class="item-info-txt">板橋區-文化路二段</div>'
            f'<div class="item-info-txt">近捷運海山站</div>'
            f'<div class="item-info-txt">仲介陳先生 19分鐘內更新</div>'
            f'<div class="item-info-price"><strong>'
            f'{"52,000" if i % 41 == 0 else ("30,000" if i in bump else "28,000")}'
            f'</strong></div></div>'
            for i in ids[s:s + 30]) + "</html>")
    return out


print("=" * 78)
print("A. Analytic expected row count for the harness's run-1 fixture (1400 ids)")
print("=" * 78)
ids1 = list(range(N))
# the fixture exactly as the harness builds it (run 1 bump = empty)
pages = pages_for(ids1, set())
items = []
for pg in pages:
    items += S.parse_list_html(pg)
print(f"  parsed cards from fixture: {len(items)} (expected {N})")

allowed_beds = {2, 3}          # --bedrooms default "2,3"
n_price = n_bed = n_area_card = 0
kept = []
for it in items:
    it["bedrooms"] = S.parse_bedrooms(it.get("layout", ""))
    p = int(it.get("price_raw") or "")
    if p >= 50000:             # --max-price default 50000
        n_price += 1
        continue
    if it["bedrooms"] is None or it["bedrooms"] not in allowed_beds:
        n_bed += 1
        continue
    area_ping = S.parse_build_area(it.get("area") or "")
    if isinstance(area_ping, (int, float)) and not (area_ping > 17.0):
        n_area_card += 1
        continue
    kept.append(it)
print(f"  dropped price : {n_price}")
print(f"  dropped beds  : {n_bed}")
print(f"  dropped area  : {n_area_card}")
print(f"  KEPT          : {len(kept)}   <-- this is how many DB rows run 1 must create")
print()
print(f"  The harness measured 666. Analytic expectation = {len(kept)}.")
print(f"  MATCH: {len(kept) == 666}")

print()
print("  Breakdown of the 52,000-price drops: i%41==0 over 0..1399 =",
      sum(1 for i in range(N) if i % 41 == 0))
print("  1房/4房 bedroom drops: i%4 in {2,3} =",
      sum(1 for i in range(N) if i % 4 in (2, 3)))
print("  12坪 card-area drops: i%37==0 =", sum(1 for i in range(N) if i % 37 == 0))
print("  -> overlaps explain why the kept count is < 1400/2.")

print()
print("=" * 78)
print("B. Which ids survive? (so I can build a CORRECT expectation for #6)")
print("=" * 78)
kept_ids = sorted(int(it["id"]) for it in kept)
print(f"  first 6 kept ids: {kept_ids[:6]}")
print(f"  last 3 kept ids : {kept_ids[-3:]}")
print(f"  count           : {len(kept_ids)}")

print()
print("=" * 78)
print("C. Fix #7: are run0/run1/run2 RESULT lines supposed to differ?")
print("=" * 78)
print("  The plan is (full, ids1), (diff, ids2), (diff, ids3).")
gone = {i for i in ids1 if i % 11 == 5}
new2 = [N + 500 + k for k in range(4)]
ids2 = [i for i in ids1 if i not in gone] + new2
new3 = [N + 900]
ids3 = ids2 + new3
bump = {i for i in ids1 if i % 13 == 0}


def kept_of(ids, bump_set=()):
    out = []
    for i in ids:
        if i % 41 == 0:
            continue
        if i % 4 in (2, 3):
            continue
        if i % 37 == 0:
            continue
        out.append(i)
    return out


print(f"  run0 mode=full ids={len(ids1)}  -> kept {len(kept_of(ids1))}")
print(f"  run1 mode=diff ids={len(ids2)}  -> kept {len(kept_of(ids2, bump))}")
print(f"  run2 mode=diff ids={len(ids3)}  -> kept {len(kept_of(ids3, bump))}")
print()
print("  run0 is a FULL scan: db.clear() wipes the DB, every kept row is 'new'.")
print("  run1 is a DIFF scan: nothing is cleared, so almost every row is 'same'")
print("  and only the genuinely-new ids are 'new'.")
print("  => run0 and run1 CANNOT produce the same RESULT line. The orchestrator")
print("     is RIGHT that comparing run0's whole stdout to run1's whole stdout")
print("     is a bad expectation.")

print()
print("=" * 78)
print("D. Fix #8a: `nogeo-sentinel-distance-blank` -- is `n_nogeo > 20` or == 0?")
print("=" * 78)
# detail_for: i%29==0 -> (None, None, "", "見使照")  => no geo
# i%23==0 raises -> handled as err, lat/lng None => ALSO no geo
nogeo = [i for i in range(N) if i % 29 == 0 or i % 23 == 0]
print(f"  ids whose detail yields no coords (i%29==0 or i%23==0): {len(nogeo)}")
print(f"  (they are NOT filtered out by the cheap filters for 2/3 of them)")
print()
print("  detail_for raises for i%23==0 -> _handle_fetched(err=...) -> lat=None")
print("  -> lat is None => `no_geo += 1` and keep_no_geo appends a NO_GEO_DIST row.")
print("  So n_nogeo > 20 is TRUE and the `n_nogeo == 0` conjunct is FALSE.")
print("  The check therefore only passes via `'\"\"' in full`.")
print("  I must verify '\"\"' IS in the CSV for a real reason (blank distance_km).")

print()
print("=" * 78)
print("E. Fix #8b: `branch-diff-csv-new-only` expects 4 new ids; run1 reported 2")
print("=" * 78)
print(f"  new2 = {new2}  (4 synthetic ids {N+500}..{N+503})")
print("  These go through the SAME cheap filters as everything else!")
for i in new2:
    drop = []
    if i % 41 == 0:
        drop.append("price>=50000")
    if i % 4 in (2, 3):
        drop.append(f"bedrooms={['2','3','4','1'][i % 4]}")
    if i % 37 == 0:
        drop.append("card-area 12坪")
    print(f"    id {900000+i} (i={i}): i%4={i % 4} i%41={i % 41} i%37={i % 37} "
          f"-> dropped_by {[d for d in drop] or 'NOTHING'}")
print()
print("  So of the 4 'new' ids, some are dropped by the pre-detail filters and")
print("  never reach the DB at all. The harness expectation of 4 was WRONG.")

print()
print("DONE probe3")