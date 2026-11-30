"""AlgoRover trading protocol shared by the Host and the Live trading service.

This package is the single definition of the protocol between the Host and the
trading service (docs/architecture/design/05-protocols.md section 4): message shapes,
state vocabularies, error codes, endpoints and the transport. It never imports
NautilusTrader or product code, so the Host can use it without loading either.
"""

from algorover_core.trading.protocol import PROTOCOL, PROTOCOL_MAJOR, PROTOCOL_MINOR, ProtocolError

__all__ = ["PROTOCOL", "PROTOCOL_MAJOR", "PROTOCOL_MINOR", "ProtocolError"]
