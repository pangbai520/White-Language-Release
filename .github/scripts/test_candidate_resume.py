"""Check the candidate's rolling snapshot and strict resume conditions."""
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile


SCRIPTS = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("candidate_resume", SCRIPTS / "candidate-resume.py")
candidate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(candidate)


class Candidate(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="white-candidate-test-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.progress = self.root / ".candidate-bootstrap"
        self.progress.mkdir()
        self.source = self.root / "source_repo"
        self.source.mkdir()
        self.git("init", "-b", "main")
        self.git("config", "user.name", "CI test")
        self.git("config", "user.email", "ci@example.invalid")
        self.git("config", "core.autocrlf", "false")
        self.seed = self.tree("seed")
        self.stage = self.tree("stage")
        self.target = self.tree("target")
        self.identity = dict(kind="candidate-stage2", seed_tag="v0.3.7", seed_commit=self.seed,
                             seed_asset="sha256:" + "a" * 64, platform="linux-x64", toolchain="b" * 64,
                             run_id="10", target=self.target)

    def git(self, *args):
        return subprocess.run(["git", "-c", "commit.gpgsign=false", *args], cwd=self.source,
                              check=True, capture_output=True, text=True).stdout.strip()

    def tree(self, text):
        (self.source / "std").mkdir(exist_ok=True)
        (self.source / "src").mkdir(exist_ok=True)
        (self.source / "std" / "seed.wl").write_bytes((text + "\n").encode())
        (self.source / "src" / "wlc.wl").write_bytes((text + "\n").encode())
        self.git("add", "--", "std", "src")
        self.git("commit", "-m", text)
        return self.git("rev-parse", "HEAD")

    def package(self, directory, text):
        (directory / "bin").mkdir(parents=True)
        (directory / "std").mkdir()
        header = bytearray(64)
        header[:6] = b"\x7fELF\x02\x01"
        header[18] = 62
        (directory / "bin" / "wlc").write_bytes(header)
        (directory / "std" / "seed.wl").write_bytes((text + "\n").encode())
        return directory

    def metadata(self, commit, **overrides):
        return dict(self.identity, schema=1, commit=commit,
                    version="0.0.0-candidate." + self.target[:12]) | overrides

    def artifact(self, package, metadata):
        snapshot = self.root / candidate.ARCHIVE
        candidate.resume.snapshot(package, snapshot, metadata)
        archive = self.root / "artifact.zip"
        with zipfile.ZipFile(archive, "w") as outer:
            outer.write(snapshot, candidate.ARCHIVE)
        item = dict(digest="sha256:" + candidate.checkpoint.digest(archive))
        return archive, item

    def test_failed_hop_preserves_previous_stage_two(self):
        live = self.package(self.root / "build_1234567", "stage")
        candidate.remember(self.progress, live, self.metadata(self.stage))
        old = candidate.latest(self.progress)
        (live / "std" / "seed.wl").write_bytes(b"failed attempt\n")
        (live / "bin" / "wlc").unlink()
        with self.assertRaises(OSError):
            candidate.remember(self.progress, live, self.metadata(self.target))
        self.assertEqual(candidate.latest(self.progress), old)
        self.assertEqual((old / "std" / "seed.wl").read_bytes(), b"stage\n")
        new = self.package(self.root / "build_2345678", "target")
        candidate.remember(self.progress, new, self.metadata(self.target))
        self.assertEqual(candidate.read_json(candidate.latest(self.progress) / "build.json")["commit"], self.target)
        self.assertFalse(old.exists())

    def test_resume_requires_matching_hashes_and_ancestry(self):
        package = self.package(self.root / "package", "stage")
        manifest = self.metadata(self.stage)
        candidate.resume.write_manifest(package, manifest)
        self.assertEqual(candidate.check_package(package, self.source, self.identity, "10")["commit"], self.stage)
        for overrides in (dict(platform="linux-arm64"), dict(toolchain="c" * 64), dict(seed_tag="v0.3.6"),
                          dict(seed_commit=self.stage), dict(seed_asset="sha256:" + "d" * 64)):
            with self.assertRaisesRegex(ValueError, "does not match"):
                candidate.check_package(package, self.source, self.identity | overrides, "10")
        with self.assertRaisesRegex(ValueError, "source run"):
            candidate.check_package(package, self.source, self.identity, "9")
        candidate.resume.write_manifest(package, self.metadata(self.seed))
        with self.assertRaisesRegex(ValueError, "not in the requested bootstrap history"):
            candidate.check_package(package, self.source, self.identity, "10")
        candidate.resume.write_manifest(package, manifest)
        (package / "std" / "seed.wl").write_bytes(b"edited\n")
        with self.assertRaisesRegex(ValueError, "recorded SHA-256"):
            candidate.check_package(package, self.source, self.identity, "10")
        candidate.resume.write_manifest(package, manifest)
        with self.assertRaisesRegex(ValueError, "differs from its source"):
            candidate.check_package(package, self.source, self.identity, "10")

    def test_exact_target_restore_is_ready_for_fixed_point(self):
        package = self.package(self.root / "package", "target")
        old_archive, item = self.artifact(package, self.metadata(self.target))
        (self.root / "release_pkg" / "runtime").mkdir(parents=True)
        env = dict(GITHUB_REPOSITORY="owner/release", GITHUB_ENV=str(self.root / "env"),
                   GITHUB_STEP_SUMMARY=str(self.root / "summary"))
        with patch.dict(os.environ, env), patch.object(candidate, "get_artifact", return_value=item), \
                patch.object(candidate, "download_artifact", side_effect=lambda repo, item, path: shutil.copyfile(old_archive, path)), \
                patch.object(candidate.workspace, "attach") as attach:
            candidate.restore(self.root, self.progress, dict(self.identity, run_id="11"), "10")
        attach.assert_called_once_with(self.root, self.root / "boot_env")
        self.assertEqual((self.root / "env").read_text(), f"SOURCE_BASE_COMMIT={self.target}\n")
        for part in ("boot_env", "release_pkg"):
            self.assertTrue((self.root / part / "bin" / "wlc").is_file())
            self.assertEqual((self.root / part / "std" / "seed.wl").read_bytes(), b"target\n")
        self.assertEqual(candidate.read_json(candidate.latest(self.progress) / "build.json")["run_id"], "11")

    def test_checkpoint_from_diverged_history_is_rejected(self):
        self.git("checkout", "--detach", self.seed)
        other = self.tree("other")
        package = self.package(self.root / "package", "other")
        candidate.resume.write_manifest(package, self.metadata(other))
        with self.assertRaisesRegex(ValueError, "not in the requested bootstrap history"):
            candidate.check_package(package, self.source, self.identity, "10")

    def test_artifact_rejects_wrong_digest_or_archive_path(self):
        archive = self.root / "artifact.zip"
        with zipfile.ZipFile(archive, "w") as outer:
            outer.writestr("../" + candidate.ARCHIVE, b"not a snapshot")
        dest = self.root / "out"
        dest.mkdir()
        with self.assertRaisesRegex(ValueError, "artifact digest"):
            candidate.unpack_artifact(archive, dest, dict(digest="sha256:" + "0" * 64))
        with self.assertRaisesRegex(ValueError, "must contain only"):
            candidate.unpack_artifact(archive, dest, dict(digest="sha256:" + candidate.checkpoint.digest(archive)))
        self.assertEqual(list(dest.iterdir()), [])

    def test_only_completed_release_workflow_candidate_artifacts_are_accepted(self):
        workflow = dict(id=100)
        run = dict(id=10, workflow_id=100, path=candidate.FLOW, status="completed",
                   event="workflow_dispatch", head_repository=dict(full_name="owner/release"))
        item = dict(id=20, name="candidate-bootstrap-linux-x64", expired=False, size_in_bytes=200,
                    digest="sha256:" + "a" * 64, workflow_run=dict(id=10))
        assets = dict(artifacts=[item])
        with patch.object(candidate, "api", side_effect=[workflow, run, assets]):
            self.assertEqual(candidate.get_artifact("owner/release", "10", "linux-x64"), item)
        with patch.object(candidate, "api", side_effect=[workflow, dict(run, workflow_id=101)]):
            with self.assertRaisesRegex(ValueError, "not a completed manual release workflow"):
                candidate.get_artifact("owner/release", "10", "linux-x64")
        with patch.object(candidate, "api", side_effect=[workflow, run, dict(artifacts=[])]):
            with self.assertRaisesRegex(ValueError, "no unique unexpired"):
                candidate.get_artifact("owner/release", "10", "linux-x64")

    def test_toolchain_identity_checks_actual_files(self):
        tools = self.root / "tools"
        tools.mkdir()
        linker = tools / "ld.lld"
        linker.write_bytes(b"toolchain")
        identity = candidate.toolchain_id(tools)
        linker.write_bytes(b"new-toolchain")
        self.assertNotEqual(candidate.toolchain_id(tools), identity)


if __name__ == "__main__":
    unittest.main()
