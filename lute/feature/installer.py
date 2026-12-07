"""
On-demand installation of plugins from the Settings page.

Handles both plugin kinds:

* feature plugins (``lute.plugin.feature``) — UI modules like the story
  generator, installed from a pip spec (PyPI name, local path, URL);
* parser plugins (``lute.plugin.parse``) — language parsers such as
  lute3-cantonese / lute3-thai, which Lute installs on demand when a
  predefined language is added.

Installing makes the entry point importable via ``importlib.metadata``,
but the running process only discovers entry points once at startup, so a
restart is required for a freshly-installed plugin to appear in the UI.
"""

import filecmp
import json
import os
import re
import shutil
import subprocess
import sys
from urllib.parse import unquote, urlparse

from .loader import _iter_entry_points

PIP_TIMEOUT_SECONDS = 300

# Directories / files never copied when syncing a plugin source tree.
_SKIP_DIRS = {"__pycache__", ".git", ".hg", ".svn", ".idea", ".vscode", "node_modules"}
_SKIP_FILES = {".DS_Store"}
_SKIP_SUFFIXES = (".pyc", ".pyo")

# Metadata files that live next to the package but matter to pip.
_META_FILES = ("pyproject.toml", "setup.py", "setup.cfg", "README.md", "README.rst")


# parser_type -> PyPI package name (mirrors lute.parse.plugin_installer).
PARSER_PACKAGES = {
    "lute_mandarin": "lute3-mandarin",
    "lute_thai": "lute3-thai",
    "lute_khmer": "lute3-khmer",
    "lute_cantonese": "lute3-cantonese",
}


def _package_name_for(ep):
    """Best-guess pip distribution name for an entry point."""
    try:
        if ep.dist is not None and ep.dist.metadata:
            dist_name = ep.dist.metadata.get("Name")
            if dist_name:
                return dist_name
    except Exception:  # pylint: disable=broad-except
        pass
    try:
        return ep.value.split(":")[0].split(".")[0]
    except Exception:  # pylint: disable=broad-except
        return ep.name


def _entry_point_infos(group):
    """
    ``{(ep.name, ep.value): {"dist_name": str, "version": str}}`` for every
    entry point in ``group``, resolved by scanning installed distributions.

    Python < 3.10 EntryPoints expose no ``.dist`` attribute, so map entry
    points back to their pip distribution by scanning ``distributions()``
    instead (works on 3.8+).  Returns an empty dict when the metadata API
    is unavailable.
    """
    out = {}
    try:
        from importlib import metadata
    except Exception:  # pylint: disable=broad-except
        return out
    try:
        for dist in metadata.distributions():
            try:
                eps = dist.entry_points
            except Exception:  # pylint: disable=broad-except
                continue
            if isinstance(eps, dict):
                group_eps = [e for g, lst in eps.items() if g == group for e in lst]
            else:
                group_eps = [e for e in eps if getattr(e, "group", None) == group]
            if not group_eps:
                continue
            dist_name = ""
            try:
                dist_name = dist.metadata.get("Name") or ""
            except Exception:  # pylint: disable=broad-except
                pass
            for e in group_eps:
                out[(e.name, e.value)] = {
                    "dist_name": dist_name,
                    "version": dist.version,
                }
    except Exception:  # pylint: disable=broad-except
        pass
    return out


def installed_plugin_packages():
    """
    Return ``{name: {"type": "feature"|"parser", "package": dist,
    "version": str|None}}`` for every discovered plugin entry point.

    ``package``/``version`` are the pip distribution name and version when
    the plugin was installed from a package; both are None/fallbacks when
    no backing distribution can be determined (e.g. entry points picked up
    from a source checkout).
    """
    out = {}
    for kind, group in (
        ("feature", "lute.plugin.feature"),
        ("parser", "lute.plugin.parse"),
    ):
        infos = _entry_point_infos(group)
        for ep in _iter_entry_points(group):
            info = infos.get((ep.name, ep.value))
            if info is None and getattr(ep, "dist", None) is not None:
                try:
                    info = {
                        "dist_name": ep.dist.metadata.get("Name") or "",
                        "version": ep.dist.version,
                    }
                except Exception:  # pylint: disable=broad-except
                    info = None
            package = (info or {}).get("dist_name") or _package_name_for(ep)
            version = (info or {}).get("version")
            out[ep.name] = {"type": kind, "package": package, "version": version}
    return out


def package_for_entry_point(name):
    """pip distribution name for a plugin entry-point name, or None."""
    return installed_plugin_packages().get(name, {}).get("package")


def _local_plugins_dirs():
    "Candidate 'plugins' directories, best guess first (same as parser installer)."
    dirs = []
    env_dir = os.environ.get("LUTE_PLUGINS_DIR")
    if env_dir:
        dirs.append(env_dir)
    dirs.append(
        os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "..", "..", "plugins")
        )
    )
    dirs.append(os.path.abspath(os.path.join(os.getcwd(), "plugins")))
    return [d for d in dirs if os.path.isdir(d)]


def installed_plugin_names():
    """Entry-point names currently discovered for both plugin groups."""
    names = set()
    for group in ("lute.plugin.feature", "lute.plugin.parse"):
        for ep in _iter_entry_points(group):
            names.add(ep.name)
    return sorted(names)


def _normalize_spec(spec):
    """
    Tolerate the ways a user might paste a local plugin location:

    * file:///path/to/plugin        → /path/to/plugin
    * file:///path/to/pyproject.toml → /path/to           (pip needs the dir)
    * /path/to/pyproject.toml       → /path/to
    * /path/to/setup.py             → /path/to
    * /path/to/plugin               → unchanged (dir or built artifact)
    * lute3-storygen                → unchanged (PyPI name)
    """
    spec = (spec or "").strip()
    if not spec:
        return spec
    if spec.startswith("file://"):
        spec = spec[len("file://") :]
    # strip trailing slashes
    spec = spec.rstrip("/")
    base = os.path.basename(spec)
    if base in ("pyproject.toml", "setup.py", "setup.cfg"):
        spec = os.path.dirname(spec) or spec
    return spec


def install_plugin(spec):
    """
    Install a plugin from a pip ``spec`` (PyPI name, local dir, file:// URL,
    or pip URL).  Parser plugins (lute3-cantonese, lute3-thai, ...) are
    detected by name and installed through the parser installer so they get
    registered immediately; anything else is treated as a feature plugin.

    Local directories take a shortcut when the plugin is already installed
    *editable* (``pip install -e``): the uploaded sources are synced into
    the checkout pip points at, because ``pip install <dir>`` would skip an
    identical version (silently, writing nothing) and would *replace* the
    editable install with a copy in site-packages for a new version (which
    silently stops the checkout from being the running code).

    Returns (ok, message).
    """
    spec = _normalize_spec(spec)
    if not spec:
        return False, "请输入 pip 包名或本地插件路径"

    # Detect a parser plugin by its PyPI name or local source-dir name.
    parser_type = _parser_type_for_spec(spec)
    if parser_type:
        from lute.parse import plugin_installer as pi

        return pi.ensure_parser_available(parser_type)

    # If the spec is a local path that exists, hand pip the directory
    # (pip installs from source dirs directly).
    pip_arg = spec
    name = version = None
    if not spec.startswith(("http://", "https://", "git+")):
        candidate = os.path.abspath(os.path.expanduser(spec))
        if os.path.isdir(candidate):
            pip_arg = candidate
            name, version, module = _read_project_meta(candidate)
            synced = _sync_editable_install(candidate, name, version, module)
            if synced is not None:
                return synced

    # Snapshots are dicts, or {} when the dist is unknown.  Not None:
    # the comparisons below are plain lookups, and pylint cannot narrow
    # the None arm of a `if name` ternary away (E1136).  An empty dict
    # is falsy, so the `if before and after` guards still read the same.
    before = (_dist_snapshot(name) if name else None) or {}

    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pip", "install", pip_arg, "--quiet"],
            capture_output=True,
            text=True,
            timeout=PIP_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return False, f"pip install 超时（{PIP_TIMEOUT_SECONDS}s）"
    except OSError as exc:
        return False, f"无法运行 pip：{exc}"

    if proc.returncode != 0:
        output = (proc.stdout or "") + (proc.stderr or "")
        return False, f"pip install 失败：\n{output.strip()[-1500:]}"

    after = (_dist_snapshot(name) if name else None) or {}
    if (
        before
        and after
        and before["version"] == after["version"]
        and before["stamp"] == after["stamp"]
    ):
        # pip succeeded without touching anything: the requirement was
        # already satisfied (same version from a package index).
        return (
            True,
            f"{name} {after['version']} 已经装过且内容相同，pip 未写入任何文件。"
            "带源码的插件请改用 editable 安装，上传时会直接同步源码。",
        )

    if after:
        note = f"{name}"
        if before and before["version"] != after["version"]:
            note = f"{name} {before['version']} → {after['version']}"
        if before and before.get("editable") and not after.get("editable"):
            note += "；注意：原本是 editable 安装，现在已变成 site-packages 里的副本，源码目录不再是运行代码"
        return True, f"已重新安装 {note}，请重启 Lute 生效"

    # The installed plugin is now importable, but won't be wired into the
    # running app until the user restarts Lute (entry points are scanned
    # once at startup).
    return True, f"安装成功：{name or pip_arg}，请重启 Lute 生效"


def _read_project_meta(root):
    """
    ``(name, version, module)`` for a plugin source tree, read from
    pyproject.toml (falling back to setup.cfg / setup.py).  Any of them may
    be None when the metadata can't be read.  ``version`` is None for
    projects that declare it dynamically (flit reads ``__init__.__version__``).
    """
    name = version = module = None
    pyproject = os.path.join(root, "pyproject.toml")
    text = ""
    if os.path.isfile(pyproject):
        with open(pyproject, encoding="utf-8", errors="replace") as handle:
            text = handle.read()
        data = _load_pyproject(text)
        project = (data or {}).get("project") or {}
        name = (project.get("name") or "").strip() or None
        version = (project.get("version") or "").strip() or None
        module = (
            ((data or {}).get("tool") or {}).get("flit", {}).get("module") or {}
        ).get("name")

    if name is None:
        setup_cfg = os.path.join(root, "setup.cfg")
        if os.path.isfile(setup_cfg):
            with open(setup_cfg, encoding="utf-8", errors="replace") as handle:
                cfg = handle.read()
            name = _cfg_value(cfg, "metadata", "name")
            version = version or _cfg_value(cfg, "metadata", "version")
            module = module or _cfg_value(cfg, "options", "packages")

    if version is None and module:
        init_py = os.path.join(root, module.replace(".", os.sep), "__init__.py")
        if os.path.isfile(init_py):
            with open(init_py, encoding="utf-8", errors="replace") as handle:
                match = re.search(
                    r'(?m)^\s*__version__\s*=\s*["\']([^"\']+)', handle.read()
                )
            if match:
                version = match.group(1)

    return name, version, module


def _load_pyproject(text):
    """
    Parsed pyproject.toml contents, or a minimal ``{"project": ...}``
    dict when nothing can parse it.

    ``tomllib`` is 3.11+; on 3.10 the ``toml`` package -- a core
    dependency -- parses the same file.  Only a file neither can read
    (bad TOML) falls through to the regex reader, which knows
    ``[project]`` but not ``[tool.flit.module]``: that gap is what made
    a flit plugin's dynamic version invisible on 3.10.
    """
    try:
        try:
            import tomllib  # pylint: disable=import-outside-toplevel
        except ImportError:  # Python 3.10
            import toml as tomllib  # pylint: disable=import-outside-toplevel

        return tomllib.loads(text)
    except Exception:  # pylint: disable=broad-except
        return _parse_project_section(text)


def _parse_project_section(text):
    """
    Minimal ``[project]`` reader, used only when the file is not valid
    TOML at all: enough to pull ``name`` and ``version`` out of a
    pyproject.toml.
    """
    match = re.search(r"(?ms)^\[project\]\s*$(.*?)(?=^\[|\Z)", text)
    if not match:
        return {}
    project = {}
    for key in ("name", "version"):
        found = re.search(rf'(?m)^\s*{key}\s*=\s*["\']([^"\']+)["\']', match.group(1))
        if found:
            project[key] = found.group(1)
    return {"project": project}


def _cfg_value(text, section, key):
    """One value out of an INI-style setup.cfg section (``key = value``)."""
    match = re.search(rf"(?ms)^\[{re.escape(section)}\]\s*$(.*?)(?=^\[|\Z)", text)
    if not match:
        return None
    found = re.search(rf"(?m)^\s*{re.escape(key)}\s*=\s*(\S+)", match.group(1))
    return found.group(1) if found else None


def editable_source_dir(package):
    """
    Source directory of an *editable* install of ``package``, else None.

    ``pip install -e`` records ``direct_url.json`` with
    ``dir_info.editable = true``; its URL is the checkout whose files the
    running app actually imports.  Older pip releases only leave a
    ``<dist-name>.pth`` behind, so fall back to that.
    """
    try:
        from importlib import metadata
    except Exception:  # pylint: disable=broad-except
        return None
    try:
        dist = metadata.distribution(package)
    except Exception:  # pylint: disable=broad-except
        return None

    raw = None
    try:
        raw = dist.read_text("direct_url.json")
    except Exception:  # pylint: disable=broad-except
        raw = None
    if raw:
        try:
            info = json.loads(raw)
        except ValueError:
            info = {}
        if (info.get("dir_info") or {}).get("editable"):
            url = info.get("url") or ""
            if url.startswith("file://"):
                path = unquote(urlparse(url).path)
                if path and os.path.isdir(path):
                    return os.path.abspath(path)

    # Fallback: the .pth next to the dist-info points at the checkout.
    try:
        dist_info = getattr(dist, "_path", None)
        if dist_info:
            site_dir = os.path.dirname(str(dist_info))
            stem = str(dist.metadata.get("Name") or package).replace("-", "_").lower()
            pth = os.path.join(site_dir, f"{stem}.pth")
            if os.path.isfile(pth):
                with open(pth, encoding="utf-8", errors="replace") as handle:
                    for line in handle:
                        line = line.strip()
                        if line and not line.startswith("#") and os.path.isdir(line):
                            return os.path.abspath(line)
    except Exception:  # pylint: disable=broad-except
        pass
    return None


def _package_dirs(root, module=None):
    """Top-level import packages inside a plugin source tree."""
    if module:
        candidate = os.path.join(root, module.split(".")[0])
        if os.path.isdir(candidate):
            return [module.split(".")[0]]
    return sorted(
        entry
        for entry in os.listdir(root)
        if os.path.isfile(os.path.join(root, entry, "__init__.py"))
    )


def _tree_files(root):
    """``{relative path: absolute path}`` for a source tree, minus caches."""
    out = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        for name in filenames:
            if name in _SKIP_FILES or name.endswith(_SKIP_SUFFIXES):
                continue
            full = os.path.join(dirpath, name)
            out[os.path.relpath(full, root)] = full
    return out


def _sync_tree(src, dst):
    """
    Copy new/changed files from ``src`` into ``dst``.

    Files that exist only in ``dst`` are kept: uploads are often *pruned*
    packages (the LexiTown zip leaves out dev-only model samples), and a
    mirror would wipe those out of the checkout.  Returns
    (added, updated, kept).
    """
    src_files = _tree_files(src)
    dst_files = _tree_files(dst) if os.path.isdir(dst) else {}
    added = updated = 0

    for rel, src_path in src_files.items():
        dst_path = os.path.join(dst, rel)
        if os.path.exists(dst_path):
            same = os.path.getsize(src_path) == os.path.getsize(
                dst_path
            ) and filecmp.cmp(src_path, dst_path, shallow=False)
            if same:
                continue
            updated += 1
        else:
            added += 1
        os.makedirs(os.path.dirname(dst_path), exist_ok=True)
        shutil.copy2(src_path, dst_path)

    kept = len([rel for rel in dst_files if rel not in src_files])
    return added, updated, kept


def _sync_editable_install(src_dir, name, version, module):
    """
    Copy an uploaded source tree over an existing editable install.

    Returns None when the uploaded tree can't be matched to an editable
    install (the caller then falls back to pip), else (ok, message).
    """
    if not name:
        return None
    target = editable_source_dir(name)
    if not target or os.path.realpath(target) == os.path.realpath(src_dir):
        return None
    packages = _package_dirs(src_dir, module)
    if not packages:
        return None
    # Only mirror directories the checkout already has (a `tests/` folder
    # with an ``__init__.py`` must not be copied in); for a brand-new
    # package fall back to the one the metadata names.
    existing = [p for p in packages if os.path.isdir(os.path.join(target, p))]
    if existing:
        packages = existing
    elif module and module.split(".")[0] in packages:
        packages = [module.split(".")[0]]
    else:
        packages = packages[:1]

    added = updated = kept = 0
    for pkg in packages:
        counts = _sync_tree(os.path.join(src_dir, pkg), os.path.join(target, pkg))
        added += counts[0]
        updated += counts[1]
        kept += counts[2]

    for meta in _META_FILES:
        src_meta = os.path.join(src_dir, meta)
        if not os.path.isfile(src_meta):
            continue
        dst_meta = os.path.join(target, meta)
        if os.path.exists(dst_meta) and filecmp.cmp(src_meta, dst_meta, shallow=False):
            continue
        shutil.copy2(src_meta, dst_meta)
        updated += 1

    note = ""
    old_version = (_dist_snapshot(name) or {}).get("version")
    if version and old_version and version != old_version:
        ok, _msg = _pip_install_editable(target)
        note = (
            f"；版本 {old_version} → {version}"
            if ok
            else f"；版本号已改为 {version}，但 pip 刷新元数据失败（源码已同步）"
        )

    if added + updated == 0:
        msg = f"{name} 的源码已是最新，没有文件变化（无需重启）{note}"
        if kept:
            msg = f"{name} 的源码已是最新，没有文件变化（无需重启）" f"；另有 {kept} 个文件只存在于目标目录，已保留{note}"
        return True, msg

    extra = f"；另有 {kept} 个文件只存在于目标目录，已保留" if kept else ""
    return (
        True,
        f"已把源代码同步到 {target}（新增 {added} / 更新 {updated}），" f"请重启 Lute 生效{extra}{note}",
    )


def _pip_install_editable(target):
    """Re-run ``pip install -e`` so dist-info matches a new version."""
    try:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "-e",
                target,
                "--no-deps",
                "--quiet",
            ],
            capture_output=True,
            text=True,
            timeout=PIP_TIMEOUT_SECONDS,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, str(exc)
    return proc.returncode == 0, (proc.stdout or "") + (proc.stderr or "")


def _dist_snapshot(package):
    """
    ``{"version", "stamp", "editable"}`` for an installed distribution, or
    None.  ``stamp`` changes whenever pip rewrites the dist-info (i.e. when
    an install actually did something); ``editable`` says whether the
    running code comes from a source checkout.
    """
    try:
        from importlib import metadata

        dist = metadata.distribution(package)
    except Exception:  # pylint: disable=broad-except
        return None
    stamp = ""
    dist_info = getattr(dist, "_path", None)
    if dist_info:
        try:
            stat = os.stat(str(dist_info))
            stamp = f"{stat.st_mtime_ns}:{stat.st_size}"
        except OSError:
            stamp = ""
    editable = False
    try:
        raw = dist.read_text("direct_url.json")
        if raw:
            editable = bool((json.loads(raw).get("dir_info") or {}).get("editable"))
    except Exception:  # pylint: disable=broad-except
        editable = False
    return {"version": dist.version, "stamp": stamp, "editable": editable}


def _parser_type_for_spec(spec):
    """
    Return the parser_type (e.g. 'lute_cantonese') for a spec if it names a
    known parser plugin, else None.

    Accepts the PyPI name (lute3-cantonese) or the local source-dir name
    (lute-cantonese), as a path or bare name.
    """
    base = os.path.basename(spec.rstrip("/")) if spec else ""
    pypi = spec if "/" not in spec else base
    for parser_type, package in PARSER_PACKAGES.items():
        if pypi in (package, package.replace("lute3-", "lute-")):
            return parser_type
    return None


def install_feature_plugin(spec):
    """Backwards-compatible alias for :func:`install_plugin`."""
    return install_plugin(spec)


def upgrade_plugin(name, kind="feature"):
    """
    Upgrade an installed plugin to its latest version with ``pip install
    --upgrade``.

    ``kind`` is 'feature' or 'parser'; it selects how the entry point
    maps to a pip distribution (same mapping as :func:`uninstall_plugin`).
    Returns (ok, message, restart_needed).  ``restart_needed`` is False
    when the package was already at the latest version, so callers don't
    claim a fake upgrade.
    """
    packages = installed_plugin_packages()
    info = packages.get(name)
    if info:
        package = info.get("package")
    else:
        # Fall back to the parser mapping by name.
        package = _pypi_name_for_parser(name)
    if not package:
        return False, f"未找到插件 '{name}' 对应的包", False

    old_version = info.get("version") if info else None

    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pip", "install", "--upgrade", package, "--quiet"],
            capture_output=True,
            text=True,
            timeout=PIP_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return False, f"pip install 超时（{PIP_TIMEOUT_SECONDS}s）", False
    except OSError as exc:
        return False, f"无法运行 pip：{exc}", False

    if proc.returncode != 0:
        output = (proc.stdout or "") + (proc.stderr or "")
        return False, f"pip install 失败：\n{output.strip()[-1500:]}", False

    # Re-read the installed version: pip exits 0 even when it had nothing
    # newer to install, so compare versions to report an accurate outcome.
    new_version = None
    try:
        new_version = installed_plugin_packages().get(name, {}).get("version")
    except Exception:  # pylint: disable=broad-except
        pass

    if new_version is not None and new_version == old_version:
        return True, f"{package} 已是最新版本 {new_version}", False

    if new_version:
        return True, f"已升级 {package} 到 {new_version}，请重启 Lute 生效", True
    return True, f"已升级 {package}，请重启 Lute 生效", True


def uninstall_plugin(name, kind="feature"):
    """
    Uninstall a plugin by its entry-point name.

    ``kind`` is 'feature' or 'parser'; it selects how the entry point maps
    to a pip distribution.  Returns (ok, message).  A restart is required
    for the UI to update.
    """
    packages = installed_plugin_packages()
    info = packages.get(name)
    if info:
        package = info.get("package")
    else:
        # Fall back to the parser mapping by name.
        package = _pypi_name_for_parser(name)
    if not package:
        return False, f"未找到插件 '{name}' 对应的包"

    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pip", "uninstall", "-y", package],
            capture_output=True,
            text=True,
            timeout=PIP_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return False, f"pip uninstall 超时（{PIP_TIMEOUT_SECONDS}s）"
    except OSError as exc:
        return False, f"无法运行 pip：{exc}"

    if proc.returncode != 0:
        output = (proc.stdout or "") + (proc.stderr or "")
        return False, f"pip uninstall 失败：\n{output.strip()[-1500:]}"

    return True, f"已卸载 {package}，请重启 Lute 生效"


def _pypi_name_for_parser(name):
    """PyPI package name for a parser entry-point name, or None."""
    for parser_type, package in PARSER_PACKAGES.items():
        if name == parser_type or name == package.replace("lute3-", "lute-"):
            return package
    return None


def uninstall_feature_plugin(name):
    """Backwards-compatible alias for :func:`uninstall_plugin`."""
    return uninstall_plugin(name, kind="feature")
