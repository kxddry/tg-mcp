"""Read-modify-write Telegram dialog filters while preserving unrelated settings."""

from __future__ import annotations

import asyncio
from copy import copy
from typing import Any

from telethon.tl import functions, types

from gramgrep.models import GramgrepError, positive_id
from gramgrep.tools.mutations import Mutation, input_peer
from gramgrep.tools.serializers import (
    entity_id,
    entity_username,
    folder_to_mirror_row,
    safe_mirror_call,
    serialize_folder,
)

FOLDER_FIELDS = {
    "create_folder": {"title"},
    "folder_add": {"folder_id"},
    "folder_remove": {"folder_id"},
    "rename_folder": {"folder_id", "title"},
    "delete_folder": {"folder_id"},
}


def _id(op: Mutation, peer: Any) -> int | None:
    return op.self_id if isinstance(peer, types.InputPeerSelf) else entity_id(peer)


def _dynamic(folder: types.DialogFilter) -> bool:
    return any(getattr(folder, k) for k in ("contacts", "non_contacts", "groups", "broadcasts", "bots"))


def _check_scope(op: Mutation, folder: types.DialogFilter) -> None:
    # Telegram replaces the entire filter on every update. Never submit unapproved peers.
    if not op.ctx.policy.enabled:
        return
    if _dynamic(folder):
        raise GramgrepError("CHAT_ACCESS_DENIED", "Dynamic folders require unrestricted access.")
    for peer in [*folder.pinned_peers, *folder.include_peers, *folder.exclude_peers]:
        cid = _id(op, peer)
        username = entity_username(op.entity) if op.cid is not None and cid == op.cid else None
        if not cid or not op.ctx.policy.is_chat_allowed(cid, username):
            raise GramgrepError("CHAT_ACCESS_DENIED", "This folder includes a peer outside the allowlist.")
        op.ctx.policy.check_access(chat_id=cid, username=username)


def _membership(op: Mutation, folder: types.DialogFilter, peer: Any) -> None:
    def keep(others: list[Any]) -> list[Any]:
        return [p for p in others if _id(op, p) != op.cid]

    if op.action == "folder_add":
        folder.exclude_peers = keep(folder.exclude_peers)
        if all(_id(op, p) != op.cid for p in [*folder.include_peers, *folder.pinned_peers]):
            folder.include_peers = [*folder.include_peers, peer]
    else:
        folder.include_peers = keep(folder.include_peers)
        folder.pinned_peers = keep(folder.pinned_peers)
        if _dynamic(folder):
            folder.exclude_peers = [*keep(folder.exclude_peers), peer]
        elif not (folder.include_peers or folder.pinned_peers):
            raise GramgrepError(
                "FOLDER_EMPTY", "Removing the last chat would empty this folder. Use delete_folder."
            )


async def change_folder(op: Mutation, folder_id: int | None, title: str | None) -> dict[str, Any]:
    """The caller holds the per-context lock throughout fetch, edit, and mirror update."""
    if op.action != "create_folder":
        positive_id(folder_id, "folder_id")
    peer = await input_peer(op.client, op.entity) if op.cid is not None else None
    response = await op.read(functions.messages.GetDialogFiltersRequest())
    filters = {f.id: f for f in response.filters if not isinstance(f, types.DialogFilterDefault)}
    if op.action == "create_folder":
        if peer is None:
            raise GramgrepError("INVALID_ARGUMENT", "Creating a folder requires chat.")
        folder_id = next((i for i in range(2, 256) if i not in filters), None)
        if folder_id is None:
            raise GramgrepError("FOLDER_LIMIT", "No unused folder ID is available.")
        folder = types.DialogFilter(
            folder_id,
            types.TextWithEntities(title or "", []),
            pinned_peers=[],
            include_peers=[peer],
            exclude_peers=[],
        )
    else:
        folder_id = positive_id(folder_id, "folder_id")
        existing = filters.get(folder_id)
        if existing is None:
            raise GramgrepError("FOLDER_NOT_FOUND", "This folder does not exist.")
        if not isinstance(existing, types.DialogFilter):
            raise GramgrepError("UNSUPPORTED_FOLDER", "Shared chat lists cannot be edited.")
        _check_scope(op, existing)
        folder = copy(existing)
        if op.action == "rename_folder":
            folder.title = types.TextWithEntities(title or "", [])
        elif op.action in {"folder_add", "folder_remove"}:
            _membership(op, folder, peer)
    op.detail.update(folder_id=folder_id)
    delete = op.action == "delete_folder"
    await op.apply(functions.messages.UpdateDialogFilterRequest(folder_id, filter=None if delete else folder))
    if not op.ctx.policy.enabled:
        if delete:
            del filters[folder_id]
        else:
            filters[folder_id] = folder
        rows = [
            folder_to_mirror_row(op.label, serialize_folder(f, self_user_id=op.self_id))
            for f in filters.values()
        ]
        membership = None
        if op.action != "rename_folder":
            membership = (folder_id, op.cid, op.action in {"create_folder", "folder_add"})
        await asyncio.to_thread(
            safe_mirror_call,
            op.ctx.mirror,
            "replace_folders_for_account",
            op.label,
            rows,
            membership=membership,
        )
    return {"folder_id": folder_id}
