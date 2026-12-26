"""Safe declarative read-only multi-step pipeline tool: batch."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any

from mcp.server.mcpserver import Image
from mcp.types import TextContent

from gramgrep.models import CallTimer, GramgrepError, ok_response
from gramgrep.security import require_tool_enabled
from gramgrep.tools.chat_tools import tg_chats_impl
from gramgrep.tools.context import AppContext
from gramgrep.tools.health_tools import tg_health_impl
from gramgrep.tools.media_tools import tg_media_impl
from gramgrep.tools.message_tools import tg_messages_impl
from gramgrep.tools.search_tools import tg_people_impl, tg_search_impl
from gramgrep.tools.serializers import unwrap_error
from gramgrep.tools.sql_tools import tg_sql_impl
from gramgrep.tools.write_tools import tg_draft_impl

_MIN_STEPS = 1
_MAX_STEPS = 8
_MAX_FOR_EACH_ITEMS = 15
_MIN_MAX_BYTES = 4096
_MAX_MAX_BYTES = 200_000
_MAX_BATCH_IMAGES = 2
_TIMEOUT_GUARD_SEC = 3.0

_STEP_ID_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")
_EXACT_REF_RE = re.compile(r"^\$([A-Za-z_][A-Za-z0-9_]*(?:(?:\.[A-Za-z0-9_\-]+)|(?:\[\-?\d+\]))*)$")
_INLINE_TEMPLATE_RE = re.compile(
    r"\{\$([A-Za-z_][A-Za-z0-9_.\[\]\-]*)\}|\$\{([A-Za-z_][A-Za-z0-9_.\[\]\-]*)\}"
)
_PATH_TOKEN_RE = re.compile(r"[^.\[\]]+")

_ALLOWED_MEDIA_ACTIONS: frozenset[str] = frozenset({"info", "transcribe", "sheet"})
_ALLOWED_DRAFT_ACTIONS: frozenset[str] = frozenset({"list"})
_WHERE_OPS: frozenset[str] = frozenset({"gt", "gte", "lt", "lte", "ne", "in", "contains", "exists"})
_PRIMARY_LIST_KEYS: tuple[str, ...] = (
    "messages",
    "chats",
    "results",
    "drafts",
    "contacts",
    "aliases",
    "photos",
    "stories",
    "rows",
)
_RATE_LIMIT_CODES: frozenset[str] = frozenset({"RATE_LIMITED", "FLOOD_WAIT"})
_SECURITY_PROPAGATE_CODES: frozenset[str] = frozenset(
    {"BATCH_TOOL_FORBIDDEN", "SQL_DISABLED_WITH_CHAT_ALLOWLIST"}
)

_MISSING = object()

_TOOL_DISPATCH: dict[str, tuple[Callable[..., Awaitable[Any]], frozenset[str]]] = {
    "sql": (tg_sql_impl, frozenset({"sql", "params", "max_rows"})),
    "chats": (
        tg_chats_impl,
        frozenset(
            {
                "chat",
                "account",
                "chat_type",
                "unread_only",
                "unmuted_only",
                "archived",
                "folder",
                "include",
                "include_last_message",
                "limit",
                "cursor",
                "sync_to_db",
            }
        ),
    ),
    "messages": (
        tg_messages_impl,
        frozenset(
            {
                "chat",
                "chats",
                "after_map",
                "unread_only",
                "account",
                "topic_id",
                "ids",
                "after_id",
                "before_id",
                "around_id",
                "comments_of",
                "saved_peer",
                "saved_tag",
                "context_size",
                "query",
                "from_user",
                "from_date",
                "to_date",
                "kind",
                "include",
                "reverse",
                "limit",
                "sync_to_db",
            }
        ),
    ),
    "search": (
        tg_search_impl,
        frozenset(
            {
                "query",
                "scope",
                "account",
                "limit",
                "cursor",
                "check_only",
                "unmuted_only",
                "exclude_channels",
                "chat_type",
                "folder",
                "from_date",
                "to_date",
            }
        ),
    ),
    "people": (
        tg_people_impl,
        frozenset({"action", "query", "account", "story_scope", "limit", "cursor"}),
    ),
    "media": (
        tg_media_impl,
        frozenset(
            {
                "chat",
                "msg_id",
                "action",
                "account",
                "msg_ids",
                "story_id",
                "story_ids",
                "profile_photo_index",
                "targets",
                "from_date",
                "to_date",
                "topic_id",
                "limit",
                "cursor",
            }
        ),
    ),
    "draft": (
        tg_draft_impl,
        frozenset({"action", "account", "chat"}),
    ),
    "health": (tg_health_impl, frozenset()),
}


def _normalize_batch_tool(raw_tool: str, *, tool_prefix: str = "") -> str:
    """Resolve canonical unprefixed tool name, accepting active TG_TOOL_PREFIX and legacy tg_ aliases."""
    name = raw_tool.strip()
    if name in _TOOL_DISPATCH:
        return name
    if tool_prefix and name.startswith(tool_prefix):
        stripped = name[len(tool_prefix) :]
        if stripped in _TOOL_DISPATCH:
            return stripped
    if name.startswith("tg_") and name[3:] in _TOOL_DISPATCH:
        return name[3:]
    return name


def _has_ref_syntax(text: str) -> bool:
    return bool(_EXACT_REF_RE.match(text) or _INLINE_TEMPLATE_RE.search(text))


def _strict_eq(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return (type(a) is type(b)) and (a == b)
    return bool(a == b)


def _get_nested(obj: Any, dotted_path: str) -> tuple[bool, Any]:
    if isinstance(obj, dict) and dotted_path in obj:
        return True, obj[dotted_path]
    cur: Any = obj
    for part in dotted_path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return False, None
    return True, cur


def _validate_where(where: Any, *, step_id: str) -> None:
    if where is None:
        return
    if not isinstance(where, dict):
        raise GramgrepError("INVALID_ARGUMENT", f"Step '{step_id}': 'where' must be an object.")
    for field, cond in where.items():
        if not isinstance(field, str) or not field.strip():
            raise GramgrepError(
                "INVALID_ARGUMENT", f"Step '{step_id}': 'where' keys must be non-empty strings."
            )
        if isinstance(cond, dict):
            if not cond:
                raise GramgrepError(
                    "INVALID_ARGUMENT",
                    f"Step '{step_id}': operator object for where['{field}'] must not be empty.",
                )
            unknown = [k for k in cond if k not in _WHERE_OPS]
            if unknown:
                raise GramgrepError(
                    "INVALID_ARGUMENT",
                    f"Step '{step_id}': unsupported where operator(s) {', '.join(unknown)}. "
                    f"Supported: {', '.join(sorted(_WHERE_OPS))}.",
                )
            if "in" in cond and not isinstance(cond["in"], (list, tuple, set)):
                raise GramgrepError(
                    "INVALID_ARGUMENT",
                    f"Step '{step_id}': where['{field}'].in must be a list.",
                )


def _matches_where(item: dict[str, Any], where: dict[str, Any]) -> bool:
    for field, cond in where.items():
        found, val = _get_nested(item, field)
        if isinstance(cond, dict):
            for op, op_val in cond.items():
                if op == "exists":
                    want_exists = bool(op_val)
                    has_value = found and val is not None
                    if has_value != want_exists:
                        return False
                elif op == "ne":
                    if found and _strict_eq(val, op_val):
                        return False
                elif op in {"gt", "gte", "lt", "lte"}:
                    if not found or val is None or isinstance(val, bool) or isinstance(op_val, bool):
                        return False
                    try:
                        if op == "gt" and not (val > op_val):
                            return False
                        if op == "gte" and not (val >= op_val):
                            return False
                        if op == "lt" and not (val < op_val):
                            return False
                        if op == "lte" and not (val <= op_val):
                            return False
                    except TypeError:
                        return False
                elif op == "in":
                    if not found or not any(_strict_eq(val, cand) for cand in op_val):
                        return False
                elif op == "contains":
                    if not found or val is None:
                        return False
                    if isinstance(val, str):
                        if str(op_val).lower() not in val.lower():
                            return False
                    elif isinstance(val, (list, tuple, set)):
                        if not any(_strict_eq(elem, op_val) for elem in val):
                            return False
                    else:
                        return False
        else:
            if cond is None:
                if found and val is not None:
                    return False
            elif not found or not _strict_eq(val, cond):
                return False
    return True


def _where_targets_source(where: dict[str, Any] | None, source_items: list[Any]) -> bool:
    if not where or not source_items:
        return False
    dict_items = [x for x in source_items if isinstance(x, dict)]
    if not dict_items:
        return False
    available_keys = {k for d in dict_items for k in d}
    for field_path in where:
        root_key = field_path.split(".", 1)[0]
        if root_key not in available_keys:
            return False
    return True


def _find_primary_list_key(data: dict[str, Any]) -> str | None:
    for key in _PRIMARY_LIST_KEYS:
        if key in data and isinstance(data[key], list):
            return key
    return None


def _apply_where_to_result(data: Any, where: dict[str, Any] | None) -> Any:
    if not where:
        return data
    if isinstance(data, list):
        return [it for it in data if isinstance(it, dict) and _matches_where(it, where)]
    if isinstance(data, dict):
        list_key = _find_primary_list_key(data)
        if list_key is not None:
            raw_list = data[list_key]
            if raw_list and all(isinstance(x, dict) for x in raw_list):
                out = dict(data)
                out[list_key] = [it for it in raw_list if _matches_where(it, where)]
                return out
    return data


def _project_dict(d: dict[str, Any], fields: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for f in fields:
        found, val = _get_nested(d, f)
        if found:
            out[f] = val
    return out


def _apply_select(data: Any, select: list[str] | None) -> Any:
    if not select:
        return data
    if isinstance(data, list):
        return [_project_dict(it, select) if isinstance(it, dict) else it for it in data]
    if isinstance(data, dict):
        list_key = _find_primary_list_key(data)
        if list_key is not None:
            # If caller explicitly selected top-level wrapper keys (e.g. ["chat_id", "messages"]),
            # project the wrapper; otherwise project each dict inside the primary list.
            if all(k in data for k in select):
                return _project_dict(data, select)
            raw_list = data[list_key]
            if not raw_list or any(isinstance(x, dict) for x in raw_list):
                out = dict(data)
                out[list_key] = [_project_dict(it, select) if isinstance(it, dict) else it for it in raw_list]
                return out
        return _project_dict(data, select)
    return data


def _resolve_path(
    path_expr: str,
    env: dict[str, Any],
    *,
    item: Any = _MISSING,
    index: int | None = None,
) -> tuple[bool, bool, Any]:
    """Resolve a path like 'unread.chats[0].id' or 'item.id'.

    Returns `(root_found, value_found, value)`.
    """
    parts = _PATH_TOKEN_RE.findall(path_expr)
    if not parts:
        return False, False, None

    root = parts[0]
    if root == "item" and item is not _MISSING:
        cur: Any = item
    elif root == "index" and index is not None:
        cur = index
    elif root in env:
        cur = env[root]
    else:
        return False, False, None

    for seg in parts[1:]:
        if isinstance(cur, dict):
            if seg in cur:
                cur = cur[seg]
            else:
                return True, False, None
        elif isinstance(cur, (list, tuple)):
            if seg.lstrip("-").isdigit():
                idx = int(seg)
                if -len(cur) <= idx < len(cur):
                    cur = cur[idx]
                else:
                    return True, False, None
            else:
                return True, False, None
        else:
            return True, False, None

    return True, True, cur


def _resolve_value(
    val: Any,
    env: dict[str, Any],
    *,
    item: Any = _MISSING,
    index: int | None = None,
) -> Any:
    if isinstance(val, dict):
        return {k: _resolve_value(v, env, item=item, index=index) for k, v in val.items()}
    if isinstance(val, list):
        return [_resolve_value(v, env, item=item, index=index) for v in val]
    if isinstance(val, str):
        exact = _EXACT_REF_RE.match(val)
        if exact is not None:
            root_ok, val_ok, resolved = _resolve_path(exact.group(1), env, item=item, index=index)
            if not root_ok:
                raise GramgrepError(
                    "BATCH_REF_ERROR", f"Reference '{val}' points to an unknown step or variable."
                )
            return resolved if val_ok else None

        if _INLINE_TEMPLATE_RE.search(val):

            def _sub(match: re.Match[str]) -> str:
                expr = match.group(1) or match.group(2)
                root_ok, val_ok, resolved = _resolve_path(expr, env, item=item, index=index)
                if not root_ok:
                    raise GramgrepError(
                        "BATCH_REF_ERROR",
                        f"Template reference '{match.group(0)}' points to an unknown step or variable.",
                    )
                if not val_ok or resolved is None:
                    return ""
                if isinstance(resolved, (str, int, float, bool)):
                    return str(resolved)
                raise GramgrepError(
                    "BATCH_REF_ERROR",
                    f"Cannot interpolate non-scalar value for '{match.group(0)}' into string template.",
                )

            return _INLINE_TEMPLATE_RE.sub(_sub, val)
    return val


def _check_tool_and_action(
    ctx: AppContext,
    *,
    tool: str,
    args: dict[str, Any],
    step_id: str,
    is_static: bool,
) -> None:
    if tool not in _TOOL_DISPATCH:
        raise GramgrepError(
            "BATCH_TOOL_FORBIDDEN",
            f"Step '{step_id}': tool '{tool}' is not allowed inside batch.",
        )
    if tool not in ctx.config.security.exposed_tools:
        raise GramgrepError(
            "BATCH_TOOL_FORBIDDEN",
            f"Step '{step_id}': tool '{tool}' is disabled by server security policy.",
        )
    if tool == "sql" and ctx.policy.enabled:
        raise GramgrepError(
            "SQL_DISABLED_WITH_CHAT_ALLOWLIST",
            "sql is disabled when TELEGRAM_ALLOWED_CHAT_IDS is set; use chats and messages.",
        )

    if tool == "media":
        raw_act = args.get("action", "info")
        if is_static and isinstance(raw_act, str) and _has_ref_syntax(raw_act):
            return
        act_norm = raw_act.strip().lower() if isinstance(raw_act, str) else ""
        if act_norm not in _ALLOWED_MEDIA_ACTIONS:
            raise GramgrepError(
                "BATCH_TOOL_FORBIDDEN",
                f"Step '{step_id}': media action '{raw_act}' is forbidden inside batch; "
                f"allowed actions: {', '.join(sorted(_ALLOWED_MEDIA_ACTIONS))}.",
            )
    elif tool == "draft":
        raw_act = args.get("action", "list")
        if is_static and isinstance(raw_act, str) and _has_ref_syntax(raw_act):
            return
        act_norm = raw_act.strip().lower() if isinstance(raw_act, str) else ""
        if act_norm not in _ALLOWED_DRAFT_ACTIONS:
            raise GramgrepError(
                "BATCH_TOOL_FORBIDDEN",
                f"Step '{step_id}': draft action '{raw_act}' is forbidden inside batch; "
                "only action='list' is allowed.",
            )


def _validate_steps(ctx: AppContext, steps: Any) -> list[dict[str, Any]]:
    if not isinstance(steps, list) or not (_MIN_STEPS <= len(steps) <= _MAX_STEPS):
        raise GramgrepError(
            "INVALID_ARGUMENT",
            f"steps must be a list of {_MIN_STEPS} to {_MAX_STEPS} step definitions.",
        )

    seen_ids: set[str] = set()
    validated: list[dict[str, Any]] = []

    for idx, raw_step in enumerate(steps):
        if not isinstance(raw_step, dict):
            raise GramgrepError("INVALID_ARGUMENT", f"Step at index {idx} must be an object.")
        step_id = raw_step.get("id")
        if not isinstance(step_id, str) or not _STEP_ID_RE.match(step_id):
            raise GramgrepError(
                "INVALID_ARGUMENT",
                f"Step at index {idx} requires an alphanumeric/underscore 'id' (got {step_id!r}).",
            )
        if step_id in {"item", "index"}:
            raise GramgrepError(
                "INVALID_ARGUMENT",
                f"Step id '{step_id}' is reserved; choose a different identifier.",
            )
        if step_id in seen_ids:
            raise GramgrepError("INVALID_ARGUMENT", f"Duplicate step id '{step_id}'.")
        seen_ids.add(step_id)

        raw_tool = raw_step.get("tool")
        if not isinstance(raw_tool, str) or not raw_tool.strip():
            raise GramgrepError("INVALID_ARGUMENT", f"Step '{step_id}' requires a 'tool' name.")
        tool = _normalize_batch_tool(raw_tool, tool_prefix=ctx.config.tool_prefix)

        args = raw_step.get("args")
        if args is None:
            args = {}
        elif not isinstance(args, dict):
            raise GramgrepError("INVALID_ARGUMENT", f"Step '{step_id}': 'args' must be an object.")

        _check_tool_and_action(ctx, tool=tool, args=args, step_id=step_id, is_static=True)

        _, allowed_args = _TOOL_DISPATCH[tool]
        unknown_args = sorted(k for k in args if k not in allowed_args)
        if unknown_args:
            raise GramgrepError(
                "INVALID_ARGUMENT",
                f"Step '{step_id}': unsupported argument(s) for {tool}: {', '.join(unknown_args)}.",
            )

        for_each = raw_step.get("for_each")
        if for_each is not None:
            if not isinstance(for_each, str) or not for_each.strip().startswith("$"):
                raise GramgrepError(
                    "INVALID_ARGUMENT",
                    f"Step '{step_id}': 'for_each' must be a reference string starting with '$'.",
                )
            for_each = for_each.strip()

        raw_limit = raw_step.get("limit", _MAX_FOR_EACH_ITEMS)
        if isinstance(raw_limit, bool) or not isinstance(raw_limit, int):
            raise GramgrepError("INVALID_ARGUMENT", f"Step '{step_id}': 'limit' must be an integer.")
        eff_limit = max(1, min(raw_limit, _MAX_FOR_EACH_ITEMS))

        where = raw_step.get("where")
        _validate_where(where, step_id=step_id)

        select = raw_step.get("select")
        if select is not None:
            if not isinstance(select, list) or not all(isinstance(s, str) and s.strip() for s in select):
                raise GramgrepError(
                    "INVALID_ARGUMENT",
                    f"Step '{step_id}': 'select' must be a list of non-empty field names.",
                )
            select = [s.strip() for s in select]

        continue_on_error = raw_step.get("continue_on_error")
        if continue_on_error is None:
            eff_continue = for_each is not None
        else:
            eff_continue = bool(continue_on_error)

        validated.append(
            {
                "id": step_id,
                "tool": tool,
                "args": dict(args),
                "for_each": for_each,
                "limit": eff_limit,
                "where": where,
                "select": select,
                "continue_on_error": eff_continue,
            }
        )

    return validated


def _remaining_timeout_sec(ctx: AppContext, timer: CallTimer) -> float | None:
    timeout_sec = timer.timeout_sec
    if timeout_sec is None or timeout_sec <= 0:
        cfg_timeout = ctx.config.tool_timeout_sec
        timeout_sec = cfg_timeout if cfg_timeout and cfg_timeout > 0 else None
    if timeout_sec is None:
        return None
    return timeout_sec - (time.monotonic() - timer.started_monotonic)


async def _invoke_subtool(
    ctx: AppContext,
    *,
    timer: CallTimer,
    tool: str,
    args: dict[str, Any],
    step_id: str,
) -> tuple[Any, dict[str, Any], list[Image]]:
    _check_tool_and_action(ctx, tool=tool, args=args, step_id=step_id, is_static=False)

    impl_fn, _ = _TOOL_DISPATCH[tool]
    call_args = dict(args)
    if tool == "media":
        call_args["action"] = str(call_args.get("action", "info")).strip().lower()
    elif tool == "draft":
        call_args["action"] = "list"

    try:
        raw_out = await impl_fn(ctx, timer=timer, **call_args)
    except GramgrepError:
        raise
    except TypeError as exc:
        raise GramgrepError("INVALID_ARGUMENT", f"Step '{step_id}' ({tool}): {exc}") from exc
    except Exception as exc:
        raise unwrap_error(
            exc, account=call_args.get("account"), category="default", floodgate=ctx.floodgate
        ) from exc

    sub_images: list[Image] = []
    text_payload: str | None = None
    if isinstance(raw_out, list):
        for part in raw_out:
            if isinstance(part, Image):
                sub_images.append(part)
            elif isinstance(part, TextContent):
                text_payload = part.text
            elif isinstance(part, str) and text_payload is None:
                text_payload = part
    elif isinstance(raw_out, str):
        text_payload = raw_out

    if text_payload is None:
        return None, {}, sub_images

    parsed = json.loads(text_payload)
    if not parsed.get("ok", True):
        err = parsed.get("error") or {}
        raise GramgrepError(
            str(err.get("code", "SUBTOOL_ERROR")),
            str(err.get("message", "Subtool failed.")),
            retry_after_sec=err.get("retry_after_sec"),
            detail=err.get("detail") if isinstance(err.get("detail"), dict) else None,
        )

    return parsed.get("data"), dict(parsed.get("meta") or {}), sub_images


def _shrink_list(items: list[Any]) -> bool:
    if not items:
        return False
    drop = max(1, len(items) // 4) if len(items) > 8 else 1
    del items[-drop:]
    return True


def _trim_one_unit(results: dict[str, Any], errors: list[dict[str, Any]]) -> bool:
    # Trim trailing items from the latest step with shrinkable list content first.
    for key in reversed(list(results.keys())):
        val = results[key]
        if isinstance(val, list) and val:
            tail = val[-1]
            if isinstance(tail, dict):
                pk = _find_primary_list_key(tail)
                if pk is not None and isinstance(tail[pk], list) and len(tail[pk]) > 1:
                    if _shrink_list(tail[pk]):
                        return True
            if _shrink_list(val):
                return True
        elif isinstance(val, dict):
            pk = _find_primary_list_key(val)
            if pk is not None and isinstance(val[pk], list) and val[pk]:
                if _shrink_list(val[pk]):
                    return True
    if errors:
        return _shrink_list(errors)
    return False


def _truncate_long_strings(obj: Any, *, max_len: int) -> bool:
    changed = False
    if isinstance(obj, dict):
        for k in reversed(list(obj.keys())):
            v = obj[k]
            if isinstance(v, str) and len(v) > max_len:
                obj[k] = v[: max(16, max_len - 12)] + "…[truncated]"
                changed = True
            elif isinstance(v, (dict, list)):
                if _truncate_long_strings(v, max_len=max_len):
                    changed = True
    elif isinstance(obj, list):
        for i in range(len(obj) - 1, -1, -1):
            v = obj[i]
            if isinstance(v, str) and len(v) > max_len:
                obj[i] = v[: max(16, max_len - 12)] + "…[truncated]"
                changed = True
            elif isinstance(v, (dict, list)):
                if _truncate_long_strings(v, max_len=max_len):
                    changed = True
    return changed


def _serialize_within_budget(
    results: dict[str, Any],
    errors: list[dict[str, Any]],
    *,
    timer: CallTimer,
    steps_completed: int,
    steps_total: int,
    truncated: bool,
    extra_meta: dict[str, Any],
    max_bytes: int,
) -> str:
    meta = dict(extra_meta)
    meta["steps_completed"] = steps_completed
    meta["steps_total"] = steps_total

    def _render(is_trunc: bool) -> str:
        return ok_response(
            {"results": results, "errors": errors},
            timer=timer,
            returned=steps_completed,
            truncated=is_trunc,
            extra_meta=meta,
        )

    out = _render(truncated)
    if len(out.encode("utf-8")) <= max_bytes:
        return out

    truncated = True
    meta["trimmed_for_max_bytes"] = True
    out = _render(True)

    # Phase 1: shrink trailing list items from back to front.
    for _ in range(256):
        if len(out.encode("utf-8")) <= max_bytes:
            return out
        if not _trim_one_unit(results, errors):
            break
        out = _render(True)

    # Phase 2: truncate oversized scalar strings inside remaining entries.
    for str_cap in (512, 160, 48):
        if len(out.encode("utf-8")) <= max_bytes:
            return out
        if _truncate_long_strings(results, max_len=str_cap) or _truncate_long_strings(
            errors, max_len=str_cap
        ):
            out = _render(True)

    # Phase 3: drop trailing step keys as last resort so budget is never exceeded.
    while len(out.encode("utf-8")) > max_bytes and results:
        last_key = next(reversed(results))
        del results[last_key]
        out = _render(True)

    return out


async def tg_batch_impl(
    ctx: AppContext,
    *,
    steps: list[dict[str, Any]],
    max_bytes: int = 96_000,
    timer: CallTimer | None = None,
) -> str | list[TextContent | Image]:
    require_tool_enabled(ctx.config.security, "batch")
    if timer is None:
        cfg_t = ctx.config.tool_timeout_sec
        timer = CallTimer(cfg_t if cfg_t and cfg_t > 0 else None)

    clamped_max_bytes = max(_MIN_MAX_BYTES, min(int(max_bytes), _MAX_MAX_BYTES))
    validated_steps = _validate_steps(ctx, steps)

    env: dict[str, Any] = {}
    results: dict[str, Any] = {}
    errors: list[dict[str, Any]] = []
    collected_images: list[Image] = []
    truncated = False
    extra_meta: dict[str, Any] = {}
    steps_completed = 0
    stop_pipeline = False

    def _collect_images(sub_images: list[Image]) -> None:
        nonlocal truncated
        for img in sub_images:
            if len(collected_images) < _MAX_BATCH_IMAGES:
                collected_images.append(img)
            else:
                truncated = True
                extra_meta["images_truncated"] = True

    for step in validated_steps:
        if stop_pipeline:
            break

        rem = _remaining_timeout_sec(ctx, timer)
        if rem is not None and rem < _TIMEOUT_GUARD_SEC:
            truncated = True
            extra_meta["stopped_reason"] = "timeout_budget"
            break

        step_id: str = step["id"]
        tool: str = step["tool"]
        raw_args: dict[str, Any] = step["args"]
        for_each: str | None = step["for_each"]
        step_limit: int = step["limit"]
        where: dict[str, Any] | None = step["where"]
        select: list[str] | None = step["select"]
        continue_on_error: bool = step["continue_on_error"]

        if for_each is None:
            resolved_args = _resolve_value(raw_args, env)
            try:
                sub_data, sub_meta, sub_images = await _invoke_subtool(
                    ctx, timer=timer, tool=tool, args=resolved_args, step_id=step_id
                )
            except GramgrepError as exc:
                if exc.code in _SECURITY_PROPAGATE_CODES:
                    raise
                if exc.code in _RATE_LIMIT_CODES:
                    if results:
                        truncated = True
                        extra_meta["stopped_reason"] = "rate_limited"
                        if exc.retry_after_sec is not None:
                            extra_meta["retry_after_sec"] = round(float(exc.retry_after_sec), 2)
                        break
                    raise
                if continue_on_error:
                    errors.append({"step_id": step_id, "code": exc.code, "message": exc.message})
                    results[step_id] = None
                    env[step_id] = None
                    steps_completed += 1
                    continue
                raise

            _collect_images(sub_images)
            processed = _apply_where_to_result(sub_data, where)
            processed = _apply_select(processed, select)
            results[step_id] = processed
            env[step_id] = processed
            steps_completed += 1

            if sub_meta.get("truncated"):
                truncated = True
            if sub_meta.get("skipped_rate_limited"):
                truncated = True
                extra_meta["stopped_reason"] = "rate_limited"
                if sub_meta.get("retry_after_sec") is not None:
                    extra_meta["retry_after_sec"] = sub_meta["retry_after_sec"]
                stop_pipeline = True
        else:
            root_ok, val_ok, source_val = _resolve_path(for_each[1:], env)
            if not root_ok or not val_ok:
                raise GramgrepError(
                    "BATCH_REF_ERROR",
                    f"Step '{step_id}': for_each reference '{for_each}' could not be resolved.",
                )
            if source_val is None:
                source_items: list[Any] = []
            elif isinstance(source_val, list):
                source_items = list(source_val)
            else:
                raise GramgrepError(
                    "INVALID_ARGUMENT",
                    f"Step '{step_id}': for_each '{for_each}' must resolve to a list, got {type(source_val).__name__}.",
                )

            result_where: dict[str, Any] | None = where
            if _where_targets_source(where, source_items):
                assert where is not None
                source_items = [
                    it for it in source_items if isinstance(it, dict) and _matches_where(it, where)
                ]
                result_where = None

            if len(source_items) > step_limit:
                source_items = source_items[:step_limit]
                truncated = True

            iter_results: list[Any] = []
            for item_idx, item in enumerate(source_items):
                rem = _remaining_timeout_sec(ctx, timer)
                if rem is not None and rem < _TIMEOUT_GUARD_SEC:
                    truncated = True
                    extra_meta["stopped_reason"] = "timeout_budget"
                    stop_pipeline = True
                    break

                resolved_args = _resolve_value(raw_args, env, item=item, index=item_idx)
                try:
                    sub_data, sub_meta, sub_images = await _invoke_subtool(
                        ctx, timer=timer, tool=tool, args=resolved_args, step_id=step_id
                    )
                except GramgrepError as exc:
                    if exc.code in _SECURITY_PROPAGATE_CODES:
                        raise
                    if exc.code in _RATE_LIMIT_CODES:
                        truncated = True
                        extra_meta["stopped_reason"] = "rate_limited"
                        if exc.retry_after_sec is not None:
                            extra_meta["retry_after_sec"] = round(float(exc.retry_after_sec), 2)
                        stop_pipeline = True
                        break
                    if continue_on_error:
                        errors.append(
                            {
                                "step_id": step_id,
                                "index": item_idx,
                                "code": exc.code,
                                "message": exc.message,
                            }
                        )
                        continue
                    raise

                _collect_images(sub_images)
                processed = _apply_where_to_result(sub_data, result_where)
                processed = _apply_select(processed, select)
                if (
                    isinstance(processed, dict)
                    and sub_meta.get("account")
                    and "account" not in processed
                    and (not select or _find_primary_list_key(processed) is not None)
                ):
                    processed = {"account": sub_meta["account"], **processed}
                iter_results.append(processed)

                if sub_meta.get("truncated"):
                    truncated = True
                if sub_meta.get("skipped_rate_limited"):
                    truncated = True
                    extra_meta["stopped_reason"] = "rate_limited"
                    if sub_meta.get("retry_after_sec") is not None:
                        extra_meta["retry_after_sec"] = sub_meta["retry_after_sec"]
                    stop_pipeline = True
                    break

            results[step_id] = iter_results
            env[step_id] = iter_results
            steps_completed += 1

    if collected_images:
        extra_meta["images_returned"] = len(collected_images)

    json_payload = _serialize_within_budget(
        results,
        errors,
        timer=timer,
        steps_completed=steps_completed,
        steps_total=len(validated_steps),
        truncated=truncated,
        extra_meta=extra_meta,
        max_bytes=clamped_max_bytes,
    )

    if collected_images:
        return [TextContent(type="text", text=json_payload), *collected_images]
    return json_payload
