"""Exam officer: add courses, offer them to departments and levels, and stop or restart them.

Plain rules the pages follow, so the exam officer can do this alone:
  * A course is a code + title + credits + semester.  An OFFERING says which department takes it at which level.
  * Nothing is ever deleted. A course or an offering that should not be used is "stopped" and can be started again.
  * Code, credits and semester are locked once students have registered or have results, so old results never change.
"""
from django.contrib import messages
from django.contrib.auth.decorators import login_required, user_passes_test
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Prefetch, Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from .course_tools import Held, existing_courses, find_or_create_course, key, tidy
from .exam_officer_views import is_exam_officer
from .models import Course, CourseOffering, Department, Level, PROGRAMME_TYPE_CHOICES

PROGRAMMES = dict(PROGRAMME_TYPE_CHOICES)
SEMESTERS = (('first', 'First semester'), ('second', 'Second semester'))
BLANK_ROWS = 6


def _officer(view):
    return login_required(user_passes_test(is_exam_officer)(view))


def _assigned(request):
    """The programmes this exam officer looks after (Degree, ND, NCE), as set on their profile."""
    profile = getattr(request.user, 'examofficerprofile', None)
    return list(profile.assigned_programme_types) if profile else []


def _departments(assigned):
    return Department.objects.filter(faculty__programme_type__in=assigned).exclude(short_name__iexact='SCREENING') \
        .exclude(faculty__short_name='ADMIN').select_related('faculty').order_by('faculty__programme_type', 'name')


def _levels(assigned):
    return Level.objects.filter(programme_type__in=assigned).exclude(name__startswith='APP_') \
        .order_by('programme_type', 'order')


def _programme_choices(assigned):
    return [(v, n) for v, n in PROGRAMME_TYPE_CHOICES if v in assigned]


def _course_or_404(request, pk, **kwargs):
    """A course this officer may work on: one nobody offers yet, or one offered in a programme they look after."""
    qs = Course.objects.filter(**kwargs) if kwargs else Course.objects.all()
    course = get_object_or_404(qs, pk=pk)
    progs = {o.department.faculty.programme_type for o in course.offerings.select_related('department__faculty')}
    if progs and not progs & set(_assigned(request)):
        raise Http404('Not your programme')
    return course


def _int_list(values):
    out = []
    for v in values:
        if str(v).isdigit():
            out.append(int(v))
    return out


def _pick(queryset, ids, programme, kind):
    """The chosen departments or levels, all of which must belong to the chosen programme."""
    chosen = list(queryset.filter(id__in=ids))
    wrong = [x for x in chosen if (x.faculty.programme_type if kind == 'dept' else x.programme_type) != programme]
    wrong += sorted(set(ids) - {x.id for x in chosen})            # ticked, but not one this officer may use
    return chosen, wrong


def _course_summary(course):
    """'NCE 2: NCPC, NCPS' lines for the list page (only offerings that are switched on)."""
    by_level = {}
    for o in course.offerings.all():
        if o.is_active:
            by_level.setdefault((o.level.order, o.level.display_name), []).append(o.department.short_name or o.department.name)
    return [{'level': lv[1], 'departments': sorted(d)} for lv, d in sorted(by_level.items())]


@_officer
def exam_officer_courses(request):
    q = (request.GET.get('q') or '').strip()
    assigned = _assigned(request)
    f = {k: (request.GET.get(k) or '').strip() for k in ('programme', 'level', 'department', 'semester', 'status')}
    offerings = CourseOffering.objects.select_related('department', 'level').order_by('level__order', 'department__name')
    courses = Course.objects.prefetch_related(Prefetch('offerings', queryset=offerings)).order_by('code').filter(
        Q(offerings__department__faculty__programme_type__in=assigned) | Q(offerings__isnull=True))
    if q:
        courses = courses.filter(Q(code__icontains=q) | Q(title__icontains=q))
    # one offering must match all of programme, level and department together
    on_offering = {}
    if f['programme'] in assigned:
        on_offering['offerings__department__faculty__programme_type'] = f['programme']
    if f['level'].isdigit():
        on_offering['offerings__level_id'] = f['level']
    if f['department'].isdigit():
        on_offering['offerings__department_id'] = f['department']
    if on_offering:
        courses = courses.filter(**on_offering)
    if f['semester'] in ('first', 'second'):
        courses = courses.filter(semester=f['semester'])
    if f['status'] == 'stopped':
        courses = courses.filter(is_active=False)
    elif f['status'] == 'nobody':
        courses = courses.filter(offerings__isnull=True)
    courses = courses.distinct()
    qs = request.GET.copy()
    qs.pop('page', None)
    page = Paginator(courses, 25).get_page(request.GET.get('page'))
    for c in page:
        c.summary = _course_summary(c)
    return render(request, 'accounts/exam_officer/courses.html', {
        'page_obj': page, 'filters': f, 'q': q, 'filter_qs': qs.urlencode(), 'total': courses.count(),
        'programmes': _programme_choices(assigned), 'levels': _levels(assigned), 'departments': _departments(assigned),
    })


def _add_context(request, **extra):
    assigned = _assigned(request)
    ctx = {
        'programmes': _programme_choices(assigned), 'departments': _departments(assigned), 'levels': _levels(assigned),
        'semesters': SEMESTERS, 'programme': '', 'level_ids': [], 'dept_ids': [], 'errors': [],
        'rows': [{'code': '', 'title': '', 'credits': '', 'semester': 'first', 'error': ''} for _ in range(BLANK_ROWS)],
    }
    ctx.update(extra)
    return ctx


@_officer
def exam_officer_add_courses(request):
    if request.method != 'POST':
        return render(request, 'accounts/exam_officer/add_courses.html', _add_context(request))

    assigned = _assigned(request)
    programme = request.POST.get('programme', '')
    level_ids = _int_list(request.POST.getlist('levels'))
    dept_ids = _int_list(request.POST.getlist('departments'))
    codes, titles = request.POST.getlist('code'), request.POST.getlist('title')
    credits_list, semesters = request.POST.getlist('credits'), request.POST.getlist('semester')
    rows = []
    for i in range(max(len(codes), len(titles))):
        rows.append({'code': tidy(codes[i] if i < len(codes) else ''), 'title': tidy(titles[i] if i < len(titles) else ''),
                     'credits': tidy(credits_list[i] if i < len(credits_list) else ''),
                     'semester': (semesters[i] if i < len(semesters) else 'first'), 'error': ''})
    filled = [r for r in rows if r['code'] or r['title'] or r['credits']]

    errors = []
    if programme not in assigned:
        errors.append('Choose the programme first.' if not programme else 'You are not set up to add courses for that programme.')
    ok = programme in assigned
    levels, bad_levels = ([], []) if not ok else _pick(_levels(assigned), level_ids, programme, 'level')
    depts, bad_depts = ([], []) if not ok else _pick(_departments(assigned), dept_ids, programme, 'dept')
    if ok:
        if not levels:
            errors.append('Tick at least one level.')
        if not depts:
            errors.append('Tick at least one department.')
        if bad_levels or bad_depts:
            errors.append(f'A level or department you ticked does not belong to {PROGRAMMES[programme]}.')
    if not filled:
        errors.append('Type at least one course.')

    seen = set()
    for r in filled:
        problems = []
        if not r['code']:
            problems.append('Type the course code.')
        if not r['title']:
            problems.append('Type the title.')
        try:
            if not 0 < int(r['credits']) <= 12:
                problems.append('Credits must be a number from 1 to 12.')
        except ValueError:
            problems.append('Type the credits as a number, like 2.')
        if r['semester'] not in ('first', 'second'):
            problems.append('Choose the semester.')
        if r['code'] and key(r['code']) in seen:
            problems.append('This code is typed twice.')
        seen.add(key(r['code']))
        r['error'] = ' '.join(problems)

    def show(extra_errors=()):
        return render(request, 'accounts/exam_officer/add_courses.html', _add_context(
            request, programme=programme, level_ids=level_ids, dept_ids=dept_ids,
            errors=list(errors) + list(extra_errors),
            rows=(filled or rows) + [{'code': '', 'title': '', 'credits': '', 'semester': 'first', 'error': ''}] * 2))

    if errors or any(r['error'] for r in filled):
        return show(['Nothing was saved. Fix the lines marked in red and click Save again.'] if filled else [])

    made, found, offerings_new, renamed = 0, 0, 0, []
    with transaction.atomic():
        existing = existing_courses()
        for r in filled:
            try:
                course, state = find_or_create_course(r['code'], r['title'], int(r['credits']), r['semester'],
                                                      programme, existing, created_by=request.user)
            except Held as why:
                r['error'] = str(why)
                continue
            made += state == 'new'
            found += state == 'exists'
            if key(course.code) != key(r['code']):
                renamed.append(f"{r['code']} was saved as {course.code} (the code {r['code']} already belongs to another programme)")
            for d in depts:
                for lv in levels:
                    o, new = CourseOffering.objects.get_or_create(course=course, department=d, level=lv,
                                                                  defaults={'is_active': True})
                    if not new and not o.is_active:
                        o.is_active = True
                        o.save(update_fields=['is_active'])
                        new = True
                    offerings_new += new
        if any(r['error'] for r in filled):
            transaction.set_rollback(True)
    if any(r['error'] for r in filled):
        return show(['Nothing was saved. Fix the lines marked in red and click Save again.'])

    bits = []
    if made:
        bits.append(f"{made} new course{'s' if made != 1 else ''}")
    if found:
        bits.append(f"{found} course{'s' if found != 1 else ''} that already existed")
    messages.success(request, f"Saved: {' and '.join(bits)}. {offerings_new} new offering{'s' if offerings_new != 1 else ''} added.")
    for note in renamed:
        messages.info(request, note)
    return redirect('accounts:exam_officer_courses')


def _usage(course):
    return {'results': course.results.count(), 'registrations': course.registrations.count()}


@_officer
def exam_officer_course(request, pk):
    course = _course_or_404(request, pk)
    course = Course.objects.prefetch_related(
        Prefetch('offerings', queryset=CourseOffering.objects.select_related('department__faculty', 'level')
                 .order_by('level__order', 'department__name'))).get(pk=course.pk)
    assigned = _assigned(request)
    programmes = {o.department.faculty.programme_type for o in course.offerings.all()}
    programme = next(iter(programmes)) if len(programmes) == 1 else ''
    usage = _usage(course)
    return render(request, 'accounts/exam_officer/course_detail.html', {
        'course': course, 'usage': usage, 'locked': bool(usage['results'] or usage['registrations']),
        'programme': programme, 'programme_name': PROGRAMMES.get(programme, ''),
        'programmes': _programme_choices(assigned), 'semesters': SEMESTERS,
        'departments': _departments(assigned), 'levels': _levels(assigned),
    })


@_officer
@require_POST
def exam_officer_course_edit(request, pk):
    course = _course_or_404(request, pk)
    title = tidy(request.POST.get('title'))
    if not title:
        messages.error(request, 'The title cannot be empty.')
        return redirect('accounts:exam_officer_course', pk=pk)
    usage = _usage(course)
    changes = {'title': title, 'description': (request.POST.get('description') or '').strip()}
    if not (usage['results'] or usage['registrations']):
        code, semester = tidy(request.POST.get('code')), request.POST.get('semester')
        try:
            credits = int(request.POST.get('credits', ''))
        except ValueError:
            credits = 0
        if not code or not 0 < credits <= 12 or semester not in ('first', 'second'):
            messages.error(request, 'Check the code, the credits (1 to 12) and the semester.')
            return redirect('accounts:exam_officer_course', pk=pk)
        clash = [c for c in existing_courses().get(key(code), []) if c.pk != course.pk]
        if clash:
            messages.error(request, f"The code {code} is already used by '{clash[0].title}'. Pick a different code.")
            return redirect('accounts:exam_officer_course', pk=pk)
        changes.update(code=code, credits=credits, semester=semester)
    for field, value in changes.items():
        setattr(course, field, value)
    course.save()
    messages.success(request, f'Saved changes to {course.code}.')
    return redirect('accounts:exam_officer_course', pk=pk)


@_officer
@require_POST
def exam_officer_course_offer(request, pk):
    """Offer an existing course to more departments and levels."""
    course = _course_or_404(request, pk)
    assigned = _assigned(request)
    programme = request.POST.get('programme', '')
    existing_programmes = {o.department.faculty.programme_type for o in course.offerings.select_related('department__faculty')}
    if existing_programmes and programme not in existing_programmes:
        programme = next(iter(existing_programmes)) if len(existing_programmes) == 1 else programme
    if programme not in assigned:
        messages.error(request, 'Choose the programme first.' if not programme else 'You are not set up to work on that programme.')
        return redirect('accounts:exam_officer_course', pk=pk)
    levels, bad_levels = _pick(_levels(assigned), _int_list(request.POST.getlist('levels')), programme, 'level')
    depts, bad_depts = _pick(_departments(assigned), _int_list(request.POST.getlist('departments')), programme, 'dept')
    if not levels or not depts:
        messages.error(request, 'Tick at least one level and at least one department.')
    elif bad_levels or bad_depts:
        messages.error(request, f'A level or department you ticked does not belong to {PROGRAMMES[programme]}.')
    else:
        added = 0
        for d in depts:
            for lv in levels:
                o, new = CourseOffering.objects.get_or_create(course=course, department=d, level=lv, defaults={'is_active': True})
                if not new and not o.is_active:
                    o.is_active = True
                    o.save(update_fields=['is_active'])
                    new = True
                added += new
        messages.success(request, f"{added} new offering{'s' if added != 1 else ''} added." if added
                         else 'Nothing new to add. It was already offered there.')
    return redirect('accounts:exam_officer_course', pk=pk)


@_officer
@require_POST
def exam_officer_offering_toggle(request, pk, offering_id):
    _course_or_404(request, pk)
    offering = get_object_or_404(CourseOffering.objects.select_related('department__faculty', 'level'), pk=offering_id, course_id=pk)
    if offering.department.faculty.programme_type not in _assigned(request):
        raise Http404('Not your programme')
    offering.is_active = not offering.is_active
    offering.save(update_fields=['is_active'])
    where = f"{offering.department.name} at {offering.level.display_name}"
    messages.success(request, f"Started again: students in {where} can register it." if offering.is_active
                     else f"Stopped: students in {where} can no longer register it. Old results are not touched.")
    return redirect('accounts:exam_officer_course', pk=pk)


@_officer
@require_POST
def exam_officer_course_toggle(request, pk):
    course = _course_or_404(request, pk)
    course.is_active = not course.is_active
    course.save(update_fields=['is_active'])
    messages.success(request, f"{course.code} started again." if course.is_active
                     else f"{course.code} stopped. No student can register it. Old results are not touched.")
    return redirect('accounts:exam_officer_course', pk=pk)
