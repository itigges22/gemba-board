"""What the Settings page shows (GET /api/operations in settings_routes.py, ui/src/Settings.tsx).

The page has a short list of groups, and it shows one group at a time. A group has parts. A part tells what is in
force now, each setting with its present value, the forms that the reader may use, and its records. The forms send
to the form routes in settings_routes.py. The `id` of a part is the place that other pages link to, as in /operations#settings-departments.
Each function gets the records that settings_routes.py read, and the things that the reader may do: `can_operate` (the owner)
and `can_tune` (a maintainer)."""
from gemba.agents import model_choice
from gemba.measures import sonar_key
from gemba.pages.settings_overview import when
from gemba.pages.work_item import choice, form, hidden, number, text


def table(title, head, rows, empty=""):
    """One table. Each cell is text. `empty` is the line that the page shows when the table has no rows. A table
    with a title is a record: the page shows it after a click."""
    return dict(title=title, head=head, rows=[[str(cell) for cell in row] for row in rows], empty=empty)


def setting_rows(rows):
    """The settings of one part. Each row has the name, the present value, the default, the end time, the last
    change and who can change it."""
    return [[r["name"], r["current"], r["default"], r["expires"] or "No expiry",
             r["changed"] or "No recorded change", r["editor"]] for r in rows]


def history(title, head, keys, events):
    """The changes of a setting, the newest first: when, who, and the values that `keys` names."""
    return table(title, ["When", "Who", *head], [[e["when"], e["actor"], *(e[key] for key in keys)] for e in events])


def part(id, group, title, now="", notes=(), links=(), settings=(), tables=(), forms=()):
    """One part of a group. `now` is the short line beside the title. `links` are (label, address) pairs to the
    page that holds the rest of this subject. An empty note, a table with nothing to show and a form that the
    reader may not use are left out."""
    return dict(id=id, group=group, title=title, now=now or "", notes=[note for note in notes if note],
                links=[dict(label=label, href=href) for label, href in links], settings=setting_rows(settings),
                tables=[t for t in tables if t["rows"] or t["empty"]], forms=[f for f in forms if f])


# Each access change asks for the password of the owner who makes it.
CONFIRM = dict(name="owner_password", label="Your password, to confirm", kind="password", required=True)

# ---- The group Autopilot ----

def autopilot_forms(settings):
    """The controls of the autopilot. The route saves the switch and the number together, so each form sends the
    other value as it is now. The work branch stays as it is when a form does not send it."""
    turn = "off" if settings["enabled"] else "on"
    return [
        form("Autopilot", "/operations/autopilot", [hidden("max_sessions", settings["max_sessions"])],
             buttons=[dict(label=f"Turn the autopilot {turn}", name="enabled", value=turn)]),
        form("Agents at one time", "/operations/autopilot",
             [hidden("enabled", "on" if settings["enabled"] else "off"),
              number("max_sessions", "Agents at one time (1 to 6)", required=True, value=settings["max_sessions"])],
             button="Save the number", help="help-autopilot"),
        form("Work branch", "/operations/autopilot",
             [hidden("enabled", "on" if settings["enabled"] else "off"), hidden("max_sessions", settings["max_sessions"]),
              text("branch", "Branch that each pull request goes to", settings["branch"])],
             button="Save the branch", help="help-autopilot"),
    ]


def usage_limit(workspace, limit, can_change):
    return part(
        "settings-workspace", "Autopilot", "Usage limit", now=workspace["summary"],
        settings=workspace["rows"],
        tables=[history("Usage limit history", ["Change"], ["change"], workspace["ceiling_history"])],
        forms=[can_change and form(
            "Change the usage limit", "/operations/usage-ceiling",
            [number("percent", "Percent of the usage window", required=True, value=limit["ceiling"]),
             number("warning", "Warn at percent", required=True, value=limit["warning"])],
            button="Save the usage limit", help="help-usage-ceiling")])


def limits(values, keys, can_change):
    """The limits of the autopilot that the owner changes (settings.py). `keys` is settings.KEYS."""
    changed = sum(values[key] != default for key, _, default, _, _ in keys)
    return part(
        "settings-limits", "Autopilot", "Limits", now=f"{changed} changed" if changed else "All at their defaults",
        tables=[table("", ["Setting", "Value", "Default"],
                      [[label, values[key], default] for key, label, default, _, _ in keys])],
        forms=[can_change and form(
            "Change the limits", "/operations/limits",
            [number(key, f"{label} ({lowest} to {highest})", required=True, value=values[key], min=lowest)
             for key, label, _, lowest, highest in keys],
            button="Save the limits", help="help-limits")])


# ---- The group Notices ----

def notices(note, can_tune):
    current = note["current"]
    return part(
        "settings-notices", "Notices", "Notices", now=note["summary"],
        settings=note["rows"],
        tables=[history("Notices history", ["Backup ping", "Deadline (minutes)"], ["backup", "ack_minutes"], note["history"])],
        forms=[can_tune and form(
            "Change the notices", "/operations/notices",
            [choice("backup", "Ping a backup owner", [("on", "On"), ("off", "Off")], "on" if current["backup"] else "off"),
             number("ack_minutes", "Acknowledgement deadline (minutes)", value=current["ack_minutes"] or "")],
            button="Save the notices", help="help-notice-escalation")])


def phones(rows, can_operate):
    """Where the pings go: one ntfy topic for each account. The page never shows a token."""
    names = [(row[0], row[0]) for row in rows]
    return part(
        "settings-phones", "Notices", "Phones",
        now=f"{len(rows)} set up" if rows else "No phone is set up",
        notes=["A ping tells only that the board has an action or an alert. It gives the address of the board and "
               "no text of an item. Install the ntfy app on the phone and subscribe to the topic."],
        tables=[table("", ["Account", "Server", "Topic"], rows, empty="No phone. Each notice stays on the board.")],
        forms=[can_operate and form(
            "Set a phone", "/operations/notices/set",
            [text("account", "Account on the board"), text("server", "ntfy server", "https://ntfy.sh"),
             text("topic", "Topic"), text("token", "Access token, if the server asks for one", required=False)],
            button="Save the phone", help="help-set-phone"),
               can_operate and bool(names) and form(
            "Remove a phone", "/operations/notices/remove", [choice("account", "Account", names)],
            help="help-remove-phone")])


def exception_escalation(esc, user, can_operate):
    return part(
        "settings-escalation", "Notices", "Who gets exceptions", now=esc["summary"],
        settings=esc["rows"],
        tables=[history("Exception escalation history", ["Route"], ["route"], esc["history"])],
        forms=[can_operate and form(
            "Change who gets exceptions", "/operations/escalation",
            [choice("route", "Policy, priority and customer exceptions from a department case go",
                    [("planning", "Through Planning: its steward brings them to the owner"),
                     ("direct", f"Directly to me ({user})")],
                    "planning" if esc["summary"] == "Through Planning" else "direct")],
            button="Save exception escalation", help="help-exception-escalation")])


# ---- The group People and access ----

def access_forms(grants, roles):
    """The owner's forms for accounts and roles. `roles` is the active policy: each role with its actions."""
    reason = text("reason", "Reason")
    accounts = [(g["name"], g["name"]) for g in grants]
    return [
        form("Invite an account or change a role", "/operations/access/grant",
             [text("name", "Account"), choice("role", "Role", [(role, role) for role in sorted(roles)], "viewer"),
              number("days", "Expires after this many days"),
              dict(name="password", label="Password for a new account", kind="new_password"), reason, CONFIRM],
             button="Save access", help="help-grant-access"),
        grants and form("Revoke access", "/operations/access/revoke",
                        [choice("name", "Account", accounts), reason, CONFIRM], help="help-revoke-access"),
        grants and form("Set a new password for an account", "/operations/access/password",
                        [choice("name", "Account", accounts),
                         dict(name="password", label="New password", kind="new_password"), reason, CONFIRM],
                        button="Set the password", help="help-reset-password"),
        form("Change what a role can do", "/operations/access/role",
             [choice("role", "Role", [(role, role) for role in sorted(roles)], "viewer"),
              text("actions", "Allowed actions, with a comma between two actions"), reason, CONFIRM],
             button="Save the role", help="help-change-role"),
    ]


def access(acc, roles, unassigned_actions, can_operate):
    """The accounts of the project and what each role can do. Only the owner gets the list of accounts and the
    forms; each form asks for the owner's password."""
    grants = acc["grants"] or []
    return part(
        "settings-access", "People and access", "People and access", now=acc["summary"],
        notes=[unassigned_actions and
               "The active access policy gives no role these actions, so they stay denied: "
               f"{', '.join(unassigned_actions)}. Give them to a role with the form below."],
        tables=[
            table("", ["Account", "Role", "Expires"], [[g["name"], g["role"], g["expires"]] for g in grants]),
            table("What each role can do", ["Role", "Allowed actions"],
                  [[role, ", ".join(actions)] for role, actions in sorted(roles.items())]),
            history("Access history", ["Action", "Account", "Change", "Reason"], ["action", "name", "change", "reason"],
                    acc["history"] or []),
        ],
        forms=access_forms(grants, roles) if can_operate else [])


# ---- The group Agents ----

def departments(dep, delegated, can_operate):
    """The size of each department. The Departments page changes a size (fork of 2026-11-28), so this part links to it."""
    drainable = [a["agent"] for a in dep["agents"]
                 if a["state"] != "drained" and (can_operate or a["role"] in delegated)]
    return part(
        "settings-departments", "Agents", "Departments", now=dep["summary"],
        links=[("Change a size on the Departments page", "/departments")],
        settings=dep["rows"],
        tables=[history("Department size history", ["Department", "Work at one time"], ["role", "slots"], dep["history"])],
        forms=[drainable and form("Take an agent out of service", "/operations/drain",
                                  [choice("agent", "Agent", [(agent, agent) for agent in drainable])],
                                  button="Take the agent out of service", help="help-drain-agent")])


def models(chosen, tool_names, can_operate):
    """Which model and effort each tool runs for each kind of work (model_choice.py). `chosen` is what
    Autopilot.models gives. The page never shows the key."""
    settings = chosen["settings"]

    def choice_of(entry, kind):
        if not entry:
            return "No work of this kind"
        above = " (above the highest cost)" if entry["cost"] > settings["highest_cost"][kind] else ""
        return f"{entry['model']} {entry['effort']} · score {entry['score']:g} · cost {entry['cost']:,.0f}{above}"

    # One option for each model and effort that a tool reports, and one that gives the choice back to the board.
    options = [("", "The board chooses")] + [(" ".join(entry), f"{tool_names.get(entry[0], entry[0])}: {entry[1]}"
                                              + (f" ({entry[2]})" if entry[2] else "")) for entry in chosen["reported"]]
    own = {kind: " ".join(entry.values()) for kind, entry in chosen["own"].items()}

    no_score = {}  # the efforts with no score of each (tool, model)
    for tool, model, effort in chosen["unscored"]:
        no_score.setdefault((tool, model), []).append(effort or "no effort")

    return part(
        "settings-models", "Agents", "Models",
        now="The board chooses the model" if chosen["chosen"] else "Each tool runs its usual model",
        notes=[
            "Each kind of work has a lowest score and a highest cost. For each tool, the board chooses the model and "
            "effort with the best score between these two lines. The scores and the costs come from Artificial Analysis.",
            "The plan of an item tells the size of its build: small, normal or large. Of the tools that can do a "
            "kind of work, the one that used the smallest part of its plan gets it first.",
            "Some plans give each model its own allowance for a month. For such a plan, the cost shows how fast the "
            "model uses up its allowance, and the tool runs no model above the highest cost.",
            not settings["key"] and "To turn this on, enter a key of Artificial Analysis in the group Keys. A free key is enough.",
            "You can also choose the tool and the model of a kind of work yourself. Your choice comes before the "
            "choice of the board. When your tool is at its usage limit, another tool does the work.",
            "When the rules leave no usable tool for a kind of work, each usable tool does it with its usual model.",
            settings["key"] and "A key is saved. This page does not show it.",
            settings["key"] and (f"Last read: {settings['read_result']}." if settings["read_result"]
                                 else "The board reads the data in its next minute."),
        ],
        links=[("Artificial Analysis", model_choice.SITE)],
        tables=[
            table("", ["Tool", *(kind.replace("_", " ").capitalize() for kind in model_choice.KINDS)],
                  [[tool_names.get(tool, tool), *(choice_of(kinds[kind], kind) for kind in model_choice.KINDS)]
                   for tool, kinds in chosen["chosen"].items()]),
            table("Models that have no score", ["Tool", "Model", "Efforts"],
                  [[tool_names.get(tool, tool), model, ", ".join(efforts)] for (tool, model), efforts in no_score.items()])],
        forms=[
            can_operate and len(options) > 1 and form(
                "Your own choice of a model for each kind of work", "/operations/models/own",
                [choice(f"own_{kind}", kind.replace("_", " ").capitalize(), options, own.get(kind, ""))
                 for kind in model_choice.KINDS], button="Save your choice"),
            can_operate and form(
                "Lowest score and highest cost of each kind of work", "/operations/models/scores",
                [field for kind in model_choice.KINDS for field in (
                    number(kind, f"{kind.replace('_', ' ').capitalize()}: lowest score, in percent of the best score",
                           required=True, value=settings["lowest"][kind]),
                    number(f"{kind}_cost", f"{kind.replace('_', ' ').capitalize()}: highest cost",
                           required=True, value=settings["highest_cost"][kind]))],
                button="Save the scores and the costs")])


def model_key(saved, can_operate):
    """The key of Artificial Analysis, with which the board chooses the model of each kind of work (the part Models).
    `saved` tells if the board has a key. The page never shows it."""
    return part(
        "keys-models", "Keys", "Key of Artificial Analysis", now="A key is saved" if saved else "No key",
        notes=["With this key, the board reads the score and the cost of each model and chooses the best model for "
               "each kind of work. A free key is enough. Without a key, each tool runs its usual model.",
               "The group Agents, part Models, shows what the board chose."],
        links=[("Get a key from Artificial Analysis", model_choice.SITE)],
        forms=[can_operate and form(
            "Enter the key", "/operations/models/key",
            [text("api_key", "Key. Leave this empty to remove the saved key.", required=False)], button="Save the key")])


def display():
    """Where a person changes how the board looks for them. These are settings of the account, not of the project."""
    return part("display", "Display", "Theme, density and time zone",
                notes=["Light or dark theme, the density of the pages and your time zone are settings of your own "
                       "account. Each person has their own."],
                links=[("Open your personal settings", "/personal-settings")])


def keys(sonar, repository, can_operate):
    """The keys that the owner enters here and the board puts in their place. `sonar` is what sonar_key.state gives.
    The page never shows a key, and the board keeps none."""
    if sonar is None:
        now, expiry = "No key entered on this page yet", ""
    elif sonar["days"] > 14:
        now, expiry = f"Expires {sonar['expires']}", f"Replaced {when(sonar['replaced'])} by {sonar['by']}."
    else:
        now, expiry = f"Expires {sonar['expires']}", "The key expires soon. Make a new key and enter it here."
    return part(
        "keys", "Keys", "Sonar key (optional)", now=now,
        notes=[
            "You need this key only when the repository sends a code scan to SonarQube Cloud. The board measures the "
            "code itself without it.",
            repository and f"The code scan of {repository} uses this key to send its results to SonarQube Cloud.",
            "The board checks the key with SonarQube Cloud and sends it to GitHub as the secret "
            f"{sonar_key.SECRET}. The board keeps no copy of the key.",
            expiry],
        links=[("Make a new key on SonarQube Cloud (My Account, Security)", sonar_key.NEW_KEY_PAGE)],
        forms=[can_operate and repository and form(
            "Enter a new Sonar key", "/operations/keys/sonar",
            [dict(name="new_key", label="New key", kind="secret", value="", required=True),
             text("expires", "Expiry date of the new key, for example 2027-03-01")],
            button="Check the key and send it to GitHub")])


# ---- The group Advanced ----

def node_forms(names):
    """The owner's forms for the nodes. `names` holds a (value, label) pair for each node."""
    add = form("Add or change a node", "/operations/nodes/add",
               [text("name", "Name of the node"), text("target", "User and address, as user@host"),
                number("port", "SSH port", required=True, value=22)],
               button="Save the node", help="help-add-node")
    if not names:
        return [add]
    return [add,
            form("Test a node", "/operations/nodes/test", [choice("name", "Node", names)],
                 button="Test the connection", help="help-test-node"),
            form("Remove a node", "/operations/nodes/remove", [choice("name", "Node", names)], help="help-remove-node")]


def node_steps(authorized_line):
    """What the owner does on a new node before the board can use it."""
    return ["Before you add a node, install the board on the node and link its session script: "
            "sudo ln -s \"$(python3 -c 'from gemba.agents import nodes; print(nodes.LOCAL_SESSION_COMMAND)')\" "
            "/usr/local/sbin/gemba-session",
            "Then add this line to the file ~/.ssh/authorized_keys of the user on the node. "
            "With it, the board can run the session script and no other command: " + authorized_line]


def nodes(rows, authorized_line, can_operate):
    """The machines that run the agent sessions. With no node, the board's own machine runs them. Only the owner
    gets the forms and the line with the board's key."""
    count = f"{len(rows)} node{'' if len(rows) == 1 else 's'}"
    return part(
        "settings-nodes", "Nodes", "Machines that run the agents",
        now=count if rows else "This computer runs the agents",
        notes=["A node is a second machine that the board reaches through SSH. The node runs the agent sessions.",
               *(node_steps(authorized_line) if can_operate else [])],
        tables=[table("", ["Name", "User and address", "SSH port"], [[r["name"], r["target"], r["port"]] for r in rows],
                      empty="No node. The agent sessions run on the computer of the board.")],
        forms=node_forms([(row["name"], row["name"]) for row in rows]) if can_operate else [])


def projects(rows, primary, can_add):
    """The projects that the reader can open, each with its repository. A project is one repository that the
    agents work in. The owner adds a project from the primary project (settings_routes.py, add_project)."""
    return part(
        "settings-projects", "Advanced", "Projects", now=f"{len(rows)} on this board",
        notes=[not can_add and f"The owner adds a project from the {primary} project."],
        tables=[table("", ["Project", "Repository"], rows)],
        forms=[can_add and form(
            "Add a project", "/operations/project",
            [text("name", "Name of the project"), text("repository", "Repository on GitHub, as owner/name"), CONFIRM],
            button="Add the project", help="help-add-project")])

