"""Package-root, source-tree and inventory resolution.

Single home for the path rules every entrypoint needs: given a package
directory (or a path inside its extracted sources) find the package root,
the source tree for a release, and the recorded inventory for a version.
No recipe execution; no catalogue loading beyond the receipt check in
core.recorded_catalogue.
"""

from pathlib import Path
import re

from . import adapters
from .core import recorded_catalogue
from .pkgbuild import scalar


def root_path(directory):
    """Climb src/ nesting to the package root (the dir holding PKGBUILD)."""
    root = (directory or Path.cwd()).resolve()
    if root.name == "src" and (root.parent / "PKGBUILD").is_file():
        return root.parent
    if root.parent.name == "src" and (root.parent.parent / "PKGBUILD").is_file():
        return root.parent.parent
    return root


def inventory_path(value, root):
    """Resolve a version label or path to an inventory file under root/options.

    Explicit paths (existing file, containing '/', or ending .json/.json.log)
    pass through. Otherwise prefer the recorded catalogue receipt, then
    <version>.catalog.json.log / .json.log / .json under options/.
    """
    path = Path(value).expanduser()
    if path.exists() or "/" in value or value.endswith((".json", ".json.log")):
        return path
    current = recorded_catalogue(root / "options", value)
    if current:
        return current
    for suffix in (".catalog.json.log", ".json.log", ".json"):
        candidate = root / "options" / (value + suffix)
        if candidate.is_file():
            return candidate
    raise ValueError(f"no inventory for {value}; run review or snapshot first")


BACKENDS = ("qt6", "ffmpeg", "meson", "cmake", "autoconf", "cargo", "python")


def backend_hint(root, config, explicit=None, source=None):
    if explicit:
        return explicit
    configured = config.get("package", {}).get("backend")
    if configured:
        if configured not in BACKENDS:
            raise ValueError(f"unknown package.backend: {configured}")
        return configured
    recipe = root / "PKGBUILD"
    text = recipe.read_text() if recipe.is_file() else ""
    if source and ((source / ".cmake.conf").is_file() or (source / "RELEASE").is_file()):
        return adapters.detect(source)
    arrays = {"meson": "_meson_options", "cmake": "_cmake_options", "autoconf": "_make_options"}
    present = [name for name, array in arrays.items() if re.search(r"\b" + array + r"\s*=\(", text)]
    markers = {"meson": ("meson.build",), "cmake": ("CMakeLists.txt",), "autoconf": ("configure.ac", "configure.in", "configure")}
    return present[0] if len(present) == 1 and (source is None or any((source / marker).is_file() for marker in markers[present[0]])) else None


def source_path(root, config, explicit=None, version=None):
    """Resolve the extracted source tree for root's release.

    config package.source is a glob hint (relative to root) when set;
    otherwise the unique src/ child whose name carries the PKGBUILD pkgver.
    """
    hint = explicit or config.get("package", {}).get("source")
    if hint:
        path = Path(hint).expanduser()
        if not path.is_absolute():
            matches = sorted(root.glob(hint))
            if len(matches) != 1:
                raise ValueError(f"source hint {hint!r} matches {len(matches)} paths; select --source")
            path = matches[0]
        if not path.is_dir():
            raise ValueError(f"source directory not found: {path}")
        return path
    if not (root / "PKGBUILD").is_file():
        adapters.detect(root)
        return root
    version = version or scalar(root / "PKGBUILD", "pkgver")
    base = root / "src"
    candidates = [path for path in sorted(base.iterdir()) if path.is_dir() and any(
        (path / marker).is_file() for marker in adapters.SOURCE_MARKERS)] if base.is_dir() else []
    if version:
        matching = [path for path in candidates if re.search(r"(?<![0-9])" + re.escape(version) + r"(?![0-9])", path.name)]
        if len(matching) == 1:
            return matching[0]
        if len(matching) > 1:
            raise ValueError(f"multiple source trees for {version}; select --source")
        raise ValueError(f"no source tree for pkgver={version}; obtain/extract that release first, or select --source")
    if len(candidates) != 1:
        raise ValueError("cannot choose a source tree; select --source and --version")
    return candidates[0]
