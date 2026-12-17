"""Whitebox integration tests. Run with the Pro Python interpreter and -m arcpy."""

import json
import shutil
from pathlib import Path

import numpy as np
import pytest

pytestmark = pytest.mark.arcpy


@pytest.fixture(autouse=True)
def pro_scratch(tmp_path):
    import arcpy
    with arcpy.EnvManager(scratchWorkspace=str(tmp_path)):
        yield


def write_grid(grid, path, values, nodata=-999):
    from osgeo import gdal
    ds = grid.create(path, gdal.GDT_Float32, nodata)
    ds.GetRasterBand(1).WriteArray(np.asarray(values, dtype=np.float32))
    ds = None
    return path


def test_d8_lengths_masks_and_alignment(tmp_path):
    from osgeo import osr
    from drainit.services.gp import whitebox_executable
    from drainit.services.gp._wbt import rasters

    sr = osr.SpatialReference()
    sr.ImportFromEPSG(2263)  # US survey feet
    grid = rasters.Grid(3, 3, (990000, 10, 0, 210000, 0, -10), sr.ExportToWkt())
    flow = write_grid(grid, tmp_path / "flow.tif", [[2, -999, -999], [-999, 1, 4], [-999, -999, 3]])
    pointer = tmp_path / "d8.tif"
    rasters.prepare_pointer(flow, pointer)
    exe = whitebox_executable()
    # Independent outlets include a headwater, an interior point, and an Esri sink.
    for col, row, n, distance in [(0, 0, 1, 0), (2, 1, 3, 10*(2**0.5+1)), (2, 2, 4, 10*(2**0.5+2))]:
        scratch = tmp_path / f"outlet_{col}_{row}"
        scratch.mkdir()
        mask = scratch / "zone.tif"
        rasters.watershed(exe, pointer, grid, row, col, scratch, mask)
        assert np.sum(rasters.open_raster(mask).ReadAsArray() == 1) == n
        bounds = rasters.mask_bounds(mask)
        assert rasters.derived_length(exe, pointer, mask, bounds, row, col, scratch, grid) == pytest.approx(
            distance * grid.metres_per_unit, rel=1e-6
        )
    values = write_grid(grid, tmp_path / "values.tif", [[10, 90, 90], [90, 20, 30], [90, 90, -999]])
    assert rasters.zonal_summary(values, mask, bounds) == 20
    assert rasters.zonal_summary(values, mask, bounds, "range") == 20
    empty = write_grid(grid, tmp_path / "empty.tif", np.full((3, 3), -999))
    assert rasters.zonal_summary(empty, mask, bounds) is None
    cycle = write_grid(grid, tmp_path / "cycle.tif", [[1, 16, 0], [0, 0, 0], [0, 0, 0]])
    with pytest.raises(ValueError, match="D8 cycle"):
        rasters.prepare_pointer(cycle, tmp_path / "cycle_d8.tif")
    coarse = rasters.Grid(2, 2, (989998, 20, 0, 210002, 0, -20), grid.wkt)
    classes = write_grid(coarse, tmp_path / "cn.tif", [[50, 70], [80, 90]])
    aligned = grid.warp(classes, tmp_path / "aligned.tif")
    assert rasters.open_raster(aligned).ReadAsArray().tolist() == [[50,50,70],[50,50,70],[80,80,90]]


@pytest.mark.parametrize("supplied_length", [False, True])
def test_capacity_whitebox(all_prepped_sample_inputs, tmp_path, supplied_length):
    import arcpy
    from drainit.workflows import CulvertCapacity

    params = all_prepped_sample_inputs.copy()
    if not supplied_length:
        params.pop("raster_flowlen_filepath")
    gdb = arcpy.management.CreateFileGDB(str(tmp_path), "results.gdb").getOutput(0)
    points, sheds = str(Path(gdb) / "points"), str(Path(gdb) / "points_sheds")
    saved = tmp_path / "run.json"
    workflow = CulvertCapacity(**params, analysis_backend="whitebox", output_points_filepath=points,
                               output_sheds_filepath=sheds, save_config_json_filepath=saved)
    workflow.run()
    included = [p for p in workflow.config.points if p.include]
    assert included and all(p.shed.area_sqkm > 0 for p in included)
    assert all(p.shed.max_fl is not None and p.shed.avg_cn is not None for p in included)
    assert all(len(p.shed.avg_rainfall) == 10 and len(p.analytics) == 10 for p in included)
    assert int(arcpy.management.GetCount(points)[0]) == len(workflow.config.points)
    assert int(arcpy.management.GetCount(sheds)[0]) == len(included)
    assert json.loads(saved.read_text())["analysis_backend"] == "whitebox"
    assert CulvertCapacity(config_json_filepath=saved).using_wbt


def test_dem_curve_number_and_rainfall_preparation(tmp_path):
    import arcpy
    from osgeo import osr
    from drainit.models import RainfallRaster, RainfallRasterConfig, WorkflowConfig
    from drainit.services.gp import GP
    from drainit.services.gp._wbt import rasters

    provider = GP(WorkflowConfig(analysis_backend="whitebox", work_dir=str(tmp_path)))
    sr = osr.SpatialReference()
    sr.ImportFromEPSG(26918)
    grid = rasters.Grid(9, 9, (500000, 10, 0, 4600000, 0, -10), sr.ExportToWkt())
    dem = write_grid(grid, tmp_path / "dem.tif", np.tile(np.arange(9, 0, -1), (9, 1)))
    for mode in ("NORMAL", "FORCE"):
        outputs = provider.derive_analysis_rasters_from_dem(dem, mode)
        pointer = rasters.open_raster(outputs["flow_direction_raster"]).ReadAsArray()
        assert pointer[4, 4] == 1
        if mode == "FORCE":
            assert pointer[4, 0] == 16
        slope = rasters.open_raster(outputs["slope_raster"]).ReadAsArray()
        assert slope[4, 4] == pytest.approx(10, abs=0.01)
    gdb = arcpy.management.CreateFileGDB(str(tmp_path), "prep.gdb")[0]
    soils = arcpy.management.CreateFeatureclass(gdb, "soils", "POLYGON",
                                               spatial_reference=arcpy.SpatialReference(26918))[0]
    arcpy.management.AddField(soils, "SOIL_HYDRO", "TEXT")
    polygon = arcpy.FromWKT("POLYGON ((500000 4600000,500090 4600000,500090 4599910,"
                            "500000 4599910,500000 4600000))", arcpy.SpatialReference(26918))
    with arcpy.da.InsertCursor(soils, ["SOIL_HYDRO", "SHAPE@"]) as cursor:
        cursor.insertRow(("A", polygon))
    lookup = tmp_path / "lookup.csv"
    lookup.write_text("utc,soil,cn\n1,A,50\n2,A,75\n")
    cn = provider.build_curvenumber_raster(dem, lookup, soils)
    assert rasters.open_raster(cn).ReadAsArray()[4].tolist() == [0]*7 + [75, 50]
    projected = provider.prep_curvenumber_raster(dem, cn, str(Path(gdb) / "curve_number"))
    assert arcpy.Exists(projected["curve_number_raster"])
    coarse = rasters.Grid(3, 3, (500000, 30, 0, 4600000, 0, -30), grid.wkt)
    rain = write_grid(coarse, tmp_path / "rain.tif", np.full((3, 3), 2000))
    folder = tmp_path / "rain_out"
    folder.mkdir()
    config = RainfallRasterConfig(rasters=[RainfallRaster(path=str(rain), freq=2)])
    result = provider.transform_rainfall_rasters(config, folder, target_raster=dem)
    aligned = rasters.open_raster(result.rasters[0].path)
    assert aligned.RasterXSize == grid.width and aligned.GetGeoTransform() == grid.transform
    assert aligned.ReadAsArray()[4, 4] == 2000


def test_published_toolbox_whitebox(all_prepped_sample_inputs, tmp_path):
    import arcpy
    import drainit
    from drainit.services.gp import check_analysis_backend

    check_analysis_backend("whitebox")
    tbx = Path(drainit.__file__).parent / "esri/toolboxes/CulvertToolbox.pyt"
    module = arcpy.ImportToolbox(shutil.copy(tbx, tmp_path), "wbt_integration")
    gdb = arcpy.management.CreateFileGDB(str(tmp_path), "toolbox.gdb")[0]
    params = all_prepped_sample_inputs.copy()
    # Exercise a Pro-only input and the public toolbox signature.
    direction = str(Path(gdb) / "direction")
    arcpy.management.CopyRaster(params["raster_flowdir_filepath"], direction)
    params["raster_flowdir_filepath"] = direction
    # A one-frequency configuration must populate that storm's named output columns.
    rain = json.loads(Path(params["precip_src_config_filepath"]).read_text())
    rain["rasters"] = [r for r in rain["rasters"] if int(r["freq"]) == 100]
    short_config = tmp_path / "rain_100.json"
    short_config.write_text(json.dumps(rain))
    params["precip_src_config_filepath"] = str(short_config)
    points = str(Path(gdb) / "points")
    result = module.CulvertCapacityPytTool(**params, output_points_filepath=points,
                                          analysis_backend="WhiteboxTools")
    assert arcpy.Exists(result.getOutput(0)) and arcpy.Exists(result.getOutput(1))
    assert int(arcpy.management.GetCount(points)[0]) == 8
    with arcpy.da.SearchCursor(points, ["y1_ppf_m3s", "y100_ppf_m3s"]) as cursor:
        rows = list(cursor)
    assert all(first is None for first, _ in rows)
    assert any(hundred is not None for _, hundred in rows)


def test_published_preparation_tools(sample_rainfall_data, sample_prepped_naacc_geodata,
                                     tmp_path, monkeypatch):
    import arcpy
    import drainit
    from drainit import workflows
    from .conftest import TEST_DATA_DIR

    toolbox = Path(drainit.__file__).parent / "esri/toolboxes/CulvertToolbox.pyt"
    tools = arcpy.ImportToolbox(shutil.copy(toolbox, tmp_path), "prep_integration")
    gdb = Path(arcpy.management.CreateFileGDB(str(tmp_path), "culverts.gdb")[0])
    ingested = str(gdb / "culverts")
    tools.NaaccEtlPytTool(str(TEST_DATA_DIR / "culverts/test_naacc_sample.csv"), ingested)
    crossings = str(sample_prepped_naacc_geodata / "naacc_crossings_snapped")
    moved = str(gdb / "snapped")
    tools.NaaccSnappingPytTool(ingested, "Survey_Id", crossings, "Survey_Id", moved)
    assert int(arcpy.management.GetCount(moved)[0]) == int(arcpy.management.GetCount(ingested)[0]) == 8
    # Use archived NOAA responses so the test exercises the Pro tool without a network dependency.
    monkeypatch.setattr(workflows, "retrieve_noaa_rainfall_pf_est", lambda **kw: {"reg": "ne"})
    monkeypatch.setattr(workflows, "retrieve_noaa_rainfall_rasters", lambda **kw: sample_rainfall_data[0])
    folder = tmp_path / "noaa"
    folder.mkdir()
    tools.NoaaRainfallEtlPytTool(moved, None, str(folder), "rain.json")
    config = json.loads((folder / "rain.json").read_text())
    assert len(config["rasters"]) == 10
    assert all(Path(r["path"]).is_file() for r in config["rasters"])


def test_archived_outlet_locations(all_prepped_sample_inputs, tmp_path):
    """Generate a comparable run at the coordinates recorded in the Esri reference."""
    import arcpy
    from drainit.models import Rainfall
    from drainit.workflows import CulvertCapacity
    from .conftest import TEST_DATA_DIR

    baseline = json.loads((TEST_DATA_DIR / "config_completed_analytics.json").read_text())
    coordinates = {str(p["uid"]): (p["lng"], p["lat"]) for p in baseline["points"] if p["include"]}
    gdb = Path(arcpy.management.CreateFileGDB(str(tmp_path), "comparison.gdb")[0])
    params = all_prepped_sample_inputs.copy()
    points = arcpy.management.CopyFeatures(params["points_filepath"], str(gdb / "archived_outlets"))[0]
    with arcpy.da.UpdateCursor(points, ["Naacc_Culvert_Id", "SHAPE@XY"],
                               spatial_reference=arcpy.SpatialReference(4326)) as rows:
        for uid, xy in rows:
            if str(uid) in coordinates:
                rows.updateRow([uid, coordinates[str(uid)]])
    params.update(points_filepath=points, raster_flowlen_filepath=None, analysis_backend="whitebox",
                  save_config_json_filepath=tmp_path / "run.json",
                  output_points_filepath=str(gdb / "points"), output_sheds_filepath=str(gdb / "sheds"))
    wf = CulvertCapacity(**params)
    wf.run()
    for point in wf.config.points:
        if point.include:
            assert (point.lng, point.lat) == pytest.approx(coordinates[str(point.uid)], abs=1e-7, rel=0)
            assert point.shed.area_sqkm > 0

    # Hold the culvert measurements and calculator version fixed. Replay only
    # the Esri-derived watershed inputs to isolate their downstream effect.
    reference = {str(p["uid"]): p["shed"] for p in baseline["points"] if p["include"]}
    for point in wf.config.points:
        if point.include:
            archived = reference[str(point.uid)]
            for field in ("area_sqkm", "avg_slope_pct", "avg_cn", "max_fl"):
                setattr(point.shed, field, archived[field])
            point.shed.avg_rainfall = [Rainfall(**r) for r in archived["avg_rainfall"]]
    wf._analyze_all_points()
    wf.config.meta["comparison"] = "Archived Esri watershed measurements, current culverts and calculators"
    wf.save_config(tmp_path / "archived_sheds_replayed.json")
