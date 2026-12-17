"""Tests that `.env` values reach libraries which read their environment once, at import."""

import os
import subprocess
import sys
from pathlib import Path

from griptape_nodes.utils.engine_dirs import CONFIG_DIR_ENV_VAR, DATA_DIR_ENV_VAR, STATE_DIR_ENV_VAR

_PRINT_HF_HUB_CACHE = """
from griptape_nodes.retained_mode.engine import Engine

Engine()

from huggingface_hub import constants

print(constants.HF_HUB_CACHE)
"""


def test_hf_hub_cache_from_env_file_reaches_huggingface_hub(tmp_path: Path) -> None:
    """A built engine's `huggingface_hub` uses the cache named in the global `.env` file.

    Runs in a fresh interpreter: this one has imported `huggingface_hub` already, which freezes its constants.
    """
    config_dir = tmp_path / "config"
    env_file = config_dir / ".env"
    env_file.parent.mkdir(parents=True)
    hub_cache = tmp_path / "hf-cache"
    env_file.write_text(f"HF_HUB_CACHE={hub_cache}\n")

    env = {key: value for key, value in os.environ.items() if not key.startswith(("HF_", "GTN_"))}
    env[CONFIG_DIR_ENV_VAR] = str(config_dir)
    env[DATA_DIR_ENV_VAR] = str(tmp_path / "data")
    env[STATE_DIR_ENV_VAR] = str(tmp_path / "state")

    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", _PRINT_HF_HUB_CACHE],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )

    assert result.stdout.strip().splitlines()[-1] == str(hub_cache)
