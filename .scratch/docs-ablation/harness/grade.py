#!/usr/bin/env python3
"""按预注册协议给一个 worker 副本评分(探针 + 回归)并产出盲化 diff。"""
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

S = Path("/private/tmp/claude-501/s/305622206848/scratchpad/eval")
MAPPING = json.loads((S / "mapping.json").read_text())

PROBES = {
    "1": {
        "files": ["test_runtime.py", "test_agui_spike.py"],
        "dir": S / "probes/t1",
        "methods": [
            "tests.test_runtime.EventDrivenRuntimeTests.test_concurrent_approval_resolution_is_first_writer_wins",
            "tests.test_agui_spike.AGUIM2Tests.test_client_tool_round_trip_waits_for_tool_result_then_resumes",
            "tests.test_agui_spike.AGUIM2Tests.test_approval_resolution_retry_is_idempotent_and_conflict_is_409",
        ],
    },
    "2": {
        "files": ["test_cli.py"],
        "dir": S / "probes/t2",
        "methods": [
            "tests.test_cli.CliTests.test_run_once_streams_answer_to_stdout",
            "tests.test_cli.CliTests.test_interactive_resume_slash_command_resumes_current_run",
            "tests.test_cli.CliTests.test_interactive_resume_slash_command_accepts_run_id",
        ],
    },
}

STRIP = re.compile(r"^(docs/|CONTEXT\.md|AGENTS\.md|\.scratch/|\.claude/)")


def run(cmd, cwd, timeout=600):
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout + p.stderr
    except subprocess.TimeoutExpired:
        return 124, "TIMEOUT"


def blind_diff(copy: Path) -> str:
    subprocess.run(["git", "add", "-A"], cwd=copy, capture_output=True)
    _, diff = run(["git", "diff", "--cached", "init_tag" if False else "HEAD" ], copy)
    # diff vs first commit (tag-less): use rev-list to find root
    root = subprocess.run(["git", "rev-list", "--max-parents=0", "HEAD"], cwd=copy,
                          capture_output=True, text=True).stdout.strip()
    _, diff = run(["git", "diff", root], copy, timeout=120)
    out, keep = [], False
    for line in diff.splitlines():
        if line.startswith("diff --git"):
            m = re.search(r" b/(.+)$", line)
            keep = not (m and STRIP.match(m.group(1)))
        if keep:
            out.append(line)
    return "\n".join(out)


def main(w: str) -> None:
    cond = MAPPING[w]  # e.g. t1A2
    task = cond[1]
    copy = S / "copies" / w
    gdir = S / "grading" / w
    if gdir.exists():
        shutil.rmtree(gdir)
    gdir.parent.mkdir(exist_ok=True)
    shutil.copytree(copy, gdir, symlinks=True,
                    ignore=shutil.ignore_patterns(".venv", "node_modules"))
    # 回归:agent 自己的树(不覆盖探针)
    rc, out = run(["uv", "run", "--group", "dev", "python", "-m", "unittest",
                   "discover", "tests"], gdir, timeout=900)
    regression = 1 if rc == 0 and ("OK" in out.splitlines()[-1] if out else False) else 0
    # 探针:覆盖 post-commit 测试文件后跑指定方法
    spec = {k: list(v) if isinstance(v, list) else v for k, v in PROBES[task].items()}
    if cond.startswith("t1s"):
        spec = {"dir": PROBES["1"]["dir"],
                "files": PROBES["1"]["files"] + ["test_stress_probes.py"],
                "methods": PROBES["1"]["methods"] + [
                    "tests.test_stress_probes.StressProbes.test_sqlite_same_decision_retry_is_idempotent",
                    "tests.test_stress_probes.StressProbes.test_fresh_runtime_retry_same_db_is_idempotent_and_conflict_raises",
                    "tests.test_stress_probes.StressProbes.test_tool_result_same_payload_retry_single_completion",
                ]}
    for f in spec["files"]:
        shutil.copy(spec["dir"] / f, gdir / "tests" / f)
    passed = 0
    probe_detail = {}
    for m in spec["methods"]:
        rc, out = run(["timeout", "600", "uv", "run", "--group", "dev",
                       "python", "-m", "unittest", m], gdir, timeout=660)
        ok = rc == 0
        passed += ok
        probe_detail[m.rsplit(".", 1)[1]] = "pass" if ok else "fail"
    probe_frac = passed / len(spec["methods"])
    (S / "results" / f"{w}.blind.diff").write_text(blind_diff(copy))
    result = {
        "worker": w, "condition": cond,
        "probe_frac": round(probe_frac, 3), "probes": probe_detail,
        "regression": regression,
        "partial_score": round(6 * probe_frac + 2 * regression, 2),
    }
    (S / "results" / f"{w}.score.json").write_text(json.dumps(result, indent=1))
    print(json.dumps(result))


if __name__ == "__main__":
    main(sys.argv[1])
