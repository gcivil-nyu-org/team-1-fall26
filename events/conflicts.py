from django.db.models import Q

from .access import event_participants, family_events
from .models import Event


def find_overlapping_events(
    *,
    workspace,
    starts_at,
    ends_at,
    participants,
    exclude_event_id=None,
):
    """
    Find confirmed events overlapping the requested time for the same
    participants. Events that only touch (one ends as the other starts) do not
    overlap, and tentative events never count.
    """
    participant_ids = [participant.pk for participant in participants]

    conflicts = Event.objects.filter(
        workspace=workspace,
        is_tentative=False,
        starts_at__lt=ends_at,
        ends_at__gt=starts_at,
    )

    conflicts = conflicts.filter(
        Q(participants__pk__in=participant_ids)
        | Q(
            participants__isnull=True,
            private_after_removal=False,
            source=Event.Source.SYNCMILY,
        )
        | Q(
            participants__isnull=True,
            source=Event.Source.GOOGLE,
            created_by_id__in=participant_ids,
        )
    )

    if exclude_event_id is not None:
        conflicts = conflicts.exclude(pk=exclude_event_id)

    return conflicts.distinct().order_by("starts_at", "pk")


def scheduling_conflict_message(
    *,
    workspace,
    starts_at,
    ends_at,
    participants,
    exclude_event_id=None,
    viewer=None,
):
    """Return a conflict warning when a confirmed event overlaps for any participant.

    With `viewer` (a kid), a plan they may not see is never named, and neither is the
    person it belongs to.
    """
    if workspace is None:
        return None

    participants = participants or list(event_participants(workspace))
    conflicts = find_overlapping_events(
        workspace=workspace,
        starts_at=starts_at,
        ends_at=ends_at,
        participants=participants,
        exclude_event_id=exclude_event_id,
    )
    conflict = conflicts.first()
    if conflict is None:
        return None
    if viewer is not None:
        conflict = conflicts.filter(pk__in=family_events(viewer).values("pk")).first()
        if conflict is None:
            return (
                "Scheduling conflict: someone going already has another plan "
                "during the selected time. "
                "Choose another time, or tick Save anyway to keep both."
            )

    conflict_participant_ids = set(conflict.participants.values_list("pk", flat=True))
    if not conflict_participant_ids and conflict.source == Event.Source.GOOGLE:
        conflict_participant_ids.add(conflict.created_by_id)
    conflicting_members = [
        member.username
        for member in participants
        if not conflict_participant_ids or member.pk in conflict_participant_ids
    ]
    member_names = ", ".join(conflicting_members) or "everyone"
    verb = "have" if len(conflicting_members) > 1 else "has"
    return (
        f"Scheduling conflict: {member_names} already {verb} "
        f"an event called '{conflict.title}' "
        "during the selected time. "
        "Choose another time, or tick Save anyway to keep both."
    )
