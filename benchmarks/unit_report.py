# SPDX-License-Identifier: Apache-2.0
"""Run benchmark unittest discovery and preserve a per-method receipt."""

from collections import Counter
import json
import os
from pathlib import Path
import sys
import unittest


class Result(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.passed = []

    def addSuccess(self, test):
        super().addSuccess(test)
        self.passed.append(test)


def identity():
    return {"engine": os.getenv("ENGINE_REV"), "compiler": os.getenv("COMPILER_REV"),
            "run_id": os.getenv("GITHUB_RUN_ID"), "attempt": os.getenv("GITHUB_RUN_ATTEMPT")}


class NativeRunner(unittest.TextTestRunner):
    resultclass = Result

    def run(self, test):
        total = test.countTestCases()
        result = super().run(test)
        if not result.wasSuccessful():
            return result
        if not total or len(result.passed) != total or result.skipped:
            raise SystemExit("Native suite must pass every method without skips")
        module = Path(sys.argv[0]).stem
        variant = Path(sys.argv[1]).name if module == "test_vector" else None
        passed = [module + "." + case.id().removeprefix("__main__.") for case in result.passed]
        record = dict(identity(), module=module, variant=variant, passed=passed, skipped=[])
        with Path(os.environ["NATIVE_RESULTS"]).open("a") as out:
            print(json.dumps(record), file=out)
        return result


def native_main(*, argv, exit=True):
    runner = NativeRunner if os.getenv("NATIVE_RESULTS") else None
    return unittest.main(argv=argv, exit=exit, testRunner=runner)


def validate_native(units, path):
    """Match discovery skips against complete native suites, including both vector builds."""
    expected = {}
    for case in units["cases"]:
        if case["status"] == "skipped":
            expected.setdefault(case["id"].split(".")[0], set()).add(case["id"])
    pending = {(module, variant) for module in expected
               for variant in (("free", "hosted") if module == "test_vector" else (None,))}
    with Path(path).open() as stream:
        for line in stream:
            record = json.loads(line)
            if not isinstance(record, dict) or any(record[key] != units[key] for key in identity()):
                raise ValueError("native run mismatch")
            key = record["module"], record["variant"]
            if key not in pending:
                raise ValueError(f"unexpected native invocation {key}")
            passed = record["passed"]
            if (record["skipped"] != [] or not isinstance(passed, list) or
                    sorted(passed) != sorted(expected[key[0]])):
                raise ValueError(f"incomplete native results for {key}")
            pending.remove(key)
    if pending:
        raise ValueError(f"missing native invocations {sorted(pending)}")
    return sum(map(len, expected.values()))


def methods(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from methods(test)
        else:
            yield test


def run(suite, stream=None):
    # unittest releases completed tests from its suite during execution.
    planned = list(methods(suite))
    cases = {id(test): {"id": test.id(), "status": "not_run"} for test in planned}
    fixtures = []
    result = unittest.TextTestRunner(resultclass=Result, stream=stream).run(suite)

    # Count a method once. A failure or error overrides skipped subtests.
    for status, events in (
        ("passed", [(test, None) for test in result.passed]),
        ("expected_failure", result.expectedFailures),
        ("skipped", result.skipped),
        ("unexpected_success", [(test, None) for test in result.unexpectedSuccesses]),
        ("failed", result.failures),
        ("error", result.errors),
    ):
        for test, detail in events:
            parent = getattr(test, "test_case", test)
            case = cases.get(id(parent))
            if case is None:  # setUpClass, tearDownModule, etc.
                fixtures.append({"id": test.id(), "status": status, "reason": detail})
                continue
            case["status"] = status
            if detail is not None:
                case.setdefault("details", []).append({"id": test.id(), "reason": detail})

    counts = Counter(case["status"] for case in cases.values())
    counts.update(discovered=len(planned))
    unique = len({test.id() for test in planned}) == len(planned)
    ok = result.wasSuccessful() and unique and counts["passed"] > 0 and not counts["not_run"]
    return {"scope": "python-unittest-discovery", "success": ok, "unique_ids": unique,
            **identity(),
            "counts": dict(counts), "cases": list(cases.values()), "fixtures": fixtures}


def render(report):
    counts = Counter(report["counts"])
    return "\n".join([
        "## Python unittest discovery",
        "",
        f"{counts['discovered']} discovered · {counts['passed']} passed · "
        f"{counts['skipped']} skipped · {counts['failed']} failed · {counts['error']} errors · "
        f"{counts['not_run']} not run · {counts['expected_failure']} expected failures · "
        f"{counts['unexpected_success']} unexpected successes",
        "",
        "Counts cover test methods. A skipped subtest prevents a pass. Native programs run in "
        "separate steps. See `units.json` for IDs, skip reasons and fixture outcomes.",
        "" if report["success"] else "\n**Discovery incomplete or failed.**",
        "",
    ])


if __name__ == "__main__":
    receipt = run(unittest.defaultTestLoader.discover(str(Path(__file__).resolve().parent)))
    Path(sys.argv[1]).write_text(json.dumps(receipt, indent=2) + "\n")
    print(render(receipt))
    sys.exit(0 if receipt["success"] else 1)
