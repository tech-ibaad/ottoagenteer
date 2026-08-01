"""Modal asking the human to approve, edit, or deny one external action.

The reviewer can rewrite the fields the requesting tool marked editable —
an email's subject and body, a tweet's text — and those edits are what get
sent, because the tool acts on ``ApprovalRecord.approved_payload`` rather
than rebuilding its own arguments.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, Pretty, Static, TextArea

#: Editable fields longer than this get a multi-line editor.
_LONG_FIELD = 120


@dataclass(slots=True)
class ApprovalOutcome:
    """What the reviewer decided."""

    approved: bool
    reason: str = ""
    edits: dict[str, Any] = field(default_factory=dict)
    #: Approve every further request for this action this session.
    trust: bool = False


class ApprovalModal(ModalScreen[ApprovalOutcome]):
    """Dismisses with an :class:`ApprovalOutcome`."""

    # No auto-focus: keeps the single-key bindings live on open. Tab or "e"
    # reaches the editors; ctrl+s approves from inside one.
    AUTO_FOCUS = ""

    BINDINGS = [
        ("a", "approve", "Approve"),
        ("ctrl+s", "approve", "Approve with edits"),
        ("d", "deny", "Deny"),
        ("e", "edit", "Edit"),
        ("t", "approve_trusted", "Approve + trust action"),
        ("escape", "deny", "Deny"),
    ]

    def __init__(self, payload: dict[str, Any], *, requested_by: str = "") -> None:
        super().__init__()
        self._payload = payload
        self._requested_by = requested_by or str(payload.get("requested_by", "unknown"))
        self._action = str(payload.get("action", "?"))
        detail = payload.get("detail")
        self._detail: dict[str, Any] = detail if isinstance(detail, dict) else {}
        editable = payload.get("editable_fields") or ()
        self._editable = [f for f in editable if f in self._detail]
        self._editors: dict[str, Input | TextArea] = {}

    def compose(self) -> ComposeResult:
        with Vertical(id="approval-dialog", classes="modal-dialog"):
            yield Label("Approval required", classes="modal-title")
            yield Label(f"Action: {self._action}", classes="modal-field")
            yield Label(f"Requested by: {self._requested_by}", classes="modal-field")
            yield Label(str(self._payload.get("summary", "")), classes="modal-summary")
            with VerticalScroll(id="approval-detail"):
                if self._editable:
                    yield Static(
                        "Editable — your changes are what get sent (e to edit, ctrl+s to send):",
                        classes="modal-hint",
                    )
                    for name in self._editable:
                        value = str(self._detail.get(name) or "")
                        yield Label(name, classes="modal-field-label")
                        self._editors[name] = self._editor_for(name, value)
                        yield self._editors[name]
                    readonly = {k: v for k, v in self._detail.items() if k not in self._editable}
                    if readonly:
                        yield Static("Fixed:", classes="modal-hint")
                        yield Pretty(readonly)
                else:
                    yield Pretty(self._detail)
            yield Input(placeholder="Reason (optional)", id="approval-reason")
            with Horizontal(classes="modal-buttons"):
                yield Button("Approve (a)", variant="success", id="approve")
                yield Button("Deny (d)", variant="error", id="deny")
                yield Button("Approve + trust (t)", variant="warning", id="trust")

    def _editor_for(self, name: str, value: str) -> Input | TextArea:
        if len(value) > _LONG_FIELD or "\n" in value:
            editor = TextArea(value, id=f"edit-{name}", classes="modal-editor")
            editor.show_line_numbers = False
            return editor
        return Input(value=value, id=f"edit-{name}", classes="modal-editor")

    # -- helpers ---------------------------------------------------------------

    def _reason(self) -> str:
        return self.query_one("#approval-reason", Input).value.strip()

    def _edits(self) -> dict[str, Any]:
        """Only fields the reviewer actually changed."""
        edits: dict[str, Any] = {}
        for name, editor in self._editors.items():
            current = editor.text if isinstance(editor, TextArea) else editor.value
            if current != str(self._detail.get(name) or ""):
                edits[name] = current
        return edits

    # -- actions ---------------------------------------------------------------

    def action_approve(self) -> None:
        self.dismiss(ApprovalOutcome(approved=True, reason=self._reason(), edits=self._edits()))

    def action_approve_trusted(self) -> None:
        self.dismiss(
            ApprovalOutcome(
                approved=True, reason=self._reason(), edits=self._edits(), trust=True
            )
        )

    def action_deny(self) -> None:
        self.dismiss(ApprovalOutcome(approved=False, reason=self._reason()))

    def action_edit(self) -> None:
        for editor in self._editors.values():
            editor.focus()
            return
        self.notify("Nothing in this request is editable.", severity="warning")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "deny":
            self.action_deny()
        elif event.button.id == "trust":
            self.action_approve_trusted()
        else:
            self.action_approve()
