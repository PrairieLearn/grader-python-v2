"""Translate compiler locations in generated source to student-facing diagnostics."""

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


class SyntaxDiagnostic(TypedDict):
    summary: str
    detail: str
    grader_log: NotRequired[str]


def grader_syntax_diagnostic(error: SyntaxError, filename: str, line: int | None) -> SyntaxDiagnostic:
    return {
        "summary": "Python reported a syntax error in the grading code.",
        "detail": "",
        "grader_log": f"{filename}, line {line}: {type(error).__name__}: {error.msg}",
    }


# CPython sometimes mentions a second line in the diagnostic, for example in "expected an
# indented block after 'if' statement on line 4" or "unterminated string literal (detected at line 4)".
_LINE_REFERENCE = re.compile(r"(?P<prefix> on line | at line )(?P<line>[0-9]+)(?=\)?$)")


def _range_at_line(ranges: list[SourceRange], line: int) -> SourceRange | None:
    return next((part for part in ranges if part.start <= line <= part.end), None)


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
            # The parser can point at the submission even though the construct started
            # in the wrapper. Treat this boundary error as a grader issue.
            return grader_syntax_diagnostic(error, referenced_span.name, referenced_line - referenced_span.start + 1)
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
        return grader_syntax_diagnostic(error, span.name, line - span.start + 1)

    error_type = type(error)
    summary = f"{error_type.__name__}: {message}"
    if span is None:
        # A separator or EOF can be the first place Python detects incomplete input.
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
