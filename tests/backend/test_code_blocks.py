"""Code-block ownership, lazy fields and source hints through the query API."""

from pathlib import PurePosixPath
from unittest.mock import patch

import pytest

from mdrefit._json import dumps
from mdrefit.domain.frontmatter import Frontmatter
from mdrefit.domain.paths import VfsPath
from mdrefit.query import VfsQuery, query_vfs
from mdrefit.source import CodeBlock, SourceString
from mdrefit.storage.filesystem import FileSystem, Snapshot


def _read(source: str, select: str, root: str = "a.md") -> tuple[object, ...]:
    fs = FileSystem(Snapshot({PurePosixPath("a.md"): source.encode()}))
    return query_vfs(
        fs.workspace, VfsQuery(select=select), root=VfsPath.parse(root)
    ).items


def test_blocks_share_document_order_and_direct_owners() -> None:
    source = (
        "---\nx: 1\n---\n"
        "    start\n\n"
        "# A\n> ~~~Py title\n> x\n> ~~~~\n"
        "## B\n- ````\n  ```\n  ````\n"
        "# A\n`inline`\n\n```\n```\n```js\ny"
    )
    expected = [
        ["a.md", None, 4, 4, "", "start\n"],
        ["a.md/# A[1]", "py", 7, 9, "Py title", "x\n"],
        ["a.md/# A[1]/## B", None, 11, 13, "", "```\n"],
        ["a.md/# A[2]", None, 17, 18, "", ""],
        ["a.md/# A[2]", "js", 19, 20, "js", "y"],
    ]
    assert _read(
        source,
        "def rows: map([.path,.lang,.line,.end_line,.info,.code]); "
        "(.all_code_blocks | rows), ([traverse | .code_blocks[]?] | rows)",
    ) == (expected, expected)
    assert _read(
        source, '[has("all_code_blocks"), .code_blocks[].line]', "a.md/# A[1]"
    ) == ([False, 7],)


@pytest.mark.parametrize(
    ("header", "metadata"),
    [
        ("---\nname: graph\n---\n", {"name": "graph"}),
        ("---\ninvalid: [\n---\n", None),
        ("---\n- item\n---\n", None),
        ("+++\na = 1\n+++\n", None),
        ("---\nmissing: end\n", None),
    ],
)
def test_block_metadata_preserves_code(header: str, metadata: object) -> None:
    source = f"```mermaid\n{header}graph LR\n```"
    code = header + "graph LR\n"
    assert _read(source, ".code_blocks[] | [.code,.body,.frontmatter]") == (
        [code, "graph LR\n" if metadata else code, metadata],
    )


def test_block_summary_defers_metadata_and_survives_projection() -> None:
    source = "```Py\n---\nname: example\n---\nx\n```"
    with patch.object(Frontmatter, "data", side_effect=AssertionError):
        block, projection = _read(
            source, ".code_blocks[] | ., {path,lang,line,end_line}"
        )
    assert (
        block == projection == {"path": "a.md", "lang": "py", "line": 1, "end_line": 6}
    )
    assert dumps(block) == dumps(projection)
    assert isinstance(block, CodeBlock)
    assert block.code == "---\nname: example\n---\nx\n"
    assert type(projection) is dict


def test_source_hints_survive_jq_and_keep_string_comparison() -> None:
    source = "# A\n```Py\nZ\n```"
    items = _read(
        source,
        '.content, tree, (.children[0] | "- " + md_link), '
        '(.all_code_blocks[].code | ascii_downcase, (["a", ., "Z\\n"] | sort | unique))',
    )
    assert items == (source, "a.md", "└── # A", "- [A](#a)", "z\n", ["Z\n", "a"])
    assert [item.lang for item in items if isinstance(item, SourceString)] == [
        "md",
        "tree",
        "tree",
        "md",
        "py",
    ]


def test_block_fields_share_one_header_decode_and_skip_unrequested_work() -> None:
    source = "```yaml\n---\nname: first\n---\nx\n```"
    with patch.object(Frontmatter, "leading", wraps=Frontmatter.leading) as leading:
        assert _read(source, ".path, (describe | .fields.code_blocks)") == (
            "a.md",
            "code_block[]",
        )
        leading.assert_not_called()
    with patch.object(
        Frontmatter, "data", autospec=True, return_value={"name": "first"}
    ) as decode:
        assert _read(source, ".all_code_blocks[].body, .code_blocks[].frontmatter") == (
            "x\n",
            {"name": "first"},
        )
        decode.assert_called_once()


def test_tagged_and_literal_strings_sort_and_group_by_text() -> None:
    assert _read(
        "Z",
        '[.content < "a", "a" > .content, (["a",.content,"Z"] | group_by(.))]',
    ) == ([True, True, [["Z", "Z"], ["a"]]],)
