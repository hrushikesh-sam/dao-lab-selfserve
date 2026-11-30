"""X-PATH: in the real-runner tests the fakelab commands win, wherever ansible-playbook lives.

AnsibleRunner puts the directory of its ansible-playbook first on the run's PATH. A venv's bin has
no pgrep, systemctl or ping. /usr/bin does: there they hid the fakes of the `lab` fixture
(tests/test_ansible_runner.py), the run asked the test machine instead of the fake testbed, and
verify_clean reported only `vm:` (daolab-xo exists only as a fake).

The "system" directory here is a temp dir: a link to the real ansible-playbook beside stubs that
find nothing. Nothing depends on sudo or runs the machine's own commands.
"""
import os
import sys

import pytest

from tests.test_ansible_runner import Steps, lab, real_runner  # noqa: F401  (fixture)

# what each command says when there is nothing to find
STUBS = {"pgrep": "echo 0; exit 1", "systemctl": "exit 0", "ping": "exit 1"}


@pytest.fixture(params=["beside-the-interpreter", "on-path-only"])
def system_dir(request, tmp_path, monkeypatch):
    """A /usr/bin-like directory that service.runner.ansible_playbook_path() resolves to. Listed
    before `lab` in the test's arguments, so it is in place when that fixture runs."""
    from tests import test_playbooks
    if not test_playbooks.ANSIBLE:
        pytest.skip("ansible-playbook not installed")
    d = tmp_path / "system-bin"
    d.mkdir()
    for name, body in STUBS.items():
        (d / name).write_text(f'#!/bin/sh\necho {name} >> "{tmp_path}/stubs.log"\n{body}\n')
        (d / name).chmod(0o755)
    (d / "ansible-playbook").symlink_to(os.path.abspath(test_playbooks.ANSIBLE))
    if request.param == "beside-the-interpreter":       # a system Python
        monkeypatch.setattr(sys, "executable", str(d / "python3"))
    else:                                               # a venv without its own ansible-playbook
        monkeypatch.setattr(sys, "executable", str(tmp_path / "venv-bin" / "python3"))
        monkeypatch.setattr(test_playbooks, "ANSIBLE", str(d / "ansible-playbook"))
    return d


def test_the_fakes_win_over_the_directory_of_ansible_playbook(system_dir, lab, tmp_path):  # noqa: F811
    from tests.test_playbooks import MEMBERS, clean_state, dirty
    lab.set(dirty(clean_state()))
    ctx = {"id": 12, "job_id": 1, "setup": "tb-01", "usecase": "vpp", "members": MEMBERS,
           "leases": ["10.30.0.101"]}
    result = real_runner(lab, tmp_path).verify_clean(ctx, Steps())
    assert sorted(result.residue) == [
        "dpu_app:daolab-app-dao-vpp.service", "dpu_session:lab", "ip:10.30.0.101",
        "vm:daolab-r12-sink"]
    assert not (tmp_path / "stubs.log").exists()        # no stub ran ...
    for name in STUBS:
        assert lab.calls(name), name                    # ... the fakes did
