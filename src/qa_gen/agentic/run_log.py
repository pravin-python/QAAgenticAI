"""Terminal logging and token counting for the agentic testgen pipeline.

Usage (from the pipeline or CLI):

    from src.qa_gen.agentic.run_log import stage_logger, TokenTally

    tally = TokenTally()
    tally.install()           # hooks litellm success_callback

    with stage_logger("context", 1, 4):
        result = run_task_context(...)

    with stage_logger("explore", 2, 4):
        result = run_explore(...)

    tally.print_totals()      # prints grand total after all stages
    tally.uninstall()         # remove the callback

The context manager prints:
  ◆ Stage 1/4 · Context  (reading code for the task)
  ... stage runs ...
  ✔ Stage 1/4 · Context — completed in 12.3 s  │  in 1 234  out 456  total 1 690 tokens

`tally.stage_tokens` is a dict[stage_name -> {"in": int, "out": int, "total": int}].
The tally is accumulated in a threading.local so parallel calls don't collide.
"""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from typing import Any, Dict, Generator, Optional

try:
    from rich.console import Console
    from rich.text import Text

    _console = Console(highlight=False)
    _HAS_RICH = True
except ImportError:
    _console = None  # type: ignore[assignment]
    _HAS_RICH = False

# ---------------------------------------------------------------------------
# Token tally
# ---------------------------------------------------------------------------

_local = threading.local()
_TALLY_ATTR = "_qa_tally"


class TokenTally:
    """Accumulate litellm prompt/completion tokens per stage.

    One `TokenTally` per pipeline run.  Call `install()` before the first stage
    and `uninstall()` once after the last one.  It is safe to nest inside another
    tally (the inner one accumulates independently; the outer one sees nothing).
    """

    def __init__(self) -> None:
        self.stage_tokens: Dict[str, Dict[str, int]] = {}
        self.stage_times: Dict[str, float] = {}   # stage_name -> elapsed seconds
        self._total_in = 0
        self._total_out = 0
        self._active_stage: Optional[str] = None
        self._prev_tally: Optional["TokenTally"] = None
        self._pipeline_start: float = time.perf_counter()

    # ------------------------------------------------------------------
    # litellm callback
    # ------------------------------------------------------------------

    def _on_success(self, kwargs: Any, response: Any, start_time: Any, end_time: Any) -> None:  # noqa: ANN401
        """litellm success_callback signature."""
        try:
            usage = getattr(response, "usage", None)
            if usage is None:
                return
            inp = int(getattr(usage, "prompt_tokens", 0) or 0)
            out = int(getattr(usage, "completion_tokens", 0) or 0)
            self._total_in += inp
            self._total_out += out
            stage = self._active_stage
            if stage:
                rec = self.stage_tokens.setdefault(stage, {"in": 0, "out": 0, "total": 0})
                rec["in"] += inp
                rec["out"] += out
                rec["total"] += inp + out
        except Exception:  # noqa: BLE001
            pass

    def install(self) -> None:
        """Register this tally as the thread-local active tally and add the litellm callback."""
        self._prev_tally = getattr(_local, _TALLY_ATTR, None)
        setattr(_local, _TALLY_ATTR, self)
        try:
            import litellm

            if self._on_success not in litellm.success_callback:
                litellm.success_callback.append(self._on_success)
        except Exception:  # noqa: BLE001
            pass

    def uninstall(self) -> None:
        """Remove the litellm callback and restore the previous tally."""
        try:
            import litellm

            if self._on_success in litellm.success_callback:
                litellm.success_callback.remove(self._on_success)
        except Exception:  # noqa: BLE001
            pass
        setattr(_local, _TALLY_ATTR, self._prev_tally)

    # ------------------------------------------------------------------
    # Totals
    # ------------------------------------------------------------------

    @property
    def total_in(self) -> int:
        return self._total_in

    @property
    def total_out(self) -> int:
        return self._total_out

    @property
    def grand_total(self) -> int:
        return self._total_in + self._total_out

    def push(self, inp: int, out: int, stage: Optional[str] = None) -> None:
        """Directly record token counts (bypasses the litellm callback).

        Called from model_fallback.FallbackLiteLlm which reads usage_metadata
        off ADK LlmResponse objects — the canonical token source when ADK
        wraps LiteLLM in streaming mode.
        """
        try:
            inp = max(0, int(inp or 0))
            out = max(0, int(out or 0))
            if inp == 0 and out == 0:
                return
            self._total_in += inp
            self._total_out += out
            name = stage if stage is not None else self._active_stage
            if name:
                rec = self.stage_tokens.setdefault(name, {"in": 0, "out": 0, "total": 0})
                rec["in"] += inp
                rec["out"] += out
                rec["total"] += inp + out
        except Exception:  # noqa: BLE001
            pass

    def record_stage_time(self, name: str, elapsed: float) -> None:
        """Called by stage_logger to persist elapsed seconds for the summary."""
        self.stage_times[name] = round(elapsed, 1)

    def print_totals(self) -> None:
        """Print a combined per-stage table (time + tokens) and grand totals."""
        total_wall = time.perf_counter() - self._pipeline_start
        _log_info("")
        _log_info("─" * 72)
        _log_info(
            f"[bold]Pipeline complete[/bold]"
            f"  total time [green]{_fmt_time(total_wall)}[/green]"
            f"  │  tokens in [cyan]{self.total_in:,}[/cyan]"
            f"  out [cyan]{self.total_out:,}[/cyan]"
            f"  total [bold cyan]{self.grand_total:,}[/bold cyan]"
        )
        # Collect all stage names in encounter order (stage_tokens is insertion-ordered)
        all_stages = list(dict.fromkeys(list(self.stage_tokens) + list(self.stage_times)))
        if all_stages:
            _log_info("")
            _log_info(
                f"  [dim]{'Stage':<22}  {'Time':>8}  {'In tokens':>10}  {'Out tokens':>10}  {'Total':>10}[/dim]"
            )
            for name in all_stages:
                label = _STAGE_LABELS.get(name, name.title())
                rec = self.stage_tokens.get(name, {})
                t = self.stage_times.get(name)
                t_str = _fmt_time(t) if t is not None else "—"
                _log_info(
                    f"  {label:<22}  {t_str:>8}"
                    f"  {rec.get('in', 0):>10,}"
                    f"  {rec.get('out', 0):>10,}"
                    f"  {rec.get('total', 0):>10,}"
                )
        _log_info("─" * 72)


# ---------------------------------------------------------------------------
# Stage labels and descriptions
# ---------------------------------------------------------------------------

_STAGE_LABELS: Dict[str, str] = {
    "context": "Context",
    "explore": "UI map",
    "probe": "Live probe",
    "design": "Designer",
    "execute": "Executor",
}

_STAGE_DESC: Dict[str, str] = {
    "context": "what the page must do, with code citations",
    "explore": "the elements the cases need, from the templates (no browser)",
    "probe": "one read-only visit of the live pages, to check the UI map against the site",
    "design": "designing test cases, then checking them against code gates (no AI judge; the user approves or rejects)",
    "execute": "running approved cases in a browser",
}


# ---------------------------------------------------------------------------
# Logging helpers
# ---------------------------------------------------------------------------

def _log_info(msg: str) -> None:
    if _HAS_RICH and _console is not None:
        _console.print(msg)
    else:
        import re
        print(re.sub(r"\[/?[a-zA-Z_ ]+\]", "", msg))


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------

def _fmt_time(seconds: float) -> str:
    """Format seconds as 'm ss.s s' when >= 60, else 'ss.s s'."""
    if seconds >= 60:
        m = int(seconds) // 60
        s = seconds - m * 60
        return f"{m}m {s:.1f}s"
    return f"{seconds:.1f}s"


# ---------------------------------------------------------------------------
# Stage context manager
# ---------------------------------------------------------------------------

@contextmanager
def stage_logger(
    name: str,
    num: int,
    total: int,
    *,
    tally: Optional[TokenTally] = None,
) -> Generator[None, None, None]:
    """Context manager that prints start / end banners with timing and token counts.

    Args:
        name:   stage key: 'context', 'explore', 'design', 'execute'
        num:    1-based stage number
        total:  total number of stages this run (3 or 4)
        tally:  the `TokenTally` for this run; if None, the thread-local one is used
    """
    label = _STAGE_LABELS.get(name, name.title())
    desc = _STAGE_DESC.get(name, "")
    prefix = f"Stage {num}/{total} · {label}"

    if tally is None:
        tally = getattr(_local, _TALLY_ATTR, None)

    if tally:
        tally._active_stage = name  # type: ignore[union-attr]

    _log_info(f"\n[bold blue]◆ {prefix}[/bold blue]  [dim]{desc}[/dim]")
    t0 = time.perf_counter()
    exc_info = None
    try:
        yield
    except Exception as exc:
        exc_info = exc
    finally:
        elapsed = time.perf_counter() - t0
        if tally:
            tally._active_stage = None  # type: ignore[union-attr]
            tally.record_stage_time(name, elapsed)
        rec = (tally.stage_tokens.get(name, {}) if tally else {})
        tok_part = ""
        if tally is not None:
            # Always show token counts: if rec exists use it, otherwise show 0s so the user
            # can see when counting is broken rather than the line silently omitting tokens.
            r_in = rec.get("in", 0) if rec else 0
            r_out = rec.get("out", 0) if rec else 0
            r_tot = rec.get("total", 0) if rec else 0
            tok_part = (
                f"  │  in [cyan]{r_in:,}[/cyan]"
                f"  out [cyan]{r_out:,}[/cyan]"
                f"  total [bold cyan]{r_tot:,}[/bold cyan] tokens"
            )
        if exc_info is not None:
            _log_info(
                f"[red]✗ {prefix}[/red] — [red]failed[/red] in {elapsed:.1f} s{tok_part}"
            )
            raise exc_info
        _log_info(
            f"[bold green]✔ {prefix}[/bold green]"
            f" — completed in [green]{elapsed:.1f} s[/green]{tok_part}"
        )

# ---------------------------------------------------------------------------
# Module-level helpers for direct token recording (used by model_fallback)
# ---------------------------------------------------------------------------

def push_tokens(inp: int, out: int) -> None:
    """Push token counts to the active stage tally without going through litellm's callback.

    Call this wherever you have real token counts (e.g. from ADK LlmResponse.usage_metadata).
    Safe to call from any thread; uses the thread-local tally if present.
    """
    tally: Optional[TokenTally] = getattr(_local, _TALLY_ATTR, None)
    if tally is not None:
        tally.push(inp, out)
