from .models import CustodyEntry
def post_entry(**kw): return CustodyEntry.objects.create(**kw)
def verify_chain():
    prev=''
    for e in CustodyEntry.objects.order_by('id'):
        if e.previous_hash!=prev: return False,e.pk
        prev=e.hash
    return True,None
