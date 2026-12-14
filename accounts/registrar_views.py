"""Registrar (head of admissions) pages: see all payments, students and staff, and create staff.

Everything here is read-only except creating staff. Staff salaries are bursar-only and never shown here.
"""
import logging
import secrets
from datetime import date

from django.contrib import messages
from django.contrib.auth.decorators import login_required, user_passes_test
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Count, Q, Sum
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from core.models import ScreeningPayment
from .app_manager_views import is_application_manager
from .models import (AcademicSession, Department, Level, PaymentTransaction, StaffProfile, StudentProfile, User,
                     PROGRAMME_TYPE_CHOICES)
from .result_utils import gpa_sheet_rows, results_sheet_rows

log = logging.getLogger(__name__)
LOGIN = '/manager/'
# No 0/O/1/l/I, so a password read off a screen can be typed without mistakes.
PASSWORD_ALPHABET = 'ABCDEFGHJKMNPQRSTUVWXYZabcdefghjkmnpqrstuvwxyz23456789'


def _registrar(view):
    return login_required(user_passes_test(is_application_manager, login_url=LOGIN)(view))


@_registrar
def registrar_payments(request):
    """Every payment: school fees, acceptance fees and other fees, or application (screening) fees."""
    kind = 'application' if request.GET.get('kind') == 'application' else 'fees'
    status = (request.GET.get('status') or '').strip()
    q = (request.GET.get('q') or '').strip()
    context = {'kind': kind, 'filter_status': status, 'search_query': q}

    # Totals of money actually received (successful payments only), shown on both tabs.
    paid = PaymentTransaction.objects.filter(status='success')
    context['total_school'] = paid.filter(payment_type='school_fees').aggregate(t=Sum('amount'))['t'] or 0
    context['total_other'] = paid.filter(payment_type='other').aggregate(t=Sum('amount'))['t'] or 0
    context['total_acceptance'] = paid.filter(payment_type='acceptance_fees').aggregate(t=Sum('amount'))['t'] or 0
    context['total_application'] = ScreeningPayment.objects.filter(status='success').aggregate(t=Sum('amount'))['t'] or 0

    if kind == 'application':
        payments = ScreeningPayment.objects.select_related('applicant__user', 'applicant__programs').order_by('-payment_date')
        if status:
            payments = payments.filter(status=status)
        if q:
            payments = payments.filter(Q(applicant__user__first_name__icontains=q) |
                                       Q(applicant__user__last_name__icontains=q) | Q(reference__icontains=q))
        context['statuses'] = ScreeningPayment._meta.get_field('status').choices
    else:
        payments = PaymentTransaction.objects.select_related('student__user', 'student__department').order_by('-payment_date')
        ptype = (request.GET.get('type') or '').strip()
        session = (request.GET.get('session') or '').strip()
        if ptype:
            payments = payments.filter(payment_type=ptype)
        if status:
            payments = payments.filter(status=status)
        if session:
            payments = payments.filter(session=session)
        if q:
            payments = payments.filter(Q(student__user__first_name__icontains=q) | Q(student__user__last_name__icontains=q) |
                                       Q(student__user__id_number__icontains=q) | Q(reference__icontains=q))
        context.update({
            'filter_type': ptype, 'filter_session': session,
            'payment_types': PaymentTransaction.PAYMENT_TYPES, 'statuses': PaymentTransaction.PAYMENT_STATUS,
            'sessions': PaymentTransaction.objects.values_list('session', flat=True).distinct().order_by('-session'),
        })
    context['filtered_total'] = payments.filter(status='success').aggregate(t=Sum('amount'))['t'] or 0
    page_obj = Paginator(payments, 30).get_page(request.GET.get('page'))
    context['page_obj'] = page_obj
    qs = request.GET.copy()
    qs.pop('page', None)
    context['filter_qs'] = qs.urlencode()
    return render(request, 'app_manager/payments.html', context)


def students_page(request, base_layout='app_manager/base.html', detail_url_name=None):
    """All students, read-only, with filters. Shared by the registrar and provost portals."""
    f = {k: (request.GET.get(k) or '').strip() for k in ('department', 'level', 'programme', 'session', 'q')}
    students = StudentProfile.objects.select_related('user', 'department', 'current_level', 'current_session')
    if f['department'].isdigit():
        students = students.filter(department_id=f['department'])
    if f['level'].isdigit():
        students = students.filter(current_level_id=f['level'])
    if f['programme'] in dict(PROGRAMME_TYPE_CHOICES):
        students = students.filter(programme_type=f['programme'])
    if f['session'].isdigit():
        students = students.filter(current_session_id=f['session'])
    if f['q']:
        students = students.filter(Q(user__first_name__icontains=f['q']) | Q(user__last_name__icontains=f['q']) |
                                   Q(user__id_number__icontains=f['q']) | Q(user__email__icontains=f['q']))
    students = students.order_by('department__name', 'current_level__order', 'user__last_name', 'user__first_name')
    qs = request.GET.copy()
    qs.pop('page', None)
    return render(request, 'app_manager/students.html', {
        'base_layout': base_layout, 'detail_url_name': detail_url_name,
        'page_obj': Paginator(students, 50).get_page(request.GET.get('page')),
        'filters': f, 'filter_qs': qs.urlencode(),
        'departments': Department.objects.exclude(short_name__iexact='SCREENING').exclude(faculty__short_name='ADMIN')
                                         .order_by('name'),
        'levels': Level.objects.exclude(name__startswith='APP_').order_by('order'),
        'sessions': AcademicSession.objects.order_by('-start_year'),
        'programmes': PROGRAMME_TYPE_CHOICES,
        'total': students.count(),
    })


def results_page(request, base_layout='app_manager/base.html'):
    """The results sheet for any department and level: passed courses, failed courses and the remark.
    View only, and grades only: test/exam scores are not shown here."""
    departments = Department.objects.exclude(short_name__iexact='SCREENING').exclude(faculty__short_name='ADMIN') \
        .select_related('faculty').order_by('faculty__name', 'name')
    levels = Level.objects.exclude(name__startswith='APP_').order_by('order')
    sessions = AcademicSession.objects.order_by('-start_year', '-id')
    dept_id, level_id, session_id = (request.GET.get(k, '') for k in ('department', 'level', 'session'))
    semester = request.GET.get('semester') if request.GET.get('semester') in ('first', 'second') else 'both'

    session = sessions.filter(id=session_id).first() if session_id.isdigit() else None
    session = session or sessions.filter(is_active=True).first()
    department = departments.filter(id=dept_id).first() if dept_id.isdigit() else None
    level = levels.filter(id=level_id).first() if level_id.isdigit() else None
    rows = []
    if department and level and session and level.programme_type == department.faculty.programme_type:
        rows = results_sheet_rows(department, level, session, semester)
    elif department and level and level.programme_type != department.faculty.programme_type:
        messages.error(request, f"{level.display_name} is not a {department.faculty.get_programme_type_display()} level.")
    return render(request, 'app_manager/results.html', {
        'base_layout': base_layout,
        'departments': departments, 'levels': levels, 'sessions': sessions, 'selected_session': session,
        'selected_department': department, 'selected_level': level, 'filter_semester': semester,
        'filter_department': dept_id, 'filter_level': level_id, 'rows': rows})


def gpa_page(request, base_layout='app_manager/base.html'):
    """Semester GPA, CGPA, class and remark for any session, department and level. View only."""
    departments = Department.objects.exclude(short_name__iexact='SCREENING').exclude(faculty__short_name='ADMIN') \
        .select_related('faculty').order_by('faculty__name', 'name')
    levels = Level.objects.exclude(name__startswith='APP_').order_by('order')
    sessions = AcademicSession.objects.order_by('-start_year', '-id')
    dept_id, level_id, session_id = (request.GET.get(k, '') for k in ('department', 'level', 'session'))
    session = sessions.filter(id=session_id).first() if session_id.isdigit() else None
    session = session or sessions.filter(is_active=True).first()
    department = departments.filter(id=dept_id).first() if dept_id.isdigit() else None
    level = levels.filter(id=level_id).first() if level_id.isdigit() else None
    rows = gpa_sheet_rows(session, level.id if level else '', department.id if department else '') if session else {}
    return render(request, 'app_manager/gpa.html', {
        'base_layout': base_layout,
        'departments': departments, 'levels': levels, 'sessions': sessions, 'selected_session': session,
        'selected_department': department, 'selected_level': level,
        'filter_department': dept_id if department else '', 'filter_level': level_id if level else '',
        'rows': list(rows.values())})


@_registrar
def registrar_students(request):
    return students_page(request)


@_registrar
def registrar_results(request):
    return results_page(request)


@_registrar
def registrar_gpa(request):
    return gpa_page(request)


@_registrar
def registrar_staff(request):
    """All staff, and the head of each department."""
    q = (request.GET.get('q') or '').strip()
    staff = StaffProfile.objects.filter(user__is_active=True).select_related('user', 'department', 'faculty')
    if q:
        staff = staff.filter(Q(user__first_name__icontains=q) | Q(user__last_name__icontains=q) |
                             Q(staff_id__icontains=q) | Q(user__email__icontains=q))
    staff = staff.order_by('department__name', '-is_head_of_department', 'user__last_name', 'user__first_name')
    heads = {s.department_id: s for s in StaffProfile.objects.filter(is_head_of_department=True, user__is_active=True)
             .select_related('user')}
    departments = [{'department': d, 'head': heads.get(d.id)} for d in
                   Department.objects.exclude(short_name__iexact='SCREENING').exclude(faculty__short_name='ADMIN')
                   .select_related('faculty').order_by('faculty__name', 'name')]
    return render(request, 'app_manager/staff.html', {
        'staff': staff, 'search_query': q, 'departments': departments,
        'with_head': sum(1 for d in departments if d['head']),
    })


@_registrar
@require_POST
def registrar_set_head(request):
    """Appoint someone head of their department, or remove them. A department has one head at a time,
    so appointing a new head replaces the old one."""
    staff = StaffProfile.objects.filter(
        id=request.POST.get('staff_id') if (request.POST.get('staff_id') or '').isdigit() else 0,
        user__is_active=True).select_related('user', 'department').first()
    action = request.POST.get('action')
    if not staff or action not in ('appoint', 'remove'):
        messages.error(request, "Staff member not found.")
        return redirect('accounts:registrar_staff')
    name = staff.user.get_full_name() or staff.staff_id
    with transaction.atomic():
        if action == 'remove':
            if staff.is_head_of_department:
                staff.is_head_of_department = False
                staff.save(update_fields=['is_head_of_department'])
                messages.success(request, f"{name} is no longer head of {staff.department.name}.")
            else:
                messages.info(request, f"{name} was not a head of department.")
        else:
            others = list(StaffProfile.objects.filter(department=staff.department, is_head_of_department=True)
                          .exclude(pk=staff.pk).select_related('user'))
            for other in others:
                other.is_head_of_department = False
                other.save(update_fields=['is_head_of_department'])
            if not staff.is_head_of_department:
                staff.is_head_of_department = True
                staff.save(update_fields=['is_head_of_department'])
            replaced = f" {', '.join(o.user.get_full_name() or o.staff_id for o in others)} is no longer head." if others else ''
            messages.success(request, f"{name} is now head of {staff.department.name}.{replaced}")
    log.info("Registrar %s: %s %s (%s)", request.user.pk, action, staff.staff_id, staff.department.name)
    return redirect('accounts:registrar_staff')


def _next_staff_id():
    """LCE/STF/0001, 0002 ... the next unused number."""
    highest = 0
    for existing in StaffProfile.objects.filter(staff_id__istartswith='LCE/STF/').values_list('staff_id', flat=True):
        tail = existing.rsplit('/', 1)[-1]
        if tail.isdigit():
            highest = max(highest, int(tail))
    return f"LCE/STF/{highest + 1:04d}"


@_registrar
@never_cache
def registrar_create_staff(request):
    """Create a staff account. The temporary password is shown once on the page that follows and is never stored."""
    departments = Department.objects.exclude(short_name__iexact='SCREENING').exclude(faculty__short_name='ADMIN') \
        .select_related('faculty').order_by('faculty__name', 'name')
    form = {k: (request.POST.get(k) or '').strip() for k in
            ('first_name', 'last_name', 'email', 'phone_number', 'staff_type', 'department', 'qualification',
             'date_employed')}
    form['is_head'] = request.POST.get('is_head_of_department') == 'on'

    if request.method == 'POST':
        errors = []
        for field, label in (('first_name', 'First name'), ('last_name', 'Last name'), ('email', 'Email'),
                             ('staff_type', 'Staff type'), ('department', 'Department')):
            if not form[field]:
                errors.append(f"{label} is required.")
        department = departments.filter(id=form['department']).first() if form['department'].isdigit() else None
        if form['department'] and not department:
            errors.append("Choose a valid department.")
        if form['staff_type'] and form['staff_type'] not in dict(StaffProfile.STAFF_TYPE_CHOICES):
            errors.append("Choose a valid staff type.")
        if form['email'] and User.objects.filter(email__iexact=form['email']).exists():
            errors.append(f"An account with the email {form['email']} already exists.")
        employed = None
        if form['date_employed']:
            try:
                employed = date.fromisoformat(form['date_employed'])
            except ValueError:
                errors.append("Enter the date employed as a valid date.")
        if form['is_head'] and department and StaffProfile.objects.filter(
                department=department, is_head_of_department=True, user__is_active=True).exists():
            head = StaffProfile.objects.filter(department=department, is_head_of_department=True).first()
            errors.append(f"{department.name} already has a head of department ({head.user.get_full_name() or head.staff_id}).")
        if not errors:
            password = ''.join(secrets.choice(PASSWORD_ALPHABET) for _ in range(10))
            for attempt in range(5):
                try:
                    with transaction.atomic():
                        staff_id = _next_staff_id()
                        user = User(username=staff_id.replace('/', '_').lower(), first_name=form['first_name'],
                                    last_name=form['last_name'], email=form['email'],
                                    phone_number=form['phone_number'][:15], user_type='staff', is_verified=True)
                        user.set_password(password)
                        user.save()
                        StaffProfile.objects.update_or_create(user=user, defaults=dict(
                            staff_id=staff_id, staff_type=form['staff_type'], faculty=department.faculty,
                            department=department, qualification=form['qualification'][:100],
                            date_employed=employed, is_head_of_department=form['is_head']))
                    break
                except IntegrityError:
                    if attempt == 4:
                        log.exception("Creating staff failed")
                        messages.error(request, "Could not create the staff account. Nothing was saved; try again.")
                        errors = ['failed']
                        break
            if not errors:
                return render(request, 'app_manager/staff_created.html', {
                    'staff_user': user, 'staff_id': staff_id, 'password': password, 'department': department,
                    'is_head': form['is_head']})
        for error in errors:
            if error != 'failed':
                messages.error(request, error)

    return render(request, 'app_manager/create_staff.html', {
        'form': form, 'departments': departments, 'staff_types': StaffProfile.STAFF_TYPE_CHOICES})
