"""
Hansen GFC forest loss inside the OSM park, per year: how much loss there is to find at all.
A Hansen pixel counts when its centre lies inside the park outline; its area is the true
area (WGS84 ellipsoid) of a 0.00025-degree cell at the park's mean latitude. Writes outputs/hansen_park_loss_by_year.csv.
"""
import csv
import sys

import numpy as np
import rasterio
from pyproj import Geod
from rasterio.features import geometry_mask
from rasterio.windows import from_bounds

sys.path.insert(0, sys.argv[1])
import config  # noqa: E402
import validate  # noqa: E402

park = config.load_aoi().to_crs("EPSG:4326")
paths, version = validate.download_gfc_lossyear(park, config.HANSEN_GFC_DIR)
counts = {}
for path in paths:
    with rasterio.open(path) as src:
        win = from_bounds(*park.total_bounds, transform=src.transform).round_offsets().round_lengths()
        loss = src.read(1, window=win)
        tr = src.window_transform(win)
        inside = ~geometry_mask(park.geometry, out_shape=loss.shape, transform=tr)
        years, n = np.unique(loss[inside & (loss > 0)], return_counts=True)
        for y, k in zip(years, n):
            counts[2000 + int(y)] = counts.get(2000 + int(y), 0) + int(k)
        dx, dy = tr.a, -tr.e

c = park.geometry.union_all().centroid
lons, lats = [c.x, c.x + dx, c.x + dx, c.x], [c.y, c.y, c.y + dy, c.y + dy]
cell_ha = abs(Geod(ellps="WGS84").polygon_area_perimeter(lons, lats)[0]) / 1e4
out = config.OUTPUTS_DIR / "hansen_park_loss_by_year.csv"
with out.open("w", newline="") as f:
    w = csv.writer(f)
    w.writerow(["year", "pixels", "ha"])
    for y in sorted(counts):
        w.writerow([y, counts[y], round(counts[y] * cell_ha, 2)])
print(f"{version}: {sum(counts.values())} loss pixels in the park, {cell_ha:.4f} ha each -> {out}")
