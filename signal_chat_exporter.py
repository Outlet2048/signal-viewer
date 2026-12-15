#!/usr/bin/env python3
"""
Signal chat export viewer & HTML exporter.

Reads the JSON chat export produced by Signal (Android/iOS/Desktop:
Settings > Chats > Export chat history, "Export with media" recommended)
and serves a small local website where you can browse every chat and
export individual conversations as standalone HTML files with media and
stickers included.

Usage:
    python signal_chat_exporter.py /path/to/signal-export-XXXX
    python signal_chat_exporter.py            (asks for the folder)

Everything runs on 127.0.0.1 only; no data leaves your machine.

Notes on the export format (version "1" JSONL, based on libsignal's
Backup.proto as used by Signal-Android's plaintext archiver):
  - main.jsonl  : one JSON frame per line (version header, account,
                  recipient, chat, chatItem, installedStickerPack, ...)
  - metadata.json
  - files/      : media named by content, located via the SHA-256
                  plaintextHash (base64) inside each FilePointer.

Signal's export does not contain contact profile photos (only names and
an avatar color), so avatars are rendered as colored initials.
"""

import argparse
import base64
import hashlib
import html
import json
import re
import sys
import webbrowser
from dataclasses import dataclass, field
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, urlparse

SUPPORTED_VERSIONS = {"1"}

AVATAR_COLORS = [
    "#e57373", "#f06292", "#ba68c8", "#9575cd", "#7986cb", "#64b5f6",
    "#4fc3f7", "#4dd0e1", "#4db6ac", "#81c784", "#aed581", "#ffb74d",
]

ITEM_KEYS = {
    "standardMessage", "contactMessage", "stickerMessage", "remoteDeletedMessage",
    "updateMessage", "paymentNotification", "giftBadge", "viewOnceMessage",
    "directStoryReplyMessage", "poll", "adminDeletedMessage",
}


def s(value):
    return value if isinstance(value, str) else ""


def to_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def b64_to_hex(value):
    if not isinstance(value, str) or not value:
        return ""
    try:
        raw = base64.b64decode(value, validate=True)
    except Exception:
        return ""
    return raw.hex() if raw else ""


def safe_name(name):
    return re.sub(r'[\\/:*?"<>|#^\[\]\x00-\x1f]', "-", name).strip() or "chat"


def fmt_e164(value):
    digits = str(value)
    if digits.isdigit() and len(digits) > 10:
        return "+{} {}".format(digits[0], " ".join(
            digits[i:i + 3] for i in range(1, len(digits), 3)))
    return "+" + digits if digits.isdigit() else digits


@dataclass
class Recipient:
    rid: str
    kind: str = "unknown"          # self | contact | group | other
    name: str = ""
    avatar_color: int = -1
    phone: str = ""
    username: str = ""
    aci_b64: str = ""
    member_ids: list = field(default_factory=list)
    subtitle: str = ""


@dataclass
class Chat:
    cid: str
    recipient_id: str
    items: list = field(default_factory=list)


class Export:
    def __init__(self, folder: Path):
        self.folder = folder
        self.files_dir = folder / "files"
        self.self_id = ""
        self.self_name = "You"
        self.recipients = {}
        self.chats = {}
        self.media_types = {}
        self.media_index = {}
        self._content_cache = {}
        self._hash_index_built = False
        self.skipped = 0
        self.parse()

    # ---------------------------------------------------------- parsing

    def parse(self):
        main = self.folder / "main.jsonl"
        with main.open("r", encoding="utf-8") as fh:
            for lineno, line in enumerate(fh, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    frame = json.loads(line)
                except json.JSONDecodeError:
                    self.skipped += 1
                    continue
                if not isinstance(frame, dict):
                    self.skipped += 1
                    continue
                if "version" in frame and len(frame) == 1:
                    if s(frame["version"]) not in SUPPORTED_VERSIONS:
                        raise SystemExit(
                            f"Unsupported export version {frame['version']!r}")
                    continue
                kind = next((k for k in frame if k in {
                    "account", "recipient", "chat", "chatItem",
                    "installedStickerPack"}), None)
                payload = frame.get(kind) if kind else None
                if not isinstance(payload, dict):
                    self.skipped += 1
                    continue
                try:
                    if kind == "account":
                        self._parse_account(payload)
                    elif kind == "recipient":
                        self._parse_recipient(payload)
                    elif kind == "chat":
                        self._parse_chat(payload)
                    elif kind == "chatItem":
                        self._parse_item(payload)
                except Exception:
                    self.skipped += 1

        for chat in self.chats.values():
            chat.items.sort(key=lambda it: it.ts)

    def _parse_account(self, acc):
        name = " ".join(p for p in (s(acc.get("givenName")),
                                    s(acc.get("familyName"))) if p).strip()
        if name:
            self.self_name = name

    def _contact_name(self, contact):
        nickname = contact.get("nickname")
        if isinstance(nickname, dict):
            name = " ".join(p for p in (s(nickname.get("given")),
                                        s(nickname.get("family"))) if p).strip()
            if name:
                return name
        for keys in (("systemNickname",),
                     ("systemGivenName", "systemFamilyName"),
                     ("profileGivenName", "profileFamilyName")):
            name = " ".join(s(contact.get(k)) for k in keys).strip()
            if name:
                return name
        if contact.get("username"):
            return s(contact["username"])
        e164 = contact.get("e164")
        if e164 not in (None, ""):
            return fmt_e164(e164)
        return "Unknown contact"

    def _parse_recipient(self, payload):
        rid = str(payload.get("id", ""))
        if not rid:
            return
        color = payload.get("avatarColor")
        if isinstance(color, str) and color.startswith("A"):
            try:
                color = int(color[1:]) - 100
            except ValueError:
                color = -1
        else:
            color = -1
        if "self" in payload:
            self.recipients[rid] = Recipient(
                rid, "self", self.self_name, color)
            self.self_id = rid
            return
        if isinstance(payload.get("contact"), dict):
            c = payload["contact"]
            self.recipients[rid] = Recipient(
                rid, "contact", self._contact_name(c), color,
                phone=fmt_e164(c.get("e164")) if c.get("e164") not in (None, "") else "",
                username=s(c.get("username")), aci_b64=s(c.get("aci")))
            return
        if isinstance(payload.get("group"), dict):
            g = payload["group"]
            title = ""
            snap = g.get("snapshot")
            if isinstance(snap, dict):
                blob = snap.get("title")
                if isinstance(blob, dict):
                    title = s(blob.get("title"))
            members = []
            if isinstance(snap, dict) and isinstance(snap.get("members"), list):
                members = [str(m.get("userId", ""))
                           for m in snap["members"] if isinstance(m, dict)]
            self.recipients[rid] = Recipient(
                rid, "group", title or "Unnamed group", color,
                member_ids=members,
                subtitle=f"{len(members)} members" if members else "")
            return
        self.recipients[rid] = Recipient(rid, "other", "Unknown", color)

    def _parse_chat(self, payload):
        cid = str(payload.get("id", ""))
        rid = str(payload.get("recipientId", ""))
        if cid:
            self.chats[cid] = Chat(cid, rid)

    def _parse_item(self, payload):
        cid = str(payload.get("chatId", ""))
        if cid not in self.chats:
            return
        payload = self._latest_revision(payload)
        kind = next((k for k in payload if k in ITEM_KEYS), None)
        self._collect_hashes(payload)
        self.chats[cid].items.append(Item(
            chat_id=cid,
            author_id=str(payload.get("authorId", "")),
            ts=to_int(payload.get("dateSent")),
            direction=("outgoing" if "outgoing" in payload else
                       "incoming" if "incoming" in payload else "directionless"),
            payload=payload,
            kind=kind or "unknown",
        ))

    def _latest_revision(self, payload):
        revs = payload.get("revisions")
        if isinstance(revs, list) and revs:
            last = revs[-1]
            if isinstance(last, dict) and next(
                    (k for k in last if k in ITEM_KEYS), None):
                last = dict(last)
                last["edited"] = True
                return last
        return payload

    def _collect_hashes(self, payload, seen=None):
        if seen is None:
            seen = set()
        if id(payload) in seen:
            return
        seen.add(id(payload))
        if isinstance(payload, dict):
            loc = payload.get("locatorInfo")
            if isinstance(loc, dict) and "plaintextHash" in loc:
                hexhash = b64_to_hex(loc["plaintextHash"])
                if hexhash:
                    ctype = s(payload.get("contentType"))
                    if ctype:
                        self.media_types.setdefault(hexhash, ctype)
            for v in payload.values():
                self._collect_hashes(v, seen)
        elif isinstance(payload, list):
            for v in payload:
                self._collect_hashes(v, seen)

    # ---------------------------------------------------------- lookups

    def recipient(self, rid):
        return self.recipients.get(str(rid)) or Recipient(str(rid), "other", "Unknown")

    def display_name(self, rid):
        r = self.recipient(rid)
        if r.kind == "self":
            return self.self_name
        return r.name

    def chat_name(self, chat):
        r = self.recipient(chat.recipient_id)
        if r.kind == "group":
            return r.name
        if r.kind == "self":
            return "Note to Self"
        return r.name

    def avatar_color(self, rid):
        r = self.recipient(rid)
        if 0 <= r.avatar_color < len(AVATAR_COLORS):
            return AVATAR_COLORS[r.avatar_color]
        digest = int(hashlib.sha256(r.rid.encode()).hexdigest(), 16)
        return AVATAR_COLORS[digest % len(AVATAR_COLORS)]

    def find_media(self, hexhash):
        if not hexhash:
            return None
        if not self._hash_index_built:
            self._build_hash_index()
        path = self.media_index.get(hexhash)
        if path and path.exists():
            return path
        if hexhash in self._content_cache:
            return self._content_cache[hexhash]
        result = self._hash_by_content(hexhash)
        self._content_cache[hexhash] = result
        return result

    def _build_hash_index(self):
        if self.files_dir.is_dir():
            for path in self.files_dir.rglob("*"):
                if path.is_file():
                    stem = path.name.split(".")[0].lower()
                    if re.fullmatch(r"[0-9a-f]{64}", stem):
                        self.media_index.setdefault(stem, path)
        self._hash_index_built = True

    def _hash_by_content(self, hexhash):
        if not self.files_dir.is_dir():
            return None
        for path in self.files_dir.rglob("*"):
            if not path.is_file():
                continue
            digest = hashlib.sha256()
            with path.open("rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    digest.update(chunk)
            if digest.hexdigest() == hexhash:
                return path
        return None

    def media_mime(self, hexhash, fallback="application/octet-stream"):
        return self.media_types.get(hexhash, fallback)


@dataclass
class Item:
    chat_id: str
    author_id: str
    ts: int
    direction: str
    payload: dict
    kind: str


# -------------------------------------------------------------- rendering

def apply_body_ranges(body, ranges, export):
    """Apply BodyRanges (styles, mentions) using UTF-16 offsets."""
    if not isinstance(ranges, list) or not ranges:
        return html.escape(body)
    units = body.encode("utf-16-le")
    pieces = []
    marks = []
    for r in ranges:
        if not isinstance(r, dict):
            continue
        start, length = to_int(r.get("start")), to_int(r.get("length"))
        if length <= 0 or 2 * (start + length) > len(units):
            continue
        seg = units[2 * start:2 * (start + length)].decode("utf-16-le",
                                                           errors="replace")
        if isinstance(r.get("mentionAci"), str):
            name = None
            for rec in export.recipients.values():
                if rec.aci_b64 and rec.aci_b64 == r["mentionAci"]:
                    name = rec.name
                    break
            marks.append((start, length, "@{}".format(name or "…"), False))
        else:
            style = r.get("style")
            tags = {"BOLD": ("b", "b"), "ITALIC": ("i", "i"),
                    "STRIKETHROUGH": ("s", "s"), "MONOSPACE": ("code", "code")}
            if style in tags:
                marks.append((start, length, seg, style))
            else:
                marks.append(None)
    marks = [m for m in marks if m]
    marks.sort(key=lambda m: m[0])
    pos = 0
    for start, length, seg, style in marks:
        if start < pos:
            continue
        pieces.append(html.escape(units[2 * pos:2 * start].decode(
            "utf-16-le", errors="replace")))
        if style:
            o, c = {"BOLD": ("b", "b"), "ITALIC": ("i", "i"),
                    "STRIKETHROUGH": ("s", "s"),
                    "MONOSPACE": ("code", "code")}[style]
            pieces.append(f"<{o}>{html.escape(seg)}</{c}>")
        else:
            pieces.append(f'<span class="mention">{html.escape(seg)}</span>')
        pos = start + length
    pieces.append(html.escape(units[2 * pos:].decode("utf-16-le",
                                                     errors="replace")))
    return "".join(pieces).replace("\n", "<br>")


def avatar_svg(name, color, size=40):
    initials = "".join(w[0] for w in re.split(r"\s+", name.strip())[:2]
                       if w).upper() or "?"
    text = html.escape(initials)
    return (f'<svg class="avatar" width="{size}" height="{size}" '
            f'viewBox="0 0 {size} {size}" xmlns="http://www.w3.org/2000/svg">'
            f'<rect width="{size}" height="{size}" rx="{size // 2}" '
            f'fill="{color}"/>'
            f'<text x="50%" y="54%" dominant-baseline="middle" '
            f'text-anchor="middle" font-family="sans-serif" '
            f'font-size="{size // 2}" fill="#fff">{text}</text></svg>')


def media_file_info(export, pointer):
    if not isinstance(pointer, dict):
        return None
    loc = pointer.get("locatorInfo")
    hexhash = b64_to_hex(loc.get("plaintextHash")) if isinstance(loc, dict) else ""
    path = export.find_media(hexhash)
    if not path:
        return None
    mime = (s(pointer.get("contentType")) or
            export.media_mime(hexhash)).split(";")[0]
    fname_raw = s(pointer.get("fileName"))
    fname = safe_name(fname_raw) if fname_raw else path.name
    return {"hash": hexhash, "path": path, "mime": mime, "name": fname,
            "width": to_int(pointer.get("width")),
            "height": to_int(pointer.get("height")),
            "caption": s(pointer.get("caption")),
            "audio_seconds": pointer.get("audioDurationSeconds")}


def render_media(export, pointer, media_src=None):
    info = media_file_info(export, pointer)
    if not info:
        return '<div class="missing">[attachment not included in export]</div>'
    src = media_src(info["hash"], info["name"]) if media_src else \
        f"/media/{quote(info['hash'])}"
    mime = info["mime"]
    cap = (f'<div class="caption">{apply_body_ranges(info["caption"], [], export)}'
           f'</div>') if info["caption"] else ""
    if mime.startswith("image/"):
        return f'<img class="media" loading="lazy" src="{src}" alt="{html.escape(info["name"])}">{cap}'
    if mime.startswith("video/"):
        return f'<video class="media" controls preload="metadata" src="{src}"></video>{cap}'
    if mime.startswith("audio/"):
        label = f' voice note ({info["audio_seconds"]:.0f}s)' \
            if isinstance(info["audio_seconds"], (int, float)) else ""
        return (f'<div class="audio">{label}<audio controls preload="metadata" '
                f'src="{src}"></audio></div>{cap}')
    return (f'<a class="file" href="{src}" download="{html.escape(info["name"])}">'
            f'📎 {html.escape(info["name"])}</a>{cap}')


def render_quote(export, quote, media_src=None):
    if not isinstance(quote, dict):
        return ""
    text = quote.get("text")
    body = s(text.get("body")) if isinstance(text, dict) else ""
    author = export.display_name(quote.get("authorId"))
    att = ""
    if isinstance(quote.get("attachments"), list) and quote["attachments"]:
        first = quote["attachments"][0]
        thumb = first.get("thumbnail") if isinstance(first, dict) else None
        if isinstance(thumb, dict):
            att = render_media(export, thumb.get("pointer"), media_src)
    inner = apply_body_ranges(body, [], export) or att or "…"
    return (f'<div class="quote"><div class="quote-author">'
            f'{html.escape(author)}</div><div class="quote-body">{inner}</div></div>')


def render_reactions(export, reactions):
    if not isinstance(reactions, list) or not reactions:
        return ""
    chips = []
    for r in reactions:
        if not isinstance(r, dict):
            continue
        emoji = html.escape(s(r.get("emoji"))) or "❤️"
        who = export.display_name(r.get("authorId"))
        chips.append(f'<span class="reaction" title="{html.escape(who)}">'
                     f'{emoji}</span>')
    return f'<div class="reactions">{"".join(chips)}</div>'


def render_standard(export, msg, media_src=None):
    parts = []
    text = msg.get("text")
    body = s(text.get("body")) if isinstance(text, dict) else ""
    if not body and isinstance(msg.get("longText"), dict):
        info = media_file_info(export, msg["longText"])
        if info:
            try:
                body = info["path"].read_text("utf-8", errors="replace")
            except OSError:
                body = ""
    if isinstance(msg.get("quote"), dict):
        parts.append(render_quote(export, msg["quote"], media_src))
    ranges = text.get("bodyRanges") if isinstance(text, dict) else []
    if body:
        parts.append(f'<div class="body">'
                     f'{apply_body_ranges(body, ranges, export)}</div>')
    for att in msg.get("attachments") or []:
        if isinstance(att, dict):
            if att.get("wasDownloaded") is False:
                parts.append('<div class="missing">'
                             '[media not downloaded in export]</div>')
                continue
            parts.append(render_media(export, att.get("pointer"), media_src))
    for lp in msg.get("linkPreview") or []:
        if isinstance(lp, dict):
            title = html.escape(s(lp.get("title")) or s(lp.get("url")))
            img = ""
            if isinstance(lp.get("image"), dict):
                img = render_media(export, lp["image"], media_src)
            parts.append(f'<div class="linkpreview"><div class="lp-title">'
                         f'🔗 {title}</div>{img}</div>')
    return "".join(parts)


def render_item(export, item, media_src=None):
    p = item.payload
    outgoing = item.direction == "outgoing"
    edited = " <span class='edited'>(edited)</span>" if p.get("edited") else ""
    reactions = render_reactions(
        export, p.get("standardMessage", {}).get("reactions")
        if isinstance(p.get("standardMessage"), dict) else
        (p.get("reactions") if isinstance(p.get("reactions"), list) else []))
    content = ""
    kind = item.kind
    if kind == "standardMessage":
        content = render_standard(export, p["standardMessage"], media_src)
    elif kind == "stickerMessage":
        sticker = p["stickerMessage"].get("sticker") \
            if isinstance(p["stickerMessage"], dict) else None
        if isinstance(sticker, dict):
            content = f'<div class="sticker">' \
                      f'{render_media(export, sticker.get("data"), media_src)}</div>'
            if sticker.get("emoji"):
                content += f'<div class="sticker-emoji">' \
                           f'{html.escape(s(sticker["emoji"]))}</div>'
        else:
            content = '<div class="missing">[sticker]</div>'
    elif kind == "viewOnceMessage":
        att = p["viewOnceMessage"].get("attachment") \
            if isinstance(p["viewOnceMessage"], dict) else None
        content = '<div class="body"><i>View once</i></div>' + \
            (render_media(export, att.get("pointer"), media_src)
             if isinstance(att, dict) else "")
    elif kind == "contactMessage":
        c = p["contactMessage"].get("contact") \
            if isinstance(p["contactMessage"], dict) else {}
        c = c if isinstance(c, dict) else {}
        name = " ".join(filter(None, [
            " ".join(filter(None, [s(c.get("name", {}).get("prefix")),
                                   s(c.get("name", {}).get("givenName")),
                                   s(c.get("name", {}).get("familyName"))])),
            s(c.get("name", {}).get("nickname"))])) or "Contact card"
        lines = [name]
        for ph in c.get("number") or []:
            if isinstance(ph, dict):
                lines.append(f"📞 {html.escape(s(ph.get('value')))}")
        for em in c.get("email") or []:
            if isinstance(em, dict):
                lines.append(f"✉️ {html.escape(s(em.get('value')))}")
        if s(c.get("organization")):
            lines.append(f"🏢 {html.escape(s(c['organization']))}")
        content = f'<div class="contactcard">' + \
            "<br>".join(lines) + "</div>"
        if isinstance(c.get("avatar"), dict):
            content += render_media(export, c["avatar"], media_src)
    elif kind == "poll":
        poll = p["poll"]
        opts = "".join(
            f"<li>{html.escape(s(o.get('option')))}"
            f"{' — ended' if poll.get('hasEnded') and i == len(poll.get('options', [])) - 1 else ''}"
            f"</li>"
            for i, o in enumerate(poll.get("options") or [])
            if isinstance(o, dict))
        content = (f'<div class="poll"><b>📊 {html.escape(s(poll.get("question")))}</b>'
                   f'<ul>{opts}</ul></div>')
    elif kind == "remoteDeletedMessage":
        content = '<div class="missing"><i>This message was deleted.</i></div>'
    elif kind == "updateMessage":
        content = (f'<div class="body"><i>'
                   f'{html.escape(update_text(export, p.get("updateMessage")))}</i></div>')
    elif kind == "giftBadge":
        content = '<div class="body"><i>🎁 Gift badge</i></div>'
    elif kind == "paymentNotification":
        amount = s(p["paymentNotification"].get("amountMob")) \
            if isinstance(p["paymentNotification"], dict) else ""
        content = f'<div class="body"><i>💸 Payment {html.escape(amount)}</i></div>'
    elif kind == "directStoryReplyMessage":
        content = '<div class="body"><i>Story reply</i></div>'
    elif kind == "adminDeletedMessage":
        content = '<div class="missing"><i>Deleted by an admin.</i></div>'
    else:
        content = '<div class="missing"><i>[unsupported message]</i></div>'

    reactions = render_reactions(export, p.get("reactions")) if reactions == "" \
        else reactions
    if item.direction == "directionless":
        author = "System"
    else:
        author = export.display_name(item.author_id)
    color = export.avatar_color(item.author_id)
    ts = datetime.fromtimestamp(item.ts / 1000).strftime("%H:%M")
    avatar = avatar_svg(author, color, 32)
    show_header = not outgoing
    sender_html = (f'<div class="sender">{html.escape(author)}{edited}</div>'
                   if show_header else
                   f'<div class="sender out">{edited}</div>')
    return (f'<div class="msg {"out" if outgoing else "in"}">'
            f'{"" if outgoing else avatar}'
            f'<div class="bubble">{sender_html}{content}'
            f'<div class="time">{ts}</div>{reactions}</div></div>')


def update_text(export, update):
    if not isinstance(update, dict):
        return "Chat update"
    if isinstance(update.get("simpleUpdate"), dict):
        t = s(update["simpleUpdate"].get("type")) or "UPDATE"
        return t.replace("_", " ").capitalize()
    if isinstance(update.get("profileChange"), dict):
        pc = update["profileChange"]
        return f"Profile changed: {s(pc.get('previousName'))} → {s(pc.get('newName'))}"
    if isinstance(update.get("expirationTimerChange"), dict):
        ms = to_int(update["expirationTimerChange"].get("expiresInMs"))
        return "Disappearing messages turned off" if ms == 0 else \
            f"Disappearing messages set to {ms // 1000}s"
    if isinstance(update.get("individualCall"), dict):
        c = update["individualCall"]
        state = s(c.get("state")).replace("NOT_ACCEPTED", "MISSED") \
            .replace("_", " ").lower()
        return f"{s(c.get('type')).replace('_', ' ').lower()} · {state}"
    if isinstance(update.get("groupCall"), dict):
        return "Group call"
    if isinstance(update.get("groupChange"), dict):
        return "Group update"
    if isinstance(update.get("pinMessage"), dict):
        return "Pinned a message"
    return "Chat update"


def preview_text(export, item):
    p = item.payload
    kind = item.kind
    if kind == "standardMessage":
        msg = p["standardMessage"]
        text = msg.get("text")
        body = s(text.get("body")) if isinstance(text, dict) else ""
        if body:
            return body
        if isinstance(msg.get("attachments"), list) and msg["attachments"]:
            return "📎 Attachment"
        if isinstance(msg.get("linkPreview"), list) and msg["linkPreview"]:
            return "🔗 Link"
    names = {"stickerMessage": "Sticker", "contactMessage": "Contact card",
             "viewOnceMessage": "View once media", "poll": "Poll",
             "remoteDeletedMessage": "Deleted message",
             "updateMessage": update_text(export, p.get("updateMessage")),
             "giftBadge": "Gift badge", "paymentNotification": "Payment",
             "directStoryReplyMessage": "Story reply"}
    return names.get(kind, "Message")


PAGE_SHELL = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
:root {{ --bg:#0f1419; --panel:#1c2733; --bubble-in:#22313f; --bubble-out:#1a4a6e;
        --text:#e8eef4; --dim:#8fa3b5; --accent:#3a9bd8; }}
* {{ box-sizing:border-box; }}
body {{ margin:0; background:var(--bg); color:var(--text);
       font-family:-apple-system,'Segoe UI',Roboto,sans-serif; }}
a {{ color:var(--accent); }}
.list-wrap, .chat-wrap {{ max-width:760px; margin:0 auto; padding:16px; }}
.chat-header {{ display:flex; align-items:center; gap:12px; padding:12px 16px;
  position:sticky; top:0; background:var(--panel); z-index:5;
  border-bottom:1px solid #2c3a48; }}
.chat-header .avatar {{ border-radius:50%; flex:none; }}
.chat-header h1 {{ font-size:18px; margin:0; }}
.chat-header .sub {{ color:var(--dim); font-size:13px; }}
.back {{ color:var(--accent); text-decoration:none; font-size:14px; }}
.search {{ width:100%; padding:9px 12px; margin:10px 0; border-radius:8px;
  border:1px solid #2c3a48; background:var(--panel); color:var(--text);
  font-size:14px; }}
.chat-row {{ display:flex; gap:12px; align-items:center; padding:12px;
  border-radius:10px; text-decoration:none; color:var(--text); }}
.chat-row:hover {{ background:var(--panel); }}
.chat-row .meta {{ flex:1; min-width:0; }}
.chat-row .name {{ font-weight:600; }}
.chat-row .prev {{ color:var(--dim); font-size:13px; white-space:nowrap;
  overflow:hidden; text-overflow:ellipsis; }}
.chat-row .when {{ color:var(--dim); font-size:12px; }}
.chat-row .count {{ color:var(--accent); font-size:12px; }}
.msg {{ display:flex; gap:8px; margin:2px 0; align-items:flex-end; }}
.msg.out {{ flex-direction:row-reverse; }}
.avatar {{ flex:none; align-self:flex-end; }}
.bubble {{ max-width:78%; padding:8px 12px; border-radius:14px;
  background:var(--bubble-in); }}
.msg.out .bubble {{ background:var(--bubble-out); }}
.sender {{ font-size:12px; font-weight:600; color:var(--accent);
  margin-bottom:2px; }}
.sender.out {{ display:none; }}
.body {{ font-size:15px; word-wrap:break-word; white-space:pre-wrap; }}
.time {{ font-size:10px; color:var(--dim); text-align:right; margin-top:3px; }}
.media {{ max-width:100%; max-height:420px; border-radius:8px; display:block;
  margin:4px 0; }}
.sticker .media {{ max-height:200px; background:transparent; }}
.audio audio {{ width:260px; display:block; }}
.quote {{ border-left:3px solid var(--accent); padding:4px 8px; margin-bottom:6px;
  background:#00000022; border-radius:6px; font-size:13px; }}
.quote-author {{ color:var(--accent); font-size:12px; font-weight:600; }}
.quote-body {{ color:var(--dim); }}
.reactions {{ margin-top:4px; }}
.reaction {{ background:#00000044; border-radius:12px; padding:1px 7px;
  font-size:13px; margin-right:3px; }}
.linkpreview {{ background:#00000022; border-radius:8px; padding:6px;
  margin-top:4px; font-size:13px; }}
.contactcard, .poll {{ font-size:14px; }}
.missing {{ color:var(--dim); font-style:italic; font-size:13px; }}
.edited {{ color:var(--dim); font-size:11px; }}
.mention {{ color:var(--accent); font-weight:600; }}
.day {{ text-align:center; margin:14px 0; }}
.day span {{ background:var(--panel); color:var(--dim); font-size:12px;
  padding:4px 12px; border-radius:12px; }}
.system {{ text-align:center; color:var(--dim); font-size:13px; margin:8px 0; }}
.exportbar {{ padding:10px 16px; background:var(--panel);
  border-bottom:1px solid #2c3a48; display:flex; gap:10px; flex-wrap:wrap; }}
button {{ background:var(--accent); color:#fff; border:0; border-radius:8px;
  padding:8px 14px; font-size:14px; cursor:pointer; }}
button.ghost {{ background:transparent; border:1px solid var(--accent); }}
.hidden {{ display:none; }}
</style></head>
<body>{body}</body></html>"""


def chat_list_page(export):
    rows = []
    for chat in sorted(export.chats.values(),
                       key=lambda c: c.items[-1].ts if c.items else 0,
                       reverse=True):
        name = export.chat_name(chat)
        r = export.recipient(chat.recipient_id)
        sub = r.subtitle if r.kind == "group" else r.phone
        when = datetime.fromtimestamp(chat.items[-1].ts / 1000).strftime(
            "%Y-%m-%d %H:%M") if chat.items else ""
        prev = preview_text(export, chat.items[-1]) if chat.items else "(empty)"
        rows.append(
            f'<a class="chat-row" href="/chat/{chat.cid}">'
            f'{avatar_svg(name, export.avatar_color(chat.recipient_id), 44)}'
            f'<div class="meta"><div class="name">{html.escape(name)}</div>'
            f'<div class="prev">{html.escape(prev)}</div></div>'
            f'<div><div class="when">{when}</div>'
            f'<div class="count">{len(chat.items)} msgs</div>'
            f'{f"<div class=when>{html.escape(sub)}</div>" if sub else ""}</div></a>')
    body = (f'<div class="list-wrap"><h1>Signal chats</h1>'
            f'<p class="system">Export folder: {html.escape(str(export.folder))}'
            f'{f" — {export.skipped} malformed records skipped" if export.skipped else ""}</p>'
            f'<input class="search" id="q" placeholder="Filter chats…">'
            f'{"".join(rows)}</div>'
            '<script>document.getElementById("q").addEventListener("input",e=>{'
            'const q=e.target.value.toLowerCase();'
            'document.querySelectorAll(".chat-row").forEach(r=>{'
            'r.style.display=r.textContent.toLowerCase().includes(q)?"":"none";});});</script>')
    return PAGE_SHELL.format(title="Signal chats", body=body)


def chat_page(export, chat):
    name = export.chat_name(chat)
    r = export.recipient(chat.recipient_id)
    sub = r.subtitle or r.phone or ("Note to Self" if r.kind == "self" else "")
    msgs = []
    last_day = None
    for item in chat.items:
        day = datetime.fromtimestamp(item.ts / 1000).strftime("%A, %B %-d %Y")
        if day != last_day:
            msgs.append(f'<div class="day"><span>{day}</span></div>')
            last_day = day
        if item.kind == "updateMessage" or item.direction == "directionless":
            msgs.append(f'<div class="system">'
                        f'{html.escape(update_text(export, item.payload.get("updateMessage")))}</div>')
        else:
            msgs.append(render_item(export, item))
    body = (
        f'<div class="chat-header"><a class="back" href="/">&#8592; Chats</a>'
        f'{avatar_svg(name, export.avatar_color(chat.recipient_id), 40)}'
        f'<div style="flex:1"><h1>{html.escape(name)}</h1>'
        f'<div class="sub">{html.escape(sub)} · {len(chat.items)} messages</div></div></div>'
        f'<div class="exportbar">'
        f'<a href="/export/{chat.cid}?mode=folder"><button>⬇ Export HTML + media folder</button></a>'
        f'<a href="/export/{chat.cid}?mode=embedded"><button class="ghost">⬇ Single-file HTML (media embedded)</button></a>'
        f'</div>'
        f'<div class="chat-wrap"><input class="search" id="q" placeholder="Search in chat… (hides non-matching messages)">'
        f'<div id="msgs">{"".join(msgs)}</div></div>'
        '<script>'
        'const boxes=[...document.querySelectorAll("#msgs .msg")];'
        'const days=[...document.querySelectorAll("#msgs .day")];'
        'document.getElementById("q").addEventListener("input",e=>{'
        'const q=e.target.value.toLowerCase();'
        'boxes.forEach(b=>{b.style.display=b.textContent.toLowerCase().includes(q)?"":"none";});'
        'days.forEach(d=>{d.style.display=q?"none":"";});});</script>')
    return PAGE_SHELL.format(title=html.escape(name), body=body)


# ---------------------------------------------------------------- export

def build_export_html(export, chat, mode):
    name = export.chat_name(chat)
    slug = safe_name(name) or f"chat-{chat.cid}"
    out_dir = export.folder.parent / "signal-html-exports"
    out_dir.mkdir(exist_ok=True)
    base = slug
    candidate = out_dir / f"{base}.html"
    n = 2
    while candidate.exists():
        candidate = out_dir / f"{base}-{n}.html"
        n += 1
    media_dir_name = candidate.stem + "_media"
    media_dir = out_dir / media_dir_name if mode == "folder" else None
    copied = {}

    def media_src(hexhash, fname):
        info_path = export.find_media(hexhash)
        if not info_path:
            return ""
        if mode == "embedded":
            mime = export.media_mime(hexhash)
            data = base64.b64encode(info_path.read_bytes()).decode()
            return f"data:{mime};base64,{data}"
        if media_dir and not media_dir.exists():
            media_dir.mkdir()
        if hexhash not in copied:
            ext = Path(fname).suffix or ".bin"
            target = media_dir / f"{hexhash[:16]}{ext}"
            if not target.exists():
                target.write_bytes(info_path.read_bytes())
            copied[hexhash] = f"./{media_dir_name}/{target.name}"
        return copied[hexhash]

    inner = []
    last_day = None
    for item in chat.items:
        day = datetime.fromtimestamp(item.ts / 1000).strftime("%A, %B %-d %Y")
        if day != last_day:
            inner.append(f'<div class="day"><span>{day}</span></div>')
            last_day = day
        if item.kind == "updateMessage" or item.direction == "directionless":
            inner.append(f'<div class="system">'
                         f'{html.escape(update_text(export, item.payload.get("updateMessage")))}</div>')
        else:
            inner.append(render_item(export, item, media_src))

    header = (f'<div class="chat-header">'
              f'{avatar_svg(name, export.avatar_color(chat.recipient_id), 40)}'
              f'<div style="flex:1"><h1>{html.escape(name)}</h1>'
              f'<div class="sub">{html.escape(export.self_name)} · '
              f'{len(chat.items)} messages · exported '
              f'{datetime.now().strftime("%Y-%m-%d %H:%M")}</div></div></div>')
    page = PAGE_SHELL.format(title=html.escape(name), body=header +
                             f'<div class="chat-wrap">{"".join(inner)}</div>')
    candidate.write_text(page, encoding="utf-8")
    return candidate, (media_dir_name if media_dir else None)


# ---------------------------------------------------------------- server

class Handler(BaseHTTPRequestHandler):
    export = None

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="text/html; charset=utf-8",
              extra=None):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        exp = self.export
        path = urlparse(self.path).path
        if path in ("/", ""):
            self._send(200, chat_list_page(exp))
            return
        m = re.fullmatch(r"/chat/(\d+)", path)
        if m:
            chat = exp.chats.get(m.group(1))
            if not chat:
                self._send(404, "<h1>Chat not found</h1>")
                return
            self._send(200, chat_page(exp, chat))
            return
        m = re.fullmatch(r"/media/([0-9a-f]{64})", path)
        if m:
            f = exp.find_media(m.group(1))
            if not f:
                self._send(404, "not found", "text/plain")
                return
            mime = exp.media_mime(m.group(1))
            data = f.read_bytes()
            self._send(200, data, mime,
                       {"Content-Disposition":
                        f'inline; filename="{f.name}"'})
            return
        m = re.fullmatch(r"/export/(\d+)", path)
        if m:
            from urllib.parse import parse_qs
            qs = parse_qs(urlparse(self.path).query)
            mode = qs.get("mode", ["folder"])[0]
            chat = exp.chats.get(m.group(1))
            if not chat:
                self._send(404, "<h1>Chat not found</h1>")
                return
            out, media_name = build_export_html(exp, chat, mode)
            name = safe_name(exp.chat_name(chat))
            saved = (f"Saved to <code>{html.escape(str(out))}</code> with media in "
                     f"<code>{html.escape(str(media_name))}/</code>" if media_name else
                     f"Saved to <code>{html.escape(str(out))}</code> — single file, all media embedded")
            self._send(200,
                       f'<h2>Export complete ✔</h2><p>{saved}</p>'
                       f'<p><a href="/chat/{chat.cid}">&#8592; back to chat</a> · '
                       f'<a href="/">all chats</a></p>')
            print(f"\nExported: {out}")
            return
        self._send(404, "<h1>Not found</h1>")


def main():
    ap = argparse.ArgumentParser(description="Browse and export Signal JSON chat exports as HTML.")
    ap.add_argument("folder", nargs="?", help="path to the Signal export folder (contains main.jsonl)")
    ap.add_argument("--port", type=int, default=8237)
    args = ap.parse_args()

    folder = args.folder
    if not folder:
        folder = input("Path to your Signal export folder: ").strip().strip('"').strip("'")
    folder = Path(folder).expanduser().resolve()
    if not (folder / "main.jsonl").is_file():
        raise SystemExit(f"Not a Signal export: {folder} has no main.jsonl")

    print("Parsing export…")
    export = Export(folder)
    chats = len(export.chats)
    msgs = sum(len(c.items) for c in export.chats.values())
    print(f"  {chats} chats, {msgs} messages"
          + (f", {export.skipped} records skipped" if export.skipped else ""))

    Handler.export = export
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    url = f"http://127.0.0.1:{args.port}"
    print(f"Serving on {url}  (Ctrl+C to stop)")
    try:
        webbrowser.open(url)
    except Exception:
        pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nBye.")


if __name__ == "__main__":
    main()
