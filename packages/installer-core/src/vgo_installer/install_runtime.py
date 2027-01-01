#!/usr/bin/env python3
import argparse
import os
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

from ._bootstrap import ensure_contracts_src_on_path, ensure_repo_src_on_path
from ._io import load_json, write_json, write_json_file

ensure_contracts_src_on_path()

from vgo_contracts.canonical_vibe_contract import uses_skill_only_activation
from vgo_contracts.discoverable_entry_surface import load_discoverable_entry_surface

from .adapter_registry import resolve_adapter
from .adapter_registry import resolve_default_target_root as resolve_adapter_default_target_root
from .host_closure import (
    install_claude_managed_settings,
    is_closed_ready_required,
    materialize_host_closure,
)
from .global_instruction_service import materialize_global_instruction_bootstrap
from .install_plan import build_install_plan
from .ledger_service import (
    MaterializationLedgerState,
    derive_managed_skill_names_from_ledger,
    load_existing_install_ledger,
    refresh_install_ledger,
    write_install_ledger,
)
from ._path_safety import assert_local_destination
from .materializer import (
    canonical_vibe_target_relpath,
    compatibility_projection_names,
    copy_dir_replace,
    copy_file,
    copy_skill_roots_without_self_shadow,
    copy_tree,
    ensure_skill_present,
    excluded_bundled_skill_names,
    install_codex_payload,
    install_opencode_guidance_payload,
    install_runtime_core_mode_payload,
    materialize_generated_nested_compatibility,
    materialize_allowlisted_skills,
    materialize_host_visible_wrappers,
    materialize_internal_skill_corpus,
    resolve_bundled_skills_root,
    restore_skill_entrypoint_if_needed,
    sync_vibe_canonical,
)
from .profile_inventory import load_managed_skill_inventory
from .runtime_packaging import resolve_runtime_core_packaging


def attach_local_catalog_descriptor(repo_root: Path, packaging: dict) -> dict:
    catalog_src = ensure_repo_src_on_path(repo_root, "packages/skill-catalog/src")
    if not catalog_src.exists():
        return packaging

    from vgo_catalog.exporter import describe_local_catalog

    descriptor = describe_local_catalog()
    enriched = dict(packaging)
    enriched.setdefault("catalog_owner", str(descriptor.get("owner") or "skill-catalog"))
    enriched.setdefault("catalog_root", str(descriptor.get("catalog_root") or ""))
    enriched.setdefault("profiles_manifest", str(descriptor.get("profiles_manifest") or ""))
    enriched.setdefault("groups_manifest", str(descriptor.get("groups_manifest") or ""))
    enriched.setdefault("metadata_manifest", str(descriptor.get("metadata_manifest") or ""))
    enriched.setdefault("skill_source_root", str(descriptor.get("skill_source_root") or ""))
    return enriched


class InstallLedgerRecorder:
    """Ownership ledger state scoped to a single install run."""

    def __init__(self) -> None:
        self._state = MaterializationLedgerState()

    @property
    def created_paths(self) -> set[Path | str]:
        return self._state.created_paths

    def track_created_path(self, path: Path | str) -> None:
        try:
            resolved = Path(path).resolve()
        except FileNotFoundError:
            resolved = Path(path)
        self._state.created_paths.add(str(resolved))

    def record_owned_tree_root(self, path: Path | str) -> None:
        try:
            resolved = Path(path).resolve()
        except FileNotFoundError:
            resolved = Path(path)
        self._state.owned_tree_roots.add(str(resolved))

    def record_managed_json(self, path: Path) -> None:
        try:
            resolved = path.resolve()
        except FileNotFoundError:
            resolved = path
        self._state.managed_json_paths.add(str(resolved))
        self.record_config_rollback(path, created_if_absent=False)

    def record_merged_file(
        self,
        path: Path,
        *,
        created_if_absent: bool,
        managed_block_id: str | None = None,
    ) -> None:
        try:
            resolved = path.resolve()
        except FileNotFoundError:
            resolved = path
        entry = {
            "path": str(resolved),
            "created_if_absent": bool(created_if_absent),
        }
        if managed_block_id:
            entry["managed_block_id"] = str(managed_block_id)
        self._state.merged_files[str(resolved)] = entry
        if not managed_block_id:
            self.record_config_rollback(path, created_if_absent=created_if_absent)

    def record_generated_from_template(self, path: Path) -> None:
        try:
            resolved = path.resolve()
        except FileNotFoundError:
            resolved = path
        self._state.generated_from_template_if_absent.add(str(resolved))

    def record_host_visible_entry(self, path: Path) -> None:
        try:
            resolved = str(path.resolve())
        except FileNotFoundError:
            resolved = str(path)
        if resolved not in self._state.host_visible_entry_paths:
            self._state.host_visible_entry_paths.append(resolved)

    def record_runtime_root(self, path: Path | str) -> None:
        try:
            resolved = Path(path).resolve()
        except FileNotFoundError:
            resolved = Path(path)
        self._state.runtime_roots.add(str(resolved))

    def record_compatibility_root(self, path: Path | str) -> None:
        try:
            resolved = Path(path).resolve()
        except FileNotFoundError:
            resolved = Path(path)
        self._state.compatibility_roots.add(str(resolved))

    def record_sidecar_root(self, path: Path | str) -> None:
        try:
            resolved = Path(path).resolve()
        except FileNotFoundError:
            resolved = Path(path)
        self._state.sidecar_roots.add(str(resolved))

    def record_config_rollback(
        self,
        path: Path | str,
        *,
        created_if_absent: bool,
        managed_key: str = "vibeskills",
    ) -> None:
        try:
            resolved = Path(path).resolve()
        except FileNotFoundError:
            resolved = Path(path)
        entry = {
            "path": str(resolved),
            "created_if_absent": bool(created_if_absent),
            "managed_key": managed_key,
        }
        if entry not in self._state.config_rollbacks:
            self._state.config_rollbacks.append(entry)

    def record_legacy_cleanup_candidate(self, path: Path | str) -> None:
        try:
            resolved = Path(path).resolve()
        except FileNotFoundError:
            resolved = Path(path)
        self._state.legacy_cleanup_candidates.add(str(resolved))

    def materialization_state(self) -> MaterializationLedgerState:
        state = self._state
        return MaterializationLedgerState(
            created_paths=set(state.created_paths),
            owned_tree_roots=set(state.owned_tree_roots),
            managed_json_paths=set(state.managed_json_paths),
            merged_files=dict(state.merged_files),
            generated_from_template_if_absent=set(state.generated_from_template_if_absent),
            host_visible_entry_paths=list(state.host_visible_entry_paths),
            runtime_roots=set(state.runtime_roots),
            compatibility_roots=set(state.compatibility_roots),
            sidecar_roots=set(state.sidecar_roots),
            config_rollbacks=list(state.config_rollbacks),
            legacy_cleanup_candidates=set(state.legacy_cleanup_candidates),
        )


LEGACY_VIBE_WRAPPER_IDS = ("vibe-want", "vibe-how", "vibe-do")
RETIRED_DISCOVERABLE_ENTRY_IDS = (
    "vibe-what-do-i-want",
    "vibe-how-do-we-do",
    "vibe-do-it",
    "vibe-upgrade",
)


def retired_discoverable_entry_ids(entry_surface) -> list[str]:
    return list(RETIRED_DISCOVERABLE_ENTRY_IDS)


def retired_discoverable_command_filenames(entry_surface) -> set[str]:
    return {f"{entry_id}.md" for entry_id in retired_discoverable_entry_ids(entry_surface)}


def public_discoverable_command_filenames(entry_surface) -> set[str]:
    return {
        f"{str(entry.id).strip()}.md"
        for entry in getattr(entry_surface, "public_entries", ())
        if entry is not None and str(getattr(entry, "id", "")).strip()
    }


def should_skip_host_visible_command_source(child: Path, entry_surface) -> bool:
    if not child.is_file() or child.suffix != ".md":
        return False
    if child.name in public_discoverable_command_filenames(entry_surface):
        return False
    if child.name in retired_discoverable_command_filenames(entry_surface):
        return True
    return child.stem == "vibe" or child.stem.startswith("vibe-")


def copy_command_tree_with_public_vibe_entries(
    src_root: Path,
    dst_root: Path,
    entry_surface,
    *,
    target_root: Path,
    ledger: InstallLedgerRecorder,
) -> None:
    assert_local_destination(dst_root, target_root=target_root)
    if not src_root.exists():
        return

    dst_root.mkdir(parents=True, exist_ok=True)
    ledger.track_created_path(dst_root)
    for child in sorted(src_root.iterdir(), key=lambda item: item.name):
        if should_skip_host_visible_command_source(child, entry_surface):
            continue
        target = dst_root / child.name
        if child.is_dir():
            copy_dir_replace(
                child,
                target,
                target_root=target_root,
                track_created_path=ledger.track_created_path,
                record_owned_tree_root=ledger.record_owned_tree_root,
            )
        else:
            copy_file(child, target, target_root=target_root, track_created_path=ledger.track_created_path)


def build_closed_ready_failure_message(adapter: dict[str, object], closure: dict[str, object]) -> str:
    """Describe why a host closure failed the closed_ready requirement."""
    adapter_id = str(adapter.get("id") or "")
    closure_state = str(closure.get("host_closure_state") or "")
    readiness_driver = str(closure.get("host_closure_driver") or "")
    if readiness_driver == "direct_runtime":
        direct_runtime = closure.get("direct_runtime")
        command = adapter_id
        if isinstance(direct_runtime, dict):
            command = str(direct_runtime.get("command") or adapter_id)
        return (
            "Host closure for "
            f"'{adapter_id}' is not closed_ready "
            f"(got '{closure_state}'). "
            f"Required direct runtime executable '{command}' is not ready; "
            "verify the executable path or install the runtime, then retry install."
        )
    return (
        "Host closure for "
        f"'{adapter_id}' is not closed_ready "
        f"(got '{closure_state}'). "
        "Managed bridge surfaces were not materialized correctly; re-run install to refresh host settings and entry wrappers."
    )


def parent_dir(path: Path | None) -> Path | None:
    if path is None:
        return None
    resolved = path.resolve()
    parent = resolved.parent
    if parent == resolved or parent == Path(parent.anchor):
        return None
    return parent


def skill_source_roots(repo_root: Path) -> list[Path]:
    canonical_skills_root = parent_dir(repo_root)
    workspace_root = parent_dir(canonical_skills_root)
    candidates = [
        canonical_skills_root,
        workspace_root / "skills" if workspace_root is not None else None,
        workspace_root / "superpowers" / "skills" if workspace_root is not None else None,
        repo_root / "bundled" / "superpowers-skills",
    ]
    roots: list[Path] = []
    for candidate in candidates:
        if candidate is None or not candidate.exists():
            continue
        if candidate not in roots:
            roots.append(candidate)
    return roots


def desired_managed_skill_names(repo_root: Path, packaging: dict) -> set[str]:
    inventory = load_managed_skill_inventory(packaging)
    managed = set(inventory.desired_managed_skill_names)
    excluded_names = excluded_bundled_skill_names(packaging)

    bundled_root = resolve_bundled_skills_root(repo_root, packaging)
    if bool(packaging.get("copy_bundled_skills")) and bundled_root is not None and bundled_root.exists():
        managed.update(
            candidate.name
            for candidate in bundled_root.iterdir()
            if candidate.is_dir() and candidate.name not in excluded_names
        )

    return managed


def prune_previously_managed_skill_dirs(
    target_root: Path,
    previous_managed_skill_names: set[str],
    current_managed_skill_names: set[str],
) -> None:
    skills_root = target_root / "skills"
    if not skills_root.exists():
        return

    for name in sorted(previous_managed_skill_names - current_managed_skill_names):
        skill_root = skills_root / name
        if skill_root.is_dir():
            shutil.rmtree(skill_root)


def prune_legacy_public_skill_dirs(
    target_root: Path,
    managed_skill_names: set[str],
    projected_skill_names: set[str],
    *,
    ledger: InstallLedgerRecorder,
) -> None:
    skills_root = target_root / "skills"
    if not skills_root.exists():
        return
    for name in sorted(managed_skill_names - projected_skill_names - {"vibe"}):
        skill_root = skills_root / name
        if skill_root.is_dir():
            ledger.record_legacy_cleanup_candidate(skill_root)
            shutil.rmtree(skill_root)


def _resolve_ledger_path_within_target(target_root: Path, raw_path: str | Path) -> Path | None:
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        candidate = (target_root / candidate).resolve(strict=False)
    else:
        candidate = candidate.resolve(strict=False)
    try:
        candidate.relative_to(target_root.resolve(strict=False))
    except ValueError:
        return None
    return candidate


def _path_is_within(candidate: Path, ancestor: Path) -> bool:
    try:
        candidate.relative_to(ancestor)
    except ValueError:
        return False
    return True


def _iter_previous_install_owned_wrapper_paths(
    target_root: Path,
    previous_install_ledger: dict | None,
) -> list[Path]:
    if not isinstance(previous_install_ledger, dict):
        return []

    resolved_paths: list[Path] = []
    seen: set[Path] = set()
    for raw_path in previous_install_ledger.get("host_visible_entry_paths") or []:
        candidate = _resolve_ledger_path_within_target(target_root, raw_path)
        if candidate is None or candidate in seen:
            continue
        seen.add(candidate)
        resolved_paths.append(candidate)
    return resolved_paths


def _is_installer_owned_wrapper_cleanup_candidate(
    target_root: Path,
    candidate: Path,
    previous_install_ledger: dict | None,
    created_paths: set[Path | str],
) -> bool:
    resolved_candidate = candidate.resolve(strict=False)
    for raw_path in created_paths:
        current_created = _resolve_ledger_path_within_target(target_root, raw_path)
        if current_created is None:
            continue
        current_created = current_created.resolve(strict=False)
        if resolved_candidate == current_created:
            return True
        if resolved_candidate.is_dir() and _path_is_within(current_created, resolved_candidate):
            return True
    for owned_path in _iter_previous_install_owned_wrapper_paths(target_root, previous_install_ledger):
        if resolved_candidate == owned_path:
            return True
        if owned_path.name == "SKILL.md" and owned_path.parent == resolved_candidate:
            return True
        if _path_is_within(owned_path, resolved_candidate):
            return True
    if isinstance(previous_install_ledger, dict):
        for raw_path in previous_install_ledger.get("created_paths") or []:
            previous_created = _resolve_ledger_path_within_target(target_root, raw_path)
            if previous_created is None:
                continue
            previous_created = previous_created.resolve(strict=False)
            if resolved_candidate == previous_created:
                return True
            if resolved_candidate.is_dir() and _path_is_within(previous_created, resolved_candidate):
                return True
    return False


def _remove_path_and_empty_parents(
    candidate: Path,
    *,
    target_root: Path,
    protected_roots: set[Path],
) -> None:
    if not candidate.exists():
        return
    if candidate.is_dir():
        shutil.rmtree(candidate)
    else:
        candidate.unlink()
    parent = candidate.parent.resolve(strict=False)
    target_root_resolved = target_root.resolve(strict=False)
    while parent not in protected_roots and parent != target_root_resolved:
        try:
            next(parent.iterdir())
            break
        except StopIteration:
            parent.rmdir()
            parent = parent.parent.resolve(strict=False)


def _legacy_wrapper_cleanup_paths(target_root: Path, host_id: str) -> list[Path]:
    normalized = str(host_id or "").strip().lower()
    candidates: list[Path] = []
    for entry_id in LEGACY_VIBE_WRAPPER_IDS:
        candidates.append(target_root / "skills" / entry_id)
        candidates.append(target_root / "commands" / f"{entry_id}.md")
        if normalized == "opencode":
            candidates.append(target_root / "command" / f"{entry_id}.md")

    unique_candidates: list[Path] = []
    seen: set[Path] = set()
    for candidate in candidates:
        resolved = candidate.resolve(strict=False)
        if resolved in seen:
            continue
        seen.add(resolved)
        unique_candidates.append(candidate)
    return unique_candidates


def _retired_discoverable_wrapper_cleanup_paths(target_root: Path, entry_ids: list[str]) -> list[Path]:
    candidates: list[Path] = []
    for entry_id in entry_ids:
        candidates.append(target_root / "skills" / entry_id)
        candidates.append(target_root / "commands" / f"{entry_id}.md")
        candidates.append(target_root / "command" / f"{entry_id}.md")

    unique_candidates: list[Path] = []
    seen: set[Path] = set()
    for candidate in candidates:
        resolved = candidate.resolve(strict=False)
        if resolved in seen:
            continue
        seen.add(resolved)
        unique_candidates.append(candidate)
    return unique_candidates


def prune_known_legacy_wrapper_paths(
    target_root: Path,
    host_id: str,
    current_wrapper_paths: list[Path],
    previous_install_ledger: dict | None = None,
    *,
    ledger: InstallLedgerRecorder | None = None,
) -> None:
    if ledger is None:
        ledger = InstallLedgerRecorder()
    current_paths = {
        path.resolve(strict=False)
        for path in current_wrapper_paths
    }
    protected_roots = {
        (target_root / "commands").resolve(strict=False),
        (target_root / "command").resolve(strict=False),
        (target_root / "skills").resolve(strict=False),
    }
    for candidate in _legacy_wrapper_cleanup_paths(target_root, host_id):
        resolved = candidate.resolve(strict=False)
        if resolved in current_paths or not resolved.exists():
            continue
        if not _is_installer_owned_wrapper_cleanup_candidate(
            target_root,
            resolved,
            previous_install_ledger,
            ledger.created_paths,
        ):
            continue
        ledger.record_legacy_cleanup_candidate(resolved)
        _remove_path_and_empty_parents(
            resolved,
            target_root=target_root,
            protected_roots=protected_roots,
        )


def prune_retired_discoverable_wrapper_paths(
    target_root: Path,
    entry_surface,
    current_wrapper_paths: list[Path],
    previous_install_ledger: dict | None = None,
    *,
    ledger: InstallLedgerRecorder | None = None,
) -> None:
    if ledger is None:
        ledger = InstallLedgerRecorder()
    retired_entry_ids = retired_discoverable_entry_ids(entry_surface)
    if not retired_entry_ids:
        return

    current_paths = {
        path.resolve(strict=False)
        for path in current_wrapper_paths
    }
    protected_roots = {
        (target_root / "commands").resolve(strict=False),
        (target_root / "command").resolve(strict=False),
        (target_root / "skills").resolve(strict=False),
    }
    for candidate in _retired_discoverable_wrapper_cleanup_paths(target_root, retired_entry_ids):
        resolved = candidate.resolve(strict=False)
        if resolved in current_paths or not resolved.exists():
            continue
        if not _is_installer_owned_wrapper_cleanup_candidate(
            target_root,
            resolved,
            previous_install_ledger,
            ledger.created_paths,
        ):
            continue
        ledger.record_legacy_cleanup_candidate(resolved)
        _remove_path_and_empty_parents(
            resolved,
            target_root=target_root,
            protected_roots=protected_roots,
        )


def prune_previously_managed_wrapper_paths(
    target_root: Path,
    previous_install_ledger: dict | None,
    current_wrapper_paths: list[Path],
) -> None:
    if not isinstance(previous_install_ledger, dict):
        return

    current_paths = {
        path.resolve(strict=False)
        for path in current_wrapper_paths
    }
    protected_roots = {
        (target_root / "commands").resolve(strict=False),
        (target_root / "command").resolve(strict=False),
        (target_root / "skills").resolve(strict=False),
    }

    for raw_path in previous_install_ledger.get("host_visible_entry_paths") or []:
        candidate = _resolve_ledger_path_within_target(target_root, raw_path)
        if candidate is None or candidate in current_paths or not candidate.exists():
            continue
        _remove_path_and_empty_parents(
            candidate,
            target_root=target_root,
            protected_roots=protected_roots,
        )


def install_runtime_core(
    repo_root: Path,
    runtime_root: Path,
    profile: str,
    allow_fallback: bool,
    adapter: dict,
    *,
    ledger: InstallLedgerRecorder,
    previous_install_ledger: dict | None = None,
):
    track_created_path = ledger.track_created_path
    record_owned_tree_root = ledger.record_owned_tree_root
    record_runtime_root = ledger.record_runtime_root
    record_compatibility_root = ledger.record_compatibility_root
    packaging = attach_local_catalog_descriptor(repo_root, resolve_runtime_core_packaging(repo_root, profile))
    excluded_skill_names = excluded_bundled_skill_names(packaging)
    skill_inventory = load_managed_skill_inventory(packaging)
    current_managed_skill_names = desired_managed_skill_names(repo_root, packaging)
    projected_skill_names = set(compatibility_projection_names(packaging, host_id=adapter["id"]))
    entry_surface = None
    discoverable_entry_surface = str((packaging.get("public_skill_surface") or {}).get("discoverable_entry_surface") or "").strip()
    if discoverable_entry_surface:
        entry_surface = load_discoverable_entry_surface(repo_root)
    include_command_surfaces = not uses_skill_only_activation(adapter["id"])
    runtime_directories = [
        rel for rel in packaging["directories"]
        if include_command_surfaces or rel != "commands"
    ]
    for rel in runtime_directories:
        (runtime_root / rel).mkdir(parents=True, exist_ok=True)
        track_created_path(runtime_root / rel)
    copy_directories = [
        entry for entry in packaging["copy_directories"]
        if include_command_surfaces or entry["target"] != "commands"
    ]
    for entry in copy_directories:
        src_root = repo_root / entry["source"]
        bundled_source = str(packaging.get("bundled_skills_source") or "").strip()
        if entry["target"] == "skills" and bundled_source and entry["source"] == bundled_source:
            resolved_bundled_root = resolve_bundled_skills_root(repo_root, packaging)
            if resolved_bundled_root is None:
                raise SystemExit("Bundled skills source must be explicit for skill copy projection.")
            src_root = resolved_bundled_root
        dst_root = runtime_root / entry["target"]
        if entry["target"] == "skills":
            copy_skill_roots_without_self_shadow(
                src_root,
                dst_root,
                repo_root,
                excluded_skill_names,
                target_root=runtime_root,
                track_created_path=track_created_path,
                record_owned_tree_root=record_owned_tree_root,
            )
        else:
            if entry["source"] == "commands" and entry["target"] == "commands" and entry_surface is not None:
                copy_command_tree_with_public_vibe_entries(
                    src_root,
                    dst_root,
                    entry_surface,
                    target_root=runtime_root,
                    ledger=ledger,
                )
            else:
                copy_tree(
                    src_root,
                    dst_root,
                    target_root=runtime_root,
                    track_created_path=track_created_path,
                    record_owned_tree_root=record_owned_tree_root,
                )
        if entry["target"] == "skills":
            for skill_dir in (runtime_root / "skills").iterdir():
                if skill_dir.is_dir():
                    restore_skill_entrypoint_if_needed(skill_dir, target_root=runtime_root)
    for entry in packaging["copy_files"]:
        src = repo_root / entry["source"]
        if not src.exists():
            if entry.get("optional"):
                continue
            raise SystemExit(f"Runtime-core packaging source missing: {src}")
        destination = runtime_root / entry["target"]
        copy_file(src, destination, target_root=runtime_root, track_created_path=track_created_path)
    target_rel = canonical_vibe_target_relpath(packaging)
    canonical_vibe_name = Path(target_rel).name
    sync_vibe_canonical(
        repo_root,
        runtime_root,
        target_rel,
        copy_file_fn=lambda src, dst: copy_file(src, dst, target_root=runtime_root, track_created_path=track_created_path),
        copy_dir_replace_fn=lambda src, dst: copy_dir_replace(
            src,
            dst,
            target_root=runtime_root,
            track_created_path=track_created_path,
            record_owned_tree_root=record_owned_tree_root,
        ),
    )
    record_runtime_root(runtime_root / target_rel)
    corpus_target = materialize_internal_skill_corpus(
        repo_root,
        runtime_root,
        packaging,
        copy_dir_replace_fn=lambda src, dst: copy_dir_replace(
            src,
            dst,
            target_root=runtime_root,
            track_created_path=track_created_path,
            record_owned_tree_root=record_owned_tree_root,
        ),
    )
    if corpus_target is not None and corpus_target.exists():
        record_runtime_root(corpus_target)
    materialize_allowlisted_skills(
        repo_root,
        runtime_root,
        packaging,
        host_id=adapter["id"],
        copy_dir_replace_fn=lambda src, dst: copy_dir_replace(
            src,
            dst,
            target_root=runtime_root,
            track_created_path=track_created_path,
            record_owned_tree_root=record_owned_tree_root,
        ),
    )
    prune_previously_managed_skill_dirs(
        runtime_root,
        derive_managed_skill_names_from_ledger(runtime_root, previous_install_ledger),
        projected_skill_names | {"vibe"},
    )
    prune_legacy_public_skill_dirs(
        runtime_root,
        current_managed_skill_names,
        projected_skill_names,
        ledger=ledger,
    )
    for name in projected_skill_names:
        projected_root = runtime_root / "skills" / name
        if projected_root.exists():
            record_compatibility_root(projected_root)

    roots = skill_source_roots(repo_root)

    external_used = set()
    missing: set[str] = set()
    for name in skill_inventory.public_entry_skills:
        if name == canonical_vibe_name:
            continue
        ensure_skill_present(
            runtime_root,
            name,
            True,
            allow_fallback,
            [root / name for root in roots],
            external_used,
            missing,
            destination_root=corpus_target,
            hidden_entrypoints=corpus_target is not None,
            copy_tree_fn=lambda src, dst: copy_tree(
                src,
                dst,
                target_root=runtime_root,
                track_created_path=track_created_path,
                record_owned_tree_root=record_owned_tree_root,
            ),
        )
    for name in skill_inventory.starter_skill_names:
        ensure_skill_present(
            runtime_root,
            name,
            True,
            allow_fallback,
            [root / name for root in roots[1:] + roots[:1]],
            external_used,
            missing,
            destination_root=corpus_target,
            hidden_entrypoints=corpus_target is not None,
            copy_tree_fn=lambda src, dst: copy_tree(
                src,
                dst,
                target_root=runtime_root,
                track_created_path=track_created_path,
                record_owned_tree_root=record_owned_tree_root,
            ),
        )
    for name in skill_inventory.optional_skill_names:
        ensure_skill_present(
            runtime_root,
            name,
            False,
            allow_fallback,
            [root / name for root in roots[1:] + roots[:1]],
            external_used,
            missing,
            destination_root=corpus_target,
            hidden_entrypoints=corpus_target is not None,
            copy_tree_fn=lambda src, dst: copy_tree(
                src,
                dst,
                target_root=runtime_root,
                track_created_path=track_created_path,
                record_owned_tree_root=record_owned_tree_root,
            ),
        )
    if missing:
        raise SystemExit("Missing required vendored skills: " + ", ".join(sorted(missing)))

    governance = load_json(repo_root / "config" / "version-governance.json")
    compatibility_source_root = corpus_target if corpus_target is not None and corpus_target.exists() else runtime_root / "skills"
    materialize_generated_nested_compatibility(
        governance,
        runtime_root / target_rel,
        set(current_managed_skill_names),
        compatibility_source_root,
        target_root=runtime_root,
        copy_file_fn=lambda src, dst: copy_file(src, dst, target_root=runtime_root, track_created_path=track_created_path),
        copy_dir_replace_fn=lambda src, dst: copy_dir_replace(
            src,
            dst,
            target_root=runtime_root,
            track_created_path=track_created_path,
            record_owned_tree_root=record_owned_tree_root,
        ),
    )

    managed_skill_names = sorted(
        name for name in current_managed_skill_names
    )

    return packaging, sorted(external_used), managed_skill_names


def install_claude_guidance_payload(
    repo_root: Path,
    target_root: Path,
    *,
    runtime_root: Path,
    host_bridge_root: Path,
    desired_shared_runtime_root: Path,
    runtime_layout_mode: str,
    ledger: InstallLedgerRecorder,
):
    install_claude_managed_settings(
        repo_root,
        target_root,
        runtime_root=runtime_root,
        host_bridge_root=host_bridge_root,
        desired_shared_runtime_root=desired_shared_runtime_root,
        runtime_layout_mode=runtime_layout_mode,
        track_created_path=ledger.track_created_path,
        record_managed_json=ledger.record_managed_json,
        record_merged_file=ledger.record_merged_file,
    )
    return


def should_materialize_split_runtime(
    *,
    adapter: dict[str, object],
    target_root: Path,
    desired_shared_runtime_root: Path,
) -> bool:
    if str(adapter.get("install_mode") or "").strip().lower() != "runtime-core":
        return False
    if str(adapter.get("id") or "").strip().lower() not in {"openclaw", "windsurf"}:
        return False
    if target_root.resolve() == desired_shared_runtime_root.resolve():
        return False
    return bool(os.environ.get("VIBE_AGENTS_HOME", "").strip())


def main(argv: list[str] | None = None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo-root")
    parser.add_argument("--target-root")
    parser.add_argument("--host")
    parser.add_argument("--profile", choices=("minimal", "full"), default="minimal")
    parser.add_argument("--allow-external-skill-fallback", action="store_true")
    parser.add_argument("--require-closed-ready", action="store_true")
    parser.add_argument("--refresh-install-ledger", action="store_true")
    args = parser.parse_args(argv)

    if args.refresh_install_ledger:
        if not args.target_root:
            parser.error("--target-root is required with --refresh-install-ledger")
        original_target_root = Path(args.target_root).absolute()
        assert_local_destination(original_target_root, target_root=original_target_root)
        write_json(refresh_install_ledger(original_target_root.resolve()))
        return

    missing_required = [
        name
        for name in ("repo_root", "target_root", "host")
        if not getattr(args, name)
    ]
    if missing_required:
        parser.error(
            "missing required arguments for install mode: "
            + ", ".join(f"--{name.replace('_', '-')}" for name in missing_required)
        )

    ledger = InstallLedgerRecorder()
    track_created_path = ledger.track_created_path
    record_owned_tree_root = ledger.record_owned_tree_root
    record_managed_json = ledger.record_managed_json
    record_merged_file = ledger.record_merged_file
    record_generated_from_template = ledger.record_generated_from_template
    record_host_visible_entry = ledger.record_host_visible_entry
    record_sidecar_root = ledger.record_sidecar_root

    repo_root = Path(args.repo_root).resolve()
    original_target_root = Path(args.target_root).absolute()
    assert_local_destination(original_target_root, target_root=original_target_root)
    target_root = original_target_root.resolve()
    target_root.mkdir(parents=True, exist_ok=True)
    track_created_path(target_root)
    adapter = resolve_adapter(repo_root, args.host)
    desired_shared_runtime_root = resolve_adapter_default_target_root(repo_root, args.host)
    host_bridge_root = target_root
    previous_install_ledger = load_existing_install_ledger(target_root)
    runtime_root = (
        desired_shared_runtime_root
        if should_materialize_split_runtime(
            adapter=adapter,
            target_root=target_root,
            desired_shared_runtime_root=desired_shared_runtime_root,
        )
        else target_root
    )
    runtime_root.mkdir(parents=True, exist_ok=True)
    if runtime_root.resolve() != target_root.resolve():
        track_created_path(runtime_root)
    runtime_layout_mode = (
        "co-located"
        if runtime_root.resolve() == target_root.resolve() == desired_shared_runtime_root.resolve()
        else "split-shared-runtime"
        if runtime_root.resolve() == desired_shared_runtime_root.resolve()
        else "legacy-host-root-override"
    )
    packaging, external_used, managed_skill_names = install_runtime_core(
        repo_root,
        runtime_root,
        args.profile,
        args.allow_external_skill_fallback,
        adapter,
        ledger=ledger,
        previous_install_ledger=previous_install_ledger,
    )
    runtime_entry_surface = None
    runtime_discoverable_entry_surface = str((packaging.get("public_skill_surface") or {}).get("discoverable_entry_surface") or "").strip()
    if runtime_discoverable_entry_surface:
        runtime_entry_surface = load_discoverable_entry_surface(repo_root)

    def copy_runtime_core_mode_tree(src: Path, dst: Path) -> None:
        if src == repo_root / "commands" and runtime_entry_surface is not None:
            copy_command_tree_with_public_vibe_entries(
                src,
                dst,
                runtime_entry_surface,
                target_root=target_root,
                ledger=ledger,
            )
            return
        copy_tree(
            src,
            dst,
            target_root=target_root,
            track_created_path=track_created_path,
            record_owned_tree_root=record_owned_tree_root,
        )

    mode = adapter["install_mode"]
    legacy_opencode_config_cleanup = None
    if mode == "governed":
        install_codex_payload(
            repo_root,
            target_root,
            copy_tree_fn=lambda src, dst: copy_tree(
                src,
                dst,
                target_root=target_root,
                track_created_path=track_created_path,
                record_owned_tree_root=record_owned_tree_root,
            ),
            copy_file_fn=lambda src, dst: copy_file(src, dst, target_root=target_root, track_created_path=track_created_path),
            track_created_path=track_created_path,
            record_generated_from_template=record_generated_from_template,
            record_managed_json=record_managed_json,
        )
    elif mode == "preview-guidance":
        if adapter["id"] == "opencode":
            install_opencode_guidance_payload(
                repo_root,
                target_root,
                copy_tree_fn=lambda src, dst: copy_tree(
                    src,
                    dst,
                    target_root=target_root,
                    track_created_path=track_created_path,
                    record_owned_tree_root=record_owned_tree_root,
                ),
                copy_file_fn=lambda src, dst: copy_file(src, dst, target_root=target_root, track_created_path=track_created_path),
            )
        elif adapter["id"] == "claude-code":
            install_claude_guidance_payload(
                repo_root,
                target_root,
                runtime_root=runtime_root,
                host_bridge_root=host_bridge_root,
                desired_shared_runtime_root=desired_shared_runtime_root,
                runtime_layout_mode=runtime_layout_mode,
                ledger=ledger,
            )
        elif adapter["id"] == "cursor":
            pass
        else:
            raise SystemExit(f"Unsupported preview-guidance adapter id: {adapter['id']}")
    elif mode == "runtime-core":
        install_runtime_core_mode_payload(
            repo_root,
            target_root,
            adapter,
            copy_tree_fn=copy_runtime_core_mode_tree,
            copy_file_fn=lambda src, dst: copy_file(src, dst, target_root=target_root, track_created_path=track_created_path),
            track_created_path=track_created_path,
            record_generated_from_template=record_generated_from_template,
        )
    else:
        raise SystemExit(f"Unsupported adapter install mode: {mode}")

    entry_surface = None
    discoverable_entry_surface = str((packaging.get("public_skill_surface") or {}).get("discoverable_entry_surface") or "").strip()
    if discoverable_entry_surface:
        entry_surface = load_discoverable_entry_surface(repo_root)

    host_visible_entry_paths = materialize_host_visible_wrappers(
        repo_root=repo_root,
        target_root=target_root,
        host_id=adapter["id"],
        surface=dict(packaging.get("public_skill_surface") or {}),
    )
    prune_previously_managed_wrapper_paths(target_root, previous_install_ledger, host_visible_entry_paths)
    prune_known_legacy_wrapper_paths(
        target_root,
        adapter["id"],
        host_visible_entry_paths,
        previous_install_ledger,
        ledger=ledger,
    )
    if entry_surface is not None:
        prune_retired_discoverable_wrapper_paths(
            target_root,
            entry_surface,
            host_visible_entry_paths,
            previous_install_ledger,
            ledger=ledger,
        )
    if discoverable_entry_surface and adapter.get("discoverable_entries") and not host_visible_entry_paths:
        raise SystemExit(
            "Discoverable wrapper projection for "
            f"'{adapter['id']}' produced no host-visible entries."
        )
    for entry_path in host_visible_entry_paths:
        track_created_path(entry_path)
        record_host_visible_entry(entry_path)

    closure_path, closure = materialize_host_closure(
        repo_root,
        target_root,
        adapter,
        runtime_root=runtime_root,
        host_bridge_root=host_bridge_root,
        desired_shared_runtime_root=desired_shared_runtime_root,
        runtime_layout_mode=runtime_layout_mode,
        track_created_path=track_created_path,
        record_managed_json=record_managed_json,
    )
    global_instruction_bootstrap = materialize_global_instruction_bootstrap(
        repo_root,
        target_root,
        adapter,
        track_created_path=track_created_path,
        record_merged_file=record_merged_file,
    )
    record_sidecar_root(target_root / ".vibeskills")
    require_closed_ready_effective = bool(args.require_closed_ready and is_closed_ready_required(adapter))
    if require_closed_ready_effective and closure["host_closure_state"] != "closed_ready":
        raise SystemExit(build_closed_ready_failure_message(adapter, closure))

    canonical_vibe_rel = canonical_vibe_target_relpath(packaging)
    install_plan = build_install_plan(
        profile=args.profile,
        host_id=adapter["id"],
        target_root=target_root,
        runtime_root=runtime_root,
        host_bridge_root=host_bridge_root,
        desired_shared_runtime_root=desired_shared_runtime_root,
        runtime_layout_mode=runtime_layout_mode,
        install_mode=mode,
        canonical_vibe_rel=canonical_vibe_rel,
        managed_skill_names=managed_skill_names,
        internal_skill_target_relpath=str((packaging.get("internal_skill_corpus") or {}).get("target_relpath") or ""),
    )
    ledger_path = target_root / ".vibeskills" / "install-ledger.json"
    track_created_path(ledger_path)
    record_sidecar_root(target_root / ".vibeskills")
    write_install_ledger(
        plan=install_plan,
        state=ledger.materialization_state(),
        external_fallback_used=external_used,
        timestamp=datetime.now(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )

    write_json(
        {
            "host_id": adapter["id"],
            "install_mode": mode,
            "target_root": str(target_root),
            "runtime_root": str(runtime_root),
            "host_bridge_root": str(host_bridge_root),
            "desired_shared_runtime_root": str(desired_shared_runtime_root),
            "runtime_layout_mode": runtime_layout_mode,
            "external_fallback_used": external_used,
            "host_closure_path": str(closure_path),
            "host_closure_state": closure["host_closure_state"],
            "settings_materialized": closure["settings_materialized"],
            "host_visible_entry_paths": [str(path.resolve()) for path in host_visible_entry_paths],
            "global_instruction_bootstrap_receipt": (
                str(global_instruction_bootstrap["receipt_path"])
                if isinstance(global_instruction_bootstrap, dict) and global_instruction_bootstrap.get("receipt_path")
                else None
            ),
            "legacy_opencode_config_cleanup": legacy_opencode_config_cleanup,
            "require_closed_ready_requested": bool(args.require_closed_ready),
            "require_closed_ready_effective": require_closed_ready_effective,
        }
    )


if __name__ == "__main__":
    main()
