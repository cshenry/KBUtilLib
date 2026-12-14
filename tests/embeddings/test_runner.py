import errno
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import numpy as np
import pytest

from kbutillib.domains.ai.embeddings import EmbeddingRequest, EmbeddingSet, runner
from kbutillib.domains.ai.embeddings import __main__ as cli
from kbutillib.domains.ai.embeddings import runtime

_GOOD_SET = Path(__file__).resolve().parents[1] / "fixtures/embedding_set_v1/good"

_FAKE = """
import copy
import json
import os
import resource
import runpy
import sys
from pathlib import Path
from types import ModuleType

sys.path[:0] = json.loads(sys.argv.pop(1))

import numpy as np
from kbutillib.domains.ai.embeddings import EmbeddingSet, MODEL_REGISTRY
from kbutillib.domains.ai.embeddings.backends import genslm_esmc

marker, receipt, template, behavior = sys.argv[1:5]
os.environ["FAKE_EMBEDDING_RUNTIME"] = marker
sys.argv = sys.argv[5:]
genslm_esmc._read_core_pattern = lambda: '|synthetic' if behavior == 'piped_child' else 'core'
assert 'torch' not in sys.modules and 'transformers' not in sys.modules

def compute(sequences, *, models, modality, _source_kind, _out_dir, device, **kwargs):
    key, = models
    spec = MODEL_REGISTRY[key]
    assert 'torch' not in sys.modules and 'transformers' not in sys.modules
    env = dict(os.environ)
    marker = env.pop("FAKE_EMBEDDING_RUNTIME")
    env.pop('LC_CTYPE', None)  # Python locale coercion, after exec.
    home = Path(env["HF_HOME"])
    if spec.distribution == 'serve_only':
        assert not any(home.iterdir())
        hub = home / "hub"
        hub.mkdir()
        (hub / "version.txt").write_text("synthetic")
    with Path(receipt).open('a') as log:
        log.write(json.dumps(dict(
            marker=marker, key=key, env=env, cwd=os.getcwd(), device=device,
            core=resource.getrlimit(resource.RLIMIT_CORE),
            dumpable=genslm_esmc._get_dumpable(), home_mode=home.stat().st_mode & 0o777,
        )) + '\\n')
    if behavior == 'fail' and marker == 'second':
        print('synthetic failure ' + env['HF_HUB_CACHE'], file=sys.stderr)
        raise RuntimeError('child computation failed')
    if behavior == 'private_fail' and spec.distribution == 'serve_only':
        print('PRIVATE_RAW_STDERR', file=sys.stderr)
        raise genslm_esmc.PrivateModelError(spec, 'staging', 'PRIVATE_RAW_REASON')
    manifest = json.loads(Path(template).read_text())
    metadata = manifest['models']['first']
    metadata.update(key=key, distribution=spec.distribution, skipped={}, truncated={},
                    n_embedded=len(sequences), n_truncated=0, n_skipped=0)
    manifest.update(models={key: metadata}, n_sequences=len(sequences),
                    modality=modality, source_kind=_source_kind)
    ids = tuple(sequences)
    if behavior == 'misaligned':
        ids = tuple(reversed(ids))
    EmbeddingSet.write(_out_dir, manifest, ids, {key: np.ones((len(ids), 2), dtype='<f4')})

fake_driver = ModuleType('kbutillib.domains.ai.embeddings.driver')
fake_driver.compute_embeddings = compute
sys.modules[fake_driver.__name__] = fake_driver
runpy.run_module('kbutillib.domains.ai.embeddings', run_name='__main__')
"""


@pytest.fixture
def launch(tmp_path, monkeypatch):
    public = tmp_path / "public"
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    receipt = tmp_path / "receipt.jsonl"
    template = _GOOD_SET / "manifest.json"
    real_popen = subprocess.Popen
    monkeypatch.setattr(runner, "check_runtime", lambda *_: ())
    monkeypatch.setattr(runner.genslm_esmc, "_read_core_pattern", lambda: "core")
    monkeypatch.setenv("HF_TOKEN", "synthetic-parent-credential")
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "3,5")
    monkeypatch.setenv("KBDL_EMBEDDING_TORCH_THREADS", "2")

    def run(models, behavior="", *, out_dir=tmp_path / "out", **options):
        runtimes = {"science": sys.executable, "esmc": sys.executable, "genslm_esmc": sys.executable}
        markers = {"esm2_8m": "first", "esmc_300m": "second", "genslm_esmc_300m": "second"}

        def popen(command, **kwargs):
            assert command[0] == sys.executable
            path = Path(command[command.index("--request") + 1])
            request = json.loads(path.read_text())["request"]
            marker = markers[request["models"][0]]
            return real_popen(
                [command[0], "-c", _FAKE, json.dumps([path for path in sys.path if Path(path).is_absolute()]),
                 marker, str(receipt), str(template), behavior, *command[2:]],
                **kwargs,
            )

        monkeypatch.setattr(runner.subprocess, "Popen", popen)
        request = EmbeddingRequest((" b ", "a"), ("AA", "CC"), models, "protein", source_kind="genome")
        return runner.run_compute_embeddings(request, out_dir, runtimes=runtimes, cache_dir=public,
                                             **options)

    return run, public, private, receipt


def test_runtime_split_and_merge(launch, tmp_path):
    run, public, _, receipt = launch
    unused = tmp_path / "unused-ledger"
    result = run(("esm2_8m", "esmc_300m"), gpu_ledger_dir=unused)
    assert result.ids == (" b ", "a")
    assert result.manifest["source_kind"] == "genome"
    assert result.vectors("esmc_300m").shape == (2, 2)
    assert result.vectors("esm2_8m").shape == (2, 2)
    children = [json.loads(line) for line in receipt.read_text().splitlines()]
    assert [child["marker"] for child in children] == ["first", "second"]
    assert children[0]["env"]["HF_HOME"] != children[1]["env"]["HF_HOME"]
    assert not unused.exists()
    for child in children:
        env = child["env"]
        assert env == {
            **{name: os.environ[name] for name in ("PATH", "LANG") if name in os.environ},
            "CUDA_VISIBLE_DEVICES": "3,5",
            "HF_HOME": str(Path(child["cwd"]) / "home"),
            "HF_MODULES_CACHE": str(Path(child["cwd"]) / "modules"),
            "HF_HUB_CACHE": str(public / "hf-hub"),
            "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "PYTHONNOUSERSITE": "1",
            "OMP_NUM_THREADS": "2", "MKL_NUM_THREADS": "2", "KBDL_EMBEDDING_TORCH_THREADS": "2",
        }
        assert child["core"] == [0, 0]


def test_private_cache_and_crash_controls(launch):
    run, public, private, receipt = launch
    result = run(("esm2_8m", "genslm_esmc_300m"), private_cache_dir=private)
    first, second = [json.loads(line) for line in receipt.read_text().splitlines()]
    assert first["env"]["HF_HUB_CACHE"] == str(public / "hf-hub")
    assert second["env"]["HF_HUB_CACHE"] == str(private / "hf-hub")
    modules = private / "modules" / "genslm_esmc"
    assert second["env"]["HF_MODULES_CACHE"] == second["cwd"] == str(modules)
    assert modules.stat().st_mode & 0o777 == 0o700
    assert Path(second["env"]["HF_HOME"]).parent == private / "hf-home"
    assert second["env"]["KBDL_EMBEDDING_CHILD"] == "1"
    assert "HF_TOKEN" not in second["env"]
    assert second["core"] == [0, 0]
    assert second["dumpable"] == 0
    assert result.manifest["visibility"] == "private"


def test_piped_core_pattern_refuses_before_spawn(launch, monkeypatch, tmp_path):
    run, _, private, receipt = launch
    monkeypatch.setattr(runner.genslm_esmc, "_read_core_pattern", lambda: "|synthetic")
    with pytest.raises(runner.genslm_esmc.PrivateModelError) as error:
        run(("genslm_esmc_300m",), private_cache_dir=private)
    assert error.value.details["category"] == "crash_policy"
    assert not receipt.exists()
    assert not (tmp_path / "out").exists()


def test_failed_public_child_is_atomic_and_redacted(launch, tmp_path):
    run, public, _, _ = launch
    with pytest.raises(RuntimeError, match=r"(?s)esmc failed for esmc_300m.*synthetic failure <public-root>") as error:
        run(("esm2_8m", "esmc_300m"), behavior="fail")
    assert str(public) not in str(error.value)
    assert not (tmp_path / "out").exists()


def test_private_child_only_forwards_structured_error(launch, tmp_path):
    run, _, private, _ = launch
    with pytest.raises(RuntimeError, match=r'"category": "staging"') as error:
        run(("genslm_esmc_300m",), private_cache_dir=private, behavior="private_fail")
    assert "PRIVATE_RAW" not in str(error.value)
    assert str(private) not in str(error.value)
    assert not (tmp_path / "out").exists()


def test_misaligned_part_is_not_published(launch, tmp_path):
    run, *_ = launch
    with pytest.raises(ValueError, match="mismatched part"):
        run(("esm2_8m",), behavior="misaligned")
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("value", [{"python": sys.executable}, "python -u", "/bin/sh"])
def test_reject_invalid_interpreter(tmp_path, value):
    request = EmbeddingRequest(("id",), ("A",), ("esm2_8m",), "protein")
    with pytest.raises(ValueError, match="runtime science"):
        runner.run_compute_embeddings(request, tmp_path / "out", runtimes={"science": value}, cache_dir=tmp_path)


def test_check_runtime_reports_each_unmet_requirement(monkeypatch, capsys):
    monkeypatch.setattr(runtime, "version", lambda _: "0")
    assert cli.main(["check-runtime", "--models", "esmc_300m"]) == 1
    assert "requires transformers" in capsys.readouterr().out


def test_check_runtime_caches_by_interpreter_model_and_version(monkeypatch):
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 1, stdout="missing package")

    runtime._probe.cache_clear()
    monkeypatch.setattr(runtime.subprocess, "run", run)
    try:
        assert runtime.check_runtime(sys.executable, "esmc_300m") == ("missing package",)
        runtime.check_runtime(sys.executable, "esmc_300m")
        runtime.check_runtime(sys.executable, "esm2_8m")
        monkeypatch.setattr(runtime, "__version__", "synthetic")
        runtime.check_runtime(sys.executable, "esmc_300m")
        assert len(calls) == 3
    finally:
        runtime._probe.cache_clear()


def test_child_independently_refuses_piped_core_pattern(launch):
    run, _, private, receipt = launch
    with pytest.raises(RuntimeError, match=r'"category": "crash_policy"'):
        run(("genslm_esmc_300m",), private_cache_dir=private, behavior="piped_child")
    assert not receipt.exists()


def test_gpu_admission_pins_child_and_cleans_up_on_failure(launch, monkeypatch, tmp_path):
    from kbutillib.domains.ai.embeddings import gpu_ledger

    run, _, _, receipt = launch
    monkeypatch.setattr(gpu_ledger, "_free_memory", lambda: {"GPU-first": 40, "GPU-second": 80})
    ledger = tmp_path / "ledger"
    with pytest.raises(RuntimeError, match="esmc failed"):
        run(("esm2_8m", "esmc_300m"), behavior="fail", gpu_budget_gib=80, gpu_ledger_dir=ledger)
    assert [json.loads(line)["device"] for line in receipt.read_text().splitlines()] == ["cuda:1", "cuda:1"]
    assert json.loads((ledger / "ledger.json").read_text()) == []


@pytest.mark.parametrize("patch", [
    {"schema_version": 2}, {"ids": ["duplicate", "duplicate"]},
    {"sequences": ["A"]}, {"layers": {"esm2_8m": 0}}, {"device": "cuda:-1"},
])
def test_versioned_request_validation_in_runner_and_cli(tmp_path, patch):
    document = dict(schema_version=1, ids=["a", "b"], sequences=["A", "C"],
                    models=["esm2_8m"], modality="protein")
    document.update(patch)
    out = tmp_path / "out"
    with pytest.raises(ValueError):
        runner.run_compute_embeddings(document, out, runtimes={}, cache_dir=tmp_path)
    path = tmp_path / "request.json"
    path.write_text(json.dumps(document))
    assert cli.main(["compute", "--request", str(path), "--out", str(out)]) == 1
    assert not out.exists()


@pytest.fixture
def mapped_paths():
    maps = Path("/proc/self/maps")
    if not maps.is_file():
        pytest.skip("requires Linux /proc/self/maps")

    def read():
        return {
            Path(fields[5].removesuffix(" (deleted)"))
            for line in maps.read_text().splitlines()
            if len(fields := line.split(maxsplit=5)) == 6 and fields[5].startswith("/")
        }

    return read


@pytest.fixture
def refuse_removal_of_mapped_directory(monkeypatch, mapped_paths):
    rmdir = os.rmdir

    def checked_rmdir(path, *, dir_fd=None):
        directory = Path(os.fsdecode(path))
        if dir_fd is not None:
            directory = Path(os.readlink(f"/proc/self/fd/{dir_fd}")) / directory
        if any(member.is_relative_to(directory.resolve()) for member in mapped_paths()):
            raise OSError(errno.ENOTEMPTY, "directory contains a live mapping", path)
        return rmdir(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "rmdir", checked_rmdir)


def assert_no_staging(directory, mapped_paths):
    prefixes = (".embedding-run-", ".embedding-set-")
    assert not any(path.name.startswith(prefixes) for path in directory.iterdir())
    assert not any(
        path.relative_to(directory).parts[0].startswith(prefixes)
        for path in mapped_paths() if path.is_relative_to(directory)
    )


def test_merge_releases_staging_mappings(launch, tmp_path, mapped_paths, refuse_removal_of_mapped_directory):
    run, *_ = launch
    with run(("esm2_8m", "esmc_300m")) as result:
        assert result.ids == (" b ", "a")
        for key in result.manifest["models"]:
            np.testing.assert_array_equal(result.vectors(key), np.ones((2, 2)))
        assert_no_staging(tmp_path, mapped_paths)


def test_misaligned_part_releases_mapping(launch, tmp_path, mapped_paths, refuse_removal_of_mapped_directory):
    run, *_ = launch
    with pytest.raises(ValueError, match="mismatched part"):
        run(("esm2_8m",), behavior="misaligned")
    assert not (tmp_path / "out").exists()
    assert_no_staging(tmp_path, mapped_paths)


def test_close_releases_mapping_before_owned_cleanup(
    tmp_path, mapped_paths, refuse_removal_of_mapped_directory,
):
    owned = tempfile.TemporaryDirectory(dir=tmp_path)
    directory = Path(owned.name)
    shutil.copytree(_GOOD_SET, directory / "set")
    result = EmbeddingSet.open(directory / "set")
    result._temporary_directory = owned
    view = result.vectors("first")[:1]
    assert view.shape == (1, 2)
    try:
        result.close()
        assert not directory.exists()
        assert not any(member.is_relative_to(directory) for member in mapped_paths())
    finally:
        del view
        owned.cleanup()


def test_write_releases_partially_validated_mappings(
    tmp_path, mapped_paths, refuse_removal_of_mapped_directory,
):
    with EmbeddingSet.open(_GOOD_SET) as source:
        matrices = {key: source.vectors(key) for key in source.manifest["models"]}
        matrices["second"] = np.full((3, 3), np.nan, dtype="<f4")
        with pytest.raises(ValueError, match="non-finite embedded row"):
            EmbeddingSet.write(tmp_path / "invalid", source.manifest, source.ids, matrices)
    assert not (tmp_path / "invalid").exists()
    assert_no_staging(tmp_path, mapped_paths)


def test_merge_on_nfs(launch):
    directory = os.environ.get("KBU_EMBEDDINGS_NFS_CHECK_DIR")
    if not directory or not Path(directory).is_dir():
        pytest.skip("KBU_EMBEDDINGS_NFS_CHECK_DIR must name an existing directory")
    run, *_ = launch
    with tempfile.TemporaryDirectory(dir=directory) as work:
        out = Path(work) / "out"
        with run(("esm2_8m", "esmc_300m"), out_dir=out) as result:
            assert result.ids == (" b ", "a")
            for key in result.manifest["models"]:
                np.testing.assert_array_equal(result.vectors(key), np.ones((2, 2)))
        assert set(Path(work).iterdir()) == {out}


def test_consecutive_private_runs(launch, tmp_path):
    run, _, private, receipt = launch
    for index in range(2):
        with run(("genslm_esmc_300m",), private_cache_dir=private, out_dir=tmp_path / str(index)):
            pass
    children = [json.loads(line) for line in receipt.read_text().splitlines()]
    homes = [Path(child["env"]["HF_HOME"]) for child in children]
    assert len(set(homes)) == 2
    assert all(child["home_mode"] == 0o700 for child in children)
    assert all(home.parent == private / "hf-home" and not home.exists() for home in homes)
    assert homes[0].parent.stat().st_mode & 0o777 == 0o700


def test_private_run_leaves_other_homes_alone(launch):
    run, _, private, _ = launch
    (private / "hf-home").mkdir(mode=0o700)
    markers = [private / "hf-home-empty" / "marker", private / "hf-home" / "sibling" / "marker"]
    for marker in markers:
        marker.parent.mkdir(mode=0o700)
        marker.write_text("untouched")
    with run(("genslm_esmc_300m",), private_cache_dir=private):
        pass
    assert all(marker.read_text() == "untouched" for marker in markers)
    assert set((private / "hf-home").iterdir()) == {markers[1].parent}


def test_private_home_removed_after_child_failure(launch):
    run, _, private, receipt = launch
    with pytest.raises(RuntimeError, match=r'"category": "staging"'):
        run(("genslm_esmc_300m",), private_cache_dir=private, behavior="private_fail")
    child = json.loads(receipt.read_text())
    home = Path(child["env"]["HF_HOME"])
    assert home.parent == private / "hf-home"
    assert child["home_mode"] == 0o700
    assert not home.exists()


def test_private_home_removed_after_parent_refusal(launch, monkeypatch):
    run, _, private, receipt = launch
    # Refuse at the second crash-policy check, after child setup.
    patterns = iter(("core", "|synthetic"))
    monkeypatch.setattr(runner.genslm_esmc, "_read_core_pattern", lambda: next(patterns))
    with pytest.raises(runner.genslm_esmc.PrivateModelError) as error:
        run(("genslm_esmc_300m",), private_cache_dir=private)
    assert error.value.details["category"] == "crash_policy"
    assert not list((private / "hf-home").iterdir())
    assert not receipt.exists()


def test_private_home_verification_is_structured(launch, monkeypatch):
    run, _, private, receipt = launch
    check = runner.PrivateCacheGuard.check

    def refuse_fresh_home(guard, path):
        if path.parent == private / "hf-home":
            raise PermissionError(path)
        return check(guard, path)

    monkeypatch.setattr(runner.PrivateCacheGuard, "check", refuse_fresh_home)
    with pytest.raises(runner.genslm_esmc.PrivateModelError) as error:
        run(("genslm_esmc_300m",), private_cache_dir=private)
    assert error.value.details["category"] == "private_cache"
    assert str(private) not in str(error.value)
    assert not receipt.exists()
    assert not list((private / "hf-home").iterdir())
