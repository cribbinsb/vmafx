#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""No CUDA host source copies to the device with a bare ``cuMemcpyHtoD``.

From pageable memory that call may return before its data is on the device,
and the extractors' non-blocking streams do not wait for it, so frame 0 could
read a table in flight (T-CUDA-INIT-UPLOAD-ORDER-2026-12-16). Tables go through
``vmaf_cuda_buffer_upload()``, which waits; ``test_cuda_runtime_unwind`` checks
that helper against a fake driver. This test reads the sources, needs no device
and catches a caller that goes back to the bare copy.
"""

from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCES = ROOT / "core" / "src"
SUFFIXES = {".c", ".cc", ".cpp", ".cu", ".cuh", ".h"}
# Comments, string literals and character literals, matched in one pass so that
# a quote in a comment or a comment mark in a string opens nothing. The
# lookbehind keeps a digit separator (1'000) from opening a character literal.
NOT_CODE = re.compile(
    r"/\*.*?\*/|//[^\n]*"
    r'|"(?:\\.|[^"\\\n])*"'
    r"|(?<![0-9A-Za-z_])(?:u8|[uUL])?'(?:\\.|[^'\\\n])+'",
    re.S,
)
# The synchronous copy and its _v2 symbol; cuMemcpyHtoDAsync is ordered on the
# stream it names and stays allowed.
BARE_COPY = re.compile(r"\bcuMemcpyHtoD(?:_v2)?\b")


def _blank(match: re.Match[str]) -> str:
    """The match's line breaks, so that later line numbers stay right."""
    return "\n" * match.group(0).count("\n")


def bare_copies(root: Path) -> list[str]:
    """``path:line`` of every bare copy in the C, C++ and CUDA files below root."""
    found: list[str] = []
    for path in sorted(root.rglob("*")):
        if path.suffix not in SUFFIXES or not path.is_file():
            continue
        code = NOT_CODE.sub(_blank, path.read_text(encoding="utf-8"))
        for match in BARE_COPY.finditer(code):
            line = code.count("\n", 0, match.start()) + 1
            found.append(f"{path.relative_to(root).as_posix()}:{line}")
    return found


class CudaInitUploadContract(unittest.TestCase):
    def _found_in(self, source: str) -> list[str]:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "planted.c").write_text(source, encoding="utf-8")
            return bare_copies(root)

    def test_no_source_uses_the_bare_copy(self) -> None:
        self.assertEqual(bare_copies(SOURCES), [])

    def test_the_scan_reaches_the_cuda_extractors(self) -> None:
        scanned = {path.name for path in SOURCES.rglob("*") if path.suffix in SUFFIXES}
        self.assertLessEqual({"common.c", "speed_cuda_pipeline.c", "integer_cambi_cuda.c"}, scanned)

    def test_a_bare_copy_is_found_at_its_line(self) -> None:
        planted = "/* two\n * lines */\nerr = f->cuMemcpyHtoD(dst, host, size);\n"
        self.assertEqual(self._found_in(planted), ["planted.c:3"])
        self.assertEqual(self._found_in("cuMemcpyHtoD_v2(dst, host, size);\n"), ["planted.c:1"])

    def test_ordered_copy_and_comments_are_allowed(self) -> None:
        allowed = "/* no cuMemcpyHtoD here */\nf->cuMemcpyHtoDAsync(dst, host, size, stream);\n"
        self.assertEqual(self._found_in(allowed), [])

    def test_a_name_in_a_literal_is_allowed(self) -> None:
        self.assertEqual(self._found_in('puts("cuMemcpyHtoD failed");\n'), [])
        self.assertEqual(self._found_in('puts("a \\"quoted\\" cuMemcpyHtoD");\n'), [])

    def test_a_literal_hides_no_copy_after_it(self) -> None:
        copy = "f->cuMemcpyHtoD(dst, host, size);\n"
        for before in (
            'puts("/* not a comment");',
            'puts("// not a comment");',
            "char q = '\"';",
            "char q = L'\"';",
            "int n = 1'000;",
            '/* a lone " quote */',
        ):
            with self.subTest(before=before):
                self.assertEqual(self._found_in(f"{before} {copy}"), ["planted.c:1"])
        self.assertEqual(self._found_in(f'puts("two \\\n lines");\n{copy}'), ["planted.c:3"])


if __name__ == "__main__":
    unittest.main()
