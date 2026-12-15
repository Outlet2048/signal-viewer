# signal-viewer

A single-file, zero-dependency Python tool for the JSON chat export produced by
Signal (Android / iOS / Desktop, **Settings → Chats → Export chat history**,
choose *Export with media*).

It asks for your export folder, then serves a small local website (bound to
`127.0.0.1` only — nothing leaves your machine) where you can:

- browse all chats with names, colored-initial avatars and message previews
- read conversations in a chat-style view: day dividers, bubbles, quotes,
  reactions, mentions, styled text, edited markers, link previews, contact
  cards, polls, call/update entries
- view media inline: photos, videos, voice notes and **stickers** (served
  straight from the export's `files/` folder)
- search within a chat
- **export any individual chat to standalone HTML**, in two flavors:
  - `HTML + media folder` — one `.html` next to a `_media/` folder with all
    attachments and stickers copied into it
  - `single-file HTML` — every attachment embedded as a data URI; one file,
    works anywhere, but larger

Exported files are written to `signal-html-exports/` next to your export
folder.

## Quick start

1. Export your chats in Signal: **Settings → Chats → Export chat history →
   Export with media**, and save the folder somewhere (e.g. `Downloads`).
2. Download `signal_chat_exporter.py` from this repository.
3. Run it:

   ```bash
   python3 signal_chat_exporter.py ~/Downloads/signal-export-2026-01-15
   ```

   (No path? It will ask for the folder.)
4. Your browser opens at `http://127.0.0.1:8237` — click a chat to read it.
5. Inside a chat, use one of the two **Export** buttons at the top to save a
   standalone HTML file (with a `_media/` folder, or fully self-contained).

That's it — no install step; Python 3.8+ is the only requirement.

## Requirements

- Python 3.8+ (standard library only)
- A Signal export folder containing `main.jsonl` (export version "1")

## Usage

```bash
python3 signal_chat_exporter.py /path/to/signal-export-XXXX
# or just:
python3 signal_chat_exporter.py        # asks for the folder
```

Then open http://127.0.0.1:8237 in your browser (it opens automatically).
Stop with Ctrl+C.

Options: `--port N` to change the port.

## How it finds media

Every message attachment (including stickers) carries a base64 SHA-256
`plaintextHash` in its `FilePointer`. The tool resolves that hash against
`files/<xx>/<hash>.<ext>` in your export; if a file isn't found by name it
falls back to hashing file contents.

## Known limitations

- Signal's export does not include contact profile photos (only names and an
  avatar color), so avatars are rendered as colored initials.
- Expired/viewed-once messages, and media that was never downloaded before the
  export, are not recoverable — they show a placeholder.
- The export contains *all* chats; the tool never sends anything anywhere, but
  keep the unencrypted export folder private.

## Privacy

The export is plaintext and contains sensitive data (messages, media, keys).
The web server binds to loopback only and the tool makes no network requests.
