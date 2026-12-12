"""Aegis | API Healer: detect API schema drift and repair it safely."""

import logging as _logging

from aegis_healer.healer import DriftError, Healer, HealResult
from aegis_healer.pipeline import Pipeline, PipelineRun
from aegis_healer.types import FieldMapping, MappingPatch, MeaningFinding, Unmappable

__all__ = [
    "DriftError",
    "FieldMapping",
    "HealResult",
    "Healer",
    "MappingPatch",
    "MeaningFinding",
    "Pipeline",
    "PipelineRun",
    "Unmappable",
]
__version__ = "0.1.2"

# A library never configures logging: the CLI (or the host app) adds real handlers.
_logging.getLogger("aegis_healer").addHandler(_logging.NullHandler())
