"""Provost portal: a view-only window on students and results.

Nothing here changes data. The provost sees students, the results sheet (grades only) and GPA/CGPA,
the same pages the registrar sees, plus one student's record with their grades. Test and exam
scores, payments, salaries and staff pages are never shown here.
"""
from django.contrib import messages
from django.contrib.auth import authenticate, login
from django.contrib.auth.decorators import login_required, user_passes_test
from django.db.models import Count
from django.shortcuts import get_object_or_404, redirect, render
from django_ratelimit.decorators import ratelimit

from .models import AcademicSession, Result, SemesterGPA, StudentProfile, course_remark
from .registrar_views import gpa_page, results_page, students_page
from .utils import resolve_login_username

LOGIN = '/provost/'
BASE = 'provost/base.html'


def is_provost(user):
    return user.is_authenticated and user.user_type == 'provost'


def _provost(view):
    return login_required(user_passes_test(is_provost, login_url=LOGIN)(view))


@ratelimit(key='ip', rate='5/m', method='POST', block=False)
def provost_login(request):
    if request.user.is_authenticated and request.user.user_type == 'provost':
        return redirect('accounts:provost_dashboard')
    if request.method == 'POST':
        if getattr(request, 'limited', False):
            messages.error(request, "Too many login attempts. Please wait a minute and try again.")
            return render(request, 'provost/login.html', status=429)
        user = authenticate(request, username=resolve_login_username(request.POST.get('username')),
                            password=request.POST.get('password'))
        if user is not None and user.user_type == 'provost':
            login(request, user)
            return redirect('accounts:provost_dashboard')
        messages.error(request, 'Invalid credentials or insufficient permissions')
    return render(request, 'provost/login.html')


@_provost
def provost_dashboard(request):
    session = AcademicSession.objects.filter(is_active=True).first()
    students = StudentProfile.objects.all()
    by_programme = dict(students.values_list('programme_type').annotate(n=Count('id')).order_by())
    by_department = (students.values('department__name', 'programme_type')
                     .annotate(n=Count('id')).order_by('programme_type', 'department__name'))
    return render(request, 'provost/dashboard.html', {
        'session': session,
        'total_students': students.count(),
        'degree_students': by_programme.get('degree', 0),
        'nd_students': by_programme.get('nd', 0),
        'nce_students': by_programme.get('nce', 0),
        'department_count': students.values('department_id').distinct().count(),
        'results_this_session': Result.objects.filter(academic_session=session).count() if session else 0,
        'by_department': by_department,
    })


@_provost
def provost_students(request):
    return students_page(request, BASE, detail_url_name='accounts:provost_student')


@_provost
def provost_student(request, pk):
    """One student's record and grades. View only: no test or exam scores."""
    student = get_object_or_404(
        StudentProfile.objects.select_related('user', 'department', 'faculty', 'current_level', 'current_session'),
        pk=pk)
    results = (Result.objects.filter(student=student)
               .select_related('course', 'academic_session', 'level')
               .order_by('academic_session__start_year', 'semester', 'course__code'))
    gpas = {(g.academic_session_id, g.semester): g
            for g in SemesterGPA.objects.filter(student=student).select_related('academic_session')}
    terms = []
    for r in results:
        key = (r.academic_session_id, r.semester)
        if not terms or terms[-1]['key'] != key:
            terms.append({'key': key, 'session': r.academic_session, 'semester': r.get_semester_display(),
                          'level': r.level, 'gpa': gpas.get(key), 'rows': []})
        terms[-1]['rows'].append({'code': r.course.code, 'title': r.course.title, 'credits': r.course.credits,
                                  'grade': r.grade, 'grade_point': r.grade_point,
                                  'remark': course_remark(r.grade)})
    latest = max(gpas.values(), key=lambda g: (g.academic_session.start_year, g.semester == 'second'), default=None) \
        if gpas else None
    return render(request, 'provost/student.html', {
        'student': student, 'terms': terms, 'cgpa': latest.cgpa if latest else None,
        'failed': sum(1 for t in terms for x in t['rows'] if x['grade'] == 'F'),
    })


@_provost
def provost_results(request):
    return results_page(request, BASE)


@_provost
def provost_gpa(request):
    return gpa_page(request, BASE)
