"""Controlled hook implementations for CLI tests."""

from okf_core.config import BundleConfig
from okf_core.hooks import hookimpl


@hookimpl
def okf_start_scan(bundle: BundleConfig) -> None:
    (bundle.bundle_root / "scan-started").touch()


class ScanPlugin:
    @hookimpl
    def okf_start_scan(self, bundle: BundleConfig) -> None:
        okf_start_scan(bundle)
