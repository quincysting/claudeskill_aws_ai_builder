"""Whole-skill checks: the docs and scripts agree with each other, every script's CLI starts, and the
public repo carries no real account IDs, local paths, long dashes or terms you keep private.

Private terms (a name, a folder, a project label) go in `.private-terms` at the skill root, one regular
expression per line, `#` for comments. That file is git-ignored, so the check runs on your machine
without publishing the terms it looks for.

Run: python -m pytest -q test_skill_integrity.py
"""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parent
SKILL = ROOT / "SKILL.md"
REFS = ROOT / "references"

DOCS = [SKILL, ROOT / "README.md", *sorted(REFS.glob("*.md"))]
CODE = sorted(p for p in SCRIPTS.glob("*.py"))
MODULES = [p for p in CODE if not p.name.startswith("test_")]
FIXTURES = sorted(p for p in (SCRIPTS / "fixtures").rglob("*") if p.is_file()) if (SCRIPTS / "fixtures").exists() else []
TEXT_FILES = DOCS + CODE + [p for p in FIXTURES if p.suffix in {".json", ".yaml", ".yml", ".txt", ".md", ".asl", ".cedar", ".csv"}]
THIS = Path(__file__).resolve()

# Public placeholder and AWS-owned service accounts that docs may quote.
ALLOWED_ACCOUNT_IDS = {"111122223333", "123456789012"}

PRIVATE_TERMS = ROOT / ".private-terms"


def _private_rules():
    if not PRIVATE_TERMS.exists():
        return []
    lines = PRIVATE_TERMS.read_text(encoding="utf-8").splitlines()
    return [(re.compile(t, re.I), "private term") for t in (l.strip() for l in lines) if t and not t.startswith("#")]


BANNED = [
    # A Windows path with a drive letter (uppercase, so code like "d:\n" doesn't match), or a user profile path.
    (re.compile(r"\b[A-Z]:\\[A-Za-z_]|[A-Za-z]:/Users/|\\Users\\|AppData"), "local path"),
    *_private_rules(),
]
# Source tags like "... fails closed [4, 7]." Docs only: in code, `x[0]` is just indexing.
NUMERIC_TAG = re.compile(r"(?<=\s)\[\d+(?:,\s*\d+)*\](?=[\s.,;:)]|$)")


def _read(p):
    return p.read_text(encoding="utf-8", errors="replace")


def _offences(path):
    out = []
    rules = BANNED + ([(NUMERIC_TAG, "numeric source tag")] if path.suffix == ".md" else [])
    for n, line in enumerate(_read(path).splitlines(), 1):
        for rx, why in rules:
            if rx.search(line):
                out.append(f"{path.relative_to(ROOT)}:{n}: {why}: {line.strip()[:120]}")
        for acct in re.findall(r"(?<![\d.])\d{12}(?![\d.])", line):
            if acct not in ALLOWED_ACCOUNT_IDS:
                out.append(f"{path.relative_to(ROOT)}:{n}: 12-digit number {acct}")
    return out


@pytest.mark.parametrize("path", [p for p in TEXT_FILES if p != THIS], ids=lambda p: str(p.relative_to(ROOT)))
def test_no_provenance_ids_or_local_paths(path):
    assert not _offences(path), "\n".join(_offences(path))


@pytest.mark.parametrize("path", DOCS, ids=lambda p: str(p.relative_to(ROOT)))
def test_docs_have_no_long_dashes(path):
    bad = [f"{n}: {l.strip()[:100]}" for n, l in enumerate(_read(path).splitlines(), 1) if "\u2014" in l or "\u2013" in l]
    assert not bad, "\n".join(bad)


def _frontmatter():
    m = re.match(r"---\n(.*?)\n---\n", _read(SKILL).replace("\r\n", "\n"), re.S)
    assert m, "SKILL.md has no frontmatter"
    fields = dict(re.findall(r"^(\w+):\s*(.*)$", m.group(1), re.M))
    return fields


def test_frontmatter_name_and_description_length():
    fm = _frontmatter()
    assert fm.get("name") == ROOT.name
    assert 0 < len(fm.get("description", "")) <= 1024, len(fm.get("description", ""))


def test_every_reference_file_is_listed_in_skill_md_and_exists():
    skill = _read(SKILL)
    listed = set(re.findall(r"references/([\w-]+\.md)", skill))
    on_disk = {p.name for p in REFS.glob("*.md")}
    assert listed <= on_disk, f"SKILL.md names missing files: {sorted(listed - on_disk)}"
    assert on_disk <= listed, f"reference files SKILL.md doesn't list: {sorted(on_disk - listed)}"


def test_reference_pointers_resolve():
    """Every `references/x.md` a doc points to must exist. Bare names are not checked, because the docs
    also cite reference files of other skills (aws-core) by bare name."""
    names = {p.name for p in REFS.glob("*.md")}
    bad = []
    for doc in DOCS:
        text = _read(doc)
        # (?<![\w/-]) skips other skills' paths such as aws-observability/references/tracing.md
        bad += [f"{doc.name} -> references/{r}" for r in re.findall(r"(?<![\w/-])references/([\w-]+\.md)", text)
                if r not in names]
    assert not bad, "\n".join(bad)


def _script_index():
    """SKILL.md plus the scripts index, if the table lives in its own reference file."""
    index = REFS / "scripts.md"
    return _read(SKILL) + (_read(index) if index.exists() else "")


def test_every_script_is_documented_and_tested():
    skill = _script_index()
    tests = {p.name for p in CODE if p.name.startswith("test_")}
    undocumented = [m.name for m in MODULES if f"`{m.name}`" not in skill]
    untested = [m.name for m in MODULES
                if f"test_{m.name}" not in tests and not any(m.stem in _read(SCRIPTS / t) for t in tests)]
    assert not undocumented, f"scripts missing from the scripts table: {undocumented}"
    assert not untested, f"scripts with no test that imports them: {untested}"


def test_documented_scripts_exist():
    named = set(re.findall(r"`([a-z0-9_]+\.py)`", _script_index()))
    missing = sorted(n for n in named if not (SCRIPTS / n).exists())
    assert not missing, missing


BLOCKED_ENV = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
BLOCKED_ENV.update(AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull,
                   AWS_EC2_METADATA_DISABLED="true", PYTHONDONTWRITEBYTECODE="1")
CLIS = [m for m in MODULES if "argparse" in _read(m)]  # modules whose __main__ is only a self-check are skipped


@pytest.mark.parametrize("script", CLIS, ids=lambda p: p.name)
def test_cli_help_starts_without_aws(script):
    r = subprocess.run([sys.executable, str(script), "--help"], cwd=SCRIPTS, env=BLOCKED_ENV,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr[-800:]
    assert "usage" in r.stdout.lower(), r.stdout[:300]
