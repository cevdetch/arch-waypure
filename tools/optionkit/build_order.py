"""Build planning for arch-waypure: SRCINFO cache, dependency graph,
topological tiers and dirty detection.

Single home for the build-order depth that used to live in the
waypure-build entrypoint. The entrypoint keeps argument parsing,
output and the makepkg/namcap invocation; everything about *what* to
build and *in what order* is decided here, testable through this
module's interface without reaching into entrypoint privates.
"""

import concurrent.futures
import json
import os
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

from .alpm import BackendError, compare_versions, get_backend
from .dependencies import split_dependency, version_satisfies
from .freshness import newer_inputs, package_artifacts
from .metadata import PackageInfo, SrcinfoError, parse_srcinfo_text


_CACHE_VERSION = 1
_MAKEPKG_VERSION: str | None = None


def reset_makepkg_version() -> None:
    """Test seam: forget the cached makepkg --version probe."""
    global _MAKEPKG_VERSION
    _MAKEPKG_VERSION = None


def _cache_file() -> Path:
    return Path(os.environ.get(
        "WAYPURE_CACHE",
        str(Path.home() / ".cache" / "waypure-build" / "srcinfo.json")))


def _current_makepkg_version() -> str:
    global _MAKEPKG_VERSION
    if _MAKEPKG_VERSION is None:
        proc = subprocess.run(
            ["makepkg", "--version"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        lines = proc.stdout.strip().splitlines() if proc.returncode == 0 else []
        _MAKEPKG_VERSION = lines[0] if lines else "unknown"
    return _MAKEPKG_VERSION


def _load_cache() -> dict:
    try:
        data = json.loads(_cache_file().read_text())
    except (OSError, ValueError):
        return {"makepkg": _current_makepkg_version(), "entries": {}}
    if (not isinstance(data, dict)
            or data.get("makepkg") != _current_makepkg_version()
            or not isinstance(data.get("entries"), dict)
            or data.get("version") != _CACHE_VERSION):
        return {"makepkg": _current_makepkg_version(), "entries": {}}
    return data


def _save_cache(cache: dict) -> None:
    path = _cache_file()
    entries = {k: v for k, v in cache["entries"].items()
               if (Path(k) / "PKGBUILD").is_file()}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(
            {"version": _CACHE_VERSION, "makepkg": cache["makepkg"],
             "entries": entries}))
    except OSError as exc:
        print(f"warning: cannot write cache: {exc}", file=sys.stderr)


def parse_srcinfo(pkgdir: Path, cache: dict | None = None) -> PackageInfo:
    key = str(pkgdir.resolve())
    own_cache = cache is None
    if own_cache:
        cache = _load_cache()
    try:
        st = (pkgdir / "PKGBUILD").stat()
    except OSError as exc:
        raise SrcinfoError(f"{pkgdir}: cannot stat PKGBUILD: {exc}")
    entry = cache["entries"].get(key)
    if (isinstance(entry, dict)
            and entry.get("mtime_ns") == st.st_mtime_ns
            and entry.get("size") == st.st_size
            and isinstance(entry.get("text"), str)):
        text = entry["text"]
    else:
        proc = subprocess.run(
            ["makepkg", "--printsrcinfo"], cwd=pkgdir,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if proc.returncode != 0:
            raise SrcinfoError(
                f"{pkgdir}: makepkg --printsrcinfo failed: {proc.stderr.strip()}")
        text = proc.stdout
        cache["entries"][key] = {
            "mtime_ns": st.st_mtime_ns, "size": st.st_size, "text": text}
    if own_cache:
        _save_cache(cache)
    return parse_srcinfo_text(text, pkgdir)



class DependencyError(ValueError):
    pass


@dataclass(frozen=True)
class Provider:
    directory: Path
    version: str | None
    concrete: bool


def build_provides_map(infos: list[PackageInfo]) -> dict[str, list[Provider]]:
    mapping: dict[str, list[Provider]] = {}
    for info in sorted(infos, key=lambda i: i.dir.name):
        for name in info.pkgnames:
            candidates = mapping.setdefault(name, [])
            duplicates = {candidate.directory.name for candidate in candidates
                          if candidate.concrete and candidate.directory != info.dir}
            if duplicates:
                choices = ', '.join(sorted(duplicates | {info.dir.name}))
                raise DependencyError(f'Duplicate package output {name}: {choices}; exclude unused recipes with --ignore')
            candidates.append(Provider(info.dir, info.version, True))
        for provision in info.provides:
            try:
                name, operator, version = split_dependency(provision)
                if operator not in {None, '='}:
                    raise ValueError('provisions only support an exact version')
            except ValueError as error:
                raise DependencyError(f'{info.dir.name}: invalid provision {provision!r}: {error}') from error
            mapping.setdefault(name, []).append(Provider(info.dir, version, False))
    return mapping


def local_dep_dirs(info: PackageInfo, mapping: dict[str, list[Provider]]) -> set[Path]:
    out: set[Path] = set()
    for dep in info.depends + info.makedepends + info.checkdepends:
        try:
            name, operator, required = split_dependency(dep)
        except ValueError as error:
            raise DependencyError(f'{info.dir.name}: {error}') from error
        candidates = mapping.get(name, [])
        if not candidates:
            continue
        compatible = [candidate for candidate in candidates
                      if version_satisfies(candidate.version, operator, required)]
        concrete = [candidate for candidate in compatible if candidate.concrete]
        targets = {candidate.directory for candidate in concrete or compatible}
        if info.dir in targets:
            continue
        if not targets:
            available = ', '.join(sorted({candidate.directory.name + ' (' +
                                         (candidate.version or 'unversioned') + ')' for candidate in candidates}))
            raise DependencyError(f'{info.dir.name}: no local provider satisfies {dep}; available: {available}; '
                                  'exclude incompatible recipes with --ignore to use an external provider')
        if len(targets) > 1:
            choices = ', '.join(sorted(path.name for path in targets))
            raise DependencyError(f'{info.dir.name}: ambiguous local providers for {dep}: {choices}; '
                                  'exclude unused recipes with --ignore')
        out.update(targets)
    return out


def dependency_graph(infos: list[PackageInfo]) -> dict[Path, set[Path]]:
    mapping = build_provides_map(infos)
    return {info.dir: local_dep_dirs(info, mapping) for info in infos}


def topo_tiers(infos: list[PackageInfo], deps=None) -> list[list[PackageInfo]]:
    by_dir = {i.dir: i for i in infos}
    if deps is None:
        deps = dependency_graph(infos)
    # Tarjan SCC: mutual dependents (e.g. gtk3/gtk4/gstreamer) share a
    # tier since no linear order exists for them. Deterministic: sorted
    # edge traversal, tiers sorted by (level, dir name).
    index_of: dict[Path, int] = {}
    low: dict[Path, int] = {}
    on_stack: set[Path] = set()
    stack: list[Path] = []
    sccs: list[set[Path]] = []
    counter = [0]

    def strongconnect(node: Path) -> None:
        index_of[node] = low[node] = counter[0]
        counter[0] += 1
        stack.append(node)
        on_stack.add(node)
        for dep in sorted(deps[node]):
            if dep not in index_of:
                strongconnect(dep)
                low[node] = min(low[node], low[dep])
            elif dep in on_stack:
                low[node] = min(low[node], index_of[dep])
        if low[node] == index_of[node]:
            comp: set[Path] = set()
            while True:
                member = stack.pop()
                on_stack.discard(member)
                comp.add(member)
                if member == node:
                    break
            sccs.append(comp)

    for info in infos:
        if info.dir not in index_of:
            strongconnect(info.dir)
    for comp in sccs:
        if len(comp) > 1:
            print("warning: circular dependencies share one tier: "
                  + ", ".join(sorted(p.name for p in comp)), file=sys.stderr)

    comp_index = {d: n for n, comp in enumerate(sccs) for d in comp}
    comp_deps: dict[int, set[int]] = {n: set() for n in range(len(sccs))}
    for node, node_deps in deps.items():
        for dep in node_deps:
            if comp_index[dep] != comp_index[node]:
                comp_deps[comp_index[node]].add(comp_index[dep])
    comp_level: dict[int, int] = {}

    def comp_visit(n: int) -> int:
        if n in comp_level:
            return comp_level[n]
        depth = 0
        for m in sorted(comp_deps[n]):
            depth = max(depth, comp_visit(m) + 1)
        comp_level[n] = depth
        return depth

    for n in comp_deps:
        comp_visit(n)
    tiers: dict[int, list[PackageInfo]] = {}
    for n, comp in enumerate(sccs):
        members = sorted((by_dir[d] for d in comp), key=lambda i: i.dir.name)
        tiers.setdefault(comp_level[n], []).extend(members)
    return [sorted(tiers[k], key=lambda i: i.dir.name)
            for k in sorted(tiers)]


def installed_version(pkgname: str) -> str | None:
    package = get_backend().installed(names=(pkgname,)).get(pkgname)
    return package.version if package else None


def dirty_reason(info: PackageInfo) -> str | None:
    for name in info.pkgnames:
        inst = installed_version(name)
        if inst is None:
            return f"{name} not installed"
        if compare_versions(inst, info.version) < 0:
            return f"{name} installed {inst} < {info.version}"
    for name in info.pkgnames:
        artifacts = package_artifacts(info.dir, name, info.version)
        if not artifacts:
            return f"no built artifact for {name} {info.version}"
        artifact = max(artifacts, key=lambda path: path.stat().st_mtime_ns)
        if newer_inputs(info.dir, artifact):
            return "sources newer than artifact"
    return None


def needs_force(info: PackageInfo, reason: str) -> bool:
    # makepkg refuses to rebuild when current-version artifacts exist, and a
    # plain -si then silently reinstalls them. Force a real rebuild unless
    # every output has an up-to-date artifact and only the install step is
    # outstanding; the installed-version check can mask a stale artifact,
    # and partial split outputs make plain -si refuse to install.
    if reason in {"forced", "dependency rebuilt", "sources newer than artifact"}:
        return True
    for name in info.pkgnames:
        artifacts = package_artifacts(info.dir, name, info.version)
        if not artifacts:
            return True
        artifact = max(artifacts, key=lambda path: path.stat().st_mtime_ns)
        if newer_inputs(info.dir, artifact):
            return True
    return False


def propagate_dirty(tiers: list[list[PackageInfo]], dirty: set[Path], deps=None) -> set[Path]:
    infos = [i for tier in tiers for i in tier]
    if deps is None:
        deps = dependency_graph(infos)
    rdeps: dict[Path, set[Path]] = {i.dir: set() for i in infos}
    for info in infos:
        for dep in deps[info.dir]:
            rdeps[dep].add(info.dir)
    grown = set(dirty)
    queue = list(dirty)
    while queue:
        node = queue.pop()
        for dependent in rdeps.get(node, ()):
            if dependent not in grown:
                grown.add(dependent)
                queue.append(dependent)
    return grown




def parse_all(dirs: list[Path], progress: bool = False) -> list[PackageInfo]:
    cache = _load_cache()
    total = len(dirs)
    results: dict[Path, PackageInfo] = {}
    done = [0]
    lock = threading.Lock()

    def one(pkgdir: Path) -> tuple[Path, PackageInfo]:
        info = parse_srcinfo(pkgdir, cache)
        if progress:
            with lock:
                done[0] += 1
                print(f"parsing {pkgdir.name} ({done[0]}/{total})",
                      file=sys.stderr)
        return pkgdir, info

    with concurrent.futures.ThreadPoolExecutor(
            max_workers=min(8, max(1, total))) as pool:
        for pkgdir, info in pool.map(one, dirs):
            results[pkgdir] = info
    _save_cache(cache)
    return [results[d] for d in dirs]
