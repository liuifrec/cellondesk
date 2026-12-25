"""Exercise the local file workflow including the real Qt worker boundary."""

import json
import os
from pathlib import Path

import h5py
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
from h5ad_fixtures import dashboard_fixture
from modality_fixtures import multiome_fixture
from PySide6.QtCore import QEvent, QThread
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from cellondesk import gui
from cellondesk.inspection import H5ADInspection


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def window(app, monkeypatch):
    widget = gui._create_window()
    widget.tabs.setCurrentIndex(4)
    widget.show()
    app.processEvents()
    # Never leave an error dialog waiting for input if a test fails.
    errors = []
    monkeypatch.setattr(
        QMessageBox, "critical", lambda _, title, text: errors.append((title, text))
    )
    yield widget
    widget.close()
    widget.deleteLater()
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not errors


def test_bounded_review_and_worker_exports(app, window, tmp_path, monkeypatch):
    source = dashboard_fixture(tmp_path / "example.h5ad", rows=2000)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *args: (str(source), ""))
    original = H5ADInspection.model_dump_json
    threads = []

    def serialize(*args, **kwargs):
        threads.append(QThread.currentThread() == app.thread())
        return original(*args, **kwargs)

    monkeypatch.setattr(H5ADInspection, "model_dump_json", serialize)
    assert not window.h5ad_inspect_button.isEnabled()
    window.choose_h5ad()
    assert not window.h5ad_json_button.isEnabled()
    window.h5ad_inspect_button.click()
    assert not threads, "Inspection must not serialize the full record for the GUI"
    summary = window.h5ad_details.toPlainText()
    assert "2,000 of 2,000" in summary and len(summary) < 4000
    assert "unique-1999" not in summary
    assert "“Missing”" in summary and "missing values in cell_type" in summary
    assert "non-finite coordinates" in summary
    assert window.h5ad_json_button.isEnabled()
    destination = tmp_path / "saved.json"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(destination), ""))
    window.h5ad_json_button.click()
    assert threads == [False]
    data = json.loads(destination.read_text(encoding="utf-8"))
    assert data == window.h5ad_inspection.model_dump(mode="json")
    assert len(data["obs_sample"]["row_indices"]) == 2000

    original_writer = gui.write_h5ad_report

    def write_html(*args, **kwargs):
        assert QThread.currentThread() != app.thread()
        return original_writer(*args, **kwargs)

    monkeypatch.setattr(gui, "write_h5ad_report", write_html)
    opened = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url) or True)
    destination = tmp_path / "offline review.html"
    window.h5ad_html_button.click()
    assert destination.exists() and not opened
    window.h5ad_open_export.setChecked(True)
    window.h5ad_html_button.click()
    assert [Path(url.toLocalFile()) for url in opened] == [destination]
    assert "inspection-data" in destination.read_text(encoding="utf-8")


def test_marker_choices_and_new_file_invalidate_previous_result(window, tmp_path, monkeypatch):
    path = dashboard_fixture(tmp_path / "annotation.h5ad")
    with h5py.File(path, "r+") as handle:
        handle["layers/counts"] = handle["X"][:, :] + 10
    window._select_local_file(path)
    window.inspect_h5ad_file()
    assert window.h5ad_annotation.text() == window.h5ad_layer.text() == ""
    window.annotation_choices.setCurrentText("sample_id")
    assert window.h5ad_inspection is None
    assert not window.h5ad_json_button.isEnabled()
    window.layer_choices.setCurrentIndex(window.layer_choices.findText("counts"))
    window.h5ad_markers.setText("G1, G2, absent")
    window.inspect_h5ad_file()
    assert window.h5ad_layer.text() == "counts"
    assert window.h5ad_inspection.likely_annotation == "sample_id"
    assert window.h5ad_inspection.marker_panel.features[0].values[0] == 10
    summary = window.h5ad_details.toPlainText()
    assert "G1, G2" in summary and "absent" in summary and "counts" in summary
    window.h5ad_markers.setText("G3")
    assert window.h5ad_inspection is None
    assert not window.h5ad_html_button.isEnabled()
    window.inspect_h5ad_file()
    assert window.h5ad_inspection.marker_panel.features[0].values[0] == 12

    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.No)
    window._use_downloaded_h5ad(multiome_fixture(tmp_path / "example.h5mu"))
    assert not window.h5ad_markers.isEnabled() and not window.h5ad_layer.isEnabled()
    assert window.h5ad_markers.text() == window.h5ad_layer.text() == ""
    assert window.h5ad_annotation.text() == ""
    assert window.h5ad_inspection is None and window.h5ad_summary.isHidden()
    window.inspect_h5ad_file()
    assert window.h5ad_inspection.storage_format == "H5MU"
    assert "MuData modules and axis maps" in window.h5ad_details.toPlainText()
    assert "no joint X" in window.h5ad_matrix_label.text()


def test_escaped_labels_and_failing_reinspection(window, tmp_path, monkeypatch):
    path = dashboard_fixture(tmp_path / "labels.h5ad")
    with h5py.File(path, "r+") as handle:
        handle["obs/cell_type/categories"][0] = "<img src='file:///not-loaded'>"
    window._select_local_file(path)
    window.inspect_h5ad_file()
    assert "<img src=" in window.h5ad_details.toPlainText()
    errors = []
    monkeypatch.setattr(QMessageBox, "critical", lambda _, title, text: errors.append(title))
    path.unlink()
    window.inspect_h5ad_file()
    assert errors == ["Scientific inspection failed"]
    assert window.h5ad_inspection is None and not window.h5ad_html_button.isEnabled()


def test_synthetic_demo_from_discovery_preserves_inspection(window, tmp_path, monkeypatch):
    source = dashboard_fixture(tmp_path / "local.h5ad")
    window._select_local_file(source)
    window.inspect_h5ad_file()
    result = window.h5ad_inspection
    window.tabs.setCurrentIndex(0)
    opened = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url) or True)
    destination = tmp_path / "example.html"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(destination), ""))
    window.demo_button.click()
    assert [Path(url.toLocalFile()) for url in opened] == [destination]
    assert "synthetic" in destination.read_text(encoding="utf-8").lower()
    assert window.h5ad_inspection is result
    assert window.h5ad_path == source


def test_save_filtered_results_in_visible_order(window, monkeypatch, tmp_path):
    import csv

    from PySide6.QtCore import Qt

    from cellondesk.models import DatasetRecord

    widget = window.discovery
    assert not widget.csv_button.isEnabled()
    widget.set_records(
        [
            DatasetRecord(source="HuBMAP", dataset_id=str(i), title=title)
            for i, title in enumerate(["Kidney A", "Liver", "Kidney B"])
        ]
    )
    widget.local_text.setText("kidney")
    widget.table.sortByColumn(1, Qt.SortOrder.DescendingOrder)
    dest = tmp_path / "visible.csv"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a: (str(dest), ""))
    widget.csv_button.click()
    with dest.open(encoding="utf-8-sig", newline="") as stream:
        assert [r["title"] for r in csv.DictReader(stream)] == ["Kidney B", "Kidney A"]


def test_kidney_button_uses_explicit_public_example(window, monkeypatch, tmp_path):
    from cellondesk import demo

    dest = tmp_path / "kidney.html"
    opened = []
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a: (str(dest), ""))
    monkeypatch.setattr(
        QDesktopServices, "openUrl", lambda url: opened.append(url.toLocalFile()) or True
    )
    monkeypatch.setattr(demo, "write_kidney_demo", lambda path, **kw: path.write_text("public"))
    window.kidney_button.click()
    assert dest.read_text() == "public" and [Path(p) for p in opened] == [dest]
