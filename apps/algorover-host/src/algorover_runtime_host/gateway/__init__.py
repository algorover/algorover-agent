"""Browser gateway: the Host serves the front end and its ``/app/api`` (docs/architecture/design/10, D22/D23)."""

from .browser import BrowserGateway

__all__ = ["BrowserGateway"]
