"""Corpus root resolution, shared by the plugin entry and the tool layer.

Kept dependency-free on purpose: the plugin __init__ must be able to compute a
root without importing numpy/onnxruntime/transformers, and the stdio MCP lane
must resolve the same root as the native lane.

Precedence: $BIBLIOTHEQUE_CONFIG file > plugin/package config file > $PLUGIN_ROOT
config file > $BIBLIOTHEQUE_ROOT > ~/.bibliotheque. The last two are only consulted when
no config file yields a root.

Config files are flat `key: value` lines. The first file containing a given
key wins (same fall-through the `root:` key has always had). Keys: `root:`,
and the opt-in `bookmarks:` feature flag (see core/bookmarks.py).
"""
import os

_PKG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

_TRUTHY = {"true", "1", "yes", "on"}


def _candidates(base_dir: str | None = None) -> list[str]:
    """The ordered config file list every flat key consults."""
    candidates = []
    explicit = os.environ.get("BIBLIOTHEQUE_CONFIG")
    if explicit:
        candidates.append(explicit)
    candidates.append(os.path.join(base_dir or _PKG_DIR, "bibliotheque-config.yaml"))
    candidates.append(os.path.join(base_dir or _PKG_DIR, "mediarag-config.yaml"))  # legacy name, pre-rename installs
    plugin_root = os.environ.get("PLUGIN_ROOT")
    if plugin_root:
        candidates.append(os.path.join(plugin_root, "bibliotheque-config.yaml"))
        candidates.append(os.path.join(plugin_root, "mediarag-config.yaml"))  # legacy name, pre-rename installs
    return candidates


# ponytail: flat `key:` line parse — no yaml dep on the stdio spawn path;
# switch to yaml.safe_load if the config ever grows beyond two keys.
def _flat_value(key: str, base_dir: str | None = None) -> str | None:
    """First candidate file that carries `key:`; None when no file does."""
    for path in _candidates(base_dir):
        try:
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    if line.strip().startswith(key + ":"):
                        return line.split(":", 1)[1].strip().strip("'\"")
        except OSError:
            continue
    return None


def config_root(base_dir: str | None = None) -> str:
    """The `root:` value from bibliotheque-config.yaml, or "" when there is none."""
    value = _flat_value("root", base_dir)
    return value if value is not None else ""


def bookmarks_enabled(base_dir: str | None = None) -> bool:
    """Opt-in bookmarks source flag: true/1/yes/on; absent anything else = off."""
    value = _flat_value("bookmarks", base_dir)
    return value is not None and value.lower() in _TRUTHY


def default_root(base_dir: str | None = None) -> str:
    return config_root(base_dir) or os.environ.get("BIBLIOTHEQUE_ROOT") or os.path.expanduser("~/.bibliotheque")
