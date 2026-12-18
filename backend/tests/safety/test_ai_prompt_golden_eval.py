"""Golden-set AI prompt versioning and fail-closed validation CI gate."""

from __future__ import annotations

from app.ai.evals.prompt_eval import evaluate_agent_prompts_golden_set, get_prompt_version_manifest


def test_agent_prompts_pass_golden_set_ci_gate() -> None:
    report = evaluate_agent_prompts_golden_set()
    assert report["passed"] is True, report["errors"]
    assert report["agent_count"] >= 9
    manifest = get_prompt_version_manifest()
    assert all(len(entry["sha256"]) == 64 for entry in manifest)
