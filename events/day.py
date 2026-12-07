"""The day page's vertical grid: one column per family member, hours running down the
page.

It reuses the horizontal timeline (events/timeline.py), whose positions are shares of
the whole local
day, and cuts it to the hours worth showing: 07:00 to midnight, earlier when a plan
needs it.
"""

from collections import Counter

from django.utils import timezone
from django.utils.dateformat import format as date_format
from syncmily.localtime import localtime_or_utc as localtime

from syncmily.limits import RENDER
from syncmily.text import truncate_graphemes

from .drives import leg_day, legs, overlap_titles
from .templatetags.paint import person
from .week import place_side_by_side

# The grid opens at 07:00 like the week's today panel, and earlier only when a plan
# starts earlier.
FIRST_HOUR = 7
# A plan is drawn at least this tall (half an hour: a 26px target at 52px an hour).
MIN_MINUTES = 30
# Positions from events/timeline.py are rounded to three decimals, so compare with this
# slack.
SLACK = 0.001
NUMBER_WORDS = (
    "No",
    "One",
    "Two",
    "Three",
    "Four",
    "Five",
    "Six",
    "Seven",
    "Eight",
    "Nine",
)


def _moment(moment, tz, with_date):
    local = localtime(moment, tz)
    prefix = date_format(local, "M j") + ", " if with_date else ""
    return (
        prefix + date_format(local, "g:i A"),
        prefix + "[" + date_format(local, "H:i") + "]",
    )


def time_range(event, tz, starts_before=False, ends_after=False):
    """("9:00 AM – 10:30 AM", "[09:00] – [10:30]"): the label and its 12h/24h template
    for shell.js.

    The side that falls on another day carries its date: "11:00 PM – Oct 24, 1:00 AM".
    """
    start_text, start_clock = _moment(event.starts_at, tz, starts_before)
    end_text, end_clock = _moment(event.ends_at, tz, ends_after)
    return f"{start_text} – {end_text}", f"{start_clock} – {end_clock}"


def _names(lanes):
    """ "Ana", "Ana and Ben", "Ana, Ben and Cy", then "Ana, Ben, Cy and 4 more"."""
    names = [person(lane["user"]) for lane in lanes]
    if len(names) > RENDER.summary_names:
        shown = names[: RENDER.summary_names]
        return ", ".join(shown) + f" and {len(names) - len(shown)} more"
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _count(number, noun):
    return f"{number} {noun}{'s' if number != 1 else ''}"


def lane_note(plans, drives):
    """The small text in a lane's header: its plans, the rides it drives, or "Free"."""
    rides = _count(len(drives), "ride")
    if plans and drives:
        return f"{_count(plans, 'plan')}, drives {rides}"
    if drives:
        return f"Drives {rides}"
    return _count(plans, "plan") if plans else "Free"


def vertical_day(timeline, tz, first_hour=FIRST_HOUR, parent_view=True):
    """Lanes with `slots` placed by `top`/`height` (% of the shown hours), hour labels,
    and a summary line.

    Parents also see the rides each lane drives and which plans overlap; with
    `parent_view` off (a kid's page) the lanes read as they did before: plan counts,
    "Free", no ride notes and no overlap words.
    """
    hour_share = 100 / timeline["hour_count"]
    hours = timeline["hours"]
    start = next(
        (
            hour["left"]
            for hour in hours
            if localtime(hour["starts_at"], tz).hour == first_hour
        ),
        0,
    )
    for lane in timeline["lanes"]:
        for item in lane["items"]:
            # A plan left over from yesterday shows at least its last hour.
            begins = (
                item["left"] + item["width"] - hour_share
                if item["starts_before"]
                else item["left"]
            )
            start = min(start, max(begins, 0))
    start = max(
        [hour["left"] for hour in hours if hour["left"] <= start + SLACK] or [0]
    )
    span = 100 - start
    min_percent = MIN_MINUTES / 60 * hour_share / span * 100

    plans = {item["event"].pk: item["event"] for item in timeline["all_day"]}
    attendees = timeline["attendees"]
    member_plans = {lane["user"].pk: {} for lane in timeline["lanes"] if lane["user"]}
    family_titles = {}
    for lane in timeline["lanes"]:
        for item in lane["items"]:
            event = item["event"]
            for pk in attendees[event.pk]:
                member_plans[pk][event.pk] = event
    titles_by_member = {
        pk: overlap_titles(events.values(), RENDER.summary_names)
        for pk, events in member_plans.items()
    }
    for titles in titles_by_member.values():
        for pk, names in titles.items():
            if len(names) > len(family_titles.get(pk, [])):
                family_titles[pk] = names
    all_day_counts = Counter(
        pk for item in timeline["all_day"] for pk in attendees[item["event"].pk]
    )
    lanes, double_booked = [], []
    for lane in timeline["lanes"]:
        drives = lane.get("drives", []) if parent_view else []
        slots = []
        for item in lane["items"]:
            plans[item["event"].pk] = item["event"]
            top = max(item["left"], start)
            label, clock = time_range(
                item["event"], tz, item["starts_before"], item["ends_after"]
            )
            slots.append(
                {
                    **item,
                    "top": round((top - start) / span * 100, 3),
                    "height": round(
                        max(item["left"] + item["width"] - top, 0) / span * 100, 3
                    ),
                    "clipped": item["starts_before"] or item["left"] < start,
                    "time_label": label,
                    "time_clock": clock,
                }
            )
        user = lane["user"]
        titles = titles_by_member[user.pk] if user else family_titles
        for slot in slots:
            slot["overlaps"] = titles.get(slot["event"].pk, []) if parent_view else []
        if user and titles:
            double_booked.append(lane)
        note_count = (
            len(member_plans[user.pk]) + all_day_counts[user.pk] if user else len(slots)
        )
        # A lane draws at most 30 plans; the rest are counted ("+N more").
        total = len(slots)
        slots = slots[: RENDER.plans_per_lane]
        place_side_by_side(slots, min_percent)
        lanes.append(
            {
                **lane,
                "slots": slots,
                "total": total,
                "more": total - len(slots),
                # Ride notes are capped like the plans, and the rest counted too.
                "drives": drives[: RENDER.plans_per_lane],
                "more_drives": max(len(drives) - RENDER.plans_per_lane, 0),
                "note": lane_note(note_count, drives),
                "has_plans": bool(note_count),
            }
        )

    members = [lane for lane in lanes if lane["user"]]
    free = [lane for lane in members if not lane["has_plans"] and not lane["drives"]]

    count = len(plans)
    summary = (
        "Nothing planned"
        if not count
        else (
            f"{NUMBER_WORDS[count] if count < len(NUMBER_WORDS) else count}"
            f" plan{'s' if count != 1 else ''}"
        )
    )
    if double_booked:
        summary += f", {_names(double_booked)} double-booked"
    elif count > 1 and len(members) > 1:
        summary += ", nobody double-booked"
    if parent_view:
        # The same legs the week's flags count, for this day only.
        today, now = localtime(hours[0]["starts_at"], tz).date(), timezone.now()
        open_rides = sum(
            driver_id is None and at >= now and leg_day(name, at, tz) == today
            for event in plans.values()
            for name, driver_id, at in legs(event)
        )
        if open_rides:
            needs = "needs" if open_rides == 1 else "need"
            summary += f", {_count(open_rides, 'ride')} still {needs} a driver"
    free_note = ""
    if free and len(free) < len(members):
        free_note = (
            f"{_names(free)} {'has' if len(free) == 1 else 'have'} nothing planned."
        )

    summary = truncate_graphemes(summary, RENDER.summary_chars)
    free_note = truncate_graphemes(free_note, RENDER.summary_chars)

    return {
        "lanes": lanes,
        "hours": [
            {
                "starts_at": hour["starts_at"],
                "top": round((hour["left"] - start) / span * 100, 3),
            }
            for hour in hours
            if hour["left"] >= start - SLACK
        ],
        "span_hours": round(span / hour_share, 2),
        "now_top": (
            round((timeline["now_left"] - start) / span * 100, 3)
            if timeline["now_left"] is not None and timeline["now_left"] >= start
            else None
        ),
        "plans": count,
        "clash": bool(double_booked) and parent_view,
        "has_drives": any(lane["drives"] for lane in lanes),
        "summary": summary,
        "free_note": free_note,
    }
