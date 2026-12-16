import logging

from django.db import migrations
from django.db.models import Q

from syncmily.migration_steps import NO_STATEMENT_TIMEOUT

logger = logging.getLogger("syncmily.migrations")


def unset_unasked_transport(apps, schema_editor):
    """Clear "Subway / Bus" where it is only the old column default.

    The form asked how people travel only once an event had a place, and never for an
    imported event. Everywhere else the value may be someone's choice, so it stays, as
    do all places, rides and drivers.
    """
    Event = apps.get_model("events", "Event")
    changed = Event.objects.filter(
        Q(location="") | Q(source="google"), transport_mode="transit"
    ).update(transport_mode="")
    logger.info("Unset a default way of travelling on %s events.", changed)


def restore_default(apps, schema_editor):
    """The release before this one needs a value in every row."""
    apps.get_model("events", "Event").objects.filter(transport_mode="").update(
        transport_mode="transit"
    )


class Migration(migrations.Migration):
    dependencies = [
        ("events", "0018_event_location_type_and_meeting"),
    ]

    operations = [
        NO_STATEMENT_TIMEOUT,
        migrations.RunPython(unset_unasked_transport, restore_default),
    ]
