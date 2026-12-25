"""Resolve several user-selected H5AD variables together, then read a bounded row sample."""

from __future__ import annotations

import re
from typing import Any

from .expression import _matrix_node
from .h5ad_access import _axis_index_name, _contains_field, _field
from .h5ad_dashboard import _validate_column
from .inspection import MarkerFeature, MarkerPanel, _read_node_values, _sample_indices
from .modality_h5ad import _preview_values

MAX_MARKERS = 24
MAX_ROWS = 5_000
MAX_VARIABLES = 250_000
MAX_ENTRIES = 20_000_000
IDENTIFIERS = (
    "feature_name",
    "gene_symbol",
    "gene_symbols",
    "gene_name",
    "gene_names",
    "symbol",
    "hugo_symbol",
    "gene_ids",
    "gene_id",
    "feature_id",
    "name",
)


def parse_markers(markers: str) -> list[str]:
    names = list(dict.fromkeys(filter(None, re.split(r"[,;\s]+", markers))))
    if not 1 <= len(names) <= MAX_MARKERS:
        raise ValueError(f"Enter 1–{MAX_MARKERS} marker names separated by commas or spaces.")
    return names


def _resolve(
    var: Any, n_vars: int, names: list[str], np: Any
) -> tuple[list[MarkerFeature], list[str]]:
    # Search every supported field in blocks. A second matching row makes a
    # symbol ambiguous even when the first row occurred in an earlier block.
    if n_vars > MAX_VARIABLES:
        raise ValueError(f"Marker lookup supports at most {MAX_VARIABLES:,} variables.")
    queries: dict[str, list[str]] = {}
    for name in names:
        queries.setdefault(name.casefold(), []).append(name)
    hits: dict[tuple[str, bool], dict[int, tuple[str, str]]] = {}
    warnings = []
    for field in dict.fromkeys((_axis_index_name(var), *IDENTIFIERS)):
        if not _contains_field(var, field):
            continue
        node = _field(var, field)
        _validate_column(node, n_vars)
        for start in range(0, n_vars, 8192):
            values = _read_node_values(node, slice(start, min(n_vars, start + 8192)), np)
            for index, value in enumerate(values, start):
                if value is None:
                    continue
                label = str(value)
                for name in queries.get(label.casefold(), ()):
                    matches = hits.setdefault((name, name == label), {})
                    if len(matches) < 2:
                        matches.setdefault(index, (field, label))
    features: dict[int, MarkerFeature] = {}
    for name in names:
        matches = hits.get((name, True)) or hits.get((name, False))
        if not matches:
            warnings.append(f"{name!r} was not found in the variable index or supported names.")
        elif len(matches) > 1:
            warnings.append(f"{name!r} is ambiguous and was skipped. Try a unique feature ID.")
        else:
            index, (field, label) = next(iter(matches.items()))
            if index in features:
                warnings.append(f"{name!r} also matches {features[index].requested!r}. Shown once.")
                continue
            if name != label:
                warnings.append(f"Matched {name!r} to {label!r} ignoring case.")
            features[index] = MarkerFeature(requested=name, label=label, field=field, index=index)
    if not features:
        raise ValueError("No unambiguous marker matches. " + " ".join(warnings))
    return list(features.values()), warnings


def read_marker_panel(handle, markers, layer, shape, embedding_indices, np) -> MarkerPanel:
    names = parse_markers(markers)
    if "var" not in handle:
        raise ValueError("The marker panel requires a variable table (var).")
    if layer and ("/" in layer or layer in {".", ".."}):
        raise ValueError("Enter the name of a layer directly inside layers.")
    matrix, source = _matrix_node(handle, layer)
    var = handle["var"]
    features, warnings = _resolve(var, shape[1], names, np)
    if _contains_field(var, "feature_is_filtered"):
        flag = _field(var, "feature_is_filtered")
        _validate_column(flag, shape[1])
        retained = []
        for feature in features:
            filtered = _read_node_values(flag, slice(feature.index, feature.index + 1), np)[0]
            if filtered is False or filtered == 0:
                retained.append(feature)
            else:
                warnings.append(
                    f"{feature.label!r} skipped because feature_is_filtered is true or unknown."
                )
        if not retained:
            raise ValueError("No usable features. " + " ".join(warnings))
        features = retained
    # Subsample *within* the candidate embedding rows so grouping labels and
    # spatial/embedding overlays always have the same original row identities.
    rows = embedding_indices[_sample_indices(len(embedding_indices), MAX_ROWS, np)]
    if len(rows) < len(embedding_indices):
        warnings.append(
            f"Marker values use {len(rows):,} of {len(embedding_indices):,} candidate rows."
        )
    values = _preview_values(
        matrix,
        rows,
        [f.index for f in features],
        shape,
        np,
        max_entries=MAX_ENTRIES,
    )
    for feature, column in zip(features, values.T, strict=True):
        feature.values = [float(v) if np.isfinite(v) else None for v in column]
    return MarkerPanel(
        matrix_source=source, row_indices=rows.tolist(), features=features, warnings=warnings
    )
