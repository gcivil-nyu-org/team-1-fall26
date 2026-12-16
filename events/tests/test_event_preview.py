"""The event page (and the sheet after adding an event) as a short preview: the facts an
event has, nothing it doesn't, and everything else folded away."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import Membership, Workspace
from calendars.models import CalendarConnection
from events.models import Event

User = get_user_model()
NEW_YORK = ZoneInfo("America/New_York")
Mode = Event.TransportMode


class EventPreviewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin, cls.adult, cls.kid = (
            User.objects.create_user(name, f"{name}@example.test", "Preview-2026!")
            for name in ("admin", "adult", "kid")
        )
        cls.workspace = Workspace.objects.create(
            name="Class of 2030", primary_admin=cls.admin
        )
        for user, role in (
            (cls.adult, Membership.Role.PARENT),
            (cls.kid, Membership.Role.KID),
        ):
            Membership.objects.create(
                workspace=cls.workspace,
                user=user,
                role=role,
                invited_by=cls.admin,
                accepted_at=timezone.now(),
            )

    def setUp(self):
        self.client.force_login(self.admin)

    def plan(self, people=(), day=20, hour=16, hours=1, **fields):
        starts = datetime(2030, 11, day, hour, tzinfo=NEW_YORK)
        event = Event.objects.create(
            workspace=self.workspace,
            created_by=self.admin,
            title=fields.pop("title", "Study group"),
            starts_at=starts,
            ends_at=starts + timedelta(hours=hours),
            **fields,
        )
        event.participants.set(people)
        return event

    def page(self, event, user=None):
        if user:
            self.client.force_login(user)
        response = self.client.get(reverse("events:detail", args=[event.pk]))
        self.assertEqual(response.status_code, 200)
        return response

    def facts(self, response):
        html = response.content.decode()
        return html.split('<ul class="event-facts">')[1].split("</ul>")[0]

    def test_a_basic_event_shows_only_when_and_who(self):
        response = self.page(self.plan())
        facts = self.facts(response)
        self.assertEqual(facts.count("<li>"), 2)
        self.assertIn("Wednesday 20 November", facts)
        self.assertIn("All members", facts)
        for absent in (
            "Same day",
            "Directions",
            "When to leave",
            "driver-summary",
            "Subway / Bus",
            "Whole family",
            "No location",
        ):
            self.assertNotContains(response, absent)

    def test_when_to_leave_is_open_for_every_upcoming_subway_trip(self):
        event = self.plan(
            location="City pool",
            latitude=40.73,
            longitude=-73.99,
            transport_mode=Mode.TRANSIT,
        )
        html = self.page(event).content.decode()
        before_summary = html.split("<summary>When to leave</summary>")[0]
        self.assertTrue(
            before_summary.rstrip().endswith('<details class="event-more" open>')
        )

    def test_a_detailed_event_shows_each_fact_once(self):
        event = self.plan(
            [self.admin, self.adult, self.kid],
            location="Lincoln High School",
            transport_mode=Mode.DRIVING,
            requires_transport=True,
            dropoff_driver=self.adult,
            is_tentative=True,
        )
        facts = self.facts(self.page(event))
        for text in ("Lincoln High School", "Car", "Drop-off", "Not confirmed yet"):
            self.assertEqual(facts.count(text), 1, text)
        self.assertEqual(facts.count('class="pill" translate="no"'), 3)
        self.assertEqual(facts.count("<summary>Directions"), 1)
        self.assertIn("Google Maps", facts)
        self.assertIn("Apple Maps", facts)

    def test_drivers_show_only_where_someone_drives(self):
        for mode in Mode:
            with self.subTest(mode=mode):
                event = self.plan(
                    location="City pool",
                    transport_mode=mode,
                    requires_transport=True,
                    pickup_driver=self.adult,
                )
                response = self.page(event)
                facts = self.facts(response)
                self.assertIn(mode.label, facts)
                self.assertEqual("Pickup" in facts, mode == Mode.DRIVING)
                # The assignment is never lost: it stays under Additional details.
                self.assertContains(response, "Save drivers")
                self.assertContains(response, "driver-summary")

    def test_a_car_trip_without_a_ride_names_no_driver(self):
        event = self.plan(location="City pool", transport_mode=Mode.DRIVING)
        response = self.page(event)
        self.assertNotContains(response, "driver-summary")
        self.assertNotContains(response, "No driver assigned yet")
        self.assertContains(response, "Save drivers")

    def test_ride_controls_stay_away_from_trips_without_a_driver(self):
        event = self.plan(location="Prospect Park", transport_mode=Mode.WALKING)
        self.assertNotContains(self.page(event), "Save drivers")

    def test_nobody_is_made_a_driver_without_choosing(self):
        url = reverse("events:workspace_create", args=[self.workspace.pk])
        form = self.client.get(url).context["form"]
        for field in ("requires_transport", "dropoff_driver", "pickup_driver"):
            self.assertFalse(form[field].value(), field)
        response = self.client.post(
            url,
            {
                "action": "save",
                "submission_token": form["submission_token"].value(),
                "title": "Science fair",
                "date": "2030-11-20",
                "start_time": "16:00",
                "end_time": "17:00",
                "timezone": "America/New_York",
                "location": "Lincoln High School",
                "transport_mode": Mode.DRIVING,
                "requires_transport": "on",
            },
            follow=True,
        )
        event = Event.objects.get()
        self.assertIsNone(event.dropoff_driver)
        self.assertIsNone(event.pickup_driver)
        self.assertContains(response, "No driver assigned yet")
        # The confirmation is a toast, not a banner.
        self.assertContains(
            response,
            '<p class="toast" role="status">Your event has been saved.</p>',
            html=True,
        )
        self.assertNotContains(response, "flash-success")

    def test_errors_stay_on_the_page(self):
        event = self.plan()
        response = self.client.post(
            reverse("events:change_time", args=[event.pk]), {}, follow=True
        )
        self.assertContains(response, 'class="flash flash-error"')
        self.assertNotContains(response, 'class="toast"')

    def test_whole_days_read_as_all_day(self):
        one = self.facts(self.page(self.plan(hour=0, hours=24)))
        self.assertIn("Wednesday 20 November", one)
        self.assertIn("All day", one)
        self.assertNotIn("<time", one)
        two = self.facts(self.page(self.plan(day=22, hour=0, hours=48)))
        self.assertIn("Fri 22 Nov to Sat 23 Nov", two)

    def test_a_plan_over_two_days_shows_both_ends(self):
        facts = self.facts(self.page(self.plan(hour=22, hours=4)))
        self.assertIn("Wed 20 Nov", facts)
        self.assertIn("to Thu 21 Nov", facts)
        self.assertNotIn("All day", facts)

    def test_other_plans_that_day_are_folded_away(self):
        event = self.plan()
        self.plan(title="Choir", hour=18)
        response = self.page(event)
        self.assertContains(response, "Same day")
        self.assertContains(response, "Choir")

    def test_actions_follow_what_the_person_may_do(self):
        event = self.plan()
        delete = reverse("events:delete", args=[event.pk])
        edit = reverse("events:edit", args=[event.pk])
        response = self.page(event)
        for text in (delete, edit, "data-sheet-done", "Add another event that day"):
            self.assertContains(response, text)
        self.assertContains(self.client.get(delete), "Delete event?")

        response = self.page(event, self.kid)
        self.assertContains(response, "data-sheet-done")
        self.assertContains(response, "See the whole day")
        for text in (delete, edit, "Add another event that day", "Save drivers"):
            self.assertNotContains(response, text)

    def test_an_imported_event_claims_no_way_of_getting_there(self):
        connection = CalendarConnection.objects.create(
            user=self.admin,
            workspace=self.workspace,
            provider=CalendarConnection.Provider.GOOGLE,
        )
        event = self.plan(
            [self.admin],
            location="5 Main St",
            source=Event.Source.GOOGLE,
            calendar_connection=connection,
            external_id="g-1",
        )
        response = self.page(event)
        self.assertContains(response, "From Google Calendar")
        self.assertNotContains(response, "Subway / Bus")
        # It can't be edited here, so this is the only place to arrange a ride.
        self.assertContains(response, "Save drivers")
        Event.objects.filter(pk=event.pk).update(
            requires_transport=True, pickup_driver=self.adult
        )
        self.assertIn("Pickup", self.facts(self.page(event)))
