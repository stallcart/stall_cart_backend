import re

MOBILE_UA_RE = re.compile(
    r'Android|webOS|iPhone|iPod|BlackBerry|IEMobile|Opera Mini|Mobile',
    re.IGNORECASE,
)


def is_mobile_request(request):
    """Return True when the incoming request comes from a mobile device or mobile viewport."""
    if request.META.get('HTTP_SEC_CH_UA_MOBILE') == '?1':
        return True

    user_agent = request.META.get('HTTP_USER_AGENT', '')
    if MOBILE_UA_RE.search(user_agent):
        return True

    return request.COOKIES.get('sc_viewport') == 'mobile'
