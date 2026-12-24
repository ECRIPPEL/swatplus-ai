"""Where the assistant keeps its own files on this computer.

``%LOCALAPPDATA%/SWATplus-ai`` (the home folder elsewhere): the AI chosen,
the ChatGPT registration and session. The API keys go to the system's
credential store (:mod:`swatplus_ai.llm.tokens`). Nothing of it is kept in
a project.
"""

from __future__ import annotations

import os
from pathlib import Path

USER_DIR_NAME = "SWATplus-ai"


def user_dir() -> Path:
    """The assistant's folder for this user (not created here)."""
    return Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / USER_DIR_NAME


__all__ = ["USER_DIR_NAME", "user_dir"]
