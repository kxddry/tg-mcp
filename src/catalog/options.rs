//! Keep the wire names used in schemas, responses and handler comparisons identical.
use schemars::JsonSchema;
use serde::{Deserialize, Serialize, Serializer};

macro_rules! options {
    ($($name:ident { $($item:ident => $wire:literal),+ $(,)? })+) => {$(
        // Accept string identifiers only, never externally tagged objects.
        #[derive(Clone, Copy, Debug, Eq, Hash, PartialEq, Deserialize, JsonSchema)]
        #[serde(variant_identifier)]
        pub(crate) enum $name {
            $(#[serde(rename = $wire)] $item),+
        }

        impl $name {
            pub(crate) const fn as_str(self) -> &'static str {
                match self { $(Self::$item => $wire),+ }
            }
        }

        impl Serialize for $name {
            fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
                serializer.serialize_str(self.as_str())
            }
        }
    )+};
}

options! {
    BatchFormat {
        Compact => "compact",
        Full => "full",
    }
    Format {
        Compact => "compact",
        Rows => "rows",
        Full => "full",
    }
    View {
        Ids => "ids",
        Brief => "brief",
        Conversation => "conversation",
        Files => "files",
    }
    ChatType {
        User => "user",
        Bot => "bot",
        Group => "group",
        Supergroup => "supergroup",
        Channel => "channel",
        Private => "private",
        Dm => "dm",
        Groups => "groups",
    }
    ChatInfo {
        Full => "full",
        Coverage => "coverage",
        Topics => "topics",
        Participants => "participants",
        Admins => "admins",
        Banned => "banned",
        Drafts => "drafts",
        Stats => "stats",
        Folders => "folders",
        SavedDialogs => "saved_dialogs",
        SavedTags => "saved_tags",
        Migrated => "migrated",
    }
    History {
        Normal => "normal",
        Pinned => "pinned",
        Scheduled => "scheduled",
        Photos => "photos",
        Files => "files",
        Voice => "voice",
        Links => "links",
        Calls => "calls",
    }
    Include {
        Reactions => "reactions",
        Buttons => "buttons",
        ReadBy => "read_by",
        Stats => "stats",
        TranscriptSource => "transcript_source",
    }
    Scope {
        MyChats => "my_chats",
        PublicChats => "public_chats",
        PublicPosts => "public_posts",
    }
    Person {
        Resolve => "resolve",
        Profile => "profile",
        Contacts => "contacts",
        Aliases => "aliases",
        CommonChats => "common_chats",
        Photos => "photos",
        Stories => "stories",
        StoryViewers => "story_viewers",
    }
    Stories {
        Active => "active",
        Pinned => "pinned",
        Archive => "archive",
        Feed => "feed",
    }
    MediaAction {
        Info => "info",
        View => "view",
        Sheet => "sheet",
        Download => "download",
        Transcribe => "transcribe",
        Inspect => "inspect",
    }
    Event {
        New => "new",
        Edit => "edit",
        Delete => "delete",
        Reaction => "reaction",
    }
    DraftAction {
        List => "list",
        Save => "save",
        Clear => "clear",
    }
    Parse {
        Plain => "plain",
        Html => "html",
        Md => "md",
        Markdown => "markdown",
    }
    FileMode {
        Auto => "auto",
        Video => "video",
        Document => "document",
    }
    StoryAudience {
        CloseFriends => "close_friends",
        Contacts => "contacts",
        Everyone => "everyone",
    }
    Action {
        ClickButton => "click_button",
        VotePoll => "vote_poll",
        SendScheduledNow => "send_scheduled_now",
        CancelScheduled => "cancel_scheduled",
        Edit => "edit",
        Delete => "delete",
        Forward => "forward",
        Pin => "pin",
        Unpin => "unpin",
    }
    TriageAction {
        MarkRead => "mark_read",
        UnreadMark => "unread_mark",
        Mute => "mute",
        Archive => "archive",
        PinDialog => "pin_dialog",
        Join => "join",
        Leave => "leave",
        Block => "block",
        Unblock => "unblock",
        CreateTopic => "create_topic",
        RenameTopic => "rename_topic",
        CloseTopic => "close_topic",
        PinTopic => "pin_topic",
        CreateFolder => "create_folder",
        FolderAdd => "folder_add",
        FolderRemove => "folder_remove",
        RenameFolder => "rename_folder",
        DeleteFolder => "delete_folder",
        SetAlias => "set_alias",
        ClearAlias => "clear_alias",
    }
    What {
        History => "history",
        Mentions => "mentions",
        Reactions => "reactions",
    }
    WatchAction {
        List => "list",
        Create => "create",
        Delete => "delete",
        Test => "test",
    }
    Direction {
        Incoming => "incoming",
        Outgoing => "outgoing",
        All => "all",
    }
}
