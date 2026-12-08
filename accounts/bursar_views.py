from decimal import Decimal, InvalidOperation
from itertools import product

from django.db import transaction
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth import login, authenticate
from django.contrib.auth.decorators import login_required, user_passes_test
from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Sum, Q
from django_ratelimit.decorators import ratelimit
from django.views.decorators.csrf import csrf_exempt

from .models import (
    User, BursarProfile, PaymentTransaction, FeeStructure, OtherFee,
    AcademicSession, Department, Faculty, Level, PROGRAMME_TYPE_CHOICES,
)
from .utils import resolve_login_username
from core.models import ScreeningPayment


def _ensure_profile(user):
    """A bursar made in the admin has no profile yet; create one so the pages work."""
    if BursarProfile.objects.filter(user=user).exists():
        return
    staff_id = (user.username or str(user.pk))[:20]
    if BursarProfile.objects.filter(staff_id=staff_id).exists():
        staff_id = f"BUR{user.pk}"[:20]
    BursarProfile.objects.get_or_create(user=user, defaults={'staff_id': staff_id})


def is_bursar(user):
    if not (user.is_authenticated and user.user_type == 'bursar'):
        return False
    _ensure_profile(user)
    return True


def _parse_amount(raw):
    """A positive Naira amount with at most two decimals that fits the database, or None."""
    try:
        value = Decimal((raw or '').strip().replace(',', ''))
    except InvalidOperation:
        return None
    if not value.is_finite() or value <= 0 or value >= Decimal('100000000'):
        return None
    return value.quantize(Decimal('0.01'))


def _by_id(queryset, raw):
    raw = (raw or '').strip()
    return queryset.filter(id=raw).first() if raw.isdigit() else None


@ratelimit(key='ip', rate='5/m', method='POST', block=False)
@csrf_exempt
def bursar_login(request):
    """Login page for bursars"""
    if request.method == 'POST':
        if getattr(request, 'limited', False):
            messages.error(request, "Too many login attempts. Please wait a minute and try again.")
            return render(request, 'accounts/bursar/login.html', status=429)

        username = request.POST.get('username')
        password = request.POST.get('password')

        user = authenticate(request, username=resolve_login_username(username), password=password)
        if user is not None:
            if user.is_verified:
                if user.user_type == 'bursar':
                    login(request, user)
                    messages.success(request, f"Welcome, {user.get_full_name()}!")
                    return redirect('accounts:bursar_dashboard')
                else:
                    messages.error(request, "Only Bursars are allowed to log in here.")
            else:
                messages.warning(request, 'Your account is not verified. Contact the admin.')
        else:
            messages.error(request, 'Invalid username or password.')
    return render(request, 'accounts/bursar/login.html')


def _paid_amount(queryset):
    return queryset.filter(status='success').aggregate(total=Sum('amount'))['total'] or 0


@login_required
@user_passes_test(is_bursar)
def bursar_dashboard(request):
    """Dashboard for bursars: financial overview"""
    current_session = AcademicSession.objects.filter(is_active=True).first()

    school_fees_total = _paid_amount(PaymentTransaction.objects.filter(payment_type='school_fees'))
    acceptance_fees_total = _paid_amount(PaymentTransaction.objects.filter(payment_type='acceptance_fees'))
    other_fees_total = _paid_amount(PaymentTransaction.objects.filter(payment_type='other'))
    application_fees_total = _paid_amount(ScreeningPayment.objects.all())

    total_collected = school_fees_total + acceptance_fees_total + other_fees_total + application_fees_total

    pending_payments = PaymentTransaction.objects.filter(status='pending').count()
    pending_application_fees = ScreeningPayment.objects.filter(status='pending').count()

    recent_payments = PaymentTransaction.objects.filter(
        status='success'
    ).select_related('student__user').order_by('-payment_date')[:10]

    recent_application_fees = ScreeningPayment.objects.filter(
        status='success'
    ).select_related('applicant__user').order_by('-payment_date')[:10]

    context = {
        'bursar': request.user.bursarprofile,
        'current_session': current_session,
        'school_fees_total': school_fees_total,
        'acceptance_fees_total': acceptance_fees_total,
        'other_fees_total': other_fees_total,
        'application_fees_total': application_fees_total,
        'total_collected': total_collected,
        'pending_payments': pending_payments,
        'pending_application_fees': pending_application_fees,
        'recent_payments': recent_payments,
        'recent_application_fees': recent_application_fees,
    }
    return render(request, 'accounts/bursar/dashboard.html', context)


@login_required
@user_passes_test(is_bursar)
def bursar_payments(request):
    """List/filter all student payments (school fees, acceptance fees, other)"""
    payments = PaymentTransaction.objects.select_related('student__user', 'student__department').order_by('-payment_date')

    filter_type = request.GET.get('type', '')
    filter_status = request.GET.get('status', '')
    filter_session = request.GET.get('session', '')
    search_query = request.GET.get('q', '').strip()

    if filter_type:
        payments = payments.filter(payment_type=filter_type)
    if filter_status:
        payments = payments.filter(status=filter_status)
    if filter_session:
        payments = payments.filter(session=filter_session)
    if search_query:
        payments = payments.filter(
            Q(student__user__first_name__icontains=search_query) |
            Q(student__user__last_name__icontains=search_query) |
            Q(student__user__id_number__icontains=search_query) |
            Q(reference__icontains=search_query)
        )

    total_amount = payments.filter(status='success').aggregate(total=Sum('amount'))['total'] or 0

    paginator = Paginator(payments, 25)
    page_obj = paginator.get_page(request.GET.get('page'))

    available_sessions = PaymentTransaction.objects.values_list('session', flat=True).distinct().order_by('-session')

    context = {
        'payments': page_obj,
        'page_obj': page_obj,
        'paginator': paginator,
        'total_amount': total_amount,
        'available_sessions': available_sessions,
        'filter_type': filter_type,
        'filter_status': filter_status,
        'filter_session': filter_session,
        'search_query': search_query,
        'payment_types': PaymentTransaction.PAYMENT_TYPES,
        'payment_statuses': PaymentTransaction.PAYMENT_STATUS,
    }
    return render(request, 'accounts/bursar/payments.html', context)


@login_required
@user_passes_test(is_bursar)
def bursar_application_fees(request):
    """List/filter applicant screening/application fee payments"""
    payments = ScreeningPayment.objects.select_related('applicant__user').order_by('-payment_date')

    filter_status = request.GET.get('status', '')
    search_query = request.GET.get('q', '').strip()

    if filter_status:
        payments = payments.filter(status=filter_status)
    if search_query:
        payments = payments.filter(
            Q(applicant__user__first_name__icontains=search_query) |
            Q(applicant__user__last_name__icontains=search_query) |
            Q(reference__icontains=search_query)
        )

    total_amount = payments.filter(status='success').aggregate(total=Sum('amount'))['total'] or 0

    paginator = Paginator(payments, 25)
    page_obj = paginator.get_page(request.GET.get('page'))

    context = {
        'payments': page_obj,
        'page_obj': page_obj,
        'paginator': paginator,
        'total_amount': total_amount,
        'filter_status': filter_status,
        'search_query': search_query,
    }
    return render(request, 'accounts/bursar/application_fees.html', context)


@login_required
@user_passes_test(is_bursar)
def bursar_fee_structure(request):
    """View and set fee amounts per session/department/level"""
    if request.method == 'POST' and request.POST.get('action') == 'faculty':
        return _set_faculty_fees(request)

    if request.method == 'POST':
        session_id = request.POST.get('academic_session')
        department_id = request.POST.get('department')
        level_id = request.POST.get('level')
        amount = request.POST.get('amount', '').strip()

        try:
            amount_val = float(amount)
            if amount_val <= 0:
                raise ValueError
        except (ValueError, TypeError):
            messages.error(request, "Enter a valid fee amount.")
            return redirect('accounts:bursar_fee_structure')

        session = get_object_or_404(AcademicSession, id=session_id)
        department = get_object_or_404(Department, id=department_id)
        level = get_object_or_404(Level, id=level_id)

        fee, created = FeeStructure.objects.update_or_create(
            academic_session=session, department=department, level=level,
            defaults={'amount': amount_val}
        )
        if created:
            messages.success(request, f"Fee set for {department.name} - {level.display_name} ({session.name}).")
        else:
            messages.success(request, f"Fee updated for {department.name} - {level.display_name} ({session.name}).")
        return redirect('accounts:bursar_fee_structure')

    fee_structures = FeeStructure.objects.select_related(
        'academic_session', 'department', 'level'
    ).order_by('-academic_session__start_year', 'department__name', 'level__order')

    filter_session = request.GET.get('session', '')
    if filter_session:
        fee_structures = fee_structures.filter(academic_session_id=filter_session)

    context = {
        'fee_structures': fee_structures,
        'available_sessions': AcademicSession.objects.all().order_by('-start_year'),
        'available_departments': Department.objects.select_related('faculty').order_by('faculty__name', 'name'),
        'available_levels': Level.objects.order_by('programme_type', 'order'),
        'available_faculties': Faculty.objects.exclude(short_name='ADMIN').order_by('programme_type', 'name'),
        'school_levels': Level.objects.exclude(name__startswith='APP_').order_by('order'),
        'filter_session': filter_session,
    }
    return render(request, 'accounts/bursar/fee_structure.html', context)


def _set_faculty_fees(request):
    """Set one fee for every department in a faculty, for the chosen levels."""
    session = _by_id(AcademicSession.objects.all(), request.POST.get('academic_session'))
    faculty = _by_id(Faculty.objects.all(), request.POST.get('faculty'))
    amount = _parse_amount(request.POST.get('amount'))
    level_ids = [i for i in request.POST.getlist('levels') if i.isdigit()]
    levels = list(Level.objects.filter(id__in=level_ids).exclude(name__startswith='APP_').order_by('order'))

    error = None
    if not session or not faculty:
        error = "Choose a session and a faculty."
    elif amount is None:
        error = "Enter a valid fee amount."
    elif not levels:
        error = "Tick at least one level."
    elif any(lvl.programme_type != faculty.programme_type for lvl in levels):
        error = f"{faculty.name} is a {faculty.get_programme_type_display()} faculty. Tick only its own levels."
    else:
        departments = list(faculty.departments.order_by('name'))
        if not departments:
            error = f"{faculty.name} has no departments yet."
    if error:
        messages.error(request, error)
        return redirect('accounts:bursar_fee_structure')

    with transaction.atomic():
        for department, level in product(departments, levels):
            FeeStructure.objects.update_or_create(
                academic_session=session, department=department, level=level, defaults={'amount': amount},
            )
    messages.success(
        request,
        f"Set \u20a6{amount:,.2f} for {len(departments)} department(s) x {len(levels)} level(s) "
        f"in {faculty.name} ({session.name}).",
    )
    return redirect('accounts:bursar_fee_structure')


@login_required
@user_passes_test(is_bursar)
def bursar_other_fees(request):
    """Fees besides school fees (Teaching Practice, Handbook, SIWES ...), set per session and group."""
    sessions = AcademicSession.objects.order_by('-start_year', '-id')
    departments = Department.objects.select_related('faculty').order_by('faculty__name', 'name')
    levels = Level.objects.exclude(name__startswith='APP_').order_by('order')

    if request.method == 'POST':
        name = (request.POST.get('name') or '').strip()
        amount = _parse_amount(request.POST.get('amount'))
        session = _by_id(sessions, request.POST.get('academic_session'))
        programme_type = (request.POST.get('programme_type') or '').strip()
        department = _by_id(departments, request.POST.get('department'))
        level = _by_id(levels, request.POST.get('level'))
        compulsory = request.POST.get('is_compulsory') == 'on'

        error = None
        if not name or len(name) > 120:
            error = "Enter the fee name (up to 120 letters)."
        elif amount is None:
            error = "Enter a valid fee amount."
        elif not session:
            error = "Choose a session."
        elif programme_type and programme_type not in dict(PROGRAMME_TYPE_CHOICES):
            error = "Choose a valid programme."
        elif (request.POST.get('department') or '').strip() and not department:
            error = "Choose a valid department."
        elif (request.POST.get('level') or '').strip() and not level:
            error = "Choose a valid level."
        elif department and programme_type and department.faculty.programme_type != programme_type:
            error = f"{department.name} is not a {dict(PROGRAMME_TYPE_CHOICES)[programme_type]} department."
        elif level and programme_type and level.programme_type != programme_type:
            error = f"{level.display_name} is not a {dict(PROGRAMME_TYPE_CHOICES)[programme_type]} level."
        elif level and department and level.programme_type != department.faculty.programme_type:
            error = f"{level.display_name} does not belong to {department.name}."
        if error:
            messages.error(request, error)
            return redirect('accounts:bursar_other_fees')

        existing = OtherFee.objects.filter(
            academic_session=session, name__iexact=name, programme_type=programme_type,
            department=department, level=level,
        ).first()
        if existing:
            existing.name, existing.amount, existing.is_compulsory = name, amount, compulsory
            existing.save(update_fields=['name', 'amount', 'is_compulsory'])
            messages.success(request, f"Updated {name} ({session.name}).")
        else:
            OtherFee.objects.create(
                name=name, amount=amount, academic_session=session, programme_type=programme_type,
                department=department, level=level, is_compulsory=compulsory,
            )
            messages.success(request, f"Added {name} ({session.name}).")
        return redirect('accounts:bursar_other_fees')

    filter_session = (request.GET.get('session') or '').strip()
    if not filter_session:
        active = sessions.filter(is_active=True).first()
        filter_session = str(active.id) if active else ''
    fees = OtherFee.objects.select_related('academic_session', 'department', 'level')
    if filter_session.isdigit():
        fees = fees.filter(academic_session_id=filter_session)

    return render(request, 'accounts/bursar/other_fees.html', {
        'fees': fees,
        'available_sessions': sessions,
        'available_departments': departments,
        'available_levels': levels,
        'programme_choices': PROGRAMME_TYPE_CHOICES,
        'filter_session': filter_session,
    })


@login_required
@user_passes_test(is_bursar)
def bursar_delete_other_fee(request, fee_id):
    fee = get_object_or_404(OtherFee, id=fee_id)
    if request.method == 'POST':
        label = f"{fee.name} ({fee.academic_session.name})"
        fee.delete()
        messages.success(request, f"Removed {label}.")
    return redirect('accounts:bursar_other_fees')


@login_required
@user_passes_test(is_bursar)
def bursar_delete_fee_structure(request, fee_id):
    """Remove a fee structure entry"""
    fee = get_object_or_404(FeeStructure, id=fee_id)
    if request.method == 'POST':
        label = f"{fee.department.name} - {fee.level.display_name} ({fee.academic_session.name})"
        fee.delete()
        messages.success(request, f"Removed fee for {label}.")
    return redirect('accounts:bursar_fee_structure')
