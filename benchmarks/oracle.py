# SPDX-License-Identifier: Apache-2.0
"""Row-oriented correctness model for the CrankScope wide scan."""

from functools import lru_cache

VALID_ROWS = (1, 255, 256, 257, 65_537)
INVALID_INPUTS = (
    b"", b"0\n", b"01\n", b"100000001\n", b"18446744073709551616\n",
    b"scale-sim", b"scale-sim\nx", b"100007936\n",
    b"1", b"2\n3\n", b"+1\n", b"-1\n", b" 1\n", b"1\r\n", b"1\x00\n",
)

COLUMNS = 1_500
PERIOD = 1_024
SCALE_ROWS = 1_526 * 65_536


@lru_cache(maxsize=PERIOD)
def _row(index: int) -> tuple[int, int, int]:
    """Reduce one logical row without using the engine's physical layout."""
    cells = [(17 * index + 31 * col + 7) % PERIOD for col in range(COLUMNS)]
    if cells[0] >= 256:
        return 0, sum(cells), 0
    weighted = sum(weight * value for weight, value in enumerate(cells, start=1))
    return 1, sum(cells), weighted


def expected(rows: int) -> bytes:
    """Return exact hosted stdout. Empty scans are a kernel-only case."""
    if type(rows) is not int or not (1 <= rows <= 100_000_000 or rows == SCALE_ROWS):
        raise ValueError("expected a supported positive integer row count")

    # Adding 1024 to the row index leaves every cell unchanged. Reduce
    # each distinct row once, even for the manual scale trial.
    cycles, tail = divmod(rows, PERIOD)
    selected = total = weighted = 0
    for index in range(min(rows, PERIOD)):
        copies = cycles + (index < tail)
        count, checksum, contribution = _row(index)
        selected += copies * count
        total += copies * checksum
        weighted += copies * contribution

    chunks = 1 + (rows - 1) // 65_536
    pages = 1 + (rows - 1) // 256
    fields = rows, COLUMNS, chunks, pages, selected, total, weighted
    return "".join(f"{field}\n" for field in fields).encode("ascii")
