"""Strip characters no database field or e-invoice can hold from query and form parameters.

PostgreSQL text fields cannot contain U+0000, and other control characters (pasted from office
programs) make the XML of an e-invoice invalid, so finalizing would end in a 500. No legitimate
input contains them, so they are removed before any view sees the data.
"""

from __future__ import annotations

from django.http import QueryDict

from skontio.core.text import XML_INVALID, xml_safe


def _clean(params: QueryDict) -> QueryDict:
    pairs = [(key, values) for key, values in params.lists()]
    if not any(XML_INVALID.search(text) for key, values in pairs for text in (key, *values)):
        return params
    cleaned = QueryDict(mutable=True, encoding=params.encoding)
    for key, values in pairs:
        cleaned.setlist(xml_safe(key), [xml_safe(value) for value in values])
    cleaned._mutable = False
    return cleaned


class NulByteMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.GET = _clean(request.GET)
        if request.method == "POST" and request.content_type in (
            "application/x-www-form-urlencoded",
            "multipart/form-data",
        ):
            request.POST = _clean(request.POST)
        return self.get_response(request)
