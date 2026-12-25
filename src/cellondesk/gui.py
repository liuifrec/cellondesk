from __future__ import annotations

import html
import importlib.util
import json
import sys
import webbrowser
from pathlib import Path, PureWindowsPath

import httpx

from ._version import __version__
from .assets import DownloadCancelled, download_asset, format_bytes
from .catalog_cache import SearchStats
from .census_report import write_census_report
from .desktop_tasks import run_read_task, run_task
from .h5ad_compat import H5ADInspection
from .h5ad_report import validate_export_destination, write_h5ad_report
from .manifest import write_hubmap_manifest
from .modality import PROFILE_LABELS
from .models import DataAsset, DatasetRecord
from .report import write_html_report
from .scientific_formats import inspect_scientific
from .sources.cellxgene_discover import DISCOVER_INDEX_URL, CellxGeneDiscoverClient
from .sources.census import CensusGenePreview, CensusQuery, preview_census_gene
from .sources.hubmap import SPATIAL_DATASET_TYPES, HuBMAPClient
from .sources.ucsc_cellbrowser import UCSCCellBrowserClient

CELLXGENE_DISCOVER_URL = "https://cellxgene.cziscience.com/datasets"
CELLXGENE_CENSUS_URL = "https://chanzuckerberg.github.io/cellxgene-census/"


def _short(value: str, limit: int = 90) -> str:
    """Bound user-supplied names and messages before handing them to Qt."""
    return " ".join(value[:limit].split()) + ("…" if len(value) > limit else "")


def _names(values: list[str], limit: int = 8) -> str:
    shown = ", ".join(_short(v, 48) for v in values[:limit])
    return shown + (f" and {len(values) - limit} more" if len(values) > limit else "")


def _review_summary(result: H5ADInspection) -> str:
    """Render a bounded set of summaries. Never walk the raw arrays or serialize the report."""
    sections = []

    def section(title: str, lines: list[str]) -> None:
        content = "<br>".join(html.escape(line) for line in lines)
        sections.append(f"<h3>{html.escape(title)}</h3><p>{content}</p>")

    sample = result.obs_sample
    scientific = result.scientific
    notes = result.warnings[:6]
    if result.provenance and not result.provenance.source_stat_unchanged:
        section("Source changed", ["Inspect the file again before using these results."])
    if result.marker_panel:
        panel = result.marker_panel
        marker_lines = [
            (
                f"{len(panel.features)} matched in {_short(panel.matrix_source)} · "
                f"{len(panel.row_indices):,} of {result.n_obs:,} observations"
            ),
            _names([feature.label for feature in panel.features], 24) or "No matches",
            *[_short(w, 200) for w in panel.warnings[:4]],
        ]
        if len(panel.warnings) > 4:
            marker_lines.append(f"See the exported report for {len(panel.warnings) - 4} more notes.")
        section("Marker panel", marker_lines)

    coverage = [f"{len(result.obs_columns)} of {len(result.obs_column_names)} fields summarized"]
    if sample:
        count = len(sample.row_indices)
        coverage.insert(0, f"{count:,} of {sample.total_rows:,} rows used for metadata summaries")
        if count < sample.total_rows:
            coverage.append("Evenly spaced sample. Rare categories can be missed.")
    column = next((c for c in result.obs_columns if c.name == result.likely_annotation), None)
    if column:
        if column.numeric:
            if column.numeric.median is not None:
                coverage.append(f"Median {_short(column.name)} · {column.numeric.median:,.4g}")
        else:
            labels = [
                f"“{_short(v.value, 48)}” ({v.count:,})"
                for v in column.top_values
                if not v.is_missing
            ]
            if labels:
                coverage.append(f"Top {_short(column.name)} labels · " + " · ".join(labels[:5]))
        if column.missing_values is not None:
            coverage.append(f"{column.missing_values:,} missing values in {_short(column.name)}")
    if result.obs_column_names:
        coverage.append("Observation fields · " + _names(result.obs_column_names))
    section("Observation metadata", coverage)

    if scientific:
        profile_labels = [
            f"{PROFILE_LABELS.get(p.profile, p.profile)} ({p.state})" for p in scientific.profiles
        ]
        available = list(
            dict.fromkeys(c.title for c in scientific.capabilities if c.state == "available")
        )
        views = ["Profiles · " + (", ".join(profile_labels) or "Unclassified")]
        if available:
            views.append("Available · " + ", ".join(available))
        for embedding in result.embeddings:
            views.append(
                f"{_short(embedding.key)} · {len(embedding.sampled_points):,} plotted "
                f"of {embedding.total_points:,} rows"
            )
        section("Dashboard views", views)
        if scientific.modules:
            modules = [
                f"{_short(m.name)} · {m.observations:,} observations × {m.features:,} features"
                for m in scientific.modules
            ]
            maps = [
                f"{_short(c.module)} / {c.axis} · {c.state.replace('_', ' ')} "
                f"({c.checked:,} of {c.total:,} checked)"
                for c in scientific.correspondence
            ]
            section(
                "MuData modules and axis maps",
                modules + maps + ["Map checks do not establish biological pairing."],
            )
        notes += scientific.warnings[:4]
    note_count = len(result.warnings) + (len(scientific.warnings) if scientific else 0)
    if notes:
        section(
            f"Checks and limitations · showing {len(notes)} of {note_count}",
            [_short(note, 260) for note in notes],
        )
    return "".join(sections)


def _create_window():
    """Build a desktop window in an existing QApplication."""
    from PySide6.QtCore import QSignalBlocker, Qt, QUrl
    from PySide6.QtGui import QDesktopServices
    from PySide6.QtWidgets import (
        QCheckBox,
        QComboBox,
        QFileDialog,
        QFormLayout,
        QHBoxLayout,
        QInputDialog,
        QLabel,
        QLineEdit,
        QMainWindow,
        QMessageBox,
        QPushButton,
        QSpinBox,
        QSplitter,
        QTableWidget,
        QTableWidgetItem,
        QTabWidget,
        QTextEdit,
        QVBoxLayout,
        QWidget,
    )

    from .discovery_gui import DiscoveryWidget

    class Window(QMainWindow):
        def __init__(self) -> None:
            super().__init__()
            self.setWindowTitle(f"CellOnDesk {__version__}")
            self.setStyleSheet("""
                QTabBar::tab { padding: 8px 12px; }
                QTabBar::tab:selected { border-bottom: 3px solid #13847c; font-weight: bold; }
                QLineEdit, QComboBox, QSpinBox { min-height: 25px; }
                QPushButton { min-height: 24px; padding: 1px 7px; }
                QPushButton#primaryAction { font-weight: bold; padding: 2px 12px; }
                QPushButton#primaryAction:enabled {
                    background: #096e69; color: white; border: 1px solid #096e69;
                    border-radius: 4px;
                }
                QPushButton#primaryAction:hover:enabled { background: #075953; }
                QPushButton#primaryAction:focus { border: 2px solid #e39b3e; }
                QGroupBox#startCard {
                    border: 1px solid #91b9b8; border-radius: 8px;
                    margin-top: 14px; padding: 19px 12px 10px;
                }
                QGroupBox#startCard::title {
                    subcontrol-origin: margin; subcontrol-position: top left;
                    margin-left: 13px; padding: 4px 8px; font-weight: bold;
                    color: white; background: #185759; border-radius: 3px;
                }
                QTableView { selection-background-color: #146d70; selection-color: white; }
            """)
            self.resize(1380, 840)
            self.records: list[DatasetRecord] = []
            self.cellxgene_records: list[DatasetRecord] = []
            self.ucsc_records: list[DatasetRecord] = []
            self.census_preview: CensusGenePreview | None = None
            self.h5ad_inspection: H5ADInspection | None = None
            self.h5ad_path: Path | None = None

            self.tabs = QTabWidget()
            self.discovery = DiscoveryWidget(self)
            self.discovery.local_requested.connect(self.open_local)
            self.discovery.demo_requested.connect(self.try_demo)
            self.discovery.kidney_requested.connect(lambda: self.try_demo(kidney=True))
            self.discovery.csv_button.clicked.connect(self.export_shortlist)
            self.discovery.resolve_requested.connect(self.resolve_discovery_files)
            self.discovery.manifest_requested.connect(self.export_discovery_manifest)
            self.discovery.portal_requested.connect(
                lambda record: webbrowser.open(record.portal_url) if record.portal_url else None
            )
            self.tabs.addTab(self.discovery, "Discovery")
            self.tabs.addTab(self._build_hubmap_tab(), "HuBMAP")
            self.tabs.addTab(self._build_cellxgene_tab(), "CELLxGENE")
            self.tabs.addTab(self._build_ucsc_tab(), "UCSC Cell Browser")
            self.tabs.addTab(self._build_h5ad_tab(), "Local H5AD / H5MU")
            self.demo_button = QPushButton("Try demo")
            self.demo_button.setToolTip(
                "Save and open an offline dashboard with synthetic data. No input file required."
            )
            self.demo_button.clicked.connect(self.try_demo)
            self.kidney_button = QPushButton("Kidney example ↓ 4.2 MiB")
            self.kidney_button.setToolTip(
                "Download a public mouse kidney Slide-seqV2 file from CELLxGENE, "
                "verify its checksum and open a local marker dashboard. Only the report is kept."
            )
            self.kidney_button.clicked.connect(lambda: self.try_demo(kidney=True))
            demos = QWidget()
            actions = QHBoxLayout(demos)
            actions.setContentsMargins(0, 0, 0, 0)
            actions.addWidget(self.demo_button)
            actions.addWidget(self.kidney_button)
            self.tabs.setCornerWidget(demos)
            self.setCentralWidget(self.tabs)
            self.statusBar().showMessage("Ready")

        def closeEvent(self, event) -> None:
            self.discovery.shutdown()
            super().closeEvent(event)

        def resolve_discovery_files(self, record: DatasetRecord) -> None:
            client_type = {"HuBMAP": HuBMAPClient, "CELLxGENE Discover": CellxGeneDiscoverClient,
                           "UCSC Cell Browser": UCSCCellBrowserClient}[record.source]

            def resolve():
                with client_type() as client:
                    return client.resolve_assets(record)

            try:
                assets = run_read_task(self, "Finding files for selected dataset", resolve)
            except (httpx.HTTPError, OSError, ValueError, TypeError, RuntimeError) as exc:
                QMessageBox.critical(self, "File lookup failed", str(exc))
                return
            direct = [asset for asset in assets if not asset.raw.get("transfer_method")]
            if (
                record.source != "CELLxGENE Discover"
                or record.provenance.get("metadata_url") == DISCOVER_INDEX_URL
            ):
                record.asset_status = "verified" if direct else "checked_no_direct"
                if direct and "Direct download (verified)" not in record.acquisition_methods:
                    record.acquisition_methods.append("Direct download (verified)")
            self.discovery.set_records(list(self.discovery.model.records))
            if not assets:
                self._no_assets(record, "No direct files found among checked candidates. This is not proof of transfer-only access.")
                return
            self._download_asset_choice(assets, f"{record.source} files")

        def export_shortlist(self) -> None:
            from .shortlist import write_catalog, write_shortlist

            rows = self.discovery.displayed_records()
            if not rows:
                return
            filename, selected_type = QFileDialog.getSaveFileName(
                self, "Save visible discovery results", "cellondesk-results", "Interactive HTML (*.html);;CSV files (*.csv)"
            )
            if not filename:
                return
            try:
                destination = Path(filename)
                if not destination.suffix:
                    destination = destination.with_suffix(".csv" if "csv" in selected_type else ".html")
                    if destination.exists():
                        raise ValueError("Choose the full filename to confirm replacing an existing file.")
                writer = write_catalog if destination.suffix.casefold() == ".html" else write_shortlist
                run_task(self, "Saving results", lambda _c, _p: writer(rows, destination))
            except (OSError, ValueError) as exc:
                QMessageBox.critical(self, "Could not save results", str(exc))
                return
            self.statusBar().showMessage(f"Saved {len(rows)} visible results to {destination}")

        def export_discovery_manifest(self, record: DatasetRecord) -> None:
            filename, _ = QFileDialog.getSaveFileName(
                self, "Export HuBMAP CLT manifest", "hubmap-manifest.txt", "Text files (*.txt)"
            )
            if filename:
                try:
                    write_hubmap_manifest([record], Path(filename))
                except (OSError, ValueError) as exc:
                    QMessageBox.critical(self, "Manifest export failed", str(exc))

        def _build_hubmap_tab(self) -> QWidget:
            root = QWidget()
            layout = QVBoxLayout(root)
            helper = QLabel(
                "Search published HuBMAP datasets. Ordinary organ names such as kidney are mapped "
                "to HuBMAP codes. Use Find data products to resolve verified public files and "
                "download them directly into CellOnDesk."
            )
            helper.setWordWrap(True)
            layout.addWidget(helper)

            controls = QHBoxLayout()
            self.dataset_type = QComboBox()
            self.dataset_type.setEditable(True)
            self.dataset_type.addItem("")
            self.dataset_type.addItems(SPATIAL_DATASET_TYPES)
            self.organ = QLineEdit()
            self.organ.setPlaceholderText("kidney, spleen, LK, RK, ...")
            self.limit = QSpinBox()
            self.limit.setRange(1, 1000)
            self.limit.setValue(50)
            search_button = QPushButton("Search HuBMAP")
            products_button = QPushButton("Find data products")
            open_button = QPushButton("Open portal")
            manifest_button = QPushButton("Export CLT manifest")
            report_button = QPushButton("Export HTML summary")
            for widget in (
                QLabel("Assay"),
                self.dataset_type,
                QLabel("Organ"),
                self.organ,
                QLabel("Limit"),
                self.limit,
                search_button,
                products_button,
                open_button,
                manifest_button,
                report_button,
            ):
                controls.addWidget(widget)
            layout.addLayout(controls)

            splitter = QSplitter(Qt.Orientation.Vertical)
            self.table = QTableWidget(0, 6)
            self.table.setHorizontalHeaderLabels(
                ["HuBMAP ID", "Type", "Organ", "Status", "Access", "Title"]
            )
            self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
            self.table.setSelectionMode(QTableWidget.SelectionMode.ExtendedSelection)
            self.details = QTextEdit()
            self.details.setReadOnly(True)
            splitter.addWidget(self.table)
            splitter.addWidget(self.details)
            layout.addWidget(splitter)

            search_button.clicked.connect(self.search_hubmap)
            products_button.clicked.connect(self.download_hubmap_product)
            open_button.clicked.connect(self.open_selected_hubmap)
            manifest_button.clicked.connect(self.export_manifest)
            report_button.clicked.connect(self.export_report)
            self.table.itemSelectionChanged.connect(self.show_hubmap_details)
            self.table.itemDoubleClicked.connect(lambda _item: self.download_hubmap_product())
            return root

        def _build_cellxgene_tab(self) -> QWidget:
            root = QWidget()
            layout = QVBoxLayout(root)
            helper = QLabel(
                "Search the public CELLxGENE Discover index directly. For datasets whose public "
                "index exposes downloadable assets, CellOnDesk can download the H5AD itself and "
                "send it straight to Local H5AD."
            )
            helper.setWordWrap(True)
            layout.addWidget(helper)

            filter_row = QHBoxLayout()
            self.cxg_tissue = QLineEdit()
            self.cxg_tissue.setPlaceholderText("kidney, lung, blood, ...")
            self.cxg_disease = QLineEdit()
            self.cxg_disease.setPlaceholderText("normal, cancer, ...")
            self.cxg_organism = QLineEdit()
            self.cxg_organism.setPlaceholderText("Homo sapiens, Mus musculus, ...")
            self.cxg_cell_type = QLineEdit()
            self.cxg_cell_type.setPlaceholderText("T cell, endothelial cell, ...")
            for widget in (
                QLabel("Tissue"),
                self.cxg_tissue,
                QLabel("Disease"),
                self.cxg_disease,
                QLabel("Organism"),
                self.cxg_organism,
                QLabel("Cell type"),
                self.cxg_cell_type,
            ):
                filter_row.addWidget(widget)
            layout.addLayout(filter_row)

            action_row = QHBoxLayout()
            self.cxg_query = QLineEdit()
            self.cxg_query.setPlaceholderText("Optional text search")
            self.cxg_limit = QSpinBox()
            self.cxg_limit.setRange(1, 500)
            self.cxg_limit.setValue(50)
            search_button = QPushButton("Search CELLxGENE")
            products_button = QPushButton("Find / download data")
            portal_button = QPushButton("Open Discover")
            for widget in (
                QLabel("Text"),
                self.cxg_query,
                QLabel("Limit"),
                self.cxg_limit,
                search_button,
                products_button,
                portal_button,
            ):
                action_row.addWidget(widget)
            layout.addLayout(action_row)

            self.cxg_table = QTableWidget(0, 5)
            self.cxg_table.setHorizontalHeaderLabels(
                ["Dataset", "Assay", "Tissue", "Access", "Title"]
            )
            self.cxg_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
            self.cxg_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
            self.cxg_details = QTextEdit()
            self.cxg_details.setReadOnly(True)
            cxg_splitter = QSplitter(Qt.Orientation.Vertical)
            cxg_splitter.addWidget(self.cxg_table)
            cxg_splitter.addWidget(self.cxg_details)
            layout.addWidget(cxg_splitter)

            census_available = importlib.util.find_spec("cellxgene_census") is not None
            census_status = QLabel(
                "Optional Census/SOMA gene preview is available in this environment."
                if census_available
                else "Optional native Census/SOMA is not bundled in the Windows installer. "
                "Discover search and public file downloads do not require it."
            )
            census_status.setWordWrap(True)
            layout.addWidget(census_status)

            census_query = QWidget()
            census_form = QFormLayout(census_query)
            self.census_gene = QLineEdit()
            self.census_gene.setPlaceholderText("Gene, e.g. CD3D")
            self.census_tissue = QLineEdit()
            self.census_tissue.setPlaceholderText("Optional exact tissue label")
            self.census_cell_type = QLineEdit()
            self.census_cell_type.setPlaceholderText("Optional exact cell type")
            self.census_max_cells = QSpinBox()
            self.census_max_cells.setRange(100, 50000)
            self.census_max_cells.setValue(5000)
            census_form.addRow("Census gene", self.census_gene)
            census_form.addRow("Census tissue", self.census_tissue)
            census_form.addRow("Census cell type", self.census_cell_type)
            census_form.addRow("Max cells", self.census_max_cells)
            layout.addWidget(census_query)

            census_controls = QHBoxLayout()
            preview_button = QPushButton("Run bounded Census preview")
            export_button = QPushButton("Export Census HTML")
            docs_button = QPushButton("Census documentation")
            preview_button.setEnabled(census_available)
            export_button.setEnabled(census_available)
            census_controls.addWidget(preview_button)
            census_controls.addWidget(export_button)
            census_controls.addWidget(docs_button)
            census_controls.addStretch(1)
            layout.addLayout(census_controls)

            self.census_details = QTextEdit()
            self.census_details.setReadOnly(True)
            self.census_details.setMaximumHeight(130)
            layout.addWidget(self.census_details)

            search_button.clicked.connect(self.search_cellxgene)
            products_button.clicked.connect(self.download_cellxgene_product)
            portal_button.clicked.connect(lambda: webbrowser.open(CELLXGENE_DISCOVER_URL))
            preview_button.clicked.connect(self.run_census_preview)
            export_button.clicked.connect(self.export_census_html)
            docs_button.clicked.connect(lambda: webbrowser.open(CELLXGENE_CENSUS_URL))
            self.cxg_table.itemSelectionChanged.connect(self.show_cellxgene_details)
            self.cxg_table.itemDoubleClicked.connect(lambda _item: self.download_cellxgene_product())
            return root

        def _build_ucsc_tab(self) -> QWidget:
            root = QWidget()
            layout = QVBoxLayout(root)
            helper = QLabel(
                "Search the UCSC Cell Browser public catalog. CellOnDesk resolves available matrix, "
                "metadata and coordinate files and downloads them directly when possible."
            )
            helper.setWordWrap(True)
            layout.addWidget(helper)

            controls = QHBoxLayout()
            self.ucsc_query = QLineEdit()
            self.ucsc_query.setPlaceholderText("Keyword, project, assay, disease, ...")
            self.ucsc_organ = QLineEdit()
            self.ucsc_organ.setPlaceholderText("kidney, brain, blood, ...")
            self.ucsc_organism = QLineEdit()
            self.ucsc_organism.setPlaceholderText("Human, mouse, ...")
            self.ucsc_limit = QSpinBox()
            self.ucsc_limit.setRange(1, 500)
            self.ucsc_limit.setValue(50)
            search_button = QPushButton("Search UCSC")
            products_button = QPushButton("Find / download data")
            portal_button = QPushButton("Open portal")
            for widget in (
                QLabel("Search"),
                self.ucsc_query,
                QLabel("Organ"),
                self.ucsc_organ,
                QLabel("Organism"),
                self.ucsc_organism,
                QLabel("Limit"),
                self.ucsc_limit,
                search_button,
                products_button,
                portal_button,
            ):
                controls.addWidget(widget)
            layout.addLayout(controls)

            splitter = QSplitter(Qt.Orientation.Vertical)
            self.ucsc_table = QTableWidget(0, 5)
            self.ucsc_table.setHorizontalHeaderLabels(
                ["Dataset", "Assay", "Organ", "Access", "Title"]
            )
            self.ucsc_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
            self.ucsc_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
            self.ucsc_details = QTextEdit()
            self.ucsc_details.setReadOnly(True)
            splitter.addWidget(self.ucsc_table)
            splitter.addWidget(self.ucsc_details)
            layout.addWidget(splitter)

            search_button.clicked.connect(self.search_ucsc)
            products_button.clicked.connect(self.download_ucsc_product)
            portal_button.clicked.connect(self.open_selected_ucsc)
            self.ucsc_table.itemSelectionChanged.connect(self.show_ucsc_details)
            self.ucsc_table.itemDoubleClicked.connect(lambda _item: self.download_ucsc_product())
            return root

        def _build_h5ad_tab(self) -> QWidget:
            root = QWidget()
            layout = QVBoxLayout(root)
            heading = QLabel("Inspect a local dataset")
            heading.setStyleSheet("font-size: 22px; font-weight: 600; margin: 8px 0;")
            layout.addWidget(heading)
            controls = QHBoxLayout()
            choose_button = QPushButton("Choose H5AD / H5MU")
            self.h5ad_file_label = QLineEdit()
            self.h5ad_file_label.setReadOnly(True)
            self.h5ad_file_label.setPlaceholderText(
                "Choose or download a native .h5ad / .h5mu file"
            )
            self.h5ad_inspect_button = QPushButton("Inspect")
            self.h5ad_inspect_button.setObjectName("primaryAction")
            self.h5ad_inspect_button.setEnabled(False)
            controls.addWidget(choose_button)
            controls.addWidget(self.h5ad_file_label, 1)
            controls.addWidget(self.h5ad_inspect_button)
            layout.addLayout(controls)

            options = QHBoxLayout()
            self.annotation_choices = QComboBox()
            self.annotation_choices.setEditable(True)
            self.annotation_choices.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
            self.annotation_choices.setToolTip(
                "Select a field after inspecting or type its exact name. "
                "The list suggests up to 250 fields. Leave blank to auto-detect."
            )
            self.h5ad_annotation = self.annotation_choices.lineEdit()
            self.h5ad_annotation.setPlaceholderText("Auto-detect or enter a field")
            self.h5ad_max_points = QSpinBox()
            self.h5ad_max_points.setRange(100, 50000)
            self.h5ad_max_points.setValue(5000)
            self.h5ad_modality = QLineEdit()
            self.h5ad_modality.setPlaceholderText("Optional, e.g. rna, atac")
            self.h5ad_modality.setToolTip(
                "Comma-separated profiles: "
                + ", ".join(PROFILE_LABELS)
                + ". Manual interpretation cannot supply missing data, units, transforms or pairing."
            )
            options.addWidget(QLabel("Annotation"))
            options.addWidget(self.annotation_choices, 2)
            options.addWidget(QLabel("Max points"))
            options.addWidget(self.h5ad_max_points)
            options.addWidget(QLabel("Manual profiles"))
            options.addWidget(self.h5ad_modality, 2)
            layout.addLayout(options)

            markers = QHBoxLayout()
            self.h5ad_markers = QLineEdit()
            self.h5ad_markers.setPlaceholderText("Optional H5AD features, e.g. CD3D, MS4A1, LYZ")
            self.h5ad_markers.setToolTip(
                "Enter up to 24 comma-separated features. Compare by annotation and explore "
                "overlays in the offline HTML dashboard. Samples at most 5,000 observations."
            )
            self.layer_choices = QComboBox()
            self.layer_choices.setEditable(True)
            self.layer_choices.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
            self.h5ad_layer = self.layer_choices.lineEdit()
            self.h5ad_layer.setPlaceholderText("X (default)")
            self.layer_choices.setToolTip(
                "Marker panel only. Leave blank to use X. The list suggests up to 250 layers."
            )
            markers.addWidget(QLabel("Marker panel"))
            markers.addWidget(self.h5ad_markers, 3)
            markers.addWidget(QLabel("Layer"))
            markers.addWidget(self.layer_choices, 1)
            layout.addLayout(markers)

            summary = QWidget()
            summary_form = QFormLayout(summary)
            self.h5ad_shape_label = QLabel()
            self.h5ad_matrix_label = QLabel()
            self.h5ad_layers_label = QLabel()
            self.h5ad_embeddings_label = QLabel()
            self.h5ad_annotation_label = QLabel()
            for key, label in (
                ("Shape", self.h5ad_shape_label),
                ("Matrix", self.h5ad_matrix_label),
                ("Layers", self.h5ad_layers_label),
                ("Embedding previews", self.h5ad_embeddings_label),
                ("Selected annotation", self.h5ad_annotation_label),
            ):
                label.setTextFormat(Qt.TextFormat.PlainText)
                label.setWordWrap(True)
                summary_form.addRow(key, label)
            self.h5ad_summary = summary
            layout.addWidget(summary)
            self.h5ad_details = QTextEdit()
            self.h5ad_details.setReadOnly(True)
            self.h5ad_details.document().setDocumentMargin(12)
            layout.addWidget(self.h5ad_details, 1)

            actions = QHBoxLayout()
            self.h5ad_html_button = QPushButton("Export HTML")
            self.h5ad_html_button.setObjectName("primaryAction")
            self.h5ad_json_button = QPushButton("Export JSON")
            self.h5ad_open_export = QCheckBox("Open HTML after saving")
            actions.addWidget(self.h5ad_html_button)
            actions.addWidget(self.h5ad_json_button)
            actions.addWidget(self.h5ad_open_export)
            privacy = QLabel(
                "Exports include the local path and sampled metadata. Review before sharing."
            )
            privacy.setWordWrap(True)
            actions.addWidget(privacy, 1)
            layout.addLayout(actions)

            choose_button.clicked.connect(self.choose_h5ad)
            self.h5ad_inspect_button.clicked.connect(self.inspect_h5ad_file)
            self.h5ad_html_button.clicked.connect(self.export_h5ad_html)
            self.h5ad_json_button.clicked.connect(self.export_h5ad_json)
            self.h5ad_max_points.valueChanged.connect(self._clear_inspection)
            for field in (
                self.h5ad_annotation,
                self.h5ad_modality,
                self.h5ad_markers,
                self.h5ad_layer,
            ):
                field.textChanged.connect(self._clear_inspection)
            self._clear_inspection()
            return root

        def _clear_inspection(self) -> None:
            self.h5ad_inspection = None
            self.h5ad_inspect_button.setEnabled(self.h5ad_path is not None)
            is_h5ad = self.h5ad_path is not None and self.h5ad_path.suffix.casefold() == ".h5ad"
            self.h5ad_markers.setEnabled(is_h5ad)
            self.layer_choices.setEnabled(is_h5ad)
            self.h5ad_summary.hide()
            self.h5ad_html_button.setEnabled(False)
            self.h5ad_json_button.setEnabled(False)
            if self.h5ad_path:
                self.statusBar().showMessage("Click Inspect to refresh the preview.")
            heading = (
                "Click Inspect to refresh the preview"
                if self.h5ad_path
                else "Choose a file and click Inspect"
            )
            self.h5ad_details.setHtml(
                f"<h3>{heading}</h3>"
                "<p>Start with the default settings. The file stays on your computer "
                "and is opened read-only. Inspection uses bounded samples.</p>"
                "<p>After inspection, pick a metadata field from Annotation. For an H5AD, "
                "enter up to 24 markers and optionally select a layer. Click Inspect again "
                "to refresh the preview.</p>"
                "<p>Export HTML for an interactive offline dashboard or JSON for the full "
                "inspection record.</p>"
                "<p>Use Try demo to explore a synthetic example without a data file.</p>"
            )

        def _select_local_file(self, path: Path) -> None:
            self.h5ad_path = path
            self.h5ad_file_label.setText(str(path))
            for box in (self.annotation_choices, self.layer_choices):
                box.clear()
                box.clearEditText()
            self.h5ad_markers.clear()
            self.h5ad_modality.clear()
            self._clear_inspection()
            self.statusBar().showMessage("Ready to inspect " + path.name)

        @staticmethod
        def _set_choices(box: QComboBox, values: list[str]) -> None:
            # Preserve free-text input. Suggestions must never alter an inspection's parameters.
            editor = box.lineEdit()
            text = editor.text()
            with QSignalBlocker(editor):
                box.clear()
                box.addItem("")
                box.addItems([name for name in values[:250] if len(name) <= 160])
                index = box.findText(text)
                if index >= 0:
                    box.setCurrentIndex(index)
                else:
                    box.setEditText(text)

        def _open_dashboard(self, destination: Path) -> None:
            url = QUrl.fromLocalFile(str(destination.absolute()))
            if not QDesktopServices.openUrl(url):
                QMessageBox.information(self, "Open manually", f"Dashboard saved to {destination}")

        def try_demo(self, *, kidney: bool = False) -> None:
            filename, _ = QFileDialog.getSaveFileName(
                self,
                "Download CELLxGENE kidney example and save HTML" if kidney else "Save and open synthetic demo",
                "cellondesk-kidney.html" if kidney else "cellondesk-demo.html",
                "HTML files (*.html)",
            )
            if not filename:
                return
            destination = Path(filename)
            try:
                if destination.suffix.casefold() != ".html":
                    raise ValueError("Choose a file ending in .html for the demo dashboard.")
                from .demo import write_demo, write_kidney_demo

                if kidney:
                    run_task(
                        self, "Downloading and checking the public kidney example",
                        lambda c, p: write_kidney_demo(destination, cancelled=c, progress=p),
                        cancellable=True,
                    )
                else:
                    run_task(self, "Building demo dashboard", lambda _c, _p: write_demo(destination))
            except DownloadCancelled:
                self.statusBar().showMessage("Cancelled. No example saved.")
                return
            except (ImportError, OSError, RuntimeError, ValueError, httpx.HTTPError) as exc:
                QMessageBox.critical(self, "Could not create demo", str(exc))
                return
            self._open_dashboard(destination)

        def search_hubmap(self) -> None:
            criteria = {
                "dataset_type": self.dataset_type.currentText().strip() or None,
                "organ": self.organ.text().strip() or None,
                "status": "Published",
                "limit": self.limit.value(),
            }

            def query():
                with HuBMAPClient() as client:
                    records = client.search_datasets(**criteria)
                    return records, client.last_search

            try:
                self.records, stats = run_read_task(self, "HuBMAP search", query)
            except (httpx.HTTPError, ValueError, TypeError, RuntimeError) as exc:
                QMessageBox.critical(self, "HuBMAP search failed", str(exc))
                return
            self.table.clearSelection()
            self.details.clear()
            self.table.setRowCount(len(self.records))
            for row, record in enumerate(self.records):
                self._set_row(
                    self.table,
                    row,
                    [
                        record.dataset_id,
                        record.dataset_type or "",
                        record.organ or "",
                        record.status or "",
                        record.access_level or "Not reported",
                        record.title,
                    ],
                )
            self.table.resizeColumnsToContents()
            if self.records:
                self.table.selectRow(0)
            self._show_search_status("HuBMAP", stats)

        def _show_search_status(self, source: str, stats: SearchStats) -> None:
            scope = "catalog/query traversal complete" if stats.complete else "PARTIAL coverage"
            message = f"{source}: {stats.returned} returned / {stats.matched} matched; {scope}"
            if stats.truncated:
                message += "; display limit applied"
            if stats.warnings:
                message += "; " + stats.warnings[0]
            self.statusBar().showMessage(message)
            self.statusBar().setToolTip("\n".join(stats.warnings))

        def selected_records(self) -> list[DatasetRecord]:
            rows = sorted({index.row() for index in self.table.selectedIndexes()})
            return [self.records[row] for row in rows] if rows else self.records

        def _selected_record(self, table: QTableWidget, records: list[DatasetRecord], source: str) -> DatasetRecord | None:
            rows = sorted({index.row() for index in table.selectedIndexes()})
            if not rows:
                QMessageBox.information(self, "No dataset selected", f"Select a {source} row first.")
                return None
            return records[rows[0]]

        def open_selected_hubmap(self) -> None:
            record = self._selected_record(self.table, self.records, "HuBMAP")
            if record and record.portal_url:
                webbrowser.open(record.portal_url)

        def download_hubmap_product(self) -> None:
            record = self._selected_record(self.table, self.records, "HuBMAP")
            if record is None:
                return

            def resolve():
                with HuBMAPClient() as client:
                    return client.resolve_assets(record)

            try:
                assets = run_read_task(self, "Finding HuBMAP files", resolve)
            except (httpx.HTTPError, OSError, ValueError, TypeError) as exc:
                QMessageBox.critical(self, "HuBMAP product lookup failed", str(exc))
                return
            if not assets:
                self._no_assets(record, "No verified public direct files were found for this record or its indexed descendants.")
                return
            self._download_asset_choice(assets, "HuBMAP data products")

        def export_manifest(self) -> None:
            if not self.records:
                QMessageBox.information(self, "Nothing to export", "Run a search first.")
                return
            filename, _ = QFileDialog.getSaveFileName(
                self, "Export HuBMAP CLT manifest", "hubmap-manifest.txt", "Text files (*.txt)"
            )
            if filename:
                write_hubmap_manifest(self.selected_records(), Path(filename))
                self.statusBar().showMessage(f"Wrote {filename}")

        def export_report(self) -> None:
            if not self.records:
                QMessageBox.information(self, "Nothing to export", "Run a search first.")
                return
            filename, _ = QFileDialog.getSaveFileName(
                self, "Export CellOnDesk HTML summary", "web_summary.html", "HTML files (*.html)"
            )
            if filename:
                write_html_report(
                    self.selected_records(),
                    Path(filename),
                    query={
                        "source": "HuBMAP",
                        "dataset_type": self.dataset_type.currentText().strip() or None,
                        "organ": self.organ.text().strip() or None,
                        "status": "Published",
                        "limit": self.limit.value(),
                    },
                )
                self.statusBar().showMessage(f"Wrote {filename}")

        def show_hubmap_details(self) -> None:
            self._show_record_details(self.table, self.records, self.details)

        def search_cellxgene(self) -> None:
            criteria = {
                "tissue": self.cxg_tissue.text().strip() or None,
                "disease": self.cxg_disease.text().strip() or None,
                "organism": self.cxg_organism.text().strip() or None,
                "cell_type": self.cxg_cell_type.text().strip() or None,
                "query": self.cxg_query.text().strip() or None,
                "limit": self.cxg_limit.value(),
            }

            def query():
                with CellxGeneDiscoverClient() as client:
                    records = client.search_datasets(**criteria)
                    return records, client.last_search

            try:
                self.cellxgene_records, stats = run_read_task(self, "CELLxGENE search", query)
            except (httpx.HTTPError, TypeError, ValueError, RuntimeError) as exc:
                QMessageBox.critical(self, "CELLxGENE Discover search failed", str(exc))
                return
            self.cxg_table.clearSelection()
            self.cxg_details.clear()
            self.cxg_table.setRowCount(len(self.cellxgene_records))
            for row, record in enumerate(self.cellxgene_records):
                self._set_row(
                    self.cxg_table,
                    row,
                    [
                        record.dataset_id,
                        record.dataset_type or "",
                        record.organ or "",
                        record.access_level or "public",
                        record.title,
                    ],
                )
            self.cxg_table.resizeColumnsToContents()
            if self.cellxgene_records:
                self.cxg_table.selectRow(0)
            self._show_search_status("CELLxGENE", stats)

        def download_cellxgene_product(self) -> None:
            record = self._selected_record(self.cxg_table, self.cellxgene_records, "CELLxGENE")
            if record is None:
                return

            def resolve():
                with CellxGeneDiscoverClient() as client:
                    return client.resolve_assets(record)

            try:
                assets = run_read_task(self, "Finding CELLxGENE files", resolve)
            except (httpx.HTTPError, OSError, ValueError, TypeError) as exc:
                QMessageBox.critical(self, "CELLxGENE product lookup failed", str(exc))
                return
            if not assets:
                self._no_assets(
                    record,
                    "The public dataset index did not expose a direct file asset for this dataset. "
                    "The Discover page remains available as a fallback.",
                )
                return
            self._download_asset_choice(assets, "CELLxGENE data products")

        def show_cellxgene_details(self) -> None:
            self._show_record_details(self.cxg_table, self.cellxgene_records, self.cxg_details)

        def run_census_preview(self) -> None:
            gene = self.census_gene.text().strip()
            if not gene:
                QMessageBox.information(self, "Gene required", "Enter a gene first.")
                return
            query = CensusQuery(
                gene=gene,
                tissue=self.census_tissue.text().strip() or None,
                cell_type=self.census_cell_type.text().strip() or None,
                max_cells=self.census_max_cells.value(),
            )
            try:
                self.census_preview = run_read_task(
                    self, "Census gene preview", lambda: preview_census_gene(query)
                )
            except (RuntimeError, ValueError, OSError) as exc:
                QMessageBox.critical(self, "CELLxGENE Census preview failed", str(exc))
                return
            self.census_details.setPlainText(self.census_preview.model_dump_json(indent=2))

        def export_census_html(self) -> None:
            if self.census_preview is None:
                QMessageBox.information(self, "Nothing to export", "Run a Census preview first.")
                return
            filename, _ = QFileDialog.getSaveFileName(
                self, "Export CELLxGENE Census HTML", "cellxgene-census-summary.html", "HTML files (*.html)"
            )
            if filename:
                write_census_report(self.census_preview, Path(filename))

        def search_ucsc(self) -> None:
            if not any(
                (
                    self.ucsc_query.text().strip(),
                    self.ucsc_organ.text().strip(),
                    self.ucsc_organism.text().strip(),
                )
            ):
                QMessageBox.information(self, "Add a filter", "Enter a keyword, organ or organism first.")
                return
            criteria = {
                "query": self.ucsc_query.text().strip() or None,
                "organ": self.ucsc_organ.text().strip() or None,
                "organism": self.ucsc_organism.text().strip() or None,
                "limit": self.ucsc_limit.value(),
            }

            def query():
                with UCSCCellBrowserClient() as client:
                    records = client.search_datasets(**criteria)
                    return records, client.last_search

            try:
                self.ucsc_records, stats = run_read_task(self, "UCSC search", query)
            except (httpx.HTTPError, TypeError, ValueError, RuntimeError) as exc:
                QMessageBox.critical(self, "UCSC Cell Browser search failed", str(exc))
                return
            self.ucsc_table.clearSelection()
            self.ucsc_details.clear()
            self.ucsc_table.setRowCount(len(self.ucsc_records))
            for row, record in enumerate(self.ucsc_records):
                self._set_row(
                    self.ucsc_table,
                    row,
                    [
                        record.dataset_id,
                        record.dataset_type or "",
                        record.organ or "",
                        record.access_level or "public",
                        record.title,
                    ],
                )
            self.ucsc_table.resizeColumnsToContents()
            if self.ucsc_records:
                self.ucsc_table.selectRow(0)
            self._show_search_status("UCSC", stats)

        def download_ucsc_product(self) -> None:
            record = self._selected_record(self.ucsc_table, self.ucsc_records, "UCSC")
            if record is None:
                return

            def resolve():
                with UCSCCellBrowserClient() as client:
                    return client.resolve_assets(record)

            try:
                assets = run_read_task(self, "Finding UCSC files", resolve)
            except (httpx.HTTPError, OSError, ValueError, TypeError) as exc:
                QMessageBox.critical(self, "UCSC product lookup failed", str(exc))
                return
            if not assets:
                self._no_assets(record, "No directly downloadable matrix or metadata files were verified.")
                return
            self._download_asset_choice(assets, "UCSC Cell Browser files")

        def open_selected_ucsc(self) -> None:
            record = self._selected_record(self.ucsc_table, self.ucsc_records, "UCSC")
            if record and record.portal_url:
                webbrowser.open(record.portal_url)

        def show_ucsc_details(self) -> None:
            self._show_record_details(self.ucsc_table, self.ucsc_records, self.ucsc_details)

        def _download_asset_choice(self, assets: list[DataAsset], title: str) -> None:
            labels = [
                f"{asset.name} — {format_bytes(asset.size_bytes)}"
                + (f" — {asset.description}" if asset.description else "")
                for asset in assets
            ]
            choice, ok = QInputDialog.getItem(self, title, "Choose a file to download:", labels, 0, False)
            if not ok or not choice:
                return
            asset = assets[labels.index(choice)]
            filename, _ = QFileDialog.getSaveFileName(
                self,
                f"Save {asset.name}",
                PureWindowsPath(asset.name).name,
                "H5AD files (*.h5ad);;All files (*)" if asset.is_h5ad else "All files (*)",
            )
            if not filename:
                return
            destination = Path(filename)
            try:
                run_task(
                    self,
                    f"Downloading {asset.name}",
                    lambda cancelled, progress: download_asset(
                        asset, destination, progress=progress,
                        overwrite=True, cancelled=cancelled,
                    ),
                    cancellable=True,
                )
            except DownloadCancelled:
                self.statusBar().showMessage("Download cancelled; destination unchanged")
                return
            except (httpx.HTTPError, OSError, ValueError) as exc:
                QMessageBox.critical(self, "Download failed", str(exc))
                return
            self.statusBar().showMessage(f"Downloaded {destination}")
            if asset.is_h5ad or destination.suffix.casefold() in {".h5ad", ".h5mu"}:
                self._use_downloaded_h5ad(destination)
            else:
                QMessageBox.information(self, "Download complete", f"Saved:\n{destination}")

        def _use_downloaded_h5ad(self, path: Path) -> None:
            self._select_local_file(path)
            self.tabs.setCurrentIndex(4)
            answer = QMessageBox.question(
                self,
                "Scientific file downloaded",
                f"Saved {path.name}. Inspect it now with bounded memory?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if answer == QMessageBox.StandardButton.Yes:
                self.inspect_h5ad_file()

        def _no_assets(self, record: DatasetRecord, reason: str) -> None:
            message = f"{reason}\n\nOpen the source portal instead?"
            answer = QMessageBox.question(
                self,
                "No direct data product",
                message,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if answer == QMessageBox.StandardButton.Yes and record.portal_url:
                webbrowser.open(record.portal_url)

        def _set_row(self, table: QTableWidget, row: int, values: list[str]) -> None:
            for col, value in enumerate(values):
                table.setItem(row, col, QTableWidgetItem(value))

        def _show_record_details(
            self,
            table: QTableWidget,
            records: list[DatasetRecord],
            details: QTextEdit,
        ) -> None:
            rows = sorted({index.row() for index in table.selectedIndexes()})
            if rows:
                details.setPlainText(
                    json.dumps(records[rows[0]].model_dump(), indent=2, ensure_ascii=False)
                )
            else:
                details.clear()

        def open_local(self) -> None:
            self.tabs.setCurrentIndex(4)
            self.choose_h5ad()

        def choose_h5ad(self) -> None:
            filename, _ = QFileDialog.getOpenFileName(
                self, "Choose a scientific file", "", "H5AD / MuData files (*.h5ad *.h5mu);;All files (*)"
            )
            if not filename:
                return
            self._select_local_file(Path(filename))

        def inspect_h5ad_file(self) -> None:
            if self.h5ad_path is None:
                QMessageBox.information(
                    self, "No file selected", "Choose or download an H5AD / H5MU file first."
                )
                return
            source = self.h5ad_path
            annotation = self.h5ad_annotation.text().strip() or None
            max_points = self.h5ad_max_points.value()
            profiles = [
                value.strip() for value in self.h5ad_modality.text().split(",") if value.strip()
            ]
            marker_options = {}
            markers = self.h5ad_markers.text().strip()
            if markers and source.suffix.casefold() == ".h5ad":
                marker_options = {
                    "markers": markers,
                    "layer": self.h5ad_layer.text().strip() or None,
                }
            self._clear_inspection()
            try:
                self.h5ad_inspection = run_read_task(
                    self,
                    "Inspecting native scientific file",
                    lambda: inspect_scientific(
                        source,
                        annotation=annotation,
                        max_points=max_points,
                        modality_override=profiles,
                        **marker_options,
                    ),
                )
            except (OSError, RuntimeError, ValueError, KeyError, TypeError, IndexError) as exc:
                QMessageBox.critical(self, "Scientific inspection failed", str(exc))
                return

            result = self.h5ad_inspection
            self.h5ad_shape_label.setText(
                f"{result.storage_format} · {format_bytes(result.file_size_bytes)} · "
                f"{result.n_obs:,} observations × {result.n_vars:,} variables"
            )
            matrix = result.matrix
            matrix_text = _short(matrix.encoding)
            if result.storage_format == "H5AD":
                matrix_text += f" · shape {matrix.shape[0]:,} × {matrix.shape[1]:,}"
            if matrix.nnz is not None:
                matrix_text += f" · {matrix.nnz:,} stored entries"
            self.h5ad_matrix_label.setText(matrix_text)
            empty = "None" if result.storage_format == "H5AD" else "No global preview"
            self.h5ad_layers_label.setText(_names(result.layers) or empty)
            self.h5ad_embeddings_label.setText(_names([e.key for e in result.embeddings]) or empty)
            self.h5ad_annotation_label.setText(_short(result.likely_annotation or "None detected"))
            self._set_choices(self.annotation_choices, result.obs_column_names)
            self._set_choices(self.layer_choices, result.layers)
            self.h5ad_details.setHtml(_review_summary(result))
            self.h5ad_summary.show()
            self.h5ad_html_button.setEnabled(True)
            self.h5ad_json_button.setEnabled(True)
            self.statusBar().showMessage(
                f"Inspected {result.file_name} · Export HTML to explore the offline dashboard."
            )

        def _require_h5ad_inspection(self) -> H5ADInspection | None:
            if self.h5ad_inspection is None:
                QMessageBox.information(
                    self, "Nothing to export", "Inspect an H5AD / H5MU file first."
                )
            return self.h5ad_inspection

        def export_h5ad_html(self) -> None:
            result = self._require_h5ad_inspection()
            if result is None:
                return
            filename, _ = QFileDialog.getSaveFileName(
                self,
                "Export scientific HTML report",
                f"{Path(result.file_name).stem}-summary.html",
                "HTML files (*.html)",
            )
            if filename:
                destination = Path(filename)
                try:
                    run_task(
                        self,
                        "Saving offline dashboard",
                        lambda _c, _p: write_h5ad_report(result, destination),
                    )
                except (OSError, ValueError, RuntimeError) as exc:
                    QMessageBox.critical(self, "HTML export failed", str(exc))
                    return
                self.statusBar().showMessage(f"Saved {destination}")
                if self.h5ad_open_export.isChecked() and destination.suffix.casefold() == ".html":
                    self._open_dashboard(destination)

        def export_h5ad_json(self) -> None:
            result = self._require_h5ad_inspection()
            if result is None:
                return
            filename, _ = QFileDialog.getSaveFileName(
                self,
                "Export scientific JSON inspection",
                f"{Path(result.file_name).stem}-summary.json",
                "JSON files (*.json)",
            )
            if filename:

                def write_json(_cancelled, _progress):
                    destination = validate_export_destination(result, filename)
                    destination.write_text(result.model_dump_json(indent=2), encoding="utf-8")

                try:
                    run_task(self, "Saving inspection JSON", write_json)
                except (OSError, ValueError, RuntimeError) as exc:
                    QMessageBox.critical(self, "JSON export failed", str(exc))
                    return
                self.statusBar().showMessage(f"Saved {filename}")

    return Window()


def main(*, smoke_test: bool = False) -> None:
    try:
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication
    except ImportError as exc:
        raise SystemExit('Install GUI dependencies with: pip install "cellondesk[gui]"') from exc

    app = QApplication(sys.argv)
    window = _create_window()
    window.show()
    if smoke_test:
        from importlib.resources import files

        # Exercise data-file lookup inside the frozen and installed desktop bundles.
        assert files("cellondesk").joinpath("report_assets", "catalog.html").is_file()
        assets = files("cellondesk").joinpath("report_assets", "h5ad")
        for name in ("shell.html", "dashboard.css", "core.js", "embeddings.js",
                     "composition.js", "qc.js", "modalities.js", "dashboard.js",
                     "markers.html", "markers.js"):
            assert assets.joinpath(name).read_text(encoding="utf-8")
        assert window.tabs.count() == 5
        # Exercise the worker/event-loop boundary in the actual packaged app.
        assert run_read_task(window, "Desktop smoke test", lambda: 42) == 42
        QTimer.singleShot(100, app.quit)
    raise SystemExit(app.exec())
