"""Regression cases built with the pinned Telethon layer's real constructors."""

from datetime import UTC, datetime

import pytest
from telethon.tl import types as t

from gramgrep.tools.serializers import (
    extract_links,
    extract_media_info,
    serialize_chat,
    serialize_message,
)


def message(**fields):
    return t.Message(id=7, peer_id=t.PeerUser(42), **fields)


def rich(text):
    return t.TextWithEntities(text, [])


def test_todo_with_completions_and_unsupported_media():
    when = datetime(2026, 10, 1, tzinfo=UTC)
    todo = t.MessageMediaToDo(
        t.TodoList(rich("Test\u202e"), [t.TodoItem(4, rich("alpha")), t.TodoItem(9, rich("beta"))]),
        [t.TodoCompletion(9, t.PeerUser(73), when)],
    )
    info = serialize_message(message(media=todo))["media"]
    assert info["type"] == "todo" and info["title"] == "Test"
    assert info["items"] == [
        {"id": 4, "text": "alpha", "completed": False},
        {
            "id": 9,
            "text": "beta",
            "completed": True,
            "completed_by": 73,
            "completed_at": "2026-10-01T00:00:00Z",
        },
    ]

    class MessageMediaFuture:
        photo = True
        access_hash = 123

    for other in (t.MessageMediaUnsupported(), MessageMediaFuture()):
        assert extract_media_info(message(media=other)) == {
            "type": "unsupported",
            "raw_class": type(other).__name__,
        }
    assert extract_media_info(message(media=t.MessageMediaEmpty())) is None


def test_poll_answers_are_joined_by_opaque_option():
    poll = t.MessageMediaPoll(
        t.Poll(1, rich("Choose"), [t.PollAnswer(rich("A"), b"\xff"), t.PollAnswer(rich("B"), b"0")], hash=0),
        t.PollResults(
            total_voters=4,
            results=[
                t.PollAnswerVoters(b"0", chosen=True, voters=1),
                t.PollAnswerVoters(b"\xff", voters=3, correct=True),
            ],
        ),
    )
    info = extract_media_info(message(media=poll))
    assert info["answers"] == [
        {"text": "A", "option": "hex:ff", "voters": 3, "chosen": False, "correct": True},
        {"text": "B", "option": "0", "voters": 1, "chosen": True},
    ]
    assert info["total_voters"] == 4


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("10.0.0.1", []),
        ("127.0.0.1:8080", []),
        ("plan.md", []),
        ("чек-лист.MD", []),
        ("https://example.md", ["https://example.md"]),
        ("t.me/test", ["t.me/test"]),
        ("https://127.0.0.1/page", ["https://127.0.0.1/page"]),
    ],
)
def test_auto_links(raw, expected):
    assert extract_links(message(message="🔗 " + raw, entities=[t.MessageEntityUrl(3, len(raw))])) == expected


def test_links_code_anchors_preview_and_comments():
    msg = message(
        message="🔗 see go example.org",
        entities=[
            t.MessageEntityTextUrl(3, 3, "https://Example.org"),
            t.MessageEntityPre(7, 2, "sh"),
            t.MessageEntityUrl(10, 11),
        ],
        media=t.MessageMediaWebPage(t.WebPage(1, "https://example.org/", "example.org", 0)),
        replies=t.MessageReplies(22, 1, comments=True, channel_id=78),
        reply_to=t.MessageReplyHeader(reply_to_top_id=123, reply_to_msg_id=6, quote_text="Quote"),
    )
    data = serialize_message(msg)
    assert data["anchors"] == [{"text": "see", "url": "https://Example.org"}]
    assert data["links"] == ["https://Example.org"]
    assert data["code"] == [{"text": "go", "language": "sh", "inline": False}]
    assert data["reply_quote"] == "Quote"
    assert data["comments_count"] == 22 and data["discussion_chat_id"] == -1000000000078
    assert data["topic_id"] is None and data["reply_to"] == 6
    assert serialize_message(message(), is_forum=True)["topic_id"] == 1


def test_hidden_edits_plain_text_flags_and_ttl():
    msg = message(message="text", media_unread=True, edit_hide=True, edit_date=datetime.now(UTC))
    data = serialize_message(msg)
    assert "edit_date" not in data and "media_unread" not in data
    msg.edit_hide = False
    assert serialize_message(msg)["edit_date"]
    assert serialize_message(message(action=t.MessageActionSetMessagesTTL(0)))["action"]["period"] == 0


def test_keyboard_types_peer_flags_and_saved_tags():
    reply = t.ReplyKeyboardMarkup([t.KeyboardButtonRow([t.KeyboardButton("send", t.ButtonTypeDefault())])])
    inline = t.ReplyInlineMarkup(
        [t.KeyboardInlineButtonRow([t.KeyboardInlineButton("next", t.InlineButtonTypeCallback(b"\xff"))])]
    )
    assert serialize_message(message(reply_markup=reply), include_buttons=True)["keyboard"] == "reply"
    data = serialize_message(message(reply_markup=inline), include_buttons=True)
    assert data["keyboard"] == "inline" and data["buttons"][0][0]["callback_hex"] == "ff"
    assert serialize_chat(t.User(31, is_self=True))["is_saved_messages"] is True
    assert serialize_chat(t.Channel(31, "dm", t.ChatPhotoEmpty(), None, monoforum=True))["is_monoforum"]
    old = t.Chat(
        12, "old", t.ChatPhotoEmpty(), 0, None, 1, migrated_to=t.InputChannel(31, 0), deactivated=True
    )
    assert serialize_chat(old)["migrated_to"] == -1000000000031
    msg = message(
        saved_peer_id=t.PeerUser(45),
        reactions=t.MessageReactions([t.ReactionCount(t.ReactionEmoji("❤"), 1)], reactions_as_tags=True),
    )
    assert serialize_message(msg)["saved_tags"] == ["❤"]
    assert serialize_message(msg)["saved_peer_id"] == 45
