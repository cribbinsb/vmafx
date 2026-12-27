#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Tests for documentation link and anchor checker."""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from scripts.docs.check_doc_links import (
    EXIT_FINDINGS,
    EXIT_SUCCESS,
    EXIT_UNREADABLE,
    extract_anchors,
    iter_link_target_spans,
    main,
    mask_fenced_code_blocks,
    mask_indented_code_blocks,
    mask_inline_code_spans,
    parse_links,
)


def test_positive(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Verify valid relative files, anchors, and source-tree references."""
    docs_api = tmp_path / "docs" / "api"
    docs_api.mkdir(parents=True)
    core_include = tmp_path / "core" / "include"
    core_include.mkdir(parents=True)

    header = core_include / "libvmaf.h"
    header.write_text("// C header\n", encoding="utf-8")

    target_page = tmp_path / "docs" / "target.md"
    target_page.write_text(
        "# Target Page\n\n"
        "## Sub Section\n\n"
        "## Explicit target {#explicit-id}\n\n"
        '<a id="html-id"></a>\n',
        encoding="utf-8",
    )

    doc = docs_api / "index.md"
    doc.write_text(
        "# API Index\n\n"
        "[Good File Link](../target.md)\n"
        "[Good Anchor Link](../target.md#sub-section)\n"
        "[Explicit ID Link](../target.md#explicit-id)\n"
        "[HTML ID Link](../target.md#html-id)\n"
        "[Source File Link](../../core/include/libvmaf.h)\n"
        "[Source Dir Link](../../core/include/)\n"
        "[Self Heading Link](#api-index)\n",
        encoding="utf-8",
    )

    rc = main(["--root", str(tmp_path), str(doc)])
    assert rc == EXIT_SUCCESS
    out, _ = capsys.readouterr()
    assert "7 links checked in 1 files" in out


def test_negative(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Verify findings and exit 1 on missing files and anchors."""
    docs_api = tmp_path / "docs" / "api"
    docs_api.mkdir(parents=True)

    target_page = docs_api / "target.md"
    target_page.write_text("# Target Page\n\n## Existing Section\n", encoding="utf-8")

    doc = docs_api / "bad.md"
    doc.write_text(
        "# Bad Links\n\n"
        "[Missing File](nonexistent.md)\n"
        "[Missing Anchor](target.md#no-such-section)\n"
        "[Missing Self Anchor](#no-such-self)\n",
        encoding="utf-8",
    )

    rc = main(["--root", str(tmp_path), str(doc)])
    assert rc == EXIT_FINDINGS
    out, err = capsys.readouterr()
    output = out + err
    assert "bad.md:3: missing target nonexistent.md" in output
    assert "bad.md:4: missing anchor target.md#no-such-section" in output
    assert "bad.md:5: missing anchor #no-such-self" in output


def test_boundary(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Verify code fences, external schemes, and duplicate heading slug deduplication."""
    docs_api = tmp_path / "docs" / "api"
    docs_api.mkdir(parents=True)

    target_page = docs_api / "dup.md"
    target_page.write_text(
        "# Overview\n\n"
        "## Duplicate Title\n"
        "First occurrence.\n\n"
        "## Duplicate Title\n"
        "Second occurrence.\n",
        encoding="utf-8",
    )

    doc = docs_api / "boundary.md"
    doc.write_text(
        "# Boundary Cases\n\n"
        "Link to repeated heading slug: [Second](dup.md#duplicate-title_1)\n"
        "Ignored scheme http: [HTTP](http://example.com)\n"
        "Ignored scheme https: [HTTPS](https://example.com)\n"
        "Ignored scheme mailto: [Mail](mailto:user@example.com)\n\n"
        "```markdown\n"
        "[Dead fenced link](missing_fenced.md#bad)\n"
        "```\n\n"
        "~~~text\n"
        "[Dead tilde fenced link](missing_tilde.md#bad)\n"
        "~~~\n\n"
        "Inline code link ignored: `[Dead inline link](missing_inline.md#bad)`\n",
        encoding="utf-8",
    )

    rc = main(["--root", str(tmp_path), str(doc)])
    assert rc == EXIT_SUCCESS
    out, _ = capsys.readouterr()
    assert "4 links checked in 1 files" in out


def test_spaced_attribute_list_anchors(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Verify spaced and mixed attribute-list IDs anchor like the unspaced form."""
    docs_api = tmp_path / "docs" / "api"
    docs_api.mkdir(parents=True)

    target_page = docs_api / "target.md"
    target_page.write_text(
        "# Target Page\n\n"
        "## Unspaced heading {#plain-id}\n\n"
        "## Spaced heading { #spaced-id }\n\n"
        "## Mixed heading { .class #mixed-id }\n\n"
        "## Trailing attrs { #trailing-id .class }\n\n",
        encoding="utf-8",
    )

    doc = docs_api / "spaced.md"
    doc.write_text(
        "# Spaced Attribute Lists\n\n"
        "[Unspaced](target.md#plain-id)\n"
        "[Spaced](target.md#spaced-id)\n"
        "[Mixed](target.md#mixed-id)\n"
        "[Trailing](target.md#trailing-id)\n",
        encoding="utf-8",
    )

    rc = main(["--root", str(tmp_path), str(doc)])
    assert rc == EXIT_SUCCESS
    out, _ = capsys.readouterr()
    assert "4 links checked in 1 files" in out


def test_spaced_attribute_list_missing_anchor_reported(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify a planted missing spaced-form ID is still reported and the slug never leaks."""
    docs_api = tmp_path / "docs" / "api"
    docs_api.mkdir(parents=True)

    target_page = docs_api / "target.md"
    target_page.write_text(
        "# Target Page\n\n"
        "## Spaced heading { #spaced-id }\n\n"
        "## Mixed heading { .class #mixed-id }\n\n",
        encoding="utf-8",
    )

    doc = docs_api / "spaced.md"
    doc.write_text(
        "# Spaced Attribute Lists\n\n"
        "[Bad spaced](target.md#no-such-spaced-id)\n"
        "[Bad mixed](target.md#no-such-mixed-id)\n"
        "[Natural slug](target.md#spaced-heading)\n"
        "[Leaked slug](target.md#spaced-heading-spaced-id)\n",
        encoding="utf-8",
    )

    rc = main(["--root", str(tmp_path), str(doc)])
    assert rc == EXIT_FINDINGS
    out, _ = capsys.readouterr()
    assert "missing anchor target.md#no-such-spaced-id" in out
    assert "missing anchor target.md#no-such-mixed-id" in out
    assert any(
        line.endswith("missing anchor target.md#spaced-heading") for line in out.splitlines()
    )
    assert any(
        line.endswith("missing anchor target.md#spaced-heading-spaced-id")
        for line in out.splitlines()
    )


def test_duplicate_heading_hyphen_suffix_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify a repeated heading is not reachable as "-1", which mkdocs never emits."""
    docs_api = tmp_path / "docs" / "api"
    docs_api.mkdir(parents=True)
    (docs_api / "dup.md").write_text("## Same\n\n## Same\n", encoding="utf-8")
    doc = docs_api / "index.md"
    doc.write_text("[Second](dup.md#same-1)\n", encoding="utf-8")

    rc = main(["--root", str(tmp_path), str(doc)])
    assert rc == EXIT_FINDINGS
    out, _ = capsys.readouterr()
    assert "missing anchor dup.md#same-1" in out


def test_unreadable_input(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Verify exit 2 on nonexistent or unreadable input."""
    nonexistent = tmp_path / "does_not_exist"
    rc = main(["--root", str(tmp_path), str(nonexistent)])
    assert rc == EXIT_UNREADABLE
    _, err = capsys.readouterr()
    assert "check_doc_links:" in err


def test_parse_links_both_kinds_unchanged() -> None:
    """Verify parse_links() output is unchanged for inline links and reference definitions."""
    sample = (
        "# Sample\n\n"
        "Inline [plain](docs/a.md#sec) and [angled](<docs/b c.md>) and `[code](docs/skip.md)`.\n"
        "Wrapped [multi\n"
        'line](docs/wrapped.md "Title") and [ext](https://example.org).\n\n'
        "```markdown\n"
        "[fenced](docs/fenced.md)\n"
        "[fref]: docs/fref.md\n"
        "```\n\n"
        "[ref1]: docs/ref1.md\n"
        '[ref2]: <docs/ref two.md> "Ref title"\n'
    )
    masked = mask_inline_code_spans(mask_fenced_code_blocks(sample))
    expected = [
        (12, "docs/ref1.md"),
        (13, "docs/ref two.md"),
        (3, "docs/a.md#sec"),
        (3, "docs/b c.md"),
        (4, "docs/wrapped.md"),
        (5, "https://example.org"),
    ]
    assert parse_links(masked) == expected
    assert [sample[s:e] for s, e in iter_link_target_spans(masked)] == [t for _, t in expected]


def test_parse_links_footnote_definition_skips_prose(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify footnote definitions yield only inline links, not leading prose."""
    masked = mask_inline_code_spans(mask_fenced_code_blocks("[^n]: See [guide](docs/guide.md).\n"))
    assert parse_links(masked) == [(1, "docs/guide.md")]
    assert parse_links("[^]: x\n[a^b]: docs/a.md\n") == [(1, "x"), (2, "docs/a.md")]

    docs_api = tmp_path / "docs" / "api"
    docs_api.mkdir(parents=True)
    (docs_api / "guide.md").write_text("# Guide\n", encoding="utf-8", newline="\n")
    doc = docs_api / "page.md"
    doc.write_text("Ref[^n].\n\n[^n]: See [guide](guide.md).\n", encoding="utf-8", newline="\n")
    rc = main(["--root", str(tmp_path), str(doc)])
    out, _ = capsys.readouterr()
    assert rc == EXIT_SUCCESS
    assert "1 links checked in 1 files" in out


def test_parse_links_indented_code_unchanged() -> None:
    """Verify parse_links() still reads indented blocks so MkDocs containers stay checked."""
    sample = (
        "Prose [a](docs/a.md).\n\n"
        "    [code](docs/b.md)\n\n"
        "!!! note\n\n"
        "    [admonition](docs/c.md)\n"
    )
    masked = mask_inline_code_spans(mask_fenced_code_blocks(sample))
    assert parse_links(masked) == [(1, "docs/a.md"), (3, "docs/b.md"), (7, "docs/c.md")]


def test_mask_indented_code_blocks_preserves_length_and_newlines() -> None:
    """Verify mask_indented_code_blocks() preserves exact length and LF/CRLF positions."""
    lf_sample = (
        "    [lead](docs/lead.md)\n\n"
        "    [cont](docs/cont.md)\n\n"
        "Prose [p](docs/p.md).\n\n"
        "\t[tab](docs/tab.md)\n\n"
        "- item\n\n"
        "    [list](docs/list.md)\n\n"
        "!!! note\n\n"
        "    [adm](docs/adm.md)\n"
    )
    # HISS-02: bounded by the two line-ending variants (LF, CRLF).
    for sample in (lf_sample, lf_sample.replace("\n", "\r\n")):
        masked = mask_indented_code_blocks(sample)
        assert len(masked) == len(sample)
        assert [c for c in masked if c in "\r\n"] == [c for c in sample if c in "\r\n"]
        assert masked.splitlines(keepends=False)[0] == " " * len("    [lead](docs/lead.md)")
        assert "[lead]" not in masked and "[cont]" not in masked and "[tab]" not in masked
        assert "    [list](docs/list.md)" in masked
        assert "    [adm](docs/adm.md)" in masked


def test_parse_links_reference_title_and_prose_disambiguation() -> None:
    """Ignore [label]: prose lines while keeping titled reference definitions."""
    assert parse_links("[NOTE]: See [guide](docs/guide.md) for details.\n") == [
        (1, "docs/guide.md")
    ]
    titled = '[a]: docs/a.md "T"\n' "[b]: docs/b.md 'T'\n" "[c]: docs/c.md (T)\n"
    assert parse_links(titled) == [(1, "docs/a.md"), (2, "docs/b.md"), (3, "docs/c.md")]


def test_parse_links_linked_image_and_plain_image() -> None:
    """Extract both outer link and inner image targets from linked images."""
    assert parse_links("[![icon](docs/icon.png)](docs/page.md)\n") == [
        (1, "docs/page.md"),
        (1, "docs/icon.png"),
    ]
    assert parse_links("![alt](docs/img.png)\n") == [(1, "docs/img.png")]


def test_mask_indented_code_blocks_container_and_fence_boundaries() -> None:
    """Check 3/4 and 7/8 column thresholds, tab stops, nested fences, and LF/CRLF invariants."""
    lf_sample = (
        "   [top3](docs/top3.md)\n\n"
        "    [top4](docs/top4.md)\n\n"
        "Prose.\n\n"
        "- item\n"
        "  cont\n\n"
        "       [cont7](docs/cont7.md)\n\n"
        "        [cont8](docs/cont8.md)\n\n"
        "   \t   [tab7](docs/tab7.md)\n\n"
        "   \t    [tab8](docs/tab8.md)\n\n"
        "    ~~~md\n"
        "    [fenced](docs/fenced.md)\n"
        "    ~~~\n\n"
        "    [after_fence](docs/after.md)\n"
    )
    # HISS-02: bounded by the two line-ending variants (LF, CRLF).
    for sample in (lf_sample, lf_sample.replace("\n", "\r\n")):
        masked = mask_indented_code_blocks(sample)
        assert len(masked) == len(sample)
        assert [c for c in masked if c in "\r\n"] == [c for c in sample if c in "\r\n"]
        assert "[top3](docs/top3.md)" in masked
        assert "[top4]" not in masked
        assert "[cont7](docs/cont7.md)" in masked
        assert "[cont8]" not in masked
        assert "[tab7](docs/tab7.md)" in masked
        assert "[tab8]" not in masked
        assert "[fenced]" not in masked
        assert "~~~" not in masked
        assert "[after_fence](docs/after.md)" in masked


def test_mask_indented_code_blocks_f1_nested_containers() -> None:
    """Verify F1 container depth across nested lists, dedents, and nested admonitions."""
    lf_sample = (
        "- outer\n\n"
        "    - inner\n\n"
        "        [p_inner](docs/p_inner.md)\n\n"
        "            [code_inner](docs/code_inner.md)\n\n"
        "    back [p_outer](docs/p_outer.md)\n\n"
        "        [code_outer](docs/code_outer.md)\n\n"
        "- a\n\n"
        "    - b\n\n"
        "        - c\n\n"
        "            [p_third](docs/p_third.md)\n\n"
        "- top\n\n"
        "    !!! note\n\n"
        "        [p_adm](docs/p_adm.md)\n"
    )
    # HISS-02: bounded by the two line-ending variants (LF, CRLF).
    for sample in (lf_sample, lf_sample.replace("\n", "\r\n")):
        masked = mask_indented_code_blocks(sample)
        assert len(masked) == len(sample)
        assert [c for c in masked if c in "\r\n"] == [c for c in sample if c in "\r\n"]
        assert "[p_inner](docs/p_inner.md)" in masked
        assert "[code_inner]" not in masked
        assert "back [p_outer](docs/p_outer.md)" in masked
        assert "[code_outer]" not in masked
        assert "[p_third](docs/p_third.md)" in masked
        assert "[p_adm](docs/p_adm.md)" in masked


def test_mask_indented_code_blocks_f1_second_level_boundaries_and_tabs() -> None:
    """Verify 11/12 column boundaries and 4-column tab stops inside second-level items."""
    lf_sample = (
        "- outer\n\n"
        "    - inner\n\n"
        "           [col11](docs/col11.md)\n\n"
        "            [col12](docs/col12.md)\n\n"
        "       \t   [tab11](docs/tab11.md)\n\n"
        "       \t    [tab12](docs/tab12.md)\n"
    )
    # HISS-02: bounded by the two line-ending variants (LF, CRLF).
    for sample in (lf_sample, lf_sample.replace("\n", "\r\n")):
        masked = mask_indented_code_blocks(sample)
        assert len(masked) == len(sample)
        assert [c for c in masked if c in "\r\n"] == [c for c in sample if c in "\r\n"]
        assert "[col11](docs/col11.md)" in masked
        assert "[col12]" not in masked
        assert "[tab11](docs/tab11.md)" in masked
        assert "[tab12]" not in masked


def test_parse_links_f2_multiline_and_quoted_reference_definitions() -> None:
    """Verify F2 reference definitions with inner quotes, line wraps, and negative forms."""
    assert parse_links('[x]: docs/x.md "A \\"quoted\\" title"\n\nSee [x].\n') == [(1, "docs/x.md")]
    assert parse_links("[x]: docs/s.md 'A \\'single\\' title'\n[y]: docs/p.md (a (b) c)\n") == [
        (1, "docs/s.md"),
        (2, "docs/p.md"),
    ]
    assert parse_links('[x]: docs/x.md\n    "Title"\n\nSee [x].\n') == [(1, "docs/x.md")]
    assert parse_links("[x]:\n    docs/x.md\n\nSee [x].\n") == [(1, "docs/x.md")]
    assert parse_links("[x\ny]: docs/x.md\n\nSee [x\ny].\n") == [(1, "docs/x.md")]
    assert parse_links("Lead.\n\n[x\ny]: docs/x.md\n") == [(3, "docs/x.md")]
    assert parse_links("[x]: docs/x.md\nsome prose\n\nSee [x].\n") == [(1, "docs/x.md")]
    assert parse_links('[x]: docs/x.md "A\ntitle"\n\nSee [x].\n') == []
    assert parse_links("[x]: docs/x.md trailing prose\n\nSee [x].\n") == []
    assert parse_links("[NOTE]: See [guide](docs/guide.md) for details.\n") == [
        (1, "docs/guide.md")
    ]
    assert parse_links("[x\n   \ny]: docs/x.md\n") == []
    assert parse_links("[x]:\n\n    docs/x.md\n") == []
    assert parse_links('[x]: docs/x.md\n\n    "Title"\n') == [(1, "docs/x.md")]
    assert parse_links('[x\r\ny]:\r\n    docs/x.md\r\n    "Title"\r\n') == [(1, "docs/x.md")]


def test_parse_links_f3_escaped_brackets() -> None:
    """Verify F3 backslash-run parity before opening brackets and inside link labels."""
    assert parse_links("\\[example](docs/a.md)\n") == []
    assert parse_links("\\\\[example](docs/a.md)\n") == [(1, "docs/a.md")]
    assert parse_links("\\\\\\[example](docs/a.md)\n") == []
    assert parse_links("[example](docs/a.md)\n") == [(1, "docs/a.md")]
    assert parse_links("\\\\\\\\[example](docs/a.md)\n") == [(1, "docs/a.md")]
    assert parse_links("Prose \\[skip](docs/a.md) and \\\\[keep](docs/b.md)\n") == [
        (1, "docs/b.md")
    ]
    # Python-Markdown 3.11 renders '<p><a href="docs/i.md">outer [x</a> more](docs/o.md)</p>'.
    assert parse_links("[outer \\[x](docs/i.md) more](docs/o.md)\n") == [(1, "docs/i.md")]
    assert parse_links("\\[x]: docs/x.md\n\nSee [x].\n") == []
    assert parse_links("\\\\[x]: docs/x.md\n\nSee [x].\n") == []


# Markdown source and the IDs Python-Markdown (attr_list, toc) renders for it.
ANCHOR_CASES = {
    "boundary": ("## H { #bad!id }\n", {"bad!id"}),
    "prose": ("See { see #3504 }.\n\nSee { see #3504 }\n\n- item { #li }\n", set()),
    "lone-list": ("{ #alone }\n\n## H\n{ #after-heading }\n", {"h"}),
    "split-list": ("## Heading\n\n{\n.x #ghost}\n", {"heading"}),
    "trailing-text": ("## H { #id } trailing text\n", {"h-id-trailing-text"}),
    "glued": ("## H{#glued}\n", {"hglued"}),
    "inner-brace": ("## a {x} b { #y }\n", {"a-x-b-y"}),
    "code-span": ("## `x {#no}`\n\n`y`{ .c #code }\n", {"x-no", "code"}),
    "code-block": ("para\n\n    **b**{ #block }\n", set()),
    "code-span-inline": ("`**b**{ #span } x`\n", set()),
    "own-line-inner-brace": ("para\n{ #a } b }\n", set()),
    "indented-hash": ("para\n    ## No heading\n", set()),
    "no-id": ("## H { .class }\n", {"h"}),
    "last-id": ("## H {: #a id=b }\n", {"b"}),
    "reserved": ("## Same {#same}\n\n## Same\n\n## Same\n", {"same", "same_1", "same_2"}),
    "reserved-later": ("## Late\n\n## Z { #late }\n", {"late", "late_1"}),
    "numbered": ("## Same\n\n## Same_1\n\n## Same\n", {"same", "same_1", "same_2"}),
    "empty-slug": ("## !!!\n\n## ???\n", {"_1", "_2"}),
    "own-line": ("para\n{ #own }\n\n!!! note\n    body\n    { #adm }\n", {"own", "adm"}),
    "inline": ("**b**{ #bold } x\n\n[l](u){ #link }\n", {"bold", "link"}),
    "cell-and-term": (
        "| a |\n|---|\n| x { #cell } |\n\nTerm { #term }\n:   def\n",
        {"cell", "term"},
    ),
}


@pytest.mark.parametrize(  # type: ignore[untyped-decorator]  # pytest is untyped for the mypy gate (--no-site-packages)
    ("source", "expected"), ANCHOR_CASES.values(), ids=ANCHOR_CASES.keys()
)
def test_anchors_fixed_expectations(tmp_path: Path, source: str, expected: set[str]) -> None:
    """Verify the collected anchors without needing the renderer."""
    page = tmp_path / "page.md"
    page.write_text(source, encoding="utf-8")
    assert extract_anchors(page) == expected


@pytest.mark.parametrize(  # type: ignore[untyped-decorator]  # pytest is untyped for the mypy gate (--no-site-packages)
    ("source", "expected"), ANCHOR_CASES.values(), ids=ANCHOR_CASES.keys()
)
def test_anchors_match_renderer(source: str, expected: set[str]) -> None:
    """Verify the expectations are what Python-Markdown renders."""
    markdown = pytest.importorskip("markdown")
    extensions = ["admonition", "attr_list", "def_list", "tables", "toc"]
    html = markdown.markdown(source, extensions=extensions)
    assert set(re.findall(r'\bid="([^"]*)"', html)) == expected
