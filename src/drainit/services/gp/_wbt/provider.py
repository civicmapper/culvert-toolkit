"""Whitebox raster analysis with ArcGIS Pro feature-layer and geodatabase I/O."""

import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from uuid import uuid4

import arcpy
import numpy as np
from osgeo import gdal, ogr, osr

from ....models import Rainfall, Shed
from .. import whitebox_executable
from .._esri import GP as ProGP
from . import rasters


class GP(ProGP):
    def __init__(self, config):
        super().__init__(config)
        self.executable = whitebox_executable()
        parent = Path(config.work_dir or self.scratch_folder).resolve()
        parent.mkdir(parents=True, exist_ok=True)
        self.work = Path(mkdtemp(prefix="drainit_wbt_", dir=parent))
        self._scratch = TemporaryDirectory(dir=self.work)
        self._sources = {}
        self._aligned = {}
        self._pointers = {}

    def _path(self, stem, persistent=False):
        folder = self.work if persistent else Path(self._scratch.name)
        return folder / f"{stem}_{uuid4().hex}.tif"

    def _source(self, raster):
        path = str(getattr(raster, "catalogPath", raster))
        if path not in self._sources:
            if Path(path).is_file():
                source = Path(path).resolve()
            else:
                source = self._path("input")
                with arcpy.EnvManager(extent=None, snapRaster=None, cellSize=None,
                                      mask=None, outputCoordinateSystem=None):
                    arcpy.management.CopyRaster(path, str(source))
            self._sources[path] = source
        return self._sources[path]

    def _align(self, raster, grid, method="near"):
        key = (str(raster), grid, method)
        if key not in self._aligned:
            self._aligned[key] = grid.warp(self._source(raster), self._path("aligned"), method)
        return self._aligned[key]

    def _pointer(self, raster):
        key = str(raster)
        if key not in self._pointers:
            destination = self._path("d8")
            grid = rasters.prepare_pointer(self._source(raster), destination)
            self._pointers[key] = destination, grid
        return self._pointers[key]

    def delineation_and_analysis_in_parallel(self, *args, **kwargs):
        # Stage inputs once per batch. A repeat run may use edited source datasets.
        self._sources.clear()
        self._aligned.clear()
        self._pointers.clear()
        try:
            return super().delineation_and_analysis_in_parallel(*args, **kwargs)
        finally:
            self._scratch.cleanup()
            self._scratch = TemporaryDirectory(dir=self.work)
            self._sources.clear()
            self._aligned.clear()
            self._pointers.clear()

    def _outlet_geometry(self, point):
        return arcpy.PointGeometry(arcpy.Point(point.lng, point.lat),
                                   arcpy.SpatialReference(point.spatial_ref_code or 4326))

    def _delineate_and_analyze_one_catchment(
        self, point_geodata, uid, group_id, flow_direction_raster, flow_length_raster,
        slope_raster, curve_number_raster, out_shed_polygon, rainfall_rasters=None,
        out_catchment_polygons_simplify=False, save_featureset=True, pour_point_field=None,
        use_multiprocessing=False,
    ):
        pointer, grid = self._pointer(flow_direction_raster)
        if isinstance(point_geodata, arcpy.PointGeometry):
            point = point_geodata
        else:
            fs = json.loads(point_geodata.JSON)
            geom = dict(fs["features"][0]["geometry"], spatialReference=fs["spatialReference"])
            point = arcpy.AsShape(geom, True)
        sr = arcpy.SpatialReference()
        sr.loadFromString(grid.wkt)
        transformations = arcpy.ListTransformations(point.spatialReference, sr)
        projected = point.projectAs(sr, transformations[0] if transformations else None).firstPoint
        row, col = grid.cell(projected.X, projected.Y)
        mask = self._path("watershed", persistent=True)
        shed = Shed(uid=uid, group_id=group_id, filepath_raster=str(mask))
        with TemporaryDirectory(dir=self.work) as scratch:
            rasters.watershed(self.executable, pointer, grid, row, col, Path(scratch), mask)
            bounds = rasters.mask_bounds(mask)
            if flow_length_raster:
                length = self._align(flow_length_raster, grid)
                span = rasters.zonal_summary(length, mask, bounds, "range")
                if span is not None:
                    shed.max_fl = span * rasters.Grid.read(self._source(flow_length_raster)).metres_per_unit
            else:
                shed.max_fl = rasters.derived_length(self.executable, pointer, mask, bounds,
                                                     row, col, Path(scratch), grid)
        shed.avg_cn = rasters.zonal_summary(self._align(curve_number_raster, grid), mask, bounds)
        shed.avg_slope_pct = rasters.zonal_summary(self._align(slope_raster, grid), mask, bounds)
        for r in sorted(rainfall_rasters or (), key=lambda entry: int(entry["freq"])):
            value = rasters.zonal_summary(self._align(r["path"], grid), mask, bounds)
            shed.avg_rainfall.append(Rainfall(freq=r["freq"], dur="24hr", value=value,
                                              units=r.get("units") or "inches / 1000"))
        # RasterToPolygon honors the caller's processing extent and can shift cell edges.
        with arcpy.EnvManager(extent=None, snapRaster=str(mask), outputCoordinateSystem=sr):
            self._vectorize_shed(shed, out_shed_polygon, out_catchment_polygons_simplify)
        self._write_shed_fields(shed, save_featureset)
        return shed

    def derive_analysis_rasters_from_dem(self, dem, force_flow="NORMAL"):
        if force_flow not in ("NORMAL", "FORCE"):
            raise ValueError("force_flow must be NORMAL or FORCE")
        source = self._source(dem)
        grid = rasters.Grid.read(source)
        grid.metres_per_unit
        # Canonical uncompressed GeoTIFF for Whitebox input, including GDAL-only formats.
        tif = self._path("dem")
        if gdal.Translate(str(tif), str(source), format="GTiff") is None:
            raise ValueError(f"Cannot stage DEM {source}")
        pointer = rasters.grid_tool(self.executable, "D8Pointer", self._path("flowdir", persistent=True),
                                    grid, gdal.GDT_Int16, dem=tif, esri_pntr=True)
        slope = rasters.grid_tool(self.executable, "Slope", self._path("slope", persistent=True),
                                  grid, gdal.GDT_Float32, dem=tif, units="percent")
        if force_flow == "FORCE":
            ds = rasters.open_raster(pointer, gdal.GA_Update)
            band = ds.GetRasterBand(1)
            for x, y, w, h, direction in (
                (0, 0, grid.width, 1, 64), (0, grid.height-1, grid.width, 1, 4),
                (0, 0, 1, grid.height, 16), (grid.width-1, 0, 1, grid.height, 1),
            ):
                values, valid = rasters.valid_values(band, (x, y, w, h))
                values[valid] = direction
                band.WriteArray(values, x, y)
            ds = None
        return {"flow_direction_raster": str(pointer), "slope_raster": str(slope)}

    def _save_raster(self, source, destination):
        if destination:
            arcpy.management.CopyRaster(str(source), str(destination))
        return str(destination or source)

    def prep_curvenumber_raster(self, dem, curve_number_raster, out_cn_raster=None, out_coor_system=None):
        reference = self._source(dem)
        if out_coor_system:
            if isinstance(out_coor_system, int):
                out_coor_system = arcpy.SpatialReference(out_coor_system)
            wkt = (out_coor_system.exportToString() if hasattr(out_coor_system, "exportToString")
                   else str(out_coor_system))
            projected = self._path("reference")
            result = gdal.Warp(str(projected), str(reference), dstSRS=wkt.split(";")[0])
            if result is None:
                raise ValueError("Could not project curve-number reference grid")
            result = None
            reference = projected
        grid = rasters.Grid.read(reference)
        source = grid.warp(self._source(curve_number_raster), self._path("prepared_cn", persistent=True))
        return {"curve_number_raster": arcpy.Raster(self._save_raster(source, out_cn_raster))}

    def build_curvenumber_raster(self, landcover_raster, lookup_csv, soils_polygon,
                                 soils_hydrogroup_field="SOIL_HYDRO", reference_raster=None, out_cn_raster=None):
        grid = rasters.Grid.read(self._source(reference_raster or landcover_raster))
        cover = rasters.open_raster(self._align(landcover_raster, grid))
        with open(lookup_csv, newline="", encoding="utf-8-sig") as lookup:
            crosswalk = [(int(r["utc"]), r["soil"], int(r["cn"])) for r in csv.DictReader(lookup)]
        groups = {}
        spatial_ref = arcpy.SpatialReference()
        spatial_ref.loadFromString(grid.wkt)
        vectors = ogr.GetDriverByName("Memory").CreateDataSource("")
        layer = vectors.CreateLayer("soils", osr.SpatialReference(wkt=grid.wkt))
        layer.CreateField(ogr.FieldDefn("soil_id", ogr.OFTInteger))
        with arcpy.da.SearchCursor(soils_polygon, [soils_hydrogroup_field, "SHAPE@WKB"],
                                   spatial_reference=spatial_ref) as rows:
            for group, wkb in rows:
                if group is None or wkb is None:
                    continue
                feature = ogr.Feature(layer.GetLayerDefn())
                feature.SetGeometry(ogr.CreateGeometryFromWkb(bytes(wkb)))
                feature.SetField("soil_id", groups.setdefault(str(group), len(groups) + 1))
                if layer.CreateFeature(feature) != 0:
                    raise ValueError("Could not stage a soils polygon")
        soil = grid.create(self._path("soils"), gdal.GDT_Int32, 0)
        if gdal.RasterizeLayer(soil, [1], layer, options=["ATTRIBUTE=soil_id"]) != 0:
            raise ValueError("Could not rasterize soils on the reference grid")
        output = self._path("curve_number", persistent=True)
        ds = grid.create(output, gdal.GDT_Int16, -32768)
        for window in grid.stripes():
            classes, valid = rasters.valid_values(cover.GetRasterBand(1), window)
            codes = soil.GetRasterBand(1).ReadAsArray(*window)
            values = np.where(valid & (codes != 0), 0, -32768).astype(np.int16)
            for land_class, group, cn in crosswalk:
                if group in groups:
                    match = valid & (classes == land_class) & (codes == groups[group])
                    values[match] = np.maximum(values[match], cn)
            ds.GetRasterBand(1).WriteArray(values, 0, window[1])
        ds = None
        return self._save_raster(output, out_cn_raster)

    def transform_rainfall_rasters(self, rrc, out_folder, target_crs_wkid=None,
                                  project_raster_kwargs=None, target_raster=None, **kwargs):
        grid = rasters.Grid.read(self._source(target_raster)) if target_raster else None
        for rain in rrc.rasters:
            source = self._source(rain.path)
            output = Path(out_folder) / (Path(rain.path).stem + ".tif")
            if grid:
                grid.warp(source, output, "bilinear")
            elif target_crs_wkid:
                method = (project_raster_kwargs or {}).get("resampling_type", "NEAREST").upper()
                algorithms = {"NEAREST": "near", "BILINEAR": "bilinear", "CUBIC": "cubic", "MAJORITY": "mode"}
                if gdal.Warp(str(output), str(source), dstSRS=f"EPSG:{target_crs_wkid}",
                             resampleAlg=algorithms[method]) is None:
                    raise ValueError(f"Could not project {rain.path}")
            elif gdal.Translate(str(output), str(source), format="GTiff") is None:
                raise ValueError(f"Could not copy {rain.path}")
            rain.path, rain.ext = str(output), "tif"
        rrc.root = str(out_folder)
        return rrc
