"""Every check in the script-style suites, as its own pytest case.

The scripts stay runnable on their own (`python -m tests.test_lifecycle`); this
file imports them and parametrizes over their checks so nothing is lost and
each check passes or fails individually in the pytest report.
"""
import importlib
import runpy
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[1] / "app"


def _named_checks(modname):
    mod = importlib.import_module(modname)
    return [(f"{modname.split('.')[-1]}::{k}", getattr(mod, k))
            for k in sorted(vars(mod)) if k.startswith("check_")]


def _listed_checks(modname):
    mod = importlib.import_module(modname)
    return [(f"{modname.split('.')[-1]}::{fn.__name__}", fn) for fn in mod.checks]


NAMED = (_named_checks("tests.test_inference_vector")
         + _named_checks("tests.test_lifecycle")
         + _named_checks("tests.test_harvest_cycles"))
LISTED = _listed_checks("tests.test_landsat") + _listed_checks("tests.test_field_boundary")


@pytest.mark.parametrize("fn", [f for _, f in NAMED], ids=[i for i, _ in NAMED])
def test_script_check(fn):
    from tests import test_inference_vector as tiv

    try:
        fn()
    finally:
        tiv.restore()


@pytest.mark.parametrize("fn", [f for _, f in LISTED], ids=[i for i, _ in LISTED])
def test_listed_check(fn):
    fn()


def _temporal_checks():
    if not (APP / "model_temporal_landsat.pkl").exists():
        return []
    return _listed_checks("tests.test_temporal_landsat")


TEMPORAL = _temporal_checks()


@pytest.mark.skipif(not TEMPORAL, reason="app/model_temporal_landsat.pkl is gitignored and "
                    "not present; build it with python -m scripts.train_temporal_landsat --save")
@pytest.mark.parametrize("fn", [f for _, f in TEMPORAL] or [None],
                         ids=[i for i, _ in TEMPORAL] or ["temporal_landsat"])
def test_temporal_landsat_check(fn):
    fn()


def _run_main(modname):
    try:
        if modname.startswith("tests."):
            # run_path: pytest's assertion-rewriting hook cannot serve
            # run_module for modules under tests/.
            runpy.run_path(str(Path(__file__).parent / (modname.split(".")[1] + ".py")),
                           run_name="__main__")
        else:
            runpy.run_module(modname, run_name="__main__", alter_sys=True)
    except SystemExit as e:
        assert e.code in (0, None), f"{modname} exited {e.code}"


@pytest.mark.slow
def test_research_script_all_checks():
    """tests/test_research.py is a top-level script ending in sys.exit."""
    _run_main("tests.test_research")


@pytest.mark.filterwarnings("ignore::RuntimeWarning")
@pytest.mark.parametrize("modname", ["app.crops", "app.growth", "app.suitability",
                                     "app.weather", "app.alerts", "app.cropcheck"])
def test_module_self_check(modname, monkeypatch):
    monkeypatch.setattr("sys.argv", [modname])
    _run_main(modname)
