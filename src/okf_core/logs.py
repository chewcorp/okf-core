"""Log file (``log.md``) parsing, rendering, and loading for OKF bundles."""

from __future__ import annotations

import datetime
import enum
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from okf_core.config import BundleConfig
from okf_core.documents import ValidationFinding
from okf_core.hooks import hookimpl
from okf_core.manifest import _is_excluded
from okf_core.markdown_engine import MARKDOWN as _MARKDOWN
from okf_core.markdown_engine import link_children as _link_children
from okf_core.markdown_engine import parse_inline_children as _parse_inline_children
from okf_core.markdown_engine import render_inline_children as _render_inline_children
from okf_core.markdown_engine import render_span as _render_prose
from okf_core.markdown_engine import token_line as _token_line
from okf_core.patching import (
    DocumentChangePlan,
    DocumentChangePlanningError,
    DocumentChangeResult,
    apply_document_change,
    plan_document_change_from_reader,
)
from okf_core.paths import ConceptPathError, concept_id_to_path, path_to_concept_id

_DATE_FORM = re.compile(r"\d{4}-\d{2}-\d{2}")
_MALFORMED_DATE_HEADING_PREFIX = "skipped malformed date heading"
_LOG_HAS_FRONTMATTER = "log.md has no frontmatter"
_LOG_KEY_LINE = re.compile(r"^[A-Za-z_][\w.-]*:")
_LOG_UNTERMINATED_KEY_LINE = re.compile(r"^[A-Za-z_][\w-]*\s*:")
_ATX_HEADING = re.compile(r"^ {0,3}#{1,6}(?:[ \t]|$)")
_SETEXT_H1_UNDERLINE = re.compile(r"=+")


@dataclass(frozen=True)
class LogEntry:
    """A single log entry.

    ``label`` is the leading bold convention word (``Update``, ``Creation``,
    ``Deprecation``, ...) when the entry follows the ``**Word**: ...``
    convention described in the OKF spec's Log Files section; it is ``None``
    for plain-prose entries. ``text`` is the entry's prose with the label
    prefix (if any) removed, rendered back to Markdown source -- embedded
    links and other inline markup have their content preserved (not
    resolved), though re-rendering can canonicalize formatting details such
    as a link title's quoting style.
    """

    text: str
    label: str | None = None


@dataclass(frozen=True)
class LogDateSection:
    """A single ``## YYYY-MM-DD`` date heading and its entries."""

    date: str
    entries: tuple[LogEntry, ...]


@dataclass(frozen=True)
class LogParseProblem:
    """A non-fatal problem encountered while parsing a log.md file."""

    date: str | None
    line: int | None
    message: str


@dataclass(frozen=True)
class ParsedLog:
    """Structured representation of a parsed log.md file."""

    title: str | None
    sections: tuple[LogDateSection, ...]
    problems: tuple[LogParseProblem, ...] = ()


class _SectionState(enum.Enum):
    """Which of three phases of a log.md document ``parse_log`` is in.

    Distinguishes "no date heading seen yet" (``PREAMBLE``) from "inside an
    open, valid date section" (``IN_SECTION``, where ``current_date`` on the
    parse state carries the date) from "inside a section whose heading was
    malformed and therefore never opened" (``IN_SKIPPED_SECTION``). The bug
    this replaces used ``current_date is None`` to mean both ``PREAMBLE`` and
    ``IN_SKIPPED_SECTION`` -- so an ``h1`` landing after a malformed date
    heading was indistinguishable from one landing in the preamble, and
    could be silently dropped or misread as the document title. Making the
    three states explicit removes that ambiguity: every (phase, block kind)
    pair is handled by its own case in ``_dispatch_block``.
    """

    PREAMBLE = "preamble"
    IN_SECTION = "in_section"
    IN_SKIPPED_SECTION = "in_skipped_section"


class BlockKind(enum.Enum):
    """The structural shape of a ``_partition_top_level_blocks`` block.

    Purely about markdown-it token shape, not log.md semantics: an ``h1``
    heading, an ``h2`` heading, a bullet list, or anything else.
    """

    HEADING_H1 = "heading_h1"
    HEADING_H2 = "heading_h2"
    BULLET_LIST = "bullet_list"
    OTHER = "other"


@dataclass(frozen=True)
class TopLevelBlock:
    """One top-level block produced by ``_partition_top_level_blocks``.

    ``start``/``end`` are token indices (``end`` exclusive) spanning the
    block, already resolved past any nested content via
    ``_skip_matching_block``'s level/nesting walk. ``inline_text`` is the
    heading's rendered text for ``HEADING_H1``/``HEADING_H2`` blocks, and
    ``None`` for every other kind. ``token`` is the block's own opening (or
    self-contained) token, kept only so a stray-block report can describe
    it (``_stray_block_descriptor`` needs its type/tag).
    """

    kind: BlockKind
    start: int
    end: int
    line: int | None
    inline_text: str | None
    token: Any


@dataclass
class _ParseState:
    """Mutable accumulator threaded through ``_dispatch_block`` calls.

    ``phase``/``current_date`` are the explicit state ``_SectionState``
    replaces ``current_date is None`` overloading with; ``current_date`` is
    only meaningful while ``phase is _SectionState.IN_SECTION``.
    ``current_entries`` accumulates the presently-open section's entries and
    is reset by ``_close_open_section`` at every section boundary.
    """

    title: str | None = None
    phase: _SectionState = _SectionState.PREAMBLE
    current_date: str | None = None
    sections: list[LogDateSection] = field(default_factory=list)
    current_entries: list[LogEntry] = field(default_factory=list)
    problems: list[LogParseProblem] = field(default_factory=list)


def parse_log(content: str) -> ParsedLog:
    """Parse a log.md body into a title, date sections, and entries.

    Parsing runs in two phases. First, ``_partition_top_level_blocks`` walks
    the raw markdown-it token stream once and groups it into a flat list of
    top-level ``TopLevelBlock`` objects, each classified by shape alone (an
    ``h1`` heading, an ``h2`` heading, a bullet list, or anything else) --
    this pass knows nothing about log.md semantics. Second, that block list
    is walked once with explicit state: which of three phases
    (``_SectionState``) the parse is currently in -- before any date heading
    (preamble), inside a valid open date section, or inside a section whose
    heading was malformed -- rather than overloading ``current_date is
    None`` to mean two different things. Every (phase, block kind)
    combination is handled by its own case in ``_dispatch_block``, so no
    block type/position combination is reachable only by falling through an
    unrelated guard.

    ``# Title`` is captured as ``.title`` only when it is the first ``h1``
    seen while still in the preamble (before any ``## YYYY-MM-DD`` heading);
    a second preamble ``h1`` is preamble content like any other and does not
    replace it. Once the document has moved past the preamble -- whether
    into a valid date section or a malformed one -- any further ``h1`` is
    uniformly reported as a stray block (see below) and never captured as or
    merged into ``.title``, however many date headings, valid or malformed,
    intervene.

    A leading thematic break before a heading is not frontmatter unless
    a key-shaped line appears before the next ``---``.

    Each ``## YYYY-MM-DD`` heading starts a date section; headings that are
    not valid ISO 8601 ``YYYY-MM-DD`` calendar dates are reported as
    ``LogParseProblem`` objects and that section's entries are skipped
    rather than raising. Entries, and any other non-heading content, that
    appear before the first date heading or under a malformed date heading
    are silently ignored -- they belong to no valid section, and there is no
    date to attribute a problem to. Each bullet-list item under a valid,
    open date section becomes a ``LogEntry``; a leading ``**Word**: `` bold
    prefix is captured as ``.label`` and stripped from ``.text``, otherwise
    ``.label`` is ``None`` and ``.text`` is the full rendered prose. A
    "loose" item's second and later paragraphs are folded into that same
    entry's ``.text`` (space-joined) rather than dropped. Any block-level
    construct other than the expected ``## YYYY-MM-DD`` date heading and the
    entry bullet list -- a bare paragraph, fenced or indented code block,
    thematic break, any heading (including an out-of-place ``# Title``-
    shaped ``h1``, ATX or setext), raw HTML block, or blockquote -- placed
    directly under an *open, valid* date heading is reported as a
    ``LogParseProblem`` and skipped, since none of them has a representation
    in the flat ``LogEntry`` model. This guarantee holds one nesting level
    deeper too: within a list item itself, anything after the item's own
    (and, for a loose item, continuation) paragraphs -- a nested bullet or
    ordered list, fenced or indented code, a thematic break, a blockquote,
    a heading, or raw HTML -- is unexpected nested content and is likewise
    reported and skipped rather than silently discarded, without corrupting
    that entry's own captured text or any sibling entry.
    Note that an HTML block with no blank line before a following bullet can
    still be absorbed into that block by CommonMark's own HTML-block rule
    before this parser ever sees it as a separate list; that case is still
    reported as a problem, but the swallowed entry cannot be recovered.
    """
    tokens = _MARKDOWN.parse(content)
    blocks = _partition_top_level_blocks(tokens)
    state = _ParseState()

    for block in blocks:
        _dispatch_block(block, tokens, state)
    _close_open_section(state)

    problems = list(state.problems)
    frontmatter_problem = _log_frontmatter_problem(content)
    if frontmatter_problem is not None:
        problems.insert(0, frontmatter_problem)

    return ParsedLog(
        title=state.title,
        sections=tuple(state.sections),
        problems=tuple(problems),
    )


def _log_frontmatter_problem(content: str) -> LogParseProblem | None:
    """OKF v0.3 §9: ``log.md`` has no frontmatter.

    A leading ``---`` followed by a heading is a Markdown thematic break
    unless a key-shaped line appears before the next ``---``.
    """

    lines = content.splitlines()
    if not lines or lines[0] != "---":
        return None
    try:
        closer = lines.index("---", 1)
    except ValueError:
        closer = None
    if closer is not None and any(
        _LOG_KEY_LINE.match(line) for line in lines[1:closer]
    ):
        return LogParseProblem(date=None, line=1, message=_LOG_HAS_FRONTMATTER)
    for index, line in enumerate(lines[1:], start=1):
        if not line.strip():
            continue
        if _ATX_HEADING.match(line) or _next_nonempty_is_setext_h1(lines, index):
            return None
        if closer is not None or _LOG_UNTERMINATED_KEY_LINE.match(line):
            return LogParseProblem(date=None, line=1, message=_LOG_HAS_FRONTMATTER)
        break
    return None


def _next_nonempty_is_setext_h1(lines: Sequence[str], index: int) -> bool:
    """A ``===`` underline is a heading, not a YAML key's following line."""

    for line in lines[index + 1 :]:
        if not line.strip():
            continue
        return _SETEXT_H1_UNDERLINE.fullmatch(line.strip()) is not None
    return False


def _partition_top_level_blocks(tokens: Sequence[Any]) -> list[TopLevelBlock]:
    """Partition markdown-it's flat token stream into top-level blocks.

    Every token belongs to exactly one block: a container's opening token
    (``nesting == 1``) claims tokens up to its matching close via
    ``_skip_matching_block``'s level/nesting walk; a self-contained token
    (``nesting == 0``, e.g. ``hr``/``fence``/``html_block``) is a one-token
    block. Closing tokens are never block starts -- they're consumed as
    part of the block they close. This pass is purely structural and knows
    nothing about log.md semantics (dates, titles, entries); it only groups
    markdown-it structure so ``_dispatch_block`` can interpret it.
    """
    blocks: list[TopLevelBlock] = []
    i = 0
    while i < len(tokens):
        token = tokens[i]
        end = i + 1 if token.nesting == 0 else _skip_matching_block(tokens, i)
        blocks.append(_classify_block(tokens, i, end, token))
        i = end
    return blocks


def _classify_block(
    tokens: Sequence[Any], start: int, end: int, token: Any
) -> TopLevelBlock:
    """Classify one already-spanned block by markdown-it token shape alone."""
    if token.type == "heading_open":
        inline_text = (
            tokens[start + 1].content
            if start + 1 < end and tokens[start + 1].type == "inline"
            else None
        )
        if token.tag == "h1":
            kind = BlockKind.HEADING_H1
        elif token.tag == "h2":
            kind = BlockKind.HEADING_H2
        else:
            kind = BlockKind.OTHER
    elif token.type == "bullet_list_open":
        kind, inline_text = BlockKind.BULLET_LIST, None
    else:
        kind, inline_text = BlockKind.OTHER, None
    return TopLevelBlock(
        kind=kind,
        start=start,
        end=end,
        line=_token_line(token),
        inline_text=inline_text,
        token=token,
    )


def _dispatch_block(
    block: TopLevelBlock, tokens: Sequence[Any], state: _ParseState
) -> None:
    """Route one partitioned top-level block to its phase's own dispatcher.

    An outer ``match state.phase:`` with one case per ``_SectionState``
    member, each delegating to a per-phase helper (``_dispatch_preamble_block``,
    ``_dispatch_in_section_block``, ``_dispatch_skipped_section_block``) that
    itself runs an inner ``match block.kind:`` with one case per
    ``BlockKind`` member -- so every (phase, block kind) combination is
    still an explicit case, and no case is reachable only by falling
    through an unrelated guard. Splitting the per-phase inner match into its
    own helper (rather than nesting it directly here) is what keeps this
    function's own branching low enough for the C901 complexity budget; the
    nesting itself, not any one function's size, is what lets mypy verify
    completeness. This is nested single-value matching rather than a flat
    match on the ``(phase, kind)`` tuple specifically so mypy's
    exhaustiveness checker (``--enable-error-code exhaustive-match``) can
    actually verify completeness: it can reason about exhaustiveness over a
    single enum-typed match subject, but not over a tuple of two enums, so a
    flat tuple match reports "unhandled case" even when every combination is
    present. None of these matches has a ``case _:`` wildcard, so a future
    ``_SectionState`` or ``BlockKind`` member with no corresponding case is
    a real mypy error, not silently swallowed.
    """
    match state.phase:
        case _SectionState.PREAMBLE:
            _dispatch_preamble_block(block, state)
        case _SectionState.IN_SECTION:
            _dispatch_in_section_block(block, tokens, state)
        case _SectionState.IN_SKIPPED_SECTION:
            _dispatch_skipped_section_block(block, state)


def _dispatch_preamble_block(block: TopLevelBlock, state: _ParseState) -> None:
    """Handle one top-level block while still in ``_SectionState.PREAMBLE``.

    A block kind that is a deliberate no-op here (a bullet list or other
    prose before any date heading) still has its own case -- it is silence
    by design, not by omission.
    """
    match block.kind:
        case BlockKind.HEADING_H1:
            _capture_title(block, state)
        case BlockKind.HEADING_H2:
            _open_or_skip_section(block, state)
        case BlockKind.BULLET_LIST:
            pass  # no date section is open yet; entries belong to no valid section
        case BlockKind.OTHER:
            pass  # preamble prose other than the title has no place in the model


def _dispatch_in_section_block(
    block: TopLevelBlock, tokens: Sequence[Any], state: _ParseState
) -> None:
    """Handle one top-level block while in ``_SectionState.IN_SECTION``."""
    match block.kind:
        case BlockKind.HEADING_H1:
            _skip_stray_block(block, state.current_date, state.problems)
        case BlockKind.HEADING_H2:
            _open_or_skip_section(block, state)
        case BlockKind.BULLET_LIST:
            _consume_bullet_list(
                tokens,
                block.start,
                state.current_date,
                state.current_entries,
                state.problems,
            )
        case BlockKind.OTHER:
            _skip_stray_block(block, state.current_date, state.problems)


def _dispatch_skipped_section_block(block: TopLevelBlock, state: _ParseState) -> None:
    """Handle one top-level block while in ``_SectionState.IN_SKIPPED_SECTION``.

    A block kind that is a deliberate no-op here (a bullet list or other
    content under a malformed date heading) still has its own case -- it is
    silence by design, not by omission.
    """
    match block.kind:
        case BlockKind.HEADING_H1:
            _skip_stray_block(block, None, state.problems)
        case BlockKind.HEADING_H2:
            _open_or_skip_section(block, state)
        case BlockKind.BULLET_LIST:
            pass  # no valid section is open; entries belong to no valid section
        case BlockKind.OTHER:
            pass  # no valid section is open; non-entry content is not attributable


def _capture_title(block: TopLevelBlock, state: _ParseState) -> None:
    """Capture a preamble ``h1``'s inline text as the document title.

    Only the first such heading wins -- a second ``h1`` seen while still in
    the preamble is preamble content like any other and is left alone,
    matching how other non-title preamble content is treated.
    """
    if state.title is None and block.inline_text is not None:
        state.title = block.inline_text


def _open_or_skip_section(block: TopLevelBlock, state: _ParseState) -> None:
    """Close the previously open section (if any) and open the next one.

    Called for every ``## heading`` block regardless of whether the section
    it's closing was a valid, open date section or a skipped malformed one
    -- either way a new heading starts a fresh section boundary. The new
    heading's own validity determines the next phase: ``IN_SECTION`` with
    its date on success, or ``IN_SKIPPED_SECTION`` on failure, in which case
    ``_date_section_from_heading``'s ``LogParseProblem`` is appended here.
    """
    _close_open_section(state)
    date, problem = _date_section_from_heading(block.inline_text, block.line)
    if problem is not None:
        state.problems.append(problem)
        state.phase = _SectionState.IN_SKIPPED_SECTION
        state.current_date = None
        return
    state.phase = _SectionState.IN_SECTION
    state.current_date = date


def _close_open_section(state: _ParseState) -> None:
    """Append the just-finished section to ``state.sections``, if one was open.

    A no-op in ``PREAMBLE`` or ``IN_SKIPPED_SECTION`` (there is no valid
    section to close); resets ``current_entries`` for the next section
    either way, and is also called once after the block loop ends to flush
    a still-open final section.
    """
    if state.phase == _SectionState.IN_SECTION and state.current_date is not None:
        state.sections.append(
            LogDateSection(
                date=state.current_date, entries=tuple(state.current_entries)
            )
        )
    state.current_entries = []


def render_log(parsed: ParsedLog) -> str:
    """Render a ``ParsedLog`` back to spec-shape log.md Markdown.

    This is a pure structural serialization: a title heading (if present),
    then a ``## YYYY-MM-DD`` heading and bullet entries for each date section,
    in the order given. It performs no merge, insert, or deduplication
    against an existing log -- callers that need to append or merge entries
    compose this with their own logic.
    """
    lines: list[str] = []
    if parsed.title is not None:
        lines.append(f"# {parsed.title}")
        lines.append("")
    for section in parsed.sections:
        lines.append(f"## {section.date}")
        for entry in section.entries:
            lines.append(_render_log_entry(entry))
        lines.append("")
    return "\n".join(lines)


def load_log(path: Path) -> ParsedLog:
    """Read and parse ``path`` as a log.md file, tolerating a missing file.

    Mirrors ``scan_bundle``'s missing-root tolerance: if ``path`` is not an
    existing file (missing entirely, or an existing non-file path such as a
    directory), an empty ``ParsedLog`` is returned instead of raising.
    """
    if not path.is_file():
        return ParsedLog(title=None, sections=(), problems=())
    content = path.read_text(encoding="utf-8")
    return parse_log(content)


def log_conformance_findings(parsed: ParsedLog) -> tuple[ValidationFinding, ...]:
    """Report OKF v0.2 §9 heading-format and newest-first date-order errors.

    Heading-format problems come from ``parse_log``: date headings MUST be
    ISO 8601 ``YYYY-MM-DD`` calendar dates. Stray-block, nested-block, and
    empty-entry problems are ignored. Date order is checked here, not in
    ``parse_log``, so writers that re-sort via ``_insert_entry_for_date``
    still accept an out-of-order log. Newest-first means strictly decreasing
    ISO date strings. Duplicate dates are a violation.
    """
    findings: list[ValidationFinding] = []
    for problem in parsed.problems:
        heading_finding = _log_problem_finding(problem)
        if heading_finding is not None:
            findings.append(heading_finding)
    previous: LogDateSection | None = None
    for current in parsed.sections:
        if previous is not None:
            order_finding = _date_order_finding(previous, current)
            if order_finding is not None:
                findings.append(order_finding)
        previous = current
    return tuple(findings)


def _log_problem_finding(problem: LogParseProblem) -> ValidationFinding | None:
    if problem.message == _LOG_HAS_FRONTMATTER:
        return ValidationFinding(
            severity="error",
            message=problem.message,
            field="frontmatter",
            line=problem.line,
        )
    return _heading_format_finding(problem)


def _heading_format_finding(problem: LogParseProblem) -> ValidationFinding | None:
    if not problem.message.startswith(_MALFORMED_DATE_HEADING_PREFIX):
        return None
    return ValidationFinding(
        severity="error",
        message=problem.message,
        field=problem.date,
        line=problem.line,
    )


def _date_order_finding(
    previous: LogDateSection, current: LogDateSection
) -> ValidationFinding | None:
    if previous.date > current.date:
        return None
    both = f"{previous.date} then {current.date}"
    return ValidationFinding(
        severity="error",
        message=f"date headings {both} are not newest-first",
        field=current.date,
        line=None,
    )


class _ItemBlockKind(enum.Enum):
    """The structural shape of one block found directly inside a list item.

    Mirrors ``BlockKind``'s role for top-level blocks, one nesting level
    down: a ``paragraph_open`` (the entry's own text, or a loose item's
    continuation paragraph -- both fold into the entry, via
    ``_entry_from_list_item``/``_merge_continuation_paragraph``) versus
    anything else a list item can directly contain -- a nested bullet or
    ordered list, a fenced or indented code block, a thematic break, a
    blockquote, a heading, or raw HTML -- none of which the flat
    ``LogEntry`` model has room for. A closed two-member set, checked by an
    exhaustive ``match`` in ``_consume_list_item``, for the same reason
    ``BlockKind`` is: a future markdown-it block type falls into ``OTHER``
    automatically rather than needing a new case, but the *handling* of
    ``PARAGRAPH`` vs. everything else can never silently go unhandled.
    """

    PARAGRAPH = "paragraph"
    OTHER = "other"


@dataclass(frozen=True)
class _ItemBlock:
    """One block-level construct found directly inside a list item.

    Parallels ``TopLevelBlock`` one nesting level down -- see there for the
    general field meanings. ``inline_token`` is the paragraph's own
    ``inline`` child token, kept (rather than pre-rendered text, unlike
    ``TopLevelBlock.inline_text``) because entry text needs the raw child
    tokens for label detection and link-preserving rendering; it is
    ``None`` for every ``_ItemBlockKind.OTHER`` block.
    """

    kind: _ItemBlockKind
    start: int
    end: int
    line: int | None
    token: Any
    inline_token: Any | None


def _consume_bullet_list(
    tokens: Sequence[Any],
    start: int,
    current_date: str | None,
    current_entries: list[LogEntry],
    problems: list[LogParseProblem],
) -> int:
    """Walk one ``bullet_list_open`` ... ``bullet_list_close`` run, in place.

    Appends entries to ``current_entries`` and problems to ``problems`` as a
    side effect (both caller-owned lists), and returns the token index just
    past the matching ``bullet_list_close``. Each ``list_item_open`` ...
    ``list_item_close`` span is resolved via ``_skip_matching_block`` and
    handed whole to ``_consume_list_item``, which does the actual per-item
    work.
    """
    list_level = tokens[start].level
    item_level = list_level + 1
    i = start + 1
    while i < len(tokens):
        token = tokens[i]
        if token.level == list_level and token.nesting == -1:
            i += 1
            break
        if token.level == item_level and token.type == "list_item_open":
            item_end = _skip_matching_block(tokens, i)
            _consume_list_item(
                tokens,
                i,
                item_end,
                current_date,
                current_entries,
                problems,
            )
            i = item_end
            continue
        i += 1
    return i


def _consume_list_item(
    tokens: Sequence[Any],
    item_start: int,
    item_end: int,
    current_date: str | None,
    current_entries: list[LogEntry],
    problems: list[LogParseProblem],
) -> None:
    """Handle one list item's direct block-level children, in place.

    ``item_start``/``item_end`` bound the item's own already-resolved span
    (its ``list_item_open`` up to, exclusive, past its matching
    ``list_item_close``). The children are partitioned by
    ``_partition_item_blocks`` -- the same shape-only classification
    ``_partition_top_level_blocks``/``_classify_block`` use one nesting
    level up -- and walked in order via an exhaustive ``match`` over
    ``_ItemBlockKind``: the first ``PARAGRAPH`` becomes the entry via
    ``_entry_from_list_item``; a later one is a loose item's continuation
    paragraph and folds into that same entry via
    ``_merge_continuation_paragraph``; anything else (``OTHER`` -- a nested
    bullet or ordered list, fenced or indented code, a thematic break, a
    blockquote, a heading, raw HTML) is unexpected nested content, reported
    once per block via ``_skip_unexpected_item_block`` and otherwise
    ignored, since ``_partition_item_blocks`` already resolved its full
    span past any nesting of its own -- it can't be misread as more of the
    entry's own text. A list item that closes without ever capturing a
    paragraph (a blank bullet, one whose only content has no
    Markdown-source rendering, or one whose only content is itself
    unexpected) is reported separately as an empty entry, matching prior
    behaviour.
    """
    item_open_line = _token_line(tokens[item_start])
    captured = False
    item_entry_index: int | None = None
    blocks = _partition_item_blocks(tokens, item_start + 1, item_end - 1)
    for block in blocks:
        match block.kind:
            case _ItemBlockKind.PARAGRAPH:
                if current_date is not None:
                    if not captured:
                        entry, problem = _entry_from_list_item(
                            block.inline_token, current_date, block.line
                        )
                        if entry is not None:
                            current_entries.append(entry)
                            item_entry_index = len(current_entries) - 1
                        elif problem is not None:
                            problems.append(problem)
                            item_entry_index = None
                    else:
                        item_entry_index = _merge_continuation_paragraph(
                            block.inline_token, current_entries, item_entry_index
                        )
                captured = True
            case _ItemBlockKind.OTHER:
                _skip_unexpected_item_block(block, current_date, problems)
    if not captured and current_date is not None:
        problems.append(
            LogParseProblem(
                date=current_date,
                line=item_open_line,
                message="skipped malformed log entry: empty entry text",
            )
        )


def _partition_item_blocks(
    tokens: Sequence[Any], start: int, end: int
) -> list[_ItemBlock]:
    """Partition one list item's direct block-level children.

    ``start``/``end`` bound the item's own content span (just past its
    ``list_item_open`` up to, but not including, its matching
    ``list_item_close``). Structurally identical to ``_partition_top_level_blocks`` one
    nesting level down: a container-opening token (``nesting == 1``) claims
    tokens up to its matching close via ``_skip_matching_block``; a
    self-contained token (``nesting == 0``, e.g.
    ``hr``/``fence``/``code_block``/``html_block``) is a one-token block. An
    empty item (no children at all -- ``start == end``) yields no blocks,
    which is how an empty/blank bullet is represented.
    """
    blocks: list[_ItemBlock] = []
    i = start
    while i < end:
        token = tokens[i]
        block_end = i + 1 if token.nesting == 0 else _skip_matching_block(tokens, i)
        if token.type == "paragraph_open":
            kind = _ItemBlockKind.PARAGRAPH
            inline_token = (
                tokens[i + 1]
                if i + 1 < block_end and tokens[i + 1].type == "inline"
                else None
            )
        else:
            kind = _ItemBlockKind.OTHER
            inline_token = None
        blocks.append(
            _ItemBlock(
                kind=kind,
                start=i,
                end=block_end,
                line=_token_line(token),
                token=token,
                inline_token=inline_token,
            )
        )
        i = block_end
    return blocks


def _skip_unexpected_item_block(
    block: _ItemBlock,
    current_date: str | None,
    problems: list[LogParseProblem],
) -> None:
    """Report one unexpected block-level construct found inside a list item.

    Covers any direct child of a list item other than its own paragraph(s)
    -- a nested bullet or ordered list, a fenced or indented code block, a
    thematic break, a blockquote, a heading, or raw HTML -- as a single
    ``LogParseProblem`` category, mirroring ``_skip_stray_block``'s role for
    stray top-level blocks one nesting level up. The block's span was
    already resolved by ``_partition_item_blocks``, so no further token walk
    is needed here; skipping it is just declining to fold it into the
    entry's text. A no-op when ``current_date`` is ``None`` -- in practice
    this is never reached with a ``None`` date, since a bullet list is only
    ever dispatched to ``_consume_bullet_list`` from an open, valid date
    section, but the guard mirrors that invariant defensively rather than
    asserting it.
    """
    if current_date is None:
        return
    problems.append(
        LogParseProblem(
            date=current_date,
            line=block.line,
            message=(
                "skipped unexpected nested block in log entry: an entry's "
                f"own text must be flat prose, not {_stray_block_descriptor(block.token)}"
            ),
        )
    )


def _skip_matching_block(tokens: Sequence[Any], start: int) -> int:
    """Skip from a container-opening token to just past its matching close.

    Tracks nesting via each token's ``level`` and markdown-it's ``nesting``
    convention (``+1`` for an opening token, ``-1`` for its close, ``0`` for
    a self-contained block) rather than a specific type name, so the same
    walk works uniformly for any balanced container -- a nested
    ``bullet_list_open``/``bullet_list_close`` pair, a stray
    ``blockquote_open``, an errant sub-heading, or any other construct --
    without a bespoke skip loop per type. Returns the index just past
    ``start``'s matching close.
    """
    level = tokens[start].level
    i = start + 1
    depth = 1
    while i < len(tokens) and depth > 0:
        if tokens[i].level == level:
            depth += tokens[i].nesting
        i += 1
    return i


def _skip_stray_block(
    block: TopLevelBlock,
    date_for_problem: str | None,
    problems: list[LogParseProblem],
) -> None:
    """Report one stray top-level block placed under a date heading.

    Covers any block-level construct other than the expected date/title
    headings and the entry bullet list -- a bare paragraph, fenced or
    indented code block, thematic break, sub-heading, an out-of-place
    ``h1``, raw HTML block, blockquote, and so on -- as a single
    ``LogParseProblem`` category, since none of them has a representation
    in the flat ``LogEntry`` model. ``date_for_problem`` is the open
    section's date when called from ``IN_SECTION``, or ``None`` when called
    from ``IN_SKIPPED_SECTION`` -- there is no valid date to attribute it
    to there, only the malformed heading that preceded it. The block's
    span was already resolved by ``_partition_top_level_blocks``, so no
    further token walk is needed here; skipping it is just moving on to
    the next block in the caller's loop.
    """
    location = (
        "under date heading"
        if date_for_problem is not None
        else "after malformed date heading"
    )
    problems.append(
        LogParseProblem(
            date=date_for_problem,
            line=block.line,
            message=(
                f"skipped stray block {location}: log entries must "
                f"be bullet-list items, not {_stray_block_descriptor(block.token)}"
            ),
        )
    )


def _stray_block_descriptor(token: Any) -> str:
    """Human-readable noun phrase for a stray block's ``LogParseProblem``.

    ``table_open`` (#199): routing this module onto the shared
    ``markdown_engine.MARKDOWN`` parser means it now inherits GFM table
    parsing (``.enable("table")``, added for ``patching.py`` by #198) --
    content shaped like a pipe table that previously parsed as one or more
    bare paragraphs (falling into the ``paragraph_open`` case above) now
    parses as a single ``table_open``/``table_close`` block instead. Either
    way it was, and remains, an unrepresentable stray block reported and
    skipped -- this case only changes the reported noun phrase from generic
    paragraph wording to naming the table explicitly, not what gets
    accepted.
    """
    token_type = token.type
    if token_type == "paragraph_open":
        return "a bare paragraph"
    if token_type == "heading_open":
        return f"a {token.tag!r} sub-heading"
    if token_type in ("fence", "code_block"):
        return "a fenced or indented code block"
    if token_type == "hr":
        return "a thematic break"
    if token_type == "html_block":
        return "a raw HTML block"
    if token_type == "blockquote_open":
        return "a blockquote"
    if token_type == "bullet_list_open":
        return "a nested bullet list"
    if token_type == "table_open":
        return "a table"
    return f"a {token_type!r} block"


def _merge_continuation_paragraph(
    token: object,
    current_entries: list[LogEntry],
    item_entry_index: int | None,
) -> int | None:
    """Fold a loose list item's second-and-later paragraph into its entry.

    CommonMark renders a "loose" bullet item (one with a blank line between
    paragraphs) as sibling paragraphs within the same list item, all at the
    same token depth as the first. Only the first paragraph is turned into
    a ``LogEntry`` by ``_entry_from_list_item``; later ones are the same
    entry's continuation prose, not a new entry, so they're appended to
    ``.text`` here (space-joined) instead of being silently dropped.
    Returns the entry's (possibly new) index in ``current_entries``, so the
    caller can keep folding further paragraphs into the same entry.
    """
    children = getattr(token, "children", None) or []
    continuation_text = _render_prose(children).strip()
    if not continuation_text:
        return item_entry_index
    if item_entry_index is None:
        current_entries.append(LogEntry(text=continuation_text))
        return len(current_entries) - 1
    prior = current_entries[item_entry_index]
    current_entries[item_entry_index] = LogEntry(
        text=f"{prior.text} {continuation_text}", label=prior.label
    )
    return item_entry_index


def _date_section_from_heading(
    heading_text: str | None, line: int | None
) -> tuple[str | None, LogParseProblem | None]:
    """Validate a ``## heading`` as an ISO 8601 ``YYYY-MM-DD`` date.

    Returns ``(date, None)`` on success, or ``(None, LogParseProblem)`` when
    the heading is empty or not a valid calendar date in that form.
    """
    text = (heading_text or "").strip()
    if not text:
        return None, LogParseProblem(
            date=None,
            line=line,
            message=f"{_MALFORMED_DATE_HEADING_PREFIX}: empty heading",
        )
    if not _DATE_FORM.fullmatch(text):
        return None, LogParseProblem(
            date=text,
            line=line,
            message=(
                f"{_MALFORMED_DATE_HEADING_PREFIX}: {text!r} is not "
                "ISO 8601 YYYY-MM-DD form"
            ),
        )
    try:
        datetime.date.fromisoformat(text)
    except ValueError as exc:
        return None, LogParseProblem(
            date=text,
            line=line,
            message=(
                f"{_MALFORMED_DATE_HEADING_PREFIX}: {text!r} is not a "
                f"valid calendar date ({exc})"
            ),
        )
    return text, None


def _label_from_children(children: Sequence[Any]) -> tuple[str | None, int]:
    """Detect a leading ``**word**:`` bold label in a list item's children.

    Returns ``(label, colon_index)`` where ``colon_index`` is the index of
    the text token holding the separating colon, or ``(None, -1)`` if no such
    prefix is present.
    """
    idx = 0
    n = len(children)
    while idx < n and children[idx].type == "text" and not children[idx].content:
        idx += 1
    if idx >= n or children[idx].type != "strong_open":
        return None, -1

    idx += 1
    label_parts: list[str] = []
    while idx < n and children[idx].type != "strong_close":
        if children[idx].type != "text":
            return None, -1
        label_parts.append(children[idx].content)
        idx += 1
    if idx >= n:
        return None, -1

    idx += 1  # move past strong_close
    if (
        idx >= n
        or children[idx].type != "text"
        or not children[idx].content.startswith(":")
    ):
        return None, -1

    label = "".join(label_parts).strip()
    if not label:
        return None, -1
    return label, idx


def _entry_from_list_item(
    token: object, date: str, line: int | None
) -> tuple[LogEntry | None, LogParseProblem | None]:
    """Build a ``LogEntry`` from one bullet list item's inline token."""
    children = getattr(token, "children", None) or []

    label, colon_idx = _label_from_children(children)
    if label is None:
        text = _render_prose(children).strip()
    else:
        colon_text = children[colon_idx].content
        remainder_prefix = colon_text[1:].removeprefix(" ")
        text = (remainder_prefix + _render_prose(children[colon_idx + 1 :])).strip()

    if not text:
        return None, LogParseProblem(
            date=date,
            line=line,
            message="skipped malformed log entry: empty entry text",
        )
    return LogEntry(text=text, label=label), None


def _render_log_entry(entry: LogEntry) -> str:
    if entry.label:
        return f"* **{entry.label}**: {entry.text}"
    return f"* {entry.text}"


# --- Concept move logging (#136) -------------------------------------------
#
# The functions below define the log.md move-entry convention: this is the
# single source for both the writer and the graph repair fallback.

_MOVE_ENTRY_LABEL = "Moved"
_MOVE_ENTRY_TITLE = "moved to"


def _build_move_entry(old_concept_id: str, new_relative_path: str) -> LogEntry:
    """Build the ``LogEntry`` a concept move is recorded as.

    ``label`` is the fixed ``"Moved"`` convention word. ``.text`` is a single
    titled link: its anchor text is the concept's former concept ID (a
    stable identity, independent of on-disk layout) and its href is the
    concept's new bundle-root-relative ``.md`` path (what a fallback
    resolver needs to actually find the file on disk) -- capturing both the
    old and the new location, per this issue's own "or both" checklist
    option. The literal ``"moved to"`` link title lets the resolver
    distinguish this convention from any other titled link that might appear
    in log.md prose. The href is run through markdown-it's own link
    normalization so a freshly built entry's text is already in the same
    canonical form ``parse_log`` would reconstruct after a round trip through
    disk -- required for ``_move_already_logged``'s comparison below to
    still match a previously written entry.

    ``old_concept_id`` and ``new_relative_path`` are embedded via the shared
    engine's ``link_children``/``render_inline_children`` (#199) rather than
    hand-formatted into a string: any ``[``/``]`` in the concept ID is
    escaped as link text, and an unbalanced ``(``/``)`` in the path is
    represented via CommonMark's ``<...>`` angle-bracket destination form --
    both decided by the renderer, not by this function. Before #199, this
    function instead required callers to pre-reject such input
    (``_require_representable_concept_id``/``_require_representable_move_target``,
    since removed), because the old per-module reconstitution
    (``_markdown_inline.render_linked_span``) never re-escaped already-parsed
    link text on read, so a hand-escaped write would silently un-escape on
    the next parse and break ``_move_already_logged``'s equality-based dedup.
    The shared engine's parse and render are symmetric (escape on write,
    unescape on read, via the same rules both directions), so no
    representability pre-check is needed here any more.
    """
    # normalizeLink preserves existing URL escapes, but this is a literal path.
    href = _MARKDOWN.normalizeLink(new_relative_path.replace("%", "%25"))
    text = _render_inline_children(
        _link_children(href, old_concept_id, title=_MOVE_ENTRY_TITLE)
    )
    return LogEntry(text=text, label=_MOVE_ENTRY_LABEL)


def _logged_move(entry: LogEntry) -> tuple[str, Path] | None:
    """Recognize the writer's single titled link, never links in prose."""
    if entry.label != _MOVE_ENTRY_LABEL:
        return None
    tokens = _parse_inline_children(entry.text)
    if [token.type for token in tokens] != ["link_open", "text", "link_close"]:
        return None
    link, anchor, _ = tokens
    href = link.attrGet("href")
    if link.attrGet("title") != _MOVE_ENTRY_TITLE or not isinstance(href, str):
        return None
    parts = [unquote(part) for part in href.split("/")]
    if any(part in ("", ".", "..") or "/" in part for part in parts):
        return None
    return anchor.content, Path(*parts)


def _load_moves(path: Path) -> dict[str, list[tuple[int, Path]]]:
    try:
        parsed = load_log(path)
    except (OSError, UnicodeError) as exc:
        raise DocumentChangePlanningError(path, f"Cannot read move log: {exc}") from exc
    moves: dict[str, list[tuple[int, Path]]] = {}
    # The writer prepends both sections and same-day entries.
    entries = (entry for section in parsed.sections for entry in section.entries)
    for position, entry in enumerate(entries):
        if move := _logged_move(entry):
            old, destination = move
            moves.setdefault(old, []).append((position, destination))
    return moves


def _departure(
    records: list[tuple[int, Path]], arrival: int | None
) -> tuple[int, Path] | None:
    """Start at the newest move, then take the first departure after arrival."""
    if arrival is None:
        return records[0]
    return next((record for record in reversed(records) if record[0] < arrival), None)


class LogMoveResolver:
    """Index move records lazily, once per bundle hook manager."""

    def __init__(self) -> None:
        self._moves: dict[str, list[tuple[int, Path]]] | None = None

    @hookimpl(trylast=True)
    def okf_fetch_moved_concept_path(
        self, dead_concept_id: str, bundle: BundleConfig
    ) -> Path | None:
        """Follow logged moves through missing intermediates to a live file."""
        if self._moves is None:
            self._moves = _load_moves(bundle.bundle_root / "log.md")
        seen: set[str] = set()
        target: Path | None = None
        current = dead_concept_id
        arrival: int | None = None
        while current in self._moves:
            if current in seen:
                return None
            departure = _departure(self._moves[current], arrival)
            if departure is None:
                break
            arrival, relative = departure
            seen.add(current)
            target = bundle.bundle_root / relative
            try:
                current = path_to_concept_id(target, bundle)
            except (ConceptPathError, ValueError):
                return None
        if target is None or not target.is_file():
            return None
        resolved = target.resolve()
        if _is_excluded(resolved, bundle.bundle_root.resolve(), bundle):
            return None
        return resolved


def _move_already_logged(
    parsed: ParsedLog, old_concept_id: str, new_relative_path: str
) -> bool:
    """Return whether an identical move entry is already recorded anywhere.

    Scans every date section, not just today's -- a move logged yesterday is
    still a duplicate today, and re-inserting it would both misrepresent
    when the move happened and grow the log unboundedly on repeated calls.
    """
    target = _build_move_entry(old_concept_id, new_relative_path)
    return any(
        entry.label == target.label and entry.text == target.text
        for section in parsed.sections
        for entry in section.entries
    )


def _insert_entry_for_date(
    parsed: ParsedLog, entry: LogEntry, target_date: datetime.date | None
) -> ParsedLog:
    """Prepend ``entry`` into ``target_date``'s ``LogDateSection``, creating it if absent.

    Sections are re-sorted newest-first by ISO date string afterward rather
    than assuming the existing sections are already in order relative to
    ``target_date`` -- a log with only older dates, an explicit past or
    future ``target_date`` landing mid-history, or a log that is out of
    order for any reason still ends up with every section in
    reverse-chronological position. When ``target_date`` is not given,
    "today" (UTC's current date rather than the local timezone's) is used,
    so a caller running near local midnight doesn't get a date that depends
    on machine timezone configuration.
    """
    resolved_date = (
        target_date
        if target_date is not None
        else datetime.datetime.now(tz=datetime.timezone.utc).date()
    )
    date_str = resolved_date.isoformat()
    sections = list(parsed.sections)
    for index, section in enumerate(sections):
        if section.date == date_str:
            sections[index] = LogDateSection(
                date=date_str, entries=(entry, *section.entries)
            )
            break
    else:
        sections.append(LogDateSection(date=date_str, entries=(entry,)))

    sections.sort(key=lambda section: section.date, reverse=True)
    return ParsedLog(title=parsed.title, sections=tuple(sections), problems=())


def _require_log_reconstructable(parsed: ParsedLog, resolved_path: Path) -> None:
    """Refuse to rewrite a log whose parse reported any ``LogParseProblem``.

    ``render_log`` cannot reconstruct content ``parse_log`` couldn't
    represent, so re-rendering a log in that state would silently drop it --
    the shared fail-closed guard for every writer in this module that
    re-renders the whole log (``plan_log_concept_move``,
    ``plan_log_append``). ``log.md`` must be fixed (by hand, or via whatever
    produced the unparseable content) before another entry can be safely
    recorded in it.
    """
    if parsed.problems:
        raise DocumentChangePlanningError(
            resolved_path,
            f"log.md has {len(parsed.problems)} unparseable block(s) "
            "(see parse_log's LogParseProblem list) that render_log "
            "cannot reconstruct; rewriting it now would silently drop "
            "that content. Fix log.md before writing another entry "
            "in it.",
        )


def _resolve_move_target(
    bundle: BundleConfig, bundle_root: Path, new: Path | str
) -> Path:
    """Resolve and validate ``new`` as an existing bundle-root-relative ``.md`` path.

    ``path_to_concept_id`` is used purely for its validation side effects
    (bundle-root containment, ``.md`` shape, reserved-filename rejection,
    concept path strategy) -- the concept ID it computes is discarded, since
    ``new`` is recorded in the log entry as a literal path, not an ID.
    """
    new_path = Path(new)
    candidate = new_path if new_path.is_absolute() else bundle_root / new_path
    resolved = candidate.resolve(strict=False)
    path_to_concept_id(resolved, bundle)
    if not resolved.is_file():
        raise DocumentChangePlanningError(resolved, "Move target does not exist")
    return resolved


def plan_log_concept_move(
    bundle: BundleConfig,
    old: str,
    new: Path | str,
    *,
    today: datetime.date | None = None,
) -> DocumentChangePlan:
    """Plan recording one concept move as a dated entry in bundle-root ``log.md``.

    ``old`` is the moved concept's former concept ID; ``new`` is its new
    location as a bundle-root-relative ``.md`` path, which must currently
    exist on disk -- this primitive only records that a move happened, the
    move itself (e.g. via ``move_concept``) is the caller's responsibility.
    Both are validated via ``paths.py``'s existing concept ID/path resolution
    (bundle-root containment, ``.md`` shape, reserved-filename rejection,
    concept path strategy); a validation failure raises ``ConceptPathError``.
    ``DocumentChangePlanningError`` is raised instead for two other
    conditions: a missing ``new`` target (mirroring how a missing move
    destination is reported elsewhere in this module); and an existing
    ``log.md`` that ``parse_log`` reports any ``LogParseProblem`` against,
    since ``render_log`` cannot reconstruct content it couldn't parse and
    re-rendering the log in that state would silently drop it -- ``log.md``
    must be fixed (by hand, or via whatever produced the unparseable content)
    before another move can be safely recorded in it. An ``old`` concept ID
    containing ``[``/``]``, or a ``new`` relative path containing an
    unbalanced ``(``/``)``, is no longer rejected (#199): ``_build_move_entry``
    embeds both via the shared engine's escaping, which represents them
    correctly instead of requiring a pre-check.

    If ``old`` and ``new`` resolve to the same path, this is a no-op
    (mirroring ``FileMovePlan.noop``) and the returned plan changes nothing
    -- neither the concept ID nor the existing log content is inspected in
    this case, since no entry is ever built or the log re-rendered.
    Otherwise, every existing date section (not just today's) is checked for
    an identical move already recorded; if found, the returned plan is
    likewise unchanged -- re-logging the same move is idempotent. Otherwise a
    new ``"Moved"`` entry is inserted at the top of today's date section
    (created if absent, per ``_insert_entry_for_date``) and the whole log is
    re-rendered. Either way, planning delegates to
    ``plan_document_change_from_reader(..., allow_missing=True)`` so a bundle
    with no ``log.md`` yet is planned as if starting from an empty document
    rather than raising, and so the parse/dedup/insert/render above all
    operate on the exact content that gets hashed as the plan's baseline --
    not a separate, earlier read that a concurrent edit could slip in behind.
    ``today`` overrides the real current date; pass a fixed value for
    deterministic tests.
    """
    bundle_root = bundle.bundle_root.resolve(strict=False)
    old_path = concept_id_to_path(old, bundle)
    new_path = _resolve_move_target(bundle, bundle_root, new)
    log_path = bundle_root / "log.md"

    if old_path == new_path:
        return plan_document_change_from_reader(
            bundle, log_path, lambda _, original: original, allow_missing=True
        )

    new_relative_path = new_path.relative_to(bundle_root).as_posix()

    def build_proposed_content(resolved_path: Path, original_content: str) -> str:
        parsed = parse_log(original_content)
        _require_log_reconstructable(parsed, resolved_path)
        if _move_already_logged(parsed, old, new_relative_path):
            return original_content
        entry = _build_move_entry(old, new_relative_path)
        updated = _insert_entry_for_date(parsed, entry, today)
        return render_log(updated)

    return plan_document_change_from_reader(
        bundle, log_path, build_proposed_content, allow_missing=True
    )


def log_concept_move(
    bundle: BundleConfig,
    old: str,
    new: Path | str,
    *,
    today: datetime.date | None = None,
) -> DocumentChangeResult:
    """Plan and apply one concept move's ``log.md`` entry in a single call.

    Mirrors ``moves.py``'s ``plan_move_concept``/``move_concept`` pairing:
    ``plan_log_concept_move`` alone is read-only and safe for a dry-run
    preview, while this convenience wrapper also applies it, retaining the
    same SHA-256 optimistic-concurrency protection (including against a
    ``log.md`` created concurrently after planning, when one didn't exist
    yet).
    """
    plan = plan_log_concept_move(bundle, old, new, today=today)
    return apply_document_change(bundle, plan)


# --- Structure-free log append (#101) ---------------------------------------
#
# Generalizes the move-entry writer above: an agent supplies free-form prose
# (and an optional bold-label ``kind``) instead of this module building a
# fixed-shape entry itself. Unlike ``plan_log_concept_move``, there is no
# dedup here -- a general append has no natural identity to compare against
# (a move entry's identity is the ``(old, new)`` pair; an arbitrary prose
# entry has none), so repeating the same call records the entry again rather
# than being treated as idempotent. Callers that need move-style dedup
# should keep using ``plan_log_concept_move``.

_LOG_APPEND_VALIDATION_DATE = "0001-01-01"
"""Placeholder date heading used only to validate a candidate entry in
isolation (see ``_require_representable_log_entry``) -- never written to
disk. Any valid ISO 8601 date works; this one is chosen simply to be
unmistakably not a real log date."""


def _require_string_log_append_content(content: object, log_path: Path) -> str:
    """Reject non-``str`` or blank/surrounding-whitespace ``content``.

    Mirrors ``patching.py``'s ``_validate_section_request`` heading check:
    a clear, specific message for the common mistakes (wrong type, empty
    string, accidental leading/trailing whitespace) rather than letting
    them fall through to the generic round-trip rejection in
    ``_require_representable_log_entry``, whose message is about Markdown
    representability, not input shape.
    """
    if (
        not isinstance(content, str)
        or not content.strip()
        or content != content.strip()
    ):
        raise DocumentChangePlanningError(
            log_path,
            "content must be a non-empty string without surrounding " "whitespace",
        )
    return content


def _require_valid_log_append_kind(kind: object, log_path: Path) -> str | None:
    """Reject a ``kind`` that isn't ``None`` or a clean single-line label.

    ``None`` means "no label" and is always accepted. A non-``None`` kind
    must be a non-empty, single-line string without surrounding whitespace
    -- the same shape ``_label_from_children`` expects to recover from a
    rendered ``**kind**: `` prefix. Whether ``kind`` can actually be
    rendered and parsed back unambiguously (e.g. a value containing ``**``
    that would break its own bold delimiters) is checked separately by
    ``_require_representable_log_entry``, since that requires the full
    render/reparse round trip, not just a shape check.
    """
    if kind is None:
        return None
    if not isinstance(kind, str) or not kind.strip() or "\n" in kind or "\r" in kind:
        raise DocumentChangePlanningError(
            log_path,
            "kind must be a non-empty, single-line string without "
            "surrounding whitespace, or None",
        )
    return kind


def _canonicalize_log_entry_prose(text: str) -> str:
    """Render ``text`` the same way a round trip through ``parse_log`` would.

    Used by ``_require_representable_log_entry`` to compare a candidate
    entry's recovered text against what re-rendering canonicalizes ``text``
    to on its own -- e.g. a link title's quote style, or a soft line break
    collapsing to a single space -- rather than against ``text`` verbatim,
    since that canonicalization is expected and allowed, not a
    representability failure. Parse-then-reconstitute via the shared
    engine's ``parse_inline_children``/``_render_prose`` (#199), the same
    pair every other reconstitution in this module uses.
    """
    return _render_prose(_parse_inline_children(text)).strip()


def _require_representable_log_entry(
    content: str, kind: str | None, log_path: Path
) -> None:
    """Reject ``content``/``kind`` that can't be recorded as one flat ``LogEntry``.

    Builds the candidate entry, renders it as a single bullet under a
    throwaway placeholder date section, and reparses that synthetic
    document with ``parse_log`` -- the same parser a future read of the
    real log.md will use. Three distinct failure shapes share this one
    round trip:

    - **Multi-block content**: a blank line (splitting ``content`` into more
      than one paragraph), a nested list, a code block, a heading, or any
      other block-level construct embedded in ``content`` either produces a
      ``LogParseProblem`` (nested content inside the item) or a stray
      top-level block once it falls out of the list item (an unindented
      second paragraph does not continue the item under CommonMark's list
      rules), or otherwise yields more or fewer than exactly one recovered
      entry -- e.g. a second unindented ``* `` line starting a sibling
      bullet instead of continuing this one. Any of these is reported as
      "not representable as one entry".
    - **Unrepresentable label/kind values**: a ``kind`` that cannot survive
      its own ``**kind**: `` rendering (e.g. containing ``**``, which closes
      the bold span early) recovers a different, or no, label on reparse.
    - **Label-ambiguous content**: ``content`` that itself starts with a
      ``**word**: `` prefix when no ``kind`` was supplied renders
      indistinguishably from a real labelled entry -- reparsing recovers
      that prefix as ``.label`` (not ``None``) and strips it from ``.text``,
      which is caught by the same label-mismatch check as the point above.

    ``content`` that round-trips is accepted even if its recovered text
    differs from ``content`` verbatim, as long as it matches
    ``_canonicalize_log_entry_prose(content)`` -- expected re-render
    canonicalization (quote style, soft-break collapsing), not corruption.
    """
    candidate = LogEntry(text=content, label=kind)
    synthetic = f"## {_LOG_APPEND_VALIDATION_DATE}\n{_render_log_entry(candidate)}\n"
    parsed = parse_log(synthetic)
    if (
        parsed.problems
        or len(parsed.sections) != 1
        or len(parsed.sections[0].entries) != 1
    ):
        raise DocumentChangePlanningError(
            log_path,
            "content is not representable as one flat log.md entry: it "
            "must be single-paragraph prose, not multiple paragraphs, a "
            "nested list, a code block, a heading, or any other "
            "block-level construct",
        )
    recovered = parsed.sections[0].entries[0]
    if recovered.label != kind:
        raise DocumentChangePlanningError(
            log_path,
            f"content or kind cannot be recorded unambiguously: expected "
            f"label {kind!r} but re-parsing the rendered entry recovers "
            f"label {recovered.label!r} instead -- content beginning with "
            "a '**word**: ' prefix must be passed via kind instead, and "
            "kind must itself be representable as a plain bold label "
            "(e.g. it cannot contain '**')",
        )
    if recovered.text != _canonicalize_log_entry_prose(content):
        raise DocumentChangePlanningError(
            log_path,
            "content cannot be recorded without altering its meaning when "
            "parsed back from log.md",
        )


def plan_log_append(
    bundle: BundleConfig,
    content: str,
    *,
    date: datetime.date | None = None,
    kind: str | None = None,
) -> DocumentChangePlan:
    """Plan appending one agent-supplied entry to bundle-root ``log.md``.

    The library owns log.md's structure -- locating or creating the correct
    ``## YYYY-MM-DD`` date section, preserving reverse chronology, and
    leaving every other entry untouched -- so a caller never has to read or
    parse the file itself. ``content`` is the entry's prose; ``kind``, when
    given, becomes the entry's bold label convention word (``**kind**: ``),
    the same convention ``plan_log_concept_move``'s fixed ``"Moved"`` label
    uses. Both are validated before any file is touched:
    ``DocumentChangePlanningError`` is raised for a non-``str`` or
    blank/whitespace-padded ``content``; a ``kind`` that is not ``None`` and
    not a clean, non-empty, single-line string; and, via
    ``_require_representable_log_entry``, content/kind that cannot be
    recorded as one flat, unambiguous ``LogEntry`` -- multi-block content
    (more than one paragraph, or any other nested block-level construct), a
    ``kind`` that can't survive its own bold-label rendering, or ``content``
    that itself begins with a ``**word**: ``-shaped prefix when no ``kind``
    was supplied (which would render indistinguishably from a genuinely
    labelled entry).

    An existing ``log.md`` that ``parse_log`` reports any ``LogParseProblem``
    against is refused the same way ``plan_log_concept_move`` refuses one --
    see ``_require_log_reconstructable`` -- since ``render_log`` cannot
    reconstruct content ``parse_log`` couldn't represent, and rewriting the
    log in that state would silently drop it.

    Unlike ``plan_log_concept_move``, this primitive never deduplicates: a
    general prose entry has no natural identity to compare against (a move
    entry's identity is its ``(old, new)`` pair; arbitrary prose has none),
    so calling this again with the same arguments records the entry again
    rather than being treated as idempotent. Callers that need move-style
    dedup should use ``plan_log_concept_move`` instead.

    The entry is inserted at the top of ``date``'s section (created if
    absent, keeping the log newest-first even if the existing top section
    isn't ``date``'s), via ``_insert_entry_for_date``. ``date`` defaults to
    the real current UTC date; pass a fixed value for deterministic tests.
    Planning delegates to ``plan_document_change_from_reader(...,
    allow_missing=True)``, the same pairing ``plan_log_concept_move`` uses,
    so a bundle with no ``log.md`` yet is planned as if starting from an
    empty document, the parse/validate/insert/render logic above all
    operate on the exact content this call reads once and hashes as the
    plan's baseline, and the returned plan retains the same SHA-256
    optimistic-concurrency protection as every other write primitive here.
    """
    bundle_root = bundle.bundle_root.resolve(strict=False)
    log_path = bundle_root / "log.md"

    validated_content = _require_string_log_append_content(content, log_path)
    validated_kind = _require_valid_log_append_kind(kind, log_path)
    _require_representable_log_entry(validated_content, validated_kind, log_path)

    def build_proposed_content(resolved_path: Path, original_content: str) -> str:
        parsed = parse_log(original_content)
        _require_log_reconstructable(parsed, resolved_path)
        entry = LogEntry(text=validated_content, label=validated_kind)
        updated = _insert_entry_for_date(parsed, entry, date)
        return render_log(updated)

    return plan_document_change_from_reader(
        bundle, log_path, build_proposed_content, allow_missing=True
    )


def log_append(
    bundle: BundleConfig,
    content: str,
    *,
    date: datetime.date | None = None,
    kind: str | None = None,
) -> DocumentChangeResult:
    """Plan and apply one agent-supplied ``log.md`` append in a single call.

    Mirrors ``log_concept_move``'s relationship to ``plan_log_concept_move``:
    ``plan_log_append`` alone is read-only and safe for a dry-run preview,
    while this convenience wrapper also applies it, retaining the same
    SHA-256 optimistic-concurrency protection (including against a
    ``log.md`` created concurrently after planning, when one didn't exist
    yet).
    """
    plan = plan_log_append(bundle, content, date=date, kind=kind)
    return apply_document_change(bundle, plan)
