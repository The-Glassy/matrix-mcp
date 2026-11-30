# MCPL: rooms as live channels

`matrix-mcp serve` (stdio) also speaks MCPL, the MCP Live extension, to hosts that ask for it in
`initialize` (`capabilities.experimental.mcpl`). A plain MCP client sees the usual server and
nothing else.

With an MCPL host that grants the feature set `matrix.messaging`:

- Every joined room (spaces excepted) is registered as the channel `matrix:<room id>`. Direct
  rooms are marked `kind: dm`: rooms joined from a direct invitation, and rooms in the account's
  `m.direct` list (such as a chat started with `matrix_create_dm`). Rooms joined later, including
  ones the agent creates, are added with `channels/changed`; a rename, a room becoming direct, or
  a change of encryption is sent as an `updated` descriptor.
- New messages arrive as `channels/incoming`, decrypted, with a speaker header that carries the
  event ID (`Name (@user:server) [message_id $event]: text`), the replied-to message, and the
  thread. Edits, reactions to our own messages, and deletions of delivered messages arrive too.
  Our own messages are never echoed back.
- Attachments are saved under `MATRIX_MCPL_ATTACHMENT_DIR/<room>/` (directories 0700, files 0600,
  names sanitized, size capped). Small images are also inlined, so the model sees them. With a
  transcription service configured, voice messages come with a transcript.
- `channels/publish` posts Markdown (rendered to HTML), encrypted where the room is. When the
  message that woke the host was in a thread, the answer goes to that thread. Publishing also
  sends a read receipt for the last message received in the room.
- `channels/typing` drives the typing indicator.
- Invitations are accepted only from the users in `MATRIX_MCPL_INVITE_FROM`; other invitations are
  logged and left pending.

## Tags

Every message carries `chat:addressed` (a direct room, a mention of us, or a reply to us) or
`chat:ambient`, plus `chat:dm`/`chat:private`, `chat:mention`, `chat:reply`, `chat:thread`,
`chat:edited`, `chat:has-image`/`chat:has-audio`/`chat:has-file`, `chat:from-human` or
`chat:from-bot`, and `matrix:encrypted`. Reactions and deletions carry only `chat:reaction` or
`chat:deleted` and the sender tag, so they wake a host only through a rule that names them.

## Encryption

While the listener runs, it is the only user of the device's encryption store: room keys arrive
through its own `/sync`, and tool calls in the same process borrow its session. On first start
the device cross-signs itself (master, self-signing and user-signing keys, kept beside the store,
0600), so clients show it as verified by its owner. An encrypted message whose key has not arrived
within a minute is delivered as unreadable rather than held forever.

## Durability

The sync token is saved after each batch has been handed to the host. A restart delivers what
arrived while the server was down, once, and nothing older. The very first start takes a quiet
baseline: earlier history is not delivered.

## Settings

| Variable | Meaning |
| --- | --- |
| `MATRIX_MCP_CONFIG` | Path of `config.json` (credentials); default: the platform config directory |
| `MATRIX_MCP_DATA_DIR` | Encryption store and ID refs; default: beside the config |
| `MATRIX_MCPL_STATE_DIR` | Listener state (sync token); default: the data directory |
| `MATRIX_MCPL_INVITE_FROM` | Comma-separated user IDs whose invitations are accepted |
| `MATRIX_MCPL_ATTACHMENT_DIR` | Where attachments are saved; also enables `matrix_save_media` |
| `MATRIX_MCPL_ATTACHMENT_MAX_BYTES` | Size cap for saved attachments (default 25 MiB) |
| `MATRIX_MCPL_INLINE_IMAGE_MAX_BYTES` | Largest image inlined for the model (default 3.5 MB) |
| `MATRIX_MCPL_BOT_USERS` | Regex (full match) of user IDs tagged `chat:from-bot` |
| `MATRIX_MCP_ROOM_OWNERS` | Comma-separated user IDs who co-own the rooms and spaces the agent creates ([usage](usage.md#join-leave-and-create-rooms)) |
| `MATRIX_MCPL_TRANSCRIBE_URL` | OpenAI-compatible base URL (`…/v1`) for voice transcription |
| `MATRIX_MCPL_TRANSCRIBE_MODEL` / `_TIMEOUT` / `_PROMPT_FILE` | Model, seconds, vocabulary prompt |
| `MATRIX_MCP_LOG_LEVEL` | Level of this package's stderr log (default `INFO`) |

## Extra tool parameters

- `matrix_send_message` takes `voice: true` with an Ogg Opus `file_path` to send a voice message
  (MSC3245, with its duration). Files are sent as `m.image`, `m.audio` or `m.video` by type.
- `matrix_save_media(room_id, event_id)` saves an attachment to the attachment directory and
  returns its path, instead of returning base64.

## Tests

`tests/test_mcpl.py` runs offline. `tests/test_mcpl_live.py` needs a disposable homeserver with
token registration (like `tests/test_e2ee_live.py`): it drives the server as an MCPL host over
stdio while a second encrypted client plays the person, and covers the encrypted round trip,
replies, reactions, edits, threads, attachments, voice, typing, cross-signing and a restart.
`tests/test_rooms_live.py` uses the same host: the agent creates a space and an encrypted and an
unencrypted room in it, writes before the person has joined, renames a room (the channel follows),
sets an avatar from a file, starts a direct chat (a `kind: dm` channel), removes a room from the
space, and is refused on a space it may not change. Point it at a homeserver that encrypts private
rooms by default, as real ones do.
