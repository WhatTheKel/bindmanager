from django.http import HttpResponseBadRequest


def reject_null_bytes(get_response):
    """400 for a null byte in the path or query string. It is never part of
    a real request, and PostgreSQL raises an error (a 500) when one reaches it."""
    def middleware(request):
        if '\x00' in request.path_info or '%00' in request.META.get('QUERY_STRING', ''):
            return HttpResponseBadRequest('Null bytes are not allowed.', content_type='text/plain')
        return get_response(request)
    return middleware
