"""
Safe clean-up of student records already in the system.

    python manage.py fix_student_data            # preview only, saves nothing
    python manage.py fix_student_data --commit   # really apply

Fixes
1. A letter O typed instead of a zero at the end of an ID (LCE/PU/24U/OO04 -> LCE/PU/24U/0004),
   only when the corrected ID is not already taken.
2. A number shorter than 4 digits at the end of an ID is padded to 4 (LCE/CS/24U/001 -> LCE/CS/24U/0001),
   again only when the new ID is not already taken.
3. Admission year that disagrees with the year in the student's own ID (24U -> 2024).

When an ID changes and the student's password is still the old ID (the default we set), the password
is moved to the new ID too so they can still log in. A password the student chose is never touched.
4. IDs are made upper case (lce/pu/24u/0001 -> LCE/PU/24U/0001).
"""
import re

from collections import Counter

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


def pad_number(id_number):
    """Pad the last segment to 4 digits when it is all digits and shorter."""
    head, sep, tail = id_number.rpartition('/')
    if not sep or not tail.isdigit() or len(tail) >= 4:
        return None
    return head + '/' + tail.zfill(4)


class Command(BaseCommand):
    help = 'Fix typos in existing student IDs and admission years (preview unless --commit).'

    def add_arguments(self, parser):
        parser.add_argument('--commit', action='store_true')

    def handle(self, *args, **opts):
        commit = opts['commit']
        self.stdout.write(self.style.WARNING('SAVING FOR REAL' if commit else 'PREVIEW ONLY - nothing will be saved'))
        taken = Counter(u.id_number.upper() for u in User.objects.exclude(id_number__isnull=True) if u.id_number)
        id_fixes = year_fixes = skipped = 0
        with transaction.atomic():
            for p in StudentProfile.objects.select_related('user'):
                u = p.user
                if not u.id_number:
                    continue
                old = u.id_number
                fixed = fix_letter_o(old) or old
                fixed = pad_number(fixed) or fixed
                fixed = fixed.upper()
                if fixed != old:
                    if taken[fixed.upper()] - (fixed.upper() == old.upper()) > 0:
                        skipped += 1
                        self.stdout.write(self.style.ERROR(f'  SKIP  {old}: {fixed} is already taken'))
                    else:
                        self.stdout.write(f'  ID    {old} -> {fixed}  ({u.get_full_name()})')
                        taken[old.upper()] -= 1
                        taken[fixed.upper()] += 1
                        if commit:
                            default_pw = u.check_password(old)
                            u.id_number = fixed
                            if default_pw:
                                u.set_password(fixed)
                            u.save()
                        else:
                            u.id_number = fixed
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
        self.stdout.write(f'\nIDs changed: {id_fixes} (skipped {skipped})')
        self.stdout.write(f'Admission years fixed: {year_fixes}')
        self.stdout.write(f'In the database now (before this run): {lower} IDs with lower-case letters, {short} IDs with fewer than 4 digits')
        self.stdout.write(self.style.SUCCESS('Done - saved.') if commit else
                          self.style.WARNING('Preview only. Run again with --commit to save.'))
