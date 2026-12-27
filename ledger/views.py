from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from .models import ReceiptCode

def public_receipt(request, code):
    """Public QR lookup: reference, status, quantity, date and
    whether the code is a real issued receipt. Nothing else."""
    r = get_object_or_404(ReceiptCode, code=code)
    return JsonResponse({
        'reference': r.reference,
        'status': r.status,
        'quantity': str(r.quantity),
        'date': r.created_at.date().isoformat(),
        'verified': True,
    })
