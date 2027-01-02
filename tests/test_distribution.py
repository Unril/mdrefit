"""Test module invocation and opt-in release artifacts in fresh environments."""

import json
import logging
import os
import shutil
import subprocess
import sys
import tarfile
from configparser import ConfigParser
from email.parser import BytesParser
from pathlib import Path, PurePosixPath
from typing import cast
from zipfile import ZipFile

import pytest

from tests.smoke.cli import run_cli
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
    prebuilt = cast(str | None, pytestconfig.getoption("--dist-dir"))
    if prebuilt is not None:
        return Path(prebuilt).resolve(strict=True)
    if not pytestconfig.getoption("--installed"):
        pytest.skip("building artifacts requires --installed or supply --dist-dir")
    assert not tmp_path_factory.getbasetemp().resolve().is_relative_to(ROOT)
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


def test_built_metadata(artifact_dir: Path) -> None:
    (wheel,) = artifact_dir.glob("*.whl")
    (sdist,) = artifact_dir.glob("*.tar.gz")
    excluded = {"docs", "dev-docs", ".github", "tests", "work"}
    version = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))["version"]
    prefix = f"mdrefit-{version}"
    package = ROOT / "src" / "mdrefit"
    expected = {
        path.relative_to(ROOT / "src").as_posix()
        for pattern in ("*.py", "*.md")
        for path in package.rglob(pattern)
    }
    expected.add("mdrefit/py.typed")
    license_bytes = (ROOT / "LICENSE").read_bytes()
    assert license_bytes
    with ZipFile(wheel) as archive:
        metadata = archive.read(f"{prefix}.dist-info/METADATA")
        names = set(archive.namelist())
        assert expected <= names
        assert excluded.isdisjoint(PurePosixPath(name).parts[0] for name in names)
        entry_points = ConfigParser()
        entry_points.read_string(
            archive.read(f"{prefix}.dist-info/entry_points.txt").decode()
        )
        assert entry_points["console_scripts"]["mdrefit"] == "mdrefit.cli:main"
        assert archive.read(f"{prefix}.dist-info/licenses/LICENSE") == license_bytes
    with tarfile.open(sdist) as source:
        paths = (PurePosixPath(name).relative_to(prefix) for name in source.getnames())
        assert excluded.isdisjoint(path.parts[0] for path in paths if path.parts)
        info = source.extractfile(f"{prefix}/PKG-INFO")
        assert info is not None
        license_member = source.getmember(f"{prefix}/LICENSE")
        assert license_member.isfile()
        license_file = source.extractfile(license_member)
        assert license_file is not None
        assert license_file.read() == license_bytes
        for path in expected:
            assert source.getmember(f"{prefix}/src/{path}").isfile()
        for raw in (metadata, info.read()):
            message = BytesParser().parsebytes(raw)
            assert message["Name"] == "mdrefit"
            assert message["Version"] == version
            assert message["License-Expression"] == "MIT"
            assert b"<!-- mcp-name: io.github.Unril/mdrefit -->" in raw


@pytest.fixture(scope="module", params=["*.whl", "*.tar.gz"], ids=["wheel", "sdist"])
def installed_executable(
    request: pytest.FixtureRequest,
    artifact_dir: Path,
    tmp_path_factory: pytest.TempPathFactory,
    subprocess_env: dict[str, str],
) -> Path:
    if not request.config.getoption("--installed"):
        pytest.skip("installing distributions requires --installed")
    assert not tmp_path_factory.getbasetemp().resolve().is_relative_to(ROOT)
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
                b"help jq",
                b"prepare",
                b"apply",
                b"undo",
                b"status",
                b"gc",
                b"mcp",
            ):
                assert command in console.stdout

    reference = run_cli(
        installed_executable, tmp_path, subprocess_env, "help", "jq", ".path"
    )
    assert b".path" in reference.stdout
    assert reference.stderr == b""


def test_installed_query_preserves_utf8_on_a_non_utf8_pipe(
    installed_executable: Path, tmp_path: Path, subprocess_env: dict[str, str]
) -> None:
    guide = tmp_path / "my guide.md"
    guide.write_bytes("\ufeff# Café\r\n\n## Child\nBody".encode())
    env = subprocess_env | {"PYTHONIOENCODING": "cp1252"}
    output = run_cli(
        installed_executable,
        tmp_path,
        env,
        "query",
        guide.name,
    )
    (line,) = output.stdout.splitlines()
    assert json.loads(line) == guide.read_bytes().decode()
    assert "Café".encode() in line
    raw = run_cli(installed_executable, tmp_path, env, "query", guide.name, "-F", "raw")
    assert raw.stdout == guide.read_bytes()
    assert not output.stderr
    assert not raw.stderr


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
        "--result",
        ".diff",
        "-F",
        "json",
    )
    payload = cast(dict[str, object], json.loads(preview.stdout.decode("utf-8")))
    edit_id = cast(str, payload["edit_id"])
    (diff,) = cast(list[str], payload["items"])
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


def test_installed_audit_exit_codes(
    installed_executable: Path, tmp_path: Path, subprocess_env: dict[str, str]
) -> None:
    path = tmp_path / "guide.md"
    original = b"[missing](missing.md)\n"
    path.write_bytes(original)

    broken = run_cli(
        installed_executable,
        tmp_path,
        subprocess_env,
        "query",
        path.name,
        "-s",
        ".audit.broken[]",
        "--fail-if-any",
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
        "query",
        "-s",
        ".audit.broken[]",
        "--fail-if-any",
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
        "query",
        "-s",
        ".audit.broken[]",
        "--fail-if-any",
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
                    "--result",
                    ".diff",
                    "-F",
                    "raw",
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
