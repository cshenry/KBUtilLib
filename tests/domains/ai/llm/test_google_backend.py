"""Google's Batch Mode api type, over the real request path.

Every request goes through :class:`httpx.MockTransport`, so the URLs, the
credential HEADERS and the body shapes asserted here are the ones the backend
would really put on the wire.  The recorded responses are the bodies measured
against the live API on h100, 2026-12-07/08 -- in particular the
half-translated camelCase results dialect, which is the defect most of this
file exists to pin.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Tuple

import httpx
import pytest

from kbutillib.domains.ai.llm.apis.google import (
    GOOGLE_DEFERRED_STATES,
    GoogleBackend,
    batch_jsonl_body,
    native_base_url,
    normalise_batch_body,
    read_batch_line,
)
from kbutillib.domains.ai.llm.types import DeferredItem, LLMRequest

HANDLE = "batches/id9g25pzq4pzkyw0jvasivhjuiv0k7jek1wm"
RESULTS_FILE = "files/batch-id9g25pzq4pzkyw0jvasivhjuiv0k7jek1wm"

# One line of a real results file, abbreviated.  Note `finishReason`,
# `promptTokens` and `completionTokens`: Google's spellings, not OpenAI's.
LIVE_RESULT_LINE: Dict[str, Any] = {
    "custom_id": "call-a",
    "response": {
        "status_code": 200,
        "body": {
            "object": "chat.completion",
            "model": "gemini-3.5-flash-lite",
            "choices": [
                {
                    "message": {"role": "assistant", "content": '{"pick": "x"}'},
                    "finishReason": "stop",
                }
            ],
            "usage": {"promptTokens": 8, "completionTokens": 3, "totalTokens": 11},
        },
    },
}


class Recorder:
    """A mock transport that records every request and replies from a table."""

    def __init__(self, replies: Dict[Tuple[str, str], Any]) -> None:
        self.replies = replies
        self.seen: List[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        key = (request.method, request.url.path)
        reply = self.replies.get(key)
        if reply is None:
            return httpx.Response(404, json={"error": {"message": f"no stub {key}"}})
        if callable(reply):
            return reply(request)
        return reply

    def request(self, method: str, path: str) -> httpx.Request:
        for req in self.seen:
            if req.method == method and req.url.path == path:
                return req
        raise AssertionError(f"no {method} {path} in {[r.url.path for r in self.seen]}")

    def paths(self) -> List[str]:
        return [r.url.path for r in self.seen]


def backend(replies: Dict[Tuple[str, str], Any]) -> Tuple[GoogleBackend, Recorder]:
    rec = Recorder(replies)
    api = GoogleBackend(
        {"name": "gemini-paid", "api_key": "AIza-TEST-KEY"},
        transport=httpx.MockTransport(rec),
    )
    return api, rec


def items(n: int = 2) -> List[DeferredItem]:
    return [
        DeferredItem(
            custom_id=f"call-{letter}",
            request=LLMRequest(
                model="gemini-3.5-flash-lite",
                system="be brief",
                user=f"question {letter}",
                max_output_tokens=777,
                temperature=0,
            ),
        )
        for letter in "ab"[:n]
    ]


# ---------------------------------------------------------------------------
# The results dialect
# ---------------------------------------------------------------------------


class TestCamelCaseTranslation:
    """The trap: the envelope is OpenAI's, the bookkeeping fields are not."""

    def test_untranslated_usage_reads_as_measured_but_empty(self) -> None:
        """THE BUG THIS GUARDS, demonstrated against the shared reader.

        ``read_chat_envelope`` on the raw body returns a usage dict that is
        not ``None`` (so it reads as MEASURED) with every count ``None`` (so
        it totals zero).  That is strictly worse than no usage: a budgeted
        endpoint records real spend as free.  If this assertion ever fails,
        Google has started sending snake_case and the translation can go.
        """
        from kbutillib.domains.ai.llm.apis.http_common import read_chat_envelope

        raw = read_chat_envelope(LIVE_RESULT_LINE["response"]["body"])
        assert raw.usage == {"prompt_tokens": None, "completion_tokens": None}
        assert raw.finish_reason is None

    def test_translation_recovers_the_counts_and_the_finish_reason(self) -> None:
        body = normalise_batch_body(LIVE_RESULT_LINE["response"]["body"])
        assert body["usage"] == {
            "prompt_tokens": 8,
            "completion_tokens": 3,
            "total_tokens": 11,
        }
        assert body["choices"][0]["finish_reason"] == "stop"

    def test_an_existing_snake_case_key_is_not_clobbered(self) -> None:
        """If Google ships the OpenAI spelling, the translation must not undo
        it.  Catches a naive rename that overwrites the correct value with the
        legacy one."""
        body = normalise_batch_body(
            {"usage": {"prompt_tokens": 100, "promptTokens": 1}}
        )
        assert body["usage"]["prompt_tokens"] == 100
        assert "promptTokens" not in body["usage"]

    def test_the_model_s_own_answer_keys_are_untouched(self) -> None:
        """Only four keys are renamed.  A blanket camelCase rewrite would
        corrupt an answer object whose own fields are camelCase -- and the
        council's answers are free-form JSON."""
        body = normalise_batch_body(
            {"choices": [{"message": {"content": "x"}, "finishReason": "stop"}],
             "roleId": "GO:1234", "someOtherField": {"nestedKey": 1}}
        )
        assert body["roleId"] == "GO:1234"
        assert body["someOtherField"] == {"nestedKey": 1}
        assert body["choices"][0]["finish_reason"] == "stop"


class TestReadBatchLine:
    def test_a_good_row_is_parsed_with_its_usage(self) -> None:
        custom_id, result = read_batch_line(LIVE_RESULT_LINE)
        assert custom_id == "call-a"
        assert result.ok is True
        assert result.parsed == {"pick": "x"}
        assert result.usage == {"prompt_tokens": 8, "completion_tokens": 3}
        assert result.resolved_model == "gemini-3.5-flash-lite"

    def test_a_row_truncated_at_the_ceiling_is_not_an_answer(self) -> None:
        """Catches the ``finishReason`` miss END TO END: with no translation
        this row would come back ``ok=True`` and be stored as a vote."""
        line = json.loads(json.dumps(LIVE_RESULT_LINE))
        line["response"]["body"]["choices"][0]["finishReason"] = "length"
        custom_id, result = read_batch_line(line)
        assert custom_id == "call-a"
        assert result.ok is False
        assert result.truncated is True
        assert "truncated" in result.error.message

    def test_a_per_row_http_error_is_terminal_and_does_not_halt(self) -> None:
        """A 429 against ONE row of a FINISHED batch says nothing about the
        endpoint -- the batch was accepted and ran.  Reported
        ``invalid_output`` so it neither halts (``quota_exhausted``) nor
        retries (``transport``) the endpoint on one row's account."""
        line = {"custom_id": "call-a", "response": {"status_code": 429, "body": {}}}
        _, result = read_batch_line(line)
        assert result.ok is False
        assert result.error.kind == "invalid_output"

    def test_a_row_with_no_response_object_is_attributed_and_failed(self) -> None:
        custom_id, result = read_batch_line(
            {"custom_id": "call-a", "error": {"message": "boom"}}
        )
        assert custom_id == "call-a"
        assert result.ok is False

    def test_an_unreadable_line_is_unattributable(self) -> None:
        custom_id, result = read_batch_line(["not", "a", "mapping"])
        assert custom_id is None
        assert result.ok is False

    def test_a_row_whose_content_is_not_json_fails(self) -> None:
        line = json.loads(json.dumps(LIVE_RESULT_LINE))
        line["response"]["body"]["choices"][0]["message"]["content"] = "sorry, no"
        _, result = read_batch_line(line)
        assert result.ok is False
        assert "no single JSON object" in result.error.message


# ---------------------------------------------------------------------------
# URLs and the input file
# ---------------------------------------------------------------------------


class TestUrls:
    def test_native_base_strips_the_compat_suffix(self) -> None:
        assert native_base_url("https://x/v1beta/openai") == "https://x/v1beta"
        assert native_base_url("https://x/v1beta/openai/") == "https://x/v1beta"

    def test_a_non_compat_base_is_left_alone(self) -> None:
        assert native_base_url("https://x/v1beta") == "https://x/v1beta"

    def test_upload_base_is_a_rewrite_not_a_suffix(self) -> None:
        """``/upload/v1beta/files`` creates and ``/v1beta/files`` downloads, so
        the upload base cannot be derived by appending."""
        api, _ = backend({})
        assert api.upload_base_url.endswith("/upload/v1beta")
        assert "/openai" not in api.upload_base_url


class TestInputFile:
    def test_one_line_per_item_keyed_by_custom_id(self) -> None:
        body = batch_jsonl_body(items(2), params={})
        lines = [json.loads(line) for line in body.decode().splitlines()]
        assert [line["custom_id"] for line in lines] == ["call-a", "call-b"]
        assert all(line["url"] == "/v1/chat/completions" for line in lines)
        assert all(line["method"] == "POST" for line in lines)

    def test_the_params_mapping_is_merged_per_custom_id(self) -> None:
        body = batch_jsonl_body(
            items(2), params={"call-a": {"max_tokens": 5}, "call-b": {"max_tokens": 9}}
        )
        lines = {
            json.loads(line)["custom_id"]: json.loads(line)["body"]
            for line in body.decode().splitlines()
        }
        assert lines["call-a"]["max_tokens"] == 5
        assert lines["call-b"]["max_tokens"] == 9

    def test_max_output_tokens_arrives_as_max_tokens_from_the_shared_mapping(
        self,
    ) -> None:
        """THE ``max_output_tokens`` -> ``max_tokens`` TRANSLATION, asserted on
        the backend's own parameter mapping rather than on a literal here.

        Catches a batch body that spelled the ceiling differently from the
        interactive one -- which would be a different question asked of the
        same model, whose answers could not be compared with the interactive
        rows already in the store.
        """
        api, _ = backend({})
        params = api._deferred_params(items(1)[0].request)
        assert params["max_tokens"] == 777
        assert "max_output_tokens" not in params


# ---------------------------------------------------------------------------
# submit / poll / fetch over the wire
# ---------------------------------------------------------------------------

UPLOAD_OK = httpx.Response(
    200, json={"file": {"name": "files/up1", "state": "ACTIVE"}}
)
CREATE_OK = httpx.Response(
    200,
    json={
        "id": HANDLE,
        "object": "batch",
        "status": "in_progress",
        "request_counts": {"total": "2", "completed": "0", "failed": "0"},
    },
)


def native_state(state: str, with_output: bool = False) -> httpx.Response:
    meta: Dict[str, Any] = {
        "state": state,
        "batchStats": {"requestCount": "2"},
    }
    body: Dict[str, Any] = {"name": HANDLE, "metadata": meta}
    if with_output:
        body["response"] = {"responsesFile": RESULTS_FILE}
    return httpx.Response(200, json=body)


def results_body(*lines: Dict[str, Any]) -> httpx.Response:
    return httpx.Response(
        200, text="\n".join(json.dumps(line) for line in lines) + "\n"
    )


UPLOAD_PATH = "/upload/v1beta/files"
CREATE_PATH = "/v1beta/openai/batches"
STATE_PATH = f"/v1beta/{HANDLE}"
DOWNLOAD_PATH = f"/v1beta/{RESULTS_FILE}:download"


class TestSubmit:
    @pytest.mark.asyncio
    async def test_two_requests_upload_then_create(self) -> None:
        api, rec = backend({("POST", UPLOAD_PATH): UPLOAD_OK,
                            ("POST", CREATE_PATH): CREATE_OK})
        submission = await api.submit_deferred(items(2))
        assert submission.ok is True
        assert submission.handle == HANDLE
        assert submission.accepted == 2
        assert rec.paths() == [UPLOAD_PATH, CREATE_PATH]

    @pytest.mark.asyncio
    async def test_the_upload_uses_the_native_key_header_and_the_create_a_bearer(
        self,
    ) -> None:
        """THE MEASURED SPLIT: the Files API answers 401 to a bearer and the
        compat create answers 401 to ``x-goog-api-key``.  A test that checked
        only "a credential was sent" would pass with either header on either
        route, which is exactly the mistake that cost a session.
        """
        api, rec = backend({("POST", UPLOAD_PATH): UPLOAD_OK,
                            ("POST", CREATE_PATH): CREATE_OK})
        await api.submit_deferred(items(2))
        upload = rec.request("POST", UPLOAD_PATH)
        assert upload.headers["x-goog-api-key"] == "AIza-TEST-KEY"
        assert "authorization" not in upload.headers
        create = rec.request("POST", CREATE_PATH)
        assert create.headers["authorization"] == "Bearer AIza-TEST-KEY"
        assert "x-goog-api-key" not in create.headers

    @pytest.mark.asyncio
    async def test_the_create_names_the_uploaded_file(self) -> None:
        api, rec = backend({("POST", UPLOAD_PATH): UPLOAD_OK,
                            ("POST", CREATE_PATH): CREATE_OK})
        await api.submit_deferred(items(2))
        body = json.loads(rec.request("POST", CREATE_PATH).content)
        assert body["input_file_id"] == "files/up1"
        assert body["endpoint"] == "/v1/chat/completions"

    @pytest.mark.asyncio
    async def test_an_empty_submission_is_refused_without_a_request(self) -> None:
        api, rec = backend({})
        submission = await api.submit_deferred([])
        assert submission.ok is False
        assert rec.seen == []

    @pytest.mark.asyncio
    async def test_a_duplicate_custom_id_is_refused_before_anything_is_uploaded(
        self,
    ) -> None:
        """Two rows sharing one ``custom_id`` would make one of the two
        answers unattributable -- after both had been paid for.  Refused
        locally, so NOTHING is sent."""
        api, rec = backend({("POST", UPLOAD_PATH): UPLOAD_OK,
                            ("POST", CREATE_PATH): CREATE_OK})
        dupes = items(2)
        dupes[1] = DeferredItem(
            custom_id=dupes[0].custom_id, request=dupes[1].request
        )
        submission = await api.submit_deferred(dupes)
        assert submission.ok is False
        assert "duplicate custom_id" in submission.error.message
        assert rec.seen == []

    @pytest.mark.asyncio
    async def test_a_missing_key_is_an_auth_failure_with_nothing_sent(self) -> None:
        rec = Recorder({})
        api = GoogleBackend({"name": "g"}, transport=httpx.MockTransport(rec))
        submission = await api.submit_deferred(items(1))
        assert submission.ok is False
        assert submission.error.kind == "auth"
        assert rec.seen == []

    @pytest.mark.asyncio
    async def test_a_failed_upload_stops_before_the_create(self) -> None:
        api, rec = backend({
            ("POST", UPLOAD_PATH): httpx.Response(500, text="nope"),
            ("POST", CREATE_PATH): CREATE_OK,
        })
        submission = await api.submit_deferred(items(2))
        assert submission.ok is False
        assert rec.paths() == [UPLOAD_PATH]

    @pytest.mark.asyncio
    async def test_a_402_on_the_create_is_a_halting_quota_failure(self) -> None:
        """Google answers ``RESOURCE_EXHAUSTED`` to both 402 and 429; the 402
        must halt and the 429 must not."""
        api, _ = backend({
            ("POST", UPLOAD_PATH): UPLOAD_OK,
            ("POST", CREATE_PATH): httpx.Response(
                402, json={"error": {"code": 402, "status": "RESOURCE_EXHAUSTED"}}
            ),
        })
        submission = await api.submit_deferred(items(2))
        assert submission.ok is False
        assert submission.error.kind == "quota_exhausted"
        assert submission.error.halt_cause == "quota_exhausted"

    @pytest.mark.asyncio
    async def test_a_create_with_no_id_is_a_failure_not_a_silent_success(self) -> None:
        api, _ = backend({("POST", UPLOAD_PATH): UPLOAD_OK,
                          ("POST", CREATE_PATH): httpx.Response(200, json={})})
        submission = await api.submit_deferred(items(2))
        assert submission.ok is False
        assert submission.handle is None

    @pytest.mark.asyncio
    async def test_a_transport_exception_comes_back_typed_not_raised(self) -> None:
        def boom(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused")

        api, _ = backend({("POST", UPLOAD_PATH): boom})
        submission = await api.submit_deferred(items(1))
        assert submission.ok is False
        assert submission.error.kind == "transport"


class TestPoll:
    @pytest.mark.asyncio
    async def test_the_poll_uses_the_native_route_and_the_key_header(self) -> None:
        """The COMPAT per-batch GET is 400 for a handle it issued itself
        (measured), so polling must not go there."""
        api, rec = backend({("GET", STATE_PATH): native_state("BATCH_STATE_RUNNING")})
        state = await api.poll_deferred(HANDLE)
        assert state.ok is True
        assert state.state == "pending"
        assert rec.paths() == [STATE_PATH]
        assert rec.request("GET", STATE_PATH).headers["x-goog-api-key"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "provider_state,expected",
        sorted(GOOGLE_DEFERRED_STATES.items()),
    )
    async def test_every_known_state_maps_as_documented(
        self, provider_state: str, expected: str
    ) -> None:
        api, _ = backend({("GET", STATE_PATH): native_state(provider_state)})
        state = await api.poll_deferred(HANDLE)
        assert state.ok is True
        assert state.state == expected

    def test_cancelled_and_expired_are_failed_not_pending(self) -> None:
        """Both are FINISHED and will never produce results; calling them
        pending would poll a dead batch until something else timed it out."""
        assert GOOGLE_DEFERRED_STATES["BATCH_STATE_CANCELLED"] == "failed"
        assert GOOGLE_DEFERRED_STATES["BATCH_STATE_EXPIRED"] == "failed"

    @pytest.mark.asyncio
    async def test_an_unknown_state_is_a_failed_poll_not_a_failed_batch(self) -> None:
        """A provider adding a state name must not make a caller abandon work
        that is still running.  ``ok=False`` keeps the caller polling and
        leaves the ending to its own deadline."""
        api, _ = backend({("GET", STATE_PATH): native_state("BATCH_STATE_NEW_THING")})
        state = await api.poll_deferred(HANDLE)
        assert state.ok is False
        assert state.state == "pending"
        assert "BATCH_STATE_NEW_THING" in state.error.message

    @pytest.mark.asyncio
    async def test_a_500_is_a_failed_poll_that_claims_nothing_about_the_batch(
        self,
    ) -> None:
        api, _ = backend({("GET", STATE_PATH): httpx.Response(503, text="busy")})
        state = await api.poll_deferred(HANDLE)
        assert state.ok is False
        assert state.state == "pending"

    @pytest.mark.asyncio
    async def test_a_bare_handle_resolves_and_a_prefixed_one_is_not_doubled(
        self,
    ) -> None:
        api, rec = backend({("GET", STATE_PATH): native_state("BATCH_STATE_RUNNING")})
        await api.poll_deferred(HANDLE.split("/")[-1])
        await api.poll_deferred(HANDLE)
        assert rec.paths() == [STATE_PATH, STATE_PATH]


class TestFetch:
    @pytest.mark.asyncio
    async def test_results_are_keyed_by_custom_id(self) -> None:
        second = json.loads(json.dumps(LIVE_RESULT_LINE))
        second["custom_id"] = "call-b"
        api, rec = backend({
            ("GET", STATE_PATH): native_state("BATCH_STATE_SUCCEEDED", True),
            ("GET", DOWNLOAD_PATH): results_body(LIVE_RESULT_LINE, second),
        })
        results = await api.fetch_deferred(HANDLE)
        assert results.ok is True
        assert sorted(results.results) == ["call-a", "call-b"]
        assert results.results["call-a"].parsed == {"pick": "x"}
        assert rec.request("GET", DOWNLOAD_PATH).url.params["alt"] == "media"

    @pytest.mark.asyncio
    async def test_an_unreadable_line_does_not_discard_the_readable_ones(self) -> None:
        """The rows that parsed are answers already paid for; refusing the
        whole file over one bad line would throw them away."""
        api, _ = backend({
            ("GET", STATE_PATH): native_state("BATCH_STATE_SUCCEEDED", True),
            ("GET", DOWNLOAD_PATH): httpx.Response(
                200, text="{not json\n" + json.dumps(LIVE_RESULT_LINE) + "\n"
            ),
        })
        results = await api.fetch_deferred(HANDLE)
        assert results.ok is True
        assert list(results.results) == ["call-a"]

    @pytest.mark.asyncio
    async def test_a_batch_with_no_results_file_is_a_failure(self) -> None:
        api, _ = backend({
            ("GET", STATE_PATH): native_state("BATCH_STATE_SUCCEEDED", False)
        })
        results = await api.fetch_deferred(HANDLE)
        assert results.ok is False
        assert "responsesFile" in results.error.message

    @pytest.mark.asyncio
    async def test_the_output_is_also_read_from_the_metadata_position(self) -> None:
        """The live API reports ``responsesFile`` in two places; a reader that
        knew only one would fail on a response shaped like the other."""
        body = {
            "name": HANDLE,
            "metadata": {
                "state": "BATCH_STATE_SUCCEEDED",
                "output": {"responsesFile": RESULTS_FILE},
            },
        }
        api, _ = backend({
            ("GET", STATE_PATH): httpx.Response(200, json=body),
            ("GET", DOWNLOAD_PATH): results_body(LIVE_RESULT_LINE),
        })
        results = await api.fetch_deferred(HANDLE)
        assert results.ok is True
        assert list(results.results) == ["call-a"]

    @pytest.mark.asyncio
    async def test_a_failed_download_is_reported_not_raised(self) -> None:
        api, _ = backend({
            ("GET", STATE_PATH): native_state("BATCH_STATE_SUCCEEDED", True),
            ("GET", DOWNLOAD_PATH): httpx.Response(500, text="later"),
        })
        results = await api.fetch_deferred(HANDLE)
        assert results.ok is False


class TestChatPathUnchanged:
    def test_the_chat_url_pair_is_the_compat_one(self) -> None:
        """An endpoint moved from ``kind: openai`` to ``kind: google`` must ask
        the model the same question at the same URL; only the deferred surface
        is new."""
        api, _ = backend({})
        assert api.base_url.endswith("/v1beta/openai")
        assert api.supports_web_search is False

    @pytest.mark.asyncio
    async def test_an_ordinary_completion_still_posts_chat_completions(self) -> None:
        api, rec = backend({
            ("POST", "/v1beta/openai/chat/completions"): httpx.Response(
                200,
                json={
                    "model": "gemini-3.5-flash-lite",
                    "choices": [
                        {
                            "message": {"content": '{"pick": "y"}'},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 4, "completion_tokens": 2},
                },
            )
        })
        result = await api.complete(
            LLMRequest(model="gemini-3.5-flash-lite", user="hi")
        )
        assert result.ok is True
        assert result.parsed == {"pick": "y"}
        assert rec.paths() == ["/v1beta/openai/chat/completions"]
