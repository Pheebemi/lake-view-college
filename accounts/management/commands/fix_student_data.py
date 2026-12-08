"""
Safe clean-up of student records already in the system.

    python manage.py fix_student_data            # preview only, saves nothing
    python manage.py fix_student_data --commit   # really apply

Fixes
1. A letter O typed instead of a zero at the end of an ID (LCE/PU/24U/OO04 -> LCE/PU/24U/0004),
   only when the corrected ID is not already taken.
2. Admission year that disagrees with the year in the student's own ID (24U -> 2024).

Not changed on purpose (students log in with their ID, so changing it would lock them out):
upper/lower case in IDs and 3-digit vs 4-digit numbers. They are only counted.
Passwords are never touched.
"""
import re

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.db import transaction

from accounts.models import StudentProfile

from .import_student_form import id_parts

User = get_user_model()


def fix_letter_o(id_number):
    """Replace O/o by 0 in the last segment when that segment is otherwise digits."""
    head, sep, tail = id_number.rpartition('/')
    if not sep or not re.fullmatch(r'[0-9Oo]{1,4}', tail) or not re.search(r'[Oo]', tail):
        return None
    return head + '/' + tail.replace('O', '0').replace('o', '0')


class Command(BaseCommand):
    help = 'Fix typos in existing student IDs and admission years (preview unless --commit).'

    def add_arguments(self, parser):
        parser.add_argument('--commit', action='store_true')

    def handle(self, *args, **opts):
        commit = opts['commit']
        self.stdout.write(self.style.WARNING('SAVING FOR REAL' if commit else 'PREVIEW ONLY - nothing will be saved'))
        taken = {u.id_number.upper() for u in User.objects.exclude(id_number__isnull=True) if u.id_number}
        id_fixes = year_fixes = skipped = 0
        with transaction.atomic():
            for p in StudentProfile.objects.select_related('user'):
                u = p.user
                if not u.id_number:
                    continue
                fixed = fix_letter_o(u.id_number)
                if fixed:
                    if fixed.upper() in taken:
                        skipped += 1
                        self.stdout.write(self.style.ERROR(f'  SKIP  {u.id_number}: {fixed} is already taken'))
                    else:
                        self.stdout.write(f'  ID    {u.id_number} -> {fixed}  ({u.get_full_name()})')
                        taken.discard(u.id_number.upper())
                        taken.add(fixed.upper())
                        u.id_number = fixed
                        if commit:
                            u.save(update_fields=['id_number'])
                        id_fixes += 1
                parts = id_parts(u.id_number)
                if parts and p.admission_year != '20' + parts[0]:
                    self.stdout.write(f'  YEAR  {u.id_number}: admission year {p.admission_year} -> 20{parts[0]}'
                                      f'  ({u.get_full_name()})')
                    p.admission_year = '20' + parts[0]
                    if commit:
                        p.save(update_fields=['admission_year'])
                    year_fixes += 1
        students = [u.id_number for u in User.objects.filter(user_type='student') if u.id_number]
        lower = sum(1 for i in students if i != i.upper())
        short = sum(1 for i in students if re.search(r'/\d{1,3}$', i))
        self.stdout.write(f'\nID typos fixed: {id_fixes} (skipped {skipped})')
        self.stdout.write(f'Admission years fixed: {year_fixes}')
        self.stdout.write(f'Left alone: {lower} IDs with lower-case letters, {short} IDs with fewer than 4 digits')
        self.stdout.write(self.style.SUCCESS('Done - saved.') if commit else
                          self.style.WARNING('Preview only. Run again with --commit to save.'))
