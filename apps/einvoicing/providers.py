"""ASP adapters. An adapter is the ONLY code that talks to an accredited service provider.

One adapter ships: Wafeq (wafeq.py). Each provider publishes its own API.
Writing one means subclassing AspAdapter against that provider's documentation and registering it here. Until then the
Centre queues, validates and tracks invoices but cannot transmit them, and says so (provider_not_available)."""
from dataclasses import dataclass, field

from apps.core.errors import DomainError


@dataclass
class Result:
    ok: bool
    message: str = ""
    code: str = ""
    retryable: bool = False  # transient failure: try again later
    external_id: str = ""
    asp_status: str = ""       # "ok" | "rejected" | "failed" (leaves the legs untouched when empty)
    delivery_status: str = ""
    fta_status: str = ""
    detail: dict = field(default_factory=dict)


class AspAdapter:
    code = ""
    label = ""

    def test_connection(self, cfg, credentials) -> Result:
        raise NotImplementedError

    def test_exchange(self, cfg, credentials) -> Result:
        """Send a sandbox test invoice and confirm delivery and reporting."""
        raise NotImplementedError

    def send(self, cfg, credentials, einvoice) -> Result:
        raise NotImplementedError

    def poll(self, cfg, credentials, einvoice) -> Result:
        """Ask for the latest delivery / FTA reporting status of something already sent."""
        raise NotImplementedError


REGISTRY: dict[str, AspAdapter] = {}


def available():
    return [{"code": a.code, "label": a.label} for a in REGISTRY.values()]


def get_adapter(code):
    adapter = REGISTRY.get(code or "")
    if adapter is None:
        raise DomainError("No integration exists yet for this service provider. Transmission needs an accredited ASP adapter.",
                          "provider_not_available")
    return adapter


from . import wafeq  # noqa: E402,F401  (registers the Wafeq adapter)
