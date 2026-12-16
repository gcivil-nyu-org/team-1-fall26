import hashlib
import logging
import secrets
import unicodedata
import uuid
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.core import signing
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.mail import EmailMessage, send_mail
from django.db import IntegrityError, transaction
from django.db.models import Count, F, Q
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from calendars import google
from chat.registry import revoke_user_sockets
from checklists.models import Checklist
from events.models import Event

from syncmily import limits, ratelimit
from syncmily.safety import (
    enforce_quota,
    username_from_email,
    username_validators,
    is_reserved_username,
)

from .models import (
    EmailAddress,
    GoogleIdentity,
    MemberColor,
    Membership,
    UsernameHistory,
    Workspace,
)

logger = logging.getLogger(__name__)


# Temporary until members can pick their own password at sign-up.
INVITE_SALT = "accounts.invite"
INVITE_MAX_AGE = 7 * 24 * 60 * 60
# Invites and resends a primary admin can send, so the form can't be used to mail
# strangers in bulk (hardening spec 3.3 and 4.4). Accounts under a day old get fewer,
# and one address gets at most one invite a day from all families together.
INVITES_PER_HOUR = limits.RATES["invite_hour"].limit
INVITES_PER_DAY = limits.RATES["invite_day"].limit
INVITES_PER_DAY_NEW_ACCOUNT = limits.RATES["invite_new_account"].limit
NEW_ACCOUNT_AGE = timedelta(hours=24)
# Pending invites, and the placeholder accounts behind them, go after this long.
PENDING_INVITE_LIFETIME = timedelta(days=14)

# Email confirmation links (spec 3.4).
VERIFY_EMAIL_SALT = "accounts.verify-email"
VERIFY_EMAIL_MAX_AGE = 24 * 60 * 60

# Sign-in failures for one username from any address before password sign-in pauses
# for that account (finding bruteforce-per-username-ip). Axes still locks each
# (username, IP) pair after 5.
ACCOUNT_FAILURES_PER_HOUR = 20
ACCOUNT_LOCK_SECONDS = 15 * 60

# Renames (spec 3.2 rule 6): a name someone gave up stays blocked this long.
RELEASED_USERNAME_HOLD = timedelta(days=30)

USERNAME_PREFIXES = {
    Membership.Role.PARENT: ("Parent", 2),  # Parent1 is the primary admin.
    Membership.Role.KID: ("Kid", 1),
}


def next_member_username(role):
    """
    Return the first free username for a role, e.g. Parent2 or Kid3.
    Usernames are global, so numbering continues across workspaces.
    """
    prefix, number = USERNAME_PREFIXES[role]
    taken = {
        username.lower()
        for username in (
            get_user_model()
            .objects.filter(
                username__istartswith=prefix,
            )
            .values_list("username", flat=True)
        )
    }

    while f"{prefix}{number}".lower() in taken:
        number += 1

    return f"{prefix}{number}"


def new_invite_nonce():
    return secrets.token_urlsafe(16)[:22]


class InviteRefused(Exception):
    """This address can't be invited to this family. The message is for the admin."""


def is_unused_placeholder(user):
    """True for the inactive account an invite made, before anyone has used it."""
    return (
        not user.is_active
        and not user.has_usable_password()
        and user.last_login is None
    )


def _account_for_invite(email, role):
    """The account an invite belongs to: the one that holds the address, or else a new
    placeholder with no password. One address never gets a second account."""
    User = get_user_model()
    holder = (
        User.objects.select_for_update().filter(email__iexact=email).first()
        if email
        else None
    )
    if holder is None:
        user = User(username=next_member_username(role), email=email, is_active=False)
        user.set_unusable_password()
        user.save()
        return user
    # Someone switched this account off on purpose; an invite must not revive it.
    if not holder.is_active and not is_unused_placeholder(holder):
        raise InviteRefused(ADDRESS_UNAVAILABLE_MESSAGE)
    return holder


def invite_member(*, workspace, invited_by, email, role, attempts=3):
    """
    Invite someone to a family. An address that already has an account gets a pending
    membership on that account; any other gets an inactive placeholder account, with
    no password until its owner opens the link and chooses one. Nobody is in the
    family until they accept (accept_invitation).

    The members page checks the invite limits and the family size first
    (invite_refusal, create_invite); this only creates the rows. Raises
    InviteRefused when the person is already in the family or already invited.
    """
    if workspace.primary_admin_id != invited_by.pk:
        raise PermissionError("Only the primary admin can invite members.")

    for attempt in range(attempts):
        try:
            with transaction.atomic():
                user = _account_for_invite(email, role)
                refusal = existing_member_refusal(workspace, user)
                if refusal:
                    raise InviteRefused(refusal)
                membership = Membership.objects.create(
                    workspace=workspace,
                    user=user,
                    role=role,
                    invited_by=invited_by,
                    invite_nonce=new_invite_nonce(),
                )
            record_invite_send(invited_by)
            return membership
        except IntegrityError:
            # Another invite took the same username or address first; look again.
            if attempt == attempts - 1:
                raise


def existing_member_refusal(workspace, user):
    """Why this account can't be invited to this family again, or None."""
    if user.pk == workspace.primary_admin_id:
        return ALREADY_MEMBER_MESSAGE
    membership = Membership.objects.filter(workspace=workspace, user=user).first()
    if membership is None:
        return None
    return ALREADY_INVITED_MESSAGE if membership.is_pending else ALREADY_MEMBER_MESSAGE


def remove_member(*, workspace, removed_by, membership_id):
    """
    Take someone out of this family, or cancel their invite. Returns a name for the
    message, or None when there was nobody to remove (already gone, or not in this
    workspace).

    Only this family changes: the person keeps their account and every other family.
    The one account that goes is an invite's placeholder that nobody ever used.
    """
    if workspace.primary_admin_id != removed_by.pk:
        raise PermissionError("Only the primary admin can remove members.")

    with transaction.atomic():
        membership = (
            Membership.objects.select_for_update()
            .select_related("user")
            .filter(workspace=workspace, pk=membership_id)
            .first()
        )
        if membership is None:
            return None
        user = membership.user
        if user.pk in (workspace.primary_admin_id, removed_by.pk):
            raise PermissionError("The primary admin can't be removed.")
        name = member_label(membership)
        removed_id = user.pk
        _detach_member(workspace, membership)
        if _placeholder_can_go(user):
            user.delete()

    logger.info(
        "Member %s removed from workspace %s by %s",
        removed_id,
        workspace.pk,
        removed_by.pk,
    )
    return name


def can_leave_workspace(user, workspace):
    """Members may leave on their own. The primary admin can't (the family would have
    nobody to run it), and neither can a kid, whose parents manage the family."""
    return workspace.primary_admin_id != user.pk and not is_kid_account(user)


def leave_workspace(*, workspace, user):
    """Leave one family; the account and its other families stay as they are. Returns
    False when the person was not a member."""
    if not can_leave_workspace(user, workspace):
        raise PermissionError(
            "The primary admin can't leave their workspace."
            if workspace.primary_admin_id == user.pk
            else "Ask a parent to take you out of the workspace."
        )
    with transaction.atomic():
        membership = (
            Membership.objects.select_for_update()
            .filter(workspace=workspace, user=user, accepted_at__isnull=False)
            .first()
        )
        if membership is None:
            return False
        _detach_member(workspace, membership)
    logger.info("Member %s left workspace %s", user.pk, workspace.pk)
    return True


def _detach_member(workspace, membership):
    """Delete a membership and settle what it leaves in this family. Runs inside the
    caller's transaction.

    Plans and checklists they made stay with the family, handed to the primary
    admin. Events copied in from their own Google Calendar, and their chat messages,
    colour and calendar connection here, are deleted.
    """
    from chat.models import ChatMessage
    from events.models import TripStart

    user = membership.user
    admin_id = workspace.primary_admin_id
    tokens = []
    for connection in user.calendar_connections.filter(workspace=workspace).defer(
        "access_token", "refresh_token"
    ):
        try:
            tokens.append(connection.refresh_token or connection.access_token)
        except ImproperlyConfigured:  # a token we can't read can't be revoked
            continue
    Event.objects.filter(
        workspace=workspace, created_by=user, source=Event.Source.GOOGLE
    ).delete()
    conn_qs = user.calendar_connections.filter(workspace=workspace)
    Event.objects.filter(calendar_connection__in=conn_qs).delete()
    conn_qs._raw_delete(conn_qs.db)
    # A plan only this person was part of would read as a whole-family plan once
    # they are gone. Mark it, so kids never see it (parents still do).
    only_this_person = (
        Event.objects.filter(
            workspace=workspace,
            pk__in=Event.participants.through.objects.filter(
                user=user, event__workspace=workspace
            ).values("event_id"),
        )
        .annotate(people=Count("participants"))
        .filter(people=1)
        .values("pk")
    )
    Event.objects.filter(pk__in=only_this_person).update(
        private_after_removal=True, version=F("version") + 1
    )
    Event.participants.through.objects.filter(
        user=user, event__workspace=workspace
    ).delete()
    # They can't drive for a family they are no longer in.
    for leg in ("dropoff_driver", "pickup_driver"):
        Event.objects.filter(workspace=workspace, **{leg: user}).update(
            **{leg: None}, version=F("version") + 1
        )
    Event.objects.filter(workspace=workspace, created_by=user).update(
        created_by_id=admin_id, version=F("version") + 1
    )
    Checklist.objects.filter(workspace=workspace, created_by=user).update(
        created_by_id=admin_id, version=F("version") + 1
    )
    Membership.objects.filter(workspace=workspace, invited_by=user).update(
        invited_by_id=admin_id
    )
    MemberColor.objects.filter(workspace=workspace, user=user).delete()
    TripStart.objects.filter(event__workspace=workspace, user=user).delete()
    ChatMessage.objects.filter(workspace=workspace, sender=user).delete()
    membership.delete()
    for token in filter(None, tokens):
        transaction.on_commit(lambda token=token: google.revoke(token))
    # Close their open chat sockets here with 4403 once the removal is final.
    user_id = user.pk
    transaction.on_commit(
        lambda: revoke_user_sockets(user_id, workspace_id=workspace.pk)
    )


def member_label(membership):
    """What to call someone on the admin's pages. Until an invite is accepted that is
    the address the admin typed: the username would tell them whether the address has
    an account, and whose."""
    user = membership.user
    if membership.is_pending and user.email:
        return user.email
    return (user.first_name or "").strip() or user.get_username()


def make_invite_token(membership, *, emailed=False):
    """A signed link token. "sent" and "nonce" tie it to the latest invite: a resend
    moves both, so every earlier link stops working, even a resend inside the same
    second.

    A link in an email also names the address it went to. Whoever opens that link
    reads that mailbox, which the link an admin copies from the page can't show.
    """
    data = {
        "membership": membership.pk,
        "sent": invite_stamp(membership),
        "nonce": membership.invite_nonce,
    }
    if emailed:
        data["email"] = email_ident(membership.user.email)
    return signing.dumps(data, salt=INVITE_SALT)


def invite_stamp(membership):
    return int(membership.invited_at.timestamp())


def invite_url(request, membership, *, emailed=False):
    return request.build_absolute_uri(
        reverse(
            "accounts:accept_invite",
            kwargs={"token": make_invite_token(membership, emailed=emailed)},
        )
    )


def invite_expired(membership):
    """True when a pending invite's link is too old to use; a resend renews it."""
    age = timezone.now() - membership.invited_at
    return membership.is_pending and age > timedelta(seconds=INVITE_MAX_AGE)


def pending_members(workspace):
    """A family's pending invites for the admin's pages, marked when expired."""
    pending = list(
        workspace.memberships.filter(accepted_at__isnull=True)
        .exclude(user_id=workspace.primary_admin_id)
        .select_related("user")
    )
    for membership in pending:
        membership.expired = invite_expired(membership)
        membership.label = member_label(membership)
    return pending


def pending_invitations(user):
    """Invites waiting for this signed-in person. Only an account that proved its
    address sees them, since the address is all an invite names."""
    if not user.email or not email_verified(user):
        return []
    rows = Membership.objects.filter(
        user=user,
        accepted_at__isnull=True,
        invited_at__gte=timezone.now() - timedelta(seconds=INVITE_MAX_AGE),
    ).select_related("workspace", "invited_by")
    return [{"membership": row, "token": make_invite_token(row)} for row in rows]


# --- Invite limits (spec 3.3, 4.4) ---------------------------------------------------

INVITES_HOUR_MESSAGE = (
    "You've sent a lot of invites in the last hour. Try again a little later."
)
INVITES_DAY_MESSAGE = "You've sent a lot of invites today. Try again tomorrow."
INVITES_NEW_ACCOUNT_MESSAGE = (
    "You've sent a lot of invites for a new account. New accounts can send "
    f"{INVITES_PER_DAY_NEW_ACCOUNT} a day, so try again tomorrow."
)
INVITES_RECIPIENT_MESSAGE = (
    "That address already got an invite today, and a lot of invites to one address "
    "look like spam. Copy the invite link below and send it yourself."
)
UNVERIFIED_INVITER_MESSAGE = (
    "Confirm your email address before you invite anyone. Use the link we emailed "
    "you, or send a new one from your profile."
)
ADDRESS_UNAVAILABLE_MESSAGE = "This address can't be invited. Try another address."
ALREADY_MEMBER_MESSAGE = "Someone with this email is already in your workspace."
ALREADY_INVITED_MESSAGE = (
    "This person already has an invite waiting. Use Resend under Pending invites "
    "to send a new link."
)


class InviteRecipientLimited(Exception):
    """This address already got an invite in the last 24 hours."""


def _user_ident(user):
    return f"user:{user.pk}"


def email_ident(email):
    """Counter key for an address; a hash, so no address sits in the counter table."""
    digest = hashlib.sha256(email.strip().lower().encode()).hexdigest()
    return f"email:{digest}"


def _sent(user, scope):
    rate = ratelimit.RATE_LIMITS[scope]
    return ratelimit.get_count(scope, _user_ident(user), rate.window)


def record_invite_send(user):
    """Count one invite email against the caller's caps. Resends count too, so one
    invite can't be used to mail the same address in a loop. Invite limits are part
    of the product (they stop the form relaying mail), so they count even when
    RATELIMIT_ENABLED is off.
    """
    for scope in ("invite_hour", "invite_day", "invite_new_account"):
        ratelimit.record(scope, _user_ident(user), ratelimit.RATE_LIMITS[scope].window)


def is_new_account(user):
    return timezone.now() - user.date_joined < NEW_ACCOUNT_AGE


def invite_refusal(user):
    """Why this admin can't send another invite right now, or None.

    Checks the hourly cap, then the daily cap, then the smaller cap for accounts
    under a day old. The per-address cap applies when a mail is sent
    (send_invitation_email). Every message says "a lot of invites".
    """
    now = timezone.now()
    rows = Membership.objects.filter(invited_by=user)
    hour = max(
        rows.filter(invited_at__gte=now - timedelta(hours=1)).count(),
        _sent(user, "invite_hour"),
    )
    if hour >= INVITES_PER_HOUR:
        return INVITES_HOUR_MESSAGE
    day = max(
        rows.filter(invited_at__gte=now - timedelta(days=1)).count(),
        _sent(user, "invite_day"),
    )
    if day >= INVITES_PER_DAY:
        return INVITES_DAY_MESSAGE
    if is_new_account(user) and (
        _sent(user, "invite_new_account") >= INVITES_PER_DAY_NEW_ACCOUNT
    ):
        return INVITES_NEW_ACCOUNT_MESSAGE
    return None


def invites_left(user):
    """Kept for callers that only need a yes or no."""
    return 0 if invite_refusal(user) else 1


def create_invite(*, workspace, invited_by, email, role):
    """The members page's invite: checks the family size (12 people, pending invites
    included) under the family's row lock, then creates the invite. Raises
    QuotaExceeded when the family is full."""
    with transaction.atomic():
        enforce_quota(workspace, "members")
        return invite_member(
            workspace=workspace, invited_by=invited_by, email=email, role=role
        )


def reissue_invite(membership):
    """Start a fresh invite for a pending member; older links stop working."""
    Membership.objects.filter(pk=membership.pk).update(
        invited_at=timezone.now(), invite_nonce=new_invite_nonce()
    )
    record_invite_send(membership.invited_by)
    membership.refresh_from_db(fields=["invited_at", "invite_nonce"])
    return membership


def read_invite(token):
    """(membership, expired) for an invite token. The membership is None when the
    link can't be used; `expired` says it was real and only too old.

    membership.address_proven is True when the link came from the email we sent to
    the account's current address.
    """
    expired = False
    try:
        try:
            data = signing.loads(token, salt=INVITE_SALT, max_age=INVITE_MAX_AGE)
        except signing.SignatureExpired:
            data = signing.loads(token, salt=INVITE_SALT)
            expired = True
        membership_id = int(data["membership"])
        sent = int(data["sent"])
        nonce = str(data.get("nonce", ""))
    except (signing.BadSignature, KeyError, TypeError, ValueError, AttributeError):
        return None, False

    membership = (
        Membership.objects.select_related("user", "workspace", "invited_by")
        .filter(pk=membership_id)
        .first()
    )
    if (
        membership is None
        or invite_stamp(membership) != sent
        or nonce != membership.invite_nonce
    ):
        return None, False
    # The age counts from the invite, not from when a page last drew the link.
    if expired or invite_expired(membership):
        return None, True
    address = membership.user.email
    membership.address_proven = bool(address) and data.get("email") == email_ident(
        address
    )
    return membership, False


def get_membership_from_token(token):
    """
    Return the membership for an invite token, or None if the token is
    invalid or expired.
    """
    return read_invite(token)[0]


def send_invitation_email(request, membership):
    """
    Email the invite link. Raises OSError (including SMTPException) when the
    mail server refuses it, so callers only say "sent" after it was accepted, and
    InviteRecipientLimited when this address already got an invite in the last day.

    The subject and body are fixed text: no family name and no inviter name, so
    nobody can put their own words or links in a Syncmily email (spec 3.3, 9.13).
    The accept page shows the family and who invited them.
    """
    email = membership.user.email
    ident = email_ident(email)
    rate = ratelimit.RATE_LIMITS["invite_recipient"]
    if ratelimit.get_count("invite_recipient", ident, rate.window) >= rate.limit:
        raise InviteRecipientLimited(email)
    context = {
        "membership": membership,
        "accept_url": invite_url(request, membership, emailed=True),
        "has_account": membership.user.is_active,
    }
    send_mail(
        subject="You have been invited to a workspace on Syncmily",
        message=render_to_string("accounts/emails/invite.txt", context),
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=[email],
    )
    ratelimit.record("invite_recipient", ident, rate.window)


class InviteAlreadyUsed(Exception):
    """Someone confirmed this invite first."""


class InviteAddressUnproven(Exception):
    """The account must confirm its email address before it can take this invite."""


def accept_invitation(membership, set_password=None, *, user=None):
    """Accept an invite: for `user`, who is signed in to the invited account, or else
    by activating the placeholder account the invite made.

    The account and membership rows are locked and checked again, so two posts of one
    link can't both win (finding invite-accept-race). set_password (the accept form's
    save) runs under the same lock. Raises InviteAlreadyUsed when the invite was
    taken, cancelled or replaced, and InviteAddressUnproven when `user` never showed
    that the invited address is theirs.
    """
    proven = getattr(membership, "address_proven", False)
    with transaction.atomic():
        account = (
            get_user_model()
            .objects.select_for_update()
            .filter(pk=membership.user_id)
            .first()
        )
        locked = _lock_pending(membership)
        if user is not None:
            if user.pk != account.pk or not account.is_active:
                raise InviteAlreadyUsed(membership.pk)
            if not account.email or not (proven or email_verified(account)):
                raise InviteAddressUnproven(membership.pk)
            if proven:
                # The emailed link proves the address, like a confirmation link.
                EmailAddress.objects.filter(
                    user=account, verified_at__isnull=True
                ).update(email=account.email, verified_at=timezone.now(), sent_at=None)
        else:
            if set_password is not None:
                # Another family's invite may have activated the same account.
                if not is_unused_placeholder(account):
                    raise InviteAlreadyUsed(membership.pk)
                set_password()
                if account.email and not proven:
                    # An admin can copy this link, so it doesn't show who reads the
                    # mailbox. Until that is confirmed, the account can't take
                    # another family's invite to the same address.
                    start_email_verification(account)
            membership.user.is_active = True
            membership.user.save(update_fields=["is_active"])
        locked.accepted_at = timezone.now()
        locked.save(update_fields=["accepted_at"])
        membership.accepted_at = locked.accepted_at


def _lock_pending(membership):
    """The membership row, locked, if this invite can still be answered."""
    locked = (
        Membership.objects.select_for_update()
        .filter(
            pk=membership.pk,
            user_id=membership.user_id,
            accepted_at__isnull=True,
            invite_nonce=membership.invite_nonce,
        )
        .first()
    )
    if locked is None:
        raise InviteAlreadyUsed(membership.pk)
    return locked


def decline_invitation(membership, *, user):
    """Turn down an invite to an existing account. The admin can invite them again."""
    with transaction.atomic():
        locked = _lock_pending(membership)
        if locked.user_id != user.pk:
            raise InviteAlreadyUsed(membership.pk)
        locked.delete()


def _placeholder_can_go(user):
    """True when an invite's placeholder account has never been used (spec 10.1)."""
    from calendars.models import CalendarConnection
    from chat.models import ChatMessage

    return (
        is_unused_placeholder(user)
        and not Membership.objects.filter(user=user).exists()
        and not Membership.objects.filter(invited_by=user).exists()
        and not Workspace.objects.filter(primary_admin=user).exists()
        and not GoogleIdentity.objects.filter(user=user).exists()
        and not Event.objects.filter(created_by=user).exists()
        and not Checklist.objects.filter(created_by=user).exists()
        and not ChatMessage.objects.filter(sender=user).exists()
        and not CalendarConnection.objects.filter(user=user).exists()
    )


def purge_stale_invites(now=None):
    """Delete pending invites older than 14 days (spec 4.2, 10.1). A placeholder
    account goes too, but only when one locked transaction shows it was never used.
    Returns (invites removed, accounts removed). The nightly job calls this."""
    now = now or timezone.now()
    cutoff = now - PENDING_INVITE_LIFETIME
    User = get_user_model()
    invites = accounts = 0
    stale = Membership.objects.filter(accepted_at__isnull=True, invited_at__lt=cutoff)
    for pk in list(stale.values_list("pk", flat=True)):
        with transaction.atomic():
            membership = stale.select_for_update().filter(pk=pk).first()
            if membership is None:
                continue
            user = User.objects.select_for_update().get(pk=membership.user_id)
            membership.delete()
            invites += 1
            if _placeholder_can_go(user):
                user.delete()
                accounts += 1
    return invites, accounts


ACTIVE_WORKSPACE_SESSION_KEY = "active_workspace_id"


def is_kid_account(user):
    """True when the person is a kid in every family they are in (blocks creating and
    leaving families). Roles belong to a family, so someone who is a parent in one
    stays an adult when another adds them as a kid. Pending invites don't count."""
    if not getattr(user, "is_authenticated", False):
        return False
    roles = set(
        Membership.objects.filter(user=user, accepted_at__isnull=False).values_list(
            "role", flat=True
        )
    )
    return (
        roles == {Membership.Role.KID}
        and not Workspace.objects.filter(primary_admin=user).exists()
    )


def can_create_workspace(user):
    """Adult active accounts may create workspaces; child accounts cannot."""
    return (
        getattr(user, "is_authenticated", False)
        and getattr(user, "is_active", False)
        and not is_kid_account(user)
    )


def user_workspaces(user):
    """All workspaces this user belongs to, with their role in each."""
    if not getattr(user, "is_authenticated", False) or not getattr(
        user, "is_active", False
    ):
        return []
    workspaces = list(
        Workspace.objects.filter(
            Q(primary_admin=user)
            | Q(memberships__user=user, memberships__accepted_at__isnull=False)
        )
        .distinct()
        .order_by("created_at", "pk")
    )
    if not workspaces:
        return []
    roles_by_ws = dict(
        Membership.objects.filter(
            user=user,
            workspace__in=workspaces,
            accepted_at__isnull=False,
        ).values_list("workspace_id", "role")
    )
    entries = []
    for ws in workspaces:
        is_admin = ws.primary_admin_id == user.pk
        role = (
            Membership.Role.PARENT
            if is_admin
            else roles_by_ws.get(ws.pk, Membership.Role.KID)
        )
        if is_admin:
            role_label = "Primary admin"
        elif role == Membership.Role.PARENT:
            role_label = "Secondary admin"
        else:
            role_label = "Kid"
        entries.append(
            {
                "workspace": ws,
                "role": role,
                "is_primary_admin": is_admin,
                "role_label": role_label,
            }
        )
    is_kid = all(entry["role"] == Membership.Role.KID for entry in entries)
    for entry in entries:
        # The same rule as can_leave_workspace, without a query per family.
        entry["can_leave"] = not entry["is_primary_admin"] and not is_kid
    return entries


def _context_for_workspace(user, workspace):
    if workspace.primary_admin_id == user.pk:
        return {
            "workspace": workspace,
            "role": Membership.Role.PARENT,
            "is_primary_admin": True,
        }
    membership = (
        Membership.objects.filter(
            workspace=workspace,
            user=user,
            accepted_at__isnull=False,
        )
        .only("role")
        .first()
    )
    if membership is None:
        return None
    return {
        "workspace": workspace,
        "role": membership.role,
        "is_primary_admin": False,
    }


def get_family_context(user, workspace_id=None):
    """
    Work out which workspace a user is currently operating in and their role in it.
    Returns None if the user has no workspace yet.

    Only a confirmed membership (or primary_admin ownership) counts, like every
    other family gate (finding dashboard-ignores-accepted-at).
    """
    if not getattr(user, "is_authenticated", False) or not getattr(
        user, "is_active", False
    ):
        return None

    if workspace_id is not None:
        try:
            target_id = uuid.UUID(str(workspace_id))
        except (ValueError, TypeError, AttributeError):
            target_id = None
        if target_id is not None:
            workspace = (
                Workspace.objects.filter(pk=target_id)
                .filter(
                    Q(primary_admin=user)
                    | Q(
                        memberships__user=user,
                        memberships__accepted_at__isnull=False,
                    )
                )
                .distinct()
                .first()
            )
            if workspace is not None:
                return _context_for_workspace(user, workspace)

    # No family chosen yet: the one they have been in longest, so joining another
    # family never changes where someone lands after signing in.
    membership = (
        Membership.objects.select_related("workspace")
        .filter(user=user, accepted_at__isnull=False)
        .order_by("accepted_at", "pk")
        .first()
    )
    owned = (
        Workspace.objects.filter(primary_admin=user)
        .order_by("created_at", "pk")
        .first()
    )
    if membership and (owned is None or membership.accepted_at <= owned.created_at):
        is_admin = membership.workspace.primary_admin_id == user.pk
        return {
            "workspace": membership.workspace,
            "role": Membership.Role.PARENT if is_admin else membership.role,
            "is_primary_admin": is_admin,
        }
    if owned:
        return {
            "workspace": owned,
            "role": Membership.Role.PARENT,
            "is_primary_admin": True,
        }
    return None


def set_active_workspace(request, workspace):
    """Store the user's verified active workspace ID in the session."""
    if workspace is None:
        request.session.pop(ACTIVE_WORKSPACE_SESSION_KEY, None)
    else:
        request.session[ACTIVE_WORKSPACE_SESSION_KEY] = str(workspace.pk)


def get_active_family_context(request):
    """Return the active workspace context from session, validated against DB access."""
    user = getattr(request, "user", None)
    stored_id = request.session.get(ACTIVE_WORKSPACE_SESSION_KEY)
    family = get_family_context(user, workspace_id=stored_id)
    if stored_id is not None:
        resolved_id = str(family["workspace"].pk) if family else None
        if resolved_id != stored_id:
            if resolved_id is None:
                request.session.pop(ACTIVE_WORKSPACE_SESSION_KEY, None)
            else:
                request.session[ACTIVE_WORKSPACE_SESSION_KEY] = resolved_id
    return family


def sync_active_workspace(request, workspace):
    """Sync active workspace in session when a multi-workspace user opens one."""
    if workspace is None:
        return
    desired = str(workspace.pk)
    current = request.session.get(ACTIVE_WORKSPACE_SESSION_KEY)
    if current == desired:
        return
    if current is not None or len(user_workspaces(request.user)) > 1:
        request.session[ACTIVE_WORKSPACE_SESSION_KEY] = desired


# --- Usernames (spec 3.2) ------------------------------------------------------------


def family_usernames(user):
    """The other usernames in this person's family (members, pending invites and the
    primary admin), for the look-alike check."""
    if user is None or user.pk is None:
        return []
    workspace_ids = set(
        Membership.objects.filter(user=user, accepted_at__isnull=False).values_list(
            "workspace_id", flat=True
        )
    ) | set(Workspace.objects.filter(primary_admin=user).values_list("pk", flat=True))
    if not workspace_ids:
        return []
    # Someone with their own account isn't in the family until they accept, so their
    # username stays out of the "too close to" answer.
    names = set(
        Membership.objects.filter(workspace_id__in=workspace_ids)
        .exclude(accepted_at__isnull=True, user__is_active=True)
        .values_list("user__username", flat=True)
    ) | set(
        Workspace.objects.filter(pk__in=workspace_ids).values_list(
            "primary_admin__username", flat=True
        )
    )
    names.discard(user.username)
    return sorted(names)


USERNAME_TAKEN_MESSAGE = "That username is already taken."


def check_username(value, *, user=None, chosen=True):
    """Every rule for a username someone picks (spec 3.2): the text rules, then
    global case-insensitive uniqueness, then the family look-alike check, then
    names someone gave up in the last 30 days. Returns the normalized name."""
    name = username_validators(value)  # charset and reserved names
    others = get_user_model().objects.filter(username__iexact=name)
    if user is not None and user.pk is not None:
        others = others.exclude(pk=user.pk)
    if others.exists():
        raise ValidationError(USERNAME_TAKEN_MESSAGE, code="username_taken")
    username_validators(name, chosen=chosen, family_names=family_usernames(user))
    released = UsernameHistory.objects.filter(
        old__iexact=name, changed_at__gte=timezone.now() - RELEASED_USERNAME_HOLD
    )
    if user is not None and user.pk is not None:
        released = released.exclude(user=user)
    if released.exists():
        raise ValidationError(
            "That username was in use recently. Choose a different one.",
            code="username_released",
        )
    return name


def renames_left(user):
    rate = ratelimit.RATE_LIMITS["rename"]
    used = ratelimit.get_count("rename", _user_ident(user), rate.window)
    return max(rate.limit - used, 0)


def rename_user(user, new_name):
    """Save a new username and record it. Raises IntegrityError when someone took
    the name at the same moment (the unique index on lower(username))."""
    old = (
        get_user_model()
        .objects.filter(pk=user.pk)
        .values_list("username", flat=True)[0]
    )
    with transaction.atomic():
        user.username = new_name
        user.save(update_fields=["username"])
        if old != new_name:
            UsernameHistory.objects.create(
                user=user, old=old, new=new_name, changed_at=timezone.now()
            )
    rate = ratelimit.RATE_LIMITS["rename"]
    ratelimit.hit("rename", _user_ident(user), rate.limit, rate.window)
    return user


# --- Email ownership (spec 3.4) ------------------------------------------------------


def email_verified(user):
    """True unless this account signed up with the form and has not used its link
    yet. Accounts without an EmailAddress row count as verified (see the model)."""
    row = EmailAddress.objects.filter(user=user).first()
    return row is None or row.verified_at is not None


def start_email_verification(user):
    """A new form sign-up: record the address as unverified, with a fresh link."""
    row, _ = EmailAddress.objects.update_or_create(
        user=user,
        defaults={"email": user.email, "verified_at": None, "sent_at": timezone.now()},
    )
    return row


def renew_email_verification(user):
    """Send a new link (the old ones stop working). Returns the row, or None when
    there is nothing to confirm."""
    row = EmailAddress.objects.filter(user=user, verified_at__isnull=True).first()
    if row is None or not user.email:
        return None
    row.email = user.email
    row.sent_at = timezone.now()
    row.save(update_fields=["email", "sent_at"])
    return row


def email_verification_token(row):
    return signing.dumps(
        {"user": row.user_id, "sent": row.sent_at.isoformat()}, salt=VERIFY_EMAIL_SALT
    )


def email_verification_url(request, row):
    return request.build_absolute_uri(
        reverse(
            "accounts:verify_email", kwargs={"token": email_verification_token(row)}
        )
    )


def verification_message(request, row):
    body = render_to_string(
        "accounts/emails/verify_email.txt",
        {"user": row.user, "verify_url": email_verification_url(request, row)},
    )
    return EmailMessage(
        "Confirm your email address for Syncmily",
        body,
        settings.DEFAULT_FROM_EMAIL,
        [row.email],
    )


def email_row_for_token(token):
    """The unverified row a confirmation link belongs to, or None when the link is
    broken, older than 24 hours, already used or replaced by a newer one."""
    try:
        data = signing.loads(
            token, salt=VERIFY_EMAIL_SALT, max_age=VERIFY_EMAIL_MAX_AGE
        )
        user_id = int(data["user"])
        sent = str(data["sent"])
    except (signing.BadSignature, KeyError, TypeError, ValueError, AttributeError):
        return None
    row = (
        EmailAddress.objects.select_related("user")
        .filter(user_id=user_id, verified_at__isnull=True, sent_at__isnull=False)
        .first()
    )
    if (
        row is None
        or row.sent_at.isoformat() != sent
        or row.email.lower() != row.user.email.lower()
    ):
        return None
    return row


def confirm_email(token):
    """Use a confirmation link once. Returns the user, or None."""
    row = email_row_for_token(token)
    if row is None:
        return None
    with transaction.atomic():
        locked = (
            EmailAddress.objects.select_for_update()
            .filter(pk=row.pk, verified_at__isnull=True, sent_at=row.sent_at)
            .first()
        )
        if locked is None:
            return None
        locked.verified_at = timezone.now()
        locked.sent_at = None
        locked.save(update_fields=["verified_at", "sent_at"])
    return row.user


def purge_email_confirmations(now=None):
    """Nightly clean-up of confirmation records (spec 4.5). Returns
    (expired links cleared, used records removed).

    An unverified row whose link is older than 24 hours forgets the link time, so
    the owner asks for a new link. A verified row with no notice waiting is removed:
    an account without a row counts as verified, so nothing changes for its owner.
    """
    now = now or timezone.now()
    expired = EmailAddress.objects.filter(
        verified_at__isnull=True,
        sent_at__lt=now - timedelta(seconds=VERIFY_EMAIL_MAX_AGE),
    ).update(sent_at=None)
    used, _ = EmailAddress.objects.filter(
        verified_at__isnull=False, released_at__isnull=True
    ).delete()
    return expired, used


def _holds_proven_address(user):
    """Whether this account's claim on its address blocks someone else's proof.

    An unverified sign-up and an unused invite placeholder do not: neither has shown
    it owns the address (spec 3.4, findings AUTH-05 and AUTH-07)."""
    return email_verified(user) and not is_unused_placeholder(user)


def release_address(user):
    """Take the email off an account that never proved it. Its owner sees a notice
    at the next sign-in when it was a sign-up (spec 3.4)."""
    get_user_model().objects.filter(pk=user.pk).update(email="")
    EmailAddress.objects.filter(user=user).update(
        email="", sent_at=None, released_at=timezone.now()
    )


def take_released_notice(user):
    """True once after a Google sign-in took this account's unproven address."""
    return bool(
        EmailAddress.objects.filter(user=user, released_at__isnull=False).update(
            released_at=None
        )
    )


# --- Google sign-in ------------------------------------------------------------------


class GoogleEmailInUse(Exception):
    """Another Syncmily account already uses this Google account's email."""


class GoogleLinkRevoked(Exception):
    """This Google account's link was cut when the password changed."""


def available_username(email):
    """A free, valid username from the start of an email address, e.g. maya or maya2.

    The base follows the username rules (spec 10.1). A reserved base such as "admin"
    or "parent2" gets "_" and a number, since "parent22" would still be reserved.
    """
    base = username_from_email(email)
    reserved = is_reserved_username(base)
    taken = {
        username.lower()
        for username in (
            get_user_model()
            .objects.filter(username__istartswith=base)
            .values_list("username", flat=True)
        )
    }

    def candidates():
        if not reserved:
            yield base
        separator = "_" if reserved else ""
        number = 2
        while True:
            yield f"{base}{separator}{number}"
            number += 1

    for candidate in candidates():
        if candidate.lower() not in taken and not is_reserved_username(candidate):
            return candidate


def user_for_google_account(subject, email):
    """
    Return the account linked to this Google account, creating one on first
    sign-in. Never attaches Google to an existing password account with the
    same email: whoever created that account may not own the address.

    The caller has checked that Google verified the address. That proof beats a
    sign-up that never confirmed the address and an unused invite: those accounts
    lose the address and the Google account gets it (spec 3.4), along with the
    invites sent to that address. Their links keep working for the new account.
    """
    identity = (
        GoogleIdentity.objects.select_related("user").filter(subject=subject).first()
    )
    if identity:
        if identity.revoked_at is not None:
            raise GoogleLinkRevoked(email)
        return identity.user

    User = get_user_model()
    address = email.strip().lower()
    with transaction.atomic():
        holders = list(User.objects.select_for_update().filter(email__iexact=address))
        if any(_holds_proven_address(holder) for holder in holders):
            raise GoogleEmailInUse(email)
        for holder in holders:
            release_address(holder)
        # The username keeps the letter case the person uses (Sam.Lee).
        user = User(username=available_username(email), email=address)
        user.set_unusable_password()
        user.save()
        GoogleIdentity.objects.create(
            user=user, subject=subject, email=address, came_with_account=True
        )
        Membership.objects.filter(user__in=holders, accepted_at__isnull=True).update(
            user=user
        )
        for holder in holders:
            if _placeholder_can_go(holder):
                holder.delete()
    return user


class GoogleAccountTaken(Exception):
    """This Google account already signs in to a different Syncmily account."""


def connect_google_account(user, subject, email):
    """Let a signed-in user sign in with this Google account from now on."""
    other = GoogleIdentity.objects.filter(subject=subject).exclude(user=user).exists()
    if other:
        raise GoogleAccountTaken(email)
    current = GoogleIdentity.objects.filter(user=user).first()
    kept = bool(current and current.subject == subject and current.came_with_account)
    GoogleIdentity.objects.update_or_create(
        user=user,
        defaults={
            "subject": subject,
            "email": email.lower(),
            "revoked_at": None,
            "came_with_account": kept,
        },
    )


# --- Passwords and sessions ----------------------------------------------------------


def end_user_sessions(user, keep_session_key=None):
    """Sign this user out everywhere except the given session."""
    stale = [
        session.session_key
        for session in Session.objects.filter(expire_date__gt=timezone.now()).exclude(
            session_key=keep_session_key
        )
        if str(session.get_decoded().get("_auth_user_id")) == str(user.pk)
    ]
    Session.objects.filter(session_key__in=stale).delete()


def revoke_google_links(user, *, linked_later_only):
    query = GoogleIdentity.objects.filter(user=user, revoked_at__isnull=True)
    if linked_later_only:
        query = query.filter(came_with_account=False)
    return query.update(revoked_at=timezone.now())


def password_changed(user, *, had_password, keep_session_key=None):
    """A password changed on the profile page. When it replaced a real password, a
    Google account linked after sign-up stops working (a stolen session could have
    linked it), and other sessions end. A first password on a Google-only account
    keeps its link. Returns how many links were cut."""
    revoked = revoke_google_links(user, linked_later_only=True) if had_password else 0
    end_user_sessions(user, keep_session_key)
    return revoked


def password_reset_completed(user, *, had_password):
    """The emailed reset link proves the address (finding AUTH-05). Confirm it; when
    the account had never confirmed it, drop every Google link and two-step device
    added before this proof. Other sessions end either way."""
    from django_otp.plugins.otp_static.models import StaticDevice
    from django_otp.plugins.otp_totp.models import TOTPDevice

    row = EmailAddress.objects.filter(user=user).first()
    if row is not None and row.verified_at is None:
        revoked = revoke_google_links(user, linked_later_only=False)
        TOTPDevice.objects.filter(user=user).delete()
        StaticDevice.objects.filter(user=user).delete()
        EmailAddress.objects.filter(pk=row.pk).update(
            email=user.email, verified_at=timezone.now(), sent_at=None
        )
    else:
        revoked = (
            revoke_google_links(user, linked_later_only=True) if had_password else 0
        )
    end_user_sessions(user)
    return revoked


# --- Sign-in throttle per account ----------------------------------------------------


def _sign_in_ident(username):
    name = unicodedata.normalize("NFKC", str(username or ""))[:150].casefold()
    return f"username:{name}"


def note_failed_sign_in(username):
    """Count a wrong password for this username from any address. At 20 in an hour,
    password sign-in pauses for this account for 15 minutes (reset stays open).
    This holds even when RATELIMIT_ENABLED is off, like the axes lockout."""
    ident = _sign_in_ident(username)
    count = ratelimit.record(
        "login_account", ident, ratelimit.RATE_LIMITS["login_account"].window
    )
    if count >= ACCOUNT_FAILURES_PER_HOUR:
        ratelimit.set_count("login_account_lock", ident, ACCOUNT_LOCK_SECONDS, 1)


def sign_in_paused(username):
    return (
        ratelimit.get_count(
            "login_account_lock", _sign_in_ident(username), ACCOUNT_LOCK_SECONDS
        )
        > 0
    )


# --- Neutral sign-up (spec 10.2) -----------------------------------------------------


def signup_conflict(username, email):
    """Why a sign-up can't create an account, without telling the visitor:
    ("account", holder) when the address belongs to an account, ("invite",
    membership) when a pending invite holds it, ("username", None) when only the
    username is taken, or (None, None)."""
    User = get_user_model()
    holder = User.objects.filter(email__iexact=email).first()
    if holder is not None:
        membership = (
            Membership.objects.select_related("user")
            .filter(user=holder, accepted_at__isnull=True)
            .first()
        )
        if membership is not None and not holder.is_active:
            return "invite", membership
        return "account", holder
    if User.objects.filter(username__iexact=username).exists():
        return "username", None
    return None, None


def signup_notice(request, kind, email, subject_obj, username):
    """The email the address owner gets instead of a page that names the cause.
    Returns None when this address already got 3 such emails in the last hour."""
    rate = ratelimit.RATE_LIMITS["signup_notice"]
    if not ratelimit.hit("signup_notice", email_ident(email), rate.limit, rate.window):
        return None
    context = {
        "kind": kind,
        "username": username,
        "login_url": request.build_absolute_uri(reverse("accounts:login")),
        "reset_url": request.build_absolute_uri(reverse("accounts:password_reset")),
        "signup_url": request.build_absolute_uri(reverse("accounts:signup")),
    }
    if kind == "account":
        context["account_username"] = subject_obj.username
    elif kind == "invite":
        context["accept_url"] = invite_url(request, subject_obj, emailed=True)
    body = render_to_string("accounts/emails/signup_notice.txt", context)
    return EmailMessage(
        "About your Syncmily sign-up", body, settings.DEFAULT_FROM_EMAIL, [email]
    )
