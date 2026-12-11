"""Conversation logic of the capture bot, independent of Telegram.

Flow (issues #58-#61):

1. A text message starts a draft: it is parsed and the bot replies with a
   compact summary plus the parser's uncertainties as questions.
2. "ok" / thumbs-up saves the draft as a trip, then runs enrichment (best
   effort) and confirms. Any other text is a correction or an answer: the
   draft is re-parsed with the earlier messages as context.
3. A message within the merge window (default 3 h) of the last captured trip
   starts a draft that merges into that trip; "new" makes it a separate trip.
4. Location pins resolve to the nearest known spot within a radius, else a
   placeholder spot with the pin's coordinates. Photos are stored under the
   data dir and linked to the trip.
5. Questions go to the fishing pal (#78) instead: ``/ask <question>``
   always, and a plain message when ``intent()`` is sure it is a question and
   no draft is open. When unsure, the message goes to the parser as before; if
   the parser says it is not a trip report, the pal answers it rather than the
   message being dropped. ``/log <report>`` always goes to trip capture.
6. ``/go [when] [spot]`` answers "should I go?" directly from the
   deterministic recommendation (``pipeline.pal.recommend``, #80), without the
   language model: instant, free, and the verdict is exactly the computed one.
   The exchange is stored in the pal's memory, so "why not the cove?" can
   follow as a normal question.

Drafts live in the ``bot_drafts`` table and handled Telegram message ids in
``bot_seen_messages``, so a restart loses nothing and redelivered updates are
ignored. Handlers return the reply texts; they never talk to Telegram.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from pipeline import capture, db
from pipeline.capture import Photo, RawMessage, utc_iso
from pipeline.parser.schema import ParsedTrip

log = logging.getLogger(__name__)

DEFAULT_MERGE_WINDOW_HOURS = 3.0

_CONFIRM = {"ok", "okay", "k", "kk", "yes", "y", "yep", "yup", "save", "/save", "good",
            "looks good", "lgtm", "correct", "confirm", "\U0001F44D", "✅", "\U0001F44C"}
_CANCEL = {"cancel", "/cancel", "discard", "drop", "delete"}
_NEW = {"new", "/new", "new trip", "separate"}

HELP = (
    "Send a trip report as a normal message, e.g.\n"
    "\"Example Jetty 6-8:30, 3 stripers on a white bucktail, outgoing, NE wind\"\n\n"
    "I reply with what I understood and any questions. Reply \"ok\" to save, or "
    "send a correction. Messages shortly after a saved trip are offered as "
    "additions to it (reply \"new\" for a separate trip). Send a location pin to "
    "set the spot, and photos to attach them.\n\n"
    "Ask your fishing pal about your log, e.g.\n"
    "\"When did I last do well at Example Jetty?\" or "
    "\"/ask should I fish the cove tomorrow evening?\"\n"
    "Answers come from your trips and tips and cite them (#trip_id, tip #id). "
    "/ask always goes to the pal, /log always logs a trip report, /forget clears "
    "the pal's memory of our chat.\n\n"
    "/go [when] [spot] gives a go/no-go call with the best spot and window, e.g. "
    "/go, /go tonight, /go tomorrow morning ej, /go saturday. Reasons cite your "
    "trips and tips.\n\n"
    "/status shows the draft, /retry re-parses it, /cancel discards it."
)

NO_PAL = "The fishing pal is not set up for this bot."

# Routing heuristics for free text (``intent``). A question is a "?" at the
# end, a request ("show me ..."), or a short wh- / yes-no question; trip-report
# signs (time ranges, catch counts, "caught", "skunked") make it unsure.
_ASK_START = re.compile(
    r"^(tell me|show me|list|give me|compare|recommend|suggest|remind me|summari[sz]e|"
    r"any (tips|advice|ideas))\b", re.IGNORECASE)
_WH_START = re.compile(
    r"^(what|what's|whats|when|where|where's|which|who|why|how|how's|hows)\b"
    r"|^(do|does|did|is|are|was|were|can|could|would|will|should|shall|have|has)\s+"
    r"(i|you|we|it|there|the|my|that|this|they|any)\b", re.IGNORECASE)
_REPORT_SIGNS = (
    re.compile(r"\b\d{1,2}(:\d{2})?\s*(am|pm)?\s*(-|–|to)\s*\d{1,2}(:\d{2})?\b",
               re.IGNORECASE),
    re.compile(r"\b(caught|landed|boated|hooked|skunk(ed)?|blanked|released|kept|"
               r"fished|got out|went out|was out)\b", re.IGNORECASE),
    re.compile(r"\b\d+\s*x?\s*(stripers?|bass|blues|bluefish|fluke|flounder|tog|tautog|"
               r"weakfish|albies|albacore|bonito|scup|porgies|fish|keepers?|shorts?)\b",
               re.IGNORECASE),
)
QUESTION_MAX_CHARS = 200
_PAL_HINT = "(If that was a question for your fishing pal, send /ask <question>.)"


def merge_window_from_env() -> timedelta:
    raw = os.environ.get("TELEGRAM_MERGE_WINDOW_HOURS", "")
    try:
        hours = float(raw) if raw.strip() else DEFAULT_MERGE_WINDOW_HOURS
    except ValueError:
        log.warning("Invalid TELEGRAM_MERGE_WINDOW_HOURS=%r; using %s",
                    raw, DEFAULT_MERGE_WINDOW_HOURS)
        hours = DEFAULT_MERGE_WINDOW_HOURS
    return timedelta(hours=hours)


def classify(text: str) -> Optional[str]:
    """'confirm', 'cancel', 'new' or None for a short control reply."""
    t = re.sub(r"[️\U0001F3FB-\U0001F3FF]", "", text or "").strip().lower()
    t = t.rstrip(".! ")
    if t in _CONFIRM:
        return "confirm"
    if t in _CANCEL:
        return "cancel"
    if t in _NEW:
        return "new"
    return None


def intent(text: str) -> Optional[str]:
    """'question', 'report' or None (unsure) for a free-text message.

    Deliberately cautious: only clear questions skip the trip parser, so a
    trip report is never answered by the pal instead of being logged."""
    t = (text or "").strip()
    if not t:
        return None
    question = (t.endswith("?") or bool(_ASK_START.match(t))
                or (len(t) <= QUESTION_MAX_CHARS and "\n" not in t
                    and bool(_WH_START.match(t))))
    report = any(p.search(t) for p in _REPORT_SIGNS)
    if question and not report:
        return "question"
    if report and not question:
        return "report"
    return None


def _dt(value: str) -> datetime:
    d = datetime.fromisoformat(value)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


@dataclass
class Draft:
    chat_id: int
    id: Optional[int] = None
    merge_trip_id: Optional[int] = None
    messages: list[RawMessage] = field(default_factory=list)
    photos: list[Photo] = field(default_factory=list)
    parsed: Optional[ParsedTrip] = None
    questions: list[str] = field(default_factory=list)
    updated_at: Optional[str] = None

    @property
    def has_text(self) -> bool:
        return any(m.is_text for m in self.messages)


class CaptureBot:
    def __init__(
        self,
        parse_fn: Optional[capture.ParseFn] = None,
        enrich_fn: Optional[Callable[[int], Any]] = None,
        merge_window: Optional[timedelta] = None,
        radius_m: Optional[float] = None,
        db_path: Optional[Path] = None,
        pal: Any = None,
        recommend_fn: Optional[Callable[..., dict]] = None,
    ):
        """``pal``: a ``pipeline.pal.conversation.Pal`` (anything with
        ``ask(chat_id, text, now=)`` returning an object with ``.text``, and
        ``forget(chat_id)``). None = no pal: every message goes to capture."""
        self.parse_fn = parse_fn or capture.default_parse_fn
        self.pal = pal
        self.enrich_fn = enrich_fn
        self.merge_window = merge_window if merge_window is not None else merge_window_from_env()
        self.radius_m = radius_m
        # An unconfirmed draft idle this long is set aside when new content arrives.
        self.draft_ttl = (self.merge_window if self.merge_window > timedelta(0)
                          else timedelta(hours=DEFAULT_MERGE_WINDOW_HOURS))
        self.db_path = db_path
        # ``recommend(when=, spot=, db_path=, now=) -> dict`` for /go (tests stub it).
        self.recommend_fn = recommend_fn

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def _mark_seen(self, conn, chat_id: int, message_id: Optional[int]) -> bool:
        """Record a message id; False if it was already handled."""
        if message_id is None:
            return True
        cur = conn.execute("INSERT OR IGNORE INTO bot_seen_messages (chat_id, message_id) "
                           "VALUES (?, ?)", (chat_id, message_id))
        return cur.rowcount == 1

    def open_draft(self, chat_id: int, conn=None) -> Optional[Draft]:
        if conn is None:
            with db.connect(self.db_path) as c:
                return self.open_draft(chat_id, c)
        r = conn.execute("SELECT * FROM bot_drafts WHERE chat_id=? AND status='open'",
                         (chat_id,)).fetchone()
        if r is None:
            return None
        return Draft(
            chat_id=chat_id, id=r["id"], merge_trip_id=r["merge_trip_id"],
            messages=[RawMessage.from_dict(m) for m in json.loads(r["messages"])],
            photos=[Photo.from_dict(p) for p in json.loads(r["photos"])],
            parsed=ParsedTrip.model_validate_json(r["parsed_json"]) if r["parsed_json"] else None,
            questions=json.loads(r["questions"]),
            updated_at=r["updated_at"],
        )

    def _write(self, conn, d: Draft) -> None:
        values = (d.merge_trip_id, json.dumps([m.to_dict() for m in d.messages]),
                  json.dumps([p.to_dict() for p in d.photos]),
                  d.parsed.model_dump_json() if d.parsed else None,
                  json.dumps(d.questions), d.updated_at or utc_iso())
        if d.id is None:
            d.id = conn.execute(
                """INSERT INTO bot_drafts (chat_id, merge_trip_id, messages, photos,
                       parsed_json, questions, updated_at, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (d.chat_id, *values, values[-1])).lastrowid
        else:
            conn.execute(
                """UPDATE bot_drafts SET merge_trip_id=?, messages=?, photos=?, parsed_json=?,
                       questions=?, updated_at=? WHERE id=?""", (*values, d.id))

    def _close(self, conn, d: Draft, status: str, trip_id: Optional[int] = None) -> None:
        conn.execute("UPDATE bot_drafts SET status=?, trip_id=?, updated_at=? WHERE id=?",
                     (status, trip_id, utc_iso(), d.id))

    def recent_trip(self, now: datetime) -> Optional[dict]:
        """The captured trip whose last message is within the merge window."""
        if self.merge_window <= timedelta(0):
            return None
        with db.connect(self.db_path) as conn:
            r = conn.execute(
                """SELECT m.trip_id, MAX(m.sent_at) AS last_at
                   FROM trip_messages m JOIN trips t ON t.id = m.trip_id
                   WHERE m.sent_at IS NOT NULL AND t.parsed_json IS NOT NULL
                   GROUP BY m.trip_id ORDER BY last_at DESC LIMIT 1""").fetchone()
        if r is None or now - _dt(r["last_at"]) > self.merge_window:
            return None
        return self.trip_label(r["trip_id"])

    def trip_label(self, trip_id: int) -> Optional[dict]:
        with db.connect(self.db_path) as conn:
            t = conn.execute("SELECT id, trip_date, start_local FROM trips WHERE id=?",
                             (trip_id,)).fetchone()
            if t is None:
                return None
            spots = [r[0] for r in conn.execute(
                "SELECT s.name FROM trip_spots ts JOIN spots s ON s.id = ts.spot_id "
                "WHERE ts.trip_id=? ORDER BY ts.position", (trip_id,))]
            review = conn.execute(
                "SELECT s.name FROM trip_spots ts JOIN spots s ON s.id = ts.spot_id "
                "WHERE ts.trip_id=? AND s.needs_review=1 ORDER BY ts.position",
                (trip_id,)).fetchall()
        label = f"#{t['id']} {t['trip_date']}"
        if spots:
            label += f", {', '.join(spots)}"
        return {"id": t["id"], "label": label, "review": [r[0] for r in review]}

    # ------------------------------------------------------------------
    # Entry points (each returns the reply texts)
    # ------------------------------------------------------------------

    def handle_text(self, chat_id: int, message_id: Optional[int], text: str,
                    sent_at: datetime | str | None = None,
                    mode: Optional[str] = None) -> list[str]:
        """A text message. ``mode``: None routes automatically (see the module
        docstring), "ask" sends it to the pal (/ask), "log" to capture (/log)."""
        sent = utc_iso(sent_at)
        action = classify(text) if mode is None else None
        notes: list[str] = []
        hint: list[str] = []
        with db.connect(self.db_path) as conn:
            if not self._mark_seen(conn, chat_id, message_id):
                log.info("Ignoring redelivered message %s", message_id)
                return []
            draft = self.open_draft(chat_id, conn)
            question = (mode is None and action is None and self.pal is not None
                        and intent(text) == "question")
            if question and draft is not None and not self._is_stale(draft, sent):
                # An open draft takes answers and corrections: never divert them.
                question, hint = False, [_PAL_HINT]
            if mode == "ask" or question:
                pending = None
            elif action == "confirm":
                return self._confirm(conn, draft)
            elif action == "cancel":
                return self._cancel(conn, draft)
            elif action == "new" and draft is not None and draft.merge_trip_id is not None:
                draft.merge_trip_id = None
                draft.updated_at = sent
                self._write(conn, draft)
                pending = draft
            else:
                notes, draft = self._draft_for_new_content(conn, chat_id, draft, sent)
                draft.messages.append(RawMessage(
                    text=text, sent_at=sent, asked=list(draft.questions),
                    source="telegram", chat_id=chat_id, message_id=message_id))
                draft.updated_at = sent
                self._write(conn, draft)
                pending = draft
        if pending is None:
            return self._ask_pal(chat_id, text, sent)
        return notes + self._reparse(pending, allow_pal=mode != "log") + hint

    def cmd_ask(self, chat_id: int, message_id: Optional[int], text: str,
                sent_at: datetime | str | None = None) -> list[str]:
        """/ask <question>: always the pal."""
        if not (text or "").strip():
            return ["Ask me something about your log, e.g. /ask when did I last do well "
                    "at Example Jetty?"]
        return self.handle_text(chat_id, message_id, text, sent_at, mode="ask")

    def cmd_log(self, chat_id: int, message_id: Optional[int], text: str,
                sent_at: datetime | str | None = None) -> list[str]:
        """/log <report>: always trip capture, even if it reads like a question."""
        if not (text or "").strip():
            return ["Send /log followed by the trip report."]
        return self.handle_text(chat_id, message_id, text, sent_at, mode="log")

    def cmd_go(self, chat_id: int, text: str = "",
               sent_at: datetime | str | None = None) -> list[str]:
        """/go [when] [spot]: the go/no-go recommendation as a short text."""
        from pipeline.pal import recommend
        from pipeline.pal.common import ToolError

        when, spot = recommend.split_args(text)
        fn = self.recommend_fn or recommend.recommend
        now = _dt(utc_iso(sent_at))
        try:
            result = fn(when=when, spot=spot, db_path=self.db_path, now=now)
        except ToolError as e:
            return [f"{e}\nUsage: /go [when] [spot], e.g. /go tonight or /go tomorrow "
                    "morning Example Jetty."]
        except Exception as e:  # noqa: BLE001 - tell the user, keep the bot running
            log.warning("Recommendation failed for chat %s: %s: %s", chat_id,
                        type(e).__name__, e)
            return [f"I couldn't work out a recommendation just now ({type(e).__name__}). "
                    "Try again in a bit."]
        reply = recommend.format_text(result)
        remember = getattr(self.pal, "remember", None)
        if callable(remember):
            try:
                remember(chat_id, ("Should I go fishing? /go " + (text or "")).strip(), reply,
                         now=now)
            except Exception as e:  # noqa: BLE001 - memory is a nicety
                log.warning("Could not store /go in pal memory: %s", e)
        return [reply]

    def cmd_forget(self, chat_id: int) -> list[str]:
        if self.pal is None:
            return [NO_PAL]
        self.pal.forget(chat_id)
        return ["OK, I've cleared our conversation; the next question starts fresh."]

    def handle_location(self, chat_id: int, message_id: Optional[int], lat: float, lon: float,
                        sent_at: datetime | str | None = None) -> list[str]:
        sent = utc_iso(sent_at)
        pin = RawMessage(kind="location", lat=lat, lon=lon, sent_at=sent, source="telegram",
                         chat_id=chat_id, message_id=message_id)
        with db.connect(self.db_path) as conn:
            if not self._mark_seen(conn, chat_id, message_id):
                return []
            notes, draft = self._draft_for_new_content(
                conn, chat_id, self.open_draft(chat_id, conn), sent)
            draft.messages.append(pin)
            draft.updated_at = sent
            self._write(conn, draft)
        return notes + [self._pin_text(lat, lon) + "\n" + self._next_step(draft)]

    def handle_photo(self, chat_id: int, message_id: Optional[int], photo: Photo,
                     caption: Optional[str] = None,
                     sent_at: datetime | str | None = None) -> list[str]:
        sent = utc_iso(sent_at)
        photo.sent_at = photo.sent_at or sent
        with db.connect(self.db_path) as conn:
            if not self._mark_seen(conn, chat_id, message_id):
                return []
            notes, draft = self._draft_for_new_content(
                conn, chat_id, self.open_draft(chat_id, conn), sent)
            draft.photos.append(photo)
            if caption and caption.strip():
                draft.messages.append(RawMessage(
                    text=caption, sent_at=sent, asked=list(draft.questions),
                    source="telegram", chat_id=chat_id, message_id=message_id))
            draft.updated_at = sent
            self._write(conn, draft)
        if caption and caption.strip():
            return notes + ["Photo attached."] + self._reparse(draft)
        return notes + [f"Photo attached ({len(draft.photos)} in this draft).\n"
                        + self._next_step(draft)]

    def cmd_status(self, chat_id: int) -> list[str]:
        draft = self.open_draft(chat_id)
        if draft is None:
            return ["No open draft. Send a trip report to start one."]
        if draft.parsed is None:
            return [self._next_step(draft)]
        return [self._summary(draft)]

    def cmd_retry(self, chat_id: int) -> list[str]:
        draft = self.open_draft(chat_id)
        if draft is None:
            return ["No open draft."]
        return self._reparse(draft)

    def cmd_cancel(self, chat_id: int) -> list[str]:
        with db.connect(self.db_path) as conn:
            return self._cancel(conn, self.open_draft(chat_id, conn))

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _is_stale(self, draft: Draft, sent: str) -> bool:
        """An unconfirmed draft idle longer than ``draft_ttl``."""
        return bool(draft.updated_at) and _dt(sent) - _dt(draft.updated_at) > self.draft_ttl

    def _ask_pal(self, chat_id: int, text: str, sent: str) -> list[str]:
        if self.pal is None:
            return [NO_PAL]
        try:
            answer = self.pal.ask(chat_id, text, now=_dt(sent))
        except Exception as e:  # noqa: BLE001 - tell the user, keep the bot running
            log.warning("Pal failed for chat %s: %s: %s", chat_id, type(e).__name__, e)
            return [f"Your fishing pal couldn't answer just now ({type(e).__name__}). "
                    "Try again in a bit."]
        return [answer.text]

    def _draft_for_new_content(self, conn, chat_id: int, draft: Optional[Draft],
                               sent: str) -> tuple[list[str], Draft]:
        """The open draft, or a new one (merging into a recent trip when in window).
        A draft idle for longer than the merge window is set aside as 'expired'."""
        notes: list[str] = []
        now = _dt(sent)
        if draft is not None and self._is_stale(draft, sent):
            self._close(conn, draft, "expired")
            notes.append(f"(Set aside an unconfirmed draft from {draft.updated_at[:16]} "
                         f"UTC; its messages are kept in the database as draft {draft.id}.)")
            draft = None
        if draft is None:
            recent = self.recent_trip(now)
            draft = Draft(chat_id=chat_id, merge_trip_id=recent["id"] if recent else None,
                          updated_at=sent)
        return notes, draft

    def _context_messages(self, draft: Draft) -> list[RawMessage]:
        earlier = (capture.load_messages(draft.merge_trip_id, self.db_path)
                   if draft.merge_trip_id else [])
        return earlier + draft.messages

    def _tz(self, draft: Draft) -> Optional[str]:
        if draft.merge_trip_id:
            t = db.get_trip(draft.merge_trip_id, self.db_path)
            if t and t.get("tz"):
                return t["tz"]
        return None

    def _reparse(self, draft: Draft, allow_pal: bool = True) -> list[str]:
        if not draft.has_text:
            return [self._next_step(draft)]
        try:
            parsed = capture.parse_messages(self._context_messages(draft), self.parse_fn,
                                            self._tz(draft))
        except Exception as e:  # noqa: BLE001 - keep the draft, tell the user
            log.warning("Parse failed for draft %s: %s: %s", draft.id, type(e).__name__, e)
            return [f"I couldn't parse that ({type(e).__name__}: {e}). Your message is kept "
                    "in the draft: send /retry to try again, a correction, or /cancel."]
        to_pal = allow_pal and self.pal is not None
        # With the pal, a lone non-report right after a saved trip is a question
        # too (otherwise it would become an empty update to that trip).
        only_this = ((draft.merge_trip_id is None or to_pal) and len(draft.messages) == 1
                     and not draft.photos)
        if parsed.message_kind == "other" and only_this:
            with db.connect(self.db_path) as conn:
                self._close(conn, draft, "discarded")
            if to_pal:
                first = draft.messages[0]
                return self._ask_pal(draft.chat_id, first.text, first.sent_at or utc_iso())
            return ["That doesn't look like a trip report, so I didn't start a draft. "
                    "/help shows what I understand."]
        with db.connect(self.db_path) as conn:
            draft.parsed = parsed
            draft.questions = capture.questions(parsed)
            self._write(conn, draft)
        return [self._summary(draft)]

    def _summary(self, draft: Draft) -> str:
        msgs = self._context_messages(draft)
        spot = capture.describe_spot(draft.parsed, msgs, self.db_path, self.radius_m)
        lines = []
        target = self.trip_label(draft.merge_trip_id) if draft.merge_trip_id else None
        lines.append(f"Update to trip {target['label']}:" if target else "Draft trip:")
        lines.append(capture.format_summary(draft.parsed, spot))
        if draft.photos:
            lines.append(f"Photos: {len(draft.photos)}")
        if draft.questions:
            lines.append("Questions:")
            lines += [f"- {q}" for q in draft.questions]
        if target:
            lines.append(f'Reply "ok" to save into trip #{target["id"]}, "new" to save it '
                         "as a separate trip, or send a correction.")
        else:
            lines.append('Reply "ok" to save, or send a correction.')
        return "\n".join(lines)

    def _pin_text(self, lat: float, lon: float) -> str:
        near, dist = capture.nearest_spot(lat, lon, self.radius_m, db_path=self.db_path)
        if near is not None:
            return f"Location noted: {near['name']} ({dist:.0f} m away)."
        radius = self.radius_m if self.radius_m is not None else capture.spot_radius_m()
        return (f"Location noted: no known spot within {radius:.0f} m; a new spot with "
                "these coordinates will be created (flagged for review).")

    def _next_step(self, draft: Draft) -> str:
        if draft.has_text and draft.parsed is not None:
            return 'Reply "ok" to save, or send a correction.'
        if draft.has_text:
            return "The draft is not parsed yet: send /retry."
        if draft.merge_trip_id:
            target = self.trip_label(draft.merge_trip_id)
            if target:
                return (f'Reply "ok" to add it to trip {target["label"]}, or send the '
                        'report for a new trip ("new" to start one).')
        return "Now send the trip report and I'll attach this to it."

    def _cancel(self, conn, draft: Optional[Draft]) -> list[str]:
        if draft is None:
            return ["Nothing to cancel."]
        self._close(conn, draft, "discarded")
        return ["Draft discarded."]

    def _confirm(self, conn, draft: Optional[Draft]) -> list[str]:
        if draft is None:
            return ["Nothing to save. Send a trip report first."]
        if draft.has_text and draft.parsed is None:
            return ["The draft is not parsed yet: send /retry, or /cancel."]
        target = draft.merge_trip_id
        if target is not None and db.get_trip(target, self.db_path) is None:
            target = None
        if target is not None:
            trip_id = capture.merge_into_trip(
                target, draft.messages, draft.parsed if draft.has_text else None,
                draft.photos, source="telegram", db_path=self.db_path,
                radius_m=self.radius_m, conn=conn)
        elif not draft.has_text:
            return ["Send the trip report text first; pins and photos are attached to it."]
        else:
            trip_id = capture.save_new_trip(
                draft.messages, draft.parsed, "telegram", draft.photos,
                tz=self._tz(draft), db_path=self.db_path, radius_m=self.radius_m, conn=conn)
        self._close(conn, draft, "saved", trip_id)
        conn.commit()  # the trip is safe before the (slow, fallible) enrichment

        _, enrich_msg = capture.enrich_best_effort(trip_id, self.enrich_fn, self.db_path)
        label = self.trip_label(trip_id)
        verb = "Updated" if target is not None else "Saved"
        reply = f"{verb} trip {label['label']}. Enrichment: {enrich_msg}."
        if label["review"]:
            reply += (f"\nNew spot(s) to review: {', '.join(label['review'])} "
                      "(see `fishing-log spots review`).")
        return [reply]
