"""System lifecycle services: runtime vendor component downloads and app version updates."""

from core_app.application.system.update_manager import UpdateManager, parse_semver
from core_app.application.system.vendor_manager import VendorComponentManager

__all__ = ["VendorComponentManager", "UpdateManager", "parse_semver"]
