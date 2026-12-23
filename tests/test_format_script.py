"""Exercise the formatter against isolated local Git remotes."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys

from pathlib import Path
from typing import TYPE_CHECKING

import pytest


if TYPE_CHECKING:
    from collections.abc import Callable


SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'format.sh'


@pytest.fixture
def git(tmp_path: Path) -> Callable[..., str]:
    """Run Git only inside this test's disposable repository tree."""
    executable = shutil.which('git')
    if executable is None:
        pytest.skip('Git is required for formatter tests')

    def run(*args: str, cwd: Path = tmp_path) -> str:
        result = subprocess.run(
            [executable, *args],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        return result.stdout.strip()

    return run


@pytest.fixture
def format_repo(
    tmp_path: Path,
) -> Callable[..., subprocess.CompletedProcess[str]]:
    """Run the real script with a recording formatter and no external services."""
    if sys.platform == 'win32':
        git = shutil.which('git')
        bash = (
            Path(git).resolve().parents[1] / 'bin' / 'bash.exe' if git else None
        )
    else:
        located = shutil.which('bash')
        bash = Path(located) if located else None
    if bash is None or not bash.is_file():
        pytest.skip('Bash is required for formatter tests')

    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    formatter = bin_dir / 'ruff'
    formatter.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$RUFF_CALL_LOG"\n', encoding='utf-8'
    )
    formatter.chmod(
        formatter.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
    )

    def run(
        repo: Path, base: str, *args: str
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env['PATH'] = str(bin_dir) + os.pathsep + env['PATH']
        env['RUFF_CALL_LOG'] = str(tmp_path / 'ruff.log')
        env['GITHUB_BASE_REF'] = base
        return subprocess.run(
            [str(bash), str(SCRIPT), *args],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    return run


def create_remote(
    tmp_path: Path, git: Callable[..., str], base: str, *, advance: bool
) -> Path:
    """Create a feature branch that may diverge from its target branch."""
    remote = tmp_path / 'remote.git'
    seed = tmp_path / 'seed'
    git('init', '--bare', str(remote))
    git('init', '-b', base, str(seed))
    git('config', 'user.name', 'Formatter test', cwd=seed)
    git('config', 'user.email', 'formatter@example.invalid', cwd=seed)
    git('remote', 'add', 'origin', remote.as_uri(), cwd=seed)
    (seed / 'base.py').write_text('base = 1\n', encoding='utf-8')
    git('add', '.', cwd=seed)
    git('commit', '-m', 'base', cwd=seed)
    git('push', 'origin', base, cwd=seed)
    git('checkout', '-b', 'feature', cwd=seed)
    (seed / 'feature.py').write_text('feature=2\n', encoding='utf-8')
    git('add', '.', cwd=seed)
    git('commit', '-m', 'feature', cwd=seed)
    git('push', 'origin', 'feature', cwd=seed)
    if advance:
        git('checkout', base, cwd=seed)
        (seed / 'upstream.py').write_text('upstream = 3\n', encoding='utf-8')
        git('add', '.', cwd=seed)
        git('commit', '-m', 'advance base', cwd=seed)
        git('push', 'origin', base, cwd=seed)
    return remote


@pytest.mark.parametrize('base', ['main', 'release/stable'])
@pytest.mark.parametrize('advance', [False, True])
@pytest.mark.parametrize('shallow', [False, True])
def test_formatter_selects_only_feature_changes(
    tmp_path: Path,
    git: Callable[..., str],
    format_repo: Callable[..., subprocess.CompletedProcess[str]],
    base: str,
    advance: bool,
    shallow: bool,
) -> None:
    """Full and single-branch shallow clones keep a usable common ancestor."""
    remote = create_remote(tmp_path, git, base, advance=advance)
    client = tmp_path / 'client'
    options = ['--depth=1', '--single-branch'] if shallow else []
    git('clone', '--branch', 'feature', *options, remote.as_uri(), str(client))

    result = format_repo(client, base)

    assert result.returncode == 0, result.stdout + result.stderr
    assert git('merge-base', 'HEAD', f'origin/{base}', cwd=client)
    assert git('rev-parse', '--is-shallow-repository', cwd=client) == 'false'
    assert (tmp_path / 'ruff.log').read_text(encoding='utf-8').splitlines() == [
        'check --fix-only feature.py',
        'format feature.py',
    ]


def test_format_all_needs_no_remote(
    tmp_path: Path,
    git: Callable[..., str],
    format_repo: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    """The all-files mode still works without fetching a remote."""
    git('init', str(tmp_path / 'client'))
    client = tmp_path / 'client'
    (client / 'example.py').write_text('x=1\n', encoding='utf-8')
    git('add', 'example.py', cwd=client)

    result = format_repo(client, 'main', '--all')

    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / 'ruff.log').read_text(encoding='utf-8').splitlines() == [
        'check --fix-only example.py',
        'format example.py',
    ]


def test_formatter_reports_unrelated_histories(
    tmp_path: Path,
    git: Callable[..., str],
    format_repo: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    """Missing shared history fails explicitly instead of formatting other files."""
    remote = create_remote(tmp_path, git, 'main', advance=True)
    client = tmp_path / 'client'
    git('clone', '--branch', 'feature', remote.as_uri(), str(client))
    git('config', 'user.name', 'Formatter test', cwd=client)
    git('config', 'user.email', 'formatter@example.invalid', cwd=client)
    git('checkout', '--orphan', 'unrelated', cwd=client)
    git('commit', '--allow-empty', '-m', 'unrelated root', cwd=client)

    result = format_repo(client, 'main')

    assert result.returncode != 0
    assert 'Unable to find a common ancestor' in result.stderr
    assert not (tmp_path / 'ruff.log').exists()
