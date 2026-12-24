"""Worker-side Codex adapter for the ScienceBench GUI MCP server."""

import os

# Keep dependency metadata imports offline in the trial process as well as tests.
os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
