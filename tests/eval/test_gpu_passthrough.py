"""Tests for portable Harbor GPU passthrough contracts and local Docker pinning."""

from __future__ import annotations

import json
import subprocess
from unittest.mock import patch

import pytest

from phai_eval.contracts.packages.gpu_passthrough import (
    gpu_device_reservation,
    parse_visible_gpu_ids,
    task_gpu_count,
)
from phai_eval.runners import harbor_sandbox


def _form_b_doc(count=1, *, service="main", driver="nvidia", capabilities=None, extra=None):
    device = {
        "driver": driver,
        "count": count,
        "capabilities": ["gpu"] if capabilities is None else capabilities,
        **(extra or {}),
    }
    return {
        "services": {
            service: {
                "deploy": {
                    "resources": {
                        "reservations": {
                            "devices": [device],
                        }
                    }
                }
            }
        }
    }


def test_task_gpu_count_accepts_form_a_form_b_and_matching_both():
    assert task_gpu_count(0, None) == 0
    assert task_gpu_count(None, None) == 0
    assert task_gpu_count(1, None) == 1
    assert task_gpu_count(2, {"services": {"main": {"image": "python:3.12"}}}) == 2
    assert task_gpu_count(0, _form_b_doc(1)) == 1
    assert task_gpu_count(None, _form_b_doc(2)) == 2
    assert task_gpu_count(2, _form_b_doc(2)) == 2


@pytest.mark.parametrize(
    ("toml_gpus", "compose_doc"),
    [
        (-1, None),
        (True, None),
        ("1", None),
        (1, _form_b_doc(2)),
        (2, _form_b_doc(1)),
        (0, _form_b_doc(1, service="worker")),
        (0, _form_b_doc(1, driver="amd")),
        (0, _form_b_doc(1, capabilities=["gpu", "utility"])),
        (0, _form_b_doc(1, capabilities=["compute"])),
        (0, _form_b_doc(0)),
        (0, _form_b_doc(-1)),
        (0, _form_b_doc(True)),
        (0, _form_b_doc("all")),
        (0, _form_b_doc(1, extra={"device_ids": ["0"]})),
        (0, _form_b_doc(1, extra={"options": {"foo": "bar"}})),
        (0, {"services": {"main": {"deploy": {}}}}),
        (0, {"services": {"main": {"deploy": {"replicas": 2}}}}),
        (
            0,
            {
                "services": {
                    "main": {
                        "deploy": {
                            "resources": {
                                "limits": {"cpus": "2"},
                                "reservations": {
                                    "devices": [
                                        {"driver": "nvidia", "count": 1, "capabilities": ["gpu"]}
                                    ]
                                },
                            }
                        }
                    }
                }
            },
        ),
        (
            0,
            {
                "services": {
                    "main": {
                        "deploy": {
                            "resources": {
                                "reservations": {
                                    "devices": [
                                        {
                                            "driver": "nvidia",
                                            "device_ids": ["0"],
                                            "capabilities": ["gpu"],
                                        }
                                    ]
                                }
                            }
                        }
                    }
                }
            },
        ),
        (
            0,
            {
                "services": {
                    "main": {
                        "deploy": {
                            "resources": {
                                "reservations": {
                                    "devices": [
                                        {"driver": "nvidia", "count": 1, "capabilities": ["gpu"]},
                                        {"driver": "nvidia", "count": 1, "capabilities": ["gpu"]},
                                    ]
                                }
                            }
                        }
                    }
                }
            },
        ),
        (0, {"services": {"sidecar": {"deploy": {"replicas": 1}}}}),
    ],
)
def test_task_gpu_count_fails_closed_on_invalid_or_conflicting_specs(toml_gpus, compose_doc):
    with pytest.raises(ValueError):
        task_gpu_count(toml_gpus, compose_doc)


def test_parse_visible_gpu_ids_accepts_indices_and_uuids():
    assert parse_visible_gpu_ids({"CUDA_VISIBLE_DEVICES": "4"}, 1) == ["4"]
    assert parse_visible_gpu_ids({"CUDA_VISIBLE_DEVICES": "2, 5"}, 2) == ["2", "5"]
    uuid_a = "GPU-4cd4318d-f33f-b8c1-ccc4-53f1cfa5b0c5"
    uuid_b = "GPU-078108e9-1983-90e1-a7ed-c846010280d9"
    assert parse_visible_gpu_ids({"CUDA_VISIBLE_DEVICES": f"{uuid_a},{uuid_b}"}, 2) == [
        uuid_a,
        uuid_b,
    ]


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, 1),
        ({"CUDA_VISIBLE_DEVICES": ""}, 1),
        ({"CUDA_VISIBLE_DEVICES": "   "}, 1),
        ({"CUDA_VISIBLE_DEVICES": "none"}, 1),
        ({"CUDA_VISIBLE_DEVICES": "NoDevFiles"}, 1),
        ({"CUDA_VISIBLE_DEVICES": "void"}, 1),
        ({"CUDA_VISIBLE_DEVICES": "-1"}, 1),
        ({"CUDA_VISIBLE_DEVICES": "all"}, 1),
        ({"CUDA_VISIBLE_DEVICES": "0,"}, 1),
        ({"CUDA_VISIBLE_DEVICES": ",0"}, 1),
        ({"CUDA_VISIBLE_DEVICES": "0,0"}, 2),
        ({"CUDA_VISIBLE_DEVICES": "0"}, 2),
        ({"CUDA_VISIBLE_DEVICES": "0,1"}, 1),
        ({"CUDA_VISIBLE_DEVICES": "0 1"}, 1),
        ({"CUDA_VISIBLE_DEVICES": "0"}, 0),
        ({"CUDA_VISIBLE_DEVICES": "0"}, True),
    ],
)
def test_parse_visible_gpu_ids_rejects_invalid_values(env, expected):
    with pytest.raises(ValueError):
        parse_visible_gpu_ids(env, expected)


def test_gpu_device_reservation_shape_and_validation():
    assert gpu_device_reservation(["4", "5"]) == {
        "driver": "nvidia",
        "device_ids": ["4", "5"],
        "capabilities": ["gpu"],
    }
    for invalid in ([], "", "0", [""], ["0", "0"]):
        with pytest.raises(ValueError):
            gpu_device_reservation(invalid)


def test_local_docker_environment_pins_explicit_device_ids_for_form_a_and_form_b(
    tmp_path, monkeypatch
):
    pytest.importorskip("harbor")
    from harbor.models.task.config import EnvironmentConfig
    from harbor.models.trial.paths import TrialPaths

    from phai_eval.runners.docker_local import LocalDockerEnvironment

    # Form A with CUDA_VISIBLE_DEVICES pins exact device_ids instead of count.
    env_dir = tmp_path / "form_a"
    env_dir.mkdir()
    (env_dir / "Dockerfile").write_text("FROM scratch\n")
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "GPU-aaa,GPU-bbb")
    env = LocalDockerEnvironment(
        environment_dir=env_dir,
        environment_name="form_a",
        session_id="trial-a",
        trial_paths=TrialPaths(trial_dir=tmp_path),
        task_env_config=EnvironmentConfig(gpus=2),
        run_id="run",
        local_mounts={},
    )
    overlay = env._compose_overlay()
    devices = overlay["services"]["main"]["deploy"]["resources"]["reservations"]["devices"]
    assert devices == [
        {"driver": "nvidia", "device_ids": ["GPU-aaa", "GPU-bbb"], "capabilities": ["gpu"]}
    ]
    assert "count" not in devices[0]

    # Form A without CUDA_VISIBLE_DEVICES falls back to explicit local indices ["0", "1"].
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    overlay_default = env._compose_overlay()
    assert overlay_default["services"]["main"]["deploy"]["resources"]["reservations"][
        "devices"
    ] == [{"driver": "nvidia", "device_ids": ["0", "1"], "capabilities": ["gpu"]}]

    # Form B Compose count: 1 is replaced with pinned device_ids and drops authored compose file.
    form_b = tmp_path / "form_b"
    form_b.mkdir()
    (form_b / "Dockerfile").write_text("FROM scratch\n")
    (form_b / "docker-compose.yaml").write_text(json.dumps(_form_b_doc(1)))
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "GPU-ccc")
    env_b = LocalDockerEnvironment(
        environment_dir=form_b,
        environment_name="form_b",
        session_id="trial-b",
        trial_paths=TrialPaths(trial_dir=tmp_path),
        task_env_config=EnvironmentConfig(),
        run_id="run",
        local_mounts={},
    )
    overlay_b = env_b._compose_overlay()
    devices_b = overlay_b["services"]["main"]["deploy"]["resources"]["reservations"]["devices"]
    assert devices_b == [{"driver": "nvidia", "device_ids": ["GPU-ccc"], "capabilities": ["gpu"]}]
    assert "count" not in devices_b[0]
    env_b._overlay = form_b / "local.json"
    assert env_b._environment_docker_compose_path not in env_b._docker_compose_paths


def test_harbor_sandbox_preflight_checks_form_b_agent_and_verifier_compose(tmp_path):
    task_dir = tmp_path / "circor"
    (task_dir / "environment").mkdir(parents=True)
    (task_dir / "tests").mkdir(parents=True)
    (task_dir / "task.toml").write_text("[environment]\ncpus = 2\n")
    (task_dir / "tests/docker-compose.yaml").write_text(json.dumps(_form_b_doc(2)))

    def fake_docker(*args):
        if args[:2] == ("info", "--format"):
            return subprocess.CompletedProcess(["docker"], 0, '{"runc": {}}', "")
        return subprocess.CompletedProcess(["docker"], 0, "", "")

    with (
        patch.object(harbor_sandbox, "_docker", side_effect=fake_docker),
        pytest.raises(RuntimeError, match="requires 2 GPU"),
    ):
        harbor_sandbox.preflight({"circor": task_dir})

    def fake_docker_nvidia(*args):
        if args[:2] == ("info", "--format"):
            return subprocess.CompletedProcess(["docker"], 0, '{"nvidia": {}, "runc": {}}', "")
        return subprocess.CompletedProcess(["docker"], 0, "", "")

    smi_ok = subprocess.CompletedProcess(["nvidia-smi"], 0, "GPU 0: H200\nGPU 1: H200\n", "")
    with (
        patch.object(harbor_sandbox, "_docker", side_effect=fake_docker_nvidia),
        patch.object(harbor_sandbox.subprocess, "run", return_value=smi_ok),
    ):
        harbor_sandbox.preflight({"circor": task_dir})

    neg_dir = tmp_path / "neg-gpus"
    neg_dir.mkdir()
    (neg_dir / "task.toml").write_text("[environment]\ngpus = -1\n")
    with (
        patch.object(harbor_sandbox, "_docker", side_effect=fake_docker_nvidia),
        pytest.raises(ValueError, match="non-negative integer"),
    ):
        harbor_sandbox.preflight({"neg-gpus": neg_dir})
