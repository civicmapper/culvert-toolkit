import os
import shutil
import tempfile


def resolve_scratch_folder(scratch_folder):
    """Return ArcPy's scratch folder or the system temporary directory."""
    if scratch_folder:
        return str(scratch_folder)
    return tempfile.gettempdir()


class ArcPyNotAvailableError(ModuleNotFoundError):
    """Raised when an ArcGIS workflow is invoked without ArcPy."""


def whitebox_executable():
    configured = os.environ.get("DRAINIT_WHITEBOX_EXE", "whitebox_tools")
    executable = shutil.which(configured)
    if not executable:
        raise RuntimeError(
            "WhiteboxTools executable unavailable. Set DRAINIT_WHITEBOX_EXE "
            "to the executable path or add whitebox_tools to PATH."
        )
    return os.path.abspath(executable)


def GP(config):
    """Construct the Pro-hosted analysis provider for this workflow."""
    if config.analysis_backend not in ("esri", "whitebox"):
        raise ValueError(f"Unknown analysis backend: {config.analysis_backend!r}")
    try:
        import arcpy
    except ModuleNotFoundError as exc:
        if exc.name != "arcpy":
            raise
        raise ArcPyNotAvailableError(
            "Both geoprocessing providers require arcpy from ArcGIS Pro.", name="arcpy"
        ) from exc
    if config.analysis_backend == "whitebox":
        from ._wbt.provider import GP as Provider
    else:
        from ._esri import GP as Provider
    return Provider(config)


BACKEND_LABELS = {"Spatial Analyst": "esri", "WhiteboxTools": "whitebox"}


def check_analysis_backend(backend):
    """Preflight the selected engine when a Pro tool is validated or executed."""
    if backend == "whitebox":
        whitebox_executable()
        try:
            from osgeo import gdal
        except ImportError as exc:
            raise RuntimeError("WhiteboxTools requires the GDAL Python bindings in the Pro environment.") from exc
    elif backend == "esri":
        import arcpy
        if arcpy.CheckExtension("Spatial") not in ("Available", "CheckedOut", "AlreadyInitialized"):
            raise RuntimeError("Spatial Analyst is unavailable. Select WhiteboxTools or enable the extension.")
    else:
        raise ValueError(f"Unknown analysis backend: {backend!r}")
