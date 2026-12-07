"""Paging shared by the review lanes: the next open item round a lane, and the list page size."""
from __future__ import annotations

LIST_PAGE = 30  # groups on one page of the list view, unless the owner chose another of PAGE_SIZES
PAGE_SIZES = (10, 20, 30, 50, 100)


def next_in_lap(ids: list[int], after: int, lap: int | None) -> int | None:
    """The next open group after `after`, wrapping round the lane once. `lap` is the group this pass started on:
    reaching it again (or passing where it was) means every group still open was seen and skipped."""
    nxt = next((i for i in ids if i > after), ids[0] if ids else None)
    if nxt is None or lap is None:
        return nxt
    wrapped = nxt <= after
    if (not wrapped and after < lap <= nxt) or (wrapped and (after < lap or nxt >= lap)):
        return None
    return nxt


def page_size(asked: int | None, cookie: str | None) -> int:
    """Groups on one list page: the asked size, else the one this browser chose last for the lane, else 30."""
    for v in (asked, cookie):
        try:
            if v is not None and int(v) in PAGE_SIZES:
                return int(v)
        except ValueError:
            pass
    return LIST_PAGE
