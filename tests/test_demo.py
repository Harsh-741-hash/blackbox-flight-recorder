"""Targeted behavioral & static tests for scripts/demo.sh."""
import os
from pathlib import Path
import subprocess as sp

import pytest

ROOT = Path(__file__).resolve().parent.parent
DEMO = ROOT / "scripts" / "demo.sh"


def _run_with_fake_bin(tmp_path, fake_recover_body, extra_env=None):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    real_bin = ROOT / "build"
    for name in ("bb_producer", "bb_writer"):
        dst = bin_dir / name
        if not dst.exists():
            dst.symlink_to(real_bin / name)
    fake_rec = bin_dir / "bb_recover"
    fake_rec.write_text(fake_recover_body, encoding="utf-8")
    fake_rec.chmod(0o755)
    env = os.environ.copy()
    env["BB_DEMO_BIN"] = str(bin_dir)
    env["TERM"] = "xterm-256color"
    if extra_env:
        env.update(extra_env)
    cast = tmp_path / "run.cast"
    rc_file = tmp_path / "run.rc"
    r = sp.run(
        ["asciinema", "rec", "--cols", "108", "--rows", "30", "--overwrite",
         "-c", f"bash {DEMO}; echo $? > {rc_file}", str(cast)],
        capture_output=True, text=True, env=env, timeout=45, stdin=sp.DEVNULL,
    )
    assert r.returncode == 0, r.stderr
    return int(rc_file.read_text(encoding="utf-8").strip()), cast.read_text(encoding="utf-8", errors="replace")


def test_demo_bash_syntax_and_tmux_capture():
    r = sp.run(["bash", "-n", str(DEMO)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    text = DEMO.read_text(encoding="utf-8")
    assert "if ! tmux attach-session" not in text
    assert "tmux attach-session -t \"${SESSION}\" || ATTACH_RC=$?" in text
    assert "VERIFYING RECOVERY" in text
    assert "--dump-last 10" in text
    non_comment = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
    assert not any(ln.lstrip().startswith("assert ") for ln in non_comment), (
        "demo.sh runtime checks must not use disableable Python assert"
    )


def test_demo_missing_binary_exits_nonzero(tmp_path):
    env = os.environ.copy()
    env["BB_DEMO_BIN"] = str(tmp_path / "nonexistent_bin")
    r = sp.run(["bash", str(DEMO)], capture_output=True, text=True, env=env, timeout=10)
    assert r.returncode != 0
    assert "Missing binary" in r.stderr


def test_demo_failed_recover_propagates_nonzero(tmp_path):
    rc, out = _run_with_fake_bin(
        tmp_path,
        "#!/usr/bin/env bash\necho 'simulated failure' >&2\nexit 7\n",
    )
    assert rc == 7
    assert "demo main pane failed with rc=7" in out
    assert "RECOVERY VERIFIED" not in out


def test_demo_invalid_json_fails_under_pythonoptimize(tmp_path):
    rc, out = _run_with_fake_bin(
        tmp_path,
        "#!/usr/bin/env bash\necho '{not-valid-json'\nexit 0\n",
        extra_env={"PYTHONOPTIMIZE": "1"},
    )
    assert rc != 0
    assert "RECOVERY VERIFIED" not in out


def test_demo_wrong_recovered_count_fails_under_pythonoptimize(tmp_path):
    body = """#!/usr/bin/env bash
echo '{"exit_code":0,"valid_records":10,"unique_telemetry_records":10,"pad_records":0,"truncated_bytes":0,"zero_tail_bytes":0,"discarded_tail_bytes":0,"discarded_records":0,"discarded_segments":0,"crc_errors":0,"zero_holes":0,"seq_gaps":0,"missing_events":54990,"dup_seqs":0,"epochs":1,"first_seq":1,"last_seq":10,"recovery_time_ms":0.5}'
exit 0
"""
    rc, out = _run_with_fake_bin(tmp_path, body, extra_env={"PYTHONOPTIMIZE": "1"})
    assert rc != 0
    assert "INVARIANT FAILED" in out
    assert "RECOVERY VERIFIED" not in out
    assert "Done" not in out


def test_demo_ci_workflow_installs_tmux_and_asciinema():
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "tmux" in ci and "asciinema" in ci
