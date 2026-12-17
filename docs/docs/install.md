# Installing the Toolkit in ArcGIS Pro

The package requires Python 3.11 or newer. ArcGIS Pro compatibility is
validated for specific Pro/Python combinations using the
[Windows ArcGIS validation checklist](windows-arcgis-validation.md); do not
assume every ArcGIS Pro 3.x release is compatible.

## 1. Create a dedicated Python environment in ArcGIS Pro

> Note: If you already have a custom Python environment ready to go, you can skip this step and use that instead.

To use the toolkit, you'll need to install it a custom Python environment for ArcGIS Pro.

1. [Clone the default ArcGIS Pro conda environment](https://pro.arcgis.com/en/pro-app/latest/arcpy/get-started/clone-an-environment.htm).
2. [Switch the current ArcGIS Pro conda environment to the cloned environment using the Python Package Manager](https://pro.arcgis.com/en/pro-app/latest/arcpy/get-started/activate-an-environment.htm).

For more information on working with Python environments in ArcGIS Pro, see [Esri's documentation](https://pro.arcgis.com/en/pro-app/latest/arcpy/get-started/what-is-conda.htm).

Once you've done this, close ArcGIS Pro.

## 2. Download the Culvert Analysis Toolkit installation file

Download the wheel from the project's
[GitHub Releases page](https://github.com/civicmapper/culvert-toolkit/releases).
Use a release whose notes explicitly list your ArcGIS Pro and Python versions
as validated.

## 3. Install 

Now that you have the installation file and the custom Python environment, you can install the toolbox.

ArcGIS Pro comes with a **"Python Command Prompt"** shortcut available, which runs a batch script that automatically starts a command prompt with ArcGIS Pro's active Conda environment available. 

Typically this gets added to your Windows Start Menu alongside the shortcut to ArcGIS Pro.

![](assets/python-command-prompt-search.png)


1. Open the Python Command Prompt that came with your ArcGIS Pro installation.
3. In the command prompt, run `pip install "<path-to-the-whl-file\drainit.whl>"`. You'll replace `"<path-to-the-whl-file\drainit.whl>"` with the full path to the wheel file you downloaded in the previous step. Include the quotes `"`.

Restart ArcGIS Pro. Open an existing or new project, and open the Geoprocessing you should see a `Culvert Analysis Toolkit` toolbox listed alongside other toolboxes in the ArcToolbox pane of ArcGIS Pro:

![Culvert Analysis Toolkit in the ArcGIS Pro geoprocessing pane](assets/toolbox-02.png)

# Handling Upgrades 

## Upgrading the toolkit

When a new release of the toolkit is available, you won't need to create a new dedicated Python environment as described in step #1 above. Download the new release (#2) and install (#3) in your existing custom environment to replace the older version of the toolkit.

## Upgrades to ArcGIS Pro

Since version 3.0, ArcGIS Pro provides [a path for upgrading custom Python environments](https://pro.arcgis.com/en/pro-app/latest/arcpy/get-started/upgrade-an-environment.htm) made with previous versions. Depending on the changes to the Python version, that upgrade may or may not affect the toolbox.

## Using WhiteboxTools for culvert analysis

Extract the Windows distribution of the standalone WhiteboxTools executable. Version 2.4.0 is used by the integration tests. Set the Windows user environment variable `DRAINIT_WHITEBOX_EXE` to the full path to `whitebox_tools.exe`, or place its directory on `PATH`. Restart Pro so it inherits that setting. The selected Pro Python environment must provide `osgeo.gdal` and NumPy. [WhiteboxTools downloads](https://whiteboxgeo.com/products-wbw.html)

In **NAACC Culvert Capacity**, choose **WhiteboxTools** under **Analysis backend**. Existing models and scripts default to **Spatial Analyst**. Python workflows accept `analysis_backend="whitebox"`, and the saved workflow JSON records the selection. The executable runs locally. The toolbox uses base ArcGIS Pro for feature layers and geodatabase outputs.

Supply a north-up projected Esri D8 direction raster and percent slope. Each outlet uses the cell containing its submitted coordinates. The provider aligns value rasters to that grid with nearest-neighbour sampling for catchment summaries and excludes NoData. An optional flow-length raster supplies the range of distances in each basin. Otherwise Whitebox computes the longest routed distance to the outlet. The resulting shed stores metres, square kilometres, percent slope and rainfall in source units. The per-outlet masks and intermediate rasters are stored under `drainit_wbt_*` in the scratch folder or configured `work_dir`. Keep the masks if the saved workflow needs them.

The existing Python preparation helpers use the same backend selection. For example, inside Pro's Python environment:

```python
from drainit.models import WorkflowConfig
from drainit.services.gp import GP

gp = GP(WorkflowConfig(analysis_backend="whitebox"))
terrain = gp.derive_analysis_rasters_from_dem(dem)
curve_number = gp.prep_curvenumber_raster(dem, existing_curve_number)
```

To build curve numbers from source data, use `gp.build_curvenumber_raster(landcover, lookup_csv, soils, reference_raster=dem)`. The lookup uses the existing `utc`, `soil`, and `cn` columns.
