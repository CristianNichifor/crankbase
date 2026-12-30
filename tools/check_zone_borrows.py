# SPDX-License-Identifier: Apache-2.0
"""Check that the pinned compiler prevents stale or forged zone bounds."""

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

CALLER = """\
import zones.{verify_page, query}
import pax.{ScanError}
fn main() -> ScanError!void {
    mut page = [256]u64 { repeat 256 }
    let verified = try verify_page(page, 1)
    ACTION
    let result = try query(verified, 0)
    print(result.selected)
}
"""


def check(compiler):
    source = Path(__file__).resolve().parents[1] / "engine/column"
    with tempfile.TemporaryDirectory() as work:
        for name in ("zones.crk", "pax.crk"):
            shutil.copyfile(source / name, Path(work) / name)
        caller = Path(work) / "caller.crk"
        for action, error in (("", None), ("page[0] = 0", "E715"), ("verified.low = 0", "E206")):
            caller.write_text(CALLER.replace("ACTION", action))
            run = subprocess.run([compiler, "check", caller], text=True,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)
            if error is None:
                ok = run.returncode == 0
            else:
                ok = run.returncode > 0 and f"error[{error}]" in run.stdout
            if not ok:
                raise SystemExit(f"unexpected diagnostics for {action!r}\n{run.stdout}")


if __name__ == "__main__":
    check(sys.argv[1])
