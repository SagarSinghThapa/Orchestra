import asyncio
import hashlib
import io
import json
import os
import shutil
import tarfile
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Dict, Optional, Set, Tuple

import httpx
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logging import scrub_secrets
from app.developer.errors import DependencyError, TimeoutError, ValidationError
from app.developer.mcp.utils.sandbox import resolve_safe_path
from app.developer.url_validation import (
    parse_canonical_github_url,
    validate_git_ref,
    validate_github_redirect_url,
)
from app.models.project_repository import ProjectRepository, RepositoryImportStatus

BINARY_EXTENSIONS: Set[str] = {
    ".exe", ".dll", ".so", ".dylib", ".bin", ".zip", ".tar", ".gz", ".7z", ".rar",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".tiff",
    ".pdf", ".docx", ".xlsx", ".pptx", ".woff", ".woff2", ".ttf", ".eot",
    ".mp3", ".mp4", ".wav", ".avi", ".mov", ".pyc", ".pyo", ".class", ".o", ".a",
    ".db", ".sqlite", ".sqlite3", ".whl", ".jar",
}

EXCLUDED_DIRS: Set[str] = {
    ".git", ".hg", ".svn", "node_modules", ".venv", "venv", "env",
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".next", "dist", "build", "target", ".tox", ".eggs",
    ".ssh", ".aws", ".gnupg", ".azure", ".kube",
}

SAFE_ENV_EXAMPLES: Set[str] = {".env.example", ".env.sample", ".env.template"}

SECRET_EXTENSIONS: Set[str] = {".pem", ".key", ".pfx", ".p12", ".pkcs12", ".jks", ".keystore"}

BLOCKED_FILENAMES: Set[str] = {
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
    "credentials.json", "secrets.json", "authorized_keys", "known_hosts",
}


class RepositoryConflictError(Exception):
    """Raised when an active import/sync already holds a valid lease."""


class RepositoryIngestionService:
    """
    Secure, cross-worker-safe public GitHub repository archive ingestion service.
    Uses bounded httpx streaming + member-by-member tarfile validation (zero extractall,
    zero git clone, zero code execution) and immutable commit-SHA snapshot directories.
    """

    def __init__(
        self,
        db: Session,
        snapshots_base_dir: Optional[str | Path] = None,
        http_client_factory: Optional[Callable[[], httpx.AsyncClient]] = None,
    ):
        self.db = db
        base = snapshots_base_dir or getattr(settings, "repo_snapshots_base_dir", "repo_snapshots")
        self.snapshots_base = Path(base).resolve()
        self.snapshots_base.mkdir(parents=True, exist_ok=True)
        self.http_client_factory = http_client_factory

    def _create_http_client(self) -> httpx.AsyncClient:
        if self.http_client_factory is not None:
            return self.http_client_factory()
        timeout = httpx.Timeout(
            connect=getattr(settings, "repo_http_connect_timeout_s", 5.0),
            read=getattr(settings, "repo_http_read_timeout_s", 20.0),
            write=10.0,
            pool=5.0,
        )
        return httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=False,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": "Orchestra-Repository-Intelligence/1.0",
            },
        )

    async def _bounded_get(self, client: httpx.AsyncClient, url: str) -> httpx.Response:
        """Executes GET with manual redirect validation (max 3 hops, allowlisted HTTPS only)."""
        current_url = validate_github_redirect_url(url)
        for _ in range(4):
            resp = await client.get(current_url)
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("Location")
                if not loc:
                    raise DependencyError("GitHub redirect missing Location header.")
                current_url = validate_github_redirect_url(loc)
                continue
            return resp
        raise DependencyError("Too many redirects from GitHub.")

    async def _resolve_github_commit(
        self,
        owner: str,
        name: str,
        branch: Optional[str],
    ) -> Tuple[str, str, str]:
        """Returns (default_branch, resolved_ref, immutable_40hex_commit_sha)."""
        async with self._create_http_client() as client:
            meta_resp = await self._bounded_get(client, f"https://api.github.com/repos/{owner}/{name}")
            if meta_resp.status_code == 404:
                raise ValidationError(f"Public GitHub repository '{owner}/{name}' was not found.")
            if meta_resp.status_code in (401, 403, 429):
                raise DependencyError(f"GitHub API rate-limited or forbidden (HTTP {meta_resp.status_code}).")
            if meta_resp.status_code >= 400:
                raise DependencyError(f"GitHub metadata lookup failed (HTTP {meta_resp.status_code}).")

            meta_json = meta_resp.json()
            if meta_json.get("private") is True:
                raise ValidationError("Only public GitHub repositories are supported.")
            default_branch = str(meta_json.get("default_branch") or "main")
            target_ref = branch or default_branch

            commit_resp = await self._bounded_get(
                client, f"https://api.github.com/repos/{owner}/{name}/commits/{target_ref}"
            )
            if commit_resp.status_code == 404:
                raise ValidationError(f"Branch or ref '{target_ref}' not found in '{owner}/{name}'.")
            if commit_resp.status_code in (401, 403, 429):
                raise DependencyError(f"GitHub commit lookup rate-limited (HTTP {commit_resp.status_code}).")
            if commit_resp.status_code >= 400:
                raise DependencyError(f"GitHub commit lookup failed (HTTP {commit_resp.status_code}).")

            sha = str(commit_resp.json().get("sha") or "").strip().lower()
            if len(sha) != 40 or not all(c in "0123456789abcdef" for c in sha):
                raise DependencyError("GitHub returned an invalid commit SHA.")
            return default_branch, target_ref, sha

    async def _download_archive_bytes(self, owner: str, name: str, commit_sha: str) -> bytes:
        max_compressed = getattr(settings, "repo_max_compressed_bytes", 25 * 1024 * 1024)
        url = f"https://codeload.github.com/{owner}/{name}/tar.gz/{commit_sha}"
        async with self._create_http_client() as client:
            current_url = validate_github_redirect_url(url)
            for _ in range(4):
                async with client.stream("GET", current_url) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308):
                        loc = resp.headers.get("Location")
                        if not loc:
                            raise DependencyError("GitHub archive redirect missing Location header.")
                        current_url = validate_github_redirect_url(loc)
                        continue
                    if resp.status_code == 404:
                        raise ValidationError(f"Archive for commit '{commit_sha}' not found.")
                    if resp.status_code in (401, 403, 429):
                        raise DependencyError(f"GitHub archive download blocked/rate-limited (HTTP {resp.status_code}).")
                    if resp.status_code >= 400:
                        raise DependencyError(f"GitHub archive download failed (HTTP {resp.status_code}).")

                    content_len = resp.headers.get("Content-Length")
                    if content_len and content_len.isdigit() and int(content_len) > max_compressed:
                        raise ValidationError(
                            f"Repository archive exceeds compressed size limit ({max_compressed} bytes)."
                        )

                    buf = io.BytesIO()
                    total = 0
                    async for chunk in resp.aiter_bytes(chunk_size=65536):
                        total += len(chunk)
                        if total > max_compressed:
                            raise ValidationError(
                                f"Repository archive exceeds compressed size limit ({max_compressed} bytes)."
                            )
                        buf.write(chunk)
                    return buf.getvalue()
        raise DependencyError("Too many redirects downloading GitHub archive.")

    def _acquire_lease(
        self,
        project_id: int,
        repo_url: str,
        owner: str,
        name: str,
        selected_ref: Optional[str],
    ) -> Tuple[ProjectRepository, str, int]:
        """
        Atomically creates or acquires the cross-worker import lease with a fencing token.
        Does NOT rely only on status != 'importing' — also blocks active 'indexing' leases
        until import_lock_expires_at elapses.
        """
        lease_owner = uuid.uuid4().hex
        now = datetime.utcnow()
        lease_ttl = timedelta(seconds=getattr(settings, "repo_import_lease_seconds", 120))
        expires_at = now + lease_ttl

        row = (
            self.db.query(ProjectRepository)
            .filter(ProjectRepository.project_id == project_id)
            .first()
        )
        if row is None:
            row = ProjectRepository(
                project_id=project_id,
                repo_url=repo_url,
                owner=owner,
                name=name,
                selected_ref=selected_ref,
                status=RepositoryImportStatus.IMPORTING.value,
                import_lock_owner=lease_owner,
                import_lock_expires_at=expires_at,
                fencing_token=1,
            )
            self.db.add(row)
            try:
                self.db.commit()
                self.db.refresh(row)
                return row, lease_owner, row.fencing_token
            except IntegrityError:
                self.db.rollback()
                row = (
                    self.db.query(ProjectRepository)
                    .filter(ProjectRepository.project_id == project_id)
                    .first()
                )
                if row is None:
                    raise

        # Conditional atomic lease takeover (safe across concurrent processes/workers)
        stmt = text(
            """
            UPDATE project_repositories
            SET repo_url = :repo_url,
                owner = :owner,
                name = :name,
                selected_ref = :selected_ref,
                status = :importing_status,
                error_message = NULL,
                import_lock_owner = :lease_owner,
                import_lock_expires_at = :expires_at,
                fencing_token = fencing_token + 1,
                updated_at = :now
            WHERE project_id = :project_id
              AND (
                  import_lock_owner IS NULL
                  OR import_lock_expires_at IS NULL
                  OR import_lock_expires_at < :now
              )
            """
        )
        res = self.db.execute(
            stmt,
            {
                "repo_url": repo_url,
                "owner": owner,
                "name": name,
                "selected_ref": selected_ref,
                "importing_status": RepositoryImportStatus.IMPORTING.value,
                "lease_owner": lease_owner,
                "expires_at": expires_at,
                "now": now,
                "project_id": project_id,
            },
        )
        self.db.commit()
        if res.rowcount == 0:
            raise RepositoryConflictError(
                "A repository import or synchronization is already active for this project."
            )

        self.db.refresh(row)
        return row, lease_owner, row.fencing_token

    def _assert_lease_held(self, project_id: int, lease_owner: str, fencing_token: int) -> ProjectRepository:
        row = (
            self.db.query(ProjectRepository)
            .filter(
                ProjectRepository.project_id == project_id,
                ProjectRepository.import_lock_owner == lease_owner,
                ProjectRepository.fencing_token == fencing_token,
            )
            .first()
        )
        if row is None:
            raise RepositoryConflictError("Lost repository import lease (stale worker fenced).")
        return row

    def _release_lease_failed(
        self,
        project_id: int,
        lease_owner: str,
        fencing_token: int,
        error_msg: str,
    ) -> None:
        clean_err = scrub_secrets(error_msg)[:1000]
        self.db.execute(
            text(
                """
                UPDATE project_repositories
                SET status = :failed_status,
                    error_message = :err,
                    pending_commit_sha = NULL,
                    reserved_bytes = 0,
                    import_lock_owner = NULL,
                    import_lock_expires_at = NULL,
                    updated_at = :now
                WHERE project_id = :project_id
                  AND import_lock_owner = :lease_owner
                  AND fencing_token = :fencing_token
                """
            ),
            {
                "failed_status": RepositoryImportStatus.FAILED.value,
                "err": clean_err,
                "now": datetime.utcnow(),
                "project_id": project_id,
                "lease_owner": lease_owner,
                "fencing_token": fencing_token,
            },
        )
        self.db.commit()

    def _is_excluded_relative_path(self, rel_posix: str) -> Tuple[bool, str]:
        parts = PurePosixPath(rel_posix).parts
        if not parts:
            return True, "empty"
        for seg in parts[:-1]:
            if seg.lower() in EXCLUDED_DIRS or seg.startswith("."):
                return True, f"excluded_dir:{seg}"
        fname = parts[-1]
        fname_lower = fname.lower()
        if fname_lower in BLOCKED_FILENAMES:
            return True, "blocked_filename"
        if fname_lower.startswith(".env"):
            if fname_lower not in SAFE_ENV_EXAMPLES:
                return True, "env_secret"
        ext = Path(fname_lower).suffix
        if ext in SECRET_EXTENSIONS:
            return True, "secret_ext"
        if ext in BINARY_EXTENSIONS:
            return True, "binary_ext"
        return False, ""

    def _reserve_global_storage_quota(
        self,
        incoming_bytes: int,
        project_id: int,
        lease_owner: str,
        fencing_token: int,
    ) -> None:
        """
        Atomically checks and reserves global storage quota across concurrent imports
        (counting active_total_bytes + reserved_bytes of all other projects).
        """
        quota = getattr(settings, "repo_global_storage_quota_bytes", 500 * 1024 * 1024)
        other_rows = (
            self.db.query(ProjectRepository)
            .filter(ProjectRepository.project_id != project_id)
            .with_for_update()
            .all()
        )
        used_and_reserved = sum(
            max(0, (r.active_total_bytes or 0) + (r.reserved_bytes or 0)) for r in other_rows
        )
        if used_and_reserved + incoming_bytes > quota:
            raise ValidationError(
                f"Global repository snapshot storage quota exceeded ({used_and_reserved + incoming_bytes} > {quota} bytes)."
            )
        upd = self.db.execute(
            text(
                """
                UPDATE project_repositories
                SET reserved_bytes = :incoming_bytes,
                    updated_at = :now
                WHERE project_id = :project_id
                  AND import_lock_owner = :lease_owner
                  AND fencing_token = :fencing_token
                """
            ),
            {
                "incoming_bytes": incoming_bytes,
                "now": datetime.utcnow(),
                "project_id": project_id,
                "lease_owner": lease_owner,
                "fencing_token": fencing_token,
            },
        )
        self.db.commit()
        if upd.rowcount == 0:
            raise RepositoryConflictError("Lost lease while reserving global storage quota.")

    def _extract_and_index_tarball(
        self,
        archive_bytes: bytes,
        staging_dir: Path,
        commit_sha: str,
        deadline: float,
    ) -> Dict[str, Any]:
        max_decompressed = getattr(settings, "repo_max_decompressed_bytes", 50 * 1024 * 1024)
        max_members = getattr(settings, "repo_max_archive_members", 5000)
        max_files = getattr(settings, "repo_max_file_count", 1000)
        max_file_bytes = getattr(settings, "repo_max_file_bytes", 512 * 1024)

        total_members = 0
        total_decompressed_bytes = 0
        accepted_files = 0
        accepted_bytes = 0
        excluded_count = 0
        seen_casefolded_paths: Set[str] = set()
        manifest_files: list[Dict[str, Any]] = []

        staging_dir.mkdir(parents=True, exist_ok=True)

        try:
            with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as tf:
                for member in tf:
                    if time.monotonic() > deadline:
                        raise TimeoutError("Repository archive extraction timed out.")
                    total_members += 1
                    if total_members > max_members:
                        raise ValidationError(f"Archive exceeds maximum member limit ({max_members}).")

                    # Reject symlinks, hard links, devices, FIFOs, special files
                    if member.issym() or member.islnk() or member.isdev() or member.ischr() or member.isblk() or member.isfifo():
                        raise ValidationError(f"Unsafe archive link or special file rejected: {member.name}")

                    raw_name = member.name.replace("\\", "/")
                    if not raw_name or raw_name.startswith("/") or "\0" in raw_name:
                        raise ValidationError(f"Unsafe archive member path rejected: {member.name}")

                    posix_parts = PurePosixPath(raw_name).parts
                    if any(p in ("..", "~") or ":" in p for p in posix_parts):
                        raise ValidationError(f"Archive path traversal rejected: {member.name}")

                    # GitHub tarballs wrap everything in a single root directory "<owner>-<repo>-<sha>/"
                    if len(posix_parts) <= 1:
                        continue
                    rel_parts = posix_parts[1:]
                    rel_posix = "/".join(rel_parts)

                    if member.isdir():
                        continue
                    if not member.isreg():
                        raise ValidationError(f"Unsupported archive entry type: {member.name}")

                    if member.size < 0:
                        raise ValidationError(f"Negative member size rejected: {member.name}")

                    total_decompressed_bytes += member.size
                    if total_decompressed_bytes > max_decompressed:
                        raise ValidationError(
                            f"Archive exceeds decompressed byte limit ({max_decompressed} bytes)."
                        )

                    # Duplicate / case-collision detection
                    norm_key = rel_posix.lower()
                    if norm_key in seen_casefolded_paths:
                        raise ValidationError(f"Duplicate or conflicting archive path: {rel_posix}")
                    seen_casefolded_paths.add(norm_key)

                    excluded, _ = self._is_excluded_relative_path(rel_posix)
                    if excluded or member.size > max_file_bytes:
                        excluded_count += 1
                        continue

                    # Safe path containment inside staging_dir (skipping block_sensitive for .env.example)
                    is_safe_example = PurePosixPath(rel_posix).name.lower() in SAFE_ENV_EXAMPLES
                    dest_path = resolve_safe_path(
                        str(staging_dir),
                        rel_posix,
                        block_sensitive=not is_safe_example,
                    )

                    extracted_f = tf.extractfile(member)
                    if extracted_f is None:
                        excluded_count += 1
                        continue

                    raw_content = extracted_f.read(max_file_bytes + 1)
                    if len(raw_content) > max_file_bytes:
                        raise ValidationError(f"Decompressed file exceeded size bound: {rel_posix}")

                    # Null-byte binary guard
                    if b"\x00" in raw_content[:2048]:
                        excluded_count += 1
                        continue

                    # Secret check on example env files
                    if is_safe_example:
                        decoded_preview = raw_content.decode("utf-8", errors="replace")
                        if scrub_secrets(decoded_preview) != decoded_preview:
                            excluded_count += 1
                            continue

                    accepted_files += 1
                    if accepted_files > max_files:
                        raise ValidationError(f"Accepted file count exceeds limit ({max_files}).")
                    accepted_bytes += len(raw_content)

                    dest_path.parent.mkdir(parents=True, exist_ok=True)
                    dest_path.write_bytes(raw_content)

                    text_decoded = raw_content.decode("utf-8", errors="replace")
                    line_count = len(text_decoded.splitlines())
                    manifest_files.append({
                        "path": rel_posix,
                        "size_bytes": len(raw_content),
                        "line_count": line_count,
                        "sha256": hashlib.sha256(raw_content).hexdigest(),
                        "ext": Path(rel_posix).suffix.lower(),
                    })
        except tarfile.TarError as exc:
            raise ValidationError(f"Malformed or corrupted repository archive: {exc}") from exc

        if accepted_files == 0:
            raise ValidationError("Repository archive contained zero inspectable text/source files.")

        manifest = {
            "commit_sha": commit_sha,
            "file_count": accepted_files,
            "total_bytes": accepted_bytes,
            "excluded_count": excluded_count,
            "total_archive_members": total_members,
            "files": manifest_files,
        }
        (staging_dir / ".orchestra_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        return manifest

    async def connect_or_sync(
        self,
        project_id: int,
        repo_url: str,
        branch: Optional[str] = None,
    ) -> ProjectRepository:
        canonical = parse_canonical_github_url(repo_url)
        clean_ref = validate_git_ref(branch)
        total_timeout = getattr(settings, "repo_import_total_timeout_s", 60.0)
        deadline = time.monotonic() + total_timeout

        row, lease_owner, fencing_token = self._acquire_lease(
            project_id=project_id,
            repo_url=canonical.canonical_url,
            owner=canonical.owner,
            name=canonical.name,
            selected_ref=clean_ref,
        )

        staging_dir = self.snapshots_base / ".staging" / f"proj_{project_id}_{uuid.uuid4().hex[:12]}"
        try:
            async with asyncio.timeout(total_timeout):
                # 1. Resolve immutable commit SHA
                default_branch, resolved_ref, commit_sha = await self._resolve_github_commit(
                    canonical.owner, canonical.name, clean_ref
                )

                # Verify lease before updating pending SHA
                self._assert_lease_held(project_id, lease_owner, fencing_token)

                final_snapshot_dir = self.snapshots_base / f"project_{project_id}" / f"sha_{commit_sha}"
                manifest_path = final_snapshot_dir / ".orchestra_manifest.json"

                # Idempotent fast-path if immutable full-commit snapshot already exists intact
                if final_snapshot_dir.is_dir() and manifest_path.is_file():
                    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                    file_count = int(manifest.get("file_count", 0))
                    total_bytes = int(manifest.get("total_bytes", 0))
                else:
                    # 2. Download bounded archive
                    archive_bytes = await self._download_archive_bytes(canonical.owner, canonical.name, commit_sha)

                    # 3. Transition IMPORTING -> INDEXING with fencing verification
                    upd_idx = self.db.execute(
                        text(
                            """
                            UPDATE project_repositories
                            SET status = :indexing_status,
                                default_branch = :default_branch,
                                selected_ref = :selected_ref,
                                pending_commit_sha = :commit_sha,
                                updated_at = :now
                            WHERE project_id = :project_id
                              AND import_lock_owner = :lease_owner
                              AND fencing_token = :fencing_token
                            """
                        ),
                        {
                            "indexing_status": RepositoryImportStatus.INDEXING.value,
                            "default_branch": default_branch,
                            "selected_ref": resolved_ref,
                            "commit_sha": commit_sha,
                            "now": datetime.utcnow(),
                            "project_id": project_id,
                            "lease_owner": lease_owner,
                            "fencing_token": fencing_token,
                        },
                    )
                    self.db.commit()
                    if upd_idx.rowcount == 0:
                        raise RepositoryConflictError("Lost lease before indexing transition.")

                    # 4. Safe member-by-member extraction & deterministic manifest build
                    manifest = self._extract_and_index_tarball(archive_bytes, staging_dir, commit_sha, deadline)
                    file_count = int(manifest["file_count"])
                    total_bytes = int(manifest["total_bytes"])

                    # Atomically reserve global storage quota before publishing
                    self._reserve_global_storage_quota(
                        incoming_bytes=total_bytes,
                        project_id=project_id,
                        lease_owner=lease_owner,
                        fencing_token=fencing_token,
                    )

                    # 5. Fencing check immediately before publishing snapshot directory
                    self._assert_lease_held(project_id, lease_owner, fencing_token)
                    final_snapshot_dir.parent.mkdir(parents=True, exist_ok=True)
                    if final_snapshot_dir.exists():
                        shutil.rmtree(staging_dir, ignore_errors=True)
                    else:
                        os.replace(str(staging_dir), str(final_snapshot_dir))

                # 6. Fencing check and atomic DB pointer update to READY
                now = datetime.utcnow()
                upd_ready = self.db.execute(
                    text(
                        """
                        UPDATE project_repositories
                        SET status = :ready_status,
                            default_branch = :default_branch,
                            selected_ref = :selected_ref,
                            pending_commit_sha = NULL,
                            error_message = NULL,
                            active_commit_sha = :commit_sha,
                            active_snapshot_path = :snapshot_path,
                            active_file_count = :file_count,
                            active_total_bytes = :total_bytes,
                            reserved_bytes = 0,
                            imported_at = COALESCE(imported_at, :now),
                            last_synced_at = :now,
                            import_lock_owner = NULL,
                            import_lock_expires_at = NULL,
                            updated_at = :now
                        WHERE project_id = :project_id
                          AND import_lock_owner = :lease_owner
                          AND fencing_token = :fencing_token
                        """
                    ),
                    {
                        "ready_status": RepositoryImportStatus.READY.value,
                        "default_branch": default_branch,
                        "selected_ref": resolved_ref,
                        "commit_sha": commit_sha,
                        "snapshot_path": str(final_snapshot_dir),
                        "file_count": file_count,
                        "total_bytes": total_bytes,
                        "now": now,
                        "project_id": project_id,
                        "lease_owner": lease_owner,
                        "fencing_token": fencing_token,
                    },
                )
                self.db.commit()
                if upd_ready.rowcount == 0:
                    raise RepositoryConflictError("Lost lease before final READY publication.")

                self.db.refresh(row)
                return row

        except RepositoryConflictError:
            shutil.rmtree(staging_dir, ignore_errors=True)
            raise
        except (TimeoutError, asyncio.TimeoutError) as exc:
            shutil.rmtree(staging_dir, ignore_errors=True)
            self._release_lease_failed(project_id, lease_owner, fencing_token, "Repository import timed out.")
            raise TimeoutError("Repository import timed out.") from exc
        except Exception as exc:
            shutil.rmtree(staging_dir, ignore_errors=True)
            self._release_lease_failed(project_id, lease_owner, fencing_token, str(exc))
            raise

    def get_repository(self, project_id: int) -> Optional[ProjectRepository]:
        return (
            self.db.query(ProjectRepository)
            .filter(ProjectRepository.project_id == project_id)
            .first()
        )

    def disconnect_repository(self, project_id: int) -> bool:
        row = self.get_repository(project_id)
        if row is None:
            return False
        now = datetime.utcnow()
        if (
            row.import_lock_owner
            and row.import_lock_expires_at
            and row.import_lock_expires_at >= now
        ):
            raise RepositoryConflictError("Cannot disconnect while an active import holds the lease.")
        if (
            (row.active_analysis_count or 0) > 0
            and (row.active_analysis_expires_at is None or row.active_analysis_expires_at >= now)
        ):
            raise RepositoryConflictError("Cannot disconnect while an active repository analysis is in progress.")

        project_dir = self.snapshots_base / f"project_{project_id}"
        self.db.delete(row)
        self.db.commit()
        if project_dir.is_dir():
            shutil.rmtree(project_dir, ignore_errors=True)
        return True

    @contextmanager
    def active_snapshot_lease(self, project_id: int):
        """
        Increments active_analysis_count while a read-only analysis inspects the snapshot
        so disconnect/cleanup cannot delete it mid-flight.
        """
        row = self.get_repository(project_id)
        if row is None or not row.is_ready or not row.active_snapshot_path:
            yield None
            return

        snapshot_path = Path(row.active_snapshot_path)
        if not snapshot_path.is_dir():
            yield None
            return

        now = datetime.utcnow()
        expires_at = now + timedelta(seconds=getattr(settings, "repo_import_lease_seconds", 120))
        self.db.execute(
            text(
                "UPDATE project_repositories "
                "SET active_analysis_count = active_analysis_count + 1, "
                "    active_analysis_expires_at = :exp "
                "WHERE project_id = :pid"
            ),
            {"pid": project_id, "exp": expires_at},
        )
        self.db.commit()
        try:
            yield row
        finally:
            try:
                self.db.execute(
                    text(
                        "UPDATE project_repositories "
                        "SET active_analysis_count = CASE WHEN active_analysis_count > 0 "
                        "THEN active_analysis_count - 1 ELSE 0 END "
                        "WHERE project_id = :pid"
                    ),
                    {"pid": project_id},
                )
                self.db.commit()
            except Exception:
                self.db.rollback()
