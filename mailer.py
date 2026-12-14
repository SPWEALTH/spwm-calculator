"""Transactional delivery through HTTPS. Two separate, idempotent sends."""
import os
import re
import json
import uuid
import hashlib
import base64
import time
import logging
import threading
from collections import defaultdict, deque
from urllib.parse import urlparse

import requests

from engine import ValidationError, calculate
from reports import pdf_data, xlsx_data, finance_type


SPWM = 'webmaster@spwm.co.za'
CONTACT = 'info@spwm.co.za'
LOCK = threading.Lock()
COUNTS = defaultdict(deque)
LOG = logging.getLogger(__name__)


class DeliveryError(Exception):
    def __init__(self, message, client_accepted=False):
        super().__init__(message)
        self.client_accepted = client_accepted


def public_url():
    return (
        os.getenv('PUBLIC_URL')
        or os.getenv('RENDER_EXTERNAL_URL')
        or ''
    ).rstrip('/')


def configured():
    return (
        os.getenv('ENABLE_EMAIL', 'false').lower() == 'true'
        and all(
            os.getenv(key)
            for key in (
                'FROM_EMAIL',
                'RESEND_API_KEY',
                'TURNSTILE_SITE_KEY',
                'TURNSTILE_SECRET_KEY',
                'PRIVACY_URL',
            )
        )
        and bool(public_url())
    )


def validate_person(person):
    if not isinstance(person, dict) or person.get('consent') is not True:
        raise ValidationError('Report consent and contact details are required.')

    out = {
        key: str(person.get(key, '')).strip()
        for key in ('name', 'email', 'mobile')
    }

    if not 1 <= len(out['name']) <= 120:
        raise ValidationError('Enter a valid name.')

    if len(out['mobile']) > 30:
        raise ValidationError('Enter a valid mobile number.')

    if any(ord(char) < 32 for char in ''.join(out.values())):
        raise ValidationError('Invalid contact details.')

    if len(out['email']) > 254 or not re.fullmatch(r'.+@.+\..+', out['email']):
        raise ValidationError('Enter a valid email.')

    out['followup'] = person.get('followup') is True
    return out


def verify_bot(token):
    if not isinstance(token, str) or not 1 <= len(token) <= 2048:
        return False

    response = requests.post(
        'https://challenges.cloudflare.com/turnstile/v0/siteverify',
        data={
            'secret': os.environ['TURNSTILE_SECRET_KEY'],
            'response': token,
        },
        timeout=15,
    )
    response.raise_for_status()
    data = response.json()

    return (
        data.get('success') is True
        and data.get('hostname') == urlparse(public_url()).hostname
        and data.get('action') == 'report'
    )


def allowed(email):
    now = time.time()
    key = hashlib.sha256(email.lower().encode()).hexdigest()

    with LOCK:
        for entry_key in list(COUNTS):
            while COUNTS[entry_key] and COUNTS[entry_key][0] < now - 86400:
                COUNTS[entry_key].popleft()

            if not COUNTS[entry_key]:
                del COUNTS[entry_key]

        if len(COUNTS) > 5000:
            return False

        if (
            sum(now - timestamp < 3600 for timestamp in COUNTS[key]) >= 3
            or len(COUNTS) >= 40
        ):
            return False

        COUNTS[key].append(now)

    return True


def send_reports(loan, person, request_id):
    reference = str(uuid.UUID(request_id))
    result = calculate(loan)
    person = validate_person(person)

    pdf = pdf_data(loan, result, person, reference)
    xlsx = xlsx_data(loan, result, person, reference)

    fingerprint = hashlib.sha256(
        json.dumps(
            {
                'loan': loan,
                'person': person,
                'reference': reference,
            },
            sort_keys=True,
        ).encode()
    ).hexdigest()

    def attachment(name, data):
        return {
            'filename': name,
            'content': base64.b64encode(data).decode(),
        }

    def send(role, to, *files, body):
        payload = {
            'from': os.environ['FROM_EMAIL'],
            'to': [to],
            'reply_to': CONTACT if role == 'client' else SPWM,
            'subject': (
                f'Your SPWM {finance_type(loan.get("kind"))} Summary'
                if role == 'client'
                else (
                    f'SPWM {finance_type(loan.get("kind"))} enquiry: '
                    f'{person["name"]}'
                )
            ),
            'text': body,
            'attachments': list(files),
        }

        response = requests.post(
            'https://api.resend.com/emails',
            headers={
                'Authorization': f"Bearer {os.environ['RESEND_API_KEY']}",
                'Idempotency-Key': f'{fingerprint}-{role}',
            },
            json=payload,
            timeout=25,
        )

        if not response.ok:
            LOG.error(
                'Resend %s (%s): %s',
                response.status_code,
                role,
                response.text[:300],
            )

        response.raise_for_status()

        try:
            message_id = response.json().get('id')
        except ValueError:
            message_id = None

        LOG.warning(
            'Resend accepted %s message id=%s ref=%s',
            role,
            message_id,
            reference,
        )
        return message_id

    text = (
        f"Dear {person['name']},\n\n"
        'Your requested estimate is attached. A copy has been sent to '
        'SP Wealth Management.\n\n'
        'This is an estimate and not a lender settlement quotation.\n\n'
        f'Reference: {reference}\n\n'
        'SP Wealth Management\n'
        f'{CONTACT}'
    )

    client_accepted = False

    try:
        client_finance_type = finance_type(loan.get('kind'))

        client_id = send(
            'client',
            person['email'],
            attachment(f'SPWM - {client_finance_type}.pdf', pdf),
            body=text,
        )
        client_accepted = True

        spwm_id = send(
            'spwm',
            SPWM,
            attachment('SPWM-summary.pdf', pdf),
            attachment('SPWM-calculation.xlsx', xlsx),
            body=(
                'Requested report copy.\n'
                f"Loan type: {client_finance_type}\n"
                f"Name: {person['name']}\n"
                f"Email: {person['email']}\n"
                f"Mobile: {person.get('mobile') or 'Not provided'}\n"
                f"Follow-up requested: {'Yes' if person['followup'] else 'No'}\n"
                f'Reference: {reference}\n\n'
                'Excel version must not be forwarded automatically to the client.'
            ),
        )
    except requests.RequestException as error:
        raise DeliveryError(
            (
                'Client accepted; SPWM copy not confirmed. Retry unchanged '
                'with a fresh security check.'
                if client_accepted
                else (
                    'Sending not confirmed. Retry unchanged with a fresh '
                    'security check, or contact SPWM.'
                )
            ),
            client_accepted,
        ) from error

    return {
        'reference': reference,
        'client_id': client_id,
        'spwm_id': spwm_id,
    }
