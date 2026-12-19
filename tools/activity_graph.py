"""Render a daily contribution chart for a set of GitHub accounts.

The chart sums the contribution calendars of every account in LOGINS over the
last WINDOW_DAYS complete UTC days. The chart omits the day in progress,
whose counts are partial. The GitHub API token comes from the GH_TOKEN
environment variable. The module uses the standard library only.

Under the chart, a breakdown gives the count of each public repository:
open source contributions beside the projects of the accounts in LOGINS.
A private repository never gets a named row.
"""

from argparse import ArgumentParser
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from functools import cached_property
from itertools import pairwise
from json import dumps, loads
from math import log1p
from os import getenv
from pathlib import Path
from typing import NamedTuple
from urllib.request import Request, urlopen
from xml.sax.saxutils import escape

LOGINS = ('lundybernard', '3M1LY-lb')
WINDOW_DAYS = 31

API_URL = 'https://api.github.com/graphql'
COMMIT_FIELD = 'commitContributionsByRepository'
COMMIT_LABEL = 'Commits'
ITEM_SERIES = (
    ('Pull requests', 'pullRequestContributions', 'prCursor'),
    ('Reviews', 'pullRequestReviewContributions', 'reviewCursor'),
    ('Issues', 'issueContributions', 'issueCursor'),
)
REPOSITORY_FIELDS = (
    COMMIT_FIELD,
    'pullRequestContributionsByRepository',
    'pullRequestReviewContributionsByRepository',
    'issueContributionsByRepository',
)
UNREAD_COMMITS = 'a repository holds more commits than one page'
QUERY = """
query(
  $login: String!
  $from: DateTime!
  $to: DateTime!
  $prCursor: String
  $reviewCursor: String
  $issueCursor: String
) {
  user(login: $login) {
    contributionsCollection(from: $from, to: $to) {
      contributionCalendar {
        weeks { contributionDays { date contributionCount } }
      }
      commitContributionsByRepository(maxRepositories: 100) {
        repository { nameWithOwner isPrivate }
        contributions(first: 100) {
          totalCount
          pageInfo { hasNextPage }
          nodes { occurredAt commitCount }
        }
      }
      pullRequestContributions(first: 100, after: $prCursor) {
        pageInfo { hasNextPage endCursor }
        nodes { occurredAt }
      }
      pullRequestReviewContributions(first: 100, after: $reviewCursor) {
        pageInfo { hasNextPage endCursor }
        nodes { occurredAt }
      }
      issueContributions(first: 100, after: $issueCursor) {
        pageInfo { hasNextPage endCursor }
        nodes { occurredAt }
      }
      pullRequestContributionsByRepository(maxRepositories: 100) {
        repository { nameWithOwner isPrivate }
        contributions(first: 1) { totalCount }
      }
      pullRequestReviewContributionsByRepository(maxRepositories: 100) {
        repository { nameWithOwner isPrivate }
        contributions(first: 1) { totalCount }
      }
      issueContributionsByRepository(maxRepositories: 100) {
        repository { nameWithOwner isPrivate }
        contributions(first: 1) { totalCount }
      }
    }
  }
}
"""

WIDTH = 900
HEIGHT = 330
PAD_LEFT = 44
PAD_RIGHT = 20
PAD_TOP = 48
PAD_BOTTOM = 64
GRID_LABELS = 8
LABEL_EVERY = 5
TITLE = 'Recent Contributions'
TOTAL_LABEL = 'Total'
TOTAL_COLOR = '#26a641'
SERIES_STYLE = {
    COMMIT_LABEL: ('#2a78d6', 'none'),
    'Pull requests': ('#d95926', 'none'),
    'Reviews': ('#8957e5', '5 3'),
    'Issues': ('#d55181', 'none'),
}
SWATCH = 18
SWATCH_GAP = 6
CHAR_WIDTH = 6.6
ENTRY_GAP = 26
MUTED = '#8b949e'
FONT = 'Segoe UI, Helvetica, Arial, sans-serif'
BREAKDOWN_TITLE = 'Contributions by Project'
OPEN_SOURCE_HEADING = 'Open Source Contributions'
MY_PROJECTS_HEADING = 'My Projects'
REST_LABEL = 'Private and other work'
GROUP_ROWS = 8
ROW_HEIGHT = 24
COLUMN_GAP = 48
COUNT_WIDTH = 60
NAME_CHAR_WIDTH = 7.6  # a capital letter at font size 12
BREAKDOWN_PAD = 20

PLOT_WIDTH = WIDTH - PAD_LEFT - PAD_RIGHT
PLOT_HEIGHT = HEIGHT - PAD_TOP - PAD_BOTTOM
PLOT_BOTTOM = HEIGHT - PAD_BOTTOM
DAY_LABEL_Y = PLOT_BOTTOM + 22
LEGEND_Y = HEIGHT - 12
RULE_Y = HEIGHT + 16
SECTION_TITLE_Y = RULE_Y + 32
HEADING_Y = SECTION_TITLE_Y + 32
COLUMN_WIDTH = (PLOT_WIDTH - COLUMN_GAP) // 2
COLUMN_LEFTS = (PAD_LEFT, PAD_LEFT + COLUMN_WIDTH + COLUMN_GAP)
NAME_CHARS = int((COLUMN_WIDTH - COUNT_WIDTH) / NAME_CHAR_WIDTH)


class Point(NamedTuple):
    """One plotted day: chart coordinates, ISO date and count."""

    x: float
    y: float
    day: str
    count: int


class Group(NamedTuple):
    """One heading of the repository breakdown and its rows."""

    heading: str
    rows: tuple[tuple[str, int], ...]


class ContributionCalendar:
    """Daily contribution counts of one GitHub account."""

    def __init__(self, login: str, start: date, end: date, token: str) -> None:
        self.login = login
        self.start = start
        self.end = end
        self.token = token

    @cached_property
    def pages(self) -> tuple[dict, ...]:
        """Every contributionsCollection page of this account."""
        cursors: dict[str, str | None] = {
            variable: None for _, _, variable in ITEM_SERIES
        }
        pages = []
        while True:
            page = self._fetch(cursors)
            pages.append(page)
            unread = False
            for _, field, variable in ITEM_SERIES:
                info = page[field]['pageInfo']
                cursors[variable] = info['endCursor']
                unread = unread or info['hasNextPage']
            if not unread:
                return tuple(pages)

    @cached_property
    def series(self) -> dict[str, dict[str, int]]:
        """Daily count per contribution type."""
        counts = {COMMIT_LABEL: self._commit_counts()}
        for label, field, _ in ITEM_SERIES:
            days: Counter[str] = Counter()
            for page in self.pages:
                for node in page[field]['nodes']:
                    days[node['occurredAt'][:10]] += 1
            counts[label] = days
        return {label: dict(days) for label, days in counts.items()}

    def _fetch(self, cursors: Mapping[str, str | None]) -> dict:
        """Return one contributionsCollection page."""
        body = dumps(
            {
                'query': QUERY,
                'variables': {
                    'login': self.login,
                    'from': f'{self.start.isoformat()}T00:00:00Z',
                    'to': f'{self.end.isoformat()}T23:59:59Z',
                    **cursors,
                },
            }
        ).encode('utf-8')
        request = Request(
            API_URL,
            data=body,
            headers={
                'Authorization': f'bearer {self.token}',
                'Content-Type': 'application/json',
            },
        )
        with urlopen(request) as reply:
            response = loads(reply.read())
        return response['data']['user']['contributionsCollection']

    def _commit_counts(self) -> Counter:
        """Return the commit count per day of the first page.

        Raises
        ------
        RuntimeError
            A repository holds more commit contributions than one page.
        """
        days: Counter[str] = Counter()
        for repository in self.pages[0][COMMIT_FIELD]:
            contributions = repository['contributions']
            if contributions['pageInfo']['hasNextPage']:
                raise RuntimeError(UNREAD_COMMITS)
            for node in contributions['nodes']:
                days[node['occurredAt'][:10]] += node['commitCount']
        return days

    @cached_property
    def daily_counts(self) -> dict[str, int]:
        """Contribution count per ISO date.

        The response can include days outside the requested range.
        """
        weeks = self.pages[0]['contributionCalendar']['weeks']
        return {
            day['date']: day['contributionCount']
            for week in weeks
            for day in week['contributionDays']
        }

    @cached_property
    def repository_counts(self) -> dict[str, int]:
        """Contribution count per public repository, keyed by owner/name.

        The counts leave out every private repository.
        """
        counts: Counter[str] = Counter()
        for repository, count in self._repository_contributions:
            if not repository['isPrivate']:
                counts[repository['nameWithOwner']] += count
        return dict(counts)

    @cached_property
    def _repository_contributions(self) -> tuple[tuple[dict, int], ...]:
        """Repository and count of each by-repository entry.

        The by-repository fields repeat on every page, so only the first
        page counts.
        """
        return tuple(
            (entry['repository'], entry['contributions']['totalCount'])
            for field in REPOSITORY_FIELDS
            for entry in self.pages[0][field]
        )  # fmt: skip


class ContributionHistory:
    """Daily contribution totals across several GitHub accounts."""

    def __init__(
        self,
        logins: Sequence[str],
        start: date,
        end: date,
        token: str,
    ) -> None:
        self.logins = logins
        self.start = start
        self.end = end
        self.token = token

    @cached_property
    def calendars(self) -> tuple[ContributionCalendar, ...]:
        """One calendar per account."""
        return tuple(
            ContributionCalendar(login, self.start, self.end, self.token)
            for login in self.logins
        )

    @cached_property
    def window(self) -> tuple[str, ...]:
        """Every ISO date of the window, in order."""
        span = (self.end - self.start).days + 1
        return tuple(
            (self.start + timedelta(days=offset)).isoformat()
            for offset in range(span)
        )

    @cached_property
    def series(self) -> dict[str, dict[str, int]]:
        """Daily count per type, summed over the accounts and zero filled."""
        counts: dict[str, Counter[str]] = {}
        for calendar in self.calendars:
            for label, days in calendar.series.items():
                counts.setdefault(label, Counter()).update(days)
        return {
            label: {day: days[day] for day in self.window}
            for label, days in counts.items()
        }

    @cached_property
    def daily_totals(self) -> dict[str, int]:
        """Summed count for every ISO date in the window, zero filled."""
        counts: Counter[str] = Counter()
        for calendar in self.calendars:
            counts.update(calendar.daily_counts)
        return {day: counts[day] for day in self.window}

    @cached_property
    def repository_counts(self) -> dict[str, int]:
        """Public repository counts, summed over the accounts."""
        counts: Counter[str] = Counter()
        for calendar in self.calendars:
            counts.update(calendar.repository_counts)
        return dict(counts)


class ActivityChart:
    """SVG line chart of daily contribution counts."""

    def __init__(
        self,
        daily_counts: Mapping[str, int],
        series: Mapping[str, Mapping[str, int]],
        repository_counts: Mapping[str, int],
    ) -> None:
        self.daily_counts = daily_counts
        self.series = series
        self.repository_counts = repository_counts

    @cached_property
    def series_points(self) -> dict[str, tuple[Point, ...]]:
        """Plotted days per contribution type, in draw order."""
        return {
            label: self._plot(self.series[label]) for label in SERIES_STYLE
        }

    @cached_property
    def legend(self) -> tuple[tuple[str, int], ...]:
        """Label and window total per series, the daily total first."""
        entries = [(TOTAL_LABEL, self._total)]
        for label in SERIES_STYLE:
            entries.append((label, sum(self.series[label].values())))
        return tuple(entries)

    @cached_property
    def _total(self) -> int:
        """Sum of the daily totals over the window."""
        return sum(self.daily_counts.values())

    @cached_property
    def ceiling(self) -> int:
        """Top of the y axis.

        The value is the smallest 1-2-5 step at or above every count.
        """
        return self._grid_steps[-1]

    @cached_property
    def _grid_steps(self) -> tuple[int, ...]:
        """The 1-2-5 steps from one up to the ceiling."""
        return tuple(_one_two_five(self._largest))

    @cached_property
    def _largest(self) -> int:
        """Largest daily count of the total and of every type."""
        counts = list(self.daily_counts.values())
        for days in self.series.values():
            counts.extend(days.values())
        return max(counts, default=0)

    @cached_property
    def points(self) -> tuple[Point, ...]:
        """Plotted days of the daily total, in date order."""
        return self._plot(self.daily_counts)

    def _plot(self, counts: Mapping[str, int]) -> tuple[Point, ...]:
        """Map a day to count mapping onto chart coordinates."""
        days = sorted(counts.items())
        span = max(len(days) - 1, 1)
        return tuple(
            Point(
                PAD_LEFT + PLOT_WIDTH * index / span,
                self._y(count),
                day,
                count,
            )
            for index, (day, count) in enumerate(days)
        )

    def _y(self, count: int) -> float:
        """Return the chart y coordinate of a count on the log scale.

        Zero sits on the baseline, and the ceiling on the top gridline.
        """
        return PLOT_BOTTOM - PLOT_HEIGHT * log1p(count) / log1p(self.ceiling)

    @cached_property
    def svg(self) -> str:
        """The chart as an SVG document."""
        elements = [
            (
                f'<svg xmlns="http://www.w3.org/2000/svg"'
                f' viewBox="0 0 {WIDTH} {self._height}" width="{WIDTH}"'
                f' height="{self._height}" role="img" aria-label="{TITLE}">'
            ),
            (
                f'<text x="{PAD_LEFT}" y="27" fill="{MUTED}"'
                f' font-family="{FONT}" font-size="15">{TITLE}</text>'
            ),
            (
                f'<text x="{WIDTH - PAD_RIGHT}" y="27" fill="{MUTED}"'
                f' font-family="{FONT}" font-size="12"'
                f' text-anchor="end">{self._subtitle}</text>'
            ),
            *self._gridlines(),
            self._total_fill(),
            *self._type_series(),
            *self._total_series(),
            *self._day_labels(),
            *self._legend(),
            *self._breakdown(),
            '</svg>',
        ]
        return '\n'.join(elements) + '\n'

    @cached_property
    def _height(self) -> int:
        """Image height: the chart, then the breakdown if it has a group."""
        if not self._tallest:
            return HEIGHT
        return HEADING_Y + ROW_HEIGHT * self._tallest + BREAKDOWN_PAD

    @cached_property
    def _tallest(self) -> int:
        """Row count of the longest breakdown group, zero without groups."""
        return max((len(group.rows) for group in self._groups), default=0)

    @cached_property
    def _groups(self) -> tuple[Group, ...]:
        """Display groups of the repository breakdown."""
        return Breakdown(self.repository_counts, self._total).groups

    @cached_property
    def _subtitle(self) -> str:
        """Line beside the title that names every account in LOGINS."""
        return f'Combined contributions of {" and ".join(LOGINS)}'

    def _gridlines(self) -> list[str]:
        """Return the horizontal rules and their y axis labels."""
        elements = []
        for tick in self._ticks:
            y = self._y(tick)
            elements.append(
                f'<line x1="{PAD_LEFT}" y1="{y:.1f}"'
                f' x2="{WIDTH - PAD_RIGHT}" y2="{y:.1f}"'
                f' stroke="{MUTED}" stroke-opacity="0.25"/>'
            )
            elements.append(
                f'<text x="{PAD_LEFT - 8}" y="{y + 4:.1f}" fill="{MUTED}"'
                f' font-family="{FONT}" font-size="11"'
                f' text-anchor="end">{tick}</text>'
            )
        return elements

    @cached_property
    def _ticks(self) -> tuple[int, ...]:
        """Counts at the gridlines, from zero up to the ceiling.

        When zero and the 1-2-5 steps give more than GRID_LABELS gridlines,
        only zero, the powers of ten, and the ceiling keep one, so that the
        labels do not crowd.
        """
        if 1 + len(self._grid_steps) <= GRID_LABELS:
            return (0, *self._grid_steps)
        # Every third 1-2-5 step is a power of ten.
        return (0, *self._grid_steps[:-1:3], self.ceiling)

    def _type_series(self) -> list[str]:
        """Return one thin unfilled line per contribution type."""
        elements = []
        for label, (color, dash) in SERIES_STYLE.items():
            points = self.series_points[label]
            days = '\n'.join(f'{point.day}: {point.count}' for point in points)
            path = Curve(points).path
            elements.extend(
                [
                    f'<g aria-label="{label}">',
                    f'<desc>{days}</desc>',
                    (
                        f'<path d="{path}" fill="none"'
                        f' stroke="{color}" stroke-width="1.5"'
                        f' stroke-dasharray="{dash}" stroke-linecap="round"'
                        f' stroke-linejoin="round"/>'
                    ),
                    '</g>',
                ]
            )
        return elements

    def _total_fill(self) -> str:
        """Return the area under the daily total line.

        The chart paints this area before the type lines.
        """
        return (
            f'<path d="{self._total_path}'
            f' L{self.points[-1].x:.1f},{PLOT_BOTTOM}'
            f' L{self.points[0].x:.1f},{PLOT_BOTTOM} Z"'
            f' fill="{TOTAL_COLOR}" fill-opacity="0.18"/>'
        )

    @cached_property
    def _total_path(self) -> str:
        """SVG path data of the daily total curve."""
        return Curve(self.points).path

    def _total_series(self) -> list[str]:
        """Return the daily total line and its hover dots."""
        return [
            f'<g aria-label="{TOTAL_LABEL}">',
            (
                f'<path d="{self._total_path}" fill="none"'
                f' stroke="{TOTAL_COLOR}" stroke-width="2"'
                f' stroke-linecap="round" stroke-linejoin="round"/>'
            ),
            *self._markers(),
            '</g>',
        ]

    def _legend(self) -> list[str]:
        """Return a colored swatch and a label total for every series."""
        elements = []
        x = float(PAD_LEFT)
        for label, total in self.legend:
            color, dash = SERIES_STYLE.get(label, (TOTAL_COLOR, 'none'))
            text = f'{label} {total}'
            elements.append(
                f'<line x1="{x:.1f}" y1="{LEGEND_Y - 4}"'
                f' x2="{x + SWATCH:.1f}" y2="{LEGEND_Y - 4}"'
                f' stroke="{color}" stroke-width="2"'
                f' stroke-dasharray="{dash}"/>'
            )
            elements.append(
                f'<text x="{x + SWATCH + SWATCH_GAP:.1f}" y="{LEGEND_Y}"'
                f' fill="{MUTED}" font-family="{FONT}"'
                f' font-size="12">{text}</text>'
            )
            x += SWATCH + SWATCH_GAP + len(text) * CHAR_WIDTH + ENTRY_GAP
        return elements

    def _markers(self) -> list[str]:
        """Return one hoverable dot per day."""
        return [
            f'<circle cx="{point.x:.1f}" cy="{point.y:.1f}" r="2.5"'
            f' fill="{TOTAL_COLOR}"><title>{point.day}: {point.count}</title>'
            f'</circle>'
            for point in self.points
        ]

    def _day_labels(self) -> list[str]:
        """Return a label for one day in LABEL_EVERY, and for the last."""
        last = len(self.points) - 1
        return [
            f'<text x="{point.x:.1f}" y="{DAY_LABEL_Y}" fill="{MUTED}"'
            f' font-family="{FONT}" font-size="11"'
            f' text-anchor="middle">{point.day[5:]}</text>'
            for index, point in enumerate(self.points)
                if index % LABEL_EVERY == 0 or index == last
        ]  # fmt: skip

    def _breakdown(self) -> list[str]:
        """Return a rule, the section title, and a column per group.

        The groups fill the columns from the left, in order.
        """
        if not self._groups:
            return []
        elements = [
            (
                f'<line x1="{PAD_LEFT}" y1="{RULE_Y}"'
                f' x2="{WIDTH - PAD_RIGHT}" y2="{RULE_Y}"'
                f' stroke="{MUTED}" stroke-opacity="0.25"/>'
            ),
            (
                f'<text x="{PAD_LEFT}" y="{SECTION_TITLE_Y}" fill="{MUTED}"'
                f' font-family="{FONT}" font-size="15">'
                f'{BREAKDOWN_TITLE}</text>'
            ),
        ]
        for left, group in zip(COLUMN_LEFTS, self._groups):
            elements.extend(self._column(group, left))
        return elements

    def _column(self, group: Group, left: int) -> list[str]:
        """Return the heading and the rows of one group from a left edge."""
        rows = '\n'.join(f'{name}: {count}' for name, count in group.rows)
        elements = [
            f'<g aria-label="{group.heading}">',
            f'<desc>{escape(rows)}</desc>',
            (
                f'<text x="{left}" y="{HEADING_Y}" fill="{MUTED}"'
                f' font-family="{FONT}" font-size="13"'
                f' font-weight="600">{group.heading}</text>'
            ),
        ]
        for line, (name, count) in enumerate(group.rows, start=1):
            y = HEADING_Y + ROW_HEIGHT * line
            elements.extend(self._row(name, count, left, y))
        elements.append('</g>')
        return elements

    def _row(self, name: str, count: int, left: int, y: int) -> list[str]:
        """Return the name at the left edge, the count at the right edge."""
        text = escape(self._fitted(name))
        return [
            (
                f'<text x="{left}" y="{y}" fill="{MUTED}"'
                f' font-family="{FONT}" font-size="12">{text}</text>'
            ),
            (
                f'<text x="{left + COLUMN_WIDTH}" y="{y}" fill="{MUTED}"'
                f' font-family="{FONT}" font-size="12" text-anchor="end"'
                f' style="font-variant-numeric: tabular-nums">'
                f'{count:,}</text>'
            ),
        ]

    @staticmethod
    def _fitted(name: str) -> str:
        """Return the name, cut to NAME_CHARS with an ellipsis if longer.

        The limit keeps a name of average character width clear of the
        count of its row. A name of very wide capitals can still reach it.
        """
        if len(name) <= NAME_CHARS:
            return name
        return name[: NAME_CHARS - 1] + '…'


def _one_two_five(top: int) -> Iterator[int]:
    """Yield 1, 2, 5, 10, 20, and so on, until a step reaches top."""
    power = 1
    while True:
        for step in (power, 2 * power, 5 * power):
            yield step
            if step >= top:
                return
        power *= 10


class Breakdown:
    """Contribution counts per repository, in two display groups.

    The open source group holds the repositories of other owners. The
    group of the accounts in LOGINS follows. Its last row holds the rest
    of the total when the rest is above zero.
    """

    def __init__(self, counts: Mapping[str, int], total: int) -> None:
        self._counts = counts
        self._total = total

    @cached_property
    def groups(self) -> tuple[Group, ...]:
        """Display groups in order, each empty group left out."""
        return tuple(
            group
            for group in (self._open_source, self._my_projects)
                if group.rows
        )  # fmt: skip

    @cached_property
    def _open_source(self) -> Group:
        """Group of each repository that no account in LOGINS owns."""
        return Group(OPEN_SOURCE_HEADING, self._folded(self._external))

    @cached_property
    def _my_projects(self) -> Group:
        """Group of each repository of the accounts, then the rest row."""
        return Group(
            MY_PROJECTS_HEADING, (*self._folded(self._owned), *self._rest_rows)
        )

    @staticmethod
    def _folded(
        rows: Sequence[tuple[str, int]],
    ) -> tuple[tuple[str, int], ...]:
        """Return the first rows of a group, the rest folded into one row."""
        if len(rows) <= GROUP_ROWS:
            return tuple(rows)
        folded = rows[GROUP_ROWS:]
        noun = 'repository' if len(folded) == 1 else 'repositories'
        label = f'{len(folded)} more {noun}'
        return (*rows[:GROUP_ROWS], (label, sum(count for _, count in folded)))

    @cached_property
    def _external(self) -> list[tuple[str, int]]:
        """Ordered rows whose owner is not an account in LOGINS."""
        return [
            row
            for row in self._ordered
                if not self._rank(row)
        ]  # fmt: skip

    @cached_property
    def _owned(self) -> list[tuple[str, int]]:
        """Ordered rows whose owner is an account in LOGINS."""
        return [
            row
            for row in self._ordered
                if self._rank(row)
        ]  # fmt: skip

    @cached_property
    def _rest_rows(self) -> tuple[tuple[str, int], ...]:
        """The rest row, or no row when the rest is not above zero."""
        if self._rest > 0:
            return ((REST_LABEL, self._rest),)
        return ()

    @cached_property
    def _ordered(self) -> list[tuple[str, int]]:
        """Every row by owner rank, then count, largest first, then name."""
        return sorted(
            self._counts.items(),
            key=lambda row: (self._rank(row), -row[1], row[0]),
        )

    def _rank(self, row: tuple[str, int]) -> int:
        """Return the place of the row owner in LOGINS from 1, else 0."""
        owner = row[0].partition('/')[0].casefold()
        return self._ranks.get(owner, 0)

    @cached_property
    def _rest(self) -> int:
        """Part of the total that no named row holds."""
        return self._total - sum(self._counts.values())

    @cached_property
    def _ranks(self) -> dict[str, int]:
        """Place in LOGINS from 1 of each casefolded login."""
        return {
            login.casefold(): rank
            for rank, login in enumerate(LOGINS, start=1)
        }


class Curve:
    """Monotone cubic curve through the points of one series.

    Between two points, the curve stays inside the range of their y values.
    """

    def __init__(self, points: Sequence[Point]) -> None:
        self._points = points

    @cached_property
    def path(self) -> str:
        """SVG path data: one cubic Bezier segment per interval.

        Each control point sits on the tangent of its nearer point, a
        third of the way across the interval.
        """
        commands = [f'M{self._points[0].x:.1f},{self._points[0].y:.1f}']
        for (left, right), (left_slope, right_slope) in zip(
            pairwise(self._points), pairwise(self._tangents), strict=True
        ):
            third = (right.x - left.x) / 3
            commands.append(
                f'C{left.x + third:.1f},{left.y + left_slope * third:.1f}'
                f' {right.x - third:.1f},{right.y - right_slope * third:.1f}'
                f' {right.x:.1f},{right.y:.1f}'
            )
        return ' '.join(commands)

    @cached_property
    def _tangents(self) -> tuple[float, ...]:
        """Slope of the curve at each point.

        An end point takes the slope of its one interval.
        """
        return (
            *self._secants[:1],
            *(
                self._tangent(before, after)
                for before, after in pairwise(self._secants)
            ),
            *self._secants[-1:],
        )

    @cached_property
    def _secants(self) -> tuple[float, ...]:
        """Slope of the straight line across each interval."""
        return tuple(
            (right.y - left.y) / (right.x - left.x)
            for left, right in pairwise(self._points)
        )

    @staticmethod
    def _tangent(before: float, after: float) -> float:
        """Return the curve slope at a point between two side slopes.

        The Fritsch-Carlson cap of three times the gentler side keeps both
        segments monotone.
        """
        if before * after <= 0:
            return 0.0
        mean = (before + after) / 2
        limit = 3 * min(abs(before), abs(after))
        return max(-limit, min(mean, limit))


def main(argv: Sequence[str] | None = None) -> None:
    """Write the combined activity chart to the requested path."""
    parser = ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        '--out',
        default='activity.svg',
        help='path of the SVG file to write',
    )
    args = parser.parse_args(argv)

    end = datetime.now(UTC).date() - timedelta(days=1)
    history = ContributionHistory(
        LOGINS,
        end - timedelta(days=WINDOW_DAYS - 1),
        end,
        getenv('GH_TOKEN', ''),
    )
    chart = ActivityChart(
        history.daily_totals, history.series, history.repository_counts
    )
    Path(args.out).write_text(chart.svg, encoding='utf-8')


if __name__ == '__main__':
    main()
