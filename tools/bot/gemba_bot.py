"""The contributor bot of the repository. The workflows .github/workflows/bot-*.yml run it with the token of the run.

    gemba_bot.py claim     a comment that starts with /claim or /unclaim: assign the issue, or release it
    gemba_bot.py welcome   a new issue: welcome an author who is new to the repository
    gemba_bot.py stale     each day: remind the person of an old claim, then release it

A claim is the assignment of an issue. A person holds a claim while one of their open pull requests names the issue,
or for RELEASE_DAYS days. The comments of the bot come from the account github-actions[bot].
"""
from datetime import datetime, timezone
import json
import os
import re
import subprocess
import sys

REMIND_DAYS = 10  # a claim with no pull request gets a reminder after this time
RELEASE_DAYS = 14  # and is released after this time
MAX_CLAIMS = 2  # the open claims of one person
MAX_CLAIMS_NEW = 1  # before the first merged pull request of the person
MAINTAINERS = ("OWNER", "MEMBER", "COLLABORATOR")  # their claims have no limit and are never released
REMINDER = "<!-- gemba-bot: reminder -->"
CONTRIBUTING = "https://github.com/itigges22/gemba-board/blob/main/.github/CONTRIBUTING.md"


def github(path, method="GET", **fields):
    """One call to the API of GitHub through the program gh. Returns the answer as Python data."""
    command = ["gh", "api", "--method", method, path]
    if fields:
        command += ["--input", "-"]
    done = subprocess.run(command, input=json.dumps(fields) if fields else None, capture_output=True, text=True, check=True)
    return json.loads(done.stdout) if done.stdout.strip() else None


def count(query, api=github):
    """How many issues and pull requests a search finds."""
    return api("search/issues?per_page=1&q=" + query.replace(" ", "+"))["total_count"]


def say(repository, number, text, api=github):
    api(f"repos/{repository}/issues/{number}/comments", "POST", body=text)


def at_limit(repository, who, association, api):
    """The text that refuses one more claim of this person, or "" when the person can claim."""
    if association in MAINTAINERS:
        return ""
    merged = count(f"repo:{repository} is:pr is:merged author:{who}", api)
    limit = MAX_CLAIMS if merged else MAX_CLAIMS_NEW
    if count(f"repo:{repository} is:issue is:open assignee:{who}", api) < limit:
        return ""
    return (f"@{who}, you hold {limit} open issue{'s' if limit > 1 else ''} already, and that is the limit"
            + ("" if merged else " before your first merged pull request") + ". Finish one, or release one with `/unclaim`.")


def unclaim(repository, number, who, holders, api):
    if who in holders:
        api(f"repos/{repository}/issues/{number}/assignees", "DELETE", assignees=[who])
        say(repository, number, f"@{who}, your claim is released. The issue is free again.", api)


def claim(event, api=github):
    """Answer a comment whose first line is /claim or /unclaim."""
    repository, issue, comment = event["repository"]["full_name"], event["issue"], event["comment"]
    words = comment["body"].split()
    who, number = comment["user"]["login"], issue["number"]
    holders = [person["login"] for person in issue["assignees"]]
    if "pull_request" in issue or issue["state"] != "open" or not words or words[0] not in ("/claim", "/unclaim"):
        return
    if words[0] == "/unclaim":
        return unclaim(repository, number, who, holders, api)
    if holders:
        text = (f"@{who}, you hold this issue already." if who in holders else
                f"@{who}, @{holders[0]} holds this issue. Choose another issue, or ask here if the work can be shared.")
        return say(repository, number, text, api)
    refusal = at_limit(repository, who, comment["author_association"], api)
    if refusal:
        return say(repository, number, refusal, api)
    api(f"repos/{repository}/issues/{number}/assignees", "POST", assignees=[who])
    say(repository, number,
        f"@{who}, the issue is yours. Open a pull request from your fork and write `Closes #{number}` in its text. "
        f"With no pull request after {REMIND_DAYS} days, I remind you. After {RELEASE_DAYS} days, the claim is released. "
        f"Write `/unclaim` to release it yourself. [CONTRIBUTING.md]({CONTRIBUTING}) has the set-up and the tests.", api)


def welcome(event, api=github):
    """Welcome the author of a new issue who has no other issue or pull request in the repository."""
    repository, issue = event["repository"]["full_name"], event["issue"]
    who = issue["user"]["login"]
    if issue["author_association"] in MAINTAINERS or who.endswith("[bot]"):
        return
    if count(f"repo:{repository} author:{who}", api) > 1:
        return
    say(repository, issue["number"],
        f"Welcome, @{who}, and thank you for your first issue. A maintainer reads it soon. To work on an issue "
        f"yourself, write `/claim` as a comment on it. [CONTRIBUTING.md]({CONTRIBUTING}) tells how a change is made.", api)


def days_since(time, now):
    return (now - datetime.fromisoformat(time.replace("Z", "+00:00"))).days


def names_issue(pull, who, number):
    """True for a pull request of this person whose title or text names the issue."""
    return pull["user"]["login"] == who and bool(re.search(rf"#{number}\b", f"{pull['title']} {pull['body'] or ''}"))


def check_claim(repository, number, who, events, comments, now, api):
    """Remind the person of a claim that is REMIND_DAYS old, one time. Release a claim that is RELEASE_DAYS old."""
    claimed = [e["created_at"] for e in events if e["event"] == "assigned" and e["assignee"]["login"] == who]
    if not claimed:
        return
    age = days_since(claimed[-1], now)
    reminded = any(REMINDER in c["body"] and c["created_at"] > claimed[-1] for c in comments)
    if age >= RELEASE_DAYS:
        api(f"repos/{repository}/issues/{number}/assignees", "DELETE", assignees=[who])
        say(repository, number, f"@{who}, {RELEASE_DAYS} days passed with no pull request that names this issue, "
                                "so your claim is released. Write `/claim` to take the issue again.", api)
    elif age >= REMIND_DAYS and not reminded:
        say(repository, number, f"{REMINDER}\n@{who}, you claimed this issue {age} days ago, and no open pull "
                                f"request of yours names it. Open one with `Closes #{number}` in its text. In "
                                f"{RELEASE_DAYS - age} days, the claim is released.", api)


def stale(repository, now, api=github):
    """Check each claim of a contributor that has no open pull request."""
    pulls = api(f"repos/{repository}/pulls?state=open&per_page=100")
    issues = [issue for issue in api(f"repos/{repository}/issues?state=open&assignee=*&per_page=100")
              if "pull_request" not in issue]
    for issue in issues:
        number = issue["number"]
        events = api(f"repos/{repository}/issues/{number}/events?per_page=100")
        comments = api(f"repos/{repository}/issues/{number}/comments?per_page=100")
        for who in [person["login"] for person in issue["assignees"]]:
            maintainer = api(f"repos/{repository}/collaborators/{who}/permission")["permission"] in ("admin", "write")
            if not maintainer and not any(names_issue(pull, who, number) for pull in pulls):
                check_claim(repository, number, who, events, comments, now, api)


if __name__ == "__main__":
    verb = sys.argv[1]
    if verb == "stale":
        stale(os.environ["GITHUB_REPOSITORY"], datetime.now(timezone.utc))
    else:
        with open(os.environ["GITHUB_EVENT_PATH"]) as file:
            {"claim": claim, "welcome": welcome}[verb](json.load(file))
