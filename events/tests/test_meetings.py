"""Where an event happens: in person, online, both, at home or nowhere. Each kind
shows and stores only what it can have, however the event was added."""

import importlib
import json
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import Membership, Workspace
from calendars.models import CalendarConnection
from calendars.sync import _import_item
from events import meetings
from events.ai_suggestions import generate_event_suggestion
from events.forms import EventForm
from events.models import Event
from events.services.event_ocr import parse_event_text
from events.templatetags.paint import leave_marker
from events.travel_conflicts import find_travel_checks

User = get_user_model()
NEW_YORK = ZoneInfo("America/New_York")
Kind = Event.LocationType
Mode = Event.TransportMode
ZOOM = "https://nyu.zoom.us/j/98765?pwd=s3cret"
MEET = "https://meet.google.com/abc-defg-hij"

UNSAFE = (
    "javascript:alert(1)",
    "JaVaScRiPt:alert(1)",
    "data:text/html,<script>alert(1)</script>",
    "vbscript:msgbox(1)",
    "file:///etc/passwd",
    "ftp://zoom.us/j/1",
    "http://zoom.us/j/1",
    "//zoom.us/j/1",
    "https://zoom.us@evil.example/j/1",
    "https://user:pw@zoom.us/j/1",
    "https://localhost/admin",
    "https://127.0.0.1/",
    "https://[::1]/",
    "https://zoom.us:99999/",
    'https://zoom.us/"onclick="x',
    "https://zoom.us\\@evil.example",
    "https:zoom.us",
    "https://",
    "not a link",
    "zoom",
)


class MeetingUrlTests(SimpleTestCase):
    def test_unsafe_and_broken_links_are_refused(self):
        for url in UNSAFE:
            with self.subTest(url=url), self.assertRaises(ValidationError):
                meetings.clean_meeting_url(url)
        with self.assertRaises(ValidationError):
            meetings.clean_meeting_url("https://zoom.us/" + "a" * 1000)

    def test_good_links_are_kept_and_a_missing_scheme_is_added(self):
        for typed, stored in (
            (ZOOM, ZOOM),
            (f"  {MEET} ", MEET),
            ("meet.google.com/abc-defg-hij", MEET),
            ("HTTPS://discord.gg/abc", "https://discord.gg/abc"),
            ("https://my.school.edu:8443/room#1", "https://my.school.edu:8443/room#1"),
            ("", ""),
            (None, ""),
        ):
            with self.subTest(typed=typed):
                self.assertEqual(meetings.clean_meeting_url(typed), stored)

    def test_the_platform_comes_from_the_real_site(self):
        for url, name in (
            (ZOOM, "Zoom"),
            (MEET, "Google Meet"),
            ("https://teams.microsoft.com/l/meetup-join/x", "Microsoft Teams"),
            ("https://acme.webex.com/meet/x", "Webex"),
            ("https://discord.gg/x", "Discord"),
            ("https://zoom.us.evil.example/j/1", ""),
            ("https://notzoom.us/j/1", ""),
        ):
            with self.subTest(url=url):
                self.assertEqual(meetings.platform_for_url(url), name)
        self.assertEqual(meetings.platform_name(MEET, "Zoom"), "Google Meet")
        self.assertEqual(meetings.platform_name(MEET, "Book club"), "Book club")

    def test_real_place_keeps_places_and_drops_the_rest(self):
        for text in ("Zoom", "on Zoom", "Online", "at home", "[link: zoom.us]", ZOOM):
            with self.subTest(text=text):
                self.assertEqual(meetings.real_place(text), "")
        for text in ("Bobst Library", "Room 5 (2nd floor)", "Zoom HQ, San Jose"):
            with self.subTest(text=text):
                self.assertEqual(meetings.real_place(text), text)


class AISuggestionTests(SimpleTestCase):
    def suggest(self, description, **answer):
        """What the app makes of a description when the model gives this answer."""
        fields = {
            "title": "Plan",
            "date": "2030-11-20",
            "start_time": "23:00",
            "end_date": None,
            "end_time": None,
            "location": None,
            "location_type": None,
            "meeting_platform": None,
            "transport_mode": None,
            **answer,
        }
        reply = Mock()
        reply.json.return_value = {
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": json.dumps(fields)}],
                }
            ],
        }
        with (
            patch.dict("os.environ", {"GROQ_API_KEY": "test"}),
            patch("events.ai_suggestions.upstream.check"),
            patch("events.ai_suggestions.requests.post", return_value=reply) as post,
        ):
            result = generate_event_suggestion(
                description,
                timezone_name="America/New_York",
                reference_datetime=datetime(2030, 11, 19, 12, tzinfo=NEW_YORK),
            )
        self.sent = json.dumps(post.call_args.kwargs["json"])
        return result

    def check(self, result, kind, place=None, platform=None, url=None, mode=None):
        self.assertEqual(
            (
                result["location_type"],
                result["location"],
                result["meeting_platform"],
                result["meeting_url"],
                result["transport_mode"],
            ),
            (kind, place, platform, url, mode),
        )

    def test_the_examples_from_the_brief(self):
        self.check(
            self.suggest(
                "Study for stats with my classmates on Zoom at 11 PM",
                location="Zoom",
                location_type="virtual",
                meeting_platform="Zoom",
                transport_mode="transit",
            ),
            "virtual",
            platform="Zoom",
        )
        self.check(
            self.suggest(
                "Meet my classmates at Bobst Library tomorrow at 3 PM",
                location="Bobst Library",
                location_type="in_person",
                transport_mode="transit",
            ),
            "in_person",
            place="Bobst Library",
        )
        self.check(
            self.suggest(
                "Submit my assignment on Friday at midnight", location_type="none"
            ),
            "none",
        )
        self.check(
            self.suggest(
                "Take Emma to the dentist by car",
                location="the dentist",
                location_type="in_person",
                transport_mode="driving",
            ),
            "in_person",
            place="the dentist",
            mode="driving",
        )
        self.check(
            self.suggest(
                "Team meeting at the office with a Google Meet option",
                location="the office",
                location_type="hybrid",
                meeting_platform="Google Meet",
            ),
            "hybrid",
            place="the office",
            platform="Google Meet",
        )
        self.check(
            self.suggest(
                "Movie night at home on Friday", location="home", location_type="home"
            ),
            "home",
        )

    def test_a_link_is_read_here_and_never_sent_to_the_model(self):
        result = self.suggest(
            f"Stats group online tomorrow at 3 PM, join at {ZOOM}.",
            location="[link: nyu.zoom.us]",
            title="Stats group [link: nyu.zoom.us]",
        )
        self.check(result, "virtual", platform="Zoom", url=ZOOM)
        self.assertEqual(result["title"], "Stats group")
        self.assertNotIn("s3cret", self.sent)
        self.assertIn("[link: nyu.zoom.us]", self.sent)

    def test_a_model_cannot_invent_a_platform_or_a_trip(self):
        self.check(
            self.suggest(
                "Virtual study session tomorrow at 3 PM",
                location_type="virtual",
                meeting_platform="Zoom",
                transport_mode="driving",
            ),
            "virtual",
        )
        self.check(
            self.suggest(
                "Lunch at Olive Garden tomorrow",
                location="Olive Garden",
                location_type="in_person",
                meeting_platform="Webex",
                transport_mode="driving",
            ),
            "in_person",
            place="Olive Garden",
        )

    def test_unsafe_links_are_not_suggested(self):
        for link in ("http://evil.example/x", "https://zoom.us@evil.example/x"):
            with self.subTest(link=link):
                result = self.suggest(
                    f"Online meeting tomorrow at 3 PM {link}", location_type="virtual"
                )
                self.assertIsNone(result["meeting_url"])

    def test_an_ordinary_web_page_is_not_a_meeting(self):
        self.check(
            self.suggest(
                "Concert at Pier 17 tomorrow, tickets https://tickets.example/1",
                location="Pier 17",
                location_type="in_person",
            ),
            "in_person",
            place="Pier 17",
        )


class ScanTests(SimpleTestCase):
    def scan(self, *lines):
        return parse_event_text(
            "\n".join(lines),
            timezone_name="America/New_York",
            reference_date=date(2026, 11, 1),
        )["event"]

    def test_an_online_flyer_gives_the_platform_and_link(self):
        event = self.scan(
            "Stats Study Session",
            "November 20, 2026",
            "7:00 PM - 8:00 PM",
            f"Join on Zoom: {MEET.replace('meet.google.com', 'zoom.us')}",
        )
        self.assertEqual(event["location_type"], "virtual")
        self.assertEqual(event["meeting_platform"], "Zoom")
        self.assertTrue(event["meeting_url"].startswith("https://zoom.us/"))
        self.assertIsNone(event["location"])

    def test_a_flyer_for_a_place_stays_in_person(self):
        event = self.scan(
            "Swim Meet",
            "November 20, 2026",
            "7:00 PM - 8:00 PM",
            "Where: Flushing Meadows Aquatic Center",
            "Register online. Follow us on Discord",
        )
        self.assertEqual(event["location_type"], "in_person")
        self.assertEqual(event["location"], "Flushing Meadows Aquatic Center")
        self.assertIsNone(event["meeting_platform"])


class EventKindCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin, cls.parent, cls.kid, cls.other = (
            User.objects.create_user(name, f"{name}@example.test", "Meeting-2026!")
            for name in ("admin", "parent", "kid", "other")
        )
        cls.workspace = Workspace.objects.create(
            name="Class of 2030", primary_admin=cls.admin
        )
        cls.elsewhere = Workspace.objects.create(
            name="Elsewhere", primary_admin=cls.other
        )
        for user, role in (
            (cls.parent, Membership.Role.PARENT),
            (cls.kid, Membership.Role.KID),
        ):
            Membership.objects.create(
                workspace=cls.workspace,
                user=user,
                role=role,
                invited_by=cls.admin,
                accepted_at=timezone.now(),
            )
        cls.create_url = reverse("events:workspace_create", args=[cls.workspace.pk])

    def setUp(self):
        self.client.force_login(self.admin)

    def plan(self, people=(), **fields):
        starts = fields.pop("starts_at", datetime(2030, 11, 20, 16, tzinfo=NEW_YORK))
        event = Event.objects.create(
            workspace=self.workspace,
            created_by=self.admin,
            title=fields.pop("title", "Study group"),
            starts_at=starts,
            ends_at=starts + timedelta(hours=1),
            timezone_name="America/New_York",
            **fields,
        )
        event.participants.set(people)
        return event

    def online(self, people=(), **fields):
        return self.plan(
            people,
            **{
                "location_type": Kind.VIRTUAL,
                "meeting_platform": "Zoom",
                "meeting_url": ZOOM,
                **fields,
            },
        )

    def posted(self, event=None, **fields):
        data = {
            "action": "save",
            "title": "Study group",
            "date": "2030-11-20",
            "start_time": "16:00",
            "end_time": "17:00",
            "timezone": "America/New_York",
            "allow_overlap": "on",
            **fields,
        }
        if event is None:
            form = EventForm(user=self.admin, workspace=self.workspace)
            data["submission_token"] = form.fields["submission_token"].initial
        else:
            data["version"] = event.version
        return data

    def create(self, **fields):
        response = self.client.post(self.create_url, self.posted(**fields))
        self.assertEqual(
            response.status_code,
            302,
            response.context and response.context["form"].errors,
        )
        return Event.objects.latest("pk")

    def edit(self, event, **fields):
        return self.client.post(
            reverse("events:edit", args=[event.pk]), self.posted(event, **fields)
        )

    def detail(self, event, user=None):
        if user:
            self.client.force_login(user)
        return self.client.get(reverse("events:detail", args=[event.pk]))

    def facts(self, response):
        html = response.content.decode()
        return html.split('<ul class="event-facts">')[1].split("</ul>")[0]


class SavingTests(EventKindCase):
    def test_online_without_a_link(self):
        event = self.create(location_type="virtual", meeting_platform="Zoom")
        self.assertEqual(
            (event.location_type, event.meeting_platform, event.meeting_url),
            ("virtual", "Zoom", ""),
        )
        self.assertEqual(event.transport_mode, "")

    def test_online_with_a_link_names_the_platform(self):
        event = self.create(location_type="virtual", meeting_url=MEET)
        self.assertEqual(event.meeting_url, MEET)
        self.assertEqual(event.meeting_platform, "Google Meet")

    def test_a_custom_platform_is_kept(self):
        event = self.create(
            location_type="virtual",
            meeting_platform="Book club room",
            meeting_url="https://club.example/room",
        )
        self.assertEqual(event.meeting_platform, "Book club room")

    def test_unsafe_links_are_refused_and_nothing_is_saved(self):
        for url in UNSAFE:
            with self.subTest(url=url):
                data = self.posted(location_type="virtual", meeting_url=url)
                form = EventForm(data, user=self.admin, workspace=self.workspace)
                self.assertFalse(form.is_valid())
                self.assertIn("meeting_url", form.errors)
        data = self.posted(location_type="virtual", meeting_url=UNSAFE[0])
        response = self.client.post(self.create_url, data)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Enter a meeting link that starts with https://.")
        self.assertFalse(Event.objects.exists())

    def test_in_person_needs_no_transport_and_gets_none(self):
        event = self.create(location_type="in_person", location="Bobst Library")
        self.assertEqual(event.location, "Bobst Library")
        self.assertEqual(event.transport_mode, "")
        self.assertFalse(event.requires_transport)
        self.assertIsNone(event.dropoff_driver)

    def test_in_person_with_a_car_and_a_driver(self):
        event = self.create(
            location_type="in_person",
            location="Dentist",
            transport_mode="driving",
            requires_transport="on",
            dropoff_driver=self.parent.pk,
        )
        self.assertEqual(event.transport_mode, "driving")
        self.assertEqual(event.dropoff_driver, self.parent)

    def test_hybrid_keeps_the_place_and_the_meeting(self):
        event = self.create(
            location_type="hybrid",
            location="The office",
            meeting_url=MEET,
            transport_mode="transit",
        )
        self.assertEqual(event.place_label, "The office · Google Meet")
        self.assertEqual(event.transport_mode, "transit")

    def test_fields_the_kind_cannot_have_are_not_stored(self):
        everything = dict(
            location="Bobst Library",
            latitude="40.7",
            longitude="-73.9",
            transport_mode="transit",
            requires_transport="on",
            dropoff_driver=self.parent.pk,
            meeting_platform="Zoom",
            meeting_url=ZOOM,
        )
        for kind in ("virtual", "home", "none"):
            with self.subTest(kind=kind):
                event = self.create(location_type=kind, **everything)
                self.assertEqual((event.location, event.latitude), ("", None))
                self.assertEqual(event.transport_mode, "")
                self.assertFalse(event.requires_transport)
                self.assertIsNone(event.dropoff_driver)
                expected = ZOOM if kind == "virtual" else ""
                self.assertEqual(event.meeting_url, expected)
        self.assertEqual(
            self.create(location_type="in_person", **everything).meeting_url, ""
        )

    def test_a_mistake_in_a_hidden_box_does_not_block_saving(self):
        event = self.create(location_type="none", meeting_url="javascript:alert(1)")
        self.assertEqual(event.meeting_url, "")

    def test_a_request_from_before_this_feature_still_works(self):
        event = self.create(location="Pier 40", transport_mode="transit")
        self.assertEqual(event.location_type, "in_person")
        self.assertEqual(event.transport_mode, "transit")
        online = self.online()
        self.assertEqual(
            self.edit(online, meeting_platform="Zoom", meeting_url=ZOOM).status_code,
            302,
        )
        online.refresh_from_db()
        self.assertEqual(online.location_type, "virtual")

    def test_the_form_opens_with_no_transport_chosen(self):
        response = self.client.get(self.create_url)
        self.assertContains(response, '<option value="" selected>Not set</option>')
        self.assertContains(response, "data-meeting-section hidden")
        self.assertContains(response, "You can add or update the meeting link later.")
        html = response.content.decode()
        self.assertLess(html.index('id="ai-heading"'), html.index("data-place-pick"))


class ChangingKindTests(EventKindCase):
    def trip(self):
        return self.plan(
            location="Bobst Library",
            latitude=40.73,
            longitude=-73.99,
            transport_mode=Mode.DRIVING,
            requires_transport=True,
            dropoff_driver=self.parent,
        )

    def test_the_form_says_what_going_online_removes(self):
        event = self.trip()
        response = self.client.get(reverse("events:edit", args=[event.pk]))
        self.assertContains(
            response,
            'data-clears="the place, how you’re getting there and the ride"',
            count=3,
        )

    def test_nothing_is_removed_until_the_person_agrees(self):
        event = self.trip()
        response = self.edit(event, location_type="virtual")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Saving this change removes the place")
        self.assertContains(response, '<input type="checkbox" name="allow_clear"')
        event.refresh_from_db()
        self.assertEqual(event.location, "Bobst Library")
        self.assertEqual(event.dropoff_driver, self.parent)

        response = self.edit(event, location_type="virtual", allow_clear="on")
        self.assertEqual(response.status_code, 302)
        event.refresh_from_db()
        self.assertEqual(event.location_type, "virtual")
        self.assertEqual((event.location, event.latitude), ("", None))
        self.assertEqual(event.transport_mode, "")
        self.assertFalse(event.requires_transport)
        self.assertIsNone(event.dropoff_driver)

    def test_hybrid_keeps_everything_without_asking(self):
        event = self.trip()
        response = self.edit(
            event,
            location_type="hybrid",
            location="Bobst Library",
            transport_mode="driving",
            requires_transport="on",
            dropoff_driver=self.parent.pk,
            meeting_platform="Zoom",
        )
        self.assertEqual(response.status_code, 302)
        event.refresh_from_db()
        self.assertEqual(event.dropoff_driver, self.parent)
        self.assertEqual(event.meeting_platform, "Zoom")

    def test_leaving_online_asks_before_dropping_the_link(self):
        event = self.online()
        response = self.edit(event, location_type="in_person", location="Bobst")
        self.assertContains(response, "Saving this change removes the meeting details")
        event.refresh_from_db()
        self.assertEqual(event.meeting_url, ZOOM)

    def test_a_plain_edit_keeps_the_place_and_transport(self):
        event = self.trip()
        response = self.edit(
            event,
            title="Renamed",
            location_type="in_person",
            location="Bobst Library",
            latitude="40.73",
            longitude="-73.99",
            transport_mode="driving",
            requires_transport="on",
            dropoff_driver=self.parent.pk,
        )
        self.assertEqual(response.status_code, 302)
        event.refresh_from_db()
        self.assertEqual(
            (event.title, event.location, event.transport_mode, event.dropoff_driver),
            ("Renamed", "Bobst Library", "driving", self.parent),
        )


class MeetingLinkTests(EventKindCase):
    def post_link(self, event, url="", **fields):
        return self.client.post(
            reverse("events:detail", args=[event.pk]),
            {"action": "meeting_link", "meeting_url": url, **fields},
            follow=True,
        )

    def test_add_change_and_remove_a_link_from_the_event(self):
        event = self.online(meeting_url="")
        page = self.detail(event)
        self.assertContains(page, "Add meeting link")
        self.assertNotContains(page, "Join meeting")

        page = self.post_link(event, ZOOM)
        self.assertContains(page, "Meeting link added.")
        self.assertContains(page, "Join meeting")
        self.assertContains(page, "Change link")
        event.refresh_from_db()
        self.assertEqual((event.meeting_url, event.version), (ZOOM, 1))

        self.assertContains(self.post_link(event, MEET), "Meeting link updated.")
        event.refresh_from_db()
        self.assertEqual(event.meeting_platform, "Google Meet")

        page = self.post_link(event, MEET, remove="on")
        self.assertContains(page, "Meeting link removed.")
        self.assertNotContains(page, "Join meeting")
        event.refresh_from_db()
        self.assertEqual(event.meeting_url, "")
        self.assertEqual(event.meeting_platform, "Google Meet")

    def test_join_opens_the_link_safely_in_a_new_tab(self):
        page = self.detail(self.online())
        self.assertContains(
            page,
            f'href="{ZOOM}" target="_blank" rel="noopener noreferrer">Join meeting',
        )

    def test_a_bad_link_is_refused_in_place(self):
        event = self.online()
        page = self.post_link(event, "javascript:alert(1)")
        self.assertContains(page, "Enter a meeting link that starts with https://.")
        self.assertContains(page, '<details class="link-edit" data-meeting-link open>')
        event.refresh_from_db()
        self.assertEqual(event.meeting_url, ZOOM)

    def test_a_bad_value_in_the_database_is_never_a_link(self):
        event = self.online()
        event.meeting_url = "javascript:alert(1)"
        self.assertEqual(event.join_url, "")

    def test_kids_can_join_but_not_change_the_link(self):
        event = self.online([self.kid])
        page = self.detail(event, self.kid)
        self.assertContains(page, "Join meeting")
        self.assertNotContains(page, "Change link")
        self.assertEqual(self.post_link(event, MEET).status_code, 403)
        event.refresh_from_db()
        self.assertEqual(event.meeting_url, ZOOM)

    def test_people_outside_the_event_never_see_or_change_the_link(self):
        event = self.online([self.parent])
        for user in (self.kid, self.other):
            with self.subTest(user=user.username):
                page = self.detail(event, user)
                self.assertEqual(page.status_code, 404)
                self.assertNotContains(page, "s3cret", status_code=404)
                self.assertEqual(self.post_link(event, MEET).status_code, 404)
        self.client.logout()
        self.assertNotContains(self.post_link(event, MEET), "s3cret")
        event.refresh_from_db()
        self.assertEqual(event.meeting_url, ZOOM)

    def test_an_event_that_is_not_online_takes_no_link(self):
        event = self.plan(location="Bobst Library")
        page = self.post_link(event, ZOOM)
        self.assertContains(page, "This event no longer has an online meeting.")
        event.refresh_from_db()
        self.assertEqual(event.meeting_url, "")


class DisplayTests(EventKindCase):
    def test_online_shows_the_meeting_and_nothing_about_travel(self):
        page = self.detail(self.online([self.parent]))
        facts = self.facts(page)
        self.assertEqual(facts.count("<li>"), 3)
        self.assertIn("Zoom", facts)
        for absent in (
            "Directions",
            "Getting there",
            "Subway",
            "When to leave",
            "Save drivers",
            "Someone needs a ride",
            "No location",
        ):
            self.assertNotContains(page, absent)

    def test_hybrid_shows_both(self):
        facts = self.facts(
            self.detail(self.online(location_type=Kind.HYBRID, location="The office"))
        )
        for text in ("The office", "Directions", "Zoom", "Join meeting"):
            self.assertIn(text, facts)

    def test_at_home_and_no_place(self):
        home = self.facts(self.detail(self.plan(location_type=Kind.HOME)))
        self.assertIn("At home", home)
        none = self.facts(self.detail(self.plan(location_type=Kind.NONE)))
        self.assertEqual(none.count("<li>"), 2)
        for facts in (home, none):
            self.assertNotIn("Directions", facts)
            self.assertNotIn("Getting there", facts)

    def test_in_person_shows_transport_only_when_chosen(self):
        plain = self.facts(self.detail(self.plan(location="Bobst Library")))
        self.assertIn("Directions", plain)
        self.assertNotIn("Getting there", plain)
        by_bus = self.plan(location="Bobst Library", transport_mode=Mode.TRANSIT)
        self.assertIn("Subway / Bus", self.facts(self.detail(by_bus)))

    def test_calendars_name_the_place_but_never_carry_the_link(self):
        self.online()
        self.plan(location_type=Kind.HOME, title="Movie night")
        list_url = reverse("events:workspace_list", args=[self.workspace.pk])
        for view in ("day", "week", "month", "upcoming"):
            with self.subTest(view=view):
                page = self.client.get(list_url, {"date": "2030-11-20", "view": view})
                self.assertContains(page, "Study group")
                self.assertContains(page, "Movie night")
                self.assertNotContains(page, "s3cret")
        self.assertContains(page, "· Zoom")
        self.assertContains(page, "· At home")
        week = self.client.get(reverse("accounts:dashboard"), {"week": "2030-11-20"})
        self.assertContains(week, "Study group")

    def test_your_day_offers_the_meeting(self):
        starts = timezone.now() + timedelta(minutes=1)
        self.online([self.kid], starts_at=starts)
        for user in (self.admin, self.kid):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                page = self.client.get(reverse("accounts:dashboard"))
                pop_up = page.content.decode().split('id="my-day"')[1]
                pop_up = pop_up.split("</dialog>")[0]
                self.assertIn(f'href="{ZOOM}"', pop_up)
                self.assertNotIn("Getting there", pop_up)


class TravelTests(EventKindCase):
    def test_no_travel_check_without_a_place_and_a_way_there(self):
        start = datetime(2030, 11, 20, 12, tzinfo=NEW_YORK)
        self.plan([self.parent], location="Pier 40", starts_at=start)
        for fields in (
            {"location": "Bobst Library"},
            {"location_type": Kind.VIRTUAL},
            {"location_type": Kind.HOME},
            {"location_type": Kind.NONE},
        ):
            with self.subTest(fields=fields):
                event = self.plan([self.parent], **fields)
                self.assertEqual(find_travel_checks(event, [self.parent]), [])
                self.assertFalse(leave_marker(event))
                event.delete()

    def test_your_day_cannot_set_transport_on_an_online_event(self):
        event = self.online()
        response = self.client.post(
            reverse("events:set_transport_mode", args=[event.pk]),
            {"transport_mode": "driving"},
        )
        self.assertEqual(response.status_code, 400)
        self.client.post(
            reverse("events:detail", args=[event.pk]), {"requires_transport": "on"}
        )
        event.refresh_from_db()
        self.assertEqual((event.transport_mode, event.requires_transport), ("", False))


class StorageTests(EventKindCase):
    def test_the_model_refuses_mixed_up_kinds(self):
        for fields in (
            {"location_type": "virtual", "location": "Bobst"},
            {"location_type": "home", "transport_mode": "driving"},
            {"location_type": "none", "requires_transport": True},
            {"location_type": "in_person", "meeting_url": ZOOM},
            {"location_type": "virtual", "meeting_url": "javascript:alert(1)"},
            {"location_type": "somewhere"},
        ):
            with self.subTest(fields=fields):
                event = self.plan()
                for name, value in fields.items():
                    setattr(event, name, value)
                with self.assertRaises(ValidationError):
                    event.full_clean()
                with self.assertRaises(IntegrityError), transaction.atomic():
                    Event.objects.filter(pk=event.pk).update(**fields)

    def test_the_migration_clears_only_a_default_nobody_chose(self):
        step = importlib.import_module(
            "events.migrations.0019_unset_transport_nobody_chose"
        )
        connection = CalendarConnection.objects.create(
            user=self.admin, workspace=self.workspace, provider="google"
        )
        kept = [
            self.plan(location="Pier 40", transport_mode=Mode.TRANSIT),
            self.plan(
                transport_mode=Mode.DRIVING,
                requires_transport=True,
                dropoff_driver=self.parent,
            ),
        ]
        cleared = [
            self.plan(transport_mode=Mode.TRANSIT),
            self.plan(
                location="Pier 40",
                transport_mode=Mode.TRANSIT,
                source=Event.Source.GOOGLE,
                calendar_connection=connection,
                external_id="g1",
            ),
        ]
        step.unset_unasked_transport(apps, None)
        for event in (*kept, *cleared):
            before = event.transport_mode
            event.refresh_from_db()
            self.assertEqual(event.transport_mode, before if event in kept else "")
            self.assertEqual(event.location_type, "in_person")
        self.assertEqual(kept[1].dropoff_driver, self.parent)
        self.assertEqual(cleared[1].location, "Pier 40")


class GoogleImportTests(EventKindCase):
    def setUp(self):
        super().setUp()
        self.connection = CalendarConnection.objects.create(
            user=self.admin, workspace=self.workspace, provider="google"
        )
        self.existing = {}

    def bring_in(self, location, event=None):
        item = {
            "id": "g1",
            "summary": "Standup",
            "location": location,
            "start": {"dateTime": "2030-11-20T10:00:00-05:00"},
            "end": {"dateTime": "2030-11-20T10:30:00-05:00"},
        }
        outcome = _import_item(self.connection, item, NEW_YORK, self.existing, event)
        return outcome, Event.objects.get(external_id="g1")

    def test_a_meeting_link_in_googles_location_becomes_the_meeting(self):
        _, event = self.bring_in(ZOOM)
        self.assertEqual(
            (event.location_type, event.location, event.meeting_url),
            ("virtual", "", ZOOM),
        )
        self.assertEqual(self.bring_in(ZOOM, event)[0], "same")
        page = self.detail(event)
        self.assertContains(page, "Join meeting")
        # Google owns this event, so its link is changed there.
        self.assertNotContains(page, "Change link")
        response = self.client.post(
            reverse("events:detail", args=[event.pk]),
            {"action": "meeting_link", "meeting_url": MEET},
        )
        self.assertEqual(response.status_code, 403)

    def test_a_place_stays_a_place_with_no_transport(self):
        _, event = self.bring_in("12 Main St")
        self.assertEqual(
            (event.location_type, event.location, event.transport_mode),
            ("in_person", "12 Main St", ""),
        )

    def test_a_ride_arranged_here_survives_googles_change(self):
        _, event = self.bring_in("12 Main St")
        event.requires_transport = True
        event.dropoff_driver = self.parent
        event.save()
        _, event = self.bring_in(ZOOM, event)
        self.assertEqual(event.location_type, "hybrid")
        self.assertEqual(event.dropoff_driver, self.parent)


class ScriptTests(SimpleTestCase):
    def test_the_scan_fills_every_field_it_can_find(self):
        script = Path(__file__).parent.parent / "static/events/event_ocr.js"
        source = script.read_text()
        for name in ("location_type", "meeting_platform", "meeting_url"):
            self.assertIn(name, source)
