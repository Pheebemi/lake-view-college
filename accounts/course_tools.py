"""Shared rules for adding courses, used by the exam officer's Courses pages and by upload_course_list."""
import difflib
import re

from .models import Course

# A code already used by another programme gets its own code with this ending (as the earlier uploads did).
SUFFIX = {'degree': '_DEG', 'nd': '_ND', 'nce': '_NCE'}


def key(code):
    """Compare codes ignoring spaces and case, so 'POL 211' and 'pol211 ' are the same."""
    return re.sub(r'\s+', '', code or '').upper()


def tidy(text):
    return re.sub(r'\s+', ' ', (text or '').strip())


class Held(Exception):
    """A course that cannot be added, with the reason in plain words."""


def existing_courses():
    out = {}
    for c in Course.objects.all():
        out.setdefault(key(c.code), []).append(c)
    return out


def programmes_of(course):
    return {o.department.faculty.programme_type for o in course.offerings.select_related('department__faculty')}


def find_or_create_course(code, title, credits, semester, programme, existing, created_by=None):
    """Return (course, 'new' | 'exists').

    A course of the same programme is reused and never changed. A code that belongs to another programme
    gets its own code with the _NCE / _ND / _DEG ending. Raises Held when the code clashes in a way that
    needs a person to decide."""
    def reuse(c):
        if c.semester != semester:
            raise Held(f"The code {c.code} already exists, but in the {c.semester} semester.")
        if difflib.SequenceMatcher(None, c.title.lower(), title.lower()).ratio() < 0.5:
            raise Held(f"The code {c.code} is already used by a different course: '{c.title}'.")
        return c, 'exists'

    other_programme = False
    for c in existing.get(key(code), []):
        progs = programmes_of(c)
        if progs and progs != {programme}:
            other_programme = True
            continue
        return reuse(c)
    if other_programme:
        code = f"{code}{SUFFIX[programme]}"
        for c in existing.get(key(code), []):
            return reuse(c)
    course = Course.objects.create(code=code, title=title, credits=credits, semester=semester,
                                   created_by=created_by, is_active=True)
    existing.setdefault(key(code), []).append(course)
    return course, 'new'
