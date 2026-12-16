"""Kids add plans from their calendar, with the same form and rules as parents, and get
nothing else that belongs to parents."""

from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import Membership, Workspace
from checklists.models import Checklist
from events.models import Event
from events.travel_conflicts import TravelCheck

NEW_YORK = ZoneInfo("America/New_York")
TOO_EARLY = "End time must be later than start time."


class FamilyBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.admin, cls.parent, cls.kid, cls.sibling, cls.outsider = (
            User.objects.create_user(username=name)
            for name in ("ana", "mateo", "lucia", "tomas", "stranger")
        )
        cls.workspace = Workspace.objects.create(name="Reyes", primary_admin=cls.admin)
        for user, role in (
            (cls.parent, Membership.Role.PARENT),
            (cls.kid, Membership.Role.KID),
            (cls.sibling, Membership.Role.KID),
        ):
            Membership.objects.create(
                workspace=cls.workspace,
                user=user,
                role=role,
                invited_by=cls.admin,
                accepted_at=timezone.now(),
            )
        cls.create_url = reverse("events:workspace_create", args=[cls.workspace.pk])
        cls.list_url = reverse("events:workspace_list", args=[cls.workspace.pk])
        cls.dashboard = reverse("accounts:dashboard")
        cls.day = timezone.localdate(timezone=NEW_YORK) + timedelta(days=1)

    def setUp(self):
        cache.clear()

    def payload(self, **changes):
        token = self.client.get(self.create_url).context["form"]["submission_token"]
        return {
            "title": "Chess club",
            "date": self.day.isoformat(),
            "start_time": "15:00",
            "end_time": "16:00",
            "timezone": "America/New_York",
            "submission_token": token.value(),
            "action": "save",
            **changes,
        }

    def save(self, user, **changes):
        self.client.force_login(user)
        return self.client.post(self.create_url, self.payload(**changes))

    def at(self, hour, minute=0):
        return datetime(
            self.day.year, self.day.month, self.day.day, hour, minute, tzinfo=NEW_YORK
        )

    def plan(self, title, *people, start=15, end=16, **fields):
        event = Event.objects.create(
            workspace=self.workspace,
            created_by=self.admin,
            title=title,
            starts_at=self.at(start),
            ends_at=self.at(end),
            timezone_name="America/New_York",
            **fields,
        )
        event.participants.set(people)
        return event


class KidAddsEventTests(FamilyBase):
    def test_calendar_offers_add_event_and_the_form_opens(self):
        self.client.force_login(self.kid)
        page = self.client.get(self.dashboard)
        self.assertTemplateUsed(page, "accounts/kid_dashboard.html")
        self.assertContains(page, f'class="btn add-btn" href="{self.create_url}"')
        form = self.client.get(self.create_url)
        self.assertContains(form, 'name="action" value="save"')
        self.assertContains(form, "What are we planning?")

    def test_saved_event_shows_on_every_calendar_it_belongs_to(self):
        response = self.save(self.kid)
        event = Event.objects.get()
        self.assertRedirects(
            response,
            reverse("events:detail", args=[event.pk]) + "?timezone=America%2FNew_York",
        )
        self.assertEqual(event.created_by, self.kid)
        self.assertEqual(event.workspace, self.workspace)
        self.assertEqual(event.source, Event.Source.SYNCMILY)
        for user in (self.kid, self.sibling, self.parent, self.admin):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                week = self.client.get(self.dashboard, {"week": self.day.isoformat()})
                self.assertContains(week, "Chess club")
                day = self.client.get(
                    self.list_url, {"view": "day", "date": self.day.isoformat()}
                )
                self.assertContains(day, "Chess club")

    def test_event_for_the_kid_alone_stays_off_a_siblings_calendar(self):
        self.save(self.kid, participants=[self.kid.pk])
        for user, sees in ((self.parent, True), (self.sibling, False)):
            self.client.force_login(user)
            page = self.client.get(
                self.list_url, {"view": "day", "date": self.day.isoformat()}
            )
            self.assertEqual("Chess club" in page.content.decode(), sees, user.username)

    def test_kid_must_be_part_of_a_plan_for_chosen_people(self):
        response = self.save(self.kid, participants=[self.parent.pk])
        self.assertContains(response, "Include yourself, or pick nobody")
        self.assertFalse(Event.objects.exists())
        response = self.save(self.kid, participants=[self.kid.pk, self.parent.pk])
        self.assertEqual(response.status_code, 302)

    def test_kid_still_cannot_do_what_parents_do(self):
        self.save(self.kid)
        own = Event.objects.get()
        for name in ("edit", "delete", "change_time", "detail"):
            with self.subTest(name=name):
                url = reverse(f"events:{name}", args=[own.pk])
                self.assertEqual(
                    self.client.post(url, {"action": "delete"}).status_code, 403
                )
        self.assertEqual(
            self.client.post(
                reverse("events:set_transport_mode", args=[own.pk]),
                {"transport_mode": "driving"},
            ).status_code,
            404,
        )
        for name in ("workspace_detail", "manage_members", "family_home"):
            with self.subTest(name=name):
                url = reverse(f"accounts:{name}", args=[self.workspace.pk])
                self.assertIn(self.client.get(url).status_code, (403, 404))
        self.assertTrue(Event.objects.filter(pk=own.pk).exists())

    @patch("events.views.scan_event_image")
    @patch("events.views.generate_event_suggestion")
    @patch("events.views.ocr_available", return_value=True)
    def test_ai_and_scan_stay_with_parents(self, _ocr, suggest, scan):
        self.client.force_login(self.kid)
        page = self.client.get(self.create_url)
        self.assertNotContains(page, "Create an event with AI")
        self.assertNotContains(page, "data-ocr-panel")
        response = self.client.post(
            self.create_url,
            {"action": "generate_suggestion", "description": "soccer friday at 5"},
        )
        self.assertEqual(response.status_code, 403)
        self.client.post(reverse("events:scan_ocr", args=[self.workspace.pk]))
        suggest.assert_not_called()
        scan.assert_not_called()
        self.client.force_login(self.parent)
        page = self.client.get(self.create_url)
        self.assertContains(page, "Create an event with AI")
        self.assertContains(page, "data-ocr-panel")

    def test_kid_asks_for_a_ride_but_cannot_pick_the_driver(self):
        self.client.force_login(self.kid)
        page = self.client.get(self.create_url)
        self.assertContains(page, "A parent chooses who drives.")
        self.assertNotContains(page, 'name="dropoff_driver"')
        self.save(
            self.kid,
            location="Pier 40",
            transport_mode="driving",
            requires_transport="on",
            dropoff_driver=self.parent.pk,
        )
        event = Event.objects.get()
        self.assertTrue(event.requires_transport)
        self.assertIsNone(event.dropoff_driver)

    def test_clash_with_a_hidden_plan_is_reported_without_details(self):
        self.plan("Anniversary dinner", self.admin, self.parent)
        response = self.save(self.kid)
        self.assertContains(response, "someone going already has another plan")
        for secret in ("Anniversary dinner", "ana already", "mateo already"):
            self.assertNotContains(response, secret)
        self.assertEqual(Event.objects.count(), 1)
        # A plan the kid can see is still named.
        self.plan("Swim lesson", self.kid)
        self.assertContains(self.save(self.kid), "Swim lesson")
        self.assertEqual(
            self.save(self.kid, allow_overlap="on").status_code,
            302,
        )

    def test_travel_checks_never_name_a_hidden_plan(self):
        hidden = self.plan("Doctor visit", self.parent, start=9, end=10)
        seen = self.plan("Swim lesson", self.kid, start=11, end=12)

        def checks(event, participants):
            return [
                TravelCheck(other, event, self.parent, 30, "driving", 60, status)
                for other, status in ((hidden, "insufficient"), (seen, "sufficient"))
            ]

        with patch("events.views.find_travel_checks", side_effect=checks):
            response = self.save(self.kid, action="preview")
            self.assertContains(response, "Swim lesson")
            self.assertNotContains(response, "Doctor visit")
            self.assertContains(
                self.save(self.parent, action="preview", allow_overlap="on"),
                "Doctor visit",
            )

    def test_sending_the_form_again_cannot_undo_a_parents_change(self):
        self.client.force_login(self.kid)
        data = self.payload()
        self.client.post(self.create_url, data)
        event = Event.objects.get()
        Event.objects.filter(pk=event.pk).update(title="Chess club, room 4")
        again = self.client.post(
            self.create_url, {**data, "title": "Party"}, follow=True
        )
        self.assertContains(again, "already saved")
        event.refresh_from_db()
        self.assertEqual(event.title, "Chess club, room 4")
        self.assertEqual(Event.objects.count(), 1)

    def test_other_families_stay_closed(self):
        other = Workspace.objects.create(name="Other", primary_admin=self.outsider)
        url = reverse("events:workspace_create", args=[other.pk])
        self.client.force_login(self.kid)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(url, {"action": "save"}).status_code, 404)
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(self.create_url).status_code, 404)

    def test_parents_still_pick_drivers_and_people(self):
        response = self.save(
            self.parent,
            location="Pier 40",
            transport_mode="driving",
            requires_transport="on",
            dropoff_driver=self.admin.pk,
            participants=[self.kid.pk],
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Event.objects.get().dropoff_driver, self.admin)


class KidCalendarPageTests(FamilyBase):
    def test_checklists_are_in_the_tab_and_not_on_the_calendar(self):
        self.plan("Swim lesson", self.kid)
        self.client.force_login(self.kid)
        html = self.client.get(
            self.dashboard, {"week": self.day.isoformat()}
        ).content.decode()
        start = html.index('<nav class="nav" aria-label="Main">')
        nav = html[start : html.index("</nav>", start)]
        main = html[html.index('id="main-content"') :]
        url = reverse("checklists:list", args=[self.workspace.pk])
        self.assertIn(f'href="{url}"', nav)
        self.assertNotIn("hecklist", main)
        self.assertIn("Swim lesson", main)
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_parent_calendar_keeps_its_checklist_links(self):
        self.client.force_login(self.parent)
        self.assertContains(
            self.client.get(self.dashboard), "Open the family checklists"
        )


class EndTimeTests(FamilyBase):
    """An end that isn't after the start is refused, never moved to the next day."""

    GOOD = (("15:00", "16:00"), ("10:00", "10:30"))
    BAD = (("18:00", "16:00"), ("18:00", "18:00"), ("22:00", "00:00"))

    def test_creating(self):
        for user in (self.parent, self.kid):
            for start, end in self.BAD:
                with self.subTest(user=user.username, start=start, end=end):
                    response = self.save(user, start_time=start, end_time=end)
                    self.assertEqual(response.status_code, 200)
                    self.assertIn(
                        TOO_EARLY, response.context["form"].errors["end_time"][0]
                    )
                    self.assertFalse(Event.objects.exists())
            for start, end in self.GOOD:
                with self.subTest(user=user.username, start=start, end=end):
                    response = self.save(user, start_time=start, end_time=end)
                    self.assertEqual(response.status_code, 302)
                    Event.objects.all().delete()

    def test_an_explicit_end_date_allows_overnight_and_longer(self):
        for user in (self.parent, self.kid):
            for days, hours in ((1, 4), (3, 52)):
                with self.subTest(user=user.username, days=days):
                    end_day = self.day + timedelta(days=days)
                    response = self.save(
                        user,
                        start_time="22:00",
                        end_time="02:00",
                        end_date=end_day.isoformat(),
                    )
                    self.assertEqual(response.status_code, 302)
                    event = Event.objects.get()
                    end = event.ends_at.astimezone(NEW_YORK)
                    self.assertEqual((end.date(), end.hour), (end_day, 2))
                    event.delete()

    def test_the_start_day_as_end_date_is_still_the_same_day(self):
        response = self.save(
            self.parent,
            start_time="18:00",
            end_time="16:00",
            end_date=self.day.isoformat(),
        )
        self.assertContains(response, TOO_EARLY)
        self.assertFalse(Event.objects.exists())

    def test_editing(self):
        event = self.plan("Dinner", self.kid, start=18, end=19)
        url = reverse("events:edit", args=[event.pk])
        self.client.force_login(self.parent)
        data = {
            "title": "Dinner",
            "date": self.day.isoformat(),
            "timezone": "America/New_York",
            "participants": [self.kid.pk],
            "action": "save",
        }
        for start, end in self.BAD:
            with self.subTest(start=start, end=end):
                self.client.get(url)
                response = self.client.post(
                    url, {**data, "start_time": start, "end_time": end}
                )
                self.assertContains(response, TOO_EARLY)
                event.refresh_from_db()
                self.assertEqual(event.starts_at, self.at(18))
                self.assertEqual(event.ends_at, self.at(19))
        self.client.get(url)
        good = {**data, "start_time": "18:00", "end_time": "20:00"}
        self.assertEqual(self.client.post(url, good).status_code, 302)
        event.refresh_from_db()
        self.assertEqual(event.ends_at, self.at(20))

    def test_the_page_carries_the_message_for_its_script(self):
        self.client.force_login(self.kid)
        response = self.client.get(self.create_url)
        self.assertContains(response, "data-end-time-error")
        self.assertContains(response, TOO_EARLY)


class KidChecklistAccessTests(FamilyBase):
    def test_hidden_and_foreign_lists_stay_out_of_reach(self):
        secret = Checklist.objects.create(
            title="Surprise",
            workspace=self.workspace,
            created_by=self.admin,
            event=self.plan("Parents only", self.admin, self.parent),
        )
        other = Workspace.objects.create(name="Other", primary_admin=self.outsider)
        foreign = Checklist.objects.create(
            title="Theirs", workspace=other, created_by=self.outsider
        )
        self.client.force_login(self.kid)
        for checklist in (secret, foreign):
            item = checklist.items.create(description="Keep")
            with self.subTest(checklist=checklist.title):
                for name, pk in (
                    ("item_add", checklist.pk),
                    ("item_edit", item.pk),
                    ("item_delete", item.pk),
                    ("item_toggle", item.pk),
                ):
                    response = self.client.post(
                        reverse(f"checklists:{name}", args=[pk]), {"description": "x"}
                    )
                    self.assertEqual(response.status_code, 404, name)
                self.assertEqual(
                    list(checklist.items.values_list("description", "is_completed")),
                    [("Keep", False)],
                )
