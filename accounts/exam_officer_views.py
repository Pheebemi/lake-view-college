from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.contrib.auth import login, authenticate
from django.contrib.auth.decorators import login_required, user_passes_test
from django.contrib import messages
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from django.utils import timezone
from django.db.models import Q
from django.core.paginator import Paginator
from django_ratelimit.decorators import ratelimit
from .models import (
    User, ExamOfficerProfile, Result, SemesterGPA,
    Course, CourseOffering, CourseRegistration, StudentProfile,
    AcademicSession, Level, Department, Faculty,
    StaffProfile, CourseStaffAssignment, ResultAccessCode, generate_result_code, student_remark,
)
from .utils import resolve_login_username
from .feature_flags import require_staff_result_upload
from .result_utils import handle_result_upload, get_eligible_students, carryover_student_ids


def is_exam_officer(user):
    return user.is_authenticated and user.user_type == 'exam_officer'


@ratelimit(key='ip', rate='5/m', method='POST', block=False)
@csrf_exempt
def exam_officer_login(request):
    """Login page for exam officers"""
    if request.method == 'POST':
        if getattr(request, 'limited', False):
            messages.error(request, "Too many login attempts. Please wait a minute and try again.")
            return render(request, 'accounts/exam_officer/login.html', status=429)

        username = request.POST.get('username')
        password = request.POST.get('password')

        user = authenticate(request, username=resolve_login_username(username), password=password)
        if user is not None:
            if user.is_verified:
                if user.user_type == 'exam_officer':
                    login(request, user)
                    messages.success(request, f"Welcome, {user.get_full_name()}!")
                    return redirect('accounts:exam_officer_dashboard')
                else:
                    messages.error(request, "Only Exam Officers are allowed to log in here.")
            else:
                messages.warning(request, 'Your account is not verified. Contact the admin.')
        else:
            messages.error(request, 'Invalid username or password.')
    return render(request, 'accounts/exam_officer/login.html')


@login_required
@user_passes_test(is_exam_officer)
def exam_officer_dashboard(request):
    """Dashboard for exam officers"""
    officer = request.user.examofficerprofile

    # Get assigned programme types
    assigned_types = officer.assigned_programme_types

    # Get current academic session
    current_session = AcademicSession.objects.filter(is_active=True).first()
    session_name = f"{current_session.start_year}/{current_session.end_year}" if current_session else "N/A"

    # Stats for assigned programme types
    total_courses = Course.objects.filter(
        offerings__department__faculty__programme_type__in=assigned_types,
        academic_session=current_session
    ).distinct().count() if current_session and assigned_types else 0

    total_results_uploaded = Result.objects.filter(
        uploaded_by=request.user,
        academic_session=current_session
    ).count() if current_session else 0

    # Get courses that need results (have registered students but no results yet)
    pending_courses = 0
    if current_session and assigned_types:
        courses_with_registrations = Course.objects.filter(
            offerings__department__faculty__programme_type__in=assigned_types,
            academic_session=current_session,
            is_active=True,
            registrations__status='registered'
        ).distinct()
        for course in courses_with_registrations:
            registered_count = CourseRegistration.objects.filter(
                course=course, status='registered'
            ).count()
            results_count = Result.objects.filter(
                course=course, academic_session=current_session
            ).count()
            if results_count < registered_count:
                pending_courses += 1

    # Recent uploads
    recent_results = Result.objects.filter(
        uploaded_by=request.user
    ).select_related('student__user', 'course').order_by('-uploaded_at')[:10]

    context = {
        'officer': officer,
        'session_name': session_name,
        'current_session': current_session,
        'assigned_types': assigned_types,
        'total_courses': total_courses,
        'total_results_uploaded': total_results_uploaded,
        'pending_courses': pending_courses,
        'recent_results': recent_results,
    }
    return render(request, 'accounts/exam_officer/dashboard.html', context)


@login_required
@user_passes_test(is_exam_officer)
def select_course(request):
    """Step 1: Select a course to upload results for"""
    officer = request.user.examofficerprofile
    assigned_types = officer.assigned_programme_types

    current_session = AcademicSession.objects.filter(is_active=True).first()

    # Get filter params
    filter_session = request.GET.get('session', '')
    filter_semester = request.GET.get('semester', '')
    filter_programme = request.GET.get('programme', '')
    filter_level = request.GET.get('level', '')
    search_query = request.GET.get('q', '').strip()

    # Use selected session or current
    if filter_session:
        selected_session = get_object_or_404(AcademicSession, id=filter_session)
    else:
        selected_session = current_session

    course_data = []
    
    active_session = AcademicSession.objects.filter(is_active=True).first()
    is_historical = selected_session != active_session
    
    # Check if user has actively searched using specific filters (not just session)
    has_specific_filter = bool(filter_semester or filter_programme or filter_level or search_query)
    
    if has_specific_filter:
        # Get courses for assigned programme types - always alphabetical by code
        courses = Course.objects.filter(
            offerings__department__faculty__programme_type__in=assigned_types,
            is_active=True
        ).distinct().order_by('code')

        if filter_semester:
            courses = courses.filter(semester=filter_semester)

        if filter_programme and filter_programme in assigned_types:
            courses = courses.filter(
                offerings__department__faculty__programme_type=filter_programme
            ).distinct()

        if filter_level:
            try:
                level_id = int(filter_level)
                courses = courses.filter(
                    offerings__level__id=level_id
                ).distinct()
            except ValueError:
                pass

        # Re-apply ordering after distinct() to guarantee alphabetical order
        courses = courses.order_by('code')

        # Apply search query
        if search_query:
            from django.db.models import Q as SearchQ
            courses = courses.filter(
                SearchQ(code__icontains=search_query) | SearchQ(title__icontains=search_query)
            )

        # Build course data with registration counts and result status
        from django.db.models import Q
        for course in courses:
            # Get offerings to find eligible students
            course_offerings = CourseOffering.objects.filter(course=course)
            
            if not is_historical:
                # Active session: calculate potential eligible from current level AND session
                student_q = Q()
                for offering in course_offerings:
                    student_q |= Q(department=offering.department, current_level=offering.level, current_session=selected_session)
                
                cohort_ids = set(StudentProfile.objects.filter(student_q).values_list('id', flat=True)) if course_offerings.exists() else set()
            else:
                cohort_ids = set(get_eligible_students(course, selected_session, True, include_carryovers=False).values_list('id', flat=True))
            # Carry-overs count once they have a score, so the course is not "complete" while juniors are missing.
            cohort_ids |= set(Result.objects.filter(
                course=course, academic_session=selected_session,
                student_id__in=carryover_student_ids(course, selected_session),
            ).values_list('student_id', flat=True))
            cohort_size = len(cohort_ids)
            
            registered = CourseRegistration.objects.filter(
                course=course, status='registered', academic_session=selected_session
            ).count()
            
            results_done = Result.objects.filter(
                course=course, academic_session=selected_session
            ).count()
            
            # Use max to get the realistic denominator
            total_eligible = max(registered, results_done, cohort_size)
            
            course_data.append({
                'course': course,
                'registered': registered,
                'total_eligible': total_eligible,
                'results_done': results_done,
                'is_complete': results_done >= total_eligible and total_eligible > 0,
            })

    # Pagination
    from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
    page = request.GET.get('page', 1)
    paginator = Paginator(course_data, 25)  # 25 courses per page
    try:
        page_obj = paginator.page(page)
    except PageNotAnInteger:
        page_obj = paginator.page(1)
    except EmptyPage:
        page_obj = paginator.page(paginator.num_pages)

    # Get available filters
    available_sessions = AcademicSession.objects.all().order_by('-start_year')
    available_levels = Level.objects.filter(
        programme_type__in=assigned_types
    ).order_by('order')

    context = {
        'course_data': page_obj,
        'page_obj': page_obj,
        'paginator': paginator,
        'available_sessions': available_sessions,
        'available_levels': available_levels,
        'assigned_types': assigned_types,
        'current_session': current_session,
        'selected_session': selected_session,
        'filter_session': filter_session,
        'filter_semester': filter_semester,
        'filter_programme': filter_programme,
        'filter_level': filter_level,
        'search_query': search_query,
    }
    return render(request, 'accounts/exam_officer/select_course.html', context)


@login_required
@user_passes_test(is_exam_officer)
def upload_results(request, course_id):
    """Step 2: View all department students and enter/edit scores"""
    officer = request.user.examofficerprofile
    assigned_types = officer.assigned_programme_types

    course = get_object_or_404(Course, id=course_id)

    # Verify this course belongs to officer's assigned programme types
    valid_offerings = CourseOffering.objects.filter(
        course=course,
        department__faculty__programme_type__in=assigned_types
    )
    if not valid_offerings.exists():
        messages.error(request, "You are not authorized to upload results for this course.")
        return redirect('accounts:exam_officer_select_course')

    result = handle_result_upload(
        request, course,
        redirect_url_name='accounts:exam_officer_upload_results',
        redirect_args=[course.id],
    )
    if not isinstance(result, dict):
        return result  # POST -> redirect

    context = {
        'course': course,
        'back_url': reverse('accounts:exam_officer_select_course'),
        **result,
    }
    return render(request, 'accounts/courses/result_upload.html', context)


@login_required
@user_passes_test(is_exam_officer)
def view_student_gpas(request):
    """View student GPA/CGPA records"""
    officer = request.user.examofficerprofile
    assigned_types = officer.assigned_programme_types

    # Get filter params
    filter_session = request.GET.get('session', '')
    filter_level = request.GET.get('level', '')
    filter_department = request.GET.get('department', '')

    current_session = AcademicSession.objects.filter(is_active=True).first()

    # Use selected session or current
    if filter_session:
        selected_session = get_object_or_404(AcademicSession, id=filter_session)
    else:
        selected_session = current_session

    # Get all SemesterGPA records for the selected session
    gpa_records = SemesterGPA.objects.filter(
        academic_session=selected_session,
        student__programme_type__in=assigned_types
    ).select_related(
        'student__user', 'student__department', 'student__current_level',
        'level', 'academic_session'
    ).order_by('student__department__name', 'student__user__last_name')

    if filter_level:
        gpa_records = gpa_records.filter(level_id=filter_level)

    if filter_department:
        gpa_records = gpa_records.filter(student__department_id=filter_department)

    # Group by student for display
    from collections import OrderedDict
    student_gpas = OrderedDict()
    for record in gpa_records:
        student_id = record.student_id
        if student_id not in student_gpas:
            student_gpas[student_id] = {
                'student': record.student,
                'first_semester': None,
                'second_semester': None,
                'cgpa': 0.00,
            }
        if record.semester == 'first':
            student_gpas[student_id]['first_semester'] = record
        elif record.semester == 'second':
            student_gpas[student_id]['second_semester'] = record
        
        # Use the latest record to get the most up-to-date CGPA and classification
        if not student_gpas[student_id].get('latest_record') or record.semester == 'second':
            student_gpas[student_id]['latest_record'] = record
            student_gpas[student_id]['cgpa'] = record.cgpa

    # Remark (printed): Pass / Carry over / Fail, from the CGPA class and any failed course that session
    failed_by_student = {}
    if student_gpas:
        for sid, lid in Result.objects.filter(
            academic_session=selected_session, student_id__in=list(student_gpas), grade='F',
        ).values_list('student_id', 'level_id'):
            failed_by_student.setdefault(sid, []).append(lid)
    for sid, data in student_gpas.items():
        latest = data['latest_record']
        failed = sum(1 for lid in failed_by_student.get(sid, []) if lid == latest.level_id)
        data['remark'] = student_remark(failed, True, latest.get_classification())

    # Get available filters
    available_sessions = AcademicSession.objects.all().order_by('-start_year')
    available_levels = Level.objects.filter(
        programme_type__in=assigned_types
    ).order_by('order')
    available_departments = Department.objects.filter(
        faculty__programme_type__in=assigned_types
    ).order_by('name')

    context = {
        'student_gpas': student_gpas,
        'available_sessions': available_sessions,
        'available_levels': available_levels,
        'available_departments': available_departments,
        'selected_session': selected_session,
        'filter_session': filter_session,
        'filter_level': filter_level,
        'filter_department': filter_department,
        'total_records': len(student_gpas),
    }
    return render(request, 'accounts/exam_officer/student_gpas.html', context)


@login_required
@user_passes_test(is_exam_officer)
def department_results_sheet(request):
    officer = request.user.examofficerprofile
    assigned_types = officer.assigned_programme_types

    available_sessions = AcademicSession.objects.all().order_by('-start_year')
    available_departments = Department.objects.filter(
        faculty__programme_type__in=assigned_types
    ).select_related('faculty').order_by('name')
    available_levels = Level.objects.filter(
        programme_type__in=assigned_types, is_active=True
    ).order_by('order')

    session_id = request.GET.get('session')
    dept_id = request.GET.get('department')
    level_id = request.GET.get('level')
    filter_semester = request.GET.get('semester', 'both')

    selected_session = AcademicSession.objects.filter(is_active=True).first()
    if session_id:
        selected_session = AcademicSession.objects.filter(id=session_id).first() or selected_session

    student_results = []
    selected_department = None
    selected_level = None

    if dept_id and level_id and selected_session:
        selected_department = available_departments.filter(id=dept_id).first()
        selected_level = available_levels.filter(id=level_id).first()

        if selected_department and selected_level:
            # Students are promoted after a session ends, so past sessions are found through the
            # level frozen on each result rather than the student's current level/session.
            students = StudentProfile.objects.filter(
                Q(results__academic_session=selected_session, results__level=selected_level) |
                Q(current_session=selected_session, current_level=selected_level),
                department=selected_department,
            ).distinct().select_related('user').order_by('user__last_name', 'user__first_name')

            result_qs = Result.objects.filter(
                student__in=students, academic_session=selected_session,
            ).select_related('course').order_by('course__code')
            if filter_semester in ('first', 'second'):
                result_qs = result_qs.filter(semester=filter_semester)
            results_by_student = {}
            for r in result_qs:
                results_by_student.setdefault(r.student_id, []).append(r)

            for student in students:
                student_result_list = results_by_student.get(student.id, [])
                passed = [f"{r.course.code}({r.grade})" for r in student_result_list if r.grade != 'F']
                failed = [f"{r.course.code}({r.grade})" for r in student_result_list if r.grade == 'F']

                student_results.append({
                    'student': student,
                    'passed': ', '.join(passed) if passed else '—',
                    'failed': ', '.join(failed) if failed else 'NIL',
                    'remark': student_remark(len(failed), bool(student_result_list)),
                })

    return render(request, 'accounts/exam_officer/department_results_sheet.html', {
        'available_sessions': available_sessions,
        'available_departments': available_departments,
        'available_levels': available_levels,
        'selected_session': selected_session,
        'selected_department': selected_department,
        'selected_level': selected_level,
        'filter_department': dept_id or '',
        'filter_level': level_id or '',
        'filter_semester': filter_semester,
        'student_results': student_results,
        'total_students': len(student_results),
    })


@login_required
@user_passes_test(is_exam_officer)
@require_staff_result_upload('accounts:exam_officer_dashboard', "Assigning staff to courses is switched off. Results are uploaded by the exam officer.")
def manage_staff(request):
    """List staff in the officer's assigned programme types and manage their
    course result-upload assignments and lock status."""
    officer = request.user.examofficerprofile
    assigned_types = officer.assigned_programme_types

    search_query = request.GET.get('q', '').strip()
    filter_department = request.GET.get('department', '')

    staff_qs = StaffProfile.objects.filter(
        department__faculty__programme_type__in=assigned_types
    ).select_related('user', 'department', 'faculty').prefetch_related('course_assignments__course')

    if filter_department:
        staff_qs = staff_qs.filter(department_id=filter_department)

    if search_query:
        staff_qs = staff_qs.filter(
            Q(user__first_name__icontains=search_query) |
            Q(user__last_name__icontains=search_query) |
            Q(staff_id__icontains=search_query)
        )

    staff_qs = staff_qs.order_by('user__last_name', 'user__first_name')

    paginator = Paginator(staff_qs, 25)
    page_obj = paginator.get_page(request.GET.get('page'))

    available_courses = Course.objects.filter(
        offerings__department__faculty__programme_type__in=assigned_types,
        is_active=True
    ).distinct().order_by('code')

    available_departments = Department.objects.filter(
        faculty__programme_type__in=assigned_types
    ).order_by('name')

    context = {
        'staff_list': page_obj,
        'page_obj': page_obj,
        'available_courses': available_courses,
        'available_departments': available_departments,
        'search_query': search_query,
        'filter_department': filter_department,
    }
    return render(request, 'accounts/exam_officer/manage_staff.html', context)


@login_required
@user_passes_test(is_exam_officer)
@require_staff_result_upload('accounts:exam_officer_dashboard', "Assigning staff to courses is switched off. Results are uploaded by the exam officer.")
def assign_staff_course(request, staff_id):
    """Assign one or more courses to a staff member so they can upload results for them."""
    officer = request.user.examofficerprofile
    assigned_types = officer.assigned_programme_types
    staff = get_object_or_404(
        StaffProfile, id=staff_id, department__faculty__programme_type__in=assigned_types
    )

    if request.method == 'POST':
        course_ids = request.POST.getlist('course_ids')
        courses = Course.objects.filter(
            id__in=course_ids,
            offerings__department__faculty__programme_type__in=assigned_types
        ).distinct()

        if not courses.exists():
            messages.warning(request, "Select at least one course to assign.")
        else:
            newly_assigned = []
            already_assigned = []
            for course in courses:
                assignment, created = CourseStaffAssignment.objects.get_or_create(
                    staff=staff, course=course,
                    defaults={'assigned_by': request.user}
                )
                (newly_assigned if created else already_assigned).append(course.code)

            if newly_assigned:
                messages.success(
                    request,
                    f"{staff.user.get_full_name()} assigned to {len(newly_assigned)} course(s): {', '.join(newly_assigned)}."
                )
            if already_assigned:
                messages.info(
                    request,
                    f"Already assigned: {', '.join(already_assigned)}."
                )

    return redirect('accounts:exam_officer_manage_staff')


@login_required
@user_passes_test(is_exam_officer)
@require_staff_result_upload('accounts:exam_officer_dashboard', "Assigning staff to courses is switched off. Results are uploaded by the exam officer.")
def unassign_staff_course(request, staff_id, assignment_id):
    """Remove a staff member's assignment to a course."""
    officer = request.user.examofficerprofile
    assigned_types = officer.assigned_programme_types
    staff = get_object_or_404(
        StaffProfile, id=staff_id, department__faculty__programme_type__in=assigned_types
    )
    assignment = get_object_or_404(CourseStaffAssignment, id=assignment_id, staff=staff)

    if request.method == 'POST':
        course_code = assignment.course.code
        assignment.delete()
        messages.success(request, f"Removed {staff.user.get_full_name()}'s assignment to {course_code}.")

    return redirect('accounts:exam_officer_manage_staff')


@login_required
@user_passes_test(is_exam_officer)
@require_staff_result_upload('accounts:exam_officer_dashboard', "Assigning staff to courses is switched off. Results are uploaded by the exam officer.")
def toggle_staff_lock(request, staff_id):
    """Lock or unlock a staff member's ability to add/edit results for their assigned courses."""
    officer = request.user.examofficerprofile
    assigned_types = officer.assigned_programme_types
    staff = get_object_or_404(
        StaffProfile, id=staff_id, department__faculty__programme_type__in=assigned_types
    )

    if request.method == 'POST':
        staff.results_locked = not staff.results_locked
        staff.save(update_fields=['results_locked'])
        if staff.results_locked:
            messages.success(request, f"Result upload locked for {staff.user.get_full_name()}.")
        else:
            messages.success(request, f"Result upload unlocked for {staff.user.get_full_name()}.")

    return redirect('accounts:exam_officer_manage_staff')


def _result_code_filters(request, officer):
    params = request.POST if request.method == 'POST' else request.GET
    session_id = params.get('session') or ''
    session = AcademicSession.objects.filter(id=session_id).first() if session_id.isdigit() else None
    session = session or AcademicSession.objects.filter(is_active=True).first()
    level_id = params.get('level') or ''
    department_id = params.get('department') or ''
    query = (params.get('q') or '').strip()

    students = StudentProfile.objects.none()
    if session:
        if level_id.isdigit():
            in_session = (Q(results__academic_session=session, results__level_id=level_id) |
                          Q(current_session=session, current_level_id=level_id))
        else:
            in_session = Q(results__academic_session=session) | Q(current_session=session)
        students = StudentProfile.objects.filter(in_session, programme_type__in=officer.assigned_programme_types)
        if department_id.isdigit():
            students = students.filter(department_id=department_id)
        if query:
            students = students.filter(
                Q(user__first_name__icontains=query) | Q(user__last_name__icontains=query) |
                Q(user__id_number__icontains=query)
            )
        students = students.distinct().select_related('user', 'department', 'current_level').order_by('user__id_number')

    filters = {'session': session.id if session else '', 'level': level_id, 'department': department_id, 'q': query}
    return session, students, filters


def _result_codes_url(filters):
    from urllib.parse import urlencode
    return reverse('accounts:exam_officer_result_codes') + '?' + urlencode({k: v for k, v in filters.items() if v})


@login_required
@user_passes_test(is_exam_officer)
def result_codes(request):
    """List students in the officer's programmes for a session with their result access codes."""
    from urllib.parse import urlencode
    officer = request.user.examofficerprofile
    assigned_types = officer.assigned_programme_types
    session, students, filters = _result_code_filters(request, officer)

    codes = {}
    if session:
        codes = {c.student_id: c for c in ResultAccessCode.objects.filter(academic_session=session, student__in=students)}
    page_obj = Paginator(students, 50).get_page(request.GET.get('page'))
    rows = [(student, codes.get(student.id)) for student in page_obj]

    total = students.count()
    context = {
        'session': session,
        'rows': rows,
        'page_obj': page_obj,
        'filters': filters,
        'filter_qs': urlencode({k: v for k, v in filters.items() if v}),
        'total_students': total,
        'with_code': len(codes),
        'without_code': total - len(codes),
        'used_count': sum(1 for c in codes.values() if c.is_used),
        'available_sessions': AcademicSession.objects.order_by('-start_year', '-id'),
        'available_levels': Level.objects.filter(programme_type__in=assigned_types).order_by('order'),
        'available_departments': Department.objects.filter(faculty__programme_type__in=assigned_types).order_by('name'),
        'assigned_types': [t.upper() for t in assigned_types],
    }
    return render(request, 'accounts/exam_officer/result_codes.html', context)


@login_required
@user_passes_test(is_exam_officer)
@require_POST
def generate_result_codes(request):
    """Create codes for every filtered student who does not have one for the session yet."""
    officer = request.user.examofficerprofile
    session, students, filters = _result_code_filters(request, officer)
    if not session:
        messages.error(request, "Create an academic session first.")
        return redirect(_result_codes_url(filters))

    missing = list(students.exclude(result_codes__academic_session=session))
    ResultAccessCode.objects.bulk_create(
        [ResultAccessCode(student=s, academic_session=session, generated_by=request.user) for s in missing],
        ignore_conflicts=True,
    )
    if missing:
        messages.success(request, f"Generated {len(missing)} result code(s) for {session.name}.")
    else:
        messages.info(request, "Every student in this list already has a code for this session.")
    return redirect(_result_codes_url(filters))


@login_required
@user_passes_test(is_exam_officer)
@require_POST
def generate_student_result_code(request, student_id):
    """Create a code for one student, or replace their existing one."""
    officer = request.user.examofficerprofile
    student = get_object_or_404(StudentProfile, id=student_id, programme_type__in=officer.assigned_programme_types)
    session, _, filters = _result_code_filters(request, officer)
    if not session:
        messages.error(request, "Create an academic session first.")
        return redirect(_result_codes_url(filters))

    name = student.user.get_full_name() or student.user.id_number
    access = ResultAccessCode.objects.filter(student=student, academic_session=session).first()
    if access:
        access.code = generate_result_code()
        access.generated_by = request.user
        access.used_at = None
        access.save(update_fields=['code', 'generated_by', 'used_at'])
        messages.success(request, f"New code for {name}: {access.code}. The old code no longer works.")
    else:
        access = ResultAccessCode.objects.create(student=student, academic_session=session, generated_by=request.user)
        messages.success(request, f"Code for {name}: {access.code}")
    return redirect(_result_codes_url(filters))


@login_required
@user_passes_test(is_exam_officer)
def print_result_codes(request):
    """Printable codes for the filtered students, as cut-out slips or a per-department table."""
    from itertools import groupby
    from urllib.parse import urlencode
    officer = request.user.examofficerprofile
    session, students, filters = _result_code_filters(request, officer)
    layout = 'table' if request.GET.get('layout') == 'table' else 'slips'

    codes = []
    if session:
        codes = list(ResultAccessCode.objects.filter(
            academic_session=session, student__in=students,
        ).select_related('student__user', 'student__department', 'student__current_level').order_by(
            'student__department__name', 'student__user__id_number'))
        if layout == 'slips':
            codes.sort(key=lambda c: c.student.user.id_number or '')

    filter_qs = urlencode({k: v for k, v in filters.items() if v})
    context = {
        'session': session,
        'codes': codes,
        'back_url': _result_codes_url(filters),
        'slips_url': f"{reverse('accounts:exam_officer_print_result_codes')}?{filter_qs}",
        'table_url': f"{reverse('accounts:exam_officer_print_result_codes')}?{filter_qs}&layout=table",
    }
    if layout == 'table':
        context['departments'] = [
            (department, list(rows)) for department, rows in groupby(codes, key=lambda c: c.student.department)
        ]
        context['printed_on'] = timezone.now()
        return render(request, 'accounts/exam_officer/print_result_codes_table.html', context)
    return render(request, 'accounts/exam_officer/print_result_codes.html', context)


STUDENT_FORM_FIELDS = ('first_name', 'last_name', 'email', 'id_number', 'gender', 'department', 'level',
                       'admission_year', 'session')


def _student_form_choices(officer):
    assigned_types = officer.assigned_programme_types
    departments = Department.objects.filter(faculty__programme_type__in=assigned_types).select_related('faculty').order_by('name')
    levels = Level.objects.filter(programme_type__in=assigned_types, is_active=True).order_by('order')
    sessions = AcademicSession.objects.order_by('-start_year', '-id')
    return departments, levels, sessions


def _validate_student_form(form, departments, levels, sessions, existing_user=None):
    """Return (errors, department, level, session) for a create/edit student form."""
    errors = []
    for field, label in [('first_name', 'First name'), ('last_name', 'Last name'), ('id_number', 'ID number'),
                         ('gender', 'Gender'), ('department', 'Department'), ('level', 'Level'), ('session', 'Session')]:
        if not form[field]:
            errors.append(f"{label} is required.")
    department = departments.filter(id=form['department']).first() if form['department'].isdigit() else None
    level = levels.filter(id=form['level']).first() if form['level'].isdigit() else None
    session = sessions.filter(id=form['session']).first() if form['session'].isdigit() else None
    if form['department'] and not department:
        errors.append("Choose a department in your programmes.")
    if form['level'] and not level:
        errors.append("Choose a level in your programmes.")
    if department and level and level.programme_type != department.faculty.programme_type:
        errors.append(f"{level.display_name} is not a {department.faculty.get_programme_type_display()} level.")
    if form['session'] and not session:
        errors.append("Choose a valid session.")
    if form['gender'] and form['gender'] not in ('M', 'F', 'O'):
        errors.append("Choose a valid gender.")
    others = User.objects.exclude(pk=existing_user.pk) if existing_user else User.objects.all()
    if form['id_number'] and others.filter(id_number__iexact=form['id_number']).exists():
        errors.append(f"A user with ID number '{form['id_number']}' already exists.")
    if form['email'] and others.filter(email__iexact=form['email']).exists():
        errors.append(f"A user with email '{form['email']}' already exists.")
    return errors, department, level, session


def _student_form_context(officer, form, departments, levels, sessions, **extra):
    current_year = timezone.now().year
    return {
        'form': form,
        'departments': departments,
        'levels': levels,
        'sessions': sessions,
        'active_session': sessions.filter(is_active=True).first(),
        'admission_years': [str(y) for y in range(current_year - 5, current_year + 2)],
        'current_year': str(current_year),
        'assigned_types': [t.upper() for t in officer.assigned_programme_types],
        **extra,
    }


@login_required
@user_passes_test(is_exam_officer)
def create_student(request):
    """Create a student in one of the officer's programmes; the password starts as their ID number."""
    from django.db import transaction
    officer = request.user.examofficerprofile
    departments, levels, sessions = _student_form_choices(officer)
    form = {k: (request.POST.get(k) or '').strip() for k in STUDENT_FORM_FIELDS}

    if request.method == 'POST':
        errors, department, level, session = _validate_student_form(form, departments, levels, sessions)
        if errors:
            for error in errors:
                messages.error(request, error)
        else:
            base_username = form['id_number'].replace('/', '_').lower()
            username, counter = base_username, 1
            while User.objects.filter(username=username).exists():
                username, counter = f"{base_username}_{counter}", counter + 1
            try:
                with transaction.atomic():
                    user = User(username=username, first_name=form['first_name'], last_name=form['last_name'],
                                email=form['email'], user_type='student', id_number=form['id_number'], is_verified=True)
                    user.set_password(form['id_number'])
                    user.save()
                    StudentProfile.objects.update_or_create(user=user, defaults=dict(
                        faculty=department.faculty, department=department, current_level=level,
                        programme_type=department.faculty.programme_type,
                        admission_year=form['admission_year'] or str(timezone.now().year),
                        gender=form['gender'], current_session=session,
                    ))
            except Exception:
                import logging
                logging.getLogger(__name__).exception("Exam officer student creation failed")
                messages.error(request, "Could not create the student. Nothing was saved; please try again.")
            else:
                messages.success(request, f"Created {form['first_name']} {form['last_name']} ({form['id_number']}). "
                                          f"Their password is their ID number.")
                return redirect('accounts:exam_officer_create_student')

    return render(request, 'accounts/exam_officer/create_student.html',
                  _student_form_context(officer, form, departments, levels, sessions))


@login_required
@user_passes_test(is_exam_officer)
def student_list(request):
    """Students in the officer's programmes, newest first, to review and correct records."""
    from urllib.parse import urlencode
    officer = request.user.examofficerprofile
    departments, levels, sessions = _student_form_choices(officer)
    filters = {k: (request.GET.get(k) or '').strip() for k in ('department', 'level', 'session', 'q')}

    students = StudentProfile.objects.filter(
        programme_type__in=officer.assigned_programme_types,
    ).select_related('user', 'department', 'current_level', 'current_session')
    if filters['department'].isdigit():
        students = students.filter(department_id=filters['department'])
    if filters['level'].isdigit():
        students = students.filter(current_level_id=filters['level'])
    if filters['session'].isdigit():
        students = students.filter(current_session_id=filters['session'])
    if filters['q']:
        q = filters['q']
        students = students.filter(Q(user__first_name__icontains=q) | Q(user__last_name__icontains=q) |
                                   Q(user__id_number__icontains=q) | Q(user__email__icontains=q))
    students = students.order_by('-user__date_joined', '-id')

    page_obj = Paginator(students, 50).get_page(request.GET.get('page'))
    return render(request, 'accounts/exam_officer/student_list.html', {
        'page_obj': page_obj,
        'filters': filters,
        'filter_qs': urlencode({k: v for k, v in filters.items() if v}),
        'departments': departments,
        'levels': levels,
        'sessions': sessions,
        'assigned_types': [t.upper() for t in officer.assigned_programme_types],
    })


@login_required
@user_passes_test(is_exam_officer)
def edit_student(request, student_id):
    """Correct a student's details. A mistyped ID also moves the password if it is still the old ID."""
    from django.db import transaction
    from django.utils.http import url_has_allowed_host_and_scheme
    officer = request.user.examofficerprofile
    student = get_object_or_404(
        StudentProfile.objects.select_related('user'), id=student_id,
        programme_type__in=officer.assigned_programme_types,
    )
    user = student.user
    departments, levels, sessions = _student_form_choices(officer)
    next_url = request.POST.get('next') or request.GET.get('next') or ''
    if not url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        next_url = ''
    back_url = next_url or reverse('accounts:exam_officer_students')

    if request.method == 'POST':
        form = {k: (request.POST.get(k) or '').strip() for k in STUDENT_FORM_FIELDS}
        errors, department, level, session = _validate_student_form(form, departments, levels, sessions, existing_user=user)
        if errors:
            for error in errors:
                messages.error(request, error)
        else:
            old_id = user.id_number or ''
            password_moved = False
            with transaction.atomic():
                if form['id_number'] != old_id and old_id and user.check_password(old_id):
                    user.set_password(form['id_number'])
                    password_moved = True
                user.first_name, user.last_name = form['first_name'], form['last_name']
                user.email, user.id_number = form['email'], form['id_number']
                user.save()
                student.department, student.faculty = department, department.faculty
                student.programme_type = department.faculty.programme_type
                student.current_level, student.current_session = level, session
                student.gender = form['gender']
                student.admission_year = form['admission_year'] or student.admission_year
                student.save()
            note = " Their password is now their new ID number." if password_moved else ""
            messages.success(request, f"Saved {form['first_name']} {form['last_name']} ({form['id_number']}).{note}")
            return redirect(back_url)
    else:
        form = {
            'first_name': user.first_name, 'last_name': user.last_name, 'email': user.email or '',
            'id_number': user.id_number or '', 'gender': student.gender or '',
            'department': str(student.department_id or ''), 'level': str(student.current_level_id or ''),
            'admission_year': student.admission_year or '', 'session': str(student.current_session_id or ''),
        }

    return render(request, 'accounts/exam_officer/create_student.html',
                  _student_form_context(officer, form, departments, levels, sessions,
                                        editing=student, back_url=back_url, next_url=next_url))


@login_required
@user_passes_test(is_exam_officer)
def outstanding_courses(request):
    """Students in the officer's programmes who failed courses: still owing, later cleared, or all attempts."""
    from collections import OrderedDict
    from urllib.parse import urlencode
    officer = request.user.examofficerprofile
    assigned_types = officer.assigned_programme_types
    departments = Department.objects.filter(faculty__programme_type__in=assigned_types).order_by('name')
    levels = Level.objects.filter(programme_type__in=assigned_types, is_active=True).order_by('order')
    sessions = AcademicSession.objects.order_by('-start_year', '-id')
    filters = {k: (request.GET.get(k) or '').strip() for k in ('department', 'level', 'session', 'q', 'show', 'finalists')}
    show = filters['show'] if filters['show'] in ('owing', 'cleared', 'all') else 'owing'
    filters['show'] = show

    # No "graduated" flag exists: students at the last level of their programme are the finalists/graduates.
    final_level_ids = [
        lvl.id for lvl in (
            levels.filter(programme_type=t).order_by('-order').first() for t in assigned_types
        ) if lvl
    ]

    failed = Result.objects.filter(grade='F', student__programme_type__in=assigned_types)
    if filters['department'].isdigit():
        failed = failed.filter(student__department_id=filters['department'])
    if filters['level'].isdigit():
        failed = failed.filter(student__current_level_id=filters['level'])
    if filters['session'].isdigit():
        failed = failed.filter(academic_session_id=filters['session'])
    if filters['finalists'] == '1':
        failed = failed.filter(student__current_level_id__in=final_level_ids)
    if filters['q']:
        q = filters['q']
        failed = failed.filter(Q(student__user__first_name__icontains=q) | Q(student__user__last_name__icontains=q) |
                               Q(student__user__id_number__icontains=q))
    failed = failed.select_related(
        'student__user', 'student__department', 'student__current_level', 'course', 'academic_session',
    ).order_by('academic_session__start_year', 'academic_session_id', 'course__code')

    attempts = list(failed)
    passes = {}
    for student_id, course_id, session_name in Result.objects.filter(
        student_id__in={r.student_id for r in attempts},
    ).exclude(grade='F').order_by('academic_session__start_year').values_list(
        'student_id', 'course_id', 'academic_session__name',
    ):
        passes.setdefault((student_id, course_id), session_name)

    by_student = OrderedDict()
    for r in attempts:
        entry = by_student.setdefault(r.student_id, {'student': r.student, 'courses': OrderedDict()})
        course = entry['courses'].setdefault(r.course_id, {
            'course': r.course, 'failed_in': [], 'cleared_in': passes.get((r.student_id, r.course_id)),
        })
        if r.academic_session.name not in course['failed_in']:
            course['failed_in'].append(r.academic_session.name)

    rows = []
    for entry in by_student.values():
        courses = [c for c in entry['courses'].values()
                   if show == 'all' or (show == 'owing') == (c['cleared_in'] is None)]
        if courses:
            rows.append({
                'student': entry['student'], 'courses': courses,
                'is_final': entry['student'].current_level_id in final_level_ids,
            })
    rows.sort(key=lambda r: (r['student'].department.name, r['student'].user.id_number or ''))

    page_obj = Paginator(rows, 50).get_page(request.GET.get('page'))
    return render(request, 'accounts/exam_officer/outstanding_courses.html', {
        'page_obj': page_obj,
        'filters': filters,
        'show': show,
        'filter_qs': urlencode({k: v for k, v in filters.items() if v}),
        'departments': departments,
        'levels': levels,
        'sessions': sessions,
        'total_students': len(rows),
        'total_courses': sum(len(r['courses']) for r in rows),
        'final_students': sum(1 for r in rows if r['is_final']),
        'assigned_types': [t.upper() for t in assigned_types],
    })
