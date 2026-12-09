"""The status sentence and the tiles at the top of the page Quality."""
from gemba.pages import quality_page

DAY = "2026-11-06T09:30:00+00:00"


def test_a_failed_check_and_an_open_alert_need_attention_and_the_tiles_name_them():
    checks = {"runs": [{"name": "unit tests", "conclusion": "failure"}, {"name": "lint", "conclusion": "success"},
                       {"name": "deploy", "conclusion": None}],
              "codeql": {"open_total": 2, "open_by_severity": {"high": 2, "note": 0}},
              "codecov": {"coverage": 87.5, "measured_at": DAY}}
    sonar = {"quality_gate": {"state": "OK"}, "open_issues": [["2026-11-01T09:00:00+00:00", 15], [DAY, 12]]}

    status, tone, tiles = quality_page.top(checks, sonar)

    assert (status, tone) == ("Needs attention: 1 automatic check fails, 2 security alerts are open.", "bad")
    # The check that still runs is not in the count.
    assert [(tile["value"], tile["note"], tile["tone"]) for tile in tiles] == [
        ("1 of 2", "Fails: unit tests", "bad"), ("Passes", "Each condition passes", "good"),
        ("2", "2 high", "bad"), ("87.5%", "Measured 2026 Nov 6", "neutral")]


def test_a_failed_nightly_test_makes_the_checks_tile_red():
    checks = {"runs": [{"name": "unit tests", "conclusion": "success"}], "nightly": {"state": "failure"}}

    tiles = quality_page.top(checks, None)[2]

    assert (tiles[0]["value"], tiles[0]["note"], tiles[0]["tone"]) == ("1 of 1", "Each check passes · Nightly test failed", "bad")


def test_the_code_scan_tile_names_the_conditions_that_fail():
    sonar = {"quality_gate": {"state": "ERROR", "conditions": [
        {"metric": "new_coverage", "status": "ERROR"}, {"metric": "bugs", "status": "OK"}]}}

    tiles = quality_page.top(None, sonar)[2]

    assert (tiles[1]["value"], tiles[1]["note"], tiles[1]["tone"]) == (
        "Does not pass", "Fails: Code that the tests run (%), new code only", "bad")


def test_the_hardest_files_are_the_ten_with_the_most_effort_to_read():
    sonar = {"files": [{"path": f"src/f{n}.py", "cognitive": n, "cyclomatic": n} for n in range(12)]}

    result = quality_page.hardest_files(sonar)

    assert [bar["name"] for bar in result["bars"]] == [f"src/f{n}.py" for n in range(11, 1, -1)]
    assert result["bars"][0]["text"] == "11 points"


def test_quality_is_good_only_when_each_source_was_read():
    passed = {"runs": [{"name": "unit tests", "conclusion": "success"}], "codeql": {"open_total": 0, "open_by_severity": {}}}
    scan = {"quality_gate": {"state": "OK"}}

    assert quality_page.top(passed, scan)[1] == "good"
    # No reading of the security alerts: the board does not know that none is open.
    assert quality_page.top(dict(passed, codeql=None), scan)[:2] == (
        "No fault found: each automatic check passes. The board has no reading of the security alerts.", "neutral")
    # A project with no scan service is good when its checks pass and no alert is open. It has no tile for the scan.
    status, tone, tiles = quality_page.top(passed, None)
    assert (status, tone) == ("Quality is good: each automatic check passes and no security alert is open.", "good")
    assert [tile["label"] for tile in tiles] == ["Automatic checks that pass", "Open security alerts"]
    assert quality_page.top(None, None)[1:] == ("neutral", [])
