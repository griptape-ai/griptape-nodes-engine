"""MkDocs hook that imports node library docs into the site at build time.

Each library's docs live in its own repository, where the editor's Docs panel also reads them. This
hook shallow-clones each library's `main` branch, copies its `docs/` folder to
`docs/libraries/<slug>/` (gitignored), and adds a nav section for it under "Libraries", so the site
never keeps a copy or a page list that can drift from the library.

The nav section is built from the folder layout: the library's `index.md` first, then one group per
subfolder. Page titles come from each page's `title:` front matter or first heading.
"""

import shutil
import subprocess
import tempfile
from pathlib import Path

from mkdocs.config.defaults import MkDocsConfig

# Nav title -> (folder under docs/libraries/, git URL).
LIBRARIES = {
    "Diffusers": ("diffusers", "https://github.com/griptape-ai/griptape-nodes-library-diffusers.git"),
}

LIBRARIES_NAV_SECTION = "Libraries"

# `mkdocs serve` re-runs on_config on every rebuild; fetch once per process.
_fetched = False


def on_config(config: MkDocsConfig) -> MkDocsConfig:
    """Fetch each library's docs and add its nav section under "Libraries"."""
    global _fetched  # noqa: PLW0603
    if config.nav is None:
        msg = "library_docs_hook needs an explicit nav with a Libraries section in mkdocs.yml."
        raise ValueError(msg)
    docs_dir = Path(config.docs_dir)
    if not _fetched:
        for slug, git_url in LIBRARIES.values():
            _fetch_library_docs(git_url, docs_dir / "libraries" / slug)
        _fetched = True

    libraries_section = next(
        entry[LIBRARIES_NAV_SECTION]
        for entry in config.nav
        if isinstance(entry, dict) and LIBRARIES_NAV_SECTION in entry
    )
    for title, (slug, _) in LIBRARIES.items():
        library_dir = docs_dir / "libraries" / slug
        libraries_section.append({title: _nav_for_folder(library_dir, docs_dir)})
    return config


def _fetch_library_docs(git_url: str, destination: Path) -> None:
    with tempfile.TemporaryDirectory() as clone_dir:
        subprocess.run(["git", "clone", "--quiet", "--depth", "1", git_url, clone_dir], check=True)  # noqa: S603, S607
        if destination.exists():
            shutil.rmtree(destination)
        shutil.copytree(Path(clone_dir) / "docs", destination)


def _nav_for_folder(folder: Path, docs_dir: Path) -> list:
    nav: list = []
    index = folder / "index.md"
    if index.exists():
        nav.append(index.relative_to(docs_dir).as_posix())
    nav.extend(page.relative_to(docs_dir).as_posix() for page in sorted(folder.glob("*.md")) if page.name != "index.md")
    for subfolder in sorted(path for path in folder.iterdir() if path.is_dir()):
        subfolder_nav = _nav_for_folder(subfolder, docs_dir)
        if subfolder_nav:
            nav.append({subfolder.name.replace("_", " ").replace("-", " ").title(): subfolder_nav})
    return nav
