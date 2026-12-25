"""Native layouts observed with mudata 0.3.2 and 0.4.2, without a runtime dependency."""

import hashlib

import h5py
import numpy as np
import pytest
from h5ad_fixtures import strings
from modality_fixtures import multiome_fixture

from cellondesk.modality_h5ad import LIMITS
from cellondesk.scientific_formats import inspect_h5mu


def _checks(path):
    return {(c.module, c.axis): c for c in inspect_h5mu(path).scientific.correspondence}


@pytest.mark.parametrize("column", [False, True], ids=["vector", "column"])
def test_partial_overlap_and_permuted_axis_are_valid(tmp_path, column):
    path = multiome_fixture(tmp_path / "overlap.h5mu", rows=3)
    with h5py.File(path, "a") as f:
        del f["obs/_index"]
        strings(f["obs"], "_index", ["a", "b", "c", "d"])
        f["mod/rna/obs/_index"][:] = ["a", "b", "c"]
        f["mod/atac/obs/_index"][:] = ["c", "d", "a"]
        for name, values in (
            ("obsmap/rna", [1, 2, 3, 0]),
            ("obsmap/atac", [3, 0, 1, 2]),
            ("varmap/rna", [1, 2, 0, 0]),
            ("varmap/atac", [0, 0, 1, 2]),
        ):
            del f[name]
            vector = np.asarray(values, dtype="u4")
            f.create_dataset(name, data=vector[:, None] if column else vector)
    before = hashlib.sha256(path.read_bytes()).digest()
    checks = _checks(path)
    assert len(checks) == 4
    for (_, axis), check in checks.items():
        assert check.state == "verified"
        assert check.checked == check.total == 4
        assert check.present == (3 if axis == "obs" else 2)
        assert check.absent + check.present == check.checked
    assert hashlib.sha256(path.read_bytes()).digest() == before


@pytest.mark.parametrize(
    "mapping",
    [
        np.arange(4)[None, :],
        np.ones((4, 2), dtype=int),
        np.arange(4, dtype=float),
        np.arange(3),
        np.array([1, 2, 3, -1]),
        np.array([1, 2, 3, 3]),
        np.array([1, 2, 3, 0]),
    ],
    ids=["row", "wide", "float", "short", "negative", "duplicate", "omission"],
)
def test_malformed_maps_cannot_verify(tmp_path, mapping):
    path = multiome_fixture(tmp_path / "invalid.h5mu", rows=4)
    with h5py.File(path, "a") as f:
        del f["obsmap/atac"]
        f.create_dataset("obsmap/atac", data=mapping)
    checks = _checks(path)
    assert checks["atac", "obs"].state == "invalid"
    assert checks["rna", "obs"].state == "verified"


def test_sampled_columns_bound_io_and_flag_provably_impossible_coverage(tmp_path, monkeypatch):
    path = multiome_fixture(tmp_path / "sample.h5mu")
    with h5py.File(path, "a") as f:
        for module in ("rna", "atac"):
            key = f"obsmap/{module}"
            column = f[key][:].reshape(-1, 1)
            del f[key]
            f.create_dataset(key, data=column)
        f["obsmap/atac"][0, 0] = 0  # Sampled, leaving at most 11 slots for 12 rows.
        f["obsmap/rna"][1, 0] = 0  # Outside the sample. Full verification is impossible.
    monkeypatch.setitem(LIMITS, "correspondence_rows", 3)
    original = h5py.Dataset.__getitem__
    reads = []

    def tracked(node, selection):
        result = original(node, selection)
        if node.name.startswith("/obsmap/"):
            reads.append(np.asarray(result).size)
        return result

    monkeypatch.setattr(h5py.Dataset, "__getitem__", tracked)
    checks = _checks(path)
    assert reads == [3, 3]
    assert checks["atac", "obs"].state == "invalid"
    assert checks["rna", "obs"].state == "sample_consistent"
    assert checks["rna", "obs"].checked == 3
    assert checks["rna", "obs"].total == 12


def test_absent_sample_does_not_rule_out_an_unsampled_match(tmp_path, monkeypatch):
    path = multiome_fixture(tmp_path / "absent.h5mu")
    monkeypatch.setitem(LIMITS, "correspondence_rows", 1)
    check = _checks(path)["atac", "var"]
    assert check.state == "unverified"
    assert check.checked == check.absent == 1 and check.present == 0


@pytest.mark.parametrize("fault", ["repeated", "missing_index", "nan"])
def test_uninformative_identifiers_do_not_verify_positions(tmp_path, fault):
    path = multiome_fixture(tmp_path / "labels.h5mu")
    with h5py.File(path, "a") as f:
        if fault == "missing_index":
            del f["mod/atac/obs/_index"]  # Other fields still establish the row count.
        else:
            for index in ("obs/_index", "mod/atac/obs/_index"):
                if fault == "repeated":
                    f[index][1] = f[index][0]
                else:
                    del f[index]
                    values = np.arange(12, dtype=float)
                    values[2] = np.nan
                    f.create_dataset(index, data=values)
    assert _checks(path)["atac", "obs"].state == "unverified"
