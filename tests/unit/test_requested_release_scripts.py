import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def mock_command(path, source):
    path.write_text("#!/usr/bin/python3\n" + source)
    path.chmod(0o755)


def test_unmerged_release_cannot_touch_docker(tmp_path):
    live = tmp_path / "live"
    live.mkdir()
    (live / ".env.production").write_text("# synthetic fixture\n")
    commands = tmp_path / "bin"
    commands.mkdir()
    docker_log = tmp_path / "docker.log"
    mock_command(commands / "gh", 'print("OPEN")\n')
    mock_command(commands / "docker", f'open({str(docker_log)!r}, "a").write("called")\n')
    result = subprocess.run(
        ["bash", str(ROOT / "deploy/finish-release.sh"), str(live)],
        env={**os.environ, "PATH": str(commands) + ":" + os.environ["PATH"]},
        text=True, capture_output=True,
    )
    assert result.returncode != 0 and "must pass CI and be merged" in result.stderr
    assert not docker_log.exists()


def test_failed_ci_cannot_merge_or_deploy(tmp_path):
    commands = tmp_path / "bin"
    commands.mkdir()
    log = tmp_path / "github.log"
    mock_command(commands / "gh", f'''
import sys
args = sys.argv[1:]
with open({str(log)!r}, "a") as output:
    output.write(" ".join(args) + "\\n")
if args[:2] == ["pr", "view"]:
    print("reviewed-head")
elif args[:2] == ["run", "list"]:
    print("123")
elif args[:2] == ["run", "view"]:
    print("completed" if "status" in args else "failure")
elif args[:2] == ["run", "watch"]:
    raise SystemExit(1)
''')
    result = subprocess.run(
        ["bash", str(ROOT / "deploy/release-after-billing.sh"), str(tmp_path)],
        env={**os.environ, "PATH": str(commands) + ":" + os.environ["PATH"]},
        text=True, capture_output=True,
    )
    calls = log.read_text()
    assert result.returncode != 0 and "run rerun" in calls and "run watch" in calls
    assert "pr merge" not in calls
