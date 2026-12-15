import io
from datetime import datetime, timezone
from unittest.mock import Mock, patch

import requests
from django.core.management import CommandError, call_command
from django.test import SimpleTestCase

from events import upstream
from events.ai_forms import AIEventSuggestionForm
from events.ai_suggestions import (
    DEFAULT_MODEL,
    EventSuggestionError,
    _suggestion_error,
    _validate_suggestion,
    ai_runtime_status,
    configured_model,
    generate_event_suggestion,
)


class AIEventSuggestionFormTests(SimpleTestCase):

    def test_accepts_valid_description(self):
        form = AIEventSuggestionForm(
            data={"description": ("Family dinner on November 20 at 6 PM.")}
        )
        self.assertTrue(form.is_valid())

    def test_rejects_short_description(self):
        form = AIEventSuggestionForm(data={"description": "Dinner"})
        self.assertFalse(form.is_valid())

    def test_rejects_empty_description(self):
        form = AIEventSuggestionForm(data={"description": ""})
        self.assertFalse(form.is_valid())


class AIEventValidationTests(SimpleTestCase):

    def setUp(self):
        self.valid_data = {
            "title": "Family dinner",
            "date": "2026-11-20",
            "start_time": "18:00",
            "end_date": None,
            "end_time": "20:00",
            "location": "Olive Garden",
        }

    def test_valid_event_details(self):
        result = _validate_suggestion(self.valid_data)
        self.assertEqual(result["title"], "Family dinner")
        self.assertEqual(result["start_time"], "18:00")
        self.assertEqual(result["missing_fields"], [])

    def test_missing_end_time_is_detected(self):
        self.valid_data["end_time"] = None
        result = _validate_suggestion(self.valid_data)
        self.assertIn("end_time", result["missing_fields"])

    def test_invalid_date_is_dropped_and_the_rest_kept(self):
        self.valid_data["date"] = "2026-99-99"
        result = _validate_suggestion(self.valid_data)
        self.assertIsNone(result["date"])
        self.assertEqual(result["missing_fields"], ["date"])
        self.assertEqual(result["title"], "Family dinner")
        self.assertEqual(result["location"], "Olive Garden")

    def test_invalid_time_is_dropped_and_the_rest_kept(self):
        for bad in ("29:99", "3:00 PM", "tomorrow"):
            with self.subTest(bad=bad):
                result = _validate_suggestion({**self.valid_data, "start_time": bad})
                self.assertIsNone(result["start_time"])
                self.assertEqual(result["missing_fields"], ["start_time"])
                self.assertEqual(result["date"], "2026-11-20")
                self.assertEqual(result["end_time"], "20:00")

    def test_invalid_end_date_is_dropped(self):
        result = _validate_suggestion({**self.valid_data, "end_date": "soon"})
        self.assertIsNone(result["end_date"])
        self.assertEqual(result["missing_fields"], [])

    def test_compact_iso_dates_are_written_as_yyyy_mm_dd(self):
        # Python accepts these, but a date input would show them as empty.
        for raw in ("20261120", "2026-W47-5"):
            with self.subTest(raw=raw):
                result = _validate_suggestion({**self.valid_data, "date": raw})
                self.assertEqual(result["date"], "2026-11-20")

    def test_end_time_before_start_time_ends_the_next_day(self):
        result = _validate_suggestion(
            {**self.valid_data, "start_time": "22:00", "end_time": "02:00"}
        )
        self.assertEqual(result["date"], "2026-11-20")
        self.assertEqual(result["end_date"], "2026-11-21")

    def test_end_time_before_start_time_keeps_an_explicit_end_date(self):
        result = _validate_suggestion(
            {
                **self.valid_data,
                "start_time": "22:00",
                "end_date": "2026-11-23",
                "end_time": "02:00",
            }
        )
        self.assertEqual(result["end_date"], "2026-11-23")

    def test_end_at_midnight_ends_the_next_day(self):
        result = _validate_suggestion(
            {**self.valid_data, "start_time": "22:00", "end_time": "00:00"}
        )
        self.assertEqual(result["end_date"], "2026-11-21")

    def test_seconds_are_compared_after_normalizing(self):
        result = _validate_suggestion(
            {**self.valid_data, "start_time": "22:00:00", "end_time": "02:30:00"}
        )
        self.assertEqual(result["start_time"], "22:00")
        self.assertEqual(result["end_time"], "02:30")
        self.assertEqual(result["end_date"], "2026-11-21")

    def test_equal_start_and_end_times_get_no_end_date(self):
        result = _validate_suggestion(
            {**self.valid_data, "start_time": "18:00", "end_time": "18:00"}
        )
        self.assertIsNone(result["end_date"])

    def test_overnight_crosses_month_and_year_end(self):
        for start_day, next_day in (
            ("2026-11-30", "2026-12-01"),
            ("2026-12-31", "2027-01-01"),
        ):
            with self.subTest(start_day=start_day):
                result = _validate_suggestion(
                    {
                        **self.valid_data,
                        "date": start_day,
                        "start_time": "23:00",
                        "end_time": "01:00",
                    }
                )
                self.assertEqual(result["end_date"], next_day)

    def test_bad_end_date_before_start_falls_back_to_next_day(self):
        # The end date can't be right, but the times still say "overnight".
        result = _validate_suggestion(
            {
                **self.valid_data,
                "start_time": "22:00",
                "end_date": "2026-11-19",
                "end_time": "02:00",
            }
        )
        self.assertEqual(result["end_date"], "2026-11-21")

    def test_no_end_day_guess_when_a_time_was_dropped(self):
        result = _validate_suggestion(
            {**self.valid_data, "start_time": "bad", "end_time": "02:00"}
        )
        self.assertIsNone(result["end_date"])
        self.assertEqual(result["missing_fields"], ["start_time"])

    def test_every_required_field_has_a_readable_label(self):
        from events.ai_suggestions import MISSING_FIELD_LABELS

        result = _validate_suggestion(dict.fromkeys(self.valid_data))
        self.assertEqual(
            [MISSING_FIELD_LABELS[field] for field in result["missing_fields"]],
            ["Title", "Date", "Start time", "End time"],
        )

    def test_end_date_before_start_date_is_dropped(self):
        result = _validate_suggestion({**self.valid_data, "end_date": "2026-11-19"})
        self.assertIsNone(result["end_date"])

    def test_same_day_event_gets_no_end_date(self):
        result = _validate_suggestion(self.valid_data)
        self.assertIsNone(result["end_date"])

    def test_no_end_day_guess_without_a_start_date(self):
        result = _validate_suggestion(
            {
                **self.valid_data,
                "date": None,
                "start_time": "22:00",
                "end_time": "02:00",
            }
        )
        self.assertIsNone(result["end_date"])
        self.assertEqual(result["missing_fields"], ["date"])

    def test_unknown_fields_are_rejected(self):
        self.valid_data["extra"] = "unexpected"
        with self.assertRaises(EventSuggestionError):
            _validate_suggestion(self.valid_data)


class AIEventServiceTests(SimpleTestCase):

    def setUp(self):
        self.valid_data = {
            "title": "Family dinner",
            "date": "2026-11-20",
            "start_time": "18:00",
            "end_date": None,
            "end_time": "20:00",
            "location": "Olive Garden",
        }

    @patch.dict("os.environ", {"GROQ_API_KEY": "test-key"})
    @patch("events.ai_suggestions.requests.post")
    def test_generates_suggestion(self, mock_post):
        import json

        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "content": [
                        {
                            "type": "output_text",
                            "text": json.dumps(self.valid_data),
                        }
                    ],
                }
            ],
        }
        mock_post.return_value = response

        result = generate_event_suggestion(
            "Family dinner on November 20 from 6 to 8 PM.",
            timezone_name="America/New_York",
            reference_datetime=datetime(2026, 11, 11, 12, 0, tzinfo=timezone.utc),
        )

        self.assertEqual(result["title"], "Family dinner")
        self.assertEqual(result["date"], "2026-11-20")
        self.assertEqual(result["missing_fields"], [])
        mock_post.assert_called_once()

    @patch.dict("os.environ", {"GROQ_API_KEY": "test-key"})
    @patch("events.ai_suggestions.requests.post")
    def test_prompt_names_the_weekday_of_each_coming_date(self, mock_post):
        # Live bug (Dec 12 2026, a Saturday): "next Tuesday" came back as Sat Dec 19.
        mock_post.side_effect = requests.Timeout("stop after the request is built")
        with self.assertRaises(EventSuggestionError):
            generate_event_suggestion(
                "Leo soccer practice next Tuesday at 4:30 PM.",
                timezone_name="America/New_York",
                reference_datetime=datetime(2026, 12, 12, 23, 0, tzinfo=timezone.utc),
            )
        prompt = mock_post.call_args.kwargs["json"]["input"]
        self.assertIn("2026-12-12T18:00:00-05:00 (Saturday)", prompt)
        self.assertIn(
            "Next 14 days: Sun 2026-12-13, Mon 2026-12-14, Tue 2026-12-15", prompt
        )
        self.assertIn("Sat 2026-12-26\n", prompt)

    def _groq_answer(self, mock_post, data):
        import json

        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": json.dumps(data)}],
                }
            ],
        }
        mock_post.return_value = response

    def _suggest(self, description="Family dinner on November 20 from 6 to 8 PM."):
        return generate_event_suggestion(
            description,
            timezone_name="America/New_York",
            reference_datetime=datetime(2026, 11, 11, 12, 0, tzinfo=timezone.utc),
        )

    @patch.dict("os.environ", {"GROQ_API_KEY": "test-key"})
    @patch("events.ai_suggestions.requests.post")
    def test_malformed_time_from_groq_still_returns_a_suggestion(self, mock_post):
        self._groq_answer(mock_post, {**self.valid_data, "start_time": "6 PM"})

        result = self._suggest()

        self.assertIsNone(result["start_time"])
        self.assertEqual(result["missing_fields"], ["start_time"])
        self.assertEqual(result["title"], "Family dinner")
        self.assertEqual(result["date"], "2026-11-20")
        self.assertEqual(result["location"], "Olive Garden")

    @patch.dict("os.environ", {"GROQ_API_KEY": "test-key"})
    @patch("events.ai_suggestions.requests.post")
    def test_compact_date_from_groq_is_normalized(self, mock_post):
        self._groq_answer(mock_post, {**self.valid_data, "date": "20261120"})

        self.assertEqual(self._suggest()["date"], "2026-11-20")

    @patch.dict("os.environ", {"GROQ_API_KEY": "test-key"})
    @patch("events.ai_suggestions.requests.post")
    def test_overnight_answer_from_groq_ends_the_next_day(self, mock_post):
        self._groq_answer(
            mock_post,
            {**self.valid_data, "start_time": "22:00", "end_time": "02:00"},
        )

        result = self._suggest("Sleepover on November 20 from 10pm to 2am.")

        self.assertEqual(result["end_date"], "2026-11-21")
        self.assertEqual(result["missing_fields"], [])

    @patch.dict("os.environ", {"GROQ_API_KEY": "test-key"})
    @patch("events.ai_suggestions.requests.post")
    def test_every_field_malformed_still_returns_all_missing(self, mock_post):
        self._groq_answer(
            mock_post,
            {
                **self.valid_data,
                "date": "next week",
                "start_time": "evening",
                "end_time": "late",
                "end_date": "later",
            },
        )

        result = self._suggest()

        self.assertEqual(result["missing_fields"], ["date", "start_time", "end_time"])
        self.assertIsNone(result["end_date"])
        self.assertEqual(result["title"], "Family dinner")

    def test_missing_api_key(self):
        with patch.dict("os.environ", {"GROQ_API_KEY": ""}):
            with self.assertRaises(EventSuggestionError):
                generate_event_suggestion(
                    "Family dinner tomorrow at 6 PM.",
                    timezone_name="America/New_York",
                )

    @patch.dict("os.environ", {"GROQ_API_KEY": "test-key"})
    @patch("events.ai_suggestions.requests.post")
    def test_invalid_ai_response(self, mock_post):
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "status": "completed",
            "output": [],
        }
        mock_post.return_value = response

        with self.assertRaises(EventSuggestionError):
            generate_event_suggestion(
                "Family dinner tomorrow at 6 PM.",
                timezone_name="America/New_York",
            )

    def test_configured_model_defaults_and_respects_env_override(self):
        with patch.dict("os.environ", {"GROQ_EVENT_MODEL": ""}):
            self.assertEqual(configured_model(), DEFAULT_MODEL)
        with patch.dict("os.environ", {"GROQ_EVENT_MODEL": "openai/gpt-oss-120b"}):
            self.assertEqual(configured_model(), "openai/gpt-oss-120b")

    def test_ai_runtime_status_and_check_ai_command_without_key(self):
        err = io.StringIO()
        with patch.dict("os.environ", {"GROQ_API_KEY": ""}):
            status = ai_runtime_status(probe=False)
            self.assertFalse(status["ready"])
            self.assertFalse(status["configured"])
            with self.assertRaises(CommandError):
                call_command("check_ai", stderr=err)
        self.assertIn("AI_READINESS=unavailable", err.getvalue())

    @patch("events.ai_suggestions.requests.get")
    def test_check_ai_command_probes_model_without_leaking_key(self, mock_get):
        out = io.StringIO()
        resp = Mock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = {"id": DEFAULT_MODEL}
        mock_get.return_value = resp
        with patch.dict(
            "os.environ",
            {"GROQ_API_KEY": "super-secret-groq-key", "GROQ_EVENT_MODEL": ""},
        ):
            call_command("check_ai", "--probe", stdout=out)
        self.assertIn("AI_READINESS=ready", out.getvalue())
        self.assertIn(DEFAULT_MODEL, out.getvalue())
        self.assertNotIn("super-secret-groq-key", out.getvalue())

    def test_ai_runtime_status_without_probe_reports_ready_when_key_set(self):
        with patch.dict("os.environ", {"GROQ_API_KEY": "test-key"}):
            status = ai_runtime_status(probe=False)
        self.assertTrue(status["ready"])
        self.assertTrue(status["configured"])

    @patch("events.ai_suggestions.requests.get")
    def test_ai_runtime_status_probe_failure_modes(self, mock_get):
        with patch.dict("os.environ", {"GROQ_API_KEY": "test-key"}):
            bad_model_resp = Mock()
            bad_model_resp.raise_for_status.return_value = None
            bad_model_resp.json.return_value = {"id": "other-model"}
            mock_get.return_value = bad_model_resp
            mismatch = ai_runtime_status(probe=True)
            self.assertFalse(mismatch["ready"])
            self.assertIn("was not confirmed", mismatch["error"])

            err_resp = Mock()
            err_resp.status_code = 401
            mock_get.return_value.raise_for_status.side_effect = requests.HTTPError(
                response=err_resp
            )
            http_err = ai_runtime_status(probe=True)
            self.assertFalse(http_err["ready"])
            self.assertIn("HTTP 401", http_err["error"])

            mock_get.return_value.raise_for_status.side_effect = None
            mock_get.side_effect = requests.Timeout("timed out")
            net_err = ai_runtime_status(probe=True)
            self.assertFalse(net_err["ready"])
            self.assertIn("Timeout", net_err["error"])

    def test_validate_and_generate_input_error_handling(self):
        with self.assertRaises(EventSuggestionError):
            _validate_suggestion({**self.valid_data, "start_time": 1800})
        with self.assertRaises(EventSuggestionError):
            _validate_suggestion({**self.valid_data, "title": "A" * 201})
        with self.assertRaises(EventSuggestionError):
            _validate_suggestion({**self.valid_data, "location": "B" * 256})

        with patch.dict("os.environ", {"GROQ_API_KEY": "test-key"}):
            with self.assertRaises(EventSuggestionError):
                generate_event_suggestion(123, timezone_name="America/New_York")
            with self.assertRaises(EventSuggestionError):
                generate_event_suggestion("Too short", timezone_name="America/New_York")
            with self.assertRaises(EventSuggestionError):
                generate_event_suggestion(
                    "Family dinner tomorrow at 6 PM.", timezone_name="Not/ATimezone"
                )
            with self.assertRaises(EventSuggestionError):
                generate_event_suggestion(
                    "Family dinner tomorrow at 6 PM.",
                    timezone_name="America/New_York",
                    reference_datetime=datetime(2026, 11, 11, 12, 0),
                )

    def test_suggestion_error_mapping_for_upstream_failures(self):
        self.assertIn(
            "busy",
            str(_suggestion_error(upstream.RecentlyUnavailable("groq"))),
        )
        self.assertIn("too long", str(_suggestion_error(requests.Timeout("slow"))))

        resp_429 = Mock(status_code=429)
        self.assertIn(
            "limit",
            str(_suggestion_error(requests.HTTPError(response=resp_429))),
        )
        resp_401 = Mock(status_code=401)
        self.assertIn(
            "unavailable",
            str(_suggestion_error(requests.HTTPError(response=resp_401))),
        )
        resp_500 = Mock(status_code=500)
        self.assertIn(
            "could not generate",
            str(_suggestion_error(requests.HTTPError(response=resp_500))),
        )
        self.assertIn(
            "unavailable",
            str(_suggestion_error(requests.ConnectionError("down"))),
        )
