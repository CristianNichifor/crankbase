# SPDX-License-Identifier: Apache-2.0
"""Check directory licensing and source headers for tracked files."""
from pathlib import Path
import re
import subprocess

apache = Path("docs/LICENSE").read_bytes()
errors = []
for folder in ("clients", "drivers", "sdks", "benchmarks", "examples", "docs", "tools"):
    if (Path(folder) / "LICENSE").read_bytes() != apache:
        errors.append(f"{folder}/LICENSE differs from docs/LICENSE")
engine = Path("engine/LICENSE").read_text()
if "FSL-1.1-ALv2" not in engine or "${" in engine:
    errors.append("engine/LICENSE must contain a completed FSL notice")

for raw in subprocess.check_output(["git", "ls-files", "-z"]).split(b"\0"):
    if not raw:
        continue
    path = Path(raw.decode())
    if path.suffix.lower() not in {".crk", ".c", ".h", ".cpp", ".rs", ".go", ".py", ".sh",
                                   ".zig", ".ts", ".js", ".java", ".yml", ".yaml"}:
        continue
    expected = "FSL-1.1-ALv2" if path.parts[0] == "engine" else "Apache-2.0"
    header = "\n".join(path.read_text().splitlines()[:10])
    labels = re.findall(r"(?m)^\s*(?:#|//|/\*)\s*SPDX-License-Identifier:\s*([^\n*]+)", header)
    if [label.strip() for label in labels] != [expected]:
        errors.append(f"{path} requires SPDX-License-Identifier: {expected}")
if errors:
    raise SystemExit("\n".join(errors))
