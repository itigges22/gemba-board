from datetime import datetime, timezone
import importlib.util
from pathlib import Path

BOT = Path(__file__).resolve().parents[2] / "tools/bot/gemba_bot.py"
spec = importlib.util.spec_from_file_location("gemba_bot", BOT)
bot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bot)

REPOSITORY = "octocat/hello"


class GitHub:
    """Stands for the API of GitHub. `answers` holds the answer of each read, by the start of its path. `calls`
    records each change: (method, path, fields)."""

    def __init__(self, **answers):
        self.answers, self.calls = answers, []

    def __call__(self, path, method="GET", **fields):
        if method != "GET":
            self.calls.append((method, path.removeprefix(f"repos/{REPOSITORY}/"), fields))
            return None
        return next(answer for start, answer in self.answers.items() if start in path)

    def said(self):
        return [fields["body"] for method, path, fields in self.calls if path.endswith("/comments")]


def comment(body, who="maria", association="NONE", assignees=()):
    return {"repository": {"full_name": REPOSITORY},
            "issue": {"number": 7, "state": "open", "assignees": [{"login": login} for login in assignees]},
            "comment": {"body": body, "user": {"login": who}, "author_association": association}}


def test_a_claim_assigns_a_free_issue_and_tells_the_rules():
    github = GitHub(**{"is:merged": {"total_count": 0}, "is:open": {"total_count": 0}})
    bot.claim(comment("/claim\nI start today."), github)
    assert github.calls[0] == ("POST", "issues/7/assignees", {"assignees": ["maria"]})
    assert "the issue is yours" in github.said()[0] and "`Closes #7`" in github.said()[0]


def test_a_claim_is_refused_for_a_held_issue_and_above_the_limit_of_the_person():
    held = GitHub()
    bot.claim(comment("/claim", assignees=["riley"]), held)
    assert held.said() == ["@maria, @riley holds this issue. Choose another issue, or ask here if the work can be shared."]

    # A person with no merged pull request holds one issue at most.
    new_person = GitHub(**{"is:merged": {"total_count": 0}, "is:open": {"total_count": 1}})
    bot.claim(comment("/claim"), new_person)
    assert "before your first merged pull request" in new_person.said()[0] and len(new_person.calls) == 1
    # After the first merged pull request, the limit is two. A maintainer has no limit.
    known_person = GitHub(**{"is:merged": {"total_count": 3}, "is:open": {"total_count": 1}})
    bot.claim(comment("/claim"), known_person)
    assert known_person.calls[0][1] == "issues/7/assignees"
    maintainer = GitHub()
    bot.claim(comment("/claim", association="OWNER"), maintainer)
    assert maintainer.calls[0][1] == "issues/7/assignees"


def test_only_the_holder_releases_a_claim_and_other_comments_do_nothing():
    github = GitHub()
    bot.claim(comment("/unclaim", who="riley", assignees=["maria"]), github)
    bot.claim(comment("I think /claim is a good command."), github)
    assert github.calls == []
    bot.claim(comment("/unclaim", assignees=["maria"]), github)
    assert github.calls[0] == ("DELETE", "issues/7/assignees", {"assignees": ["maria"]})


def test_an_old_claim_gets_one_reminder_and_is_then_released():
    def github_at(claimed, comments=(), pulls=()):
        return GitHub(**{"pulls?": list(pulls), "issues?": [{"number": 7, "assignees": [{"login": "maria"}]}],
                         "/events": [{"event": "assigned", "assignee": {"login": "maria"}, "created_at": claimed}],
                         "/comments": list(comments), "/permission": {"permission": "read"}})

    now = datetime(2026, 12, 20, tzinfo=timezone.utc)
    young = github_at("2026-12-15T00:00:00Z")
    bot.stale(REPOSITORY, now, young)
    assert young.calls == []

    ten_days = github_at("2026-12-09T00:00:00Z")
    bot.stale(REPOSITORY, now, ten_days)
    assert len(ten_days.calls) == 1 and "you claimed this issue 11 days ago" in ten_days.said()[0]
    # The reminder comes one time.
    reminded = github_at("2026-12-09T00:00:00Z", comments=[{"body": ten_days.said()[0], "created_at": "2026-12-19T07:00:00Z"}])
    bot.stale(REPOSITORY, now, reminded)
    assert reminded.calls == []

    old = github_at("2026-12-01T00:00:00Z")
    bot.stale(REPOSITORY, now, old)
    assert old.calls[0] == ("DELETE", "issues/7/assignees", {"assignees": ["maria"]})
    # An open pull request of the person that names the issue keeps the claim.
    in_work = github_at("2026-12-01T00:00:00Z", pulls=[{"user": {"login": "maria"}, "title": "Add it", "body": "Closes #7"}])
    bot.stale(REPOSITORY, now, in_work)
    assert in_work.calls == []


def test_only_a_new_author_gets_the_welcome():
    def opened(association="NONE"):
        return {"repository": {"full_name": REPOSITORY},
                "issue": {"number": 9, "user": {"login": "maria"}, "author_association": association}}

    first, second, owner = GitHub(**{"author:": {"total_count": 1}}), GitHub(**{"author:": {"total_count": 4}}), GitHub()
    bot.welcome(opened(), first), bot.welcome(opened(), second), bot.welcome(opened("OWNER"), owner)
    assert "Welcome, @maria" in first.said()[0] and second.calls == [] and owner.calls == []
