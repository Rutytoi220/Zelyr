"""Modular capability scaling evaluation suite for Zelyr."""

from zelyr.eval.scaling_experiment.fake_tools import (
    SERVICE_PROFILE_TOOL_ID,
    VALID_APPLY_MODES,
    VALID_PROFILE_PROPERTIES,
    InMemoryExperimentStore,
    ServiceProfileConfigTool,
    build_fake_tool_registry,
)
from zelyr.eval.scaling_experiment.runner import (
    DEFAULT_TIER_ORDER,
    ModelSpec,
    ScalingExperimentRunner,
    TrialRecord,
    build_experiment_report,
    classify_trial_outcome,
    count_duplicate_actions,
    infer_model_differences,
    probe_local_ollama_models,
    redact_text,
    redact_transcript,
    redact_value,
    sort_models_by_tier,
)
from zelyr.eval.scaling_experiment.tasks import (
    DEFAULT_EXPERIMENT_CONFIG,
    SCALING_TASKS,
    ExperimentRunConfig,
    ScalingTaskSpec,
    get_scaling_tasks,
)

__all__ = [
    "DEFAULT_EXPERIMENT_CONFIG",
    "DEFAULT_TIER_ORDER",
    "ExperimentRunConfig",
    "InMemoryExperimentStore",
    "ModelSpec",
    "SCALING_TASKS",
    "SERVICE_PROFILE_TOOL_ID",
    "ScalingExperimentRunner",
    "ScalingTaskSpec",
    "ServiceProfileConfigTool",
    "TrialRecord",
    "VALID_APPLY_MODES",
    "VALID_PROFILE_PROPERTIES",
    "build_experiment_report",
    "build_fake_tool_registry",
    "classify_trial_outcome",
    "count_duplicate_actions",
    "get_scaling_tasks",
    "infer_model_differences",
    "probe_local_ollama_models",
    "redact_text",
    "redact_transcript",
    "redact_value",
    "sort_models_by_tier",
]
