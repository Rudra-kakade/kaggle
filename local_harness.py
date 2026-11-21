#!/usr/bin/env python3
"""
=============================================================================
local_harness.py — Local SWE Agent Test Runner for Kaggle Competition
=============================================================================

Simulates the Kaggle evaluation harness locally against any real Git repository.
Uses your local Ollama instance (e.g. qwen3.5:4b) via the OpenAI-compatible API.

Features:
  - Implements the exact 6 Kaggle harness tools:
      • run_command(command)
      • read_file(filepath, start_line, end_line)
      • edit_file(filepath, old_string, new_string)
      • write_file(filepath, content)
      • get_status()
      • submit_patch()
  - Enforces per-task budget limits from eval_config.yaml (time, tool calls, turns)
  - Loads prompts/system.md and configs/sampling.yaml
  - Records full trajectory to trajectory.json
  - Exports final git patch to patch.diff

Usage:
  # Quick test on any local repo:
  python local_harness.py --repo "C:/path/to/my_repo" --issue "Fix ZeroDivisionError in calculate_average"

  # With custom model or Ollama URL:
  python local_harness.py --repo "./test_repo" --issue "Fix issue #12" --model "qwen3.5:4b" --ollama-url "http://localhost:11434"
"""

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
import yaml

# ---------------------------------------------------------------------------
# Tool Specifications (JSON Schema for OpenAI / Ollama function calling)
# ---------------------------------------------------------------------------
TOOL_DEFINITIONS = [
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Execute a shell command in the repository workspace. Use for pytest, grep, find, etc.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "The exact shell command to execute."
                    }
                },
                "required": ["command"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a file with 1-indexed line numbers. Optional start_line and end_line for slicing.",
            "parameters": {
                "type": "object",
                "properties": {
                    "filepath": {
                        "type": "string",
                        "description": "Relative path to the file from workspace root."
                    },
                    "start_line": {
                        "type": "integer",
                        "description": "1-indexed starting line number (inclusive)."
                    },
                    "end_line": {
                        "type": "integer",
                        "description": "1-indexed ending line number (inclusive)."
                    }
                },
                "required": ["filepath"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": "Replace exact text block inside a file. old_string must match exactly character-for-character.",
            "parameters": {
                "type": "object",
                "properties": {
                    "filepath": {
                        "type": "string",
                        "description": "Relative path to the file to edit."
                    },
                    "old_string": {
                        "type": "string",
                        "description": "The exact string currently in the file to be replaced."
                    },
                    "new_string": {
                        "type": "string",
                        "description": "The replacement string."
                    }
                },
                "required": ["filepath", "old_string", "new_string"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Write or overwrite a file in the workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "filepath": {
                        "type": "string",
                        "description": "Relative path to the file."
                    },
                    "content": {
                        "type": "string",
                        "description": "Full content to write to the file."
                    }
                },
                "required": ["filepath", "content"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "get_status",
            "description": "Free call. Returns remaining time, tool call budget, and current git status of modified files.",
            "parameters": {
                "type": "object",
                "properties": {}
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "submit_patch",
            "description": "Finalize your changes and submit the patch for grading. Call this when fix and verification are complete.",
            "parameters": {
                "type": "object",
                "properties": {}
            }
        }
    }
]


# ---------------------------------------------------------------------------
# Workspace Tool Implementations
# ---------------------------------------------------------------------------
class WorkspaceEnvironment:
    def __init__(self, repo_dir: Path, timeout_seconds: int = 120):
        self.repo_dir = repo_dir.resolve()
        self.timeout_seconds = timeout_seconds
        self.submitted = False
        self.patch_content = ""

    def run_command(self, command: str) -> str:
        """Executes a command inside the workspace directory."""
        try:
            # Use shell execution
            result = subprocess.run(
                command,
                shell=True,
                cwd=self.repo_dir,
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
                errors="replace"
            )
            out = result.stdout or ""
            err = result.stderr or ""
            combined = (out + ("\nSTDERR:\n" + err if err else "")).strip()

            # Limit output length to prevent context explosion
            if len(combined) > 4000:
                combined = combined[:2000] + "\n... [TRUNCATED] ...\n" + combined[-2000:]
            return combined if combined else "(Command exited with code 0 and empty output)"
        except subprocess.TimeoutExpired:
            return f"ERROR: Command timed out after {self.timeout_seconds} seconds."
        except Exception as e:
            return f"ERROR executing command: {str(e)}"

    def read_file(self, filepath: str, start_line: Optional[int] = None, end_line: Optional[int] = None) -> str:
        """Reads lines with 1-indexed numbering."""
        target = (self.repo_dir / filepath).resolve()
        if not target.exists() or not target.is_file():
            return f"ERROR: File not found: {filepath}"
        try:
            with open(target, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
            
            total_lines = len(lines)
            s = max(1, start_line or 1)
            e = min(total_lines, end_line or total_lines)

            if s > total_lines:
                return f"ERROR: start_line ({s}) exceeds total lines ({total_lines})."

            output_lines = []
            for idx in range(s, e + 1):
                output_lines.append(f"{idx:4d} | {lines[idx - 1]}")
            return "".join(output_lines)
        except Exception as e:
            return f"ERROR reading file: {str(e)}"

    def edit_file(self, filepath: str, old_string: str, new_string: str) -> str:
        """Exact block replacement."""
        target = (self.repo_dir / filepath).resolve()
        if not target.exists():
            return f"ERROR: File not found: {filepath}"
        try:
            with open(target, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
            
            if old_string not in content:
                return f"ERROR: Target old_string not found in {filepath}. Please re-read the file with line numbers to get exact characters/indentation."
            
            occurrences = content.count(old_string)
            if occurrences > 1:
                return f"ERROR: Target old_string found {occurrences} times in {filepath}. Provide more surrounding context to disambiguate."
            
            new_content = content.replace(old_string, new_string, 1)
            with open(target, "w", encoding="utf-8") as f:
                f.write(new_content)
            return f"SUCCESS: File {filepath} updated successfully."
        except Exception as e:
            return f"ERROR editing file: {str(e)}"

    def write_file(self, filepath: str, content: str) -> str:
        """Writes or overwrites a file."""
        target = (self.repo_dir / filepath).resolve()
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "w", encoding="utf-8") as f:
                f.write(content)
            return f"SUCCESS: File {filepath} written ({len(content)} characters)."
        except Exception as e:
            return f"ERROR writing file: {str(e)}"

    def get_git_diff(self) -> str:
        """Returns the working tree git diff HEAD, excluding pycache/bytecode."""
        try:
            # Clean bytecode artifacts
            subprocess.run("git add -N .", shell=True, cwd=self.repo_dir, capture_output=True, text=True)
            res = subprocess.run("git diff HEAD -- . \":(exclude)*.pyc\" \":(exclude)__pycache__*\"", shell=True, cwd=self.repo_dir, capture_output=True, text=True)
            return res.stdout or ""
        except Exception as e:
            return f"ERROR getting git diff: {e}"

    def submit_patch(self) -> str:
        """Finalizes the patch."""
        self.submitted = True
        self.patch_content = self.get_git_diff()
        return "SUCCESS: Patch submitted successfully. Stopping execution."


# ---------------------------------------------------------------------------
# Runner Engine
# ---------------------------------------------------------------------------
class LocalSWEAgentRunner:
    def __init__(
        self,
        repo_dir: str,
        issue_statement: str,
        model_name: str = "qwen3.5:4b",
        ollama_url: str = "http://localhost:11434",
        config_dir: Path = Path(__file__).parent,
    ):
        self.repo_dir = Path(repo_dir).resolve()
        self.issue_statement = issue_statement
        self.model_name = model_name
        self.ollama_url = ollama_url.rstrip("/")
        self.config_dir = config_dir

        # Load configs
        self.load_configurations()

        # Initialize environment
        self.env = WorkspaceEnvironment(self.repo_dir, timeout_seconds=self.timeout_seconds)

        # Budget tracking
        self.tool_calls_count = 0
        self.start_time = 0.0

    def load_configurations(self):
        # 1. System prompt
        prompt_path = self.config_dir / "prompts" / "system.md"
        if prompt_path.exists():
            self.system_prompt = prompt_path.read_text(encoding="utf-8")
        else:
            self.system_prompt = "You are an autonomous software engineer. Fix the reported issue and submit a patch."

        # 2. Eval config
        eval_path = self.config_dir / "eval_config.yaml"
        if eval_path.exists():
            eval_data = yaml.safe_load(eval_path.read_text(encoding="utf-8")).get("evaluation", {})
            self.max_time_minutes = eval_data.get("max_time_minutes", 5)
            self.max_tool_calls = eval_data.get("max_tool_calls", 25)
            self.max_turns = eval_data.get("max_turns", 30)
            self.timeout_seconds = eval_data.get("timeout_seconds", 120)
        else:
            self.max_time_minutes = 5
            self.max_tool_calls = 25
            self.max_turns = 30
            self.timeout_seconds = 120

        # 3. Sampling config
        sampling_path = self.config_dir / "configs" / "sampling.yaml"
        if sampling_path.exists():
            sampling_data = yaml.safe_load(sampling_path.read_text(encoding="utf-8"))
            self.temperature = sampling_data.get("temperature", 0.0)
            self.max_output_tokens = sampling_data.get("max_output_tokens", 4096)
        else:
            self.temperature = 0.0
            self.max_output_tokens = 4096

    def get_status_str(self) -> str:
        elapsed_sec = time.time() - self.start_time
        remaining_sec = max(0, int((self.max_time_minutes * 60) - elapsed_sec))
        remaining_tools = max(0, self.max_tool_calls - self.tool_calls_count)

        # Git status
        git_res = subprocess.run("git status --short", shell=True, cwd=self.repo_dir, capture_output=True, text=True)
        changes = git_res.stdout.strip() or "(no uncommitted changes)"

        return (
            f"Status: {remaining_sec}s remaining, {remaining_tools} tool calls remaining.\n"
            f"Modified files:\n{changes}"
        )

    def execute_tool(self, name: str, args: Dict[str, Any]) -> str:
        """Dispatches tool execution."""
        self.tool_calls_count += 1
        print(f"\n⚙️  Tool Call [{self.tool_calls_count}/{self.max_tool_calls}]: {name}")
        for k, v in args.items():
            val_str = str(v)
            if len(val_str) > 80:
                val_str = val_str[:77] + "..."
            print(f"    • {k}: {val_str}")

        if name == "run_command":
            return self.env.run_command(args.get("command", ""))
        elif name == "read_file":
            return self.env.read_file(
                args.get("filepath", ""),
                args.get("start_line"),
                args.get("end_line")
            )
        elif name == "edit_file":
            return self.env.edit_file(
                args.get("filepath", ""),
                args.get("old_string", ""),
                args.get("new_string", "")
            )
        elif name == "write_file":
            return self.env.write_file(
                args.get("filepath", ""),
                args.get("content", "")
            )
        elif name == "get_status":
            return self.get_status_str()
        elif name == "submit_patch":
            return self.env.submit_patch()
        else:
            return f"ERROR: Unknown tool '{name}'."

    def run(self) -> Tuple[bool, str]:
        print("=" * 70)
        print("🚀 Starting Local SWE Agent Run")
        print(f"Target Repo:   {self.repo_dir}")
        print(f"Model:         {self.model_name} via {self.ollama_url}")
        print(f"Max Time:      {self.max_time_minutes} min | Max Tool Calls: {self.max_tool_calls}")
        print("=" * 70)

        # Initialize conversation messages
        messages = [
            {"role": "system", "content": self.system_prompt},
            {"role": "user", "content": f"Problem Statement:\n{self.issue_statement}"}
        ]

        self.start_time = time.time()
        trajectory = []
        turn = 0

        while turn < self.max_turns and not self.env.submitted:
            turn += 1
            elapsed = time.time() - self.start_time
            if elapsed > (self.max_time_minutes * 60):
                print(f"\n⏰ Time limit exceeded ({self.max_time_minutes} minutes). Terminating.")
                break
            if self.tool_calls_count >= self.max_tool_calls:
                print(f"\n🛑 Tool calls limit reached ({self.max_tool_calls}). Terminating.")
                break

            print(f"\n--- Turn {turn}/{self.max_turns} (Elapsed: {int(elapsed)}s) ---")

            # Call Ollama OpenAI-compatible endpoint
            endpoint = f"{self.ollama_url}/v1/chat/completions"
            payload = {
                "model": self.model_name,
                "messages": messages,
                "tools": TOOL_DEFINITIONS,
                "temperature": self.temperature,
                "max_tokens": self.max_output_tokens,
                "stream": False
            }

            try:
                resp = requests.post(endpoint, json=payload, timeout=180)
                if resp.status_code != 200:
                    print(f"❌ Ollama API error ({resp.status_code}): {resp.text}")
                    break
                
                resp_json = resp.json()
                choice = resp_json["choices"][0]
                message = choice["message"]
            except Exception as e:
                print(f"❌ Exception connecting to Ollama: {e}")
                break

            # Print thinking / reasoning if present
            reasoning = message.get("reasoning", "")
            if reasoning:
                preview = reasoning.strip().split("\n")[0][:100]
                print(f"🧠 Thinking: {preview}...")

            content = message.get("content", "")
            if content:
                print(f"💬 Agent: {content.strip()}")

            # Append assistant response to context
            messages.append(message)
            trajectory.append({"turn": turn, "role": "assistant", "message": message})

            tool_calls = message.get("tool_calls", [])
            if not tool_calls:
                # Agent answered without calling a tool; check if it wants to submit or needs a prompt
                if self.env.submitted:
                    break
                print("⚠️  No tool calls in response. Asking agent to proceed or submit.")
                messages.append({
                    "role": "user",
                    "content": "Please proceed with investigating, making the edit, or calling submit_patch() if done."
                })
                continue

            # Process tool calls
            for tc in tool_calls:
                fn = tc["function"]
                fn_name = fn["name"]
                try:
                    fn_args = json.loads(fn.get("arguments", "{}"))
                except Exception:
                    fn_args = {}

                tool_output = self.execute_tool(fn_name, fn_args)
                print(f"   ↳ Result: {tool_output[:120].strip()}...")

                # Append tool call result message
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.get("id", f"call_{self.tool_calls_count}"),
                    "name": fn_name,
                    "content": tool_output
                })
                trajectory.append({
                    "turn": turn,
                    "role": "tool",
                    "tool_name": fn_name,
                    "output": tool_output
                })

                if self.env.submitted:
                    print("\n🎯 Agent called submit_patch()!")
                    break

        # Save trajectory & patch
        output_dir = Path("./run_output")
        output_dir.mkdir(exist_ok=True)
        
        trajectory_file = output_dir / "trajectory.json"
        with open(trajectory_file, "w", encoding="utf-8") as f:
            json.dump(trajectory, f, indent=2)

        patch = self.env.get_git_diff()
        patch_file = output_dir / "patch.diff"
        with open(patch_file, "w", encoding="utf-8") as f:
            f.write(patch)

        print("\n" + "=" * 70)
        print("🏁 RUN FINISHED")
        print(f"Submitted:       {self.env.submitted}")
        print(f"Total turns:     {turn}")
        print(f"Total tool calls:{self.tool_calls_count}")
        print(f"Trajectory:      {trajectory_file}")
        print(f"Patch output:    {patch_file}")
        print("=" * 70)

        if patch.strip():
            print("\nGenerated Git Diff Preview:")
            print("-" * 50)
            print(patch[:1000] + ("\n... [diff truncated]" if len(patch) > 1000 else ""))
            print("-" * 50)
        else:
            print("\n⚠️ No git diff generated.")

        return self.env.submitted, patch


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(description="Local SWE Agent Test Runner for Kaggle Competition")
    parser.add_argument("--repo", required=True, help="Path to local git repository to test against")
    parser.add_argument("--issue", required=True, help="Problem statement or issue description")
    parser.add_argument("--model", default="qwen3.5:4b", help="Ollama model name (default: qwen3.5:4b)")
    parser.add_argument("--ollama-url", default="http://localhost:11434", help="Ollama server URL")

    args = parser.parse_args()

    runner = LocalSWEAgentRunner(
        repo_dir=args.repo,
        issue_statement=args.issue,
        model_name=args.model,
        ollama_url=args.ollama_url
    )
    runner.run()


if __name__ == "__main__":
    main()
