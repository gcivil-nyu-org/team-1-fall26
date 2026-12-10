from django.contrib.auth.decorators import login_required
from django.core.exceptions import BadRequest
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from accounts.services import sync_active_workspace
from events.access import family_events
from events.templatetags.paint import initial, person
from events.timeline import family_members, participants_in_order

from syncmily.errors import json_endpoint, json_error
from syncmily.safety import Params

from .access import accessible_workspaces
from .services import get_household_messages, get_message_page, serialize_message


@login_required
def chat_home(request):
    workspaces = accessible_workspaces(request.user).order_by("name")
    # One family: its chat is the only place to go, so skip the list.
    if len(workspaces) == 1:
        return redirect("chat:workspace_chat", workspaces[0].pk)

    return render(
        request,
        "chat/chat_home.html",
        {
            "workspaces": workspaces,
            "workspace": None,
            "chat_messages": [],
        },
    )


@login_required
def workspace_chat(request, workspace_id):
    workspace = get_object_or_404(
        accessible_workspaces(request.user),
        pk=workspace_id,
    )
    sync_active_workspace(request, workspace)

    chat_messages = get_household_messages(
        user=request.user,
        workspace_id=workspace.id,
        limit=50,
    )

    workspaces = accessible_workspaces(request.user).order_by("name")
    members = {member["user"].pk: member for member in family_members([workspace])}
    coming_up = list(
        family_events(request.user)
        .filter(workspace=workspace, ends_at__gt=timezone.now())
        .prefetch_related("participants")
        .order_by("starts_at", "pk")[:4]
    )
    for event in coming_up:
        event.people = [
            members.get(person_.pk, {"user": person_})
            for person_ in participants_in_order(event)
        ]

    return render(
        request,
        "chat/chat_home.html",
        {
            "workspace": workspace,
            "workspaces": workspaces,
            "chat_messages": chat_messages,
            "has_older": len(chat_messages) >= 50,
            "members": members,
            # Names and colours for messages that arrive over the socket (chat_home.js).
            "member_json": {
                str(pk): {
                    "name": person(member["user"]),
                    "initial": initial(member["user"]),
                    "hue": member["hue"],
                    "color": member["custom_color"] or "",
                }
                for pk, member in members.items()
            },
            "coming_up": coming_up,
        },
    )


@json_endpoint(["GET"])
def message_page(request, workspace_id):
    """Older (?before=id) or missed (?after=id) messages as JSON."""
    workspace = get_object_or_404(
        accessible_workspaces(request.user),
        pk=workspace_id,
    )
    sync_active_workspace(request, workspace)
    params = Params(request.GET)
    try:
        before_id = params.int("before", 0, 2**63 - 1)
        after_id = params.int("after", 0, 2**63 - 1)
    except BadRequest:
        return json_error(400, "invalid_request", "Invalid message id.")

    messages, has_more = get_message_page(
        workspace=workspace, before_id=before_id, after_id=after_id
    )
    return JsonResponse(
        {
            "messages": [serialize_message(message) for message in messages],
            "has_more": has_more,
        }
    )
