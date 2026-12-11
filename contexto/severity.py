"""Incident severity classification — HIGH / MEDIUM / LOW.

The default policy is keyword-based (money/auth paths are HIGH). Teams can
override it per file-path pattern with a YAML file pointed to by
SEVERITY_RULES_PATH:

    high_count_threshold: 5      # hits before any incident escalates to HIGH
    medium_count_threshold: 2    # hits before any incident escalates to MEDIUM
    rules:                       # first matching pattern wins
      - pattern: "services/ledger/*"
        severity: HIGH           # floor: never reported lower than this
      - pattern: "tests/*"
        max_severity: LOW        # ceiling: never reported higher than this
      - pattern: "*auth_fixtures*"
        severity: LOW            # an explicit floor replaces the keyword check

Patterns are shell-style globs (``*`` also crosses ``/``), matched
case-insensitively against the traced file path with ``\\`` normalised to
``/``. A pattern without a leading ``/`` or ``*`` also matches when the path
merely ends with it, so ``services/ledger/*`` matches both
``services/ledger/post.py`` and ``/srv/app/services/ledger/post.py``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


_CRITICAL_FILE_KEYWORDS = (
    "billing",
    "payment",
    "pricing",
    "user_service",
    "auth",
    "checkout",
    "invoice",
)

_COMMON_RUNTIME_ERRORS = (
    "ValueError",
    "TypeError",
    "KeyError",
    "AttributeError",
    "IndexError",
    "RuntimeError",
)

HIGH_THRESHOLD = 5
MEDIUM_THRESHOLD = 2

LEVELS = ("LOW", "MEDIUM", "HIGH")
_RANK = {level: i for i, level in enumerate(LEVELS)}


@dataclass(frozen=True)
class SeverityRule:
    pattern: str
    severity: str | None = None
    max_severity: str | None = None

    def matches(self, normalized_path: str) -> bool:
        pat = self.pattern.replace("\\", "/").lower()
        if fnmatchcase(normalized_path, pat):
            return True
        if not pat.startswith(("/", "*")):
            return fnmatchcase(normalized_path, "*/" + pat)
        return False


@dataclass(frozen=True)
class SeverityPolicy:
    rules: tuple[SeverityRule, ...] = field(default_factory=tuple)
    high_count_threshold: int = HIGH_THRESHOLD
    medium_count_threshold: int = MEDIUM_THRESHOLD

    def match(self, file_path: str) -> SeverityRule | None:
        return self.match_with_index(file_path)[1]

    def match_with_index(self, file_path: str) -> tuple[int, SeverityRule | None]:
        """Return (index, rule) of the first matching rule, or (-1, None)."""
        normalized = (file_path or "").replace("\\", "/").lower()
        for i, rule in enumerate(self.rules):
            if rule.matches(normalized):
                return i, rule
        return -1, None


DEFAULT_POLICY = SeverityPolicy()


def _level(value: Any, where: str) -> str | None:
    if value is None:
        return None
    level = str(value).strip().upper()
    if level not in _RANK:
        raise ValueError(f"{where}: severity must be one of {', '.join(LEVELS)}, got {value!r}")
    return level


def _threshold(raw: dict[str, Any], key: str, default: int) -> int:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"severity rules: {key} must be a positive integer, got {value!r}")
    return value


def policy_from_dict(raw: dict[str, Any] | None) -> SeverityPolicy:
    """Validate a parsed rules document and build a SeverityPolicy.

    Raises ValueError with a pointer to the offending entry, so a typo in the
    YAML fails the pipeline at startup instead of silently mis-ranking
    incidents later.
    """
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("severity rules: top level must be a mapping")
    unknown = set(raw) - {"rules", "high_count_threshold", "medium_count_threshold"}
    if unknown:
        raise ValueError(f"severity rules: unknown key(s) {', '.join(sorted(unknown))}")

    high = _threshold(raw, "high_count_threshold", HIGH_THRESHOLD)
    medium = _threshold(raw, "medium_count_threshold", MEDIUM_THRESHOLD)
    if medium > high:
        raise ValueError(
            f"severity rules: medium_count_threshold ({medium}) must not exceed "
            f"high_count_threshold ({high})"
        )

    entries = raw.get("rules") or []
    if not isinstance(entries, list):
        raise ValueError("severity rules: 'rules' must be a list")

    rules: list[SeverityRule] = []
    for i, entry in enumerate(entries):
        where = f"severity rules[{i}]"
        if not isinstance(entry, dict):
            raise ValueError(f"{where}: each rule must be a mapping")
        extra = set(entry) - {"pattern", "severity", "max_severity"}
        if extra:
            raise ValueError(f"{where}: unknown key(s) {', '.join(sorted(extra))}")
        pattern = entry.get("pattern")
        if not isinstance(pattern, str) or not pattern.strip():
            raise ValueError(f"{where}: 'pattern' is required")
        floor = _level(entry.get("severity"), where)
        ceiling = _level(entry.get("max_severity"), where)
        if floor is None and ceiling is None:
            raise ValueError(f"{where}: set 'severity' and/or 'max_severity'")
        if floor and ceiling and _RANK[floor] > _RANK[ceiling]:
            raise ValueError(f"{where}: severity {floor} is above max_severity {ceiling}")
        rules.append(SeverityRule(pattern.strip(), floor, ceiling))

    return SeverityPolicy(tuple(rules), high, medium)


def load_policy(path: str | None) -> SeverityPolicy:
    """Load SEVERITY_RULES_PATH; an empty path means the built-in defaults."""
    if not path:
        return DEFAULT_POLICY
    import yaml

    file = Path(path)
    if not file.is_file():
        raise ValueError(f"SEVERITY_RULES_PATH points to a missing file: {path}")
    return policy_from_dict(yaml.safe_load(file.read_text(encoding="utf-8")))


def parse_policy_text(text: str) -> SeverityPolicy:
    """Validate rules YAML given as a string (e.g. pasted into the dashboard).

    Same checks as load_policy(), but YAML syntax errors are raised as
    ValueError too, so a caller can report every kind of bad input one way.
    """
    import yaml

    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValueError(f"severity rules: invalid YAML: {exc}") from exc
    return policy_from_dict(raw)


def classify(
    file_path: str,
    error_count: int,
    error_type: str,
    policy: SeverityPolicy | None = None,
) -> str:
    """Return 'HIGH', 'MEDIUM', or 'LOW' for an incident.

    Without a matching rule:
      HIGH   — file touches money/auth paths OR seen >= high_count_threshold times.
      MEDIUM — >= medium_count_threshold hits OR a common runtime error type.
      LOW    — first occurrence with no critical context.
    A matching rule's ``severity`` floor replaces the keyword check, and its
    ``max_severity`` ceiling clamps the final result. A ceiling-only rule keeps
    the keyword floor, so capping a billing file at MEDIUM yields MEDIUM.
    """
    return explain(file_path, error_count, error_type, policy)[0]


def explain(
    file_path: str,
    error_count: int,
    error_type: str,
    policy: SeverityPolicy | None = None,
) -> tuple[str, str]:
    """Like classify(), but also return a one-line reason naming what decided it.

    The reason names the single deciding factor — the matched rule (by its
    ``rules[i]`` index and pattern, same numbering as validation errors), the
    critical-path keyword, the hit-count threshold, or the error type — so
    "why is this LOW?" can be answered from Slack or the dashboard without
    reading the rules file. When the floor and the hit-count signal agree, the
    floor is credited, since it would hold even on a first occurrence.
    """
    policy = policy or DEFAULT_POLICY
    index, rule = policy.match_with_index(file_path)
    rule_ref = f'rules[{index}] "{rule.pattern}"' if rule is not None else ""

    if rule is not None and rule.severity is not None:
        floor, floor_why = rule.severity, f"{rule_ref} sets floor {rule.severity}"
    else:
        fp_lower = (file_path or "").lower()
        keyword = next((kw for kw in _CRITICAL_FILE_KEYWORDS if kw in fp_lower), None)
        if keyword:
            floor, floor_why = "HIGH", f"critical path keyword '{keyword}'"
        else:
            floor, floor_why = "LOW", ""

    error_type = error_type or ""
    if error_count >= policy.high_count_threshold:
        computed = "HIGH"
        computed_why = f"file seen {error_count}x (>= {policy.high_count_threshold})"
    elif error_count >= policy.medium_count_threshold:
        computed = "MEDIUM"
        computed_why = f"file seen {error_count}x (>= {policy.medium_count_threshold})"
    elif any(error_type.startswith(e) for e in _COMMON_RUNTIME_ERRORS):
        computed, computed_why = "MEDIUM", f"{error_type} is a common runtime error"
    else:
        computed, computed_why = "LOW", ""

    if _RANK[floor] >= _RANK[computed]:
        result, why = floor, floor_why
    else:
        result, why = computed, computed_why
    why = why or "no critical keyword, rule, or repeat hits"

    if rule is not None and rule.max_severity is not None:
        if _RANK[result] > _RANK[rule.max_severity]:
            why = f"{rule_ref} caps at {rule.max_severity} (would be {result}: {why})"
            result = rule.max_severity
    return result, why


def reclassify(
    rows: list[dict[str, Any]], policy: SeverityPolicy
) -> list[dict[str, Any]]:
    """Re-run explain() on stored inputs; return only rows whose result moved.

    Uses the error_type and hit count recorded when each incident was first
    classified, so the only thing that can change the answer is the policy.
    Recurrences since then are deliberately not folded in: a rules edit
    should not double as a silent "escalate everything that kept firing".
    """
    changes = []
    for row in rows:
        new_sev, new_reason = explain(
            row["file_path"],
            int(row["classified_error_count"]),
            row["error_type"],
            policy,
        )
        if new_sev == row["severity"] and new_reason == row["severity_reason"]:
            continue
        changes.append(
            {
                "incident_id": row["incident_id"],
                "file_path": row["file_path"],
                "old_severity": row["severity"],
                "new_severity": new_sev,
                "old_reason": row["severity_reason"],
                "new_reason": new_reason,
            }
        )
    return changes


def preview_reclassification(
    rows: list[dict[str, Any]], legacy: int, policy: SeverityPolicy
) -> dict[str, Any]:
    """What applying ``policy`` would do to stored incidents, without doing it.

    Runs the exact replay the pipeline runs on a rules reload (reclassify()),
    so the preview cannot drift from what actually happens. Rows need the
    same columns as ContextStore.get_classification_inputs(), including
    digest state: an incident still waiting in the LOW digest that would move
    up is counted as ``would_alert``, because the pipeline pulls it out of the
    digest and sends it to Slack on its own. Downgrades never alert.
    """
    changes = reclassify(rows, policy)
    by_id = {r["incident_id"]: r for r in rows}
    transitions: dict[str, int] = {}
    level_changes = []
    would_alert = 0
    for ch in changes:
        if ch["old_severity"] == ch["new_severity"]:
            continue
        key = f"{ch['old_severity']}->{ch['new_severity']}"
        transitions[key] = transitions.get(key, 0) + 1
        row = by_id[ch["incident_id"]]
        pending_digest = bool(row.get("digest_queued_at")) and not row.get("digested_at")
        alert = ch["new_severity"] != "LOW" and pending_digest
        would_alert += alert
        level_changes.append({**ch, "would_alert": alert})
    order = {lvl: i for i, lvl in enumerate(LEVELS)}
    level_changes.sort(
        key=lambda c: (-order.get(c["new_severity"], -1), c["file_path"] or "")
    )
    return {
        "rule_count": len(policy.rules),
        "high_count_threshold": policy.high_count_threshold,
        "medium_count_threshold": policy.medium_count_threshold,
        "checked": len(rows),
        "legacy_skipped": legacy,
        "level_changes": level_changes,
        "reason_only": len(changes) - len(level_changes),
        "transitions": transitions,
        "would_alert": would_alert,
    }


class PolicyReloader:
    """Serve the current SEVERITY_RULES_PATH policy, re-reading it when it changes.

    The pipeline asks for ``current()`` once per poll tick. That costs one
    ``stat()``: the file is only re-parsed when its (mtime_ns, size, inode)
    signature differs from the last one tried, so editors that save by
    atomic rename (new inode, same second) are still picked up.

    Startup stays strict — the constructor raises on a bad file, exactly like
    ``load_policy`` — but a bad edit *at runtime* never takes the pipeline
    down or silently reverts to the built-in keyword policy: the last policy
    that validated keeps serving, and the error is reported once per bad
    revision of the file (not once per tick). Deleting the file is treated
    the same way. Fixing the file is picked up on the next tick.
    """

    def __init__(self, path: str | None, *, log=print) -> None:
        self.path = path or ""
        self._log = log
        self.policy = load_policy(self.path)
        self.reloads = 0
        self.last_error: str | None = None
        self.loaded_at = _utc_now_iso()
        self.error_at: str | None = None
        self._attempted_sig = self._signature()

    def status(self) -> dict:
        """Snapshot of what the reloader is serving, for persisting to the dashboard.

        Plain values only, so the pipeline can compare successive snapshots
        with ``==`` and write to SQLite only when something actually changed.
        ``last_error``/``error_at`` describe the most recent *rejected* revision
        and are cleared as soon as a good revision is read again.
        """
        return {
            "path": self.path,
            "rule_count": len(self.policy.rules),
            "high_count_threshold": self.policy.high_count_threshold,
            "medium_count_threshold": self.policy.medium_count_threshold,
            "loaded_at": self.loaded_at,
            "reloads": self.reloads,
            "last_error": self.last_error,
            "error_at": self.error_at,
        }

    def _reject(self, error: str) -> None:
        self.last_error = error
        self.error_at = _utc_now_iso()

    def _signature(self) -> tuple[int, int, int] | None:
        if not self.path:
            return None
        try:
            st = Path(self.path).stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size, st.st_ino)

    def current(self) -> SeverityPolicy:
        if not self.path:
            return self.policy
        sig = self._signature()
        if sig == self._attempted_sig:
            return self.policy
        self._attempted_sig = sig

        if sig is None:
            self._reject(f"{self.path} is missing")
            self._log(
                f"[ContextO] severity rules: {self.path} is missing; "
                f"keeping last good policy ({len(self.policy.rules)} rules)"
            )
            return self.policy
        try:
            new_policy = load_policy(self.path)
        except Exception as e:  # noqa: BLE001 — YAML errors aren't ValueErrors
            self._reject(str(e))
            self._log(
                f"[ContextO] severity rules: reload of {self.path} rejected ({e}); "
                f"keeping last good policy ({len(self.policy.rules)} rules)"
            )
            return self.policy

        self.last_error = None
        self.error_at = None
        if new_policy == self.policy:
            self._log(f"[ContextO] severity rules: {self.path} touched, rules unchanged")
            return self.policy
        old_count = len(self.policy.rules)
        self.policy = new_policy
        self.reloads += 1
        self.loaded_at = _utc_now_iso()
        self._log(
            f"[ContextO] severity rules: reloaded {self.path} "
            f"({old_count} -> {len(new_policy.rules)} rules, thresholds "
            f"HIGH>={new_policy.high_count_threshold} MEDIUM>={new_policy.medium_count_threshold})"
        )
        return self.policy
