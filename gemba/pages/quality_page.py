"""What the page "Quality" draws (GET /api/measures/quality). The route in measures_routes.py reads the two feeds with the
access rules. The functions here only change that data into a status, tiles, charts and tables."""
from gemba.pages.settings_overview import when

RESULTS = {"success": "Passed", "failure": "Failed", "skipped": "Skipped", "cancelled": "Stopped", None: "In progress"}
# The plain names of the measures that the code scan gives (feeds.METRICS).
MEASURES = {"bugs": "Bugs", "code_smells": "Problems that make the code hard to change", "cognitive_complexity": "Complexity: effort to read",
            "complexity": "Complexity: paths to test", "coverage": "Code that the tests run (%)",
            "duplicated_lines_density": "Repeated lines (%)", "ncloc": "Lines of code", "vulnerabilities": "Security weaknesses",
            "functions": "Functions", "complex_functions": "Functions with more than 10 paths to test"}
COMPARE = {"GT": "more than", "LT": "less than", "EQ": "equal to", "NE": "different from"}


def day(time):
    """'2026 Nov 6' of an ISO time, for a short note."""
    return when(time).split(",")[0]


def known(value):
    return "Unknown" if value is None else value


def read_time(data, key):
    """The time of a reading as the board shows it. A reading that an older board saved can be without its time."""
    return when(data[key]) if data.get(key) else "an unknown time"


def measure_name(key):
    """The plain name of a measure of the code scan. A key that starts with "new_" is the measure of the new code only."""
    if key.startswith("new_") and key[4:] in MEASURES:
        return f"{MEASURES[key[4:]]}, new code only"
    return MEASURES.get(key, key)


def count(number, one, many):
    return f"{number} {one if number == 1 else many}"


def tile(label, value="Unknown", note="No reading yet", tone="neutral"):
    return {"label": label, "value": value, "note": note, "tone": tone}


NIGHTLY = {"success": "passed", "failure": "failed", "error": "failed", "pending": "runs now"}


def checks_tile(done, failed, nightly):
    """The automatic checks of the main branch that pass, with the nightly test."""
    night = f" · Nightly test {NIGHTLY[nightly]}" if nightly in NIGHTLY else ""  # only some projects have one
    if not done:
        return tile("Automatic checks that pass", note="No check has a result yet" + night)
    more = f" and {len(failed) - 2} more" if len(failed) > 2 else ""
    note = f"Fails: {', '.join(failed[:2])}{more}" if failed else "Each check passes"
    bad = failed or nightly in ("failure", "error")
    return tile("Automatic checks that pass", f"{len(done) - len(failed)} of {len(done)}", note + night,
                "bad" if bad else "good")


def scan_tile(gate):
    """The pass state of the code scan (its quality gate)."""
    if not gate or gate.get("state") not in ("OK", "ERROR"):
        return tile("Code scan")
    failed = [measure_name(c["metric"]) for c in gate.get("conditions", []) if c["status"] != "OK"]
    if not failed:
        return tile("Code scan", "Passes", "Each condition passes", "good")
    return tile("Code scan", "Does not pass", f"Fails: {', '.join(failed[:2])}", "bad")


def security_tile(security):
    if not security:
        return tile("Open security alerts")
    levels = ", ".join(f"{n} {level}" for level, n in security["open_by_severity"].items() if n)
    return tile("Open security alerts", str(security["open_total"]), levels or "None is open",
                "bad" if security["open_total"] else "good")


def coverage_tile(cover):
    if not cover:
        return tile("Code that the tests run")
    return tile("Code that the tests run", f"{cover['coverage']:.1f}%", f"Measured {day(cover['measured_at'])}")


def top(checks, sonar):
    """The status sentence, its tone and the tiles. `checks` and `sonar` are the data of the two feeds, or None.
    A value that the board does not know reads Unknown, never zero."""
    if not checks and not sonar:
        return ("No quality data yet. The numbers appear after the first scan of the code and the first run of the "
                "automatic checks."), "neutral", []
    checks, sonar = checks or {}, sonar or {}
    done = [r for r in checks.get("runs", []) if r.get("conclusion") in ("success", "failure")]
    failed = [r["name"] for r in done if r["conclusion"] == "failure"]
    security, gate = checks.get("codeql"), sonar.get("quality_gate")
    status, tone = status_of(done, failed, (gate or {}).get("state"), security and security["open_total"])
    tiles = [checks_tile(done, failed, (checks.get("nightly") or {}).get("state")), security_tile(security)]
    # The pass state of a scan service and the test cover come only from a feed. A board with no such feed does not
    # show their tiles.
    if gate:
        tiles.insert(1, scan_tile(gate))
    if checks.get("codecov"):
        tiles.append(coverage_tile(checks["codecov"]))
    return status, tone, tiles


def status_of(done, failed, scan, alerts):
    """The status sentence and its tone from the finished checks, the failed checks, the state of the code scan and
    the number of open security alerts. A part that is not known is None."""
    faults = []
    if failed:
        faults.append(count(len(failed), "automatic check fails", "automatic checks fail"))
    if scan == "ERROR":
        faults.append("the code scan does not pass")
    if alerts:
        faults.append(count(alerts, "security alert is open", "security alerts are open"))
    if faults:
        return f"Needs attention: {', '.join(faults)}.", "bad"
    if not done:
        return "No fault found, but the automatic checks have no result yet.", "neutral"
    if alerts is None:
        # The board does not know that no security alert is open, so it does not say that quality is good.
        return "No fault found: each automatic check passes. The board has no reading of the security alerts.", "neutral"
    # A project with no scan service has no pass state of a scan. The sentence then does not name the scan.
    scan_passes = ", the code scan passes" if scan == "OK" else ""
    return f"Quality is good: each automatic check passes{scan_passes} and no security alert is open.", "good"


def warnings(feeds):
    """One sentence for each feed whose data is old or closed to this reader."""
    names = {"github_checks": "automatic checks", "sonar": "code scan"}
    texts = {"Stale": "The data of the {} is old: the newest reading failed.", "Access denied": "You do not have access to the data of the {}."}
    return [texts[feed["scope_status"]].format(names[name]) for name, feed in feeds.items() if feed["scope_status"] in texts]


def point(time, value, note="", unusual=False):
    return {"when": time, "value": round(value, 2), "mark": "unusual" if unusual else "usual", "note": note, "href": None}


def chart(title, unit, points, limits=None):
    """One run chart. `limits` is (lower, centre, upper) of the usual level for the full chart, or None."""
    ranges = [] if not limits else [{"first": 0, "last": len(points) - 1, "lower": limits[0], "centre": limits[1],
                                     "upper": limits[2], "outside": sum(p["mark"] == "unusual" for p in points)}]
    return {"title": title, "unit": unit, "points": points, "ranges": ranges}


def charts(sonar, new_problems):
    """The charts at the top of the page. `new_problems` is measures.new_findings_chart(). A chart needs two points."""
    result = []
    problems = [point(when(at), n) for at, n in (sonar or {}).get("open_issues") or [] if n is not None]
    if len(problems) > 1:
        result.append(chart("Open code problems", "problems", problems))
    if new_problems:
        result.append(chart("New code problems for each 1,000 lines", "for each 1,000 lines", [
            point(r["at"], r["rate"], f"{r['new']} new in {r['lines']:,} lines",
                  r["upper"] is not None and not r["lower"] <= r["rate"] <= r["upper"]) for r in new_problems["rows"]]))
    return result


def table(title, line, head, rows):
    return {"title": title, "line": line, "head": head, "rows": [[str(cell) for cell in row] for row in rows]}


def records(feeds, findings):
    """The tables behind a click: each check, the results of the scan and the other sources."""
    checks, sonar = feeds["github_checks"]["data"], feeds["sonar"]["data"]
    result = []
    if checks:
        nightly = (checks.get("nightly") or {}).get("state")
        nightly = f" · nightly test: {nightly}" if nightly else ""
        rules = "" if checks.get("rules_visible", True) else " · The source did not show the branch rules."
        result.append(table("Each automatic check", f"{checks['repo']} · read at {read_time(checks, 'observed_at')}{nightly}{rules}",
                            ["Check", "Result"], [[r["name"], RESULTS.get(r.get("conclusion"), r["conclusion"])] for r in checks["runs"]]))
        security, cover, score = checks.get("codeql"), checks.get("codecov"), checks.get("scorecard")
        result.append(table("Security, test cover and supply chain", None, ["Source", "Value", "Read"], [
            ["Security alerts (CodeQL)", *([count(security["open_total"], "open alert", "open alerts"), when(security["analysis_at"])] if security else ["Unknown", ""])],
            ["Code that the tests run (Codecov)", *([f"{cover['coverage']:.2f}%", when(cover["measured_at"])] if cover else ["Unknown", ""])],
            ["Supply chain score (OpenSSF Scorecard)", *([f"{score['score']} of 10", when(score["scored_at"])] if score else ["Unknown", ""])]]))
    if sonar:
        gate = sonar.get("quality_gate")
        if gate:
            result.append(table("Code scan: pass conditions", f"Scan of {read_time(sonar, 'analysis_at')} · {'Passed' if gate['state'] == 'OK' else 'Not passed'}",
                                ["Condition", "Result", "Measured", "Fails when"],
                                [[measure_name(c["metric"]), "Passed" if c["status"] == "OK" else "Failed", known(c.get("actualValue")),
                                  f"{COMPARE[c['comparator']]} {known(c.get('errorThreshold'))}"] for c in gate["conditions"]]))
        rows = sorted((measure_name(key), value) for key, value in sonar["metrics"].items())
        if findings:
            rows += [(f"Open problems of level {name}", n) for name, n in findings["severities"]]
            rows.append(("Problems that opened again", ", ".join(findings["reopened"]) or "None"))
        rows += [(measure_name(key), "Not reported") for key in sonar.get("unavailable_metrics", [])]
        result.append(table("Code scan: all measures", f"{sonar['component']} · scan of {read_time(sonar, 'analysis_at')}", ["Measure", "Value"], rows))
    return result


def hardest_files(sonar, size=10):
    """The files that take the most effort to read (cognitive complexity), the largest first, as bars. The
    board's own measure has no cognitive complexity, and its files are in the order of their cyclomatic complexity."""
    files = (sonar or {}).get("files") or []
    metric = "cognitive" if any(r.get("cognitive") for r in files) else "cyclomatic"
    rows = sorted((r for r in files if r.get(metric)), key=lambda r: -r[metric])
    return {"title": "Hardest files to change", "full": None, "empty": "No file was measured yet.",
            "bars": [{"name": r["path"], "value": r[metric], "text": f"{r[metric]} points", "href": None,
                      "tone": "plain"} for r in rows[:size]]}


def files(ranking):
    """The complexity of each folder and file, the largest first. `ranking` is operator_measures.rank_rows()."""
    measured = count(ranking["measured"], "file measured", "files measured")
    missing = f" · {count(len(ranking['missing']), 'file has', 'files have')} no value" if ranking["missing"] else ""
    return {"metric": ranking["metric"], "folder": ranking["folder"], "search": ranking["search"],
            "line": f"{measured}{missing}", "rows": [{"name": r["name"], "value": r["value"], "share": r["share"]} for r in ranking["rows"]]}
