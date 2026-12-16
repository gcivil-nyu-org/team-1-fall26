from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone as django_timezone

from accounts.models import Membership, Workspace
from calendars.models import CalendarConnection

from ..models import Event

NEW_YORK = ZoneInfo("America/New_York")


class ChangeTimeFromEventPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.admin = User.objects.create_user(username="Ana", password="FamilyTest2026!")
        cls.parent = User.objects.create_user(username="Mateo", password="x")
        cls.kid = User.objects.create_user(username="Lucia", password="x")
        cls.workspace = Workspace.objects.create(name="Reyes", primary_admin=cls.admin)
        for user, role in (
            (cls.parent, Membership.Role.PARENT),
            (cls.kid, Membership.Role.KID),
        ):
            Membership.objects.create(
                workspace=cls.workspace,
                user=user,
                role=role,
                invited_by=cls.admin,
                accepted_at=django_timezone.now(),
            )

    def setUp(self):
        self.starts = datetime(2026, 11, 20, 16, 0, tzinfo=NEW_YORK)
        self.event = Event.objects.create(
            created_by=self.admin,
            workspace=self.workspace,
            title="Soccer",
            starts_at=self.starts,
            ends_at=self.starts + timedelta(hours=1),
            timezone_name="America/New_York",
        )
        self.client.force_login(self.admin)

    def change(self, starts_at, ends_at, user=None):
        if user:
            self.client.force_login(user)
        return self.client.post(
            reverse("events:change_time", args=[self.event.pk]),
            {
                "starts_date": starts_at[:10],
                "starts_time": starts_at[11:],
                "ends_date": ends_at[:10],
                "ends_time": ends_at[11:],
            },
        )

    def test_page_leaves_changing_the_time_to_edit_event(self):
        response = self.client.get(reverse("events:detail", args=[self.event.pk]))

        self.assertNotContains(response, 'class="when-edit"')
        self.assertContains(response, reverse("events:edit", args=[self.event.pk]))
        self.assertContains(response, "Delete event")

    def test_changing_the_time_uses_the_events_own_time_zone(self):
        response = self.change("2026-11-20T18:30", "2026-11-20T20:00")

        self.assertRedirects(response, reverse("events:detail", args=[self.event.pk]))
        self.event.refresh_from_db()
        self.assertEqual(
            self.event.starts_at, datetime(2026, 11, 20, 18, 30, tzinfo=NEW_YORK)
        )
        self.assertEqual(
            self.event.ends_at, datetime(2026, 11, 20, 20, 0, tzinfo=NEW_YORK)
        )

    def test_an_earlier_clock_time_on_the_same_day_is_refused(self):
        response = self.change("2026-12-31T22:00", "2026-12-31T01:00")
        self.assertContains(
            self.client.get(response.url), "End time must be later than start time."
        )
        self.event.refresh_from_db()
        self.assertEqual(self.event.starts_at, self.starts)

    def test_an_end_on_the_next_day_is_accepted(self):
        response = self.change("2026-12-31T22:00", "2027-01-01T01:00")
        self.assertRedirects(response, reverse("events:detail", args=[self.event.pk]))
        self.event.refresh_from_db()
        self.assertEqual(
            self.event.starts_at, datetime(2026, 12, 31, 22, tzinfo=NEW_YORK)
        )
        self.assertEqual(self.event.ends_at, datetime(2027, 1, 1, 1, tzinfo=NEW_YORK))

    def test_the_end_day_uses_its_own_dst_rules(self):
        response = self.change("2027-03-13T22:00", "2027-03-14T02:30")
        page = self.client.get(response.url)
        self.assertContains(page, "because clocks spring forward")
        self.event.refresh_from_db()
        self.assertEqual(self.event.starts_at, self.starts)

    def test_end_must_be_after_start_and_both_are_needed(self):
        for starts_at, ends_at in (
            ("2026-11-20T18:00", "2026-11-20T18:00"),
            ("2026-11-20T18:00", "2026-11-19T17:00"),
            ("2026-11-20T18:00", ""),
            ("not a time", "2026-11-20T19:00"),
        ):
            with self.subTest(starts_at=starts_at, ends_at=ends_at):
                response = self.change(starts_at, ends_at)
                self.assertEqual(response.status_code, 302)
                self.event.refresh_from_db()
                self.assertEqual(self.event.starts_at, self.starts)

    def test_other_parents_can_change_but_kids_cannot(self):
        self.assertEqual(
            self.change(
                "2026-11-20T17:00", "2026-11-20T18:00", self.parent
            ).status_code,
            302,
        )
        self.event.refresh_from_db()
        self.assertEqual(self.event.starts_at.hour, 22)  # 17:00 New York in UTC

        self.client.force_login(self.kid)
        self.assertEqual(
            self.change("2026-11-20T09:00", "2026-11-20T10:00").status_code, 403
        )
        page = self.client.get(reverse("events:detail", args=[self.event.pk]))
        self.assertNotContains(page, "Delete event")
        self.assertNotContains(page, 'class="when-edit"')

    def test_google_calendar_events_stay_read_only(self):
        connection = CalendarConnection.objects.create(
            user=self.admin,
            workspace=self.workspace,
            provider=CalendarConnection.Provider.GOOGLE,
        )
        Event.objects.filter(pk=self.event.pk).update(
            source=Event.Source.GOOGLE,
            calendar_connection=connection,
            external_id="g-1",
        )

        self.assertEqual(
            self.change("2026-11-20T09:00", "2026-11-20T10:00").status_code, 404
        )
        page = self.client.get(reverse("events:detail", args=[self.event.pk]))
        self.assertNotContains(page, 'class="when-edit"')

    def test_overlapping_plan_for_same_participant_is_blocked_and_offers_override(self):
        self.event.participants.set([self.kid])
        soccer = Event.objects.create(
            created_by=self.admin,
            workspace=self.workspace,
            title="Soccer practice",
            starts_at=datetime(2026, 11, 20, 9, 0, tzinfo=NEW_YORK),
            ends_at=datetime(2026, 11, 20, 10, 30, tzinfo=NEW_YORK),
            timezone_name="America/New_York",
        )
        soccer.participants.set([self.kid])

        blocked = self.client.post(
            reverse("events:change_time", args=[self.event.pk]),
            {
                "starts_date": "2026-11-20",
                "starts_time": "09:30",
                "ends_date": "2026-11-20",
                "ends_time": "10:00",
            },
            follow=True,
        )
        self.event.refresh_from_db()
        self.assertEqual(self.event.starts_at, self.starts)
        self.assertContains(blocked, "Scheduling conflict:")
        self.assertContains(blocked, "Soccer practice")
        self.assertContains(blocked, 'name="allow_overlap"')
        self.assertContains(blocked, 'class="when-edit"')
        self.assertContains(blocked, 'name="starts_time" value="09:30"')

        # Without allow_overlap on direct bypass, still blocked.
        bypass = self.change("2026-11-20T09:15", "2026-11-20T09:45")
        self.assertEqual(bypass.status_code, 302)
        self.event.refresh_from_db()
        self.assertEqual(self.event.starts_at, self.starts)

        # With allow_overlap="on", the change succeeds.
        allowed = self.client.post(
            reverse("events:change_time", args=[self.event.pk]),
            {
                "starts_date": "2026-11-20",
                "starts_time": "09:30",
                "ends_date": "2026-11-20",
                "ends_time": "10:00",
                "allow_overlap": "on",
            },
            follow=True,
        )
        self.assertContains(allowed, "Time changed.")
        self.event.refresh_from_db()
        self.assertEqual(
            self.event.starts_at, datetime(2026, 11, 20, 9, 30, tzinfo=NEW_YORK)
        )

    def test_adjacent_different_participant_and_tentative_do_not_conflict(self):
        self.event.participants.set([self.kid])
        kid_morning = Event.objects.create(
            created_by=self.admin,
            workspace=self.workspace,
            title="Morning club",
            starts_at=datetime(2026, 11, 20, 9, 0, tzinfo=NEW_YORK),
            ends_at=datetime(2026, 11, 20, 10, 30, tzinfo=NEW_YORK),
            timezone_name="America/New_York",
        )
        kid_morning.participants.set([self.kid])

        parent_only = Event.objects.create(
            created_by=self.admin,
            workspace=self.workspace,
            title="Parent call",
            starts_at=datetime(2026, 11, 20, 11, 0, tzinfo=NEW_YORK),
            ends_at=datetime(2026, 11, 20, 12, 0, tzinfo=NEW_YORK),
            timezone_name="America/New_York",
        )
        parent_only.participants.set([self.parent])

        tentative = Event.objects.create(
            created_by=self.admin,
            workspace=self.workspace,
            title="Maybe playdate",
            starts_at=datetime(2026, 11, 20, 14, 0, tzinfo=NEW_YORK),
            ends_at=datetime(2026, 11, 20, 15, 0, tzinfo=NEW_YORK),
            timezone_name="America/New_York",
            is_tentative=True,
        )
        tentative.participants.set([self.kid])

        # Adjacent to 09:00-10:30
        self.change("2026-11-20T10:30", "2026-11-20T11:30")
        self.event.refresh_from_db()
        self.assertEqual(
            self.event.starts_at, datetime(2026, 11, 20, 10, 30, tzinfo=NEW_YORK)
        )

        # Overlaps parent_only (different participant)
        self.change("2026-11-20T11:15", "2026-11-20T11:45")
        self.event.refresh_from_db()
        self.assertEqual(
            self.event.starts_at, datetime(2026, 11, 20, 11, 15, tzinfo=NEW_YORK)
        )

        # Overlaps tentative event
        self.change("2026-11-20T14:15", "2026-11-20T14:45")
        self.event.refresh_from_db()
        self.assertEqual(
            self.event.starts_at, datetime(2026, 11, 20, 14, 15, tzinfo=NEW_YORK)
        )

    def test_midnight_boundary_overlap_blocked(self):
        self.event.participants.set([self.kid])
        late_other = Event.objects.create(
            created_by=self.admin,
            workspace=self.workspace,
            title="Late night",
            starts_at=datetime(2026, 11, 21, 0, 30, tzinfo=NEW_YORK),
            ends_at=datetime(2026, 11, 21, 1, 30, tzinfo=NEW_YORK),
            timezone_name="America/New_York",
        )
        late_other.participants.set([self.kid])

        res = self.client.post(
            reverse("events:change_time", args=[self.event.pk]),
            {
                "starts_date": "2026-11-20",
                "starts_time": "23:00",
                "ends_date": "2026-11-21",
                "ends_time": "01:00",
            },
            follow=True,
        )
        self.event.refresh_from_db()
        self.assertEqual(self.event.starts_at, self.starts)
        self.assertContains(res, "Scheduling conflict:")
