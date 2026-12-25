"""Portable search results for review, without embedding raw portal payloads or temporary URLs."""

from __future__ import annotations

import csv
import json
from collections.abc import Iterable
from pathlib import Path
from tempfile import NamedTemporaryFile

from .discovery import SOURCES
from .models import DatasetRecord
from .sources.cellxgene_discover import advertised_assets


def listed_h5ad_size(record: DatasetRecord) -> int | None:
    if record.source != SOURCES["cellxgene"]:
        return None
    return next(
        (a.size_bytes for a in advertised_assets(record) if a.is_h5ad and a.size_bytes),
        None,
    )


def _spreadsheet_value(value):
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def write_shortlist(records: Iterable[DatasetRecord], destination: Path) -> Path:
    """Save rows in the supplied order, with the original search and coverage per source."""
    if destination.suffix.casefold() != ".csv":
        raise ValueError("Use a .csv filename for discovery results.")
    with NamedTemporaryFile(dir=destination.parent, delete=False) as stream:
        tmp = Path(stream.name)
    try:
        with tmp.open("w", encoding="utf-8-sig", newline="") as output:
            writer = csv.writer(output, quoting=csv.QUOTE_ALL)
            writer.writerow(
                [
                    "source",
                    "dataset_id",
                    "title",
                    "tissue",
                    "organism",
                    "assay",
                    "reported_observations",
                    "count_basis",
                    "smallest_listed_h5ad_bytes",
                    "publication_status",
                    "access",
                    "file_status",
                    "acquisition",
                    "portal_url",
                    "doi",
                    "citation",
                    "coverage_complete",
                    "display_limited",
                    "notices",
                    "query_json",
                ]
            )
            for r in records:
                search = r.provenance.get("search", {})
                notes = [*search.get("warnings", []), *search.get("filter_notices", [])]
                row = [
                    r.source,
                    r.dataset_id,
                    r.title,
                    r.organ,
                    r.organism,
                    r.dataset_type,
                    r.reported_cell_count,
                    r.cell_count_basis,
                    listed_h5ad_size(r),
                    r.status,
                    r.access_level,
                    r.asset_status,
                    " | ".join(r.acquisition_methods),
                    r.portal_url,
                    r.doi_url or r.raw.get("collection_doi"),
                    r.raw.get("citation"),
                    search.get("coverage_complete"),
                    search.get("display_limited"),
                    " | ".join(notes),
                    json.dumps(search.get("query", {}), ensure_ascii=False),
                ]
                writer.writerow(map(_spreadsheet_value, row))
        tmp.replace(destination)
    finally:
        tmp.unlink(missing_ok=True)
    return destination


def _public_product(record: DatasetRecord):
    """Allow only permanent, version-specific public CELLxGENE H5AD URLs."""
    import re

    if record.source != SOURCES["cellxgene"]:
        return None
    return next(
        (
            a
            for a in advertised_assets(record)
            if a.is_h5ad
            and re.fullmatch(
                r"https://datasets\.cellxgene\.cziscience\.com/[a-fA-F0-9-]{36}\.h5ad",
                a.download_url or "",
            )
        ),
        None,
    )


def write_catalog(records: Iterable[DatasetRecord], destination: Path) -> Path:
    """Filterable offline shortlist. No raw catalog entries, signed URLs or automatic downloads."""
    from datetime import datetime, timezone
    from importlib.resources import files

    from .discovery import access_summary

    if destination.suffix.casefold() != ".html":
        raise ValueError("Use an .html filename for the search catalog.")
    def labels(record: DatasetRecord, field: str) -> list[str]:
        values = record.raw.get(field)
        if record.source != SOURCES["cellxgene"] or not isinstance(values, list):
            return []
        return [str(v["label"]) for v in values if isinstance(v, dict) and v.get("label")]

    data = []
    notes = {}
    portals = (
        "https://cellxgene.cziscience.com/",
        "https://portal.hubmapconsortium.org/",
        "https://cells.ucsc.edu/",
    )
    query = {}
    for r in records:
        product = _public_product(r)
        search = r.provenance.get("search", {})
        query = search.get("query", query)
        if r.source not in notes:
            messages = []
            fetched = r.provenance.get("fetched_at")
            if isinstance(fetched, (int, float)) and 0 < fetched < 253402300799:
                stamp = datetime.fromtimestamp(fetched, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
                messages.append(f"Metadata retrieved {stamp}.")
            if search.get("coverage_complete") is False:
                messages.append("Partial coverage.")
            if search.get("display_limited"):
                messages.append("The search limit excluded some matches.")
            messages.extend(search.get("warnings", []))
            messages.extend(search.get("filter_notices", []))
            notes[r.source] = messages
        data.append(
            {
                "source": r.source,
                "id": r.dataset_id,
                "title": r.title,
                "tissue": r.organ,
                "assay": r.dataset_type,
                "assays": labels(r, "assay") or ([r.dataset_type] if r.dataset_type else []),
                "cells": ", ".join(labels(r, "cell_type")),
                "disease": ", ".join(labels(r, "disease")),
                "doi": r.raw.get("collection_doi") or r.doi_url,
                "species": r.organism,
                "count": r.reported_cell_count,
                "access": access_summary(r),
                "portal": r.portal_url if (r.portal_url or "").startswith(portals) else None,
                "publication": r.raw.get("collection_doi_label") or r.doi_url,
                "collection": r.raw.get("collection_name"),
                "size": product.size_bytes if product else None,
                "asset": product.download_url if product else None,
            }
        )
    payload = json.dumps(
        {
            "rows": data,
            "notes": notes,
            "query": query,
            "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        },
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).replace("<", "\\u003c")
    template = (
        files("cellondesk").joinpath("report_assets", "catalog.html").read_text(encoding="utf-8")
    )
    with NamedTemporaryFile(dir=destination.parent, delete=False) as stream:
        tmp = Path(stream.name)
    try:
        tmp.write_text(template.replace("%%PAYLOAD%%", payload), encoding="utf-8")
        tmp.replace(destination)
    finally:
        tmp.unlink(missing_ok=True)
    return destination
