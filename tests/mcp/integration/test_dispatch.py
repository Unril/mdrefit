"""Verify ordered requests at the adapter/backend boundary."""

from fastmcp import Client
from inline_snapshot import snapshot
from jsonschema import validate

from mdrefit.common import EditRef
from mdrefit.domain.intents import (
    Insert,
    Move,
    Patch,
    PatchHunk,
    QuerySource,
    Remove,
    Step,
    Update,
    UpdateScope,
)
from mdrefit.domain.paths import VfsDestination, VfsPath
from mdrefit.mcp import create_server
from mdrefit.query import QueryRoot, VfsQuery
from tests.fakes import PrepareCall
from tests.mcp.helpers import call_ok
from tests.mcp.integration.dependencies import make_deps


async def test_prepare_forwards_ordered_steps_and_deferred_selectors() -> None:
    deps, calls = make_deps({"/ws/a": {}}, fallback_workspace="/ws/a")
    operations = [
        {
            "op": "move",
            "paths": ["b.md", "a.md"],
            "destination": "docs",
            "before": "last.md",
            "repair_links": False,
        },
        {
            "op": "copy",
            "paths": ["docs/a.md"],
            "destination": "index.md",
            "select": ".path",
        },
        {
            "op": "insert",
            "content": {"root": "./docs", "select": ".title"},
            "destination": "index.md",
        },
        {
            "op": "update",
            "paths": ["index.md"],
            "scope": "prose",
            "old": "old",
            "new": "new",
        },
        {
            "op": "patch",
            "path": "index.md",
            "patch": "@@\n-one\n+two\n@@\n-three\n+four\n",
        },
        {"op": "remove", "paths": ["docs/b.md"]},
    ]
    async with Client(create_server(deps)) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
        schema = tools["prepare_edit"].input_schema
        request: dict[str, object] = {
            "operations": operations,
            "select": ".changes[].diff",
        }
        validate(request, schema)
        preview = await call_ok(client, "prepare_edit", request)

    path = VfsPath.parse
    docs = VfsDestination(path("docs"), path("last.md").parts[0])
    index = path("index.md")
    dest = VfsDestination(index)
    steps = (
        Step(operation=Move(source=path("b.md"), destination=docs), repair_links=False),
        Step(operation=Move(source=path("a.md"), destination=docs), repair_links=False),
        Step(
            operation=Insert(
                content=QuerySource(root=path("docs/a.md"), select=".path"),
                destination=dest,
            )
        ),
        Step(
            operation=Insert(
                content=QuerySource(root=path("docs"), select=".title"),
                destination=dest,
            )
        ),
        Step(
            operation=Update(
                target=index, scope=UpdateScope.PROSE, old="old", new="new"
            )
        ),
        Step(
            operation=Patch(
                target=index,
                hunks=(
                    PatchHunk(old="one\n", new="two\n"),
                    PatchHunk(old="three\n", new="four\n"),
                ),
            )
        ),
        Step(operation=Remove(target=path("docs/b.md"))),
    )
    assert calls == [
        (
            "prepare",
            "/ws/a",
            PrepareCall(
                steps=steps,
                query=VfsQuery(
                    select=".changes[].diff",
                    limit=100,
                    max_page_bytes=32_768,
                ),
                max_noop_examples=5,
            ),
        )
    ]
    assert {
        key: preview[key] for key in ("edit_id", "replacements", "warnings")
    } == snapshot(
        {
            "edit_id": "abcdef01",
            "replacements": 2,
            "warnings": ["warn-1", "Applying this edit changes 1 file."],
        }
    )


async def test_edit_tools_forward_unresolved_references_and_query_options() -> None:
    deps, calls = make_deps({"/ws/a": {}}, fallback_workspace="/ws/a")
    async with Client(create_server(deps)) as client:
        preview = await call_ok(
            client,
            "query",
            {
                "root": "abc/docs/guide.md",
                "skip": 2,
                "limit": 5,
                "select": ".path",
            },
        )
        applied = await call_ok(client, "apply_edit", {"edit_id": "-1"})
        undone = await call_ok(client, "undo_edit", {"edit_id": "abcd"})
    assert calls == [
        (
            "query",
            "/ws/a",
            (
                QueryRoot(ref=EditRef("abc"), path=VfsPath.parse("docs/guide.md")),
                VfsQuery(
                    skip=2,
                    limit=5,
                    select=".path",
                    max_page_bytes=32768,
                ),
            ),
        ),
        ("apply", "/ws/a", "-1"),
        ("undo", "/ws/a", "abcd"),
    ]
    assert preview["edit_id"] == applied["edit_id"] == undone["edit_id"] == "abcdef01"
    assert preview["mode"] == "preview"
    assert preview["items"] == []
    assert undone["warnings"] == []
