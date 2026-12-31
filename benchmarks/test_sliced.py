# SPDX-License-Identifier: Apache-2.0
"""Check sliced Column publication and retries against the regular loader."""

import argparse
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from .test_indexed_loader import indexed
    from .test_loader import contents, request
else:
    from test_indexed_loader import indexed
    from test_loader import contents, request


@unittest.skipUnless(__name__ == "__main__", "needs native sliced and regular Column loaders")
class SlicedLoader(unittest.TestCase):
    def invoke(self, program, store, frame, reply=b"1\n"):
        result = subprocess.run([program], cwd=store, input=frame, capture_output=True, timeout=30)
        self.assertEqual((result.returncode, result.stdout), (0 if reply else 1, reply), result.stderr[:240])

    def test_wide_slices_pages_and_cross_loader_retries(self):
        rows = [range(i * 1500, (i + 1) * 1500) for i in range(257)]
        for encode in (request, indexed):
            for count in (1, 31, 32, 33, 255, 256, 257):
                with self.subTest(format=encode.__name__, rows=count), TemporaryDirectory() as root:
                    frame = encode(1, rows[:count])
                    a, b = Path(root) / "sliced", Path(root) / "regular"
                    a.mkdir()
                    b.mkdir()
                    self.invoke(sliced, a, frame)
                    self.invoke(loader, b, frame)
                    self.assertEqual({p.name for p in a.iterdir()}, {p.name for p in b.iterdir()})
                    for path in a.iterdir():
                        self.assertTrue(path.read_bytes() == (b / path.name).read_bytes(), path.name)
                    for program, store in ((sliced, b), (loader, a)):
                        before = {p.name: contents(p) for p in store.iterdir()}
                        self.invoke(program, store, frame)
                        self.assertEqual({p.name: contents(p) for p in store.iterdir()}, before)

    def test_late_errors_leave_prior_generation_intact(self):
        with TemporaryDirectory() as root:
            store = Path(root)
            rows = [(i, i + 1) for i in range(257)]
            self.invoke(loader, store, indexed(1, rows))
            before = {p.name: contents(p) for p in store.iterdir()}
            next_batch = indexed(2, rows)
            conflict = indexed(1, rows[:-1] + [(0, 0)])
            for frame in (next_batch[:-1], next_batch + b"x", conflict):
                self.invoke(sliced, store, frame, b"")
                self.assertEqual({p.name: contents(p) for p in store.iterdir()}, before)
            self.invoke(sliced, store, next_batch, b"2\n")


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sliced", type=Path)
    parser.add_argument("loader", type=Path)
    args = parser.parse_args()
    sliced, loader = args.sliced.resolve(), args.loader.resolve()
    native_main(argv=[__file__])
