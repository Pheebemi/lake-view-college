import datetime
from decimal import Decimal

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from .models import (
    AcademicSession, Course, Department, Faculty, Level, Result,
    SemesterGPA, StudentProfile, User,
)
from .result_utils import recalculate_gpas

RESULTS_URL = reverse('accounts:student_results')


def make_session(name, start_year, active=False, session_type='regular'):
    return AcademicSession.objects.create(
        name=name, start_year=start_year, end_year=start_year + 1, is_active=active, session_type=session_type,
        start_date=datetime.date(start_year, 10, 1), end_date=datetime.date(start_year + 1, 9, 30),
        registration_deadline=datetime.date(start_year, 11, 1),
    )


class StudentResultsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.faculty = Faculty.objects.create(name='Faculty of Education', short_name='EDU', programme_type='nce')
        cls.dept = Department.objects.create(faculty=cls.faculty, name='Business Education', short_name='BED')
        cls.s1 = make_session('2024/2025', 2024)
        cls.s2 = make_session('2025/2026', 2025, active=True)
        cls.nce1, _ = Level.objects.get_or_create(name='NCE1', defaults={'display_name': 'NCE 1', 'order': 3, 'programme_type': 'nce'})
        cls.nce2, _ = Level.objects.get_or_create(name='NCE2', defaults={'display_name': 'NCE 2', 'order': 4, 'programme_type': 'nce'})
        cls.nd1, _ = Level.objects.get_or_create(name='ND1', defaults={'display_name': 'ND 1', 'order': 1, 'programme_type': 'nd'})
        cls.student = cls.make_student('LCE/NCE/BED/24/0001', 'Amina', 'Danjuma', 'nce', cls.nce2)

    @classmethod
    def make_student(cls, id_number, first, last, programme_type, level):
        user = User.objects.create_user(
            username=id_number, password='Test12345!', user_type='student', first_name=first, last_name=last,
            id_number=id_number, is_verified=True,
        )
        StudentProfile.objects.update_or_create(user=user, defaults=dict(
            programme_type=programme_type, gender='F', faculty=cls.faculty, department=cls.dept, program=programme_type,
            admission_year='2024', current_level=level, current_session=cls.s2,
            state_of_origin='Taraba', local_government='Jalingo',
        ))
        return StudentProfile.objects.get(user=user)

    def add_result(self, student, code, units, test, exam, session, semester, level):
        course, _ = Course.objects.get_or_create(
            code=code, defaults=dict(title=f'{code} title', credits=units, semester=semester, academic_session=session),
        )
        return Result.objects.create(
            student=student, course=course, academic_session=session, semester=semester, level=level,
            test_score=Decimal(test), exam_score=Decimal(exam),
        )

    def seed_three_semesters(self):
        for code, u, t, e in [('BED111', 2, 18, 55), ('GSE111', 2, 20, 48), ('EDU111', 2, 12, 30)]:
            self.add_result(self.student, code, u, t, e, self.s1, 'first', self.nce1)
        for code, u, t, e in [('BED121', 3, 25, 50), ('GSE121', 2, 15, 30), ('EDU121', 2, 22, 41)]:
            self.add_result(self.student, code, u, t, e, self.s1, 'second', self.nce1)
        for code, u, t, e in [('BED211', 3, 28, 62), ('BED212', 2, 10, 25)]:
            self.add_result(self.student, code, u, t, e, self.s2, 'first', self.nce2)

    # --- access control ---

    def test_anonymous_redirected_to_login(self):
        response = self.client.get(RESULTS_URL)
        self.assertEqual(response.status_code, 302)

    def test_staff_redirected_away(self):
        staff = User.objects.create_user(username='staff1', password='x', user_type='staff', is_verified=True)
        self.client.force_login(staff)
        response = self.client.get(RESULTS_URL)
        self.assertRedirects(response, reverse('dashboard:staff_dashboard'), fetch_redirect_response=False)

    def test_student_without_profile_does_not_crash(self):
        user = User.objects.create_user(username='orphan', password='x', user_type='student', id_number='LCE/X/1', is_verified=True)
        StudentProfile.objects.filter(user=user).delete()
        self.client.force_login(user)
        response = self.client.get(RESULTS_URL)
        self.assertRedirects(response, reverse('dashboard:student_dashboard'), fetch_redirect_response=False)

    def test_student_only_sees_own_results(self):
        self.seed_three_semesters()
        other = self.make_student('LCE/NCE/BED/25/0002', 'Musa', 'Bello', 'nce', self.nce1)
        self.client.force_login(other.user)
        response = self.client.get(RESULTS_URL)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'No results yet')
        self.assertNotContains(response, 'BED111')
        self.assertNotContains(response, 'window.print()')

    # --- calculations ---

    def test_gpa_cgpa_and_ordering(self):
        self.seed_three_semesters()
        self.client.force_login(self.student.user)
        response = self.client.get(RESULTS_URL)
        self.assertEqual(response.status_code, 200)
        ctx = response.context
        self.assertEqual([s['gpa'] for s in ctx['semesters']], [3.33, 3.86, 3.0])
        self.assertEqual([s['cgpa'] for s in ctx['semesters']], [3.33, 3.62, 3.44])
        self.assertEqual([s['credits'] for s in ctx['semesters']], [6, 7, 5])
        self.assertEqual(ctx['overall_cgpa'], 3.44)
        self.assertEqual(ctx['total_credits'], 18)
        self.assertEqual(ctx['total_courses'], 8)
        self.assertEqual(ctx['classification'], 'Second Class (Lower)')
        self.assertEqual(ctx['scale'], '5.00')
        self.assertContains(response, 'out of 5.00')

    def test_overall_cgpa_matches_exam_officer_records(self):
        self.seed_three_semesters()
        for course in Course.objects.all():
            recalculate_gpas(course, course.academic_session)
        officer_gpas = {
            (g.academic_session_id, g.semester): float(g.gpa)
            for g in SemesterGPA.objects.filter(student=self.student)
        }
        latest_officer_cgpa = float(
            SemesterGPA.objects.filter(student=self.student, academic_session=self.s2).get().cgpa
        )
        self.client.force_login(self.student.user)
        ctx = self.client.get(RESULTS_URL).context
        page_gpas = {(s['session'].id, 'first' if 'First' in s['semester'] else 'second'): s['gpa'] for s in ctx['semesters']}
        self.assertEqual(page_gpas, officer_gpas)
        self.assertEqual(ctx['overall_cgpa'], latest_officer_cgpa)

    def test_nd_student_uses_4_point_scale(self):
        nd = self.make_student('LCE/ND/BED/24/0003', 'Ibrahim', 'Yusuf', 'nd', self.nd1)
        self.add_result(nd, 'NDB101', 3, 30, 42, self.s2, 'first', self.nd1)  # 72 -> AB 3.5
        self.add_result(nd, 'NDB102', 2, 35, 45, self.s2, 'first', self.nd1)  # 80 -> A 4.0
        self.client.force_login(nd.user)
        response = self.client.get(RESULTS_URL)
        ctx = response.context
        self.assertEqual(ctx['scale'], '4.00')
        self.assertEqual(ctx['overall_cgpa'], 3.7)  # (10.5 + 8) / 5
        self.assertEqual(ctx['classification'], 'Distinction')
        self.assertContains(response, '>AB<')
        self.assertContains(response, 'out of 4.00')

    def test_zero_unit_course_does_not_divide_by_zero(self):
        self.add_result(self.student, 'SIWES0', 0, 20, 50, self.s2, 'first', self.nce2)
        self.client.force_login(self.student.user)
        response = self.client.get(RESULTS_URL)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['overall_cgpa'], 0.0)
        self.assertEqual(response.context['semesters'][0]['gpa'], 0.0)

    def test_two_sessions_with_same_start_year(self):
        summer = make_session('2024/2025 Summer', 2024, session_type='summer')
        self.add_result(self.student, 'AAA101', 2, 20, 50, self.s1, 'first', self.nce1)
        self.add_result(self.student, 'BBB101', 2, 20, 50, summer, 'first', self.nce1)
        self.client.force_login(self.student.user)
        response = self.client.get(RESULTS_URL)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['semesters']), 2)

    def test_names_are_html_escaped(self):
        user = self.student.user
        user.first_name = '<script>alert(1)</script>'
        user.save()
        self.seed_three_semesters()
        self.client.force_login(user)
        response = self.client.get(RESULTS_URL)
        self.assertNotContains(response, '<script>alert(1)</script>')
        self.assertContains(response, '&lt;SCRIPT&gt;')

    # --- production safety ---

    @override_settings(DEBUG=False)
    def test_renders_with_debug_off(self):
        self.seed_three_semesters()
        self.client.force_login(self.student.user)
        self.assertEqual(self.client.get(RESULTS_URL).status_code, 200)

    def test_query_count_does_not_grow_with_results(self):
        self.client.force_login(self.student.user)
        self.add_result(self.student, 'ONE101', 2, 20, 50, self.s1, 'first', self.nce1)
        with CaptureQueriesContext(connection) as few:
            self.client.get(RESULTS_URL)
        for i in range(40):
            self.add_result(self.student, f'MNY{i:03d}', 2, 20, 50,
                            self.s1 if i % 2 else self.s2, 'first' if i % 3 else 'second', self.nce1)
        with CaptureQueriesContext(connection) as many:
            self.client.get(RESULTS_URL)
        self.assertEqual(len(few), len(many))

    def test_real_login_form_then_results(self):
        self.seed_three_semesters()
        self.client.post(reverse('student_login'), {'username': 'LCE/NCE/BED/24/0001', 'password': 'Test12345!'})
        response = self.client.get(RESULTS_URL)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'AMINA DANJUMA')

    def test_existing_student_pages_still_render_with_new_sidebar_link(self):
        self.client.force_login(self.student.user)
        for name in ['dashboard:student_dashboard', 'accounts:student_courses', 'accounts:school_fees',
                     'accounts:change_password', 'accounts:student_profile', 'accounts:view_registered_courses',
                     'accounts:register_courses']:
            with self.subTest(page=name):
                response = self.client.get(reverse(name))
                self.assertLess(response.status_code, 500)
