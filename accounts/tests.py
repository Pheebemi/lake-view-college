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


FAST_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']


@override_settings(PASSWORD_HASHERS=FAST_HASHERS)
class StudentPasswordResetAdminTests(TestCase):
    changelist = reverse('admin:accounts_user_changelist')
    progress = reverse('admin:accounts_user_reset_passwords_progress')

    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_superuser(username='boss', password='AdminPass123!', email='b@x.com')
        cls.students = [
            User.objects.create_user(username=f'stu{i}', password='OldPass123!', user_type='student',
                                     id_number=f'LCE/NCE/BED/24/{i:04d}', is_verified=True)
            for i in range(95)
        ]
        cls.no_id = User.objects.create_user(username='noid', password='OldPass123!', user_type='student', is_verified=True)
        User.objects.filter(pk=cls.no_id.pk).update(id_number=None)
        cls.staff = User.objects.create_user(username='staffer', password='StaffPass123!', user_type='staff', is_verified=True)

    def setUp(self):
        self.client.force_login(self.admin)

    def post_action(self, ids, **extra):
        data = {'action': 'reset_student_passwords', 'index': 0, '_selected_action': ids, **extra}
        return self.client.post(self.changelist, data)

    def hidden_fields(self, response):
        import re
        return re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', response.content.decode())

    def confirm_from_page(self, response, url=None, **choice):
        data = {}
        for name, value in self.hidden_fields(response):
            data.setdefault(name, []).append(value)
        data.update(choice)
        return self.client.post(url or self.changelist, data)

    def run_progress(self, response):
        hops = 0
        while response.status_code == 200 and b'Resetting passwords' in response.content or response.status_code == 302 and response.url == self.progress:
            response = self.client.get(self.progress)
            hops += 1
            self.assertLess(hops, 100)
        return response, hops

    def test_confirmation_page_counts(self):
        response = self.post_action([self.students[0].pk, self.staff.pk, self.no_id.pk])
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<strong>2 students</strong>', html=False)
        self.assertContains(response, '1 selected account is not a student')
        self.assertContains(response, '1 selected student has no ID number')
        self.assertEqual(User.objects.get(pk=self.students[0].pk).check_password('OldPass123!'), True)

    def test_universal_password(self):
        page = self.post_action([s.pk for s in self.students[:3]] + [self.staff.pk])
        response = self.confirm_from_page(page, mode='universal', universal_password='lakeview2026')
        self.assertRedirects(response, self.changelist, fetch_redirect_response=False)
        for s in self.students[:3]:
            self.assertTrue(User.objects.get(pk=s.pk).check_password('lakeview2026'))
        self.assertTrue(User.objects.get(pk=self.students[3].pk).check_password('OldPass123!'))
        self.assertTrue(User.objects.get(pk=self.staff.pk).check_password('StaffPass123!'))
        from django.contrib.admin.models import LogEntry
        self.assertEqual(LogEntry.objects.filter(object_id=str(self.students[0].pk)).count(), 1)
        self.assertFalse(LogEntry.objects.filter(change_message__contains='lakeview2026').exists())

    def test_weak_universal_password_rejected(self):
        page = self.post_action([self.students[0].pk])
        response = self.confirm_from_page(page, mode='universal', universal_password='123')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'errorlist')
        self.assertTrue(User.objects.get(pk=self.students[0].pk).check_password('OldPass123!'))

    def test_universal_mode_requires_password(self):
        page = self.post_action([self.students[0].pk])
        response = self.confirm_from_page(page, mode='universal', universal_password='')
        self.assertContains(response, 'Enter the password')
        self.assertTrue(User.objects.get(pk=self.students[0].pk).check_password('OldPass123!'))

    def test_id_number_mode_in_batches(self):
        ids = [s.pk for s in self.students] + [self.no_id.pk, self.staff.pk]
        page = self.post_action(ids)
        response = self.confirm_from_page(page, mode='id_number')
        self.assertRedirects(response, self.progress, fetch_redirect_response=False)
        response, hops = self.run_progress(response)
        self.assertEqual(hops, 3)  # 95 students / 40 per batch
        self.assertRedirects(response, self.changelist, fetch_redirect_response=False)
        for s in self.students:
            self.assertTrue(User.objects.get(pk=s.pk).check_password(s.id_number), s.username)
        self.assertTrue(User.objects.get(pk=self.no_id.pk).check_password('OldPass123!'))
        self.assertTrue(User.objects.get(pk=self.staff.pk).check_password('StaffPass123!'))
        messages_text = [str(m) for m in self.client.get(self.changelist).context['messages']]
        self.assertIn("Reset 95 student password(s) to each student's ID number.", messages_text)
        self.assertIn('Skipped 1 student(s) with no ID number.', messages_text)
        self.assertIn('Skipped 1 selected account(s) that are not students.', messages_text)

    def test_select_all_across_pages(self):
        page = self.client.post(self.changelist + '?user_type__exact=student', {
            'action': 'reset_student_passwords', 'index': 0, 'select_across': '1',
            '_selected_action': [self.students[0].pk],
        })
        self.assertContains(page, '<strong>96 students</strong>', html=False)
        response = self.confirm_from_page(page, url=self.changelist + '?user_type__exact=student',
                                          mode='universal', universal_password='lakeview2026')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(User.objects.filter(user_type='student').count(), 96)
        for u in User.objects.filter(user_type='student'):
            self.assertTrue(u.check_password('lakeview2026'), u.username)
        self.assertTrue(User.objects.get(pk=self.staff.pk).check_password('StaffPass123!'))

    def test_student_can_log_in_with_id_after_reset(self):
        page = self.post_action([self.students[5].pk])
        response, _ = self.run_progress(self.confirm_from_page(page, mode='id_number'))
        student_client = self.client_class()
        student_client.post(reverse('student_login'), {'username': 'LCE/NCE/BED/24/0005', 'password': 'LCE/NCE/BED/24/0005'})
        self.assertEqual(student_client.get(RESULTS_URL).status_code, 200)

    def test_logged_in_student_is_signed_out_after_reset(self):
        student_client = self.client_class()
        student_client.force_login(self.students[7])
        self.assertIn('_auth_user_id', student_client.session)
        page = self.post_action([self.students[7].pk])
        self.confirm_from_page(page, mode='universal', universal_password='lakeview2026')
        self.assertEqual(student_client.get(RESULTS_URL).status_code, 302)

    def test_non_superuser_staff_cannot_use_it(self):
        from django.contrib.auth.models import Permission
        helper = User.objects.create_user(username='helper', password='x', user_type='staff', is_staff=True)
        helper.user_permissions.add(*Permission.objects.filter(codename__in=['view_user', 'change_user']))
        self.client.force_login(helper)
        response = self.client.get(self.changelist)
        self.assertNotContains(response, 'reset_student_passwords')
        self.assertEqual(self.client.get(self.progress).status_code, 403)
        self.post_action([self.students[0].pk])
        self.assertTrue(User.objects.get(pk=self.students[0].pk).check_password('OldPass123!'))

    def test_progress_url_without_queue_just_returns(self):
        self.assertRedirects(self.client.get(self.progress), self.changelist, fetch_redirect_response=False)


@override_settings(PASSWORD_HASHERS=FAST_HASHERS)
class StudentPasswordResetAtScaleTests(StudentPasswordResetAdminTests.__base__):
    changelist = StudentPasswordResetAdminTests.changelist
    progress = StudentPasswordResetAdminTests.progress
    hidden_fields = StudentPasswordResetAdminTests.hidden_fields
    confirm_from_page = StudentPasswordResetAdminTests.confirm_from_page
    run_progress = StudentPasswordResetAdminTests.run_progress
    COUNT = 1200

    @classmethod
    def setUpTestData(cls):
        from django.contrib.auth.hashers import make_password
        cls.admin = User.objects.create_superuser(username='boss', password='AdminPass123!', email='b@x.com')
        old = make_password('OldPass123!')
        User.objects.bulk_create([
            User(username=f'bulk{i}', password=old, user_type='student', id_number=f'LCE/ND/CMP/24/{i:05d}', is_verified=True)
            for i in range(cls.COUNT)
        ])
        cls.staff = User.objects.create_user(username='staffer', password='StaffPass123!', user_type='staff', is_verified=True)

    def setUp(self):
        self.client.force_login(self.admin)

    def select_all_students(self):
        first_page = list(User.objects.filter(user_type='student').order_by('username').values_list('pk', flat=True)[:100])
        page = self.client.post(self.changelist + '?user_type__exact=student', {
            'action': 'reset_student_passwords', 'index': 0, 'select_across': '1', '_selected_action': first_page,
        })
        self.assertContains(page, f'<strong>{self.COUNT} students</strong>', html=False)
        self.assertLess(len(self.hidden_fields(page)), 200)  # Django rejects forms with more than 1000 fields
        return page

    def test_shared_password_for_1200_students(self):
        page = self.select_all_students()
        response = self.confirm_from_page(page, url=self.changelist + '?user_type__exact=student',
                                          mode='universal', universal_password='lakeview2026')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(User.objects.filter(user_type='student').count(), self.COUNT)
        hashes = set(User.objects.filter(user_type='student').values_list('password', flat=True))
        self.assertEqual(len(hashes), 1)
        self.assertTrue(User.objects.filter(user_type='student').first().check_password('lakeview2026'))
        self.assertTrue(User.objects.get(pk=self.staff.pk).check_password('StaffPass123!'))

    def test_id_numbers_for_1200_students(self):
        page = self.select_all_students()
        response = self.confirm_from_page(page, url=self.changelist + '?user_type__exact=student', mode='id_number')
        response, hops = self.run_progress(response)
        self.assertEqual(hops, 30)  # 1200 / 40
        wrong = [u.username for u in User.objects.filter(user_type='student') if not u.check_password(u.id_number)]
        self.assertEqual(wrong, [])


class LoginErrorMessageTests(TestCase):
    """Browsers submit login forms as application/x-www-form-urlencoded; errors must come back
    as the login page with a toast, never a raw JSON body."""

    @classmethod
    def setUpTestData(cls):
        cls.student = User.objects.create_user(username='LCE/NCE/BED/24/0100', id_number='LCE/NCE/BED/24/0100',
                                               password='StudentPass1!', user_type='student', is_verified=True)
        cls.unverified = User.objects.create_user(username='LCE/NCE/BED/24/0101', id_number='LCE/NCE/BED/24/0101',
                                                  password='StudentPass1!', user_type='student', is_verified=False)
        cls.staff = User.objects.create_user(username='staffjoe', password='StaffPass1!', user_type='staff', is_verified=True)

    def setUp(self):
        from django.core.cache import cache
        cache.clear()

    def browser_post(self, url_name, username, password, follow=False):
        from urllib.parse import urlencode
        return self.client.post(reverse(url_name), urlencode({'username': username, 'password': password}),
                                content_type='application/x-www-form-urlencoded', follow=follow)

    def assert_login_page_with_toast(self, response, text):
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response['Content-Type'].startswith('text/html'))
        self.assertNotIn(b'{"error"', response.content)
        self.assertContains(response, 'new Noty(')
        self.assertContains(response, text)

    def test_student_wrong_password(self):
        response = self.browser_post('student_login', 'LCE/NCE/BED/24/0100', 'wrong')
        self.assert_login_page_with_toast(response, 'Invalid ID number or password.')
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_student_unknown_id(self):
        response = self.browser_post('student_login', 'LCE/NOPE/1', 'wrong')
        self.assert_login_page_with_toast(response, 'Invalid ID number or password.')

    def test_student_unverified(self):
        response = self.browser_post('student_login', 'LCE/NCE/BED/24/0101', 'StudentPass1!')
        self.assert_login_page_with_toast(response, 'Your account is not verified')
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_staff_on_student_page(self):
        response = self.browser_post('student_login', 'staffjoe', 'StaffPass1!')
        self.assert_login_page_with_toast(response, 'Only students are allowed to log in here.')
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_student_correct_login(self):
        response = self.browser_post('student_login', 'LCE/NCE/BED/24/0100', 'StudentPass1!')
        self.assertRedirects(response, reverse('dashboard:student_dashboard'), fetch_redirect_response=False)
        self.assertEqual(self.client.session['_auth_user_id'], str(self.student.pk))

    def test_student_rate_limited(self):
        from unittest import mock
        # The limit counts per clock-aligned minute; pin the clock so the test can't straddle a window.
        with mock.patch('django_ratelimit.core.time.time', return_value=1_800_000_010):
            self._exceed_rate_limit()

    def _exceed_rate_limit(self):
        for _ in range(5):
            self.browser_post('student_login', 'LCE/NCE/BED/24/0100', 'wrong')
        response = self.browser_post('student_login', 'LCE/NCE/BED/24/0100', 'StudentPass1!')
        self.assertEqual(response.status_code, 429)
        self.assertContains(response, 'Too many login attempts', status_code=429)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_staff_wrong_password(self):
        response = self.browser_post('staff_login', 'staffjoe', 'wrong', follow=True)
        self.assertRedirects(response, reverse('staff_login'))
        self.assert_login_page_with_toast(response, 'Invalid username or password.')

    def test_student_on_staff_page(self):
        response = self.browser_post('staff_login', 'LCE/NCE/BED/24/0100', 'StudentPass1!', follow=True)
        self.assert_login_page_with_toast(response, 'Only staffs are allowed to log in here.')
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_staff_correct_login(self):
        response = self.browser_post('staff_login', 'staffjoe', 'StaffPass1!')
        self.assertRedirects(response, reverse('dashboard:staff_dashboard'), fetch_redirect_response=False)
        self.assertEqual(self.client.session['_auth_user_id'], str(self.staff.pk))
