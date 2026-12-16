from django.contrib.postgres.operations import AddConstraintNotValid
from django.db import migrations, models


class Migration(migrations.Migration):
    """New writes are checked at once; the table is not scanned, so the lock is
    brief. Every existing row is in person with no meeting, so none breaks a check."""

    dependencies = [
        ("events", "0019_unset_transport_nobody_chose"),
    ]

    operations = [
        AddConstraintNotValid(
            model_name="event",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "meeting_platform__regex",
                        "[\\u0001-\\u001f\\u007f-\\u009f\\u061c\\u200b\\u200e\\u200f\\u2028-\\u202e\\u2060-\\u206f\\ufeff]|[\\u0300-\\u036f\\u1ab0-\\u1aff\\u1dc0-\\u1dff\\u20d0-\\u20ff\\ufe20-\\ufe2f]{4,}",
                    ),
                    _negated=True,
                ),
                name="event_meeting_platform_clean_text",
            ),
        ),
        AddConstraintNotValid(
            model_name="event",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "meeting_url__regex",
                        "[\\u0001-\\u001f\\u007f-\\u009f\\u061c\\u200b\\u200e\\u200f\\u2028-\\u202e\\u2060-\\u206f\\ufeff]|[\\u0300-\\u036f\\u1ab0-\\u1aff\\u1dc0-\\u1dff\\u20d0-\\u20ff\\ufe20-\\ufe2f]{4,}",
                    ),
                    _negated=True,
                ),
                name="event_meeting_url_clean_text",
            ),
        ),
        AddConstraintNotValid(
            model_name="event",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("location_type__in", ["in_person", "hybrid"]),
                    models.Q(
                        ("latitude__isnull", True),
                        ("location", ""),
                        ("location_type__in", ["virtual", "home", "none"]),
                        ("longitude__isnull", True),
                        ("requires_transport", False),
                        ("transport_mode", ""),
                    ),
                    _connector="OR",
                ),
                name="event_place_matches_type",
            ),
        ),
        AddConstraintNotValid(
            model_name="event",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("location_type__in", ["virtual", "hybrid"]),
                    models.Q(("meeting_platform", ""), ("meeting_url", "")),
                    _connector="OR",
                ),
                name="event_meeting_matches_type",
            ),
        ),
        AddConstraintNotValid(
            model_name="event",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("meeting_url", ""),
                    ("meeting_url__regex", "^https://[^[:space:]]+$"),
                    _connector="OR",
                ),
                name="event_meeting_url_https",
            ),
        ),
    ]
