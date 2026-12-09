"""Display-only projection of an existing index-coordinate boundary.

Callers own their coordinate space and visible interval. No fitting,
trading geometry conversion, candle loading, or persistence.
"""
import numpy as np


def project_index_boundary(slope, intercept, indices, *, start=-np.inf, end=np.inf):
    """Evaluate the frozen line at the supplied indices, masking outside its span."""
    values = slope * np.asarray(indices) + intercept
    return np.where((np.asarray(indices) < start) | (np.asarray(indices) > end),
                    np.nan, values)
