# Smart Parking Finder & Route Optimizer
1. Python 3.10+ recommended: `python3 -m venv .venv && source .venv/bin/activate`
2. `pip install -r requirements.txt`
3. Copy `.env.example` to `.env` (same folder as main.py) and paste your TomTom key
   (macOS hides dotfiles in Finder: press Cmd+Shift+. to show them)
4. `uvicorn main:app --reload` then open http://127.0.0.1:8000
5. Diagnostics: http://127.0.0.1:8000/api/health

## Parking data
The lots come from `data/parking_lots.geojson`, built from your digitized shapefile in `data/source/`.
To rebuild after editing in QGIS: `python tools/build_parking_geojson.py`. Or edit `capacity` in the GeoJSON directly and set `capacity_verified` to true once counted on site.
