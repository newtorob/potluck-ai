"""Hash-verified installer for pinned official upstream llama.cpp split binaries.

Downloads ONLY exact pinned release archives matching split-engine.json (release,
commit, rpcProtocol) over HTTPS from github.com/ggml-org/llama.cpp, verifies exact
SHA-256 digests before extraction, extracts only the executables, shared libraries
and LICENSE into a private staging directory (rejecting path traversal and unsafe
links), and atomically swaps the bundle into ~/.potluck/split-engine.

Patched locally-built bundles (e.g. carrying ctx-checkpoints-device) are preserved
unless force=True is passed explicitly.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import logging
import os
from pathlib import Path
import platform
import shutil
import stat
import sys
import tarfile
import tempfile
from urllib.parse import urlparse
import zipfile

import httpx

from .split_native import PIN, SplitError, binary, installed_engine_dir

logger = logging.getLogger(__name__)

RELEASE_TAG = "b12830"
RELEASE_COMMIT = "f16e79da8921a6ad8e6499a68b27d109c5716a0a"
RELEASE_BASE = f"https://github.com/ggml-org/llama.cpp/releases/download/{RELEASE_TAG}/"
ALLOWED_HOSTS = frozenset({
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
})
MAX_ARCHIVE_BYTES = 512 * 1024 * 1024  # 512 MiB cap per archive
MAX_EXTRACTED_FILE_BYTES = 512 * 1024 * 1024
MAX_EXTRACTED_FILES = 128


@dataclass(frozen=True)
class ReleaseAsset:
    filename: str
    sha256: str
    archive_format: str  # "zip" | "tar.gz"

    @property
    def url(self) -> str:
        return RELEASE_BASE + self.filename


# Exact GitHub release digests for ggml-org/llama.cpp b12830 (RPC protocol 10.0.2).
# Keyed by (os_name, arch, backend) -> tuple of archives to extract in order.
PINNED_RELEASES: dict[tuple[str, str, str], tuple[ReleaseAsset, ...]] = {
    ("windows", "x64", "vulkan"): (
        ReleaseAsset(
            "llama-b12830-bin-win-vulkan-x64.zip",
            "933d0c91c7882bb5e3c407b486c1ec974ae893d4e6b67fd4e51d441ccd97d526",
            "zip",
        ),
    ),
    ("windows", "x64", "cuda"): (
        ReleaseAsset(
            "llama-b12830-bin-win-cuda-12.4-x64.zip",
            "10d3f7ceedde694540369e907f9bfc7f66f87878a20a31c04579662a6dcf588b",
            "zip",
        ),
        ReleaseAsset(
            "cudart-llama-bin-win-cuda-12.4-x64.zip",
            "8c79a9b226de4b3cacfd1f83d24f962d0773be79f1e7b75c6af4ded7e32ae1d6",
            "zip",
        ),
    ),
    ("windows", "x64", "cpu"): (
        ReleaseAsset(
            "llama-b12830-bin-win-cpu-x64.zip",
            "eb9ea342e17ee79242c6fdef08458657fc4b443c5bf7294fd3e03274c3f9f546",
            "zip",
        ),
    ),
    ("darwin", "arm64", "metal"): (
        ReleaseAsset(
            "llama-b12830-bin-macos-arm64.tar.gz",
            "9197a0fcfdd0709055dda34f1dc8269e2b8dbf0e49343ce5f36326a849ef7ccd",
            "tar.gz",
        ),
    ),
    ("linux", "x64", "vulkan"): (
        ReleaseAsset(
            "llama-b12830-bin-ubuntu-vulkan-x64.tar.gz",
            "0d4224c9a3f9dba30144b4b170f9c778250073eccf730ee509601875fba78ff0",
            "tar.gz",
        ),
    ),
    ("linux", "x64", "cuda"): (
        ReleaseAsset(
            "llama-b12830-bin-ubuntu-cuda-12.8-x64.tar.gz",
            "3b2f4055c95f5b17752ef438c43c271c14f5f9e31110ee9e40d239ca26f47d96",
            "tar.gz",
        ),
        ReleaseAsset(
            "cudart-llama-b12830-bin-ubuntu-cuda-12.8-x64.tar.gz",
            "7f953fa011a7e261432f30dd5e93a42198cc4a4393a080ed9d72705053b2b1f0",
            "tar.gz",
        ),
    ),
}


def normalize_platform(system: str | None = None, machine: str | None = None) -> tuple[str, str]:
    raw_sys = (system or platform.system()).strip().lower()
    if raw_sys.startswith("win"):
        os_name = "windows"
    elif raw_sys == "darwin":
        os_name = "darwin"
    elif raw_sys == "linux":
        os_name = "linux"
    else:
        os_name = raw_sys

    raw_arch = (machine or platform.machine()).strip().lower()
    if raw_arch in ("amd64", "x86_64", "x64"):
        arch = "x64"
    elif raw_arch in ("arm64", "aarch64"):
        arch = "arm64"
    else:
        arch = raw_arch
    return os_name, arch


def has_nvidia_gpu() -> bool:
    return bool(shutil.which("nvidia-smi") or Path("/dev/nvidia0").exists())


def resolve_release(
    backend: str = "auto",
    *,
    system: str | None = None,
    machine: str | None = None,
    nvidia_present: bool | None = None,
) -> tuple[str, tuple[ReleaseAsset, ...]]:
    """Choose the pinned official release assets for this platform and backend."""
    if PIN.get("commit") != RELEASE_COMMIT:
        raise SplitError(
            "Pinned split engine commit does not match the upstream release catalog. Build locally with scripts/build-split-engine.py.",
            500,
            code="split_engine_install_unsupported",
        )
    os_name, arch = normalize_platform(system, machine)
    chosen = backend.strip().lower()
    if chosen == "auto":
        if os_name == "darwin" and arch == "arm64":
            chosen = "metal"
        elif os_name == "windows" and arch == "x64":
            chosen = "vulkan"
        elif os_name == "linux" and arch == "x64":
            use_cuda = has_nvidia_gpu() if nvidia_present is None else nvidia_present
            chosen = "cuda" if use_cuda else "vulkan"
        else:
            raise SplitError(
                f"No prebuilt split engine release is pinned for {os_name}/{arch}. Build from source with scripts/build-split-engine.py.",
                400,
                code="split_engine_install_unsupported",
            )
    assets = PINNED_RELEASES.get((os_name, arch, chosen))
    if not assets:
        supported = sorted({b for (o, a, b) in PINNED_RELEASES if (o, a) == (os_name, arch)})
        hint = f" Supported backends on {os_name}/{arch}: {', '.join(supported)}." if supported else ""
        raise SplitError(
            f"No prebuilt '{chosen}' split engine is pinned for {os_name}/{arch}.{hint}",
            400,
            code="split_engine_install_unsupported",
        )
    return chosen, assets


def _is_safe_member_name(name: str) -> bool:
    if not name or "\x00" in name:
        return False
    normalized = name.replace("\\", "/")
    if normalized.startswith("/") or normalized.startswith("../"):
        return False
    parts = [p for p in normalized.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        return False
    if ":" in parts[0]:
        return False
    return True


def _target_name_for_entry(basename: str, *, is_windows: bool) -> str | None:
    """Map an archive member basename to its flattened bundle name, or None to skip."""
    lower = basename.lower()
    if lower in ("license", "license.txt", "license.md"):
        return "LICENSE"
    if is_windows:
        if lower == "llama-server.exe":
            return "llama-server.exe"
        if lower in ("ggml-rpc-server.exe", "rpc-server.exe"):
            return "rpc-server.exe"
        if lower.endswith(".dll"):
            return basename
        return None
    if basename == "llama-server":
        return "llama-server"
    if basename in ("ggml-rpc-server", "rpc-server"):
        return "rpc-server"
    if lower.endswith(".dylib") or lower.endswith(".metallib") or lower.endswith(".so") or ".so." in lower:
        return basename
    return None


def _verify_sha256(path: Path, expected_sha256: str) -> None:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            digest.update(chunk)
    actual = digest.hexdigest()
    if actual != expected_sha256:
        raise SplitError(
            f"Downloaded split engine archive failed SHA-256 verification (expected {expected_sha256[:12]}..., got {actual[:12]}...).",
            502,
            code="split_engine_hash_mismatch",
        )


def _download_asset(asset: ReleaseAsset, dest: Path, client: httpx.Client) -> None:
    parsed = urlparse(asset.url)
    if parsed.scheme != "https" or parsed.hostname not in ALLOWED_HOSTS:
        raise SplitError("Refusing split engine download from an untrusted host.", 400)
    digest = hashlib.sha256()
    total = 0
    try:
        with client.stream("GET", asset.url, follow_redirects=True) as response:
            final_host = urlparse(str(response.url)).hostname
            if response.url.scheme != "https" or final_host not in ALLOWED_HOSTS:
                raise SplitError("Split engine download redirected to an untrusted host.", 502)
            if response.status_code != 200:
                raise SplitError(
                    f"Could not download {asset.filename} (HTTP {response.status_code}).",
                    502,
                    code="split_engine_download_failed",
                )
            with dest.open("wb") as out:
                for chunk in response.iter_bytes(chunk_size=262144):
                    total += len(chunk)
                    if total > MAX_ARCHIVE_BYTES:
                        raise SplitError("Split engine archive exceeded maximum allowed size.", 502)
                    digest.update(chunk)
                    out.write(chunk)
    except SplitError:
        raise
    except httpx.HTTPError as exc:
        raise SplitError(
            f"Network error downloading {asset.filename}: {type(exc).__name__}.",
            502,
            code="split_engine_download_failed",
        ) from None
    actual = digest.hexdigest()
    if actual != asset.sha256:
        raise SplitError(
            f"Downloaded {asset.filename} failed SHA-256 verification.",
            502,
            code="split_engine_hash_mismatch",
        )


def _extract_zip(archive_path: Path, stage: Path, *, is_windows: bool) -> int:
    extracted = 0
    with zipfile.ZipFile(archive_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            if not _is_safe_member_name(info.filename):
                raise SplitError("Split engine archive contained an unsafe path.", 502)
            # Reject symlinks encoded in unix external_attr.
            mode = (info.external_attr >> 16) & 0xFFFF
            if stat.S_ISLNK(mode):
                raise SplitError("Split engine zip archive contained an unsupported symlink.", 502)
            if info.file_size > MAX_EXTRACTED_FILE_BYTES:
                raise SplitError("Split engine archive contained an oversized file.", 502)
            basename = info.filename.replace("\\", "/").rsplit("/", 1)[-1]
            target_name = _target_name_for_entry(basename, is_windows=is_windows)
            if not target_name:
                continue
            extracted += 1
            if extracted > MAX_EXTRACTED_FILES:
                raise SplitError("Split engine archive contained too many files.", 502)
            dest = stage / target_name
            with zf.open(info, "r") as src, dest.open("wb") as out:
                shutil.copyfileobj(src, out, length=262144)
    return extracted


def _extract_targz(archive_path: Path, stage: Path, *, is_windows: bool) -> int:
    extracted = 0
    deferred_symlinks: list[tuple[str, str]] = []
    with tarfile.open(archive_path, "r:gz") as tf:
        for member in tf.getmembers():
            if member.isdir():
                continue
            if not _is_safe_member_name(member.name):
                raise SplitError("Split engine archive contained an unsafe path.", 502)
            basename = member.name.replace("\\", "/").rsplit("/", 1)[-1]
            target_name = _target_name_for_entry(basename, is_windows=is_windows)
            if not target_name:
                continue
            if member.issym():
                # Allow only same-directory relative shared-library symlinks (e.g. libllama.so -> libllama.so.0).
                link = member.linkname
                if (
                    is_windows
                    or not link
                    or "/" in link
                    or "\\" in link
                    or link in (".", "..")
                    or _target_name_for_entry(link, is_windows=False) is None
                ):
                    raise SplitError("Split engine archive contained an unsafe symlink.", 502)
                deferred_symlinks.append((target_name, link))
                continue
            if not member.isfile():
                continue
            if member.size > MAX_EXTRACTED_FILE_BYTES:
                raise SplitError("Split engine archive contained an oversized file.", 502)
            extracted += 1
            if extracted > MAX_EXTRACTED_FILES:
                raise SplitError("Split engine archive contained too many files.", 502)
            src = tf.extractfile(member)
            if src is None:
                continue
            dest = stage / target_name
            with src, dest.open("wb") as out:
                shutil.copyfileobj(src, out, length=262144)
            if target_name in ("llama-server", "rpc-server"):
                os.chmod(dest, 0o755)
    for link_name, link_target in deferred_symlinks:
        link_path = stage / link_name
        if not (stage / link_target).exists():
            continue
        if link_path.exists() or link_path.is_symlink():
            link_path.unlink()
        os.symlink(link_target, link_path)
    return extracted


def extract_verified_archives(
    archive_paths: list[tuple[ReleaseAsset, Path]],
    stage: Path,
    *,
    is_windows: bool,
) -> None:
    """Verify SHA-256 and extract required split engine binaries into stage."""
    for asset, archive_path in archive_paths:
        _verify_sha256(archive_path, asset.sha256)
        if asset.archive_format == "zip":
            _extract_zip(archive_path, stage, is_windows=is_windows)
        elif asset.archive_format == "tar.gz":
            _extract_targz(archive_path, stage, is_windows=is_windows)
        else:
            raise SplitError(f"Unsupported archive format: {asset.archive_format}", 500)

    suffix = ".exe" if is_windows else ""
    for name in ("llama-server", "rpc-server"):
        exe = stage / (name + suffix)
        if not exe.is_file():
            raise SplitError(
                f"Downloaded split engine archive was missing {name + suffix}.",
                502,
                code="split_engine_incomplete",
            )
        if not is_windows:
            os.chmod(exe, 0o755)


def install_pinned_engine(
    backend: str = "auto",
    *,
    force: bool = False,
    target_dir: Path | None = None,
    system: str | None = None,
    machine: str | None = None,
    client_factory=None,
) -> dict:
    """Download, hash-verify, and install the pinned official b12830 split engine."""
    os_name, arch = normalize_platform(system, machine)
    is_windows = os_name == "windows"
    chosen_backend, assets = resolve_release(backend, system=system, machine=machine)
    dest = target_dir or installed_engine_dir()

    # Check existing installation before downloading.
    manifest_path = dest / "manifest.json"
    if manifest_path.is_file():
        try:
            existing = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing = None
        if isinstance(existing, dict) and existing.get("commit") == PIN["commit"]:
            has_both = all((dest / (n + (".exe" if is_windows else ""))).is_file() for n in ("llama-server", "rpc-server"))
            if has_both and not force:
                existing_features = existing.get("features") or []
                if "ctx-checkpoints-device" in existing_features and existing.get("backend") == chosen_backend:
                    return {
                        "status": "already_installed",
                        "path": str(dest),
                        "backend": existing["backend"],
                        "commit": existing["commit"],
                        "release": existing.get("release", RELEASE_TAG),
                        "rpcProtocol": existing.get("rpcProtocol", PIN["rpcProtocol"]),
                        "features": existing_features,
                        "source": existing.get("source", "local-build"),
                    }
                if existing.get("backend") == chosen_backend:
                    return {
                        "status": "already_installed",
                        "path": str(dest),
                        "backend": existing["backend"],
                        "commit": existing["commit"],
                        "release": existing.get("release", RELEASE_TAG),
                        "rpcProtocol": existing.get("rpcProtocol", PIN["rpcProtocol"]),
                        "features": existing_features,
                        "source": existing.get("source", "upstream-release"),
                    }

    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="potluck-split-dl-", dir=str(dest.parent)) as tmp:
        tmp_path = Path(tmp)
        dl_dir = tmp_path / "downloads"
        stage = tmp_path / "stage"
        dl_dir.mkdir()
        stage.mkdir()

        timeout = httpx.Timeout(120.0, connect=15.0)
        factory = client_factory or (lambda: httpx.Client(timeout=timeout, trust_env=True))
        downloaded: list[tuple[ReleaseAsset, Path]] = []
        with factory() as client:
            for asset in assets:
                archive_path = dl_dir / asset.filename
                logger.info("split_engine_downloading asset=%s backend=%s", asset.filename, chosen_backend)
                _download_asset(asset, archive_path, client)
                downloaded.append((asset, archive_path))

        extract_verified_archives(downloaded, stage, is_windows=is_windows)
        if not (stage / "LICENSE").is_file():
            (stage / "LICENSE").write_text(
                f"llama.cpp {RELEASE_TAG} ({RELEASE_COMMIT}) — MIT License\n",
                encoding="utf-8",
            )
        manifest = {
            "schemaVersion": PIN["schemaVersion"],
            "protocol": PIN["protocol"],
            "rpcProtocol": PIN["rpcProtocol"],
            "release": RELEASE_TAG,
            "repository": PIN["repository"],
            "commit": PIN["commit"],
            "backend": chosen_backend,
            "features": [],
            "source": "upstream-release",
            "assets": [{"filename": a.filename, "sha256": a.sha256} for a in assets],
        }
        (stage / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

        # Atomic-style directory swap in dest.parent.
        backup = tmp_path / "previous"
        moved_old = False
        try:
            if dest.exists():
                shutil.move(str(dest), str(backup))
                moved_old = True
            shutil.move(str(stage), str(dest))
        except Exception:
            if moved_old and not dest.exists() and backup.exists():
                shutil.move(str(backup), str(dest))
            raise

    logger.info(
        "split_engine_installed backend=%s release=%s commit=%s path=%s",
        chosen_backend,
        RELEASE_TAG,
        PIN["commit"][:12],
        dest,
    )
    return {
        "status": "installed",
        "path": str(dest),
        "backend": chosen_backend,
        "commit": PIN["commit"],
        "release": RELEASE_TAG,
        "rpcProtocol": PIN["rpcProtocol"],
        "features": [],
        "source": "upstream-release",
    }
