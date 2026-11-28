#!/usr/bin/env python3
"""
optimize_4b.py — Iterative 4B Agent Configuration Optimizer

Iteratively runs `run_4b_eval.py` against `4b_eval/test_repo` (which contains
interdependent bugs across src/pricing.py and src/order_processor.py),
reverts the test repository after every single run, diagnoses failures,
adapts 4B sampling/eval/prompt configurations, and selects the optimum config.

Completely separate from the root 31B configs — never modifies root files.
"""

import argparse
import json
import shutil
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List

import requests
import yaml

from run_4b_eval import (
    DEFAULT_CONFIG_DIR,
    DEFAULT_ISSUE,
    DEFAULT_REPO,
    EVAL_ROOT,
    EvalResult,
    run_single_eval,
)

# Candidate 4B configuration profiles to explore iteratively
CANDIDATE_PROFILES: List[Dict[str, Any]] = [
    {
        "name": "baseline_4b",
        "sampling": {
            "temperature": 0.2,
            "top_p": 0.95,
            "max_output_tokens": 4096,
            "thinking_config": {"thinking_budget": 2048, "include_thoughts": True},
        },
        "evaluation": {
            "max_time_minutes": 5,
            "max_tool_calls": 28,
            "max_turns": 45,
            "timeout_seconds": 120,
            "verification_timeout_seconds": 120,
        },
        "prompt_suffix": "",
    },
    {
        "name": "deterministic_tight",
        "sampling": {
            "temperature": 0.0,
            "top_p": 1.0,
            "max_output_tokens": 3072,
            "thinking_config": {"thinking_budget": 1024, "include_thoughts": False},
        },
        "evaluation": {
            "max_time_minutes": 4,
            "max_tool_calls": 20,
            "max_turns": 30,
            "timeout_seconds": 90,
            "verification_timeout_seconds": 120,
        },
        "prompt_suffix": "\n- Always read both src/pricing.py and src/order_processor.py before making edits.\n",
    },
    {
        "name": "high_thought_headroom",
        "sampling": {
            "temperature": 0.15,
            "top_p": 0.95,
            "max_output_tokens": 4096,
            "thinking_config": {"thinking_budget": 4096, "include_thoughts": True},
        },
        "evaluation": {
            "max_time_minutes": 6,
            "max_tool_calls": 34,
            "max_turns": 55,
            "timeout_seconds": 120,
            "verification_timeout_seconds": 120,
        },
        "prompt_suffix": "\n- Trace unit conversions and rounding across module boundaries before editing.\n",
    },
    {
        "name": "escape_deadlock_temp",
        "sampling": {
            "temperature": 0.3,
            "top_p": 0.9,
            "max_output_tokens": 4096,
            "thinking_config": {"thinking_budget": 2048, "include_thoughts": True},
        },
        "evaluation": {
            "max_time_minutes": 5,
            "max_tool_calls": 30,
            "max_turns": 50,
            "timeout_seconds": 120,
            "verification_timeout_seconds": 120,
        },
        "prompt_suffix": "",
    },
]


def score_result(res: EvalResult) -> float:
    """Compute composite score: pass rate first, then efficiency."""
    if res.passed:
        return (
            1000.0
            - 2.0 * res.tool_calls
            - 5.0 * res.edit_failures
            - 1.0 * res.turns
            - 0.1 * res.elapsed_seconds
        )
    base = 100.0 * (res.tests_passed / max(1, res.tests_total))
    if res.test_files_modified:
        base -= 500.0
    return round(base - 0.5 * res.edit_failures, 2)


def materialize_config_dir(
    base_config_dir: Path,
    target_config_dir: Path,
    profile: Dict[str, Any],
) -> None:
    """Write a self-contained 4B config directory for one iteration."""
    target_config_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(base_config_dir / "agent.yaml", target_config_dir / "agent.yaml")

    (target_config_dir / "sampling.yaml").write_text(
        yaml.safe_dump(profile["sampling"], sort_keys=False), encoding="utf-8"
    )
    (target_config_dir / "eval_config.yaml").write_text(
        yaml.safe_dump({"evaluation": profile["evaluation"]}, sort_keys=False),
        encoding="utf-8",
    )
    base_prompt = (base_config_dir / "system.md").read_text(encoding="utf-8")
    (target_config_dir / "system.md").write_text(
        base_prompt.rstrip() + profile.get("prompt_suffix", "") + "\n",
        encoding="utf-8",
    )


def adapt_profile_from_failure(profile: Dict[str, Any], res: EvalResult, step_idx: int) -> Dict[str, Any]:
    """Generate an adapted 4B profile when the previous run failed."""
    adapted = json.loads(json.dumps(profile))
    adapted["name"] = f"adapted_iter_{step_idx}"
    sampling = adapted["sampling"]
    evaluation = adapted["evaluation"]

    if res.edit_failures >= 2 and sampling["temperature"] < 0.25:
        sampling["temperature"] = round(min(0.35, sampling["temperature"] + 0.15), 2)
    if res.failure_reason in ("tool_cap_reached", "turn_cap_reached"):
        evaluation["max_tool_calls"] = min(45, evaluation["max_tool_calls"] + 8)
        evaluation["max_turns"] = min(70, evaluation["max_turns"] + 15)
    if res.test_files_modified:
        adapted["prompt_suffix"] = (
            adapted.get("prompt_suffix", "")
            + "\n- CRITICAL: Editing tests/ results in instant failure. Only edit src/ files.\n"
        )
    if res.tests_failed > 0 and not res.test_files_modified:
        sampling["thinking_config"]["thinking_budget"] = min(
            4096, sampling["thinking_config"].get("thinking_budget", 1024) + 1024
        )
        sampling["thinking_config"]["include_thoughts"] = True
    return adapted


def write_reports(results_dir: Path, records: List[Dict[str, Any]], best_record: Dict[str, Any]) -> None:
    """Save summary.json and report.md."""
    summary = {
        "total_iterations": len(records),
        "best_iteration": best_record["iteration"],
        "best_profile": best_record["profile_name"],
        "best_score": best_record["score"],
        "best_passed": best_record["result"]["passed"],
        "iterations": records,
    }
    (results_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")

    lines = [
        "# 4B Iterative Evaluation & Config Optimization Report",
        "",
        f"- **Total Iterations**: {len(records)}",
        f"- **Best Profile**: `{best_record['profile_name']}` (Iteration {best_record['iteration']}, Score: {best_record['score']:.2f})",
        f"- **Best Config Saved To**: `4b_eval/configs/best/`",
        "",
        "| Iter | Profile | Passed | Tests | Tool Calls | Turns | Edit Fails | Time (s) | Reason | Score |",
        "|---:|---|---:|---:|---:|---:|---:|---:|---|---:|",
    ]
    for rec in records:
        r = rec["result"]
        lines.append(
            f"| {rec['iteration']} | `{rec['profile_name']}` | {r['passed']} | "
            f"{r['tests_passed']}/{r['tests_total']} | {r['tool_calls']} | {r['turns']} | "
            f"{r['edit_failures']} | {r['elapsed_seconds']} | `{r['failure_reason']}` | {rec['score']:.2f} |"
        )
    (results_dir / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def check_ollama_ready(ollama_url: str, model_name: str) -> None:
    """Verify Ollama is reachable and the target model is available before running."""
    tags_url = f"{ollama_url.rstrip('/')}/api/tags"
    try:
        resp = requests.get(tags_url, timeout=5)
        resp.raise_for_status()
    except Exception as exc:
        print(
            f"ERROR: Cannot reach Ollama at {ollama_url} ({exc}).\n"
            "Start Ollama first (run `ollama serve` or launch the Ollama app), then retry.",
            file=sys.stderr,
        )
        sys.exit(1)

    models = [m.get("name", "") for m in resp.json().get("models", [])]
    if models and model_name not in models and f"{model_name}:latest" not in models:
        print(
            f"WARNING: Model '{model_name}' not found in Ollama.\n"
            f"Available models: {', '.join(models)}\n"
            f"Pull it with: ollama pull {model_name}",
            file=sys.stderr,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Iterative 4B Config Optimizer")
    parser.add_argument("--repo", type=Path, default=DEFAULT_REPO)
    parser.add_argument("--base-config-dir", type=Path, default=DEFAULT_CONFIG_DIR)
    parser.add_argument("--results-dir", type=Path, default=EVAL_ROOT / "results")
    parser.add_argument("--issue", type=str, default=DEFAULT_ISSUE)
    parser.add_argument("--model", type=str, default="qwen3.5:4b")
    parser.add_argument("--ollama-url", type=str, default="http://localhost:11434")
    parser.add_argument("--max-iters", type=int, default=4)
    parser.add_argument("--apply-best", action="store_true", help="Also overwrite 4b_eval/configs/ with best config")
    parser.add_argument("--mock-solve", action="store_true", help="Run offline mock verification without Ollama")
    args = parser.parse_args()

    if not args.mock_solve:
        check_ollama_ready(args.ollama_url, args.model)

    args.results_dir.mkdir(parents=True, exist_ok=True)
    records: List[Dict[str, Any]] = []
    queue: List[Dict[str, Any]] = list(CANDIDATE_PROFILES)

    for idx in range(1, args.max_iters + 1):
        profile = queue.pop(0) if queue else adapt_profile_from_failure(records[-1]["profile"], last_res, idx)
        iter_dir = args.results_dir / f"iter_{idx:03d}"
        iter_cfg_dir = iter_dir / "configs"
        materialize_config_dir(args.base_config_dir, iter_cfg_dir, profile)

        print(f"\n=== Iteration {idx}/{args.max_iters} | Profile: {profile['name']} ===")
        last_res = run_single_eval(
            repo_dir=args.repo,
            config_dir=iter_cfg_dir,
            issue_statement=args.issue,
            model_name=args.model,
            ollama_url=args.ollama_url,
            output_dir=iter_dir,
            revert_after=True,
            mock_solve=args.mock_solve,
        )
        sc = score_result(last_res)
        print(
            f"Result: passed={last_res.passed} ({last_res.tests_passed}/{last_res.tests_total}), "
            f"reason={last_res.failure_reason}, tools={last_res.tool_calls}, score={sc:.2f}"
        )

        records.append({
            "iteration": idx,
            "profile_name": profile["name"],
            "profile": profile,
            "score": sc,
            "result": asdict(last_res),
            "config_dir": str(iter_cfg_dir),
        })

        # If a run failed and we still have iterations left, prepend an adapted profile
        if not last_res.passed and idx < args.max_iters:
            adapted = adapt_profile_from_failure(profile, last_res, idx + 1)
            queue.insert(0, adapted)

    best_record = max(records, key=lambda r: r["score"])
    best_dir = args.base_config_dir / "best"
    if best_dir.exists():
        shutil.rmtree(best_dir)
    shutil.copytree(best_record["config_dir"], best_dir)

    if args.apply_best:
        for fname in ("agent.yaml", "eval_config.yaml", "sampling.yaml", "system.md"):
            shutil.copy2(best_dir / fname, args.base_config_dir / fname)

    write_reports(args.results_dir, records, best_record)
    print(f"\nOptimization complete. Best profile: {best_record['profile_name']} (score={best_record['score']:.2f})")
    print(f"Best config saved to: {best_dir}")
    print(f"Report saved to:      {args.results_dir / 'report.md'}")


if __name__ == "__main__":
    main()
