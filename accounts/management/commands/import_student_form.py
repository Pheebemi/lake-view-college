"""
Add students from the Google Form export without duplicating anyone.

    python manage.py import_student_form form.csv            # preview only, saves nothing
    python manage.py import_student_form form.csv --commit   # really add them

Rules
- One person per email address; if they submitted more than once the LATEST answers win.
- Someone already in the system is skipped, never changed. Matched by ID number
  (ignoring case/spacing), then by email, then by name within the same department.
- New degree students get the level they typed, in the current (active) session.
  Their ID is rebuilt in the standard form LCE/<DEPT>/<YY>U/<NNNN>. If that ID is
  missing, unreadable or already belongs to somebody else, the student is flagged
  and NOT added so a person can decide.
- NCE / ND rows are only listed for review (there are very few).
- A report is written to import_report.csv (one row per person, with what happened).
"""
import csv
import re
from collections import OrderedDict
from difflib import SequenceMatcher

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from accounts.models import AcademicSession, Department, Level, StudentProfile
from accounts.student_ids import id_prefix, next_student_id

User = get_user_model()

# Department as written on the form -> (short names it may have in our database, code used in IDs)
DEPARTMENTS = {
    'computer science': (['CSC', 'CS'], 'CS'),
    'health education': (['HED', 'HE'], 'HE'),
    'biology education': (['BED', 'BE'], 'BE'),
    'statistics': (['STA', 'STAT'], 'STA'),
    'english language': (['ENG', 'ELS', 'ENGL'], 'ENG'),
    'christian religious studies': (['CRS'], 'CRS'),
    'accounting': (['ACC'], 'ACC'),
    'business administration': (['BUS', 'BUA'], 'BUA'),
    'public administration': (['PAD', 'PUB', 'PU'], 'PU'),
    'economics': (['ECO'], 'ECO'),
    'political science': (['POL', 'PSC'], 'PSC'),
    'sociology': (['SOC'], 'SOC'),
    'islamic religious studies': (['IRS', 'IS'], 'IS'),
}
DEPT_COLUMNS = [
    'Department (Faculty of Education)', 'Department (Faculty of Science)',
    'Department (Faculty of Arts)', 'Department (Faculty of Management Sciences)',
    'Department (Faculty of Social Sciences)',
]
LEVELS = {'100 level': '100', '200 level': '200', '300 level': '300', '400 level': '400',
          'nd 1': 'ND1', 'nd 2': 'ND2', 'nce 1': 'NCE1', 'nce 2': 'NCE2'}
# Where each programme's department and level are on the form.
PROGRAMME_COLUMNS = {'degree': (DEPT_COLUMNS, 'Current Level (Degree)'),
                     'nd': (['Department (ND)'], 'Current Level (ND)'),
                     'nce': (['Department (NCE)'], 'Current Level (NCE)')}
FINAL_LEVELS = {'ND2', 'NCE2'}                 # two-year programmes: finishing level
TEMP_EMAIL_DOMAINS = ('yopmail.com', 'mailinator.com', 'tempmail.com', '10minutemail.com', 'guerrillamail.com')


def norm_id(value):
    return re.sub(r'[^A-Z0-9]', '', (value or '').upper())


def clean_name(value):
    return ' '.join((value or '').replace('.', ' ').split())


def name_key(value):
    return ' '.join(sorted(re.sub(r'[^a-z ]', ' ', (value or '').lower()).split()))


def same_person(a, b):
    """Names count as the same when the words match, one name holds all the words of the
    other (2+ words), or they are almost identical."""
    ka, kb = name_key(a), name_key(b)
    if not ka or not kb:
        return False
    if ka == kb:
        return True
    ta, tb = set(ka.split()), set(kb.split())
    small, big = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    if len(small) >= 2 and small <= big:
        return True
    return SequenceMatcher(None, ka, kb).ratio() >= 0.88


def share_a_name(a, b):
    """Loose check used only to stop an ID typo from silently hiding a different person."""
    ta = {t for t in name_key(a).split() if len(t) >= 3}
    tb = {t for t in name_key(b).split() if len(t) >= 3}
    return bool(ta & tb) or SequenceMatcher(None, name_key(a), name_key(b)).ratio() >= 0.6


def id_parts(raw):
    """(year, number) from a typed or stored ID, or None when it cannot be read."""
    tokens = [t for t in re.split(r'[^A-Za-z0-9]+', raw or '') if t]
    if not tokens or not tokens[-1].isdigit() or len(tokens[-1]) > 4:
        return None
    for t in tokens[:-1]:
        m = re.fullmatch(r'[A-Z]{0,2}(2[3-6])[A-Z]{0,2}', t.upper()) or re.fullmatch(r'(2[3-6])4', t)
        if m:
            return m.group(1), int(tokens[-1])
    return None


def build_id(raw, dept_code):
    """Return (id_number, problem). Year comes from the typed ID, the number is its last digits."""
    tokens = [t for t in re.split(r'[^A-Za-z0-9]+', raw or '') if t]
    if not tokens:
        return None, 'no ID typed'
    last = tokens[-1]
    if not last.isdigit() or len(last) > 4:
        return None, f'ID has no clear number ({raw.strip()})'
    year = None
    for t in tokens[:-1]:
        m = re.fullmatch(r'[A-Z]{0,2}(2[3-6])[A-Z]{0,2}', t.upper()) or re.fullmatch(r'(2[3-6])4', t)
        if m:
            year = m.group(1)
            break
    if not year:
        return None, f'ID has no clear year ({raw.strip()})'
    return f'LCE/{dept_code}/{year}U/{int(last):04d}', None


class Command(BaseCommand):
    help = 'Add students from the Google Form CSV without creating duplicates (preview unless --commit).'

    def add_arguments(self, parser):
        parser.add_argument('csv_path')
        parser.add_argument('--commit', action='store_true', help='Actually save. Without it nothing is changed.')
        parser.add_argument('--session', help='Session name to place new students in (default: the active session)')
        parser.add_argument('--report', default='import_report.csv')

    # ------------------------------------------------------------------ helpers
    def _department(self, form_name, programme='degree'):
        key = form_name.strip().lower()
        shorts, code = DEPARTMENTS.get(key, ([], None)) if programme == 'degree' else ([], None)
        qs = Department.objects.filter(faculty__programme_type=programme)
        dept = qs.filter(name__iexact=form_name.strip()).first()
        if not dept:
            for s in shorts:
                dept = qs.filter(short_name__iexact=s).first()
                if dept:
                    break
        return dept, code

    def handle(self, *args, **opts):
        commit = opts['commit']
        try:
            rows = list(csv.DictReader(open(opts['csv_path'], encoding='utf-8-sig')))
        except OSError as e:
            raise CommandError(f'Cannot read {opts["csv_path"]}: {e}')
        if opts['session']:
            session = AcademicSession.objects.filter(name=opts['session']).first()
        else:
            session = AcademicSession.objects.filter(is_active=True).first()
        if not session:
            raise CommandError('No session found. Pass --session "2025/2026" or set an active session.')
        sample = StudentProfile.objects.filter(programme_type='degree').first()
        program = sample.program if sample else 'BSc'

        self.stdout.write(self.style.WARNING('SAVING FOR REAL' if commit else 'PREVIEW ONLY - nothing will be saved'))
        self.stdout.write(f'New students go into session: {session.name}')
        self.stdout.write('Degree departments in database: ' + ', '.join(
            f'{d.name} [{d.short_name}]' for d in Department.objects.filter(faculty__programme_type="degree")))

        # ---- one entry per person (email), latest submission wins
        people = OrderedDict()
        for r in rows:
            email = (r.get('Email Address') or '').strip().lower()
            key = email or name_key(r.get('Full Name'))
            people.setdefault(key, []).append(r)

        all_students = User.objects.filter(user_type='student')
        existing_users = list(all_students.filter(studentprofile__isnull=False)
                              .select_related('studentprofile__department'))
        no_profile = all_students.filter(studentprofile__isnull=True).count()
        if no_profile:
            self.stdout.write(self.style.WARNING(
                f'{no_profile} student account(s) have no student profile and are ignored for matching.'))
        by_id = {norm_id(u.id_number): u for u in existing_users if u.id_number}
        by_parts = {}
        for u in existing_users:
            parts = id_parts(u.id_number)
            if parts:
                by_parts.setdefault((u.studentprofile.department_id,) + parts, u)
        by_email = {}
        for u in existing_users:
            if u.email:
                by_email.setdefault(u.email.lower(), []).append(u)

        report, cands, intake_mismatch = [], [], 0
        counts = {'NEW': 0, 'EXISTS': 0, 'FLAG': 0, 'REVIEW': 0}

        def add(action, who, detail, raw, rec=None):
            counts[action] += 1
            report.append({'action': action, 'name': who, 'form_id': raw, 'detail': detail,
                           **({k: rec.get(k, '') for k in ('id', 'department', 'level', 'email', 'phone')} if rec else {})})

        with transaction.atomic():
            for subs in people.values():
                r = subs[-1]
                name = clean_name(r['Full Name'])
                raw_id = (r.get('Student ID Number') or '').strip()
                email = (r.get('Email Address') or '').strip()
                programme = (r.get('Programme') or '').strip().lower()
                note = f'{len(subs)} submissions, used the latest' if len(subs) > 1 else ''
                if len(subs) > 1 and len({(s['Student ID Number'].strip().lower(), s['Current Level (Degree)'],
                                           s['Current Level (ND)'], s['Current Level (NCE)'],
                                           s['Which session did you enrol?']) for s in subs}) > 1:
                    note += ' (answers differed - please check)'
                if email.lower().endswith(tuple('@' + d for d in TEMP_EMAIL_DOMAINS)):
                    note = (note + ' ' if note else '') + 'CHECK: temporary email address'

                if programme not in PROGRAMME_COLUMNS:
                    add('FLAG', name, f'programme "{r.get("Programme")}" not recognised', raw_id)
                    continue
                dept_cols, level_col = PROGRAMME_COLUMNS[programme]
                dept_name = next((r[c].strip() for c in dept_cols if (r.get(c) or '').strip()), '')
                dept, code = self._department(dept_name, programme)
                level_name = LEVELS.get((r.get(level_col) or '').strip().lower())

                # ---- already in the system? (ID, ID digits within the department, email, then name)
                existing, how = None, ''
                # Only IDs in the school's own style (LCE...) are compared with the numbers we issued; an ND/NCE
                # ID from another scheme (e.g. APK/PHT/25/002) must not be mistaken for LCE/DIP/PH/25/0002.
                own_style = programme == 'degree' or raw_id.upper().replace(' ', '').startswith(('LCE', 'LEC'))
                if own_style and raw_id and by_id.get(norm_id(raw_id)):
                    existing, how = by_id[norm_id(raw_id)], 'ID'
                if own_style and not existing and dept and id_parts(raw_id):
                    existing = by_parts.get((dept.id,) + id_parts(raw_id))
                    how = 'ID number'
                if existing and not share_a_name(name, existing.get_full_name()):
                    clash = existing          # the typed ID belongs to someone with a different name
                    existing = None
                else:
                    clash = None
                if not existing and email:
                    cand = [u for u in by_email.get(email.lower(), []) if same_person(name, u.get_full_name())]
                    existing, how = (cand[0] if cand else None), 'email'
                if not existing:
                    pool = [u for u in existing_users
                            if (dept is None or u.studentprofile.department_id == dept.id)
                            and same_person(name, u.get_full_name())]
                    if pool:
                        pool.sort(key=lambda u: (name_key(u.get_full_name()) != name_key(name),
                                                 -SequenceMatcher(None, name_key(name), name_key(u.get_full_name())).ratio()))
                        existing, how = pool[0], 'name'
                if not existing and clash:
                    add('FLAG', name, f'the ID typed belongs to a different person: {clash.get_full_name()} '
                        f'({clash.id_number}) - same person? decide', raw_id)
                    continue
                if existing:
                    ep = existing.studentprofile
                    lvl = f"; form says {level_name} level, system has {ep.current_level.name}" \
                        if level_name and level_name != ep.current_level.name else ''
                    add('EXISTS', name, f'already in system as {existing.id_number} ({ep.department.short_name} '
                        f'{ep.current_level.name}, matched by {how}); left unchanged{lvl}. {note}'.strip(), raw_id)
                    continue

                # ---- can we add them?
                problems = []
                if not dept:
                    problems.append(f'department "{dept_name}" not found')
                if not level_name:
                    problems.append('level missing')
                level = Level.objects.filter(name=level_name, programme_type=programme).first() if level_name else None
                if level_name and not level:
                    problems.append(f'level {level_name} not set up')
                if not name:
                    problems.append('no name')
                cand_session, auto = session, False
                if programme == 'degree':
                    new_id, bad = build_id(raw_id, code) if code else (None, 'no department code')
                    if bad:
                        problems.append(bad)
                    if new_id and User.objects.filter(id_number__iexact=new_id).exists():
                        owner = User.objects.filter(id_number__iexact=new_id).first()
                        problems.append(f'ID {new_id} already belongs to {owner.get_full_name()}')
                    year = '20' + new_id.split('/')[2][:2] if new_id else ''
                else:
                    # ND / NCE: the year of admission is the session they enrolled in; typed IDs follow other
                    # schemes, so they get the next free standard number. Finished students stay in the
                    # session they finished in, not the current one.
                    new_id, auto = None, True
                    enrolled = re.match(r'(20\d\d)', (r.get('Which session did you enrol?') or '').strip())
                    parts = id_parts(raw_id)
                    year = enrolled.group(1) if enrolled else ('20' + parts[0] if parts else '')
                    if not year:
                        problems.append('cannot tell the year of admission')
                    elif level_name in FINAL_LEVELS and int(year) + 2 <= session.start_year:
                        finished = AcademicSession.objects.filter(start_year=int(year) + 1).first()
                        if finished:
                            cand_session = finished
                            note = (note + ' ' if note else '') + f'FINISHED: placed in {finished.name}'
                        else:
                            problems.append(f'finished in {int(year) + 1}/{int(year) + 2} but that session does not exist')
                if problems:
                    add('FLAG', name, '; '.join(problems), raw_id)
                    continue
                if programme == 'degree':
                    expected = (session.start_year - int(year) + 1) * 100   # e.g. 2026/2027 and 2024 intake -> 300
                    if level_name and int(level_name) != expected:
                        intake_mismatch += 1
                        note = (note + ' ' if note else '') + (
                            f'CHECK: {year} intake typed as {level_name} level (would normally be {expected} in {session.name})')
                cands.append({'r': r, 'name': name, 'raw_id': raw_id, 'id': new_id, 'dept': dept, 'level': level,
                              'year': year, 'email': email, 'note': note, 'session': cand_session, 'auto': auto})

            # ---- anyone wanting the same ID, or who looks like the same person twice, is held back
            for c in cands:
                others = [o for o in cands if o is not c and (
                    (o['id'] and o['id'] == c['id']) or same_person(o['name'], c['name']))]
                if others:
                    c['hold'] = ('same ID or same person as: ' + ', '.join(
                        f"{o['name']} ({o['raw_id']})" for o in others) + ' - decide who is right')
            auto_used = {}
            for c in cands:
                r = c['r']
                if c.get('hold'):
                    add('FLAG', c['name'], c['hold'], c['raw_id'])
                    continue
                if c['auto']:        # next free standard number, counting those given earlier in this same run
                    prefix = id_prefix(c['dept'], c['year'])
                    if prefix not in auto_used:      # first free number, read once before anyone here is saved
                        auto_used[prefix] = int(next_student_id(c['dept'], c['year'])[len(prefix):])
                    c['id'] = f"{prefix}{auto_used[prefix]:04d}"
                    auto_used[prefix] += 1
                parts = c['name'].split(' ', 1)
                gender = {'male': 'M', 'female': 'F'}.get((r.get('Gender') or '').strip().lower(), 'O')
                rec = {'id': c['id'], 'department': c['dept'].short_name, 'level': c['level'].name,
                       'email': c['email'], 'phone': (r.get('Phone Number') or '').strip()}
                if commit:
                    user = User(username=c['id'].replace('/', '_').lower(), first_name=parts[0].title()[:150],
                                last_name=(parts[1].title() if len(parts) > 1 else '')[:150],
                                email=c['email'], phone_number=rec['phone'][:15], user_type='student',
                                id_number=c['id'], is_verified=True)
                    user.set_password(c['id'])
                    user.save()
                    p, _ = StudentProfile.objects.get_or_create(user=user)
                    p.faculty, p.department, p.current_level = c['dept'].faculty, c['dept'], c['level']
                    p.programme_type, p.program, p.admission_year = c['dept'].faculty.programme_type, program, c['year']
                    p.gender, p.current_semester, p.current_session = gender, 'first', c['session']
                    p.permanent_address = ' '.join((r.get('Home Address') or '').split())[:100]
                    p.state_of_origin = p.local_government = ''
                    p.save()
                add('NEW', c['name'], c['note'], c['raw_id'], rec)

        fields = ['action', 'name', 'form_id', 'id', 'department', 'level', 'email', 'phone', 'detail']
        with open(opts['report'], 'w', newline='', encoding='utf-8') as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            w.writerows(report)

        self.stdout.write('')
        for a in ('NEW', 'EXISTS', 'FLAG', 'REVIEW'):
            self.stdout.write(f'{a:7} {counts[a]}')
        for row in report:
            if row['action'] in ('FLAG', 'REVIEW') or 'differed' in row['detail'] or 'form says' in row['detail']:
                self.stdout.write(f"  {row['action']:6} {row['name']} | {row['form_id']} | {row['detail']}")
        self.stdout.write(f'\n{intake_mismatch} new students have an ID year that does not fit their typed level '
                          f'(could be direct entry). Imported as typed; marked CHECK in the report.')
        self.stdout.write(f'Full report: {opts["report"]}')
        self.stdout.write(self.style.SUCCESS('Done - students saved.') if commit else
                          self.style.WARNING('Preview only. Run again with --commit to save.'))
