"""Test module invocation and opt-in release artifacts in fresh environments."""

import json
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import cast

import pytest

from tests.smoke.installed_mcp import exercise_installed_mcp

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="session")
def subprocess_env(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    env = os.environ.copy()
    for key in (
        "MCP_WORKSPACE_ROOT",
        "MDREFIT_STATE_DIR",
        "VIRTUAL_ENV",
        "PYTHONPATH",
        "PYTHONHOME",
    ):
        env.pop(key, None)
    env["MDREFIT_STATE_DIR"] = str(tmp_path_factory.mktemp("mdrefit-state"))
    return env


@pytest.fixture(scope="session")
def artifact_dir(
    pytestconfig: pytest.Config,
    tmp_path_factory: pytest.TempPathFactory,
    subprocess_env: dict[str, str],
) -> Path:
    if not pytestconfig.getoption("--installed"):
        pytest.skip("installed distribution checks require --installed")
    assert not tmp_path_factory.getbasetemp().resolve().is_relative_to(ROOT)
    prebuilt = cast(str | None, pytestconfig.getoption("--dist-dir"))
    if prebuilt is not None:
        return Path(prebuilt).resolve(strict=True)
    uv = shutil.which("uv")
    assert uv, "uv is required to build release artifacts"
    dist = tmp_path_factory.mktemp("distribution")
    subprocess.run(
        [uv, "build", "--no-sources", "--out-dir", str(dist)],
        cwd=ROOT,
        env=subprocess_env,
        check=True,
        timeout=120,
    )
    return dist


@pytest.fixture(scope="module", params=["*.whl", "*.tar.gz"], ids=["wheel", "sdist"])
def installed_executable(
    request: pytest.FixtureRequest,
    artifact_dir: Path,
    tmp_path_factory: pytest.TempPathFactory,
    subprocess_env: dict[str, str],
) -> Path:
    pattern = cast(str, request.param)
    artifacts = list(artifact_dir.glob(f"mdrefit-{pattern}"))
    assert len(artifacts) == 1, f"Expected one {pattern} artifact, found {artifacts}"
    uv = shutil.which("uv")
    assert uv, "uv is required to create isolated package environments"
    parent = tmp_path_factory.mktemp("installed")
    venv = parent / "venv"
    subprocess.run(
        [uv, "venv", "--python", sys.executable, str(venv)],
        cwd=parent,
        env=subprocess_env,
        check=True,
        timeout=120,
    )
    scripts = venv / ("Scripts" if os.name == "nt" else "bin")
    interpreter = scripts / ("python.exe" if os.name == "nt" else "python")
    subprocess.run(
        [uv, "pip", "install", "--python", str(interpreter), str(artifacts[0])],
        cwd=parent,
        env=subprocess_env,
        check=True,
        timeout=180,
    )
    executable = scripts / ("mdrefit.exe" if os.name == "nt" else "mdrefit")
    assert executable.is_file()
    return executable


def run_cli(
    executable: Path, cwd: Path, env: dict[str, str], *args: str, expected: int = 0
) -> subprocess.CompletedProcess[bytes]:
    result = subprocess.run(
        [str(executable), *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == expected, (args, result.stdout, result.stderr)
    return result


def test_installed_entry_points(
    installed_executable: Path, tmp_path: Path, subprocess_env: dict[str, str]
) -> None:
    python = installed_executable.with_name(
        "python.exe" if os.name == "nt" else "python"
    )
    metadata = run_cli(
        python,
        tmp_path,
        subprocess_env,
        "-c",
        "from importlib.metadata import version; print(version('mdrefit'))",
    )
    for flag in ("--version", "--help"):
        console = run_cli(installed_executable, tmp_path, subprocess_env, flag)
        module = run_cli(python, tmp_path, subprocess_env, "-m", "mdrefit", flag)
        assert console.stderr == module.stderr == b""
        assert console.stdout == module.stdout
        if flag == "--version":
            assert console.stdout.strip() == metadata.stdout.strip()
        else:
            for command in (
                b"query",
                b"check-links",
                b"prepare",
                b"apply",
                b"undo",
                b"status",
                b"gc",
                b"mcp",
            ):
                assert command in console.stdout


def test_installed_query_tree_and_utf8_pipe(
    installed_executable: Path, tmp_path: Path, subprocess_env: dict[str, str]
) -> None:
    guide = tmp_path / "my guide.md"
    guide.write_bytes("# Café\n\n## Child\nBody\n".encode())
    env = subprocess_env | {"PYTHONIOENCODING": "cp1252"}
    output = run_cli(
        installed_executable,
        tmp_path,
        env,
        "query",
        guide.name,
        "-F",
        "tree",
    )
    text = output.stdout.decode("utf-8")
    assert "my guide.md (4 lines)" in text
    assert "1:# Café  L1-4" in text
    assert "3:## Child  L3-4" in text
    assert not output.stderr


def test_installed_move_apply_undo_and_json(
    installed_executable: Path, tmp_path: Path, subprocess_env: dict[str, str]
) -> None:
    old_file = tmp_path / "old.md"
    new_file = tmp_path / "new.md"
    notes_dir = tmp_path / "notes"
    notes_dir.mkdir()
    ref_file = notes_dir / "ref.md"
    old_bytes = b"# Old\n\nBody.\n"
    ref_bytes = "[🌱](../old.md)\n".encode()
    old_file.write_bytes(old_bytes)
    ref_file.write_bytes(ref_bytes)

    preview = run_cli(
        installed_executable,
        tmp_path,
        subprocess_env,
        "-W",
        str(tmp_path),
        "prepare",
        "move",
        "old.md",
        "new.md",
        "--diff",
        "full",
        "-F",
        "json",
    )
    payload = cast(dict[str, object], json.loads(preview.stdout.decode("utf-8")))
    edit_id = cast(str, payload["edit_id"])
    diff = cast(str, payload["diff"])
    assert edit_id
    assert "+[🌱](../new.md)" in diff
    assert old_file.read_bytes() == old_bytes
    assert not new_file.exists()

    run_cli(installed_executable, tmp_path, subprocess_env, "apply", edit_id)
    assert not old_file.exists()
    assert new_file.read_bytes() == old_bytes
    assert ref_file.read_bytes() == "[🌱](../new.md)\n".encode()

    run_cli(installed_executable, tmp_path, subprocess_env, "undo", edit_id)
    assert old_file.read_bytes() == old_bytes
    assert not new_file.exists()
    assert ref_file.read_bytes() == ref_bytes

    # Exercise CLI-only prepare patch -> apply -> undo.
    patch_preview = run_cli(
        installed_executable,
        tmp_path,
        subprocess_env,
        "-W",
        str(tmp_path),
        "prepare",
        "patch",
        "old.md",
        "--patch",
        "@@\n-Body.\n+Patched.\n",
        "-F",
        "json",
    )
    patch_id = cast(str, json.loads(patch_preview.stdout.decode("utf-8"))["edit_id"])
    run_cli(installed_executable, tmp_path, subprocess_env, "apply", patch_id)
    assert old_file.read_bytes() == b"# Old\n\nPatched.\n"
    run_cli(installed_executable, tmp_path, subprocess_env, "undo", patch_id)
    assert old_file.read_bytes() == old_bytes


def test_installed_conflict_preserves_files(
    installed_executable: Path, tmp_path: Path, subprocess_env: dict[str, str]
) -> None:
    guide = tmp_path / "guide.md"
    original = b"# Guide\n\nPresent text.\n"
    guide.write_bytes(original)
    result = run_cli(
        installed_executable,
        tmp_path,
        subprocess_env,
        "prepare",
        "update",
        guide.name,
        "--scope",
        "prose",
        "--old",
        "missing",
        "--new",
        "replacement",
        expected=3,
    )
    assert not result.stdout
    assert result.stderr
    assert guide.read_bytes() == original


def test_installed_check_links_exit_codes(
    installed_executable: Path, tmp_path: Path, subprocess_env: dict[str, str]
) -> None:
    path = tmp_path / "guide.md"
    original = b"[missing](missing.md)\n"
    path.write_bytes(original)

    broken = run_cli(
        installed_executable,
        tmp_path,
        subprocess_env,
        "check-links",
        path.name,
        "-F",
        "json",
        expected=4,
    )
    links = cast(list[dict[str, object]], json.loads(broken.stdout.decode("utf-8")))
    assert len(links) == 1
    assert links[0]["source"] == "guide.md"
    assert links[0]["target"] == "missing.md"
    assert b"meta: scanned=" in broken.stderr

    (tmp_path / "missing.md").write_bytes(b"# Found\n")
    (tmp_path / "bad.md").write_bytes(b"\xff")
    incomplete = run_cli(
        installed_executable,
        tmp_path,
        subprocess_env,
        "check-links",
        "-F",
        "json",
        expected=5,
    )
    assert json.loads(incomplete.stdout.decode("utf-8")) == []
    assert b"bad.md" in incomplete.stderr

    (tmp_path / "bad.md").unlink()
    clean = run_cli(
        installed_executable,
        tmp_path,
        subprocess_env,
        "check-links",
        "-F",
        "json",
    )
    assert json.loads(clean.stdout.decode("utf-8")) == []
    assert path.read_bytes() == original


def _drain_fds_once(
    open_fds: list[int],
    master: int,
    wait: float,
    output: bytearray,
    stderr_buf: bytearray,
) -> None:
    """Read ready bytes from PTY master/stderr fds, dropping EOF descriptors."""
    import select

    readable, _, _ = select.select(open_fds, [], [], wait)
    for fd in readable:
        chunk = os.read(fd, 8192)
        if not chunk:
            open_fds.remove(fd)
        elif fd == master:
            output.extend(chunk)
        else:
            stderr_buf.extend(chunk)


def _drain_pty_process(
    proc: subprocess.Popen[bytes],
    master: int,
    deadline: float,
    output: bytearray,
    stderr_buf: bytearray,
) -> None:
    """Drain stdout PTY and stderr pipe until exit, enforcing deadline and reaping proc."""
    import time

    stderr_fd = proc.stderr.fileno() if proc.stderr is not None else None
    open_fds = [master] + ([stderr_fd] if stderr_fd is not None else [])
    try:
        while proc.poll() is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("installed interactive preview timed out")
            _drain_fds_once(open_fds, master, min(0.1, remaining), output, stderr_buf)
        while open_fds:
            prev_len = len(output) + len(stderr_buf)
            _drain_fds_once(open_fds, master, 0.05, output, stderr_buf)
            if len(output) + len(stderr_buf) == prev_len:
                break
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        if proc.stderr is not None:
            proc.stderr.close()


@pytest.mark.skipif(os.name != "posix", reason="requires a POSIX pseudo-terminal")
def test_installed_interactive_preview(
    installed_executable: Path,
    tmp_path: Path,
    subprocess_env: dict[str, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert os.name == "posix"  # Type checkers cannot narrow through pytest markers.

    import pty
    import termios

    log = logging.getLogger(__name__)
    caplog.set_level(logging.INFO, logger=__name__)
    guide = tmp_path / "guide.md"
    original = b"# Original [bold] :star:\n"
    guide.write_bytes(original)
    master, slave = pty.openpty()
    try:
        try:
            # A fresh PTY can report zero columns even with COLUMNS set.
            termios.tcsetwinsize(slave, (24, 80))
            log.info(
                "platform=%s isatty=%s terminal=%s",
                sys.platform,
                os.isatty(slave),
                os.get_terminal_size(slave),
            )
            import time

            deadline = time.monotonic() + 30.0
            proc = subprocess.Popen(
                [
                    str(installed_executable),
                    "prepare",
                    "update",
                    r"guide.md/# Original \[bold\] :star:",
                    "--scope",
                    "heading",
                    "--new",
                    "Renamed [bold] :star:",
                    "--diff",
                    "full",
                ],
                cwd=tmp_path,
                env=subprocess_env | {"TERM": "dumb", "NO_COLOR": "1", "COLUMNS": "80"},
                stdout=slave,
                stderr=subprocess.PIPE,
            )
            output = bytearray()
            stderr_buf = bytearray()
            _drain_pty_process(proc, master, deadline, output, stderr_buf)
            returncode = proc.returncode
            stderr_bytes = bytes(stderr_buf)
            log.info("exit=%d stderr=%r", returncode, stderr_bytes[:2048])
            log.info("PTY bytes=%d stdout=%r", len(output), bytes(output[:2048]))
        finally:
            os.close(slave)
    finally:
        os.close(master)
    assert returncode == 0, stderr_bytes
    assert b"Original [bold] :star:" in output
    assert b"Renamed [bold] :star:" in output
    assert guide.read_bytes() == original


async def test_installed_mcp(
    installed_executable: Path, tmp_path: Path, subprocess_env: dict[str, str]
) -> None:
    await exercise_installed_mcp(installed_executable, tmp_path, subprocess_env)
