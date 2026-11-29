"""
Uploading a plugin that is installed *editable* must update the checkout.

``pip install <dir>`` never writes into an editable install's source tree:
it either skips the requirement (same version) or replaces the editable
install with a copy in site-packages (new version), which silently stops
the checkout from being the running code.  The upload route therefore
syncs the uploaded sources into the checkout pip points at.
"""

import os

from lute.feature import installer


def _write(root, rel, text):
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    return path


def _plugin_tree(root, version, value="v1"):
    _write(
        root,
        "pyproject.toml",
        "[build-system]\n"
        'requires = ["setuptools>=61"]\n'
        'build-backend = "setuptools.build_meta"\n\n'
        "[project]\n"
        'name = "lute3-uploadtest"\n'
        f'version = "{version}"\n',
    )
    _write(root, "lute_uploadtest/__init__.py", f'__version__ = "{version}"\n')
    _write(root, "lute_uploadtest/core.py", f'VALUE = "{value}"\n')


def test_read_project_meta_pyproject(tmp_path):
    "Project name/version come out of pyproject.toml."
    root = tmp_path / "plug"
    _plugin_tree(str(root), "1.2.3")
    name, version, _module = installer._read_project_meta(str(root))
    assert name == "lute3-uploadtest"
    assert version == "1.2.3"


def test_read_project_meta_dynamic_version(tmp_path):
    "flit projects declare only the module; the version lives in __init__."
    root = tmp_path / "plug"
    _write(
        root,
        "pyproject.toml",
        "[project]\n"
        'name = "lute3-dynver"\n'
        'dynamic = ["version"]\n\n'
        "[tool.flit.module]\n"
        'name = "lute_dynver"\n',
    )
    _write(root, "lute_dynver/__init__.py", '__version__ = "0.9.1"\n')
    name, version, module = installer._read_project_meta(str(root))
    assert name == "lute3-dynver"
    assert version == "0.9.1"
    assert module == "lute_dynver"


def test_sync_tree_updates_and_keeps_extra_files(tmp_path):
    "Changed files are copied, files only in the checkout are kept."
    src = tmp_path / "uploaded"
    dst = tmp_path / "checkout"
    _write(str(src), "pkg/core.py", "VALUE = 'v2'\n")
    _write(str(src), "pkg/added.py", "ADDED = True\n")
    _write(str(dst), "pkg/core.py", "VALUE = 'v1'\n")
    _write(str(dst), "pkg/legacy.py", "OLD = True\n")
    _write(str(dst), "pkg/dev_only.glb", "binary")

    added, updated, kept = installer._sync_tree(
        os.path.join(str(src), "pkg"), os.path.join(str(dst), "pkg")
    )

    assert (added, updated) == (1, 1)
    assert kept == 2
    assert (dst / "pkg/core.py").read_text(encoding="utf-8") == "VALUE = 'v2'\n"
    assert (dst / "pkg/added.py").exists()
    assert (dst / "pkg/legacy.py").exists()
    assert (dst / "pkg/dev_only.glb").exists()


def test_sync_tree_is_idempotent(tmp_path):
    "A second sync of the same tree reports no changes."
    src = tmp_path / "uploaded"
    dst = tmp_path / "checkout"
    _write(str(src), "pkg/core.py", "VALUE = 'v2'\n")
    _write(str(dst), "pkg/core.py", "VALUE = 'v1'\n")
    assert installer._sync_tree(
        os.path.join(str(src), "pkg"), os.path.join(str(dst), "pkg")
    ) == (0, 1, 0)
    assert installer._sync_tree(
        os.path.join(str(src), "pkg"), os.path.join(str(dst), "pkg")
    ) == (0, 0, 0)


def test_editable_source_dir_ignores_unknown_package():
    "Unknown packages fall back to the normal pip install path."
    assert installer.editable_source_dir("lute3-this-package-does-not-exist") is None


def test_install_plugin_syncs_editable_checkout(tmp_path, monkeypatch):
    "install_plugin() writes into the checkout instead of shelling out to pip."
    uploaded = tmp_path / "uploaded"
    checkout = tmp_path / "checkout"
    _plugin_tree(str(uploaded), "0.2.0", value="v2")
    _plugin_tree(str(checkout), "0.2.0", value="v1")
    _write(str(checkout), "lute_uploadtest/dev_only.py", "DEV = True\n")

    monkeypatch.setattr(installer, "editable_source_dir", lambda name: str(checkout))
    monkeypatch.setattr(installer, "_pip_install_editable", lambda target: (True, ""))

    ok, message = installer.install_plugin(str(uploaded))

    assert ok is True
    assert "同步" in message
    assert (checkout / "lute_uploadtest/core.py").read_text(
        encoding="utf-8"
    ) == 'VALUE = "v2"\n'
    assert (checkout / "lute_uploadtest/dev_only.py").exists()
