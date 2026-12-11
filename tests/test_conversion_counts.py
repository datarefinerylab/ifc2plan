"""
Tests that the conversion counts partition the elements (#36).

The invariant worth pinning is that every element lands in exactly one bucket:

    valid + failed + no-representation == total

It holds for any model, and both processing paths are tested because they count
in entirely separate code.
"""

import pytest

from ifc_processor import get_elements_and_shapes


def _reported(out, label):
    """The integer printed after `label` in the run summary."""
    for line in out.splitlines():
        if label in line:
            return int(line.split(label)[1].split()[0])
    raise AssertionError(f"{label!r} not in output:\n{out}")


@pytest.mark.example
@pytest.mark.parametrize("parallel", [False, True])
def test_the_counts_partition_the_total(example_ifc, example_model, parallel, capsys):
    keep = {e.id() for e in example_ifc.by_type("IfcWall")[:40]}

    get_elements_and_shapes(
        example_ifc, str(example_model),
        filter_fn=lambda el: el.id() in keep, parallel=parallel)
    out = capsys.readouterr().out

    total = _reported(out, "Total processed:")
    valid = _reported(out, "Valid geometries:")
    failed = _reported(out, "Failed conversions:")
    norep = _reported(out, "Skipped (no representation):")

    assert valid > 0, "these walls should convert"
    assert valid + failed + norep == total
