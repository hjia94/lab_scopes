"""Rigol scope drivers."""

from .dho800 import (
    RIGOL_WAVEDESC_SIZE,
    RigolDHO800,
    RigolNoTrigger,
    RigolScopeError,
    RigolShot,
    RigolShotLost,
    Waveform,
)
from .legacy import RigolScope

__all__ = ["RIGOL_WAVEDESC_SIZE", "RigolDHO800", "RigolNoTrigger", "RigolScope", "RigolScopeError",
           "RigolShot", "RigolShotLost", "Waveform"]
