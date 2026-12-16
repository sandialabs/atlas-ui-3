"""Regression checks for multi-platform container publishing."""

from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"


def _load(filename):
    return yaml.safe_load((WORKFLOWS / filename).read_text(encoding="utf-8"))


def _build_pushes(workflow):
    return [
        (job_name, step)
        for job_name, job in workflow["jobs"].items()
        for step in job["steps"]
        if step.get("uses", "").startswith("docker/build-push-action@")
    ]


@pytest.fixture(params=[
    ("ci.yml", "publish-image", "Build and push production Docker image"),
    ("quay-publish.yml", "build-and-push-quay", "Build and push to Quay.io"),
])
def publishing_steps(request):
    filename, job, build_name = request.param
    steps = _load(filename)["jobs"][job]["steps"]
    build = next(step for step in steps if step.get("name") == build_name)
    return filename, steps, build


def test_publishing_platforms(publishing_steps):
    filename, _, build = publishing_steps
    inputs = build["with"]
    assert inputs["platforms"] == "linux/amd64,linux/arm64"
    assert inputs["push"] is True
    assert not inputs.get("load", False)


def test_qemu_precedes_buildx(publishing_steps):
    filename, steps, build = publishing_steps
    qemu = next(
        step for step in steps
        if step.get("uses", "").startswith("docker/setup-qemu-action@")
    )
    buildx = next(
        step for step in steps
        if step.get("uses", "").startswith("docker/setup-buildx-action@")
    )
    assert steps.index(qemu) < steps.index(buildx) < steps.index(build)
    assert qemu["with"]["platforms"] == "arm64"
    # ci.yml gates the whole publish job on the event, so QEMU needs no own `if`.
    assert "if" not in qemu


def test_pr_production_build_is_validation_only():
    job = _load("ci.yml")["jobs"]["production-image"]
    assert job["if"] == "github.event_name == 'pull_request'"
    builds = [
        step for step in job["steps"]
        if step.get("uses", "").startswith("docker/build-push-action@")
    ]
    assert len(builds) == 1
    inputs = builds[0]["with"]
    assert inputs["platforms"] == "linux/amd64"
    assert not inputs.get("push", False)
    assert not inputs.get("load", False)


def test_branch_publishing_is_gated_on_validation():
    workflow = _load("ci.yml")
    publish = workflow["jobs"]["publish-image"]
    assert publish["if"] == "github.event_name != 'pull_request'"
    assert set(publish["needs"]) == {
        "test", "python-versions", "runtime-only-image", "a2a-interop",
    }
    # Every dependency must run on push, or publishing stops silently while CI
    # stays green.
    for dep in publish["needs"]:
        assert "if" not in workflow["jobs"][dep]
    # Cancel superseded PR runs; do not cancel a running publish on branch
    # pushes, so every merged commit still publishes its sha tag.
    assert workflow["concurrency"]["group"] == (
        "${{ github.workflow }}-${{ github.ref }}"
    )
    assert workflow["concurrency"]["cancel-in-progress"] == (
        "${{ github.event_name == 'pull_request' }}"
    )


def test_pr_and_publish_builds_share_inputs():
    jobs = _load("ci.yml")["jobs"]

    def build(job_name, step_name):
        return next(
            step for step in jobs[job_name]["steps"]
            if step.get("name") == step_name
        )["with"]

    validation = build("production-image", "Build production Docker image")
    publish = build("publish-image", "Build and push production Docker image")
    # Only platforms and push may differ; every other input (context, file,
    # build-args, cache scopes, tags, labels, ...) must match so a PR cannot
    # validate a different image than the one that ships.
    assert set(validation) == set(publish)
    for key in sorted(set(validation) - {"platforms", "push"}):
        assert validation[key] == publish[key], key
    assert validation["platforms"] == "linux/amd64"
    assert validation["push"] is False
    assert publish["platforms"] == "linux/amd64,linux/arm64"
    assert publish["push"] is True

    # The metadata tag lists legitimately differ by event (PR vs branch), but
    # every other `Extract metadata` input must match, so a drift cannot ship a
    # different image reference or label set than the one validated.
    def metadata_with(job_name):
        return next(
            step for step in jobs[job_name]["steps"]
            if step.get("name") == "Extract metadata"
        )["with"]

    validation_meta = metadata_with("production-image")
    publish_meta = metadata_with("publish-image")
    assert set(validation_meta) == set(publish_meta)
    for key in sorted(set(validation_meta) - {"tags"}):
        assert validation_meta[key] == publish_meta[key], key
    assert validation_meta["images"] == "${{ env.REGISTRY }}/${{ env.IMAGE_NAME }}"

    def build_meta_run(job_name):
        return next(
            step for step in jobs[job_name]["steps"]
            if step.get("name") == "Get build metadata"
        )["run"]

    assert build_meta_run("production-image") == build_meta_run("publish-image")


def test_production_e2e_runs_on_the_pr_path():
    # The debug-mode suite already runs e2e, but DEBUG_MODE changes auth
    # behaviour, so a production-mode e2e run must also gate PRs (and develop).
    test_job = _load("ci.yml")["jobs"]["test"]
    step = next(
        s for s in test_job["steps"]
        if s.get("name") == "Run e2e tests in production mode"
    )
    assert "if" not in step
    assert "run_tests.sh e2e" in step["run"]


def test_production_steps_run_with_debug_mode_false():
    test_job = _load("ci.yml")["jobs"]["test"]
    for name in (
        "Run backend tests in production mode (pytest-xdist)",
        "Run e2e tests in production mode",
    ):
        step = next(s for s in test_job["steps"] if s.get("name") == name)
        assert "if" not in step, name
        assert "-e DEBUG_MODE=false" in step["run"], name


def test_validation_images_stay_single_platform():
    publication_names = {"Build and push production Docker image"}
    validation_builds = [
        step
        for _, step in _build_pushes(_load("ci.yml"))
        if step.get("name") not in publication_names
    ]
    # production image, runtime validation image, the two hardened-image
    # builds, the 3.14 test image, and the per-version test image. All stay on the runner's architecture.
    assert len(validation_builds) == 6
    for build in validation_builds:
        inputs = build["with"]
        assert inputs.get("platforms", "linux/amd64") == "linux/amd64"
        assert not inputs.get("push", False)


def test_runtime_validation_runs_against_the_published_recipe():
    job = _load("ci.yml")["jobs"]["runtime-only-image"]
    build = next(
        step for step in job["steps"]
        if step.get("uses", "").startswith("docker/build-push-action@")
    )
    # The runtime checks must exercise the canonical image users receive, not a
    # parallel recipe: build the published Dockerfile target and load it.
    assert build["with"].get("file") == "./Dockerfile"
    assert build["with"].get("target") == "runtime"
    assert build["with"].get("load") is True
    validate = next(
        step for step in job["steps"]
        if step.get("name") == "Validate runtime image"
    )
    assert "test_pr1017_container_runtime.sh" in validate["run"]
    # Dockerfile.runtimeonly is now a compatibility shim pinned to that image.
    compat = next(
        step for step in job["steps"]
        if step.get("name") == "Validate compatibility recipe"
    )
    assert "Dockerfile.runtimeonly" in compat["run"]
    assert "ATLAS_RUNTIME_IMAGE=runtime-only-image:latest" in compat["run"]


def test_ci_jobs_run_independently_and_pr_tests_are_not_redundant():
    jobs = _load("ci.yml")["jobs"]
    assert set(jobs) == {
        "test",
        "a2a-interop",
        "python-versions",
        "production-image",
        "runtime-only-image",
        "hardened-image",
        "publish-image",
    }
    for name in (
        "test", "a2a-interop", "production-image", "runtime-only-image", "hardened-image",
    ):
        assert "needs" not in jobs[name]

    test_steps = {step.get("name"): step for step in jobs["test"]["steps"]}
    assert "run_tests.sh all" in test_steps["Run tests in debug mode"]["run"]
    # The production backend pass is the parallel (pytest-xdist) run; it goes
    # through the same wrapper as the serial passes and forwards -n 2 via
    # PYTEST_ARGS.
    prod_backend_run = test_steps["Run backend tests in production mode (pytest-xdist)"]["run"]
    assert "run_tests.sh atlas" in prod_backend_run
    assert "run_tests.sh all" not in prod_backend_run
    assert 'PYTEST_ARGS="-n 2' in prod_backend_run
    assert test_steps["Run tests in reverse collection order"]["if"] == (
        "github.event_name == 'push' && github.ref == 'refs/heads/main'"
    )

    release_workflow = _load("release-weekly.yml")
    checks_step = next(
        step
        for step in release_workflow["jobs"]["release"]["steps"]
        if "REQUIRED_CHECKS" in step.get("env", {})
    )
    required_checks = checks_step["env"]["REQUIRED_CHECKS"].split(",")
    # The release gate must require the renamed PR jobs, and must no longer wait
    # on the retired serial check. The Python matrix names must match exactly:
    # a subset would let a removed version linger in REQUIRED_CHECKS and stall
    # the gate on a check that never runs.
    matrix_versions = jobs["python-versions"]["strategy"]["matrix"]["python"]
    required_pythons = [name for name in required_checks if name.startswith("python-")]
    assert required_pythons == [f"python-{version}" for version in matrix_versions]
    test_build = next(
        step for step in jobs["test"]["steps"]
        if step.get("name") == "Build test Docker image"
    )
    assert "PYTHON_VERSION" not in str(test_build["with"].get("build-args", ""))
    pr_job_names = set()
    for job_id, step_job in jobs.items():
        # hardened-image is advisory until a :hardened tag is published, so the
        # release gate does not require it yet.
        if job_id in ("publish-image", "hardened-image"):
            continue
        display = step_job.get("name", job_id)
        versions = step_job.get("strategy", {}).get("matrix", {}).get("python")
        if versions and "${{ matrix.python }}" in display:
            pr_job_names.update(
                display.replace("${{ matrix.python }}", version) for version in versions
            )
        else:
            pr_job_names.add(display)
    assert pr_job_names <= set(required_checks)
    assert "build-and-test" not in required_checks


def test_pr1200_hardened_image_job_validates_and_scans_report_only():
    ci = _load("ci.yml")
    job = ci["jobs"]["hardened-image"]
    builds = [s for s in job["steps"] if s.get("uses", "").startswith("docker/build-push-action@")]
    assert builds and all(b["with"]["file"] == "./Dockerfile.hardened" for b in builds)
    assert all(b["with"].get("load") is True for b in builds)
    assert any("ATLAS_STDIO_MCP_SERVERS=calculator" in b["with"]["build-args"] for b in builds)
    runs = " ".join(s.get("run", "") for s in job["steps"])
    assert "test_pr1200_hardened_image.sh" in runs
    trivies = [s for s in job["steps"] if s.get("uses", "").startswith("aquasecurity/trivy-action@")]
    assert {t["with"]["vuln-type"] for t in trivies} == {"os", "library"}
    # Report-only: scan output stays visible but never fails the job.
    assert all(t["with"]["exit-code"] == "0" for t in trivies)
    # Publishing a :hardened tag is a follow-up; the publish gate must not wait on it.
    assert "hardened-image" not in ci["jobs"]["publish-image"]["needs"]


def test_hardened_dockerfile_is_distroless_and_pinned():
    path = Path(__file__).resolve().parents[2] / "Dockerfile.hardened"
    if not path.exists():
        pytest.skip("Dockerfile.hardened not present (test image does not COPY top-level Dockerfiles)")
    text = path.read_text(encoding="utf-8")
    assert 'ARG ATLAS_STDIO_MCP_SERVERS=""' in text
    final = text[text.index("FROM scratch AS runtime"):]
    # No shell exists in the final stage, so any RUN there must be exec-form.
    for line in final.splitlines():
        if line.startswith("RUN "):
            assert line.startswith("RUN ["), line
    assert "USER 10001:10001" in final
    assert 'CMD ["python", "main.py"]' in final
    assert 'CMD ["python", "-c", "import os, urllib.request' in final
    for line in text.splitlines():
        if line.startswith("FROM ") and " AS " in line and "scratch" not in line:
            assert "@sha256:" in line, line
