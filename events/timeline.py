"""Lay out one day of events on a horizontal time axis, one lane per family member."""

import re
from datetime import timedelta, timezone as datetime_timezone

from django.contrib.auth import get_user_model

from accounts.models import MemberColor, Membership
from syncmily.safety import safe_hex_color

from .drives import day_drives
from .models import Event

HEX_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")
DARK_TEXT = "#000000"
LIGHT_TEXT = "#ffffff"
# Hour to scroll to on days without events, so the view doesn't open on midnight.
MORNING_HOUR = 8
# Paint-deck ramps in shell.css, handed out in family order. A colour a parent picked
# overrides the deck.
DECK_HUES = ("a", "b", "c", "d", "e", "f", "g", "h")


def relative_luminance(color):
    """WCAG 2.x relative luminance of a #rrggbb colour."""
    channels = []
    for index in (1, 3, 5):
        value = int(color[index : index + 2], 16) / 255
        channels.append(
            value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4
        )
    red, green, blue = channels
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def contrast_ratio(first, second):
    lighter, darker = sorted(
        (relative_luminance(first), relative_luminance(second)), reverse=True
    )
    return (lighter + 0.05) / (darker + 0.05)


def text_color_for(background):
    """Black or white, whichever reads better on the background (at least 4.5:1)."""
    background = safe_hex_color(background, MemberColor.PARENT_DEFAULT)
    return max(
        (DARK_TEXT, LIGHT_TEXT), key=lambda text: contrast_ratio(background, text)
    )


def default_color(role):
    return (
        MemberColor.KID_DEFAULT
        if role == Membership.Role.KID
        else MemberColor.PARENT_DEFAULT
    )


def family_members(workspaces):
    """Active admins and accepted members of the workspaces, parents first, each person
    once.
    """
    workspaces = list(workspaces)
    User = get_user_model()
    roles = {}
    workspace_ids = {}
    for workspace in workspaces:
        workspace_ids.setdefault(workspace.primary_admin_id, set()).add(workspace.pk)
        roles.setdefault(
            workspace.primary_admin_id, (workspace, Membership.Role.PARENT)
        )
    memberships = Membership.objects.filter(
        workspace__in=workspaces, accepted_at__isnull=False
    ).select_related("workspace")
    for membership in memberships:
        workspace_ids.setdefault(membership.user_id, set()).add(membership.workspace_id)
        roles.setdefault(membership.user_id, (membership.workspace, membership.role))
    users = User.objects.filter(pk__in=roles, is_active=True)
    colors = {
        # A row from the admin or an old migration may hold a bad colour. It is
        # dropped here, so nothing but "#rrggbb" ever reaches a style attribute.
        (color.workspace_id, color.user_id): safe_hex_color(color.color, None)
        for color in MemberColor.objects.filter(
            workspace__in=workspaces, user__in=users
        )
    }
    members = []
    for user in users:
        workspace, role = roles[user.pk]
        custom_color = colors.get((workspace.pk, user.pk))
        color = custom_color or default_color(role)
        members.append(
            {
                "user": user,
                "workspace": workspace,
                "workspace_ids": workspace_ids[user.pk],
                "role": role,
                "is_kid": role == Membership.Role.KID,
                "color": color,
                "custom_color": custom_color,
                "text_color": text_color_for(color),
            }
        )
    members.sort(
        key=lambda member: (
            member["is_kid"],
            member["user"].username.lower(),
            member["user"].pk,
        )
    )
    for index, member in enumerate(members):
        member["hue"] = DECK_HUES[index % len(DECK_HUES)]
    return members


def editable_members(user, workspace, members):
    """The members whose colour this user may change: everyone in the family, if they
    are a parent here. Kids change no one's colour.
    """
    is_parent = (
        workspace.primary_admin_id == user.pk
        or Membership.objects.filter(
            workspace=workspace,
            user=user,
            role=Membership.Role.PARENT,
            accepted_at__isnull=False,
        ).exists()
    )
    if not is_parent:
        return []
    family = [member for member in members if member["workspace"].pk == workspace.pk]
    # "You" first, then everyone else in the family's usual order (sorted is stable).
    return sorted(family, key=lambda member: member["user"].pk != user.pk)


def participants_in_order(event):
    """Participants by pk. SQL returns M2M rows in no fixed order, so the first one,
    whose colour a card uses, could change between page loads. Sorting in Python keeps
    any prefetch_related cache.
    """
    return sorted(event.participants.all(), key=lambda person: person.pk)


def lane_user_ids(event, member_ids):
    """The lanes an event belongs in: its participants, or the account a Google event
    came from.
    """
    ids = [
        participant.pk
        for participant in participants_in_order(event)
        if participant.pk in member_ids
    ]
    if (
        not ids
        and event.source == Event.Source.GOOGLE
        and event.created_by_id in member_ids
    ):
        ids = [event.created_by_id]
    return ids


def is_whole_family(event):
    return (
        event.workspace_id is not None
        and event.source == Event.Source.SYNCMILY
        and not event.private_after_removal
        and not event.participants.all()
    )


def build_day_timeline(events, members, day_start, day_end, tz, now):
    """Position each event as start and width percentages of the selected local day.

    Overlapping events in one lane are drawn on top of each other for now. Each member's
    lane also lists the rides they drive that day for plans they do not attend
    (`drives`).
    """
    events = list(events)
    # Subtract in UTC: datetimes sharing a ZoneInfo ignore DST changes when subtracted.
    start = day_start.astimezone(datetime_timezone.utc)
    end = day_end.astimezone(datetime_timezone.utc)
    span = (end - start).total_seconds()
    hour_count = round(span / 3600)

    def percent(moment):
        seconds = (min(max(moment, start), end) - start).total_seconds()
        return round(seconds / span * 100, 3)

    lanes = [{**member, "items": []} for member in members]
    lanes_by_user = {lane["user"].pk: lane for lane in lanes}
    family_lane = {"user": None, "is_kid": False, "items": []}
    all_day = []
    own_plans = {pk: set() for pk in lanes_by_user}
    attendees = {}
    for event in events:
        member_ids = lane_user_ids(event, lanes_by_user)
        # A whole-family plan is every member's own, so it never counts as a drive.
        attendees[event.pk] = member_ids
        if is_whole_family(event):
            attendees[event.pk] = [
                pk
                for pk, lane in lanes_by_user.items()
                if event.workspace_id in lane.get("workspace_ids", {event.workspace_id})
            ]
        for pk in attendees[event.pk]:
            own_plans[pk].add(event.pk)
        if event.starts_at <= start and event.ends_at >= end:
            all_day.append(
                {"event": event, "members": [lanes_by_user[pk] for pk in member_ids]}
            )
            continue
        left = percent(event.starts_at)
        item = {
            "event": event,
            "left": left,
            "width": round(percent(event.ends_at) - left, 3),
            "starts_before": event.starts_at < start,
            "ends_after": event.ends_at > end,
        }
        for pk in member_ids:
            lanes_by_user[pk]["items"].append(item)
        if not member_ids:
            family_lane["items"].append(item)
    for pk, lane in lanes_by_user.items():
        lane["drives"] = day_drives(events, pk, day_start, day_end, own_plans[pk])
    family_lane["drives"] = []
    if family_lane["items"]:
        lanes.append(family_lane)

    hours = [
        {
            "starts_at": (start + timedelta(hours=index)).astimezone(tz),
            "left": round(index / hour_count * 100, 3),
        }
        for index in range(hour_count)
    ]
    now_left = percent(now) if start <= now < end else None
    if now_left is not None:
        scroll_to = now_left
    else:
        timed = [item["left"] for lane in lanes for item in lane["items"]]
        scroll_to = min(timed) if timed else round(MORNING_HOUR / hour_count * 100, 3)
    return {
        "lanes": lanes,
        "all_day": all_day,
        "attendees": attendees,
        "hours": hours,
        "hour_count": hour_count,
        "now_left": now_left,
        "scroll_to": scroll_to,
    }
