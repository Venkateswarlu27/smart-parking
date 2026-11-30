"""Build data/parking_lots.geojson from your digitized shapefile (standard library only).
Run:  python tools/build_parking_geojson.py"""
import json, math, re, struct
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
SRC = HERE / "data" / "source" / "Export_Output"
M2_PER_CAR = 25  # you traced lot outlines. Use 12.5 instead if you traced painted bays only.

def read_shp(path):
    d, pos, out = path.read_bytes(), 100, []
    while pos < len(d):
        clen, = struct.unpack(">i", d[pos+4:pos+8])
        c, pos = d[pos+8:pos+8+clen*2], pos + 8 + clen*2
        nparts, npts = struct.unpack("<ii", c[36:44])
        parts = list(struct.unpack(f"<{nparts}i", c[44:44+4*nparts])) + [npts]
        o = 44 + 4*nparts
        pts = [struct.unpack("<2d", c[o+16*i:o+16*i+16]) for i in range(npts)]
        out.append(pts[parts[0]:parts[1]])  # outer ring only; Z values are ignored
    return out

def read_dbf(path):
    d = path.read_bytes()
    n, hl, rl = struct.unpack("<IHH", d[4:12])
    fields, p = [], 32
    while d[p] != 0x0D:
        fields.append((d[p:p+11].split(b"\0")[0].decode(), d[p+16]))
        p += 32
    rows = []
    for i in range(n):
        r, o, row = d[hl+i*rl+1:hl+(i+1)*rl], 0, {}
        for nm, ln in fields:
            row[nm] = r[o:o+ln].decode("utf-8", "replace").strip()
            o += ln
        rows.append(row)
    return rows

ACRONYMS = {"dsse": "DSSE", "gc": "GC", "csre": "CSRE", "pc": "PC", "schame": "SCHAME"}

def clean(n):
    n = re.sub(r"\bare$", "area", re.sub(r"\s+", " ", n).strip())
    return " ".join(ACRONYMS.get(w.lower(), w.capitalize()) for w in n.split())

rings, rows = read_shp(SRC.with_suffix(".shp")), read_dbf(SRC.with_suffix(".dbf"))
lat0 = sum(p[1] for r in rings for p in r) / sum(len(r) for r in rings)
kx, ky = 111320 * math.cos(math.radians(lat0)), 110574  # metres per degree (local approximation)
feats, xys = [], []
for i, (ring, row) in enumerate(zip(rings, rows), 1):
    xy = [(x * kx, y * ky) for x, y in ring]
    s = sum(a[0]*b[1] - b[0]*a[1] for a, b in zip(xy, xy[1:])) / 2
    if s < 0:  # GeoJSON wants counter-clockwise outer rings
        ring, xy = ring[::-1], xy[::-1]
    area, k = abs(s), len(ring) - 1
    lon, lat = sum(p[0] for p in ring[:-1]) / k, sum(p[1] for p in ring[:-1]) / k
    cap = max(2, round(area / M2_PER_CAR))
    xys.append(xy)
    feats.append({"type": "Feature", "geometry": {"type": "Polygon", "coordinates": [[[round(x, 7), round(y, 7)] for x, y in ring]]},
                  "properties": {"id": f"L{i:02d}", "name": clean(row["Name"]), "capacity": cap, "area_m2": round(area),
                                 "capacity_basis": f"area / {M2_PER_CAR} m2 per car", "capacity_verified": False,
                                 "parking_type": "surface", "access": "campus", "fee": "",
                                 "lat": round(lat, 7), "lon": round(lon, 7)}})
out = HERE / "data" / "parking_lots.geojson"
out.write_text(json.dumps({"type": "FeatureCollection", "features": feats}, ensure_ascii=False, indent=1), encoding="utf-8")
print(f"wrote {out.name}: {len(feats)} lots, {sum(f['properties']['capacity'] for f in feats)} spaces")
for f in feats:
    p = f["properties"]
    print(f"{p['id']}  {p['area_m2']:>4} m2  cap {p['capacity']:>3}  {p['name']}")
for i in range(len(xys)):
    for j in range(i + 1, len(xys)):
        dm = min(math.dist(a, b) for a in xys[i] for b in xys[j])
        if dm < 25:
            print(f"close: {feats[i]['properties']['id']} and {feats[j]['properties']['id']} are {dm:.0f} m apart")
