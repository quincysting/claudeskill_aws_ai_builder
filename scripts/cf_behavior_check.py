#!/usr/bin/env python3
"""CloudFront cache-behavior checker: which behavior serves a path, and what's wrong with the list.

- `match(path, behaviors)`: the behavior CloudFront uses for a request path. Behaviors are tried in order and
  the first match wins; `*` matches any run of characters (including `/`), `?` exactly one; matching is
  case-sensitive, the leading `/` is optional, and the query string is ignored. `.`, `..` and `//` are
  normalized RFC 3986-style; percent-encoding (`%69mages`) is not decoded.
- `lint(behaviors)`: invalid or duplicate patterns, literal patterns such as `/images` (that serves only the
  path `/images`, not `/images/logo.png`), behaviors shadowed by an earlier one (a heuristic: it tests sample
  paths built from the later pattern), legacy TTLs out of order, Min TTL above 0 (caches even what the origin
  marks no-store), and legacy settings where a cache policy would do.
- `build_behavior(...)` / `build_cache_policy(...)`: a CacheBehavior item (legacy TTLs or a CachePolicyId) for
  update-distribution, or a CachePolicyConfig for create-cache-policy.
- `behaviors_from_config(doc)`: the ordered behaviors plus the default from get-distribution-config output.

CLI (input: `aws cloudfront get-distribution-config --id ID > dist.json`, the whole response or just
DistributionConfig, UTF-8 or UTF-16 with BOM):
    python cf_behavior_check.py match dist.json /images /images/logo.png    # JSON rows: path, behavior, origin
    python cf_behavior_check.py lint dist.json                              # findings on stderr
    python cf_behavior_check.py build --pattern '/images/*' --origin-id ORIGIN --default 120 --max 120
    python cf_behavior_check.py build --cache-policy-name images-2min --default 120 --max 120
    python cf_behavior_check.py build --pattern '/images/*' --origin-id ORIGIN --cache-policy-id POLICY_ID
Git Bash rewrites arguments that start with '/' into Windows paths: set MSYS_NO_PATHCONV=1 or drop the leading
'/' (it is optional). `match` and `build` refuse a path that looks rewritten.

Exit codes: 0 ok (warnings allowed), 1 lint errors (nothing printed on stdout), 2 bad arguments or input.
Python 3.10+, standard library only. Test: python -m pytest -q test_cf_behavior_check.py
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from typing import Sequence

MAX_PATTERN = 255
_ALLOWED = re.compile(r"[A-Za-z0-9_\-.*$/~\"'@:+&?]+")  # documented set (fullmatch); '?' is the wildcard
ONE_YEAR = 31_536_000


class InputError(ValueError):
    """Bad user input (exit code 2)."""


@dataclass(frozen=True)
class Finding:
    level: str  # error | warn | info
    code: str
    message: str

    def __str__(self) -> str:
        return f"{self.level.upper()} {self.code}: {self.message}"


@dataclass(frozen=True)
class Behavior:
    pattern: str  # "*" for the default behavior
    min_ttl: int | None = None
    default_ttl: int | None = None
    max_ttl: int | None = None
    cache_policy_id: str | None = None
    legacy: bool = False
    origin: str = ""
    is_default: bool = False  # set by behaviors_from_config; else the last "*" counts as the default


def _split(behaviors: Sequence[Behavior]) -> tuple[list[Behavior], Behavior | None]:
    """(ordered non-default behaviors, default behavior or None)."""
    flagged = [b for b in behaviors if b.is_default]
    default = flagged[0] if flagged else next((b for b in reversed(behaviors) if b.pattern == "*"), None)
    return [b for b in behaviors if b is not default], default


def _strip_slash(pattern: str) -> str:
    return pattern[1:] if pattern.startswith("/") else pattern


def pattern_regex(pattern: str) -> re.Pattern[str]:
    """`*` = 0+ characters (including '/'), `?` = exactly 1; case-sensitive; leading '/' optional."""
    body = "".join(".*" if c == "*" else "." if c == "?" else re.escape(c) for c in _strip_slash(pattern))
    return re.compile(body, re.DOTALL)


def normalize_path(path: str) -> str:
    """Drop query/fragment, collapse '//' and resolve '.'/'..' (RFC 3986 remove_dot_segments)."""
    path = path.split("?", 1)[0].split("#", 1)[0]
    segs = path.split("/")
    out: list[str] = []
    for seg in segs:
        if seg in ("", "."):
            continue
        if seg == "..":
            if out:
                out.pop()
            continue
        out.append(seg)
    trailing = "/" if out and segs[-1] in ("", ".", "..") else ""  # "/a/b/.." -> "a/" like RFC 3986
    return "/".join(out) + trailing


def validate_pattern(pattern: str) -> list[Finding]:
    findings = []
    if not pattern or len(pattern) > MAX_PATTERN:
        findings.append(Finding("error", "pattern.length", f"{pattern!r}: path pattern must be 1-{MAX_PATTERN} chars"))
    elif not _ALLOWED.fullmatch(pattern):
        findings.append(Finding("error", "pattern.chars", f"{pattern!r}: only A-Z a-z 0-9 _ - . * $ / ~ \" ' @ : + & ?"))
    return findings


def match(path: str, behaviors: Sequence[Behavior]) -> Behavior:
    """First behavior whose pattern matches the normalized path; the default ('*') otherwise."""
    target = normalize_path(path)
    ordered, default = _split(behaviors)
    for b in ordered:
        if pattern_regex(b.pattern).fullmatch(target):
            return b
    if default is None:
        raise InputError("no default ('*') behavior")
    return default


def _samples(pattern: str) -> tuple[str, str]:
    """Two paths the pattern matches ('*' as 0 and 2 chars, '?' as 1), built from a char no pattern has."""
    p = _strip_slash(pattern).replace("?", "\x00")
    return p.replace("*", ""), p.replace("*", "\x00\x00")


def lint(behaviors: Sequence[Behavior]) -> list[Finding]:
    findings: list[Finding] = []
    seen: dict[str, int] = {}
    ordered, _ = _split(behaviors)
    for i, b in enumerate(ordered):
        findings += validate_pattern(b.pattern)
        key = _strip_slash(b.pattern)
        if key in seen:
            findings.append(Finding("error", "pattern.duplicate", f"{b.pattern!r} repeats behavior #{seen[key]}"))
        seen.setdefault(key, i)
        if "*" not in b.pattern and "?" not in b.pattern:
            findings.append(Finding("warn", "pattern.literal",
                                    f"{b.pattern!r} has no wildcard, so it matches only that exact path "
                                    f"(not {b.pattern.rstrip('/')}/file.jpg); use {b.pattern.rstrip('/')}/* "
                                    "for a folder"))
        example = _strip_slash(b.pattern).replace("*", "x").replace("?", "x")
        for j, earlier in enumerate(ordered[:i]):
            rx = pattern_regex(earlier.pattern)
            if earlier.pattern != b.pattern and all(rx.fullmatch(s) for s in _samples(b.pattern)):
                findings.append(Finding("warn", "pattern.shadowed",
                                        f"{b.pattern!r} (#{i}) is probably unreachable: earlier {earlier.pattern!r} "
                                        f"(#{j}) already matches paths like {example!r}; move it up"))
                break
    for b in behaviors:
        findings += _lint_ttls(b)
    return findings


def _lint_ttls(b: Behavior) -> list[Finding]:
    name = "default behavior" if b.is_default else repr(b.pattern)
    if b.cache_policy_id and b.legacy:
        return [Finding("error", "ttl.both", f"{name}: a behavior uses a cache policy OR legacy settings, not both")]
    if not b.legacy:
        return []
    if b.min_ttl is None or b.default_ttl is None or b.max_ttl is None:
        return [Finding("error", "ttl.missing", f"{name}: legacy settings need MinTTL, DefaultTTL and MaxTTL")]
    lo, mid, hi = b.min_ttl, b.default_ttl, b.max_ttl
    findings = [Finding("info", "ttl.legacy", f"{name}: legacy cache settings; AWS recommends a cache policy")]
    if min(lo, mid, hi) < 0:
        findings.append(Finding("error", "ttl.negative", f"{name}: TTLs must be >= 0"))
    elif not lo <= mid <= hi:
        findings.append(Finding("error", "ttl.order", f"{name}: need MinTTL <= DefaultTTL <= MaxTTL, got {lo}/{mid}/{hi}"))
    if lo > 0:
        findings.append(Finding("warn", "ttl.min_overrides",
                                f"{name}: MinTTL {lo} > 0 caches objects even when the origin says "
                                "no-cache/no-store/private"))
    if lo == mid == hi == 0:
        findings.append(Finding("info", "ttl.disabled", f"{name}: all TTLs 0 = caching disabled"))
    elif mid != hi:
        findings.append(Finding("info", "ttl.split",
                                f"{name}: DefaultTTL {mid} applies when the origin sends no Cache-Control/Expires, "
                                f"MaxTTL {hi} caps origin max-age"))
    return findings


def _int(v: object, field: str) -> int | None:
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, int):
        raise InputError(f"{field} must be an integer, got {v!r}")
    return v


def behaviors_from_config(doc: dict) -> list[Behavior]:
    """CacheBehaviors (in order) + DefaultCacheBehavior from get-distribution-config output."""
    cfg = doc.get("DistributionConfig", doc) if isinstance(doc, dict) else None
    if not isinstance(cfg, dict) or not isinstance(cfg.get("DefaultCacheBehavior"), dict):
        raise InputError("expected get-distribution-config JSON with DistributionConfig.DefaultCacheBehavior")

    def one(raw: object, pattern: str, is_default: bool = False) -> Behavior:
        if not isinstance(raw, dict):
            raise InputError(f"cache behavior must be an object, got {raw!r}")
        return Behavior(pattern=pattern, min_ttl=_int(raw.get("MinTTL"), "MinTTL"),
                        default_ttl=_int(raw.get("DefaultTTL"), "DefaultTTL"),
                        max_ttl=_int(raw.get("MaxTTL"), "MaxTTL"), cache_policy_id=raw.get("CachePolicyId"),
                        legacy="ForwardedValues" in raw, origin=str(raw.get("TargetOriginId", "")),
                        is_default=is_default)

    behaviors = cfg.get("CacheBehaviors") or {}
    items = (behaviors.get("Items") or []) if isinstance(behaviors, dict) else None
    if not isinstance(items, list):
        raise InputError("CacheBehaviors must be an object with an Items list")
    out = [one(raw, str(raw.get("PathPattern", "")) if isinstance(raw, dict) else "") for raw in items]
    out.append(one(cfg["DefaultCacheBehavior"], "*", is_default=True))
    return out


def build_behavior(pattern: str, origin_id: str, min_ttl: int = 0, default_ttl: int = 86_400,
                   max_ttl: int = ONE_YEAR, *, cache_policy_id: str | None = None,
                   compress: bool = True) -> tuple[dict, list[Finding]]:
    """A CacheBehavior item: legacy TTL settings (what the console's legacy cache settings create), or a cache policy."""
    if not pattern:
        raise InputError("--pattern is required for a behavior")
    if not origin_id:
        raise InputError("origin id is required")
    item = {
        "PathPattern": pattern,
        "TargetOriginId": origin_id,
        "ViewerProtocolPolicy": "redirect-to-https",
        "AllowedMethods": {"Quantity": 2, "Items": ["HEAD", "GET"],
                           "CachedMethods": {"Quantity": 2, "Items": ["HEAD", "GET"]}},
        "Compress": compress,
        "TrustedSigners": {"Enabled": False, "Quantity": 0},
        "SmoothStreaming": False,
        "FieldLevelEncryptionId": "",
        "LambdaFunctionAssociations": {"Quantity": 0},
        "FunctionAssociations": {"Quantity": 0},
    }
    if cache_policy_id:
        return {**item, "CachePolicyId": cache_policy_id}, validate_pattern(pattern)
    b = Behavior(pattern, min_ttl, default_ttl, max_ttl, legacy=True, origin=origin_id)
    legacy = {"ForwardedValues": {"QueryString": False, "Cookies": {"Forward": "none"},
                                  "Headers": {"Quantity": 0}, "QueryStringCacheKeys": {"Quantity": 0}},
              "MinTTL": min_ttl, "DefaultTTL": default_ttl, "MaxTTL": max_ttl}
    return {**item, **legacy}, lint([b])


def build_cache_policy(name: str, min_ttl: int, default_ttl: int, max_ttl: int) -> tuple[dict, list[Finding]]:
    """CachePolicyConfig for `aws cloudfront create-cache-policy` (the recommended route)."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", name):
        raise InputError(f"cache policy name {name!r}: 1-128 of A-Z a-z 0-9 _ -")
    findings = [f for f in _lint_ttls(Behavior("policy", min_ttl, default_ttl, max_ttl, legacy=True))
                if f.code != "ttl.legacy"]
    cfg = {"Name": name, "MinTTL": min_ttl, "DefaultTTL": default_ttl, "MaxTTL": max_ttl,
           "ParametersInCacheKeyAndForwardedToOrigin": {
               # cache-key settings make no sense (and may be rejected) when caching is disabled
               "EnableAcceptEncodingGzip": max_ttl > 0, "EnableAcceptEncodingBrotli": max_ttl > 0,
               "HeadersConfig": {"HeaderBehavior": "none"},
               "CookiesConfig": {"CookieBehavior": "none"},
               "QueryStringsConfig": {"QueryStringBehavior": "none"}}}
    return cfg, findings


def _load(path: str) -> list[Behavior]:
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
        # Windows PowerShell 5.1 `> file` writes UTF-16 with a BOM
        text = raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8-sig")
        doc = json.loads(text)
    except (OSError, ValueError, RecursionError) as exc:  # ValueError covers JSON and Unicode errors
        raise InputError(f"cannot read {path}: {exc}") from None
    return behaviors_from_config(doc)


def _or(value: int | None, fallback: int) -> int:
    return fallback if value is None else value


def _reject_mangled(value: str) -> None:
    if re.match(r"[A-Za-z]:[/\\]", value):
        raise InputError(f"{value!r} looks like a Windows path: Git Bash rewrote a leading '/'; "
                         "set MSYS_NO_PATHCONV=1 or drop the leading '/'")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("match", help="which behavior serves each path")
    m.add_argument("config")
    m.add_argument("paths", nargs="+")
    lt = sub.add_parser("lint", help="lint the behaviors of a distribution config")
    lt.add_argument("config")
    bd = sub.add_parser("build", help="emit CacheBehavior or CachePolicyConfig JSON")
    bd.add_argument("--pattern", default="")
    bd.add_argument("--origin-id", default="")
    bd.add_argument("--min", type=int, help="MinTTL (default 0)")
    bd.add_argument("--default", type=int, help="DefaultTTL (default 86400)")
    bd.add_argument("--max", type=int, help=f"MaxTTL (default {ONE_YEAR})")
    policy = bd.add_mutually_exclusive_group()
    policy.add_argument("--cache-policy-name", help="emit a CachePolicyConfig (no --pattern needed)")
    policy.add_argument("--cache-policy-id", help="emit a behavior that uses this cache policy (no TTL flags)")
    args = parser.parse_args(argv)
    try:
        if args.cmd == "match":
            behaviors = _load(args.config)
            findings: list[Finding] = []
            rows = []
            for p in args.paths:
                _reject_mangled(p)
                b = match(p, behaviors)
                rows.append({"path": p, "normalized": normalize_path(p), "behavior": b.pattern,
                             "default": b.is_default, "origin": b.origin})
            output = json.dumps(rows, indent=2)
        elif args.cmd == "lint":
            behaviors = _load(args.config)
            findings = lint(behaviors)
            output = json.dumps([b.pattern for b in behaviors])
        else:
            given = [v for v in (args.min, args.default, args.max) if v is not None]
            ttls = (_or(args.min, 0), _or(args.default, 86_400), _or(args.max, ONE_YEAR))
            if args.cache_policy_name:
                cfg, findings = build_cache_policy(args.cache_policy_name, *ttls)
                output = json.dumps(cfg, indent=2)
            else:
                if args.cache_policy_id and given:
                    raise InputError("TTL flags don't apply with --cache-policy-id (the policy holds the TTLs)")
                _reject_mangled(args.pattern)
                item, findings = build_behavior(args.pattern, args.origin_id, *ttls,
                                                cache_policy_id=args.cache_policy_id)
                output = json.dumps(item, indent=2)
    except InputError as exc:
        print(f"ERROR input: {exc}", file=sys.stderr)
        return 2
    for f in findings:
        print(f, file=sys.stderr)
    if any(f.level == "error" for f in findings):
        return 1
    print(output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
