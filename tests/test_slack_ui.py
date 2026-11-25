"""Phase 4 tests for slack_ui.py in real Slack mode, with a fake Slack client (no network)."""

from types import SimpleNamespace

from triagebot.services import slack_ui

THREAD_TS = "1700000000.000001"


def test_real_mode_uses_the_slack_client(monkeypatch):
    """Posts with buttons become Block Kit, edits drop the buttons, and the thread link comes from Slack."""
    calls = []

    def chat_postMessage(**kwargs):
        """Fake Slack post: remember the arguments and return a ts."""
        calls.append(("post", kwargs))
        return {"ts": "1700000000.000500"}

    def chat_update(**kwargs):
        """Fake Slack edit: remember the arguments."""
        calls.append(("update", kwargs))
        return {"ok": True}

    def chat_getPermalink(**kwargs):
        """Fake Slack permalink lookup."""
        calls.append(("permalink", kwargs))
        return {"permalink": "https://example.slack.com/archives/C_BUGS/p1700000000000001"}

    fake_client = SimpleNamespace(
        chat_postMessage=chat_postMessage, chat_update=chat_update, chat_getPermalink=chat_getPermalink
    )
    monkeypatch.setattr(slack_ui, "_client", fake_client)

    # A card with buttons: text + Block Kit, and Slack's ts comes back.
    ts = slack_ui.post("C_APPROVALS", None, "card text", buttons=slack_ui.approval_buttons(THREAD_TS))
    assert ts == "1700000000.000500"
    kind, kwargs = calls[0]
    assert kind == "post"
    assert kwargs["text"] == "card text"  # also the notification text
    assert kwargs["thread_ts"] is None
    section, actions = kwargs["blocks"]
    assert section["text"]["text"] == "card text"
    assert [button["action_id"] for button in actions["elements"]] == ["approve", "edit", "reject"]
    assert all(button["value"] == THREAD_TS for button in actions["elements"])

    # A plain thread reply: no blocks.
    slack_ui.post("C_BUGS", THREAD_TS, "plain reply")
    assert calls[1][1]["blocks"] is None
    assert calls[1][1]["thread_ts"] == THREAD_TS

    # An edit sends only text, so Slack removes the old buttons.
    slack_ui.update("C_APPROVALS", ts, "card text\n✅ Created")
    assert calls[2] == ("update", {"channel": "C_APPROVALS", "ts": ts, "text": "card text\n✅ Created"})

    # The thread reference is a real Slack link.
    assert slack_ui.thread_reference("C_BUGS", THREAD_TS).startswith("https://")
    assert calls[3] == ("permalink", {"channel": "C_BUGS", "message_ts": THREAD_TS})


def test_real_mode_edit_card_and_form(monkeypatch):
    """v1.1: an edit WITH buttons keeps them (Block Kit), and the Edit form opens with views_open."""
    calls = []
    fake_client = SimpleNamespace(
        chat_update=lambda **kwargs: calls.append(("update", kwargs)),
        views_open=lambda **kwargs: calls.append(("views_open", kwargs)),
    )
    monkeypatch.setattr(slack_ui, "_client", fake_client)

    slack_ui.update("C_APPROVALS", "ts-card", "edited card", buttons=slack_ui.approval_buttons(THREAD_TS))
    kind, kwargs = calls[0]
    assert kind == "update"
    assert kwargs["text"] == "edited card"
    section, actions = kwargs["blocks"]
    assert section["text"]["text"] == "edited card"
    assert [button["action_id"] for button in actions["elements"]] == ["approve", "edit", "reject"]

    view = {"type": "modal", "title": {"type": "plain_text", "text": "Edit ticket draft"}}
    slack_ui.open_modal("trigger-1", view)
    assert calls[1] == ("views_open", {"trigger_id": "trigger-1", "view": view})
