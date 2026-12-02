"""MkDocs hook that builds node library docs into the site from each library's repository.

Each library's docs live in its own repository, where the editor's Docs panel also reads them. This
hook shallow-clones each library's `main` branch into a temporary directory and serves its `docs/`
folder at `libraries/<slug>/`, with a nav section under "Libraries", so the engine repo never keeps a
copy or a page list that can drift from the library.

Set `LIBRARY_DOCS_<SLUG>_PATH` (e.g. `LIBRARY_DOCS_DIFFUSERS_PATH`) to a local `docs/` folder to build
from it instead of cloning, to preview a library's unmerged docs or check them in its CI.

The nav section is built from the folder layout: the library's `index.md` first, then one group per
subfolder. Page titles come from each page's `title:` front matter or first heading.
"""

import os
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

from mkdocs.config.defaults import MkDocsConfig
from mkdocs.livereload import LiveReloadServer
from mkdocs.plugins import event_priority
from mkdocs.structure.files import File, Files

# Nav title -> (folder under libraries/ on the site, git URL).
LIBRARIES = {
    "Diffusers": ("diffusers", "https://github.com/griptape-ai/griptape-nodes-library-diffusers.git"),
}

LIBRARIES_NAV_SECTION = "Libraries"

# Slug -> the library's docs folder. `mkdocs serve` re-runs on_config on every rebuild; fetch once per
# process. The clones live until the process exits.
_docs_sources: dict[str, Path] = {}
_clones_dir = tempfile.TemporaryDirectory()


def on_config(config: MkDocsConfig) -> MkDocsConfig:
    """Fetch each library's docs and add its nav section under "Libraries"."""
    if config.nav is None:
        msg = "library_docs_hook needs an explicit nav with a Libraries section in mkdocs.yml."
        raise ValueError(msg)
    if not _docs_sources:
        for slug, git_url in LIBRARIES.values():
            _docs_sources[slug] = _docs_source(slug, git_url)

    libraries_section = next(
        entry[LIBRARIES_NAV_SECTION]
        for entry in config.nav
        if isinstance(entry, dict) and LIBRARIES_NAV_SECTION in entry
    )
    for title, (slug, _) in LIBRARIES.items():
        docs_source = _docs_sources[slug]
        libraries_section.append({title: _nav_for_folder(docs_source, docs_source, f"libraries/{slug}")})
    return config


# Before plugins such as llmstxt, which expand their page globs in on_files.
@event_priority(100)
def on_files(files: Files, config: MkDocsConfig) -> Files:
    """Add every file in each library's docs folder to the site under libraries/<slug>/."""
    for slug, docs_source in _docs_sources.items():
        for path in sorted(docs_source.rglob("*")):
            if path.is_file():
                src_uri = f"libraries/{slug}/{path.relative_to(docs_source).as_posix()}"
                files.append(File.generated(config, src_uri, abs_src_path=str(path)))
    return files


def on_serve(server: LiveReloadServer, config: MkDocsConfig, builder: Callable) -> LiveReloadServer:  # noqa: ARG001
    """Rebuild `mkdocs serve` when a page changes in a library's docs folder, which is outside docs_dir."""
    for docs_source in _docs_sources.values():
        server.watch(str(docs_source))
    return server


def _docs_source(slug: str, git_url: str) -> Path:
    local_docs = os.environ.get(f"LIBRARY_DOCS_{slug.upper()}_PATH")
    if local_docs:
        return Path(local_docs)
    clone_dir = Path(_clones_dir.name) / slug
    subprocess.run(["git", "clone", "--quiet", "--depth", "1", git_url, str(clone_dir)], check=True)  # noqa: S603, S607
    return clone_dir / "docs"


def _nav_for_folder(folder: Path, docs_source: Path, site_prefix: str) -> list:
    def site_path(page: Path) -> str:
        return f"{site_prefix}/{page.relative_to(docs_source).as_posix()}"

    nav: list = []
    index = folder / "index.md"
    if index.exists():
        nav.append(site_path(index))
    nav.extend(site_path(page) for page in sorted(folder.glob("*.md")) if page.name != "index.md")
    for subfolder in sorted(path for path in folder.iterdir() if path.is_dir()):
        subfolder_nav = _nav_for_folder(subfolder, docs_source, site_prefix)
        if subfolder_nav:
            nav.append({subfolder.name.replace("_", " ").replace("-", " ").title(): subfolder_nav})
    return nav
