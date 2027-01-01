"""Create the Hermes Routine that posts the AI scout's reports: hermes-ai-scout.nix.

Run with Hermes's own Python. `hermes cron create` can't make this Routine: the Inbox
only takes what a model said, and the command has no option to give that model no tools.
This one reads text that comes from the web, so it gets none (an empty list, which Hermes
keeps as "no tools").

Made once. Whatever the owner then does with it in the app, deleting it included, stays;
to get it back, delete the marker and start the unit again.

Environment: HERMES_HOME, MARKER, JOB_NAME, SCRIPT (a name in $HERMES_HOME/scripts), PROMPT_FILE.
"""
import os
from pathlib import Path

marker = Path(os.environ["MARKER"])
if not marker.exists():
    from cron.jobs import load_jobs
    from cron.scheduler import create_job_with_scheduler_registration

    name = os.environ["JOB_NAME"]
    if not any(job.get("name") == name for job in load_jobs()):
        job = create_job_with_scheduler_registration(
            name=name, schedule="every 30m", deliver="inbox", script=os.environ["SCRIPT"],
            prompt=Path(os.environ["PROMPT_FILE"]).read_text().strip(), enabled_toolsets=[])
        if job.get("enabled_toolsets") != []:
            raise SystemExit("the Routine was made, but not without tools; delete it in Hermes")
        print(f"made {name!r}: {job['id']}")
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
