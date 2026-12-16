from copy import copy
from datetime import datetime, time, timedelta, timezone as dt_timezone
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo, available_timezones

from django import forms
from django.contrib.auth import get_user_model
from django.core import signing
from django.utils import timezone

from syncmily.localtime import localtime_or_utc
from syncmily.safety import (
    SafeCharField,
    SafeFormMixin,
    safe_hex_color,
    validate_event_window,
)
from syncmily import limits
from syncmily.limits import EVENT_FIRST_DAY, EVENT_LAST_DAY

from accounts.models import Workspace

from . import meetings, places
from .access import event_drivers, event_participants, family_workspaces
from .conflicts import scheduling_conflict_message
from .models import Event, TripStart

MIN_EVENT_DATE = EVENT_FIRST_DAY
MAX_EVENT_DATE = EVENT_LAST_DAY

# The time-zone menu lists these, plus the current and chosen zones. The full list of
# about 600 zones was half of every page's HTML (the header date menu repeats it on
# every page); "Show all time zones" fetches it on demand. Any valid zone validates.
COMMON_TIMEZONES = frozenset(
    {
        "UTC",
        "America/New_York",
        "America/Chicago",
        "America/Denver",
        "America/Phoenix",
        "America/Los_Angeles",
        "America/Anchorage",
        "Pacific/Honolulu",
        "America/Toronto",
        "America/Vancouver",
        "America/Mexico_City",
        "America/Bogota",
        "America/Sao_Paulo",
        "America/Argentina/Buenos_Aires",
        "Europe/London",
        "Europe/Dublin",
        "Europe/Lisbon",
        "Europe/Paris",
        "Europe/Berlin",
        "Europe/Madrid",
        "Europe/Rome",
        "Europe/Amsterdam",
        "Europe/Athens",
        "Europe/Istanbul",
        "Africa/Lagos",
        "Africa/Cairo",
        "Africa/Johannesburg",
        "Asia/Dubai",
        "Asia/Kolkata",
        "Asia/Singapore",
        "Asia/Shanghai",
        "Asia/Hong_Kong",
        "Asia/Seoul",
        "Asia/Tokyo",
        "Australia/Sydney",
        "Pacific/Auckland",
    }
)


class TimezoneSelect(forms.Select):
    template_name = "events/widgets/timezone_select.html"

    def optgroups(self, name, value, attrs=None):
        keep = COMMON_TIMEZONES | {v for v in value if v}
        keep |= {timezone.get_current_timezone_name()}
        everything = self.choices
        self.choices = [c for c in everything if not c[0] or c[0] in keep]
        try:
            return super().optgroups(name, value, attrs)
        finally:
            self.choices = everything


def _clock_text(value):
    suffix = "AM" if value.hour < 12 else "PM"
    return f"{value.hour % 12 or 12}:{value.minute:02d} {suffix}"


def _exists(naive, zone):
    """True unless the wall-clock time falls in a spring-forward gap."""
    round_trip = naive.replace(tzinfo=zone).astimezone(dt_timezone.utc).astimezone(zone)
    return round_trip.replace(tzinfo=None) == naive


END_TIME_ERROR = "End time must be later than start time."
# The form has a box for a plan that runs past midnight; it is never guessed.
END_TIME_HELP = (
    f"{END_TIME_ERROR} If it ends on another day, tick “Ends on another day” "
    "and choose the date."
)


def _ends_too_early(day, start_time, end_day, end_time):
    """True when a plan that starts and ends on one day has no time in it."""
    return (
        end_day == day
        and start_time is not None
        and end_time is not None
        and end_time <= start_time
    )


def _wall_clock_to_aware(day, wall_time, zone):
    """
    Read a wall-clock time in a zone. An ambiguous time (clocks fall back) means
    its first occurrence; a time that does not exist (clocks spring forward) is an
    error that names the clock change.
    """
    naive = datetime.combine(day, wall_time)
    aware = naive.replace(tzinfo=zone)  # fold=0: the first occurrence
    if _exists(naive, zone):
        return aware
    later = naive
    for _ in range(24 * 60):
        later += timedelta(minutes=1)
        if _exists(later, zone):
            break
    raise forms.ValidationError(
        f"{_clock_text(naive)} doesn't exist on {day:%b} {day.day}, {day.year} "
        f"because clocks spring forward; pick {_clock_text(later)} or later."
    )


class EventTimezoneForm(forms.Form):
    timezone = forms.ChoiceField(required=False, widget=TimezoneSelect)

    def __init__(self, *args, zone_default=None, **kwargs):
        super().__init__(*args, **kwargs)
        # A page about one plan opens in that plan's zone when the query names none.
        if self.is_bound and zone_default and not self.data.get("timezone"):
            self.data = self.data.copy()
            self.data["timezone"] = zone_default
        self.fields["timezone"].choices = [
            ("", f"Current timezone ({timezone.get_current_timezone_name()})"),
            *((name, name) for name in sorted(available_timezones())),
        ]
        self.fields["timezone"].initial = timezone.get_current_timezone_name()

    def clean_timezone(self):
        return self.cleaned_data["timezone"] or timezone.get_current_timezone_name()


class EventWorkspaceForm(EventTimezoneForm):
    workspace = forms.ModelChoiceField(queryset=Workspace.objects.none())

    date = forms.DateField(required=False, widget=forms.HiddenInput)

    # The day view's right-click "Add event at …" passes the slot's start time along.
    time = forms.TimeField(required=False, widget=forms.HiddenInput)

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)

        self.fields["workspace"].queryset = family_workspaces(user).order_by(
            "name", "pk"
        )

    @classmethod
    def from_query(cls, query, *, user):
        """The "which family?" form for a query string. It is bound only once the
        query names a family; the date, time and zone prefill it either way."""
        return cls(
            query if "workspace" in query else None,
            user=user,
            initial={
                "date": query.get("date"),
                "time": query.get("time"),
                "timezone": (
                    query.get("timezone") or timezone.get_current_timezone_name()
                ),
            },
        )


class EventScheduleForm(EventTimezoneForm):
    date = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
    )

    view = forms.ChoiceField(
        choices=[
            ("day", "Day"),
            ("week", "Week"),
            ("month", "Month"),
            ("upcoming", "Upcoming"),
        ],
        required=False,
    )

    def clean(self):
        cleaned_data = super().clean()

        if self.errors:
            return cleaned_data

        selected_timezone = ZoneInfo(cleaned_data["timezone"])

        selected_date = cleaned_data.get("date") or timezone.localdate(
            timezone=selected_timezone
        )

        view = cleaned_data.get("view") or "day"

        if view == "upcoming":
            # From the day you were looking at, or from now when that day is today.
            starts_at = timezone.now()
            today = timezone.localdate(timezone=selected_timezone)
            if cleaned_data.get("date") and selected_date != today:
                with timezone.override(selected_timezone):
                    starts_at = forms.DateTimeField().clean(
                        datetime.combine(selected_date, time.min)
                    )
            cleaned_data.update(
                date=selected_date,
                view=view,
                starts_at=starts_at,
                list_from=selected_date if selected_date != today else None,
            )
            return cleaned_data

        start_date = selected_date
        days = 1

        if view == "week":
            start_date -= timedelta(days=start_date.weekday())
            days = 7

        try:
            if view == "month":
                start_date = start_date.replace(day=1)
                end_date = (start_date + timedelta(days=32)).replace(day=1)
                previous_date = (start_date - timedelta(days=1)).replace(day=1)
                # The grid shows whole Monday-to-Sunday weeks, so fetch the days around
                # the month too.
                fetch_start = start_date - timedelta(days=start_date.weekday())
                last_day = end_date - timedelta(days=1)
                fetch_end = last_day + timedelta(days=7 - last_day.weekday())
            else:
                end_date = start_date + timedelta(days=days)
                previous_date = start_date - timedelta(days=days)
                fetch_start, fetch_end = start_date, end_date
            next_date = end_date

            datetime_field = forms.DateTimeField()

            with timezone.override(selected_timezone):
                starts_at = datetime_field.clean(
                    datetime.combine(fetch_start, time.min)
                )
                ends_at = datetime_field.clean(datetime.combine(fetch_end, time.min))

        except (OverflowError, forms.ValidationError):
            self.add_error(
                "date",
                "Choose another date to display this schedule.",
            )
            return cleaned_data

        cleaned_data.update(
            date=selected_date,
            view=view,
            starts_at=starts_at,
            ends_at=ends_at,
            start_date=start_date,
            last_date=end_date - timedelta(days=1),
            previous_date=previous_date,
            next_date=next_date,
        )

        return cleaned_data


class EventForm(SafeFormMixin, EventTimezoneForm):
    class Meta:
        text_policies = {
            "title": "TITLE",
            "location": "PLACE",
            "meeting_platform": "LABEL",
            "meeting_url": "MEETING_URL",
        }

    field_order = [
        "submission_token",
        "version",
        "title",
        "date",
        "start_time",
        "end_date",
        "end_time",
        "timezone",
        "location_type",
        "location",
        "latitude",
        "longitude",
        "meeting_platform",
        "meeting_url",
        "transport_mode",
        "requires_transport",
        "dropoff_driver",
        "pickup_driver",
        "is_tentative",
        "participants",
    ]

    submission_token = forms.CharField(
        required=False,
        widget=forms.HiddenInput,
    )

    # The version this edit page showed (see syncmily.locking). Only edits carry it.
    version = forms.IntegerField(
        required=False,
        min_value=0,
        max_value=2**31 - 1,
        widget=forms.HiddenInput,
    )

    title = forms.CharField(
        label="What are we planning?",
        max_length=200,
        widget=forms.TextInput(
            attrs={
                "placeholder": "Add an event title",
                "autocomplete": "off",
                "data-autofocus": "",
            }
        ),
    )

    date = forms.DateField(
        label="When?",
        widget=forms.DateInput(attrs={"type": "date"}),
    )

    start_time = forms.TimeField(
        widget=forms.TimeInput(attrs={"type": "time"}),
    )

    end_date = forms.DateField(
        label="End date (optional)",
        required=False,
        help_text="Leave blank if the event ends on the start date.",
        widget=forms.DateInput(attrs={"type": "date"}),
    )

    end_time = forms.TimeField(
        widget=forms.TimeInput(attrs={"type": "time"}),
    )

    # Not required: a request without it keeps the event's own kind, or "in person".
    location_type = forms.ChoiceField(
        label="Where is it?",
        choices=Event.LocationType.choices,
        initial=Event.LocationType.IN_PERSON,
        required=False,
        widget=forms.RadioSelect,
    )

    # Location field used by Photon autocomplete.
    # Users can still enter a location manually.
    location = forms.CharField(
        label="Where (optional)",
        max_length=255,
        required=False,
        widget=forms.TextInput(
            attrs={
                "autocomplete": "off",
                "placeholder": "Search for a place or address",
                "data-location-search": "",
            }
        ),
    )

    # Photon will populate these hidden coordinate fields
    # when a user selects a location suggestion.
    latitude = forms.FloatField(
        required=False,
        widget=forms.HiddenInput(),
    )

    longitude = forms.FloatField(
        required=False,
        widget=forms.HiddenInput(),
    )

    meeting_platform = forms.CharField(
        label="Meeting app (optional)",
        max_length=limits.TEXT.meeting_platform,
        required=False,
        widget=forms.TextInput(
            attrs={
                "autocomplete": "off",
                "placeholder": "Zoom, Google Meet or another",
                "list": "meeting-platforms",
            }
        ),
    )

    meeting_url = forms.CharField(
        label="Meeting link (optional)",
        max_length=limits.TEXT.meeting_url,
        required=False,
        help_text="You can add or update the meeting link later.",
        widget=forms.TextInput(
            attrs={
                "autocomplete": "off",
                "inputmode": "url",
                "autocapitalize": "none",
                "spellcheck": "false",
                "placeholder": "https://",
            }
        ),
    )

    transport_mode = forms.ChoiceField(
        label="How are you getting there? (optional)",
        choices=[("", "Not set"), *Event.TransportMode.choices],
        required=False,
    )

    # Shown only after a scheduling conflict: families do double-book on purpose.
    allow_overlap = forms.BooleanField(required=False)

    # Shown only when an edit with a blank end date would shorten a plan that
    # spans several days (#219).
    allow_shorten = forms.BooleanField(required=False)

    # Set once the person has been told what changing the kind of event removes.
    allow_clear = forms.BooleanField(required=False)

    is_tentative = forms.BooleanField(
        label="Not confirmed yet",
        required=False,
        help_text="It shows with a dashed edge until it’s settled.",
    )

    participants = forms.ModelMultipleChoiceField(
        label="Members (optional)",
        queryset=get_user_model().objects.none(),
        required=False,
        widget=forms.CheckboxSelectMultiple,
        help_text=(
            "Choose who is taking part. Everyone in the "
            "workspace can still view the event."
        ),
    )

    def _clean_bounded_date(self, name):
        value = self.cleaned_data.get(name)
        if value is not None and not MIN_EVENT_DATE <= value <= MAX_EVENT_DATE:
            raise forms.ValidationError("Choose a date between 1900 and 2100.")
        return value

    def clean_date(self):
        return self._clean_bounded_date("date")

    def clean_end_date(self):
        return self._clean_bounded_date("end_date")

    def _refuse_silent_shortening(self, event_date, cleaned_data):
        """Stop a blank end date from quietly cutting a multi-day plan short (#219).

        Unticking "Ends on another day" clears the end date, and a blank end date
        means "same day". On an edit that would drop days the plan used to cover, so
        ask before saving.
        """
        if (
            self.instance is None
            or cleaned_data.get("end_date") is not None
            or cleaned_data.get("allow_shorten")
        ):
            return
        zone = ZoneInfo(self.instance.timezone_name)
        stored_start = localtime_or_utc(self.instance.starts_at, zone).date()
        stored_end = localtime_or_utc(self.instance.ends_at, zone).date()
        stored_span = (stored_end - stored_start).days
        if stored_span <= 0:
            return

        self.end_day_shortened = True
        self.add_error(
            "end_date",
            f"This plan ends on {stored_end:%a} {stored_end.day} {stored_end:%b}. "
            "Choose the day it ends, or tick the box below to end it on "
            f"{event_date:%a} {event_date.day} {event_date:%b}.",
        )

    def _settle_place(self, cleaned_data):
        """Keep only what this kind of event can have, and ask before that drops
        anything already saved on it."""
        kind = (
            cleaned_data.get("location_type")
            or (self.instance.location_type if self.instance else "")
            or Event.LocationType.IN_PERSON
        )
        cleaned_data["location_type"] = kind
        unused = {}
        if kind not in meetings.PLACE_TYPES:
            unused.update(
                location="",
                latitude=None,
                longitude=None,
                transport_mode="",
                requires_transport=False,
                dropoff_driver=None,
                pickup_driver=None,
            )
        if kind not in meetings.ONLINE_TYPES:
            unused.update(meeting_platform="", meeting_url="")
        for name, value in unused.items():
            # The box is hidden, so a mistake in it must not block the save.
            self._errors.pop(name, None)
            cleaned_data[name] = value

        if kind in meetings.ONLINE_TYPES and "meeting_url" not in self._errors:
            try:
                url = meetings.clean_meeting_url(cleaned_data.get("meeting_url"))
            except forms.ValidationError as error:
                self.add_error("meeting_url", error)
            else:
                cleaned_data["meeting_url"] = url
                cleaned_data["meeting_platform"] = meetings.platform_name(
                    url, cleaned_data.get("meeting_platform") or ""
                )

        self.clears = self.saved_details_lost(kind)
        if self.clears and not cleaned_data.get("allow_clear"):
            self.needs_clear_consent = True
            self.add_error(
                "location_type",
                f"Saving this change removes {self.clears}. "
                "Tick the box below to go ahead, or choose the old option again.",
            )

    def saved_details_lost(self, kind):
        """What the saved event has that this kind can't keep, as a phrase, or ""."""
        event = self.instance
        if event is None:
            return ""
        lost = []
        if kind not in meetings.PLACE_TYPES and event.has_place:
            if event.location:
                lost.append("the place")
            if event.transport_mode:
                lost.append("how you’re getting there")
            if event.requires_transport:
                lost.append("the ride")
        if kind not in meetings.ONLINE_TYPES and event.is_online:
            if event.meeting_platform or event.meeting_url:
                lost.append("the meeting details")
        if len(lost) > 1:
            return f"{', '.join(lost[:-1])} and {lost[-1]}"
        return "".join(lost)

    def clear_notices(self):
        """{kind: what choosing it removes}, so the page can say so straight away."""
        return {
            kind: phrase
            for kind in Event.LocationType.values
            if (phrase := self.saved_details_lost(kind))
        }

    def location_choices(self):
        """[(radio, what choosing it removes from the saved event)]"""
        notices = self.clear_notices()
        return [
            (radio, notices.get(radio.data["value"], ""))
            for radio in self["location_type"]
        ]

    def shown_location_type(self):
        """The kind the form opens on."""
        value = self["location_type"].value()
        if value in Event.LocationType.values:
            return value
        return self.instance.location_type if self.instance else "in_person"

    def shows_place(self):
        return self.shown_location_type() in meetings.PLACE_TYPES

    def shows_meeting(self):
        return self.shown_location_type() in meetings.ONLINE_TYPES

    def shows_transport(self):
        """How people travel matters once there is somewhere to go, or a choice."""
        names = ("transport_mode", "requires_transport")
        drivers = ("dropoff_driver", "pickup_driver")
        return self.shows_place() and (
            any(
                self[name].value()
                for name in ("location", *names)
                if name in self.fields
            )
            or any(name in self.errors for name in (*names, *drivers))
        )

    def shows_ride(self):
        """Rides go by car; one that is already arranged always stays in view."""
        return (
            self["transport_mode"].value() == Event.TransportMode.DRIVING
            or bool(self["requires_transport"].value())
            or any(
                name in self.errors
                for name in ("requires_transport", "dropoff_driver", "pickup_driver")
            )
        )

    def meeting_platforms(self):
        return meetings.PLATFORM_NAMES

    def __init__(
        self, *args, user=None, workspace=None, instance=None, by_kid=False, **kwargs
    ):
        self.by_kid = by_kid
        self.clears = ""
        self.needs_clear_consent = False
        self.instance = instance
        if instance is not None:
            workspace = instance.workspace
            selected_timezone = ZoneInfo(instance.timezone_name)
            starts_at = localtime_or_utc(instance.starts_at, selected_timezone)
            ends_at = localtime_or_utc(instance.ends_at, selected_timezone)
            initial = {
                name: getattr(instance, name)
                for name in (
                    "title",
                    "location_type",
                    "location",
                    "latitude",
                    "longitude",
                    "meeting_platform",
                    "meeting_url",
                    "transport_mode",
                    "is_tentative",
                    "requires_transport",
                )
            }
            initial.update(
                date=starts_at.date(),
                start_time=starts_at.time(),
                end_date=ends_at.date() if ends_at.date() != starts_at.date() else None,
                end_time=ends_at.time(),
                timezone=instance.timezone_name,
                participants=list(instance.participants.values_list("pk", flat=True)),
                dropoff_driver=instance.dropoff_driver_id,
                pickup_driver=instance.pickup_driver_id,
            )
            initial["version"] = instance.version
            initial.update(kwargs.pop("initial", {}))
            kwargs["initial"] = initial
        super().__init__(*args, **kwargs)

        self.fields["timezone"].widget = forms.HiddenInput()

        self.user = user if user is not None and user.is_authenticated else None

        self.workspace = workspace

        if workspace is not None:
            driver_form = EventDriverForm(instance=Event(workspace=workspace))
            self.fields.update(driver_form.fields)
            if by_kid:
                # A kid can ask for a ride; which adult drives is up to the parents.
                del self.fields["dropoff_driver"], self.fields["pickup_driver"]
            self.order_fields(self.field_order)

        self.fields["participants"].queryset = event_participants(workspace)

        self.event = None
        self.end_day_shortened = False

        if instance is None:
            self.fields["submission_token"].initial = signing.dumps(
                {
                    "id": str(uuid4()),
                    "user": self.user.pk if self.user else None,
                    "workspace": str(workspace.pk) if workspace else None,
                },
                salt="events.create",
            )
        else:
            self.fields.pop("submission_token")
        if instance is None:
            self.fields.pop("version")

    def clean_participants(self):
        """A kid plans for themselves, with or without others: kids can't see plans
        they aren't part of, so the event would vanish as soon as it was saved."""
        people = self.cleaned_data["participants"]
        if self.by_kid and people and self.user not in people:
            raise forms.ValidationError(
                "Include yourself, or pick nobody to include all members."
            )
        return people

    def end_time_help(self):
        """The same words the page's script shows before anything is sent."""
        return END_TIME_HELP

    def creation_submission_id(self):
        submission = signing.loads(
            self.cleaned_data["submission_token"], salt="events.create", max_age=86400
        )
        if submission["user"] != self.user.pk or submission["workspace"] != str(
            self.workspace.pk
        ):
            raise signing.BadSignature
        return UUID(submission["id"])

    def clean(self):
        cleaned_data = super().clean()

        # Convert selected date and time into timezone-aware datetimes.
        event_date = cleaned_data.get("date")
        timezone_name = cleaned_data.get("timezone")

        if event_date is not None and timezone_name is not None:
            zone = ZoneInfo(timezone_name)
            # No end date means the same day: a plan past midnight has to say so.
            end_day = cleaned_data.get("end_date") or event_date
            start_time = cleaned_data.get("start_time")
            end_time = cleaned_data.get("end_time")

            if "end_date" in self.errors:
                # The day it ends is already marked; don't blame the time as well.
                pass
            elif _ends_too_early(event_date, start_time, end_day, end_time):
                self.add_error("end_time", END_TIME_HELP)
            else:
                self._refuse_silent_shortening(event_date, cleaned_data)

            for time_field, timestamp_field, day in (
                ("start_time", "starts_at", event_date),
                ("end_time", "ends_at", end_day),
            ):
                event_time = cleaned_data.get(time_field)

                if event_time is None:
                    continue

                try:
                    cleaned_data[timestamp_field] = _wall_clock_to_aware(
                        day, event_time, zone
                    )
                except forms.ValidationError as error:
                    self.add_error(time_field, error)
                except (OverflowError, ValueError):
                    self.add_error(
                        time_field,
                        "Choose a date between 1900 and 2100.",
                    )

        self._settle_place(cleaned_data)

        # Validate coordinates.
        latitude = cleaned_data.get("latitude")
        longitude = cleaned_data.get("longitude")
        location = cleaned_data.get("location", "").strip()

        if (latitude is None) != (longitude is None):
            self.add_error(
                "location",
                "Please select a location from the suggestions.",
            )

        if latitude is not None and not (-90 <= latitude <= 90):
            self.add_error(
                "latitude",
                "Invalid latitude.",
            )

        if longitude is not None and not (-180 <= longitude <= 180):
            self.add_error(
                "longitude",
                "Invalid longitude.",
            )

        # Coordinates must not be stored without a location.
        if not location and (latitude is not None or longitude is not None):
            self.add_error(
                "location",
                "A location is required when coordinates are provided.",
            )

        if self.errors:
            return cleaned_data

        requires_transport = cleaned_data.get("requires_transport", False)
        dropoff_driver = (
            cleaned_data.get("dropoff_driver") if requires_transport else None
        )
        pickup_driver = (
            cleaned_data.get("pickup_driver") if requires_transport else None
        )
        cleaned_data["dropoff_driver"] = dropoff_driver
        cleaned_data["pickup_driver"] = pickup_driver

        # Construct the event with all selected details.
        event = (
            copy(self.instance)
            if self.instance is not None
            else Event(created_by=self.user, workspace=self.workspace)
        )
        event_values = dict(
            title=cleaned_data["title"],
            timezone_name=cleaned_data["timezone"],
            starts_at=cleaned_data["starts_at"],
            ends_at=cleaned_data["ends_at"],
            location_type=cleaned_data["location_type"],
            location=location,
            latitude=latitude,
            longitude=longitude,
            meeting_platform=cleaned_data.get("meeting_platform") or "",
            meeting_url=cleaned_data.get("meeting_url") or "",
            transport_mode=cleaned_data.get("transport_mode") or "",
            is_tentative=cleaned_data.get("is_tentative", False),
            requires_transport=requires_transport,
            dropoff_driver=dropoff_driver,
            pickup_driver=pickup_driver,
        )
        for name, value in event_values.items():
            setattr(event, name, value)

        try:
            event.full_clean(
                exclude=["created_by", "workspace"],
                validate_unique=False,
                validate_constraints=False,
            )

        except forms.ValidationError as error:
            field_names = {
                "starts_at": "start_time",
                "ends_at": "end_time",
                "timezone_name": "timezone",
            }

            if hasattr(error, "error_dict"):
                for field, errors in error.error_dict.items():
                    form_field = field_names.get(field, field)

                    self.add_error(
                        form_field if form_field in self.fields else None,
                        errors,
                    )
            else:
                self.add_error(None, error)

        else:
            self.event = event

            # Check whether any selected family member
            # already has an overlapping event.
            participants = cleaned_data.get("participants")

            self.overlap_conflict = False
            if not event.is_tentative and not cleaned_data.get("allow_overlap"):
                exclude_event_id = event.pk
                if (
                    not exclude_event_id
                    and self.workspace
                    and cleaned_data.get("submission_token")
                ):
                    try:
                        submission_id = self.creation_submission_id()
                    except (signing.BadSignature, ValueError, KeyError, TypeError):
                        pass
                    else:
                        exclude_event_id = (
                            Event.objects.filter(
                                workspace=self.workspace,
                                created_by=self.user,
                                submission_id=submission_id,
                            )
                            .values_list("pk", flat=True)
                            .first()
                        )
                conflict_message = scheduling_conflict_message(
                    workspace=self.workspace,
                    starts_at=event.starts_at,
                    ends_at=event.ends_at,
                    participants=list(participants) if participants else [],
                    exclude_event_id=exclude_event_id,
                    viewer=self.user if self.by_kid else None,
                )
                if conflict_message is not None:
                    self.overlap_conflict = True
                    self.add_error(None, conflict_message)

        return cleaned_data


class EventDriverForm(forms.ModelForm):
    class Meta:
        model = Event
        fields = ["requires_transport", "dropoff_driver", "pickup_driver"]
        labels = {
            "requires_transport": "Someone needs a ride",
            "dropoff_driver": "Drop-off driver",
            "pickup_driver": "Pickup driver",
        }
        help_texts = {
            "requires_transport": ("Choose who drives members to and from this event."),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        drivers = event_drivers(
            self.instance.workspace if self.instance.workspace_id else None
        )
        for field in ("dropoff_driver", "pickup_driver"):
            self.fields[field].queryset = drivers
            self.fields[field].empty_label = "Not assigned"

    def clean(self):
        cleaned = super().clean()
        # Turning the ride off clears the drivers, as the event form does.
        if not cleaned.get("requires_transport"):
            cleaned["dropoff_driver"] = cleaned["pickup_driver"] = None
        return cleaned


class PrefillForm(forms.Form):
    """The optional start time the day view's "Add event at ..." link passes along.
    A bad value is ignored, never an error page."""

    time = forms.TimeField(required=False, input_formats=["%H:%M", "%H:%M:%S"])


class TransportModeForm(forms.Form):
    transport_mode = forms.ChoiceField(choices=Event.TransportMode.choices)


class MeetingLinkForm(SafeFormMixin, forms.Form):
    """The one box behind "Add meeting link" on an event. Blank removes the link."""

    class Meta:
        text_policies = {"meeting_url": "MEETING_URL"}

    remove = forms.BooleanField(required=False)
    meeting_url = forms.CharField(
        label="Meeting link",
        max_length=limits.TEXT.meeting_url,
        required=False,
        widget=forms.TextInput(
            attrs={
                "autocomplete": "off",
                "inputmode": "url",
                "autocapitalize": "none",
                "spellcheck": "false",
                "placeholder": "https://",
            }
        ),
    )

    def clean_meeting_url(self):
        if self.cleaned_data.get("remove"):
            return ""
        return meetings.clean_meeting_url(self.cleaned_data["meeting_url"])


class MemberColorsForm(forms.Form):
    """One colour box per family member the person may change. The boxes come from the
    member list, never from the posted keys, so a stray key is ignored and a key for
    someone else's family can never be written."""

    HEX = r"#[0-9a-fA-F]{6}"

    def __init__(self, *args, member_ids, **kwargs):
        super().__init__(*args, **kwargs)
        for pk in member_ids:
            self.fields[f"color-{pk}"] = forms.RegexField(
                regex=f"^{self.HEX}$",
                required=False,
                max_length=7,
                error_messages={"invalid": "Choose a colour like #c62828."},
            )

    def names_other_members(self):
        """True when the post carries a colour box for someone outside member_ids."""
        allowed = {name.removeprefix("color-") for name in self.fields}
        return any(
            key.startswith("color-") and key.removeprefix("color-") not in allowed
            for key in self.data
        )

    def colors(self):
        """{user id: "#rrggbb"} for the boxes that were filled in."""
        return {
            name.removeprefix("color-"): safe_hex_color(value, "").lower()
            for name, value in self.cleaned_data.items()
            if value
        }


class EventTimeForm(forms.Form):
    """The four boxes of the "Change time" panel on an event page."""

    starts_date = forms.DateField(input_formats=["%Y-%m-%d"])
    starts_time = forms.TimeField(input_formats=["%H:%M", "%H:%M:%S"])
    ends_date = forms.DateField(input_formats=["%Y-%m-%d"])
    ends_time = forms.TimeField(input_formats=["%H:%M", "%H:%M:%S"])
    allow_overlap = forms.BooleanField(required=False)

    def __init__(self, *args, zone, **kwargs):
        super().__init__(*args, **kwargs)
        self.zone = zone

    def clean(self):
        cleaned = super().clean()
        if self.errors:
            return cleaned
        try:
            starts_at = _wall_clock_to_aware(
                cleaned["starts_date"], cleaned["starts_time"], self.zone
            )
            ends_at = _wall_clock_to_aware(
                cleaned["ends_date"], cleaned["ends_time"], self.zone
            )
            if ends_at <= starts_at:
                raise forms.ValidationError(END_TIME_ERROR)
            validate_event_window(starts_at, ends_at, self.zone)
        except (OverflowError, ValueError):
            raise forms.ValidationError("Choose a start and end time.") from None
        cleaned.update(starts_at=starts_at, ends_at=ends_at)
        return cleaned


class TripStartForm(forms.Form):
    """Where one person starts a trip: the mode, and for "somewhere else" a pin and a
    name for it."""

    mode = forms.ChoiceField(choices=TripStart.Mode.choices, required=False)
    latitude = forms.FloatField(required=False, min_value=-90, max_value=90)
    longitude = forms.FloatField(required=False, min_value=-180, max_value=180)
    label = SafeCharField(policy="LABEL", required=False)

    def clean_mode(self):
        return self.cleaned_data.get("mode") or TripStart.Mode.HERE

    def clean(self):
        cleaned = super().clean()
        if self.errors or cleaned.get("mode") != TripStart.Mode.HERE:
            return cleaned
        if cleaned.get("latitude") is None or cleaned.get("longitude") is None:
            raise forms.ValidationError("A location is required.")
        return cleaned


def _place_session(value):
    """The Places session token, or "" when it isn't one (it is only a billing hint)."""
    return value if places.valid_session(value) else ""


class PlaceQueryForm(forms.Form):
    """What someone typed in the location box. It is searched, never stored, so
    markup is allowed. A very long entry is cut to the search limit, and a session
    token that isn't one is dropped."""

    q = SafeCharField(policy="SEARCH")
    session = forms.CharField(required=False)

    def __init__(self, data=None, *args, **kwargs):
        if data is not None:
            data = data.copy()
            query = data.get("q")
            if isinstance(query, str):
                data["q"] = query.strip()[: limits.TEXT.search]
        super().__init__(data, *args, **kwargs)

    def clean_session(self):
        return _place_session(self.cleaned_data["session"])


class PlaceDetailsForm(forms.Form):
    id = forms.RegexField(regex=r"^[A-Za-z0-9_-]{10,300}\Z", max_length=300)
    session = forms.CharField(required=False)

    def clean_session(self):
        return _place_session(self.cleaned_data["session"])
