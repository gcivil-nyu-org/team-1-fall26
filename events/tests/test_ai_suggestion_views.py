from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import Membership, Workspace
from events.ai_suggestions import _validate_suggestion
from events.models import Event


class AIEventSuggestionViewTests(TestCase):
    """Integration tests for AI-assisted event creation."""

    @classmethod
    def setUpTestData(cls):
        User = get_user_model()

        cls.caregiver = User.objects.create_user(
            username="ai_parent",
            password="TestPassword123!",
        )

        cls.kid = User.objects.create_user(
            username="ai_kid",
            password="TestPassword123!",
        )

        cls.outsider = User.objects.create_user(
            username="ai_outsider",
            password="TestPassword123!",
        )

        cls.workspace = Workspace.objects.create(
            name="AI Test Family",
            primary_admin=cls.caregiver,
        )

        Membership.objects.create(
            workspace=cls.workspace,
            user=cls.kid,
            role=Membership.Role.KID,
            invited_by=cls.caregiver,
            accepted_at=timezone.now(),
        )

    def setUp(self):
        self.url = reverse(
            "events:workspace_create",
            args=[self.workspace.pk],
        )

        self.description = (
            "Family dinner on November 20, 2026 " "from 6 PM to 8 PM at Olive Garden."
        )

        self.suggestion = {
            "title": "Family dinner",
            "date": "2026-11-20",
            "start_time": "18:00",
            "end_date": None,
            "end_time": "20:00",
            "location": "Olive Garden",
            "missing_fields": [],
        }

    def generate(self):
        return self.client.post(
            self.url,
            {
                "action": "generate_suggestion",
                "description": self.description,
                "timezone": "America/New_York",
            },
        )

    @patch("events.views.generate_event_suggestion")
    def test_caregiver_can_generate_suggestion(self, mock_ai):
        """An authorized caregiver can request an AI draft."""

        mock_ai.return_value = self.suggestion

        self.client.force_login(self.caregiver)

        response = self.generate()

        self.assertEqual(response.status_code, 200)

        self.assertTrue(response.context["ai_suggestion_generated"])

        form = response.context["form"]

        self.assertEqual(
            form.initial["title"],
            "Family dinner",
        )

        self.assertEqual(
            form.initial["date"],
            "2026-11-20",
        )

        self.assertEqual(
            form.initial["start_time"],
            "18:00",
        )

        self.assertEqual(
            form.initial["end_time"],
            "20:00",
        )

        self.assertEqual(
            form.initial["location"],
            "Olive Garden",
        )

        mock_ai.assert_called_once()

    @patch("events.views.generate_event_suggestion")
    def test_kid_cannot_generate_suggestion(self, mock_ai):
        """Kids cannot use caregiver-only AI generation."""

        self.client.force_login(self.kid)

        response = self.generate()

        # The kid is in this family, so "no access" rather than "not found" (#192).
        self.assertEqual(response.status_code, 403)

        mock_ai.assert_not_called()

    @patch("events.views.generate_event_suggestion")
    def test_outsider_cannot_generate_suggestion(self, mock_ai):
        """Users outside the family cannot generate its drafts."""

        self.client.force_login(self.outsider)

        response = self.generate()

        self.assertEqual(response.status_code, 404)

        mock_ai.assert_not_called()

    @patch("events.views.generate_event_suggestion")
    def test_suggestion_does_not_create_event(self, mock_ai):
        """Generating an AI suggestion must never save an event."""

        mock_ai.return_value = self.suggestion

        self.client.force_login(self.caregiver)

        before_count = Event.objects.count()

        response = self.generate()

        self.assertEqual(response.status_code, 200)

        self.assertEqual(
            Event.objects.count(),
            before_count,
        )

        self.assertTrue(response.context["ai_suggestion_generated"])

    @patch("events.views.generate_event_suggestion")
    def test_generated_draft_can_be_edited(self, mock_ai):
        """Caregivers can edit suggested details before saving."""

        mock_ai.return_value = self.suggestion

        self.client.force_login(self.caregiver)

        response = self.generate()

        self.assertEqual(response.status_code, 200)

        generated_form = response.context["form"]

        # Preserve the original signed submission token.
        token = generated_form["submission_token"].value()

        # Caregiver changes the AI-generated event title.
        edited_data = {
            "action": "preview",
            "submission_token": token,
            "title": "Friday family dinner",
            "date": "2026-11-20",
            "start_time": "18:00",
            "end_time": "20:00",
            "timezone": "America/New_York",
            "location": "Olive Garden",
            "transport_mode": Event.TransportMode.TRANSIT,
        }

        preview_response = self.client.post(
            self.url,
            edited_data,
        )

        self.assertEqual(
            preview_response.status_code,
            200,
        )

        preview_form = preview_response.context["form"]

        self.assertTrue(
            preview_form.is_valid(),
            preview_form.errors,
        )

        self.assertEqual(
            preview_response.context["event_details"].title,
            "Friday family dinner",
        )

        # Previewing the edited event does not save it.
        self.assertEqual(Event.objects.count(), 0)

        # The AI service should not be called a second time.
        mock_ai.assert_called_once()

    @patch("events.views.generate_event_suggestion")
    def test_missing_fields_are_listed_by_readable_name(self, mock_ai):
        mock_ai.return_value = {
            **self.suggestion,
            "start_time": None,
            "end_time": None,
            "missing_fields": ["start_time", "end_time"],
        }
        self.client.force_login(self.caregiver)

        response = self.generate()

        self.assertContains(response, "<li>Start time</li>", html=True)
        self.assertContains(response, "<li>End time</li>", html=True)
        self.assertNotContains(response, "StartTime")
        self.assertContains(response, "Review and edit the details below")

    def _raw(self, **changes):
        """What Groq answers, before validation."""
        return {
            "title": "Family dinner",
            "date": "2026-11-20",
            "start_time": "18:00",
            "end_date": None,
            "end_time": "20:00",
            "location": "Olive Garden",
            **changes,
        }

    @patch("events.views.generate_event_suggestion")
    def test_malformed_time_keeps_the_rest_of_the_suggestion(self, mock_ai):
        mock_ai.return_value = _validate_suggestion(self._raw(start_time="6 PM"))
        self.client.force_login(self.caregiver)

        response = self.generate()

        self.assertTrue(response.context["ai_suggestion_generated"])
        self.assertEqual(response.context["ai_form"].non_field_errors(), [])
        form = response.context["form"]
        self.assertEqual(form["title"].value(), "Family dinner")
        self.assertEqual(form["date"].value(), "2026-11-20")
        self.assertEqual(form["location"].value(), "Olive Garden")
        self.assertFalse(form["start_time"].value())
        self.assertContains(response, "<li>Start time</li>", html=True)
        self.assertNotContains(response, "Invalid start_time")

    @patch("events.views.generate_event_suggestion")
    def test_compact_date_fills_the_date_input(self, mock_ai):
        mock_ai.return_value = _validate_suggestion(self._raw(date="20261120"))
        self.client.force_login(self.caregiver)

        response = self.generate()

        self.assertContains(response, 'value="2026-11-20"')
        self.assertNotContains(response, 'value="20261120"')

    @patch("events.views.generate_event_suggestion")
    def test_all_missing_fields_get_readable_labels(self, mock_ai):
        mock_ai.return_value = _validate_suggestion(
            self._raw(title=None, date=None, start_time=None, end_time=None)
        )
        self.client.force_login(self.caregiver)

        response = self.generate()

        self.assertEqual(
            response.context["ai_missing_labels"],
            ["Title", "Date", "Start time", "End time"],
        )
        for label in ("Title", "Date", "Start time", "End time"):
            self.assertContains(response, f"<li>{label}</li>", html=True)

    @patch("events.views.generate_event_suggestion")
    def test_complete_suggestion_shows_no_missing_list(self, mock_ai):
        mock_ai.return_value = _validate_suggestion(self._raw())
        self.client.force_login(self.caregiver)

        response = self.generate()

        self.assertEqual(response.context["ai_missing_labels"], [])
        self.assertNotContains(response, "Required information is missing")

    @patch("events.views.generate_event_suggestion")
    def test_same_day_suggestion_leaves_end_day_unticked(self, mock_ai):
        mock_ai.return_value = _validate_suggestion(self._raw())
        self.client.force_login(self.caregiver)

        response = self.generate()

        self.assertFalse(response.context["form"]["end_date"].value())
        self.assertNotContains(response, "data-toggle-end-date checked")

    @patch("events.views.generate_event_suggestion")
    def test_overnight_suggestion_saves_as_ending_the_next_day(self, mock_ai):
        # The real validator turns "10pm to 2am" into an event that ends the next day.
        mock_ai.return_value = _validate_suggestion(
            {
                "title": "Sleepover pickup",
                "date": "2026-11-20",
                "start_time": "22:00",
                "end_date": None,
                "end_time": "02:00",
                "location": None,
            }
        )
        self.client.force_login(self.caregiver)

        response = self.generate()

        form = response.context["form"]
        self.assertEqual(form["end_date"].value(), "2026-11-21")
        self.assertContains(response, "data-toggle-end-date checked", html=False)

        saved = self.client.post(
            self.url,
            {
                "action": "save",
                "submission_token": form["submission_token"].value(),
                "title": form["title"].value(),
                "date": form["date"].value(),
                "start_time": form["start_time"].value(),
                "end_date": form["end_date"].value(),
                "end_time": form["end_time"].value(),
                "timezone": "America/New_York",
                "transport_mode": Event.TransportMode.TRANSIT,
            },
        )

        self.assertEqual(saved.status_code, 302)
        event = Event.objects.get()
        zone = ZoneInfo("America/New_York")
        self.assertEqual(
            event.starts_at.astimezone(zone).isoformat(), "2026-11-20T22:00:00-05:00"
        )
        self.assertEqual(
            event.ends_at.astimezone(zone).isoformat(), "2026-11-21T02:00:00-05:00"
        )

    @patch("events.views.generate_event_suggestion")
    def test_missing_fields_are_shown_to_caregiver(
        self,
        mock_ai,
    ):
        """Missing AI details are identified before event creation."""

        incomplete_suggestion = {
            **self.suggestion,
            "end_time": None,
            "missing_fields": ["end_time"],
        }

        mock_ai.return_value = incomplete_suggestion

        self.client.force_login(self.caregiver)

        response = self.generate()

        self.assertEqual(response.status_code, 200)

        self.assertIn(
            "end_time",
            response.context["ai_missing_fields"],
        )

        form = response.context["form"]

        self.assertFalse(form.initial.get("end_time"))

        self.assertEqual(Event.objects.count(), 0)

    def test_unavailable_status_shown_when_groq_key_missing(self):
        self.client.force_login(self.caregiver)
        with patch("events.views.ai_enabled", return_value=False):
            response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Create an event with AI")
        self.assertContains(response, "AI suggestions are unavailable right now.")
        self.assertNotContains(response, "Describe your event")

    def test_invalid_timezone_shows_validation_error_without_calling_ai(self):
        self.client.force_login(self.caregiver)
        with patch("events.views.ai_enabled", return_value=True), patch(
            "events.views.generate_event_suggestion"
        ) as mock_ai:
            response = self.client.post(
                self.url,
                {
                    "action": "generate_suggestion",
                    "description": "Soccer practice tomorrow from 4 PM to 5 PM.",
                    "timezone": "Invalid/Timezone",
                },
            )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Choose a valid timezone.")
        mock_ai.assert_not_called()

    def assertInOrder(self, response, *parts):
        html = response.content.decode()
        places = [html.find(part) for part in parts]
        self.assertNotIn(-1, places, dict(zip(parts, places)))
        self.assertEqual(places, sorted(places))

    def test_ai_comes_first_then_the_other_two_ways(self):
        self.client.force_login(self.caregiver)
        for enabled in (True, False):
            with patch("events.views.ai_enabled", return_value=enabled):
                response = self.client.get(self.url)
            self.assertInOrder(
                response,
                "Create an event with AI",
                "or add an event yourself",
                'data-event-tab="manual"',
                'data-event-tab="scan"',
                "What are we planning?",
            )
            # A fresh form opens at the top, on the AI section.
            self.assertNotContains(response, "data-show-first")

    def test_ai_wording_fits_any_kind_of_group(self):
        self.client.force_login(self.caregiver)
        with patch("events.views.ai_enabled", return_value=True):
            response = self.client.get(self.url)
        self.assertContains(response, "Describe your event in your own words")
        self.assertNotContains(response, "family event")

    @patch("events.views.generate_event_suggestion")
    def test_suggestion_opens_at_the_filled_form(self, mock_ai):
        mock_ai.return_value = {**self.suggestion, "missing_fields": ["end_time"]}
        self.client.force_login(self.caregiver)
        response = self.generate()
        self.assertInOrder(
            response,
            "or add an event yourself",
            "data-show-first",
            "Suggestion ready",
            "Required information is missing",
            "What are we planning?",
        )
        # What they wrote stays, so they can change it and try again.
        self.assertContains(response, self.description)

    @patch("events.views.generate_event_suggestion")
    def test_refused_description_stays_on_the_ai_section(self, mock_ai):
        self.client.force_login(self.caregiver)
        self.description = "Dinner"
        response = self.generate()
        self.assertInOrder(
            response, "in a little more detail", "or add an event yourself"
        )
        self.assertNotContains(response, "data-show-first")
        mock_ai.assert_not_called()

    def test_review_and_errors_open_at_the_form(self):
        self.client.force_login(self.caregiver)
        for action in ("preview", "save"):
            response = self.client.post(self.url, {"action": action, "title": ""})
            self.assertContains(response, "data-show-first")
