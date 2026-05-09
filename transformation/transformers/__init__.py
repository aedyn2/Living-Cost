"""
Transformer subpackage. Importing this module populates the registry.

The Lambda handler does `from transformers import REGISTRY` and looks up
transformers by dataset_id. Each transformer module decorates its function
with @register("..."), so importing them here is what makes them findable.
"""

from . import cpi, housing, wages  # noqa: F401  — side-effect imports register transformers
from .base import REGISTRY, TransformError, TransformResult  # noqa: F401

__all__ = ["REGISTRY", "TransformError", "TransformResult"]
