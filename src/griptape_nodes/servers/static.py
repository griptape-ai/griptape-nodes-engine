"""Contract with the static file server the host process runs for the workspace.

The engine serves nothing itself. The host (griptape-nodes-app) serves the workspace and passes
its URL on AppInitializationComplete. Shipped app versions import STATIC_SERVER_URL from here.
"""

import os
from pathlib import Path

from griptape_nodes.files.path_utils import canonicalize_for_identity

# Where the host's server listens by default. Only used to build URLs when no host reports its own.
STATIC_SERVER_HOST = os.getenv("STATIC_SERVER_HOST", "localhost")
STATIC_SERVER_PORT = int(os.getenv("STATIC_SERVER_PORT", "8124"))
# URL path the workspace is served under.
STATIC_SERVER_URL = os.getenv("STATIC_SERVER_URL", "/workspace")
# URL path answering with the serving process's identity. The engine checks it after adopting a
# base URL, so a URL that reaches a server for a different workspace (two engines racing for one
# port) is called out instead of silently 404ing every asset.
STATIC_SERVER_IDENTITY_PATH = "/server-identity"
# Set by the orchestrator on a worker subprocess's environment: the URL of the static server
# already serving this workspace. A worker adopts it so asset URLs it produces outlive it.
ORCHESTRATOR_STATIC_SERVER_BASE_URL_ENV = "GTN_ORCHESTRATOR_STATIC_SERVER_BASE_URL"


def build_server_identity(workspace_path: str | Path) -> dict:
    """The response body a static server answers at ``STATIC_SERVER_IDENTITY_PATH`` with.

    One definition for both sides of the check: the server builds its answer with it, and the
    engine compares against the same function's output for its own workspace, so the field name
    and the canonicalization cannot drift apart. Follows symlinks (``canonicalize_for_identity``)
    so two spellings of one workspace, such as macOS ``/tmp`` and ``/private/tmp``, compare equal.

    Args:
        workspace_path: The workspace directory this server serves, in any spelling.
    """
    return {"workspace_directory": str(canonicalize_for_identity(workspace_path))}
