"""
Upload a list of courses and offer them to departments at one level, from a CSV file.

    python manage.py upload_course_list accounts/data/nce2_courses.csv --level NCE2            (preview only)
    python manage.py upload_course_list accounts/data/nce2_courses.csv --level NCE2 --commit    (save)

CSV columns:  code, title, credits, semester, departments, hold, note
  departments  department short codes separated by ';' (e.g. NCPC;NCPS), or ALL for every department of
               the level's programme.
  hold         if filled in, the row is skipped and the text is shown as the reason.
  note         shown in the preview only.

Safe to run again: a course or offering that already exists is left alone. A course is never changed.
The preview runs exactly the same steps as the real run and then undoes them, so what you see is what you get.
"""
import csv
import difflib
import re
from collections import Counter

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from accounts.models import Course, CourseOffering, Department, Level

SUFFIX = {'degree': '_DEG', 'nd': '_ND', 'nce': '_NCE'}


def key(code):
    """Compare codes ignoring spaces and case, so 'POL 211' and 'pol211 ' are the same."""
    return re.sub(r'\s+', '', code or '').upper()


def tidy(text):
    return re.sub(r'\s+', ' ', (text or '').strip())


class Held(Exception):
    """A row that is not uploaded, with the reason."""


class Command(BaseCommand):
    help = 'Upload courses and their offerings for one level from a CSV file (preview unless --commit).'

    def add_arguments(self, parser):
        parser.add_argument('csv_file')
        parser.add_argument('--level', required=True, help="Level name, e.g. NCE2")
        parser.add_argument('--commit', action='store_true', help='Save. Without it nothing is saved.')

    def handle(self, *args, **opts):
        try:
            level = Level.objects.get(name=opts['level'])
        except Level.DoesNotExist:
            raise CommandError(f"Level '{opts['level']}' not found.")
        try:
            with open(opts['csv_file'], newline='', encoding='utf-8-sig') as f:
                rows = list(csv.DictReader(f))
        except OSError as e:
            raise CommandError(f"Cannot read {opts['csv_file']}: {e}")
        missing = {'code', 'title', 'credits', 'semester', 'departments'} - set(rows[0].keys() if rows else [])
        if missing:
            raise CommandError(f"The CSV is missing column(s): {', '.join(sorted(missing))}")

        commit = opts['commit']
        self.stdout.write(self.style.WARNING('SAVING FOR REAL') if commit else 'PREVIEW ONLY - nothing will be saved')
        self.stdout.write(f"Level: {level.display_name} ({level.programme_type})")

        programme = level.programme_type
        departments = list(Department.objects.filter(faculty__programme_type=programme).select_related('faculty'))
        by_short = {}
        for d in departments:
            by_short.setdefault((d.short_name or '').strip().upper(), []).append(d)
        self.stdout.write('Departments: ' + ', '.join(sorted(by_short)))

        stats = Counter()
        held, per_dept, notes = [], Counter(), []
        with transaction.atomic():
            # everything below is saved only when --commit; otherwise it is rolled back at the end
            existing = {}
            for c in Course.objects.all():
                existing.setdefault(key(c.code), []).append(c)

            for n, row in enumerate(rows, start=2):
                code = tidy(row.get('code'))
                label = f"{code or '(no code)'} {tidy(row.get('title'))[:50]}"
                try:
                    if tidy(row.get('hold')):
                        raise Held(tidy(row['hold']))
                    title, semester = tidy(row.get('title')), tidy(row.get('semester')).lower()
                    if not code or not title:
                        raise Held('code or title is empty')
                    if semester not in ('first', 'second'):
                        raise Held(f"semester must be first or second, not '{semester}'")
                    try:
                        credits = int(tidy(row.get('credits')))
                    except ValueError:
                        raise Held('credits is missing')
                    if not 0 < credits <= 12:
                        raise Held(f'credits {credits} is not sensible')

                    depts = self.resolve_departments(tidy(row.get('departments')), by_short, departments)
                    course, state = self.find_or_create_course(code, title, credits, semester, programme, existing)
                    stats['courses_new' if state == 'new' else 'courses_existing'] += 1
                    made = 0
                    for d in depts:
                        _, created = CourseOffering.objects.get_or_create(
                            course=course, department=d, level=level, defaults={'is_active': True})
                        stats['offerings_new' if created else 'offerings_existing'] += 1
                        made += created
                        if created:
                            per_dept[d.short_name] += 1
                    renamed = f" (code {course.code})" if key(course.code) != key(code) else ''
                    extra = f"  NOTE: {tidy(row.get('note'))}" if tidy(row.get('note')) else ''
                    self.stdout.write(f"  {state.upper():6} {label}{renamed} -> {made} new offering(s) of {len(depts)}{extra}")
                except Held as why:
                    stats['held'] += 1
                    held.append((label, str(why)))
            if not commit:
                transaction.set_rollback(True)

        self.stdout.write('')
        self.stdout.write(f"Courses:   {stats['courses_new']} new, {stats['courses_existing']} already there")
        self.stdout.write(f"Offerings: {stats['offerings_new']} new, {stats['offerings_existing']} already there")
        self.stdout.write(f"Held back: {stats['held']}")
        for label, why in held:
            self.stdout.write(f"  HELD  {label} | {why}")
        if per_dept:
            self.stdout.write('New offerings per department: ' + ', '.join(f'{k} {v}' for k, v in sorted(per_dept.items())))
        self.stdout.write(self.style.SUCCESS('Done - saved.') if commit else 'Preview only. Run again with --commit to save.')

    @staticmethod
    def resolve_departments(text, by_short, departments):
        if not text:
            raise Held('no department given')
        if text.upper() == 'ALL':
            return departments
        out = []
        for short in [s.strip().upper() for s in re.split(r'[;,]', text) if s.strip()]:
            found = by_short.get(short, [])
            if not found:
                raise Held(f"department '{short}' not found among this programme's departments")
            if len(found) > 1:
                raise Held(f"department code '{short}' matches more than one department")
            out.append(found[0])
        return out

    @staticmethod
    def find_or_create_course(code, title, credits, semester, programme, existing):
        """Reuse a course of the same programme and never change it. A code owned by another programme
        gets its own code with the _NCE / _ND / _DEG suffix, as the earlier uploads did."""
        def programmes(c):
            return {o.department.faculty.programme_type for o in c.offerings.select_related('department__faculty')}

        def reuse(c):
            if c.semester != semester:
                raise Held(f"code {c.code} already exists in the {c.semester} semester")
            if difflib.SequenceMatcher(None, c.title.lower(), title.lower()).ratio() < 0.5:
                raise Held(f"code {c.code} is already used by a different course: '{c.title}'")
            return c, 'exists'

        other_programme = False
        for c in existing.get(key(code), []):
            progs = programmes(c)
            if progs and progs != {programme}:
                other_programme = True
                continue
            return reuse(c)
        if other_programme:
            code = f"{code}{SUFFIX[programme]}"
            for c in existing.get(key(code), []):
                return reuse(c)
        course = Course.objects.create(code=code, title=title, credits=credits, semester=semester,
                                       created_by=None, is_active=True)
        existing.setdefault(key(code), []).append(course)
        return course, 'new'
