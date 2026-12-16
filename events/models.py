import math
from datetime import datetime
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone

from syncmily.locking import VersionedModel
from syncmily import constraints
from syncmily.limits import TEXT
from syncmily.safety import (
    CleanCharField,
    CleanCoordinatesMixin,
    CleanTextQuerySet,
    validate_event_window,
)

from . import meetings


def default_timezone_name():
    return settings.TIME_ZONE


class Event(CleanCoordinatesMixin, VersionedModel):
    class Source(models.TextChoices):
        SYNCMILY = "syncmily", "Syncmily"
        GOOGLE = "google", "Google Calendar"

    class TransportMode(models.TextChoices):
        DRIVING = "driving", "Car"
        TRANSIT = "transit", "Subway / Bus"
        WALKING = "walking", "Walking"
        CYCLING = "cycling", "Cycling"

    class LocationType(models.TextChoices):
        IN_PERSON = meetings.IN_PERSON, "In person"
        VIRTUAL = meetings.VIRTUAL, "Online"
        HYBRID = meetings.HYBRID, "Hybrid"
        HOME = meetings.HOME, "At home"
        NONE = meetings.NONE, "No place"

    submission_id = models.UUIDField(default=uuid4, unique=True, editable=False)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_events",
    )
    workspace = models.ForeignKey(
        "accounts.Workspace",
        on_delete=models.PROTECT,
        related_name="events",
        null=True,
        blank=True,
    )
    requires_transport = models.BooleanField(default=False, db_default=False)
    dropoff_driver = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="dropoff_events",
        null=True,
        blank=True,
    )
    pickup_driver = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="pickup_events",
        null=True,
        blank=True,
    )
    participants = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        related_name="family_events",
        blank=True,
    )
    title = CleanCharField(max_length=200, policy="TITLE")
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    timezone_name = models.CharField(max_length=64, default=default_timezone_name)
    # Decides which of the fields below can hold anything (see clean() and
    # constraints.event_place): a place and a way there, a meeting, both or neither.
    location_type = models.CharField(
        max_length=20,
        choices=LocationType.choices,
        default=LocationType.IN_PERSON,
        db_default=LocationType.IN_PERSON,
    )
    location = CleanCharField(
        max_length=255,
        blank=True,
        policy="PLACE",
    )
    latitude = models.FloatField(
        null=True,
        blank=True,
        help_text="Latitude of the event location.",
    )

    longitude = models.FloatField(
        null=True,
        blank=True,
        help_text="Longitude of the event location.",
    )
    # "" means nobody said how they are getting there.
    transport_mode = models.CharField(
        max_length=20,
        choices=TransportMode.choices,
        blank=True,
        default="",
        db_default="",
    )
    meeting_platform = CleanCharField(
        max_length=TEXT.meeting_platform,
        blank=True,
        default="",
        db_default="",
        policy="LABEL",
    )
    # Opens the meeting for anyone who has it, so only pages limited to the people who
    # can open this event may show it.
    meeting_url = CleanCharField(
        max_length=TEXT.meeting_url,
        blank=True,
        default="",
        db_default="",
        policy="MEETING_URL",
    )
    # A plan that isn't settled yet (a maybe sleepover). Drawn with a dashed edge.
    is_tentative = models.BooleanField(default=False, db_default=False)
    source = models.CharField(
        max_length=20,
        choices=Source.choices,
        default=Source.SYNCMILY,
        db_default=Source.SYNCMILY,
    )
    calendar_connection = models.ForeignKey(
        "calendars.CalendarConnection",
        on_delete=models.CASCADE,
        related_name="events",
        null=True,
        blank=True,
    )
    external_id = models.CharField(
        max_length=1024, blank=True, default="", db_default=""
    )
    # Set when every person a plan was for has been removed from the family. Kids
    # stop seeing it (it would otherwise read as a whole-family plan); parents still do.
    private_after_removal = models.BooleanField(default=False, db_default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = CleanTextQuerySet.as_manager()

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(dropoff_driver__isnull=True, pickup_driver__isnull=True)
                    | models.Q(requires_transport=True, workspace__isnull=False)
                ),
                name="event_drivers_require_family_transport",
            ),
            models.CheckConstraint(
                condition=models.Q(ends_at__gt=models.F("starts_at")),
                name="event_end_after_start",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        source="syncmily",
                        calendar_connection__isnull=True,
                        external_id="",
                    )
                    | (
                        ~models.Q(source="syncmily")
                        & models.Q(calendar_connection__isnull=False)
                        & ~models.Q(external_id="")
                    )
                ),
                name="event_imported_fields_match_source",
            ),
            models.UniqueConstraint(
                fields=["calendar_connection", "external_id"],
                condition=models.Q(calendar_connection__isnull=False),
                name="unique_imported_event_per_connection",
            ),
            constraints.not_blank("event", "title"),
            constraints.clean_text("event", "title"),
            constraints.clean_text("event", "location"),
            constraints.clean_text("event", "meeting_platform"),
            constraints.clean_text("event", "meeting_url"),
            *constraints.coordinates("event", "latitude", "longitude"),
            *constraints.event_place("event"),
            *constraints.event_window("event"),
        ]

    def __str__(self):
        return self.title

    @property
    def has_valid_coordinates(self):
        """Return True when both coordinates are finite numbers in bounds."""
        if not isinstance(self.latitude, (int, float)) or not isinstance(
            self.longitude, (int, float)
        ):
            return False
        return (
            math.isfinite(self.latitude)
            and math.isfinite(self.longitude)
            and -90 <= self.latitude <= 90
            and -180 <= self.longitude <= 180
        )

    @property
    def has_place(self):
        """True for the kinds of event people travel to: these can have an address, a
        way of getting there and a ride."""
        return self.location_type in meetings.PLACE_TYPES

    @property
    def is_online(self):
        """True for the kinds of event that can have a meeting link."""
        return self.location_type in meetings.ONLINE_TYPES

    @property
    def meeting_label(self):
        """What to call the online meeting."""
        return self.meeting_platform or "Online meeting"

    @property
    def join_url(self):
        """The meeting link when it is safe to click, else "". Checked again here, so a
        bad value written around the form still never becomes a link."""
        if not self.is_online:
            return ""
        try:
            return meetings.clean_meeting_url(self.meeting_url)
        except ValidationError:
            return ""

    @property
    def place_label(self):
        """Where it happens, in a few words for lists and cards. Never the link."""
        if self.location_type == self.LocationType.HOME:
            return "At home"
        parts = [self.directions_location] if self.has_place else []
        if self.is_online:
            parts.append(self.meeting_platform or "Online")
        return " · ".join(part for part in parts if part)

    @property
    def has_directions(self):
        """Return True if the event has usable location information."""
        return self.has_place and bool(self.directions_location)

    @property
    def directions_location(self):
        """Return the trimmed location text for address fallback."""
        return self.location.strip() if self.location else ""

    def clean(self):
        super().clean()
        # The normalizer the save runs, so the checks below see the stored text.
        for name in ("title", "location", "meeting_platform", "meeting_url"):
            setattr(
                self, name, self._meta.get_field(name).normalize(getattr(self, name))
            )
        errors = {}

        if not self.title:
            errors["title"] = "Enter an event title."

        if not self.has_place:
            if self.location or self.latitude is not None or self.longitude is not None:
                errors["location"] = "Only an in-person or hybrid event has a place."
            if self.transport_mode:
                errors["transport_mode"] = (
                    "Only an in-person or hybrid event has a way of getting there."
                )
            if self.requires_transport:
                errors["requires_transport"] = (
                    "Only an in-person or hybrid event can have a ride."
                )
        if self.is_online:
            try:
                self.meeting_url = meetings.clean_meeting_url(self.meeting_url)
            except ValidationError as error:
                errors["meeting_url"] = error.messages
        elif self.meeting_platform or self.meeting_url:
            errors["meeting_url"] = "Only an online or hybrid event has a meeting."

        try:
            ZoneInfo(self.timezone_name)
        except (ZoneInfoNotFoundError, ValueError, TypeError):
            errors["timezone_name"] = "Choose a valid timezone for this event."

        for field in ("starts_at", "ends_at"):
            value = getattr(self, field)
            if isinstance(value, datetime) and timezone.is_naive(value):
                errors[field] = "Choose a timezone for this event."

        if (
            isinstance(self.starts_at, datetime)
            and isinstance(self.ends_at, datetime)
            and "starts_at" not in errors
            and "ends_at" not in errors
            and "timezone_name" not in errors
        ):
            try:
                if self.source == self.Source.SYNCMILY:
                    validate_event_window(
                        self.starts_at, self.ends_at, ZoneInfo(self.timezone_name)
                    )
                elif self.ends_at <= self.starts_at:
                    raise ValidationError("End time must be later than start time.")
            except ValidationError as error:
                errors["ends_at"] = error.messages

        driver_ids = {self.dropoff_driver_id, self.pickup_driver_id} - {None}
        if driver_ids:
            from .access import event_drivers

            eligible_ids = set()
            if self.workspace_id:
                eligible_ids = set(
                    event_drivers(self.workspace)
                    .filter(pk__in=driver_ids)
                    .values_list("pk", flat=True)
                )
            for field in ("dropoff_driver", "pickup_driver"):
                driver_id = getattr(self, f"{field}_id")
                if driver_id and driver_id not in eligible_ids:
                    errors[field] = "Choose an active adult in this workspace."
                elif driver_id and not self.requires_transport:
                    errors[field] = (
                        "Mark transportation as needed before assigning a driver."
                    )

        if errors:
            raise ValidationError(errors)


class TripStart(CleanCoordinatesMixin, models.Model):
    """Where one person starts their trip to one event (leave-by card and marker)."""

    class Mode(models.TextChoices):
        PREVIOUS = "previous", "Previous event"
        HOME = "home", "Home"
        HERE = "here", "Somewhere else"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="trip_starts",
    )
    event = models.ForeignKey(
        Event,
        on_delete=models.CASCADE,
        related_name="trip_starts",
    )
    mode = models.CharField(max_length=10, choices=Mode.choices, default=Mode.PREVIOUS)
    # Only for "somewhere else": a searched address or the browser's location.
    label = CleanCharField(max_length=255, blank=True, default="", policy="LABEL")
    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = CleanTextQuerySet.as_manager()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "event"], name="one_trip_start_per_person_and_event"
            ),
            constraints.clean_text("tripstart", "label"),
            *constraints.coordinates("tripstart", "latitude", "longitude"),
        ]

    def __str__(self):
        return f"{self.user} to {self.event}: {self.get_mode_display()}"
