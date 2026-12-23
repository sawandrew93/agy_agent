"""Odoo 19 / 20 JSON-2 API client using stdlib urllib (zero external dependencies).

Uses POST /json/2/<model>/<method> with Bearer API key authentication.
Legacy XML-RPC / JSON-RPC are deprecated starting in Odoo 19.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Callable

from app.schemas import ChatterMessage, TeamInfo, Ticket, UserInfo


class OdooAPIError(RuntimeError):
    """Raised when an Odoo JSON-2 API call fails."""

    def __init__(self, status_code: int, message: str, payload: Any = None) -> None:
        super().__init__(f"Odoo JSON-2 HTTP {status_code}: {message}")
        self.status_code = status_code
        self.payload = payload


def _m2o_id(value: Any) -> int | None:
    if isinstance(value, (list, tuple)) and len(value) >= 1 and value[0]:
        return int(value[0])
    if isinstance(value, int) and value > 0:
        return value
    return None


def _m2o_name(value: Any) -> str | None:
    if isinstance(value, (list, tuple)) and len(value) >= 2 and value[1]:
        return str(value[1])
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


PostJSONFn = Callable[[str, dict[str, str], dict[str, Any], int], tuple[int, str]]


def _default_post_json(
    url: str, headers: dict[str, str], payload: dict[str, Any], timeout: int
) -> tuple[int, str]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        return exc.code, body


class OdooJSON2Client:
    """Thin adapter around the few Odoo models needed by the Helpdesk AI agent."""

    READ_ONLY_METHODS = frozenset({"search_read", "read", "search", "search_count", "fields_get"})

    def __init__(
        self,
        base_url: str,
        api_key: str,
        database: str = "",
        timeout: int = 30,
        module_field: str = "",
        read_only: bool = False,
        post_fn: PostJSONFn | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.database = database
        self.timeout = timeout
        self.module_field = module_field.strip()
        self.read_only = bool(read_only)
        self._post_fn = post_fn or _default_post_json

    def call(
        self,
        model: str,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        context: dict[str, Any] | None = None,
    ) -> Any:
        if not self.base_url or not self.api_key:
            raise ValueError("ODOO_URL and ODOO_API_KEY must be configured")
        if self.read_only and method not in self.READ_ONLY_METHODS:
            raise PermissionError(
                f"Blocked non-read Odoo API call '{model}.{method}' while client is in read-only mode"
            )

        url = f"{self.base_url}/json/2/{model}/{method}"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if self.database:
            headers["X-Odoo-Database"] = self.database

        body: dict[str, Any] = dict(params or {})
        if context is not None:
            body["context"] = context

        status, raw = self._post_fn(url, headers, body, self.timeout)
        try:
            parsed = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            parsed = raw

        if status >= 400:
            msg = parsed.get("message", raw) if isinstance(parsed, dict) else str(parsed)
            raise OdooAPIError(status, msg, payload=parsed)
        return parsed

    def _ticket_fields(self) -> list[str]:
        fields = [
            "id",
            "name",
            "description",
            "team_id",
            "user_id",
            "partner_id",
            "stage_id",
            "tag_ids",
            "properties",
            "create_uid",
            "create_date",
            "write_date",
        ]
        if self.module_field and self.module_field not in fields:
            fields.append(self.module_field)
        return fields

    def _get_team_properties_map(self) -> dict[int, dict[str, dict[str, Any]]]:
        """Cache per-team ticket_properties schemas so hex keys/options resolve to labels."""
        if hasattr(self, "_cached_team_props_map"):
            return self._cached_team_props_map
        props_map: dict[int, dict[str, dict[str, Any]]] = {}
        try:
            rows = self.call(
                "helpdesk.team",
                "search_read",
                {"domain": [], "fields": ["id", "ticket_properties"]},
            )
            for row in rows:
                tid = int(row["id"])
                field_defs: dict[str, dict[str, Any]] = {}
                for prop in row.get("ticket_properties") or []:
                    if not isinstance(prop, dict):
                        continue
                    ptype = prop.get("type")
                    pname = prop.get("name")
                    label = str(prop.get("string") or "").strip()
                    if not pname or not label or ptype == "separator":
                        continue
                    sel_map = {
                        str(k): str(v)
                        for k, v in (prop.get("selection") or [])
                    }
                    field_defs[str(pname)] = {
                        "label": label,
                        "type": ptype,
                        "selection": sel_map,
                    }
                props_map[tid] = field_defs
        except Exception:
            props_map = {}
        self._cached_team_props_map = props_map
        return props_map

    def _resolve_properties(self, team_id: int | None, raw_props: Any) -> dict[str, str]:
        if not team_id or not isinstance(raw_props, dict):
            return {}
        defs = self._get_team_properties_map().get(team_id) or {}
        resolved: dict[str, str] = {}
        for key, val in raw_props.items():
            if val is None or val is False or val == "":
                continue
            info = defs.get(str(key))
            if not info:
                continue
            label = info["label"]
            if info["type"] == "selection":
                resolved[label] = info["selection"].get(str(val), str(val))
            elif isinstance(val, (list, tuple)) and len(val) >= 2:
                resolved[label] = str(val[1])
            elif isinstance(val, bool):
                resolved[label] = "Yes" if val else "No"
            else:
                text = str(val).strip()
                if text:
                    resolved[label] = text
        return resolved

    def _tag_names_map(self, tag_ids: list[int]) -> dict[int, str]:
        unique_ids = sorted({int(tid) for tid in tag_ids if tid})
        if not unique_ids:
            return {}
        rows = self.call(
            "helpdesk.tag",
            "read",
            {"ids": unique_ids, "fields": ["id", "name"]},
        )
        return {int(row["id"]): str(row["name"]) for row in rows if row.get("id") and row.get("name")}

    def _parse_ticket(self, row: dict[str, Any], tag_map: dict[int, str]) -> Ticket:
        team_id = _m2o_id(row.get("team_id"))
        resolved_props = self._resolve_properties(team_id, row.get("properties"))

        module_raw: str | None = None
        if self.module_field and self.module_field in row:
            val = row.get(self.module_field)
            module_raw = _m2o_name(val) or (str(val).strip() if val else None)
        if not module_raw and resolved_props:
            # Auto-pick a property labeled "Module" (case-insensitive) if present for this team.
            for label, val in resolved_props.items():
                if label.strip().lower() == "module":
                    module_raw = val
                    break

        tag_ids = [int(t) for t in (row.get("tag_ids") or []) if isinstance(t, int)]
        tag_names = [tag_map[t] for t in tag_ids if t in tag_map]

        return Ticket(
            id=int(row["id"]),
            name=str(row.get("name") or ""),
            description=str(row.get("description") or ""),
            team_id=team_id,
            team_name=_m2o_name(row.get("team_id")),
            user_id=_m2o_id(row.get("user_id")),
            user_name=_m2o_name(row.get("user_id")),
            partner_id=_m2o_id(row.get("partner_id")),
            partner_name=_m2o_name(row.get("partner_id")),
            stage_id=_m2o_id(row.get("stage_id")),
            stage_name=_m2o_name(row.get("stage_id")),
            tag_names=tag_names,
            module_raw=module_raw,
            properties=resolved_props,
            create_uid=_m2o_id(row.get("create_uid")),
            create_date=str(row.get("create_date") or "") or None,
            write_date=str(row.get("write_date") or "") or None,
        )

    def get_ticket(self, ticket_id: int) -> Ticket | None:
        rows = self.call(
            "helpdesk.ticket",
            "read",
            {"ids": [int(ticket_id)], "fields": self._ticket_fields()},
        )
        if not rows:
            return None
        row = rows[0]
        tag_ids = [int(t) for t in (row.get("tag_ids") or []) if isinstance(t, int)]
        tag_map = self._tag_names_map(tag_ids)
        return self._parse_ticket(row, tag_map)

    def search_tickets(
        self,
        domain: list[Any],
        *,
        limit: int = 100,
        offset: int = 0,
        order: str = "id asc",
    ) -> list[Ticket]:
        rows = self.call(
            "helpdesk.ticket",
            "search_read",
            {
                "domain": domain,
                "fields": self._ticket_fields(),
                "limit": limit,
                "offset": offset,
                "order": order,
            },
        )
        all_tag_ids: list[int] = []
        for row in rows:
            all_tag_ids.extend(int(t) for t in (row.get("tag_ids") or []) if isinstance(t, int))
        tag_map = self._tag_names_map(all_tag_ids)
        return [self._parse_ticket(row, tag_map) for row in rows]

    def get_ticket_messages(self, ticket_id: int, *, limit: int = 100) -> list[ChatterMessage]:
        rows = self.call(
            "mail.message",
            "search_read",
            {
                "domain": [
                    ["model", "=", "helpdesk.ticket"],
                    ["res_id", "=", int(ticket_id)],
                    ["message_type", "in", ["comment", "email"]],
                ],
                "fields": ["id", "body", "message_type", "subtype_id", "author_id", "date"],
                "order": "id asc",
                "limit": limit,
            },
        )
        note_subtype_ids = self._get_note_subtype_ids()
        messages: list[ChatterMessage] = []
        for row in rows:
            subtype_id = _m2o_id(row.get("subtype_id"))
            subtype_name = _m2o_name(row.get("subtype_id"))
            is_note = subtype_id in note_subtype_ids if subtype_id else False
            messages.append(
                ChatterMessage(
                    id=int(row["id"]),
                    body=str(row.get("body") or ""),
                    message_type=str(row.get("message_type") or ""),
                    subtype_name=subtype_name,
                    is_internal_note=is_note,
                    author_id=_m2o_id(row.get("author_id")),
                    author_name=_m2o_name(row.get("author_id")),
                    date=str(row.get("date") or "") or None,
                )
            )
        return messages

    def _get_note_subtype_ids(self) -> set[int]:
        if hasattr(self, "_cached_note_subtype_ids"):
            return self._cached_note_subtype_ids
        rows = self.call(
            "mail.message.subtype",
            "search_read",
            {
                "domain": [["internal", "=", True]],
                "fields": ["id", "name"],
            },
        )
        self._cached_note_subtype_ids = {int(r["id"]) for r in rows if r.get("id")}
        return self._cached_note_subtype_ids

    def list_teams(self) -> list[TeamInfo]:
        rows = self.call(
            "helpdesk.team",
            "search_read",
            {
                "domain": [],
                "fields": ["id", "name", "member_ids"],
                "order": "id asc",
            },
        )
        return [
            TeamInfo(
                id=int(row["id"]),
                name=str(row.get("name") or ""),
                member_ids=[int(uid) for uid in (row.get("member_ids") or []) if isinstance(uid, int)],
            )
            for row in rows
        ]

    def list_active_users(self, user_ids: list[int] | None = None) -> list[UserInfo]:
        domain: list[Any] = [["active", "=", True], ["share", "=", False]]
        if user_ids is not None:
            ids = sorted({int(uid) for uid in user_ids if uid})
            if not ids:
                return []
            domain.append(["id", "in", ids])
        rows = self.call(
            "res.users",
            "search_read",
            {
                "domain": domain,
                "fields": ["id", "name", "active", "login"],
                "order": "id asc",
            },
        )
        return [
            UserInfo(
                id=int(row["id"]),
                name=str(row.get("name") or ""),
                active=bool(row.get("active", True)),
                login=str(row.get("login") or "") or None,
            )
            for row in rows
        ]

    def post_internal_note(self, ticket_id: int, body_html: str) -> int | None:
        """Post an INTERNAL log note (mail.mt_note) so the customer is never emailed."""
        if self.read_only:
            raise PermissionError("Blocked post_internal_note while client is in read-only mode")
        result = self.call(
            "helpdesk.ticket",
            "message_post",
            {
                "ids": [int(ticket_id)],
                "body": body_html,
                "message_type": "comment",
                "subtype_xmlid": "mail.mt_note",
            },
        )
        if isinstance(result, int):
            return result
        if isinstance(result, list) and result and isinstance(result[0], int):
            return result[0]
        if isinstance(result, dict) and isinstance(result.get("id"), int):
            return result["id"]
        return None

    def assign_ticket(
        self,
        ticket_id: int,
        *,
        team_id: int | None = None,
        user_id: int | None = None,
        add_tag_name: str | None = None,
    ) -> None:
        if self.read_only:
            raise PermissionError("Blocked assign_ticket while client is in read-only mode")
        vals: dict[str, Any] = {}
        if team_id is not None:
            vals["team_id"] = int(team_id)
        if user_id is not None:
            vals["user_id"] = int(user_id)
        if add_tag_name:
            tag_id = self._get_or_create_tag(add_tag_name)
            if tag_id:
                vals["tag_ids"] = [[4, tag_id, 0]]
        if not vals:
            return
        self.call(
            "helpdesk.ticket",
            "write",
            {"ids": [int(ticket_id)], "vals": vals},
        )

    def _get_or_create_tag(self, name: str) -> int | None:
        if self.read_only:
            raise PermissionError("Blocked _get_or_create_tag while client is in read-only mode")
        existing = self.call(
            "helpdesk.tag",
            "search_read",
            {"domain": [["name", "=", name]], "fields": ["id"], "limit": 1},
        )
        if existing:
            return int(existing[0]["id"])
        created = self.call("helpdesk.tag", "create", {"vals_list": [{"name": name}]})
        if isinstance(created, list) and created:
            return int(created[0])
        if isinstance(created, int):
            return created
        return None

    def get_ticket_fields_metadata(self) -> dict[str, dict[str, Any]]:
        """Inspect helpdesk.ticket field definitions (useful for locating module fields)."""
        return self.call(
            "helpdesk.ticket",
            "fields_get",
            {"attributes": ["string", "type", "relation", "selection"]},
        )

    def count_open_tickets_by_user(self, user_ids: list[int], solved_stages: list[str]) -> dict[int, int]:
        ids = sorted({int(uid) for uid in user_ids if uid})
        if not ids:
            return {}
        domain: list[Any] = [["user_id", "in", ids]]
        if solved_stages:
            domain.append(["stage_id.name", "not in", solved_stages])
        rows = self.call(
            "helpdesk.ticket",
            "search_read",
            {"domain": domain, "fields": ["user_id"], "limit": 2000},
        )
        counts: dict[int, int] = {uid: 0 for uid in ids}
        for row in rows:
            uid = _m2o_id(row.get("user_id"))
            if uid in counts:
                counts[uid] += 1
        return counts
