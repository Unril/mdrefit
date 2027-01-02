set default-list
set positional-arguments

[windows]
set shell := ["pwsh", "-NoProfile", "-CommandWithArgs"]

# PowerShell includes the recipe name in $args. POSIX sh puts it in $0.
args := if os() == "windows" { "@($args | Select-Object -Skip 1); exit ($LASTEXITCODE ?? 1)" } else { '"$@"' }

# Put recipe defaults before -- and forward user arguments after it.
report := "uv run --no-project python -I scripts/check_all.py"

# Install all locked Python dependency groups.
[group('development')]
setup:
    uv sync --locked --all-groups

# List locked requirements for runtime or --group dev/test/fuzz. Add --why for parents and --pypi for links.
[group('development')]
list-deps *options:
    @uv run --no-project python -I scripts/deps.py {{ args }}

_update-python:
    uv sync --upgrade --all-groups

_update-dprint:
    dprint config update

# Update GitHub Actions pins and version comments in workflow files.
[group('maintenance')]
actions-update:
    uvx gha-update@0.2.0
    dprint fmt ".github/workflows/*.{yml,yaml}"

# Update GitHub Actions, Python dependencies, docs minor and patch versions, and dprint plugins.
[group('maintenance')]
update: actions-update _update-python docs-update _update-dprint

# Remove only the local .venv. Run just setup to rebuild it.
[group('maintenance')]
venv-clean:
    uv run --no-project --isolated python -I scripts/clean.py venv

# Run the local CLI, e.g. just mdrefit prepare move --help
[group('development')]
mdrefit command="--help" *options:
    @uv run --locked mdrefit {{ args }}

# Local trials of -n, --dist and --maxschedchunk found 6 workers, default load
# scheduling and chunks of 8 fastest. Retune only if the host or workload changes.

# Run pytest with six workers, or run serially with just test -n 0 tests/backend/
[group('development')]
test *options:
    @{{ report }} test uv run --locked --group test pytest -q -rfEs -n 6 --maxschedchunk 8 --tb=short -- {{ args }}

# Test the eval runners and graders offline
[group('testing')]
test-evals *options:
    @{{ report }} test-evals uv run --locked --group test pytest -q tests/evals/unit -- {{ args }}

# Run src/ tests in WSL Linux inside a staged ~/.cache directory (pass --clean to reset)
[group('testing')]
test-wsl *options:
    @{{ report }} test-wsl uv run --no-project python -I scripts/test_wsl.py -- {{ args }}

# Inspect a saved eval trace or directory offline
[group('evals')]
eval-report path:
    @uv run --locked --group test python -m tests.evals.trace {{ args }}

# Run live Codex cases (uses quota), e.g. just eval -k rename
[group('evals')]
eval *options:
    @uv run --locked --group test pytest -q --tb=short tests/evals/codex/preflight.py tests/evals/cases.py {{ args }}

# Compare three skill hints on Atlas queries (uses Codex quota)
[group('evals')]
eval-discovery *options:
    @uv run --locked --group test pytest -q --tb=short tests/evals/codex/discovery.py {{ args }}

# Compare Luna Max with no skill, SKILL.md and references (paid API calls)
[group('evals')]
eval-responses *options:
    @uv run --locked --group test python -m tests.evals.responses {{ args }}

# NVIDIA static checks without model calls
[group('nvidia')]
nvidia-tier1 *options:
    @skillevaluator tier1 src/mdrefit/skills/mdrefit --no-llm --output-dir work/evals/nvidia {{ args }}

# NVIDIA semantic deduplication (requires Tier 2 extras, may incur charges)
[group('nvidia')]
[env('OPENAI_API_KEY', env('OPENAI_API_KEY', env('OPENAI_PRO_API_KEY', '')))]
nvidia-tier2 *options:
    @skillevaluator tier2 src/mdrefit/skills/mdrefit --output-dir work/evals/nvidia {{ args }}

# NVIDIA live agent comparison (requires sandbox and provider, may incur charges)
[group('nvidia')]
[env('OPENAI_API_KEY', env('OPENAI_API_KEY', env('OPENAI_PRO_API_KEY', '')))]
nvidia-tier3 *options:
    @skillevaluator tier3 src/mdrefit/skills/mdrefit --results-dir work/evals/nvidia {{ args }}

# Build and install both distributions in temporary environments to test CLI and MCP.
[group('packaging')]
smoke *options:
    @uv run --locked --group test pytest tests/test_distribution.py --installed {{ args }}

# Show statement and branch gaps for mdrefit, optionally selecting tests.
[group('testing')]
coverage *options:
    @uv run --locked --group test pytest --cov=mdrefit --cov-branch --cov-report=term-missing {{ args }}

# Save workflow timings, e.g. just benchmark -k update
[group('performance')]
benchmark *options:
    @uv run --locked --group test pytest -q --tb=short -p benchmark tests/benchmarks/workflows.py --benchmark-only --benchmark-storage=work/tmp/benchmarks --benchmark-sort=name --benchmark-columns=median,iqr --benchmark-json=work/tmp/benchmarks/timing.json {{ args }}

# Save workflow profiles and call graphs, e.g. just profile -k rename
[group('performance')]
profile *options:
    @uv run --locked --group test pytest -q --tb=short -p benchmark tests/benchmarks/workflows.py --benchmark-only --benchmark-storage=work/tmp/benchmarks --benchmark-quiet --benchmark-cprofile=cumtime --benchmark-cprofile-loops=1 --benchmark-cprofile-top=50 --benchmark-json=work/tmp/benchmarks/profile.json --benchmark-cprofile-dump=work/tmp/benchmarks/profile {{ args }}

# Show hotspots from saved profiles. Run just profile first.
[group('performance')]
hotspots *profiles:
    @uv run --locked --group test python tests/benchmarks/hotspots.py {{ args }}

# Compare saved JSON reports by median using paths or quoted globs.
[group('performance')]
benchmark-compare +reports:
    @uv run --locked --group test pytest-benchmark --storage=work/tmp/benchmarks compare --between=median {{ args }}

# Run or inspect mutations, e.g. just mutate results --all true
[group('testing')]
mutate +options:
    @uv run --locked --group test mutmut {{ args }}

# Show mutmut worker CPU time and recent cache writes from another terminal.
[group('testing')]
mutate-status:
    @uv run --locked --group test python -I scripts/mutate_status.py

# Run continuous coverage-guided HypoFuzz on Hypothesis tests (Ctrl-C to stop).
[group('testing')]
fuzz *options:
    @uv run --locked --group fuzz hypothesis fuzz {{ args }}

# Run pure-Python property tests with the hypothesis-crosshair Z3 symbolic backend.
[group('testing')]
crosshair *options:
    @uv run --locked --group fuzz pytest -q -rfEs --tb=short -m crosshair --hypothesis-profile=crosshair {{ args }}

# Format Python with Ruff and Markdown, JS/TS, and config files with dprint.
[group('development')]
format:
    uv run --locked ruff format .
    dprint fmt

# Check Python with Ruff and formatting with dprint.
[group('quality')]
lint *options:
    @{{ report }} lint just _lint -- {{ args }}

_lint:
    @uv run --locked ruff check src tests scripts
    @uv run --locked ruff format --check src tests scripts
    @dprint check

# Check Python types with basedpyright and uv check.
[group('quality')]
types *options:
    @{{ report }} types just _types -- {{ args }}

_types:
    @uv run --locked --group test basedpyright
    @uv check --preview-features check-command --locked --group test

# Check cognitive complexity, e.g. just complexity --max-complexity-allowed 10
[group('quality')]
complexity *options:
    @{{ report }} complexity uv run --locked complexipy src --failed -- {{ args }}

# Find unused symbols, e.g. just deadcode --min-confidence 60
[group('quality')]
deadcode *options:
    @{{ report }} deadcode uv run --locked vulture -- {{ args }}

# Check production imports against declared dependencies.
[group('quality')]
deps *options:
    @{{ report }} deps uv run --locked deptry src -- {{ args }}

# Enforce architecture rules and detect code quality issues.
[group('quality')]
arch *options:
    @{{ report }} arch uv run --locked pyscn check src -- {{ args }}

# Audit production code and save a JSON report, e.g. just pyscn --select clones,deps
[group('analysis')]
pyscn *options:
    @uv run --locked pyscn analyze --json src {{ args }}

# Generate a structural report and check unused code and dependencies.
[group('analysis')]
audit: pyscn deadcode deps

# Check GitHub Actions workflows and embedded shell scripts.
[group('quality')]
workflows *options:
    @{{ report }} workflows actionlint -- {{ args }}

# Render references, reviewed examples and jq types. Pass --check to verify.
[group('documentation')]
docs *options:
    @uv run --locked python -I scripts/docs/generate.py {{ args }}

# Refresh expected streams for named Atlas workflows (default all). Review the YAML diff.
[group('documentation')]
update-examples *options:
    @uv run --locked --group test python -m tests.cli.e2e.replay {{ args }}

# Show available docs dependency upgrades, including major versions.
[group('documentation')]
[working-directory('docs')]
docs-outdated:
    npx --yes npm-check-updates

# Update docs dependencies to minor and patch releases, including 0.x, without prompting.
[group('documentation')]
[working-directory('docs')]
docs-update:
    npx --yes npm-check-updates --target minor --upgrade --install never
    npm update

# Upgrade Astro and official integrations interactively, including major releases.
[group('documentation')]
[working-directory('docs')]
docs-astro-upgrade:
    npx --yes @astrojs/upgrade

# Upgrade Astro first, then select remaining docs upgrades, including major releases.
[group('documentation')]
[working-directory('docs')]
docs-update-major: docs-astro-upgrade
    npx --yes npm-check-updates --interactive --install always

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

# Generate the favicon, Apple touch icon and social preview from the SVG sources.
[group('documentation')]
icons: _docs-ensure
    npm --prefix docs run generate:og
    pngquant --speed 1 --quality 92-98 --force --ext .png -- docs/public/og-image.png docs/public/icon.png

# Sync Astro content and check TypeScript and annotated JavaScript.
[group('documentation')]
docs-check *options: _docs-ensure
    @{{ report }} docs-check {{ quote(require("npm")) }} --prefix docs run check -- {{ args }}

# Build the site, validate links and test diagrams and Markdown exports.
[group('documentation')]
docs-build *options: _docs-ensure
    @{{ report }} docs-build {{ quote(require("npm")) }} --prefix docs run build -- {{ args }}

# Run the local Starlight dev server.
[group('documentation')]
docs-dev: _docs-ensure
    npm --prefix docs run dev

# Check code, tests and docs. Use -v or --verbose for live output.
[group('development')]
check *options:
    @{{ report }} check {{ args }}

# Run check plus Markdown and link audits. Use -v or --verbose for live output.
[group('development')]
check-all *options:
    @uv run --locked python -I scripts/check_all.py check-all {{ args }}

# The npm PowerShell shim needs splatting to preserve multiple paths.
markdownlint := if os() == "windows" { '$paths = @($args | Select-Object -Skip 1); markdownlint-cli2 @paths; exit ($LASTEXITCODE ?? 1)' } else { 'markdownlint-cli2 "$@"' }

# Lint Markdown files or quoted globs, e.g. just md-check AGENTS.md
[group('documentation')]
md-check path="**/*.md" *paths:
    @{{ report }} md-check just _md-check -- {{ args }}

_md-check path="**/*.md" *paths:
    @{{ markdownlint }}

# Build the source distribution and wheel.
[group('packaging')]
build:
    uv build --no-sources

# Delete mutmut's generated files and cached results.
[group('maintenance')]
mutate-clean:
    uv run --no-project --isolated python -I scripts/clean.py mutants

# Remove build outputs, caches and docs/node_modules. Keep .venv and work/.
[group('maintenance')]
clean:
    uv run --no-project --isolated python -I scripts/clean.py artifacts
