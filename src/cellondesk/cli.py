from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated

import httpx
import typer

from .census_report import write_census_report
from .diagnostics import run_diagnostics
from .expression import inspect_gene_expression
from .gene_report import write_gene_expression_report
from .h5ad_compat import inspect_h5ad as inspect_h5ad_file
from .h5ad_report import validate_export_destination, write_h5ad_report
from .manifest import write_hubmap_manifest
from .report import write_html_report
from .sources.census import CensusQuery, list_census_values, preview_census_gene
from .sources.hubmap import HuBMAPClient

app = typer.Typer(help="Search, inspect, and prepare public single-cell and spatial omics data.")


@app.command()
def doctor(
    json_output: Annotated[
        Path | None,
        typer.Option("--json", help="Write environment diagnostics as JSON"),
    ] = None,
) -> None:
    report = run_diagnostics()
    typer.echo(f"Python {report.python} on {report.platform}")
    for check in report.checks:
        status = "OK" if check.ok else "MISSING"
        typer.echo(f"{status}\t{check.name}\t{check.detail}")
    if json_output:
        json_output.write_text(report.model_dump_json(indent=2), encoding="utf-8")
        typer.echo(f"Wrote {json_output}")


@app.command()
def search(
    dataset_type: Annotated[str | None, typer.Option(help="Exact HuBMAP dataset type")] = None,
    organ: Annotated[str | None, typer.Option(help="Exact HuBMAP organ code")] = None,
    status: Annotated[str | None, typer.Option(help="Dataset status")] = "Published",
    limit: Annotated[int, typer.Option(min=1, max=1000)] = 50,
    json_output: Annotated[
        Path | None, typer.Option("--json", help="Write normalized JSON")
    ] = None,
    manifest: Annotated[Path | None, typer.Option(help="Write HuBMAP CLT manifest")] = None,
    html_report: Annotated[
        Path | None,
        typer.Option("--html", help="Write a self-contained HTML dashboard"),
    ] = None,
) -> None:
    with HuBMAPClient() as client:
        records = client.search_datasets(
            dataset_type=dataset_type,
            organ=organ,
            status=status,
            limit=limit,
        )
    for record in records:
        typer.echo(f"{record.dataset_id}\t{record.dataset_type or ''}\t{record.title}")
    if json_output:
        json_output.write_text(
            json.dumps([record.model_dump() for record in records], indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
    if manifest:
        write_hubmap_manifest(records, manifest)
    if html_report:
        write_html_report(
            records,
            html_report,
            query={
                "source": "HuBMAP",
                "dataset_type": dataset_type,
                "organ": organ,
                "status": status,
                "limit": limit,
            },
        )


@app.command()
def discover(
    keyword: Annotated[str, typer.Argument(help="Keyword, e.g. kidney or Visium.")] = "",
    tissue: Annotated[str, typer.Option()] = "",
    organism: Annotated[str, typer.Option()] = "",
    assay: Annotated[str, typer.Option()] = "",
    source: Annotated[
        list[str] | None,
        typer.Option(help="hubmap, cellxgene or ucsc. Repeat for multiple sources."),
    ] = None,
    limit: Annotated[int, typer.Option(min=1, max=500, help="Maximum rows per source.")] = 100,
    refresh: Annotated[bool, typer.Option(help="Refresh cached catalogs.")] = False,
    html_output: Annotated[
        Path | None, typer.Option("--html", help="Save a filterable offline catalog.")
    ] = None,
    csv_output: Annotated[
        Path | None, typer.Option("--csv", help="Save the combined shortlist.")
    ] = None,
) -> None:
    """Search the desktop catalogs together. No dataset downloads or file probes."""
    from .discovery import SOURCES, DiscoveryService, SearchQuery
    from .shortlist import write_catalog, write_shortlist

    query = SearchQuery(
        keyword=keyword,
        tissue=tissue,
        organism=organism,
        assay=assay,
        sources=tuple(source or SOURCES),
        limit=limit,
        refresh=refresh,
    )
    try:
        outcomes = DiscoveryService().search(query)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    rows = []
    for outcome in outcomes:
        name = SOURCES[outcome.source]
        stats = outcome.stats
        if outcome.error:
            typer.echo(f"{name} failed · {outcome.error}", err=True)
            continue
        state = "complete" if stats.complete else "partial"
        if stats.truncated:
            state += ", display limited"
        typer.echo(
            f"{name} · {len(outcome.records)} returned / {stats.matched} matched · {state}",
            err=True,
        )
        for note in [*stats.warnings, *outcome.notices]:
            typer.echo(f"  {note}", err=True)
        for r in outcome.records:
            typer.echo(f"{name}\t{r.dataset_id}\t{r.title}")
            rows.append(r)
    if not rows and any(o.error for o in outcomes):
        raise typer.Exit(1)
    if html_output:
        try:
            write_catalog(rows, html_output)
        except (OSError, ValueError) as exc:
            raise typer.BadParameter(str(exc), param_hint="--html") from exc
        typer.echo(f"Wrote {len(rows)} results to {html_output}", err=True)
    if csv_output:
        try:
            write_shortlist(rows, csv_output)
        except (OSError, ValueError) as exc:
            raise typer.BadParameter(str(exc), param_hint="--csv") from exc
        typer.echo(f"Wrote {len(rows)} results to {csv_output}", err=True)


@app.command()
def catalog(
    output: Annotated[
        Path, typer.Option("--html", help="Portable CELLxGENE dataset catalog.")
    ] = Path("cellxgene-catalog.html"),
    refresh: Annotated[bool, typer.Option(help="Request the latest public feed.")] = False,
) -> None:
    """Save all public CELLxGENE dataset listings for offline search. No H5AD downloads."""
    from .shortlist import listed_h5ad_size, write_catalog
    from .sources.cellxgene_discover import CellxGeneDiscoverClient

    if output.suffix.casefold() != ".html":
        raise typer.BadParameter("Choose an .html file for the catalog.")
    try:
        with CellxGeneDiscoverClient(timeout=110) as client:
            records = client.catalog_snapshot(refresh=refresh)
        records.sort(key=lambda r: listed_h5ad_size(r) or float("inf"))
        write_catalog(records, output)
    except (ValueError, OSError, RuntimeError, httpx.HTTPError) as exc:
        raise typer.BadParameter(f"Could not save the full CELLxGENE catalog. {exc}") from exc
    typer.echo(f"Wrote {len(records):,} public datasets to {output}")


@app.command()
def demo(
    output: Annotated[
        Path, typer.Option("--html", help="Destination for the offline report.")
    ] = Path("cellondesk-demo.html"),
    kidney: Annotated[
        bool,
        typer.Option(
            "--kidney", help="Download a public 4.2 MiB mouse kidney example from CELLxGENE."
        ),
    ] = False,
) -> None:
    """Explore synthetic data offline or explicitly request a public kidney example."""
    from .demo import write_demo, write_kidney_demo

    try:
        path = write_kidney_demo(output) if kidney else write_demo(output)
        typer.echo(f"Wrote {path}")
    except (ValueError, OSError, RuntimeError, httpx.HTTPError) as exc:
        raise typer.BadParameter(str(exc)) from exc


def _check_report_paths(inspection, html_path: Path | None, json_path: Path | None) -> None:
    """Check both destinations before either output is created."""
    try:
        for destination in (html_path, json_path):
            if destination is not None:
                validate_export_destination(inspection, destination)
        if html_path and json_path and (
            html_path.resolve() == json_path.resolve()
            or (html_path.exists() and json_path.exists() and html_path.samefile(json_path))
        ):
            raise ValueError("Choose different files for --html and --json.")
    except (OSError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from exc


@app.command("inspect-h5ad")
def inspect_h5ad_command(
    path: Annotated[
        Path, typer.Argument(exists=True, file_okay=True, dir_okay=False, readable=True)
    ],
    html_report: Annotated[Path | None, typer.Option("--html")] = None,
    json_output: Annotated[Path | None, typer.Option("--json")] = None,
    annotation: Annotated[str | None, typer.Option()] = None,
    markers: Annotated[
        str | None, typer.Option(help="Up to 24 comma- or space-separated marker names or IDs.")
    ] = None,
    layer: Annotated[
        str | None, typer.Option(help="Layer for the requested marker panel. Omit to use X.")
    ] = None,
    max_points: Annotated[int, typer.Option(min=1, max=50000)] = 5000,
    modality: Annotated[
        list[str] | None,
        typer.Option(
            "--modality",
            help="Explicit profile interpretation; repeat for hybrids (rna, atac, spatial_transcriptomics, spatial_proteomics, multiomics, spatial_metabolomics)",
        ),
    ] = None,
) -> None:
    """Review local annotations, coordinates and optional marker values offline."""
    try:
        inspection = inspect_h5ad_file(
            path,
            max_points=max_points,
            annotation=annotation,
            modality_override=modality,
            markers=markers,
            layer=layer,
        )
    except (ValueError, OSError, RuntimeError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    if panel := inspection.marker_panel:
        typer.echo(
            f"{len(panel.features)} markers from {panel.matrix_source} on {len(panel.row_indices):,} rows"
        )
        for note in panel.warnings:
            typer.echo(note, err=True)
    _check_report_paths(inspection, html_report, json_output)
    typer.echo(
        f"{inspection.file_name}: {inspection.n_obs:,} observations x "
        f"{inspection.n_vars:,} variables; {len(inspection.embeddings)} embeddings"
    )
    if json_output:
        json_output.write_text(inspection.model_dump_json(indent=2), encoding="utf-8")
    if html_report:
        write_h5ad_report(inspection, html_report)
        typer.echo(f"Wrote {html_report}")


@app.command("inspect-scientific")
def inspect_scientific_command(
    path: Annotated[Path, typer.Argument(exists=True, readable=True)],
    html_report: Annotated[Path | None, typer.Option("--html")] = None,
    json_output: Annotated[Path | None, typer.Option("--json")] = None,
    modality: Annotated[
        list[str] | None,
        typer.Option("--modality", help="Manual scientific profile; repeat for multiple profiles"),
    ] = None,
    max_points: Annotated[int, typer.Option(min=1, max=50000)] = 5000,
) -> None:
    """Inspect native H5AD/H5MU without flattening modalities or modifying source files."""
    from .scientific_formats import inspect_scientific

    result = inspect_scientific(path, modality_override=modality, max_points=max_points)
    _check_report_paths(result, html_report, json_output)
    if html_report:
        write_h5ad_report(result, html_report, title="CellOnDesk scientific dashboard")
    if json_output:
        json_output.write_text(result.model_dump_json(indent=2), encoding="utf-8")
    typer.echo(
        f"{result.storage_format}: {result.n_obs:,} global observations; native scientific modules preserved"
    )


@app.command("preview-gene")
def preview_gene_command(
    path: Annotated[
        Path, typer.Argument(exists=True, file_okay=True, dir_okay=False, readable=True)
    ],
    gene: Annotated[str, typer.Argument(help="Gene identifier or symbol")],
    html_report: Annotated[Path, typer.Option("--html")] = Path("gene-expression.html"),
    json_output: Annotated[Path | None, typer.Option("--json")] = None,
    layer: Annotated[str | None, typer.Option()] = None,
    max_points: Annotated[int, typer.Option(min=1, max=50000)] = 5000,
) -> None:
    inspection = inspect_h5ad_file(path, max_points=max_points)
    _check_report_paths(inspection, html_report, json_output)
    expression = inspect_gene_expression(
        path,
        gene,
        max_points=max_points,
        layer=layer,
        embedding_keys=[item.key for item in inspection.embeddings],
    )
    write_gene_expression_report(inspection, expression, html_report)
    typer.echo(
        f"{expression.matched_gene}: {expression.nonzero_sampled:,} non-zero values "
        f"among {expression.sampled_observations:,} sampled observations"
    )
    typer.echo(f"Wrote {html_report}")
    if json_output:
        json_output.write_text(expression.model_dump_json(indent=2), encoding="utf-8")


@app.command("census-values")
def census_values_command(
    field: Annotated[str, typer.Argument(help="Census metadata field to inspect")],
    organism: Annotated[str, typer.Option(help="Census organism label")] = "Homo sapiens",
    contains: Annotated[
        str | None,
        typer.Option(help="Case-insensitive substring applied to metadata labels"),
    ] = None,
    census_version: Annotated[str, typer.Option(help="Census version or stable alias")] = "stable",
    limit: Annotated[int, typer.Option(min=1, max=500)] = 50,
    json_output: Annotated[
        Path | None,
        typer.Option("--json", help="Write matching values and counts as JSON"),
    ] = None,
) -> None:
    result = list_census_values(
        field,
        organism=organism,
        contains=contains,
        census_version=census_version,
        limit=limit,
    )
    typer.echo(
        f"{result.field} values for {result.organism} (Census {result.resolved_census_version})"
    )
    for item in result.values:
        ontology = item.ontology_term_id or ""
        unique = "" if item.unique_cell_count is None else f"\t{item.unique_cell_count}"
        typer.echo(f"{item.label}\t{ontology}\t{item.total_cell_count}{unique}")
    if json_output:
        json_output.write_text(result.model_dump_json(indent=2), encoding="utf-8")
        typer.echo(f"Wrote {json_output}")


@app.command("census-preview")
def census_preview_command(
    gene: Annotated[str, typer.Argument(help="Exact gene symbol or feature ID")],
    organism: Annotated[str, typer.Option()] = "Homo sapiens",
    tissue: Annotated[str | None, typer.Option()] = None,
    cell_type: Annotated[str | None, typer.Option()] = None,
    disease: Annotated[str | None, typer.Option()] = None,
    assay: Annotated[str | None, typer.Option()] = None,
    dataset_id: Annotated[str | None, typer.Option()] = None,
    census_version: Annotated[str, typer.Option()] = "stable",
    max_cells: Annotated[int, typer.Option(min=1, max=50000)] = 5000,
    include_non_primary: Annotated[bool, typer.Option("--include-non-primary")] = False,
    json_output: Annotated[Path | None, typer.Option("--json")] = Path("census-gene-preview.json"),
    html_report: Annotated[Path | None, typer.Option("--html")] = Path("census-gene-preview.html"),
) -> None:
    result = preview_census_gene(
        CensusQuery(
            organism=organism,
            gene=gene,
            tissue=tissue,
            cell_type=cell_type,
            disease=disease,
            assay=assay,
            dataset_id=dataset_id,
            primary_only=not include_non_primary,
            census_version=census_version,
            max_cells=max_cells,
        )
    )
    if json_output:
        json_output.write_text(result.model_dump_json(indent=2), encoding="utf-8")
        typer.echo(f"Wrote {json_output}")
    if html_report:
        write_census_report(result, html_report)
        typer.echo(f"Wrote {html_report}")
    typer.echo(
        f"{result.matched_gene}: {result.nonzero_sampled:,} non-zero values among "
        f"{result.sampled_cells:,} sampled cells ({result.total_matching_cells:,} matched)"
    )
