"""Write the GitHub job summary and the passed/total outputs from a run's JSON. Standard library only.

Usage: action_report.py RESULT.json COMPARE.md   (RESULT.md sits next to RESULT.json; COMPARE.md may not exist)
Exits 1 when no task got as far as an answer from the model.
"""

import json
import os
import sys
from pathlib import Path

LIMIT = 900_000  # GitHub drops a step's summary above 1 MiB


def attempts(result):
    """Every single try at a task, whether or not repeats are nested under the task."""
    for model in result["models"]:
        for task in model["tasks"]:
            yield from task.get("attempts") or [task]


def problem(attempt):
    return attempt.get("error") or (attempt.get("trace") or {}).get("error")


def main(result_path, compare_path):
    result = json.loads(result_path.read_text(encoding="utf-8"))
    passed = sum(m["summary"]["passed"] for m in result["models"])
    total = sum(m["summary"]["tasks"] for m in result["models"])

    parts = [p.read_text(encoding="utf-8") for p in (compare_path, result_path.with_suffix(".md")) if p.is_file()]
    text = "\n\n".join(parts).encode("utf-8")
    if len(text) > LIMIT:
        text = text[:LIMIT].decode("utf-8", "ignore").encode("utf-8") + b"\n\n(Cut short. The full report is in the results folder.)"
    with open(os.environ["GITHUB_STEP_SUMMARY"], "ab") as f:
        f.write(text + b"\n")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
        f.write(f"passed={passed}\ntotal={total}\n")
    print(f"{passed} of {total} tasks passed")

    if all(problem(a) for a in attempts(result)):
        print("::error title=SidProof::No task got an answer: the MCP server or the model endpoint failed every time. "
              "See the job summary.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]), Path(sys.argv[2])))
