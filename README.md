# Gemma 4 E4B SWE Agent — Kaggle Competition Submission

## Competition Overview

**Competition:** Google - The Gemma 4 Developer Agent Competition  
**Objective:** Build an autonomous SWE agent using Gemma 4 that solves ~120 software engineering tasks (bug fixes, feature additions) from private repositories.  
**Model:** `gemma-4-e4b-it-qat-w4a16-ct` (4B parameter edge-optimized QAT variant)  
**Evaluation:** Percentage of tasks where the agent's git patch passes the repository's hidden unit tests.  
**Runtime:** 12 hours total across all ~120 tasks on 4× L4 GPU hardware.

---

## Post-Mortem & Fixes for the 0.03 Baseline

| Root Cause | What Happened | Fix Applied |
|---|---|---|
| **Test Modification Trap** | 4B models frequently "fix" bugs by editing assertions in `tests/test_*.py`. In SWE-bench/Kaggle, **any edit to test files results in automatic zero score**. | Explicit non-negotiable rule added in `prompts/system.md`: NEVER touch test files; patch must only touch source code. |
| **Context Amnesia Across Turns** | `include_thoughts: false` stripped internal reasoning from previous turns, causing the model to forget its diagnosis between tool calls. | Changed to `include_thoughts: true` with a `thinking_budget: 2048` so multi-turn hypotheses persist. |
| **Suffocating Tool & Time Caps** | Caps were `max_tool_calls: 25`, `max_time_minutes: 5`. The agent timed out or ran out of calls before completing complex multi-file tasks. | Raised to `max_time_minutes: 8`, `max_tool_calls: 36`, `max_turns: 70`. Fits comfortably within the 12-hr multi-GPU budget while giving tasks the needed headroom. |
| **Graph Tool Distractions** | Declaring graph tools caused the model to waste turns querying tools that often returned empty results on private repos. | Simplified to the 6 battle-tested core tools (`run_command`, `read_file`, `edit_file`, `write_file`, `get_status`, `submit_patch`). |
| **Deterministic Retry Deadlocks** | `temperature: 0.0` caused the agent to repeat the exact same failed `edit_file` call on whitespace mismatches. | Tuned to `temperature: 0.2`, `top_p: 0.95` for minor flexibility to escape deadlocks while keeping code generation precise. |

---

## Project Structure

```
kaggle/
├── agent.yaml              # Root agent config (REQUIRED)
├── eval_config.yaml        # Per-task resource caps
├── configs/
│   └── sampling.yaml       # Generation parameters & thinking budget
├── prompts/
│   └── system.md           # Refined 5-step SWE system prompt
├── local_harness.py        # Local simulation runner for offline testing
├── sample_repo/            # Benchmark test repository
├── build_submission.py     # Packaging script → submission.zip
├── submission.zip          # Evaluated zip archive ready for Kaggle
├── TUNING_GUIDE.md         # Hyperparameter tuning reference
└── README.md               # This documentation
```

---

## Packaging & Submitting

Run the builder to validate and create `submission.zip`:
```bash
python build_submission.py
```
Upload `submission.zip` directly to the Kaggle submission portal.
