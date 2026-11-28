"""Provider CLI adapters, runner plumbing, capabilities, and model catalogs."""

from .capabilities import AdapterExecutionBackend, all_capabilities, provider_capabilities
from .catalog import RUNNERS, fetch_models, parse_model_list
from .claude import run_claude
from .codex import run_gpt
from .gemini import run_gemini
from .runner import (
    QuietDraft,
    Runner,
    _json_line,
    child_env,
    gpt_instructions_file,
    kill_tree,
    last_json,
    quick_run,
    resolve_bin,
    tail,
    write_support_files,
)

__all__ = [
    "write_support_files",
    "gpt_instructions_file",
    "resolve_bin",
    "child_env",
    "quick_run",
    "kill_tree",
    "tail",
    "last_json",
    "Runner",
    "QuietDraft",
    "_json_line",
    "run_gpt",
    "run_gemini",
    "run_claude",
    "RUNNERS",
    "parse_model_list",
    "fetch_models",
    "provider_capabilities",
    "all_capabilities",
    "AdapterExecutionBackend",
]
