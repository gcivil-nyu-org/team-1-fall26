"""Where an event happens, and the online meeting it may have.

The AI suggestion, the scan, the event form and the Google import all read text that
may name a meeting. They share these rules, so the same words give the same event
whichever way it was added.
"""

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from django.core.exceptions import ValidationError

from syncmily.limits import TEXT

MEETING_URL_ERROR = "Enter a meeting link that starts with https://."

IN_PERSON, VIRTUAL, HYBRID, HOME, NONE = (
    "in_person",
    "virtual",
    "hybrid",
    "home",
    "none",
)
LOCATION_TYPES = (IN_PERSON, VIRTUAL, HYBRID, HOME, NONE)
PLACE_TYPES = (IN_PERSON, HYBRID)
ONLINE_TYPES = (VIRTUAL, HYBRID)


@dataclass(frozen=True)
class Platform:
    name: str
    hosts: tuple
    pattern: str  # how people write it


PLATFORMS = (
    Platform("Zoom", ("zoom.us", "zoom.com", "zoomgov.com"), r"\bzoom\b"),
    Platform("Google Meet", ("meet.google.com",), r"\b(?:google\s*meets?|g\s?meet)\b"),
    Platform(
        "Microsoft Teams",
        ("teams.microsoft.com", "teams.live.com", "teams.microsoft.us"),
        # "Teams" alone is also a word, so it needs a hint that it is the app.
        r"\b(?:microsoft|ms)\s+teams\b|\b(?:on|via|over|through|using)\s+teams\b"
        r"|\bteams\s+(?:call|meeting|link)\b",
    ),
    Platform("Webex", ("webex.com",), r"\b(?:cisco\s+)?webex\b"),
    Platform("Discord", ("discord.gg", "discord.com"), r"\bdiscord\b"),
)
PLATFORM_NAMES = tuple(platform.name for platform in PLATFORMS)

_HOSTS = "|".join(re.escape(host) for p in PLATFORMS for host in p.hosts)
# A full link, or a known meeting host written without "https://".
_LINK = re.compile(
    rf"https?://[^\s<>\"']+|(?<![\w@./-])(?:[\w-]+\.)*(?:{_HOSTS})/[^\s<>\"']+",
    re.IGNORECASE,
)
_HOST = re.compile(r"(?=.{4,253}$)(?:[a-z0-9-]{1,63}\.)+[a-z][a-z0-9-]{1,62}")
_PLACEHOLDER = re.compile(r"\[\s*link\b[^\]]*\]?", re.IGNORECASE)

# Words that say the event itself is online. "Register online" must not match.
_ONLINE = re.compile(
    r"\b(?:online|virtual|remote|video)\s+(?:\w+\s+)?"
    r"(?:meeting|event|class|lesson|lecture|session|call|conference|group|appointment"
    r"|workshop|seminar|interview|check-?in|hangout|party|tour|office\s+hours)\b"
    r"|\b(?:held|meet|meeting|takes?\s+place|happening|hosted)\s+"
    r"(?:online|virtually|remotely)\b"
    r"|\b(?:where|location|venue|place)\s*[:\-]\s*(?:online|virtual|remote)\b"
    r"|\b(?:webinar|video\s?call|videoconference|livestream)\b",
    re.IGNORECASE,
)
_AT_HOME = re.compile(
    r"\bat\s+(?:home|our\s+(?:home|house|place)|my\s+(?:home|house|place))\b",
    re.IGNORECASE,
)
# Text a model or a flyer puts in "location" that names no place to go to.
_NOT_A_PLACE = re.compile(
    r"(?:(?:at|on|via|an?|the|our|my|held|join|from)\s+)*"
    r"(?:online|virtual(?:ly)?|remote(?:ly)?|internet|web|video\s?call|home|house"
    r"|n/?a|none|null|unknown|tbd|tba|online\s+meeting|virtual\s+meeting"
    r"|(?:meeting\s+)?(?:link|url)|meeting|video)",
    re.IGNORECASE,
)

TRAVEL_WORDS = {
    "driving": r"\b(?:cars?|carpool\w*|driv(?:e|es|er|ing)|drove|taxi|cab|uber|lyft)\b"
    r"|(?<!bike )(?<!bus )(?<!train )\bride\b",
    "transit": r"\b(?:subway|bus|buses|train|transit|metro|mta|rail|tram|ferry)\b",
    "walking": r"\b(?:walk|walks|walking)\b|\bon\s+foot\b",
    "cycling": r"\b(?:bike|bikes|biking|bicycle|cycle|cycling)\b",
}


def _squash(text):
    return re.sub(r"\s+", " ", text or "").strip()


def platform_for_url(url):
    """The platform whose site a link opens, or ""."""
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""
    for platform in PLATFORMS:
        if any(host == known or host.endswith(f".{known}") for known in platform.hosts):
            return platform.name
    return ""


def platform_in_text(text):
    """The first known platform the text names, or ""."""
    found = [
        (match.start(), platform.name)
        for platform in PLATFORMS
        if (match := re.search(platform.pattern, text or "", re.IGNORECASE))
    ]
    return min(found)[1] if found else ""


def platform_name(url, current=""):
    """What to call the meeting behind this link. The link's own site wins over another
    known platform, so swapping a Zoom link for a Meet link renames it; a name someone
    made up ("Book club room") stays."""
    known = platform_for_url(url)
    return known if known and current in ("", *PLATFORM_NAMES) else current


def clean_meeting_url(value):
    """The link to store, "" for none. Raises ValidationError for anything that isn't a
    plain https address of a public-looking site.

    People will click this link, so javascript:, data: and the like are refused, and so
    is a user name in the address ("https://zoom.us@evil.example").
    """
    url = (value or "").strip()
    if not url:
        return ""
    if not re.match(r"[a-z][a-z0-9+.-]*:", url, re.IGNORECASE):
        url = f"https://{url}"
    if len(url) > TEXT.meeting_url or re.search(r"[\s\\<>\"'`\x00-\x1f\x7f]", url):
        raise ValidationError(MEETING_URL_ERROR)
    try:
        parts = urlsplit(url)
        host, port = (parts.hostname or "").lower(), parts.port
    except ValueError:
        raise ValidationError(MEETING_URL_ERROR) from None
    if (
        parts.scheme.lower() != "https"
        or "@" in parts.netloc
        or port == 0
        or not _HOST.fullmatch(host)
    ):
        raise ValidationError(MEETING_URL_ERROR)
    return parts._replace(scheme="https").geturl()


def _trim_link(link):
    """Drop the punctuation that ends the sentence, not the link."""
    link = link.rstrip(".,;:!?*_|")
    for opening, closing in ("()", "[]", "{}"):
        while link.endswith(closing) and link.count(closing) > link.count(opening):
            link = link[:-1].rstrip(".,;:!?*_|")
    return link


def take_links(text):
    """(text with each link replaced by "[link: its site]", the usable links).

    The AI service gets only the replaced text: a meeting link works like a key, and a
    model that never sees one can't alter it.
    """
    links = []

    def replace(match):
        raw = _trim_link(match.group())
        tail = match.group()[len(raw) :]
        link = raw
        if link.lower().startswith("http://") and platform_for_url(link):
            link = f"https://{link[7:]}"
        try:
            link = clean_meeting_url(link)
        except ValidationError:
            return f"[link]{tail}"
        links.append(link)
        return f"[link: {urlsplit(link).hostname}]{tail}"

    return _LINK.sub(replace, text or ""), links


def without_markers(text):
    """The text without any "[link: ...]" a model copied into it."""
    return _squash(_PLACEHOLDER.sub(" ", text or ""))


def real_place(text):
    """The text when it names somewhere to go, else "". Links, "Online", "At home" and
    a bare platform name are not places."""
    place = _PLACEHOLDER.sub(" ", _LINK.sub(" ", text or ""))
    place = _squash(re.sub(r"\(\s*\)", " ", place)).strip(" ,;:|/-–—")
    if not place or _NOT_A_PLACE.fullmatch(place):
        return ""
    rest = place
    for platform in PLATFORMS:
        rest = re.sub(platform.pattern, " ", rest, flags=re.IGNORECASE)
    if rest != place or place.lower() == "teams":
        rest = re.sub(
            r"\b(?:on|via|over|using|through|by|at|in|the|an?|or|and|link|meeting|call"
            r"|online|video|virtual|teams)\b|[^\w]",
            "",
            rest,
            flags=re.IGNORECASE,
        )
        if not rest:
            return ""
    return place


def _named_platform(suggested, text):
    """A platform a model suggested, when the text really names it."""
    suggested = _squash(suggested)
    if not suggested:
        return ""
    for known in PLATFORMS:
        teams = known.name == "Microsoft Teams"
        pattern = r"\bteams\b" if teams else known.pattern
        if re.search(pattern, suggested, re.IGNORECASE):
            return known.name if re.search(pattern, text, re.IGNORECASE) else ""
    if _NOT_A_PLACE.fullmatch(suggested) or len(suggested) > TEXT.meeting_platform:
        return ""
    return suggested if suggested.casefold() in _squash(text).casefold() else ""


def infer_details(
    text,
    links=(),
    *,
    location="",
    location_type=None,
    platform="",
    transport_mode=None,
):
    """Settle where an event happens from its text and what was read out of it.

    location_type, platform and transport_mode are a model's answers, or nothing when
    no model read the text (a scan). Each is kept only when the text backs it up. Values
    that stay unknown are None, so the form leaves them for the person to fill in.
    """
    place = real_place(location)
    meeting_links = [link for link in links if platform_for_url(link)]
    named = _named_platform(platform, text) or platform_in_text(text)
    if (
        location_type is None
        and place
        and "Discord" in (named, *(platform_for_url(link) for link in meeting_links))
    ):
        # "Follow us on Discord" on a flyer for a real place isn't where it happens.
        meeting_links = [x for x in meeting_links if platform_for_url(x) != "Discord"]
        named = "" if named == "Discord" else named
    online = bool(meeting_links or named or _ONLINE.search(text))

    kind = location_type if location_type in LOCATION_TYPES else None
    if kind is None:
        if online:
            kind = HYBRID if place else VIRTUAL
        elif place:
            kind = IN_PERSON
        elif _AT_HOME.search(text):
            kind = HOME
    elif kind == VIRTUAL and place:
        kind = HYBRID if online else IN_PERSON
    elif kind == IN_PERSON and not place and online:
        kind = VIRTUAL
    elif kind in (IN_PERSON, HOME, NONE) and (meeting_links or (platform and named)):
        kind = HYBRID if place else VIRTUAL
    elif kind in (HOME, NONE) and place:
        kind = IN_PERSON

    url = ""
    if kind in ONLINE_TYPES:
        # Another site's link is the meeting only when there is nothing to mix it with.
        url = (meeting_links or (links if len(links) == 1 else [""]))[0]
    mode = None
    if kind in PLACE_TYPES and transport_mode in TRAVEL_WORDS:
        if re.search(TRAVEL_WORDS[transport_mode], text, re.IGNORECASE):
            mode = transport_mode
    return {
        "location_type": kind,
        "location": place if kind in PLACE_TYPES and place else None,
        "meeting_platform": (
            (platform_name(url, named) or None) if kind in ONLINE_TYPES else None
        ),
        "meeting_url": url or None,
        "transport_mode": mode,
    }


def split_imported_place(text):
    """(place, platform, link) for the one "location" line another calendar keeps."""
    links = [link for link in take_links(text)[1] if platform_for_url(link)]
    place = real_place(text)
    if links:
        return place, platform_for_url(links[0]), links[0]
    return (place, "", "") if place else ("", platform_in_text(text), "")
