"""Import the plugin package under its canonical name, regardless of the
checkout directory name (GitHub CI checks out as <repo-name>)."""
import importlib.util
import os
import sys


def load(name: str = "bibliotheque"):
    repo = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(
        name, os.path.join(repo, "__init__.py"), submodule_search_locations=[repo])
    assert spec is not None and spec.loader is not None  # __init__.py exists in-repo
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod
