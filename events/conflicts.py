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

    if not participant_ids:
        return Event.objects.none()

    conflicts = Event.objects.filter(
        workspace=workspace,
        is_tentative=False,
        participants__pk__in=participant_ids,
        starts_at__lt=ends_at,
        ends_at__gt=starts_at,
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
):
    """Return a conflict warning when a confirmed event overlaps for any participant."""
    if workspace is None or not participants:
        return None

    conflict = find_overlapping_events(
        workspace=workspace,
        starts_at=starts_at,
        ends_at=ends_at,
        participants=participants,
        exclude_event_id=exclude_event_id,
    ).first()
    if conflict is None:
        return None

    conflict_participant_ids = set(conflict.participants.values_list("pk", flat=True))
    conflicting_members = [
        member.username
        for member in participants
        if member.pk in conflict_participant_ids
    ]
    member_names = ", ".join(conflicting_members)
    return (
        f"Scheduling conflict: {member_names} already "
        f"has an event called '{conflict.title}' "
        "during the selected time. "
        "Choose another time, or tick Save anyway to keep both."
    )
