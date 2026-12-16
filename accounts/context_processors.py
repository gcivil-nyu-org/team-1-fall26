"""Navigation data for the app shell (top bar and phone tab bar) on every page."""

from django.urls import reverse
from django.utils.functional import SimpleLazyObject

from calendars.context import google_calendar_context
from events.access import family_workspaces
from events.forms import EventScheduleForm
from events.timeline import editable_members, family_members

from .models import Membership, Workspace
from .services import (
    can_create_workspace,
    get_active_family_context,
    user_workspaces,
)


def _shell(request):
    user = request.user
    family = get_active_family_context(request)
    workspace = family["workspace"] if family else None
    workspaces = [
        {
            **entry,
            "is_current": bool(workspace and entry["workspace"].pk == workspace.pk),
        }
        for entry in user_workspaces(user)
    ]
    current_entry = next(
        (entry for entry in workspaces if entry["is_current"]),
        None,
    )
    me = None
    color_members = []
    if workspace:
        members = family_members([workspace])
        me = next((member for member in members if member["user"].pk == user.pk), None)
        # Individual colors in the Colors menu, on every page.
        color_members = editable_members(user, workspace, members)
    is_parent = (
        bool(workspace)
        and family_workspaces(user, caregivers_only=True)
        .filter(pk=workspace.pk)
        .exists()
    )
    palette = workspace.palette if workspace else Workspace.Palette.PRIMARIES
    palette_url, palette_title = None, "Overall colors"
    if is_parent:
        palette_url = reverse("accounts:set_palette", args=[workspace.pk])
    elif workspace:
        # Kids choose from the same presets, but only for their own screens.
        kid = (
            Membership.objects.filter(
                workspace=workspace,
                user=user,
                role=Membership.Role.KID,
                accepted_at__isnull=False,
            )
            .only("palette")
            .first()
        )
        if kid:
            palette = kid.palette or palette
            palette_url, palette_title = (
                reverse("accounts:set_my_palette", args=[workspace.pk]),
                "My colors",
            )
    allow_new_workspace = can_create_workspace(user)
    return {
        "workspace": workspace,
        "workspaces": workspaces,
        "current_workspace_role": current_entry["role_label"] if current_entry else "",
        "can_create_workspace": allow_new_workspace,
        "create_workspace_url": (
            reverse("accounts:create_workspace") if allow_new_workspace else None
        ),
        "switch_workspace_url": reverse("accounts:switch_workspace"),
        "me": me,
        "week_url": reverse("accounts:dashboard"),
        # The header's date and time zone picker opens this schedule from any page.
        "schedule_url": (
            reverse("events:workspace_list", args=[workspace.pk])
            if workspace
            else reverse("events:list")
        ),
        "schedule_form": EventScheduleForm(
            initial={"view": "day"}, auto_id="date_menu_%s"
        ),
        "day_url": (
            (
                reverse("events:workspace_list", args=[workspace.pk])
                if workspace
                else reverse("events:list")
            )
            + "?view=day"
        ),
        # Straight into the family's thread; the chat home lists every family the user
        # is in.
        "chat_url": (
            reverse("chat:workspace_chat", args=[workspace.pk])
            if workspace
            else reverse("chat:home")
        ),
        "checklists_url": (
            reverse("checklists:list", args=[workspace.pk]) if workspace else None
        ),
        # Only the primary admin has a Family page today; everyone else sees the others
        # on the week, so they get no Family tab rather than a second Calendar (#224).
        "family_url": (
            reverse("accounts:workspace_detail", args=[workspace.pk])
            if family and family["is_primary_admin"]
            else None
        ),
        # Everyone in the family can add a plan, kids too.
        "add_event_url": (
            reverse("events:workspace_create", args=[workspace.pk])
            if workspace
            else None
        ),
        "palette": palette,
        # Parents choose the family's deck; a kid's choice repaints only what they see.
        "palette_url": palette_url,
        "palette_title": palette_title,
        "palettes": Workspace.Palette.choices,
        "color_members": color_members,
        "color_workspace": workspace if color_members else None,
        # Switch (or connect) the Google Calendar account from the account menu.
        **google_calendar_context(user, workspace),
    }


def shell(request):
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated:
        return {"shell": None}
    # Lazy: pages that don't draw the shell (sign-in, health checks) never run these
    # queries.
    return {"shell": SimpleLazyObject(lambda: _shell(request))}
