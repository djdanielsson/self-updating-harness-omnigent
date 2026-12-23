import json
import os
import stat
import subprocess
import unittest
from base64 import b64decode
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from harness2.provision import execute, make_parser
from harness2.schema import Unauthorized
from harness2.store import Store


class ProvisioningTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = Store(f"sqlite:///{self.root / 'state.sqlite3'}")
        self.addCleanup(self.store.close)
        self.catalog = self.root / "catalog.json"
        self.catalog.write_text(json.dumps({"app.lint": ["trusted-check", "--lint"]}))
        self.session = "sess_OmnigentAuthenticationScope"

    def args(self, command, backend, *options):
        args = [command, backend, "--session", self.session]
        if backend == "podman":
            args.extend(["--bindings-dir", str(self.root / "bindings")])
        else:
            args.extend(["--namespace", "omnigent-runners"])
        if command == "provision":
            args.extend(["--project", "test-project"])
        if command != "release":
            args.extend(
                [
                    "--catalog",
                    str(self.catalog),
                    "--controller-url",
                    "https://controller.example.invalid/",
                    "--model-base-url",
                    "https://inference.example.invalid/v1",
                    "--model",
                    "fixture",
                    "--model-secret",
                    "inference-secret",
                ]
            )
        return make_parser().parse_args([*args, *options])

    def test_podman_files_rotation_and_release(self):
        first = execute(
            self.args("provision", "podman", "--clean", "--frozen"), self.store
        )
        directory = Path(first["binding_directory"])
        token = (directory / "session.token").read_text().strip()
        self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
        for file in directory.iterdir():
            self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)
        self.assertNotIn(token, json.dumps(first))
        self.assertIn(
            "inference-secret,type=env,target=H2_API_KEY", first["podman_args"]
        )
        self.assertEqual(
            json.loads((directory / "checks.json").read_text()),
            json.loads(self.catalog.read_text()),
        )
        self.assertEqual(self.store.inspect(token)["session_id"], self.session)
        self.assertEqual(first["mode"], "clean")
        self.assertTrue(first["frozen"])

        replaced = execute(
            self.args("replace", "podman", "--expect-generation", "1"), self.store
        )
        new_directory = Path(replaced["binding_directory"])
        self.assertFalse(directory.exists())
        with self.assertRaises(Unauthorized):
            self.store.inspect(token)
        replacement = (new_directory / "session.token").read_text().strip()
        self.assertEqual(self.store.inspect(replacement)["digest"], first["digest"])
        revoked = execute(self.args("release", "podman"), self.store)
        execute(self.args("release", "podman"), self.store)
        self.assertIsNone(revoked["grant_expires_at"])
        self.assertFalse(new_directory.exists())
        with self.assertRaises(Unauthorized):
            self.store.inspect(replacement)

    def test_k3s_secret_is_sent_only_to_kubectl_stdin(self):
        with patch(
            "harness2.provision.subprocess.run",
            return_value=subprocess.CompletedProcess([], 0),
        ) as run:
            report = execute(
                self.args("provision", "k3s", "--model-secret-key", "provider-key"),
                self.store,
            )
            command = run.call_args.args[0]
            credentials = json.loads(run.call_args.kwargs["input"])
            execute(self.args("release", "k3s"), self.store)
            delete = run.call_args.args[0]
        self.assertEqual(command[-3:], ["create", "-f", "-"])
        self.assertEqual(
            delete[-4:],
            ["delete", "secret", report["secret_name"], "--ignore-not-found=true"],
        )
        self.assertEqual(credentials["metadata"]["namespace"], "omnigent-runners")
        self.assertTrue(credentials["immutable"])
        token = b64decode(credentials["data"]["session.token"]).decode().strip()
        self.assertNotIn(token, json.dumps(report))
        self.assertNotIn(token, repr(command))
        pod = report["job_patch"]["spec"]["template"]["spec"]
        container = pod["containers"][0]
        self.assertTrue(container["volumeMounts"][0]["readOnly"])
        self.assertEqual(
            container["env"][-1]["valueFrom"]["secretKeyRef"],
            {
                "name": "inference-secret",
                "key": "provider-key",
            },
        )

    def test_dry_run_does_not_deliver_or_access_store(self):
        with patch("harness2.provision.subprocess.run") as kubectl:
            podman = execute(self.args("provision", "podman", "--dry-run"), None)
            k3s = execute(
                self.args("replace", "k3s", "--dry-run", "--expect-generation", "3"),
                None,
            )
            kubectl.assert_not_called()
        self.assertFalse(Path(podman["binding_directory"]).exists())
        self.assertEqual(k3s["runner_generation"], 4)

    def test_failed_k3s_delivery_revokes_unusable_grant(self):
        with (
            patch(
                "harness2.provision.subprocess.run",
                return_value=subprocess.CompletedProcess([], 1),
            ) as run,
            self.assertRaisesRegex(RuntimeError, "Kubernetes rejected"),
        ):
            execute(self.args("provision", "k3s"), self.store)
        payload = json.loads(run.call_args.kwargs["input"])
        token = b64decode(payload["data"]["session.token"]).decode().strip()
        self.assertIsNone(self.store.show(self.session)["grant_expires_at"])
        with self.assertRaises(Unauthorized):
            self.store.inspect(token)

    def test_replacement_catalog_mismatch_keeps_current_grant(self):
        report = execute(self.args("provision", "podman"), self.store)
        original = Path(report["binding_directory"]) / "session.token"
        self.catalog.write_text("{}")
        with self.assertRaisesRegex(ValueError, "bound check IDs"):
            execute(self.args("replace", "podman"), self.store)
        self.assertTrue(os.path.exists(original))
        self.assertEqual(
            self.store.inspect(original.read_text().strip())["runner_generation"], 1
        )
