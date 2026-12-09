from django.conf import settings


def feature_flags(request):
    return {'STAFF_RESULT_UPLOAD_ENABLED': settings.STAFF_RESULT_UPLOAD_ENABLED}
