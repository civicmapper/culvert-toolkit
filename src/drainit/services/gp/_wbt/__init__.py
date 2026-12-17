"""WhiteboxTools analysis for ArcGIS Pro."""

def __getattr__(name):
    if name == "GP":
        from .provider import GP
        return GP
    raise AttributeError(name)
