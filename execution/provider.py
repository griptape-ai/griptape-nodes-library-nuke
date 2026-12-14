from __future__ import annotations

import enum
from dataclasses import dataclass, field


class JobStatus(enum.Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass
class JobResult:
    handle: str
    status: JobStatus
    return_code: int
    outputs: dict[str, str] = field(default_factory=dict)
    stderr_tail: list[str] = field(default_factory=list)
    stdout_diagnostics: list[str] = field(default_factory=list)
    completion_error: str | None = None
    stderr_diagnostics: list[tuple[int, str]] = field(default_factory=list)
    # Counts lines omitted from both diagnostic streams. The stderr tail is separate.
    omitted_log_lines: int = 0
