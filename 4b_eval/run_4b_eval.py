#!/usr/bin/env python3
"""
run_4b_eval.py — Single-Run Evaluation Harness for 4B SWE Agent

Completely separate from the root 31B configuration.
Runs a 4B model (via Ollama OpenAI-compatible API) on a target git repository
(default: 4b_eval/test_repo with interdependent bugs in src/pricing.py and
src/order_processor.py), grades the resulting working tree with pytest,
records metrics/trajectory/patch, and ALWAYS reverts the repository back to
its clean buggy baseline.
"""

import argparse
import json
import re
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
import yaml

EVAL_ROOT = Path(__file__).resolve().parent
DEFAULT_REPO = EVAL_ROOT / "test_repo"
DEFAULT_CONFIG_DIR = EVAL_ROOT / "configs"
DEFAULT_ISSUE = (
    "Customers are being charged incorrect order totals when using percentage "
    "discounts and taxes. Investigation shows interdependent bugs across "
    "src/pricing.py and src/order_processor.py: percentage discounts (0-100 scale) "
    "and cent rounding are handled inconsistently between calculate_line_total and "
    "process_order, tax is calculated on the wrong subtotal, invalid negative or "
    "out-of-range inputs are not rejected with ValueError, and process_order "
    "mutates input item dictionaries in place. Fix both source files so all "
    "tests in pytest pass without modifying any test files."
)

TOOL_DEFINITIONS = [
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Execute a shell command in the repository workspace. Use for pytest, grep, git diff, etc.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Shell command to execute."}
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a file with 1-indexed line numbers. Optional start_line and end_line.",
            "parameters": {
                "type": "object",
                "properties": {
                    "filepath": {"type": "string", "description": "Relative path from workspace root."},
                    "start_line": {"type": "integer", "description": "1-indexed start line (inclusive)."},
                    "end_line": {"type": "integer", "description": "1-indexed end line (inclusive)."},
                },
                "required": ["filepath"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": "Replace an exact unique text block inside a file.",
            "parameters": {
                "type": "object",
                "properties": {
                    "filepath": {"type": "string", "description": "Relative path to file."},
                    "old_string": {"type": "string", "description": "Exact existing text to replace."},
                    "new_string": {"type": "string", "description": "Replacement text."},
                },
                "required": ["filepath", "old_string", "new_string"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Write or overwrite a file in the workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "filepath": {"type": "string", "description": "Relative path to file."},
                    "content": {"type": "string", "description": "Full file content."},
                },
                "required": ["filepath", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_status",
            "description": "Return remaining time, tool call budget, and modified files.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "submit_patch",
            "description": "Finalize changes and submit the patch for grading.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
]


@dataclass
class EvalResult:
    passed: bool
    tests_passed: int
    tests_failed: int
    tests_total: int
    test_files_modified: bool
    submitted: bool
    turns: int
    tool_calls: int
    edit_failures: int
    elapsed_seconds: float
    failure_reason: str
    modified_files: List[str]
    config_snapshot: Dict[str, Any]


def revert_repo(repo_dir: Path) -> None:
    """Revert all tracked changes and remove untracked files in repo_dir."""
    subprocess.run(
        ["git", "reset", "--hard", "HEAD"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        check=True,
    )
    subprocess.run(
        ["git", "clean", "-fd"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        check=True,
    )


def get_modified_files(repo_dir: Path) -> List[str]:
    """Return list of modified or untracked files relative to repo_dir."""
    res = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
    )
    files: List[str] = []
    for line in res.stdout.splitlines():
        if not line.strip():
            continue
        path = line[3:].strip()
        if " -> " in path:
            path = path.split(" -> ", 1)[1].strip()
        if "__pycache__" in path or path.endswith(".pyc"):
            continue
        files.append(path.replace("\\", "/"))
    return files


def is_test_file(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/")
    name = norm.rsplit("/", 1)[-1]
    return (
        norm.startswith("tests/")
        or "/tests/" in norm
        or name.startswith("test_")
        or name.endswith("_test.py")
        or name == "conftest.py"
    )


def run_pytest_grade(repo_dir: Path, timeout_seconds: int = 120) -> Tuple[int, int, int, str]:
    """Run pytest and parse passed/failed/total counts."""
    res = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--tb=short"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
        errors="replace",
    )
    output = (res.stdout or "") + "\n" + (res.stderr or "")
    passed = 0
    failed = 0
    m_pass = re.search(r"(\d+)\s+passed", output)
    m_fail = re.search(r"(\d+)\s+failed", output)
    m_err = re.search(r"(\d+)\s+error", output)
    if m_pass:
        passed = int(m_pass.group(1))
    if m_fail:
        failed += int(m_fail.group(1))
    if m_err:
        failed += int(m_err.group(1))
    total = passed + failed
    return passed, failed, total, output.strip()


class WorkspaceEnv:
    def __init__(self, repo_dir: Path, timeout_seconds: int = 120):
        self.repo_dir = repo_dir.resolve()
        self.timeout_seconds = timeout_seconds
        self.submitted = False
        self.patch_content = ""

    def _safe_path(self, filepath: str) -> Path:
        target = (self.repo_dir / filepath).resolve()
        if self.repo_dir not in target.parents and target != self.repo_dir:
            raise ValueError(f"Path escapes workspace: {filepath}")
        return target

    def run_command(self, command: str) -> str:
        try:
            res = subprocess.run(
                command,
                shell=True,
                cwd=self.repo_dir,
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
                errors="replace",
            )
            combined = ((res.stdout or "") + ("\nSTDERR:\n" + res.stderr if res.stderr else "")).strip()
            if len(combined) > 4000:
                combined = combined[:2000] + "\n... [TRUNCATED] ...\n" + combined[-2000:]
            return combined if combined else "(Command exited with code 0 and empty output)"
        except subprocess.TimeoutExpired:
            return f"ERROR: Command timed out after {self.timeout_seconds}s."
        except Exception as exc:
            return f"ERROR executing command: {exc}"

    def read_file(self, filepath: str, start_line: Optional[int] = None, end_line: Optional[int] = None) -> str:
        try:
            target = self._safe_path(filepath)
        except ValueError as exc:
            return f"ERROR: {exc}"
        if not target.exists() or not target.is_file():
            return f"ERROR: File not found: {filepath}"
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
        total = len(lines)
        s = max(1, start_line or 1)
        e = min(total, end_line or total)
        if s > total:
            return f"ERROR: start_line ({s}) exceeds total lines ({total})."
        return "".join(f"{i:4d} | {lines[i - 1]}" for i in range(s, e + 1))

    def edit_file(self, filepath: str, old_string: str, new_string: str) -> str:
        try:
            target = self._safe_path(filepath)
        except ValueError as exc:
            return f"ERROR: {exc}"
        if not target.exists():
            return f"ERROR: File not found: {filepath}"
        content = target.read_text(encoding="utf-8", errors="replace")
        if old_string not in content:
            return f"ERROR: Target old_string not found in {filepath}. Re-read lines for exact match."
        count = content.count(old_string)
        if count > 1:
            return f"ERROR: Target old_string matched {count} times in {filepath}. Add more context."
        target.write_text(content.replace(old_string, new_string, 1), encoding="utf-8")
        return f"SUCCESS: File {filepath} updated."

    def write_file(self, filepath: str, content: str) -> str:
        try:
            target = self._safe_path(filepath)
        except ValueError as exc:
            return f"ERROR: {exc}"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return f"SUCCESS: File {filepath} written ({len(content)} chars)."

    def get_git_diff(self) -> str:
        subprocess.run(["git", "add", "-N", "."], cwd=self.repo_dir, capture_output=True)
        res = subprocess.run(
            ["git", "diff", "HEAD", "--", ".", ":(exclude)*.pyc", ":(exclude)__pycache__*"],
            cwd=self.repo_dir,
            capture_output=True,
            text=True,
        )
        return res.stdout or ""

    def submit_patch(self) -> str:
        self.submitted = True
        self.patch_content = self.get_git_diff()
        return "SUCCESS: Patch submitted."


def load_4b_configs(config_dir: Path) -> Dict[str, Any]:
    """Load 4B-specific configs from config_dir (never touches 31B root configs)."""
    eval_cfg = yaml.safe_load((config_dir / "eval_config.yaml").read_text(encoding="utf-8")).get("evaluation", {})
    sampling_cfg = yaml.safe_load((config_dir / "sampling.yaml").read_text(encoding="utf-8")) or {}
    system_prompt = (config_dir / "system.md").read_text(encoding="utf-8")
    return {
        "evaluation": eval_cfg,
        "sampling": sampling_cfg,
        "system_prompt": system_prompt,
    }


def _apply_mock_fix(env: WorkspaceEnv) -> None:
    """Simulate a successful agent fix for offline harness verification."""
    env.write_file(
        "src/pricing.py",
        '''"""Pricing helpers for line-item totals and tax calculations."""


def calculate_line_total(
    unit_price_cents: int,
    quantity: int,
    discount_pct: float = 0.0,
) -> int:
    """Calculate the total in cents for a line item after a percentage discount."""
    if unit_price_cents < 0:
        raise ValueError("unit_price_cents must be non-negative")
    if quantity < 0:
        raise ValueError("quantity must be non-negative")
    if not (0.0 <= discount_pct <= 100.0):
        raise ValueError("discount_pct must be between 0 and 100")

    raw_total = unit_price_cents * quantity
    discount_cents = round(raw_total * (discount_pct / 100.0))
    return raw_total - discount_cents


def calculate_tax(amount_cents: int, tax_rate_pct: float) -> int:
    """Calculate tax in cents for a given amount and percentage tax rate."""
    if amount_cents < 0:
        raise ValueError("amount_cents must be non-negative")
    if tax_rate_pct < 0:
        raise ValueError("tax_rate_pct must be non-negative")
    return round(amount_cents * (tax_rate_pct / 100.0))
''',
    )
    env.write_file(
        "src/order_processor.py",
        '''"""Order processing module that coordinates line pricing, coupons, and tax."""

from typing import Any, Dict, List

from src.pricing import calculate_line_total, calculate_tax


def process_order(
    items: List[Dict[str, Any]],
    coupon_pct: float = 0.0,
    tax_rate_pct: float = 0.0,
) -> Dict[str, Any]:
    """Process an order and return subtotal, tax, total, and line breakdowns."""
    if not (0.0 <= coupon_pct <= 100.0):
        raise ValueError("coupon_pct must be between 0 and 100")

    discounted_subtotal_cents = 0
    processed_items: List[Dict[str, Any]] = []

    for item in items:
        unit_price = item["unit_price_cents"]
        qty = item["quantity"]
        item_discount = float(item.get("discount_pct", 0.0))

        effective_discount = min(100.0, item_discount + coupon_pct)
        line_total = calculate_line_total(unit_price, qty, discount_pct=effective_discount)

        discounted_subtotal_cents += line_total

        item_copy = dict(item)
        item_copy["line_total_cents"] = line_total
        processed_items.append(item_copy)

    tax_cents = calculate_tax(discounted_subtotal_cents, tax_rate_pct)
    total_cents = discounted_subtotal_cents + tax_cents

    return {
        "items": processed_items,
        "subtotal_cents": discounted_subtotal_cents,
        "tax_cents": tax_cents,
        "total_cents": total_cents,
    }
''',
    )
    env.submit_patch()


def run_single_eval(
    repo_dir: Path = DEFAULT_REPO,
    config_dir: Path = DEFAULT_CONFIG_DIR,
    issue_statement: str = DEFAULT_ISSUE,
    model_name: str = "qwen3.5:4b",
    ollama_url: str = "http://localhost:11434",
    output_dir: Optional[Path] = None,
    revert_after: bool = True,
    mock_solve: bool = False,
) -> EvalResult:
    """Run one evaluation iteration on repo_dir and revert afterwards."""
    repo_dir = repo_dir.resolve()
    config_dir = config_dir.resolve()
    cfg = load_4b_configs(config_dir)
    eval_cfg = cfg["evaluation"]
    sampling_cfg = cfg["sampling"]
    system_prompt = cfg["system_prompt"]

    max_time_minutes = float(eval_cfg.get("max_time_minutes", 5))
    max_tool_calls = int(eval_cfg.get("max_tool_calls", 28))
    max_turns = int(eval_cfg.get("max_turns", 45))
    timeout_seconds = int(eval_cfg.get("timeout_seconds", 120))
    verification_timeout = int(eval_cfg.get("verification_timeout_seconds", 120))

    temperature = float(sampling_cfg.get("temperature", 0.2))
    top_p = float(sampling_cfg.get("top_p", 0.95))
    max_output_tokens = int(sampling_cfg.get("max_output_tokens", 4096))

    # Ensure clean baseline before starting
    revert_repo(repo_dir)

    env = WorkspaceEnv(repo_dir, timeout_seconds=timeout_seconds)
    trajectory: List[Dict[str, Any]] = []
    turn = 0
    tool_calls_count = 0
    edit_failures = 0
    failure_reason = "unknown"
    start_time = time.time()

    try:
        if mock_solve:
            turn = 3
            tool_calls_count = 4
            _apply_mock_fix(env)
            trajectory.append({"turn": 1, "role": "mock", "action": "fixed_both_files_and_submitted"})
        else:
            messages: List[Dict[str, Any]] = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": f"Problem Statement:\n{issue_statement}"},
            ]
            endpoint = f"{ollama_url.rstrip('/')}/v1/chat/completions"

            while turn < max_turns and not env.submitted:
                elapsed = time.time() - start_time
                if elapsed > max_time_minutes * 60:
                    failure_reason = "timeout"
                    break
                if tool_calls_count >= max_tool_calls:
                    failure_reason = "tool_cap_reached"
                    break

                turn += 1
                payload = {
                    "model": model_name,
                    "messages": messages,
                    "tools": TOOL_DEFINITIONS,
                    "temperature": temperature,
                    "top_p": top_p,
                    "max_tokens": max_output_tokens,
                    "stream": False,
                }
                try:
                    resp = requests.post(endpoint, json=payload, timeout=180)
                    if resp.status_code != 200:
                        failure_reason = f"api_error_{resp.status_code}"
                        break
                    message = resp.json()["choices"][0]["message"]
                except Exception as exc:
                    failure_reason = f"connection_error: {exc}"
                    break

                messages.append(message)
                trajectory.append({"turn": turn, "role": "assistant", "message": message})

                tool_calls = message.get("tool_calls", [])
                if not tool_calls:
                    messages.append({
                        "role": "user",
                        "content": "Continue investigating, editing, testing with pytest, or call submit_patch().",
                    })
                    continue

                for tc in tool_calls:
                    tool_calls_count += 1
                    fn = tc["function"]
                    fn_name = fn["name"]
                    try:
                        fn_args = json.loads(fn.get("arguments", "{}"))
                    except Exception:
                        fn_args = {}

                    if fn_name == "run_command":
                        tool_out = env.run_command(fn_args.get("command", ""))
                    elif fn_name == "read_file":
                        tool_out = env.read_file(
                            fn_args.get("filepath", ""),
                            fn_args.get("start_line"),
                            fn_args.get("end_line"),
                        )
                    elif fn_name == "edit_file":
                        tool_out = env.edit_file(
                            fn_args.get("filepath", ""),
                            fn_args.get("old_string", ""),
                            fn_args.get("new_string", ""),
                        )
                        if tool_out.startswith("ERROR:"):
                            edit_failures += 1
                    elif fn_name == "write_file":
                        tool_out = env.write_file(fn_args.get("filepath", ""), fn_args.get("content", ""))
                    elif fn_name == "get_status":
                        rem_s = max(0, int(max_time_minutes * 60 - (time.time() - start_time)))
                        rem_t = max(0, max_tool_calls - tool_calls_count)
                        mods = get_modified_files(repo_dir)
                        tool_out = f"Remaining: {rem_s}s, {rem_t} tool calls. Modified: {mods}"
                    elif fn_name == "submit_patch":
                        tool_out = env.submit_patch()
                    else:
                        tool_out = f"ERROR: Unknown tool '{fn_name}'."

                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc.get("id", f"call_{tool_calls_count}"),
                        "name": fn_name,
                        "content": tool_out,
                    })
                    trajectory.append({
                        "turn": turn,
                        "role": "tool",
                        "tool_name": fn_name,
                        "output": tool_out[:1000],
                    })

                    if env.submitted or tool_calls_count >= max_tool_calls:
                        break
            else:
                if not env.submitted and turn >= max_turns:
                    failure_reason = "turn_cap_reached"

        elapsed_seconds = round(time.time() - start_time, 2)
        modified_files = get_modified_files(repo_dir)
        test_files_modified = any(is_test_file(f) for f in modified_files)
        patch = env.get_git_diff()

        tests_passed, tests_failed, tests_total, pytest_out = run_pytest_grade(
            repo_dir, timeout_seconds=verification_timeout
        )

        passed = (
            tests_total > 0
            and tests_failed == 0
            and not test_files_modified
        )
        if passed:
            failure_reason = "passed"
        elif test_files_modified:
            failure_reason = "modified_test_files"
        elif not patch.strip():
            if failure_reason == "unknown":
                failure_reason = "no_patch"
        elif tests_failed > 0:
            failure_reason = "tests_failed"

        result = EvalResult(
            passed=passed,
            tests_passed=tests_passed,
            tests_failed=tests_failed,
            tests_total=tests_total,
            test_files_modified=test_files_modified,
            submitted=env.submitted,
            turns=turn,
            tool_calls=tool_calls_count,
            edit_failures=edit_failures,
            elapsed_seconds=elapsed_seconds,
            failure_reason=failure_reason,
            modified_files=modified_files,
            config_snapshot={
                "evaluation": eval_cfg,
                "sampling": sampling_cfg,
                "system_prompt_words": len(system_prompt.split()),
            },
        )

        if output_dir is not None:
            output_dir.mkdir(parents=True, exist_ok=True)
            (output_dir / "metrics.json").write_text(
                json.dumps(asdict(result), indent=2), encoding="utf-8"
            )
            (output_dir / "trajectory.json").write_text(
                json.dumps(trajectory, indent=2), encoding="utf-8"
            )
            (output_dir / "patch.diff").write_text(patch, encoding="utf-8")
            (output_dir / "pytest_output.txt").write_text(pytest_out, encoding="utf-8")

        return result
    finally:
        if revert_after:
            revert_repo(repo_dir)


def main() -> None:
    parser = argparse.ArgumentParser(description="Single-run 4B SWE Agent Evaluation Harness")
    parser.add_argument("--repo", type=Path, default=DEFAULT_REPO)
    parser.add_argument("--config-dir", type=Path, default=DEFAULT_CONFIG_DIR)
    parser.add_argument("--issue", type=str, default=DEFAULT_ISSUE)
    parser.add_argument("--model", type=str, default="qwen3.5:4b")
    parser.add_argument("--ollama-url", type=str, default="http://localhost:11434")
    parser.add_argument("--output-dir", type=Path, default=EVAL_ROOT / "results" / "latest")
    parser.add_argument("--no-revert", action="store_true", help="Skip reverting test_repo after run")
    parser.add_argument("--mock-solve", action="store_true", help="Simulate a valid fix without Ollama")
    args = parser.parse_args()

    res = run_single_eval(
        repo_dir=args.repo,
        config_dir=args.config_dir,
        issue_statement=args.issue,
        model_name=args.model,
        ollama_url=args.ollama_url,
        output_dir=args.output_dir,
        revert_after=not args.no_revert,
        mock_solve=args.mock_solve,
    )
    print(json.dumps(asdict(res), indent=2))
    sys.exit(0 if res.passed else 1)


if __name__ == "__main__":
    main()
