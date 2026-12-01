"""Whole-graph tooling on top of NoDL: observe, describe, conform, diff, generate and edit."""

import warnings

# nodl_schema imports pydantic.v1, which warns on every import under Python 3.14.
warnings.filterwarnings(
    "ignore", message="Core Pydantic V1 functionality isn't compatible"
)
