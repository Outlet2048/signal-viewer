#!/usr/bin/env python3
"""Build a synthetic Signal JSON export (version "1") for testing."""
import base64
import hashlib
import json
import struct
import sys
import zlib
from pathlib import Path

out = Path(sys.argv[1] if len(sys.argv) > 1 else "test_export")
files = out / "files"


def png_bytes(color):
    def chunk(t, d):
        c = t + d
        return struct.pack(">I", len(d)) + c + struct.pack(">I", zlib.crc32(c))
    ihdr = struct.pack(">IIBBBBB", 2, 2, 8, 0, 0, 0, 0)
    row = b"\x00" + bytes(color) * 2
    idat = zlib.compress(row * 2)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", idat) + chunk(b"IEND", b""))


def add_media(data, ext, name=None):
    h = hashlib.sha256(data).hexdigest()
    d = files / h[:2]
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{h}{ext}").write_bytes(data)
    return h


def b64h(data):
    return base64.b64encode(hashlib.sha256(data).digest()).decode()


def pointer(data, ctype, name=None, w=0, ht=0):
    p = {"contentType": ctype, "locatorInfo": {"plaintextHash": b64h(data), "size": len(data)}}
    if name:
        p["fileName"] = name
    if w:
        p["width"], p["height"] = w, ht
    return p


png1 = png_bytes((60, 140, 220))
png2 = png_bytes((220, 90, 120))
wav = b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00" + b"\x00" * 16
webp = b"RIFF\x10\x00\x00\x00WEBPVP8 " + b"\x00" * 8
h1, h2, h3, h4 = (add_media(x, e) for x, e in
                  ((png1, ".png"), (png2, ".png"), (wav, ".wav"), (webp, ".webp")))

aci_alice = base64.b64encode(b"A" * 16).decode()
aci_bob = base64.b64encode(b"B" * 16).decode()
group_key = base64.b64encode(b"G" * 32).decode()

lines = [
    {"version": "1"},
    {"account": {"givenName": "Me", "familyName": "Myself"}},
    {"recipient": {"id": "1", "self": {}}},
    {"recipient": {"id": "2", "contact": {"aci": aci_alice, "e164": "15551230001",
                                          "profileGivenName": "Alice", "profileFamilyName": "Doe",
                                          "avatarColor": "A103"}}},
    {"recipient": {"id": "3", "contact": {"aci": aci_bob, "e164": "15551230002",
                                          "nickname": {"given": "Bobby", "family": "Tables"},
                                          "avatarColor": "A107"}}},
    {"recipient": {"id": "4", "group": {"masterKey": group_key,
                                        "snapshot": {"title": {"title": "Weekend Trip"},
                                                     "members": [{"userId": aci_alice},
                                                                 {"userId": aci_bob}]}}}},
    {"chat": {"id": "100", "recipientId": "2"}},
    {"chat": {"id": "101", "recipientId": "3"}},
    {"chat": {"id": "102", "recipientId": "4"}},
    {"chat": {"id": "103", "recipientId": "1"}},
]


def std(text=None, atts=None, quote=None, reactions=None):
    d = {}
    if text is not None:
        d["text"] = {"body": text}
    if atts:
        d["attachments"] = atts
    if quote:
        d["quote"] = quote
    if reactions:
        d["reactions"] = reactions
    return {"standardMessage": d}


T0 = 1750000000000
items = [
    {"chatId": "100", "authorId": "2", "dateSent": str(T0), "incoming": {"dateReceived": str(T0)},
     **std(text="Hey! Check this out 👀")},
    {"chatId": "100", "authorId": "1", "dateSent": str(T0 + 60000),
     "outgoing": {"dateReceived": str(T0 + 60000), "sendStatus": []},
     **std(text="Nice!", reactions=[{"emoji": "👍", "authorId": "2", "sentTimestamp": str(T0 + 65000)}])},
    {"chatId": "100", "authorId": "2", "dateSent": str(T0 + 120000),
     "incoming": {"dateReceived": str(T0 + 120000)},
     **std(atts=[{"pointer": pointer(png1, "image/png", "sunset.png", 2, 2), "wasDownloaded": True}],
           quote={"targetSentTimestamp": str(T0), "authorId": "2",
                  "text": {"body": "Hey! Check this out 👀"}})},
    {"chatId": "100", "authorId": "1", "dateSent": str(T0 + 180000),
     "outgoing": {"dateReceived": str(T0 + 180000)},
     **std(text="Original text"),
     "revisions": [{"chatId": "100", "authorId": "1", "dateSent": str(T0 + 180000),
                    "outgoing": {"dateReceived": str(T0 + 180000)},
                    **std(text="Original text (now edited ✏️)")}]},
    {"chatId": "100", "authorId": "2", "dateSent": str(T0 + 240000),
     "incoming": {"dateReceived": str(T0 + 240000)},
     **std(atts=[{"pointer": pointer(wav, "audio/aiff"), "flag": "VOICE_MESSAGE", "wasDownloaded": True}])},
    {"chatId": "100", "authorId": "2", "dateSent": str(T0 + 300000),
     "incoming": {"dateReceived": str(T0 + 300000)}, "stickerMessage":
         {"sticker": {"packId": base64.b64encode(b"P" * 16).decode(),
                      "packKey": base64.b64encode(b"K" * 32).decode(),
                      "stickerId": 3, "emoji": "🐸", "data": pointer(webp, "image/webp")}}},
    {"chatId": "100", "authorId": "2", "dateSent": str(T0 + 360000),
     "incoming": {"dateReceived": str(T0 + 360000)},
     "updateMessage": {"individualCall": {"type": "AUDIO_CALL", "direction": "INCOMING",
                                          "state": "MISSED", "startedCallTimestamp": str(T0 + 350000)}}},
    {"chatId": "100", "authorId": "2", "dateSent": str(T0 + 420000),
     "incoming": {"dateReceived": str(T0 + 420000)}, "remoteDeletedMessage": {}},
    {"chatId": "101", "authorId": "3", "dateSent": str(T0 + 1000),
     "incoming": {"dateReceived": str(T0 + 1000)}, "contactMessage":
         {"contact": {"name": {"givenName": "Carol", "familyName": "N Sung"},
                      "number": [{"value": "+15559990000", "type": "MOBILE"}],
                      "organization": "Acme Inc."}}},
    {"chatId": "102", "authorId": "3", "dateSent": str(T0 + 2000),
     "incoming": {"dateReceived": str(T0 + 2000)},
     **std(text="Trip is on! Who brings snacks?")},
    {"chatId": "102", "authorId": "2", "dateSent": str(T0 + 3000),
     "incoming": {"dateReceived": str(T0 + 3000)},
     **std(text="Me! Also adding @Alice to the shopping list",
           reactions=[{"emoji": "🎉", "authorId": "1", "sentTimestamp": str(T0 + 3100)}])},
    {"chatId": "102", "authorId": "4", "dateSent": str(T0 + 4000),
     "incoming": {"dateReceived": str(T0 + 4000)},
     "updateMessage": {"groupChange": {}}},
    {"chatId": "103", "authorId": "1", "dateSent": str(T0 + 5000),
     "outgoing": {"dateReceived": str(T0 + 5000)},
     **std(text="Note to self: test the exporter")},
]

items[10]["standardMessage"]["text"]["bodyRanges"] = [
    {"start": 16, "length": 6, "mentionAci": aci_alice}]

lines.extend({"chatItem": it} for it in items)

(out / "main.jsonl").write_text("\n".join(json.dumps(l) for l in lines) + "\n", encoding="utf-8")
(out / "metadata.json").write_text(json.dumps({"exportedAt": "2026-01-15T10:00:00Z"}))
print(f"wrote synthetic export to {out.resolve()} "
      f"({len(items)} chat items, media hashes {h1[:8]},{h2[:8]},{h3[:8]},{h4[:8]})")
