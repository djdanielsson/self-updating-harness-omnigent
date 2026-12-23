"""Deliver a session's Harness² binding through a trusted Omnigent provisioner."""

import argparse
import json
import os
import re
import stat
import subprocess
from base64 import b64encode
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path, PurePosixPath

import httpx
from sqlalchemy.exc import SQLAlchemyError

from .config import load_catalog
from .session_api import is_loopback
from .store import Conflict, Store

_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_SECRET_KEY = re.compile(r"[a-zA-Z0-9._-]{1,253}")
_MOUNT = PurePosixPath("/run/harness2-session")
_FILES = ("session.token", "checks.json")
_MAX_CATALOG_BYTES = 900 * 1024


def _credential_name(session_id: str, generation: int) -> str:
    identifier = sha256(session_id.encode("ascii")).hexdigest()[:28]
    return f"h2-{identifier}-g{generation}"


def _endpoint(value: str, label: str, *, allow_insecure: bool = False) -> str:
    try:
        parsed = httpx.URL(value)
    except httpx.InvalidURL:
        raise ValueError(f"invalid {label} URL") from None
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.host
        or parsed.userinfo
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(
            f"{label} URL requires HTTP(S) without credentials, query or fragment"
        )
    if parsed.scheme == "http" and not allow_insecure and not is_loopback(parsed.host):
        raise ValueError(f"{label} URL requires HTTPS outside loopback")
    return str(parsed)


def _runner_env(args: argparse.Namespace) -> dict[str, str]:
    if not args.model.strip() or not args.model.isprintable() or len(args.model) > 256:
        raise ValueError("invalid inference model name")
    env = {
        "H2_URL": _endpoint(
            args.controller_url, "controller", allow_insecure=args.allow_insecure_http
        ),
        "H2_TOKEN_FILE": str(_MOUNT / "session.token"),
        "H2_CATALOG": str(_MOUNT / "checks.json"),
        "H2_BASE_URL": _endpoint(args.model_base_url, "inference"),
        "H2_MODEL": args.model,
        "H2_PROVIDER": args.provider,
    }
    if args.allow_insecure_http:
        env["H2_ALLOW_INSECURE_HTTP"] = "1"
    if args.workspace:
        path = PurePosixPath(args.workspace)
        if (
            not path.is_absolute()
            or ".." in path.parts
            or not args.workspace.isprintable()
        ):
            raise ValueError("runner workspace must be an absolute POSIX path")
        if path.is_relative_to(_MOUNT) or _MOUNT.is_relative_to(path):
            raise ValueError("runner workspace and binding mount must be separate")
        env["H2_WORKSPACE"] = str(path)
    return env


def _private_directory(path: Path, *, create: bool = False) -> None:
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    details = path.lstat()
    if (
        not stat.S_ISDIR(details.st_mode)
        or details.st_uid != os.getuid()
        or details.st_mode & 0o077
    ):
        raise ValueError(
            "binding directory must be owned by the operator with private permissions"
        )


@dataclass(frozen=True)
class PodmanDelivery:
    root: Path
    model_secret: str | None

    def describe(self, name: str, env: dict[str, str]) -> dict:
        path = self.root / name
        arguments = ["--volume", f"{path}:{_MOUNT}:ro,Z"]
        for key, value in env.items():
            arguments.extend(["--env", f"{key}={value}"])
        if self.model_secret:
            arguments.extend(
                ["--secret", f"{self.model_secret},type=env,target=H2_API_KEY"]
            )
        return {"binding_directory": str(path), "podman_args": arguments}

    def deliver(self, name: str, files: dict[str, bytes]) -> None:
        _private_directory(self.root, create=True)
        directory = self.root / name
        directory.mkdir(mode=0o700)
        try:
            for filename, data in files.items():
                descriptor = os.open(
                    directory / filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
                )
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(data)
        except BaseException:
            self.remove(name)
            raise

    def remove(self, name: str) -> None:
        directory = self.root / name
        try:
            _private_directory(self.root)
            _private_directory(directory)
        except FileNotFoundError:
            return
        for filename in _FILES:
            (directory / filename).unlink(missing_ok=True)
        directory.rmdir()


@dataclass(frozen=True)
class KubernetesDelivery:
    namespace: str
    container: str
    model_secret: str | None
    model_secret_key: str

    def describe(self, name: str, env: dict[str, str]) -> dict:
        variables = [{"name": key, "value": value} for key, value in env.items()]
        if self.model_secret:
            variables.append(
                {
                    "name": "H2_API_KEY",
                    "valueFrom": {
                        "secretKeyRef": {
                            "name": self.model_secret,
                            "key": self.model_secret_key,
                        }
                    },
                }
            )
        container = {
            "name": self.container,
            "env": variables,
            "volumeMounts": [
                {"name": "harness2-binding", "mountPath": str(_MOUNT), "readOnly": True}
            ],
        }
        volume = {
            "name": "harness2-binding",
            "secret": {"secretName": name, "defaultMode": 0o444},
        }
        return {
            "namespace": self.namespace,
            "secret_name": name,
            "job_patch": {
                "spec": {
                    "template": {
                        "spec": {"containers": [container], "volumes": [volume]}
                    }
                }
            },
        }

    def _kubectl(self, *arguments: str, data: bytes | None = None) -> None:
        environment = {
            key: value for key, value in os.environ.items() if not key.startswith("H2_")
        }
        try:
            result = subprocess.run(
                [
                    "kubectl",
                    "--request-timeout=15s",
                    "--namespace",
                    self.namespace,
                    *arguments,
                ],
                input=data if data is not None else b"",
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=environment,
                timeout=20,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise RuntimeError(
                "kubectl could not finish the binding Secret operation"
            ) from None
        if result.returncode:
            raise RuntimeError("Kubernetes rejected the binding Secret operation")

    def deliver(self, name: str, files: dict[str, bytes]) -> None:
        secret = {
            "apiVersion": "v1",
            "kind": "Secret",
            "type": "Opaque",
            "immutable": True,
            "metadata": {"name": name, "namespace": self.namespace},
            "data": {
                filename: b64encode(data).decode("ascii")
                for filename, data in files.items()
            },
        }
        self._kubectl("create", "-f", "-", data=json.dumps(secret).encode("utf-8"))

    def remove(self, name: str) -> None:
        self._kubectl("delete", "secret", name, "--ignore-not-found=true")


def _target(args: argparse.Namespace) -> PodmanDelivery | KubernetesDelivery:
    if args.backend == "podman":
        if not args.bindings_dir:
            raise ValueError("Podman requires --bindings-dir")
        if args.namespace or args.container or args.model_secret_key != "api-key":
            raise ValueError(
                "namespace, container and Secret key are Kubernetes options"
            )
        root = args.bindings_dir.absolute()
        if ":" in str(root) or not str(root).isprintable():
            raise ValueError("invalid Podman bindings directory")
        if args.model_secret and not _SECRET_KEY.fullmatch(args.model_secret):
            raise ValueError("invalid Podman model secret name")
        return PodmanDelivery(root, args.model_secret)
    if args.bindings_dir:
        raise ValueError("--bindings-dir is a Podman option")
    namespace, container = args.namespace, args.container or "host"
    if (
        not namespace
        or not _DNS_LABEL.fullmatch(namespace)
        or not _DNS_LABEL.fullmatch(container)
    ):
        raise ValueError("K3s requires a valid --namespace and runner container name")
    if args.model_secret and (
        len(args.model_secret) > 253
        or not all(_DNS_LABEL.fullmatch(part) for part in args.model_secret.split("."))
    ):
        raise ValueError("invalid Kubernetes model Secret name")
    if not _SECRET_KEY.fullmatch(args.model_secret_key):
        raise ValueError("invalid Kubernetes model Secret key")
    return KubernetesDelivery(
        namespace, container, args.model_secret, args.model_secret_key
    )


def _catalog(args: argparse.Namespace) -> tuple[list[str], bytes]:
    if args.catalog is None:
        raise ValueError("provision and replace require --catalog")
    catalog = load_catalog(args.catalog)
    content = (
        json.dumps(catalog, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        + b"\n"
    )
    if len(content) > _MAX_CATALOG_BYTES:
        raise ValueError("catalog exceeds the deployment size limit")
    return sorted(catalog), content


def _binding_info(grant: dict) -> dict:
    return {
        field: grant[field]
        for field in (
            "session_id",
            "project",
            "mode",
            "version",
            "digest",
            "frozen",
            "runner_generation",
            "grant_expires_at",
        )
    }


def _old_generation(snapshot: dict) -> int:
    return snapshot["runner_generation"] - (snapshot["grant_expires_at"] is None)


def execute(args: argparse.Namespace, store: Store | None) -> dict:
    """Issue, rotate, or revoke the capability and return only provider references."""
    if not _SESSION_ID.fullmatch(args.session):
        raise ValueError("invalid Omnigent session ID")
    if store is None and not args.dry_run:
        raise ValueError("binding operations require the trusted store")
    target = _target(args)
    expected = args.expect_generation
    if expected is not None and not 1 <= expected < 2**63 - 1:
        raise ValueError("expected generation must be a positive integer")
    if args.command == "release":
        if args.dry_run:
            if expected is None:
                raise ValueError("release dry run requires --expect-generation")
            return {
                "dry_run": True,
                "session_id": args.session,
                "remove": _credential_name(args.session, expected),
            }
        previous = store.show(args.session)
        generation = previous["runner_generation"]
        if expected is not None and expected != generation:
            raise Conflict("runner generation changed")
        revoked = store.revoke(args.session, expected_generation=generation)
        target.remove(_credential_name(args.session, _old_generation(previous)))
        return _binding_info(revoked)

    checks, content = _catalog(args)
    env = _runner_env(args)
    previous = None
    if args.dry_run:
        if args.command == "replace" and expected is None:
            raise ValueError("replace dry run requires --expect-generation")
        generation = 1 if args.command == "provision" else expected + 1
        return {
            "dry_run": True,
            "session_id": args.session,
            "runner_generation": generation,
            **target.describe(_credential_name(args.session, generation), env),
        }
    if isinstance(target, PodmanDelivery):
        _private_directory(target.root, create=True)
    if args.command == "provision":
        mode = "clean" if args.clean else "saved" if args.version else "project"
        grant = store.new(
            args.project, args.session, checks, mode, args.version, args.frozen
        )
    else:
        previous = store.show(args.session)
        generation = previous["runner_generation"]
        if expected is not None and expected != generation:
            raise Conflict("runner generation changed")
        if previous["allowed_checks"] != checks:
            raise ValueError("replacement catalog must match the bound check IDs")
        grant = store.refresh(args.session, expected_generation=generation)
    generation = grant["runner_generation"]
    name = _credential_name(args.session, generation)
    files = {
        "session.token": (grant.pop("token") + "\n").encode("ascii"),
        "checks.json": content,
    }
    try:
        target.deliver(name, files)
    except (OSError, RuntimeError, ValueError, KeyboardInterrupt):
        try:
            store.revoke(args.session, expected_generation=generation)
        except Conflict:
            pass  # A newer operation owns the current generation.
        raise
    if store.show(args.session)["runner_generation"] != generation:
        target.remove(name)
        raise Conflict("runner generation changed during delivery")
    result = _binding_info(grant) | target.describe(name, env)
    if previous is not None:
        old_name = _credential_name(args.session, _old_generation(previous))
        try:
            target.remove(old_name)
        except (OSError, RuntimeError, ValueError):
            result["cleanup_pending"] = old_name
    return result


def make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="h2-provision", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for action in ("provision", "replace", "release"):
        command = commands.add_parser(action)
        command.add_argument("backend", choices=("podman", "k3s"))
        command.add_argument("--session", required=True)
        command.add_argument("--bindings-dir", type=Path)
        command.add_argument("--namespace")
        command.add_argument("--container")
        command.add_argument("--dry-run", action="store_true")
        command.set_defaults(
            model_secret=None, model_secret_key="api-key", expect_generation=None
        )
        if action != "provision":
            command.add_argument("--expect-generation", type=int)
        if action == "release":
            continue
        command.add_argument("--catalog", type=Path, required=True)
        command.add_argument("--controller-url", required=True)
        command.add_argument("--allow-insecure-http", action="store_true")
        command.add_argument("--model-base-url", required=True)
        command.add_argument("--model", required=True)
        command.add_argument(
            "--provider",
            choices=("chat", "responses", "anthropic", "ollama"),
            default="chat",
        )
        command.add_argument("--model-secret")
        command.add_argument("--model-secret-key", default="api-key")
        command.add_argument("--workspace")
        if action == "provision":
            command.add_argument("--project", required=True)
            command.add_argument("--frozen", action="store_true")
            modes = command.add_mutually_exclusive_group()
            modes.add_argument("--clean", action="store_true")
            modes.add_argument("--version")
    return parser


def main() -> None:
    parser = make_parser()
    args = parser.parse_args()
    try:
        store = None
        if not args.dry_run:
            database = os.environ.get("H2_DATABASE_URL")
            if not database:
                raise ValueError("set H2_DATABASE_URL on the trusted provisioner")
            store = Store(database)
        try:
            result = execute(args, store)
        finally:
            if store is not None:
                store.close()
    except SQLAlchemyError:
        parser.exit(1, "h2-provision: database operation failed\n")
    except KeyboardInterrupt:
        parser.exit(130, "h2-provision: interrupted\n")
    except (ValueError, OSError, RuntimeError) as exc:
        parser.exit(1, f"h2-provision: {exc}\n")
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
