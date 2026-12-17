"""File-based raster operations for the Pro-hosted WhiteboxTools provider."""

import math
import subprocess
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile

import numpy as np
from osgeo import gdal, osr


def open_raster(path, mode=gdal.GA_ReadOnly):
    dataset = gdal.Open(str(path), mode)
    if dataset is None:
        raise ValueError(f"Cannot open raster {path}: {gdal.GetLastErrorMsg()}")
    return dataset


@dataclass(frozen=True)
class Grid:
    width: int
    height: int
    transform: tuple
    wkt: str

    @classmethod
    def read(cls, path):
        ds = open_raster(path)
        x, dx, rx, y, ry, dy = ds.GetGeoTransform()
        if rx or ry or dx <= 0 or dy >= 0 or not ds.GetProjection():
            raise ValueError(f"Expected a north-up georeferenced raster: {path}")
        return cls(ds.RasterXSize, ds.RasterYSize, (x, dx, rx, y, ry, dy), ds.GetProjection())

    def cell(self, x, y):
        left, dx, _, top, _, dy = self.transform
        col, row = math.floor((x - left) / dx), math.floor((y - top) / dy)
        if not (0 <= col < self.width and 0 <= row < self.height):
            raise ValueError("Pour point lies outside the flow-direction raster")
        return row, col

    @property
    def metres_per_unit(self):
        sr = osr.SpatialReference(wkt=self.wkt)
        if not sr.IsProjected():
            raise ValueError("Flow distances require a projected raster with linear units")
        return sr.GetLinearUnits()

    def create(self, path, datatype, nodata):
        ds = gdal.GetDriverByName("GTiff").Create(str(path), self.width, self.height, 1, datatype)
        if ds is None:
            raise OSError(f"Cannot create raster {path}")
        ds.SetGeoTransform(self.transform)
        ds.SetProjection(self.wkt)
        ds.GetRasterBand(1).SetNoDataValue(nodata)
        return ds

    def warp(self, source, output, method="near"):
        x, dx, _, y, _, dy = self.transform
        result = gdal.Warp(str(output), str(source), format="GTiff", dstSRS=self.wkt,
                           outputBounds=(x, y + self.height * dy, x + self.width * dx, y),
                           width=self.width, height=self.height, resampleAlg=method,
                           outputType=gdal.GDT_Float64, dstNodata=float("nan"))
        if result is None:
            raise ValueError(f"Could not align {source}: {gdal.GetLastErrorMsg()}")
        result = None
        return output

    def stripes(self):
        # Limit temporary arrays for wide regional rasters.
        rows = max(1, min(256, 1_000_000 // self.width))
        for start in range(0, self.height, rows):
            yield (0, start, self.width, min(rows, self.height - start))


def valid_values(band, window):
    values = band.ReadAsArray(*window)
    valid = np.isfinite(values)
    nodata = band.GetNoDataValue()
    if nodata is not None:
        valid &= values != nodata
    if not band.GetMaskFlags() & gdal.GMF_ALL_VALID:
        valid &= band.GetMaskBand().ReadAsArray(*window) != 0
    return values, valid


D8_OFFSETS = {1: (0, 1), 2: (1, 1), 4: (1, 0), 8: (1, -1),
              16: (0, -1), 32: (-1, -1), 64: (-1, 0), 128: (-1, 1)}


def validate_drainage(grid, pointer, scratch):
    """Reject cycles before Whitebox traces them indefinitely. Jump downstream in blocks."""
    cells = grid.width * grid.height
    dtype = np.int32 if cells <= np.iinfo(np.int32).max else np.int64
    with TemporaryFile(dir=scratch) as storage:
        downstream = np.memmap(storage, dtype=dtype, mode="w+", shape=(cells + 1,))
        downstream[:] = cells
        for window in grid.stripes():
            values = pointer.ReadAsArray(*window)
            for direction, (dy, dx) in D8_OFFSETS.items():
                rows, cols = np.nonzero(values == direction)
                rows += window[1]
                dest_rows, dest_cols = rows + dy, cols + dx
                inside = ((dest_rows >= 0) & (dest_rows < grid.height) &
                          (dest_cols >= 0) & (dest_cols < grid.width))
                source = rows[inside] * grid.width + cols[inside]
                downstream[source] = dest_rows[inside] * grid.width + dest_cols[inside]
        # An acyclic path reaches the terminal sentinel within 'cells' links.
        for _ in range(cells.bit_length() + 1):
            active = False
            for start in range(0, cells, 1_000_000):
                block = downstream[start:min(start + 1_000_000, cells)]
                if np.any(block != cells):
                    block[:] = downstream[block]
                    active = True
            if not active:
                return
        raise ValueError("Flow-direction raster contains a D8 cycle")


def prepare_pointer(source, destination):
    """Translate Esri sink/tie sums to terminals and keep NoData separate from 0."""
    grid = Grid.read(source)
    grid.metres_per_unit
    src = open_raster(source)
    output = grid.create(destination, gdal.GDT_Int16, -32768)
    for window in grid.stripes():
        values, valid = valid_values(src.GetRasterBand(1), window)
        present = values[valid]
        if np.any((present < 0) | (present > 255) | (present != np.floor(present))):
            raise ValueError(f"Invalid Esri D8 flow-direction values in {source}")
        canonical = np.where(np.isin(values, tuple(D8_OFFSETS)), values, 0)
        output.GetRasterBand(1).WriteArray(np.where(valid, canonical, -32768).astype("int16"), 0, window[1])
    validate_drainage(grid, output.GetRasterBand(1), Path(destination).parent)
    return grid


def run_tool(executable, name, output, **arguments):
    cmd = [str(executable), f"-r={name}", f"--output={output}"]
    for key, value in arguments.items():
        if value is True:
            cmd.append(f"--{key}")
        else:
            cmd.append(f"--{key}={value}")
    result = subprocess.run(cmd, cwd=Path(output).parent, capture_output=True, text=True, errors="replace",
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode or not Path(output).is_file():
        raise RuntimeError(f"WhiteboxTools {name} failed: {result.stderr or result.stdout}")
    return output


def grid_tool(executable, name, output, grid, datatype, **arguments):
    # WBT 2.4.0 can write invalid compressed TIFF strips on small grids.
    # Exchange uncompressed binary rasters and let GDAL publish the GeoTIFF.
    with TemporaryDirectory(dir=Path(output).parent) as temp:
        intermediate = run_tool(executable, name, Path(temp) / "result.bil", **arguments)
        ds = gdal.Translate(str(output), str(intermediate), format="GTiff", outputType=datatype)
        if ds is None:
            raise RuntimeError(f"Cannot read WhiteboxTools output from {name}")
        ds.SetProjection(grid.wkt)
        ds.SetGeoTransform(grid.transform)
        ds = None
    return output


def watershed(executable, pointer, grid, row, col, scratch, output):
    source = open_raster(pointer)
    if source.GetRasterBand(1).ReadAsArray(col, row, 1, 1).item() == -32768:
        raise ValueError("Pour point falls on flow-direction NoData")
    seed = scratch / "outlet.tif"
    ds = grid.create(seed, gdal.GDT_Int16, -32768)
    ds.GetRasterBand(1).Fill(-32768)
    ds.GetRasterBand(1).WriteArray(np.ones((1, 1), dtype=np.int16), col, row)
    ds = None
    grid_tool(executable, "Watershed", output, grid, gdal.GDT_Int32,
              d8_pntr=pointer, pour_pts=seed, esri_pntr=True)
    ds = open_raster(output)
    if ds.GetRasterBand(1).ReadAsArray(col, row, 1, 1).item() != 1:
        raise ValueError("Whitebox watershed did not contain its outlet")


def mask_bounds(mask):
    ds = open_raster(mask)
    band = ds.GetRasterBand(1)
    grid = Grid.read(mask)
    left, top, right, bottom = grid.width, grid.height, 0, 0
    for window in grid.stripes():
        rows, cols = np.nonzero(band.ReadAsArray(*window) == 1)
        if rows.size:
            left, right = min(left, int(cols.min())), max(right, int(cols.max()) + 1)
            top, bottom = min(top, window[1] + int(rows.min())), max(bottom, window[1] + int(rows.max()) + 1)
    if left >= right:
        raise ValueError("Empty Whitebox watershed")
    return left, top, right - left, bottom - top


def zonal_summary(path, mask, bounds, statistic="mean"):
    ds, zone = open_raster(path), open_raster(mask)
    x, y, w, h = bounds
    count, total, low, high = 0, 0., math.inf, -math.inf
    for start in range(y, y + h, 128):
        window = (x, start, w, min(128, y + h - start))
        values, valid = valid_values(ds.GetRasterBand(1), window)
        selected = values[valid & (zone.GetRasterBand(1).ReadAsArray(*window) == 1)]
        if selected.size:
            total += selected.sum(dtype=np.float64)
            count += selected.size
            low, high = min(low, float(selected.min())), max(high, float(selected.max()))
    if count:
        return float(total / count) if statistic == "mean" else high - low
    return None


def derived_length(executable, pointer, mask, bounds, row, col, scratch, grid):
    x, y, w, h = bounds
    if w == h == 1:
        return 0.0
    origin_x, dx, _, origin_y, _, dy = grid.transform
    subset = Grid(w, h, (origin_x + x*dx, dx, 0, origin_y + y*dy, 0, dy), grid.wkt)
    clipped = scratch / "catchment_d8.tif"
    src, zone = open_raster(pointer), open_raster(mask)
    output = subset.create(clipped, gdal.GDT_Int16, -32768)
    for window in subset.stripes():
        offset = (x, y + window[1], w, window[3])
        values = src.GetRasterBand(1).ReadAsArray(*offset)
        values[zone.GetRasterBand(1).ReadAsArray(*offset) != 1] = -32768
        output.GetRasterBand(1).WriteArray(values, 0, window[1])
    output.GetRasterBand(1).WriteArray(np.zeros((1, 1), dtype=np.int16), col-x, row-y)
    output = None
    length = run_tool(executable, "DownslopeFlowpathLength", scratch / "length.flt",
                      d8_pntr=clipped, esri_pntr=True)
    ds = open_raster(length)
    band = ds.GetRasterBand(1)
    if band.ReadAsArray(col-x, row-y, 1, 1).item() != 0:
        raise ValueError("Whitebox flow length at the outlet must be zero")
    return band.ComputeRasterMinMax(False)[1] * grid.metres_per_unit
