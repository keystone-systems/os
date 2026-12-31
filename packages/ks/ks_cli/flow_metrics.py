"""Unified flow measurement (spans, milestones, diagnostics) for `ks update`.

Provides a single structured view of the entire `ks update` lifecycle from
repo sync through preflight, approval handoff, build/copy, activation, and
heartbeat verification — usable by both humans (compact waterfall table on
stderr) and agents (machine-readable `--json` report + `timings.jsonl`).
"""

from __future__ import annotations

import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Literal

Severity = Literal["error", "warning", "info"]
SpanStatus = Literal["ok", "error", "skipped"]


@dataclass(frozen=True, slots=True)
class Diagnostic:
    """Actionable preflight or flow finding for humans and agents."""

    code: str
    severity: Severity
    message: str
    host: str | None = None
    remediation: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "host": self.host,
            "message": self.message,
            "remediation": self.remediation,
        }


@dataclass(frozen=True, slots=True)
class FlowSpan:
    """Timed execution span for a single phase of the update flow."""

    name: str
    start_ms: int
    duration_ms: int
    status: SpanStatus = "ok"
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "startMs": self.start_ms,
            "durationMs": self.duration_ms,
            "status": self.status,
        }
        if self.detail:
            out["detail"] = self.detail
        return out


class FlowTracker:
    """Monotonic span, milestone, and diagnostic collector for one `ks update` run."""

    def __init__(self, *, clock: Any = time.monotonic) -> None:
        self._clock = clock
        self.started_at: float = float(clock())
        self.spans: list[FlowSpan] = []
        self.diagnostics: list[Diagnostic] = []
        self.milestones_ms: dict[str, int | None] = {
            "approvalReadyMs": None,
            "authHandoffMs": None,
            "approvalSignMs": None,
            "approvalVerifiedMs": None,
        }

    def elapsed_ms(self) -> int:
        return int(round(max(0.0, float(self._clock()) - self.started_at) * 1000))

    def mark_milestone(self, name: str) -> None:
        now_ms = self.elapsed_ms()
        if name == "approvalReady" and self.milestones_ms["approvalReadyMs"] is None:
            self.milestones_ms["approvalReadyMs"] = now_ms
        elif name == "authHandoff" and self.milestones_ms["authHandoffMs"] is None:
            self.milestones_ms["authHandoffMs"] = now_ms
        elif name == "signed":
            handoff = self.milestones_ms["authHandoffMs"]
            self.milestones_ms["approvalSignMs"] = (
                max(0, now_ms - handoff) if handoff is not None else now_ms
            )
        elif name == "approvalVerified":
            self.milestones_ms["approvalVerifiedMs"] = now_ms

    def add_diagnostic(
        self,
        code: str,
        severity: Severity,
        message: str,
        *,
        host: str | None = None,
        remediation: str | None = None,
    ) -> Diagnostic:
        diag = Diagnostic(
            code=code,
            severity=severity,
            message=message,
            host=host,
            remediation=remediation,
        )
        self.diagnostics.append(diag)
        return diag

    def record_span(
        self,
        name: str,
        *,
        start_ms: int,
        duration_ms: int,
        status: SpanStatus = "ok",
        detail: str = "",
    ) -> FlowSpan:
        span = FlowSpan(
            name=name,
            start_ms=max(0, start_ms),
            duration_ms=max(0, duration_ms),
            status=status,
            detail=detail,
        )
        self.spans.append(span)
        return span

    @contextmanager
    def span(self, name: str, *, detail: str = "") -> Iterator[dict[str, str]]:
        start = self.elapsed_ms()
        meta: dict[str, str] = {"detail": detail, "status": "ok"}
        try:
            yield meta
        except BaseException as exc:
            meta["status"] = "error"
            if not meta.get("detail"):
                meta["detail"] = str(exc).splitlines()[0][:120] if str(exc) else type(exc).__name__
            raise
        finally:
            end = self.elapsed_ms()
            status = meta.get("status", "ok")
            if status not in ("ok", "error", "skipped"):
                status = "ok"
            self.record_span(
                name,
                start_ms=start,
                duration_ms=max(0, end - start),
                status=status,  # type: ignore[arg-type]
                detail=meta.get("detail", ""),
            )

    @property
    def error_count(self) -> int:
        return sum(1 for d in self.diagnostics if d.severity == "error")

    @property
    def warning_count(self) -> int:
        return sum(1 for d in self.diagnostics if d.severity == "warning")

    def summary_counts(self) -> dict[str, int]:
        return {
            "errors": self.error_count,
            "warnings": self.warning_count,
            "info": sum(1 for d in self.diagnostics if d.severity == "info"),
        }

    def to_report(
        self,
        *,
        ok: bool,
        dry_run: bool,
        fleet: str,
        revision: str,
        signed_plan: bool,
        deferred_eligible: bool,
        hosts: Mapping[str, Mapping[str, Any]],
        phases_ms: Mapping[str, int | None],
    ) -> dict[str, Any]:
        total_ms = self.elapsed_ms()
        merged_phases: dict[str, int | None] = {
            **phases_ms,
            **{k: v for k, v in self.milestones_ms.items() if v is not None},
            "totalMs": total_ms,
        }
        return {
            "schemaVersion": 2,
            "ok": ok,
            "dryRun": dry_run,
            "fleet": fleet,
            "revision": revision,
            "signedPlan": signed_plan,
            "deferredEligible": deferred_eligible,
            "hosts": {h: dict(info) for h, info in hosts.items()},
            "diagnostics": [d.to_dict() for d in self.diagnostics],
            "summary": self.summary_counts(),
            "spans": [s.to_dict() for s in self.spans],
            "phasesMs": merged_phases,
        }


def _fmt_ms(ms: int) -> str:
    if ms < 1000:
        return f"{ms}ms"
    return f"{ms / 1000:.2f}s"


def render_flow_summary(tracker: FlowTracker, *, title: str = "ks: flow timing") -> str:
    """Render a compact, readable phase breakdown + diagnostics summary."""
    total_ms = max(1, tracker.elapsed_ms())
    lines: list[str] = []
    if tracker.diagnostics:
        counts = tracker.summary_counts()
        lines.append(
            f"ks: preflight — {counts['errors']} error(s), "
            f"{counts['warnings']} warning(s), {counts['info']} info"
        )
        for d in tracker.diagnostics:
            prefix = f"{d.severity.upper()} [{d.code}]"
            target = f" ({d.host})" if d.host else ""
            lines.append(f"  {prefix}{target}: {d.message}")
            if d.remediation:
                lines.append(f"    fix: {d.remediation}")

    if tracker.spans:
        parts = []
        for s in tracker.spans:
            tag = "" if s.status == "ok" else f"/{s.status}"
            pct = int(round((s.duration_ms / total_ms) * 100))
            parts.append(f"{s.name}{tag} {_fmt_ms(s.duration_ms)} ({pct}%)")
        handoff_ms = tracker.milestones_ms.get("authHandoffMs")
        handoff_str = f" · auth_handoff {_fmt_ms(handoff_ms)}" if handoff_ms is not None else ""
        lines.append(f"{title} — " + " · ".join(parts) + f"{handoff_str} · total {_fmt_ms(total_ms)}")
    return "\n".join(lines)
