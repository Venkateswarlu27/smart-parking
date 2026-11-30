import asyncio, hashlib, heapq, json, logging, math, os, ssl, time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional
import certifi, httpx
from dotenv import dotenv_values, load_dotenv
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

log = logging.getLogger("uvicorn.error")
HERE = Path(__file__).parent
load_dotenv(HERE / ".env")
TOMTOM, KEY_SRC = "", "not found"
for _n in (".env", ".env.example"):  # also accept a key pasted into .env.example by mistake
    _v = (dotenv_values(HERE / _n).get("TOMTOM_API_KEY") or "").strip().strip("\"'")
    if _v:
        TOMTOM, KEY_SRC = _v, _n
        break
TOMTOM = TOMTOM or os.getenv("TOMTOM_API_KEY", "").strip()
UA = {"User-Agent": os.getenv("APP_USER_AGENT", "smart-parking-student-project/1.0")}
SSL = ssl.create_default_context(cafile=certifi.where())
BASE = {"driving": "https://router.project-osrm.org", "foot": "https://routing.openstreetmap.de/routed-foot"}
OVERPASS = ["https://overpass-api.de/api/interpreter", "https://overpass.kumi.systems/api/interpreter",
            "https://overpass.private.coffee/api/interpreter", "https://overpass.openstreetmap.fr/api/interpreter"]
BAD_ACCESS = {"private", "customers", "permit", "no", "delivery"}
HOURLY = [1,1,1,1,1,1.1,1.3,1.7,2.0,1.9,1.5,1.3,1.3,1.2,1.1,1.2,1.5,1.9,2.1,1.9,1.5,1.2,1.1,1]  # traffic multiplier
OCC = [.15,.1,.1,.1,.1,.15,.25,.45,.7,.8,.75,.7,.75,.7,.65,.65,.7,.8,.85,.75,.6,.45,.3,.2]        # simulated occupancy
cache, http, sem = {}, None, None

@asynccontextmanager
async def lifespan(app):
    global http, sem
    http = httpx.AsyncClient(verify=SSL, headers=UA, timeout=20, follow_redirects=True)  # one shared client = connection reuse
    sem = asyncio.Semaphore(4)
    log.info("TomTom key: %s", f"loaded from {KEY_SRC}" if TOMTOM else "NOT FOUND (static traffic only)")
    yield
    await http.aclose()

app = FastAPI(title="Smart Parking Finder", lifespan=lifespan)

def cached(key, ttl):
    v = cache.get(key)
    return v[1] if v and time.time() - v[0] < ttl else None

def put(key, v):
    cache[key] = (time.time(), v)
    return v

def congestion(hour, weekend):
    return 1 + (HOURLY[hour] - 1) * (0.6 if weekend else 1)

def haversine(la1, lo1, la2, lo2):
    p = math.pi / 180
    a = math.sin((la2-la1)*p/2)**2 + math.cos(la1*p)*math.cos(la2*p)*math.sin((lo2-lo1)*p/2)**2
    return 12742000 * math.asin(math.sqrt(a))

# ---------- Parking lots: your digitized campus layer ----------
def load_lots():
    gj = json.loads((HERE / "data" / "parking_lots.geojson").read_text(encoding="utf-8"))
    return [dict(id=p["id"], name=p["name"], named=True, lat=p["lat"], lon=p["lon"], capacity=p["capacity"],
                 estimated=not p.get("capacity_verified", False)) for p in (f["properties"] for f in gj["features"])]

LOTS = load_lots()

async def parking_lots(lat, lon, r):
    return [l for l in LOTS if haversine(l["lat"], l["lon"], lat, lon) <= r], False

def usable(lots):
    return lots

def free_spaces(l, hour):
    n = int(hashlib.md5(str(l["id"]).encode()).hexdigest()[:6], 16)
    occ = min(.98, max(.03, OCC[hour] + (n % 40 - 20) / 100 + ((n >> 8) % 7 - 3) / 100))
    return round(l["capacity"] * (1 - occ))

# ---------- Routing ----------
async def table(mode, pts, src, dst):
    """One OSRM table call gives all drive/walk times and distances at once (instead of one call per lot)."""
    key = ("tb", mode, tuple((round(a, 5), round(b, 5)) for a, b in pts), tuple(src), tuple(dst))
    if (v := cached(key, 3600)) is not None:
        return v
    try:
        coords = ";".join(f"{lo},{la}" for la, lo in pts)
        async with sem:
            j = (await http.get(f"{BASE[mode]}/table/v1/{mode}/{coords}", params={
                "sources": ";".join(map(str, src)), "destinations": ";".join(map(str, dst)),
                "annotations": "duration,distance"})).json()
        return put(key, (j["durations"], j.get("distances")))
    except Exception as ex:
        log.warning("%s table failed, using estimates: %r", mode, ex)

def cell(m, k, i, j, a, b, spd):
    try:
        v = m[k][i][j]
        if v is not None:
            return v
    except Exception:
        pass
    d = haversine(*a, *b) * 1.3
    return d / spd if k == 0 else d

async def osrm_route(mode, a, b):
    try:
        async with sem:
            r = (await http.get(f"{BASE[mode]}/route/v1/{mode}/{a[1]},{a[0]};{b[1]},{b[0]}",
                                params={"overview": "full", "geometries": "geojson"})).json()["routes"][0]
        return [[y, x] for x, y in r["geometry"]["coordinates"]]
    except Exception as ex:
        log.warning("%s route failed, drawing straight line: %r", mode, ex)
        return [list(a), list(b)]

async def tomtom(a, b):
    key = ("tt", round(a[0], 4), round(a[1], 4), round(b[0], 5), round(b[1], 5))
    if (v := cached(key, 300)) is not None:
        return v
    r = await http.get(f"https://api.tomtom.com/routing/1/calculateRoute/{a[0]},{a[1]}:{b[0]},{b[1]}/json",
                       params={"traffic": "true", "travelMode": "car", "routeType": "fastest", "key": TOMTOM})
    if r.status_code != 200:
        raise RuntimeError(f"TomTom HTTP {r.status_code}: {r.text[:150]}")
    rt = r.json()["routes"][0]
    pts = [[p["latitude"], p["longitude"]] for p in rt["legs"][0]["points"]]
    return put(key, dict(time=rt["summary"]["travelTimeInSeconds"], delay=rt["summary"]["trafficDelayInSeconds"],
                         path=pts[::max(1, len(pts) // 500)]))

async def paths(o, p, d, live):
    key = ("path",) + tuple(round(x, 5) for x in (*o, *p, *d)) + (bool(live and TOMTOM),)
    if (v := cached(key, 900)) is not None:
        return v
    async def drive():
        if live and TOMTOM:
            try:
                return (await tomtom(o, p))["path"]
            except Exception as ex:
                log.warning("TomTom path failed: %r", ex)
        return await osrm_route("driving", o, p)
    return put(key, tuple(await asyncio.gather(drive(), osrm_route("foot", p, d))))

# ---------- Dijkstra over a small multimodal graph:  O --drive--> lot --walk--> D ----------
def dijkstra(g, s, t):
    pq, seen = [(0, s, [s])], set()
    while pq:
        c, u, p = heapq.heappop(pq)
        if u == t:
            return c, p
        if u in seen:
            continue
        seen.add(u)
        for v, w in g.get(u, {}).items():
            if v not in seen:
                heapq.heappush(pq, (c + w, v, p + [v]))

def rank(res, w):
    """Edge cost = weighted, normalised criteria. Repeated Dijkstra (removing each winner) yields the ranking."""
    mx = lambda k: max(r[k] for r in res) or 1
    md, mw, mc = mx("drive_s"), mx("walk_m"), mx("delay_s")
    g, by, out = {"O": {}}, {r["id"]: r for r in res}, []
    for r in res:
        g["O"][r["id"]] = (w["drive"] * r["drive_s"] / md + w["cong"] * r["delay_s"] / mc
                           + w["avail"] * (1 - r["free"] / r["capacity"]))
        g[r["id"]] = {"D": w["walk"] * r["walk_m"] / mw}
    while g["O"]:
        hit = dijkstra(g, "O", "D")
        if not hit:
            break
        r = by[hit[1][1]]
        r["score"] = hit[0]
        out.append(r)
        del g["O"][hit[1][1]]
    return out

# ---------- API ----------
class Req(BaseModel):
    origin: list[float]
    dest: list[float]
    hour: int = 8
    weekend: bool = False
    live: bool = False
    radius: int = 600
    w: dict = {"drive": .3, "walk": .3, "avail": .25, "cong": .15}

@app.get("/api/lots")
def lots_geojson():
    return json.loads((HERE / "data" / "parking_lots.geojson").read_text(encoding="utf-8"))

@app.get("/api/status")
def status():
    return {"tomtom": bool(TOMTOM), "key_source": KEY_SRC}

@app.get("/api/suggest")
async def suggest(q: str, lat: Optional[float] = None, lon: Optional[float] = None):
    """Search-as-you-type via Photon (OSM data), biased toward a point so nearby places come first."""
    q = q.strip()
    if len(q) < 2:
        return []
    key = ("sug", q.lower(), round(lat or 0, 2), round(lon or 0, 2))
    if (v := cached(key, 3600)) is not None:
        return v
    params = {"q": q, "limit": 6, "lang": "en"}
    if lat is not None and lon is not None:
        params.update(lat=lat, lon=lon, zoom=12, location_bias_scale=0.1)
    try:
        feats = (await http.get("https://photon.komoot.io/api/", params=params, timeout=8)).json()["features"]
        out = []
        for f in feats:
            p, (x, y) = f["properties"], f["geometry"]["coordinates"]
            parts = []
            for s in (p.get("name"), p.get("street"), p.get("district") or p.get("locality"), p.get("city"), p.get("state")):
                if s and s not in parts:
                    parts.append(s)
            out.append({"name": ", ".join(parts), "lat": y, "lon": x,
                        "km": round(haversine(lat, lon, y, x) / 1000, 1) if lat is not None else None})
    except Exception as ex:
        log.warning("Photon failed, using Nominatim: %r", ex)
        rows = (await http.get("https://nominatim.openstreetmap.org/search",
                               params={"q": q, "format": "json", "limit": 5})).json()
        out = [{"name": x["display_name"], "lat": float(x["lat"]), "lon": float(x["lon"]), "km": None} for x in rows]
    return put(key, out)

@app.get("/api/path")
async def path(olat: float, olon: float, lat: float, lon: float, dlat: float, dlon: float, live: bool = False):
    dp, wp = await paths((olat, olon), (lat, lon), (dlat, dlon), live)
    return {"drive_path": dp, "walk_path": wp}

@app.post("/api/recommend")
async def recommend(q: Req):
    t0, hour = time.time(), q.hour % 24
    w = {k: round(float(v), 2) for k, v in q.w.items()}
    rk = ("rec", tuple(round(x, 4) for x in (*q.origin, *q.dest)), hour, q.weekend, bool(q.live and TOMTOM),
          q.radius, tuple(sorted(w.items())))
    if (v := cached(rk, 120)) is not None:
        return {**v, "ms": round((time.time() - t0) * 1000), "cached": True}
    o, d = tuple(q.origin), tuple(q.dest)
    lots, demo = await parking_lots(*d, q.radius)
    lots = sorted(usable(lots), key=lambda l: haversine(l["lat"], l["lon"], *d))[:8]
    if not lots:
        return {"lots": [], "demo": demo, "ms": 0}
    pts, n = [(l["lat"], l["lon"]) for l in lots], len(lots)
    D, W = await asyncio.gather(table("driving", [o] + pts, [0], range(1, n + 1)),
                                table("foot", pts + [d], range(n), [n]))
    f, res = congestion(hour, q.weekend), []
    for j, l in enumerate(lots):
        p, dr = pts[j], cell(D, 0, 0, j, o, pts[j], 8.3)
        res.append({**l, "drive_s": dr * f, "delay_s": dr * (f - 1), "drive_m": cell(D, 1, 0, j, o, p, 8.3),
                    "walk_s": cell(W, 0, j, 0, p, d, 1.35), "walk_m": cell(W, 1, j, 0, p, d, 1.35),
                    "free": max(0, min(l["capacity"], free_spaces(l, hour))), "source": "static model"})
    res = [r for r in res if r["walk_m"] <= max(q.radius * 1.8, 400)] or res  # drop lots with absurd walks
    ranked = rank(res, w)
    if q.live and TOMTOM:  # refine the best few with real traffic, then re-rank
        top = ranked[:4]
        async def live(r):
            try:
                t = await tomtom(o, (r["lat"], r["lon"]))
                r.update(drive_s=t["time"], delay_s=t["delay"], source="TomTom live", drive_path=t["path"])
            except Exception as ex:
                log.warning("TomTom failed for a lot, keeping static estimate: %r", ex)
        await asyncio.gather(*[live(r) for r in top])
        ranked = rank(top, w)
    final = ranked[:5]
    for r in final[1:]:
        r.pop("drive_path", None)  # other routes load on demand when the user taps them
    final[0]["drive_path"], final[0]["walk_path"] = await paths(o, (final[0]["lat"], final[0]["lon"]), d, q.live)
    for r in final:
        r.update(match=max(0, round((1 - r["score"]) * 100)), drive_min=round(r["drive_s"] / 60, 1),
                 delay_min=round(r["delay_s"] / 60, 1), walk_min=round(r["walk_s"] / 60), walk_m=round(r["walk_m"]))
    out = {"lots": final, "congestion": f, "demo": demo}
    put(rk, out)
    return {**out, "ms": round((time.time() - t0) * 1000), "cached": False}

@app.get("/api/health")
async def health():
    """Open /api/health to see which outside services work from your computer."""
    tests = {"photon": "https://photon.komoot.io/api/?q=mumbai&limit=1",
             "nominatim": "https://nominatim.openstreetmap.org/status.php",
             "osrm_drive": f"{BASE['driving']}/route/v1/driving/72.87,19.07;72.88,19.08",
             "osrm_foot": f"{BASE['foot']}/route/v1/foot/72.87,19.07;72.88,19.08"}
    out = {}
    for k, u in tests.items():
        try:
            out[k] = "ok" if (await http.get(u, timeout=10)).status_code < 400 else "server error"
        except Exception as ex:
            out[k] = f"FAILED: {ex!r}"
    try:
        t = await tomtom((19.0760, 72.8777), (19.0896, 72.8656)) if TOMTOM else None
        out["tomtom"] = f"ok, delay {t['delay']}s" if t else f"no key ({KEY_SRC})"
    except Exception as ex:
        out["tomtom"] = f"FAILED: {ex}"
    out["python_ssl"] = ssl.OPENSSL_VERSION
    return out

app.mount("/", StaticFiles(directory=str(HERE / "static"), html=True), name="static")
