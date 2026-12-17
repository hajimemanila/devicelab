"""Pure notification triage, filtering, and OTP extraction helpers."""

from __future__ import annotations

import re
import re._parser as _re_parser
from typing import Any

MAX_REGEX_LENGTH = 200
MAX_NOTIFICATIONS_LIMIT = 100
MAX_NOTIFICATION_REGEX_TEXT_LENGTH = 4096
MAX_FINITE_REPEAT = 100
MAX_ADJACENT_UNBOUNDED_REPEATS = 2
MAX_TOTAL_UNBOUNDED_REPEATS = 4

_REPEAT_OPS = frozenset(
    {
        _re_parser.MAX_REPEAT,
        _re_parser.MIN_REPEAT,
        _re_parser.POSSESSIVE_REPEAT,
    }
)
_DISALLOWED_BACKREF_OPS = frozenset(
    {
        _re_parser.GROUPREF,
        _re_parser.GROUPREF_EXISTS,
    }
)
_DISALLOWED_LOOKAROUND_OPS = frozenset(
    {
        _re_parser.ASSERT,
        _re_parser.ASSERT_NOT,
    }
)

_EXCLUDED_YEARS: frozenset[str] = frozenset({str(year) for year in range(2024, 2031)})
_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_DATE_RE = re.compile(r"(?<!\d)\d{4}[-/.]\d{1,2}[-/.]\d{1,2}(?!\d)")
_TIME_RE = re.compile(r"(?<!\d)\d{1,2}:\d{2}(?::\d{2})?(?!\d)")
_PHONE_RE = re.compile(
    r"(?<!\w)(?:\+\d{1,3}[\s.-]?)?(?:\(\d{1,4}\)[\s.-]?|\d{1,4}[\s.-])\d{2,4}[\s.-]\d{3,4}(?!\w)"
    r"|(?<!\d)\d{3}-\d{4}(?!\d)"
)
_OTP_CUE_RE = re.compile(
    r"(?i)(?:otp|passcode|pin\b|verification|verify|auth(?:entication)?|security\s*code|"
    r"login\s*code|one[-\s]?time|2fa|mfa|code\b|token\b|"
    r"確認コード|認証コード|認証番号|認証|セキュリティコード|ワンタイム|パスコード|"
    r"暗証番号|ログイン|トークン|コード)"
)
_CANDIDATE_RE = re.compile(r"(?<!\d)(\d{3}-\d{3}|\d{4,8})(?!\d)")
_PREFIX_NOISE_CHARS = frozenset({"#", "¥", "$", "€", "£"})
_SUFFIX_NOISE_RE = re.compile(r"^\s*(?:円|usd|jpy|eur|px|ms|kb|mb|gb|%|歳|名|件)\b", re.IGNORECASE)
_BARE_CODE_RE = re.compile(r"\A(?:\d{3}-\d{3}|\d{4,8})\Z")


def _is_any_only(subpattern: Any) -> bool:
    """Return True if a parsed subpattern reduces to a single wildcard ANY token."""
    items = list(subpattern)
    if len(items) != 1:
        return False
    op, av = items[0]
    if op == _re_parser.ANY:
        return True
    if op == _re_parser.SUBPATTERN:
        return _is_any_only(av[3])
    if op == _re_parser.ATOMIC_GROUP:
        return _is_any_only(av)
    return False


def _validate_regex_subpattern(
    subpattern: Any,
    *,
    in_repeat: bool,
    adjacent_unbounded: int,
    adjacent_any_unbounded: int,
    total_unbounded: int,
) -> tuple[int, int, int]:
    """Recursively validate a parsed regex AST against ReDoS constructs."""
    for op, av in subpattern:
        if op in _DISALLOWED_BACKREF_OPS:
            raise ValueError("Invalid regex: backreferences are not allowed")
        if op in _DISALLOWED_LOOKAROUND_OPS:
            raise ValueError("Invalid regex: lookaround assertions are not allowed")

        if op in _REPEAT_OPS:
            if in_repeat:
                raise ValueError("Invalid regex: nested quantifiers are not allowed")
            min_count, max_count, inner = av
            is_unbounded = max_count == _re_parser.MAXREPEAT
            if min_count > MAX_FINITE_REPEAT or (
                not is_unbounded and max_count > MAX_FINITE_REPEAT
            ):
                raise ValueError(
                    f"Invalid regex: repetition bound exceeds maximum of {MAX_FINITE_REPEAT}"
                )
            _validate_regex_subpattern(
                inner,
                in_repeat=True,
                adjacent_unbounded=0,
                adjacent_any_unbounded=0,
                total_unbounded=0,
            )
            if is_unbounded:
                adjacent_unbounded += 1
                total_unbounded += 1
                if _is_any_only(inner):
                    adjacent_any_unbounded += 1
                    if adjacent_any_unbounded > 1:
                        raise ValueError(
                            "Invalid regex: adjacent unbounded wildcards are not allowed"
                        )
                else:
                    adjacent_any_unbounded = 0
                if adjacent_unbounded > MAX_ADJACENT_UNBOUNDED_REPEATS:
                    raise ValueError(
                        "Invalid regex: excessive adjacent unbounded quantifiers are not allowed"
                    )
                if total_unbounded > MAX_TOTAL_UNBOUNDED_REPEATS:
                    raise ValueError(
                        "Invalid regex: excessive unbounded quantifiers are not allowed"
                    )
            else:
                adjacent_unbounded = 0
                adjacent_any_unbounded = 0
            continue

        if op == _re_parser.BRANCH:
            if in_repeat:
                raise ValueError("Invalid regex: quantified alternations are not allowed")
            _, branches = av
            max_adj = adjacent_unbounded
            max_any = adjacent_any_unbounded
            max_total = total_unbounded
            for branch in branches:
                b_adj, b_any, b_total = _validate_regex_subpattern(
                    branch,
                    in_repeat=False,
                    adjacent_unbounded=adjacent_unbounded,
                    adjacent_any_unbounded=adjacent_any_unbounded,
                    total_unbounded=total_unbounded,
                )
                max_adj = max(max_adj, b_adj)
                max_any = max(max_any, b_any)
                max_total = max(max_total, b_total)
            adjacent_unbounded = max_adj
            adjacent_any_unbounded = max_any
            total_unbounded = max_total
            continue

        if op == _re_parser.SUBPATTERN:
            _, _, _, inner = av
            adjacent_unbounded, adjacent_any_unbounded, total_unbounded = (
                _validate_regex_subpattern(
                    inner,
                    in_repeat=in_repeat,
                    adjacent_unbounded=adjacent_unbounded,
                    adjacent_any_unbounded=adjacent_any_unbounded,
                    total_unbounded=total_unbounded,
                )
            )
            continue

        if op == _re_parser.ATOMIC_GROUP:
            adjacent_unbounded, adjacent_any_unbounded, total_unbounded = (
                _validate_regex_subpattern(
                    av,
                    in_repeat=in_repeat,
                    adjacent_unbounded=adjacent_unbounded,
                    adjacent_any_unbounded=adjacent_any_unbounded,
                    total_unbounded=total_unbounded,
                )
            )
            continue

        if op == _re_parser.AT:
            # Zero-width anchors do not separate adjacent unbounded quantifiers.
            continue

        adjacent_unbounded = 0
        adjacent_any_unbounded = 0

    return adjacent_unbounded, adjacent_any_unbounded, total_unbounded


def _validate_regex_ast(regex: str, flags: int) -> None:
    try:
        parsed = _re_parser.parse(regex, flags)
    except re.error as exc:
        raise ValueError(f"Invalid regex expression: {exc}") from exc
    _validate_regex_subpattern(
        parsed,
        in_repeat=False,
        adjacent_unbounded=0,
        adjacent_any_unbounded=0,
        total_unbounded=0,
    )


def compile_notification_regex(regex: str | None) -> re.Pattern[str] | None:
    """Validate and compile an optional notification regex filter, guarding against ReDoS."""
    if regex is None:
        return None
    if not isinstance(regex, str):
        raise ValueError(f"Invalid regex: {regex!r} (must be a string)")
    if regex == "":
        return None
    if len(regex) > MAX_REGEX_LENGTH:
        raise ValueError(
            f"Invalid regex: length {len(regex)} exceeds maximum of {MAX_REGEX_LENGTH}"
        )
    _validate_regex_ast(regex, re.IGNORECASE)
    try:
        return re.compile(regex, re.IGNORECASE)
    except re.error as exc:
        raise ValueError(f"Invalid regex expression: {exc}") from exc


def _mask_noisy_spans(text: str) -> str:
    def _blank(match: re.Match[str]) -> str:
        return " " * len(match.group(0))

    masked = _URL_RE.sub(_blank, text)
    masked = _DATE_RE.sub(_blank, masked)
    masked = _TIME_RE.sub(_blank, masked)
    return _PHONE_RE.sub(_blank, masked)


def extract_otp_codes(text: str) -> list[str]:
    """Extract 4-8 digit verification/OTP codes while suppressing common numeric false positives."""
    if not isinstance(text, str):
        return []
    stripped = text.strip()
    if not stripped:
        return []

    if _BARE_CODE_RE.fullmatch(stripped):
        normalized = stripped.replace("-", "")
        return [] if normalized in _EXCLUDED_YEARS else [normalized]

    masked = _mask_noisy_spans(stripped)
    cue_spans = [m.span() for m in _OTP_CUE_RE.finditer(masked)]
    if not cue_spans:
        return []

    prioritized: list[tuple[int, int, str]] = []
    for match in _CANDIDATE_RE.finditer(masked):
        start, end = match.span()
        normalized = match.group(1).replace("-", "")
        if normalized in _EXCLUDED_YEARS:
            continue
        if start > 0 and masked[start - 1] in _PREFIX_NOISE_CHARS:
            continue
        if _SUFFIX_NOISE_RE.match(masked[end : end + 8]):
            continue

        near_cue = any(
            (cue_start - 24 <= start <= cue_end + 40) for cue_start, cue_end in cue_spans
        )
        priority = 0 if near_cue else 1
        prioritized.append((priority, start, normalized))

    prioritized.sort(key=lambda item: (item[0], item[1]))
    seen: set[str] = set()
    codes: list[str] = []
    for _, _, code in prioritized:
        if code not in seen:
            seen.add(code)
            codes.append(code)
    return codes


def _validate_optional_str(name: str, value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Invalid {name}: {value!r} (must be a string)")
    cleaned = value.strip()
    return cleaned or None


def triage_notifications(
    notifications: list[dict[str, Any]],
    *,
    package: str | None = None,
    query: str | None = None,
    regex: str | None = None,
    otp_only: bool = False,
    limit: int = 50,
) -> dict[str, Any]:
    """Filter notifications and enrich matched records with extracted OTP codes.

    `package` performs a case-insensitive substring match against each notification's
    `pkg` field (matching both exact package names and substrings), `query` performs
    a case-insensitive substring match across `title` and `text`, and `regex` matches
    against `f"{title}\\n{text}"`.
    """
    if not isinstance(notifications, list):
        raise ValueError("notifications must be a list of notification dictionaries")
    if not isinstance(otp_only, bool):
        raise ValueError(f"Invalid otp_only: {otp_only!r} (must be a boolean)")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > 100:
        raise ValueError(
            f"Invalid limit: {limit!r} (must be an integer between 1 and {MAX_NOTIFICATIONS_LIMIT})"
        )

    pkg_filter = _validate_optional_str("package", package)
    pkg_needle = pkg_filter.lower() if pkg_filter is not None else None
    query_filter = _validate_optional_str("query", query)
    query_needle = query_filter.lower() if query_filter is not None else None
    compiled_regex = compile_notification_regex(regex)

    matched_items: list[dict[str, Any]] = []
    for raw_item in notifications:
        if not isinstance(raw_item, dict):
            continue
        pkg = str(raw_item.get("pkg") or "")
        title = str(raw_item.get("title") or "")
        text = str(raw_item.get("text") or "")

        if pkg_needle is not None and pkg_needle not in pkg.lower():
            continue
        combined = f"{title}\n{text}"
        if query_needle is not None and query_needle not in combined.lower():
            continue
        if compiled_regex is not None and not compiled_regex.search(
            combined[:MAX_NOTIFICATION_REGEX_TEXT_LENGTH]
        ):
            continue

        otp_codes = extract_otp_codes(combined)
        if otp_only and not otp_codes:
            continue

        enriched = dict(raw_item)
        enriched["otp_codes"] = otp_codes
        matched_items.append(enriched)

    sliced_items = matched_items[:limit]
    seen_otps: set[str] = set()
    otp_candidates: list[str] = []
    for item in sliced_items:
        for code in item["otp_codes"]:
            if code not in seen_otps:
                seen_otps.add(code)
                otp_candidates.append(code)

    return {
        "items": sliced_items,
        "total": len(notifications),
        "matched": len(matched_items),
        "otp_candidates": otp_candidates,
    }
