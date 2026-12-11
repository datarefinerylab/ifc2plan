"""
Per-run costs that must not be charged to elements or to every storey.

The unit probe (#48) costs a handful of create_shape calls - ~16 s on a 123 MB
model. It used to run inside the first element each processor converted, once per
storey and once per parallel worker, so every storey reported a "slow element"
that converted in 0.01 s on its own.
"""

import time

import pytest

import geometry_engine
import ifc_processor
from ifc_processor import (
    _init_worker, _memory_budget_bytes, default_filter, process_storeys)
from geometry_engine import ShapelyTrimeshEngine


@pytest.mark.example
def test_the_unit_probe_runs_once_per_run_and_is_not_an_elements_time(
        example_model, monkeypatch, capsys):
    calls = []

    def probe(ifc_file, settings=None):
        calls.append(1)
        time.sleep(0.6)
        return 1.0

    monkeypatch.setattr(geometry_engine, "mesh_unit_correction", probe)
    monkeypatch.setattr(ifc_processor, "mesh_unit_correction", probe)

    context = {
        "ifc_path": example_model, "engine": ShapelyTrimeshEngine(),
        "filter_fn": lambda el: default_filter()(el) and el.is_a("IfcWall"),
        "formatters": [], "storey_selection": "0,1", "slow_seconds": 0.5,
    }
    process_storeys(context)
    out = capsys.readouterr().out

    assert len(calls) == 1, f"unit probe ran {len(calls)} times for a two-storey run"
    assert "Slow element" not in out and "slow element(s)" not in out
    assert "Unit check:" in out


@pytest.mark.example
def test_workers_are_handed_the_correction_not_asked_to_measure(example_model):
    _init_worker(str(example_model), unit_correction=0.5)

    assert ifc_processor._worker_processor.unit_correction == 0.5


def test_memory_budget_is_known_on_this_machine():
    budget = _memory_budget_bytes()

    assert isinstance(budget, int) and budget > 0
