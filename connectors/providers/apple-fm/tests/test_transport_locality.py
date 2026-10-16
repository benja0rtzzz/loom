"""The provider declares itself on-device (`locality: local`, ADR 0012's
`HostTransport`). Loom refuses a host transport whose locality disagrees with
the bundle's `inference.location` before the first cycle, so this declaration
is the provider's promise that nothing leaves the device.
"""

from loom.contracts.bundle import Locality

from loom_apple_fm.transport import AppleFoundationModelsTransport


def test_provider_declares_local_locality():
    assert AppleFoundationModelsTransport.locality is Locality.local
