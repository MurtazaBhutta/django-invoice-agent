from celery import shared_task

from .extraction import TransientExtractionError, get_extractor
from .pipeline import process_email


@shared_task(
    autoretry_for=(TransientExtractionError,),
    retry_backoff=True,
    retry_backoff_max=600,
    retry_jitter=True,
    max_retries=6,
)
def process_inbound_email(email_id: int) -> str:
    """Safe to run more than once for the same email: the pipeline claims it first."""
    return process_email(email_id, get_extractor()).status
