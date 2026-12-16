from django.db import migrations

from syncmily.migration_steps import NO_STATEMENT_TIMEOUT, validate


class Migration(migrations.Migration):
    """Scan the table once, under a lock that still lets the app read and write."""

    dependencies = [
        ("events", "0020_add_place_checks_not_valid"),
    ]

    operations = [
        NO_STATEMENT_TIMEOUT,
        *validate(
            "event",
            "event_meeting_platform_clean_text",
            "event_meeting_url_clean_text",
            "event_place_matches_type",
            "event_meeting_matches_type",
            "event_meeting_url_https",
        ),
    ]
