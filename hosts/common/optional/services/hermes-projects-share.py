"""Let every Hermes profile link cards to the registered projects: hermes-system.nix.

Run with Hermes's own Python. `hermes project create` attaches a project only to the
profile that ran it (main), and has no option for more. For any other profile,
kanban_create then drops the card's project link without an error, and the card falls
back to the board's default folder (2027-01-01).

That default is cleared here when it is a folder the service can't open. A worktree card
without a project or a path then fails with a clear message, instead of pointing at a
folder no agent can read.

Profiles someone attached by hand stay attached.

The desktop sidebar lists every attached project above each profile's chats, so the
projects are archived too: archived ones are left out of the sidebar, and cards still find
them by slug. One restored by hand is archived again on the next run.

Environment: HERMES_HOME, PROJECTS (slugs) and PROFILES, both separated by spaces.
"""
import os
import sys

from hermes_cli import kanban_db, projects_db

status = 0
profiles = set(os.environ["PROFILES"].split())
with projects_db.connect_closing() as conn:
    for slug in os.environ["PROJECTS"].split():
        project = projects_db.get_project(conn, slug)
        if project is None:
            print(f"hermes-projects-share: no project {slug!r}", file=sys.stderr)
            status = 1
            continue
        missing = profiles - set(project.agents)
        if missing:
            projects_db.set_project_agents(conn, project.id, profiles | set(project.agents))
            print(f"hermes-projects-share: {slug}: attached to {', '.join(sorted(missing))}")
        if not project.archived:
            projects_db.archive_project(conn, project.id)
            print(f"hermes-projects-share: {slug}: archived, to keep it out of the sidebar")

board = kanban_db.DEFAULT_BOARD
default = kanban_db.read_board_metadata(board).get("default_workdir")
if default and not os.access(default, os.R_OK | os.X_OK):
    # "" clears it; None (what `boards set-default-workdir` sends without a path) keeps it.
    kanban_db.write_board_metadata(board, default_workdir="")
    print(f"hermes-projects-share: cleared the board's default folder, which {os.environ.get('USER', 'the service')} can't open")
sys.exit(status)
