"""Watch service for Advanced Memory."""

import asyncio
import os
import traceback
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from loguru import logger
from pydantic import BaseModel
from rich.console import Console
from watchfiles import awatch
from watchfiles.main import Change, FileChange

from advanced_memory.config import WATCH_STATUS_JSON, AdvancedMemoryConfig
from advanced_memory.models import Project
from advanced_memory.repository import ProjectRepository
from advanced_memory.sync.ignore_patterns import IGNORE_PATTERNS


class WatchEvent(BaseModel):
    timestamp: datetime
    path: str
    action: str  # new, delete, etc
    status: str  # success, error
    checksum: str | None
    error: str | None = None


class WatchServiceState(BaseModel):
    # Service status
    running: bool = False
    start_time: datetime = datetime.now()  # Use directly with Pydantic model
    pid: int = os.getpid()  # Use directly with Pydantic model

    # Stats
    error_count: int = 0
    last_error: datetime | None = None
    last_scan: datetime | None = None

    # File counts
    synced_files: int = 0

    # Recent activity
    recent_events: list[WatchEvent] = []  # Use directly with Pydantic model

    def add_event(
        self,
        path: str,
        action: str,
        status: str,
        checksum: str | None = None,
        error: str | None = None,
    ) -> WatchEvent:
        event = WatchEvent(
            timestamp=datetime.now(),
            path=path,
            action=action,
            status=status,
            checksum=checksum,
            error=error,
        )
        self.recent_events.insert(0, event)
        # Keep only last 50 events to prevent memory accumulation
        self.recent_events = self.recent_events[:50]
        return event

    def record_error(self, error: str) -> None:
        self.error_count += 1
        self.add_event(path="", action="sync", status="error", error=error)
        self.last_error = datetime.now()

        # If we have too many errors in a short time, it might indicate instability
        if self.error_count > 10:
            logger.warning(f"High error count detected: {self.error_count} errors")
            # Reset error count periodically to prevent false positives
            # but keep track of the pattern
            if self.last_error and (datetime.now() - self.last_error).seconds > 3600:  # 1 hour
                self.error_count = max(1, self.error_count // 2)  # Reduce but don't reset completely


class WatchService:
    def __init__(
        self,
        app_config: AdvancedMemoryConfig,
        project_repository: ProjectRepository,
        quiet: bool = False,
    ):
        self.app_config = app_config
        self.project_repository = project_repository
        self.state = WatchServiceState()
        self.status_path = Path.home() / ".advanced-memory" / WATCH_STATUS_JSON
        self.status_path.parent.mkdir(parents=True, exist_ok=True)

        # quiet mode for mcp so it doesn't mess up stdout
        self.console = Console(quiet=quiet)

    async def run(self) -> None:  # pragma: no cover
        """Watch for file changes and sync them"""

        projects = await self.project_repository.get_active_projects()
        project_paths = [project.path for project in projects]

        logger.info(
            "Watch service started",
            f"directories={project_paths}",
            f"debounce_ms={self.app_config.sync_delay}",
            f"pid={os.getpid()}",
        )

        self.state.running = True
        self.state.start_time = datetime.now()
        await self.write_status()

        try:
            async for changes in awatch(
                *project_paths,
                debounce=self.app_config.sync_delay,
                watch_filter=self.filter_changes,
                recursive=True,
            ):
                # group changes by project
                project_changes = defaultdict(list)
                for change, path in changes:
                    for project in projects:
                        if self.is_project_path(project, path):
                            project_changes[project].append((change, path))
                            break

                # create coroutines to handle changes
                change_handlers = [
                    self.handle_changes(project, changes)  # pyright: ignore
                    for project, changes in project_changes.items()
                ]

                # process changes with error isolation - don't let one project crash the whole service
                if change_handlers:
                    results = await asyncio.gather(*change_handlers, return_exceptions=True)
                    for idx, result in enumerate(results):
                        if isinstance(result, BaseException):
                            tb = "".join(traceback.format_exception(type(result), result, result.__traceback__))
                            logger.error(
                                "handle_changes failed (batch index={}): {}\n{}",
                                idx,
                                result,
                                tb,
                            )
                            self.state.record_error(f"Change handler error: {result}")

        except asyncio.CancelledError:
            # Clean cancellation - this is expected when the service is shut down
            logger.info("Watch service cancelled")
            raise
        except (OSError, PermissionError) as e:
            logger.exception("Watch service filesystem error: {}", e)
            self.state.record_error(f"Filesystem error: {e}")
            raise
        except Exception as e:
            # Catch any other unexpected errors to prevent service crash
            logger.exception("Watch service unexpected error: {}", e)
            self.state.record_error(f"Unexpected error: {e}")
            raise

        finally:
            logger.info(
                "Watch service stopped",
                f"runtime_seconds={int((datetime.now() - self.state.start_time).total_seconds())}",
            )

            self.state.running = False
            await self.write_status()

    def _trusted_prefix_parts(self) -> frozenset[str]:
        """Part names of ancestor directories of configured project roots.

        Project vaults live under hidden directories (e.g. ``~/.advanced-memory/vault``),
        so dot-prefixed or ignored parts that are part of the vault's own ancestor
        chain must not cause every change under the vault to be filtered out.
        """
        trusted: set[str] = set()
        for project_path in self.app_config.projects.values():
            trusted.update(Path(project_path).resolve().parent.parts)
        return frozenset(trusted)

    def filter_changes(self, change: Change, path: str) -> bool:  # pragma: no cover
        """Filter to only watch non-hidden files and directories, excluding common build/cache dirs.

        Returns:
            True if the file should be watched, False if it should be ignored
        """

        trusted_parts = self._trusted_prefix_parts()

        # Skip hidden directories and files
        path_parts = Path(path).resolve().parts
        for part in path_parts:
            if part in trusted_parts:
                continue

            if part.startswith("."):
                return False

            # Skip common ignore patterns (node_modules, build dirs, etc.)
            if part in IGNORE_PATTERNS:
                return False

        # Skip temp files used in atomic operations
        if path.endswith(".tmp"):
            return False

        return True

    async def write_status(self) -> None:
        """Write current state to status file"""
        self.status_path.write_text(WatchServiceState.model_dump_json(self.state, indent=2))

    def is_project_path(self, project: Project, path: str) -> bool:
        """
        Checks if path is a subdirectory or file within a project
        """
        project_path = Path(project.path).resolve()
        sub_path = Path(path).resolve()
        return project_path in sub_path.parents

    async def handle_changes(self, project: Project, changes: set[FileChange]) -> None:
        """Process a batch of file changes"""
        import time

        # Lazily initialize sync service for project changes
        from advanced_memory.sync.sync_service import get_sync_service

        sync_service = await get_sync_service(project)
        file_service = sync_service.file_service

        start_time = time.time()
        directory = Path(project.path).resolve()
        logger.info(f"Processing project: {project.name} changes, change_count={len(changes)}, directory={directory}")

        # Group changes by type
        adds: list[str] = []
        deletes: list[str] = []
        modifies: list[str] = []

        for change, path in changes:
            # convert to relative path
            relative_path = str(Path(path).relative_to(directory))

            # Skip .tmp files - they're temporary and shouldn't be synced
            if relative_path.endswith(".tmp"):
                continue

            if change == Change.added:
                adds.append(relative_path)
            elif change == Change.deleted:
                deletes.append(relative_path)
            elif change == Change.modified:
                modifies.append(relative_path)

        logger.debug(f"Grouped file changes, added={len(adds)}, deleted={len(deletes)}, modified={len(modifies)}")

        # because of our atomic writes on updates, an add may be an existing file
        for added_path in adds:  # pragma: no cover
            entity = await sync_service.entity_repository.get_by_file_path(added_path)
            if entity is not None:
                logger.debug(f"Existing file will be processed as modified, path={added_path}")
                adds.remove(added_path)
                modifies.append(added_path)

        # The same atomic writes also report the target as deleted (os.replace
        # on Windows). A "deleted" path that is still on disk was rewritten, not
        # removed: taking it literally dropped the entity of a live note.
        for deleted_path in list(deletes):
            if (directory / deleted_path).is_file():
                logger.debug(f"Ignoring delete event for file still on disk, path={deleted_path}")
                deletes.remove(deleted_path)
                if deleted_path not in modifies and deleted_path not in adds:
                    modifies.append(deleted_path)

        # Track processed files to avoid duplicates
        processed: set[str] = set()

        # First handle potential moves (avoid per-pair DEBUG spam when many deletes lack entities)
        move_skip_no_entity = 0

        for added_path in adds:
            if added_path in processed:
                continue  # pragma: no cover

            # Skip directories for added paths
            # We don't need to process directories, only the files inside them
            # This prevents errors when trying to compute checksums or read directories as files
            added_full_path = directory / added_path
            if not added_full_path.exists() or added_full_path.is_dir():
                logger.debug("Skipping non-existent or directory path", path=added_path)
                processed.add(added_path)
                continue

            for deleted_path in deletes:
                if deleted_path in processed:
                    continue  # pragma: no cover

                # Skip directories for deleted paths (based on entity type in db)
                deleted_entity = await sync_service.entity_repository.get_by_file_path(deleted_path)
                if deleted_entity is None:
                    # If this was a directory or never indexed, it has no entity — normal, not worth N×M log lines.
                    move_skip_no_entity += 1
                    continue

                if added_path != deleted_path:
                    # Compare checksums to detect moves
                    try:
                        added_checksum = await file_service.compute_checksum(added_path)

                        if deleted_entity and deleted_entity.checksum == added_checksum:
                            await sync_service.handle_move(deleted_path, added_path)
                            self.state.add_event(
                                path=f"{deleted_path} -> {added_path}",
                                action="moved",
                                status="success",
                            )
                            logger.info(f"Move detected: {deleted_path} -> {added_path}")
                            logger.info(f"move: {deleted_path} -> {added_path}")
                            processed.add(added_path)
                            processed.add(deleted_path)
                            break
                    except Exception as e:  # pragma: no cover
                        logger.warning(
                            "Error checking for move",
                            f"old_path={deleted_path}",
                            f"new_path={added_path}",
                            f"error={e!s}",
                        )

        if move_skip_no_entity:
            logger.debug(
                "Move detection skipped delete paths with no DB entity (pair checks={})",
                move_skip_no_entity,
            )

        # Handle remaining changes - group them by type for concise output
        moved_count = len([p for p in processed if p in deletes or p in adds])
        delete_count = 0
        add_count = 0
        modify_count = 0

        # Process deletes
        for path in deletes:
            if path not in processed:
                logger.debug("Processing deleted file", path=path)
                await sync_service.handle_delete(path)
                self.state.add_event(path=path, action="deleted", status="success")
                logger.info(f"Deleted: {path}")
                logger.info(f"deleted: {path}")
                processed.add(path)
                delete_count += 1

        # Process adds
        for path in adds:
            if path not in processed:
                # Skip directories - only process files
                full_path = directory / path
                if not full_path.exists() or full_path.is_dir():
                    logger.debug(f"Skipping non-existent or directory path, path={path}")  # pragma: no cover
                    processed.add(path)  # pragma: no cover
                    continue  # pragma: no cover

                logger.debug(f"Processing new file, path={path}")
                entity, checksum = await sync_service.sync_file(path, new=True)
                if checksum:
                    self.state.add_event(path=path, action="new", status="success", checksum=checksum)
                    logger.info(f"New file: {path}")
                    logger.info(
                        "new file processed",
                        f"path={path}",
                        f"checksum={checksum}",
                    )
                    processed.add(path)
                    add_count += 1
                else:  # pragma: no cover
                    logger.warning(f"Error syncing new file, path={path}")  # pragma: no cover
                    logger.warning(f"Error syncing: {path}")  # pragma: no cover

        # Process modifies - detect repeats
        last_modified_path = None
        repeat_count = 0

        for path in modifies:
            if path not in processed:
                # Skip directories - only process files
                full_path = directory / path
                if not full_path.exists() or full_path.is_dir():
                    logger.debug("Skipping non-existent or directory path", path=path)
                    processed.add(path)
                    continue

                logger.debug(f"Processing modified file: path={path}")
                entity, checksum = await sync_service.sync_file(path, new=False)
                self.state.add_event(path=path, action="modified", status="success", checksum=checksum)

                # Check if this is a repeat of the last modified file
                if path == last_modified_path:  # pragma: no cover
                    repeat_count += 1  # pragma: no cover
                    # Only show a message for the first repeat
                    if repeat_count == 1:  # pragma: no cover
                        logger.info(f"Repeated changes to {path}")
                else:
                    # haven't processed this file
                    logger.info(f"EDIT {path}")
                    logger.info(f"modified: {path}")
                    last_modified_path = path
                    repeat_count = 0
                    modify_count += 1

                logger.debug(  # pragma: no cover
                    "Modified file processed, "
                    f"path={path} "
                    f"entity_id={entity.id if entity else None} "
                    f"checksum={checksum}",
                )
                processed.add(path)

        # Add a concise summary
        if processed:
            changes = []  # pyright: ignore
            if add_count > 0:
                changes.append(f"[green]{add_count} added[/green]")  # pyright: ignore
            if modify_count > 0:
                changes.append(f"[yellow]{modify_count} modified[/yellow]")  # pyright: ignore
            if moved_count > 0:
                changes.append(f"[blue]{moved_count} moved[/blue]")  # pyright: ignore
            if delete_count > 0:
                changes.append(f"[red]{delete_count} deleted[/red]")  # pyright: ignore

            if changes:
                summary_msg = f"Sync Summary: {', '.join(changes)}"
                logger.info(summary_msg)
                logger.info(f"changes: {len(changes)}")

        duration_ms = int((time.time() - start_time) * 1000)
        self.state.last_scan = datetime.now()
        self.state.synced_files += len(processed)

        logger.info(
            "File change processing completed, "
            f"processed_files={len(processed)}, "
            f"total_synced_files={self.state.synced_files}, "
            f"duration_ms={duration_ms}"
        )

        await self.write_status()
