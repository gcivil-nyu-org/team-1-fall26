import hashlib
import logging
import re
import uuid
from datetime import timedelta
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import (
    get_user_model,
    login,
    update_session_auth_hash,
    user_login_failed,
)
from django.contrib.auth import views as auth_views
from django.contrib.auth.hashers import make_password
from django.contrib.auth.views import (
    LoginView,
    PasswordResetConfirmView,
    PasswordResetView,
)
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import PasswordChangeForm, SetPasswordForm
from django.core import signing
from django.core.exceptions import BadRequest, PermissionDenied
from django.core.mail import BadHeaderError
from django.db import DatabaseError, IntegrityError, transaction
from django.db.models import Q
from django.http import HttpResponse, HttpResponseBadRequest
from django.http.response import HttpResponseBase
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.utils.decorators import method_decorator
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from calendars import google
from calendars.views import SESSION_KEY as GOOGLE_CALENDAR_SESSION_KEY
from calendars.models import CalendarConnection
from events.access import family_events, family_workspaces
from events.briefing import build_family_briefing, build_kid_briefing
from events.forms import EventScheduleForm
from events.timeline import editable_members, family_members
from events.flags import build_week_flags
from events.week import build_today_rail, build_week, local_day_bounds, week_start_for
from events.nav import period_nav, show_weekends

from syncmily import limits, ratelimit, seclog
from syncmily.ratelimit import rate_limit
from syncmily.safety import Params, QuotaExceeded

from . import mail, two_step
from .forms import (
    WORKSPACE_SUBMISSION_SALT,
    FamilyHomeForm,
    InviteMemberForm,
    PaletteForm,
    ResetRequestForm,
    SignInForm,
    SignUpForm,
    UsernameChangeForm,
    WorkspaceForm,
)
from .models import BriefingSeen, GoogleIdentity, Membership, Workspace
from .services import (
    ACTIVE_WORKSPACE_SESSION_KEY,
    GoogleAccountTaken,
    GoogleEmailInUse,
    GoogleLinkRevoked,
    INVITES_RECIPIENT_MESSAGE,
    InviteAddressUnproven,
    InviteAlreadyUsed,
    InviteRecipientLimited,
    InviteRefused,
    UNVERIFIED_INVITER_MESSAGE,
    USERNAME_TAKEN_MESSAGE,
    accept_invitation,
    can_create_workspace,
    confirm_email,
    connect_google_account,
    create_invite,
    decline_invitation,
    email_row_for_token,
    email_verified,
    get_active_family_context,
    invite_refusal,
    invite_url,
    is_kid_account,
    is_unused_placeholder,
    leave_workspace as leave_family,
    password_changed,
    password_reset_completed,
    pending_invitations,
    pending_members,
    read_invite,
    reissue_invite,
    remove_member as remove_member_from,
    rename_user,
    renames_left,
    renew_email_verification,
    send_invitation_email,
    set_active_workspace,
    signup_conflict,
    signup_notice,
    start_email_verification,
    sync_active_workspace,
    user_for_google_account,
    user_workspaces,
    verification_message,
)

logger = logging.getLogger(__name__)

# Sign-ins that don't go through a password (sign-up, invites, Google) skip the
# lockout backend, which only guards password guesses.
DIRECT_LOGIN_BACKEND = "django.contrib.auth.backends.ModelBackend"
GOOGLE_LOGIN_SESSION_KEY = "google_login_oauth"
# The invite link someone opened before signing in, so signing in leads back to it. It
# stays in the session: a ?next= would put the token in the access log.
INVITE_SESSION_KEY = "invite_token"
# How far the week view pages back or forward (about five years either way).
WEEK_RANGE_DAYS = 5 * 366


def _workspace_token_nonce(raw_token, user):
    if not raw_token:
        return None
    try:
        data = signing.loads(raw_token, salt=WORKSPACE_SUBMISSION_SALT, max_age=3600)
    except (signing.BadSignature, TypeError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("user") != user.pk:
        return None
    nonce = data.get("nonce")
    return nonce if isinstance(nonce, str) and nonce else None


@login_required
@rate_limit("create_workspace")
def create_workspace(request):
    """
    Allow an authenticated adult user to create a family workspace.
    The creator is automatically assigned as Primary Admin of the new workspace
    while retaining all existing workspace memberships and roles.
    """
    if is_kid_account(request.user):
        if request.method == "POST":
            raise PermissionDenied(
                "Only parents and adults can create a family workspace."
            )
        messages.info(request, "Only parents and adults can create a family workspace.")
        return redirect("accounts:dashboard")

    if request.method == "POST":
        form = WorkspaceForm(request.POST, user=request.user)

        if form.is_valid():
            nonce = _workspace_token_nonce(
                form.cleaned_data.get("submission_token"), request.user
            )
            token_map = request.session.get("workspace_submission_map") or {}
            if nonce and nonce in token_map:
                existing = (
                    family_workspaces(request.user).filter(pk=token_map[nonce]).first()
                )
                if existing is not None:
                    set_active_workspace(request, existing)
                    return redirect(
                        "accounts:workspace_detail",
                        workspace_id=existing.id,
                    )

            try:
                with transaction.atomic():
                    # Lock the user so a double click can't create two families.
                    get_user_model().objects.select_for_update().get(pk=request.user.pk)
                    recent_duplicate = (
                        Workspace.objects.filter(
                            primary_admin=request.user,
                            name=form.cleaned_data["name"],
                            created_at__gte=timezone.now() - timedelta(seconds=10),
                        )
                        .order_by("-created_at")
                        .first()
                    )
                    if recent_duplicate is not None:
                        set_active_workspace(request, recent_duplicate)
                        return redirect(
                            "accounts:workspace_detail",
                            workspace_id=recent_duplicate.id,
                        )
                    workspace = form.save(commit=False)
                    workspace.primary_admin = request.user
                    workspace.save()

                set_active_workspace(request, workspace)
                if nonce:
                    token_map = {**token_map, nonce: str(workspace.id)}
                    # Keep only the latest 10 submission tokens in session.
                    if len(token_map) > 10:
                        for old_key in list(token_map)[:-10]:
                            token_map.pop(old_key, None)
                    request.session["workspace_submission_map"] = token_map

                return redirect(
                    "accounts:workspace_detail",
                    workspace_id=workspace.id,
                )

            except DatabaseError:
                form.add_error(
                    None,
                    "Workspace creation failed. Please try again.",
                )
    else:
        form = WorkspaceForm(user=request.user)

    return render(
        request,
        "accounts/create_workspace.html",
        {"form": form, "invitations": pending_invitations(request.user)},
    )


_WORKSPACE_SCOPED_PATTERNS = (
    (re.compile(r"^/events/workspaces/([0-9a-f-]+)/$"), "events:workspace_list", False),
    (
        re.compile(r"^/events/workspaces/([0-9a-f-]+)/(?:new|create)/$"),
        "events:workspace_create",
        True,
    ),
    (re.compile(r"^/chat/([0-9a-f-]+)/$"), "chat:workspace_chat", False),
    (re.compile(r"^/checklists/workspaces?/([0-9a-f-]+)/$"), "checklists:list", False),
    (
        re.compile(r"^/accounts/workspaces/([0-9a-f-]+)/$"),
        "accounts:workspace_detail",
        "admin",
    ),
    (
        re.compile(r"^/accounts/workspaces/([0-9a-f-]+)/members/$"),
        "accounts:manage_members",
        "admin",
    ),
)


# Pages about one plan, one checklist or one family that have no twin in another family.
_ONE_FAMILY_PAGE = re.compile(
    r"^/(?:events/[0-9]+|checklists/(?!workspaces?/)[^/]+"
    r"|(?:accounts|events|checklists)/workspaces?/[^/]+|chat/[^/]+)/"
)


def _redirect_for_switched_workspace(request, workspace, next_url):
    if next_url:
        parsed = urlsplit(next_url)
        for pattern, view_name, access_level in _WORKSPACE_SCOPED_PATTERNS:
            if pattern.match(parsed.path):
                if (
                    access_level == "admin"
                    and workspace.primary_admin_id != request.user.pk
                ):
                    return reverse("accounts:dashboard")
                if access_level is True and (
                    not family_workspaces(request.user, caregivers_only=True)
                    .filter(pk=workspace.pk)
                    .exists()
                ):
                    return reverse("accounts:dashboard")
                target = reverse(view_name, args=[workspace.pk])
                return f"{target}?{parsed.query}" if parsed.query else target
        # Going back there would open the family the person just switched away from.
        if _ONE_FAMILY_PAGE.match(parsed.path):
            return reverse("accounts:dashboard")
        return next_url
    return reverse("accounts:dashboard")


@login_required
@require_POST
def switch_workspace(request):
    """Switch the authenticated user's active workspace after verifying access."""
    try:
        raw_id = Params(request.POST).token(
            "workspace_id", r"[0-9a-fA-F-]+", 64, default=""
        )
        target_id = uuid.UUID(raw_id)
    except (BadRequest, ValueError, TypeError, AttributeError):
        return HttpResponse(status=404)

    workspace = get_object_or_404(family_workspaces(request.user), pk=target_id)
    set_active_workspace(request, workspace)
    next_url = Params(request.POST, request).next_url("next", "")
    return redirect(_redirect_for_switched_workspace(request, workspace, next_url))


@login_required
def workspace_detail(request, workspace_id):
    """
    Display a workspace only to its Primary Admin.
    """
    # Scope to the caller's own families so another family's workspace 404s
    # exactly like one that does not exist (#212).
    workspace = get_object_or_404(
        family_workspaces(request.user),
        id=workspace_id,
    )

    if workspace.primary_admin_id != request.user.pk:
        raise PermissionDenied("You do not have permission to access this workspace.")

    sync_active_workspace(request, workspace)

    calendar_connection = (
        request.user.calendar_connections.filter(
            provider=CalendarConnection.Provider.GOOGLE
        )
        .defer("access_token", "refresh_token")
        .select_related("workspace")
        .first()
    )

    family = family_members([workspace])
    return render(
        request,
        "accounts/workspace_detail.html",
        {
            "workspace": workspace,
            "calendar_connection": calendar_connection,
            # Started at Google and never came back (see google_sign_in_context).
            "google_unfinished": GOOGLE_CALENDAR_SESSION_KEY in request.session,
            "import_limit": limits.QUOTAS.google_events_per_connection,
            "family": family,
            "pending": pending_members(workspace),
            "invite_form": InviteMemberForm(workspace=workspace),
            "color_members": editable_members(request.user, workspace, family),
        },
    )


@login_required
def dashboard(request):
    """
    Show the parent or kid dashboard for the user's active family workspace.
    """
    family = get_active_family_context(request)

    if family is None:
        return redirect("accounts:create_workspace")

    workspace = family["workspace"]
    upcoming_events = (
        family_events(request.user)
        .filter(workspace=workspace, ends_at__gt=timezone.now())
        .select_related("dropoff_driver", "pickup_driver")
        .order_by("starts_at", "pk")[:5]
    )
    members = workspace.memberships.select_related("user")

    context = {
        **family,
        "invitations": pending_invitations(request.user),
        "members": members,
        "upcoming_events": upcoming_events,
        "can_create_events": (
            family_workspaces(
                request.user,
                caregivers_only=True,
            )
            .filter(pk=workspace.pk)
            .exists()
        ),
        "can_view_events": (
            family_workspaces(request.user).filter(pk=workspace.pk).exists()
        ),
    }
    is_kid = family["role"] == Membership.Role.KID
    default_tz = timezone.get_current_timezone_name()
    try:
        explicit_tz = Params(request.GET).timezone("timezone", default="")
    except BadRequest:
        explicit_tz = ""
    timezone_name = explicit_tz or default_tz
    tz = ZoneInfo(timezone_name)
    tz_query = urlencode({"timezone": timezone_name}) if explicit_tz else ""
    context.update(
        _week_context(
            request,
            workspace,
            weekends=is_kid or show_weekends(request),
            flags=not is_kid,
            tz=tz,
        )
    )
    nav_date = context["today"] if context["is_this_week"] else context["week_start"]
    context.update(
        timezone_name=timezone_name,
        timezone_query=tz_query,
        create_query=(
            urlencode({"date": nav_date, "timezone": timezone_name})
            if explicit_tz
            else ""
        ),
        schedule_form=EventScheduleForm(
            initial={"view": "week", "timezone": timezone_name, "date": nav_date},
            auto_id="date_menu_%s",
        ),
    )
    prev_suffix = f"&{tz_query}" if tz_query else ""
    context["period_nav"] = period_nav(
        request,
        view="week",
        # This week opens Day, Month and List on today, not on its Monday.
        date=nav_date,
        start=context["week_start"],
        last=context["week_last"],
        workspace=workspace,
        timezone_name=timezone_name if explicit_tz else "",
        previous_url=f"?week={context['previous_week']}{prev_suffix}",
        next_url=f"?week={context['next_week']}{prev_suffix}",
        today_url=(
            f"{reverse('accounts:dashboard')}?{tz_query}"
            if tz_query
            else reverse("accounts:dashboard")
        ),
        is_current=context["is_this_week"],
        weekends_toggle=not is_kid,
    )
    # Kids page through their own week only, so they get Today and the arrows, no menu.
    context["kid_nav"] = {**context["period_nav"], "links": []}
    if is_kid:
        context.update(_kid_context(request, context, tz))
        return render(request, "accounts/kid_dashboard.html", context)
    context.update(
        me_row=next(
            (
                row
                for row in context["week"]["rows"]
                if row["user"].pk == request.user.pk
            ),
            None,
        ),
        briefing=_day_briefing(request, workspace, build_family_briefing, tz),
    )
    return render(request, "accounts/parent_dashboard.html", context)


def _kid_context(request, context, tz=None):
    """The kid's own row of the week, today and tomorrow, and the plans coming up that
    include them.
    """
    row = next(
        (row for row in context["week"]["rows"] if row["user"].pk == request.user.pk),
        None,
    )
    chips = {chip["date"]: chip for chip in row["chips"]} if row else {}
    today = context["today"]
    # Their own plans and whole-family plans, next three.
    upcoming = (
        family_events(request.user)
        .filter(workspace=context["workspace"], ends_at__gt=timezone.now())
        .filter(Q(participants=request.user) | Q(participants__isnull=True))
        .distinct()
        .select_related("dropoff_driver", "pickup_driver")
        .order_by("starts_at", "pk")[:3]
    )
    return {
        "me_row": row,
        "my_week": row,
        "today_chip": chips.get(today),
        "tomorrow_chip": chips.get(today + timedelta(days=1)),
        "kid_upcoming": upcoming,
        "family": family_members([context["workspace"]]),
        "briefing": _day_briefing(
            request, context["workspace"], build_kid_briefing, tz
        ),
    }


def _day_briefing(request, workspace, build, tz=None):
    """The "Your day" pop-up, opened by itself on the first visit of each local day."""
    tz = tz or timezone.get_current_timezone()
    briefing = build(request.user, workspace, timezone.now(), tz)
    seen_on = (
        BriefingSeen.objects.filter(user=request.user)
        .values_list("seen_on", flat=True)
        .first()
    )
    briefing["auto_open"] = seen_on != timezone.localdate(timezone=tz)
    return briefing


@login_required
@require_POST
def day_seen(request):
    """Keep today's "Your day" pop-up closed once it has been closed; it opens again
    tomorrow.
    """
    BriefingSeen.objects.update_or_create(
        user=request.user, defaults={"seen_on": timezone.localdate()}
    )
    if request.headers.get("X-Requested-With") == "fetch":
        return HttpResponse(status=204)
    return redirect("accounts:dashboard")


def _week_context(request, workspace, weekends=True, flags=False, tz=None):
    """The paint-chip week for one family: ?week=YYYY-MM-DD picks the week, default this
    one. Parents also get the week's flags (open rides, double-bookings), worked out
    from the same events.
    """
    tz = tz or timezone.get_current_timezone()
    today = timezone.localdate(timezone=tz)
    try:
        chosen = Params(request.GET).date("week", default=today)
    except BadRequest:
        chosen = today
    # Far-off dates (0001-01-01) would overflow the previous/next links; nobody plans
    # decades out.
    if abs((chosen - today).days) > WEEK_RANGE_DAYS:
        chosen = today
    week_start = week_start_for(chosen)
    week_end = week_start + timedelta(days=7)
    starts_at, _ = local_day_bounds(week_start, tz)
    ends_at, _ = local_day_bounds(week_end, tz)
    events = list(
        family_events(request.user)
        .filter(workspace=workspace, starts_at__lt=ends_at, ends_at__gt=starts_at)
        .select_related("dropoff_driver", "pickup_driver")
        .prefetch_related("participants")
        .order_by("starts_at", "pk")
    )
    members = family_members([workspace])
    return {
        "week": build_week(events, members, week_start, tz, today, weekends),
        "week_flags": (
            build_week_flags(events, members, week_start, tz, timezone.now())
            if flags
            else None
        ),
        "show_weekends": weekends,
        "week_start": week_start,
        "week_last": week_end - timedelta(days=1),
        "is_this_week": week_start == week_start_for(today),
        "previous_week": (week_start - timedelta(days=7)).isoformat(),
        "next_week": week_end.isoformat(),
        "today": today,
        "rail": (
            build_today_rail(
                [
                    event
                    for event in events
                    if event.starts_at.astimezone(tz).date() <= today
                    and event.ends_at.astimezone(tz).date() >= today
                ],
                members,
                today,
                tz,
                timezone.now(),
            )
            if week_start == week_start_for(today)
            else None
        ),
    }


@login_required
@require_http_methods(["GET", "POST"])
def manage_members(request, workspace_id):
    """
    Let the Primary Admin invite parents and kids to their workspace.
    """
    # Scoped like workspace_detail so outsiders cannot probe for real ids (#212).
    workspace = get_object_or_404(
        family_workspaces(request.user),
        id=workspace_id,
    )

    if workspace.primary_admin_id != request.user.pk:
        raise PermissionDenied("Only the primary admin can manage members.")

    if request.method == "POST":
        form = InviteMemberForm(request.POST, workspace=workspace)

        # Only an account that proved its own address may send invites (spec 3.4).
        if form.is_valid() and not email_verified(request.user):
            form.add_error(None, UNVERIFIED_INVITER_MESSAGE)
        if form.is_valid():
            refusal = invite_refusal(request.user)
            if refusal:
                form.add_error(None, refusal)
        if form.is_valid():
            try:
                membership = create_invite(
                    workspace=workspace,
                    invited_by=request.user,
                    email=form.cleaned_data["email"],
                    role=form.cleaned_data["role"],
                )
            except QuotaExceeded as error:
                form.add_error(None, error.message)
            except InviteRefused as error:
                form.add_error("email", str(error))
            except DatabaseError:
                form.add_error(
                    None,
                    "The invitation could not be created. Please try again.",
                )
            else:
                report_invite(request, membership)
                return redirect(
                    "accounts:manage_members",
                    workspace_id=workspace.id,
                )
    else:
        form = InviteMemberForm(workspace=workspace)

    members = list(
        workspace.memberships.exclude(
            user_id=workspace.primary_admin_id
        ).select_related("user")
    )
    pending = pending_members(workspace)
    for member in pending:
        member.invite_url = invite_url(request, member)

    family = family_members([workspace])
    membership_ids = {member.user_id: member.pk for member in members}
    for member in family:
        member["membership_id"] = membership_ids.get(member["user"].pk)

    return render(
        request,
        "accounts/manage_members.html",
        {
            "workspace": workspace,
            "form": form,
            "members": members,
            "family": family,
            "pending": pending,
        },
    )


def report_invite(request, membership):
    """
    Email the invite when the member has an address, and tell the admin what
    actually happened. The link stays on the members page either way.
    """
    if not membership.user.email:
        messages.success(
            request,
            f"{membership.user.username} is ready. Copy their invite link below and"
            " send it to them.",
        )
        return
    try:
        send_invitation_email(request, membership)
    except InviteRecipientLimited:
        messages.warning(request, INVITES_RECIPIENT_MESSAGE)
    except (OSError, BadHeaderError, ValueError) as error:
        logger.warning(
            "Invitation email delivery failed: %s (SMTP status %s).",
            type(error).__name__,
            getattr(error, "smtp_code", None),
        )
        messages.warning(
            request,
            f"The email to {membership.user.email} didn't go through. "
            "Copy the invite link below and send it yourself.",
        )
    else:
        messages.success(
            request,
            f"Invite emailed to {membership.user.email}. They join once they accept.",
        )


@login_required
@require_POST
def resend_invite(request, workspace_id, membership_id):
    """Start a fresh invite for a pending member; older links stop working."""
    workspace = get_object_or_404(Workspace, id=workspace_id)
    if workspace.primary_admin_id != request.user.pk:
        raise PermissionDenied("Only the primary admin can manage members.")
    membership = get_object_or_404(
        workspace.memberships.select_related("user"),
        pk=membership_id,
        accepted_at__isnull=True,
    )
    refusal = (
        UNVERIFIED_INVITER_MESSAGE
        if not email_verified(request.user)
        else invite_refusal(request.user)
    )
    if refusal:
        messages.warning(request, refusal)
    else:
        report_invite(request, reissue_invite(membership))
    return redirect("accounts:manage_members", workspace_id=workspace.id)


@login_required
@require_POST
@rate_limit("remove_member")
def remove_member(request, workspace_id, membership_id):
    """Take someone out of the family, or cancel their invite."""
    workspace = get_object_or_404(Workspace, id=workspace_id)
    if workspace.primary_admin_id != request.user.pk:
        raise PermissionDenied("Only the primary admin can manage members.")
    try:
        name = remove_member_from(
            workspace=workspace,
            removed_by=request.user,
            membership_id=membership_id,
        )
    except PermissionError as error:
        messages.error(request, str(error))
    else:
        if name is None:
            messages.info(request, "That person is no longer in this family.")
        else:
            messages.success(
                request,
                f"{name} is no longer in {workspace.name}. "
                "You can invite them again at any time.",
            )
    return redirect("accounts:manage_members", workspace_id=workspace.id)


@login_required
@require_POST
@rate_limit("remove_member")
def leave_workspace(request, workspace_id):
    """Leave one family. The account and every other family stay as they are."""
    workspace = get_object_or_404(family_workspaces(request.user), id=workspace_id)
    try:
        left = leave_family(workspace=workspace, user=request.user)
    except PermissionError as error:
        raise PermissionDenied(str(error)) from error
    if left:
        if request.session.get(ACTIVE_WORKSPACE_SESSION_KEY) == str(workspace.pk):
            set_active_workspace(request, None)
        seclog.event(
            "workspace_left",
            request=request,
            outcome="left",
            workspace_id=workspace.pk,
        )
        messages.success(
            request,
            f"You left {workspace.name}. Your account and your other families "
            "haven't changed.",
        )
    return redirect("accounts:profile")


def _invite_after_sign_in(request):
    """The invite someone opened before signing in, once; "" when there is none."""
    token = request.session.pop(INVITE_SESSION_KEY, None)
    return reverse("accounts:accept_invite", args=[token]) if token else ""


@never_cache
@require_http_methods(["GET", "POST"])
@rate_limit("accept_invite")
def accept_invite(request, token):
    """
    Answer an invitation. Accepting happens on POST so that email link scanners
    cannot activate accounts by opening the link.

    An address that already has an account joins with it, signed in. Any other
    address chooses a password for the account the invite made.
    """
    membership, expired = read_invite(token)
    if membership is None:
        return render(
            request, "accounts/invite_invalid.html", {"expired": expired}, status=400
        )
    if request.user.is_authenticated:
        if membership.user_id != request.user.pk:
            return render(request, "accounts/invite_signed_in.html", status=409)
        return _answer_invite(request, membership)

    if not membership.is_pending:
        messages.info(
            request,
            "This invitation has already been confirmed. Please sign in.",
        )
        return redirect("accounts:login")

    if membership.user.is_active:
        request.session[INVITE_SESSION_KEY] = token
        return render(
            request, "accounts/invite_sign_in.html", {"membership": membership}
        )
    if not is_unused_placeholder(membership.user):
        return render(request, "accounts/invite_invalid.html", status=400)

    # Google can prove the address too: that moves the invite to the Google account.
    google = google_sign_in_enabled() and bool(membership.user.email)
    if google:
        request.session[INVITE_SESSION_KEY] = token
    form = SetPasswordForm(membership.user, request.POST or None)

    if request.method == "POST" and form.is_valid():
        try:
            accept_invitation(membership, set_password=form.save)
        except InviteAlreadyUsed:
            # Someone used this link a moment ago (two posts at once).
            return render(request, "accounts/invite_invalid.html", status=409)
        _log_invite(request, membership, "accepted")
        request.session.pop(INVITE_SESSION_KEY, None)
        if not email_verified(membership.user):
            row = renew_email_verification(membership.user)
            mail.send_after_commit(verification_message(request, row))
        login(request, membership.user, backend=DIRECT_LOGIN_BACKEND)
        messages.success(
            request,
            f"You're in {membership.workspace.name}, signed in as "
            f"{membership.user.username}.",
        )
        return redirect("accounts:dashboard")

    return render(
        request,
        "accounts/accept_invite.html",
        {"membership": membership, "form": form, "google_sign_in": google},
    )


def _log_invite(request, membership, outcome):
    seclog.event(
        f"invite_{outcome}",
        request=request,
        user=membership.user,
        outcome=outcome,
        membership_id=membership.pk,
        workspace_id=membership.workspace_id,
    )


def _answer_invite(request, membership):
    """The signed-in owner of the invited account joins the family or says no."""
    workspace = membership.workspace
    if not membership.is_pending:
        set_active_workspace(request, workspace)
        messages.info(request, f"You're already in {workspace.name}.")
        return redirect("accounts:dashboard")

    context = {
        "membership": membership,
        "needs_proof": not (membership.address_proven or email_verified(request.user)),
    }
    status = 200
    if request.method == "POST":
        action = Params(request.POST).choice(
            "action", ("accept", "decline"), default="accept"
        )
        try:
            if action == "decline":
                decline_invitation(membership, user=request.user)
            else:
                accept_invitation(membership, user=request.user)
        except InviteAlreadyUsed:
            return render(request, "accounts/invite_invalid.html", status=409)
        except InviteAddressUnproven:
            context["needs_proof"], status = True, 403
        else:
            if action == "decline":
                _log_invite(request, membership, "declined")
                messages.info(
                    request, f"You turned down the invite to {workspace.name}."
                )
            else:
                _log_invite(request, membership, "accepted")
                set_active_workspace(request, workspace)
                messages.success(
                    request,
                    f"You're in {workspace.name}. Use the menu at the top to switch "
                    "families.",
                )
            return redirect("accounts:dashboard")
    return render(request, "accounts/invite_join.html", context, status=status)


def google_sign_in_enabled():
    return bool(settings.GOOGLE_CLIENT_ID and settings.GOOGLE_CLIENT_SECRET)


def google_sign_in_context(request):
    """What the Google button needs on the sign-in and sign-up pages.

    Google shows some errors ("Access blocked") on its own page and never sends the
    visitor back, so no callback runs. A sign-in that was started and not finished is
    the only sign of it: the page then says what to do instead."""
    return {
        "google_sign_in": google_sign_in_enabled(),
        "google_unfinished": GOOGLE_LOGIN_SESSION_KEY in request.session,
    }


# Never cached, so coming back from Google's page shows the advice above.
@never_cache
@require_http_methods(["GET", "POST"])
@rate_limit("signup")
def signup(request):
    """Let anyone create an account; they set up or join a family afterwards."""
    if request.user.is_authenticated:
        return redirect("accounts:dashboard")

    form = SignUpForm(request.POST or None)

    if request.method == "POST" and form.is_valid():
        with mail.FixedDelay(), transaction.atomic():
            return _finish_sign_up(request, form)
    if request.method == "POST":
        seclog.event(
            "signup_invalid",
            request=request,
            outcome="rejected",
            attempted=str(form.data.get("username", ""))[:150],
            fields=",".join(sorted(form.errors)),
        )

    return render(
        request,
        "accounts/signup.html",
        {"form": form, **google_sign_in_context(request)},
    )


def _finish_sign_up(request, form):
    """Create the account, or, when the username or address is taken, answer the
    same way and email the address owner instead (spec 10.2). Both paths hash a
    password and send one email, so neither the page nor its timing names the
    cause."""
    username = form.cleaned_data["username"]
    email = form.cleaned_data["email"]
    kind, holder = signup_conflict(username, email)
    if kind is not None:
        make_password(form.cleaned_data["password1"])
        seclog.event(
            "signup_conflict",
            request=request,
            outcome="refused",
            attempted=username,
            conflict=kind,
        )
        message = signup_notice(request, kind, email, holder, username)
        if message is not None:
            mail.send_after_commit(message)
        messages.info(
            request,
            "Check your email to finish. If you already have an account, sign in.",
        )
        return redirect("accounts:login")

    try:
        with transaction.atomic():
            user = form.save()
    except IntegrityError:
        # Someone took the username or address at the same moment.
        messages.info(
            request,
            "Check your email to finish. If you already have an account, sign in.",
        )
        return redirect("accounts:login")
    seclog.event("signup", request=request, user=user, outcome="created")
    row = start_email_verification(user)
    mail.send_after_commit(verification_message(request, row))
    login(request, user, backend=DIRECT_LOGIN_BACKEND)
    messages.success(
        request,
        f"Welcome to Syncmily, {user.username}! We sent a link to {email}; open it to"
        " confirm your address. Create your family workspace to get started.",
    )
    return redirect("accounts:dashboard")


@require_http_methods(["GET", "POST"])
def verify_email(request, token):
    """Confirm a sign-up's email address. Opening the link only shows a button, so
    mail scanners that open links can't confirm it."""
    row = email_row_for_token(token)
    if row is None:
        return render(request, "accounts/verify_email_invalid.html", status=400)
    if request.method == "POST":
        if confirm_email(token) is None:
            return render(request, "accounts/verify_email_invalid.html", status=400)
        messages.success(request, "Thanks! Your email address is confirmed.")
        if request.user.is_authenticated:
            return redirect("accounts:profile")
        return redirect("accounts:login")
    return render(request, "accounts/verify_email.html", {"email": row.email})


@login_required
@require_POST
@rate_limit("verify_email")
def resend_verification(request):
    row = renew_email_verification(request.user)
    if row is None:
        messages.info(request, "Your email address is already confirmed.")
    else:
        with transaction.atomic():
            mail.send_after_commit(verification_message(request, row))
        messages.success(request, f"We sent a new link to {row.email}.")
    return redirect("accounts:profile")


@method_decorator(rate_limit("login"), name="dispatch")
class SignInView(LoginView):
    """The password sign-in, which hands off to the code step when two-step sign-in is
    on.
    """

    template_name = "accounts/login.html"
    redirect_authenticated_user = True
    authentication_form = SignInForm

    def get_context_data(self, **kwargs):
        return {
            **super().get_context_data(**kwargs),
            **google_sign_in_context(self.request),
        }

    def get_default_redirect_url(self):
        return _invite_after_sign_in(self.request) or super().get_default_redirect_url()

    def form_valid(self, form):
        user = form.get_user()
        if two_step.is_enabled(user):
            return two_step.begin(
                self.request, user, user.backend, self.get_success_url()
            )
        return super().form_valid(form)


@method_decorator(
    rate_limit("password_reset"),
    name="dispatch",
)
class ResetRequestView(PasswordResetView):
    """Email a reset link. Invited members who haven't set a password yet and kids
    without an email have nothing to reset, and the answer is the same either way.
    """

    form_class = ResetRequestForm
    template_name = "accounts/password_reset_form.html"
    email_template_name = "accounts/emails/password_reset.txt"
    subject_template_name = "accounts/emails/password_reset_subject.txt"
    success_url = reverse_lazy("accounts:password_reset_done")

    def form_valid(self, form):
        # The same wait on every path: a real address and an unknown one answer
        # after the same time (finding reset-timing-enumeration).
        with mail.FixedDelay() as delay:
            response = super().form_valid(form)
            delay.threads.extend(form.sent)
        seclog.event(
            "password_reset_requested",
            request=self.request,
            outcome="accepted",
            email_hash=hashlib.sha256(
                form.cleaned_data["email"].strip().lower().encode()
            ).hexdigest()[:12],
        )
        return response


@method_decorator(
    rate_limit("password_reset_confirm"),
    name="dispatch",
)
class ResetConfirmView(PasswordResetConfirmView):
    """Choose a new password from the emailed link. Finishing proves the address
    (finding AUTH-05): see services.password_reset_completed."""

    template_name = "accounts/password_reset_confirm.html"
    success_url = reverse_lazy("accounts:password_reset_complete")

    def form_valid(self, form):
        had_password = form.user.has_usable_password()
        response = super().form_valid(form)
        password_reset_completed(form.user, had_password=had_password)
        seclog.event(
            "password_reset_completed",
            request=self.request,
            user=form.user,
            outcome="success",
        )
        return response


def _google_login_callback_uri(request):
    return request.build_absolute_uri(reverse("accounts:google_login_callback"))


def _start_google_sign_in(request, **pending):
    url, state, code_verifier = google.login_authorization_url(
        _google_login_callback_uri(request)
    )
    request.session[GOOGLE_LOGIN_SESSION_KEY] = {
        "state": state,
        "code_verifier": code_verifier,
        **pending,
    }
    return redirect(url)


@require_POST
def google_login(request):
    """Send the visitor to Google to choose the account they sign in with."""
    if not google_sign_in_enabled():
        messages.error(request, "Google sign-in isn’t set up on this server yet.")
        return redirect("accounts:login")

    return _start_google_sign_in(request)


@login_required
@require_POST
def google_connect(request):
    """Let a signed-in user add Google as a way to sign in to this account."""
    if not google_sign_in_enabled():
        messages.error(request, "Google sign-in isn’t set up on this server yet.")
        return redirect("accounts:profile")

    return _start_google_sign_in(request, connect_user_id=request.user.pk)


@login_required
@require_POST
def google_disconnect(request):
    if not request.user.has_usable_password():
        messages.error(
            request, "Set a password first, so you can still sign in without Google."
        )
        return redirect("accounts:profile")

    GoogleIdentity.objects.filter(user=request.user).delete()
    messages.success(request, "Google sign-in is turned off for this account.")
    return redirect("accounts:profile")


OAUTH_STATE = r"[A-Za-z0-9_-]{1,128}"
OAUTH_CODE = r"[!-~]{1,512}"
OAUTH_ERROR = r"[a-z_]{1,64}"
GOOGLE_FALLBACK = (
    " You can also sign in with your username and password. No password yet? Use"
    " “Forgot your password?” to set one."
)


def _google_sign_in_failed(request, pending, reason):
    """Say what went wrong at Google and what to do next, on the page the person
    started from."""
    seclog.event("google_sign_in_failed", request=request, outcome=reason)
    connecting = pending.get("connect_user_id") is not None
    if reason == "access_denied":
        message = "Google sign-in was cancelled."
    else:
        message = "Google couldn’t sign you in. Please try again in a few minutes."
    if connecting and request.user.pk == pending["connect_user_id"]:
        messages.error(request, f"{message} Your Syncmily account hasn’t changed.")
        return redirect("accounts:profile")
    messages.error(request, message + GOOGLE_FALLBACK)
    return redirect("accounts:login")


@require_GET
@rate_limit("google_oauth", methods=("GET",))
def google_login_callback(request):
    pending = request.session.pop(GOOGLE_LOGIN_SESSION_KEY, None)
    params = Params(request.GET)
    try:
        state = params.token("state", OAUTH_STATE, 128)
        code = params.token("code", OAUTH_CODE, 512)
        error = params.token("error", OAUTH_ERROR, 64)
    except BadRequest:
        state = code = error = None
    if not pending or state is None or state != pending["state"]:
        messages.error(
            request, "We couldn’t confirm that sign-in with Google. Please try again."
        )
        return redirect("accounts:login")
    if error or code is None:
        return _google_sign_in_failed(request, pending, error or "access_denied")

    try:
        claims = google.verify_login(
            _google_login_callback_uri(request),
            code,
            pending["code_verifier"],
        )
    except Exception:
        logger.exception("Google sign-in failed")
        return _google_sign_in_failed(request, pending, "exchange_failed")

    connect_user_id = pending.get("connect_user_id")
    if connect_user_id is not None:
        # Started from the profile page: the password sign-in already proved who this
        # is.
        if request.user.pk != connect_user_id:
            messages.error(request, "Sign in again to connect Google to your account.")
            return redirect("accounts:login")
        try:
            connect_google_account(request.user, claims["sub"], claims.get("email", ""))
        except GoogleAccountTaken:
            messages.error(
                request,
                "That Google account already signs in to a different Syncmily account.",
            )
            return redirect("accounts:profile")
        messages.success(
            request,
            f"Done! You can now sign in with Google ({claims.get('email', '')}).",
        )
        return redirect("accounts:profile")

    email = claims.get("email", "")
    # Only Google's own yes counts; a string "false" is not a yes.
    if not email or claims.get("email_verified") not in (True, "true"):
        messages.error(
            request,
            "Google hasn’t verified that account’s email, so we can’t use it to"
            " sign in.",
        )
        return redirect("accounts:login")

    try:
        user = user_for_google_account(claims["sub"], email)
    except GoogleLinkRevoked:
        messages.error(
            request,
            "Google sign-in was turned off for this account when its password"
            " changed. Sign in with your username and password, then connect Google"
            " again from your profile.",
        )
        return redirect("accounts:login")
    except GoogleEmailInUse:
        messages.error(
            request,
            f"An account with {email} already exists. Sign in with its username and"
            " password, then connect Google from your profile.",
        )
        return redirect("accounts:login")

    if not user.is_active:
        messages.error(
            request, "This account isn’t active yet. Confirm your invitation first."
        )
        return redirect("accounts:login")

    after = _invite_after_sign_in(request)
    if two_step.is_enabled(user):
        return two_step.begin(request, user, DIRECT_LOGIN_BACKEND, after)

    is_new = not user.last_login
    login(request, user, backend=DIRECT_LOGIN_BACKEND)
    if after:
        return redirect(after)
    if is_new:
        messages.success(
            request,
            f"Welcome to Syncmily, {user.username}! Create your family workspace to get"
            " started.",
        )
    return redirect("accounts:dashboard")


PROFILE_ACTIONS = {"username", "password"}


@login_required
@require_http_methods(["GET", "POST"])
def profile(request):
    """
    Let any signed-in user change their username or password.
    """
    # Accounts made with Google have no password yet, so there's no current one to ask
    # for.
    PasswordForm = (
        PasswordChangeForm if request.user.has_usable_password() else SetPasswordForm
    )
    username_form = UsernameChangeForm(instance=request.user)
    password_form = PasswordForm(request.user)
    action = (
        Params(request.POST).choice("action", PROFILE_ACTIONS)
        if request.method == "POST"
        else None
    )

    if action == "username":
        result = _change_username(request)
        if isinstance(result, HttpResponseBase):
            return result
        username_form = result

    elif action == "password":
        result = _change_password(request, PasswordForm)
        if isinstance(result, HttpResponseBase):
            return result
        password_form = result

    identity = GoogleIdentity.objects.filter(user=request.user).first()
    family = get_active_family_context(request)
    workspaces = user_workspaces(request.user)
    return render(
        request,
        "accounts/profile.html",
        {
            "username_form": username_form,
            "password_form": password_form,
            "family": family,
            "workspaces": workspaces,
            "can_create_workspace": can_create_workspace(request.user),
            "invitations": pending_invitations(request.user),
            "google_identity": identity if identity and identity.is_active else None,
            "google_revoked": bool(identity and not identity.is_active),
            "google_sign_in": google_sign_in_enabled(),
            "two_step_on": two_step.is_enabled(request.user),
            "backup_codes_left": two_step.backup_codes_left(request.user),
            "email_verified": email_verified(request.user),
        },
    )


def _change_username(request):
    """A rename: at most 3 a day (spec 3.2 rule 6). Returns a redirect when it
    worked, else the bound form with its errors."""
    form = UsernameChangeForm(request.POST, instance=request.user)
    if not renames_left(request.user):
        form.is_valid()
        form.add_error(
            "username",
            "You've changed your username 3 times today. Try again tomorrow.",
        )
        return form
    if form.is_valid():
        try:
            rename_user(request.user, form.cleaned_data["username"])
        except IntegrityError:
            # Someone took the same name at the same moment (unique index).
            request.user.refresh_from_db(fields=["username"])
            form.add_error("username", USERNAME_TAKEN_MESSAGE)
            return form
        messages.success(request, "Your username has been updated.")
        return redirect("accounts:profile")
    request.user.refresh_from_db(fields=["username"])
    return form


def _change_password(request, PasswordForm):
    """A password change: 5 tries per 15 minutes per account and 20 an hour per
    address (H-LIMITS-04). A wrong current password also counts toward the sign-in
    lockout. Returns a redirect when it worked, a 429, or the bound form."""
    allowed = ratelimit.allow(
        request,
        "profile_password",
        ratelimit.RATE_LIMITS["profile_password"].limit,
        ratelimit.RATE_LIMITS["profile_password"].window,
        key="user",
    ) and ratelimit.allow(
        request,
        "profile_password_ip",
        ratelimit.RATE_LIMITS["profile_password_ip"].limit,
        ratelimit.RATE_LIMITS["profile_password_ip"].window,
        key="ip",
    )
    if not allowed:
        return ratelimit.too_many_requests(request, scope="profile_password")
    had_password = request.user.has_usable_password()
    form = PasswordForm(request.user, request.POST)
    if form.is_valid():
        user = form.save()
        update_session_auth_hash(request, user)
        revoked = password_changed(
            user,
            had_password=had_password,
            keep_session_key=request.session.session_key,
        )
        seclog.event(
            "password_changed",
            request=request,
            user=user,
            outcome="changed",
            google_links_revoked=bool(revoked),
        )
        messages.success(request, "Your password has been updated.")
        if revoked:
            messages.info(
                request,
                "For your safety, Google sign-in is off until you connect Google"
                " again below.",
            )
        return redirect("accounts:profile")
    if had_password and "old_password" in form.errors:
        user_login_failed.send(
            sender=__name__,
            credentials={"username": request.user.get_username()},
            request=request,
        )
    return form


@login_required
@require_POST
def set_palette(request, workspace_id):
    """A parent picks the paint deck their family's schedule is drawn in."""
    workspace = get_object_or_404(
        family_workspaces(request.user, caregivers_only=True), pk=workspace_id
    )
    form = PaletteForm(request.POST)
    if not form.is_valid():
        return HttpResponseBadRequest(
            "Choose Saturday market, Morning garden or Crayon box."
        )
    palette = form.cleaned_data["palette"]
    if workspace.palette != palette:
        workspace.palette = palette
        workspace.save(update_fields=["palette"])
    return _back_to_page(request)


@login_required
@require_POST
def set_my_palette(request, workspace_id):
    """A kid picks one of the family presets for their own screens; everyone else keeps
    the family's.
    """
    kid = get_object_or_404(
        Membership,
        workspace_id=workspace_id,
        user=request.user,
        role=Membership.Role.KID,
        accepted_at__isnull=False,
    )
    form = PaletteForm(request.POST)
    if not form.is_valid():
        return HttpResponseBadRequest(
            "Choose Saturday market, Morning garden or Crayon box."
        )
    palette = form.cleaned_data["palette"]
    if kid.palette != palette:
        kid.palette = palette
        kid.save(update_fields=["palette"])
    return _back_to_page(request)


def _back_to_page(request):
    return redirect(
        Params(request.POST, request).next_url(
            "next", default=reverse("accounts:dashboard")
        )
    )


@login_required
@require_http_methods(["GET", "POST"])
def family_home(request, workspace_id):
    """A parent sets (or clears) the family's home, where "from home" trips start.

    Kids use it for their leave-by times but never see the address.
    """
    workspace = get_object_or_404(
        family_workspaces(request.user, caregivers_only=True), pk=workspace_id
    )
    initial = {
        "location": workspace.home_location,
        "latitude": workspace.home_latitude,
        "longitude": workspace.home_longitude,
    }
    if (
        request.method == "POST"
        and Params(request.POST).choice("action", {"clear", "save"}) == "clear"
    ):
        workspace.home_location = ""
        workspace.home_latitude = workspace.home_longitude = None
        workspace.save(
            update_fields=["home_location", "home_latitude", "home_longitude"]
        )
        messages.success(request, "Family home removed.")
        return redirect("accounts:family_home", workspace_id=workspace.pk)
    form = FamilyHomeForm(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        workspace.home_location = form.cleaned_data["location"].strip()
        workspace.home_latitude = form.cleaned_data["latitude"]
        workspace.home_longitude = form.cleaned_data["longitude"]
        workspace.save(
            update_fields=["home_location", "home_latitude", "home_longitude"]
        )
        messages.success(request, "Family home saved. Trips can now start from home.")
        # Back to the Family page, which only the primary admin has.
        if workspace.primary_admin_id == request.user.pk:
            return redirect("accounts:workspace_detail", workspace_id=workspace.pk)
        return redirect("accounts:dashboard")
    return render(
        request,
        "accounts/family_home.html",
        {"workspace": workspace, "form": form},
    )


class SignOutView(auth_views.LogoutView):
    """Signing out stays a POST (another site can't sign people out). Opening the
    address directly, from a bookmark or an old link, asks first instead of a bare
    405 page."""

    http_method_names = ["get", "post", "options"]

    def get(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect("accounts:login")
        return render(request, "accounts/sign_out.html")
