import shutil
import subprocess
from pathlib import Path

import pytest

JS_TESTS = Path(__file__).parent / "js"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_board_status_rules_pass_their_node_tests():
    done = subprocess.run(
        ["node", "--test", *map(str, sorted(JS_TESTS.glob("*.test.mjs")))],
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stdout[-3000:] + done.stderr[-1000:]


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_a_regression_problem_leaves_done_and_a_pass_does_not():
    script = """
    const {create} = require(process.argv[1]);
    const st = create(() => ({}));
    const merged = (regression) => ({id: "SLM-1", outcome: "finished", phase: "human", finished: true,
      factory: {enabled: false}, comments: {hasPr: true, status: {merged: true, open: false}, prs: []}, regression});
    const problem = merged({kind: "problem", state: "failed", headline: "Regression check failed", reason: "r", links: []});
    const passed = merged({kind: "passed", state: "passed", links: []});
    console.log(JSON.stringify([st.agentBucket(problem), st.regressionProblem(problem), st.regressionBadge(passed).text, st.agentBucket(passed)]));
    """
    asset = JS_TESTS.parents[1] / "src/cyclecontrol/ui/assets/status.js"
    done = subprocess.run(
        ["node", "-e", script, str(asset)], check=False, capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == '["needs",true,"Regression passed","parked"]'
