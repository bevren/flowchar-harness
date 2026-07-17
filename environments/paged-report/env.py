"""Paged-report environment: real sqlite-backed tools for the "loop-test"
flowchart (fetch_page loop -> summarize).

Reports are stored page by page; fetch_page returns real page content and the
outcome ("next page" / "No") comes from comparing the page number with the
report's actual page count, so the loop length is driven by data. summarize
refuses to run until every page has actually been fetched.
"""
from environment import EnvError

EXPORT = 'loop-test'

SCHEMA = """
CREATE TABLE reports (
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  pages INTEGER NOT NULL
);
CREATE TABLE report_pages (
  report_id TEXT NOT NULL REFERENCES reports(id),
  page INTEGER NOT NULL,
  content TEXT NOT NULL,
  PRIMARY KEY (report_id, page)
);
CREATE TABLE fetch_log (
  report_id TEXT NOT NULL,
  page INTEGER NOT NULL
);
CREATE TABLE summaries (
  report_id TEXT NOT NULL REFERENCES reports(id),
  content TEXT NOT NULL
);
CREATE TABLE session_state (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
"""

TOPICS = ['quarterly revenue', 'server uptime', 'customer churn', 'the ad campaign',
          'inventory turnover', 'support ticket volume', 'regional sales', 'onboarding funnel']
VERBS = ['increased', 'dropped', 'stabilized', 'doubled', 'recovered', 'plateaued']
TAILS = ['compared to last month', 'across all regions', 'after the pricing change',
         'in the enterprise segment', 'despite seasonal effects', 'for the third week in a row']

REPORTS = [
    ('R-101', 'Q1 Sales Review'),
    ('R-102', 'Infrastructure Health Report'),
    ('R-103', 'Marketing Performance Digest'),
    ('R-104', 'Customer Success Quarterly'),
]


def _page_text(rng, page):
    lines = [f'{rng.choice(TOPICS).capitalize()} {rng.choice(VERBS)} '
             f'{rng.randint(2, 40)}% {rng.choice(TAILS)}.' for _ in range(3)]
    return f'[page {page}] ' + ' '.join(lines)


def seed(db, rng):
    for rid, title in REPORTS:
        pages = rng.randint(2, 6)
        db.execute('INSERT INTO reports (id, title, pages) VALUES (?,?,?)', (rid, title, pages))
        for p in range(1, pages + 1):
            db.execute('INSERT INTO report_pages (report_id, page, content) VALUES (?,?,?)',
                       (rid, p, _page_text(rng, p)))


def _active_report(db):
    row = db.execute("SELECT value FROM session_state WHERE key='active_report'").fetchone()
    if row is None:
        raise EnvError('no active report for this task')
    return db.execute('SELECT * FROM reports WHERE id=?', (row['value'],)).fetchone()


def fetch_page(db, args):
    r = _active_report(db)
    page = int(args['page'])
    if page < 1 or page > r['pages']:
        raise EnvError(f"report {r['id']} has pages 1..{r['pages']}, got {page}")
    row = db.execute('SELECT content FROM report_pages WHERE report_id=? AND page=?',
                     (r['id'], page)).fetchone()
    db.execute('INSERT INTO fetch_log (report_id, page) VALUES (?,?)', (r['id'], page))
    return {'status': 'ok', 'page': page, 'total_pages': r['pages'], 'content': row['content'],
            'outcome': 'next page' if page < r['pages'] else 'No'}


def summarize(db, args):
    r = _active_report(db)
    fetched = {row['page'] for row in db.execute(
        'SELECT DISTINCT page FROM fetch_log WHERE report_id=?', (r['id'],))}
    missing = [p for p in range(1, r['pages'] + 1) if p not in fetched]
    if missing:
        raise EnvError(f'cannot summarize: page(s) {missing} of report {r["id"]} not fetched yet')
    rows = db.execute('SELECT content FROM report_pages WHERE report_id=? ORDER BY page',
                      (r['id'],)).fetchall()
    lead = [row['content'].split('] ', 1)[1].split('.')[0] for row in rows]
    summary = f'{r["title"]} ({r["pages"]} pages): ' + '; '.join(lead) + '.'
    db.execute('INSERT INTO summaries (report_id, content) VALUES (?,?)', (r['id'], summary))
    return {'status': 'ok', 'summary': summary}


HANDLERS = {'fetch_page': fetch_page, 'summarize': summarize}


def _scenario(name, pages):
    state = {}

    def setup(db, rng):
        rid, title = rng.choice(REPORTS)
        state['id'] = rid
        db.execute('UPDATE reports SET pages=? WHERE id=?', (pages, rid))
        db.execute('DELETE FROM report_pages WHERE report_id=?', (rid,))
        for p in range(1, pages + 1):
            db.execute('INSERT INTO report_pages (report_id, page, content) VALUES (?,?,?)',
                       (rid, p, _page_text(rng, p)))
        db.execute("INSERT INTO session_state (key, value) VALUES ('active_report', ?)", (rid,))
        return (f"Summarize the report '{title}' ({rid}). "
                'Fetch its pages one by one starting from page 1, then produce the summary.')

    def check(db):
        rid = state['id']
        r = db.execute('SELECT pages FROM reports WHERE id=?', (rid,)).fetchone()
        fetched = {row['page'] for row in db.execute(
            'SELECT DISTINCT page FROM fetch_log WHERE report_id=?', (rid,))}
        if fetched != set(range(1, r['pages'] + 1)):
            return f'pages fetched {sorted(fetched)} != expected 1..{r["pages"]}'
        n = db.execute('SELECT COUNT(*) FROM summaries WHERE report_id=?', (rid,)).fetchone()[0]
        if n != 1:
            return f'expected 1 summary, found {n}'
        return None

    return {'name': name, 'path': 1, 'setup': setup, 'check': check}


SCENARIOS = [
    _scenario('single-page', 1),
    _scenario('three-pages', 3),
    _scenario('five-pages', 5),
]
