#!/usr/bin/env python3
"""Build or verify the MCPB release asset using the official MCPB CLI and uv."""

from __future__ import annotations

import argparse
import datetime as dt
import getpass
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

import _common as c
from verify_distribution import probe, verify_runtime

try:
    import tomllib
except ModuleNotFoundError:
    sys.exit("Python 3.11+ is required to build the MCPB.")

ROOT = c.ROOT
DIST = ROOT / "distribution"
BUILD_INFO = "bundle-build.json"
LAUNCHER = "feedly_mcp_server.py"
BUNDLE_ICON = "assets/logo.png"
ROOT_FILES = (LAUNCHER, "README.md", "LICENSE", "CHANGELOG.md", "pyproject.toml", "requirements.txt")
SCRIPT_FILES = ("_common.py", "set_feedly_token.py", "setup_wizard.py", "setup_claude.py",
                "setup_codex.py", "install_dependencies.py")


def read_version() -> str:
    text = (ROOT / "feedly_mcp" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'^__version__\s*=\s*"([^"]+)"', text, re.M)
    if not match:
        raise ValueError("Cannot read the server version")
    return match[1]


def asset_path(version: str) -> Path:
    return DIST / f"feedly-mcp-{version}.mcpb"


def payload() -> list[str]:
    return sorted([
        *ROOT_FILES, *(f"scripts/{name}" for name in SCRIPT_FILES), "assets/logo.svg", BUNDLE_ICON,
        *(p.relative_to(ROOT).as_posix() for p in (ROOT / "feedly_mcp").glob("*.py")),
    ])


def make_manifest(version: str, project: dict) -> dict:
    return {
        "manifest_version": "0.4",
        "name": "mcp-feedly",
        "display_name": "Feedly MCP",
        "version": version,
        "description": "Read, search and organize Feedly with automatic token renewal.",
        "author": {"name": "mcp-feedly contributors"},
        "icon": BUNDLE_ICON,
        "license": "GPL-3.0-only",
        "server": {
            "type": "uv",
            "entry_point": LAUNCHER,
            "mcp_config": {
                "command": "uv",
                "args": ["run", "--directory", "${__dirname}", "python", "-B", LAUNCHER,
                         "--transport", "stdio"],
            },
        },
        "compatibility": {"runtimes": {"python": project["requires-python"]}},
    }


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def assemble(stage: Path, version: str) -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    requirements = [
        line.strip() for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    if requirements != project["dependencies"]:
        raise ValueError("requirements.txt and pyproject.toml differ")
    for name in payload():
        target = stage / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, target)
    write_json(stage / "manifest.json", make_manifest(version, project))
    hashes = {name: sha256((stage / name).read_bytes()) for name in [*payload(), "manifest.json"]}
    write_json(stage / BUILD_INFO, {
        "version": version,
        "manifest_version": "0.4",
        "built_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "target": "mcpb-uv",
        "files": hashes,
    })


def checked_asset(path: Path, version: str, extracted: Path | None = None) -> str:
    """Check all archive members against the intended source and return the asset digest."""
    asset = path.read_bytes()
    names = set(payload())
    expected_files = names | {"manifest.json", BUILD_INFO}
    secrets = {
        value for key in (*c.TOKEN_VARS, "FEEDLY_CLIENT_SECRET", "MCP_BEARER_TOKEN")
        for value in (os.environ.get(key, ""), c.get_user_env(key)) if len(value) >= 16
    }
    local_names = {getpass.getuser(), Path.home().name} - {""}
    local_patterns = [r"C:[\\/]Users[\\/]", r"/Users/[a-z]", re.escape(str(ROOT))]
    local_patterns.extend(re.escape(name) for name in local_names)
    leak = re.compile("|".join(local_patterns + [r"[A-Za-z0-9_.-]{150,}"]), re.I)
    with zipfile.ZipFile(io.BytesIO(asset)) as archive:
        members = archive.namelist()
        if len(members) != len(expected_files) or set(members) != expected_files:
            raise ValueError("Unexpected or duplicate archive members")
        metadata = json.loads(archive.read(BUILD_INFO))
        project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        if metadata["version"] != version or json.loads(archive.read("manifest.json")) != make_manifest(version, project):
            raise ValueError("MCPB manifest or version does not match the source")
        expected_hashes = expected_files - {BUILD_INFO}
        if set(metadata["files"]) != expected_hashes:
            raise ValueError("Build metadata does not cover the expected files")
        for name in expected_files:
            data = archive.read(name)
            if name == BUNDLE_ICON:
                if not data.startswith(b"\x89PNG\r\n\x1a\n"):
                    raise ValueError(f"Invalid MCPB icon: {name}")
            elif leak.search(data.decode("utf-8")):
                raise ValueError(f"Sensitive data check failed: {name}")
            if any(secret.encode("utf-8") in data for secret in secrets):
                raise ValueError(f"Sensitive data check failed: {name}")
            if name in expected_hashes and metadata["files"][name] != sha256(data):
                raise ValueError(f"Bundle hash mismatch: {name}")
            if name in names and data != (ROOT / name).read_bytes():
                raise ValueError(f"Bundle is stale; source changed: {name}")
        if extracted is not None:
            archive.extractall(extracted)
    return sha256(asset)


def install_output(candidate: Path, target: Path) -> None:
    DIST.mkdir(exist_ok=True)
    obsolete = []
    for path in DIST.iterdir():
        if path == target:
            continue
        if not path.is_file() or path.is_symlink() or not (
            path.name in {"README.txt", "VERIFICATION.json"}
            or re.fullmatch(r"feedly-mcp-.*\.(?:mcpb|zip(?:\.sha256)?)", path.name)
        ):
            raise ValueError(f"Unexpected entry in distribution/: {path.name}")
        obsolete.append(path)
    os.replace(candidate, target)
    for path in obsolete:
        path.unlink()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify-only", action="store_true", help="verify the existing bundle")
    parser.add_argument("--skip-clean-install", action="store_true", help="reuse the build Python for local probes")
    parser.add_argument("--keep-staging", action="store_true", help="keep temporary build files for debugging")
    args = parser.parse_args(argv)
    local_cli = c.VENV_DIR / "mcpb-tools" / "node_modules" / ".bin"
    mcpb = shutil.which("mcpb") or shutil.which("mcpb", path=str(local_cli))
    uv = shutil.which("uv") or shutil.which("uv", path=str(Path(sys.executable).parent))
    if not mcpb or (not uv and not args.skip_clean_install):
        parser.error("Install the official mcpb CLI and uv on PATH")

    work = Path(tempfile.mkdtemp(prefix=".mcpb-build-", dir=ROOT))
    try:
        version = read_version()
        target = asset_path(version)
        candidate = target
        if not args.verify_only:
            stage = work / "package"
            assemble(stage, version)
            subprocess.run([mcpb, "validate", str(stage)], check=True)
            candidate = work / target.name
            subprocess.run([mcpb, "pack", str(stage), str(candidate)], check=True)

        extracted = work / "extracted"
        digest = checked_asset(candidate, version, extracted)
        subprocess.run([mcpb, "validate", str(extracted)], check=True)
        stdio = probe(extracted, uv if not args.skip_clean_install else None, work)
        verify_runtime(extracted, stdio, version, work)
        if not args.verify_only:
            install_output(candidate, target)
        print(f"MCPB verified: {target.name} (SHA-256 {digest})", flush=True)
        return 0
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
        print(f"MCPB build failed: {exc}", file=sys.stderr)
        return 1
    finally:
        if args.keep_staging:
            print(f"Staging: {work}")
        else:
            shutil.rmtree(work)


if __name__ == "__main__":
    sys.exit(main())
