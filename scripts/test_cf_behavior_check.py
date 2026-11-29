"""Self-test for cf_behavior_check.py. No AWS needed.

Run: python -m pytest -q test_cf_behavior_check.py
"""
import json

import pytest

from cf_behavior_check import (
    Behavior, InputError, behaviors_from_config, build_behavior, build_cache_policy, lint, main, match,
    normalize_path, validate_pattern,
)

ORIGIN = "example-bucket.s3.us-east-1.amazonaws.com"
CACHING_OPTIMIZED = "658327ea-f89d-4fab-a63d-7e88639e58f6"  # AWS managed policy Managed-CachingOptimized

# the shape `aws cloudfront get-distribution-config` returns after adding a literal "/images" behavior
CONFIG = {"ETag": "E2EXAMPLE", "DistributionConfig": {
    "CacheBehaviors": {"Quantity": 1, "Items": [{
        "PathPattern": "/images", "TargetOriginId": ORIGIN, "ForwardedValues": {"QueryString": False},
        "MinTTL": 0, "DefaultTTL": 120, "MaxTTL": 120}]},
    "DefaultCacheBehavior": {"TargetOriginId": ORIGIN, "CachePolicyId": CACHING_OPTIMIZED}}}


def codes(findings):
    return {f.code for f in findings}


# ------------------------------------------------------------ matching

def test_literal_images_behavior_matches_only_that_path():
    behaviors = behaviors_from_config(CONFIG)
    assert [b.pattern for b in behaviors] == ["/images", "*"]
    assert match("/images", behaviors).pattern == "/images"
    assert match("/images/logo.png", behaviors).pattern == "*"            # the folder is NOT covered
    assert match("/reports/annual-report.v1.pdf", behaviors).pattern == "*"


@pytest.mark.parametrize("pattern,path,hit", [
    ("images/*", "/images/a/b.png", True),          # '*' crosses '/'
    ("/images/*", "images/x", True),                # leading slash optional on both sides
    ("images/*.jpg", "/images/LOGO.JPG", False),    # case-sensitive
    ("a??.jpg", "/ant.jpg", True),
    ("a??.jpg", "/an.jpg", False),
    ("*.doc*", "/x.docx", True),
    ("images/*", "/images/a.png?v=1", True),        # query string ignored
    ("a/b*", "/a/b/..?c=1", False),                 # normalized to /a -> not a/b*
    ("a*", "/a/b/..?c=1", True),
    ("img/*", "//img//x.png", True),                # duplicate slashes collapsed
    ("images/*", "/images/x/..", True),             # RFC 3986: "/images/x/.." -> "/images/"
    ("images/*", "/images/.", True),
])
def test_wildcards_and_normalization(pattern, path, hit):
    behaviors = [Behavior(pattern), Behavior("*")]
    assert (match(path, behaviors).pattern == pattern) is hit


def test_first_match_wins_and_normalize_path():
    behaviors = [Behavior("images/*.jpg"), Behavior("images/*"), Behavior("*.gif"), Behavior("*")]
    assert match("/images/sample.gif", behaviors).pattern == "images/*"   # the AWS doc example
    assert normalize_path("/a/./b/../c//d/") == "a/c/d/"
    assert normalize_path("/a/b/..") == "a/" and normalize_path("/..") == ""
    assert match("/x", [Behavior("x")]).pattern == "x"
    # a non-default "*" behavior is an ordinary first-match behavior ("*" == "/*" per the docs)
    star = [Behavior("*", origin="A"), Behavior("images/*", origin="B"), Behavior("*", origin="D", is_default=True)]
    assert match("/images/x.png", star).origin == "A"
    assert "pattern.shadowed" in codes(lint(star))
    with pytest.raises(InputError):  # no match and no default behavior
        match("/y", [Behavior("x")])


# --------------------------------------------------------------- lint

def test_lint_literal_pattern_config():
    found = codes(lint(behaviors_from_config(CONFIG)))
    assert found == {"pattern.literal", "ttl.legacy"}


def test_lint_shadowing_duplicates_and_chars():
    behaviors = [Behavior("images/*"), Behavior("images/*.jpg"), Behavior("/images/*"), Behavior("bad pattern"),
                 Behavior("*")]
    found = codes(lint(behaviors))
    assert {"pattern.shadowed", "pattern.duplicate", "pattern.chars"} <= found
    assert "pattern.shadowed" not in codes(lint([Behavior("*/x"), Behavior("docs/*"), Behavior("*")]))
    assert "pattern.shadowed" not in codes(lint([Behavior("a?"), Behavior("a*"), Behavior("*")]))  # a* serves "a"
    assert "pattern.chars" in codes(validate_pattern("images/*\n"))


@pytest.mark.parametrize("ttls,code,level", [
    ((0, 200, 120), "ttl.order", "error"),
    ((-1, 0, 0), "ttl.negative", "error"),
    ((60, 120, 120), "ttl.min_overrides", "warn"),
    ((0, 0, 0), "ttl.disabled", "info"),
    ((0, 120, 3600), "ttl.split", "info"),
    ((None, 0, 0), "ttl.missing", "error"),
])
def test_ttl_rules(ttls, code, level):
    findings = lint([Behavior("x/*", *ttls, legacy=True), Behavior("*")])
    assert any(f.code == code and f.level == level for f in findings)


def test_cache_policy_and_legacy_conflict_and_long_pattern():
    assert "ttl.both" in codes(lint([Behavior("*", 0, 0, 0, cache_policy_id="p", legacy=True)]))
    assert "pattern.length" in codes(lint([Behavior("a" * 256), Behavior("*")]))


# -------------------------------------------------------------- build

def test_build_literal_behavior_and_better_pattern():
    item, findings = build_behavior("/images", ORIGIN, 0, 120, 120)
    assert item["PathPattern"] == "/images" and (item["MinTTL"], item["DefaultTTL"], item["MaxTTL"]) == (0, 120, 120)
    assert item["ForwardedValues"]["Cookies"] == {"Forward": "none"}
    assert "pattern.literal" in codes(findings)
    _, findings = build_behavior("/images/*", ORIGIN, 0, 120, 120)
    assert "pattern.literal" not in codes(findings)
    with pytest.raises(InputError):
        build_behavior("/images/*", "", 0, 1, 2)
    with pytest.raises(InputError):
        build_behavior("", ORIGIN)
    item, findings = build_behavior("/images/*", ORIGIN, cache_policy_id=CACHING_OPTIMIZED)
    assert item["CachePolicyId"] and "ForwardedValues" not in item and "MinTTL" not in item and not findings


def test_build_cache_policy():
    cfg, findings = build_cache_policy("images-2min", 0, 120, 120)
    params = cfg["ParametersInCacheKeyAndForwardedToOrigin"]
    assert cfg["MaxTTL"] == 120 and params["HeadersConfig"] == {"HeaderBehavior": "none"}
    assert params["EnableAcceptEncodingGzip"] is True
    assert "ttl.legacy" not in codes(findings)
    cfg, _ = build_cache_policy("no-cache", 0, 0, 0)
    assert cfg["ParametersInCacheKeyAndForwardedToOrigin"]["EnableAcceptEncodingBrotli"] is False
    with pytest.raises(InputError):
        build_cache_policy("bad name", 0, 1, 2)


def test_cli(tmp_path, capsys):
    cfg = tmp_path / "dist.json"
    cfg.write_text(json.dumps(CONFIG), encoding="utf-8")
    assert main(["match", str(cfg), "/images", "/images/logo.png"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [r["behavior"] for r in rows] == ["/images", "*"]
    assert main(["lint", str(cfg)]) == 0
    assert "WARN pattern.literal" in capsys.readouterr().err
    assert main(["build", "--pattern", "/images/*", "--origin-id", ORIGIN, "--max", "120", "--default", "120"]) == 0
    assert json.loads(capsys.readouterr().out)["MaxTTL"] == 120
    assert main(["build", "--pattern", "/x/*", "--origin-id", ORIGIN, "--min", "0", "--default", "500",
                 "--max", "120"]) == 1
    assert capsys.readouterr().out == ""
    assert main(["build", "--pattern", "/x/*", "--cache-policy-name", "p1", "--default", "60", "--max", "120"]) == 0
    capsys.readouterr()
    assert main(["build", "--origin-id", ORIGIN]) == 2                       # behavior needs --pattern
    assert main(["build", "--cache-policy-name", "p1", "--default", "60", "--max", "120"]) == 0   # no --pattern
    assert json.loads(capsys.readouterr().out)["Name"] == "p1"
    assert main(["build", "--pattern", "/x/*", "--origin-id", ORIGIN, "--cache-policy-id", "abc", "--min", "5"]) == 2
    with pytest.raises(SystemExit):
        main(["build", "--cache-policy-name", "p1", "--cache-policy-id", "abc"])
    capsys.readouterr()
    assert main(["match", str(cfg), "C:/Program Files/Git/images"]) == 2     # what Git Bash makes of /images
    assert main(["build", "--pattern", "C:/Git/images", "--origin-id", ORIGIN]) == 2
    assert "Git Bash" in capsys.readouterr().err
    utf16 = tmp_path / "ps51.json"                                           # PowerShell 5.1 `>` output
    utf16.write_text(json.dumps(CONFIG), encoding="utf-16")
    assert main(["lint", str(utf16)]) == 0
    capsys.readouterr()
    assert main(["lint", str(tmp_path / "missing.json")]) == 2


@pytest.mark.parametrize("doc", [
    {}, [], {"DefaultCacheBehavior": "x"},
    {"DefaultCacheBehavior": {}, "CacheBehaviors": {"Items": [1]}},
    {"DefaultCacheBehavior": {}, "CacheBehaviors": [1]},
    {"DefaultCacheBehavior": {"MinTTL": "abc", "ForwardedValues": {}}},
    {"DefaultCacheBehavior": {"MinTTL": True, "ForwardedValues": {}}},
    {"DefaultCacheBehavior": {"MaxTTL": 1.9, "ForwardedValues": {}}},
])
def test_cli_bad_config_is_input_error(tmp_path, capsys, doc):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(doc), encoding="utf-8")
    assert main(["lint", str(bad)]) == 2
    assert "ERROR input" in capsys.readouterr().err


# ------------------------------------------------------------ end to end
import os  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "cf_behavior_check.py"
FIX = HERE / "fixtures" / "cf_behavior_check"
ENV = {**os.environ, "MSYS_NO_PATHCONV": "1", "PYTHONDONTWRITEBYTECODE": "1"}


def run(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *args], cwd=HERE, env=ENV, capture_output=True, text=True,
                          timeout=60)


def test_e2e_cli_match_lint_build_on_fixtures():
    literal = str(FIX / "literal_pattern.json")
    m = run("match", literal, "images", "images/logo.png")  # no leading '/': it is optional, and Git Bash leaves it alone
    assert m.returncode == 0, m.stderr
    assert [r["behavior"] for r in json.loads(m.stdout)] == ["/images", "*"]   # the folder falls through to default
    lt = run("lint", literal)
    assert lt.returncode == 0 and "WARN pattern.literal" in lt.stderr
    bad_ttl = run("lint", str(FIX / "ttl_out_of_order.json"))
    assert bad_ttl.returncode == 1 and "ERROR ttl.order" in bad_ttl.stderr and bad_ttl.stdout == ""
    no_default = run("lint", str(FIX / "no_default_behavior.json"))
    assert no_default.returncode == 2 and "ERROR input" in no_default.stderr
    built = run("build", "--pattern", "images/*", "--origin-id", ORIGIN, "--default", "120", "--max", "120")
    assert built.returncode == 0 and json.loads(built.stdout)["MaxTTL"] == 120
