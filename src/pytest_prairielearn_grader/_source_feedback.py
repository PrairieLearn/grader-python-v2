"""Translate locations in generated source to student-facing diagnostics."""

import linecache
import re
import traceback
import warnings
from pathlib import Path
from typing import NamedTuple
from typing import NotRequired
from typing import TypedDict


class SourceRange(NamedTuple):
    start: int
    end: int
    name: str
    grader_code: bool = False


class SourceMap(NamedTuple):
    filename: str
    ranges: list[SourceRange]


class SyntaxDiagnostic(TypedDict):
    summary: str
    detail: str
    grader_log: NotRequired[str]
    ambiguous: NotRequired[bool]


def grader_syntax_diagnostic(error: SyntaxError, filename: str, line: int | None, *, ambiguous: bool = False) -> SyntaxDiagnostic:
    summary = "Python reported a syntax error in the grading code."
    if ambiguous:
        summary = (
            "Python found a syntax error while loading your submission. "
            "If you can't find the error in your code, contact course staff so they can check the grading code."
        )
    return {
        "summary": summary,
        "ambiguous": ambiguous,
        "detail": "",
        "grader_log": f"{filename}, line {line}: {type(error).__name__}: {error.msg}",
    }


# CPython sometimes mentions a second line in the diagnostic, for example in "expected an
# indented block after 'if' statement on line 4" or "unterminated string literal (detected at line 4)".
_LINE_REFERENCE = re.compile(r"(?P<prefix> on line | at line )(?P<line>[0-9]+)(?=\)?$)")


def _range_at_line(ranges: list[SourceRange], line: int) -> SourceRange | None:
    return next((part for part in ranges if part.start <= line <= part.end), None)


def _remap_frame(frame: traceback.FrameSummary, source_map: SourceMap) -> traceback.FrameSummary | None:
    """Map a frame in the compiled source to the submission, or return None for code the grader added."""
    if frame.lineno is None:
        return frame

    span = _range_at_line(source_map.ranges, frame.lineno)
    if span is None or span.grader_code:
        return None

    offset = span.start - 1
    filename = frame.filename if offset == 0 and span.name == Path(frame.filename).name else span.name
    if frame.end_lineno is not None and frame.end_lineno > span.end:
        # An expression can span two source ranges. Show only its first line in the submission.
        return traceback.FrameSummary(filename, frame.lineno - offset, frame.name, line=linecache.getline(frame.filename, frame.lineno))

    # Load the source from the compiled file's line cache before changing the location.
    _ = frame.line
    frame.filename = filename
    frame.lineno -= offset
    if frame.end_lineno is not None:
        frame.end_lineno -= offset
    return frame


_GRADER_DIR = Path(__file__).resolve().parent


def _is_within(filename: str, directory: Path) -> bool:
    # Helper modules and setup code are compiled with names like "helper.py" and "<setup>", not paths.
    path = Path(filename)
    return path.is_absolute() and path.resolve().is_relative_to(directory)


def format_runtime_traceback(error: BaseException, source_map: SourceMap | None, student_dir: str | None = None) -> str:
    """
    Format a traceback with every frame from the student's code, so they can see which of their lines
    led to the error. When a library or helper module raised it, the frame that raised it is shown
    too, but not the frames inside the library that led there. Frames from the grader and from code
    it adds around the submission are left out.
    """
    student_path = Path(student_dir).resolve() if student_dir is not None else None

    def student_frames(stack: traceback.StackSummary) -> list[traceback.FrameSummary]:
        frames = []
        for index, frame in enumerate(stack):
            if source_map is not None and frame.filename == source_map.filename:
                if (mapped := _remap_frame(frame, source_map)) is not None:
                    frames.append(mapped)
            elif student_path is not None and _is_within(frame.filename, student_path):
                frames.append(frame)
            elif index == len(stack) - 1 and not _is_within(frame.filename, _GRADER_DIR):
                frames.append(frame)
        return frames

    summary = traceback.TracebackException.from_exception(error)
    pending = [summary]
    while pending:
        current = pending.pop()
        current.stack[:] = student_frames(current.stack)
        pending.extend(current.exceptions or [])
        if current.__cause__ is not None:
            pending.append(current.__cause__)
        if current.__context__ is not None:
            pending.append(current.__context__)
    return "".join(summary.format())


def _probe_syntax(source: str, filename: str) -> SyntaxError | None:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        try:
            compile(source, filename, "exec")
        except SyntaxError as error:
            return error
    return None


def syntax_diagnostic(error: SyntaxError, source: str, filename: str, source_ranges: list[SourceRange] | None) -> SyntaxDiagnostic:
    lines = source.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if source_ranges is None:
        source_ranges = [SourceRange(1, len(lines), Path(filename).name)]

    line = error.lineno or 0
    offset = error.offset
    end_line = error.end_lineno
    end_offset = error.end_offset
    span = _range_at_line(source_ranges, line)

    message = error.msg
    if reference := _LINE_REFERENCE.search(message):
        referenced_line = int(reference["line"])
        is_detection_point = reference["prefix"] == " at line "
        referenced_span = _range_at_line(source_ranges, referenced_line)
        if referenced_span is not None and not referenced_span.grader_code:
            # The next line can be in the footer even though the unfinished statement is in the submission.
            if not is_detection_point and (span is None or span.grader_code):
                line, span = referenced_line, referenced_span
                offset = end_line = end_offset = None
            line_label = f"{reference['prefix']}{referenced_line - referenced_span.start + 1}"
            if referenced_span != span:
                line_label += f" of {referenced_span.name}"
        elif is_detection_point:
            # A string can start in student code and be detected as incomplete in the footer.
            line_label = " at the end of the submission" if span is not None and not span.grader_code else " at end of input"
        elif referenced_span is None:
            line_label = " at the end of the compiled source"
        elif span is None or not span.grader_code:
            # The syntax spans instructor and student code, so the opener alone does not establish the cause.
            return grader_syntax_diagnostic(error, referenced_span.name, referenced_line - referenced_span.start + 1, ambiguous=True)
        else:
            line_label = " in the grading code"
        message = message[: reference.start()] + line_label + message[reference.end() :]

    if span is not None and span.grader_code:
        # An unfinished submission can make the parser stop on an otherwise valid
        # footer. Only move the diagnostic to the submission if the footer parses on
        # its own and removing the failing line exposes an error in student code.
        if any(not part.grader_code and part.end < span.start for part in source_ranges):
            before_error = "\n".join(lines[: line - 1]).rstrip("\n")
            earlier_error = _probe_syntax(before_error, filename)
            if earlier_error is not None:
                earlier_span = _range_at_line(source_ranges, earlier_error.lineno or 0)
                if earlier_span is not None and not earlier_span.grader_code:
                    footer = "\n".join(lines[span.start - 1 :])
                    if _probe_syntax(footer, filename) is None:
                        return syntax_diagnostic(earlier_error, before_error, filename, source_ranges)
                return grader_syntax_diagnostic(error, span.name, line - span.start + 1, ambiguous=True)
        return grader_syntax_diagnostic(error, span.name, line - span.start + 1)

    error_type = type(error)
    summary = f"{error_type.__name__}: {message}"
    if span is None:
        # A separator or EOF in wrapped code gives us no attributable source location.
        if any(part.grader_code for part in source_ranges):
            return grader_syntax_diagnostic(error, Path(filename).name, error.lineno, ambiguous=True)
        return {"summary": summary, "detail": summary}

    if end_line is not None and not line <= end_line <= span.end:
        end_line, end_offset = line, None
    display_line = line - span.start + 1
    display_end_line = end_line - span.start + 1 if end_line else end_line
    location = (span.name, display_line, offset, lines[line - 1], display_end_line, end_offset)
    mapped = error_type(message, location)
    detail = "".join(traceback.format_exception_only(error_type, mapped)).rstrip()
    return {
        "summary": f"{summary} ({span.name}, line {display_line})",
        "detail": detail,
    }
