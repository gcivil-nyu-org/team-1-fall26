from datetime import timedelta

from django.test import TestCase
from django.urls import reverse

from ..conflicts import scheduling_conflict_message
from ..flags import build_week_flags
from ..timeline import family_members
from ..week import build_week
from .test_paint_pages import NEW_YORK, FamilyMixin, at


class FamilyConflictTests(FamilyMixin, TestCase):
    def warning(self, people=(), start=None, end=None, **kwargs):
        return scheduling_conflict_message(
            workspace=self.workspace,
            starts_at=start or at(29, 10, 30),
            ends_at=end or at(29, 11, 30),
            participants=people,
            **kwargs,
        )

    def test_family_clashes_with_member_and_with_family(self):
        picnic = self.plan("Picnic", at(29, 10), 60)
        self.assertIn("Picnic", self.warning([self.lucia]))
        self.assertIn("Picnic", self.warning())
        picnic.participants.add(self.lucia)
        self.assertIn("Picnic", self.warning())
        self.assertIsNone(self.warning([self.mateo]))

    def test_add_event_review_warns_in_both_directions_and_allows_override(self):
        self.client.force_login(self.ana)
        url = reverse("events:workspace_create", args=[self.workspace.pk])
        existing = self.plan("Picnic", at(29, 10), 60)
        token = self.client.get(url).context["form"]["submission_token"].value()
        data = {
            "title": "Practice",
            "date": "2026-10-29",
            "start_time": "10:30",
            "end_time": "11:30",
            "timezone": "America/New_York",
            "transport_mode": "driving",
            "submission_token": token,
            "action": "preview",
        }
        self.assertContains(
            self.client.post(url, {**data, "participants": [self.lucia.pk]}),
            "Scheduling conflict:",
        )
        self.assertContains(self.client.post(url, data), "Scheduling conflict:")
        existing.participants.add(self.lucia)
        self.assertContains(self.client.post(url, data), "Scheduling conflict:")
        response = self.client.post(
            url, {**data, "action": "save", "allow_overlap": "on"}
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(self.workspace.events.filter(title="Practice").exists())

    def test_family_ignores_touching_tentative_private_and_self(self):
        self.plan("Ends before", at(29, 9), 90)
        self.plan("Starts after", at(29, 11, 30), 60)
        self.plan("Tentative", at(29, 10), 60, is_tentative=True)
        self.plan("Removed attendees", at(29, 10), 60, private_after_removal=True)
        current = self.plan("Current", at(29, 10), 60)
        self.assertIsNone(self.warning(exclude_event_id=current.pk))
        self.assertIsNone(self.warning([self.lucia], exclude_event_id=current.pk))

    def test_mixed_clash_flags_only_the_booked_member(self):
        picnic = self.plan("Picnic", at(29, 10), 60)
        one_kid = self.plan("Practice", at(29, 10, 30), 60, [self.lucia])
        week_start = picnic.starts_at.date() - timedelta(days=3)
        members = family_members([self.workspace])
        plans = [picnic, one_kid]
        flags = build_week_flags(plans, members, week_start, NEW_YORK, at(29, 9))
        self.assertEqual(
            [item["member"]["user"] for item in flags["double_booked"]], [self.lucia]
        )
        week = build_week(plans, members, week_start, NEW_YORK, week_start)
        self.assertEqual(
            [row["chips"][3]["overlap"] for row in week["rows"]], [False, False, True]
        )
