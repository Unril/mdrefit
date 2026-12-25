set default-list
set positional-arguments

[windows]
set shell := ["pwsh", "-NoProfile", "-CommandWithArgs"]

# PowerShell includes the recipe name in $args. POSIX sh puts it in $0.
args := if os() == "windows" { "@($args | Select-Object -Skip 1); exit ($LASTEXITCODE ?? 1)" } else { '"$@"' }

# Install locked development and test dependencies.
setup:
    uv sync --locked --all-groups

_update-deps:
    uv sync --upgrade --all-groups
    npm --prefix docs update
    dprint config update

# Upgrade locked Python (uv), Starlight docs (npm + interactive Astro upgrader), and dprint plugins.
[working-directory('docs')]
update: _update-deps
    npx --yes @astrojs/upgrade

# Remove only the local .venv. Run just setup to rebuild it.
[script("uv", "run", "--no-project", "--isolated", "python", "-I")]
venv-clean:
    import shutil
    from pathlib import Path

    env = Path.cwd() / ".venv"
    if env.resolve() != env:
        raise SystemExit(f"Refusing to remove redirected path: {env}")
    if env.exists():
        shutil.rmtree(env)

# Run the local CLI, e.g. just mdrefit prepare move --help
mdrefit command="--help" *options:
    @uv run --locked mdrefit {{ args }}

# Show heading ranges, e.g. just outline README.md --context 0
outline +options:
    @uv run --locked mdrefit query -F tree {{ args }}

# Run all tests or pass pytest options and paths.
test *options:
    @uv run --locked --group test pytest -q -rfEs -n 6 --maxschedchunk 8 --tb=short {{ args }}

# Build both distributions and check the installed CLI and MCP over stdio.
smoke *options:
    @uv run --locked --group test pytest tests/test_distribution.py --installed {{ args }}

# Show statement and branch gaps for mdrefit, optionally selecting tests.
coverage *options:
    @uv run --locked --group test pytest --cov=mdrefit --cov-branch --cov-report=term-missing {{ args }}

# Time representative workflows and save samples and statistics.
benchmark *options:
    @uv run --locked --group test pytest -q --tb=short -p benchmark tests/benchmarks/workflows.py --benchmark-only --benchmark-storage=work/tmp/benchmarks --benchmark-sort=name --benchmark-columns=median,iqr --benchmark-json=work/tmp/benchmarks/timing.json {{ args }}

# Profile the same workflows and save function hotspots and full call graphs.
profile *options:
    @uv run --locked --group test pytest -q --tb=short -p benchmark tests/benchmarks/workflows.py --benchmark-only --benchmark-storage=work/tmp/benchmarks --benchmark-quiet --benchmark-cprofile=cumtime --benchmark-cprofile-loops=1 --benchmark-cprofile-top=50 --benchmark-json=work/tmp/benchmarks/profile.json --benchmark-cprofile-dump=work/tmp/benchmarks/profile {{ args }}

# Show the five hottest functions by self time and mdrefit call paths by cumulative time.
hotspots *profiles:
    @uv run --locked python tests/benchmarks/hotspots.py {{ args }}

# Compare two saved benchmark JSON reports.
benchmark-compare +reports:
    @uv run --locked --group test pytest-benchmark --storage=work/tmp/benchmarks compare --between=median {{ args }}

# Run or inspect mutations, e.g. just mutate results --all true
mutate +options:
    @uv run --locked --group test mutmut {{ args }}

# Run continuous coverage-guided HypoFuzz on Hypothesis tests (Ctrl-C to stop).
fuzz *options:
    @uv run --locked --group fuzz hypothesis fuzz {{ args }}

# Run pure-Python property tests with the hypothesis-crosshair Z3 symbolic backend.
crosshair *options:
    @uv run --locked --group fuzz pytest -q -rfEs --tb=short -m crosshair --hypothesis-profile=crosshair {{ args }}

# Format Python with Ruff and Markdown, JS/TS, and config files with dprint.
format:
    uv run --locked ruff format .
    dprint fmt

# Check Python (Ruff) and Markdown/JS/TS/config (dprint) lint and formatting.
lint:
    uv run --locked ruff check src tests scripts
    uv run --locked ruff format --check src tests scripts
    dprint check

# Check Python (basedpyright, uv check) and Starlight docs (astro check) types.
types: docs-check
    uv run --locked --group test basedpyright
    uv check --preview-features check-command --locked --group test

# Check cognitive complexity of production functions.
complexity *options:
    @uv run --locked complexipy src --failed {{ args }}

# Check production code for unused symbols with Vulture.
deadcode *options:
    @uv run --locked vulture {{ args }}

# Check production imports against declared dependencies.
deps *options:
    @uv run --locked deptry src {{ args }}

# Enforce layered architecture and quality checks with pyscn.
arch *options:
    @uv run --locked --group dev pyscn check src {{ args }}

# Audit production code and save a JSON report, e.g. just pyscn --select clones,deps
pyscn *options:
    @uv run --locked pyscn analyze --json src {{ args }}

# Run the structural audit and both production hygiene checks.
audit: pyscn deadcode deps

# Check GitHub Actions workflows and embedded shell scripts.
workflows:
    actionlint

# Generate dev-docs/cli-reference.md or pass --check to verify it without writing.
cli-docs *options:
    @uv run --locked python -I scripts/cli_docs.py {{ args }}

# Generate Starlight CLI/MCP reference docs, or pass --check to verify.
docs *options:
    @uv run --locked python -I scripts/generate_docs.py {{ args }}

# Ensure docs/node_modules exists (installs from lockfile when missing).
[script("uv", "run", "--no-project", "--isolated", "python", "-I")]
_docs-ensure:
    import shutil
    import subprocess
    from pathlib import Path

    if not (Path.cwd() / "docs" / "node_modules").is_dir():
        npm = shutil.which("npm")
        if npm is None:
            raise SystemExit("npm not found on PATH.")
        subprocess.run([npm, "--prefix", "docs", "ci"], check=True)

# Type-check Starlight docs config and content schemas with astro check.
docs-check: _docs-ensure
    npm --prefix docs run check

# Build the Starlight docs site and validate internal site links.
docs-build: _docs-ensure
    npm --prefix docs run build

# Run the local Starlight dev server.
docs-dev: _docs-ensure
    npm --prefix docs run dev

# Check workflows, CLI/Starlight docs, lint, complexity, dead code, dependencies, architecture, types, tests, and docs build.
check: workflows (cli-docs "--check") (docs "--check") lint complexity deadcode deps arch types test docs-build

# Lint Markdown files with markdownlint-cli2 (defaults to all non-ignored Markdown files).
md-check *paths:
    @{{ if os() == "windows" { '$a = @($args | Select-Object -Skip 1); if ($a.Count -eq 0) { $a = @("**/*.md") }; markdownlint-cli2 @a; exit ($LASTEXITCODE ?? 1)' } else { 'if [ "$#" -eq 0 ]; then set -- "**/*.md"; fi; markdownlint-cli2 "$@"' } }}

# Build the source distribution and wheel.
build:
    uv build --no-sources

# Clear only mutmut's generated files and cached results.
[script("uv", "run", "--no-project", "--isolated", "python", "-I")]
mutate-clean:
    import shutil
    from pathlib import Path

    cache = Path.cwd() / "work/tmp/mutants"
    if cache.resolve() != cache:
        raise SystemExit(f"Refusing to clean redirected path: {cache}")
    if cache.exists():
        shutil.rmtree(cache)

# Remove build outputs, caches, and docs/node_modules. Keep .venv and work files.
[script("uv", "run", "--no-project", "--isolated", "python", "-I")]
clean: mutate-clean
    import shutil
    from pathlib import Path

    root = Path.cwd()
    patterns = (
        "build", "dist", "wheels", "*.egg-info", "src/*.egg-info",
        ".pytest_cache", ".ruff_cache", ".mypy_cache", ".hypothesis", ".cache",
        ".coverage", ".coverage.*", "coverage.xml", "htmlcov",
        "__pycache__", "src/**/__pycache__", "tests/**/__pycache__", "scripts/**/__pycache__",
        "*.py[co]", "src/**/*.py[co]", "tests/**/*.py[co]", "scripts/**/*.py[co]",
        "docs/dist", "docs/.astro", "docs/node_modules",
    )
    for pattern in patterns:
        for path in root.glob(pattern):
            if path.resolve() != path:
                continue
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
