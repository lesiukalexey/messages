from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .calendar import GoogleCalendar, meeting_too_soon
from .approval import ReplyApprovals
from .config import Settings
from .language import check_reply_language
from .llm import Responder
from .model_selection import (
    BIO_MODEL_SELECTION_SETTING,
    InvalidBioModelDirective,
    LIST1_BY_MODEL,
    model_default_effort,
    model_efforts,
    parse_bio_model_directive,
)
from .recruiter_answers import RecruiterAnswers
from .runtime import load_environment
from .store import Store

logger = logging.getLogger(__name__)
MAX_BODY_BYTES = 96_000
MAX_HISTORY_TURNS = 100
MAX_TURN_CHARS = 4_000
WORK_FORMAT_LEARNING_QUESTION = (
    "Какой формат работы мне подходит: только удалённый или также гибридный/офисный в Киеве?"
)
WORK_FORMAT_RE = re.compile(
    r"\b(?:office|offices|in[- ]office|on[- ]?site|onsite|hybrid|remote)\b|"
    r"офис\w*|офіс\w*|гибрид\w*|гібрид\w*|удал[её]н\w*|віддален\w*|дистанційн\w*",
    re.IGNORECASE,
)
WORK_FORMAT_CHOICE_RE = re.compile(
    r"\b(?:ready|willing|open to|comfortable|acceptable|suitable|consider)\b|"
    r"готов\w*|актуальн\w*|розгляда\w*|прийнятн\w*|підход\w*|"
    r"чи\s+був\s+би|підкажіть|скажіть",
    re.IGNORECASE,
)


def _style_profile() -> str:
    runtime = Path("/home/admin/messages-runtime/profiles")
    paths = (
        Path(os.getenv("PERSONALITY_PROFILE_FILE", runtime / "personality-profile.md")),
        Path(os.getenv("STYLE_PROFILE_FILE", runtime / "communication-style.md")),
    )
    profiles = [path.read_text(encoding="utf-8") for path in paths if path.is_file()]
    return "\n\n".join(profiles)[:12_000] or "Write concisely, practically, and naturally."


def _safe_learning_question(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    question = re.sub(
        r"https?://\S+|\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b|@[A-Za-z0-9_]{3,}",
        "",
        value,
    )
    question = " ".join(question.split()).strip(" \t\r\n-–—")
    if re.search(
        r"password|passcode|secret|security\s+code|2fa|otp|bank(?:ing)?\s+(?:account|card)",
        question,
        re.IGNORECASE,
    ):
        return ""
    return question[:500]


def _work_format_learning_question(
    incoming_message: str, answers: RecruiterAnswers
) -> str:
    if not (
        WORK_FORMAT_RE.search(incoming_message)
        and WORK_FORMAT_CHOICE_RE.search(incoming_message)
    ):
        return ""
    if answers.has_owner_answer_for_question(WORK_FORMAT_LEARNING_QUESTION):
        return ""
    return WORK_FORMAT_LEARNING_QUESTION


def _bounded_text(value: Any, name: str, limit: int, *, required: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    value = value.strip()
    if required and not value:
        raise ValueError(f"{name} is required")
    if len(value) > limit:
        raise ValueError(f"{name} is too long")
    return value


def _identifier(value: Any, name: str) -> str:
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    return _bounded_text(value, name, 200, required=True)


def _event_payload(payload: Any, settings: Settings) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("request body must be a JSON object")
    profile_id = _bounded_text(payload.get("profile_id"), "profile_id", 200, required=True)
    profile_path = settings.job_apply_profiles.get(profile_id)
    if profile_path is None:
        raise PermissionError("profile is not allowed")
    persona_id = _bounded_text(payload.get("persona_id"), "persona_id", 200, required=True)
    if persona_id.casefold() != settings.reply_api_persona_id.casefold():
        raise PermissionError("persona is not allowed")
    thread_id = _identifier(payload.get("thread_id"), "thread_id")
    message_id = _identifier(payload.get("message_id"), "message_id")
    incoming = _bounded_text(payload.get("incoming_message"), "incoming_message", 8_000, required=True)
    incoming_speaker = payload.get("incoming_speaker", "recruiter")
    if not isinstance(incoming_speaker, str) or incoming_speaker not in {"recruiter", "candidate"}:
        raise ValueError("incoming_speaker must be recruiter or candidate")
    vacancy_context = _bounded_text(payload.get("vacancy_context", ""), "vacancy_context", 12_000)
    recruiter_name = _bounded_text(payload.get("recruiter_name", ""), "recruiter_name", 200)
    if "history" not in payload:
        raise ValueError("history is required; pass the conversation turns, oldest first")
    raw_history = payload["history"]
    if not isinstance(raw_history, list) or len(raw_history) > MAX_HISTORY_TURNS:
        raise ValueError(f"history must contain at most {MAX_HISTORY_TURNS} turns")
    history: list[dict[str, str]] = []
    recent_replies: list[str] = []
    for turn in raw_history:
        if (
            not isinstance(turn, dict)
            or not isinstance(turn.get("speaker"), str)
            or turn["speaker"] not in {"recruiter", "candidate"}
        ):
            raise ValueError("history speakers must be recruiter or candidate")
        text = _bounded_text(turn.get("text"), "history text", MAX_TURN_CHARS, required=True)
        speaker = turn["speaker"]
        history.append({"role": "user" if speaker == "recruiter" else "assistant", "text": text})
        if speaker == "candidate":
            recent_replies.append(text)
    return {
        "profile_id": profile_id,
        "profile_path": profile_path,
        "telegram_account_id": settings.job_apply_telegram_accounts.get(profile_id, ""),
        "persona_id": persona_id,
        "thread_id": thread_id,
        "message_id": message_id,
        "incoming_message": incoming,
        "incoming_speaker": incoming_speaker,
        "vacancy_context": vacancy_context,
        "recruiter_name": recruiter_name,
        "history": history,
        "recent_replies": recent_replies[-20:],
    }


class ReplyAPI:
    def __init__(self, settings: Settings, *, internal: bool = False) -> None:
        if not internal and len(settings.reply_api_token) < 32:
            raise RuntimeError("REPLY_API_TOKEN must be at least 32 characters")
        if not settings.reply_api_persona_id:
            raise RuntimeError("REPLY_API_PERSONA_ID must be configured")
        self.settings = settings
        self.approvals = ReplyApprovals(settings.database_path)
        self.responder = Responder(settings)
        self.calendar = GoogleCalendar(
            settings.google_token_file, settings.timezone, settings.google_calendar_ids
        )
        self.allowed_profiles = tuple(settings.job_apply_profiles.values())
        store = self._new_store()
        try:
            store.initialize()
        finally:
            store.close()

    def _new_store(self) -> Store:
        return Store(self.settings.database_path, "djinni-api")

    async def handle(
        self, request: dict[str, Any], *, platform: str = "djinni"
    ) -> tuple[int, dict[str, Any]]:
        if platform not in {"djinni", "linkedin", "gmail"}:
            return 404, {"error": "not found", "retryable": False}
        try:
            event = _event_payload(request, self.settings)
        except PermissionError as exc:
            return 403, {"error": str(exc), "retryable": False}
        except ValueError as exc:
            return 400, {"error": str(exc), "retryable": False}

        if platform == "gmail":
            try:
                received_at = datetime.fromisoformat(request["received_at"])
                if received_at.tzinfo is None or received_at > datetime.now(UTC) + timedelta(minutes=5):
                    raise ValueError("invalid Gmail timestamp")
                event["received_at"] = received_at.astimezone(UTC)
            except (KeyError, TypeError, ValueError):
                return 400, {"error": "invalid Gmail timestamp", "retryable": False}
        profile_path: Path = event["profile_path"]
        answers = RecruiterAnswers(
            profile_path,
            self.allowed_profiles,
            common_answers_path=self.settings.category_answers_dir / "recruiter-shared.yaml",
        )
        normalized = {
            key: event[key]
            for key in (
                "profile_id", "persona_id", "thread_id", "message_id", "incoming_message",
                "incoming_speaker", "vacancy_context", "recruiter_name", "history",
            )
        }
        if platform == "gmail":
            normalized["received_at"] = event["received_at"].isoformat()
        request_hash = hashlib.sha256(
            json.dumps(normalized, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        store = self._new_store()
        profile_id = event["profile_id"]
        account_id = profile_id
        thread_id = event["thread_id"]
        message_id = event["message_id"]
        try:
            state, prior = store.claim_integration_request(
                platform, account_id, profile_id, thread_id, message_id, request_hash
            )
            if state == "replay" and prior:
                return 200, json.loads(prior)
            if state == "conflict":
                return 409, {"error": "idempotency key was reused with different content", "retryable": False}
            if state == "processing":
                return 409, {"error": "request with this idempotency key is processing", "retryable": True}

            # Job Apply may report the latest thread message even when Alexey sent it.
            # Never generate another reply to our own latest message.
            if event["incoming_speaker"] == "candidate":
                response = {
                    "version": "v1",
                    "outcome": "no_reply",
                    "reply_text": "",
                    "learning_question_queued": False,
                    "calendar_status": "none",
                }
                response_json = json.dumps(response, ensure_ascii=False, separators=(",", ":"))
                store.finish_integration_request(
                    platform, account_id, profile_id, thread_id, message_id, response_json
                )
                store.audit(None, "external_reply_suppressed", "latest message is candidate-authored")
                return 200, response

            try:
                try:
                    persona_id = answers.profile_persona_id()
                except Exception as exc:
                    store.finish_integration_request(
                        platform, account_id, profile_id, thread_id, message_id, "", failed=True
                    )
                    store.audit(None, "external_profile_read_failed", type(exc).__name__)
                    logger.warning("Could not read an allowlisted profile (%s)", type(exc).__name__)
                    return 503, {"error": "profile is temporarily unavailable", "retryable": True}
                if persona_id != self.settings.reply_api_persona_id.casefold():
                    store.finish_integration_request(
                        platform, account_id, profile_id, thread_id, message_id, "", failed=True
                    )
                    store.audit(None, "external_profile_rejected", "persona mismatch")
                    return 403, {"error": "profile persona is not allowed", "retryable": False}
                model, effort, model_source = self._model_for_profile(event, store)
                event["model"] = model
                event["effort"] = effort
                event["model_source"] = model_source
                response = await self._prepare_reply(event, answers, store, platform=platform)
                if response.get("outcome") == "reply" and response.get("reply_text"):
                    approved = await asyncio.to_thread(
                        self.approvals.submit, platform,
                        f"{profile_id}:{thread_id}", response["reply_text"],
                    )
                    if approved is None:
                        response["outcome"] = "no_reply"
                        response["reply_text"] = ""
            except Exception as exc:
                store.finish_integration_request(
                    platform, account_id, profile_id, thread_id, message_id, "", failed=True
                )
                store.audit(None, "external_reply_failed", type(exc).__name__)
                logger.warning("Recruiter reply request failed (%s)", type(exc).__name__)
                return 503, {"error": "reply preparation failed", "retryable": True}

            response_json = json.dumps(response, ensure_ascii=False, separators=(",", ":"))
            store.finish_integration_request(
                platform, account_id, profile_id, thread_id, message_id, response_json
            )
            store.audit(
                None,
                "external_reply_prepared",
                f"profile={profile_id}; model={event['model']}; source={event['model_source']}; "
                f"outcome={response['outcome']}; calendar={response['calendar_status']}",
            )
            return 200, response
        finally:
            store.close()

    def _model_for_profile(
        self, event: dict[str, Any], store: Store
    ) -> tuple[str, str, str]:
        fallback = self.settings.default_model
        fallback_selection = (fallback, model_default_effort(fallback), "api_default")
        account_id = event.get("telegram_account_id")
        if not isinstance(account_id, str) or account_id not in {"personal", "personal2"}:
            return fallback_selection

        raw_state = store.setting_for_account(account_id, BIO_MODEL_SELECTION_SETTING, "")
        if not raw_state:
            return fallback_selection
        try:
            state = json.loads(raw_state)
            updated_at = datetime.fromisoformat(state["updated_at"])
            if updated_at.tzinfo is None:
                updated_at = updated_at.replace(tzinfo=UTC)
            age = datetime.now(UTC) - updated_at.astimezone(UTC)
        except (AttributeError, KeyError, TypeError, ValueError, json.JSONDecodeError):
            return fallback_selection
        if age < timedelta(0) or age > timedelta(seconds=60):
            return fallback_selection
        if state.get("status") == "invalid":
            raise InvalidBioModelDirective(
                "the selected Telegram profile has an invalid model directive"
            )
        if state.get("status") != "directive":
            return fallback_selection
        model = state.get("model")
        effort = state.get("effort")
        if not isinstance(model, str) or not isinstance(effort, str):
            raise InvalidBioModelDirective(
                "the selected Telegram profile model state is invalid"
            )
        try:
            selected = parse_bio_model_directive(f"model={model} effort={effort}")
        except InvalidBioModelDirective as exc:
            raise InvalidBioModelDirective(
                "the selected Telegram profile model state is invalid"
            ) from exc
        if selected is None or selected[0] not in LIST1_BY_MODEL:
            raise InvalidBioModelDirective(
                "the selected Telegram profile model state is invalid"
            )
        if selected[1] not in model_efforts(selected[0]):
            raise InvalidBioModelDirective(
                "the selected Telegram profile model state is invalid"
            )
        return selected[0], selected[1], "telegram_bio"

    async def _prepare_reply(
        self,
        event: dict[str, Any],
        answers: RecruiterAnswers,
        store: Store,
        *,
        platform: str,
    ) -> dict[str, Any]:
        incoming = event["incoming_message"]
        prepared_answers = answers.for_recruiter_message(incoming)
        if not prepared_answers or not prepared_answers[0]["question"].startswith(
            "Complete candidate profile context"
        ):
            raise RuntimeError("the selected recruiter profile could not be prepared")
        now = datetime.now(ZoneInfo(self.settings.timezone))
        plan = await self.responder.plan(
            model=event["model"],
            category="recruiters",
            history=event["history"],
            current_message=incoming,
            now=event.get("received_at", now),
            style_profile=_style_profile(),
            prepared_answers=prepared_answers,
            recent_outgoing_replies=event["recent_replies"],
            vacancy_context=event["vacancy_context"],
            platform=platform,
            effort=event["effort"],
        )
        learning_question = _safe_learning_question(plan.get("learn_question"))
        if not learning_question:
            learning_question = _work_format_learning_question(incoming, answers)
        learning_requested = bool(learning_question)
        source_event_key = hashlib.sha256(
            f"{platform}:{event['profile_id']}:{event['thread_id']}:{event['message_id']}".encode()
        ).hexdigest()
        learning_queued = bool(
            learning_requested
            and store.enqueue_learning_question(
                learning_question,
                category="recruiters",
                profile_id=event["profile_id"],
                source_platform=platform,
                source_account_id=event["profile_id"],
                source_event_key=source_event_key,
            )
        )
        calendar_status = "none"
        calendar_result = "No calendar action is needed."
        action = plan.get("calendar_action", "none")
        start = plan.get("start")
        if action == "none" and plan.get("meeting_in_progress") and (
            plan.get("assistant_accepts_meeting") or plan.get("confirmed_agreement")
        ):
            # A draft cannot confirm a meeting when its calendar action was omitted.
            action = "create" if start and plan.get("confirmed_agreement") else "check"
        if action in {"check", "create"}:
            if not isinstance(start, str) or not start.strip():
                calendar_status = "time_unresolved"
                calendar_result = "TIME_UNRESOLVED; no time was confirmed."
            elif not self.calendar.configured:
                calendar_status = "unavailable"
                calendar_result = "CALENDAR_UNAVAILABLE; no time was confirmed."
            else:
                duration = plan.get("duration_minutes", 30)
                if not isinstance(duration, int) or not 5 <= duration <= 720:
                    raise ValueError("meeting duration is outside the allowed range")
                begins, ends = self.calendar.parse_interval(start, duration, self.calendar.timezone)
                if (begins <= now or meeting_too_soon(start, event.get("received_at", now), self.calendar.timezone)
                        or begins.hour < 9 or ends.date() != begins.date()):
                    calendar_status = "unavailable"
                    calendar_result = "QUIET_HOURS_BLOCKED; no time was confirmed."
                else:
                    is_free, interval = await asyncio.to_thread(self.calendar.check, start, duration)
                    if not is_free:
                        calendar_status = "busy"
                        calendar_result = "BUSY; no event was created."
                    elif (
                        action == "create"
                        and plan.get("confirmed_agreement")
                        and plan.get("assistant_accepts_meeting")
                    ):
                        source_key = hashlib.sha256(
                            f"{event['profile_id']}:{event['thread_id']}:{event['message_id']}".encode()
                        ).hexdigest()
                        await asyncio.to_thread(
                            self.calendar.create_external,
                            platform,
                            source_key,
                            start,
                            duration,
                            str(plan.get("title") or "Interview"),
                            event["recruiter_name"],
                        )
                        calendar_status = "created"
                        calendar_result = "FREE; calendar event successfully created."
                    else:
                        calendar_status = "free"
                        calendar_result = f"FREE at {interval}; no event created yet."

        if platform == "gmail" and calendar_status == "busy":
            # Free/busy does not identify who is already booked for this slot.
            reply = ""
        elif action in {"check", "create"}:
            reply = await self.responder.compose_with_calendar_result(
                model=event["model"],
                category="recruiters",
                history=event["history"],
                current_message=incoming,
                plan=plan,
                calendar_result=calendar_result,
                now=now,
                style_profile=_style_profile(),
                prepared_answers=prepared_answers,
                vacancy_context=event["vacancy_context"],
                platform=platform,
                effort=event["effort"],
            )
        else:
            reply = str(plan.get("reply") or "").strip()

        reply = reply.strip()
        if reply and plan.get("should_reply", True):
            language = check_reply_language(reply, incoming)
            if not language.passed:
                reply = await self.responder.rewrite_reply_language(
                    event["model"],
                    incoming,
                    reply,
                    language.expected,
                    effort=event["effort"],
                )
            if not check_reply_language(reply, incoming).passed:
                reply = ""
        else:
            reply = ""

        outcome = "reply" if reply else "owner_attention" if learning_requested else "no_reply"
        return {
            "version": "v1",
            "outcome": outcome,
            "reply_text": reply,
            "learning_question_queued": learning_queued,
            "calendar_status": calendar_status,
        }


class ReplyRequestHandler(BaseHTTPRequestHandler):
    server: "ReplyHTTPServer"

    def do_POST(self) -> None:
        routes = {
            "/v1/djinni/replies": "djinni",
            "/v1/linkedin/replies": "linkedin",
        }
        platform = routes.get(self.path)
        if platform is None:
            self._send_json(404, {"error": "not found", "retryable": False})
            return
        authorization = self.headers.get("Authorization", "")
        expected = f"Bearer {self.server.api.settings.reply_api_token}"
        if not hmac.compare_digest(authorization.encode("utf-8"), expected.encode("utf-8")):
            self._send_json(401, {"error": "unauthorized", "retryable": False})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"error": "invalid content length", "retryable": False})
            return
        if length <= 0 or length > MAX_BODY_BYTES:
            self._send_json(413, {"error": "request body size is invalid", "retryable": False})
            return
        try:
            payload = json.loads(self.rfile.read(length))
            status, result = asyncio.run(
                self.server.api.handle(payload, platform=platform)
            )
        except (UnicodeDecodeError, json.JSONDecodeError):
            status, result = 400, {"error": "invalid JSON body", "retryable": False}
        except Exception as exc:
            logger.warning("Reply API request failed (%s)", type(exc).__name__)
            status, result = 503, {"error": "reply preparation failed", "retryable": True}
        self._send_json(status, result)

    def _send_json(self, status: int, value: dict[str, Any]) -> None:
        encoded = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, format: str, *args: Any) -> None:
        logger.info("Reply API client=%s", self.client_address[0])


class ReplyHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], api: ReplyAPI) -> None:
        self.api = api
        super().__init__(address, ReplyRequestHandler)


def main() -> None:
    load_environment(include_account=False)
    settings = Settings.from_environment(require_telegram=False)
    for key in ("REPLY_API_TOKEN", "LEARNING_BOT_TOKEN", "TELEGRAM_API_ID", "TELEGRAM_API_HASH"):
        os.environ.pop(key, None)
    logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(message)s")
    api = ReplyAPI(settings)
    import threading
    threading.Thread(target=api.approvals.run_forever, name="reply-approvals", daemon=True).start()
    server = ReplyHTTPServer((settings.reply_api_host, settings.reply_api_port), api)
    logger.info("Private recruiter reply API listening on %s:%s", settings.reply_api_host, settings.reply_api_port)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
