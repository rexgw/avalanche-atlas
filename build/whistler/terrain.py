"""Build terrain layers for the Whistler avalanche risk app.

Usage: python3 -I terrain.py <dem.tif> <out_dir>

Outputs (all on a local metric grid, row 0 = north):
  elev (int16 m), slope (deg), aspect (0-255 = 0-360 deg, downslope facing),
  pra (0-255 release-area membership), runout (0-255 exposure),
  trap (0-255 terrain-trap index), crest (0-255 proximity to ridge crest),
  ates (0 Simple, 1 Challenging, 2 Complex), hillshade (0-255)
"""
import sys, json, gzip, base64
import numpy as np
import rasterio
from rasterio.windows import from_bounds
from scipy import ndimage

dem_path, out_dir = sys.argv[1], sys.argv[2]

# Study area: Whistler, Blackcomb, Spearhead Range, Wedgemount
LON_W, LON_E = -123.000, -122.760
LAT_S, LAT_N = 50.000, 50.185
RES = 30.0  # metres

LAT0 = (LAT_S + LAT_N) / 2
MX = 111320.0 * np.cos(np.radians(LAT0))  # m per deg lon
MY = 110574.0 + 1110.0 * np.sin(np.radians(LAT0)) ** 2  # m per deg lat (approx)

W = int(round((LON_E - LON_W) * MX / RES))
H = int(round((LAT_N - LAT_S) * MY / RES))

with rasterio.open(dem_path) as src:
    win = from_bounds(LON_W - 0.01, LAT_S - 0.005, LON_E + 0.01, LAT_N + 0.01, src.transform)
    win = win.round_offsets().round_lengths()
    from rasterio.windows import Window
    win = win.intersection(Window(0, 0, src.width, src.height))  # avoid a silent shift when the box passes the file edge
    z0 = src.read(1, window=win).astype(np.float64)
    tr = src.window_transform(win)
    nod = src.nodata

z0[z0 == nod] = np.nan
if np.isnan(z0).any():
    z0[np.isnan(z0)] = np.nanmin(z0)

# Sample geographic DEM onto metric grid (bilinear)
xs = (np.arange(W) + 0.5) * RES
ys = (np.arange(H) + 0.5) * RES
lon = LON_W + xs / MX
lat = LAT_N - ys / MY
LON, LAT = np.meshgrid(lon, lat)
col = (LON - tr.c) / tr.a - 0.5
row = (LAT - tr.f) / tr.e - 0.5
z = ndimage.map_coordinates(z0, [row, col], order=1, mode="nearest")
z = ndimage.gaussian_filter(z, 0.6)  # light smoothing of 1" noise

# ---------- slope / aspect ----------
dzdy, dzdx = np.gradient(z, RES)  # dzdy: +row = south
gx = dzdx            # east-positive
gy = -dzdy           # north-positive
slope = np.degrees(np.arctan(np.hypot(gx, gy)))
# aspect = direction the slope faces (downslope), degrees clockwise from north
aspect = (np.degrees(np.arctan2(-gx, -gy)) + 360) % 360

# ---------- curvature / ruggedness ----------
lap = ndimage.laplace(ndimage.gaussian_filter(z, 2.0)) / RES**2  # +ve concave (gully)
tpi = z - ndimage.uniform_filter(z, size=11)                     # ~330 m TPI
# ruggedness: std of slope in 5x5
sl_mean = ndimage.uniform_filter(slope, 5)
sl_sq = ndimage.uniform_filter(slope**2, 5)
rugged = np.sqrt(np.clip(sl_sq - sl_mean**2, 0, None))

# ---------- elevation bands (Avalanche Canada style, Sea-to-Sky approximation) ----------
BTL_TOP, TL_TOP = 1500.0, 1900.0
# Forest proxy: no canopy data available, so release potential is damped below
# treeline (forest anchors snow). Values documented in the app.
forest_factor = np.where(z < BTL_TOP, 0.45, np.where(z < TL_TOP, 0.8, 1.0))

# ---------- potential release areas (fuzzy, after Veitinger et al. 2016) ----------
def bell(x, a, b, c):
    return 1.0 / (1.0 + np.abs((x - c) / a) ** (2 * b))

slope_m = bell(slope, 11.0, 4.0, 40.0)           # peaks ~40 deg, ~0.5 at 29 and 51
slope_m[slope < 25] *= np.clip((slope[slope < 25] - 20) / 5, 0, 1)
rug_m = np.clip(1.0 - (rugged - 6.0) / 10.0, 0.2, 1.0)  # very rough = anchored / cliffs
pra = slope_m * rug_m * forest_factor
pra = ndimage.median_filter(pra, 3)
# remove tiny isolated release cells (< ~4 cells)
lab, n = ndimage.label(pra > 0.35)
sizes = ndimage.sum(np.ones_like(pra), lab, index=np.arange(1, n + 1))
small = np.isin(lab, np.where(sizes < 4)[0] + 1)
pra[small] *= 0.5

# ---------- runout (energy-line / alpha-angle propagation) ----------
ALPHA = np.radians(24.0)  # typical runout travel angle
TANA = np.tan(ALPHA)
TANB = np.tan(np.radians(28.0))  # forest friction proxy below treeline
NB = [(-1, -1), (-1, 0), (-1, 1), (0, -1), (0, 1), (1, -1), (1, 0), (1, 1)]
DIST = [RES * np.hypot(a, b) for a, b in NB]

E = np.full(z.shape, -1e9)     # energy-line elevation
S = np.zeros(z.shape)          # carried source strength
src_mask = pra > 0.45
E[src_mask] = z[src_mask]
S[src_mask] = pra[src_mask]

order = np.argsort(-z, axis=None)
Hh, Ww = z.shape
zf, Ef, Sf = z.ravel(), E.ravel(), S.ravel()
for idx in order:
    e = Ef[idx]
    if e < -1e8:
        continue
    r, c = divmod(idx, Ww)
    zc = zf[idx]
    if e - zc < 0:
        continue
    # find downslope neighbours; keep those close to steepest descent (persistence)
    drops = []
    for k, (dr, dc) in enumerate(NB):
        rr, cc = r + dr, c + dc
        if 0 <= rr < Hh and 0 <= cc < Ww:
            g = (zc - zf[rr * Ww + cc]) / DIST[k]
            if g > 0:
                drops.append((g, rr * Ww + cc, DIST[k]))
    if not drops:
        continue
    gmax = max(d[0] for d in drops)
    for g, j, d in drops:
        if g < 0.6 * gmax:
            continue
        ne = e - (TANA if zc >= BTL_TOP else TANB) * d
        if ne > zf[j] and ne > Ef[j]:
            Ef[j] = ne
            Sf[j] = max(Sf[j], Sf[idx] * 0.995)
        elif ne > zf[j]:
            Sf[j] = max(Sf[j], Sf[idx] * 0.995)

head = np.clip((E - z) / 120.0, 0, 1)   # energy height above ground, 120 m -> full
runout = np.where(E > z, S * (0.35 + 0.65 * head), 0.0)
runout = np.clip(ndimage.gaussian_filter(runout, 0.7), 0, 1)

# ---------- terrain traps ----------
gully = np.clip(lap / 0.004, 0, 1) * (slope > 15)
cliff = ndimage.maximum_filter((slope > 50).astype(float), size=3)
# flat/depression below steep slopes (deposits pile deep)
steep_above = ndimage.maximum_filter((slope > 35).astype(float), size=7)
transition = steep_above * (slope < 18) * (runout > 0.2)
trap = np.clip(np.maximum.reduce([gully, cliff * 0.9, transition * 0.7]), 0, 1)
trap = ndimage.gaussian_filter(trap, 0.6)

# ---------- ridge-crest proximity (for wind loading) ----------
zmax = ndimage.maximum_filter(z, size=11)  # ~330 m window
crest = np.clip(1.0 - (zmax - z) / 150.0, 0, 1)

# ---------- glaciers (OpenStreetMap natural=glacier), optional ----------
import os
from PIL import Image, ImageDraw
glac = np.zeros(z.shape, dtype=np.uint8)
gpath = os.path.join(os.path.dirname(os.path.abspath(dem_path)), "glaciers.json")
def to_px(geom):
    return [((pt["lon"] - LON_W) * MX / RES, (LAT_N - pt["lat"]) * MY / RES) for pt in geom]
def rings(members):
    """join member ways end to end into closed rings"""
    segs = [m["geometry"] for m in members if m.get("geometry")]
    out = []
    while segs:
        ring = list(segs.pop(0))
        changed = True
        while changed and (ring[0]["lat"], ring[0]["lon"]) != (ring[-1]["lat"], ring[-1]["lon"]):
            changed = False
            for k, sg in enumerate(segs):
                a, b = (sg[0]["lat"], sg[0]["lon"]), (sg[-1]["lat"], sg[-1]["lon"])
                e = (ring[-1]["lat"], ring[-1]["lon"])
                if a == e: ring += sg[1:]
                elif b == e: ring += list(reversed(sg))[1:]
                else: continue
                segs.pop(k); changed = True; break
        if len(ring) >= 3: out.append(ring)
    return out
n_gl = 0
if os.path.exists(gpath):
    img = Image.new("L", (W, H), 0); dr = ImageDraw.Draw(img)
    els = json.load(open(gpath)).get("elements", [])
    holes = []
    for el in els:
        if el["type"] == "way" and el.get("geometry"):
            dr.polygon(to_px(el["geometry"]), fill=1); n_gl += 1
        elif el["type"] == "relation":
            for r in rings([m for m in el.get("members", []) if m.get("role") == "outer"]):
                dr.polygon(to_px(r), fill=1); n_gl += 1
            holes += rings([m for m in el.get("members", []) if m.get("role") == "inner"])
    for r in holes: dr.polygon(to_px(r), fill=0)
    glac = np.array(img, dtype=np.uint8)
print("glacier polygons", n_gl, "share of map", round(float(glac.mean()), 3))

# ---------- forest (ESA WorldCover 10 m 2021, class 10 = tree cover), optional ----------
# Each 30 m cell takes the share of its 3 x 3 WorldCover pixels (sampled at their centres) that are
# tree cover; a cell is forest when at least half of them are. Drawn on the map only: the risk
# index and ATES still use the elevation forest proxy above.
forest = np.zeros(z.shape, dtype=np.uint8)
n_fc = None
wpath = os.path.join(os.path.dirname(os.path.abspath(dem_path)), "worldcover.tif")
if os.path.exists(wpath):
    with rasterio.open(wpath) as wsrc:
        wc = wsrc.read(1); inv = ~wsrc.transform
        acc = np.zeros(z.shape, dtype=np.float32)
        jj, ii = np.mgrid[0:H, 0:W]
        for dy in (-1/3, 0, 1/3):
            for dx in (-1/3, 0, 1/3):
                lon = LON_W + (ii + 0.5 + dx) * RES / MX
                lat = LAT_N - (jj + 0.5 + dy) * RES / MY
                c, r = inv * (lon, lat)
                c = np.clip(np.floor(c).astype(int), 0, wc.shape[1] - 1); r = np.clip(np.floor(r).astype(int), 0, wc.shape[0] - 1)
                acc += (wc[r, c] == 10)
        forest = (acc / 9.0 >= 0.5).astype(np.uint8)
    n_fc = round(float(forest.mean()), 3)
print("forest share of map", n_fc)

# ---------- ATES v1-04 technical model, three classes ----------
# 0 Simple, 1 Challenging, 2 Complex (Parks Canada ATES v1-04, technical model).
# ATES is meant for terrain at route scale, so each 30 m cell is rated from the terrain within
# about 150 m of it (11 x 11 cells). Italic "default" descriptors force a class or higher;
# the percentage cut-offs below stand in for the scale's words ("isolated", "large %") and are
# our choices, not values from the scale. Glaciation is not mapped, so it cannot raise a class.
NBW = 11
f30 = ndimage.uniform_filter((slope > 30).astype(float), NBW)
f35 = ndimage.uniform_filter((slope > 35).astype(float), NBW)
fsz = ndimage.uniform_filter((pra > 0.45).astype(float), NBW)
ftrap = ndimage.uniform_filter((trap > 0.5).astype(float), NBW)
treed = z < BTL_TOP  # forest proxy: no canopy data

ates = np.zeros(z.shape, dtype=np.uint8)
# Challenging defaults: isolated slopes > 35 deg; isolated exposure to start zones and tracks
chall = (f35 > 0.02) | (pra > 0.45) | (runout >= 0.25)
# non-default descriptors: angles over 30 deg in open terrain (not primarily treed)
chall |= (slope >= 30) | ((~treed) & (f30 >= 0.2))
# Complex defaults: large % > 35 deg; many traps (gullies, cliffs, cornices) under steep ground;
# numerous overlapping paths (strong runout reach); frequent exposure to start zones
# overlapping paths: strong runout reach with many start zones within ~225 m (15 x 15 cells); strong runout
# under a single path stays Challenging ("single path or paths with separation")
fsz15 = ndimage.uniform_filter((pra > 0.45).astype(float), 15)
cplx = (f35 >= 0.30) | ((ftrap >= 0.25) & (f35 >= 0.10)) | ((runout >= 0.6) & (fsz15 >= 0.30)) | ((pra > 0.45) & (slope >= 35) & (fsz >= 0.30))
ates[chall] = 1
ates[cplx] = 2
ates = ndimage.median_filter(ates, 3)
# Glaciation (default descriptors): any glacier is at least Challenging ("isolated bands of crevasses");
# glacier steeper than 25 deg is Complex ("broken or steep sections of crevasses, icefalls").
# The 25 deg cut-off is our proxy: crevasse and icefall locations are not mapped.
gsteep = ndimage.maximum_filter(((glac > 0) & (slope >= 25)).astype(np.uint8), 3) & (glac > 0)
ates[(glac > 0) & (ates < 1)] = 1
ates[gsteep > 0] = 2

# ---------- hillshade ----------
az, alt = np.radians(315), np.radians(40)
sr = np.radians(slope)
ar = np.radians(aspect)
hs = np.sin(alt) * np.cos(sr) + np.cos(alt) * np.sin(sr) * np.cos(az - ar)
hs = np.clip(hs, 0, 1)

def u8(a):
    return np.clip(np.round(a), 0, 255).astype(np.uint8)

layers = {
    "elev": np.round(z).astype(np.int16),
    "slope": u8(slope),
    "aspect": u8(aspect / 360.0 * 256.0 % 256),
    "pra": u8(pra * 255),
    "runout": u8(runout * 255),
    "trap": u8(trap * 255),
    "crest": u8(crest * 255),
    "ates": ates.astype(np.uint8),
    "glac": glac,
    "forest": forest,
    "hill": u8(hs * 255),
}

meta = dict(W=W, H=H, res=RES, lonW=LON_W, latN=LAT_N, mx=MX, my=MY,
            btlTop=BTL_TOP, tlTop=TL_TOP, alphaDeg=24.0,
            source="USGS 3DEP 1 arc-second DEM tile n51w123 (public domain)", glaciers=n_gl,
            forestSource="ESA WorldCover 10 m 2021 v200 (CC BY 4.0)" if n_fc is not None else None, forestShare=n_fc)
blob = {"meta": meta}
for k, a in layers.items():
    raw = a.tobytes()
    blob[k] = base64.b64encode(gzip.compress(raw, 9)).decode()

with open(f"{out_dir}/terrain.json", "w") as f:
    json.dump(blob, f)
np.savez_compressed(f"{out_dir}/terrain.npz", **layers)

print("grid", W, H, "cells", W * H)
print("elev", z.min(), z.max())
for k in ["pra", "runout", "trap"]:
    print(k, "mean", float(layers[k].mean()) / 255, ">0.5", float((layers[k] > 127).mean()))
print("ates share", {i: round(float((ates == i).mean()), 3) for i in range(3)})
print("json MB", round(sum(len(v) for k, v in blob.items() if k != "meta") / 1e6, 2))
