"""The workflows lint clean, every factory job stops when the factory is off, and agents hold no write token."""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
# R54: every factory job runs only for a mode on its allow-list, so an unset or unknown
# FACTORY_MODE runs nothing (the kill switch fails closed). QA runs in dry, shadow and auto; the jobs
# that write to GitHub (QA's verify-act and dispatch-status, the fixer, the reviewer, the merger) in
# shadow and auto only.
QA_MODE_GUARD = """contains(fromJSON('["dry", "shadow", "auto"]'), vars.FACTORY_MODE)"""
WRITE_MODE_GUARD = """contains(fromJSON('["shadow", "auto"]'), vars.FACTORY_MODE)"""
QA_WRITERS = {"verify-act", "dispatch-status"}
AGENT_ACTION = "anthropics/claude-code-action"
APP_TOKEN_ACTION = "actions/create-github-app-token"
APP_KEY = "FACTORY_APP_PRIVATE_KEY"
# I6: the App's private key and the Claude token live in separate environments (main only).
APP_ENVIRONMENT = "factory"
AGENT_ENVIRONMENT = "factory-agent"
CLAUDE_TOKEN = "CLAUDE_CODE_OAUTH_TOKEN"
ENV_SCRUB = "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"
# The Bun the pinned claude-code-action installs itself, with setup-bun, which needs unzip: the
# Playwright image has none, so the agent jobs in that image install this one from npm and pass its
# path (the first QA dry run). Re-pin it with the action.
AGENT_BUN = "bun@1.3.14"
# What bubblewrap needs in a container: SYS_ADMIN for its namespaces, and neither Docker's seccomp
# profile (no pivot_root) nor its AppArmor profile (no mount), nor its masks over /proc (the kernel
# refuses a new /proc in a user namespace while the old one is partly hidden). Less than --privileged.
SANDBOX_OPTIONS = "--ipc=host --cap-add=SYS_ADMIN --security-opt seccomp=unconfined --security-opt apparmor=unconfined --security-opt systempaths=unconfined"
SETUP_UV = "astral-sh/setup-uv"
# v10.2.0, the tag validate.yml uses, by the commit it names (D39): a moved tag cannot change what
# runs next to a write token or the App token.
SETUP_UV_PIN = "astral-sh/setup-uv@c18668ad3cf93ea998bef934396af7bb5c839dc7"
# The unprivileged account of the Playwright image that agent scripts run as (D40).
SCRIPT_USER = "pwuser"
# Commands that execute reproduction scripts an agent wrote (the reviewer's evidence also runs the
# fixer's tests and the QA agent's script).
SCRIPT_RUNNERS = ("tools.factory.check_drafts", "tools.factory.verify check", "tools.factory.review evidence")
# What every agent is denied: the network tools, git (its config may hold a token) and every
# place outside the workspace where a token can sit (process environments, home, runner temp).
AGENT_DENIES = (
    "WebFetch",
    "WebSearch",
    "Read(//proc/**)",
    "Read(//sys/**)",
    "Read(//etc/**)",
    "Read(//root/**)",
    "Read(//home/**)",
    "Read(//github/**)",
    "Read(//tmp/**)",
    "Read(~/**)",
    "Read(./.git/**)",
    "Bash(git:*)",
    # Claude Code 2.1.289 runs env-printing forms of these read-only commands unprompted.
    "Bash(ps:*)",
    "Bash(env:*)",
    "Bash(printenv:*)",
    "Bash(set:*)",
    "Bash(declare:*)",
    "Bash(export:*)",
    "Bash(compgen:*)",
)
# The agent that must run git: the fixer commits its fix. Its .git stays, so git itself cannot be
# denied; instead the checkout holds no token, the only git commands allowed are these, pushing, gh
# and curl are denied, and edits stay out of .git and the paths that set the factory's rules. The
# reviewer runs no command at all (R45): a step writes the change out for it and drops .git.
GIT_AGENTS = {("factory-fix.yml", "fix")}
GIT_RULES = (
    "Bash(git status:*)",
    "Bash(git diff:*)",
    "Bash(git add:*)",
    "Bash(git commit:*)",
    "Bash(git log:*)",
    "Bash(git show:*)",
)
GIT_AGENT_DENIES = (
    *(rule for rule in AGENT_DENIES if rule != "Bash(git:*)"),
    "Edit(./.git/**)",
    "Edit(./.github/**)",
    "Edit(./tools/factory/**)",
    "Edit(./CLAUDE.md)",
    "Edit(./data/**)",
    "Bash(git push:*)",
    "Bash(gh:*)",
    "Bash(curl:*)",
)
# The reviewer only reads (R45): the shell, Edit and Write are denied outright, besides every
# agent's denies; even a read-only git command can write a file (`git diff --output=<file>`).
REVIEWER_DENIES = ("Bash", "Edit", "Write", *AGENT_DENIES)
# The denies each agent must carry; AGENT_DENIES for any agent not named here.
AGENT_DENY_RULES = {("factory-fix.yml", "fix"): GIT_AGENT_DENIES, ("factory-review.yml", "review"): REVIEWER_DENIES}
# Artifacts that hold agent output, or output of code an agent or a pull request wrote, by
# (workflow, artifact) -> the job that uploads it: scanned for secret shapes first, kept one day.
AGENT_ARTIFACTS = {
    ("factory-qa.yml", "drafts"): "triage",
    ("factory-qa.yml", "validated"): "check",
    ("factory-fix.yml", "fix"): "fix",
    ("factory-review.yml", "evidence-decisive"): "evidence",
    ("factory-review.yml", "evidence-script"): "evidence",
    ("factory-review.yml", "evidence-proof"): "evidence",
    ("factory-review.yml", "verdict"): "review",
}
# Steps that run code an agent wrote, or write what it produced, after the agent step.
AGENT_CODE_RUNNERS = (*SCRIPT_RUNNERS, "tools.factory.fix prove", "tools.factory.fix before-after", "git bundle")
SCANNER = "uv run python -I -S tools/factory/secret_scan.py"
AGENT_SETTINGS = {"permissions": {"blockReadsOutsideWorkingDirectories": True}}
QA_CLAUDE_ARGS = (
    "--model ${{ needs.guard.outputs.qa_model }}\n"
    "--max-turns ${{ needs.guard.outputs.qa_max_turns }}\n"
    "--json-schema '${{ needs.guard.outputs.drafts_schema }}'\n"
    '--allowedTools "Read(./**),Glob,Grep,Edit(./factory-out/repros/**),'
    'Bash(uv run python -m tools.factory.probe:*),Bash(uv run python -m tools.factory.findings fingerprint:*)"\n'
    '--disallowedTools "' + ",".join(AGENT_DENIES) + '"\n'
)
REVIEWER_CLAUDE_ARGS = (
    "--model ${{ needs.route.outputs.reviewer_model }}\n"
    "--max-turns ${{ needs.route.outputs.reviewer_max_turns }}\n"
    "--json-schema '${{ needs.route.outputs.verdict_schema }}'\n"
    '--allowedTools "Read(./**),Glob,Grep"\n'
    '--disallowedTools "' + ",".join(REVIEWER_DENIES) + '"\n'
)
FIXER_CLAUDE_ARGS = (
    "--model ${{ needs.guard.outputs.fixer_model }}\n"
    "--max-turns ${{ needs.guard.outputs.fixer_max_turns }}\n"
    "--json-schema '${{ needs.guard.outputs.report_schema }}'\n"
    '--allowedTools "Read(./**),Glob,Grep,Edit(./**),Bash(uv run pytest:*),Bash(python3 -m tools.build_docs:*),'
    "Bash(python3 -m tools.package_site:*),Bash(uv run python -m tools.render_images:*),"
    'Bash(uv run python -m tools.factory.probe:*),' + ",".join(GIT_RULES) + '"\n'
    '--disallowedTools "' + ",".join(GIT_AGENT_DENIES) + '"\n'
)
PLAYWRIGHT_IMAGE = (
    "mcr.microsoft.com/playwright:v1.64.0-noble@sha256:06a9939e57531807f8d5fd76ce44b53165ffb7d7501d87ab10e285c20b1e971f"
)
TOKEN_REFERENCES = ("github.token", "secrets.", "GITHUB_TOKEN", "GH_TOKEN")
# A Bash rule that is only an interpreter prefix (`uv run python -I:*`) runs any file.
_INTERPRETER_RULE = re.compile(r"(?:uv run )?python3?(?: -[A-Za-z]+)*:\*")
# (workflow file, job id) -> the permission scopes an agent job may hold with write access. Empty:
# the reviewer's GITHUB_TOKEN write scopes live in factory-review.yml's `post` job, which runs only
# `review post` (see test_review_write_token_reaches_only_post_and_act), never next to the agent.
AGENT_WRITE_ALLOWED: dict[tuple[str, str], frozenset[str]] = {}
REVIEW_WRITE_SCOPES = {"actions": "write", "contents": "read", "issues": "write", "pull-requests": "write"}
# The hand-over job only comments (and routes again first).
HAND_OVER_SCOPES = {"actions": "read", "contents": "read", "issues": "read", "pull-requests": "write"}
# What the evidence job's timeout must leave for everything but the test sessions: setup 10, the
# browser checks 30, the script 5, the proof 40, the scans and uploads 5 (minutes).
EVIDENCE_OTHER_MINUTES = 90
NO_HOOKS = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.hooksPath", "GIT_CONFIG_VALUE_0": "/dev/null"}


def _workflow_files() -> list[Path]:
    return sorted([*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")])


def _factory_workflows() -> list[Path]:
    return sorted(WORKFLOWS.glob("factory-*.yml"))


def test_actionlint_passes() -> None:
    actionlint = shutil.which("actionlint", path=str(Path(sys.executable).parent))
    assert actionlint, "actionlint is missing from the environment (dev dependency actionlint-py)"
    files = [str(path) for path in _workflow_files()]
    result = subprocess.run(
        [actionlint, "-no-color", *files], cwd=ROOT, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_factory_jobs_run_only_for_a_mode_on_their_allow_list() -> None:
    from tools.factory.config import MODES, QA_MODES, WRITE_MODES

    assert MODES == ("off", "dry", "shadow", "auto")
    assert QA_MODE_GUARD == f"contains(fromJSON('{json.dumps(list(QA_MODES))}'), vars.FACTORY_MODE)"
    assert WRITE_MODE_GUARD == f"contains(fromJSON('{json.dumps(list(WRITE_MODES))}'), vars.FACTORY_MODE)"
    paths = _factory_workflows()
    assert {WORKFLOWS / f"factory-{n}.yml" for n in ("qa", "fix", "review", "merge")} <= set(paths)
    for path in paths:
        text = path.read_text(encoding="utf-8")
        # Never a deny-list: "anything but off" would run for an unset or misspelt mode.
        assert "!= 'off'" not in text and not re.search(r"FACTORY_MODE\s*!=", text), path.name
        jobs = load_yaml(path)["jobs"]
        assert jobs, f"{path.name} has no jobs"
        for name, job in jobs.items():
            condition = " ".join(str(job.get("if", "")).split())
            qa_reader = path.name == "factory-qa.yml" and name not in QA_WRITERS
            guard = QA_MODE_GUARD if qa_reader else WRITE_MODE_GUARD
            # The allow-list is a conjunct of the whole condition.
            assert condition.startswith((guard + " && ", "always() && " + guard + " && ")) or condition == guard, (
                f"{path.name}: job {name} does not run only for {guard}: {condition}"
            )


@pytest.mark.parametrize(
    ("mode", "dry_run", "dry"),
    [
        ("dry", "", "true"),
        ("dry", "false", "true"),
        ("shadow", "true", "true"),
        ("shadow", "false", "false"),
        ("shadow", "", "false"),
        ("auto", "", "false"),
        ("auto", "true", "true"),
        ("off", "", None),
        ("", "", None),
        ("Shadow", "", None),
    ],
)
def test_the_qa_guard_decides_the_dry_run(mode: str, dry_run: str, dry: str | None, tmp_path: Path) -> None:
    """R54: dry mode, or a dispatch with dry_run, is a dry run; any other mode stops the guard."""
    guard = load_yaml(WORKFLOWS / "factory-qa.yml")["jobs"]["guard"]
    step = next(s for s in guard["steps"] if s.get("id") == "config")
    assert step["env"]["MODE"] == "${{ vars.FACTORY_MODE }}" and step["env"]["DRY_RUN"] == "${{ inputs.dry_run }}"
    assert guard["outputs"]["dry"] == "${{ steps.config.outputs.dry }}"
    script = step["run"]
    case = script[script.index('case "$MODE" in') : script.index("esac") + len("esac")]
    output = tmp_path / "output"
    done = subprocess.run(
        ["bash", "-c", case + '\necho "dry=$dry" >> "$GITHUB_OUTPUT"'],
        env={"MODE": mode, "DRY_RUN": dry_run, "GITHUB_OUTPUT": str(output), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )
    if dry is None:
        assert done.returncode != 0 and not output.exists()
    else:
        assert done.returncode == 0 and output.read_text() == f"dry={dry}\n"


QA_NEEDS = {
    "guard": [],
    "probe": ["guard"],
    "verify": ["guard", "probe"],
    "verify-act": ["guard", "verify"],
    "triage": ["guard", "probe"],
    "check": ["guard", "probe", "triage"],
    "file": ["check", "guard", "probe", "verify"],
    "dispatch-status": ["file", "guard", "probe", "verify-act"],
}


def test_the_qa_job_graph_and_its_gating() -> None:
    """M1, M9, M11: one failure does not stop the whole intake. file runs once check succeeded,
    whatever verify did; dispatch-status after a green probe once file succeeded or was skipped,
    whatever verify-act did; triage only below the daily cap of QA agent runs."""
    from tools.factory import status

    jobs = load_yaml(WORKFLOWS / "factory-qa.yml")["jobs"]
    graph = {name: sorted([job["needs"]] if isinstance(job.get("needs"), str) else job.get("needs") or []) for name, job in jobs.items()}
    assert graph == QA_NEEDS
    conditions = {name: " ".join(str(job.get("if", "")).split()) for name, job in jobs.items()}
    assert conditions["file"] == f"{QA_MODE_GUARD} && !cancelled() && needs.check.result == 'success'"
    assert conditions["dispatch-status"] == (
        f"{WRITE_MODE_GUARD} && !cancelled() && needs.guard.outputs.dry == 'false' && "
        "needs.probe.result == 'success' && contains(fromJSON('[\"success\", \"skipped\"]'), needs.file.result)"
    )
    assert conditions["triage"] == f"{QA_MODE_GUARD} && needs.guard.outputs.agent == 'true'"
    for name, condition in conditions.items():
        if name not in ("file", "dispatch-status"):
            assert not re.search(r"cancelled\(\)|always\(\)|failure\(\)", condition), name
        assert "needs.verify.result" not in condition and "needs.verify-act.result" not in condition, name
    # The cap counts the runs of the agent job by its name.
    assert jobs["triage"]["name"] == status.TRIAGE_JOB
    guard = jobs["guard"]
    assert guard["permissions"] == {"actions": "read", "contents": "read"}
    assert guard["outputs"]["agent"] == "${{ steps.cap.outputs.agent }}"
    (cap,) = [s for s in guard["steps"] if s.get("id") == "cap"]
    assert cap["env"] == {"GITHUB_TOKEN": "${{ github.token }}"}
    assert "uv run python -m tools.factory.status qa-cap" in cap["run"]


@pytest.mark.parametrize(
    ("printed", "code", "agent"),
    [
        ("qa_agent_runs=1\nagent=true", 0, "true"),
        ("qa_agent_runs=2\nagent=false", 0, "false"),
        ("", 2, "false"),
        ("agent=maybe", 0, "false"),
    ],
)
def test_the_qa_cap_step_skips_the_agent_unless_it_is_sure(printed: str, code: int, agent: str, tmp_path: Path) -> None:
    """M11: the cap step trusts only a clean `agent=true`; a failed or odd count skips the agent."""
    jobs = load_yaml(WORKFLOWS / "factory-qa.yml")["jobs"]
    (cap,) = [s for s in jobs["guard"]["steps"] if s.get("id") == "cap"]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_uv = bin_dir / "uv"
    fake_uv.write_text(f"#!/bin/bash\nprintf '%s\\n' {shlex.quote(printed)}\nexit {code}\n")
    fake_uv.chmod(0o755)
    output, summary = tmp_path / "output", tmp_path / "summary"
    done = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", cap["run"]],
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(summary)},
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    assert output.read_text() == f"agent={agent}\n"
    assert summary.exists() == (agent == "false")


def test_a_dry_run_writes_nothing_to_github() -> None:
    """R54 and M9: the jobs that write (verify-act, dispatch-status) need the guard's dry run to be
    "false"; file mints the App token only then, and files for real only with it (fail closed)."""
    jobs = load_yaml(WORKFLOWS / "factory-qa.yml")["jobs"]
    for name in QA_WRITERS:
        assert "guard" in jobs[name]["needs"], name
        assert "needs.guard.outputs.dry == 'false'" in jobs[name]["if"], name
    app_jobs = {name for name, job in jobs.items() if any(_uses(s, APP_TOKEN_ACTION) for s in job["steps"])}
    assert app_jobs == {"file", *QA_WRITERS}
    steps = jobs["file"]["steps"]
    assert "guard" in jobs["file"]["needs"]
    (app,) = [s for s in steps if _uses(s, APP_TOKEN_ACTION)]
    assert app["if"] == f"needs.guard.outputs.dry == 'false' && {WRITE_MODE_GUARD}"
    (filing,) = [s for s in steps if "tools.factory.file_issues" in str(s.get("run", ""))]
    assert filing["env"]["DRY_RUN"] == "${{ steps.app.outcome != 'success' }}"
    assert filing["env"]["GH_TOKEN"] == "${{ steps.app.outputs.token || github.token }}"
    assert 'if [ "$DRY_RUN" != false ]; then\n  args+=(--dry-run)' in filing["run"]


def test_agents_hold_no_write_token() -> None:
    agents = 0
    for path in _workflow_files():
        workflow = load_yaml(path)
        for name, job in workflow["jobs"].items():
            uses = [str(step.get("uses", "")) for step in job.get("steps") or []]
            if not any(action.startswith(AGENT_ACTION) for action in uses):
                continue
            agents += 1
            where = f"{path.name}: job {name}"
            assert not any(action.startswith(APP_TOKEN_ACTION) for action in uses), f"{where} mints the App token"
            assert APP_KEY not in json.dumps(job), f"{where} can read the App private key"
            # I6: never the environment that holds the App's private key.
            assert job.get("environment") == AGENT_ENVIRONMENT, f"{where} uses {job.get('environment')}"
            permissions = job["permissions"] if "permissions" in job else workflow.get("permissions")
            allowed = AGENT_WRITE_ALLOWED.get((path.name, name), frozenset())
            writes = _write_scopes(permissions, where)
            assert writes <= allowed, f"{where} holds write access: {sorted(writes - allowed)}"
    assert agents, "no job runs anthropics/claude-code-action"


def test_claude_token_reaches_only_the_agent_step() -> None:
    seen = 0
    for path in _workflow_files():
        workflow = load_yaml(path)
        for where, text in _strings(workflow, ()):
            if CLAUDE_TOKEN not in text:
                continue
            seen += 1
            in_agent_with = (
                len(where) == 6
                and where[0] == "jobs"
                and where[2:5:2] == ("steps", "with")
                and _uses_agent(workflow["jobs"][where[1]]["steps"][where[3]])
            )
            assert in_agent_with, f"{path.name}: {'.'.join(map(str, where))} mentions {CLAUDE_TOKEN}"
    assert seen, f"no agent step receives {CLAUDE_TOKEN}"


def test_agent_steps_scrub_the_environment_of_their_subprocesses() -> None:
    for path, workflow, name, job, step in _agent_steps():
        env = {**(workflow.get("env") or {}), **(job.get("env") or {}), **(step.get("env") or {})}
        assert str(env.get(ENV_SCRUB)) == "1", f"{path.name}: job {name} does not set {ENV_SCRUB}=1"


def test_agent_jobs_install_and_try_the_sandbox_first() -> None:
    seen = set()
    for path, _, name, job, step in _agent_steps():
        seen.add((path.name, name))
        where = f"{path.name}: job {name}"
        before = job["steps"][: job["steps"].index(step)]
        sandbox = [s["run"] for s in before if s.get("name") == "Install the agent's sandbox"]
        assert len(sandbox) == 1, f"{where} does not install the agent's sandbox"
        assert "bubblewrap" in sandbox[0] and "\nbwrap " in sandbox[0], f"{where} does not try bubblewrap"
        assert job["container"]["options"] == SANDBOX_OPTIONS, f"{where}: bubblewrap cannot start in this container"
        # bubblewrap creates placeholders in the workspace, inside a user namespace that maps only root.
        chown = sandbox[0].find('chown -R root:root "$GITHUB_WORKSPACE"')
        assert -1 < chown < sandbox[0].find("bwrap --unshare-user"), f"{where}: the agent's commands cannot start"
        assert "--proc /proc" in sandbox[0], f"{where} does not try the sandbox's own /proc"
    assert seen == {("factory-qa.yml", "triage"), ("factory-fix.yml", "fix"), ("factory-review.yml", "review")}


def test_agent_workspaces_are_outside_the_denied_directories() -> None:
    # A deny wins over Read(./**). On the runner itself the workspace is /home/runner/work/..., so
    # Read(//home/**) refused the reviewer every file; in a container it is /__w/....
    for path, _, name, job, step in _agent_steps():
        denied = _tool_rules(step["with"]["claude_args"], ("--disallowedTools", "--disallowed-tools"))
        assert {"Read(//home/**)", "Read(~/**)"} <= set(denied), f"{path.name}: job {name}"
        assert "container" in job, f"{path.name}: the agent of job {name} cannot read its own workspace"
        assert job["env"]["HOME"] == "/root", f"{path.name}: job {name}"


def test_only_agent_jobs_loosen_their_container() -> None:
    agents = {(path.name, name) for path, _, name, _, _ in _agent_steps()}
    for path in _workflow_files():
        for name, job in load_yaml(path)["jobs"].items():
            if "container" in job and (path.name, name) not in agents:
                assert job["container"].get("options") == "--ipc=host", f"{path.name}: job {name} loosens its container"


def test_agent_steps_in_the_playwright_image_bring_their_own_bun() -> None:
    seen = set()
    for path, _, name, job, step in _agent_steps():
        seen.add((path.name, name))
        where = f"{path.name}: job {name}"
        before = job["steps"][: job["steps"].index(step)]
        bun = [s for s in before if s.get("id") == "bun"]
        assert bun and f"npm install --global {AGENT_BUN}" in bun[0]["run"], f"{where} does not install {AGENT_BUN}"
        assert step["with"].get("path_to_bun_executable") == "${{ steps.bun.outputs.path }}", (
            f"{where} leaves the action to install Bun"
        )
    assert seen == {("factory-qa.yml", "triage"), ("factory-fix.yml", "fix"), ("factory-review.yml", "review")}


def test_agents_cannot_run_the_scripts_they_write() -> None:
    for path, _, name, _, step in _agent_steps():
        where = f"{path.name}: job {name}"
        rules = _allowed_tools(str((step.get("with") or {}).get("claude_args", "")))
        assert rules, f"{where} has no --allowedTools list"
        for rule in rules:
            if rule != "Bash" and not rule.startswith("Bash("):
                continue
            command = rule[len("Bash(") : -1] if rule.startswith("Bash(") else ""
            assert command.strip(" :*"), f"{where} allows any shell command: {rule}"
            assert "factory-out/repros" not in command, f"{where} may run its own scripts: {rule}"
            assert not _INTERPRETER_RULE.fullmatch(command), f"{where} may run any Python file: {rule}"


def test_qa_agent_arguments_are_pinned() -> None:
    jobs = load_yaml(WORKFLOWS / "factory-qa.yml")["jobs"]
    (step,) = [step for step in jobs["triage"]["steps"] if _uses_agent(step)]
    assert step["with"]["claude_args"] == QA_CLAUDE_ARGS
    assert json.loads(step["with"]["settings"]) == AGENT_SETTINGS


def test_fixer_agent_arguments_are_pinned() -> None:
    steps = load_yaml(WORKFLOWS / "factory-fix.yml")["jobs"]["fix"]["steps"]
    (step,) = [step for step in steps if _uses_agent(step)]
    assert step["with"]["claude_args"] == FIXER_CLAUDE_ARGS
    assert json.loads(step["with"]["settings"]) == AGENT_SETTINGS
    assert step["with"]["allowed_bots"] == "${{ vars.FACTORY_APP_SLUG }}[bot],github-actions[bot]"
    assert step["with"]["github_token"] == "${{ secrets.GITHUB_TOKEN }}"
    assert step["with"]["prompt"] == "${{ steps.prompt.outputs.text }}"
    (prompt,) = [s for s in steps if s.get("id") == "prompt"]
    assert "cat .github/factory/prompts/fixer.md" in prompt["run"] and "factory-out/context.md" in prompt["run"]


def test_fix_workflow_triggers_jobs_and_concurrency() -> None:
    workflow = load_yaml(WORKFLOWS / "factory-fix.yml")
    assert workflow["on"]["issues"] == {"types": ["labeled"]}
    assert set(workflow["on"]["workflow_dispatch"]["inputs"]) == {"issue", "attempt"}
    assert workflow["permissions"] == {}
    group = workflow["concurrency"]["group"]
    assert "format('factory-fix-{0}', github.event.issue.number || inputs.issue)" in group
    assert workflow["concurrency"]["cancel-in-progress"] is False
    jobs = workflow["jobs"]
    assert set(jobs) == {"guard", "fix", "publish", "decline"}
    assert (jobs["fix"]["needs"], jobs["publish"]["needs"]) == ("guard", ["guard", "fix"])
    assert jobs["decline"]["needs"] == "guard"
    guard = jobs["guard"]
    assert "github.event.label.name == 'factory:ready'" in guard["if"]
    assert guard["permissions"] == {"contents": "read", "issues": "read"}
    attempt = next(s["run"] for s in guard["steps"] if s.get("id") == "attempt")
    assert "tools.factory.dispatch check-sender" in attempt and "tools.factory.fix guard" in attempt
    config = next(s["run"] for s in guard["steps"] if s.get("id") == "config")
    assert all(query in config for query in (".models.fixer", ".max_turns.fixer", "schemas/fix-report.json"))


def test_fix_job_holds_no_write_token_and_no_token_after_the_agent() -> None:
    job = load_yaml(WORKFLOWS / "factory-fix.yml")["jobs"]["fix"]
    assert job["permissions"] == {"checks": "read", "contents": "read", "issues": "read", "pull-requests": "read"}
    assert job["environment"] == AGENT_ENVIRONMENT  # for the Claude token of the agent step only
    assert job["timeout-minutes"] == 90
    assert job["container"]["image"] == PLAYWRIGHT_IMAGE
    assert job["env"] == {"HOME": "/root", "VISUAL_RENDERER": "playwright-1.64.0-noble-amd64"}
    steps = job["steps"]
    assert not any(str(s.get("uses", "")).startswith(APP_TOKEN_ACTION) for s in steps)
    agent = next(i for i, s in enumerate(steps) if _uses_agent(s))
    hooks = next(i for i, s in enumerate(steps) if "core.hooksPath /dev/null" in str(s.get("run", "")))
    assert hooks < agent
    # Before the agent only prepare reads GitHub, with the read-only token.
    for step in steps[:agent]:
        if any(reference in json.dumps(step) for reference in TOKEN_REFERENCES):
            assert "tools.factory.fix prepare" in str(step.get("run", "")), step
            assert step["env"]["GITHUB_TOKEN"] == "${{ github.token }}"
    # From the agent on, its code runs: no later step can reach a token.
    for step in steps[agent + 1 :]:
        assert not any(reference in json.dumps(step) for reference in TOKEN_REFERENCES), step
    later = " ".join(str(s.get("run", "")) for s in steps[agent + 1 :])
    for command in ("tools.factory.fix prove", "tools.factory.fix before-after", "git bundle create", SCANNER):
        assert command in later
    # The scanned text of the commits includes binary blobs; the scan's outcome reaches publish.
    assert "git log --text --patch" in later
    (scan,) = [s for s in steps if SCANNER in str(s.get("run", ""))]
    assert scan["id"] == "scan" and job["outputs"]["scan"] == "${{ steps.scan.outcome }}"


def test_decline_job_releases_a_declined_issue_with_an_issues_token_only() -> None:
    """R53c: when the guard declines (exit 3), a deterministic job holding only GITHUB_TOKEN with
    issues: write, running main's code and nothing from a pull request or an agent, releases the
    issue; it is the only job of the fixer that writes with GITHUB_TOKEN besides publish's dispatch."""
    jobs = load_yaml(WORKFLOWS / "factory-fix.yml")["jobs"]
    attempt = next(s["run"] for s in jobs["guard"]["steps"] if s.get("id") == "attempt")
    assert '"$status" -eq 3' in attempt and 'echo "decline=true" >> "$GITHUB_OUTPUT"' in attempt
    assert jobs["guard"]["outputs"]["decline"] == "${{ steps.attempt.outputs.decline }}"
    job = jobs["decline"]
    assert "needs.guard.outputs.decline == 'true'" in job["if"]
    assert job["permissions"] == {"contents": "read", "issues": "write"}
    assert "environment" not in job and "container" not in job
    steps = job["steps"]
    assert not any(_uses_agent(s) or _uses(s, APP_TOKEN_ACTION) or _uses(s, "actions/download-artifact") for s in steps)
    (checkout,) = [s for s in steps if _uses(s, "actions/checkout")]
    assert checkout["with"] == {"ref": "${{ github.sha }}", "persist-credentials": False}
    commands = _runs(steps)
    assert commands[0] == "uv sync --locked" and len(commands) == 2
    assert "uv run python -m tools.factory.fix decline" in commands[1]
    holders = [s for s in steps if any(reference in json.dumps(s) for reference in TOKEN_REFERENCES)]
    assert len(holders) == 1 and holders[0]["env"]["GITHUB_TOKEN"] == "${{ github.token }}"
    assert not any(runner in commands[1] for runner in ("pytest", *AGENT_CODE_RUNNERS))


def test_publish_job_holds_the_app_token_and_runs_no_fix_code() -> None:
    job = load_yaml(WORKFLOWS / "factory-fix.yml")["jobs"]["publish"]
    assert (job["runs-on"], job["environment"]) == ("ubuntu-24.04", "factory")
    assert "container" not in job and "!cancelled()" in job["if"]
    # GITHUB_TOKEN only dispatches the next attempt.
    assert job["permissions"] == {"actions": "write", "contents": "read"}
    steps = job["steps"]
    assert not any(_uses_agent(s) for s in steps)
    (checkout,) = [s for s in steps if str(s.get("uses", "")).startswith("actions/checkout")]
    assert checkout["with"] == {"ref": "${{ github.sha }}", "fetch-depth": 0, "persist-credentials": False}
    (download,) = [s for s in steps if str(s.get("uses", "")).startswith("actions/download-artifact")]
    assert download["with"] == {
        "artifact-ids": "${{ needs.fix.outputs.artifact }}", "path": "factory-in/fix", "merge-multiple": True
    }
    (app,) = [s for s in steps if str(s.get("uses", "")).startswith(APP_TOKEN_ACTION)]
    scopes = {k: v for k, v in app["with"].items() if k.startswith("permission-")}
    assert scopes == {"permission-contents": "write", "permission-issues": "write", "permission-pull-requests": "write"}
    commands = [str(s["run"]) for s in steps if s.get("run")]
    assert commands == ["uv sync --locked", commands[-1]]
    assert commands[-1].startswith("uv run python -m tools.factory.fix publish") and "--in factory-in/fix" in commands[-1]
    assert not any(runner in commands[-1] for runner in ("pytest", *AGENT_CODE_RUNNERS))
    env = steps[-1]["env"]
    assert (env["GH_TOKEN"], env["DISPATCH_TOKEN"]) == ("${{ steps.app.outputs.token }}", "${{ github.token }}")
    assert env["SCAN_RESULT"] == "${{ needs.fix.outputs.scan }}" and '--scan-result "$SCAN_RESULT"' in commands[-1]


def _review_jobs() -> dict[str, Any]:
    return load_yaml(WORKFLOWS / "factory-review.yml")["jobs"]


def _runs(steps: list[dict[str, Any]]) -> list[str]:
    return [str(step["run"]) for step in steps if step.get("run")]


def _uses(step: dict[str, Any], action: str) -> bool:
    return str(step.get("uses", "")).startswith(action)


def test_review_workflow_triggers_jobs_and_concurrency() -> None:
    workflow = load_yaml(WORKFLOWS / "factory-review.yml")
    assert workflow["on"]["workflow_run"] == {"workflows": ["Check"], "types": ["completed"]}
    assert set(workflow["on"]["workflow_dispatch"]["inputs"]) == {"pr"}
    assert workflow["permissions"] == {}
    group = workflow["concurrency"]["group"]
    assert "format('factory-review-{0}', github.event.workflow_run.pull_requests[0].number || inputs.pr)" in group
    # Runs that route to nothing never share the pull request's group (one pending run per group).
    assert "github.event.workflow_run.event == 'pull_request'" in group and "github.event.workflow_run.conclusion" in group
    assert "format('factory-review-ignored-{0}', github.run_id)" in group
    assert workflow["concurrency"]["cancel-in-progress"] is False
    jobs = workflow["jobs"]
    assert set(jobs) == {"route", "act", "evidence", "review", "post", "hand-over"}
    assert (jobs["act"]["needs"], jobs["evidence"]["needs"]) == ("route", "route")
    assert (jobs["review"]["needs"], jobs["post"]["needs"]) == (["route", "evidence"], ["route", "evidence", "review"])
    assert jobs["hand-over"]["needs"] == ["route", "evidence", "review", "post"]
    assert "github.event.workflow_run.event == 'pull_request'" in jobs["route"]["if"]
    assert "needs.route.outputs.action == 'fix'" in jobs["act"]["if"]
    assert "needs.route.outputs.action == 'needs-human'" in jobs["act"]["if"]
    for name in ("evidence", "review", "post", "hand-over"):
        assert "needs.route.outputs.action == 'review'" in jobs[name]["if"], name
    # The hand-over is the one job with always(): it runs only when the evidence, the review or post
    # failed or was cancelled (a timeout), and only for a review that started.
    failed = "contains(fromJSON('[\"failure\",\"cancelled\"]'), needs.{}.result)"
    expected = (
        f"always() && {WRITE_MODE_GUARD} && needs.route.outputs.action == 'review' && ("
        + " || ".join(failed.format(name) for name in ("evidence", "review", "post"))
        + ")"
    )
    assert " ".join(jobs["hand-over"]["if"].split()).replace("( ", "(") == expected
    for name, job in jobs.items():
        if name != "hand-over":
            assert not re.search(r"failure\(\)|cancelled\(\)|always\(\)", str(job.get("if"))), name
    route = jobs["route"]
    assert route["permissions"] == {"actions": "read", "contents": "read", "issues": "read", "pull-requests": "read"}
    assert "environment" not in route and "container" not in route
    config = next(s["run"] for s in route["steps"] if s.get("id") == "config")
    assert all(query in config for query in (".models.reviewer", ".max_turns.reviewer", "schemas/verdict.json"))
    command = next(s for s in route["steps"] if s.get("id") == "route")
    assert command["run"].startswith("uv run python -m tools.factory.review route --event \"$GITHUB_EVENT_PATH\"")
    assert command["env"]["GITHUB_TOKEN"] == "${{ github.token }}"
    (upload,) = [s for s in route["steps"] if _uses(s, "actions/upload-artifact")]
    assert upload["id"] == "upload" and upload["with"]["retention-days"] == 1
    assert route["outputs"]["artifact"] == "${{ steps.upload.outputs.artifact-id }}"


def test_evidence_job_runs_pull_request_code_without_any_token() -> None:
    job = _review_jobs()["evidence"]
    assert job["permissions"] == {"contents": "read"}
    assert "environment" not in job
    assert job["container"]["image"] == PLAYWRIGHT_IMAGE
    assert job["env"] == {"HOME": "/root", "VISUAL_RENDERER": "playwright-1.64.0-noble-amd64"}
    text = json.dumps(job)
    for reference in TOKEN_REFERENCES:
        assert reference not in text, f"the evidence job mentions {reference}"
    steps = job["steps"]
    checkouts = [s for s in steps if _uses(s, "actions/checkout")]
    assert checkouts and all(s["with"]["persist-credentials"] is False and s["with"]["fetch-depth"] == 0 for s in checkouts)
    runs = [str(s.get("run", "")) for s in steps]
    hooks = next(i for i, r in enumerate(runs) if "core.hooksPath /dev/null" in r)
    fetch = next(i for i, r in enumerate(runs) if "git fetch --no-tags origin" in r)

    def phase(name: str) -> int:
        (index,) = [i for i, r in enumerate(runs) if "tools.factory.review evidence" in r and f"--phase {name}" in r]
        return index

    def upload(name: str) -> int:
        (index,) = [i for i, s in enumerate(steps) if _uses(s, "actions/upload-artifact") and s["with"]["name"] == name]
        return index

    # The decisive evidence leaves the job before the QA agent's script runs (R45), the script's
    # result before the pull request's own tests run, and nothing else runs the script.
    assert hooks < fetch < phase("decisive") < upload("evidence-decisive") < phase("script")
    assert phase("script") < upload("evidence-script") < phase("proof") < upload("evidence-proof")
    assert [r for r in runs if "tools.factory.review evidence" in r] == [runs[phase(p)] for p in ("decisive", "script", "proof")]
    assert "refs/pull/$PR/head" in runs[fetch] and '"$HEAD_SHA"' in runs[fetch]
    assert job["outputs"] == {
        "decisive": "${{ steps.decisive.outputs.artifact-id }}",
        "script": "${{ steps.script.outputs.artifact-id }}",
        "proof": "${{ steps.proof.outputs.artifact-id }}",
    }
    (download,) = [s for s in steps if _uses(s, "actions/download-artifact")]
    assert download["with"] == {
        "artifact-ids": "${{ needs.route.outputs.artifact }}", "path": "factory-in/route", "merge-multiple": True
    }


def test_evidence_job_timeout_fits_the_test_sessions_and_the_rerun() -> None:
    from tools.factory import review_evidence

    minutes = _review_jobs()["evidence"]["timeout-minutes"]
    sessions = review_evidence.SESSIONS_PER_REVIEW * review_evidence.SESSION_TIMEOUT_SECONDS / 60
    # Four sessions (the base and the head site, e2e and visual) and the rerun.
    assert review_evidence.SESSIONS_PER_REVIEW == 2 * len(review_evidence.SUITES) + 1
    assert sessions + EVIDENCE_OTHER_MINUTES <= minutes, (sessions, minutes)


def test_review_workflow_runs_git_without_hooks_in_every_job() -> None:
    workflow = load_yaml(WORKFLOWS / "factory-review.yml")
    for name, job in workflow["jobs"].items():
        env = {**(workflow.get("env") or {}), **(job.get("env") or {})}
        assert {key: env.get(key) for key in NO_HOOKS} == NO_HOOKS, name
        for step in job["steps"]:
            assert not set(step.get("env") or {}) & {"GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0"}, name


def test_reviewer_agent_arguments_are_pinned() -> None:
    steps = _review_jobs()["review"]["steps"]
    (step,) = [step for step in steps if _uses_agent(step)]
    assert step["with"]["claude_args"] == REVIEWER_CLAUDE_ARGS
    assert json.loads(step["with"]["settings"]) == AGENT_SETTINGS
    assert step["with"]["allowed_bots"] == "${{ vars.FACTORY_APP_SLUG }}[bot],github-actions[bot]"
    assert step["with"]["github_token"] == "${{ secrets.GITHUB_TOKEN }}"
    assert step["with"]["prompt"] == "${{ steps.prompt.outputs.text }}"
    assert str(step["env"][ENV_SCRUB]) == "1"
    # R45: the reviewer reads and runs nothing, not even git.
    allowed = _allowed_tools(step["with"]["claude_args"])
    assert allowed == ["Read(./**)", "Glob", "Grep"]
    denied = _tool_rules(step["with"]["claude_args"], ("--disallowedTools", "--disallowed-tools"))
    assert {"Bash", "Edit", "Write", "WebFetch", "WebSearch"} <= set(denied)
    (prompt,) = [s for s in steps if s.get("id") == "prompt"]
    for needed in ("cat .github/factory/prompts/reviewer.md", "factory-in/route/context.md", "factory-in/decisive",
                   "factory-in/script/script.json", "factory-in/proof", "factory-in/visual-results",
                   "factory-in/review/diff.patch", "factory-in/review/log.txt", "factory-in/review/changed.json",
                   "factory-in/review/files/<path>", "factory-in/review/base/<path>"):
        assert needed in prompt["run"], needed
    assert "git diff" not in prompt["run"] and "git show" not in prompt["run"]
    assert "main moved on" not in prompt["run"] and "unless" not in prompt["run"].split("## This run")[1]


def test_review_job_reads_the_pull_request_and_runs_none_of_it() -> None:
    job = _review_jobs()["review"]
    assert job["permissions"] == {"actions": "read", "contents": "read", "issues": "read", "pull-requests": "read"}
    assert job["environment"] == AGENT_ENVIRONMENT
    steps = job["steps"]
    runs = " ".join(_runs(steps))
    for forbidden in ("pytest", "tools.factory.review evidence", "tools.factory.review post", "build_docs", "package_site"):
        assert forbidden not in runs, forbidden
    assert "git fetch --no-tags origin" in runs and "refs/pull/$PR/head" in runs
    checkouts = [s for s in steps if _uses(s, "actions/checkout")]
    assert checkouts and all(s["with"]["persist-credentials"] is False for s in checkouts)
    downloads = [s for s in steps if _uses(s, "actions/download-artifact")]
    this_run = [s for s in downloads if "run-id" not in s["with"]]
    assert {s["with"]["path"] for s in this_run} == {
        "factory-in/route", "factory-in/decisive", "factory-in/script", "factory-in/proof"
    }
    assert all("artifact-ids" in s["with"] and "name" not in s["with"] for s in this_run)
    (check,) = [s for s in downloads if "run-id" in s["with"]]
    assert check["with"]["name"] == "visual-results" and check["with"]["run-id"] == "${{ needs.route.outputs.check_run }}"
    assert check["with"]["path"] == "factory-in/visual-results" and check.get("continue-on-error") is True
    assert job["outputs"] == {"verdict": "${{ steps.upload.outputs.artifact-id }}"}
    agent = next(i for i, s in enumerate(steps) if _uses_agent(s))
    # R45: main's code writes the change out after the head is fetched and the route is in; then
    # .git goes, and only then the agent starts. No other step before the agent runs git.
    commands = [str(s.get("run", "")) for s in steps]
    fetch = next(i for i, r in enumerate(commands) if "git fetch --no-tags origin" in r)
    route = next(i for i, s in enumerate(steps) if _uses(s, "actions/download-artifact") and s["with"]["path"] == "factory-in/route")
    (prepare,) = [i for i, r in enumerate(commands) if "tools.factory.review prepare" in r]
    (dropped,) = [i for i, r in enumerate(commands) if r.strip() == "rm -rf .git"]
    assert max(fetch, route) < prepare < dropped < agent
    assert commands[prepare] == (
        "uv run python -m tools.factory.review prepare --route factory-in/route/route.json"
        " --out factory-in/review --visual factory-in/visual-results"
    )
    # R47: Check's artifact is pruned of harness-loaded names by prepare, so it is downloaded before.
    assert steps.index(check) < prepare
    assert not [r for r in commands[:agent] if re.search(r"\bgit\b", r) and r not in (commands[fetch], commands[dropped])]
    # Before the agent only the downloads touch a token (the read-only one, for Check's artifact).
    for step in steps[:agent]:
        if any(reference in json.dumps(step) for reference in TOKEN_REFERENCES):
            assert step is check, step
    for step in steps[agent + 1 :]:
        assert not any(reference in json.dumps(step) for reference in TOKEN_REFERENCES), step


def test_review_write_token_reaches_only_post_act_and_hand_over() -> None:
    jobs = _review_jobs()
    writers = {name for name, job in jobs.items() if _write_scopes(job.get("permissions"), name)}
    assert writers == {"act", "post", "hand-over"}
    for name in writers:
        job = jobs[name]
        assert job["permissions"] == (HAND_OVER_SCOPES if name == "hand-over" else REVIEW_WRITE_SCOPES), name
        assert "environment" not in job and "container" not in job, name
        steps = job["steps"]
        assert not any(_uses_agent(s) or _uses(s, APP_TOKEN_ACTION) for s in steps), name
        holders = [s for s in steps if any(reference in json.dumps(s) for reference in TOKEN_REFERENCES)]
        (holder,) = holders
        assert holder["run"].startswith(f"uv run python -m tools.factory.review {name} --event \"$GITHUB_EVENT_PATH\"")
        assert holder["env"]["GITHUB_TOKEN"] == "${{ github.token }}"
        assert _runs(steps) == ["uv sync --locked", holder["run"]], name
        assert not any(runner in holder["run"] for runner in ("pytest", *AGENT_CODE_RUNNERS)), name
        checkouts = [s for s in steps if _uses(s, "actions/checkout")]
        assert checkouts and all(s["with"]["persist-credentials"] is False for s in checkouts)
        downloads = [s for s in steps if _uses(s, "actions/download-artifact")]
        assert all("artifact-ids" in s["with"] and "name" not in s["with"] for s in downloads), name
    post = jobs["post"]["steps"]
    paths = {s["with"]["path"] for s in post if _uses(s, "actions/download-artifact")}
    assert paths == {"factory-in/verdict", "factory-in/decisive", "factory-in/script", "factory-in/proof"}
    command = next(s["run"] for s in post if "tools.factory.review post" in str(s.get("run", "")))
    for argument in ("--verdict factory-in/verdict/verdict.json", "--decisive factory-in/decisive",
                     "--script factory-in/script", "--proof factory-in/proof"):
        assert argument in command
    # The hand-over writes comments only: pull-requests: write, and no issues write scope.
    assert jobs["hand-over"]["permissions"]["issues"] == "read"
    assert "write" not in {v for k, v in jobs["hand-over"]["permissions"].items() if k != "pull-requests"}
    # The hand-over reads no artifact: the job results and the routed head, from the run itself.
    hand_over = jobs["hand-over"]["steps"]
    assert not [s for s in hand_over if _uses(s, "actions/download-artifact")]
    (step,) = [s for s in hand_over if "tools.factory.review hand-over" in str(s.get("run", ""))]
    assert {k: step["env"][k] for k in ("HEAD_SHA", "EVIDENCE", "REVIEW", "POST")} == {
        "HEAD_SHA": "${{ needs.route.outputs.head }}",
        "EVIDENCE": "${{ needs.evidence.result }}",
        "REVIEW": "${{ needs.review.result }}",
        "POST": "${{ needs.post.result }}",
    }
    for argument in ('--head "$HEAD_SHA"', '--run-id "$GITHUB_RUN_ID"', '--job "evidence=$EVIDENCE"',
                     '--job "review=$REVIEW"', '--job "post=$POST"'):
        assert argument in step["run"], argument


MERGE_APP_SCOPES = {
    "permission-actions": "read",
    "permission-checks": "read",
    "permission-contents": "write",
    "permission-issues": "write",
    "permission-pull-requests": "write",
}


def test_merge_workflow_triggers_job_and_app_token() -> None:
    workflow = load_yaml(WORKFLOWS / "factory-merge.yml")
    assert set(workflow["on"]) == {"workflow_dispatch", "schedule"}
    assert set(workflow["on"]["workflow_dispatch"]["inputs"]) == {"pr"}
    assert workflow["on"]["schedule"] == [{"cron": "5 * * * *"}]
    assert workflow["permissions"] == {}
    # One merger at a time, and a running merger is never cancelled half-way through a merge.
    assert workflow["concurrency"] == {"group": "factory-merge", "cancel-in-progress": False}
    assert workflow["env"] == NO_HOOKS
    jobs = workflow["jobs"]
    assert set(jobs) == {"merge"}
    job = jobs["merge"]
    assert "github.ref == 'refs/heads/main'" in job["if"]
    assert (job["runs-on"], job["environment"]) == ("ubuntu-24.04", "factory")
    assert "container" not in job
    # GITHUB_TOKEN only checks out; the App token does everything else.
    assert job["permissions"] == {"contents": "read"}
    steps = job["steps"]
    assert not any(_uses_agent(s) for s in steps)
    (checkout,) = [s for s in steps if _uses(s, "actions/checkout")]
    assert checkout["with"] == {"ref": "${{ github.sha }}", "fetch-depth": 0, "persist-credentials": False}
    (app,) = [s for s in steps if _uses(s, APP_TOKEN_ACTION)]
    assert app["uses"] == "actions/create-github-app-token@bcd2ba49218906704ab6c1aa796996da409d3eb1"
    assert {k: v for k, v in app["with"].items() if k.startswith("permission-")} == MERGE_APP_SCOPES
    assert (app["with"]["client-id"], app["with"]["private-key"]) == (
        "${{ vars.FACTORY_APP_CLIENT_ID }}", "${{ secrets.FACTORY_APP_PRIVATE_KEY }}",
    )
    commands = _runs(steps)
    assert commands == ["uv sync --locked", commands[-1]]
    command = commands[-1]
    assert "uv run python -m tools.factory.merge --pr \"$PR\"" in command
    assert "uv run python -m tools.factory.merge --sweep" in command
    # It runs nothing from the pull request: no test, no build, no agent code.
    assert not any(runner in command for runner in ("pytest", "build_docs", *AGENT_CODE_RUNNERS))
    # The App token reaches only the merger's step.
    holders = [s for s in steps if any(reference in json.dumps(s) for reference in ("steps.app.outputs.token", "GH_TOKEN"))]
    assert holders == [steps[-1]]
    assert steps[-1]["env"] == {
        "GH_TOKEN": "${{ steps.app.outputs.token }}",
        "FACTORY_MODE": "${{ vars.FACTORY_MODE }}",
        "FACTORY_APP_SLUG": "${{ vars.FACTORY_APP_SLUG }}",
        "PR": "${{ inputs.pr }}",
    }
    assert steps.index(app) < len(steps) - 1


# I5: (workflow, job, download path) -> the artifact it must be, by the job and upload that made it.
ARTIFACT_SOURCES = {
    ("factory-qa.yml", "verify", "factory-in/probe"): ("probe", "probe"),
    ("factory-qa.yml", "triage", "factory-in/probe"): ("probe", "probe"),
    ("factory-qa.yml", "check", "factory-in/probe"): ("probe", "probe"),
    ("factory-qa.yml", "check", "factory-in/drafts"): ("triage", "drafts"),
    ("factory-qa.yml", "file", "factory-in/probe"): ("probe", "probe"),
    ("factory-qa.yml", "file", "factory-out"): ("check", "validated"),
    ("factory-qa.yml", "verify-act", "verify-out"): ("verify", "verify"),
    ("factory-fix.yml", "publish", "factory-in/fix"): ("fix", "fix"),
}


def test_artifacts_are_downloaded_by_the_id_of_the_upload_that_made_them() -> None:
    """I5 and M9: a job holding the App token, or reading the probe's output, takes each artifact by
    the id its producing job uploaded, never by name: check and verify run the QA agent's scripts and
    the fix job the fixer's code, and any of them could upload another artifact under the same name.
    Downloads from another workflow's run (Check's visual-results, by run id) are the reviewer's."""
    seen: dict[tuple[str, str, str], tuple[str, str]] = {}
    for path in _factory_workflows():
        jobs = load_yaml(path)["jobs"]
        for name, job in jobs.items():
            needs = job.get("needs") or []
            needs = [needs] if isinstance(needs, str) else needs
            for step in job["steps"]:
                if not _uses(step, "actions/download-artifact"):
                    continue
                settings = step["with"]
                where = f"{path.name}: job {name}: {settings.get('path')}"
                if "run-id" in settings:
                    assert (path.name, name) == ("factory-review.yml", "review"), where
                    continue
                assert "name" not in settings and settings.get("merge-multiple") is True, where
                match = re.fullmatch(r"\$\{\{ needs\.([a-z-]+)\.outputs\.([a-z_]+) \}\}", str(settings.get("artifact-ids")))
                assert match and match.group(1) in needs, where
                producer = jobs[match.group(1)]
                upload = re.fullmatch(r"\$\{\{ steps\.([a-z_-]+)\.outputs\.artifact-id \}\}", producer["outputs"][match.group(2)])
                assert upload, where
                (step_made,) = [s for s in producer["steps"] if s.get("id") == upload.group(1)]
                assert _uses(step_made, "actions/upload-artifact"), where
                if path.name != "factory-review.yml":
                    seen[(path.name, name, settings["path"])] = (match.group(1), step_made["with"]["name"])
    assert seen == ARTIFACT_SOURCES
    # Every job of factory-qa.yml that mints the App token or reads the probe's output is covered.
    qa = load_yaml(WORKFLOWS / "factory-qa.yml")["jobs"]
    readers = {n for n, j in qa.items() if any(_uses(s, APP_TOKEN_ACTION) for s in j["steps"])}
    readers |= {n for n, j in qa.items() if "factory-in/probe" in json.dumps(j)}
    covered = {job for workflow, job, _ in ARTIFACT_SOURCES if workflow == "factory-qa.yml"}
    assert readers - {"dispatch-status"} <= covered and "dispatch-status" in readers


def test_each_secret_lives_in_its_own_environment() -> None:
    """I6: `factory` (the App's private key) is used only by jobs that mint the App token, and
    `factory-agent` (the Claude token) only by the agent jobs; no other environment exists."""
    app_jobs: set[tuple[str, str]] = set()
    agent_jobs: set[tuple[str, str]] = set()
    for path in _factory_workflows():
        for name, job in load_yaml(path)["jobs"].items():
            environment = job.get("environment")
            text = json.dumps(job)
            mints = any(_uses(s, APP_TOKEN_ACTION) for s in job["steps"])
            agent = any(_uses_agent(s) for s in job["steps"])
            assert environment in (None, APP_ENVIRONMENT, AGENT_ENVIRONMENT), (path.name, name)
            assert (environment == APP_ENVIRONMENT) == mints == (f"secrets.{APP_KEY}" in text), (path.name, name)
            assert (environment == AGENT_ENVIRONMENT) == agent == (f"secrets.{CLAUDE_TOKEN}" in text), (path.name, name)
            (app_jobs if mints else agent_jobs if agent else set()).add((path.name, name))
    assert agent_jobs == {("factory-qa.yml", "triage"), ("factory-fix.yml", "fix"), ("factory-review.yml", "review")}
    assert app_jobs == {
        ("factory-qa.yml", "file"),
        ("factory-qa.yml", "verify-act"),
        ("factory-qa.yml", "dispatch-status"),
        ("factory-fix.yml", "publish"),
        ("factory-merge.yml", "merge"),
    }
    from tools.factory import setup_repo

    assert setup_repo.ENVIRONMENTS == {APP_ENVIRONMENT: APP_KEY, AGENT_ENVIRONMENT: CLAUDE_TOKEN}


def test_agents_read_only_the_workspace() -> None:
    for path, _, name, job, step in _agent_steps():
        where = f"{path.name}: job {name}"
        uses_git = (path.name, name) in GIT_AGENTS
        settings = (step.get("with") or {}).get("settings")
        assert settings and json.loads(settings) == AGENT_SETTINGS, f"{where} may read outside the workspace"
        claude_args = str((step.get("with") or {}).get("claude_args", ""))
        allowed = _allowed_tools(claude_args)
        assert "Read" not in allowed, f"{where} may read any path"
        outside = [r for r in allowed if r.startswith("Read(") and not r.startswith("Read(./")]
        assert not outside, f"{where} may read outside the workspace: {outside}"
        # Claude Code never consults Write(path) rules; Edit(path) rules govern the Write tool.
        assert not [r for r in allowed if r == "Write" or r.startswith("Write(")], f"{where}: use Edit(path)"
        denied = _tool_rules(claude_args, ("--disallowedTools", "--disallowed-tools"))
        missing = [rule for rule in AGENT_DENY_RULES.get((path.name, name), AGENT_DENIES) if rule not in denied]
        assert not missing, f"{where} does not deny {missing}"
        steps = job["steps"]
        if uses_git:
            git_rules = [r for r in allowed if r.startswith("Bash(git")]
            assert set(git_rules) <= set(GIT_RULES), f"{where} may run other git commands: {git_rules}"
            checkouts = [s for s in steps if str(s.get("uses", "")).startswith("actions/checkout")]
            assert checkouts and all((s.get("with") or {}).get("persist-credentials") is False for s in checkouts), (
                f"{where} keeps a token in .git/config"
            )
            continue
        dropped = [i for i, s in enumerate(steps) if "rm -rf .git" in str(s.get("run", ""))]
        assert dropped and dropped[0] < steps.index(step), f"{where} keeps .git, where a token may land"


def test_agent_output_is_scanned_before_upload_and_kept_one_day() -> None:
    uploads: dict[tuple[str, str], str] = {}
    for path in _factory_workflows():
        for name, job in load_yaml(path)["jobs"].items():
            _check_agent_uploads(path.name, name, job, uploads)
    assert uploads == AGENT_ARTIFACTS


def _check_agent_uploads(workflow: str, name: str, job: dict[str, Any], uploads: dict[tuple[str, str], str]) -> None:
    steps = job.get("steps") or []
    agent_job = any(_uses_agent(s) for s in steps)
    for i, step in enumerate(steps):
        settings = step.get("with") or {}
        if not str(step.get("uses", "")).startswith("actions/upload-artifact"):
            continue
        artifact = settings.get("name")
        key = (workflow, artifact)
        # Every upload of a job that runs an agent is checked here, not only the known ones.
        assert key in AGENT_ARTIFACTS or not agent_job, f"{workflow}: job {name} uploads {artifact} unchecked"
        if key not in AGENT_ARTIFACTS:
            continue
        uploads[key] = name
        assert settings.get("retention-days") == 1, f"{artifact} is kept longer than a day"
        producers = [
            j
            for j, s in enumerate(steps[:i])
            if _uses_agent(s) or any(r in str(s.get("run", "")) for r in AGENT_CODE_RUNNERS)
        ]
        scans = [j for j, s in enumerate(steps[:i]) if SCANNER in str(s.get("run", ""))]
        assert scans and scans[-1] > max(producers, default=-1), f"{artifact} is not scanned last"
        command = str(steps[scans[-1]]["run"])
        paths = [line.strip().rstrip("/") for line in str(settings["path"]).splitlines() if line.strip()]
        assert all(path in command for path in paths), f"the scan before {artifact} misses {paths}"


def test_check_job_holds_only_a_read_token() -> None:
    job = load_yaml(WORKFLOWS / "factory-qa.yml")["jobs"]["check"]
    assert job["permissions"] == {"contents": "read"}
    assert "environment" not in job
    text = json.dumps(job)
    for reference in ("github.token", "secrets.", "GITHUB_TOKEN", "GH_TOKEN"):
        assert reference not in text, f"the check job mentions {reference}"
    checkouts = [s for s in job["steps"] if str(s.get("uses", "")).startswith("actions/checkout")]
    assert checkouts and all((s.get("with") or {}).get("persist-credentials") is False for s in checkouts)


def test_the_check_summary_lists_the_findings_the_agent_ignored(tmp_path: Path) -> None:
    """M4: check_drafts writes the findings in neither a draft nor dropped, and the summary step
    prints them for the owner."""
    steps = load_yaml(WORKFLOWS / "factory-qa.yml")["jobs"]["check"]["steps"]
    (command,) = [s["run"] for s in steps if "tools.factory.check_drafts" in str(s.get("run", ""))]
    assert "--ignored-out factory-out/ignored.json" in command
    (summary,) = [s["run"] for s in steps if s.get("name") == "Summarize the triage"]
    assert summary.startswith("uv run python -I - factory-out/validated.json factory-out/ignored.json")
    script = summary.split("<<'EOF'\n", 1)[1].rsplit("EOF", 1)[0]
    validated = tmp_path / "validated.json"
    validated.write_text(json.dumps({"drafts": [], "suggestions": [], "dropped": [{"fingerprint": "a" * 12, "reason": "x"}]}))
    ignored = tmp_path / "ignored.json"
    ignored.write_text(json.dumps([{"fingerprint": "b" * 12, "check": "axe", "page": "docs", "selector": "a.toc"}]))
    done = subprocess.run(
        [sys.executable, "-I", "-", str(validated), str(ignored)], input=script, capture_output=True, text=True, check=True
    )
    assert "### Ignored by the agent (1)" in done.stdout
    assert f"- {'b' * 12}: axe a.toc on docs" in done.stdout


def test_file_job_takes_groups_from_the_probe_artifact() -> None:
    steps = load_yaml(WORKFLOWS / "factory-qa.yml")["jobs"]["file"]["steps"]
    probe = [
        (s.get("with") or {}).get("path")
        for s in steps
        if _uses(s, "actions/download-artifact")
        and (s.get("with") or {}).get("artifact-ids") == "${{ needs.probe.outputs.artifact }}"
    ]
    assert probe == ["factory-in/probe"]
    command = " ".join(str(s.get("run", "")) for s in steps if "tools.factory.file_issues" in str(s.get("run", "")))
    assert "--probe-out factory-in/probe" in command


def test_script_runners_hold_no_secret_and_no_write_token() -> None:
    found: set[str] = set()
    for path in _factory_workflows():
        workflow = load_yaml(path)
        for name, job in workflow["jobs"].items():
            commands = " ".join(str(step.get("run", "")) for step in job.get("steps") or [])
            runners = {runner for runner in SCRIPT_RUNNERS if runner in commands}
            if not runners:
                continue
            found |= runners
            where = f"{path.name}: job {name}"
            assert "environment" not in job, f"{where} runs agent scripts in an environment with secrets"
            assert "secrets." not in json.dumps(job), f"{where} runs agent scripts next to a secret"
            permissions = job["permissions"] if "permissions" in job else workflow.get("permissions")
            assert not _write_scopes(permissions, where), f"{where} runs agent scripts with a write token"
    assert found == set(SCRIPT_RUNNERS)


def test_factory_jobs_never_use_the_uv_cache() -> None:
    steps = [
        step
        for path in _factory_workflows()
        for job in load_yaml(path)["jobs"].values()
        for step in job.get("steps") or []
        if str(step.get("uses", "")).startswith(SETUP_UV)
    ]
    assert steps
    for step in steps:
        assert (step.get("with") or {}).get("enable-cache") in (False, "false"), step


def test_jobs_that_can_write_never_use_the_uv_cache() -> None:
    """A cache an agent job could seed must never be restored where a write token or the App token
    is held, in any workflow (sync.yml writes with GITHUB_TOKEN)."""
    writers = 0
    for path in _workflow_files():
        workflow = load_yaml(path)
        for name, job in workflow["jobs"].items():
            steps = job.get("steps") or []
            permissions = job["permissions"] if "permissions" in job else workflow.get("permissions")
            writes = permissions is None or permissions == "write-all" or (
                isinstance(permissions, dict) and "write" in permissions.values()
            )
            if not (writes or any(str(s.get("uses", "")).startswith(APP_TOKEN_ACTION) for s in steps)):
                continue
            writers += 1
            for step in steps:
                if str(step.get("uses", "")).startswith(SETUP_UV):
                    assert (step.get("with") or {}).get("enable-cache") in (False, "false"), f"{path.name}: job {name}"
    assert writers


def test_setup_uv_is_pinned_by_commit_where_a_token_can_write() -> None:
    """D39: every job that holds the App token or a write token, in any workflow, and every factory
    job, runs setup-uv by the commit of v10.2.0, never by a tag."""
    checked: set[tuple[str, str]] = set()
    writers: set[tuple[str, str]] = set()
    for path in _workflow_files():
        workflow = load_yaml(path)
        for name, job in workflow["jobs"].items():
            steps = job.get("steps") or []
            permissions = job["permissions"] if "permissions" in job else workflow.get("permissions")
            writes = permissions is None or permissions == "write-all" or (
                isinstance(permissions, dict) and "write" in permissions.values()
            )
            app = any(_uses(step, APP_TOKEN_ACTION) for step in steps)
            if writes or app:
                writers.add((path.name, name))
            if not (writes or app or path.name.startswith("factory-")):
                continue
            for step in steps:
                if _uses(step, SETUP_UV):
                    checked.add((path.name, name))
                    assert step["uses"] == SETUP_UV_PIN, f"{path.name}: job {name} runs {step['uses']}"
    assert ("sync.yml", "sync") in checked and ("factory-merge.yml", "merge") in checked
    assert {w for w in writers if w[0] != "pages.yml"} <= checked


def test_agent_scripts_run_as_an_unprivileged_user() -> None:
    """D40: the jobs that run the QA agent's scripts (check, verify) run them as pwuser, with the
    project's Python installed where pwuser can execute it; no other factory job switches users."""
    jobs = load_yaml(WORKFLOWS / "factory-qa.yml")["jobs"]
    for name in ("check", "verify"):
        job = jobs[name]
        assert job["env"]["FACTORY_SCRIPT_USER"] == SCRIPT_USER, name
        assert job["env"]["HOME"] == "/root", name
        syncs = [s for s in job["steps"] if str(s.get("run", "")).startswith("uv sync")]
        assert syncs and all((s.get("env") or {}).get("UV_PYTHON_INSTALL_DIR") == "/opt/uv-python" for s in syncs)
    from tools.factory import check_drafts

    assert check_drafts.SCRIPT_USER_ENV == "FACTORY_SCRIPT_USER"
    for path in _factory_workflows():
        for name, job in load_yaml(path)["jobs"].items():
            if "FACTORY_SCRIPT_USER" in json.dumps(job):
                assert (path.name, name) in {("factory-qa.yml", "check"), ("factory-qa.yml", "verify")}


def _uses_agent(step: Any) -> bool:
    return isinstance(step, dict) and str(step.get("uses", "")).startswith(AGENT_ACTION)


def _agent_steps() -> list[tuple[Path, dict[str, Any], str, dict[str, Any], dict[str, Any]]]:
    found = [
        (path, workflow, name, job, step)
        for path in _workflow_files()
        for workflow in [load_yaml(path)]
        for name, job in workflow["jobs"].items()
        for step in job.get("steps") or []
        if _uses_agent(step)
    ]
    assert found, "no job runs anthropics/claude-code-action"
    return found


def _strings(value: Any, where: tuple[Any, ...]) -> list[tuple[tuple[Any, ...], str]]:
    """Every mapping key and every string value, with the path that leads to it."""
    if isinstance(value, dict):
        items: list[tuple[tuple[Any, ...], str]] = []
        for key, child in value.items():
            items.append(((*where, key), str(key)))
            items += _strings(child, (*where, key))
        return items
    if isinstance(value, list):
        return [item for i, child in enumerate(value) for item in _strings(child, (*where, i))]
    return [(where, value)] if isinstance(value, str) else []


def _allowed_tools(claude_args: str) -> list[str]:
    return _tool_rules(claude_args, ("--allowedTools", "--allowed-tools"))


def _tool_rules(claude_args: str, flags: tuple[str, ...]) -> list[str]:
    """The rules after the given flags, split on commas as the action does."""
    tokens = shlex.split(claude_args)
    rules: list[str] = []
    for i, token in enumerate(tokens):
        if token not in flags:
            continue
        for value in tokens[i + 1 :]:
            if value.startswith("--"):
                break
            rules += [rule.strip() for rule in value.split(",") if rule.strip()]
    return rules


def _write_scopes(permissions: Any, where: str) -> set[str]:
    if permissions is None:
        pytest.fail(f"{where} declares no permissions, so its GITHUB_TOKEN gets the repository default")
    if isinstance(permissions, str):
        assert permissions == "read-all", f"{where} has permissions: {permissions}"
        return set()
    return {scope for scope, level in permissions.items() if level == "write"}


# --- a strict reader for the YAML that workflows use -----------------------------------------
# The lock has no YAML library and the factory adds no dependency but actionlint-py. The reader
# takes block mappings and sequences, plain and quoted one-line scalars, block scalars (| and >)
# and one-line flow collections; anything else raises, so a workflow in unsupported syntax fails
# these tests instead of slipping past them.

_PLAIN_KEY = re.compile(r"([A-Za-z0-9_][\w.\-/]*)[ ]*:(?:[ ]+(.*))?")
_QUOTED_KEY = re.compile(r"""('(?:[^']|'')*'|"(?:[^"\\]|\\.)*")[ ]*:(?:[ ]+(.*))?""")
_ESCAPES = {"n": "\n", "t": "\t", '"': '"', "\\": "\\", "/": "/", "0": "\0"}


def load_yaml(path: Path) -> Any:
    return _Reader(path.read_text(encoding="utf-8")).parse()


class _Reader:
    def __init__(self, text: str) -> None:
        self.lines = text.splitlines()
        self.i = 0

    def parse(self) -> Any:
        head = self._peek()
        if head is None:
            return None
        value = self._node(head[0])
        if self._peek() is not None:
            raise ValueError(f"line {self.i + 1}: unexpected indentation")
        return value

    def _peek(self) -> tuple[int, str] | None:
        """The indentation and text of the next line that is not blank or a comment."""
        while self.i < len(self.lines):
            line = self.lines[self.i]
            text = line.lstrip(" ")
            if text and not text.startswith("#"):
                if text.startswith("\t") or text.startswith(("---", "...", "? ", "%")):
                    raise ValueError(f"line {self.i + 1}: unsupported YAML: {text!r}")
                return len(line) - len(text), text.rstrip()
            self.i += 1
        return None

    def _node(self, indent: int) -> Any:
        head = self._peek()
        assert head is not None
        return self._sequence(indent) if _is_item(head[1]) else self._mapping(indent)

    def _mapping(self, indent: int) -> dict[str, Any]:
        result: dict[str, Any] = {}
        while (head := self._peek()) is not None and head[0] == indent and not _is_item(head[1]):
            key, rest = _split_key(head[1], self.i)
            if key in result:
                raise ValueError(f"line {self.i + 1}: duplicate key {key!r}")
            self.i += 1
            result[key] = self._value(rest, indent)
        if head is not None and head[0] > indent:
            raise ValueError(f"line {self.i + 1}: unexpected indentation")
        return result

    def _sequence(self, indent: int) -> list[Any]:
        items: list[Any] = []
        while (head := self._peek()) is not None and head[0] == indent and _is_item(head[1]):
            content = head[1][1:].lstrip(" ")
            if not content:
                self.i += 1
                items.append(self._value("", indent))
            elif _is_key(content):
                # The item is a mapping whose first key sits at the item's content column.
                column = indent + len(head[1]) - len(content)
                self.lines[self.i] = " " * column + content
                items.append(self._mapping(column))
            else:
                if _is_item(content) or content[0] in "|>":
                    raise ValueError(f"line {self.i + 1}: unsupported YAML: {head[1]!r}")
                items.append(_scalar(content, self.i))
                self.i += 1
        if head is not None and head[0] > indent:
            raise ValueError(f"line {self.i + 1}: unexpected indentation")
        return items

    def _value(self, rest: str, indent: int) -> Any:
        if rest and not rest.startswith("#"):
            return self._block_scalar(rest, indent) if rest[0] in "|>" else _scalar(rest, self.i - 1)
        head = self._peek()
        if head is not None and head[0] > indent:
            return self._node(head[0])
        if head is not None and head[0] == indent and _is_item(head[1]):
            return self._sequence(indent)
        return None

    def _block_scalar(self, header: str, indent: int) -> str:
        chomp = header[1:].split(" #")[0].strip()
        if chomp not in ("", "-", "+"):
            raise ValueError(f"line {self.i}: unsupported block scalar header {header!r}")
        lines: list[str] = []
        column: int | None = None
        while self.i < len(self.lines):
            line = self.lines[self.i]
            text = line.lstrip(" ")
            if text:
                current = len(line) - len(text)
                if current <= indent:
                    break
                column = current if column is None else column
                if current < column:
                    raise ValueError(f"line {self.i + 1}: block scalar line indented less than the first")
                lines.append(line[column:])
            else:
                lines.append("")
            self.i += 1
        while lines and not lines[-1]:
            lines.pop()
        if header[0] == "|":
            text = "\n".join(lines)
        else:  # folded: the lines of each paragraph joined by spaces
            paragraphs = "\n".join(lines).split("\n\n")
            text = "\n".join(" ".join(p.split("\n")) for p in paragraphs)
        return text if chomp == "-" or not text else text + "\n"


def _is_item(text: str) -> bool:
    return text == "-" or text.startswith("- ")


def _is_key(text: str) -> bool:
    return bool(_PLAIN_KEY.fullmatch(text) or _QUOTED_KEY.fullmatch(text))


def _split_key(text: str, line: int) -> tuple[str, str]:
    match = _PLAIN_KEY.fullmatch(text)
    if match:
        return match.group(1), (match.group(2) or "").strip()
    match = _QUOTED_KEY.fullmatch(text)
    if match:
        key, _ = _quoted(match.group(1), line)
        return key, (match.group(2) or "").strip()
    raise ValueError(f"line {line + 1}: expected 'key: value', got {text!r}")


def _scalar(text: str, line: int) -> Any:
    if text[0] in "'\"":
        value, end = _quoted(text, line)
        _comment_only(text[end:], line)
        return value
    if text[0] in "[{":
        return _flow(text, line)
    if text[0] in "&*!%@`|>":
        raise ValueError(f"line {line + 1}: unsupported YAML: {text!r}")
    cut = text.find(" #")
    return _plain(text if cut == -1 else text[:cut].rstrip())


def _plain(text: str) -> Any:
    if text in ("true", "True", "TRUE"):
        return True
    if text in ("false", "False", "FALSE"):
        return False
    if text in ("", "~", "null", "Null", "NULL"):
        return None
    return int(text) if re.fullmatch(r"-?[0-9]+", text) else text


def _quoted(text: str, line: int) -> tuple[str, int]:
    """The value of the quoted scalar at the start of `text` and the index just past it."""
    quote, out, i = text[0], [], 1
    while i < len(text):
        char = text[i]
        if quote == "'" and char == "'":
            if text[i + 1 : i + 2] != "'":
                return "".join(out), i + 1
            out.append("'")
            i += 2
            continue
        if quote == '"' and char == '"':
            return "".join(out), i + 1
        if quote == '"' and char == "\\":
            escape = text[i + 1 : i + 2]
            if escape not in _ESCAPES:
                raise ValueError(f"line {line + 1}: unsupported escape \\{escape}")
            out.append(_ESCAPES[escape])
            i += 2
            continue
        out.append(char)
        i += 1
    raise ValueError(f"line {line + 1}: unterminated or multi-line quoted scalar")


def _comment_only(tail: str, line: int) -> None:
    tail = tail.strip()
    if tail and not tail.startswith("#"):
        raise ValueError(f"line {line + 1}: unexpected text after a scalar: {tail!r}")


def _flow(text: str, line: int) -> Any:
    """A one-line flow sequence or mapping of scalars: [a, "b"], {}, {k: v}."""
    close = "]" if text[0] == "[" else "}"
    parts, current, i = [], "", 1
    while i < len(text):
        char = text[i]
        if char in "'\"":
            _, end = _quoted(text[i:], line)
            current += text[i : i + end]
            i += end
            continue
        if char in "[{":
            raise ValueError(f"line {line + 1}: nested flow collections are unsupported")
        if char == close:
            _comment_only(text[i + 1 :], line)
            if current.strip():
                parts.append(current.strip())
            break
        if char == ",":
            parts.append(current.strip())
            current = ""
        else:
            current += char
        i += 1
    else:
        raise ValueError(f"line {line + 1}: unterminated flow collection")
    if close == "]":
        return [_scalar(part, line) for part in parts]
    return dict(_split_key_value(part, line) for part in parts)


def _split_key_value(part: str, line: int) -> tuple[str, Any]:
    key, rest = _split_key(part, line)
    return key, _scalar(rest, line) if rest else None
