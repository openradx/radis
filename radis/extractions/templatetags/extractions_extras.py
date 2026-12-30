from django.template import Library

from radis.extractions.models import OutputType

register = Library()


@register.filter
def human_readable_output_type(output_type: str) -> str:
    return str(OutputType(output_type).label)
