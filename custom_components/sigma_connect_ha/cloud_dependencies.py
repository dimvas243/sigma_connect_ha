"""Install legacy Socket.IO dependencies only when cloud mode is requested.

Never replace another integration's installed Socket.IO/Engine.IO versions.
The cloud transport still uses shared Python packages, not isolated vendors.
"""
from importlib.metadata import PackageNotFoundError, version
import sys

from homeassistant.requirements import async_process_requirements

from .const import DOMAIN


REQUIRED = {"python-socketio": ("socketio", "4.6.1"),
            "python-engineio": ("engineio", "3.14.2")}


class CloudDependencyError(Exception):
    """Legacy cloud dependencies could not safely be made available."""


def missing_requirements():
    missing = []
    for package, (module_name, expected) in REQUIRED.items():
        try:
            actual = version(package)
        except PackageNotFoundError:
            if module_name in sys.modules:
                raise CloudDependencyError("A cloud dependency is loaded without version metadata.")
            missing.append(f"{package}=={expected}")
            continue
        loaded = sys.modules.get(module_name)
        loaded_version = getattr(loaded, "__version__", None)
        if actual != expected or (isinstance(loaded_version, str) and loaded_version != expected):
            raise CloudDependencyError(f"Incompatible {package}; cloud requires {expected}.")
    return missing


async def async_ensure_cloud_dependencies(hass):
    missing = await hass.async_add_executor_job(missing_requirements)
    if missing:
        try:
            await async_process_requirements(hass, f"{DOMAIN}_cloud", missing, is_built_in=False)
        except Exception:
            raise CloudDependencyError("Could not install legacy cloud dependencies.") from None
        if await hass.async_add_executor_job(missing_requirements):
            raise CloudDependencyError("Legacy cloud dependencies are not installed.")
