# SPDX-License-Identifier: Apache-2.0
"""Check that a consuming module cannot edit private query grants."""

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


CALLER = """\
import query_context.{Binding, PolicyError, issue, check_read}
fn main() -> PolicyError!void {
    let binding = Binding { tenant: 1, subject: 2, epoch: 3, snapshot: 4, width: 2 }
    let columns = [1]usize { 0 }
    mut ctx = try issue(binding, columns, columns, 0, 10)
    ACTION
    try check_read(ref ctx, binding, columns)
}
"""


def check(compiler):
    source = Path(__file__).resolve().parents[1] / "engine/column"
    with tempfile.TemporaryDirectory() as work:
        for name in ("query_context.crk", "pax.crk"):
            shutil.copyfile(source / name, Path(work) / name)
        caller = Path(work) / "caller.crk"
        for action in ("", "ctx.bound = binding", "ctx.reads[0] = 3", "ctx.writes[0] = 3",
                       "ctx.can_read = true", "ctx.first = 0", "ctx.limit = 100"):
            caller.write_text(CALLER.replace("ACTION", action))
            run = subprocess.run([compiler, "check", caller], text=True,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)
            ok = run.returncode > 0 and "error[E206]" in run.stdout if action else run.returncode == 0
            if not ok:
                raise SystemExit(f"unexpected diagnostics for {action!r}\n{run.stdout}")


if __name__ == "__main__":
    check(sys.argv[1])
